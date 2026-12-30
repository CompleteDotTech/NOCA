// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package mcphost

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/NVIDIA/NOCA/internal/localmcp"
	"github.com/NVIDIA/NOCA/internal/relay"
	"github.com/gofrs/flock"
	"github.com/modelcontextprotocol/go-sdk/auth"
	"github.com/modelcontextprotocol/go-sdk/oauthex"
	"golang.org/x/oauth2"
)

type oauthSession struct {
	Config   oauth2.Config
	Token    oauth2.Token
	Resource string
}
type oauthStore struct {
	directory string
	key       []byte
}

func openOAuthStore(ctx context.Context, registry, name string, server localmcp.RegistryServer) (*oauthStore, error) {
	root, err := relay.RegistryDirectory(registry)
	if err != nil {
		return nil, err
	}
	o := server.OAuth
	if o == nil {
		return nil, relay.Failure("oauth_not_configured")
	}
	scopes := []any{}
	for _, s := range o.Scopes {
		scopes = append(scopes, s)
	}
	options := value{"client_id": nil, "scopes": scopes, "callback_port": o.CallbackPort}
	if o.ClientID != "" {
		options["client_id"] = o.ClientID
	}
	if o.CallbackHost != "" && o.CallbackHost != "127.0.0.1" {
		options["callback_host"] = o.CallbackHost
	}
	// A separate Go cache never overwrites the Python SDK's token records.
	binding := relay.Digest([]any{name, strings.TrimRight(server.URL, "/"), options})
	directory := filepath.Join(root, "auth", "go-"+binding)
	if err = relay.PrivateDir(filepath.Join(root, "auth")); err != nil {
		return nil, err
	}
	key, err := relay.LoadKey(ctx, directory)
	if err != nil {
		return nil, err
	}
	return &oauthStore{directory: directory, key: key}, nil
}

func (s *oauthStore) load() (*oauthSession, error) {
	b, err := relay.ReadPrivate(filepath.Join(s.directory, "session.enc"))
	if os.IsNotExist(err) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	b, err = relay.Unseal(s.key, b)
	if err != nil {
		return nil, err
	}
	var session oauthSession
	if json.Unmarshal(b, &session) != nil {
		return nil, relay.Failure("relay_store_corrupt")
	}
	return &session, nil
}
func (s *oauthStore) save(session *oauthSession) error {
	b, err := json.Marshal(session)
	if err != nil {
		return err
	}
	b, err = relay.Seal(s.key, b)
	if err != nil {
		return err
	}
	return relay.AtomicPrivate(filepath.Join(s.directory, "session.enc"), b)
}
func (s *oauthStore) clear(ctx context.Context) error {
	unlock, err := s.lock(ctx)
	if err != nil {
		return err
	}
	defer unlock()
	p := filepath.Join(s.directory, "session.enc")
	if err := relay.CheckPrivate(p, false); err != nil && !os.IsNotExist(err) {
		return err
	}
	if err := os.Remove(p); err != nil && !os.IsNotExist(err) {
		return err
	}
	return relay.RetireKey(ctx, s.directory)
}

// Logout clears only this server/URL/client/scope binding's Go token record.
func Logout(registry, name string) (map[string]any, error) {
	ctx := context.Background()
	server, err := serverConfig(registry, name)
	if err != nil {
		return nil, err
	}
	store, err := openOAuthStore(ctx, registry, name, server)
	if err != nil {
		return nil, err
	}
	if err = store.clear(ctx); err != nil {
		return nil, err
	}
	return value{"server": name, "authenticated": false, "credentials_cleared": true}, nil
}

func oauthHandler(ctx context.Context, registry, name string, server localmcp.RegistryServer, options ConnectOptions) (auth.OAuthHandler, func(), error) {
	store, err := openOAuthStore(ctx, registry, name, server)
	if err != nil {
		return nil, nil, err
	}
	if options.Force {
		if err = store.clear(ctx); err != nil {
			return nil, nil, err
		}
		store, err = openOAuthStore(ctx, registry, name, server)
		if err != nil {
			return nil, nil, err
		}
	}
	var callback *oauthCallback
	cleanup := func() {}
	if options.Interactive {
		callback, err = newOAuthCallback(ctx, server.OAuth, options)
		if err != nil {
			return nil, nil, err
		}
		cleanup = callback.close
	}
	config, err := oauthHandlerConfig(ctx, store, server, callback)
	if err != nil {
		cleanup()
		return nil, nil, err
	}
	handler, err := auth.NewAuthorizationCodeHandler(config)
	if err != nil {
		cleanup()
		return nil, nil, relay.Failure("oauth_failed")
	}
	if !options.Interactive {
		return noninteractiveOAuth{handler}, cleanup, nil
	}
	return resourceOAuth{handler}, cleanup, nil
}

type noninteractiveOAuth struct{ auth.OAuthHandler }

func (h noninteractiveOAuth) Authorize(_ context.Context, _ *http.Request, resp *http.Response) error {
	_ = resp.Body.Close()
	return relay.Failure("auth_required")
}

func oauthHandlerConfig(ctx context.Context, store *oauthStore, server localmcp.RegistryServer, callback *oauthCallback) (*auth.AuthorizationCodeHandlerConfig, error) {
	redirect := "http://127.0.0.1:1/callback"
	if callback != nil {
		redirect = callback.url
	}
	config := &auth.AuthorizationCodeHandlerConfig{RedirectURL: redirect, RequestRefreshToken: true, Client: oauthHTTPClient(nil)}
	if server.OAuth.ClientID != "" {
		config.PreregisteredClient = &oauthex.ClientCredentials{ClientID: server.OAuth.ClientID}
	} else {
		config.DynamicClientRegistrationConfig = &auth.DynamicClientRegistrationConfig{Metadata: &oauthex.ClientRegistrationMetadata{ClientName: "NOCA", RedirectURIs: []string{redirect}, GrantTypes: []string{"authorization_code", "refresh_token"}, ResponseTypes: []string{"code"}, TokenEndpointAuthMethod: "none"}}
	}
	config.AuthorizationCodeFetcher = func(ctx context.Context, args *auth.AuthorizationArgs) (*auth.AuthorizationResult, error) {
		if callback == nil {
			return nil, relay.Failure("auth_required")
		}
		return callback.fetch(ctx, args)
	}
	if len(server.OAuth.Scopes) > 0 {
		config.ScopeFilter = func([]string) []string { return append([]string(nil), server.OAuth.Scopes...) }
	}
	session, err := store.load()
	if err != nil {
		return nil, err
	}
	if session != nil {
		config.InitialTokenSource = &persistentTokens{store: store, ctx: ctx}
	}
	config.NewTokenSource = func(_ context.Context, cfg *oauth2.Config, token *oauth2.Token) (oauth2.TokenSource, error) {
		resource := ""
		if callback != nil {
			resource = callback.resourceURL()
		}
		if resource == "" {
			return nil, relay.Failure("oauth_token_failed")
		}
		session := &oauthSession{Config: *cfg, Token: *token, Resource: resource}
		if err := store.save(session); err != nil {
			return nil, err
		}
		return &persistentTokens{store: store, ctx: ctx}, nil
	}
	return config, nil
}

type persistentTokens struct {
	ctx   context.Context
	mu    sync.Mutex
	store *oauthStore
}

func (s *persistentTokens) Token() (*oauth2.Token, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	unlock, err := s.store.lock(s.ctx)
	if err != nil {
		return nil, err
	}
	defer unlock()
	session, err := s.store.load()
	if err != nil {
		return nil, err
	}
	if session == nil {
		return nil, relay.Failure("auth_required")
	}
	client := oauthHTTPClient(&resourceTransport{base: hostHTTPTransport, tokenURL: session.Config.Endpoint.TokenURL, resource: session.Resource})
	ctx, cancel := context.WithTimeout(s.ctx, 20*time.Second)
	defer cancel()
	ctx = context.WithValue(ctx, oauth2.HTTPClient, client)
	token, err := session.Config.TokenSource(ctx, &session.Token).Token()
	if err != nil {
		return nil, relay.Failure("oauth_token_failed")
	}
	if !equalToken(&session.Token, token) {
		session.Token = *token
		if err = s.store.save(session); err != nil {
			return nil, err
		}
	}
	return token, nil
}

func (s *oauthStore) lock(parent context.Context) (func(), error) {
	path := filepath.Join(s.directory, ".refresh.lock")
	if _, err := os.Lstat(path); err == nil {
		if err = relay.CheckPrivate(path, false); err != nil {
			return nil, err
		}
	}
	lock := flock.New(path, flock.SetPermissions(0o600))
	ctx, cancel := context.WithTimeout(parent, 30*time.Second)
	defer cancel()
	if ok, err := lock.TryLockContext(ctx, 50*time.Millisecond); err != nil || !ok {
		return nil, relay.Failure("oauth_token_failed")
	}
	return func() { _ = lock.Unlock() }, nil
}

// The SDK installs its discovery dial checks only on a concrete HTTP
// transport with no custom dialer. Keep its proxy policy in sync with MCP.
var oauthDiscoveryTransport = func() *http.Transport {
	transport := hostHTTPTransport.Clone()
	transport.DialContext = nil
	transport.DialTLSContext = nil
	return transport
}()

func oauthHTTPClient(transport http.RoundTripper) *http.Client {
	if transport == nil {
		transport = oauthDiscoveryTransport
	}
	return &http.Client{Timeout: 20 * time.Second, Transport: transport, CheckRedirect: func(req *http.Request, via []*http.Request) error {
		// Token POST bodies can carry refresh tokens and client secrets.
		// A 307/308 must never forward those values to another origin.
		if len(via) >= 10 || !safeOAuthURL(req.URL) || req.URL.User != nil || !sameOrigin(req.URL.String(), via[0].URL.String()) {
			return relay.Failure("oauth_failed")
		}
		return nil
	}}
}
func equalToken(a, b *oauth2.Token) bool {
	return a.AccessToken == b.AccessToken && a.RefreshToken == b.RefreshToken && a.Expiry.Equal(b.Expiry)
}

type resourceTransport struct {
	base               http.RoundTripper
	tokenURL, resource string
}

func (t *resourceTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	if req.URL.String() != t.tokenURL || req.Method != http.MethodPost || t.resource == "" {
		return t.base.RoundTrip(req)
	}
	b, err := io.ReadAll(io.LimitReader(req.Body, 1<<20))
	_ = req.Body.Close()
	if err != nil {
		return nil, relay.Failure("oauth_token_failed")
	}
	form, err := url.ParseQuery(string(b))
	if err != nil {
		return nil, err
	}
	form.Set("resource", t.resource)
	clone := req.Clone(req.Context())
	body := form.Encode()
	clone.Body = io.NopCloser(strings.NewReader(body))
	clone.ContentLength = int64(len(body))
	return t.base.RoundTrip(clone)
}

// SPDX-License-Identifier: Apache-2.0

package session

import (
	"context"
	"crypto/rand"
	"errors"
	"net"
	"os"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/coreos/go-oidc/v3/oidc"
	"golang.org/x/oauth2"
)

const (
	registrationClient = "dynamic_agent_client"
	authorizePath      = "/api/accounts/authorize"
)

// Login gives the operator a single-use loopback URL. Authorization parameters
// (including a returning profile's ID token hint) stay out of the terminal.
func (s *Store) Login(ctx context.Context, profile string, port int, show func(string) error) error {
	ctx, cancel := context.WithTimeout(ctx, 5*time.Minute)
	defer cancel()
	listener, err := listenCallback(ctx, port, show)
	if err != nil {
		return err
	}
	defer func() { _ = listener.Close() }()
	return s.login(ctx, profile, listener.Addr().String(), func(callback *loginCallback) (loginReply, error) {
		return callback.wait(ctx, listener, show)
	})
}

func listenCallback(ctx context.Context, port int, show func(string) error) (net.Listener, error) {
	if port < 0 || port > 65535 || show == nil {
		return nil, errors.New("invalid ChatGPT callback configuration")
	}
	listener, err := (&net.ListenConfig{}).Listen(ctx, "tcp4", "127.0.0.1:"+strconv.Itoa(port))
	if err != nil {
		return nil, errors.New("cannot bind ChatGPT callback port")
	}
	return listener, nil
}

func (s *Store) login(ctx context.Context, profile, host string, receive func(*loginCallback) (loginReply, error)) error {
	record, err := s.load(profile)
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	hostID, err := s.hostID(ctx)
	if err != nil {
		return err
	}
	callback := newLoginCallback(host, s.issuer)
	verifier, nonce := oauth2.GenerateVerifier(), rand.Text()
	callback.authorizeURL = callback.authorization(record, hostID, verifier, nonce)
	reply, err := receive(callback)
	if err != nil {
		return err
	}
	if record.ClientID == "" {
		if reply.clientID == "" || reply.clientID == registrationClient {
			return errors.New("ChatGPT registration did not return an issued client ID")
		}
		// Registration can succeed even if code exchange fails or expires.
		if err := s.pending(ctx, profile, &record, reply.clientID); err != nil {
			return err
		}
	} else if reply.clientID != "" && reply.clientID != record.ClientID {
		return errors.New("ChatGPT callback client ID does not match the selected profile")
	}
	return s.authorize(ctx, profile, record, reply.code, callback.redirectURI(), verifier, nonce)
}

func (c *loginCallback) authorization(record profileRecord, hostID, verifier, nonce string) string {
	config := oauth2.Config{
		ClientID:    record.ClientID,
		RedirectURL: c.redirectURI(),
		Endpoint:    oauth2.Endpoint{AuthURL: c.issuer + authorizePath},
		Scopes:      []string{"openid", "profile", "email", "offline_access", "resource.invoke", planScope},
	}
	options := []oauth2.AuthCodeOption{
		oidc.Nonce(nonce),
		oauth2.S256ChallengeOption(verifier),
		oauth2.SetAuthURLParam("ext_agent_host_id", hostID),
		oauth2.SetAuthURLParam("resource", resource),
	}
	if record.ClientID == "" {
		config.ClientID = registrationClient
		options = append(options, oauth2.SetAuthURLParam("agent_name_hint", "NOCA"))
	} else if record.IDToken != "" {
		options = append(options, oauth2.SetAuthURLParam("id_token_hint", record.IDToken))
		if !record.enabled() {
			options = append(options, oauth2.SetAuthURLParam("prompt", "consent"))
		}
	}
	return config.AuthCodeURL(c.state, options...)
}

// A code exchange must describe the new grant before it can replace a
// profile. Identity-only consent need not include offline access.
func validateGrant(data tokenResponse) error {
	if data.Scope == nil || strings.TrimSpace(*data.Scope) == "" {
		return errTokenInvalid
	}
	if slices.Contains(strings.Fields(*data.Scope), "offline_access") && strings.TrimSpace(data.RefreshToken) == "" {
		return errTokenInvalid
	}
	return nil
}

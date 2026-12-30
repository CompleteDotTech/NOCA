// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package mcphost

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"strings"
	"sync/atomic"
	"time"

	"github.com/NVIDIA/NOCA/internal/credentials"
	"github.com/NVIDIA/NOCA/internal/localmcp"
	"github.com/NVIDIA/NOCA/internal/relay"
	"github.com/modelcontextprotocol/go-sdk/auth"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

type value = map[string]any

var credentialStore = credentials.Default

// Go's environment proxy only exempts the lowercase spelling of localhost.
// Check the actual destination on every request, including redirects.
var hostHTTPTransport = func() *http.Transport {
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.Proxy = func(req *http.Request) (*url.URL, error) {
		if localmcp.IsLocalhost(req.URL.Hostname()) {
			return nil, nil
		}
		return http.ProxyFromEnvironment(req)
	}
	return transport
}()

type ConnectOptions struct {
	Interactive bool
	Force       bool
	Progress    func(map[string]any) error
	OpenBrowser func(string) bool
}

func serverConfig(registry, name string) (localmcp.RegistryServer, error) {
	reg, err := localmcp.LoadRegistry(registry)
	if err != nil {
		return localmcp.RegistryServer{}, err
	}
	s, ok := reg.Servers[name]
	if !ok {
		return s, relay.Failure("server_not_registered")
	}
	return s, nil
}

func newTransport(ctx context.Context, registry, name string, s localmcp.RegistryServer, options ConnectOptions) (mcp.Transport, func(), error) {
	if err := localmcp.ValidateServer(name, s); err != nil || s.Relay != nil {
		return nil, nil, relay.Failure("configuration_error")
	}
	if s.Command != "" {
		return commandTransport(ctx, s)
	}
	headers, err := credentialHeaders(ctx, s)
	if err != nil {
		return nil, nil, err
	}
	return httpTransport(ctx, registry, name, s, options, headers)
}

func credentialHeaders(ctx context.Context, s localmcp.RegistryServer) (http.Header, error) {
	headers := http.Header{}
	for name, ref := range s.HeadersEnv {
		v, err := environment(ref)
		if err != nil {
			return nil, err
		}
		headers.Set(name, v)
	}
	for name, ref := range s.HeadersRef {
		v, err := savedCredential(ctx, ref)
		if err != nil {
			return nil, err
		}
		headers.Set(name, v)
	}
	if s.AuthorizationRef != "" {
		v, err := savedCredential(ctx, s.AuthorizationRef)
		if err != nil {
			return nil, err
		}
		headers.Set("Authorization", v)
	}
	if s.Authorization != "" && headers.Get("Authorization") == "" {
		headers.Set("Authorization", s.Authorization)
	}
	return headers, nil
}

func httpTransport(ctx context.Context, registry, name string, s localmcp.RegistryServer, options ConnectOptions, headers http.Header) (mcp.Transport, func(), error) {
	var handler auth.OAuthHandler
	cleanup := func() {}
	if s.OAuth != nil {
		var err error
		handler, cleanup, err = oauthHandler(ctx, registry, name, s, options)
		if err != nil {
			return nil, nil, err
		}
		// The SDK requires lowercase localhost for HTTP discovery. Normalize
		// only the transport copy after binding the cache to the registered URL.
		if u, err := url.Parse(s.URL); err == nil && u.Scheme == "http" && localmcp.IsLocalhost(u.Hostname()) {
			u.Host = strings.ToLower(u.Host)
			s.URL = u.String()
		}
	}
	protocol := &atomic.Value{}
	client := &http.Client{Transport: &credentialTransport{base: hostHTTPTransport, endpoint: s.URL, headers: headers, oauth: handler, protocol: protocol}}
	client.CheckRedirect = func(req *http.Request, via []*http.Request) error {
		if len(via) >= 10 || !sameOrigin(req.URL.String(), s.URL) {
			return relay.Failure("access_denied")
		}
		return nil
	}
	if strings.HasSuffix(s.URL, "/sse") {
		return &mcp.SSEClientTransport{Endpoint: s.URL, HTTPClient: client, MaxEventSize: relay.MaxFrame}, cleanup, nil
	}
	return &observedHTTPTransport{base: &mcp.StreamableClientTransport{Endpoint: s.URL, HTTPClient: client, MaxEventSize: relay.MaxFrame, MaxRetries: -1}, client: client, endpoint: s.URL, protocol: protocol}, cleanup, nil
}

func commandTransport(ctx context.Context, s localmcp.RegistryServer) (mcp.Transport, func(), error) {
	cmd := exec.CommandContext(ctx, s.Command, s.Args...)
	cmd.Dir = s.Cwd
	cmd.Env = os.Environ()
	for name, ref := range s.EnvVars {
		v, err := environment(ref)
		if err != nil {
			return nil, nil, err
		}
		cmd.Env = append(cmd.Env, name+"="+v)
	}
	for name, ref := range s.EnvRef {
		v, err := savedCredential(ctx, ref)
		if err != nil {
			return nil, nil, err
		}
		cmd.Env = append(cmd.Env, name+"="+v)
	}
	cmd.Stderr = io.Discard
	return &mcp.CommandTransport{Command: cmd, TerminateDuration: 5 * time.Second}, func() {}, nil
}

func savedCredential(ctx context.Context, ref string) (string, error) {
	data, err := credentialStore().Read(ctx, ref)
	if err != nil {
		return "", err
	}
	if strings.ContainsAny(string(data), "\r\n\x00") {
		return "", credentials.ErrCorrupt
	}
	return string(data), nil
}

func environment(name string) (string, error) {
	v, ok := os.LookupEnv(name)
	if !ok || v == "" {
		return "", &relay.Error{Code: "mcp_environment_missing", Variable: name}
	}
	if strings.ContainsAny(v, "\r\n\x00") {
		return "", &relay.Error{Code: "mcp_environment_invalid", Variable: name}
	}
	return v, nil
}

func sameOrigin(a, b string) bool {
	u, e1 := url.Parse(a)
	v, e2 := url.Parse(b)
	return e1 == nil && e2 == nil && strings.EqualFold(u.Scheme, v.Scheme) && strings.EqualFold(u.Host, v.Host)
}

type credentialTransport struct {
	base     http.RoundTripper
	endpoint string
	headers  http.Header
	oauth    auth.OAuthHandler
	protocol *atomic.Value
}

func (t *credentialTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	if !sameOrigin(req.URL.String(), t.endpoint) {
		return nil, relay.Failure("access_denied")
	}
	request := req.Clone(req.Context())
	if t.protocol != nil && request.Header.Get("MCP-Protocol-Version") == "" {
		if p, ok := t.protocol.Load().(string); ok {
			request.Header.Set("MCP-Protocol-Version", p)
		}
	}
	for name, values := range t.headers {
		request.Header[name] = append([]string(nil), values...)
	}
	if t.oauth != nil {
		if err := applyToken(request, t.oauth); err != nil {
			return nil, err
		}
	}
	resp, err := t.base.RoundTrip(request)
	if err != nil {
		return resp, err
	}
	if t.oauth != nil && (resp.StatusCode == 401 || resp.StatusCode == 403) {
		return t.authorize(request, resp)
	}
	return checkedHTTPResponse(request.Method, resp)
}

// Keep status available for negotiation without retaining upstream diagnostics.
type httpResponseError struct {
	status int
	cause  error
}

func (e *httpResponseError) Error() string { return e.cause.Error() }
func (e *httpResponseError) Unwrap() error { return e.cause }

// Preserve optional GET notification streams and redirects, but give callers
// stable diagnostics without forwarding upstream bodies or credential headers.
func checkedHTTPResponse(method string, resp *http.Response) (*http.Response, error) {
	if resp.StatusCode < 400 || method == http.MethodGet && (resp.StatusCode == 404 || resp.StatusCode == 405) {
		return resp, nil
	}
	_ = resp.Body.Close()
	return nil, &httpResponseError{status: resp.StatusCode, cause: httpFailure(resp.StatusCode)}
}

func (t *credentialTransport) authorize(request *http.Request, resp *http.Response) (*http.Response, error) {
	if request.Body != nil && request.GetBody == nil {
		_ = resp.Body.Close()
		return nil, relay.Failure("auth_required")
	}
	if err := t.oauth.Authorize(request.Context(), request, resp); err != nil {
		return nil, safeOAuthError(err)
	}
	var err error
	if request.GetBody != nil {
		request.Body, err = request.GetBody()
		if err != nil {
			return nil, relay.Failure("oauth_failed")
		}
	}
	if err = applyToken(request, t.oauth); err != nil {
		return nil, err
	}
	response, err := t.base.RoundTrip(request)
	if err != nil {
		return response, err
	}
	return checkedHTTPResponse(request.Method, response)
}

func applyToken(req *http.Request, handler auth.OAuthHandler) error {
	source, err := handler.TokenSource(req.Context())
	if err != nil {
		return safeOAuthError(err)
	}
	if source != nil {
		token, err := source.Token()
		if err != nil {
			return safeOAuthError(err)
		}
		token.SetAuthHeader(req)
	}
	return nil
}

// Check initializes a connection and lists tools; it never invokes an MCP tool.
func Check(ctx context.Context, registry, name string, options ConnectOptions) (map[string]any, error) {
	s, err := serverConfig(registry, name)
	if err != nil {
		return nil, err
	}
	transport, cleanup, err := newTransport(ctx, registry, name, s, options)
	if err != nil {
		return nil, err
	}
	defer cleanup()
	client := mcp.NewClient(&mcp.Implementation{Name: "NOCA", Version: "1"}, &mcp.ClientOptions{Logger: slog.New(slog.NewTextHandler(io.Discard, nil))})
	session, err := client.Connect(ctx, transport, nil)
	if err != nil {
		return nil, safeConnectionError(err)
	}
	defer func() { _ = session.Close() }()
	count := 0
	for _, err := range session.Tools(ctx, nil) {
		if err != nil {
			return nil, safeConnectionError(err)
		}
		count++
	}
	result := value{"server": name, "tool_count": count, "transport": "stdio"}
	if s.URL != "" {
		result["transport"] = "streamable_http"
	}
	if strings.HasSuffix(s.URL, "/sse") {
		result["transport"] = "sse"
	}
	if options.Interactive {
		result["authenticated"], result["credentials"] = true, "host_local"
	}
	return result, nil
}

func safeOAuthError(err error) error {
	var e *relay.Error
	if errors.As(err, &e) {
		return e
	}
	return relay.Failure("oauth_failed")
}
func safeConnectionError(err error) error {
	var e *relay.Error
	if errors.As(err, &e) {
		return e
	}
	if errors.Is(err, context.DeadlineExceeded) {
		return relay.Failure("timeout")
	}
	return relay.Failure("connection_failed")
}
func errorCode(err error) string {
	var e *relay.Error
	if errors.As(err, &e) {
		return e.Code
	}
	return "mcp_relay_unavailable"
}

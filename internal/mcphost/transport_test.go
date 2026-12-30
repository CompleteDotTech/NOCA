// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package mcphost

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/NVIDIA/NOCA/internal/localmcp"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

func testMCPServer(calls *atomic.Int32) *mcp.Server {
	s := mcp.NewServer(&mcp.Implementation{Name: "test", Version: "1"}, nil)
	mcp.AddTool(s, &mcp.Tool{Name: "add", Description: "Add a number"}, func(context.Context, *mcp.CallToolRequest, struct {
		A int `json:"a"`
	}) (*mcp.CallToolResult, any, error) {
		calls.Add(1)
		return &mcp.CallToolResult{Content: []mcp.Content{&mcp.TextContent{Text: "42"}}}, nil, nil
	})
	return s
}
func writeRegistry(t *testing.T, name string, server localmcp.RegistryServer) string {
	t.Helper()
	path := filepath.Join(fixtureDirectory(t), "servers.yaml")
	if err := localmcp.SaveRegistry(path, localmcp.Registry{Servers: map[string]localmcp.RegistryServer{name: server}}); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestNativeCheckHTTPAndSSEWithoutAgentExecutable(t *testing.T) {
	t.Setenv("PATH", t.TempDir())
	for _, transport := range []string{"http", "sse"} {
		t.Run(transport, func(t *testing.T) {
			var calls atomic.Int32
			s := testMCPServer(&calls)
			var handler http.Handler = mcp.NewStreamableHTTPHandler(func(*http.Request) *mcp.Server { return s }, &mcp.StreamableHTTPOptions{Stateless: true})
			if transport == "sse" {
				handler = mcp.NewSSEHandler(func(*http.Request) *mcp.Server { return s }, nil)
			}
			endpoint := httptest.NewServer(handler)
			defer endpoint.Close()
			address := endpoint.URL
			if transport == "sse" {
				address += "/sse"
			}
			path := writeRegistry(t, "math", localmcp.RegistryServer{URL: address})
			ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
			defer cancel()
			data, err := Check(ctx, path, "math", ConnectOptions{})
			if err != nil {
				t.Fatal(err)
			}
			if data["tool_count"] != 1 || calls.Load() != 0 {
				t.Fatalf("check called a tool or lost catalog: %+v calls=%d", data, calls.Load())
			}
		})
	}
}

func TestCredentialHeadersDoNotFollowCrossOriginRedirects(t *testing.T) {
	var leaked atomic.Bool
	other := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "" {
			leaked.Store(true)
		}
		w.WriteHeader(500)
	}))
	defer other.Close()
	origin := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, other.URL, http.StatusTemporaryRedirect)
	}))
	defer origin.Close()
	t.Setenv("MCP_TEST_HEADER", "private-value")
	path := writeRegistry(t, "math", localmcp.RegistryServer{URL: origin.URL, HeadersEnv: map[string]string{"Authorization": "MCP_TEST_HEADER"}})
	_, err := Check(t.Context(), path, "math", ConnectOptions{})
	if err == nil || leaked.Load() {
		t.Fatal("cross-origin credentials were exposed")
	}
	if strings.Contains(err.Error(), "private-value") {
		t.Fatal("diagnostic leaked credential")
	}
}

type oauthTestServer struct {
	server                           *httptest.Server
	refreshes, authorizations, calls atomic.Int32
}

func newOAuthTestServer(t *testing.T) *oauthTestServer {
	t.Helper()
	f := &oauthTestServer{}
	mcpServer := testMCPServer(&f.calls)
	handler := mcp.NewStreamableHTTPHandler(func(*http.Request) *mcp.Server { return mcpServer }, &mcp.StreamableHTTPOptions{Stateless: true})
	f.server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// Advertise discovery URLs using the hostname the client sent.
		base := "http://" + r.Host
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp":
			_ = json.NewEncoder(w).Encode(value{"resource": base + "/", "authorization_servers": []string{base}, "scopes_supported": []string{"read"}})
		case "/.well-known/oauth-authorization-server":
			_ = json.NewEncoder(w).Encode(value{"issuer": base, "authorization_endpoint": base + "/authorize", "token_endpoint": base + "/token", "registration_endpoint": base + "/register", "code_challenge_methods_supported": []string{"S256"}, "scopes_supported": []string{"read", "offline_access"}})
		case "/register":
			var request value
			_ = json.NewDecoder(r.Body).Decode(&request)
			request["client_id"] = "public-client"
			_ = json.NewEncoder(w).Encode(request)
		case "/authorize":
			f.authorizations.Add(1)
			http.Error(w, "must only be opened by the browser", 500)
		case "/token":
			_ = r.ParseForm()
			if r.Form.Get("resource") != base+"/" {
				http.Error(w, "wrong resource", 400)
				return
			}
			if r.Form.Get("grant_type") == "refresh_token" {
				f.refreshes.Add(1)
			}
			_ = json.NewEncoder(w).Encode(value{"access_token": "fixture-access-token", "refresh_token": "fixture-refresh-token", "token_type": "Bearer", "expires_in": 3600})
		case "/mcp":
			if r.Header.Get("Authorization") != "Bearer fixture-access-token" {
				w.Header().Set("WWW-Authenticate", fmt.Sprintf(`Bearer resource_metadata="%s/.well-known/oauth-protected-resource"`, base))
				w.WriteHeader(401)
				_, _ = io.WriteString(w, "PRIVATE_UPSTREAM_DIAGNOSTIC")
				return
			}
			handler.ServeHTTP(w, r)
		default:
			w.WriteHeader(404)
		}
	}))
	t.Cleanup(f.server.Close)
	return f
}

func TestSafeOAuthURLLocalhost(t *testing.T) {
	if !safeOAuthURL(&url.URL{Scheme: "http", Host: "LOCALHOST:8080"}) {
		t.Fatal("rejected localhost HTTP discovery URL")
	}
	if safeOAuthURL(&url.URL{Scheme: "http", Host: "localhost.example:8080"}) {
		t.Fatal("accepted non-loopback HTTP discovery URL")
	}
}

func TestOAuthLoginMixedCaseLocalhost(t *testing.T) {
	f := newOAuthTestServer(t)
	u, err := url.Parse(f.server.URL)
	if err != nil {
		t.Fatal(err)
	}
	server := localmcp.RegistryServer{URL: "http://LoCaLhOsT:" + u.Port() + "/mcp", OAuth: &localmcp.OAuthConfig{}}
	path := writeRegistry(t, "docs", server)
	ctx, cancel := context.WithTimeout(t.Context(), 20*time.Second)
	defer cancel()
	_, err = Check(ctx, path, "docs", ConnectOptions{Interactive: true, OpenBrowser: func(address string) bool {
		return completeTestOAuth(t, address)
	}})
	if err != nil {
		t.Fatal(err)
	}
	store, err := openOAuthStore(ctx, path, "docs", server)
	if err != nil {
		t.Fatal(err)
	}
	if session, err := store.load(); err != nil || session == nil {
		t.Fatalf("expected a session bound to the original registration, error = %v", err)
	}
}

func TestNativeOAuthLoginRefreshLogoutAndSecretStorage(t *testing.T) {
	f := newOAuthTestServer(t)
	server := localmcp.RegistryServer{URL: f.server.URL + "/mcp", OAuth: &localmcp.OAuthConfig{Scopes: []string{"read"}}}
	path := writeRegistry(t, "docs", server)
	ctx, cancel := context.WithTimeout(t.Context(), 20*time.Second)
	defer cancel()
	_, err := Check(ctx, path, "docs", ConnectOptions{})
	if errorCode(err) != "mcp_auth_required" {
		t.Fatalf("missing login: %v", err)
	}
	opened := 0
	options := ConnectOptions{Interactive: true, OpenBrowser: func(address string) bool {
		opened++
		return completeTestOAuth(t, address)
	}}
	if _, err = Check(ctx, path, "docs", options); err != nil {
		t.Fatal(err)
	}
	if opened != 1 || f.authorizations.Load() != 0 || f.calls.Load() != 0 {
		t.Fatal("login fetched the browser URL or invoked a tool")
	}
	store, err := openOAuthStore(t.Context(), path, "docs", server)
	if err != nil {
		t.Fatal(err)
	}
	raw, err := os.ReadFile(filepath.Join(store.directory, "session.enc"))
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(raw), "fixture-access-token") || strings.Contains(string(raw), "fixture-refresh-token") {
		t.Fatal("plaintext token stored")
	}
	session, err := store.load()
	if err != nil {
		t.Fatal(err)
	}
	session.Token.Expiry = time.Now().Add(-time.Minute)
	if err = store.save(session); err != nil {
		t.Fatal(err)
	}
	if _, err = Check(ctx, path, "docs", ConnectOptions{}); err != nil {
		t.Fatal(err)
	}
	if f.refreshes.Load() != 1 {
		t.Fatalf("cached resource-bound refresh count=%d", f.refreshes.Load())
	}
	forceTestOAuthLogin(t, ctx, path, options)
	if _, err = Logout(path, "docs"); err != nil {
		t.Fatal(err)
	}
	if _, err = os.Lstat(filepath.Join(store.directory, "key")); !os.IsNotExist(err) {
		t.Fatal("logout left its cache key on disk")
	}
	if _, err = Check(ctx, path, "docs", ConnectOptions{}); errorCode(err) != "mcp_auth_required" {
		t.Fatalf("logout left credentials active: %v", err)
	}
}

func forceTestOAuthLogin(t *testing.T, ctx context.Context, path string, options ConnectOptions) {
	t.Helper()
	options.Force = true
	if _, err := Check(ctx, path, "docs", options); err != nil {
		t.Fatalf("forced login failed after retiring the previous key: %v", err)
	}
	if _, err := Check(ctx, path, "docs", ConnectOptions{}); err != nil {
		t.Fatalf("forced login saved a session with a retired key: %v", err)
	}
}

func completeTestOAuth(t *testing.T, address string) bool {
	t.Helper()
	u, err := url.Parse(address)
	if err != nil {
		t.Fatal(err)
	}
	q := u.Query()
	if q.Get("code_challenge") == "" || q.Get("code_challenge_method") != "S256" {
		t.Error("missing PKCE")
	}
	callback, err := url.Parse(q.Get("redirect_uri"))
	if err != nil {
		t.Fatal(err)
	}
	invalid := *callback
	invalid.RawQuery = "state=wrong&code=fixture-code"
	if callbackStatus(t, invalid.String()) != http.StatusBadRequest {
		t.Error("accepted wrong callback state")
	}
	callback.RawQuery = url.Values{"state": []string{q.Get("state")}, "code": []string{"fixture-code"}}.Encode()
	return callbackStatus(t, callback.String()) == http.StatusOK
}
func callbackStatus(t *testing.T, address string) int {
	t.Helper()
	resp, err := http.Get(address)
	if err != nil {
		t.Fatal(err)
	}
	_ = resp.Body.Close()
	return resp.StatusCode
}

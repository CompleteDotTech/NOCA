// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package cmd

import (
	"context"
	"github.com/NVIDIA/NOCA/internal/mcphost"
	"github.com/NVIDIA/NOCA/internal/relay"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"github.com/NVIDIA/NOCA/internal/localmcp"
)

func TestMCPLoginPersistsOnlyPublicSettingsAndDisplaysAuthorization(t *testing.T) {
	dir := t.TempDir()
	registry := filepath.Join(dir, "servers.yaml")
	_, err := runMCPTestCommand(t, newMCPAddCommand(), registry, "documents", "--url", "https://documents.example/mcp", "--summary", "Read documents")
	if err != nil {
		t.Fatal(err)
	}
	stubMCPLogin(t, true, nil)
	out, err := runMCPTestCommand(t, newMCPLoginCommand(), registry, "documents",
		"--client-id", "approved-id", "--scope", "documents.read", "--callback-host", "localhost", "--callback-port", "4711", "--timeout", "15")
	if err != nil || !strings.Contains(out, "Complete sign-in in your browser") || !strings.Contains(out, `"authenticated": true`) {
		t.Fatalf("output=%s, error=%v", out, err)
	}
	reg, err := localmcp.LoadRegistry(registry)
	if err != nil {
		t.Fatal(err)
	}
	want := &localmcp.OAuthConfig{ClientID: "approved-id", Scopes: []string{"documents.read"}, CallbackHost: "localhost", CallbackPort: 4711}
	if !reflect.DeepEqual(reg.Servers["documents"].OAuth, want) {
		t.Fatalf("oauth=%+v", reg.Servers["documents"].OAuth)
	}
	if reg.Servers["documents"].Summary != "Read documents" {
		t.Fatal("login lost existing registration metadata")
	}
	raw, err := os.ReadFile(registry)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(raw), "public-state") || strings.Contains(string(raw), "public-challenge") {
		t.Fatal("login saved transient browser data to registry")
	}
}

func TestMCPLoginBrowserFailureAllowsManualSignIn(t *testing.T) {
	dir := t.TempDir()
	registry := filepath.Join(dir, "servers.yaml")
	_, err := runMCPTestCommand(t, newMCPAddCommand(), registry, "documents", "--url", "https://documents.example/mcp", "--summary", "Read documents")
	if err != nil {
		t.Fatal(err)
	}
	stubMCPLogin(t, false, nil)
	out, err := runMCPTestCommand(t, newMCPLoginCommand(), registry, "documents")
	if err != nil || !strings.Contains(out, "Could not open the browser automatically") || !strings.Contains(out, `"authenticated": true`) {
		t.Fatalf("output=%s, error=%v", out, err)
	}
}

func TestMCPAuthFailuresExposeOnlySafeCode(t *testing.T) {
	registry := filepath.Join(t.TempDir(), "servers.yaml")
	_, err := runMCPTestCommand(t, newMCPAddCommand(), registry, "documents", "--url", "https://documents.example/mcp", "--summary", "Read documents", "--oauth")
	if err != nil {
		t.Fatal(err)
	}
	stubMCPLogin(t, false, &relay.Error{Code: "mcp_oauth_client_id_required"})
	_, err = runMCPTestCommand(t, newMCPLoginCommand(), registry, "documents")
	if err == nil || !strings.Contains(err.Error(), "mcp_oauth_client_id_required") {
		t.Fatalf("error=%v", err)
	}
}

func TestMCPLoginRejectsStdioAndConflictingAuthentication(t *testing.T) {
	for _, server := range []localmcp.RegistryServer{
		{Command: "python3", Summary: "Read documents"},
		{URL: "https://documents.example/mcp", Authorization: "PRIVATE_TOKEN", Summary: "Read documents"},
	} {
		path := filepath.Join(t.TempDir(), "servers.yaml")
		if err := localmcp.SaveRegistry(path, localmcp.Registry{Servers: map[string]localmcp.RegistryServer{"documents": server}}); err != nil {
			t.Fatal(err)
		}
		before, _ := os.ReadFile(path)
		_, err := runMCPTestCommand(t, newMCPLoginCommand(), path, "documents")
		if err == nil || strings.Contains(err.Error(), "PRIVATE_TOKEN") {
			t.Fatalf("error=%v", err)
		}
		after, _ := os.ReadFile(path)
		if string(before) != string(after) {
			t.Fatal("invalid login overwrote registry")
		}
	}
}

func TestMCPLogoutUsesNativeHostStore(t *testing.T) {
	previous := logoutHostMCP
	t.Cleanup(func() { logoutHostMCP = previous })
	registry := filepath.Join(t.TempDir(), "servers.yaml")
	logoutHostMCP = func(path, name string) (map[string]any, error) {
		if path != registry || name != "documents" {
			t.Fatalf("unexpected logout %s %s", path, name)
		}
		return map[string]any{"credentials_cleared": true}, nil
	}
	out, err := runMCPTestCommand(t, newMCPLogoutCommand(), registry, "documents")
	if err != nil || !strings.Contains(out, `"credentials_cleared": true`) {
		t.Fatalf("output=%s error=%v", out, err)
	}
}

func stubMCPLogin(t *testing.T, opened bool, responseError error) {
	t.Helper()
	previous := checkHostMCP
	t.Cleanup(func() { checkHostMCP = previous })
	checkHostMCP = func(ctx context.Context, path, name string, options mcphost.ConnectOptions) (map[string]any, error) {
		if !options.Interactive || name != "documents" {
			t.Fatal("login did not request native interactive OAuth")
		}
		if responseError != nil {
			return nil, responseError
		}
		if err := options.Progress(map[string]any{"event": "mcp_oauth_authorize", "authorization_url": "https://identity.example/authorize?state=public-state&code_challenge=public-challenge"}); err != nil {
			return nil, err
		}
		if err := options.Progress(map[string]any{"event": "mcp_oauth_browser_status", "opened": opened}); err != nil {
			return nil, err
		}
		return map[string]any{"authenticated": true, "tool_count": 1}, nil
	}
}

func TestSafeAuthorizationURLLocalhost(t *testing.T) {
	if !safeAuthorizationURL("http://LocalHost:8080/authorize?state=public") {
		t.Fatal("rejected localhost authorization URL")
	}
	if safeAuthorizationURL("http://localhost.example/authorize") {
		t.Fatal("accepted non-loopback HTTP authorization URL")
	}
}

func TestSafeAuthorizationURLRejectsCredentials(t *testing.T) {
	for _, value := range []string{"http://identity.example/authorize", "https://user:PRIVATE@identity.example/authorize", "https://identity.example/authorize?access_token=PRIVATE", "https://identity.example/authorize?code_verifier=PRIVATE", "https://identity.example/authorize\nPRIVATE"} {
		if safeAuthorizationURL(value) {
			t.Fatalf("accepted unsafe authorization URL")
		}
	}
	if !safeAuthorizationURL("https://identity.example/authorize?code_challenge=public&state=public") {
		t.Fatal("rejected SDK authorization request")
	}
}

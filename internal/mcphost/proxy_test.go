// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package mcphost

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"os/exec"
	"testing"
	"time"

	"github.com/NVIDIA/NOCA/internal/localmcp"
)

func TestLocalhostProxyRouting(t *testing.T) {
	// Go caches proxy settings, potentially during SDK initialization.
	if os.Getenv("NOCA_PROXY_TEST_CHILD") == "1" {
		testLocalhostRoutes(t)
		testProxySelection(t)
		return
	}
	proxy := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Errorf("unexpected proxy request for %s", r.URL.Path)
		w.WriteHeader(http.StatusBadGateway)
	}))
	defer proxy.Close()
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(t.Context(), 30*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, exe, "-test.run=^TestLocalhostProxyRouting$")
	cmd.Env = append(os.Environ(), "NOCA_PROXY_TEST_CHILD=1", "HTTP_PROXY="+proxy.URL,
		"HTTPS_PROXY="+proxy.URL, "NO_PROXY=", "no_proxy=", "REQUEST_METHOD=")
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("proxy routing: %v\n%s", err, out)
	}
}

func testLocalhostRoutes(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/redirect" {
			http.Redirect(w, r, "http://LocalHost:"+(&url.URL{Host: r.Host}).Port()+"/metadata", http.StatusTemporaryRedirect)
			return
		}
		_ = json.NewEncoder(w).Encode(value{"resource": "http://" + r.Host + "/mcp"})
	}))
	defer server.Close()
	endpoint, err := url.Parse(server.URL + "/mcp")
	if err != nil {
		t.Fatal(err)
	}
	endpoint.Host = "localhost:" + endpoint.Port()
	origin := "http://" + endpoint.Host
	mixed := "http://LOCALHOST:" + endpoint.Port()
	transport, closeTransport, err := newTransport(t.Context(), "", "docs", localmcp.RegistryServer{URL: mixed + "/mcp"}, ConnectOptions{})
	if err != nil {
		t.Fatal(err)
	}
	defer closeTransport()
	client := transport.(*observedHTTPTransport).client
	checkDirectGet(t, client, mixed+"/mcp")
	checkDirectGet(t, client, origin+"/redirect")
	checkDirectGet(t, oauthHTTPClient(nil), origin+"/redirect")
	for _, metadata := range []string{mixed + "/metadata", origin + "/redirect"} {
		resource, err := declaredResource(t.Context(), endpoint, []string{`Bearer resource_metadata="` + metadata + `"`})
		if err != nil || resource == nil {
			t.Errorf("metadata %s: resource=%v, err=%v", metadata, resource, err)
		}
	}
}

func testProxySelection(t *testing.T) {
	if oauthDiscoveryTransport.DialContext != nil || oauthDiscoveryTransport.DialTLSContext != nil {
		t.Fatal("custom dialers disable SDK discovery checks")
	}
	for _, transport := range []*http.Transport{hostHTTPTransport, oauthDiscoveryTransport} {
		for host, wantProxy := range map[string]bool{"LocalHost": false, "localhost.example": true} {
			req, err := http.NewRequest(http.MethodGet, "https://"+host+":8443/mcp", nil)
			if err != nil {
				t.Fatal(err)
			}
			proxy, err := transport.Proxy(req)
			if err != nil || (proxy != nil) != wantProxy {
				t.Errorf("host %s: expected proxy=%t, got proxy=%t, error=%v", host, wantProxy, proxy != nil, err)
			}
		}
	}
}

func checkDirectGet(t *testing.T, client *http.Client, endpoint string) {
	t.Helper()
	resp, err := client.Get(endpoint)
	if err != nil {
		t.Errorf("GET %s: %v", endpoint, err)
		return
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Errorf("GET %s returned %s", endpoint, resp.Status)
	}
}

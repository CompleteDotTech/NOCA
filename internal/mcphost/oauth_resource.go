// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package mcphost

import (
	"context"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/NVIDIA/NOCA/internal/relay"
	"github.com/modelcontextprotocol/go-sdk/auth"
	"github.com/modelcontextprotocol/go-sdk/oauthex"
)

// The SDK requires an exact metadata resource match. Some MCP services advertise
// a parent resource (often origin/) for an endpoint such as origin/mcp. Validate
// that binding before letting the SDK discover/exchange for the declared URI.
// This also preserves that exact URI in encrypted refresh state.
type resourceOAuth struct{ auth.OAuthHandler }

func (h resourceOAuth) Authorize(ctx context.Context, req *http.Request, resp *http.Response) error {
	resource, err := declaredResource(ctx, req.URL, resp.Header.Values("WWW-Authenticate"))
	if err != nil {
		_ = resp.Body.Close()
		return err
	}
	if resource != nil {
		req = req.Clone(req.Context())
		req.URL = resource
	}
	return h.OAuthHandler.Authorize(ctx, req, resp)
}

func declaredResource(ctx context.Context, endpoint *url.URL, headers []string) (*url.URL, error) {
	challenges, err := oauthex.ParseWWWAuthenticate(headers)
	if err != nil {
		return nil, relay.Failure("oauth_failed")
	}
	candidates := []string{}
	for _, challenge := range challenges {
		if s := challenge.Params["resource_metadata"]; s != "" {
			candidates = append(candidates, s)
		}
	}
	path := *endpoint
	path.RawQuery = ""
	path.Fragment = ""
	path.RawPath = ""
	path.Path = "/.well-known/oauth-protected-resource/" + strings.TrimLeft(endpoint.Path, "/")
	candidates = append(candidates, path.String())
	path.Path = "/.well-known/oauth-protected-resource"
	candidates = append(candidates, path.String())
	client := &http.Client{Transport: hostHTTPTransport, Timeout: 15 * time.Second, CheckRedirect: func(req *http.Request, via []*http.Request) error {
		if len(via) > 5 || !safeOAuthURL(req.URL) || req.URL.User != nil {
			return relay.Failure("oauth_failed")
		}
		return nil
	}}
	for _, candidate := range candidates {
		resource, found, err := fetchDeclaredResource(ctx, client, endpoint, candidate)
		if err != nil {
			return nil, err
		}
		if found {
			return resource, nil
		}
	}
	return nil, nil
}
func fetchDeclaredResource(ctx context.Context, client *http.Client, endpoint *url.URL, candidate string) (*url.URL, bool, error) {
	u, err := url.Parse(candidate)
	if err != nil || !safeOAuthURL(u) || u.User != nil || u.Fragment != "" {
		return nil, false, relay.Failure("oauth_failed")
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, candidate, nil)
	if err != nil {
		return nil, false, relay.Failure("oauth_failed")
	}
	resp, err := client.Do(req)
	if err != nil {
		return nil, false, relay.Failure("oauth_failed")
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode == 404 || resp.StatusCode == 405 {
		return nil, false, nil
	}
	if resp.StatusCode != 200 {
		return nil, false, relay.Failure("oauth_failed")
	}
	b, err := io.ReadAll(io.LimitReader(resp.Body, (1<<20)+1))
	if err != nil || len(b) > 1<<20 {
		return nil, false, relay.Failure("oauth_failed")
	}
	v, err := relay.Decode(b)
	if err != nil {
		return nil, false, relay.Failure("oauth_failed")
	}
	resource, err := url.Parse(relay.Text(relay.Object(v)["resource"]))
	if err != nil || !resourceContains(resource, endpoint) {
		return nil, false, relay.Failure("oauth_failed")
	}
	return resource, true, nil
}
func resourceContains(resource, endpoint *url.URL) bool {
	if resource.User != nil || resource.Fragment != "" || !sameOrigin(resource.String(), endpoint.String()) {
		return false
	}
	if resource.RawQuery != "" && resource.RawQuery != endpoint.RawQuery {
		return false
	}
	parent := strings.TrimRight(resource.EscapedPath(), "/")
	child := strings.TrimRight(endpoint.EscapedPath(), "/")
	return child == parent || strings.HasPrefix(child, parent+"/")
}

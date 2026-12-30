// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package router

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"testing/iotest"
	"time"
)

// ─── Helpers ──────────────────────────────────────────────────────────────────

func newTestProxy(cfg Config) *Proxy {
	return NewProxy(cfg)
}

func emptyConfig() Config {
	return Config{
		Listen:    "127.0.0.1:8090",
		Routes:    map[string]Route{},
		Providers: map[string]Provider{},
	}
}

// postJSON sends a POST request with a JSON body to the proxy and returns the recorder.
func postJSON(proxy *Proxy, path, body string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	proxy.ServeHTTP(w, req)
	return w
}

// getHealth sends a GET /health to the proxy and returns the recorder.
func getHealth(proxy *Proxy) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodGet, "/health", nil)
	w := httptest.NewRecorder()
	proxy.ServeHTTP(w, req)
	return w
}

// decodeBody unmarshals the response body into a map.
func decodeBody(t *testing.T, r *httptest.ResponseRecorder) map[string]any {
	t.Helper()
	var m map[string]any
	if err := json.NewDecoder(r.Body).Decode(&m); err != nil {
		t.Fatalf("decode response body: %v", err)
	}
	return m
}

// ─── Tests ────────────────────────────────────────────────────────────────────

func TestProxy_HealthEndpoint(t *testing.T) {
	cfg := Config{
		Listen: "127.0.0.1:8090",
		Routes: map[string]Route{
			"alias1": {Provider: "p1", Model: "m1", Timeout: 30},
			"alias2": {Provider: "p1", Model: "m2", Timeout: 30},
		},
		Providers: map[string]Provider{
			"p1": {Type: "openai", APIKeyEnv: "OPENAI_KEY"},
		},
	}
	proxy := newTestProxy(cfg)
	w := getHealth(proxy)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", w.Code)
	}

	body := decodeBody(t, w)

	if body["status"] != "ok" {
		t.Errorf("expected status ok, got %v", body["status"])
	}

	routes, _ := body["routes"].(float64)
	if int(routes) != 2 {
		t.Errorf("expected 2 routes, got %v", routes)
	}

	providers, _ := body["providers"].(float64)
	if int(providers) != 1 {
		t.Errorf("expected 1 provider, got %v", providers)
	}

	if _, ok := body["uptime"]; !ok {
		t.Error("expected uptime field in health response")
	}
}

func TestProxy_ProbeAlias(t *testing.T) {
	proxy := newTestProxy(emptyConfig())
	w := postJSON(proxy, "/v1/chat/completions", `{"model":"noca/_probe","messages":[]}`)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", w.Code)
	}

	body := decodeBody(t, w)

	if body["id"] != "probe" {
		t.Errorf("expected id=probe, got %v", body["id"])
	}
	if body["model"] != "noca/_probe" {
		t.Errorf("expected model=noca/_probe, got %v", body["model"])
	}

	choices, ok := body["choices"].([]any)
	if !ok || len(choices) == 0 {
		t.Fatal("expected non-empty choices array")
	}
	choice := choices[0].(map[string]any)
	message, ok := choice["message"].(map[string]any)
	if !ok {
		t.Fatal("expected message in choice")
	}
	if message["content"] != "pong" {
		t.Errorf("expected pong content, got %v", message["content"])
	}
	if choice["finish_reason"] != "stop" {
		t.Errorf("expected finish_reason=stop, got %v", choice["finish_reason"])
	}
}

func TestProxy_UnknownAlias(t *testing.T) {
	proxy := newTestProxy(emptyConfig())
	w := postJSON(proxy, "/v1/chat/completions", `{"model":"nonexistent-model","messages":[]}`)

	if w.Code != http.StatusNotFound {
		t.Fatalf("expected 404, got %d", w.Code)
	}

	body := decodeBody(t, w)
	errObj, ok := body["error"].(map[string]any)
	if !ok {
		t.Fatal("expected error object in response")
	}
	if errObj["code"] != "alias_not_found" {
		t.Errorf("expected code=alias_not_found, got %v", errObj["code"])
	}
	if errObj["type"] != "router_error" {
		t.Errorf("expected type=router_error, got %v", errObj["type"])
	}
}

func TestProxy_RecordsTelemetryAndServesMetrics(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = fmt.Fprintln(w, `{"id":"r","object":"chat.completion","choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}]}`)
	}))
	defer upstream.Close()
	t.Setenv("TEST_API_KEY", "sk-test-1234")

	cfg := Config{
		Listen: "127.0.0.1:8090",
		Routes: map[string]Route{
			"noca/planning": {Provider: "p1", Model: "gpt-x", Timeout: 30},
		},
		Providers: map[string]Provider{
			"p1": {Type: "openai", BaseURL: upstream.URL, APIKeyEnv: "TEST_API_KEY"},
		},
	}
	proxy := newTestProxy(cfg)

	if w := postJSON(proxy, "/v1/chat/completions", `{"model":"noca/planning","messages":[{"role":"user","content":"hi"}]}`); w.Code != http.StatusOK {
		t.Fatalf("inference status = %d", w.Code)
	}

	req := httptest.NewRequest(http.MethodGet, "/metrics", nil)
	w := httptest.NewRecorder()
	proxy.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("metrics status = %d", w.Code)
	}

	var snap TelemetrySnapshot
	if err := json.NewDecoder(w.Body).Decode(&snap); err != nil {
		t.Fatalf("decode metrics: %v", err)
	}
	if len(snap.Recent) != 1 {
		t.Fatalf("recent = %d, want 1", len(snap.Recent))
	}
	if snap.Recent[0].Alias != "noca/planning" || snap.Recent[0].Model != "gpt-x" || snap.Recent[0].Status != "ok" {
		t.Errorf("recent[0] = %#v", snap.Recent[0])
	}
	if len(snap.RouteMetrics["noca/planning"]) == 0 {
		t.Errorf("route_metrics missing planning series: %#v", snap.RouteMetrics)
	}
	if _, ok := snap.ProviderStats["p1"]; !ok {
		t.Errorf("provider_stats missing p1: %#v", snap.ProviderStats)
	}
}

func TestProxy_RoutesToMockUpstream(t *testing.T) {
	// Set up a mock upstream server.
	var gotAuth, gotModel string
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotAuth = r.Header.Get("Authorization")

		body, _ := io.ReadAll(r.Body)
		var payload map[string]any
		_ = json.Unmarshal(body, &payload)
		gotModel, _ = payload["model"].(string)

		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = fmt.Fprintln(w, `{"id":"resp1","object":"chat.completion","choices":[{"index":0,"message":{"role":"assistant","content":"hello"},"finish_reason":"stop"}]}`)
	}))
	defer upstream.Close()

	// Set the API key env var.
	t.Setenv("TEST_API_KEY", "sk-test-1234")

	cfg := Config{
		Listen: "127.0.0.1:8090",
		Routes: map[string]Route{
			"my-alias": {Provider: "myprovider", Model: "gpt-4-turbo", Timeout: 30},
		},
		Providers: map[string]Provider{
			"myprovider": {
				Type:      "openai",
				BaseURL:   upstream.URL,
				APIKeyEnv: "TEST_API_KEY",
			},
		},
	}
	proxy := newTestProxy(cfg)

	w := postJSON(proxy, "/v1/chat/completions", `{"model":"my-alias","messages":[{"role":"user","content":"hi"}]}`)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: body=%s", w.Code, w.Body.String())
	}

	// Verify the upstream received a valid Bearer token.
	if !strings.HasPrefix(gotAuth, "Bearer ") {
		t.Errorf("expected Bearer auth header, got %q", gotAuth)
	}
	if !strings.Contains(gotAuth, "sk-test-1234") {
		t.Errorf("expected API key in auth header, got %q", gotAuth)
	}

	// Verify the model was rewritten to the route's model.
	if gotModel != "gpt-4-turbo" {
		t.Errorf("expected upstream model=gpt-4-turbo, got %q", gotModel)
	}

	// Verify the response contains choices.
	body := decodeBody(t, w)
	choices, ok := body["choices"].([]any)
	if !ok || len(choices) == 0 {
		t.Fatal("expected non-empty choices in response")
	}
}

func TestProxy_ResponsesRoutesToResponsesUpstream(t *testing.T) {
	var gotPath, gotModel string
	var gotPayload map[string]any
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotPath = r.URL.Path
		body, _ := io.ReadAll(r.Body)
		_ = json.Unmarshal(body, &gotPayload)
		gotModel, _ = gotPayload["model"].(string)

		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = fmt.Fprintln(w, `{"id":"resp_123","object":"response","status":"completed","model":"upstream-model","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"hello"}]}]}`)
	}))
	defer upstream.Close()

	t.Setenv("RESPONSES_KEY", "sk-responses")
	cfg := Config{
		Listen: "127.0.0.1:8090",
		Routes: map[string]Route{
			"noca/general": {Provider: "p", Model: "upstream-responses-model", Timeout: 60},
		},
		Providers: map[string]Provider{
			"p": {Type: "openai", BaseURL: upstream.URL, APIKeyEnv: "RESPONSES_KEY"},
		},
	}
	proxy := newTestProxy(cfg)

	w := postJSON(proxy, "/v1/responses", `{"model":"noca/general","input":"hi","instructions":"be brief"}`)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: body=%s", w.Code, w.Body.String())
	}
	if gotPath != "/v1/responses" {
		t.Fatalf("upstream path = %q, want /v1/responses", gotPath)
	}
	if gotModel != "upstream-responses-model" {
		t.Fatalf("upstream model = %q, want route model", gotModel)
	}
	if gotPayload["input"] != "hi" {
		t.Fatalf("upstream input = %q, want Responses input preserved", gotPayload["input"])
	}
	if _, ok := gotPayload["messages"]; ok {
		t.Fatal("Responses request was translated into chat messages")
	}

	body := decodeBody(t, w)
	if body["object"] != "response" {
		t.Fatalf("response object = %q, want response", body["object"])
	}
}

func TestProxy_AnthropicRejectsResponsesBeforeUpstream(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Error("unsupported API reached upstream")
		w.WriteHeader(http.StatusInternalServerError)
	}))
	defer upstream.Close()
	// No API key: API validation must run before credential resolution too.
	proxy := newTestProxy(Config{
		Routes:    map[string]Route{"alias": {Provider: "claude", Model: "claude-sonnet-5-5"}},
		Providers: map[string]Provider{"claude": {Type: "anthropic", BaseURL: upstream.URL}},
	})
	for _, stream := range []bool{false, true} {
		w := postJSON(proxy, "/v1/responses", fmt.Sprintf(`{"model":"alias","input":"hi","stream":%t}`, stream))
		if w.Code != http.StatusBadRequest || !strings.Contains(w.Body.String(), "use /v1/chat/completions") {
			t.Fatalf("expected actionable 400, got %d: %s", w.Code, w.Body.String())
		}
	}
}

func TestProxy_ConfigReload(t *testing.T) {
	// Start with an empty config — any alias should 404.
	proxy := newTestProxy(emptyConfig())

	w1 := postJSON(proxy, "/v1/chat/completions", `{"model":"new-alias","messages":[]}`)
	if w1.Code != http.StatusNotFound {
		t.Fatalf("before reload: expected 404, got %d", w1.Code)
	}

	// Reload with a route added.
	t.Setenv("RELOAD_API_KEY", "sk-reload-key")

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = fmt.Fprintln(w, `{"id":"r2","object":"chat.completion","choices":[{"index":0,"message":{"role":"assistant","content":"reloaded"},"finish_reason":"stop"}]}`)
	}))
	defer upstream.Close()

	newCfg := Config{
		Listen: "127.0.0.1:8090",
		Routes: map[string]Route{
			"new-alias": {Provider: "newprovider", Model: "llama-3", Timeout: 30},
		},
		Providers: map[string]Provider{
			"newprovider": {
				Type:      "openai",
				BaseURL:   upstream.URL,
				APIKeyEnv: "RELOAD_API_KEY",
			},
		},
	}
	proxy.ReloadConfig(newCfg)

	// Health should now report 1 route, 1 provider.
	wh := getHealth(proxy)
	if wh.Code != http.StatusOK {
		t.Fatalf("health after reload: expected 200, got %d", wh.Code)
	}
	healthBody := decodeBody(t, wh)
	routes, _ := healthBody["routes"].(float64)
	if int(routes) != 1 {
		t.Errorf("after reload: expected 1 route, got %v", routes)
	}
	providers, _ := healthBody["providers"].(float64)
	if int(providers) != 1 {
		t.Errorf("after reload: expected 1 provider, got %v", providers)
	}

	// The alias should now route successfully.
	w2 := postJSON(proxy, "/v1/chat/completions", `{"model":"new-alias","messages":[{"role":"user","content":"hi"}]}`)
	if w2.Code != http.StatusOK {
		t.Fatalf("after reload: expected 200, got %d: body=%s", w2.Code, w2.Body.String())
	}
}

func TestProxy_XNOCAModelHeader(t *testing.T) {
	// The X-Model-Id header should override the body model field.
	// This lets sandbox code specify the real alias even when OpenShell
	// rewrites the body model to a fixed value.
	var gotModel string
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		var payload map[string]any
		_ = json.Unmarshal(body, &payload)
		gotModel, _ = payload["model"].(string)
		w.Header().Set("Content-Type", "application/json")
		_, _ = fmt.Fprintln(w, `{"id":"hdr","object":"chat.completion","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}`)
	}))
	defer upstream.Close()

	t.Setenv("HDR_KEY", "sk-hdr")

	cfg := Config{
		Listen: "127.0.0.1:8090",
		Routes: map[string]Route{
			"noca/reasoning": {Provider: "p", Model: "claude-opus", Timeout: 60},
			"noca/general":      {Provider: "p", Model: "nemotron", Timeout: 60},
		},
		Providers: map[string]Provider{
			"p": {Type: "openai", BaseURL: upstream.URL, APIKeyEnv: "HDR_KEY"},
		},
	}
	proxy := newTestProxy(cfg)

	// Body says "noca/general" but header says "noca/reasoning".
	// Router should use the header and route to claude-opus.
	req := httptest.NewRequest("POST", "/v1/chat/completions",
		strings.NewReader(`{"model":"noca/general","messages":[{"role":"user","content":"hi"}]}`))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-Model-Id", "noca/reasoning")
	w := httptest.NewRecorder()
	proxy.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	// The upstream should receive "claude-opus" (from noca/reasoning route),
	// not "nemotron" (from noca/general route).
	if gotModel != "claude-opus" {
		t.Errorf("upstream got model %q, want %q (routed via X-Model-Id header)", gotModel, "claude-opus")
	}
}

func TestProxy_XNOCAModelHeader_FallbackToBody(t *testing.T) {
	// Without the header, body model field is used as usual.
	var gotModel string
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		var payload map[string]any
		_ = json.Unmarshal(body, &payload)
		gotModel, _ = payload["model"].(string)
		w.Header().Set("Content-Type", "application/json")
		_, _ = fmt.Fprintln(w, `{"id":"fb","object":"chat.completion","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}`)
	}))
	defer upstream.Close()

	t.Setenv("FB_KEY", "sk-fb")

	cfg := Config{
		Listen: "127.0.0.1:8090",
		Routes: map[string]Route{
			"noca/general": {Provider: "p", Model: "nemotron", Timeout: 60},
		},
		Providers: map[string]Provider{
			"p": {Type: "openai", BaseURL: upstream.URL, APIKeyEnv: "FB_KEY"},
		},
	}
	proxy := newTestProxy(cfg)

	// No X-Model-Id header — should use body model.
	w := postJSON(proxy, "/v1/chat/completions", `{"model":"noca/general","messages":[{"role":"user","content":"hi"}]}`)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	if gotModel != "nemotron" {
		t.Errorf("upstream got model %q, want %q (fallback to body)", gotModel, "nemotron")
	}
}

func TestProxy_StreamingUpstreamError(t *testing.T) {
	// When stream:true is requested but the upstream returns a non-2xx error,
	// the proxy should NOT use SSE framing. It should pass through the JSON
	// error body with the upstream's status code and content-type.
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusTooManyRequests)
		_, _ = fmt.Fprintln(w, `{"error":{"message":"rate limited","type":"rate_limit_error"}}`)
	}))
	defer upstream.Close()

	t.Setenv("STREAM_ERR_KEY", "sk-stream-err")
	cfg := Config{
		Listen: "127.0.0.1:8090",
		Routes: map[string]Route{
			"test-alias": {Provider: "p", Model: "m", Timeout: 60},
		},
		Providers: map[string]Provider{
			"p": {Type: "openai", BaseURL: upstream.URL, APIKeyEnv: "STREAM_ERR_KEY"},
		},
	}
	proxy := newTestProxy(cfg)

	// Request with stream: true
	w := httptest.NewRecorder()
	req := httptest.NewRequest("POST", "/v1/chat/completions",
		strings.NewReader(`{"model":"test-alias","stream":true,"messages":[{"role":"user","content":"hi"}]}`))
	req.Header.Set("Content-Type", "application/json")
	proxy.ServeHTTP(w, req)

	// Should get 429, not 200
	if w.Code != http.StatusTooManyRequests {
		t.Fatalf("expected 429, got %d", w.Code)
	}

	// Content-Type should be application/json, NOT text/event-stream
	ct := w.Header().Get("Content-Type")
	if strings.Contains(ct, "event-stream") {
		t.Errorf("Content-Type should not be event-stream for error, got: %s", ct)
	}

	// Body should contain the error message, not be empty
	body := w.Body.String()
	if !strings.Contains(body, "rate limited") {
		t.Errorf("error body should pass through, got: %s", body)
	}
}

func TestProxy_BufferedResponseLimit(t *testing.T) {
	const (
		chat   = `{"model":"chat","messages":[]}`
		stream = `{"model":"chat","messages":[],"stream":true}`
		parser = `{"model":"parser","image":"image-data"}`
	)
	for _, tc := range []struct {
		name, request        string
		size, upstream, want int
	}{
		{"below", chat, maxResponseBody - 1, 200, 200},
		{"exact", chat, maxResponseBody, 200, 200},
		{"oversized", chat, maxResponseBody + 1, 200, 502},
		{"parser exact", parser, maxResponseBody, 200, 200},
		{"parser oversized", parser, maxResponseBody + 1, 200, 502},
		{"parser error", parser, maxResponseBody + 1, 400, 502},
		{"stream error", stream, maxResponseBody + 1, 429, 502},
		{"successful stream", stream, maxResponseBody + 1, 200, 200},
	} {
		t.Run(tc.name, func(t *testing.T) {
			data := bytes.Repeat([]byte{'x'}, tc.size)
			contentType := jsonContentType
			if tc.request == stream && tc.upstream == http.StatusOK {
				contentType = "text/event-stream"
				copy(data, "data: ")
				copy(data[len(data)-2:], "\n\n")
			} else {
				copy(data, `{"text":"`)
				copy(data[len(data)-2:], `"}`)
			}
			var calls atomic.Int32
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				calls.Add(1)
				w.Header().Set(contentTypeHeader, contentType)
				w.WriteHeader(tc.upstream)
				// Send a chunked response so the router cannot rely on Content-Length.
				w.(http.Flusher).Flush()
				_, _ = w.Write(data)
			}))
			defer upstream.Close()

			p := newTestProxy(Config{
				Routes: map[string]Route{
					"chat":   {Provider: "fixture", Model: "chat"},
					"parser": {Provider: "fixture", Model: "parser", Capability: CapabilityParser},
				},
				Providers: map[string]Provider{"fixture": {Type: "local", BaseURL: upstream.URL}},
			})
			w := postJSON(p, "/v1/completions", tc.request)
			if calls.Load() != 1 {
				t.Fatalf("upstream calls = %d, want 1", calls.Load())
			}
			checkResponseLimit(t, p, w, tc.want, data)
		})
	}
}

func checkResponseLimit(t *testing.T, p *Proxy, w *httptest.ResponseRecorder, want int, data []byte) {
	t.Helper()
	if w.Code != want {
		t.Fatalf("status %d, want %d", w.Code, want)
	}
	recent := p.tel.snapshot(time.Now()).Recent
	if len(recent) != 1 || recent[0].Status != statusLabel(want) {
		t.Fatalf("unexpected telemetry: %+v", recent)
	}
	if want == http.StatusBadGateway {
		if got := w.Header().Get("X-NOCA-Router-Error"); got != "response_too_large" {
			t.Errorf("unexpected router error header %q", got)
		}
		errObj, _ := decodeBody(t, w)["error"].(map[string]any)
		if errObj["code"] != "upstream_error" {
			t.Errorf("unexpected error code: %v", errObj["code"])
		}
	} else if !bytes.Equal(w.Body.Bytes(), data) {
		t.Errorf("response changed: got %d bytes, want %d", w.Body.Len(), len(data))
	}
}

func TestBufferedOverflowWithFinalReadError(t *testing.T) {
	// Readers may return the last bytes and a non-EOF error in the same call.
	reader := iotest.DataErrReader(io.MultiReader(
		bytes.NewReader(make([]byte, maxResponseBody+1)), iotest.ErrReader(io.ErrUnexpectedEOF),
	))
	w := httptest.NewRecorder()
	body, ok := readUpstreamBody(w, reader, "failed to read upstream response")
	if ok || body != nil || w.Code != http.StatusBadGateway {
		t.Fatalf("unexpected response: ok=%t, bytes=%d, status=%d", ok, len(body), w.Code)
	}
	if got := w.Header().Get("X-NOCA-Router-Error"); got != "response_too_large" {
		t.Fatalf("overflow must remain non-retryable, got header %q", got)
	}
}

func TestForwardInferenceResponseReadFailure(t *testing.T) {
	w := httptest.NewRecorder()
	reader := io.MultiReader(strings.NewReader("partial"), iotest.ErrReader(io.ErrUnexpectedEOF))
	resp := &http.Response{StatusCode: http.StatusOK, Body: io.NopCloser(reader)}
	forwardInferenceResponse(w, resp, &OpenAITranslator{})
	if got := w.Header().Get("X-NOCA-Router-Error"); got != "" {
		t.Errorf("read failure must remain retryable, got router error header %q", got)
	}
	errObj, _ := decodeBody(t, w)["error"].(map[string]any)
	if w.Code != http.StatusBadGateway || errObj["code"] != "upstream_error" || errObj["message"] != "failed to read upstream response" {
		t.Errorf("response = %d, error = %v", w.Code, errObj)
	}
}

func TestProxy_ParserRoutePostsToProviderBaseURL(t *testing.T) {
	var gotPath, gotAuth string
	var gotPayload map[string]any
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotPath = r.URL.Path
		gotAuth = r.Header.Get("Authorization")
		body, _ := io.ReadAll(r.Body)
		_ = json.Unmarshal(body, &gotPayload)
		w.Header().Set("Content-Type", "application/json")
		_, _ = fmt.Fprintln(w, `{"omni_parser":{"parsed_content_list":[{"type":"button","content":"OK"}]},"latency":1.5}`)
	}))
	defer upstream.Close()

	t.Setenv("NVCF_TEST_KEY", "nvapi-test")
	cfg := Config{
		Listen: "127.0.0.1:8090",
		Routes: map[string]Route{
			"noca/parser": {
				Provider:   "nvcf-parser",
				Model:      "omni-parser",
				Capability: CapabilityParser,
				Timeout:    30,
			},
		},
		Providers: map[string]Provider{
			"nvcf-parser": {Type: "nvcf", BaseURL: upstream.URL + "/v2/nvcf/pexec/functions/test-fn", APIKeyEnv: "NVCF_TEST_KEY"},
		},
	}
	proxy := newTestProxy(cfg)

	w := postJSON(proxy, "/v1/completions", `{"model":"noca/parser","image":"base64-image"}`)
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", w.Code, w.Body.String())
	}
	if gotPath != "/v2/nvcf/pexec/functions/test-fn" {
		t.Fatalf("upstream path = %q, want full provider base_url path", gotPath)
	}
	if gotAuth != "Bearer nvapi-test" {
		t.Fatalf("Authorization = %q, want bearer token", gotAuth)
	}
	if gotPayload["image"] != "base64-image" {
		t.Fatalf("upstream payload = %#v, want image only", gotPayload)
	}
	if strings.Contains(w.Body.String(), "OK") == false {
		t.Fatalf("parser response did not pass through: %s", w.Body.String())
	}
}

func TestProxy_InferenceRejectsParserCapability(t *testing.T) {
	cfg := Config{
		Listen: "127.0.0.1:8090",
		Routes: map[string]Route{
			"noca/parser": {
				Provider:   "p",
				Model:      "omni-parser",
				Capability: CapabilityParser,
				Timeout:    30,
			},
		},
		Providers: map[string]Provider{
			"p": {Type: "local", BaseURL: "http://localhost:9999"},
		},
	}
	proxy := newTestProxy(cfg)

	w := postJSON(proxy, "/v1/chat/completions", `{"model":"noca/parser","messages":[]}`)
	if w.Code != http.StatusBadRequest {
		t.Fatalf("expected 400, got %d: %s", w.Code, w.Body.String())
	}
	body := decodeBody(t, w)
	errObj := body["error"].(map[string]any)
	if errObj["code"] != "capability_mismatch" {
		t.Fatalf("error code = %v, want capability_mismatch", errObj["code"])
	}
}

func TestProxy_ParserRequiresImage(t *testing.T) {
	cfg := Config{
		Listen: "127.0.0.1:8090",
		Routes: map[string]Route{
			"noca/parser": {
				Provider:   "p",
				Model:      "omni-parser",
				Capability: CapabilityParser,
				Timeout:    30,
			},
		},
		Providers: map[string]Provider{
			"p": {Type: "local", BaseURL: "http://localhost:9999"},
		},
	}
	proxy := newTestProxy(cfg)
	w := postJSON(proxy, "/v1/completions", `{"model":"noca/parser"}`)
	if w.Code != http.StatusBadRequest {
		t.Fatalf("expected 400, got %d", w.Code)
	}
	body := decodeBody(t, w)
	errObj := body["error"].(map[string]any)
	if errObj["code"] != "bad_request" {
		t.Fatalf("error code = %v, want bad_request", errObj["code"])
	}
}

// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package router

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
)

type guardrailCalls struct {
	upstream atomic.Int32
	mu       sync.Mutex
	inputs   []string
}

func (c *guardrailCalls) recordInput(input string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.inputs = append(c.inputs, input)
}

func (c *guardrailCalls) takeInputs() []string {
	c.mu.Lock()
	defer c.mu.Unlock()
	inputs := c.inputs
	c.inputs = nil
	return inputs
}

func newGuardrailsTestProxy(t *testing.T, calls *guardrailCalls) *Proxy {
	t.Helper()
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.upstream.Add(1)
		var request struct{ Stream bool }
		if err := json.NewDecoder(r.Body).Decode(&request); err != nil {
			t.Errorf("decode upstream request: %v", err)
		}
		if request.Stream {
			w.Header().Set(contentTypeHeader, "text/event-stream")
			_, _ = w.Write([]byte("data: [DONE]\n\n"))
			return
		}
		w.Header().Set(contentTypeHeader, jsonContentType)
		_, _ = w.Write([]byte(`{"id":"r","object":"chat.completion","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}`))
	}))
	t.Cleanup(upstream.Close)
	guardrails := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/checks" {
			t.Errorf("guardrails path = %q", r.URL.Path)
		}
		var body struct {
			Model    string `json:"model"`
			Messages []struct {
				Content string `json:"content"`
			} `json:"messages"`
			Guardrails struct {
				ConfigID  string   `json:"config_id"`
				RailTypes []string `json:"rail_types"`
			} `json:"guardrails"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Errorf("decode check: %v", err)
		}
		if len(body.Messages) != 1 || body.Model != "safety-model" || body.Guardrails.ConfigID != "noca-input" || len(body.Guardrails.RailTypes) != 1 || body.Guardrails.RailTypes[0] != "input" {
			t.Errorf("unexpected guardrails request: %+v", body)
			return
		}
		input := body.Messages[0].Content
		calls.recordInput(input)
		status := testGuardrailsStatus(input)
		_ = json.NewEncoder(w).Encode(map[string]string{"status": status, "content": input})
	}))
	t.Cleanup(guardrails.Close)
	return NewProxy(Config{
		Routes: map[string]Route{
			"alias":  {Provider: "local", Model: "model", Timeout: 30},
			"parser": {Provider: "local", Model: "omni-parser", Capability: CapabilityParser},
		},
		Providers:  map[string]Provider{"local": {Type: "local", BaseURL: upstream.URL}},
		Guardrails: GuardrailsConfig{Enabled: true, URL: guardrails.URL, ConfigID: "noca-input", Model: "safety-model", TimeoutSeconds: 2},
	})
}

func TestGuardrailsPreflight(t *testing.T) {
	var calls guardrailCalls
	proxy := newGuardrailsTestProxy(t, &calls)
	cases := []struct {
		name, path, body string
		wantCode         int
		wantUpstream     int32
		wantInputs       []string
	}{
		{"chat allowed", "/v1/chat/completions", `{"model":"alias","messages":[{"role":"user","content":"hello"}]}`, 200, 1, []string{"hello"}},
		{"chat blocked", "/v1/chat/completions", `{"model":"alias","stream":true,"messages":[{"role":"user","content":"block me"}]}`, 403, 0, []string{"block me"}},
		{"responses allowed", "/v1/responses", `{"model":"alias","input":[{"role":"user","content":[{"type":"input_text","text":"responses hello"}]}]}`, 200, 1, []string{"responses hello"}},
		{"responses blocked", "/v1/responses", `{"model":"alias","input":"block me"}`, 403, 0, []string{"block me"}},
		{"legacy allowed", "/v1/completions", `{"model":"alias","prompt":"hello"}`, 200, 1, []string{"hello"}},
		{"legacy blocked", "/v1/completions", `{"model":"alias","prompt":"block me","stream":true}`, 403, 0, []string{"block me"}},
		{"legacy messages", "/v1/completions", `{"model":"alias","messages":[{"role":"user","content":"block me"}]}`, 403, 0, []string{"block me"}},
		{"legacy messages allowed", "/v1/completions", `{"model":"alias","messages":[{"role":"user","content":"hello"}]}`, 200, 1, []string{"hello"}},
		{"legacy blocked first", "/v1/completions", `{"model":"alias","prompt":["block me","last"]}`, 403, 0, []string{"block me"}},
		{"legacy blocked last", "/v1/completions", `{"model":"alias","prompt":["first","block me"]}`, 403, 0, []string{"first", "block me"}},
		{"legacy blocked stream", "/v1/completions", `{"model":"alias","prompt":["first","block me","last"],"stream":true}`, 403, 0, []string{"first", "block me"}},
		{"legacy batch modified", "/v1/completions", `{"model":"alias","prompt":["first","modify me"]}`, 503, 0, []string{"first", "modify me"}},
		{"legacy allowed batch suffix", "/v1/completions", `{"model":"alias","prompt":["first","last"],"suffix":"tail"}`, 200, 1, []string{"first\ntail", "last\ntail"}},
		{"legacy batch suffix", "/v1/completions", `{"model":"alias","prompt":["block me","last"],"suffix":"tail"}`, 403, 0, []string{"block me\ntail"}},
		{"legacy suffix", "/v1/completions", `{"model":"alias","prompt":"prefix","suffix":"block me"}`, 403, 0, []string{"prefix\nblock me"}},
		{"legacy modified", "/v1/completions", `{"model":"alias","prompt":"modify me"}`, 503, 0, []string{"modify me"}},
		{"legacy token IDs", "/v1/completions", `{"model":"alias","prompt":[1,2]}`, 400, 0, nil},
		{"legacy mixed batch", "/v1/completions", `{"model":"alias","prompt":["ok",null]}`, 400, 0, nil},
		{"legacy empty batch", "/v1/completions", `{"model":"alias","prompt":[]}`, 400, 0, nil},
		{"legacy missing input", "/v1/completions", `{"model":"alias"}`, 400, 0, nil},
		{"legacy ambiguous", "/v1/completions", `{"model":"alias","prompt":"hello","messages":[]}`, 400, 0, nil},
		{"legacy unsupported input", "/v1/completions", `{"model":"alias","prompt":"hello","input":"other"}`, 400, 0, nil},
		{"legacy invalid suffix", "/v1/completions", `{"model":"alias","prompt":"hello","suffix":[1]}`, 400, 0, nil},
		{"legacy suffix with messages", "/v1/completions", `{"model":"alias","messages":[],"suffix":"hello"}`, 400, 0, nil},
		{"modified rejected", "/v1/chat/completions", `{"model":"alias","messages":[{"role":"user","content":"modify me"}]}`, 503, 0, []string{"modify me"}},
		{"multimodal rejected", "/v1/chat/completions", `{"model":"alias","messages":[{"role":"user","content":[{"type":"image_url","image_url":{"url":"https://example.invalid/a"}}]}]}`, 400, 0, nil},
		{"probe bypass", "/v1/chat/completions", `{"model":"noca/_probe","messages":[]}`, 200, 0, nil},
		{"legacy probe", "/v1/completions", `{"model":"noca/_probe","prompt":"block me"}`, 200, 0, nil},
		{"parser", "/v1/completions", `{"model":"parser","image":"fixture"}`, 200, 1, nil},
		{"embeddings", "/v1/embeddings", `{"model":"alias","input":"hello"}`, 200, 1, nil},
		{"tool continuation", "/v1/chat/completions", `{"model":"alias","messages":[{"role":"tool","content":"result"}]}`, 200, 1, nil},
		{"chat streaming", "/v1/chat/completions", `{"model":"alias","messages":[{"role":"user","content":"hello"}],"stream":true}`, 200, 1, []string{"hello"}},
		{"responses streaming", "/v1/responses", `{"model":"alias","input":"hello","stream":true}`, 200, 1, []string{"hello"}},
		{"legacy streaming", "/v1/completions", `{"model":"alias","prompt":["hello","world"],"stream":true}`, 200, 1, []string{"hello", "world"}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			calls.upstream.Store(0)
			response := postJSON(proxy, tc.path, tc.body)
			inputs := calls.takeInputs()
			if response.Code != tc.wantCode || calls.upstream.Load() != tc.wantUpstream || !slices.Equal(inputs, tc.wantInputs) {
				t.Fatalf("code=%d upstream=%d inputs=%q want inputs=%q body=%s", response.Code, calls.upstream.Load(), inputs, tc.wantInputs, response.Body.String())
			}
			assertGuardrailsStream(t, tc.body, response)
		})
	}
}

func assertGuardrailsStream(t *testing.T, body string, response *httptest.ResponseRecorder) {
	t.Helper()
	var request struct{ Stream bool }
	if err := json.Unmarshal([]byte(body), &request); err != nil {
		t.Fatal(err)
	}
	if !request.Stream || response.Code != http.StatusOK {
		return
	}
	if response.Header().Get(contentTypeHeader) != "text/event-stream" || response.Body.String() != "data: [DONE]\n\n" {
		t.Fatalf("expected streamed response, got %v %q", response.Header(), response.Body.String())
	}
}

func testGuardrailsStatus(input string) string {
	// Exact decisions expose accidental concatenation of independent prompts.
	switch input {
	case "block me", "prefix\nblock me", "block me\ntail":
		return "blocked"
	case "modify me":
		return "modified"
	}
	return "passed"
}

func TestGuardrailsBatchLimits(t *testing.T) {
	pair := []string{"a", "b"}
	blanks := []string{"", " "}
	full := strings.Split(strings.Repeat("x", maxGuardrailChecks), "")
	for _, tc := range []struct {
		name    string
		prompts []string
		suffix  string
		decoded bool
		budget  int
		want    []string
		wantErr bool
	}{
		{"exact check limit", full, "", false, len(full), full, false},
		{"repeated suffix and newline fit", pair, "尾", false, 10, pair, false},
		{"repeated suffix one byte over", pair, "尾", false, 9, nil, true},
		{"plain blanks cost nothing", blanks, " ", false, 0, nil, false},
		{"nonblank suffix requires checks", blanks, "x", false, 5, blanks, false},
		{"decoded whitespace requires checks", blanks, "", true, 1, blanks, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			inputs := guardrailInputs{prompts: tc.prompts, suffix: tc.suffix}
			got, err := inputs.promptsToCheck(t.Context(), tc.decoded, tc.budget)
			if (err != nil) != tc.wantErr || !slices.Equal(got, tc.want) {
				t.Fatalf("promptsToCheck() = %q, %v, want %q, error %t", got, err, tc.want, tc.wantErr)
			}
		})
	}
}

func TestGuardrailsBatchPreflightStopsBeforeDispatch(t *testing.T) {
	for _, tc := range []struct {
		name   string
		body   string
		cancel bool
		want   int
	}{
		{"too many checks", `{"model":"alias","prompt":[` + strings.Repeat(`"hi",`, maxGuardrailChecks) + `"last"]}`, false, 400},
		{"cancelled blank batch", `{"model":"alias","prompt":["","  "],"suffix":" "}`, true, 503},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var calls guardrailCalls
			proxy := newGuardrailsTestProxy(t, &calls)
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			if tc.cancel {
				cancel()
			}
			r := httptest.NewRequestWithContext(ctx, http.MethodPost, "/v1/completions", strings.NewReader(tc.body))
			w := httptest.NewRecorder()
			proxy.ServeHTTP(w, r)
			if w.Code != tc.want || calls.upstream.Load() != 0 || len(calls.takeInputs()) != 0 {
				t.Fatalf("expected HTTP %d with no policy or model calls, got HTTP %d", tc.want, w.Code)
			}
		})
	}
}

func TestGuardrailsFailsClosed(t *testing.T) {
	var upstreamCalls atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { upstreamCalls.Add(1) }))
	defer upstream.Close()
	for _, response := range []string{`{"status":"unknown","content":"hello"}`, `{"status":"passed"}`, `{"status":"passed","content":"different"}`, `not json`} {
		guardrails := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write([]byte(response)) }))
		proxy := NewProxy(Config{
			Routes:     map[string]Route{"alias": {Provider: "local", Model: "model", Timeout: 30}},
			Providers:  map[string]Provider{"local": {Type: "local", BaseURL: upstream.URL}},
			Guardrails: GuardrailsConfig{Enabled: true, URL: guardrails.URL, ConfigID: "input", Model: "safety", TimeoutSeconds: 1},
		})
		got := postJSON(proxy, "/v1/chat/completions", `{"model":"alias","messages":[{"role":"user","content":"hello"}]}`)
		if got.Code != http.StatusServiceUnavailable || upstreamCalls.Load() != 0 {
			t.Fatalf("response=%q code=%d upstream=%d", response, got.Code, upstreamCalls.Load())
		}
		guardrails.Close()
	}
}

func TestGuardrailsUnavailableFailsClosed(t *testing.T) {
	var upstreamCalls atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { upstreamCalls.Add(1) }))
	defer upstream.Close()
	guardrails := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	url := guardrails.URL
	guardrails.Close()
	cfg := Config{
		Routes:     map[string]Route{"alias": {Provider: "local", Model: "model", Timeout: 30}},
		Providers:  map[string]Provider{"local": {Type: "local", BaseURL: upstream.URL}},
		Guardrails: GuardrailsConfig{Enabled: true, URL: url, ConfigID: "input", Model: "safety", TimeoutSeconds: 1},
	}
	proxy := NewProxy(cfg)
	for path, body := range map[string]string{
		"/v1/chat/completions": `{"model":"alias","messages":[{"role":"user","content":"hello"}]}`,
		"/v1/responses":        `{"model":"alias","input":"hello"}`,
		"/v1/completions":      `{"model":"alias","prompt":"hello"}`,
	} {
		t.Run(path, func(t *testing.T) {
			upstreamCalls.Store(0)
			got := postJSON(proxy, path, body)
			if got.Code != http.StatusServiceUnavailable || upstreamCalls.Load() != 0 {
				t.Fatalf("code=%d upstream=%d", got.Code, upstreamCalls.Load())
			}
		})
	}
	cfg.Guardrails.Enabled = false
	proxy.ReloadConfig(cfg)
	upstreamCalls.Store(0)
	got := postJSON(proxy, "/v1/completions", `{"model":"alias","prompt":[1,2]}`)
	if got.Code != http.StatusOK || upstreamCalls.Load() != 1 {
		t.Fatalf("guardrails disabled: code=%d upstream=%d", got.Code, upstreamCalls.Load())
	}
}

func TestGuardrailsDoesNotFollowRedirect(t *testing.T) {
	var targetCalls atomic.Int32
	target := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { targetCalls.Add(1) }))
	defer target.Close()
	guardrails := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, target.URL, http.StatusTemporaryRedirect)
	}))
	defer guardrails.Close()
	proxy := NewProxy(Config{
		Routes:     map[string]Route{"alias": {Provider: "local", Model: "model", Timeout: 30}},
		Providers:  map[string]Provider{"local": {Type: "local", BaseURL: target.URL}},
		Guardrails: GuardrailsConfig{Enabled: true, URL: guardrails.URL, ConfigID: "input", Model: "safety", TimeoutSeconds: 1},
	})
	got := postJSON(proxy, "/v1/chat/completions", `{"model":"alias","messages":[{"role":"user","content":"hello"}]}`)
	if got.Code != http.StatusServiceUnavailable || targetCalls.Load() != 0 {
		t.Fatalf("code=%d redirected/upstream calls=%d", got.Code, targetCalls.Load())
	}
}

func TestGuardrailsUserInputIncludesHistory(t *testing.T) {
	chat, err := guardrailsUserInputs("/v1/chat/completions", map[string]any{
		"messages": []any{
			map[string]any{"role": "user", "content": "first user request"},
			map[string]any{"role": "assistant", "content": "answer"},
			map[string]any{"role": "user", "content": "second user request"},
		},
	})
	if err != nil || len(chat.prompts) != 1 || chat.prompts[0] != "first user request\nsecond user request" {
		t.Fatalf("chat input = %q, err = %v", chat.prompts, err)
	}
	responses, err := guardrailsUserInputs("/v1/responses", map[string]any{
		"input": []any{
			map[string]any{"role": "user", "content": []any{map[string]any{"type": "input_text", "text": "first"}}},
			map[string]any{"type": "function_call_output", "output": "tool result"},
			map[string]any{"role": "user", "content": "second"},
		},
	})
	if err != nil || len(responses.prompts) != 1 || responses.prompts[0] != "first\nsecond" {
		t.Fatalf("responses input = %q, err = %v", responses.prompts, err)
	}
}

func TestGuardrailsConfigValidation(t *testing.T) {
	cfg := emptyConfig()
	cfg.Guardrails = GuardrailsConfig{Enabled: true, URL: "http://127.0.0.1:8000", ConfigID: "input", Model: "safety"}
	cfg.applyDefaults()
	if cfg.Guardrails.TimeoutSeconds != 5 || cfg.Validate() != nil {
		t.Fatalf("defaulted guardrails = %+v, validation = %v", cfg.Guardrails, cfg.Validate())
	}
	cfg.Guardrails.URL = "file:///tmp/unsafe"
	if cfg.Validate() == nil {
		t.Fatal("expected invalid URL to fail validation")
	}
}

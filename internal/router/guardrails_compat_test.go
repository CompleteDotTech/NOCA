// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package router

import (
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"testing/iotest"
)

// Small .tiktoken fixture. The last two ranks split a UTF-8 character.
const testRanks = "SGVsbG8= 0\nIA== 1\nd29ybGQ= 2\nYmxvY2sgbWU= 3\n6Q== 4\nm6o= 5\n"

func tokenConfig(t *testing.T, base Config, ranks string) (Config, string) {
	t.Helper()
	dir := t.TempDir()
	file := filepath.Join(dir, "fixture.tiktoken")
	if err := os.WriteFile(file, []byte(ranks), 0600); err != nil {
		t.Fatal(err)
	}
	config := filepath.Join(dir, "router.yaml")
	body := fmt.Sprintf("tokenizers:\n  local:\n    model:\n      file: %q\n      sha256: %q\n", file, fmt.Sprintf("%x", sha256.Sum256([]byte(ranks))))
	if err := os.WriteFile(config, []byte(body), 0600); err != nil {
		t.Fatal(err)
	}
	cfg, err := LoadConfig(config)
	if err != nil {
		t.Fatal(err)
	}
	cfg.Routes, cfg.Providers, cfg.Guardrails = base.Routes, base.Providers, base.Guardrails
	return cfg, file
}

func TestGuardrailsTokenCompatibility(t *testing.T) {
	for _, tc := range []struct {
		name, prompt string
		inputs       []string
		forward      string
		code         int
	}{
		{"whitespace", "[1]", []string{" "}, `" "`, 200},
		{"sequence", "[0,1,2]", []string{"Hello world"}, `"Hello world"`, 200},
		{"batch", "[[0],[4,5]]", []string{"Hello", "雪"}, `["Hello","雪"]`, 200},
		{"blocked batch", "[[0],[3]]", []string{"Hello", "block me"}, "", 403},
		{"blocked", "[3]", []string{"block me"}, "", 403},
		{"unknown", "[0,9]", nil, "", 400},
		{"mixed batch", "[[0],2]", nil, "", 400},
		{"empty sequence", "[[0],[]]", nil, "", 400},
		{"invalid utf8", "[4]", nil, "", 400},
		{"null token", "[0,null]", nil, "", 400},
		{"negative", "[-1]", nil, "", 400},
		{"overflow", "[4294967296]", nil, "", 400},
		{"fraction", "[1.00000000000000001]", nil, "", 400},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var calls guardrailCalls
			proxy := newGuardrailsTestProxy(t, &calls)
			cfg, _ := tokenConfig(t, proxy.config, testRanks)
			var model atomic.Value
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.upstream.Add(1)
				var req struct{ Prompt json.RawMessage }
				if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
					t.Error(err)
				}
				model.Store(string(req.Prompt))
				_, _ = w.Write([]byte("{}"))
			}))
			t.Cleanup(upstream.Close)
			cfg.Providers["local"] = Provider{Type: "local", BaseURL: upstream.URL}
			proxy.ReloadConfig(cfg)
			w := postJSON(proxy, "/v1/completions", `{"model":"alias","prompt":`+tc.prompt+`}`)
			if w.Code != tc.code {
				t.Fatalf("status %d, want %d", w.Code, tc.code)
			}
			assertTokenCalls(t, &calls, tc.inputs, tc.forward, model.Load())
		})
	}
}

func assertTokenCalls(t *testing.T, calls *guardrailCalls, inputs []string, forward string, model any) {
	t.Helper()
	if got := calls.takeInputs(); !slices.Equal(got, inputs) {
		t.Fatalf("policy inputs=%q, want %q", got, inputs)
	}
	if forward == "" {
		if calls.upstream.Load() != 0 {
			t.Fatal("unexpected model call")
		}
	} else if calls.upstream.Load() != 1 || model != forward {
		t.Fatal("approved text changed before model call")
	}
}

func TestGuardrailsLargeEcho(t *testing.T) {
	var calls guardrailCalls
	proxy := newGuardrailsTestProxy(t, &calls)
	text := strings.Repeat("a", 1<<20)
	w := postJSON(proxy, "/v1/completions", `{"model":"alias","prompt":"`+text+`"}`)
	if w.Code != 200 || !slices.Equal(calls.takeInputs(), []string{text}) || calls.upstream.Load() != 1 {
		t.Fatalf("full approved input should be forwarded once, status=%d", w.Code)
	}
}

func TestGuardrailsTokenSnapshot(t *testing.T) {
	var calls guardrailCalls
	proxy := newGuardrailsTestProxy(t, &calls)
	cfg, file := tokenConfig(t, proxy.config, testRanks)
	proxy.ReloadConfig(cfg)
	request := func(prompt string, want int) {
		t.Helper()
		w := postJSON(proxy, "/v1/completions", `{"model":"alias","prompt":`+prompt+`}`)
		if w.Code != want {
			t.Fatalf("status %d, want %d", w.Code, want)
		}
	}
	if err := os.WriteFile(file, []byte("QQ== 0\n"), 0600); err != nil {
		t.Fatal(err)
	}
	request("[0]", 200)
	if !slices.Equal(calls.takeInputs(), []string{"Hello"}) {
		t.Fatal("live vocabulary changed outside a reload")
	}
	// Even reusing a previously prepared snapshot must discard a removed binding.
	unbound := proxy.config
	unbound.Tokenizers = nil
	proxy.ReloadConfig(unbound)
	request("[0]", 400)
	proxy.ReloadConfig(cfg)
	request("[0]", 503)
	request(`"still works"`, 200)
	if !slices.Equal(calls.takeInputs(), []string{"still works"}) || calls.upstream.Load() != 2 {
		t.Fatal("unverified input was dispatched")
	}
}

func TestGuardrailsTokenLimits(t *testing.T) {
	v := tokenVocabulary{ranks: parseRanks([]byte(testRanks))}
	seq := []any{json.Number("0")}
	for _, tc := range []struct {
		name string
		data []any
		size int
	}{
		{"single", seq, 5}, {"batch", []any{seq, seq}, 10},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for _, delta := range []int{-1, 0, 1} {
				_, err := v.decode(tc.data, tc.size+delta)
				if (err != nil) != (delta < 0) {
					t.Fatal("incorrect decoded byte limit")
				}
			}
		})
	}
	for _, bad := range []string{"", "not-base64 0", "QQ== 1\nQg== 1", "QQ== 0\nQQ== 1", "QQ== -1", "QQ== 0 extra"} {
		if parseRanks([]byte(bad)) != nil {
			t.Fatal("malformed vocabulary accepted")
		}
	}
}

func TestGuardrailsResponseBoundary(t *testing.T) {
	const ok = `{"status":"passed","content":"test"}`
	for _, tc := range []struct {
		name, body string
		allowed    bool
	}{
		{"shorter", ok, true}, {"exact", ok + " ", true}, {"oversized prefix", ok + "  ", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, err := decodeGuardrailsResult(strings.NewReader(tc.body), "test", int64(len(ok)+1))
			if (err == nil) != tc.allowed {
				t.Fatal("incorrect response bound")
			}
		})
	}
	for _, bad := range []string{ok + "{}", ok + "x", ok + "\xff",
		`{"status":"blocked","Status":"passed","content":"test"}`,
		`{"status":"passed","content":"changed","content":"test"}`,
		`{"status":"passed","content":null}`,
		`{"status":"passed","content":"tesT"}`,
	} {
		if _, err := decodeGuardrailsResult(strings.NewReader(bad), "test", 1024); err == nil {
			t.Fatal("invalid policy reply accepted")
		}
	}
	broken := io.MultiReader(strings.NewReader(ok), iotest.ErrReader(io.ErrUnexpectedEOF))
	if _, err := decodeGuardrailsResult(broken, "test", 1024); err == nil {
		t.Fatal("incomplete response accepted")
	}
}

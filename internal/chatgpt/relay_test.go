// SPDX-License-Identifier: Apache-2.0

package chatgpt

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/iotest"
	"time"

	"github.com/NVIDIA/NOCA/internal/chatgpt/responses"
	"github.com/NVIDIA/NOCA/internal/chatgpt/session"
)

const testPath = "/p/test-profile/v1/responses"

func relayPost(r *relay) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, testPath, strings.NewReader("{}"))
	req.Header.Set("Content-Type", "application/json; charset=utf-8")
	req.Header.Set("Authorization", "Bearer "+r.key)
	w := httptest.NewRecorder()
	r.ServeHTTP(w, req)
	return w
}

func TestRelayOnlyAcceptsExactRouteAndCredential(t *testing.T) {
	r := &relay{path: testPath, remaining: 1, timeout: time.Second, diagnostics: io.Discard,
		complete: func(ctx context.Context, data []byte) ([]byte, error) {
			if _, ok := ctx.Deadline(); !ok || string(data) != "{}" {
				t.Error("missing deadline or modified body")
			}
			return []byte(`{"status":"completed"}`), nil
		}}
	port, closeRelay, err := r.listen(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	defer closeRelay()
	base := fmt.Sprintf("http://127.0.0.1:%d", port)
	auth := "Bearer " + r.key
	for _, tc := range []struct {
		method, path, key, media string
		status                   int
	}{
		{"GET", testPath, auth, "application/json", 404},
		{"POST", testPath + "?extra", auth, "application/json", 404},
		{"POST", "/p/other/v1/responses", auth, "application/json", 404},
		{"POST", testPath, "Bearer invalid", "application/json", 401},
		{"POST", testPath, auth, "text/plain", 415},
		{"POST", testPath, auth, "application/json", 200},
		{"POST", testPath, auth, "application/json", 429},
	} {
		req, err := http.NewRequestWithContext(t.Context(), tc.method, base+tc.path, strings.NewReader("{}"))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Content-Type", tc.media)
		req.Header.Set("Authorization", tc.key)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		_ = resp.Body.Close()
		if resp.StatusCode != tc.status || resp.Header.Get("Cache-Control") != "no-store" {
			t.Fatalf("%s %s: %d, want %d", tc.method, tc.path, resp.StatusCode, tc.status)
		}
	}
}

func TestRelayConcurrentBudget(t *testing.T) {
	var calls atomic.Int32
	r := &relay{path: testPath, key: "test", remaining: 3, timeout: time.Second, diagnostics: io.Discard,
		complete: func(context.Context, []byte) ([]byte, error) { calls.Add(1); return []byte("{}"), nil }}
	var wg sync.WaitGroup
	for range 12 {
		wg.Go(func() {
			w := relayPost(r)
			if w.Code != 200 && (w.Code != 429 || !strings.Contains(w.Body.String(), "request_budget_exhausted")) {
				t.Errorf("unexpected reply: %d %s", w.Code, w.Body)
			}
		})
	}
	wg.Wait()
	if calls.Load() != 3 {
		t.Fatalf("forwarded %d requests", calls.Load())
	}
}

func TestRelayStopsPendingUploadOnPlanLimit(t *testing.T) {
	var calls atomic.Int32
	const code = "subscription_sharing_usage_limit_exceeded"
	r := &relay{path: testPath, key: "test", remaining: 2, timeout: time.Second, diagnostics: io.Discard,
		complete: func(context.Context, []byte) ([]byte, error) {
			calls.Add(1)
			return nil, &responses.Error{Status: 429, Code: code}
		}}
	reader, writer := io.Pipe()
	defer func() { _ = writer.Close() }()
	req := httptest.NewRequest(http.MethodPost, testPath, reader)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+r.key)
	w := httptest.NewRecorder()
	done := make(chan struct{})
	go func() {
		defer close(done)
		defer func() { _ = reader.Close() }()
		r.ServeHTTP(w, req)
	}()
	// Once Write returns, the relay has reserved this request but still needs EOF.
	if _, err := writer.Write([]byte("{}")); err != nil {
		t.Fatal(err)
	}
	if got := relayPost(r); got.Code != 429 {
		t.Fatalf("parallel request returned %d", got.Code)
	}
	if err := writer.Close(); err != nil {
		t.Fatal(err)
	}
	<-done
	if calls.Load() != 1 || w.Code != 429 || !strings.Contains(w.Body.String(), code) {
		t.Fatalf("forwarded %d calls; upload returned %d %s", calls.Load(), w.Code, w.Body)
	}
}

func TestRelayForwardsRetryAfter(t *testing.T) {
	r := &relay{path: testPath, key: "test", remaining: 1, timeout: time.Second, diagnostics: io.Discard,
		complete: func(context.Context, []byte) ([]byte, error) {
			return nil, &responses.Error{Status: 503, Code: "subscription_sharing_usage_unavailable", RetryAfterSeconds: 180}
		}}
	w := relayPost(r)
	if w.Code != 503 || w.Header().Get("Retry-After") != "180" {
		t.Fatalf("unexpected transient response: %d %v", w.Code, w.Header())
	}
}

func TestRelayClassifiesOversizedUpload(t *testing.T) {
	r := &relay{path: testPath, key: "test", remaining: 1, diagnostics: io.Discard}
	req := httptest.NewRequest(http.MethodPost, testPath, iotest.ErrReader(&http.MaxBytesError{Limit: responses.MaxRequestBytes}))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+r.key)
	w := httptest.NewRecorder()
	r.ServeHTTP(w, req)
	if w.Code != 413 || !strings.Contains(w.Body.String(), "request_too_large") {
		t.Fatalf("unexpected oversize error: %d %s", w.Code, w.Body)
	}
}

func TestRelayErrorsAndRedaction(t *testing.T) {
	for _, tc := range []struct {
		failure       error
		code          string
		status, calls int
	}{
		{session.ErrLoginRequired, "chatgpt_login_required", 401, 1},
		{session.ErrPlanDisabled, "chatgpt_consent_required", 403, 1},
		{&responses.Error{Status: 429, Code: "subscription_sharing_usage_limit_exceeded", RequestID: "req_dummy"}, "subscription_sharing_usage_limit_exceeded", 429, 1},
		{&responses.Error{Status: 503, Code: "subscription_sharing_usage_limit_exceeded"}, "subscription_sharing_usage_limit_exceeded", 503, 1},
		{&responses.Error{Status: 502, Code: "stream_interrupted"}, "stream_interrupted", 502, 1},
		{&responses.Error{Status: 503, Code: "subscription_sharing_usage_unavailable"}, "subscription_sharing_usage_unavailable", 503, 2},
		{errors.New("sensitive upstream detail"), "chatgpt_relay_error", 503, 2},
	} {
		t.Run(tc.code, func(t *testing.T) {
			var diagnostic bytes.Buffer
			calls := 0
			r := &relay{path: testPath, key: "secret", remaining: 2, timeout: time.Second, diagnostics: &diagnostic,
				complete: func(context.Context, []byte) ([]byte, error) { calls++; return nil, tc.failure }}
			relayPost(r)
			w := relayPost(r)
			if calls != tc.calls || w.Code != tc.status || !strings.Contains(w.Body.String(), tc.code) {
				t.Fatalf("got %d attempts and %d %s", calls, w.Code, w.Body)
			}
			if strings.Contains(diagnostic.String()+w.Body.String(), "sensitive") {
				t.Fatal("upstream detail leaked")
			}
			if tc.status == 429 && (w.Header().Get("X-Request-Id") != "req_dummy" || !strings.Contains(diagnostic.String(), UsageURL)) {
				t.Fatal("missing usage or request reference")
			}
		})
	}
}

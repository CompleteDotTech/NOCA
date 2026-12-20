// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package router

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

type systemOneRoundTrip func(*http.Request) (*http.Response, error)

func (f systemOneRoundTrip) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

type systemOneBodyReader func([]byte) (int, error)

func (f systemOneBodyReader) Read(data []byte) (int, error) { return f(data) }

const textSystemOne = `{"model":"jev-1.16.0","state":{"x":"hello"},"questions":{"q":{"type":"noul","instructions":"Does x say hello?"}}}`
const imageSystemOne = `{"model":"jev-1.16.0","state":{"screenshot":"b3479730-4083-42fd-a870-3d9fba269221"},"questions":{"q":{"type":"box"}},"assets":{"b3479730-4083-42fd-a870-3d9fba269221":{"type":"image","format":"png","data_base64":"aA=="}}}`

func TestSystemOneRoutingAndImages(t *testing.T) {
	t.Setenv("NOCA_JEV_API_KEY", "host-secret")
	tests := []struct {
		name, body, header               string
		enabled, allowImages, guardrails bool
		want, calls                      int
	}{
		{"disabled", textSystemOne, "", false, false, false, 404, 0},
		{"guardrails", textSystemOne, "", true, false, true, 503, 0},
		{"text", textSystemOne, "", true, false, false, 200, 1},
		{"unneeded header", textSystemOne, "true", true, true, false, 400, 0},
		{"images disabled", imageSystemOne, "true", true, false, false, 400, 0},
		{"images no header", imageSystemOne, "", true, true, false, 400, 0},
		{"images enabled", imageSystemOne, "true", true, true, false, 200, 1},
		{"wrong model", strings.Replace(textSystemOne, "jev-1.16.0", "other", 1), "", true, false, false, 400, 0},
		{"unsupported decision", strings.Replace(textSystemOne, "noul", "unknown", 1), "", true, false, false, 400, 0},
		{"box without image", strings.Replace(textSystemOne, "noul", "box", 1), "", true, true, false, 400, 0},
		{"bad type", strings.Replace(textSystemOne, `"jev-1.16.0"`, `[]`, 1), "", true, true, false, 400, 0},
		{"trailing JSON", textSystemOne + ` {}`, "", true, true, false, 400, 0},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			p := NewProxy(Config{Jev: JevConfig{Enabled: tc.enabled, AllowImages: tc.allowImages}, Guardrails: GuardrailsConfig{Enabled: tc.guardrails}})
			calls := 0
			p.client.Transport = systemOneRoundTrip(func(r *http.Request) (*http.Response, error) {
				calls++
				if r.URL.String() != systemOneURL || r.Header.Get("Authorization") != "Bearer host-secret" || r.Header.Get(imagesHeader) != tc.header || r.Header.Get("X-Forwarded-For") != "" {
					t.Error("unexpected upstream request")
				}
				return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(`{"answers":{}}`)), Header: make(http.Header)}, nil
			})
			req := httptest.NewRequest(http.MethodPost, "/v1/systemone", strings.NewReader(tc.body))
			req.Header.Set(contentTypeHeader, jsonContentType)
			req.Header.Set("Authorization", "Bearer caller-secret")
			req.Header.Set("X-Forwarded-For", "caller")
			if tc.header != "" {
				req.Header.Set(imagesHeader, tc.header)
			}
			rec := httptest.NewRecorder()
			p.ServeHTTP(rec, req)
			if rec.Code != tc.want || calls != tc.calls {
				t.Errorf("status=%d calls=%d", rec.Code, calls)
			}
		})
	}
}

func TestSystemOneErrorsAreRedacted(t *testing.T) {
	t.Setenv("NOCA_JEV_API_KEY", "host-secret")
	p := NewProxy(Config{Jev: JevConfig{Enabled: true}})
	calls := 0
	p.client.Transport = systemOneRoundTrip(func(*http.Request) (*http.Response, error) {
		calls++
		return &http.Response{StatusCode: 302, Header: http.Header{"Location": []string{"https://elsewhere.invalid/"}}, Body: io.NopCloser(strings.NewReader("private provider error"))}, nil
	})
	rec := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodPost, "/v1/systemone", strings.NewReader(textSystemOne))
	req.Header.Set(contentTypeHeader, jsonContentType)
	p.ServeHTTP(rec, req)
	if rec.Code != 502 || strings.Contains(rec.Body.String(), "private") || calls != 1 {
		t.Fatalf("unexpected response: %d %s", rec.Code, rec.Body.String())
	}

	p.client.Transport = systemOneRoundTrip(func(*http.Request) (*http.Response, error) {
		return nil, fmt.Errorf("private: %w", context.DeadlineExceeded)
	})
	rec = postJSON(p, "/v1/systemone", textSystemOne)
	if rec.Code != http.StatusGatewayTimeout || strings.Contains(rec.Body.String(), "private") {
		t.Fatalf("unexpected timeout response: %d %s", rec.Code, rec.Body.String())
	}
}

func TestSystemOneTimeoutReadingResponse(t *testing.T) {
	t.Setenv("NOCA_JEV_API_KEY", "host-secret")
	p := NewProxy(Config{Jev: JevConfig{Enabled: true}})
	p.client.Transport = systemOneRoundTrip(func(*http.Request) (*http.Response, error) {
		body := systemOneBodyReader(func([]byte) (int, error) {
			return 0, fmt.Errorf("private: %w", context.DeadlineExceeded)
		})
		return &http.Response{StatusCode: http.StatusOK, Body: io.NopCloser(body)}, nil
	})
	rec := postJSON(p, "/v1/systemone", textSystemOne)
	if rec.Code != http.StatusGatewayTimeout || !strings.Contains(rec.Body.String(), "upstream_timeout") || strings.Contains(rec.Body.String(), "private") {
		t.Fatalf("unexpected timeout response: %d %s", rec.Code, rec.Body.String())
	}
	metrics := p.tel.snapshot(time.Now())
	if len(metrics.Recent) != 1 || metrics.Recent[0].Status != "error" || metrics.ProviderStats["typesafe"].ErrPct != 100 {
		t.Fatalf("unexpected timeout metrics: %+v", metrics)
	}
}

func TestSystemOnePreservesObservationNumbersAndUsage(t *testing.T) {
	t.Setenv("NOCA_JEV_API_KEY", "host-secret")
	p := NewProxy(Config{Jev: JevConfig{Enabled: true}})
	const response = `{"model":"jev-1.16.0","answers":{"q":{"type":"choice","choice":"a","confidence":0.9,"probabilities":{"a":0.9,"b":0.1}}},"usage":{"input_tokens":25,"output_tokens":9}}`
	p.client.Transport = systemOneRoundTrip(func(r *http.Request) (*http.Response, error) {
		data, err := io.ReadAll(r.Body)
		if err != nil || !strings.Contains(string(data), `"count":9007199254740993`) {
			t.Errorf("observation number changed: %s (%v)", data, err)
		}
		return &http.Response{StatusCode: http.StatusOK, Body: io.NopCloser(strings.NewReader(response))}, nil
	})
	const body = `{"model":"jev-1.16.0","state":{"count":9007199254740993},"questions":{"q":{"type":"choice","criteria":{"a":"Large","b":"Small"}}}}`
	rec := postJSON(p, "/v1/systemone", body)
	if rec.Code != http.StatusOK || rec.Body.String() != response {
		t.Fatalf("unexpected response: %d %s", rec.Code, rec.Body.String())
	}
	metrics := p.tel.snapshot(time.Now())
	if len(metrics.Recent) != 1 || metrics.Recent[0].Model != systemOneModel || metrics.Recent[0].Status != "ok" {
		t.Fatalf("unexpected recent requests: %+v", metrics.Recent)
	}
}

func TestSystemOneHonorsRestrictionsDuringCredentialReload(t *testing.T) {
	t.Setenv("NOCA_JEV_API_KEY", "host-secret")
	installRecoveryBackend(t)
	for _, tc := range []struct {
		name, body, header string
		jev                JevConfig
		guardrails         bool
		status             int
	}{
		{"disable route", textSystemOne, "", JevConfig{}, false, http.StatusNotFound},
		{"enable guardrails", textSystemOne, "", JevConfig{Enabled: true}, true, http.StatusServiceUnavailable},
		{"disable images", imageSystemOne, "true", JevConfig{Enabled: true}, false, http.StatusBadRequest},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := NewProxy(Config{Jev: JevConfig{Enabled: true, AllowImages: true}})
			p.client.Transport = systemOneRoundTrip(func(*http.Request) (*http.Response, error) {
				t.Fatal("pending restriction allowed an upstream request")
				return nil, nil
			})
			pending := recoveryConfig("http://other-provider.invalid", "locked")
			pending.Jev = tc.jev
			pending.Guardrails.Enabled = tc.guardrails
			p.ReloadConfig(pending)
			// Keep this request on the pending snapshot without starting the background retry.
			p.credentialMu.Lock()
			defer p.credentialMu.Unlock()
			rec := httptest.NewRecorder()
			req := httptest.NewRequest(http.MethodPost, "/v1/systemone", strings.NewReader(tc.body))
			req.Header.Set(contentTypeHeader, jsonContentType)
			if tc.header != "" {
				req.Header.Set(imagesHeader, tc.header)
			}
			p.ServeHTTP(rec, req)
			if rec.Code != tc.status {
				t.Fatalf("status=%d, want %d", rec.Code, tc.status)
			}
		})
	}
}

func TestSystemOneRechecksGuardrailsAfterReadingBody(t *testing.T) {
	t.Setenv("NOCA_JEV_API_KEY", "host-secret")
	config := Config{Jev: JevConfig{Enabled: true}}
	p := NewProxy(config)
	p.client.Transport = systemOneRoundTrip(func(*http.Request) (*http.Response, error) {
		t.Fatal("guardrail reload allowed an upstream request")
		return nil, nil
	})
	body := strings.NewReader(textSystemOne)
	reader := systemOneBodyReader(func(data []byte) (int, error) {
		if body.Len() == len(textSystemOne) {
			config.Guardrails.Enabled = true
			p.ReloadConfig(config)
		}
		return body.Read(data)
	})
	req := httptest.NewRequest(http.MethodPost, "/v1/systemone", reader)
	req.Header.Set(contentTypeHeader, jsonContentType)
	rec := httptest.NewRecorder()
	p.ServeHTTP(rec, req)
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("status=%d, want %d", rec.Code, http.StatusServiceUnavailable)
	}
}

func TestSystemOneRequiresHostCredential(t *testing.T) {
	t.Setenv("NOCA_JEV_API_KEY", "")
	p := NewProxy(Config{Jev: JevConfig{Enabled: true}})
	rec := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodPost, "/v1/systemone", strings.NewReader(textSystemOne))
	req.Header.Set("Authorization", "Bearer caller-secret")
	req.Header.Set(contentTypeHeader, jsonContentType)
	p.ServeHTTP(rec, req)
	if rec.Code != http.StatusServiceUnavailable || strings.Contains(rec.Body.String(), "caller-secret") {
		t.Fatalf("unexpected response: %d %s", rec.Code, rec.Body.String())
	}
}

func TestSystemOneResponseLimits(t *testing.T) {
	for _, body := range []string{"not-json", strings.Repeat(" ", systemOneResponseLimit+1)} {
		rec := httptest.NewRecorder()
		writeSystemOneResponse(rec, &http.Response{StatusCode: http.StatusOK, Body: io.NopCloser(strings.NewReader(body))})
		if rec.Code != http.StatusBadGateway {
			t.Fatalf("status = %d", rec.Code)
		}
	}
}

// SPDX-License-Identifier: Apache-2.0

package responses

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptrace"
	"reflect"
	"strings"
	"testing"
	"time"
)

type mockTransport func(*http.Request) (*http.Response, error)

// NewTestClient runs the full request and SSE adapters against a synthetic
// upstream in the external Podman integration test.
func NewTestClient(send func(*http.Request) (*http.Response, error)) *Client {
	client := New()
	client.http.Transport = mockTransport(send)
	return client
}

func (m mockTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	return m(r)
}

func wroteHeaders(req *http.Request) {
	if trace := httptrace.ContextClientTrace(req.Context()); trace != nil && trace.WroteHeaders != nil {
		trace.WroteHeaders()
	}
}

func testClient(t *testing.T, status int, body, media string, check func(*http.Request)) *Client {
	t.Helper()
	client := New()
	calls := 0
	client.http.Transport = mockTransport(func(r *http.Request) (*http.Response, error) {
		calls++
		if calls != 1 || r.Header.Get("Authorization") != "Bearer synthetic" {
			t.Fatal("unexpected replay or credential")
		}
		wroteHeaders(r)
		if check != nil {
			check(r)
		}
		headers := make(http.Header)
		headers.Set("X-Request-Id", "req_123")
		if media != "" {
			headers.Set("Content-Type", media)
		}
		if status == 307 {
			headers.Set("Location", "https://elsewhere.invalid/")
		}
		return &http.Response{StatusCode: status, Header: headers, Body: io.NopCloser(strings.NewReader(body))}, nil
	})
	t.Cleanup(func() {
		if calls != 1 {
			t.Fatalf("got %d requests", calls)
		}
	})
	return client
}

func TestVisibleModels(t *testing.T) {
	client := testClient(t, 200, `{"models":[
		{"slug":"b","display_name":"Beta","visibility":"list"},
		{"slug":"hidden","visibility":"hide"},
		{"slug":"a","display_name":"Alpha","visibility":"list"}
	]}`, "application/json", func(r *http.Request) {
		if r.Method != "GET" || r.URL.String() != "https://api.openai.com/v1/models" {
			t.Fatal("wrong model endpoint")
		}
	})
	got, err := client.Models(t.Context(), "synthetic")
	if err != nil || !reflect.DeepEqual(got, []Model{{Slug: "b", DisplayName: "Beta"}, {Slug: "a", DisplayName: "Alpha"}}) {
		t.Fatalf("catalog %v, err %v", got, err)
	}
}

func TestAccountSpeeds(t *testing.T) {
	client := testClient(t, 200, `{"models":[
		{"slug":"both","visibility":"list","service_tiers":[{"id":"priority"},{"id":"ultrafast"}]},
		{"slug":"old","visibility":"list","additional_speed_tiers":["fast"]},
		{"slug":"empty","visibility":"list","service_tiers":[],"additional_speed_tiers":["fast"]},
		{"slug":"unknown","visibility":"list","service_tiers":[{"id":"other"}]},
		{"slug":"basic","visibility":"list"}
	]}`, "application/json", nil)
	models, err := client.Models(t.Context(), "synthetic")
	if err != nil || len(models) != 5 {
		t.Fatalf("unexpected catalog %v, %v", models, err)
	}
	for _, m := range models {
		if !m.Supports(Standard) || m.Supports(Fast) != (m.Slug == "both" || m.Slug == "old") ||
			m.Supports(Ultrafast) != (m.Slug == "both") || m.Supports("other") {
			t.Errorf("wrong speeds for %q", m.Slug)
		}
	}
}

const requestJSON = `{
	"model":"test",
	"instructions":"Inspect one pixel.",
	"input":[
		{"type":"message","role":"system","content":"Check"},
		{"role":"user","content":[{"type":"input_image","image_url":"data:image/png;base64,AA=="}]},
		{"type":"reasoning","id":"rs1","encrypted_content":"opaque","summary":[]},
		{"type":"function_call","name":"propose_plan","arguments":"{}","call_id":"c1","namespace":"noca"},
		{"type":"function_call_output","output":"done","call_id":"c1"}
	],
	"reasoning":{"context":"all_turns"},
	"include":["reasoning.encrypted_content"],
	"store":false,"stream":false,"tool_choice":"required",
	"tools":[{"type":"function","name":"assess","strict":true,"parameters":{"type":"object","properties":{"number":{"type":"integer","maximum":9007199254740993}}}}]
}`

const completed = `{"id":"resp-1","model":"test","object":"response","status":"completed","output":[
	{"type":"function_call","id":"fc1","name":"assess","arguments":"{}","namespace":"noca","call_id":"c2","status":"completed"}
],"usage":{"input_tokens":3,"output_tokens":1}}`

func completion(payload string) string {
	data := strings.ReplaceAll(payload, "\n", "\r\ndata: ")
	return "event: response.completed\r\ndata: " + `{"type":"response.completed","response":` + data + "}\r\n\r\n"
}

func TestCompleteBuffersFinalResponse(t *testing.T) {
	body := ": keepalive\n\n" + `data: {"type":"response.function_call_arguments.delta","delta":"` + strings.Repeat("x", 100000) + "\"}\n\n" + completion(completed)
	client := testClient(t, 200, body, "text/event-stream; charset=utf-8", func(r *http.Request) {
		if r.Method != "POST" || r.URL.String() != "https://api.openai.com/v1/responses" || r.Header.Get("Accept") != "text/event-stream" {
			t.Fatal("wrong inference endpoint or headers")
		}
		request, err := io.ReadAll(r.Body)
		if err != nil {
			t.Fatal(err)
		}
		for _, key := range []string{`"stream":true`, `"store":false`, `"role":"developer"`, `"type":"input_image"`,
			`"type":"namespace"`, `"name":"noca"`, `"tool_choice":"required"`, `"strict":true`, `"maximum":9007199254740993`,
			`"context":"all_turns"`, `"call_id":"c1"`, `"encrypted_content":"opaque"`} {
			if !bytes.Contains(request, []byte(key)) {
				t.Errorf("missing %s", key)
			}
		}
	})
	got, err := client.Complete(t.Context(), "synthetic", "test", Standard, []byte(requestJSON))
	if err != nil || string(got) != completed {
		t.Fatalf("completed response or usage lost: %v, %s", err, got)
	}
}

func verifyWireTier(t *testing.T, req *http.Request, wire string) {
	t.Helper()
	var payload object
	if err := json.NewDecoder(req.Body).Decode(&payload); err != nil {
		t.Fatal(err)
	}
	got, set := payload["service_tier"]
	if set != (wire != "") || (set && got != wire) {
		t.Fatalf("service_tier = %v, want %q", got, wire)
	}
}

func TestHostSelectsServiceTier(t *testing.T) {
	for tier, wire := range map[ServiceTier]string{Standard: "", Fast: "priority", Ultrafast: "ultrafast"} {
		t.Run(tier.Name(), func(t *testing.T) {
			client := testClient(t, 200, completion(completed), "text/event-stream", func(req *http.Request) {
				verifyWireTier(t, req, wire)
			})
			if _, err := client.Complete(t.Context(), "synthetic", "test", tier, []byte(requestJSON)); err != nil {
				t.Fatal(err)
			}
			// Even a matching value is not an agent-controlled option.
			injected := strings.Replace(requestJSON, `"store":false`, `"service_tier":"ultrafast"`, 1)
			_, err := client.Complete(t.Context(), "synthetic", "test", tier, []byte(injected))
			var detail *Error
			if !errors.As(err, &detail) || detail.Code != "unsupported_parameter" || detail.Param != "service_tier" {
				t.Errorf("agent-supplied speed was not rejected: %v", err)
			}
		})
	}
}

func TestServiceTierRejectionDoesNotRetry(t *testing.T) {
	client := testClient(t, 400, `{"error":{"code":"subscription_sharing_unsupported_capability","param":"service_tier"}}`, "application/json", nil)
	_, err := client.Complete(t.Context(), "synthetic", "test", Fast, []byte(requestJSON))
	var detail *Error
	if !errors.As(err, &detail) || detail.Status != 400 || detail.Param != "service_tier" {
		t.Fatalf("lost tier rejection: %v", err)
	}
}

func TestMissingStreamContentType(t *testing.T) {
	client := testClient(t, 200, completion(completed), "", nil)
	got, err := client.Complete(t.Context(), "synthetic", "test", Standard, []byte(requestJSON))
	if err != nil || string(got) != completed {
		t.Fatalf("valid event stream without Content-Type: %v", err)
	}
	for _, tc := range []struct{ media, body string }{
		{"", completed},
		{"", "data: {\"type\":\"response.in_progress\"}\n\n"},
		{"application/json", completion(completed)},
	} {
		client := testClient(t, 200, tc.body, tc.media, nil)
		if data, err := client.Complete(t.Context(), "synthetic", "test", Standard, []byte(requestJSON)); err == nil || data != nil {
			t.Error("accepted incomplete or non-streaming input")
		}
	}
}

func TestRejectBeforeInference(t *testing.T) {
	client := New()
	client.http.Transport = mockTransport(func(*http.Request) (*http.Response, error) {
		t.Fatal("invalid request left local process")
		return nil, nil
	})
	for _, payload := range []string{
		requestJSON + "{}",
		`{"model":"test","input":"plain"}`,
		strings.Replace(requestJSON, `"model":"test"`, `"model":"other"`, 1),
		strings.Replace(requestJSON, `"instructions"`, `"previous_response_id"`, 1),
		strings.Replace(requestJSON, `"tools"`, `"temperature"`, 1),
		strings.Replace(requestJSON, `"function"`, `"computer_use"`, 1),
		strings.Replace(requestJSON, `"namespace":"noca"`, `"namespace":"another"`, 1),
		strings.Replace(requestJSON, `"required"`, `{"type":"function","name":"unknown"}`, 1),
		`{"model":"test","input":[{"type":"additional_tools","role":"developer","tools":[{"type":"mcp","name":"test"}]}]}`,
	} {
		if _, err := client.Complete(t.Context(), "synthetic", "test", Standard, []byte(payload)); err == nil {
			t.Errorf("accepted invalid payload %s", payload)
		}
	}
}

func TestLocalDeferredTool(t *testing.T) {
	body := `{"model":"test","input":[
		{"type":"additional_tools","role":"developer","tools":[{"type":"function","name":"mcp_weather"}]},
		{"type":"function_call","name":"mcp_weather","call_id":"cx","arguments":"{}"}
	]}`
	got, tools, err := translate([]byte(body), "test", Standard)
	if err != nil || tools["mcp_weather"] != "mcp_weather" || !bytes.Contains(got, []byte(`"namespace":"mcp_weather"`)) {
		t.Fatalf("local tool namespace lost: %v, %s", err, got)
	}
}

func TestSafeProviderFailures(t *testing.T) {
	for _, tc := range []struct {
		status int
		body   string
		want   Error
	}{
		{401, `{"detail":"sensitive prompt"}`, Error{Status: 401, Code: "upstream_error"}},
		{202, `{"status":"in_progress"}`, Error{Status: 502, Code: "stream_interrupted"}},
		{204, "", Error{Status: 502, Code: "stream_interrupted"}},
		{307, "", Error{Status: 502, Code: "upstream_error"}},
		{400, `{"error":{"code":"subscription_sharing_unsupported_capability","param":"tools[0].type","message":"secret"}}`, Error{Status: 400, Code: "subscription_sharing_unsupported_capability", Param: "tools[0].type"}},
		{503, `{"error":{"code":"unknown_secret","param":"token=secret"}}`, Error{Status: 502, Code: "stream_interrupted"}},
		{500, `not JSON`, Error{Status: 502, Code: "stream_interrupted"}},
		{408, `{"error":{"code":"server_error"}}`, Error{Status: 502, Code: "stream_interrupted"}},
		{503, `{"error":{"code":"subscription_sharing_usage_unavailable"}}`, Error{Status: 503, Code: "subscription_sharing_usage_unavailable"}},
		{200, `data: {"type":"response.failed","response":{"error":{"code":"subscription_sharing_usage_limit_exceeded","message":"secret"}}}` + "\n\n", Error{Status: 429, Code: "subscription_sharing_usage_limit_exceeded"}},
		{200, `data: {"type":"error","code":"subscription_sharing_usage_unavailable"}` + "\n\n", Error{Status: 503, Code: "subscription_sharing_usage_unavailable"}},
	} {
		client := testClient(t, tc.status, tc.body, "text/event-stream", nil)
		got, err := client.Complete(t.Context(), "synthetic", "test", Standard, []byte(requestJSON))
		var failure *Error
		tc.want.RequestID = "req_123"
		if got != nil || !errors.As(err, &failure) || *failure != tc.want {
			t.Errorf("got result %s, error %#v, want %#v", got, err, tc.want)
		}
	}
}

func TestCatalogHTTPFailuresRemainRetryable(t *testing.T) {
	for _, status := range []int{http.StatusRequestTimeout, http.StatusServiceUnavailable} {
		client := testClient(t, status, `{"error":{"code":"unknown"}}`, "application/json", nil)
		_, err := client.Models(t.Context(), "synthetic")
		var failure *Error
		if !errors.As(err, &failure) || failure.Status != status || failure.Code != "upstream_error" || failure.RequestID != "req_123" {
			t.Errorf("catalog status %d: got %#v", status, err)
		}
	}
}

func TestInferenceTransportFailure(t *testing.T) {
	for _, tc := range []struct {
		name  string
		sent  bool
		cause error
		want  string
	}{
		{"connect", false, io.ErrUnexpectedEOF, "upstream_unavailable"},
		{"connect timeout", false, context.DeadlineExceeded, "upstream_timeout"},
		{"lost reply", true, io.ErrUnexpectedEOF, "stream_interrupted"},
		{"reply timeout", true, context.DeadlineExceeded, "stream_interrupted"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			client := NewTestClient(func(req *http.Request) (*http.Response, error) {
				defer func() { _ = req.Body.Close() }()
				if tc.sent {
					wroteHeaders(req)
					if _, err := io.Copy(io.Discard, req.Body); err != nil {
						t.Fatal(err)
					}
				}
				return nil, tc.cause
			})
			data, err := client.Complete(t.Context(), "synthetic", "test", Standard, []byte(requestJSON))
			var failure *Error
			if data != nil || !errors.As(err, &failure) || failure.Code != tc.want {
				t.Fatalf("got data %s, error %v, want %s", data, err, tc.want)
			}
		})
	}
}

func TestCatalogReadFailureRemainsRetryable(t *testing.T) {
	client := NewTestClient(func(req *http.Request) (*http.Response, error) {
		wroteHeaders(req)
		return nil, io.ErrUnexpectedEOF
	})
	_, err := client.Models(t.Context(), "synthetic")
	var failure *Error
	if !errors.As(err, &failure) || failure.Code != "upstream_unavailable" {
		t.Fatalf("catalog GET: %v", err)
	}
}

func TestRetryAfterSeconds(t *testing.T) {
	for _, tc := range []struct {
		values []string
		want   int
	}{
		{[]string{"30"}, 30},
		{[]string{"2147483647"}, 2147483647},
		{[]string{"2147483648"}, 0},
		{[]string{"999999999999999999999999"}, 0},
		{[]string{"0"}, 0},
		{[]string{"-1"}, 0},
		{[]string{"+2"}, 0},
		{[]string{" 2"}, 0},
		{[]string{"1.5"}, 0},
		{[]string{"10", "20"}, 0},
		{[]string{"Wed, 21 Oct 2015 07:28:00 GMT"}, 0},
	} {
		client := NewTestClient(func(*http.Request) (*http.Response, error) {
			return &http.Response{
				StatusCode: http.StatusServiceUnavailable,
				Header:     http.Header{"Retry-After": tc.values},
				Body:       http.NoBody,
			}, nil
		})
		_, err := client.Complete(t.Context(), "synthetic", "test", Standard, []byte(requestJSON))
		var failure *Error
		if !errors.As(err, &failure) || failure.RetryAfterSeconds != tc.want {
			t.Errorf("Retry-After %q: got %#v, want %d seconds", tc.values, err, tc.want)
		}
	}
}

func TestRequestDeadline(t *testing.T) {
	short, cancelShort := context.WithTimeout(t.Context(), time.Minute)
	defer cancelShort()
	long, cancelLong := context.WithTimeout(t.Context(), 20*time.Minute)
	defer cancelLong()
	for _, ctx := range []context.Context{t.Context(), short, long} {
		start := time.Now()
		var deadline time.Time
		client := testClient(t, 200, completion(completed), "", func(r *http.Request) {
			deadline, _ = r.Context().Deadline()
		})
		if _, err := client.Complete(ctx, "synthetic", "test", Standard, []byte(requestJSON)); err != nil {
			t.Fatal(err)
		}
		if want, ok := ctx.Deadline(); ok {
			if !deadline.Equal(want) {
				t.Errorf("got deadline %v, want %v", deadline, want)
			}
		} else if deadline.Before(start.Add(10*time.Minute)) || deadline.After(time.Now().Add(10*time.Minute)) {
			t.Errorf("unexpected fallback deadline %v", deadline)
		}
	}
}

func TestStreamRejectsPartialOrForeignCalls(t *testing.T) {
	tools := toolSet{"assess": "noca"}
	delta := `data: {"type":"response.output_item.done","item":{"type":"function_call","name":"assess"}}` + "\n\n"
	for _, suffix := range []string{
		"", "data: [DONE]\n\n", "data: {\n\n",
		`data: {"type":"response.incomplete"}` + "\n\n",
		strings.Replace(completion(completed), `"response":`, `"error":{"code":"server_error"},"response":`, 1),
		completion(strings.Replace(completed, "noca", "another", 1)),
		completion(strings.Replace(completed, "assess", "other", 1)),
		completion(strings.ReplaceAll(completed, "completed", "in_progress")),
		strings.TrimSpace(completion(completed)),
	} {
		got, err := readStream(strings.NewReader(delta+suffix), tools, maxStreamBytes, nil)
		if err == nil || got != nil {
			t.Errorf("accepted partial stream %q", suffix)
		}
	}
	stream := completion(completed)
	if _, err := readStream(strings.NewReader(": heartbeat\n\n"+stream), tools, int64(len(stream)), nil); err == nil {
		t.Fatal("ignored cumulative byte limit")
	}
}

func TestDeadlinePropagates(t *testing.T) {
	client := New()
	client.http.Transport = mockTransport(func(r *http.Request) (*http.Response, error) {
		return nil, r.Context().Err()
	})
	ctx, cancel := context.WithTimeout(t.Context(), 0)
	defer cancel()
	_, err := client.Complete(ctx, "synthetic", "test", Standard, []byte(requestJSON))
	var failure *Error
	if !errors.As(err, &failure) || failure.Status != 504 {
		t.Fatalf("expected timeout, got %#v", err)
	}
}

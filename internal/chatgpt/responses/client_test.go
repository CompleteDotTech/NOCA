// SPDX-License-Identifier: Apache-2.0

package responses

import (
	"bytes"
	"context"
	"errors"
	"io"
	"net/http"
	"reflect"
	"strings"
	"testing"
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

func testClient(t *testing.T, status int, body, media string, check func(*http.Request)) *Client {
	t.Helper()
	client := New()
	calls := 0
	client.http.Transport = mockTransport(func(r *http.Request) (*http.Response, error) {
		calls++
		if calls != 1 || r.Header.Get("Authorization") != "Bearer synthetic" {
			t.Fatal("unexpected replay or credential")
		}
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
	if err != nil || !reflect.DeepEqual(got, []Model{{"b", "Beta"}, {"a", "Alpha"}}) {
		t.Fatalf("catalog %v, err %v", got, err)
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
	got, err := client.Complete(t.Context(), "synthetic", "test", []byte(requestJSON))
	if err != nil || string(got) != completed {
		t.Fatalf("completed response or usage lost: %v, %s", err, got)
	}
}

func TestMissingStreamContentType(t *testing.T) {
	client := testClient(t, 200, completion(completed), "", nil)
	got, err := client.Complete(t.Context(), "synthetic", "test", []byte(requestJSON))
	if err != nil || string(got) != completed {
		t.Fatalf("valid event stream without Content-Type: %v", err)
	}
	for _, tc := range []struct{ media, body string }{
		{"", completed},
		{"", "data: {\"type\":\"response.in_progress\"}\n\n"},
		{"application/json", completion(completed)},
	} {
		client := testClient(t, 200, tc.body, tc.media, nil)
		if data, err := client.Complete(t.Context(), "synthetic", "test", []byte(requestJSON)); err == nil || data != nil {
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
		if _, err := client.Complete(t.Context(), "synthetic", "test", []byte(payload)); err == nil {
			t.Errorf("accepted invalid payload %s", payload)
		}
	}
}

func TestLocalDeferredTool(t *testing.T) {
	body := `{"model":"test","input":[
		{"type":"additional_tools","role":"developer","tools":[{"type":"function","name":"mcp_weather"}]},
		{"type":"function_call","name":"mcp_weather","call_id":"cx","arguments":"{}"}
	]}`
	got, tools, err := translate([]byte(body), "test")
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
		{401, `{"detail":"sensitive prompt"}`, Error{401, "upstream_error", "", "req_123"}},
		{307, "", Error{502, "upstream_error", "", "req_123"}},
		{400, `{"error":{"code":"subscription_sharing_unsupported_capability","param":"tools[0].type","message":"secret"}}`, Error{400, "subscription_sharing_unsupported_capability", "tools[0].type", "req_123"}},
		{503, `{"error":{"code":"unknown_secret","param":"token=secret"}}`, Error{503, "upstream_error", "", "req_123"}},
		{200, `data: {"type":"response.failed","response":{"error":{"code":"subscription_sharing_usage_limit_exceeded","message":"secret"}}}` + "\n\n", Error{429, "subscription_sharing_usage_limit_exceeded", "", "req_123"}},
		{200, `data: {"type":"error","code":"subscription_sharing_usage_unavailable"}` + "\n\n", Error{503, "subscription_sharing_usage_unavailable", "", "req_123"}},
	} {
		client := testClient(t, tc.status, tc.body, "text/event-stream", nil)
		got, err := client.Complete(t.Context(), "synthetic", "test", []byte(requestJSON))
		var failure *Error
		if got != nil || !errors.As(err, &failure) || *failure != tc.want {
			t.Errorf("got result %s, error %#v, want %#v", got, err, tc.want)
		}
	}
}

func TestStreamRejectsPartialOrForeignCalls(t *testing.T) {
	tools := toolSet{"assess": "noca"}
	delta := `data: {"type":"response.output_item.done","item":{"type":"function_call","name":"assess"}}` + "\n\n"
	for _, suffix := range []string{
		"", "data: [DONE]\n\n", "data: {\n\n",
		`data: {"type":"response.incomplete"}` + "\n\n",
		completion(strings.Replace(completed, "noca", "another", 1)),
		completion(strings.Replace(completed, "assess", "other", 1)),
		completion(strings.ReplaceAll(completed, "completed", "in_progress")),
		strings.TrimSpace(completion(completed)),
	} {
		got, err := readStream(strings.NewReader(delta+suffix), tools, maxStreamBytes)
		if err == nil || got != nil {
			t.Errorf("accepted partial stream %q", suffix)
		}
	}
	stream := completion(completed)
	if _, err := readStream(strings.NewReader(": heartbeat\n\n"+stream), tools, int64(len(stream))); err == nil {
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
	_, err := client.Complete(ctx, "synthetic", "test", []byte(requestJSON))
	var failure *Error
	if !errors.As(err, &failure) || failure.Status != 504 {
		t.Fatalf("expected timeout, got %#v", err)
	}
}

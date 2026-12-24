// SPDX-License-Identifier: Apache-2.0

package responses

import (
	"context"
	"io"
	"strings"
	"testing"
	"testing/iotest"
)

func TestStreamTimeoutAfterAcceptance(t *testing.T) {
	const delta = `data: {"type":"response.function_call_arguments.delta","delta":"{"}`
	for _, input := range []string{"", ": keepalive\n\n", delta, delta + "\n\n"} {
		reader := io.MultiReader(strings.NewReader(input), iotest.ErrReader(context.DeadlineExceeded))
		got, failure := readStream(reader, nil, maxStreamBytes, nil)
		if got != nil || failure == nil || failure.Code != "stream_interrupted" {
			t.Errorf("timeout after %q: got %s, %#v, want stream_interrupted", input, got, failure)
		}
	}
}

func TestStreamFailureClassification(t *testing.T) {
	const delta = `data: {"type":"response.output_text.delta","delta":"x"}` + "\n\n"
	const unavailable = `{"type":"error","error":{"code":"subscription_sharing_usage_unavailable"}}`
	const serverError = `{"type":"response.failed","response":{"error":{"code":"server_error"}}}`
	for _, tc := range []struct{ prefix, event, want string }{
		{"", unavailable, "subscription_sharing_usage_unavailable"},
		{"", serverError, "upstream_error"},
		{"", `{"type":"error","code":"invalid_image"}`, "stream_interrupted"},
		{delta, unavailable, "stream_interrupted"},
		{delta, serverError, "stream_interrupted"},
		{delta, `{"type":"error","code":"unrecognized"}`, "stream_interrupted"},
		{delta, `{"type":"response.failed","response":null}`, "stream_invalid"},
		{delta, `{"type":"response.failed","response":{"error":null}}`, "stream_invalid"},
		{delta, `{"type":"error","code":"subscription_sharing_usage_limit_exceeded"}`, "subscription_sharing_usage_limit_exceeded"},
		{delta, `{"type":"response.failed","response":{"error":{"code":"chatpass_v2_scope_not_authorized"}}}`, "chatpass_v2_scope_not_authorized"},
	} {
		reader := strings.NewReader(tc.prefix + "data: " + tc.event + "\n\n")
		got, failure := readStream(reader, nil, maxStreamBytes, nil)
		if got != nil || failure == nil || failure.Code != tc.want {
			t.Errorf("event %q after %q: got %s, %#v, want %s", tc.event, tc.prefix, got, failure, tc.want)
		}
	}
}

const (
	message   = `{"type":"message","role":"assistant","status":"completed","content":[{"type":"output_text","text":"OK","annotations":[]}]}`
	refusal   = `{"type":"message","role":"assistant","status":"completed","content":[{"type":"refusal","refusal":"declined"}]}`
	reasoning = `{"type":"reasoning","id":"rs1","summary":[],"encrypted_content":"opaque"}`
)

func checkCompletion(t *testing.T, body string, valid bool) {
	t.Helper()
	got, failure := readStream(strings.NewReader(completion(body)), toolSet{"assess": "noca"}, maxStreamBytes, nil)
	if valid {
		if failure != nil || string(got) != body {
			t.Fatalf("expected complete output, got %s, %v", got, failure)
		}
	} else if got != nil || failure == nil || failure.Code != "stream_invalid" {
		t.Fatalf("expected stream_invalid and no calls, got %s, %v", got, failure)
	}
}

func TestCompletedResponseRequiresResult(t *testing.T) {
	const prefix = `{"id":"resp-1","model":"test","object":"response","status":"completed","output":[`
	empty := strings.Replace(message, `"OK"`, `""`, 1)
	for _, tc := range []struct {
		name, output string
		valid        bool
	}{
		{"assistant", message, true},
		{"refusal", refusal, true},
		{"reasoning and text", reasoning + "," + message, true},
		{"reasoning only", reasoning, false},
		{"empty text", empty, false},
		{"whitespace only", strings.Replace(message, `"OK"`, `"  \n"`, 1), false},
		{"reasoning and empty text", reasoning + "," + empty, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			checkCompletion(t, prefix+tc.output+"]}", tc.valid)
		})
	}
}

func TestCompletedResponseWithIncompleteDetails(t *testing.T) {
	const field = `"incomplete_details":`
	checkCompletion(t, strings.Replace(completed, "{", "{"+field+`null,`, 1), true)
	checkCompletion(t, strings.Replace(completed, "{", "{"+field+`{"reason":"max_output_tokens"},`, 1), false)
}

func TestCompletedResponseMetadata(t *testing.T) {
	const rest = `"id":"resp-1","model":"test","object":"response","status":"completed","output":[` + message + `]}`
	for _, tc := range []struct {
		fields string
		valid  bool
	}{
		{"", true},
		{`"created_at":null,"usage":null,`, true},
		{`"created_at":1.5,"usage":{"input_tokens":3},`, true},
		{`"created_at":"unexpected",`, false},
		{`"usage":"unknown",`, false},
	} {
		checkCompletion(t, "{"+tc.fields+rest, tc.valid)
	}
}

func TestMixedOutputRequiresCompleteItems(t *testing.T) {
	// A valid tool call at the end must never mask a malformed earlier item.
	for _, tc := range []struct {
		name  string
		item  string
		valid bool
	}{
		{"assistant", message, true},
		{"empty text before tool", strings.Replace(message, `"OK"`, `""`, 1), true},
		{"whitespace before tool", strings.Replace(message, `"OK"`, `"  \n"`, 1), true},
		{"null logprobs", strings.Replace(message, `"annotations":[]`, `"logprobs":null`, 1), true},
		{"logprobs", strings.Replace(message, `"annotations":[]`, `"logprobs":[{"token":"OK","logprob":-1,"top_logprobs":[]}]`, 1), true},
		{"invalid logprob", strings.Replace(message, `"annotations":[]`, `"logprobs":[null]`, 1), false},
		{"refusal", refusal, true},
		{"optional reasoning status", reasoning, true},
		{"missing encrypted reasoning ID", strings.Replace(reasoning, `"id":"rs1",`, "", 1), false},
		{"empty encrypted reasoning ID", strings.Replace(reasoning, "rs1", "", 1), false},
		{"reasoning summary", `{"type":"reasoning","id":"rs1","summary":[{"type":"summary_text","text":"done"}]}`, true},
		{"missing summary text", `{"type":"reasoning","id":"rs1","summary":[{"type":"summary_text"}]}`, false},
		{"null summary entry", `{"type":"reasoning","id":"rs1","summary":[null]}`, false},
		{"null reasoning entry", `{"type":"reasoning","id":"rs1","content":[null]}`, false},
		{"invalid encrypted content", `{"type":"reasoning","id":"rs1","encrypted_content":true}`, false},
		{"partial arguments", `{"type":"function_call","call_id":"c3","namespace":"noca","name":"assess","arguments":"{","status":"completed"}`, false},
		{"nonobject arguments", `{"type":"function_call","call_id":"c3","namespace":"noca","name":"assess","arguments":"null","status":"completed"}`, false},
		{"incomplete reasoning", `{"type":"reasoning","status":"in_progress","summary":[]}`, false},
		{"incomplete message", strings.Replace(message, "completed", "incomplete", 1), false},
		{"wrong role", strings.Replace(message, "assistant", "user", 1), false},
		{"missing content", `{"type":"message","role":"assistant","status":"completed"}`, false},
		{"empty content", `{"type":"message","role":"assistant","status":"completed","content":[]}`, false},
		{"null content", `{"type":"message","role":"assistant","status":"completed","content":null}`, false},
		{"wrong content type", `{"type":"message","role":"assistant","status":"completed","content":"OK"}`, false},
		{"missing text", strings.Replace(message, `"text":"OK",`, "", 1), false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			body := strings.Replace(completed, `"output":[`, `"output":[`+tc.item+",", 1)
			checkCompletion(t, body, tc.valid)
		})
	}
}

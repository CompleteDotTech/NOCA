// SPDX-License-Identifier: Apache-2.0

package responses

import (
	"strings"
	"testing"
)

func TestMixedOutputRequiresCompleteItems(t *testing.T) {
	// A valid tool call at the end must never mask a malformed earlier item.
	const message = `{"type":"message","role":"assistant","status":"completed","content":[{"type":"output_text","text":"OK","annotations":[]}]}`
	const reasoning = `{"type":"reasoning","id":"rs1","summary":[],"encrypted_content":"opaque"}`
	for _, tc := range []struct {
		name  string
		item  string
		valid bool
	}{
		{"assistant", message, true},
		{"refusal", `{"type":"message","role":"assistant","status":"completed","content":[{"type":"refusal","refusal":"declined"}]}`, true},
		{"optional reasoning status", reasoning, true},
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
			got, failure := readStream(strings.NewReader(completion(body)), toolSet{"assess": "noca"}, maxStreamBytes)
			if tc.valid {
				if failure != nil || string(got) != body {
					t.Fatalf("expected complete mixed output, got %s, %v", got, failure)
				}
			} else if got != nil || failure == nil || failure.Code != "stream_invalid" {
				t.Fatalf("expected stream_invalid and no calls, got %s, %v", got, failure)
			}
		})
	}
}

// SPDX-License-Identifier: Apache-2.0

package responses

import (
	"bytes"
	"errors"
	"net/http"
	"strings"
	"testing"
)

func TestReplayRemovedDeferredTool(t *testing.T) {
	const body = `{"model":"test","tools":[{"type":"function","name":"terminal"}],"input":[
		{"type":"function_call","name":"mcp_docs_lookup","namespace":"mcp_docs_lookup","call_id":"c1","arguments":"{}"},
		{"type":"function_call_output","call_id":"c1","output":"saved result"}
	]}`
	got, tools, err := translate([]byte(body), "test", Standard)
	if err != nil || !bytes.Contains(got, []byte(`"namespace":"mcp_docs_lookup"`)) {
		t.Fatalf("lost the prior namespace: %v, %s", err, got)
	}
	const output = `{"id":"r","object":"response","model":"test","status":"completed","output":[
		{"type":"function_call","name":"mcp_docs_lookup","namespace":"mcp_docs_lookup",
		 "call_id":"c2","arguments":"{}","status":"completed"}
	]}`
	if tools.validResponse([]byte(output)) || tools.validChoice(object{"type": "function", "name": "mcp_docs_lookup"}) {
		t.Fatal("a replayed call must not authorize a new use of a removed tool")
	}
	for _, invalid := range []string{
		strings.Replace(body, `"namespace":"mcp_docs_lookup"`, `"namespace":"other"`, 1),
		strings.ReplaceAll(body, "mcp_docs_lookup", "terminal"), // Declared tools still require noca.
	} {
		if _, _, err := translate([]byte(invalid), "test", Standard); err == nil {
			t.Fatal("accepted a mismatched namespace")
		}
	}
}

func TestRejectOversizedTranslatedRequest(t *testing.T) {
	// Each '<' occupies one byte locally but six after JSON escaping.
	body := `{"model":"test","input":[{"role":"user","content":"` + strings.Repeat("<", MaxRequestBytes/6) + `"}]}`
	got, _, err := translate([]byte(body), "test", Standard)
	var detail *Error
	if got != nil || !errors.As(err, &detail) || detail.Status != http.StatusRequestEntityTooLarge || detail.Code != "request_too_large" {
		t.Fatalf("expected request_too_large after translation, got %v", err)
	}
}

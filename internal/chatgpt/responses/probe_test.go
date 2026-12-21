// SPDX-License-Identifier: Apache-2.0

package responses

import (
	"errors"
	"io"
	"net/http"
	"strings"
	"testing"
	"testing/synctest"
	"time"
)

func TestProbeWireChecks(t *testing.T) {
	const payload = `{"model":"test","stream":true,"store":false,"service_tier":"ultrafast"}`
	for _, tc := range []struct {
		tier ServiceTier
		from string
		to   string
	}{
		{Standard, `"ultrafast"`, "null"},
		{Standard, `"ultrafast"`, `""`},
		{Fast, `"ultrafast"`, `"fast"`},
		{Ultrafast, `,"service_tier":"ultrafast"`, ""},
		{Ultrafast, `"ultrafast"`, `"default"`},
		{Ultrafast, `"test"`, `"other"`},
		{Ultrafast, "true", "false"},
		{Ultrafast, "false", "true"},
		{Ultrafast, "false", "null"},
		{Ultrafast, `"store":false,`, ""},
	} {
		if matchesProbe([]byte(strings.Replace(payload, tc.from, tc.to, 1)), "test", tc.tier) {
			t.Errorf("accepted %q replaced by %q for %s", tc.from, tc.to, tc.tier.Name())
		}
	}
}

func TestProbePreservesReportedTier(t *testing.T) {
	reply := `{"service_tier":"default",` + completed[1:]
	for tier, wire := range map[ServiceTier]string{Standard: "", Fast: "priority", Ultrafast: "ultrafast"} {
		client := testClient(t, 200, completion(reply), "text/event-stream", func(req *http.Request) {
			verifyWireTier(t, req, wire)
		})
		got, err := client.Probe(t.Context(), "synthetic", "test", tier, []byte(requestJSON))
		if err != nil || string(got.Response) != reply || got.TextSpan != 0 || got.TextBytes != 0 || got.FirstDeltaBytes != 0 {
			t.Errorf("unexpected tool response for %q, error %v", tier, err)
		}
	}
}

func TestProbeTimesTextOnly(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		const empty = `data: {"type":"response.output_text.delta","delta":""}` + "\n\n"
		const space = `data: {"type":"response.output_text.delta","delta":" "}` + "\n\n"
		const text = `data: {"type":"response.output_text.delta","delta":"OK"}` + "\n\n"
		const tool = `data: {"type":"response.function_call_arguments.delta","delta":"{}"}` + "\n\n"
		const reply = `{"id":"r","model":"test","object":"response","status":"completed","output":[` + message + `]}`
		reader, writer := io.Pipe()
		go func() {
			defer func() { _ = writer.Close() }()
			for _, event := range []string{tool, empty, space, empty, text, empty, tool, completion(reply)} {
				time.Sleep(time.Second)
				if _, err := io.WriteString(writer, event); err != nil {
					return
				}
			}
		}()
		client := NewTestClient(func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: 200, Body: reader}, nil
		})
		got, err := client.Probe(t.Context(), "synthetic", "test", Fast, []byte(requestJSON))
		if err != nil || string(got.Response) != reply || got.TextBytes != 3 || got.FirstDeltaBytes != 1 || got.TextSpan != 2*time.Second {
			t.Fatalf("got %d bytes over %v, error %v", got.TextBytes, got.TextSpan, err)
		}
	})
}

func TestProbeDiscardsPartialMeasurements(t *testing.T) {
	const delta = `data: {"type":"response.output_text.delta","delta":"private"}` + "\n\n"
	for _, tc := range []struct{ suffix, code string }{
		{"", "stream_interrupted"},
		{`data: {"type":"response.output_text.delta","delta":123}` + "\n\n", "stream_invalid"},
		{`data: {"type":"error","code":"subscription_sharing_usage_limit_exceeded"}` + "\n\n", "subscription_sharing_usage_limit_exceeded"},
	} {
		client := testClient(t, 200, delta+tc.suffix, "", nil)
		got, err := client.Probe(t.Context(), "synthetic", "test", Fast, []byte(requestJSON))
		var failed *Error
		if !errors.As(err, &failed) || failed.Code != tc.code || failed.RequestID != "req_123" {
			t.Errorf("expected sanitized error %s and request ID, got %v", tc.code, err)
		}
		if got.Response != nil || got.TextBytes != 0 || got.FirstDeltaBytes != 0 || got.TextSpan != 0 {
			t.Error("exposed partial probe")
		}
	}
}

func TestAgentIgnoresDeltaContents(t *testing.T) {
	// Agent calls consume only the completion, never incremental text.
	body := `data: {"type":"response.output_text.delta","delta":123}` + "\n\n" + completion(completed)
	client := testClient(t, 200, body, "", nil)
	got, err := client.Complete(t.Context(), "synthetic", "test", Fast, []byte(requestJSON))
	if err != nil || string(got) != completed {
		t.Fatalf("normal inference started validating delta contents: %v", err)
	}
}

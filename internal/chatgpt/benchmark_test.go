// SPDX-License-Identifier: Apache-2.0

package chatgpt

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/NVIDIA/NOCA/internal/chatgpt/responses"
)

func benchmarkSample(first int, reported string) responses.ProbeResult {
	words := make([]string, 140)
	for i := range words {
		words[i] = strconv.Itoa(first + i)
	}
	const response = `{
		"model":"selected-2026-10-01", "service_tier":%q,
		"output":[{"type":"reasoning"},{"type":"message","content":[{"type":"output_text","text":%q}]}],
		"usage":{"output_tokens":283,"output_tokens_details":{"reasoning_tokens":3}}
	}`
	return responses.ProbeResult{
		Response: []byte(fmt.Sprintf(response, reported, strings.Join(words, " "))),
		TextSpan: time.Second, TextBytes: len(strings.Join(words, " ")), FirstDeltaBytes: 3,
	}
}

func TestBenchmarkMatchedPairs(t *testing.T) {
	want := []responses.ServiceTier{responses.Standard, responses.Ultrafast, responses.Ultrafast, responses.Standard}
	durations := []time.Duration{5 * time.Second, 250 * time.Millisecond, 750 * time.Millisecond, 3 * time.Second}
	tiers := []string{"default", "default", "ultrafast", "private-data"}
	var previous []byte
	calls := 0
	probe := func(ctx context.Context, speed responses.ServiceTier, body []byte) (responses.ProbeResult, error) {
		i := calls
		calls++
		if ctx != t.Context() || i >= len(want) || speed != want[i] {
			t.Fatalf("unexpected probe %d at %s", i, speed)
		}
		if i%2 == 1 && !bytes.Equal(previous, body) {
			t.Fatal("comparison changed the prompt")
		}
		previous = body
		first := []int{101, 101, 501, 501}[i]
		verifyBenchmarkPrompt(t, body, first)
		sample := benchmarkSample(first, tiers[i])
		sample.TextSpan = durations[i]
		return sample, nil
	}
	got, err := benchmark(t.Context(), "selected", responses.Ultrafast, probe)
	// 560 non-reasoning tokens per tier over 8 s and 1 s respectively.
	if err != nil || calls != 4 || got.Standard != 70 || got.Requested != 560 {
		t.Fatalf("unexpected throughput over %d calls: %+v, %v", calls, got, err)
	}
	if got.StandardTiers != [2]string{"default", "unknown"} || got.RequestedTiers != [2]string{"default", "ultrafast"} {
		t.Fatalf("lost or unsafe tier reports: %+v", got)
	}
}

func verifyBenchmarkPrompt(t *testing.T, body []byte, first int) {
	t.Helper()
	var request struct {
		Model string
		Input []struct{ Role, Content string }
	}
	if json.Unmarshal(body, &request) != nil || request.Model != "selected" || bytes.Contains(body, []byte("service_tier")) {
		t.Fatal("expected a model request without a client-supplied tier")
	}
	sequence := fmt.Sprintf("%d through %d", first, first+139)
	if len(request.Input) != 1 || request.Input[0].Role != "user" || !strings.Contains(request.Input[0].Content, sequence) {
		t.Fatal("incorrect sequence prompt")
	}
}

func TestBenchmarkModelSnapshots(t *testing.T) {
	const model = "gpt-6.2-sol"
	for _, tc := range []struct {
		returned string
		valid    bool
	}{
		{model, true},
		{model + "-2026-12-01", true},
		{model + "-2026-13-50", false},
		{model + "-other", false},
		{"gpt-6.1-sol", false},
	} {
		sample := benchmarkSample(101, "default")
		sample.Response = bytes.Replace(sample.Response, []byte("selected-2026-10-01"), []byte(tc.returned), 1)
		var data benchmarkReply
		if err := data.validate(sample, model, "", 101); (err == nil) != tc.valid {
			t.Errorf("unexpected result for %q: %v", tc.returned, err)
		}
	}
}

func TestBenchmarkRejectsUnreliableSamples(t *testing.T) {
	good := benchmarkSample(101, "priority")
	for _, tc := range []struct{ from, to string }{
		{"selected-2026-10-01", "selected-2026-10-02"},
		{"output_text", "refusal"},
		{"101 102", "101 103"},
		{"240", "private-data"},
		{"240", "240 241"},
		{"283", "0"},
		{`"reasoning_tokens":3`, `"reasoning_tokens":-1`},
		{`"reasoning_tokens":3`, `"reasoning_tokens":283`},
		{`"reasoning_tokens":3`, ""},
		{`"usage"`, "private-data"},
	} {
		sample := good
		sample.Response = bytes.Replace(good.Response, []byte(tc.from), []byte(tc.to), 1)
		var data benchmarkReply
		err := data.validate(sample, "selected", "selected-2026-10-01", 101)
		if err == nil || strings.Contains(err.Error(), "private-data") {
			t.Errorf("bad or unsafe result replacing %q with %q: %v", tc.from, tc.to, err)
		}
	}
	for _, sample := range []responses.ProbeResult{
		{Response: good.Response, TextSpan: time.Second, TextBytes: good.TextBytes, FirstDeltaBytes: 100},
		{Response: good.Response, TextSpan: time.Microsecond, TextBytes: good.TextBytes, FirstDeltaBytes: 3},
		{Response: good.Response, TextSpan: time.Second, TextBytes: good.TextBytes - 1, FirstDeltaBytes: 3},
	} {
		var data benchmarkReply
		if data.validate(sample, "selected", "", 101) == nil {
			t.Error("used buffered text as a speed measurement")
		}
	}
}

func TestBenchmarkStopsOnError(t *testing.T) {
	failure := &responses.Error{Code: "upstream_error"}
	calls := 0
	probe := func(context.Context, responses.ServiceTier, []byte) (responses.ProbeResult, error) {
		calls++
		if calls == 1 {
			return benchmarkSample(101, "default"), nil
		}
		return responses.ProbeResult{}, failure
	}
	if _, err := benchmark(t.Context(), "selected", responses.Standard, probe); err == nil || calls != 0 {
		t.Fatal("started a benchmark without an accelerated speed")
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := benchmark(ctx, "selected", responses.Fast, probe); !errors.Is(err, context.Canceled) || calls != 0 {
		t.Fatal("started a cancelled benchmark")
	}
	got, err := benchmark(t.Context(), "selected", responses.Fast, probe)
	if !errors.Is(err, failure) || calls != 2 || got != (benchmarkResult{}) {
		t.Fatalf("expected one failure and no retry or partial result: %d calls, %v", calls, err)
	}
}

func TestBenchmarkReportsMeasurementsBeforeStrictFailure(t *testing.T) {
	for _, strict := range []bool{false, true} {
		n := 0
		l := liveLauncher(responses.Fast, func(_ context.Context, speed responses.ServiceTier, _ []byte) (responses.ProbeResult, error) {
			first := []int{101, 101, 501, 501}[n]
			n++
			sample := benchmarkSample(first, "default")
			if speed == responses.Fast {
				sample.TextSpan /= 10
			}
			return sample, nil
		})
		err := l.Benchmark(t.Context(), "selected", strict)
		out := l.Stdout.(*bytes.Buffer).String()
		if (err != nil) != strict || n != 4 || !strings.Contains(out, "Speed confirmation unverified") ||
			!strings.Contains(out, "10.00x") || !strings.Contains(out, "Fast               2800.0 tokens/sec") {
			t.Fatalf("timing affected tier verification or strict mode lost the report: %v %q", err, out)
		}
	}
}

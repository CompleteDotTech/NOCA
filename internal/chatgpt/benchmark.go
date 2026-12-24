// SPDX-License-Identifier: Apache-2.0

package chatgpt

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"time"

	"github.com/NVIDIA/NOCA/internal/chatgpt/responses"
)

type benchmarkResult struct {
	Standard, Requested           float64
	StandardTiers, RequestedTiers [2]string
}

const benchmarkNumbers = 140

// Reverse the order for the second pair and change the sequence to keep the
// repeated prompt from systematically favoring one speed. A rate is the total
// non-reasoning output tokens divided by total text streaming time, excluding
// time to first text. It never substitutes for a provider tier confirmation.
func benchmark(ctx context.Context, model string, tier responses.ServiceTier, probe probeFunc) (benchmarkResult, error) {
	if tier != responses.Fast && tier != responses.Ultrafast {
		return benchmarkResult{}, errors.New("benchmark requires fast or ultrafast")
	}
	type totals struct {
		tokens, seconds float64
		tiers           [2]string
	}
	samples := map[responses.ServiceTier]*totals{responses.Standard: {}, tier: {}}
	var snapshot string
	for i, speed := range [...]responses.ServiceTier{responses.Standard, tier, tier, responses.Standard} {
		if err := ctx.Err(); err != nil {
			return benchmarkResult{}, err
		}
		pair := i / 2
		first := [2]int{101, 501}[pair]
		prompt := fmt.Sprintf("Output the integers %d through %d inclusive, separated by single spaces. Output only the numbers, in order, on one line.", first, first+benchmarkNumbers-1)
		body, err := json.Marshal(map[string]any{
			"model": model, "store": false, "stream": false,
			"input": []map[string]string{{"role": "user", "content": prompt}},
		})
		if err != nil {
			return benchmarkResult{}, err
		}
		reply, err := probe(ctx, speed, body)
		if err != nil {
			return benchmarkResult{}, err
		}
		var data benchmarkReply
		if err := data.validate(reply, model, snapshot, first); err != nil {
			return benchmarkResult{}, err
		}
		snapshot = data.Model
		s := samples[speed]
		s.tokens += float64(data.Usage.Output - *data.Usage.Details.Reasoning)
		s.seconds += reply.TextSpan.Seconds()
		s.tiers[pair] = reportedTier(reply.Response)
	}
	base, target := samples[responses.Standard], samples[tier]
	return benchmarkResult{
		Standard: base.tokens / base.seconds, Requested: target.tokens / target.seconds,
		StandardTiers: base.tiers, RequestedTiers: target.tiers,
	}, nil
}

type benchmarkReply struct {
	Model  string
	Output []struct {
		Type    string
		Content []struct{ Type, Text string }
	}
	Usage struct {
		Output  int `json:"output_tokens"`
		Details struct {
			Reasoning *int `json:"reasoning_tokens"`
		} `json:"output_tokens_details"`
	}
}

func (r *benchmarkReply) validate(reply responses.ProbeResult, model, snapshot string, first int) error {
	// A buffered response can yield hundreds of events in one local read.
	// The first delta precedes the timer. Reject large initial batches
	// rather than counting most of the output in a tiny remaining interval.
	if reply.TextSpan < 10*time.Millisecond || reply.FirstDeltaBytes <= 0 || reply.FirstDeltaBytes > reply.TextBytes/10 {
		return errors.New("benchmark needs a measurable stream of text deltas")
	}
	if json.Unmarshal(reply.Response, r) != nil {
		return errors.New("invalid benchmark response")
	}
	if !matchesModel(model, r.Model) {
		return errors.New("benchmark returned another model")
	}
	if snapshot != "" && r.Model != snapshot {
		return errors.New("benchmark model changed between samples")
	}
	reasoning := r.Usage.Details.Reasoning
	if reasoning == nil || *reasoning < 0 || *reasoning >= r.Usage.Output {
		return errors.New("benchmark needs valid output and reasoning token counts")
	}
	if !r.validSequence(first, reply.TextBytes) {
		return errors.New("benchmark response did not match the requested sequence")
	}
	return nil
}

func (r *benchmarkReply) validSequence(first, streamedBytes int) bool {
	var text strings.Builder
	for _, item := range r.Output {
		if item.Type == "reasoning" {
			continue
		}
		if item.Type != "message" {
			return false
		}
		for _, part := range item.Content {
			if part.Type != "output_text" {
				return false
			}
			text.WriteString(part.Text)
		}
	}
	if text.Len() != streamedBytes {
		return false
	}
	next := first
	for word := range strings.FieldsSeq(text.String()) {
		if word != strconv.Itoa(next) {
			return false
		}
		next++
	}
	return next == first+benchmarkNumbers
}

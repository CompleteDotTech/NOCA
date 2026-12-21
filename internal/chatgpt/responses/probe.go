// SPDX-License-Identifier: Apache-2.0

package responses

import (
	"context"
	"encoding/json"
	"time"
)

// ProbeResult contains the validated completion and the interval between
// the first and last nonempty text deltas. A single delta has zero span.
type ProbeResult struct {
	Response        []byte
	TextSpan        time.Duration
	TextBytes       int
	FirstDeltaBytes int
}

// Probe checks the outgoing request and times streamed text for a synthetic
// diagnostic. Completion metadata remains the provider's own report.
func (c *Client) Probe(ctx context.Context, token, model string, tier ServiceTier, body []byte) (ProbeResult, error) {
	var timing textTiming
	response, err := c.complete(ctx, token, model, tier, body, &timing)
	if err != nil {
		return ProbeResult{}, err
	}
	return ProbeResult{
		Response: response, TextSpan: timing.last.Sub(timing.first),
		TextBytes: timing.totalBytes, FirstDeltaBytes: timing.firstBytes,
	}, nil
}

// Check the actual serialized request just before dispatch. Standard must
// omit service_tier entirely, including when an explicit null would decode
// to the same zero value.
func matchesProbe(payload []byte, model string, tier ServiceTier) bool {
	var wire struct {
		Model  string
		Stream bool
		Store  *bool
		Tier   json.RawMessage `json:"service_tier"`
	}
	if json.Unmarshal(payload, &wire) != nil || wire.Model != model || !wire.Stream || wire.Store == nil || *wire.Store {
		return false
	}
	if tier == Standard {
		return wire.Tier == nil
	}
	var sent ServiceTier
	return json.Unmarshal(wire.Tier, &sent) == nil && sent == tier
}

type textTiming struct {
	first, last            time.Time
	firstBytes, totalBytes int
}

func (t *textTiming) observe(data []byte) *Error {
	if t == nil {
		return nil // Normal agent calls don't decode or time text deltas.
	}
	var event struct{ Delta string }
	if json.Unmarshal(data, &event) != nil {
		return invalidStream()
	}
	if event.Delta != "" {
		t.last = time.Now()
		if t.totalBytes == 0 {
			t.first = t.last
			t.firstBytes = len(event.Delta)
		}
		t.totalBytes += len(event.Delta)
	}
	return nil
}

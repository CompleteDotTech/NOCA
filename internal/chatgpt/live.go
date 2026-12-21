// SPDX-License-Identifier: Apache-2.0

package chatgpt

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"

	"github.com/NVIDIA/NOCA/internal/chatgpt/responses"
)

type probeFunc func(context.Context, responses.ServiceTier, []byte) (responses.ProbeResult, error)

// A benchmark can also request Standard on the same verified registration.
// Both diagnostics use the same request encoder and stream checks as the relay.
func (l *Launcher) newProbe(ctx context.Context, model string, tier responses.ServiceTier) (probeFunc, error) {
	_, access, err := l.authorize(ctx, model, tier)
	if err != nil {
		return nil, err
	}
	return func(ctx context.Context, selected responses.ServiceTier, body []byte) (responses.ProbeResult, error) {
		if selected != tier && selected != responses.Standard {
			return responses.ProbeResult{}, errors.New("unexpected diagnostic speed")
		}
		token, err := access(ctx)
		if err != nil {
			return responses.ProbeResult{}, err
		}
		return l.Provider.Probe(ctx, token, model, selected, body)
	}, nil
}

// Report only recognized values from the completed response. Missing or
// malformed metadata is separate from the validity of the model's output.
func reportedTier(raw []byte) string {
	var result struct {
		Tier string `json:"service_tier"`
	}
	if json.Unmarshal(raw, &result) != nil {
		return "unknown"
	}
	switch result.Tier {
	case "":
		return "missing"
	case "default", "auto", "standard", "fast", "priority", "ultrafast", "flex":
		return result.Tier
	default:
		return "unknown"
	}
}

func (l *Launcher) LiveCheck(ctx context.Context, model string, strict bool) error {
	tier := responses.Standard
	if l.ServiceTier != nil {
		tier = *l.ServiceTier
	}
	if strict && tier == responses.Standard {
		return errors.New("--strict-tier requires --service-tier fast or ultrafast")
	}
	probe, err := l.newProbe(ctx, model, tier)
	if err != nil {
		return err
	}
	var reported []string
	err = Check(ctx, model, func(ctx context.Context, body []byte) ([]byte, error) {
		result, err := probe(ctx, tier, body)
		if err != nil {
			return nil, err
		}
		reported = append(reported, reportedTier(result.Response))
		return result.Response, nil
	})
	if err != nil {
		return err
	}
	if _, err := fmt.Fprintln(l.Stdout, "Planning           PASS\nTool history       PASS\nImage assessment   PASS"); err != nil {
		return err
	}
	return l.reportSpeed(model, tier, reported, strict)
}

// Strict mode applies only after both functional checks or both benchmark
// pairs succeed. A timing difference cannot confirm a provider service tier.
func (l *Launcher) reportSpeed(model string, tier responses.ServiceTier, reported []string, strict bool) error {
	status := "unverified"
	switch {
	case tier == responses.Standard:
		status = "not requested"
	case len(reported) == 2 && tier.Accepts(reported[0]) && tier.Accepts(reported[1]):
		status = "confirmed"
	}
	const summary = `Model              %s
Requested speed    %s
Catalog support    confirmed
Outgoing requests  verified
Reported tiers     %s
Speed confirmation %s
`
	if _, err := fmt.Fprintf(l.Stdout, summary, model, tier.Name(), strings.Join(reported, ", "), status); err != nil {
		return err
	}
	if status != "unverified" {
		return nil
	}
	const message = "OpenAI did not confirm the requested speed on both responses"
	if strict {
		return errors.New(message)
	}
	_, err := fmt.Fprintln(l.Stderr, "Warning — "+message)
	return err
}

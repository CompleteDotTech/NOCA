// SPDX-License-Identifier: Apache-2.0

package chatgpt

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"strings"
	"testing"

	"github.com/NVIDIA/NOCA/internal/chatgpt/responses"
	"github.com/NVIDIA/NOCA/internal/chatgpt/session"
)

type diagnosticAccount struct {
	*account
	probe probeFunc
}

func (a *diagnosticAccount) Probe(ctx context.Context, token, model string, tier responses.ServiceTier, body []byte) (responses.ProbeResult, error) {
	if token != a.token || model != "selected" {
		return responses.ProbeResult{}, errors.New("wrong diagnostic model or stale token")
	}
	return a.probe(ctx, tier, body)
}

func liveLauncher(tier responses.ServiceTier, probe probeFunc) *Launcher {
	a := &diagnosticAccount{&account{"original", "first"}, probe}
	return &Launcher{Profile: "lab", Profiles: a, Provider: a, ServiceTier: &tier, Stdout: new(bytes.Buffer), Stderr: new(bytes.Buffer)}
}

func liveReplies(t *testing.T, want responses.ServiceTier, first, second, color string) probeFunc {
	t.Helper()
	return func(_ context.Context, tier responses.ServiceTier, body []byte) (responses.ProbeResult, error) {
		var request checkRequest
		if tier != want || json.Unmarshal(body, &request) != nil || len(request.Tools) != 1 {
			t.Fatal("unexpected diagnostic request")
		}
		name := request.Tools[0].Name
		args, label := testPlan, first
		if name == "assess" {
			observation := verifyCheckHistory(t, request.Input)
			args = strings.NewReplacer("obs-1", observation, "blue", color).Replace(testAssessment)
			label = second
		}
		reply := bytes.Replace(checkReply(t, name, args), []byte(`"model":"test"`), []byte(`"model":"selected"`), 1)
		if label != "" {
			reply = append([]byte(`{"service_tier":"`+label+`",`), reply[1:]...)
		}
		return responses.ProbeResult{Response: reply}, nil
	}
}

func TestLiveSpeedAndFunctionality(t *testing.T) {
	for _, tc := range []struct {
		tier                responses.ServiceTier
		first, second, want string
	}{
		{responses.Standard, "", "default", "not requested"},
		{responses.Fast, "priority", "fast", "confirmed"},
		{responses.Ultrafast, "ultrafast", "ultrafast", "confirmed"},
		{responses.Ultrafast, "default", "default", "unverified"},
		{responses.Fast, "", "priority", "unverified"},
		{responses.Ultrafast, "ultrafast", "priority", "unverified"},
		{responses.Ultrafast, "private-data", "ultrafast", "unverified"},
	} {
		for _, strict := range []bool{false, true} {
			if strict && tc.tier == responses.Standard {
				continue
			}
			l := liveLauncher(tc.tier, liveReplies(t, tc.tier, tc.first, tc.second, "blue"))
			err := l.LiveCheck(t.Context(), "selected", strict)
			wantErr := strict && tc.want == "unverified"
			wantWarning := !strict && tc.want == "unverified"
			out, log := l.Stdout.(*bytes.Buffer).String(), l.Stderr.(*bytes.Buffer).String()
			if (err != nil) != wantErr || strings.Contains(log, "Warning") != wantWarning ||
				!strings.Contains(out, "Speed confirmation "+tc.want) || strings.Count(out, "PASS") != 3 ||
				!strings.Contains(out, "Outgoing requests  verified") || strings.Contains(out+log, "private-data") {
				t.Errorf("unexpected check for %+v strict=%v: %v %q %q", tc, strict, err, out, log)
			}
		}
	}
}

func TestLiveFunctionalFailureTakesPriority(t *testing.T) {
	for _, strict := range []bool{false, true} {
		l := liveLauncher(responses.Fast, liveReplies(t, responses.Fast, "default", "default", "red"))
		err := l.LiveCheck(t.Context(), "selected", strict)
		if err == nil || !strings.Contains(err.Error(), "color") || l.Stdout.(*bytes.Buffer).Len() != 0 {
			t.Errorf("tier mismatch masked a bad assessment: %v", err)
		}
	}
}

func TestProbeBindsProfileAndSpeed(t *testing.T) {
	l := liveLauncher(responses.Fast, func(context.Context, responses.ServiceTier, []byte) (responses.ProbeResult, error) {
		return responses.ProbeResult{}, io.EOF
	})
	probe, err := l.newProbe(t.Context(), "selected", responses.Fast)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := probe(t.Context(), responses.Ultrafast, nil); err == nil || errors.Is(err, io.EOF) {
		t.Fatal("probed a speed outside the binding")
	}
	a := l.Profiles.(*diagnosticAccount)
	a.token = "rotated"
	if _, err := probe(t.Context(), responses.Standard, nil); !errors.Is(err, io.EOF) {
		t.Fatal("lost provider error after token rotation")
	}
	a.id = "other"
	if _, err := probe(t.Context(), responses.Fast, nil); !errors.Is(err, session.ErrLoginRequired) {
		t.Fatal("changed profile during a diagnostic")
	}
}

func TestReportedTierRedaction(t *testing.T) {
	for raw, want := range map[string]string{
		`{"service_tier":"priority"}`: "priority", `{}`: "missing", `{"service_tier":null}`: "missing",
		`{"service_tier":"private-data"}`: "unknown", `{"service_tier":123}`: "unknown",
	} {
		if got := reportedTier([]byte(raw)); got != want {
			t.Errorf("reported %q instead of %q", got, want)
		}
	}
}

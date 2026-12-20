// SPDX-License-Identifier: Apache-2.0

package chatgpt

import (
	"encoding/json"
	"os"
	"slices"
	"testing"

	"github.com/NVIDIA/NOCA/internal/chatgpt/responses"
)

func TestRetryablePlanErrorContract(t *testing.T) {
	data, err := os.ReadFile("../../agent/tests/fixtures/chatgpt_errors.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		RetryableStatuses []int    `json:"retryable_statuses"`
		RetryableCodes    []string `json:"retryable_codes"`
		TerminalCodes     []string `json:"terminal_codes"`
		UnknownCode       string   `json:"unknown_code"`
	}
	if err := json.Unmarshal(data, &fixture); err != nil {
		t.Fatal(err)
	}
	codes := slices.Concat(fixture.RetryableCodes, fixture.TerminalCodes, []string{fixture.UnknownCode})
	for _, code := range codes {
		transient := slices.Contains(fixture.RetryableCodes, code)
		for status := 400; status < 600; status++ {
			want := transient && slices.Contains(fixture.RetryableStatuses, status)
			if got := retryablePlanError(&responses.Error{Status: status, Code: code}); got != want {
				t.Errorf("retryablePlanError(%d, %q) = %t, want %t", status, code, got, want)
			}
		}
	}
}

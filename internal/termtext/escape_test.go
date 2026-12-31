// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package termtext

import "testing"

func TestEscape(t *testing.T) {
	for _, tc := range []struct{ input, want string }{
		{"café\t雪 👩‍💻\r\nsecond\n", "café\t雪 👩‍💻\nsecond\n"},
		{"\x00\r\b\x1b\x7f\u0085\u009f", "\\u0000\\u000d\\u0008\\u001b\\u007f\\u0085\\u009f"},
		{"a\x9bb", "a\uFFFDb"},
	} {
		if got := Escape(tc.input); got != tc.want || Escape(got) != got {
			t.Errorf("Escape(%q) = %q, want stable %q", tc.input, got, tc.want)
		}
	}
	if got := Escape("first\x1b") + Escape("[fragment"); got != "first\\u001b[fragment" {
		t.Fatalf("adjacent fragments = %q", got)
	}
}

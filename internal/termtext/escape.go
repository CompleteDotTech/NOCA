// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

// Package termtext prepares untrusted text for display before terminal styling.
package termtext

import (
	"fmt"
	"strings"
	"unicode"
	"unicode/utf8"
)

// Escape quotes each control character independently, so a control sequence
// split across log entries is inert. Preserve tabs and normal line breaks.
// Unicode escapes also preserve decoded values when applied to serialized JSON,
// whose encoder already quotes C0 controls but leaves DEL and C1 intact.
func Escape(text string) string {
	text = strings.ToValidUTF8(text, "\uFFFD")
	text = strings.ReplaceAll(text, "\r\n", "\n")
	var b strings.Builder
	start := 0
	for i, r := range text {
		if r == '\n' || r == '\t' || !unicode.IsControl(r) {
			continue
		}
		b.WriteString(text[start:i])
		_, _ = fmt.Fprintf(&b, "\\u%04x", r)
		start = i + utf8.RuneLen(r)
	}
	if start == 0 {
		return text
	}
	b.WriteString(text[start:])
	return b.String()
}

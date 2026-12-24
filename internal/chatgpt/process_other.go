// SPDX-License-Identifier: Apache-2.0

//go:build !unix

package chatgpt

import "os/exec"

// Browser workstations can run login --ssh without Unix process groups.
// Keep CommandContext's default cancellation on these platforms.
func configureInterrupt(*exec.Cmd) {}

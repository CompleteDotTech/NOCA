// SPDX-License-Identifier: Apache-2.0

//go:build unix

package chatgpt

import (
	"os"
	"os/exec"
	"syscall"
)

// Forward Ctrl+C once so the agent can persist interrupted state.
func configureInterrupt(cmd *exec.Cmd) {
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	cmd.Cancel = func() error { return cmd.Process.Signal(os.Interrupt) }
}

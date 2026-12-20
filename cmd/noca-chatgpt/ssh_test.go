// SPDX-License-Identifier: Apache-2.0

package main

import (
	"bytes"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestSSHLoginDestinations(t *testing.T) {
	for _, host := range []string{"home", "lab-2.example", "person@desktop.example"} {
		if !sshDestination.MatchString(host) {
			t.Errorf("rejected %q", host)
		}
	}
	for _, host := range []string{"-t", "user@-v", "a host", "example/path", "@", "a;b"} {
		if sshDestination.MatchString(host) {
			t.Errorf("accepted %q", host)
		}
	}
}

func TestSSHLoginRejectsBrokenRemoteWithoutExposingOutput(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("HOME", dir)
	t.Setenv("XDG_CONFIG_HOME", dir)
	t.Setenv("PATH", dir)
	const ssh = `#!/bin/sh
set -eu
case "$*" in
  *"ClearAllForwardings=yes"*"-- lab ~/.local/bin/noca-chatgpt login-peer") ;;
  *) exit 91 ;;
esac
IFS= read -r request
printf '%s\n' '"https://unexpected.invalid/?id_token_hint=private"'
exit 4
`
	if err := os.WriteFile(filepath.Join(dir, "ssh"), []byte(ssh), 0700); err != nil {
		t.Fatal(err)
	}
	var out bytes.Buffer
	err := run(t.Context(), []string{"login", "--ssh", "lab"}, &out, &out)
	if err == nil || out.Len() != 0 || strings.Contains(err.Error(), "private") {
		t.Fatal("invalid peer response must fail without revealing protocol data")
	}
	if _, err := os.Stat(filepath.Join(dir, "noca-agent")); !os.IsNotExist(err) {
		t.Fatal("workstation should not have a local account")
	}
}

func TestLoginPeerRejectsDirectTerminalUse(t *testing.T) {
	t.Setenv("SSH_CONNECTION", "")
	var out bytes.Buffer
	if err := run(t.Context(), []string{"login-peer"}, &out, &out); err == nil || out.Len() != 0 {
		t.Fatal("login-peer should be an internal SSH command")
	}
}

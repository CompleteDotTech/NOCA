// SPDX-License-Identifier: Apache-2.0

package main

import (
	"bytes"
	"context"
	"errors"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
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

func fakeLoginSSH(t *testing.T, script string) string {
	t.Helper()
	dir := t.TempDir()
	t.Setenv("HOME", dir)
	t.Setenv("XDG_CONFIG_HOME", dir)
	t.Setenv("PATH", dir)
	const ssh = `#!/bin/sh
set -eu
case "$*" in
  *"ForkAfterAuthentication=no"*"StdinNull=no"*"ClearAllForwardings=yes"*"-- lab ~/.local/bin/noca-chatgpt login-peer") ;;
  *) exit 91 ;;
esac
IFS= read -r request
: > "$HOME/started"
`
	if err := os.WriteFile(filepath.Join(dir, "ssh"), []byte(ssh+script), 0700); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if _, err := os.Stat(filepath.Join(dir, "started")); err != nil {
			t.Error("SSH stub did not receive a request with the expected command")
		}
	})
	return dir
}

const fakeAuthorize = `
port=${request##*:}
port=${port%\}}
printf '"https://auth.openai.com/api/accounts/authorize?state=unique&redirect_uri=http://127.0.0.1:%s/auth/callback"\n' "$port"
`

func TestSSHLoginRejectsBrokenRemoteWithoutExposingOutput(t *testing.T) {
	dir := fakeLoginSSH(t, `
printf '%s\n' '"https://unexpected.invalid/?id_token_hint=private"'
exit 4
`)
	var out bytes.Buffer
	err := run(t.Context(), []string{"login", "--ssh", "lab"}, &out, &out)
	if err == nil || out.Len() != 0 || strings.Contains(err.Error(), "private") {
		t.Fatal("invalid peer response must fail without revealing protocol data")
	}
	if _, err := os.Stat(filepath.Join(dir, "noca-agent")); !os.IsNotExist(err) {
		t.Fatal("workstation should not have a local account")
	}
}

func TestSSHLoginDisconnectClosesBrowser(t *testing.T) {
	dir := fakeLoginSSH(t, fakeAuthorize+`
while [ ! -f "$HOME/shown" ]; do /bin/sleep 0.01; done
exit 255
`)
	ctx, cancel := context.WithTimeout(t.Context(), 4*time.Second)
	defer cancel()
	var endpoint string
	show := func(link string) error {
		u, err := url.Parse(link)
		if err != nil {
			return err
		}
		endpoint = u.Host
		return os.WriteFile(filepath.Join(dir, "shown"), nil, 0600)
	}
	err := sshLogin("lab", io.Discard)(ctx, "lab", 0, show)
	if !errors.Is(err, errSSHLogin) || ctx.Err() != nil || endpoint == "" {
		t.Fatalf("did not stop on SSH disconnect: %v", err)
	}
	listener, err := net.Listen("tcp4", endpoint)
	if err != nil {
		t.Fatal("browser listener remained open")
	}
	_ = listener.Close()
}

func TestSSHLoginWaitsForConfirmation(t *testing.T) {
	for _, status := range []string{"0", "4"} {
		t.Run(status, func(t *testing.T) {
			fakeLoginSSH(t, fakeAuthorize+`
IFS= read -r reply
case "$reply" in
  *unique*accepted*) exit `+status+` ;;
  *) exit 92 ;;
esac
`)
			ctx, cancel := context.WithTimeout(t.Context(), 4*time.Second)
			defer cancel()
			err := sshLogin("lab", io.Discard)(ctx, "lab", 0, func(link string) error {
				completeLocalLogin(t, link)
				return nil
			})
			if status == "0" && err != nil {
				t.Fatal(err)
			}
			if status != "0" && !errors.Is(err, errSSHLogin) {
				t.Fatalf("missing SSH confirmation failure: %v", err)
			}
		})
	}
}

func completeLocalLogin(t *testing.T, link string) {
	t.Helper()
	u, err := url.Parse(link)
	if err != nil || u.Hostname() != "127.0.0.1" {
		t.Fatal("expected a loopback link")
	}
	client := http.Client{
		Timeout:       time.Second,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	for target, status := range []int{http.StatusFound, http.StatusOK} {
		if target == 1 {
			u.Path, u.RawQuery = "/auth/callback", "state=unique&code=accepted"
		}
		resp, err := client.Get(u.String())
		if err != nil {
			t.Fatal(err)
		}
		_ = resp.Body.Close()
		if resp.StatusCode != status {
			t.Fatalf("unexpected loopback status %d", resp.StatusCode)
		}
	}
}

func TestLoginPeerCancellationWithInheritedStdin(t *testing.T) {
	if os.Getenv("NOCA_TEST_LOGIN_PEER") == "1" {
		ctx, cancel := context.WithTimeout(t.Context(), 100*time.Millisecond)
		defer cancel()
		err := run(ctx, []string{"login-peer"}, io.Discard, io.Discard)
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("unexpected peer result: %v", err)
		}
		return
	}
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, os.Args[0], "-test.run=^TestLoginPeerCancellationWithInheritedStdin$")
	cmd.Env = append(os.Environ(), "NOCA_TEST_LOGIN_PEER=1", "SSH_CONNECTION=synthetic", "XDG_CONFIG_HOME="+t.TempDir())
	writer, err := cmd.StdinPipe()
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = writer.Close() }()
	if err := cmd.Run(); err != nil {
		t.Fatalf("peer failed to exit with stdin held open: %v", err)
	}
}

func TestLoginPeerRejectsDirectTerminalUse(t *testing.T) {
	t.Setenv("SSH_CONNECTION", "")
	var out bytes.Buffer
	if err := run(t.Context(), []string{"login-peer"}, &out, &out); err == nil || out.Len() != 0 {
		t.Fatal("login-peer should be an internal SSH command")
	}
}

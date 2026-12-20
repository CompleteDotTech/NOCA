// SPDX-License-Identifier: Apache-2.0

package main

import (
	"context"
	"errors"
	"io"
	"os"
	"os/exec"
	"regexp"
	"time"

	"github.com/NVIDIA/NOCA/internal/chatgpt/session"
	"golang.org/x/term"
)

// Only a hostname, user@host or SSH config alias belongs in argv. The
// remote command is constant. Select nonstandard ports via an SSH alias.
var sshDestination = regexp.MustCompile(`^([a-zA-Z0-9_][a-zA-Z0-9_.-]*@)?[a-zA-Z0-9][a-zA-Z0-9_.-]*$`)

func sshLogin(host string, stderr io.Writer) func(context.Context, string, int, func(string) error) error {
	return func(ctx context.Context, profile string, port int, show func(string) error) error {
		if !sshDestination.MatchString(host) {
			return errors.New("use an SSH alias, host or user@host for --ssh")
		}
		ctx, cancel := context.WithTimeout(ctx, 5*time.Minute)
		defer cancel()
		cmd := exec.CommandContext(ctx, "ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
			"-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no", "-o", "ForwardX11=no",
			"--", host, "~/.local/bin/noca-chatgpt login-peer")
		cmd.Stderr = stderr
		writer, err := cmd.StdinPipe()
		if err != nil {
			return err
		}
		defer func() { _ = writer.Close() }()
		reader, err := cmd.StdoutPipe()
		if err != nil {
			return err
		}
		if err := cmd.Start(); err != nil {
			return err
		}
		err = session.LoginViaPeer(ctx, profile, port, show, reader, writer)
		_ = writer.Close()
		if err != nil {
			cancel()
		}
		waitErr := cmd.Wait()
		if err != nil {
			return err
		}
		if waitErr != nil {
			return errors.New("SSH host did not confirm ChatGPT sign-in")
		}
		return nil
	}
}

// login-peer speaks a private protocol, never an interactive command.
// In particular, a returning authorization can contain an ID token hint.
func serveLogin(ctx context.Context, store *session.Store) error {
	if os.Getenv("SSH_CONNECTION") == "" || term.IsTerminal(int(os.Stdin.Fd())) || term.IsTerminal(int(os.Stdout.Fd())) {
		return errors.New("use noca-chatgpt login --ssh HOST from your browser workstation")
	}
	return store.LoginPeer(ctx, os.Stdin, os.Stdout)
}

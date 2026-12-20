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

const sshLoginTimeout = 5 * time.Minute

var errSSHLogin = errors.New("SSH host did not confirm ChatGPT sign-in")

func sshLogin(host string, stderr io.Writer) func(context.Context, string, int, func(string) error) error {
	return func(ctx context.Context, profile string, port int, show func(string) error) error {
		if !sshDestination.MatchString(host) {
			return errors.New("use an SSH alias, host or user@host for --ssh")
		}
		ctx, cancel := context.WithTimeout(ctx, sshLoginTimeout)
		defer cancel()
		cmd := exec.CommandContext(ctx, "ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
			"-o", "ForkAfterAuthentication=no", "-o", "StdinNull=no",
			"-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no", "-o", "ForwardX11=no",
			"--", host, "~/.local/bin/noca-chatgpt login-peer")
		cmd.Stderr = stderr
		cmd.WaitDelay = 5 * time.Second
		// Own the read end so Wait can run concurrently with the protocol.
		// StdoutPipe would let Wait close the reader during a read.
		reader, stdout, err := os.Pipe()
		if err != nil {
			return err
		}
		defer func() { _ = reader.Close() }()
		cmd.Stdout = stdout
		writer, err := cmd.StdinPipe()
		if err != nil {
			_ = stdout.Close()
			return err
		}
		err = cmd.Start()
		_ = stdout.Close()
		if err != nil {
			return err
		}
		browser, disconnected := context.WithCancelCause(ctx)
		wait := make(chan error, 1)
		go func() {
			err := cmd.Wait()
			disconnected(errSSHLogin)
			wait <- err
		}()
		err = session.LoginViaPeer(browser, profile, port, show, reader, writer)
		_ = writer.Close()
		if err != nil {
			cancel()
		}
		waitErr := <-wait
		if err != nil {
			return err
		}
		if waitErr != nil {
			return errSSHLogin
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
	// Inherited SSH descriptors can be blocking. Even Close cannot always
	// interrupt such a read. This dedicated command must exit on cancellation.
	ctx, cancel := context.WithTimeout(ctx, sshLoginTimeout)
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- store.LoginPeer(ctx, os.Stdin, os.Stdout) }()
	select {
	case err := <-done:
		return err
	case <-ctx.Done():
		return ctx.Err()
	}
}

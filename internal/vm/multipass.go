// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package vm

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/netip"
	"os/exec"
	"regexp"
	"strconv"
	"strings"
	"time"
)

var multipassIPv4Pattern = regexp.MustCompile(`\b(?:\d{1,3}\.){3}\d{1,3}\b`)

type CommandRunner interface {
	Run(context.Context, string, ...string) (string, error)
}

type OSCommandRunner struct{}

type commandError struct {
	Name   string
	Args   []string
	Output string
	Err    error
}

func (e commandError) Error() string {
	output := strings.TrimSpace(e.Output)
	message := ""
	if e.Err != nil {
		message = strings.TrimSpace(e.Err.Error())
	}
	if output != "" && message != "" {
		return output + "\n" + message
	}
	if output != "" {
		return output
	}
	if message != "" {
		return message
	}
	return "command failed"
}

func (e commandError) Unwrap() error {
	return e.Err
}

func (OSCommandRunner) Run(ctx context.Context, name string, args ...string) (string, error) {
	return runOSCommand(ctx, nil, name, args...)
}

func (OSCommandRunner) RunWithStdin(ctx context.Context, input io.Reader, name string, args ...string) (string, error) {
	return runOSCommand(ctx, input, name, args...)
}

func runOSCommand(ctx context.Context, input io.Reader, name string, args ...string) (string, error) {
	cmd := exec.CommandContext(ctx, name, args...)
	cmd.Stdin = input
	output, err := cmd.CombinedOutput()
	if err != nil {
		return "", commandError{
			Name:   name,
			Args:   append([]string(nil), args...),
			Output: string(output),
			Err:    err,
		}
	}
	return string(output), nil
}

type MultipassInfo struct {
	IPv4 string
}

type MultipassInstanceState string

const (
	MultipassStateRunning MultipassInstanceState = "running"
	MultipassStateStopped MultipassInstanceState = "stopped"
)

type LaunchOptions struct {
	Name      string
	CPUs      int
	Memory    string
	Disk      string
	Timeout   time.Duration
	CloudInit string
}

type MultipassClient struct {
	Runner CommandRunner
}

func NewMultipassClient() *MultipassClient {
	return &MultipassClient{Runner: OSCommandRunner{}}
}

func (c *MultipassClient) Check(ctx context.Context) error {
	_, err := c.runner().Run(ctx, "multipass", "version")
	if err != nil {
		return fmt.Errorf("check multipass availability: %w", err)
	}
	return nil
}

func (c *MultipassClient) Launch(ctx context.Context, opts LaunchOptions) error {
	runner, ok := c.runner().(interface {
		RunWithStdin(context.Context, io.Reader, string, ...string) (string, error)
	})
	if !ok {
		return errors.New("multipass command runner does not support stdin")
	}
	_, err := runner.RunWithStdin(
		ctx,
		strings.NewReader(opts.CloudInit),
		"multipass",
		"launch", "24.04",
		"--name", opts.Name,
		"--cpus", strconv.Itoa(opts.CPUs),
		"--memory", opts.Memory,
		"--disk", opts.Disk,
		"--timeout", strconv.Itoa(int(opts.Timeout/time.Second)),
		"--cloud-init", "-",
	)
	if err != nil {
		if isMultipassLaunchTimeout(err) || isMultipassLaunchTimeoutText(commandErrorText(err)) {
			return fmt.Errorf("timed out waiting for %s to launch: %w", opts.Name, err)
		}
		return fmt.Errorf("launch multipass vm %q: %w", opts.Name, err)
	}
	return nil
}

func (c *MultipassClient) InstanceState(ctx context.Context, name string) (MultipassInstanceState, error) {
	stdout, err := c.runner().Run(ctx, "multipass", "info", name, "--format", "json")
	if err != nil {
		return "", fmt.Errorf("inspect multipass vm %q state: %w", name, err)
	}
	var payload struct {
		Info map[string]struct {
			State string `json:"state"`
		} `json:"info"`
	}
	if err := json.Unmarshal([]byte(stdout), &payload); err != nil {
		return "", fmt.Errorf("decode multipass vm %q state: %w", name, err)
	}
	instance, ok := payload.Info[name]
	if !ok {
		return "", fmt.Errorf("multipass info did not include instance %q", name)
	}
	state := MultipassInstanceState(strings.ToLower(strings.TrimSpace(instance.State)))
	if state == "" {
		return "", fmt.Errorf("multipass info did not include state for %q", name)
	}
	return state, nil
}

func (c *MultipassClient) Clone(ctx context.Context, source, name string) error {
	if _, err := c.runner().Run(ctx, "multipass", "clone", source, "--name", name); err != nil {
		return fmt.Errorf("clone multipass vm %q as %q: %w", source, name, err)
	}
	return nil
}

func (c *MultipassClient) Start(ctx context.Context, name string) error {
	if _, err := c.runner().Run(ctx, "multipass", "start", name); err != nil {
		return fmt.Errorf("start multipass vm %q: %w", name, err)
	}
	return nil
}

func (c *MultipassClient) Stop(ctx context.Context, name string) error {
	if _, err := c.runner().Run(ctx, "multipass", "stop", name); err != nil {
		return fmt.Errorf("stop multipass vm %q: %w", name, err)
	}
	return nil
}

func (c *MultipassClient) WaitForCloudInit(ctx context.Context, name string) error {
	stdout, err := c.runner().Run(ctx, "multipass", "exec", name, "--", "cloud-init", "status", "--wait")
	if err != nil && !cloudInitWaitCompleted(stdout+"\n"+commandErrorText(err)) {
		return fmt.Errorf("wait for cloud-init on %q: %w", name, err)
	}
	return nil
}

func (c *MultipassClient) Exec(ctx context.Context, name string, args ...string) error {
	commandArgs := append([]string{"exec", name, "--"}, args...)
	_, err := c.runner().Run(ctx, "multipass", commandArgs...)
	if err != nil {
		return fmt.Errorf("exec in %q failed: %s: %w", name, summarizeMultipassExecError(err), err)
	}
	return nil
}

// ExecWithStdin delivers credential-bearing scripts over stdin, never argv.
// Output from these commands is intentionally excluded from errors: a shell
// failure can echo a fragment of the script or an encoded credential.
func (c *MultipassClient) ExecWithStdin(ctx context.Context, name, input string, args ...string) error {
	runner, ok := c.runner().(interface {
		RunWithStdin(context.Context, io.Reader, string, ...string) (string, error)
	})
	if !ok {
		return errors.New("multipass command runner does not support stdin")
	}
	commandArgs := append([]string{"exec", name, "--"}, args...)
	if _, err := runner.RunWithStdin(ctx, strings.NewReader(input+"\n"), "multipass", commandArgs...); err != nil {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		return fmt.Errorf("credential setup in %q failed (command output withheld)", name)
	}
	return nil
}

func (c *MultipassClient) Info(ctx context.Context, name string) (MultipassInfo, error) {
	stdout, err := c.runner().Run(ctx, "multipass", "info", name)
	if err != nil {
		return MultipassInfo{}, fmt.Errorf("inspect multipass vm %q: %w", name, err)
	}

	ipv4, err := parseMultipassIPv4(stdout)
	if err != nil {
		return MultipassInfo{}, fmt.Errorf("multipass info for %q did not include IPv4", name)
	}

	return MultipassInfo{IPv4: ipv4}, nil
}

func (c *MultipassClient) Delete(ctx context.Context, name string) error {
	if _, err := c.runner().Run(ctx, "multipass", "delete", "--purge", name); err != nil {
		return fmt.Errorf("delete multipass vm %q: %w", name, err)
	}
	return nil
}

func (c *MultipassClient) runner() CommandRunner {
	if c != nil && c.Runner != nil {
		return c.Runner
	}
	return OSCommandRunner{}
}

func parseMultipassIPv4(stdout string) (string, error) {
	inIPv4Section := false

	for _, line := range strings.Split(stdout, "\n") {
		trimmed := strings.TrimSpace(line)
		if trimmed == "" {
			continue
		}

		if after, ok := strings.CutPrefix(trimmed, "IPv4:"); ok {
			inIPv4Section = true
			if ipv4, ok := firstIPv4(after); ok {
				return ipv4, nil
			}
			continue
		}

		if !inIPv4Section {
			continue
		}

		if ipv4, ok := firstIPv4(trimmed); ok {
			return ipv4, nil
		}
		if strings.Contains(trimmed, ":") && !strings.HasPrefix(trimmed, "-") {
			break
		}
	}

	return "", fmt.Errorf("no IPv4 found")
}

func firstIPv4(text string) (string, bool) {
	for _, candidate := range multipassIPv4Pattern.FindAllString(text, -1) {
		addr, err := netip.ParseAddr(candidate)
		if err == nil && addr.Is4() {
			return addr.String(), true
		}
	}
	return "", false
}

func cloudInitWaitCompleted(stdout string) bool {
	normalized := strings.ToLower(stdout)
	return strings.Contains(normalized, "status: done") || strings.Contains(normalized, "extended_status: degraded done")
}

func isMissingMultipassInstanceError(err error) bool {
	if err == nil {
		return false
	}

	lower := strings.ToLower(err.Error() + "\n" + commandErrorText(err))
	return strings.Contains(lower, "does not exist") || strings.Contains(lower, "not found")
}

func isMultipassLaunchTimeout(err error) bool {
	if err == nil {
		return false
	}
	return isMultipassLaunchTimeoutText(err.Error())
}

func isMultipassLaunchTimeoutText(text string) bool {
	normalized := strings.ToLower(text)
	return strings.Contains(normalized, "timed out waiting for instance launch") ||
		strings.Contains(normalized, "timed out waiting for initialization to complete")
}

func commandErrorText(err error) string {
	if err == nil {
		return ""
	}
	var commandErr commandError
	if errors.As(err, &commandErr) {
		return commandErr.Error()
	}
	return err.Error()
}

func summarizeMultipassExecError(err error) string {
	output := commandErrorText(err)
	if output == "" {
		if err == nil {
			return "unknown error"
		}
		return err.Error()
	}

	lines := significantErrorLines(output, 6)
	if len(lines) == 0 {
		return firstNonEmptyLine(output)
	}
	return strings.Join(lines, "; ")
}

func significantErrorLines(output string, limit int) []string {
	var lines []string
	for _, line := range strings.Split(output, "\n") {
		trimmed := strings.TrimSpace(line)
		if trimmed == "" {
			continue
		}
		lower := strings.ToLower(trimmed)
		if strings.HasPrefix(trimmed, "E:") ||
			strings.HasPrefix(trimmed, "Err:") ||
			strings.Contains(lower, "error") ||
			strings.Contains(lower, "failed") {
			lines = append(lines, trimmed)
		}
		if len(lines) >= limit {
			break
		}
	}
	return lines
}

func firstNonEmptyLine(output string) string {
	for _, line := range strings.Split(output, "\n") {
		if trimmed := strings.TrimSpace(line); trimmed != "" {
			return trimmed
		}
	}
	return strings.TrimSpace(output)
}

// ExecProvisionScript runs only credential-free installation/startup scripts.
// Unlike ExecWithStdin, its output may be logged and returned to the user.
func (c *MultipassClient) ExecProvisionScript(ctx context.Context, name, script string) (string, error) {
	runner, ok := c.runner().(interface {
		RunWithStdin(context.Context, io.Reader, string, ...string) (string, error)
	})
	if !ok {
		return "", errors.New("multipass command runner does not support stdin")
	}
	// Read the entire public script before executing it, so package tools cannot
	// consume script source from stdin. Only this credential-free script may be
	// placed in the guest bash process's argv.
	output, err := runner.RunWithStdin(ctx, strings.NewReader(script+"\n"), "multipass", "exec", name, "--", "sudo", "-n", "bash", "-c", desktopPublicStdinCommand)
	// OSCommandRunner carries failed command output in commandError.
	var failure commandError
	if errors.As(err, &failure) {
		return failure.Output, failure.Err
	}
	return output, err
}

const desktopPublicStdinCommand = `script=$(cat); exec bash -c "$script" </dev/null`

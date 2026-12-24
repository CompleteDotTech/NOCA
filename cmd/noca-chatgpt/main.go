// SPDX-License-Identifier: Apache-2.0

// Command noca-chatgpt runs the standalone NOCA agent using a ChatGPT plan.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/NVIDIA/NOCA/internal/chatgpt"
	"github.com/NVIDIA/NOCA/internal/chatgpt/responses"
	"github.com/NVIDIA/NOCA/internal/chatgpt/session"
)

const help = `Use your ChatGPT plan with the standalone NOCA agent.

  noca-chatgpt login [--ssh HOST] [--callback-port PORT]
  noca-chatgpt status
  noca-chatgpt models
  noca-chatgpt check --live --model SLUG [--service-tier SPEED] [--strict-tier]
  noca-chatgpt benchmark --live --model SLUG --service-tier fast|ultrafast [--strict-tier]
  noca-chatgpt agent [--service-tier SPEED] [--fork-image DIGEST] [--volume NAME] [--local-terminal-port PORT] -- COMMAND [ARGS...]
  noca-chatgpt logout

Every command accepts --profile NAME (default "default") after its name.
Speeds are standard, fast and ultrafast. The faster options can use more plan allowance.
Use "agent -- config --check" for offline validation of chatgpt.toml.
"check --live" uses up to two plan requests for synthetic planning and vision.
"benchmark --live" uses up to four plan requests to compare text speed with Standard.
Add --strict-tier to require both accelerated replies to confirm Fast or Ultrafast.
`

func main() {
	// A closed output pipe must allow the launcher to stop its container and
	// remove temporary files, even if writing the final diagnostic fails too.
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM, syscall.SIGHUP, syscall.SIGPIPE)
	code := 0
	if err := run(ctx, os.Args[1:], os.Stdout, os.Stderr); err != nil {
		code = report(err, os.Stderr)
	}
	cancel()
	if code != 0 {
		os.Exit(code)
	}
}

func report(err error, stderr io.Writer) int {
	var exit *exec.ExitError
	var upstream *responses.Error
	switch {
	case errors.Is(err, flag.ErrHelp):
		return 0
	case errors.As(err, &exit):
		if status, ok := exit.Sys().(syscall.WaitStatus); ok && status.Signaled() {
			return 128 + int(status.Signal())
		}
		if exit.ExitCode() < 0 {
			return 130
		}
		return exit.ExitCode()
	case errors.As(err, &upstream):
		_, _ = fmt.Fprintln(stderr, chatgpt.Diagnostic(upstream))
	default:
		_, _ = fmt.Fprintln(stderr, err)
	}
	return 1
}

type options struct {
	profile, volume, forkImage, model string
	serviceTier                       *responses.ServiceTier
	sshHost                           string
	port, terminalPort                int
	live, strictTier                  bool
}

// These flags change the destination of credentials or the agent build.
// An unset shell variable must not silently select the default.
func nonempty(dest *string) func(string) error {
	return func(value string) error {
		if strings.TrimSpace(value) == "" {
			return errors.New("value must not be empty")
		}
		*dest = value
		return nil
	}
}

// Parse ports in decimal even with leading zeros. Only the callback
// listener can use an explicit zero to request a free port.
func decimalPort(dest *int, allowZero bool) func(string) error {
	return func(value string) error {
		port, err := strconv.ParseUint(value, 10, 16)
		if err != nil || (!allowZero && port == 0) {
			return errors.New("invalid decimal port")
		}
		*dest = int(port)
		return nil
	}
}

func (o *options) parse(command string, args []string, stderr io.Writer) ([]string, error) {
	flags := flag.NewFlagSet("noca-chatgpt "+command, flag.ContinueOnError)
	flags.SetOutput(stderr)
	flags.StringVar(&o.profile, "profile", "default", "local label for one ChatGPT registration")
	if command == "agent" || command == "check" || command == "benchmark" {
		flags.Func("service-tier", "request standard, fast or ultrafast `speed` for this invocation", func(value string) error {
			tier, err := responses.ParseServiceTier(value)
			if err == nil {
				o.serviceTier = &tier
			}
			return err
		})
	}
	switch command {
	case "login":
		flags.Func("callback-port", "loopback `port` for the browser (0 selects a free port)", decimalPort(&o.port, true))
		flags.Func("ssh", "authorize the profile on a trusted SSH `host` using this workstation's browser", nonempty(&o.sshHost))
	case "check", "benchmark":
		usage := "use up to two ChatGPT plan requests for synthetic planning and vision"
		if command == "benchmark" {
			usage = "use up to four ChatGPT plan requests to compare Fast or Ultrafast with Standard"
		}
		flags.BoolVar(&o.live, "live", false, usage)
		flags.BoolVar(&o.strictTier, "strict-tier", false, "require confirmation of both Fast or Ultrafast requests")
		flags.StringVar(&o.model, "model", "", "slug listed by noca-chatgpt models")
	case "agent":
		flags.Usage = func() {
			_, _ = fmt.Fprint(flags.Output(), `Usage: noca-chatgpt agent [options] -- COMMAND [ARGS...]

Supported agent commands
  run, resume                       Use the selected ChatGPT profile
  config, pause, stop               Inspect settings or control a task
  list, status, result, events      Inspect saved tasks
  respond, replan                   Queue task input
  lite-start, lite-tools, lite-status, lite-terminate
  lite-request, lite-view           Contact a controller without a model

For command options use noca-chatgpt agent -- COMMAND --help.
Use --volume to select task storage. Native global flags are unavailable here.

Launcher options
`)
			flags.PrintDefaults()
		}
		flags.Func("fork-image", "pinned fork image `digest` with resumable plan errors", nonempty(&o.forkImage))
		flags.StringVar(&o.volume, "volume", "noca-agent-state", "Podman volume for persistent task data")
		flags.Func("local-terminal-port", "use an HTTPS terminal controller on this host's loopback `port`", decimalPort(&o.terminalPort, false))
	case "status", "models", "logout", "login-peer":
	default:
		return nil, errors.New("unknown command. Run noca-chatgpt --help")
	}
	if err := flags.Parse(args); err != nil {
		return nil, err
	}
	if command != "agent" && flags.NArg() != 0 {
		return nil, errors.New("unexpected arguments")
	}
	return flags.Args(), nil
}

func run(ctx context.Context, args []string, stdout, stderr io.Writer) error {
	if len(args) == 0 || args[0] == "--help" || args[0] == "-h" {
		_, err := fmt.Fprint(stdout, help)
		return err
	}
	var opt options
	child, err := opt.parse(args[0], args[1:], stderr)
	if err != nil {
		return err
	}
	config, err := os.UserConfigDir()
	if err != nil {
		return err
	}
	dir := filepath.Join(config, "noca-agent")
	store := session.New(filepath.Join(dir, "chatgpt"))
	client := responses.New()
	launcher := chatgpt.Launcher{ConfigDir: dir, Profile: opt.profile, ForkImage: opt.forkImage, Volume: opt.volume, ServiceTier: opt.serviceTier,
		LocalTerminalPort: opt.terminalPort, Profiles: store, Provider: client, Stdout: stdout, Stderr: stderr}
	switch args[0] {
	case "agent":
		return launcher.Agent(ctx, child)
	case "login-peer":
		return serveLogin(ctx, store)
	case "login":
		return opt.login(ctx, store, stdout, stderr)
	case "status":
		return printStatus(ctx, store, opt.profile, stdout)
	case "models":
		return listModels(ctx, store, client, opt.profile, stdout)
	case "check", "benchmark":
		if !opt.live || opt.model == "" {
			return fmt.Errorf("%s requires --live and --model SLUG", args[0])
		}
		if args[0] == "benchmark" {
			return launcher.Benchmark(ctx, opt.model, opt.strictTier)
		}
		return launcher.LiveCheck(ctx, opt.model, opt.strictTier)
	case "logout":
		if err := store.Logout(ctx, opt.profile); err != nil {
			return err
		}
		_, err = fmt.Fprintf(stdout, "Signed out of %s.\n", opt.profile)
	}
	return err
}

func (o options) login(ctx context.Context, store *session.Store, stdout, stderr io.Writer) error {
	login := store.Login
	if o.sshHost != "" {
		login = sshLogin(o.sshHost, stderr)
	}
	if err := login(ctx, o.profile, o.port, func(url string) error {
		_, err := fmt.Fprintf(stderr, "Continue with ChatGPT in your browser within five minutes\n%s\n", url)
		return err
	}); err != nil {
		return err
	}
	_, err := fmt.Fprintf(stdout, "Profile %s will use your ChatGPT plan. Manage usage at %s\n", o.profile, chatgpt.UsageURL)
	return err
}

func printStatus(ctx context.Context, store *session.Store, profile string, out io.Writer) error {
	state, err := store.Status(ctx, profile)
	if err != nil && !errors.Is(err, session.ErrLoginRequired) {
		return err
	}
	_, err = fmt.Fprintf(out, "Profile %s\nSigned in (local record) %t\nChatGPT plan enabled %t\nManage usage at %s\n", profile, state.Connected, state.Enabled, chatgpt.UsageURL)
	return err
}

func listModels(ctx context.Context, store *session.Store, client *responses.Client, profile string, out io.Writer) error {
	ctx, cancel := context.WithTimeout(ctx, 45*time.Second)
	defer cancel()
	token, err := store.AccessToken(ctx, profile)
	if err != nil {
		return err
	}
	models, err := client.Models(ctx, token)
	if err != nil {
		return err
	}
	return printModels(profile, models, out)
}

func printModels(profile string, models []responses.Model, out io.Writer) error {
	if _, err := fmt.Fprintf(out, "ChatGPT plan for %s · Manage usage at %s\n", profile, chatgpt.UsageURL); err != nil {
		return err
	}
	for _, model := range models {
		speeds := []string{responses.Standard.Name()}
		for _, tier := range []responses.ServiceTier{responses.Fast, responses.Ultrafast} {
			if model.Supports(tier) {
				speeds = append(speeds, tier.Name())
			}
		}
		if _, err := fmt.Fprintf(out, "%s\t%s\t%s\n", model.Slug, model.DisplayName, strings.Join(speeds, ", ")); err != nil {
			return err
		}
	}
	return nil
}

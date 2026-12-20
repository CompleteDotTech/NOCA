// SPDX-License-Identifier: Apache-2.0

// Package chatgpt connects a foreground NOCA process to a host-owned ChatGPT session.
package chatgpt

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"slices"
	"strings"
	"syscall"
	"time"

	"github.com/NVIDIA/NOCA/internal/chatgpt/responses"
	"github.com/NVIDIA/NOCA/internal/chatgpt/session"
	"github.com/pelletier/go-toml/v2"
)

const (
	// The installed amd64 image is addressed by its platform manifest. The
	// release index is the same one pinned in 3p_agents/codex/Dockerfile.
	amd64Release = "ghcr.io/nvidia/noca@sha256:3f37f76646f58482aa8fe30f314cf8a1c969560223164b2560bea908d1f80bdb"
	releaseIndex = "ghcr.io/nvidia/noca@sha256:3428c54b5bf0eff4ce4fad57e80d9639af73d7c7da2b99664b2e1cd5e2c0354d"
	relayPort    = 18427
	modelEnv     = "NOCA_AGENT_MODELS__DEFAULT__"
)

type modelAPI interface {
	Models(context.Context, string) ([]responses.Model, error)
	Complete(context.Context, string, string, []byte) ([]byte, error)
}

type profileStore interface {
	Status(string) (session.Status, error)
	AccessTokenFor(context.Context, string, string) (string, error)
}

// Launcher keeps the host credentials and Podman options out of the agent's
// argument list. ForkImage opts in to recovery support in a locally built image.
type Launcher struct {
	ConfigDir, Profile, ForkImage, Volume string
	LocalTerminalPort                     int
	Profiles                              profileStore
	Provider                              modelAPI
	Stdout, Stderr                        io.Writer
}

type config struct {
	StateDir string                    `toml:"state_dir"`
	Models   map[string]map[string]any `toml:"models"`
	Limits   struct {
		Requests int     `toml:"max_model_requests"`
		Timeout  float64 `toml:"request_timeout_seconds"`
		Retries  int     `toml:"model_retries"`
	} `toml:"limits"`
	Services struct {
		CA        string  `toml:"ca_file"`
		Token     *string `toml:"auth_token"`
		TokenFile *string `toml:"auth_token_file"`
		TokenRef  *string `toml:"auth_token_ref"`
	} `toml:"services"`
}

func parseConfig(data []byte, fork bool) (config, error) {
	var c config
	c.Limits.Timeout = 60
	c.Limits.Requests = 64
	if err := toml.Unmarshal(data, &c); err != nil {
		// TOML decoder diagnostics can contain credentials.
		return c, errors.New("invalid chatgpt.toml")
	}
	if err := c.validateModel(); err != nil {
		return c, err
	}
	if c.Limits.Requests < 1 || !(c.Limits.Timeout > 0 && c.Limits.Timeout <= 86400) {
		return c, errors.New("set a positive request budget and a timeout of up to 86400 seconds")
	}
	if !fork && c.Limits.Retries != 0 {
		return c, errors.New("use model_retries = 0 with the signed release image")
	}
	if c.StateDir != "" && c.StateDir != "/var/lib/noca" {
		return c, errors.New("use --volume to select persistent state")
	}
	if c.Services.Token != nil || c.Services.TokenFile != nil || c.Services.TokenRef != nil {
		return c, errors.New("supply the controller token via NOCA_AGENT_SERVICES__AUTH_TOKEN")
	}
	if c.Services.CA != "" && c.Services.CA != "/config/service-ca.pem" {
		return c, errors.New("use /config/service-ca.pem for the private controller CA")
	}
	return c, nil
}

func (c config) validateModel() error {
	model := c.Models["default"]
	slug, _ := model["model"].(string)
	if len(c.Models) != 1 || strings.TrimSpace(slug) == "" || model["api"] != "responses" {
		return errors.New("set a model and api = \"responses\" in [models.default] only")
	}
	for field := range model {
		switch field {
		case "model", "api", "reasoning_effort", "schema_compatibility", "context_window":
		default:
			return errors.New("unsupported model setting in chatgpt.toml (the launcher supplies the URL and credentials)")
		}
	}
	return nil
}

// Bind the model and the verified registration once. Refreshes can rotate the
// session during a long task without switching which account pays for it.
func (l *Launcher) bind(ctx context.Context, model string) (string, completeFunc, error) {
	state, err := l.Profiles.Status(l.Profile)
	if err != nil {
		return "", nil, err
	}
	access := func(ctx context.Context) (string, error) {
		return l.Profiles.AccessTokenFor(ctx, l.Profile, state.ID)
	}
	token, err := access(ctx)
	if err != nil {
		return "", nil, err
	}
	catalogCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	models, err := l.Provider.Models(catalogCtx, token)
	if err != nil {
		return "", nil, err
	}
	if !slices.ContainsFunc(models, func(m responses.Model) bool { return m.Slug == model }) {
		return "", nil, errors.New("model unavailable on the selected ChatGPT profile. Run noca-chatgpt models for this profile")
	}
	_, _ = fmt.Fprintf(l.Stderr, "Using ChatGPT plan for profile %s. Manage usage at %s\n", l.Profile, UsageURL)
	return state.ID, func(ctx context.Context, body []byte) ([]byte, error) {
		current, err := access(ctx)
		if err != nil {
			return nil, err
		}
		return l.Provider.Complete(ctx, current, model, body)
	}, nil
}

func (l *Launcher) LiveCheck(ctx context.Context, model string) error {
	_, complete, err := l.bind(ctx, model)
	if err != nil {
		return err
	}
	return Check(ctx, model, complete)
}

var volumeName = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9_.-]*$`)
var pinnedImage = regexp.MustCompile(`^([a-zA-Z0-9][a-zA-Z0-9._:/-]*@)?sha256:[0-9a-f]{64}$`)

func (l *Launcher) image() (string, error) {
	if l.ForkImage != "" {
		if len(l.ForkImage) == 64 && pinnedImage.MatchString("sha256:"+l.ForkImage) {
			return l.ForkImage, nil
		}
		if !pinnedImage.MatchString(l.ForkImage) {
			return "", errors.New("--fork-image requires a local sha256 image ID or a repository pinned by digest")
		}
		return l.ForkImage, nil
	}
	if runtime.GOARCH == "amd64" {
		return amd64Release, nil
	}
	return releaseIndex, nil
}

func (l *Launcher) baseOptions() ([]string, error) {
	if l.LocalTerminalPort < 0 || l.LocalTerminalPort > 65535 || l.LocalTerminalPort == relayPort {
		return nil, errors.New("choose a local terminal port from 1 through 65535 other than the model relay port 18427")
	}
	if !volumeName.MatchString(l.Volume) {
		return nil, errors.New("invalid Podman volume name")
	}
	return []string{
		"run", "--rm", "--pull=never", "--init", "--read-only", "--http-proxy=false",
		"--userns=keep-id:uid=10001,gid=10001", "--user", "10001:10001",
		"--tmpfs", "/tmp:rw,nosuid,nodev,mode=1777", "--cap-drop=all", "--security-opt=no-new-privileges",
		"--mount", "type=volume,src=" + l.Volume + ",dst=/var/lib/noca",
	}, nil
}

func mount(source, dest string) string {
	// Only relabel per-invocation snapshots, never the operator's originals.
	return "--mount=type=bind,src=" + source + ",dst=" + dest + ",readonly,relabel=private"
}

func (l *Launcher) run(ctx context.Context, options []string, image, dir string, args []string) error {
	cid := "--cidfile=" + filepath.Join(dir, "container.id")
	if dir != "" {
		options = append(options, cid)
	}
	cmd := exec.CommandContext(ctx, "podman", append(append(options, image), args...)...)
	cmd.Env = slices.DeleteFunc(cmd.Environ(), func(v string) bool {
		return strings.HasPrefix(v, "NOCA_AGENT_SERVICES__AUTH_TOKEN=")
	})
	cmd.Stdout, cmd.Stderr = l.Stdout, l.Stderr
	// Forward Ctrl+C once so the agent can persist interrupted state.
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	cmd.Cancel = func() error { return cmd.Process.Signal(os.Interrupt) }
	cmd.WaitDelay = 10 * time.Second
	err := cmd.Run()
	if dir != "" && ctx.Err() != nil {
		// WaitDelay can kill the Podman client without stopping its container.
		// --ignore also covers a CID file already removed by --rm.
		cleanup, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		stop := exec.CommandContext(cleanup, "podman", "stop", "--ignore", "--time=2", cid)
		stop.Env = cmd.Env
		if stop.Run() != nil {
			_, _ = fmt.Fprintln(l.Stderr, "Could not confirm that Podman stopped the interrupted container.")
		}
	}
	return err
}

func (l *Launcher) Agent(ctx context.Context, args []string) error {
	if len(args) == 0 {
		return errors.New("specify an agent subcommand after --")
	}
	image, err := l.image()
	if err != nil {
		return err
	}
	options, err := l.baseOptions()
	if err != nil {
		return err
	}
	if slices.Contains(args, "--help") || slices.Contains(args, "-h") {
		return l.run(ctx, append(options, "--network=none"), image, "", args)
	}
	switch args[0] {
	case "list", "status", "result", "events", "respond", "replan", "lite-start", "lite-tools", "lite-status", "lite-terminate":
		return l.run(ctx, append(options, "--network=none"), image, "", args)
	case "run", "resume", "config", "pause", "stop", "lite-request", "lite-view":
	default:
		return errors.New("unsupported agent subcommand. Run noca-chatgpt agent -- --help")
	}
	return l.configured(ctx, args, options, image)
}

// A private snapshot binds what was validated to what Podman actually
// mounts, even when a config file is replaced concurrently.
func (l *Launcher) configured(ctx context.Context, args, options []string, image string) (result error) {
	dir, err := os.MkdirTemp("/dev/shm", "noca-chatgpt-")
	if err != nil {
		return err
	}
	defer func() { result = errors.Join(result, os.RemoveAll(dir)) }()
	data, err := os.ReadFile(filepath.Join(l.ConfigDir, "chatgpt.toml"))
	if err != nil {
		return err
	}
	cfg, err := parseConfig(data, l.ForkImage != "")
	if err != nil {
		return err
	}
	if err = os.WriteFile(filepath.Join(dir, "agent.toml"), data, 0600); err != nil {
		return err
	}
	options = append(options, mount(filepath.Join(dir, "agent.toml"), "/config/agent.toml"),
		"--env", "NOCA_AGENT_CONFIG=/config/agent.toml")
	if token := os.Getenv("NOCA_AGENT_SERVICES__AUTH_TOKEN"); token != "" {
		file := filepath.Join(dir, "service-key")
		if err := os.WriteFile(file, []byte(token), 0600); err != nil {
			return err
		}
		options = append(options, mount(file, "/run/noca-service-key"),
			"--env", "NOCA_AGENT_SERVICES__AUTH_TOKEN_FILE=/run/noca-service-key")
	}
	if cfg.Services.CA != "" {
		ca := filepath.Join(l.ConfigDir, "service-ca.pem")
		if info, err := os.Lstat(ca); err != nil || !info.Mode().IsRegular() {
			return errors.New("expected service-ca.pem beside chatgpt.toml")
		}
		pem, err := os.ReadFile(ca)
		if err != nil {
			return err
		}
		file := filepath.Join(dir, "service-ca.pem")
		if err := os.WriteFile(file, pem, 0600); err != nil {
			return err
		}
		options = append(options, mount(file, cfg.Services.CA))
	}
	return l.withModel(ctx, args, options, image, dir, cfg)
}

// A loopback-only controller needs its own pasta TCP mapping. Keep this
// explicit so a TOML file alone cannot expose host services to a container.
func (l *Launcher) network(options []string, command string, port int) []string {
	var mappings []string
	if port != 0 {
		mappings = append(mappings, fmt.Sprintf("-T,%d:%d", relayPort, port))
	}
	if p := l.LocalTerminalPort; p != 0 {
		options = append(options, "--env", fmt.Sprintf("NOCA_AGENT_SERVICES__TERMINAL_USE_URL=https://127.0.0.1:%d", p))
		mappings = append(mappings, fmt.Sprintf("-T,%d:%d", p, p))
	}
	if command == "config" {
		return append(options, "--network=none")
	}
	if len(mappings) > 0 {
		return append(options, "--network=pasta:"+strings.Join(mappings, ","))
	}
	return options
}

func (l *Launcher) withModel(ctx context.Context, args, options []string, image, dir string, cfg config) error {
	id, key := "offline", "offline"
	relayHostPort := 0
	if args[0] == "run" || args[0] == "resume" {
		model := strings.TrimSpace(cfg.Models["default"]["model"].(string))
		profile, complete, err := l.bind(ctx, model)
		if err != nil {
			return err
		}
		id = profile
		r := &relay{path: "/p/" + id + "/v1/responses", complete: complete, remaining: cfg.Limits.Requests,
			timeout: time.Duration(cfg.Limits.Timeout * 0.95 * float64(time.Second)), diagnostics: l.Stderr}
		port, closeRelay, err := r.listen(ctx)
		if err != nil {
			return err
		}
		defer closeRelay()
		key = r.key
		relayHostPort = port
	}
	options = l.network(options, args[0], relayHostPort)
	file := filepath.Join(dir, "model-key")
	if err := os.WriteFile(file, []byte(key), 0600); err != nil {
		return err
	}
	options = append(options, mount(file, "/run/noca-model-key"),
		"--env", fmt.Sprintf("%sBASE_URL=http://127.0.0.1:%d/p/%s/v1", modelEnv, relayPort, id),
		"--env", modelEnv+"API_KEY_FILE=/run/noca-model-key",
		"--env", fmt.Sprintf("NOCA_AGENT_LIMITS__MAX_MODEL_REQUESTS=%d", cfg.Limits.Requests))
	if l.ForkImage != "" {
		options = append(options, "--env", modelEnv+"CHATGPT_PLAN=true")
	} else {
		options = append(options, "--env", "NOCA_AGENT_LIMITS__MODEL_RETRIES=0")
	}
	return l.run(ctx, options, image, dir, args)
}

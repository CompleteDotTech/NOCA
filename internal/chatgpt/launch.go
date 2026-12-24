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
	"strconv"
	"strings"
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
)

type modelAPI interface {
	Models(context.Context, string) ([]responses.Model, error)
	Complete(context.Context, string, string, responses.ServiceTier, []byte) ([]byte, error)
	Probe(context.Context, string, string, responses.ServiceTier, []byte) (responses.ProbeResult, error)
}

type profileStore interface {
	Status(context.Context, string) (session.Status, error)
	AccessTokenFor(context.Context, string, string) (string, error)
}

// Launcher keeps the host credentials and Podman options out of the agent's
// argument list. ForkImage opts in to recovery support in a locally built image.
type Launcher struct {
	ConfigDir, Profile, ForkImage, Volume string
	ServiceTier                           *responses.ServiceTier
	LocalTerminalPort                     int
	Profiles                              profileStore
	Provider                              modelAPI
	Stdout, Stderr                        io.Writer
}

type config struct {
	tier     responses.ServiceTier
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

func parseConfig(data []byte, fork bool, mode launchMode) (config, error) {
	var c config
	c.Limits.Timeout = 60
	c.Limits.Requests = 64
	if err := toml.Unmarshal(data, &c); err != nil {
		// TOML decoder diagnostics can contain credentials.
		return c, errors.New("invalid chatgpt.toml")
	}
	if err := c.validateModel(mode); err != nil {
		return c, err
	}
	if !(c.Limits.Timeout > 0 && c.Limits.Timeout <= 86400) {
		return c, errors.New("set a positive timeout of up to 86400 seconds")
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

// Resolve the operator's request cap once for both the relay and the agent.
// Podman does not inherit NOCA settings from the host automatically.
func (l *Launcher) effectiveConfig(data []byte, mode launchMode) (config, error) {
	c, err := parseConfig(data, l.ForkImage != "", mode)
	if err != nil {
		return c, err
	}
	if l.ServiceTier != nil {
		c.tier = *l.ServiceTier
	}
	if raw, set := os.LookupEnv(requestLimitEnv); set {
		limit, err := strconv.Atoi(raw)
		if err != nil || limit < 1 {
			return c, fmt.Errorf("%s must be a positive integer", requestLimitEnv)
		}
		c.Limits.Requests = limit
	} else if c.Limits.Requests < 1 {
		return c, errors.New("set a positive request budget")
	}
	return c, nil
}

func (c *config) validateModel(mode launchMode) error {
	if len(c.Models) == 0 && (mode == launchController || mode == launchConfig) {
		return nil
	}
	model := c.Models["default"]
	slug, _ := model["model"].(string)
	if len(c.Models) != 1 || strings.TrimSpace(slug) == "" || model["api"] != "responses" {
		return errors.New("set a model and api = \"responses\" in [models.default] only")
	}
	for field := range model {
		switch field {
		case "model", "api", "reasoning_effort", "schema_compatibility", "context_window":
		case "service_tier":
			raw, _ := model[field].(string)
			tier, err := responses.ParseServiceTier(raw)
			if err != nil {
				return err
			}
			c.tier = tier
		default:
			return errors.New("unsupported model setting in chatgpt.toml (the launcher supplies the URL and credentials)")
		}
	}
	return nil
}

// Both agent images reject host-only options. Preserve the original snapshot
// byte-for-byte unless a tier was supplied, and retain all other TOML fields
// (including those validated only by the agent).
func (c config) agentConfig(data []byte) ([]byte, error) {
	if _, set := c.Models["default"]["service_tier"]; !set {
		return data, nil
	}
	var doc map[string]any
	if err := toml.Unmarshal(data, &doc); err != nil {
		return nil, errors.New("invalid chatgpt.toml")
	}
	models, _ := doc["models"].(map[string]any)
	model, _ := models["default"].(map[string]any)
	if model == nil {
		return nil, errors.New("expected [models.default] in chatgpt.toml")
	}
	delete(model, "service_tier")
	snapshot, err := toml.Marshal(doc)
	if err != nil {
		return nil, errors.New("cannot prepare agent configuration from chatgpt.toml")
	}
	return snapshot, nil
}

// Bind the model and the verified registration once. Refreshes can rotate the
// session during a long task without switching which account pays for it.
func (l *Launcher) authorize(ctx context.Context, model string, tier responses.ServiceTier) (string, func(context.Context) (string, error), error) {
	state, err := l.Profiles.Status(ctx, l.Profile)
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
	index := slices.IndexFunc(models, func(m responses.Model) bool { return m.Slug == model })
	if index < 0 {
		return "", nil, errors.New("model unavailable on the selected ChatGPT profile. Run noca-chatgpt models for this profile")
	}
	if !models[index].Supports(tier) {
		return "", nil, errors.New("speed unavailable for this model on the selected ChatGPT profile. Run noca-chatgpt models for this profile")
	}
	notice := ""
	if tier != responses.Standard {
		notice = " Requesting " + tier.Name() + " speed, which can use more of your plan."
	}
	if _, err := fmt.Fprintf(l.Stderr, "Using ChatGPT plan for profile %s.%s Manage usage at %s\n", l.Profile, notice, UsageURL); err != nil {
		return "", nil, err
	}
	return state.ID, access, nil
}

func (l *Launcher) bind(ctx context.Context, model string, tier responses.ServiceTier) (string, completeFunc, error) {
	route, access, err := l.authorize(ctx, model, tier)
	if err != nil {
		return "", nil, err
	}
	// The agent fingerprints the relay URL on resume. Preserve existing paths
	// for Standard and never change the registration used for token rotation.
	if tier != responses.Standard {
		route += "_" + tier.Name()
	}
	return route, func(ctx context.Context, body []byte) ([]byte, error) {
		current, err := access(ctx)
		if err != nil {
			return nil, err
		}
		return l.Provider.Complete(ctx, current, model, tier, body)
	}, nil
}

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

func (l *Launcher) run(ctx context.Context, command podmanCommand) error {
	cmd := exec.CommandContext(ctx, "podman", command.run...)
	cmd.Env = slices.DeleteFunc(cmd.Environ(), func(v string) bool {
		return strings.HasPrefix(v, "NOCA_AGENT_SERVICES__AUTH_TOKEN=")
	})
	cmd.Stdout, cmd.Stderr = l.Stdout, l.Stderr
	configureInterrupt(cmd)
	cmd.WaitDelay = 10 * time.Second
	err := cmd.Run()
	if command.cidFile == "" || (err == nil && ctx.Err() == nil) {
		return err
	}
	// The client can die before its container, even without cancellation.
	// Only target the ID recorded in this invocation's private directory.
	if _, statErr := os.Stat(command.cidFile); errors.Is(statErr, os.ErrNotExist) {
		return err
	}
	cleanup, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	stop := exec.CommandContext(cleanup, "podman", command.stop...)
	stop.Env = cmd.Env
	if stop.Run() != nil {
		_, _ = fmt.Fprintln(l.Stderr, "Could not confirm that Podman stopped the interrupted container.")
	}
	return err
}

type launchMode uint8

const (
	launchUnsupported launchMode = iota
	launchOffline
	launchConfig
	launchConfigCheck
	launchController
	launchModel
)

// Classify once so configuration, controller networking and the model relay
// all follow the same command policy. Help always runs offline.
func classifyCommand(args []string) launchMode {
	if slices.Contains(args, "--help") || slices.Contains(args, "-h") {
		return launchOffline
	}
	switch args[0] {
	case "list", "status", "result", "events", "respond", "replan", "lite-start", "lite-tools", "lite-status", "lite-terminate":
		return launchOffline
	case "config":
		if slices.Contains(args, "--check") {
			return launchConfigCheck
		}
		return launchConfig
	case "pause", "stop", "lite-request", "lite-view":
		return launchController
	case "run", "resume":
		return launchModel
	default:
		return launchUnsupported
	}
}

func (l *Launcher) Agent(ctx context.Context, args []string) error {
	if len(args) == 0 {
		return errors.New("specify an agent subcommand after --")
	}
	image, err := l.image()
	if err != nil {
		return err
	}
	if err := l.validatePodman(); err != nil {
		return err
	}
	mode := classifyCommand(args)
	switch mode {
	case launchUnsupported:
		return errors.New("unsupported agent subcommand. Run noca-chatgpt agent --help")
	case launchOffline:
		return l.run(ctx, l.podmanCommand(image, args, nil))
	}
	return l.configured(ctx, args, image, mode)
}

// A private snapshot binds what was validated to what Podman actually
// mounts, even when a config file is replaced concurrently.
func (l *Launcher) configured(ctx context.Context, args []string, image string, mode launchMode) (result error) {
	dir, err := os.MkdirTemp("/dev/shm", "noca-chatgpt-")
	if err != nil {
		return err
	}
	defer func() { result = errors.Join(result, os.RemoveAll(dir)) }()
	cfg, err := l.snapshotConfig(dir, mode)
	if err != nil {
		return err
	}
	snapshot := podmanSnapshot{mode: mode, dir: dir, serviceCA: cfg.Services.CA, maxRequests: cfg.Limits.Requests}
	if err := l.snapshotServices(&snapshot); err != nil {
		return err
	}
	return l.withModel(ctx, args, image, cfg, snapshot)
}

func (l *Launcher) snapshotConfig(dir string, mode launchMode) (config, error) {
	data, err := os.ReadFile(filepath.Join(l.ConfigDir, "chatgpt.toml"))
	if err != nil {
		return config{}, err
	}
	cfg, err := l.effectiveConfig(data, mode)
	if err != nil {
		return config{}, err
	}
	data, err = cfg.agentConfig(data)
	if err != nil {
		return config{}, err
	}
	if (mode == launchConfig || mode == launchConfigCheck) && len(cfg.Models) != 0 {
		if _, err := fmt.Fprintf(l.Stderr, "ChatGPT speed %s (offline configuration)\n", cfg.tier.Name()); err != nil {
			return config{}, err
		}
	}
	return cfg, os.WriteFile(filepath.Join(dir, agentConfigName), data, 0600)
}

func (l *Launcher) snapshotServices(snapshot *podmanSnapshot) error {
	if token := os.Getenv("NOCA_AGENT_SERVICES__AUTH_TOKEN"); token != "" {
		file := filepath.Join(snapshot.dir, serviceKeyName)
		if err := os.WriteFile(file, []byte(token), 0600); err != nil {
			return err
		}
		snapshot.hasServiceKey = true
	}
	if snapshot.serviceCA != "" {
		ca := filepath.Join(l.ConfigDir, serviceCAName)
		if info, err := os.Lstat(ca); err != nil || !info.Mode().IsRegular() {
			return errors.New("expected service-ca.pem beside chatgpt.toml")
		}
		pem, err := os.ReadFile(ca)
		if err != nil {
			return err
		}
		file := filepath.Join(snapshot.dir, serviceCAName)
		if err := os.WriteFile(file, pem, 0600); err != nil {
			return err
		}
	}
	return nil
}

func (l *Launcher) withModel(ctx context.Context, args []string, image string, cfg config, snapshot podmanSnapshot) error {
	if len(cfg.Models) == 0 {
		return l.run(ctx, l.podmanCommand(image, args, &snapshot))
	}
	snapshot.profileID = "offline"
	key := "offline"
	if snapshot.mode == launchModel {
		model := strings.TrimSpace(cfg.Models["default"]["model"].(string))
		profile, complete, err := l.bind(ctx, model, cfg.tier)
		if err != nil {
			return err
		}
		r := &relay{path: "/p/" + profile + "/v1/responses", complete: complete, remaining: cfg.Limits.Requests,
			timeout: time.Duration(cfg.Limits.Timeout * 0.95 * float64(time.Second)), diagnostics: l.Stderr}
		port, closeRelay, err := r.listen(ctx)
		if err != nil {
			return err
		}
		defer closeRelay()
		key = r.key
		snapshot.profileID = profile
		snapshot.relayHostPort = port
	}
	file := filepath.Join(snapshot.dir, modelKeyName)
	if err := os.WriteFile(file, []byte(key), 0600); err != nil {
		return err
	}
	return l.run(ctx, l.podmanCommand(image, args, &snapshot))
}

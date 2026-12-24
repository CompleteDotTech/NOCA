// SPDX-License-Identifier: Apache-2.0

package chatgpt

import (
	"errors"
	"fmt"
	"path/filepath"
	"regexp"
	"strings"
)

const (
	relayPort       = 18427
	modelEnv        = "NOCA_AGENT_MODELS__DEFAULT__"
	requestLimitEnv = "NOCA_AGENT_LIMITS__MAX_MODEL_REQUESTS"

	// Snapshot filenames shared by the host writer and the bind mounts.
	agentConfigName = "agent.toml"
	serviceKeyName  = "service-key"
	serviceCAName   = "service-ca.pem"
	modelKeyName    = "model-key"
)

var volumeName = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9_.-]*$`)

// podmanSnapshot describes the private files and relay without their credentials.
type podmanSnapshot struct {
	mode          launchMode
	dir           string
	hasServiceKey bool
	serviceCA     string
	profileID     string
	relayHostPort int
	maxRequests   int
}

type podmanCommand struct {
	run, stop []string
	cidFile   string
}

func (l *Launcher) validatePodman() error {
	if l.LocalTerminalPort < 0 || l.LocalTerminalPort > 65535 || l.LocalTerminalPort == relayPort {
		return errors.New("choose a local terminal port from 1 through 65535 other than the model relay port 18427")
	}
	if !volumeName.MatchString(l.Volume) {
		return errors.New("invalid Podman volume name")
	}
	return nil
}

// A nil snapshot runs an offline command without bind mounts or a stop target.
func (l *Launcher) podmanCommand(image string, args []string, snapshot *podmanSnapshot) podmanCommand {
	options := []string{
		"run", "--rm", "--pull=never", "--init", "--read-only", "--http-proxy=false",
		"--userns=keep-id:uid=10001,gid=10001", "--user", "10001:10001",
		"--tmpfs", "/tmp:rw,nosuid,nodev,mode=1777", "--cap-drop=all", "--security-opt=no-new-privileges",
		"--mount", "type=volume,src=" + l.Volume + ",dst=/var/lib/noca",
	}
	var command podmanCommand
	if snapshot == nil {
		options = append(options, "--network=none")
	} else {
		options = l.configuredOptions(options, snapshot)
		command.cidFile = filepath.Join(snapshot.dir, "container.id")
		cid := "--cidfile=" + command.cidFile
		options = append(options, cid)
		command.stop = []string{"stop", "--ignore", "--time=2", cid}
	}
	options = append(options, image)
	command.run = append(options, args...)
	return command
}

func (s *podmanSnapshot) mount(name, dest string) string {
	// Only relabel per-invocation snapshots, never the operator's originals.
	return "--mount=type=bind,src=" + filepath.Join(s.dir, name) + ",dst=" + dest + ",readonly,relabel=private"
}

func (l *Launcher) configuredOptions(options []string, s *podmanSnapshot) []string {
	options = append(options, s.mount(agentConfigName, "/config/agent.toml"),
		"--env", "NOCA_AGENT_CONFIG=/config/agent.toml")
	if s.hasServiceKey {
		options = append(options, s.mount(serviceKeyName, "/run/noca-service-key"),
			"--env", "NOCA_AGENT_SERVICES__AUTH_TOKEN_FILE=/run/noca-service-key")
	}
	if s.serviceCA != "" {
		options = append(options, s.mount(serviceCAName, s.serviceCA))
	}
	options = l.network(options, s.mode, s.relayHostPort)
	options = append(options, "--env", fmt.Sprintf("%s=%d", requestLimitEnv, s.maxRequests))
	// Model overrides would create an incomplete default model in a
	// services-only configuration.
	if s.profileID == "" {
		return options
	}
	options = append(options, s.mount(modelKeyName, "/run/noca-model-key"),
		"--env", fmt.Sprintf("%sBASE_URL=http://127.0.0.1:%d/p/%s/v1", modelEnv, relayPort, s.profileID),
		"--env", modelEnv+"API_KEY_FILE=/run/noca-model-key")
	if l.ForkImage != "" {
		options = append(options, "--env", modelEnv+"CHATGPT_PLAN=true")
	} else {
		options = append(options, "--env", "NOCA_AGENT_LIMITS__MODEL_RETRIES=0")
	}
	return options
}

// A loopback-only controller needs its own pasta TCP mapping. Keep this
// explicit so a TOML file alone cannot expose host services to a container.
func (l *Launcher) network(options []string, mode launchMode, port int) []string {
	var mappings []string
	if mode == launchModel && port != 0 {
		mappings = append(mappings, fmt.Sprintf("-T,%d:%d", relayPort, port))
	}
	if p := l.LocalTerminalPort; p != 0 {
		options = append(options, "--env", fmt.Sprintf("NOCA_AGENT_SERVICES__TERMINAL_USE_URL=https://127.0.0.1:%d", p))
		mappings = append(mappings, fmt.Sprintf("-T,%d:%d", p, p))
	}
	if mode != launchController && mode != launchModel {
		return append(options, "--network=none")
	}
	if len(mappings) > 0 {
		return append(options, "--network=pasta:"+strings.Join(mappings, ","))
	}
	return options
}

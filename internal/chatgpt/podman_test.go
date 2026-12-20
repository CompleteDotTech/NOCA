// SPDX-License-Identifier: Apache-2.0

package chatgpt

import (
	"slices"
	"testing"
)

func TestPodmanCommand(t *testing.T) {
	l := Launcher{Volume: "state", LocalTerminalPort: 18543}
	snapshot := podmanSnapshot{
		mode: launchModel, dir: "/private", hasServiceKey: true, serviceCA: "/config/service-ca.pem",
		profileID: "registration", relayHostPort: 35211, maxRequests: 12,
	}
	const query = "a single argument with 'quotes' and $HOME"
	args := []string{"run", "--query", query, "--cidfile=agent-value"}
	got := l.podmanCommand("image", args, &snapshot)
	want := []string{
		"run", "--rm", "--pull=never", "--init", "--read-only", "--http-proxy=false",
		"--userns=keep-id:uid=10001,gid=10001", "--user", "10001:10001",
		"--tmpfs", "/tmp:rw,nosuid,nodev,mode=1777", "--cap-drop=all", "--security-opt=no-new-privileges",
		"--mount", "type=volume,src=state,dst=/var/lib/noca",
		"--mount=type=bind,src=/private/agent.toml,dst=/config/agent.toml,readonly,relabel=private",
		"--env", "NOCA_AGENT_CONFIG=/config/agent.toml",
		"--mount=type=bind,src=/private/service-key,dst=/run/noca-service-key,readonly,relabel=private",
		"--env", "NOCA_AGENT_SERVICES__AUTH_TOKEN_FILE=/run/noca-service-key",
		"--mount=type=bind,src=/private/service-ca.pem,dst=/config/service-ca.pem,readonly,relabel=private",
		"--env", "NOCA_AGENT_SERVICES__TERMINAL_USE_URL=https://127.0.0.1:18543",
		"--network=pasta:-T,18427:35211,-T,18543:18543",
		"--env", "NOCA_AGENT_LIMITS__MAX_MODEL_REQUESTS=12",
		"--mount=type=bind,src=/private/model-key,dst=/run/noca-model-key,readonly,relabel=private",
		"--env", "NOCA_AGENT_MODELS__DEFAULT__BASE_URL=http://127.0.0.1:18427/p/registration/v1",
		"--env", "NOCA_AGENT_MODELS__DEFAULT__API_KEY_FILE=/run/noca-model-key",
		"--env", "NOCA_AGENT_LIMITS__MODEL_RETRIES=0",
		"--cidfile=/private/container.id",
		"image", "run", "--query", query, "--cidfile=agent-value",
	}
	if !slices.Equal(got.run, want) {
		t.Errorf("run arguments = %q, want %q", got.run, want)
	}
	if !slices.Equal(got.stop, []string{"stop", "--ignore", "--time=2", "--cidfile=/private/container.id"}) {
		t.Errorf("stop arguments = %q", got.stop)
	}
}

func TestOfflinePodmanCommand(t *testing.T) {
	l := Launcher{Volume: "state", LocalTerminalPort: 18543}
	got := l.podmanCommand("image", []string{"lite-status", "--cidfile=agent-value"}, nil)
	want := []string{"--network=none", "image", "lite-status", "--cidfile=agent-value"}
	if len(got.run) < len(want) || !slices.Equal(got.run[len(got.run)-len(want):], want) || len(got.stop) != 0 {
		t.Fatalf("offline command = %+v", got)
	}
}

func TestLocalTerminalRequiresExplicitPort(t *testing.T) {
	for _, bad := range []int{-1, 65536, relayPort} {
		l := Launcher{Volume: "state", LocalTerminalPort: bad}
		if err := l.validatePodman(); err == nil {
			t.Errorf("accepted port %d", bad)
		}
	}
	l := Launcher{Volume: "state"}
	if got := l.network(nil, launchModel, 35211); !slices.Equal(got, []string{"--network=pasta:-T,18427:35211"}) {
		t.Fatal("unexpected forwarding by default")
	}
	l.LocalTerminalPort = 18543
	for _, tc := range []struct {
		mode  launchMode
		relay int
		want  string
	}{
		{launchConfig, 0, "--network=none"},
		{launchConfigCheck, 0, "--network=none"},
		{launchModel, 35211, "--network=pasta:-T,18427:35211,-T,18543:18543"},
		{launchController, 0, "--network=pasta:-T,18543:18543"},
		{launchController, 35211, "--network=pasta:-T,18543:18543"},
	} {
		got := l.network(nil, tc.mode, tc.relay)
		if !slices.Equal(got, []string{"--env", "NOCA_AGENT_SERVICES__TERMINAL_USE_URL=https://127.0.0.1:18543", tc.want}) {
			t.Errorf("mode %d: %v", tc.mode, got)
		}
	}
}

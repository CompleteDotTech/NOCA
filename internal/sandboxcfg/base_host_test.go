// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package sandboxcfg

import (
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/pelletier/go-toml/v2"
)

func TestBuildServicesRewriteScriptAddsAuthFields(t *testing.T) {
	script := BuildNativeServicesRewriteScript("10.0.0.10", "Authorization", "token-123", ServiceTLSCAPath)

	for _, want := range []string{"[services]", "auth_header", "auth_token", "token-123"} {
		if !strings.Contains(script, want) {
			t.Fatalf("script missing %q:\n%s", want, script)
		}
	}
}

func TestServicesRewriteConfiguresCA(t *testing.T) {
	input := "[services]\nbase_host = \"services-vm\"\nbrowser_port = 8001\nterminal_use_port = 8002\n"
	script := BuildNativeServicesRewriteScript("10.0.0.20", "Authorization", "token", ServiceTLSCAPath)
	stdout, output := runRewriteScript(t, input, script)
	if strings.TrimSpace(stdout) != `base_host = "10.0.0.20"` {
		t.Fatalf("stdout = %q", stdout)
	}
	for _, want := range []string{
		`ca_file = "/app/config/noca-service-ca.pem"`,
	} {
		if !strings.Contains(output, want) {
			t.Fatalf("rewritten config missing %q:\n%s", want, output)
		}
	}
}

func TestServicesRewriteRemovesStaleURLAndCredentialOverrides(t *testing.T) {
	input := "[services]\n  computer_use_url = \"http://127.0.0.1:9\"\nbrowser_url = \"http://old:8001\"\nterminal_use_url = \"http://old:8002\"\n auth_token_file = \"/old-token\"\nauth_token_ref = \"old-ref\"\nbrowser_port = 8001\n[parser]\nbase_url = \"http://parser\"\n"
	_, output := runRewriteScript(t, input, BuildNativeServicesRewriteScript("10.0.0.20", "Authorization", "new-token", ServiceTLSCAPath))
	services := section(t, output, "[services]")
	for _, stale := range []string{"_url", "auth_token_file", "auth_token_ref", "old", "127.0.0.1"} {
		if strings.Contains(services, stale) {
			t.Fatalf("stale service override %q remains: %s", stale, services)
		}
	}
	for _, want := range []string{`base_host = "10.0.0.20"`, `auth_token = "new-token"`, "browser_port = 8001", "[parser]\nbase_url = \"http://parser\""} {
		if !strings.Contains(output, want) {
			t.Fatalf("missing %q: %s", want, output)
		}
	}
}

func TestServicesRewriteRemovesCompleteFilteredValues(t *testing.T) {
	for _, key := range []string{
		"base_host", "auth_header", "auth_token", "auth_token_ref", "auth_token_file",
		"ca_file", "computer_use_url", "browser_url", "terminal_use_url",
	} {
		for _, tc := range []struct{ name, value string }{
			{"single-line", `"stale"`},
			{"multiline-basic", "\"\"\"stale\n[not_a_section]\nsecret\n\"\"\" # removed"},
			{"multiline-literal", "'''stale\n[not_a_section]\nsecret\n''' # removed"},
			{"inline-basic", `"""stale"""`},
			{"inline-literal", "'''stale'''"},
			{"escaped-basic", "\"\"\"stale\\\"\"\"\nstill secret\n\"\"\""},
		} {
			t.Run(key+"/"+tc.name, func(t *testing.T) {
				input := "[services]\n  " + key + " = " + tc.value + "\nbrowser_port = 8001\n[parser]\n" + key + " = 'untouched'\n"
				_, output := runRewriteScript(t, input, BuildNativeServicesRewriteScript("new-host", "Authorization", "new-token", ServiceTLSCAPath))
				want := "[services]\nbase_host = \"new-host\"\nauth_header = \"Authorization\"\nauth_token = \"new-token\"\nca_file = \"" + ServiceTLSCAPath + "\"\nbrowser_port = 8001\n[parser]\n" + key + " = 'untouched'\n"
				if output != want {
					t.Fatalf("rewritten config = %q; want %q", output, want)
				}
			})
		}
	}
}

func TestToolServersRewriteKeepsAuthFieldsInSection(t *testing.T) {
	input := strings.Join([]string{
		"[services]",
		"base_host = \"services-vm\"",
		"computer_use_port = 8000",
		"browser_port = 8001",
		"terminal_use_port = 8002",
		"",
		"[vnc]",
		"enabled = false",
		"",
	}, "\n")

	stdout, output := runToolServersRewriteScript(t, input, "10.0.0.10", "Authorization", "token-123")

	if strings.TrimSpace(stdout) != `base_host = "10.0.0.10"` {
		t.Fatalf("stdout = %q", stdout)
	}
	toolServersSection := section(t, output, "[services]")
	for _, want := range []string{
		`base_host = "10.0.0.10"`,
		"computer_use_port = 8000",
		"browser_port = 8001",
		"terminal_use_port = 8002",
		`auth_header = "Authorization"`,
		`auth_token = "token-123"`,
	} {
		if !strings.Contains(toolServersSection, want) {
			t.Fatalf("services section missing %q:\n%s", want, toolServersSection)
		}
	}
	if strings.Contains(section(t, output, "[vnc]"), "auth_token") {
		t.Fatalf("auth fields escaped the services section:\n%s", output)
	}
}

func TestBaseHostRewriteRemovesAuthFields(t *testing.T) {
	input := strings.Join([]string{
		"[services]",
		"base_host = \"10.0.0.10\"",
		"computer_use_port = 8000",
		"auth_header = \"Authorization\"",
		"auth_token = \"token-123\"",
		"",
		"[vnc]",
		"enabled = false",
		"",
	}, "\n")

	_, output := runToolServersRewriteScript(t, input, DefaultToolServerBaseHost, "", "")

	toolServersSection := section(t, output, "[services]")
	if !strings.Contains(toolServersSection, `base_host = "services-vm"`) {
		t.Fatalf("services section missing restored base_host:\n%s", toolServersSection)
	}
	if strings.Contains(toolServersSection, "auth_header") || strings.Contains(toolServersSection, "auth_token") || strings.Contains(output, "token-123") {
		t.Fatalf("auth fields were not removed:\n%s", output)
	}
}

func TestBuildParserEnabledRewriteScriptTargetsParserSection(t *testing.T) {
	script := BuildParserEnabledRewriteScript(true)
	if !strings.Contains(script, "[parser]") {
		t.Fatalf("script = %q", script)
	}
	if !strings.Contains(script, `/app/config/config.toml`) {
		t.Fatalf("script = %q", script)
	}
	if !strings.Contains(script, "enabled = ") {
		t.Fatalf("script = %q", script)
	}
	if strings.Contains(script, "model =") || strings.Contains(script, "base_url =") || strings.Contains(script, "api_key =") || strings.Contains(script, "timeout =") {
		t.Fatalf("script should only manage parser enabled, got %q", script)
	}
}

func TestBuildParserEnabledRewriteScriptCanDisableParser(t *testing.T) {
	script := BuildParserEnabledRewriteScript(false)
	if !strings.Contains(script, "enabled = ") {
		t.Fatalf("script = %q", script)
	}
	if !strings.Contains(script, "false") {
		t.Fatalf("script = %q", script)
	}
}

func TestParserEnabledRewriteUpdatesExistingEnabledAndPreservesFields(t *testing.T) {
	input := strings.Join([]string{
		"[parser]",
		"enabled = false",
		"model = \"noca/parser\"",
		"base_url = \"https://api.nvcf.nvidia.com/v2/nvcf/pexec/functions/abc\"",
		"api_key = \"not-needed\"",
		"timeout = 30",
		"",
		"[services]",
		"base_host = \"services-vm\"",
		"",
	}, "\n")

	stdout, output := runParserRewriteScript(t, input, true)

	if strings.TrimSpace(stdout) != "enabled = true" {
		t.Fatalf("stdout = %q", stdout)
	}
	for _, want := range []string{
		"enabled = true",
		"model = \"noca/parser\"",
		"base_url = \"https://api.nvcf.nvidia.com/v2/nvcf/pexec/functions/abc\"",
		"api_key = \"not-needed\"",
		"timeout = 30",
		"[services]",
	} {
		if !strings.Contains(output, want) {
			t.Fatalf("rewritten config missing %q:\n%s", want, output)
		}
	}
	if strings.Contains(output, "enabled = false") {
		t.Fatalf("old enabled value still present:\n%s", output)
	}
}

func TestParserEnabledRewriteInsertsEnabledIntoExistingParserSection(t *testing.T) {
	input := strings.Join([]string{
		"[models]",
		"default = \"noca/general\"",
		"",
		"[parser]",
		"model = \"omni-parser\"",
		"base_url = \"https://parser.example/v1\"",
		"",
		"[services]",
		"base_host = \"services-vm\"",
		"",
	}, "\n")

	stdout, output := runParserRewriteScript(t, input, true)

	if strings.TrimSpace(stdout) != "enabled = true" {
		t.Fatalf("stdout = %q", stdout)
	}
	parserSection := section(t, output, "[parser]")
	if !strings.Contains(parserSection, "enabled = true") {
		t.Fatalf("parser section missing enabled:\n%s", parserSection)
	}
	if !strings.Contains(parserSection, "model = \"omni-parser\"") || !strings.Contains(parserSection, "base_url = \"https://parser.example/v1\"") {
		t.Fatalf("parser fields were not preserved:\n%s", parserSection)
	}
}

func TestParserEnabledRewriteAppendsMinimalParserSectionWhenMissing(t *testing.T) {
	input := strings.Join([]string{
		"[services]",
		"base_host = \"services-vm\"",
		"",
	}, "\n")

	stdout, output := runParserRewriteScript(t, input, false)

	if strings.TrimSpace(stdout) != "enabled = false" {
		t.Fatalf("stdout = %q", stdout)
	}
	parserSection := section(t, output, "[parser]")
	if strings.TrimSpace(parserSection) != strings.Join([]string{"[parser]", "enabled = false"}, "\n") {
		t.Fatalf("parser section = %q", parserSection)
	}
	if strings.Contains(parserSection, "model =") || strings.Contains(parserSection, "base_url =") || strings.Contains(parserSection, "api_key =") || strings.Contains(parserSection, "timeout =") {
		t.Fatalf("missing parser section should be minimal, got:\n%s", parserSection)
	}
}

func TestParserEnabledRewriteDisablesWithoutRemovingParserSection(t *testing.T) {
	input := strings.Join([]string{
		"[parser]",
		"model = \"noca/parser\"",
		"enabled = true",
		"",
	}, "\n")

	stdout, output := runParserRewriteScript(t, input, false)

	if strings.TrimSpace(stdout) != "enabled = false" {
		t.Fatalf("stdout = %q", stdout)
	}
	parserSection := section(t, output, "[parser]")
	if !strings.Contains(parserSection, "enabled = false") || !strings.Contains(parserSection, "model = \"noca/parser\"") {
		t.Fatalf("parser section not preserved while disabling:\n%s", parserSection)
	}
}

func runParserRewriteScript(t *testing.T, input string, enabled bool) (string, string) {
	t.Helper()

	tmp := t.TempDir()
	configPath := filepath.Join(tmp, "config.toml")
	if err := os.WriteFile(configPath, []byte(input), 0o600); err != nil {
		t.Fatalf("write config: %v", err)
	}

	script := strings.ReplaceAll(BuildParserEnabledRewriteScript(enabled), ConfigPath, configPath)
	cmd := exec.Command("sh", "-lc", script)
	stdout, err := cmd.Output()
	if err != nil {
		t.Fatalf("rewrite script failed: %v", err)
	}

	output, err := os.ReadFile(configPath)
	if err != nil {
		t.Fatalf("read rewritten config: %v", err)
	}
	return string(stdout), string(output)
}

func runToolServersRewriteScript(t *testing.T, input, host, authHeader, authToken string) (string, string) {
	t.Helper()
	return runRewriteScript(t, input, BuildNativeServicesRewriteScript(host, authHeader, authToken, ""))
}

func runRewriteScript(t *testing.T, input, script string) (string, string) {
	t.Helper()

	tmp := t.TempDir()
	configPath := filepath.Join(tmp, "config.toml")
	if err := os.WriteFile(configPath, []byte(input), 0o600); err != nil {
		t.Fatalf("write config: %v", err)
	}

	script = strings.ReplaceAll(script, ConfigPath, configPath)
	cmd := exec.Command("sh", "-lc", script)
	stdout, err := cmd.Output()
	if err != nil {
		t.Fatalf("rewrite script failed: %v", err)
	}

	output, err := os.ReadFile(configPath)
	if err != nil {
		t.Fatalf("read rewritten config: %v", err)
	}
	return string(stdout), string(output)
}

func section(t *testing.T, input, header string) string {
	t.Helper()

	lines := strings.Split(input, "\n")
	start := -1
	end := len(lines)
	for idx, line := range lines {
		if strings.TrimSpace(line) == header {
			start = idx
			continue
		}
		if start >= 0 && idx > start && strings.HasPrefix(strings.TrimSpace(line), "[") {
			end = idx
			break
		}
	}
	if start < 0 {
		t.Fatalf("section %s not found in:\n%s", header, input)
	}
	return strings.TrimSpace(strings.Join(lines[start:end], "\n"))
}

func TestNativeLinkAndUnlinkRewriteOnlyServices(t *testing.T) {
	input := "[services]\nbase_host = \"services-vm\"\ncomputer_use_port = 8000\n\n[parser]\nenabled = false\n"
	_, linked := runRewriteScript(t, input, BuildNativeServicesRewriteScript("10.0.0.20", "Authorization", `a"b\c`, ServiceTLSCAPath))
	for _, want := range []string{`base_host = "10.0.0.20"`, `auth_token = "a\"b\\c"`, `ca_file = "` + ServiceTLSCAPath + `"`, "[parser]\nenabled = false"} {
		if !strings.Contains(linked, want) {
			t.Fatalf("missing %s: %s", want, linked)
		}
	}
	_, unlinked := runRewriteScript(t, linked, BuildNativeServicesRewriteScript(DefaultToolServerBaseHost, "", "", ""))
	if strings.Contains(unlinked, "auth_token") || strings.Contains(unlinked, "ca_file") || !strings.Contains(unlinked, `base_host = "services-vm"`) {
		t.Fatal(unlinked)
	}
}

func TestNativeServicesRewriteEscapesCredentials(t *testing.T) {
	for _, value := range []string{`\`, `\\`, `ends\`, `"quoted"`, `mixed\\"'\tail\`} {
		t.Run(value, func(t *testing.T) {
			_, output := runRewriteScript(t, "[services]\n[parser]\nenabled = false\n", BuildNativeServicesRewriteScript("host", value, value, value))
			var config struct {
				Services struct {
					AuthHeader string `toml:"auth_header"`
					AuthToken  string `toml:"auth_token"`
					CAFile     string `toml:"ca_file"`
				} `toml:"services"`
			}
			if err := toml.Unmarshal([]byte(output), &config); err != nil {
				t.Fatalf("parse rewritten config: %v\n%s", err, output)
			}
			if config.Services.AuthHeader != value || config.Services.AuthToken != value || config.Services.CAFile != value {
				t.Fatalf("rewritten fields = %+v, want %q", config.Services, value)
			}
		})
	}
}

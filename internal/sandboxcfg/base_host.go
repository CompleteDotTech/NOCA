// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package sandboxcfg

import (
	"context"
	"fmt"
	"strings"

	"github.com/NVIDIA/NOCA/internal/openshell"
)

const (
	DefaultToolServerBaseHost = "services-vm"
	ConfigPath                = "/app/config/config.toml"
	ServiceTLSCAPath          = "/app/config/noca-service-ca.pem"
)

type CommandRunner interface {
	Run(context.Context, ...string) (openshell.Result, error)
}

func SetSandboxServices(ctx context.Context, runtime CommandRunner, sandboxID, host, authHeader, authToken, caFile string) error {
	if runtime == nil {
		return fmt.Errorf("sandbox runtime is required")
	}
	script := BuildNativeServicesRewriteScript(host, authHeader, authToken, caFile)
	result, err := runtime.Run(ctx, "sandbox", "exec", "-n", sandboxID, "--no-tty", "--timeout", "10", "--", "sh", "-lc", script)
	if err != nil {
		return fmt.Errorf("rewrite sandbox config for %s: %w", sandboxID, err)
	}
	if !strings.Contains(result.Stdout, fmt.Sprintf(`base_host = "%s"`, host)) {
		return fmt.Errorf("sandbox %s config rewrite did not confirm base_host %q", sandboxID, host)
	}
	return nil
}

func SetSandboxParserEnabled(ctx context.Context, runtime CommandRunner, sandboxID string, enabled bool) error {
	if runtime == nil {
		return fmt.Errorf("sandbox runtime is required")
	}
	script := BuildParserEnabledRewriteScript(enabled)
	result, err := runtime.Run(
		ctx,
		"sandbox", "exec",
		"-n", sandboxID,
		"--no-tty",
		"--timeout", "10",
		"--",
		"sh", "-lc", script,
	)
	if err != nil {
		return fmt.Errorf("rewrite sandbox parser config for %s: %w", sandboxID, err)
	}
	want := fmt.Sprintf("enabled = %t", enabled)
	if !strings.Contains(result.Stdout, want) {
		return fmt.Errorf("sandbox %s parser config rewrite did not confirm %q", sandboxID, want)
	}
	return nil
}

func BuildParserEnabledRewriteScript(enabled bool) string {
	return lockedConfigRewrite(fmt.Sprintf(`awk -v enabled=%t 'BEGIN { in_parser=0; section_found=0; updated=0 } /^\[/ { if (in_parser && !updated) { print "enabled = " enabled; updated=1 } in_parser = ($0 == "[parser]"); if (in_parser) section_found=1 } { if (in_parser && $0 ~ /^enabled[[:space:]]*=/) { print "enabled = " enabled; updated=1; next } print } END { if (!section_found) { print ""; print "[parser]"; print "enabled = " enabled } else if (in_parser && !updated) { print "enabled = " enabled } }' "$NOCA_CONFIG"`, enabled), fmt.Sprintf("enabled = %t", enabled))
}

func BuildNativeServicesRewriteScript(host, authHeader, authToken, caFile string) string {
	const program = `function esc(s, result, i, c) {
    result = ""
    for (i = 1; i <= length(s); i++) {
        c = substr(s, i, 1)
        if (c == "\\" || c == "\"") result = result "\\"
        result = result c
    }
    return result
}
function closed(s, delimiter, i) {
    for (i = 1; i <= length(s); i++) {
        if (delimiter == "\"\"\"" && substr(s, i, 1) == "\\") { i++; continue }
        if (substr(s, i, 3) == delimiter) return 1
    }
    return 0
}
skipping != "" { if (closed($0, skipping)) skipping = ""; next }
/^\[/ { in_services = ($0 == "[services]"); if (in_services) { found = 1; print; print "base_host = \"" esc(ENVIRON["NC_HOST"]) "\""; if (ENVIRON["NC_TOKEN"] != "") { print "auth_header = \"" esc(ENVIRON["NC_HEADER"]) "\""; print "auth_token = \"" esc(ENVIRON["NC_TOKEN"]) "\"" } if (ENVIRON["NC_CA"] != "") print "ca_file = \"" esc(ENVIRON["NC_CA"]) "\""; next } }
in_services && /^[[:space:]]*(base_host|auth_header|auth_token|auth_token_ref|auth_token_file|ca_file|computer_use_url|browser_url|terminal_use_url)[[:space:]]*=/ {
    value = $0
    sub(/^[^=]*=[[:space:]]*/, "", value)
    delimiter = substr(value, 1, 3)
    if ((delimiter == "\"\"\"" || delimiter == "'''") && !closed(substr(value, 4), delimiter)) skipping = delimiter
    next
}
{ print }
END { if (!found) exit 11 }`
	return lockedConfigRewrite(fmt.Sprintf(`NC_HOST=%s NC_HEADER=%s NC_TOKEN=%s NC_CA=%s awk %s "$NOCA_CONFIG"`,
		shellQuote(host), shellQuote(authHeader), shellQuote(authToken), shellQuote(caFile), shellQuote(program)), fmt.Sprintf(`base_host = "%s"`, host))
}

func shellQuote(value string) string {
	return "'" + strings.ReplaceAll(value, "'", `'"'"'`) + "'"
}

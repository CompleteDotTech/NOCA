// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package localmcp

import (
	"errors"
	"fmt"
	"net/netip"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"

	"github.com/NVIDIA/NOCA/internal/credentials"
	"go.yaml.in/yaml/v3"
)

type Registry struct {
	Servers map[string]RegistryServer `yaml:"servers"`
}

type RegistryServer struct {
	ExecutionHost    string            `yaml:"execution_host,omitempty"`
	URL              string            `yaml:"url,omitempty"`
	AuthorizationRef string            `yaml:"authorization_ref,omitempty"`
	HeadersRef       map[string]string `yaml:"headers_ref,omitempty"`
	EnvRef           map[string]string `yaml:"env_ref,omitempty"`
	Authorization    string            `yaml:"authorization,omitempty"`
	OAuth            *OAuthConfig      `yaml:"oauth,omitempty"`
	Summary          string            `yaml:"summary,omitempty"`
	Command          string            `yaml:"command,omitempty"`
	Relay            *RelayRoute       `yaml:"relay,omitempty"`
	Args             []string          `yaml:"args,omitempty"`
	Cwd              string            `yaml:"cwd,omitempty"`
	HeadersEnv       map[string]string `yaml:"headers_env,omitempty"`
	EnvVars          map[string]string `yaml:"env_vars,omitempty"`
	ToolUsage        map[string]string `yaml:"tool_usage,omitempty"`
}

// RelayRoute is public routing metadata, never a credential or permission.
type RelayRoute struct {
	Socket string `yaml:"socket"`
	Server string `yaml:"server"`
}

// OAuthConfig contains public client configuration only, never OAuth tokens.
type OAuthConfig struct {
	ClientID     string   `yaml:"client_id,omitempty"`
	Scopes       []string `yaml:"scopes,omitempty"`
	CallbackHost string   `yaml:"callback_host,omitempty"`
	CallbackPort int      `yaml:"callback_port,omitempty"`
}

type NetworkEndpoint struct {
	Name       string
	Host       string
	Port       int
	AllowedIPs []string
}

var serverNamePattern = regexp.MustCompile(`^[a-z][a-z0-9_-]{0,39}$`)
var envNamePattern = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*$`)
var headerNamePattern = regexp.MustCompile("^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")

// NetworkEndpoints derives network permissions from each server's transport configuration.
// Stdio commands execute inside the agent host and add no network permissions.
func NetworkEndpoints(reg Registry) ([]NetworkEndpoint, error) {
	names := make([]string, 0, len(reg.Servers))
	for name := range reg.Servers {
		names = append(names, name)
	}
	sort.Strings(names)
	var endpoints []NetworkEndpoint
	for _, name := range names {
		server := reg.Servers[name]
		if err := ValidateServer(name, server); err != nil {
			return nil, err
		}
		if strings.TrimSpace(server.Command) != "" || server.Relay != nil {
			continue
		}
		parsed, _ := url.Parse(server.URL)
		port := 80
		if parsed.Scheme == "https" {
			port = 443
		}
		if parsed.Port() != "" {
			port, _ = strconv.Atoi(parsed.Port())
		}
		endpoints = append(endpoints, NetworkEndpoint{Name: name, Host: parsed.Hostname(), Port: port})
	}
	return endpoints, nil
}

func ValidateServer(name string, server RegistryServer) error {
	if err := validateHeaderCredentialReferences(server); err != nil {
		return err
	}
	if err := validateEnvironmentCredentialReferences(server); err != nil {
		return err
	}

	fail := func(message string) error { return fmt.Errorf("MCP server %q: %s", name, message) }
	if !serverNamePattern.MatchString(name) {
		return fail("invalid server name")
	}
	if server.ExecutionHost != "" && server.ExecutionHost != "auto" && server.ExecutionHost != "host" && server.ExecutionHost != "agent" {
		return fail("execution_host must be auto, host or agent")
	}
	if err := validateServerTransport(name, server); err != nil {
		return fail(err.Error())
	}
	if len([]rune(server.Summary)) > 600 || (server.Summary != "" && strings.TrimSpace(server.Summary) == "") {
		return fail("summary must contain 1..600 characters when provided")
	}
	if server.URL != "" {
		if err := validateHTTPServer(server); err != nil {
			return fail(err.Error())
		}
	} else if server.Authorization != "" || server.AuthorizationRef != "" || len(server.HeadersRef) > 0 || len(server.HeadersEnv) > 0 {
		return fail("HTTP headers require a URL")
	}
	if err := validateServerReferences(server); err != nil {
		return fail(err.Error())
	}
	return nil
}

func validateServerTransport(name string, server RegistryServer) error {
	transports := 0
	for _, configured := range []bool{server.URL != "", strings.TrimSpace(server.Command) != "", server.Relay != nil} {
		if configured {
			transports++
		}
	}
	if transports != 1 {
		return errors.New("configure exactly one of url, command or relay")
	}
	if server.Relay != nil && (server.Relay.Socket != SandboxRelaySocket || server.Relay.Server != name ||
		(server.Authorization != "" || server.AuthorizationRef != "" || len(server.HeadersRef) > 0 || len(server.EnvRef) > 0) || server.OAuth != nil || len(server.HeadersEnv) != 0 ||
		len(server.EnvVars) != 0 || len(server.Args) != 0 || server.Cwd != "") {
		return errors.New("relay routes contain only public connection metadata")
	}
	return nil
}

const SandboxRelaySocket = "/sandbox/.noca/mcp/relay/socket"

// IsLocalhost matches ASCII case variants of the literal hostname. The byte
// length check excludes non-ASCII characters that EqualFold maps to ASCII.
func IsLocalhost(host string) bool {
	return len(host) == len("localhost") && strings.EqualFold(host, "localhost")
}

// IsOAuthLoopbackHost limits the HTTP exception to localhost and the two
// explicit loopback addresses. Placement accepts a broader range of IPs.
func IsOAuthLoopbackHost(host string) bool {
	return IsLocalhost(host) || host == "127.0.0.1" || host == "::1"
}

// HostExecution keeps authentication and host-local endpoints on the CLI host.
// An explicit agent selection permits independently provisioned sandbox auth.
func HostExecution(server RegistryServer) bool {
	if server.Relay != nil {
		return false
	}
	// Legacy literal credentials must never be serialized into a sandbox.
	if server.Authorization != "" || server.AuthorizationRef != "" || len(server.HeadersRef) > 0 || len(server.EnvRef) > 0 {
		return true
	}
	if server.ExecutionHost == "agent" {
		return false
	}
	if server.ExecutionHost == "host" || server.OAuth != nil || len(server.HeadersEnv) != 0 || len(server.EnvVars) != 0 {
		return true
	}
	parsed, _ := url.Parse(server.URL)
	if parsed == nil {
		return false
	}
	host := parsed.Hostname()
	address, _ := netip.ParseAddr(host)
	return IsLocalhost(host) || address.IsLoopback()
}

// SandboxRegistry contains invocation routes and public discovery metadata only.
// It never serializes host authentication into the sandbox, even legacy literals.
func SandboxRegistry(registry Registry) Registry {
	result := Registry{Servers: make(map[string]RegistryServer, len(registry.Servers))}
	for name, server := range registry.Servers {
		if HostExecution(server) {
			server = RegistryServer{Relay: &RelayRoute{Socket: SandboxRelaySocket, Server: name}, Summary: server.Summary, ToolUsage: server.ToolUsage}
		}
		result.Servers[name] = server
	}
	return result
}

func validateHTTPServer(server RegistryServer) error {
	parsed, err := url.Parse(server.URL)
	if err != nil || parsed.Hostname() == "" || (parsed.Scheme != "http" && parsed.Scheme != "https") ||
		parsed.User != nil || parsed.RawQuery != "" || parsed.ForceQuery || parsed.Fragment != "" ||
		strings.ContainsAny(server.URL, " \t\r\n#") {
		return errors.New("expected an HTTP(S) URL without credentials, query or fragment")
	}
	if parsed.Port() != "" {
		port, err := strconv.Atoi(parsed.Port())
		if err != nil || port < 1 || port > 65535 {
			return errors.New("invalid URL port")
		}
	}
	if len(server.Args) > 0 || server.Cwd != "" || len(server.EnvVars) > 0 {
		return errors.New("stdio settings require a command")
	}
	return nil
}

func validateServerReferences(server RegistryServer) error {
	if err := validateServerOAuth(server); err != nil {
		return err
	}
	for header, variable := range server.HeadersEnv {
		if server.OAuth != nil && strings.EqualFold(header, "Authorization") {
			return errors.New("OAuth cannot be combined with an Authorization header")
		}
		if !headerNamePattern.MatchString(header) || !envNamePattern.MatchString(variable) {
			return errors.New("invalid header environment reference")
		}
	}
	if err := validateEnvironmentReferences(server.EnvVars); err != nil {
		return err
	}
	for _, usage := range server.ToolUsage {
		if strings.TrimSpace(usage) == "" || len([]rune(usage)) > 600 {
			return errors.New("tool_usage requires 1..600 characters per tool")
		}
	}
	return nil
}

func validateEnvironmentReferences(references map[string]string) error {
	for key, variable := range references {
		if !envNamePattern.MatchString(key) || !envNamePattern.MatchString(variable) {
			return errors.New("invalid subprocess environment reference")
		}
	}
	return nil
}

func validateServerOAuth(server RegistryServer) error {
	if server.OAuth == nil {
		return nil
	}
	if server.URL == "" {
		return errors.New("OAuth requires an HTTP URL")
	}
	parsed, err := url.Parse(server.URL)
	if err != nil {
		return errors.New("OAuth requires HTTPS or a loopback HTTP endpoint")
	}
	if parsed.Scheme != "https" && !IsOAuthLoopbackHost(parsed.Hostname()) {
		return errors.New("OAuth requires HTTPS or a loopback HTTP endpoint")
	}
	if server.Authorization != "" || server.AuthorizationRef != "" || hasAuthorizationHeader(server.HeadersRef) {
		return errors.New("OAuth cannot be combined with an Authorization header")
	}
	return validateOAuthConfig(*server.OAuth)
}

func hasAuthorizationHeader(headers map[string]string) bool {
	for name := range headers {
		if strings.EqualFold(name, "Authorization") {
			return true
		}
	}
	return false
}

func validateOAuthConfig(oauth OAuthConfig) error {
	if oauth.CallbackPort < 0 || oauth.CallbackPort > 65535 {
		return errors.New("OAuth callback port must be between 0 and 65535")
	}
	switch oauth.CallbackHost {
	case "", "localhost", "127.0.0.1", "::1":
	default:
		return errors.New("OAuth callback host must be localhost, 127.0.0.1 or ::1")
	}
	if strings.ContainsAny(oauth.ClientID, "\r\n\x00") || (oauth.ClientID != "" && strings.TrimSpace(oauth.ClientID) == "") {
		return errors.New("invalid OAuth client ID")
	}
	for _, scope := range oauth.Scopes {
		if scope == "" || strings.IndexFunc(scope, func(r rune) bool { return r < 33 || r > 126 || r == '"' || r == '\\' }) >= 0 {
			return errors.New("OAuth scopes must be individual ASCII scope names")
		}
	}
	return nil
}

func LoadRegistry(path string) (Registry, error) {
	data, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return Registry{Servers: map[string]RegistryServer{}}, nil
	}
	if err != nil {
		return Registry{}, fmt.Errorf("read local MCP registry: %w", err)
	}

	var reg Registry
	if err := yaml.Unmarshal(data, &reg); err != nil {
		return Registry{}, fmt.Errorf("decode local MCP registry: %w", err)
	}
	if reg.Servers == nil {
		reg.Servers = map[string]RegistryServer{}
	}
	return reg, nil
}

func SaveRegistry(path string, reg Registry) error {
	if reg.Servers == nil {
		reg.Servers = map[string]RegistryServer{}
	}
	if err := WriteYAML0600(path, reg); err != nil {
		return fmt.Errorf("write local MCP registry: %w", err)
	}
	return nil
}

func WriteYAML0600(path string, v any) error {
	dir := filepath.Dir(path)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return fmt.Errorf("create YAML directory %q: %w", dir, err)
	}

	data, err := yaml.Marshal(v)
	if err != nil {
		return fmt.Errorf("encode YAML for %q: %w", path, err)
	}

	tmp, err := os.CreateTemp(dir, "."+filepath.Base(path)+".tmp-*")
	if err != nil {
		return fmt.Errorf("create temporary YAML for %q: %w", path, err)
	}
	tmpPath := tmp.Name()
	cleanup := true
	defer func() {
		if cleanup {
			_ = tmp.Close()
			_ = os.Remove(tmpPath)
		}
	}()

	if err := tmp.Chmod(0o600); err != nil {
		return fmt.Errorf("chmod temporary YAML %q: %w", tmpPath, err)
	}
	if _, err := tmp.Write(data); err != nil {
		return fmt.Errorf("write temporary YAML %q: %w", tmpPath, err)
	}
	if err := tmp.Sync(); err != nil {
		return fmt.Errorf("sync temporary YAML %q: %w", tmpPath, err)
	}
	if err := tmp.Close(); err != nil {
		return fmt.Errorf("close temporary YAML %q: %w", tmpPath, err)
	}
	if err := os.Rename(tmpPath, path); err != nil {
		return fmt.Errorf("rename temporary YAML %q to %q: %w", tmpPath, path, err)
	}
	cleanup = false
	return nil
}

func validateHeaderCredentialReferences(server RegistryServer) error {
	seenHeaders := map[string]bool{}
	if server.Authorization != "" || server.AuthorizationRef != "" {
		seenHeaders["authorization"] = true
	}
	for key := range server.HeadersEnv {
		folded := strings.ToLower(key)
		if seenHeaders[folded] {
			return errors.New("conflicting MCP authorization sources")
		}
		seenHeaders[folded] = true
	}
	if server.AuthorizationRef != "" && (!credentials.ValidReference(server.AuthorizationRef) || server.Authorization != "") {
		return errors.New("invalid or conflicting MCP credential sources")
	}
	for key, ref := range server.HeadersRef {
		if seenHeaders[strings.ToLower(key)] {
			return errors.New("conflicting MCP header credential sources")
		}
		seenHeaders[strings.ToLower(key)] = true
		if !headerNamePattern.MatchString(key) || !credentials.ValidReference(ref) || server.HeadersEnv[key] != "" {
			return errors.New("invalid MCP header credential reference")
		}
	}

	return nil
}

func validateEnvironmentCredentialReferences(server RegistryServer) error {
	if server.URL != "" && len(server.EnvRef) > 0 {
		return errors.New("environment credential references require a stdio command")
	}
	for key, ref := range server.EnvRef {
		if !envNamePattern.MatchString(key) || !credentials.ValidReference(ref) || server.EnvVars[key] != "" {
			return errors.New("invalid MCP environment credential reference")
		}
	}

	return nil
}

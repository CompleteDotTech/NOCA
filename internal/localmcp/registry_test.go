// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package localmcp

import (
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"go.yaml.in/yaml/v3"
)

func TestLocalhostPlacementAndHTTPOAuth(t *testing.T) {
	for _, tc := range []struct {
		host         string
		relay, oauth bool
	}{
		{"localhost", true, true},
		{"LOCALHOST", true, true},
		{"LocalHost", true, true},
		{"127.0.0.1", true, true},
		{"[::1]", true, true},
		{"127.0.0.2", true, false},
		{"localhost.example", false, false},
		{"localho\u017ft", false, false}, // Unicode long s folds to ASCII s.
	} {
		t.Run(tc.host, func(t *testing.T) {
			server := RegistryServer{URL: "http://" + tc.host + ":8080/mcp", ExecutionHost: "auto"}
			if err := ValidateServer("docs", server); err != nil {
				t.Fatal(err)
			}
			if got := HostExecution(server); got != tc.relay {
				t.Errorf("HostExecution = %t, want %t", got, tc.relay)
			}
			server.OAuth = &OAuthConfig{}
			if err := ValidateServer("docs", server); (err == nil) != tc.oauth {
				t.Errorf("OAuth validation error = %v, want accepted = %t", err, tc.oauth)
			}
		})
	}
}

func TestLoadRegistryMissingFileReturnsInitializedEmptyRegistry(t *testing.T) {
	path := filepath.Join(t.TempDir(), "missing", "servers.yaml")

	reg, err := LoadRegistry(path)
	if err != nil {
		t.Fatalf("LoadRegistry() error = %v", err)
	}
	if reg.Servers == nil {
		t.Fatal("LoadRegistry() Servers = nil, want initialized empty map")
	}
	if len(reg.Servers) != 0 {
		t.Fatalf("LoadRegistry() Servers = %+v, want empty map", reg.Servers)
	}
}

func TestLoadRegistryNormalizesNilServers(t *testing.T) {
	path := filepath.Join(t.TempDir(), "servers.yaml")
	if err := os.WriteFile(path, []byte("servers:\n"), 0o600); err != nil {
		t.Fatalf("WriteFile() error = %v", err)
	}

	reg, err := LoadRegistry(path)
	if err != nil {
		t.Fatalf("LoadRegistry() error = %v", err)
	}
	if reg.Servers == nil {
		t.Fatal("LoadRegistry() Servers = nil, want initialized empty map")
	}
}

func TestLoadRegistryWrapsReadErrors(t *testing.T) {
	_, err := LoadRegistry(t.TempDir())
	if err == nil || !strings.Contains(err.Error(), "read local MCP registry") {
		t.Fatalf("LoadRegistry() error = %v, want read context", err)
	}
}

func TestLoadRegistryRejectsMalformedYAML(t *testing.T) {
	path := filepath.Join(t.TempDir(), "servers.yaml")
	if err := os.WriteFile(path, []byte("servers: [\n"), 0o600); err != nil {
		t.Fatalf("WriteFile() error = %v", err)
	}

	_, err := LoadRegistry(path)
	if err == nil || !strings.Contains(err.Error(), "decode local MCP registry") {
		t.Fatalf("LoadRegistry() error = %v, want decode context", err)
	}
}

func TestSaveRegistryRoundTrip(t *testing.T) {
	path := filepath.Join(t.TempDir(), "mcp", "servers.yaml")
	want := Registry{Servers: map[string]RegistryServer{
		"documents": {
			URL:           "http://host.openshell.internal:8091/mcp",
			Authorization: "Bearer client-token",
		},
	}}

	if err := SaveRegistry(path, want); err != nil {
		t.Fatalf("SaveRegistry() error = %v", err)
	}
	got, err := LoadRegistry(path)
	if err != nil {
		t.Fatalf("LoadRegistry() error = %v", err)
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("LoadRegistry() = %+v, want %+v", got, want)
	}
}

func TestSaveRegistryNormalizesNilServers(t *testing.T) {
	path := filepath.Join(t.TempDir(), "servers.yaml")
	if err := SaveRegistry(path, Registry{}); err != nil {
		t.Fatalf("SaveRegistry() error = %v", err)
	}

	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("ReadFile() error = %v", err)
	}
	var got Registry
	if err := yaml.Unmarshal(data, &got); err != nil {
		t.Fatalf("Unmarshal() error = %v", err)
	}
	if got.Servers == nil || len(got.Servers) != 0 {
		t.Fatalf("decoded registry = %#v, want initialized empty servers map", got)
	}
}

func TestSaveRegistryUses0600AndAtomicReplacement(t *testing.T) {
	path := filepath.Join(t.TempDir(), "mcp", "servers.yaml")
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatalf("MkdirAll() error = %v", err)
	}
	if err := os.WriteFile(path, []byte("servers: {}\n"), 0o644); err != nil {
		t.Fatalf("WriteFile() error = %v", err)
	}
	before, err := os.Stat(path)
	if err != nil {
		t.Fatalf("Stat() before error = %v", err)
	}

	reg := Registry{Servers: map[string]RegistryServer{}}
	if err := SaveRegistry(path, reg); err != nil {
		t.Fatalf("SaveRegistry() error = %v", err)
	}
	after, err := os.Stat(path)
	if err != nil {
		t.Fatalf("Stat() after error = %v", err)
	}
	if os.SameFile(before, after) {
		t.Fatal("SaveRegistry() overwrote existing file in place, want atomic replacement")
	}
	if got := after.Mode().Perm(); got != 0o600 {
		t.Fatalf("mode = %o, want 0600", got)
	}
}

func TestSaveRegistryCleansUpTemporaryFileWhenRenameFails(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "servers.yaml")
	if err := os.Mkdir(path, 0o755); err != nil {
		t.Fatalf("Mkdir() error = %v", err)
	}

	reg := Registry{Servers: map[string]RegistryServer{
		"documents": {
			URL:           "http://host.openshell.internal:8091/mcp",
			Authorization: "Bearer credential",
		},
	}}
	err := SaveRegistry(path, reg)
	if err == nil {
		t.Fatal("SaveRegistry() error = nil, want rename failure")
	}

	temporaryFiles, globErr := filepath.Glob(filepath.Join(dir, ".servers.yaml.tmp-*"))
	if globErr != nil {
		t.Fatalf("Glob() error = %v", globErr)
	}
	if len(temporaryFiles) != 0 {
		t.Fatalf("temporary credential files = %v, want none", temporaryFiles)
	}
	for _, want := range []string{"write local MCP registry", "rename temporary YAML", path} {
		if !strings.Contains(err.Error(), want) {
			t.Fatalf("SaveRegistry() error = %q, want context %q", err, want)
		}
	}
}

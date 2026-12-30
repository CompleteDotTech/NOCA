// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package localmcp

import (
	"reflect"
	"strings"
	"testing"

	"go.yaml.in/yaml/v3"
)

func TestSandboxRegistryPreservesRoutesWithoutHostCredentials(t *testing.T) {
	registrations := map[string]RegistryServer{
		"oauth":    {URL: "https://docs.example/mcp", OAuth: &OAuthConfig{ClientID: "public-id"}},
		"header":   {URL: "https://docs.example/mcp", HeadersEnv: map[string]string{"Authorization": "HOST_SECRET"}},
		"literal":  {URL: "https://docs.example/mcp", Authorization: "Bearer secret", ExecutionHost: "agent"},
		"stdio":    {Command: "helper", EnvVars: map[string]string{"KEY": "HOST_SECRET"}},
		"local":    {URL: "http://[::1]:8000/mcp"},
		"override": {URL: "http://LOCALHOST:8080/mcp", ExecutionHost: "agent"},
		"explicit": {Command: "helper", ExecutionHost: "host"},
		"public":   {URL: "https://public.example/mcp"},
		"sandbox":  {URL: "https://docs.example/mcp", HeadersEnv: map[string]string{"Authorization": "SANDBOX_SECRET"}, ExecutionHost: "agent"},
	}
	original := Registry{Servers: registrations}
	copy := SandboxRegistry(original)
	for name, server := range registrations {
		if name == "public" || name == "sandbox" || name == "override" {
			if !reflect.DeepEqual(copy.Servers[name], server) {
				t.Fatalf("agent registration changed: %s", name)
			}
		} else {
			route := copy.Servers[name].Relay
			if route == nil || route.Server != name || route.Socket != SandboxRelaySocket || copy.Servers[name].Command != "" || copy.Servers[name].URL != "" || len(copy.Servers[name].EnvVars) != 0 || copy.Servers[name].OAuth != nil {
				t.Fatalf("host registration lacks sanitized relay route: %s", name)
			}
		}
	}
	encoded, err := yaml.Marshal(copy)
	if err != nil || strings.Contains(string(encoded), "HOST_SECRET") || strings.Contains(string(encoded), "Bearer secret") {
		t.Fatal("sandbox registry leaked host credentials")
	}
	if original.Servers["literal"].Authorization != "Bearer secret" {
		t.Fatal("host registry was mutated")
	}
}

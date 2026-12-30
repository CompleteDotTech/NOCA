// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package sandbox

import (
	"context"
	"errors"
	"net/netip"
	"reflect"
	"strings"
	"testing"

	"github.com/NVIDIA/NOCA/internal/localmcp"
	"go.yaml.in/yaml/v3"
)

func TestGenericMCPPolicyKeepsEachHostsResolvedAddress(t *testing.T) {
	endpoints := []localmcp.NetworkEndpoint{{Name: "docs", Host: "docs.example", Port: 443, AllowedIPs: []string{"192.0.2.2"}},
		{Name: "math", Host: "math.example", Port: 8000, AllowedIPs: []string{"192.0.2.3"}}}
	data, _, err := patchLocalMCPPolicy([]byte("version: 1\nnetwork_policies: {}\n"), endpoints, "")
	if err != nil {
		t.Fatal(err)
	}
	policy := decodeSandboxPolicy(t, data).NetworkPolicies["allow_local_mcp"]
	if !reflect.DeepEqual(policy.Endpoints[0].AllowedIPs, []string{"192.0.2.2"}) ||
		!reflect.DeepEqual(policy.Endpoints[1].AllowedIPs, []string{"192.0.2.3"}) {
		t.Fatal(policy.Endpoints)
	}
}

func TestStdioMCPRegistrySyncDoesNotRequireNetworkEndpoints(t *testing.T) {
	path := writeLocalMCPRegistry(t, "servers:\n  math:\n    command: python3\n    args: [server.py]\n    summary: Arithmetic\n")
	runtime := newLocalMCPSyncRuntime(t, "sbx_stdio", path)
	runtime.policyOutput = policyCommandOutput("version: 1\nnetwork_policies: {}\n")
	manager := &Manager{Runtime: runtime}
	if err := manager.SyncLocalMCP(context.Background(), "sbx_stdio"); err != nil {
		t.Fatal(err)
	}
	if got, want := runtime.callStages(), []string{"policy read", "registry mkdir", "registry upload"}; !reflect.DeepEqual(got, want) {
		t.Fatalf("%v != %v", got, want)
	}
}

func TestMCPRegistrySyncRelaysMixedCaseLocalhost(t *testing.T) {
	path := writeLocalMCPRegistry(t, "servers:\n  docs:\n    url: http://LocalHost:8080/mcp\n    execution_host: auto\n")
	runtime := newLocalMCPSyncRuntime(t, "sbx_localhost", path)
	runtime.policyOutput = policyCommandOutput("version: 1\nnetwork_policies: {}\n")
	manager := &Manager{Runtime: runtime, LookupMCPHost: func(_ context.Context, host string) ([]netip.Addr, error) {
		t.Errorf("unexpected DNS lookup for %q", host)
		return []netip.Addr{netip.MustParseAddr("127.0.0.1")}, nil
	}}
	if err := manager.SyncLocalMCP(t.Context(), "sbx_localhost"); err != nil {
		t.Fatal(err)
	}
	if len(runtime.policySetContents) != 0 {
		t.Error("host relay should not require a sandbox network policy")
	}
	if len(runtime.uploadContents) != 1 {
		t.Fatalf("registry uploads = %d, want 1", len(runtime.uploadContents))
	}
	var uploaded localmcp.Registry
	if err := yaml.Unmarshal(runtime.uploadContents[0], &uploaded); err != nil {
		t.Fatal(err)
	}
	server := uploaded.Servers["docs"]
	want := localmcp.RelayRoute{Socket: localmcp.SandboxRelaySocket, Server: "docs"}
	if server.URL != "" || server.Relay == nil || *server.Relay != want {
		t.Fatalf("uploaded URL = %q, relay = %+v, want only %+v", server.URL, server.Relay, want)
	}
}

func TestRemoteMCPRegistrySyncUsesControlPlaneDNSAndPinsEachHost(t *testing.T) {
	path := writeLocalMCPRegistry(t, "servers:\n  docs:\n    url: https://docs.example/mcp\n  math:\n    url: https://math.example/mcp\n  math2:\n    url: https://math.example:8443/mcp\n")
	runtime := newLocalMCPSyncRuntime(t, "sbx_remote", path)
	runtime.policyOutput = policyCommandOutput("version: 1\nnetwork_policies: {}\n")
	lookups := []string{}
	manager := &Manager{Runtime: runtime, LookupMCPHost: func(_ context.Context, host string) ([]netip.Addr, error) {
		lookups = append(lookups, host)
		address := "192.0.2.2"
		if host == "math.example" {
			address = "192.0.2.3"
		}
		return []netip.Addr{netip.MustParseAddr(address)}, nil
	}}
	if err := manager.SyncLocalMCP(context.Background(), "sbx_remote"); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(lookups, []string{"docs.example", "math.example"}) {
		t.Fatalf("lookups = %v", lookups)
	}
	if got, want := runtime.callStages(), []string{"policy read", "policy apply", "registry mkdir", "registry upload"}; !reflect.DeepEqual(got, want) {
		t.Fatalf("%v != %v", got, want)
	}
	policy := decodeSandboxPolicy(t, []byte(runtime.policySetContents[0])).NetworkPolicies["allow_local_mcp"]
	for i, expected := range []string{"192.0.2.2", "192.0.2.3", "192.0.2.3"} {
		if !reflect.DeepEqual(policy.Endpoints[i].AllowedIPs, []string{expected}) {
			t.Fatalf("endpoint %d = %v", i, policy.Endpoints[i])
		}
	}
}

func TestRemoteMCPDNSFailureDoesNotApplyPolicyOrUploadRegistry(t *testing.T) {
	path := writeLocalMCPRegistry(t, "servers:\n  docs:\n    url: https://docs.example/mcp\n")
	runtime := newLocalMCPSyncRuntime(t, "sbx_dns_failure", path)
	runtime.policyOutput = policyCommandOutput("version: 1\nnetwork_policies: {}\n")
	manager := &Manager{Runtime: runtime, LookupMCPHost: func(context.Context, string) ([]netip.Addr, error) {
		return nil, errors.New("DNS unavailable")
	}}
	if err := manager.SyncLocalMCP(context.Background(), "sbx_dns_failure"); err == nil || !strings.Contains(err.Error(), "CLI host") {
		t.Fatalf("error = %v", err)
	}
	if got := runtime.callStages(); !reflect.DeepEqual(got, []string{"policy read"}) {
		t.Fatalf("runtime stages = %v", got)
	}
}

func TestMCPHostResolutionRetainsAllAddressFamilies(t *testing.T) {
	manager := &Manager{LookupMCPHost: func(context.Context, string) ([]netip.Addr, error) {
		return []netip.Addr{netip.MustParseAddr("2001:db8::1"), netip.MustParseAddr("192.0.2.4")}, nil
	}}
	for host, expected := range map[string][]string{"docs.example": {"192.0.2.4", "2001:db8::1"}, "192.0.2.5": {"192.0.2.5"}, "2001:db8::2": {"2001:db8::2"}} {
		address, err := manager.resolveMCPHostIPs(context.Background(), "sbx_literal", localmcp.NetworkEndpoint{Host: host, Port: 443})
		if err != nil || !reflect.DeepEqual(address, expected) {
			t.Fatalf("%s: address=%s, error=%v", host, address, err)
		}
	}
}

func TestMCPPolicyIncludesEveryResolvedAddressWithStableOrder(t *testing.T) {
	manager := &Manager{LookupMCPHost: func(context.Context, string) ([]netip.Addr, error) {
		return []netip.Addr{netip.MustParseAddr("2001:db8::1"), netip.MustParseAddr("192.0.2.4"),
			netip.MustParseAddr("192.0.2.5"), netip.MustParseAddr("::ffff:192.0.2.4"), netip.MustParseAddr("192.0.2.4")}, nil
	}}
	endpoints, err := manager.resolveLocalMCPEndpoints(t.Context(), "sandbox", []localmcp.NetworkEndpoint{{Host: "docs.example", Port: 443}})
	if err != nil {
		t.Fatal(err)
	}
	patched, _, err := patchLocalMCPPolicy([]byte("version: 1\nnetwork_policies: {}\n"), endpoints, "")
	if err != nil {
		t.Fatal(err)
	}
	got := decodeSandboxPolicy(t, patched).NetworkPolicies["allow_local_mcp"].Endpoints[0].AllowedIPs
	if !reflect.DeepEqual(got, []string{"192.0.2.4", "192.0.2.5", "2001:db8::1", "::ffff:192.0.2.4"}) {
		t.Fatal(got)
	}
	_, changed, err := patchLocalMCPPolicy(patched, endpoints, "")
	if err != nil || changed {
		t.Fatalf("policy is not idempotent: %v", err)
	}
}

func TestMCPHostAliasNeverPinsSyntheticWorkloadDNS(t *testing.T) {
	manager := &Manager{LookupMCPHost: func(context.Context, string) ([]netip.Addr, error) {
		t.Fatal("host alias must not use CLI DNS")
		return nil, nil
	}}
	endpoints, err := manager.resolveLocalMCPEndpoints(t.Context(), "sandbox", []localmcp.NetworkEndpoint{{Host: localMCPHost, Port: 8091, AllowedIPs: []string{"198.18.0.1"}}})
	if err != nil {
		t.Fatal(err)
	}
	if len(endpoints[0].AllowedIPs) != 0 {
		t.Fatal("synthetic IP pin retained")
	}
	data, _, err := patchLocalMCPPolicy([]byte("version: 1\nnetwork_policies: {}\n"), endpoints, "")
	if err != nil || strings.Contains(string(data), "allowed_ips") {
		t.Fatalf("host policy = %s, %v", data, err)
	}
}

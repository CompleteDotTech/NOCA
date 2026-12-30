// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package cmd

import (
	"errors"
	"fmt"

	"github.com/spf13/cobra"

	"github.com/NVIDIA/NOCA/internal/harnesscli"
	"github.com/NVIDIA/NOCA/internal/sandbox"
	"github.com/NVIDIA/NOCA/internal/sandboxcfg"
	"github.com/NVIDIA/NOCA/internal/sandboxpkg"
)

func newSandboxConfigCommand() *cobra.Command {
	config := &cobra.Command{
		Use:   "config",
		Short: "Manage model compatibility settings for a native-agent sandbox",
	}
	set := &cobra.Command{
		Use:   "set <sandbox> --file <path>",
		Short: "Save model compatibility overrides from a local TOML file for future tasks",
		Args:  cobra.ExactArgs(1),
		RunE:  runSandboxConfig,
	}
	set.Flags().String("file", "", "TOML file with model compatibility overrides")
	_ = set.MarkFlagRequired("file")
	_ = set.MarkFlagFilename("file", "toml")
	config.AddCommand(set, &cobra.Command{
		Use:   "view <sandbox>",
		Short: "Show the routed models, overrides and effective settings by role as JSON",
		Args:  cobra.ExactArgs(1),
		RunE:  runSandboxConfig,
	}, &cobra.Command{
		Use:   "reset <sandbox>",
		Short: "Remove saved model compatibility overrides for future tasks",
		Args:  cobra.ExactArgs(1),
		RunE:  runSandboxConfig,
	})
	return config
}

func newModelConfigClient(target string) (*harnesscli.Client, error) {
	record, err := sandbox.NewStore(configPathSandboxes()).GetSandbox(target)
	if err != nil {
		return nil, err
	}
	if record.Lite || record.AgentRuntime != sandboxpkg.RuntimeNative {
		return nil, errors.New("model configuration requires a regular native-agent sandbox")
	}
	return newHarnessClientForRecord(record)
}

func runSandboxConfig(cmd *cobra.Command, args []string) error {
	target, operation := args[0], cmd.Name()
	client, err := newModelConfigClient(target)
	if err != nil {
		return err
	}
	var overrides sandboxcfg.ModelOverrides
	if operation == "set" {
		overrides, err = sandboxcfg.ReadModelOverrides(mustGetString(cmd, "file"))
		if err != nil {
			return err
		}
	}
	if operation != "reset" {
		client.ModelProfiles, err = taskModelProfiles()
		if err != nil {
			return err
		}
	}
	raw, err := client.SandboxModelConfig(cmd.Context(), target, taskRunsDirForExistingTask(target), operation, overrides)
	if err != nil {
		return err
	}
	if operation == "view" {
		return writeJSONPayload(cmd.OutOrStdout(), raw)
	}
	if wantJSON() {
		return writeJSON(cmd.OutOrStdout(), map[string]string{"sandbox": target, "operation": operation})
	}
	_, err = fmt.Fprintf(cmd.OutOrStdout(), "Model overrides %s for sandbox %s\n", operation, target)
	return err
}

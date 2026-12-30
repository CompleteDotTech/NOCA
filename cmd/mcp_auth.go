// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package cmd

import (
	"context"
	"encoding/json"
	"fmt"
	"net/url"
	"strings"
	"time"

	"github.com/NVIDIA/NOCA/internal/localmcp"
	"github.com/NVIDIA/NOCA/internal/mcphost"
	"github.com/spf13/cobra"
)

type mcpLoginOptions struct {
	clientID, callbackHost string
	scopes                 []string
	callbackPort, timeout  int
	force                  bool
}

func newMCPLoginCommand() *cobra.Command {
	var options mcpLoginOptions
	command := &cobra.Command{
		Use: "login <name>", Short: "Authenticate an MCP server in this host's browser",
		Args: cobra.ExactArgs(1),
		RunE: options.run,
	}
	command.Flags().StringVar(&options.clientID, "client-id", "", "OAuth client ID if the server requires a pre-registered client")
	command.Flags().StringArrayVar(&options.scopes, "scope", nil, "OAuth scope to request; repeatable")
	command.Flags().IntVar(&options.callbackPort, "callback-port", 0, "Loopback callback port; 0 chooses an available port")
	command.Flags().StringVar(&options.callbackHost, "callback-host", "127.0.0.1", "Loopback callback host: localhost, 127.0.0.1 or ::1")
	command.Flags().IntVar(&options.timeout, "timeout", 300, "Seconds to complete browser sign-in, 1..1000")
	command.Flags().BoolVar(&options.force, "force", false, "Clear this registration's saved credentials before sign-in")
	return command
}

func (options *mcpLoginOptions) run(cmd *cobra.Command, args []string) error {
	if options.timeout < 1 || options.timeout > 1000 {
		return fmt.Errorf("--timeout must be between 1 and 1000 seconds")
	}
	registry, path, err := mcpRegistry(cmd)
	if err != nil {
		return err
	}
	server, ok := registry.Servers[args[0]]
	if !ok {
		return fmt.Errorf("MCP server %q is not registered", args[0])
	}
	if server.OAuth == nil {
		server.OAuth = &localmcp.OAuthConfig{}
	}
	if cmd.Flags().Changed("client-id") {
		server.OAuth.ClientID = options.clientID
	}
	if cmd.Flags().Changed("scope") {
		server.OAuth.Scopes = options.scopes
	}
	if cmd.Flags().Changed("callback-port") {
		server.OAuth.CallbackPort = options.callbackPort
	}
	if cmd.Flags().Changed("callback-host") {
		server.OAuth.CallbackHost = options.callbackHost
	}
	if err := localmcp.ValidateServer(args[0], server); err != nil {
		return err
	}
	registry.Servers[args[0]] = server
	if err := localmcp.SaveRegistry(path, registry); err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(cmd.Context(), time.Duration(options.timeout)*time.Second)
	defer cancel()
	data, err := checkHostMCP(ctx, path, args[0], mcphost.ConnectOptions{
		Interactive: true, Force: options.force,
		Progress: func(v map[string]any) error { return writeMCPAuthProgress(cmd, v) },
	})
	if err != nil {
		return err
	}
	return writeJSON(cmd.OutOrStdout(), data)
}

func writeMCPAuthProgress(cmd *cobra.Command, v map[string]any) error {
	encoded, err := json.Marshal(v)
	if err != nil {
		return err
	}
	var message mcpAuthMessage
	if err = json.Unmarshal(encoded, &message); err != nil {
		return err
	}
	switch message.Event {
	case "mcp_oauth_authorize":
		return writeMCPAuthorization(cmd, message)
	case "mcp_oauth_browser_status":
		return writeMCPBrowserStatus(cmd, message)
	default:
		return fmt.Errorf("unexpected authentication progress")
	}
}

func newMCPLogoutCommand() *cobra.Command {
	return &cobra.Command{Use: "logout <name>", Short: "Clear this host's saved MCP OAuth credentials", Args: cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			_, path, err := mcpRegistry(cmd)
			if err != nil {
				return err
			}
			data, err := logoutHostMCP(path, args[0])
			if err != nil {
				return err
			}
			return writeJSON(cmd.OutOrStdout(), data)
		},
	}
}

type mcpAuthMessage struct {
	Event            string `json:"event"`
	AuthorizationURL string `json:"authorization_url"`
	Opened           *bool  `json:"opened"`
}

func safeAuthorizationURL(value string) bool {
	parsed, err := url.Parse(value)
	if err != nil || parsed.Hostname() == "" || parsed.User != nil || parsed.Fragment != "" || strings.ContainsAny(value, "\r\n") {
		return false
	}
	loopbackHTTP := parsed.Scheme == "http" && localmcp.IsOAuthLoopbackHost(parsed.Hostname())
	if parsed.Scheme != "https" && !loopbackHTTP {
		return false
	}
	for key := range parsed.Query() {
		switch strings.ToLower(key) {
		case "access_token", "refresh_token", "id_token", "client_secret", "code", "code_verifier":
			return false
		}
	}
	return true
}

func writeMCPAuthorization(cmd *cobra.Command, message mcpAuthMessage) error {
	if !safeAuthorizationURL(message.AuthorizationURL) {
		return fmt.Errorf("invalid OAuth authorization URL")
	}
	_, err := fmt.Fprintf(cmd.ErrOrStderr(), "Complete sign-in in your browser. If it did not open, visit:\n%s\n", message.AuthorizationURL)
	return err
}

func writeMCPBrowserStatus(cmd *cobra.Command, message mcpAuthMessage) error {
	if message.Opened == nil {
		return fmt.Errorf("invalid browser launch response")
	}
	status := "Browser launch requested; waiting for sign-in.\n"
	if !*message.Opened {
		status = "Could not open the browser automatically. Open the sign-in URL above to continue.\n"
	}
	_, err := fmt.Fprint(cmd.ErrOrStderr(), status)
	return err
}

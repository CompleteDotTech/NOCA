// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package mcphost

import (
	"context"
	"crypto/subtle"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/NVIDIA/NOCA/internal/localmcp"
	"github.com/NVIDIA/NOCA/internal/relay"
	"github.com/modelcontextprotocol/go-sdk/auth"
)

type callbackResult struct {
	result *auth.AuthorizationResult
	err    error
}
type oauthCallback struct {
	mu                   sync.Mutex
	state, resource, url string
	results              chan callbackResult
	servers              []*http.Server
	options              ConnectOptions
}

func newOAuthCallback(ctx context.Context, options *localmcp.OAuthConfig, connect ConnectOptions) (*oauthCallback, error) {
	host := options.CallbackHost
	if host == "" {
		host = "127.0.0.1"
	}
	addresses := []string{host}
	if host == "localhost" {
		addresses = []string{"127.0.0.1", "::1"}
	}
	callback := &oauthCallback{results: make(chan callbackResult, 1), options: connect}
	port := options.CallbackPort
	for _, address := range addresses {
		listener, err := (&net.ListenConfig{}).Listen(ctx, "tcp", net.JoinHostPort(address, strconv.Itoa(port)))
		if err != nil {
			// localhost can use the available loopback family when the other
			// family is disabled. A busy port still fails the login.
			if host == "localhost" && (errors.Is(err, syscall.EADDRNOTAVAIL) || errors.Is(err, syscall.EAFNOSUPPORT)) {
				continue
			}
			callback.close()
			return nil, relay.Failure("oauth_callback_failed")
		}
		port = listener.Addr().(*net.TCPAddr).Port
		server := &http.Server{Handler: http.HandlerFunc(callback.handle), ReadHeaderTimeout: 10 * time.Second, ReadTimeout: 10 * time.Second, WriteTimeout: 10 * time.Second, MaxHeaderBytes: 8192}
		callback.servers = append(callback.servers, server)
		go func() { _ = server.Serve(listener) }()
	}
	if len(callback.servers) == 0 {
		return nil, relay.Failure("oauth_callback_failed")
	}
	callback.url = "http://" + net.JoinHostPort(host, strconv.Itoa(port)) + "/callback"
	return callback, nil
}
func (c *oauthCallback) close() {
	for _, s := range c.servers {
		_ = s.Close()
	}
}
func (c *oauthCallback) resourceURL() string { c.mu.Lock(); defer c.mu.Unlock(); return c.resource }

func (c *oauthCallback) fetch(ctx context.Context, args *auth.AuthorizationArgs) (*auth.AuthorizationResult, error) {
	u, err := url.Parse(args.URL)
	if err != nil || u.User != nil || u.Fragment != "" || strings.ContainsAny(args.URL, "\r\n") || !safeOAuthURL(u) {
		return nil, relay.Failure("oauth_failed")
	}
	q := u.Query()
	if q.Get("state") == "" || q.Get("resource") == "" {
		return nil, relay.Failure("oauth_failed")
	}
	c.mu.Lock()
	c.state, c.resource = q.Get("state"), q.Get("resource")
	c.mu.Unlock()
	if err := c.progress(value{"event": "mcp_oauth_authorize", "authorization_url": args.URL}); err != nil {
		return nil, err
	}
	open := c.options.OpenBrowser
	if open == nil {
		open = openBrowser
	}
	if err := c.progress(value{"event": "mcp_oauth_browser_status", "opened": open(args.URL)}); err != nil {
		return nil, err
	}
	select {
	case result := <-c.results:
		return result.result, result.err
	case <-ctx.Done():
		return nil, relay.Failure("oauth_timeout")
	}
}

func safeOAuthURL(u *url.URL) bool {
	return u.Scheme == "https" || u.Scheme == "http" && localmcp.IsOAuthLoopbackHost(u.Hostname())
}
func (c *oauthCallback) progress(v value) error {
	if c.options.Progress != nil {
		return c.options.Progress(v)
	}
	return nil
}

func (c *oauthCallback) handle(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "text/plain; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	q := r.URL.Query()
	c.mu.Lock()
	state := c.state
	c.mu.Unlock()
	valid := r.Method == http.MethodGet && r.URL.Path == "/callback" && len(q["state"]) == 1 && state != "" && subtle.ConstantTimeCompare([]byte(state), []byte(q.Get("state"))) == 1
	if !valid {
		http.Error(w, "Invalid OAuth callback.", http.StatusBadRequest)
		return
	}
	result := callbackResult{}
	if len(q["error"]) == 1 {
		result.err = relay.Failure("oauth_denied")
	} else if len(q["code"]) == 1 && q.Get("code") != "" && len(q["iss"]) <= 1 {
		result.result = &auth.AuthorizationResult{Code: q.Get("code"), State: q.Get("state"), Iss: q.Get("iss")}
	} else {
		http.Error(w, "Invalid OAuth callback.", http.StatusBadRequest)
		return
	}
	select {
	case c.results <- result:
		_, _ = fmt.Fprintln(w, "Sign-in response received. You may close this tab.")
	default:
		http.Error(w, "Callback already received.", http.StatusBadRequest)
	}
}

func openBrowser(address string) bool {
	var command string
	var args []string
	if browser := os.Getenv("BROWSER"); browser != "" {
		command = browser
		args = []string{address}
	} else {
		switch runtime.GOOS {
		case "darwin":
			command, args = "/usr/bin/open", []string{address}
		case "windows":
			command, args = "rundll32.exe", []string{"url.dll,FileProtocolHandler", address}
		default:
			command, args = "xdg-open", []string{address}
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	return exec.CommandContext(ctx, command, args...).Run() == nil
}

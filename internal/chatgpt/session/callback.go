// SPDX-License-Identifier: Apache-2.0

package session

import (
	"context"
	"crypto/rand"
	"crypto/subtle"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"strings"
	"sync/atomic"
	"time"
)

const callbackPath = "/auth/callback"

var (
	errAuthorizationDenied = errors.New("ChatGPT authorization was declined or cancelled")
	errAuthorizationFailed = errors.New("ChatGPT authorization failed")
)

type loginReply struct {
	code, clientID string
	err            error
}

type loginCallback struct {
	host, issuer, state     string
	startPath, authorizeURL string
	started, completed      atomic.Bool
	replies                 chan loginReply
}

func newLoginCallback(host, issuer string) *loginCallback {
	return &loginCallback{
		host: host, issuer: issuer, state: rand.Text(),
		startPath: "/start/" + rand.Text(),
		replies:   make(chan loginReply, 1),
	}
}

func (c *loginCallback) redirectURI() string {
	return "http://" + c.host + callbackPath
}

func (c *loginCallback) wait(ctx context.Context, listener net.Listener, show func(string) error) (loginReply, error) {
	server := &http.Server{
		Handler: c, ReadHeaderTimeout: 5 * time.Second, WriteTimeout: 5 * time.Second,
		IdleTimeout: 10 * time.Second, MaxHeaderBytes: 16 << 10,
	}
	stopped := make(chan struct{})
	go func() {
		_ = server.Serve(listener)
		close(stopped)
	}()
	defer func() {
		// Let the browser receive the final response before closing the SSH tunnel.
		closing, cancel := context.WithTimeout(context.Background(), time.Second)
		defer cancel()
		if server.Shutdown(closing) != nil {
			_ = server.Close()
		}
	}()
	if err := show("http://" + c.host + c.startPath); err != nil {
		return loginReply{}, errors.New("could not present the ChatGPT sign-in link")
	}
	select {
	case <-ctx.Done():
		return loginReply{}, ctx.Err()
	case <-stopped:
		return loginReply{}, errors.New("ChatGPT callback listener stopped")
	case reply := <-c.replies:
		return reply, reply.err
	}
}

func (c *loginCallback) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Referrer-Policy", "no-referrer")
	w.Header().Set("Content-Type", "text/plain; charset=utf-8")
	if r.Method != http.MethodGet || r.Host != c.host || r.URL.IsAbs() {
		http.Error(w, "Invalid sign-in request.", http.StatusBadRequest)
		return
	}
	if r.URL.EscapedPath() == c.startPath && r.URL.RawQuery == "" && c.started.CompareAndSwap(false, true) {
		w.Header().Set("Location", c.authorizeURL)
		w.WriteHeader(http.StatusFound)
		return
	}
	if r.URL.EscapedPath() != callbackPath || !c.started.Load() {
		http.NotFound(w, r)
		return
	}
	reply, ok := c.parseReply(r.URL.RawQuery)
	if !ok || !c.completed.CompareAndSwap(false, true) {
		http.Error(w, "Invalid or expired sign-in response.", http.StatusBadRequest)
		return
	}
	_, _ = fmt.Fprintln(w, "Sign-in response received. Return to the terminal to check the result.")
	c.replies <- reply
}

func (c *loginCallback) parseReply(rawQuery string) (loginReply, bool) {
	values, err := url.ParseQuery(rawQuery)
	if err != nil || subtle.ConstantTimeCompare([]byte(c.state), []byte(values.Get("state"))) != 1 {
		return loginReply{}, false
	}
	for _, entries := range values {
		if len(entries) != 1 {
			return loginReply{}, false
		}
	}
	if values.Has("iss") && values.Get("iss") != c.issuer {
		return loginReply{}, false
	}
	if values.Has("error") {
		code := values.Get("error")
		return loginReply{err: authorizationFailure(code)}, code != "" && !values.Has("code")
	}
	id := values.Get("client_id")
	if values.Has("client_id") && strings.TrimSpace(id) == "" {
		return loginReply{}, false
	}
	code := values.Get("code")
	return loginReply{code: code, clientID: id}, strings.TrimSpace(code) != ""
}

// Never echo the provider's error code or description into the terminal.
func authorizationFailure(code string) error {
	switch code {
	case "access_denied":
		return errAuthorizationDenied
	case "server_error", "temporarily_unavailable":
		return ErrUnavailable
	default:
		return errAuthorizationFailed
	}
}

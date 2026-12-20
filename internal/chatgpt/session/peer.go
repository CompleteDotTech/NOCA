// SPDX-License-Identifier: Apache-2.0

package session

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/url"
	"strconv"
	"strings"
)

// One request, one authorization URL, one callback per private SSH command.
// The URL can include an ID-token hint. Neither side logs protocol data.
const maxPeerBytes = 64 << 10

var errLoginPeer = errors.New("ChatGPT sign-in failed to communicate with the remote helper")

type peerRequest struct {
	Profile string
	Port    int
}

type peerCallback struct {
	State, Code, ClientID string
}

// The caller sets the deadline for the entire SSH command. A context alone
// cannot unblock a JSON read or write on a pipe.
func interruptPeer(ctx context.Context, in io.Reader, out io.Writer) func() bool {
	return context.AfterFunc(ctx, func() {
		if r, ok := in.(io.Closer); ok {
			_ = r.Close()
		}
		if w, ok := out.(io.Closer); ok {
			_ = w.Close()
		}
	})
}

func peerError(ctx context.Context) error {
	if cause := context.Cause(ctx); cause != nil {
		return cause
	}
	return errLoginPeer
}

// LoginPeer runs on the host that owns the registration. The PKCE verifier,
// credential exchange and subsequent refreshes all stay on that host.
func (s *Store) LoginPeer(ctx context.Context, in io.Reader, out io.Writer) error {
	stop := interruptPeer(ctx, in, out)
	defer stop()
	input := json.NewDecoder(io.LimitReader(in, maxPeerBytes))
	var req peerRequest
	if input.Decode(&req) != nil || req.Port < 1 || req.Port > 65535 {
		return peerError(ctx)
	}
	host := "127.0.0.1:" + strconv.Itoa(req.Port)
	return s.login(ctx, req.Profile, host, func(c *loginCallback) (loginReply, error) {
		if json.NewEncoder(out).Encode(c.authorizeURL) != nil {
			return loginReply{}, peerError(ctx)
		}
		var result peerCallback
		if input.Decode(&result) != nil || strings.TrimSpace(result.Code) == "" ||
			subtle.ConstantTimeCompare([]byte(result.State), []byte(c.state)) != 1 {
			return loginReply{}, peerError(ctx)
		}
		return loginReply{code: result.Code, clientID: result.ClientID}, nil
	})
}

// LoginViaPeer handles only the browser portion of sign-in. The caller must
// wait for LoginPeer to exit successfully before reporting a connected account.
func LoginViaPeer(ctx context.Context, profile string, port int, show func(string) error, in io.Reader, out io.Writer) error {
	if !profileName.MatchString(profile) {
		return errInvalidProfile
	}
	stop := interruptPeer(ctx, in, out)
	defer stop()
	listener, err := listenCallback(ctx, port, show)
	if err != nil {
		return err
	}
	defer func() { _ = listener.Close() }()
	c := newLoginCallback(listener.Addr().String(), defaultIssuer)
	return c.browserLogin(ctx, listener, profile, show, in, out)
}

func (c *loginCallback) browserLogin(ctx context.Context, listener net.Listener, profile string, show func(string) error, in io.Reader, out io.Writer) error {
	output := json.NewEncoder(out)
	if output.Encode(peerRequest{Profile: profile, Port: listener.Addr().(*net.TCPAddr).Port}) != nil {
		return peerError(ctx)
	}
	var auth string
	if json.NewDecoder(io.LimitReader(in, maxPeerBytes)).Decode(&auth) != nil || !c.acceptAuthorization(auth) {
		return peerError(ctx)
	}
	reply, err := c.wait(ctx, listener, show)
	if errors.Is(err, context.Canceled) {
		return context.Cause(ctx)
	}
	if err != nil {
		return err
	}
	if output.Encode(peerCallback{State: c.state, Code: reply.code, ClientID: reply.clientID}) != nil {
		return peerError(ctx)
	}
	return nil
}

// Never redirect the workstation browser to an arbitrary peer-supplied URL.
func (c *loginCallback) acceptAuthorization(raw string) bool {
	endpoint, query, ok := strings.Cut(raw, "?")
	if !ok || endpoint != c.issuer+authorizePath || strings.Contains(raw, "#") {
		return false
	}
	params, err := url.ParseQuery(query)
	if err != nil || params.Get("redirect_uri") != c.redirectURI() || strings.TrimSpace(params.Get("state")) == "" {
		return false
	}
	for _, values := range params {
		if len(values) != 1 {
			return false
		}
	}
	c.state = params.Get("state")
	c.authorizeURL = endpoint + "?" + params.Encode()
	return true
}

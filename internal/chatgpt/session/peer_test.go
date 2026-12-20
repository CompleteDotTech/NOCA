// SPDX-License-Identifier: Apache-2.0

package session

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/url"
	"strings"
	"testing"
	"time"
)

func peerAttempt(t *testing.T, s *Store, p *loginProvider, clientID string) url.Values {
	t.Helper()
	workstation, host := net.Pipe()
	defer func() { _ = workstation.Close() }()
	if err := workstation.SetDeadline(time.Now().Add(5 * time.Second)); err != nil {
		t.Fatal(err)
	}
	result := make(chan error, 1)
	var wire bytes.Buffer
	go func() {
		defer func() { _ = host.Close() }()
		result <- s.LoginPeer(t.Context(), host, io.MultiWriter(host, &wire))
	}()
	var auth url.Values
	show := func(link string) error {
		if strings.Contains(link, "?") {
			t.Fatal("browser link exposed authorization parameters")
		}
		location, err := loginPage(t, link, http.StatusFound).Location()
		if err != nil {
			t.Fatal("missing browser redirect")
		}
		auth = location.Query()
		p.claims["nonce"] = auth.Get("nonce")
		reply := url.Values{"code": {"one-time"}, "state": {auth.Get("state")}}
		if clientID != "" {
			reply.Set("client_id", clientID)
		}
		loginPage(t, auth.Get("redirect_uri")+"?"+reply.Encode(), http.StatusOK)
		return nil
	}
	if err := LoginViaPeer(t.Context(), "lab", 0, show, workstation, workstation); err != nil {
		t.Fatal(err)
	}
	if err := <-result; err != nil {
		t.Fatal(err)
	}
	if strings.Contains(wire.String(), "local-test") || strings.Contains(wire.String(), "test-refresh") ||
		strings.Contains(wire.String(), p.form.Get("code_verifier")) {
		t.Fatal("peer disclosed host credentials or PKCE verifier")
	}
	return auth
}

func TestLoginViaPeer(t *testing.T) {
	s, p := newLoginFixture(t)
	// Use the real authorize origin with a fully synthetic provider transport.
	s.issuer = defaultIssuer
	p.discovery["issuer"] = defaultIssuer
	p.discovery["jwks_uri"] = defaultIssuer + "/keys"
	p.claims["iss"] = defaultIssuer
	first := peerAttempt(t, s, p, "issued")
	p.checkRegistration(t, first)
	again := peerAttempt(t, s, p, "")
	if again.Get("client_id") != "issued" || !again.Has("id_token_hint") || again.Get("state") == first.Get("state") ||
		again.Get("ext_agent_host_id") != first.Get("ext_agent_host_id") {
		t.Fatal("remote sign-in lost the selected registration or reused state")
	}
	if state, err := s.Status("lab"); err != nil || !state.Enabled {
		t.Fatal("host did not save the verified session")
	}
}

func TestLoginViaPeerRejectsUntrustedRedirects(t *testing.T) {
	c := newLoginCallback("127.0.0.1:18089", defaultIssuer)
	base := defaultIssuer + authorizePath
	query := "?state=unique&redirect_uri=" + url.QueryEscape(c.redirectURI())
	for _, bad := range []string{
		"https://auth.openai.com@other.invalid" + authorizePath + query,
		base + "/extra" + query, base + query + "#fragment", base + query + "&state=other",
		base + "?state=unique&redirect_uri=https://other.invalid",
		base + query + "&redirect_uri=https://other.invalid",
		strings.Replace(base+query, "unique", "", 1),
		strings.Replace(base+query, "18089", "18090", 1),
	} {
		if c.acceptAuthorization(bad) {
			t.Fatal("accepted invalid peer authorization")
		}
	}
}

func TestLoginPeerRejectsWrongStateAndMalformedInput(t *testing.T) {
	s, p := newLoginFixture(t)
	var bad bytes.Buffer
	out := json.NewEncoder(&bad)
	if err := out.Encode(peerRequest{Profile: "lab", Port: 18089}); err != nil {
		t.Fatal(err)
	}
	if err := out.Encode(peerCallback{State: "wrong", Code: "secret", ClientID: "issued"}); err != nil {
		t.Fatal(err)
	}
	for _, data := range []string{bad.String(), "secret", strings.Repeat(" ", maxPeerBytes) + bad.String()} {
		err := s.LoginPeer(t.Context(), strings.NewReader(data), io.Discard)
		if !errors.Is(err, errLoginPeer) || p.form != nil || strings.Contains(err.Error(), "secret") {
			t.Fatal("invalid peer input was exposed or exchanged")
		}
	}
}

// SPDX-License-Identifier: Apache-2.0

package session

import (
	"crypto/rand"
	"crypto/rsa"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"

	"github.com/go-jose/go-jose/v4"
	"github.com/go-jose/go-jose/v4/jwt"
	"golang.org/x/oauth2"
)

const loginTestIssuer = "https://login.invalid"

// The browser visits the real loopback listener. All provider requests,
// including discovery and verification, use this in-memory transport.
type loginProvider struct {
	signer    jose.Signer
	keys      jose.JSONWebKeySet
	discovery map[string]string
	claims    map[string]any
	scope     string
	refresh   string
	form      url.Values
	expired   bool
}

func newLoginFixture(t *testing.T) (*Store, *loginProvider) {
	t.Helper()
	key, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	signer, err := jose.NewSigner(jose.SigningKey{Algorithm: jose.RS256, Key: key}, nil)
	if err != nil {
		t.Fatal(err)
	}
	p := &loginProvider{
		signer: signer,
		keys:   jose.JSONWebKeySet{Keys: []jose.JSONWebKey{{Key: &key.PublicKey}}},
		discovery: map[string]string{
			"issuer": loginTestIssuer, "jwks_uri": loginTestIssuer + "/keys",
			"revocation_endpoint": loginTestIssuer + "/revoke",
		},
		claims: map[string]any{
			"iss": loginTestIssuer, "aud": "issued", "sub": "subscriber",
			"exp": time.Now().Add(time.Hour).Unix(),
		},
		scope:   "openid profile email offline_access resource.invoke " + planScope,
		refresh: "test-refresh",
	}
	s := New(t.TempDir())
	s.issuer = loginTestIssuer
	s.http.Transport = p
	return s, p
}

func (p *loginProvider) RoundTrip(req *http.Request) (*http.Response, error) {
	if req.Body != nil {
		defer func() { _ = req.Body.Close() }()
	}
	reply := httptest.NewRecorder()
	reply.Header().Set("Content-Type", "application/json")
	var body any
	issuer := p.discovery["issuer"]
	switch req.URL.String() {
	case issuer + "/.well-known/openid-configuration":
		body = p.discovery
	case issuer + "/keys":
		body = p.keys
	case issuer + "/api/accounts/oauth/token":
		if err := req.ParseForm(); err != nil {
			return nil, err
		}
		p.form = req.PostForm
		if p.expired {
			reply.WriteHeader(http.StatusBadRequest)
			body = map[string]string{"error": "invalid_grant"}
			break
		}
		token, err := jwt.Signed(p.signer).Claims(p.claims).Serialize()
		if err != nil {
			return nil, err
		}
		grant := map[string]any{
			"id_token": token, "expires_in": 3600, "token_type": "Bearer", "access_token": "local-test",
		}
		if p.scope != "" {
			grant["scope"] = p.scope
		}
		if p.refresh != "" {
			grant["refresh_token"] = p.refresh
		}
		body = grant
	default:
		return nil, errors.New("unexpected provider request")
	}
	if err := json.NewEncoder(reply).Encode(body); err != nil {
		return nil, err
	}
	return reply.Result(), nil
}

func loginPage(t *testing.T, address string, status int) *http.Response {
	t.Helper()
	target, err := url.Parse(address)
	if err != nil || target.Scheme != "http" || target.Hostname() != "127.0.0.1" {
		t.Fatal("expected a loopback URL")
	}
	client := http.Client{
		Timeout:       3 * time.Second,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	resp, err := client.Get(address)
	if err != nil {
		t.Fatal(err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != status || resp.Header.Get("Cache-Control") != "no-store" {
		t.Fatalf("unexpected loopback response %d", resp.StatusCode)
	}
	return resp
}

func (p *loginProvider) login(t *testing.T, s *Store, clientID string) (url.Values, error) {
	t.Helper()
	var auth url.Values
	p.form = nil
	err := s.Login(t.Context(), "lab", 0, func(start string) error {
		if strings.Contains(start, "?") {
			t.Fatal("terminal URL exposed authorization parameters")
		}
		page := loginPage(t, start, http.StatusFound)
		location, err := page.Location()
		if err != nil || location.Scheme+"://"+location.Host+location.Path != loginTestIssuer+"/api/accounts/authorize" {
			t.Fatal("wrong authorization endpoint")
		}
		auth = location.Query()
		p.claims["nonce"] = auth.Get("nonce")
		reply := url.Values{"code": {"one-time"}, "state": {auth.Get("state")}, "scope": {planScope}}
		if clientID != "" {
			reply.Set("client_id", clientID)
		}
		loginPage(t, auth.Get("redirect_uri")+"?"+reply.Encode(), http.StatusOK)
		return nil
	})
	return auth, err
}

func (p *loginProvider) checkRegistration(t *testing.T, auth url.Values) {
	t.Helper()
	for name, want := range map[string]string{
		"client_id": registrationClient, "agent_name_hint": "NOCA", "response_type": "code",
		"scope": p.scope, "resource": resource, "code_challenge_method": "S256",
		"code_challenge": oauth2.S256ChallengeFromVerifier(p.form.Get("code_verifier")),
	} {
		if auth.Get(name) != want {
			t.Errorf("incorrect authorization parameter %s", name)
		}
	}
	if !strings.HasPrefix(auth.Get("ext_agent_host_id"), "urn:uuid:") || !strings.HasSuffix(auth.Get("redirect_uri"), "/auth/callback") {
		t.Fatal("missing host or wrong redirect URI")
	}
	if p.form.Get("client_id") != "issued" || p.form.Get("code") != "one-time" ||
		p.form.Get("redirect_uri") != auth.Get("redirect_uri") || p.form.Get("resource") != resource || p.form.Has("client_secret") {
		t.Fatal("incorrect authorization code exchange")
	}
}

func TestLoginRegistrationAndReturn(t *testing.T) {
	s, p := newLoginFixture(t)
	auth, err := p.login(t, s, "issued")
	if err != nil {
		t.Fatal(err)
	}
	p.checkRegistration(t, auth)
	again, err := p.login(t, s, "")
	if err != nil || again.Get("client_id") != "issued" || again.Has("agent_name_hint") || !again.Has("id_token_hint") {
		t.Fatalf("returning sign-in failed: %v", err)
	}
	if again.Get("ext_agent_host_id") != auth.Get("ext_agent_host_id") || again.Has("prompt") {
		t.Fatal("returning sign-in changed hosts or forced consent")
	}
	for _, key := range []string{"state", "nonce", "code_challenge"} {
		if auth.Get(key) == "" || auth.Get(key) == again.Get(key) {
			t.Error("missing or reused", key)
		}
	}
}

func TestLoginPendingRegistrationAndConsent(t *testing.T) {
	s, p := newLoginFixture(t)
	p.expired = true
	if _, err := p.login(t, s, "issued"); !errors.Is(err, ErrLoginRequired) {
		t.Fatal("expired authorization code should require fresh sign-in")
	}
	p.expired = false
	p.scope = "openid email"
	p.refresh = ""
	auth, err := p.login(t, s, "")
	if !errors.Is(err, ErrPlanDisabled) || auth.Get("client_id") != "issued" {
		t.Fatalf("expected identity-only sign-in using pending registration: %v", err)
	}
	if _, err := s.AccessToken(t.Context(), "lab"); !errors.Is(err, ErrPlanDisabled) {
		t.Fatal("identity-only sign-in granted plan access")
	}
	p.scope = "resource.invoke " + planScope
	auth, err = p.login(t, s, "")
	if err != nil || auth.Get("prompt") != "consent" {
		t.Fatalf("re-consent failed: %v", err)
	}
}

func TestLoginRejectsIncompleteGrant(t *testing.T) {
	s, p := newLoginFixture(t)
	fullScope, refresh := p.scope, p.refresh
	p.refresh = ""
	if _, err := p.login(t, s, "issued"); !errors.Is(err, errTokenInvalid) {
		t.Fatalf("expected an incomplete first grant to fail, got %v", err)
	}
	pending, err := s.load("lab")
	if err != nil || pending.ClientID != "issued" || pending.Subject != "" || pending.AccessToken != "" {
		t.Fatal("incomplete grant should retain only the pending registration")
	}
	p.refresh = refresh
	if _, err := p.login(t, s, ""); err != nil {
		t.Fatal(err)
	}
	active, err := s.load("lab")
	if err != nil {
		t.Fatal(err)
	}
	for _, grant := range []struct{ scope, refresh string }{
		{"", refresh}, {"  ", refresh}, {fullScope, ""}, {fullScope, " "},
	} {
		p.scope, p.refresh = grant.scope, grant.refresh
		if _, err := p.login(t, s, ""); !errors.Is(err, errTokenInvalid) {
			t.Fatalf("expected incomplete reauthorization to fail, got %v", err)
		}
		record, err := s.load("lab")
		if err != nil || record.Generation != active.Generation {
			t.Fatal("incomplete reauthorization replaced a working grant")
		}
	}
}

func TestLoginPreservesSelectedProfile(t *testing.T) {
	s, p := newLoginFixture(t)
	for _, invalid := range []string{"", registrationClient} {
		if _, err := p.login(t, s, invalid); err == nil || p.form != nil {
			t.Fatal("accepted an incomplete registration")
		}
	}
	if _, err := p.login(t, s, "issued"); err != nil {
		t.Fatal(err)
	}
	if _, err := p.login(t, s, "other"); err == nil || p.form != nil {
		t.Fatal("exchanged a code for another registration")
	}
	p.claims["sub"] = "different"
	if _, err := p.login(t, s, "issued"); !errors.Is(err, errProfileChanged) {
		t.Fatal("accepted a changed subject")
	}
	record, err := s.load("lab")
	if err != nil || record.Subject != "subscriber" || !record.enabled() {
		t.Fatal("lost active profile after a failed sign-in")
	}
}

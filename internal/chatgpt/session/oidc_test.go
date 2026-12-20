// SPDX-License-Identifier: Apache-2.0

package session

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/go-jose/go-jose/v4/jwt"
)

func TestLoginRejectsUnverifiedClaims(t *testing.T) {
	s, p := newLoginFixture(t)
	p.claims["nonce"] = "valid"
	for key, invalid := range map[string]any{
		"nonce": "wrong", "aud": "someone-else", "iss": "untrusted", "exp": 1, "sub": "", "azp": "other",
	} {
		t.Run(key, func(t *testing.T) {
			claims := map[string]any{key: invalid}
			token, err := jwt.Signed(p.signer).Claims(p.claims).Claims(claims).Serialize()
			if err != nil {
				t.Fatal(err)
			}
			_, err = s.verifyIdentity(t.Context(), token, "issued", "valid")
			if err == nil || strings.Contains(err.Error(), token) {
				t.Fatalf("expected rejected %s without ticket details", key)
			}
			if (key == "exp" || key == "sub") && err.Error() != "invalid ChatGPT ID token" {
				t.Errorf("unexpected diagnostic for invalid %s", key)
			}
		})
	}
	_, other := newLoginFixture(t)
	token, err := jwt.Signed(other.signer).Claims(p.claims).Serialize()
	if err != nil {
		t.Fatal(err)
	}
	if _, err := s.verifyIdentity(t.Context(), token, "issued", "valid"); err == nil {
		t.Fatal("accepted a signature from a different issuer key")
	}
}

type unavailableEndpoint struct {
	http.RoundTripper
	path   string
	cancel context.CancelFunc
}

func (u unavailableEndpoint) RoundTrip(req *http.Request) (*http.Response, error) {
	if req.URL.Path != u.path {
		return u.RoundTripper.RoundTrip(req)
	}
	if u.cancel != nil {
		u.cancel()
		return nil, context.Canceled
	}
	w := httptest.NewRecorder()
	http.Error(w, "private provider details", http.StatusServiceUnavailable)
	return w.Result(), nil
}

func TestIdentityVerificationUnavailable(t *testing.T) {
	s, p := newLoginFixture(t)
	token, err := jwt.Signed(p.signer).Claims(p.claims).Serialize()
	if err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{"/.well-known/openid-configuration", "/keys"} {
		t.Run(path, func(t *testing.T) {
			s.http.Transport = unavailableEndpoint{RoundTripper: p, path: path}
			want := ErrUnavailable.Error()
			if path == "/keys" {
				want = "could not verify ChatGPT ID token"
			}
			if sub, err := s.verifyIdentity(t.Context(), token, "issued", ""); sub != "" || err == nil || err.Error() != want {
				t.Error("unexpected diagnostic for unavailable endpoint")
			}
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			s.http.Transport = unavailableEndpoint{RoundTripper: p, path: path, cancel: cancel}
			if sub, err := s.verifyIdentity(ctx, token, "issued", ""); sub != "" || !errors.Is(err, context.Canceled) {
				t.Error("verification lost cancellation")
			}
		})
	}
}

func TestLoginRestrictsDiscoveryOrigins(t *testing.T) {
	s, p := newLoginFixture(t)
	for _, endpoint := range []string{
		"https://other.invalid/keys", loginTestIssuer + ".invalid/keys", "https://login.invalid@other.invalid/keys",
	} {
		p.discovery["revocation_endpoint"] = endpoint
		if _, err := s.revocationURL(t.Context()); err == nil {
			t.Fatal("accepted revocation at another origin")
		}
	}
	p.discovery["jwks_uri"] = "https://other.invalid/keys"
	if _, err := s.verifyIdentity(t.Context(), "fixture", "issued", "nonce"); err != ErrUnavailable {
		t.Fatal("used a key endpoint outside the issuer")
	}
}

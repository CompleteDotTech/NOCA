// SPDX-License-Identifier: Apache-2.0

package session

import (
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

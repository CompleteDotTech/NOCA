// SPDX-License-Identifier: Apache-2.0

package session

import (
	"context"
	"crypto/subtle"
	"errors"
	"net/url"
	"strings"

	"github.com/coreos/go-oidc/v3/oidc"
)

type issuerEndpoints struct {
	Keys   string `json:"jwks_uri"`
	Revoke string `json:"revocation_endpoint"`
}

func (s *Store) discovery(ctx context.Context) (*oidc.Provider, issuerEndpoints, error) {
	provider, err := oidc.NewProvider(oidc.ClientContext(ctx, s.http), s.issuer)
	var endpoints issuerEndpoints
	if err != nil || provider.Claims(&endpoints) != nil {
		// Provider errors can include an entire upstream response.
		return nil, endpoints, ErrUnavailable
	}
	return provider, endpoints, nil
}

func (s *Store) issuerURL(raw string) bool {
	u, err := url.Parse(raw)
	return err == nil && u.User == nil && u.Scheme+"://"+u.Host == s.issuer &&
		u.Path != "" && u.RawQuery == "" && u.Fragment == ""
}

func (s *Store) revocationURL(ctx context.Context) (string, error) {
	_, endpoints, err := s.discovery(ctx)
	if err != nil || !s.issuerURL(endpoints.Revoke) {
		return "", ErrUnavailable
	}
	return endpoints.Revoke, nil
}

func (s *Store) verifyIdentity(ctx context.Context, rawToken, clientID, nonce string) (string, error) {
	provider, endpoints, err := s.discovery(ctx)
	if ctx.Err() != nil {
		return "", ctx.Err()
	}
	if err != nil || !s.issuerURL(endpoints.Keys) {
		return "", ErrUnavailable
	}
	verifier := provider.Verifier(&oidc.Config{
		ClientID: clientID, SupportedSigningAlgs: []string{oidc.RS256}, Now: s.now,
	})
	token, err := verifier.Verify(ctx, rawToken)
	if ctx.Err() != nil {
		return "", ctx.Err()
	}
	// The verifier also reports key fetch failures here. Its opaque errors
	// can include the provider response and do not establish an invalid grant.
	var expired *oidc.TokenExpiredError
	if err != nil && !errors.As(err, &expired) {
		return "", errors.New("could not verify ChatGPT ID token")
	}
	if err != nil || strings.TrimSpace(token.Subject) == "" {
		return "", errors.New("invalid ChatGPT ID token")
	}
	// Only interactive sign-in issues a fresh nonce. Refresh is bound to
	// the saved registration and must retain the verified subject.
	if nonce != "" && subtle.ConstantTimeCompare([]byte(token.Nonce), []byte(nonce)) != 1 {
		return "", errors.New("ChatGPT sign-in nonce mismatch")
	}
	var claims struct {
		AuthorizedParty string `json:"azp"`
	}
	if token.Claims(&claims) != nil || (claims.AuthorizedParty != "" || len(token.Audience) > 1) && claims.AuthorizedParty != clientID {
		return "", errors.New("invalid ChatGPT ID token audience")
	}
	return token.Subject, nil
}

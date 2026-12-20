// SPDX-License-Identifier: Apache-2.0

package session

import (
	"context"
	"net/http"
	"net/url"
	"strings"
	"time"
)

// Logout keeps the host ID and verified registration, clearing the selected
// profile's credentials even if remote revocation could not be confirmed.
func (s *Store) Logout(ctx context.Context, profile string) error {
	return s.lockedProfile(ctx, profile, func(p *profileRecord) error {
		var result error
		if p.RefreshToken != "" && !s.revoke(ctx, p) {
			result = ErrRevocationUnconfirmed
		}
		p.tokenSet = tokenSet{}
		if err := s.save(profile, p); err != nil {
			return err
		}
		return result
	})
}

func (s *Store) revoke(ctx context.Context, p *profileRecord) bool {
	ctx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	form := url.Values{
		"token":           {p.RefreshToken},
		"token_type_hint": {"refresh_token"},
		"client_id":       {p.ClientID},
	}
	endpoint, err := s.revocationURL(ctx)
	if err != nil {
		return false
	}
	for attempt := 0; attempt < 3; attempt++ {
		if attempt > 0 {
			select {
			case <-ctx.Done():
				return false
			case <-time.After(time.Duration(attempt) * 200 * time.Millisecond):
			}
		}
		req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, strings.NewReader(form.Encode()))
		if err != nil {
			return false
		}
		req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
		resp, err := s.http.Do(req)
		if err != nil {
			continue
		}
		_ = resp.Body.Close()
		if resp.StatusCode < 500 {
			return resp.StatusCode == http.StatusOK
		}
	}
	return false
}

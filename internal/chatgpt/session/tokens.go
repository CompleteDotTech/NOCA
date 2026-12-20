// SPDX-License-Identifier: Apache-2.0

package session

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptrace"
	"net/url"
	"strconv"
	"strings"
	"sync/atomic"
	"time"

	"github.com/NVIDIA/NOCA/internal/credentials"
)

const refreshLeadSeconds = 60

var (
	errTokenRejected  = errors.New("ChatGPT rejected the token request")
	errClientRejected = fmt.Errorf("ChatGPT rejected the registered client (invalid_client). Check the OAuth client configuration, then %w", ErrLoginRequired)
	errTokenInvalid   = fmt.Errorf("invalid ChatGPT token response, %w", ErrLoginRequired)
	errTokenUncertain = fmt.Errorf("ChatGPT token exchange interrupted, %w", ErrLoginRequired)
)

type tokenResponse struct {
	AccessToken  string          `json:"access_token"`
	RefreshToken string          `json:"refresh_token"`
	IDToken      string          `json:"id_token"`
	TokenType    string          `json:"token_type"`
	Scope        *string         `json:"scope"`
	ExpiresIn    int64           `json:"expires_in"`
	Earliest     json.RawMessage `json:"earliest_refresh_at"`
}

// A sign-in uses only the diagnostic. A refresh also needs to know what
// happened to the old grant, even when several errors require a new sign-in.
type exchangeFailure struct {
	outcome refreshOutcome
	err     error
}

type refreshOutcome uint8

const (
	refreshUncertain refreshOutcome = iota // Keep the durable interruption marker.
	refreshUnconsumed
	refreshGrantRejected
	refreshClientRejected
)

func (s *Store) tokenURL() string { return s.issuer + "/api/accounts/oauth/token" }

// Both grants require the OAuth resource parameter, including on refresh.
// A single form POST avoids automatic retries of a rotating refresh token.
func (s *Store) exchange(ctx context.Context, clientID string, form url.Values) (tokenResponse, *exchangeFailure) {
	form.Set("client_id", clientID)
	form.Set("resource", resource)
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, s.tokenURL(), strings.NewReader(form.Encode()))
	if err != nil {
		return tokenResponse{}, &exchangeFailure{refreshUnconsumed, errTokenRejected}
	}
	// Failures before sending headers (for example DNS or TLS errors) leave
	// the refresh token usable. After sending, the server may have rotated it.
	var sent atomic.Bool
	trace := &httptrace.ClientTrace{WroteHeaders: func() { sent.Store(true) }}
	req = req.WithContext(httptrace.WithClientTrace(ctx, trace))
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	resp, err := s.http.Do(req)
	if err != nil {
		if !sent.Load() {
			return tokenResponse{}, &exchangeFailure{refreshUnconsumed, ErrUnavailable}
		}
		return tokenResponse{}, &exchangeFailure{refreshUncertain, errTokenUncertain}
	}
	defer func() { _ = resp.Body.Close() }()
	// A gateway may lose a replacement grant. An unexpected 2xx can
	// likewise mean rotation succeeded without a usable token response.
	if resp.StatusCode == http.StatusBadGateway || resp.StatusCode == http.StatusGatewayTimeout ||
		(resp.StatusCode > http.StatusOK && resp.StatusCode < http.StatusMultipleChoices) {
		return tokenResponse{}, &exchangeFailure{refreshUncertain, errTokenUncertain}
	}
	if resp.StatusCode >= 500 || resp.StatusCode == http.StatusTooManyRequests {
		return tokenResponse{}, &exchangeFailure{refreshUnconsumed, ErrUnavailable}
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, credentials.MaxBytes+1))
	if err != nil || len(body) > credentials.MaxBytes {
		return tokenResponse{}, &exchangeFailure{refreshUncertain, errTokenUncertain}
	}
	if resp.StatusCode != http.StatusOK {
		return tokenResponse{}, tokenFailure(body)
	}
	var result tokenResponse
	if json.Unmarshal(body, &result) != nil || !strings.EqualFold(result.TokenType, "Bearer") ||
		result.AccessToken == "" || strings.ContainsAny(result.AccessToken, " \r\n\t") ||
		result.ExpiresIn <= 0 {
		return tokenResponse{}, &exchangeFailure{refreshUncertain, errTokenInvalid}
	}
	return result, nil
}

func tokenFailure(body []byte) *exchangeFailure {
	var rejection struct {
		Error string `json:"error"`
	}
	if json.Unmarshal(body, &rejection) != nil {
		return &exchangeFailure{refreshUnconsumed, errTokenRejected}
	}
	switch rejection.Error {
	case "invalid_client":
		return &exchangeFailure{refreshClientRejected, errClientRejected}
	case "invalid_scope", "unauthorized_client", "unsupported_grant_type":
		err := fmt.Errorf("ChatGPT rejected the OAuth request (%s). Check the OAuth client configuration, then %w", rejection.Error, ErrLoginRequired)
		return &exchangeFailure{refreshClientRejected, err}
	case "invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
		"refresh_token_invalidated", "refresh_token_reused":
		return &exchangeFailure{refreshGrantRejected, ErrLoginRequired}
	case "temporarily_unavailable", "server_error":
		return &exchangeFailure{refreshUnconsumed, ErrUnavailable}
	default:
		return &exchangeFailure{refreshUnconsumed, errTokenRejected}
	}
}

func earliestRefresh(raw json.RawMessage) (int64, error) {
	if len(raw) == 0 || string(raw) == "null" {
		return 0, nil
	}
	var t time.Time
	if json.Unmarshal(raw, &t) == nil {
		// The profile stores whole seconds. Never open the window early.
		if t.Nanosecond() != 0 {
			return t.Unix() + 1, nil
		}
		return t.Unix(), nil
	}
	n, err := strconv.ParseInt(strings.Trim(string(raw), `"`), 10, 64)
	if err != nil || n < 0 {
		return 0, errTokenInvalid
	}
	return n, nil
}

// A refresh may omit the scope and ID token when they remain unchanged.
// An authorization code exchange always starts with an empty token set.
func (s *Store) credentials(ctx context.Context, p *profileRecord, data tokenResponse, nonce string) error {
	// Discovery and key retrieval can take time out of the access token's lifetime.
	expiresAt := s.now().Unix() + data.ExpiresIn
	if data.IDToken != "" {
		sub, err := s.verifyIdentity(ctx, data.IDToken, p.ClientID, nonce)
		if err != nil {
			return err
		}
		if sub == "" || p.Subject != "" && p.Subject != sub {
			return errProfileChanged
		}
		p.Subject, p.IDToken = sub, data.IDToken
	}
	if data.Scope != nil {
		p.Scopes = strings.Fields(*data.Scope)
	}
	earliest, err := earliestRefresh(data.Earliest)
	if err != nil {
		return err
	}
	// Give a short-lived replacement at least half its lifetime before
	// another caller can refresh it, even when the provider sets no window.
	if data.ExpiresIn < 2*refreshLeadSeconds {
		earliest = max(earliest, expiresAt-data.ExpiresIn/2)
	}
	p.AccessToken, p.RefreshToken = data.AccessToken, data.RefreshToken
	p.ExpiresAt, p.RefreshAfter = expiresAt, earliest
	p.Refreshing = false
	return nil
}

func (s *Store) authorize(ctx context.Context, profile string, before profileRecord, code, redirectURI, verifier, nonce string) error {
	return s.lockedProfile(ctx, profile, func(p *profileRecord) error {
		if p.ID != before.ID || p.Generation != before.Generation || p.ClientID != before.ClientID {
			return errProfileChanged
		}
		data, failure := s.exchange(ctx, p.ClientID, url.Values{
			"grant_type":    {"authorization_code"},
			"code":          {code},
			"redirect_uri":  {redirectURI},
			"code_verifier": {verifier},
		})
		if failure != nil {
			return failure.err
		}
		if data.IDToken == "" || nonce == "" {
			return errTokenInvalid
		}
		if err := validateGrant(data); err != nil {
			return err
		}
		p.tokenSet = tokenSet{}
		if err := s.credentials(ctx, p, data, nonce); err != nil {
			return err
		}
		// Discovery can outlast a short grant. Preserve the prior profile
		// if the new access token has expired and cannot be renewed.
		if strings.TrimSpace(p.RefreshToken) == "" && p.ExpiresAt <= s.now().Unix() {
			return errTokenInvalid
		}
		return s.commitGrant(profile, p)
	})
}

func (s *Store) commitGrant(profile string, p *profileRecord) error {
	if err := s.save(profile, p); err != nil {
		return err
	}
	if !p.enabled() {
		return ErrPlanDisabled
	}
	return nil
}

func (s *Store) AccessToken(ctx context.Context, profile string) (string, error) {
	return s.accessToken(ctx, profile, "")
}

// AccessTokenFor binds a running invocation to the registration selected
// before it started, even if someone replaces a profile under the same label.
func (s *Store) AccessTokenFor(ctx context.Context, profile, id string) (string, error) {
	if id == "" {
		return "", errProfileChanged
	}
	return s.accessToken(ctx, profile, id)
}

func (p *profileRecord) checkGrant(id string) error {
	if id != "" && p.ID != id {
		return errProfileChanged
	}
	if p.Subject == "" || p.AccessToken == "" || p.Refreshing {
		return ErrLoginRequired
	}
	if !p.enabled() {
		return ErrPlanDisabled
	}
	return nil
}

func (s *Store) accessToken(ctx context.Context, profile, id string) (string, error) {
	var access string
	err := s.lockedProfile(ctx, profile, func(p *profileRecord) error {
		if err := p.checkGrant(id); err != nil {
			return err
		}
		now := s.now().Unix()
		if p.ExpiresAt <= now+refreshLeadSeconds && now >= p.RefreshAfter && p.RefreshToken != "" {
			if err := s.refresh(ctx, profile, p); err != nil {
				return err
			}
		}
		if p.ExpiresAt <= s.now().Unix() {
			// The refresh window may not have opened yet, or a short-lived
			// token may already have expired during identity verification.
			if p.RefreshToken != "" {
				return ErrUnavailable
			}
			return ErrLoginRequired
		}
		access = p.AccessToken
		return nil
	})
	return access, err
}

func (s *Store) refresh(ctx context.Context, profile string, p *profileRecord) error {
	// If the process dies after the provider rotates the refresh token but
	// before the replacement is durable, another process must not replay it.
	p.Refreshing = true
	if err := s.save(profile, p); err != nil {
		return err
	}
	data, failure := s.exchange(ctx, p.ClientID, url.Values{
		"grant_type":    {"refresh_token"},
		"refresh_token": {p.RefreshToken},
	})
	if failure != nil {
		return s.refreshFailure(profile, p, failure)
	}
	if strings.TrimSpace(data.RefreshToken) == "" {
		return errTokenInvalid
	}
	if err := s.credentials(ctx, p, data, ""); err != nil {
		// Even a transient discovery failure occurs after rotation. The
		// interrupted marker prevents replay, so prompt for sign-in now.
		if errors.Is(err, ErrLoginRequired) {
			return err
		}
		return errTokenUncertain
	}
	err := s.commitGrant(profile, p)
	if err != nil && !errors.Is(err, ErrPlanDisabled) {
		return fmt.Errorf("%w (%w)", errTokenUncertain, err)
	}
	return err
}

func (s *Store) refreshFailure(profile string, p *profileRecord, failure *exchangeFailure) error {
	switch failure.outcome {
	case refreshGrantRejected:
		p.tokenSet = tokenSet{}
	case refreshClientRejected:
		// Require sign-in but retain the refresh token for explicit logout.
		p.AccessToken = ""
		p.Refreshing = false
	case refreshUnconsumed:
		// A definite rejection has not consumed the refresh token.
		p.Refreshing = false
	default:
		return failure.err
	}
	if err := s.save(profile, p); err != nil {
		return err
	}
	return failure.err
}

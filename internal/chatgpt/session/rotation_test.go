// SPDX-License-Identifier: Apache-2.0

package session

import (
	"errors"
	"fmt"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestRefreshStateWithWrappedDiagnostics(t *testing.T) {
	for _, tc := range []struct {
		name            string
		outcome         refreshOutcome
		cause           error
		access, refresh string
		interrupted     bool
	}{
		{"invalid grant", refreshGrantRejected, ErrLoginRequired, "", "", false},
		{"invalid client", refreshClientRejected, errClientRejected, "", "old-refresh", false},
		{"temporary failure", refreshUnconsumed, ErrUnavailable, "old-access", "old-refresh", false},
		{"lost response", refreshUncertain, errTokenUncertain, "old-access", "old-refresh", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := New(t.TempDir())
			savedGrant(t, s, "lab")
			diagnostic := fmt.Errorf("token exchange: %w", tc.cause)
			err := s.lockedProfile(t.Context(), "lab", func(p *profileRecord) error {
				p.Refreshing = true
				if err := s.save("lab", p); err != nil {
					return err
				}
				return s.refreshFailure("lab", p, &exchangeFailure{tc.outcome, diagnostic})
			})
			if !errors.Is(err, diagnostic) {
				t.Fatalf("lost diagnostic: %v", err)
			}
			p, err := s.load("lab")
			if err != nil || p.AccessToken != tc.access || p.RefreshToken != tc.refresh || p.Refreshing != tc.interrupted {
				t.Fatalf("unexpected persisted state: %v", err)
			}
		})
	}
}

func TestAmbiguousResponseStopsRotation(t *testing.T) {
	for _, tc := range []struct {
		status int
		body   string
	}{
		{http.StatusCreated, rotatedJSON},
		{http.StatusNoContent, ""},
		{http.StatusRequestTimeout, ""},
		{http.StatusInternalServerError, ""},
		{http.StatusBadGateway, ""},
		{http.StatusServiceUnavailable, ""},
		{http.StatusGatewayTimeout, ""},
	} {
		t.Run(http.StatusText(tc.status), func(t *testing.T) {
			var calls atomic.Int32
			s, _ := tokenFixture(t, func(w http.ResponseWriter, _ *http.Request) {
				calls.Add(1)
				w.WriteHeader(tc.status)
				_, _ = w.Write([]byte(tc.body))
			})
			if _, err := s.AccessToken(t.Context(), "lab"); !errors.Is(err, errTokenUncertain) {
				t.Errorf("expected uncertain rotation, got %v", err)
			}
			other := New(s.root)
			other.issuer = s.issuer
			if p, err := other.load("lab"); err != nil || !p.Refreshing {
				t.Errorf("lost interrupted rotation marker: %v", err)
			}
			if _, err := other.AccessToken(t.Context(), "lab"); !errors.Is(err, ErrLoginRequired) || calls.Load() != 1 {
				t.Fatalf("expected one exchange and a new sign-in, got %d exchanges and %v", calls.Load(), err)
			}
		})
	}
}

func TestUnavailableRotationCanRecover(t *testing.T) {
	var calls atomic.Int32
	s, _ := tokenFixture(t, func(w http.ResponseWriter, _ *http.Request) {
		if calls.Add(1) == 1 {
			w.WriteHeader(http.StatusTooManyRequests)
			return
		}
		_, _ = w.Write([]byte(rotatedJSON))
	})
	if _, err := s.AccessToken(t.Context(), "lab"); !errors.Is(err, ErrUnavailable) || calls.Load() != 1 {
		t.Fatalf("expected one temporary rejection, got %v and %d exchanges", err, calls.Load())
	}
	if token, err := s.AccessToken(t.Context(), "lab"); err != nil || token != "new-access" || calls.Load() != 2 {
		t.Fatalf("expected recovery on the next request, got %v and %d exchanges", err, calls.Load())
	}
}

func TestRejectedClientRequiresLoginAndAllowsLogout(t *testing.T) {
	for _, code := range []string{"invalid_client", "invalid_scope", "unauthorized_client", "unsupported_grant_type"} {
		t.Run(code, func(t *testing.T) { assertRejectedClient(t, code) })
	}
}

func assertRejectedClient(t *testing.T, code string) {
	t.Helper()
	var exchanges, revocations atomic.Int32
	s, _ := tokenFixture(t, func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/accounts/oauth/token":
			exchanges.Add(1)
			w.WriteHeader(http.StatusBadRequest)
			_, _ = fmt.Fprintf(w, `{"error":%q,"error_description":"private"}`, code)
		case "/.well-known/openid-configuration":
			_, _ = fmt.Fprintf(w, `{"issuer":"http://%[1]s","revocation_endpoint":"http://%[1]s/revoke"}`, r.Host)
		case "/revoke":
			if r.FormValue("token") != "old-refresh" {
				t.Error("wrong token for logout")
			}
			revocations.Add(1)
		default:
			t.Error("unexpected endpoint")
			http.NotFound(w, r)
		}
	})
	_, err := s.AccessToken(t.Context(), "lab")
	if !errors.Is(err, ErrLoginRequired) || !strings.Contains(err.Error(), "client configuration") ||
		!strings.Contains(err.Error(), code) || strings.Contains(err.Error(), "private") {
		t.Errorf("expected a client configuration diagnostic, got %v", err)
	}
	if status, err := s.Status(t.Context(), "lab"); err != nil || status.Connected || status.Enabled {
		t.Errorf("expected a disconnected profile, got %v and %v", status, err)
	}
	if _, err := s.AccessToken(t.Context(), "lab"); !errors.Is(err, ErrLoginRequired) || exchanges.Load() != 1 {
		t.Fatalf("expected sign-in without another exchange, got %v and %d exchanges", err, exchanges.Load())
	}
	if err := s.Logout(t.Context(), "lab"); err != nil || revocations.Load() != 1 {
		t.Fatalf("expected one revocation, got %v and %d revocations", err, revocations.Load())
	}
}

func TestConcurrentAccessReusesShortRotation(t *testing.T) {
	var calls atomic.Int32
	s, p := tokenFixture(t, func(w http.ResponseWriter, _ *http.Request) {
		calls.Add(1)
		_, _ = fmt.Fprint(w, `{"access_token":"new-access","refresh_token":"replacement","token_type":"Bearer","expires_in":60}`)
	})
	assertConcurrentAccess(t, s, p.ID)
	if calls.Load() != 1 {
		t.Fatalf("expected one exchange for both callers, got %d", calls.Load())
	}
}

func TestFractionalRefreshWindowOverridesLocalLeadTime(t *testing.T) {
	var calls atomic.Int32
	now := time.Now().UTC().Truncate(time.Second)
	window := now.Add(45*time.Second + 500*time.Millisecond)
	s, _ := tokenFixture(t, func(w http.ResponseWriter, _ *http.Request) {
		calls.Add(1)
		_, _ = fmt.Fprintf(w, `{"access_token":"new-access","refresh_token":"replacement","token_type":"Bearer","expires_in":60,"earliest_refresh_at":%q}`, window.Format(time.RFC3339Nano))
	})
	s.now = func() time.Time { return now }
	if _, err := s.AccessToken(t.Context(), "lab"); err != nil {
		t.Fatal(err)
	}
	now = window.Truncate(time.Second)
	if _, err := s.AccessToken(t.Context(), "lab"); err != nil || calls.Load() != 1 {
		t.Fatalf("refreshed before the fractional boundary, got %d exchanges and %v", calls.Load(), err)
	}
	now = now.Add(time.Second)
	if _, err := s.AccessToken(t.Context(), "lab"); err != nil || calls.Load() != 2 {
		t.Fatalf("expected refresh in the first full second, got %d exchanges and %v", calls.Load(), err)
	}
}

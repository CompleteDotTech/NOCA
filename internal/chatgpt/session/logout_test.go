// SPDX-License-Identifier: Apache-2.0

package session

import (
	"errors"
	"fmt"
	"net/http"
	"sync/atomic"
	"testing"
)

func TestLogoutAfterInterruptedRotation(t *testing.T) {
	var calls atomic.Int32
	s, p := revocationFixture(t, http.StatusOK, &calls)
	p.Refreshing = true
	if err := s.save("lab", &p); err != nil {
		t.Fatal(err)
	}
	if err := s.Logout(t.Context(), "lab"); !errors.Is(err, ErrRevocationUnconfirmed) || calls.Load() != 2 {
		t.Fatalf("revocation of the previous token cannot confirm logout of its replacement: %v", err)
	}
	after, err := s.load("lab")
	if err != nil || after.Refreshing || after.AccessToken != "" || after.RefreshToken != "" || after.IDToken != "" {
		t.Fatalf("logout did not clear interrupted credentials: %v", err)
	}
}

func TestLogoutWithoutRefreshToken(t *testing.T) {
	s, p := tokenFixture(t, func(w http.ResponseWriter, r *http.Request) {
		t.Error("unexpected revocation request without a refresh token")
	})
	p.RefreshToken = ""
	if err := s.save("lab", &p); err != nil {
		t.Fatal(err)
	}
	if err := s.Logout(t.Context(), "lab"); !errors.Is(err, ErrRevocationUnconfirmed) {
		t.Fatalf("missing warning for access-only grant: %v", err)
	}
	if err := s.Logout(t.Context(), "lab"); err != nil {
		t.Fatalf("repeated local logout failed: %v", err)
	}
}

func TestLogoutRetriesDiscovery(t *testing.T) {
	var discoveries, revocations atomic.Int32
	s, _ := tokenFixture(t, func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/.well-known/openid-configuration":
			if discoveries.Add(1) == 1 {
				w.WriteHeader(http.StatusServiceUnavailable)
				return
			}
			_, _ = fmt.Fprintf(w, `{"issuer":"http://%[1]s","revocation_endpoint":"http://%[1]s/revoke"}`, r.Host)
		case "/revoke":
			revocations.Add(1)
		default:
			t.Error("unexpected endpoint")
		}
	})
	if err := s.Logout(t.Context(), "lab"); err != nil || discoveries.Load() != 2 || revocations.Load() != 1 {
		t.Fatalf("discovery did not recover before logout: %v", err)
	}
}

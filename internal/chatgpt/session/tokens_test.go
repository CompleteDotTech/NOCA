// SPDX-License-Identifier: Apache-2.0

package session

import (
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func tokenFixture(t *testing.T, handler http.HandlerFunc) (*Store, profileRecord) {
	t.Helper()
	server := httptest.NewServer(handler)
	t.Cleanup(server.Close)
	s := New(t.TempDir())
	s.issuer = server.URL
	return s, savedGrant(t, s, "lab")
}

const rotatedJSON = `{"access_token":"new-access","refresh_token":"new-refresh","token_type":"Bearer","expires_in":3600,"earliest_refresh_at":1800000000}`

func TestConcurrentRefreshPersistsOneReplacement(t *testing.T) {
	var calls atomic.Int32
	s, first := tokenFixture(t, func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.Method != "POST" || r.URL.Path != "/api/accounts/oauth/token" || r.Header.Get("Authorization") != "" {
			t.Error("unexpected token endpoint or credentials")
		}
		if r.FormValue("client_id") != "client-lab" || r.FormValue("grant_type") != "refresh_token" ||
			r.FormValue("refresh_token") != "old-refresh" || r.FormValue("resource") != resource || len(r.PostForm) != 4 {
			t.Error("wrong refresh grant")
		}
		_, _ = w.Write([]byte(rotatedJSON))
	})
	assertConcurrentAccess(t, s, first.ID)
	p, err := s.load("lab")
	if err != nil || calls.Load() != 1 || p.RefreshToken != "new-refresh" || p.Refreshing || p.RefreshAfter != 1800000000 {
		t.Errorf("token rotation failed: %v, requests %d", err, calls.Load())
	}
	if !p.enabled() || p.IDToken != first.IDToken || p.Subject != first.Subject {
		t.Error("refresh without optional fields lost identity or grant")
	}
}

func assertConcurrentAccess(t *testing.T, s *Store, id string) {
	t.Helper()
	other := New(s.root)
	other.issuer = s.issuer
	done := make(chan error, 2)
	for _, store := range []*Store{s, other} {
		go func() {
			token, err := store.AccessTokenFor(t.Context(), "lab", id)
			if err == nil && token != "new-access" {
				err = errors.New("wrong access token")
			}
			done <- err
		}()
	}
	for range 2 {
		if err := <-done; err != nil {
			t.Error(err)
		}
	}
}

func TestRefreshFailures(t *testing.T) {
	for _, tc := range []struct {
		status  int
		body    string
		want    error
		cleared bool
	}{
		{400, `{"error":"invalid_grant","error_description":"private"}`, ErrLoginRequired, true},
		{400, `{"error":"refresh_token_reused"}`, ErrLoginRequired, true},
		{400, `{"error":"invalid_client","error_description":"private"}`, errTokenRejected, false},
		{503, "private", ErrUnavailable, false},
		{200, `{"access_token":"new","refresh_token":"new-r","token_type":"bearer","expires_in":3600,"scope":"openid profile"}`, ErrPlanDisabled, false},
	} {
		t.Run(fmt.Sprint(tc.status), func(t *testing.T) {
			s, _ := tokenFixture(t, func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(tc.status)
				_, _ = w.Write([]byte(tc.body))
			})
			token, err := s.AccessToken(t.Context(), "lab")
			if token != "" || !errors.Is(err, tc.want) || strings.Contains(err.Error(), "private") {
				t.Fatalf("wanted %v, got %v", tc.want, err)
			}
			p, err := s.load("lab")
			if err != nil || p.Refreshing || (p.RefreshToken == "") != tc.cleared || p.Subject != "same-user" {
				t.Errorf("unexpected persisted state, error %v", err)
			}
		})
	}
}

func TestInterruptedRotationDoesNotReplayToken(t *testing.T) {
	var calls atomic.Int32
	s, _ := tokenFixture(t, func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		_, _ = w.Write([]byte(`{"access_token":"unfinished"`))
	})
	if _, err := s.AccessToken(t.Context(), "lab"); !errors.Is(err, errTokenInvalid) {
		t.Fatal(err)
	}
	if _, err := s.AccessToken(t.Context(), "lab"); !errors.Is(err, ErrLoginRequired) {
		t.Fatal(err)
	}
	if calls.Load() != 1 {
		t.Error("replayed refresh after interrupted exchange")
	}
	if state, err := s.Status("lab"); err != nil || state.Connected || state.Enabled {
		t.Errorf("interrupted rotation should require sign-in: %v %v", state, err)
	}
}

func TestHonorRefreshWindow(t *testing.T) {
	s, p := tokenFixture(t, func(w http.ResponseWriter, r *http.Request) {
		t.Error("premature refresh")
	})
	p.ExpiresAt = s.now().Add(30 * time.Second).Unix()
	p.RefreshAfter = s.now().Add(10 * time.Second).Unix()
	if err := s.save("lab", &p); err != nil {
		t.Fatal(err)
	}
	if token, err := s.AccessToken(t.Context(), "lab"); err != nil || token != "old-access" {
		t.Fatalf("early rotation: %v", err)
	}
}

func TestLogoutDuringRefreshRevokesReplacement(t *testing.T) {
	rotating, release := make(chan struct{}), make(chan struct{})
	revoked := make(chan string, 1)
	s, _ := tokenFixture(t, func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/.well-known/openid-configuration":
			_, _ = fmt.Fprintf(w, `{"issuer":"http://%[1]s","revocation_endpoint":"http://%[1]s/revoke"}`, r.Host)
		case "/api/accounts/oauth/token":
			close(rotating)
			<-release
			_, _ = w.Write([]byte(rotatedJSON))
		case "/revoke":
			revoked <- r.FormValue("token")
		default:
			t.Error("unexpected endpoint")
			http.NotFound(w, r)
		}
	})
	completed := make(chan error, 2)
	go func() {
		_, err := s.AccessToken(t.Context(), "lab")
		completed <- err
	}()
	select {
	case <-rotating:
	case err := <-completed:
		t.Fatalf("expected token rotation, got %v", err)
	}
	go func() { completed <- s.Logout(t.Context(), "lab") }()
	close(release)
	for range 2 {
		if err := <-completed; err != nil {
			t.Fatal(err)
		}
	}
	if len(revoked) != 1 || <-revoked != "new-refresh" {
		t.Error("revoked a stale grant")
	}
	if _, err := s.AccessToken(t.Context(), "lab"); !errors.Is(err, ErrLoginRequired) {
		t.Fatal("signed-out session is still usable")
	}
}

func revocationFixture(t *testing.T, status int, calls *atomic.Int32) (*Store, profileRecord) {
	t.Helper()
	return tokenFixture(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/.well-known/openid-configuration" {
			_, _ = fmt.Fprintf(w, `{"issuer":"http://%[1]s","revocation_endpoint":"http://%[1]s/revoke"}`, r.Host)
			return
		}
		if r.URL.Path != "/revoke" || r.FormValue("token") != "old-refresh" ||
			r.FormValue("token_type_hint") != "refresh_token" || r.FormValue("client_id") != "client-lab" {
			t.Error("wrong revocation request")
		}
		if calls.Add(1) == 1 {
			w.WriteHeader(503)
			return
		}
		w.WriteHeader(status)
	})
}

func TestLogoutClearsTokensAndPreservesRegistration(t *testing.T) {
	for _, status := range []int{200, 400} {
		t.Run(http.StatusText(status), func(t *testing.T) {
			var calls atomic.Int32
			s, p := revocationFixture(t, status, &calls)
			var want error
			if status != 200 {
				want = ErrRevocationUnconfirmed
			}
			if err := s.Logout(t.Context(), "lab"); !errors.Is(err, want) || calls.Load() != 2 {
				t.Errorf("unexpected logout result: %v, calls %d", err, calls.Load())
			}
			after, err := s.load("lab")
			if err != nil || after.ClientID != p.ClientID || after.ID != p.ID || after.Subject != p.Subject ||
				after.AccessToken != "" || after.RefreshToken != "" || after.IDToken != "" {
				t.Errorf("wrong signed-out profile: %v", err)
			}
		})
	}
}

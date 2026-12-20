// SPDX-License-Identifier: Apache-2.0

package session

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
)

// Seed an expired token set without performing interactive login.
func savedGrant(t *testing.T, s *Store, label string) profileRecord {
	t.Helper()
	var p profileRecord
	if err := s.pending(t.Context(), label, &p, "client-"+label); err != nil {
		t.Fatal(err)
	}
	p.Subject = "same-user"
	p.tokenSet = tokenSet{
		AccessToken:  "old-access",
		RefreshToken: "old-refresh",
		IDToken:      "old-identity",
		ExpiresAt:    s.now().Add(-time.Minute).Unix(),
		Scopes:       []string{"resource.invoke", planScope},
	}
	if err := s.save(label, &p); err != nil {
		t.Fatal(err)
	}
	return p
}

func TestProfileBindingsAndHostID(t *testing.T) {
	ctx := t.Context()
	s := New(t.TempDir())
	host, err := s.hostID(ctx)
	if err != nil || !strings.HasPrefix(host, "urn:uuid:") {
		t.Fatalf("host ID creation failed: %v", err)
	}
	other, err := New(s.root).hostID(ctx)
	if other != host || err != nil {
		t.Fatalf("host ID changed after restart: %v", err)
	}
	p := savedGrant(t, s, "lab")
	q := savedGrant(t, s, "second")
	current, err := s.Status(ctx, "lab")
	if err != nil || !current.Connected || !current.Enabled || p.ID == q.ID || current.ID != p.ID {
		t.Fatalf("unexpected profile status %v, error %v", current, err)
	}
	public, err := json.Marshal(current)
	if err != nil || strings.Contains(string(public), "old-") || strings.Contains(string(public), p.Subject) {
		t.Error("status disclosed credentials or subject")
	}
	if _, err = s.AccessTokenFor(ctx, "second", p.ID); !errors.Is(err, errProfileChanged) {
		t.Errorf("wrong profile accepted: %v", err)
	}
	if err = s.pending(ctx, "lab", &q, "client-second"); !errors.Is(err, errProfileChanged) {
		t.Errorf("label reassigned: %v", err)
	}
}

func TestStatusDuringRotation(t *testing.T) {
	started, release := make(chan struct{}), make(chan struct{})
	s, p := tokenFixture(t, func(w http.ResponseWriter, r *http.Request) {
		close(started)
		<-release
		_, _ = w.Write([]byte(rotatedJSON))
	})
	done := make(chan error, 1)
	go func() {
		_, err := s.AccessToken(t.Context(), "lab")
		done <- err
	}()
	select {
	case <-started:
	case err := <-done:
		t.Fatalf("expected rotation, got %v", err)
	}
	other := New(s.root)
	other.issuer = s.issuer
	// Interrupt one status call while the rotation still owns the lock.
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	interrupted := make(chan error, 1)
	go func() {
		_, err := other.Status(ctx, "lab")
		interrupted <- err
	}()
	time.AfterFunc(20*time.Millisecond, cancel)
	select {
	case err := <-interrupted:
		if !errors.Is(err, context.Canceled) {
			t.Errorf("expected status cancellation during rotation, got %v", err)
		}
	case <-time.After(2 * time.Second):
		t.Error("status ignored cancellation while waiting for the rotation")
	}
	time.AfterFunc(50*time.Millisecond, func() { close(release) })
	state, err := other.Status(t.Context(), "lab")
	if refreshErr := <-done; refreshErr != nil {
		t.Fatal(refreshErr)
	}
	if err != nil || state.ID != p.ID || !state.Connected || !state.Enabled {
		t.Fatalf("live rotation reported as a sign-out: %v %v", state, err)
	}
}

func TestLockRespectsCallerDeadline(t *testing.T) {
	s := New(t.TempDir())
	unlock, err := s.profileLock(t.Context(), "lab")
	if err != nil {
		t.Fatal(err)
	}
	defer unlock()
	ctx, cancel := context.WithTimeout(t.Context(), 20*time.Millisecond)
	defer cancel()
	if _, err := s.AccessToken(ctx, "lab"); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("expected caller deadline while waiting for the profile lock, got %v", err)
	}
}

func TestPrivateSessionFiles(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Unix permissions")
	}
	s := New(filepath.Join(t.TempDir(), "sessions"))
	savedGrant(t, s, "work")
	for _, label := range []string{"", ".", "..", "../lab", "/absolute", "not a profile"} {
		if _, err := s.Status(t.Context(), label); !errors.Is(err, errInvalidProfile) {
			t.Errorf("invalid name accepted: %q", label)
		}
	}
	path := filepath.Join(s.root, "work.json")
	for name, mode := range map[string]os.FileMode{s.root: 0700, path: 0600} {
		if info, err := os.Stat(name); err != nil || info.Mode().Perm() != mode {
			t.Errorf("expected mode %o at %s", mode, name)
		}
	}
	if err := os.Symlink(path, filepath.Join(s.root, "alias.json")); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Status(t.Context(), "alias"); err == nil {
		t.Fatal("symlink followed")
	}
	if err := os.Chmod(path, 0644); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Status(t.Context(), "work"); err == nil {
		t.Fatal("public profile accepted")
	}
}

func TestStaleLoginCannotReplaceSignedOutSession(t *testing.T) {
	s := New(t.TempDir())
	var p profileRecord
	if err := s.pending(t.Context(), "lab", &p, "issued"); err != nil {
		t.Fatal(err)
	}
	if err := s.Logout(t.Context(), "lab"); err != nil {
		t.Fatal(err)
	}
	err := s.authorize(t.Context(), "lab", p, "code", "callback", "verifier", "nonce")
	if !errors.Is(err, errProfileChanged) {
		t.Fatalf("stale login accepted: %v", err)
	}
}

func TestConcurrentFirstCreation(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	type result struct {
		host string
		err  error
	}
	results := make(chan result, 2)
	root := t.TempDir()
	for range 2 {
		go func() {
			host, err := New(root).hostID(ctx)
			results <- result{host, err}
		}()
	}
	a, b := <-results, <-results
	if a.err != nil || b.err != nil || a.host != b.host || uuid.Validate(a.host) != nil {
		t.Fatalf("host creation error: %v %v", a.err, b.err)
	}
}

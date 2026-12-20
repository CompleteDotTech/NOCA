// SPDX-License-Identifier: Apache-2.0

// Package session manages the ChatGPT registration and rotating credentials on
// the operator host. Only the opaque profile ID crosses into the agent.
package session

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"time"

	"github.com/NVIDIA/NOCA/internal/credentials"
	"github.com/google/uuid"
)

const (
	defaultIssuer = "https://auth.openai.com"
	resource      = "https://api.openai.com/v1"
	planScope     = "chatgpt.tokens.use.direct"
)

var (
	ErrLoginRequired         = errors.New("sign in to the ChatGPT profile again")
	ErrPlanDisabled          = errors.New("ChatGPT plan usage requires consent, sign in again to enable it")
	ErrUnavailable           = errors.New("ChatGPT authorization temporarily unavailable")
	ErrRevocationUnconfirmed = errors.New("signed out locally, remote revocation unconfirmed. Disconnect the app in ChatGPT settings")
	errProfileChanged        = fmt.Errorf("ChatGPT profile changed during this operation, %w", ErrLoginRequired)
	errInvalidProfile        = errors.New("use a profile name of 1-64 letters, digits, dots, underscores or hyphens, starting with a letter or digit")
	profileName              = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$`)
)

type Store struct {
	root   string
	issuer string
	http   *http.Client
	now    func() time.Time
}

func New(root string) *Store {
	return &Store{
		root:   root,
		issuer: defaultIssuer,
		now:    time.Now,
		http: &http.Client{
			Timeout:       15 * time.Second,
			CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
		},
	}
}

// Status is safe for local inspection. ID is independent of the user-chosen
// label so a replaced registration cannot silently resume another user's task.
type Status struct {
	ID        string `json:"id"`
	Connected bool   `json:"connected"`
	Enabled   bool   `json:"enabled"`
}

type profileRecord struct {
	Version    int    `json:"version"`
	ID         string `json:"id"`
	Generation uint64 `json:"generation"`
	Issuer     string `json:"issuer"`
	ClientID   string `json:"client_id"`
	Subject    string `json:"subject,omitempty"`
	tokenSet
}

type tokenSet struct {
	AccessToken  string   `json:"access_token,omitempty"`
	RefreshToken string   `json:"refresh_token,omitempty"`
	IDToken      string   `json:"id_token,omitempty"`
	Scopes       []string `json:"scopes,omitempty"`
	ExpiresAt    int64    `json:"expires_at,omitempty"`
	RefreshAfter int64    `json:"refresh_after,omitempty"`
	Refreshing   bool     `json:"refreshing,omitempty"`
}

func (p profileRecord) enabled() bool {
	return slices.Contains(p.Scopes, planScope) && slices.Contains(p.Scopes, "resource.invoke")
}

func (s *Store) Status(ctx context.Context, profile string) (Status, error) {
	p, err := s.load(profile)
	if errors.Is(err, os.ErrNotExist) {
		return Status{}, ErrLoginRequired
	}
	if err != nil {
		return Status{}, err
	}
	if p.Refreshing {
		// A live rotation owns the lock. Only a marker that survives it
		// indicates an interrupted exchange that requires another login.
		err = s.lockedProfile(ctx, profile, func(current *profileRecord) error {
			p = *current
			return nil
		})
		if err != nil {
			return Status{}, err
		}
	}
	connected := !p.Refreshing && p.Subject != "" && p.AccessToken != "" && (p.ExpiresAt > s.now().Unix() || p.RefreshToken != "")
	return Status{ID: p.ID, Connected: connected, Enabled: connected && p.enabled()}, nil
}

func (s *Store) lock(ctx context.Context, name string) (func(), error) {
	l, err := credentials.NewLock(filepath.Join(s.root, name+".lock"))
	if err != nil {
		return nil, err
	}
	waitCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	if ok, err := l.TryLockContext(waitCtx, 20*time.Millisecond); err != nil || !ok {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, credentials.ErrLocked
	}
	return func() { _ = l.Unlock() }, nil
}

func (s *Store) hostID(ctx context.Context) (string, error) {
	unlock, err := s.lock(ctx, "host")
	if err != nil {
		return "", err
	}
	defer unlock()
	path := filepath.Join(s.root, "host.id")
	data, err := credentials.ReadPrivate(path, false)
	if errors.Is(err, os.ErrNotExist) {
		id := uuid.New().URN()
		return id, credentials.WritePrivate(path, []byte(id))
	}
	if err != nil {
		return "", err
	}
	id, err := uuid.Parse(string(data))
	if err != nil || id.URN() != string(data) || id.Version() != 4 {
		return "", credentials.ErrCorrupt
	}
	return id.URN(), nil
}

func (s *Store) load(profile string) (profileRecord, error) {
	if !profileName.MatchString(profile) {
		return profileRecord{}, errInvalidProfile
	}
	raw, err := credentials.ReadPrivate(filepath.Join(s.root, profile+".json"), false)
	if err != nil {
		return profileRecord{}, err
	}
	var p profileRecord
	if json.Unmarshal(raw, &p) != nil || p.Version != 1 || p.Issuer != s.issuer ||
		p.ClientID == "" || p.ClientID == registrationClient || p.Generation == 0 {
		return profileRecord{}, credentials.ErrCorrupt
	}
	id, err := uuid.Parse(p.ID)
	if err != nil || id.String() != p.ID || strings.ContainsAny(p.AccessToken, "\r\n") {
		return profileRecord{}, credentials.ErrCorrupt
	}
	return p, nil
}

// save runs only with the profile lock held.
func (s *Store) save(profile string, p *profileRecord) error {
	p.Generation++
	b, err := json.Marshal(p)
	if err != nil || len(b) > credentials.MaxBytes {
		return credentials.ErrCorrupt
	}
	return credentials.WritePrivate(filepath.Join(s.root, profile+".json"), b)
}

func (s *Store) profileLock(ctx context.Context, profile string) (func(), error) {
	if !profileName.MatchString(profile) {
		return nil, errInvalidProfile
	}
	return s.lock(ctx, "profile-"+profile)
}

// Save the issued ID independently of the short-lived authorization code.
// A failed exchange can then be retried with the same registration.
func (s *Store) pending(ctx context.Context, profile string, p *profileRecord, issuedID string) error {
	unlock, err := s.profileLock(ctx, profile)
	if err != nil {
		return err
	}
	defer unlock()
	if _, err = s.load(profile); !errors.Is(err, os.ErrNotExist) {
		if err != nil {
			return err
		}
		return errProfileChanged
	}
	*p = profileRecord{Version: 1, ID: uuid.NewString(), ClientID: issuedID, Issuer: s.issuer}
	return s.save(profile, p)
}

// lockedProfile serializes token rotation, sign-in completion and logout even
// when separate CLI processes target the same profile.
func (s *Store) lockedProfile(ctx context.Context, profile string, fn func(*profileRecord) error) error {
	unlock, err := s.profileLock(ctx, profile)
	if err != nil {
		return err
	}
	defer unlock()
	p, err := s.load(profile)
	if errors.Is(err, os.ErrNotExist) {
		return ErrLoginRequired
	}
	if err != nil {
		return err
	}
	return fn(&p)
}

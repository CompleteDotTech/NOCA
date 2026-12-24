// SPDX-License-Identifier: Apache-2.0

package session

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
)

func TestLoginCallbackIsSingleUse(t *testing.T) {
	c := newLoginCallback("127.0.0.1:18089", loginTestIssuer)
	c.authorizeURL = loginTestIssuer + "/authorize"
	get := func(path string, status int) {
		t.Helper()
		req := httptest.NewRequest(http.MethodGet, path, nil)
		req.Host = c.host
		rec := httptest.NewRecorder()
		c.ServeHTTP(rec, req)
		if rec.Code != status || strings.Contains(rec.Body.String(), "test-code") {
			t.Fatalf("response status %d, expected %d and no authorization code", rec.Code, status)
		}
	}
	good := callbackPath + "?state=" + c.state + "&code=test-code"
	get(good, http.StatusNotFound)
	get(c.startPath, http.StatusFound)
	get(c.startPath, http.StatusNotFound)
	get("/wrong", http.StatusNotFound)
	get(callbackPath+"?state=wrong&error=access_denied", http.StatusBadRequest)
	for _, suffix := range []string{
		"&state=other", "&code=second", "&client_id=a&client_id=b", "&client_id=",
		"&iss=https://other.invalid", "&error=access_denied", "&malformed=%",
	} {
		get(good+suffix, http.StatusBadRequest)
	}
	get(good, http.StatusOK)
	if reply := <-c.replies; reply.code != "test-code" {
		t.Fatal("unexpected code")
	}
	get(good, http.StatusBadRequest)
}

func TestLoginAuthorizationErrors(t *testing.T) {
	s, p := newLoginFixture(t)
	for code, want := range map[string]error{
		"access_denied":           errAuthorizationDenied,
		"temporarily_unavailable": ErrUnavailable,
		"server_error":            ErrUnavailable,
		"unknown-private-code":    errAuthorizationFailed,
	} {
		err := s.Login(t.Context(), "lab", 0, func(start string) error {
			location, err := loginPage(t, start, http.StatusFound).Location()
			if err != nil {
				t.Fatal(err)
			}
			q := location.Query()
			reply := url.Values{
				"state": {q.Get("state")}, "error": {code}, "error_description": {"sensitive-text"},
			}
			loginPage(t, q.Get("redirect_uri")+"?"+reply.Encode(), http.StatusOK)
			return nil
		})
		if err != want || p.form != nil {
			t.Errorf("%s should return a sanitized error without a token request", code)
		}
	}
}

func TestLoginCancellation(t *testing.T) {
	s, _ := newLoginFixture(t)
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	err := s.Login(ctx, "lab", 0, func(string) error { cancel(); return nil })
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("expected canceled sign-in, got %v", err)
	}
}

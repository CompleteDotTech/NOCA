// SPDX-License-Identifier: Apache-2.0

package chatgpt

import (
	"context"
	"crypto/rand"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"mime"
	"net"
	"net/http"
	"strconv"
	"sync"
	"time"

	"github.com/NVIDIA/NOCA/internal/chatgpt/responses"
	"github.com/NVIDIA/NOCA/internal/chatgpt/session"
)

const UsageURL = "https://chatgpt.com/settings/usage"

type completeFunc func(context.Context, []byte) ([]byte, error)

// A relay belongs to a single foreground agent invocation. Its local bearer
// authorizes only the profile, model and request budget chosen by the host.
type relay struct {
	path        string
	key         string
	timeout     time.Duration
	complete    completeFunc
	diagnostics io.Writer

	mu        sync.Mutex
	remaining int
	stopped   *responses.Error
}

func (r *relay) reserve() *responses.Error {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.stopped != nil {
		return r.stopped
	}
	if r.remaining <= 0 {
		return &responses.Error{Status: http.StatusTooManyRequests, Code: "request_budget_exhausted"}
	}
	r.remaining--
	return nil
}

func (r *relay) stopCause() *responses.Error {
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.stopped
}

// Match ChatGPTPlanError.from_http. A 5xx alone cannot make a quota
// rejection or an interrupted stream safe to repeat.
func retryablePlanError(detail *responses.Error) bool {
	switch detail.Status {
	case 408, 500, 502, 503, 504:
		switch detail.Code {
		case "subscription_sharing_usage_unavailable", "subscription_sharing_user_unavailable",
			"upstream_timeout", "upstream_unavailable", "upstream_error", "chatgpt_relay_error":
			return true
		}
	}
	return false
}

func (r *relay) providerError(err error) *responses.Error {
	var detail *responses.Error
	switch {
	case errors.Is(err, session.ErrLoginRequired):
		detail = &responses.Error{Status: 401, Code: "chatgpt_login_required"}
	case errors.Is(err, session.ErrPlanDisabled):
		detail = &responses.Error{Status: 403, Code: "chatgpt_consent_required"}
	case !errors.As(err, &detail):
		detail = &responses.Error{Status: 503, Code: "chatgpt_relay_error"}
	}

	r.mu.Lock()
	defer r.mu.Unlock()
	if r.stopped == nil && !retryablePlanError(detail) {
		r.stopped = detail
	}
	_, _ = fmt.Fprintln(r.diagnostics, Diagnostic(detail))
	return detail
}

// Diagnostic never includes upstream free text, user prompts or authentication data.
func Diagnostic(detail *responses.Error) string {
	message := fmt.Sprintf("ChatGPT request failed (%d, %s)", detail.Status, detail.Code)
	if detail.Param != "" {
		message += " for " + detail.Param
	}
	if detail.RequestID != "" {
		message += " (request " + detail.RequestID + ")"
	}
	switch detail.Code {
	case "subscription_sharing_usage_limit_exceeded":
		message += ". Manage usage at " + UsageURL
	case "chatgpt_login_required", "chatgpt_consent_required":
		message += ". Run noca-chatgpt login for this profile."
	}
	return message
}

func writeError(w http.ResponseWriter, detail *responses.Error) {
	w.Header().Set("Content-Type", "application/json")
	if detail.RequestID != "" {
		w.Header().Set("X-Request-Id", detail.RequestID)
	}
	if detail.RetryAfterSeconds > 0 && retryablePlanError(detail) {
		w.Header().Set("Retry-After", strconv.Itoa(detail.RetryAfterSeconds))
	}
	w.WriteHeader(detail.Status)
	data := map[string]string{"type": "chatgpt_plan_error", "code": detail.Code, "message": "ChatGPT plan request failed"}
	if detail.Param != "" {
		data["param"] = detail.Param
	}
	_ = json.NewEncoder(w).Encode(map[string]any{"error": data})
}

func (r *relay) ServeHTTP(w http.ResponseWriter, req *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	if req.Method != http.MethodPost || req.RequestURI != r.path {
		http.NotFound(w, req)
		return
	}
	auth := req.Header.Values("Authorization")
	if len(auth) != 1 || subtle.ConstantTimeCompare([]byte(auth[0]), []byte("Bearer "+r.key)) != 1 {
		http.Error(w, "unauthorized", http.StatusUnauthorized)
		return
	}
	media, _, err := mime.ParseMediaType(req.Header.Get("Content-Type"))
	if err != nil || media != "application/json" {
		http.Error(w, "expected JSON", http.StatusUnsupportedMediaType)
		return
	}
	if detail := r.reserve(); detail != nil {
		writeError(w, detail)
		return
	}
	body, err := io.ReadAll(http.MaxBytesReader(w, req.Body, responses.MaxRequestBytes))
	if err != nil {
		var tooLarge *http.MaxBytesError
		if errors.As(err, &tooLarge) {
			writeError(w, r.providerError(&responses.Error{Status: http.StatusRequestEntityTooLarge, Code: "request_too_large"}))
		} else {
			writeError(w, &responses.Error{Status: http.StatusBadRequest, Code: "invalid_request"})
		}
		return
	}
	// A sibling may have stopped the launch while this request was uploading.
	if detail := r.stopCause(); detail != nil {
		writeError(w, detail)
		return
	}
	ctx, cancel := context.WithTimeout(req.Context(), r.timeout)
	defer cancel()
	result, err := r.complete(ctx, body)
	if err != nil {
		writeError(w, r.providerError(err))
		return
	}
	w.Header().Set("Content-Type", "application/json")
	_, _ = w.Write(result)
}

// Bind before starting Podman. Forward one container port to this listener
// with pasta, so the URL hashed by NOCA is stable across restarts.
func (r *relay) listen(ctx context.Context) (int, func(), error) {
	listener, err := net.ListenTCP("tcp4", &net.TCPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		return 0, nil, err
	}
	r.key = rand.Text()
	requests, cancelRequests := context.WithCancel(ctx)
	server := &http.Server{
		Handler:           r,
		BaseContext:       func(net.Listener) context.Context { return requests },
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       30 * time.Second,
		IdleTimeout:       15 * time.Second,
		WriteTimeout:      r.timeout + 30*time.Second,
		ErrorLog:          log.New(io.Discard, "", 0),
	}
	go func() { _ = server.Serve(listener) }()
	stop := func() {
		// Let canceled handlers finish profile updates and diagnostics before
		// the launcher returns. The caller's context may already be canceled.
		cancelRequests()
		closing, cancel := context.WithTimeout(context.Background(), time.Second)
		defer cancel()
		if server.Shutdown(closing) != nil {
			_ = server.Close()
		}
	}
	return listener.Addr().(*net.TCPAddr).Port, stop, nil
}

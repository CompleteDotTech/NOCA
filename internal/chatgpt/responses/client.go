// SPDX-License-Identifier: Apache-2.0

// Package responses adapts NOCA's buffered model calls to ChatGPT plan inference.
package responses

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"mime"
	"net/http"
	"net/http/httptrace"
	"regexp"
	"strconv"
	"strings"
	"sync/atomic"
	"time"
	"unicode"
)

const (
	apiURL          = "https://api.openai.com/v1"
	MaxRequestBytes = 25 << 20
	maxStreamBytes  = 50 << 20
)

type Client struct {
	http *http.Client
}

func New() *Client {
	return &Client{http: &http.Client{
		Transport: &http.Transport{
			TLSHandshakeTimeout: 10 * time.Second,
			IdleConnTimeout:     90 * time.Second,
			ForceAttemptHTTP2:   true,
		},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}}
}

// The relay already sets a deadline shorter than its caller's read timeout.
// Keep a fallback for standalone checks without a deadline.
func requestContext(ctx context.Context) (context.Context, context.CancelFunc) {
	if _, ok := ctx.Deadline(); ok {
		return context.WithCancel(ctx)
	}
	return context.WithTimeout(ctx, 10*time.Minute)
}

// Error deliberately excludes provider messages, request bodies and credentials.
type Error struct {
	Status            int
	Code              string
	Param             string
	RequestID         string
	RetryAfterSeconds int
}

func (e *Error) Error() string { return e.Code }

type providerError struct {
	Code  string `json:"code"`
	Param string `json:"param"`
}

// Errors inside a successful SSE connection have no HTTP failure status.
var planStatus = map[string]int{
	"subscription_sharing_user_not_eligible":      http.StatusForbidden,
	"subscription_sharing_usage_limit_exceeded":   http.StatusTooManyRequests,
	"subscription_sharing_usage_unavailable":      http.StatusServiceUnavailable,
	"subscription_sharing_unsupported_capability": http.StatusBadRequest,
	"subscription_sharing_route_not_supported":    http.StatusForbidden,
	"subscription_sharing_invalid_user":           http.StatusUnauthorized,
	"subscription_sharing_user_unavailable":       http.StatusServiceUnavailable,
	"chatpass_v2_scope_not_authorized":            http.StatusForbidden,
	"chatpass_v2_invalid_authorization_context":   http.StatusForbidden,
}

var safeParam = regexp.MustCompile(`^[a-zA-Z_][a-zA-Z0-9_.\[\]]{0,127}$`)
var safeID = regexp.MustCompile(`^[A-Za-z0-9_-]{1,128}$`)

func (e providerError) failure(status int) *Error {
	mapped, known := planStatus[e.Code]
	if !known {
		e.Code = "upstream_error"
		mapped = http.StatusBadGateway
	}
	if status == 0 {
		status = mapped
	}
	if !safeParam.MatchString(e.Param) {
		e.Param = ""
	}
	return &Error{Status: status, Code: e.Code, Param: e.Param}
}

func withResponseHeaders(resp *http.Response, err *Error) *Error {
	if id := resp.Header.Get("X-Request-Id"); safeID.MatchString(id) {
		err.RequestID = id
	}
	// Forward only an unambiguous delta in seconds, never a raw header.
	if values := resp.Header.Values("Retry-After"); resp.StatusCode >= 400 && len(values) == 1 {
		if seconds, parseErr := strconv.ParseUint(values[0], 10, 31); parseErr == nil {
			err.RetryAfterSeconds = int(seconds)
		}
	}
	return err
}

func transportFailure(err error) *Error {
	if errors.Is(err, context.DeadlineExceeded) {
		return &Error{Status: http.StatusGatewayTimeout, Code: "upstream_timeout"}
	}
	return &Error{Status: http.StatusBadGateway, Code: "upstream_unavailable"}
}

func (c *Client) request(ctx context.Context, token string, payload []byte) (*http.Response, error) {
	if strings.TrimSpace(token) == "" || strings.ContainsAny(token, "\r\n") {
		return nil, &Error{Status: http.StatusUnauthorized, Code: "missing_token"}
	}
	method, path, accept := http.MethodGet, "/models", "application/json"
	var body io.Reader
	var sent atomic.Bool
	if payload != nil {
		method, path, accept = http.MethodPost, "/responses", "text/event-stream"
		body = bytes.NewReader(payload)
		// After dispatch a lost reply can hide a completed prediction.
		// Connection setup failures and catalog GETs remain retryable.
		ctx = httptrace.WithClientTrace(ctx, &httptrace.ClientTrace{WroteHeaders: func() { sent.Store(true) }})
	}
	req, err := http.NewRequestWithContext(ctx, method, apiURL+path, body)
	if err != nil {
		return nil, transportFailure(err)
	}
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("Accept", accept)
	if payload != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := c.http.Do(req)
	if err != nil {
		if sent.Load() {
			return nil, interrupted()
		}
		return nil, transportFailure(err)
	}
	if resp.StatusCode == http.StatusOK {
		return resp, nil
	}
	defer func() { _ = resp.Body.Close() }()
	return nil, withResponseHeaders(resp, requestFailure(resp, method == http.MethodPost))
}

func requestFailure(resp *http.Response, inference bool) *Error {
	status := resp.StatusCode
	if inference && status >= 200 && status < 300 {
		// An accepted POST without its completion stream is ambiguous too.
		return interrupted()
	}
	var detail struct {
		Error providerError `json:"error"`
	}
	// Admission failures may only have a free-form detail. Preserve the status.
	if err := json.NewDecoder(io.LimitReader(resp.Body, 64<<10)).Decode(&detail); err != nil {
		detail.Error = providerError{}
	}
	if _, known := planStatus[detail.Error.Code]; inference && !known &&
		(status == http.StatusRequestTimeout || status >= 500) {
		// A gateway timeout or generic server failure does not establish that
		// inference was rejected before execution. Do not repeat the POST.
		return interrupted()
	}
	if status < 400 {
		status = http.StatusBadGateway
	}
	return detail.Error.failure(status)
}

type CatalogTier struct {
	ID string `json:"id"`
}

type Model struct {
	Slug                 string        `json:"slug"`
	DisplayName          string        `json:"display_name"`
	ServiceTiers         []CatalogTier `json:"service_tiers"`
	AdditionalSpeedTiers []string      `json:"additional_speed_tiers"`
}

// Models returns visible entries in the account's own catalog order.
func (c *Client) Models(ctx context.Context, token string) ([]Model, error) {
	ctx, cancel := requestContext(ctx)
	defer cancel()
	resp, err := c.request(ctx, token, nil)
	if err != nil {
		return nil, err
	}
	defer func() { _ = resp.Body.Close() }()
	var catalog struct {
		Models []struct {
			Model
			Visibility string `json:"visibility"`
		} `json:"models"`
	}
	const limit = 4 << 20
	data, err := io.ReadAll(io.LimitReader(resp.Body, limit+1))
	if err != nil {
		return nil, withResponseHeaders(resp, transportFailure(err))
	}
	if len(data) > limit || json.Unmarshal(data, &catalog) != nil || catalog.Models == nil {
		return nil, withResponseHeaders(resp, &Error{Status: http.StatusBadGateway, Code: "invalid_catalog"})
	}
	models := make([]Model, 0, len(catalog.Models))
	for _, item := range catalog.Models {
		if item.Visibility == "list" && item.Slug != "" && strings.IndexFunc(item.Slug+item.DisplayName, unicode.IsControl) < 0 {
			models = append(models, item.Model)
		}
	}
	return models, nil
}

// Complete makes one inference attempt. Only a complete final response reaches NOCA.
func (c *Client) Complete(ctx context.Context, token, model string, tier ServiceTier, body []byte) ([]byte, error) {
	return c.complete(ctx, token, model, tier, body, nil)
}

func (c *Client) complete(ctx context.Context, token, model string, tier ServiceTier, body []byte, timing *textTiming) ([]byte, error) {
	ctx, cancel := requestContext(ctx)
	defer cancel()
	payload, tools, err := translate(body, model, tier)
	if err != nil {
		return nil, err
	}
	if timing != nil && !matchesProbe(payload, model, tier) {
		return nil, errors.New("outgoing diagnostic request failed verification")
	}
	resp, err := c.request(ctx, token, payload)
	if err != nil {
		return nil, err
	}
	defer func() { _ = resp.Body.Close() }()
	// Some plan responses omit Content-Type. In that case rely on the
	// bounded SSE parser and the complete, validated response envelope.
	if contentType := resp.Header.Get("Content-Type"); contentType != "" {
		media, _, err := mime.ParseMediaType(contentType)
		if err != nil || media != "text/event-stream" {
			return nil, withResponseHeaders(resp, invalidStream())
		}
	}
	result, streamErr := readStream(resp.Body, tools, maxStreamBytes, timing)
	if streamErr != nil {
		return nil, withResponseHeaders(resp, streamErr)
	}
	return result, nil
}

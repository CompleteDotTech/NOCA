// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package router

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"strings"
	"sync"
	"time"
)

const (
	contentTypeHeader = "Content-Type"
	jsonContentType   = "application/json"
	// ProbeModelID is handled locally without contacting a model provider.
	ProbeModelID = "noca/_probe"
)

// Proxy is an http.Handler that routes incoming inference requests to upstream
// providers based on the loaded Config.
type Proxy struct {
	mu                     sync.RWMutex
	config                 Config
	client                 *http.Client
	startTime              time.Time
	tel                    *telemetry
	credentialError        error
	pendingCredentialError error
	credentialMu           sync.Mutex
	pendingConfig          *Config
}

// NewProxy creates a Proxy with the given initial config.
func NewProxy(cfg Config) *Proxy {
	cfg, credentialError := prepareCredentials(prepareTokenizers(cfg))
	p := &Proxy{
		credentialError: credentialError,
		config:          cfg,
		client: &http.Client{
			Transport: &http.Transport{
				MaxIdleConnsPerHost: 10,
				IdleConnTimeout:     90 * time.Second,
			},
		},
		startTime: time.Now(),
		tel:       newTelemetry(),
	}
	if credentialError != nil {
		p.pendingConfig = &cfg
		p.pendingCredentialError = credentialError
	}
	return p
}

// ReloadConfig atomically replaces the running config.
func (p *Proxy) ReloadConfig(cfg Config) {
	p.credentialMu.Lock()
	defer p.credentialMu.Unlock()
	prepared, err := prepareCredentials(prepareTokenizers(cfg))
	p.mu.Lock()
	defer p.mu.Unlock()
	p.publishCredentials(prepared, err)
}

// Caller holds mu. A failed reload leaves the active snapshot available and
// retains the new configuration for retry after a transient backend outage.
func (p *Proxy) publishCredentials(prepared Config, err error) {
	p.pendingCredentialError = err
	p.pendingConfig = nil
	if err == nil {
		p.credentialError = nil
		p.config = prepared
	} else {
		p.pendingConfig = &prepared
	}
}

func (p *Proxy) retryPendingCredentials(ctx context.Context) {
	if !p.credentialMu.TryLock() {
		return
	}
	p.mu.RLock()
	pending := p.pendingConfig
	activeReady := p.credentialError == nil
	p.mu.RUnlock()
	if pending == nil {
		p.credentialMu.Unlock()
		return
	}
	if activeReady {
		// A locked backend must not delay health probes or requests served by the
		// working snapshot. The credential mutex permits only one bounded retry.
		go func() {
			retryCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			p.retryCredentialSnapshot(retryCtx, pending)
		}()
		return
	}
	p.retryCredentialSnapshot(ctx, pending)
}

// Caller transfers ownership of credentialMu to this attempt.
func (p *Proxy) retryCredentialSnapshot(ctx context.Context, pending *Config) {
	defer p.credentialMu.Unlock()
	prepared, err := retryCredentials(ctx, *pending)
	p.mu.Lock()
	defer p.mu.Unlock()
	p.publishCredentials(prepared, err)
}

// ServeHTTP dispatches to health, parser, or inference handlers.
func (p *Proxy) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	p.retryPendingCredentials(r.Context())
	switch {
	case r.Method == http.MethodGet && r.URL.Path == "/health":
		p.handleHealth(w)
	case r.Method == http.MethodGet && r.URL.Path == "/metrics":
		p.handleMetrics(w)
	case r.Method == http.MethodPost && r.URL.Path == "/v1/completions":
		p.handleCompletions(w, r)
	case r.Method == http.MethodPost &&
		(r.URL.Path == "/v1/chat/completions" ||
			r.URL.Path == "/v1/responses" ||
			r.URL.Path == "/v1/embeddings"):
		p.handleInference(w, r)
	default:
		writeError(w, http.StatusNotFound, "not_found", fmt.Sprintf("no handler for %s %s", r.Method, r.URL.Path))
	}
}

func (p *Proxy) handleHealth(w http.ResponseWriter) {
	p.mu.RLock()
	routes := len(p.config.Routes)
	providers := len(p.config.Providers)
	credentialError := p.credentialError
	reloadPending := p.pendingCredentialError != nil
	p.mu.RUnlock()

	w.Header().Set(contentTypeHeader, jsonContentType)
	status := "ok"
	if credentialError != nil {
		status = "credential_unavailable"
		w.WriteHeader(http.StatusServiceUnavailable)
	} else {
		w.WriteHeader(http.StatusOK)
	}
	_ = json.NewEncoder(w).Encode(map[string]any{
		"status":                    status,
		"credential_reload_pending": reloadPending,
		"pid":                       os.Getpid(),
		"routes":                    routes,
		"providers":                 providers,
		"uptime":                    time.Since(p.startTime).Truncate(time.Second).String(),
	})
}

func (p *Proxy) handleMetrics(w http.ResponseWriter) {
	w.Header().Set(contentTypeHeader, jsonContentType)
	w.WriteHeader(http.StatusOK)
	_ = json.NewEncoder(w).Encode(p.tel.snapshot(time.Now().UTC()))
}

type statusRecorder struct {
	http.ResponseWriter
	status int
}

func (s *statusRecorder) WriteHeader(code int) {
	s.status = code
	s.ResponseWriter.WriteHeader(code)
}

func (s *statusRecorder) Flush() {
	if f, ok := s.ResponseWriter.(http.Flusher); ok {
		f.Flush()
	}
}

var probeResponse = map[string]any{
	"id":     "probe",
	"object": "chat.completion",
	"model":  ProbeModelID,
	"choices": []any{
		map[string]any{
			"index": 0,
			"message": map[string]any{
				"role":    "assistant",
				"content": "pong",
			},
			"finish_reason": "stop",
		},
	},
}

func (p *Proxy) handleProbe(w http.ResponseWriter) {
	w.Header().Set(contentTypeHeader, jsonContentType)
	w.WriteHeader(http.StatusOK)
	_ = json.NewEncoder(w).Encode(probeResponse)
}

const (
	// maxRequestBody is the maximum allowed request body size (25 MB).
	maxRequestBody = 25 << 20
	// maxResponseBody limits buffered upstream responses to 50 MiB.
	maxResponseBody = 50 << 20
)

func (p *Proxy) handleCompletions(w http.ResponseWriter, r *http.Request) {
	body, payload, ok := readJSONPayload(w, r)
	if !ok {
		return
	}

	modelVal := modelAliasFromRequest(r, payload)
	if modelVal == ProbeModelID {
		p.handleProbe(w)
		return
	}

	target, ok := p.lookupRoute(w, modelVal)
	if !ok {
		return
	}
	if routeCapability(target.Route) == CapabilityParser {
		p.handleParserPayload(w, r, payload, modelVal, target.Route, target.provider)
		return
	}
	if routeCapability(target.Route) != CapabilityChat {
		writeError(w, http.StatusBadRequest, "capability_mismatch",
			fmt.Sprintf("route %q has capability %q and cannot be used for inference", modelVal, routeCapability(target.Route)))
		return
	}

	p.forwardInference(w, r, body, payload, modelVal, target)
}

func (p *Proxy) handleInference(w http.ResponseWriter, r *http.Request) {
	body, payload, ok := readJSONPayload(w, r)
	if !ok {
		return
	}

	modelVal := modelAliasFromRequest(r, payload)
	if modelVal == ProbeModelID {
		p.handleProbe(w)
		return
	}

	target, ok := p.lookupRoute(w, modelVal)
	if !ok {
		return
	}
	if routeCapability(target.Route) != CapabilityChat {
		writeError(w, http.StatusBadRequest, "capability_mismatch",
			fmt.Sprintf("route %q has capability %q and cannot be used for inference", modelVal, routeCapability(target.Route)))
		return
	}

	p.forwardInference(w, r, body, payload, modelVal, target)
}

func (p *Proxy) forwardInference(w http.ResponseWriter, r *http.Request, body []byte, payload map[string]any, alias string, target resolvedRoute) {
	route, provider := target.Route, target.provider
	start := time.Now()
	sr := &statusRecorder{ResponseWriter: w, status: http.StatusOK}
	w = sr
	defer func() {
		p.tel.record(RequestRecord{
			Time:       start.UTC(),
			Method:     r.Method,
			Path:       r.URL.Path,
			Alias:      alias,
			Model:      route.Model,
			Provider:   route.Provider,
			LatMS:      int(time.Since(start) / time.Millisecond),
			StatusCode: sr.status,
		})
	}()
	body, ok := p.guardInference(w, r, body, payload, target)
	if !ok {
		return
	}

	translator := TranslatorForType(provider.Type)
	translated, err := translator.TranslateRequest(body, route, provider, r.URL.Path)
	if err != nil {
		writeRequestTranslationError(w, err)
		return
	}
	wantsStream, _ := payload["stream"].(bool)
	ctx, cancel := context.WithTimeout(r.Context(), inferenceRouteTimeout(route))
	defer cancel()
	upstreamReq, err := newInferenceUpstreamRequest(ctx, translated)
	if err != nil {
		writeError(w, http.StatusBadGateway, "upstream_error", "failed to build upstream request")
		return
	}
	resp, err := p.client.Do(upstreamReq)
	if err != nil {
		writeUpstreamRequestError(w, err, "upstream request timed out", "upstream request failed")
		return
	}
	defer func() { _ = resp.Body.Close() }()
	if wantsStream && resp.StatusCode < 400 {
		streamInferenceResponse(w, resp, translator)
		return
	}
	forwardInferenceResponse(w, resp, translator)
}

func writeRequestTranslationError(w http.ResponseWriter, err error) {
	var credentialsErr *ErrCredentialsMissing
	if errors.As(err, &credentialsErr) {
		writeError(w, http.StatusBadGateway, "credentials_missing", err.Error())
		return
	}
	writeError(w, http.StatusBadRequest, "translation_error", err.Error())
}

func inferenceRouteTimeout(route Route) time.Duration {
	timeout := time.Duration(route.Timeout) * time.Second
	if timeout <= 0 {
		return 60 * time.Second
	}
	return timeout
}

func newInferenceUpstreamRequest(ctx context.Context, translated TranslatedRequest) (*http.Request, error) {
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, translated.URL, bytes.NewReader(translated.Body))
	if err != nil {
		return nil, err
	}
	request.Header.Set(contentTypeHeader, jsonContentType)
	for key, value := range translated.Headers {
		request.Header.Set(key, value)
	}
	return request, nil
}

func streamInferenceResponse(w http.ResponseWriter, response *http.Response, translator Translator) {
	w.Header().Set(contentTypeHeader, "text/event-stream")
	w.Header().Set("Cache-Control", "no-cache")
	w.Header().Set("X-Accel-Buffering", "no")
	w.WriteHeader(response.StatusCode)
	flusher, canFlush := w.(http.Flusher)
	translated := translator.TranslateStream(response.Body)
	buffer := make([]byte, 4096)
	for {
		read, readErr := translated.Read(buffer)
		if read > 0 {
			_, _ = w.Write(buffer[:read])
			if canFlush {
				flusher.Flush()
			}
		}
		if readErr != nil {
			return
		}
	}
}

func readUpstreamBody(w http.ResponseWriter, r io.Reader, readError string) ([]byte, bool) {
	// Read one extra byte to distinguish an exact fit from a truncated body.
	body, err := io.ReadAll(io.LimitReader(r, maxResponseBody+1))
	// A reader can report the extra byte and an error together.
	if len(body) > maxResponseBody {
		// Let the agent distinguish the fixed limit from a transient 502.
		w.Header().Set("X-NOCA-Router-Error", "response_too_large")
		writeError(w, http.StatusBadGateway, "upstream_error", "upstream response exceeds the 50 MiB limit")
		return nil, false
	}
	if err != nil {
		writeError(w, http.StatusBadGateway, "upstream_error", readError)
		return nil, false
	}
	return body, true
}

func forwardInferenceResponse(w http.ResponseWriter, response *http.Response, translator Translator) {
	respBody, ok := readUpstreamBody(w, response.Body, "failed to read upstream response")
	if !ok {
		return
	}

	if response.StatusCode >= 400 {
		w.Header().Set(contentTypeHeader, response.Header.Get(contentTypeHeader))
		w.WriteHeader(response.StatusCode)
		_, _ = w.Write(respBody)
		return
	}

	translatedResp, err := translator.TranslateResponse(respBody)
	if err != nil {
		writeError(w, http.StatusBadGateway, "translation_error", fmt.Sprintf("response translation failed: %s", err.Error()))
		return
	}

	w.Header().Set(contentTypeHeader, jsonContentType)
	w.WriteHeader(response.StatusCode)
	_, _ = w.Write(translatedResp)
}

func (p *Proxy) handleParserPayload(w http.ResponseWriter, r *http.Request, payload map[string]any, modelVal string, route Route, provider Provider) {
	start := time.Now()
	sr := &statusRecorder{ResponseWriter: w, status: http.StatusOK}
	w = sr
	defer func() {
		p.tel.record(RequestRecord{
			Time:       start.UTC(),
			Method:     r.Method,
			Path:       r.URL.Path,
			Alias:      modelVal,
			Model:      route.Model,
			Provider:   route.Provider,
			LatMS:      int(time.Since(start) / time.Millisecond),
			StatusCode: sr.status,
		})
	}()

	image, _ := payload["image"].(string)
	if image == "" {
		writeError(w, http.StatusBadRequest, "bad_request", "parser request must include image")
		return
	}

	if routeCapability(route) != CapabilityParser {
		writeError(w, http.StatusBadRequest, "capability_mismatch",
			fmt.Sprintf("route %q has capability %q and cannot be used for parsing", modelVal, routeCapability(route)))
		return
	}

	baseURL, err := ResolveBaseURL(provider)
	if err != nil {
		writeError(w, http.StatusBadGateway, "upstream_error", fmt.Sprintf("resolve base URL: %s", err.Error()))
		return
	}
	apiKey, err := ResolveAPIKey(provider)
	if err != nil {
		var credErr *ErrCredentialsMissing
		if errors.As(err, &credErr) {
			writeError(w, http.StatusBadGateway, "credentials_missing", err.Error())
		} else {
			writeError(w, http.StatusBadGateway, "upstream_error", err.Error())
		}
		return
	}

	upstreamBody, err := json.Marshal(map[string]any{"image": image})
	if err != nil {
		writeError(w, http.StatusBadRequest, "bad_request", "failed to encode parser request")
		return
	}

	timeout := time.Duration(route.Timeout) * time.Second
	if timeout <= 0 {
		timeout = 30 * time.Second
	}
	ctx, cancel := context.WithTimeout(r.Context(), timeout)
	defer cancel()

	upstreamReq, err := http.NewRequestWithContext(ctx, http.MethodPost, baseURL, bytes.NewReader(upstreamBody))
	if err != nil {
		writeError(w, http.StatusBadGateway, "upstream_error", "failed to build upstream parser request")
		return
	}
	upstreamReq.Header.Set(contentTypeHeader, jsonContentType)
	upstreamReq.Header.Set("Accept", jsonContentType)
	if apiKey != "" {
		upstreamReq.Header.Set("Authorization", "Bearer "+apiKey)
	}

	resp, err := p.client.Do(upstreamReq)
	if err != nil {
		writeUpstreamRequestError(w, err, "upstream parser request timed out", "upstream parser request failed")
		return
	}
	defer func() { _ = resp.Body.Close() }()

	respBody, ok := readUpstreamBody(w, resp.Body, "failed to read upstream parser response")
	if !ok {
		return
	}
	w.Header().Set(contentTypeHeader, resp.Header.Get(contentTypeHeader))
	if w.Header().Get(contentTypeHeader) == "" {
		w.Header().Set(contentTypeHeader, jsonContentType)
	}
	w.WriteHeader(resp.StatusCode)
	_, _ = w.Write(respBody)
}

func readJSONPayload(w http.ResponseWriter, r *http.Request) ([]byte, map[string]any, bool) {
	body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxRequestBody))
	if err != nil {
		writeError(w, http.StatusBadRequest, "bad_request", "failed to read request body (max 25MB)")
		return nil, nil, false
	}
	var payload map[string]any
	// Token IDs must be checked as integers before any float rounding.
	decoder := json.NewDecoder(bytes.NewReader(body))
	decoder.UseNumber()
	if err := decoder.Decode(&payload); err != nil || len(bytes.Trim(body[decoder.InputOffset():], " \n\r\t")) != 0 {
		writeError(w, http.StatusBadRequest, "bad_request", "request body must be valid JSON")
		return nil, nil, false
	}
	return body, payload, true
}

func modelAliasFromRequest(r *http.Request, payload map[string]any) string {
	modelVal := r.Header.Get("X-Model-Id")
	if modelVal == "" {
		modelVal, _ = payload["model"].(string)
	}
	return modelVal
}

func routeCapability(route Route) string {
	if route.Capability == "" {
		return CapabilityChat
	}
	return route.Capability
}

// One snapshot keeps the model, vocabulary and policy together during reload.
type resolvedRoute struct {
	Route
	provider   Provider
	guardrails GuardrailsConfig
}

func (p *Proxy) lookupRoute(w http.ResponseWriter, alias string) (resolvedRoute, bool) {
	p.mu.RLock()
	route, routeOK := p.config.Routes[alias]
	rails := p.config.Guardrails
	var provider Provider
	var providerOK bool
	if routeOK {
		provider, providerOK = p.config.Providers[route.Provider]
	}
	p.mu.RUnlock()

	if !routeOK {
		writeError(w, http.StatusNotFound, "alias_not_found",
			fmt.Sprintf("no route found for model alias %q", alias))
		return resolvedRoute{}, false
	}
	if !providerOK {
		writeError(w, http.StatusBadGateway, "upstream_error",
			fmt.Sprintf("provider %q not found in config", route.Provider))
		return resolvedRoute{}, false
	}
	return resolvedRoute{Route: route, provider: provider, guardrails: rails}, true
}

func writeUpstreamRequestError(w http.ResponseWriter, err error, timeoutMessage, failurePrefix string) {
	if errors.Is(err, context.DeadlineExceeded) || strings.Contains(err.Error(), "context deadline exceeded") {
		writeError(w, http.StatusGatewayTimeout, "upstream_timeout", timeoutMessage)
	} else {
		writeError(w, http.StatusBadGateway, "upstream_error", fmt.Sprintf("%s: %s", failurePrefix, err.Error()))
	}
}

// writeError writes an OpenAI-format error JSON response.
func writeError(w http.ResponseWriter, status int, code, message string) {
	w.Header().Set(contentTypeHeader, jsonContentType)
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]any{
		"error": map[string]any{
			"message": message,
			"type":    "router_error",
			"code":    code,
		},
	})
}

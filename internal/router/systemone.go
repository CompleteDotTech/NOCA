// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package router

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"mime"
	"net/http"
	"os"
	"strings"
	"time"
)

const (
	systemOneURL           = "https://api.typesafe.ai/v1/systemone"
	systemOneModel         = "jev-1.16.0"
	imagesHeader           = "TypeSafe-Danger-Zone-Images"
	systemOneResponseLimit = 1 << 20
)

func (p *Proxy) handleSystemOne(w http.ResponseWriter, r *http.Request) {
	allowImages, available := p.systemOneAvailability(w)
	if !available {
		return
	}
	key := strings.TrimSpace(os.Getenv("NOCA_JEV_API_KEY"))
	if key == "" {
		writeError(w, http.StatusServiceUnavailable, "credentials_missing", "SystemOne credentials are unavailable")
		return
	}
	contentType, _, err := mime.ParseMediaType(r.Header.Get(contentTypeHeader))
	if err != nil || contentType != jsonContentType {
		writeError(w, http.StatusUnsupportedMediaType, "bad_request", "SystemOne requires JSON")
		return
	}
	payload, ok := readSystemOnePayload(w, r)
	if !ok {
		return
	}
	hasImages, valid := validateSystemOne(payload, r.Header, allowImages)
	if !valid {
		writeError(w, http.StatusBadRequest, "bad_request", "unsupported SystemOne request")
		return
	}
	body, err := json.Marshal(payload)
	if err != nil {
		writeError(w, http.StatusBadRequest, "bad_request", "invalid SystemOne request")
		return
	}
	if len(body) > maxRequestBody {
		writeError(w, http.StatusBadRequest, "bad_request", "SystemOne request exceeds 25MB")
		return
	}
	// The configuration may have changed while the caller uploaded the request body.
	allowImages, available = p.systemOneAvailability(w)
	if !available {
		return
	}
	if hasImages && !allowImages {
		writeError(w, http.StatusBadRequest, "bad_request", "unsupported SystemOne request")
		return
	}
	p.forwardSystemOne(w, r, body, key, hasImages)
}

func (p *Proxy) systemOneAvailability(w http.ResponseWriter) (allowImages, available bool) {
	p.mu.RLock()
	cfg, guardrails, credentialError := p.config.Jev, p.config.Guardrails.Enabled, p.credentialError
	if pending := p.pendingConfig; pending != nil {
		// Honor restrictions from a pending reload even while other providers' credentials are unavailable.
		cfg.Enabled = cfg.Enabled && pending.Jev.Enabled
		cfg.AllowImages = cfg.AllowImages && pending.Jev.AllowImages
		guardrails = guardrails || pending.Guardrails.Enabled
	}
	p.mu.RUnlock()
	if !cfg.Enabled {
		writeError(w, http.StatusNotFound, "not_found", "SystemOne is disabled")
		return false, false
	}
	if credentialError != nil || guardrails {
		writeError(w, http.StatusServiceUnavailable, "unavailable", "SystemOne is unavailable with the current router configuration")
		return false, false
	}
	return cfg.AllowImages, true
}

func readSystemOnePayload(w http.ResponseWriter, r *http.Request) (map[string]any, bool) {
	body, ok := readJSONBody(w, r)
	if !ok {
		return nil, false
	}
	var payload map[string]any
	decoder := json.NewDecoder(bytes.NewReader(body))
	decoder.UseNumber()
	if err := decoder.Decode(&payload); err == nil {
		if _, err := decoder.Token(); err == io.EOF {
			return payload, true
		}
	}
	writeError(w, http.StatusBadRequest, "bad_request", "request body must be valid JSON")
	return nil, false
}

func (p *Proxy) forwardSystemOne(w http.ResponseWriter, r *http.Request, body []byte, key string, hasImages bool) {
	start := time.Now()
	sr := &statusRecorder{ResponseWriter: w, status: http.StatusOK}
	w = sr
	defer func() {
		p.tel.record(RequestRecord{
			Time:       start.UTC(),
			Method:     r.Method,
			Path:       r.URL.Path,
			Alias:      systemOneModel,
			Model:      systemOneModel,
			Provider:   "typesafe",
			LatMS:      int(time.Since(start) / time.Millisecond),
			StatusCode: sr.status,
		})
	}()
	ctx, cancel := context.WithTimeout(r.Context(), 60*time.Second)
	defer cancel()
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, systemOneURL, bytes.NewReader(body))
	if err != nil {
		writeError(w, http.StatusBadGateway, "upstream_error", "failed to build SystemOne request")
		return
	}
	request.Header.Set(contentTypeHeader, jsonContentType)
	request.Header.Set("Accept", jsonContentType)
	request.Header.Set("Authorization", "Bearer "+key)
	if hasImages {
		request.Header.Set(imagesHeader, "true")
	}
	client := &http.Client{Transport: p.client.Transport, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	response, err := client.Do(request)
	if err != nil {
		writeSystemOneTransportError(w, err)
		return
	}
	defer func() { _ = response.Body.Close() }()
	writeSystemOneResponse(w, response)
}

func writeSystemOneTransportError(w http.ResponseWriter, err error) {
	if errors.Is(err, context.DeadlineExceeded) {
		writeError(w, http.StatusGatewayTimeout, "upstream_timeout", "SystemOne request timed out")
		return
	}
	writeError(w, http.StatusBadGateway, "upstream_error", "SystemOne request failed")
}

func validateSystemOne(payload map[string]any, header http.Header, allowImages bool) (bool, bool) {
	model, ok := payload["model"].(string)
	if !ok || model != systemOneModel {
		return false, false
	}
	for key := range payload {
		if key != "model" && key != "state" && key != "questions" && key != "assets" {
			return false, false
		}
	}
	if _, ok := payload["state"].(map[string]any); !ok {
		return false, false
	}
	questions, ok := payload["questions"].(map[string]any)
	if !ok || len(questions) == 0 {
		return false, false
	}
	images, valid := validateSystemOneAssets(payload)
	if !valid {
		return false, false
	}
	if !validSystemOneImageHeader(header, images, allowImages) || !validSystemOneQuestions(questions, images) {
		return false, false
	}
	return images, true
}

func validSystemOneImageHeader(header http.Header, images, allowImages bool) bool {
	values := header.Values(imagesHeader)
	if images {
		return allowImages && len(values) == 1 && values[0] == "true"
	}
	return len(values) == 0
}

func validSystemOneQuestions(questions map[string]any, images bool) bool {
	for _, raw := range questions {
		question, ok := raw.(map[string]any)
		if !ok {
			return false
		}
		kind, ok := question["type"].(string)
		if !ok || (kind != "choice" && kind != "noul" && (kind != "box" || !images)) {
			return false
		}
	}
	return true
}

func validateSystemOneAssets(payload map[string]any) (bool, bool) {
	raw, exists := payload["assets"]
	if !exists {
		return false, true
	}
	assets, ok := raw.(map[string]any)
	if !ok || len(assets) == 0 {
		return false, false
	}
	for _, rawAsset := range assets {
		asset, ok := rawAsset.(map[string]any)
		if !ok || len(asset) != 3 {
			return false, false
		}
		kind, kindOK := asset["type"].(string)
		format, formatOK := asset["format"].(string)
		if !kindOK || kind != "image" || !formatOK || (format != "png" && format != "jpg") {
			return false, false
		}
		data, ok := asset["data_base64"].(string)
		if !ok || data == "" {
			return false, false
		}
	}
	return true, true
}

func writeSystemOneResponse(w http.ResponseWriter, response *http.Response) {
	if response.StatusCode != http.StatusOK {
		writeError(w, http.StatusBadGateway, "upstream_error", "SystemOne provider rejected the request")
		return
	}
	body, err := io.ReadAll(io.LimitReader(response.Body, systemOneResponseLimit+1))
	if err != nil {
		writeSystemOneTransportError(w, err)
		return
	}
	if len(body) > systemOneResponseLimit || !json.Valid(body) {
		writeError(w, http.StatusBadGateway, "upstream_error", "invalid SystemOne response")
		return
	}
	w.Header().Set(contentTypeHeader, jsonContentType)
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(body)
}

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
	"strings"
	"time"
	"unicode/utf8"
)

// Allow the policy to echo the full text plus bounded metadata. JSON can
// encode a single input byte as a six-byte Unicode escape.
const guardrailsResponseOverhead = 1 << 20

// Bound the number of policy requests a single inference request can trigger.
const maxGuardrailChecks = 128

func (p *Proxy) guardInference(w http.ResponseWriter, r *http.Request, body []byte, payload map[string]any, target resolvedRoute) ([]byte, bool) {
	if !target.guardrails.Enabled {
		return body, true
	}
	decoded := false
	if r.URL.Path == "/v1/completions" {
		var err error
		decoded, err = normalizeTokenPrompt(payload, target.vocabulary)
		if errors.Is(err, errTokenConfig) {
			writeError(w, http.StatusServiceUnavailable, "guardrail_unavailable", err.Error())
			return nil, false
		}
		if err != nil {
			writeError(w, http.StatusBadRequest, "guardrail_input_unsupported", err.Error())
			return nil, false
		}
	}
	if decoded {
		var err error
		body, err = json.Marshal(payload)
		if err != nil || len(body) > maxRequestBody {
			writeError(w, http.StatusBadRequest, "guardrail_input_unsupported", "decoded prompt exceeds the request limit")
			return nil, false
		}
	}
	return body, p.checkGuardrails(w, r, payload, target.guardrails, decoded)
}

// checkGuardrails checks user text before any request reaches a model.
// Requests without a user message (for example, tool continuations) are outside
// the input-rail scope. Output and tool-result rails are not implemented here.
func (p *Proxy) checkGuardrails(w http.ResponseWriter, r *http.Request, payload map[string]any, cfg GuardrailsConfig, decoded bool) bool {
	inputs, err := guardrailsUserInputs(r.URL.Path, payload)
	if err != nil {
		writeError(w, http.StatusBadRequest, "guardrail_input_unsupported", err.Error())
		return false
	}

	// The provider processes each prompt independently. Check them in order
	// under one deadline and forward the batch only after every check passes.
	ctx, cancel := context.WithTimeout(r.Context(), time.Duration(cfg.TimeoutSeconds)*time.Second)
	defer cancel()
	prompts, err := inputs.promptsToCheck(ctx, decoded, maxRequestBody)
	if ctx.Err() != nil {
		writeError(w, http.StatusServiceUnavailable, "guardrail_unavailable", "input guardrail check cancelled or timed out")
		return false
	}
	if err != nil {
		writeError(w, http.StatusBadRequest, "guardrail_input_unsupported", err.Error())
		return false
	}
	for _, input := range prompts {
		if ctx.Err() != nil {
			writeError(w, http.StatusServiceUnavailable, "guardrail_unavailable", "input guardrail check cancelled or timed out")
			return false
		}
		if inputs.suffix != "" {
			input += "\n" + inputs.suffix
		}
		if !p.checkGuardrailInput(ctx, w, cfg, input) {
			return false
		}
	}
	return true
}

func (p *Proxy) checkGuardrailInput(ctx context.Context, w http.ResponseWriter, cfg GuardrailsConfig, input string) bool {
	status, err := p.runGuardrailsCheck(ctx, cfg, input)
	if err != nil {
		writeError(w, http.StatusServiceUnavailable, "guardrail_unavailable", "input guardrail check failed")
		return false
	}
	switch status {
	case "passed":
		return true
	case "blocked":
		writeError(w, http.StatusForbidden, "guardrail_blocked", "input blocked by guardrails")
	default: // Modified or unknown results cannot safely forward the original request.
		writeError(w, http.StatusServiceUnavailable, "guardrail_unavailable", "input guardrail check did not pass")
	}
	return false
}

func (p *Proxy) runGuardrailsCheck(ctx context.Context, cfg GuardrailsConfig, input string) (string, error) {
	requestBody, err := json.Marshal(map[string]any{
		"model":      cfg.Model,
		"messages":   []map[string]string{{"role": "user", "content": input}},
		"guardrails": map[string]any{"config_id": cfg.ConfigID, "rail_types": []string{"input"}},
	})
	if err != nil {
		return "", err
	}
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, strings.TrimRight(cfg.URL, "/")+"/v1/checks", bytes.NewReader(requestBody))
	if err != nil {
		return "", err
	}
	request.Header.Set(contentTypeHeader, jsonContentType)
	// Do not follow redirects: the user input must only be sent to the configured service.
	client := &http.Client{Transport: p.client.Transport, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	response, err := client.Do(request)
	if err != nil {
		return "", err
	}
	defer func() { _ = response.Body.Close() }()
	if response.StatusCode != http.StatusOK {
		return "", fmt.Errorf("guardrails returned HTTP %d", response.StatusCode)
	}
	limit := min(int64(maxResponseBody), guardrailsResponseOverhead+6*int64(len(input)))
	return decodeGuardrailsResult(response.Body, input, limit)
}

// Reject ambiguous decisions, including repeated fields with different casing.
// encoding/json otherwise accepts the last value of each field.
type guardrailField struct {
	value *string
}

func (field *guardrailField) UnmarshalJSON(data []byte) error {
	if field.value != nil || len(data) == 0 || data[0] != '"' {
		return errors.New("invalid or repeated guardrail field")
	}
	return json.Unmarshal(data, &field.value)
}

func decodeGuardrailsResult(reader io.Reader, input string, limit int64) (string, error) {
	data, err := io.ReadAll(io.LimitReader(reader, limit+1))
	if err != nil || int64(len(data)) > limit || !utf8.Valid(data) {
		return "", errors.New("invalid or oversized guardrails response")
	}
	var result struct {
		Status  guardrailField `json:"status"`
		Content guardrailField `json:"content"`
	}
	if err := json.Unmarshal(data, &result); err != nil {
		return "", fmt.Errorf("decode guardrails response: %w", err)
	}
	if result.Status.value == nil || *result.Status.value == "" || result.Content.value == nil {
		return "", errors.New("guardrails response is missing status or content")
	}
	if strings.EqualFold(*result.Status.value, "passed") && *result.Content.value != input {
		return "", errors.New("guardrails passed status changed input content")
	}
	return strings.ToLower(*result.Status.value), nil
}

type guardrailInputs struct {
	prompts []string
	// Keep the shared suffix separate so a large suffix is only copied one prompt at a time.
	suffix string
}

// Validate the whole batch before the first policy call. Count a shared
// suffix once per check, without copying it or rescanning it for blank prompts.
func (inputs guardrailInputs) promptsToCheck(ctx context.Context, decoded bool, remaining int) ([]string, error) {
	suffixSize := len(inputs.suffix)
	if suffixSize > 0 {
		suffixSize++ // newline between prompt and suffix
	}
	skipBlank := !decoded && strings.TrimSpace(inputs.suffix) == ""
	prompts := make([]string, 0, min(len(inputs.prompts), maxGuardrailChecks))
	for _, prompt := range inputs.prompts {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		if skipBlank && strings.TrimSpace(prompt) == "" {
			continue
		}
		if len(prompts) >= maxGuardrailChecks || len(prompt)+suffixSize > remaining {
			return nil, errors.New("guardrail batch exceeds the check or input size limit; split the batch")
		}
		remaining -= len(prompt) + suffixSize
		prompts = append(prompts, prompt)
	}
	return prompts, nil
}

func guardrailsUserInputs(path string, payload map[string]any) (guardrailInputs, error) {
	// Parser requests are handled separately before inference forwarding.
	switch path {
	case "/v1/embeddings":
		return guardrailInputs{}, nil
	case "/v1/chat/completions":
		return conversationInput(chatUserInput(payload["messages"]))
	case "/v1/responses":
		return conversationInput(responsesUserInput(payload["input"]))
	case "/v1/completions":
		return completionsUserInputs(payload)
	default:
		return guardrailInputs{}, errors.New("unsupported inference path for input guardrails")
	}
}

// User messages within one conversation share a single policy decision.
func conversationInput(text string, found bool, err error) (guardrailInputs, error) {
	if err != nil || !found {
		return guardrailInputs{}, err
	}
	return guardrailInputs{prompts: []string{text}}, nil
}

func completionsUserInputs(payload map[string]any) (guardrailInputs, error) {
	prompt, hasPrompt := payload["prompt"]
	messages, hasMessages := payload["messages"]
	if _, hasInput := payload["input"]; hasInput || hasPrompt == hasMessages {
		return guardrailInputs{}, errors.New("completions require either prompt or messages as the only input")
	}
	if hasMessages {
		if payload["suffix"] != nil {
			return guardrailInputs{}, errors.New("completion suffix requires a prompt")
		}
		return conversationInput(chatUserInput(messages))
	}

	texts, err := completionPrompts(prompt)
	if err != nil {
		return guardrailInputs{}, err
	}
	suffix, ok := payload["suffix"].(string)
	if !ok && payload["suffix"] != nil {
		return guardrailInputs{}, errors.New("completion suffix must be text")
	}
	return guardrailInputs{prompts: texts, suffix: suffix}, nil
}

func completionPrompts(prompt any) ([]string, error) {
	if text, ok := prompt.(string); ok {
		return []string{text}, nil
	}
	batch, ok := prompt.([]any)
	if !ok || len(batch) == 0 {
		return nil, errors.New("completion prompt must be text or a non-empty array of strings")
	}
	texts := make([]string, 0, len(batch))
	for _, raw := range batch {
		text, ok := raw.(string)
		if !ok {
			return nil, errors.New("input guardrails only support text prompts")
		}
		texts = append(texts, text)
	}
	return texts, nil
}

func chatUserInput(input any) (string, bool, error) {
	messages, ok := input.([]any)
	if !ok {
		return "", false, errors.New("chat messages must be an array")
	}
	var inputs []string
	for _, raw := range messages {
		msg, ok := raw.(map[string]any)
		if !ok {
			return "", false, errors.New("chat message must be an object")
		}
		if msg["role"] != "user" {
			continue
		}
		input, err := userTextContent(msg["content"], "text")
		if err != nil {
			return "", false, err
		}
		inputs = append(inputs, input)
	}
	return strings.Join(inputs, "\n"), len(inputs) > 0, nil
}

func responsesUserInput(input any) (string, bool, error) {
	if text, ok := input.(string); ok {
		return text, true, nil
	}
	items, ok := input.([]any)
	if !ok {
		return "", false, errors.New("responses input must be a string or array")
	}
	var inputs []string
	for _, raw := range items {
		item, ok := raw.(map[string]any)
		if !ok {
			return "", false, errors.New("responses input item must be an object")
		}
		if item["role"] != "user" {
			continue
		}
		text, err := userTextContent(item["content"], "input_text")
		if err != nil {
			return "", false, err
		}
		inputs = append(inputs, text)
	}
	return strings.Join(inputs, "\n"), len(inputs) > 0, nil
}

func userTextContent(content any, textType string) (string, error) {
	if text, ok := content.(string); ok {
		return text, nil
	}
	parts, ok := content.([]any)
	if !ok {
		return "", errors.New("user content must be text or text parts")
	}
	var texts []string
	for _, part := range parts {
		block, ok := part.(map[string]any)
		if !ok || block["type"] != textType {
			return "", errors.New("non-text user content is not supported by input guardrails")
		}
		text, ok := block["text"].(string)
		if !ok {
			return "", errors.New("user text part has no text")
		}
		texts = append(texts, text)
	}
	return strings.Join(texts, "\n"), nil
}

// SPDX-License-Identifier: Apache-2.0

package responses

import (
	"bufio"
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"slices"
	"strings"
)

func invalidStream() *Error {
	return &Error{Status: http.StatusBadGateway, Code: "stream_invalid"}
}

func interrupted() *Error {
	return &Error{Status: http.StatusBadGateway, Code: "stream_interrupted"}
}

// Bound both a single event and the full decoded stream, including comments
// and keepalives. Do not forward deltas, even if they appear to form a call.
const maxEventBytes = 25 << 20

func readStream(r io.Reader, tools toolSet, limit int64, timing *textTiming) ([]byte, *Error) {
	reader := &io.LimitedReader{R: r, N: limit + 1}
	scanner := bufio.NewScanner(reader)
	scanner.Buffer(nil, maxEventBytes)
	var event frame
	started := false
	for scanner.Scan() {
		if reader.N == 0 {
			return nil, invalidStream()
		}
		line := scanner.Bytes()
		if len(line) != 0 {
			if !event.add(line) {
				return nil, invalidStream()
			}
			continue
		}
		if len(event.data) == 0 {
			event = frame{}
			continue
		}
		result, err := event.result(tools, started, timing)
		if err != nil || result != nil {
			return result, err
		}
		started = true
		event = frame{}
	}
	// HTTP 200 already acknowledged the request. Even a timeout before
	// the first data frame cannot prove generation never started.
	return nil, interrupted()
}

type frame struct {
	name string
	data []byte
}

func (f *frame) add(line []byte) bool {
	field, value, _ := bytes.Cut(line, []byte(":"))
	value = bytes.TrimPrefix(value, []byte(" "))
	switch string(field) {
	case "", "id", "retry":
		// SSE comment or optional metadata.
	case "event":
		f.name = string(value)
	case "data":
		if len(f.data)+len(value)+1 > maxEventBytes {
			return false
		}
		f.data = append(f.data, value...)
		f.data = append(f.data, '\n')
	default:
		return false
	}
	return true
}

// An SSE failure has no HTTP error status. Keep specific terminal plan
// errors, but only retry known transient errors before any response data.
func (e providerError) streamFailure(started bool) *Error {
	detail := e.failure(0)
	if detail.Status < 500 {
		return detail
	}
	if started || (detail.Code == "upstream_error" && e.Code != "server_error") {
		return interrupted()
	}
	return detail
}

func (f *frame) result(tools toolSet, started bool, timing *textTiming) ([]byte, *Error) {
	if bytes.Equal(bytes.TrimSpace(f.data), []byte("[DONE]")) {
		return nil, interrupted()
	}
	var event struct {
		Type     string          `json:"type"`
		Response json.RawMessage `json:"response"`
		Error    *providerError  `json:"error"`
		providerError
	}
	if json.Unmarshal(f.data, &event) != nil || event.Type == "" || (f.name != "" && f.name != event.Type) {
		return nil, invalidStream()
	}
	switch event.Type {
	case "response.output_text.delta":
		return nil, timing.observe(f.data)
	case "response.completed":
		if event.Error != nil || !tools.validResponse(event.Response) {
			return nil, invalidStream()
		}
		return event.Response, nil
	case "response.failed":
		var failed struct {
			Error *providerError `json:"error"`
		}
		if json.Unmarshal(event.Response, &failed) != nil || failed.Error == nil {
			return nil, invalidStream()
		}
		return nil, failed.Error.streamFailure(started)
	case "response.incomplete":
		return nil, &Error{Status: http.StatusBadGateway, Code: "response_incomplete"}
	case "error":
		if event.Error != nil {
			return nil, event.Error.streamFailure(started)
		}
		return nil, event.streamFailure(started)
	default:
		if !strings.HasPrefix(event.Type, "response.") {
			return nil, invalidStream()
		}
		return nil, nil
	}
}

type outputItem struct {
	ID, Type, Status, Name, Namespace, Role string
	CallID                                  string `json:"call_id"`
	Arguments                               *string
	EncryptedContent                        *string `json:"encrypted_content"`
	Summary                                 []struct {
		Type string
		Text *string
	}
	Content []struct {
		Type          string
		Text, Refusal *string
		Logprobs      []*struct{}
	}
}

func (item outputItem) validReasoning() bool {
	if item.Status != "" && item.Status != "completed" {
		return false
	}
	// PydanticAI drops encrypted reasoning on replay without its item ID.
	if item.EncryptedContent != nil && strings.TrimSpace(item.ID) == "" {
		return false
	}
	for _, part := range item.Summary {
		if part.Type != "summary_text" || part.Text == nil {
			return false
		}
	}
	for _, part := range item.Content {
		if part.Type != "reasoning_text" || part.Text == nil {
			return false
		}
	}
	return true
}

func validArguments(args *string) bool {
	return args != nil && strings.HasPrefix(strings.TrimSpace(*args), "{") && json.Valid([]byte(*args))
}

func (item outputItem) validMessage() bool {
	if item.Status != "completed" || item.Role != "assistant" || len(item.Content) == 0 {
		return false
	}
	for _, part := range item.Content {
		switch part.Type {
		case "output_text":
			if part.Text == nil || slices.Contains(part.Logprobs, nil) {
				return false
			}
		case "refusal":
			if part.Refusal == nil {
				return false
			}
		default:
			return false
		}
	}
	return true
}

func (item outputItem) valid(tools toolSet, seen map[string]bool) bool {
	switch item.Type {
	case "message":
		return item.validMessage()
	case "reasoning":
		return item.validReasoning()
	case "function_call":
		if item.Status != "completed" || !validArguments(item.Arguments) || item.CallID == "" || seen[item.CallID] ||
			item.Namespace == "" || tools[item.Name] != item.Namespace {
			return false
		}
		seen[item.CallID] = true
		return true
	default:
		return false
	}
}

// PydanticAI retries turns containing only reasoning or empty text. These
// items can accompany a result, but cannot complete a turn on their own.
func (item outputItem) hasResult() bool {
	if item.Type != "message" {
		return item.Type == "function_call"
	}
	for _, part := range item.Content {
		if part.Type == "refusal" || (part.Text != nil && strings.TrimSpace(*part.Text) != "") {
			return true
		}
	}
	return false
}

func (t toolSet) validResponse(raw json.RawMessage) bool {
	var response struct {
		ID, Object, Model, Status string
		Error                     *json.RawMessage
		IncompleteDetails         *json.RawMessage `json:"incomplete_details"`
		// The SDK reads these fields when present. Check their wire types
		// while preserving the original metadata in the returned JSON.
		CreatedAt *float64 `json:"created_at"`
		Usage     *struct{}
		Output    []outputItem
	}
	if json.Unmarshal(raw, &response) != nil || response.ID == "" || response.Object != "response" || response.Model == "" ||
		response.Status != "completed" || response.Error != nil || response.IncompleteDetails != nil {
		return false
	}
	seen := make(map[string]bool)
	hasResult := false
	for _, item := range response.Output {
		if !item.valid(t, seen) {
			return false
		}
		hasResult = hasResult || item.hasResult()
	}
	return hasResult
}

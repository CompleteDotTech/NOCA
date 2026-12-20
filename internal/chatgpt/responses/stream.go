// SPDX-License-Identifier: Apache-2.0

package responses

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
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

func readStream(r io.Reader, tools toolSet, limit int64) ([]byte, *Error) {
	reader := &io.LimitedReader{R: r, N: limit + 1}
	scanner := bufio.NewScanner(reader)
	scanner.Buffer(nil, maxEventBytes)
	var event frame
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
		if len(event.data) > 0 {
			result, err := event.result(tools)
			if err != nil || result != nil {
				return result, err
			}
		}
		event = frame{}
	}
	if errors.Is(scanner.Err(), context.DeadlineExceeded) {
		return nil, transportFailure(scanner.Err())
	}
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

func (f *frame) result(tools toolSet) ([]byte, *Error) {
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
	case "response.completed":
		if !tools.validResponse(event.Response) {
			return nil, invalidStream()
		}
		return event.Response, nil
	case "response.failed":
		var failed struct {
			Error providerError `json:"error"`
		}
		if json.Unmarshal(event.Response, &failed) != nil {
			return nil, invalidStream()
		}
		return nil, failed.Error.failure(0)
	case "response.incomplete":
		return nil, &Error{Status: http.StatusBadGateway, Code: "response_incomplete"}
	case "error":
		if event.Error != nil {
			return nil, event.Error.failure(0)
		}
		return nil, event.failure(0)
	default:
		if !strings.HasPrefix(event.Type, "response.") {
			return nil, invalidStream()
		}
		return nil, nil
	}
}

type outputItem struct {
	Type, Status, Name, Namespace, Role string
	CallID                              string `json:"call_id"`
	Arguments                           *string
	Content                             []struct {
		Type          string
		Text, Refusal *string
	}
}

func (item outputItem) validMessage() bool {
	if item.Status != "completed" || item.Role != "assistant" || len(item.Content) == 0 {
		return false
	}
	for _, part := range item.Content {
		switch part.Type {
		case "output_text":
			if part.Text == nil {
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
		return item.Status == "" || item.Status == "completed"
	case "function_call":
		if item.Status != "completed" || item.Arguments == nil || item.CallID == "" || seen[item.CallID] ||
			item.Namespace == "" || tools[item.Name] != item.Namespace {
			return false
		}
		seen[item.CallID] = true
		return true
	default:
		return false
	}
}

func (t toolSet) validResponse(raw json.RawMessage) bool {
	var response struct {
		ID, Object, Model, Status string
		Error                     *json.RawMessage
		Output                    []outputItem
	}
	if json.Unmarshal(raw, &response) != nil || response.ID == "" || response.Object != "response" || response.Model == "" ||
		response.Status != "completed" || response.Error != nil || len(response.Output) == 0 {
		return false
	}
	seen := make(map[string]bool)
	for _, item := range response.Output {
		if !item.valid(t, seen) {
			return false
		}
	}
	return true
}

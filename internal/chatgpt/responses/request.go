// SPDX-License-Identifier: Apache-2.0

package responses

import (
	"bytes"
	"encoding/json"
	"net/http"
	"regexp"
)

type object = map[string]any

// toolSet records the exact namespace expected on a model-generated call.
type toolSet map[string]string

const namespace = "noca"

var functionName = regexp.MustCompile(`^[a-zA-Z0-9_-]{1,128}$`)

func badRequest(code, param string) *Error {
	return &Error{Status: http.StatusBadRequest, Code: code, Param: param}
}

func requestTooLarge() *Error {
	return &Error{Status: http.StatusRequestEntityTooLarge, Code: "request_too_large"}
}

func translate(body []byte, model string, tier ServiceTier) ([]byte, toolSet, error) {
	if len(body) > MaxRequestBytes {
		return nil, nil, requestTooLarge()
	}
	var request object
	dec := json.NewDecoder(bytes.NewReader(body))
	dec.UseNumber() // Keep large integer schema constraints and tool results exact.
	if !json.Valid(body) || dec.Decode(&request) != nil || request == nil {
		return nil, nil, badRequest("invalid_request", "")
	}
	if model == "" || request["model"] != model {
		return nil, nil, badRequest("model_mismatch", "model")
	}
	if err := checkParams(request); err != nil {
		return nil, nil, err
	}
	// Only the host can opt into additional plan usage. Reject agent-supplied
	// service_tier above, then include the bound tier in the encoded size check.
	switch tier {
	case Standard:
	case Fast, Ultrafast:
		request["service_tier"] = tier
	default:
		return nil, nil, badRequest("unsupported_parameter", "service_tier")
	}
	tools := make(toolSet)
	if err := tools.group(request); err != nil {
		return nil, nil, err
	}
	if err := tools.normalizeInput(request["input"]); err != nil {
		return nil, nil, err
	}
	if !tools.validChoice(request["tool_choice"]) {
		return nil, nil, badRequest("invalid_tool", "tool_choice")
	}
	return encodeRequest(request, tools)
}

func encodeRequest(request object, tools toolSet) ([]byte, toolSet, error) {
	request["store"], request["stream"] = false, true
	payload, err := json.Marshal(request)
	if err != nil {
		return nil, nil, badRequest("invalid_request", "")
	}
	// Namespace wrapping and JSON escaping can expand an otherwise valid body.
	if len(payload) > MaxRequestBytes {
		return nil, nil, requestTooLarge()
	}
	return payload, tools, nil
}

func checkParams(request object) error {
	for k := range request {
		switch k {
		case "model", "instructions", "input", "store", "stream", "tools", "tool_choice",
			"parallel_tool_calls", "include", "reasoning", "text":
		case "previous_response_id", "conversation", "temperature", "max_output_tokens", "top_p", "service_tier":
			return badRequest("unsupported_parameter", k)
		default:
			return badRequest("unsupported_parameter", "")
		}
	}
	return nil
}

func (t toolSet) group(request object) error {
	raw, found := request["tools"]
	if !found {
		return nil
	}
	tools, ok := raw.([]any)
	if !ok {
		return badRequest("invalid_tool", "tools")
	}
	if len(tools) == 0 {
		delete(request, "tools")
		return nil
	}
	if err := t.add(tools, namespace); err != nil {
		return err
	}
	request["tools"] = []object{{
		"type": "namespace", "name": namespace,
		"description": "NOCA local tools and structured results.", "tools": tools,
	}}
	return nil
}

func (t toolSet) add(tools []any, group string) error {
	for _, raw := range tools {
		tool, _ := raw.(object)
		name, _ := tool["name"].(string)
		if tool["type"] != "function" || !functionName.MatchString(name) || t[name] != "" {
			return badRequest("invalid_tool", "tools")
		}
		if group == "" {
			// Each additional_tools function has its own implicit namespace.
			t[name] = name
		} else {
			t[name] = group
		}
	}
	return nil
}

func (t toolSet) validChoice(raw any) bool {
	switch choice := raw.(type) {
	case nil:
		return true
	case string:
		return choice == "auto" || choice == "none" || (choice == "required" && len(t) > 0)
	case object:
		if choice["type"] == "function" {
			name, _ := choice["name"].(string)
			return t[name] != ""
		}
	}
	return false
}

func (t toolSet) normalizeInput(raw any) error {
	items, ok := raw.([]any)
	if !ok || len(items) == 0 {
		return badRequest("invalid_request", "input")
	}
	for _, rawItem := range items {
		item, _ := rawItem.(object)
		if err := t.normalizeItem(item); err != nil {
			return err
		}
	}
	return nil
}

func (t toolSet) normalizeItem(item object) error {
	switch item["type"] {
	case "message", nil:
		switch item["role"] {
		case "system":
			item["role"] = "developer"
		case "user", "assistant", "developer":
		default:
			return badRequest("invalid_request", "input")
		}
	case "reasoning", "function_call_output":
		// The local checkpoint owns encrypted reasoning and matching call IDs.
	case "function_call":
		return t.replay(item)
	case "additional_tools":
		tools, _ := item["tools"].([]any)
		if item["role"] != "developer" || len(tools) == 0 {
			return badRequest("invalid_tool", "input")
		}
		return t.add(tools, "")
	default:
		return badRequest("unsupported_parameter", "input")
	}
	return nil
}

func (t toolSet) replay(item object) error {
	name, _ := item["name"].(string)
	expected := t[name]
	// A disconnected MCP server drops its additional_tools definitions. The
	// SDK still replays each historical call with its original self-namespace.
	// Never add a historical tool to the set allowed for new model calls.
	if expected == "" {
		expected = namespace
		if item["namespace"] == name {
			expected = name
		}
	}
	if !functionName.MatchString(name) || (item["namespace"] != nil && item["namespace"] != expected) {
		return badRequest("invalid_tool", "input")
	}
	item["namespace"] = expected
	return nil
}

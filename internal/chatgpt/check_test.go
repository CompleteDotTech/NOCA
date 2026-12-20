// SPDX-License-Identifier: Apache-2.0

package chatgpt

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"image/png"
	"strings"
	"testing"

	"github.com/NVIDIA/NOCA/internal/chatgpt/responses"
)

const testPlan = `{"steps":[{"id":"s1","profile":"computer_use","description":"Read image"}]}`
const testAssessment = `{"conclusion":"blue","requirements":[{"requirement_id":"r1","status":"satisfied","reason":"Saw the color","evidence":[{"step_id":"s1","observation_id":"obs-1"}]}]}`

func checkReply(t *testing.T, name, args string) []byte {
	t.Helper()
	data, err := json.Marshal(map[string]any{
		"id": "resp-test", "object": "response", "status": "completed", "model": "test",
		"output": []any{
			map[string]any{"type": "reasoning", "id": "rs-test", "summary": []string{}, "encrypted_content": "opaque"},
			map[string]string{
				"type": "function_call", "status": "completed", "id": "fc-test", "call_id": "call-test",
				"name": name, "namespace": "noca", "arguments": args,
			},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	return data
}

type checkRequest struct {
	Model         string
	Store, Stream *bool
	Choice        string `json:"tool_choice"`
	Tools         []struct {
		Type, Name string
		Parameters struct{ Required []string }
	}
	Input []json.RawMessage
}

func verifyCheckRequest(t *testing.T, ctx context.Context, body []byte) checkRequest {
	t.Helper()
	var request checkRequest
	if err := json.Unmarshal(body, &request); err != nil {
		t.Fatal(err)
	}
	if ctx != t.Context() || request.Model != "test" || request.Store == nil || *request.Store ||
		request.Stream == nil || *request.Stream || request.Choice != "required" || len(request.Tools) != 1 {
		t.Fatal("expected buffered required-tool request")
	}
	tool := request.Tools[0]
	if tool.Type != "function" || len(tool.Parameters.Required) == 0 {
		t.Fatal("missing NOCA function schema")
	}
	return request
}

func TestCheckRoundTrip(t *testing.T) {
	previous, err := runCheck(t, "blue", "")
	if err != nil {
		t.Fatal(err)
	}
	if current, err := runCheck(t, "blue", previous); current == previous || err == nil {
		t.Fatal("a citation from a previous check must not pass")
	}
	if _, err := runCheck(t, "red", ""); err == nil {
		t.Fatal("accepted the wrong color with a valid citation")
	}
}

func TestAcceleratedCheckRequiresServedTier(t *testing.T) {
	for _, tc := range []struct {
		requested responses.ServiceTier
		served    string
		pass      bool
	}{
		{responses.Standard, "", true},
		{responses.Fast, "priority", true},
		{responses.Fast, "fast", true},
		{responses.Ultrafast, "ultrafast", true},
		{responses.Fast, "", false},
		{responses.Fast, "default", false},
		{responses.Ultrafast, "priority", false},
		{responses.Ultrafast, "private-data", false},
	} {
		reply := checkReply(t, "propose_plan", testPlan)
		if tc.served != "" {
			reply = append([]byte(`{"service_tier":"`+tc.served+`",`), reply[1:]...)
		}
		_, err := parseCheckCall(reply, "propose_plan", tc.requested)
		if (err == nil) != tc.pass || (err != nil && strings.Contains(err.Error(), "private-data")) {
			t.Errorf("requested %q, reported %q: %v", tc.requested, tc.served, err)
		}
	}
}

func runCheck(t *testing.T, color, citation string) (string, error) {
	t.Helper()
	var observation string
	calls := 0
	err := Check(t.Context(), "test", responses.Standard, func(ctx context.Context, body []byte) ([]byte, error) {
		calls++
		request := verifyCheckRequest(t, ctx, body)
		tool := request.Tools[0]
		if calls == 1 {
			if len(request.Input) != 1 || tool.Name != "propose_plan" {
				t.Fatal("expected planning request")
			}
			return checkReply(t, tool.Name, testPlan), nil
		}
		if calls != 2 || len(request.Input) != 5 || tool.Name != "assess" {
			t.Fatal("expected assessment with five history items")
		}
		observation = verifyCheckHistory(t, request.Input)
		if strings.Count(string(body), observation) != 1 {
			t.Fatal("only the tool result should supply the observation ID")
		}
		if citation == "" {
			citation = observation
		}
		answer := strings.NewReplacer("obs-1", citation, "blue", color).Replace(testAssessment)
		return checkReply(t, tool.Name, answer), nil
	})
	if calls != 2 {
		t.Fatalf("Check: %d calls, error %v", calls, err)
	}
	return observation, err
}

func verifyCheckHistory(t *testing.T, input []json.RawMessage) string {
	t.Helper()
	var reasoning, call, result map[string]any
	for i, item := range []*map[string]any{&reasoning, &call, &result} {
		if err := json.Unmarshal(input[i+1], item); err != nil {
			t.Fatal(err)
		}
	}
	if reasoning["encrypted_content"] != "opaque" || call["namespace"] != "noca" || call["id"] != "fc-test" ||
		call["arguments"] != testPlan || result["type"] != "function_call_output" || result["call_id"] != "call-test" {
		t.Fatal("continuation lost opaque reasoning, tool identity or matching result")
	}
	var message struct{ Content []map[string]string }
	if err := json.Unmarshal(input[4], &message); err != nil || len(message.Content) != 2 {
		t.Fatal("missing image message")
	}
	image := message.Content[1]
	data, ok := strings.CutPrefix(image["image_url"], "data:image/png;base64,")
	if !ok || image["type"] != "input_image" {
		t.Fatal("missing inline synthetic PNG")
	}
	img, err := png.Decode(base64.NewDecoder(base64.StdEncoding, strings.NewReader(data)))
	if err != nil {
		t.Fatal(err)
	}
	if r, g, b, a := img.At(0, 0).RGBA(); r != 0 || g != 0 || b != 65535 || a != 65535 {
		t.Fatal("synthetic image should be opaque blue")
	}
	var output map[string]string
	raw, _ := result["output"].(string)
	if json.Unmarshal([]byte(raw), &output) != nil || output["step_id"] != "s1" || output["observation_id"] == "" {
		t.Fatal("missing evidence in the tool result")
	}
	return output["observation_id"]
}

func TestCheckRejectsInvalidResults(t *testing.T) {
	good := checkReply(t, "propose_plan", testPlan)
	for _, tc := range []struct {
		name    string
		replies [][]byte
	}{
		{"malformed", [][]byte{[]byte("private-data")}},
		{"incomplete call", [][]byte{[]byte(strings.Replace(string(good), "completed", "incomplete", 1))}},
		{"wrong function", [][]byte{checkReply(t, "private-data", testPlan)}},
		{"wrong namespace", [][]byte{[]byte(strings.Replace(string(good), "noca", "private-data", 1))}},
		{"invalid plan", [][]byte{checkReply(t, "propose_plan", "private-data")}},
		{"guessed citation", [][]byte{good, checkReply(t, "assess", testAssessment)}},
		{"wrong evidence", [][]byte{good, checkReply(t, "assess", strings.Replace(testAssessment, "obs-1", "private-data", 1))}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			count := 0
			err := Check(t.Context(), "test", responses.Standard, func(context.Context, []byte) ([]byte, error) {
				count++
				return tc.replies[count-1], nil
			})
			if count != len(tc.replies) || err == nil || strings.Contains(err.Error(), "private-data") {
				t.Fatalf("expected sanitized failure on call %d", len(tc.replies))
			}
		})
	}
}

func TestCheckPreservesProviderErrors(t *testing.T) {
	failure := errors.New("model unavailable")
	for _, failAt := range []int{1, 2} {
		count := 0
		err := Check(t.Context(), "test", responses.Standard, func(context.Context, []byte) ([]byte, error) {
			count++
			if count == failAt {
				return nil, failure
			}
			return checkReply(t, "propose_plan", testPlan), nil
		})
		if count != failAt || !errors.Is(err, failure) {
			t.Fatalf("expected provider error on call %d", failAt)
		}
	}
}

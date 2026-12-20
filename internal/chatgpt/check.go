// SPDX-License-Identifier: Apache-2.0

package chatgpt

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"errors"
	"image"
	"image/color"
	"image/png"
	"strings"

	"github.com/NVIDIA/NOCA/internal/chatgpt/responses"
)

// The check uses narrow, deterministic instances of the planner's Plan and
// Assessment schemas. Neither of these tools can act on a target.
const planSchema = `{
  "type": "object", "additionalProperties": false, "required": ["steps"],
  "properties": {
    "steps": {"type": "array", "items": {
      "type": "object", "additionalProperties": false, "required": ["id", "profile", "description"],
      "properties": {
        "id": {"type": "string", "enum": ["s1"]},
        "profile": {"type": "string", "enum": ["computer_use"]},
        "description": {"type": "string"}
      }
    }}
  }
}`

const assessmentSchema = `{
  "type": "object", "additionalProperties": false, "required": ["conclusion", "requirements"],
  "properties": {
    "conclusion": {"type": "string", "enum": ["red", "green", "blue"]},
    "requirements": {"type": "array", "items": {
      "type": "object", "additionalProperties": false,
      "required": ["requirement_id", "status", "reason", "evidence"],
      "properties": {
        "requirement_id": {"type": "string", "enum": ["r1"]},
        "status": {"type": "string", "enum": ["satisfied", "unknown"]},
        "reason": {"type": "string"},
        "evidence": {"type": "array", "items": {
          "type": "object", "additionalProperties": false, "required": ["step_id", "observation_id"],
          "properties": {
            "step_id": {"type": "string"},
            "observation_id": {"type": "string"}
          }
        }}
      }
    }}
  }
}`

// Check exercises required tool calls, stateless continuation and image input
// in two requests. All input is synthetic. Never print a model's output.
func Check(ctx context.Context, model string, tier responses.ServiceTier, complete func(context.Context, []byte) ([]byte, error)) error {
	input := []any{map[string]string{
		"role": "user", "content": "Propose exactly one computer_use step s1 to identify the color of a test image (requirement r1).",
	}}
	call := func(name, schema string) (checkCall, error) {
		body, err := json.Marshal(map[string]any{
			"model": model, "input": input, "store": false, "stream": false,
			"include": []string{"reasoning.encrypted_content"}, "tool_choice": "required",
			"tools": []any{map[string]any{
				"type": "function", "name": name, "strict": true, "parameters": json.RawMessage(schema),
			}},
		})
		if err != nil {
			return checkCall{}, err
		}
		reply, err := complete(ctx, body)
		if err != nil {
			return checkCall{}, err
		}
		return parseCheckCall(reply, name, tier)
	}
	plan, err := call("propose_plan", planSchema)
	if err != nil {
		return err
	}
	if !validPlan(plan.arguments) {
		return errors.New("model check returned an invalid single-step plan")
	}

	var data bytes.Buffer
	square := image.NewPaletted(image.Rect(0, 0, 64, 64), color.Palette{color.RGBA{B: 255, A: 255}})
	if err := png.Encode(&data, square); err != nil {
		return err
	}
	for _, item := range plan.output {
		input = append(input, item)
	}
	// Only the replayed tool result supplies the citation. A model that sees
	// just the final user message cannot pass by echoing a fixed observation ID.
	observation := "obs-" + rand.Text()
	result, err := json.Marshal(map[string]string{"step_id": "s1", "observation_id": observation})
	if err != nil {
		return err
	}
	input = append(input,
		map[string]string{"type": "function_call_output", "call_id": plan.id, "output": string(result)},
		map[string]any{"role": "user", "content": []any{
			map[string]string{"type": "input_text", "text": "Assess requirement r1. Return the image color as the conclusion and cite the exact step_id and observation_id from the tool result."},
			map[string]string{"type": "input_image", "image_url": "data:image/png;base64," + base64.StdEncoding.EncodeToString(data.Bytes())},
		}},
	)
	assessment, err := call("assess", assessmentSchema)
	if err != nil {
		return err
	}
	if !validAssessment(assessment.arguments, observation) {
		return errors.New("model check failed to identify the test color and cite its observation")
	}
	return nil
}

type checkCall struct {
	id        string
	arguments string
	output    []json.RawMessage
}

func parseCheckCall(reply []byte, name string, tier responses.ServiceTier) (checkCall, error) {
	var response struct {
		Status string
		Output []json.RawMessage
		Tier   string `json:"service_tier"`
	}
	invalid := errors.New("model check expected one completed noca." + name + " call")
	if json.Unmarshal(reply, &response) != nil || response.Status != "completed" {
		return checkCall{}, invalid
	}
	// A successful response can be served at a different speed. Don't claim
	// success for an explicit acceleration check without confirmation.
	if !tier.Accepts(response.Tier) {
		return checkCall{}, errors.New("OpenAI did not confirm the requested speed in the completed response")
	}
	call := checkCall{output: response.Output}
	for _, item := range response.Output {
		var part struct {
			Type, Name, Namespace, Arguments, Status string
			CallID                                   string `json:"call_id"`
		}
		if json.Unmarshal(item, &part) != nil || (part.Status != "" && part.Status != "completed") {
			return checkCall{}, invalid
		}
		switch part.Type {
		case "reasoning", "message":
			continue
		case "function_call":
			if call.id != "" || part.Name != name || part.Namespace != "noca" || part.CallID == "" {
				return checkCall{}, invalid
			}
			call.id, call.arguments = part.CallID, part.Arguments
		default:
			return checkCall{}, invalid
		}
	}
	if call.id == "" {
		return checkCall{}, invalid
	}
	return call, nil
}

func validPlan(args string) bool {
	var plan struct {
		Steps []struct{ ID, Profile, Description string }
	}
	if json.Unmarshal([]byte(args), &plan) != nil || len(plan.Steps) != 1 {
		return false
	}
	step := plan.Steps[0]
	return step.ID == "s1" && step.Profile == "computer_use" && strings.TrimSpace(step.Description) != ""
}

func validAssessment(args, observation string) bool {
	var assessment struct {
		Conclusion   string
		Requirements []struct {
			ID             string `json:"requirement_id"`
			Status, Reason string
			Evidence       []struct {
				Step        string `json:"step_id"`
				Observation string `json:"observation_id"`
			}
		}
	}
	if json.Unmarshal([]byte(args), &assessment) != nil || len(assessment.Requirements) != 1 {
		return false
	}
	result := assessment.Requirements[0]
	return assessment.Conclusion == "blue" && result.ID == "r1" && result.Status == "satisfied" &&
		strings.TrimSpace(result.Reason) != "" && len(result.Evidence) == 1 &&
		result.Evidence[0].Step == "s1" && result.Evidence[0].Observation == observation
}

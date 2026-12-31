// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package logview

import (
	"bufio"
	"encoding/json"
	"fmt"
	"os"
	"sort"
	"strings"

	"github.com/NVIDIA/NOCA/internal/termtext"
)

const scannerBufferSize = 1024 * 1024

// ExecutionEvent represents one parsed execution log entry.
type ExecutionEvent struct {
	Type            string         `json:"type"`
	Timestamp       string         `json:"ts"`
	Level           string         `json:"level"`
	Message         string         `json:"message"`
	Source          string         `json:"source,omitempty"`
	Agent           string         `json:"agent,omitempty"`
	RawType         string         `json:"raw_type,omitempty"`
	WorkflowContext map[string]any `json:"workflow_context,omitempty"`
	Data            map[string]any `json:"data,omitempty"`
}

// MergedExecutionEvent associates a run ID with one event for all-runs views.
type MergedExecutionEvent struct {
	ExecutionID string
	Event       ExecutionEvent
}

// UnmarshalJSON accepts both legacy simulated events and real harness events.
func (e *ExecutionEvent) UnmarshalJSON(data []byte) error {
	type executionEventAlias ExecutionEvent
	var payload struct {
		executionEventAlias
		Timestamp string `json:"timestamp"`
	}
	if err := json.Unmarshal(data, &payload); err != nil {
		return err
	}

	*e = ExecutionEvent(payload.executionEventAlias)
	if e.Timestamp == "" {
		e.Timestamp = payload.Timestamp
	}
	if e.Type == "audit" {
		// Shared Store audit metadata lives inside data. Keep the complete
		// payload for the details pane, but summarize it in the scrolling view.
		if value, ok := e.Data["timestamp"].(string); ok && e.Timestamp == "" {
			e.Timestamp = value
		}
		if value, ok := e.Data["source"].(string); ok && e.Source == "" {
			e.Source = value
		}
		if value, ok := e.Data["event"].(string); ok {
			e.RawType = value
		}
		if e.Message == "" {
			e.Message = nativeAuditMessage(e.Data, e.RawType)
		}
	}
	if strings.TrimSpace(e.Message) == "" {
		e.Message = deriveExecutionEventMessage(*e)
	}
	return nil
}

func nativeAuditMessage(data map[string]any, kind string) string {
	for _, key := range []string{"message", "text"} {
		if value, ok := data[key].(string); ok && value != "" {
			return value
		}
	}
	if item, ok := data["item"].(map[string]any); ok {
		if text, ok := item["text"].(string); ok {
			return text
		}
		if command, ok := item["command"].(string); ok {
			return fmt.Sprintf("%s: %s (exit %v)", item["status"], command, item["exit_code"])
		}
		if tool, ok := item["tool"].(string); ok {
			return fmt.Sprintf("%s: %v", tool, item["status"])
		}
	}
	if strings.HasPrefix(kind, "service_request") {
		message := fmt.Sprintf("%v %v %v", data["service"], data["method"], data["path"])
		if status := data["status_code"]; status != nil {
			message += fmt.Sprintf(" -> %v", status)
		}
		return message
	}
	if kind != "" {
		return kind
	}
	return "audit"
}

// LoadExecutionEventsFile reads newline-delimited JSON events from path.
func LoadExecutionEventsFile(path string) (events []ExecutionEvent, err error) {
	file, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer func() {
		if closeErr := file.Close(); err == nil && closeErr != nil {
			err = closeErr
		}
	}()

	scanner := bufio.NewScanner(file)
	scanner.Buffer(make([]byte, 64*1024), scannerBufferSize)
	events = make([]ExecutionEvent, 0)
	for lineNo := 1; scanner.Scan(); lineNo++ {
		line := strings.TrimSpace(scanner.Text())
		if line == "" {
			continue
		}

		var event ExecutionEvent
		if err := json.Unmarshal([]byte(line), &event); err != nil {
			return nil, fmt.Errorf("%s:%d: %w", path, lineNo, err)
		}

		events = append(events, event)
	}

	if err := scanner.Err(); err != nil {
		return nil, err
	}

	return events, nil
}

// FormatExecutionEventRow renders a compact table row for one event.
func FormatExecutionEventRow(event ExecutionEvent) string {
	parts := make([]string, 0, 5)
	if event.Timestamp != "" {
		parts = append(parts, event.Timestamp)
	}
	if event.Level != "" {
		parts = append(parts, event.Level)
	}
	if event.Source != "" {
		parts = append(parts, event.Source)
	} else if event.RawType != "" {
		parts = append(parts, event.RawType)
	} else if event.Type != "" {
		parts = append(parts, event.Type)
	}
	if event.Agent != "" {
		parts = append(parts, event.Agent)
	}
	if event.Message != "" {
		parts = append(parts, event.Message)
	}
	return termtext.Escape(strings.Join(parts, " "))
}

// BuildExecutionRun derives display metadata for one execution file.
func BuildExecutionRun(id string, events []ExecutionEvent) ExecutionRun {
	return ExecutionRun{
		ID:         id,
		Events:     events,
		StartedAt:  deriveExecutionStartedAt(events),
		Status:     deriveExecutionStatus(events),
		EventCount: len(events),
		Summary:    deriveExecutionSummary(events),
	}
}

// MergeExecutionRuns flattens runs into a single chronologically ordered stream.
func MergeExecutionRuns(runs []ExecutionRun) []MergedExecutionEvent {
	rows := make([]MergedExecutionEvent, 0)
	for _, run := range runs {
		for _, event := range run.Events {
			rows = append(rows, MergedExecutionEvent{
				ExecutionID: run.ID,
				Event:       event,
			})
		}
	}

	sort.SliceStable(rows, func(i, j int) bool {
		return rows[i].Event.Timestamp < rows[j].Event.Timestamp
	})
	return rows
}

func deriveExecutionStartedAt(events []ExecutionEvent) string {
	for _, event := range events {
		if event.Type == "task_started" && event.Timestamp != "" {
			return event.Timestamp
		}
	}

	var earliest string
	for _, event := range events {
		if event.Timestamp == "" {
			continue
		}
		if earliest == "" || event.Timestamp < earliest {
			earliest = event.Timestamp
		}
	}
	return earliest
}

func deriveExecutionStatus(events []ExecutionEvent) string {
	for i := len(events) - 1; i >= 0; i-- {
		event := events[i]
		switch event.Type {
		case "task_completed", "workflow_completed":
			return "completed"
		case "task_failed", "workflow_execution_error":
			return "error"
		case "task_cancelled":
			return "cancelled"
		case "fatal":
			return "fatal"
		}
	}
	if len(events) > 0 {
		return "running"
	}
	return "unknown"
}

func deriveExecutionSummary(events []ExecutionEvent) string {
	for _, event := range events {
		if strings.TrimSpace(event.Message) != "" {
			return event.Message
		}
	}
	return ""
}

// FormatMergedExecutionEventRow renders a merged all-runs table row.
func FormatMergedExecutionEventRow(row MergedExecutionEvent) string {
	return termtext.Escape(row.ExecutionID) + " " + FormatExecutionEventRow(row.Event)
}

// FormatExecutionEventDetails renders a structured detail view for one execution event.
func FormatExecutionEventDetails(executionID string, event ExecutionEvent) []string {
	lines := []string{
		"Execution: " + executionID,
		"Execution Event",
	}

	lines = appendExecutionField(lines, "Timestamp", event.Timestamp)
	lines = appendExecutionField(lines, "Level", event.Level)
	lines = appendExecutionField(lines, "Source", event.Source)
	lines = appendExecutionField(lines, "Agent", event.Agent)
	lines = appendExecutionField(lines, "Type", event.Type)
	lines = appendExecutionField(lines, "Raw Type", event.RawType)

	if taskID, ok := event.WorkflowContext["task_id"]; ok {
		lines = appendExecutionField(lines, "Task ID", fmt.Sprint(taskID))
	}

	if strings.TrimSpace(event.Message) != "" {
		lines = append(lines, "", "Message:", event.Message)
	}

	lines = appendExecutionMap(lines, "Workflow Context:", event.WorkflowContext, "task_id")
	lines = appendExecutionMap(lines, "Data:", event.Data, "")
	// Escape after formatting to cover arbitrary nested data and map keys.
	for i, line := range lines {
		lines[i] = termtext.Escape(line)
	}
	return lines
}

func appendExecutionField(lines []string, label, value string) []string {
	if strings.TrimSpace(value) == "" {
		return lines
	}
	return append(lines, fmt.Sprintf("%s: %s", label, value))
}

func appendExecutionMap(lines []string, title string, values map[string]any, excluded string) []string {
	keys := make([]string, 0, len(values))
	for key := range values {
		if excluded != "" && key == excluded {
			continue
		}
		keys = append(keys, key)
	}
	sort.Strings(keys)
	if len(keys) == 0 {
		return lines
	}
	lines = append(lines, "", title)
	for _, key := range keys {
		lines = append(lines, fmt.Sprintf("%s: %v", key, values[key]))
	}
	return lines
}

func deriveExecutionEventMessage(event ExecutionEvent) string {
	if len(event.Data) == 0 {
		return ""
	}

	status := dataString(event.Data, "status")
	stepID := dataString(event.Data, "step_id")
	stepText := dataString(event.Data, "step_text")
	if stepText != "" {
		prefix := strings.Join(nonEmptyStrings(status, stepID), " ")
		if prefix != "" {
			return prefix + ": " + stepText
		}
		return stepText
	}

	for _, key := range []string{"message", "error", "summary", "result"} {
		if value := dataString(event.Data, key); value != "" {
			return value
		}
	}

	if status != "" || stepID != "" {
		return strings.Join(nonEmptyStrings(status, stepID), " ")
	}

	keys := make([]string, 0, len(event.Data))
	for key := range event.Data {
		keys = append(keys, key)
	}
	sort.Strings(keys)

	parts := make([]string, 0, len(keys))
	for _, key := range keys {
		parts = append(parts, fmt.Sprintf("%s=%v", key, event.Data[key]))
	}
	return strings.Join(parts, " ")
}

func dataString(data map[string]any, key string) string {
	value, ok := data[key]
	if !ok || value == nil {
		return ""
	}
	return strings.TrimSpace(fmt.Sprint(value))
}

func nonEmptyStrings(values ...string) []string {
	nonEmpty := make([]string, 0, len(values))
	for _, value := range values {
		if strings.TrimSpace(value) != "" {
			nonEmpty = append(nonEmpty, value)
		}
	}
	return nonEmpty
}

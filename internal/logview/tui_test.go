// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package logview

import (
	"fmt"
	"strings"
	"testing"
	"unicode"
	"unicode/utf8"

	tea "github.com/charmbracelet/bubbletea"
	"github.com/charmbracelet/x/ansi"
)

type viewerTestSource struct {
	data  Dataset
	err   error
	calls int
}

func TestLogViewerEscapesTerminalControls(t *testing.T) {
	events, err := decodeManagedExecutionEvents([]byte(`{
		"task_id":"run\u0007",
		"events":[{"type":"audit","data":{"source":"tool\u007f","item":{"text":"雪\u001b"},"extra":{"key\u0007":"nested\u009b"}}}]
	}`))
	if err != nil {
		t.Fatal(err)
	}
	run := BuildExecutionRun("run\x07", events)
	check := func(name, got string, want ...string) {
		t.Helper()
		if strings.ContainsAny(got, "\x07\x7f\u009b") || strings.Contains(got, "雪\x1b") {
			t.Errorf("%s has raw log controls: %q", name, got)
		}
		for _, part := range want {
			if !strings.Contains(ansi.Strip(got), part) {
				t.Errorf("%s missing %q in %q", name, part, got)
			}
		}
	}
	check("container", renderContainerRow("[time] 雪\x1b"), "雪\\u001b")
	check("summary", FormatExecutionEventRow(events[0]), "tool\\u007f", "雪\\u001b")
	check("execution", renderExecutionEventRow(events[0], true), "tool\\u007f", "雪\\u001b")
	check("sidebar", renderExecutionSidebarRow(run, false, false), "run\\u0007")
	check("detail", strings.Join(FormatExecutionEventDetails(run.ID, events[0]), "\n"),
		"key\\u0007", "nested\\u009b", "run\\u0007")
}

func TestContainerScopeNoteTracksDatasetAndTab(t *testing.T) {
	model := NewViewerModel(Dataset{ContainerNote: "Showing events for task: task-1"})
	model.width, model.height = 100, 24
	if !strings.Contains(ansi.Strip(model.View()), "Showing events for task: task-1") {
		t.Fatal("missing active task note")
	}
	const idle = "No active task: showing events from all persisted tasks."
	model = model.applyRefreshedDataset(Dataset{ContainerNote: idle})
	if !strings.Contains(ansi.Strip(model.View()), idle) {
		t.Fatal("missing refreshed idle note")
	}
	model.activeTab = TabExecution
	if strings.Contains(ansi.Strip(model.View()), idle) {
		t.Fatal("container scope leaked into Execution tab")
	}
}

func (s *viewerTestSource) Load() (Dataset, error) {
	s.calls++
	return s.data, s.err
}

type renderedCell struct {
	ch      rune
	reverse bool
}

func renderedCells(raw string) []renderedCell {
	cells := make([]renderedCell, 0, len(raw))
	reverse := false

	for i := 0; i < len(raw); {
		if raw[i] == '\x1b' && i+1 < len(raw) && raw[i+1] == '[' {
			end, nextReverse, ok := parseRenderedCellEscape(raw, i, reverse)
			if !ok {
				break
			}
			reverse = nextReverse
			i = end + 1
			continue
		}

		r, size := utf8.DecodeRuneInString(raw[i:])
		cells = append(cells, renderedCell{ch: r, reverse: reverse})
		i += size
	}

	return cells
}

func parseRenderedCellEscape(raw string, start int, reverse bool) (int, bool, bool) {
	end := start + 2
	for end < len(raw) && raw[end] != 'm' {
		end++
	}
	if end == len(raw) {
		return end, reverse, false
	}
	params := strings.Split(raw[start+2:end], ";")
	if len(params) == 1 && params[0] == "" {
		params = []string{"0"}
	}
	for _, param := range params {
		switch param {
		case "0", "27":
			reverse = false
		case "7":
			reverse = true
		}
	}
	return end, reverse, true
}

func executionBodyLines(view string, height int) []string {
	lines := strings.Split(view, "\n")
	return lines[3 : 3+height]
}

func TestViewerModelStaticModelDoesNotScheduleRefresh(t *testing.T) {
	model := NewViewerModel(Dataset{})
	if model.Init() != nil {
		t.Fatal("Init() returned a command for a static model")
	}
}

func TestViewerModelSourceBackedModelSchedulesRefresh(t *testing.T) {
	model := newRefreshingViewerModel(Dataset{}, &viewerTestSource{})
	if model.Init() == nil {
		t.Fatal("Init() returned nil, want refresh tick command")
	}
}

func TestViewerModelRefreshTickLoadsSourceAndSchedulesNextTick(t *testing.T) {
	source := &viewerTestSource{data: Dataset{Target: "demo", ContainerLines: []string{"ready"}}}
	model := newRefreshingViewerModel(Dataset{Target: "demo"}, source)

	next, loadCmd := model.Update(viewerRefreshTickMsg{})
	if loadCmd == nil {
		t.Fatal("refresh tick returned nil load command")
	}
	if source.calls != 0 {
		t.Fatalf("source calls before command execution = %d, want 0", source.calls)
	}

	next, scheduleCmd := next.(ViewerModel).Update(loadCmd())
	updated := next.(ViewerModel)
	if source.calls != 1 {
		t.Fatalf("source calls = %d, want 1", source.calls)
	}
	if scheduleCmd == nil {
		t.Fatal("refresh result returned nil, want next tick command")
	}
	if got := updated.data.ContainerLines; len(got) != 1 || got[0] != "ready" {
		t.Fatalf("container lines = %#v, want [ready]", got)
	}
}

func TestViewerModelRefreshFailureRetainsDataAndClearsAfterRecovery(t *testing.T) {
	model := newRefreshingViewerModel(Dataset{
		Target:         "demo",
		ContainerLines: []string{"last good line"},
	}, &viewerTestSource{})
	model.width = 120

	next, cmd := model.Update(viewerRefreshResultMsg{err: fmt.Errorf("temporary failure")})
	failed := next.(ViewerModel)
	if cmd == nil {
		t.Fatal("failed refresh returned nil, want next tick command")
	}
	if got := failed.data.ContainerLines; len(got) != 1 || got[0] != "last good line" {
		t.Fatalf("container lines after failed refresh = %#v, want [last good line]", got)
	}
	if got := failed.containerRows; len(got) != 1 || got[0] != "last good line" {
		t.Fatalf("container rows after failed refresh = %#v, want [last good line]", got)
	}
	if footer := failed.footerText(); !strings.Contains(footer, "refresh error: temporary failure") {
		t.Fatalf("footer = %q, want refresh error", footer)
	}

	next, cmd = failed.Update(viewerRefreshResultMsg{data: Dataset{
		Target:         "demo",
		ContainerLines: []string{"recovered"},
	}})
	recovered := next.(ViewerModel)
	if cmd == nil {
		t.Fatal("successful refresh returned nil, want next tick command")
	}
	if recovered.refreshErr != nil {
		t.Fatalf("refreshErr = %v, want nil", recovered.refreshErr)
	}
	if got := recovered.data.ContainerLines; len(got) != 1 || got[0] != "recovered" {
		t.Fatalf("container lines after recovery = %#v, want [recovered]", got)
	}
	if got := recovered.containerRows; len(got) != 1 || got[0] != "recovered" {
		t.Fatalf("container rows after recovery = %#v, want [recovered]", got)
	}
	if footer := recovered.footerText(); strings.Contains(footer, "refresh error:") {
		t.Fatalf("footer = %q, want refresh error cleared", footer)
	}
}

func TestViewerModelRefreshErrorAppearsInExecutionFooter(t *testing.T) {
	model := newRefreshingViewerModel(Dataset{Target: "demo"}, &viewerTestSource{})
	model.activeTab = TabExecution
	model.width = 120

	next, _ := model.Update(viewerRefreshResultMsg{err: fmt.Errorf("temporary failure")})
	footer := next.(ViewerModel).footerText()
	if !strings.HasPrefix(footer, "refresh error: temporary failure") {
		t.Fatalf("execution footer = %q, want refresh error first", footer)
	}
}

func TestViewerModelRefreshErrorIsSafeForRenderedFooter(t *testing.T) {
	model := newRefreshingViewerModel(Dataset{
		Target:         "demo",
		ContainerLines: []string{"last good line", "second line"},
	}, &viewerTestSource{})
	model.width = 120
	model.height = 8
	unsafeMessage := "  temporary\n\t\x1b[31mfailure\x1b[0m \x07 details " + strings.Repeat("x", 512)

	next, _ := model.Update(viewerRefreshResultMsg{err: fmt.Errorf("%s", unsafeMessage)})
	updated := next.(ViewerModel)
	view := updated.View()
	lines := strings.Split(view, "\n")

	if len(lines) != updated.height {
		t.Fatalf("line count = %d, want %d; view = %q", len(lines), updated.height, view)
	}
	footerLine := lines[len(lines)-2]
	footer := ansi.Strip(footerLine)
	if !strings.Contains(footer, "refresh error: temporary failure details") {
		t.Fatalf("footer = %q, want normalized refresh error", footer)
	}
	if !strings.Contains(footer, "...") {
		t.Fatalf("footer = %q, want visible truncation suffix", footer)
	}
	if strings.Contains(view, "\x1b[31m") || strings.Contains(view, "\x07") {
		t.Fatalf("view contains injected terminal control: %q", view)
	}
	if strings.ContainsAny(footer, "\r\n") {
		t.Fatalf("footer contains a line break: %q", footer)
	}
	for _, r := range footer {
		if unicode.IsControl(r) {
			t.Fatalf("footer contains control character %U: %q", r, footer)
		}
	}
	if width := ansi.StringWidth(footerLine); width > updated.width {
		t.Fatalf("footer width = %d, want <= %d; footer = %q", width, updated.width, footerLine)
	}
	if got := updated.refreshErr.Error(); got != unsafeMessage {
		t.Fatalf("refreshErr = %q, want original error unchanged", got)
	}
}

func TestViewerModelRefreshErrorUsesDisplayFallbackForEmptyMessage(t *testing.T) {
	model := newRefreshingViewerModel(Dataset{Target: "demo"}, &viewerTestSource{})
	model.width = 120
	model.height = 7

	next, _ := model.Update(viewerRefreshResultMsg{err: fmt.Errorf("\x1b[31m\x1b[0m\x07")})
	view := next.(ViewerModel).View()
	lines := strings.Split(view, "\n")
	footer := ansi.Strip(lines[len(lines)-2])
	if !strings.Contains(footer, "refresh error: unknown error") {
		t.Fatalf("footer = %q, want refresh error fallback", footer)
	}
}

func TestViewerModelSuccessfulRefreshFollowsNewestRowsWhenAutoScrollEnabled(t *testing.T) {
	model := newRefreshingViewerModel(Dataset{
		Target:         "demo",
		ContainerLines: []string{"container-1", "container-2", "container-3"},
		Executions: []ExecutionRun{
			{
				ID: "run-current",
				Events: []ExecutionEvent{
					{Message: "event-1"},
					{Message: "event-2"},
					{Message: "event-3"},
				},
			},
		},
	}, &viewerTestSource{})
	model.width = 32
	model.height = 8

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyDown})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)
	if model.selectedDetailRow != model.executionDetailRowCount()-1 {
		t.Fatalf("selectedDetailRow = %d, want initial newest row %d", model.selectedDetailRow, model.executionDetailRowCount()-1)
	}

	next, _ = model.Update(viewerRefreshResultMsg{data: Dataset{
		Target:         "demo",
		ContainerLines: []string{"container-1", "container-2", "container-3", "container-4", "container-5"},
		Executions: []ExecutionRun{
			{
				ID: "run-current",
				Events: []ExecutionEvent{
					{Message: "event-1"},
					{Message: "event-2"},
					{Message: "event-3"},
					{Message: "event-4"},
					{Message: "event-5"},
				},
			},
		},
	}})
	updated := next.(ViewerModel)

	if updated.containerOffset != updated.maxOffset(TabContainer) {
		t.Fatalf("containerOffset = %d, want max offset %d", updated.containerOffset, updated.maxOffset(TabContainer))
	}
	if updated.executionOffset != updated.maxOffset(TabExecution) {
		t.Fatalf("executionOffset = %d, want max offset %d", updated.executionOffset, updated.maxOffset(TabExecution))
	}
	if updated.selectedDetailRow != updated.executionDetailRowCount()-1 {
		t.Fatalf("selectedDetailRow = %d, want newest row %d", updated.selectedDetailRow, updated.executionDetailRowCount()-1)
	}
}

func TestViewerModelSuccessfulRefreshFollowsNewestRowsAfterReturningToExecutionSidebar(t *testing.T) {
	model := newRefreshingViewerModel(Dataset{
		Executions: []ExecutionRun{
			{
				ID: "run-current",
				Events: []ExecutionEvent{
					{Message: "event-1"},
					{Message: "event-2"},
					{Message: "event-3"},
					{Message: "event-4"},
				},
			},
		},
	}, &viewerTestSource{})
	model.width = 32
	model.height = 8

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyDown})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyLeft})
	model = next.(ViewerModel)
	if model.executionFocus != executionFocusSidebar {
		t.Fatalf("executionFocus = %v, want sidebar focus", model.executionFocus)
	}
	if !model.detailSelectionReady {
		t.Fatal("detailSelectionReady = false, want stale selection precondition")
	}

	next, _ = model.Update(viewerRefreshResultMsg{data: Dataset{
		Executions: []ExecutionRun{
			{
				ID: "run-current",
				Events: []ExecutionEvent{
					{Message: "event-1"},
					{Message: "event-2"},
					{Message: "event-3"},
					{Message: "event-4"},
					{Message: "event-5"},
					{Message: "event-6"},
					{Message: "event-7"},
					{Message: "event-8"},
				},
			},
		},
	}})
	updated := next.(ViewerModel)

	if !updated.executionAutoScroll {
		t.Fatal("executionAutoScroll = false, want true after refresh")
	}
	if updated.executionOffset != updated.maxOffset(TabExecution) {
		t.Fatalf("executionOffset = %d, want max offset %d", updated.executionOffset, updated.maxOffset(TabExecution))
	}
}

func TestViewerModelSuccessfulRefreshPreservesManualOffsets(t *testing.T) {
	model := newRefreshingViewerModel(Dataset{
		Target: "demo",
		ContainerLines: []string{
			"container-row-1-with-long-content-for-horizontal-scrolling",
			"container-row-2-with-long-content-for-horizontal-scrolling",
			"container-row-3-with-long-content-for-horizontal-scrolling",
			"container-row-4-with-long-content-for-horizontal-scrolling",
			"container-row-5-with-long-content-for-horizontal-scrolling",
		},
		Executions: []ExecutionRun{
			{
				ID: "run-current",
				Events: []ExecutionEvent{
					{Message: "execution-row-1-with-long-content-for-horizontal-scrolling"},
					{Message: "execution-row-2-with-long-content-for-horizontal-scrolling"},
					{Message: "execution-row-3-with-long-content-for-horizontal-scrolling"},
					{Message: "execution-row-4-with-long-content-for-horizontal-scrolling"},
					{Message: "execution-row-5-with-long-content-for-horizontal-scrolling"},
				},
			},
		},
	}, &viewerTestSource{})
	model.width = 32
	model.height = 8
	model.containerAutoScroll = false
	model.executionAutoScroll = false
	model.containerOffset = 2
	model.executionOffset = 2
	model.containerHorizontal = 4
	model.executionHorizontal = 5

	if max := model.maxOffset(TabContainer); max < model.containerOffset {
		t.Fatalf("initial container max offset = %d, want at least %d", max, model.containerOffset)
	}
	if max := model.maxOffset(TabExecution); max < model.executionOffset {
		t.Fatalf("initial execution max offset = %d, want at least %d", max, model.executionOffset)
	}
	if max := model.maxHorizontalOffset(TabContainer); max < model.containerHorizontal {
		t.Fatalf("initial container max horizontal offset = %d, want at least %d", max, model.containerHorizontal)
	}
	if max := model.maxHorizontalOffset(TabExecution); max < model.executionHorizontal {
		t.Fatalf("initial execution max horizontal offset = %d, want at least %d", max, model.executionHorizontal)
	}

	next, _ := model.Update(viewerRefreshResultMsg{data: Dataset{
		Target: "demo",
		ContainerLines: []string{
			"container-row-1-with-long-content-for-horizontal-scrolling",
			"container-row-2-with-long-content-for-horizontal-scrolling",
			"container-row-3-with-long-content-for-horizontal-scrolling",
			"container-row-4-with-long-content-for-horizontal-scrolling",
			"container-row-5-with-long-content-for-horizontal-scrolling",
			"container-row-6-with-long-content-for-horizontal-scrolling",
		},
		Executions: []ExecutionRun{
			{
				ID: "run-current",
				Events: []ExecutionEvent{
					{Message: "execution-row-1-with-long-content-for-horizontal-scrolling"},
					{Message: "execution-row-2-with-long-content-for-horizontal-scrolling"},
					{Message: "execution-row-3-with-long-content-for-horizontal-scrolling"},
					{Message: "execution-row-4-with-long-content-for-horizontal-scrolling"},
					{Message: "execution-row-5-with-long-content-for-horizontal-scrolling"},
					{Message: "execution-row-6-with-long-content-for-horizontal-scrolling"},
				},
			},
		},
	}})
	updated := next.(ViewerModel)

	if max := updated.maxOffset(TabContainer); max < model.containerOffset {
		t.Fatalf("refreshed container max offset = %d, want at least %d", max, model.containerOffset)
	}
	if max := updated.maxOffset(TabExecution); max < model.executionOffset {
		t.Fatalf("refreshed execution max offset = %d, want at least %d", max, model.executionOffset)
	}
	if max := updated.maxHorizontalOffset(TabContainer); max < model.containerHorizontal {
		t.Fatalf("refreshed container max horizontal offset = %d, want at least %d", max, model.containerHorizontal)
	}
	if max := updated.maxHorizontalOffset(TabExecution); max < model.executionHorizontal {
		t.Fatalf("refreshed execution max horizontal offset = %d, want at least %d", max, model.executionHorizontal)
	}
	if updated.containerOffset != model.containerOffset {
		t.Fatalf("containerOffset = %d, want preserved value %d", updated.containerOffset, model.containerOffset)
	}
	if updated.executionOffset != model.executionOffset {
		t.Fatalf("executionOffset = %d, want preserved value %d", updated.executionOffset, model.executionOffset)
	}
	if updated.containerHorizontal != model.containerHorizontal {
		t.Fatalf("containerHorizontal = %d, want preserved value %d", updated.containerHorizontal, model.containerHorizontal)
	}
	if updated.executionHorizontal != model.executionHorizontal {
		t.Fatalf("executionHorizontal = %d, want preserved value %d", updated.executionHorizontal, model.executionHorizontal)
	}
}

func TestViewerModelRefreshPreservesSelectedExecutionByID(t *testing.T) {
	model := newRefreshingViewerModel(Dataset{
		Executions: []ExecutionRun{
			{ID: "run-current", Events: []ExecutionEvent{{Message: "current"}}},
			{ID: "run-older", Events: []ExecutionEvent{{Message: "older"}}},
		},
	}, &viewerTestSource{})
	model.selectedExecutionIndex = 2

	next, _ := model.Update(viewerRefreshResultMsg{data: Dataset{
		Executions: []ExecutionRun{
			{ID: "run-new", Events: []ExecutionEvent{{Message: "new"}}},
			{ID: "run-current", Events: []ExecutionEvent{{Message: "current"}}},
			{ID: "run-older", Events: []ExecutionEvent{{Message: "older"}}},
		},
	}})
	updated := next.(ViewerModel)

	if got := updated.selectedExecutionLabel(); got != "run-older" {
		t.Fatalf("selected execution = %q, want %q", got, "run-older")
	}
}

func TestViewerModelRefreshClampsRemovedExecution(t *testing.T) {
	model := newRefreshingViewerModel(Dataset{
		Executions: []ExecutionRun{
			{ID: "run-current", Events: []ExecutionEvent{{Message: "current"}}},
			{ID: "run-older", Events: []ExecutionEvent{{Message: "older"}}},
		},
	}, &viewerTestSource{})
	model.selectedExecutionIndex = 2

	next, _ := model.Update(viewerRefreshResultMsg{data: Dataset{
		Executions: []ExecutionRun{
			{ID: "run-current", Events: []ExecutionEvent{{Message: "current"}}},
		},
	}})
	updated := next.(ViewerModel)

	if updated.selectedExecutionIndex != 1 {
		t.Fatalf("selectedExecutionIndex = %d, want clamped index 1", updated.selectedExecutionIndex)
	}
	if got := updated.selectedExecutionLabel(); got != "run-current" {
		t.Fatalf("selected execution = %q, want %q", got, "run-current")
	}
}

func TestNewViewerModelStartsOnContainerTabWithAutoScrollEnabled(t *testing.T) {
	model := NewViewerModel(Dataset{
		Target:         "demo",
		ContainerLines: []string{"booting", "ready"},
		Executions: []ExecutionRun{
			{
				ID: "task-123",
				Events: []ExecutionEvent{
					{Message: "workflow started"},
				},
			},
		},
	})

	if model.activeTab != TabContainer {
		t.Fatalf("activeTab = %v, want %v", model.activeTab, TabContainer)
	}

	if !model.containerAutoScroll {
		t.Fatal("containerAutoScroll = false, want true")
	}

	if !model.executionAutoScroll {
		t.Fatal("executionAutoScroll = false, want true")
	}
}

func TestViewerModelTabSwitching(t *testing.T) {
	model := NewViewerModel(Dataset{})

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	updated := next.(ViewerModel)

	if updated.activeTab != TabExecution {
		t.Fatalf("activeTab = %v, want %v", updated.activeTab, TabExecution)
	}

	next, _ = updated.Update(tea.KeyMsg{Type: tea.KeyTab})
	updated = next.(ViewerModel)

	if updated.activeTab != TabContainer {
		t.Fatalf("activeTab = %v, want %v after second tab", updated.activeTab, TabContainer)
	}

	next, _ = updated.Update(tea.KeyMsg{Type: tea.KeyShiftTab})
	updated = next.(ViewerModel)

	if updated.activeTab != TabExecution {
		t.Fatalf("activeTab = %v, want %v after shift+tab", updated.activeTab, TabExecution)
	}
}

func TestViewerModelToggleAutoScroll(t *testing.T) {
	model := NewViewerModel(Dataset{})

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("a")})
	updated := next.(ViewerModel)

	if updated.containerAutoScroll {
		t.Fatal("containerAutoScroll = true, want false after toggle")
	}
}

func TestViewerModelScrollStaysWithinBounds(t *testing.T) {
	model := NewViewerModel(Dataset{
		ContainerLines: []string{"one", "two", "three", "four"},
	})
	model.height = 7

	for range 10 {
		next, _ := model.Update(tea.KeyMsg{Type: tea.KeyDown})
		model = next.(ViewerModel)
	}

	if model.containerOffset != 3 {
		t.Fatalf("containerOffset = %d, want %d", model.containerOffset, 3)
	}

	for range 10 {
		next, _ := model.Update(tea.KeyMsg{Type: tea.KeyUp})
		model = next.(ViewerModel)
	}

	if model.containerOffset != 0 {
		t.Fatalf("containerOffset = %d, want %d", model.containerOffset, 0)
	}
}

func TestViewerModelContainerLogsScrollHorizontally(t *testing.T) {
	model := NewViewerModel(Dataset{
		Target:         "demo",
		ContainerLines: []string{"0123456789abcdefghijklmnopqrstuvwxyz"},
	})
	model.width = 12
	model.height = 8

	before := ansi.Strip(model.renderActiveBody())
	if !strings.Contains(before, "0123456789ab") {
		t.Fatalf("initial body = %q, want left edge of long line", before)
	}

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyShiftRight})
	model = next.(ViewerModel)

	if model.containerHorizontal != 8 {
		t.Fatalf("containerHorizontal = %d, want 8", model.containerHorizontal)
	}
	after := ansi.Strip(model.renderActiveBody())
	if strings.Contains(after, "01234567") {
		t.Fatalf("horizontally scrolled body still shows left edge: %q", after)
	}
	if !strings.Contains(after, "89abcdefghij") {
		t.Fatalf("horizontally scrolled body = %q, want shifted window", after)
	}

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyShiftLeft})
	model = next.(ViewerModel)
	if model.containerHorizontal != 0 {
		t.Fatalf("containerHorizontal = %d after shift-left, want 0", model.containerHorizontal)
	}
}

func TestViewerModelContainerHorizontalClampUsesContainerRowsWhenExecutionActive(t *testing.T) {
	model := NewViewerModel(Dataset{
		Target:         "demo",
		ContainerLines: []string{"0123456789abcdefghijklmnopqrstuvwxyz"},
		Executions: []ExecutionRun{
			{
				ID:     "task-123",
				Events: []ExecutionEvent{{Message: "short"}},
			},
		},
	})
	model.width = 12
	model.height = 8
	model.containerHorizontal = 8
	model.activeTab = TabExecution

	model = model.applyAutoScroll()

	if model.containerHorizontal != 8 {
		t.Fatalf("containerHorizontal = %d, want 8 while execution tab is active", model.containerHorizontal)
	}
}

func TestViewerModelExecutionScrollStaysWithinBounds(t *testing.T) {
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{
				ID: "task-123",
				Events: []ExecutionEvent{
					{Message: "one"},
					{Message: "two"},
					{Message: "three"},
					{Message: "four"},
				},
			},
		},
	})
	model.height = 7

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)

	for range 10 {
		next, _ = model.Update(tea.KeyMsg{Type: tea.KeyDown})
		model = next.(ViewerModel)
	}

	if model.executionOffset != 3 {
		t.Fatalf("executionOffset = %d, want %d", model.executionOffset, 3)
	}
}

func TestViewerModelExecutionDetailScrollsHorizontally(t *testing.T) {
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{
				ID: "task-123",
				Events: []ExecutionEvent{
					{Timestamp: "2026-04-07T12:00:00Z", Level: "INFO", Message: "0123456789abcdefghijklmnopqrstuvwxyz"},
				},
			},
		},
	})
	model.width = 42
	model.height = 8

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)

	_, detailWidth, _ := model.executionPaneLayout()
	before := ansi.Strip(model.renderExecutionDetail(detailWidth)[0])
	if !strings.Contains(before, "task-123") {
		t.Fatalf("initial detail row = %q, want left edge run id", before)
	}

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyShiftRight})
	model = next.(ViewerModel)

	if model.executionHorizontal != 8 {
		t.Fatalf("executionHorizontal = %d, want 8", model.executionHorizontal)
	}
	after := ansi.Strip(model.renderExecutionDetail(detailWidth)[0])
	if strings.Contains(after, "task-123") {
		t.Fatalf("horizontally scrolled detail still shows original left edge: %q", after)
	}
	if after == before {
		t.Fatalf("detail row did not change after horizontal scroll: %q", after)
	}
}

func TestViewerModelExecutionTabKeepsLatestEventsAtBottomAcrossMultipleRuns(t *testing.T) {
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{
				ID: "task-456",
				Events: []ExecutionEvent{
					{Timestamp: "2026-04-07T12:02:00Z", Level: "INFO", Message: "new-start"},
					{Timestamp: "2026-04-07T12:03:00Z", Level: "INFO", Message: "new-done"},
				},
			},
			{
				ID: "task-123",
				Events: []ExecutionEvent{
					{Timestamp: "2026-04-07T12:00:00Z", Level: "INFO", Message: "old-start"},
					{Timestamp: "2026-04-07T12:01:00Z", Level: "INFO", Message: "old-done"},
				},
			},
		},
	})

	next, _ := model.Update(tea.WindowSizeMsg{Width: 80, Height: 8})
	model = next.(ViewerModel)

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)

	if got := model.executionOffset; got != 2 {
		t.Fatalf("executionOffset = %d, want %d", got, 2)
	}

	bodyLines := executionBodyLines(model.View(), model.viewportHeight())
	if got := ansi.Strip(bodyLines[0]); !strings.Contains(got, "task-456 2026-04-07T12:02:00Z INFO new-start") {
		t.Fatalf("body line 0 = %q, want latest visible event", got)
	}
	if got := ansi.Strip(bodyLines[1]); !strings.Contains(got, "task-456 2026-04-07T12:03:00Z INFO new-done") {
		t.Fatalf("body line 1 = %q, want newest visible event", got)
	}
	if got := ansi.Strip(strings.Join(bodyLines, "\n")); strings.Contains(got, "old-start") || strings.Contains(got, "old-done") {
		t.Fatalf("body still shows older events in %q", got)
	}
}

func TestNewViewerModelExecutionTabStartsOnAllRunsWithSidebarFocus(t *testing.T) {
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{ID: "task-456", Events: []ExecutionEvent{{Message: "newer"}}},
			{ID: "task-123", Events: []ExecutionEvent{{Message: "older"}}},
		},
	})

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)

	if model.selectedExecutionIndex != 0 {
		t.Fatalf("selectedExecutionIndex = %d, want 0 for All runs", model.selectedExecutionIndex)
	}
	if model.executionFocus != executionFocusSidebar {
		t.Fatalf("executionFocus = %v, want %v", model.executionFocus, executionFocusSidebar)
	}
}

func TestViewerModelExecutionSidebarMovesSelectionWithUpAndDown(t *testing.T) {
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{ID: "task-456", Events: []ExecutionEvent{{Message: "newer"}}},
			{ID: "task-123", Events: []ExecutionEvent{{Message: "older"}}},
		},
	})
	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyDown})
	model = next.(ViewerModel)
	if model.selectedExecutionIndex != 1 {
		t.Fatalf("selectedExecutionIndex = %d, want 1", model.selectedExecutionIndex)
	}

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyUp})
	model = next.(ViewerModel)
	if model.selectedExecutionIndex != 0 {
		t.Fatalf("selectedExecutionIndex = %d, want 0 after moving back up", model.selectedExecutionIndex)
	}
}

func TestViewerModelExecutionDetailSelectionRequiresRightFocus(t *testing.T) {
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{
				ID: "task-123",
				Events: []ExecutionEvent{
					{Message: "one"},
					{Message: "two"},
					{Message: "three"},
					{Message: "four"},
				},
			},
		},
	})
	model.height = 7

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	baselineOffset := model.executionOffset

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyDown})
	model = next.(ViewerModel)
	if model.selectedExecutionIndex != 1 {
		t.Fatalf("selectedExecutionIndex = %d, want 1", model.selectedExecutionIndex)
	}
	if model.executionOffset != baselineOffset {
		t.Fatalf("executionOffset = %d, want %d while sidebar-focused", model.executionOffset, baselineOffset)
	}

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyUp})
	model = next.(ViewerModel)
	if model.selectedDetailRow != 2 {
		t.Fatalf("selectedDetailRow = %d after KeyUp in detail focus, want 2", model.selectedDetailRow)
	}
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyDown})
	model = next.(ViewerModel)

	if model.selectedDetailRow != 3 {
		t.Fatalf("selectedDetailRow = %d, want 3 after KeyDown in detail focus", model.selectedDetailRow)
	}
	if model.executionOffset != baselineOffset {
		t.Fatalf("executionOffset = %d, want %d while moving visible detail selection", model.executionOffset, baselineOffset)
	}
}

func TestViewerModelExecutionDetailFocusSelectsLatestVisibleRow(t *testing.T) {
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{
				ID: "task-123",
				Events: []ExecutionEvent{
					{Timestamp: "2026-04-07T12:00:00Z", Message: "one"},
					{Timestamp: "2026-04-07T12:00:01Z", Message: "two"},
					{Timestamp: "2026-04-07T12:00:02Z", Message: "three"},
				},
			},
		},
	})
	model.width = 100
	model.height = 8

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)

	if model.selectedDetailRow != 2 {
		t.Fatalf("selectedDetailRow = %d, want 2", model.selectedDetailRow)
	}
}

func TestViewerModelExecutionDetailFocusSelectsLatestRowForSpecificRunWhileAutoScrollOn(t *testing.T) {
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{
				ID: "task-123",
				Events: []ExecutionEvent{
					{Timestamp: "2026-04-07T12:00:00Z", Message: "one"},
					{Timestamp: "2026-04-07T12:00:01Z", Message: "two"},
					{Timestamp: "2026-04-07T12:00:02Z", Message: "three"},
					{Timestamp: "2026-04-07T12:00:03Z", Message: "four"},
				},
			},
		},
	})
	model.width = 100
	model.height = 8

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyDown})
	model = next.(ViewerModel)

	if model.executionOffset != 2 {
		t.Fatalf("executionOffset = %d, want 2 after auto-scroll to newest page", model.executionOffset)
	}

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)

	if model.selectedDetailRow != 3 {
		t.Fatalf("selectedDetailRow = %d, want 3 for newest row in specific run", model.selectedDetailRow)
	}
}

func TestViewerModelExecutionDetailUpDownMovesSelection(t *testing.T) {
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{
				ID: "task-123",
				Events: []ExecutionEvent{
					{Timestamp: "2026-04-07T12:00:00Z", Message: "one"},
					{Timestamp: "2026-04-07T12:00:01Z", Message: "two"},
					{Timestamp: "2026-04-07T12:00:02Z", Message: "three"},
				},
			},
		},
	})
	model.width = 100
	model.height = 8

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)
	originalOffset := model.executionOffset

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyUp})
	model = next.(ViewerModel)

	if model.selectedDetailRow != 1 {
		t.Fatalf("selectedDetailRow = %d, want 1", model.selectedDetailRow)
	}
	if model.executionOffset != originalOffset {
		t.Fatalf("executionOffset = %d, want %d while moving selection", model.executionOffset, originalOffset)
	}
}

func TestViewerModelExecutionDetailSelectionClampsAfterFilterChange(t *testing.T) {
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{
				ID: "task-123",
				Events: []ExecutionEvent{
					{Timestamp: "2026-04-07T12:00:00Z", Message: "alpha"},
					{Timestamp: "2026-04-07T12:00:01Z", Message: "beta"},
					{Timestamp: "2026-04-07T12:00:02Z", Message: "gamma keyword"},
				},
			},
		},
	})
	model.width = 100
	model.height = 8

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyUp})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("/")})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("keyword")})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyEnter})
	model = next.(ViewerModel)

	if model.selectedDetailRow != 0 {
		t.Fatalf("selectedDetailRow = %d, want 0 after filter clamp", model.selectedDetailRow)
	}
}

func TestViewerModelExecutionDetailSelectionReanchorsToNewestVisibleRowWhileFilteringWithAutoScroll(t *testing.T) {
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{
				ID: "task-456",
				Events: []ExecutionEvent{
					{Timestamp: "2026-04-07T12:10:00Z", Message: "alpha"},
					{Timestamp: "2026-04-07T12:10:01Z", Message: "beta"},
					{Timestamp: "2026-04-07T12:10:02Z", Message: "gamma"},
					{Timestamp: "2026-04-07T12:10:03Z", Message: "delta keyword"},
				},
			},
		},
	})
	model.width = 100
	model.height = 8

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyDown})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)

	if model.selectedDetailRow != 3 {
		t.Fatalf("selectedDetailRow = %d, want 3 before filtering", model.selectedDetailRow)
	}
	if !model.executionAutoScroll {
		t.Fatal("executionAutoScroll = false, want true before filtering")
	}

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("/")})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("keyword")})
	model = next.(ViewerModel)

	if model.selectedDetailRow != 0 {
		t.Fatalf("selectedDetailRow = %d, want 0 after narrowing filter", model.selectedDetailRow)
	}

	for range 7 {
		next, _ = model.Update(tea.KeyMsg{Type: tea.KeyBackspace})
		model = next.(ViewerModel)
	}

	if model.selectedDetailRow != 3 {
		t.Fatalf("selectedDetailRow = %d, want 3 after widening filter with auto-scroll on", model.selectedDetailRow)
	}
}

func TestViewerModelExecutionDetailSelectionResetsForNewRun(t *testing.T) {
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{
				ID: "task-456",
				Events: []ExecutionEvent{
					{Timestamp: "2026-04-07T12:10:00Z", Message: "new-1"},
					{Timestamp: "2026-04-07T12:10:01Z", Message: "new-2"},
					{Timestamp: "2026-04-07T12:10:02Z", Message: "new-3"},
					{Timestamp: "2026-04-07T12:10:03Z", Message: "new-4"},
				},
			},
			{
				ID: "task-123",
				Events: []ExecutionEvent{
					{Timestamp: "2026-04-07T12:00:00Z", Message: "old-1"},
				},
			},
		},
	})
	model.width = 100
	model.height = 8

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyDown})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)

	if model.selectedDetailRow != 3 {
		t.Fatalf("selectedDetailRow = %d, want 3 for longer run before switch", model.selectedDetailRow)
	}

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyLeft})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyDown})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)

	if model.selectedDetailRow != 0 {
		t.Fatalf("selectedDetailRow = %d, want 0 after switching from longer run to single-row run", model.selectedDetailRow)
	}
}

func TestViewerModelExecutionDetailPageUpMovesViewportAndKeepsSelectionVisible(t *testing.T) {
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{
				ID: "task-123",
				Events: []ExecutionEvent{
					{Timestamp: "2026-04-07T12:00:00Z", Message: "one"},
					{Timestamp: "2026-04-07T12:00:01Z", Message: "two"},
					{Timestamp: "2026-04-07T12:00:02Z", Message: "three"},
					{Timestamp: "2026-04-07T12:00:03Z", Message: "four"},
					{Timestamp: "2026-04-07T12:00:04Z", Message: "five"},
					{Timestamp: "2026-04-07T12:00:05Z", Message: "six"},
				},
			},
		},
	})
	model.width = 100
	model.height = 8

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)
	originalOffset := model.executionOffset

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyPgUp})
	model = next.(ViewerModel)

	if model.executionOffset != originalOffset-model.viewportHeight() {
		t.Fatalf("executionOffset = %d, want %d after paging up", model.executionOffset, originalOffset-model.viewportHeight())
	}
	if model.selectedDetailRow < model.executionOffset || model.selectedDetailRow >= model.executionOffset+model.viewportHeight() {
		t.Fatalf("selectedDetailRow = %d not visible for offset %d", model.selectedDetailRow, model.executionOffset)
	}
}

func TestViewerModelExecutionDetailPageDownMovesViewportAndKeepsSelectionVisible(t *testing.T) {
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{
				ID: "task-123",
				Events: []ExecutionEvent{
					{Timestamp: "2026-04-07T12:00:00Z", Message: "one"},
					{Timestamp: "2026-04-07T12:00:01Z", Message: "two"},
					{Timestamp: "2026-04-07T12:00:02Z", Message: "three"},
					{Timestamp: "2026-04-07T12:00:03Z", Message: "four"},
					{Timestamp: "2026-04-07T12:00:04Z", Message: "five"},
					{Timestamp: "2026-04-07T12:00:05Z", Message: "six"},
					{Timestamp: "2026-04-07T12:00:06Z", Message: "seven"},
					{Timestamp: "2026-04-07T12:00:07Z", Message: "eight"},
				},
			},
		},
	})
	model.width = 100
	model.height = 8

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)
	for range 4 {
		next, _ = model.Update(tea.KeyMsg{Type: tea.KeyUp})
		model = next.(ViewerModel)
	}
	originalOffset := model.executionOffset

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyPgDown})
	model = next.(ViewerModel)

	if model.executionOffset != originalOffset+model.viewportHeight() {
		t.Fatalf("executionOffset = %d, want %d after paging down", model.executionOffset, originalOffset+model.viewportHeight())
	}
	if model.selectedDetailRow < model.executionOffset || model.selectedDetailRow >= model.executionOffset+model.viewportHeight() {
		t.Fatalf("selectedDetailRow = %d not visible for offset %d", model.selectedDetailRow, model.executionOffset)
	}
}

func TestViewerModelExecutionDetailAutoScrollReanchorsToLatestRow(t *testing.T) {
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{
				ID: "task-123",
				Events: []ExecutionEvent{
					{Timestamp: "2026-04-07T12:00:00Z", Message: "one"},
					{Timestamp: "2026-04-07T12:00:01Z", Message: "two"},
					{Timestamp: "2026-04-07T12:00:02Z", Message: "three"},
					{Timestamp: "2026-04-07T12:00:03Z", Message: "four"},
					{Timestamp: "2026-04-07T12:00:04Z", Message: "five"},
					{Timestamp: "2026-04-07T12:00:05Z", Message: "six"},
				},
			},
		},
	})
	model.width = 100
	model.height = 8

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)

	for range 4 {
		next, _ = model.Update(tea.KeyMsg{Type: tea.KeyUp})
		model = next.(ViewerModel)
	}
	if model.executionAutoScroll {
		t.Fatal("executionAutoScroll = true, want false after manual selection movement")
	}

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("a")})
	model = next.(ViewerModel)

	if !model.executionAutoScroll {
		t.Fatal("executionAutoScroll = false, want true after toggling auto-scroll back on")
	}
	if model.selectedDetailRow != 5 {
		t.Fatalf("selectedDetailRow = %d, want 5 after re-anchoring", model.selectedDetailRow)
	}
	if model.executionOffset != model.maxOffset(TabExecution) {
		t.Fatalf("executionOffset = %d, want %d after re-anchoring", model.executionOffset, model.maxOffset(TabExecution))
	}
}

func TestViewerModelEnterOpensExecutionDetailModal(t *testing.T) {
	longMessage := "A very long execution message that should only fit fully in the modal when the content wraps instead of being truncated away."
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{
				ID: "task-123",
				Events: []ExecutionEvent{
					{
						Type:      "task_started",
						Timestamp: "2026-04-07T12:00:00Z",
						Level:     "INFO",
						Source:    "workflow",
						Agent:     "default",
						RawType:   "workflow_start",
						Message:   longMessage,
						WorkflowContext: map[string]any{
							"task_id": "task-123",
							"job":     "repo-walkthrough",
						},
					},
				},
			},
		},
	})
	model.width = 68
	model.height = 26

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyEnter})
	model = next.(ViewerModel)

	if !model.detailModalOpen {
		t.Fatal("detailModalOpen = false, want true")
	}

	view := ansi.Strip(model.View())
	if !strings.Contains(view, "Sandbox Log Viewer:") {
		t.Fatalf("overlay view missing base title in %q", view)
	}
	if !strings.Contains(view, "Container   Execution") {
		t.Fatalf("overlay view missing base tabs in %q", view)
	}
	if !strings.Contains(view, "run: All runs | focus: detail") {
		t.Fatalf("overlay view missing base execution context in %q", view)
	}
	for _, want := range []string{
		"Execution: task-123",
		"Execution Event",
		"Type: task_started",
		"Raw Type: workflow_start",
		"Task ID: task-123",
	} {
		if !strings.Contains(view, want) {
			t.Fatalf("modal view missing %q in %q", want, view)
		}
	}
	for _, want := range []string{
		"A very long execution message that should only fit",
		"fully in the modal when the content wraps instead of",
		"being truncated away.",
	} {
		if !strings.Contains(view, want) {
			t.Fatalf("modal view missing wrapped message segment %q in %q", want, view)
		}
	}
}

func TestViewerModelDetailModalScrollsAndCloses(t *testing.T) {
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{
				ID: "task-123",
				Events: []ExecutionEvent{
					{
						Message: "message",
						WorkflowContext: map[string]any{
							"task_id": "task-123",
							"k1":      "v1",
							"k2":      "v2",
							"k3":      "v3",
							"k4":      "v4",
							"k5":      "v5",
							"k6":      "v6",
						},
					},
				},
			},
		},
	})
	model.width = 90
	model.height = 10

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyEnter})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyPgDown})
	model = next.(ViewerModel)

	if model.detailModalOffset == 0 {
		t.Fatal("detailModalOffset = 0, want paged modal offset")
	}

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyEsc})
	model = next.(ViewerModel)

	if model.detailModalOpen {
		t.Fatal("detailModalOpen = true, want false after Esc")
	}
}

func TestViewerModelDetailModalPagingUsesModalViewportHeight(t *testing.T) {
	workflowContext := map[string]any{
		"task_id": "task-123",
	}
	for i := 1; i <= 15; i++ {
		workflowContext[fmt.Sprintf("item%02d", i)] = fmt.Sprintf("v%d", i)
	}

	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{
				ID: "task-123",
				Events: []ExecutionEvent{
					{
						Message:         "message",
						WorkflowContext: workflowContext,
					},
				},
			},
		},
	})
	model.width = 90
	model.height = 10

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyEnter})
	model = next.(ViewerModel)

	if got, want := model.modalViewportHeight(), 4; got != want {
		t.Fatalf("modalViewportHeight() = %d, want %d", got, want)
	}
	if got, want := len(model.visibleDetailModalLines(40)), 4; got != want {
		t.Fatalf("len(visibleDetailModalLines) = %d, want %d", got, want)
	}
	before := strings.Join(model.visibleDetailModalLines(model.detailModalContentWidth()), "\n")
	if strings.Contains(before, "Workflow Context:") || strings.Contains(before, "item01: v1") {
		t.Fatalf("initial modal page already shows later detail content in %q", before)
	}

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyPgDown})
	model = next.(ViewerModel)
	afterFirstPage := strings.Join(model.visibleDetailModalLines(model.detailModalContentWidth()), "\n")
	if afterFirstPage == before {
		t.Fatalf("modal page did not change after paging: %q", afterFirstPage)
	}
	if !strings.Contains(afterFirstPage, "Workflow Context:") {
		t.Fatalf("first modal page down did not reveal workflow context in %q", afterFirstPage)
	}

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyPgDown})
	model = next.(ViewerModel)
	afterSecondPage := strings.Join(model.visibleDetailModalLines(model.detailModalContentWidth()), "\n")
	if !strings.Contains(afterSecondPage, "item01: v1") {
		t.Fatalf("second modal page down did not reveal workflow entries in %q", afterSecondPage)
	}
}

func TestViewerModelExecutionFocusResetsToSidebarWhenReturningToExecutionTab(t *testing.T) {
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{ID: "task-123", Events: []ExecutionEvent{{Message: "one"}}},
		},
	})

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)
	if model.executionFocus != executionFocusDetail {
		t.Fatalf("executionFocus = %v, want %v before tabbing away", model.executionFocus, executionFocusDetail)
	}

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)

	if model.executionFocus != executionFocusSidebar {
		t.Fatalf("executionFocus = %v, want %v after returning to execution tab", model.executionFocus, executionFocusSidebar)
	}
}

func TestViewerModelExecutionSidebarTracksSelectionWindow(t *testing.T) {
	executions := make([]ExecutionRun, 0, 8)
	for i := range 8 {
		executions = append(executions, ExecutionRun{
			ID:     fmt.Sprintf("task-%03d", i),
			Events: []ExecutionEvent{{Message: fmt.Sprintf("run-%d", i)}},
		})
	}

	model := NewViewerModel(Dataset{Executions: executions})
	model.height = 9

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)

	for range 6 {
		next, _ = model.Update(tea.KeyMsg{Type: tea.KeyDown})
		model = next.(ViewerModel)
	}

	if model.selectedExecutionIndex != 6 {
		t.Fatalf("selectedExecutionIndex = %d, want 6", model.selectedExecutionIndex)
	}
	if model.executionListOffset == 0 {
		t.Fatal("executionListOffset = 0, want sidebar window to advance")
	}
	sidebarHeight := model.executionListHeight()
	if model.selectedExecutionIndex < model.executionListOffset || model.selectedExecutionIndex >= model.executionListOffset+sidebarHeight {
		t.Fatalf("selectedExecutionIndex = %d, want within sidebar window [%d,%d)", model.selectedExecutionIndex, model.executionListOffset, model.executionListOffset+sidebarHeight)
	}

	offsetBeforeVisibleMoves := model.executionListOffset
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyUp})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyUp})
	model = next.(ViewerModel)

	if model.selectedExecutionIndex != 4 {
		t.Fatalf("selectedExecutionIndex = %d, want 4", model.selectedExecutionIndex)
	}
	if model.executionListOffset != offsetBeforeVisibleMoves {
		t.Fatalf("executionListOffset = %d, want %d while selection remains visible", model.executionListOffset, offsetBeforeVisibleMoves)
	}

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyUp})
	model = next.(ViewerModel)

	if model.executionListOffset >= offsetBeforeVisibleMoves {
		t.Fatalf("executionListOffset = %d, want less than %d after moving above sidebar window", model.executionListOffset, offsetBeforeVisibleMoves)
	}
	if model.selectedExecutionIndex < model.executionListOffset || model.selectedExecutionIndex >= model.executionListOffset+sidebarHeight {
		t.Fatalf("selectedExecutionIndex = %d, want within sidebar window [%d,%d) after moving above it", model.selectedExecutionIndex, model.executionListOffset, model.executionListOffset+sidebarHeight)
	}
}

func TestViewerModelFilterBackspaceRemovesWholeRune(t *testing.T) {
	model := NewViewerModel(Dataset{})

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("/")})
	model = next.(ViewerModel)

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("a🙂")})
	model = next.(ViewerModel)

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyBackspace})
	model = next.(ViewerModel)

	if model.containerFilterText != "a" {
		t.Fatalf("containerFilterText = %q, want %q", model.containerFilterText, "a")
	}
}

func TestViewerModelViewDoesNotWrapBodyRows(t *testing.T) {
	model := NewViewerModel(Dataset{
		Target:         "demo界wide",
		ContainerLines: []string{"ab界cdefghij"},
	})
	model.width = 5
	model.height = 7

	view := model.View()
	lines := strings.Split(view, "\n")

	if len(lines) != 7 {
		t.Fatalf("line count = %d, want %d; view = %q", len(lines), 7, view)
	}

	for i, line := range lines {
		if ansi.StringWidth(line) > model.width {
			t.Fatalf("line %d width = %d, want <= %d; line = %q", i, ansi.StringWidth(line), model.width, line)
		}
	}

	bodyLine := lines[3]
	if got := ansi.Strip(bodyLine); got != "ab界c" {
		t.Fatalf("body line = %q, want %q", got, "ab界c")
	}

	if bodyLine == ansi.Strip(bodyLine) {
		t.Fatalf("body line = %q, want ANSI styling", bodyLine)
	}

	if ansi.StringWidth(bodyLine) != model.width {
		t.Fatalf("body line width = %d, want %d", ansi.StringWidth(bodyLine), model.width)
	}
}

func TestViewerModelViewBoundsStyledLinesAndHidesUnknownWidthFrame(t *testing.T) {
	model := NewViewerModel(Dataset{
		Target:         "demo界wide",
		ContainerLines: []string{"plain"},
	})

	if view := model.View(); view != "" {
		t.Fatalf("view = %q, want empty string before width is known", view)
	}

	model.width = 5
	model.height = 7
	view := model.View()
	lines := strings.Split(view, "\n")

	if got := ansi.StringWidth(lines[0]); got > model.width {
		t.Fatalf("title width = %d, want <= %d; line = %q", got, model.width, lines[0])
	}
	if got := ansi.StringWidth(lines[1]); got > model.width {
		t.Fatalf("tab width = %d, want <= %d; line = %q", got, model.width, lines[1])
	}
	if got := ansi.StringWidth(lines[5]); got > model.width {
		t.Fatalf("footer width = %d, want <= %d; line = %q", got, model.width, lines[5])
	}
}

func TestViewerModelViewAppliesChromeAndContainerStyles(t *testing.T) {
	model := NewViewerModel(Dataset{
		Target:         "demo",
		ContainerLines: []string{"[2026-04-07T12:00:00Z] sandbox booting"},
	})
	model.width = 80
	model.height = 7

	view := model.View()
	lines := strings.Split(view, "\n")

	for _, idx := range []int{0, 1, 3, 5} {
		if lines[idx] == ansi.Strip(lines[idx]) {
			t.Fatalf("line %d = %q, want ANSI styling", idx, lines[idx])
		}
	}

	if got := ansi.Strip(lines[3]); got != "[2026-04-07T12:00:00Z] sandbox booting" {
		t.Fatalf("body line = %q, want %q", got, "[2026-04-07T12:00:00Z] sandbox booting")
	}
}

func TestViewerModelViewAppliesExecutionRowStyles(t *testing.T) {
	event := ExecutionEvent{
		Timestamp: "2026-04-07T12:00:00Z",
		Level:     "WARN",
		Source:    "executor",
		Agent:     "default",
		Message:   "retrying command",
	}

	model := NewViewerModel(Dataset{
		Target: "demo",
		Executions: []ExecutionRun{
			{
				ID:     "task-123",
				Events: []ExecutionEvent{event},
			},
		},
	})
	model.width = 140
	model.height = 7

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)

	view := model.View()
	lines := strings.Split(view, "\n")

	if lines[3] == ansi.Strip(lines[3]) {
		t.Fatalf("execution line = %q, want ANSI styling", lines[3])
	}

	if got := ansi.Strip(lines[3]); !strings.Contains(got, FormatExecutionEventRow(event)) {
		t.Fatalf("execution line = %q, want it to contain %q", got, FormatExecutionEventRow(event))
	}
}

func TestViewerModelExecutionDetailSelectedRowKeepsHighlightAcrossStyledFragments(t *testing.T) {
	event := ExecutionEvent{
		Timestamp: "2026-04-07T12:00:00Z",
		Level:     "WARN",
		Source:    "executor",
		Agent:     "default",
		Message:   "retrying command",
	}

	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{
				ID:     "task-123",
				Events: []ExecutionEvent{event},
			},
		},
	})
	model.width = 140
	model.height = 7

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyDown})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)

	line := model.renderExecutionDetail(100)[0]
	if line == ansi.Strip(line) {
		t.Fatalf("selected detail line = %q, want ANSI styling", line)
	}

	cells := renderedCells(line)
	if len(cells) == 0 {
		t.Fatalf("selected detail line = %q, want visible cells", line)
	}

	for i, cell := range cells {
		if !cell.reverse {
			t.Fatalf("selected detail cell %d %q lost reverse highlight in raw line %q", i, string(cell.ch), line)
		}
	}
}

func TestViewerModelContainerFooterShowsAutoScrollState(t *testing.T) {
	model := NewViewerModel(Dataset{})

	if footer := model.footerText(); !strings.HasPrefix(footer, "auto-scroll: ON") {
		t.Fatalf("initial footer = %q, want auto-scroll ON first", footer)
	}
	if footer := model.footerText(); !strings.Contains(footer, "a: toggle auto-scroll") {
		t.Fatalf("initial footer = %q, want toggle hint", footer)
	}

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("a")})
	model = next.(ViewerModel)
	if footer := model.footerText(); !strings.HasPrefix(footer, "auto-scroll: OFF") {
		t.Fatalf("footer after disabling auto-scroll = %q, want auto-scroll OFF first", footer)
	}

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("a")})
	model = next.(ViewerModel)
	if footer := model.footerText(); !strings.HasPrefix(footer, "auto-scroll: ON") {
		t.Fatalf("footer after re-enabling auto-scroll = %q, want auto-scroll ON first", footer)
	}
}

func TestViewerModelFooterShowsIndependentAutoScrollStateByTab(t *testing.T) {
	model := NewViewerModel(Dataset{})

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("a")})
	model = next.(ViewerModel)
	if footer := model.footerText(); !strings.HasPrefix(footer, "auto-scroll: OFF") {
		t.Fatalf("container footer = %q, want auto-scroll OFF first", footer)
	}

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	if footer := model.footerText(); !strings.HasPrefix(footer, "auto-scroll: ON") {
		t.Fatalf("execution footer = %q, want independent auto-scroll ON first", footer)
	}

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("a")})
	model = next.(ViewerModel)
	if footer := model.footerText(); !strings.HasPrefix(footer, "auto-scroll: OFF") {
		t.Fatalf("execution footer after disabling = %q, want auto-scroll OFF first", footer)
	}

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	if footer := model.footerText(); !strings.HasPrefix(footer, "auto-scroll: OFF") {
		t.Fatalf("container footer after switching back = %q, want auto-scroll OFF first", footer)
	}
}

func TestViewerModelFooterReflectsAutoScrollDisabledByVerticalMovement(t *testing.T) {
	model := NewViewerModel(Dataset{
		ContainerLines: []string{"one", "two", "three", "four"},
		Executions: []ExecutionRun{
			{
				ID: "task-123",
				Events: []ExecutionEvent{
					{Message: "one"},
					{Message: "two"},
					{Message: "three"},
					{Message: "four"},
				},
			},
		},
	})

	next, _ := model.Update(tea.WindowSizeMsg{Width: 100, Height: 7})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyUp})
	model = next.(ViewerModel)
	if footer := model.footerText(); !strings.HasPrefix(footer, "auto-scroll: OFF") {
		t.Fatalf("container footer after moving up = %q, want auto-scroll OFF first", footer)
	}

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyUp})
	model = next.(ViewerModel)
	if footer := model.footerText(); !strings.HasPrefix(footer, "auto-scroll: OFF") {
		t.Fatalf("execution footer after moving up = %q, want auto-scroll OFF first", footer)
	}
}

func TestViewerModelFooterReflectsAutoScrollDisabledByExecutionPaging(t *testing.T) {
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{
				ID: "task-123",
				Events: []ExecutionEvent{
					{Message: "one"},
					{Message: "two"},
					{Message: "three"},
					{Message: "four"},
				},
			},
		},
	})

	next, _ := model.Update(tea.WindowSizeMsg{Width: 100, Height: 7})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyPgUp})
	model = next.(ViewerModel)

	if footer := model.footerText(); !strings.HasPrefix(footer, "auto-scroll: OFF") {
		t.Fatalf("execution footer after page up = %q, want auto-scroll OFF first", footer)
	}
}

func TestViewerModelFooterKeepsAutoScrollOnAfterHorizontalMovement(t *testing.T) {
	model := NewViewerModel(Dataset{
		ContainerLines: []string{strings.Repeat("0123456789", 10)},
		Executions: []ExecutionRun{
			{
				ID: "task-123",
				Events: []ExecutionEvent{
					{Timestamp: "2026-04-07T12:00:00Z", Message: strings.Repeat("0123456789", 10)},
				},
			},
		},
	})

	next, _ := model.Update(tea.WindowSizeMsg{Width: 42, Height: 7})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyShiftRight})
	model = next.(ViewerModel)
	if model.containerHorizontal == 0 {
		t.Fatal("containerHorizontal = 0, want horizontal movement")
	}
	if footer := model.footerText(); !strings.HasPrefix(footer, "auto-scroll: ON") {
		t.Fatalf("container footer after horizontal movement = %q, want auto-scroll ON first", footer)
	}

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyShiftRight})
	model = next.(ViewerModel)
	if model.executionHorizontal == 0 {
		t.Fatal("executionHorizontal = 0, want horizontal movement")
	}
	if footer := model.footerText(); !strings.HasPrefix(footer, "auto-scroll: ON") {
		t.Fatalf("execution footer after horizontal movement = %q, want auto-scroll ON first", footer)
	}
}

func TestViewerModelNarrowFooterKeepsAutoScrollState(t *testing.T) {
	for _, test := range []struct {
		name string
		tab  Tab
	}{
		{name: "container", tab: TabContainer},
		{name: "execution", tab: TabExecution},
	} {
		t.Run(test.name, func(t *testing.T) {
			model := NewViewerModel(Dataset{
				ContainerLines: []string{"container line"},
				Executions: []ExecutionRun{
					{ID: "task-123", Events: []ExecutionEvent{{Message: "execution event"}}},
				},
			})

			next, _ := model.Update(tea.WindowSizeMsg{Width: 18, Height: 7})
			model = next.(ViewerModel)
			if test.tab == TabExecution {
				next, _ = model.Update(tea.KeyMsg{Type: tea.KeyTab})
				model = next.(ViewerModel)
			}

			lines := strings.Split(model.View(), "\n")
			footerLine := lines[len(lines)-2]
			footer := ansi.Strip(footerLine)
			if !strings.HasPrefix(footer, "auto-scroll: ON") {
				t.Fatalf("footer = %q, want auto-scroll ON first", footer)
			}
			if width := ansi.StringWidth(footerLine); width > model.width {
				t.Fatalf("footer width = %d, want <= %d; footer = %q", width, model.width, footerLine)
			}
		})
	}
}

func TestViewerModelNarrowFooterUsesCompleteAutoScrollState(t *testing.T) {
	for _, test := range []struct {
		name    string
		tab     Tab
		width   int
		enabled bool
		want    string
	}{
		{name: "container-width-18-on", tab: TabContainer, width: 18, enabled: true, want: "auto-scroll: ON"},
		{name: "container-width-18-off", tab: TabContainer, width: 18, enabled: false, want: "auto-scroll: OFF"},
		{name: "container-width-14-on", tab: TabContainer, width: 14, enabled: true, want: "auto: ON"},
		{name: "container-width-14-off", tab: TabContainer, width: 14, enabled: false, want: "auto: OFF"},
		{name: "container-width-8-on", tab: TabContainer, width: 8, enabled: true, want: "auto: ON"},
		{name: "container-width-8-off", tab: TabContainer, width: 8, enabled: false, want: "OFF"},
		{name: "container-width-7-on", tab: TabContainer, width: 7, enabled: true, want: "ON"},
		{name: "container-width-7-off", tab: TabContainer, width: 7, enabled: false, want: "OFF"},
		{name: "execution-width-18-on", tab: TabExecution, width: 18, enabled: true, want: "auto-scroll: ON"},
		{name: "execution-width-18-off", tab: TabExecution, width: 18, enabled: false, want: "auto-scroll: OFF"},
		{name: "execution-width-14-on", tab: TabExecution, width: 14, enabled: true, want: "auto: ON"},
		{name: "execution-width-14-off", tab: TabExecution, width: 14, enabled: false, want: "auto: OFF"},
		{name: "execution-width-8-on", tab: TabExecution, width: 8, enabled: true, want: "auto: ON"},
		{name: "execution-width-8-off", tab: TabExecution, width: 8, enabled: false, want: "OFF"},
		{name: "execution-width-7-on", tab: TabExecution, width: 7, enabled: true, want: "ON"},
		{name: "execution-width-7-off", tab: TabExecution, width: 7, enabled: false, want: "OFF"},
	} {
		t.Run(test.name, func(t *testing.T) {
			model := NewViewerModel(Dataset{
				ContainerLines: []string{"container line"},
				Executions: []ExecutionRun{
					{ID: "task-123", Events: []ExecutionEvent{{Message: "execution event"}}},
				},
			})
			model.activeTab = test.tab
			model.width = test.width
			model.height = 7
			if test.tab == TabContainer {
				model.containerAutoScroll = test.enabled
			} else {
				model.executionAutoScroll = test.enabled
			}

			lines := strings.Split(model.View(), "\n")
			footerLine := lines[len(lines)-2]
			footer := ansi.Strip(footerLine)
			if strings.HasSuffix(strings.TrimSpace(footer), "|") {
				t.Errorf("footer = %q, want no dangling separator", footer)
			}
			if footer != test.want {
				t.Errorf("footer = %q, want %q", footer, test.want)
			}
			if width := ansi.StringWidth(footerLine); width > model.width {
				t.Errorf("footer width = %d, want <= %d; footer = %q", width, model.width, footerLine)
			}
		})
	}
}

func TestViewerModelFooterCompactsAutoScrollStateForRemainingWidth(t *testing.T) {
	for _, test := range []struct {
		name    string
		tab     Tab
		enabled bool
		want    string
	}{
		{name: "container-on", tab: TabContainer, enabled: true, want: "refresh error: temporary failure | auto: ON"},
		{name: "container-off", tab: TabContainer, enabled: false, want: "refresh error: temporary failure | OFF"},
		{name: "execution-on", tab: TabExecution, enabled: true, want: "refresh error: temporary failure | auto: ON"},
		{name: "execution-off", tab: TabExecution, enabled: false, want: "refresh error: temporary failure | OFF"},
	} {
		t.Run(test.name, func(t *testing.T) {
			model := newRefreshingViewerModel(Dataset{
				Target:         "demo",
				ContainerLines: []string{"container line"},
				Executions: []ExecutionRun{
					{ID: "task-123", Events: []ExecutionEvent{{Message: "execution event"}}},
				},
			}, &viewerTestSource{})
			model.activeTab = test.tab
			model.width = 43
			model.height = 7
			if test.tab == TabContainer {
				model.containerAutoScroll = test.enabled
			} else {
				model.executionAutoScroll = test.enabled
			}

			next, _ := model.Update(viewerRefreshResultMsg{err: fmt.Errorf("temporary failure")})
			lines := strings.Split(next.(ViewerModel).View(), "\n")
			footer := ansi.Strip(lines[len(lines)-2])
			if footer != test.want {
				t.Fatalf("footer = %q, want %q", footer, test.want)
			}
		})
	}
}

func TestViewerModelNarrowFooterKeepsRefreshErrorPriority(t *testing.T) {
	model := newRefreshingViewerModel(Dataset{Target: "demo"}, &viewerTestSource{})
	model.width = 18
	model.height = 7

	next, _ := model.Update(viewerRefreshResultMsg{err: fmt.Errorf("temporary failure")})
	lines := strings.Split(next.(ViewerModel).View(), "\n")
	footer := ansi.Strip(lines[len(lines)-2])
	if !strings.HasPrefix(footer, "refresh error:") {
		t.Fatalf("footer = %q, want refresh error first", footer)
	}
	if strings.HasPrefix(footer, "auto-scroll:") || strings.HasPrefix(footer, "auto:") {
		t.Fatalf("footer = %q, want refresh error priority over auto-scroll state", footer)
	}
}

func TestViewerModelRefreshErrorPrecedesAutoScrollState(t *testing.T) {
	model := newRefreshingViewerModel(Dataset{Target: "demo"}, &viewerTestSource{})

	next, _ := model.Update(viewerRefreshResultMsg{err: fmt.Errorf("temporary failure")})
	footer := next.(ViewerModel).footerText()
	const want = "refresh error: temporary failure | auto-scroll: ON"
	if !strings.HasPrefix(footer, want) {
		t.Fatalf("footer = %q, want prefix %q", footer, want)
	}
}

func TestViewerModelFilterPromptStillReplacesAutoScrollFooter(t *testing.T) {
	model := NewViewerModel(Dataset{ContainerLines: []string{"container line"}})

	next, _ := model.Update(tea.WindowSizeMsg{Width: 80, Height: 7})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("/")})
	model = next.(ViewerModel)

	lines := strings.Split(model.View(), "\n")
	footer := ansi.Strip(lines[len(lines)-2])
	if !strings.HasPrefix(footer, "filter> ") {
		t.Fatalf("footer = %q, want filter prompt first", footer)
	}
	if strings.Contains(footer, "auto-scroll:") {
		t.Fatalf("footer = %q, want filter prompt to replace auto-scroll footer", footer)
	}
}

func TestViewerModelContainerFooterUsesKeyActionHints(t *testing.T) {
	model := NewViewerModel(Dataset{Target: "demo"})
	model.width = 200

	const want = "auto-scroll: ON | /: filter  | shift+left/right: horizontal | a: toggle auto-scroll | q: quit"
	if got := model.footerText(); got != want {
		t.Fatalf("footer = %q, want %q", got, want)
	}

	model.containerFilterText = "warning"
	const wantFiltered = "auto-scroll: ON | /: filter warning | shift+left/right: horizontal | a: toggle auto-scroll | q: quit"
	if got := model.footerText(); got != wantFiltered {
		t.Fatalf("filtered footer = %q, want %q", got, wantFiltered)
	}
}

func TestViewerModelExecutionFooterUsesKeyActionHints(t *testing.T) {
	model := NewViewerModel(Dataset{
		Target: "demo",
		Executions: []ExecutionRun{{
			ID:     "run-1",
			Events: []ExecutionEvent{{Message: "event"}},
		}},
	})
	model.activeTab = TabExecution
	model.width = 300

	const want = "auto-scroll: ON | run: All runs | focus: sidebar | up/down: select | pgup/pgdn: page | enter: details | left/right: focus | shift+left/right: horizontal | a: toggle auto-scroll | q: quit"
	if got := model.footerText(); got != want {
		t.Fatalf("footer = %q, want %q", got, want)
	}

	model.executionFilterText = "failed"
	model.executionFocus = executionFocusDetail
	const wantFiltered = "auto-scroll: ON | run: All runs | filter: failed | focus: detail | up/down: select | pgup/pgdn: page | enter: details | left/right: focus | shift+left/right: horizontal | a: toggle auto-scroll | q: quit"
	if got := model.footerText(); got != wantFiltered {
		t.Fatalf("filtered footer = %q, want %q", got, wantFiltered)
	}
}

func TestViewerModelKeyActionHintsTrimAsWholeFields(t *testing.T) {
	model := NewViewerModel(Dataset{Target: "demo"})
	model.width = 58
	model.height = 7

	lines := strings.Split(model.View(), "\n")
	containerFooter := strings.TrimRight(ansi.Strip(lines[len(lines)-2]), " ")
	if want := "auto-scroll: ON | /: filter"; containerFooter != want {
		t.Fatalf("container footer = %q, want %q", containerFooter, want)
	}
	if strings.HasSuffix(containerFooter, "|") {
		t.Fatalf("container footer = %q, want no dangling separator", containerFooter)
	}

	model.activeTab = TabExecution
	model.width = 48
	lines = strings.Split(model.View(), "\n")
	executionFooter := ansi.Strip(lines[len(lines)-2])
	if want := "auto-scroll: ON | run: All runs | focus: sidebar"; executionFooter != want {
		t.Fatalf("execution footer = %q, want %q", executionFooter, want)
	}
	if strings.HasSuffix(executionFooter, "|") {
		t.Fatalf("execution footer = %q, want no dangling separator", executionFooter)
	}
}

func TestViewerModelExecutionFooterShowsFocusAndNavigationHelp(t *testing.T) {
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{
				ID:     "task-123",
				Events: []ExecutionEvent{{Message: "one"}},
			},
		},
	})
	model.width = 220
	model.height = 7

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)

	view := model.View()
	lines := strings.Split(view, "\n")
	footer := ansi.Strip(lines[5])
	if !strings.Contains(footer, "run: All runs") {
		t.Fatalf("footer = %q, want selected run", footer)
	}
	if !strings.Contains(footer, "focus: sidebar") {
		t.Fatalf("footer = %q, want execution focus", footer)
	}
	if !strings.Contains(footer, "up/down: select") {
		t.Fatalf("footer = %q, want sidebar up/down guidance", footer)
	}
	if !strings.Contains(footer, "left/right: focus") {
		t.Fatalf("footer = %q, want left/right guidance", footer)
	}

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyDown})
	model = next.(ViewerModel)
	view = model.View()
	lines = strings.Split(view, "\n")
	footer = ansi.Strip(lines[5])
	if !strings.Contains(footer, "run: task-123") {
		t.Fatalf("footer = %q, want updated selected run", footer)
	}

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)
	view = model.View()
	lines = strings.Split(view, "\n")
	footer = ansi.Strip(lines[5])
	if !strings.Contains(footer, "focus: detail") {
		t.Fatalf("footer = %q, want detail focus", footer)
	}
	if !strings.Contains(footer, "up/down: select") {
		t.Fatalf("footer = %q, want detail up/down guidance", footer)
	}
}

func TestViewerModelExecutionSelectionRemainsVisibleAtNarrowWidth(t *testing.T) {
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{ID: "task-456", Events: []ExecutionEvent{{Message: "newer"}}},
			{ID: "task-123", Events: []ExecutionEvent{{Message: "older"}}},
		},
	})
	model.width = 32
	model.height = 7

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyDown})
	model = next.(ViewerModel)

	view := model.View()
	lines := strings.Split(view, "\n")
	footer := ansi.Strip(lines[5])

	if got := footer; got != "auto-scroll: ON | run: task-456" {
		t.Fatalf("footer = %q, want %q", got, "auto-scroll: ON | run: task-456")
	}
}

func TestViewerModelExecutionFooterKeepsActiveFilterVisible(t *testing.T) {
	model := NewViewerModel(Dataset{
		ContainerLines: []string{
			"container alpha",
			"execution beta",
		},
		Executions: []ExecutionRun{
			{ID: "task-456", Events: []ExecutionEvent{{Message: "filtered newer"}}},
			{ID: "task-123", Events: []ExecutionEvent{{Message: "filtered older"}}},
		},
	})
	model.width = 80
	model.height = 7

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("/")})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("container")})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyEnter})
	model = next.(ViewerModel)

	containerView := ansi.Strip(model.View())
	if !strings.Contains(containerView, "/: filter container") {
		t.Fatalf("container footer = %q, want container filter state", containerView)
	}

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("/")})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("execution")})
	model = next.(ViewerModel)

	promptView := ansi.Strip(model.View())
	if !strings.Contains(promptView, "filter> execution") {
		t.Fatalf("execution prompt = %q, want execution filter state", promptView)
	}
	if strings.Contains(promptView, "filter> container") {
		t.Fatalf("execution prompt leaked container filter state in %q", promptView)
	}

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyEnter})
	model = next.(ViewerModel)

	view := model.View()
	lines := strings.Split(view, "\n")
	footer := ansi.Strip(lines[5])

	if !strings.Contains(footer, "run: All runs") {
		t.Fatalf("footer = %q, want selected run", footer)
	}
	if !strings.Contains(footer, "filter: execution") {
		t.Fatalf("footer = %q, want execution filter indicator", footer)
	}
	if strings.Contains(footer, "filter: container") {
		t.Fatalf("footer = %q, want execution filter state only", footer)
	}
}

func TestViewerModelExecutionViewShowsSidebarAndDetailPane(t *testing.T) {
	model := NewViewerModel(Dataset{
		Target: "demo",
		Executions: []ExecutionRun{
			{
				ID:        "task-456",
				StartedAt: "2026-04-07T12:10:00Z",
				Status:    "completed",
				Summary:   "newer task",
				Events: []ExecutionEvent{
					{Timestamp: "2026-04-07T12:10:00Z", Level: "INFO", Message: "newer task"},
				},
			},
			{
				ID:        "task-123",
				StartedAt: "2026-04-07T12:00:00Z",
				Status:    "completed",
				Summary:   "older task",
				Events: []ExecutionEvent{
					{Timestamp: "2026-04-07T12:00:00Z", Level: "INFO", Message: "older task"},
				},
			},
		},
	})
	model.width = 80
	model.height = 10

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)

	view := model.View()
	stripped := ansi.Strip(view)
	if !strings.Contains(stripped, "All runs") {
		t.Fatalf("view %q does not contain All runs", stripped)
	}
	if !strings.Contains(stripped, "task-456") {
		t.Fatalf("view %q does not contain execution id", stripped)
	}

	bodyLines := executionBodyLines(view, model.viewportHeight())
	for i, line := range bodyLines {
		if got := ansi.StringWidth(line); got > model.width {
			t.Fatalf("body line %d width = %d, want <= %d; line = %q", i, got, model.width, line)
		}
	}

	firstRow := ansi.Strip(bodyLines[0])
	secondRow := ansi.Strip(bodyLines[1])
	firstDetail := "task-123 2026-04-07T12:00:00Z INFO older task"
	secondDetail := "task-456 2026-04-07T12:10:00Z INFO newer task"
	firstStart := strings.Index(firstRow, firstDetail)
	secondStart := strings.Index(secondRow, secondDetail)
	if firstStart <= 0 || secondStart <= 0 {
		t.Fatalf("body rows do not contain detail pane rows at expected positions: %q / %q", firstRow, secondRow)
	}
	if firstStart != secondStart {
		t.Fatalf("detail pane starts at inconsistent columns %d and %d in %q / %q", firstStart, secondStart, firstRow, secondRow)
	}
}

func TestViewerModelExecutionSidebarShowsStatusAsLeadingColumn(t *testing.T) {
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{
				ID:         "test-task-1",
				StartedAt:  "2026-05-14T15:25:54Z",
				Status:     "completed",
				EventCount: 3,
				Summary:    "Open browser and go to google.com",
			},
		},
	})
	model.selectedExecutionIndex = 1
	model.executionFocus = executionFocusSidebar

	lines := model.renderExecutionSidebar(120)
	if len(lines) < 2 {
		t.Fatalf("renderExecutionSidebar() returned %d lines, want at least 2", len(lines))
	}

	row := strings.TrimSpace(ansi.Strip(lines[1]))
	if !strings.HasPrefix(row, "Completed  test-task-1  2026-05-14T15:25:54Z  (3)") {
		t.Fatalf("sidebar row = %q, want status as leading column", row)
	}
}

func TestRenderExecutionSidebarRowColorsStatusColumn(t *testing.T) {
	row := renderExecutionSidebarRow(ExecutionRun{
		ID:         "test-task-1",
		StartedAt:  "2026-05-14T15:25:54Z",
		Status:     "completed",
		EventCount: 3,
		Summary:    "Open browser and go to google.com",
	}, false, false)

	if row == ansi.Strip(row) {
		t.Fatalf("renderExecutionSidebarRow() = %q, want ANSI styling", row)
	}
	if got := ansi.Strip(row); !strings.HasPrefix(got, "Completed  test-task-1  2026-05-14T15:25:54Z  (3)") {
		t.Fatalf("renderExecutionSidebarRow() stripped = %q, want status as leading column", got)
	}
	statusColumn := strings.SplitN(row, "  ", 2)[0]
	if statusColumn == ansi.Strip(statusColumn) {
		t.Fatalf("renderExecutionSidebarRow() status column = %q, want ANSI styling", statusColumn)
	}
}

func TestFormatExecutionStatusLabelHumanizesSnakeCase(t *testing.T) {
	if got := formatExecutionStatusLabel("awaiting_feedback"); got != "Awaiting Feedback" {
		t.Fatalf("formatExecutionStatusLabel() = %q, want %q", got, "Awaiting Feedback")
	}
}

func TestFormatExecutionStatusLabelNormalizesSeparators(t *testing.T) {
	for _, status := range []string{"awaiting-feedback", "awaiting feedback", "awaiting__feedback"} {
		if got := formatExecutionStatusLabel(status); got != "Awaiting Feedback" {
			t.Fatalf("formatExecutionStatusLabel(%q) = %q, want %q", status, got, "Awaiting Feedback")
		}
	}
}

func TestExecutionStatusStyleNormalizesSeparators(t *testing.T) {
	want := executionStatusStyle("awaiting_feedback", false).Render("Awaiting Feedback")
	for _, status := range []string{"awaiting-feedback", "awaiting feedback", "awaiting__feedback"} {
		if got := executionStatusStyle(status, false).Render("Awaiting Feedback"); got != want {
			t.Fatalf("executionStatusStyle(%q) rendered %q, want %q", status, got, want)
		}
	}
}

func TestViewerModelExecutionFilterOnlyAffectsDetailPane(t *testing.T) {
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{
				ID:        "task-123",
				StartedAt: "2026-04-07T12:00:00Z",
				Status:    "completed",
				Summary:   "workflow started",
				Events: []ExecutionEvent{
					{Timestamp: "2026-04-07T12:00:00Z", Level: "INFO", Message: "workflow started"},
					{Timestamp: "2026-04-07T12:00:01Z", Level: "WARN", Message: "retrying command"},
				},
			},
			{
				ID:        "task-456",
				StartedAt: "2026-04-07T12:10:00Z",
				Status:    "completed",
				Summary:   "other task",
				Events: []ExecutionEvent{
					{Timestamp: "2026-04-07T12:10:00Z", Level: "INFO", Message: "other task"},
				},
			},
		},
	})
	model.width = 80
	model.height = 10

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyDown})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("/")})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("retrying")})
	model = next.(ViewerModel)

	stripped := ansi.Strip(model.View())
	if !strings.Contains(stripped, "task-123") || !strings.Contains(stripped, "task-456") {
		t.Fatalf("sidebar changed under execution filter in %q", stripped)
	}
	if strings.Contains(stripped, "workflow started") {
		t.Fatalf("detail pane still shows filtered-out event in %q", stripped)
	}
	if !strings.Contains(stripped, "retrying command") {
		t.Fatalf("detail pane lost the matching event in %q", stripped)
	}
}

func TestViewerModelExecutionFilterDoesNotChangeContainerRowsAfterTabbingBack(t *testing.T) {
	model := NewViewerModel(Dataset{
		ContainerLines: []string{
			"alpha",
			"container beta",
			"execution gamma",
			"container delta",
		},
		Executions: []ExecutionRun{
			{
				ID:        "task-123",
				StartedAt: "2026-04-07T12:00:00Z",
				Status:    "running",
				Summary:   "workflow started",
				Events: []ExecutionEvent{
					{Timestamp: "2026-04-07T12:00:00Z", Level: "INFO", Message: "workflow started"},
					{Timestamp: "2026-04-07T12:00:01Z", Level: "INFO", Message: "retrying command"},
				},
			},
		},
	})
	model.width = 80
	model.height = 10

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("/")})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("container")})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyEnter})
	model = next.(ViewerModel)

	before := ansi.Strip(model.View())
	if !strings.Contains(before, "container beta") || !strings.Contains(before, "container delta") {
		t.Fatalf("baseline container view missing filtered rows in %q", before)
	}
	if strings.Contains(before, "execution gamma") || strings.Contains(before, "alpha") {
		t.Fatalf("baseline container view leaked unfiltered rows in %q", before)
	}
	if !strings.Contains(before, "/: filter container") {
		t.Fatalf("baseline container footer missing container filter in %q", before)
	}

	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRight})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("/")})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("execution")})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyEnter})
	model = next.(ViewerModel)
	next, _ = model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)

	after := ansi.Strip(model.View())
	if !strings.Contains(after, "container beta") || !strings.Contains(after, "container delta") {
		t.Fatalf("container view lost filtered row after execution filter in %q", after)
	}
	if strings.Contains(after, "execution gamma") || strings.Contains(after, "alpha") {
		t.Fatalf("container view leaked execution filter after tabbing back in %q", after)
	}
	if !strings.Contains(after, "/: filter container") {
		t.Fatalf("container footer leaked execution filter in %q", after)
	}
}

func TestViewerModelAllRunsPrefixesRowsWithExecutionID(t *testing.T) {
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{
				ID: "task-123",
				Events: []ExecutionEvent{
					{Timestamp: "2026-04-07T12:00:00Z", Level: "INFO", Message: "workflow started"},
				},
			},
			{
				ID: "task-456",
				Events: []ExecutionEvent{
					{Timestamp: "2026-04-07T12:10:00Z", Level: "INFO", Message: "workflow completed"},
				},
			},
		},
	})
	model.width = 80
	model.height = 10

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)

	stripped := ansi.Strip(model.View())
	if !strings.Contains(stripped, "task-123 2026-04-07T12:00:00Z INFO workflow started") {
		t.Fatalf("merged view missing task-123 row in %q", stripped)
	}
	if !strings.Contains(stripped, "task-456 2026-04-07T12:10:00Z INFO workflow completed") {
		t.Fatalf("merged view missing task-456 row in %q", stripped)
	}
}

func TestViewerModelExecutionViewKeepsBodyWithinWidthAtNarrowWidths(t *testing.T) {
	model := NewViewerModel(Dataset{
		Executions: []ExecutionRun{
			{
				ID:        "task-456",
				StartedAt: "2026-04-07T12:10:00Z",
				Status:    "completed",
				Summary:   "newer task",
				Events: []ExecutionEvent{
					{Timestamp: "2026-04-07T12:10:00Z", Level: "INFO", Message: "newer task"},
				},
			},
		},
	})
	model.width = 2
	model.height = 8

	next, _ := model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model = next.(ViewerModel)

	bodyLines := executionBodyLines(model.View(), model.viewportHeight())
	for i, line := range bodyLines {
		if got := ansi.StringWidth(line); got > model.width {
			t.Fatalf("body line %d width = %d, want <= %d; line = %q", i, got, model.width, line)
		}
	}
}

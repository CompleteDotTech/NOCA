// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package app

import (
	"encoding/json"
	"fmt"
	"regexp"
	"strings"
	"testing"
	"time"

	tea "github.com/charmbracelet/bubbletea"

	"github.com/NVIDIA/NOCA/internal/tui/state"
)

// makeManyLogLines synthesizes N log lines, each of varying length, used to
// validate that the simple-mode log viewport scrolls vertically (more lines
// than visible) and horizontally (lines wider than the panel).
func makeManyLogLines(n int) []state.LogLine {
	out := make([]state.LogLine, n)
	base := time.Date(2026, 5, 6, 1, 0, 0, 0, time.UTC)
	for i := 0; i < n; i++ {
		out[i] = state.LogLine{
			Time:   base.Add(time.Duration(i) * time.Second),
			Level:  state.LogInfo,
			Source: state.SourceCLI,
			Msg: fmt.Sprintf("line %02d %s", i,
				strings.Repeat("very-long-token ", 12)),
		}
	}
	return out
}

func TestSimpleLogVerticalScroll(t *testing.T) {
	rt := state.NewRuntime()
	var model tea.Model = New(rt)
	model, _ = model.Update(tea.WindowSizeMsg{Width: 180, Height: 40})

	snap := state.Snapshot{Now: time.Now().UTC(), Logs: makeManyLogLines(80)}
	model, _ = model.Update(SnapshotMsg(snap))

	m := model.(Model)
	if !m.simpleLogReady {
		t.Fatal("viewport should be initialised after WindowSizeMsg")
	}
	if !m.simpleLogFollow {
		t.Fatal("follow should default to true")
	}
	bottomY := m.simpleLogVP.YOffset

	model, _ = model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model, _ = model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model, _ = model.Update(tea.KeyMsg{Type: tea.KeyUp})
	m = model.(Model)
	if m.simpleLogVP.YOffset >= bottomY {
		t.Errorf("Up in focused Log should reduce YOffset; got %d (was %d)", m.simpleLogVP.YOffset, bottomY)
	}
	if m.simpleLogFollow {
		t.Error("follow should turn off after manual scroll up")
	}

	scrolledY := m.simpleLogVP.YOffset
	newSnap := state.Snapshot{Now: time.Now().UTC(), Logs: append(snap.Logs, makeManyLogLines(5)...)}
	model, _ = model.Update(SnapshotMsg(newSnap))
	m = model.(Model)
	if m.simpleLogVP.YOffset != scrolledY {
		t.Errorf("scroll position should persist across snapshots while follow is off; got %d want %d",
			m.simpleLogVP.YOffset, scrolledY)
	}

	model, _ = model.Update(tea.KeyMsg{Type: tea.KeyEnd})
	m = model.(Model)
	if !m.simpleLogFollow {
		t.Error("End should re-enable follow")
	}

	model, _ = model.Update(SnapshotMsg(state.Snapshot{Now: time.Now().UTC(), Logs: append(newSnap.Logs, makeManyLogLines(5)...)}))
	m = model.(Model)
	if !m.simpleLogVP.AtBottom() {
		t.Error("with follow on, viewport should track new lines and stay at bottom")
	}
}

func TestSimpleLogHorizontalScroll(t *testing.T) {
	rt := state.NewRuntime()
	var model tea.Model = New(rt)
	model, _ = model.Update(tea.WindowSizeMsg{Width: 180, Height: 40})

	snap := state.Snapshot{Now: time.Now().UTC(), Logs: makeManyLogLines(20)}
	model, _ = model.Update(SnapshotMsg(snap))

	model, _ = model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model, _ = model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model, _ = model.Update(tea.KeyMsg{Type: tea.KeyShiftRight})
	model, _ = model.Update(tea.KeyMsg{Type: tea.KeyShiftRight})
	m := model.(Model)
	if pct := m.simpleLogVP.HorizontalScrollPercent(); pct == 0 {
		t.Errorf("Shift+Right should advance horizontal scroll; got pct=%f", pct)
	}

	pctRight := m.simpleLogVP.HorizontalScrollPercent()
	model, _ = model.Update(tea.KeyMsg{Type: tea.KeyShiftLeft})
	m = model.(Model)
	if pct := m.simpleLogVP.HorizontalScrollPercent(); pct >= pctRight {
		t.Errorf("Shift+Left should retract horizontal scroll; got %f (was %f)", pct, pctRight)
	}
}

func TestSimpleTabFocusRoutesArrowKeysToSections(t *testing.T) {
	rt := state.NewRuntime()
	var model tea.Model = New(rt)
	model, _ = model.Update(tea.WindowSizeMsg{Width: 180, Height: 40})
	model, _ = model.Update(SnapshotMsg(state.Snapshot{Now: time.Now().UTC(), Logs: makeManyLogLines(40)}))

	row0 := model.(Model).simpleRow
	model, _ = model.Update(tea.KeyMsg{Type: tea.KeyDown})
	if model.(Model).simpleRow == row0 {
		t.Error("Down should advance Config row")
	}

	row1 := model.(Model).simpleRow
	model, _ = model.Update(tea.KeyMsg{Type: tea.KeyTab})
	model, _ = model.Update(tea.KeyMsg{Type: tea.KeyDown})
	m := model.(Model)
	if m.simpleRow != row1 {
		t.Errorf("Down in focused reserved pane should not move Config row; got %d want %d", m.simpleRow, row1)
	}

	model, _ = model.Update(tea.KeyMsg{Type: tea.KeyTab})
	yBefore := model.(Model).simpleLogVP.YOffset
	model, _ = model.Update(tea.KeyMsg{Type: tea.KeyUp})
	m = model.(Model)
	if m.simpleRow != row1 {
		t.Errorf("Up in focused Log should not move Config row; got %d want %d", m.simpleRow, row1)
	}
	if m.simpleLogVP.YOffset >= yBefore {
		t.Error("Up in focused Log should scroll the log up")
	}
}

func TestAdvancedLogsTabScrollsVerticallyAndHorizontally(t *testing.T) {
	var model tea.Model = New(state.NewRuntime())
	model, _ = model.Update(tea.WindowSizeMsg{Width: 180, Height: 44})
	model, _ = model.Update(SnapshotMsg(state.Snapshot{Now: time.Now().UTC(), Logs: makeManyLogLines(80)}))
	model, _ = model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("m")})
	model, _ = model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("5")})

	// Render once so the logs viewport has its content and dimensions before
	// the scroll key is handled.
	_ = model.View()
	bottomY := model.(Model).logs.vp.YOffset

	model, _ = model.Update(tea.KeyMsg{Type: tea.KeyPgUp})
	m := model.(Model)
	if m.logs.follow {
		t.Fatal("PgUp should disable follow in the advanced Logs tab")
	}
	if m.logs.vp.YOffset >= bottomY {
		t.Fatalf("PgUp should move advanced Logs viewport up; got %d was %d", m.logs.vp.YOffset, bottomY)
	}

	model, _ = model.Update(tea.KeyMsg{Type: tea.KeyShiftRight})
	m = model.(Model)
	if pct := m.logs.vp.HorizontalScrollPercent(); pct == 0 {
		t.Fatalf("Shift+Right should horizontally scroll advanced Logs; got pct=%f", pct)
	}
}

func TestLowerLogPaneScrollsHorizontally(t *testing.T) {
	logs := makeManyLogLines(40)
	for i := range logs {
		logs[i].Source = state.SourceBridge
		logs[i].RunID = "run_scroll"
	}
	var model tea.Model = New(state.NewRuntime())
	model, _ = model.Update(tea.WindowSizeMsg{Width: 120, Height: 44})
	model, _ = model.Update(SnapshotMsg(state.Snapshot{Now: time.Now().UTC(), Logs: logs}))
	model, _ = model.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune("m")})

	m := model.(Model)
	before := stripANSI(m.renderLowerLogPane(120, m.lowerLogPaneHeight(m.bodyHeight())))
	model, _ = model.Update(tea.KeyMsg{Type: tea.KeyShiftRight})
	model, _ = model.Update(tea.KeyMsg{Type: tea.KeyShiftRight})
	m = model.(Model)
	afterRight := stripANSI(m.renderLowerLogPane(120, m.lowerLogPaneHeight(m.bodyHeight())))
	if afterRight == before {
		t.Fatal("Shift+Right should change the lower log pane's visible horizontal window")
	}

	model, _ = model.Update(tea.KeyMsg{Type: tea.KeyShiftLeft})
	model, _ = model.Update(tea.KeyMsg{Type: tea.KeyShiftLeft})
	m = model.(Model)
	afterLeft := stripANSI(m.renderLowerLogPane(120, m.lowerLogPaneHeight(m.bodyHeight())))
	if afterLeft != before {
		t.Fatal("Shift+Left should restore the lower log pane's initial horizontal window")
	}
}

func TestLogsScreenIngestLogLineAppendsAndRebuilds(t *testing.T) {
	ls := newLogsScreen()
	ls.Resize(120, 30)
	line := state.LogLine{
		Time:   time.Date(2026, 5, 6, 1, 2, 3, 0, time.UTC),
		Level:  state.LogInfo,
		Source: state.SourceCLI,
		Msg:    "streamed line",
	}

	ls.IngestLogLine(line)
	if len(ls.snap.Logs) != 1 {
		t.Fatalf("len(logs) = %d, want 1", len(ls.snap.Logs))
	}
	if ls.snap.Logs[0].Msg != "streamed line" {
		t.Fatalf("ingested msg = %q, want streamed line", ls.snap.Logs[0].Msg)
	}
	if !strings.Contains(ls.vp.View(), "streamed line") {
		t.Fatalf("viewport missing ingested line: %q", ls.vp.View())
	}

	ls.follow = false
	ls.IngestLogLine(state.LogLine{
		Time:   line.Time.Add(time.Second),
		Level:  state.LogWarn,
		Source: state.SourceBridge,
		Msg:    "second line",
	})
	if len(ls.snap.Logs) != 2 {
		t.Fatalf("len(logs) = %d, want 2", len(ls.snap.Logs))
	}
	if !strings.Contains(ls.vp.View(), "second line") {
		t.Fatalf("viewport should rebuild with follow off; got %q", ls.vp.View())
	}
}

func TestLogsShortHelpDoesNotAdvertiseNoOpWrap(t *testing.T) {
	for _, hint := range newLogsScreen().ShortHelp() {
		if hint.Key == "w" || strings.Contains(strings.ToLower(hint.Desc), "wrap") {
			t.Fatalf("logs short help should not advertise wrap until it is implemented: %#v", hint)
		}
	}
}

func TestAdvancedLogLineFieldsRenderDeterministically(t *testing.T) {
	line := state.LogLine{
		Time:   time.Date(2026, 5, 6, 1, 2, 3, 0, time.UTC),
		Level:  state.LogInfo,
		Source: state.SourceBridge,
		Msg:    "task progress",
		Fields: map[string]string{
			"zeta":  "last",
			"alpha": "first",
			"mid":   "middle",
		},
	}

	got := stripANSI(formatLine(line, false))
	wantOrder := regexp.MustCompile(`task progress alpha=first mid=middle zeta=last$`)
	if !wantOrder.MatchString(got) {
		t.Fatalf("fields should render in stable key order; got %q", got)
	}

	for i := 0; i < 100; i++ {
		if next := stripANSI(formatLine(line, false)); next != got {
			t.Fatalf("formatLine should be deterministic; first %q next %q", got, next)
		}
	}

	gotJSON := stripANSI(formatLine(line, true))
	wantJSONOrder := regexp.MustCompile(`"alpha":"first","mid":"middle","zeta":"last"\}$`)
	if !wantJSONOrder.MatchString(gotJSON) {
		t.Fatalf("json fields should render in stable key order; got %q", gotJSON)
	}
}

func TestLogPanesEscapeTaskOutput(t *testing.T) {
	line := state.LogLine{
		Level: state.LogError, Source: state.SourceBridge, RunID: "run\x07",
		Msg: "tool 雪\x1b", Fields: map[string]string{"field\x7f": "result\u009b"},
	}
	for name, got := range map[string]string{
		"advanced": formatLine(line, false),
		"lower":    formatLowerLogLine(line, 180),
	} {
		if strings.ContainsAny(got, "\x07\x7f\u009b") {
			t.Errorf("%s has raw controls: %q", name, got)
		}
		for _, want := range []string{"tool 雪\\u001b", "run\\u0007", "field\\u007f=result\\u009b"} {
			if !strings.Contains(stripANSI(got), want) {
				t.Errorf("%s missing %q in %q", name, want, got)
			}
		}
	}
	screen := newLogsScreen()
	screen.Resize(180, 12)
	line.Fields, line.RunID = nil, ""
	screen.IngestLogLine(line)
	screen.IngestLogLine(state.LogLine{Source: state.SourceBridge, Level: state.LogInfo, Msg: "[fragment"})
	got := stripANSI(screen.View(180, 12))
	if !strings.Contains(got, "tool 雪\\u001b") || !strings.Contains(got, "[fragment") {
		t.Fatalf("fragmented log text missing: %q", got)
	}
}

func TestTaskLogLineLayoutAndStatus(t *testing.T) {
	line := state.LogLine{Level: state.LogError, Source: state.SourceInference, Msg: "first\n雪\x07"}
	logs := []state.LogLine{line}
	screen := inferenceScreen{snap: state.Snapshot{Logs: logs}}
	event := state.BridgeEvent{Kind: "task.failed", Terminal: true, Payload: map[string]any{"error": line.Msg}}
	for name, got := range map[string]string{
		"lower":     formatLowerLogLine(line, 120),
		"status":    latestErrorFooterStatus(logs, 120, false),
		"inference": screen.renderStatusLine(120),
		"toast":     taskFailureToast(event),
	} {
		if strings.ContainsAny(got, "\n\x07") || !strings.Contains(got, "first 雪\\u0007") {
			t.Errorf("%s should keep a single readable line: %q", name, got)
		}
	}
	got := stripANSI(formatLine(line, false))
	first, second, ok := strings.Cut(got, "\n")
	if !ok || !strings.HasSuffix(strings.TrimSpace(first), "first") || strings.TrimSpace(second) != "雪\\u0007" {
		t.Fatalf("log lost line break: %q", got)
	}
}

func TestTaskEventViewsEscapeNestedToolOutput(t *testing.T) {
	event := state.BridgeEvent{Kind: "tool.result", Payload: map[string]any{
		"result": map[string]any{"text": "nested\x07"},
	}}
	for name, view := range map[string]string{
		"live":      renderBridgeEventLine(event, 120),
		"selected":  plainBridgeEventLine(event, 120),
		"inspector": (tasksScreen{}).renderInspectorPane(120, 16, []state.BridgeEvent{event}),
	} {
		if strings.Contains(view, "\x07") || !strings.Contains(view, "nested\\u0007") {
			t.Errorf("%s should quote nested controls: %q", name, view)
		}
	}
}

func TestAdvancedLogLineJSONModeRendersParseableJSON(t *testing.T) {
	line := state.LogLine{
		Time:   time.Date(2026, 5, 6, 1, 2, 3, 0, time.UTC),
		Level:  state.LogWarn,
		Source: state.SourceBridge,
		RunID:  "run-json",
		Msg:    "quoted \"message\"\n雪\x1b\x7f\u009b",
		Fields: map[string]string{
			"path": `C:\tmp\quoted "value"`,
		},
	}

	raw := formatLine(line, true)
	if strings.ContainsAny(raw, "\x7f\u009b") {
		t.Fatalf("raw control in JSON mode: %q", raw)
	}
	got := stripANSI(raw)

	var fields map[string]string
	if err := json.Unmarshal([]byte(got), &fields); err != nil {
		t.Fatalf("JSON-mode log line should parse as JSON, got %q: %v", got, err)
	}
	if fields["msg"] != line.Msg || fields["path"] != line.Fields["path"] {
		t.Fatalf("JSON-mode log line lost escaped values: %#v", fields)
	}
}

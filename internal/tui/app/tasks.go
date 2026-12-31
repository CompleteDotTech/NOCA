// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

// Package tasks renders the Tasks tab: a master list of recent task runs and
// a live bridge-session drill-in showing the NDJSON event stream for the
// highlighted task.
package app

import (
	"fmt"
	"sort"
	"strings"
	"time"

	tea "github.com/charmbracelet/bubbletea"

	"github.com/NVIDIA/NOCA/internal/termtext"
	"github.com/NVIDIA/NOCA/internal/tui/state"
	"github.com/NVIDIA/NOCA/internal/tui/ui"
)

// tasksRuntimeAPI is the subset of *state.Runtime the Tasks tab needs.
type tasksRuntimeAPI interface {
	StartTask(req state.TaskRunRequest) string
	Abort(runID string)
	Kill(runID string)
	Timeout(runID string)
	BridgeEvents(runID string) <-chan state.BridgeEvent
}

type taskRunViewState struct {
	evtCursor int
	lastEvt   time.Time
	evtRate   float64
}

// RequestBridgeStreamMsg is emitted by this tab (via its returned tea.Cmd) to
// ask the root app to start pumping events for a specific runID.
type RequestBridgeStreamMsg struct{ RunID string }

// Model is the Tasks tab.
type tasksScreen struct {
	runtime    tasksRuntimeAPI
	snap       state.Snapshot
	cursor     int
	filter     string
	filterOpen bool
	fullscreen bool
	events     map[string][]state.BridgeEvent
	runState   map[string]taskRunViewState
	subscribed map[string]bool
	form       ui.Form
	hasForm    bool
	width      int
}

// New constructs a Tasks tab.
func newTasksScreen(runtime tasksRuntimeAPI) tasksScreen {
	return tasksScreen{
		runtime:    runtime,
		events:     map[string][]state.BridgeEvent{},
		runState:   map[string]taskRunViewState{},
		subscribed: map[string]bool{},
	}
}

// Init is a no-op; data arrives via SnapshotMsg / BridgeEventMsg from app.
func (m tasksScreen) Init() tea.Cmd { return nil }

// Title for the tab strip.
func (m tasksScreen) Title() string { return "Tasks" }

// CapturesGlobalKeys reports whether key input belongs to this tab before
// global app shortcuts such as 1-6 tab switching.
func (m tasksScreen) CapturesGlobalKeys() bool { return m.hasForm || m.filterOpen }

// ShortHelp returns the per-tab footer hints for the current mode.
func (m tasksScreen) ShortHelp() []ui.KeyHint {
	if m.hasForm {
		return []ui.KeyHint{
			ui.Hint("Tab", "next"), ui.Hint("⇧Tab", "prev"),
			ui.Hint("⏎", "advance"), ui.Hint("^S", "submit"),
			ui.Hint("Esc", "cancel"),
		}
	}
	if m.fullscreen {
		return []ui.KeyHint{
			ui.Hint("↑↓/j/k", "event"),
			ui.Hint("a", "abort"), ui.Hint("x", "kill"), ui.Hint("t", "timeout"),
			ui.Hint("Esc", "back"),
		}
	}
	if m.filterOpen {
		return []ui.KeyHint{
			ui.Hint("type", "filter"), ui.Hint("⌫", "delete"),
			ui.Hint("⏎", "apply"), ui.Hint("Esc", "close"),
		}
	}
	return []ui.KeyHint{
		ui.Hint("↑↓/j/k", "nav"),
		ui.Hint("n", "new task"),
		ui.Hint("⏎", "fullscreen"),
		ui.Hint("a", "abort"), ui.Hint("x", "kill"), ui.Hint("t", "timeout"),
		ui.Hint("/", "filter"),
	}
}

// SetSnapshot pushes a fresh snapshot into the tab.
func (m *tasksScreen) SetSnapshot(s state.Snapshot) {
	m.snap = s
	if m.cursor >= len(m.filteredTasks()) {
		m.cursor = 0
	}
}

// IngestBridgeEvent records a live NDJSON event for a task.
func (m *tasksScreen) IngestBridgeEvent(evt state.BridgeEvent) {
	buf := m.events[evt.RunID]
	buf = append(buf, evt)
	if len(buf) > 400 {
		buf = buf[len(buf)-400:]
	}
	m.events[evt.RunID] = buf

	now := time.Now()
	runState := m.runViewState(evt.RunID)
	if !runState.lastEvt.IsZero() {
		dt := now.Sub(runState.lastEvt).Seconds()
		if dt > 0 {
			inst := 1.0 / dt
			runState.evtRate = 0.85*runState.evtRate + 0.15*inst
		}
	}
	runState.lastEvt = now
	m.setRunViewState(evt.RunID, runState)
}

// Update handles key messages.
func (m tasksScreen) Update(msg tea.Msg) (tasksScreen, tea.Cmd) {
	if m.hasForm {
		return m.updateTaskForm(msg)
	}
	if m.filterOpen {
		return m.updateTaskFilter(msg), nil
	}

	switch msg := msg.(type) {
	case tea.WindowSizeMsg:
		m.width = msg.Width
	case tea.KeyMsg:
		var cmd tea.Cmd
		m, cmd = m.handleTaskKey(msg)
		if m.hasForm {
			return m, cmd
		}
	}
	return m, m.subscribeToRunningTasks()
}

func (m tasksScreen) updateTaskForm(msg tea.Msg) (tasksScreen, tea.Cmd) {
	updated, cmd := m.form.Update(msg)
	m.form = updated
	if m.form.Submitted() {
		runID := m.runtime.StartTask(taskRequestFromValues(m.form.Values()))
		m.subscribed[runID] = true
		m.hasForm = false
		return m, func() tea.Msg { return RequestBridgeStreamMsg{RunID: runID} }
	}
	if m.form.Canceled() {
		m.hasForm = false
	}
	return m, cmd
}

func (m tasksScreen) updateTaskFilter(msg tea.Msg) tasksScreen {
	key, ok := msg.(tea.KeyMsg)
	if !ok {
		return m
	}
	switch key.String() {
	case "enter", "esc":
		m.filterOpen = false
	case "backspace", "ctrl+h":
		m.filter = removeLastRune(m.filter)
	default:
		if key.Type == tea.KeyRunes {
			m.filter += string(key.Runes)
		}
	}
	if m.cursor >= len(m.filteredTasks()) {
		m.cursor = 0
	}
	return m
}

func removeLastRune(value string) string {
	if value == "" {
		return value
	}
	runes := []rune(value)
	return string(runes[:len(runes)-1])
}

func (m tasksScreen) handleTaskKey(msg tea.KeyMsg) (tasksScreen, tea.Cmd) {
	switch msg.String() {
	case "up", "k":
		return m.moveTaskSelection(-1), nil
	case "down", "j":
		return m.moveTaskSelection(1), nil
	case "enter":
		return m.openSelectedTask(), nil
	case "esc":
		m.fullscreen = false
	case "/":
		m.filterOpen = !m.fullscreen
	case "a":
		m.applyToSelectedRun(m.runtime.Abort)
	case "K", "f1":
		// Reserved.
	case "x":
		m.applyToSelectedRun(m.runtime.Kill)
	case "t":
		m.applyToSelectedRun(m.runtime.Timeout)
	case "n":
		if !m.fullscreen {
			m.form = newTaskForm(m.defaultSandbox())
			m.hasForm = true
			return m, m.form.Init()
		}
	}
	return m, nil
}

func (m tasksScreen) moveTaskSelection(delta int) tasksScreen {
	if !m.fullscreen {
		rows := m.filteredTasks()
		if len(rows) > 0 {
			m.cursor = (m.cursor + delta + len(rows)) % len(rows)
			m.resetEventCursor(m.selectedRunID())
		}
		return m
	}
	runID := m.selectedRunID()
	runState := m.runViewState(runID)
	if delta < 0 && runState.evtCursor > 0 {
		runState.evtCursor--
		m.setRunViewState(runID, runState)
	}
	if delta > 0 && runState.evtCursor < len(m.events[runID])-1 {
		runState.evtCursor++
		m.setRunViewState(runID, runState)
	}
	return m
}

func (m tasksScreen) openSelectedTask() tasksScreen {
	if !m.fullscreen && len(m.filteredTasks()) > 0 {
		m.fullscreen = true
		m.resetEventCursor(m.selectedRunID())
	}
	return m
}

func (m tasksScreen) applyToSelectedRun(action func(string)) {
	if id := m.selectedRunID(); id != "" {
		action(id)
	}
}

func (m tasksScreen) subscribeToRunningTasks() tea.Cmd {

	var cmds []tea.Cmd
	for _, t := range m.snap.Tasks {
		if !m.subscribed[t.RunID] {
			if t.Status == state.TaskRunning || t.Status == state.TaskPlanning || t.Status == state.TaskExecuting {
				id := t.RunID
				m.subscribed[id] = true
				cmds = append(cmds, func() tea.Msg { return RequestBridgeStreamMsg{RunID: id} })
			}
		}
	}
	return tea.Batch(cmds...)
}

// Overlay returns the new-task form card, or "" when closed.
func (m tasksScreen) Overlay() string {
	if !m.hasForm {
		return ""
	}
	return ui.NewModalForm(m.form).Card()
}

// View renders the tab.
func (m tasksScreen) View(width, bodyHeight int) string {
	if m.fullscreen {
		return m.viewFullscreen(width, bodyHeight)
	}
	return m.viewSplit(width, bodyHeight)
}

func (m tasksScreen) viewSplit(width, bodyHeight int) string {
	leftW := width * 60 / 100
	rightW := width - leftW - 1

	left := m.renderList(leftW, bodyHeight)
	right := m.renderSessionPane(rightW, bodyHeight)

	return ui.Columns{
		Panes: []ui.Pane{{Content: left, Width: leftW}, {Content: right, Width: rightW}},
		Width: width,
		Gap:   1,
	}.View()
}

func (m tasksScreen) renderList(width, height int) string {
	cols := []ui.Column{
		{Title: "run_id", Width: 11},
		{Title: "status", Width: 14},
		{Title: "sandbox", Width: 30},
		{Title: "age", Width: 8},
		{Title: "duration", Width: 10},
	}
	rows := []ui.Row{}
	for _, t := range m.filteredTasks() {
		rows = append(rows, ui.Row{
			t.RunID,
			ui.Pill(string(t.Status)),
			t.SandboxID,
			ageSince(t.CreatedAt, m.snap.Now),
			durationStr(t),
		})
	}
	body := ui.Table{Columns: cols, Rows: rows, Selected: m.cursor, Cursor: true, Empty: "no tasks"}.View()
	var filterLine string
	if m.filterOpen || m.filter != "" {
		filterLine = "\n" + ui.Muted("filter: "+m.filter)
	}
	inner := body + filterLine
	return ui.Panel{Title: "Tasks", TitleRule: true, Body: inner, Width: width, Height: height, Focused: true}.View()
}

func (m tasksScreen) renderSessionPane(width, height int) string {
	runID := m.selectedRunID()
	if runID == "" {
		return ui.Panel{Title: "Task Session", Body: ui.Muted("no task selected"), Width: width, Height: height}.View()
	}
	t := m.currentTask()
	evts := m.events[runID]
	runState := m.runViewState(runID)

	var b strings.Builder
	meta := fmt.Sprintf("phase: %-10s · sandbox: %s · timeout: 240s", t.Phase, t.SandboxID)
	b.WriteString(ui.Muted(meta))
	b.WriteString("\n")
	b.WriteString(ui.Separator(width - 4))
	b.WriteString("\n")

	rows := bridgeLines(evts, width-6, max(height-7, 3))
	b.WriteString(rows)
	b.WriteString("\n")
	status := fmt.Sprintf("▶ live tail · %d events · %.1f ev/s", len(evts), runState.evtRate)
	b.WriteString(ui.Success(status))

	return ui.Panel{Title: fmt.Sprintf("Task Session · %s · %s", runID, t.SandboxID), Body: b.String(), Width: width, Height: height}.View()
}

func (m tasksScreen) viewFullscreen(width, height int) string {
	runID := m.selectedRunID()
	t := m.currentTask()
	evts := m.events[runID]

	top := m.renderFullscreenBanner(width, t)
	leftW := width * 70 / 100
	rightW := width - leftW - 1

	var leftBody strings.Builder
	runState := m.runViewState(runID)
	leftBody.WriteString(bridgeLinesAround(evts, leftW-6, height-10, runState.evtCursor))
	left := ui.Panel{Title: "NDJSON Events", Body: leftBody.String(), Width: leftW, Height: height - 4, Focused: true}.View()

	right := m.renderInspectorPane(rightW, height-6, evts)
	row := ui.Columns{
		Panes: []ui.Pane{{Content: left, Width: leftW}, {Content: right, Width: rightW}},
		Width: width,
		Gap:   1,
	}.View()
	return ui.Stack(top, row)
}

func (m tasksScreen) renderFullscreenBanner(width int, t state.Task) string {
	meta := ui.Muted(fmt.Sprintf(
		"sandbox: %s · status: %s · exit: %s",
		t.SandboxID, ui.PlainPill(string(t.Status)), exitStr(t),
	))
	active := displayPhase(t.Phase)
	phases := make([]ui.Phase, 0, len(taskPhaseLabels))
	for _, p := range taskPhaseLabels {
		state := ui.PhasePending
		if p == active {
			state = ui.PhaseActive
		} else if phaseOrder(p) < phaseOrder(t.Phase) {
			state = ui.PhaseDone
		}
		phases = append(phases, ui.Phase{Label: p, State: state})
	}
	return ui.PhaseBanner{
		Title:  fmt.Sprintf("Task Session · %s", t.RunID),
		Meta:   meta,
		Phases: phases,
		Width:  width,
	}.View()
}

func (m tasksScreen) renderInspectorPane(width, height int, evts []state.BridgeEvent) string {
	var b strings.Builder
	cursor := m.runViewState(m.selectedRunID()).evtCursor
	if cursor < len(evts) {
		ev := evts[cursor]
		meta := fmt.Sprintf("evt: %s\nrun: %s\nphase: %s\nkind: %s\nterminal: %t\nexit_code: %d",
			ev.EventID, ev.RunID, ev.Phase, ev.Kind, ev.Terminal, ev.ExitCode)
		b.WriteString(ui.Plain(termtext.Escape(meta)))
		b.WriteString("\n\n")
		b.WriteString(ui.PanelTitle("payload"))
		b.WriteString("\n")
		b.WriteString(ui.Plain(termtext.Escape(prettyJSON(ev.Payload, width-4))))
	} else {
		b.WriteString(ui.Muted("select an event (↑↓)"))
	}
	return ui.Panel{Title: "Event Inspector", Body: b.String(), Width: width, Height: height + 2}.View()
}

// ---- helpers ----

func (m tasksScreen) filteredTasks() []state.Task {
	if m.filter == "" {
		return m.snap.Tasks
	}
	var out []state.Task
	q := strings.ToLower(m.filter)
	for _, t := range m.snap.Tasks {
		hay := strings.ToLower(t.RunID + " " + string(t.Status) + " " + t.SandboxID)
		if strings.Contains(hay, q) {
			out = append(out, t)
		}
	}
	return out
}

func newTaskForm(sandboxID string) ui.Form {
	return ui.NewForm("New Task", []ui.Field{
		{Label: "Sandbox", Key: "sandbox", Placeholder: "sandbox id", Initial: sandboxID, Required: true},
		{Label: "Prompt", Key: "prompt", Placeholder: "describe the task to run", Required: true},
	})
}

func taskRequestFromValues(vals map[string]string) state.TaskRunRequest {
	return state.TaskRunRequest{
		SandboxID: strings.TrimSpace(vals["sandbox"]),
		Prompt:    strings.TrimSpace(vals["prompt"]),
	}
}

func (m tasksScreen) defaultSandbox() string {
	if strings.TrimSpace(m.snap.DefaultSbx) != "" {
		return m.snap.DefaultSbx
	}
	for _, sb := range m.snap.Sandboxes {
		if sb.State == state.SandboxReady {
			return sb.ID
		}
	}
	if len(m.snap.Sandboxes) > 0 {
		return m.snap.Sandboxes[0].ID
	}
	return ""
}

func (m tasksScreen) selectedRunID() string {
	rows := m.filteredTasks()
	if len(rows) == 0 {
		return ""
	}
	return rows[m.cursor].RunID
}

func (m tasksScreen) runViewState(runID string) taskRunViewState {
	if runID == "" {
		return taskRunViewState{}
	}
	return m.runState[runID]
}

func (m *tasksScreen) setRunViewState(runID string, runState taskRunViewState) {
	if runID == "" {
		return
	}
	if m.runState == nil {
		m.runState = map[string]taskRunViewState{}
	}
	m.runState[runID] = runState
}

func (m *tasksScreen) resetEventCursor(runID string) {
	runState := m.runViewState(runID)
	runState.evtCursor = 0
	m.setRunViewState(runID, runState)
}

func (m tasksScreen) currentTask() state.Task {
	rows := m.filteredTasks()
	if len(rows) == 0 {
		return state.Task{}
	}
	return rows[m.cursor]
}

func bridgeLines(evts []state.BridgeEvent, width, height int) string {
	if len(evts) == 0 {
		return ui.Muted("  (no events yet)")
	}
	if width < 1 || height < 1 {
		return ""
	}
	start := 0
	if len(evts) > height {
		start = len(evts) - height
	}
	var b strings.Builder
	for _, e := range evts[start:] {
		b.WriteString(renderBridgeEventLine(e, width))
		b.WriteString("\n")
	}
	return strings.TrimRight(b.String(), "\n")
}

func bridgeLinesAround(evts []state.BridgeEvent, width, height, cursor int) string {
	if len(evts) == 0 {
		return ui.Muted("  (no events yet)")
	}
	start := cursor - height/2
	if start < 0 {
		start = 0
	}
	end := start + height
	if end > len(evts) {
		end = len(evts)
		start = end - height
		if start < 0 {
			start = 0
		}
	}
	var b strings.Builder
	for i := start; i < end; i++ {
		e := evts[i]
		line := plainBridgeEventLine(e, width)
		if i == cursor {
			b.WriteString(ui.Selected(padRight(line, width)))
		} else {
			b.WriteString(renderBridgeEventLine(e, width))
		}
		b.WriteString("\n")
	}
	return strings.TrimRight(b.String(), "\n")
}

func bridgeEventText(e state.BridgeEvent) (id, kind, summary string) {
	return termtext.Escape(e.EventID), termtext.Escape(e.Kind), termtext.Escape(summarizePayload(e.Payload))
}

func renderBridgeEventLine(e state.BridgeEvent, width int) string {
	if width < 36 {
		return ui.Plain(plainBridgeEventLine(e, width))
	}
	id, kind, summary := bridgeEventText(e)
	tsW, idW, kindW := 12, 8, 20
	payloadW := width - tsW - idW - kindW - 6
	if payloadW < 0 {
		payloadW = 0
	}
	var b strings.Builder
	b.WriteString(ui.Muted(padRight(e.Timestamp.Format("15:04:05.000"), tsW)))
	b.WriteString("  ")
	b.WriteString(ui.Plain(padRight(id, idW)))
	b.WriteString("  ")
	b.WriteString(renderEventKind(kind))
	b.WriteString("  ")
	b.WriteString(ui.Muted(padRight(summary, payloadW)))
	return b.String()
}

func plainBridgeEventLine(e state.BridgeEvent, width int) string {
	id, kind, summary := bridgeEventText(e)
	if width < 36 {
		return truncate(kind+" "+summary, width)
	}
	tsW, idW, kindW := 12, 8, 20
	payloadW := width - tsW - idW - kindW - 6
	if payloadW < 0 {
		payloadW = 0
	}
	line := fmt.Sprintf("%s  %s  %s  %s",
		padRight(e.Timestamp.Format("15:04:05.000"), tsW),
		padRight(id, idW),
		padRight(kind, kindW),
		padRight(summary, payloadW),
	)
	return truncate(line, width)
}

func renderEventKind(k string) string {
	tone := eventKindTone(k)
	return ui.Text(padRight(k, 20), tone)
}

func eventKindTone(k string) ui.Tone {
	switch {
	case strings.HasPrefix(k, "tool."):
		return ui.ToneAccent
	case strings.HasPrefix(k, "agent."):
		return ui.ToneInfo
	case eventKindIsFailure(k):
		return ui.ToneDanger
	case strings.HasPrefix(k, "task."), strings.HasPrefix(k, "bridge."):
		return ui.ToneSuccess
	}
	return ui.ToneText
}

func eventKindIsFailure(k string) bool {
	return strings.HasSuffix(k, ".failed") ||
		strings.HasSuffix(k, ".timeout") ||
		strings.HasSuffix(k, ".crash") ||
		strings.HasSuffix(k, ".error")
}

func summarizePayload(p map[string]any) string {
	if len(p) == 0 {
		return ""
	}
	if line := payloadString(p, "line"); line != "" {
		return line
	}
	return summarizeKeyValues(p)
}

func prettyJSON(p map[string]any, maxWidth int) string {
	if len(p) == 0 {
		return "{}"
	}
	keys := make([]string, 0, len(p))
	for k := range p {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	var b strings.Builder
	b.WriteString("{\n")
	for i, k := range keys {
		if i > 0 {
			b.WriteString(",\n")
		}
		_, _ = fmt.Fprintf(&b, "  %q: %s", k, jsonVal(p[k], maxWidth))
	}
	b.WriteString("\n}")
	return b.String()
}

func jsonVal(v any, maxWidth int) string {
	switch vv := v.(type) {
	case string:
		return fmt.Sprintf("%q", truncate(vv, maxWidth-8))
	case map[string]any:
		return "{" + summarizeKeyValues(vv) + "}"
	default:
		return fmt.Sprintf("%v", v)
	}
}

func summarizeKeyValues(p map[string]any) string {
	priority := []string{
		"error", "result", "reason", "status", "state", "cmd", "tool",
		"route", "model", "sandbox", "vm", "role", "host", "ports",
	}
	seen := make(map[string]struct{}, len(p))
	parts := make([]string, 0, len(p))
	for _, key := range priority {
		if value, ok := p[key]; ok {
			parts = append(parts, fmt.Sprintf("%s=%s", key, payloadValue(value)))
			seen[key] = struct{}{}
		}
	}
	keys := make([]string, 0, len(p))
	for key := range p {
		if key == "line" {
			continue
		}
		if _, ok := seen[key]; ok {
			continue
		}
		keys = append(keys, key)
	}
	sort.Strings(keys)
	for _, key := range keys {
		parts = append(parts, fmt.Sprintf("%s=%s", key, payloadValue(p[key])))
	}
	return strings.Join(parts, " ")
}

func payloadString(p map[string]any, key string) string {
	value, ok := p[key]
	if !ok {
		return ""
	}
	text := strings.TrimSpace(fmt.Sprint(value))
	return strings.Join(strings.Fields(text), " ")
}

func payloadValue(value any) string {
	switch v := value.(type) {
	case map[string]any:
		return "{" + summarizeKeyValues(v) + "}"
	case []string:
		return strings.Join(v, ",")
	case []any:
		parts := make([]string, 0, len(v))
		for _, item := range v {
			parts = append(parts, payloadValue(item))
		}
		return strings.Join(parts, ",")
	default:
		return strings.Join(strings.Fields(fmt.Sprint(value)), " ")
	}
}

func ageSince(t, now time.Time) string {
	d := now.Sub(t)
	if d < time.Minute {
		return fmt.Sprintf("%02d:%02d", int(d.Seconds())/60, int(d.Seconds())%60)
	}
	if d < time.Hour {
		return fmt.Sprintf("%02d:%02d", int(d.Minutes()), int(d.Seconds())%60)
	}
	return fmt.Sprintf("%dh", int(d.Hours()))
}

func durationStr(t state.Task) string {
	if t.DurationMS <= 0 {
		return "-"
	}
	if t.DurationMS < 10000 {
		return fmt.Sprintf("%dms", t.DurationMS)
	}
	return fmt.Sprintf("%.1fs", float64(t.DurationMS)/1000)
}

func exitStr(t state.Task) string {
	if t.EndedAt == nil {
		return "-"
	}
	return fmt.Sprintf("%d", t.ExitCode)
}

// taskPhaseLabels is the single ordered pipeline shown in both the simple-mode
// readiness bar and the task session banner.
var taskPhaseLabels = []string{"init", "preflight", "executing", "completed"}

// displayPhase folds a raw bridge/task phase (which may be "starting",
// "planning", "inference", "terminal", etc.) into one of taskPhaseLabels.
func displayPhase(phase string) string {
	switch strings.ToLower(strings.TrimSpace(phase)) {
	case "", "init":
		return "init"
	case "preflight", "starting":
		return "preflight"
	case "terminal", "completed", "done":
		return "completed"
	default:
		return "executing"
	}
}

func phaseOrder(p string) int {
	switch displayPhase(p) {
	case "init":
		return 0
	case "preflight":
		return 1
	case "executing":
		return 2
	case "completed":
		return 3
	}
	return -1
}

func padRight(s string, w int) string {
	s = truncate(singleLine(s), w)
	if ui.Width(s) >= w {
		return s
	}
	return s + strings.Repeat(" ", w-ui.Width(s))
}

func truncate(s string, w int) string {
	s = singleLine(s)
	if w <= 0 {
		return ""
	}
	if ui.Width(s) <= w {
		return s
	}
	if w <= 1 {
		return "…"
	}
	var b strings.Builder
	for _, r := range s {
		next := b.String() + string(r) + "…"
		if ui.Width(next) > w {
			break
		}
		b.WriteRune(r)
	}
	if b.Len() == 0 {
		return "…"
	}
	return b.String() + "…"
}

func singleLine(s string) string {
	return strings.Join(strings.Fields(strings.ReplaceAll(s, "\r", " ")), " ")
}

func max(a, b int) int {
	if a > b {
		return a
	}
	return b
}

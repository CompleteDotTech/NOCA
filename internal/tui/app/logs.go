// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

// Package logs renders the Logs tab: streaming tail viewer with source/level
// filters, search, and a follow-toggle.
package app

import (
	"encoding/json"
	"fmt"
	"sort"
	"strings"

	"github.com/charmbracelet/bubbles/textinput"
	"github.com/charmbracelet/bubbles/viewport"
	tea "github.com/charmbracelet/bubbletea"

	"github.com/NVIDIA/NOCA/internal/termtext"
	"github.com/NVIDIA/NOCA/internal/tui/state"
	"github.com/NVIDIA/NOCA/internal/tui/ui"
)

// Model is the Logs tab.
type logsScreen struct {
	snap       state.Snapshot
	vp         viewport.Model
	search     textinput.Model
	searchOpen bool
	source     state.LogSource
	level      state.LogLevel
	follow     bool
	json       bool
	width      int
	height     int
}

// New constructs a fresh Logs tab.
func newLogsScreen() logsScreen {
	ti := ui.NewTextInput("search…", "/ ")
	vp := viewport.New(1, 1)
	vp.SetHorizontalStep(8)
	return logsScreen{
		search: ti,
		vp:     vp,
		follow: true,
	}
}

// Init is a no-op.
func (m logsScreen) Init() tea.Cmd { return nil }

// CapturesGlobalKeys reports whether key input belongs to this tab before
// global app shortcuts such as 1-6 tab switching.
func (m logsScreen) CapturesGlobalKeys() bool { return m.searchOpen }

// Title for the tab strip.
func (m logsScreen) Title() string { return "Logs" }

// ShortHelp returns footer hints.
func (m logsScreen) ShortHelp() []ui.KeyHint {
	return []ui.KeyHint{
		ui.Hint("/", "search"),
		ui.Hint("f", "follow"), ui.Hint("s", "source"), ui.Hint("l", "level"),
		ui.Hint("c", "clear"), ui.Hint("j", "json"),
	}
}

// SetSnapshot pushes a fresh snapshot.
func (m *logsScreen) SetSnapshot(s state.Snapshot) {
	m.snap = s
	m.rebuild()
	if m.follow {
		m.vp.GotoBottom()
	}
}

// IngestLogLine appends a new line and (if follow is on) auto-scrolls.
func (m *logsScreen) IngestLogLine(l state.LogLine) {
	m.snap.Logs = appendLogTail(m.snap.Logs, l)
	m.rebuild()
	if m.follow {
		m.vp.GotoBottom()
	}
}

// Update handles key events.
func (m logsScreen) Update(msg tea.Msg) (logsScreen, tea.Cmd) {
	switch msg := msg.(type) {
	case tea.WindowSizeMsg:
		m.width = msg.Width
		m.height = msg.Height
	case tea.KeyMsg:
		if m.searchOpen {
			switch msg.String() {
			case "enter", "esc":
				m.searchOpen = false
				m.search.Blur()
				m.rebuild()
				return m, nil
			}
			var cmd tea.Cmd
			m.search, cmd = m.search.Update(msg)
			m.rebuild()
			return m, cmd
		}
		switch msg.String() {
		case "/":
			m.searchOpen = true
			m.search.Focus()
			return m, textinput.Blink
		case "pgup":
			m.vp.HalfPageUp()
			m.follow = m.vp.AtBottom()
			return m, nil
		case "pgdown":
			m.vp.HalfPageDown()
			m.follow = m.vp.AtBottom()
			return m, nil
		case "home":
			m.vp.GotoTop()
			m.follow = false
			return m, nil
		case "end":
			m.vp.GotoBottom()
			m.follow = true
			return m, nil
		case "shift+left":
			m.vp.ScrollLeft(8)
			return m, nil
		case "shift+right":
			m.vp.ScrollRight(8)
			return m, nil
		case "f":
			m.follow = !m.follow
			if m.follow {
				m.vp.GotoBottom()
			}
		case "s":
			m.source = nextSource(m.source)
			m.rebuild()
		case "l":
			m.level = nextLevel(m.level)
			m.rebuild()
		case "c":
			m.vp.SetContent("")
		case "j":
			m.json = !m.json
			m.rebuild()
		}
	}
	var cmd tea.Cmd
	m.vp, cmd = m.vp.Update(msg)
	return m, cmd
}

func (m *logsScreen) Resize(width, bodyHeight int) {
	m.width = width
	m.height = bodyHeight
	m.vp.Width = maxInt(1, width-4)
	m.vp.Height = maxInt(1, bodyHeight-6)
	m.vp.SetHorizontalStep(8)
	m.rebuild()
	if m.follow {
		m.vp.GotoBottom()
	}
}

// View renders the tab.
func (m logsScreen) View(width, bodyHeight int) string {
	m.vp.Width = maxInt(1, width-4)
	m.vp.Height = maxInt(1, bodyHeight-6)
	m.vp.SetHorizontalStep(8)
	m.rebuild()
	if m.follow {
		m.vp.GotoBottom()
	}

	var b strings.Builder
	b.WriteString(m.filterBar())
	b.WriteString("\n")
	if m.searchOpen {
		b.WriteString(ui.TextInputView(m.search))
		b.WriteString("\n")
	} else if m.search.Value() != "" {
		b.WriteString(ui.Muted("search: " + m.search.Value()))
		b.WriteString("\n")
	}
	b.WriteString(ui.ViewportView(m.vp))
	return ui.Panel{Title: "Logs", Body: b.String(), Width: width, Height: bodyHeight, Focused: true}.View()
}

func (m logsScreen) filterBar() string {
	src := "all"
	if m.source != "" {
		src = string(m.source)
	}
	lvl := "all"
	if m.level != "" {
		lvl = string(m.level)
	}
	follow := ui.StatusMuted("●off")
	if m.follow {
		follow = ui.Success("●on")
	}
	return ui.Muted(fmt.Sprintf("source:[%s] level:[%s] follow:%s lines:%d",
		src, lvl, follow, len(m.snap.Logs)))
}

func (m *logsScreen) rebuild() {
	matched := m.filterLines()
	sort.SliceStable(matched, func(i, j int) bool { return matched[i].Time.Before(matched[j].Time) })
	if len(matched) > 1000 {
		matched = matched[len(matched)-1000:]
	}
	var b strings.Builder
	for _, l := range matched {
		b.WriteString(formatLine(l, m.json))
		b.WriteString("\n")
	}
	m.vp.SetContent(strings.TrimRight(b.String(), "\n"))
}

func (m logsScreen) filterLines() []state.LogLine {
	out := make([]state.LogLine, 0, len(m.snap.Logs))
	q := strings.ToLower(m.search.Value())
	for _, l := range m.snap.Logs {
		if m.source != "" && l.Source != m.source {
			continue
		}
		if m.level != "" && !levelMatches(l.Level, m.level) {
			continue
		}
		if q != "" && !strings.Contains(strings.ToLower(l.Msg+" "+string(l.Source)+" "+string(l.Level)+" "+l.RunID), q) {
			continue
		}
		out = append(out, l)
	}
	return out
}

func formatLine(l state.LogLine, asJSON bool) string {
	tone := ui.ToneInfo
	switch l.Level {
	case state.LogDebug:
		tone = ui.ToneStatusMuted
	case state.LogInfo:
		tone = ui.ToneInfo
	case state.LogWarn:
		tone = ui.ToneWarning
	case state.LogError:
		tone = ui.ToneDanger
	}
	ts := ui.Muted(l.Time.Format("15:04:05.000"))
	src := ui.Accent(fmt.Sprintf("%-12s", termtext.Escape(string(l.Source))))
	lvlTxt := ui.Text(fmt.Sprintf("%-5s", termtext.Escape(strings.ToUpper(string(l.Level)))), tone)

	if asJSON {
		pairs := []string{jsonPair("t", l.Time.Format("15:04:05.000")), jsonPair("lvl", string(l.Level)), jsonPair("src", string(l.Source)), jsonPair("msg", l.Msg)}
		if l.RunID != "" {
			pairs = append(pairs, jsonPair("run", l.RunID))
		}
		for _, k := range sortedLogFieldKeys(l.Fields, false) {
			pairs = append(pairs, jsonPair(k, l.Fields[k]))
		}
		return ui.Plain(termtext.Escape("{" + strings.Join(pairs, ",") + "}"))
	}

	return ts + "  " + lvlTxt + "  " + src + "  " + ui.Plain(termtext.Escape(l.Msg)+ui.Muted(formatLogFields(l)))
}

func jsonPair(key, value string) string {
	k, _ := json.Marshal(key)
	v, _ := json.Marshal(value)
	return string(k) + ":" + string(v)
}

func sortedLogFieldKeys(fields map[string]string, skipRun bool) []string {
	keys := make([]string, 0, len(fields))
	for k := range fields {
		if skipRun && k == "run" {
			continue
		}
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}

func nextSource(s state.LogSource) state.LogSource {
	order := []state.LogSource{"", state.SourceCLI, state.SourceBridge, state.SourceSandboxMgr, state.SourceSSH, state.SourceInference}
	for i, o := range order {
		if o == s {
			return order[(i+1)%len(order)]
		}
	}
	return ""
}

func nextLevel(l state.LogLevel) state.LogLevel {
	order := []state.LogLevel{"", state.LogDebug, state.LogInfo, state.LogWarn, state.LogError}
	for i, o := range order {
		if o == l {
			return order[(i+1)%len(order)]
		}
	}
	return ""
}

// levelMatches returns true if line level is >= filter level.
func levelMatches(line, filter state.LogLevel) bool {
	rank := map[state.LogLevel]int{
		state.LogDebug: 0, state.LogInfo: 1, state.LogWarn: 2, state.LogError: 3,
	}
	return rank[line] >= rank[filter]
}

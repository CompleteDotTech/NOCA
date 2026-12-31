// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package app

import (
	"fmt"
	"sort"
	"strings"
	"time"

	"github.com/charmbracelet/bubbles/key"
	"github.com/charmbracelet/bubbles/viewport"
	tea "github.com/charmbracelet/bubbletea"
	"github.com/charmbracelet/x/ansi"

	"github.com/NVIDIA/NOCA/internal/buildinfo"
	"github.com/NVIDIA/NOCA/internal/termtext"
	"github.com/NVIDIA/NOCA/internal/tui/state"
	"github.com/NVIDIA/NOCA/internal/tui/ui"
)

const setupCanceledMessage = "setup canceled"

// SnapshotMsg carries a fresh runtime Snapshot to every screen.
type SnapshotMsg state.Snapshot

// BridgeEventMsg carries a single bridge event for a given run.
type BridgeEventMsg struct {
	RunID string
	Event state.BridgeEvent
}

// LogLineMsg carries a single new log line.
type LogLineMsg state.LogLine

// TickMsg is emitted on the app's own animation timer.
type TickMsg time.Time

// TabSwitchMsg instructs the app to switch to a tab by index.
type TabSwitchMsg int

// ShowToastMsg displays a short message in the footer.
type ShowToastMsg string

// GlobalKeys is the app-level keymap.
type GlobalKeys struct {
	Quit      key.Binding
	Help      key.Binding
	Palette   key.Binding
	Escape    key.Binding
	TabNext   key.Binding
	TabPrev   key.Binding
	Tab1      key.Binding
	Tab2      key.Binding
	Tab3      key.Binding
	Tab4      key.Binding
	Tab5      key.Binding
	Tab6      key.Binding
	FocusFind key.Binding
}

// NewGlobalKeys returns the default keymap.
func NewGlobalKeys() GlobalKeys {
	return GlobalKeys{
		Quit:      key.NewBinding(key.WithKeys("q", "ctrl+c"), key.WithHelp("q", "quit")),
		Help:      key.NewBinding(key.WithKeys("?"), key.WithHelp("?", "help")),
		Palette:   key.NewBinding(key.WithKeys("ctrl+k"), key.WithHelp("⌃K", "palette")),
		Escape:    key.NewBinding(key.WithKeys("esc"), key.WithHelp("Esc", "back")),
		TabNext:   key.NewBinding(key.WithKeys("tab")),
		TabPrev:   key.NewBinding(key.WithKeys("shift+tab")),
		Tab1:      key.NewBinding(key.WithKeys("1")),
		Tab2:      key.NewBinding(key.WithKeys("2")),
		Tab3:      key.NewBinding(key.WithKeys("3")),
		Tab4:      key.NewBinding(key.WithKeys("4")),
		Tab5:      key.NewBinding(key.WithKeys("5")),
		Tab6:      key.NewBinding(key.WithKeys("6")),
		FocusFind: key.NewBinding(key.WithKeys("/"), key.WithHelp("/", "filter")),
	}
}

// Model is the root bubbletea model: chrome + six tabs + overlays.
type Model struct {
	runtime *state.Runtime
	width   int
	height  int
	snapCh  <-chan state.Snapshot
	logCh   <-chan state.LogLine

	simpleMode      bool
	active          int
	simpleRow       int
	simpleFocus     simpleSection
	simplePath      []string
	activeTargetSbx string
	activeTargetVM  string
	simpleProg      ui.Progress
	simpleLogVP     viewport.Model
	simpleLogFollow bool
	simpleLogReady  bool

	palette           ui.Palette
	help              ui.Help
	header            ui.Header
	footer            ui.Footer
	snap              state.Snapshot
	toast             string
	toastTS           time.Time
	logScroll         int
	logHScroll        int
	simpleAnimFrame   int
	setupRunAll       bool
	setupWaitStageID  string
	setupWaitAction   string
	setupWaitFrames   int
	simpleStopConfirm string
	commandID         string
	commandForm       ui.Form

	// Mode-agnostic router setup wizard host. Currently only simple mode opens
	// it (via the routerSetupWizardCmdID sentinel); the inference tab keeps its
	// own host.
	wizard    ui.Wizard
	hasWizard bool

	tasks     tasksScreen
	sandboxes sandboxesScreen
	byovm     vmsScreen
	inference inferenceScreen
	logs      logsScreen
	settings  settingsScreen

	bridgeSubs map[string]bool
	keys       GlobalKeys
}

// New constructs the root model using runtime for state and operator actions.
func New(runtime *state.Runtime) Model {
	var settingsRT taskPollIntervalSetter
	if runtime != nil {
		settingsRT = runtime
	}
	m := Model{
		runtime:         runtime,
		palette:         ui.NewPalette(commandPaletteEntries()),
		header:          ui.NewHeader(nil),
		simpleMode:      true,
		simpleProg:      ui.NewProgress(),
		simpleLogFollow: true,
		tasks:           newTasksScreen(runtime),
		sandboxes:       newSandboxesScreen(runtime),
		byovm:           newVMsScreen(runtime),
		inference:       newInferenceScreen(runtime),
		logs:            newLogsScreen(),
		settings:        newSettingsScreen(settingsRT),
		bridgeSubs:      map[string]bool{},
		keys:            NewGlobalKeys(),
	}
	if runtime != nil {
		m.snapCh = runtime.Subscribe()
		m.logCh = runtime.Logs()
	}
	return m
}

// Init returns the initial tea.Cmds: snapshot/log subscriptions + animation tick.
func (m Model) Init() tea.Cmd {
	return tea.Batch(
		waitForSnapshot(m.snapCh),
		waitForLog(m.logCh),
		tickCmd(),
	)
}

// Update is the main message router.
func (m Model) Update(msg tea.Msg) (tea.Model, tea.Cmd) {
	if ui.IsProgressMsg(msg) {
		var cmd tea.Cmd
		m.simpleProg, cmd = m.simpleProg.Update(msg)
		return m, cmd
	}
	switch msg := msg.(type) {
	case tea.WindowSizeMsg:
		m = m.updateWindowSize(msg)
	case TickMsg:
		return m.updateTick()
	case SnapshotMsg:
		return m.updateSnapshot(msg)
	case LogLineMsg:
		return m.updateLogLine(msg)
	case BridgeEventMsg:
		return m.updateBridgeEvent(msg)
	case RequestBridgeStreamMsg:
		return m.requestBridgeStream(msg)
	case TabSwitchMsg:
		m.active = int(msg)
		return m, nil
	case ShowToastMsg:
		m.toast = string(msg)
		m.toastTS = time.Now()
		return m, nil
	case tea.KeyMsg:
		return m.updateKey(msg)
	}
	return m.routeToTab(msg)
}

func (m Model) updateWindowSize(msg tea.WindowSizeMsg) Model {
	m.width = msg.Width
	m.height = msg.Height
	m.resizeSimpleLogVP()
	m.resizeAdvancedLogsVP()
	m.clampLogHScroll()
	m.refreshSimpleLogContent()
	return m
}

func (m Model) updateTick() (tea.Model, tea.Cmd) {
	m.simpleAnimFrame++
	if m.setupRunAll && m.setupWaitStageID != "" && !m.hasWizard && m.commandID == "" {
		m.setupWaitFrames++
		if m.setupWaitFrames > setupWaitTimeoutFrames && !m.setupStageDone(m.setupWaitStageID) {
			m = m.stopSetupRunAll("setup timed out waiting for " + m.setupStageLabel(m.setupWaitStageID))
		}
	}
	return m, tickCmd()
}

func (m Model) updateSnapshot(msg SnapshotMsg) (tea.Model, tea.Cmd) {
	m.snap = state.Snapshot(msg)
	m.tasks.SetSnapshot(m.snap)
	m.sandboxes.SetSnapshot(m.snap)
	m.byovm.SetSnapshot(m.snap)
	m.inference.SetSnapshot(m.snap)
	m.logs.SetSnapshot(m.snap)
	m.settings.SetSnapshot(m.snap)
	m.normalizeActiveTarget()
	m.clampLogScroll()
	m.refreshSimpleLogContent()
	progressCmd := m.setSimpleProgressTarget()
	var setupCmd tea.Cmd
	if m.setupRunAll {
		m, setupCmd = m.advanceSetup()
	}
	if m.simpleStopConfirm != "" && !m.simpleRunActive(m.simpleStopConfirm) {
		m.simpleStopConfirm = ""
	}
	return m, tea.Batch(waitForSnapshot(m.snapCh), progressCmd, setupCmd)
}

func (m Model) updateLogLine(msg LogLineMsg) (tea.Model, tea.Cmd) {
	line := state.LogLine(msg)
	m.snap.Logs = appendLogTail(m.snap.Logs, line)
	m.inference.SetSnapshot(m.snap)
	m.logs.IngestLogLine(line)
	m.clampLogScroll()
	m.refreshSimpleLogContent()
	return m, waitForLog(m.logCh)
}

func (m Model) updateBridgeEvent(msg BridgeEventMsg) (tea.Model, tea.Cmd) {
	m.tasks.IngestBridgeEvent(msg.Event)
	if toast := taskFailureToast(msg.Event); toast != "" {
		m.toast = toast
		m.toastTS = time.Now()
	}
	return m, waitForBridge(m.runtime, msg.RunID)
}

func (m Model) requestBridgeStream(msg RequestBridgeStreamMsg) (tea.Model, tea.Cmd) {
	if m.bridgeSubs[msg.RunID] {
		return m, nil
	}
	m.bridgeSubs[msg.RunID] = true
	return m, waitForBridge(m.runtime, msg.RunID)
}

func (m Model) updateKey(msg tea.KeyMsg) (tea.Model, tea.Cmd) {
	if msg.String() == "ctrl+c" {
		return m, tea.Quit
	}
	if model, cmd, handled := m.handleBlockingKey(msg); handled {
		return model, cmd
	}
	if m.currentTabCapturesGlobalKeys() {
		return m.routeToTab(msg)
	}
	if m.handleLowerLogPaneKey(msg) {
		return m, nil
	}
	if model, cmd, handled := m.handleGlobalKey(msg); handled {
		return model, cmd
	}
	return m.handleModeKey(msg)
}

func (m Model) handleBlockingKey(msg tea.KeyMsg) (tea.Model, tea.Cmd, bool) {
	if m.hasWizard {
		model, cmd := m.updateRootWizard(msg)
		return model, cmd, true
	}
	if m.commandID != "" {
		model, cmd := m.updateCommandForm(msg)
		return model, cmd, true
	}
	if m.palette.IsOpen() {
		model, cmd := m.updatePalette(msg)
		return model, cmd, true
	}
	if m.help.IsOpen() {
		if msg.String() == "esc" || msg.String() == "?" {
			m.help.Close()
		}
		return m, nil, true
	}
	if m.simpleMode && m.simpleStopConfirm != "" {
		model, cmd := m.handleSimpleStopConfirmKey(msg)
		return model, cmd, true
	}
	return m, nil, false
}

func (m Model) updateCommandForm(msg tea.KeyMsg) (tea.Model, tea.Cmd) {
	form, cmd := m.commandForm.Update(msg)
	m.commandForm = form
	if m.commandForm.Submitted() {
		return m.submitCommandForm(m.commandForm.Values())
	}
	if m.commandForm.Canceled() {
		m.commandID = ""
		if m.setupRunAll {
			m = m.stopSetupRunAll(setupCanceledMessage)
		}
		return m, nil
	}
	return m, cmd
}

func (m Model) updatePalette(msg tea.KeyMsg) (tea.Model, tea.Cmd) {
	palette, cmd := m.palette.Update(msg)
	m.palette = palette
	if picked := m.palette.Picked(); picked != nil {
		return m.dispatchPaletteCmd(*picked)
	}
	return m, cmd
}

func (m Model) handleGlobalKey(msg tea.KeyMsg) (tea.Model, tea.Cmd, bool) {
	switch {
	case keyMatches(msg, m.keys.Quit):
		return m, tea.Quit, true
	case keyMatches(msg, m.keys.Help):
		m.help.Open()
		return m, nil, true
	case keyMatches(msg, m.keys.Palette):
		m.palette = ui.NewPalette(m.commandPaletteEntriesForMode())
		m.palette.Open()
		return m, nil, true
	case msg.String() == "m":
		m.simpleMode = !m.simpleMode
		m.resizeAdvancedLogsVP()
		return m, nil, true
	default:
		return m, nil, false
	}
}

func (m Model) handleModeKey(msg tea.KeyMsg) (tea.Model, tea.Cmd) {
	if m.simpleMode {
		if m.handleSimpleLogScrollKey(msg) {
			return m, nil
		}
		if model, cmd, handled := m.handleSimpleKey(msg); handled {
			return model, cmd
		}
		return m, nil
	}
	if model, cmd, handled := m.handleAdvancedNavigationKey(msg); handled {
		return model, cmd
	}
	return m.routeToTab(msg)
}

// updateRootWizard drives the mode-agnostic router setup wizard while it is
// open, mirroring the inference tab's wizard host.
func (m Model) updateRootWizard(msg tea.Msg) (tea.Model, tea.Cmd) {
	upd, cmd := m.wizard.Update(msg)
	m.wizard = upd
	if m.wizard.Canceled() {
		m.hasWizard = false
		if m.setupRunAll {
			m = m.stopSetupRunAll(setupCanceledMessage)
			return m, cmd
		}
		m.toast = setupCanceledMessage
		m.toastTS = time.Now()
		return m, cmd
	}
	if m.wizard.Completed() {
		m.hasWizard = false
		m.toast = submitRouterSetupWizard(m.runtime, m.wizard.Values())
		m.toastTS = time.Now()
		return m, cmd
	}
	return m, cmd
}

func (m Model) currentTabCapturesGlobalKeys() bool {
	if m.simpleMode {
		return false
	}
	switch m.active {
	case 0:
		return m.tasks.CapturesGlobalKeys()
	case 1:
		return m.sandboxes.CapturesGlobalKeys()
	case 2:
		return m.byovm.CapturesGlobalKeys()
	case 3:
		return m.inference.CapturesGlobalKeys()
	case 4:
		return m.logs.CapturesGlobalKeys()
	default:
		return false
	}
}

func (m Model) routeToTab(msg tea.Msg) (tea.Model, tea.Cmd) {
	var cmd tea.Cmd
	switch m.active {
	case 0:
		m.tasks, cmd = m.tasks.Update(msg)
	case 1:
		m.sandboxes, cmd = m.sandboxes.Update(msg)
	case 2:
		m.byovm, cmd = m.byovm.Update(msg)
	case 3:
		m.inference, cmd = m.inference.Update(msg)
	case 4:
		m.logs, cmd = m.logs.Update(msg)
	case 5:
		m.settings, cmd = m.settings.Update(msg)
		if id := m.settings.ConsumeCommand(); id != "" {
			model, commandCmd := m.dispatchCatalogCommand(id)
			return model, tea.Batch(cmd, commandCmd)
		}
	}
	return m, cmd
}

func (m Model) handleAdvancedNavigationKey(msg tea.KeyMsg) (tea.Model, tea.Cmd, bool) {
	switch {
	case keyMatches(msg, m.keys.Tab1):
		m.switchAdvancedTab(0)
		return m, nil, true
	case keyMatches(msg, m.keys.Tab2):
		m.switchAdvancedTab(1)
		return m, nil, true
	case keyMatches(msg, m.keys.Tab3):
		m.switchAdvancedTab(2)
		return m, nil, true
	case keyMatches(msg, m.keys.Tab4):
		m.switchAdvancedTab(3)
		return m, nil, true
	case keyMatches(msg, m.keys.Tab5):
		m.switchAdvancedTab(4)
		return m, nil, true
	case keyMatches(msg, m.keys.Tab6):
		m.switchAdvancedTab(5)
		return m, nil, true
	case keyMatches(msg, m.keys.TabNext):
		if m.currentTabUsesLocalTabNavigation() {
			model, cmd := m.routeToTab(msg)
			return model, cmd, true
		}
		m.switchAdvancedTab(m.active + 1)
		return m, nil, true
	case keyMatches(msg, m.keys.TabPrev):
		if m.currentTabUsesLocalTabNavigation() {
			model, cmd := m.routeToTab(msg)
			return model, cmd, true
		}
		m.switchAdvancedTab(m.active - 1)
		return m, nil, true
	default:
		return m, nil, false
	}
}

func (m *Model) switchAdvancedTab(idx int) {
	m.active = (idx + 6) % 6
	if m.active == 4 {
		m.resizeAdvancedLogsVP()
	}
}

// View composes chrome + active tab + overlays.
func (m Model) View() string {
	if m.width < 10 || m.height < 10 {
		return ""
	}
	m.prepareViewChrome()
	header := ui.RenderHeader(m.header, m.width)
	footer := ui.RenderFooter(m.footer, m.width)
	bodyH := m.bodyHeight()
	lowerLogH := m.lowerLogPaneHeight(bodyH)
	body := m.renderActive(m.width, bodyH-lowerLogH)
	if lowerLogH > 0 {
		body = ui.Stack(body, m.renderLowerLogPane(m.width, lowerLogH))
	}
	main := ui.Stack(header, body, footer)
	card := m.viewOverlayCard()
	if card != "" {
		return ui.Fit(ui.Modal{Base: main, Card: card, Width: m.width, Height: m.height}.View(), m.width, m.height)
	}
	return ui.Fit(main, m.width, m.height)
}

func (m *Model) prepareViewChrome() {
	if m.simpleMode {
		m.header.Tabs = nil
		m.header.Active = 0
	} else {
		m.header.Tabs = []string{"Tasks", "Sandboxes", "VMs", "Inference", "Logs", "Settings"}
		m.header.Active = m.active
	}
	m.header.Context = ui.HeaderContext{
		Version:     orDefault(m.snap.Build, buildinfo.Version),
		Router:      m.headerRouterStatus(),
		Gateway:     orDefault(m.headerGatewayLabel(), "local gateway"),
		Sandbox:     orDefault(m.snap.DefaultSbx, "-"),
		Target:      m.headerTargetLabel(),
		VMLink:      defaultSandboxVMLinkStatus(m.snap),
		ActiveTasks: m.snap.ActiveTasks,
		Queued:      m.snap.Queued,
	}
	m.footer.Brand = ""
	m.footer.Bindings = m.currentShortHelp()
	m.footer.LeftSuffix = ""
	m.footer.Context = ""
	m.footer.Status = orDefaultTime(m.snap.Now).Format("15:04:05Z")
	if !m.simpleMode && m.active == 3 {
		if status := m.inference.StatusLine(inferenceStatusWidth(m.width)); status != "" {
			m.footer.Status = status + "  " + m.footer.Status
		}
	}
	if time.Since(m.toastTS) < 4*time.Second && m.toast != "" {
		m.footer.Status = ui.Accent("» "+m.toast) + "  " + m.footer.Status
	} else if status := latestErrorFooterStatus(m.snap.Logs, m.width, !m.simpleMode); status != "" {
		m.footer.Status = ui.Danger(status) + "  " + m.footer.Status
	}
}

func (m Model) viewOverlayCard() string {
	card := m.activeTabOverlay()
	if m.commandID != "" {
		card = m.commandFormCard()
	}
	if m.hasWizard {
		card = ui.NewModalWizard(m.wizard).Card()
	}
	if palette := ui.PaletteCard(m.palette); palette != "" {
		card = palette
	}
	if help := ui.HelpCard(m.help); help != "" {
		card = help
	}
	return card
}

func (m Model) activeTabOverlay() string {
	if m.simpleMode {
		return ""
	}
	switch m.active {
	case 0:
		return m.tasks.Overlay()
	case 1:
		return m.sandboxes.Overlay()
	case 2:
		return m.byovm.Overlay()
	case 3:
		return m.inference.Overlay()
	}
	return ""
}

func latestErrorFooterStatus(logs []state.LogLine, width int, showLogsShortcut bool) string {
	for i := len(logs) - 1; i >= 0; i-- {
		line := logs[i]
		if line.Level != state.LogError {
			continue
		}
		msg := strings.TrimSpace(line.Msg)
		if msg == "" {
			continue
		}
		status := "Error: " + termtext.Escape(msg)
		if showLogsShortcut {
			status += " · 5 Logs"
		}
		return ui.FitText(status, max(24, width/2))
	}
	return ""
}

func (m Model) renderActive(width, h int) string {
	if m.simpleMode {
		return m.renderSimple(width, h)
	}
	switch m.active {
	case 0:
		return m.tasks.View(width, h)
	case 1:
		return m.sandboxes.View(width, h)
	case 2:
		return m.byovm.View(width, h)
	case 3:
		return m.inference.View(width, h)
	case 4:
		return m.logs.View(width, h)
	case 5:
		return m.settings.View(width, h)
	}
	return ""
}

func (m Model) currentShortHelp() []ui.KeyHint {
	var hints []ui.KeyHint
	if m.simpleMode {
		hints = m.simpleShortHelp()
	} else {
		switch m.active {
		case 0:
			hints = m.tasks.ShortHelp()
		case 1:
			hints = m.sandboxes.ShortHelp()
		case 2:
			hints = m.byovm.ShortHelp()
		case 3:
			hints = m.inference.ShortHelp()
		case 4:
			hints = m.logs.ShortHelp()
		case 5:
			hints = m.settings.ShortHelp()
		}
	}
	out := append([]ui.KeyHint{}, hints...)
	globalsActive := !m.currentTabCapturesGlobalKeys() && m.commandID == "" && !m.hasWizard
	if globalsActive {
		if m.simpleMode {
			out = append(out, ui.Hint("m", "advanced"))
		} else {
			out = append(out, ui.Hint("m", "simple"))
		}
		out = append(out, ui.Hint("q", "quit"))
	}
	return out
}

func (m Model) currentTabUsesLocalTabNavigation() bool {
	if m.simpleMode {
		return false
	}
	switch m.active {
	case 1:
		return m.sandboxes.UsesLocalTabNavigation()
	case 3:
		return m.inference.UsesLocalTabNavigation()
	default:
		return false
	}
}

func inferenceStatusWidth(width int) int {
	statusWidth := width / 2
	if statusWidth < 28 {
		return 28
	}
	return statusWidth
}

func (m Model) lowerLogPaneHeight(bodyH int) int {
	if m.simpleMode {
		return 0
	}
	if m.active == 4 || bodyH < 30 {
		return 0
	}
	if bodyH < 38 {
		return 8
	}
	return 11
}

func (m *Model) resizeAdvancedLogsVP() {
	if m.width <= 0 || m.height <= 0 || m.simpleMode {
		return
	}
	bodyH := m.bodyHeight()
	activeH := bodyH - m.lowerLogPaneHeight(bodyH)
	m.logs.Resize(m.width, activeH)
}

func (m *Model) handleLowerLogPaneKey(msg tea.KeyMsg) bool {
	if m.lowerLogPaneHeight(m.bodyHeight()) == 0 {
		return false
	}
	switch msg.String() {
	case "pgup":
		m.logScroll += m.lowerLogPageSize()
		m.clampLogScroll()
		return true
	case "pgdown":
		m.logScroll -= m.lowerLogPageSize()
		if m.logScroll < 0 {
			m.logScroll = 0
		}
		return true
	case "home":
		m.logScroll = m.maxLowerLogScroll()
		return true
	case "end":
		m.logScroll = 0
		return true
	case "shift+left":
		m.logHScroll -= 8
		m.clampLogHScroll()
		return true
	case "shift+right":
		m.logHScroll += 8
		m.clampLogHScroll()
		return true
	default:
		return false
	}
}

func (m Model) lowerLogPageSize() int {
	paneH := m.lowerLogPaneHeight(m.bodyHeight())
	if paneH <= 3 {
		return 1
	}
	return paneH - 3
}

// chromeHeight reports the total rows occupied by the header + footer.
//
// Header rows: 3 in both simple and advanced modes
// (identity + workspace/tabs + separator).
//
// Footer rows: 2 (separator + status line).
func (m Model) chromeHeight() int {
	// Header: identity + workspace + rule (3 rows), plus a tab strip row in
	// advanced mode. Footer: 2 rows.
	headerRows := 3
	if !m.simpleMode {
		headerRows = 4
	}
	return headerRows + 2
}

// bodyHeight is the rows available for the active body content below the
// header and above the footer.
func (m Model) bodyHeight() int {
	return m.height - m.chromeHeight()
}

func (m *Model) clampLogScroll() {
	lines := m.contextLogLines()
	visible := m.lowerLogPageSize()
	if visible <= 0 || len(lines) <= visible {
		m.logScroll = 0
		m.clampLogHScroll()
		return
	}
	maxScroll := m.maxLowerLogScroll()
	if m.logScroll > maxScroll {
		m.logScroll = maxScroll
	}
	if m.logScroll < 0 {
		m.logScroll = 0
	}
	m.clampLogHScroll()
}

func (m Model) maxLowerLogScroll() int {
	lines := m.contextLogLines()
	visible := m.lowerLogPageSize()
	if visible <= 0 || len(lines) <= visible {
		return 0
	}
	return len(lines) - visible
}

const lowerLogContentWidth = 400

func (m *Model) clampLogHScroll() {
	visible := m.lowerLogVisibleWidth()
	maxScroll := lowerLogContentWidth - visible
	if maxScroll < 0 {
		maxScroll = 0
	}
	if m.logHScroll > maxScroll {
		m.logHScroll = maxScroll
	}
	if m.logHScroll < 0 {
		m.logHScroll = 0
	}
}

func (m Model) lowerLogVisibleWidth() int {
	visible := m.width - 6
	if visible < 20 {
		return 20
	}
	return visible
}

func (m Model) renderLowerLogPane(width, height int) string {
	title, lines := m.lowerLogContext()
	contentH := height - 3
	if contentH < 1 {
		contentH = 1
	}
	start := len(lines) - contentH - m.logScroll
	if start < 0 {
		start = 0
	}
	end := start + contentH
	if end > len(lines) {
		end = len(lines)
	}
	var b strings.Builder
	b.WriteString(ui.Muted("PgUp/PgDn scroll · Shift+←/→ horizontal · Home top · End follow"))
	b.WriteString("\n")
	if len(lines) == 0 {
		b.WriteString(ui.Muted("no matching logs yet"))
	} else {
		visibleW := maxInt(1, width-6)
		for _, line := range lines[start:end] {
			rendered := formatLowerLogLine(line, lowerLogContentWidth)
			b.WriteString(ansi.Cut(rendered, m.logHScroll, m.logHScroll+visibleW))
			b.WriteString("\n")
		}
	}
	return ui.Panel{
		Title:  title,
		Body:   strings.TrimRight(b.String(), "\n"),
		Width:  width,
		Height: height,
	}.View()
}

func (m Model) lowerLogContext() (string, []state.LogLine) {
	switch m.active {
	case 0:
		return "Logs · tasks", m.filterLogLines(func(line state.LogLine) bool {
			return line.Source == state.SourceBridge || line.RunID != ""
		})
	case 1:
		id := m.sandboxes.SelectedSandboxID()
		if id == "" {
			return "Logs · sandboxes", m.filterLogLines(func(line state.LogLine) bool {
				return line.Source == state.SourceSandboxMgr
			})
		}
		return "Logs · sandbox " + id, m.filterLogLines(func(line state.LogLine) bool {
			return line.Fields["sbx"] == id
		})
	case 2:
		id := m.byovm.SelectedVMID()
		if id == "" {
			return "Logs · VMs", m.filterLogLines(func(line state.LogLine) bool {
				return line.Source == state.SourceSSH
			})
		}
		return "Logs · VM " + id, m.filterLogLines(func(line state.LogLine) bool {
			return line.Fields["vm"] == id
		})
	case 3:
		route := m.inference.SelectedRouteAlias()
		title := "Logs · inference"
		if route != "" {
			title += " " + route
		}
		lines := m.filterLogLines(func(line state.LogLine) bool {
			return line.Source == state.SourceInference
		})
		lines = append(lines, m.recentRequestLogLines(route)...)
		sort.SliceStable(lines, func(i, j int) bool {
			if lines[i].Time.Equal(lines[j].Time) {
				return lines[i].Msg < lines[j].Msg
			}
			return lines[i].Time.Before(lines[j].Time)
		})
		if len(lines) > 200 {
			lines = lines[len(lines)-200:]
		}
		return title, lines
	case 5:
		return "Logs · CLI/settings", m.filterLogLines(func(line state.LogLine) bool {
			return line.Source == state.SourceCLI
		})
	default:
		return "Logs", m.snap.Logs
	}
}

func (m Model) recentRequestLogLines(route string) []state.LogLine {
	if len(m.snap.Recent) == 0 {
		return nil
	}
	lines := make([]state.LogLine, 0, len(m.snap.Recent))
	for _, req := range m.snap.Recent {
		if route != "" && req.Alias != route {
			continue
		}
		when := req.Time
		if when.IsZero() {
			when = m.snap.Now
		}
		fields := map[string]string{}
		if req.Alias != "" {
			fields["route"] = req.Alias
		}
		if req.Model != "" {
			fields["model"] = compactModelName(req.Model)
		}
		if req.Status != "" {
			fields["status"] = req.Status
		}
		if req.LatMS > 0 {
			fields["latency"] = formatRecentLatency(req.LatMS)
		}
		lines = append(lines, state.LogLine{
			Time:   when,
			Level:  recentRequestLevel(req.Status),
			Source: state.SourceInference,
			Msg:    strings.TrimSpace(req.Method + " " + req.Path),
			Fields: fields,
		})
	}
	return lines
}

func recentRequestLevel(status string) state.LogLevel {
	switch {
	case strings.HasPrefix(status, "5"):
		return state.LogError
	case strings.HasPrefix(status, "4"):
		return state.LogWarn
	default:
		return state.LogInfo
	}
}

func formatRecentLatency(ms int) string {
	if ms >= 1000 {
		return fmt.Sprintf("%.2fs", float64(ms)/1000)
	}
	return fmt.Sprintf("%dms", ms)
}

func compactModelName(model string) string {
	parts := strings.Split(model, "/")
	if len(parts) == 0 {
		return model
	}
	return parts[len(parts)-1]
}

func (m Model) contextLogLines() []state.LogLine {
	_, lines := m.lowerLogContext()
	return lines
}

func (m Model) filterLogLines(match func(state.LogLine) bool) []state.LogLine {
	out := make([]state.LogLine, 0, len(m.snap.Logs))
	for _, line := range m.snap.Logs {
		if match(line) {
			out = append(out, line)
		}
	}
	if len(out) > 200 {
		out = out[len(out)-200:]
	}
	return out
}

func formatLowerLogLine(line state.LogLine, width int) string {
	if width < 20 {
		width = 20
	}
	ts := ui.Muted(line.Time.Format("15:04:05"))
	lvl := formatLowerLogLevel(line.Level)
	source := termtext.Escape(string(line.Source))
	msg := termtext.Escape(line.Msg) + formatLogFields(line)
	plainBudget := width - 2 - len("15:04:05") - 2 - 5 - 2 - ui.Width(source) - 2
	if plainBudget < 12 {
		plainBudget = 12
	}
	return fmt.Sprintf("%s  %s  %s  %s", ts, lvl, ui.Accent(source), ui.Plain(padLogText(msg, plainBudget)))
}

func formatLowerLogLevel(level state.LogLevel) string {
	label := termtext.Escape(strings.ToUpper(string(level)))
	if label == "" {
		label = "INFO"
	}
	label = fmt.Sprintf("%-5s", label)
	switch level {
	case state.LogDebug:
		return ui.StatusMuted(label)
	case state.LogWarn:
		return ui.Warning(label)
	case state.LogError:
		return ui.Danger(label)
	default:
		return ui.Info(label)
	}
}

func formatLogFields(line state.LogLine) string {
	if line.RunID == "" && len(line.Fields) == 0 {
		return ""
	}
	parts := []string{}
	if line.RunID != "" {
		parts = append(parts, "run="+line.RunID)
	}
	for _, key := range sortedLogFieldKeys(line.Fields, true) {
		parts = append(parts, key+"="+line.Fields[key])
	}
	if len(parts) == 0 {
		return ""
	}
	return " " + termtext.Escape(strings.Join(parts, " "))
}

func appendLogTail(lines []state.LogLine, line state.LogLine) []state.LogLine {
	lines = append(lines, line)
	if len(lines) > 1000 {
		return lines[len(lines)-1000:]
	}
	return lines
}

func padLogText(s string, width int) string {
	s = truncateLogText(singleLogLine(s), width)
	if ui.Width(s) >= width {
		return s
	}
	return s + strings.Repeat(" ", width-ui.Width(s))
}

func truncateLogText(s string, width int) string {
	if width <= 0 {
		return ""
	}
	if ui.Width(s) <= width {
		return s
	}
	if width == 1 {
		return "…"
	}
	var b strings.Builder
	for _, r := range s {
		next := b.String() + string(r) + "…"
		if ui.Width(next) > width {
			break
		}
		b.WriteRune(r)
	}
	if b.Len() == 0 {
		return "…"
	}
	return b.String() + "…"
}

func singleLogLine(s string) string {
	return strings.Join(strings.Fields(strings.ReplaceAll(s, "\r", " ")), " ")
}

func (m Model) dispatchPaletteCmd(c ui.PaletteCmd) (tea.Model, tea.Cmd) {
	return m.dispatchCatalogCommand(c.ID)
}

// ---- subscription commands ----

func waitForSnapshot(ch <-chan state.Snapshot) tea.Cmd {
	if ch == nil {
		return nil
	}
	return func() tea.Msg {
		s := <-ch
		return SnapshotMsg(s)
	}
}

func waitForLog(ch <-chan state.LogLine) tea.Cmd {
	if ch == nil {
		return nil
	}
	return func() tea.Msg {
		l := <-ch
		return LogLineMsg(l)
	}
}

func waitForBridge(runtime *state.Runtime, runID string) tea.Cmd {
	return func() tea.Msg {
		ch := runtime.BridgeEvents(runID)
		if ch == nil {
			time.Sleep(200 * time.Millisecond)
			return nil
		}
		evt, ok := <-ch
		if !ok {
			return nil
		}
		return BridgeEventMsg{RunID: runID, Event: evt}
	}
}

func tickCmd() tea.Cmd {
	return tea.Tick(200*time.Millisecond, func(t time.Time) tea.Msg {
		return TickMsg(t)
	})
}

// taskFailureToast surfaces the reason a task ended in failure as a toast. The
// start path shows an optimistic "task start requested" toast, so without this
// a rejected start (e.g. the harness already has an active task on that target)
// would otherwise only land in the log.
func taskFailureToast(evt state.BridgeEvent) string {
	if !evt.Terminal || evt.Kind != "task.failed" {
		return ""
	}
	detail := ""
	if v, ok := evt.Payload["error"]; ok {
		detail = termtext.Escape(strings.TrimSpace(fmt.Sprint(v)))
	}
	if detail == "" {
		return "task failed to start"
	}
	return "task failed: " + ui.FitText(detail, 140)
}

func keyMatches(msg tea.KeyMsg, b interface{ Keys() []string }) bool {
	keys := b.Keys()
	s := msg.String()
	for _, k := range keys {
		if k == s {
			return true
		}
	}
	return false
}

func orDefault(v, def string) string {
	if v == "" {
		return def
	}
	return v
}

func orDefaultTime(t time.Time) time.Time {
	if t.IsZero() {
		return time.Now().UTC()
	}
	return t
}

// headerRouterStatus resolves the router status string for the header chip,
// preferring the lifecycle status and falling back to the router health probe,
// so the header chip and the readiness pill never disagree.
func (m Model) headerRouterStatus() string {
	status := strings.TrimSpace(m.snap.Router)
	if status == "" {
		status = strings.TrimSpace(m.snap.RouterHealth)
	}
	return orDefault(status, "unknown")
}

func (m Model) headerGatewayLabel() string {
	if gateway := strings.TrimSpace(m.snap.Gateway); gateway != "" {
		return gateway
	}
	return strings.TrimSpace(m.snap.Router)
}

// defaultSandboxVMLinkStatus condenses the binding lifecycle of the default
// sandbox into a single display token the header can colour. The chip
// reflects only the currently selected sandbox (snap.DefaultSbx), not the
// global pool of bindings, because that's what an operator about to start a
// task cares about.
func defaultSandboxVMLinkStatus(snap state.Snapshot) string {
	sbxID := strings.TrimSpace(snap.DefaultSbx)
	if sbxID == "" {
		return "-"
	}
	var sbx *state.Sandbox
	for i := range snap.Sandboxes {
		if snap.Sandboxes[i].ID == sbxID {
			sbx = &snap.Sandboxes[i]
			break
		}
	}
	if sbx == nil || len(sbx.BoundVMs) == 0 {
		return "unlinked"
	}
	var active, pending, errored int
	for _, b := range sbx.BoundVMs {
		switch b.Status {
		case state.BindingActive:
			active++
		case state.BindingPending:
			pending++
		case state.BindingError:
			errored++
		}
	}
	switch {
	case active > 0:
		return "linked"
	case pending > 0:
		return "pending"
	case errored > 0:
		return "error"
	default:
		return "unlinked"
	}
}

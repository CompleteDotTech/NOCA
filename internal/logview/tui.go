// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package logview

import (
	"fmt"
	"os"
	"strings"
	"time"
	"unicode"

	tea "github.com/charmbracelet/bubbletea"
	"github.com/charmbracelet/lipgloss"
	"github.com/charmbracelet/x/ansi"
	"github.com/muesli/termenv"

	"github.com/NVIDIA/NOCA/internal/termtext"
)

const (
	allRunsLabel                   = "All runs"
	mutedLightColor                = "#6B7280"
	viewerRefreshInterval          = 10 * time.Second
	viewerRefreshErrorDisplayWidth = 80
)

type viewerRefreshTickMsg struct{}

type viewerRefreshResultMsg struct {
	data Dataset
	err  error
}

// Tab identifies the active log pane.
type Tab int

const (
	TabContainer Tab = iota
	TabExecution
)

type executionFocus int

const (
	executionFocusSidebar executionFocus = iota
	executionFocusDetail
)

var (
	viewerRenderer   = newViewerRenderer()
	accentColor      = lipgloss.AdaptiveColor{Light: "#0F4C81", Dark: "#7DD3FC"}
	mutedColor       = lipgloss.AdaptiveColor{Light: mutedLightColor, Dark: "#9CA3AF"}
	infoColor        = lipgloss.AdaptiveColor{Light: "#0F766E", Dark: "#2DD4BF"}
	warnColor        = lipgloss.AdaptiveColor{Light: "#B45309", Dark: "#FBBF24"}
	errorColor       = lipgloss.AdaptiveColor{Light: "#B91C1C", Dark: "#FCA5A5"}
	sourceColor      = lipgloss.AdaptiveColor{Light: "#1D4ED8", Dark: "#93C5FD"}
	agentColor       = lipgloss.AdaptiveColor{Light: "#0369A1", Dark: "#67E8F9"}
	messageColor     = lipgloss.AdaptiveColor{Light: "#1F2937", Dark: "#E5E7EB"}
	startingColor    = lipgloss.AdaptiveColor{Light: "#60A5FA", Dark: "#60A5FA"}
	runningColor     = lipgloss.AdaptiveColor{Light: "#22D3EE", Dark: "#22D3EE"}
	feedbackColor    = lipgloss.AdaptiveColor{Light: "#F59E0B", Dark: "#F59E0B"}
	pausedColor      = lipgloss.AdaptiveColor{Light: "#94A3B8", Dark: "#94A3B8"}
	completedColor   = lipgloss.AdaptiveColor{Light: "#22C55E", Dark: "#22C55E"}
	failedColor      = lipgloss.AdaptiveColor{Light: "#EF4444", Dark: "#EF4444"}
	stoppedColor     = lipgloss.AdaptiveColor{Light: "#A3A3A3", Dark: "#A3A3A3"}
	unknownColor     = lipgloss.AdaptiveColor{Light: mutedLightColor, Dark: mutedLightColor}
	titleStyle       = viewerRenderer.NewStyle().Bold(true).Foreground(accentColor)
	activeTabStyle   = viewerRenderer.NewStyle().Padding(0, 1).Bold(true).Underline(true).Foreground(accentColor)
	inactiveTabStyle = viewerRenderer.NewStyle().
				Padding(0, 1).
				Foreground(mutedColor)
	footerStyle        = viewerRenderer.NewStyle().Foreground(mutedColor)
	filterPromptStyle  = viewerRenderer.NewStyle().Bold(true).Foreground(accentColor)
	timestampStyle     = viewerRenderer.NewStyle().Foreground(mutedColor)
	sourceStyle        = viewerRenderer.NewStyle().Foreground(sourceColor)
	agentStyle         = viewerRenderer.NewStyle().Foreground(agentColor)
	messageStyle       = viewerRenderer.NewStyle().Foreground(messageColor)
	selectedRowStyle   = viewerRenderer.NewStyle().Reverse(true)
	emptyStateStyle    = viewerRenderer.NewStyle().Foreground(mutedColor)
	containerBodyStyle = viewerRenderer.NewStyle().Foreground(messageColor)
)

// ViewerModel renders sandbox logs in a Bubble Tea TUI.
type ViewerModel struct {
	data                   Dataset
	source                 DatasetLoader
	refreshErr             error
	activeTab              Tab
	containerFilterText    string
	executionFilterText    string
	filterMode             bool
	width                  int
	height                 int
	containerOffset        int
	executionOffset        int
	containerHorizontal    int
	executionHorizontal    int
	selectedExecutionIndex int
	selectedDetailRow      int
	executionListOffset    int
	executionFocus         executionFocus
	containerAutoScroll    bool
	executionAutoScroll    bool
	detailSelectionReady   bool
	detailModalOpen        bool
	detailModalOffset      int
	detailModalLines       []string
	containerRows          []string
	executionEvents        []ExecutionEvent
	executionRows          []string
}

// NewViewerModel creates a viewer for one sandbox dataset.
func NewViewerModel(data Dataset) ViewerModel {
	model := ViewerModel{
		data:                   data,
		activeTab:              TabContainer,
		selectedExecutionIndex: 0,
		executionFocus:         executionFocusSidebar,
		containerAutoScroll:    true,
		executionAutoScroll:    true,
	}
	model.refreshRows()
	return model.applyAutoScroll()
}

func newRefreshingViewerModel(data Dataset, source DatasetLoader) ViewerModel {
	model := NewViewerModel(data)
	model.source = source
	return model
}

func scheduleViewerRefresh() tea.Cmd {
	return tea.Tick(viewerRefreshInterval, func(time.Time) tea.Msg {
		return viewerRefreshTickMsg{}
	})
}

func loadViewerSource(source DatasetLoader) tea.Cmd {
	return func() tea.Msg {
		data, err := source.Load()
		return viewerRefreshResultMsg{data: data, err: err}
	}
}

// RunManagedSandboxViewer launches the TUI with a caller-provided runtime that
// is already bound to the managed gateway and sandbox workspace.
func RunManagedSandboxViewer(target string, runtime ManagedCommandRunner) error {
	source := NewManagedSandboxLogSource(target, runtime)
	data, err := source.Load()
	if err != nil {
		return err
	}
	_, err = tea.NewProgram(newRefreshingViewerModel(data, source), tea.WithAltScreen()).Run()
	return err
}

// RunSimulatedSandboxViewer launches the fallback viewer for unregistered or
// non-managed targets.
func RunSimulatedSandboxViewer(target string) error {
	source := NewDefaultSimulatedSandboxLogSource(target)
	data, err := source.Load()
	if err != nil {
		return err
	}
	_, err = tea.NewProgram(newRefreshingViewerModel(data, source), tea.WithAltScreen()).Run()
	return err
}

// Init implements tea.Model.
func (m ViewerModel) Init() tea.Cmd {
	if m.source == nil {
		return nil
	}
	return scheduleViewerRefresh()
}

// Update implements tea.Model.
func (m ViewerModel) Update(msg tea.Msg) (tea.Model, tea.Cmd) {
	switch msg := msg.(type) {
	case viewerRefreshTickMsg:
		return m.updateRefreshTick()
	case viewerRefreshResultMsg:
		return m.updateRefreshResult(msg)
	case tea.WindowSizeMsg:
		m.width = msg.Width
		m.height = msg.Height
		return m.applyAutoScroll(), nil
	case tea.KeyMsg:
		return m.updateViewerKey(msg)
	}

	return m, nil
}

func (m ViewerModel) updateRefreshTick() (tea.Model, tea.Cmd) {
	if m.source == nil {
		return m, nil
	}
	return m, loadViewerSource(m.source)
}

func (m ViewerModel) updateRefreshResult(msg viewerRefreshResultMsg) (tea.Model, tea.Cmd) {
	if msg.err != nil {
		m.refreshErr = msg.err
	} else {
		m.refreshErr = nil
		m = m.applyRefreshedDataset(msg.data)
	}
	if m.source == nil {
		return m, nil
	}
	return m, scheduleViewerRefresh()
}

func (m ViewerModel) updateViewerKey(msg tea.KeyMsg) (tea.Model, tea.Cmd) {
	if m.detailModalOpen {
		return m.updateDetailModal(msg), nil
	}
	if m.filterMode {
		return m.updateFilter(msg), nil
	}
	if model, cmd, handled := m.handleViewerSpecialKey(msg); handled {
		return model, cmd
	}
	return m.handleViewerRune(msg)
}

func (m ViewerModel) handleViewerSpecialKey(msg tea.KeyMsg) (tea.Model, tea.Cmd, bool) {
	switch msg.Type {
	case tea.KeyShiftLeft:
		return m.scrollActiveTabHorizontal(-1), nil, true
	case tea.KeyShiftRight:
		return m.scrollActiveTabHorizontal(1), nil, true
	case tea.KeyTab, tea.KeyShiftTab:
		return m.toggleActiveTab(), nil, true
	case tea.KeyLeft:
		return m.focusExecutionPane(executionFocusSidebar)
	case tea.KeyRight:
		return m.focusExecutionPane(executionFocusDetail)
	case tea.KeyPgUp:
		return m.pageFocusedExecutionDetail(-1)
	case tea.KeyPgDown:
		return m.pageFocusedExecutionDetail(1)
	case tea.KeyEnter:
		return m.openFocusedExecutionDetail()
	case tea.KeyUp:
		return m.moveViewerSelection(-1), nil, true
	case tea.KeyDown:
		return m.moveViewerSelection(1), nil, true
	default:
		return m, nil, false
	}
}

func (m ViewerModel) focusExecutionPane(focus executionFocus) (tea.Model, tea.Cmd, bool) {
	if m.activeTab != TabExecution {
		return m, nil, false
	}
	m.executionFocus = focus
	if focus == executionFocusDetail {
		m = m.ensureDetailSelection()
	}
	return m, nil, true
}

func (m ViewerModel) pageFocusedExecutionDetail(delta int) (tea.Model, tea.Cmd, bool) {
	if m.activeTab != TabExecution || m.executionFocus != executionFocusDetail {
		return m, nil, false
	}
	return m.pageExecutionDetail(delta), nil, true
}

func (m ViewerModel) openFocusedExecutionDetail() (tea.Model, tea.Cmd, bool) {
	if m.activeTab != TabExecution || m.executionFocus != executionFocusDetail {
		return m, nil, false
	}
	return m.openDetailModal(), nil, true
}

func (m ViewerModel) moveViewerSelection(delta int) ViewerModel {
	if m.activeTab != TabExecution {
		return m.scrollActiveTab(delta)
	}
	if m.executionFocus == executionFocusSidebar {
		return m.moveExecutionSelection(delta)
	}
	if m.executionFocus == executionFocusDetail {
		return m.moveDetailSelection(delta)
	}
	return m.scrollActiveTab(delta)
}

func (m ViewerModel) handleViewerRune(msg tea.KeyMsg) (tea.Model, tea.Cmd) {
	if msg.Type != tea.KeyRunes || len(msg.Runes) != 1 {
		return m, nil
	}
	switch msg.Runes[0] {
	case '/':
		m.filterMode = true
		return m, nil
	case 'a':
		return m.toggleActiveAutoScroll(), nil
	case 'q':
		return m, tea.Quit
	default:
		return m, nil
	}
}

// View implements tea.Model.
func (m ViewerModel) View() string {
	if m.width <= 0 {
		return ""
	}

	title := constrainWidth(titleStyle.Render("Sandbox Log Viewer: "+termtext.Escape(m.data.Target)), m.width)
	tabs := constrainWidth(strings.Join([]string{
		m.renderTab(TabContainer, "Container"),
		m.renderTab(TabExecution, "Execution"),
	}, " "), m.width)

	body := m.renderActiveBody()

	footer := constrainWidth(footerStyle.Render(m.footerText()), m.width)
	if m.filterMode {
		footer = constrainWidth(filterPromptStyle.Render("filter> ")+messageStyle.Render(m.activeFilterText()), m.width)
	}

	note := ""
	if m.activeTab == TabContainer {
		note = constrainWidth(footerStyle.Render(termtext.Escape(m.data.ContainerNote)), m.width)
	}
	view := strings.Join([]string{title, tabs, note, body, "", footer, ""}, "\n")
	if m.detailModalOpen {
		return m.renderDetailModal(view)
	}
	return view
}

func (m ViewerModel) renderActiveBody() string {
	if m.activeTab != TabExecution {
		rows := m.visibleRenderedRows()
		if len(rows) == 0 {
			rows = []string{emptyStateStyle.Render("(no log entries)")}
		}

		bodyRows := make([]string, 0, len(rows))
		for _, row := range rows {
			bodyRows = append(bodyRows, constrainWidthFrom(row, m.containerHorizontal, m.width))
		}
		return strings.Join(bodyRows, "\n")
	}

	return m.renderExecutionBody()
}

func (m ViewerModel) renderExecutionBody() string {
	sidebarWidth, detailWidth, separator := m.executionPaneLayout()

	left := m.renderExecutionSidebar(sidebarWidth)
	if detailWidth == 0 {
		return strings.Join(left, "\n")
	}

	right := m.renderExecutionDetail(detailWidth)
	return joinColumns(left, right, separator)
}

func (m ViewerModel) updateFilter(msg tea.KeyMsg) ViewerModel {
	switch msg.Type {
	case tea.KeyEsc:
		m.filterMode = false
	case tea.KeyEnter:
		m.filterMode = false
		m.detailSelectionReady = false
		return m.applyAutoScroll()
	case tea.KeyBackspace, tea.KeyCtrlH:
		runes := []rune(m.activeFilterText())
		if len(runes) > 0 {
			m = m.setActiveFilterText(string(runes[:len(runes)-1]))
		}
		m.refreshRows()
		m.detailSelectionReady = false
		return m.applyAutoScroll()
	case tea.KeyRunes:
		m = m.setActiveFilterText(m.activeFilterText() + string(msg.Runes))
		m.refreshRows()
		m.detailSelectionReady = false
		return m.applyAutoScroll()
	}
	return m
}

func (m ViewerModel) toggleActiveTab() ViewerModel {
	if m.activeTab == TabContainer {
		m.activeTab = TabExecution
		m.executionFocus = executionFocusSidebar
	} else {
		m.activeTab = TabContainer
	}
	return m.applyAutoScroll()
}

func (m ViewerModel) scrollActiveTab(delta int) ViewerModel {
	if m.activeTab == TabContainer {
		m.containerAutoScroll = false
		m.containerOffset = clamp(m.containerOffset+delta, 0, m.maxOffset(TabContainer))
		return m
	}

	m.executionAutoScroll = false
	m.executionOffset = clamp(m.executionOffset+delta, 0, m.maxOffset(TabExecution))
	return m
}

func (m ViewerModel) scrollActiveTabHorizontal(direction int) ViewerModel {
	step := 8
	if m.activeTab == TabContainer {
		m.containerHorizontal = clamp(m.containerHorizontal+(direction*step), 0, m.maxHorizontalOffset(TabContainer))
		return m
	}

	if m.executionFocus == executionFocusDetail {
		m.executionHorizontal = clamp(m.executionHorizontal+(direction*step), 0, m.maxHorizontalOffset(TabExecution))
	}
	return m
}

func (m ViewerModel) toggleActiveAutoScroll() ViewerModel {
	if m.activeTab == TabContainer {
		m.containerAutoScroll = !m.containerAutoScroll
	} else {
		m.executionAutoScroll = !m.executionAutoScroll
		if m.executionAutoScroll {
			count := m.executionDetailRowCount()
			if count == 0 {
				m.selectedDetailRow = 0
				m.detailSelectionReady = false
			} else {
				m.selectedDetailRow = count - 1
				m.detailSelectionReady = true
			}
		}
	}
	return m.applyAutoScroll()
}

func (m ViewerModel) moveExecutionSelection(delta int) ViewerModel {
	maxIndex := len(m.executionItems()) - 1
	m.selectedExecutionIndex = clamp(m.selectedExecutionIndex+delta, 0, maxIndex)
	m.detailSelectionReady = false
	return m.applyAutoScroll()
}

func (m ViewerModel) applyAutoScroll() ViewerModel {
	if m.containerAutoScroll {
		m.containerOffset = m.maxOffset(TabContainer)
	} else {
		m.containerOffset = clamp(m.containerOffset, 0, m.maxOffset(TabContainer))
	}

	if m.executionAutoScroll {
		m.executionOffset = m.maxOffset(TabExecution)
	} else {
		m.executionOffset = clamp(m.executionOffset, 0, m.maxOffset(TabExecution))
	}
	if m.activeTab == TabExecution && m.executionFocus == executionFocusDetail && !m.detailSelectionReady {
		m = m.ensureDetailSelection()
	} else if m.detailSelectionReady {
		m = m.clampDetailSelection()
	}
	m.executionListOffset = m.clampExecutionListOffset()
	m.containerHorizontal = clamp(m.containerHorizontal, 0, m.maxHorizontalOffset(TabContainer))
	m.executionHorizontal = clamp(m.executionHorizontal, 0, m.maxHorizontalOffset(TabExecution))

	return m
}

func (m ViewerModel) ensureDetailSelection() ViewerModel {
	count := m.executionDetailRowCount()
	if count == 0 {
		m.selectedDetailRow = 0
		m.detailSelectionReady = false
		return m
	}
	if !m.detailSelectionReady {
		if m.executionAutoScroll {
			m.selectedDetailRow = count - 1
		} else {
			m.selectedDetailRow = clamp(m.executionOffset, 0, count-1)
		}
		m.detailSelectionReady = true
	}
	return m.clampDetailSelection()
}

func (m ViewerModel) moveDetailSelection(delta int) ViewerModel {
	m = m.ensureDetailSelection()
	if !m.detailSelectionReady {
		return m
	}
	m.executionAutoScroll = false
	m.selectedDetailRow = clamp(m.selectedDetailRow+delta, 0, m.executionDetailRowCount()-1)
	return m.keepDetailSelectionVisible()
}

func (m ViewerModel) pageExecutionDetail(direction int) ViewerModel {
	m = m.ensureDetailSelection()
	if !m.detailSelectionReady {
		return m
	}

	count := m.executionDetailRowCount()
	page := m.viewportHeight()
	m.executionAutoScroll = false
	m.executionOffset = clamp(m.executionOffset+(direction*page), 0, m.maxOffset(TabExecution))
	visibleEnd := minInt(count-1, m.executionOffset+page-1)
	m.selectedDetailRow = clamp(m.selectedDetailRow, m.executionOffset, visibleEnd)
	return m
}

func (m ViewerModel) executionItems() []ExecutionRun {
	items := make([]ExecutionRun, 0, len(m.data.Executions)+1)
	items = append(items, ExecutionRun{ID: allRunsLabel})
	items = append(items, m.data.Executions...)
	return items
}

func (m ViewerModel) selectedExecutionID() string {
	if m.selectedExecutionIndex <= 0 || m.selectedExecutionIndex > len(m.data.Executions) {
		return ""
	}
	return m.data.Executions[m.selectedExecutionIndex-1].ID
}

func (m ViewerModel) visibleRows() []string {
	return m.visibleRowsForTab(m.activeTab)
}

func (m ViewerModel) visibleRowsForTab(tab Tab) []string {
	rows := m.rowsForTab(tab)
	if len(rows) == 0 {
		return nil
	}

	offset := m.offsetForTab(tab)
	height := m.viewportHeight()
	end := minInt(len(rows), offset+height)
	return rows[offset:end]
}

func (m ViewerModel) visibleRenderedRows() []string {
	if m.activeTab == TabExecution {
		return m.visibleExecutionRenderedRows()
	}

	rows := m.visibleRows()
	rendered := make([]string, 0, len(rows))
	for _, row := range rows {
		rendered = append(rendered, renderContainerRow(row))
	}
	return rendered
}

func (m *ViewerModel) refreshRows() {
	m.containerRows = append([]string{}, m.data.ContainerLines...)
	events := m.data.AllExecutionEvents()
	m.executionEvents = events
	m.executionRows = make([]string, 0, len(events))
	for _, event := range events {
		m.executionRows = append(m.executionRows, FormatExecutionEventRow(event))
	}
}

func (m ViewerModel) applyRefreshedDataset(data Dataset) ViewerModel {
	selectedID := m.selectedExecutionID()
	previousIndex := m.selectedExecutionIndex
	m.data = data
	m.refreshRows()

	if selectedID == "" {
		m.selectedExecutionIndex = clamp(previousIndex, 0, len(m.data.Executions))
	} else {
		m.selectedExecutionIndex = 0
		for index, execution := range m.data.Executions {
			if execution.ID == selectedID {
				m.selectedExecutionIndex = index + 1
				break
			}
		}
		if m.selectedExecutionIndex == 0 {
			m.selectedExecutionIndex = clamp(previousIndex, 0, len(m.data.Executions))
		}
	}

	if m.executionAutoScroll {
		m.detailSelectionReady = false
	}
	return m.applyAutoScroll()
}

func (m ViewerModel) viewportHeight() int {
	if m.height <= 0 {
		return 10
	}
	return maxInt(1, m.height-6)
}

func (m ViewerModel) executionListHeight() int {
	return maxInt(1, m.viewportHeight())
}

func (m ViewerModel) offsetForTab(tab Tab) int {
	if tab == TabContainer {
		return clamp(m.containerOffset, 0, m.maxOffset(TabContainer))
	}
	return clamp(m.executionOffset, 0, m.maxOffset(TabExecution))
}

func (m ViewerModel) maxOffset(tab Tab) int {
	if tab == TabExecution {
		return maxInt(0, m.executionDetailRowCount()-m.viewportHeight())
	}
	return maxInt(0, len(m.rowsForTab(tab))-m.viewportHeight())
}

func formatRefreshError(err error) string {
	message := ansi.Strip(err.Error())
	message = strings.Map(func(r rune) rune {
		if unicode.IsSpace(r) || unicode.IsControl(r) {
			return ' '
		}
		return r
	}, message)
	message = strings.Join(strings.Fields(message), " ")
	if message == "" {
		message = "unknown error"
	}
	return ansi.Truncate(message, viewerRefreshErrorDisplayWidth, "...")
}

func (m ViewerModel) withRefreshError(parts ...string) []string {
	if m.refreshErr == nil {
		return parts
	}
	return append([]string{fmt.Sprintf("refresh error: %s", formatRefreshError(m.refreshErr))}, parts...)
}

func (m ViewerModel) activeAutoScrollLabel() string {
	enabled := m.containerAutoScroll
	if m.activeTab == TabExecution {
		enabled = m.executionAutoScroll
	}
	if enabled {
		return "auto-scroll: ON"
	}
	return "auto-scroll: OFF"
}

func (m ViewerModel) activeAutoScrollDisplayLabel(availableWidth int) string {
	label := m.activeAutoScrollLabel()
	if m.width <= 0 || ansi.StringWidth(label) <= availableWidth {
		return label
	}

	state := strings.TrimPrefix(label, "auto-scroll: ")
	compact := "auto: " + state
	if ansi.StringWidth(compact) <= availableWidth {
		return compact
	}
	return state
}

func (m ViewerModel) leadingFooterFields() []string {
	parts := m.withRefreshError()
	availableWidth := m.width
	if availableWidth > 0 && len(parts) > 0 {
		availableWidth -= ansi.StringWidth(strings.Join(parts, " | ")) + ansi.StringWidth(" | ")
	}
	return append(parts, m.activeAutoScrollDisplayLabel(availableWidth))
}

func (m ViewerModel) joinFooterFields(parts []string) string {
	footer := strings.Join(parts, " | ")
	if m.width <= 0 {
		return footer
	}
	for ansi.StringWidth(footer) > m.width && len(parts) > 1 {
		parts = parts[:len(parts)-1]
		footer = strings.Join(parts, " | ")
	}
	return footer
}

func (m ViewerModel) footerText() string {
	if m.activeTab == TabExecution {
		runLabel := "run: " + termtext.Escape(m.selectedExecutionLabel())
		parts := append(m.leadingFooterFields(), runLabel)
		if m.executionFilterText != "" {
			parts = append(parts, fmt.Sprintf("filter: %s", m.executionFilterText))
		}
		parts = append(parts,
			fmt.Sprintf("focus: %s", m.executionFocusLabel()),
			m.executionUpDownHint(),
			"pgup/pgdn: page",
			"enter: details",
			"left/right: focus",
			"shift+left/right: horizontal",
			"a: toggle auto-scroll",
			"q: quit",
		)

		return m.joinFooterFields(parts)
	}
	parts := append(
		m.leadingFooterFields(),
		fmt.Sprintf("/: filter %s", m.containerFilterText),
		"shift+left/right: horizontal",
		"a: toggle auto-scroll",
		"q: quit",
	)
	return m.joinFooterFields(parts)
}

func (m ViewerModel) renderTab(tab Tab, label string) string {
	if tab == m.activeTab {
		return activeTabStyle.Render(label)
	}
	return inactiveTabStyle.Render(label)
}

func (m ViewerModel) rowsForTab(tab Tab) []string {
	if tab == TabContainer {
		return FilterContainerLines(m.containerRows, m.containerFilterText)
	}
	return m.executionRows
}

func (m ViewerModel) clampExecutionListOffset() int {
	items := len(m.executionItems())
	if items == 0 {
		return 0
	}

	window := m.executionListHeight()
	maxOffset := maxInt(0, items-window)
	offset := clamp(m.executionListOffset, 0, maxOffset)

	selected := clamp(m.selectedExecutionIndex, 0, items-1)
	if selected < offset {
		offset = selected
	}
	if selected >= offset+window {
		offset = selected - window + 1
	}

	return clamp(offset, 0, maxOffset)
}

func (m ViewerModel) executionFocusLabel() string {
	if m.executionFocus == executionFocusDetail {
		return "detail"
	}
	return "sidebar"
}

func (m ViewerModel) selectedExecutionLabel() string {
	items := m.executionItems()
	if len(items) == 0 {
		return allRunsLabel
	}

	index := clamp(m.selectedExecutionIndex, 0, len(items)-1)
	label := items[index].ID
	if label == "" {
		return allRunsLabel
	}
	return label
}

func (m ViewerModel) executionUpDownHint() string {
	return "up/down: select"
}

func (m ViewerModel) openDetailModal() ViewerModel {
	event, executionID, ok := m.selectedExecutionEvent()
	if !ok {
		return m
	}
	m.detailModalLines = FormatExecutionEventDetails(executionID, event)
	m.detailModalOffset = 0
	m.detailModalOpen = true
	return m
}

func (m ViewerModel) updateDetailModal(msg tea.KeyMsg) ViewerModel {
	switch msg.Type {
	case tea.KeyEsc:
		m.detailModalOpen = false
		m.detailModalOffset = 0
		return m
	case tea.KeyUp:
		m.detailModalOffset = clamp(m.detailModalOffset-1, 0, m.maxDetailModalOffset())
	case tea.KeyDown:
		m.detailModalOffset = clamp(m.detailModalOffset+1, 0, m.maxDetailModalOffset())
	case tea.KeyPgUp:
		m.detailModalOffset = clamp(m.detailModalOffset-m.modalViewportHeight(), 0, m.maxDetailModalOffset())
	case tea.KeyPgDown:
		m.detailModalOffset = clamp(m.detailModalOffset+m.modalViewportHeight(), 0, m.maxDetailModalOffset())
	}
	return m
}

func clamp(value, lower, upper int) int {
	return minInt(maxInt(value, lower), upper)
}

func minInt(a, b int) int {
	if a < b {
		return a
	}
	return b
}

func maxInt(a, b int) int {
	if a > b {
		return a
	}
	return b
}

func constrainWidth(value string, width int) string {
	if width <= 0 {
		return value
	}

	if ansi.StringWidth(value) <= width {
		return value
	}

	return ansi.Truncate(value, width, "")
}

func constrainWidthFrom(value string, offset, width int) string {
	if width <= 0 {
		return ""
	}

	valueWidth := ansi.StringWidth(value)
	if offset <= 0 {
		return constrainWidth(value, width)
	}
	if offset >= valueWidth {
		return ""
	}
	return ansi.Cut(value, offset, minInt(valueWidth, offset+width))
}

func (m ViewerModel) renderDetailModal(base string) string {
	panelWidth, panelHeight := m.detailModalPanelSize()
	contentWidth := m.detailModalContentWidth()
	contentHeight := m.modalViewportHeight()
	content := m.visibleDetailModalLines(contentWidth)
	panel := lipgloss.NewStyle().
		Border(lipgloss.NormalBorder()).
		Padding(1).
		Width(contentWidth).
		Height(contentHeight).
		Render(strings.Join(content, "\n"))

	x := maxInt(0, (m.width-panelWidth)/2)
	y := maxInt(0, (m.height-panelHeight)/2)
	return overlayBlock(base, panel, x, y, panelWidth, panelHeight, m.width, m.height)
}

func (m ViewerModel) visibleDetailModalLines(width int) []string {
	lines := make([]string, 0, m.modalViewportHeight())
	wrapped := m.wrappedDetailModalLines(width)
	start := clamp(m.detailModalOffset, 0, m.maxDetailModalOffset())
	end := minInt(len(wrapped), start+m.modalViewportHeight())
	for _, line := range wrapped[start:end] {
		lines = append(lines, padWidth(line, width))
	}
	return padLines(lines, m.modalViewportHeight())
}

func (m ViewerModel) modalViewportHeight() int {
	_, panelHeight := m.detailModalPanelSize()
	return maxInt(1, panelHeight-4)
}

func (m ViewerModel) maxDetailModalOffset() int {
	return maxInt(0, len(m.wrappedDetailModalLines(m.detailModalContentWidth()))-m.modalViewportHeight())
}

func (m ViewerModel) detailModalContentWidth() int {
	panelWidth, _ := m.detailModalPanelSize()
	return maxInt(1, panelWidth-4)
}

func (m ViewerModel) detailModalPanelSize() (int, int) {
	if m.width <= 0 || m.height <= 0 {
		return maxInt(1, m.width), maxInt(1, m.height)
	}
	panelWidth := minInt(maxInt(48, m.width-10), m.width)
	panelHeight := minInt(maxInt(8, m.height-6), m.height)
	return panelWidth, panelHeight
}

func (m ViewerModel) wrappedDetailModalLines(width int) []string {
	if width <= 0 {
		return nil
	}

	lines := make([]string, 0, len(m.detailModalLines))
	for _, line := range m.detailModalLines {
		if line == "" {
			lines = append(lines, "")
			continue
		}
		lines = append(lines, strings.Split(ansi.Wrap(line, width, ""), "\n")...)
	}
	return lines
}

func (m ViewerModel) visibleExecutionRenderedRows() []string {
	return m.visibleExecutionRenderedRowsWithSelection(-1)
}

func (m ViewerModel) visibleExecutionRenderedRowsWithSelection(selectedRow int) []string {
	if m.selectedExecutionIndex == 0 {
		rows := MergeExecutionRuns(m.data.Executions)
		if strings.TrimSpace(m.executionFilterText) != "" {
			filtered := make([]MergedExecutionEvent, 0, len(rows))
			filterText := strings.ToLower(strings.TrimSpace(m.executionFilterText))
			for _, row := range rows {
				if strings.Contains(strings.ToLower(FormatMergedExecutionEventRow(row)), filterText) {
					filtered = append(filtered, row)
				}
			}
			rows = filtered
		}

		offset := clamp(m.executionOffset, 0, maxInt(0, len(rows)-m.viewportHeight()))
		end := minInt(len(rows), offset+m.viewportHeight())
		rendered := make([]string, 0, end-offset)
		for i, row := range rows[offset:end] {
			rendered = append(rendered, renderMergedExecutionRow(row, offset+i == selectedRow))
		}
		return rendered
	}

	run := m.data.Executions[m.selectedExecutionIndex-1]
	events := FilterExecutionEvents(run.Events, m.executionFilterText)
	offset := clamp(m.executionOffset, 0, maxInt(0, len(events)-m.viewportHeight()))
	end := minInt(len(events), offset+m.viewportHeight())
	rendered := make([]string, 0, end-offset)
	for i, event := range events[offset:end] {
		rendered = append(rendered, renderExecutionEventRow(event, offset+i == selectedRow))
	}
	return rendered
}

func (m ViewerModel) executionDetailRowCount() int {
	if m.selectedExecutionIndex == 0 {
		rows := MergeExecutionRuns(m.data.Executions)
		if strings.TrimSpace(m.executionFilterText) == "" {
			return len(rows)
		}

		count := 0
		filterText := strings.ToLower(strings.TrimSpace(m.executionFilterText))
		for _, row := range rows {
			if strings.Contains(strings.ToLower(FormatMergedExecutionEventRow(row)), filterText) {
				count++
			}
		}
		return count
	}

	if m.selectedExecutionIndex-1 >= len(m.data.Executions) {
		return 0
	}
	return len(FilterExecutionEvents(m.data.Executions[m.selectedExecutionIndex-1].Events, m.executionFilterText))
}

func (m ViewerModel) activeFilterText() string {
	if m.activeTab == TabExecution {
		return m.executionFilterText
	}
	return m.containerFilterText
}

func (m ViewerModel) setActiveFilterText(value string) ViewerModel {
	if m.activeTab == TabExecution {
		m.executionFilterText = value
		return m
	}
	m.containerFilterText = value
	return m
}

func (m ViewerModel) renderExecutionSidebar(width int) []string {
	items := m.executionItems()
	offset := m.clampExecutionListOffset()
	end := minInt(len(items), offset+m.executionListHeight())
	lines := make([]string, 0, end-offset)
	for i := offset; i < end; i++ {
		item := items[i]
		selected := i == m.selectedExecutionIndex
		focused := m.executionFocus == executionFocusSidebar && selected
		line := renderExecutionSidebarRow(item, selected, focused)

		style := inactiveTabStyle
		if selected {
			style = activeTabStyle
		}
		if focused && item.Status == "" {
			line = selectedRowStyle.Render(line)
		} else if item.Status == "" {
			line = style.Render(line)
		}
		lines = append(lines, padWidth(line, width))
	}

	lines = padLines(lines, m.viewportHeight())
	for i := range lines {
		lines[i] = padWidth(lines[i], width)
	}
	return lines
}

func renderExecutionSidebarRow(item ExecutionRun, selected, focused bool) string {
	item.ID = termtext.Escape(item.ID)
	item.Status = termtext.Escape(item.Status)
	item.StartedAt = termtext.Escape(item.StartedAt)
	item.Summary = termtext.Escape(item.Summary)
	if item.Status == "" {
		return formatExecutionSidebarRow(item)
	}

	baseStyle := executionSidebarTextStyle(selected)
	if focused {
		baseStyle = baseStyle.Reverse(true)
	}

	columns := []string{
		executionStatusStyle(item.Status, focused).Render(formatExecutionStatusLabel(item.Status)),
		baseStyle.Render(item.ID),
	}
	if item.StartedAt != "" {
		columns = append(columns, baseStyle.Render(item.StartedAt))
	}
	if item.EventCount > 0 {
		columns = append(columns, baseStyle.Render(fmt.Sprintf("(%d)", item.EventCount)))
	}
	if item.Summary != "" {
		columns = append(columns, baseStyle.Render(item.Summary))
	}
	return strings.Join(columns, executionSidebarColumnSeparator(focused))
}

func executionSidebarTextStyle(selected bool) lipgloss.Style {
	if selected {
		return viewerRenderer.NewStyle().Bold(true).Underline(true).Foreground(accentColor)
	}
	return viewerRenderer.NewStyle().Foreground(mutedColor)
}

func executionStatusStyle(status string, selected bool) lipgloss.Style {
	color := unknownColor
	switch normalizeExecutionStatus(status) {
	case "starting":
		color = startingColor
	case "running":
		color = runningColor
	case "awaiting_feedback":
		color = feedbackColor
	case "paused":
		color = pausedColor
	case "completed":
		color = completedColor
	case "failed":
		color = failedColor
	case "stopped":
		color = stoppedColor
	case "unknown":
		color = unknownColor
	}
	return selectionAwareStyle(viewerRenderer.NewStyle().Bold(true).Foreground(color), selected)
}

func executionSidebarColumnSeparator(selected bool) string {
	if !selected {
		return "  "
	}
	return selectedRowStyle.Render("  ")
}

func formatExecutionStatusLabel(status string) string {
	normalized := normalizeExecutionStatus(status)
	if normalized == "" {
		return ""
	}

	words := strings.Split(normalized, "_")
	if len(words) == 0 {
		return ""
	}

	for i, word := range words {
		words[i] = strings.ToUpper(word[:1]) + word[1:]
	}
	return strings.Join(words, " ")
}

func normalizeExecutionStatus(status string) string {
	words := strings.FieldsFunc(strings.ToLower(strings.TrimSpace(status)), func(r rune) bool {
		return r == '_' || r == '-' || unicode.IsSpace(r)
	})
	return strings.Join(words, "_")
}

func formatExecutionSidebarRow(item ExecutionRun) string {
	columns := make([]string, 0, 5)
	if item.Status != "" {
		columns = append(columns, formatExecutionStatusLabel(item.Status))
	}
	columns = append(columns, item.ID)
	if item.StartedAt != "" {
		columns = append(columns, item.StartedAt)
	}
	if item.EventCount > 0 {
		columns = append(columns, fmt.Sprintf("(%d)", item.EventCount))
	}
	if item.Summary != "" {
		columns = append(columns, item.Summary)
	}
	return strings.Join(columns, "  ")
}

func (m ViewerModel) renderExecutionDetail(width int) []string {
	selectedRow := -1
	if m.executionFocus == executionFocusDetail && m.detailSelectionReady {
		selectedRow = m.selectedDetailRow
	}

	rows := m.visibleExecutionRenderedRowsWithSelection(selectedRow)
	if len(rows) == 0 {
		rows = []string{emptyStateStyle.Render("(no log entries)")}
	}

	lines := make([]string, 0, len(rows))
	base := clamp(m.executionOffset, 0, maxInt(0, m.executionDetailRowCount()-m.viewportHeight()))
	for i, row := range rows {
		rendered := constrainWidthFrom(row, m.executionHorizontal, width)
		if base+i == selectedRow {
			rendered = padSelectedRow(rendered, width)
		}
		lines = append(lines, rendered)
	}
	return padLines(lines, m.viewportHeight())
}

func (m ViewerModel) maxHorizontalOffset(tab Tab) int {
	width := m.width
	rows := []string(nil)
	if tab == TabExecution {
		_, detailWidth, _ := m.executionPaneLayout()
		width = detailWidth
		rows = m.visibleExecutionRenderedRowsWithSelection(-1)
	} else {
		for _, row := range m.visibleRowsForTab(TabContainer) {
			rows = append(rows, renderContainerRow(row))
		}
	}
	if width <= 0 || len(rows) == 0 {
		return 0
	}

	maxWidth := 0
	for _, row := range rows {
		maxWidth = maxInt(maxWidth, ansi.StringWidth(row))
	}
	return maxInt(0, maxWidth-width)
}

func (m ViewerModel) clampDetailSelection() ViewerModel {
	count := m.executionDetailRowCount()
	if count == 0 {
		m.selectedDetailRow = 0
		m.detailSelectionReady = false
		return m
	}
	m.selectedDetailRow = clamp(m.selectedDetailRow, 0, count-1)
	m.detailSelectionReady = true
	return m.keepDetailSelectionVisible()
}

func (m ViewerModel) keepDetailSelectionVisible() ViewerModel {
	if !m.detailSelectionReady {
		return m
	}

	if m.selectedDetailRow < m.executionOffset {
		m.executionOffset = m.selectedDetailRow
	}
	limit := m.executionOffset + m.viewportHeight() - 1
	if m.selectedDetailRow > limit {
		m.executionOffset = m.selectedDetailRow - m.viewportHeight() + 1
	}
	m.executionOffset = clamp(m.executionOffset, 0, m.maxOffset(TabExecution))
	return m
}

func (m ViewerModel) selectedExecutionEvent() (ExecutionEvent, string, bool) {
	if !m.detailSelectionReady {
		return ExecutionEvent{}, "", false
	}

	index := m.selectedDetailRow
	if index < 0 {
		return ExecutionEvent{}, "", false
	}

	if m.selectedExecutionIndex == 0 {
		return m.selectedMergedExecutionEvent(index)
	}

	runIndex := m.selectedExecutionIndex - 1
	if runIndex < 0 || runIndex >= len(m.data.Executions) {
		return ExecutionEvent{}, "", false
	}

	run := m.data.Executions[runIndex]
	events := FilterExecutionEvents(run.Events, m.executionFilterText)
	if index >= len(events) {
		return ExecutionEvent{}, "", false
	}
	return events[index], run.ID, true
}

func (m ViewerModel) selectedMergedExecutionEvent(index int) (ExecutionEvent, string, bool) {
	rows := MergeExecutionRuns(m.data.Executions)
	if strings.TrimSpace(m.executionFilterText) != "" {
		filterText := strings.ToLower(strings.TrimSpace(m.executionFilterText))
		filtered := make([]MergedExecutionEvent, 0, len(rows))
		for _, row := range rows {
			if strings.Contains(strings.ToLower(FormatMergedExecutionEventRow(row)), filterText) {
				filtered = append(filtered, row)
			}
		}
		rows = filtered
	}
	if index >= len(rows) {
		return ExecutionEvent{}, "", false
	}
	row := rows[index]
	return row.Event, row.ExecutionID, true
}

func renderContainerRow(row string) string {
	row = termtext.Escape(row)
	if !strings.HasPrefix(row, "[") {
		return containerBodyStyle.Render(row)
	}

	closeIndex := strings.Index(row, "]")
	if closeIndex <= 0 {
		return containerBodyStyle.Render(row)
	}

	timestamp := row[:closeIndex+1]
	message := strings.TrimPrefix(row[closeIndex+1:], " ")
	if message == "" {
		return timestampStyle.Render(timestamp)
	}

	return timestampStyle.Render(timestamp) + " " + containerBodyStyle.Render(message)
}

func renderExecutionEventRow(event ExecutionEvent, selected bool) string {
	parts := make([]string, 0, 5)
	add := func(style lipgloss.Style, text string) {
		if text != "" {
			parts = append(parts, selectionAwareStyle(style, selected).Render(termtext.Escape(text)))
		}
	}
	add(timestampStyle, event.Timestamp)
	add(executionLevelStyle(event.Level), event.Level)
	if event.Source != "" {
		add(sourceStyle, event.Source)
	} else if event.RawType != "" {
		add(sourceStyle, event.RawType)
	} else {
		add(sourceStyle, event.Type)
	}
	add(agentStyle, event.Agent)
	add(messageStyle, event.Message)
	return joinExecutionRowParts(parts, selected)
}

func renderMergedExecutionRow(row MergedExecutionEvent, selected bool) string {
	return selectionAwareStyle(sourceStyle, selected).Render(termtext.Escape(row.ExecutionID)) +
		executionRowSeparator(selected) +
		renderExecutionEventRow(row.Event, selected)
}

func selectionAwareStyle(style lipgloss.Style, selected bool) lipgloss.Style {
	if !selected {
		return style
	}
	return style.Reverse(true)
}

func joinExecutionRowParts(parts []string, selected bool) string {
	return strings.Join(parts, executionRowSeparator(selected))
}

func executionRowSeparator(selected bool) string {
	if !selected {
		return " "
	}
	return selectedRowStyle.Render(" ")
}

func padSelectedRow(value string, width int) string {
	if width <= 0 {
		return value
	}

	if padding := width - ansi.StringWidth(value); padding > 0 {
		return value + selectedRowStyle.Render(strings.Repeat(" ", padding))
	}
	return value
}

func joinColumns(left, right []string, separator string) string {
	height := maxInt(len(left), len(right))
	lines := make([]string, 0, height)
	for i := 0; i < height; i++ {
		l := ""
		r := ""
		if i < len(left) {
			l = left[i]
		}
		if i < len(right) {
			r = right[i]
		}
		if separator == "" {
			lines = append(lines, l+r)
			continue
		}
		lines = append(lines, l+separator+r)
	}
	return strings.Join(lines, "\n")
}

func overlayBlock(base, overlay string, x, y, overlayWidth, overlayHeight, width, height int) string {
	baseLines := padLines(strings.Split(base, "\n"), height)
	for i := range baseLines {
		baseLines[i] = padWidth(baseLines[i], width)
	}

	overlayLines := padLines(strings.Split(overlay, "\n"), overlayHeight)
	for i := 0; i < overlayHeight && y+i < len(baseLines); i++ {
		left := ansi.Cut(baseLines[y+i], 0, x)
		right := ansi.Cut(baseLines[y+i], x+overlayWidth, width)
		baseLines[y+i] = left + padWidth(overlayLines[i], overlayWidth) + right
	}

	return strings.Join(baseLines, "\n")
}

func padLines(lines []string, height int) []string {
	if len(lines) >= height {
		return lines[:height]
	}

	padded := append([]string{}, lines...)
	for len(padded) < height {
		padded = append(padded, "")
	}
	return padded
}

func padWidth(value string, width int) string {
	if width <= 0 {
		return ""
	}

	value = constrainWidth(value, width)
	if padding := width - ansi.StringWidth(value); padding > 0 {
		return value + strings.Repeat(" ", padding)
	}
	return value
}

func (m ViewerModel) executionPaneLayout() (sidebarWidth int, detailWidth int, separator string) {
	if m.width <= 0 {
		return 0, 0, ""
	}
	if m.width == 1 {
		return 1, 0, ""
	}

	preferredSidebar := maxInt(24, minInt(36, m.width/3))
	if m.width >= 3 {
		separator = " "
		maxSidebar := m.width - len(separator) - 1
		if maxSidebar > 0 {
			sidebarWidth = minInt(preferredSidebar, maxSidebar)
			detailWidth = m.width - sidebarWidth - len(separator)
			return sidebarWidth, detailWidth, separator
		}
	}

	sidebarWidth = minInt(preferredSidebar, m.width-1)
	if sidebarWidth <= 0 {
		return m.width, 0, ""
	}
	detailWidth = m.width - sidebarWidth
	return sidebarWidth, detailWidth, ""
}

func executionLevelStyle(level string) lipgloss.Style {
	switch strings.ToUpper(level) {
	case "ERROR":
		return viewerRenderer.NewStyle().Bold(true).Foreground(errorColor)
	case "WARN", "WARNING":
		return viewerRenderer.NewStyle().Bold(true).Foreground(warnColor)
	case "INFO":
		return viewerRenderer.NewStyle().Bold(true).Foreground(infoColor)
	default:
		return viewerRenderer.NewStyle().Bold(true).Foreground(accentColor)
	}
}

func newViewerRenderer() *lipgloss.Renderer {
	renderer := lipgloss.NewRenderer(os.Stdout)
	if renderer.ColorProfile() == termenv.Ascii {
		renderer.SetColorProfile(termenv.ANSI256)
	}
	return renderer
}

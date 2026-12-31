// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

// Package app — Inference tab. Routes/providers panes plus a live metrics
// panel and a recent-requests panel. Forms are constructed via ui.Form and
// rendered via the shared overlay system.
package app

import (
	"fmt"
	"sort"
	"strconv"
	"strings"
	"time"

	tea "github.com/charmbracelet/bubbletea"

	"github.com/NVIDIA/NOCA/internal/termtext"
	"github.com/NVIDIA/NOCA/internal/tui/state"
	"github.com/NVIDIA/NOCA/internal/tui/ui"
)

// inferenceRuntimeAPI is the subset of *state.Runtime the Inference tab needs.
type inferenceRuntimeAPI interface {
	AddProvider(name, providerType, baseURL, apiKeyEnv string)
	UpdateProvider(name, providerType, baseURL, apiKeyEnv string)
	RemoveProvider(name string)
	TestProvider(name string)
	AddRoute(alias string, provider state.ProviderKind, model, capability string, timeoutSec int)
	UpdateRoute(oldAlias, alias string, provider state.ProviderKind, model, capability string, timeoutSec int)
	RemoveRoute(alias string)
	TestRoute(alias string)
	StartRouter()
	StopRouter()
	RestartRouter()
	SetupRoute(p *state.NewProvider, alias string, provider state.ProviderKind, model, capability string, timeoutSec int)
}

type focusQuadrant int

const (
	focusRoutes focusQuadrant = iota
	focusProviders
)

var providerTypes = []string{"nvidia", "openai", "anthropic", "local"}

const (
	baseURLFieldLabel         = "Base URL"
	hostedProviderPlaceholder = "optional for hosted providers"
	keyEnvVarFieldLabel       = "Key env var"
	providerNamePlaceholder   = "provider name"
)

// inferenceScreen is the Inference tab model.
type inferenceScreen struct {
	runtime  inferenceRuntimeAPI
	snap     state.Snapshot
	focus    focusQuadrant
	routeIdx int
	provIdx  int

	form       ui.Form
	hasForm    bool
	formKind   string
	formTarget string

	wizard    ui.Wizard
	hasWizard bool

	toast     string
	toastTS   time.Time
	confirm   string // alias or provider name awaiting second-press
	confirmTS time.Time
}

func newInferenceScreen(runtime inferenceRuntimeAPI) inferenceScreen {
	return inferenceScreen{runtime: runtime}
}

func (m inferenceScreen) Init() tea.Cmd                { return nil }
func (m inferenceScreen) Title() string                { return "Inference" }
func (m inferenceScreen) CapturesGlobalKeys() bool     { return m.hasForm || m.hasWizard }
func (m inferenceScreen) UsesLocalTabNavigation() bool { return true }

func (m *inferenceScreen) FocusRoutes()    { m.focus = focusRoutes }
func (m *inferenceScreen) FocusProviders() { m.focus = focusProviders }

func (m inferenceScreen) SelectedRouteAlias() string {
	if r := m.selectedRoute(); r != nil {
		return r.Alias
	}
	return ""
}

func (m inferenceScreen) SelectedProviderName() string {
	if p := m.selectedProvider(); p != nil {
		return p.Name
	}
	return ""
}

func (m *inferenceScreen) SetSnapshot(s state.Snapshot) {
	m.snap = s
	if m.routeIdx >= len(s.Routes) {
		m.routeIdx = 0
	}
	if m.provIdx >= len(s.Providers) {
		m.provIdx = 0
	}
}

func (m inferenceScreen) ShortHelp() []ui.KeyHint {
	if m.hasForm {
		return []ui.KeyHint{
			ui.Hint("Tab", "next"), ui.Hint("←/→", "choose"),
			ui.Hint("⏎", "advance"), ui.Hint("^S", "submit"), ui.Hint("Esc", "cancel"),
		}
	}
	if m.confirmActive() {
		return []ui.KeyHint{
			ui.Hint("⌫", "confirm remove"),
			ui.Hint("Esc", "cancel"),
			ui.Hint("↑↓", "nav"),
		}
	}
	if m.focus == focusRoutes {
		return []ui.KeyHint{
			ui.Hint("Tab", "focus providers"), ui.Hint("↑↓", "nav routes"),
			ui.Hint("n", "setup wizard"), ui.Hint("e", "edit"),
			ui.Hint("⌫", "remove"), ui.Hint("t", "test"),
			ui.Hint("s/x/r", "router"),
		}
	}
	return []ui.KeyHint{
		ui.Hint("Tab", "focus routes"), ui.Hint("↑↓", "nav providers"),
		ui.Hint("n", "setup wizard"), ui.Hint("e", "edit"),
		ui.Hint("⌫", "delete"), ui.Hint("t", "test"),
		ui.Hint("s/x/r", "router"),
	}
}

// ---- key handling ----

func (m inferenceScreen) Update(msg tea.Msg) (inferenceScreen, tea.Cmd) {
	if m.hasWizard {
		return m.updateWizard(msg)
	}
	if m.hasForm {
		return m.updateForm(msg)
	}
	km, ok := msg.(tea.KeyMsg)
	if !ok {
		return m, nil
	}
	switch km.String() {
	case "tab", "shift+tab":
		m.clearConfirm()
		if m.focus == focusRoutes {
			m.focus = focusProviders
		} else {
			m.focus = focusRoutes
		}
	case "up", "k":
		m.clearConfirm()
		m.moveCursor(-1)
	case "down", "j":
		m.clearConfirm()
		m.moveCursor(1)
	case "n", "a":
		return m.openWizard()
	case "e":
		m.clearConfirm()
		return m.editSelected()
	case "t":
		m.clearConfirm()
		m.testSelected()
	case "delete", "backspace":
		return m.handleDelete(), nil
	case "s":
		m.clearConfirm()
		m.runtime.StartRouter()
		m.setToast("router start requested")
	case "x":
		m.clearConfirm()
		m.runtime.StopRouter()
		m.setToast("router stop requested")
	case "r":
		m.clearConfirm()
		m.runtime.RestartRouter()
		m.setToast("router restart requested")
	case "esc":
		m.clearConfirm()
	}
	return m, nil
}

func (m inferenceScreen) editSelected() (inferenceScreen, tea.Cmd) {
	if m.focus == focusRoutes {
		if route := m.selectedRoute(); route != nil {
			return m.openForm("route-edit", route.Alias, m.editRouteForm(*route))
		}
		return m, nil
	}
	if provider := m.selectedProvider(); provider != nil {
		return m.openForm("provider-edit", provider.Name, m.editProviderForm(*provider))
	}
	return m, nil
}

func (m *inferenceScreen) testSelected() {
	if m.focus == focusRoutes {
		if route := m.selectedRoute(); route != nil {
			m.runtime.TestRoute(route.Alias)
			m.setToast("route test requested")
		}
		return
	}
	if provider := m.selectedProvider(); provider != nil {
		m.runtime.TestProvider(provider.Name)
		m.setToast("provider test requested")
	}
}

func (m inferenceScreen) updateForm(msg tea.Msg) (inferenceScreen, tea.Cmd) {
	upd, cmd := m.form.Update(msg)
	m.form = upd
	if m.form.Canceled() {
		m.hasForm = false
		m.formTarget = ""
		return m, cmd
	}
	if !m.form.Submitted() {
		return m, cmd
	}
	vals := m.form.Values()
	switch m.formKind {
	case "route-edit":
		timeout, err := parseTimeout(vals["timeout"])
		if err != nil {
			m.form.ResetSubmitted()
			m.setToast(err.Error())
			return m, cmd
		}
		provider := strings.TrimSpace(vals["provider"])
		if !m.providerExists(provider) {
			m.form.ResetSubmitted()
			m.setToast(fmt.Sprintf("provider %q is not configured", provider))
			return m, cmd
		}
		capability := strings.TrimSpace(vals["capability"])
		if capability == "" {
			capability = "chat"
		}
		m.runtime.UpdateRoute(m.formTarget, vals["alias"], state.ProviderKind(provider), vals["model"], capability, timeout)
		m.setToast("route update requested")
	case "provider-edit":
		m.runtime.UpdateProvider(m.formTarget, vals["type"], vals["base_url"], vals["key"])
		m.setToast("provider update requested")
	}
	m.hasForm = false
	m.formTarget = ""
	return m, cmd
}

func (m inferenceScreen) openWizard() (inferenceScreen, tea.Cmd) {
	m.clearConfirm()
	m.wizard = m.buildSetupWizard()
	m.hasWizard = true
	return m, m.wizard.Init()
}

func (m inferenceScreen) updateWizard(msg tea.Msg) (inferenceScreen, tea.Cmd) {
	upd, cmd := m.wizard.Update(msg)
	m.wizard = upd
	if m.wizard.Canceled() {
		m.hasWizard = false
		m.setToast("setup canceled")
		return m, cmd
	}
	if m.wizard.Completed() {
		m.hasWizard = false
		m.submitWizard(m.wizard.Values())
		return m, cmd
	}
	return m, cmd
}

func (m inferenceScreen) openForm(kind, target string, form ui.Form) (inferenceScreen, tea.Cmd) {
	m.clearConfirm()
	m.form = form
	m.formKind = kind
	m.formTarget = target
	m.hasForm = true
	return m, m.form.Init()
}

func (m *inferenceScreen) moveCursor(delta int) {
	if m.focus == focusRoutes && len(m.snap.Routes) > 0 {
		m.routeIdx = (m.routeIdx + delta + len(m.snap.Routes)) % len(m.snap.Routes)
	} else if m.focus == focusProviders && len(m.snap.Providers) > 0 {
		m.provIdx = (m.provIdx + delta + len(m.snap.Providers)) % len(m.snap.Providers)
	}
}

func (m inferenceScreen) handleDelete() inferenceScreen {
	var name, kind string
	if m.focus == focusRoutes {
		if r := m.selectedRoute(); r != nil {
			name, kind = r.Alias, "route"
		}
	} else if p := m.selectedProvider(); p != nil {
		name, kind = p.Name, "provider"
	}
	if name == "" {
		return m
	}
	if m.confirm != name || time.Since(m.confirmTS) >= 4*time.Second {
		m.confirm = name
		m.confirmTS = time.Now()
		m.setToast(fmt.Sprintf("press delete again to remove %s %s", kind, name))
		return m
	}
	if kind == "route" {
		m.runtime.RemoveRoute(name)
	} else {
		m.runtime.RemoveProvider(name)
	}
	m.setToast(fmt.Sprintf("%s remove requested for %s", kind, name))
	m.clearConfirm()
	return m
}

// ---- view ----

func (m inferenceScreen) View(width, bodyHeight int) string {
	cols := ui.SplitColumns(width, ui.Track{Frac: 0.55, Min: 48}, ui.Track{Frac: 0.45, Min: 40})
	rows := ui.SplitRows(bodyHeight, ui.Track{Frac: 0.55, Min: 10}, ui.Track{Frac: 0.45, Min: 10})
	lW, rW, topH, botH := cols[0], cols[1], rows[0], rows[1]

	top := ui.Columns{
		Panes: []ui.Pane{
			{Content: m.renderRoutes(lW, topH), Width: lW},
			{Content: m.renderProviders(rW, topH), Width: rW},
		},
		Width: width, Gap: 1,
	}.View()
	bot := ui.Columns{
		Panes: []ui.Pane{
			{Content: m.renderSparklines(lW, botH), Width: lW},
			{Content: m.renderRecent(rW, botH), Width: rW},
		},
		Width: width, Gap: 1,
	}.View()
	return ui.Stack(top, bot)
}

func (m inferenceScreen) renderRoutes(width, height int) string {
	widths := ui.TableColumnWidths(width, false,
		ui.Track{Frac: 0.26, Min: 8, Max: 22},
		ui.Track{Frac: 0.04, Min: 1, Max: 1},
		ui.Track{Frac: 0.18, Min: 8, Max: 14},
		ui.Track{Frac: 0.10, Min: 4, Max: 7},
		ui.Track{Frac: 0.42, Min: 10},
	)
	cols := []ui.Column{
		{Title: "alias", Width: widths[0]},
		{Title: "→", Width: widths[1]},
		{Title: "provider", Width: widths[2]},
		{Title: "cap", Width: widths[3]},
		{Title: "model", Width: widths[4]},
	}
	rows := make([]ui.Row, 0, len(m.snap.Routes))
	for _, r := range m.snap.Routes {
		capability := r.Capability
		if capability == "" {
			capability = "chat"
		}
		rows = append(rows, ui.Row{r.Alias, "→", string(r.ProviderID), capability, r.Model})
	}
	body := ui.Table{Columns: cols, Rows: rows, Selected: m.routeIdx, Empty: "no routes"}.View()
	if r := m.selectedRoute(); r != nil {
		detail := fmt.Sprintf("selected: %s -> %s · model %s", r.Alias, r.ProviderID, r.Model)
		if r.TimeoutSec > 0 {
			detail += fmt.Sprintf(" · timeout %ds", r.TimeoutSec)
		}
		body += "\n" + ui.Muted(ui.FitText(detail, ui.PanelInnerWidth(width)))
	}
	return ui.Panel{Title: "Routes", TitleRule: true, Body: body, Width: width, Height: height, Focused: m.focus == focusRoutes}.View()
}

func (m inferenceScreen) renderProviders(width, height int) string {
	inner := ui.PanelInnerWidth(width)
	compact := inner < 66
	var widths []int
	var cols []ui.Column
	if compact {
		widths = ui.TableColumnWidths(width, true,
			ui.Track{Frac: 0.12, Min: 5, Max: 7},
			ui.Track{Frac: 0.20, Min: 7, Max: 16},
			ui.Track{Frac: 0.42, Min: 10},
			ui.Track{Frac: 0.26, Min: 14, Max: 18},
		)
		cols = []ui.Column{
			{Title: "status", Width: widths[0]},
			{Title: "name", Width: widths[1]},
			{Title: "endpoint", Width: widths[2]},
			{Title: "key", Width: widths[3]},
		}
	} else {
		widths = ui.TableColumnWidths(width, true,
			ui.Track{Frac: 0.10, Min: 5, Max: 7},
			ui.Track{Frac: 0.18, Min: 7, Max: 16},
			ui.Track{Frac: 0.34, Min: 8, Max: 26},
			ui.Track{Frac: 0.22, Min: 7, Max: 18},
			ui.Track{Frac: 0.08, Min: 4, Max: 6},
			ui.Track{Frac: 0.08, Min: 5, Max: 6},
		)
		cols = []ui.Column{
			{Title: "status", Width: widths[0]},
			{Title: "name", Width: widths[1]},
			{Title: "endpoint", Width: widths[2]},
			{Title: "key", Width: widths[3]},
			{Title: "models", Width: widths[4]},
			{Title: "p50", Width: widths[5]},
		}
	}
	rows := make([]ui.Row, 0, len(m.snap.Providers))
	for _, p := range m.snap.Providers {
		row := ui.Row{ui.PillAt(p.Status, widths[0]), p.Name, p.Endpoint, p.KeyLabel}
		if !compact {
			row = append(row, fmt.Sprintf("%d", len(p.Models)), fmt.Sprintf("%dms", p.P50ms))
		}
		rows = append(rows, row)
	}
	body := ui.Table{Columns: cols, Rows: rows, Selected: m.provIdx, Cursor: true, Empty: "no providers"}.View()

	if p := m.selectedProvider(); p != nil {
		models := strings.Join(p.Models, ", ")
		if models == "" {
			models = "-"
		}
		providerType := p.Type
		if providerType == "" {
			providerType = "-"
		}
		body += "\n" + ui.Muted(fmt.Sprintf("type: %s · models: %s", providerType, ui.FitText(models, maxInt(1, inner-16))))
		body += "\n" + ui.Muted(fmt.Sprintf("req/s %.1f · err %.2f%% · last 60s", p.ReqPerSec, p.ErrRate))
		switch p.Status {
		case "missing":
			body += "\n" + ui.Warning(ui.FitText("TUI process missing "+keyEnvName(p.KeyLabel), width-4))
		case "error":
			body += "\n" + ui.Danger("provider configuration error")
		}
	}
	return ui.Panel{Title: "Providers", TitleRule: true, Body: body, Width: width, Height: height, Focused: m.focus == focusProviders}.View()
}

func (m inferenceScreen) renderSparklines(width, height int) string {
	metrics, scope := m.metricsForSelectedRoute()
	recent := m.recentForSelectedRoute()
	metrics = metricWindow(metrics, m.snap.Now)
	s := summarize(metrics, recent)
	inner := ui.PanelInnerWidth(width)
	bodyRows := maxInt(1, height-3)
	showSummary := bodyRows >= 8
	nonChartRows := 1
	if showSummary {
		nonChartRows++
	}
	chartRows := maxInt(2, bodyRows-nonChartRows)
	latencyRows := maxInt(1, chartRows/2)
	trafficRows := maxInt(1, chartRows-latencyRows)
	labelWidth := len("traffic")
	chartWidth := maxInt(1, inner-labelWidth-1)

	var body strings.Builder
	if showSummary {
		body.WriteString(ui.Plain(ui.FitText(
			fmt.Sprintf("%d req · %.2f r/s · %d err · %.2f%% · %s", s.Total, s.ReqPerSec, s.Errs, s.ErrPct, s.Freshness),
			inner,
		)))
		body.WriteString("\n")
	}
	body.WriteString(ui.Muted(ui.FitText(
		fmt.Sprintf("p50 %s · p95 %s · max %s · peak %.0f/s", fmtMS(s.P50), fmtMS(s.P95), fmtMS(s.MaxLat), s.MaxReq),
		inner,
	)))
	body.WriteString("\n")
	body.WriteString(renderSparklineRow("latency", ui.BrailleSparkline(s.Latency, chartWidth, latencyRows, ui.AccentStyle), labelWidth, ui.Accent))
	body.WriteString("\n")
	body.WriteString(renderSparklineRow("traffic", ui.Sparkline(s.Traffic, chartWidth, trafficRows, ui.StatusOkStyle), labelWidth, ui.Success))
	return ui.Panel{Title: ui.FitText("Live Metrics · "+scope+" · last 60s", inner), Body: body.String(), Width: width, Height: height}.View()
}

func renderSparklineRow(label, chart string, labelWidth int, labelStyle func(string) string) string {
	lines := strings.Split(chart, "\n")
	for i := range lines {
		prefix := strings.Repeat(" ", labelWidth) + " "
		if i == 0 {
			prefix = labelStyle(ui.Pad(label, labelWidth)) + " "
		}
		lines[i] = prefix + lines[i]
	}
	return strings.Join(lines, "\n")
}

func (m inferenceScreen) renderRecent(width, height int) string {
	recent := m.recentForSelectedRoute()
	title := "Recent Requests"
	if alias := m.SelectedRouteAlias(); alias != "" {
		title += " · " + alias
	}
	inner := ui.PanelInnerWidth(width)
	maxRows := maxInt(1, height-5)
	start := 0
	if len(recent) > maxRows {
		start = len(recent) - maxRows
	}

	widths := ui.TableColumnWidths(width, true,
		ui.Track{Frac: 0.16, Min: 8, Max: 8},
		ui.Track{Frac: 0.10, Min: 4, Max: 5},
		ui.Track{Frac: 0.25, Min: 8, Max: 18},
		ui.Track{Frac: 0.13, Min: 6, Max: 7},
		ui.Track{Frac: 0.36, Min: 8},
	)
	cols := []ui.Column{
		{Title: "time", Width: widths[0]},
		{Title: "st", Width: widths[1]},
		{Title: "route", Width: widths[2]},
		{Title: "lat", Width: widths[3]},
		{Title: "model", Width: widths[4]},
	}
	rows := make([]ui.Row, 0, len(recent)-start)
	for i := len(recent) - 1; i >= start; i-- {
		r := recent[i]
		rows = append(rows, ui.Row{
			r.Time.Format("15:04:05"),
			ui.PillAt(r.Status, widths[1]),
			r.Alias,
			fmtMS(r.LatMS),
			compactModel(r.Model),
		})
	}

	var body strings.Builder
	if len(recent) == 0 {
		body.WriteString(ui.Muted("  (no requests yet)"))
	} else {
		body.WriteString(ui.Table{Columns: cols, Rows: rows, Selected: -1, Cursor: true}.View())
	}
	if len(recent) > 0 && height > 8 {
		latest := recent[len(recent)-1]
		detail := fmt.Sprintf("latest: %s %s · %s · %s · %s",
			orFallback(latest.Method, "POST"),
			orFallback(latest.Path, "/chat/completions"),
			orFallback(latest.Status, "-"),
			fmtMS(latest.LatMS),
			orFallback(latest.Model, "-"),
		)
		body.WriteString("\n")
		body.WriteString(ui.Muted(ui.FitText(detail, inner)))
	}
	return ui.Panel{Title: ui.FitText(title, inner), TitleRule: true, Body: strings.TrimRight(body.String(), "\n"), Width: width, Height: height}.View()
}

// Overlay is the form/wizard card shown when one is active.
func (m inferenceScreen) Overlay() string {
	if m.hasWizard {
		return ui.NewModalWizard(m.wizard).Card()
	}
	if !m.hasForm {
		return ""
	}
	var suffix string
	if status := m.renderStatusLine(72); status != "" {
		suffix = status
	}
	return ui.NewModalForm(m.form, ui.WithModalFormSuffix(suffix)).Card()
}

// StatusLine returns a one-line operator update for the app footer.
func (m inferenceScreen) StatusLine(width int) string { return m.renderStatusLine(width) }

func (m inferenceScreen) renderStatusLine(width int) string {
	if width <= 0 {
		return ""
	}
	if m.toast != "" && time.Since(m.toastTS) < 4*time.Second {
		return ui.Accent("  » " + ui.FitText(m.toast, width-4))
	}
	if m.snap.RouterHealth != "" {
		return ui.Warning("  » " + ui.FitText(m.snap.RouterHealth, width-4))
	}
	if line, ok := m.latestInferenceLog(); ok {
		tone := ui.ToneMuted
		switch line.Level {
		case state.LogError:
			tone = ui.ToneDanger
		case state.LogWarn:
			tone = ui.ToneWarning
		case state.LogInfo:
			tone = ui.ToneInfo
		}
		return ui.Text("  » "+ui.FitText("latest inference: "+termtext.Escape(line.Msg), width-4), tone)
	}
	if m.snap.AuthStatus == "missing key" {
		return ui.Warning("  » " + ui.FitText("TUI process is missing a provider key; route tests may still work only if the router has it", width-4))
	}
	return ""
}

func (m inferenceScreen) latestInferenceLog() (state.LogLine, bool) {
	now := m.snap.Now
	if now.IsZero() {
		now = time.Now().UTC()
	}
	for i := len(m.snap.Logs) - 1; i >= 0; i-- {
		line := m.snap.Logs[i]
		if line.Source != state.SourceInference {
			continue
		}
		if line.Level == state.LogError || line.Level == state.LogWarn || now.Sub(line.Time) < 45*time.Second {
			return line, true
		}
	}
	return state.LogLine{}, false
}

// ---- forms ----

func routeAddFields() []ui.Field {
	return []ui.Field{
		routeAliasField(),
		{Label: "Provider", Key: "provider", Placeholder: providerNamePlaceholder, Required: true},
		routeModelField(),
		routeTimeoutField(),
	}
}

func routeUpdateFields() []ui.Field {
	return []ui.Field{
		{Label: "Current alias", Key: "old_alias", Placeholder: "noca/planning", Required: true},
		routeAliasField(),
		{Label: "Provider", Key: "provider", Placeholder: providerNamePlaceholder, Required: true},
		routeModelField(),
		routeTimeoutField(),
	}
}

func routeAliasField() ui.Field {
	return ui.Field{Label: "Alias", Key: "alias", Placeholder: "noca/...", Required: true}
}

func routeModelField() ui.Field {
	return ui.Field{Label: "Model (provider-side)", Key: "model", Placeholder: "cua-vl-72b", Required: true}
}

func routeTimeoutField() ui.Field {
	return ui.Field{Label: "Timeout seconds", Key: "timeout", Placeholder: "60", Initial: "60", Required: true}
}

func (m inferenceScreen) editRouteForm(r state.Route) ui.Form {
	providers := providerNames(m.snap.Providers)
	timeout := r.TimeoutSec
	if timeout <= 0 {
		timeout = 60
	}
	capability := r.Capability
	if capability == "" {
		capability = "chat"
	}
	return ui.NewForm("Edit Route", []ui.Field{
		{Label: "Alias", Key: "alias", Placeholder: "noca/…", Required: true, Initial: r.Alias},
		{Label: "Provider", Key: "provider", Placeholder: strings.Join(providers, "|"), Required: true, Initial: string(r.ProviderID), Options: providers},
		{Label: "Model (provider-side)", Key: "model", Placeholder: "cua-vl-72b", Required: true, Initial: r.Model},
		{Label: "Capability", Key: "capability", Required: true, Initial: capability, Options: []string{"chat", "parser"}},
		{Label: "Timeout seconds", Key: "timeout", Placeholder: "60", Initial: strconv.Itoa(timeout), Required: true},
	})
}

func providerCreateFields() []ui.Field {
	return []ui.Field{
		{Label: "Name", Key: "name", Placeholder: "nvidia", Required: true, Initial: "nvidia"},
		{Label: "Type", Key: "type", Placeholder: strings.Join(providerTypes, "|"), Required: true, Initial: "nvidia", Options: providerTypes},
		{Label: baseURLFieldLabel, Key: "base_url", Placeholder: hostedProviderPlaceholder},
		{Label: keyEnvVarFieldLabel, Key: "key", Placeholder: "NVIDIA_API_KEY", Initial: "NVIDIA_API_KEY"},
	}
}

func providerUpdateFields() []ui.Field {
	return []ui.Field{
		{Label: "Name", Key: "name", Placeholder: providerNamePlaceholder, Required: true},
		{Label: "Type", Key: "type", Placeholder: strings.Join(providerTypes, "|"), Required: true, Initial: "nvidia", Options: providerTypes},
		{Label: baseURLFieldLabel, Key: "base_url", Placeholder: hostedProviderPlaceholder},
		{Label: keyEnvVarFieldLabel, Key: "key", Placeholder: "NVIDIA_API_KEY"},
	}
}

func (m inferenceScreen) editProviderForm(p state.Provider) ui.Form {
	t := p.Type
	if t == "" {
		t = "nvidia"
	}
	keyEnv := keyEnvName(p.KeyLabel)
	if keyEnv == "provider key" {
		keyEnv = ""
	}
	return ui.NewForm("Edit Provider · "+p.Name, []ui.Field{
		{Label: "Type", Key: "type", Placeholder: strings.Join(providerTypes, "|"), Required: true, Initial: t, Options: providerTypes},
		{Label: baseURLFieldLabel, Key: "base_url", Placeholder: hostedProviderPlaceholder, Initial: p.Endpoint},
		{Label: keyEnvVarFieldLabel, Key: "key", Placeholder: "NVIDIA_API_KEY", Initial: keyEnv},
	})
}

// ---- metrics ----

// inferenceWindow holds everything the live panel needs about a metric window.
type inferenceWindow struct {
	Latency, Traffic, Errors      []float64
	Total, Errs, P50, P95, MaxLat int
	MaxReq, ReqPerSec, ErrPct     float64
	Freshness                     string
}

// summarize aggregates router metrics + recent requests into one window of
// per-bucket series and headline numbers. It is the single source of truth
// for the live panel.
func summarize(metrics []state.InferenceMetric, recent []state.RecentRequest) inferenceWindow {
	w := inferenceWindow{
		Latency: make([]float64, len(metrics)),
		Traffic: trafficSeries(metrics, recent),
		Errors:  make([]float64, len(metrics)),
	}
	if len(metrics) == 0 {
		w.Freshness = "no router samples"
		return w
	}
	start := metrics[0].Time.Truncate(time.Second)
	end := inferenceWindowEnd(metrics)
	windowStart := end.Add(-60 * time.Second)

	applyRecentLatency(w.Latency, recent, start)
	totalF, errF := applyMetricSummary(&w, metrics)
	trafficTotal := applyTrafficSummary(&w)
	if trafficTotal > 0 {
		totalF = trafficTotal
	}
	w.Total = int(totalF + 0.5)
	w.Errs = int(errF + 0.5)

	lats, lastTraffic := recentLatencySummary(recent, windowStart, &w)
	if len(lats) == 0 {
		lats = metricLatencyFallback(metrics, &w)
	}
	w.P50, w.P95 = percentile(lats, 0.50), percentile(lats, 0.95)
	w.ReqPerSec = totalF / float64(len(metrics))
	if w.Total > 0 {
		w.ErrPct = float64(w.Errs) * 100 / float64(w.Total)
	}
	w.Freshness = inferenceFreshness(lastTraffic, windowStart, end)
	return w
}

func inferenceWindowEnd(metrics []state.InferenceMetric) time.Time {
	end := metrics[len(metrics)-1].Time
	if end.IsZero() {
		return time.Now()
	}
	return end
}

func applyRecentLatency(latency []float64, recent []state.RecentRequest, start time.Time) {
	for _, request := range recent {
		if request.Time.IsZero() || request.LatMS <= 0 {
			continue
		}
		idx := int(request.Time.Truncate(time.Second).Sub(start) / time.Second)
		if idx >= 0 && idx < len(latency) && float64(request.LatMS) > latency[idx] {
			latency[idx] = float64(request.LatMS)
		}
	}
}

func applyMetricSummary(w *inferenceWindow, metrics []state.InferenceMetric) (float64, float64) {
	total, errors := 0.0, 0.0
	for i, sample := range metrics {
		if w.Latency[i] == 0 && sample.P50 > 0 {
			w.Latency[i] = sample.P50
		}
		w.Errors[i] = sample.Err
		total += sample.ReqS
		errors += sample.ReqS * sample.Err / 100
		if sample.ReqS > w.MaxReq {
			w.MaxReq = sample.ReqS
		}
	}
	return total, errors
}

func applyTrafficSummary(w *inferenceWindow) float64 {
	total := 0.0
	for _, requests := range w.Traffic {
		total += requests
		if requests > w.MaxReq {
			w.MaxReq = requests
		}
	}
	return total
}

func recentLatencySummary(recent []state.RecentRequest, windowStart time.Time, w *inferenceWindow) ([]int, time.Time) {
	latencies := make([]int, 0, len(recent))
	var lastTraffic time.Time
	for _, request := range recent {
		if !request.Time.IsZero() {
			if lastTraffic.IsZero() || request.Time.After(lastTraffic) {
				lastTraffic = request.Time
			}
			if request.Time.Before(windowStart) {
				continue
			}
		}
		if request.LatMS > 0 {
			latencies = append(latencies, request.LatMS)
			if request.LatMS > w.MaxLat {
				w.MaxLat = request.LatMS
			}
		}
	}
	return latencies, lastTraffic
}

func metricLatencyFallback(metrics []state.InferenceMetric, w *inferenceWindow) []int {
	latencies := make([]int, 0, len(metrics))
	for _, sample := range metrics {
		if sample.P50 > 0 {
			latency := int(sample.P50)
			latencies = append(latencies, latency)
			if latency > w.MaxLat {
				w.MaxLat = latency
			}
		}
	}
	return latencies
}

func inferenceFreshness(lastTraffic, windowStart, end time.Time) string {
	switch {
	case lastTraffic.IsZero():
		return "no traffic observed"
	case lastTraffic.Before(windowStart):
		return "idle · last request " + agoWithSuffix(end.Sub(lastTraffic))
	default:
		return "active · last request " + agoWithSuffix(end.Sub(lastTraffic))
	}
}

// trafficSeries returns per-bucket request counts. When recent has data it
// drives the buckets; otherwise we fall back to the router's ReqS samples.
func trafficSeries(metrics []state.InferenceMetric, recent []state.RecentRequest) []float64 {
	series := make([]float64, len(metrics))
	if len(metrics) == 0 {
		return series
	}
	start := metrics[0].Time.Truncate(time.Second)
	hasRecent := false
	for _, r := range recent {
		if r.Time.IsZero() {
			continue
		}
		idx := int(r.Time.Truncate(time.Second).Sub(start) / time.Second)
		if idx < 0 || idx >= len(series) {
			continue
		}
		series[idx]++
		hasRecent = true
	}
	if hasRecent {
		return series
	}
	for i, s := range metrics {
		series[i] = s.ReqS
	}
	return series
}

func metricWindow(metrics []state.InferenceMetric, now time.Time) []state.InferenceMetric {
	out := anchorWindow(now)
	start := out[0].Time.Truncate(time.Second)
	for _, sample := range metrics {
		idx := int(sample.Time.Truncate(time.Second).Sub(start) / time.Second)
		if idx < 0 || idx >= len(out) {
			continue
		}
		out[idx].ReqS += sample.ReqS
		if sample.P50 > out[idx].P50 {
			out[idx].P50 = sample.P50
		}
		if sample.Err > out[idx].Err {
			out[idx].Err = sample.Err
		}
	}
	return out
}

// anchorWindow returns a 64-second placeholder timeline so chart axes render
// even before the router publishes any samples.
func anchorWindow(t time.Time) []state.InferenceMetric {
	if t.IsZero() {
		t = time.Now()
	}
	t = t.Truncate(time.Second)
	const n = 64
	out := make([]state.InferenceMetric, n)
	start := t.Add(-(n - 1) * time.Second)
	for i := range out {
		out[i].Time = start.Add(time.Duration(i) * time.Second)
	}
	return out
}

// ---- selection / lookups ----

func (m inferenceScreen) selectedRoute() *state.Route {
	if m.routeIdx >= len(m.snap.Routes) {
		return nil
	}
	r := m.snap.Routes[m.routeIdx]
	return &r
}

func (m inferenceScreen) selectedProvider() *state.Provider {
	if m.provIdx >= len(m.snap.Providers) {
		return nil
	}
	p := m.snap.Providers[m.provIdx]
	return &p
}

func (m inferenceScreen) providerExists(name string) bool {
	name = strings.TrimSpace(name)
	for _, p := range m.snap.Providers {
		if p.Name == name {
			return true
		}
	}
	return false
}

func (m inferenceScreen) metricsForSelectedRoute() ([]state.InferenceMetric, string) {
	alias := m.SelectedRouteAlias()
	if alias == "" {
		return m.snap.Metrics, "all routes"
	}
	return m.snap.RouteMetrics[alias], alias
}

func (m inferenceScreen) recentForSelectedRoute() []state.RecentRequest {
	alias := m.SelectedRouteAlias()
	if alias == "" {
		return m.snap.Recent
	}
	out := make([]state.RecentRequest, 0, len(m.snap.Recent))
	for _, r := range m.snap.Recent {
		if r.Alias == alias {
			out = append(out, r)
		}
	}
	return out
}

// ---- toast / confirm ----

func (m *inferenceScreen) setToast(s string) {
	m.toast = s
	m.toastTS = time.Now()
}

func (m *inferenceScreen) clearConfirm() {
	m.confirm = ""
	m.confirmTS = time.Time{}
}

func (m inferenceScreen) confirmActive() bool {
	return m.confirm != "" && time.Since(m.confirmTS) < 4*time.Second
}

// ---- small helpers ----

func providerNames(providers []state.Provider) []string {
	out := make([]string, 0, len(providers))
	for _, p := range providers {
		if name := strings.TrimSpace(p.Name); name != "" {
			out = append(out, name)
		}
	}
	sort.Strings(out)
	return out
}

func keyEnvName(label string) string {
	label = strings.TrimSpace(label)
	if label == "" || label == "-" {
		return "provider key"
	}
	if i := strings.Index(label, ":"); i >= 0 {
		return label[:i]
	}
	return label
}

func parseTimeout(raw string) (int, error) {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return 60, nil
	}
	n, err := strconv.Atoi(raw)
	if err != nil || n <= 0 {
		return 0, fmt.Errorf("timeout must be a positive number of seconds")
	}
	return n, nil
}

func percentile(values []int, q float64) int {
	if len(values) == 0 {
		return 0
	}
	sorted := append([]int(nil), values...)
	sort.Ints(sorted)
	idx := int(float64(len(sorted))*q+0.999) - 1
	if idx < 0 {
		idx = 0
	}
	if idx >= len(sorted) {
		idx = len(sorted) - 1
	}
	return sorted[idx]
}

func fmtMS(ms int) string {
	switch {
	case ms <= 0:
		return "0ms"
	case ms < 1000:
		return fmt.Sprintf("%dms", ms)
	default:
		return fmt.Sprintf("%.2fs", float64(ms)/1000)
	}
}

func ago(d time.Duration) string {
	if d < 0 {
		d = 0
	}
	switch {
	case d < time.Second:
		return "now"
	case d < time.Minute:
		return fmt.Sprintf("%ds", int(d.Seconds()))
	case d < time.Hour:
		return fmt.Sprintf("%dm", int(d.Minutes()))
	default:
		return fmt.Sprintf("%dh", int(d.Hours()))
	}
}

func agoWithSuffix(d time.Duration) string {
	value := ago(d)
	if value == "now" {
		return value
	}
	return value + " ago"
}

func compactModel(model string) string {
	model = strings.TrimSpace(model)
	model = strings.TrimPrefix(model, "aws/anthropic/bedrock-")
	model = strings.TrimPrefix(model, "nvidia/nvidia/")
	return model
}

func orFallback(value, fallback string) string {
	if strings.TrimSpace(value) == "" {
		return fallback
	}
	return value
}

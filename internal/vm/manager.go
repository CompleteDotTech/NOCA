// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package vm

import (
	"context"
	"crypto/rand"
	"fmt"
	"net"
	"net/http"
	"strings"
	"sync"
	"time"

	"github.com/NVIDIA/NOCA/internal/config"
)

const (
	defaultCreateCPUs          = 6
	defaultCreateMemory        = "8G"
	defaultCreateDisk          = "40G"
	defaultCreateTimeout       = 20 * time.Minute
	defaultCreateDisplayOS     = "ubuntu-24.04"
	defaultCreateUsername      = "ubuntu"
	defaultSSHPort             = 22
	defaultVNCPort             = 5901
	defaultNoVNCPort           = 6080
	defaultPasswordLength      = 16
	defaultVNCPasswordLen      = defaultPasswordLength
	defaultServiceAuthTokenLen = defaultPasswordLength * 2
	defaultSSHValidateRetries  = 12
	defaultSSHValidateDelay    = 5 * time.Second
	rollbackCleanupTimeout     = 30 * time.Second
	defaultMultipassBaseName   = "noca-vm-base"
)

var (
	noVNCPortsMu sync.Mutex
	noVNCPorts   = map[string]int{}
)

type Multipass interface {
	Check(context.Context) error
	Launch(context.Context, LaunchOptions) error
	InstanceState(context.Context, string) (MultipassInstanceState, error)
	Clone(context.Context, string, string) error
	Start(context.Context, string) error
	Stop(context.Context, string) error
	WaitForCloudInit(context.Context, string) error
	Exec(context.Context, string, ...string) error
	ExecWithStdin(context.Context, string, string, ...string) error
	ExecProvisionScript(context.Context, string, string) (string, error)
	Info(context.Context, string) (MultipassInfo, error)
	Delete(context.Context, string) error
}

type SandboxLinkRecord struct {
	ID           string
	LinkedVM     string
	LinkedVMHost string
}

type SandboxLinkStore interface {
	LoadSandboxLinks() ([]SandboxLinkRecord, error)
}

type ServicePackageEnsurer interface {
	Ensure(context.Context, string, string) (ServicePackageRef, error)
}

type ProgressServicePackageEnsurer interface {
	EnsureWithProgress(context.Context, string, string, ServicePackageProgressFunc) (ServicePackageRef, error)
}

type ServiceInstaller interface {
	Install(context.Context, InstallOptions) error
}

type ServiceAuthRefresher interface {
	RefreshServiceAuth(context.Context, ServiceAuthOptions) error
}

type ServiceStatusChecker interface {
	ServicesActive(context.Context, ServiceStatusOptions) (bool, error)
}

type ServiceLifecycleController interface {
	RestartServices(context.Context, ServiceLifecycleOptions) (ServiceLifecycleStatus, error)
	ObserveServices(context.Context, ServiceLifecycleOptions) (ServiceLifecycleStatus, error)
	StartServices(context.Context, ServiceLifecycleOptions) (ServiceLifecycleStatus, error)
	StopServices(context.Context, ServiceLifecycleOptions) (ServiceLifecycleStatus, error)
}

type Manager struct {
	Store                   *Store
	Multipass               Multipass
	SandboxLinkStore        SandboxLinkStore
	UnlinkSandbox           func(context.Context, string) error
	Validator               Validator
	DesktopProvisioner      DesktopProvisioner
	PlatformDetector        PlatformDetector
	ServicePackages         ServicePackageEnsurer
	ServiceInstaller        ServiceInstaller
	ServiceStatusChecker    ServiceStatusChecker
	ServiceController       ServiceLifecycleController
	Now                     func() time.Time
	PerformanceNow          func() time.Time
	IDGenerator             func() string
	PasswordGenerator       func() string
	VNCPassword             string
	SSHValidationAttempts   int
	SSHValidationRetryDelay time.Duration
}

func NewManager(store *Store, multipass Multipass, validator Validator) *Manager {
	if validator == nil {
		validator = SSHValidator{Timeout: 30 * time.Second}
	}
	return &Manager{
		Store:                   store,
		Multipass:               multipass,
		Validator:               validator,
		DesktopProvisioner:      SSHDesktopProvisioner{},
		PlatformDetector:        SSHPlatformDetector{},
		ServicePackages:         defaultServicePackages(),
		ServiceInstaller:        NewRemoteServiceInstaller(),
		ServiceStatusChecker:    NewRemoteServiceInstaller(),
		ServiceController:       NewRemoteServiceInstaller(),
		Now:                     time.Now,
		IDGenerator:             func() string { return fmt.Sprintf("vm-%d", time.Now().UnixNano()) },
		PasswordGenerator:       func() string { return randomSecret(defaultPasswordLength) },
		SSHValidationAttempts:   defaultSSHValidateRetries,
		SSHValidationRetryDelay: defaultSSHValidateDelay,
	}
}

func defaultServicePackages() ServicePackageManager {
	return ServicePackageManager{
		CacheDir:      config.ServicePackagesCacheDir(),
		ReleaseAPIURL: DefaultServiceReleaseAPIURL,
		HTTPClient:    &http.Client{Timeout: ServicePackageHTTPTimeout},
	}
}

func randomSecret(length int) string {
	const alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"

	buf := make([]byte, length)
	if _, err := rand.Read(buf); err != nil {
		return fmt.Sprintf("noca-%d", time.Now().UnixNano())
	}
	for i := range buf {
		buf[i] = alphabet[int(buf[i])%len(alphabet)]
	}
	return string(buf)
}

func formatCreatePerformanceDuration(duration time.Duration) string {
	if duration <= 0 {
		return "0s"
	}
	rounded := duration.Round(100 * time.Millisecond)
	if rounded == 0 {
		return "<100ms"
	}
	return rounded.String()
}

func (m *Manager) Create(ctx context.Context, opts CreateOptions) (Record, error) {
	progress := newCreateProgressReporter(opts.Progress)
	performanceNow, err := m.prepareCreateManager()
	if err != nil {
		return Record{}, err
	}

	progress(CreateProgressMilestone, CreateProgressStageCheckMultipass, "checking Multipass availability")
	if err := m.Multipass.Check(ctx); err != nil {
		return Record{}, err
	}

	workflow := newVMCreateWorkflow(m, opts, progress, performanceNow)
	if err := workflow.initialize(ctx); err != nil {
		return Record{}, err
	}
	return workflow.run(ctx)
}
func (m *Manager) Add(ctx context.Context, opts AddOptions) (Record, error) {
	progress, detail := newAddReporters(opts)
	if err := m.prepareAddManager(); err != nil {
		return Record{}, err
	}
	return newVMAddWorkflow(m, opts, progress, detail).run(ctx)
}
func (m *Manager) Remove(ctx context.Context, id string) error {
	return m.removeOrDestroy(ctx, id, false)
}

func (m *Manager) Destroy(ctx context.Context, id string) error {
	return m.removeOrDestroy(ctx, id, true)
}

func (m *Manager) removeOrDestroy(ctx context.Context, id string, destroyInstance bool) error {
	if m == nil {
		return fmt.Errorf("manager is required")
	}
	if m.Store == nil {
		return fmt.Errorf("store is required")
	}
	record, err := m.Store.Get(id)
	if err != nil {
		return err
	}
	if ctx == nil {
		ctx = context.Background()
	}

	if err := m.cleanupLinkedSandboxes(ctx, record.ID); err != nil {
		return err
	}

	if destroyInstance && record.Kind == KindMultipass {
		if m.Multipass == nil {
			return fmt.Errorf("multipass client is required")
		}
		instanceName := recordMultipassInstanceName(record)
		if instanceName == "" {
			return fmt.Errorf("multipass instance name is required")
		}
		if err := m.Multipass.Delete(ctx, instanceName); err != nil && !isMissingMultipassInstanceError(err) {
			return err
		}
	}
	if err := deleteServiceTLSCA(record.ID); err != nil {
		return err
	}
	return m.Store.Delete(id)
}

func recordMultipassInstanceName(record Record) string {
	if record.Multipass != nil && record.Multipass.InstanceName != "" {
		return record.Multipass.InstanceName
	}
	if record.DisplayName != "" {
		return record.DisplayName
	}
	return record.ID
}

func (m *Manager) cleanupLinkedSandboxes(ctx context.Context, vmID string) error {
	if m.SandboxLinkStore == nil {
		return nil
	}
	if m.UnlinkSandbox == nil {
		return fmt.Errorf("sandbox unlinker is required")
	}

	sandboxRecords, err := m.SandboxLinkStore.LoadSandboxLinks()
	if err != nil {
		return err
	}
	for _, record := range sandboxRecords {
		if record.LinkedVM != vmID {
			continue
		}
		// The callback owns config, policy and registry cleanup as one unlink
		// operation. Never write a stale registry snapshot after it returns.
		if err := m.UnlinkSandbox(ctx, record.ID); err != nil {
			return fmt.Errorf("unlink sandbox %s before removing VM %s: %w", record.ID, vmID, err)
		}
	}
	return nil
}

func (m *Manager) List(_ context.Context) ([]Record, error) {
	if m == nil || m.Store == nil {
		return nil, fmt.Errorf("store is required")
	}
	return m.Store.List()
}

func desktopWebURL(host string) string {
	if host == "" {
		return ""
	}
	return fmt.Sprintf("http://%s:%d/vnc.html?autoconnect=true&resize=scale", host, defaultNoVNCPort)
}

func desktopWebURLForKind(kind Kind, id, host string) string {
	if kind == KindMultipass {
		return MultipassDesktopWebURL(id)
	}
	return desktopWebURL(host)
}

func MultipassDesktopWebURL(id string) string {
	port := MultipassNoVNCLocalPort(id)
	if port <= 0 {
		return ""
	}
	return fmt.Sprintf("http://127.0.0.1:%d/vnc.html?autoconnect=true&resize=scale", port)
}

func MultipassNoVNCLocalPort(id string) int {
	port, err := AllocateNoVNCPortForID(id)
	if err != nil {
		return 0
	}
	return port
}

func AllocateNoVNCPortForID(id string) (int, error) {
	id = strings.TrimSpace(id)
	if id == "" {
		return 0, fmt.Errorf("allocate noVNC local port: vm id is required")
	}

	noVNCPortsMu.Lock()
	defer noVNCPortsMu.Unlock()
	if port := noVNCPorts[id]; port > 0 {
		return port, nil
	}

	for range 20 {
		ln, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			return 0, fmt.Errorf("allocate noVNC local port for %s: %w", id, err)
		}
		addr, ok := ln.Addr().(*net.TCPAddr)
		closeErr := ln.Close()
		if !ok || addr.Port <= 0 || addr.Port > 65535 {
			return 0, fmt.Errorf("allocate noVNC local port for %s: unexpected listener address %s", id, ln.Addr())
		}
		if closeErr != nil {
			return 0, fmt.Errorf("allocate noVNC local port for %s: close probe listener: %w", id, closeErr)
		}
		if noVNCPortAllocated(addr.Port) {
			continue
		}
		noVNCPorts[id] = addr.Port
		return addr.Port, nil
	}
	return 0, fmt.Errorf("allocate noVNC local port for %s: exhausted unique port attempts", id)
}

func noVNCPortAllocated(port int) bool {
	for _, allocated := range noVNCPorts {
		if allocated == port {
			return true
		}
	}
	return false
}

func guestPasswordSetupCommand(username, password string) string {
	return fmt.Sprintf("echo '%s:%s' | sudo chpasswd", username, password)
}

func guestSSHPasswordAuthCommand() string {
	return "sudo install -d -m 0755 /etc/ssh/sshd_config.d && sudo rm -f /etc/ssh/sshd_config.d/99-noca-password-auth.conf && printf '%s\\n' 'PasswordAuthentication yes' 'KbdInteractiveAuthentication yes' " +
		shellQuote("Ciphers "+managedSSHCiphers) + " " +
		shellQuote("KexAlgorithms "+managedSSHKEX) + " " +
		shellQuote("MACs "+managedSSHMACs) +
		" | sudo tee /etc/ssh/sshd_config.d/00-noca-password-auth.conf >/dev/null && sudo sshd -t && sudo systemctl restart ssh"
}
func (m *Manager) validateSSHConnectivity(ctx context.Context, progress func(CreateProgressKind, CreateProgressStage, string), host string, port int, username, password string) error {
	var lastErr error
	for attempt := 1; attempt <= m.SSHValidationAttempts; attempt++ {
		if err := m.Validator.Validate(ctx, host, port, username, password); err == nil {
			return nil
		} else {
			lastErr = err
		}

		if attempt == m.SSHValidationAttempts {
			break
		}
		progress(CreateProgressDetail, CreateProgressStageValidateSSH, fmt.Sprintf("ssh validation attempt %d/%d failed: %v; retrying", attempt, m.SSHValidationAttempts, lastErr))
		if err := sleepContext(ctx, m.SSHValidationRetryDelay); err != nil {
			return err
		}
	}
	return lastErr
}

func sleepContext(ctx context.Context, delay time.Duration) error {
	if delay <= 0 {
		return nil
	}
	timer := time.NewTimer(delay)
	defer timer.Stop()
	select {
	case <-timer.C:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

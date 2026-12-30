// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package vm

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/NVIDIA/NOCA/internal/strutil"
)

type createProgressReporter func(CreateProgressKind, CreateProgressStage, string)

type vmCreateWorkflow struct {
	manager                  *Manager
	progress                 createProgressReporter
	performanceNow           func() time.Time
	requestedServicesVersion string
	finalID                  string
	id                       string
	username                 string
	password                 string
	vncPassword              string
	serviceAuthToken         string
	now                      time.Time
	baseExists               bool
	launchStarted            bool
	baseCreationStarted      time.Time
	baseCreationDuration     time.Duration
	baseCreationComplete     bool
	cloneDuration            time.Duration
	startCloneDuration       time.Duration
	info                     MultipassInfo
	connection               SSHConnectionInfo
	platform                 string
	serviceTLS               *ServiceTLSMaterial
}

func newCreateProgressReporter(callback CreateProgressFunc) createProgressReporter {
	return func(kind CreateProgressKind, stage CreateProgressStage, message string) {
		if callback != nil {
			callback(CreateProgressEvent{Kind: kind, Stage: stage, Message: message})
		}
	}
}

func (m *Manager) prepareCreateManager() (func() time.Time, error) {
	if m == nil {
		return nil, fmt.Errorf("manager is required")
	}
	if m.Store == nil {
		return nil, fmt.Errorf("store is required")
	}
	if m.Multipass == nil {
		return nil, fmt.Errorf("multipass client is required")
	}
	if m.Validator == nil {
		return nil, fmt.Errorf("validator is required")
	}
	if m.Now == nil {
		m.Now = time.Now
	}
	performanceNow := m.PerformanceNow
	if performanceNow == nil {
		performanceNow = time.Now
	}
	if m.IDGenerator == nil {
		m.IDGenerator = func() string { return fmt.Sprintf("vm-%d", time.Now().UnixNano()) }
	}
	if m.PasswordGenerator == nil {
		m.PasswordGenerator = func() string { return randomSecret(defaultPasswordLength) }
	}
	if m.SSHValidationAttempts <= 0 {
		m.SSHValidationAttempts = defaultSSHValidateRetries
	}
	if m.SSHValidationRetryDelay < 0 {
		m.SSHValidationRetryDelay = 0
	}
	return performanceNow, nil
}

func newVMCreateWorkflow(m *Manager, opts CreateOptions, progress createProgressReporter, performanceNow func() time.Time) *vmCreateWorkflow {
	requestedServicesVersion := strings.TrimSpace(opts.NOCAServicesVersion)
	finalID := m.IDGenerator()
	username := defaultCreateUsername
	password := m.PasswordGenerator()
	vncPassword := m.VNCPassword
	if vncPassword == "" {
		vncPassword = m.PasswordGenerator()
	}
	serviceAuthToken := randomSecret(defaultServiceAuthTokenLen)
	now := m.Now()
	return &vmCreateWorkflow{
		manager:                  m,
		progress:                 progress,
		performanceNow:           performanceNow,
		requestedServicesVersion: requestedServicesVersion,
		finalID:                  finalID,
		id:                       defaultMultipassBaseName,
		username:                 username,
		password:                 password,
		vncPassword:              vncPassword,
		serviceAuthToken:         serviceAuthToken,
		now:                      now,
	}
}

func (w *vmCreateWorkflow) initialize(ctx context.Context) error {
	if err := w.manager.Store.EnsureNameAvailable(w.finalID, ""); err != nil {
		return err
	}

	baseState, err := w.manager.Multipass.InstanceState(ctx, defaultMultipassBaseName)
	switch {
	case err == nil && baseState != MultipassStateStopped:
		return fmt.Errorf("Multipass base VM %q must be stopped before cloning; current state is %q", defaultMultipassBaseName, baseState)
	case err == nil:
		w.baseExists = true
		w.id = w.finalID
		w.progress(CreateProgressDetail, CreateProgressStageCheckMultipass, fmt.Sprintf("found stopped Multipass base VM %s", defaultMultipassBaseName))
	case isMissingMultipassInstanceError(err):
		if w.standaloneDevelopmentVM() {
			w.id = w.finalID
			w.progress(CreateProgressDetail, CreateProgressStageCheckMultipass, "No Multipass base found; provisioning a standalone development VM")
		} else {
			w.progress(CreateProgressDetail, CreateProgressStageCheckMultipass, fmt.Sprintf("Multipass base VM %s was not found; provisioning it now", defaultMultipassBaseName))
		}
	default:
		return fmt.Errorf("check Multipass base VM %q: %w", defaultMultipassBaseName, err)
	}
	if !w.baseExists {
		w.baseCreationStarted = w.performanceNow()
	}
	return nil
}

func (w *vmCreateWorkflow) run(ctx context.Context) (record Record, err error) {
	defer w.rollback(&err)

	if err = w.prepareInstance(ctx); err != nil {
		return Record{}, err
	}
	if err = w.configureGuestAccess(ctx, w.id); err != nil {
		return Record{}, err
	}
	if err = w.discoverAndValidate(ctx, w.id); err != nil {
		return Record{}, err
	}
	if err = w.prepareServiceDeployment(ctx); err != nil {
		return Record{}, err
	}
	servicesVersion, resolveExistingVersion, deployErr := w.deployServices(ctx)
	if deployErr != nil {
		return Record{}, deployErr
	}
	w.completeBaseCreation()
	if err = w.finalizeBaseClone(ctx); err != nil {
		return Record{}, err
	}
	if err = w.refreshServicesOnNewClone(ctx); err != nil {
		return Record{}, err
	}
	if resolveExistingVersion {
		servicesVersion = w.resolvedExistingServicesVersion()
	}

	record = w.buildRecord(servicesVersion)
	w.reportPerformance()
	if err = w.saveRecord(record); err != nil {
		return Record{}, err
	}
	return record, nil
}

func (w *vmCreateWorkflow) prepareInstance(ctx context.Context) error {
	if w.baseExists {
		return w.cloneStoppedBase(ctx)
	}
	return w.provisionBase(ctx)
}

func (w *vmCreateWorkflow) cloneStoppedBase(ctx context.Context) error {
	w.progress(CreateProgressStart, CreateProgressStageCloneVM, fmt.Sprintf("cloning Multipass base VM %s as %s", defaultMultipassBaseName, w.finalID))
	cloneStarted := w.performanceNow()
	if err := w.manager.Multipass.Clone(ctx, defaultMultipassBaseName, w.finalID); err != nil {
		return err
	}
	w.cloneDuration = w.performanceNow().Sub(cloneStarted)
	w.launchStarted = true
	startCloneStarted := w.performanceNow()
	if err := w.manager.Multipass.Start(ctx, w.finalID); err != nil {
		return err
	}
	w.startCloneDuration = w.performanceNow().Sub(startCloneStarted)
	w.progress(CreateProgressFinish, CreateProgressStageCloneVM, fmt.Sprintf("cloned and started Multipass VM %s", w.finalID))
	return w.configureVNCPassword(ctx, w.finalID)
}

func (w *vmCreateWorkflow) provisionBase(ctx context.Context) error {
	w.progress(CreateProgressMilestone, CreateProgressStagePrepareCloudInit, fmt.Sprintf("preparing cloud-init for %s", w.id))
	cloudInit, err := BuildCloudInit(CloudInitOptions{Username: w.username})
	if err != nil {
		return err
	}

	launchLabel := "base VM"
	if w.standaloneDevelopmentVM() {
		launchLabel = "development VM"
	}
	w.progress(CreateProgressStart, CreateProgressStageLaunchVM, fmt.Sprintf("launching Multipass %s %s (this can take several minutes on first boot)", launchLabel, w.id))
	w.launchStarted = true
	if err := w.manager.Multipass.Launch(ctx, LaunchOptions{
		Name:      w.id,
		CPUs:      defaultCreateCPUs,
		Memory:    defaultCreateMemory,
		Disk:      defaultCreateDisk,
		Timeout:   defaultCreateTimeout,
		CloudInit: cloudInit,
	}); err != nil {
		return err
	}
	w.progress(CreateProgressFinish, CreateProgressStageLaunchVM, fmt.Sprintf("launch complete for %s", w.id))
	w.progress(CreateProgressDetail, CreateProgressStageLaunchVM, fmt.Sprintf("waiting for cloud-init to finish on %s", w.id))
	if err := w.manager.Multipass.WaitForCloudInit(ctx, w.id); err != nil {
		return err
	}
	return w.provisionDesktop(ctx)
}

func (w *vmCreateWorkflow) provisionDesktop(ctx context.Context) error {
	w.progress(CreateProgressStart, CreateProgressStageProvisionGuest, fmt.Sprintf("provisioning desktop and tools inside %s (this can take several minutes)", w.id))
	opts := DesktopInstallOptions{Username: w.username, HomeDir: fmt.Sprintf("/home/%s", w.username)}
	script, err := BuildDesktopInstallScript(opts)
	if err != nil {
		return err
	}
	if err := w.runPublicDesktopScript(ctx, w.id, script); err != nil {
		return fmt.Errorf("desktop provisioning in %q: %w", w.id, err)
	}
	if err := w.installVNCPassword(ctx, w.id); err != nil {
		return err
	}
	if err := w.runPublicDesktopScript(ctx, w.id, desktopStartScript); err != nil {
		return fmt.Errorf("desktop startup in %q: %w", w.id, err)
	}
	w.progress(CreateProgressFinish, CreateProgressStageProvisionGuest, fmt.Sprintf("provisioned desktop and tools inside %s", w.id))
	return nil
}

func (w *vmCreateWorkflow) runPublicDesktopScript(ctx context.Context, id, script string) error {
	report := func(line string) { w.progress(CreateProgressDetail, CreateProgressStageProvisionGuest, line) }
	output, err := w.manager.Multipass.ExecProvisionScript(ctx, id, script)
	return reportDesktopProvision(ctx, output, err, report)
}

func (w *vmCreateWorkflow) installVNCPassword(ctx context.Context, id string) error {
	opts := DesktopInstallOptions{Username: w.username, HomeDir: fmt.Sprintf("/home/%s", w.username)}
	if err := w.manager.Multipass.ExecWithStdin(ctx, id, desktopCredentialScript(opts, w.vncPassword), "sudo", "-n", "bash", "-s"); err != nil {
		return fmt.Errorf("VNC password setup in %q failed: %w", id, err)
	}
	return nil
}

func (w *vmCreateWorkflow) configureVNCPassword(ctx context.Context, id string) error {
	if err := w.installVNCPassword(ctx, id); err != nil {
		return err
	}
	if err := w.runPublicDesktopScript(ctx, id, desktopRestartScript); err != nil {
		return fmt.Errorf("VNC restart in %q: %w", id, err)
	}
	return nil
}

func (w *vmCreateWorkflow) configureGuestAccess(ctx context.Context, id string) error {
	if err := w.manager.Multipass.ExecWithStdin(ctx, id, guestPasswordSetupCommand(w.username, w.password), "bash", "-s"); err != nil {
		return err
	}
	return w.manager.Multipass.Exec(ctx, id, "bash", "-lc", guestSSHPasswordAuthCommand())
}

func (w *vmCreateWorkflow) discoverAndValidate(ctx context.Context, id string) error {
	w.progress(CreateProgressMilestone, CreateProgressStageDiscoverIP, fmt.Sprintf("discovering IP address for %s", id))
	info, err := w.manager.Multipass.Info(ctx, id)
	if err != nil {
		return err
	}
	w.info = info
	w.progress(CreateProgressDetail, CreateProgressStageDiscoverIP, fmt.Sprintf("resolved IP address: %s", w.info.IPv4))
	w.progress(CreateProgressStart, CreateProgressStageValidateSSH, fmt.Sprintf("validating SSH connectivity to %s:%d", w.info.IPv4, defaultSSHPort))
	if err := w.manager.validateSSHConnectivity(ctx, w.progress, w.info.IPv4, defaultSSHPort, w.username, w.password); err != nil {
		return err
	}
	w.progress(CreateProgressFinish, CreateProgressStageValidateSSH, fmt.Sprintf("validated SSH connectivity to %s:%d", w.info.IPv4, defaultSSHPort))
	return nil
}

func (w *vmCreateWorkflow) prepareServiceDeployment(ctx context.Context) error {
	if w.manager.PlatformDetector == nil {
		return fmt.Errorf("platform detector is required")
	}
	if w.manager.ServicePackages == nil {
		return fmt.Errorf("service packages manager is required")
	}
	if w.manager.ServiceInstaller == nil {
		return fmt.Errorf("service installer is required")
	}

	w.connection = w.sshConnection()
	w.progress(CreateProgressMilestone, CreateProgressStageDeployServices, "detecting target platform over SSH")
	platform, err := w.manager.PlatformDetector.Detect(ctx, w.connection)
	if err != nil {
		return err
	}
	w.platform = platform
	w.progress(CreateProgressDetail, CreateProgressStageDeployServices, fmt.Sprintf("target platform detected: %s", w.platform))
	w.serviceTLS, err = generateServiceTLSMaterial(w.info.IPv4, w.manager.Now())
	if err != nil {
		return fmt.Errorf("generate service TLS certificate: %w", err)
	}
	return nil
}

func (w *vmCreateWorkflow) deployServices(ctx context.Context) (string, bool, error) {
	if isRequestedDevelopmentServiceVersion(w.requestedServicesVersion) {
		version, err := w.installServices(ctx)
		return version, false, err
	}
	active, err := w.refreshExistingServices(ctx)
	if err != nil {
		return "", false, err
	}
	if active {
		return "", true, nil
	}
	version, err := w.installServices(ctx)
	return version, false, err
}

func (w *vmCreateWorkflow) refreshExistingServices(ctx context.Context) (bool, error) {
	if w.manager.ServiceStatusChecker == nil {
		return false, nil
	}
	w.progress(CreateProgressMilestone, CreateProgressStageDeployServices, fmt.Sprintf("checking NOCA services status on %s:%d", w.info.IPv4, defaultSSHPort))
	active, err := w.manager.ServiceStatusChecker.ServicesActive(ctx, ServiceStatusOptions{
		Connection: w.connection,
		Platform:   w.platform,
	})
	if err != nil {
		return false, fmt.Errorf("check NOCA services status: %w", err)
	}
	if !active && w.baseExists {
		return w.startServicesFromStoppedBase(ctx)
	}
	if !active {
		w.progress(CreateProgressDetail, CreateProgressStageDeployServices, "NOCA services are not currently running; deployment required")
		return false, nil
	}
	w.progress(CreateProgressDetail, CreateProgressStageDeployServices, "NOCA services are already running; refreshing service auth token")
	return true, w.refreshRunningServices(ctx)
}

func (w *vmCreateWorkflow) startServicesFromStoppedBase(ctx context.Context) (bool, error) {
	w.progress(CreateProgressDetail, CreateProgressStageDeployServices, "NOCA services are not running on the cloned VM; starting the existing installation")
	refresher, ok := w.manager.ServiceInstaller.(ServiceAuthRefresher)
	if !ok {
		return false, fmt.Errorf("service installer does not support starting cloned NOCA services")
	}
	if err := refresher.RefreshServiceAuth(ctx, w.serviceAuthOptions(w.connection)); err != nil {
		return false, fmt.Errorf(
			"start NOCA services from cloned base: %w; the stopped base may use an obsolete service installation, remove %q and rerun vm create to rebuild it",
			err,
			defaultMultipassBaseName,
		)
	}
	return true, nil
}

func (w *vmCreateWorkflow) refreshRunningServices(ctx context.Context) error {
	refresher, ok := w.manager.ServiceInstaller.(ServiceAuthRefresher)
	if !ok {
		return fmt.Errorf("service installer does not support refreshing NOCA service auth")
	}
	return refresher.RefreshServiceAuth(ctx, w.serviceAuthOptions(w.connection))
}

func (w *vmCreateWorkflow) resolvedExistingServicesVersion() string {
	if shouldResolveLatestServicePackageVersion(w.requestedServicesVersion) {
		return ""
	}
	return strings.TrimPrefix(w.requestedServicesVersion, "v")
}

func (w *vmCreateWorkflow) installServices(ctx context.Context) (string, error) {
	if w.requestedServicesVersion == "" {
		w.requestedServicesVersion = "latest"
	}
	w.progress(CreateProgressMilestone, CreateProgressStageDeployServices, fmt.Sprintf("resolving NOCA services package (platform=%s, version=%s)", w.platform, w.requestedServicesVersion))
	ref, err := ensureServicePackage(ctx, w.manager.ServicePackages, w.platform, w.requestedServicesVersion, func(message string) {
		w.progress(CreateProgressDetail, CreateProgressStageDeployServices, message)
	})
	if err != nil {
		return "", err
	}
	w.progress(CreateProgressDetail, CreateProgressStageDeployServices, fmt.Sprintf("NOCA services package resolved: %s", ref.FileName))
	w.progress(CreateProgressStart, CreateProgressStageDeployServices, fmt.Sprintf("installing NOCA services package on %s:%d", w.info.IPv4, defaultSSHPort))
	if err := w.manager.ServiceInstaller.Install(ctx, InstallOptions{
		SecureCredentials: w.manager.Store.Secrets != nil,
		Connection:        w.connection,
		Package:           ref,
		ServiceAuthToken:  w.serviceAuthToken,
		ServiceTLS:        w.serviceTLS,
		Progress: func(message string) {
			w.progress(CreateProgressDetail, CreateProgressStageDeployServices, message)
		},
	}); err != nil {
		return "", err
	}
	w.progress(CreateProgressFinish, CreateProgressStageDeployServices, "NOCA services package deployed")
	return ref.Version, nil
}

func (w *vmCreateWorkflow) completeBaseCreation() {
	if w.baseExists || w.baseCreationComplete || w.standaloneDevelopmentVM() {
		return
	}
	w.baseCreationDuration = w.performanceNow().Sub(w.baseCreationStarted)
	w.baseCreationComplete = true
}

func (w *vmCreateWorkflow) finalizeBaseClone(ctx context.Context) error {
	if w.baseExists || w.standaloneDevelopmentVM() {
		return nil
	}
	w.progress(CreateProgressStart, CreateProgressStageCloneVM, fmt.Sprintf("stopping completed Multipass base VM %s", defaultMultipassBaseName))
	if err := w.manager.Multipass.Stop(ctx, defaultMultipassBaseName); err != nil {
		return err
	}
	w.launchStarted = false
	cloneStarted := w.performanceNow()
	if err := w.manager.Multipass.Clone(ctx, defaultMultipassBaseName, w.finalID); err != nil {
		return err
	}
	w.cloneDuration = w.performanceNow().Sub(cloneStarted)
	w.id = w.finalID
	w.launchStarted = true
	startCloneStarted := w.performanceNow()
	if err := w.manager.Multipass.Start(ctx, w.finalID); err != nil {
		return err
	}
	w.startCloneDuration = w.performanceNow().Sub(startCloneStarted)
	w.progress(CreateProgressFinish, CreateProgressStageCloneVM, fmt.Sprintf("cloned and started Multipass VM %s", w.finalID))
	if err := w.configureVNCPassword(ctx, w.finalID); err != nil {
		return err
	}
	if err := w.configureGuestAccess(ctx, w.finalID); err != nil {
		return err
	}
	return w.discoverAndValidate(ctx, w.finalID)
}

func (w *vmCreateWorkflow) refreshServicesOnNewClone(ctx context.Context) error {
	if w.baseExists || w.standaloneDevelopmentVM() {
		return nil
	}
	refresher, ok := w.manager.ServiceInstaller.(ServiceAuthRefresher)
	if !ok {
		return fmt.Errorf("service installer does not support starting cloned NOCA services")
	}
	serviceTLS, err := generateServiceTLSMaterial(w.info.IPv4, w.manager.Now())
	if err != nil {
		return fmt.Errorf("generate service TLS certificate for cloned VM: %w", err)
	}
	w.serviceTLS = serviceTLS
	w.progress(CreateProgressMilestone, CreateProgressStageDeployServices, fmt.Sprintf("starting NOCA services on cloned VM %s", w.id))
	return refresher.RefreshServiceAuth(ctx, w.serviceAuthOptions(w.sshConnection()))
}

func (w *vmCreateWorkflow) sshConnection() SSHConnectionInfo {
	return SSHConnectionInfo{
		Host:     w.info.IPv4,
		Port:     defaultSSHPort,
		Username: w.username,
		Password: w.password,
	}
}

func (w *vmCreateWorkflow) serviceAuthOptions(connection SSHConnectionInfo) ServiceAuthOptions {
	return ServiceAuthOptions{
		SecureCredentials: w.manager.Store.Secrets != nil,
		Connection:        connection,
		Platform:          w.platform,
		ServiceAuthToken:  w.serviceAuthToken,
		ServiceTLS:        w.serviceTLS,
		Progress: func(message string) {
			w.progress(CreateProgressDetail, CreateProgressStageDeployServices, message)
		},
	}
}

func (w *vmCreateWorkflow) buildRecord(servicesVersion string) Record {
	return Record{
		ID:                  w.id,
		Kind:                KindMultipass,
		DisplayName:         w.id,
		Address:             w.info.IPv4,
		Port:                defaultSSHPort,
		Username:            w.username,
		Password:            w.password,
		DesktopType:         "vnc",
		DesktopHost:         w.info.IPv4,
		DesktopPort:         defaultVNCPort,
		DesktopPassword:     w.vncPassword,
		DesktopWebURL:       MultipassDesktopWebURL(w.id),
		ServiceAuthToken:    w.serviceAuthToken,
		ServicePlatform:     w.platform,
		NOCAServicesVersion: servicesVersion,
		ServiceTransport:    ServiceTransportHTTPS,
		OS:                  strutil.FirstNonEmpty(w.platform, defaultCreateDisplayOS),
		Status:              StatusReady,
		CreatedAt:           w.now,
		UpdatedAt:           w.now,
		Multipass: &MultipassDetails{
			InstanceName: w.id,
			CPUs:         defaultCreateCPUs,
			Memory:       defaultCreateMemory,
			Disk:         defaultCreateDisk,
		},
	}
}

func (w *vmCreateWorkflow) saveRecord(record Record) error {
	w.progress(CreateProgressMilestone, CreateProgressStageSaveRegistry, fmt.Sprintf("saving VM %s to the local registry", w.id))
	if w.serviceTLS != nil {
		if err := saveServiceTLSCA(w.id, w.serviceTLS.CACertificate); err != nil {
			return err
		}
	}
	return w.manager.Store.Upsert(record)
}

func (w *vmCreateWorkflow) standaloneDevelopmentVM() bool {
	return !w.baseExists && isRequestedDevelopmentServiceVersion(w.requestedServicesVersion)
}

func (w *vmCreateWorkflow) reportPerformance() {
	if w.standaloneDevelopmentVM() {
		return
	}
	if w.baseExists {
		w.progress(CreateProgressStatistic, CreateProgressStagePrepareCloudInit, fmt.Sprintf("base VM creation: 0s (reused stopped %s)", defaultMultipassBaseName))
	} else {
		w.progress(CreateProgressStatistic, CreateProgressStagePrepareCloudInit, fmt.Sprintf("base VM creation: %s", formatCreatePerformanceDuration(w.baseCreationDuration)))
	}
	w.progress(CreateProgressStatistic, CreateProgressStageCloneVM, fmt.Sprintf("clone VM: %s", formatCreatePerformanceDuration(w.cloneDuration)))
	w.progress(CreateProgressStatistic, CreateProgressStageCloneVM, fmt.Sprintf("start cloned VM: %s", formatCreatePerformanceDuration(w.startCloneDuration)))
}

func (w *vmCreateWorkflow) rollback(resultErr *error) {
	if *resultErr == nil || !w.launchStarted {
		return
	}
	w.progress(CreateProgressStart, CreateProgressStageCleanupVM, fmt.Sprintf("create failed; cleaning up Multipass VM %s", w.id))
	cleanupCtx, cancel := context.WithTimeout(context.Background(), rollbackCleanupTimeout)
	defer cancel()
	if cleanupErr := w.manager.Multipass.Delete(cleanupCtx, w.id); cleanupErr != nil {
		if isMissingMultipassInstanceError(cleanupErr) {
			w.progress(CreateProgressFinish, CreateProgressStageCleanupVM, fmt.Sprintf("cleaned up Multipass VM %s", w.id))
			return
		}
		w.progress(CreateProgressDetail, CreateProgressStageCleanupVM, fmt.Sprintf("failed to clean up Multipass VM %s: %v", w.id, cleanupErr))
		*resultErr = errors.Join(*resultErr, fmt.Errorf("cleanup multipass vm %q: %w", w.id, cleanupErr))
		return
	}
	w.progress(CreateProgressFinish, CreateProgressStageCleanupVM, fmt.Sprintf("cleaned up Multipass VM %s", w.id))
}

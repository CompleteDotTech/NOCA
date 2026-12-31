// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

package vm

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/base64"
	"errors"
	"io"
	"os"
	"strings"
	"testing"
	"unicode/utf16"

	"golang.org/x/crypto/ssh"
)

func testServiceTLSMaterial() *ServiceTLSMaterial {
	return &ServiceTLSMaterial{CACertificate: "CA", ServerCertificate: "CERT", ServerPrivateKey: "KEY"}
}

func testRemoteTextUpload(context.Context, sshClient, string, string, os.FileMode) error {
	return nil
}

func TestRemoteServiceInstallerInstallLinuxRunsTarAndLauncher(t *testing.T) {
	var commands []string
	var uploadedLocalPath string
	var uploadedRemotePath string
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		UploadArchive: func(_ context.Context, _ sshClient, localPath, remotePath string) error {
			uploadedLocalPath = localPath
			uploadedRemotePath = remotePath
			return nil
		},
		RunCommand: func(_ context.Context, _ sshClient, cmd string) (string, error) {
			if strings.Contains(cmd, "NOCA_SERVICES_STOPPED=true") {
				return "NOCA_SERVICES_STOPPED=true", nil
			}
			commands = append(commands, cmd)
			return "", nil
		},
	}

	err := installer.Install(context.Background(), InstallOptions{
		Connection: SSHConnectionInfo{
			Host:     "10.0.0.20",
			Port:     22,
			Username: "ubuntu",
			Password: "secret",
		},
		ServiceAuthToken: "service-token",
		ServiceTLS:       testServiceTLSMaterial(),
		Package: ServicePackageRef{
			Platform:  "linux-x86_64",
			Version:   "0.0.60",
			FileName:  "noca-controllers-linux-x86_64-v0.0.60.tar.gz",
			LocalPath: "/tmp/archive.tgz",
		},
	})
	if err != nil {
		t.Fatalf("Install() error = %v", err)
	}
	assertLinuxServiceInstall(t, commands, uploadedLocalPath, uploadedRemotePath)
}

func assertLinuxServiceInstall(t *testing.T, commands []string, uploadedLocalPath, uploadedRemotePath string) {
	t.Helper()
	if uploadedLocalPath != "/tmp/archive.tgz" {
		t.Fatalf("uploadedLocalPath = %q, want /tmp/archive.tgz", uploadedLocalPath)
	}
	if !strings.Contains(uploadedRemotePath, "noca-controllers-linux-x86_64-v0.0.60.tar.gz") {
		t.Fatalf("uploadedRemotePath = %q, want archive name", uploadedRemotePath)
	}
	if !containsCommand(commands, "sudo -S -p '' install -d") ||
		!containsCommand(commands, `-o "$(id -u)"`) ||
		!containsCommand(commands, linuxServiceInstallRoot+"/0.0.60") {
		t.Fatalf("commands = %#v, want persistent staging directory owned by the SSH user", commands)
	}
	if !strings.HasPrefix(uploadedRemotePath, linuxServiceInstallRoot+"/0.0.60/") {
		t.Fatalf("uploadedRemotePath = %q, want persistent Linux service root", uploadedRemotePath)
	}
	if !containsCommand(commands, "tar -xzf") {
		t.Fatalf("commands = %#v, want tar extraction", commands)
	}
	if !containsCommand(commands, "./noca-host-setup.sh") {
		t.Fatalf("commands = %#v, want Linux host setup script", commands)
	}
	if !containsCommand(commands, "sudo -A -E ./noca-host-setup.sh") {
		t.Fatalf("commands = %#v, want sudo to authorize the named installer", commands)
	}
	if containsCommand(commands, "secret") {
		t.Fatal("VM SSH password must not appear in installer commands")
	}
	if !containsCommand(commands, "./run_executables.sh") {
		t.Fatalf("commands = %#v, want linux launcher", commands)
	}
	if !containsCommand(commands, "./run_executables.sh 2>&1") {
		t.Fatalf("commands = %#v, want linux launcher stdout/stderr captured", commands)
	}
	for _, forbidden := range []string{
		"PLAYWRIGHT_BROWSERS_PATH",
		"PYTHON_CMD=",
		"PYTHON_PATH=",
		"/opt/noca/python311/bin/python3.11",
		"https://www.python.org/ftp/python/3.11.15/Python-3.11.15.tgz",
		".cache/ms-playwright",
	} {
		if containsCommand(commands, forbidden) {
			t.Fatalf("commands = %#v, want no Linux Python or Playwright setup %q", commands, forbidden)
		}
	}
	if !containsCommand(commands, "8000 8001 8002") {
		t.Fatalf("commands = %#v, want service port verification", commands)
	}
	assertCommandOrder(t, commands, "sudo -S -p '' install -d", "tar -xzf", "./noca-host-setup.sh", "./run_executables.sh", "8000 8001 8002")
}

func TestRemoteServiceInstallerInstallLinuxConfiguresTLSForBrowserAndTerminal(t *testing.T) {
	var commands []string
	var uploads []string
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		UploadArchive: func(context.Context, sshClient, string, string) error { return nil },
		UploadText: func(_ context.Context, _ sshClient, remotePath, content string, _ os.FileMode) error {
			uploads = append(uploads, remotePath+":"+content)
			return nil
		},
		RunCommand: func(_ context.Context, _ sshClient, command string) (string, error) {
			if strings.Contains(command, "NOCA_SERVICES_STOPPED=true") {
				return "NOCA_SERVICES_STOPPED=true", nil
			}
			commands = append(commands, command)
			return "", nil
		},
	}
	material := &ServiceTLSMaterial{CACertificate: "CA", ServerCertificate: "CERT", ServerPrivateKey: "KEY"}
	err := installer.Install(context.Background(), InstallOptions{
		Connection:       SSHConnectionInfo{Host: "10.0.0.20", Port: 22, Username: "ubuntu", Password: "secret"},
		ServiceAuthToken: "service-token",
		ServiceTLS:       material,
		Package: ServicePackageRef{
			Platform: "linux-x86_64", Version: "0.0.70", FileName: "services.tar.gz", LocalPath: "/tmp/services.tar.gz",
		},
	})
	if err != nil {
		t.Fatalf("Install() error = %v", err)
	}
	joinedUploads := strings.Join(uploads, "\n")
	for _, want := range []string{"service-tls/ca.pem:CA", "service-tls/server-cert.pem:CERT", "service-tls/server-key.pem:KEY"} {
		if !strings.Contains(joinedUploads, want) {
			t.Fatalf("TLS uploads missing %q:\n%s", want, joinedUploads)
		}
	}
	if !strings.Contains(joinedUploads, `active-stage.json.tmp:{"version":"0.0.70","path":"/opt/noca/services/0.0.70"}`) {
		t.Fatalf("uploads missing active stage marker:\n%s", joinedUploads)
	}
	joinedCommands := strings.Join(commands, "\n")
	for _, want := range []string{
		"NOCA_SERVICE_TLS_CERT_FILE",
		"NOCA_SERVICE_TLS_KEY_FILE",
		`https://127.0.0.1:${port}/${health_path}`,
		`/opt/noca/services/0.0.70/service-tls/ca.pem`,
		`health_path=health/ready`,
	} {
		if !strings.Contains(joinedCommands, want) {
			t.Fatalf("TLS commands missing %q:\n%s", want, joinedCommands)
		}
	}
}

func TestRemoteServiceInstallerInstallRequiresServiceAuthToken(t *testing.T) {
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			t.Fatal("Install() should reject a missing service auth token before connecting")
			return nil, nil
		},
	}

	err := installer.Install(context.Background(), InstallOptions{
		Connection: SSHConnectionInfo{Host: "10.0.0.10", Port: 22, Username: "ubuntu", Password: "secret"},
		Package: ServicePackageRef{
			Platform:  "linux-x86_64",
			Version:   "0.0.60",
			FileName:  "services.tar.gz",
			LocalPath: "/tmp/services.tar.gz",
		},
	})
	if err == nil || !strings.Contains(err.Error(), "service auth token is required") {
		t.Fatalf("Install() error = %v, want missing service auth token error", err)
	}
}

func TestRemoteServiceInstallerInstallRequiresServiceTLS(t *testing.T) {
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			t.Fatal("Install() should reject missing TLS material before connecting")
			return nil, nil
		},
	}
	err := installer.Install(context.Background(), InstallOptions{
		Connection:       SSHConnectionInfo{Host: "10.0.0.10", Port: 22, Username: "ubuntu", Password: "secret"},
		ServiceAuthToken: "service-token",
	})
	if err == nil || !strings.Contains(err.Error(), "service TLS material is required") {
		t.Fatalf("Install() error = %v, want missing TLS material error", err)
	}
}

func TestRemoteServiceInstallerInstallLinuxWritesServiceAuthToken(t *testing.T) {
	var commands []string
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		UploadArchive: func(context.Context, sshClient, string, string) error {
			return nil
		},
		RunCommand: func(_ context.Context, _ sshClient, command string) (string, error) {
			if strings.Contains(command, "NOCA_SERVICES_STOPPED=true") {
				return "NOCA_SERVICES_STOPPED=true", nil
			}
			commands = append(commands, command)
			return "", nil
		},
	}

	err := installer.Install(context.Background(), InstallOptions{
		Connection:       SSHConnectionInfo{Host: "10.0.0.10", Port: 22, Username: "ubuntu", Password: "secret"},
		ServiceAuthToken: "service-token",
		ServiceTLS:       testServiceTLSMaterial(),
		Package: ServicePackageRef{
			Platform:  "linux-x86_64",
			Version:   "0.0.60",
			FileName:  "services.tar.gz",
			LocalPath: "/tmp/services.tar.gz",
		},
	})
	if err != nil {
		t.Fatalf("Install() error = %v", err)
	}
	joined := strings.Join(commands, "\n")
	if !strings.Contains(joined, "service-auth-token") || !strings.Contains(joined, "service-token") {
		t.Fatalf("commands missing service auth token write:\n%s", joined)
	}
	if !strings.Contains(joined, ">> \"$token_file\"") {
		t.Fatalf("commands should append service auth token when token file exists:\n%s", joined)
	}
	if !strings.Contains(joined, `NOCA_SERVICE_AUTH_TOKEN_FILE="$PWD/service-auth-token"`) {
		t.Fatalf("commands missing service auth token file environment for fresh Linux launch:\n%s", joined)
	}
	if !strings.Contains(joined, "Authorization: Bearer service-token") {
		t.Fatalf("commands missing authenticated verification:\n%s", joined)
	}
	assertComputerHTTPSReadiness(t, joined)
	if !strings.Contains(joined, serviceActiveStageFileName) || strings.Contains(joined, "sort -V") {
		t.Fatalf("RefreshServiceAuth() should use the exact active stage marker:\n%s", joined)
	}
	if !strings.Contains(joined, "date +%s") || strings.Contains(joined, "SECONDS") {
		t.Fatalf("commands should use POSIX date-based timeout instead of SECONDS:\n%s", joined)
	}
}

func TestRemoteServiceInstallerInstallReportsLinuxHostSetupFailure(t *testing.T) {
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		UploadArchive: func(context.Context, sshClient, string, string) error {
			return nil
		},
		RunCommand: func(_ context.Context, _ sshClient, cmd string) (string, error) {
			if strings.Contains(cmd, "NOCA_SERVICES_STOPPED=true") {
				return "NOCA_SERVICES_STOPPED=true", nil
			}
			switch {
			case strings.Contains(cmd, "./noca-host-setup.sh"):
				return "sudo: authentication failure", errors.New("Process exited with status 1")
			case strings.Contains(cmd, "./run_executables.sh"):
				t.Fatal("Install() should not launch services after host setup failure")
			}
			return "", nil
		},
	}

	err := installer.Install(context.Background(), InstallOptions{
		Connection: SSHConnectionInfo{
			Host:     "10.0.0.20",
			Port:     22,
			Username: "ubuntu",
			Password: "secret",
		},
		ServiceAuthToken: "service-token",
		ServiceTLS:       testServiceTLSMaterial(),
		Package: ServicePackageRef{
			Platform:  "linux-arm64",
			Version:   "0.0.63",
			FileName:  "noca-controllers-linux-arm64-v0.0.63.tar.gz",
			LocalPath: "/tmp/archive.tgz",
		},
	})
	if err == nil {
		t.Fatal("Install() error = nil, want host setup failure")
	}
	for _, want := range []string{
		"run Linux host setup in /opt/noca/services/0.0.63",
		"host prerequisites",
		"sudo permission for ./noca-host-setup.sh",
		"output withheld",
	} {
		if !strings.Contains(err.Error(), want) {
			t.Fatalf("Install() error = %v, want %q", err, want)
		}
	}
}

func TestRemoteServiceInstallerInstallReportsLinuxLaunchOutput(t *testing.T) {
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		UploadArchive: func(context.Context, sshClient, string, string) error {
			return nil
		},
		RunCommand: func(_ context.Context, _ sshClient, cmd string) (string, error) {
			if strings.Contains(cmd, "NOCA_SERVICES_STOPPED=true") {
				return "NOCA_SERVICES_STOPPED=true", nil
			}
			switch {
			case strings.Contains(cmd, "./run_executables.sh"):
				return "browser-use-service failed: missing libEGL.so\nterminal-use-service not started", errors.New("Process exited with status 1")
			default:
				return "", nil
			}
		},
	}

	err := installer.Install(context.Background(), InstallOptions{
		Connection: SSHConnectionInfo{
			Host:     "10.0.0.20",
			Port:     22,
			Username: "ubuntu",
			Password: "secret",
		},
		ServiceAuthToken: "service-token",
		ServiceTLS:       testServiceTLSMaterial(),
		Package: ServicePackageRef{
			Platform:  "linux-arm64",
			Version:   "0.0.63",
			FileName:  "noca-controllers-linux-arm64-v0.0.63.tar.gz",
			LocalPath: "/tmp/archive.tgz",
		},
	})
	if err == nil {
		t.Fatal("Install() error = nil, want launch failure")
	}
	for _, want := range []string{
		"launch service package in /opt/noca/services/0.0.63",
		"Process exited with status 1",
		"launch output: browser-use-service failed: missing libEGL.so",
		"terminal-use-service not started",
	} {
		if !strings.Contains(err.Error(), want) {
			t.Fatalf("Install() error = %v, want %q", err, want)
		}
	}
}

func TestRemoteServiceInstallerServicesActiveLinux(t *testing.T) {
	var commands []string
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		RunCommand: func(_ context.Context, _ sshClient, cmd string) (string, error) {
			commands = append(commands, cmd)
			return "NOCA_SERVICES_ACTIVE=true\n", nil
		},
	}

	active, err := installer.ServicesActive(context.Background(), ServiceStatusOptions{
		Connection: SSHConnectionInfo{
			Host:     "10.0.0.20",
			Port:     22,
			Username: "ubuntu",
			Password: "secret",
		},
		Platform: "linux-x86_64",
	})
	if err != nil {
		t.Fatalf("ServicesActive() error = %v", err)
	}
	if !active {
		t.Fatal("ServicesActive() = false, want true")
	}
	if len(commands) != 1 || !strings.Contains(commands[0], "8000 8001 8002") || !strings.Contains(commands[0], "NOCA_SERVICES_ACTIVE") {
		t.Fatalf("commands = %#v, want linux service status command", commands)
	}
}

func TestRemoteServiceInstallerServicesActiveWindowsInactive(t *testing.T) {
	var commands []string
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		RunCommand: func(_ context.Context, _ sshClient, cmd string) (string, error) {
			commands = append(commands, cmd)
			return "NOCA_SERVICES_ACTIVE=false\nmissing_ports:8002\n", nil
		},
	}

	active, err := installer.ServicesActive(context.Background(), ServiceStatusOptions{
		Connection: SSHConnectionInfo{
			Host:     "10.0.0.30",
			Port:     22,
			Username: "Administrator",
			Password: "secret",
		},
		Platform: "windows",
	})
	if err != nil {
		t.Fatalf("ServicesActive() error = %v", err)
	}
	if active {
		t.Fatal("ServicesActive() = true, want false")
	}
	if len(commands) != 1 || !strings.Contains(commands[0], "powershell") {
		t.Fatalf("commands = %#v, want encoded PowerShell status command", commands)
	}
	script := decodedPowerShellScriptContaining(t, commands, "Get-NetTCPConnection")
	if !strings.Contains(script, "8000,8001,8002") || !strings.Contains(script, "NOCA_SERVICES_ACTIVE=true") {
		t.Fatalf("status script = %q, want Windows service status checks", script)
	}
}

func TestRemoteServiceInstallerServicesActiveErrorsOnUnknownOutput(t *testing.T) {
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		RunCommand: func(context.Context, sshClient, string) (string, error) {
			return "unexpected output", nil
		},
	}

	_, err := installer.ServicesActive(context.Background(), ServiceStatusOptions{
		Connection: SSHConnectionInfo{
			Host:     "10.0.0.20",
			Port:     22,
			Username: "ubuntu",
			Password: "secret",
		},
		Platform: "linux-arm64",
	})
	if err == nil || !strings.Contains(err.Error(), "unexpected service status output") {
		t.Fatalf("ServicesActive() error = %v, want unexpected output error", err)
	}
}

func TestExistingServiceStageUsesExactActiveStageMarker(t *testing.T) {
	var command string
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		RunCommand: func(_ context.Context, _ sshClient, cmd string) (string, error) {
			command = cmd
			return `{"version":"0.0.66-dev-v29","path":"/opt/noca/services/0.0.66-dev-v29"}`, nil
		},
	}
	stage, err := installer.existingServiceStage(context.Background(), &fakeSSHClient{}, "linux-x86_64")
	if err != nil {
		t.Fatalf("existingServiceStage() error = %v", err)
	}
	if stage != "/opt/noca/services/0.0.66-dev-v29" {
		t.Fatalf("existingServiceStage() = %q", stage)
	}
	if !strings.Contains(command, serviceActiveStageFileName) || strings.Contains(command, "sort -V") {
		t.Fatalf("command = %q, want exact active stage marker lookup", command)
	}
}

func TestExistingServiceStageRejectsMarkerVersionPathMismatch(t *testing.T) {
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		RunCommand: func(context.Context, sshClient, string) (string, error) {
			return `{"version":"0.0.65","path":"/opt/noca/services/0.0.66"}`, nil
		},
	}
	_, err := installer.existingServiceStage(context.Background(), &fakeSSHClient{}, "linux-x86_64")
	if err == nil || !strings.Contains(err.Error(), "does not match path") {
		t.Fatalf("existingServiceStage() error = %v, want version/path mismatch", err)
	}
}

func TestRemoteServiceInstallerRefreshServiceAuthLinuxWritesExistingStageToken(t *testing.T) {
	var commands []string
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		RunCommand: func(_ context.Context, _ sshClient, command string) (string, error) {
			if strings.Contains(command, "cmp -s --") {
				return "", nil
			}
			commands = append(commands, command)
			if len(commands) == 1 {
				return `{"version":"0.0.63","path":"/opt/noca/services/0.0.63"}`, nil
			}
			return "/opt/noca/services/0.0.63", nil
		},
	}

	err := installer.RefreshServiceAuth(context.Background(), ServiceAuthOptions{
		Connection:       SSHConnectionInfo{Host: "10.0.0.10", Port: 22, Username: "ubuntu", Password: "secret"},
		Platform:         "linux-x86_64",
		ServiceAuthToken: "service-token",
		ServiceTLS:       testServiceTLSMaterial(),
	})
	if err != nil {
		t.Fatalf("RefreshServiceAuth() error = %v", err)
	}
	joined := strings.Join(commands, "\n")
	for _, want := range []string{
		"/opt/noca/services",
		"service-auth-token",
		"service-token",
		">> \"$token_file\"",
		"lsof -ti TCP:",
		"nohup env NOCA_SERVICE_AUTH_TOKEN_FILE",
		"Authorization: Bearer service-token",
		"date +%s",
		"===== tail: $log =====",
		"$stage/logs/chromium.log",
	} {
		if !strings.Contains(joined, want) {
			t.Fatalf("commands missing %q:\n%s", want, joined)
		}
	}
	assertComputerHTTPSReadiness(t, joined)
	if strings.Contains(joined, "SingletonLock") {
		t.Fatal("profile lock handling belongs to the Chromium launcher")
	}
	if strings.Contains(joined, "tar -xzf") || strings.Contains(joined, "run_executables.sh 2>&1") {
		t.Fatalf("RefreshServiceAuth() should not redeploy services:\n%s", joined)
	}
	if strings.Contains(joined, "SECONDS") {
		t.Fatalf("RefreshServiceAuth() should use POSIX date-based timeout instead of SECONDS:\n%s", joined)
	}
}

func TestRemoteServiceInstallerRefreshServiceAuthWindowsWritesExistingStageToken(t *testing.T) {
	var commands []string
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		RunCommand: func(_ context.Context, _ sshClient, command string) (string, error) {
			commands = append(commands, command)
			if len(commands) == 1 {
				return `{"version":"0.0.63","path":"C:/Temp/noca-services/0.0.63"}`, nil
			}
			return "C:/Temp/noca-services/0.0.63", nil
		},
	}

	err := installer.RefreshServiceAuth(context.Background(), ServiceAuthOptions{
		Connection:       SSHConnectionInfo{Host: "10.0.0.20", Port: 22, Username: "Administrator", Password: "secret"},
		Platform:         "windows",
		ServiceAuthToken: "service-token",
		ServiceTLS:       testServiceTLSMaterial(),
	})
	if err != nil {
		t.Fatalf("RefreshServiceAuth() error = %v", err)
	}
	joined := decodedPowerShellScriptContaining(t, commands, "AppendAllText")
	for _, want := range []string{
		"noca-services",
		"service-auth-token",
		"service-token",
		"AppendAllText",
		"Stop-ScheduledTask",
		"Stop-Process",
		"Start-ScheduledTask",
		"New-ScheduledTaskTrigger",
		"AddMinutes(1)",
		"$task.Triggers = @()",
		"Bearer service-token",
		"--ssl-no-revoke --cacert",
	} {
		if !strings.Contains(joined, want) {
			t.Fatalf("commands missing %q:\n%s", want, joined)
		}
	}
	assertComputerHTTPSReadiness(t, joined)
	launcher := decodedPowerShellLaunchScript(t, commands)
	for _, want := range []string{
		`set "NOCA_SERVICE_AUTH_TOKEN_FILE=%~dp0service-auth-token"`,
		`set "NOCA_SERVICE_TLS_CERT_FILE=%~dp0service-tls\server-cert.pem"`,
		`set "NOCA_SERVICE_TLS_KEY_FILE=%~dp0service-tls\server-key.pem"`,
	} {
		if !strings.Contains(launcher, want) {
			t.Fatalf("windows refresh launcher missing %q:\n%s", want, launcher)
		}
	}
	if strings.Contains(joined, "Expand-Archive") || strings.Contains(joined, "call run_executables.bat") {
		t.Fatalf("RefreshServiceAuth() should not redeploy services:\n%s", joined)
	}
	for _, forbidden := range []string{"AddYears("} {
		if strings.Contains(joined, forbidden) {
			t.Fatalf("RefreshServiceAuth() contains automatic trigger %q:\n%s", forbidden, joined)
		}
	}
}

func TestRemoteServiceInstallerInstallLinuxSkipsPythonSetupForExecutablePackage(t *testing.T) {
	var commands []string
	var progress []string
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		UploadArchive: func(context.Context, sshClient, string, string) error {
			return nil
		},
		RunCommand: func(_ context.Context, _ sshClient, cmd string) (string, error) {
			if strings.Contains(cmd, "NOCA_SERVICES_STOPPED=true") {
				return "NOCA_SERVICES_STOPPED=true", nil
			}
			commands = append(commands, cmd)
			return "", nil
		},
	}

	err := installer.Install(context.Background(), InstallOptions{
		Connection: SSHConnectionInfo{
			Host:     "10.0.0.20",
			Port:     22,
			Username: "ubuntu",
			Password: "secret",
		},
		ServiceAuthToken: "service-token",
		ServiceTLS:       testServiceTLSMaterial(),
		Package: ServicePackageRef{
			Platform:  "linux-arm64",
			Version:   "0.0.60",
			FileName:  "noca-controllers-linux-arm64-v0.0.60.tar.gz",
			LocalPath: "/tmp/archive.tgz",
		},
		Progress: func(message string) {
			progress = append(progress, message)
		},
	})
	if err != nil {
		t.Fatalf("Install() error = %v", err)
	}
	for _, forbidden := range []string{
		"https://www.python.org/ftp/python/3.11.15/Python-3.11.15.tgz",
		"/opt/noca/python311/bin/python3.11",
		"PYTHON_CMD=",
		"PYTHON_PATH=",
		"PLAYWRIGHT_BROWSERS_PATH",
		".cache/ms-playwright",
	} {
		if containsCommand(commands, forbidden) {
			t.Fatalf("commands = %#v, want no Python/Playwright setup %q", commands, forbidden)
		}
	}
	if !containsCommand(commands, "./noca-host-setup.sh") {
		t.Fatalf("commands = %#v, want Linux host setup before launch", commands)
	}
	if !containsCommand(commands, `NOCA_SERVICE_TLS_CERT_FILE="$PWD/service-tls/server-cert.pem"`) ||
		!containsCommand(commands, `NOCA_SERVICE_TLS_KEY_FILE="$PWD/service-tls/server-key.pem"`) ||
		!containsCommand(commands, `./run_executables.sh 2>&1`) {
		t.Fatalf("commands = %#v, want direct executable runner launch", commands)
	}
	assertCommandOrder(t, commands, "tar -xzf", "./noca-host-setup.sh", "./run_executables.sh", "8000 8001 8002")
	for _, forbidden := range []string{
		"Checking Linux Python 3.11 on target",
		"Linux Python 3.11 not found",
		"Downloading and building Python",
		"Linux Python 3.11 ready",
	} {
		if containsString(progress, forbidden) {
			t.Fatalf("progress = %#v, want no Linux Python setup progress %q", progress, forbidden)
		}
	}
	if !containsString(progress, "Installing Linux host prerequisites with sudo") {
		t.Fatalf("progress = %#v, want Linux host setup progress", progress)
	}
	if !containsString(progress, "Starting NOCA services") {
		t.Fatalf("progress = %#v, want service start progress", progress)
	}
}

func TestRemoteServiceInstallerInstallWindowsUsesBatchLauncherWithoutPythonRuntime(t *testing.T) {
	commands, uploadedRemotePath := installWindowsBatchLauncher(t)
	assertWindowsPackageStaging(t, commands, uploadedRemotePath)
	launchScript := decodedPowerShellLaunchScript(t, commands)
	assertWindowsLaunchScript(t, launchScript)
	verifyScript := decodedPowerShellScriptContaining(t, commands, "$startedAt = Get-Date")
	assertWindowsVerifyScript(t, verifyScript)
	assertWindowsDeploymentCommands(t, commands)
}

func installWindowsBatchLauncher(t *testing.T) ([]string, string) {
	t.Helper()
	var commands []string
	var uploadedRemotePath string
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		UploadArchive: func(_ context.Context, _ sshClient, _, remotePath string) error {
			uploadedRemotePath = remotePath
			return nil
		},
		RunCommand: func(_ context.Context, _ sshClient, cmd string) (string, error) {
			commands = append(commands, cmd)
			if isWindowsTempDirDetectTestCommand(cmd) {
				return `C:\Temp`, nil
			}
			return "", nil
		},
	}

	err := installer.Install(context.Background(), InstallOptions{
		Connection: SSHConnectionInfo{
			Host:     "10.0.0.40",
			Port:     22,
			Username: "Administrator",
			Password: "secret",
		},
		ServiceAuthToken: "service-token",
		ServiceTLS:       testServiceTLSMaterial(),
		Package: ServicePackageRef{
			Platform:  "windows",
			Version:   "0.0.60",
			FileName:  "noca-controllers-windows-v0.0.60.zip",
			LocalPath: `C:\Temp\archive.zip`,
		},
		WindowsPythonPath: `C:\Python312\python.exe`,
	})
	if err != nil {
		t.Fatalf("Install() error = %v", err)
	}
	return commands, uploadedRemotePath
}

func assertWindowsPackageStaging(t *testing.T, commands []string, uploadedRemotePath string) {
	t.Helper()
	if uploadedRemotePath != "C:/Temp/noca-services/0.0.60/noca-controllers-windows-v0.0.60.zip" {
		t.Fatalf("uploadedRemotePath = %q, want forward-slash SFTP path", uploadedRemotePath)
	}
	if !containsCommand(commands, "Expand-Archive") {
		t.Fatalf("commands = %#v, want windows archive extraction", commands)
	}
	if !containsCommand(commands, "C:/Temp/noca-services/0.0.60") {
		t.Fatalf("commands = %#v, want forward-slash Windows staging path", commands)
	}
}

func assertWindowsLaunchScript(t *testing.T, launchScript string) {
	t.Helper()
	assertScriptContains(t, "launch script", launchScript, []string{
		"$ProgressPreference = 'SilentlyContinue'",
		"New-ScheduledTaskPrincipal",
		"New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited",
		"Register-ScheduledTask",
		"Start-ScheduledTask",
		"New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes(1))",
		"-Trigger $trigger",
		"New-ScheduledTaskAction -Execute 'powershell.exe'",
		`-Argument ('-NoLogo -NoProfile -ExecutionPolicy Bypass -File "' + $wrapperPath + '"')`,
		"Write-Output ('scheduled task ' + $taskName + ' started')",
		"noca-launch.ps1",
		"noca-services.status.json",
		"noca-services.exitcode",
		"noca-services.pid",
		"$logPath = Join-Path $stageDir 'noca-services.log'",
		"state = 'never-started'",
		"message = 'NOCA services wrapper has not started yet'",
		"ConvertTo-Json -Compress",
		"noca-launch.cmd",
		"run_executables.bat",
		"noca-services.log",
		`set "NOCA_SERVICE_AUTH_TOKEN_FILE=%~dp0service-auth-token"`,
		"FromBase64String",
		"call run_executables.bat",
		"$stalledAfterSeconds = 900",
		"Start-Process -FilePath 'cmd.exe'",
		"WaitForExit($heartbeatMilliseconds)",
		"Write-NOCAStatus -State 'running' -Stage 'launcher' -Message 'NOCA services launcher still running'",
		"Write-NOCAStatus -State 'stalled' -Stage 'launcher'",
	})
	for _, forbidden := range []string{"AddYears("} {
		if strings.Contains(launchScript, forbidden) {
			t.Fatalf("launch script contains automatic trigger %q:\n%s", forbidden, launchScript)
		}
	}
	assertScriptOmits(t, "launch script", launchScript, "Python setup token", []string{"PYTHON_PATH", "PYTHON_CMD", "-m venv", "Resolve-ExistingNOCAPython311", "Install-NOCAPython311"})
	assertWindowsLaunchOrdering(t, launchScript)
	if strings.Contains(launchScript, "LeastPrivilege") {
		t.Fatalf("launch script = %q, want no unsupported RunLevel LeastPrivilege", launchScript)
	}
	assertNoPowerShellHereStrings(t, launchScript)
	assertScriptOmits(t, "launch script", launchScript, "session-0 launch primitive", []string{"Invoke-CimMethod", "Start-Process -FilePath 'powershell.exe'"})
}

func TestWindowsScheduledTaskClearRetryCommandRemovesOnlyTheTrigger(t *testing.T) {
	command := windowsScheduledTaskClearRetryCommand(`C:/Temp/noca services/0.0.60`, `NOCAServices-0-0-60`)
	script, ok := decodedPowerShellCommand(t, command)
	if !ok {
		t.Fatalf("command is not encoded PowerShell: %q", command)
	}
	assertScriptContains(t, "retry cleanup", script, []string{
		"Get-ScheduledTask -TaskName 'NOCAServices-0-0-60'",
		"$task.Triggers = @()",
		"Set-ScheduledTask -InputObject $task",
		"scheduled task retry cleared",
	})
	for _, forbidden := range []string{"New-ScheduledTaskTrigger", "-Trigger $trigger", "AddMinutes(", "AddYears("} {
		if strings.Contains(script, forbidden) {
			t.Fatalf("retry cleanup contains trigger construction %q:\n%s", forbidden, script)
		}
	}
}

func assertWindowsLaunchOrdering(t *testing.T, launchScript string) {
	t.Helper()
	neverStartedIndex := strings.Index(launchScript, "state = 'never-started'")
	wrapperStartIndex := strings.Index(launchScript, "Start-ScheduledTask")
	logCleanupIndex := strings.Index(launchScript, "$statusPath,$exitCodePath,$pidPath,$logPath")
	if neverStartedIndex < 0 || wrapperStartIndex < 0 || neverStartedIndex > wrapperStartIndex {
		t.Fatalf("launch script = %q, want never-started status before scheduled task start", launchScript)
	}
	if logCleanupIndex < 0 || wrapperStartIndex < 0 || logCleanupIndex > wrapperStartIndex {
		t.Fatalf("launch script = %q, want stale log cleanup before scheduled task start", launchScript)
	}
}

func assertNoPowerShellHereStrings(t *testing.T, launchScript string) {
	t.Helper()
	if strings.Contains(launchScript, "@'") || strings.Contains(launchScript, "'@") {
		t.Fatalf("launch script = %q, want no nested PowerShell here-strings", launchScript)
	}
}

func assertWindowsVerifyScript(t *testing.T, verifyScript string) {
	t.Helper()
	assertScriptContains(t, "verify script", verifyScript, []string{
		"$startedAt = Get-Date",
		"$deadline = $startedAt.AddSeconds(900)",
		"$statusPath = Join-Path $stageDir 'noca-services.status.json'",
		"$exitCodePath = Join-Path $stageDir 'noca-services.exitcode'",
		"select -Last 1",
		"ConvertFrom-Json",
		"NOCA services launcher status was not created within 30 seconds",
		"NOCA services launcher failed",
		"NOCA services launcher stalled",
		"foreach ($port in 8000,8001,8002)",
		"$missing += $port",
		"noca-services.log",
		"Get-Content -LiteralPath $logPath -Tail 80",
		"Write-Output ('NOCA services are not listening on ports: '",
	})
	assertComputerHTTPSReadiness(t, verifyScript)
	assertWindowsVerifyOrdering(t, verifyScript)
	if strings.Contains(verifyScript, "NOCA services launcher exited before ports were ready") {
		t.Fatalf("verify script = %q, want launcher success to wait for service readiness deadline", verifyScript)
	}
	if strings.Contains(verifyScript, "Write-Error ('NOCA services are not listening on ports: '") {
		t.Fatalf("verify script = %q, want plain stdout failure instead of CLIXML-prone Write-Error", verifyScript)
	}
}

func assertWindowsVerifyOrdering(t *testing.T, verifyScript string) {
	t.Helper()
	stalledStatusIndex := strings.Index(verifyScript, "if ($null -ne $status -and $status.state -eq 'stalled')")
	portReadyIndex := strings.Index(verifyScript, "if ($missing.Count -eq 0)")
	if stalledStatusIndex < 0 || portReadyIndex < 0 || stalledStatusIndex > portReadyIndex {
		t.Fatalf("verify script = %q, want stalled status checked before port-ready success", verifyScript)
	}
}

func assertWindowsDeploymentCommands(t *testing.T, commands []string) {
	t.Helper()
	for _, cmd := range commands {
		if strings.Contains(cmd, "powershell -NoProfile -Command") && strings.Contains(cmd, "Get-NetTCPConnection") {
			t.Fatalf("command = %q, want encoded verifier to preserve PowerShell variables", cmd)
		}
	}
	if containsCommand(commands, "Remove-Item -Force -Recurse") {
		t.Fatalf("commands = %#v, want deployment directory preserved", commands)
	}
}

func assertScriptContains(t *testing.T, name, script string, wants []string) {
	t.Helper()
	for _, want := range wants {
		if !strings.Contains(script, want) {
			t.Fatalf("%s = %q, want %q", name, script, want)
		}
	}
}

func assertScriptOmits(t *testing.T, name, script, description string, forbidden []string) {
	t.Helper()
	for _, value := range forbidden {
		if strings.Contains(script, value) {
			t.Fatalf("%s = %q, want no %s %q", name, script, description, value)
		}
	}
}

func TestRemoteServiceInstallerInstallWindowsTrimsQuotedTempDir(t *testing.T) {
	var uploadedRemotePath string
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		UploadArchive: func(_ context.Context, _ sshClient, _, remotePath string) error {
			uploadedRemotePath = remotePath
			return nil
		},
		RunCommand: func(_ context.Context, _ sshClient, cmd string) (string, error) {
			if isWindowsTempDirDetectTestCommand(cmd) {
				return `C:\Users\perflab1\AppData\Local\Temp"`, nil
			}
			return "", nil
		},
	}

	err := installer.Install(context.Background(), InstallOptions{
		Connection: SSHConnectionInfo{
			Host:     "10.0.0.40",
			Port:     22,
			Username: "Administrator",
			Password: "secret",
		},
		ServiceAuthToken: "service-token",
		ServiceTLS:       testServiceTLSMaterial(),
		Package: ServicePackageRef{
			Platform:  "windows",
			Version:   "0.0.63",
			FileName:  "noca-controllers-windows-v0.0.63.zip",
			LocalPath: `C:\Temp\archive.zip`,
		},
		WindowsPythonPath: `C:\Python312\python.exe`,
	})
	if err != nil {
		t.Fatalf("Install() error = %v", err)
	}
	want := "C:/Users/perflab1/AppData/Local/Temp/noca-services/0.0.63/noca-controllers-windows-v0.0.63.zip"
	if uploadedRemotePath != want {
		t.Fatalf("uploadedRemotePath = %q, want %q", uploadedRemotePath, want)
	}
}

func TestRemoteServiceInstallerInstallWindowsIgnoresSSHBannerWhenDetectingTempDir(t *testing.T) {
	var uploadedRemotePath string
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		UploadArchive: func(_ context.Context, _ sshClient, _, remotePath string) error {
			uploadedRemotePath = remotePath
			return nil
		},
		RunCommand: func(_ context.Context, _ sshClient, cmd string) (string, error) {
			if isWindowsTempDirDetectTestCommand(cmd) {
				return "Microsoft Windows [Version 10.0.26100.4202]\n(c) Microsoft Corporation. All rights reserved.\n\nperflab1@2U1G-B650-0081 C:/Users/perflab1>" + windowsTempDirMarker + `C:\Users\perflab1\AppData\Local\Temp` + "\n", nil
			}
			return "", nil
		},
	}

	err := installer.Install(context.Background(), InstallOptions{
		Connection: SSHConnectionInfo{
			Host:     "10.0.0.40",
			Port:     22,
			Username: "Administrator",
			Password: "secret",
		},
		ServiceAuthToken: "service-token",
		ServiceTLS:       testServiceTLSMaterial(),
		Package: ServicePackageRef{
			Platform:  "windows",
			Version:   "0.0.63",
			FileName:  "noca-controllers-windows-v0.0.63.zip",
			LocalPath: `C:\Temp\archive.zip`,
		},
		WindowsPythonPath: `C:\Python312\python.exe`,
	})
	if err != nil {
		t.Fatalf("Install() error = %v", err)
	}
	want := "C:/Users/perflab1/AppData/Local/Temp/noca-services/0.0.63/noca-controllers-windows-v0.0.63.zip"
	if uploadedRemotePath != want {
		t.Fatalf("uploadedRemotePath = %q, want %q", uploadedRemotePath, want)
	}
}

func TestRemoteServiceInstallerInstallLeavesDeploymentDirectoryAfterLaunch(t *testing.T) {
	var commands []string
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		UploadArchive: func(context.Context, sshClient, string, string) error {
			return nil
		},
		RunCommand: func(_ context.Context, _ sshClient, cmd string) (string, error) {
			if strings.Contains(cmd, "NOCA_SERVICES_STOPPED=true") {
				return "NOCA_SERVICES_STOPPED=true", nil
			}
			commands = append(commands, cmd)
			return "", nil
		},
	}

	err := installer.Install(context.Background(), InstallOptions{
		Connection: SSHConnectionInfo{
			Host:     "10.0.0.20",
			Port:     22,
			Username: "ubuntu",
			Password: "secret",
		},
		ServiceAuthToken: "service-token",
		ServiceTLS:       testServiceTLSMaterial(),
		Package: ServicePackageRef{
			Platform:  "linux-x86_64",
			Version:   "0.0.60",
			FileName:  "noca-controllers-linux-x86_64-v0.0.60.tar.gz",
			LocalPath: "/tmp/archive.tgz",
		},
	})
	if err != nil {
		t.Fatalf("Install() error = %v", err)
	}
	if !containsCommand(commands, "./run_executables.sh") {
		t.Fatalf("commands = %#v, want launcher command", commands)
	}
	if containsCommand(commands, "rm -rf "+linuxServiceInstallRoot) || containsCommand(commands, "rm -rf '"+linuxServiceInstallRoot) {
		t.Fatalf("commands = %#v, want deployment directory preserved", commands)
	}
}

func TestRemoteServiceInstallerInstallLinuxDoesNotRequirePythonForExecutablePackage(t *testing.T) {
	var commands []string
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		UploadArchive: func(context.Context, sshClient, string, string) error {
			return nil
		},
		RunCommand: func(_ context.Context, _ sshClient, cmd string) (string, error) {
			if strings.Contains(cmd, "NOCA_SERVICES_STOPPED=true") {
				return "NOCA_SERVICES_STOPPED=true", nil
			}
			commands = append(commands, cmd)
			return "", nil
		},
	}

	err := installer.Install(context.Background(), InstallOptions{
		Connection: SSHConnectionInfo{
			Host:     "10.0.0.20",
			Port:     22,
			Username: "ubuntu",
			Password: "secret",
		},
		ServiceAuthToken: "service-token",
		ServiceTLS:       testServiceTLSMaterial(),
		Package: ServicePackageRef{
			Platform:  "linux-x86_64",
			Version:   "0.0.60",
			FileName:  "noca-controllers-linux-x86_64-v0.0.60.tar.gz",
			LocalPath: "/tmp/archive.tgz",
		},
	})
	if err != nil {
		t.Fatalf("Install() error = %v", err)
	}
	if containsCommand(commands, "https://www.python.org/ftp/python/3.11.15/Python-3.11.15.tgz") || containsCommand(commands, "/opt/noca/python311/bin/python3.11") {
		t.Fatalf("commands = %#v, want no Linux Python install or detection", commands)
	}
	if !containsCommand(commands, "./run_executables.sh") {
		t.Fatalf("commands = %#v, want launcher", commands)
	}
}

func TestRemoteServiceInstallerInstallWindowsIgnoresProvidedPythonPath(t *testing.T) {
	var commands []string
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		UploadArchive: func(context.Context, sshClient, string, string) error {
			return nil
		},
		RunCommand: func(_ context.Context, _ sshClient, cmd string) (string, error) {
			commands = append(commands, cmd)
			if isWindowsTempDirDetectTestCommand(cmd) {
				return `C:\O'Brien Temp`, nil
			}
			return "", nil
		},
	}

	err := installer.Install(context.Background(), InstallOptions{
		Connection: SSHConnectionInfo{
			Host:     "10.0.0.41",
			Port:     22,
			Username: "Administrator",
			Password: "secret",
		},
		ServiceAuthToken: "service-token",
		ServiceTLS:       testServiceTLSMaterial(),
		Package: ServicePackageRef{
			Platform:  "windows",
			Version:   "0.0.60",
			FileName:  "noca-controllers-windows-v0.0.60.zip",
			LocalPath: `C:\Temp\archive.zip`,
		},
		WindowsPythonPath: `C:\Python312\python.exe & echo %TEMP%`,
	})
	if err != nil {
		t.Fatalf("Install() error = %v", err)
	}
	launchScript := decodedPowerShellLaunchScript(t, commands)
	if !containsCommand(commands, "O''Brien Temp") {
		t.Fatalf("commands = %#v, want PowerShell single-quote escaping for temp path", commands)
	}
	for _, forbidden := range []string{"PYTHON_PATH", "PYTHON_CMD", `C:\Python312\python.exe & echo %TEMP%`, `"%PYTHON_CMD%" -m venv venv`} {
		if strings.Contains(launchScript, forbidden) {
			t.Fatalf("launch script = %q, want no Python launcher token %q", launchScript, forbidden)
		}
	}
	if !strings.Contains(launchScript, "call run_executables.bat") {
		t.Fatalf("launch script = %q, want batch launcher", launchScript)
	}
}

func TestRemoteServiceInstallerInstallWindowsSkipsPythonSetup(t *testing.T) {
	var commands []string
	var uploadedRemotePath string
	var progress []string
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		UploadArchive: func(_ context.Context, _ sshClient, _, remotePath string) error {
			uploadedRemotePath = remotePath
			return nil
		},
		RunCommand: func(_ context.Context, _ sshClient, cmd string) (string, error) {
			commands = append(commands, cmd)
			if isWindowsTempDirDetectTestCommand(cmd) {
				return `C:\Temp`, nil
			}
			return "", nil
		},
	}

	err := installer.Install(context.Background(), InstallOptions{
		Connection: SSHConnectionInfo{
			Host:     "10.0.0.41",
			Port:     22,
			Username: "Administrator",
			Password: "secret",
		},
		ServiceAuthToken: "service-token",
		ServiceTLS:       testServiceTLSMaterial(),
		Package: ServicePackageRef{
			Platform:  "windows",
			Version:   "0.0.60",
			FileName:  "noca-controllers-windows-v0.0.60.zip",
			LocalPath: `C:\Temp\archive.zip`,
		},
		WindowsPythonPath: "   ",
		Progress: func(message string) {
			progress = append(progress, message)
		},
	})
	if err != nil {
		t.Fatalf("Install() error = %v", err)
	}
	if uploadedRemotePath != "C:/Temp/noca-services/0.0.60/noca-controllers-windows-v0.0.60.zip" {
		t.Fatalf("uploadedRemotePath = %q, want forward-slash SFTP path", uploadedRemotePath)
	}
	joined := strings.Join(commands, "\n")
	for _, forbidden := range []string{"Resolve-ExistingNOCAPython311", "Install-NOCAPython311", `C:\noca-envs\python311\python.exe`, "PYTHON_PATH", "PYTHON_CMD"} {
		if strings.Contains(joined, forbidden) {
			t.Fatalf("commands = %#v, want no Windows Python setup token %q", commands, forbidden)
		}
	}
	launchScript := decodedPowerShellLaunchScript(t, commands)
	if !strings.Contains(launchScript, `set "NOCA_SERVICE_AUTH_TOKEN_FILE=%~dp0service-auth-token"`) || !strings.Contains(launchScript, "call run_executables.bat") {
		t.Fatalf("launch script = %q, want direct binary launcher", launchScript)
	}
	for _, forbidden := range []string{"Checking Windows Python 3.11", "Windows Python 3.11 not found", "Downloading and extracting Python 3.11", "Windows Python 3.11 ready"} {
		if containsString(progress, forbidden) {
			t.Fatalf("progress = %#v, want no Windows Python progress %q", progress, forbidden)
		}
	}
	if !containsString(progress, "Starting NOCA services") || !containsString(progress, "Waiting for NOCA services ports 8000, 8001, and 8002") {
		t.Fatalf("progress = %#v, want service start and verify progress", progress)
	}
}

func TestWindowsServiceLaunchCommandFitsWindowsCommandLineLimit(t *testing.T) {
	command := windowsServiceLaunchCommand("C:/Users/perflab1/AppData/Local/Temp/noca-services/0.0.63", "NOCAServices-0-0-63")
	if len(command) >= 8000 {
		t.Fatalf("windowsServiceLaunchCommand length = %d, want below Windows cmd.exe limit", len(command))
	}
}

func TestWindowsWriteASCIIFileCommandReturnsDecodedContent(t *testing.T) {
	command := windowsWriteASCIIFileCommand("C:/Temp/noca-launch.ps1", "Write-Output 'hello'")
	script, ok := decodedPowerShellCommand(t, command)
	if !ok {
		t.Fatalf("command = %q, want encoded PowerShell command", command)
	}
	if !strings.Contains(script, "return $reader.ReadToEnd()") {
		t.Fatalf("script = %q, want decode helper to return file content", script)
	}
	if !strings.Contains(script, "Get-Item -LiteralPath 'C:/Temp/noca-launch.ps1' -ErrorAction Stop") {
		t.Fatalf("script = %q, want staged file existence check", script)
	}
	if !strings.Contains(script, "staged file is empty") {
		t.Fatalf("script = %q, want staged file length check", script)
	}
	if strings.Contains(script, "$content = $reader.ReadToEnd()") {
		t.Fatalf("script = %q, want no local-only content assignment inside helper", script)
	}
	if decoded := decodedASCIIBase64PowerShellLiterals(t, script); decoded != "Write-Output 'hello'" {
		t.Fatalf("decoded payload = %q, want file content", decoded)
	}
}

func TestWindowsWriteASCIIFileCommandFitsWindowsCommandLineLimitForVerifier(t *testing.T) {
	verifyScript := windowsServiceVerifyScript()
	if !strings.Contains(verifyScript, "--ssl-no-revoke --cacert") {
		t.Fatalf("windows verifier must tolerate unavailable private-CA revocation status:\n%s", verifyScript)
	}
	command := windowsWriteASCIIFileCommand("C:/Users/local-abpillai/AppData/Local/Temp/noca-services/0.0.63/noca-verify.ps1", verifyScript)
	if len(command) >= 8000 {
		t.Fatalf("windowsWriteASCIIFileCommand verifier length = %d, want below Windows cmd.exe limit", len(command))
	}
}

func TestRemoteServiceInstallerWritesWindowsScriptsBeforeLaunch(t *testing.T) {
	var commands []string
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		RunCommand: func(_ context.Context, _ sshClient, cmd string) (string, error) {
			commands = append(commands, cmd)
			return "", nil
		},
	}

	client := &fakeSSHClient{}
	err := installer.writeWindowsLaunchFiles(context.Background(), client, "C:/Temp/noca-services/0.0.63", "NOCAServices-0-0-63")
	if err != nil {
		t.Fatalf("writeWindowsLaunchFiles() error = %v", err)
	}
	for _, want := range []string{
		"C:/Temp/noca-services/0.0.63/noca-launch.cmd",
		"C:/Temp/noca-services/0.0.63/noca-launch.ps1",
		"C:/Temp/noca-services/0.0.63/noca-verify.ps1",
		"Set-Content -LiteralPath",
		"staged file is empty",
	} {
		if !strings.Contains(decodedPowerShellScriptContaining(t, commands, want), want) {
			t.Fatalf("commands = %#v, want %q", commands, want)
		}
	}
}

func TestSFTPRemotePathUsesWindowsOpenSSHAbsolutePath(t *testing.T) {
	tests := []struct {
		name string
		in   string
		want string
	}{
		{
			name: "windows drive path",
			in:   `C:/Users/local-samirn/AppData/Local/Temp/noca-services/archive.zip`,
			want: `/C:/Users/local-samirn/AppData/Local/Temp/noca-services/archive.zip`,
		},
		{
			name: "windows backslash path",
			in:   `C:\Users\local-samirn\AppData\Local\Temp\noca-services\archive.zip`,
			want: `/C:/Users/local-samirn/AppData/Local/Temp/noca-services/archive.zip`,
		},
		{
			name: "unix path",
			in:   `/tmp/noca-services/archive.tgz`,
			want: `/tmp/noca-services/archive.tgz`,
		},
		{
			name: "relative path",
			in:   `relative/archive.tgz`,
			want: `relative/archive.tgz`,
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if got := sftpRemotePath(tt.in); got != tt.want {
				t.Fatalf("sftpRemotePath(%q) = %q, want %q", tt.in, got, tt.want)
			}
		})
	}
}

func TestCopySFTPWithProgressDoesNotReportCompletionOnError(t *testing.T) {
	total := int64(progressReportEveryBytes)
	dst := fakeConcurrentSFTPWriter{written: total, err: errors.New("remote write failed"), drain: true}
	var progress []string

	written, err := copySFTPWithProgress(dst, bytes.NewReader(make([]byte, total)), total, "Uploaded archive", func(message string) {
		progress = append(progress, message)
	})

	if err == nil {
		t.Fatal("copySFTPWithProgress() error = nil, want remote write error")
	}
	if written != total {
		t.Fatalf("copySFTPWithProgress() written = %d, want %d", written, total)
	}
	if len(progress) != 0 {
		t.Fatalf("progress = %#v, want no successful completion progress on error", progress)
	}
}

type fakeConcurrentSFTPWriter struct {
	written int64
	err     error
	drain   bool
}

func (w fakeConcurrentSFTPWriter) ReadFromWithConcurrency(r io.Reader, _ int) (int64, error) {
	if w.drain {
		_, _ = io.Copy(io.Discard, r)
	}
	return w.written, w.err
}

func TestRemoteServiceInstallerInstallWindowsDoesNotCheckPythonWhenStartingExecutables(t *testing.T) {
	var commands []string
	var progress []string
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		UploadArchive: func(context.Context, sshClient, string, string) error {
			return nil
		},
		RunCommand: func(_ context.Context, _ sshClient, cmd string) (string, error) {
			commands = append(commands, cmd)
			if isWindowsTempDirDetectTestCommand(cmd) {
				return `C:\Temp`, nil
			}
			return "", nil
		},
	}

	err := installer.Install(context.Background(), InstallOptions{
		Connection: SSHConnectionInfo{
			Host:     "10.0.0.41",
			Port:     22,
			Username: "Administrator",
			Password: "secret",
		},
		ServiceAuthToken: "service-token",
		ServiceTLS:       testServiceTLSMaterial(),
		Package: ServicePackageRef{
			Platform:  "windows",
			Version:   "0.0.60",
			FileName:  "noca-controllers-windows-v0.0.60.zip",
			LocalPath: `C:\Temp\archive.zip`,
		},
		Progress: func(message string) {
			progress = append(progress, message)
		},
	})
	if err != nil {
		t.Fatalf("Install() error = %v", err)
	}
	joined := strings.Join(commands, "\n")
	for _, forbidden := range []string{"Resolve-ExistingNOCAPython311", "Install-NOCAPython311", `C:\Python311\python.exe`, "PYTHON_PATH", "PYTHON_CMD"} {
		if strings.Contains(joined, forbidden) {
			t.Fatalf("commands = %#v, want no Windows Python setup %q", commands, forbidden)
		}
	}
	if containsString(progress, "Windows Python 3.11 found") {
		t.Fatalf("progress = %#v, want no Python detection progress", progress)
	}
	launchScript := decodedPowerShellLaunchScript(t, commands)
	if !strings.Contains(launchScript, "call run_executables.bat") {
		t.Fatalf("launch script = %q, want batch launcher", launchScript)
	}
}

func TestRemoteServiceInstallerInstallFailsWhenUploadFails(t *testing.T) {
	var commands []string
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		UploadArchive: func(context.Context, sshClient, string, string) error {
			return errors.New("upload failed")
		},
		RunCommand: func(_ context.Context, _ sshClient, cmd string) (string, error) {
			commands = append(commands, cmd)
			return "", nil
		},
	}

	err := installer.Install(context.Background(), InstallOptions{
		Connection: SSHConnectionInfo{
			Host:     "10.0.0.20",
			Port:     22,
			Username: "ubuntu",
			Password: "secret",
		},
		ServiceAuthToken: "service-token",
		ServiceTLS:       testServiceTLSMaterial(),
		Package: ServicePackageRef{
			Platform:  "linux-x86_64",
			Version:   "0.0.60",
			FileName:  "noca-controllers-linux-x86_64-v0.0.60.tar.gz",
			LocalPath: "/tmp/archive.tgz",
		},
	})
	if err == nil {
		t.Fatal("Install() error = nil, want upload failure")
	}
	if !strings.Contains(err.Error(), "upload archive") {
		t.Fatalf("Install() error = %v, want upload error", err)
	}
	if containsCommand(commands, "tar -xzf") || containsCommand(commands, "./run_executables.sh") {
		t.Fatalf("commands = %#v, want no extract or launch after upload failure", commands)
	}
}

func TestRemoteServiceInstallerInstallFailsWhenLinuxExtractionFails(t *testing.T) {
	var commands []string
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		UploadArchive: func(context.Context, sshClient, string, string) error {
			return nil
		},
		RunCommand: func(_ context.Context, _ sshClient, cmd string) (string, error) {
			if strings.Contains(cmd, "NOCA_SERVICES_STOPPED=true") {
				return "NOCA_SERVICES_STOPPED=true", nil
			}
			commands = append(commands, cmd)
			if strings.Contains(cmd, "tar -xzf") {
				return "", errors.New("extract failed")
			}
			return "", nil
		},
	}

	err := installer.Install(context.Background(), InstallOptions{
		Connection: SSHConnectionInfo{
			Host:     "10.0.0.20",
			Port:     22,
			Username: "ubuntu",
			Password: "secret",
		},
		ServiceAuthToken: "service-token",
		ServiceTLS:       testServiceTLSMaterial(),
		Package: ServicePackageRef{
			Platform:  "linux-x86_64",
			Version:   "0.0.60",
			FileName:  "noca-controllers-linux-x86_64-v0.0.60.tar.gz",
			LocalPath: "/tmp/archive.tgz",
		},
	})
	if err == nil {
		t.Fatal("Install() error = nil, want extraction failure")
	}
	if !strings.Contains(err.Error(), "extract service package") {
		t.Fatalf("Install() error = %v, want extraction error", err)
	}
	if !containsCommand(commands, "tar -xzf") {
		t.Fatalf("commands = %#v, want extraction command", commands)
	}
	if containsCommand(commands, "./run_executables.sh") {
		t.Fatalf("commands = %#v, want no launcher after extraction failure", commands)
	}
}

func TestRemoteServiceInstallerInstallFailsWhenWindowsLaunchFails(t *testing.T) {
	var commands []string
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		UploadArchive: func(context.Context, sshClient, string, string) error {
			return nil
		},
		RunCommand: func(_ context.Context, _ sshClient, cmd string) (string, error) {
			commands = append(commands, cmd)
			switch {
			case isWindowsTempDirDetectTestCommand(cmd):
				return `C:\Temp`, nil
			case cmd == `powershell -NoProfile -Command "& { New-Item -ItemType Directory -Force -LiteralPath 'C:/Temp/noca-services/0.0.60' }"`:
				return "", nil
			case cmd == `powershell -NoProfile -Command "& { Expand-Archive -ErrorAction Stop -Force -LiteralPath 'C:/Temp/noca-services/0.0.60/noca-controllers-windows-v0.0.60.zip' -DestinationPath 'C:/Temp/noca-services/0.0.60' }"`:
				return "", nil
			case strings.Contains(cmd, "-EncodedCommand"):
				script, ok := decodedPowerShellCommand(t, cmd)
				if ok && strings.Contains(script, "Start-ScheduledTask") {
					return "", errors.New("launch failed")
				}
				return "", nil
			default:
				return "", nil
			}
		},
	}

	err := installer.Install(context.Background(), InstallOptions{
		Connection: SSHConnectionInfo{
			Host:     "10.0.0.40",
			Port:     22,
			Username: "Administrator",
			Password: "secret",
		},
		ServiceAuthToken: "service-token",
		ServiceTLS:       testServiceTLSMaterial(),
		Package: ServicePackageRef{
			Platform:  "windows",
			Version:   "0.0.60",
			FileName:  "noca-controllers-windows-v0.0.60.zip",
			LocalPath: `C:\Temp\archive.zip`,
		},
		WindowsPythonPath: `C:\Python312\python.exe`,
	})
	if err == nil {
		t.Fatal("Install() error = nil, want launcher failure")
	}
	if !strings.Contains(err.Error(), "launch service package") {
		t.Fatalf("Install() error = %v, want launch error", err)
	}
	if !containsCommand(commands, "Expand-Archive") || !strings.Contains(decodedPowerShellLaunchScript(t, commands), "Start-ScheduledTask") {
		t.Fatalf("commands = %#v, want windows extract and launch", commands)
	}
}

func TestRemoteServiceInstallerInstallFailsWhenWindowsServiceVerificationFails(t *testing.T) {
	var commands []string
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
		UploadArchive: func(context.Context, sshClient, string, string) error {
			return nil
		},
		RunCommand: func(_ context.Context, _ sshClient, cmd string) (string, error) {
			commands = append(commands, cmd)
			switch {
			case isWindowsTempDirDetectTestCommand(cmd):
				return `C:\Temp`, nil
			case strings.Contains(cmd, "noca-verify.ps1"):
				return "verifier saw missing port 8000", errors.New("NOCA services are not listening on ports: 8000")
			case strings.Contains(cmd, "-EncodedCommand"):
				return "", nil
			default:
				return "", nil
			}
		},
	}

	err := installer.Install(context.Background(), InstallOptions{
		Connection: SSHConnectionInfo{
			Host:     "10.0.0.40",
			Port:     22,
			Username: "Administrator",
			Password: "secret",
		},
		ServiceAuthToken: "service-token",
		ServiceTLS:       testServiceTLSMaterial(),
		Package: ServicePackageRef{
			Platform:  "windows",
			Version:   "0.0.60",
			FileName:  "noca-controllers-windows-v0.0.60.zip",
			LocalPath: `C:\Temp\archive.zip`,
		},
		WindowsPythonPath: `C:\Python312\python.exe`,
	})
	if err == nil {
		t.Fatal("Install() error = nil, want service verification failure")
	}
	for _, want := range []string{
		"verify service package",
		"NOCA services are not listening on ports: 8000",
		"verify output: verifier saw missing port 8000",
	} {
		if !strings.Contains(err.Error(), want) {
			t.Fatalf("Install() error = %v, want %q", err, want)
		}
	}
	if containsCommand(commands, "Remove-Item -Force -Recurse") {
		t.Fatalf("commands = %#v, want no cleanup after verification failure", commands)
	}
}

func TestRemoteServiceInstallerRejectsUnsupportedPlatform(t *testing.T) {
	installer := RemoteServiceInstaller{verifyPackage: fixtureServicePackageVerifier, LockServices: noOpServiceLock,
		UploadText: testRemoteTextUpload,
		Dial: func(context.Context, string, string, *ssh.ClientConfig) (sshClient, error) {
			return &fakeSSHClient{}, nil
		},
	}
	err := installer.Install(context.Background(), InstallOptions{
		Connection: SSHConnectionInfo{
			Host:     "10.0.0.30",
			Port:     22,
			Username: "ubuntu",
			Password: "secret",
		},
		ServiceAuthToken: "service-token",
		ServiceTLS:       testServiceTLSMaterial(),
		Package: ServicePackageRef{
			Platform:  "plan9",
			Version:   "0.0.60",
			FileName:  "noca-controllers-plan9-v0.0.60.tar.gz",
			LocalPath: "/tmp/archive.tgz",
		},
	})
	if err == nil {
		t.Fatal("Install() error = nil, want unsupported platform")
	}
	if !strings.Contains(err.Error(), "unsupported service package platform") {
		t.Fatalf("Install() error = %v, want unsupported platform error", err)
	}
}

func containsCommand(commands []string, want string) bool {
	for _, cmd := range commands {
		if strings.Contains(cmd, want) {
			return true
		}
	}
	return false
}

func assertComputerHTTPSReadiness(t *testing.T, script string) {
	t.Helper()
	if !strings.Contains(script, "health/ready") || !strings.Contains(script, "--cacert") ||
		strings.Contains(script, "http://127.0.0.1") || strings.Contains(script, "/debug/health") {
		t.Fatalf("script must use verified HTTPS readiness without HTTP fallback:\n%s", script)
	}
}

func isWindowsTempDirDetectTestCommand(cmd string) bool {
	return cmd == windowsTempDirCommand()
}

func assertCommandOrder(t *testing.T, commands []string, wants ...string) {
	t.Helper()

	lastIndex := -1
	for _, want := range wants {
		index := commandIndex(commands, want)
		if index < 0 {
			t.Fatalf("commands = %#v, want command containing %q", commands, want)
		}
		if index <= lastIndex {
			t.Fatalf("commands = %#v, want %q after previous checked command", commands, want)
		}
		lastIndex = index
	}
}

func commandIndex(commands []string, want string) int {
	for idx, cmd := range commands {
		if strings.Contains(cmd, want) {
			return idx
		}
	}
	return -1
}

func decodedPowerShellLaunchScript(t *testing.T, commands []string) string {
	t.Helper()

	var scripts []string
	for _, cmd := range commands {
		script, ok := decodedPowerShellCommand(t, cmd)
		if !ok || !strings.Contains(script, "noca-launch") {
			continue
		}
		scripts = append(scripts, script, decodedASCIIBase64PowerShellLiterals(t, script))
	}
	if len(scripts) == 0 {
		t.Fatalf("commands = %#v, want encoded PowerShell launch commands", commands)
	}
	return strings.Join(scripts, "\n")
}

func decodedASCIIBase64PowerShellLiterals(t *testing.T, script string) string {
	t.Helper()

	const marker = "Convert-NOCACompressedBase64ToString '"
	var decoded []string
	remaining := script
	for {
		index := strings.Index(remaining, marker)
		if index < 0 {
			break
		}
		remaining = remaining[index+len(marker):]
		end := strings.Index(remaining, "'")
		if end < 0 {
			t.Fatalf("script = %q, want closing base64 literal quote", script)
		}
		data, err := base64.StdEncoding.DecodeString(remaining[:end])
		if err != nil {
			t.Fatalf("DecodeString() error = %v", err)
		}
		reader, err := gzip.NewReader(bytes.NewReader(data))
		if err != nil {
			t.Fatalf("gzip.NewReader() error = %v", err)
		}
		value, err := io.ReadAll(reader)
		if closeErr := reader.Close(); closeErr != nil && err == nil {
			err = closeErr
		}
		if err != nil {
			t.Fatalf("ReadAll() error = %v", err)
		}
		decoded = append(decoded, string(value))
		remaining = remaining[end+1:]
	}
	return strings.Join(decoded, "\n")
}

func decodedPowerShellScriptContaining(t *testing.T, commands []string, want string) string {
	t.Helper()

	for _, cmd := range commands {
		script, ok := decodedPowerShellCommand(t, cmd)
		if !ok {
			continue
		}
		scriptWithPayloads := script + "\n" + decodedASCIIBase64PowerShellLiterals(t, script)
		if strings.Contains(scriptWithPayloads, want) {
			return scriptWithPayloads
		}
	}

	t.Fatalf("commands = %#v, want encoded PowerShell command containing %q", commands, want)
	return ""
}

func decodedPowerShellCommand(t *testing.T, cmd string) (string, bool) {
	t.Helper()

	const marker = "-EncodedCommand "
	index := strings.Index(cmd, marker)
	if index < 0 {
		return "", false
	}
	encoded := strings.TrimSpace(cmd[index+len(marker):])
	data, err := base64.StdEncoding.DecodeString(encoded)
	if err != nil {
		t.Fatalf("DecodeString() error = %v", err)
	}
	if len(data)%2 != 0 {
		t.Fatalf("encoded PowerShell command has odd byte length %d", len(data))
	}
	values := make([]uint16, len(data)/2)
	for i := range values {
		values[i] = uint16(data[i*2]) | uint16(data[i*2+1])<<8
	}
	return string(utf16.Decode(values)), true
}

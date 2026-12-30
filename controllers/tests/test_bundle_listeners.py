# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check bundle admission without starting or stopping any desktop services."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class BundleListenerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.env = {
            k: v for k, v in os.environ.items()
            if not k.startswith(("NOCA_", "BROWSER_", "TERMINAL_", "COMPUTER_INTERACTION_", "CREDENTIALS_DIRECTORY"))
        }

    def run_shell(self, script, action="start", **settings):
        shutil.copyfile(ROOT / script, self.root / script)
        (self.root / "venv").mkdir(exist_ok=True)
        for service in ("browser", "computer", "terminal"):
            (self.root / f"{service}_controller").touch()
        mac = script == "run_macos.sh"
        for name, command in {
            "uname": "echo Darwin" if mac else "echo Linux",
            "id": "echo 501",
            "shasum": "cat >/dev/null; echo 0123456789abcdef",
            "launchctl": "echo launchctl >> calls; exit 1",
        }.items():
            tool = self.root / name
            tool.write_text("#!/bin/sh\n" + command + "\n")
            tool.chmod(0o755)
        # Valid configurations stop at the next (missing credentials) check.
        env = dict(self.env, PATH=f"{self.root}:{self.env['PATH']}", NOCA_SECURE_CREDENTIALS="1", **settings)
        return subprocess.run(["bash", script, action], cwd=self.root, env=env,
                              capture_output=True, text=True, timeout=10)

    @staticmethod
    def invalid_settings(script):
        services = ("BROWSER",) if script in ("start.sh", "start.bat") else ("BROWSER", "TERMINAL")
        for service in services:
            yield f"{service}_PORT", "18001" if service == "BROWSER" else "18002"
            for blank in ("  ", "\t", " \t "):
                yield f"{service}_HOST", blank

    @unittest.skipIf(os.name == "nt", "POSIX shell fixture")
    def test_bundle_checks_environment_before_starting_services(self):
        for script in ("run_executables.sh", "start.sh", "run_macos.sh"):
            for variable, value in self.invalid_settings(script):
                with self.subTest(script=script, variable=variable, value=value):
                    (self.root / ".env").write_text(f"{variable}='{value}'\n")
                    result = self.run_shell(script)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn(variable, result.stderr)
                    self.assertFalse((self.root / "logs").exists())
            # The terminal source runner already supports custom ports.
            port = 18002 if script == "start.sh" else 8002
            (self.root / ".env").write_text(f"BROWSER_PORT=8001\nTERMINAL_PORT={port}\n")
            result = self.run_shell(script)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn({
                "start.sh": "NOCA_SERVICE_TLS_CERT_FILE",
                "run_executables.sh": "secure service credentials are missing",
                "run_macos.sh": "Missing or unreadable credential",
            }[script], result.stdout + result.stderr)
        self.assertFalse((self.root / "calls").exists())

    @unittest.skipIf(os.name == "nt", "POSIX shell fixture")
    def test_mac_health_host_checked_before_launch_but_stop_remains_available(self):
        for variable in ("BROWSER_HOST", "TERMINAL_HOST"):
            for host, health, accepted in (
                ("0.0.0.0", "localhost", True), ("127.0.0.1", "localhost", True),
                ("::1", "localhost", True), ("192.0.2.5", "192.0.2.5", True),
                (" LOCALHOST ", "127.0.0.1", True), ("127.0.0.1", "LOCALHOST", True),
                ("NOCA.example", "noca.example", True),
                ("192.0.2.5", "localhost", False), ("::1", "127.0.0.1", False),
            ):
                with self.subTest(variable=variable, host=host, health=health):
                    result = self.run_shell("run_macos.sh", NOCA_SERVICE_HEALTH_HOST=health, **{variable: host})
                    self.assertIn("Missing or unreadable credential" if accepted else variable, result.stderr)
        self.assertFalse((self.root / "calls").exists())
        result = self.run_shell("run_macos.sh", "stop", BROWSER_HOST="192.0.2.5", TERMINAL_PORT="18002")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / "calls").exists())

    @unittest.skipIf(os.name == "nt", "POSIX shell fixture")
    def test_mac_wildcards_match_the_health_address_family_before_launch(self):
        listeners = ("BROWSER_HOST", "TERMINAL_HOST", "COMPUTER_INTERACTION_HOST")
        for health, matching, incompatible in (
            ("127.0.0.1", "0.0.0.0", "::"),
            ("[::1]", "::", "0.0.0.0"),
            ("2001:db8::5", "::", "0.0.0.0"),
        ):
            settings = dict.fromkeys(listeners, matching)
            settings["NOCA_SERVICE_HEALTH_HOST"] = health
            with self.subTest(health=health):
                result = self.run_shell("run_macos.sh", **settings)
                self.assertIn("Missing or unreadable credential", result.stderr)
            for variable in listeners:
                with self.subTest(health=health, variable=variable):
                    result = self.run_shell("run_macos.sh", **{**settings, variable: incompatible})
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn(variable, result.stderr)
        self.assertFalse((self.root / "calls").exists())

    @unittest.skipIf(os.name == "nt", "POSIX shell fixture")
    def test_mac_health_host_accepts_loopback_and_rejects_url_syntax(self):
        listeners = dict(BROWSER_HOST="localhost", TERMINAL_HOST="::1", COMPUTER_INTERACTION_HOST="::")
        for health in ("::1", "[::1]", "LOCALHOST"):
            with self.subTest(health=health):
                result = self.run_shell("run_macos.sh", NOCA_SERVICE_HEALTH_HOST=health, **listeners)
                self.assertIn("Missing or unreadable credential", result.stderr)
        for health in ("localhost:8000", "[::1", "[::1]:8000"):
            with self.subTest(health=health):
                result = self.run_shell("run_macos.sh", NOCA_SERVICE_HEALTH_HOST=health, **listeners)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("NOCA_SERVICE_HEALTH_HOST", result.stderr)
        self.assertFalse((self.root / "calls").exists())
        result = self.run_shell("run_macos.sh", "stop", NOCA_SERVICE_HEALTH_HOST="[::1")
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipIf(os.name == "nt", "POSIX shell fixture")
    def test_mac_status_brackets_ipv6_health_urls_once(self):
        # Simulate healthy service processes without starting any controllers.
        (self.root / "logs").mkdir()
        (self.root / "service-tls").mkdir()
        for name in ("service-auth-token", "service-tls/server-cert.pem",
                     "service-tls/server-key.pem", "service-tls/ca.pem"):
            (self.root / name).write_text("fixture")
        for pid, service in enumerate(("computer", "browser", "terminal"), start=101):
            (self.root / "logs" / f"{service}_controller.pid").write_text(str(pid))
        # The PID liveness check uses a Bash builtin, so PATH cannot stub it.
        (self.root / "builtins.sh").write_text('kill() { [[ "$1" == -0 ]]; }\n')
        for name, body in {
            "ps": 'case "$2" in 101) service=computer ;; 102) service=browser ;; 103) service=terminal ;; esac\n'
                  'echo "$PWD/${service}_controller"',
            "curl": 'for url do :; done\necho "$url" >> urls',
        }.items():
            tool = self.root / name
            tool.write_text("#!/bin/sh\n" + body + "\n")
            tool.chmod(0o755)
        for health in ("::1", "[::1]"):
            with self.subTest(health=health):
                urls = self.root / "urls"
                urls.write_text("")
                result = self.run_shell("run_macos.sh", "status", NOCA_SERVICE_HEALTH_HOST=health,
                                        BASH_ENV=str(self.root / "builtins.sh"))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(urls.read_text().splitlines(), [
                    "https://[::1]:8000/health/live", "https://[::1]:8001/health",
                    "https://[::1]:8002/health", "https://[::1]:8000/health/ready",
                ])

    @unittest.skipUnless(os.name == "nt", "Windows batch fixture")
    def test_windows_checks_listeners_before_provisioning(self):
        for script in ("run_executables.bat", "start.bat"):
            shutil.copyfile(ROOT / script, self.root / script)
            for variable, value in self.invalid_settings(script):
                with self.subTest(script=script, variable=variable, value=value):
                    env = dict(self.env, **{variable: value})
                    result = subprocess.run(["cmd.exe", "/d", "/c", script], cwd=self.root, env=env,
                                            capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn(variable, result.stderr)
            port = "18002" if script == "start.bat" else "8002"
            for hosts in ({}, {"BROWSER_HOST": " localhost\t", "TERMINAL_HOST": "127.0.0.1"}):
                with self.subTest(script=script, hosts=hosts):
                    env = dict(self.env, BROWSER_PORT="8001", TERMINAL_PORT=port, **hosts)
                    result = subprocess.run(["cmd.exe", "/d", "/c", script], cwd=self.root, env=env,
                                            capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("not found", result.stdout)

# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run with the installed wheel's Python and NOCA_TEST_INSTALLED=1."""

import importlib.metadata
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import sysconfig
import tempfile
import unittest


@unittest.skipUnless(os.environ.get("NOCA_TEST_INSTALLED"), "requires a clean wheel installation")
class InstalledPackageTests(unittest.TestCase):
    def test_wheel_requires_patched_dnspython(self):
        """Pip ignores uv.lock and can otherwise retain dnspython 2.9.1 via email-validator."""
        self.assertIn("dnspython>=2.9.2", importlib.metadata.requires("noca-agent"))

    def test_both_entrypoints_report_real_error_exit_codes(self):
        from test_config import VALID
        executable = Path(sysconfig.get_path("scripts")) / ("noca-agent.exe" if os.name == "nt" else "noca-agent")
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "agent.toml"
            config.write_text(VALID + '\n[models.browser_use]\nmodel="browser"\nbase_url="https://browser.example/v1"\n[limits]\nmax_model_requests=80\n')
            malformed = Path(directory) / "bad.toml"
            malformed.write_text('secret_value = ["do-not-echo')
            env = {key: value for key, value in os.environ.items()
                   if not key.startswith(("NOCA_", "PYTHONPATH", "PYTHONHOME"))}
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            cases = [
                (["run", "--task-id", "t"], 2, "invalid_arguments"),
                (["config", "--check"], 2, "invalid_configuration"),
                (["--config", str(malformed), "config"], 2, "invalid_configuration"),
                (["--state-dir", str(Path(directory) / "missing"), "status", "--task-id", "t"], 4, "task_not_found"),
                (["--config", str(config), "resume", "--task-id", "t"], 4, "task_not_found"),
                (["--state-dir", str(Path(directory) / "missing"), "lite-terminate"], 2, "session_not_found"),
                (["lite-request", "--service", "terminal", "--method", "GET", "--path", "/../x"], 2, "invalid_path"),
            ]
            for prefix in ([str(executable)], [sys.executable, "-I", "-B", "-m", "noca_agent"]):
                inspected = subprocess.run([*prefix, "--config", str(config), "config", "--check"],
                                           cwd=directory, env=env, capture_output=True, text=True)
                self.assertEqual(inspected.returncode, 0, inspected.stderr)
                settings = json.loads(inspected.stdout)["data"]
                self.assertEqual(settings["models"]["browser_use"]["model"], "browser")
                self.assertEqual(settings["limits"]["max_model_requests"], 80)
                for args, code, error in cases:
                    with self.subTest(prefix=prefix, args=args):
                        result = subprocess.run([*prefix, *args], cwd=directory, env=env, capture_output=True, text=True)
                        self.assertEqual(result.returncode, code, result.stderr)
                        self.assertEqual(json.loads(result.stdout)["error"]["code"], error)
                        self.assertNotIn("Traceback", result.stderr)
                        self.assertNotIn("do-not-echo", result.stdout + result.stderr)
            self.assertEqual(sorted(p.name for p in Path(directory).iterdir()), ["agent.toml", "bad.toml"])

    def test_wheel_runs_offline_outside_checkout_with_readonly_install(self):
        import noca_agent
        package = Path(noca_agent.__file__).parent
        checkout = Path(__file__).resolve().parents[1]
        self.assertFalse(package.is_relative_to(checkout))
        dist = importlib.metadata.distribution("noca-agent")
        direct = json.loads(dist.read_text("direct_url.json"))
        self.assertFalse(direct.get("dir_info", {}).get("editable", False))
        executable = Path(sysconfig.get_path("scripts")) / ("noca-agent.exe" if os.name == "nt" else "noca-agent")
        self.assertTrue(executable.is_file())
        # The audit hook makes unexpected networking/writes fail on every platform;
        # chmod additionally tests normal read-only package permissions on POSIX.
        guard = '''
import os,sys
def audit(event,args):
    if event.startswith('socket.'):
        raise RuntimeError('unexpected network access')
    if event == 'open':
        mode, flags = args[1], args[2]
        if (isinstance(mode,str) and any(c in mode for c in 'wax+')) or (isinstance(flags,int) and flags & (os.O_WRONLY|os.O_RDWR|os.O_CREAT)):
            raise RuntimeError('unexpected file write')
    if event in {'os.mkdir','os.remove','os.rename','os.rmdir'}:
        raise RuntimeError('unexpected filesystem mutation')
sys.addaudithook(audit)
import runpy
'''
        permissions = {}
        if os.name != "nt":
            for path in [package, *package.rglob("*")]:
                if path.stat().st_uid != os.geteuid():
                    # System/container installs may already be owned by root.
                    self.assertFalse(os.access(path, os.W_OK), str(path))
                    continue
                permissions[path] = stat.S_IMODE(path.stat().st_mode)
                path.chmod(permissions[path] & ~0o222)
        try:
            with tempfile.TemporaryDirectory() as directory:
                env = {key: value for key, value in os.environ.items()
                       if not key.startswith(("NOCA_", "PYTHONPATH", "PYTHONHOME"))}
                env["PYTHONDONTWRITEBYTECODE"] = "1"
                for args in (["--help"], ["run", "--help"], ["config"], ["lite-tools"]):
                    commands = [
                        [sys.executable, "-I", "-B", "-c", guard + "runpy.run_module('noca_agent',run_name='__main__')", *args],
                        [str(executable), *args],
                    ]
                    if os.name != "nt":
                        commands.append([sys.executable, "-I", "-B", "-c", guard + f"runpy.run_path({str(executable)!r},run_name='__main__')", *args])
                    for command in commands:
                        with self.subTest(command=command[-3:]):
                            result = subprocess.run(command, cwd=directory, env=env, text=True, capture_output=True)
                            self.assertEqual(result.returncode, 0, result.stderr)
                            self.assertTrue(result.stdout)
                imports = subprocess.run([sys.executable, "-I", "-B", "-c", guard + "import noca_agent, noca_agent.cli, noca_agent.config"],
                                         cwd=directory, env=env, text=True, capture_output=True)
                self.assertEqual(imports.returncode, 0, imports.stderr)
                self.assertEqual(list(Path(directory).iterdir()), [])
        finally:
            for path, mode in permissions.items():
                path.chmod(mode)


if __name__ == "__main__":
    unittest.main()

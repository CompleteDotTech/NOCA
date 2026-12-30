"""Exercise the shared build and source launch with harmless fake executables."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


def executable(path, contents):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents, encoding="utf-8")
    path.chmod(0o755)


class DeploymentTests(unittest.TestCase):
    def test_ci_suites_install_runtime_and_test_dependencies(self):
        import yaml
        workflow = yaml.safe_load((ROOT.parent / ".github/workflows/ci-controllers.yml").read_text())
        job = workflow["jobs"]["test"]
        platforms = {p["platform"]: p["runner"] for p in job["strategy"]["matrix"]["include"]}
        self.assertEqual(platforms, {
            "linux-amd64": "ubuntu-24.04",
            "linux-arm64": "ubuntu-24.04-arm",
            "windows-amd64": "windows-2025",
            "macos-arm64": "${{ github.repository == 'NVIDIA/NOCA' && "
                           "fromJSON('[\"self-hosted\", \"macOS\", \"ARM64\"]') || 'macos-15' }}",
        })
        self.assertEqual(job["if"], "github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository")
        steps = [s.get("run", "") for s in job["steps"]]
        environment = next(i for i, text in enumerate(steps) if "uv venv" in text)
        install = next(i for i, text in enumerate(steps) if "--require-hashes" in text)
        tests = [i for i, text in enumerate(steps) if "unittest discover" in text]
        self.assertEqual(len(tests), 2)
        self.assertTrue(all(i > install for i in tests))
        self.assertLess(environment, install)
        self.assertIn('--managed-python --python 3.12', steps[environment])
        self.assertIn('$RUNNER_TEMP/controllers-tests', steps[environment])
        self.assertIn('$environment/Scripts', steps[environment])
        self.assertIn('$environment/bin', steps[environment])
        self.assertIn('GITHUB_ENV', steps[environment])
        self.assertIn('GITHUB_PATH', steps[environment])
        self.assertNotIn('--system', steps[install])
        self.assertIn("requirements-test.lock", steps[install])

    def test_linux_builds_install_pygobject_native_dependencies(self):
        script = (ROOT / "scripts/ci-linux-build.sh").read_text()
        dependencies = {"gobject-introspection-devel", "cairo-devel", "cairo-gobject-devel",
                        "pkgconf-pkg-config", "gperf", "ninja-build", "freetype-devel"}
        for dependency in dependencies:
            self.assertIn(dependency, script)
        native_build = script.index("bash scripts/build_secure_linux_runtime.sh")
        self.assertNotIn("dnf ", script[native_build:])
        self.assertIn("export SKIP_SYSTEM_DEPENDENCIES=1", script)

    @unittest.skipIf(os.name == "nt", "requires POSIX shell and executable fixtures")
    def test_shared_build_selects_three_current_services(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "scripts").mkdir()
            shutil.copy(ROOT / "scripts/build_executables.sh", root / "scripts")
            (root / "venv/bin").mkdir(parents=True)
            (root / "venv/bin/activate").write_text('export PATH="$PWD/venv/bin:$PATH"\ndeactivate() { :; }\n', encoding="utf-8")
            recorder = '#!/bin/sh\nprintf "%s\\n" "$*" >> "$BUILD_CALLS"\n'
            executable(root / "venv/bin/python", recorder)
            executable(root / "venv/bin/pyinstaller", recorder)
            calls = root / "calls"
            result = subprocess.run(["bash", "scripts/build_executables.sh"], cwd=root,
                                    env=dict(os.environ, BUILD_CALLS=str(calls)), capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            recorded = calls.read_text(encoding="utf-8")
            self.assertIn("-r computer_controller/requirements-build.txt", recorded)
            self.assertIn("computer_controller/packaging/computer_controller.spec", recorded)
            self.assertIn("scripts/browser_controller_linux.spec", recorded)
            self.assertIn("scripts/terminal_controller.spec", recorded)
            self.assertNotIn("scripts/legacy_computer_controller.spec", recorded)

    @unittest.skipIf(os.name == "nt", "requires POSIX shell and executable fixtures")
    def test_source_launch_uses_repo_root_module_and_port_8000(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copy(ROOT / "start.sh", root)
            for name in ("browser_controller", "computer_controller", "terminal_controller"):
                (root / name).mkdir()
            calls = root / "calls"
            calls.mkdir()
            executable(root / "venv/bin/python", '''#!/bin/sh
case "$*" in
  "-m computer_controller.run_server")
    printf '%s\\n' "$PWD" "$COMPUTER_INTERACTION_PORT" "$NOCA_SERVICE_AUTH_TOKEN_FILE" > "$LAUNCH_CALLS/computer"
    ;;
esac
''')
            for name in ("sleep", "pgrep", "lsof"):
                executable(root / "bin" / name, "#!/bin/sh\nexit 0\n")
            authority = root / "Xauthority"
            authority.touch()
            result = subprocess.run(["bash", "start.sh"], cwd=root, capture_output=True, text=True, encoding="utf-8",
                                    env=dict(os.environ, PATH=f"{root / 'bin'}:{os.environ['PATH']}",
                                             LAUNCH_CALLS=str(calls), XAUTHORITY=str(authority),
                                             NOCA_START_MODE="background", COMPUTER_INTERACTION_PORT="9999",
                                             NOCA_SERVICE_AUTH_TOKEN_FILE=str(root / "token"),
                                             NOCA_SERVICE_TLS_CERT_FILE="test-cert", NOCA_SERVICE_TLS_KEY_FILE="test-key"))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual((calls / "computer").read_text(encoding="utf-8").splitlines(),
                             [str(root.resolve()), "8000", str(root / "token")])
            self.assertTrue((root / "logs/computer_controller.pid").exists())
            self.assertFalse((root / "logs/computer_use.pid").exists())

    def test_packaged_discovery_and_windows_module_launch(self):
        transport = json.loads((ROOT / "service-transport.json").read_text(encoding="utf-8"))
        self.assertEqual(transport["services"]["computer_use"], "https")
        source = (ROOT / "start.bat").read_text(encoding="utf-8")
        self.assertIn('set "COMPUTER_INTERACTION_PORT=8000"', source)
        self.assertIn(' /D "%SCRIPT_DIR%" "%SCRIPT_DIR%venv\\Scripts\\python.exe" -m computer_controller.run_server', source)
        for path in ("run_executables.sh", "run_executables.bat"):
            runner = (ROOT / path).read_text(encoding="utf-8")
            self.assertIn("computer_controller", runner)
            self.assertIn("COMPUTER_INTERACTION_PORT=8000", runner)
        stage = (ROOT / "scripts/stage_package.py").read_text()
        self.assertIn('"computer_controller"', stage)
        self.assertNotIn('"computer-use-service"', stage)



if __name__ == "__main__":
    unittest.main()

"""Mac packaging and fail-closed launcher admission checks."""

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import tarfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class MacOSDeploymentTests(unittest.TestCase):
    def test_package_verifier_accepts_mac_without_linux_host_setup(self):
        spec = importlib.util.spec_from_file_location("verify_artifacts", ROOT / "scripts/verify_service_artifacts.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory) / "macos-arm64"
            package.mkdir()
            for name in module.REQUIRED_HELPER_FILES["macos"]:
                (package / name).touch()
            (package / "service-transport.json").write_text(json.dumps({"services": {
                "computer_use": "https", "browser_use": "https", "terminal_use": "https",
            }}))
            result = subprocess.run([os.sys.executable, str(ROOT / "scripts/verify_service_artifacts.py"), str(package)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            (package / "run_macos.sh").unlink()
            result = subprocess.run([os.sys.executable, str(ROOT / "scripts/verify_service_artifacts.py"), str(package)], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("run_macos.sh", result.stderr)

    @unittest.skipIf(os.name == "nt", "POSIX packaging fixture")
    def test_mac_archive_contains_notices_and_dependency_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory)
            root = checkout / "controllers"
            (root / "scripts").mkdir(parents=True)
            (root / "dist").mkdir()
            site_packages = checkout / "site-packages"
            notices = []
            for package, version in (("MouseInfo", "0.1.3"), ("PyGetWindow", "0.0.9")):
                metadata = site_packages / f"{package}-{version}.dist-info" / "METADATA"
                metadata.parent.mkdir(parents=True)
                metadata.write_text(f"Name: {package}\nVersion: {version}\n", encoding="utf-8")
                relative = (Path("third_party/licenses/python") / f"{package.lower()}@{version}"
                            / "upstream-reference/LICENSE.txt")
                target = checkout / relative
                target.parent.mkdir(parents=True)
                shutil.copyfile(ROOT.parent / relative, target)
                notices.append(relative.as_posix())
            for name in ("package_macos.sh", "stage_package.py", "verify_service_artifacts.py"):
                shutil.copyfile(ROOT / "scripts" / name, root / "scripts" / name)
            for name in ("browser_controller", "computer_controller", "terminal_controller"):
                (root / "dist" / name).write_bytes(b"synthetic Mach-O fixture")
            for name in ("run_executables.sh", "run_macos.sh", "service-transport.json", "LICENSE", "NOTICE", "THIRD_PARTY_NOTICES.md"):
                shutil.copyfile(ROOT / name, root / name)
            tools = root / "bin"
            tools.mkdir()
            for name, body in {
                "uname": 'if [ "$1" = "-s" ]; then echo Darwin; else echo arm64; fi',
                "file": 'echo "Mach-O executable arm64"',
                "lipo": "exit 0",
                "codesign": "exit 0",
            }.items():
                path = tools / name
                path.write_text("#!/bin/sh\n" + body + "\n")
                path.chmod(0o755)
            environment = dict(os.environ, PATH=f"{tools}:{os.environ['PATH']}", PYTHONPATH=str(site_packages),
                               NOCA_BUILD_PYTHON=os.sys.executable,
                               NOCA_PACKAGE_TAG="v1.2.3")
            result = subprocess.run(["bash", str(root / "scripts/package_macos.sh")],
                                    env=environment, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            with tarfile.open(root / "dist/noca-controllers-macos-arm64-v1.2.3.tar.gz") as archive:
                members = {name.removeprefix("./"): name for name in archive.getnames()}
                self.assertTrue({"LICENSE", "NOTICE", "THIRD-PARTY.txt", "THIRD_PARTY_NOTICES.md",
                                 "third_party/SUMMARY.csv", "third_party/LICENSE_SOURCES.json"} <= members.keys())
                for notice in notices:
                    with archive.extractfile(members[notice]) as packaged:
                        self.assertEqual(packaged.read(), (ROOT.parent / notice).read_bytes())

    @unittest.skipIf(os.name == "nt", "POSIX shell fixture")
    def test_missing_credentials_does_not_submit_jobs_and_releases_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copy(ROOT / "run_macos.sh", root)
            commands = root / "bin"
            commands.mkdir()
            for name, body in {
                "uname": "echo Darwin",
                "id": "echo 501",
                # The package label is irrelevant here; do not require the
                # macOS shasum utility on the Linux test runner.
                "shasum": "cat >/dev/null; echo 0123456789abcdef",
                "launchctl": 'echo unexpected-launch >> "$LAUNCH_CALLS"; exit 1',
            }.items():
                file = commands / name
                file.write_text("#!/bin/sh\n" + body + "\n")
                file.chmod(0o755)
            env = {key: value for key, value in os.environ.items() if not key.startswith("NOCA_")}
            env.update(PATH=f"{commands}:{env['PATH']}", LAUNCH_CALLS=str(root / "calls"))
            result = subprocess.run(["bash", str(root / "run_macos.sh"), "start"], env=env, text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Missing or unreadable credential", result.stderr)
            self.assertFalse((root / "calls").exists())
            self.assertFalse((root / "logs/macos-launcher.lock").exists())


if __name__ == "__main__":
    unittest.main()

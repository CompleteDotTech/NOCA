# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Checks for the publishing evidence validator; no registry or model required."""

import importlib.util
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import tomllib
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check-publishing.py"


@unittest.skipUnless(SCRIPT.with_name("apt-update.sh").is_file(), "source-checkout APT tool tests")
class AptUpdateTests(unittest.TestCase):
    def test_package_download_retries_refresh_indexes_before_installing_once(self):
        """Recover missing archives, but never install partial downloads or retry dpkg."""
        for failures, install_status in ((0, 0), (2, 0), (3, 0), (0, 42)):
            with self.subTest(failures=failures, install_status=install_status), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                apt = root / "apt-get"
                apt.write_text('''#!/bin/sh
echo "$*" >> "$CALLS"
case "$*" in
  *--download-only*)
    echo download >> "$DOWNLOADS"
    count=$(wc -l < "$DOWNLOADS")
    [ "$count" -gt "$FAILURES" ] ;;
  *--no-download*) exit "$INSTALL_STATUS" ;;
  *) exit 0 ;;
esac
''')
                apt.chmod(0o755)
                sleep = root / "sleep"
                sleep.write_text('#!/bin/sh\necho "$*" >> "$DELAYS"\n')
                sleep.chmod(0o755)
                calls, delays = root / "calls", root / "delays"
                result = subprocess.run(
                    ["sh", str(SCRIPT.with_name("apt-update.sh")), "-y", "--no-install-recommends", "example=1.2"],
                    env={**os.environ, "PATH": str(root) + os.pathsep + os.environ["PATH"],
                         "CALLS": str(calls), "DOWNLOADS": str(root / "downloads"),
                         "DELAYS": str(delays), "FAILURES": str(failures),
                         "INSTALL_STATUS": str(install_status)},
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode, 1 if failures == 3 else install_status, result.stderr)
                lines = calls.read_text().splitlines()
                attempts = min(failures + 1, 3)
                self.assertEqual(len(lines), attempts * 2 + (failures < 3))
                for index in range(attempts):
                    self.assertTrue(lines[index * 2].endswith(" update"))
                    self.assertIn("--download-only install -y --no-install-recommends example=1.2", lines[index * 2 + 1])
                if failures < 3:
                    self.assertEqual(lines[-1], "--no-download install -y --no-install-recommends example=1.2")
                self.assertEqual(delays.read_text().splitlines() if delays.exists() else [],
                                 ["30", "60"][:attempts - 1])

    def test_refresh_retries_transient_failures_and_stops_on_persistent_failure(self):
        """A failed refresh cannot silently proceed with stale package indexes."""
        for failures, attempts, status in ((0, 1, 0), (2, 3, 0), (3, 3, 1)):
            with self.subTest(failures=failures), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                apt = root / "apt-get"
                apt.write_text('#!/bin/sh\n'
                               'echo "$*" >> "$CALLS"\n'
                               'count=$(wc -l < "$CALLS")\n'
                               '[ "$count" -gt "$FAILURES" ]\n')
                apt.chmod(0o755)
                sleep = root / "sleep"
                sleep.write_text('#!/bin/sh\nexit 0\n')
                sleep.chmod(0o755)
                calls = root / "calls"
                result = subprocess.run(
                    ["sh", str(SCRIPT.with_name("apt-update.sh"))],
                    env={**os.environ, "PATH": str(root) + os.pathsep + os.environ["PATH"],
                         "CALLS": str(calls), "FAILURES": str(failures)},
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode, status, result.stderr)
                lines = calls.read_text().splitlines()
                self.assertEqual(len(lines), attempts)
                for line in lines:
                    self.assertIn("Acquire::By-Hash=force", line)
                    self.assertIn("APT::Update::Error-Mode=any", line)


@unittest.skipUnless(SCRIPT.is_file(), "source-checkout publishing tool tests")
class PublishingChecks(unittest.TestCase):
    def test_source_collection_reports_all_uncovered_packages_before_downloading(self):
        """Keep source coverage fail-closed while reporting the complete inventory drift."""
        spec = importlib.util.spec_from_file_location("publishing_prepare", SCRIPT.with_name("prepare-publishing.py"))
        prepare = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(prepare)
        manifest = b"ii apt 1\nii other 1\n"
        response = MagicMock(status=206)
        response.__enter__.return_value = response
        response.read.return_value = manifest
        plan = {"base_manifest_range": [0, len(manifest) - 1],
                "base_source_archive": "https://example.invalid/base.tar",
                "base_source_manifest_sha256": hashlib.sha256(manifest).hexdigest(),
                "base_source_supplements": []}
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            (output / "inventory.json").write_text(json.dumps({"base_packages": {
                name: {"version": "2", "source_package": name, "source_version": "2"}
                for name in ("apt", "other")}}))
            with patch.object(prepare.urllib.request, "urlopen", return_value=response), \
                    patch.object(prepare, "download") as download:
                with self.assertRaises(RuntimeError) as caught:
                    prepare.collect(output, plan, {})
                self.assertIn("apt 2 (source apt 2)", str(caught.exception))
                self.assertIn("other 2 (source other 2)", str(caught.exception))
                download.assert_not_called()

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("publishing_checks", SCRIPT)
        cls.checks = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.checks)

    def test_reviewed_base_is_pinned_and_matches_the_dockerfile(self):
        """Reject a build base that differs from the reviewed source plan."""
        root = SCRIPT.parents[1]
        plan, *_ = self.checks.check_config(root)
        self.assertIn(f"FROM {plan['base_image']} AS base", (root / "Dockerfile").read_text().splitlines())

    def test_python_package_records_match_locked_sources(self):
        """Catch dependency bumps that leave the image's source or license records behind."""
        root = SCRIPT.parents[1]
        plan, registry, *_ = self.checks.check_config(root)
        lock = tomllib.loads((root / "uv.lock").read_text())
        locked = {(p["name"], p["version"]): p for p in lock["package"]}
        sources = {s["source_package"]: s for s in plan["primary_sources"] if s["kind"] == "python"}
        for package in registry["packages"]:
            if package["kind"] != "python":
                continue
            with self.subTest(package=package["name"]):
                name = package["name"].lower().replace("_", "-")
                sdist = locked[name, package["version"]]["sdist"]
                source = sources[package["source_package"]]
                self.assertEqual(package["version"], package["source_version"])
                self.assertEqual(source["source_version"], package["source_version"])
                self.assertEqual(source["source_reference"], sdist["url"])
                self.assertEqual(source["source_sha256"], sdist["hash"])

    def test_install_pins_match_reviewed_binaries_and_sources(self):
        """Keep both image stages on the reviewed Expat, Python and SQLite revisions."""
        root = SCRIPT.parents[1]
        plan, registry, *_ = self.checks.check_config(root)
        pins = []
        for source, count in (("expat", 1), ("python3.12", 5), ("sqlite3", 1)):
            packages = [p for p in registry["packages"] if p["kind"] == "ubuntu" and p.get("source_package") == source]
            sources = [p for p in plan["primary_sources"] if p["kind"] == "ubuntu" and p["source_package"] == source]
            self.assertEqual(len(packages), count)
            self.assertEqual(len(sources), 1)
            self.assertNotIn("platforms", sources[0])
            for package in packages:
                self.assertEqual(package["version"], sources[0]["source_version"])
                self.assertNotIn("platforms", package)
                pins.append(f"{package['name']}={package['version']}")
        dockerfile = (root / "Dockerfile").read_text().replace("\\\n", " ")
        for stage in ("build", "runtime"):
            with self.subTest(stage=stage):
                body = dockerfile.split(f"FROM base AS {stage}\n", 1)[1].split("\nFROM ", 1)[0]
                install = next(line for line in body.splitlines() if line.startswith("RUN ") and "noca-apt-update" in line)
                for pin in pins:
                    self.assertIn(pin, install.split())

    def test_unpinned_or_unapproved_base_images_are_rejected(self):
        """Reject mutable tags, other base images, and malformed digests."""
        for base in (
            "nvcr.io/nvidia/base/ubuntu:24.04",
            "ubuntu:24.04@sha256:" + "0" * 64,
            "nvcr.io/nvidia/base/ubuntu:22.04@sha256:" + "0" * 64,
            "nvcr.io/nvidia/base/ubuntu:24.04@sha256:invalid",
        ):
            with self.subTest(base=base), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "compliance").mkdir()
                (root / "compliance/licenses.json").write_text("{}")
                (root / "compliance/source-plan.json").write_text(json.dumps({"base_image": base}))
                with self.assertRaisesRegex(ValueError, "pinned by SHA-256 digest"):
                    self.checks.check_config(root)

    def test_undefined_and_indeterminate_licenses_are_rejected(self):
        for expression in ("", "Unknown", "NOASSERTION", "Other", "LicenseRef-Unspecified", "MIT OR"):
            with self.subTest(expression=expression), self.assertRaises(ValueError):
                self.checks.check_expression(expression, {"MIT"}, set())

    def test_defined_license_alternatives_and_references_are_accepted(self):
        self.checks.check_expression("(MIT OR Apache-2.0) AND LicenseRef-Defined",
                                     {"MIT", "Apache-2.0"}, {"LicenseRef-Defined"})

    def test_source_paths_cannot_escape_the_delivered_bundle(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                self.checks.contained(Path(directory), "../undelivered-source.tar.gz")

    def test_with_requires_a_defined_exception(self):
        self.checks.check_expression("Apache-2.0 WITH LLVM-exception", {"Apache-2.0"}, set(), {"LLVM-exception"})
        with self.assertRaises(ValueError):
            self.checks.check_expression("MIT WITH Apache-2.0", {"MIT", "Apache-2.0"}, set())

    def test_missing_or_changed_source_cannot_pass(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            record = {"component": "example-1.0", "path": "source.tar",
                      "sha256": hashlib.sha256(b"original source").hexdigest()}
            with self.assertRaisesRegex(ValueError, "Missing delivered source"):
                self.checks.check_archive(root, record)
            (root / "source.tar").write_bytes(b"original source")
            self.checks.check_archive(root, record)
            (root / "source.tar").write_bytes(b"changed source")
            with self.assertRaisesRegex(ValueError, "hash mismatch"):
                self.checks.check_archive(root, record)


@unittest.skipUnless(SCRIPT.is_file(), "source-checkout publishing tool tests")
class SourceDownloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        """Load the source collector without starting a container build."""
        spec = importlib.util.spec_from_file_location("source_downloads", SCRIPT.with_name("prepare-publishing.py"))
        cls.prepare = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.prepare)

    def setUp(self):
        """Keep download caches and retry delays isolated from the host."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.url = "https://example.invalid/source.tar.xz"
        self.destination = self.root / "output/source.tar.xz"
        self.source = b"reviewed source archive"
        self.expected = hashlib.sha256(self.source).hexdigest()
        cache = patch.object(self.prepare, "CACHE", self.root / "cache")
        cache.start()
        self.addCleanup(cache.stop)
        delay = patch.object(self.prepare.time, "sleep")
        self.sleep = delay.start()
        self.addCleanup(delay.stop)

    def test_transient_errors_retry_and_verified_cache_avoids_network(self):
        """Recover from connection and server errors, then reuse verified bytes."""
        errors = [URLError("connection timed out"), HTTPError(self.url, 503, "Unavailable", {}, None)]
        with patch.object(self.prepare.urllib.request, "urlopen", side_effect=[*errors, io.BytesIO(self.source)]) as request:
            actual = self.prepare.download(self.url, self.destination, "sha256:" + self.expected)
            self.assertEqual(actual, self.expected)
            self.assertEqual(self.destination.read_bytes(), self.source)
            self.assertEqual(request.call_count, 3)
            self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [1, 2])
            self.prepare.download(self.url, self.root / "cached-copy", self.expected)
            self.assertEqual(request.call_count, 3)

    def test_connection_failures_stop_after_three_attempts_with_context(self):
        """Limit retries and identify the failed source archive and URL."""
        with patch.object(self.prepare.urllib.request, "urlopen", side_effect=ConnectionRefusedError("refused")) as request:
            with self.assertRaises(RuntimeError) as caught:
                self.prepare.download(self.url, self.destination, self.expected)
        self.assertEqual(request.call_count, 3)
        self.assertIn(self.url, str(caught.exception))
        self.assertIn(self.destination.name, str(caught.exception))
        self.assertIn("3 attempt(s)", str(caught.exception))
        self.assertFalse(self.destination.exists())
        self.assertEqual(list(self.prepare.CACHE.iterdir()), [])

    def test_rate_limits_are_retried(self):
        """Retry an HTTP rate limit without accepting unverified source bytes."""
        responses = [HTTPError(self.url, 429, "Too Many Requests", {}, None), io.BytesIO(self.source)]
        with patch.object(self.prepare.urllib.request, "urlopen", side_effect=responses) as request:
            self.prepare.download(self.url, self.destination, self.expected)
        self.assertEqual(request.call_count, 2)
        self.sleep.assert_called_once_with(1)

    def test_permanent_http_errors_are_not_retried(self):
        """Stop immediately for missing or forbidden source archives."""
        for status in (403, 404):
            with self.subTest(status=status), patch.object(
                self.prepare.urllib.request, "urlopen", side_effect=HTTPError(self.url, status, "Unavailable", {}, None)
            ) as request:
                with self.assertRaisesRegex(RuntimeError, "Source download failed"):
                    self.prepare.download(self.url, self.destination, self.expected)
                self.assertEqual(request.call_count, 1)
                self.sleep.assert_not_called()

    def test_interrupted_download_restarts_without_partial_bytes(self):
        """Discard partial content before retrying a failed response stream."""
        interrupted = MagicMock()
        interrupted.__enter__.return_value = interrupted
        interrupted.read.side_effect = [b"partial bytes", ConnectionResetError("reset")]
        with patch.object(self.prepare.urllib.request, "urlopen", side_effect=[interrupted, io.BytesIO(self.source)]) as request:
            self.prepare.download(self.url, self.destination, self.expected)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(self.destination.read_bytes(), self.source)
        self.assertFalse(list(self.prepare.CACHE.glob("*.partial")))

    def test_checksum_mismatch_is_not_retried_or_cached(self):
        """Reject changed source bytes without retaining an invalid archive."""
        with patch.object(self.prepare.urllib.request, "urlopen", return_value=io.BytesIO(b"changed source")) as request:
            with self.assertRaisesRegex(RuntimeError, "Source hash mismatch"):
                self.prepare.download(self.url, self.destination, self.expected)
        self.assertEqual(request.call_count, 1)
        self.sleep.assert_not_called()
        self.assertFalse(self.destination.exists())
        self.assertEqual(list(self.prepare.CACHE.iterdir()), [])

    def test_cached_sources_are_still_checked_against_the_reviewed_hash(self):
        """Reject corrupted cache entries before copying them into the image."""
        self.prepare.CACHE.mkdir()
        cached = self.prepare.CACHE / hashlib.sha256(self.url.encode()).hexdigest()
        cached.write_bytes(b"changed source")
        with patch.object(self.prepare.urllib.request, "urlopen") as request:
            with self.assertRaisesRegex(RuntimeError, "Source hash mismatch"):
                self.prepare.download(self.url, self.destination, self.expected)
        request.assert_not_called()
        self.assertFalse(self.destination.exists())

    def test_native_collection_enforces_the_libtiff_checksum(self):
        """Pass the reviewed native checksum into the source downloader."""
        plan = json.loads((SCRIPT.parents[1] / "compliance/source-plan.json").read_text())
        libtiff = next(item for item in plan["native_sources"] if item["name"] == "libtiff")
        manifest = b"\n"
        plan.update(primary_sources=[], native_sources=[libtiff], base_source_supplements=[],
                    base_manifest_range=[0, 0], base_source_manifest_sha256=hashlib.sha256(manifest).hexdigest())
        output = self.root / "bundle"
        output.mkdir()
        (output / "inventory.json").write_text(json.dumps({
            "base_packages": {}, "rustc_commits": [], "embedded_declared_components": [],
        }))
        response = MagicMock(status=206)
        response.__enter__.return_value = response
        response.read.return_value = manifest
        with patch.object(self.prepare.urllib.request, "urlopen", return_value=response), \
                patch.object(self.prepare, "download", return_value=libtiff["source_sha256"]) as download, \
                patch.object(self.prepare, "members", return_value=[]), \
                patch.object(self.prepare, "attribution"):
            self.prepare.collect(output, plan, {})
        download.assert_called_once_with(
            libtiff["url"], output / "sources/native/libtiff-4.7.2/tiff-4.7.2.tar.xz", libtiff["source_sha256"],
        )

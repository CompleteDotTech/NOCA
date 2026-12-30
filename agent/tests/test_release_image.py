# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Release policy and command ordering checks; no registry writes required."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/release-image.py"


@unittest.skipUnless(SCRIPT.is_file(), "source-checkout release tool tests")
class ImageReleaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("image_release", SCRIPT)
        cls.release = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.release)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.records = self.root / "records"
        self.records.mkdir()
        self.revision = "a" * 40
        self.digests = {"amd64": "sha256:" + "1" * 64, "arm64": "sha256:" + "2" * 64}
        self.configs = {"amd64": "sha256:" + "a" * 64, "arm64": "sha256:" + "b" * 64}
        self.index_digest = "sha256:" + "3" * 64
        self.calls = []
        self.index = {"schemaVersion": 2, "manifests": [
            {"digest": digest, "platform": {"os": "linux", "architecture": arch}}
            for arch, digest in self.digests.items()
        ]}
        self.write_records("v1.2.3")
        environment = dict(COSIGN_PRIVATE_KEY="test-key", COSIGN_PASSWORD="test-password",
                           GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT="2")
        self.environment = patch.dict(os.environ, environment)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def write_records(self, tag):
        for arch, digest in self.digests.items():
            (self.records / (arch + ".json")).write_text(json.dumps(dict(
                repository=self.release.REPOSITORY, architecture=arch, digest=digest,
                config=self.configs[arch], revision=self.revision, tag=tag)), encoding="utf-8")

    def fake_run(self, *args, capture=False, env=None):
        self.calls.append(args)
        if args[:2] == ("cosign", "public-key"):
            return self.release.PUBLIC_KEY.read_text(encoding="utf-8")
        if args[:2] in (("cosign", "sign"), ("cosign", "verify")):
            self.assertEqual(env["COSIGN_REPOSITORY"], self.release.REPOSITORY + "/signatures")
        if args[:4] == ("docker", "buildx", "imagetools", "inspect"):
            for arch, digest in self.digests.items():
                if args[-1] == self.release.REPOSITORY + "@" + digest:
                    self.assertIn("--raw", args)
                    return json.dumps({"schemaVersion": 2, "config": {"digest": self.configs[arch]}})
            return json.dumps(self.index) if "--raw" in args else self.index_digest + "\n"
        return None

    def publish(self, tag="v1.2.3", latest=False):
        self.release.publish(self.records, tag, self.revision, latest, self.root / "agent-image.json")

    def promotions(self):
        return [args for args in self.calls if args[:4] == ("docker", "buildx", "imagetools", "create")
                and self.release.REPOSITORY + ":v1.2.3" in args]

    def test_both_native_images_and_index_are_verified_before_tags_are_promoted(self):
        with patch.object(self.release, "run", self.fake_run):
            self.publish(latest=True)
        verified = [args[-1] for args in self.calls if args[:2] == ("cosign", "verify")]
        expected = [self.release.REPOSITORY + "@" + d for d in (*self.digests.values(), self.index_digest)]
        self.assertEqual(verified, expected)
        promotion, = self.promotions()
        self.assertIn(self.release.REPOSITORY + ":latest", promotion)
        self.assertLess(max(i for i, args in enumerate(self.calls) if args[:2] == ("cosign", "verify")),
                        self.calls.index(promotion))
        metadata = json.loads((self.root / "agent-image.json").read_text())
        self.assertEqual(metadata["digest"], self.index_digest)
        self.assertEqual(metadata["platforms"], self.digests)
        self.assertEqual(metadata["repository"], "ghcr.io/nvidia/noca")
        self.assertEqual(metadata["signature_repository"], "ghcr.io/nvidia/noca/signatures")
        self.assertNotIn("test-key", json.dumps(self.calls))

    def test_failed_signature_verification_prevents_tag_promotion(self):
        def fail_verify(*args, **kwargs):
            if args[:2] == ("cosign", "verify"):
                raise subprocess.CalledProcessError(1, args)
            return self.fake_run(*args, **kwargs)
        with patch.object(self.release, "run", fail_verify), self.assertRaises(subprocess.CalledProcessError):
            self.publish()
        self.assertFalse(self.promotions())
        self.assertFalse((self.root / "agent-image.json").exists())

    def test_wrong_key_and_wrong_index_prevent_tag_promotion(self):
        with patch.object(self.release, "run", return_value="wrong-public-key"), self.assertRaisesRegex(ValueError, "trusted public key"):
            self.publish()
        self.index["manifests"][0]["digest"] = "sha256:" + "4" * 64
        with patch.object(self.release, "run", self.fake_run), self.assertRaisesRegex(ValueError, "tested native"):
            self.publish()
        self.assertFalse(self.promotions())

    def test_missing_or_mismatched_native_record_prevents_registry_operations(self):
        with patch.object(self.release, "run", side_effect=AssertionError("registry operation")):
            with self.assertRaises(ValueError):
                self.release.read_records(self.records, "v1.2.4", self.revision)
            path = self.records / "arm64.json"
            record = json.loads(path.read_text())
            del record["config"]
            path.write_text(json.dumps(record))
            with self.assertRaisesRegex(ValueError, "digest"):
                self.publish()
            path.unlink()
            with self.assertRaises(ValueError):
                self.publish()

    def test_development_release_never_updates_latest(self):
        tag = "v1.2.3-dev-v4"
        self.write_records(tag)
        with patch.object(self.release, "run", self.fake_run):
            self.publish(tag=tag)
        self.assertFalse(any(self.release.REPOSITORY + ":latest" in args for args in self.calls))
        with patch.object(self.release, "run", side_effect=AssertionError("registry operation")), self.assertRaises(ValueError):
            self.publish(tag=tag, latest=True)

    def test_missing_key_or_password_stops_publication(self):
        for name in ("COSIGN_PRIVATE_KEY", "COSIGN_PASSWORD"):
            with self.subTest(name=name), patch.dict(os.environ, {name: ""}), \
                    patch.object(self.release, "run", side_effect=AssertionError("registry operation")), \
                    self.assertRaisesRegex(ValueError, name):
                self.publish()

    def stage(self, architecture="amd64", tag="v1.2.3"):
        self.release.stage_image("noca-agent:release", architecture, tag, self.revision, self.root / "record.json")

    def fake_stage(self, *args, capture=False, env=None):
        self.calls.append(args)
        if args[:3] == ("docker", "image", "inspect"):
            labels = {"org.opencontainers.image.revision": self.revision, "org.opencontainers.image.version": "v1.2.3"}
            return json.dumps([dict(Os="linux", Architecture="amd64", Id=self.configs["amd64"], Config={"Labels": labels})])
        if args[:3] == ("docker", "image", "save"):
            self.assertEqual(args[-1], self.configs["amd64"])
            self.archive = Path(args[args.index("--output") + 1])
            self.archive.write_bytes(b"tested image")
        elif args[:2] == ("skopeo", "copy"):
            self.assertEqual(args[-2], f"docker-archive:{self.archive}")
            self.assertTrue(self.archive.is_file())
            self.assertEqual(args[-1], "docker://ghcr.io/nvidia/noca:build-123-2-amd64")
            Path(args[args.index("--digestfile") + 1]).write_text(self.digests["amd64"])
        else:
            self.fail(f"Unexpected staging operation {args}")

    def test_stage_exports_by_image_id_and_records_the_copy_digest(self):
        with patch.object(self.release, "run", self.fake_stage):
            self.stage()
        record = json.loads((self.root / "record.json").read_text())
        self.assertEqual(record["digest"], self.digests["amd64"])
        self.assertEqual(record["config"], self.configs["amd64"])
        self.assertEqual(len(self.calls), 3)
        self.assertFalse(self.archive.exists())

    def test_stage_checks_architecture_and_labels_before_export(self):
        with patch.object(self.release, "run", self.fake_stage):
            with self.assertRaisesRegex(ValueError, "target"):
                self.stage(architecture="arm64")
            with self.assertRaisesRegex(ValueError, "labels"):
                self.stage(tag="v1.2.4")
        self.assertTrue(all(args[:3] == ("docker", "image", "inspect") for args in self.calls))

    def test_failed_or_invalid_copy_cannot_produce_a_record(self):
        def fail_copy(*args, **kwargs):
            if args[:2] == ("skopeo", "copy"):
                raise subprocess.CalledProcessError(1, args)
            return self.fake_stage(*args, **kwargs)
        with patch.object(self.release, "run", fail_copy), self.assertRaises(subprocess.CalledProcessError):
            self.stage()
        self.assertFalse(self.archive.exists())
        self.digests["amd64"] = "invalid"
        with patch.object(self.release, "run", self.fake_stage), self.assertRaisesRegex(ValueError, "manifest digest"):
            self.stage()
        self.assertFalse((self.root / "record.json").exists())

    def test_mismatched_config_blocks_index_creation_and_signing(self):
        self.configs["arm64"] = self.configs["amd64"]
        with patch.object(self.release, "run", self.fake_run), self.assertRaisesRegex(ValueError, "arm64"):
            self.publish()
        self.assertFalse(any(args[:2] == ("cosign", "sign") or "create" in args for args in self.calls))

    def test_index_rejects_missing_and_duplicate_platforms(self):
        self.index["manifests"][1]["platform"]["architecture"] = "amd64"
        with self.assertRaises(ValueError):
            self.release.validate_index(self.index, self.digests)
        self.index["manifests"].pop()
        with self.assertRaises(ValueError):
            self.release.validate_index(self.index, self.digests)

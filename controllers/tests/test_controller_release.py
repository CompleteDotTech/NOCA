# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

import yaml

from scripts import controller_release as release
from scripts import controller_runtime_sbom as runtime_sbom
from scripts import stage_package
from scripts.service_package_manifest import ManifestError, verify_manifest


class ControllerReleaseTests(unittest.TestCase):
    def test_runtime_sbom_extracts_wheel_sbom_using_archive_member_name(self):
        component = {"name": "example", "version": "1.0", "purl": "pkg:generic/example@1.0"}
        payload = json.dumps({"bomFormat": "CycloneDX", "components": [component]}).encode()
        for separator in ("/", "\\"):
            with self.subTest(separator=separator):
                member = separator.join(("example-1.0.dist-info", "sboms", "sbom.json"))
                contents = {member: payload}
                bundle = Mock(toc=contents)
                bundle.extract.side_effect = contents.__getitem__
                document = {"packages": [], "relationships": [], "files": []}
                tables = ({}, [], [(member, "sbom.json", "DATA")])
                with patch("PyInstaller.archive.readers.CArchiveReader", return_value=bundle), \
                        patch.object(runtime_sbom, "read_tables", return_value=tables):
                    runtime_sbom.add_executable(document, {}, Path("browser_controller.exe"), Path("build"),
                                                ("browser_controller",), {}, "0" * 64)
                bundle.extract.assert_called_once_with(member)
                [package] = [item for item in document["packages"] if item["name"] == "example"]
                self.assertEqual(package["versionInfo"], "1.0")

    def test_runtime_sbom_index_requires_matching_archive_identities(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archives, sboms = root / 'archives', root / 'sboms'
            archives.mkdir()
            sboms.mkdir()
            for target in release.TARGETS:
                name = release.archive_name(target, 'v1.2.3')
                archive = archives / name
                archive.write_bytes(name.encode())
                (archives / f'{name}.manifest.json').write_text('{}', encoding='utf-8')
                document = {
                    'spdxVersion': 'SPDX-2.3',
                    'packages': [{
                        'SPDXID': 'SPDXRef-Archive', 'name': name,
                        'checksums': [{'algorithm': 'SHA256',
                                       'checksumValue': hashlib.sha256(name.encode()).hexdigest()}],
                    }],
                    'relationships': [{
                        'spdxElementId': 'SPDXRef-DOCUMENT', 'relationshipType': 'DESCRIBES',
                        'relatedSpdxElement': 'SPDXRef-Archive',
                    }],
                }
                (sboms / f'{name}.spdx.json').write_text(json.dumps(document), encoding='utf-8')
                (sboms / f'{name}.coverage.json').write_text('{}', encoding='utf-8')

            runtime_sbom.index('v1.2.3', archives, sboms)
            index_path = sboms / 'controller-sboms.json'
            index = json.loads(index_path.read_text(encoding='utf-8'))
            self.assertEqual(len(index['archives']), len(release.TARGETS))
            self.assertEqual(index['archives'][-1]['archive'], name)
            runtime_sbom.index('v1.2.3', archives, sboms)
            self.assertEqual(json.loads(index_path.read_text(encoding='utf-8')), index)
            index_path.unlink()

            archive.write_bytes(b'different archive')
            with self.assertRaisesRegex(ValueError, 'archive identity mismatch'):
                runtime_sbom.index('v1.2.3', archives, sboms)
            self.assertFalse(index_path.exists())
            (sboms / f'{name}.spdx.json').unlink()
            with self.assertRaisesRegex(ValueError, 'each of the four controller archives'):
                runtime_sbom.index('v1.2.3', archives, sboms)

    @unittest.skipIf(os.name == 'nt' or shutil.which('git') is None, 'requires POSIX Git fixture')
    def test_linux_build_trusts_only_its_checkout_for_signing_metadata(self):
        workflow = yaml.safe_load((release.ROOT.parent / '.github/workflows/build-controllers.yml').read_text())
        step = next(s for s in workflow['jobs']['linux']['steps']
                    if s.get('name') == 'Trust the checkout in the build container')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            checkout, other = root / 'checkout', root / 'other-checkout'
            env = dict(os.environ, GITHUB_WORKSPACE=str(checkout),
                       GIT_CONFIG_GLOBAL=str(root / 'gitconfig'), GIT_CONFIG_NOSYSTEM='1',
                       GIT_TEST_ASSUME_DIFFERENT_OWNER='1')
            for path in (checkout, other):
                subprocess.run(['git', 'init', '--quiet', str(path)], env=env, check=True, capture_output=True)
            before = subprocess.run(['git', 'rev-parse', '--show-toplevel'], cwd=checkout,
                                    env=env, capture_output=True, text=True)
            self.assertNotEqual(before.returncode, 0)
            self.assertIn('dubious ownership', before.stderr)
            subprocess.run(['bash', '-e', '-c', step['run']], cwd=checkout, env=env, check=True, capture_output=True)
            after = subprocess.run(['git', 'rev-parse', '--show-toplevel'], cwd=checkout,
                                   env=env, capture_output=True, text=True)
            self.assertEqual(after.returncode, 0, after.stderr)
            untrusted = subprocess.run(['git', 'rev-parse', '--show-toplevel'], cwd=other,
                                       env=env, capture_output=True, text=True)
            self.assertNotEqual(untrusted.returncode, 0)
            self.assertIn('dubious ownership', untrusted.stderr)
            trusted = subprocess.check_output(['git', 'config', '--global', '--get-all', 'safe.directory'],
                                              env=env, text=True).splitlines()
            self.assertEqual(trusted, [str(checkout)])

    def test_archive_names_match_the_cli_package_contract(self):
        expected = {
            'linux-x86_64': 'noca-controllers-linux-x86_64-v1.2.3.tar.gz',
            'linux-arm64': 'noca-controllers-linux-arm64-v1.2.3.tar.gz',
            'windows': 'noca-controllers-windows-v1.2.3.zip',
            'macos-arm64': 'noca-controllers-macos-arm64-v1.2.3.tar.gz',
        }
        for target, name in expected.items():
            with self.subTest(target=target):
                self.assertEqual(release.archive_name(target, 'v1.2.3'), name)

    def test_development_tag_contract_matches_cli(self):
        for tag in ('controllers-dev-1.2.3', 'controllers-dev-1.2.3-rc.1'):
            version = tag.removeprefix('controllers-')
            self.assertEqual(release.version(tag), version)
            for target in release.TARGETS:
                extension = '.zip' if target == 'windows' else '.tar.gz'
                self.assertEqual(release.archive_name(target, tag),
                                 f'noca-controllers-{target}-v{version}{extension}')
        for tag in ('controllers-dev-bad', 'controllers-dev-1.2', 'controllers-dev-1.2.3-..'):
            with self.assertRaises(ValueError):
                release.version(tag)

    def test_all_and_individual_selections_cover_exactly_the_requested_native_targets(self):
        expected = {
            'all': {'linux-x86_64', 'linux-arm64', 'windows', 'macos-arm64'},
            'linux-amd64': {'linux-x86_64'}, 'linux-arm64': {'linux-arm64'},
            'windows': {'windows'}, 'macos-arm64': {'macos-arm64'},
        }
        for choice, targets in expected.items():
            plan = release.build_plan(choice, 'v1.2.3')
            observed = {'linux-' + p['arch'] for p in json.loads(plan['linux'])['include']}
            if plan['windows'] == 'true': observed.add('windows')
            if plan['macos'] == 'true': observed.add('macos-arm64')
            self.assertEqual(observed, targets, choice)

    def test_unsafe_or_unknown_selections_and_versions_are_rejected(self):
        for choice in ('linux', '../../escape', ''):
            with self.assertRaises(ValueError): release.build_plan(choice, 'v1.2.3')
        for tag in ('../v1.2.3', 'v1.2.3/escape', 'v1.2.3-..', 'latest', ''):
            with self.assertRaises(ValueError): release.version(tag)

    def test_archive_shapes_keep_the_binary_names_and_delivered_attribution(self):
        for target in release.TARGETS:
            with self.subTest(target=target), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                stage = root / 'stage'
                stage.mkdir()
                suffix = '.exe' if target == 'windows' else ''
                for binary in stage_package.BINARIES:
                    (stage / (binary + suffix)).write_bytes(b'synthetic native binary')
                platform = 'macos' if target.startswith('macos') else 'windows' if target == 'windows' else 'linux'
                for name in (*stage_package.HELPERS[platform], 'service-transport.json', 'LICENSE', 'NOTICE', 'THIRD_PARTY_NOTICES.md', 'THIRD-PARTY.txt', 'third_party/SUMMARY.csv'):
                    name = Path(name).name if name.endswith('launch-persistent-chromium.sh') else name
                    path = stage / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text('synthetic attribution\n')
                (stage / 'service-transport.json').write_text(json.dumps({'services': {
                    'computer_use': 'https', 'browser_use': 'https', 'terminal_use': 'https'}}))
                archive = release.archive(stage, root / 'output', target, 'services-v1.2.3')
                self.assertEqual(archive.name, release.archive_name(target, 'v1.2.3'))
                if target == 'windows':
                    with zipfile.ZipFile(archive) as packaged: names = set(packaged.namelist())
                else:
                    with tarfile.open(archive) as packaged:
                        names = {p.name.removeprefix('./') for p in packaged.getmembers()}
                self.assertIn('THIRD-PARTY.txt', names)
                self.assertIn('third_party/SUMMARY.csv', names)
                self.assertTrue({name + suffix for name in stage_package.BINARIES}.issubset(names))

    def test_signing_requires_every_target_and_the_existing_trusted_key(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / 'archives'
            output.mkdir()
            with self.assertRaisesRegex(ValueError, 'exactly the four'):
                release.sign_release(output, 'v1.2.3', root / 'public.pem')
            for target in release.TARGETS:
                (output / release.archive_name(target, 'v1.2.3')).write_bytes(b'synthetic archive')
            with patch.dict(os.environ, {'SERVICE_PACKAGE_SIGNING_KEY': ''}):
                with self.assertRaisesRegex(ValueError, 'SERVICE_PACKAGE_SIGNING_KEY'):
                    release.sign_release(output, 'v1.2.3', root / 'public.pem')
            private, public = root / 'private.pem', root / 'public.pem'
            subprocess.run(['openssl', 'genpkey', '-algorithm', 'ED25519', '-out', str(private)], check=True, capture_output=True)
            subprocess.run(['openssl', 'pkey', '-in', str(private), '-pubout', '-out', str(public)], check=True, capture_output=True)
            environment = dict(SERVICE_PACKAGE_SIGNING_KEY=private.read_text(),
                               GITHUB_REPOSITORY_ID='1', GITHUB_REPOSITORY='NVIDIA/NOCA',
                               GITHUB_RUN_ID='123', GITHUB_SERVER_URL='https://github.com', GITHUB_JOB='publish')
            with patch.dict(os.environ, environment):
                release.sign_release(output, 'v1.2.3', public)
            for target in release.TARGETS:
                archive = output / release.archive_name(target, 'v1.2.3')
                manifest = archive.with_name(archive.name + '.manifest.json')
                payload = verify_manifest(artifact=archive, manifest=manifest, public_key=public)
                self.assertEqual(payload['build']['source_ref'], 'v1.2.3')
                self.assertEqual(payload['artifact']['version'], '1.2.3')
            self.assertEqual(len((output / 'controller-checksums.txt').read_text().splitlines()), 8)
            archive.write_bytes(b'changed after signing')
            with self.assertRaises(ManifestError):
                verify_manifest(artifact=archive, manifest=manifest, public_key=public)

    def test_signing_rejects_a_key_outside_the_existing_trust_anchor(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archives = root / 'archives'
            archives.mkdir()
            for target in release.TARGETS:
                (archives / release.archive_name(target, 'services-v1.2.3')).write_bytes(b'archive')
            private = root / 'wrong-key.pem'
            subprocess.run(['openssl', 'genpkey', '-algorithm', 'ED25519', '-out', str(private)],
                           check=True, capture_output=True)
            environment = dict(SERVICE_PACKAGE_SIGNING_KEY=private.read_text(),
                               GITHUB_REPOSITORY_ID='1', GITHUB_REPOSITORY='NVIDIA/NOCA',
                               GITHUB_RUN_ID='123', GITHUB_SERVER_URL='https://github.com', GITHUB_JOB='publish')
            with patch.dict(os.environ, environment), self.assertRaises(ManifestError):
                release.sign_release(archives, 'services-v1.2.3',
                                     release.ROOT.parent / 'security/service-package-signing-public.pub')
            self.assertFalse((archives / 'controller-checksums.txt').exists())

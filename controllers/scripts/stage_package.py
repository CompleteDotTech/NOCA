#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Stage native service binaries, helpers, and available third-party notices.

This command does not sign or publish packages. Environment notices are evidence
for release review, not a claim that every build dependency is embedded.
"""

import argparse
import csv
import hashlib
import importlib.metadata
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
LEGAL = re.compile(r"^(license|licence|copying|copyright|notice|authors|patents)([._-].*)?$", re.I)
BINARIES = ("browser_controller", "computer_controller", "terminal_controller")
HELPERS = {
    "linux": ("run_executables.sh", "noca-host-setup.sh", "browser_controller/launch-persistent-chromium.sh", "credential-contract.json"),
    "windows": ("run_executables.bat", "install-noca-chromium.ps1"),
    "macos": ("run_executables.sh", "run_macos.sh"),
}
# These PyPI releases omit the license text from their distributions. The
# controller release review identifies and verifies the release-era copies.
RELEASE_LICENSES = {
    ("mouseinfo", "0.1.3"): ("GPL-3.0-or-later", "mouseinfo@0.1.3"),
    ("pygetwindow", "0.0.9"): ("BSD-3-Clause", "pygetwindow@0.0.9"),
}
# This is the liblzma version in the Windows runtime pinned in
# prepare_windows_runtime.py. Update the notice when that runtime changes.
WINDOWS_LIBLZMA_VERSION = "5.8.4"


def collect_notices(output, platform=None):
    entries = []
    records = {}
    text = ["NOCA controllers third-party attribution\n",
            "Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.\n",
            "Scope: available dependency notices and selected verified native notices.\n",
            "Review incorporated components, native libraries and source delivery before release.\n\n"]

    def retain_notice(name, version, relative, source, label):
        location = str(relative)
        data = source.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if location in records:
            if records[location]["sha256"] != digest:
                raise ValueError(f"Conflicting source notices for {location}")
            return location
        target = output / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        records[location] = {"package": name, "version": version, "path": location, "sha256": digest}
        text.extend([f"\n{'=' * 72}\n{name} {version}: {label}\n{'=' * 72}\n",
                     data.decode("utf-8", errors="replace"), "\n"])
        return location

    for dist in sorted(importlib.metadata.distributions(), key=lambda d: d.metadata["Name"].lower()):
        name = dist.metadata["Name"]
        version = dist.version
        expression = dist.metadata.get("License-Expression") or dist.metadata.get("License") or ""
        if not expression or len(expression) > 200 or "\n" in expression:
            expression = "; ".join(v.removeprefix("License :: ") for v in dist.metadata.get_all("Classifier", []) if v.startswith("License :: "))
        files = set()
        for item in dist.files or []:
            member = Path(str(item))
            parts = member.parts
            if "__pycache__" in parts or member.suffix.lower() in (".pyc", ".pyo"):
                continue
            if not (LEGAL.match(member.name) or any(p.lower() in ("licenses", "licences") for p in parts)):
                continue
            source = Path(dist.locate_file(item))
            if not source.is_file():
                continue
            # Use a safe local layout even when wheel RECORD paths contain ../.
            safe_name = re.sub(r"[^A-Za-z0-9_.@-]", "_", name + "@" + version)
            relative = Path("third_party/licenses") / safe_name / str(item).replace("..", "_parent_").lstrip("/\\")
            files.add(retain_notice(name, version, relative, source, item))
        release_license = RELEASE_LICENSES.get((name.lower(), version))
        if release_license:
            expression, package_dir = release_license
            relative = Path("third_party/licenses/python") / package_dir / "upstream-reference/LICENSE.txt"
            files.add(retain_notice(name, version, relative, ROOT.parent / relative, relative.name))
        if (name.lower(), version) == ("pymsgbox", "2.0.1"):
            expression = "Review required: GPL-3.0-or-later classifier conflicts with BSD-style LICENSE.txt"
        entries.append({"Package": name, "Version": version, "LicenseDeclaration": expression or "Review required: no license declaration",
                        "LicenseFileLocation": "; ".join(sorted(files)), "Scope": "Build environment; runtime presence and full source delivery need release review"})
    if platform == "windows":
        version = WINDOWS_LIBLZMA_VERSION
        directory = Path("third_party/licenses/native") / f"xz@{version}"
        files = [retain_notice("liblzma", version, directory / name, ROOT.parent / directory / name, name)
                 for name in ("COPYING.0BSD", "AUTHORS")]
        entries.append({"Package": "liblzma", "Version": version, "LicenseDeclaration": "0BSD",
                        "LicenseFileLocation": "; ".join(files), "Scope": "Bundled Windows Python _lzma.pyd"})
    directory = output / "third_party"
    directory.mkdir(exist_ok=True)
    with (directory / "SUMMARY.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(entries[0]) if entries else [], lineterminator="\n")
        writer.writeheader()
        writer.writerows(entries)
    (directory / "LICENSE_SOURCES.json").write_text(json.dumps(list(records.values()), indent=2) + "\n", encoding="utf-8")
    (output / "THIRD-PARTY.txt").write_text("".join(text), encoding="utf-8")


def stage(platform, output):
    output = output.resolve()
    if output.exists() and any(output.iterdir()):
        raise ValueError(f"Use an empty staging directory: {output}")
    output.mkdir(parents=True, exist_ok=True)
    suffix = ".exe" if platform == "windows" else ""
    for name in BINARIES:
        shutil.copy2(ROOT / "dist" / (name + suffix), output / (name + suffix))
    for name in (*HELPERS[platform], "service-transport.json", "LICENSE", "NOTICE", "THIRD_PARTY_NOTICES.md"):
        shutil.copy2(ROOT / name, output / Path(name).name)
    collect_notices(output, platform)
    subprocess.run([sys.executable, str(ROOT / "scripts/verify_service_artifacts.py"), str(output)], check=True)
    print(f"Staged {platform} services with available notices: {output}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", choices=tuple(HELPERS), required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    stage(args.platform, args.output)


if __name__ == "__main__":
    main()

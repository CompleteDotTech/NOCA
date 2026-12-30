#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Generate and verify SPDX 2.3 evidence for packaged controllers."""

import argparse
import ast
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
from importlib import metadata
import json
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sysconfig
import tarfile
from urllib.parse import quote
from uuid import uuid4
import zipfile

if __package__:
    from .controller_release import TARGETS, archive_name
else:
    from controller_release import TARGETS, archive_name


EXECUTABLES = {
    "browser_controller": ("browser_controller_linux", "browser_controller"),
    "computer_controller": ("computer_controller",),
    "terminal_controller": ("terminal_controller",),
}
BINARY_TYPES = {"BINARY", "EXTENSION"}
BOOTLOADER = "pyinstaller"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def checksum(algorithm, value):
    return {"algorithm": algorithm, "checksumValue": value}


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def package(name, ident, purpose, version=None, location="NOASSERTION"):
    result = {
        "SPDXID": ident, "name": name, "primaryPackagePurpose": purpose,
        "downloadLocation": location, "filesAnalyzed": False,
        "licenseConcluded": "NOASSERTION", "licenseDeclared": "NOASSERTION",
        "copyrightText": "NOASSERTION",
    }
    if version:
        result["versionInfo"] = version
    return result


def relationship(source, target, kind="CONTAINS"):
    return {"spdxElementId": source, "relatedSpdxElement": target, "relationshipType": kind}


def installed_owners():
    """Map installed files to distributions using their recorded paths."""
    owners = defaultdict(set)
    for dist in metadata.distributions():
        name = re.sub(r"[-_.]+", "-", dist.metadata["Name"]).lower()
        expression = dist.metadata.get("License-Expression") or "NOASSERTION"
        component = (name, dist.version, "pypi", expression)
        for entry in dist.files or ():
            owners[Path(dist.locate_file(entry)).resolve()].add(component)
    return owners


def rpm_owner(path):
    """Obtain the package revision for a file from the Linux build image."""
    rpm = shutil.which("rpm")
    if not rpm:
        return ()
    result = subprocess.run(
        [rpm, "-qf", "--qf", "%{NAME}\\t%{EVR}\\t%{ARCH}\\n", str(path)],
        capture_output=True, text=True, check=False,
    )
    if result.returncode:
        return ()
    return tuple((name, version, f"rpm:{arch}", "NOASSERTION")
                 for name, version, arch in (line.split("\t") for line in result.stdout.splitlines()))


def read_tables(work, bundle, names):
    """Bind the selected build work directory to the CArchive inside the executable."""
    [workdir] = [work / name for name in names if (work / name / "PKG-00.toc").is_file()]
    pkg = ast.literal_eval((workdir / "PKG-00.toc").read_text(encoding="utf-8"))
    pyz = ast.literal_eval((workdir / "PYZ-00.toc").read_text(encoding="utf-8"))
    if bundle.raw_pkg_data() != Path(pkg[0]).read_bytes():
        raise ValueError(f"{workdir.name}: executable does not match PyInstaller build records")
    [pyz_member] = [name for name, entry in bundle.toc.items() if entry[-1] == "z"]
    if bundle.extract(pyz_member) != Path(pyz[0]).read_bytes():
        raise ValueError(f"{workdir.name}: executable does not match PyInstaller PYZ build records")
    return bundle.open_embedded_archive(pyz_member).toc, pyz[1], pkg[2]


def archived_executables(archive, names):
    """Hash the executables from the published archive layout without extracting paths."""
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as packed:
            for member in packed.infolist():
                if member.filename in names:
                    with packed.open(member) as stream:
                        yield member.filename, hashlib.file_digest(stream, "sha256").hexdigest()
    else:
        with tarfile.open(archive, "r|gz") as packed:
            for member in packed:
                name = member.name.removeprefix("./")
                if member.isfile() and name in names:
                    with packed.extractfile(member) as stream:
                        yield name, hashlib.file_digest(stream, "sha256").hexdigest()


def wheel_components(bundle, member):
    """Read component versions from bundled wheel SBOMs supplied by upstream."""
    if not member.replace("\\", "/").endswith(".dist-info/sboms/sbom.json"):
        return ()
    sbom = json.loads(bundle.extract(member))
    if sbom.get("bomFormat") != "CycloneDX":
        return ()
    return tuple((item["name"], item["version"], item["purl"], "NOASSERTION")
                 for item in sbom.get("components", ())
                 if item.get("version") and item.get("purl") and item.get("scope") != "excluded")


def add_component(document, packages, component):
    if component in packages:
        return packages[component]
    name, version, ecosystem, license_expression = component
    ident = f"SPDXRef-Component-{len(packages) + 1}"
    entry = package(name, ident, "LIBRARY", version)
    if ecosystem == "pypi":
        purl = f"pkg:pypi/{quote(name)}@{quote(version, safe='')}"
    elif ecosystem.startswith("rpm:"):
        purl = f"pkg:rpm/{quote(name)}@{quote(version, safe='')}?arch={quote(ecosystem[4:])}"
    else:
        purl = ecosystem if ecosystem.startswith("pkg:") else ""
    if purl:
        entry["externalRefs"] = [{
            "referenceCategory": "PACKAGE-MANAGER", "referenceType": "purl", "referenceLocator": purl,
        }]
    entry["licenseDeclared"] = license_expression
    document["packages"].append(entry)
    packages[component] = ident
    return ident


def add_executable(document, packages, path, work, names, owners, executable_hash):
    from PyInstaller.archive.readers import CArchiveReader

    ident = f"SPDXRef-{path.stem.replace('_', '-')}"
    executable = package(path.name, ident, "APPLICATION")
    executable["checksums"] = [checksum("SHA256", executable_hash)]
    document["packages"].append(executable)
    document["relationships"].append(relationship("SPDXRef-Archive", ident))

    bundle = CArchiveReader(str(path))
    module_names, modules, members = read_tables(work, bundle, names)
    components = {
        ("CPython", platform.python_version(), "", "NOASSERTION"),
        (BOOTLOADER, metadata.version(BOOTLOADER), "", "NOASSERTION"),
    }
    missing = set(module_names)
    unowned_modules = []
    for name, source, _ in modules:
        if name not in module_names:
            continue
        missing.discard(name)
        if not source:
            continue
        source = Path(source).resolve()
        attributed = owners.get(source, ())
        components.update(attributed)
        if not attributed and ("site-packages" in source.parts or "dist-packages" in source.parts):
            unowned_modules.append(name)
    if missing:
        raise ValueError(f"{path.name}: module build records missing for {sorted(missing)}")

    unowned_binaries = []
    native_checksums = []
    for name, source, kind in members:
        if name not in bundle.toc or not source or kind == "SYMLINK":
            continue
        source = Path(source).resolve()
        attributed = owners.get(source, ())
        components.update(attributed)
        components.update(wheel_components(bundle, name))
        if kind not in BINARY_TYPES:
            continue
        member = name.replace("\\", "/")
        data = bundle.extract(name)
        sha1 = hashlib.sha1(data, usedforsecurity=False).hexdigest()
        native_checksums.append(sha1)
        file_id = f"SPDXRef-Binary-{len(document['files']) + 1}"
        file_entry = {
            "SPDXID": file_id, "fileName": f"./{path.name}/{member}",
            "fileTypes": ["BINARY"], "licenseConcluded": "NOASSERTION",
            "copyrightText": "NOASSERTION",
            "checksums": [
                checksum("SHA1", sha1),
                checksum("SHA256", hashlib.sha256(data).hexdigest()),
            ],
        }
        if not attributed and source.is_relative_to(Path(sysconfig.get_path("stdlib")).resolve()) and (
            "lib-dynload" in source.parts
        ):
            attributed = (("CPython", platform.python_version(), "", "NOASSERTION"),)
        if not attributed and platform.system() == "Linux":
            attributed = rpm_owner(source)
            components.update(attributed)
        if not attributed:
            unowned_binaries.append(member)
            file_entry["comment"] = "Distribution ownership was not established from installed packages."
        document["files"].append(file_entry)
        document["relationships"].append(relationship(ident, file_id))

    if native_checksums:
        # SPDX computes a package verification code over the listed files' sorted SHA-1 values.
        combined = "".join(sorted(native_checksums)).encode("ascii")
        executable.update(
            filesAnalyzed=True, licenseInfoFromFiles=["NOASSERTION"],
            packageVerificationCode={
                "packageVerificationCodeValue": hashlib.sha1(combined, usedforsecurity=False).hexdigest(),
            },
        )
    for component in sorted(components):
        document["relationships"].append(relationship(ident, add_component(document, packages, component)))
    return {
        "components": len(components), "native_files_without_package_owner": sorted(unowned_binaries),
        "python_modules_without_package_owner": sorted(unowned_modules),
    }


def generate(archive, dist, work, output, tag):
    windows = archive.suffix == ".zip"
    paths = {name + (".exe" if windows else ""): names for name, names in EXECUTABLES.items()}
    expected = {name: digest(dist / name) for name in paths}
    actual = list(archived_executables(archive, paths))
    if len(actual) != len(expected) or dict(actual) != expected:
        raise ValueError(f"{archive.name}: packaged executables differ from the build output")
    entry = package(archive.name, "SPDXRef-Archive", "ARCHIVE", location=(
        f"https://github.com/NVIDIA/NOCA/releases/download/{tag}/{archive.name}"
    ))
    entry["checksums"] = [checksum("SHA256", digest(archive))]
    document = {
        "spdxVersion": "SPDX-2.3", "dataLicense": "CC0-1.0", "SPDXID": "SPDXRef-DOCUMENT",
        "name": f"{archive.name} runtime SBOM",
        "documentNamespace": f"https://github.com/NVIDIA/NOCA/spdx/controllers/{uuid4()}",
        "creationInfo": {
            "created": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "creators": ["Tool: NOCA-Controller-SBOM"],
        },
        "comment": "Generated from the packaged executables and their PyInstaller build records. "
                   "The controller SBOM index lists bundled native files without a package owner. "
                   "Coverage of statically linked code depends on upstream wheel SBOMs.",
        "packages": [entry], "files": [],
        "relationships": [relationship("SPDXRef-DOCUMENT", "SPDXRef-Archive", "DESCRIBES")],
    }
    owners = installed_owners()
    packages = {}
    coverage = {
        name: add_executable(document, packages, dist / name, work, names, owners, expected[name])
        for name, names in paths.items()
    }
    output.mkdir(parents=True, exist_ok=True)
    write_json(output / f"{archive.name}.spdx.json", document)
    write_json(output / f"{archive.name}.coverage.json", coverage)


def index(tag, archives, sboms):
    """Check that every SBOM describes the matching signed release archive."""
    names = [archive_name(target, tag) for target in TARGETS]
    expected = {f"{name}.{suffix}" for name in names for suffix in ("spdx.json", "coverage.json")}
    output = sboms / "controller-sboms.json"
    if {path.name for path in sboms.iterdir() if path != output} != expected:
        raise ValueError("Expected a runtime SBOM and coverage record for each of the four controller archives")
    entries = []
    for name in names:
        spdx = sboms / f"{name}.spdx.json"
        document = json.loads(spdx.read_text(encoding="utf-8"))
        archive_sha256 = digest(archives / name)
        [describes] = [item for item in document["relationships"]
                       if item["spdxElementId"] == "SPDXRef-DOCUMENT" and item["relationshipType"] == "DESCRIBES"]
        [entry] = [item for item in document["packages"] if item["SPDXID"] == describes["relatedSpdxElement"]]
        if (document["spdxVersion"] != "SPDX-2.3" or entry["name"] != name
                or checksum("SHA256", archive_sha256) not in entry["checksums"]):
            raise ValueError(f"{spdx.name}: SBOM archive identity mismatch")
        coverage = json.loads((sboms / f"{name}.coverage.json").read_text(encoding="utf-8"))
        entries.append({
            "archive": name, "archive_sha256": archive_sha256,
            "manifest_sha256": digest(archives / f"{name}.manifest.json"),
            "sbom": spdx.name, "sbom_sha256": digest(spdx), "coverage": coverage,
        })
    write_json(output, {"release": tag, "archives": entries})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("generate")
    build.add_argument("--tag", required=True)
    build.add_argument("--platform", choices=TARGETS, required=True)
    for option in ("archives", "dist", "work", "output"):
        build.add_argument(f"--{option}", type=Path, required=True)
    verify = commands.add_parser("index")
    verify.add_argument("--tag", required=True)
    verify.add_argument("--archives", type=Path, required=True)
    verify.add_argument("--sboms", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "generate":
        archive = args.archives / archive_name(args.platform, args.tag)
        generate(archive, args.dist, args.work, args.output, args.tag)
    else:
        index(args.tag, args.archives, args.sboms)


if __name__ == "__main__":
    main()

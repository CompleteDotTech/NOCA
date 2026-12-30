# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Stage tested native images and publish a verified, signed release index."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


REPOSITORY = "ghcr.io/nvidia/noca"
ARCHITECTURES = ("amd64", "arm64")
TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-dev-v[0-9]+)?\Z")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
REVISION = re.compile(r"[0-9a-f]{40}\Z")
PUBLIC_KEY = Path(__file__).resolve().parents[2] / "security/cosign.pub"


def run(*arguments, capture=False, env=None):
    return subprocess.run(arguments, check=True, text=True, env=env,
                          stdout=subprocess.PIPE if capture else None).stdout


def validate_release(tag, revision):
    if not TAG.fullmatch(tag) or not REVISION.fullmatch(revision):
        raise ValueError("Expected a supported CLI release tag and its source commit")


def candidate_name(suffix):
    run_id, attempt = os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]
    if not run_id.isdecimal() or not attempt.isdecimal():
        raise ValueError("Invalid release run identity")
    return f"{REPOSITORY}:build-{run_id}-{attempt}-{suffix}"


def stage_image(image, architecture, tag, revision, output):
    validate_release(tag, revision)
    if architecture not in ARCHITECTURES:
        raise ValueError("Unsupported native agent architecture")
    details, = json.loads(run("docker", "image", "inspect", image, capture=True))
    if details["Os"] != "linux" or details["Architecture"] != architecture:
        raise ValueError("Tested image does not match the native build target")
    labels = details["Config"]["Labels"]
    if labels.get("org.opencontainers.image.revision") != revision or labels.get("org.opencontainers.image.version") != tag:
        raise ValueError("Tested image does not match the release source labels")
    config = details["Id"]
    if not DIGEST.fullmatch(config):
        raise ValueError("Invalid tested image ID")
    candidate = candidate_name(architecture)
    # Docker's classic push immediately checks each committed blob with HEAD.
    # Avoid a false 404 while the registry catches up by using Skopeo's upload response.
    # Export by ID so a changed local tag cannot substitute another image.
    with tempfile.TemporaryDirectory() as temp:
        archive = Path(temp) / "image.tar"
        digest_file = Path(temp) / "manifest.digest"
        run("docker", "image", "save", "--output", str(archive), config)
        run("skopeo", "copy", "--format", "v2s2", "--digestfile", str(digest_file),
            f"docker-archive:{archive}", f"docker://{candidate}")
        digest = digest_file.read_text(encoding="utf-8").strip()
    if not DIGEST.fullmatch(digest):
        raise ValueError("Invalid candidate manifest digest")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(dict(repository=REPOSITORY, architecture=architecture,
                                      digest=digest, config=config, revision=revision, tag=tag), indent=2) + "\n",
                      encoding="utf-8")


def read_records(directory, tag, revision):
    validate_release(tag, revision)
    if {p.name for p in directory.iterdir()} != {arch + ".json" for arch in ARCHITECTURES}:
        raise ValueError("Release requires exactly one image record for each native architecture")
    result = {}
    for arch in ARCHITECTURES:
        path = directory / (arch + ".json")
        if path.is_symlink() or not path.is_file():
            raise ValueError("Image records must be regular files")
        record = json.loads(path.read_text(encoding="utf-8"))
        if (record.get("repository"), record.get("architecture"), record.get("tag"), record.get("revision")) != (REPOSITORY, arch, tag, revision):
            raise ValueError("Image record does not match the release source and architecture")
        if not DIGEST.fullmatch(record.get("digest", "")) or not DIGEST.fullmatch(record.get("config", "")):
            raise ValueError("Invalid native image digest")
        result[arch] = record
    return result


def validate_index(index, expected):
    if index.get("schemaVersion") != 2 or len(index.get("manifests", [])) != 2:
        raise ValueError("Expected a two-platform release index")
    actual = {}
    for item in index["manifests"]:
        platform = item.get("platform", {})
        arch = platform.get("architecture")
        if platform.get("os") != "linux" or arch not in ARCHITECTURES or arch in actual:
            raise ValueError("Unexpected or duplicate image platform")
        actual[arch] = item.get("digest")
    if actual != expected:
        raise ValueError("Release index does not contain the tested native image digests")


def publish(directory, tag, revision, latest, output):
    records = read_records(directory, tag, revision)
    if latest and "-dev-" in tag:
        raise ValueError("Development releases cannot update latest")
    for name in ("COSIGN_PRIVATE_KEY", "COSIGN_PASSWORD"):
        if not os.environ.get(name):
            raise ValueError(f"Configure the {name} GitHub Actions secret")
    signing_env = dict(os.environ, COSIGN_REPOSITORY=REPOSITORY + "/signatures")
    public = run("cosign", "public-key", "--key", "env://COSIGN_PRIVATE_KEY", capture=True, env=signing_env)
    if public.strip() != PUBLIC_KEY.read_text(encoding="utf-8").strip():
        raise ValueError("Cosign private key does not match the CLI's trusted public key")
    staging = candidate_name("index")
    digests = {}
    sources = []
    # The Docker image ID identifies the tested config, including the ordered
    # filesystem diff IDs. Verify both immutable manifests before signing.
    for arch, record in records.items():
        source = REPOSITORY + "@" + record["digest"]
        raw = run("docker", "buildx", "imagetools", "inspect", "--raw", source, capture=True)
        if json.loads(raw).get("config", {}).get("digest") != record["config"]:
            raise ValueError(f"Staged {arch} manifest does not match the tested image")
        digests[arch] = record["digest"]
        sources.append(source)
    run("docker", "buildx", "imagetools", "create", "--tag", staging, *sources)
    digest = run("docker", "buildx", "imagetools", "inspect", "--format", "{{.Manifest.Digest}}", staging, capture=True).strip()
    if not DIGEST.fullmatch(digest):
        raise ValueError("Registry returned an invalid release index digest")
    reference = REPOSITORY + "@" + digest
    raw = run("docker", "buildx", "imagetools", "inspect", "--raw", reference, capture=True)
    validate_index(json.loads(raw), digests)
    for image in [*sources, reference]:
        run("cosign", "sign", "--yes", "--key", "env://COSIGN_PRIVATE_KEY",
            "--new-bundle-format=false", "--use-signing-config=false", "--tlog-upload=false", image, env=signing_env)
        run("cosign", "verify", "--key", str(PUBLIC_KEY), "--new-bundle-format=false",
            "--insecure-ignore-tlog", image, env=signing_env)
    tags = [REPOSITORY + ":" + tag]
    if latest:
        tags.append(REPOSITORY + ":latest")
    tag_arguments = [part for name in tags for part in ("--tag", name)]
    run("docker", "buildx", "imagetools", "create", *tag_arguments, reference)
    for name in tags:
        published = run("docker", "buildx", "imagetools", "inspect", "--format", "{{.Manifest.Digest}}", name, capture=True).strip()
        if published != digest:
            raise ValueError("Published tag does not match the signed release index")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(dict(repository=REPOSITORY, digest=digest, tags=tags,
                                      platforms=digests, revision=revision, signature_repository=signing_env["COSIGN_REPOSITORY"]),
                                 indent=2) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    stage = subparsers.add_parser("stage")
    stage.add_argument("--image", required=True)
    stage.add_argument("--architecture", choices=ARCHITECTURES, required=True)
    publish_parser = subparsers.add_parser("publish")
    publish_parser.add_argument("--directory", type=Path, required=True)
    publish_parser.add_argument("--latest", action="store_true")
    for command in (stage, publish_parser):
        command.add_argument("--tag", required=True)
        command.add_argument("--revision", required=True)
        command.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "stage":
        stage_image(args.image, args.architecture, args.tag, args.revision, args.output)
    else:
        publish(args.directory, args.tag, args.revision, args.latest, args.output)


if __name__ == "__main__":
    main()

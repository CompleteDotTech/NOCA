# Agent image layer additions

This collection records the Linux AMD64 and ARM64 images inspected on
2026-12-07 above the approved NVIDIA-managed Ubuntu 24.04 base. It excludes
unchanged base-package rows and optional source-lock runtime claims.
For current package versions, including SQLite, Expat and dnspython, see
the [build registry](../../../agent/compliance/licenses.json) and
[source plan](../../../agent/compliance/source-plan.json).

## Base and scope

```text
nvcr.io/nvidia/base/ubuntu:24.04@sha256:d9461f428eea54e553add3a5158a0f245c6e1ea73efc59fff8e98e3d4a38e378
```

Ubuntu 24.04 approval reference: Bug 4960044. [IMAGE.json](IMAGE.json) records
local image IDs, the exact inspected base digest, and platform counts. The
Dockerfile pins that same digest; these records describe the last verified
builds. Regenerate them when the base or added package versions change. These are
test builds, not signed releases.

Each platform adds 36 Ubuntu packages and 64 runtime Python distributions, and
updates the base package `libssl3t64`. [SUMMARY.csv](SUMMARY.csv) records those
101 package/version identities shared by both architectures.
Unchanged `grep`, `bash`, and `libseccomp2` are excluded;
an added dependency such as `libexpat1` is included. The agent's own Apache-2.0 code is under `agent/`.
Build-only tools and development packages are excluded from the runtime summary.

## Released image SBOMs

Generate a separate SPDX 2.3 JSON SBOM for each platform using the platform
manifest digest from the release's `agent-image.json`. For v0.0.1, that file is
in the [GitHub Release](https://github.com/NVIDIA/NOCA/releases/tag/v0.0.1).
The [v0.0.1 SBOM index](https://github.com/NVIDIA/NOCA/releases/download/v0.0.1/sboms.json)
lists both public SPDX assets. Use Syft 1.57.1 to scan the registry reference
by digest so the SBOM identifies the exact image the scanner read.

```bash
arch=amd64
digest=$(jq -er --arg arch "$arch" '.platforms[$arch]' agent-image.json)
SYFT_CHECK_FOR_APP_UPDATE=false syft "registry:ghcr.io/nvidia/noca@$digest" \
  --platform "linux/$arch" --select-catalogers +rust-cargo-lock-cataloger \
  -q -o "spdx-json=noca-linux-$arch-${digest#sha256:}.spdx.json"
```

Repeat with `arch=arm64`. Verify that the SPDX document's `DESCRIBES` target
has the platform SHA-256 digest. The release asset index `sboms.json` records
the platform, digest-pinned image reference, SPDX filename, and SHA-256
checksum of the SPDX file. Publish the SPDX files and index together after
release review. Versioned SBOMs describe the full scanned image. The inventory
below records additions to the base image and their license and source evidence.

## Package licenses and notices

| Record | Content |
| --- | --- |
| [SUMMARY.csv](SUMMARY.csv) | Package, version, defined license expression, notice locations, platforms, and actual source delivery paths. Notice paths are relative to the repository root. |
| [PACKAGES.json](PACKAGES.json) | Added package evidence per platform. Original declarations are separate from normalized license expressions. |
| [LICENSE_SOURCES.json](LICENSE_SOURCES.json) | Verbatim notice locations, origins, and SHA-256 hashes. |
| [EMBEDDED_WHEELS.json](EMBEDDED_WHEELS.json) | Runtime pip/setuptools bootstrap wheels, notices, and matching Ubuntu source scope. |
| [NATIVE_COMPONENTS.csv](NATIVE_COMPONENTS.csv) | The 19 reviewed native source components incorporated into installed wheels, their licenses, source paths, and supporting evidence. |
| [SOURCE_REFERENCES.json](SOURCE_REFERENCES.json) | The primary source identities, in-container delivery paths and hashes, with separate upstream ingestion URLs. |
| [SOURCE_INDEX.json](SOURCE_INDEX.json) | Actual source archive paths and hashes from the inspected build, including base supplements and Rust source closure. Source-only closure entries do not prove runtime presence. |
| [Shared Python notices](../../licenses/python/), [Ubuntu notices](../../licenses/ubuntu/), and [common terms](../../licenses/common/ubuntu/) | Unmodified license, copyright, author, and notice files copied from the inspected images. Identical platform copies share one file. The JSON records retain original image paths and platform evidence. |
| [fastmcp-slim](../../licenses/python/fastmcp-slim@4.1.6/) and [logfire-api](../../licenses/python/logfire-api@5.4.0/) | Exact upstream license supplements. |

[The license registry](../../../agent/compliance/licenses.json) defines 22
SPDX LicenseRefs using exact Ubuntu per-file copyright texts and hashes under
`agent/third_party/licenses/ubuntu-sources/`. These are defined terms, not unknown
licenses. Source-package notices can cover differently licensed files; their
labels must not be applied as one blanket license to every binary.

[Repository THIRD-PARTY.txt](../../../THIRD-PARTY.txt) contains consolidated
container attribution, including inherited base notices. The final image has
its own generated `/THIRD-PARTY.txt`. Base notices remain included for attribution,
without restoring a full base package inventory to this summary.

## Source delivery

Current NOCA images deliver sources for additions, distribution patches,
incorporated native libraries, Rust dependencies and base-version supplements
under `/opt/noca/open-source/sources/`. Check the image's own
`/opt/noca/open-source/SOURCE_INDEX.json` for the exact paths and hashes.
The checked-in index records older test builds.
The [NVIDIA base archive](https://developer.download.nvidia.com/assets/dlfw/cuda_dl_base-26.10-cuda13.4-devel-ubuntu24.04.tar)
covers the other base versions. Upstream download URLs record build inputs;
they are not used as the recipient delivery location.

See [publishing evidence](../../../agent/docs/container-publishing.md) for exact
locations and checks, and [GPL/LGPL usage](../../../agent/compliance/COPYLEFT_USAGE.md)
for use, linking and NVIDIA software connections. Regenerate these records for
the exact released images. Package/version drift fails the build's review check.
Release approval and signing remain separate steps.

The 2026-12-07 refresh updates CA certificates, Expat, Kerberos, Python 3.12,
SQLite, OpenSSL, and time-zone data to the versions supplied by Ubuntu. Their
copyright files match the previously retained texts byte for byte. New
version-specific notice paths and LicenseRefs retain those exact terms. Both
inspected images also contain the APT security update for CVE-2026-109518.
All seven container checks and the source-delivery validator pass on each
architecture; AMD64 checks ran under emulation on an ARM64 host.

Both inspected images used `libexpat1 2.6.1-2ubuntu0.9`. Its copyright text
matched the previously reviewed `.8` revision. The [publishing guide](../../../agent/docs/container-publishing.md)
records the current build and runtime pin.

The prior 2026-11-05 review recorded the following AOM archive comparison:
Generated AOM 3.14.1 source archives also have new archive hashes. Comparison
with the prior reviewed archive confirmed identical paths, file contents,
modes, and links for all 1,523 entries; archive metadata differs. The source
index records the exact archive bytes delivered on each platform.

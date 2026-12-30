# Agent container publishing evidence

This record applies to the current `agent/Dockerfile` on Linux AMD64 and ARM64.
It covers the agent image. Services archives and the extra layers built by the
Go CLI's sandbox provisioning have separate inventories and release reviews.

## Requirements and evidence

| Requirement | Implementation and evidence |
| --- | --- |
| Defined licenses for all added packages | [License registry](../compliance/licenses.json), 101 reviewed package/version identities per image. SPDX expressions are checked against defined license and exception IDs. No unknown or indeterminate expressions pass. |
| Terms for incorporated native code | [Source plan](../compliance/source-plan.json), 19 native components, wheel notices, and publisher SBOM declarations. Selected FreeType FTL and zstd BSD options are explicit. |
| GPL/LGPL use and NVIDIA connections | [Use and linking report](../compliance/COPYLEFT_USAGE.md). Source-package copyright terms retain their per-file scope. |
| Approved managed base | Ubuntu 24.04, approval reference Bug 4960044, from `nvcr.io/nvidia/base/ubuntu`. Pinned digest below. |
| Source delivery | Sources for additions and base-version supplements are shipped inside each final image. The NVIDIA-hosted base source archive covers the other base versions. Locations are below. |
| Attribution delivery | Repository [THIRD-PARTY.txt](../../THIRD-PARTY.txt); inside the image at `/THIRD-PARTY.txt` and `/opt/noca/open-source/THIRD-PARTY.txt`. Original license files are retained. |
| Source file notices | Imported NVIDIA source headers and added sidecars; upstream source archives retain their own headers and notices. `check-licenses.py` checks project headers and retained upstream hashes. |
| Public repository layout | Existing root LICENSE, NOTICE, README, CONTRIBUTING, SECURITY, SUPPORT, and third-party records were checked against the NVIDIA PLC OSS template. Existing project policy is retained. No template placeholders or new support promises are introduced. |
| Automatically accessed materials | Exact required notice in root and agent READMEs, with retrieval locations. User-selected model services and MCP servers retain their own terms. |
| Build verification | `check-publishing.py` validates defined expressions, exact package identities, source presence and hashes, base source manifest, and attribution. Native container CI also tests source readability as UID 10001. |

## Approved base

The Dockerfile uses this exact `FROM` reference:

```dockerfile
FROM nvcr.io/nvidia/base/ubuntu:24.04@sha256:d9461f428eea54e553add3a5158a0f245c6e1ea73efc59fff8e98e3d4a38e378 AS base
```

Both packaging and runtime stages derive from that stage. The multi-platform
digest was used by both successful container jobs in [Agent CI run 42715076761](https://github.com/NVIDIA/NOCA/actions/runs/42715076761).
Later changes to the `24.04` tag do not change this build's base. Update the
Dockerfile, source plan, and source coverage evidence together when adopting a
new digest, then qualify both Linux architectures. The approval reference was
supplied for Ubuntu 24.04; this record does not create or close an approval.
The image's `/opt/nvidia/ubuntu-base-image/` files identify its package versions
and build. Those metadata files alone are not source delivery.

The build and runtime stages pin `libexpat1=2.6.1-2ubuntu0.10` on AMD64 and
ARM64. The license registry and source plan use the same revision. The copyright
files in both Ubuntu packages and the source package's `debian/copyright` match
the retained text for `2.6.1-2ubuntu0.9` byte for byte. Each final image includes
the matching sources and distribution patches.

The package registry and source plan include Ubuntu's Python
`3.12.3-1ubuntu0.19` and setuptools `68.1.2-2ubuntu1.3` security updates.
Their source packaging `debian/copyright` files were compared byte-for-byte
with the previous revisions and are unchanged; the existing license-text
hashes remain valid. Exact installed-package matching remains enforced.

Both stages pin `libsqlite3-0=3.45.1-1ubuntu2.15` on AMD64 and ARM64.
The [SQLite review](../compliance/SQLITE_UPDATE.md) records the binary and
source checksums and the comparison with the previous copyright text.

The registry and source plan use Ubuntu `krb5` revision `1.20.1-6ubuntu2.13`
for `libgssapi-krb5-2`, `libk5crypto3`, `libkrb5-3` and `libkrb5support0`.
The copyright files from all four packages on AMD64 and ARM64 and the
matching source package's `debian/copyright` are byte-identical to the
retained text for revision `1.20.1-6ubuntu2.12`. The four packages share
one [verified copyright file](../third_party/licenses/ubuntu-sources/LicenseRef-Ubuntu-krb5-1.20.1-6ubuntu2.13.txt).

The agent locks `dnspython` to `2.9.2`. Its wheel and source archive contain
the same ISC license text as the [retained 2.9.1 license](../../third_party/licenses/python/dnspython@2.9.1/licenses/LICENSE).
The source plan records the 2.9.2 archive URL and SHA-256 digest from `uv.lock`.

All image stages refresh APT indexes through `scripts/apt-update.sh`, using
hash-addressed indexes and up to three complete refresh attempts, with 5s and
10s delays. Each refresh also enables APT download retries. An incomplete
refresh fails the build rather than allowing stale indexes; signature and
hash verification remain enabled.

When passed installation arguments, the helper also downloads all requested
packages before installing them. Failed downloads trigger a fresh index refresh
and another download attempt, up to three attempts with 30s and 60s delays.
Installation runs once, with downloads disabled, after all archives are present.
Persistent missing packages still fail the build; package pins, source matching,
and the base image's configured Ubuntu mirrors remain unchanged.

## Source delivery locations

The selected delivery method is source inside the container, with the approved
base sources on NVIDIA hosting. No written offer is used.

| Material | Recipient location |
| --- | --- |
| Agent source and build recipe | [NVIDIA/NOCA agent source](https://github.com/NVIDIA/NOCA/tree/main/agent); installed `.py` modules under `/usr/local/lib/python3.12/dist-packages/noca_agent/`. Use the matching release revision for a shipped image. |
| Unchanged base sources matching 84 binary versions | [NVIDIA base source archive](https://developer.download.nvidia.com/assets/dlfw/cuda_dl_base-26.10-cuda13.4-devel-ubuntu24.04.tar). Its verified package manifest is retained as `NVIDIA_BASE_SOURCE_MANIFEST.txt` inside the image. |
| Eight remaining base binaries | Five exact source packages for apt, audit, systemd, xz-utils, and zlib, under `/opt/noca/open-source/sources/ubuntu/`. These supplement version differences in the NVIDIA archive. |
| Added Ubuntu packages | `/opt/noca/open-source/sources/ubuntu/`, including exact `.dsc`, original archives, and distribution patches for 22 source identities. |
| Added Python packages | `/opt/noca/open-source/sources/python/`, 64 source archives verified against `uv.lock`. Vendored Python sources remain in those archives. |
| Native libraries incorporated into wheels | `/opt/noca/open-source/sources/native/`, including Pillow libraries, statically linked OpenSSL, and statically linked libffi. |
| Rust source and standard library | `sources/rust-crates/`, `sources/rust-git/`, `sources/rust-stdlib/`, and `sources/rust-stdlib-submodules/`, below `/opt/noca/open-source/`. Registry sources have Cargo.lock checksums; compiler and submodule archives use exact commits observed in installed binaries. |
| Supplemental missing license texts | `sources/notice-supplements/` and `licenses/` below the same directory; missing fastmcp/logfire notices are also in the application wheel. |

`SOURCE_INDEX.json` lists all delivered source paths, hashes, and ingestion
origins. Upstream URLs are build-input provenance, not the delivery location.
`SOURCE_LICENSES.json` identifies source-closure licenses and authors. These
records include source-only test and platform dependencies. They are not claims
that every listed source component is linked into the Linux runtime.

The libtiff 4.7.2 build input uses the Buildroot source mirror. Its SHA-256
matches the previously reviewed upstream archive and is checked before the
download enters the cache. The archive is still delivered inside the container.
Source archive downloads retry temporary connection failures, HTTP 429, and
HTTP 5xx responses up to three total attempts, with 1s and 2s delays. Permanent
HTTP errors and checksum mismatches stop the build. Download errors report the
archive name and URL.

`licenses.json` defines 22 SPDX LicenseRefs with exact copyright texts and hashes
for Ubuntu source-package per-file terms. A LicenseRef is a defined set of terms,
not an unknown-license placeholder. Public-domain statements and custom terms
remain verbatim. A broad copyright file does not make every binary GPL licensed.
The linking report gives the runtime distinctions.

The source bundle increases image size by about 0.5 GB before compression. The
source-builder tools are not installed into the final runtime. Source files are
readable by the normal non-root container user.

## Build, export, and release checks

Authenticate to NVCR with a permitted NGC account. Do not place credentials in
the build context. From `agent/`:

```sh
docker login nvcr.io
docker build --pull --no-cache-filter build,runtime,source-bundle \
  --platform linux/arm64 -t noca-agent:review .
docker run --rm --read-only --tmpfs /tmp --entrypoint python noca-agent:review \
  /opt/noca/build-inputs/scripts/check-publishing.py --bundle-dir /opt/noca/open-source
docker build --platform linux/arm64 --target publishing-artifacts \
  --output type=local,dest=/tmp/agent-publishing .
python scripts/check-publishing.py --bundle-dir /tmp/agent-publishing
```

Run the same checks for Linux AMD64. The export target provides sources and
notices for inspection without publishing an image. The full final build also
runs the evidence validator. Keep the source index and notices associated with
the exact image digest. Regenerate the repository notices and image records
when the base, APT package versions, or lockfile changes. Builds fail if installed
package identities no longer match the reviewed registry.

Agent CI pulls the pinned base digest and rebuilds the `build`, `runtime`, and
`source-bundle` stages for both trusted PRs and `main`. This forces fresh APT
installs and source collection. Docker's normal layer cache does not detect APT
repository updates. The wheel export reuses the build already tested in that job.
These checks detect package changes before merge when the updates are available
at PR build time. APT repositories can still change between PR and `main` builds;
pinning the base does not make later package installations reproducible.

Agent CI requires repository or organization secret `NGC_API_KEY`, with read
access to this base. The username is the literal `$oauthtoken`. Configure the
secret before running container CI. Fork PRs run unit/wheel checks but do not receive
NVCR credentials or run the authenticated container job.

## GitHub release publication

Publishing a CLI GitHub Release (`vX.Y.Z` or `vX.Y.Z-dev-vN`) starts native
AMD64 and ARM64 image builds in [Release](../../.github/workflows/release.yml).
Agent CI and release jobs share the
[native image qualification action](../../.github/actions/build-agent-image/action.yml):
fresh APT stages, wheel comparison, container tests, source/attribution checks,
and the installed runtime regression suite. The exact local image that passed
those checks is pushed under a `build-<run>-<attempt>-<arch>` staging tag.

After CLI, controller, and native image builds pass, the publisher checks both
platform digests and the source revision, creates a two-platform index, and
signs and verifies both platform manifests and the index. It uses Cosign 3.1.3,
the CLI's existing trusted public key, the private-signature format,
and `ghcr.io/nvidia/noca/signatures`. The release tag is published only after
signature verification. No production signing key reaches a build or PR job.

The release image is `ghcr.io/nvidia/noca:<release-tag>`. Stable releases
update `latest` only when GitHub identifies that tag as its latest release and
the release is not marked as a prerelease. Development releases publish only
their version tag. Controller-only `services-v<version>` releases do not publish
agent images. The GitHub Release includes `agent-image.json` with the signed
index digest, both platform digests, source revision, tags, and signature
repository; its checksum is in `checksums.txt`.

Configure these repository or organization Actions secrets before releasing:

| Secret | Value |
| --- | --- |
| `NGC_API_KEY` | Read access to the approved NVIDIA Ubuntu base. |
| `COSIGN_PRIVATE_KEY` | Complete encrypted Cosign key file that matches `security/cosign.pub`. |
| `COSIGN_PASSWORD` | Password for that existing Cosign key. |

For an existing local key, set the key contents and enter the password at the prompt:

```sh
gh secret set COSIGN_PRIVATE_KEY --repo NVIDIA/NOCA \
  < "$HOME/.config/noca-signing/cosign.key"
gh secret set COSIGN_PASSWORD --repo NVIDIA/NOCA
```

GHCR authentication uses the workflow's `GITHUB_TOKEN` with `packages: write`.
Both the native-image job and the signing/publishing job already request this
permission. The NVIDIA organization must also allow the workflow to create the
new packages. Repository renaming does not rename GHCR packages or copy their
access settings.

For each package, open **Settings → Manage Actions access**, add `NVIDIA/NOCA`,
and select **Write**, unless that access is already inherited from the linked
repository. Check both packages separately:

- [`noca`](https://github.com/orgs/NVIDIA/packages/container/noca/settings)
- [`noca/signatures`](https://github.com/orgs/NVIDIA/packages/container/noca%2Fsignatures/settings)

Image builds include the `org.opencontainers.image.source` label for
`NVIDIA/NOCA`. Check the repository link and Actions access for the separate
Cosign signature package as well. Existing Cosign and NGC secrets remain valid;
a separate GHCR PAT is not required when package creation and access are allowed.
Private pulls require read access to both packages. Set package visibility
separately if anonymous pulls are intended.

The new path receives images from future releases. Existing native release tags
are not copied automatically. Codex uses the locally built image
`noca-codex:local`; it is not published to a container registry.

Build staging tags can remain after a failed release. Consumer references use
the signed release tag or digest. Existing source-delivery and legal review
requirements still apply; the automation and this document do not grant legal
approval or establish a SLSA provenance attestation.

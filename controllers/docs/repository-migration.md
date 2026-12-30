# Controllers repository migration

The services source was imported from `nemocua-services`, branch `main-ax`,
commit `207603560390a17e18597ca8d32ab836ab57c7d2`, fetched on 2026-11-04.
`IMPORT.json` records the original SHA-256 hashes for the imported files that
remain in the monorepo. The original repository, branch, and local edits were
preserved.

The imported source now lives under `controllers/`. `IMPORT.json` retains the
original file names and hashes. `path_map` maps those files to their current
locations. License sidecars move with their source files.

The import contains browser, terminal, legacy computer-use, and current Computer
Interaction source, tests, contract fixtures, launchers, native build scripts,
security assessments, and design records. Git metadata, worktrees, virtual
environments, local logs, binaries, caches, `.DS_Store`, GitLab CI, and source-repo
assistant/review configuration are excluded. The monorepo's policies apply.

## Repository layout and execution

Run controller commands from `controllers/`. This directory is the build root.
The Python packages are `computer_controller`, `browser_controller`, and
`terminal_controller`; the prior computer-use implementation is under
`computer_controller/legacy/`. Imports, launchers, PyInstaller specifications,
setup scripts, and test paths use this layout. The Go CLI
builds from repository root, and the agent retains its separate `agent/` environment.

```sh
cd controllers
uv venv --python 3.12 .venv
uv pip sync --python .venv/bin/python --require-hashes requirements-test.lock
.venv/bin/python -m unittest discover -s tests -p 'test*.py' -v
.venv/bin/python -m unittest discover -s computer_controller/tests -p 'test*.py' -v
.venv/bin/python -m computer_controller.scripts.generate_openapi --check
.venv/bin/python -m computer_controller.scripts.generate_legacy_baselines --check
.venv/bin/python scripts/check-licenses.py
```

On Windows, use `.venv/Scripts/python.exe`. CI uses Python 3.12. The local
`.python-version` now matches that source-test environment. Native release
builds retain the original patched Python 3.11.18 recipe and security checks.
The source requirement files are retained; `requirements-test.lock` adds a
cross-platform, hash-checked test/runtime resolution without replacing the
native release build's patched wheels and source inputs.

To update the test lock after reviewing dependency changes:

```sh
uv pip compile requirements-test.txt --python-version 3.11 --universal \
  --generate-hashes --output-file requirements-test.lock
```

Python 3.11 remains the minimum supported version in the resolver. Lock metadata
has an SPDX sidecar; generated requirements and original source files retain
original contents where possible.

## API and launcher compatibility

The new Computer Interaction contract snapshot is unchanged. Browser, terminal,
and legacy computer-use API snapshots retain their original content hashes.
The protected-source baseline was refreshed for the reviewed path/import and
executable-name changes; subsequent source changes still fail the check.
The baseline drops the accidentally tracked `.DS_Store` entry and ignores SPDX
sidecars. The baseline generator accounts for the `controllers/` Git prefix.

Native executables use the three controller package names, with `.exe` on
Windows. CLI lifecycle checks resolve executable names within the verified stage.
Ownership and foreign-listener checks still apply. Archives use
`noca-controllers-<platform>-v<version>` and require the matching signed
manifest. Older `nemocua-services-*` archives are not selected. Release tags,
transport manifest keys, authentication settings, ports, and HTTP APIs stay compatible.
Tests use fake
platform adapters to check contract behavior. Local HTTPS checks also verify
that the terminal service denies an unauthenticated health request and accepts
the same request with a test bearer token. These checks do not qualify real
Windows UI Automation, macOS Accessibility, or Linux desktop sessions.

For remote source deployment, follow the [SSH target guide](../README_SSH.md).
Package deployment through the Go CLI uses signed release archives.

## Continuous integration and builds

[Controllers CI](../../.github/workflows/ci-controllers.yml) runs source, deployment,
contract and adapter tests on hosted Linux AMD64, Linux ARM64 and Windows AMD64
runners, and on macOS ARM64. The macOS job uses the self-hosted runner in
`NVIDIA/NOCA` and a hosted one in copies of the repository. The workflow verifies source notices and the OpenAPI snapshot. It has
read-only repository permissions and uses no signing key.

The macOS source-test job selects Homebrew OpenSSL 3 through `GITHUB_PATH`.
Apple's system LibreSSL does not support the `pkeyutl -rawin` command used for
Ed25519 package manifests. Local macOS test runs also need OpenSSL 3 on `PATH`.
The native macOS build uses the OpenSSL binary from its patched native prefix.

[Build controller packages](../../.github/workflows/build-controllers.yml) supports
manual builds for `all`, `linux-amd64`, `linux-arm64`, `windows` (AMD64), and
`macos-arm64`. It is also called by the release workflow. The build checks patched
runtime/native-library inputs and frozen executables before staging binaries.
Linux uses native manylinux_2_34 build containers to retain the
existing glibc compatibility target. These are build environments, not shipped
agent containers. Do not substitute the agent's Ubuntu base for this target
without a separate binary compatibility review.

The Linux build selects the patched OpenSSL executable and libraries together
in the parent shell. It prints the selected executable and version before setup
and tests. Loader and key-generation errors fail the signing tests; they are not
treated as unsupported-algorithm skips.
Each Linux job also marks only `GITHUB_WORKSPACE` as a Git safe directory in
the build container, so the signing tests can read commit metadata despite the
mounted checkout's different owner.

The build uploads archives and separate security evidence as workflow artifacts,
retained for seven days. Manual builds use `v0.0.0-dev-v<run-id>` archive versions
and produce unsigned review outputs. Linux and Windows use hosted runners.
macOS uses the self-hosted runner with labels `self-hosted`, `macOS`, `ARM64`.
The native macOS job bootstraps with Homebrew `python@3.12`, using its explicit
executable path. It does not use `actions/setup-python` or require the hosted
runner's `/Users/runner` directory. The distributed runtime is still built from
the pinned Python source. Its build compiles the pinned native sources, checks
the libraries loaded by
Python, and checks the native libraries embedded in each executable. Mach-O
architecture and code-signature checks run before packaging. These checks do
not qualify real desktop accessibility or input. No GitLab pipeline or Pages
deployment is imported.

The Python build uses the macOS runtime-path flag already set in `LDFLAGS`.
Python 3.11's automatic OpenSSL runtime-path flag is disabled because Apple ld
rejects its `-rpath=...` syntax. Configuration must enable both `_ssl` and
`_hashlib` before compilation starts. The configure log is retained with the
native build logs in the security evidence artifact.

For example, start an on-demand build after the workflow is on the selected ref:

```sh
gh workflow run build-controllers.yml --ref main -f platform=all
```

For a build before merging, use the
[PR controller build workflow](../../.github/workflows/build-controllers-pr.yml).
Create the `build-controllers` repository label once, then add it to the PR:

```sh
gh label create build-controllers --repo NVIDIA/NOCA \
  --description "Build controller packages for all four platforms" --color 1D76DB
gh pr edit <PR-number> --repo NVIDIA/NOCA --add-label build-controllers
```

The label starts all four native builds against the PR merge commit. New commits
and reopening the PR rebuild while the label is present. New builds cancel older
builds for the same PR; unrelated label changes do not restart or cancel them.
Remove the label to stop builds on future commits. To retry without a new commit,
rerun the workflow or remove and reapply the label. These builds use read-only
permissions, receive no signing secrets, and upload unsigned review archives and
security evidence. Fork PRs are skipped because the macOS build uses a self-hosted
runner. This `pull_request` trigger works from the PR branch before the workflow
is merged into `main`, unlike the manual Actions button.

## License, source, and release boundaries

NVIDIA-authored files use the monorepo's Apache-2.0 terms. Existing source,
fixtures and diagrams use SPDX sidecars so attribution does not change their
behavior or stored hashes. `LICENSE`, `NOTICE`, and `THIRD_PARTY_NOTICES.md` are
included in staged packages. Package staging also gathers available dependency
notices and a package/version/license/location summary under `third_party/`,
and writes consolidated `THIRD-PARTY.txt`.

That notice collection represents the build environment. It can contain tools
not embedded in an executable. A release still needs its actual binary/native
inventory, matching source and patches, upstream notice corrections, applicable
GPL/LGPL replacement/relinking rights, and formal approval. The existing
[controller artifact inventory](../../third_party/inventories/controllers/FULL_RELEASE_REVIEW.md)
remains scoped to the inspected v0.1.0 binaries; it is not relabelled as a scan
of this source. Its retained notices are in the repository's
[shared license collection](../../third_party/licenses/README.md).

Image/container compliance records under `agent/` are separate from services
binary compliance. This migration does not claim to close any outstanding
services license or OSRB review.

The manifest helper now records `github-actions` by default and accepts an
explicit `--build-system` for other producers. The signed schema and Ed25519
verification remain unchanged; existing signed legacy provenance is accepted.
The monorepo CLI retains its trust anchor and signature/archive checks. It
accepts `services-v<version>` source refs as well as the legacy `v<version>`
form, with exact version matching in both cases. See
[package signing](service-package-signing.md).

Publishing a GitHub Release starts the release workflow; a tag push alone does
not. CLI `v<version>` releases build CLI archives and all four controller packages.
Controller-only `services-v<version>` releases build the same four controller
packages. Publication waits for every required build to succeed. The Ubuntu
publishing job signs each archive's manifest, verifies it against the CLI's
checked-in public key, and uploads the archive/manifest pairs plus
`controller-checksums.txt`. Build jobs receive no signing key.

Before a release, configure the repository Actions secret
`SERVICE_PACKAGE_SIGNING_KEY` with the existing Ed25519 private key in PEM form,
including real newlines. It must match
`security/service-package-signing-public.pub`; do not generate a replacement key
for CI. Only the publishing job receives this secret. An absent or mismatched
key stops publication. Manual builds do not need it. The existing license,
source, and release review requirements still apply to distributed binaries.

The CLI accepts signed controller assets on either tag form. Explicit versions
try the existing `services-v<version>` tag first, then `v<version>` only if the
first tag returns HTTP 404. Latest-version lookup requires both the platform
archive and signed manifest, so CLI releases without controllers are skipped.

# Third-party notices

NOCA includes and uses third-party open-source software. Each component retains its own license terms; the NOCA Apache License does not replace them.

The Go and npm inventories cover the current source manifests. Separate service and agent image collections describe the inspected artifacts. Components installed from unpinned OS packages or container images require an inventory of the resolved release environment for each shipped build.

Package notices are grouped in one [shared license collection](third_party/licenses/README.md),
with a [combined summary](third_party/licenses/SUMMARY.csv). The
[artifact inventories](third_party/inventories/README.md) retain separate release,
platform, and source-delivery evidence. Sharing identical notices does not change
those evidence limits.

## Go runtime and modules

The GitHub release workflow selects Go 1.26.12. Its runtime and standard-library license, patent grant, and applicable third-party notices are retained under [third_party/licenses/go-stdlib/go1.26.12](third_party/licenses/go-stdlib/go1.26.12/). The minimum Go version in [go.mod](go.mod) is 1.26.12. A build with another toolchain needs the notices for that toolchain before distribution.

[THIRD_PARTY_DEPENDENCIES.csv](THIRD_PARTY_DEPENDENCIES.csv) lists all 73 modules declared in the current `go.mod`, at their selected versions. The standalone ChatGPT sign-in helper uses `go-oidc` and `go-jose` for OpenID Connect verification. The CGO-disabled amd64/arm64 builds of the main CLI use 67 modules on Linux and 68 on macOS. `github.com/erikgeiser/coninput`, `github.com/inconshreveable/mousetrap`, and `github.com/mattn/go-localereader` are Windows-only dependencies retained in the module manifest; they are not compiled into these release targets. Upstream license, notice, and patent files are copied without changes under [third_party/licenses/go](third_party/licenses/go/). The pinned `go-localereader` source declares MIT in its README but has no separate license file; that README is retained as the declaration.

Gorilla WebSocket is pinned to upstream commit `e064f32e3674` (`v1.5.4-0.20250319132907-e064f32e3674`), which uses `crypto/rand` for frame mask keys. The latest tagged release, `v1.5.3`, still uses `math/rand`.

The native host MCP relay adds the official Go MCP SDK and a CGO-free SQLite driver. The MCP SDK is transitioning from MIT to Apache-2.0 for code; its root license retains both code licenses and the CC-BY-4.0 terms for documentation. SQLite and modernc dependencies retain their root licenses and incorporated-software notices, including public-domain SQLite, musl and other permissive code. The complete upstream notices are copied without changes, including references to optional packages that this CLI does not import.

## Vendored browser code

The VM dashboard embeds noVNC 1.6.0, based on upstream commit `a8dfd6a3ea3c74244f5ebdaa5a7f1023007a7820`, under `internal/vmdashboard/assets/vendor/novnc/`. noVNC uses MPL-2.0 and applicable BSD-2-Clause/BSD-3-Clause terms for incorporated code. Its pako library, regenerator-runtime, and Babel helpers use MIT. The corresponding license and attribution files are retained beside the vendored source and under [third_party/licenses/vendor](third_party/licenses/vendor/).

NOCA modifies `lib/util/browser.js` to replace top-level `await` with asynchronous promise handling and generates `core/rfb.js` from the vendored `lib/` tree. Binary recipients can obtain the corresponding Source Code Form from the source archive for the matching NOCA tag on [NVIDIA/NOCA Releases](https://github.com/NVIDIA/NOCA/releases), at the same vendored source path. Preserve this source availability and the upstream copyright headers when publishing.

## Documentation and separately installed components

[THIRD_PARTY_NPM_DEPENDENCIES.csv](THIRD_PARTY_NPM_DEPENDENCIES.csv) records the 11 non-root package paths and resolved versions in [hosted_docs/package-lock.json](hosted_docs/package-lock.json), including optional platform binaries. The `License` column records package license declarations, supplemented by the shipped license where metadata is absent; `NOASSERTION` identifies an unresolved conflict. It does not establish license coverage for every component embedded in a package.

`fern-api` 5.168.0 omits a license field in its package metadata but ships an Apache-2.0 license. Its bundled license notices are retained verbatim in [BUNDLED_NOTICES.txt](third_party/licenses/npm/fern-api@5.168.0/BUNDLED_NOTICES.txt). Scarf 1.4.0 declares and ships Apache-2.0. BAML 0.219.0 describes its source project as Apache 2, but its TypeScript package metadata declares MIT while the npm wrapper ships the Apache-2.0 root `LICENSE`; its CSV entry is `NOASSERTION` pending upstream clarification. Its eight optional native packages declare MIT but contain no standalone license files. Their MIT entries record those declarations, not a verified inventory of the native binaries' incorporated components.

Upstream licenses and Fern’s bundled notices are retained under [third_party/licenses/npm](third_party/licenses/npm/). The [package coverage table](third_party/licenses/npm/README.md) accounts for all 11 lockfile entries, links their exact published archives, and identifies missing or conflicting license evidence. The archives were verified against the lockfile integrity values. BAML is Fern’s only separately declared optional npm dependency; Scarf and the eight native packages are dependencies of BAML. Fern also embeds other libraries, so these 11 entries are not its complete component inventory. Its bundled notices supplement the lockfile inventory without establishing complete embedded-component coverage.

Fern downloads its preview runtime separately. That runtime is outside this lockfile inventory and needs separate dependency and license review if distributed. Fern, BAML, and the preview runtime executables are not included in the Go CLI release archives; the archives include the repository's collected notice records.

The main inventory also lists OpenShell, Docker/Moby, Multipass, Cosign, AWS CLI, Python, NeMo Guardrails, sandbox image additions, VM desktop packages, and developer/CI tools. These are separately installed components, not code linked into the Go executable. Docker Desktop and other proprietary alternatives have their own terms; the Apache-2.0 entry for Docker applies only to the OSS Docker CLI/Moby engine.

NeMo Guardrails is pinned to `nemoguardrails[server]==0.24.1` in `examples/guardrails/Dockerfile`; its [upstream license](https://github.com/NVIDIA-NeMo/Guardrails/blob/v0.24.1/LICENSE.md) is Apache-2.0. The `python:3.12-slim` base tag does not pin a patch version or image digest. Python uses the [Python license and incorporated-software notices](https://docs.python.org/3.12/license.html). Cosign uses [Apache-2.0](https://github.com/sigstore/cosign/blob/main/LICENSE); AWS CLI uses [Apache-2.0](https://github.com/aws/aws-cli/blob/v2/LICENSE.txt).

For unpinned Linux packages, `Distribution-specific` means the exact license set must be read from the selected distribution's package metadata and installed copyright/license files, such as `/usr/share/doc/<package>/copyright` on Debian/Ubuntu. Meta-packages and desktop groups select multiple components with different licenses. Distribution aliases are listed separately where the provisioning script uses different package names. Do not substitute a single guessed license for a desktop group.

The OS base images, unpinned `httpx`/`websockets` installations, and Guardrails transitive Python dependencies need a resolved package inventory and notices for each shipped image. Agent images and signed service archives are separate NVIDIA products; their embedded dependencies and notices belong to their own release inventories. User-selected MCP servers and model providers also require their own dependency and terms review.

## Agent source

The Python agent source is included under [agent/](agent/), with its original
Apache-2.0 LICENSE, NOTICE, and source copyright headers. Its independently
resolved runtime and test dependencies are pinned in [agent/uv.lock](agent/uv.lock).
These dependencies are separate from the Go and npm inventories above.

[Agent-specific notices](agent/THIRD_PARTY_NOTICES.md) retain the missing upstream
license texts for fastmcp-slim 4.1.6 and logfire-api 5.4.0. Their source URLs and
hashes are recorded beside them, and the agent wheel includes these supplemental
texts. Other dependency notices remain with their installed distributions.

## Agent image layer additions

[third_party/inventories/agent-image/README.md](third_party/inventories/agent-image/README.md)
records software added above the exact Ubuntu 24.04 base in the inspected local
AMD64 and ARM64 builds. Each platform has 36 added Ubuntu packages and 64 added
runtime Python distributions, with no changed base-package versions. The
[summary](third_party/inventories/agent-image/SUMMARY.csv) contains 100 combined
package/version records and links them to retained notices and source references.
Unchanged base packages and optional source-lock references are excluded.

The base uses the NVIDIA-managed Ubuntu `24.04` tag (approval
reference Bug 4960044). The final image delivers source archives and distribution
patches for additions, native libraries, Rust source closure, and four base
source supplements under `/opt/noca/open-source/sources/`. The remaining base
sources are available in the linked NVIDIA archive. [Publishing evidence](agent/docs/container-publishing.md)
records exact locations and [GPL/LGPL usage](agent/compliance/COPYLEFT_USAGE.md).
[THIRD-PARTY.txt](THIRD-PARTY.txt) supplies consolidated container attribution;
the same file is generated inside every final image. Regenerate these records
for the exact released image. Release approval and signing remain separate steps.

## Controllers source

NVIDIA-authored controller source is under [controllers/](controllers/) with Apache-2.0
LICENSE, NOTICE, SPDX headers/sidecars, and retained API contract fixtures.
Dependencies keep their own terms. The native build scripts retain the original
patched source inputs and security checks. Staged packages include available
build-environment license files, attribution and a package/version/location
summary; this is not a complete binary SBOM or release approval. See the
[controller notice scope](controllers/THIRD_PARTY_NOTICES.md) and
[controller development and release guide](controllers/docs/development.md).

## Services v0.1.0 binaries

[The full service package review](third_party/inventories/controllers/FULL_RELEASE_REVIEW.md) inventories the packages identified in all nine executables from the Linux ARM64, Linux x86-64, and Windows archives. [RELEASE_DEPENDENCIES.csv](third_party/inventories/controllers/RELEASE_DEPENDENCIES.csv) records 257 component/version entries. The retained collection includes Python and vendored package notices, native libraries, Rust components, compiler and packager runtimes, Unicode data, and Microsoft runtime terms. Supplemental Rust source-lock dependencies are listed separately from artifact-derived components.

Archive member hashes and module classification cover all inspected executable contents. Missing version metadata is recorded as `UNRESOLVED`, with a separate notice reference version. Open items include the SDK's absent license text, conflicting PyMsgBox license declarations, the Windows liblzma version/license, exact build and distribution-source records, and applicable source/relinking and redistribution conditions. This collection does not establish a fully verified build SBOM or release approval.

[third_party/inventories/controllers/README.md](third_party/inventories/controllers/README.md) records a targeted review of ten reported findings in the Linux ARM64, Linux x86-64, and Windows services v0.1.0 archives. It includes retained upstream notices, source provenance, archive and embedded-file hashes, proposed component/license corrections, and open review items. Service-scoped rows in the main dependency inventory describe these separate executables; they are not libraries linked into the Go CLI.

The inspected Google package is `google-api-core` 2.43.2 under Apache-2.0; the reported 2.43.1 wheel is also Apache-2.0. The observed native components include GCC's `libstdc++` runtime with its Runtime Library Exception, BSD-2-Clause LZ4, LGPL util-linux libraries at two different versions, and 0BSD `liblzma`. See the service record for the full component table and the limits of these corrections.

This collection does not establish OSRB approval or complete service compliance. The nine required OSRB bug IDs, exact distribution sources and patches, applicable source delivery and LGPL replacement/relinking rights, complete service SBOMs, and inclusion of notices in service archives remain open. Published service archives were not changed. Any changed service archive must pass the release checksum and signing process.

## Release packaging

The GitHub release workflow and GoReleaser template include `LICENSE`, `NOTICE`, `THIRD-PARTY.txt`, this notice, both dependency inventories, their license sidecars, and the collected `third_party/licenses/` tree. Validate these files against the actual toolchain and built artifacts before publishing. NVIDIA's legal review and the separate image/service inventories remain required.

## Codex harness and CLI

The optional harness and local-image build context are in
[3p_agents/codex](3p_agents/codex/README.md). The image installs OpenAI's
`@openai/codex` 0.162.1 under Apache-2.0; the Go CLI does not include the Codex
binary. The [Codex notices](3p_agents/codex/THIRD_PARTY_NOTICES.md) retain its
upstream LICENSE and NOTICE, the Ratatui MIT license referenced by that NOTICE,
and immutable source URLs and hashes. The image preserves installed dependency
notices. The native-agent image inventory does not cover the Codex additions.

# Open source readiness checklist

This checklist tracks NOCA's open source readiness. The latest release reviewed here is [v0.0.2](https://github.com/NVIDIA/NOCA/releases/tag/v0.0.2). Record NVIDIA's formal open source and release approvals for the artifacts they cover.

## Controllers source migration

- [x] Import the latest `main-ax` tracked-file snapshot into `controllers/`, with source provenance, renamed component packages, and SPDX sidecars.
- [x] Add GitHub tests and manual native Linux/Windows build workflows; retain TLS, authentication, and signed manifest compatibility.
- [x] Include first-party notices and available dependency attribution in staged controller packages.
- [x] Verify checksums and signed manifests and inspect the four published v0.0.1 controller archives. See the [v0.0.1 controller release evidence](third_party/inventories/controllers/V0.0.1_RELEASE_REVIEW.md).
- [x] Record the v0.0.1 OSRB approval dated 2026-11-13 in the [controller release evidence](third_party/inventories/controllers/V0.0.1_RELEASE_REVIEW.md#release-approval-and-artifact-scope).
- [x] Review and publish the four v0.0.1 controller runtime SBOMs. The maintainer accepted the documented attribution gaps on 2026-12-22. See the [controller SBOM index](https://github.com/NVIDIA/NOCA/releases/download/v0.0.1/controller-sboms.json).
- [x] Verify the checksums and signatures of the four published v0.0.2 controller archives. Match each archive, manifest, and runtime SPDX SBOM to the [v0.0.2 controller SBOM index](https://github.com/NVIDIA/NOCA/releases/download/v0.0.2/controller-sboms.json).
- [x] Record v0.0.2 approval coverage and corresponding-source delivery. Verify replacement or relinking where applicable. Review the 301 native file occurrences and four Python module occurrences without package attribution in the [v0.0.2 controller SBOM index](https://github.com/NVIDIA/NOCA/releases/download/v0.0.2/controller-sboms.json).

## Ownership and governance

- [x] Import community policies and GitHub issue and pull-request templates.
- [x] Confirm named maintainers and GitHub handles in `MAINTAINERS.md`.
- [x] Add `.github/CODEOWNERS` after teams and ownership paths are confirmed.
- [x] Verify that the [default ruleset](https://github.com/NVIDIA/NOCA/settings/rules/30248435) requires one approving review and a code-owner review on `main`. GitHub reports no errors in `CODEOWNERS`, which assigns all paths to `@NVIDIA/noca-maintainers`.
- [x] Verify that the [main-checks ruleset](https://github.com/NVIDIA/NOCA/settings/rules/30739801) requires `Go checks` and `Fern documentation checks` from GitHub Actions. Repository administrators can bypass this ruleset.
- [x] Verify that all external contributors need approval to run workflows from forks. [Actions settings](https://github.com/NVIDIA/NOCA/settings/actions)
- [x] Verify that the default Actions token is read-only and that GitHub Actions cannot create or approve pull requests. [Actions settings](https://github.com/NVIDIA/NOCA/settings/actions)
- [x] Confirm the [public repository URL](https://github.com/NVIDIA/NOCA) and [support policy](SUPPORT.md).
- [x] Confirm the repository description and topics. The description uses the previous product name, and the repository has no topics.

## Licensing and dependencies

- [x] Import the Apache License 2.0 and project notice.
- [x] Confirm outbound licensing and complete NVIDIA legal review.
- [x] Add or review SPDX identifiers and sidecars for NVIDIA-authored files.
- [x] Refresh Go and npm dependency inventories from the current source and lock files; include missing separately installed components.
- [x] Collect upstream notices for the configured Go 1.26.12 release toolchain, declared Go modules, and vendored browser code.
- [x] Collect upstream notices and artifact evidence for the ten reported services v0.1.0 license findings; document component and license corrections in `third_party/inventories/controllers/README.md`.
- [x] Inspect all three services v0.1.0 archives; retain notices under `third_party/licenses/` and artifact coverage and Rust source-reference records under `third_party/inventories/controllers/`.
- [x] Collect defined licenses and attribution under `third_party/licenses/`, with agent image additions and source-delivery evidence under `third_party/inventories/agent-image/`.
- [x] Deliver added-software sources and base source supplements inside the agent image; document NVIDIA-hosted base sources and GPL/LGPL use in `agent/docs/container-publishing.md`.
- [x] Publish and verify digest-matched SPDX SBOMs for the v0.0.1 Linux AMD64 and ARM64 agent images. See the [release SBOM index](https://github.com/NVIDIA/NOCA/releases/download/v0.0.1/sboms.json).
- [x] Verify authenticated GitHub agent container checks on Linux AMD64 and ARM64. [Agent CI](https://github.com/NVIDIA/NOCA/actions/runs/51248376747)
- [x] Publish and verify digest-matched SPDX SBOMs for the v0.0.2 Linux AMD64 and ARM64 agent images. Record the separate agent image release review.
- [x] Verify the MouseInfo, PyGetWindow, and Windows liblzma notices against the v0.0.1 release evidence and add them to controller package staging. [Controller notice review](third_party/inventories/controllers/V0.0.1_RELEASE_REVIEW.md#notice-corrections)
- [x] Verify the staged MouseInfo and PyGetWindow notices in all four signed v0.0.2 controller archives and the liblzma notice and authors list in the Windows archive.
- [ ] Obtain the browser-use-sdk 3.15.0 permission and copyright notice and resolve the PyMsgBox 2.0.1 license conflict with upstream.
- [x] Resolve unreported package versions in the controller runtime SBOMs.
- [x] Record the nine required services OSRB bug IDs and decisions; confirm the Google SBOM correction against the scanner's exact artifact.
- [x] Obtain matching distribution sources, patches, and notices for service libraries; verify applicable source delivery, LGPL replacement/relinking rights, and GCC Runtime Library Exception conditions.
- [x] Complete service SBOMs, repeat license scans, and include notices and source information in service release archives; regenerate checksums and signed manifests for changed archives.
- [x] Resolve and review distribution-specific license entries, OS image packages, and transitive Python dependencies for each shipped image.
- [x] Include legal files, dependency inventories, and the collected license tree in GitHub release packaging; validate the generated archives before publication.
- [x] Review binary assets, video, Git LFS use, development images, and container features for redistribution.
- [x] Run source, secret, credential, personal-data, binary, and license scans on the final tree and history.

## Internal dependencies and public usability

- [x] Use GHCR for the default native agent image and GitHub Releases for VM service packages.
- [x] Build and verify the [local Codex image](3p_agents/codex/README.md). Test the default `noca-codex:local` image in a sandbox linked to a VM.
- [x] Replace or clearly document internal model endpoint defaults and environment-specific parser deployments.
- [x] Publish the v0.0.2 native agent image and signatures to GHCR. Verify the release tag, image index, and both platform digests with the CLI's trusted Cosign key and no registry credentials. [Signed image reference](https://github.com/NVIDIA/NOCA/releases/download/v0.0.2/agent-image.json)
- [x] Resolve VM service packages from GitHub Releases while preserving required archive/manifest verification.
- [x] Validate a live controller deployment using the v0.0.2 archives and signed manifests from GitHub Releases.
- [x] Verify the public v0.0.2 installer on macOS ARM64. The installed CLI reported v0.0.2 and the release commit.
- [x] Review historical docs, fixtures, help text, and logs for internal URLs and environment-specific assumptions.
- [x] Document and test a fully public setup using available images, signed services, and model providers.

## GitHub delivery

- [x] Import GitHub Actions CI and release workflow templates.
- [x] Retain the cognitive-complexity limit of 15 and documentation dependency checks.
- [x] Import Dev Container configuration and local `act` instructions.
- [x] Verify the CI, Agent CI, Controllers CI, and Fern checks on the v0.0.2 commit. [Commit checks](https://github.com/NVIDIA/NOCA/commit/0807956d52a0da2664259973ceb5d1e9122dd00f/checks)
- [x] Verify that the v0.0.2 release workflow can build and publish with the configured runner labels and permissions. [Release run](https://github.com/NVIDIA/NOCA/actions/runs/51250233152)
- [x] Import and refresh the inventories and license tree required by release packaging.
- [x] Verify checksums for the four published v0.0.2 Linux and macOS CLI archives.
- [x] Verify v0.0.2 controller manifest signatures and agent image signatures. Confirm the signed controller manifests and agent release reference identify the release commit.
- [x] Confirm release provenance requirements for the CLI archives and record how to verify them.
- [x] Publish the Fern handbook and verify anonymous access to the [production quickstart](https://docs.nvidia.com/noca/docs/quickstart). Confirm that the repository homepage uses the production domain. [Publish run](https://github.com/NVIDIA/NOCA/actions/runs/51250233111)
- [x] Confirm whether to remove the legacy GitHub Pages configuration. The legacy public URL returned HTTP 404, but GitHub still reports a Pages site record.
- [x] Remove GitLab CI configuration and CI-only Sonar jobs; retain GitHub Actions workflows.

## Validation

Run the current Go tests, vet, build, lint, complexity checks, documentation audit, dependency regression checks, and documentation build before publication. Exercise the public signed-image and service-package paths separately. Importing these templates does not establish release readiness or complete a security assessment.

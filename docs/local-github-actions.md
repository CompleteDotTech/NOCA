# Run GitHub Actions locally with act

[`act`](https://github.com/nektos/act) runs the repository's GitHub Actions jobs in Docker containers. The checked-in `.actrc` selects `.github/workflows/ci.yml` and a runner image with the tools needed by the Go and documentation jobs.

## Prerequisites

- Docker Engine, Docker Desktop, Colima, or another Docker-compatible daemon.
- `act` 0.2.89 or newer.
- At least 4 CPUs and 4 GB of memory available to the Docker VM.

On macOS with Homebrew and Colima:

```bash
brew install act colima docker
colima start --cpu 4 --memory 4
```

Verify the setup:

```bash
act --version
docker info
```

## Run CI

From the repository root:

```bash
# List the jobs act finds.
act --list

# Validate planning without running containers.
act pull_request --dryrun

# Run the Linux pull-request jobs (macOS requires a native runner).
act pull_request

# Run one job.
act pull_request --job go
act pull_request --job docs
```

The first run may download the runner image, action implementations, Go toolchain, and Node dependencies.

## Architecture behavior

The repository intentionally does not set `--container-architecture` in `.actrc`. Docker therefore runs the CI container using the host VM's native architecture: arm64 with an arm64 Colima/Docker VM on Apple Silicon, and amd64 on an amd64 host. GitHub-hosted `ubuntu-latest` remains amd64, so the hosted workflow still validates amd64.

To explicitly try the amd64 container on an arm64 host:

```bash
act pull_request --container-architecture linux/amd64
```

That mode uses emulation and may be slower or fail in toolchains that do not behave reliably under emulation. Use the default native mode for routine local CI and GitHub Actions for the authoritative hosted amd64 result.

## Secrets and event data

The current CI workflow does not require secrets. If a future workflow does, keep local values in `.act.secrets`, `.act.vars`, or `.act.event.json`; these files are ignored by Git. Never commit credentials.

```bash
act pull_request --secret-file .act.secrets
```

Local `act` success is a fast compatibility check, not a replacement for GitHub's required status checks.

## Native macOS checks

The `macos` CI job uses the self-hosted runner labeled `[self-hosted, macOS, ARM64]`. It runs the Go unit tests and vet checks, builds the native ARM64 CLI, and checks its `version` and `--help` commands. It runs on main pushes, manual dispatches, and pull requests from this repository. Fork pull requests skip this job so untrusted code cannot run on the self-hosted machine; their Linux checks still run. In copies of this repository, the job uses GitHub's hosted `macos-15` ARM64 runner.

Docker-based `act` cannot run this native macOS job. Use `--job go` and `--job docs` for local Linux checks. macOS GUI/service integration tests that need packaged services or desktop permissions still require their documented opt-in setup.

## Release builds

Release packaging is defined in `.github/workflows/release.yml` and runs only on GitHub when a release is published. CLI tags must match `vX.Y.Z` or `vX.Y.Z-dev-vN`; service release tags such as `services-v0.0.66-dev-v35` skip the CLI build jobs.

Configure GitHub self-hosted runners with the labels required by the build matrix:

- Linux amd64 uses `[self-hosted, Linux, X64, amd64]`;
- Linux arm64 uses `[self-hosted, Linux, ARM64]`;
- both macOS targets use `[self-hosted, macOS, ARM64]`.

The Linux runners build their native architecture. The macOS ARM64 runner builds both Darwin architectures with `CGO_ENABLED=0` and checks the ARM64 CLI's `version` and `--help` commands before upload. The Intel binary is cross-compiled and is not executed on the ARM64 runner; no Rosetta installation is required. The publishing job remains on Ubuntu and uploads four `noca_<version>_<os>_<arch>.tar.gz` archives and a shared `checksums.txt` to the published GitHub Release. The self-hosted release workflow is intentionally outside `.actrc`; local `act` remains scoped to the non-publishing CI workflow.

The release workflow and GoReleaser template include the refreshed dependency inventories and collected `third_party/licenses/` tree. Complete the remaining distribution-specific licensing and artifact validation items in [the readiness checklist](../OPEN_SOURCE_CHECKLIST.md) before publishing a release.

# Agent container build

The same Python package runs locally or in a container, with target services
hosted separately. See [publishing evidence](container-publishing.md) for the
approved base, delivered sources, attribution, and release checks.

## Build

Run these commands from `agent/` in the NOCA repository:

```sh
docker login nvcr.io
docker build -t noca-agent:dev .
# To build for an x86-64 deployment from an ARM64 host:
docker build --platform linux/amd64 -t noca-agent:dev-amd64 .
docker run --rm noca-agent:dev --help
```

The build stage produces the agent wheel from `pyproject.toml` and dependency
wheels from the hashed runtime requirements exported from `uv.lock`.
The runtime installs those wheels without an index connection. It contains Python
3.12 from Ubuntu 24.04, OpenSSH/sshpass command tools, and procps for
process inspection, with Bash as the agent user's login shell. Both `python` and
`python3` resolve to the installed Python 3.12 runtime even when a sandbox terminal
uses only `/usr/bin:/bin` for PATH. These executables are available directly in
container terminals, independently of the terminal tool. Build tools, project tests and local configuration are excluded from the final
runtime. Required third-party sources, notices and compliance build inputs are
retained under `/opt/noca/`. `.dockerignore` restricts the build context.
The runtime includes `python3-venv` so task commands can create Python virtual
environments.
The build pins the NVIDIA-managed Ubuntu `24.04` image to the multi-platform
digest recorded in the [publishing evidence](container-publishing.md#approved-base).
APT repositories and build-backend ranges can change on later builds; the build
does not claim byte-for-byte reproducibility.
The package capture check rejects changes to reviewed runtime identities.

The entrypoint is `noca-agent`, with `--help` as its default argument. There is
no background server, exposed port, Docker socket or bundled target desktop/browser.
Run/resume execute in the foreground and return the normal JSON and exit status.
Use `--init` so orphaned subprocesses are reaped.

Both build and runtime stages derive from the NVIDIA-managed
`nvcr.io/nvidia/base/ubuntu:24.04` image. The build stage uses a virtual
environment for packaging tools. The runtime installs locked wheels into
`/usr/local/lib/python3.12/dist-packages` with pip's `--break-system-packages`
option; APT-managed Python files stay under `/usr`. Both `python` and `python3`
use Ubuntu's `/usr/bin/python3.12`, including in minimal-PATH terminals.
Aliases under `/usr/local/bin` preserve the absolute Python paths used by
existing relay launchers.

The OpenShell supervisor's documented glibc 2.39 requirement is met by Ubuntu
24.04. The outer CLI
adds only its sandbox user/directories and network-isolation utilities to this
installed image. Those OpenShell requirements are not agent orchestration code.

To install the same application artifact locally, export the cached build's wheel:

```sh
docker build --target wheel --output type=local,dest=/tmp/noca-wheel .
python -m pip install /tmp/noca-wheel/noca_agent-*.whl
```

`NOCA_TEST_WHEEL=/tmp/noca-wheel/noca_agent-0.1.0-py3-none-any.whl`
enables the container test that compares every installed application file to the
exported wheel. Dependency versions are recorded separately; platform-specific
dependency wheels naturally differ between macOS and Linux.

## CI builds

The current [GitHub agent workflow](../../.github/workflows/ci-agent.yml) runs
source tests, clean installed-wheel tests, and native AMD64 and ARM64 container
checks. It does not publish images. The container checks need an NVIDIA NGC key. In a
copy of this repository they are skipped until you add the `NGC_API_KEY` secret and set
the `NOCA_AGENT_CONTAINER_CI` variable to `true`. See [container publishing](container-publishing.md)
for build evidence and the release boundary.

## Image publication and signatures

The GitHub agent workflow builds and tests images. The [release workflow](../../.github/workflows/release.yml)
builds native AMD64 and ARM64 images, verifies their source revisions, and signs
the platform manifests and multi-platform index before publication. See
[container publishing](container-publishing.md) for the signing and evidence requirements. Image signatures are distinct from signed build provenance.

Before distributing an image, qualify both native platforms, preserve the exact
built digest, sign it with the approved key, and verify the signature before
deployment. The trusted public key is retained at `agent/security/cosign.pub`
from the repository root. Docker pull alone does not verify signatures.
CLI `v<version>` releases publish the native/Lite agent image alongside the
CLI and controller artifacts.

## Sandbox terminal

Open Bash directly in a new container or an existing sandbox container:

```sh
docker run --rm -it --entrypoint /bin/bash noca-agent:dev
docker exec -it <container-name> /bin/bash --login
```

From that terminal, `python`, `python3`, and Python scripts using
`#!/usr/bin/env python` use the agent's installed interpreter and packages.
`SHELL=/bin/bash` and the `agent` account's login shell select Bash for launchers
that honor those settings. An outer sandbox launcher that creates a different
user or explicitly selects a shell controls that user's default shell; Bash and
Python remain available in this image. Remote target VM terminals use their own
installed software.

## Agent-local tools and task write permissions

`task_command(command, timeout=60)` runs Bash and Python directly in the existing
agent container. It does not create another container or namespace. `local_command`
is retained as an alias with the same restrictions. `local_file` retains its
read/write/list/exists/mkdir interface.

All three resolve relative paths under `/tmp/noca-agent-<uid>/<task-key>`.
The executor's trusted task workspace determines the key (including the state
store identity); the model cannot select another task through a tool argument.
`task_command` returns this directory as `cwd`. Files survive subsequent steps
and resume while `/tmp` survives; removing the container's tmpfs removes them.
Existing files in the old state-directory workspace are not automatically moved.

Reads, listing and existence checks may access any path the agent OS user can
read. File creation, writes, truncation, removal and renaming by commands and
subprocesses are limited to the active task directory. `local_file` writes and
mkdir use the same kernel guard in addition to path validation. Symlinks do not
grant write access to their outside targets. Agent state and other tasks remain
readable but cannot be changed by these tools.

Linux AMD64/ARM64 with **Landlock ABI 3+** and `libseccomp.so.2` is required. The
image installs libseccomp. These restrictions need no privileges or relaxed Docker
security options, and never fall back to unrestricted execution. Hosts or outer
sandbox policies that block the required kernel calls cause tool execution to
fail with `task_write_guard_unavailable` and the reason the guard could not start; read-only `local_file` operations remain
available. The deployment sandbox still owns network and broader resource policy.

Landlock does not mediate all metadata writes. The command guard therefore denies
chmod/chown, explicit timestamp changes, xattr changes and device ioctls, including
inside the task directory. Run scripts with `bash script.sh` or `python script.py`.
Shell-created files, directories and normal content operations remain supported.
Commands have a timeout (maximum one hour), a 1 MiB output limit per stream, and
descendant cleanup: on Linux a small supervisor reaps leftover child processes after the
command finishes, times out or is cancelled, or if the agent exits, including children
that start their own session. These are restrictions on the tools' child processes;
ordinary `docker exec` sessions and the orchestrator itself are not restricted by
the tool guard.

CI's installed suite invokes the real tools to verify task-specific writes,
reads outside the task, cross-task write denial, traversal and symlink denial,
Python/subprocess inheritance, metadata denial, timeout and output limits. These
checks run on the CI runner's native architecture without a model or target VM.

## Configuration and persistent state

Prepare a TOML file using the [configuration guide](configuration.md),
with model and service endpoints reachable from the container. Keep it outside
the checkout. `localhost` inside the container refers to the container itself.
Supply credentials at runtime, never as build arguments or Dockerfile environment
values. The commands below forward already-set credential environment variables.

```sh
docker volume create noca-state
docker run --rm --init --read-only --tmpfs /tmp \
  --mount type=bind,src=/absolute/path/agent.toml,dst=/config/agent.toml,readonly \
  --mount type=volume,src=noca-state,dst=/var/lib/noca \
  -e NOCA_AGENT_MODELS__DEFAULT__API_KEY \
  -e NOCA_AGENT_SERVICES__AUTH_TOKEN \
  noca-agent:dev --config /config/agent.toml run \
  --task-id example --query "Your objective and constraints" --mode sequential
```

Repeat the same mounts and environment for subsequent `status`, `respond`,
`resume`, `pause` or `stop` commands. For example, replace the final command with:

```sh
--config /config/agent.toml status --task-id example
--config /config/agent.toml respond --task-id example --request-id REQUEST_ID --decision approve
--config /config/agent.toml resume --task-id example
```

The runtime uses UID/GID **10001** and defaults `NOCA_AGENT_STATE_DIR` to
`/var/lib/noca`. A new named volume inherits that directory's ownership. Linux
bind mounts must already be writable by UID 10001; the image does not run a root
ownership-fixing entrypoint. Keep the same mount path across replacements because
saved artifact paths are absolute. Task state, artifacts, workspace files and
SQLite ownership locks persist in this directory. Removing a container preserves
the named volume; deleting the volume deletes its state. One execution owner is
allowed per state directory; concurrent status/respond/control commands use it too.

Mount configured CA certificates read-only at their configured container paths.
VM artifact transfers use the protected host relay. The host owns SSH credentials
and host-key verification; these files stay outside the agent container. See
[host VM transfers](guides/host-vm-transfer.md) for configuration and tool arguments.

## Validation

Build the image first, then run the opt-in container tests from the host:

```sh
NOCA_CONTAINER_IMAGE=noca-agent:dev \
  python -m unittest discover -s tests -p test_container.py -v
```

These checks exercise non-root/read-only execution, installed package location,
Bash terminals, Python on the system PATH, configuration redaction/errors, and durable human requests/responses across
removed and replaced containers. They need Docker but no model or target VM.

The installed regression suite can also run inside the image without putting tests
in its layers:

```sh
docker run --rm --init --read-only --tmpfs /tmp \
  -e NOCA_TEST_INSTALLED=1 \
  --mount type=bind,src="$PWD/tests",dst=/verification/tests,readonly \
  --mount type=bind,src="$PWD/examples/models",dst=/verification/examples/models,readonly \
  --entrypoint python noca-agent:dev \
  -I -B -m unittest discover -s /verification/tests -v
```

Native tests remain opt-in and require an explicitly assigned target and model
credentials. Build success alone does not qualify Windows targets, outer-CLI
sandbox launches, or crash recovery. Validate those execution paths on their
intended platforms and retain the resulting evidence with the built image digest.

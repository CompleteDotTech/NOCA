# Development, testing, and releases

Controller development commands run from `controllers/`. Use an environment separate from the Python agent and Go CLI. Source API tests use Python 3.12 and the hash-locked `requirements-test.lock`; native builds have separate runtime recipes and dependency inputs.

## Source checks

```bash
uv venv --python 3.12 .venv
uv pip sync --python .venv/bin/python --require-hashes requirements-test.lock
.venv/bin/python -m unittest discover -s tests -p 'test*.py' -v
.venv/bin/python -m unittest discover -s computer_controller/tests -p 'test*.py' -v
.venv/bin/python -m computer_controller.scripts.generate_openapi --check
.venv/bin/python scripts/check-licenses.py
```

Use `.venv/Scripts/python.exe` on Windows. macOS signing tests require OpenSSL 3 on `PATH`, for example `export PATH="$(brew --prefix openssl@3)/bin:$PATH"`. Tests include local listener and subprocess fixtures, so an execution sandbox must allow those operations.

The general suite checks controller routes, launchers, deployment, authentication, shell/file behavior, artifact staging, native-build verification, and release manifests. The computer suite checks strict contracts, bounded stores, identity, scheduling, state freshness, input cleanup, platform adapters through fakes, and execution outcomes. The OpenAPI check detects schema drift; regenerate intentionally with the same command without `--check` when changing the public contract.

To update the dependency lock after reviewing dependency changes:

```bash
uv pip compile requirements-test.txt --python-version 3.11 --universal \
  --generate-hashes --output-file requirements-test.lock
```

The resolver minimum is Python 3.11; CI executes source checks on Python 3.12. A dependency lock update is not a substitute for rebuilding and inspecting native binaries.

## Contract and module changes

`computer_controller/contracts/` owns executable request/result types. Consumers
import those models directly rather than duplicating schemas or using ad hoc
wrapper dictionaries. `contracts/protocols.py` describes boundaries for root and
state stores, scheduling, reconciliation, coordination, idempotency, adapters,
workers, clock, and cancellation. Blocking runtime methods remain synchronous
where the FastAPI thread-pool execution path expects them.

When changing a public contract, update its models, explanatory API documentation,
contract fixtures, and generated OpenAPI snapshot together. Discriminators,
defaults, bounds, enum values, nullability, omission, and required fields affect
clients. Arrays retain caller order unless explicitly marked set-like; changing
normalization can also change idempotency hashes. Schema-only generation does
not start the runtime service or establish platform capability.

Internal work carries the original absolute monotonic deadline and cancellation
identity through stages. Do not restart the deadline when entering a worker,
waiting for a lease, or dispatching native input. A schema-valid request for an
unavailable behavior must receive a typed refusal before dispatch. Add native
capabilities only when the provider, admission checks, execution path, cleanup,
and conformance checks support them.

Keep native handles and sensitive payloads out of routine diagnostics. Use
bounded error categories and execution facts instead of typed text, bearer
material, UI content, screenshot bytes, or local storage paths. The
[physical-input extension rules](../computer_controller/docs/input-controller.md#extension-rules)
cover session authority, dispatch uncertainty, and release ordering.

## Live qualification

Unit tests and simulated adapters do not establish desktop permissions, window-manager behavior, native accessibility support, display scaling, or application behavior. Use the computer-controller smoke/qualification scripts on each intended OS. Run input checks only against a disposable fixture window. Validate CA trust, bearer admission, liveness/readiness, root discovery, screenshots, input cleanup, and semantic observations.

For a configured Linux target, `python -m computer_controller.scripts.smoke_live_service` supports read-only service checks; `--desktop-input` adds fixture interaction. Supply `--token-file` and `--ca-file`. Platform guides under `computer_controller/docs/` describe native requirements.

## CI workflows

| Workflow | Role |
| --- | --- |
| `.github/workflows/ci-controllers.yml` | Source tests, license/provenance checks, and OpenAPI snapshot on Linux AMD64/ARM64, Windows, and macOS |
| `.github/workflows/build-controllers-pr.yml` | Native build validation for applicable pull requests |
| `.github/workflows/build-controllers.yml` | Reusable and manual native package builds |
| `.github/workflows/release.yml` | Release orchestration and signing/publication |

Manual builds select `all`, `linux-amd64`, `linux-arm64`, `windows`, or `macos-arm64`. Their output is an unsigned review archive. Build jobs do not receive the release signing key. Linux builds use native manylinux 2.34 containers; Windows uses the native Windows runner and patched runtime; macOS builds on a Mac. Inspect the workflow for exact runner labels, timeouts, and retained evidence.

## Native artifacts

Build scripts produce three PyInstaller executables. The computer spec is under `computer_controller/packaging/`; browser and terminal specs are under `scripts/`. Staging collects executables, launch/provision helpers, `service-transport.json`, dependency notices, and source/license evidence. Browser executables are host-provisioned; packaged controller checks exclude unused Playwright Node/V8 runtime files.

Linux recipes build pinned native dependencies and verify bundled library hashes. Windows recipes rebuild selected Python extensions and shared zlib, install startup hooks, and verify those binaries. macOS recipes build and inspect native dependencies and code signatures. Linux compiler/Python output is retained in `build/logs/linux-native-build.log`;
CI shows component progress and a bounded failure tail, and uploads `build/logs/`
even when a build fails. The Linux recipe rebuilds Fontconfig with the patched
Expat backend to retain font support without importing an unapproved libxml2
ABI; archive checks verify the rebuilt hash and reject unapproved XML libraries.
Build evidence, including logs and security inventories, is retained by CI. A version string alone is insufficient to identify a patched native library.

Local builders include `scripts/build_executables.sh`, `scripts/build_executables.bat`, the secure-runtime scripts, and `scripts/package_macos.sh`. `NOCA_BUILD_VENV` selects a prepared environment; `NOCA_SKIP_BUILD_INSTALL=1` skips installation only when the caller has prepared compatible dependencies. Ad-hoc macOS development signing is not notarization.

## Local native builds

Build on the target operating system and architecture; Linux ELF executables do
not run as macOS Mach-O binaries. Local builders enforce their native dependency
and security checks. Prepare the matching runtime inputs before expecting a
release-equivalent artifact; simply installing PyInstaller is not sufficient for
all platforms.

From `controllers/`, the Unix bundle builder recognizes `venv`, `.venv`, or an
explicit environment:

```bash
NOCA_BUILD_VENV="$PWD/.venv" ./scripts/build_executables.sh
```

The Windows bundle builder expects `venv` created by `setup.bat`:

```batch
scripts\build_executables.bat
```

Both produce browser, computer, and terminal binaries under `dist/` and run
`verify_build_security.py`. The platform-specific secure-runtime recipes used
by CI are the source of truth for patched native dependencies. See
[Windows builds](windows-build-runner.md) for that toolchain.

For a computer-only build in an activated environment:

```bash
python -m pip install -r computer_controller/requirements-build.txt
bash computer_controller/scripts/build.sh
python -m computer_controller.scripts.verify_artifact dist --smoke \
  --tls-cert-file /absolute/path/server-cert.pem \
  --tls-key-file /absolute/path/server-key.pem \
  --tls-ca-file /absolute/path/ca.pem
```

Linux builds require a compiler, pkg-config, Cairo, and GObject introspection
headers to build PyGObject, plus AT-SPI runtime bindings. See the
[computer README](../computer_controller/README.md#build). Artifact smoke checks
verify the server surface; actual desktop input/accessibility still needs live
platform qualification.

After a native Mac bundle build, package it locally:

```bash
NOCA_BUILD_VENV="$PWD/.venv" NOCA_PACKAGE_TAG=v0.0.0-dev-macos \
  ./scripts/package_macos.sh
```

The helper checks Mach-O architecture and code signatures, stages notices, and
writes `dist/noca-controllers-macos-<arch>-<tag>.tar.gz`. It does not upload or
add a trusted release manifest. Run an individual `dist/<controller>` binary with
the standalone credential environment, or use the bundle runners described in
[deployment](deployment.md#packaged-launchers). Keep the native package directory
intact. A locally built executable can be exercised independently; the Go CLI's
package installer additionally requires a trusted signed manifest.

## Archives and publication

| Target | Archive |
| --- | --- |
| Linux AMD64 | `noca-controllers-linux-x86_64-v<version>.tar.gz` |
| Linux ARM64 | `noca-controllers-linux-arm64-v<version>.tar.gz` |
| Windows AMD64 | `noca-controllers-windows-v<version>.zip` |
| macOS ARM64 | `noca-controllers-macos-arm64-v<version>.tar.gz` |

Controller-only releases use `services-v<version>`; CLI releases use `v<version>`. The release workflow builds all required targets and only signs after its required build dependencies succeed. `scripts/controller_release.py` requires exactly the four controller archives before signing. It writes one Ed25519-signed `.manifest.json` per archive and `controller-checksums.txt`.

Each native release build generates an SPDX 2.3 runtime SBOM for its archive.
It checks the packed executables against the build output and maps bundled files
to installed package records. The publish job checks each SBOM against its
signed archive and uploads the four SPDX files with `controller-sboms.json`.
The index records their SHA-256 hashes and identifies Python modules and native
files whose package owners need review. Review statically linked components
against the upstream build evidence when the embedded wheel SBOMs lack coverage.

`SERVICE_PACKAGE_SIGNING_KEY` must match the checked-in `security/service-package-signing-public.pub`. A missing or mismatched key stops publication. The CLI verifies archive identity and signed manifest before deployment. A manual CI artifact without a trusted manifest cannot be installed through the Go CLI's signed-package workflow. It can be inspected and run directly for native qualification with explicit TLS and authentication configuration.

Explicit CLI version lookup tries `services-v<version>` and falls back to `v<version>` only for HTTP 404. Latest lookup requires the platform archive and its manifest. Package availability is distinct from source OS support; the release matrix does not publish a macOS Intel controller archive.

See [package signing](service-package-signing.md) for signature fields and [deployment](deployment.md) for installation and startup.

# Linux credential storage

Linux saves NOCA credentials in an operating-system protected backend. Secret Service uses the desktop user's default login collection over the session bus. An explicitly selected `systemd` backend uses `systemd-creds` and OS-managed keys for headless processes. Locked, unavailable, denied, or unsupported backends fail without an unlock prompt or plaintext fallback.

```text
CLI / trusted host agent
          |
          v
 ncu1:<namespace>:<family>:<resource hash>:<generation>
          |                              |
          |                              +--> configuration / recovery journal
          +--> Secret Service item
          +--> systemd-creds ciphertext (explicit backend)
                           OS key remains outside NOCA's directory
```

References contain no secret or resource name. Normal metadata, lists, health responses, journals, and errors exclude secret values. `credentials read <reference> --raw` and `vm credentials <name>` explicitly reveal credentials.

## Configure

```sh
noca credentials configure --backend secret-service
noca credentials doctor
```

Create/unlock the default collection through the desktop's own controls. NOCA never invokes Secret Service unlock/prompt operations.

For an explicitly managed headless account, select `--backend systemd`. Root uses the system host key. Unprivileged use requires a systemd version and configuration supporting user credentials. `doctor` performs an actual encryption/decryption round trip and fails when unsupported. Backend selection cannot silently switch. A metadata backup alone cannot recover OS-encrypted secrets on another machine.

The default metadata root is `~/.noca`. `--root` and `NOCA_CREDENTIAL_ROOT` select an absolute root. The trusted Python host adapter uses the same root and an installed `noca` command, or the absolute `NOCA_CREDENTIAL_COMMAND` override. Do not expose the host vault or command to a sandbox.

### Headless Linux systems

On headless Linux systems without a desktop Secret Service, update systemd and TPM libraries using your distribution's package manager, then select the `systemd` credential backend:

```sh
noca credentials configure --backend systemd
noca credentials doctor
```

Run the NOCA commands without `sudo`. The host must support `systemd-creds --user`; verify readiness with `doctor` before creating a VM.

## Saved sources

- VM SSH passwords, desktop passwords, and service tokens share a referenced bundle per stable VM ID. Listing needs no unlocked backend; operations resolve only the selected VM. Renaming preserves its ID.
- Router providers accept `api_key_ref`, mutually exclusive with `api_key_env`. References resolve once per runtime snapshot. Failed reloads report unhealthy status while retaining the last verified snapshot.
- Guardrails stores stdin-supplied keys as references. Docker receives a private memory-backed file. The entrypoint reads it into the service process; secret values are absent from arguments and Docker `Config.Env`.
- Agent model/parser settings accept `api_key_ref` or `api_key_file`; services accept `auth_token_ref` or `auth_token_file`; transfer accepts `password_ref` or `password_file`. Conflicting sources fail. Linux runtime files must be owned, private regular files on tmpfs/ramfs.
- MCP accepts `authorization_ref` (complete header value), `headers_ref`, and `env_ref`. References force host execution through the existing protected relay. CLI registration supports `--authorization-ref`, `--header-ref HEADER=REFERENCE`, and `--env-ref NAME=REFERENCE`.
- OAuth caches and relay authorization databases retain their existing Fernet identity. Their key files contain `NCU1:<reference>`. Logout retires its cached key. Reference generations participate in MCP authorization binding.
- The Go host MCP client resolves references directly. Its separate OAuth cache and the shared Go relay ledger use the same protected key references; no host Python process or credential bridge is required for host MCP operations.
- Managed gateway TLS and JWT keys use references and owned runtime links. Upstream certificate-generation, registration, temporary, and backup copies stay on tmpfs. An encrypted registration snapshot restores metadata and client identity after runtime loss.

External environment sources and user-managed SSH identity files remain under their owner's control. Migration does not search arbitrary files or import external credentials. Existing non-Linux persistence and Windows agent DPAPI behavior are preserved.

## Migration and recovery

```sh
noca credentials migrate --dry-run --agent-config /absolute/path/config.toml
noca credentials migrate --agent-config /absolute/path/config.toml
noca credentials inspect --agent-config /absolute/path/config.toml
noca credentials generations
```

Pass every separately owned agent configuration explicitly. Migration handles known application fields, legacy VM files, Guardrails, MCP keys, and the owned gateway. It preserves passwords, encryption keys, and signing identity, and does not revoke remote clients.

```text
owned legacy source
       |
       +--> immutable destination + non-secret staging reference
       |                  |
       |                  v
       |             read back and compare
       |                  |
       +--> encrypted recovery copy + migration journal
                          |
                          v
                   atomic reference rewrite
                          |
                          v
                verify resolver, remove legacy source
```

Failure retains the source until verified replacement. Interrupted backend acknowledgements leave recoverable `staging` references. Migration can be retried. VM metadata edits refuse to discard un-migrated credentials. Deferred deletions remain queued across subsequent changes.

`inspect` reports local persistence evidence. `references_detected` does not prove runtime or remote migration. Encrypted recovery copies remain until explicitly retired. After updating consumers, remove an unused generation with `credentials delete <reference>`. Local references are checked; external files and remote clients still need owner verification. `--force` explicitly bypasses this check. There is no speculative automatic garbage collection.

## Runtime delivery and upgrades

```text
host vault --> resolve --> private pipe --> SSH / OpenShell stdin
                                                    |
                          +-------------------------+------------------+
                          |                                            |
                    native agent                                 Linux services
                    tmpfs token file                             token verifiers
                    TOML saves path                              systemd ciphertext
                          |                                            |
                    trusted HTTP client                    LoadCredentialEncrypted
                          +--------------- HTTPS/TLS <----- runtime TLS key
```

A native sandbox receives only its service token, without the host reference, backend configuration, OAuth keys, or vault command. Unlink removes its token file and source setting. Older agents and unsupported runtimes fail with an upgrade requirement.

Secure Linux deployment requires a signed package with `credential-contract.json` version 1, SHA-256 token verification, and runtime TLS support. It uses noninteractive sudo, encrypts TLS keys over stdin, and installs a uniquely named systemd unit with `LoadCredentialEncrypted`. Authentication files contain token hashes. Lifecycle health checks receive the bearer token privately from the host store.

The target requires systemd 250 or newer, `systemd-creds`, Bash, curl, GNU coreutils, and noninteractive sudo. Credential installation, rotation, and lifecycle checks do not require a target Python interpreter. The Go CLI validates JSON contracts and hashes tokens; Bash handles private file replacement and stdin delivery, and curl verifies HTTPS readiness using the deployment CA. Python-based agents, source launches, and desktop tools such as websockify have their own runtime requirements.

The secure launcher uses `NOCA_SECURE_CREDENTIALS=1`, `NOCA_SERVICE_CREDENTIAL_FORMAT=sha256-v1`, and `NOCA_SERVICE_*` authentication/TLS paths. Matching services must use these environment-variable names.

These requirements are enforced by the CLI installer. The controller Linux package builder includes `credential-contract.json`, and its middleware supports SHA-256 verifier files in strict mode. Older packages without that contract fail secure installation preflight. See [controller package compatibility](../controllers/docs/deployment.md#secure-linux-package-compatibility). Host credential conversion does not establish cleanup of remote installation copies or change Windows persistence.

Rotation creates a new generation, updates/verifies clients, then retires the old generation. Linux service verifiers admit both generations during transition. After all clients are updated:

```sh
noca credentials retire-service-tokens <vm> --clients-updated
```

This verifies the active token over TLS before removing previous remote verifiers. VM removal commits metadata first and retains a cleanup queue if the backend is unavailable. Gateway destruction retires keys after its service and registration are removed.

## Operational limits

Metadata uses owner-only permissions. Linux rejects linked credential files and linked parent directories. Runtime keys are removed after owned consumers stop. Running processes may retain resolved credentials in memory; locking a collection does not revoke that memory. Root access, same-user compromise, remote copies, and prior backups need their own controls. Removing a former plaintext file does not guarantee physical erasure.

See [live qualification](../live_tests/credentials/README.md) for reproducible checks and fixture boundaries.

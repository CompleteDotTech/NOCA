# Registering MCP servers

Register a server with a short capability summary. HTTP URLs use Streamable HTTP;
URLs ending in `/sse` use SSE. Stdio commands run on the selected execution host.
The CLI does not bundle provider-specific MCP servers. Run an external server
and register its endpoint or stdio command through this same interface.

```sh
noca mcp add docs --url https://docs.example.com/mcp \
  --summary 'Search documentation and read documents by identifier' \
  --header-env Authorization=DOCS_AUTH_HEADER

noca mcp add filesystem --command npx \
  --summary 'Read and search files in the configured workspace' \
  -- -y @modelcontextprotocol/server-filesystem /workspace

noca mcp list
noca mcp remove docs
noca sandbox mcp sync <target>
```

Registrations are saved in `~/.noca/mcp/servers.yaml` with `0600` permissions.
The add/list/remove commands accept `--registry <path>` for an alternate registry.
Use `mcp add --replace` to update a registration. Adding a server does not contact
it or start an executable. `list` displays name, transport and summary without
printing authentication settings.

Check a connection and fetch its tool list before starting a model task:

```sh
noca mcp check docs
noca mcp check docs --sandbox <target>
```

The CLI runs local checks directly in Go. No host installation of `noca-agent`
is required. A sandbox check uses the native agent and registry installed there,
so deploy the updated sandbox agent before using it. Checks initialize only the
selected server and return its transport and tool count. They create no task,
make no model request and call no MCP tool. `--timeout` bounds the check in seconds.
The errors distinguish authentication required (HTTP 401), access denied (403),
missing endpoints (404), other HTTP errors and timeouts. Other connection failures
use a fixed diagnostic code.
Raw upstream response bodies and credential-bearing diagnostics are suppressed.

`--header-env HEADER=ENV_VAR` and `--env-var KEY=ENV_VAR` store variable references,
not credential values. By default, credential references execute on the CLI host through the managed
MCP relay and must exist in that host process environment. Independently
provisioned sandbox credentials require `--execution-host agent`; sync never
copies host environment values.
`--cwd` names a stdio working directory on the selected execution host. Executables and their
dependencies must already be installed there; sync uploads the registry, not a
stdio program or its credentials. Authentication is supplied per server through
these references; MCP registration does not import another client's configuration
or browser login. An authenticated external MCP endpoint can manage its own
host-held credentials independently of this client.

Native sandbox images start with an empty registry. Sync writes `servers: {}`
when no servers are registered, clearing stale registrations before removing
their network permissions. Configured agent registry paths must exist, so a
missing sandbox registry requires another `noca sandbox mcp sync <target>`.

## OAuth login on the host

Sign in through the CLI using the same registry. Host login, token refresh and
logout run directly in Go. The CLI host can run macOS, Linux or Windows. Login
opens that host's default browser and listens only on loopback for the OAuth callback.
It uses the MCP SDK's discovery, authorization-code flow
with PKCE, and token refresh. No model is involved and no MCP tool is called.

```sh
noca mcp login docs
noca mcp check docs
noca mcp logout docs
```

Login enables OAuth for an existing HTTP registration and saves only public
client settings: client ID, requested scopes and callback host/port. By default it
discovers the server's authorization endpoints and registers the client dynamically
before opening the browser. Complete OAuth or SSO sign-in in that browser; the CLI
waits for the callback and saves the resulting credentials. The authorization page
is opened directly without a background fetch, so browser sessions can be used.
The CLI uses the system URL launcher. Set `BROWSER` to an executable path to
override it; shell commands and arguments in this variable are not supported.
If automatic launch fails, the CLI prints a message and continues waiting so
you can open the displayed URL manually.
If the server requires a pre-registered client, configure its client ID with
`--client-id <client-id>`. The `--scope` flag is repeatable. Use `--callback-host localhost`
when the registered redirect URI requires that hostname instead of `127.0.0.1`.
Only `localhost`, `127.0.0.1` and `::1` are accepted; the listener binds only to
loopback. Use `--callback-port` when a client
requires a fixed loopback redirect port; otherwise a free port is selected.
`--force` forgets saved credentials and requires a fresh sign-in. `--timeout`
bounds the complete login. Login, logout and local checks accept `--registry`.

OAuth can also be configured during registration using `--oauth`,
`--oauth-client-id`, `--oauth-scope`, `--oauth-callback-host` and `--oauth-callback-port`. OAuth requires
HTTPS (loopback HTTP is allowed for local development) and cannot be combined
with a configured Authorization header.

Credentials are encrypted in an `auth` directory beside the selected registry.
On POSIX, directories are `0700` and files, including the local encryption key,
are `0600`. On Windows, the encryption key is protected by current-user DPAPI;
POSIX permission bits are not used to establish Windows access control.
The key and encrypted files remain on the host; the registry contains neither.
Logout deletes this registration's cached credentials; it does not revoke tokens
at the authorization server. Changing the URL, client ID or scopes selects a
separate credential binding, so an old login is not silently reused.

The Go CLI uses its own encrypted cache under `auth/go-<binding>`. If you used
the earlier Python host relay, run `noca mcp login <name>` once to sign in
for the Go CLI. Existing Python credentials remain unchanged. CLI logout clears
only the selected Go credential binding; it does not clear the Python cache.

Checks and task execution never open a login browser. They reuse locally saved
credentials, refresh when possible, and return `mcp_auth_required` if interactive
sign-in is necessary. Synchronizing a host-authenticated registration writes a credential-free relay
route into the sandbox. Start the managed host relay to use that login from
sandbox tasks. No OAuth tokens, host environment values or browser credentials
are synchronized.

## Host MCP relay for sandbox tasks

Use a protected sandbox image with a matching agent built for this CLI. The Go
CLI owns host authentication, upstream MCP sessions, approvals and the SSH relay.
No host installation of `noca-agent` or Python is required. The sandbox agent
still provides the protected runtime and socket listener. The CLI host can run
macOS, Linux or Windows. OpenSSH and access to the managed Docker compute plane
must be available there; the protected helper
runs in the Linux agent image. The CLI verifies immutable runtime files through Docker
before starting a relay or binding a runtime identity. Older writable images are rejected
with an upgrade instruction; the sandbox cannot attest to its own protection.

```sh
# Authenticate with mcp login when the registration uses OAuth.
noca sandbox mcp sync <sandbox>
# Linking starts the managed relay automatically on macOS/Linux.
noca sandbox link <sandbox> <vm>
noca mcp check docs --sandbox <sandbox>
noca task start <sandbox> --task-id docs-demo \
  --query 'Search the docs MCP catalog and read the requested document.'
# Inspect each proposed call, approve through this host CLI, then resume.
noca task status <sandbox> --task-id docs-demo -o json
noca task respond <sandbox> --task-id docs-demo \
  --request-id <request-id> --decision approve
noca task start <sandbox> --task-id docs-demo
noca mcp audit <sandbox> --task-id docs-demo -o json
```

For MCP discovery in an unlinked sandbox, run `noca mcp relay <sandbox>`
in a separate terminal, then use `noca mcp check docs --sandbox <sandbox>`.
The foreground relay inherits that terminal's environment. Managed relays use
the service manager's environment, so shell-only `--header-env` or `--env-var`
values are not automatically available to them. Persisted OAuth login sessions
remain available to the worker running as the same host user.

`relay` uses the sandbox's recorded managed gateway/workspace SSH configuration. The
host initiates an authenticated SSH channel and opens registered upstream MCP
connections with the MCP SDK. The SDK retains OAuth discovery, refresh and session
handling. Each authenticated runtime channel gets a separate upstream session; MCP schemas,
tool-list notifications, errors, structured results and images retain their values. Sandbox
routes contain only a server name and an owner-only Unix socket path. They contain no
upstream credentials, OAuth cache or environment values, including when the host
registry contains literal `authorization`. Host relay routes need no upstream network grants in
the sandbox. Routes use the in-process SDK transport rather than a child stdio connector.

```text
CLI host (macOS / Linux / Windows)           Linux agent sandbox       Linked target
---------------------------------           -------------------       -------------
managed Docker verification -------> root-owned code / HOME
task start -> public bootstrap <----- protected agent process
            bind PID/UID + public key          | memory-only key
host approvals / encrypted ledger             |
       ^                                      | signed requests
task respond                                  v
       |                             Unix relay (kernel PID/UID)
       v                                      |
host broker <========= managed SSH ===========+
  | verify signature, nonce, scope, generation
  | verify exact method/tool/schema/arguments
  | atomically claim approved logical call
  +---- SDK + host credentials ----> MCP server
  +---- signed result / saved outcome --------> agent -> target services -> VM
```

Every relayed tool call requires a host-owned approval. The CLI displays the canonical
host proposal, compares it against sandbox state before approving, and rejects changes.
Editing the sandbox database or responding from a sandbox process cannot grant host
permission. Approval binds the sandbox instance, task, registration fingerprint, tool
schema, negotiated SDK protocol metadata and exact arguments. Arbitrary call metadata
and task execution parameters are denied; local SDK tracing is removed before signing.
Only initialization, ping and tool discovery bypass call approval. Resources, prompts,
sampling, elicitation and other unsupported methods are denied.

The agent launches in Python isolated mode with Linux dumpability disabled, core dumps
disabled and no process capabilities. Its signing key stays in memory and is never passed
to a subprocess. The host checks kernel peer PID/UID and signatures, rejects reused
nonces, and signs replies with channel, generation and sequence bindings. Root-owned code,
HOME startup files and runtime environment prevent peer code injection. This protects MCP
authorization under the sandbox's existing single UID; workload processes can still disrupt
availability or edit task data. Host administrator or compute-plane compromise is outside
this boundary.

The host stores encrypted proposals, decisions, schemas, outcomes and denial diagnostics
under the registry's private `relay-control` directory. The Go CLI reads the existing
Python approval ledger and preserves its signing key. POSIX permissions
protect the store; Windows uses a current-user DACL and DPAPI key protection. Approvals expire after four
hours. Concurrent claims dispatch at most once; a completed retry returns the saved outcome.
If execution may have occurred but no response was saved, the call becomes `unknown` and
cannot be automatically rearmed. Stopping a task revokes its scope; stopping the relay
invalidates its lease. `mcp audit` exposes this host-owned evidence.

Execution defaults to `auto`. OAuth, header/environment references and loopback URLs use
the host relay. In MCP server URLs, NOCA treats `localhost`, `LOCALHOST` and other
ASCII case variants as the same loopback hostname for placement and HTTP OAuth validation.
Relay URLs are resolved from the CLI host; use the host-reachable
endpoint (for example `127.0.0.1` for a host-local server), rather than a sandbox-only
DNS alias. `--execution-host host` explicitly selects host execution; `--execution-host
agent` keeps execution in the sandbox with independently provisioned credentials.
Literal authorization credentials always stay on the host. Public remote HTTP and public
stdio registrations keep direct agent execution. The host relay checks current
registrations when opening a session and denies removed/unknown names. Restart the relay
and re-sync when adding a new host server. Logout affects newly opened sessions; already
active sessions retain their SDK connection until closed. A second relay cannot replace
an existing live socket.

Stopping the command closes upstream sessions and removes its sandbox socket. A later
check reports `mcp_relay_unavailable`; unavailable registrations remain isolated from
healthy MCP servers and unrelated tasks. Run `relay` again to restore service. Login is
always explicit and opens the host's browser. Native sandbox checks and task processes
both load `/app/runtime.env`, so explicitly selected agent execution sees the same
independently provisioned environment in both paths.

## Sandbox sync and discovery

### Protected runtime compatibility

OpenShell 0.1.4's syscall broker reads workload memory to inspect pointer-bearing
system calls. The current agent protects its signing key with
`PR_SET_DUMPABLE=0`, which blocks that read. On this combination, the sandbox
listener can fail at Unix-socket `bind` with `PermissionError`, even when SSH
and directory ownership checks pass. The CLI reports
`mcp_relay_listener_permission_denied` for that listener error.

This combination cannot run the protected MCP relay. It requires a runtime
compatibility fix that preserves signing-key isolation and OpenShell's syscall
checks. Changing Unix file permissions or signing in again does not resolve it.

### Registry synchronization

Host registry edits do not restart background relays. A successful
`sandbox mcp sync <target>` restarts only that sandbox's managed relay, which
can interrupt its active MCP calls and VM transfers. Other sandbox workers
remain running. Restart an unlinked sandbox's foreground relay manually.

New managed sandboxes attempt registry/policy sync during creation. Existing
sandboxes need explicit `sandbox mcp sync`, including after removal. HTTP entries
grant only their configured hostname/port to the existing Python MCP client
binary policy. Ordinary hostnames are resolved on the CLI host and keep their
complete, deduplicated set of resolved IPv4 and IPv6 permissions; isolated
agent processes cannot reach Docker's DNS resolver. The `host.openshell.internal`
alias is resolved inside the sandbox, where its mapping exists. OpenShell
checks every resolved address, so all answers are retained, including
IPv4-mapped IPv6. No wildcard IP ranges are granted. Re-sync after DNS changes
to refresh these pins. Literal IP addresses do not need DNS. Stdio-only
registries are uploaded without adding network endpoints. Server names never
select an endpoint, transport or tool policy.

The native task client checks the deployed agent's `--help` output and passes the
synced registry path only when it supports `--mcp-registry`, including for existing
agent configuration files. This capability check is cached per sandbox for the
client's lifetime. Older agent packages retain the original native command arguments;
MCP connection checks require an updated agent and return an upgrade message otherwise.
Deploy an updated `noca-agent` image to use MCP discovery. Existing running tasks take configuration from their
current process; new task/resume commands load the current registry. A changed
registry can invalidate a saved continuation through its configuration fingerprint.

The native agent keeps full tool descriptions and server instructions in a local
catalog. Context contains server summaries and a local `search_tools` capability;
each search reveals at most one tool by default. Pydantic AI owns deferred loading,
schema validation and dispatch, with a custom local BM25 strategy. Discovered
tools stay available for that step and its continuations. No full catalog is sent
to a provider-native search API. The existing approval, observation and recovery
paths apply to MCP calls. Other agent runtimes keep their own discovery behavior.

The registry also supports `tool_usage` for concise instructions per tool:

```yaml
servers:
  docs:
    url: https://docs.example.com/mcp
    summary: Search documentation and read documents by identifier.
    headers_env:
      Authorization: DOCS_AUTH_HEADER
    tool_usage:
      get_document: Read a document using its identifier returned by search_documents.
```

This is useful when a server's first description paragraph omits a constraint
needed for correct execution. The default is its first paragraph, capped at 600
characters. Search uses full local descriptions and schemas, while only a
matched tool's original schema and concise usage text are exposed to the model.

## Demo server on a linked sandbox

The agent repository includes `examples/mcp_server.py`, a stdio demo that adds
integers and records each arithmetic call with a unique receipt. It also exposes
an unrelated weather tool and deliberately long descriptions to exercise local
discovery. The updated agent runtime must be installed in the sandbox first;
the demo uses its MCP SDK dependency.

From a directory containing the demo script, upload it to the agent's working
directory, register its sandbox launch command and synchronize the registry:

```sh
openshell sandbox upload <sandbox> mcp_server.py /app/workspace
noca mcp add localdemo --command python3 --cwd /app/workspace \
  --summary 'Add integers with a verifiable server receipt and provide demo weather forecasts.' \
  -- -m mcp_server --receipt /app/workspace/mcp-localdemo/receipts.jsonl
noca sandbox mcp sync <sandbox>

noca task start <sandbox> --task-id mcp-demo \
  --query 'Find localdemo add_numbers using search_tools and add 19 and 23. Preserve its server_receipt. Then use the linked VM terminal to run hostname. Report both observed results.'
noca task status <sandbox> --task-id mcp-demo
```

When status shows a tool approval request, inspect its arguments, approve the
requested call and resume:

```sh
noca task respond <sandbox> --task-id mcp-demo --request-id <id> --decision approve
noca task start <sandbox> --task-id mcp-demo
noca task result <sandbox> --task-id mcp-demo
noca task events <sandbox> --task-id mcp-demo
noca task logs <sandbox> --task-id mcp-demo
```

Repeat approval and resume if another authorized call needs approval.
The MCP observation's receipt must match the server's JSONL receipt; the terminal
observation must report the linked VM's hostname. The MCP process runs inside the
agent sandbox, while the terminal tool reaches the VM's linked terminal service.
The local catalog and executor history can additionally prove that discovery
revealed only the arithmetic tool's concise description and schema.

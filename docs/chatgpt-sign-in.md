# Sign in with ChatGPT for the standalone NOCA agent

**Implementation proposal · Linux · rootless Podman · 20 December 2026**

> This document records the original proposal and pre-implementation probes. For the current commands, tested behavior and remaining live checks, use the [Podman operator guide](chatgpt-podman.md).

Let an operator authorize an eligible ChatGPT plan once on a self-hosted machine, select a model and run a desktop task through NOCA. A host command, `noca-chatgpt`, would own sign-in, renewal and the conversion between NOCA's existing Responses requests and OpenAI's plan API. The operator would still supply a target with NOCA controllers.

Start with the signed v0.0.1 image. First test an eligible model with NOCA's actual tool schemas, required tool choice, screenshots and multi-turn history. This can run before a target exists. Add durable recovery from plan limits and lost authorization in a fork-built agent image after the protocol works. [OpenAI's open-source integration](https://developers.openai.com/siwc/token-sharing-open-source) supports this flow without a Platform API key.

## What works today

The baseline is [v0.0.1](https://github.com/NVIDIA/NOCA/tree/9f8e5467dd15b950cb00017c225e88d0e4275787) and [the fork point](https://github.com/NVIDIA/NOCA/tree/ccf20b80fa8633a611d3690a40a612aca763dc09). The changes between them in the Python source and package manifest are two branding strings. The agent lockfile and tests match. The pinned stack includes Pydantic AI 2.54.0, OpenAI Python 3.44.0 and httpx2 2.16.0.

Four probes used the release image under rootless Podman 5.4.2 with synthetic inputs, a loopback stub and in-memory transports.

| Probe | Observed result | Design consequence |
| --- | --- | --- |
| Planner through a host stub | A single forwarded TCP port and a read-only private file on tmpfs worked. Even with `stream=true` in the model config, the planner sent `stream:false`, `store:false`, two flat function definitions and `tool_choice:"required"`. It accepted a namespaced `propose_plan` response. | Set streaming on the upstream request and assemble the completed response for the installed client. Test required choice early. |
| Executor approval | A synthetic `terminal` call paused with zero controller requests. After serializing and restoring the history and approval, the executor dispatched exactly once to a mock. The next request carried the namespace, matching call ID and opaque reasoning. A namespaced `terminate` completed the step. | Keep NOCA in charge of validation, approval, execution and evidence. Exercise full container replacement separately. |
| Assessment and errors | A one-pixel image became an `input_image` item. A profile path prefix survived URL construction. A namespaced `assess` succeeded. A simulated plan-limit 429 became `model_http_429` with retries disabled. The default policy would retry it. | Bind tasks to a stable profile path. Handle plan errors before the general retry policy. |
| Configuration and resume identity | The example config with injected local URL and credential path passed offline `config --check`. The output hid the secret. Rotating the secret preserved the checkpoint fingerprint. Changing the profile in the URL changed it. | Use one opaque path per registration and the same container mount point on every run. |

These tests establish local compatibility. Browser consent, upstream tool acceptance, stream conversion and a complete live desktop task still need validation.

## Runtime boundary

```mermaid
flowchart LR
    B[Operator browser] -->|Loopback over SSH| H[Host sign-in command]
    H -->|Register and authorize| O[OpenAI OAuth]
    H --> S[(Private host profiles)]
    R[Per-run host relay] -->|Read and rotate| S
    R -->|Refresh| O
    A[Rootless NOCA container] -->|Local Responses request| R
    R -->|HTTPS and streamed Responses| M[OpenAI API]
    A -->|HTTPS and controller token| T[Target controllers]
    A --> V[(Task volume)]
```

The relay starts for each model-using invocation and exits with the child. The only model credential the container receives is a random, short-lived local bearer for that invocation. OpenAI access, ID and refresh tokens stay on the host. The relay can submit model requests for one selected profile and model. The launcher passes controller credentials directly to the agent, which owns tool execution.

NOCA sends instructions, task context, relevant tool results and images to the selected provider. The relay should keep payloads in memory and emit only bounded error codes, request IDs and timing when requested. NOCA's [task history and screenshot artifacts](../agent/docs/guides/budgets-and-audit.md#audit-traces) still persist locally. OAuth callback parameters, authorization URLs, credentials and request bodies must stay out of diagnostics and analytics.

### Proposed operator experience

On a workstation with a browser, forward one loopback port to the self-hosted machine. The helper serves a single-use start page on that port, redirects the browser to OpenAI and receives the callback over the same tunnel. The SSH client must report a failed bind before sign-in begins.

```sh
ssh -t -o ExitOnForwardFailure=yes -L 127.0.0.1:18425:127.0.0.1:18425 operator@agent-host \
  'noca-chatgpt login --profile lab --callback-port 18425'
```

On the host, the proposed workflow uses a separate config file for this mode. The `check` command with `--live` explicitly spends plan usage on synthetic input. The `agent` command forwards NOCA's argv, JSON stdout and exit status. Operator messages go to stderr.

```sh
noca-chatgpt status --profile lab
noca-chatgpt models --profile lab
noca-chatgpt check --profile lab --model "$MODEL_SLUG" --live
noca-chatgpt agent --profile lab -- config --check
noca-chatgpt agent --profile lab -- run --task-id desktop-1 --mode sequential \
  --query "Read the title of the active window."
noca-chatgpt agent --profile lab -- status --task-id desktop-1
```

Set `MODEL_SLUG` from the catalog. Use the same slug in `~/.config/noca-agent/chatgpt.toml`. The helper supplies the model URL and local credential-file path before NOCA validates the config. This example sets a small pilot budget and uses a private target CA.

```toml
[models.default]
api = "responses"
model = "<selected catalog slug>"

[services]
base_host = "desktop.example"
ca_file = "/config/service-ca.pem"

[limits]
max_model_requests = 12
model_retries = 0
```

The first version uses one model for all roles. Validate the final configuration before launch and reject conflicting endpoints, keys, role overrides or unsupported sampling settings. Supply the controller token separately via `NOCA_AGENT_SERVICES__AUTH_TOKEN` and mount the CA read-only. An interactive task may require `respond` and `resume` with the same task ID and profile. Inspect task status even after a zero CLI exit. [Agent commands and role fallback](../agent/docs/configuration.md)

## Host implementation

### 1. Account and consent

Add a small Go executable under `cmd/noca-chatgpt/` and testable code under `internal/chatgpt/`. Build it separately with `go build ./cmd/noca-chatgpt`. The standalone image runs [the Python CLI](../agent/src/noca_agent/cli.py). Its MCP login authenticates tool servers. [The Go login stub](../cmd/login.go) and [managed router translator](../internal/router/translator_openai.go) supply no ChatGPT session lifecycle.

- **Registration.** Create a persistent opaque host identifier before login, for example `urn:uuid:` plus a random UUIDv4. Keep it across containers, sign-outs and profile switches. Use a stable application name and `client_id=dynamic_agent_client` for the first registration. Store the returned issued client ID as pending before exchanging the code. Reuse the issued ID on subsequent attempts for that registration. [Host identity](https://developers.openai.com/siwc/token-sharing-open-source)
- **Authorization.** Bind only `127.0.0.1` before presenting “Continue with ChatGPT”. Use the exact `http://127.0.0.1:<port>/auth/callback` URI throughout the attempt. Generate fresh state, nonce and S256 PKCE values. Request `openid profile email offline_access resource.invoke chatgpt.tokens.use.direct` and resource `https://api.openai.com/v1`. Use a bounded, single-use listener. Check state on success and denial. Reject duplicate parameters, wrong paths, mismatched client IDs and replay. [Sign-in protocol](https://developers.openai.com/siwc/token-sharing-open-source/sign-in)
- **Verification.** Use the published [OpenID discovery document](https://auth.openai.com/.well-known/openid-configuration), pin the expected issuer and restrict destinations to OpenAI. Exchange the code using the issued ID and PKCE verifier. Use `golang.org/x/oauth2` with public-client form authentication and a maintained OIDC verifier such as `go-oidc/v3`. Verify signature, issuer, audience, expiry, nonce and returning subject before committing a profile. Check the actual granted scopes. A sign-in missing plan permission gets a disabled status and an explicit re-consent action.
- **Profiles.** Give each verified issuer, subject and issued-client combination a stable, opaque local ID. Keep separate registrations even for identical emails. Select by a unique local label. On first enablement explain that eligible requests consume the ChatGPT plan. Show the selected profile and [Manage usage](https://chatgpt.com/settings/usage) in status, model selection and limit errors. [Usage guidance](https://developers.openai.com/siwc/ui-ux-guidelines)

### 2. Storage and renewal

Use a private host directory such as `~/.config/noca-agent/chatgpt/` (0700), outside all Podman mounts. Reuse [`credentials.NewLock`, `ReadPrivate` and `WritePrivate`](../internal/credentials/files.go) for ownership checks, 0600 files and atomic replacement. Store one versioned record per registration plus a separate host ID. Keep tokens, grant, expiration, earliest refresh time and generation together. Serialize first creation, refresh and logout across processes. Protect aliases against path traversal and accidental reassignment.

Before each request, check the selected grant and expiry. On renewal, lock the profile, reread it, reuse a newer valid generation if available, then exchange at most once using the latest refresh token and resource. Honor the server's refresh window. Persist the replacement set atomically before publishing it. A crash or ambiguous exchange that loses a rotated token requires reauthorization. Prevent stale writers from restoring a signed-out session. Never hold the file lock throughout inference. [Token reference](https://developers.openai.com/siwc/token-sharing-open-source/token-reference)

On `noca-chatgpt logout --profile lab`, stop new use, attempt refresh-token revocation with bounded backoff and clear the local tokens. Report unconfirmed remote revocation. Retain the host and verified registration mapping for later sign-in. [Accounts and sessions](https://developers.openai.com/siwc/token-sharing-open-source/profiles-and-sessions)

### 3. Podman launch and isolation

Implement `internal/chatgpt/launch.go` and `relay.go` with a foreground child and per-invocation cleanup. The existing [container entry point](../agent/Dockerfile) uses UID/GID 10001 and state at `/var/lib/noca`.

1. On `run` and `resume`, resolve and validate the profile and selected model before any target action. Start a listener on `127.0.0.1:0`. Keep its socket open. Map container port 18427 to the allocated host port with `--network=pasta:-T,18427:<host-port>`. This permits concurrent launches with a stable in-container URL. [Podman 5.4.2 networking](https://docs.podman.io/en/v5.4.2/markdown/podman-run.1.html#network-mode-net)
2. Pass `NOCA_AGENT_MODELS__DEFAULT__BASE_URL=http://127.0.0.1:18427/p/<opaque-profile-id>/v1`. Set `NOCA_AGENT_MODELS__DEFAULT__API_KEY_FILE=/run/noca-model-key`. Mount a fresh, owner-only, single-line local bearer file without a trailing newline from tmpfs at that path, read-only. [Credential resolution](../agent/src/noca_agent/credentials.py) checks the filesystem, owner, file type and permissions. Explicitly exclude inherited model keys, proxy variables and conflicting config flags.
3. Pin the verified digest and retain `--pull=never --rm --init --read-only --cap-drop=all --security-opt=no-new-privileges`, `--userns=keep-id:uid=10001,gid=10001 --user 10001:10001`, writable tmpfs for `/tmp` and the named state volume. Use `--http-proxy=false` for the proposed default. Bind `chatgpt.toml` read-only and set `NOCA_AGENT_CONFIG=/config/agent.toml` to its container path. Forward cancellation, close in-flight requests, reap the child and unlink temporary files on every exit.
4. Accept only the exact authenticated `POST /p/<profile-id>/v1/responses` and configured model. Reject alternate paths, query strings, redirects, unknown tools and client-specified destinations. Create fresh upstream headers. A process in the container can read the temporary bearer, so enforce a per-launch request ceiling and invalidate it on exit. Bind the destination, profile and budget on the host.
5. For offline `config --check`, supply the same resolved paths with a throwaway local credential and leave the relay stopped. Keep `list`, `status`, `events`, `respond`, `pause`, `stop` and Lite independent of OpenAI availability. Controller operations still use their own credentials. [CLI dispatch](../agent/src/noca_agent/cli.py)

The [checkpoint fingerprint](../agent/src/noca_agent/orchestrator.py) includes the base URL, credential path, model and protocol. The opaque profile path prevents resuming under a different registration. Keep paths stable while rotating both the short-lived local bearer and upstream tokens. Re-check this property with separate container processes and a changed account.

### 4. Request and stream conversion

Implement `internal/chatgpt/responses.go` and `stream.go` next to the relay. Use a fixed HTTPS origin. Fetch `GET /v1/models` with the selected grant, filter `models[]` to visible entries in server order, present display names and send the chosen slug. Re-fetch on account change. Verify required functions and image input with synthetic data before claiming compatibility. [Model discovery and inference](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference)

| Input from NOCA | Conversion or check |
| --- | --- |
| Buffered `POST .../v1/responses` | Send `POST https://api.openai.com/v1/responses` with the profile access token, `store:false` and `stream:true`. Preserve local history as an input array. Reject provider-side continuation and conversation handles. |
| Instructions and evidence | Keep instructions and developer messages in order. Convert explicit system messages to developer messages. Preserve inline image content, function outputs, item and call IDs, and opaque reasoning items during replay. |
| Flat function definitions | Wrap definitions in a `namespace` named `noca`. Preserve names, schemas, descriptions, strictness and required choice. Check returned namespaces and dispatch names. Exercise `propose_plan`, `clarify`, `assess`, profile tools, `ask_user` and `terminate`. Treat `additional_tools` as a second documented representation to test if grouping fails. |
| Local discovery and desktop controls | Keep NOCA's controller calls and approvals local. Test deferred skills and [local MCP discovery](../agent/tests/test_mcp.py) separately. Reject provider-hosted computer use, MCP and tool search. Disable unverified extensions in the pilot. |
| Sampling and limits | Validate an explicit request-field allowlist against the preview. Reject unsupported settings such as `temperature` or `max_output_tokens` before launching. Check the observed `reasoning.context="all_turns"`, encrypted content and parallel tool choices against the selected model. Preserve request and step budgets. |
| Server-sent events | Consume through `response.completed` with completed status and a valid response object. Return that object once as JSON to [`configured_model`](../agent/src/noca_agent/executor.py). Preserve usage and all output items. Discard partial tools on failure, incomplete status, invalid framing, early EOF, timeout or cancellation. |

Use the [preview contract](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations) and [function namespace schema](https://developers.openai.com/api/docs/guides/function-calling#defining-namespaces) as the compatibility checklist. Start with the [router's size limits](../internal/router/proxy.go) of 25 MiB per request and 50 MiB per decoded stream. Count framing and keepalives, bound individual events and test streams larger than a default line scanner accepts. Propagate cancellation upstream. The local client receives its first byte only after completion, so keep the upstream deadline below the agent's configured read timeout and test a slow response.

## Failure handling and durable recovery

The relay should return safe error metadata, including the observed HTTP status if available, exact recognized error code, parameter and request ID. Parse both pre-stream rejections and failures inside HTTP 200 streams. Treat free-form error details as sensitive. Use one upstream inference attempt per local request. Never switch billing sources automatically. [OpenAI recovery rules](https://developers.openai.com/siwc/token-sharing-open-source/errors-and-recovery)

| Condition | Behavior |
| --- | --- |
| Consent denied, missing plan permission, confirmed revocation or terminal refresh error | Stop model use. Offer consent or reauthorization for the original profile. Preserve a working profile when a different pending login fails. |
| `subscription_sharing_usage_limit_exceeded` | Block further inference for this invocation, surface the usage link and await explicit recovery. A limit can be specific to this app. |
| Unsupported capability, route, user or policy restriction | Identify the rejected field or permission and stop until corrected. |
| Temporary unavailability or transport error | Keep the credentials. Bound retries by time and remaining request budget. A bare 401 alone cannot establish revocation. |
| Interrupted stream or malformed terminal response | Suppress partial calls and account for the failed attempt. Reconcile any earlier controller operations before continuing. |

**Signed-image pilot.** Disable automatic model retries, bound the task and stop forwarding new requests after a terminal error. Report the precise reason on stderr. The [planner](../agent/src/noca_agent/planner.py) can end a task on a model failure, and the [orchestrator](../agent/src/noca_agent/orchestrator.py) can replan after an executor failure. Once the agent records `failed`, recovery requires a new task and review of prior effects.

**Fork-built agent.** Add opt-in plan error handling for recoverable interruptions. Keep the conversion and OAuth work in the host helper.

- In [`config.py`](../agent/src/noca_agent/config.py), add an explicit relay mode for the fork build and validate the Responses settings. Omit its default from legacy fingerprints in `Orchestrator._configuration`. Bind opt-in jobs to their mode and opaque profile. Detect a changed account or target before consuming any pending approvals.
- In [`audit.py`](../agent/src/noca_agent/audit.py), classify relay errors before `ModelRetryPolicy.delay` retries 401 or 429. Let `_RetryModel` own bounded transient retries and charge each one through the existing reservation hooks. Keep provider diagnostics out of task history.
- In `planner._propose`, `executor.execute_step`, nested `inspect_image` and compaction, carry a typed reason through the generic exception handlers. Cover planning, execution, vision, summarization and assessment. Avoid truncation retries for authorization failures.
- In `Orchestrator`, stop scheduling work, settle siblings and outstanding operations, save histories and target state, then checkpoint as `paused` with a machine-readable reason. Preserve pending approvals and completed observations. Use existing reconciliation for uncertain effects. Resume only after preflight and target checks. Exercise a control arriving during that transition.
- Build a distinct fork image, publish its provenance with the fork's own digest and signing identity when released, and check the installed wheel. Keep the original signed digest available for the pilot. [Image verification](signed-agent.md)

## Delivery and acceptance

Estimates assume one engineer familiar with Go and Python. Access to a consenting test account and a disposable controller target affects calendar time. The first three work items deliver the signed-image pilot in **5–8 engineering days**. The full scope is **8–13 days**, subject to the live compatibility result.

| Work item | Effort | Acceptance gate |
| --- | --- | --- |
| 1. Minimal sign-in and live compatibility probe | 1–2 days | From a browser over the SSH tunnel, authorize plan use, list models, run one required planning tool and a second turn with its result, then assess a synthetic image. Confirm complete streams. Stop here if the account or model rejects a required feature. |
| 2. Profile lifecycle and local relay | 2–3 days | Cover new and returning registrations, denial, same-email workspaces, wrong state/nonce/audience, stale callbacks, logout during renewal, concurrent refresh, interrupted writes and sign-out. Verify the host ID survives restart. |
| 3. Translation and rootless launcher | 2–3 days | Use mock OAuth, model and controller services to run, approve, replace the container and resume. Verify one controller dispatch, usage totals and a final assessment. Reject malformed streams and mismatched profiles. Repeat on a disposable target with a live model. |
| 4. Durable interruption and resume | 2–3 days | Inject plan limits before and during streaming in each phase. Verify pause without replan, stale-target checks, no duplicated effect after reauthorization and correct budget accounting. Exercise legacy Chat, Responses, local and Lite flows. |
| 5. Packaging, documentation and rollback | 1–2 days | Build the helper and fork image, run the regression suites, check redaction and document login, model selection, usage limits and recovery. Demonstrate choosing the original launcher for existing tasks. |

### Test and release checklist

- Add Go table tests with local HTTP fixtures and a controllable clock. Cover large, split and truncated events, incorrect namespace, wrong credentials, expired grants, plan-limit events after partial calls and cancellation. Verify the relay forwards only the selected profile and model. Use synthetic canaries to inspect logs, argv, Podman metadata, task DB and artifacts for leaked secrets.
- Extend [executor tests](../agent/tests/test_executor.py), [model settings tests](../agent/tests/test_model_capabilities.py), [control and fingerprint tests](../agent/tests/test_controls.py), [audit tests](../agent/tests/test_substeps_audit.py) and [effect recovery tests](../agent/tests/test_effect_recovery.py). Include simultaneous steps and old checkpoints. Add an opt-in Podman test alongside the [Docker-based coverage](../agent/tests/test_container.py).
- Run the [Go checks](../.github/workflows/ci.yml) and [agent checks](../.github/workflows/ci-agent.yml) on the affected components. Refresh Go module locks, dependency inventories and license texts for added libraries. Use mock services for routine CI. Keep real consent and plan usage in a separate operator-run check.
- Prove the live desktop path with a disposable X11 desktop, a known window title, trusted TLS and a valid controller token. Verify the reported title and evidence. Test a reversible approved action separately. Agent-local shell tests require [Landlock support](../agent/docs/container.md#agent-local-tools-and-task-write-permissions). They are independent of the sign-in probe.
- Roll back by stopping the helper, revoking the profile if retiring the integration and choosing the previous launcher and its matching config. Keep task data intact. Resume a paused job using the image and profile that created it. Managed OpenShell routing, Codex harness sign-in and controller provisioning are separate projects.

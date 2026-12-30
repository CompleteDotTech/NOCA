# Configuration

This page covers the `noca-agent` commands and settings. MCP settings are in
[MCP servers](guides/mcp.md). For a first run, see the
[quickstart](../README.md#quickstart).

## Commands

Global options come before the command:

```sh
noca-agent [--config PATH] [--state-dir PATH] [--mcp-registry PATH] <command> ...
```

| Command | Purpose |
|---|---|
| `config` | Show the resolved configuration with secrets redacted. Add `--check` to also verify that model and service settings are complete and the state directory is usable. Offline; creates nothing. |
| `config --model-settings` | Show configured model roles, upstream IDs, explicit compatibility settings and effective behavior. The managed CLI uses `--model-profiles` with this option to preview the current routes without changing the file. |
| `run --task-id ID --query TEXT --mode sequential\|parallel [--approve-tools]` | Create and run a task. A query and a mode are required; there is no default objective. Without `--approve-tools`, actions that could change the target pause for your approval. With it, tool execution is pre-approved for the whole task (the choice is saved, so `resume` keeps it), except file transfers that overwrite an existing destination. |
| `list` | List saved tasks without running anything. |
| `status`, `result --task-id ID` | Show a task's progress or final result. |
| `events --task-id ID [--after N] [--limit N]` | Page through the event log. `--after` is an exclusive sequence number; `--limit` is 1–1000. |
| `pause`, `stop`, `resume --task-id ID` | Control a task. See [Architecture](architecture.md#commands). |
| `respond --task-id ID --request-id ID (--answer TEXT \| --decision approve\|deny)` | Answer a question or approve or deny an action. Give exactly one of answer or decision. |
| `replan --task-id ID --message TEXT` | Give a task new instructions. |
| `lite-*` | Model-free direct requests. See [Lite mode](guides/lite.md). |
| `mcp-check`, `mcp-login`, `mcp-logout` | Test and sign in to MCP servers. See [MCP servers](guides/mcp.md). |
| `mcp-relay`, `mcp-control`, `secure-launch` | Host relay and sandbox plumbing that the NOCA CLI runs for you. You normally do not call these. See [MCP servers](guides/mcp.md#linked-sandboxes-and-host-credentials). |

Task and server IDs are 1–128 ASCII letters, digits, dots, underscores or hyphens,
starting with a letter or digit. Unknown or abbreviated flags are errors.

### Output and exit codes

Every command except `--help`, `mcp-relay` and `mcp-login` prints a single JSON object
to stdout (`mcp-login` prints progress lines first, then the result):

```json
{"command": "status", "task_id": "demo", "ok": true, "data": {"...": "..."}}
```

On failure `ok` is `false` and `error` holds `code`, `message` and `retryable`.
Diagnostics also go to stderr. Exit code `0` means the command worked, not that the
task succeeded: read the task's `status`.

| Exit code | Meaning |
|---|---|
| `0` | The command worked. |
| `2` | Argument or configuration errors, and Lite input errors. |
| `4` | Task and store errors, and Lite storage errors. |
| `5` | MCP, relay and Lite target-service failures. |
| `130` | Interrupted with Ctrl-C. |

## Where settings come from

From lowest to highest priority:

1. Built-in defaults
2. The TOML file selected with `--config` (or `NOCA_AGENT_CONFIG`)
3. Environment variables
4. Command-line path options

Notes:

- There is no automatic file search. Files are not merged: only the selected one is read.
- Relative paths in the TOML file resolve against the file's directory. Paths from the
  environment or command line resolve against the current directory.
- Environment variables start with `NOCA_AGENT_`, and a double underscore separates
  nested names. For example `NOCA_AGENT_MODELS__DEFAULT__MODEL`,
  `NOCA_AGENT_SERVICES__CA_FILE`, `NOCA_AGENT_LIMITS__MAX_MODEL_REQUESTS`.
  `NOCA_AGENT_STATE_DIR` sets the state directory.
- Unknown settings are errors, which catches typos. Environment variables without the
  `NOCA_AGENT_` prefix are ignored, but an unrecognized `NOCA_AGENT_` variable is an error.
- `--help` works even when the configuration is missing or broken.

## Example

```toml
# Paths are relative to this file. Choose persistent storage for real use.
state_dir = "./agent-state"

[models.default]
model = "your-model-or-router-alias"
base_url = "https://your-model-endpoint.example/v1"
# api = "responses"          # default is "chat"
# stream = true              # optional for the chat API, off by default
# max_output_tokens = 8192
# context_window = 200000
# temperature = 0.2
# reasoning_effort = "medium"
# ca_file = "/path/to/model-ca.pem"
# Set NOCA_AGENT_MODELS__DEFAULT__API_KEY in the environment if required.

# Optional dedicated models for individual roles:
# [models.browser_use]
# model = "your-browser-model"
# base_url = "https://your-browser-model-endpoint.example/v1"

[services]
# Supply the host at launch with NOCA_AGENT_SERVICES__BASE_HOST, or set it here.
# base_host = "target.example"
computer_use_port = 8000
browser_port = 8001
terminal_use_port = 8002
# ca_file = "/path/to/service-ca.pem"
# auth_header = "Authorization"
# Set NOCA_AGENT_SERVICES__AUTH_TOKEN in the environment if required.

[parser]
enabled = false

[limits]
max_steps = 400
max_substeps = 400
concurrency = 4
request_timeout_seconds = 60
# max_model_requests = 400
# tool_retries = 3
# model_retries = 4
# model_retry_seconds = 120
# context_compaction_fraction = 0.7
```

## Models

Each role can have its own model: `planner`, `computer_use`, `browser_use`,
`terminal_use` and `vision`. `models.default` is a shared fallback for any role you
do not configure. It can be left out if every role has an entry.

- An explicit role entry is complete on its own. It needs `model` and `base_url`, and
  it does not borrow another role's endpoint or credentials.
- Optional settings: `profile_model` (a `provider:model` identity, used when `model` is a
  routing alias so the agent can look up the model's capabilities), `api_key`, `ca_file`, `max_output_tokens`, `context_window`,
  `temperature`, `reasoning_effort` and `api` (`chat` or `responses`). Anything you
  leave unset is omitted from requests, so the provider's defaults apply. If you set
  both token limits, `context_window` must be larger than `max_output_tokens`.
  `context_window` is local information used by [context compaction](guides/context-compaction.md);
  it is never sent to the provider.
- Set `stream = true` on a model entry if your gateway times out while waiting for
  long chat responses. The agent assembles the complete response before processing
  it. The agent stops a chat stream if the decoded response exceeds 50 MiB,
  including event framing. This setting defaults to `false` and has no effect
  with `api = "responses"`.
- **Resuming and downgrading.** Keep the same streaming setting when resuming a
  chat task. Before downgrading to an agent that predates streaming, finish active
  streaming tasks or keep a compatible agent and their original configuration
  available for recovery. Older agents reject the `stream` key. Removing it lets
  them read the configuration but cannot restore a streaming chat checkpoint.
- Authentication is optional for endpoints that accept anonymous requests.
- **Tool schema compatibility.** The agent starts with the SDK's native schemas
  and applies the model-specific adjustments below. If an endpoint cannot handle tagged unions, set
  `schema_compatibility = "tagged_unions"` on that model's entry (for example
  `models.computer_use`). It rewrites unions that carry distinct string tags from `oneOf`
  to `anyOf`, and lone `const` values to single-value `enum`, keeping array bounds and
  local validation. Changing this setting changes the execution configuration, so it
  applies to new tasks, not continuations of existing ones.

### Open-weight models

The [recommended model configurations](../examples/models/) show the settings
for each covered release. These files are optional. Managed deployments already
select the defaults below. Use `noca sandbox config view <sandbox>` to see
the effective settings. The [managed CLI](../examples/models/README.md#use-the-managed-cli)
can save overrides per sandbox. It owns the `sandbox_model_overrides` table in the
sandbox TOML. Only matching upstream profiles use the saved settings, and explicit
agent environment values take precedence.

Select a model as usual. For each role, the native agent checks `profile_model`
when available and otherwise uses `model`. It matches the complete release name
after the last slash, ignoring capitalization. For example, `GLM-5.3-Flash`,
`zai-org/GLM-5.3-Flash` and `team/models/glm-5.3-flash` get the same defaults.
The agent keeps the routing alias and makes no discovery request. A custom
alias such as `team/assistant` needs a recognizable upstream profile for
automatic matching. GPT, Opus, Sonnet, Gemini and Qwen3.8 keep their existing defaults.

For recognized variants of Nemotron 3.5 Super VL, Gemma 4 31B IT, Qwen3.6 35B
A3B, Qwen4 35B A3B, GLM 5.3 Flash, Kimi K3.1 Pro and
DeepSeek V4.1 Flash 1214, the planner advertises required step fields and
available skills. Inkling 2 Mini uses the same planner schema and keeps its
existing desktop tools and coordinate units.

- Nemotron 3.5 Super VL, Gemma 4 31B IT, Qwen3.5 35B A3B, Qwen3.6 35B A3B
  and Qwen3.6 27B use a 0–1000 grid for screenshot targets and zoom.
  The agent converts targets with the referenced screenshot's dimensions.
  Desktop coordinates and accessibility references retain their original units.
- For Qwen3.6 35B A3B and 27B, the planner is asked to keep simple desktop
  actions and their immediate verification in the same step. The computer
  executor is prompted to check a fresh screenshot before retrying a change. The 27B model
  keeps the standard planner and action schemas on its first request.
- Nemotron disables parallel calls. Chat uses automatic tool choice on NVIDIA
  Inference Hub and for its full `nvidia/nvidia/nemotron-3.5-super-vl` ID
  behind the managed router.
- Qwen3.6 35B A3B and Qwen4 35B A3B advertise one action object with an `action` selector.
  Kimi, DeepSeek and GLM omit unsupported regular expressions in tool schemas.

Other releases in the Qwen3 and Qwen4 (except Qwen3.8), DeepSeek, Kimi, GLM,
Gemma and Nemotron families keep their original first request. For example,
`GLM-5.3-FlashX` gets family recovery only. Across these families, the agent
can decode a JSON array or object sent as a string when the tool field
requires a container. Text fields and MCP arguments stay unchanged.

For Qwen, DeepSeek, Kimi and GLM, if the provider explicitly rejects regular
expressions in a tool schema, the agent can retry without those expressions.
Qwen can also switch to a simpler action schema after a provider rejects the
action union or during an existing correction turn for malformed actions.
The agent switches schemas at most once per planning call or execution step.
Retries use the existing request and retry limits. Local validation and
approvals still apply.

#### Compatibility settings

Leave a setting out to follow the selected model's defaults. Explicit values
override automatic matching for that role. Use a new task when changing settings.

| Setting | Behavior |
| --- | --- |
| `coordinate_scale` | Use `"pixels"` for screenshot pixels or an integer from 1 to 1000000 for the grid maximum. Use 1 for fractional coordinates. |
| `flat_actions` | `true` advertises a single action object with an `action` selector. `false` keeps the action union and disables automatic flattening. |
| `omit_tool_patterns` | `true` removes regexes from advertised schemas. `false` keeps them even after a rejection. Local validation still applies. |
| `constrained_planner_schema` | `true` advertises required fields for new steps and limits skill choices to available skills. |
| `repair_json_arguments` | `true` decodes JSON strings where a tool expects an array or object. Text fields and MCP arguments are unchanged. |
| `parallel_tool_calls` | `false` asks the provider to disable parallel tool calls. This is independent of task concurrency. |
| `force_tool_calls` | `false` allows automatic tool choice. `true` lets the agent require tool calls when supported by the endpoint. |

For example, the [Qwen4 configuration](../examples/models/qwen4-35b-a3b.toml)
leaves `omit_tool_patterns` unset so the agent can retry if the server rejects
regexes. The [Nemotron configuration](../examples/models/nemotron-3.5-super-vl.toml)
leaves `force_tool_calls` unset so the endpoint determines the default.

Finish active tasks before switching coordinate units or upgrading a pixel-based
task to a model that now uses a grid. The agent rejects incompatible checkpoints
so a previously approved click cannot move to a different location.

## Services

The agent controls the target through three HTTPS services.

- Set `base_host` (no scheme, port or path; put IPv6 addresses in brackets) and the
  agent builds HTTPS URLs for the computer, browser and terminal services using
  ports 8000, 8001 and 8002. Change the ports with `computer_use_port`,
  `browser_port` and `terminal_use_port`.
- To use separate hosts, schemes or proxy paths, give a service its full URL, such as
  `browser_url`. A full URL takes precedence over `base_host` and the port for that service.
- Set `ca_file` to trust the CA that signed the services' certificates. Certificate
  verification is always on.
- `auth_header` (default `Authorization`) and a bearer token authenticate requests to
  the services.

The agent does not discover or provision targets. Use the [NOCA CLI](../../docs/cli/README.md)
to set up a VM and its services.

## File transfers and skills

Transfers between the sandbox and the linked VM go through the host relay. The host owns
the SSH credentials and verifies host keys, so the agent's `[transfer]` table holds only the
relay socket path:

```toml
[transfer]
relay_socket = "/sandbox/.noca/mcp/relay/socket"
```

`NOCA_AGENT_TRANSFER__RELAY_SOCKET` sets the same path. The older `host`, `username`,
`port`, `identity_file` and `password` settings are no longer accepted. See
[Host VM transfers](guides/host-vm-transfer.md).

`[skills] enabled` (default `true`) lets executors see and load the skill catalog. See
[Skills](architecture.md#skills).

## Parser

An optional parser can help locate interface elements in screenshots. It is disabled by
default. When you enable it (`enabled = true`), set its `base_url`. Optional settings are
`model`, `api_key`, `ca_file` and `timeout_seconds` (default 30).

## Limits and storage

| Setting | Default | Meaning |
|---|---|---|
| `max_steps` | 400 | Plan-step attempts across a task's plans. |
| `max_substeps` | 400 | Model predictions per executor. |
| `max_model_requests` | none | Cap on all model requests in the task. |
| `concurrency` | 4 | Steps that may run at once in parallel mode. |
| `request_timeout_seconds` | 60 | Timeout for one HTTP request to a service or a model endpoint. |
| `tool_retries`, `model_retries`, `model_retry_seconds` | 3, 4, 120 | Retry behavior. |
| `context_compaction_fraction`, `context_compaction_tokens` | off | Context compaction. |

These are explained in [Budgets, retries and audit](guides/budgets-and-audit.md) and
[Context compaction](guides/context-compaction.md). Limits bound requests, not tokens, cost
or wall-clock time.

`state_dir` defaults to `~/.noca-agent`. In a sandbox or container, mount a
persistent volume there so tasks survive restarts.

## Secrets

API keys and tokens are secret values. They are redacted in `config` output and in
validation errors. URLs cannot contain credentials, query strings or fragments; use the
credential fields instead. CA paths must point to existing regular files.

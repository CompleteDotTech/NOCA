# Budgets, retries and audit traces

This page covers three things you can control or inspect when the agent runs:

1. **Limits** on how much work a task may attempt.
2. **Retries** when a model provider or a tool fails.
3. **Audit traces** that show every model and tool exchange.

## Limits

All limits live in the `[limits]` table of the agent configuration.

| Setting | Default | What it limits |
|---|---|---|
| `max_steps` | 400 | Plan steps the task may attempt. |
| `max_substeps` | 400 | Model predictions **per executor** (see below). |
| `max_model_requests` | none | Total model requests across the whole task: planner, executor, vision, assessment and compaction summaries. |

```toml
[limits]
max_steps = 100
max_substeps = 30        # shorter runs
max_model_requests = 500 # optional; omit for no global cap
```

You can also set `max_substeps` with the environment variable
`NOCA_AGENT_LIMITS__MAX_SUBSTEPS`.

### What a substep is

A substep is one attempted executor model prediction. This is not the same as a click
or a tool execution:

- A prediction that asks for several tools counts as one substep.
- Final answers, clarification requests and retries after invalid output count too.
- A prediction whose provider attempts all fail still uses one substep. Transient
  failures retried within that prediction are charged to the global request
  allowance, not as extra substeps.
- Running a tool that was already approved, after a resume, does not use a new
  prediction.
- Vision, planning and assessment calls are tracked separately. Every request is
  counted, and the `max_model_requests` cap is enforced only when you set it.

If you compare runs, count prediction attempts, successful responses and actions
separately.

### Running several executors at once

Each concurrent executor has its own `max_substeps` allowance; the remaining budget
is not split between them. With `max_model_requests` set, one request is kept in
reserve for planning and completion. Without it, scheduling is not limited by
remaining requests.

A cap prevents overspending but cannot promise that every branch finishes. When an
executor runs out, its step ends with `substep_budget_exhausted` and normal failure
handling applies. The agent never reports success because a budget ran out.

### Limits and resume

Counts carry across pauses, approvals and restarts. The task remembers the limits it
started with:

- Raising a limit in configuration does not give a running task more allowance.
- Lowering a limit applies the stricter value.
- An uncapped task may adopt a `max_model_requests` cap when resumed. A lower cap is
  checked against everything already used.
- If the process crashes after a request is reserved but before it is sent, the
  request may still be counted.

## Retries and recovery

### Model providers

Transient provider failures are retried within the same logical request, for the
planner, assessor, executor, vision and compaction calls. Retried failures are:

- HTTP 408, 409, 425, 429, 500, 502, 503, 504 and 529
- connection errors and timeouts
- HTTP 401 during the first two retry attempts, with a delay of at least 15 seconds
- responses with `finish_reason = "content_filter"`, up to two immediate retries

All of these share one retry limit and time window per logical request.
The agent skips retries when the NOCA router marks a 502 response with
`X-NOCA-Router-Error: response_too_large`. The provider's response exceeded
the router's 50 MiB limit for buffered responses.

| Setting | Default | Meaning |
|---|---|---|
| `model_retries` | 4 | Retries after the first attempt. `0` disables retries. |
| `model_retry_seconds` | 120 | A retry may start only within this many seconds of the first attempt. |

For errors, backoff is exponential with jitter, honors a numeric `Retry-After`
header within that window, and stops when the task is cancelled. Each retry needs
a request from the task budget. The provider SDK's own retries are off.

Errors produce a `model_error` event before `model_retry`. For a filtered response,
`model_retry` records the discarded response's usage. Step totals already include
those tokens, even if the next attempt fails or the request budget runs out.

### Output token limits

If the output limit cuts off a tool call or leaves the executor without an answer,
the executor can continue the same step up to twice. It drops the incomplete
exchange and asks for a shorter response. A truncated plan gets a brevity reminder.
For `max` or `xhigh` reasoning effort the planner also tries lower effort levels.
These recovery calls are separate from provider retries and use the task's request budget.

### Plan corrections

The planner asks for a correction when the raw JSON repeats a key in the
same object (for example, two `steps` fields) or two keys such as `$1` and
`1` refer to the same position. This protects steps and requirements from
being overwritten. Each correction uses the remaining request budget.

### Tools

For Gemini computer actions, an explicit `"value": null` on `set_value` reaches
validation like any other value. Omitting the field is still invalid. Malformed
arguments use the normal tool correction budget before any action is sent.

Tool failures are handled by what the tool could have changed.

- **Read-only tools** (screenshots, accessibility reads, zoom, image analysis,
  archive recall, step details, transfer status, tool search and capability loading, waits, and
  read-only terminal, browser and local-file operations such as reading, listing and
  existence checks) cannot change the target. Running a command with the agent's
  `task_command` tool is not read-only. If one fails, the model is asked to observe again, and the
  step fails only if those corrections exceed `tool_retries`.
- **Possibly mutating tools** are the cautious case. Unknown tools and commands are
  treated as mutating. If the outcome of such a call is unknown, or a service reports
  a possible side effect, the step ends with `uncertain_call_id` and the agent
  reconciles the target's state before continuing.
- Calls rejected before they are sent are never marked uncertain.
- When the browser controller explicitly confirms a missing element, no
  copyable text or an invalid option index before the requested action ran,
  the executor skips the remaining calls in that prediction. The model can
  correct its request in the same session under the usual approval and retry
  limits. The client never resends the request automatically. A bare 404 or
  422 from an older controller still leaves a mutating call uncertain.

`tool_retries` (default 3) caps consecutive corrections per tool. When they run out,
the step fails with the last read-tool failure code (for example
`service_transport_error`), or `tool_retries_exhausted` if the corrections were for
something else, such as invalid arguments. Read-only calls interrupted by a pause or restart are
answered in the saved history so the step can resume.

## Audit traces

Every model and tool exchange is recorded in the task's event log. No external
tracing service is needed. Read it with the `events` command:

```sh
noca-agent --state-dir ./agent-state events --task-id example --after 0 --limit 1000
```

Use the `seq` of the last event as `--after` to fetch the next page. The trace is a
log you page through, not a token stream.

### What an audit event contains

Events with `kind = "audit"` include:

- a UTC timestamp
- the phase: `planner`, `executor`, `vision`, `compaction` or `assessment`
- the step ID, when there is one
- a request ID and a turn number

Executor turns are cumulative substep numbers. Planner and vision turn numbers are
local to each invocation, so use the request ID to tell invocations apart. A tool
resumed from a checkpoint may have no current request ID; its call ID and substep
link it to the original prediction.

The trace records new request messages and instructions, model responses and usage,
tool starts and results, validation, provider and tool error types, and executor
outcomes. Screenshot results point to the saved image artifacts. Binary request
content and encrypted reasoning signatures are left out. Events are written as they
happen, independently of the final result.

### Privacy

Configured credentials, sensitive structured fields, bearer tokens and URL credentials
or query parameters are filtered out of audit events, and error bodies are not logged.
Free-form task text, chat content and screenshots can still contain private data, so
treat the state directory as sensitive, like the task's saved histories.

Audit records are for diagnosis. They do not authorize replaying actions and do not
prove a task succeeded. If an audit write fails, the run reports the failure instead
of continuing without a trace.

## Controlling predictions from a host program

If you embed the agent in your own program, pass an async callback to the
orchestrator to pace the executor:

```python
Orchestrator(..., before_prediction=callback)
```

The callback receives the step ID and runs just before each main executor request is
reserved. Awaiting inside it lets you release one prediction at a time, for example to
pause between turns, without charging a turn while paused. Cancellation is checked
again after it returns.

Planner, assessment and vision requests are not gated. The callback runs once per
logical request, so a provider retry does not use another prediction. Calling
`execute_step` directly accepts the same callback without the step ID argument. The
default is `None`, which leaves normal CLI and service behavior unchanged.

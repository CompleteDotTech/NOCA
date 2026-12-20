<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Optional Jev decisions

Jev can answer narrow questions during execution. The planner, executor, assessor and approvals keep their normal roles. Use the fork's matching router, sandbox policy and agent build. No TypeSafe SDK is needed.

## Choose a feature

The base agent recognizes all seven settings under `[jev]`. Each defaults to `false`. Features ship independently, each with a guide in `agent/docs/guides/`. Check the guides for your build before enabling the router. If you enable a feature missing from the agent build, the agent rejects the configuration.

| Setting | Purpose | Guide shipped with the feature |
| --- | --- | --- |
| `change` | Compare two retained screenshots | `jev-change.md` |
| `waiting` | Wait for a visible condition or a browser download | `jev-waiting.md` |
| `browser` | Choose among indexed browser elements | `jev-browser.md` |
| `alerts` | Detect visible errors, dialogs or unexpected states | `jev-alerts.md` |
| `evidence` | Check a screenshot against visible requirements | `jev-evidence.md` |
| `skills` | Narrow the list of deferred skills for a step | `jev-skills.md` |
| `box` | Locate a visible element in a computer screenshot | `jev-box.md` |

## Host setup

Add a top-level section to the existing host file `~/.noca/router.yaml`. Leave your existing model routes intact.

```yaml
jev:
  enabled: true
  allow_images: false
```

To authorize screenshot transmission, explicitly set `allow_images: true`. Images and Box are [experimental provider features](https://docs.typesafe.ai/images). Keep image forwarding off for sensitive desktops. Jev uses the global TypeSafe service. Other local processes and connected sandboxes with router access can use the enabled route at your expense. Set a provider spending limit before enabling it.

Provide the host process with `NOCA_JEV_API_KEY` through your secret manager or read the key privately. Restart an existing router so it inherits the key. For example, in Bash with the router stopped, run

```bash
read -r -s -p 'TypeSafe key > ' NOCA_JEV_API_KEY
export NOCA_JEV_API_KEY
noca router start
unset NOCA_JEV_API_KEY
```

The router accepts JSON at `POST /v1/systemone` and forwards only to the [TypeSafe System One API](https://docs.typesafe.ai/api/system-one) with model `jev-1.16.0`. The route is off by default and unavailable with router input guardrails enabled, because that check cannot evaluate this protocol. Keep required guardrails in place. The sandbox receives no TypeSafe key.

## Agent setup

Enable only the features you need in your agent TOML. For a managed sandbox, use the fork's agent image and set the same options in its `/app/config/config.toml` before starting a task. To package overrides in a custom build, edit `internal/sandboxpkg/assets/config.toml` before building the CLI. Use the normal host alias inside OpenShell.

```toml
[jev]
router_host = "host.openshell.internal"  # use "127.0.0.1" for a standalone agent on the router host
timeout_seconds = 10
threshold = 0.9
```

For example, if your build includes browser element selection, add `browser = true` under `[jev]` or set `NOCA_AGENT_JEV__BROWSER=true` in the agent process. Environment variables override TOML. Use `NOCA_AGENT_JEV__` followed by the uppercase setting name.

The threshold must be greater than 0.5 and at most 1. For yes/no questions both boundaries are inclusive. For example, a threshold of 0.93 treats a score of 0.07 as negative and a score of 0.93 as positive. Tune it on representative examples before relying on recommendations. Changing Jev configuration changes the task fingerprint, so start a new task for each comparison.

## Assess a rollout

Each submitted batch consumes one model request, including failed requests. Before a Jev submission the executor checks its remaining prediction budget. In parallel mode the orchestrator also checks for a remaining prediction per active step and one final assessment. A pause or stop interrupts in-flight Jev requests, but a submitted request still counts. No automatic Jev retries run. Missing data or uncertain results leave the executor responsible for verification. The local event log includes `jev_request`, `jev_response` and `jev_skipped` records. Match the first two by `decision_id`. Use the Jev token counts and elapsed milliseconds to compare cost per successful task, total duration, fallback frequency and completion quality with the same tasks on the original agent. Missing provider usage is recorded as zero and can understate billing. [Check current rates](https://typesafe.ai/pricing).

The host router records upstream attempts in its existing metrics. The agent accepts retained PNG screenshots and validated JPEG browser screenshots. It verifies screenshot bytes against a recorded digest before reuse when one is available. Older browser observations can lack this digest. Visual advice reports the actual source image index. An image can be resized before inference to meet the provider’s size limits.

On-demand checks can add work. Start with repeated waits or replace an existing inspection. Retain original observations for the assessor, and treat saved task data, tool arguments and screenshots as sensitive.

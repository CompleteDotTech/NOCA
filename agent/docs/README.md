# Agent documentation

Start with the first two sections. Everything else is there when you need it.

## Start here

| Document | Read it to |
|---|---|
| [Agent README](../README.md) | Install the agent and run your first task. |
| [Configuration](configuration.md) | Find every command, setting and environment variable. |
| [Architecture](architecture.md) | Understand how a task is planned, run, verified and recovered. |

## Feature guides

Each guide covers one capability. Read it when you use that feature.

| Document | Read it to |
|---|---|
| [MCP servers](guides/mcp.md) | Add tools from MCP servers, sign in with OAuth, and keep credentials on the host. |
| [Budgets, retries and audit](guides/budgets-and-audit.md) | Limit work, tune retries and inspect every model and tool exchange. |
| [Context compaction](guides/context-compaction.md) | Keep long tasks inside the model's context window. |
| [Jev decisions](guides/jev.md) | Configure opt-in TypeSafe decisions through the host router. |
| [Lite mode](guides/lite.md) | Control a target directly, without a model. |
| [Host VM transfers](guides/host-vm-transfer.md) | Move files between the sandbox and the linked VM through the host relay. |

## Deployment

| Document | Read it to |
|---|---|
| [Container](container.md) | Build and run the agent image, mount state and credentials, and run the container tests. |

## Compliance and release records

These documents support redistribution of the agent and its container image. You do not
need them to use the agent.

| Document | Contents |
|---|---|
| [Container publishing](container-publishing.md) | Approved base image, source delivery and attribution for the image. |
| [License audit](license-audit.md) | Source provenance, header coverage, retained notices and the status of release signing. |
| [`compliance/`](../compliance/) | Machine-readable license registry, linkage and source plan, and the GPL/LGPL usage report. |
| [`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md) | Third-party notices shipped with the wheel. |

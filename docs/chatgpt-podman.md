# Use a ChatGPT plan with the standalone NOCA agent

`noca-chatgpt` runs on the Linux host. It handles browser sign-in, renews one account's grant and translates the agent's model requests for [OpenAI's open-source plan integration](https://developers.openai.com/siwc/token-sharing-open-source). An eligible account supplies the model. You can skip a Platform API key and a separate inference server.

| What you want to do | What you need |
| --- | --- |
| Inspect tasks or validate config | Rootless Podman and a local NOCA image |
| List eligible models, check tool and image support or benchmark speeds | Host network access to OpenAI and browser consent |
| Run a desktop task | Both of the above, plus a reachable [target running NOCA controllers](controllers.md), its credentials and trusted certificates |
| Pause and resume after a plan interruption | The fork-built agent described below |

**Verification status** — Browser sign-in, model discovery and a live planning and vision check passed. A locally built fork wheel on the signed amd64 v0.0.1 base completed a four-request task with a real HTTPS terminal controller. It read a random value from a disposable file and cited the observation. A fresh container confirmed the saved result. This test exercised the terminal controller only. No desktop access or kernel changes were needed. Sign-in does not enable terminal sandbox features such as Landlock.

## Install the helper

From this checkout on the host, use Go 1.26.12 or the compatible toolchain selected by `go.mod`. The guide assumes `~/.local/bin` is on your path.

```sh
mkdir -p "$HOME/.local/bin"
go build -trimpath -o "$HOME/.local/bin/noca-chatgpt" ./cmd/noca-chatgpt
noca-chatgpt --help
```

Use rootless Podman with `pasta` TCP forwarding, user namespace mapping and a writable `/dev/shm` on tmpfs. The tested version is Podman 5.4.2. The helper uses `--pull=never`. Verify the [signed release](signed-agent.md) before installing it in your user's Podman store. The helper pins the digest and does not run Cosign itself. Skip this step if you already verified and installed the same image.

```sh
image=ghcr.io/nvidia/noca@sha256:3f37f76646f58482aa8fe30f314cf8a1c969560223164b2560bea908d1f80bdb
COSIGN_REPOSITORY=ghcr.io/nvidia/noca/signatures cosign verify --key security/cosign.pub \
  --new-bundle-format=false --insecure-ignore-tlog "$image" && podman pull "$image"
```

The example uses the amd64 manifest and the project's [Cosign settings](signed-agent.md#cosign-setup). This signing format verifies the signature without a transparency log check. For other architectures, see the release index in [the launcher](../internal/chatgpt/launch.go). Inspect the agent without signing in using `noca-chatgpt agent -- list`.

## Connect your account

On a host with a browser, run `noca-chatgpt login --profile lab`. For a remote host, install the helper on both machines. Run the following on the workstation where you browse, replacing `operator@agent-host` with your SSH destination or alias.

```sh
noca-chatgpt login --ssh operator@agent-host --profile lab
```

This uses a single noninteractive SSH command. The remote host must accept batch SSH authentication and have the helper at `~/.local/bin/noca-chatgpt`. The workstation receives the browser callback and sends the authorization reply over SSH. The remote host checks the identity and retains the tokens. No SSH port forwarding is required.

If you only installed the helper remotely and the SSH server permits port forwarding, you can instead use a loopback tunnel.

```sh
ssh -t -o ExitOnForwardFailure=yes -L 127.0.0.1:18425:127.0.0.1:18425 operator@agent-host \
  '~/.local/bin/noca-chatgpt login --profile lab --callback-port 18425'
```

Open the printed, single-use loopback link within five minutes. Keep the command running through authorization and check the terminal for the result. If a forwarded link returns a connection reset, try the two-machine `--ssh` command. Avoid sharing the link or the redirected browser URL. Use a different profile label for each account or workspace. Reuse the same label to renew consent.

Back on the host, check the local record and fetch the current [model catalog](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference).

```sh
noca-chatgpt status --profile lab
noca-chatgpt models --profile lab
```

Copy a slug from the first column into your configuration. The third column lists the speeds advertised for each model on this profile. To test the model before connecting a desktop, set `MODEL_SLUG` to that slug and run the optional check. **This consumes plan usage** for up to two requests. It tests required function calls, tool history and a synthetic blue image without accessing a desktop.

```sh
noca-chatgpt check --live --profile lab --model "$MODEL_SLUG"
```

## Configure one model and your target

Run `noca-chatgpt agent --help` for supported commands. To inspect settings with `config` or contact controllers with `lite-request` and `lite-view`, you can use just the `[services]` section below. Those commands require no ChatGPT sign-in. The `run`, `resume` and `config --check` commands require a model.

Save the following as `~/.config/noca-agent/chatgpt.toml`. If `XDG_CONFIG_HOME` is set, use its `noca-agent` directory instead. This file is separate from `agent.toml`. Replace the slug and controller hostname.

```toml
[models.default]
api = "responses"
model = "<slug from models>"
# service_tier = "fast"  # Optional. Choose standard, fast or ultrafast.

[services]
base_host = "desktop.example"

[limits]
max_model_requests = 12
request_timeout_seconds = 120
model_retries = 0
```

The launcher reads two `NOCA_AGENT_*` settings from the host environment, `NOCA_AGENT_SERVICES__AUTH_TOKEN` and `NOCA_AGENT_LIMITS__MAX_MODEL_REQUESTS`. Set other supported agent options in `chatgpt.toml`.

- With a private CA, put `service-ca.pem` beside the TOML file and add `ca_file = "/config/service-ca.pem"` under `[services]`. The helper mounts a read-only copy. The target must be reachable from the container. Its default HTTPS ports are 8000, 8001 and 8002.
- For an authenticated target, supply `NOCA_AGENT_SERVICES__AUTH_TOKEN` in the host environment of each command that needs it. The helper passes a private temporary file to Podman. Keep controller secrets out of the TOML and command line.
- For an HTTPS terminal controller bound to the Podman host's loopback address, add `--local-terminal-port 18543` before `--`, replacing 18543 with its actual decimal port. This overrides only the terminal URL and maps that port with pasta. Omit the flag to use the configured target. Zero is invalid and port 18427 is reserved for the model relay. The certificate must cover `127.0.0.1`. The controller still needs authentication. Offline config checks never open a port.
- All roles use the same model. The helper provides its relay URL and key file. Omit role overrides, provider credentials, sampling parameters and output token limits. See [agent settings](../agent/docs/configuration.md) for the remaining controls.
- Without explicit limits the launcher sets a 64-request budget and the agent defaults to a 60-second request timeout. Set `NOCA_AGENT_LIMITS__MAX_MODEL_REQUESTS` to a positive integer to override the TOML budget for both the agent and the relay. The relay counts retries per launch and uses a shorter upstream deadline. The agent reserves a prediction before summarizing long histories so it can recover after a crash. If summarization is interrupted, that reservation still counts. A request count does not cap the number of tokens used.

## Choose a speed

Leave `service_tier` out for Standard. To opt in to [Fast or Ultrafast](https://learn.chatgpt.com/docs/agent-configuration/speed), set `service_tier = "fast"` or `service_tier = "ultrafast"` under `[models.default]`. Keep the same model slug. **Faster speeds can use more of your ChatGPT allowance or credits.** Reasoning effort is independent of speed.

Use `--service-tier` before `--` to override the file for one invocation. For example, preview the setting offline with the first command below. The second command tests Ultrafast with real plan usage. The standalone check defaults to Standard and reads the model and speed from its flags.

```sh
noca-chatgpt agent --profile lab --service-tier fast -- config --check
noca-chatgpt check --live --profile lab --model "$MODEL_SLUG" --service-tier ultrafast
```

The host reports the configured speed on stderr. It removes this host-only setting from the container's configuration, so both images work without a rebuild. The host checks the current model catalog before inference. It sends [`priority` for Fast](https://developers.openai.com/api/docs/guides/fast-mode) and [`ultrafast` for Ultrafast](https://developers.openai.com/api/docs/guides/ultrafast-mode). The relay never retries at a different speed.

### Verify a requested speed

`check --live` tests planning, tool history and image assessment. It verifies the model and speed in each outgoing request and reports the [service tier](https://developers.openai.com/api/reference/python/resources/responses/methods/create) from each completed response separately. A failed functional check, an unsupported speed or a request error always exits nonzero.

If either reply omits the tier or reports a different one, a successful accelerated check prints `unverified`, warns on stderr and exits 0. **Scripts that require the previous strict behavior should add `--strict-tier`.** This prints the results and exits 1 unless both accelerated replies confirm the selected speed. Fast accepts `fast` or `priority`. Ultrafast requires `ultrafast`.

```sh
noca-chatgpt check --live --profile lab --model "$MODEL_SLUG" --service-tier ultrafast --strict-tier
```

### Measure text throughput

The optional benchmark uses **up to four additional plan requests** with synthetic number sequences. It runs only when explicitly invoked. Both `benchmark` and `--strict-tier` require `--service-tier fast` or `--service-tier ultrafast`. The `check` and `benchmark` commands take the model and speed from their flags and never access the desktop.

```sh
noca-chatgpt benchmark --live --profile lab --model "$MODEL_SLUG" --service-tier ultrafast
```

Each pair uses one prompt for both speeds. The second pair uses a fresh prompt and reverses the order. Standard leaves the tier unset, allowing the provider to choose. The report shows both baseline tiers and both requested-tier results.

For each speed, the helper divides total output tokens excluding reasoning by the combined time from the first to the last text chunk of each reply. It rejects incomplete sequences, inconsistent models, missing token counts and streams too buffered to measure. The ratio estimates text generation speed and excludes time to first text. It cannot establish routing or billing. Add `--strict-tier` to require both accelerated replies to confirm the speed regardless of the measured ratio.

## Run and inspect a task

The first command validates the effective configuration offline. `run` and `resume` verify model availability and can spend plan usage. Agent JSON goes to stdout. The helper writes the selected profile and diagnostics to stderr.

```sh
noca-chatgpt agent --profile lab -- config --check
noca-chatgpt agent --profile lab -- run --task-id desktop-1 --mode sequential \
  --query "Read the title of the active window."
noca-chatgpt agent --profile lab -- status --task-id desktop-1
```

Inspect `data.status` even after a successful CLI exit. For `awaiting_input`, review the pending item in `data.requests`. Use its `id` as `REQUEST_ID`. For a clarification, supply a suitable answer and resume.

```sh
noca-chatgpt agent --profile lab -- respond --task-id desktop-1 \
  --request-id "$REQUEST_ID" --answer "Use the foreground browser window."
noca-chatgpt agent --profile lab -- resume --task-id desktop-1
```

For approvals, inspect the proposed actions and use the agent's `--decision` option. Keep the same model, speed, profile, image, controller configuration and volume across resumes. If you used a speed override for `run`, repeat it for `resume`. The default state volume is `noca-agent-state`. To isolate a pilot, pass `--volume noca-pilot` before `--` on every agent command.

## Handle an interruption

The signed release runs with model retries disabled. A plan limit or authorization failure can leave a task in `failed`. Inspect events and prior effects before starting a new task. The relay never switches to another profile or an API key.

For resumable plan errors, build the agent from this fork before starting a task. On amd64, the [local pilot build](../cmd/noca-chatgpt/Containerfile) installs the fork wheel and `dnspython` 2.9.2 on the verified v0.0.1 image. The other locked dependencies match that release. It checks the lockfile and the `dnspython` wheel by hash and installs offline. The resulting image is local and unsigned. Its inherited release notices describe the base image. Keep it for local testing only.

Run this from a clean checkout with Python 3.12 and `uv`. The steps before Podman download the `dnspython` wheel and may download build tools. The Podman step uses no network. Pin the resulting image ID and pass `--fork-image` on each invocation.

```sh
image_id=$(
  set -eu
  stage=$(mktemp -d)
  trap 'rm -r -- "$stage"' EXIT
  uv lock --check --project agent >&2
  uv build --wheel --python 3.12 --out-dir "$stage" agent >&2
  cp agent/uv.lock "$stage/"
  curl -fsSL -o "$stage/dnspython-2.9.2-py3-none-any.whl" \
    https://files.pythonhosted.org/packages/1e/0c/5346358b3a20275d256978c35203ddc2c8617f78c1b23795b79ba22ced6d/dnspython-2.9.2-py3-none-any.whl
  podman build --pull=never --network=none --layers=false --force-rm \
    --build-arg "REVISION=$(git rev-parse HEAD)" --iidfile "$stage/image-id" \
    -t localhost/noca-chatgpt:local -f cmd/noca-chatgpt/Containerfile "$stage" >&2
  cat "$stage/image-id"
)
noca-chatgpt agent --profile lab --fork-image "${image_id:?build the fork image first}" \
  --volume noca-pilot -- config --check
```

For other architectures or changed dependencies, follow the [full container build](../agent/docs/container-publishing.md#build-export-and-release-checks). It requires an NGC account with access to NVIDIA's container registry. Build for the architecture of the Podman host. If you built `noca-agent:review` in Docker on the same machine, import it as the user who runs rootless Podman and get its local ID.

```sh
image_id=$(
  set -eu
  docker image tag noca-agent:review localhost/noca-agent:review
  docker save localhost/noca-agent:review | podman load >&2
  podman image inspect --format '{{.Id}}' localhost/noca-agent:review
)
noca-chatgpt agent --profile lab --fork-image "${image_id:?import the fork image first}" \
  --volume noca-pilot -- config --check
```

With the fork image, the agent pauses on plan errors and incomplete streams. It saves a bounded reason in `data.checkpoint.chatgpt_error`. It retries eligible transient errors within the configured budget. A dropped connection after dispatch, an HTTP 408 or a generic 5xx response can mean the provider completed an inference but the reply was lost. The relay reports `stream_interrupted` and the agent pauses. Explicit plan admission errors retain their own retry rules. Check [ChatGPT usage and app limits](https://chatgpt.com/settings/usage) before resuming. Each attempt counts toward the task's request limit. Resuming preserves that limit. If the task has exhausted it, inspect prior effects before starting another task.

If a token refresh receives HTTP 408 or a server error, the host cannot tell whether the provider already rotated the token. Sign in again under the original profile. The host keeps the interruption marker across restarts to prevent reuse of that token.

The agent preserves approvals and recorded effects. If it cannot verify the target or an action's outcome, review the recovery request before continuing. The fork trims older screenshots above 16 MiB of raw image history while keeping the latest exchange intact. Final assessment also budgets 16 MiB for screenshots, prioritizes recent evidence and labels any omitted images. The original evidence stays on the state volume. A request that still exceeds 25 MiB after encoding pauses with `request_too_large`.

## Data and sign-out

The helper adds no analytics or background service. OpenAI receives sign-in and model requests. Inference can include instructions, tool descriptions, task history, tool results and screenshots. The relay sends `store=false` and buffers streamed output in memory. NOCA still keeps [history and audit artifacts](../agent/docs/guides/budgets-and-audit.md#audit-traces) on the state volume. Protect that volume and your command history.

The [session store](../internal/chatgpt/session) keeps the host ID and owner-only profile files under `noca-agent/chatgpt` in the host config directory. Only an invocation-specific relay key enters the container as a model credential. The loopback relay accepts one profile and model, closes on exit and removes its temporary files.

Run `noca-chatgpt logout --profile lab` to request remote revocation and clear the saved tokens. If revocation cannot be confirmed, disconnect the app in ChatGPT settings. The host and registration IDs remain for later sign-in. Logout leaves tasks intact.

## Verify without an account

```sh
go test -race ./cmd/noca-chatgpt ./internal/chatgpt/...
NOCA_TEST_PODMAN=1 go test -v -count=1 -run '^TestPodmanSignedAgent$' ./internal/chatgpt/responses
```

The second command requires the local signed image. It creates and removes a test volume and runs `run`, `respond` and `resume` through the real relay with a simulated OpenAI transport. It checks Fast on both model requests.

To check that an Ultrafast override survives pause and resume after an injected plan limit, use a local fork image ID from the build above.

```sh
NOCA_TEST_FORK_IMAGE="${image_id:?build the fork image first}" \
  go test -v -count=1 -run '^TestPodmanForkPlanRecovery$' ./internal/chatgpt/responses
```

For an optional controller test, use a disposable HTTPS terminal controller on host loopback. Create a readable `proof.txt` in its working directory containing a unique string such as `noca-` followed by 20 random lowercase hex digits. Set `NOCA_TEST_MARKER` to that string, `NOCA_TEST_CA_FILE` to the trusted PEM file and `NOCA_AGENT_SERVICES__AUTH_TOKEN` to the controller token. Use the controller's port below. The test checks four simulated predictions, the actual read and the assessed value without putting the expected answer in the task prompt.

```sh
NOCA_TEST_TERMINAL_PORT=18543 NOCA_TEST_FORK_IMAGE="${image_id:?build the fork image first}" \
  go test -v -count=1 -run '^TestPodmanTerminalEvidence$' ./internal/chatgpt/responses
```

See the [design notes](chatgpt-sign-in.md) for the original probes and protocol details.

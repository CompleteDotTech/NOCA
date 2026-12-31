# NeMo Guardrails input checks for the router

When you enable NeMo Guardrails, the router checks user text before forwarding Chat Completions, Responses, and legacy Completions requests to a model. The same checks apply to streaming requests. A `blocked` decision returns HTTP 403. If the check fails, changes the text, or is unavailable, the router returns HTTP 503. In both cases the model provider receives no request.

For legacy `/v1/completions` requests to a chat model, send a `prompt` string, a non-empty array of prompt strings, or a chat-style `messages` array. With checks enabled, the router returns HTTP 400 for mixed input formats or a `suffix` alongside `messages`. Image-only parser routes on this same endpoint remain outside the text policy.

This initial integration checks text input only. It does not inspect model output, tool-call arguments, tool results, images, files, parser completions, or embeddings. Requests with non-text user content are rejected while the check is enabled. Requests with no user message (such as tool continuations) are not checked.

The router checks each prompt in a batch separately, in order, using the same rules as a single prompt. For each check, it appends any non-empty `suffix` to that prompt after a newline. All checks share the configured guardrail timeout. If any prompt is blocked, the entire request returns HTTP 403. If a check fails or times out, the request returns HTTP 503. The provider receives the batch once, only after all checks pass.

With guardrails enabled, a batch can require up to 128 checks and 25 MiB of checked UTF-8 text. The router counts the suffix and its preceding newline for each check. It skips a plain text prompt when both the prompt and suffix are empty or whitespace only. Decoded token prompts always count. If either limit is exceeded, the router returns HTTP 400 before contacting the guardrail service or provider. Split the batch into smaller requests.

## Legacy token IDs

A token ID has meaning only within a particular model’s vocabulary. To accept token IDs on a guarded legacy route, obtain the trusted local `.tiktoken` mergeable-rank file for the provider’s **exact model**. Verify its SHA-256 against a trusted release. Add a top-level `tokenizers` entry to `~/.noca/router.yaml` using the provider name, then the model name from the route. Replace both example names, the absolute path and checksum.

```yaml
tokenizers:
  my-provider:
    my-model:
      file: /opt/noca/vocab/my-model.tiktoken
      sha256: "<64 hexadecimal characters>"
```

The router reads the local file at startup or when it reloads `router.yaml`. It makes no network call to decode tokens. Each file must be a regular file up to 16 MiB with one base64 byte sequence and its decimal ID per line. Use the provider’s ordinary mergeable ranks only. Keep special and reserved IDs out of the table. After changing the vocabulary, update its checksum and reload the configuration.

A single array of IDs becomes one string. A batch of arrays becomes an array of strings. The router checks each decoded prompt with its suffix, then sends the approved **text** to the provider. The provider may tokenize it differently, affecting token counts or log probabilities. Workloads that depend on exact token boundaries should account for this behavior.

- Missing mappings, unknown IDs, non-integers, empty sequences and invalid UTF-8 return HTTP 400. The decoded request must fit the router’s 25 MiB request limit.
- An unreadable, malformed or mismatched configured vocabulary returns HTTP 503 for token prompts. Ordinary text requests still receive their usual checks.
- These errors stop the request before model dispatch. Routes with checks disabled retain their original input handling.

## Large policy replies

The router permits an echoed prompt plus bounded policy metadata. The response budget is 1 MiB plus six times the UTF-8 input byte count, capped at 50 MiB. This allows for JSON escapes. A passing decision must return the complete original text unchanged. An oversized, truncated or ambiguous reply, or extra data after the JSON object, returns HTTP 503 without a model request.

## Managed CLI commands

The CLI builds and runs a pinned NeMo Guardrails Docker image based on Python 3.12. Docker must be available to the same user account that runs the router. The editable policy and private CLI settings remain under `~/.noca/guardrails/` and are not included in the image:

```sh
noca guardrail setup
noca guardrail configure \
  --model nvidia/nemotron-3-ultra-550b-a55b \
  --endpoint https://integrate.api.nvidia.com/v1 \
  --api-key-env NVIDIA_API_KEY
noca guardrail start
noca guardrail status
noca guardrail disable
noca guardrail enable
noca guardrail stop
```

`start` uses the credential source selected by `configure` and verifies a real input check before enabling the router's input policy. With `--api-key-env`, the key must be set in the environment of the `start` command. Alternatively, pipe a key into `noca guardrail configure --api-key-stdin`; the CLI stores it in a 0600 file under a 0700 directory, without putting the key in command arguments or router configuration. The last credential option configured determines which source `start` uses. `status` shows the model, direct endpoint, service URL, and router policy state without printing the key. `disable` turns off router input checks without stopping the service; `enable` verifies a running service with a real input check before turning them back on. `stop` deliberately leaves the router policy enabled, so requests fail closed until the service starts again or you explicitly run `noca guardrail disable`. No manual `router.yaml` edit is needed.

`configure` also accepts `--port` and `--timeout-seconds`. Stop the service before changing its model, endpoint, or credentials. Use `docker logs noca-guardrail` for server logs. The container publishes only to host loopback at the configured port.

## Operational notes

The image installs NeMo Guardrails `0.24.1` and starts it with the bundled `noca-input` policy. `--endpoint` is an API base URL, not just a host: Guardrails appends `/chat/completions`, so the NVIDIA endpoint needs `https://integrate.api.nvidia.com/v1`. Restart with `noca guardrail stop` and `noca guardrail start` after changing the model or endpoint.

The container binds port 8000 (or your configured port) to `127.0.0.1` on the host; do not expose the unauthenticated checks API through another proxy. The sample policy lives at `examples/guardrails/noca-input/` and is copied into `~/.noca/guardrails/policy/noca-input/` by `setup`, then mounted read-only into the container. Replace its self-check prompt with your approved safety policy before production use. The model endpoint must be direct, not this router's fixed `http://host.openshell.internal:8090/v1` endpoint or a loopback alias for it; otherwise checks recurse into the router. `start` and `enable` verify an input check; you can additionally test allowed and blocked inputs through `/v1/checks`:

```sh
curl -sS http://127.0.0.1:8000/v1/checks \
  -H 'Content-Type: application/json' \
  -d '{"model":"meta/llama-3.3-70b-instruct","messages":[{"role":"user","content":"Hello"}],"guardrails":{"config_id":"noca-input","rail_types":["input"]}}'
```

`GET /v1/health` alone does not validate model or policy readiness.

The configured model is the safety model NeMo Guardrails calls, independent of the route's inference model. The router sends only the user text and the configured model/config ID; it does not forward the inference provider's API key. The CLI updates router configuration for you, and router config hot reload applies the change without restarting. Use `noca guardrail disable` to roll back only when intentionally accepting unguarded inference.

The [Guardrails server documentation](https://docs.nvidia.com/nemo/guardrails/run-guardrailed-inference/using-fastapi-server/run-guardrails-server) describes multi-config serving, direct model endpoint settings, and why its health endpoint is shallow.

# Controller configuration

Each controller reads its own configuration and process environment. Browser and terminal read their service-local `config/config.toml`; computer reads validated environment settings. Direct entrypoints do not automatically load `.env` or `config.env`. Export environment variables before startup or provide them through an OS process manager. If using the optional Go CLI, its `--config` selects host YAML, not a controller TOML file; provisioning supplies the target launch environment.

## Shared environment

| Variable | Consumer and effect |
| --- | --- |
| `NOCA_SERVICE_TLS_CERT_FILE` | Required server certificate path for every entrypoint |
| `NOCA_SERVICE_TLS_KEY_FILE` | Required server key path for every entrypoint |
| `NOCA_SERVICE_AUTH_TOKEN_FILE` | Token file read by bearer middleware |
| `NOCA_SERVICE_AUTH_PUBLIC_DOCS` | Public API-schema/docs access; computer defaults false, browser/terminal true |
| `NOCA_SERVICE_TLS_CA_FILE` | Trusted CA used by package health/provisioning clients |
| `DISPLAY`, `XAUTHORITY` | Linux interactive X11 session identity and authorization |

Use absolute credential paths. The certificate must cover the hostname/IP used by clients. Changing server TLS material generally requires a process restart; token admission reads the token file per request.

## Computer runtime

`computer_controller/contracts/config.py` reads uppercase environment names corresponding to runtime fields. Values are parsed and validated, including cross-field capacity constraints. Configuration is cached for the process. Restart to apply changes.

| Variable | Default | Applied purpose |
| --- | ---: | --- |
| `COMPUTER_INTERACTION_PORT` | 8000 | Standalone HTTP listener port |
| `COMPUTER_INTERACTION_HOST` | `0.0.0.0` | Standalone listener address |
| `COMPUTER_INTERACTION_RELOAD` | false | Source-server reload |
| `NOCA_HYPRLAND_TARGETS` | unset | JSON mapping from output names to permitted workspace IDs for [visual-only Hyprland mode](../computer_controller/docs/hyprland.md). For example, `{"DP-1":[1,3],"HDMI-A-1":[2]}` uses DP-1 as the default. Mutually exclusive with the single-output pair. |
| `NOCA_HYPRLAND_OUTPUT` | unset | Single-output mode requires this exact output name and `NOCA_HYPRLAND_WORKSPACE` together. |
| `NOCA_HYPRLAND_WORKSPACE` | unset | Positive numeric ID of the visible workspace on that output. Restart to change the configured selection. |
| `PUBLIC_JSON_REQUEST_MAX_BYTES` | 16777216 | JSON admission ceiling |
| `SEMANTIC_STATE_TTL_MS` | 30000 | Retained semantic snapshot TTL |
| `VISUAL_STATE_TTL_MS` | 30000 | Retained visual snapshot TTL |
| `LINUX_VISUAL_SUCCESSOR_DELAY_MS` | 350 | Maximum wait in milliseconds for X11 screen updates before the final action screenshot. Accepts 0 through 1000. Set to 0 to disable monitoring. Capture proceeds immediately if XDamage is unavailable. |
| `SEMANTIC_STATES_GLOBAL` | 128 | Semantic state-count bound |
| `SEMANTIC_STATES_PER_ROOT` | 8 | Per-root semantic state-count bound |
| `SEMANTIC_BYTES_MAX` | 67108864 | Semantic store byte budget |
| `SEMANTIC_NODES_MAX` | 5000 | Semantic collection node ceiling |
| `SEMANTIC_DEPTH_MAX` | 100 | Semantic collection depth ceiling |
| `VISUAL_STATES_GLOBAL` | 64 | Visual state-count bound |
| `VISUAL_BYTES_MAX` | 268435456 | Visual store byte budget |
| `INLINE_IMAGE_BYTES_MAX` | 4194304 | Inline screenshot byte ceiling |
| `VISUAL_CAPTURE_PIXELS_MAX` | 67108864 | Capture pixel ceiling |
| `ROOT_REGISTRY_ENTRIES_MAX` | 10000 | Root registry bound |
| `SCHEDULER_PENDING_GLOBAL_MAX` | 1024 | Pending lease bound |
| `SCHEDULER_PENDING_OWNER_MAX` | 64 | Per-owner pending lease bound |
| `SCHEDULER_PENDING_RESOURCE_MAX` | 128 | Per-resource pending lease bound |
| `IDEMPOTENCY_TTL_MS` | 600000 | Stored result retention |
| `IDEMPOTENCY_RECORDS_MAX` | 10000 | Idempotency record bound |
| `VISUAL_GEOMETRY_TOLERANCE_PX` | 2 | Geometry preflight tolerance |

Consult the model for exact allowed ranges and further internal limits. The runtime currently constructs a single supervised semantic worker slot; `AX_WORKER_COUNT` does not configure a pool. Some schema settings describe capabilities that are not wired into execution. A parsed value is not evidence that the related capability is available.

Validation also checks relationships between settings. In particular,
`SCHEDULER_RESOURCE_ENTRIES_MAX` (default 20000) must be at least
`ROOT_REGISTRY_ENTRIES_MAX + 2`, and `PUBLIC_JSON_REQUEST_MAX_BYTES` must fit the
configured `CLIPBOARD_BYTES_MAX` after base64/JSON overhead even though clipboard
mutation is unavailable. Lowering the request ceiling without adjusting those
model constraints can prevent startup. `IDEMPOTENCY_RESULT_BYTES_MAX` defaults
to 67108864; the mutation service refuses keyed requests when that setting is
too small to guarantee storage of its maximum response. These are validated
capacity constraints, not switches that enable additional API behavior.

## Browser configuration

`browser_controller/core/config.py` locates TOML configuration for source or executable mode and then applies supported environment overrides. The source file is `browser_controller/config/config.toml`.

| Setting | Behavior |
| --- | --- |
| `BROWSER_HOST`, `BROWSER_PORT` | Source and packaged launcher HTTPS listener, default `0.0.0.0:8001` |
| `[app].max_sessions`, `MAX_SESSIONS` | Ordered registry capacity; default 5, oldest session cleaned at capacity |
| `BROWSER_HEADLESS` | Overrides browser headless setting |
| `BROWSER_DISABLE_SECURITY` | Overrides browser security setting; shipped TOML sets true |
| `BROWSER_BYPASS_CSP` | Overrides CSP bypass; shipped TOML sets true |
| `BROWSER_EXECUTABLE_PATH` | Host Chrome/Chromium executable |
| `BROWSER_CDP_URL` | CDP connection endpoint; Linux shared mode supports recovery |
| `BROWSER_WSS_URL` | Browser WebSocket connection setting |
| `BROWSER_USER_DATA_DIR` | Automation profile path outside Linux shared-profile ownership |
| `BROWSER_DOWNLOADS_PATH` | Download directory |
| `NOCA_BROWSER_ROOT` | Launcher profile/cache root; defaults to `~/.noca-browsers` or `C:\noca-browsers` |
| `BROWSER_CDP_LAUNCHER` | Optional executable recovery-launcher path |
| `BROWSER_USE_LOG_LEVEL` | Runtime logging level |
| `BROWSER_USE_HIDE_CONSOLE` | Windows console visibility |

Boolean environment overrides in the browser config loader use the string `true`. TOML `extra_chromium_args` and session-specific `browser_args` affect browser launch; do not assume they reconfigure an already running shared browser. The configuration loader accepts `BROWSER_KEEP_ALIVE`, but `_ensure_browser` does not copy that field into its browser profile arguments.

## Terminal configuration

The source TOML is `terminal_controller/config/config.toml`. Supported environment values override corresponding TOML fields in `core/config.py`.

| Setting | Effective behavior |
| --- | --- |
| `TERMINAL_HOST`, `TERMINAL_PORT` | Source runner and packaged launcher HTTPS listener, default `0.0.0.0:8002` |
| `TERMINAL_LOG_LEVEL` | Source runner Uvicorn logging level from app configuration; packaged launcher uses `info` |
| `TERMINAL_WORKING_DIRECTORY` | Initial tracked directory, applied during lifespan |
| `TERMINAL_ENCODING` | Default service file encoding; request encoding can override |
| `[terminal].operation_cleanup_interval` | Cleanup period and age threshold; default 3600 seconds |
| `TERMINAL_USE_RELOAD` | Source-server reload; set false for stable source runs |
| `TERMINAL_USE_LOG_LEVEL` | Runtime file/stream logger level |
| `TERMINAL_USE_HIDE_CONSOLE` | Windows console visibility; source reload is disabled when hidden |

`TERMINAL_DEFAULT_TIMEOUT`, `TERMINAL_MAX_OPERATIONS`, and `TERMINAL_SHELL` are parsed but not used as execution controls by `TerminalService`. The request model defaults timeout to 300 seconds; shell selection is fixed in code; there is no enforced operation-count admission bound. See [terminal semantics](terminal.md).

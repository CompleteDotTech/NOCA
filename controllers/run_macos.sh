#!/bin/bash
# Native macOS service lifecycle; also used by run_executables.sh on Darwin.
set -eo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"
ACTION="${1:-start}"
case "$ACTION" in start|status|stop) ;; *) echo "Usage: $0 [start|status|stop]" >&2; exit 2 ;; esac
[[ "$(uname -s)" == Darwin ]] || { echo "This launcher requires macOS." >&2; exit 1; }
[[ "$(id -u)" != 0 ]] || { echo "Run as the logged-in desktop user, without sudo." >&2; exit 1; }
for env_file in .env config.env config.env.macos; do
    if [[ -f "$env_file" ]]; then set -a; source "$env_file"; set +a; break; fi
done
export COMPUTER_INTERACTION_PORT=8000
export NOCA_SERVICE_AUTH_TOKEN_FILE="${NOCA_SERVICE_AUTH_TOKEN_FILE:-$ROOT/service-auth-token}"
export NOCA_SERVICE_TLS_CERT_FILE="${NOCA_SERVICE_TLS_CERT_FILE:-$ROOT/service-tls/server-cert.pem}"
export NOCA_SERVICE_TLS_KEY_FILE="${NOCA_SERVICE_TLS_KEY_FILE:-$ROOT/service-tls/server-key.pem}"
CA_FILE="${NOCA_SERVICE_TLS_CA_FILE:-$ROOT/service-tls/ca.pem}"

# Compare bare addresses, but bracket IPv6 exactly once in every curl URL.
# Keep the listener environment passed to launchd unchanged.
comparison_host() {
    printf '%s\n' "$1" | awk '{gsub(/^[[:space:]]+|[[:space:]]+$/, ""); print tolower($0)}'
}

listener_matches() {
    local host="$1" target="$2"
    [[ -n "$host" && -n "$target" ]] || return 1
    [[ "$host" == "$target" ]] && return 0
    # A wildcard covers its own address family. Don't assume a dual-stack socket.
    case "$host" in
        0.0.0.0) [[ "$target" != *:* ]] ;;
        ::) [[ "$target" == *:* || "$target" == localhost ]] ;;
        127.0.0.1|::1) [[ "$target" == localhost ]] ;;
        localhost) [[ "$target" == 127.0.0.1 || "$target" == ::1 ]] ;;
        *) return 1 ;;
    esac
}

health_target="$(comparison_host "${NOCA_SERVICE_HEALTH_HOST:-localhost}")"
if [[ "$health_target" == \[*:*\] ]]; then
    health_target="${health_target:1:${#health_target}-2}"
fi
# The bundle adds its own ports. IPv6 literals contain at least two colons.
if [[ "$ACTION" != stop && ( -z "$health_target" || "$health_target" == *'['* || "$health_target" == *']'* ||
                            ( "$health_target" == *:* && "$health_target" != *:*:* ) ) ]]; then
    echo "NOCA_SERVICE_HEALTH_HOST must be a hostname or IP address without a port." >&2
    exit 2
fi
HEALTH_HOST="$health_target"
if [[ "$health_target" == *:* ]]; then
    HEALTH_HOST="[$health_target]"
fi

if [[ "$ACTION" == start ]]; then
    # Bundle lifecycle checks use fixed ports. Validate before touching running services.
    if [[ "${BROWSER_PORT-8001}" != 8001 || "${TERMINAL_PORT-8002}" != 8002 ]]; then
        echo "Bundle requires BROWSER_PORT=8001 and TERMINAL_PORT=8002. Run individual controllers for custom ports." >&2
        exit 2
    fi
    export TERMINAL_PORT=8002
    for variable in BROWSER_HOST TERMINAL_HOST COMPUTER_INTERACTION_HOST; do
        host="$(comparison_host "${!variable-0.0.0.0}")"
        # The computer controller falls back to the default on a blank override.
        if [[ "$variable" == COMPUTER_INTERACTION_HOST && -z "$host" ]]; then
            host=0.0.0.0
        fi
        if ! listener_matches "$host" "$health_target"; then
            echo "$variable must be reachable at NOCA_SERVICE_HEALTH_HOST ($HEALTH_HOST). Run individual controllers for separate hosts." >&2
            exit 2
        fi
    done
fi
LOG_DIR="$ROOT/logs"
mkdir -p "$LOG_DIR"
umask 077
DOMAIN="gui/$(id -u)"
LABEL_PREFIX="com.noca.services.$(printf '%s' "$ROOT" | shasum -a 256 | cut -c1-12)"
KEYS=(computer_controller browser_controller terminal_controller)
NAMES=(computer_controller browser_controller terminal_controller)
PORTS=(8000 8001 8002)
PATHS=(/health/live /health /health)
EXECS=()
for name in "${NAMES[@]}"; do
    if [[ -x "$ROOT/dist/$name" ]]; then EXECS+=("$ROOT/dist/$name"); else EXECS+=("$ROOT/$name"); fi
done

owned_pid() {
    local pid="$1" executable="$2" args
    [[ "$pid" =~ ^[0-9]+$ && "$pid" -gt 1 ]] || return 1
    kill -0 "$pid" 2>/dev/null || return 1
    args="$(ps -p "$pid" -o command=)"
    [[ "$args" == "$executable" || "$args" == "$executable "* ]]
}

stop_one() {
    local i="$1" pid file="$LOG_DIR/${KEYS[$1]}.pid"
    # Removing the launchd job also terminates its PyInstaller worker children.
    if launchctl print "$DOMAIN/$LABEL_PREFIX.${KEYS[$i]}" >/dev/null 2>&1; then
        launchctl bootout "$DOMAIN/$LABEL_PREFIX.${KEYS[$i]}"
    fi
    [[ -f "$file" ]] || return 0
    pid="$(cat "$file")"
    if owned_pid "$pid" "${EXECS[$i]}"; then
        kill -TERM "$pid"
        for ((attempt=0; attempt<40; attempt++)); do
            owned_pid "$pid" "${EXECS[$i]}" || break
            sleep 0.25
        done
        if owned_pid "$pid" "${EXECS[$i]}"; then
            echo "${KEYS[$i]} did not stop; leaving its PID file for inspection." >&2
            return 1
        fi
        echo "Stopped ${KEYS[$i]}"
    fi
    rm -f "$file"
}

xml() {
    printf '%s' "$1" | sed -e 's/\&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g' -e 's/"/\&quot;/g' -e "s/'/\&apos;/g"
}

start_one() {
    local i="$1" label="$LABEL_PREFIX.${KEYS[$1]}" plist="$LOG_DIR/${KEYS[$1]}.plist" variable pid
    # launchd does not inherit the caller's environment. Carry service settings
    # explicitly, without changing the user's global launchd environment.
    {
        printf '<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0"><dict>\n'
        printf '<key>Label</key><string>%s</string>\n' "$(xml "$label")"
        printf '<key>ProgramArguments</key><array><string>%s</string></array>\n' "$(xml "${EXECS[$i]}")"
        printf '<key>WorkingDirectory</key><string>%s</string>\n' "$(xml "$ROOT")"
        printf '<key>StandardOutPath</key><string>%s</string>\n' "$(xml "$LOG_DIR/${KEYS[$i]}.stdout.log")"
        printf '<key>StandardErrorPath</key><string>%s</string>\n' "$(xml "$LOG_DIR/${KEYS[$i]}.stdout.log")"
        printf '<key>RunAtLoad</key><true/><key>ProcessType</key><string>Interactive</string>\n'
        printf '<key>LimitLoadToSessionType</key><string>Aqua</string>\n'
        printf '<key>EnvironmentVariables</key><dict>\n'
        for variable in HOME PATH TMPDIR ${!BROWSER_@} ${TERMINAL_HOST+TERMINAL_HOST} TERMINAL_PORT ${!NOCA_@} ${!COMPUTER_INTERACTION_@}; do
            printf '<key>%s</key><string>%s</string>\n' "$(xml "$variable")" "$(xml "${!variable}")"
        done
        printf '</dict></dict></plist>\n'
    } > "$plist"
    plutil -lint "$plist" >/dev/null
    if launchctl print "$DOMAIN/$label" >/dev/null 2>&1; then launchctl bootout "$DOMAIN/$label"; fi
    STARTED+=("$i")
    launchctl bootstrap "$DOMAIN" "$plist"
    for ((attempt=0; attempt<20; attempt++)); do
        pid="$(launchctl print "$DOMAIN/$label" | awk '/^[[:space:]]*pid = / {print $3; exit}')"
        if [[ -n "$pid" ]]; then printf '%s\n' "$pid" > "$LOG_DIR/${KEYS[$i]}.pid"; return 0; fi
        sleep 0.25
    done
    echo "launchd did not start ${KEYS[$i]}; inspect $LOG_DIR/${KEYS[$i]}.stdout.log" >&2
    return 1
}

# Serialize lifecycle commands, including rollback after a partial launch.
LOCK="$LOG_DIR/macos-launcher.lock"
mkdir "$LOCK" 2>/dev/null || { echo "Another launcher command is running ($LOCK)." >&2; exit 1; }
HEADER=""
STARTED=()
SUCCESS=0
cleanup() {
    local i
    if [[ "$SUCCESS" == 0 ]]; then
        for i in "${STARTED[@]}"; do stop_one "$i" || true; done
    fi
    [[ -z "$HEADER" ]] || rm -f "$HEADER"
    rmdir "$LOCK"
}
trap cleanup EXIT
trap 'exit 130' INT TERM
if [[ "$ACTION" == stop ]]; then
    result=0
    for i in 0 1 2; do stop_one "$i" || result=1; done
    SUCCESS=1
    exit "$result"
fi

for file in "$NOCA_SERVICE_AUTH_TOKEN_FILE" "$NOCA_SERVICE_TLS_CERT_FILE" "$NOCA_SERVICE_TLS_KEY_FILE" "$CA_FILE"; do
    [[ -s "$file" && -r "$file" ]] || { echo "Missing or unreadable credential: $file" >&2; exit 1; }
done
HEADER="$(mktemp "$LOG_DIR/.macos-auth.XXXXXX")"
token="$(awk 'NF {print $1; exit}' "$NOCA_SERVICE_AUTH_TOKEN_FILE")"
[[ -n "$token" ]] || { echo "Empty service token." >&2; exit 1; }
printf 'Authorization: Bearer %s\n' "$token" > "$HEADER"
unset token
health() {
    curl --noproxy '*' --silent --fail --connect-timeout 2 --max-time 4 \
        --cacert "$CA_FILE" --header "@$HEADER" \
        "https://$HEALTH_HOST:${PORTS[$1]}${PATHS[$1]}" >/dev/null
}

if [[ "$ACTION" == start ]]; then
    launchctl print "$DOMAIN" >/dev/null 2>&1 || { echo "No Aqua login session for this user. Log into the Mac desktop first." >&2; exit 1; }
    # Validate everything before spawning anything. Never stop a port's owner.
    for i in 0 1 2; do
        [[ -f "${EXECS[$i]}" && -x "${EXECS[$i]}" ]] || { echo "Missing executable: ${EXECS[$i]}" >&2; exit 1; }
        binary_type="$(/usr/bin/file -b "${EXECS[$i]}")"
        [[ "$binary_type" == *Mach-O* ]] || { echo "Not a macOS binary: ${EXECS[$i]}" >&2; exit 1; }
        # file ships with macOS; lipo would require developer tools on targets.
        printf '%s\n' "$binary_type" | grep -qw "$(uname -m)" || { echo "Wrong architecture: ${EXECS[$i]} ($binary_type)" >&2; exit 1; }
        if lsof -nP -iTCP:"${PORTS[$i]}" -sTCP:LISTEN -t >/dev/null; then
            pid="$(cat "$LOG_DIR/${KEYS[$i]}.pid" 2>/dev/null || true)"
            owned_pid "$pid" "${EXECS[$i]}" && health "$i" || {
                echo "Port ${PORTS[$i]} is occupied by an untracked or unhealthy service." >&2; exit 1;
            }
        fi
    done
    if [[ -z "${BROWSER_CDP_URL:-}" ]]; then
        if [[ -z "${BROWSER_EXECUTABLE_PATH:-}" ]]; then
            for browser in "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" "/Applications/Chromium.app/Contents/MacOS/Chromium" "$HOME/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"; do
                if [[ -x "$browser" ]]; then export BROWSER_EXECUTABLE_PATH="$browser"; break; fi
            done
        fi
        [[ -x "${BROWSER_EXECUTABLE_PATH:-}" ]] || { echo "Install Chrome/Chromium or set BROWSER_EXECUTABLE_PATH." >&2; exit 1; }
    fi
    export NOCA_BROWSER_ROOT="${NOCA_BROWSER_ROOT:-$ROOT/logs/macos-browser}"
    export BROWSER_USER_DATA_DIR="${BROWSER_USER_DATA_DIR:-$NOCA_BROWSER_ROOT/profile}"
    for i in 0 1 2; do
        pid="$(cat "$LOG_DIR/${KEYS[$i]}.pid" 2>/dev/null || true)"
        if owned_pid "$pid" "${EXECS[$i]}"; then continue; fi
        start_one "$i"
    done
    for i in 0 1 2; do
        ready=0
        for ((attempt=0; attempt<60; attempt++)); do
            owned_pid "$(cat "$LOG_DIR/${KEYS[$i]}.pid")" "${EXECS[$i]}" || break
            if health "$i"; then ready=1; break; fi
            sleep 1
        done
        [[ "$ready" == 1 ]] || { echo "${KEYS[$i]} failed startup; inspect $LOG_DIR/${KEYS[$i]}.log" >&2; exit 1; }
    done
fi
result=0
for i in 0 1 2; do
    pid="$(cat "$LOG_DIR/${KEYS[$i]}.pid" 2>/dev/null || true)"
    if owned_pid "$pid" "${EXECS[$i]}" && health "$i"; then
        echo "${KEYS[$i]}: healthy (HTTPS ${PORTS[$i]}, PID $pid)"
    else echo "${KEYS[$i]}: stopped or unhealthy"; result=1; fi
done
echo "Desktop capability readiness (including macOS permissions):"
curl --noproxy '*' --silent --show-error --connect-timeout 2 --max-time 15 \
    --cacert "$CA_FILE" --header "@$HEADER" "https://$HEALTH_HOST:8000/health/ready" || result=1
echo
SUCCESS=1
exit "$result"

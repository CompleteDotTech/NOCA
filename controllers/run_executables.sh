#!/bin/bash

# NOCA Controllers Executable Runner
set -e

if [[ "$(uname -s)" == Darwin ]]; then
    exec bash "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/run_macos.sh" "$@"
fi

echo "======================================"
echo "NOCA Controllers Executable Runner"
echo "======================================"
echo ""

# Get script directory
SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
cd "$SCRIPT_DIR"

echo "Working directory: $SCRIPT_DIR"
echo ""

# Function to find executable
find_executable() {
    local name=$1
    if [ -f "dist/$name" ]; then
        echo "dist/$name"
    elif [ -f "$name" ]; then
        echo "$name"
    else
        echo ""
    fi
}

# Check if executables exist
MISSING_EXEC=false
BROWSER_EXEC=$(find_executable "browser_controller")
if [ -z "$BROWSER_EXEC" ]; then
    echo "ERROR: browser_controller not found in dist/ or current directory!"
    MISSING_EXEC=true
else
    echo "Found browser_controller at: $BROWSER_EXEC"
fi

COMPUTER_EXEC=$(find_executable "computer_controller")
if [ -z "$COMPUTER_EXEC" ]; then
    echo "ERROR: computer_controller not found in dist/ or current directory!"
    MISSING_EXEC=true
else
    echo "Found computer_controller at: $COMPUTER_EXEC"
fi

TERMINAL_EXEC=$(find_executable "terminal_controller")
if [ -z "$TERMINAL_EXEC" ]; then
    echo "ERROR: terminal_controller not found in dist/ or current directory!"
    MISSING_EXEC=true
else
    echo "Found terminal_controller at: $TERMINAL_EXEC"
fi

if [ "$MISSING_EXEC" = true ]; then
    echo "Please run ./scripts/build_executables.sh first to create the executables."
    exit 1
fi

# Load environment variables
for env_file in .env config.env config.env.linux; do
    if [ -f "$env_file" ]; then
        echo "Loading environment from $env_file..."
        set -a
        source "$env_file"
        set +a
        break
    fi
done

# Bundle lifecycle checks use fixed ports. Validate before touching running services.
if [[ "${BROWSER_PORT-8001}" != 8001 || "${TERMINAL_PORT-8002}" != 8002 ]]; then
    echo "Bundle requires BROWSER_PORT=8001 and TERMINAL_PORT=8002. Run individual controllers for custom ports." >&2
    exit 2
fi
export TERMINAL_PORT=8002
for variable in BROWSER_HOST TERMINAL_HOST; do
    if [[ ! "${!variable-0.0.0.0}" =~ [^[:space:]] ]]; then
        echo "$variable must be a non-empty host." >&2
        exit 2
    fi
done

if [ "${NOCA_SECURE_CREDENTIALS:-0}" = 1 ]; then
    : "${CREDENTIALS_DIRECTORY:?secure service credentials are missing}"
    export NOCA_SERVICE_CREDENTIAL_FORMAT=sha256-v1
    export NOCA_SERVICE_TLS_KEY_FILE="$CREDENTIALS_DIRECTORY/noca-tls-key"
    test -r "$NOCA_SERVICE_TLS_KEY_FILE" || exit 1
fi

HOST_SETUP_HINT="Run: sudo -E ./noca-host-setup.sh"

find_screenshot_tool() {
    for tool in scrot import xfce4-screenshooter gnome-screenshot maim; do
        if command -v "$tool" >/dev/null 2>&1; then
            echo "$tool"
            return 0
        fi
    done

    return 1
}

has_screenshot_tool() {
    find_screenshot_tool >/dev/null 2>&1
}

has_browser() {
    if [ -n "${BROWSER_EXECUTABLE_PATH:-}" ] && [ -f "$BROWSER_EXECUTABLE_PATH" ]; then
        return 0
    fi

    for candidate in /usr/bin/google-chrome-stable /usr/bin/google-chrome /usr/bin/chromium-browser /usr/bin/chromium /snap/bin/chromium; do
        if [ -f "$candidate" ]; then
            return 0
        fi
    done

    return 1
}

require_runtime_command() {
    local command_name="$1"
    local description="$2"

    if command -v "$command_name" >/dev/null 2>&1; then
        return 0
    fi

    echo "❌ Missing $description: $command_name"
    return 1
}

verify_linux_runtime_prerequisites() {
    if [[ "$OSTYPE" != "linux-gnu"* ]]; then
        return 0
    fi

    echo ""
    echo "Checking Linux runtime prerequisites..."
    echo "---------------------------------------"

    missing=false

    require_runtime_command curl "CDP readiness tool" || missing=true
    require_runtime_command lsof "port inspection tool" || missing=true

    if ! has_browser; then
        echo "❌ Missing Chrome/Chromium executable"
        missing=true
    fi

    if ! has_screenshot_tool; then
        echo "❌ Missing screenshot tool"
        echo "   Need one of: scrot, imagemagick, xfce4-screenshooter, gnome-screenshot, maim"
        missing=true
    fi

    if [ "$missing" = true ]; then
        echo ""
        echo "Linux host prerequisites are not ready."
        echo "$HOST_SETUP_HINT"
        exit 1
    fi

    echo "✓ Linux runtime prerequisites are ready"
}

verify_linux_runtime_prerequisites

# Return the identity of a reachable session bus owned by this user.
linux_desktop_bus_id() {
    local address="$1" reply owner kind identity
    # Discovery must never connect to a remote or automatically created bus.
    case "$address" in unix:*) ;; *) return 1 ;; esac
    [[ "$address" != *';'* ]] || return 1
    reply=$(dbus-send --bus="$address" --print-reply=literal --reply-timeout=2000 \
        --dest=org.freedesktop.DBus /org/freedesktop/DBus \
        org.freedesktop.DBus.GetConnectionUnixUser string:org.freedesktop.DBus 2>/dev/null) || return 1
    read -r kind owner <<< "$reply"
    [[ "$kind" = uint32 && "$owner" = "$UID" ]] || return 1
    reply=$(dbus-send --bus="$address" --print-reply=literal --reply-timeout=2000 \
        --dest=org.freedesktop.DBus /org/freedesktop/DBus \
        org.freedesktop.DBus.GetId 2>/dev/null) || return 1
    identity=${reply//[[:space:]]/}
    [[ "$identity" =~ ^[0-9a-f]{32}$ ]] || return 1
    printf '%s\n' "$identity"
}

configure_linux_session_bus() {
    [[ "$OSTYPE" == linux-gnu* ]] || return 0
    if ! command -v dbus-send >/dev/null 2>&1; then
        echo 'ERROR: dbus-send is required to connect controllers to the desktop session.' >&2
        return 1
    fi
    local identity selected_id="" selected_address="" directory entry display address seen name
    local priority selected_priority=0 ambiguous=false
    local checked_addresses=()
    if [ -n "${DBUS_SESSION_BUS_ADDRESS:-}" ]; then
        if ! linux_desktop_bus_id "$DBUS_SESSION_BUS_ADDRESS" >/dev/null; then
            echo 'ERROR: configured DBUS_SESSION_BUS_ADDRESS is not a reachable session bus owned by this user.' >&2
            return 1
        fi
        export DBUS_SESSION_BUS_ADDRESS
        return 0
    fi
    # Read only this user's processes, and select the bus for the chosen X
    # display. This also supports Xfce's private dbus-launch session bus.
    for directory in /proc/[0-9]*; do
        [ -O "$directory" ] && [ -r "$directory/environ" ] || continue
        display="" address=""
        while IFS= read -r -d '' entry; do
            case "$entry" in
                DISPLAY=*) display=${entry#*=} ;;
                DBUS_SESSION_BUS_ADDRESS=*) address=${entry#*=} ;;
            esac
        done 2>/dev/null < "$directory/environ" || continue
        [ -n "$display" ] && [ -n "$address" ] || continue
        # Treat the common :N and :N.0 spellings as the same display.
        [[ "${display%.0}" = "${DISPLAY%.0}" ]] || continue
        # A desktop session manager is authoritative. Applications such as
        # Chromium can use a different bus despite sharing the same display.
        IFS= read -r name 2>/dev/null < "$directory/comm" || continue
        priority=1
        case "$name" in
            gnome-session*|gnome-shell|xfce4-session|startplasma*|plasmashell|mate-session|cinnamon-sessio*|lxsession|lxqt-session)
                priority=2 ;;
        esac
        [ "$priority" -ge "$selected_priority" ] || continue
        if [ "$priority" -gt "$selected_priority" ]; then
            selected_priority=$priority selected_id="" selected_address="" ambiguous=false
        fi
        seen=false
        for entry in "${checked_addresses[@]:-}"; do
            if [ "$entry" = "$priority:$address" ]; then seen=true; break; fi
        done
        [ "$seen" = true ] && continue
        checked_addresses+=("$priority:$address")
        identity=$(linux_desktop_bus_id "$address") || continue
        if [ -n "$selected_id" ] && [ "$selected_id" != "$identity" ]; then
            ambiguous=true
        fi
        selected_id=$identity selected_address=$address
    done
    if [ "$ambiguous" = true ]; then
        echo 'ERROR: multiple desktop session buses match DISPLAY; set DBUS_SESSION_BUS_ADDRESS explicitly.' >&2
        return 1
    fi
    if [ -z "$selected_address" ]; then
        echo 'ERROR: no reachable desktop session bus found for DISPLAY; log in to the desktop or set DBUS_SESSION_BUS_ADDRESS explicitly.' >&2
        return 1
    fi
    export DBUS_SESSION_BUS_ADDRESS="$selected_address"
    echo 'Connected to the existing desktop session bus.'
}

configure_linux_desktop_env() {
    if [[ "$OSTYPE" != "linux-gnu"* ]]; then
        return 0
    fi

    display_is_available() {
        local candidate="$1"

        if command -v xdpyinfo >/dev/null 2>&1; then
            if [ -n "$XAUTHORITY" ]; then
                DISPLAY="$candidate" XAUTHORITY="$XAUTHORITY" xdpyinfo >/dev/null 2>&1
            elif [ -f "$HOME/.Xauthority" ]; then
                DISPLAY="$candidate" XAUTHORITY="$HOME/.Xauthority" xdpyinfo >/dev/null 2>&1
            else
                DISPLAY="$candidate" env -u XAUTHORITY xdpyinfo >/dev/null 2>&1
            fi
            return $?
        fi

        local display_num="${candidate#:}"
        display_num="${display_num%%.*}"
        [ -S "/tmp/.X11-unix/X${display_num}" ]
    }

    add_display_candidate() {
        local candidate="$1"

        if [ -z "$candidate" ]; then
            return 0
        fi

        case " $DISPLAY_CANDIDATES " in
            *" $candidate "*) return 0 ;;
        esac

        DISPLAY_CANDIDATES="$DISPLAY_CANDIDATES $candidate"
    }

    DISPLAY_CANDIDATES=""
    add_display_candidate "$DISPLAY"
    add_display_candidate "$VNC_DISPLAY"
    add_display_candidate ":1"
    add_display_candidate ":0"

    selected_display=""
    for candidate in $DISPLAY_CANDIDATES; do
        if display_is_available "$candidate"; then
            selected_display="$candidate"
            break
        fi
    done

    # Ensure DISPLAY and XAUTHORITY are set before starting Chromium or screenshot tools.
    if [ -n "$selected_display" ]; then
        if [ "$DISPLAY" != "$selected_display" ]; then
            echo "Setting DISPLAY=$selected_display (detected active X display)"
        fi
        export DISPLAY="$selected_display"
    elif [ -z "$DISPLAY" ]; then
        export DISPLAY=:1
        echo "Setting DISPLAY=:1 (default for VNC; active display probe failed)"
    else
        echo "Warning: DISPLAY=$DISPLAY did not pass active display probe; continuing with configured value"
    fi

    if [ -z "$XAUTHORITY" ]; then
        export XAUTHORITY="$HOME/.Xauthority"
        echo "Setting XAUTHORITY=$XAUTHORITY"
    fi

    # Allow local X11 connections (for screenshot tools and Chromium)
    if command -v xhost &> /dev/null; then
        xhost +local: 2>/dev/null || true
    fi

    echo "X11 Configuration: DISPLAY=$DISPLAY, XAUTHORITY=$XAUTHORITY"
}

configure_linux_desktop_env
configure_linux_session_bus || exit 1

# Linux-only: enforce single-owner persistent Chromium and connect via local CDP
if [[ "$OSTYPE" == "linux-gnu"* ]]; then
    # Prevent proxy interception of localhost CDP traffic
    unset http_proxy https_proxy all_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY
    export NO_PROXY=127.0.0.1,localhost
    export no_proxy=127.0.0.1,localhost

    CDP_HOST="${CDP_HOST:-127.0.0.1}"
    CDP_PORT="${CDP_PORT:-35427}"
    export BROWSER_CDP_URL="http://${CDP_HOST}:${CDP_PORT}"
    echo "Using persistent Chromium CDP URL: $BROWSER_CDP_URL"

    # Resolve launcher script path
    CHROME_LAUNCHER=""
    if [ -x "$SCRIPT_DIR/launch-persistent-chromium.sh" ]; then
        CHROME_LAUNCHER="$SCRIPT_DIR/launch-persistent-chromium.sh"
    elif [ -x "$SCRIPT_DIR/browser_controller/launch-persistent-chromium.sh" ]; then
        CHROME_LAUNCHER="$SCRIPT_DIR/browser_controller/launch-persistent-chromium.sh"
    fi

    if [ -z "$CHROME_LAUNCHER" ]; then
        echo "❌ launch-persistent-chromium.sh not found"
        exit 1
    fi

    export NOCA_BROWSER_ROOT="${NOCA_BROWSER_ROOT:-$HOME/.noca-browsers}"
    export BROWSER_USER_DATA_DIR="${BROWSER_USER_DATA_DIR:-$NOCA_BROWSER_ROOT/profile/default}"
    export BROWSER_CDP_LAUNCHER="$CHROME_LAUNCHER"

    mkdir -p "$SCRIPT_DIR/logs"

    # Start persistent Chromium only if CDP is not already listening
    if ! lsof -Pi :"$CDP_PORT" -sTCP:LISTEN -t >/dev/null 2>&1; then
        echo "Starting persistent Chromium on ${CDP_HOST}:${CDP_PORT}..."
        "$CHROME_LAUNCHER" \
            --remote-debugging-address="$CDP_HOST" \
            --remote-debugging-port="$CDP_PORT" \
            about:blank > "$SCRIPT_DIR/logs/chromium.log" 2>&1 &
        CHROMIUM_PID=$!

        # Minimize persistent Chromium window if GUI tools are available
        if command -v xdotool >/dev/null 2>&1; then
            sleep 1
            CHROME_WIN_ID=$(xdotool search --onlyvisible --pid "$CHROMIUM_PID" 2>/dev/null | head -1 || true)
            if [ -n "$CHROME_WIN_ID" ]; then
                xdotool windowminimize "$CHROME_WIN_ID" 2>/dev/null || true
                echo "Minimized persistent Chromium window (pid $CHROMIUM_PID)"
            else
                echo "Persistent Chromium window not found for minimization"
            fi
        fi
    else
        echo "Persistent Chromium already listening on port $CDP_PORT"
    fi

    echo "Waiting for Chromium CDP readiness..."
    CDP_READY=false
    for i in $(seq 1 30); do
        if curl -fsS "http://${CDP_HOST}:${CDP_PORT}/json/version" >/dev/null 2>&1; then
            CDP_READY=true
            break
        fi
        if [ -n "${CHROMIUM_PID:-}" ] && ! kill -0 "$CHROMIUM_PID" 2>/dev/null; then
            echo "❌ Chromium exited before CDP became ready (PID: $CHROMIUM_PID)"
            tail -n 100 "$SCRIPT_DIR/logs/chromium.log" 2>/dev/null || true
            exit 1
        fi
        sleep 1
    done

    if [ "$CDP_READY" != true ]; then
        echo "❌ Chromium CDP did not become ready on ${CDP_HOST}:${CDP_PORT}"
        tail -n 100 "$SCRIPT_DIR/logs/chromium.log" 2>/dev/null || true
        exit 1
    fi

    echo "✓ Chromium CDP is ready"
fi

ensure_screenshot_tool() {
    if [[ "$OSTYPE" != "linux-gnu"* ]]; then
        return 0
    fi

    screenshot_tool="$(find_screenshot_tool || true)"
    if [ -n "$screenshot_tool" ]; then
        echo "✓ Found screenshot tool: $screenshot_tool"
    else
        echo "❌ No screenshot tool found."
        echo "   Install one of: scrot, imagemagick, xfce4-screenshooter, gnome-screenshot, maim"
        echo "   $HOST_SETUP_HINT"
        exit 1
    fi
}

ensure_screenshot_tool

# Configure temp directories
echo ""
echo "Configuring temp directories..."
echo "-------------------------------"
export TMPDIR="${TMPDIR:-/tmp}"
export TEMP="${TEMP:-/tmp}"
export TMP="${TMP:-/tmp}"
echo "✓ Temp directories configured"

# Create logs directory if it doesn't exist
mkdir -p "$SCRIPT_DIR/logs"
export NOCA_SERVICE_AUTH_TOKEN_FILE="${NOCA_SERVICE_AUTH_TOKEN_FILE:-$SCRIPT_DIR/service-auth-token}"
export NOCA_SERVICE_TLS_CERT_FILE="${NOCA_SERVICE_TLS_CERT_FILE:-}"
export NOCA_SERVICE_TLS_KEY_FILE="${NOCA_SERVICE_TLS_KEY_FILE:-}"
SERVICE_TLS_SCHEME="https"
if [ -z "$NOCA_SERVICE_TLS_CERT_FILE" ] || [ -z "$NOCA_SERVICE_TLS_KEY_FILE" ]; then
    echo "ERROR: NOCA_SERVICE_TLS_CERT_FILE and NOCA_SERVICE_TLS_KEY_FILE are required." >&2
    exit 1
fi
START_MODE="${NOCA_EXECUTABLE_START_MODE:-${NOCA_START_MODE:-background}}"
export COMPUTER_INTERACTION_PORT=8000

echo "Starting services..."
echo "Service start mode: $START_MODE"
echo ""

terminate_pid() {
    local pid=$1
    local label=$2

    if [ -z "$pid" ] || ! kill -0 "$pid" 2>/dev/null; then
        return 0
    fi

    echo "  Stopping $label (PID: $pid)..."
    kill -TERM "$pid" 2>/dev/null || true

    for _ in $(seq 1 20); do
        if ! kill -0 "$pid" 2>/dev/null; then
            return 0
        fi
        sleep 0.25
    done

    echo "  Force stopping $label (PID: $pid)..."
    kill -KILL "$pid" 2>/dev/null || true
}

process_matches_noca_service() {
    local pid=$1
    local executable_path=$2
    local executable_name
    local args

    executable_name="$(basename "$executable_path")"
    args="$(ps -p "$pid" -o args= 2>/dev/null || true)"

    # An upgrade replaces the legacy controller on the same desktop port.
    if [[ "$executable_name" == "computer_controller" && "$args" =~ (^|/)computer-use-service([[:space:]]|$) ]]; then
        return 0
    fi
    [[ "$args" == *"$executable_path"* || "$args" == *"$executable_name"* || "$args" == *"$SCRIPT_DIR"* ]]
}

stop_existing_service() {
    local service_name=$1
    local executable_path=$2
    local service_key=$3
    local port=$4
    local pid_file="$SCRIPT_DIR/logs/${service_key}.pid"
    local pid

    echo "Checking for existing $service_name processes..."

    if [ -f "$pid_file" ]; then
        pid="$(cat "$pid_file" 2>/dev/null || true)"
        terminate_pid "$pid" "$service_name from pid file"
        rm -f "$pid_file"
    fi

    if command -v pgrep >/dev/null 2>&1; then
        for pid in $(pgrep -f -- "$executable_path" 2>/dev/null || true); do
            terminate_pid "$pid" "$service_name executable"
        done
    fi

    if command -v lsof >/dev/null 2>&1; then
        for pid in $(lsof -ti :"$port" -sTCP:LISTEN 2>/dev/null || true); do
            if process_matches_noca_service "$pid" "$executable_path"; then
                terminate_pid "$pid" "$service_name on port $port"
            else
                echo "❌ Port $port is already used by a non-NOCA process (PID: $pid)"
                ps -p "$pid" -o pid=,args= 2>/dev/null || true
                exit 1
            fi
        done
    fi
}

# Function to start service in new terminal
start_service() {
    local service_name=$1
    local executable_path=$2
    local service_key=$3
    local port=$4
    
    echo "Starting $service_name on port $port..."
    echo "  Using DISPLAY=$DISPLAY, XAUTHORITY=$XAUTHORITY"

    if [ "$START_MODE" = "background" ]; then
        echo "Running $service_name in background..."
        nohup env DISPLAY="$DISPLAY" XAUTHORITY="$XAUTHORITY" NOCA_SERVICE_AUTH_TOKEN_FILE="$NOCA_SERVICE_AUTH_TOKEN_FILE" "$executable_path" > "$SCRIPT_DIR/logs/${service_key}.log" 2>&1 &
        echo $! > "$SCRIPT_DIR/logs/${service_key}.pid"
        echo "  Started $service_name in background (PID: $(cat "$SCRIPT_DIR/logs/${service_key}.pid"))"
        echo "  Log: $SCRIPT_DIR/logs/${service_key}.log"
        return 0
    fi
    
    # Use xterm if available, otherwise run in background
    if command -v xterm &> /dev/null; then
        # Start xterm in background with explicit DISPLAY and XAUTHORITY
        env DISPLAY="$DISPLAY" XAUTHORITY="$XAUTHORITY" NOCA_SERVICE_AUTH_TOKEN_FILE="$NOCA_SERVICE_AUTH_TOKEN_FILE" \
            xterm -title "$service_name" -geometry 120x30 -e env \
            DISPLAY="$DISPLAY" \
            XAUTHORITY="$XAUTHORITY" \
            NOCA_SERVICE_AUTH_TOKEN_FILE="$NOCA_SERVICE_AUTH_TOKEN_FILE" \
            "$executable_path" &
        
        # Use xdotool to minimize the window if available
        if command -v xdotool &> /dev/null; then
            sleep 1
            WIN_ID=$(timeout 5s xdotool search --sync --name "$service_name" 2>/dev/null | head -1 || true)
            if [ -n "$WIN_ID" ]; then
                xdotool windowminimize "$WIN_ID" 2>/dev/null || true
                echo "  Started and minimized $service_name"
            else
                echo "  Started $service_name (window not found for minimization)"
            fi
        else
            echo "  Started $service_name (install xdotool to auto-minimize)"
        fi
    else
        # Fallback: run in background without terminal with explicit DISPLAY and XAUTHORITY
        echo "No xterm found, running $service_name in background..."
        nohup env DISPLAY="$DISPLAY" XAUTHORITY="$XAUTHORITY" NOCA_SERVICE_AUTH_TOKEN_FILE="$NOCA_SERVICE_AUTH_TOKEN_FILE" "$executable_path" > "$SCRIPT_DIR/logs/${service_key}.log" 2>&1 &
        echo $! > "$SCRIPT_DIR/logs/${service_key}.pid"
    fi
}

# Start all services
stop_existing_service "Browser Controller" "$SCRIPT_DIR/$BROWSER_EXEC" "browser_controller" 8001
start_service "Browser Controller" "$SCRIPT_DIR/$BROWSER_EXEC" "browser_controller" 8001
sleep 2
stop_existing_service "Computer Controller" "$SCRIPT_DIR/$COMPUTER_EXEC" "computer_controller" 8000
start_service "Computer Controller" "$SCRIPT_DIR/$COMPUTER_EXEC" "computer_controller" 8000
sleep 2
stop_existing_service "Terminal Controller" "$SCRIPT_DIR/$TERMINAL_EXEC" "terminal_controller" 8002
start_service "Terminal Controller" "$SCRIPT_DIR/$TERMINAL_EXEC" "terminal_controller" 8002
sleep 2

echo ""
echo "======================================"
echo "Services are starting..."
echo "======================================"
echo ""
echo "Waiting 5 seconds for services to initialize..."
sleep 5

echo ""
echo "Service Status:"
echo "------------------------"

# Check if services are listening
if lsof -Pi :8001 -sTCP:LISTEN -t >/dev/null 2>&1; then
    echo "✓ Browser Use is listening on port 8001"
else
    echo "✗ Browser Use is not listening on port 8001"
fi

if lsof -Pi :8000 -sTCP:LISTEN -t >/dev/null 2>&1; then
    echo "✓ Computer Interaction is listening on port 8000"
else
    echo "✗ Computer Interaction is not listening on port 8000"
fi

if lsof -Pi :8002 -sTCP:LISTEN -t >/dev/null 2>&1; then
    echo "✓ Terminal Use is listening on port 8002"
else
    echo "✗ Terminal Use is not listening on port 8002"
fi

echo ""
echo "API Documentation:"
echo "  Browser Use:  $SERVICE_TLS_SCHEME://localhost:8001/docs"
echo "  Computer Interaction: https://localhost:8000/docs"
echo "  Terminal Use: $SERVICE_TLS_SCHEME://localhost:8002/docs"
echo ""
if [ "$START_MODE" = "background" ]; then
    echo "Services are running in background."
    echo "Logs: $SCRIPT_DIR/logs/{browser_controller,computer_controller,terminal_controller}.log"
    echo "To stop: kill the PIDs in $SCRIPT_DIR/logs/*.pid or run pkill for the service executables."
else
    echo "Services are running in separate windows."
    echo "To stop: Close each window or kill the processes."
fi
echo ""

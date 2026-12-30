#!/bin/bash

# NOCA Controllers Start Script - Matching Windows version
set -e

echo "======================================"
echo "NOCA Controllers Start Script"
echo "======================================"
echo ""

# Get script directory
SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
cd "$SCRIPT_DIR"

echo "Working directory: $SCRIPT_DIR"
    echo ""

# Check if virtual environment exists
    if [ ! -d "venv" ]; then
        echo "ERROR: Virtual environment not found!"
    echo "Please run ./setup.sh first."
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

# The browser health check uses the default port.
if [[ "${BROWSER_PORT-8001}" != 8001 ]]; then
    echo "This script requires BROWSER_PORT=8001. Run the browser launcher directly for custom ports." >&2
    exit 2
fi
if [[ ! "${BROWSER_HOST-0.0.0.0}" =~ [^[:space:]] ]]; then
    echo "BROWSER_HOST must be a non-empty host." >&2
    exit 2
fi

if [ -z "${NOCA_SERVICE_TLS_CERT_FILE:-}" ] || [ -z "${NOCA_SERVICE_TLS_KEY_FILE:-}" ]; then
    echo "ERROR: NOCA_SERVICE_TLS_CERT_FILE and NOCA_SERVICE_TLS_KEY_FILE are required."
    exit 1
fi

# Create logs directory if it doesn't exist
export NOCA_SERVICE_AUTH_TOKEN_FILE="${NOCA_SERVICE_AUTH_TOKEN_FILE:-$SCRIPT_DIR/service-auth-token}"
export COMPUTER_INTERACTION_PORT=8000
mkdir -p "$SCRIPT_DIR/logs"
START_MODE="${NOCA_START_MODE:-terminal}"

# Preserve an existing XAUTHORITY when the caller is using an existing VNC/X11 session.
export XAUTHORITY="${XAUTHORITY:-$HOME/.Xauthority}"
if [ ! -f "$XAUTHORITY" ]; then
    touch "$XAUTHORITY"
    chmod 600 "$XAUTHORITY"
    xauth add :1 . $(mcookie)
fi

echo "Starting services..."
echo ""

# Function to start service in new terminal
start_service() {
    local service_name=$1
    local service_dir=$2
    local port=$3
    local entrypoint=${4:-run_server.py}
    local working_dir="$SCRIPT_DIR/$service_dir"
    local command=("$SCRIPT_DIR/venv/bin/python" "$entrypoint")
    if [ "$service_dir" = "computer_controller" ]; then
        working_dir="$SCRIPT_DIR"
        command=("$SCRIPT_DIR/venv/bin/python" -m computer_controller.run_server)
    fi
    
    echo "Starting $service_name on port $port..."
    
    # Check if the service directory exists
    if [ ! -d "$SCRIPT_DIR/$service_dir" ]; then
        echo "ERROR: Service directory $SCRIPT_DIR/$service_dir does not exist!"
        return 1
    fi

    if [ "$START_MODE" = "background" ]; then
        echo "Running $service_name in background..."
        (cd "$working_dir" && exec "${command[@]}" > "$SCRIPT_DIR/logs/${service_dir}.log" 2>&1) &
        echo $! > "$SCRIPT_DIR/logs/${service_dir}.pid"
        echo "  Started $service_name in background (PID: $(cat "$SCRIPT_DIR/logs/${service_dir}.pid"))"
        echo "  Log: $SCRIPT_DIR/logs/${service_dir}.log"
        return 0
    fi
    
    # Use xterm since it's always available
    if command -v xterm &> /dev/null; then
        # Start xterm in background
        (cd "$working_dir" && exec xterm -title "$service_name" -geometry 120x30 -e "${command[@]}") &
        
        # Use xdotool to minimize the window (based on https://askubuntu.com/questions/1200760)
        if command -v xdotool &> /dev/null; then
            # Wait for the window to appear and minimize it
            xdotool windowminimize $(xdotool search --sync --name "$service_name" | head -1) 2>/dev/null
            echo "  Started and minimized $service_name"
        else
            echo "  Started $service_name (install xdotool to auto-minimize)"
        fi
    else
        # Fallback: run in background without terminal
        echo "No xterm found, running $service_name in background..."
        (cd "$working_dir" && exec "${command[@]}" > "$SCRIPT_DIR/logs/${service_dir}.log" 2>&1) &
    fi
}

# Start all services
start_service "Browser Use" "browser_controller" 8001 "launcher.py"
sleep 1  # Small delay between launches to ensure window titles are set
start_service "Computer Interaction" "computer_controller" 8000
sleep 1
start_service "Terminal Use" "terminal_controller" 8002 # Also in interactive mode
sleep 1

echo ""
echo "======================================"
echo "Services are starting..."
echo "======================================"
echo ""

# Check which services actually started
echo "Checking which services are starting..."
sleep 2
pgrep -af "browser_controller|computer_controller|terminal_controller" || echo "No service processes found yet"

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
    echo "  Browser Use:  https://localhost:8001/docs"
    echo "  Computer Interaction: https://localhost:8000/docs"
    echo "  Terminal Use: https://localhost:8002/docs"
    echo ""
if [ "$START_MODE" = "background" ]; then
    echo "Services are running in background."
    echo "Logs: $SCRIPT_DIR/logs/{browser_controller,computer_controller,terminal_controller}.log"
    echo "To stop: ./stop.sh"
else
    echo "Services are running in separate windows."
    echo "To stop: Close each window or press Ctrl+C in each window."
fi
    echo ""

#!/bin/bash

# NOCA Controllers Setup Script
# This script installs all requirements for browser_controller, computer_controller, and terminal_controller services

set -e  # Exit on error

echo "======================================"
echo "NOCA Controllers Setup Script"
echo "======================================"
echo ""

# Load environment variables from .env file if it exists
if [ -f ".env" ]; then
    echo "Loading environment variables from .env..."
    set -a  # automatically export all variables
    source .env
    set +a
elif [ -f "config.env" ]; then
    echo "Loading environment variables from config.env..."
    set -a
    source config.env
    set +a
fi

# Check for important environment variables
# Get script directory
SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
cd "$SCRIPT_DIR"

echo "Working directory: $SCRIPT_DIR"

# Verify service directories exist
if [ ! -d "browser_controller" ] || [ ! -d "computer_controller" ] || [ ! -d "terminal_controller" ]; then
    echo "ERROR: Service directories not found!"
    echo "Make sure you're running this from the noca-services directory"
    exit 1
fi

# Function to check Python version
check_python_version() {
    local python_cmd=$1
    if command -v $python_cmd >/dev/null 2>&1; then
        if $python_cmd --version >/dev/null 2>&1; then
            local version=$($python_cmd --version 2>&1)
            # Extract major and minor version
            if [[ "$version" =~ Python\ ([0-9]+)\.([0-9]+) ]]; then
                local major=${BASH_REMATCH[1]}
                local minor=${BASH_REMATCH[2]}
                # Check if Python 3.11 or higher
                if [ "$major" -eq 3 ] && [ "$minor" -ge 11 ]; then
                    echo "$python_cmd"
                    return 0
                fi
            fi
        fi
    fi
    return 1
}

# Python 3.11+ detection
echo "Checking for Python 3.11 or higher..."
PYTHON_CMD=""

# Check whether a Python command was provided.
if [ ! -z "$PYTHON_CMD" ]; then
    echo "Checking provided Python command: $PYTHON_CMD"
    if check_python_version "$PYTHON_CMD"; then
        VERSION=$($PYTHON_CMD --version 2>&1)
        echo "✓ Found: $VERSION"
    else
        echo "⚠️  Provided Python command doesn't meet version requirement"
        PYTHON_CMD=""
    fi
fi

# If not provided or invalid, try to find Python 3.11+
if [ -z "$PYTHON_CMD" ]; then
    # Try specific versions first (3.11, 3.12, 3.13, etc.)
    for cmd in python3.11 python3.12 python3.13 python3.14; do
        if check_python_version "$cmd"; then
            PYTHON_CMD="$cmd"
            VERSION=$($PYTHON_CMD --version 2>&1)
            echo "✓ Found: $VERSION"
            break
        fi
    done
fi

# Try generic python3/python if specific versions not found
if [ -z "$PYTHON_CMD" ]; then
    for cmd in python3 python; do
        if check_python_version "$cmd"; then
            PYTHON_CMD="$cmd"
            VERSION=$($PYTHON_CMD --version 2>&1)
            echo "✓ Found: $VERSION"
            break
        fi
    done
fi

# If no Python 3.11+ found
if [ -z "$PYTHON_CMD" ]; then
    echo ""
    echo "❌ Python 3.11 or higher is required but not found!"
    echo ""
    echo "The browser-use package requires Python 3.11+"
    echo ""
    
    # Platform-specific installation instructions
    if [[ "$OSTYPE" == "linux-gnu"* ]]; then
        echo "To install Python 3.11 on Linux:"
        echo ""
        echo "For Ubuntu/Debian:"
        echo "  sudo apt update"
        echo "  sudo apt install software-properties-common"
        echo "  sudo add-apt-repository ppa:deadsnakes/ppa"
        echo "  sudo apt install python3.11 python3.11-venv"
        echo ""
        echo "For RHEL/CentOS/Fedora:"
        echo "  sudo dnf install python3.11"
        echo ""
        echo "For other distributions, check your package manager."
    elif [[ "$OSTYPE" == "darwin"* ]]; then
        echo "To install Python 3.11 on macOS:"
        echo "  brew install python@3.11"
        echo ""
        echo "Or download from: https://www.python.org/downloads/"
    elif [[ "$OSTYPE" == "msys" || "$OSTYPE" == "win32" || "$OSTYPE" == "cygwin" ]]; then
        if command -v winget >/dev/null 2>&1; then
            echo "🔧 Installing Python 3.11 with winget..."
            echo ""
            
            echo "Running: winget install Python.Python.3.11"
            if winget install Python.Python.3.11; then
                echo ""
                echo "✅ Python installation completed!"
                echo "⚠️  IMPORTANT: Please restart your terminal now and run this script again"
                echo "   (This is needed for PATH changes to take effect)"
                exit 0
            else
                echo ""
                echo "❌ Winget installation failed"
            fi
        fi
        echo ""
        echo "Please install Python 3.11+ manually:"
        echo "1. Go to: https://www.python.org/downloads/"
        echo "2. Download Python 3.11 or higher for Windows"
        echo "3. Run installer and CHECK 'Add Python to PATH'"
        echo "4. Restart your terminal"
        echo "5. Run this script again"
    fi
    
    exit 1
fi

# CI images install OS packages before activating custom native libraries.
if [ "${SKIP_SYSTEM_DEPENDENCIES:-0}" = 1 ]; then
    echo "Skipping system package installation; using preinstalled dependencies."
else
# Install system dependencies for GUI automation BEFORE creating virtual environment
echo ""
echo "Installing system dependencies..."
echo "---------------------------------"

# Get Python version for tkinter installation
PY_VERSION=$($PYTHON_CMD -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')")
echo "Installing tkinter for Python $PY_VERSION..."

# Install tkinter for pyautogui/MouseInfo support
if [[ "$OSTYPE" == "linux-gnu"* ]]; then
    echo "Installing tkinter for GUI automation support..."
    
    # Detect distribution
    if [ -f /etc/os-release ]; then
        . /etc/os-release
        DIST_ID="${ID,,}"  # Convert to lowercase
        
        if [[ "$DIST_ID" == "ubuntu" || "$DIST_ID" == "debian" ]]; then
            echo "Detected Ubuntu/Debian, installing python3-tk..."
            if command -v sudo >/dev/null 2>&1; then
                sudo apt-get update >/dev/null 2>&1
                # Try version-specific package first
                if sudo apt-get install -y python${PY_VERSION}-tk 2>/dev/null; then
                    echo "✓ Installed Python ${PY_VERSION} tkinter"
                else
                    # Fallback to generic package
                    sudo apt-get install -y python3-tk python3-dev
                fi
            else
                apt-get update >/dev/null 2>&1
                apt-get install -y python${PY_VERSION}-tk || apt-get install -y python3-tk python3-dev
            fi
        elif [[ "$DIST_ID" == "rhel" || "$DIST_ID" == "centos" || "$DIST_ID" == "rocky" || "$DIST_ID" == "almalinux" || "$DIST_ID" == "fedora" || "$DIST_ID" == "ol" ]]; then
            echo "Detected RHEL-based system, installing python3-tkinter..."
            if command -v sudo >/dev/null 2>&1; then
                # Try version-specific package first
                if sudo dnf install -y python${PY_VERSION}-tkinter 2>/dev/null || sudo yum install -y python${PY_VERSION}-tkinter 2>/dev/null; then
                    echo "✓ Installed Python ${PY_VERSION} tkinter"
                else
                    # Fallback to generic package
                    sudo dnf install -y python3-tkinter python3-devel || sudo yum install -y python3-tkinter python3-devel
                fi
            else
                dnf install -y python${PY_VERSION}-tkinter || yum install -y python${PY_VERSION}-tkinter || \
                dnf install -y python3-tkinter python3-devel || yum install -y python3-tkinter python3-devel
            fi
        else
            echo "Unknown Linux distribution: $DIST_ID"
            echo "Please install tkinter manually for Python $PY_VERSION"
        fi
    fi
    echo "✓ System dependencies installed"
elif [[ "$OSTYPE" == "darwin"* ]]; then
    echo "Installing tkinter for GUI automation support..."
    if command -v brew >/dev/null 2>&1; then
        echo "Installing python-tk@$PY_VERSION via Homebrew..."
        brew install python-tk@$PY_VERSION
    else
        echo "⚠️  Homebrew not found. Please install tkinter manually:"
        echo "1. Install Homebrew from https://brew.sh"
        echo "2. Then run: brew install python-tk@$PY_VERSION"
    fi
    echo "✓ System dependencies installed"
fi

# Install xfce4-screenshooter for screenshot support on Linux
if [[ "$OSTYPE" == "linux-gnu"* ]]; then
    echo ""
    echo "Installing xfce4-screenshooter for screenshot support..."
    
    if [ -f /etc/os-release ]; then
        . /etc/os-release
        DIST_ID="${ID,,}"  # Convert to lowercase
        
        if [[ "$DIST_ID" == "ubuntu" || "$DIST_ID" == "debian" ]]; then
            if command -v sudo >/dev/null 2>&1; then
                sudo apt-get install -y xfce4-screenshooter
            else
                apt-get install -y xfce4-screenshooter
            fi
            echo "✓ Installed xfce4-screenshooter for screenshots"
        elif [[ "$DIST_ID" == "rhel" || "$DIST_ID" == "centos" || "$DIST_ID" == "rocky" || "$DIST_ID" == "almalinux" || "$DIST_ID" == "fedora" || "$DIST_ID" == "ol" ]]; then
            if command -v sudo >/dev/null 2>&1; then
                sudo dnf install -y xfce4-screenshooter || sudo yum install -y xfce4-screenshooter
            else
                dnf install -y xfce4-screenshooter || yum install -y xfce4-screenshooter
            fi
            echo "✓ Installed xfce4-screenshooter for screenshots"
        fi
    fi
fi

# Install terminal emulator for start script (Linux only)
if [[ "$OSTYPE" == "linux-gnu"* ]]; then
    echo ""
    echo "Checking for terminal emulators..."
    
    # Check if any terminal emulator is already installed
    TERMINAL_FOUND=false
    for term in gnome-terminal xterm konsole terminator; do
        if command -v $term >/dev/null 2>&1; then
            echo "✓ Found terminal emulator: $term"
            TERMINAL_FOUND=true
            break
        fi
    done
    
    if [ "$TERMINAL_FOUND" = false ]; then
        echo "No terminal emulator found. Installing xterm..."
        
        if [ -f /etc/os-release ]; then
            . /etc/os-release
            DIST_ID="${ID,,}"  # Convert to lowercase
            
            if [[ "$DIST_ID" == "ubuntu" || "$DIST_ID" == "debian" ]]; then
                if command -v sudo >/dev/null 2>&1; then
                    sudo apt-get update >/dev/null 2>&1
                    sudo apt-get install -y xterm
                else
                    apt-get update >/dev/null 2>&1
                    apt-get install -y xterm
                fi
                echo "✓ Installed xterm terminal emulator"
            elif [[ "$DIST_ID" == "rhel" || "$DIST_ID" == "centos" || "$DIST_ID" == "rocky" || "$DIST_ID" == "almalinux" || "$DIST_ID" == "fedora" || "$DIST_ID" == "ol" ]]; then
                if command -v sudo >/dev/null 2>&1; then
                    sudo dnf install -y xterm || sudo yum install -y xterm
                else
                    dnf install -y xterm || yum install -y xterm
                fi
                echo "✓ Installed xterm terminal emulator"
            else
                echo "⚠️  Could not install terminal emulator automatically for $DIST_ID"
                echo "   Please install one manually: apt/dnf/yum install xterm"
                echo "   The start script will fall back to background mode if no terminal is found"
            fi
        fi
    fi
fi

# Install wmctrl for window management (used by start script)
if [[ "$OSTYPE" == "linux-gnu"* ]]; then
    if ! command -v wmctrl &> /dev/null; then
        echo ""
        echo "Installing wmctrl for window management..."
        
        if [ -f /etc/os-release ]; then
            . /etc/os-release
            DIST_ID="${ID,,}"  # Convert to lowercase
            
            if [[ "$DIST_ID" == "ubuntu" || "$DIST_ID" == "debian" ]]; then
                if command -v sudo >/dev/null 2>&1; then
                    sudo apt-get install -y wmctrl
                else
                    apt-get install -y wmctrl
                fi
                echo "✓ Installed wmctrl"
            elif [[ "$DIST_ID" == "rhel" || "$DIST_ID" == "centos" || "$DIST_ID" == "rocky" || "$DIST_ID" == "almalinux" || "$DIST_ID" == "fedora" || "$DIST_ID" == "ol" ]]; then
                if command -v sudo >/dev/null 2>&1; then
                    sudo dnf install -y wmctrl || sudo yum install -y wmctrl
                else
                    dnf install -y wmctrl || yum install -y wmctrl
                fi
                echo "✓ Installed wmctrl"
            fi
        fi
    fi
fi

# Install xdotool for window management (used by start script)
if [[ "$OSTYPE" == "linux-gnu"* ]]; then
    if ! command -v xdotool &> /dev/null; then
        echo ""
        echo "Installing xdotool for window management..."
        
        if [ -f /etc/os-release ]; then
            . /etc/os-release
            DIST_ID="${ID,,}"  # Convert to lowercase
            
            if [[ "$DIST_ID" == "ubuntu" || "$DIST_ID" == "debian" ]]; then
                if command -v sudo >/dev/null 2>&1; then
                    sudo apt-get install -y xdotool
                else
                    apt-get install -y xdotool
                fi
                echo "✓ Installed xdotool"
            elif [[ "$DIST_ID" == "rhel" || "$DIST_ID" == "centos" || "$DIST_ID" == "rocky" || "$DIST_ID" == "almalinux" || "$DIST_ID" == "fedora" || "$DIST_ID" == "ol" ]]; then
                if command -v sudo >/dev/null 2>&1; then
                    sudo dnf install -y xdotool || sudo yum install -y xdotool
                else
                    dnf install -y xdotool || yum install -y xdotool
                fi
                echo "✓ Installed xdotool"
            fi
        fi
    fi
fi

# Create virtual environment
echo ""
echo "Setting up virtual environment..."
echo "--------------------------------"

if [[ "$OSTYPE" == "linux-gnu"* ]] && [ -f /etc/os-release ]; then
    . /etc/os-release
    DIST_ID="${ID,,}"

    if [[ "$DIST_ID" == "ubuntu" || "$DIST_ID" == "debian" ]]; then
        echo "Ensuring venv support for Python $PY_VERSION..."
        if command -v sudo >/dev/null 2>&1; then
            sudo apt-get update >/dev/null 2>&1
            sudo apt-get install -y python${PY_VERSION}-venv || sudo apt-get install -y python3-venv
        else
            apt-get update >/dev/null 2>&1
            apt-get install -y python${PY_VERSION}-venv || apt-get install -y python3-venv
        fi
    fi
fi

fi  # SKIP_SYSTEM_DEPENDENCIES

if [ -d "venv" ]; then
    echo "Virtual environment already exists, removing old one..."
    rm -rf venv
fi

echo "Creating new virtual environment with $PYTHON_CMD..."
$PYTHON_CMD -m venv venv --system-site-packages

# Activate virtual environment
echo "Activating virtual environment..."
if [[ "$OSTYPE" == "msys" || "$OSTYPE" == "win32" || "$OSTYPE" == "cygwin" ]]; then
    source venv/Scripts/activate
else
    source venv/bin/activate
fi

# Check if activation worked
if [ -z "$VIRTUAL_ENV" ]; then
    echo "❌ Failed to activate virtual environment"
    exit 1
fi

echo "✓ Virtual environment activated"

# Verify Python version in venv
VENV_PYTHON_VERSION=$(python --version 2>&1)
echo "Virtual environment Python: $VENV_PYTHON_VERSION"

# Double-check version in venv
if [[ ! "$VENV_PYTHON_VERSION" =~ Python\ 3\.1[1-9] ]] && [[ ! "$VENV_PYTHON_VERSION" =~ Python\ 3\.[2-9][0-9] ]]; then
    echo "❌ ERROR: Virtual environment Python version is not 3.11+"
    echo "   Found: $VENV_PYTHON_VERSION"
    echo "   This may cause issues with the browser-use package"
    exit 1
fi

# Configure temp directories for Windows to use C: drive
echo ""
echo "Configuring temp directories..."
echo "-------------------------------"

# Check if on Windows and set temp directories to C:\tmp
if [[ "$OSTYPE" == "msys" || "$OSTYPE" == "win32" || "$OSTYPE" == "cygwin" ]]; then
    # Create C:\tmp if it doesn't exist
    if [ ! -d "/c/tmp" ] && [ ! -d "C:\\tmp" ]; then
        echo "Creating C:\\tmp directory..."
        mkdir -p /c/tmp 2>/dev/null || mkdir -p "C:\\tmp" 2>/dev/null || true
    fi
    
    # Export temp directory variables to use C: drive
    export TMPDIR="C:\\tmp"
    export TEMP="C:\\tmp"
    export TMP="C:\\tmp"
    echo "✓ Temp directories set to C:\\tmp"
    
    # Configure Playwright browsers path for Windows
    echo ""
    echo "Configuring Playwright browsers path..."
    echo "--------------------------------------"
    
    # Create C:\pw-browsers directory if it doesn't exist
    if [ ! -d "/c/pw-browsers" ] && [ ! -d "C:\\pw-browsers" ]; then
        echo "Creating C:\\pw-browsers directory..."
        mkdir -p /c/pw-browsers 2>/dev/null || mkdir -p "C:\\pw-browsers" 2>/dev/null || true
    fi
    
    # Set Playwright browsers path
    export PLAYWRIGHT_BROWSERS_PATH="C:\\pw-browsers"
    echo "✓ Playwright browsers path set to C:\\pw-browsers"
else
    # For non-Windows systems, ensure temp directories are available
    export TMPDIR="${TMPDIR:-/tmp}"
    export TEMP="${TEMP:-/tmp}"
    export TMP="${TMP:-/tmp}"

    if [ -n "${SKIP_PLAYWRIGHT_BROWSER_INSTALL:-}" ]; then
        echo "Skipping Playwright cache setup; browser installation is disabled."
    else
    
    # Detect actual user home directory (important when running with sudo)
    echo "Detecting user context..."
    echo "  USER: $USER"
    echo "  HOME: $HOME"
    echo "  SUDO_USER: $SUDO_USER"
    echo "  LOGNAME: $LOGNAME"
    echo "  EUID: $EUID"
    
    if [ -n "$SUDO_USER" ] && [ "$SUDO_USER" != "root" ]; then
        # Running with sudo - get the actual user's home directory
        ACTUAL_USER="$SUDO_USER"
        ACTUAL_HOME=$(getent passwd "$SUDO_USER" | cut -d: -f6)
        echo "✓ Detected sudo execution by user: $ACTUAL_USER"
    elif [ -n "$LOGNAME" ] && [ "$LOGNAME" != "root" ] && [ "$EUID" -eq 0 ]; then
        # Alternative sudo detection using LOGNAME
        ACTUAL_USER="$LOGNAME"
        ACTUAL_HOME=$(getent passwd "$LOGNAME" | cut -d: -f6)
        echo "✓ Detected sudo execution by user (via LOGNAME): $ACTUAL_USER"
    elif [ "$EUID" -eq 0 ] && [ "$HOME" != "/root" ] && [ "$HOME" != "/" ]; then
        # Running as root but HOME is not /root - likely sudo with HOME preserved
        ACTUAL_USER=$(basename "$HOME")
        ACTUAL_HOME="$HOME"
        echo "✓ Detected sudo execution with preserved HOME: $ACTUAL_USER"
    else
        # Not running with sudo - use current user
        ACTUAL_USER="$USER"
        ACTUAL_HOME="$HOME"
        echo "✓ Running as regular user: $ACTUAL_USER"
    fi
    
    echo "  Actual user: $ACTUAL_USER"
    echo "  Actual home: $ACTUAL_HOME"
    
    # For Unix systems, use Playwright's default location under actual user
    export PLAYWRIGHT_BROWSERS_PATH="${ACTUAL_HOME}/.cache/ms-playwright"
    echo "✓ Playwright browsers path set to ${PLAYWRIGHT_BROWSERS_PATH}"
    
    # Ensure the directory exists and has correct permissions
    if [ "$EUID" -eq 0 ] && [ "$ACTUAL_USER" != "root" ]; then
        # Running as root - create directory and set ownership to actual user
        mkdir -p "$PLAYWRIGHT_BROWSERS_PATH"
        chown -R "$ACTUAL_USER:$(id -gn $ACTUAL_USER)" "$PLAYWRIGHT_BROWSERS_PATH"
        echo "✓ Created Playwright browsers directory with correct ownership for $ACTUAL_USER"
    else
        # Regular user - just create the directory
        mkdir -p "$PLAYWRIGHT_BROWSERS_PATH"
    fi
    fi  # SKIP_PLAYWRIGHT_BROWSER_INSTALL
fi



# Install requirements
echo ""
echo "Installing Python packages..."
echo "-----------------------------"

# Use python -m pip for Windows compatibility
if [[ "$OSTYPE" == "msys" || "$OSTYPE" == "win32" || "$OSTYPE" == "cygwin" ]]; then
    python -m pip install --upgrade pip
    python -m pip install -r requirements.txt
else
    pip install --upgrade pip
    pip install -r requirements.txt
fi

echo "✓ All packages installed successfully"

# Verify tkinter installation
echo ""
echo "Verifying tkinter installation..."
echo "--------------------------------"
# Try importing tkinter without creating a window
python -c "import tkinter" 2>/dev/null
if [ $? -eq 0 ]; then
    echo "✓ Tkinter module is available"
    
    # Only try to create a window if we have a display
    if [ -n "$DISPLAY" ] && [ "$EUID" -ne 0 ]; then
        python -c "import tkinter; root = tkinter.Tk(); root.destroy()" 2>/dev/null
        if [ $? -eq 0 ]; then
            echo "✓ Tkinter window creation test passed"
        else
            echo "ℹ️  Tkinter window creation test skipped (no display or running as root)"
        fi
    else
        echo "ℹ️  Skipping Tkinter window test (no display or running as root)"
    fi
else
    echo "⚠️  WARNING: Tkinter module not found"
    echo "This may cause issues with GUI automation features"
    echo "Try reinstalling tkinter for your system:"
    if [[ "$OSTYPE" == "darwin"* ]]; then
        echo "For macOS: brew install python-tk@3.11"
    elif [[ "$OSTYPE" == "linux-gnu"* ]]; then
        echo "For Linux: sudo apt-get install python3-tk  # (Ubuntu/Debian)"
        echo "          sudo dnf install python3-tkinter  # (RHEL/Fedora)"
    fi
fi

# Install Linux browser runtime dependencies with distro-aware package managers.
# Playwright's --with-deps path falls back to apt-get on unsupported Linux distros.
install_linux_browser_dependencies() {
    if [[ "$OSTYPE" != "linux-gnu"* ]]; then
        return 0
    fi

    echo ""
    echo "Installing Linux browser runtime dependencies..."
    echo "------------------------------------------------"

    if [ ! -f /etc/os-release ]; then
        echo "⚠️  Cannot detect Linux distribution. Skipping automatic browser dependency install."
        echo "   Install Chromium runtime libraries manually for your distribution."
        return 0
    fi

    . /etc/os-release
    DIST_ID="${ID,,}"
    DIST_ID_LIKE="${ID_LIKE,,}"

    if [[ "$DIST_ID" == "ubuntu" || "$DIST_ID" == "debian" || "$DIST_ID_LIKE" == *"debian"* ]]; then
        BROWSER_PACKAGES=(
            libnss3
            libnspr4
            libatk-bridge2.0-0
            libatk1.0-0
            libatspi2.0-0
            libdrm2
            libxkbcommon0
            libgtk-3-0
            libgbm1
            dbus-x11
            python3-gi
            gir1.2-atspi-2.0
        )
        if command -v sudo >/dev/null 2>&1; then
            sudo apt-get update
            if sudo apt-cache policy libasound2 2>/dev/null | awk '$1 == "Candidate:" && $2 != "(none)" { found = 1 } END { exit found ? 0 : 1 }'; then
                BROWSER_PACKAGES+=(libasound2)
            else
                BROWSER_PACKAGES+=(libasound2t64)
            fi
            sudo apt-get install -y "${BROWSER_PACKAGES[@]}" || echo "⚠️  Browser dependency install failed; continuing with Chromium download"
        elif command -v apt-get >/dev/null 2>&1; then
            apt-get update
            if apt-cache policy libasound2 2>/dev/null | awk '$1 == "Candidate:" && $2 != "(none)" { found = 1 } END { exit found ? 0 : 1 }'; then
                BROWSER_PACKAGES+=(libasound2)
            else
                BROWSER_PACKAGES+=(libasound2t64)
            fi
            apt-get install -y "${BROWSER_PACKAGES[@]}" || echo "⚠️  Browser dependency install failed; continuing with Chromium download"
        else
            echo "⚠️  apt-get not found on Debian-like system; skipping browser dependency install"
        fi
    elif [[ "$DIST_ID" == "rhel" || "$DIST_ID" == "centos" || "$DIST_ID" == "rocky" || "$DIST_ID" == "almalinux" || "$DIST_ID" == "fedora" || "$DIST_ID" == "ol" || "$DIST_ID_LIKE" == *"rhel"* || "$DIST_ID_LIKE" == *"fedora"* ]]; then
        BROWSER_PACKAGES=(
            nss
            nspr
            at-spi2-atk
            at-spi2-core
            python3-gobject
            mesa-dri-drivers
            libxkbcommon
            gtk3
            libXScrnSaver
            alsa-lib
            dbus-x11
        )
        if command -v dnf >/dev/null 2>&1; then
            if command -v sudo >/dev/null 2>&1; then
                sudo dnf install -y "${BROWSER_PACKAGES[@]}" || echo "⚠️  Browser dependency install failed; continuing with Chromium download"
            else
                dnf install -y "${BROWSER_PACKAGES[@]}" || echo "⚠️  Browser dependency install failed; continuing with Chromium download"
            fi
        elif command -v yum >/dev/null 2>&1; then
            if command -v sudo >/dev/null 2>&1; then
                sudo yum install -y "${BROWSER_PACKAGES[@]}" || echo "⚠️  Browser dependency install failed; continuing with Chromium download"
            else
                yum install -y "${BROWSER_PACKAGES[@]}" || echo "⚠️  Browser dependency install failed; continuing with Chromium download"
            fi
        else
            echo "⚠️  dnf/yum not found on RHEL-like system; skipping browser dependency install"
        fi
    else
        echo "⚠️  Unsupported distribution for automatic browser dependency install: $DIST_ID"
        echo "   Install Chromium runtime libraries manually for your distribution."
    fi
}

# Install Playwright browsers for source-mode use unless a binary build requests
# host-provisioned browsers only.
if [ -n "${SKIP_PLAYWRIGHT_BROWSER_INSTALL:-}" ]; then
    echo ""
    echo "Skipping Playwright browser install; packaged Linux hosts use noca-host-setup.sh for Chromium."
else
echo ""
echo "Installing Playwright browsers..."
echo "--------------------------------"

# Re-detect and re-export PLAYWRIGHT_BROWSERS_PATH to ensure it's set correctly
# This is necessary because virtual environment activation might reset environment
if [[ "$OSTYPE" == "msys" || "$OSTYPE" == "win32" || "$OSTYPE" == "cygwin" ]]; then
    export PLAYWRIGHT_BROWSERS_PATH="C:\\pw-browsers"
else
    # Re-detect actual user for sudo case
    if [ -n "$SUDO_USER" ] && [ "$SUDO_USER" != "root" ]; then
        ACTUAL_HOME=$(getent passwd "$SUDO_USER" | cut -d: -f6)
        export PLAYWRIGHT_BROWSERS_PATH="${ACTUAL_HOME}/.cache/ms-playwright"
        echo "✓ Re-detected sudo user ($SUDO_USER), setting PLAYWRIGHT_BROWSERS_PATH to ${PLAYWRIGHT_BROWSERS_PATH}"
    elif [ -n "$LOGNAME" ] && [ "$LOGNAME" != "root" ] && [ "$EUID" -eq 0 ]; then
        ACTUAL_HOME=$(getent passwd "$LOGNAME" | cut -d: -f6)
        export PLAYWRIGHT_BROWSERS_PATH="${ACTUAL_HOME}/.cache/ms-playwright"
        echo "✓ Re-detected sudo user via LOGNAME ($LOGNAME), setting PLAYWRIGHT_BROWSERS_PATH to ${PLAYWRIGHT_BROWSERS_PATH}"
    elif [ "$EUID" -eq 0 ] && [ "$HOME" != "/root" ] && [ "$HOME" != "/" ]; then
        export PLAYWRIGHT_BROWSERS_PATH="${HOME}/.cache/ms-playwright"
        echo "✓ Re-detected sudo with preserved HOME, setting PLAYWRIGHT_BROWSERS_PATH to ${PLAYWRIGHT_BROWSERS_PATH}"
    else
        export PLAYWRIGHT_BROWSERS_PATH="${HOME}/.cache/ms-playwright"
        echo "✓ Regular user, setting PLAYWRIGHT_BROWSERS_PATH to ${PLAYWRIGHT_BROWSERS_PATH}"
    fi
fi

echo "Using PLAYWRIGHT_BROWSERS_PATH: ${PLAYWRIGHT_BROWSERS_PATH}"

# Verify the environment variable is actually set
echo "Verifying environment: PLAYWRIGHT_BROWSERS_PATH=${PLAYWRIGHT_BROWSERS_PATH}"

# Use python -m playwright install chromium for cross-platform compatibility
# Skip --with-deps if SKIP_PLAYWRIGHT_DEPS is set (used in CI environments)
if [ -n "$SKIP_PLAYWRIGHT_DEPS" ] || [ "${SKIP_SYSTEM_DEPENDENCIES:-0}" = 1 ]; then
    echo "Skipping Playwright system dependencies installation (already handled by CI)"
    PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_BROWSERS_PATH}" python -m playwright install chromium --no-shell
else
    if [[ "$OSTYPE" == "msys" || "$OSTYPE" == "win32" || "$OSTYPE" == "cygwin" ]]; then
        PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_BROWSERS_PATH}" python -m playwright install chromium --with-deps --no-shell
    else
        install_linux_browser_dependencies
        PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_BROWSERS_PATH}" python -m playwright install chromium --no-shell
    fi
fi

if [ $? -eq 0 ]; then
    echo "✓ Playwright browsers installed successfully to ${PLAYWRIGHT_BROWSERS_PATH}"
else
    echo "⚠️  Playwright browser installation failed, but continuing..."
    echo "   You may need to install Chromium runtime dependencies and run 'playwright install chromium --no-shell' manually later"
    echo "   Make sure PLAYWRIGHT_BROWSERS_PATH is set to: ${PLAYWRIGHT_BROWSERS_PATH}"
fi
fi

# Deactivate
deactivate 2>/dev/null || true

echo ""
echo "======================================"
echo "✅ Setup Complete!"
echo "======================================"
echo ""
echo "To start all services:"
echo "  ./run_executables.sh  # recommended for built executables"
echo "  ./start.sh            # legacy source-mode helper"
echo ""
echo "To start individual services:"
if [[ "$OSTYPE" == "msys" || "$OSTYPE" == "win32" || "$OSTYPE" == "cygwin" ]]; then
    echo "  cd browser_controller && ../venv/Scripts/python launcher.py   # Port 8001"
    echo "  venv/Scripts/python -m computer_controller.run_server    # Port 8000"
    echo "  cd terminal_controller && ../venv/Scripts/python run_server.py    # Port 8002"
else
    echo "  cd browser_controller && ../venv/bin/python launcher.py   # Port 8001"
    echo "  venv/bin/python -m computer_controller.run_server    # Port 8000"
    echo "  cd terminal_controller && ../venv/bin/python run_server.py    # Port 8002"
fi
echo ""
echo "Remember to activate the virtual environment first:"
if [[ "$OSTYPE" == "msys" || "$OSTYPE" == "win32" || "$OSTYPE" == "cygwin" ]]; then
    echo "  source venv/Scripts/activate"
else
    echo "  source venv/bin/activate"
fi
echo ""

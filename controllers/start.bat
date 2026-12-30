@echo off
setlocal EnableDelayedExpansion

rem The browser health check uses the default port.
if defined BROWSER_HOST (
    powershell.exe -NoProfile -NonInteractive -Command "if ([string]::IsNullOrWhiteSpace($env:BROWSER_HOST)) { exit 2 }"
    if errorlevel 1 (
        echo BROWSER_HOST must be a non-empty host. 1>&2
        exit /b 2
    )
)
if defined BROWSER_PORT if not "!BROWSER_PORT!"=="8001" (
    echo Bundle requires BROWSER_PORT=8001. Run individual controllers for custom ports. 1>&2
    exit /b 2
)
rem NOCA Controllers Start Script
rem This script starts all services using Python directly

echo ======================================
echo NOCA Controllers Start Script
echo ======================================
echo.

rem Get the directory where the script is located
set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%"

echo Working directory: %CD%
echo.

rem Check if virtual environment exists
if not exist "venv" (
    echo ERROR: Virtual environment not found!
    echo Please run setup.bat first.
    exit /b 1
)

if "%NOCA_SERVICE_TLS_CERT_FILE%"=="" (
    echo ERROR: NOCA_SERVICE_TLS_CERT_FILE and NOCA_SERVICE_TLS_KEY_FILE are required.
    exit /b 1
)
if "%NOCA_SERVICE_TLS_KEY_FILE%"=="" (
    echo ERROR: NOCA_SERVICE_TLS_CERT_FILE and NOCA_SERVICE_TLS_KEY_FILE are required.
    exit /b 1
)

if "%NOCA_BROWSER_ROOT%"=="" set "NOCA_BROWSER_ROOT=C:\noca-browsers"
if "%NOCA_CHROMIUM_URL%"=="" set "NOCA_CHROMIUM_URL=https://download-chromium.appspot.com/dl/Win_x64?type=snapshots"
set "NOCA_CHROMIUM_INSTALLER=%SCRIPT_DIR%install-noca-chromium.ps1"
if "%BROWSER_USER_DATA_DIR%"=="" set "BROWSER_USER_DATA_DIR=%NOCA_BROWSER_ROOT%\profile\default"

if defined BROWSER_EXECUTABLE_PATH if exist "%BROWSER_EXECUTABLE_PATH%" goto browser_ready
set "BROWSER_EXECUTABLE_PATH=%NOCA_BROWSER_ROOT%\chromium\chrome-win\chrome.exe"

if exist "%NOCA_CHROMIUM_INSTALLER%" (
    echo Provisioning Chromium for browser service...
    powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%NOCA_CHROMIUM_INSTALLER%"
    if !errorlevel! neq 0 (
        echo ERROR: Chromium provisioning failed.
        exit /b 1
    )
)

if not exist "%BROWSER_EXECUTABLE_PATH%" (
    echo ERROR: BROWSER_EXECUTABLE_PATH does not exist: %BROWSER_EXECUTABLE_PATH%
    exit /b 1
)

:browser_ready
if not exist "%BROWSER_USER_DATA_DIR%" mkdir "%BROWSER_USER_DATA_DIR%" 2>nul
if defined BROWSER_EXECUTABLE_PATH echo Browser executable: %BROWSER_EXECUTABLE_PATH%
echo Browser profile:    %BROWSER_USER_DATA_DIR%

echo Starting services...
echo.

rem Start Browser Controller
echo Starting Browser Use on port 8001...
set "BROWSER_USE_HIDE_CONSOLE=1"
start "Browser Use" /MIN /D "%SCRIPT_DIR%browser_controller" "%SCRIPT_DIR%venv\Scripts\python.exe" launcher.py

rem Start Computer Controller
echo Starting Computer Interaction on port 8000...
set "COMPUTER_INTERACTION_HIDE_CONSOLE=1"
set "COMPUTER_INTERACTION_RELOAD=0"
set "COMPUTER_INTERACTION_PORT=8000"
if "%NOCA_SERVICE_AUTH_TOKEN_FILE%"=="" set "NOCA_SERVICE_AUTH_TOKEN_FILE=%SCRIPT_DIR%service-auth-token"
start "Computer Interaction" /MIN /D "%SCRIPT_DIR%" "%SCRIPT_DIR%venv\Scripts\python.exe" -m computer_controller.run_server

rem Start Terminal Controller
echo Starting Terminal Use on port 8002...
set "TERMINAL_USE_HIDE_CONSOLE=1"
set "TERMINAL_USE_RELOAD=0"
start "Terminal Use" /MIN /D "%SCRIPT_DIR%terminal_controller" "%SCRIPT_DIR%venv\Scripts\python.exe" run_server.py

echo.
echo ======================================
echo Services are starting...
echo ======================================
echo.
echo Waiting 5 seconds for services to initialize...
timeout /t 5 /nobreak >nul

echo.
echo Service Status:
echo ------------------------
netstat -an | findstr ":8001 " | findstr LISTENING >nul 2>&1
if %errorlevel% equ 0 (
    echo √ Browser Use is listening on port 8001
) else (
    echo × Browser Use is not listening on port 8001
)

netstat -an | findstr ":8000 " | findstr LISTENING >nul 2>&1
if %errorlevel% equ 0 (
    echo √ Computer Interaction is listening on port 8000
) else (
    echo × Computer Interaction is not listening on port 8000
)

netstat -an | findstr ":8002 " | findstr LISTENING >nul 2>&1
if %errorlevel% equ 0 (
    echo √ Terminal Use is listening on port 8002
) else (
    echo × Terminal Use is not listening on port 8002
)

echo.
echo API Documentation:
echo   Browser Use:  https://localhost:8001/docs
echo   Computer Interaction: https://localhost:8000/docs
echo   Terminal Use: https://localhost:8002/docs
echo.
echo Browser Use, Computer Interaction, and Terminal Use hide their console windows after startup on Windows.
echo To stop: Close each visible window or press Ctrl+C in each window.
echo.

endlocal
exit /b

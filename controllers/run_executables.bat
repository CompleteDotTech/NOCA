@echo off
setlocal EnableDelayedExpansion

rem Check the bundle ports before starting any service.
for %%H in (BROWSER_HOST TERMINAL_HOST) do if defined %%H (
    powershell.exe -NoProfile -NonInteractive -Command "if ([string]::IsNullOrWhiteSpace($env:%%H)) { exit 2 }"
    if errorlevel 1 (
        echo %%H must be a non-empty host. 1>&2
        exit /b 2
    )
)
if defined BROWSER_PORT if not "!BROWSER_PORT!"=="8001" (
    echo Bundle requires BROWSER_PORT=8001. Run individual controllers for custom ports. 1>&2
    exit /b 2
)
if defined TERMINAL_PORT if not "!TERMINAL_PORT!"=="8002" (
    echo Bundle requires TERMINAL_PORT=8002. Run individual controllers for custom ports. 1>&2
    exit /b 2
)
set "TERMINAL_PORT=8002"

echo ======================================
echo NOCA Controllers Executable Runner
echo ======================================
echo.

set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%"

echo Working directory: %CD%
echo.

set "MISSING_EXEC="
set "BROWSER_EXEC="
set "COMPUTER_EXEC="
set "TERMINAL_EXEC="

if exist "dist\browser_controller.exe" (
    set "BROWSER_EXEC=dist\browser_controller.exe"
) else if exist "browser_controller.exe" (
    set "BROWSER_EXEC=browser_controller.exe"
) else (
    echo ERROR: browser_controller.exe not found in dist\ or current directory.
    set "MISSING_EXEC=1"
)

if exist "dist\computer_controller.exe" (
    set "COMPUTER_EXEC=dist\computer_controller.exe"
) else if exist "computer_controller.exe" (
    set "COMPUTER_EXEC=computer_controller.exe"
) else (
    echo ERROR: computer_controller.exe not found in dist\ or current directory.
    set "MISSING_EXEC=1"
)

if exist "dist\terminal_controller.exe" (
    set "TERMINAL_EXEC=dist\terminal_controller.exe"
) else if exist "terminal_controller.exe" (
    set "TERMINAL_EXEC=terminal_controller.exe"
) else (
    echo ERROR: terminal_controller.exe not found in dist\ or current directory.
    set "MISSING_EXEC=1"
)

if defined MISSING_EXEC (
    echo Please run scripts\build_executables.bat first to create the executables.
    exit /b 1
)

echo Found browser_controller.exe at: %BROWSER_EXEC%
echo Found computer_controller.exe at: %COMPUTER_EXEC%
echo Found terminal_controller.exe at: %TERMINAL_EXEC%
echo.

if "%NOCA_BROWSER_ROOT%"=="" set "NOCA_BROWSER_ROOT=C:\noca-browsers"
if "%NOCA_CHROMIUM_URL%"=="" set "NOCA_CHROMIUM_URL=https://download-chromium.appspot.com/dl/Win_x64?type=snapshots"
set "NOCA_CHROMIUM_INSTALLER=%SCRIPT_DIR%install-noca-chromium.ps1"
if "%BROWSER_USER_DATA_DIR%"=="" set "BROWSER_USER_DATA_DIR=%NOCA_BROWSER_ROOT%\profile\default"

if defined BROWSER_EXECUTABLE_PATH if exist "%BROWSER_EXECUTABLE_PATH%" goto browser_ready
set "BROWSER_EXECUTABLE_PATH=%NOCA_BROWSER_ROOT%\chromium\chrome-win\chrome.exe"

if not exist "%NOCA_CHROMIUM_INSTALLER%" (
    echo ERROR: Chromium installer not found at %NOCA_CHROMIUM_INSTALLER%
    exit /b 1
)

echo Provisioning Chromium for browser service...
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%NOCA_CHROMIUM_INSTALLER%"
if !errorlevel! neq 0 (
    echo ERROR: Chromium provisioning failed.
    exit /b 1
)

if not exist "%BROWSER_EXECUTABLE_PATH%" (
    echo ERROR: BROWSER_EXECUTABLE_PATH does not exist: %BROWSER_EXECUTABLE_PATH%
    exit /b 1
)

:browser_ready
if not exist "%BROWSER_USER_DATA_DIR%" mkdir "%BROWSER_USER_DATA_DIR%" 2>nul

echo Browser executable: %BROWSER_EXECUTABLE_PATH%
echo Browser profile:    %BROWSER_USER_DATA_DIR%
echo.

if not exist "logs" mkdir logs
if "%NOCA_SERVICE_AUTH_TOKEN_FILE%"=="" set "NOCA_SERVICE_AUTH_TOKEN_FILE=%SCRIPT_DIR%service-auth-token"
set "SERVICE_TLS_SCHEME=https"
if "%NOCA_SERVICE_TLS_CERT_FILE%"=="" (
    echo ERROR: NOCA_SERVICE_TLS_CERT_FILE and NOCA_SERVICE_TLS_KEY_FILE are required.
    exit /b 1
)
if "%NOCA_SERVICE_TLS_KEY_FILE%"=="" (
    echo ERROR: NOCA_SERVICE_TLS_CERT_FILE and NOCA_SERVICE_TLS_KEY_FILE are required.
    exit /b 1
)

echo Starting services...
echo.

echo Starting Browser Use service on port 8001...
set "BROWSER_USE_HIDE_CONSOLE=1"
start "Browser Controller" /MIN "%SCRIPT_DIR%%BROWSER_EXEC%"

timeout /t 2 /nobreak >nul

echo Starting Computer Interaction service on port 8000...
rem Replace the old controller and any previous packaged interaction process.
taskkill /IM computer-use-service.exe /T /F >nul 2>&1
taskkill /IM computer_controller.exe /T /F >nul 2>&1
set "COMPUTER_INTERACTION_HIDE_CONSOLE=1"
set "COMPUTER_INTERACTION_PORT=8000"
start "Computer Controller" /MIN "%SCRIPT_DIR%%COMPUTER_EXEC%"

timeout /t 2 /nobreak >nul

echo Starting Terminal Use service on port 8002...
set "TERMINAL_USE_HIDE_CONSOLE=1"
start "Terminal Controller" /MIN "%SCRIPT_DIR%%TERMINAL_EXEC%"

echo.
echo Waiting for services ports 8000, 8001, and 8002...
call :wait_for_port 8001 "Browser Use"
call :wait_for_port 8000 "Computer Interaction"
call :wait_for_port 8002 "Terminal Use"

echo.
echo API Documentation:
echo   Browser Use:  %SERVICE_TLS_SCHEME%://localhost:8001/docs
echo   Computer Interaction: https://localhost:8000/docs
echo   Terminal Use: %SERVICE_TLS_SCHEME%://localhost:8002/docs
echo.
echo Browser Use, Computer Interaction, and Terminal Use hide their console windows after startup on Windows.
echo To stop: Use Task Manager or your process manager of choice.
echo.

endlocal
exit /b 0

:wait_for_port
set "WAIT_PORT=%~1"
set "WAIT_NAME=%~2"
for /L %%I in (1,1,60) do (
    netstat -an | findstr ":%WAIT_PORT% " | findstr LISTENING >nul 2>&1
    if !errorlevel! equ 0 (
        echo %WAIT_NAME% is listening on port %WAIT_PORT%
        exit /b 0
    )
    timeout /t 1 /nobreak >nul
)
echo WARNING: %WAIT_NAME% is not listening on port %WAIT_PORT% after 60 seconds.
exit /b 0

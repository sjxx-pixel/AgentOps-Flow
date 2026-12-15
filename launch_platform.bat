@echo off
setlocal
chcp 65001 >nul

set "AOF_ROOT=%~dp0"
set "AOF_PY=%AOF_ROOT%backend\.venv\Scripts\python.exe"
if not exist "%AOF_PY%" set "AOF_PY=%AOF_ROOT%.venv\Scripts\python.exe"
if not exist "%AOF_PY%" set "AOF_PY=python"

set "NO_PROXY=127.0.0.1,localhost"
set "no_proxy=127.0.0.1,localhost"
set "BIND_HOST=127.0.0.1"

cd /d "%AOF_ROOT%"
"%AOF_PY%" "%AOF_ROOT%scripts\launch_platform.py" %*
set "EXIT_CODE=%ERRORLEVEL%"

if not "%EXIT_CODE%"=="0" (
    echo.
    echo [AgentOpsFlow] Launcher exited with code %EXIT_CODE%. Check messages above.
    pause
)

endlocal & exit /b %EXIT_CODE%

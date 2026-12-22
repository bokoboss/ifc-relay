@echo off
setlocal
set "DESKTOP_PYTHON=%~dp0.venv-desktop\Scripts\python.exe"
if not exist "%DESKTOP_PYTHON%" (
    echo Desktop environment missing. See Desktop setup in README.md.
    exit /b 1
)
if not exist "%~dp0static\vendor\three.module.js" goto missing_three
if not exist "%~dp0static\vendor\three.core.js" goto missing_three
if not exist "%~dp0static\vendor\jsm\controls\OrbitControls.js" goto missing_three

set "DESKTOP_LOG_DIR=%~dp0runtime\logs"
if defined VBB_RUNTIME_DIR set "DESKTOP_LOG_DIR=%VBB_RUNTIME_DIR%\logs"
if not exist "%DESKTOP_LOG_DIR%\." mkdir "%DESKTOP_LOG_DIR%" 2>nul
(>>"%DESKTOP_LOG_DIR%\desktop-exit.log" echo [%DATE% %TIME%] Desktop start) 2>nul
if defined PYTHONPATH (
    set "PYTHONPATH=%~dp0src;%PYTHONPATH%"
) else (
    set "PYTHONPATH=%~dp0src"
)
"%DESKTOP_PYTHON%" -X faulthandler -B -m ifc_relay.desktop.desktop
set "DESKTOP_EXIT=%ERRORLEVEL%"
(>>"%DESKTOP_LOG_DIR%\desktop-exit.log" echo [%DATE% %TIME%] Desktop exit_code=%DESKTOP_EXIT%) 2>nul
exit /b %DESKTOP_EXIT%

:missing_three
echo Local Three.js files missing. See Desktop setup in README.md.
exit /b 1

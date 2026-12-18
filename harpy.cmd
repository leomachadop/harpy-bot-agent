@echo off
setlocal
set "HARPY_SHIM_DIR=%~dp0"
if exist "%HARPY_SHIM_DIR%scripts\windows\harpy-cli.ps1" (
    set "HARPY_CLI=%HARPY_SHIM_DIR%scripts\windows\harpy-cli.ps1"
) else if exist "%HARPY_SHIM_DIR%..\scripts\windows\harpy-cli.ps1" (
    set "HARPY_CLI=%HARPY_SHIM_DIR%..\scripts\windows\harpy-cli.ps1"
) else (
    echo harpy: scripts\windows\harpy-cli.ps1 not found 1>&2
    exit /b 1
)
set "HARPY_POWERSHELL=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
if not exist "%HARPY_POWERSHELL%" set "HARPY_POWERSHELL=powershell.exe"
"%HARPY_POWERSHELL%" -NoProfile -ExecutionPolicy Bypass -File "%HARPY_CLI%" %*
exit /b %ERRORLEVEL%

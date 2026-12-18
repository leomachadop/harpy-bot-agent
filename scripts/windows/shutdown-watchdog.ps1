#Requires -Version 5.1
<#
.SYNOPSIS
    HarpyBot shutdown watchdog: powers off the Windows host when the admin
    Hermes profile writes state\shutdown.signal.

.DESCRIPTION
    The admin Hermes profile (running in the Docker container) writes
    /state/shutdown.signal only after the owner explicitly asks, in natural
    language via Telegram, to turn off the PC. This script watches the mounted
    host folder ./state and, when the signal file appears:

      1. reads and logs the reason (single line, truncated to 200 chars);
      2. renames the signal file to shutdown.signal.triggered-<timestamp> so it
         cannot trigger a second shutdown after the next boot;
      3. runs: shutdown.exe /s /t <ShutdownDelaySeconds> /c "HarpyBot shutdown request".

    A shutdown.signal file found when the script starts is treated as stale
    (for example, left over from a previous shutdown) and renamed to
    shutdown.signal.stale-<timestamp> before the watch loop begins.

    For now the host is shut down ONLY on an explicit request from the owner;
    there are no automatic actions. Idle-timeout options (user-input idle via
    GetLastInputInfo, bot-activity-aware idle using state\activity.heartbeat,
    or disabled by default) are documented in README.md as future work.

.PARAMETER StateDir
    Host directory mounted as /state in the Hermes container. Defaults to
    <repo>\state.

.PARAMETER PollSeconds
    How often to check the signal file (seconds).

.PARAMETER ShutdownDelaySeconds
    Delay passed to shutdown.exe /t (default 15). Run `shutdown /a` on the PC
    within that window to abort.

.PARAMETER LogFile
    Log file path. Defaults to <repo>\logs\shutdown-watchdog.log.

.PARAMETER DryRun
    Log what would happen and consume the signal file without running
    shutdown.exe. Useful for testing.

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\windows\shutdown-watchdog.ps1

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\windows\shutdown-watchdog.ps1 -DryRun
#>
[CmdletBinding()]
param(
    [string]$StateDir,
    [ValidateRange(1, 3600)]
    [int]$PollSeconds = 5,
    [ValidateRange(0, 600)]
    [int]$ShutdownDelaySeconds = 15,
    [string]$LogFile,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

$scriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
$repoRoot = Split-Path -Parent (Split-Path -Parent $scriptDir)
if (-not $StateDir) { $StateDir = Join-Path $repoRoot "state" }
if (-not $LogFile) { $LogFile = Join-Path (Join-Path $repoRoot "logs") "shutdown-watchdog.log" }

$SignalFileName = "shutdown.signal"
$signalPath = Join-Path $StateDir $SignalFileName

function Write-Log {
    param(
        [Parameter(Mandatory = $true)][string]$Message,
        [ValidateSet("INFO", "WARN", "ERROR")][string]$Level = "INFO"
    )
    $line = "{0} [{1}] {2}" -f (Get-Date).ToString("o"), $Level, $Message
    try {
        $logDir = Split-Path -Parent $LogFile
        if ($logDir -and -not (Test-Path -LiteralPath $logDir)) {
            New-Item -ItemType Directory -Path $logDir -Force | Out-Null
        }
        Add-Content -LiteralPath $LogFile -Value $line -Encoding UTF8
    } catch {
        # Logging must never stop the watchdog.
    }
    if ([Environment]::UserInteractive) { Write-Host $line }
}

function Get-SignalReason {
    try {
        $raw = Get-Content -LiteralPath $signalPath -Raw -ErrorAction Stop
    } catch {
        $raw = ""
    }
    if ($null -eq $raw) { $raw = "" }
    $reason = ($raw -replace "\s+", " ").Trim()
    if (-not $reason) { $reason = "(no reason provided)" }
    if ($reason.Length -gt 200) { $reason = $reason.Substring(0, 200) }
    return $reason
}

function Remove-SignalFile {
    param([Parameter(Mandatory = $true)][string]$Suffix)
    $destination = Join-Path $StateDir ("{0}.{1}" -f $SignalFileName, $Suffix)
    try {
        Move-Item -LiteralPath $signalPath -Destination $destination -Force -ErrorAction Stop
        Write-Log ("Signal file moved to {0}" -f (Split-Path -Leaf $destination))
        return $true
    } catch {
        try {
            Remove-Item -LiteralPath $signalPath -Force -ErrorAction Stop
            Write-Log "Signal file removed (could not archive it)"
            return $true
        } catch {
            Write-Log ("Could not consume signal file: {0}" -f $_.Exception.GetType().Name) "ERROR"
            return $false
        }
    }
}

function Invoke-HostShutdown {
    param([Parameter(Mandatory = $true)][string]$Reason)
    Write-Log ("Shutdown requested by the owner via Telegram. Reason: {0}" -f $Reason)
    if ($DryRun) {
        Write-Log "DryRun enabled - shutdown.exe was NOT executed" "WARN"
        return $true
    }
    try {
        & shutdown.exe /s /t $ShutdownDelaySeconds /c "HarpyBot shutdown request"
        $exitCode = $LASTEXITCODE
    } catch {
        Write-Log ("Failed to start shutdown.exe: {0}" -f $_.Exception.GetType().Name) "ERROR"
        return $false
    }
    if ($exitCode -eq 0) {
        Write-Log ("shutdown.exe scheduled; the PC powers off in {0}s (run 'shutdown /a' to abort)" -f $ShutdownDelaySeconds)
        return $true
    }
    Write-Log ("shutdown.exe failed with exit code {0}" -f $exitCode) "ERROR"
    return $false
}

if (-not (Test-Path -LiteralPath $StateDir)) {
    New-Item -ItemType Directory -Path $StateDir -Force | Out-Null
}

Write-Log ("Watchdog started. StateDir={0} PollSeconds={1} ShutdownDelaySeconds={2} DryRun={3}" -f $StateDir, $PollSeconds, $ShutdownDelaySeconds, [bool]$DryRun)

# A signal left over from a previous session must never shut the PC down again on boot.
if (Test-Path -LiteralPath $signalPath) {
    Write-Log "Stale shutdown.signal found at startup - ignoring it to avoid a shutdown loop" "WARN"
    Remove-SignalFile -Suffix ("stale-{0}" -f (Get-Date -Format "yyyyMMdd-HHmmss")) | Out-Null
}

while ($true) {
    if (Test-Path -LiteralPath $signalPath) {
        $reason = Get-SignalReason
        $stamp = Get-Date -Format "yyyyMMdd-HHmmss"
        if (Remove-SignalFile -Suffix ("triggered-{0}" -f $stamp)) {
            if (Invoke-HostShutdown -Reason $reason) {
                exit 0
            }
        }
    }
    Start-Sleep -Seconds $PollSeconds
}

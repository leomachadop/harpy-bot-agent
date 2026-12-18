#Requires -Version 5.1
<#
.SYNOPSIS
    Waits for the Docker engine and brings the HarpyBot stack up with Docker Compose.

.DESCRIPTION
    Intended to be run by the HarpyBotAgent-Stack scheduled task. Docker Desktop
    on Windows may take a while to expose the engine after boot or logon, so
    this script polls `docker info` until it succeeds (or -DockerWaitSeconds
    elapses) and then runs:

        docker compose -f <repo>\docker-compose.yml --env-file <repo>\.env up -d

    The stack expects <repo>\.env (copied from .env.example). Logs go to
    <repo>\logs\stack-start.log.

.PARAMETER RepoRoot
    Repository root containing docker-compose.yml and .env. Defaults to two
    levels above this script.

.PARAMETER DockerWaitSeconds
    Maximum time to wait for the Docker engine to become ready.

.PARAMETER PollSeconds
    Delay between Docker engine readiness checks.

.PARAMETER LogFile
    Log file path. Defaults to <repo>\logs\stack-start.log.
#>
[CmdletBinding()]
param(
    [string]$RepoRoot,
    [ValidateRange(1, 3600)]
    [int]$DockerWaitSeconds = 300,
    [ValidateRange(1, 60)]
    [int]$PollSeconds = 5,
    [string]$LogFile
)

$ErrorActionPreference = "Stop"

$scriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
if (-not $RepoRoot) { $RepoRoot = Split-Path -Parent (Split-Path -Parent $scriptDir) }
if (-not $LogFile) { $LogFile = Join-Path (Join-Path $RepoRoot "logs") "stack-start.log" }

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
        # Logging must never stop the stack startup.
    }
    if ([Environment]::UserInteractive) { Write-Host $line }
}

$composeFile = Join-Path $RepoRoot "docker-compose.yml"
$envFile = Join-Path $RepoRoot ".env"

if (-not (Test-Path -LiteralPath $composeFile)) {
    Write-Log ("docker-compose.yml not found in {0}" -f $RepoRoot) "ERROR"
    exit 1
}
if (-not (Test-Path -LiteralPath $envFile)) {
    Write-Log ("Missing .env in {0} - copy .env.example to .env and fill in the values" -f $RepoRoot) "ERROR"
    exit 1
}
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Write-Log "docker CLI not found on PATH" "ERROR"
    exit 1
}

Write-Log ("Waiting up to {0}s for the Docker engine..." -f $DockerWaitSeconds)
$deadline = (Get-Date).AddSeconds($DockerWaitSeconds)
$ready = $false
while ((Get-Date) -lt $deadline) {
    & docker info *> $null
    if ($LASTEXITCODE -eq 0) {
        $ready = $true
        break
    }
    Start-Sleep -Seconds $PollSeconds
}

if (-not $ready) {
    Write-Log ("Docker engine not ready after {0}s" -f $DockerWaitSeconds) "ERROR"
    exit 1
}

Write-Log "Docker engine is ready - running docker compose up -d"
$exitCode = 1
Push-Location -LiteralPath $RepoRoot
try {
    & docker compose --project-directory $RepoRoot -f $composeFile --env-file $envFile up -d 2>&1 | ForEach-Object {
        Write-Log ("docker: {0}" -f $_)
    }
    $exitCode = $LASTEXITCODE
} catch {
    Write-Log ("docker compose failed: {0}" -f $_.Exception.GetType().Name) "ERROR"
    $exitCode = 1
} finally {
    Pop-Location
}

if ($exitCode -eq 0) {
    Write-Log "HarpyBot stack is up"
} else {
    Write-Log ("HarpyBot stack failed to start (exit code {0})" -f $exitCode) "ERROR"
}
exit $exitCode

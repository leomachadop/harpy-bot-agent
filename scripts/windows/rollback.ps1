#Requires -Version 5.1
<#
.SYNOPSIS
    Pins the HarpyBot stack to a specific release version and recreates the containers.

.DESCRIPTION
    Manual rollback helper for Watchtower auto-updates. It writes
    HARPY_VERSION=<Version> to <repo>\.env, pulls that immutable image tag
    from GHCR and recreates the HarpyBot containers (hermes, hermes-dashboard
    and worker).

    Because SemVer tags published by the release workflow are immutable,
    Watchtower will not move the stack away from the pinned release. To return
    to automatic updates, set HARPY_VERSION=latest in .env and recreate the
    services (or run `docker compose up -d` after updating .env).

    Logs go to <repo>\logs\rollback.log.

.PARAMETER Version
    Release tag to pin, with or without a leading "v" (for example 1.0.0 or
    v1.0.0). Must be a SemVer release (X.Y.Z).

.PARAMETER RepoRoot
    Repository root containing docker-compose.yml and .env. Defaults to two
    levels above this script.

.PARAMETER EnvFile
    Path to the env file to update. Defaults to <repo>\.env.

.PARAMETER LogFile
    Log file path. Defaults to <repo>\logs\rollback.log.

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\windows\rollback.ps1 -Version 1.0.0

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\windows\rollback.ps1 -Version 1.0.0 -WhatIf
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidatePattern('^v?\d+\.\d+\.\d+$')]
    [string]$Version,
    [string]$RepoRoot,
    [string]$EnvFile,
    [string]$LogFile
)

$ErrorActionPreference = "Stop"

$scriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
if (-not $RepoRoot) { $RepoRoot = Split-Path -Parent (Split-Path -Parent $scriptDir) }
if (-not $EnvFile) { $EnvFile = Join-Path $RepoRoot ".env" }
if (-not $LogFile) { $LogFile = Join-Path (Join-Path $RepoRoot "logs") "rollback.log" }

# Accept both "v1.0.0" and "1.0.0"; image tags use the SemVer without the "v".
$targetVersion = $Version.TrimStart("v")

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
        # Logging must never block the rollback.
    }
    if ([Environment]::UserInteractive) { Write-Host $line }
}

function Set-EnvValue {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Key,
        [Parameter(Mandatory = $true)][string]$Value
    )
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $lines = [System.IO.File]::ReadAllLines($Path, $utf8NoBom)
    $updated = New-Object System.Collections.Generic.List[string]
    $replaced = $false
    foreach ($line in $lines) {
        if ($line -match ('^\s*' + [regex]::Escape($Key) + '\s*=')) {
            if (-not $replaced) {
                $updated.Add(("{0}={1}" -f $Key, $Value))
                $replaced = $true
            }
            continue
        }
        $updated.Add($line)
    }
    if (-not $replaced) {
        $updated.Add(("{0}={1}" -f $Key, $Value))
    }
    [System.IO.File]::WriteAllLines($Path, $updated.ToArray(), $utf8NoBom)
}

$composeFile = Join-Path $RepoRoot "docker-compose.yml"
$services = @("hermes", "hermes-dashboard", "worker")

if (-not (Test-Path -LiteralPath $composeFile)) {
    Write-Log ("docker-compose.yml not found in {0}" -f $RepoRoot) "ERROR"
    exit 1
}
if (-not (Test-Path -LiteralPath $EnvFile)) {
    Write-Log ("Missing .env at {0} - copy .env.example to .env and run the stack once" -f $EnvFile) "ERROR"
    exit 1
}
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Write-Log "docker CLI not found on PATH" "ERROR"
    exit 1
}

if (-not $PSCmdlet.ShouldProcess($EnvFile, "Set HARPY_VERSION=$targetVersion and recreate HarpyBot containers")) {
    Write-Log ("WhatIf: would pin HARPY_VERSION={0} in {1} and recreate: {2}" -f $targetVersion, $EnvFile, ($services -join " ")) "WARN"
    exit 0
}

try {
    Set-EnvValue -Path $EnvFile -Key "HARPY_VERSION" -Value $targetVersion
} catch {
    Write-Log ("Could not update HARPY_VERSION in .env: {0}" -f $_.Exception.GetType().Name) "ERROR"
    exit 1
}
Write-Log ("Pinned HARPY_VERSION={0} in {1}" -f $targetVersion, $EnvFile)

$exitCode = 1
Push-Location -LiteralPath $RepoRoot
try {
    Write-Log ("Pulling images for HarpyBot {0}..." -f $targetVersion)
    & docker compose --project-directory $RepoRoot -f $composeFile --env-file $EnvFile pull @services 2>&1 | ForEach-Object {
        Write-Log ("docker: {0}" -f $_)
    }
    $exitCode = $LASTEXITCODE
    if ($exitCode -eq 0) {
        Write-Log "Recreating HarpyBot containers..."
        & docker compose --project-directory $RepoRoot -f $composeFile --env-file $EnvFile up -d --force-recreate @services 2>&1 | ForEach-Object {
            Write-Log ("docker: {0}" -f $_)
        }
        $exitCode = $LASTEXITCODE
    }
} catch {
    Write-Log ("docker compose failed: {0}" -f $_.Exception.GetType().Name) "ERROR"
    $exitCode = 1
} finally {
    Pop-Location
}

if ($exitCode -eq 0) {
    Write-Log ("Rollback complete: HarpyBot is pinned to {0}. Set HARPY_VERSION=latest in .env to resume auto-updates." -f $targetVersion)
} else {
    Write-Log ("Rollback failed (exit code {0}) - .env still has HARPY_VERSION={1}" -f $exitCode, $targetVersion) "ERROR"
}
exit $exitCode

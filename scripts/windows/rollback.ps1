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

function Invoke-NativeCommand {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$Arguments = @(),
        [scriptblock]$OnOutput
    )
    # Windows PowerShell 5.1 wraps native stderr output in ErrorRecords that
    # terminate when $ErrorActionPreference is Stop (for example `docker compose
    # pull` progress lines). Run native tools with Continue, disable the PS 7+
    # native error preference when present, and decide success from $LASTEXITCODE.
    $previousErrorAction = $ErrorActionPreference
    $nativePreference = Get-Variable -Name "PSNativeCommandUseErrorActionPreference" -ErrorAction SilentlyContinue
    $hadNativePreference = $null -ne $nativePreference
    $previousNativePreference = $null
    if ($hadNativePreference) { $previousNativePreference = $nativePreference.Value }
    $captured = New-Object System.Collections.Generic.List[string]
    $exitCode = 1
    try {
        $ErrorActionPreference = "Continue"
        if ($hadNativePreference) {
            Set-Variable -Name "PSNativeCommandUseErrorActionPreference" -Value $false -Scope Local
        }
        & $FilePath @Arguments 2>&1 | ForEach-Object {
            if ($_ -is [System.Management.Automation.ErrorRecord]) {
                $line = $_.Exception.Message
            } else {
                $line = [string]$_
            }
            if ($OnOutput) {
                $null = & $OnOutput $line
            } else {
                $captured.Add($line)
            }
        }
        $exitCode = [int]$LASTEXITCODE
    } catch {
        $line = $_.Exception.Message
        if ($OnOutput) {
            $null = & $OnOutput $line
        } else {
            $captured.Add($line)
        }
        $exitCode = 1
    } finally {
        $ErrorActionPreference = $previousErrorAction
        if ($hadNativePreference) {
            Set-Variable -Name "PSNativeCommandUseErrorActionPreference" -Value $previousNativePreference -Scope Local
        }
    }
    return [pscustomobject]@{
        ExitCode = $exitCode
        Output = $captured.ToArray()
    }
}

$composeEnvScript = Join-Path (Split-Path -Parent $MyInvocation.MyCommand.Path) "compose-env.ps1"
if (Test-Path -LiteralPath $composeEnvScript -PathType Leaf) {
    . $composeEnvScript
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
    $runCompose = {
        param([string[]]$ArgsToRun)
        $invoke = {
            Invoke-NativeCommand -FilePath "docker" -Arguments $ArgsToRun -OnOutput {
                param($line)
                Write-Log ("docker: {0}" -f $line)
            }
        }
        if (-not (Get-Command Invoke-WithAuthoritativeDotEnv -ErrorAction SilentlyContinue)) {
            # Fail closed: never run compose unprotected when the helper is absent.
            throw "compose-env.ps1 is missing or failed to load; refusing to run docker compose because the install .env would not be authoritative"
        }
        return Invoke-WithAuthoritativeDotEnv -EnvFile $EnvFile -ScriptBlock $invoke
    }
    $pullArgs = @("compose", "--project-directory", $RepoRoot, "-f", $composeFile, "--env-file", $EnvFile, "pull") + $services
    $pullResult = & $runCompose $pullArgs
    $exitCode = $pullResult.ExitCode
    if ($exitCode -eq 0) {
        Write-Log "Recreating HarpyBot containers..."
        $upArgs = @("compose", "--project-directory", $RepoRoot, "-f", $composeFile, "--env-file", $EnvFile, "up", "-d", "--force-recreate") + $services
        $upResult = & $runCompose $upArgs
        $exitCode = $upResult.ExitCode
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

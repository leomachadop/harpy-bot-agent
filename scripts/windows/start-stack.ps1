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

function Invoke-NativeCommand {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$Arguments = @(),
        [scriptblock]$OnOutput
    )
    # Windows PowerShell 5.1 wraps native stderr output in ErrorRecords that
    # terminate when $ErrorActionPreference is Stop (for example `docker compose
    # up` progress lines). Run native tools with Continue, disable the PS 7+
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

$composeFile = Join-Path $RepoRoot "docker-compose.yml"
$envFile = Join-Path $RepoRoot ".env"
$composeEnvScript = Join-Path $scriptDir "compose-env.ps1"
if (Test-Path -LiteralPath $composeEnvScript -PathType Leaf) {
    . $composeEnvScript
}
$tailscaleNoVncScript = Join-Path $scriptDir "tailscale-novnc.ps1"
if (Test-Path -LiteralPath $tailscaleNoVncScript -PathType Leaf) {
    . $tailscaleNoVncScript
}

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
    $infoResult = Invoke-NativeCommand -FilePath "docker" -Arguments @("info")
    if ($infoResult.ExitCode -eq 0) {
        $ready = $true
        break
    }
    Start-Sleep -Seconds $PollSeconds
}

if (-not $ready) {
    Write-Log ("Docker engine not ready after {0}s" -f $DockerWaitSeconds) "ERROR"
    exit 1
}

if (Get-Command Sync-AndroidNoVncUrl -ErrorAction SilentlyContinue) {
    Sync-AndroidNoVncUrl -EnvFile $envFile -Log { param($message) Write-Log $message }
}

Write-Log "Docker engine is ready - running docker compose up -d"
$exitCode = 1
Push-Location -LiteralPath $RepoRoot
try {
    $composeArgs = @("compose", "--project-directory", $RepoRoot, "-f", $composeFile, "--env-file", $envFile, "up", "-d")
    $invoke = {
        Invoke-NativeCommand -FilePath "docker" -Arguments $composeArgs -OnOutput {
            param($line)
            Write-Log ("docker: {0}" -f $line)
        }
    }
    if (-not (Get-Command Invoke-WithAuthoritativeDotEnv -ErrorAction SilentlyContinue)) {
        # Fail closed: never run compose unprotected when the helper is absent.
        Write-Log "compose-env.ps1 is missing or failed to load; refusing to run docker compose because the install .env would not be authoritative" "ERROR"
        $exitCode = 1
    } else {
        $result = Invoke-WithAuthoritativeDotEnv -EnvFile $envFile -ScriptBlock $invoke
        $exitCode = $result.ExitCode
    }
} catch {
    Write-Log ("docker compose failed: {0}" -f $_.Exception.GetType().Name) "ERROR"
    $exitCode = 1
} finally {
    Pop-Location
}

if ($exitCode -eq 0) {
    Write-Log "HarpyBot stack is up"
    if (Get-Command Publish-AndroidNoVnc -ErrorAction SilentlyContinue) {
        $null = Update-AndroidNoVncAfterPublish -EnvFile $envFile -Log { param($message) Write-Log $message }
    }
} else {
    Write-Log ("HarpyBot stack failed to start (exit code {0})" -f $exitCode) "ERROR"
}
exit $exitCode

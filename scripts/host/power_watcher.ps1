#Requires -Version 5.1
<#
.SYNOPSIS
    HarpyBot host power watcher: reacts to shutdown-request.json written by the
    worker (pc_off control action), stops the Docker Compose stack and schedules
    the delayed Tuya outlet cut through the authenticated harpy-iac /power/* API.

.DESCRIPTION
    The worker container mounts HARPY_POWER_DIR (default /run/harpy-power,
    host ./power) and writes:

      - shutdown-request.json: {"request_id", "requested_at", "ttl_seconds"}
      - cancel-request.json:   {"request_id", "cancelled_at"}

    One cycle when shutdown-request.json is present:

      1. validate JSON and the TTL (now - requested_at > ttl_seconds): expired
         requests are deleted and logged without any action (for example when
         the watcher was offline when pc_off arrived);
      2. delete shutdown-request.json BEFORE waiting (prevents a shutdown loop
         on the next boot);
      3. wait the cancel window (~30s), periodically checking cancel-request.json
         for the same request_id (consumed/expired/stale files are cleaned);
         if cancelled, log and abort before Docker/Tuya/OS;
      4. run `docker compose stop` on the stack (HARPY_COMPOSE_DIR /
         HARPY_COMPOSE_FILE). If it returns != 0, log clearly and abort the
         cycle: do NOT call /power/schedule-off and do NOT shut down the OS;
      5. only when `docker compose stop` returns 0: POST
         ${HARPY_POWER_API_URL}/power/schedule-off with
         Authorization: Bearer ${HARPY_POWER_API_TOKEN} and body
         {"request_id": "<same uuid>", "delay_seconds": 180}. On HTTP failure
         follow HARPY_POWER_ON_API_ERROR: "continue" (default: log and proceed)
         or "abort" (log and do not shut down);
      6. run the OS shutdown command (`shutdown.exe /s /t 15` on Windows or
         `shutdown -h now` on Linux). If it fails (exit != 0), immediately call
         POST /power/cancel-off with the same request_id and log the incident.

    DRY_RUN=1 (or -DryRun) logs every command and HTTP payload that would run
    without executing `docker compose stop`, real HTTP calls or OS shutdown.

    Configuration (explicit parameter > process env var > <repo>\.env > default):
      HARPY_POWER_API_URL        Function URL base (harpy-iac output power_api_base_url)
      HARPY_POWER_API_TOKEN      same value as SSM /harpy-bot/power-api-token (never logged)
      HARPY_POWER_DIR            host directory shared with the worker (default <repo>\power)
      HARPY_COMPOSE_DIR          stack directory (default <repo>)
      HARPY_COMPOSE_FILE         compose file path/name (default docker-compose.yml)
      HARPY_POWER_ON_API_ERROR   continue (default) | abort
      DRY_RUN                    1/true for the safe dry-run mode

    The daemon loop isolates every poll cycle in try/catch: an unexpected error
    is logged as ERROR and the next cycle still runs (only -Once stops after a
    single cycle).

.PARAMETER Once
    Run a single poll cycle and exit (useful for tests and DRY_RUN validation).

.PARAMETER ShutdownExe
    Override the shutdown executable (tests use a fake script).
#>
[CmdletBinding()]
param(
    [string]$PowerDir,
    [string]$ComposeDir,
    [string]$ComposeFile,
    [string]$PowerApiUrl,
    [string]$PowerApiToken,
    [string]$PowerOnApiError,
    [ValidateRange(1, 3600)]
    [int]$PollSeconds = 5,
    [ValidateRange(0, 300)]
    [int]$CancelWindowSeconds = 30,
    [ValidateRange(1, 60)]
    [int]$CancelPollSeconds = 1,
    [ValidateRange(1, 600)]
    [int]$ShutdownDelaySeconds = 15,
    [string]$LogFile,
    [string]$ShutdownExe,
    [string]$EnvFile,
    [switch]$DryRun,
    [switch]$Once
)

$ErrorActionPreference = "Stop"

$scriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
$repoRoot = Split-Path -Parent (Split-Path -Parent $scriptDir)
if (-not $EnvFile) { $EnvFile = Join-Path $repoRoot ".env" }

$isWindowsOs = [System.Environment]::OSVersion.Platform -eq [System.PlatformID]::Win32NT

function Get-DotEnvValues {
    param([string]$Path)
    $values = @{}
    if (-not $Path -or -not (Test-Path -LiteralPath $Path)) {
        return $values
    }
    foreach ($line in (Get-Content -LiteralPath $Path -ErrorAction SilentlyContinue)) {
        if ($null -eq $line) { continue }
        $trimmed = $line.Trim()
        if (-not $trimmed -or $trimmed.StartsWith("#")) { continue }
        $index = $trimmed.IndexOf("=")
        if ($index -le 0) { continue }
        $key = $trimmed.Substring(0, $index).Trim()
        $value = $trimmed.Substring($index + 1).Trim()
        if ($value.Length -ge 2) {
            $first = $value.Substring(0, 1)
            $last = $value.Substring($value.Length - 1, 1)
            if (($first -eq '"' -and $last -eq '"') -or ($first -eq "'" -and $last -eq "'")) {
                $value = $value.Substring(1, $value.Length - 2)
            }
        }
        if ($key) { $values[$key] = $value }
    }
    return $values
}

function Resolve-Setting {
    param(
        [string]$ParamValue,
        [string]$EnvName,
        [string]$DefaultValue,
        [hashtable]$DotEnv
    )
    if ($ParamValue) { return $ParamValue }
    $processValue = [Environment]::GetEnvironmentVariable($EnvName)
    if ($processValue) { return $processValue }
    if ($DotEnv -and $DotEnv.ContainsKey($EnvName) -and $DotEnv[$EnvName]) {
        return [string]$DotEnv[$EnvName]
    }
    return $DefaultValue
}

$dotEnv = Get-DotEnvValues -Path $EnvFile
$PowerDir = Resolve-Setting -ParamValue $PowerDir -EnvName "HARPY_POWER_DIR" -DefaultValue (Join-Path $repoRoot "power") -DotEnv $dotEnv
$ComposeDir = Resolve-Setting -ParamValue $ComposeDir -EnvName "HARPY_COMPOSE_DIR" -DefaultValue $repoRoot -DotEnv $dotEnv
$ComposeFileSetting = Resolve-Setting -ParamValue $ComposeFile -EnvName "HARPY_COMPOSE_FILE" -DefaultValue "docker-compose.yml" -DotEnv $dotEnv
$PowerApiUrl = Resolve-Setting -ParamValue $PowerApiUrl -EnvName "HARPY_POWER_API_URL" -DefaultValue "" -DotEnv $dotEnv
$PowerApiToken = Resolve-Setting -ParamValue $PowerApiToken -EnvName "HARPY_POWER_API_TOKEN" -DefaultValue "" -DotEnv $dotEnv
$PowerOnApiError = Resolve-Setting -ParamValue $PowerOnApiError -EnvName "HARPY_POWER_ON_API_ERROR" -DefaultValue "continue" -DotEnv $dotEnv
if (-not $LogFile) { $LogFile = Join-Path (Join-Path $repoRoot "logs") "power-watcher.log" }

$dryRunValue = Resolve-Setting -ParamValue "" -EnvName "DRY_RUN" -DefaultValue "" -DotEnv $dotEnv
$dryRunEnabled = [bool]$DryRun
if (-not $dryRunEnabled -and $dryRunValue) {
    $normalizedDryRun = $dryRunValue.Trim().ToLowerInvariant()
    if ($normalizedDryRun -eq "1" -or $normalizedDryRun -eq "true" -or $normalizedDryRun -eq "yes" -or $normalizedDryRun -eq "on") {
        $dryRunEnabled = $true
    }
}
if ($PowerOnApiError) {
    $PowerOnApiError = $PowerOnApiError.Trim().ToLowerInvariant()
} else {
    $PowerOnApiError = "continue"
}
if ($PowerOnApiError -ne "continue" -and $PowerOnApiError -ne "abort") {
    $PowerOnApiError = "continue"
}

$composeDirFull = if ([System.IO.Path]::IsPathRooted($ComposeDir)) { $ComposeDir } else { Join-Path $repoRoot $ComposeDir }
$resolvedComposeFile = $ComposeFileSetting
if (-not [System.IO.Path]::IsPathRooted($resolvedComposeFile)) {
    $resolvedComposeFile = Join-Path $composeDirFull $resolvedComposeFile
}
$resolvedPowerDir = if ([System.IO.Path]::IsPathRooted($PowerDir)) { $PowerDir } else { Join-Path $repoRoot $PowerDir }
$shutdownRequestPath = Join-Path $resolvedPowerDir "shutdown-request.json"
$cancelRequestPath = Join-Path $resolvedPowerDir "cancel-request.json"
if ($ShutdownExe) {
    $shutdownExePath = $ShutdownExe
} elseif ($isWindowsOs) {
    $shutdownExePath = "shutdown.exe"
} else {
    $shutdownExePath = "shutdown"
}
if ($isWindowsOs) {
    $shutdownArgs = @("/s", "/t", [string]$ShutdownDelaySeconds)
} else {
    $shutdownArgs = @("-h", "now")
}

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
        # Logging must never stop the watcher.
    }
    if ([Environment]::UserInteractive) { Write-Host $line }
}

function Remove-FileQuiet {
    param([Parameter(Mandatory = $true)][string]$Path)
    try {
        if (Test-Path -LiteralPath $Path) {
            Remove-Item -LiteralPath $Path -Force -ErrorAction Stop
        }
        return $true
    } catch {
        Write-Log ("Could not remove {0}: {1}" -f (Split-Path -Leaf $Path), $_.Exception.GetType().Name) "ERROR"
        return $false
    }
}

function Test-Number {
    param($Value)
    return ($Value -is [int] -or $Value -is [long] -or $Value -is [double] -or $Value -is [decimal])
}

function Test-ValidGuid {
    param($Value)
    if (-not ($Value -is [string]) -or -not $Value) { return $false }
    $parsed = [guid]::Empty
    return [guid]::TryParse($Value, [ref]$parsed)
}

function Clear-ExpiredCancelRequest {
    if (-not (Test-Path -LiteralPath $cancelRequestPath)) { return }
    $data = $null
    try {
        $data = Get-Content -LiteralPath $cancelRequestPath -Raw -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
    } catch {
        $data = $null
    }
    $expired = $true
    if ($data -and ($data.PSObject.Properties.Name -contains "cancelled_at")) {
        $cancelledAt = $data.cancelled_at
        if (Test-Number $cancelledAt) {
            $now = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
            if (($now - [double]$cancelledAt) -le 300) { $expired = $false }
        }
    }
    if ($expired) {
        if (Remove-FileQuiet -Path $cancelRequestPath) {
            Write-Log "Removed consumed/expired cancel-request.json" "INFO"
        }
    }
}

function Test-CancelRequested {
    param([Parameter(Mandatory = $true)][string]$RequestId)
    if (-not (Test-Path -LiteralPath $cancelRequestPath)) { return $false }
    $data = $null
    try {
        $data = Get-Content -LiteralPath $cancelRequestPath -Raw -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
    } catch {
        $data = $null
    }
    if (-not $data -or -not ($data.PSObject.Properties.Name -contains "request_id")) {
        Remove-FileQuiet -Path $cancelRequestPath | Out-Null
        Write-Log "Removed invalid cancel-request.json" "WARN"
        return $false
    }
    $cancelId = [string]$data.request_id
    if ($cancelId -eq $RequestId) {
        Remove-FileQuiet -Path $cancelRequestPath | Out-Null
        return $true
    }
    Remove-FileQuiet -Path $cancelRequestPath | Out-Null
    Write-Log "Removed stale cancel-request.json for a different request" "WARN"
    return $false
}

$composeEnvScript = Join-Path (Join-Path (Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)) "windows") "compose-env.ps1"
if (Test-Path -LiteralPath $composeEnvScript -PathType Leaf) {
    . $composeEnvScript
}

function Invoke-DockerComposeStop {
    $envFilePath = Join-Path $composeDirFull ".env"
    $arguments = @("compose", "--project-directory", $composeDirFull, "-f", $resolvedComposeFile)
    if (Test-Path -LiteralPath $envFilePath -PathType Leaf) {
        $arguments += @("--env-file", $envFilePath)
    }
    $arguments += @("stop")
    if ($dryRunEnabled) {
        Write-Log ("DRY_RUN: would run: docker {0}" -f ($arguments -join " ")) "INFO"
        return 0
    }
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $output = @()
    $exitCode = 1
    try {
        if (-not (Get-Command Invoke-WithAuthoritativeDotEnv -ErrorAction SilentlyContinue)) {
            # Fail closed: never run compose unprotected when the helper is absent.
            Write-Log "compose-env.ps1 is missing or failed to load; refusing to run docker compose because the install .env would not be authoritative" "ERROR"
            return 1
        }
        $output = Invoke-WithAuthoritativeDotEnv -EnvFile $envFilePath -ScriptBlock {
            & docker @arguments 2>&1 | ForEach-Object { "$_" }
        }
        $exitCode = $LASTEXITCODE
    } catch {
        $exitCode = 1
        $output = @("Failed to start docker: " + $_.Exception.GetType().Name)
    } finally {
        $ErrorActionPreference = $previous
    }
    foreach ($line in $output) {
        if ($line) { Write-Log ("docker: {0}" -f $line) "INFO" }
    }
    if ($null -eq $exitCode) { $exitCode = 1 }
    return [int]$exitCode
}

function Invoke-PowerApiPost {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][hashtable]$Body
    )
    $url = $null
    if ($PowerApiUrl) {
        # Trim whitespace and any trailing slash so HARPY_POWER_API_URL ending in
        # "/" never produces a double slash such as "//power/schedule-off".
        $baseUrl = $PowerApiUrl.Trim().TrimEnd("/")
        if ($baseUrl) { $url = $baseUrl + $Path }
    }
    $bodyJson = $Body | ConvertTo-Json -Compress
    if ($dryRunEnabled) {
        $target = if ($url) { $url } else { "(HARPY_POWER_API_URL not set)" }
        Write-Log ("DRY_RUN: would POST {0} headers={{Authorization: Bearer <redacted>}} body={1}" -f $target, $bodyJson) "INFO"
        return @{ Ok = $true; StatusCode = 0 }
    }
    if (-not $url -or -not $PowerApiToken) {
        Write-Log "Power API request skipped: HARPY_POWER_API_URL or HARPY_POWER_API_TOKEN is not configured" "ERROR"
        return @{ Ok = $false; StatusCode = $null }
    }
    try {
        $headers = @{ Authorization = "Bearer $PowerApiToken" }
        $response = Invoke-WebRequest -Uri $url -Method Post -Headers $headers -ContentType "application/json" -Body $bodyJson -TimeoutSec 10 -UseBasicParsing -ErrorAction Stop
        $statusCode = [int]$response.StatusCode
        if ($statusCode -lt 200 -or $statusCode -ge 300) {
            Write-Log ("Power API POST {0} returned HTTP {1}" -f $Path, $statusCode) "ERROR"
            return @{ Ok = $false; StatusCode = $statusCode }
        }
        Write-Log ("Power API POST {0} succeeded (HTTP {1})" -f $Path, $statusCode) "INFO"
        return @{ Ok = $true; StatusCode = $statusCode }
    } catch {
        $statusCode = $null
        try {
            if ($_.Exception.Response -and $_.Exception.Response.StatusCode) {
                $statusCode = [int]$_.Exception.Response.StatusCode
            }
        } catch {
            $statusCode = $null
        }
        Write-Log ("Power API POST {0} failed: error_type={1} status_code={2}" -f $Path, $_.Exception.GetType().Name, $statusCode) "ERROR"
        return @{ Ok = $false; StatusCode = $statusCode }
    }
}

function Invoke-OsShutdown {
    if ($dryRunEnabled) {
        Write-Log ("DRY_RUN: would run OS shutdown: {0} {1}" -f $shutdownExePath, ($shutdownArgs -join " ")) "INFO"
        return 0
    }
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $output = @()
    $exitCode = 1
    try {
        $output = & $shutdownExePath @shutdownArgs 2>&1 | ForEach-Object { "$_" }
        $exitCode = $LASTEXITCODE
    } catch {
        $exitCode = 1
        $output = @("Failed to start shutdown command: " + $_.Exception.GetType().Name)
    } finally {
        $ErrorActionPreference = $previous
    }
    foreach ($line in $output) {
        if ($line) { Write-Log ("shutdown: {0}" -f $line) "INFO" }
    }
    if ($null -eq $exitCode) { $exitCode = 1 }
    return [int]$exitCode
}

function Invoke-PowerCycle {
    if (-not (Test-Path -LiteralPath $shutdownRequestPath)) { return }

    $request = $null
    try {
        $raw = Get-Content -LiteralPath $shutdownRequestPath -Raw -ErrorAction Stop
        $request = $raw | ConvertFrom-Json -ErrorAction Stop
    } catch {
        Write-Log "Invalid shutdown-request.json (malformed JSON) - removing without action" "ERROR"
        Remove-FileQuiet -Path $shutdownRequestPath | Out-Null
        return
    }
    if (-not $request -or
        -not ($request.PSObject.Properties.Name -contains "request_id") -or
        -not ($request.PSObject.Properties.Name -contains "requested_at") -or
        -not ($request.PSObject.Properties.Name -contains "ttl_seconds") -or
        -not (Test-ValidGuid ([string]$request.request_id)) -or
        -not (Test-Number $request.requested_at) -or
        -not (Test-Number $request.ttl_seconds) -or
        [double]$request.ttl_seconds -le 0) {
        Write-Log "Invalid shutdown-request.json (missing or invalid fields) - removing without action" "ERROR"
        Remove-FileQuiet -Path $shutdownRequestPath | Out-Null
        return
    }

    $requestId = ([guid]::Parse([string]$request.request_id)).ToString()
    $nowEpoch = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    $age = [double]$nowEpoch - [double]$request.requested_at
    $ttl = [double]$request.ttl_seconds
    if ($age -gt $ttl) {
        Write-Log ("shutdown-request expired: request_id={0} age={1}s ttl={2}s - removing without action" -f $requestId, [int]$age, [int]$ttl) "WARN"
        Remove-FileQuiet -Path $shutdownRequestPath | Out-Null
        return
    }

    # Delete the request BEFORE waiting so the next boot can never replay it.
    try {
        Remove-Item -LiteralPath $shutdownRequestPath -Force -ErrorAction Stop
    } catch {
        Write-Log ("Could not delete shutdown-request.json before waiting: {0} - aborting cycle" -f $_.Exception.GetType().Name) "ERROR"
        return
    }
    Clear-ExpiredCancelRequest
    Write-Log ("shutdown-request accepted: request_id={0} ttl={1}s cancel_window={2}s" -f $requestId, [int]$ttl, $CancelWindowSeconds) "INFO"

    $started = Get-Date
    while ($true) {
        if (Test-CancelRequested -RequestId $requestId) {
            Write-Log ("Power-off cancelled during the cancel window: request_id={0} - aborting before Docker/Tuya/OS" -f $requestId) "INFO"
            return
        }
        $elapsed = ((Get-Date) - $started).TotalSeconds
        if ($elapsed -ge [double]$CancelWindowSeconds) { break }
        $wait = [Math]::Min([double]$CancelPollSeconds, [double]$CancelWindowSeconds - $elapsed)
        if ($wait -gt 0) {
            Start-Sleep -Milliseconds ([int]($wait * 1000))
        }
    }

    $dockerExit = Invoke-DockerComposeStop
    if ($dockerExit -ne 0) {
        Write-Log ("docker compose stop failed (exit code {0}) - not calling schedule-off and not shutting down (request_id={1})" -f $dockerExit, $requestId) "ERROR"
        return
    }

    $scheduleResult = Invoke-PowerApiPost -Path "/power/schedule-off" -Body @{ request_id = $requestId; delay_seconds = 180 }
    if (-not $scheduleResult.Ok) {
        if ($PowerOnApiError -eq "abort") {
            Write-Log ("schedule-off failed and HARPY_POWER_ON_API_ERROR=abort - not shutting down the OS (request_id={0})" -f $requestId) "ERROR"
            return
        }
        Write-Log ("schedule-off failed and HARPY_POWER_ON_API_ERROR=continue - proceeding with OS shutdown (request_id={0})" -f $requestId) "WARN"
    }

    $shutdownExit = Invoke-OsShutdown
    if ($shutdownExit -ne 0) {
        Write-Log ("OS shutdown command failed (exit code {0}) - calling /power/cancel-off (request_id={1})" -f $shutdownExit, $requestId) "ERROR"
        $cancelResult = Invoke-PowerApiPost -Path "/power/cancel-off" -Body @{ request_id = $requestId }
        if (-not $cancelResult.Ok) {
            Write-Log ("CRITICAL: /power/cancel-off also failed after shutdown failure (request_id={0})" -f $requestId) "ERROR"
        } else {
            Write-Log ("Cancel-off sent after shutdown failure (request_id={0})" -f $requestId) "WARN"
        }
        return
    }
    Write-Log ("OS shutdown requested; the PC powers off in {0}s if not cancelled (request_id={1})" -f $ShutdownDelaySeconds, $requestId) "INFO"
}

$mode = if ($dryRunEnabled) { "DRY_RUN" } else { "LIVE" }
Write-Log ("Power watcher started. PowerDir={0} ComposeDir={1} ComposeFile={2} Mode={3} PowerOnApiError={4} PollSeconds={5} CancelWindowSeconds={6} Once={7}" -f $resolvedPowerDir, $composeDirFull, $resolvedComposeFile, $mode, $PowerOnApiError, $PollSeconds, $CancelWindowSeconds, [bool]$Once)
Clear-ExpiredCancelRequest

while ($true) {
    # Each poll cycle is isolated: a transient error (locked file, malformed
    # JSON, I/O hiccup) is logged and the daemon keeps polling on the next tick.
    try {
        Invoke-PowerCycle
    } catch {
        $errorType = "Unknown"
        if ($null -ne $_.Exception) { $errorType = $_.Exception.GetType().Name }
        try {
            Write-Log ("Unexpected power watcher cycle error: {0}" -f $errorType) "ERROR"
        } catch {
            # Logging must never stop the watcher loop.
        }
    }
    if ($Once) { break }
    Start-Sleep -Seconds $PollSeconds
}

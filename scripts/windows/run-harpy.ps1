#Requires -Version 5.1
<#
.SYNOPSIS
    Idempotent all-in-one installer/updater for the HarpyBot Windows host.

.DESCRIPTION
    Safe to re-run at any time (first install or future updates):

      1. Verifies Docker is installed and, if the daemon is not running, starts
         Docker Desktop and waits up to -DockerWaitSeconds for the engine.
      2. Manages .env idempotently:
         - missing .env: copies .env.example to .env, generates the dashboard
           session secret, lists the required variables that still need values
           and exits without starting containers;
         - existing .env: never overwrites existing values, appends only new
           keys introduced by .env.example to the end of .env, generates
           HERMES_DASHBOARD_BASIC_AUTH_SECRET when blank/placeholder and warns
           about other required keys that are still empty/placeholder.
      3. Pulls the released GHCR images and runs
         `docker compose up -d --remove-orphans` (no local build; persistent
         volumes and host data directories state/, logs/, workspaces/ and
         addons/ are never removed or overwritten).
      4. Registers or updates the Windows Scheduled Tasks idempotently
         (HarpyBotAgent-Stack and HarpyBotAgent-PowerWatcher, both at boot
         without login as SYSTEM), unless -SkipTasks is passed. The
         boot-without-login tasks require an elevated PowerShell prompt; when
         not elevated this step is skipped with a warning.
      5. Prints the `docker compose ps` status table and the local dashboard
         URL (http://<LOCAL_DASHBOARD_HOST>, default http://harpy.localhost).

    Logs go to <repo>\logs\run-harpy.log. The root-level .\run-harpy.ps1 is a
    thin wrapper that forwards all parameters to this script.

.PARAMETER RepoRoot
    Repository (or runtime bundle) root containing docker-compose.yml and
    .env.example. Defaults to two levels above this script.

.PARAMETER DockerWaitSeconds
    Maximum time to wait for the Docker engine after starting Docker Desktop.

.PARAMETER PollSeconds
    Delay between Docker engine readiness checks.

.PARAMETER SkipTasks
    Skip the Windows Task Scheduler registration/update step and only
    start/update the containers.

.PARAMETER LogFile
    Log file path. Defaults to <repo>\logs\run-harpy.log.

.EXAMPLE
    .\run-harpy.ps1

.EXAMPLE
    .\run-harpy.ps1 -SkipTasks

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\windows\run-harpy.ps1 -SkipTasks
#>
[CmdletBinding()]
param(
    [string]$RepoRoot,
    [ValidateRange(1, 3600)]
    [int]$DockerWaitSeconds = 300,
    [ValidateRange(1, 60)]
    [int]$PollSeconds = 5,
    [switch]$SkipTasks,
    [string]$LogFile
)

$ErrorActionPreference = "Stop"

$scriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
if (-not $RepoRoot) { $RepoRoot = Split-Path -Parent (Split-Path -Parent $scriptDir) }
if (-not $LogFile) { $LogFile = Join-Path (Join-Path $RepoRoot "logs") "run-harpy.log" }

$composeFile = Join-Path $RepoRoot "docker-compose.yml"
$envExample = Join-Path $RepoRoot ".env.example"
$envFile = Join-Path $RepoRoot ".env"
$registerTasksScript = Join-Path $scriptDir "register-tasks.ps1"
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)

$requiredEnvKeys = @(
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "SQS_QUEUE_URL",
    "TELEGRAM_BOT_TOKEN",
    "DEEPSEEK_API_KEY",
    "LLM_MODEL",
    "HERMES_DEFAULT_API_KEY",
    "HERMES_ADMIN_API_KEY",
    "HERMES_GUEST_API_KEY",
    "HERMES_CASA_API_KEY",
    "HERMES_PARTNER_API_KEY",
    "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD",
    "HERMES_DASHBOARD_BASIC_AUTH_SECRET"
)
# Legacy note: existing .env files that still set OPENROUTER_API_KEY keep working
# when DEEPSEEK_API_KEY is empty or still holds the .env.example placeholder;
# seed.py then selects OpenRouter as the primary provider. XAI_API_KEY is
# optional (empty runs DeepSeek-only).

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
        # Logging must never stop the runner.
    }
    if ([Environment]::UserInteractive) { Write-Host $line }
}

function Test-Administrator {
    $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object System.Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)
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

function Test-DockerReady {
    $result = Invoke-NativeCommand -FilePath "docker" -Arguments @("info")
    return ($result.ExitCode -eq 0)
}

function Find-DockerDesktopExecutable {
    $candidates = @()
    if ($env:ProgramFiles) {
        $candidates += (Join-Path $env:ProgramFiles "Docker\Docker\Docker Desktop.exe")
    }
    if (${env:ProgramFiles(x86)}) {
        $candidates += (Join-Path ${env:ProgramFiles(x86)} "Docker\Docker\Docker Desktop.exe")
    }
    if ($env:LOCALAPPDATA) {
        $candidates += (Join-Path $env:LOCALAPPDATA "Docker\Docker\Docker Desktop.exe")
    }
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate) { return $candidate }
    }
    return $null
}

function Initialize-Docker {
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
        Write-Log "Docker CLI not found on PATH - install Docker Desktop first" "ERROR"
        return $false
    }
    if (Test-DockerReady) {
        Write-Log "Docker engine is ready"
        return $true
    }

    $desktopExe = Find-DockerDesktopExecutable
    if (-not $desktopExe) {
        Write-Log "Docker engine is not running and Docker Desktop was not found (expected under Program Files\Docker\Docker)" "ERROR"
        return $false
    }

    $desktopProcess = Get-Process -Name "Docker Desktop" -ErrorAction SilentlyContinue
    if ($null -eq $desktopProcess) {
        Write-Log "Docker engine is not running - starting Docker Desktop..."
        try {
            Start-Process -FilePath $desktopExe | Out-Null
        } catch {
            Write-Log ("Could not start Docker Desktop: {0}" -f $_.Exception.GetType().Name) "ERROR"
            return $false
        }
    } else {
        Write-Log "Docker Desktop is starting - waiting for the engine..."
    }

    Write-Log ("Waiting up to {0}s for the Docker engine..." -f $DockerWaitSeconds)
    $deadline = (Get-Date).AddSeconds($DockerWaitSeconds)
    while ((Get-Date) -lt $deadline) {
        if (Test-DockerReady) {
            Write-Log "Docker engine is ready"
            return $true
        }
        Start-Sleep -Seconds $PollSeconds
    }
    Write-Log ("Docker engine not ready after {0}s" -f $DockerWaitSeconds) "ERROR"
    return $false
}

function Get-EnvValues {
    param([string[]]$Lines)
    $values = @{}
    foreach ($line in $Lines) {
        if ($line -match '^\s*#') { continue }
        if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$') {
            $key = $Matches[1]
            $value = $Matches[2].Trim()
            if ($value.Length -ge 2) {
                $first = $value.Substring(0, 1)
                $last = $value.Substring($value.Length - 1, 1)
                if (($first -eq '"' -and $last -eq '"') -or ($first -eq "'" -and $last -eq "'")) {
                    $value = $value.Substring(1, $value.Length - 2).Trim()
                }
            }
            $values[$key] = $value
        }
    }
    return $values
}

function Test-PlaceholderValue {
    param([string]$Value)
    if ([string]::IsNullOrWhiteSpace($Value)) { return $true }
    $trimmed = $Value.Trim()
    if ($trimmed -match '(?i)replace[-_ ]?(with|me)|change[-_ ]?me|your[-_]') { return $true }
    if ($trimmed -match '123456789012') { return $true }
    return $false
}

function New-RandomHexSecret {
    param([int]$ByteCount = 32)
    $bytes = New-Object byte[] $ByteCount
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $rng.GetBytes($bytes)
    } finally {
        $rng.Dispose()
    }
    $builder = New-Object System.Text.StringBuilder
    foreach ($byte in $bytes) {
        [void]$builder.Append($byte.ToString("x2"))
    }
    return $builder.ToString()
}

function Add-EnvLines {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string[]]$Lines
    )
    if ($Lines.Count -eq 0) { return }
    $content = [System.IO.File]::ReadAllText($Path, [System.Text.Encoding]::UTF8)
    $prefix = ""
    if ($content.Length -gt 0 -and -not $content.EndsWith("`n")) {
        $prefix = [Environment]::NewLine
    }
    $block = ($Lines -join [Environment]::NewLine) + [Environment]::NewLine
    [System.IO.File]::AppendAllText($Path, $prefix + $block, $utf8NoBom)
}

function Set-EnvValue {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Key,
        [Parameter(Mandatory = $true)][string]$Value
    )
    # Rewrites only the matching line; every other line is preserved verbatim.
    $lines = @([System.IO.File]::ReadAllLines($Path, [System.Text.Encoding]::UTF8))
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
    if (-not $replaced) { $updated.Add(("{0}={1}" -f $Key, $Value)) }
    [System.IO.File]::WriteAllLines($Path, $updated.ToArray(), $utf8NoBom)
}

function Update-EnvFile {
    param([Parameter(Mandatory = $true)][string]$Path)
    $envLines = @([System.IO.File]::ReadAllLines($Path, [System.Text.Encoding]::UTF8))
    $templateLines = @([System.IO.File]::ReadAllLines($envExample, [System.Text.Encoding]::UTF8))
    $existingValues = Get-EnvValues -Lines $envLines
    $newLines = New-Object System.Collections.Generic.List[string]
    $seenTemplateKeys = @{}

    foreach ($line in $templateLines) {
        if ($line -match '^\s*#') { continue }
        if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=') {
            $key = $Matches[1]
            if ($seenTemplateKeys.ContainsKey($key)) { continue }
            $seenTemplateKeys[$key] = $true
            if (-not $existingValues.ContainsKey($key)) {
                $newLines.Add($line.TrimEnd())
                Write-Log ("Appending new variable from .env.example: {0}" -f $key)
            }
        }
    }

    if ($newLines.Count -gt 0) {
        Add-EnvLines -Path $Path -Lines $newLines.ToArray()
    } else {
        Write-Log ".env is up to date with .env.example (no missing variables)"
    }
}

function Ensure-DashboardSecret {
    param([Parameter(Mandatory = $true)][string]$Path)
    $lines = @([System.IO.File]::ReadAllLines($Path, [System.Text.Encoding]::UTF8))
    $values = Get-EnvValues -Lines $lines
    $current = ""
    if ($values.ContainsKey("HERMES_DASHBOARD_BASIC_AUTH_SECRET")) {
        $current = [string]$values["HERMES_DASHBOARD_BASIC_AUTH_SECRET"]
    }
    if (Test-PlaceholderValue -Value $current) {
        $secret = New-RandomHexSecret
        Set-EnvValue -Path $Path -Key "HERMES_DASHBOARD_BASIC_AUTH_SECRET" -Value $secret
        Write-Log "Generated HERMES_DASHBOARD_BASIC_AUTH_SECRET in .env"
    }
}

function Get-MissingRequiredEnvKeys {
    param([Parameter(Mandatory = $true)][string]$Path)
    $lines = @([System.IO.File]::ReadAllLines($Path, [System.Text.Encoding]::UTF8))
    $values = Get-EnvValues -Lines $lines
    $missing = New-Object System.Collections.Generic.List[string]
    foreach ($key in $requiredEnvKeys) {
        $value = ""
        if ($values.ContainsKey($key)) { $value = [string]$values[$key] }
        if (Test-PlaceholderValue -Value $value) { $missing.Add($key) }
    }
    return $missing.ToArray()
}

function Initialize-HostDataDirectories {
    param([Parameter(Mandatory = $true)][string]$Root)
    # These host directories are bind-mounted into the containers. Create them
    # when missing but never touch existing contents (workspaces, add-ons and
    # state survive every install/update).
    foreach ($name in @("state", "workspaces", "addons", "power")) {
        $dir = Join-Path $Root $name
        if (-not (Test-Path -LiteralPath $dir -PathType Container)) {
            New-Item -ItemType Directory -Path $dir -Force | Out-Null
            Write-Log ("Created host data directory: {0}" -f $dir)
        }
    }
}

$composeEnvScript = Join-Path $scriptDir "compose-env.ps1"
if (Test-Path -LiteralPath $composeEnvScript -PathType Leaf) {
    . $composeEnvScript
}

function Invoke-Compose {
    param(
        [Parameter(Mandatory = $true)][string[]]$Arguments,
        [Parameter(Mandatory = $true)][string]$Description
    )
    Write-Log $Description
    $composeArgs = @("compose", "--project-directory", $RepoRoot, "-f", $composeFile, "--env-file", $envFile) + @($Arguments)
    $invoke = {
        Invoke-NativeCommand -FilePath "docker" -Arguments $composeArgs -OnOutput {
            param($line)
            Write-Log ("docker: {0}" -f $line)
        }
    }
    if (-not (Get-Command Invoke-WithAuthoritativeDotEnv -ErrorAction SilentlyContinue)) {
        # Fail closed: never run compose unprotected when the helper is absent.
        Write-Log "compose-env.ps1 is missing or failed to load; refusing to run docker compose because the install .env would not be authoritative" "ERROR"
        return 1
    }
    $result = Invoke-WithAuthoritativeDotEnv -EnvFile $envFile -ScriptBlock $invoke
    return $result.ExitCode
}

# ── 0. Basic file checks ─────────────────────────────────────────────────────
if (-not (Test-Path -LiteralPath $composeFile)) {
    Write-Log ("docker-compose.yml not found in {0}" -f $RepoRoot) "ERROR"
    exit 1
}
if (-not (Test-Path -LiteralPath $envExample)) {
    Write-Log (".env.example not found in {0}" -f $RepoRoot) "ERROR"
    exit 1
}

# Host directories are preserved across updates; create missing ones only.
Initialize-HostDataDirectories -Root $RepoRoot

# ── 1. Docker Desktop check ──────────────────────────────────────────────────
Write-Log ("HarpyBot runner started (RepoRoot={0})" -f $RepoRoot)
if (-not (Initialize-Docker)) {
    exit 1
}

# ── 2. Idempotent .env management ────────────────────────────────────────────
if (-not (Test-Path -LiteralPath $envFile)) {
    Copy-Item -LiteralPath $envExample -Destination $envFile
    Write-Log "Created .env from .env.example"
    Ensure-DashboardSecret -Path $envFile
    $missing = @(Get-MissingRequiredEnvKeys -Path $envFile)
    Write-Log "Required variables that still need values in .env:"
    foreach ($key in $missing) {
        Write-Log ("  - {0}" -f $key)
    }
    Write-Log ("Edit {0} and run this script again. No containers were started." -f $envFile)
    exit 0
}

Write-Log "Existing .env found - preserving all existing values"
Update-EnvFile -Path $envFile
Ensure-DashboardSecret -Path $envFile
$missing = @(Get-MissingRequiredEnvKeys -Path $envFile)
if ($missing.Count -gt 0) {
    Write-Log ("Required variables in .env are still empty or placeholder: {0}" -f ($missing -join ", ")) "WARN"
    foreach ($key in $missing) {
        Write-Log ("  - {0}" -f $key) "WARN"
    }
    Write-Log "Update these values in .env if the stack does not start correctly." "WARN"
}

# Publish Android noVNC through harpy-tailscale and record its URL in .env
# before the containers are (re)created, so hermes receives the URL.
$tailscaleNoVncScript = Join-Path $scriptDir "tailscale-novnc.ps1"
if (Test-Path -LiteralPath $tailscaleNoVncScript -PathType Leaf) {
    . $tailscaleNoVncScript
    Sync-AndroidNoVncUrl -EnvFile $envFile -Log { param($message) Write-Log $message }
}

# ── 3. Safe stack start/update (never builds locally, never removes volumes) ─
Push-Location -LiteralPath $RepoRoot
try {
    $pullExit = Invoke-Compose -Arguments @("pull") -Description "Pulling images (docker compose pull)..."
    if ($pullExit -ne 0) {
        Write-Log ("docker compose pull failed (exit code {0})" -f $pullExit) "ERROR"
        exit 1
    }
    $upExit = Invoke-Compose -Arguments @("up", "-d", "--remove-orphans") -Description "Starting/updating containers (docker compose up -d --remove-orphans)..."
    if ($upExit -ne 0) {
        Write-Log ("docker compose up failed (exit code {0})" -f $upExit) "ERROR"
        exit 1
    }
} finally {
    Pop-Location
}

# ── 4. Idempotent Task Scheduler setup ───────────────────────────────────────
$taskError = $false
if ($SkipTasks) {
    Write-Log "Skipping Windows Task Scheduler setup (-SkipTasks)"
} elseif (-not (Test-Path -LiteralPath $registerTasksScript)) {
    Write-Log ("Task registration script not found: {0}" -f $registerTasksScript) "ERROR"
    $taskError = $true
} elseif (-not (Test-Administrator)) {
    Write-Log "Registering the boot-without-login stack task (SYSTEM/AtStartup) requires an elevated PowerShell prompt. Task setup skipped; re-run as Administrator to register/update the tasks." "WARN"
} else {
    try {
        # register-tasks.ps1 uses Register-ScheduledTask -Force, so existing tasks
        # are updated in place and no duplicates are created.
        & $registerTasksScript -RepoRoot $RepoRoot -StackTrigger Startup -PowerWatcherTrigger Startup
        Write-Log "Registered or updated HarpyBotAgent-Stack and HarpyBotAgent-PowerWatcher"
    } catch {
        Write-Log ("Task Scheduler setup failed: {0}" -f $_.Exception.Message) "ERROR"
        $taskError = $true
    }
}

# ── 5. Status summary ────────────────────────────────────────────────────────
Write-Log "HarpyBot container status:"
Push-Location -LiteralPath $RepoRoot
try {
    $psExit = Invoke-Compose -Arguments @("ps") -Description "Listing containers (docker compose ps)..."
} finally {
    Pop-Location
}
if ($psExit -ne 0) {
    Write-Log ("docker compose ps failed (exit code {0})" -f $psExit) "WARN"
}

$envValues = Get-EnvValues -Lines @([System.IO.File]::ReadAllLines($envFile, [System.Text.Encoding]::UTF8))
$dashboardHost = "harpy.localhost"
if ($envValues.ContainsKey("LOCAL_DASHBOARD_HOST")) {
    $configuredHost = ([string]$envValues["LOCAL_DASHBOARD_HOST"]).Trim()
    if ($configuredHost) { $dashboardHost = $configuredHost }
}
Write-Log ("Dashboard URL: http://{0}" -f $dashboardHost)
if (Get-Command Publish-AndroidNoVnc -ErrorAction SilentlyContinue) {
    $null = Update-AndroidNoVncAfterPublish -EnvFile $envFile -Log { param($message) Write-Log $message }
    Write-Log ("Android noVNC URL: {0}" -f (Get-AndroidNoVncUrl -EnvFile $envFile))
}
Write-Log "Logs: docker compose logs -f worker hermes watchtower"

if ($taskError) {
    exit 1
}
exit 0

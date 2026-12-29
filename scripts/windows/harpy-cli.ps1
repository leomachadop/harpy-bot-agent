#Requires -Version 5.1
<#
.SYNOPSIS
    Global `harpy` command-line interface for a HarpyBot Windows installation.

.DESCRIPTION
    Dispatched by the harpy.cmd / harpy.ps1 shims in the install root. Resolves
    the install directory from its own location (two levels above
    scripts\windows), so it works from any terminal working directory.

    Commands:
      harpy                 Alias for `harpy start`.
      harpy start [args]    Runs run-harpy.ps1 (idempotent .env sync, pull,
                            docker compose up -d, task registration, status).
      harpy update [opts]   Downloads the latest (or -Version pinned) Windows
                            release bundle in place preserving .env/state and
                            runs run-harpy.ps1. Options: -Version vX.Y.Z,
                            -SkipTasks.
      harpy restart [svc]   Recreates containers with `docker compose up -d
                            --force-recreate` (optionally only [service]) so
                            .env changes are picked up. Keeps .env, state and
                            Docker volumes.
      harpy stop            Stops containers with `docker compose stop`
                            (keeps .env, state and Docker volumes).
      harpy status          Shows `docker compose ps` and the dashboard URL.
      harpy logs [service]  Tails container logs (all services by default).
      harpy pause [opts]    Stops non-essential containers (Android emulator,
                            add-ons such as VPN or browser) and keeps the core
                            stack running. Options: --keep <name>[,<name>],
                            --dry-run. "harpy pause status" shows the state.
      harpy resume          Starts the containers stopped by harpy pause.
      harpy reset <svc>     Recreates the named Docker volumes of one service
                            after explicit confirmation. Options: --backup,
                            --confirm <svc>, --dry-run.
      harpy help            Shows this help.

.EXAMPLE
    harpy
    harpy update
    harpy update -Version v1.2.0
    harpy restart
    harpy restart hermes
    harpy stop
    harpy status
    harpy logs worker
    harpy pause
    harpy pause --keep whatsapp
    harpy resume
    harpy reset android --backup
#>
$ErrorActionPreference = "Stop"

$scriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
$script:InstallDir = Split-Path -Parent (Split-Path -Parent $scriptDir)
$script:ExitCode = 0

function Write-CliError {
    param([Parameter(Mandatory = $true)][string]$Message)
    [Console]::Error.WriteLine(("harpy: {0}" -f $Message))
}

function Show-Usage {
    Write-Output @'
HarpyBot local agent CLI

Usage:
  harpy                 Run the idempotent setup/update runner (same as harpy start)
  harpy start [args]    Run run-harpy.ps1 (forward -SkipTasks, -DockerWaitSeconds, ...)
  harpy update [opts]   Download the latest Windows release bundle in place and run it
                        Options: -Version vX.Y.Z, -SkipTasks
  harpy restart [svc]   Recreate containers (docker compose up -d --force-recreate),
                        optionally scoping to one service; keeps volumes and data
  harpy stop            Stop containers (docker compose stop); keeps volumes and data
  harpy status          Show docker compose ps and the dashboard URL
  harpy logs [service]  Tail container logs (all services when omitted)
  harpy pause [opts]    Stop non-essential containers (Android emulator, add-ons)
                        and keep the core stack running
                        Options: --keep <name>[,<name>], --dry-run; "pause status"
  harpy resume          Start the containers stopped by harpy pause
  harpy reset <svc>     Recreate one service's named Docker volumes after
                        explicit confirmation; Options: --backup, --confirm <svc>,
                        --dry-run
  harpy help            Show this help
'@
    Write-Output ("Install directory: {0}" -f $script:InstallDir)
}

function Get-EnvValue {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Key,
        [string]$Default = ""
    )
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $Default }
    try {
        $lines = [System.IO.File]::ReadAllLines($Path, [System.Text.Encoding]::UTF8)
    } catch {
        return $Default
    }
    foreach ($line in $lines) {
        if ($line -match '^\s*#') { continue }
        if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$') {
            if ($Matches[1] -ne $Key) { continue }
            $value = $Matches[2].Trim()
            if ($value.Length -ge 2) {
                $first = $value.Substring(0, 1)
                $last = $value.Substring($value.Length - 1, 1)
                if (($first -eq '"' -and $last -eq '"') -or ($first -eq "'" -and $last -eq "'")) {
                    $value = $value.Substring(1, $value.Length - 2).Trim()
                }
            }
            if ($value) { return $value }
            return $Default
        }
    }
    return $Default
}

function Test-DockerCli {
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
        Write-CliError "docker CLI not found on PATH - install/start Docker Desktop first"
        return $false
    }
    return $true
}

$composeEnvScript = Join-Path (Split-Path -Parent $MyInvocation.MyCommand.Path) "compose-env.ps1"
if (Test-Path -LiteralPath $composeEnvScript -PathType Leaf) {
    . $composeEnvScript
}

function Invoke-DockerCli {
    param([Parameter(Mandatory = $true)][string[]]$Arguments)
    # Windows PowerShell 5.1 wraps native stderr output in ErrorRecords that
    # terminate when $ErrorActionPreference is Stop (for example `docker compose
    # up` progress lines). Run docker with Continue, disable the PS 7+ native
    # error preference when present, and use $LASTEXITCODE as the source of truth.
    $previousErrorAction = $ErrorActionPreference
    $nativePreference = Get-Variable -Name "PSNativeCommandUseErrorActionPreference" -ErrorAction SilentlyContinue
    $hadNativePreference = $null -ne $nativePreference
    $previousNativePreference = $null
    if ($hadNativePreference) { $previousNativePreference = $nativePreference.Value }
    $exitCode = 1
    try {
        $ErrorActionPreference = "Continue"
        if ($hadNativePreference) {
            Set-Variable -Name "PSNativeCommandUseErrorActionPreference" -Value $false -Scope Local
        }
        $isCompose = ($Arguments.Count -gt 0 -and $Arguments[0] -eq "compose")
        $envFilePath = Join-Path $script:InstallDir ".env"
        if ($isCompose) {
            # Fail closed: never run compose unprotected when the helper is absent.
            if (-not (Get-Command Invoke-WithAuthoritativeDotEnv -ErrorAction SilentlyContinue)) {
                Write-CliError "compose-env.ps1 is missing or failed to load; refusing to run docker compose because the install .env would not be authoritative"
                $script:ExitCode = 1
                return
            }
            Invoke-WithAuthoritativeDotEnv -EnvFile $envFilePath -ScriptBlock {
                & docker @Arguments
            }
        } else {
            & docker @Arguments
        }
        $exitCode = [int]$LASTEXITCODE
    } catch {
        Write-CliError ("docker failed: {0}" -f $_.Exception.Message)
        $exitCode = 1
    } finally {
        $ErrorActionPreference = $previousErrorAction
        if ($hadNativePreference) {
            Set-Variable -Name "PSNativeCommandUseErrorActionPreference" -Value $previousNativePreference -Scope Local
        }
    }
    $script:ExitCode = $exitCode
}

function Get-WindowsPowerShellPath {
    $candidate = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
    if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
    return "powershell.exe"
}

function Invoke-ScriptFile {
    param(
        [Parameter(Mandatory = $true)][string]$ScriptPath,
        [string[]]$ScriptArgs = @()
    )
    # Spawn Windows PowerShell with -File so tokens such as -SkipTasks are
    # parsed as named parameters by the target script (array splatting in
    # PowerShell would pass them as positional string values instead).
    $psExe = Get-WindowsPowerShellPath
    $arguments = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $ScriptPath)
    $forwarded = @($ScriptArgs)
    if ($forwarded.Count -gt 0) { $arguments += $forwarded }
    & $psExe @arguments
    $script:ExitCode = $LASTEXITCODE
}

function Get-ComposeArgumentPrefix {
    $composeFile = Join-Path $script:InstallDir "docker-compose.yml"
    $envFile = Join-Path $script:InstallDir ".env"
    $composeArgs = @("compose", "--project-directory", $script:InstallDir, "-f", $composeFile)
    if (Test-Path -LiteralPath $envFile -PathType Leaf) {
        $composeArgs += @("--env-file", $envFile)
    }
    return $composeArgs
}

function Invoke-Start {
    param([string[]]$RestArgs = @())
    $runner = Join-Path $script:InstallDir "run-harpy.ps1"
    if (-not (Test-Path -LiteralPath $runner -PathType Leaf)) {
        Write-CliError ("run-harpy.ps1 not found in {0}" -f $script:InstallDir)
        $script:ExitCode = 1
        return
    }
    Invoke-ScriptFile -ScriptPath $runner -ScriptArgs @($RestArgs)
}

function Invoke-Update {
    param([string[]]$RestArgs = @())
    $installer = Join-Path $script:InstallDir "install.ps1"
    if (-not (Test-Path -LiteralPath $installer -PathType Leaf)) {
        Write-CliError ("install.ps1 not found in {0}; re-run the HarpyBot one-line installer" -f $script:InstallDir)
        $script:ExitCode = 1
        return
    }
    $arguments = @($RestArgs)
    $installerArgs = New-Object System.Collections.Generic.List[string]
    $installerArgs.Add("-InstallDir")
    $installerArgs.Add($script:InstallDir)
    $index = 0
    while ($index -lt $arguments.Count) {
        $arg = [string]$arguments[$index]
        if ($arg -eq "-SkipTasks") {
            $installerArgs.Add("-SkipTasks")
            $index += 1
        } elseif ($arg -eq "-Version" -or $arg -eq "--version") {
            if ($index + 1 -ge $arguments.Count) {
                Write-CliError "-Version requires a value like v1.2.0"
                $script:ExitCode = 2
                return
            }
            $installerArgs.Add("-Version")
            $installerArgs.Add([string]$arguments[$index + 1])
            $index += 2
        } elseif ($arg -match '^-Version=(.+)$') {
            $installerArgs.Add("-Version")
            $installerArgs.Add($Matches[1])
            $index += 1
        } elseif ($arg -notmatch '^-' -and $arg -match '^v?\d+\.\d+\.\d+$') {
            $installerArgs.Add("-Version")
            $installerArgs.Add($arg)
            $index += 1
        } else {
            Write-CliError ("unknown update option: {0}" -f $arg)
            $script:ExitCode = 2
            return
        }
    }
    $callArgs = $installerArgs.ToArray()
    Invoke-ScriptFile -ScriptPath $installer -ScriptArgs $callArgs
}

function Test-ComposeFile {
    $composeFile = Join-Path $script:InstallDir "docker-compose.yml"
    if (-not (Test-Path -LiteralPath $composeFile -PathType Leaf)) {
        Write-CliError ("docker-compose.yml not found in {0}" -f $script:InstallDir)
        $script:ExitCode = 1
        return $false
    }
    return $true
}

function Invoke-Restart {
    param([string[]]$RestArgs = @())
    $arguments = @($RestArgs)
    $service = ""
    if ($arguments.Count -gt 1) {
        Write-CliError "harpy restart accepts at most one service name"
        $script:ExitCode = 2
        return
    }
    if ($arguments.Count -eq 1) {
        $value = [string]$arguments[0]
        if ($value -match '^-') {
            Write-CliError ("unknown restart option: {0}" -f $value)
            $script:ExitCode = 2
            return
        }
        if ($value -notmatch '^[A-Za-z0-9][A-Za-z0-9_.-]*$') {
            Write-CliError ("invalid service name: {0}" -f $value)
            $script:ExitCode = 2
            return
        }
        $service = $value
    }
    if (-not (Test-ComposeFile)) { return }
    if (-not (Test-DockerCli)) {
        $script:ExitCode = 1
        return
    }
    $composeArgs = @(Get-ComposeArgumentPrefix)
    $composeArgs += @("up", "-d", "--force-recreate")
    if ($service) { $composeArgs += $service }
    Invoke-DockerCli -Arguments $composeArgs
}

function Invoke-Stop {
    param([string[]]$RestArgs = @())
    $arguments = @($RestArgs)
    if ($arguments.Count -gt 0) {
        Write-CliError ("unexpected stop argument: {0}" -f $arguments[0])
        $script:ExitCode = 2
        return
    }
    if (-not (Test-ComposeFile)) { return }
    if (-not (Test-DockerCli)) {
        $script:ExitCode = 1
        return
    }
    $composeArgs = @(Get-ComposeArgumentPrefix)
    $composeArgs += @("stop")
    Invoke-DockerCli -Arguments $composeArgs
}

function Invoke-Status {
    $composeFile = Join-Path $script:InstallDir "docker-compose.yml"
    $envFile = Join-Path $script:InstallDir ".env"
    if (-not (Test-Path -LiteralPath $composeFile -PathType Leaf)) {
        Write-CliError ("docker-compose.yml not found in {0}" -f $script:InstallDir)
        $script:ExitCode = 1
        return
    }
    $dashboardHost = Get-EnvValue -Path $envFile -Key "LOCAL_DASHBOARD_HOST" -Default "harpy.localhost"
    if (-not $dashboardHost) { $dashboardHost = "harpy.localhost" }
    Write-Output ("HarpyBot install: {0}" -f $script:InstallDir)
    $versionFile = Join-Path $script:InstallDir ".harpy-version"
    if (Test-Path -LiteralPath $versionFile -PathType Leaf) {
        try {
            $version = ([System.IO.File]::ReadAllText($versionFile, [System.Text.Encoding]::UTF8)).Trim()
            if ($version) { Write-Output ("Installed release: {0}" -f $version) }
        } catch {
            # Version marker is informational only.
        }
    }
    if (Test-DockerCli) {
        $composeArgs = @(Get-ComposeArgumentPrefix)
        $composeArgs += "ps"
        Invoke-DockerCli -Arguments $composeArgs
    } else {
        $script:ExitCode = 1
    }
    Write-Output ("Dashboard URL: http://{0}" -f $dashboardHost)
    $tailscaleNoVncScript = Join-Path $scriptDir "tailscale-novnc.ps1"
    if (Test-Path -LiteralPath $tailscaleNoVncScript -PathType Leaf) {
        . $tailscaleNoVncScript
        Write-Output ("Android noVNC URL: {0}" -f (Get-AndroidNoVncUrl -EnvFile $envFile))
    }
}

function Invoke-Logs {
    param([string[]]$RestArgs = @())
    $composeFile = Join-Path $script:InstallDir "docker-compose.yml"
    if (-not (Test-Path -LiteralPath $composeFile -PathType Leaf)) {
        Write-CliError ("docker-compose.yml not found in {0}" -f $script:InstallDir)
        $script:ExitCode = 1
        return
    }
    if (-not (Test-DockerCli)) {
        $script:ExitCode = 1
        return
    }
    $composeArgs = @(Get-ComposeArgumentPrefix)
    $composeArgs += @("logs", "-f")
    $arguments = @($RestArgs)
    if ($arguments.Count -gt 0) {
        $composeArgs += $arguments
    }
    Invoke-DockerCli -Arguments $composeArgs
}

$lifecycleScript = Join-Path $scriptDir "harpy-lifecycle.ps1"
if (Test-Path -LiteralPath $lifecycleScript -PathType Leaf) {
    . $lifecycleScript
}

$cliArgs = @($args)
if ($cliArgs.Count -eq 0) {
    Invoke-Start -RestArgs @()
} else {
    $command = ([string]$cliArgs[0]).ToLowerInvariant()
    $rest = @()
    if ($cliArgs.Count -gt 1) {
        $rest = @($cliArgs[1..($cliArgs.Count - 1)])
    }
    switch ($command) {
        "start" { Invoke-Start -RestArgs $rest }
        "update" { Invoke-Update -RestArgs $rest }
        "restart" { Invoke-Restart -RestArgs $rest }
        "stop" { Invoke-Stop -RestArgs $rest }
        "status" { Invoke-Status }
        "logs" { Invoke-Logs -RestArgs $rest }
        { $_ -in @("pause", "resume", "reset") } {
            if (-not (Get-Command ("Invoke-" + $command) -ErrorAction SilentlyContinue)) {
                Write-CliError "scripts\windows\harpy-lifecycle.ps1 not found; re-run harpy update"
                $script:ExitCode = 1
            } elseif ($command -eq "pause") {
                Invoke-Pause -RestArgs $rest
            } elseif ($command -eq "resume") {
                Invoke-Resume -RestArgs $rest
            } else {
                Invoke-Reset -RestArgs $rest
            }
        }
        "help" { Show-Usage; $script:ExitCode = 0 }
        "-h" { Show-Usage; $script:ExitCode = 0 }
        "--help" { Show-Usage; $script:ExitCode = 0 }
        default {
            Write-CliError ("unknown command: {0}" -f $cliArgs[0])
            Write-Output "Run 'harpy help' for usage."
            $script:ExitCode = 2
        }
    }
}
exit $script:ExitCode

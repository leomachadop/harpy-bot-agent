#Requires -Version 5.1
<#
.SYNOPSIS
    Registers the HarpyBot Windows Scheduled Tasks (stack startup and host power watcher).

.DESCRIPTION
    Creates/updates two tasks (run this from an elevated Windows PowerShell prompt when a
    Startup trigger is used):

      HarpyBotAgent-Stack
        Runs scripts\windows\start-stack.ps1 (waits for the Docker engine, then
        `docker compose up -d`). Default trigger: AtStartup as SYSTEM, i.e. it
        runs without any user logging in - this requires the Docker engine to
        start as a system service (for Docker Desktop see README.md).

      HarpyBotAgent-PowerWatcher
        Runs scripts\host\power_watcher.ps1 (consumes shutdown-request.json /
        cancel-request.json from the power dir, stops the stack, schedules the
        delayed Tuya outlet cut and shuts the PC down). Registered with:
          - unlimited execution time (ExecutionTimeLimit PT0S);
          - automatic restart on failure (3 attempts, 1 minute apart);
          - DisallowStartIfOnBatteries = $false and StopIfGoingOnBatteries = $false;
          - a 5-minute repetition trigger so a silent exit is restarted
            (MultipleInstances IgnoreNew skips the tick while the daemon is alive).
        Default trigger: AtStartup as SYSTEM (no login required and no interactive
        console window). -PowerWatcherTrigger Logon runs it as the current user
        instead; on Windows 11 with Windows Terminal as the default terminal an
        interactive hidden console is hosted by a visible Windows Terminal window,
        and closing that window stops the watcher - prefer Startup/SYSTEM.

    Use -StackTrigger Logon and/or -PowerWatcherTrigger Logon to change the
    triggers. The script only registers the tasks; it does not start them so
    the stack is not launched unexpectedly. After registering, start them with:

        Start-ScheduledTask -TaskName HarpyBotAgent-Stack
        Start-ScheduledTask -TaskName HarpyBotAgent-PowerWatcher

.PARAMETER RepoRoot
    Repository root. Defaults to two levels above this script.

.PARAMETER StackTrigger
    Startup (default, SYSTEM, no user login required) or Logon (current user).

.PARAMETER PowerWatcherTrigger
    Startup (default, SYSTEM, no user login required) or Logon (current user).

.PARAMETER TaskUser
    Account used for Logon triggers. Defaults to the current user.

.PARAMETER SkipStackTask
    Do not register HarpyBotAgent-Stack.

.PARAMETER SkipPowerWatcherTask
    Do not register HarpyBotAgent-PowerWatcher.
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$RepoRoot,
    [ValidateSet("Startup", "Logon")]
    [string]$StackTrigger = "Startup",
    [ValidateSet("Startup", "Logon")]
    [string]$PowerWatcherTrigger = "Startup",
    [string]$TaskUser,
    [switch]$SkipStackTask,
    [switch]$SkipPowerWatcherTask
)

$ErrorActionPreference = "Stop"

$scriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
if (-not $RepoRoot) { $RepoRoot = Split-Path -Parent (Split-Path -Parent $scriptDir) }
if (-not $TaskUser) { $TaskUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name }

$stackTaskName = "HarpyBotAgent-Stack"
$powerWatcherTaskName = "HarpyBotAgent-PowerWatcher"
$startStackScript = Join-Path $scriptDir "start-stack.ps1"
$powerWatcherScript = Join-Path (Join-Path (Join-Path $RepoRoot "scripts") "host") "power_watcher.ps1"
$psExe = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"

function Test-Administrator {
    $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object System.Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Quote-Arg {
    param([Parameter(Mandatory = $true)][string]$Value)
    return '"' + ($Value -replace '"', '\"') + '"'
}

function New-TaskAction {
    param([Parameter(Mandatory = $true)][string]$ScriptPath, [string[]]$ExtraArgs = @())
    $parts = @(
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy", "Bypass",
        "-WindowStyle", "Hidden",
        "-File", (Quote-Arg $ScriptPath)
    ) + $ExtraArgs
    $argumentString = $parts -join " "
    return New-ScheduledTaskAction -Execute $psExe -Argument $argumentString
}

function New-TaskPrincipal {
    param([Parameter(Mandatory = $true)][string]$Trigger)
    if ($Trigger -eq "Startup") {
        return New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
    }
    return New-ScheduledTaskPrincipal -UserId $TaskUser -LogonType Interactive -RunLevel Limited
}

function New-TaskTrigger {
    param([Parameter(Mandatory = $true)][string]$Trigger)
    if ($Trigger -eq "Startup") {
        return New-ScheduledTaskTrigger -AtStartup
    }
    return New-ScheduledTaskTrigger -AtLogOn -User $TaskUser
}

function Add-RepetitionSafeguard {
    param([Parameter(Mandatory = $true)]$Trigger)
    # Task Scheduler only restarts a task on failure (exit != 0). A watcher that
    # exits cleanly (exit 0) would stay Ready until the next logon/boot, so the
    # trigger repeats every 5 minutes; MultipleInstances=IgnoreNew makes the tick
    # a no-op while the daemon is still running.
    $template = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 5)
    $Trigger.Repetition = $template.Repetition
    return $Trigger
}

if (-not $SkipStackTask -and -not (Test-Path -LiteralPath $startStackScript)) {
    throw "Missing script: $startStackScript"
}
if (-not $SkipPowerWatcherTask -and -not (Test-Path -LiteralPath $powerWatcherScript)) {
    throw "Missing script: $powerWatcherScript"
}

$needsAdmin = (-not $SkipStackTask -and $StackTrigger -eq "Startup") -or (-not $SkipPowerWatcherTask -and $PowerWatcherTrigger -eq "Startup")
if ($needsAdmin -and -not (Test-Administrator)) {
    throw "Registering a Startup (SYSTEM) task requires an elevated PowerShell prompt. Re-run as Administrator, or use -StackTrigger Logon -PowerWatcherTrigger Logon."
}

if (-not $SkipStackTask) {
    $stackAction = New-TaskAction -ScriptPath $startStackScript -ExtraArgs @("-RepoRoot", (Quote-Arg $RepoRoot))
    $stackPrincipal = New-TaskPrincipal -Trigger $StackTrigger
    $stackTaskTrigger = New-TaskTrigger -Trigger $StackTrigger
    $stackSettings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -StartWhenAvailable `
        -ExecutionTimeLimit (New-TimeSpan -Minutes 15) `
        -RestartCount 3 `
        -RestartInterval (New-TimeSpan -Minutes 1) `
        -MultipleInstances IgnoreNew
    if ($PSCmdlet.ShouldProcess($stackTaskName, "Register scheduled task (trigger: $StackTrigger)")) {
        Register-ScheduledTask `
            -TaskName $stackTaskName `
            -Action $stackAction `
            -Trigger $stackTaskTrigger `
            -Principal $stackPrincipal `
            -Settings $stackSettings `
            -Description "Waits for Docker and starts the HarpyBot stack (docker compose up -d)." `
            -Force | Out-Null
        Write-Host ("Registered {0} (trigger: {1})" -f $stackTaskName, $StackTrigger)
    }
}

if (-not $SkipPowerWatcherTask) {
    $powerWatcherAction = New-TaskAction -ScriptPath $powerWatcherScript
    $powerWatcherPrincipal = New-TaskPrincipal -Trigger $PowerWatcherTrigger
    $powerWatcherTaskTrigger = Add-RepetitionSafeguard -Trigger (New-TaskTrigger -Trigger $PowerWatcherTrigger)
    $powerWatcherSettings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -StartWhenAvailable `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -RestartCount 3 `
        -RestartInterval (New-TimeSpan -Minutes 1) `
        -MultipleInstances IgnoreNew
    if ($PSCmdlet.ShouldProcess($powerWatcherTaskName, "Register scheduled task (trigger: $PowerWatcherTrigger)")) {
        Register-ScheduledTask `
            -TaskName $powerWatcherTaskName `
            -Action $powerWatcherAction `
            -Trigger $powerWatcherTaskTrigger `
            -Principal $powerWatcherPrincipal `
            -Settings $powerWatcherSettings `
            -Description "Host power watcher: reacts to shutdown-request.json in the power dir, runs docker compose stop and schedules the delayed Tuya cut via harpy-iac /power/*. DRY_RUN is controlled by DRY_RUN in .env." `
            -Force | Out-Null
        Write-Host ("Registered {0} (trigger: {1})" -f $powerWatcherTaskName, $PowerWatcherTrigger)
    }
}

Write-Host ""
Write-Host "Next steps (the tasks were registered but not started):"
if (-not $SkipStackTask) {
    Write-Host ("  Start-ScheduledTask -TaskName {0}" -f $stackTaskName)
}
if (-not $SkipPowerWatcherTask) {
    Write-Host ("  Start-ScheduledTask -TaskName {0}" -f $powerWatcherTaskName)
}
Write-Host "  Get-ScheduledTask -TaskName 'HarpyBotAgent-*' | Get-ScheduledTaskInfo"

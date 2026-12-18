#Requires -Version 5.1
<#
.SYNOPSIS
    Registers the HarpyBot Windows Scheduled Tasks (stack startup and shutdown watchdog).

.DESCRIPTION
    Creates two tasks (run this from an elevated Windows PowerShell prompt when a
    Startup trigger is used):

      HarpyBotAgent-Stack
        Runs scripts\windows\start-stack.ps1 (waits for the Docker engine, then
        `docker compose up -d`). Default trigger: AtStartup as SYSTEM, i.e. it
        runs without any user logging in - this requires the Docker engine to
        start as a system service (for Docker Desktop see README.md).

      HarpyBotAgent-ShutdownWatchdog
        Runs scripts\windows\shutdown-watchdog.ps1 (watches state\shutdown.signal
        and runs `shutdown /s /t <delay>`). Default trigger: AtLogOn for the
        current user.

    Use -StackTrigger Logon and/or -WatchdogTrigger Startup to change the
    triggers. The script only registers the tasks; it does not start them so
    the stack is not launched unexpectedly. After registering, start them with:

        Start-ScheduledTask -TaskName HarpyBotAgent-Stack
        Start-ScheduledTask -TaskName HarpyBotAgent-ShutdownWatchdog

.PARAMETER RepoRoot
    Repository root. Defaults to two levels above this script.

.PARAMETER StackTrigger
    Startup (default, SYSTEM, no user login required) or Logon (current user).

.PARAMETER WatchdogTrigger
    Logon (default, current user) or Startup (SYSTEM).

.PARAMETER ShutdownDelaySeconds
    Delay passed to `shutdown.exe /t` by the watchdog (default 15).

.PARAMETER TaskUser
    Account used for Logon triggers. Defaults to the current user.

.PARAMETER SkipStackTask
    Do not register HarpyBotAgent-Stack.

.PARAMETER SkipWatchdogTask
    Do not register HarpyBotAgent-ShutdownWatchdog.
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$RepoRoot,
    [ValidateSet("Startup", "Logon")]
    [string]$StackTrigger = "Startup",
    [ValidateSet("Logon", "Startup")]
    [string]$WatchdogTrigger = "Logon",
    [ValidateRange(0, 600)]
    [int]$ShutdownDelaySeconds = 15,
    [string]$TaskUser,
    [switch]$SkipStackTask,
    [switch]$SkipWatchdogTask
)

$ErrorActionPreference = "Stop"

$scriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
if (-not $RepoRoot) { $RepoRoot = Split-Path -Parent (Split-Path -Parent $scriptDir) }
if (-not $TaskUser) { $TaskUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name }

$stackTaskName = "HarpyBotAgent-Stack"
$watchdogTaskName = "HarpyBotAgent-ShutdownWatchdog"
$startStackScript = Join-Path $scriptDir "start-stack.ps1"
$watchdogScript = Join-Path $scriptDir "shutdown-watchdog.ps1"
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

if (-not $SkipStackTask -and -not (Test-Path -LiteralPath $startStackScript)) {
    throw "Missing script: $startStackScript"
}
if (-not $SkipWatchdogTask -and -not (Test-Path -LiteralPath $watchdogScript)) {
    throw "Missing script: $watchdogScript"
}

$needsAdmin = (-not $SkipStackTask -and $StackTrigger -eq "Startup") -or (-not $SkipWatchdogTask -and $WatchdogTrigger -eq "Startup")
if ($needsAdmin -and -not (Test-Administrator)) {
    throw "Registering a Startup (SYSTEM) task requires an elevated PowerShell prompt. Re-run as Administrator, or use -StackTrigger Logon / -WatchdogTrigger Logon."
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

if (-not $SkipWatchdogTask) {
    $watchdogAction = New-TaskAction -ScriptPath $watchdogScript -ExtraArgs @(
        "-StateDir", (Quote-Arg (Join-Path $RepoRoot "state")),
        "-ShutdownDelaySeconds", [string]$ShutdownDelaySeconds
    )
    $watchdogPrincipal = New-TaskPrincipal -Trigger $WatchdogTrigger
    $watchdogTaskTrigger = New-TaskTrigger -Trigger $WatchdogTrigger
    $watchdogSettings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -StartWhenAvailable `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -RestartCount 3 `
        -RestartInterval (New-TimeSpan -Minutes 1) `
        -MultipleInstances IgnoreNew
    if ($PSCmdlet.ShouldProcess($watchdogTaskName, "Register scheduled task (trigger: $WatchdogTrigger)")) {
        Register-ScheduledTask `
            -TaskName $watchdogTaskName `
            -Action $watchdogAction `
            -Trigger $watchdogTaskTrigger `
            -Principal $watchdogPrincipal `
            -Settings $watchdogSettings `
            -Description "Watches state\shutdown.signal and runs shutdown.exe /s /t $ShutdownDelaySeconds when the admin asks Harpy to turn off the PC." `
            -Force | Out-Null
        Write-Host ("Registered {0} (trigger: {1})" -f $watchdogTaskName, $WatchdogTrigger)
    }
}

Write-Host ""
Write-Host "Next steps (the tasks were registered but not started):"
if (-not $SkipStackTask) {
    Write-Host ("  Start-ScheduledTask -TaskName {0}" -f $stackTaskName)
}
if (-not $SkipWatchdogTask) {
    Write-Host ("  Start-ScheduledTask -TaskName {0}" -f $watchdogTaskName)
}
Write-Host "  Get-ScheduledTask -TaskName 'HarpyBotAgent-*' | Get-ScheduledTaskInfo"

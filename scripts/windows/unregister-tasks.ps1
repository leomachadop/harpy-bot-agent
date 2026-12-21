#Requires -Version 5.1
<#
.SYNOPSIS
    Removes the HarpyBot Windows Scheduled Tasks registered by register-tasks.ps1.

.DESCRIPTION
    Removes HarpyBotAgent-Stack and HarpyBotAgent-PowerWatcher.

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\windows\unregister-tasks.ps1
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string[]]$TaskNames = @("HarpyBotAgent-Stack", "HarpyBotAgent-PowerWatcher")
)

$ErrorActionPreference = "Stop"

foreach ($name in $TaskNames) {
    $task = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    if ($null -eq $task) {
        Write-Host ("Task not found: {0}" -f $name)
        continue
    }
    if ($PSCmdlet.ShouldProcess($name, "Stop and unregister scheduled task")) {
        try {
            Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
        } catch {
            # Task may not be running.
        }
        Unregister-ScheduledTask -TaskName $name -Confirm:$false
        Write-Host ("Removed {0}" -f $name)
    }
}

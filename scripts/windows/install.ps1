#Requires -Version 5.1
<#
.SYNOPSIS
    Forwards to the root install.ps1 installer/updater.

.DESCRIPTION
    The root install.ps1 is self-contained because it is also executed via
    `irm https://raw.githubusercontent.com/leomachadop/harpy-bot-agent/main/install.ps1 | iex`.
    This wrapper keeps the scripts\windows\install.ps1 entry point working with
    the same parameters and exit code:

        .\scripts\windows\install.ps1
        .\scripts\windows\install.ps1 -InstallDir C:\Tools\harpy-bot -Version v1.2.0

.PARAMETER InstallDir
    Target directory (defaults to an existing install on PATH, else
    %USERPROFILE%\harpy-bot).

.PARAMETER Version
    Release tag to pin (vX.Y.Z or X.Y.Z). Defaults to the latest release.

.PARAMETER ZipPath
    Optional local release bundle zip (offline install/update).

.PARAMETER SkipRun
    Skip running run-harpy.ps1 after the update.

.PARAMETER SkipTasks
    Forwarded to run-harpy.ps1 to skip Task Scheduler registration.

.PARAMETER SkipPathRegistration
    Do not modify the Windows User PATH.
#>
[CmdletBinding()]
param(
    [string]$InstallDir,
    [string]$Version,
    [string]$ZipPath,
    [switch]$SkipRun,
    [switch]$SkipTasks,
    [switch]$SkipPathRegistration
)

$ErrorActionPreference = "Stop"

$scriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
$rootDir = Split-Path -Parent (Split-Path -Parent $scriptDir)
$installer = Join-Path $rootDir "install.ps1"
if (-not (Test-Path -LiteralPath $installer -PathType Leaf)) {
    Write-Output ("install.ps1 not found at {0}" -f $installer)
    exit 1
}
& $installer @PSBoundParameters
exit $LASTEXITCODE

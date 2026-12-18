#Requires -Version 5.1
<#
.SYNOPSIS
    Root entrypoint for the HarpyBot Windows setup/update runner.

.DESCRIPTION
    Thin wrapper that forwards every parameter to scripts\windows\run-harpy.ps1
    so the idempotent runner can be started directly from the repository root
    (or from the extracted harpy-bot-windows-vX.Y.Z.zip bundle):

        .\run-harpy.ps1
        .\run-harpy.ps1 -SkipTasks
        .\run-harpy.ps1 -DockerWaitSeconds 120

    The implementation lives in scripts\windows\run-harpy.ps1 and resolves the
    repository root from its own location, so this wrapper works regardless of
    the current working directory and never removes volumes or overwrites .env.

.PARAMETER RepoRoot
    Repository (or runtime bundle) root containing docker-compose.yml and
    .env.example. Defaults to the repository root.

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
    .\run-harpy.ps1 -SkipTasks -DockerWaitSeconds 120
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

$rootDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
$runner = Join-Path (Join-Path (Join-Path $rootDir "scripts") "windows") "run-harpy.ps1"
if (-not (Test-Path -LiteralPath $runner)) {
    Write-Output ("run-harpy.ps1 not found at {0}" -f $runner)
    exit 1
}

& $runner @PSBoundParameters
exit $LASTEXITCODE

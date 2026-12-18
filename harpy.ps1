#Requires -Version 5.1
<#
.SYNOPSIS
    Lightweight PowerShell shim for the global `harpy` command.

.DESCRIPTION
    Dispatches to scripts\windows\harpy-cli.ps1 relative to this file (or its
    parent directory, supporting a bin\ layout) and forwards every argument and
    the exit code. The cmd.exe shim harpy.cmd calls the same CLI.
#>
$ErrorActionPreference = "Stop"

$shimDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
$candidates = @(
    (Join-Path (Join-Path (Join-Path $shimDir "scripts") "windows") "harpy-cli.ps1"),
    (Join-Path (Join-Path (Join-Path (Split-Path -Parent $shimDir) "scripts") "windows") "harpy-cli.ps1")
)
$cli = $null
foreach ($candidate in $candidates) {
    if (Test-Path -LiteralPath $candidate -PathType Leaf) {
        $cli = $candidate
        break
    }
}
if (-not $cli) {
    [Console]::Error.WriteLine("harpy: scripts\windows\harpy-cli.ps1 not found")
    exit 1
}
& $cli @args
exit $LASTEXITCODE

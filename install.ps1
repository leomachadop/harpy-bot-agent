#Requires -Version 5.1
<#
.SYNOPSIS
    Idempotent installer/updater for the HarpyBot Windows host with a global `harpy` command.

.DESCRIPTION
    Installs HarpyBot into %USERPROFILE%\harpy-bot (or updates an existing
    installation in place). It is safe to re-run at any time: existing .env
    values, host state/ (activity heartbeats and session state),
    logs/, workspaces/ (per-user files), addons/ (admin add-ons) and Docker
    volumes (harpy_hermes_data, including profile memory/sessions) are never
    overwritten or deleted.

    This script is self-contained on purpose so it also works through the
    remote one-liner:

        irm https://raw.githubusercontent.com/leomachadop/harpy-bot-agent/main/install.ps1 | iex

    or locally from a repository checkout / release bundle:

        .\install.ps1
        .\install.ps1 -InstallDir C:\Tools\harpy-bot
        .\install.ps1 -Version v1.2.0

    Steps:
      1. Resolve the install directory: -InstallDir, else an existing install
         found on PATH (so updates land in place), else %USERPROFILE%\harpy-bot.
      2. Download the latest (or -Version pinned) GitHub Release asset
         harpy-bot-windows-vX.Y.Z.zip from leomachadop/harpy-bot-agent, or use
         a local bundle with -ZipPath.
      3. Extract the bundle to a temporary staging directory and copy only the
         managed runtime files into the install directory
         (docker-compose.yml, Caddyfile, .env.example, run-harpy.ps1,
         scripts/windows/, README.md, install.ps1, harpy.cmd, harpy.ps1).
         `.env`, `state/`, `logs/`, `workspaces/` and `addons/` are never
         overwritten or deleted, and no Docker volume is ever removed.
      4. Register the install directory in the Windows User PATH idempotently
         (no duplicate entries) and broadcast WM_SETTINGCHANGE so new
         terminals pick up the `harpy` command immediately. The lightweight
         shims harpy.cmd / harpy.ps1 dispatch to scripts\windows\harpy-cli.ps1.
      5. Run run-harpy.ps1 (idempotent .env sync + pull + docker compose up -d),
         unless -SkipRun is passed. -SkipTasks is forwarded to run-harpy.ps1.

.PARAMETER InstallDir
    Target directory. Defaults to an existing HarpyBot install found on PATH,
    otherwise %USERPROFILE%\harpy-bot.

.PARAMETER Version
    Optional release tag to pin, with or without a leading "v" (for example
    v1.2.0 or 1.2.0). Defaults to the latest GitHub Release.

.PARAMETER ZipPath
    Optional local release bundle zip (offline install/update/testing); skips
    the GitHub download.

.PARAMETER SkipRun
    Only install/update the runtime files, PATH and shims; do not run
    run-harpy.ps1 afterwards.

.PARAMETER SkipTasks
    Forwarded to run-harpy.ps1 to skip Windows Task Scheduler registration.

.PARAMETER SkipPathRegistration
    Do not modify the Windows User PATH (useful for managed/sandboxed hosts
    and tests).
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

$script:GitHubRepo = "leomachadop/harpy-bot-agent"
$script:LogFile = $null
$script:WM_SETTINGCHANGE = 0x001A
$script:Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Write-InstallLog {
    param(
        [Parameter(Mandatory = $true)][string]$Message,
        [ValidateSet("INFO", "WARN", "ERROR")][string]$Level = "INFO"
    )
    $line = "{0} [{1}] {2}" -f (Get-Date).ToString("o"), $Level, $Message
    if ($script:LogFile) {
        try {
            $logDir = Split-Path -Parent $script:LogFile
            if ($logDir -and -not (Test-Path -LiteralPath $logDir -PathType Container)) {
                New-Item -ItemType Directory -Path $logDir -Force | Out-Null
            }
            [System.IO.File]::AppendAllText($script:LogFile, $line + [Environment]::NewLine, $script:Utf8NoBom)
        } catch {
            # Logging must never stop the installer.
        }
    }
    Write-Host $line
}

function Get-NormalizedPathKey {
    param([string]$Value)
    if ([string]::IsNullOrWhiteSpace($Value)) { return "" }
    $trimmed = $Value.Trim().Trim('"').Trim()
    if (-not $trimmed) { return "" }
    $trimmed = $trimmed.TrimEnd('\', '/')
    return $trimmed.ToLowerInvariant()
}

function Merge-PathValue {
    param(
        [string]$ExistingPath,
        [Parameter(Mandatory = $true)][string]$Directory
    )
    $targetKey = Get-NormalizedPathKey -Value $Directory
    $entries = @()
    if (-not [string]::IsNullOrWhiteSpace($ExistingPath)) {
        $entries = $ExistingPath -split ';'
    }
    $result = New-Object System.Collections.Generic.List[string]
    $seenTarget = $false
    $changed = $false
    foreach ($rawEntry in $entries) {
        if ([string]::IsNullOrWhiteSpace($rawEntry)) {
            $changed = $true
            continue
        }
        $entry = $rawEntry.Trim()
        $key = Get-NormalizedPathKey -Value $entry
        if ($key -eq $targetKey) {
            if ($seenTarget) {
                # Drop duplicate occurrences of the installed command directory.
                $changed = $true
                continue
            }
            $seenTarget = $true
        }
        $result.Add($entry)
    }
    if (-not $seenTarget) {
        $result.Add($Directory.Trim().Trim('"'))
        $changed = $true
    }
    if (-not $changed) {
        return [pscustomobject]@{ Path = $ExistingPath; Changed = $false }
    }
    return [pscustomobject]@{ Path = ($result -join ';'); Changed = $true }
}

function Send-EnvironmentChangeBroadcast {
    # Notify Explorer/shell windows that the User environment changed so new
    # terminals inherit the updated PATH without a sign-out.
    try {
        if (-not ("HarpyNativeMethods" -as [type])) {
            Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;

public static class HarpyNativeMethods {
    [DllImport("user32.dll", SetLastError = true, CharSet = CharSet.Auto)]
    public static extern IntPtr SendMessageTimeout(
        IntPtr hWnd,
        uint Msg,
        UIntPtr wParam,
        string lParam,
        uint fuFlags,
        uint uTimeout,
        out UIntPtr lpdwResult);
}
"@
        }
        $result = [UIntPtr]::Zero
        [void][HarpyNativeMethods]::SendMessageTimeout(
            [IntPtr]0xffff,
            [uint32]$script:WM_SETTINGCHANGE,
            [UIntPtr]::Zero,
            "Environment",
            0x0002,
            5000,
            [ref]$result)
    } catch {
        # Best effort: new logons still pick up the registry value.
    }
}

function Add-UserPathDirectory {
    param([Parameter(Mandatory = $true)][string]$Directory)
    if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) {
        return $false
    }
    $resolved = [System.IO.Path]::GetFullPath($Directory).TrimEnd('\', '/')
    $currentUserPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $merge = Merge-PathValue -ExistingPath ([string]$currentUserPath) -Directory $resolved
    $changed = $false
    if ($merge.Changed) {
        [Environment]::SetEnvironmentVariable("Path", $merge.Path, "User")
        $changed = $true
        Send-EnvironmentChangeBroadcast
    }
    $mergeProcess = Merge-PathValue -ExistingPath ([string]$env:PATH) -Directory $resolved
    if ($mergeProcess.Changed) {
        $env:PATH = $mergeProcess.Path
    }
    return $changed
}

function Test-HarpyInstallCandidate {
    param([string]$Candidate)
    if ([string]::IsNullOrWhiteSpace($Candidate)) { return $false }
    if (-not (Test-Path -LiteralPath $Candidate -PathType Container)) { return $false }
    $runner = Join-Path (Join-Path (Join-Path $Candidate "scripts") "windows") "run-harpy.ps1"
    $compose = Join-Path $Candidate "docker-compose.yml"
    $hasShim = (Test-Path -LiteralPath (Join-Path $Candidate "harpy.cmd") -PathType Leaf) -or
        (Test-Path -LiteralPath (Join-Path $Candidate "harpy.ps1") -PathType Leaf)
    return ((Test-Path -LiteralPath $runner -PathType Leaf) -and
        (Test-Path -LiteralPath $compose -PathType Leaf) -and $hasShim)
}

function Find-ExistingInstallDirectory {
    param([string]$PathValue)
    if ([string]::IsNullOrWhiteSpace($PathValue)) { return $null }
    foreach ($rawEntry in ($PathValue -split ';')) {
        $entry = $rawEntry.Trim().Trim('"')
        if (-not $entry) { continue }
        $entry = [Environment]::ExpandEnvironmentVariables($entry)
        if (Test-HarpyInstallCandidate -Candidate $entry) {
            return [System.IO.Path]::GetFullPath($entry)
        }
        # Also support a legacy/alternate layout where the PATH entry is a
        # bin\ directory holding the shims next to the install root.
        $hasShimHere = (Test-Path -LiteralPath (Join-Path $entry "harpy.cmd") -PathType Leaf) -or
            (Test-Path -LiteralPath (Join-Path $entry "harpy.ps1") -PathType Leaf)
        if ($hasShimHere) {
            $parent = Split-Path -Parent $entry
            if ($parent -and (Test-HarpyInstallCandidate -Candidate $parent)) {
                return [System.IO.Path]::GetFullPath($parent)
            }
        }
    }
    return $null
}

function Resolve-InstallDirectory {
    param(
        [string]$Requested,
        [string]$PathValue,
        [string]$UserProfile
    )
    if (-not [string]::IsNullOrWhiteSpace($Requested)) {
        return [System.IO.Path]::GetFullPath($Requested.Trim().Trim('"'))
    }
    $existing = Find-ExistingInstallDirectory -PathValue $PathValue
    if ($existing) { return $existing }
    if ([string]::IsNullOrWhiteSpace($UserProfile)) {
        $UserProfile = [Environment]::GetFolderPath("UserProfile")
    }
    if ([string]::IsNullOrWhiteSpace($UserProfile)) { $UserProfile = $HOME }
    return [System.IO.Path]::GetFullPath((Join-Path $UserProfile "harpy-bot"))
}

function Convert-NormalizedVersion {
    param([string]$Value)
    $trimmed = ([string]$Value).Trim()
    if ($trimmed -notmatch '^v?\d+\.\d+\.\d+$') {
        throw "Version must be a SemVer tag like v1.2.0"
    }
    if ($trimmed.StartsWith("v")) { return $trimmed }
    return "v" + $trimmed
}

function Invoke-HarpyWebRequest {
    param(
        [Parameter(Mandatory = $true)][string]$Uri,
        [hashtable]$Headers = @{}
    )
    $params = @{ Uri = $Uri; Headers = $Headers; TimeoutSec = 60 }
    if ($PSVersionTable.PSVersion.Major -lt 6) {
        $params["UseBasicParsing"] = $true
    }
    return Invoke-WebRequest @params
}

function Get-ReleaseBundle {
    param(
        [string]$Tag,
        [Parameter(Mandatory = $true)][string]$DestinationZip,
        [string]$Repo = $script:GitHubRepo
    )
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    } catch {
        # TLS defaults are managed by the runtime on some hosts.
    }
    $headers = @{
        "User-Agent" = "HarpyBot-Installer"
        "Accept" = "application/vnd.github+json"
    }
    if ($Tag) {
        $resolvedTag = $Tag
        $downloadUrl = "https://github.com/{0}/releases/download/{1}/harpy-bot-windows-{1}.zip" -f $Repo, $resolvedTag
    } else {
        $apiUri = "https://api.github.com/repos/{0}/releases/latest" -f $Repo
        $response = Invoke-HarpyWebRequest -Uri $apiUri -Headers $headers
        $release = $response.Content | ConvertFrom-Json
        $resolvedTag = [string]$release.tag_name
        if ([string]::IsNullOrWhiteSpace($resolvedTag) -or $resolvedTag -notmatch '^v\d+\.\d+\.\d+$') {
            throw "Latest GitHub Release does not have a vX.Y.Z tag"
        }
        $expectedName = "harpy-bot-windows-{0}.zip" -f $resolvedTag
        $asset = $null
        if ($release.assets) {
            $asset = $release.assets | Where-Object { $_.name -eq $expectedName } | Select-Object -First 1
            if (-not $asset) {
                $asset = $release.assets | Where-Object {
                    $_.name -match '^harpy-bot-windows-v\d+\.\d+\.\d+\.zip$'
                } | Select-Object -First 1
            }
        }
        if (-not $asset) {
            throw ("Release {0} has no Windows bundle asset ({1})" -f $resolvedTag, $expectedName)
        }
        $downloadUrl = [string]$asset.browser_download_url
        if (-not $downloadUrl.StartsWith("https://")) {
            throw "Release asset URL is not HTTPS"
        }
    }
    $downloadParams = @{ Uri = $downloadUrl; OutFile = $DestinationZip; TimeoutSec = 300 }
    if ($PSVersionTable.PSVersion.Major -lt 6) {
        $downloadParams["UseBasicParsing"] = $true
    }
    $null = Invoke-WebRequest @downloadParams
    if (-not (Test-Path -LiteralPath $DestinationZip -PathType Leaf)) {
        throw "Release bundle download failed"
    }
    if ((Get-Item -LiteralPath $DestinationZip).Length -le 0) {
        throw "Release bundle download is empty"
    }
    return [pscustomobject]@{ Tag = $resolvedTag; ZipPath = $DestinationZip }
}

function Test-ProtectedRelativePath {
    param([string]$RelativePath)
    if ([string]::IsNullOrWhiteSpace($RelativePath)) { return $true }
    $normalized = ($RelativePath -replace '/', '\').TrimStart('\').ToLowerInvariant()
    if ($normalized -eq ".env") { return $true }
    if ($normalized -eq "state" -or $normalized.StartsWith("state\")) { return $true }
    if ($normalized -eq "logs" -or $normalized.StartsWith("logs\")) { return $true }
    if ($normalized -eq "workspaces" -or $normalized.StartsWith("workspaces\")) { return $true }
    if ($normalized -eq "addons" -or $normalized.StartsWith("addons\")) { return $true }
    return $false
}

function Test-BundleStaging {
    param([Parameter(Mandatory = $true)][string]$StagingDir)
    $required = @(
        "docker-compose.yml",
        "Caddyfile",
        ".env.example",
        "run-harpy.ps1",
        "install.ps1",
        "harpy.cmd",
        "harpy.ps1",
        "scripts\windows\run-harpy.ps1",
        "scripts\windows\harpy-cli.ps1"
    )
    foreach ($relative in $required) {
        $path = Join-Path $StagingDir $relative
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
            throw ("Release bundle is missing required file: {0}" -f $relative)
        }
    }
    # The compose-env helper only exists in releases whose launchers use it.
    # Older releases (for example a pinned `harpy update -Version v2.8.0`)
    # do not ship it, so require it only when a staged launcher references it.
    $helperRelative = "scripts\windows\compose-env.ps1"
    $helperPath = Join-Path $StagingDir $helperRelative
    if (-not (Test-Path -LiteralPath $helperPath -PathType Leaf)) {
        $launcherDirs = @(
            (Join-Path (Join-Path $StagingDir "scripts") "windows"),
            (Join-Path (Join-Path $StagingDir "scripts") "host")
        )
        foreach ($launcherDir in $launcherDirs) {
            if (-not (Test-Path -LiteralPath $launcherDir -PathType Container)) { continue }
            $launchers = Get-ChildItem -LiteralPath $launcherDir -File -Filter "*.ps1" -Force
            foreach ($launcher in $launchers) {
                if ($launcher.Name -ieq "compose-env.ps1") { continue }
                $text = [System.IO.File]::ReadAllText($launcher.FullName)
                if ($text -match "compose-env\.ps1") {
                    throw ("Release bundle is missing required file: {0}" -f $helperRelative)
                }
            }
        }
    }
}

function Copy-BundleToInstallDir {
    param(
        [Parameter(Mandatory = $true)][string]$StagingDir,
        [Parameter(Mandatory = $true)][string]$InstallDir
    )
    $stagingRoot = [System.IO.Path]::GetFullPath($StagingDir).TrimEnd('\', '/')
    $installRoot = [System.IO.Path]::GetFullPath($InstallDir).TrimEnd('\', '/')
    if (-not (Test-Path -LiteralPath $installRoot -PathType Container)) {
        New-Item -ItemType Directory -Path $installRoot -Force | Out-Null
    }
    $prefixLength = $stagingRoot.Length + 1
    $files = Get-ChildItem -LiteralPath $stagingRoot -Recurse -File -Force
    $copied = 0
    foreach ($file in $files) {
        if ($file.FullName.Length -le $prefixLength) { continue }
        $relative = $file.FullName.Substring($prefixLength)
        if (Test-ProtectedRelativePath -RelativePath $relative) { continue }
        $target = Join-Path $installRoot $relative
        $parent = Split-Path -Parent $target
        if ($parent -and -not (Test-Path -LiteralPath $parent -PathType Container)) {
            New-Item -ItemType Directory -Path $parent -Force | Out-Null
        }
        Copy-Item -LiteralPath $file.FullName -Destination $target -Force
        $copied += 1
    }
    # Host data directories are bind-mounted into Hermes/worker; create them
    # when missing but never touch existing contents.
    foreach ($dirName in @("state", "workspaces", "addons", "power")) {
        $dataDir = Join-Path $installRoot $dirName
        if (-not (Test-Path -LiteralPath $dataDir -PathType Container)) {
            New-Item -ItemType Directory -Path $dataDir -Force | Out-Null
        }
    }
    return $copied
}

function Invoke-HarpyInstall {
    param(
        [string]$InstallDir,
        [string]$Version,
        [string]$ZipPath,
        [switch]$SkipRun,
        [switch]$SkipTasks,
        [switch]$SkipPathRegistration
    )
    $explicitTag = $null
    if (-not [string]::IsNullOrWhiteSpace($Version)) {
        try {
            $explicitTag = Convert-NormalizedVersion -Value $Version
        } catch {
            [Console]::Error.WriteLine(("ERROR: {0}" -f $_.Exception.Message))
            return 1
        }
    }

    $searchPath = [string]$env:PATH
    if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
        $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
        if ($userPath) { $searchPath = [string]$userPath + ";" + $searchPath }
    }
    $resolvedInstall = Resolve-InstallDirectory -Requested $InstallDir -PathValue $searchPath -UserProfile $env:USERPROFILE
    $script:LogFile = Join-Path (Join-Path $resolvedInstall "logs") "install.log"
    Write-InstallLog ("HarpyBot installer started (InstallDir={0})" -f $resolvedInstall)

    $tempDirs = New-Object System.Collections.Generic.List[string]
    try {
        $bundleZip = $null
        $tag = "local"
        if (-not [string]::IsNullOrWhiteSpace($ZipPath)) {
            if (-not (Test-Path -LiteralPath $ZipPath -PathType Leaf)) {
                throw ("Bundle zip not found: {0}" -f $ZipPath)
            }
            $bundleZip = [System.IO.Path]::GetFullPath($ZipPath)
            if ($explicitTag) {
                $tag = $explicitTag
            } elseif ((Split-Path -Leaf $bundleZip) -match '^harpy-bot-windows-(v\d+\.\d+\.\d+)\.zip$') {
                $tag = $Matches[1]
            }
            Write-InstallLog ("Using local Windows bundle: {0}" -f $bundleZip)
        } else {
            $downloadDir = Join-Path ([System.IO.Path]::GetTempPath()) ("harpy-install-" + [System.Guid]::NewGuid().ToString("N"))
            New-Item -ItemType Directory -Path $downloadDir -Force | Out-Null
            $tempDirs.Add($downloadDir)
            $bundleZip = Join-Path $downloadDir "bundle.zip"
            $requestedLabel = "latest"
            if ($explicitTag) { $requestedLabel = $explicitTag }
            Write-InstallLog ("Downloading Windows release bundle ({0}) from GitHub..." -f $requestedLabel)
            $release = Get-ReleaseBundle -Tag $explicitTag -DestinationZip $bundleZip
            $tag = [string]$release.Tag
            Write-InstallLog ("Downloaded release {0}" -f $tag)
        }

        $stagingDir = Join-Path ([System.IO.Path]::GetTempPath()) ("harpy-stage-" + [System.Guid]::NewGuid().ToString("N"))
        $tempDirs.Add($stagingDir)
        try {
            Add-Type -AssemblyName System.IO.Compression.FileSystem -ErrorAction Stop
        } catch {
            # Already loaded or provided by the .NET runtime.
        }
        [System.IO.Compression.ZipFile]::ExtractToDirectory($bundleZip, $stagingDir)
        Test-BundleStaging -StagingDir $stagingDir

        $copied = Copy-BundleToInstallDir -StagingDir $stagingDir -InstallDir $resolvedInstall
        Write-InstallLog ("Updated runtime files in {0} ({1} files; existing .env/state/logs preserved; workspaces/addons preserved)" -f $resolvedInstall, $copied)
        try {
            [System.IO.File]::WriteAllText(
                (Join-Path $resolvedInstall ".harpy-version"),
                $tag + [Environment]::NewLine,
                $script:Utf8NoBom)
        } catch {
            Write-InstallLog ("Could not write .harpy-version: {0}" -f $_.Exception.GetType().Name) "WARN"
        }
        try {
            Get-ChildItem -LiteralPath $resolvedInstall -Recurse -File -Include "*.ps1", "*.cmd" -ErrorAction SilentlyContinue |
                Unblock-File -ErrorAction SilentlyContinue
        } catch {
            # Unblocking is best effort (avoids Mark-of-the-Web under RemoteSigned).
        }

        if ($SkipPathRegistration) {
            Write-InstallLog "Skipping Windows User PATH registration (-SkipPathRegistration)"
        } else {
            $pathChanged = Add-UserPathDirectory -Directory $resolvedInstall
            if ($pathChanged) {
                Write-InstallLog ("Added {0} to the Windows User PATH; new terminals can run 'harpy'" -f $resolvedInstall)
            } else {
                Write-InstallLog ("Windows User PATH already contains {0}" -f $resolvedInstall)
            }
        }

        Write-InstallLog ("HarpyBot {0} installed/updated in {1}" -f $tag, $resolvedInstall)

        if ($SkipRun) {
            Write-InstallLog "Skipping run-harpy.ps1 (-SkipRun)"
            return 0
        }
        $runner = Join-Path $resolvedInstall "run-harpy.ps1"
        if (-not (Test-Path -LiteralPath $runner -PathType Leaf)) {
            throw "run-harpy.ps1 not found in the install directory"
        }
        $runParams = @{}
        if ($SkipTasks) { $runParams["SkipTasks"] = $true }
        Write-InstallLog "Running run-harpy.ps1..."
        & $runner @runParams
        $runnerExit = $LASTEXITCODE
        if ($runnerExit -ne 0) {
            Write-InstallLog ("run-harpy.ps1 failed with exit code {0}" -f $runnerExit) "ERROR"
            return $runnerExit
        }
        Write-InstallLog "run-harpy.ps1 completed"
        return 0
    } catch {
        Write-InstallLog ("Install failed: {0}" -f $_.Exception.Message) "ERROR"
        [Console]::Error.WriteLine(("ERROR: {0}" -f $_.Exception.Message))
        return 1
    } finally {
        foreach ($dir in $tempDirs) {
            try {
                if (Test-Path -LiteralPath $dir) {
                    Remove-Item -LiteralPath $dir -Recurse -Force -ErrorAction SilentlyContinue
                }
            } catch {
                # Temp cleanup is best effort.
            }
        }
    }
}

if ($MyInvocation.InvocationName -ne ".") {
    $exitCode = Invoke-HarpyInstall -InstallDir $InstallDir -Version $Version -ZipPath $ZipPath -SkipRun:$SkipRun -SkipTasks:$SkipTasks -SkipPathRegistration:$SkipPathRegistration
    if ([string]::IsNullOrEmpty($MyInvocation.InvocationName)) {
        # Invoked through `irm ... | iex`: never call exit (it would close the caller's shell).
        if ($exitCode -ne 0) {
            Write-Output ("HarpyBot installer exited with code {0}" -f $exitCode)
        }
    } else {
        exit $exitCode
    }
}

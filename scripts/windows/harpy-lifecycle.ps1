#Requires -Version 5.1
<#
.SYNOPSIS
    Pause/resume and safe volume reset helpers for the harpy CLI.

.DESCRIPTION
    Dot-sourced by scripts\windows\harpy-cli.ps1. Uses the CLI helpers
    Invoke-DockerCli, Get-ComposeArgumentPrefix, Get-EnvValue, Write-CliError
    and the $script:InstallDir / $script:ExitCode variables.

    harpy pause [--keep a,b] [--dry-run]
        Stops non-essential containers (the Android emulator and add-on
        containers attached to the harpy_addons network) and keeps the core
        stack running: hermes, worker, docker-proxy, hermes-dashboard, caddy
        and watchtower. --keep (repeatable, comma-separated) keeps extra
        services running; HARPY_PAUSE_KEEP in .env adds defaults. The stopped
        container names are recorded in state\pause-state.json.
    harpy pause status
        Shows whether the stack is paused and which containers were stopped.
    harpy resume
        Starts exactly the containers recorded by the last pause.

    harpy reset <service> [--backup] [--confirm <service>] [--dry-run]
        Stops one Compose service (and other stack containers mounting the
        same named volumes), optionally backs up its named volumes to
        backups\volumes\, removes those volumes and starts the service again.
        Always requires explicit confirmation: typing the service name, or
        --confirm <service> for non-interactive use.
#>

$script:PauseCoreServices = @("hermes", "worker", "docker-proxy", "hermes-dashboard", "caddy", "watchtower")
$script:PauseCoreContainers = @("harpy-hermes", "harpy-worker", "harpy-docker-proxy", "harpy-hermes-dashboard", "harpy-caddy", "harpy-watchtower")
$script:ComposeProjectName = "harpy-bot-agent"
$script:AddonsNetworkName = "harpy_addons"

# Named volumes owned by each Compose service (actual Docker volume names).
$script:ResetServiceVolumes = @{
    "android"          = @("harpy_android_avd_data")
    "hermes"           = @("harpy_hermes_data", "harpy_adb_keys")
    "hermes-dashboard" = @("harpy_hermes_data")
    "caddy"            = @("harpy_caddy_data", "harpy_caddy_config")
}

function Invoke-DockerCapture {
    param([Parameter(Mandatory = $true)][string[]]$Arguments)
    # Runs docker and captures stdout lines; sets $script:ExitCode.
    $previousErrorAction = $ErrorActionPreference
    $nativePreference = Get-Variable -Name "PSNativeCommandUseErrorActionPreference" -ErrorAction SilentlyContinue
    $hadNativePreference = $null -ne $nativePreference
    $previousNativePreference = $null
    if ($hadNativePreference) { $previousNativePreference = $nativePreference.Value }
    $exitCode = 1
    $output = @()
    try {
        $ErrorActionPreference = "Continue"
        if ($hadNativePreference) {
            Set-Variable -Name "PSNativeCommandUseErrorActionPreference" -Value $false -Scope Local
        }
        $raw = & docker @Arguments 2>$null
        $exitCode = [int]$LASTEXITCODE
        $output = @($raw | ForEach-Object { [string]$_ })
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
    return , $output
}

function Test-DockerReady {
    if (-not (Test-ComposeFile)) { return $false }
    if (-not (Test-DockerCli)) {
        $script:ExitCode = 1
        return $false
    }
    return $true
}

function Split-NameList {
    param([string[]]$Values = @())
    $result = New-Object System.Collections.Generic.List[string]
    foreach ($value in @($Values)) {
        foreach ($part in ([string]$value -split '[,;]')) {
            $name = $part.Trim().ToLowerInvariant()
            if ($name -and -not $result.Contains($name)) { $result.Add($name) }
        }
    }
    return , $result
}

function Get-PauseStatePath {
    return (Join-Path (Join-Path $script:InstallDir "state") "pause-state.json")
}

function Get-HarpyContainers {
    # Returns objects: Name, State, Project, Service. All containers (running or not).
    $lines = Invoke-DockerCapture -Arguments @("ps", "-a", "--format", '{{.Names}}|{{.State}}|{{.Label "com.docker.compose.project"}}|{{.Label "com.docker.compose.service"}}')
    if ($script:ExitCode -ne 0) { return , @() }
    $items = New-Object System.Collections.Generic.List[object]
    foreach ($line in $lines) {
        if (-not $line) { continue }
        $parts = ([string]$line).Trim() -split '\|', 4
        if ($parts.Count -lt 2 -or -not $parts[0]) { continue }
        $items.Add([pscustomobject]@{
            Name    = $parts[0].Trim()
            State   = $parts[1].Trim().ToLowerInvariant()
            Project = if ($parts.Count -ge 3) { $parts[2].Trim() } else { "" }
            Service = if ($parts.Count -ge 4) { $parts[3].Trim() } else { "" }
        })
    }
    return , $items.ToArray()
}

function Get-AddonsNetworkContainers {
    $lines = Invoke-DockerCapture -Arguments @("ps", "-a", "--filter", ("network=" + $script:AddonsNetworkName), "--format", "{{.Names}}")
    if ($script:ExitCode -ne 0) { return , @() }
    $names = @($lines | ForEach-Object { ([string]$_).Trim() } | Where-Object { $_ })
    return , $names
}

function Test-NameMatches {
    param(
        [Parameter(Mandatory = $true)]$Container,
        [Parameter(Mandatory = $true)]$Names
    )
    $candidates = @($Container.Name.ToLowerInvariant(), $Container.Service.ToLowerInvariant(), $Container.Project.ToLowerInvariant())
    $short = $Container.Name.ToLowerInvariant()
    if ($short.StartsWith("harpy-")) { $candidates += $short.Substring(6) }
    foreach ($name in $Names) {
        if ($candidates -contains $name) { return $true }
        # Add-on folders/projects often share a prefix, e.g. "whatsapp" matches "whatsapp-primary".
        if ($Container.Project -and $Container.Project.ToLowerInvariant().StartsWith($name + "-")) { return $true }
    }
    return $false
}

function Read-PauseState {
    $path = Get-PauseStatePath
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { return $null }
    try {
        $text = [System.IO.File]::ReadAllText($path, [System.Text.Encoding]::UTF8)
        if (-not $text.Trim()) { return $null }
        return ($text | ConvertFrom-Json)
    } catch {
        Write-CliError ("could not read pause state {0}: {1}" -f $path, $_.Exception.Message)
        return $null
    }
}

function Write-PauseState {
    param([string[]]$Stopped = @(), [string[]]$Kept = @())
    $path = Get-PauseStatePath
    $dir = Split-Path -Parent $path
    if (-not (Test-Path -LiteralPath $dir -PathType Container)) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }
    $state = [ordered]@{
        paused_at = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
        stopped   = @($Stopped)
        kept      = @($Kept)
    }
    $json = $state | ConvertTo-Json -Depth 3
    $tmp = $path + ".tmp"
    [System.IO.File]::WriteAllText($tmp, $json, (New-Object System.Text.UTF8Encoding($false)))
    Move-Item -LiteralPath $tmp -Destination $path -Force
}

function Show-PauseUsage {
    Write-Output @'
Usage:
  harpy pause [--keep <name>[,<name>...]] [--dry-run]
      Stop non-essential containers (Android emulator, add-ons such as VPN or
      browser) and keep the core stack running (hermes, worker, docker-proxy,
      hermes-dashboard, caddy, watchtower). --keep keeps extra services or
      add-ons running, e.g. --keep whatsapp. HARPY_PAUSE_KEEP in .env adds
      default names to keep.
  harpy pause status
      Show whether Harpy is paused and which containers were stopped.
  harpy resume
      Start the containers stopped by the last harpy pause.
'@
}

function Invoke-PauseStatus {
    $state = Read-PauseState
    if ($null -eq $state) {
        Write-Output "Harpy is not paused."
        $script:ExitCode = 0
        return
    }
    Write-Output ("Harpy paused at {0} (UTC)." -f $state.paused_at)
    $stopped = @($state.stopped | Where-Object { $_ })
    if ($stopped.Count -gt 0) {
        Write-Output ("Stopped containers: {0}" -f ($stopped -join ", "))
    } else {
        Write-Output "Stopped containers: none"
    }
    $kept = @($state.kept | Where-Object { $_ })
    if ($kept.Count -gt 0) { Write-Output ("Kept by request: {0}" -f ($kept -join ", ")) }
    Write-Output "Run 'harpy resume' to start them again."
    $script:ExitCode = 0
}

function Invoke-Pause {
    param([string[]]$RestArgs = @())
    $arguments = @($RestArgs)
    if ($arguments.Count -ge 1) {
        $first = ([string]$arguments[0]).ToLowerInvariant()
        if ($first -eq "status") {
            if ($arguments.Count -gt 1) {
                Write-CliError "harpy pause status takes no arguments"
                $script:ExitCode = 2
                return
            }
            Invoke-PauseStatus
            return
        }
        if ($first -eq "resume") {
            Invoke-Resume -RestArgs @($arguments | Select-Object -Skip 1)
            return
        }
        if ($first -in @("help", "-h", "--help")) {
            Show-PauseUsage
            $script:ExitCode = 0
            return
        }
    }
    $keepValues = New-Object System.Collections.Generic.List[string]
    $dryRun = $false
    $index = 0
    while ($index -lt $arguments.Count) {
        $arg = [string]$arguments[$index]
        $lower = $arg.ToLowerInvariant()
        if ($lower -in @("--keep", "-keep")) {
            if ($index + 1 -ge $arguments.Count) {
                Write-CliError "--keep requires a service or add-on name"
                $script:ExitCode = 2
                return
            }
            $keepValues.Add([string]$arguments[$index + 1])
            $index += 2
        } elseif ($lower -match '^--keep=(.+)$') {
            $keepValues.Add($Matches[1])
            $index += 1
        } elseif ($lower -in @("--dry-run", "-dryrun", "-dry-run")) {
            $dryRun = $true
            $index += 1
        } else {
            Write-CliError ("unknown pause option: {0}" -f $arg)
            Show-PauseUsage
            $script:ExitCode = 2
            return
        }
    }
    if (-not (Test-DockerReady)) { return }

    $envKeep = Get-EnvValue -Path (Join-Path $script:InstallDir ".env") -Key "HARPY_PAUSE_KEEP" -Default ""
    $keep = Split-NameList -Values (@($keepValues.ToArray()) + @($envKeep))

    $containers = Get-HarpyContainers
    if ($script:ExitCode -ne 0) {
        Write-CliError "could not list Docker containers"
        return
    }
    $addonNames = Get-AddonsNetworkContainers
    if ($script:ExitCode -ne 0) {
        Write-CliError "could not list add-on containers"
        return
    }

    $candidates = New-Object System.Collections.Generic.List[object]
    foreach ($c in $containers) {
        $isStack = ($c.Project -eq $script:ComposeProjectName)
        $isAddon = ($addonNames -contains $c.Name) -and -not $isStack
        if (-not ($isStack -or $isAddon)) { continue }
        if ($isStack -and ($script:PauseCoreServices -contains $c.Service.ToLowerInvariant())) { continue }
        if ($script:PauseCoreContainers -contains $c.Name.ToLowerInvariant()) { continue }
        $candidates.Add($c)
    }

    $toStop = New-Object System.Collections.Generic.List[string]
    $keptRunning = New-Object System.Collections.Generic.List[string]
    $alreadyStopped = New-Object System.Collections.Generic.List[string]
    foreach ($c in $candidates) {
        if (Test-NameMatches -Container $c -Names $keep) {
            $keptRunning.Add($c.Name)
            continue
        }
        if ($c.State -ne "running") {
            $alreadyStopped.Add($c.Name)
            continue
        }
        $toStop.Add($c.Name)
    }

    Write-Output ("Core services kept running: {0}" -f ($script:PauseCoreServices -join ", "))
    if ($keptRunning.Count -gt 0) { Write-Output ("Kept by request: {0}" -f ($keptRunning -join ", ")) }
    if ($alreadyStopped.Count -gt 0) { Write-Output ("Already stopped: {0}" -f ($alreadyStopped -join ", ")) }

    if ($dryRun) {
        if ($toStop.Count -gt 0) {
            Write-Output ("Would stop: {0}" -f ($toStop -join ", "))
        } else {
            Write-Output "Would stop: nothing"
        }
        $script:ExitCode = 0
        return
    }

    # Merge with a previous pause so a second pause does not forget containers.
    $previous = Read-PauseState
    $recorded = New-Object System.Collections.Generic.List[string]
    if ($null -ne $previous) {
        foreach ($name in @($previous.stopped)) {
            if ($name -and -not $recorded.Contains([string]$name)) { $recorded.Add([string]$name) }
        }
    }

    $failed = $false
    foreach ($name in $toStop) {
        Invoke-DockerCli -Arguments @("stop", $name) | Out-Null
        if ($script:ExitCode -ne 0) {
            Write-CliError ("failed to stop {0}" -f $name)
            $failed = $true
            continue
        }
        if (-not $recorded.Contains($name)) { $recorded.Add($name) }
    }

    Write-PauseState -Stopped $recorded.ToArray() -Kept @($keep.ToArray())

    if ($toStop.Count -gt 0) {
        Write-Output ("Stopped: {0}" -f ($toStop -join ", "))
    } else {
        Write-Output "Stopped: nothing (no non-essential container was running)"
    }
    Write-Output "Harpy is paused. Run 'harpy resume' to start the stopped containers again."
    if ($failed) { $script:ExitCode = 1 } else { $script:ExitCode = 0 }
}

function Invoke-Resume {
    param([string[]]$RestArgs = @())
    if (@($RestArgs).Count -gt 0) {
        Write-CliError ("unexpected resume argument: {0}" -f @($RestArgs)[0])
        $script:ExitCode = 2
        return
    }
    $state = Read-PauseState
    if ($null -eq $state) {
        Write-Output "Harpy is not paused; nothing to resume."
        $script:ExitCode = 0
        return
    }
    if (-not (Test-DockerReady)) { return }
    $stopped = @($state.stopped | Where-Object { $_ })
    $failed = $false
    $started = New-Object System.Collections.Generic.List[string]
    foreach ($name in $stopped) {
        Invoke-DockerCli -Arguments @("start", [string]$name) | Out-Null
        if ($script:ExitCode -ne 0) {
            Write-CliError ("failed to start {0}" -f $name)
            $failed = $true
            continue
        }
        $started.Add([string]$name)
    }
    if ($started.Count -gt 0) { Write-Output ("Started: {0}" -f ($started -join ", ")) }
    if ($failed) {
        Write-CliError "some containers could not be started; pause state kept for a retry"
        $script:ExitCode = 1
        return
    }
    Remove-Item -LiteralPath (Get-PauseStatePath) -Force -ErrorAction SilentlyContinue
    if ($started.Count -eq 0) { Write-Output "Nothing was stopped by the last pause." }
    Write-Output "Harpy resumed."
    $script:ExitCode = 0
}

function Show-ResetUsage {
    Write-Output @'
Usage:
  harpy reset <service> [--backup] [--confirm <service>] [--dry-run]
      Recreate the named Docker volumes of one Compose service: stop it (and
      other stack containers using the same volumes), optionally back the
      volumes up to backups\volumes\, remove the volumes and start the
      service again. Always asks for explicit confirmation.
      Services with named volumes: android, hermes, hermes-dashboard, caddy.
'@
}

function Confirm-Reset {
    param(
        [Parameter(Mandatory = $true)][string]$Service,
        [string]$Provided = ""
    )
    if ($Provided) {
        if ($Provided.ToLowerInvariant() -eq $Service) { return $true }
        Write-CliError ("confirmation '{0}' does not match service '{1}'; nothing was changed" -f $Provided, $Service)
        return $false
    }
    $redirected = $true
    try { $redirected = [Console]::IsInputRedirected } catch { $redirected = $true }
    if ($redirected -or -not [Environment]::UserInteractive) {
        Write-CliError ("reset of '{0}' needs explicit confirmation; re-run with --confirm {0}" -f $Service)
        return $false
    }
    $answer = Read-Host ("Type the service name '{0}' to confirm deleting its volumes" -f $Service)
    if (([string]$answer).Trim().ToLowerInvariant() -eq $Service) { return $true }
    Write-Output "Confirmation did not match; nothing was changed."
    return $false
}

function Backup-DockerVolume {
    param(
        [Parameter(Mandatory = $true)][string]$Volume,
        [Parameter(Mandatory = $true)][string]$Image,
        [Parameter(Mandatory = $true)][string]$BackupDir
    )
    $archive = $Volume + ".tar.gz"
    Invoke-DockerCli -Arguments @("run", "--rm", "-v", ($Volume + ":/volume:ro"), "--mount", ("type=bind,source=" + $BackupDir + ",target=/backup"), "--entrypoint", "tar", $Image, "-czf", ("/backup/" + $archive), "-C", "/volume", ".") | Out-Null
    if ($script:ExitCode -ne 0) { return $false }
    return (Test-Path -LiteralPath (Join-Path $BackupDir $archive) -PathType Leaf)
}

function Invoke-Reset {
    param([string[]]$RestArgs = @())
    $arguments = @($RestArgs)
    if ($arguments.Count -eq 0 -or ([string]$arguments[0]).ToLowerInvariant() -in @("help", "-h", "--help")) {
        Show-ResetUsage
        if ($arguments.Count -eq 0) { $script:ExitCode = 2 } else { $script:ExitCode = 0 }
        return
    }
    $service = ([string]$arguments[0]).ToLowerInvariant()
    if ($service -notmatch '^[a-z0-9][a-z0-9_.-]*$') {
        Write-CliError ("invalid service name: {0}" -f $arguments[0])
        $script:ExitCode = 2
        return
    }
    $backup = $false
    $dryRun = $false
    $confirm = ""
    $index = 1
    while ($index -lt $arguments.Count) {
        $arg = ([string]$arguments[$index]).ToLowerInvariant()
        if ($arg -in @("--backup", "-backup")) {
            $backup = $true
            $index += 1
        } elseif ($arg -in @("--dry-run", "-dryrun", "-dry-run")) {
            $dryRun = $true
            $index += 1
        } elseif ($arg -in @("--confirm", "-confirm")) {
            if ($index + 1 -ge $arguments.Count) {
                Write-CliError "--confirm requires the service name"
                $script:ExitCode = 2
                return
            }
            $confirm = ([string]$arguments[$index + 1]).Trim()
            $index += 2
        } elseif ($arg -match '^--confirm=(.+)$') {
            $confirm = $Matches[1].Trim()
            $index += 1
        } else {
            Write-CliError ("unknown reset option: {0}" -f $arguments[$index])
            Show-ResetUsage
            $script:ExitCode = 2
            return
        }
    }
    if (-not $script:ResetServiceVolumes.ContainsKey($service)) {
        $known = ($script:ResetServiceVolumes.Keys | Sort-Object) -join ", "
        Write-CliError ("service '{0}' has no named Docker volume managed by harpy reset (available: {1})" -f $service, $known)
        $script:ExitCode = 2
        return
    }
    if (-not (Test-DockerReady)) { return }

    $volumes = @($script:ResetServiceVolumes[$service])
    $containers = Get-HarpyContainers
    if ($script:ExitCode -ne 0) {
        Write-CliError "could not list Docker containers"
        return
    }

    # Stack containers that mount any target volume must be stopped and removed
    # before the volume can be deleted; they are started again afterwards.
    $affected = New-Object System.Collections.Generic.List[object]
    foreach ($c in $containers) {
        if ($c.Project -ne $script:ComposeProjectName) { continue }
        $mounts = Invoke-DockerCapture -Arguments @("inspect", "--format", '{{range .Mounts}}{{if eq .Type "volume"}}{{.Name}} {{end}}{{end}}', $c.Name)
        if ($script:ExitCode -ne 0) { continue }
        $mounted = ((@($mounts) -join " ") -split '\s+') | Where-Object { $_ }
        $uses = $false
        foreach ($v in $volumes) { if ($mounted -contains $v) { $uses = $true } }
        if ($uses -or $c.Service.ToLowerInvariant() -eq $service) { $affected.Add($c) }
    }

    $existingVolumes = New-Object System.Collections.Generic.List[string]
    foreach ($v in $volumes) {
        $null = Invoke-DockerCapture -Arguments @("volume", "inspect", $v)
        if ($script:ExitCode -eq 0) { $existingVolumes.Add($v) }
    }

    Write-Output ("Reset service: {0}" -f $service)
    Write-Output ("Volumes to recreate: {0}" -f ($volumes -join ", "))
    if ($existingVolumes.Count -lt $volumes.Count) {
        $missing = @($volumes | Where-Object { -not $existingVolumes.Contains($_) })
        Write-Output ("Volumes not present (will be created fresh): {0}" -f ($missing -join ", "))
    }
    $affectedNames = @($affected | ForEach-Object { $_.Name })
    if ($affectedNames.Count -gt 0) {
        Write-Output ("Containers stopped and recreated: {0}" -f ($affectedNames -join ", "))
    }
    if ($backup) { Write-Output "Backup: yes (backups\volumes\<timestamp>-<service>\)" } else { Write-Output "Backup: no (use --backup to keep a copy)" }
    Write-Output "Warning: data in these volumes will be permanently deleted."

    if ($dryRun) {
        Write-Output "Dry run: nothing was changed."
        $script:ExitCode = 0
        return
    }

    if (-not (Confirm-Reset -Service $service -Provided $confirm)) {
        $script:ExitCode = 3
        return
    }

    $composePrefix = @(Get-ComposeArgumentPrefix)
    $affectedServices = @($affected | ForEach-Object { $_.Service } | Where-Object { $_ } | Select-Object -Unique)
    if ($affectedServices -notcontains $service) { $affectedServices = @($affectedServices) + @($service) }

    # 1. Stop affected containers.
    if ($affectedNames.Count -gt 0) {
        Invoke-DockerCli -Arguments ($composePrefix + @("stop") + $affectedServices) | Out-Null
        if ($script:ExitCode -ne 0) {
            Write-CliError "failed to stop the service; nothing was deleted"
            return
        }
    }

    # 2. Optional backup (containers stopped, volumes still intact).
    if ($backup -and $existingVolumes.Count -gt 0) {
        $stamp = (Get-Date).ToUniversalTime().ToString("yyyyMMdd-HHmmss")
        $backupDir = Join-Path (Join-Path (Join-Path $script:InstallDir "backups") "volumes") ($stamp + "-" + $service)
        New-Item -ItemType Directory -Path $backupDir -Force | Out-Null
        $image = ""
        $target = @($affected | Where-Object { $_.Service.ToLowerInvariant() -eq $service }) | Select-Object -First 1
        if (-not $target) { $target = @($affected) | Select-Object -First 1 }
        if ($target) {
            $imgOut = Invoke-DockerCapture -Arguments @("inspect", "--format", "{{.Config.Image}}", $target.Name)
            if ($script:ExitCode -eq 0) { $image = (@($imgOut) -join "").Trim() }
        }
        if (-not $image) {
            Write-CliError "could not determine an image to run the backup; nothing was deleted"
            $script:ExitCode = 1
            $null = Invoke-DockerCapture -Arguments ($composePrefix + @("start") + $affectedServices)
            return
        }
        foreach ($v in $existingVolumes) {
            if (-not (Backup-DockerVolume -Volume $v -Image $image -BackupDir $backupDir)) {
                Write-CliError ("backup of volume {0} failed; nothing was deleted" -f $v)
                $null = Invoke-DockerCapture -Arguments ($composePrefix + @("start") + $affectedServices)
                $script:ExitCode = 1
                return
            }
        }
        Write-Output ("Backup saved to: {0}" -f $backupDir)
    }

    # 3. Remove affected containers so the volumes are no longer referenced.
    if ($affectedNames.Count -gt 0) {
        Invoke-DockerCli -Arguments ($composePrefix + @("rm", "-f") + $affectedServices) | Out-Null
        if ($script:ExitCode -ne 0) {
            Write-CliError "failed to remove the stopped containers; volumes were not deleted"
            return
        }
    }

    # 4. Remove the volumes.
    $deleteFailed = $false
    foreach ($v in $existingVolumes) {
        Invoke-DockerCli -Arguments @("volume", "rm", $v) | Out-Null
        if ($script:ExitCode -ne 0) {
            Write-CliError ("failed to remove volume {0}" -f $v)
            $deleteFailed = $true
        }
    }

    # 5. Bring the containers back (fresh volumes are created automatically).
    Invoke-DockerCli -Arguments ($composePrefix + @("up", "-d") + $affectedServices) | Out-Null
    if ($script:ExitCode -ne 0) {
        Write-CliError ("failed to start {0} again" -f ($affectedServices -join ", "))
        return
    }
    if ($deleteFailed) {
        $script:ExitCode = 1
        return
    }
    Write-Output ("Reset complete: {0}" -f $service)
    $script:ExitCode = 0
}

#Requires -Version 5.1
<#
.SYNOPSIS
    Publishes the Android emulator noVNC page on the harpy-tailscale node.

.DESCRIPTION
    Dot-sourced by run-harpy.ps1, start-stack.ps1 and harpy-cli.ps1.

    The harpy-tailscale add-on (container `harpy-tailscale`) already serves the
    browser add-on over HTTPS on port 443 of its tailnet node. noVNC serves
    root-relative assets (/app/..., /core/...) and a /websockify WebSocket, so
    it cannot share that port under a path prefix. Instead it is published on a
    dedicated HTTPS port of the same node:

        tailscale serve --bg --https=6080 http://android:6080

    giving https://<tailscale-node>.ts.net:6080/ (tailnet only).

    Sync-AndroidNoVncUrl runs before `docker compose up` and writes
    HARPY_MOBILE_NOVNC_URL to .env so the hermes container receives the URL.
    Publish-AndroidNoVnc runs after `docker compose up` and adds the serve
    endpoint idempotently, without touching the existing 443 handlers.
    Nothing here fails the stack start: problems are logged as warnings.
#>

$script:TailscaleContainer = "harpy-tailscale"
$script:AndroidNoVncPort = 6080
$script:AndroidNoVncTarget = "http://android:6080"
$script:LocalNoVncUrl = "http://127.0.0.1:6080"

function Invoke-NoVncDocker {
    param([Parameter(Mandatory = $true)][string[]]$Arguments)
    $previous = $ErrorActionPreference
    $lines = New-Object System.Collections.Generic.List[string]
    $code = 1
    try {
        $ErrorActionPreference = "Continue"
        & docker @Arguments 2>&1 | ForEach-Object {
            if ($_ -is [System.Management.Automation.ErrorRecord]) {
                $lines.Add($_.Exception.Message)
            } else {
                $lines.Add([string]$_)
            }
        }
        $code = [int]$LASTEXITCODE
    } catch {
        $code = 1
    } finally {
        $ErrorActionPreference = $previous
    }
    return [pscustomobject]@{ ExitCode = $code; Output = ($lines -join "`n") }
}

function Get-NoVncEnvValue {
    param([string]$Path, [string]$Key)
    if (-not $Path -or -not (Test-Path -LiteralPath $Path -PathType Leaf)) { return "" }
    $found = ""
    foreach ($line in [System.IO.File]::ReadAllLines($Path, [System.Text.Encoding]::UTF8)) {
        if ($line -match ('^\s*' + [regex]::Escape($Key) + '\s*=(.*)$')) {
            $found = $Matches[1].Trim().Trim('"').Trim("'")
        }
    }
    return $found
}

function Test-TailscaleRunning {
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { return $false }
    $result = Invoke-NoVncDocker -Arguments @("inspect", "-f", "{{.State.Running}}", $script:TailscaleContainer)
    return ($result.ExitCode -eq 0 -and $result.Output.Trim() -eq "true")
}

function Get-TailscaleDnsName {
    # Returns the MagicDNS name of the harpy-tailscale node, or $null.
    if (-not (Test-TailscaleRunning)) { return $null }
    $result = Invoke-NoVncDocker -Arguments @("exec", $script:TailscaleContainer, "tailscale", "status", "--json")
    if ($result.ExitCode -ne 0) { return $null }
    try {
        $status = $result.Output | ConvertFrom-Json
    } catch {
        return $null
    }
    if (-not $status.Self -or $status.BackendState -ne "Running") { return $null }
    $name = ([string]$status.Self.DNSName).Trim().TrimEnd(".")
    if (-not $name) { return $null }
    return $name
}

function Test-AutoNoVncUrl {
    param([string]$Value)
    # Values managed automatically: empty, the local fallback, or a previously
    # generated Tailscale URL. Anything else is a manual override and is kept.
    if (-not $Value) { return $true }
    if ($Value -eq $script:LocalNoVncUrl) { return $true }
    if ($Value -match '^https://[A-Za-z0-9.-]+\.ts\.net:6080/?$') { return $true }
    if ($Value -match '^http://[^/]+:6080/?$' -and $Value -notmatch '^http://127\.0\.0\.1:') {
        # Legacy default derived from HARPY_VPN_BIND_IP.
        return $true
    }
    return $false
}

function Set-NoVncEnvValue {
    param([string]$Path, [string]$Value)
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $lines = New-Object System.Collections.Generic.List[string]
    $replaced = $false
    foreach ($line in [System.IO.File]::ReadAllLines($Path, [System.Text.Encoding]::UTF8)) {
        if ($line -match '^\s*HARPY_MOBILE_NOVNC_URL\s*=') {
            if (-not $replaced) {
                $lines.Add("HARPY_MOBILE_NOVNC_URL=$Value")
                $replaced = $true
            }
            continue
        }
        $lines.Add($line)
    }
    if (-not $replaced) { $lines.Add("HARPY_MOBILE_NOVNC_URL=$Value") }
    [System.IO.File]::WriteAllLines($Path, $lines.ToArray(), $utf8NoBom)
}

function Get-AndroidNoVncUrl {
    param([string]$EnvFile)
    $configured = Get-NoVncEnvValue -Path $EnvFile -Key "HARPY_MOBILE_NOVNC_URL"
    if ($configured) { return $configured }
    return $script:LocalNoVncUrl
}

function Get-NoVncWaitSetting {
    param([string]$Name, [double]$Default)
    $raw = [Environment]::GetEnvironmentVariable($Name)
    $value = 0.0
    if ($raw -and [double]::TryParse($raw, [System.Globalization.NumberStyles]::Float, [System.Globalization.CultureInfo]::InvariantCulture, [ref]$value) -and $value -ge 0) {
        return $value
    }
    return $Default
}

function Get-TailscaleContainerState {
    # "running", "stopped" or "missing". Output that is neither true nor
    # false counts as missing.
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { return "missing" }
    $result = Invoke-NoVncDocker -Arguments @("inspect", "-f", "{{.State.Running}}", $script:TailscaleContainer)
    if ($result.ExitCode -ne 0) { return "missing" }
    $value = $result.Output.Trim().ToLowerInvariant()
    if ($value -eq "true") { return "running" }
    if ($value -eq "false") { return "stopped" }
    return "missing"
}

function Wait-TailscaleReady {
    # On Windows boot the stack task can run before harpy-tailscale has
    # started and logged in. When the container exists, wait (bounded) until
    # it reports BackendState Running with a DNS name. Returns the DNS name
    # or $null. HARPY_TAILSCALE_WAIT_SECONDS (default 120) and
    # HARPY_TAILSCALE_POLL_SECONDS (default 3) tune the wait; 0 disables it.
    param([scriptblock]$Log)
    $state = Get-TailscaleContainerState
    if ($state -eq "missing") { return $null }
    $timeout = Get-NoVncWaitSetting -Name "HARPY_TAILSCALE_WAIT_SECONDS" -Default 120
    $poll = Get-NoVncWaitSetting -Name "HARPY_TAILSCALE_POLL_SECONDS" -Default 3
    if ($poll -le 0) { $poll = 1 }
    $deadline = (Get-Date).AddSeconds($timeout)
    $announced = $false
    while ($true) {
        $dns = Get-TailscaleDnsName
        if ($dns) { return $dns }
        if ((Get-Date) -ge $deadline) {
            if ($Log) { $null = & $Log ("harpy-tailscale not ready after {0}s; Android noVNC URL falls back to {1} for now" -f $timeout, $script:LocalNoVncUrl) }
            return $null
        }
        if (-not $announced -and $Log) {
            $null = & $Log ("Waiting up to {0}s for harpy-tailscale to be ready..." -f $timeout)
            $announced = $true
        }
        Start-Sleep -Milliseconds ([int]($poll * 1000))
    }
}

function Sync-AndroidNoVncUrl {
    param(
        [Parameter(Mandatory = $true)][string]$EnvFile,
        [scriptblock]$Log,
        [switch]$SkipWait
    )
    if (-not (Test-Path -LiteralPath $EnvFile -PathType Leaf)) { return }
    try {
        $current = Get-NoVncEnvValue -Path $EnvFile -Key "HARPY_MOBILE_NOVNC_URL"
        if (-not (Test-AutoNoVncUrl -Value $current)) {
            if ($Log) { & $Log ("Android noVNC URL kept (manual override): {0}" -f $current) }
            return
        }
        if ($SkipWait) { $dns = Get-TailscaleDnsName } else { $dns = Wait-TailscaleReady -Log $Log }
        if ($dns) {
            $desired = "https://{0}:{1}" -f $dns, $script:AndroidNoVncPort
        } else {
            $desired = $script:LocalNoVncUrl
        }
        if ($current -ne $desired) {
            Set-NoVncEnvValue -Path $EnvFile -Value $desired
            if ($Log) { & $Log ("Android noVNC URL set to {0}" -f $desired) }
        }
    } catch {
        if ($Log) { & $Log ("Android noVNC URL sync skipped: {0}" -f $_.Exception.GetType().Name) }
    }
}

function Test-AndroidNoVncPublished {
    $result = Invoke-NoVncDocker -Arguments @("exec", $script:TailscaleContainer, "tailscale", "serve", "status", "--json")
    if ($result.ExitCode -ne 0 -or -not $result.Output.Trim()) { return $false }
    try {
        $config = $result.Output | ConvertFrom-Json
    } catch {
        return $false
    }
    if (-not $config.Web) { return $false }
    foreach ($property in $config.Web.PSObject.Properties) {
        if ($property.Name -like ("*:{0}" -f $script:AndroidNoVncPort)) {
            $handlers = $property.Value.Handlers
            if ($handlers -and $handlers.PSObject.Properties["/"] -and $handlers.'/'.Proxy -eq $script:AndroidNoVncTarget) {
                return $true
            }
        }
    }
    return $false
}

function Publish-AndroidNoVnc {
    param([scriptblock]$Log)
    try {
        if (-not (Test-TailscaleRunning)) {
            if ($Log) { & $Log "harpy-tailscale is not running; Android noVNC stays local-only (http://127.0.0.1:6080)" }
            return $false
        }
        if (Test-AndroidNoVncPublished) {
            if ($Log) { & $Log "Android noVNC already published on harpy-tailscale port 6080" }
            return $true
        }
        $result = Invoke-NoVncDocker -Arguments @("exec", $script:TailscaleContainer, "tailscale", "serve", "--bg", "--https=6080", $script:AndroidNoVncTarget)
        if ($result.ExitCode -ne 0) {
            if ($Log) { & $Log ("Could not publish Android noVNC on harpy-tailscale: {0}" -f $result.Output.Trim()) }
            return $false
        }
        if ($Log) { & $Log "Published Android noVNC on harpy-tailscale: https://<node>:6080 -> http://android:6080" }
        return $true
    } catch {
        if ($Log) { & $Log ("Android noVNC publish skipped: {0}" -f $_.Exception.GetType().Name) }
        return $false
    }
}

function Update-AndroidNoVncAfterPublish {
    # Runs after `docker compose up`. Publishes the serve endpoint and, when
    # the pre-start sync fell back to localhost (Tailscale became ready only
    # during startup), writes the Tailscale URL to .env and recreates only
    # hermes so it picks the URL up. Manual overrides are never changed.
    param(
        [Parameter(Mandatory = $true)][string]$EnvFile,
        [scriptblock]$Log
    )
    $published = Publish-AndroidNoVnc -Log $Log
    if (-not $published) { return $false }
    try {
        if (-not (Test-Path -LiteralPath $EnvFile -PathType Leaf)) { return $true }
        $current = Get-NoVncEnvValue -Path $EnvFile -Key "HARPY_MOBILE_NOVNC_URL"
        if (-not (Test-AutoNoVncUrl -Value $current)) { return $true }
        $dns = Get-TailscaleDnsName
        if (-not $dns) { return $true }
        $desired = "https://{0}:{1}" -f $dns, $script:AndroidNoVncPort
        if ($current -eq $desired) { return $true }
        Set-NoVncEnvValue -Path $EnvFile -Value $desired
        if ($Log) { & $Log ("Android noVNC URL set to {0}" -f $desired) }
        $root = Split-Path -Parent (Resolve-Path -LiteralPath $EnvFile).Path
        $composeFile = Join-Path $root "docker-compose.yml"
        $composeEnvScript = Join-Path (Split-Path -Parent $PSCommandPath) "compose-env.ps1"
        if (-not (Get-Command Invoke-WithAuthoritativeDotEnv -ErrorAction SilentlyContinue) -and (Test-Path -LiteralPath $composeEnvScript -PathType Leaf)) {
            . $composeEnvScript
        }
        $composeArgs = @("compose", "--project-directory", $root, "-f", $composeFile, "--env-file", $EnvFile, "up", "-d", "--no-deps", "hermes")
        if (-not (Get-Command Invoke-WithAuthoritativeDotEnv -ErrorAction SilentlyContinue)) {
            # Fail closed: never run compose unprotected when the helper is absent.
            if ($Log) { & $Log "compose-env.ps1 is missing or failed to load; refusing to run docker compose because the install .env would not be authoritative" }
            return $true
        }
        $result = Invoke-WithAuthoritativeDotEnv -EnvFile $EnvFile -ScriptBlock {
            Invoke-NoVncDocker -Arguments $composeArgs
        }
        if ($result.ExitCode -ne 0) {
            if ($Log) { & $Log ("Could not recreate hermes with the Android noVNC URL: {0}" -f $result.Output.Trim()) }
        } elseif ($Log) {
            & $Log "Recreated hermes with the Android noVNC Tailscale URL"
        }
    } catch {
        if ($Log) { & $Log ("Android noVNC post-publish sync skipped: {0}" -f $_.Exception.GetType().Name) }
    }
    return $true
}


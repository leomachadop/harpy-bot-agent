#Requires -Version 5.1
<#
.SYNOPSIS
    Ensures the install .env file is authoritative over host environment variables
    when invoking Docker Compose.

.DESCRIPTION
    Docker Compose gives the calling process's environment precedence over
    --env-file .env when interpolating ${VAR} expressions in docker-compose.yml.
    A stale host variable (for example DEEPSEEK_API_KEY set in Windows User or
    Machine environment) therefore silently overrides .env.

    Invoke-WithAuthoritativeDotEnv temporarily removes from the current process
    environment every variable name defined in the install .env file (except
    any names explicitly listed in -PreserveKeys or OS-essential variables),
    runs the supplied script block, and restores the prior process environment
    in a finally block.
#>

$script:ProtectedHostEnvKeys = @(
    "PATH",
    "PATHEXT",
    "COMSPEC",
    "SYSTEMROOT",
    "WINDIR",
    "SYSTEMDRIVE",
    "TEMP",
    "TMP",
    "USERPROFILE"
)

function Get-DotEnvKeys {
    param(
        [Parameter(Mandatory = $true)][string]$Path
    )
    $keys = New-Object System.Collections.Generic.List[string]
    if (-not $Path -or -not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        return @()
    }
    $seen = New-Object "System.Collections.Generic.HashSet[string]" ([System.StringComparer]::OrdinalIgnoreCase)
    $lines = Get-Content -LiteralPath $Path -Encoding UTF8 -ErrorAction SilentlyContinue
    foreach ($rawLine in $lines) {
        if ($null -eq $rawLine) { continue }
        $line = [string]$rawLine
        $line = $line.TrimStart([char]0xFEFF)
        if ($line -match '^\s*(?:#|$)') { continue }
        if ($line -match '^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=') {
            $key = $Matches[1]
            if ($seen.Add($key)) {
                $keys.Add($key)
            }
        }
    }
    return @($keys)
}

function Invoke-WithAuthoritativeDotEnv {
    param(
        [Parameter(Mandatory = $true)][string]$EnvFile,
        [Parameter(Mandatory = $true)][scriptblock]$ScriptBlock,
        [string[]]$PreserveKeys = @()
    )
    $dotEnvKeys = @(Get-DotEnvKeys -Path $EnvFile)
    if ($dotEnvKeys.Count -eq 0) {
        return & $ScriptBlock
    }

    $protected = New-Object "System.Collections.Generic.HashSet[string]" ([System.StringComparer]::OrdinalIgnoreCase)
    foreach ($k in $script:ProtectedHostEnvKeys) { [void]$protected.Add($k) }
    foreach ($k in @($PreserveKeys)) {
        if ($k) { [void]$protected.Add([string]$k) }
    }

    $stripTargets = New-Object "System.Collections.Generic.HashSet[string]" ([System.StringComparer]::OrdinalIgnoreCase)
    foreach ($k in $dotEnvKeys) {
        if (-not $protected.Contains($k)) {
            [void]$stripTargets.Add($k)
        }
    }

    $saved = @{}
    $processEnv = [System.Environment]::GetEnvironmentVariables("Process")
    foreach ($entry in $processEnv.GetEnumerator()) {
        $name = [string]$entry.Key
        if ($stripTargets.Contains($name)) {
            $saved[$name] = [string]$entry.Value
            [System.Environment]::SetEnvironmentVariable($name, $null, "Process")
        }
    }

    try {
        return & $ScriptBlock
    } finally {
        foreach ($name in $saved.Keys) {
            [System.Environment]::SetEnvironmentVariable($name, $saved[$name], "Process")
        }
    }
}

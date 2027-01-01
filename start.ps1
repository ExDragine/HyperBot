#Requires -Version 5.1
[CmdletBinding()]
param([switch]$RemoteServer)
$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
    if (-not (Test-Path -LiteralPath 'env.toml' -PathType Leaf)) { throw "Run setup.ps1 first." }
    if ($RemoteServer) {
        & uv run --locked --no-dev python -m core.bridge.worker
    } else {
        & uv run --locked --no-dev nb run
    }
    if ($LASTEXITCODE -ne 0) { throw "Service stopped ($LASTEXITCODE)." }
} finally {
    Pop-Location
}

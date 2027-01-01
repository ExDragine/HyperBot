#Requires -Version 5.1
[CmdletBinding()]
param(
    [string]$MigrateFrom,
    [switch]$ImportConfig,
    [switch]$SkipBrowser
)

$ErrorActionPreference = 'Stop'
$options = @()
if ($MigrateFrom) {
    $options += @('--migrate-from', (Resolve-Path -LiteralPath $MigrateFrom).Path)
}
if ($ImportConfig) { $options += '--import-config' }

Push-Location -LiteralPath $PSScriptRoot
try {
    & uv sync --locked --no-dev --inexact
    if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed." }
    if (-not $SkipBrowser) {
        & uv run --locked --no-dev playwright install chromium --only-shell
        if ($LASTEXITCODE -ne 0) { throw "Chromium installation failed." }
    }
    & uv run --locked --no-dev python -m scripts.local_setup @options
    if ($LASTEXITCODE -ne 0) { throw "Setup failed. See the error above." }
} finally {
    Pop-Location
}

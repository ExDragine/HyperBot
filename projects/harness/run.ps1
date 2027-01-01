Set-Location -LiteralPath $PSScriptRoot
uv run --locked --no-dev python -m core.bridge.worker
exit $LASTEXITCODE

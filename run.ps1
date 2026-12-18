.venv/Scripts/Activate.ps1

do {
    uv run --locked --no-dev nb run
    sleep 5
}while($true)

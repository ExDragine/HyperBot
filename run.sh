#!/usr/bin/env bash

source .venv/bin/activate

while true; do
    uv run --locked --no-dev nb run
    sleep 5
done

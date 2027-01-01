#!/bin/sh
set -eu
cd "$(dirname "$0")"
exec uv run --locked --no-dev python -m core.bridge.worker

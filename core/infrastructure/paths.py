"""Deployment-local state. Absence of the opt-in preserves historical paths."""
import os
from pathlib import Path

from dotenv import dotenv_values


def deployment_option(name: str) -> str | None:
    """Resolve an explicit deployment override without exporting the .env file."""
    value = os.getenv(name)
    if value is None and not os.getenv("PYTHON_DOTENV_DISABLED"):
        value = dotenv_values(".env", interpolate=False).get(name)
    return value


def state_dir(legacy: str = "cache") -> Path:
    return Path(deployment_option("HYPERBOT_STATE_DIR") or legacy)

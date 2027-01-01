"""DeepSeek tools available directly to the main Agent."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.capabilities.declarations import NamedTool


def direct_tools() -> tuple[tuple[NamedTool, bool], ...]:
    """Return each tool with its read-only error policy."""
    from .balance import get_deepseek_api_balance
    from .ocr import deepseek_ocr

    # An OCR request uploads a file and may already have been billed on timeout.
    return ((get_deepseek_api_balance, True), (deepseek_ocr, False))

class ToolExecutionUncertainError(RuntimeError):
    """A potentially mutating tool failed; do not invite the model to repeat it."""


class WeeklyQuotaExceeded(RuntimeError):
    """The authenticated QQ sender has exhausted their shared weekly allowance."""

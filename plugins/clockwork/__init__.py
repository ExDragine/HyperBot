"""Only register scheduler hooks and commands under the NoneBot loader."""

if globals().get("__plugin__") is not None:
    from . import runtime as runtime

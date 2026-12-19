"""Integration with hosts that expose a before-effect callback."""

from . import Session


def mount_audit(session: Session, register):
    """Pass batch and effect guards to the host. Return its unsubscribe callback."""
    return register(before_batch=session.guard_batch, submit=session.guarded)

"""Shared drawing entry point and request rate limiter."""

import math
from collections import defaultdict, deque
from dataclasses import dataclass
from threading import Lock

from utils.providers.openai.images import ImageOptionError, ImageOptions, paint

__all__ = ["ImageOptionError", "ImageOptions", "PaintRateLimitResult", "PaintRateLimiter", "agent_paint_rate_limiter", "paint"]


@dataclass(frozen=True)
class PaintRateLimitResult:
    allowed: bool
    retry_after_seconds: int = 0


class PaintRateLimiter:
    def __init__(self):
        self._requests: dict[str, deque[float]] = defaultdict(deque)
        self._lock = Lock()

    def check(
        self,
        user_id: str,
        *,
        now: float,
        max_requests: int,
        window_seconds: int,
    ) -> PaintRateLimitResult:
        if max_requests <= 0 or window_seconds <= 0:
            return PaintRateLimitResult(True, 0)

        with self._lock:
            requests = self._requests[user_id]
            cutoff = now - window_seconds
            while requests and requests[0] <= cutoff:
                requests.popleft()

            if len(requests) >= max_requests:
                retry_after = max(1, math.ceil(window_seconds - (now - requests[0])))
                return PaintRateLimitResult(False, retry_after)

            requests.append(now)
            return PaintRateLimitResult(True, 0)

    def release_unused(self, user_id: str, timestamp: float) -> None:
        """Release capacity reserved while a model could choose hosted image generation."""
        with self._lock:
            requests = self._requests.get(user_id)
            if requests and timestamp in requests:
                requests.remove(timestamp)
                if not requests:
                    del self._requests[user_id]


agent_paint_rate_limiter = PaintRateLimiter()

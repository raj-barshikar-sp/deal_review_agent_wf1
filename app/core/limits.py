"""Request rate limiting."""

import os
import threading
import time

from fastapi import HTTPException


class RateLimit:
    """Sliding-window limit shared by every caller of one route."""

    def __init__(self, name: str, default_per_minute: int):
        self.name = name
        self.per_minute = int(os.environ.get(f"RATE_LIMIT_{name.upper()}", default_per_minute))
        self._hits: list[float] = []
        self._lock = threading.Lock()

    def __call__(self) -> None:
        now = time.monotonic()
        with self._lock:
            self._hits = [stamp for stamp in self._hits if now - stamp < 60]
            if self.per_minute > 0 and len(self._hits) >= self.per_minute:
                raise HTTPException(status_code=429, detail="too many requests, try again shortly")
            self._hits.append(now)

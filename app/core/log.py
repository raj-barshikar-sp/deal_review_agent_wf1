"""Logging helpers: levelled output and sanitised, opaque error details."""

import logging
import os
import re
import sys
import threading
import uuid
from pathlib import Path

logger = logging.getLogger("dra")

# Compliance trail: one line per action, "[INFO][YYYY-MM-DD:HH:MM:SS]: <action>".
# Goes to stdout (collected by the host) and to audit-logs.txt next to the app.
audit_logger = logging.getLogger("dra.audit")
AUDIT_FILE = Path(__file__).resolve().parents[2] / "audit-logs.txt"
_audit_ready = False
_audit_lock = threading.Lock()

_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


def configure() -> None:
    level = os.environ.get("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(message)s")
    logger.setLevel(level)


def _audit_setup() -> None:
    global _audit_ready
    with _audit_lock:
        if _audit_ready:
            return
        formatter = logging.Formatter("[%(levelname)s][%(asctime)s]: %(message)s", "%Y-%m-%d:%H:%M:%S")
        handlers = [logging.StreamHandler(sys.stdout)]
        try:
            handlers.append(logging.FileHandler(AUDIT_FILE, encoding="utf-8"))
        except OSError:
            pass  # read-only disk: stdout still carries the trail
        for handler in handlers:
            handler.setFormatter(formatter)
            audit_logger.addHandler(handler)
        audit_logger.setLevel(logging.INFO)
        audit_logger.propagate = False
        _audit_ready = True


def audit(action: str, *args, level: str = "info") -> None:
    """Record one workflow action. Never pass tokens, secrets or file contents."""
    _audit_setup()
    text = clean(action % args if args else action, 1000)
    getattr(audit_logger, level)(text)


def clean(value, limit: int = 300) -> str:
    """One line, no control characters, so user text cannot forge log entries."""
    text = _CONTROL.sub(" ", str(value)).strip()
    return text if len(text) <= limit else text[:limit] + "..."


def public_error(exc: BaseException, label: str) -> str:
    """Log the real error with a reference; hand the caller only the reference."""
    ref = uuid.uuid4().hex[:8]
    logger.error("%s ref=%s: %s", label, ref, clean(exc, 2000))
    return f"{label} (ref {ref})"

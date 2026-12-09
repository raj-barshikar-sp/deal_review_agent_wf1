"""Take the screenshot on the separate screenshot service instead of locally."""

import base64
import json
import os
import urllib.error
import urllib.request

from app.core.http import fetch

TIMEOUT_SECONDS = 280


def remote_url() -> str:
    return os.environ.get("SCREENSHOT_SERVICE_URL", "").strip().rstrip("/")


def capture_remote(quote):
    """Same result as capture(): the PNG comes back as bytes and is never written to this server."""
    request = urllib.request.Request(
        remote_url() + "/screenshot",
        data=json.dumps({"quote_number": quote}).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + os.environ.get("SCREENSHOT_SERVICE_TOKEN", ""),
        },
        method="POST",
    )
    try:
        # A POST that takes a screenshot: only resent when the service did not start it (429, 503, no connection).
        status, raw, _headers = fetch(request, timeout=TIMEOUT_SECONDS)
        if status >= 400:
            raise ValueError(f"screenshot service answered HTTP {status}")
        data = json.loads(raw)
        return {
            "png": base64.b64decode(data["png_base64"]),
            "taken_at": data["taken_at"],
            "page_url": data["page_url"],
        }
    except (urllib.error.URLError, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError("Screenshot service failed") from exc

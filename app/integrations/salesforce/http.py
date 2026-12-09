"""Low-level Salesforce HTTP helpers. No authentication here."""

import json
import os
import urllib.error
import urllib.parse
import urllib.request

from app.core.env import load_env
from app.core.http import fetch

from .constants import DEFAULT_API_VERSION
from .error_log import log_salesforce_error


def instance_url():
    load_env()
    base_url = os.environ.get("SALESFORCE_INSTANCE_URL", "").strip().rstrip("/")
    if not base_url.startswith("https://"):
        raise RuntimeError("SALESFORCE_INSTANCE_URL must be an https URL.")
    return base_url


def read_response(request, idempotent=None):
    """(body, status, content type). Transient failures are retried; see app.core.http.fetch."""
    url = request.full_url
    try:
        status, body, headers = fetch(request, timeout=30, idempotent=idempotent)
    except urllib.error.URLError as error:
        log_salesforce_error(f"URLError {request.get_method()}", url, None, "", str(error.reason))
        raise RuntimeError(f"Salesforce request failed: {error.reason}") from error
    content_type = headers.get_content_type() if hasattr(headers, "get_content_type") else ""
    if status >= 400:
        log_salesforce_error(f"HTTP {status} {request.get_method()}", url, status, content_type, body)
    return body, status, content_type


def form_post(url, form):
    request = urllib.request.Request(
        url,
        data=urllib.parse.urlencode(form).encode(),
        method="POST",
    )
    request.add_header("Content-Type", "application/x-www-form-urlencoded")
    request.add_header("Accept", "application/json")
    # Minting a token changes nothing in Salesforce, so it is safe to send again.
    raw, status, _content_type = read_response(request, idempotent=True)
    try:
        body = json.loads(raw.decode())
    except json.JSONDecodeError as exc:
        log_salesforce_error("auth non-JSON body", url, status, _content_type, raw)
        raise RuntimeError(f"Salesforce auth returned HTTP {status} with a non-JSON body") from exc
    if status >= 400:
        message = ""
        if isinstance(body, dict):
            message = str(body.get("error_description") or body.get("error") or "")
        raise RuntimeError(f"Salesforce auth HTTP {status}: {message}")
    if not isinstance(body, dict):
        raise RuntimeError("Salesforce auth returned an unexpected payload")
    return body


def api_version():
    return os.environ.get("SALESFORCE_API_VERSION", DEFAULT_API_VERSION).strip() or DEFAULT_API_VERSION

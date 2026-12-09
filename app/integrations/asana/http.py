"""Asana HTTP transport and error mapping."""

import json
import urllib.error
import urllib.parse
import urllib.request

from app.core.http import fetch

from .errors import AsanaError
from .settings import API_URL, TOKEN_URL


def send(method: str, path: str, params: dict | None, payload: dict | None, token: str) -> dict:
    url = API_URL + path
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    body = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(url, data=body, method=method)
    request.add_header("Authorization", f"Bearer {token}")
    request.add_header("Accept", "application/json")
    if body is not None:
        request.add_header("Content-Type", "application/json")
    return open_request(request)


def token_request(form: dict) -> dict:
    request = urllib.request.Request(
        TOKEN_URL,
        data=urllib.parse.urlencode(form).encode(),
        method="POST",
    )
    request.add_header("Content-Type", "application/x-www-form-urlencoded")
    request.add_header("Accept", "application/json")
    try:
        # An authorization code works once, so only refreshing a token is safe to send again.
        return open_request(request, idempotent=form.get("grant_type") != "authorization_code")
    except AsanaError as exc:
        if exc.status in {400, 401}:
            raise AsanaError("Asana authorization failed. Open /asana/authorize", 401) from exc
        raise


def open_request(request: urllib.request.Request, idempotent: bool | None = None) -> dict:
    """Transient failures are retried; a POST that creates a task is only resent when Asana did not act on it."""
    try:
        status, raw, _headers = fetch(request, timeout=30, idempotent=idempotent)
    except urllib.error.URLError as exc:
        raise AsanaError(f"Asana request failed: {exc.reason}", 502) from exc
    if status >= 400:
        raise AsanaError(error_message(raw) or f"Asana returned HTTP {status}", status)
    if not raw:
        return {}
    return json.loads(raw)


def error_message(raw: bytes) -> str:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return ""
    errors = payload.get("errors") if isinstance(payload, dict) else None
    if isinstance(errors, list) and errors:
        message = errors[0].get("message")
        if isinstance(message, str):
            return message
    if isinstance(payload, dict):
        message = payload.get("error_description") or payload.get("error")
        if isinstance(message, str):
            return message
    return ""

"""Authenticated Jira Cloud REST requests."""

import base64
import json
import urllib.error
import urllib.parse
import urllib.request

from app.core.http import fetch

from .errors import JiraError
from .settings import base_url, credentials


def get(path: str, params: dict | None = None) -> dict:
    return request("GET", path, params, None)


def request(
    method: str,
    path: str,
    params: dict | None = None,
    payload: dict | None = None,
    idempotent: bool | None = None,
) -> dict:
    """One Jira call. Transient failures are retried; a POST that creates an issue is only resent when Jira did not act on it."""
    url = base_url() + path
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    body = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(url, data=body, method=method)
    email, token = credentials()
    req.add_header("Authorization", "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode())
    req.add_header("Accept", "application/json")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        status, raw, _headers = fetch(req, timeout=30, idempotent=idempotent)
    except urllib.error.URLError as exc:
        raise JiraError(f"Jira request failed: {exc.reason}", 502) from exc
    if status >= 400:
        raise JiraError(error_message(raw) or f"Jira returned HTTP {status}", status)
    return json.loads(raw) if raw else {}


def error_message(raw: bytes) -> str:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return ""
    if not isinstance(payload, dict):
        return ""
    messages = [str(m) for m in payload.get("errorMessages") or []]
    messages += [f"{field}: {text}" for field, text in (payload.get("errors") or {}).items()]
    return "; ".join(messages)[:300]

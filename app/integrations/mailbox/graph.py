"""Shared mailbox over Microsoft Graph, app-only (client credentials, Mail.Read)."""

import json
import time
import urllib.error
import urllib.parse
import urllib.request

from app.core.env import setting
from app.core.http import ssl_context
from app.core.log import audit

GRAPH_URL = "https://graph.microsoft.com/v1.0"
PAGE_SIZE = 50
FIELDS = "id,internetMessageId,subject,body,receivedDateTime"
REQUIRED = ("MAILBOX_TENANT_ID", "MAILBOX_CLIENT_ID", "MAILBOX_CLIENT_SECRET", "MAILBOX_ADDRESS")

_token = ""
_deadline = 0.0


class MailboxError(RuntimeError):
    pass


def configured() -> bool:
    return all(setting(name) for name in REQUIRED)


def _send(request: urllib.request.Request) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(request, context=ssl_context(), timeout=60) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read()
    except (urllib.error.URLError, TimeoutError) as error:
        raise MailboxError(f"Mailbox request failed: {getattr(error, 'reason', error)}") from error
    try:
        return status, json.loads(raw.decode() or "{}")
    except ValueError:
        return status, {}


def _reason(body: dict) -> str:
    error = body.get("error")
    if isinstance(error, dict):
        return str(error.get("code") or "") + " " + str(error.get("message") or "")
    return str(body.get("error_description") or error or "")


def access_token() -> str:
    global _token, _deadline
    if _token and time.time() < _deadline:
        return _token
    missing = [name for name in REQUIRED if not setting(name)]
    if missing:
        raise MailboxError("Set " + ", ".join(missing))
    form = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": setting("MAILBOX_CLIENT_ID"),
            "client_secret": setting("MAILBOX_CLIENT_SECRET"),
            "scope": "https://graph.microsoft.com/.default",
        }
    ).encode()
    tenant = urllib.parse.quote(setting("MAILBOX_TENANT_ID"), safe="")
    status, body = _send(
        urllib.request.Request(
            f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token", data=form, method="POST"
        )
    )
    if status >= 400 or not body.get("access_token"):
        raise MailboxError(f"Mailbox token request HTTP {status}: {_reason(body)}"[:300])
    audit("Mailbox auth: Microsoft Graph token issued")
    _token = body["access_token"]
    _deadline = time.time() + int(body.get("expires_in") or 3600) - 120
    return _token


def _get(url: str) -> dict:
    status, body = _send(
        urllib.request.Request(
            url,
            headers={
                "Authorization": "Bearer " + access_token(),
                # Plain text, not HTML, so the body is what the purchase handler expects.
                "Prefer": 'outlook.body-content-type="text"',
            },
        )
    )
    if status >= 400:
        raise MailboxError(f"Mailbox read HTTP {status}: {_reason(body)}"[:300])
    return body


def inbox_messages_since(since: str) -> list[dict]:
    """Inbox messages received at or after `since` (UTC, e.g. 2026-12-02T09:00:00Z), oldest first."""
    mailbox = urllib.parse.quote(setting("MAILBOX_ADDRESS"), safe="@")
    query = {
        "$filter": f"receivedDateTime ge {since}",
        "$orderby": "receivedDateTime asc",
        "$select": FIELDS,
        "$top": str(PAGE_SIZE),
    }
    url = f"{GRAPH_URL}/users/{mailbox}/mailFolders/inbox/messages?" + "&".join(
        f"{key}={urllib.parse.quote(value, safe='')}" for key, value in query.items()
    )
    messages: list[dict] = []
    while url:
        page = _get(url)
        messages.extend(page.get("value") or [])
        url = page.get("@odata.nextLink") or ""
    return messages

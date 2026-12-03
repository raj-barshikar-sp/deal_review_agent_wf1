"""Classify shared-mailbox mail and forward purchase acknowledgements to /purchase-acknowledge.

The handler itself is untouched and not idempotent (every call creates an Asana task), so this
module remembers which messages it has already sent in mailbox_state.json.
"""

import json
import urllib.error
import urllib.request
from datetime import datetime, timezone

from app.config import PORT, ROOT
from app.core.env import setting
from app.core.http import ssl_context
from app.core.log import audit, clean
from app.integrations import mailbox
from app.services.purchase import PA_SUFFIX

STATE_PATH = ROOT / "mailbox_state.json"
MAX_ATTEMPTS = 3  # server errors and an unreachable server are retried this many polls, then dropped
POST_TIMEOUT_SECONDS = 300  # the handler downloads PDFs and uploads to SharePoint before it answers
REPLY_PREFIXES = ("re:", "fw:", "fwd:")


def is_purchase_acknowledgement(subject: str | None) -> bool:
    """Same subject rule the handler enforces: '<Account> - Purchase Acknowledgement for SailPoint Offerings'.

    Replies and forwards are skipped: they would create a second task for a quote already handled,
    named 'RE: <Account>'.
    """
    subject = (subject or "").strip()
    if subject.lower().startswith(REPLY_PREFIXES):
        return False
    return subject.endswith(PA_SUFFIX) and bool(subject[: -len(PA_SUFFIX)].strip())


def target_url() -> str:
    return setting("PURCHASE_ACK_URL") or f"http://127.0.0.1:{PORT}/purchase-acknowledge"


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load() -> dict:
    try:
        state = json.loads(STATE_PATH.read_text())
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _save(state: dict) -> None:
    temp = STATE_PATH.with_suffix(".tmp")
    temp.write_text(json.dumps(state, indent=1))
    temp.replace(STATE_PATH)


def _post(subject: str, body: str) -> tuple[int, str] | None:
    """(HTTP status, response text), or None when the server could not be reached at all."""
    request = urllib.request.Request(
        target_url(),
        data=json.dumps({"subject": subject, "body": body}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, context=ssl_context(), timeout=POST_TIMEOUT_SECONDS) as response:
            return response.status, response.read().decode(errors="replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode(errors="replace")
    except urllib.error.URLError as error:
        if isinstance(error.reason, TimeoutError):
            raise TimeoutError from error
        return None


def _detail(text: str) -> str:
    try:
        detail = json.loads(text).get("detail")
    except (ValueError, AttributeError):
        return ""
    if isinstance(detail, dict):
        detail = detail.get("error")
    return clean(detail or "", 200)


def _deliver(message: dict) -> str:
    """'sent', 'dropped' (do not look at this message again) or 'retry'."""
    subject = message.get("subject") or ""
    body = (message.get("body") or {}).get("content") or ""
    label = clean(subject)
    try:
        reply = _post(subject, body)
    except TimeoutError:
        audit("Mailbox: %s - no answer from the server in time; not retried, check Asana before resending", label, level="error")
        return "dropped"
    if reply is None:
        audit("Mailbox: %s - server unreachable at %s, will retry", label, target_url(), level="warning")
        return "retry"
    status, text = reply
    if 200 <= status < 300:
        audit("Mailbox: %s - sent to purchase-acknowledge (HTTP %s)", label, status)
        return "sent"
    if status == 429 or status >= 500:
        audit("Mailbox: %s - purchase-acknowledge returned HTTP %s, will retry", label, status, level="warning")
        return "retry"
    audit("Mailbox: %s - rejected by purchase-acknowledge (HTTP %s): %s", label, status, _detail(text), level="error")
    return "dropped"


def poll_once() -> dict:
    """Read new inbox mail once and send each unseen purchase acknowledgement. Returns counts.

    The first ever pass starts at 'now', so the existing backlog is never turned into tasks.
    """
    state = _load()
    first_run = not state.get("since")
    since = state.get("since") or _stamp(datetime.now(timezone.utc))
    done: dict[str, str] = state.get("done") or {}
    attempts: dict[str, int] = state.get("attempts") or {}
    state = {"since": since, "done": done, "attempts": attempts}
    if first_run:
        audit("Mailbox: first run, reading mail received from %s onward", since)
    counts = {"seen": 0, "matched": 0, "sent": 0, "dropped": 0, "retry": 0}
    watermark, blocked = since, False
    for message in mailbox.inbox_messages_since(since):
        counts["seen"] += 1
        received = message.get("receivedDateTime") or since
        key = message.get("internetMessageId") or message["id"]
        if is_purchase_acknowledgement(message.get("subject")) and key not in done:
            counts["matched"] += 1
            outcome = _deliver(message)
            if outcome == "retry":
                attempts[key] = attempts.get(key, 0) + 1
                if attempts[key] >= MAX_ATTEMPTS:
                    audit("Mailbox: %s - gave up after %s attempts", clean(message.get("subject")), MAX_ATTEMPTS, level="error")
                    outcome = "dropped"
            counts[outcome] += 1
            if outcome == "retry":
                blocked = True  # keep the watermark before this message so the next poll sees it again
            else:
                done[key] = received
                attempts.pop(key, None)
            _save(state)  # after every delivery, so a crash cannot resend it
        if not blocked:
            watermark = received
    state["since"] = watermark
    state["done"] = {key: stamp for key, stamp in done.items() if stamp >= watermark}
    _save(state)
    if counts["matched"]:
        audit("Mailbox: poll finished, %s", ", ".join(f"{name}={value}" for name, value in counts.items()))
    return counts

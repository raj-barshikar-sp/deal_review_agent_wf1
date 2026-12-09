"""Classify shared-mailbox mail and forward purchase acknowledgements to /purchase-acknowledge.

The handler itself is untouched and not idempotent (every call creates an Asana task), so this
module guards against duplicates twice: it asks Asana whether the quote already has a task, and it
remembers what it has sent in mailbox_state.json.
"""

import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.config import PORT, ROOT
from app.core.env import setting
from app.core.http import ssl_context
from app.core.log import audit, clean
from app.integrations import mailbox
from app.integrations.asana.lookup import find_task_by_quote
from app.services.purchase import PA_SUFFIX, QUOTE_IN_BODY

# MAILBOX_STATE_FILE moves it somewhere writable, such as /tmp in a container whose app folder is read-only.
STATE_PATH = Path(setting("MAILBOX_STATE_FILE") or ROOT / "mailbox_state.json")
MAX_ATTEMPTS = 3  # server errors and an unreachable server are retried this many polls, then dropped
POST_TIMEOUT_SECONDS = 300  # the handler downloads PDFs and uploads to SharePoint before it answers
REPLY_PREFIXES = ("re:", "fw:", "fwd:")
GOOGLE_ID_TOKEN_URL = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity"


def is_purchase_acknowledgement(subject: str | None) -> bool:
    """Same subject rule the handler enforces: '<Account> - Purchase Acknowledgement for SailPoint Offerings'.

    Replies and forwards are skipped: they would create a second task for a quote already handled,
    named 'RE: <Account>'.
    """
    subject = (subject or "").strip()
    if subject.lower().startswith(REPLY_PREFIXES):
        return False
    return subject.endswith(PA_SUFFIX) and bool(subject[: -len(PA_SUFFIX)].strip())


def quote_in(body: str) -> str | None:
    """The one quote number in the body, or None. The handler rejects any other email itself."""
    quotes = set(QUOTE_IN_BODY.findall(body))
    return quotes.pop() if len(quotes) == 1 else None


def target_url() -> str:
    return setting("PURCHASE_ACK_URL") or f"http://127.0.0.1:{PORT}/purchase-acknowledge"


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _first_run_start() -> str:
    """Where a poller with no saved state starts: now, or MAILBOX_LOOKBACK_MINUTES ago.

    A Cloud Run job has no saved state between runs, so it sets a lookback of its schedule interval
    plus an overlap (every 5 minutes with a 3-minute overlap is 8), and relies on the Asana check to
    skip what an earlier run already handled.
    """
    minutes = float(setting("MAILBOX_LOOKBACK_MINUTES") or 0)
    return _stamp(datetime.now(timezone.utc) - timedelta(minutes=minutes))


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


def _google_id_token(audience: str) -> str:
    """An ID token for calling a Cloud Run service, from the metadata server. '' off Google Cloud."""
    request = urllib.request.Request(
        f"{GOOGLE_ID_TOKEN_URL}?audience={urllib.parse.quote(audience, safe='')}",
        headers={"Metadata-Flavor": "Google"},
    )
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            return response.read().decode().strip()
    except (urllib.error.URLError, OSError):
        return ""


def _post(subject: str, body: str) -> tuple[int, str] | None:
    """(HTTP status, response text), or None when the server could not be reached at all."""
    url = target_url()
    headers = {"Content-Type": "application/json"}
    if url.startswith("https://"):
        # A private Cloud Run service only accepts a Google identity token for its own address.
        parts = urllib.parse.urlsplit(url)
        token = _google_id_token(f"{parts.scheme}://{parts.netloc}")
        if token:
            headers["Authorization"] = "Bearer " + token
        else:
            audit("Mailbox: no Google identity token available (not running on Google Cloud?), calling without one", level="warning")
    request = urllib.request.Request(
        url, data=json.dumps({"subject": subject, "body": body}).encode(), headers=headers, method="POST"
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
    """What happened to one purchase acknowledgement.

    'sent' and 'skipped' (the quote already has an Asana task) and 'dropped' (the handler rejected
    it for good) are final. 'retry' counts towards MAX_ATTEMPTS. 'wait' does not: Asana could not be
    checked, or the server refused our credentials. Neither is the email's fault, so it must not be
    given up on.
    """
    subject = message.get("subject") or ""
    body = (message.get("body") or {}).get("content") or ""
    label = clean(subject)
    quote = quote_in(body)
    if quote:
        try:
            existing = find_task_by_quote(quote)
        except Exception as exc:  # noqa: BLE001 - never post without having checked
            audit("Mailbox: %s - could not check Asana for %s (%s), will try again", label, quote, clean(exc, 150), level="error")
            return "wait"
        if existing:
            audit("Mailbox: %s - Asana task %s already exists for %s, skipped", label, existing.get("gid"), quote)
            return "skipped"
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
    if status in (401, 403):
        audit("Mailbox: %s - purchase-acknowledge refused our credentials (HTTP %s), will try again", label, status, level="error")
        return "wait"
    if status == 429 or status >= 500:
        audit("Mailbox: %s - purchase-acknowledge returned HTTP %s, will retry", label, status, level="warning")
        return "retry"
    audit("Mailbox: %s - rejected by purchase-acknowledge (HTTP %s): %s", label, status, _detail(text), level="error")
    return "dropped"


def poll_once() -> dict:
    """Read new inbox mail once and send each unseen purchase acknowledgement. Returns counts.

    With no saved state the pass starts at 'now' (or MAILBOX_LOOKBACK_MINUTES ago), so the existing
    backlog is never turned into tasks.
    """
    state = _load()
    first_run = not state.get("since")
    since = state.get("since") or _first_run_start()
    done: dict[str, str] = state.get("done") or {}
    attempts: dict[str, int] = state.get("attempts") or {}
    state = {"since": since, "done": done, "attempts": attempts}
    if first_run:
        audit("Mailbox: first run, reading mail received from %s onward", since)
    counts = {"seen": 0, "matched": 0, "sent": 0, "skipped": 0, "dropped": 0, "retry": 0, "wait": 0}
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
            if outcome in ("retry", "wait"):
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

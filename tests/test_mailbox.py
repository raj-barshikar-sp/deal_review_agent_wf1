import json
import urllib.parse

import pytest

from app.integrations.mailbox import graph
from app.schemas import Email
from app.services import mailbox as service
from app.services.mailbox import is_purchase_acknowledgement
from app.services.purchase import PA_SUFFIX, extract_purchase


def message(subject, body="Signed quote Q-123456.", key="<a@x>", received="2026-12-02T10:00:00Z"):
    return {
        "id": "graph-" + key,
        "internetMessageId": key,
        "subject": subject,
        "body": {"contentType": "text", "content": body},
        "receivedDateTime": received,
    }


@pytest.mark.parametrize(
    "subject, expected",
    [
        ("Fidelity Investments" + PA_SUFFIX, True),
        ("  Fidelity Investments" + PA_SUFFIX + "  ", True),
        ("Hello", False),
        (None, False),
        (PA_SUFFIX, False),
        ("Acme - Purchase Acknowledgement for SailPoint", False),
        ("Acme" + PA_SUFFIX + " (updated)", False),
        ("acme - purchase acknowledgement for sailpoint offerings", False),
        ("RE: Acme" + PA_SUFFIX, False),
        ("Fwd: Acme" + PA_SUFFIX, False),
        ("FW: Acme" + PA_SUFFIX, False),
    ],
)
def test_classification(subject, expected):
    assert is_purchase_acknowledgement(subject) is expected


@pytest.fixture
def sent(monkeypatch, tmp_path):
    """Isolated state file, a fake inbox, and a fake server that records what it receives."""
    monkeypatch.setattr(service, "STATE_PATH", tmp_path / "state.json")
    box = {"messages": [], "since": []}
    calls = []
    reply = {"value": (200, "{}")}

    def inbox(since):
        box["since"].append(since)
        return box["messages"]

    def post(subject, body):
        calls.append({"subject": subject, "body": body})
        return reply["value"]

    asana = {"found": None, "error": None, "asked": []}
    box["asana"] = asana

    def lookup(quote):
        asana["asked"].append(quote)
        if asana["error"]:
            raise asana["error"]
        return asana["found"]

    monkeypatch.setattr(service.mailbox, "inbox_messages_since", inbox)
    monkeypatch.setattr(service, "_post", post)
    monkeypatch.setattr(service, "find_task_by_quote", lookup)
    return box, calls, reply


def test_first_run_starts_now_and_sends_nothing_old(sent):
    box, calls, _ = sent
    assert service.poll_once()["matched"] == 0
    state = json.loads(service.STATE_PATH.read_text())
    assert box["since"] == [state["since"]]
    assert state["since"].endswith("Z")
    assert calls == []


def test_sends_only_matching_mail_with_the_handler_payload(sent):
    box, calls, _ = sent
    ack = message("Fidelity Investments" + PA_SUFFIX, key="<ack@x>", received="2026-12-02T10:00:01Z")
    other = message("Lunch?", key="<other@x>", received="2026-12-02T10:00:02Z")
    box["messages"] = [ack, other]
    counts = service.poll_once()
    assert (counts["seen"], counts["matched"], counts["sent"]) == (2, 1, 1)
    assert calls == [{"subject": "Fidelity Investments" + PA_SUFFIX, "body": "Signed quote Q-123456."}]
    # the exact payload the existing endpoint accepts
    task = extract_purchase(Email(**calls[0]))
    assert (task.task_name, task.quote_number) == ("Fidelity Investments", "Q-123456")


def test_same_message_is_never_sent_twice(sent):
    box, calls, _ = sent
    box["messages"] = [message("Acme" + PA_SUFFIX)]
    service.poll_once()
    service.poll_once()
    assert len(calls) == 1


def test_handler_rejection_is_not_retried(sent):
    box, calls, reply = sent
    reply["value"] = (422, json.dumps({"detail": "body must contain exactly one quote number matching Q-XXXXXX"}))
    box["messages"] = [message("Acme" + PA_SUFFIX, body="no quote here")]
    assert service.poll_once()["dropped"] == 1
    service.poll_once()
    assert len(calls) == 1


def test_unreachable_server_is_retried_then_given_up(sent):
    box, calls, reply = sent
    reply["value"] = None
    box["messages"] = [message("Acme" + PA_SUFFIX, received="2026-12-02T10:00:00Z")]
    for _ in range(service.MAX_ATTEMPTS):
        service.poll_once()
    assert len(calls) == service.MAX_ATTEMPTS
    service.poll_once()
    assert len(calls) == service.MAX_ATTEMPTS  # given up, not retried forever


def test_server_error_keeps_the_watermark_so_the_message_is_seen_again(sent):
    box, calls, reply = sent
    service._save({"since": "2026-12-02T09:00:00Z", "done": {}, "attempts": {}})
    reply["value"] = (502, "{}")
    box["messages"] = [message("Acme" + PA_SUFFIX, received="2026-12-02T10:00:00Z")]
    assert service.poll_once()["retry"] == 1
    assert json.loads(service.STATE_PATH.read_text())["since"] == "2026-12-02T09:00:00Z"
    reply["value"] = (200, "{}")
    assert service.poll_once()["sent"] == 1
    assert json.loads(service.STATE_PATH.read_text())["since"] == "2026-12-02T10:00:00Z"


def test_inbox_query_and_paging(monkeypatch):
    monkeypatch.setenv("MAILBOX_ADDRESS", "deals@example.com")
    urls = []
    pages = iter(
        [
            {"value": [{"id": "1"}], "@odata.nextLink": "https://graph.microsoft.com/next-page"},
            {"value": [{"id": "2"}]},
        ]
    )
    monkeypatch.setattr(graph, "_get", lambda url: urls.append(url) or next(pages))
    assert graph.inbox_messages_since("2026-12-02T09:00:00Z") == [{"id": "1"}, {"id": "2"}]
    first = urllib.parse.urlsplit(urls[0])
    assert first.path == "/v1.0/users/deals@example.com/mailFolders/inbox/messages"
    query = urllib.parse.parse_qs(first.query)
    assert query["$filter"] == ["receivedDateTime ge 2026-12-02T09:00:00Z"]
    assert query["$orderby"] == ["receivedDateTime asc"]
    assert urls[1] == "https://graph.microsoft.com/next-page"


def test_post_over_real_http(monkeypatch):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen = {}

    class Stub(BaseHTTPRequestHandler):
        def do_POST(self):
            seen["path"] = self.path
            seen["type"] = self.headers["Content-Type"]
            seen["json"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            code = 200 if "ok" in seen["json"]["subject"] else 422
            self.send_response(code)
            self.end_headers()
            self.wfile.write(b'{"detail": "nope"}')

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    monkeypatch.setenv("PURCHASE_ACK_URL", f"http://127.0.0.1:{port}/purchase-acknowledge")
    try:
        assert service._post("ok subject", "body Q-123456")[0] == 200
        assert seen["path"] == "/purchase-acknowledge"
        assert seen["type"] == "application/json"
        assert seen["json"] == {"subject": "ok subject", "body": "body Q-123456"}
        assert service._post("bad", "x")[0] == 422
    finally:
        server.shutdown()
        server.server_close()
    assert service._post("ok", "x") is None  # nothing listening any more


# --- Asana check: never create a second task for a quote that already has one ---


def test_quote_in_finds_exactly_one_quote():
    assert service.quote_in("Signed quote Q-123456.") == "Q-123456"
    assert service.quote_in("Q-123456 again Q-123456") == "Q-123456"
    assert service.quote_in("Q-123456 and Q-654321") is None
    assert service.quote_in("no quote") is None
    assert service.quote_in("Q-1234567") is None


def test_existing_asana_task_means_nothing_is_sent(sent):
    box, calls, _ = sent
    box["asana"]["found"] = {"gid": "99", "name": "Acme"}
    box["messages"] = [message("Acme" + PA_SUFFIX)]
    counts = service.poll_once()
    assert (counts["matched"], counts["skipped"], counts["sent"]) == (1, 1, 0)
    assert box["asana"]["asked"] == ["Q-123456"]
    assert calls == []
    service.poll_once()  # recorded as done, so Asana is not asked again
    assert box["asana"]["asked"] == ["Q-123456"]


def test_asana_that_cannot_be_checked_never_lets_the_email_through(sent):
    box, calls, _ = sent
    service._save({"since": "2026-12-02T09:00:00Z", "done": {}, "attempts": {}})
    box["asana"]["error"] = RuntimeError("Asana request failed: timed out")
    box["messages"] = [message("Acme" + PA_SUFFIX, received="2026-12-02T10:00:00Z")]
    for _ in range(service.MAX_ATTEMPTS + 2):  # waiting must not use up the attempts
        assert service.poll_once()["wait"] == 1
    assert calls == []
    state = json.loads(service.STATE_PATH.read_text())
    assert (state["since"], state["attempts"], state["done"]) == ("2026-12-02T09:00:00Z", {}, {})
    box["asana"]["error"] = None
    assert service.poll_once()["sent"] == 1
    assert len(calls) == 1


def test_emails_the_handler_would_reject_skip_the_lookup_but_are_still_posted(sent):
    box, calls, reply = sent
    reply["value"] = (422, json.dumps({"detail": "body must contain exactly one quote number matching Q-XXXXXX"}))
    box["messages"] = [message("Acme" + PA_SUFFIX, body="Q-123456 and Q-654321")]
    assert service.poll_once()["dropped"] == 1
    assert box["asana"]["asked"] == []
    assert len(calls) == 1


# --- refused credentials are not the email's fault ---


@pytest.mark.parametrize("status", [401, 403])
def test_refused_credentials_wait_instead_of_dropping_the_email(sent, status):
    box, calls, reply = sent
    service._save({"since": "2026-12-02T09:00:00Z", "done": {}, "attempts": {}})
    reply["value"] = (status, "{}")
    box["messages"] = [message("Acme" + PA_SUFFIX, received="2026-12-02T10:00:00Z")]
    for _ in range(service.MAX_ATTEMPTS + 2):
        assert service.poll_once()["wait"] == 1
    state = json.loads(service.STATE_PATH.read_text())
    assert (state["since"], state["attempts"], state["done"]) == ("2026-12-02T09:00:00Z", {}, {})
    reply["value"] = (200, "{}")  # permission fixed
    assert service.poll_once()["sent"] == 1


# --- a poller with no saved state (a Cloud Run job) can look back instead of starting at now ---


def test_lookback_minutes_move_the_first_start_back(sent, monkeypatch):
    from datetime import datetime, timedelta, timezone

    box, _, _ = sent
    monkeypatch.setenv("MAILBOX_LOOKBACK_MINUTES", "8")  # every 5 minutes plus a 3-minute overlap
    service.poll_once()
    start = datetime.strptime(box["since"][0], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    expected = datetime.now(timezone.utc) - timedelta(minutes=8)
    assert abs((start - expected).total_seconds()) < 30


def test_lookback_is_ignored_once_a_saved_watermark_exists(sent, monkeypatch):
    box, _, _ = sent
    service._save({"since": "2026-12-02T09:00:00Z", "done": {}, "attempts": {}})
    monkeypatch.setenv("MAILBOX_LOOKBACK_MINUTES", "8")
    service.poll_once()
    assert box["since"] == ["2026-12-02T09:00:00Z"]


def test_state_file_location_can_be_moved(monkeypatch, tmp_path):
    import importlib.util

    monkeypatch.setenv("MAILBOX_STATE_FILE", str(tmp_path / "elsewhere.json"))
    spec = importlib.util.spec_from_file_location("mailbox_fresh", service.__file__)
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)  # a separate copy, so the real module and its patches are untouched
    assert fresh.STATE_PATH == tmp_path / "elsewhere.json"


# --- Google identity token for a private Cloud Run service ---


class _Reply:
    def __init__(self, status, text):
        self.status, self.text = status, text

    def read(self):
        return self.text.encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _fake_urlopen(monkeypatch, metadata_ok=True):
    seen = []

    def urlopen(request, **kwargs):
        seen.append(request)
        if "metadata.google.internal" in request.full_url:
            if not metadata_ok:
                raise service.urllib.error.URLError("no metadata server")
            return _Reply(200, "ID-TOKEN\n")
        return _Reply(200, "{}")

    monkeypatch.setattr(service.urllib.request, "urlopen", urlopen)
    return seen


def _headers(request):
    return {name.lower(): value for name, value in request.header_items()}


def test_https_target_gets_a_google_identity_token_for_its_own_address(monkeypatch):
    monkeypatch.setenv("PURCHASE_ACK_URL", "https://deal-review-agent-1.asia-south1.run.app/purchase-acknowledge")
    seen = _fake_urlopen(monkeypatch)
    assert service._post("s", "b")[0] == 200
    metadata, post = seen
    assert "audience=https%3A%2F%2Fdeal-review-agent-1.asia-south1.run.app" in metadata.full_url
    assert _headers(metadata)["metadata-flavor"] == "Google"
    assert _headers(post)["authorization"] == "Bearer ID-TOKEN"
    assert json.loads(post.data) == {"subject": "s", "body": "b"}


def test_local_http_target_sends_no_token_and_never_asks_google(monkeypatch):
    monkeypatch.setenv("PURCHASE_ACK_URL", "http://127.0.0.1:3000/purchase-acknowledge")
    seen = _fake_urlopen(monkeypatch)
    assert service._post("s", "b")[0] == 200
    assert len(seen) == 1
    assert "authorization" not in _headers(seen[0])


def test_https_target_off_google_cloud_still_posts_without_a_token(monkeypatch):
    monkeypatch.setenv("PURCHASE_ACK_URL", "https://example.run.app/purchase-acknowledge")
    seen = _fake_urlopen(monkeypatch, metadata_ok=False)
    assert service._post("s", "b")[0] == 200
    assert "authorization" not in _headers(seen[-1])

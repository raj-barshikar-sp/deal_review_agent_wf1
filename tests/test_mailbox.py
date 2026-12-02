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

    monkeypatch.setattr(service.mailbox, "inbox_messages_since", inbox)
    monkeypatch.setattr(service, "_post", post)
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

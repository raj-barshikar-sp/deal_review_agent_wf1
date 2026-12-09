"""fetch(): retries for transient failures, and only where repeating the request is safe."""

import socket
import threading
import urllib.error
import urllib.request
from http.client import RemoteDisconnected
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app.core import http


@pytest.fixture(autouse=True)
def waits(monkeypatch):
    """Never really sleep; record how long fetch() asked to wait."""
    recorded = []
    monkeypatch.setattr(http.time, "sleep", recorded.append)
    return recorded


@pytest.fixture
def server():
    """A local server that answers each request with the next scripted (status, headers) reply."""
    state = {"replies": [], "calls": []}

    class Handler(BaseHTTPRequestHandler):
        def answer(self):
            length = int(self.headers.get("Content-Length") or 0)
            state["calls"].append((self.command, self.rfile.read(length)))
            status, headers = state["replies"].pop(0) if state["replies"] else (200, {})
            body = b"ok" if status < 400 else b'{"error": "nope"}'
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_PUT = answer

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{httpd.server_address[1]}/x"
    yield state
    httpd.shutdown()
    httpd.server_close()


def closed_port_url():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}/x"


def get(url):
    return urllib.request.Request(url)


def post(url):
    return urllib.request.Request(url, data=b"{}", method="POST")


def test_get_retries_server_errors_then_succeeds(server, waits):
    server["replies"] = [(503, {}), (502, {})]
    status, body, _ = http.fetch(get(server["url"]), timeout=5)
    assert (status, body) == (200, b"ok")
    assert len(server["calls"]) == 3
    assert 0.5 <= waits[0] <= 1.5 and 1.0 <= waits[1] <= 3.0  # exponential backoff with jitter


def test_gives_up_and_returns_the_last_error_response(server):
    server["replies"] = [(503, {})] * 5
    status, body, _ = http.fetch(get(server["url"]), timeout=5)
    assert status == 503 and b"nope" in body
    assert len(server["calls"]) == 3  # HTTP_RETRY_ATTEMPTS default


def test_client_errors_are_not_retried(server, waits):
    server["replies"] = [(404, {})]
    assert http.fetch(get(server["url"]), timeout=5)[0] == 404
    assert len(server["calls"]) == 1 and waits == []


def test_post_is_not_resent_after_a_server_error(server):
    """A 500 does not say whether the task was created, so a POST must not be repeated."""
    server["replies"] = [(500, {})]
    assert http.fetch(post(server["url"]), timeout=5)[0] == 500
    assert len(server["calls"]) == 1


def test_post_is_resent_when_rate_limited_and_retry_after_is_honoured(server, waits):
    server["replies"] = [(429, {"Retry-After": "2"})]
    assert http.fetch(post(server["url"]), timeout=5)[0] == 200
    assert len(server["calls"]) == 2 and waits == [2.0]


def test_idempotent_flag_lets_a_post_retry(server):
    server["replies"] = [(500, {})]
    assert http.fetch(post(server["url"]), timeout=5, idempotent=True)[0] == 200
    assert len(server["calls"]) == 2


def test_the_body_is_sent_again_on_each_try(server):
    server["replies"] = [(503, {})]
    http.fetch(urllib.request.Request(server["url"], data=b"payload", method="PUT"), timeout=5)
    assert server["calls"] == [("PUT", b"payload"), ("PUT", b"payload")]


def test_retry_after_is_capped(server, waits):
    server["replies"] = [(429, {"Retry-After": "3600"})]
    http.fetch(get(server["url"]), timeout=5)
    assert waits == [http.MAX_WAIT_SECONDS]


def test_unreachable_server_is_retried_then_raised_as_url_error(waits):
    with pytest.raises(urllib.error.URLError):
        http.fetch(get(closed_port_url()), timeout=5)
    assert len(waits) == 2


def test_post_to_an_unreachable_server_is_retried_because_nothing_was_sent(waits):
    with pytest.raises(urllib.error.URLError):
        http.fetch(post(closed_port_url()), timeout=5)
    assert len(waits) == 2


def test_dropped_connection_becomes_url_error(monkeypatch):
    def drop(*args, **kwargs):
        raise RemoteDisconnected("closed without a reply")

    monkeypatch.setattr(http.urllib.request, "urlopen", drop)
    with pytest.raises(urllib.error.URLError):
        http.fetch(post("http://example.invalid/x"), timeout=5)  # POST: not repeated, still normalised


def test_attempts_can_be_set(server, monkeypatch):
    monkeypatch.setenv("HTTP_RETRY_ATTEMPTS", "1")
    server["replies"] = [(503, {})]
    assert http.fetch(get(server["url"]), timeout=5)[0] == 503
    assert len(server["calls"]) == 1


def test_budget_stops_new_tries(server, monkeypatch):
    monkeypatch.setenv("HTTP_RETRY_BUDGET_SECONDS", "0")
    server["replies"] = [(503, {})]
    assert http.fetch(get(server["url"]), timeout=5)[0] == 503
    assert len(server["calls"]) == 1

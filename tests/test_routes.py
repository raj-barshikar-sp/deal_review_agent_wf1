"""The two workflow routes end to end, with the outside world faked: no company data is kept."""

import base64
import json

import pytest

from app.routes import purchase, quote_lines
from tests.test_security import post_json

PNG = b"\x89PNG\r\n\x1a\nfake"
PDF = b"%PDF-1.7 test"


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    """Keep these tests out of the real audit log, and out of the shared rate limits."""
    for module in (purchase, quote_lines):
        monkeypatch.setattr(module, "audit", lambda *args, **kwargs: None)
        module.limit._hits.clear()


def test_quote_lines_returns_the_screenshot_inline_and_no_server_path(monkeypatch):
    monkeypatch.setattr(quote_lines, "fetch_quote_lines", lambda quote: [{"Name": "QL-1"}])
    monkeypatch.setattr(quote_lines, "remote_url", lambda: "")
    monkeypatch.setattr(
        quote_lines, "capture", lambda quote: {"png": PNG, "taken_at": "2026-12-07 10:00:00 +0530", "page_url": "https://sf/r"}
    )
    monkeypatch.setattr(quote_lines.sharepoint, "configured", lambda: False)
    status, _, body = post_json("/quote-lines-drs", {"quote_number": "Q-123456"})
    data = json.loads(body)
    assert status == 200
    assert base64.b64decode(data["screenshot_png_base64"]) == PNG
    assert "screenshot_path" not in data
    assert data["drs"]["status"] == "skipped"


def test_purchase_uploads_the_pdfs_from_memory(monkeypatch):
    seen = {}

    class Created:
        key, url = "TDRT-123", "https://x.atlassian.net/browse/TDRT-123"

    report = {
        "status": "partial",
        "quote_number": "Q-123456",
        "account_name": "Acme",
        "files": ["Q-123456 Purchase Order.pdf"],
        "documents": {"purchase_order": {"status": "found", "file": "Q-123456 Purchase Order.pdf"}},
    }

    async def retrieve(quote, verbose=False):
        return report, {"Q-123456 Purchase Order.pdf": PDF}

    def upload(customer, files):
        seen.update(customer=customer, files=dict(files))
        return {"folder": "f", "folder_url": "https://sp/f", "files": {name: "https://sp/" + name for name in files}, "failed": []}

    monkeypatch.setattr(purchase.jira, "create_task", lambda task: Created())
    monkeypatch.setattr(purchase, "retrieve_documents", retrieve)
    monkeypatch.setattr(purchase.sharepoint, "configured", lambda: True)
    monkeypatch.setattr(purchase.sharepoint, "upload_deal_documents", upload)
    status, _, body = post_json(
        "/purchase-acknowledge",
        {"subject": "Acme - Purchase Acknowledgement for SailPoint Offerings", "body": "Signed quote Q-123456."},
    )
    data = json.loads(body)
    assert status == 200
    assert seen == {"customer": "Acme", "files": {"Q-123456 Purchase Order.pdf": PDF}}
    assert data["documents"]["sharepoint"]["status"] == "uploaded"
    assert data["jira_key"] == "TDRT-123"
    assert PDF.decode() not in body.decode()  # file contents are never in the response


def test_purchase_still_creates_the_task_when_salesforce_fails(monkeypatch):
    class Created:
        key, url = "TDRT-9", "https://x.atlassian.net/browse/TDRT-9"

    async def retrieve(quote, verbose=False):
        raise RuntimeError("Salesforce request failed: timed out")

    monkeypatch.setattr(purchase.jira, "create_task", lambda task: Created())
    monkeypatch.setattr(purchase, "retrieve_documents", retrieve)
    monkeypatch.setattr(purchase.sharepoint, "configured", lambda: True)
    status, _, body = post_json(
        "/purchase-acknowledge",
        {"subject": "Acme - Purchase Acknowledgement for SailPoint Offerings", "body": "Signed quote Q-123456."},
    )
    data = json.loads(body)
    assert status == 200
    assert data["documents"]["status"] == "error"
    assert data["documents"]["sharepoint"]["status"] == "skipped"

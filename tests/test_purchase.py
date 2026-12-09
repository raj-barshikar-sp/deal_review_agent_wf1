import asyncio
from datetime import date

import pytest
from pydantic import ValidationError

from app.schemas import Email, Quote
from app.services.purchase import extract_purchase

SUFFIX = " - Purchase Acknowledgement for SailPoint Offerings"
CREATED = date(2026, 11, 7)


def test_extracts_task_fields():
    task = extract_purchase(
        Email(subject="Fidelity Investments" + SUFFIX, body="Signed quote Q-123456 is attached."),
        created_on=CREATED,
    )
    assert task.task_name == "Fidelity Investments"
    assert task.description == "Signed quote Q-123456 is attached."
    assert task.delivery_date == CREATED
    assert task.period == "Nov 2026"
    assert task.quote_number == "Q-123456"


def test_repeated_quote_number_is_one_quote():
    task = extract_purchase(
        Email(subject="Acme" + SUFFIX, body="Q-123456 then Q-123456"), created_on=CREATED
    )
    assert task.quote_number == "Q-123456"


@pytest.mark.parametrize(
    "subject, body",
    [
        ("Hello", "Quote Q-123456"),
        (SUFFIX, "Quote Q-123456"),
        ("Acme" + SUFFIX, "no quote here"),
        ("Acme" + SUFFIX, "Q-123456 and Q-654321"),
        ("Acme" + SUFFIX, "Q-1234567"),
    ],
)
def test_rejects_bad_emails(subject, body):
    with pytest.raises(ValueError):
        extract_purchase(Email(subject=subject, body=body), created_on=CREATED)


def test_quote_model():
    Quote(quote_number="Q-123456")
    with pytest.raises(ValidationError):
        Quote(quote_number="Q-12")


def upload_with(monkeypatch, result, configured=True):
    from app.routes import purchase

    seen = {}

    def upload(customer, files):
        seen.update(customer=customer, files=files)
        return result

    monkeypatch.setattr(purchase.sharepoint, "configured", lambda: configured)
    monkeypatch.setattr(purchase.sharepoint, "upload_deal_documents", upload)
    return purchase, seen


def test_upload_sends_the_in_memory_files_to_sharepoint(monkeypatch):
    purchase, seen = upload_with(monkeypatch, {"folder": "f", "folder_url": "u", "files": {"a.pdf": "url"}, "failed": []})
    outcome = asyncio.run(purchase._upload({"account_name": "Acme"}, {"a.pdf": b"%PDF"}))
    assert outcome["status"] == "uploaded"
    assert seen == {"customer": "Acme", "files": {"a.pdf": b"%PDF"}}


def test_upload_reports_partial_and_total_failure(monkeypatch):
    purchase, _ = upload_with(monkeypatch, {"files": {"a.pdf": "url"}, "failed": ["b.pdf"]})
    assert asyncio.run(purchase._upload({"account_name": "Acme"}, {"a.pdf": b"1", "b.pdf": b"2"}))["status"] == "partial"
    purchase, _ = upload_with(monkeypatch, {"files": {}, "failed": ["a.pdf"]})
    assert asyncio.run(purchase._upload({"account_name": "Acme"}, {"a.pdf": b"1"}))["status"] == "error"


def test_upload_is_skipped_without_sharepoint_or_files(monkeypatch):
    purchase, seen = upload_with(monkeypatch, {}, configured=False)
    assert asyncio.run(purchase._upload({"account_name": "Acme"}, {"a.pdf": b"1"}))["status"] == "skipped"
    purchase, seen = upload_with(monkeypatch, {})
    assert asyncio.run(purchase._upload({"account_name": "Acme"}, {}))["status"] == "skipped"
    assert seen == {}

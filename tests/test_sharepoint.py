from datetime import date

import pytest

from app.integrations.sharepoint import drs_name, folder_segments, month_folder
from app.integrations.sharepoint.layout import clean_name


def test_month_folder():
    assert month_folder(date(2026, 4, 7)) == "2026.04 April"


def test_folder_segments():
    assert folder_segments("Order Processing/2024 Invoices", "Acme: Corp.", date(2026, 4, 7)) == [
        "Order Processing", "2024 Invoices", "Acme Corp", "New Deals", "2026.04 April",
    ]


def test_drs_name():
    assert drs_name(date(2026, 4, 7), "Fidelity Investments", date(2026, 3, 1)) == (
        "DRS - 4.07.2026 - Fidelity Investments (03.2026).xlsx"
    )


def test_clean_name_rejects_empty():
    with pytest.raises(ValueError):
        clean_name(" ../ ")


@pytest.fixture
def sharepoint(monkeypatch):
    """SharePoint client with the network replaced: 'bad.pdf' always fails to upload."""
    from app.integrations.sharepoint import client

    uploads = []

    def upload_file(segments, name, data):
        if name == "bad.pdf":
            raise client.SharePointError("boom")
        uploads.append((name, data))
        return "https://sp/" + name

    monkeypatch.setattr(client, "root_path", lambda: "Root")
    monkeypatch.setattr(client, "ensure_folder", lambda segments, existing=0: "https://sp/folder")
    monkeypatch.setattr(client, "upload_file", upload_file)
    monkeypatch.setattr(client, "audit", lambda *args, **kwargs: None)  # keep tests out of the real audit log
    return client, uploads


def test_in_memory_files_are_uploaded_by_name(sharepoint):
    client, uploads = sharepoint
    result = client.upload_deal_documents("Acme", {"a.pdf": b"1", "b.pdf": b"2"}, today=date(2026, 4, 7))
    assert uploads == [("a.pdf", b"1"), ("b.pdf", b"2")]
    assert result["files"] == {"a.pdf": "https://sp/a.pdf", "b.pdf": "https://sp/b.pdf"}
    assert result["failed"] == []
    assert result["folder"] == "Root/Acme/New Deals/2026.04 April"


def test_one_failed_upload_does_not_lose_the_other_files(sharepoint):
    client, uploads = sharepoint
    result = client.upload_deal_documents("Acme", {"a.pdf": b"1", "bad.pdf": b"2", "c.pdf": b"3"})
    assert [name for name, _ in uploads] == ["a.pdf", "c.pdf"]
    assert result["failed"] == ["bad.pdf"]
    assert set(result["files"]) == {"a.pdf", "c.pdf"}

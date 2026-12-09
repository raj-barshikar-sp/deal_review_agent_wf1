"""PDFs are downloaded into memory and handed back; nothing is written to the server's disk."""

import asyncio

import pytest

from app.integrations.salesforce import retrieval
from app.integrations.salesforce.documents import pdf_names

PDF = b"%PDF-1.7 test"


@pytest.fixture
def salesforce(monkeypatch):
    """A fake Salesforce with one purchase-order PDF, and a guard that fails if anything is written."""

    def rest_query(query, verbose=False, token_fn=None):
        if "FROM SBQQ__Quote__c" in query:
            return [{"Id": "QID", "SBQQ__Account__c": "ACC", "SBQQ__Account__r": {"Name": "Acme"}}]
        if "FROM SP_Agreement_Sailpoint__c" in query:
            return []
        if "FROM ContentDocumentLink" in query:
            return [
                {
                    "ContentDocument": {
                        "Title": "Purchase Order PO-1",
                        "FileExtension": "pdf",
                        "LatestPublishedVersionId": "V1",
                    }
                }
            ]
        raise AssertionError(query)

    def refuse(*args, **kwargs):
        raise AssertionError("retrieval must not write to disk")

    monkeypatch.setattr(retrieval, "rest_query", rest_query)
    monkeypatch.setattr(retrieval, "download_version", lambda version_id, verbose=False, token_fn=None: PDF)
    monkeypatch.setattr(retrieval, "load_env", lambda: None)
    monkeypatch.setattr(retrieval, "audit", lambda *args, **kwargs: None)  # keep tests out of the real audit log
    monkeypatch.setattr("pathlib.Path.write_bytes", refuse)
    monkeypatch.setattr("tempfile.mkstemp", refuse)


def test_pdfs_come_back_as_bytes_not_paths(salesforce):
    report, files = asyncio.run(retrieval.retrieve_documents("Q-123456"))
    name = "Q-123456 Purchase Order PO-1.pdf"
    assert files == {name: PDF}
    assert report["files"] == [name]
    assert report["documents"]["purchase_order"] == {"status": "found", "title": "Purchase Order PO-1", "file": name}
    assert report["account_name"] == "Acme"
    assert report["status"] == "partial"  # the other document kinds are missing
    assert "directory" not in report and "path" not in report["documents"]["purchase_order"]


def test_nothing_found_returns_no_files(salesforce, monkeypatch):
    monkeypatch.setattr(retrieval, "rest_query", lambda *args, **kwargs: [])
    report, files = asyncio.run(retrieval.retrieve_documents("Q-123456"))
    assert files == {} and report["status"] == "error"


def test_a_failed_download_is_reported_and_the_rest_still_come_back(salesforce, monkeypatch):
    def download(version_id, verbose=False, token_fn=None):
        raise RuntimeError("Salesforce REST HTTP 503")

    monkeypatch.setattr(retrieval, "download_version", download)
    report, files = asyncio.run(retrieval.retrieve_documents("Q-123456"))
    assert files == {}
    assert report["documents"]["purchase_order"]["status"] == "error"


def test_pdf_names_are_unique_and_safe():
    documents = [
        {"title": "Quote", "extension": "pdf"},
        {"title": "quote", "extension": "pdf"},
        {"title": "../../x", "extension": "pdf"},
    ]
    assert pdf_names("Q-123456", documents) == ["Q-123456 Quote.pdf", "Q-123456 quote (2).pdf", "Q-123456 x.pdf"]

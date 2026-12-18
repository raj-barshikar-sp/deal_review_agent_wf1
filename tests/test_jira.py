from datetime import date

import pytest

from app.core.env import parse_env
from app.integrations.jira import JiraError, lookup, tasks
from app.integrations.jira.client import error_message


def make_task():
    return type(
        "Task",
        (),
        {
            "task_name": "Fidelity  Investments\n",
            "description": "body text",
            "delivery_date": date(2026, 12, 9),
            "period": "Dec 2026",
            "quote_number": "Q-127182",
        },
    )()


FIELDS = {
    "period": {
        "fieldId": "customfield_1",
        "name": "Period",
        "schema": {"type": "option"},
        "allowedValues": [{"id": "10", "value": "NOV 2026"}, {"id": "11", "value": "DEC 2026"}],
    },
    "delivery date": {"fieldId": "customfield_2", "name": "Delivery Date", "schema": {"type": "date"}},
    "quote number": {"fieldId": "customfield_3", "name": "Quote Number", "schema": {"type": "string"}},
}


@pytest.fixture(autouse=True)
def jira_env(monkeypatch):
    monkeypatch.setenv("JIRA_BASE_URL", "https://x.atlassian.net")
    monkeypatch.setenv("JIRA_PROJECT_KEY", "TDRT")
    # Pin the mode and issue type so a developer's own .env cannot change what these tests see.
    monkeypatch.setenv("JIRA_FIELD_MODE", "custom")
    monkeypatch.setenv("JIRA_ISSUE_TYPE", "Deal Review")
    monkeypatch.setattr(tasks, "_cache", ((("77", FIELDS)), 10**12))


def test_parse_env():
    assert parse_env('JIRA_EMAIL="a@b.c"\n# note\nJIRA_API_TOKEN=secret\n') == {
        "JIRA_EMAIL": "a@b.c",
        "JIRA_API_TOKEN": "secret",
    }


def test_build_custom_fields_matches_options_ignoring_case():
    assert tasks.build_custom_fields(FIELDS, make_task()) == {
        "customfield_1": {"id": "11"},
        "customfield_2": "2026-12-09",
        "customfield_3": "Q-127182",
    }


def test_missing_fields_are_rejected():
    with pytest.raises(JiraError) as info:
        tasks.build_custom_fields({}, make_task())
    assert info.value.status == 422


def test_period_without_a_matching_option_is_rejected():
    task = make_task()
    task.period = "Jan 2031"
    with pytest.raises(JiraError) as info:
        tasks.build_custom_fields(FIELDS, task)
    assert info.value.status == 422


def test_create_task_posts_the_issue_and_returns_its_link(monkeypatch):
    sent = {}

    def request(method, path, params, payload, idempotent=None):
        sent.update(method=method, path=path, payload=payload)
        return {"key": "TDRT-5"}

    monkeypatch.setattr(tasks, "request", request)
    created = tasks.create_task(make_task())
    fields = sent["payload"]["fields"]
    assert (sent["method"], sent["path"]) == ("POST", "/rest/api/2/issue")
    assert fields["project"] == {"key": "TDRT"}
    assert fields["issuetype"] == {"id": "77"}
    assert fields["summary"] == "Fidelity Investments"  # whitespace and newlines collapsed
    assert fields["description"] == "body text"
    assert fields["customfield_3"] == "Q-127182"
    assert (created.key, created.url) == ("TDRT-5", "https://x.atlassian.net/browse/TDRT-5")


def test_error_message_reads_jira_errors():
    raw = b'{"errorMessages": ["bad"], "errors": {"customfield_1": "Option is invalid"}}'
    assert error_message(raw) == "bad; customfield_1: Option is invalid"
    assert error_message(b"not json") == ""


# --- lookup by Quote Number ---


def search_replies(monkeypatch, issues=None, error=None):
    calls = []

    def request(method, path, params, payload, idempotent=None):
        calls.append((method, path, payload, idempotent))
        if error:
            raise error
        return {"issues": issues or []}

    monkeypatch.setattr(lookup, "request", request)
    return calls


def test_lookup_finds_the_issue_by_exact_quote(monkeypatch):
    calls = search_replies(
        monkeypatch,
        [
            {"key": "TDRT-1", "fields": {"summary": "Other", "customfield_3": "Q-127182X"}},
            {"key": "TDRT-2", "fields": {"summary": "Acme", "customfield_3": " Q-127182 "}},
        ],
    )
    found = lookup.find_task_by_quote("Q-127182")
    assert found == {"key": "TDRT-2", "name": "Acme", "url": "https://x.atlassian.net/browse/TDRT-2"}
    method, path, payload, idempotent = calls[0]
    assert (method, path, idempotent) == ("POST", "/rest/api/3/search/jql", True)
    assert 'cf[3] ~ "\\"Q-127182\\""' in payload["jql"]
    assert 'project = "TDRT"' in payload["jql"]


def test_no_matching_issue_is_none(monkeypatch):
    search_replies(monkeypatch, [])
    assert lookup.find_task_by_quote("Q-123456") is None


def test_search_errors_are_raised_not_read_as_no_issue(monkeypatch):
    search_replies(monkeypatch, error=JiraError("Jira request failed: timed out", 502))
    with pytest.raises(JiraError):
        lookup.find_task_by_quote("Q-123456")


def test_quote_with_odd_characters_never_reaches_the_query(monkeypatch):
    calls = search_replies(monkeypatch)
    with pytest.raises(JiraError):
        lookup.find_task_by_quote('Q-1" OR project = X')
    assert calls == []


def test_missing_quote_number_field_is_an_error(monkeypatch):
    monkeypatch.setattr(tasks, "_cache", (("77", {}), 10**12))
    search_replies(monkeypatch)
    with pytest.raises(JiraError) as info:
        lookup.find_task_by_quote("Q-123456")
    assert info.value.status == 422


# --- JIRA_FIELD_MODE=builtin: no custom fields, no Jira admin setup ---


def test_builtin_mode_uses_due_date_labels_and_description(monkeypatch):
    monkeypatch.setenv("JIRA_FIELD_MODE", "builtin")
    sent = {}

    def request(method, path, params, payload, idempotent=None):
        sent.update(payload=payload)
        return {"key": "AAT-9"}

    monkeypatch.setattr(tasks, "request", request)
    tasks.create_task(make_task())
    fields = sent["payload"]["fields"]
    assert fields["duedate"] == "2026-12-09"
    assert fields["labels"] == ["DEC-2026", "Q-127182"]
    assert fields["description"].startswith("body text")
    assert "Quote Number: Q-127182" in fields["description"] and "Period: DEC 2026" in fields["description"]
    assert not any(name.startswith("customfield_") for name in fields)


def test_builtin_mode_lookup_matches_the_quote_label(monkeypatch):
    monkeypatch.setenv("JIRA_FIELD_MODE", "builtin")
    monkeypatch.setattr(tasks, "_cache", (("77", {}), 10**12))  # no custom fields needed
    calls = search_replies(
        monkeypatch,
        [
            {"key": "TDRT-1", "fields": {"summary": "Other", "labels": ["Q-1271820"]}},
            {"key": "TDRT-2", "fields": {"summary": "Acme", "labels": ["DEC-2026", "Q-127182"]}},
        ],
    )
    found = lookup.find_task_by_quote("Q-127182")
    assert found == {"key": "TDRT-2", "name": "Acme", "url": "https://x.atlassian.net/browse/TDRT-2"}
    assert 'labels = "Q-127182"' in calls[0][2]["jql"]


def test_issue_type_name_can_be_changed(monkeypatch):
    monkeypatch.setenv("JIRA_ISSUE_TYPE", "Story")
    from app.integrations.jira.settings import issue_type

    assert issue_type() == "Story"


# --- builtin field mode (no custom fields: Due date, labels, description) ---


def test_builtin_mode_creates_a_plain_issue(monkeypatch):
    monkeypatch.setenv("JIRA_FIELD_MODE", "builtin")
    monkeypatch.setenv("JIRA_ISSUE_TYPE", "Task")
    sent = {}
    monkeypatch.setattr(tasks, "request", lambda method, path, params, payload, idempotent=None: sent.update(payload=payload) or {"key": "AAT-9"})
    created = tasks.create_task(make_task())
    fields = sent["payload"]["fields"]
    assert created.key == "AAT-9"
    assert fields["duedate"] == "2026-12-09"
    assert fields["labels"] == ["DEC-2026", "Q-127182"]
    assert fields["description"].startswith("body text")
    assert "Quote Number: Q-127182" in fields["description"]
    assert not any(key.startswith("customfield_") for key in fields)


def test_builtin_lookup_searches_the_quote_label(monkeypatch):
    monkeypatch.setenv("JIRA_FIELD_MODE", "builtin")
    calls = search_replies(
        monkeypatch,
        [{"key": "AAT-3", "fields": {"summary": "Test AAT", "labels": ["DEC-2026", "Q-123456"]}}],
    )
    found = lookup.find_task_by_quote("Q-123456")
    assert found["key"] == "AAT-3"
    assert 'labels = "Q-123456"' in calls[0][2]["jql"]
    assert lookup.find_task_by_quote("Q-123456") is not None
    search_replies(monkeypatch, [{"key": "AAT-4", "fields": {"summary": "x", "labels": ["Q-123456X"]}}])
    assert lookup.find_task_by_quote("Q-123456") is None  # a similar label is not the same quote

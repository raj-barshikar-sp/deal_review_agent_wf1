import pytest

from app.integrations.asana import AsanaError, lookup

TEXT_FIELD = {"gid": "F", "name": "Quote Number", "resource_subtype": "text"}
ENUM_FIELD = {
    "gid": "F",
    "name": "Quote Number",
    "resource_subtype": "enum",
    "enum_options": [
        {"gid": "opt-1", "name": "Q-111111", "enabled": True},
        {"gid": "opt-2", "name": "Q-222222", "enabled": False},
    ],
}


@pytest.fixture
def asana(monkeypatch):
    """A fake Asana: `routes` maps a path to a reply, an exception, or a function of the params."""
    state = {"field": TEXT_FIELD, "routes": {}, "calls": []}

    def get(path, params):
        state["calls"].append((path, dict(params)))
        if path == "/projects/P":
            return {"data": {"workspace": {"gid": "W"}}}
        if path == "/projects/P/custom_field_settings":
            return {"data": [{"custom_field": {"gid": "X", "name": "Period"}}, {"custom_field": state["field"]}]}
        reply = state["routes"][path]
        if isinstance(reply, Exception):
            raise reply
        return reply(params) if callable(reply) else reply

    monkeypatch.setattr(lookup, "get", get)
    monkeypatch.setattr(lookup, "find_project_gid", lambda: "P")
    monkeypatch.setattr(lookup, "_cache", (None, 0.0))
    return state


def test_text_field_search_finds_the_task(asana):
    task = {"gid": "7", "name": "Acme", "permalink_url": "https://app.asana.com/0/P/7"}
    asana["routes"]["/workspaces/W/tasks/search"] = {"data": [task]}
    assert lookup.find_task_by_quote("Q-123456") == task
    path, params = asana["calls"][-1]
    assert path == "/workspaces/W/tasks/search"
    assert params["projects.any"] == "P"
    assert params["custom_fields.F.value"] == "Q-123456"


def test_no_matching_task_is_none(asana):
    asana["routes"]["/workspaces/W/tasks/search"] = {"data": []}
    assert lookup.find_task_by_quote("Q-123456") is None


def test_project_details_are_cached_between_lookups(asana):
    asana["routes"]["/workspaces/W/tasks/search"] = {"data": []}
    lookup.find_task_by_quote("Q-111111")
    lookup.find_task_by_quote("Q-222222")
    paths = [path for path, _ in asana["calls"]]
    assert paths.count("/projects/P/custom_field_settings") == 1
    assert paths.count("/workspaces/W/tasks/search") == 2


def test_enum_field_searches_by_option_gid_and_skips_search_for_unknown_quotes(asana):
    asana["field"] = ENUM_FIELD
    asana["routes"]["/workspaces/W/tasks/search"] = {"data": [{"gid": "8"}]}
    assert lookup.find_task_by_quote("Q-111111") == {"gid": "8"}
    assert asana["calls"][-1][1]["custom_fields.F.value"] == "opt-1"
    searches = len([c for c in asana["calls"] if c[0].endswith("/search")])
    assert lookup.find_task_by_quote("Q-222222") is None  # disabled option
    assert lookup.find_task_by_quote("Q-999999") is None  # no option at all
    assert len([c for c in asana["calls"] if c[0].endswith("/search")]) == searches


def test_search_not_available_falls_back_to_scanning_the_project(asana):
    asana["routes"]["/workspaces/W/tasks/search"] = AsanaError("needs a paid plan", 402)

    def tasks(params):
        if params.get("offset") == "next":
            return {"data": [{"gid": "2", "custom_fields": [{"gid": "F", "text_value": " Q-123456 "}]}]}
        return {
            "data": [{"gid": "1", "custom_fields": [{"gid": "F", "text_value": "Q-000001"}, {"gid": "Y"}]}],
            "next_page": {"offset": "next"},
        }

    asana["routes"]["/projects/P/tasks"] = tasks
    assert lookup.find_task_by_quote("Q-123456")["gid"] == "2"
    assert lookup.find_task_by_quote("Q-555555") is None


def test_other_search_errors_are_raised_not_read_as_no_task(asana):
    asana["routes"]["/workspaces/W/tasks/search"] = AsanaError("Asana request failed: timed out", 502)
    with pytest.raises(AsanaError):
        lookup.find_task_by_quote("Q-123456")


def test_project_without_a_quote_number_field_is_an_error(asana):
    asana["field"] = {"gid": "F", "name": "Something else", "resource_subtype": "text"}
    with pytest.raises(AsanaError) as info:
        lookup.find_task_by_quote("Q-123456")
    assert info.value.status == 422

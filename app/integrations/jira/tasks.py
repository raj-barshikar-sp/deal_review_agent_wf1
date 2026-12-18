"""Create a Deal Review issue from a purchase acknowledgement."""

import time
from datetime import date
from typing import Protocol

from app.core.log import audit

from .client import get, request
from .errors import JiraError
from .settings import base_url, builtin_fields, issue_type, project_key


class DealTask(Protocol):
    task_name: str
    description: str
    delivery_date: date
    period: str
    quote_number: str


class CreatedTask:
    def __init__(self, key: str, url: str):
        self.key = key
        self.url = url


def create_task(task: DealTask) -> CreatedTask:
    audit("Jira: creating Deal Review issue for quote %s", task.quote_number)
    fields = {
        "project": {"key": project_key()},
        "issuetype": {"id": issue_type_id()},
        "summary": " ".join(task.task_name.split())[:255],
    }
    if builtin_fields():
        fields.update(build_builtin_fields(task))
    else:
        fields["description"] = task.description
        fields.update(build_custom_fields(create_fields(), task))
    issue = request(
        "POST",
        "/rest/api/2/issue",  # v2 takes the description as plain text
        None,
        {"fields": fields},
    )
    key = str(issue["key"])
    audit("Jira: issue %s created in the Deal Review Tracker", key)
    return CreatedTask(key, f"{base_url()}/browse/{key}")


def build_custom_fields(meta: dict[str, dict], task: DealTask) -> dict:
    """Period, Delivery Date and Quote Number, matched by field name (case-insensitive)."""
    values = {
        "delivery date": task.delivery_date.isoformat(),
        "period": task.period,
        "quote number": task.quote_number,
    }
    missing = [name for name in values if name not in meta]
    if missing:
        raise JiraError(f"Jira project {project_key()} is missing fields: {', '.join(missing)}", 422)
    return {meta[name]["fieldId"]: field_value(meta[name], text) for name, text in values.items()}


def period_label(period: str) -> str:
    """'Dec 2026' -> 'DEC-2026' (labels cannot contain spaces)."""
    return "-".join(period.upper().split())


def build_builtin_fields(task: DealTask) -> dict:
    """JIRA_FIELD_MODE=builtin: Delivery Date in Due date, Period and Quote Number as labels, all three in the description."""
    return {
        "description": (
            f"{task.description}\n\n"
            f"Delivery Date: {task.delivery_date.isoformat()}\n"
            f"Period: {task.period.upper()}\n"
            f"Quote Number: {task.quote_number}"
        ),
        "duedate": task.delivery_date.isoformat(),
        "labels": [period_label(task.period), task.quote_number],
    }


def field_value(field: dict, text: str):
    kind = (field.get("schema") or {}).get("type")
    if kind in ("string", "date"):
        return text
    if kind == "option":
        for option in field.get("allowedValues") or []:
            if str(option.get("value", "")).strip().lower() == text.lower():
                return {"id": option["id"]}
        raise JiraError(f"Jira field {field.get('name')} has no option {text!r}", 422)
    raise JiraError(f"Jira field {field.get('name')} has unsupported type {kind}", 422)


_TTL_SECONDS = 600
_cache: tuple[tuple[str, dict[str, dict]] | None, float] = (None, 0.0)


def _load() -> tuple[str, dict[str, dict]]:
    """(Deal Review issue type id, create-screen fields by lower-case name), cached so each request skips two lookups."""
    global _cache
    cached, expires = _cache
    if cached and time.monotonic() < expires:
        return cached
    key = project_key()
    types = get(f"/rest/api/3/issue/createmeta/{key}/issuetypes", {"maxResults": "100"})
    items = types.get("issueTypes") or types.get("values") or []
    wanted = issue_type()
    found = next((t for t in items if str(t.get("name", "")).strip().lower() == wanted.lower()), None)
    if not found:
        raise JiraError(f"Jira project {key} has no {wanted!r} issue type", 404)
    fields: dict[str, dict] = {}
    start = 0
    while not builtin_fields():  # builtin mode writes no custom fields, so there is nothing to look up
        page = get(f"/rest/api/3/issue/createmeta/{key}/issuetypes/{found['id']}", {"startAt": str(start), "maxResults": "100"})
        batch = page.get("fields") or page.get("values") or []
        for field in batch:
            fields[str(field.get("name", "")).strip().lower()] = field
        start += len(batch)
        if not batch or start >= int(page.get("total") or 0):
            break
    _cache = ((str(found["id"]), fields), time.monotonic() + _TTL_SECONDS)
    return _cache[0]


def issue_type_id() -> str:
    return _load()[0]


def create_fields() -> dict[str, dict]:
    return _load()[1]

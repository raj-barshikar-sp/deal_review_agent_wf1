"""Find an existing Deal Review Tracker task by Quote Number. Read-only."""

import time

from .client import get
from .errors import AsanaError
from .settings import PROJECT_NAME
from .tasks import find_project_gid

_TTL_SECONDS = 600
_cache: tuple[tuple[str, str, dict] | None, float] = (None, 0.0)

TASK_FIELDS = "gid,name,permalink_url,completed"
SCAN_FIELDS = TASK_FIELDS + ",custom_fields.gid,custom_fields.text_value,custom_fields.enum_value.gid"
FIELD_FIELDS = ",".join(
    (
        "custom_field.gid",
        "custom_field.name",
        "custom_field.resource_subtype",
        "custom_field.enum_options.gid",
        "custom_field.enum_options.name",
        "custom_field.enum_options.enabled",
    )
)


def _project() -> tuple[str, str, dict]:
    """(project gid, workspace gid, the Quote Number custom field), cached like the project lookup."""
    global _cache
    cached, expires = _cache
    if cached and time.monotonic() < expires:
        return cached
    project = find_project_gid()
    workspace = str(get(f"/projects/{project}", {"opt_fields": "workspace.gid"})["data"]["workspace"]["gid"])
    for setting in get(f"/projects/{project}/custom_field_settings", {"opt_fields": FIELD_FIELDS})["data"]:
        field = setting.get("custom_field") or setting
        if str(field.get("name", "")).strip().lower() == "quote number":
            found = (project, workspace, field)
            _cache = (found, time.monotonic() + _TTL_SECONDS)
            return found
    raise AsanaError(f"{PROJECT_NAME} has no Quote Number custom field", 422)


def _wanted(field: dict, quote: str) -> str | None:
    """The value Asana stores for this quote: the text itself, or the matching enum option's gid."""
    subtype = field.get("resource_subtype")
    if subtype == "text":
        return quote
    if subtype == "enum":
        for option in field.get("enum_options") or []:
            if option.get("enabled") is not False and str(option.get("name", "")).strip().lower() == quote.lower():
                return str(option["gid"])
        return None  # no option for this quote, so no task can carry it
    raise AsanaError(f"Asana field {field.get('name')} has unsupported type {subtype}", 422)


def _has_quote(task: dict, field_gid: str, subtype: str, wanted: str) -> bool:
    for value in task.get("custom_fields") or []:
        if value.get("gid") != field_gid:
            continue
        if subtype == "text":
            return str(value.get("text_value") or "").strip() == wanted
        return (value.get("enum_value") or {}).get("gid") == wanted
    return False


def _scan(project: str, field: dict, wanted: str) -> dict | None:
    """Walk the project's tasks. Slower than search, used only where search is not available."""
    params = {"opt_fields": SCAN_FIELDS, "limit": "100"}
    while True:
        page = get(f"/projects/{project}/tasks", params)
        for task in page["data"]:
            if _has_quote(task, field["gid"], field["resource_subtype"], wanted):
                return task
        offset = (page.get("next_page") or {}).get("offset")
        if not offset:
            return None
        params["offset"] = offset


def find_task_by_quote(quote: str) -> dict | None:
    """The tracker task whose Quote Number is `quote` (completed tasks count), or None.

    Raises AsanaError when Asana cannot be asked, so the caller never mistakes "could not check"
    for "no task".
    """
    project, workspace, field = _project()
    wanted = _wanted(field, quote)
    if wanted is None:
        return None
    try:
        found = get(
            f"/workspaces/{workspace}/tasks/search",
            {
                "projects.any": project,
                f"custom_fields.{field['gid']}.value": wanted,
                "opt_fields": TASK_FIELDS,
                "limit": "100",
            },
        )["data"]
    except AsanaError as exc:
        if exc.status != 402:  # 402: search needs a paid Asana plan
            raise
        return _scan(project, field, wanted)
    return found[0] if found else None

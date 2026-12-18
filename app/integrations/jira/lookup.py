"""Find an existing Deal Review issue by Quote Number. Read-only."""

import re

from .client import request
from .errors import JiraError
from .settings import base_url, builtin_fields, issue_type, project_key
from .tasks import create_fields

SAFE_QUOTE = re.compile(r"^[A-Za-z0-9-]{1,40}$")


def find_task_by_quote(quote: str) -> dict | None:
    """The tracker issue whose Quote Number is `quote` (done issues count), or None.

    Raises JiraError when Jira cannot be asked, so the caller never mistakes "could not check"
    for "no issue".
    """
    if not SAFE_QUOTE.fullmatch(quote):
        raise JiraError(f"Not a valid quote number: {quote!r}", 422)
    if builtin_fields():
        field_id = "labels"  # JIRA_FIELD_MODE=builtin keeps the Quote Number as a label
        jql = f'project = "{project_key()}" AND issuetype = "{issue_type()}" AND labels = "{quote}"'
    else:
        field = create_fields().get("quote number")
        if not field:
            raise JiraError(f"Jira project {project_key()} has no Quote Number field", 422)
        field_id = field["fieldId"]
        number = field_id.removeprefix("customfield_")
        # `~` on a text field is a phrase search, so confirm the exact value below.
        jql = f'project = "{project_key()}" AND issuetype = "{issue_type()}" AND cf[{number}] ~ "\\"{quote}\\""'
    result = request(
        "POST",
        "/rest/api/3/search/jql",
        None,
        {"jql": jql, "fields": ["summary", field_id], "maxResults": 50},
        idempotent=True,  # a search changes nothing, so it is safe to send again
    )
    for issue in result.get("issues") or []:
        value = (issue.get("fields") or {}).get(field_id)
        if field_id == "labels":
            matched = quote in (value or [])
        else:
            matched = str(value or "").strip() == quote
        if matched:
            return {
                "key": issue["key"],
                "name": (issue.get("fields") or {}).get("summary", ""),
                "url": f"{base_url()}/browse/{issue['key']}",
            }
    return None

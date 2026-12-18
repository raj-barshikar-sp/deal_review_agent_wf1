"""Jira constants and settings (Jira Cloud, email + API token)."""

from app.core.env import setting

from .errors import JiraError

ISSUE_TYPE = "Deal Review"
DEFAULT_PROJECT_KEY = "TDRT"


def project_key() -> str:
    return setting("JIRA_PROJECT_KEY") or DEFAULT_PROJECT_KEY


def issue_type() -> str:
    """Issue type name for new issues. Defaults to 'Deal Review'; set JIRA_ISSUE_TYPE for a project without it."""
    return setting("JIRA_ISSUE_TYPE") or ISSUE_TYPE


def builtin_fields() -> bool:
    """True when JIRA_FIELD_MODE=builtin: no custom fields, so the project needs no Jira admin setup.

    Delivery Date goes in Due date, Period and Quote Number become labels, and all three are repeated
    in the description.
    """
    return setting("JIRA_FIELD_MODE").strip().lower() == "builtin"


def base_url() -> str:
    url = setting("JIRA_BASE_URL").rstrip("/")
    if not url:
        raise JiraError("Set JIRA_BASE_URL (for example https://yourco.atlassian.net) in .env", 500)
    return url


def credentials() -> tuple[str, str]:
    email, token = setting("JIRA_EMAIL"), setting("JIRA_API_TOKEN")
    if not email or not token:
        raise JiraError("Set JIRA_EMAIL and JIRA_API_TOKEN in .env", 500)
    return email, token

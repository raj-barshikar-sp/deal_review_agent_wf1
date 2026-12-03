"""Read incoming mail from the shared mailbox (Microsoft Graph)."""

from .graph import MailboxError, configured, inbox_messages_since

__all__ = ["MailboxError", "configured", "inbox_messages_since"]

"""Poll the shared mailbox and forward purchase acknowledgements to the running server.

    python -m app.poller          # poll every MAILBOX_POLL_SECONDS (default 60) until stopped
    python -m app.poller --once   # one pass, for cron or a scheduler

Runs next to the server, not inside it. Needs the MAILBOX_* settings (see .env.example).
"""

import sys
import time

from app.core.env import load_env, setting
from app.core.log import audit, clean, configure, logger
from app.integrations import mailbox
from app.services.mailbox import poll_once, target_url

MIN_INTERVAL_SECONDS = 10


def main(argv: list[str]) -> int:
    configure()
    load_env()
    if not mailbox.configured():
        print("Set MAILBOX_TENANT_ID, MAILBOX_CLIENT_ID, MAILBOX_CLIENT_SECRET and MAILBOX_ADDRESS in .env", file=sys.stderr)
        return 2
    once = "--once" in argv
    interval = max(MIN_INTERVAL_SECONDS, int(setting("MAILBOX_POLL_SECONDS") or 60))
    audit("Mailbox poller started: sending purchase acknowledgements to %s", target_url())
    while True:
        try:
            poll_once()
        except mailbox.MailboxError as exc:
            logger.error("Mailbox poll failed: %s", clean(exc))
            if once:
                return 1
        if once:
            return 0
        time.sleep(interval)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(0)

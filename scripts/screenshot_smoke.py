"""Run the screenshot login and capture against the org in .env.

Usage: SCREENSHOT_TEST_QUOTE=Q-127182 python -m scripts.screenshot_smoke
"""

import os
import sys

from app.integrations.salesforce.screenshot import capture
from app.integrations.salesforce.screenshot.report import report_page_url
from app.integrations.salesforce.screenshot.session import web_token

QUOTE = os.environ.get("SCREENSHOT_TEST_QUOTE", "Q-100231")


def main():
    token, instance = web_token()
    kind = "jwt" if token.startswith("ey") else "opaque"
    print(f"token minted host={instance} type={kind}", flush=True)
    page, is_report = report_page_url(QUOTE, instance, token)
    print(f"report is_report={is_report} url={page.split('?')[0]}", flush=True)
    shot = capture(QUOTE)
    data = shot["png"]  # in memory only: nothing is saved
    if not data.startswith(b"\x89PNG"):
        raise RuntimeError("screenshot is not a PNG")
    if len(data) < 10000:
        raise RuntimeError(f"screenshot looks empty ({len(data)} bytes)")
    print(
        f"ok {len(data)} bytes taken_at={shot['taken_at']} page={shot['page_url']}",
        flush=True,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("FAIL " + str(exc), file=sys.stderr)
        raise SystemExit(1)

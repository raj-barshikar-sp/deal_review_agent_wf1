"""Render the front end in headless Chrome with stubbed API replies and save screenshots.

Usage: python -m scripts.ui_preview [out_dir]
Shows the quote-lines pane before the call, mid-flight (animation), and after the reply.
"""

import base64
import io
import json
import sys
import tempfile
import time
from pathlib import Path

from PIL import Image

from app.config import STATIC_DIR
from app.integrations.salesforce.screenshot.browser import start_chrome

def _png_base64() -> str:
    out = io.BytesIO()
    Image.new("RGB", (1200, 240), (235, 240, 250)).save(out, "PNG")
    return base64.b64encode(out.getvalue()).decode()


QUOTE_REPLY = {
    "quote_number": "Q-127182", "record_count": 5, "records": [{"Name": "QL-1"}] * 5,
    "screenshot_taken_at": "2026-11-24 19:13:41 +0530", "screenshot_png_base64": _png_base64(),
    "drs": {"status": "updated", "file": "DRS - 11.24.2026 - Fidelity Investments (03.2026).xlsx", "url": "https://sailpoint.sharepoint.com/drs"},
}
QUOTE_FAILED = {"detail": {"error": "Screenshot failed (ref abc)", "quote_number": "Q-127182", "record_count": 5, "records": [{"Name": "QL-1"}] * 5}}


def stub(reply, ok=True, delay_ms=6000):
    return (
        "window.fetch = () => new Promise((resolve) => setTimeout(() => resolve({ ok: %s, json: async () => (%s) }), %d));"
        % (str(ok).lower(), json.dumps(reply), delay_ms)
    )


def main(out):
    out.mkdir(parents=True, exist_ok=True)
    profile = tempfile.mkdtemp(prefix="dra-ui-")
    driver = start_chrome(profile)
    try:
        driver.set_window_size(1400, 800)
        for name, button, reply, ok in (
            ("quote", "quote-button", QUOTE_REPLY, True),
            ("quote-failed", "quote-button", QUOTE_FAILED, False),
        ):
            driver.get((STATIC_DIR / "index.html").as_uri())
            driver.execute_script(stub(reply, ok))
            driver.save_screenshot(str(out / f"{name}-1-before.png"))
            driver.execute_script(f"document.getElementById('{button}').click()")
            time.sleep(3.2)
            driver.save_screenshot(str(out / f"{name}-2-running.png"))
            time.sleep(6.5)
            driver.save_screenshot(str(out / f"{name}-3-done.png"))
        print("saved to", out)
    finally:
        driver.quit()


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/ui-preview"))

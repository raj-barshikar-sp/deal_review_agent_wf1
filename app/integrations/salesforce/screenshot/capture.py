"""Capture the stamped Quote Lines screenshot for one quote. The PNG is returned, never saved."""

import shutil
import tempfile
import time
import urllib.parse
from datetime import datetime

from selenium.webdriver.support.ui import WebDriverWait

from app.core.log import audit, clean, logger

from .browser import start_chrome, wait_for_report
from .imaging import stamp
from .report import report_page_url
from .session import frontdoor_url, lightning_origin, web_token


def _log_shot(taken_at, quote, page_url, rows):
    audit("Screenshot captured: %s", clean(f"{taken_at} {quote} {page_url} rows={rows}", 600))


def _redact(message, token):
    if not token:
        return message
    return message.replace(token, "[token]").replace(urllib.parse.quote(token, safe=""), "[token]")


def _proof_url(current, requested):
    """URL a reviewer can open. Never the frontdoor link, which carries the session."""
    parts = urllib.parse.urlsplit(current or "")
    query = [
        (key, value)
        for key, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() != "sid"
    ]
    cleaned = urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(query), "")
    )
    if "/lightning/r/Report/" in cleaned:
        return cleaned
    return requested or cleaned


def capture(quote):
    """Open the quote's report through frontdoor. Returns {"png": stamped PNG bytes, "taken_at", "page_url"}."""
    audit("Screenshot: started for quote %s", quote)
    token, instance = web_token()
    page_url, is_report = report_page_url(quote, instance, token)
    profile = tempfile.mkdtemp(prefix="dra-chrome-")
    driver = None
    try:
        driver = start_chrome(profile)
        driver.set_page_load_timeout(60)
        if is_report:
            driver.set_window_size(2500, 2800)
        audit("Navigate: logging in via frontdoor on %s, then opening %s", lightning_origin(instance), page_url)
        driver.get(frontdoor_url(instance, token, page_url))
        if is_report:
            rows = wait_for_report(driver)
        else:
            WebDriverWait(driver, 45).until(
                lambda browser: browser.execute_script("return document.readyState") == "complete"
            )
            time.sleep(3)
            rows = 0
        audit("Capture: taking screenshot of the rendered report")
        taken_at = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
        png = driver.get_screenshot_as_png()
        landed = _proof_url(driver.current_url, page_url)
    except Exception as exc:
        # The failed page is deliberately not saved as an image: it shows company data.
        audit("Screenshot: failed for quote %s", quote, level="error")
        # Full detail stays in the server log; callers get a short message.
        logger.error("screenshot failed: %s", clean(_redact(str(exc), token), 2000))
        raise RuntimeError("Screenshot capture failed") from exc
    finally:
        try:
            if driver is not None:
                driver.quit()
        finally:
            shutil.rmtree(profile, ignore_errors=True)
    stamped = stamp(png, taken_at, landed)
    audit("Screenshot: stamped with capture time and source URL %s", landed)
    _log_shot(taken_at, quote, landed, rows)
    return {
        "png": stamped,
        "taken_at": taken_at,
        "page_url": landed,
    }

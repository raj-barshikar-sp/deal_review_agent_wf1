"""Chrome's sandbox flag: unchanged by default, switchable by CHROME_SANDBOX."""

import pytest

from app.integrations.salesforce.screenshot.browser import chrome_options


def test_sandbox_stays_off_by_default(monkeypatch):
    monkeypatch.delenv("CHROME_SANDBOX", raising=False)
    assert "--no-sandbox" in chrome_options("/tmp/profile").arguments


@pytest.mark.parametrize("value", ["on", "ON", "1", "true", "yes", " on "])
def test_sandbox_can_be_switched_on(monkeypatch, value):
    monkeypatch.setenv("CHROME_SANDBOX", value)
    assert "--no-sandbox" not in chrome_options("/tmp/profile").arguments


@pytest.mark.parametrize("value", ["off", "0", "false", ""])
def test_any_other_value_keeps_sandbox_off(monkeypatch, value):
    monkeypatch.setenv("CHROME_SANDBOX", value)
    assert "--no-sandbox" in chrome_options("/tmp/profile").arguments


def test_other_flags_are_untouched(monkeypatch):
    monkeypatch.setenv("CHROME_SANDBOX", "on")
    args = chrome_options("/tmp/profile").arguments
    for flag in ("--headless=new", "--disable-dev-shm-usage", "--disable-gpu", "--window-size=1600,1200"):
        assert flag in args

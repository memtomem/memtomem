"""Home's setup callout for an install where ``mm init`` has not run.

``GET /api/bootstrap`` reports ``stage: "unconfigured"`` until
``~/.memtomem/config.json`` exists, and every adding/indexing route answers
409 until then. Home shows a callout with the command, a copy button and a
"Check again" button that re-reads the bootstrap snapshot, so a user who runs
``mm init`` in a terminal does not have to reload the page.
"""

from __future__ import annotations

import json

import pytest

from .conftest import install_default_stubs

pytestmark = pytest.mark.browser


def _json(route, payload) -> None:
    route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))


def _boot(page, mm_web_url: str, stage: str) -> dict[str, str]:
    """Serve ``state["stage"]`` from ``/api/bootstrap``; tests flip it later."""
    state = {"stage": stage}
    install_default_stubs(page)
    page.route(
        "**/api/bootstrap",
        lambda r: _json(
            r, {"stage": state["stage"], "configured": state["stage"] != "unconfigured"}
        ),
    )
    page.goto(mm_web_url)
    page.evaluate("() => activateTab('home')")
    page.wait_for_function("() => typeof STATE !== 'undefined' && !!STATE.bootstrap")
    return state


def test_callout_shows_only_when_unconfigured(page, mm_web_url: str) -> None:
    _boot(page, mm_web_url, "unconfigured")
    callout = page.locator("#home-setup-callout")
    assert callout.is_visible()
    assert page.text_content("#home-setup-command") == "mm init"
    assert page.get_by_role("region", name="Finish setting up memtomem").count() == 1


def test_callout_hidden_when_configured(page, mm_web_url: str) -> None:
    _boot(page, mm_web_url, "needs_source")
    assert page.locator("#home-setup-callout").is_hidden()


def test_check_again_hides_callout_once_configured(page, mm_web_url: str) -> None:
    state = _boot(page, mm_web_url, "unconfigured")
    assert page.locator("#home-setup-callout").is_visible()
    state["stage"] = "needs_source"  # the user ran ``mm init`` in a terminal
    page.click("#home-setup-recheck")
    page.wait_for_selector("#home-setup-callout", state="hidden", timeout=5_000)


def test_check_again_keeps_callout_while_unconfigured(page, mm_web_url: str) -> None:
    _boot(page, mm_web_url, "unconfigured")
    page.click("#home-setup-recheck")
    page.wait_for_selector("#toast-container .toast", timeout=5_000)
    assert page.locator("#home-setup-callout").is_visible()
    assert "mm init" in (page.text_content("#toast-container") or "")


def test_header_says_keyword_search_for_provider_none(page, mm_web_url: str) -> None:
    install_default_stubs(page)
    config = {"embedding": {"provider": "none", "model": ""}, "storage": {"backend": "sqlite"}}
    page.route("**/api/config", lambda r: _json(r, config))
    page.goto(mm_web_url)
    page.wait_for_function("() => !!document.getElementById('header-sys-info').textContent")
    text = page.text_content("#header-sys-info") or ""
    assert text.startswith("Keyword search")
    assert "unknown" not in text and "none" not in text

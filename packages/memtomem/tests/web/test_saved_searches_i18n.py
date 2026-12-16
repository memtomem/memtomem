"""Browser tests for saved-searches bar, select, and Save prompt i18n (#3226).

Expected values are literal Korean/English strings: ``t()`` falls back to
English and then to the raw key, so comparing the DOM with ``t(...)`` would
pass even when a translation is missing.
"""

from __future__ import annotations

import json

import pytest
from playwright.sync_api import Page, expect

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser


def test_saved_searches_bar_and_select_translated_and_switch_live(
    page: Page, mm_web_url: str
) -> None:
    saved = json.dumps([{"name": "x", "query": "x"}])
    page.add_init_script(f"localStorage.setItem('m2m-saved-queries', {json.dumps(saved)});")
    install_default_stubs(page)
    goto_after_i18n_init(page, mm_web_url, lang="ko", probe_key="search.saved_bar_label")

    bar = page.locator("#saved-searches-bar")
    expect(bar).to_be_visible()
    expect(bar.locator(".saved-bar-label")).to_have_text("저장됨:")

    chip_remove = bar.locator(".saved-chip-remove")
    expect(chip_remove).to_have_attribute("title", "제거")
    expect(chip_remove).to_have_attribute("aria-label", "제거")

    first_option = page.locator("#saved-queries-select option").first
    expect(first_option).to_have_text("— 저장 목록 —")

    page.evaluate("() => I18N.setLang('en')")

    expect(bar.locator(".saved-bar-label")).to_have_text("Saved:")
    expect(chip_remove).to_have_attribute("title", "Remove")
    expect(chip_remove).to_have_attribute("aria-label", "Remove")
    expect(first_option).to_have_text("— Load saved —")

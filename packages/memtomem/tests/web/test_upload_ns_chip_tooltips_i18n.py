"""Browser tests for two ✕ tooltips: upload list and Sources namespace chip (#3417).

Expected values are literal Korean strings: ``t()`` falls back to English and
then to the raw key, so comparing the DOM with ``t(...)`` would pass with the
translation missing.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser


def test_upload_file_remove_button_is_translated(page: Page, mm_web_url: str) -> None:
    install_default_stubs(page)
    goto_after_i18n_init(page, mm_web_url, lang="ko", probe_key="search.history_remove_title")
    page.evaluate("() => activateTab('index')")
    page.locator("#index-mode-upload").click()
    page.locator("#upload-input").set_input_files(
        files=[{"name": "a.md", "mimeType": "text/markdown", "buffer": b"# a\n"}]
    )

    button = page.locator("#upload-file-list .upload-file-remove")
    expect(button).to_be_visible()
    expect(button).to_have_attribute("title", "제거")
    expect(button).to_have_attribute("aria-label", "제거")


def test_sources_namespace_chip_clear_button_is_translated(page: Page, mm_web_url: str) -> None:
    install_default_stubs(page)
    goto_after_i18n_init(page, mm_web_url, lang="ko", probe_key="sources.ns_filter_clear")
    page.evaluate(
        "() => { activateTab('sources'); STATE.sourcesNsFilter = 'work'; _renderSourcesNsChip(); }"
    )

    button = page.locator("#sources-ns-chip .sources-ns-chip-clear")
    expect(button).to_be_visible()
    expect(button).to_have_attribute("title", "필터 해제")
    expect(button).to_have_attribute("aria-label", "필터 해제")

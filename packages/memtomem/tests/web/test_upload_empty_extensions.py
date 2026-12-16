"""Browser test for the Upload panel when no file extensions are allowed (#4108).

Expected values are literal strings: ``t()`` falls back to English and then to
the raw key, so comparing the DOM with ``t(...)`` would pass with the
translation missing.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser

MESSAGE_KO = "허용된 파일 확장자가 없어 업로드할 수 없습니다. 설정에서 확장자를 추가하세요."
MESSAGE_EN = "Uploads are off because no file extensions are allowed. Add some in Settings."


def test_empty_extensions_from_the_config_turn_uploads_off(page: Page, mm_web_url: str) -> None:
    install_default_stubs(page)
    page.route(
        "**/api/config", lambda r: r.fulfill(json={"indexing": {"supported_extensions": []}})
    )
    goto_after_i18n_init(page, mm_web_url, lang="ko", probe_key="index.upload_no_extensions")
    page.evaluate("() => activateTab('index')")
    page.locator("#index-mode-upload").click()

    expect(page.locator("#upload-input")).to_be_disabled()
    hint = page.locator("#upload-drop-ext")
    expect(hint).to_have_text(MESSAGE_KO)
    # Forced: Playwright waits for the disabled input behind the label.
    page.locator(".upload-browse-link").click(force=True)
    expect(page.locator(".toast")).to_contain_text(MESSAGE_KO)

    page.evaluate("() => I18N.setLang('en')")
    expect(hint).to_have_text(MESSAGE_EN)

    page.evaluate("() => _syncUploadExtensions(['.md'])")
    expect(page.locator("#upload-input")).to_be_enabled()
    expect(hint).to_have_text(".md")

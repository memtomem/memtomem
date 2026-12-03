"""Browser coverage for Korean search-result and source-preview strings (#3416)."""

from __future__ import annotations

import json

import pytest
from playwright.sync_api import expect

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser


def _result() -> tuple[dict, dict]:
    chunk = {
        "id": "c1",
        "content": "hello",
        "source_file": "/tmp/notes/a.md",
        "start_line": 1,
        "end_line": 2,
        "tags": ["alpha"],
        "namespace": "default",
        "chunk_type": "markdown_section",
        "heading_hierarchy": [],
    }
    result = {
        "chunk": chunk,
        "rank": 1,
        "score": 0.5,
        "source": "bm25",
        "context": {
            "window_before": [{"content": "before", "start_line": 1, "end_line": 1}],
            "window_after": [],
        },
    }
    stats = {
        "bm25_error": "boom",
        "bm25_candidates": 1,
        "dense_candidates": 1,
        "fused_total": 1,
        "final_total": 1,
    }
    return result, stats


def test_search_result_strings_are_translated_and_update_with_language(
    page, mm_web_url: str
) -> None:
    install_default_stubs(page)
    goto_after_i18n_init(page, mm_web_url, lang="ko", probe_key="search.view_source_title")
    result, stats = _result()
    page.evaluate(
        "([r, s]) => { activateTab('search'); renderResults([r], s); }",
        [result, stats],
    )

    filename = page.locator("#results-list .result-filename")
    expect(filename).to_be_visible()
    expect(filename).to_have_attribute("title", "전체 소스 파일 보기")

    toggle = page.locator("#results-list .context-toggle-btn")
    expect(toggle).to_have_text("컨텍스트 (1+0)")
    toggle.click()
    expect(toggle).to_have_text("컨텍스트 숨기기")
    toggle.click()
    expect(toggle).to_have_text("컨텍스트 (1+0)")

    expect(page.locator("#results-list .result-tag-label")).to_have_attribute(
        "title", '"alpha" 태그로 필터링'
    )

    page.locator("#results-list .results-debug-details > summary").click()
    warning = page.locator("#results-list .retrieval-warning")
    expect(warning).to_be_visible()
    expect(warning).to_have_text("키워드 검색 저하")
    expect(warning).to_have_attribute("aria-label", "키워드 검색 성능 저하: boom")

    detail_file = page.locator("#d-file")
    expect(detail_file).to_have_attribute("title", "전체 소스 파일 보기")
    page.evaluate("() => I18N.setLang('en')")
    expect(detail_file).to_have_attribute("title", "View full source file")


def test_source_preview_loading_and_loaded_status_are_translated(page, mm_web_url: str) -> None:
    install_default_stubs(page)
    goto_after_i18n_init(page, mm_web_url, lang="ko", probe_key="search.view_source_title")

    page.route("**/api/sources/content?*", lambda route: None)
    page.evaluate("() => { openSourcePreview('/tmp/notes/a.md', 1, 2); }")
    info = page.locator("#source-preview-info")
    expect(info).to_be_visible()
    expect(info).to_have_text("로딩 중...")


def test_source_preview_loaded_status_uses_korean_line_and_size_format(
    page, mm_web_url: str
) -> None:
    install_default_stubs(page)
    goto_after_i18n_init(page, mm_web_url, lang="ko", probe_key="search.view_source_title")
    page.route(
        "**/api/sources/content?*",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"content": "a\nb", "size": 4}),
        ),
    )

    page.evaluate("() => { openSourcePreview('/tmp/notes/a.md', 1, 2); }")
    info = page.locator("#source-preview-info")
    expect(info).to_be_visible()
    expect(info).to_have_text("2줄 · 4 B")

"""Browser tests: Sources Document view and chunk editor translations (#3415)."""

from __future__ import annotations

import json

import pytest
from playwright.sync_api import Route, expect

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser

_CHUNK = {
    "id": "c1",
    "content": "hello",
    "source_file": "/tmp/notes/a.md",
    "start_line": 1,
    "end_line": 2,
    "tags": [],
    "namespace": "default",
    "chunk_type": "markdown_section",
    "heading_hierarchy": [],
}


def _install_sources_routes(page) -> None:
    install_default_stubs(page)
    page.route(
        "**/api/chunks?*",
        lambda r: r.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"chunks": [_CHUNK], "total": 1}),
        ),
    )
    page.route(
        "**/api/chunks/c1/source",
        lambda r: r.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {
                    "text": "hello",
                    "start_line": 1,
                    "end_line": 2,
                    "base_hash": "h1",
                }
            ),
        ),
    )


def test_sources_document_view_and_chunk_editor_i18n(page, mm_web_url: str) -> None:
    _install_sources_routes(page)
    goto_after_i18n_init(page, mm_web_url, lang="ko", probe_key="chunks.doc_copy_all")

    page.evaluate("() => { activateTab('sources'); return browseSource('/tmp/notes/a.md'); }")

    # Chunks view inline editor opens with Korean Save / Cancel labels.
    page.locator("#chunks-browser .card-edit-btn").click()
    edit_area = page.locator("#chunks-browser .chunk-card-edit-area")
    expect(edit_area).to_be_visible()
    save_btn = edit_area.locator(".btn-primary")
    cancel_btn = edit_area.locator(".btn-ghost")
    expect(save_btn).to_have_text("저장")
    assert save_btn.get_attribute("data-i18n") is None
    expect(cancel_btn).to_have_text("취소")

    # Document view renders Korean Copy All / Edit labels.
    view_btns = page.locator("#chunks-browser .view-mode-btn")
    view_btns.nth(1).click()
    copy_all_btn = page.locator(".document-view .document-copy-btn")
    doc_edit_btn = page.locator(".document-view .doc-chunk-edit-btn").first
    expect(copy_all_btn).to_be_visible()
    expect(copy_all_btn).to_have_text("전체 복사")
    expect(doc_edit_btn).to_have_text("편집")

    # Switching to English updates Copy All, Edit, and Cancel in place.
    page.evaluate("() => I18N.setLang('en')")
    expect(copy_all_btn).to_have_text("Copy All")
    expect(doc_edit_btn).to_have_text("Edit")

    view_btns.nth(0).click()
    expect(edit_area).to_be_visible()
    expect(cancel_btn).to_have_text("Cancel")


def test_chunk_editor_saving_label_survives_lang_switch_and_restores(page, mm_web_url: str) -> None:
    _install_sources_routes(page)
    page.route("**/api/session", lambda r: r.fulfill(json={"csrf": "test-token"}))
    held_patch: list[Route] = []

    def _patch(route: Route) -> None:
        if route.request.method != "PATCH":
            route.fallback()
            return
        held_patch.append(route)

    page.route("**/api/chunks/c1", _patch)
    goto_after_i18n_init(page, mm_web_url, lang="ko", probe_key="chunks.edit_saving")

    page.evaluate("() => { activateTab('sources'); return browseSource('/tmp/notes/a.md'); }")
    page.locator("#chunks-browser .card-edit-btn").click()

    edit_area = page.locator("#chunks-browser .chunk-card-edit-area")
    textarea = edit_area.locator("textarea")
    expect(textarea).to_have_value("hello")
    textarea.fill("hello updated")

    save_btn = edit_area.locator(".btn-primary")
    with page.expect_request(lambda req: req.method == "PATCH" and "/api/chunks/c1" in req.url):
        save_btn.click()

    expect(save_btn).to_have_text("저장 중…")

    # Language switch mid-save must not clobber the busy label.
    page.evaluate("() => I18N.setLang('en')")
    expect(save_btn).to_have_text("저장 중…")

    # Failure restores the Save button using the current locale.
    assert len(held_patch) == 1
    held_patch[0].fulfill(
        status=500,
        content_type="application/json",
        body=json.dumps({"detail": "boom"}),
    )
    expect(save_btn).to_be_enabled()
    expect(save_btn).to_have_text("Save")

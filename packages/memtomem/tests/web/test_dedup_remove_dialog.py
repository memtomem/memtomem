"""Choosing between an index merge and checked removal in Maintenance (#3426)."""

from __future__ import annotations

import pytest
from playwright.sync_api import expect

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser


def _open_pair(page, url, lang="en"):
    install_default_stubs(page)
    goto_after_i18n_init(page, url, probe_key="confirm.dupe_from_file", lang=lang)
    page.evaluate("() => { activateTab('settings'); switchSettingsSection('dedup'); }")

    def chunk(cid):
        return dict(id=cid, content="note", source_file=f"/{cid}.md", start_line=1, end_line=3)

    pair = {"chunk_a": chunk("a"), "chunk_b": chunk("b"), "score": 1, "exact": True}
    page.route("**/api/dedup/candidates?*", lambda r: r.fulfill(json={"candidates": [pair]}))
    page.locator("#dedup-scan-btn").click()


def test_removal_is_opt_in_and_refusal_does_not_merge(page, mm_web_url):
    _open_pair(page, mm_web_url)
    calls = []

    def refuse(route):
        calls.append(route.request.post_data_json)
        route.fulfill(status=409, json={"detail": "The kept file changed."})

    def merge(route):
        calls.append(route.request.post_data_json)
        route.fulfill(json={"deleted": 1})

    page.route("**/api/dedup/remove", refuse)
    page.route("**/api/dedup/merge", merge)
    keep = page.locator(".keep-a-btn")
    keep.click()
    option = page.locator("#confirm-extra-checkbox")
    expect(option).not_to_be_checked()
    expect(page.locator("#confirm-extra-label")).to_contain_text("lines 1–3 from /b.md")
    option.check()
    page.locator("#confirm-ok-btn").click()
    expect(page.get_by_text("The kept file changed.", exact=False)).to_be_visible()
    expect(keep).to_be_enabled()
    assert calls == [{"keep_id": "a", "remove_id": "b"}]

    keep.click()
    expect(option).not_to_be_checked()
    page.locator("#confirm-ok-btn").click()
    expect(page.locator(".dedup-row-resolved")).to_be_visible()
    assert calls[1:] == [{"keep_id": "a", "delete_ids": ["b"]}]


def test_keep_b_confirms_shared_file_separately(page, mm_web_url):
    _open_pair(page, mm_web_url, lang="ko")
    calls = []

    def remove(route):
        body = route.request.post_data_json
        calls.append(body)
        if body.get("confirm_project_shared"):
            route.fulfill(json={"deleted": 1})
        else:
            route.fulfill(status=403, json={"detail": {"detail": "blocked_project_shared"}})

    page.route("**/api/dedup/remove", remove)
    for action in ("cancel", "ok"):
        page.locator(".keep-b-btn").click()
        expect(page.locator("#confirm-extra-label")).to_contain_text("/a.md의 1~3행")
        page.locator("#confirm-extra-checkbox").check()
        page.locator("#confirm-ok-btn").click()
        expect(page.locator("#confirm-message")).to_contain_text("project_shared")
        page.locator(f"#confirm-{action}-btn").click()
    expect(page.locator(".dedup-row-resolved")).to_be_visible()
    pair = {"keep_id": "b", "remove_id": "a"}
    assert calls == [pair, pair, {**pair, "confirm_project_shared": True}]

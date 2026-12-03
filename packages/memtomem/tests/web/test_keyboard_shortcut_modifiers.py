"""The Web UI's bare-letter shortcuts respect browser modifiers (#3838)."""

from __future__ import annotations

import pytest
from playwright.sync_api import Locator, Page, expect

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser

NOTE = "Copy **just these words** from this note."
MODIFIERS = ("ctrlKey", "metaKey", "altKey")


@pytest.fixture
def open_note(page: Page, mm_web_url: str) -> Page:
    install_default_stubs(page)
    result = {
        "chunk": {
            "id": "a1b2c3d4-0000-4000-8000-00000000000a",
            "source_file": "/notes/shortcuts.md",
            "content": NOTE,
            "chunk_type": "markdown_section",
            "start_line": 1,
            "end_line": 1,
            "heading_hierarchy": [],
            "tags": [],
            "namespace": "default",
        },
        "score": 0.5,
        "rank": 1,
        "source": "bm25",
    }
    page.route("**/api/search?**", lambda route: route.fulfill(json={"results": [result]}))
    goto_after_i18n_init(page, mm_web_url)
    page.locator("#search-input").fill("shortcuts")
    expect(page.locator("#d-code-view strong")).to_have_text("just these words")
    return page


def test_native_copy_and_bare_detail_shortcuts(open_note: Page) -> None:
    page = open_note
    selection = page.locator("#d-code-view strong")
    selection.click()
    selection.evaluate("""element => {
        const range = document.createRange();
        range.selectNodeContents(element);
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
    }""")
    page.evaluate("""() => {
        window.nativeCopies = [];
        window.appCopies = [];
        window.pinClicks = 0;
        document.addEventListener('copy', event => {
            // Observe the browser's copy action without writing to the OS clipboard.
            window.nativeCopies.push(window.getSelection().toString());
            event.preventDefault();
        });
        navigator.clipboard.writeText = async text => { window.appCopies.push(text); };
        document.getElementById('d-pin-btn').addEventListener('click', () => window.pinClicks++);
    }""")

    page.keyboard.press("ControlOrMeta+c")
    page.wait_for_function("window.nativeCopies.length || window.appCopies.length")
    assert page.evaluate("window.nativeCopies") == ["just these words"]
    assert page.evaluate("window.appCopies") == []

    page.keyboard.press("c")
    page.wait_for_function("window.appCopies.length === 1")
    assert page.evaluate("window.appCopies") == [NOTE]
    page.keyboard.press("p")
    assert page.evaluate("window.pinClicks") == 1


def _dispatch_modified_key(target: Locator, key: str, modifier: str) -> bool:
    return target.evaluate(
        """(element, {key, modifier}) => element.dispatchEvent(new KeyboardEvent('keydown', {
            key, [modifier]: true, bubbles: true, cancelable: true,
        }))""",
        {"key": key, "modifier": modifier},
    )


@pytest.mark.parametrize(
    ("key", "modifier"),
    [(key, modifier) for key in ("c", "p", "h", "j", "/", "?") for modifier in MODIFIERS]
    + [("k", "altKey")],  # Ctrl/Cmd+K opens the command palette.
)
def test_bare_shortcuts_do_not_cancel_modified_keys(
    open_note: Page, key: str, modifier: str
) -> None:
    assert _dispatch_modified_key(open_note.locator("#d-code-view"), key, modifier)


@pytest.mark.parametrize("modifier", MODIFIERS)
def test_modified_question_mark_leaves_shortcuts_modal_open(open_note: Page, modifier: str) -> None:
    page = open_note
    modal = page.locator("#shortcuts-modal")
    page.evaluate("void window.openShortcutsModal()")
    expect(modal).to_be_visible()

    assert _dispatch_modified_key(modal.locator("#shortcuts-close-btn"), "?", modifier)
    expect(modal).to_be_visible()

    page.keyboard.press("?")
    expect(modal).to_be_hidden()

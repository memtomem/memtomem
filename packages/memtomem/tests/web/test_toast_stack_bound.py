"""Browser tests: the toast stack stays inside the viewport (#3801).

``#toast-container`` is a fixed, bottom-anchored column. Before #3801 it had no
height bound, so a burst of toasts on a short window (bulk delete emits a count,
held-reindex warnings and refusal reasons at once) grew the column upward past
the top of the viewport, and the oldest toasts expired before anyone could reach
them. The container is now bounded to the viewport and scrolls; ``showToast``
follows the newest toast only while the reader is at the bottom and has no
focus inside the stack.

Timers: ``page.clock`` is installed before navigation and paused once the app
has booted, so the 3 s / 5 s expiry timers of ``showToast`` cannot remove a
toast while a case is measuring it. CSS animations are not driven by that
clock; each geometry read waits until the toasts' animations have finished.
"""

from __future__ import annotations

import pytest

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser

_FILLER = (
    " — the bulk delete could not remove this source because it is held by a "
    "running reindex; retry once the reindex has finished."
)

# Page-side helpers. ``visible(el)`` is the reachability predicate the issue
# asks for: the element's rect lies inside the viewport AND inside the
# container's scrollport (its padding box), so a row hidden by the container's
# own overflow does not count as visible just because it is on screen.
_HELPERS = """
() => {
  const c = document.getElementById('toast-container');
  window.__toast = {
    c,
    rows: () => Array.from(c.querySelectorAll('.toast:not(.toast-out)')),
    settled: () => Array.from(c.querySelectorAll('.toast'))
      .every((el) => el.getAnimations().every((a) => a.playState === 'finished')),
    scrollport: () => {
      const r = c.getBoundingClientRect();
      const left = r.left + c.clientLeft;
      const top = r.top + c.clientTop;
      return { left, top, right: left + c.clientWidth, bottom: top + c.clientHeight };
    },
    visible: (el) => {
      const r = el.getBoundingClientRect();
      const p = window.__toast.scrollport();
      const eps = 0.5;
      return r.top >= Math.max(0, p.top) - eps
        && r.bottom <= Math.min(innerHeight, p.bottom) + eps
        && r.left >= Math.max(0, p.left) - eps
        && r.right <= Math.min(innerWidth, p.right) + eps;
    },
    atBottom: () => c.scrollHeight - c.scrollTop - c.clientHeight <= 1,
  };
  c.replaceChildren();
}
"""


def _boot(page, mm_web_url: str, width: int, height: int, lang: str = "en") -> None:
    page.set_viewport_size({"width": width, "height": height})
    install_default_stubs(page)
    page.clock.install()
    goto_after_i18n_init(page, mm_web_url, lang=lang)
    # The installed clock keeps running between these two calls, and
    # ``pause_at`` refuses a time already passed — give it a second of headroom.
    # No toast exists yet, so the jump fires none of their expiry timers. The
    # Python binding reads a number as Unix *seconds*; ``Date.now()`` is in ms.
    now_ms = page.evaluate("() => Date.now()")
    page.clock.pause_at(now_ms / 1_000 + 1)
    page.evaluate(_HELPERS)


def _wait_settled(page) -> None:
    page.wait_for_function("() => window.__toast.settled()", timeout=3_000)


def _burst(page, start: int, count: int) -> None:
    page.evaluate(
        """([start, count, filler]) => {
          for (let i = start; i < start + count; i++) {
            showToast(`toast-${i}${filler}`, 'error');
          }
        }""",
        [start, count, _FILLER],
    )
    _wait_settled(page)


def _visible(page, index: int, selector: str = "") -> bool:
    return page.evaluate(
        """([i, sel]) => {
          const row = window.__toast.rows()[i];
          const el = sel ? row.querySelector(sel) : row;
          return window.__toast.visible(el);
        }""",
        [index, selector],
    )


def test_burst_stays_bounded_and_oldest_stays_reachable(page, mm_web_url) -> None:
    _boot(page, mm_web_url, 800, 320)
    _burst(page, 0, 8)

    # (a) bounded to the viewport, and really overflowing (not vacuous).
    box = page.evaluate(
        """() => {
          const c = window.__toast.c;
          const r = c.getBoundingClientRect();
          return {top: r.top, bottom: r.bottom, inner: innerHeight,
                  sh: c.scrollHeight, ch: c.clientHeight, n: window.__toast.rows().length};
        }"""
    )
    assert box["n"] == 8
    assert box["top"] >= 0, box
    assert box["bottom"] <= box["inner"], box
    assert box["sh"] > box["ch"], box

    # (b) the newest toast is the one in view.
    assert _visible(page, 7)
    assert not _visible(page, 0)

    # (c) the wheel over a toast scrolls the stack (the container itself has
    # ``pointer-events: none``) and brings the oldest toast back.
    newest = page.evaluate(
        "() => { const r = window.__toast.rows()[7]"
        ".getBoundingClientRect(); return [r.x + r.width / 2, r.y + 10]; }"
    )
    page.mouse.move(newest[0], newest[1])
    page.mouse.wheel(0, -5_000)
    page.wait_for_function("() => window.__toast.c.scrollTop === 0", timeout=3_000)
    assert _visible(page, 0)

    # (d) a toast arriving while the reader is scrolled up keeps their place ...
    page.evaluate("() => showToast('toast-8 while reading', 'error')")
    _wait_settled(page)
    assert page.evaluate("() => window.__toast.c.scrollTop") == 0
    assert _visible(page, 0)
    # ... and once back at the bottom, the next toast is followed.
    page.evaluate("() => { const c = window.__toast.c; c.scrollTop = c.scrollHeight; }")
    page.wait_for_function("() => window.__toast.atBottom()", timeout=3_000)
    page.evaluate("() => showToast('toast-9 followed', 'error')")
    _wait_settled(page)
    assert page.evaluate("() => window.__toast.atBottom()")
    assert _visible(page, 9)


def test_keyboard_reaches_the_oldest_toast(page, mm_web_url) -> None:
    _boot(page, mm_web_url, 800, 320)
    _burst(page, 0, 8)

    # (e) Shift+Tab from the newest close button walks back to the oldest one,
    # and the browser scrolls each focused button into the scrollport.
    page.evaluate("() => window.__toast.rows()[7].querySelector('.toast-close').focus()")
    reached = False
    for _ in range(40):
        page.keyboard.press("Shift+Tab")
        reached = page.evaluate(
            "() => document.activeElement === "
            "window.__toast.rows()[0].querySelector('.toast-close')"
        )
        if reached:
            break
    assert reached, "Shift+Tab never reached the oldest toast's close button"
    page.wait_for_function("() => window.__toast.visible(document.activeElement)", timeout=3_000)


def test_new_toast_does_not_scroll_away_a_focused_older_toast(page, mm_web_url) -> None:
    _boot(page, mm_web_url, 800, 320)
    _burst(page, 0, 8)
    assert page.evaluate("() => window.__toast.atBottom()")

    # (f) at the bottom, an older toast that is still in view holds focus.
    older = page.evaluate(
        """() => {
          const rows = window.__toast.rows();
          for (let i = rows.length - 2; i >= 0; i--) {
            const btn = rows[i].querySelector('.toast-close');
            if (window.__toast.visible(btn)) { btn.focus(); return i; }
          }
          return -1;
        }"""
    )
    assert older >= 0
    # Right before the arrival: still at the bottom, and that button holds focus —
    # so only the focus guard in ``showToast`` can keep the stack from following.
    state = page.evaluate(
        """(i) => ({
          focused: document.activeElement
            === window.__toast.rows()[i].querySelector('.toast-close'),
          atBottom: window.__toast.atBottom(),
          top: window.__toast.c.scrollTop,
        })""",
        older,
    )
    assert state["focused"] and state["atBottom"], state
    page.evaluate("() => showToast('toast-8 arrives', 'error')")
    _wait_settled(page)
    after = page.evaluate(
        """(i) => {
          const btn = window.__toast.rows()[i].querySelector('.toast-close');
          return {focused: document.activeElement === btn,
                  visible: window.__toast.visible(btn),
                  top: window.__toast.c.scrollTop};
        }""",
        older,
    )
    assert after == {"focused": True, "visible": True, "top": state["top"]}, after


def test_padding_passes_clicks_through(page, mm_web_url) -> None:
    _boot(page, mm_web_url, 800, 320)
    _burst(page, 0, 3)

    # (g) a point inside the container's padding, beside the cards, hits the
    # page underneath — nothing inside ``#toast-container``.
    hit_inside = page.evaluate(
        """() => {
          const c = window.__toast.c;
          const r = c.getBoundingClientRect();
          const hit = document.elementFromPoint(r.left + 4, r.bottom - 4);
          return hit === null ? null : c.contains(hit);
        }"""
    )
    assert hit_inside is False


@pytest.mark.parametrize("reduced_motion", ["no-preference", "reduce"])
def test_dismissing_a_toast_in_an_overflowing_stack(page, mm_web_url, reduced_motion) -> None:
    page.emulate_media(reduced_motion=reduced_motion)
    _boot(page, mm_web_url, 800, 320)
    _burst(page, 0, 8)

    # (h) a real click (hit-tested) on the newest toast's close button detaches
    # that row through the ``animationend`` removal path; the oldest toast
    # stays reachable by scrolling.
    page.locator("#toast-container .toast").nth(7).locator(".toast-close").click()
    page.wait_for_function(
        "() => window.__toast.c.querySelectorAll('.toast').length === 7", timeout=3_000
    )
    texts = page.evaluate("() => window.__toast.rows().map((r) => r.textContent)")
    assert not any(t.startswith("toast-7") for t in texts), texts
    page.evaluate("() => { window.__toast.c.scrollTop = 0; }")
    page.wait_for_function("() => window.__toast.c.scrollTop === 0", timeout=3_000)
    assert texts[0].startswith("toast-0"), texts
    assert _visible(page, 0)


def test_long_unbroken_message_keeps_close_button_on_screen(page, mm_web_url) -> None:
    _boot(page, mm_web_url, 360, 640)

    # Case 2: a 300-character token with no break opportunity.
    page.evaluate("() => showToast('x'.repeat(300), 'error')")
    _wait_settled(page)
    assert _visible(page, 0, ".toast-close")
    widths = page.evaluate("() => [window.__toast.c.scrollWidth, window.__toast.c.clientWidth]")
    assert widths[0] <= widths[1], widths


def test_narrow_viewport_keeps_card_and_controls_on_screen(page, mm_web_url) -> None:
    _boot(page, mm_web_url, 230, 480)

    # Case 3: high-zoom equivalent width, with an action button. At 230 px the
    # old fixed ``min-width: 220px`` plus the 20 px right inset puts the card's
    # left edge at -10 px; the capped minimum keeps it on screen.
    page.evaluate(
        """() => showToast('Saved. Register this folder as a source?', 'info',
             {action: {label: 'Register as Source', onClick() {}}})"""
    )
    _wait_settled(page)
    card = page.evaluate(
        "() => { const r = window.__toast.rows()[0].getBoundingClientRect();"
        " return [r.left, r.right, innerWidth]; }"
    )
    assert card[0] >= 0, card
    assert card[1] <= card[2], card
    assert _visible(page, 0, ".toast-action")
    assert _visible(page, 0, ".toast-close")


# An action toast at narrow widths (#3819). The action and close buttons do not
# shrink, so in one row they squeezed the message to 0 px and, at 160 px, pushed
# the close button out of the stack's clip. At or below ``_WRAP_MAX_WIDTH`` the message
# takes a row of its own and the two buttons share the second row.
_WRAP_MAX_WIDTH = 320

_ACTION_TOASTS = {
    "short": ("Indexed 1 chunks", "Register as Source"),
    "korean": ("1개 청크 인덱싱 완료", "소스로 등록"),
    "long": ("Saved." + _FILLER, "Register as Source"),
}

# Row geometry of the first toast, read in one pass. ``content`` is the card's
# content-box width (its padding box minus horizontal padding).
_LAYOUT = """
() => {
  const row = window.__toast.rows()[0];
  const msg = row.querySelector('.toast-msg');
  const action = row.querySelector('.toast-action');
  const close = row.querySelector('.toast-close');
  const box = (el) => {
    const r = el.getBoundingClientRect();
    return {top: r.top, bottom: r.bottom, mid: (r.top + r.bottom) / 2, width: r.width,
            sw: el.scrollWidth, cw: el.clientWidth, visible: window.__toast.visible(el)};
  };
  const cs = getComputedStyle(row);
  const content = row.clientWidth - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight);
  const c = window.__toast.c;
  return {msg: box(msg), action: box(action), close: box(close), content,
          stack: {sw: c.scrollWidth, cw: c.clientWidth}};
}
"""


def _show_action_toast(page, message: str, label: str) -> dict:
    page.evaluate(
        """([message, label]) => showToast(message, 'info',
             {action: {label, onClick() {}}})""",
        [message, label],
    )
    _wait_settled(page)
    return page.evaluate(_LAYOUT)


def _assert_two_rows(g: dict) -> None:
    assert g["msg"]["width"] >= 40, g
    assert abs(g["msg"]["width"] - g["content"]) <= 1, g
    assert g["msg"]["visible"], g
    assert g["action"]["visible"], g
    assert g["close"]["visible"], g
    assert g["msg"]["sw"] <= g["msg"]["cw"], g
    assert g["action"]["sw"] <= g["action"]["cw"], g
    assert g["msg"]["bottom"] <= min(g["action"]["top"], g["close"]["top"]) + 0.5, g
    assert abs(g["action"]["mid"] - g["close"]["mid"]) <= 1, g
    assert g["stack"]["sw"] <= g["stack"]["cw"], g


def _assert_one_row(g: dict) -> None:
    mids = [g["msg"]["mid"], g["action"]["mid"], g["close"]["mid"]]
    assert max(mids) - min(mids) <= 1, g
    assert g["msg"]["width"] >= 40, g
    assert g["action"]["visible"] and g["close"]["visible"], g


@pytest.mark.parametrize("width", [230, 200, 160])
@pytest.mark.parametrize("kind", sorted(_ACTION_TOASTS))
def test_action_toast_at_narrow_width_keeps_message_and_buttons(
    page, mm_web_url, width, kind
) -> None:
    # The Korean pair runs under ``lang="ko"`` so its font stack and
    # ``word-break: keep-all`` apply, as they do for a Korean reader.
    _boot(page, mm_web_url, width, 480, lang="ko" if kind == "korean" else "en")
    _assert_two_rows(_show_action_toast(page, *_ACTION_TOASTS[kind]))


def test_plain_toast_keeps_one_row_at_narrow_width(page, mm_web_url) -> None:
    # The narrow layout is scoped to toasts with an action; a plain toast keeps
    # its close button beside the message.
    _boot(page, mm_web_url, 160, 480)
    page.evaluate("() => showToast('Saved', 'success')")
    _wait_settled(page)
    g = page.evaluate(
        """() => {
          const row = window.__toast.rows()[0];
          const mid = (el) => { const r = el.getBoundingClientRect();
                                return (r.top + r.bottom) / 2; };
          return [mid(row.querySelector('.toast-msg')), mid(row.querySelector('.toast-close'))];
        }"""
    )
    assert abs(g[0] - g[1]) <= 1, g
    assert _visible(page, 0, ".toast-close")


def test_unbroken_action_label_wraps_inside_its_button(page, mm_web_url) -> None:
    _boot(page, mm_web_url, 160, 480)
    _assert_two_rows(_show_action_toast(page, "Saved", "X" * 40))


@pytest.mark.parametrize("width", [1280, 390])
def test_short_action_toast_keeps_one_row_at_normal_widths(page, mm_web_url, width) -> None:
    _boot(page, mm_web_url, width, 480)
    _assert_one_row(_show_action_toast(page, *_ACTION_TOASTS["short"]))


def test_action_toast_layout_switches_at_the_breakpoint(page, mm_web_url) -> None:
    # "Push destination now" (context-gateway-conflict.js) is the widest action
    # label any caller passes, so it leaves a one-row message the least room just
    # above the breakpoint.
    toast = ("Copied skill to project", "Push destination now")
    _boot(page, mm_web_url, _WRAP_MAX_WIDTH + 1, 480)
    _assert_one_row(_show_action_toast(page, *toast))
    page.evaluate("() => window.__toast.c.replaceChildren()")
    page.set_viewport_size({"width": _WRAP_MAX_WIDTH, "height": 480})
    _assert_two_rows(_show_action_toast(page, *toast))


def test_two_row_action_toast_on_a_short_window(page, mm_web_url) -> None:
    # At 230 x 90 the two-row card is taller than the stack's scrollport. The
    # stack follows the newest toast to the bottom, so the buttons are in view
    # on arrival, and the message comes into view when the stack is scrolled up.
    _boot(page, mm_web_url, 230, 90)
    g = _show_action_toast(page, *_ACTION_TOASTS["short"])
    assert g["action"]["visible"] and g["close"]["visible"], g
    # Not vacuous: the stack really overflows and was followed to the bottom.
    scroll = page.evaluate(
        "() => { const c = window.__toast.c;"
        " return [c.scrollHeight, c.clientHeight, c.scrollTop]; }"
    )
    assert scroll[0] > scroll[1] and scroll[2] > 0, scroll
    assert not _visible(page, 0, ".toast-msg")
    page.evaluate("() => { window.__toast.c.scrollTop = 0; }")
    page.wait_for_function("() => window.__toast.c.scrollTop === 0", timeout=3_000)
    assert _visible(page, 0, ".toast-msg")

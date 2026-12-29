"""Browser tests for the per-conflict ``Use Proposed`` resolve flow.

Audit goal (``scripts/context-gateway-review-plan.md`` 갭 3): pin the
mtime-guard envelope contract for ``POST /api/context/settings/resolve``.

The route returns HTTP 409 with ``{"status": "aborted", "reason": "...",
"mtime_ns": "..."}`` when an external write changes the target file
between the read and the write — matching the Skills/Commands/Agents
stale-write envelope contract (#1229; this used to be HTTP 200). A
regression that treats this envelope as success would silently overwrite
a cross-process write — the exact failure mode this spec is meant to
lock out.

The handler's contract (``static/settings-hooks-watchdog.js``):

* ``showConfirm`` first; cancel returns without firing the POST.
* On confirm, ``POST /api/context/settings/resolve``.
* ``!r.ok`` and not a status-keyed 409 → toast.error + return (no
  ``loadHooksSync``). The sync-eligibility write-guard's 409 carries
  ``{detail: {reason_code, ...}}`` with no ``status`` key and stays on
  this generic path.
* ``r.ok`` (HTTP 200) → parse body. ``status === 'ok'`` → toast +
  ``loadHooksSync()`` (the conflict card vanishes after the GET).
* Any other status-keyed body (the 409 ``aborted`` included) →
  toast.error + return; no ``loadHooksSync`` call, so the conflict card
  stays in place.
"""

from __future__ import annotations

import json

import pytest

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser


# EN strings; each spec that reads them starts in English.
HOOKS_REPLACE_TITLE = "Replace hook rule"  # confirm.hooks_replace_title
HOOKS_IN_SYNC_BADGE = "All hooks are in sync"  # settings.hooks.in_sync


_CONFLICT_RULE = {
    "hooks": [{"type": "command", "command": "memtomem-hook"}],
}
_EXISTING_RULE = {
    "hooks": [{"type": "command", "command": "user-hook"}],
}

_CONFLICTS_GET = {
    "status": "conflicts",
    "target_path": "/fake/.claude/settings.json",
    "hooks": {
        "pending": [],
        "conflicts": [
            {
                "event": "PreToolUse",
                "matcher": "Bash",
                "existing": _EXISTING_RULE,
                "proposed": _CONFLICT_RULE,
            }
        ],
        "synced": [],
    },
}

_AFTER_RESOLVE_GET = {
    "status": "in_sync",
    "target_path": "/fake/.claude/settings.json",
    "hooks": {
        "pending": [],
        "conflicts": [],
        "synced": [
            {
                "event": "PreToolUse",
                "matcher": "Bash",
                "rule": _CONFLICT_RULE,
            }
        ],
    },
}


def _open_hooks_sync(page) -> None:
    """Activate the Settings tab + Hooks Sync sub-section so
    ``loadHooksSync`` runs (see ``app.js:1205``).
    """
    page.evaluate("() => activateTab('settings')")
    page.evaluate("() => switchSettingsSection('hooks-sync')")
    page.wait_for_function(
        "() => {"
        "  const status = document.getElementById('hooks-sync-status');"
        "  if (!status) return false;"
        "  const badge = status.querySelector('.badge');"
        "  return badge && (badge.textContent || '').trim().length > 0;"
        "}",
        timeout=5_000,
    )


def _stub_settings_sync_get(page, before_resolve: dict, after_resolve: dict | None = None) -> dict:
    """GET handler for ``/api/settings-sync``. Returns ``before_resolve``
    until the test flips ``state["resolved"] = True`` (typically inside a
    resolve POST handler), then returns ``after_resolve`` for every
    subsequent GET.

    A counter-based ``payloads[idx]`` rollover is fragile: cold mount may
    fire ``loadHooksSync`` more than once (overview parity counts
    ``initial_calls >= 1`` in ``test_context_gateway_overview``). A second
    cold-mount GET serving ``after_resolve`` would render the post-action
    DOM before the user clicked anything, hiding the conflict card the
    spec is meant to assert against. State-based switching keys on the
    actual user action instead of a call-count heuristic.
    """
    state: dict = {"resolved": False, "get_count": 0}

    def _handler(route):
        if route.request.method != "GET":
            route.fulfill(status=200, content_type="application/json", body="{}")
            return
        state["get_count"] += 1
        payload = (
            after_resolve if (state["resolved"] and after_resolve is not None) else before_resolve
        )
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(payload),
        )

    page.route("**/api/settings-sync", _handler)
    return state


def test_resolve_ok_removes_conflict_card(page, mm_web_url: str) -> None:
    """S3-a: Use Proposed → confirm → POST returns ``{status: 'ok'}`` →
    ``loadHooksSync()`` re-fetches and the conflict card disappears.

    Pins the happy-path branch (``settings-hooks-watchdog.js:142-144``)
    and the post-resolve GET reload. A regression that drops the
    ``loadHooksSync()`` call would leave the conflict card on screen
    even though the underlying state changed.
    """
    install_default_stubs(page)
    get_state = _stub_settings_sync_get(page, _CONFLICTS_GET, after_resolve=_AFTER_RESOLVE_GET)

    resolve_calls: list[dict] = []

    def _resolve_ok(route):
        resolve_calls.append(route.request.post_data_json or {})
        get_state["resolved"] = True
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"status": "ok", "reason": "Replaced PreToolUse:Bash"}),
        )

    page.route("**/api/context/settings/resolve", _resolve_ok)

    goto_after_i18n_init(page, mm_web_url, lang="en")
    _open_hooks_sync(page)

    # Cold mount renders one conflict card.
    conflict_locator = page.locator(".hooks-sync-conflict")
    page.wait_for_function(
        "() => document.querySelectorAll('.hooks-sync-conflict').length === 1",
        timeout=4_000,
    )
    assert conflict_locator.count() == 1, "cold mount must render 1 conflict card"

    # Click the inline Use Proposed button on the conflict card.
    # Anchor on ``expect_request`` for the resolve POST (mirrors S2-b after
    # the CI flake fix on PR #878). The Python-side ``resolve_calls`` list
    # is appended from inside the route handler; on slower CI runners a
    # post-action read can race the asyncio dispatch even when the request
    # did go out.
    page.locator(".hooks-sync-conflict .hooks-resolve-btn").click()
    page.wait_for_function(
        "() => !document.getElementById('confirm-modal').hidden",
        timeout=2_000,
    )
    title = (page.locator("#confirm-title").text_content() or "").strip()
    assert title == HOOKS_REPLACE_TITLE, (
        f"Resolve confirm title must be {HOOKS_REPLACE_TITLE!r}, got {title!r}"
    )

    initial_get_count = get_state["get_count"]
    with page.expect_request(
        lambda req: "/api/context/settings/resolve" in req.url and req.method == "POST",
        timeout=4_000,
    ) as resolve_info:
        page.locator("#confirm-ok-btn").click()
    resolve_request = resolve_info.value
    assert resolve_request.method == "POST", resolve_request
    page.wait_for_function(
        "() => document.getElementById('confirm-modal').hidden",
        timeout=2_000,
    )

    # After loadHooksSync() runs the post-resolve GET, the conflict card
    # is replaced by the synced view. The DOM transition is the
    # user-visible signal we care about.
    page.wait_for_function(
        "() => document.querySelectorAll('.hooks-sync-conflict').length === 0",
        timeout=4_000,
    )

    # Positive: in-sync badge.
    badge_check = (
        "() => {"
        "  const badge = document.querySelector('#hooks-sync-status .badge');"
        "  if (!badge) return false;"
        "  const text = (badge.textContent || '').trim();"
        f"  return text === {json.dumps(HOOKS_IN_SYNC_BADGE)};"
        "}"
    )
    page.wait_for_function(badge_check, timeout=4_000)

    # POST body must carry the canonical ``use_proposed`` action and the
    # event/matcher pair from the card's data attributes. ``resolve_calls``
    # is a defence-in-depth check that the route stub itself ran (kept
    # >= 1 since cold-mount may have multiple GETs).
    assert len(resolve_calls) >= 1, (
        f"Route stub must have intercepted the resolve POST, got {resolve_calls!r}"
    )
    body = resolve_calls[0]
    assert body.get("event") == "PreToolUse", body
    assert body.get("matcher") == "Bash", body
    assert body.get("action") == "use_proposed", body

    # At least one post-resolve GET fired (cold mount + ≥1 post-resolve).
    assert get_state["get_count"] > initial_get_count, (
        f"Resolve OK must trigger a post-resolve GET reload; "
        f"before = {initial_get_count}, after = {get_state['get_count']}"
    )


def test_resolve_aborted_envelope_keeps_card_and_emits_error_toast(page, mm_web_url: str) -> None:
    """S3-b: POST ``/resolve`` returns HTTP 409 + ``{status: 'aborted',
    reason: ..., mtime_ns: ...}`` → error toast + conflict card stays +
    no post-resolve GET reload. Audit P0 mtime-guard regression lock.

    The mtime guard contract returns HTTP 409 with a status-keyed body
    (#1229; previously 200) — a handler that only checks ``resp.ok``
    would degrade the precise reason toast to a generic failure, and a
    regression that ignores ``result.status`` would silently overwrite a
    cross-process write. The card-stays assertion is the true regression
    catch: a buggy handler that calls ``loadHooksSync()`` despite the
    aborted status would clear the card even though the resolve never
    happened.

    Symmetric pin: positive on the error toast text, negative on the
    conflict card not vanishing AND on the GET count not incrementing
    after the POST.
    """
    install_default_stubs(page)
    # Aborted path never flips to the after-resolve payload; pass only
    # ``before_resolve`` so cold-mount duplicates are harmless.
    get_state = _stub_settings_sync_get(page, _CONFLICTS_GET)

    aborted_reason = "Target file was modified by another process. Retry."
    resolve_calls: list[dict] = []

    def _resolve_aborted(route):
        resolve_calls.append(route.request.post_data_json or {})
        route.fulfill(
            status=409,
            content_type="application/json",
            body=json.dumps(
                {
                    "status": "aborted",
                    "reason": aborted_reason,
                    "mtime_ns": "1234567890000000000",
                }
            ),
        )

    page.route("**/api/context/settings/resolve", _resolve_aborted)

    goto_after_i18n_init(page, mm_web_url, lang="en")
    _open_hooks_sync(page)
    page.wait_for_function(
        "() => document.querySelectorAll('.hooks-sync-conflict').length === 1",
        timeout=4_000,
    )
    initial_get_count = get_state["get_count"]

    page.locator(".hooks-sync-conflict .hooks-resolve-btn").click()
    page.wait_for_function(
        "() => !document.getElementById('confirm-modal').hidden",
        timeout=2_000,
    )
    with page.expect_request(
        lambda req: "/api/context/settings/resolve" in req.url and req.method == "POST",
        timeout=4_000,
    ) as resolve_info:
        page.locator("#confirm-ok-btn").click()
    assert resolve_info.value.method == "POST", resolve_info.value
    page.wait_for_function(
        "() => document.getElementById('confirm-modal').hidden",
        timeout=2_000,
    )

    # Positive: error toast with the aborted reason text. The handler
    # passes ``result.reason`` to ``showToast(_, 'error')`` (line 146).
    page.wait_for_selector("#toast-container .toast.toast-error", timeout=4_000)
    toast_text = (
        page.locator("#toast-container .toast.toast-error .toast-msg").text_content() or ""
    ).strip()
    assert toast_text == aborted_reason, (
        f"Aborted envelope must surface its reason as the error toast; "
        f"expected {aborted_reason!r}, got {toast_text!r}"
    )

    # Negative #1: the conflict card must remain in place. A regression
    # that calls ``loadHooksSync()`` regardless of status would clear it.
    assert page.locator(".hooks-sync-conflict").count() == 1, (
        "Aborted envelope must not clear the conflict card — the resolve never landed on disk."
    )

    # Negative #2: no post-resolve GET reload. The aborted branch returns
    # before ``loadHooksSync()``, so the GET count must equal the
    # cold-mount count.
    assert get_state["get_count"] == initial_get_count, (
        f"Aborted envelope must not trigger a GET reload; before = "
        f"{initial_get_count}, after = {get_state['get_count']}"
    )

    # ``resolve_calls`` is a defence-in-depth check that the route stub
    # itself ran. Kept ``>= 1`` since the dispatch is anchored on
    # ``expect_request`` above.
    assert len(resolve_calls) >= 1, (
        f"Route stub must have intercepted the resolve POST, got {resolve_calls!r}"
    )


def test_resolve_http_error_keeps_card_and_emits_error_toast(page, mm_web_url: str) -> None:
    """S3-c: POST ``/resolve`` returns HTTP 500 → error toast from
    ``err.detail`` and no ``loadHooksSync`` reload.

    This pins the ``!r.ok`` branch in ``settings-hooks-watchdog.js``:
    transport-level failures should be visible to the user while leaving the
    unresolved conflict card in place.
    """
    install_default_stubs(page)
    get_state = _stub_settings_sync_get(page, _CONFLICTS_GET)

    detail = "Resolve write failed"
    resolve_calls: list[dict] = []

    def _resolve_http_error(route):
        resolve_calls.append(route.request.post_data_json or {})
        route.fulfill(
            status=500,
            content_type="application/json",
            body=json.dumps({"detail": detail}),
        )

    page.route("**/api/context/settings/resolve", _resolve_http_error)

    goto_after_i18n_init(page, mm_web_url, lang="en")
    _open_hooks_sync(page)
    page.wait_for_function(
        "() => document.querySelectorAll('.hooks-sync-conflict').length === 1",
        timeout=4_000,
    )
    initial_get_count = get_state["get_count"]

    page.locator(".hooks-sync-conflict .hooks-resolve-btn").click()
    page.wait_for_function(
        "() => !document.getElementById('confirm-modal').hidden",
        timeout=2_000,
    )
    with page.expect_request(
        lambda req: "/api/context/settings/resolve" in req.url and req.method == "POST",
        timeout=4_000,
    ) as resolve_info:
        page.locator("#confirm-ok-btn").click()
    assert resolve_info.value.method == "POST", resolve_info.value
    page.wait_for_function(
        "() => document.getElementById('confirm-modal').hidden",
        timeout=2_000,
    )

    page.wait_for_selector("#toast-container .toast.toast-error", timeout=4_000)
    toast_text = (
        page.locator("#toast-container .toast.toast-error .toast-msg").text_content() or ""
    ).strip()
    assert toast_text == detail, (
        f"HTTP error must surface err.detail {detail!r}, got {toast_text!r}"
    )

    assert page.locator(".hooks-sync-conflict").count() == 1, (
        "HTTP error branch must not clear the conflict card — the resolve never landed on disk."
    )
    assert get_state["get_count"] == initial_get_count, (
        f"HTTP error branch must not trigger a GET reload; before = "
        f"{initial_get_count}, after = {get_state['get_count']}"
    )
    assert len(resolve_calls) >= 1, (
        f"Route stub must have intercepted the resolve POST, got {resolve_calls!r}"
    )


# ── Gate A refusals carry a code the UI localizes (#3343) ──────────────────

PRIVACY_SETTINGS_HINT_PREFIX = "A secret was detected in the shared hook settings"
_SERVER_ENGLISH = "Privacy scan blocked this settings sync: server text"
_PRIVACY_422 = {"detail": _SERVER_ENGLISH, "reason_code": "privacy_blocked"}


def _error_toast_text(page) -> str:
    page.wait_for_selector("#toast-container .toast.toast-error", timeout=4_000)
    return (
        page.locator("#toast-container .toast.toast-error .toast-msg").first.text_content() or ""
    ).strip()


def test_resolve_privacy_refusal_shows_the_localized_hint(page, mm_web_url: str) -> None:
    """A coded 422 from resolve shows the settings hint, not the server's English,
    and leaves the conflict card in place with no reload."""
    install_default_stubs(page)
    get_state = _stub_settings_sync_get(page, _CONFLICTS_GET)
    page.route(
        "**/api/context/settings/resolve",
        lambda route: route.fulfill(
            status=422, content_type="application/json", body=json.dumps(_PRIVACY_422)
        ),
    )

    goto_after_i18n_init(page, mm_web_url, lang="en")
    _open_hooks_sync(page)
    page.wait_for_function(
        "() => document.querySelectorAll('.hooks-sync-conflict').length === 1",
        timeout=4_000,
    )
    initial_get_count = get_state["get_count"]
    page.locator(".hooks-sync-conflict .hooks-resolve-btn").click()
    page.wait_for_function("() => !document.getElementById('confirm-modal').hidden", timeout=2_000)
    page.locator("#confirm-ok-btn").click()

    toast_text = _error_toast_text(page)
    assert toast_text.startswith(PRIVACY_SETTINGS_HINT_PREFIX), toast_text
    assert _SERVER_ENGLISH not in toast_text
    assert page.locator(".hooks-sync-conflict").count() == 1
    assert get_state["get_count"] == initial_get_count


def _stub_sync(page, post_status: int, post_body: dict) -> None:
    def _handler(route):
        if route.request.method == "GET":
            route.fulfill(
                status=200, content_type="application/json", body=json.dumps(_CONFLICTS_GET)
            )
            return
        route.fulfill(
            status=post_status, content_type="application/json", body=json.dumps(post_body)
        )

    page.route("**/api/settings-sync*", _handler)


@pytest.mark.parametrize(
    "post_status,post_body",
    [
        pytest.param(422, _PRIVACY_422, id="refused-before-any-write"),
        pytest.param(
            200,
            {
                "results": [
                    {"name": "claude_settings", "status": "ok", "reason": "", "warnings": []},
                    {
                        "name": "codex_settings",
                        "status": "error",
                        "reason": _SERVER_ENGLISH,
                        "warnings": [],
                        "reason_code": "privacy_blocked",
                    },
                ],
                "duplicate_tier_warnings": [],
            },
            id="refused-mid-sync-row",
        ),
    ],
)
def test_sync_privacy_refusal_shows_the_localized_hint(
    page, mm_web_url: str, post_status: int, post_body: dict
) -> None:
    install_default_stubs(page)
    _stub_sync(page, post_status, post_body)

    goto_after_i18n_init(page, mm_web_url, lang="en")
    _open_hooks_sync(page)
    page.locator("#hooks-sync-btn").click()

    toast_text = _error_toast_text(page)
    assert PRIVACY_SETTINGS_HINT_PREFIX in toast_text, toast_text
    assert _SERVER_ENGLISH not in toast_text
    assert not page.locator("#toast-container .toast.toast-success").count()

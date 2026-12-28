"""Browser tests for the Hooks Sync confirm flow + status badge transition.

Audit goal (``scripts/context-gateway-review-plan.md`` 갭 3): the CLI's
``_confirm_settings_host_writes`` (``cli/context_cmd.py:332``) is the trust
gate for user-scope ``~/.claude/settings.json`` writes; the browser's
equivalent is the confirm modal in front of the Sync Now button. Without
it, the Web UI bypasses the host-write gate the audit P0 was designed to
enforce. This spec pins the modal + the badge transition that follows a
successful sync.

The handler's contract (``static/settings-hooks-watchdog.js``):

* ``POST /api/settings-sync`` first with ``allow_host_writes: false``.
* If the server returns host targets, ``showConfirm`` lists those targets.
* On confirm, ``POST /api/settings-sync`` again with ``allow_host_writes: true``.
* The POST response is parsed for per-runtime status, warnings, and targets.
* After the POST, ``loadHooksSync()`` (line 184) fires a fresh
  ``GET /api/settings-sync`` and the badge is rendered from
  ``data.status`` of the GET response (line 36-43).

Stub sequence: GETs return ``out_of_sync`` until the POST flips a state
flag, then return ``in_sync``. State-based switching (rather than a
GET-call counter) is robust against cold mount firing
``loadHooksSync`` more than once — see ``_stub_settings_sync`` below.
"""

from __future__ import annotations

import json

import pytest

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser


# EN strings; each spec that reads them starts in English.
HOOKS_SYNC_TITLE = "Sync settings"  # confirm.hooks_sync_title
HOOKS_IN_SYNC_BADGE = "All hooks are in sync"  # settings.hooks.in_sync


_OUT_OF_SYNC_GET = {
    "status": "out_of_sync",
    "target_path": "/fake/.claude/settings.json",
    "target_scope": "user",
    "hooks": {
        "pending": [
            {
                "event": "PreToolUse",
                "matcher": "Bash",
                "rule": {"hooks": [{"type": "command", "command": "echo hi"}]},
            }
        ],
        "conflicts": [],
        "synced": [],
    },
}

_IN_SYNC_GET = {
    "status": "in_sync",
    "target_path": "/fake/.claude/settings.json",
    "target_scope": "user",
    "hooks": {
        "pending": [],
        "conflicts": [],
        "synced": [
            {
                "event": "PreToolUse",
                "matcher": "Bash",
                "rule": {"hooks": [{"type": "command", "command": "echo hi"}]},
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
    # The badge populates inside ``#hooks-sync-status`` once the cold-mount
    # GET resolves. Wait for the badge text to be non-empty rather than
    # for visibility — other settings sub-sections also exist in the DOM
    # so a visibility check is fragile.
    page.wait_for_function(
        "() => {"
        "  const status = document.getElementById('hooks-sync-status');"
        "  if (!status) return false;"
        "  const badge = status.querySelector('.badge');"
        "  return badge && (badge.textContent || '').trim().length > 0;"
        "}",
        timeout=5_000,
    )


def _stub_settings_sync(
    page, before_post: dict, after_post: dict | None = None, post_handler=None
) -> dict:
    """Single handler for ``/api/settings-sync`` that dispatches by HTTP
    method. GETs return ``before_post`` until the test flips
    ``state["posted"] = True`` (typically inside the POST handler), then
    return ``after_post`` for every subsequent GET. The POST defers to
    ``post_handler`` (or a default 200 ack).

    Why state-based instead of a payload-list rollover: cold mount may
    fire ``loadHooksSync`` more than once
    (``test_context_gateway_overview`` counts ``initial_calls >= 1`` for
    the overview equivalent). A second cold-mount GET serving
    ``after_post`` would render the post-action DOM before the user
    clicked Sync Now, hiding the regression the spec is meant to assert
    against. State-based switching keys on the actual user action.
    """
    state: dict = {"posted": False, "get_count": 0}

    def _handler(route):
        if route.request.method == "GET":
            state["get_count"] += 1
            payload = after_post if (state["posted"] and after_post is not None) else before_post
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(payload),
            )
            return
        if route.request.method == "POST":
            state["posted"] = True
            if post_handler is not None:
                post_handler(route)
                return
            # Default POST ack — used when callers don't care about the
            # POST body (e.g. the cancel spec where confirming never
            # happens; the flag will not be flipped because Cancel does
            # not POST).
            route.fulfill(status=200, content_type="application/json", body="{}")
            return
        route.fulfill(status=200, content_type="application/json", body="{}")

    page.route("**/api/settings-sync", _handler)
    return state


def _needs_confirmation_payload(*targets: str) -> dict:
    return {
        "results": [
            {
                "name": f"runtime_{idx}",
                "status": "needs_confirmation",
                "reason": "Refusing host write outside the project root",
                "warnings": [],
                "target": target,
            }
            for idx, target in enumerate(targets)
        ],
        "duplicate_tier_warnings": [],
    }


def test_hooks_sync_cancel_fires_no_host_write_post(page, mm_web_url: str) -> None:
    """S2-a: clicking Cancel on the Hooks Sync confirm dialog must fire
    no ``allow_host_writes: true`` request. The initial probe POST is safe:
    it asks the server for the exact host paths before the trust gate opens.

    Negative half of the symmetric cancel/confirm pair.
    """
    install_default_stubs(page)

    post_bodies: list[dict] = []

    def _post(route):
        post_bodies.append(json.loads(route.request.post_data or "{}"))
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(_needs_confirmation_payload("/fake/.claude/settings.json")),
        )

    # Cancel never POSTs, so the GET payload only ever needs to reflect the
    # cold-mount ``out_of_sync`` state.
    get_state = _stub_settings_sync(page, _OUT_OF_SYNC_GET, post_handler=_post)

    # The dialog title is ``t('confirm.hooks_sync_title')`` at click time, so
    # a click before the locale loads renders the raw key (#2845).
    goto_after_i18n_init(page, mm_web_url, probe_key="confirm.hooks_sync_title", lang="en")
    _open_hooks_sync(page)
    assert get_state["get_count"] >= 1, "cold-mount GET must have fired"

    page.locator("#hooks-sync-btn").click()
    page.wait_for_function(
        "() => !document.getElementById('confirm-modal').hidden",
        timeout=2_000,
    )

    title = (page.locator("#confirm-title").text_content() or "").strip()
    assert title == HOOKS_SYNC_TITLE, (
        f"Hooks Sync confirm title must be {HOOKS_SYNC_TITLE!r}, got {title!r}"
    )

    page.locator("#confirm-cancel-btn").click()
    page.wait_for_function(
        "() => document.getElementById('confirm-modal').hidden",
        timeout=2_000,
    )

    assert post_bodies == [{"allow_host_writes": False}], (
        f"Cancel must stop before an allow_host_writes POST, got {post_bodies!r}"
    )


def test_hooks_sync_confirm_transitions_badge_to_in_sync(page, mm_web_url: str) -> None:
    """S2-b: confirm → POST + post-sync GET → badge transitions to
    ``badge-success`` with ``settings.hooks.in_sync`` text.

    Pins the post-sync ``loadHooksSync()`` call (line 184) and the badge
    rendering off ``data.status`` of the GET (line 36-43). A regression
    that drops the loadHooksSync() call would leave the badge stuck on
    the cold-mount ``out_of_sync`` value even though the POST succeeded.
    The class assertion (``badge-success``, not ``badge-green``) catches
    a regression that renames the success class.

    Symmetric pin: positive on the in-sync badge text + class, negative
    on the cold-mount conflict/pending text not lingering.
    """
    install_default_stubs(page)

    post_calls: list[str] = []
    post_count = {"n": 0}

    def _post(route):
        post_count["n"] += 1
        post_calls.append(route.request.url)
        if post_count["n"] == 1:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(_needs_confirmation_payload("/fake/.claude/settings.json")),
            )
            return
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {
                    "results": [
                        {
                            "name": "claude",
                            "status": "ok",
                            "reason": None,
                            "warnings": [],
                            "target": "/fake/.claude/settings.json",
                        }
                    ],
                    "duplicate_tier_warnings": [],
                }
            ),
        )

    get_state = _stub_settings_sync(
        page, _OUT_OF_SYNC_GET, after_post=_IN_SYNC_GET, post_handler=_post
    )

    goto_after_i18n_init(page, mm_web_url, lang="en")
    _open_hooks_sync(page)
    initial_get_count = get_state["get_count"]

    page.locator("#hooks-sync-btn").click()
    page.wait_for_function(
        "() => !document.getElementById('confirm-modal').hidden",
        timeout=2_000,
    )
    # Anchor on ``expect_request`` (mirrors ``test_redaction_blocked_retry``
    # line 138) instead of relying on the Python-side ``post_calls`` list to
    # observe the POST after-the-fact. The route handler runs in Playwright's
    # async loop; on slower runners (Linux CI) a Python-side post-action
    # check can race the asyncio dispatch — ``page.expect_request`` is the
    # documented synchronization point for "wait until this request fires".
    with page.expect_request(
        lambda req: "/api/settings-sync" in req.url and req.method == "POST",
        timeout=4_000,
    ) as post_info:
        page.locator("#confirm-ok-btn").click()
    post_request = post_info.value
    assert post_request.method == "POST", post_request
    page.wait_for_function(
        "() => document.getElementById('confirm-modal').hidden",
        timeout=2_000,
    )

    # After ``loadHooksSync()`` re-fetches, the badge must transition to
    # ``badge-success`` with the in-sync text. Wait on the badge text
    # because the GET → render is the user-visible signal we care about.
    badge_check = (
        "() => {"
        "  const badge = document.querySelector('#hooks-sync-status .badge');"
        "  if (!badge) return false;"
        "  const text = (badge.textContent || '').trim();"
        "  const cls = badge.className || '';"
        f"  return cls.includes('badge-success') && text === {json.dumps(HOOKS_IN_SYNC_BADGE)};"
        "}"
    )
    page.wait_for_function(badge_check, timeout=4_000)

    # ``post_calls`` is a defence-in-depth check that the route stub itself
    # ran (not just the request was dispatched). On the in-process route
    # handler, this should equal 1; if Playwright optimised it away (e.g.
    # request was matched but stub ran later), expect_request above already
    # caught the dispatch — keep the post_calls assertion as a soft pin
    # rather than the primary signal.
    assert len(post_calls) >= 1, (
        f"Route stub must have intercepted the POST at least once, got {post_calls!r}"
    )

    badge = page.locator("#hooks-sync-status .badge")
    badge_text = (badge.text_content() or "").strip()
    badge_classes = (badge.get_attribute("class") or "").split()

    assert badge_text == HOOKS_IN_SYNC_BADGE, (
        f"After confirm, badge text must be {HOOKS_IN_SYNC_BADGE!r}, got {badge_text!r}"
    )
    assert "badge-success" in badge_classes, (
        f"in_sync badge must use badge-success class, got {badge_classes!r}"
    )
    # Negative: a regression that swaps the class would still render the
    # text correctly — pin the warning/danger classes are absent so a
    # pure class rename is caught.
    assert "badge-warning" not in badge_classes, (
        f"in_sync badge must not use badge-warning, got {badge_classes!r}"
    )
    assert "badge-danger" not in badge_classes, (
        f"in_sync badge must not use badge-danger, got {badge_classes!r}"
    )

    # At least one post-sync GET must have happened (cold-mount + ≥1
    # post-sync reload). A regression that drops ``loadHooksSync()`` after
    # the POST keeps ``get_count == initial_get_count``.
    assert get_state["get_count"] > initial_get_count, (
        f"Confirm must trigger a post-sync GET reload; before = "
        f"{initial_get_count}, after = {get_state['get_count']}"
    )


def test_hooks_sync_post_body_carries_allow_host_writes(page, mm_web_url: str) -> None:
    """The confirm modal must disclose every returned host-write target and
    only then retry with ``{"allow_host_writes": true}``.
    """
    install_default_stubs(page)

    targets = [
        "/fake/.claude/settings.json",
        "/fake/.codex/hooks.json",
        "/fake/.gemini/settings.json",
    ]
    post_bodies: list[dict] = []

    def _post(route):
        post_bodies.append(json.loads(route.request.post_data or "{}"))
        if len(post_bodies) == 1:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(_needs_confirmation_payload(*targets)),
            )
            return
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {
                    "results": [
                        {
                            "name": "claude_settings",
                            "status": "ok",
                            "reason": None,
                            "warnings": [],
                            "target": "/fake/.claude/settings.json",
                        }
                    ],
                    "duplicate_tier_warnings": [],
                }
            ),
        )

    _stub_settings_sync(page, _OUT_OF_SYNC_GET, after_post=_IN_SYNC_GET, post_handler=_post)

    goto_after_i18n_init(page, mm_web_url, lang="en")
    _open_hooks_sync(page)

    page.locator("#hooks-sync-btn").click()
    page.wait_for_function(
        "() => !document.getElementById('confirm-modal').hidden",
        timeout=2_000,
    )
    confirm_text = page.locator("#confirm-message").text_content() or ""
    for target in targets:
        assert target in confirm_text, (
            f"confirm modal must disclose host-write target {target!r}, got {confirm_text!r}"
        )
    page.locator("#confirm-ok-btn").click()
    # Wait for the badge to transition to in_sync — this happens after
    # the POST + post-sync GET reload, so by then the route handler has
    # finished capturing the body. (``expect_request`` only resolves
    # on dispatch, not on handler completion.)
    page.wait_for_function(
        "() => {"
        "  const badge = document.querySelector('#hooks-sync-status .badge');"
        "  return badge && (badge.textContent || '').includes('All hooks are in sync');"
        "}",
        timeout=5_000,
    )

    assert post_bodies == [
        {"allow_host_writes": False},
        {"allow_host_writes": True},
    ], f"Sync Now must probe first, then retry with host writes after confirm; got {post_bodies!r}"


def test_hooks_sync_scope_drift_aborts_before_host_write(page, mm_web_url: str) -> None:
    """Trust gate: if the target scope changes between the probe (which
    discloses the host targets) and the user's confirmation, the authorized
    write must NOT fire — the disclosed targets no longer match the scope
    being written. The flow aborts with a scope-changed toast and sends no
    ``allow_host_writes: true`` POST (TOCTOU guard, Codex review on PR #1114).
    """
    install_default_stubs(page)

    post_bodies: list[dict] = []

    def _handler(route):
        if route.request.method == "POST":
            post_bodies.append(json.loads(route.request.post_data or "{}"))
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(_needs_confirmation_payload("/fake/.claude/settings.json")),
            )
            return
        # GET (cold-mount + post-abort reload): always out_of_sync.
        route.fulfill(
            status=200, content_type="application/json", body=json.dumps(_OUT_OF_SYNC_GET)
        )

    # Broad glob so the post-abort reload GET against the *drifted* URL
    # (``?target_scope=user``) is stubbed too, not sent to a real backend.
    page.route("**/api/settings-sync**", _handler)

    goto_after_i18n_init(page, mm_web_url, lang="en")
    _open_hooks_sync(page)

    # Baseline: project_shared emits no query param, so the snapshot URL is
    # unscoped (``/api/settings-sync``).
    page.evaluate("() => { _ctxTargetScope = 'project_shared'; }")

    page.locator("#hooks-sync-btn").click()
    page.wait_for_function(
        "() => !document.getElementById('confirm-modal').hidden",
        timeout=2_000,
    )

    # Drift the scope while the modal is open: _hooksScopedUrl() now appends
    # ``?target_scope=user``, diverging from the snapshot taken at click time.
    page.evaluate("() => { _ctxTargetScope = 'user'; }")

    page.locator("#confirm-ok-btn").click()

    msg_el = page.wait_for_selector("#toast-container .toast.toast-error .toast-msg", timeout=3_000)
    assert "Sync target changed" in (msg_el.text_content() or ""), (
        "scope drift must surface the sync_scope_changed toast"
    )
    assert post_bodies == [{"allow_host_writes": False}], (
        f"Scope drift must abort before an allow_host_writes POST, got {post_bodies!r}"
    )


def test_hooks_sync_target_label_reflects_project_shared_scope(page, mm_web_url: str) -> None:
    """Issue #962: when ``target_scope: 'project_shared'`` is in the GET
    payload, the target label must use the project-shared variant
    (``Project (shared) target:``) — not the hardcoded
    ``User target:`` that the pre-fix code rendered for every
    scope.
    """
    install_default_stubs(page)

    in_sync_project_shared = {
        **_IN_SYNC_GET,
        "target_scope": "project_shared",
        "target_path": "/fake/proj/.claude/settings.json",
    }
    _stub_settings_sync(page, in_sync_project_shared)

    goto_after_i18n_init(page, mm_web_url, lang="en")
    _open_hooks_sync(page)

    label_el = page.locator("#hooks-sync-status .hooks-status-target")
    label_el.wait_for(state="attached", timeout=4_000)
    label_text = (label_el.text_content() or "").strip()

    assert "Project (shared) target:" in label_text, (
        f"project_shared scope must render its scope-specific label, got {label_text!r}"
    )
    assert "User target:" not in label_text, (
        f"project_shared scope must NOT render the User label, got {label_text!r}"
    )
    scope_attr = label_el.get_attribute("data-target-scope")
    assert scope_attr == "project_shared", (
        f"data-target-scope pin must echo the active scope, got {scope_attr!r}"
    )


def test_hooks_sync_needs_confirmation_surfaces_banner(page, mm_web_url: str) -> None:
    """Issue #962: if the POST response carries
    ``results[].status === 'needs_confirmation'`` (server-side trust
    gate triggered despite ``allow_host_writes: true``), the panel must
    render a warning banner naming the target path and must NOT show
    the success toast. Silent failure on this branch is what #962
    explicitly calls out.
    """
    install_default_stubs(page)
    post_count = {"n": 0}

    def _post(route):
        post_count["n"] += 1
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(_needs_confirmation_payload("/fake/.claude/settings.json")),
        )

    _stub_settings_sync(page, _OUT_OF_SYNC_GET, post_handler=_post)

    goto_after_i18n_init(page, mm_web_url, lang="en")
    _open_hooks_sync(page)

    page.locator("#hooks-sync-btn").click()
    page.wait_for_function(
        "() => !document.getElementById('confirm-modal').hidden",
        timeout=2_000,
    )
    with page.expect_request(
        lambda req: "/api/settings-sync" in req.url and req.method == "POST",
        timeout=4_000,
    ):
        page.locator("#confirm-ok-btn").click()

    # Banner must appear inside #hooks-sync-status with the title text.
    banner = page.locator("#hooks-sync-status .hooks-sync-needs-confirmation")
    banner.wait_for(state="attached", timeout=4_000)
    banner_text = banner.text_content() or ""
    assert "Host write requires confirmation" in banner_text, (
        f"needs_confirmation banner must surface the title key, got {banner_text!r}"
    )
    assert "/fake/.claude/settings.json" in banner_text, (
        f"needs_confirmation banner must list the refused target, got {banner_text!r}"
    )

    # The success toast must NOT have fired — silent failure 금지 (#962).
    # Toasts live under ``#toast-container`` with ``.toast-msg`` children
    # (app.js:987). A regression that drops the needs_confirmation branch
    # would fall through to ``showToast(t('settings.hooks.sync_success'))``.
    success_toasts = page.locator("#toast-container .toast-success .toast-msg")
    count = success_toasts.count()
    for i in range(count):
        msg = (success_toasts.nth(i).text_content() or "").strip()
        assert msg != "Sync completed", (
            f"needs_confirmation branch must NOT show the sync_success toast, "
            f"got toast text = {msg!r}"
        )


def test_hooks_sync_runtime_error_not_reported_as_success(page, mm_web_url: str) -> None:
    """ADR-0018 multi-runtime fan-out: a per-runtime ``error`` (or
    ``aborted``) result — e.g. Codex's ``.codex/hooks.json`` is malformed
    while Claude syncs fine — must surface an error toast and must NOT show
    the success toast. Pins the no-silent-failure branch PR1 added for the
    Codex/Gemini statuses (mirror of the needs_confirmation pin above).
    """
    install_default_stubs(page)
    post_count = {"n": 0}

    def _post(route):
        post_count["n"] += 1
        if post_count["n"] == 1:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(_needs_confirmation_payload("/fake/.claude/settings.json")),
            )
            return
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {
                    "results": [
                        {
                            "name": "claude_settings",
                            "status": "ok",
                            "reason": None,
                            "warnings": [],
                            "target": "/fake/.claude/settings.json",
                        },
                        {
                            "name": "codex_settings",
                            "status": "error",
                            "reason": "/fake/.codex/hooks.json is not valid JSON",
                            "warnings": [],
                            "target": "/fake/.codex/hooks.json",
                        },
                    ],
                    "duplicate_tier_warnings": [],
                }
            ),
        )

    _stub_settings_sync(page, _OUT_OF_SYNC_GET, post_handler=_post)

    goto_after_i18n_init(page, mm_web_url, lang="en")
    _open_hooks_sync(page)

    page.locator("#hooks-sync-btn").click()
    page.wait_for_function(
        "() => !document.getElementById('confirm-modal').hidden",
        timeout=2_000,
    )
    with page.expect_request(
        lambda req: "/api/settings-sync" in req.url and req.method == "POST",
        timeout=4_000,
    ):
        page.locator("#confirm-ok-btn").click()

    # An error toast must surface and name the failing runtime.
    err_toast = page.wait_for_selector("#toast-container .toast-error .toast-msg", timeout=4_000)
    err_text = (err_toast.text_content() or "").strip()
    assert "codex_settings" in err_text, (
        f"error toast must name the failing runtime, got {err_text!r}"
    )

    # The success toast must NOT have fired — silent failure 금지.
    success_toasts = page.locator("#toast-container .toast-success .toast-msg")
    for i in range(success_toasts.count()):
        msg = (success_toasts.nth(i).text_content() or "").strip()
        assert msg != "Sync completed", (
            f"a runtime error must NOT show the sync_success toast, got {msg!r}"
        )

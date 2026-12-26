/**
 * Health Watchdog panel — periodic check results and manual run.
 *
 * Depends on globals from app.js. Loaded AFTER app.js.
 */

// =====================================================================
// HEALTH WATCHDOG PANEL
// =====================================================================

function _wdDot(status) {
  const cls = status === 'ok' ? 'health-ok' : status === 'warning' ? 'health-slow' : 'health-down';
  return `<span class="health-dot ${cls}"></span>`;
}

function _wdLabel(status) {
  if (status === 'ok') return t('settings.watchdog.status_ok');
  if (status === 'warning') return t('settings.watchdog.status_warning');
  return t('settings.watchdog.status_critical');
}

function _hooksBucketLabel(bucket) {
  const map = {
    pending: 'settings.hooks.pending',
    synced: 'settings.hooks.synced',
    configured: 'settings.hooks.configured',
    'target-only': 'settings.hooks.target_only',
  };
  const key = map[bucket];
  return key ? t(key) : (bucket || '');
}

// ── Hooks Sync ──

// Flat registry of hook rules — entries are indexed by their position
// in the combined synced + pending lists rather than by
// ``event:matcher``. Claude Code allows multiple rules to share the
// same ``(event, matcher)`` pair (see ``settings_sync.py:128`` PR #844
// fix — the server preserves multiplicity), so an
// ``event:matcher``-keyed dict would silently collapse duplicates and
// both rows would resolve to the last rule's detail. The index-keyed
// shape is stable across re-renders within a single ``loadHooksSync``
// call and is the source of truth that the row's ``data-hook-key``
// references.
let _hooksRuleRegistry = [];
let _hooksSyncSeq = 0;
let _hooksLastSyncData = null;

function _hooksCurrentTargetScope() {
  if (typeof _ctxTargetScope === 'string') return _ctxTargetScope;
  return 'project_shared';
}

function _hooksCurrentProjectScope() {
  if (typeof _ctxActiveScopeId === 'string') return _ctxActiveScopeId;
  return '';
}

// Trampoline to context-gateway.js's ``_ctxErrDetail`` (which owns the #1210
// ``reason_code`` → i18n mapping). ``_ctxErrDetail`` is a hoisted top-level
// function declaration and this trampoline only runs inside async error
// handlers (long after both files have parsed), so it resolves regardless of
// <script> order. The fallback below — a plain string / ``.message`` extract —
// only matters if this file is loaded standalone (e.g. an isolated unit test).
function _hooksErrDetail(detail, fallback) {
  if (typeof _ctxErrDetail === 'function') return _ctxErrDetail(detail, fallback);
  if (typeof detail === 'string') return detail;
  if (detail && typeof detail === 'object' && typeof detail.message === 'string') return detail.message;
  return fallback;
}

// A Gate A refusal of the canonical .memtomem/settings.json (#3343) arrives as a
// 422 whose top-level ``reason_code`` is ``privacy_blocked`` (sync and resolve),
// or as a per-target result row carrying the same code when the canonical
// changed mid-sync. Show the localized hint; the server's text is English only.
function _hooksIsPrivacyBlocked(obj) {
  return !!obj && obj.reason_code === 'privacy_blocked';
}

function _hooksScopedUrl(path) {
  if (typeof _ctxWithTargetScope === 'function') {
    return _ctxWithTargetScope(path);
  }
  return path;
}

// rank 11: the active-project + tier controls for the Hooks section moved to the
// shared gateway header bar (``_ctxRenderControlBar()`` in loadHooksSync), which
// supersedes rank 22 (#1220). That PR had kept the controls in-section, wrapped
// in a labeled caption row; once they are hoisted out there is nothing left in
// the section to wrap, so the in-section wrapper helper, its CSS, its i18n
// caption key, and its a11y pins are removed (see test_web_a11y.py). The tier
// still scopes which canonical settings.json is read/synced — that function is
// preserved, just driven from the shared bar. The former per-section project /
// tier control emitters are gone with the move.

function _renderHookRuleDetail(key, contentEl) {
  const idx = Number(key);
  const entry = Number.isInteger(idx) ? _hooksRuleRegistry[idx] : undefined;
  const panel = contentEl.querySelector('#hooks-rule-detail');
  if (!panel || !entry) return;

  const rule = entry.rule || {};
  const label = entry.matcher ? `${entry.event}:${entry.matcher}` : entry.event;
  // Claude Code's rule format: top-level ``matcher`` + ``hooks`` array
  // of command entries, each with ``type`` / ``command`` / optional
  // ``timeout`` / etc. Render the union so the user can see exactly
  // what the hook will execute.
  const hooks = Array.isArray(rule.hooks) ? rule.hooks : [];

  function _row(label, value) {
    if (value === undefined || value === null || value === '') return '';
    return `<div class="hooks-rule-detail-row">`
      + `<span class="hooks-rule-detail-label">${escapeHtml(label)}</span>`
      + `<span class="hooks-rule-detail-value">${escapeHtml(String(value))}</span>`
      + `</div>`;
  }

  let html = `<div class="hooks-rule-detail-header">`;
  html += `<strong>${escapeHtml(label)}</strong>`;
  const badgeClass = entry._bucket === 'pending'
    ? 'badge-warning'
    : (entry._bucket === 'configured' || entry._bucket === 'target-only')
      ? 'badge-muted'
      : 'badge-success';
  html += `<span class="badge ${badgeClass}">${escapeHtml(_hooksBucketLabel(entry._bucket))}</span>`;
  html += `</div>`;
  html += `<div class="hooks-rule-detail-inner">`;
  html += _row(t('settings.hooks.detail.event'), entry.event);
  html += _row(t('settings.hooks.detail.matcher'), entry.matcher);
  for (const h of hooks) {
    html += _row(t('settings.hooks.detail.type'), h.type);
    html += _row(t('settings.hooks.detail.command'), h.command);
    if (h.timeout !== undefined && h.timeout !== null && h.timeout !== '') {
      html += _row(t('settings.hooks.detail.timeout'), h.timeout);
    }
  }
  html += `<div class="hooks-rule-detail-row">`;
  html += `<span class="hooks-rule-detail-label">${escapeHtml(t('settings.hooks.detail.rule_json'))}</span>`;
  html += `<pre class="hooks-rule-detail-json">${escapeHtml(JSON.stringify(rule, null, 2))}</pre>`;
  html += `</div>`;
  if (entry._bucket === 'configured' || entry._bucket === 'target-only') {
    html += `<div class="hooks-rule-detail-actions">`;
    html += `<button class="btn-sm btn-secondary hooks-rule-promote-btn" data-action="promote" data-hook-key="${escapeHtml(key)}">${escapeHtml(t('settings.hooks.promote_btn'))}</button>`;
    html += `<button class="btn-sm btn-danger hooks-rule-delete-btn" data-action="delete" data-hook-key="${escapeHtml(key)}">${escapeHtml(t('settings.hooks.delete_btn'))}</button>`;
    html += `</div>`;
    html += `<div class="hooks-rule-edit-hint">${escapeHtml(t('settings.hooks.edit_unavailable_v1_hint', { path: _hooksLastSyncData?.target_path || '' }))}</div>`;
  }
  html += `</div>`;

  panel.innerHTML = html;
  panel.hidden = false;
  panel.setAttribute('data-hook-key', key);
  contentEl.querySelectorAll('.hooks-rule-row').forEach(r => {
    r.classList.toggle('active', r.dataset.hookKey === String(key));
  });
  if (typeof panel.scrollIntoView === 'function') {
    try { panel.scrollIntoView({ behavior: 'smooth', block: 'nearest' }); } catch { /* ignore */ }
  }
}

function _hooksRuleActionPayload(entry, confirmPrivateToShared) {
  const data = _hooksLastSyncData || {};
  return {
    event: entry.event || '',
    matcher: entry.matcher || '',
    rule_index: entry.rule_index,
    rule_hash: entry.rule_hash,
    target_mtime_ns: data.target_mtime_ns ?? null,
    canonical_mtime_ns: data.canonical_mtime_ns ?? null,
    confirm_private_to_shared: !!confirmPrivateToShared,
  };
}

function _hooksIsPrivateTargetScope() {
  const scope = _hooksLastSyncData?.target_scope || _hooksCurrentTargetScope();
  return scope === 'user' || scope === 'project_local';
}

async function _hooksFetchSyncData() {
  const headers = { 'Content-Type': 'application/json' };
  const res = await csrfFetch(_hooksScopedUrl('/api/settings-sync'), { method: 'GET', headers });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(_hooksErrDetail(err.detail, `Request failed: ${res.status}`));
  }
  return res.json();
}

async function _hooksPostRuleAction(action, entry, confirmPrivateToShared) {
  const headers = { 'Content-Type': 'application/json' };
  const res = await csrfFetch(_hooksScopedUrl(`/api/context/settings/rules/${action}`), {
    method: 'POST',
    headers,
    body: JSON.stringify(_hooksRuleActionPayload(entry, confirmPrivateToShared)),
  });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    // Stale-write aborts arrive as HTTP 409 with a status-keyed envelope
    // ({status: 'aborted', reason, ...}) — pass them through to the callers'
    // result.status handling. Any other failure (incl. the sync-eligibility
    // write-guard's 409, whose body is {detail: {reason_code, ...}} with no
    // status key) keeps throwing so its localized detail mapping renders.
    if (res.status === 409 && typeof body.status === 'string') {
      return body;
    }
    throw new Error(_hooksErrDetail(body.detail, `Request failed: ${res.status}`));
  }
  return body;
}

async function _confirmHooksPromote(count, label) {
  const privateTarget = _hooksIsPrivateTargetScope();
  const targetPath = _hooksLastSyncData?.target_path || '';
  const title = count > 1
    ? t('settings.hooks.promote_all_btn')
    : t('settings.hooks.promote_btn');
  const message = count > 1
    ? t(
      privateTarget
        ? 'settings.hooks.promote_all_confirm_private'
        : 'settings.hooks.promote_all_confirm',
      { count, path: targetPath },
    )
    : t(
      privateTarget
        ? 'settings.hooks.promote_confirm_private'
        : 'settings.hooks.promote_confirm',
      { label, path: targetPath },
    );
  const choice = await showConfirm({
    title,
    message,
    confirmText: t('settings.hooks.promote_btn'),
    extraOption: {
      id: 'delete_original',
      label: t('settings.hooks.promote_delete_original_option'),
      defaultChecked: false,
    },
  });
  if (typeof choice === 'boolean') {
    return { ok: choice, deleteOriginal: false };
  }
  return {
    ok: !!choice?.ok,
    deleteOriginal: !!choice?.extras?.delete_original,
  };
}

function _findMatchingTargetRule(data, entry) {
  const rows = Array.isArray(data?.target_hooks?.configured)
    ? data.target_hooks.configured
    : [];
  return rows.find(row =>
    row.event === entry.event
    && (row.matcher || '') === (entry.matcher || '')
    && row.rule_hash === entry.rule_hash,
  );
}

async function _deleteOriginalAfterPromote(entry) {
  const latest = await _hooksFetchSyncData();
  _hooksLastSyncData = latest;
  const current = _findMatchingTargetRule(latest, entry);
  if (!current) {
    return { status: 'ok', reason: t('settings.hooks.original_already_removed') };
  }
  return _hooksPostRuleAction('delete', current, false);
}

async function _handleHooksRuleAction(action, key, btn) {
  const idx = Number(key);
  const entry = Number.isInteger(idx) ? _hooksRuleRegistry[idx] : undefined;
  if (!entry) return;
  const label = entry.matcher ? `${entry.event}:${entry.matcher}` : entry.event;

  if (action === 'delete') {
    const ok = await showConfirm({
      title: t('settings.hooks.delete_btn'),
      message: t('settings.hooks.delete_confirm', { label }),
      confirmText: t('common.delete'),
    });
    if (!ok) return;
  } else if (action === 'promote') {
    const choice = await _confirmHooksPromote(1, label);
    if (!choice.ok) return;
    entry._deleteOriginalAfterPromote = choice.deleteOriginal;
  }

  btnLoading(btn, true);
  try {
    let result = await _hooksPostRuleAction(action, entry, _hooksIsPrivateTargetScope());
    if (result.status === 'needs_confirmation' && action === 'promote') {
      // Defensive fallback for older clients or unexpected scope changes:
      // the normal promote path already asks once before the request.
      result = await _hooksPostRuleAction(action, entry, true);
    }

    if (result.status === 'ok') {
      if (action === 'promote' && entry._deleteOriginalAfterPromote) {
        let deleteError = null;
        try {
          const deleted = await _deleteOriginalAfterPromote(entry);
          if (deleted.status === 'ok') {
            showToast(t('settings.hooks.promote_delete_success'));
          } else {
            showToast(deleted.reason || t('settings.hooks.promote_delete_partial'), 'warning');
          }
        } catch (err) {
          // Promote has already succeeded, even if the read/delete step fails.
          showToast(t('settings.hooks.promote_delete_partial'), 'warning');
          deleteError = err;
        }
        await loadHooksSync();
        if (deleteError) showToast(deleteError.message || t('toast.request_failed'), 'error');
        return;
      }
      showToast(
        result.reason || t('settings.hooks.rule_action_success'),
        result.idempotent ? 'info' : 'success',
      );
      loadHooksSync();
      return;
    }
    if (result.status === 'conflict') {
      showToast(result.reason || t('settings.hooks.promote_conflict'), 'warning');
      loadHooksSync();
      return;
    }
    if (result.status === 'aborted') {
      showToast(result.reason || t('settings.hooks.rule_action_stale'), 'error');
      loadHooksSync();
      return;
    }
    showToast(result.reason || t('toast.unexpected_response'), 'error');
  } catch (err) {
    showToast(err.message || t('toast.request_failed'), 'error');
  } finally {
    btnLoading(btn, false);
  }
}

async function _handleHooksPromoteAll(btn) {
  const entries = _hooksRuleRegistry.filter(entry => entry._bucket === 'target-only');
  if (!entries.length) return;
  const choice = await _confirmHooksPromote(entries.length, '');
  if (!choice.ok) return;

  btnLoading(btn, true);
  const summary = { saved: 0, deleted: 0, conflicts: 0, aborted: 0, failed: 0 };
  const deleteQueue = [];
  let recoveryError = null;
  try {
    for (const entry of entries) {
      try {
        let result = await _hooksPostRuleAction('promote', entry, _hooksIsPrivateTargetScope());
        if (result.status === 'needs_confirmation') {
          result = await _hooksPostRuleAction('promote', entry, true);
        }
        if (result.status === 'ok') {
          summary.saved += 1;
          if (choice.deleteOriginal) deleteQueue.push(entry);
          // Each successful promote rewrites .memtomem/settings.json; refresh
          // mtimes so the next iteration's freshness check doesn't abort.
          if (_hooksLastSyncData) {
            if (result.canonical_mtime_ns != null) {
              _hooksLastSyncData.canonical_mtime_ns = result.canonical_mtime_ns;
            }
            if (result.target_mtime_ns != null) {
              _hooksLastSyncData.target_mtime_ns = result.target_mtime_ns;
            }
          }
        } else if (result.status === 'conflict') {
          summary.conflicts += 1;
        } else if (result.status === 'aborted') {
          summary.aborted += 1;
        } else {
          summary.failed += 1;
        }
      } catch (err) {
        if (err.name === 'CsrfRecoveryError') {
          recoveryError = err;
          summary.failed += 1;
          break; // Stop writes, but still report partial results and refresh the list.
        }
        summary.failed += 1;
      }
    }

    for (const entry of recoveryError ? [] : deleteQueue) {
      try {
        const deleted = await _deleteOriginalAfterPromote(entry);
        if (deleted.status === 'ok') summary.deleted += 1;
        else summary.failed += 1;
      } catch (err) {
        if (err.name === 'CsrfRecoveryError') {
          recoveryError = err;
          summary.failed += 1;
          break; // Stop writes, but still report partial results and refresh the list.
        }
        summary.failed += 1;
      }
    }

    const tone = summary.conflicts || summary.aborted || summary.failed ? 'warning' : 'success';
    if (!recoveryError || summary.saved || summary.deleted) {
      let message = t('settings.hooks.promote_all_result', summary);
      const remainingOriginals = deleteQueue.length - summary.deleted;
      if (recoveryError && remainingOriginals > 0) {
        message += ' ' + t('settings.hooks.promote_all_remaining_originals', { count: remainingOriginals });
      }
      showToast(message, tone);
    }
    await loadHooksSync();
    if (recoveryError) showToast(recoveryError.message, 'error');
  } finally {
    btnLoading(btn, false);
  }
}

// ADR-0010 §3/§4 read-only banner: memtomem-managed hook entries duplicated
// across non-active tiers (#1247 id 32). Renders ONLY from GET
// /api/settings-sync payloads — the POST response also carries
// ``duplicate_tier_warnings`` but lacks ``target_scope`` (the ``--to=`` hint
// source), and every POST success path already re-runs loadHooksSync(),
// whose GET repaints this. Wording mirrors the CLI's ``format_warning``
// (context/settings_doctor.py) per the sibling hint-parity convention.
function _renderHooksDuplicateBanner(data) {
  const el = qs('hooks-duplicate-banner');
  if (!el) return;
  const dups = Array.isArray(data && data.duplicate_tier_warnings)
    ? data.duplicate_tier_warnings
    : [];
  if (!dups.length) {
    el.innerHTML = '';
    el.hidden = true;
    return;
  }
  const active = escapeHtml(typeof data.target_scope === 'string' ? data.target_scope : '');
  const rows = dups.map(dup => {
    const tier = escapeHtml(dup.tier || '');
    const path = escapeHtml(dup.path || '');
    const count = Array.isArray(dup.entries) ? dup.entries.length : 0;
    const cmd = `<code>mm context settings-migrate --from=${tier} --to=${active}</code>`;
    const key = count === 1
      ? 'settings.hooks.duplicate_banner_one'
      : 'settings.hooks.duplicate_banner_many';
    let text = t(key, { count: String(count), tier, path, cmd, active });
    if (text === key) {
      // Cold-boot fallback: the locale fetch may still be in flight, in which
      // case t() echoes the key — render the EN literal instead (same shape
      // as the B10 fan-out annotation fix).
      text = count === 1
        ? `1 memtomem-managed hook entry already exists in the ${tier} target (${path}) — run ${cmd} to move it. Active target: ${active}.`
        : `${count} memtomem-managed hook entries already exist in the ${tier} target (${path}) — run ${cmd} to move them. Active target: ${active}.`;
    }
    return `<div class="hooks-duplicate-banner-row">${text}</div>`;
  }).join('');
  el.innerHTML = rows;
  el.hidden = false;
}

// #1983 validation banner: canonical rules the sync DROPS (server-worded
// ``matcher_warnings``, the fan-out's exact text) plus target rules the diff
// skips as malformed (``target_hooks.malformed`` rows). Without this the
// panel silently hides a rule the user just authored — a canonical whose only
// rule is malformed rendered as a plain "no hooks" with Sync Now disabled and
// no path to the warning a POST would have shown.
function _renderHooksMatcherBanner(data) {
  const el = qs('hooks-matcher-banner');
  if (!el) return;
  const warnings = Array.isArray(data && data.matcher_warnings) ? data.matcher_warnings : [];
  const malformed = Array.isArray(data && data.target_hooks && data.target_hooks.malformed)
    ? data.target_hooks.malformed
    : [];
  if (!warnings.length && !malformed.length) {
    el.innerHTML = '';
    el.hidden = true;
    return;
  }
  const rows = warnings.map(w =>
    `<div class="hooks-matcher-banner-row">${escapeHtml(w)}</div>`
  ).concat(malformed.map(row => {
    const event = escapeHtml(row.event || '');
    const type = escapeHtml(row.matcher_type || '');
    const ck = row.owned
      ? 'settings.hooks.malformed_target_owned'
      : 'settings.hooks.malformed_target_user';
    let consequence = t(ck);
    if (consequence === ck) {
      consequence = row.owned
        ? 'the next sync removes this memtomem-managed rule.'
        : 'Claude Code will never fire it; fix the matcher by hand.';
    }
    const key = 'settings.hooks.malformed_target_row';
    let text = t(key, { event, type, consequence });
    if (text === key) {
      // Cold-boot fallback while the locale fetch is in flight (same shape as
      // the duplicate-tier banner above).
      text = `Target rule under "${event}" has a non-string matcher (${type}) — ${consequence}`;
    }
    return `<div class="hooks-matcher-banner-row">${text}</div>`;
  })).join('');
  el.innerHTML = rows;
  el.hidden = false;
}

// #2644 unverified-settings banner: settings files that exist but no check
// could read (invalid JSON, not an object, or under a directory without
// search permission), from the GET payload's ``unscanned_settings``. Without
// it a tier the duplicate check skipped vanished from the panel. Wording
// mirrors the CLI's ``format_unscanned_settings_warning``
// (context/settings_doctor.py); ``reason`` is the server's fixed vocabulary
// and stays as sent.
function _renderHooksUnscannedBanner(data) {
  const el = qs('hooks-unscanned-banner');
  if (!el) return;
  const rows = Array.isArray(data && data.unscanned_settings) ? data.unscanned_settings : [];
  if (!rows.length) {
    el.innerHTML = '';
    el.hidden = true;
    return;
  }
  // Plain text throughout (``textContent``): neither a field nor the locale
  // template around it is read as markup.
  el.replaceChildren(...rows.map(row => {
    const path = String(row.path || '');
    const reason = String(row.reason || '');
    const tier = String(row.tier || '');
    const key = row.tier
      ? 'settings.hooks.unscanned_target_row'
      : 'settings.hooks.unscanned_canonical_row';
    let text = t(key, { tier, path, reason });
    if (text === key) {
      // Cold-boot fallback while the locale fetch is in flight (same shape as
      // the duplicate-tier banner above).
      text = row.tier
        ? `${tier} target file (${path}) was not checked: ${reason}. Hook duplicates, matchers and commands in it are unverified.`
        : `Canonical settings file (${path}) was not checked: ${reason}. Hook duplicates, matchers and commands in it are unverified.`;
    }
    const div = document.createElement('div');
    div.className = 'hooks-duplicate-banner-row';
    div.textContent = text;
    return div;
  }));
  el.hidden = false;
}

async function loadHooksSync() {
  const seq = ++_hooksSyncSeq;
  const statusEl = qs('hooks-sync-status');
  const contentEl = qs('hooks-sync-content');
  panelLoading(contentEl);
  // Clear the duplicate-tier banner before ANY await: a tier/project switch
  // whose reload then fails must not leave the previous scope's banner (and
  // its now-wrong ``--to=`` hint) on screen (Codex impl-gate catch). The
  // success path repaints it from the fresh GET payload below. Deliberately
  // does NOT null ``_hooksLastSyncData`` — that cache also feeds the rule
  // actions' mtime staleness tokens (``_hooksRuleActionPayload``), and
  // nulling it mid-reload would let a concurrent rule click bypass the
  // stale-write gate.
  _renderHooksDuplicateBanner(null);
  _renderHooksMatcherBanner(null);
  _renderHooksUnscannedBanner(null);
  const requestedScope = _hooksCurrentTargetScope();
  let requestedProjectScope = _hooksCurrentProjectScope();
  if (typeof _ctxFetchProjectsData === 'function') {
    try {
      const result = await _ctxFetchProjectsData({ targetScope: requestedScope });
      // Bail before BOTH the shared-cache commit AND the status-control render
      // below if this load was superseded mid-fetch: an older load must neither
      // clobber a newer one's cache / active scope (#1194) nor repaint the
      // ``hooks-sync-status`` controls over the newer render. Mirrors the
      // early-return guard every other projects-fetch caller uses. The project
      // switcher render below reads ``_ctxProjectsCache`` via
      // ``_ctxProjectControls``, so a current load must commit before it.
      if (seq !== _hooksSyncSeq || requestedScope !== _hooksCurrentTargetScope()
        || requestedProjectScope !== _hooksCurrentProjectScope()) return;
      _ctxCommitProjects(result);
    } catch (err) {
      requestedProjectScope = _hooksCurrentProjectScope();
      if (seq !== _hooksSyncSeq || requestedScope !== _hooksCurrentTargetScope()
        || requestedProjectScope !== _hooksCurrentProjectScope()) return;
      contentEl.innerHTML = emptyState('', 'Failed to load projects', err.message);
      return;
    }
  }
  requestedProjectScope = _hooksCurrentProjectScope();
  // rank 11: the active-project + tier controls live in the shared gateway
  // header bar (``#ctx-control-bar``), not in this section's status row. Projects
  // are already committed above, so paint the bar for hooks-sync now and leave
  // the status row for the badge + target line painted post-fetch.
  statusEl.innerHTML = '';
  // Paint the shared header bar (self-sources from the active section, so a
  // stale hooks load that lands after a section switch won't hijack it).
  if (typeof _ctxRenderControlBar === 'function') _ctxRenderControlBar();

  try {
    const res = await fetch(_hooksScopedUrl('/api/settings-sync'));
    if (seq !== _hooksSyncSeq || requestedScope !== _hooksCurrentTargetScope()
      || requestedProjectScope !== _hooksCurrentProjectScope()) return;
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(_hooksErrDetail(err.detail, `Request failed: ${res.status}`));
    }
    const data = await res.json();
    if (
      seq !== _hooksSyncSeq
      || requestedScope !== _hooksCurrentTargetScope()
      || requestedProjectScope !== _hooksCurrentProjectScope()
    ) return;
    _hooksLastSyncData = data;

    // Status badge
    const badges = {
      in_sync: { cls: 'badge-success', text: t('settings.hooks.in_sync') },
      out_of_sync: { cls: 'badge-warning', text: t('settings.hooks.pending_count', { count: data.hooks?.pending?.length || 0 }) },
      conflicts: { cls: 'badge-danger', text: `${data.hooks?.conflicts?.length || 0} ${t('settings.hooks.conflicts')}` },
      no_hooks: { cls: 'badge-muted', text: t('settings.hooks.no_hooks') },
      no_source: { cls: 'badge-muted', text: t('settings.hooks.no_source') },
      error: { cls: 'badge-danger', text: data.error || 'Error' },
    };
    const badge = badges[data.status] || badges.error;
    // Scope-aware target label (issue #962). Old payloads (or any future
    // scope name without a specific key) fall back to the generic
    // ``target_label``. ``t()`` echoes the key when no translation is
    // registered, so detect that and fall back rather than rendering the
    // raw key text.
    const scope = data.target_scope;
    const scopeKey = scope ? `settings.hooks.target_label_${scope}` : null;
    const translated = scopeKey ? t(scopeKey) : null;
    const targetLabel = translated && translated !== scopeKey
      ? translated
      : t('settings.hooks.target_label');
    // In ``no_source`` state the canonical file does not exist, so the
    // target path is irrelevant — the badge already names the condition
    // ("No .memtomem/settings.json found"). Suppress the target line so
    // the empty-state hint doesn't compete with a leftover scope label
    // (PR D follow-up). ``error`` state still shows it because the
    // target path is often what the user needs to inspect.
    const showTarget = !!data.target_path && data.status !== 'no_source';
    // rank 11: controls are in the shared header bar (already painted pre-fetch
    // and unaffected by this settings-sync fetch), so the status row now holds
    // only the badge + target line.
    statusEl.innerHTML =
      `<span class="badge ${badge.cls}">${escapeHtml(badge.text)}</span>`
      + (showTarget
        ? `<div class="hooks-status-target" data-target-scope="${escapeHtml(scope || '')}">${escapeHtml(targetLabel)} <code>${escapeHtml(data.target_path)}</code></div>`
        : '');
    _renderHooksDuplicateBanner(data);
    _renderHooksMatcherBanner(data);
    _renderHooksUnscannedBanner(data);

    // Sync Now is only meaningful when a canonical source exists and has
    // at least one hook rule. Disable the button for empty sources so a
    // no-op cannot look like a successful hook sync.
    const syncBtn = document.getElementById('hooks-sync-btn');
    if (syncBtn) {
      const isNoSource = data.status === 'no_source';
      const isNoHooks = data.status === 'no_hooks';
      // Proactively disable Sync Now when the active project is sync-ineligible
      // (paused / not enrolled) — the backend 409s such a settings-sync push
      // (#1210). Mirror the backend's tier exemption: only project-tier writes
      // are gated. ``resolve_writable_scope_root`` skips ``target_scope ==
      // 'user'`` (the user tier writes global ~/.claude, NOT the project
      // runtime), so a user-tier sync must stay enabled even when the active
      // project is paused — otherwise we'd block a write the backend allows and
      // show a misleading "resume on the Projects board" tooltip. ``typeof``
      // guards keep the watchdog fail-open when context-gateway.js's
      // helpers/cache aren't loaded (standalone unit test) → button stays enabled
      // → the §2b error handler catches any 409. A server-cwd active scope DOES
      // match the cache but ``_ctxScopeSyncEligible`` reports it eligible, so it
      // stays enabled too.
      const _hScope = (typeof _ctxProjectsCache !== 'undefined'
        ? (_ctxProjectsCache || []).find(
            s => s && !s.missing && s.scope_id === _hooksCurrentProjectScope())
        : null);
      const _hIneligible = _hooksCurrentTargetScope() !== 'user'
        && !!_hScope
        && typeof _ctxScopeSyncEligible === 'function'
        && !_ctxScopeSyncEligible(_hScope);
      syncBtn.disabled = isNoSource || isNoHooks || _hIneligible;
      if (isNoSource) {
        syncBtn.setAttribute('data-no-source', 'true');
        syncBtn.removeAttribute('data-no-hooks');
        syncBtn.removeAttribute('data-sync-ineligible');
        syncBtn.title = t('settings.hooks.sync_now_disabled_no_source');
      } else if (isNoHooks) {
        syncBtn.removeAttribute('data-no-source');
        syncBtn.setAttribute('data-no-hooks', 'true');
        syncBtn.removeAttribute('data-sync-ineligible');
        syncBtn.title = t('settings.hooks.sync_now_disabled_no_hooks');
      } else if (_hIneligible) {
        const k = (typeof _ctxScopeIsEnrolled === 'function' && _ctxScopeIsEnrolled(_hScope))
          ? 'settings.ctx.matrix_sync_paused_title'
          : 'settings.ctx.matrix_sync_not_enrolled_title';
        syncBtn.removeAttribute('data-no-source');
        syncBtn.removeAttribute('data-no-hooks');
        syncBtn.setAttribute('data-sync-ineligible', k);
        syncBtn.title = t(k);
      } else {
        syncBtn.removeAttribute('data-no-source');
        syncBtn.removeAttribute('data-no-hooks');
        syncBtn.removeAttribute('data-sync-ineligible');
        syncBtn.title = t('settings.hooks.sync_now_tooltip');
      }
    }

    const hasTargetConfigured = Array.isArray(data.target_hooks?.configured)
      && data.target_hooks.configured.length > 0;
    if ((data.status === 'no_source' && !hasTargetConfigured) || data.status === 'error') {
      // Status badge above already names the condition — keep the body to
      // a single actionable line so the same string isn't echoed twice.
      contentEl.innerHTML = emptyState(
        '',
        data.status === 'no_source'
          ? t('settings.hooks.no_source_hint')
          : t('settings.hooks.error_hint'),
      );
      return;
    }

    let html = '';

    function _ruleLabel(item) {
      return item.matcher ? `${item.event}:${item.matcher}` : item.event;
    }

    // Build a flat registry of every clickable rule. Index-based keys
    // preserve duplicates (Claude Code allows multiple rules to share
    // the same ``event:matcher`` pair — see ``settings_sync.py:128``).
    // Each row caches its index in ``data-hook-key``; the click
    // handler reads the index, not the label, so two rows that share a
    // label still surface the right entry.
    _hooksRuleRegistry = [];
    const _pendingKeys = [];
    const _syncedKeys = [];
    const _configuredKeys = [];
    for (const p of data.hooks.pending) {
      _pendingKeys.push(String(_hooksRuleRegistry.length));
      _hooksRuleRegistry.push({ ...p, _bucket: 'pending' });
    }
    for (const s of data.hooks.synced) {
      _syncedKeys.push(String(_hooksRuleRegistry.length));
      _hooksRuleRegistry.push({ ...s, _bucket: 'synced' });
    }
    const targetConfigured = Array.isArray(data.target_hooks?.configured)
      ? data.target_hooks.configured
      : [];
    const targetOnlyRows = Array.isArray(data.target_hooks?.target_only)
      ? data.target_hooks.target_only
      : [];
    const targetOnlyKeys = new Set(targetOnlyRows.map(row =>
      `${row.event || ''}\u0000${row.matcher || ''}\u0000${JSON.stringify(row.rule || {})}`,
    ));
    function _targetRuleKey(row) {
      return `${row.event || ''}\u0000${row.matcher || ''}\u0000${JSON.stringify(row.rule || {})}`;
    }
    for (const row of targetConfigured) {
      _configuredKeys.push(String(_hooksRuleRegistry.length));
      _hooksRuleRegistry.push({
        ...row,
        _bucket: targetOnlyKeys.has(_targetRuleKey(row)) ? 'target-only' : 'configured',
      });
    }

    // Conflicts
    if (data.hooks.conflicts.length) {
      html += `<h3 class="hooks-section-title">${escapeHtml(t('settings.hooks.conflicts'))}</h3>`;
      for (const c of data.hooks.conflicts) {
        const label = _ruleLabel(c);
        const oldText = JSON.stringify(c.existing, null, 2);
        const newText = JSON.stringify(c.proposed, null, 2);
        const ops = diffLines(oldText, newText);
        // Carry the exact rule identity (issue #1112) so resolving the Nth
        // same-matcher conflict updates the Nth target row, not the first.
        // Absent on legacy payloads → the resolve POST falls back to
        // label-only first-match.
        const idAttrs = (c.target_rule_index != null && c.target_rule_hash != null)
          ? ` data-rule-index="${escapeHtml(String(c.target_rule_index))}"`
            + ` data-rule-hash="${escapeHtml(c.target_rule_hash)}"`
            + ` data-proposed-hash="${escapeHtml(c.proposed_hash || '')}"`
          : '';
        html += `<div class="hooks-sync-card hooks-sync-conflict" data-event="${escapeHtml(c.event)}" data-matcher="${escapeHtml(c.matcher || '')}"${idAttrs}>
          <div class="hooks-sync-card-header">
            <strong>${escapeHtml(label)}</strong>
            <button class="btn-sm btn-primary hooks-resolve-btn"
              data-i18n="settings.hooks.use_proposed">${t('settings.hooks.use_proposed')}</button>
          </div>
          <div class="diff-view">${renderDiff(ops)}</div>
        </div>`;
      }
    }

    // Pending — rows are clickable so the per-rule detail panel reveals
    // the full rule body (event / matcher / command / type / timeout /
    // raw JSON). The pre-rendered ``hooks-sync-preview`` block is gone —
    // power users get the same info via Click → Rule JSON.
    if (data.hooks.pending.length) {
      html += `<h3 class="hooks-section-title">${escapeHtml(t('settings.hooks.pending'))}</h3>`;
      data.hooks.pending.forEach((p, i) => {
        const label = _ruleLabel(p);
        const key = _pendingKeys[i];
        html += `<div class="hooks-sync-card hooks-rule-row" data-hook-key="${escapeHtml(key)}" tabindex="0" role="button">
          <div class="hooks-sync-card-header"><strong>${escapeHtml(label)}</strong>
            <span class="badge badge-warning">${escapeHtml(t('settings.hooks.will_be_added'))}</span></div>
        </div>`;
      });
    }

    // Synced — rows are clickable so the per-rule detail panel reveals
    // the full rule body (PR #968). The section ``<h3>`` is dropped when
    // the entire panel is in_sync (PR #966) because the badge above
    // already says "All hooks are in sync"; keep the heading when mixed
    // state (conflicts/pending alongside synced) makes the section
    // separator load-bearing.
    if (data.hooks.synced.length) {
      if (data.status !== 'in_sync') {
        html += `<h3 class="hooks-section-title">${escapeHtml(t('settings.hooks.synced'))}</h3>`;
      }
      html += '<div class="hooks-synced-list text-muted">';
      data.hooks.synced.forEach((s, i) => {
        const label = _ruleLabel(s);
        const key = _syncedKeys[i];
        html += `<div class="hooks-rule-row hooks-rule-row--synced" data-hook-key="${escapeHtml(key)}" tabindex="0" role="button">${escapeHtml(label)}</div>`;
      });
      html += '</div>';
    }

    if (targetConfigured.length) {
      const targetOnlyCount = targetConfigured.filter(row => targetOnlyKeys.has(_targetRuleKey(row))).length;
      html += '<div class="hooks-section-header">';
      html += '<h3 class="hooks-section-title">' + t('settings.hooks.configured') + '</h3>';
      if (targetOnlyCount) {
        html += `<button class="btn-sm btn-primary hooks-promote-all-btn">${escapeHtml(t('settings.hooks.promote_all_btn'))} (${targetOnlyCount})</button>`;
      }
      html += '</div>';
      html += '<div class="hooks-synced-list text-muted">';
      targetConfigured.forEach((row, i) => {
        const label = _ruleLabel(row);
        const key = _configuredKeys[i];
        const targetOnly = targetOnlyKeys.has(_targetRuleKey(row));
        html += `<div class="hooks-rule-row hooks-rule-row--configured" data-hook-key="${escapeHtml(key)}" tabindex="0" role="button">`
          + `${escapeHtml(label)}`
          + (targetOnly ? ` <span class="badge badge-muted">${escapeHtml(t('settings.hooks.target_only'))}</span>` : '')
          + `</div>`;
      });
      html += '</div>';
    }

    // Shared per-rule detail panel — empty until a row is clicked.
    if (data.hooks.synced.length || data.hooks.pending.length || targetConfigured.length) {
      html += `<div id="hooks-rule-detail" class="hooks-rule-detail" hidden></div>`;
    }

    if (!html) {
      if (data.status === 'no_hooks') {
        html = emptyState('', t('settings.hooks.no_hooks'), t('settings.hooks.no_hooks_hint'));
      } else {
        html = emptyState('', t('settings.hooks.in_sync'), t('settings.hooks.no_hooks_defined'));
      }
    }

    contentEl.innerHTML = html;

    // Per-rule detail click handler (#962). Synced + pending rows surface
    // the full rule body inline; conflict cards already render their own
    // diff view as the effective detail and are intentionally skipped here.
    contentEl.querySelectorAll('.hooks-rule-row').forEach(row => {
      const handler = () => _renderHookRuleDetail(row.dataset.hookKey, contentEl);
      row.addEventListener('click', handler);
      row.addEventListener('keydown', evt => {
        if (evt.key === 'Enter' || evt.key === ' ') {
          evt.preventDefault();
          handler();
        }
      });
    });

    if (!contentEl._hooksRuleActionWired) {
      contentEl.addEventListener('click', evt => {
        const bulkBtn = evt.target.closest?.('.hooks-promote-all-btn');
        if (bulkBtn) {
          evt.preventDefault();
          evt.stopPropagation();
          _handleHooksPromoteAll(bulkBtn);
          return;
        }
        const btn = evt.target.closest?.('.hooks-rule-promote-btn, .hooks-rule-delete-btn');
        if (!btn) return;
        evt.preventDefault();
        evt.stopPropagation();
        _handleHooksRuleAction(btn.dataset.action, btn.dataset.hookKey, btn);
      });
      contentEl._hooksRuleActionWired = true;
    }

    // Resolve buttons
    contentEl.querySelectorAll('.hooks-resolve-btn').forEach(btn => {
      btn.addEventListener('click', async () => {
        const card = btn.closest('.hooks-sync-card');
        const event = card.dataset.event;
        const matcher = card.dataset.matcher || '';
        const label = matcher ? `${event}:${matcher}` : event;
        const ok = await showConfirm({
          title: t('confirm.hooks_replace_title'),
          message: t('confirm.hooks_replace_msg', { label }),
          confirmText: t('common.replace'),
        });
        if (!ok) return;
        btnLoading(btn, true);
        try {
          const headers = {'Content-Type': 'application/json'};
          // Send the exact rule identity when the card carries it (issue
          // #1112) so the Nth same-matcher conflict resolves the Nth row.
          // Legacy cards without identity fall back to label-only first-match.
          const resolveBody = {event, matcher, action: 'use_proposed'};
          if (card.dataset.ruleIndex !== undefined && card.dataset.ruleHash !== undefined) {
            resolveBody.rule_index = Number(card.dataset.ruleIndex);
            resolveBody.rule_hash = card.dataset.ruleHash;
            if (card.dataset.proposedHash) resolveBody.proposed_hash = card.dataset.proposedHash;
          }
          const r = await csrfFetch(_hooksScopedUrl('/api/context/settings/resolve'), {
            method: 'POST',
            headers,
            body: JSON.stringify(resolveBody),
          });
          const result = await r.json().catch(() => ({}));
          // Stale-write aborts arrive as HTTP 409 with a status-keyed body
          // ({status: 'aborted', reason, mtime_ns}) — route them into the
          // existing result.status handling (error toast with the precise
          // reason, conflict card stays, no reload). Other failures — incl.
          // the sync-eligibility write-guard 409 whose body carries only
          // {detail: {reason_code, ...}} — keep the generic detail toast.
          if (!r.ok && !(r.status === 409 && typeof result.status === 'string')) {
            const msg = _hooksIsPrivacyBlocked(result)
              ? t('settings.ctx.privacy_blocked_settings_hint')
              : _hooksErrDetail(result.detail, t('toast.request_failed'));
            showToast(msg, 'error');
            return;
          }
          if (result.status === 'ok') {
            showToast(result.reason);
            loadHooksSync();
          } else {
            showToast(result.reason || t('toast.unexpected_response'), 'error');
          }
        } catch (err) {
          showToast(err.name === 'CsrfRecoveryError' ? err.message : t('toast.request_failed'), 'error');
        } finally { btnLoading(btn, false); }
      });
    });

  } catch (err) {
    if (
      seq !== _hooksSyncSeq
      || requestedScope !== _hooksCurrentTargetScope()
      || requestedProjectScope !== _hooksCurrentProjectScope()
    ) return;
    contentEl.innerHTML = emptyState('', t('settings.hooks.load_failed'), err.message);
  }
}

// Sync Now button
document.getElementById('hooks-sync-btn')?.addEventListener('click', async () => {
  const btn = document.getElementById('hooks-sync-btn');
  // Snapshot the scoped URL at click time and reuse it for BOTH the probe and
  // the authorized write, so the targets disclosed in the confirm dialog and
  // the files actually written belong to the SAME scope. The scope globals
  // (`_ctxTargetScope` / `_ctxActiveScopeId`) are live; recomputing the URL per
  // call would let a mid-flight scope change authorize a write against a
  // different tier than was disclosed (TOCTOU). Before the write we re-derive
  // the URL and abort if it drifted.
  const scopedUrl = _hooksScopedUrl('/api/settings-sync');
  const postSettingsSync = async (allowHostWrites) => {
    const headers = { 'Content-Type': 'application/json' };
    const res = await csrfFetch(scopedUrl, {
      method: 'POST',
      headers,
      body: JSON.stringify({ allow_host_writes: allowHostWrites }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      if (_hooksIsPrivacyBlocked(err)) {
        throw new Error(t('settings.ctx.privacy_blocked_settings_hint'));
      }
      throw new Error(_hooksErrDetail(err.detail, `Request failed: ${res.status}`));
    }
    return res.json();
  };

  const renderNeedsConfirmation = (needsConfirmation) => {
    const targets = needsConfirmation.map(r => r.target).filter(Boolean);
    const body = t('settings.hooks.needs_confirmation_body', {
      targets: targets.join('\n'),
    });
    const statusEl = qs('hooks-sync-status');
    if (statusEl) {
      const banner = document.createElement('div');
      banner.className = 'hooks-sync-needs-confirmation';
      banner.setAttribute('role', 'alert');
      const title = document.createElement('strong');
      title.textContent = t('settings.hooks.needs_confirmation_title');
      const detail = document.createElement('div');
      detail.className = 'hooks-sync-needs-confirmation-body';
      detail.textContent = body;
      banner.appendChild(title);
      banner.appendChild(detail);
      statusEl.appendChild(banner);
    }
    showToast(t('settings.hooks.needs_confirmation_title'), 'warning');
  };

  const finishSyncResponse = (data) => {
    const results = Array.isArray(data.results) ? data.results : [];
    // Multi-runtime fan-out (Codex/Gemini, ADR-0018): a per-runtime
    // ``error`` (malformed target JSON) or ``aborted`` (concurrent write)
    // must NOT be reported as success — same no-silent-failure contract as
    // the needs_confirmation branch below. Without this a Codex/Gemini
    // failure would fall through to ``sync_success`` while only Claude
    // actually synced.
    const failed = results.filter(r => r.status === 'error' || r.status === 'aborted');
    if (failed.length) {
      const detail = failed.map(r => {
        const reason = _hooksIsPrivacyBlocked(r)
          ? t('settings.ctx.privacy_blocked_settings_hint')
          : (r.reason || r.status);
        return `${r.name}: ${reason}`;
      }).join('; ');
      showToast(t('toast.sync_failed', { error: detail }), 'error');
      loadHooksSync();
      return;
    }
    const needsConfirmation = results.filter(r => r.status === 'needs_confirmation');
    if (needsConfirmation.length) {
      // Defensive branch: this should only happen after the user has
      // confirmed the returned host targets. Surface the server's targets
      // and stop; retrying with the same flag would loop.
      renderNeedsConfirmation(needsConfirmation);
      // Do NOT show sync_success on this branch — silent failure 금지.
      return;
    }
    const warnings = results.flatMap(r => r.warnings || []);
    if (warnings.length) {
      showToast(t('toast.hooks_warnings', { count: warnings.length }), 'warning');
    } else {
      showToast(t('settings.hooks.sync_success'));
    }
    loadHooksSync();
  };

  btnLoading(btn, true);
  try {
    // Probe first without host-write permission. For user-scope installs the
    // server returns the exact host targets (Claude/Codex/Gemini) to disclose
    // in the confirmation modal; project-scope writes proceed immediately.
    const firstData = await postSettingsSync(false);
    const firstResults = Array.isArray(firstData.results) ? firstData.results : [];
    const needsConfirmation = firstResults.filter(r => r.status === 'needs_confirmation');
    if (needsConfirmation.length) {
      const targets = needsConfirmation.map(r => r.target).filter(Boolean);
      btnLoading(btn, false);
      if (targets.length === 0) {
        // Fail closed: never authorize a host write whose targets the server
        // did not disclose. (The backend currently always populates ``target``.)
        showToast(t('toast.sync_targets_unavailable'), 'error');
        loadHooksSync();
        return;
      }
      const ok = await showConfirm({
        title: t('confirm.hooks_sync_title'),
        message: t('confirm.hooks_sync_msg', { targets: targets.join('\n') }),
        confirmText: t('common.sync'),
      });
      if (!ok) {
        loadHooksSync();
        return;
      }
      // Trust gate: the scope must not have drifted between the disclosure
      // (probe) and this authorization. Re-derive the scoped URL and abort if
      // it no longer matches the one the disclosed targets came from.
      if (_hooksScopedUrl('/api/settings-sync') !== scopedUrl) {
        showToast(t('toast.sync_scope_changed'), 'error');
        loadHooksSync();
        return;
      }
      btnLoading(btn, true);
      finishSyncResponse(await postSettingsSync(true));
      return;
    }
    finishSyncResponse(firstData);
  } catch (err) {
    showToast(t('toast.sync_failed', { error: err.message }), 'error');
  } finally { btnLoading(btn, false); }
});

async function loadWatchdogStatus() {
  const report = qs('health-watchdog-report');
  const bar = qs('health-watchdog-status-bar');
  bar.style.display = 'none';
  report.innerHTML = `<div class="empty-state"><div class="spinner-panel"></div>${srLoading()}</div>`;
  try {
    const d = await api('GET', '/api/watchdog/status');
    if (!d.enabled) {
      report.innerHTML = `<div class="empty-state">${escapeHtml(t('settings.watchdog.disabled'))}<br><code>MEMTOMEM_HEALTH_WATCHDOG__ENABLED=true</code></div>`;
      _watchdogEnabled = false;
      return;
    }
    _watchdogEnabled = true;
    const checks = d.checks || {};
    const names = Object.keys(checks).sort();
    if (!names.length) {
      report.innerHTML = `<div class="empty-state">${escapeHtml(t('settings.watchdog.no_checks'))}</div>`;
      return;
    }
    const criticals = names.filter(n => checks[n].status === 'critical').length;
    const warnings = names.filter(n => checks[n].status === 'warning').length;
    let summary;
    if (criticals > 0) summary = `<span class="health-dot health-down"></span> ${escapeHtml(t('settings.watchdog.summary_critical', { criticals, warnings }))}`;
    else if (warnings > 0) summary = `<span class="health-dot health-slow"></span> ${escapeHtml(t('settings.watchdog.summary_warning', { warnings }))}`;
    else summary = `<span class="health-dot health-ok"></span> ${escapeHtml(t('settings.watchdog.summary_ok'))}`;

    report.innerHTML = `
      <div class="health-section wd-section">
        <div class="wd-summary-row">${summary} &mdash; ${escapeHtml(t('settings.watchdog.checks_count', { count: names.length }))}</div>
      </div>
      <div class="health-grid">
        ${names.map(n => {
          const c = checks[n];
          const val = c.value || {};
          const detail = Object.entries(val).map(([k,v]) => `<span class="mono">${escapeHtml(String(k))}</span>: ${escapeHtml(String(v))}`).join(' &middot; ');
          return `<div class="health-card card">
            <div class="health-card-title wd-card-title">${_wdDot(c.status)} ${escapeHtml(String(n))}</div>
            <div class="wd-card-status">${escapeHtml(_wdLabel(c.status))}</div>
            <div class="health-card-detail">${detail || '—'}</div>
            <div class="health-card-detail wd-card-tier">${escapeHtml(String(c.tier || ''))}</div>
          </div>`;
        }).join('')}
      </div>
    `;
  } catch (e) {
    report.innerHTML = `<div class="empty-state">${escapeHtml(t('settings.watchdog.load_error', { error: String(e.message || '') }))}</div>`;
  }
}

let _watchdogEnabled = false;

async function runWatchdogNow() {
  if (!_watchdogEnabled) {
    showToast(t('toast.watchdog_disabled'), 'error');
    return;
  }
  const bar = qs('health-watchdog-status-bar');
  const btn = qs('health-watchdog-run-btn');
  btn.disabled = true;
  btn.textContent = t('settings.watchdog.running');
  bar.style.display = 'none';
  try {
    await api('POST', '/api/watchdog/run');
    // Reload first: ``loadWatchdogStatus`` hides the bar as it starts, so a
    // message shown before the reload would vanish as soon as it appeared.
    await loadWatchdogStatus();
    bar.className = 'status-msg ok';
    bar.textContent = t('settings.watchdog.completed');
    bar.style.display = 'block';
  } catch (e) {
    bar.className = 'status-msg err';
    bar.textContent = t('settings.watchdog.run_failed', { error: e.message });
    bar.style.display = 'block';
  } finally {
    btn.disabled = false;
    btn.textContent = t('settings.watchdog.run_btn');
  }
}

qs('health-watchdog-refresh-btn')?.addEventListener('click', loadWatchdogStatus);
qs('health-watchdog-run-btn')?.addEventListener('click', runWatchdogNow);

// Re-render the duplicate-tier banner in the new locale from the cached GET
// payload (the emb-mismatch banner pattern — see
// feedback_i18n_init_order_race). The rest of the hooks panel repaints on
// its next load; the banner is the only piece whose copy is otherwise
// invisible until then. Guarded on the banner being VISIBLE: after a failed
// reload the banner is cleared while ``_hooksLastSyncData`` still holds the
// previous scope's payload — re-rendering from that cache would resurrect
// the stale ``--to=`` hint the reload-start clear just removed.
window.addEventListener('langchange', () => {
  const el = qs('hooks-duplicate-banner');
  if (el && !el.hidden && _hooksLastSyncData) {
    _renderHooksDuplicateBanner(_hooksLastSyncData);
  }
  // Same contract for the malformed-matcher banner (#1983): its target rows
  // are t()-localized (and may hold the EN cold-boot fallback), so a language
  // switch must repaint them from the cached payload too.
  const matcherEl = qs('hooks-matcher-banner');
  if (matcherEl && !matcherEl.hidden && _hooksLastSyncData) {
    _renderHooksMatcherBanner(_hooksLastSyncData);
  }
  // And for the unverified-settings banner (#2644).
  const unscannedEl = qs('hooks-unscanned-banner');
  if (unscannedEl && !unscannedEl.hidden && _hooksLastSyncData) {
    _renderHooksUnscannedBanner(_hooksLastSyncData);
  }
});

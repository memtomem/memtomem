/**
 * Tab Help System + Harness panels (Sessions, Search Runs, Scratch,
 * Procedures, Health).
 *
 * Depends on globals from app.js. Loaded AFTER app.js.
 */

// ---------------------------------------------------------------------------
// Tab Help System (A + C)
// ---------------------------------------------------------------------------

const _HELP_TABS = ['search', 'sources', 'index', 'tags', 'timeline', 'ctx-overview'];
const _HELP_STORAGE_KEY = 'm2m-help-dismissed';

function _getHelpDismissed() {
  try { return JSON.parse(localStorage.getItem(_HELP_STORAGE_KEY) || '{}'); } catch { return {}; }
}

function _initTabHelp() {
  // Restore global visibility
  const vis = localStorage.getItem(_HELP_VISIBLE_KEY);
  STATE.helpVisible = vis !== 'false';  // default true on first visit
  if (!STATE.helpVisible) document.body.classList.add('help-hidden');

  const dismissed = _getHelpDismissed();
  _HELP_TABS.forEach(tab => {
    const bar = qs('help-' + tab);
    if (!bar) return;
    if (!dismissed[tab]) show(bar);
  });

  // Dismiss buttons
  document.querySelectorAll('.tab-help-bar-dismiss').forEach(btn => {
    btn.addEventListener('click', () => {
      const tab = btn.getAttribute('data-help-tab');
      const bar = qs('help-' + tab);
      if (bar) hide(bar);
      const d = _getHelpDismissed();
      d[tab] = true;
      localStorage.setItem(_HELP_STORAGE_KEY, JSON.stringify(d));
    });
  });

  // Header toggle button
  const toggleBtn = qs('help-toggle');
  if (toggleBtn) {
    toggleBtn.setAttribute('aria-pressed', String(STATE.helpVisible));
    toggleBtn.addEventListener('click', toggleHelp);
  }
}

function toggleHelp() {
  STATE.helpVisible = !STATE.helpVisible;
  document.body.classList.toggle('help-hidden', !STATE.helpVisible);
  const toggleBtn = qs('help-toggle');
  if (toggleBtn) toggleBtn.setAttribute('aria-pressed', String(STATE.helpVisible));
  // Full or blocked storage loses the choice on reload, not the toggle itself.
  try {
    localStorage.setItem(_HELP_VISIBLE_KEY, String(STATE.helpVisible));
  } catch (err) {
    console.warn('[help] choice not saved', err);
  }
  // When re-showing, restore non-dismissed bars
  if (STATE.helpVisible) {
    const dismissed = _getHelpDismissed();
    _HELP_TABS.forEach(tab => {
      const bar = qs('help-' + tab);
      if (bar && !dismissed[tab]) show(bar);
    });
  }
}

// ── Harness: Sessions ──
//
// Every server-derived value is caller-controlled and reaches innerHTML, so
// each goes through escapeHtml (text), escapeAttr (attributes), or a fixed
// whitelist (the event-type badge class). The session id embeds a
// caller-supplied ``source`` (formation.py), so it is escaped like any other
// field, not treated as safe because it is an id. Rendering is split from
// fetching so ``langchange`` can re-localize from cached data without a
// round-trip.

// Event types that have a ``.badge-<type>`` rule in style.css. Anything else
// (an unknown or hostile ``event_type``) renders as a neutral badge rather
// than interpolating arbitrary text into a class attribute.
const _SESSION_EVENT_BADGE_TYPES = new Set([
  'add', 'query', 'edit', 'delete', 'tool_call',
  'subagent_start', 'subagent_stop', 'decision', 'retrieval', 'error',
]);

function _sessionEventBadgeClass(eventType) {
  return _SESSION_EVENT_BADGE_TYPES.has(eventType)
    ? `badge badge-${eventType}`
    : 'badge badge-muted';
}

// How the persisted summary was chosen (#1913). Absent = unknown, rendered as
// nothing — a legacy row or a session with no summary makes no claim either
// way. ``provenance_incomplete`` is orthogonal and can accompany any origin.
function _sessionOriginBadges(metadata) {
  if (!metadata || typeof metadata !== 'object') return '';
  const badges = [];
  const origin = metadata.summary_provenance;
  if (origin === 'exact') {
    badges.push(`<span class="badge badge-success">${escapeHtml(t('settings.sessions.origin_exact'))}</span>`);
  } else if (origin === 'fallback') {
    badges.push(`<span class="badge badge-warning">${escapeHtml(t('settings.sessions.origin_fallback'))}</span>`);
  } else if (origin === 'manual') {
    badges.push(`<span class="badge badge-muted">${escapeHtml(t('settings.sessions.origin_manual'))}</span>`);
  }
  if (metadata.provenance_incomplete) {
    badges.push(`<span class="badge badge-danger">${escapeHtml(t('settings.sessions.provenance_incomplete'))}</span>`);
  }
  return badges.join(' ');
}

// Current render state of each surface, so ``langchange`` re-paints whatever
// is on screen — table, empty, error, or loading — in the new language, not
// just a populated table. ``null`` means the surface was never rendered.
let _sessionsView = null;
let _eventsView = null;
// Monotonic tokens: a response that resolves after a newer request started (a
// second refresh click, a different session opened, the panel closed) is
// dropped, so a slow earlier fetch can never paint over a newer result.
let _sessionsSeq = 0;
let _eventsSeq = 0;
// The active event-type filter, remembered so a langchange repaint keeps the
// user's selection instead of snapping back to "all". Reset when a different
// session's events load.
let _eventsFilter = 'all';

function _renderSessionsTable(sessions) {
  return '<table class="harness-table"><thead><tr>' +
    `<th>${escapeHtml(t('settings.sessions.col_id'))}</th>` +
    `<th>${escapeHtml(t('settings.sessions.col_title'))}</th>` +
    `<th>${escapeHtml(t('settings.sessions.col_agent'))}</th>` +
    `<th>${escapeHtml(t('settings.sessions.col_namespace'))}</th>` +
    `<th>${escapeHtml(t('settings.sessions.col_started'))}</th>` +
    `<th>${escapeHtml(t('settings.sessions.col_ended'))}</th>` +
    `<th>${escapeHtml(t('settings.sessions.col_summary'))}</th>` +
    '<th></th>' +
    '</tr></thead><tbody>' +
    sessions.map(s => {
      const meta = s.metadata;
      const rawTitle = meta && typeof meta.title === 'string' ? meta.title.trim() : '';
      const title = rawTitle ? escapeHtml(truncate(rawTitle, 40)) : '—';
      const ended = s.ended_at
        ? relativeTime(s.ended_at)
        : `<span class="badge badge-active">${escapeHtml(t('settings.sessions.active'))}</span>`;
      const originBadges = _sessionOriginBadges(meta);
      const summaryText = s.summary ? escapeHtml(truncate(s.summary, 60)) : '—';
      const summary = originBadges ? `${summaryText} ${originBadges}` : summaryText;
      return `<tr>
        <td class="mono">${escapeHtml(s.id.slice(0, 8))}</td>
        <td>${title}</td>
        <td>${escapeHtml(s.agent_id)}</td>
        <td>${escapeHtml(s.namespace)}</td>
        <td>${relativeTime(s.started_at)}</td>
        <td>${ended}</td>
        <td>${summary}</td>
        <td><button class="btn-ghost btn-xs" data-action="session-events" data-id="${escapeAttr(s.id)}">${escapeHtml(t('settings.sessions.events'))}</button></td>
      </tr>`;
    }).join('') +
    '</tbody></table>';
}

// Paint the sessions list from ``_sessionsView`` in the current language.
function _paintSessions() {
  const list = qs('sessions-list');
  if (!list || !_sessionsView) return;
  const v = _sessionsView;
  if (v.kind === 'loading') {
    renderPageState(list, { kind: 'loading', message: t('common.loading') });
  } else if (v.kind === 'empty') {
    renderPageState(list, { kind: 'empty', message: t('settings.sessions.empty') });
  } else if (v.kind === 'error') {
    renderPageState(list, { kind: 'error', message: t('settings.sessions.load_failed'), detail: v.detail, retry: loadHarnessSessions });
  } else if (v.kind === 'ready') {
    list.innerHTML = _renderSessionsTable(v.sessions);
  }
}

async function loadHarnessSessions() {
  const seq = ++_sessionsSeq;
  _sessionsView = { kind: 'loading' };
  _paintSessions();
  try {
    const data = await api('GET', '/api/sessions?limit=50');
    if (seq !== _sessionsSeq) return;  // a newer refresh superseded this one
    _sessionsView = data.sessions.length
      ? { kind: 'ready', sessions: data.sessions }
      : { kind: 'empty' };
  } catch (e) {
    if (seq !== _sessionsSeq) return;
    _sessionsView = { kind: 'error', detail: e.message };
  }
  _paintSessions();
}

function _sessionEventsTitle(sessionId) {
  return `${t('settings.sessions.events_title')}: ${sessionId.slice(0, 8)}...`;
}

// An external session id can contain ``/`` (formation.py derives it from a
// caller source). Percent-encode the whole id — the ``:path`` route accepts a
// ``%2F``, which the ASGI server decodes back to ``/`` before Starlette
// routing. Leaving the slash literal instead would expose an id like
// ``external:a/../b:<hash>`` to the browser's path canonicalization, which
// collapses the ``/../`` and would request a different session entirely.
function _sessionEventsUrl(sessionId) {
  return `/api/sessions/${encodeURIComponent(sessionId)}/events`;
}

// Paint the events panel from ``_eventsView`` in the current language. The
// title always reflects the view's own session id, so a re-paint can never
// show one session's events under another's heading.
function _paintEvents() {
  const list = qs('session-events-list');
  const v = _eventsView;
  if (!list || !v) return;
  qs('session-events-title').textContent = _sessionEventsTitle(v.sessionId);
  if (v.kind === 'loading') {
    list.innerHTML = `<div class="spinner-panel"></div>${srLoading()}`;
  } else if (v.kind === 'empty') {
    renderPageState(list, { kind: 'empty', message: t('settings.sessions.events_empty') });
  } else if (v.kind === 'error') {
    renderPageState(list, { kind: 'error', message: t('settings.sessions.events_load_failed'), detail: v.detail, retry: () => showSessionEvents(v.sessionId) });
  } else if (v.kind === 'ready') {
    list.innerHTML = _renderSessionEventsList(v.events);
    _wireSessionEventFilter(list);
  }
}

async function showSessionEvents(sessionId) {
  const seq = ++_eventsSeq;
  _eventsFilter = 'all';  // a freshly opened session starts unfiltered
  _eventsView = { kind: 'loading', sessionId };
  show(qs('session-events-panel'));
  _paintEvents();
  try {
    const data = await api('GET', _sessionEventsUrl(sessionId));
    if (seq !== _eventsSeq) return;  // superseded by a newer open / close
    _eventsView = data.events.length
      ? { kind: 'ready', sessionId, events: data.events }
      : { kind: 'empty', sessionId };
  } catch (e) {
    if (seq !== _eventsSeq) return;
    _eventsView = { kind: 'error', sessionId, detail: e.message };
  }
  _paintEvents();
}

function _renderSessionEventsList(events) {
  const types = [...new Set(events.map(e => e.event_type))];
  // A remembered filter that this session's events don't contain (a langchange
  // on a differently-typed session, or a stale value) falls back to "all".
  if (_eventsFilter !== 'all' && !types.includes(_eventsFilter)) _eventsFilter = 'all';
  const activeCls = (f) => (f === _eventsFilter ? ' class="active"' : '');
  const filterHtml = types.length > 1
    ? `<div class="harness-event-filter">
        <button${activeCls('all')} data-filter="all">${escapeHtml(t('settings.sessions.filter_all'))} (${events.length})</button>
        ${types.map(ty => `<button${activeCls(ty)} data-filter="${escapeAttr(ty)}">${escapeHtml(ty)} (${events.filter(e => e.event_type === ty).length})</button>`).join('')}
      </div>`
    : '';
  const shown = _eventsFilter === 'all' ? events : events.filter(e => e.event_type === _eventsFilter);
  return filterHtml + _renderSessionEvents(shown);
}

function _wireSessionEventFilter(list) {
  list.querySelectorAll('.harness-event-filter button').forEach(btn => {
    btn.addEventListener('click', () => {
      list.querySelectorAll('.harness-event-filter button').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      _eventsFilter = btn.dataset.filter;
      const all = _eventsView && _eventsView.kind === 'ready' ? _eventsView.events : [];
      const filtered = _eventsFilter === 'all' ? all : all.filter(e => e.event_type === _eventsFilter);
      const eventsContainer = list.querySelector('.harness-events-body');
      if (eventsContainer) eventsContainer.innerHTML = _renderSessionEventRows(filtered);
    });
  });
}

function _renderSessionEvents(events) {
  return `<div class="harness-events-body">${_renderSessionEventRows(events)}</div>`;
}

function _renderSessionEventRows(events) {
  return events.map(e => {
    const hasMeta = e.metadata && Object.keys(e.metadata).length > 0;
    const metaHtml = hasMeta
      ? `<div class="harness-event-meta" hidden>${escapeHtml(JSON.stringify(e.metadata, null, 2))}</div>`
      : '';
    // data-action="toggle-next" over an inline onclick: the panel enforces a
    // strict script-src CSP, so an inline handler is blocked in a real
    // browser. The delegated handler in app.js toggles nextElementSibling.
    const metaBtn = hasMeta
      ? `<button class="btn-ghost btn-xs" data-action="toggle-next" title="${escapeAttr(t('settings.sessions.toggle_metadata'))}">{ }</button>`
      : '';
    return `<div class="harness-event">
      <span class="${_sessionEventBadgeClass(e.event_type)}">${escapeHtml(e.event_type)}</span>
      <span class="harness-event-content">
        ${escapeHtml(truncate(e.content, 120))}
        ${metaBtn}${metaHtml}
      </span>
      <span class="muted-sm">${relativeTime(e.created_at)}</span>
    </div>`;
  }).join('');
}

qs('session-events-close')?.addEventListener('click', () => {
  // Bump the token so a still-in-flight fetch for the closing session cannot
  // repaint the panel after it is hidden, and drop the cached view.
  _eventsSeq++;
  _eventsView = null;
  hide(qs('session-events-panel'));
});
qs('sessions-refresh-btn')?.addEventListener('click', loadHarnessSessions);

// Re-localize the imperatively-rendered Sessions surfaces on a language
// toggle from cached state — table, empty, error, or loading — with no
// round-trip and nothing to lose. Registered after app.js's langchange
// listener, which runs applyDOM() and would otherwise reset the open
// events-panel title's data-i18n value and drop its session id; re-painting
// last wins, and each surface's title comes from its own view state.
window.addEventListener('langchange', () => {
  _paintSessions();
  const panel = qs('session-events-panel');
  if (panel && !panel.hidden && _eventsView) _paintEvents();
});

// ── Harness: Search Runs (Quality Lab #1801) ──
//
// Every server-derived value goes through escapeHtml (query text is user
// input; snapshot metadata is file-derived) and IDs placed in URLs through
// encodeURIComponent — do not copy the unescaped sessions interpolation.

async function loadHarnessSearchRuns() {
  const list = qs('search-runs-list');
  renderPageState(list, { kind: 'loading', message: t('common.loading') });
  try {
    const data = await api('GET', '/api/search/runs?limit=50');
    if (!data.runs.length) {
      renderPageState(list, { kind: 'empty', message: t('settings.search_runs.empty') });
      return;
    }
    list.innerHTML = '<table class="harness-table"><thead><tr>' +
      '<th>Time</th><th>Query</th><th>Origin</th><th>Results</th><th>Feedback</th><th></th>' +
      '</tr></thead><tbody>' +
      data.runs.map(r => `<tr>
          <td>${relativeTime(r.created_at)}</td>
          <td>${escapeHtml(truncate(r.query_text, 60))}</td>
          <td class="mono">${escapeHtml(r.origin || '—')}</td>
          <td>${Number(r.result_count) || 0}</td>
          <td>${Number(r.feedback_count) || 0}</td>
          <td><button class="btn-ghost btn-xs" data-action="search-run-inspect" data-id="${escapeAttr(r.run_id)}">${t('settings.search_runs.inspect')}</button></td>
        </tr>`).join('') +
      '</tbody></table>';
  } catch (e) {
    renderPageState(list, { kind: 'error', message: t('settings.search_runs.load_failed'), detail: e.message, retry: loadHarnessSearchRuns });
  }
}

async function showSearchRunDetail(runId) {
  const panel = qs('search-run-detail-panel');
  const list = qs('search-run-detail');
  qs('search-run-detail-title').textContent =
    `${t('settings.search_runs.detail_title')}: ${runId.slice(0, 8)}...`;
  show(panel);
  list.innerHTML = `<div class="spinner-panel"></div>${srLoading()}`;
  try {
    const d = await api('GET', `/api/search/runs/${encodeURIComponent(runId)}`);
    const o = d.observation || {};
    const meta = [
      `origin=${escapeHtml(o.origin || '—')}`,
      `top_k=${Number(o.top_k) || '—'}`,
      o.latency_ms != null ? `latency=${Number(o.latency_ms)}ms` : '',
      `cache_hit=${o.cache_hit ? 'yes' : 'no'}`,
      o.profile_id ? `profile=${escapeHtml(String(o.profile_id).slice(0, 8))}` : '',
    ].filter(Boolean).join(' · ');
    const judgeBtn = (rw, judgment) =>
      `<button class="btn-ghost btn-xs${rw.judgment === judgment ? ' active' : ''}"
        data-action="search-run-judge" data-id="${escapeAttr(runId)}"
        data-chunk="${escapeAttr(rw.chunk_id)}" data-judgment="${judgment}">
        ${t(`settings.search_runs.judgment_${judgment}`)}</button>`;
    list.innerHTML = `
      <div class="muted-sm">“${escapeHtml(truncate(d.query_text, 120))}” — ${relativeTime(d.created_at)}</div>
      <div class="muted-sm mono">${meta}</div>
      <div><button class="btn-ghost btn-xs" data-action="search-run-promote" data-id="${escapeAttr(runId)}">${t('settings.search_runs.promote')}</button></div>
      <table class="harness-table"><thead><tr>
        <th>#</th><th>Source</th><th>Score</th><th>Judgment</th><th></th>
      </tr></thead><tbody>` +
      d.results.map(rw => `<tr>
          <td>${Number(rw.rank) || '—'}</td>
          <td>${escapeHtml(truncate(rw.source_name || rw.chunk_id, 48))}</td>
          <td>${rw.score != null ? Number(rw.score).toFixed(3) : '—'}</td>
          <td>${rw.judgment ? `<span class="badge">${escapeHtml(rw.judgment)}</span>` : '—'}</td>
          <td>${judgeBtn(rw, 'relevant')} ${judgeBtn(rw, 'not_relevant')}</td>
        </tr>`).join('') +
      '</tbody></table>';
  } catch (e) {
    renderPageState(list, { kind: 'error', message: t('settings.search_runs.load_failed'), detail: e.message, retry: () => showSearchRunDetail(runId) });
  }
}

async function submitSearchRunJudgment(runId, chunkId, judgment) {
  const post = (replace) => api(
    'POST',
    `/api/search/runs/${encodeURIComponent(runId)}/feedback`,
    { chunk_id: chunkId, judgment, replace },
  );
  try {
    await post(false);
  } catch (e) {
    // 409 = a different judgment exists; replacement is a deliberate act.
    if (e && e.status === 409) {
      const ok = await showConfirm({
        title: t('settings.search_runs.replace_title'),
        message: t('settings.search_runs.replace_confirm'),
        confirmText: t('common.replace'),
      });
      if (!ok) return;
      try {
        await post(true);
      } catch (e2) {
        showToast(t('settings.search_runs.save_failed', { error: e2.message }), 'error');
        return;
      }
    } else {
      showToast(t('settings.search_runs.save_failed', { error: e.message }), 'error');
      return;
    }
  }
  showToast(t('settings.search_runs.saved'), 'success');
  showSearchRunDetail(runId);
  loadHarnessSearchRuns();
}

qs('search-runs-refresh-btn')?.addEventListener('click', loadHarnessSearchRuns);
qs('search-run-detail-close')?.addEventListener('click', () => hide(qs('search-run-detail-panel')));

// ── Harness: Quality Lab (#1802 PR-5) ──
//
// Dev-only advisory panel: list evaluation cases and replay them into a
// deterministic report. Replay runs cases serially server-side, so the POST
// uses a long timeout and the button is disabled while in flight. A job/poll
// design is deliberately not used — case sets are small by construction
// (promotion is a manual act) and this surface is dev-only.

async function loadHarnessQuality() {
  const list = qs('quality-cases-list');
  renderPageState(list, { kind: 'loading', message: t('common.loading') });
  try {
    const data = await api('GET', '/api/quality/cases');
    if (!data.cases.length) {
      renderPageState(list, { kind: 'empty', message: t('settings.quality.empty') });
      return;
    }
    list.innerHTML = '<table class="harness-table"><thead><tr>' +
      '<th>Case</th><th>Name</th><th>Status</th><th>Labels</th><th>Query</th><th>Created</th>' +
      '</tr></thead><tbody>' +
      data.cases.map(c => `<tr>
          <td class="mono">${escapeHtml(c.case_id.slice(0, 8))}</td>
          <td title="${escapeAttr(c.name || '')}">${escapeHtml(truncate(c.name || '—', 24))}</td>
          <td><span class="badge">${escapeHtml(c.status)}</span></td>
          <td>${Number(c.label_count) || 0}</td>
          <td>${escapeHtml(truncate(c.query_text, 60))}</td>
          <td>${relativeTime(c.created_at)}</td>
        </tr>`).join('') +
      '</tbody></table>';
  } catch (e) {
    renderPageState(list, { kind: 'error', message: t('settings.quality.load_failed'), detail: e.message, retry: loadHarnessQuality });
  }
}

async function runQualityReplay() {
  const panel = qs('quality-report-panel');
  const report = qs('quality-report');
  const btn = qs('quality-replay-btn');
  show(panel);
  report.innerHTML = `<div class="spinner-panel"></div>${srLoading()}`;
  if (btn) btn.disabled = true;
  try {
    const data = await api('POST', '/api/quality/replay', {}, { timeout: 120_000 });
    renderQualityReport(data);
  } catch (e) {
    renderPageState(report, { kind: 'error', message: t('settings.quality.replay_failed'), detail: e.message, retry: runQualityReplay });
  } finally {
    if (btn) btn.disabled = false;
  }
}

function renderQualityReport(rep) {
  const report = qs('quality-report');
  const counts = rep.counts || {};
  const agg = rep.aggregate || {};
  // Version-1 reports predating evaluation metadata remain displayable.
  const total = counts.replayed ?? (rep.cases || []).length;
  const evaluated = agg.evaluated_cases ?? (rep.cases || []).filter(c => c.included_in_aggregate).length;
  const evaluation = rep.evaluation || {
    status: !total ? 'empty' : !evaluated ? 'unavailable' : evaluated === total ? 'complete' : 'partial',
    reasons: [],
  };
  const status = ['complete', 'partial', 'unavailable', 'empty'].includes(evaluation.status)
    ? evaluation.status : 'unavailable';
  const reasons = (evaluation.reasons || []).map(r =>
    `${escapeHtml(r.code)}: ${Number(r.count) || 0}`
  ).join(' · ');
  const cap = (evaluation.reasons || []).some(r => r.code === 'dense_exhaustive_limit');
  const evaluationNotice = `<div role="status">${escapeHtml(t('settings.quality.evaluation_' + status))}` +
    (reasons ? `<div class="muted-sm">${reasons}</div>` : '') +
    (cap ? `<div class="muted-sm">${escapeHtml(t('settings.quality.dense_limit'))}</div>` : '') + '</div>';
  const header = [
    `replayed=${Number(counts.replayed) || 0}`,
    `archived_skipped=${Number(counts.archived_skipped) || 0}`,
    `degraded=${Number(counts.degraded) || 0}`,
    `excluded=${Number(counts.excluded_from_aggregate) || 0}`,
    rep.as_of_unix != null ? `as_of=${Number(rep.as_of_unix)}` : '',
  ].filter(Boolean).join(' · ');
  const warn = rep.deterministic === false
    ? `<div class="muted-sm">⚠ ${escapeHtml(t('settings.quality.nondeterministic', { stages: (rep.nondeterministic_stages || []).join(', ') }))}</div>`
    : '';
  const fmt = (v) => (v == null ? 'n/a' : Number(v).toFixed(3));
  const aggregateFmt = (v) => ['unavailable', 'empty'].includes(status) ? 'n/a' : fmt(v);
  const rows = (rep.cases || []).map(c => {
    const m = c.metrics || {};
    const label = c.name || (c.case_id || '').slice(0, 8);
    const flags = (c.flags || []).map(f => `<span class="badge">${escapeHtml(f)}</span>`).join(' ');
    return `<tr>
        <td title="${escapeAttr(c.case_id || '')}">${escapeHtml(truncate(label, 24))}</td>
        <td>${m.hit_rate == null ? 'n/a' : Number(m.hit_rate).toFixed(0)}</td>
        <td>${fmt(m.reciprocal_rank)}</td>
        <td>${fmt(m.recall_labeled)}</td>
        <td>${fmt(m.ndcg)}</td>
        <td>${m.precision == null ? 'n/a' : Number(m.precision).toFixed(3)}</td>
        <td>${flags}</td>
      </tr>`;
  }).join('');
  report.innerHTML = `
    <div class="muted-sm mono">${escapeHtml(header)}</div>
    ${evaluationNotice}
    ${warn}
    <table class="harness-table"><thead><tr>
      <th>Case</th><th>hit</th><th>rr</th><th>recall</th><th>ndcg</th><th>p</th><th>Flags</th>
    </tr></thead><tbody>${rows}</tbody></table>
    <div class="muted-sm">${escapeHtml(t('settings.quality.aggregate'))}: ` +
    `hit_rate=${aggregateFmt(agg.mean_hit_rate)} · mrr=${aggregateFmt(agg.mrr)} · ` +
    `recall=${aggregateFmt(agg.mean_recall_labeled)} · ndcg=${aggregateFmt(agg.mean_ndcg)} ` +
    `(${Number(agg.evaluated_cases) || 0})</div>`;
}

async function promoteSearchRun(runId) {
  try {
    const resp = await api('POST', '/api/quality/cases', { run_id: runId });
    showToast(t('settings.search_runs.promote_success', { case: (resp.case_id || '').slice(0, 8) }), 'success');
  } catch (e) {
    showToast(t('settings.search_runs.promote_failed', { error: e.message }), 'error');
  }
}

qs('quality-refresh-btn')?.addEventListener('click', loadHarnessQuality);
qs('quality-replay-btn')?.addEventListener('click', runQualityReplay);
qs('quality-report-close')?.addEventListener('click', () => hide(qs('quality-report-panel')));

// ── Harness: Working Memory (Scratch) ──

let _scratchReqSeq = 0;

async function loadHarnessScratch() {
  const seq = ++_scratchReqSeq;
  const list = qs('scratch-list');
  renderPageState(list, { kind: 'loading', message: t('common.loading') });
  try {
    const data = await api('GET', '/api/scratch');
    if (seq !== _scratchReqSeq) return;
    if (!data.entries.length) {
      renderPageState(list, { kind: 'empty', message: t('settings.scratch.empty') });
      return;
    }
    list.innerHTML = '<table class="harness-table"><thead><tr>' +
      `<th>${escapeHtml(t('settings.scratch.col_key'))}</th>` +
      `<th>${escapeHtml(t('settings.scratch.col_value'))}</th>` +
      `<th>${escapeHtml(t('settings.scratch.col_session'))}</th>` +
      `<th>${escapeHtml(t('settings.scratch.col_ttl'))}</th>` +
      `<th>${escapeHtml(t('settings.scratch.col_promoted'))}</th><th></th>` +
      '</tr></thead><tbody>' +
      data.entries.map(e => {
        const ttl = e.expires_at ? relativeTime(e.expires_at) : '—';
        const promoted = e.promoted ? `<span class="badge badge-promoted">${escapeHtml(t('common.yes'))}</span>` : '—';
        const sess = e.session_id ? escapeHtml(String(e.session_id).slice(0, 8)) : '—';
        const keyAttr = escapeAttr(e.key);
        return `<tr>
          <td class="mono">${escapeHtml(e.key)}</td>
          <td>${escapeHtml(truncate(String(e.value ?? ''), 80))}</td>
          <td class="mono">${sess}</td>
          <td>${ttl}</td>
          <td>${promoted}</td>
          <td>
            <button class="btn-ghost btn-xs btn-danger-text" data-action="scratch-delete" data-key="${keyAttr}">${escapeHtml(t('common.delete'))}</button>
            ${!e.promoted ? `<button class="btn-ghost btn-xs" data-action="scratch-promote" data-key="${keyAttr}">${escapeHtml(t('settings.scratch.promote_btn'))}</button>` : ''}
          </td>
        </tr>`;
      }).join('') +
      '</tbody></table>';
  } catch (e) {
    if (seq !== _scratchReqSeq) return;
    renderPageState(list, { kind: 'error', message: t('settings.scratch.load_failed'), detail: e.message, retry: loadHarnessScratch });
  }
}

async function addScratchEntry() {
  const key = qs('scratch-key').value.trim();
  const value = qs('scratch-value').value.trim();
  const ttl = parseInt(qs('scratch-ttl').value) || null;
  if (!key || !value) {
    showToast(t('settings.scratch.required_fields'), 'warning');
    return;
  }
  try {
    await api('POST', '/api/scratch', { key, value, ttl_minutes: ttl });
    qs('scratch-key').value = '';
    qs('scratch-value').value = '';
    qs('scratch-ttl').value = '';
    loadHarnessScratch();
  } catch (e) {
    showToast(t('toast.error', { error: e.message }), 'error');
  }
}

async function deleteScratchEntry(key) {
  try {
    await api('DELETE', `/api/scratch/${encodeURIComponent(key)}`);
    loadHarnessScratch();
  } catch (e) {
    showToast(t('toast.error', { error: e.message }), 'error');
  }
}

async function promoteScratchEntry(key) {
  try {
    const resp = await apiWithRedactionRetry(
      'POST',
      `/api/scratch/${encodeURIComponent(key)}/promote`,
      {},
    );
    if (resp === null) return;
    // Set when the file became excluded while the entry was appended (#3165).
    if (resp.warning) showToast(resp.warning, 'warning');
    else showToast('Promoted to long-term memory', 'success');
    loadHarnessScratch();
  } catch (e) {
    showToast('Error: ' + e.message, 'error');
    // 409 ``index_blocked``: the server may have appended the entry and marked
    // it promoted although the result could not be indexed. Reload so the
    // Promote button reflects that instead of inviting a second append.
    if (e.status === 409) loadHarnessScratch();
  }
}

qs('scratch-add-btn')?.addEventListener('click', addScratchEntry);
qs('scratch-refresh-btn')?.addEventListener('click', loadHarnessScratch);

// ── Harness: Procedures ──

async function loadHarnessProcedures() {
  const list = qs('procedures-list');
  renderPageState(list, { kind: 'loading', message: t('common.loading') });
  try {
    const data = await api('GET', '/api/procedures');
    if (!data.procedures.length) {
      renderPageState(list, { kind: 'empty', message: t('settings.procedures.empty') });
      return;
    }
    list.innerHTML = data.procedures.map(p => {
      const tags = (p.tags || []).map(tag => `<span class="tag-pill">${escapeHtml(String(tag))}</span>`).join(' ');
      return `<div class="harness-procedure card">
        <div class="harness-procedure-header">
          <span class="mono">${escapeHtml(String(p.id || '').slice(0, 8))}</span>
          <span class="muted-sm">${escapeHtml(String(p.namespace || ''))}</span>
          ${tags}
        </div>
        <pre class="harness-procedure-content">${escapeHtml(String(p.content || ''))}</pre>
      </div>`;
    }).join('');
  } catch (e) {
    renderPageState(list, { kind: 'error', message: t('settings.procedures.load_failed'), detail: e.message, retry: loadHarnessProcedures });
  }
}

qs('procedures-refresh-btn')?.addEventListener('click', loadHarnessProcedures);

// ── Harness: Health Report ──

// Render state of the health panel, cached so a ``langchange`` re-paints the
// localized bits (the "not project-scoped" label and its tooltip) from the last
// payload without a round-trip — same pattern as the Sessions surfaces above.
let _healthView = null;
let _healthSeq = 0;

function _paintHealth() {
  const report = qs('health-report');
  if (!report || !_healthView) return;
  const v = _healthView;
  if (v.kind === 'loading') {
    renderPageState(report, { kind: 'loading', message: t('common.loading') });
    return;
  }
  if (v.kind === 'error') {
    renderPageState(report, {
      kind: 'error', message: t('settings.health.load_failed'), detail: v.detail, retry: loadHarnessHealth,
    });
    return;
  }
  // A 200 whose body is missing a block the template reads throws mid-render.
  // Degrade to the error state (which offers Retry) rather than leaving the
  // panel on "Loading…" — the pre-refactor render sat inside the fetch's own
  // try/catch and this path must keep that. Recursing is safe: the error
  // branch above renders from strings only.
  try {
    report.innerHTML = _healthHtml(v.data);
  } catch (e) {
    _healthView = { kind: 'error', detail: (e && e.message) || String(e) };
    _paintHealth();
  }
}

function _healthHtml(d) {
  const pct = value => Math.min(100, Math.max(0, Number.isFinite(Number(value)) ? Number(value) : 0));
  const accessPct = pct(d.access_coverage.pct);
  const tagPct = pct(d.tag_coverage.pct);
  const deadPct = pct(d.dead_memories_pct);
  const text = value => escapeHtml(String(value ?? ''));
  // Blocks whose rows carry no project identity (sessions, working memory)
  // come back as ``{available: false, reason, <counts>: null}`` — the report
  // is project-scoped and those tables cannot answer per project (#2281).
  // Render the "not project-scoped" state instead of the counts; printing
  // the nulls (or the 0 that used to arrive) reads as data loss.
  const scopedCard = (title, block, body) => {
    const b = block || {};
    const inner = b.available === false
      ? `<div class="stat-value stat-value--na">&mdash;</div>
        <div class="health-card-detail muted-sm">${escapeHtml(t('settings.health.not_project_scoped'))}</div>`
      : body(b);
    const hint = b.available === false
      ? ` title="${escapeAttr(t('settings.health.not_project_scoped_hint'))}"`
      : '';
    return `<div class="health-card card"${hint}>
        <div class="health-card-title">${escapeHtml(title)}</div>${inner}
      </div>`;
  };
  return `
    <div class="health-grid">
      <div class="health-card card">
        <div class="health-card-title">Access Coverage</div>
        <div class="health-gauge">
          <div class="health-gauge-bar" style="width:${accessPct}%"></div>
        </div>
        <div class="health-card-detail">${text(d.access_coverage.accessed)} / ${text(d.access_coverage.total)} chunks (${text(accessPct)}%)</div>
      </div>
      <div class="health-card card">
        <div class="health-card-title">Tag Coverage</div>
        <div class="health-gauge">
          <div class="health-gauge-bar" style="width:${tagPct}%"></div>
        </div>
        <div class="health-card-detail">${text(d.tag_coverage.tagged)} / ${text(d.tag_coverage.total)} chunks (${text(tagPct)}%)</div>
      </div>
      <div class="health-card card">
        <div class="health-card-title">Dead Memories</div>
        <div class="health-gauge">
          <div class="health-gauge-bar health-gauge-warn" style="width:${deadPct}%"></div>
        </div>
        <div class="health-card-detail">${text(deadPct)}% never accessed</div>
      </div>
      ${scopedCard('Sessions', d.sessions, b => `
        <div class="stat-value">${text(b.total)}</div>
        <div class="health-card-detail">${text(b.active)} active</div>`)}
      ${scopedCard('Working Memory', d.working_memory, b => `
        <div class="stat-value">${text(b.total)}</div>
        <div class="health-card-detail">${text(b.promoted)} promoted</div>`)}
      <div class="health-card card">
        <div class="health-card-title">Cross-References</div>
        <div class="stat-value">${text(d.cross_references)}</div>
      </div>
    </div>
    ${d.top_accessed.length ? `
    <div class="health-section">
      <h3>Top Accessed</h3>
      <table class="harness-table"><thead><tr><th>ID</th><th>Content</th><th>Count</th></tr></thead>
      <tbody>${d.top_accessed.map(r => `<tr><td class="mono">${escapeHtml(String(r.id || '').slice(0,8))}</td><td>${escapeHtml(String(truncate(r.content, 80)))}</td><td>${text(r.access_count)}</td></tr>`).join('')}</tbody></table>
    </div>` : ''}
    ${d.namespace_distribution.length ? `
    <div class="health-section">
      <h3>Namespace Distribution</h3>
      <table class="harness-table"><thead><tr><th>Namespace</th><th>Chunks</th></tr></thead>
      <tbody>${d.namespace_distribution.map(r => `<tr><td>${text(r.namespace)}</td><td>${text(r.count)}</td></tr>`).join('')}</tbody></table>
    </div>` : ''}
  `;
}

async function loadHarnessHealth() {
  // Sequence token: a slower earlier fetch must not repaint over a newer one.
  const seq = ++_healthSeq;
  _healthView = { kind: 'loading' };
  _paintHealth();
  try {
    const d = await api('GET', '/api/eval');
    if (seq !== _healthSeq) return;
    _healthView = { kind: 'ready', data: d };
  } catch (e) {
    if (seq !== _healthSeq) return;
    _healthView = { kind: 'error', detail: e.message };
  }
  _paintHealth();
}

// Re-localize the health panel from cached state on a language toggle.
window.addEventListener('langchange', () => {
  if (_healthView) _paintHealth();
});

qs('health-refresh-btn')?.addEventListener('click', loadHarnessHealth);


// ADR-0006 PR-B (Axis E.1 audit surface): the GUI view of ``privacy.snapshot()``
// — process-lifetime redaction counters (blocked / bypassed / exempted / pass
// / project_shared) totalled and broken down per write surface. Mirrors the MCP
// ``mem_add_redaction_stats`` tool. Surface names are internal constants but
// escaped defensively; outcome labels come from ``t()`` (trusted locale).
async function loadRedactionStats() {
  const report = qs('redaction-stats-report');
  if (!report) return;
  renderPageState(report, { kind: 'loading', message: t('common.loading') });
  try {
    const d = await api('GET', '/api/privacy/stats');
    const outcomes = (d && d.outcomes) || {};
    const byTool = (d && d.by_tool) || {};
    // Fixed outcome set (privacy._VALID_OUTCOMES); ordered so the two "blocked"
    // variants sit together and the two bypass mechanisms — the one-shot
    // "bypassed" (force_unsafe) and the standing "exempted" (a file's own
    // frontmatter declaration, #2076) — read before the benign "pass".
    const OUTCOMES = ['blocked', 'blocked_project_shared', 'bypassed', 'exempted', 'pass'];
    const label = (k) => t(`settings.redaction.outcome.${k}`);
    const cards = OUTCOMES.map(k => `
      <div class="health-card card">
        <div class="health-card-title">${label(k)}</div>
        <div class="stat-value">${Number(outcomes[k]) || 0}</div>
      </div>`).join('');
    const surfaces = Object.keys(byTool).sort();
    const table = surfaces.length ? `
      <div class="health-section">
        <h3>${t('settings.redaction.by_tool_heading')}</h3>
        <table class="harness-table">
          <thead><tr><th>${t('settings.redaction.surface_col')}</th>${
            OUTCOMES.map(k => `<th>${label(k)}</th>`).join('')}</tr></thead>
          <tbody>${surfaces.map(s => `<tr><td class="mono">${escapeHtml(s)}</td>${
            OUTCOMES.map(k => `<td>${Number(byTool[s] && byTool[s][k]) || 0}</td>`).join('')}</tr>`).join('')}</tbody>
        </table>
      </div>` : `<div class="page-state page-state--empty"><span class="page-state-message">${t('settings.redaction.empty')}</span></div>`;
    report.innerHTML = `<div class="health-grid">${cards}</div>${table}`;
  } catch (e) {
    const msg = (e && e.message) || String(e);
    renderPageState(report, { kind: 'error', message: t('settings.redaction.load_failed'), detail: msg, retry: loadRedactionStats });
  }
}

qs('redaction-stats-refresh-btn')?.addEventListener('click', loadRedactionStats);

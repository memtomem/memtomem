/**
 * Namespace filter dropdowns + Namespaces CRUD tab.
 *
 * Depends on globals from app.js. Loaded AFTER app.js.
 */

// ---------------------------------------------------------------------------
// Namespace grouping helpers
// ---------------------------------------------------------------------------

/**
 * Group namespaces by their colon-delimited prefix.
 *
 * Splits on the **first** colon only — e.g. `claude-memory:slug-a` yields
 * prefix `claude-memory`.  If the namespace format migrates to 3-depth
 * (`claude:<project>:memory`), the first-colon split still produces a
 * reasonable top-level group (`claude`).  Revisit if deeper grouping is
 * needed.
 *
 * Single-member prefix groups are demoted to ungrouped to avoid a
 * collapsed group of one.
 */
function _groupNamespaces(namespaces) {
  const prefixMap = new Map();
  const ungrouped = [];

  namespaces.forEach(ns => {
    const colonIdx = ns.namespace.indexOf(':');
    if (colonIdx > 0) {
      const prefix = ns.namespace.slice(0, colonIdx);
      if (!prefixMap.has(prefix)) prefixMap.set(prefix, []);
      prefixMap.get(prefix).push(ns);
    } else {
      ungrouped.push(ns);
    }
  });

  const groups = [];
  for (const [prefix, members] of prefixMap) {
    if (members.length === 1) {
      ungrouped.push(members[0]);
    } else {
      const totalChunks = members.reduce((s, m) => s + m.chunk_count, 0);
      members.sort((a, b) => b.chunk_count - a.chunk_count);
      groups.push({ prefix, members, totalChunks });
    }
  }

  // Primary: totalChunks desc, secondary: prefix alphabetical
  groups.sort((a, b) => b.totalChunks - a.totalChunks || a.prefix.localeCompare(b.prefix));
  ungrouped.sort((a, b) => b.chunk_count - a.chunk_count);
  return { groups, ungrouped };
}

function _namespaceDropdownGroupName(nsName) {
  if (nsName === 'default') return 'Default';
  if (nsName.startsWith('claude-memory:') || nsName.startsWith('claude:')) return 'Claude';
  if (nsName.startsWith('codex:') || nsName.startsWith('openai:')) return 'OpenAI';
  if (nsName.startsWith('agent-runtime:')) return 'Agents';
  if (nsName.includes(':')) return 'Scoped';
  return 'User';
}

function _namespaceDropdownBuckets(namespaces) {
  const sorted = [...namespaces].sort((a, b) => (
    (a.namespace === 'default' ? -1 : b.namespace === 'default' ? 1 : 0)
    || b.chunk_count - a.chunk_count
    || a.namespace.localeCompare(b.namespace)
  ));
  const buckets = new Map();
  sorted.forEach(ns => {
    const group = _namespaceDropdownGroupName(ns.namespace);
    if (!buckets.has(group)) buckets.set(group, []);
    buckets.get(group).push(ns);
  });
  const preferred = ['Default', 'User', 'Claude', 'OpenAI', 'Agents', 'Scoped'];
  const names = [
    ...preferred.filter(name => buckets.has(name)),
    ...[...buckets.keys()].filter(name => !preferred.includes(name)).sort(),
  ];
  return names.map(name => ({ name, members: buckets.get(name) || [] }));
}

// ---------------------------------------------------------------------------
// Namespace filter dropdowns + Namespaces tab
// ---------------------------------------------------------------------------

let _namespaceDropdownGen = 0;
let _namespaceDropdownLoad = null;
let _namespaceDropdownsLoaded = false;

function _namespaceDropdownReadiness() {
  return _namespaceDropdownLoad?.promise ?? _namespaceDropdownsLoaded;
}

function loadNamespaceDropdowns() {
  const gen = ++_namespaceDropdownGen;
  // Share the wait across overlapping loads. A superseded request can be
  // slower than the latest one (or never finish), so only the latest settles it.
  if (!_namespaceDropdownLoad) {
    let finish;
    const promise = new Promise(resolve => { finish = resolve; });
    _namespaceDropdownLoad = { promise, finish };
  }
  const { promise } = _namespaceDropdownLoad;
  _loadNamespaceDropdowns(gen);
  return promise;
}

async function _loadNamespaceDropdowns(gen) {
  // GET /api/namespaces is mounted in both prod and dev tiers via the
  // namespaces_read router (web/app.py _PROD_ROUTERS). The admin (CRUD)
  // surface stays dev-only — see loadNamespacesTab below.
  try {
    const data = await api('GET', '/api/namespaces');
    if (gen !== _namespaceDropdownGen) return;
    const namespaces = data.namespaces || [];
    const buckets = _namespaceDropdownBuckets(namespaces);
    ['ns-filter', 'tl-namespace', 'exp-namespace'].forEach(id => {
      const sel = document.getElementById(id);
      if (!sel) return;
      const current = sel.value;
      // Keep first option (All Namespaces), remove rest + optgroups
      while (sel.children.length > 1) sel.removeChild(sel.lastChild);
      buckets.forEach(bucket => {
        if (bucket.name === 'Default') {
          bucket.members.forEach(ns => {
            const opt = document.createElement('option');
            opt.value = ns.namespace;
            opt.textContent = `${ns.namespace} (${ns.chunk_count})`;
            sel.appendChild(opt);
          });
          return;
        }
        const optgroup = document.createElement('optgroup');
        const totalChunks = bucket.members.reduce((s, ns) => s + ns.chunk_count, 0);
        optgroup.label = `${bucket.name} (${totalChunks})`;
        bucket.members.forEach(ns => {
          const opt = document.createElement('option');
          opt.value = ns.namespace;
          opt.textContent = `${ns.namespace} (${ns.chunk_count})`;
          optgroup.appendChild(opt);
        });
        sel.appendChild(optgroup);
      });
      if (current) {
        sel.value = current;
        if (sel.value !== current) sel.value = '';
      }
    });
    _namespaceDropdownsLoaded = true;
  } catch (e) {
    if (gen !== _namespaceDropdownGen) return;
    _namespaceDropdownsLoaded = false;
    console.warn('[ns-dropdown]', e);
  } finally {
    if (gen === _namespaceDropdownGen) {
      const { finish } = _namespaceDropdownLoad;
      _namespaceDropdownLoad = null;
      finish();
    }
  }
}

// Tab-switch triggers (app.js activateTab) and mutation handlers below
// re-invoke loadNamespaceDropdowns after STATE.uiMode is known. The initial
// boot-time populate is driven from _applyUiModeFilter once ui-mode has
// resolved — running here would always race initUiMode and no-op.

// Namespaces tab
qs('ns-refresh-btn').addEventListener('click', loadNamespacesTab);

function _buildNsCard(ns, defaultNs) {
  const card = document.createElement('div');
  card.className = 'ns-card';

  const dot = document.createElement('span');
  dot.className = 'ns-color-dot';
  dot.style.backgroundColor = safeCssColor(ns.color, 'var(--muted)');

  const name = document.createElement('span');
  name.className = 'ns-name';
  name.textContent = ns.namespace;
  if (ns.namespace === defaultNs) {
    const badge = document.createElement('span');
    badge.className = 'badge badge-blue';
    badge.style.marginLeft = '6px';
    badge.style.fontSize = '0.7rem';
    badge.textContent = 'Default';
    name.appendChild(badge);
  }

  const desc = document.createElement('span');
  desc.className = 'ns-desc';
  desc.textContent = ns.description || '';

  const count = document.createElement('span');
  count.className = 'ns-count';
  count.textContent = t('settings.ns.group_chunks', { count: ns.chunk_count });

  const actions = document.createElement('span');
  actions.className = 'ns-actions';

  const editBtn = document.createElement('button');
  editBtn.className = 'btn-ghost btn-xs';
  editBtn.textContent = 'Edit';
  editBtn.addEventListener('click', () => editNamespaceMeta(ns, card));

  const sourcesBtn = document.createElement('button');
  sourcesBtn.className = 'btn-ghost btn-xs';
  sourcesBtn.textContent = 'Sources';
  sourcesBtn.title = `View sources in namespace '${ns.namespace}'`;
  sourcesBtn.addEventListener('click', () => navigateToSourcesByNs(ns.namespace));

  actions.appendChild(sourcesBtn);
  actions.appendChild(editBtn);

  // Rename + Delete are admin-only verbs (chunk-migration risk; ADR-0007
  // defers them to a separate ADR with chunk-id stability design). The
  // backend routes live on admin_router → _DEV_ONLY_ROUTERS, so calling
  // them in prod would 404. Keep the buttons in dev only.
  if (STATE.uiMode === 'dev') {
    const renameBtn = document.createElement('button');
    renameBtn.className = 'btn-ghost btn-xs';
    renameBtn.textContent = 'Rename';
    renameBtn.addEventListener('click', () => renameNamespace(ns.namespace));

    const delBtn = document.createElement('button');
    delBtn.className = 'btn-danger btn-xs';
    delBtn.dataset.i18n = 'common.delete';
    delBtn.textContent = t('common.delete');
    delBtn.addEventListener('click', () => deleteNamespace(ns.namespace));

    actions.appendChild(renameBtn);
    actions.appendChild(delBtn);
  }

  card.appendChild(dot);
  card.appendChild(name);
  card.appendChild(desc);
  card.appendChild(count);
  card.appendChild(actions);
  return card;
}

async function loadNamespacesTab() {
  // The tab is prod-visible after ADR-0007. The Edit button calls
  // PATCH /api/namespaces/{name}, mounted on the prod-tier read router
  // (cosmetic edit doesn't migrate chunks). Rename + Delete buttons are
  // gated to dev mode in `_buildNsCard` because their backend routes stay
  // on admin_router until chunk-id stability lands (ADR-0005 follow-up).
  const list = qs('ns-list');
  panelLoading(list);

  try {
    const data = await api('GET', '/api/namespaces');
    const namespaces = data.namespaces || [];
    if (!namespaces.length) {
      list.innerHTML = emptyState('🗂', t('settings.ns.empty.title'), t('settings.ns.empty.body'), {
        href: 'https://github.com/memtomem/memtomem/blob/main/docs/guides/configuration.md#namespace',
        label: t('settings.ns.empty.cta'),
      });
      return;
    }
    list.innerHTML = '';
    const defaultNs = STATE.serverConfig?.namespace?.default_namespace || 'default';
    const { groups, ungrouped } = _groupNamespaces(namespaces);

    // Render collapsible groups
    groups.forEach(g => {
      const group = document.createElement('div');
      group.className = 'ns-group';

      const header = document.createElement('div');
      header.className = 'ns-group-header';
      header.setAttribute('role', 'button');
      header.setAttribute('aria-expanded', 'true');
      header.innerHTML = `<span class="ns-group-chevron">&#9660;</span>`
        + `<span class="ns-group-name">${escapeHtml(g.prefix)}</span>`
        + `<span class="badge badge-blue">${g.members.length}</span>`
        + `<span class="ns-group-chunks">${t('settings.ns.group_chunks', { count: g.totalChunks })}</span>`;
      header.addEventListener('click', () => {
        group.classList.toggle('collapsed');
        header.setAttribute('aria-expanded', String(!group.classList.contains('collapsed')));
      });

      const items = document.createElement('div');
      items.className = 'ns-group-items';
      g.members.forEach(ns => items.appendChild(_buildNsCard(ns, defaultNs)));

      group.appendChild(header);
      group.appendChild(items);
      list.appendChild(group);
    });

    // Render ungrouped cards
    ungrouped.forEach(ns => list.appendChild(_buildNsCard(ns, defaultNs)));
  } catch (err) {
    list.innerHTML = `<div class="status-msg err">${escapeHtml(err.message)}</div>`;
  }
}

function editNamespaceMeta(ns, card) {
  // Close any existing edit form
  const existing = card.querySelector('.ns-edit-form');
  if (existing) { existing.remove(); return; }

  const form = document.createElement('div');
  form.className = 'ns-edit-form';
  form.innerHTML = `
    <div class="ns-edit-row">
      <label>Description</label>
      <input type="text" class="ns-edit-desc" value="${escapeAttr(ns.description || '')}" placeholder="Add a description..." />
    </div>
    <div class="ns-edit-row">
      <label>Color</label>
      <input type="color" class="ns-edit-color" value="${safeCssColor(ns.color, '#808080')}" />
      <button class="btn-ghost btn-xs ns-edit-reset-color">Reset</button>
    </div>
    <div class="ns-edit-actions">
      <button class="btn-ghost btn-xs ns-edit-cancel" data-i18n="common.cancel">${t('common.cancel')}</button>
      <button class="btn-primary btn-xs ns-edit-save" data-i18n="common.save">${t('common.save')}</button>
    </div>
  `;

  // A color input only holds #rrggbb, so it cannot show every stored color
  // (#abc reads #aabbcc, a non-hex value reads as the gray fallback). Save
  // therefore sends `color` only when the user touched the picker or pressed
  // Reset, never by comparing what the input shows with what it showed first.
  let colorTouched = false;
  const markColorTouched = () => { colorTouched = true; };

  form.querySelector('.ns-edit-cancel').addEventListener('click', () => form.remove());
  form.querySelector('.ns-edit-reset-color').addEventListener('click', () => {
    form.querySelector('.ns-edit-color').value = '#808080';
    markColorTouched();
  });
  form.querySelector('.ns-edit-color').addEventListener('input', markColorTouched);
  form.querySelector('.ns-edit-color').addEventListener('change', markColorTouched);
  form.querySelector('.ns-edit-save').addEventListener('click', async () => {
    const desc = form.querySelector('.ns-edit-desc').value.trim();
    const colorVal = form.querySelector('.ns-edit-color').value;
    const body = { description: desc };
    // Default gray means "no color", so it clears the stored one.
    if (colorTouched) body.color = colorVal === '#808080' ? '' : colorVal;
    try {
      await api('PATCH', `/api/namespaces/${encodeURIComponent(ns.namespace)}`, body);
      showToast(t('toast.ns_updated'), 'success');
      loadNamespacesTab();
      loadNamespaceDropdowns();
    } catch (err) {
      // The server scans the description and has no bypass for it (#3352),
      // so this is a plain refusal: no confirm-and-retry, unlike /api/add.
      if (err instanceof RedactionBlockedError) {
        // Label rules also match prose that names a credential without
        // holding one (#3354), so that refusal says what to reword.
        const key = err.labelOnly === true
          ? 'toast.ns_description_redaction_blocked_label'
          : 'toast.ns_description_redaction_blocked';
        showToast(t(key, { hits: err.hits }), 'error');
        return;
      }
      showToast(t('toast.error', { error: err.message }), 'error');
    }
  });

  card.appendChild(form);
  form.querySelector('.ns-edit-desc').focus();
}

async function renameNamespace(oldName) {
  const newName = prompt('New namespace name:', oldName);
  if (!newName || newName === oldName) return;
  try {
    await api('POST', `/api/namespaces/${encodeURIComponent(oldName)}/rename`, { new_name: newName });
    showToast(t('toast.ns_renamed', { oldName, newName }), 'success');
    STATE.lastResults.forEach(r => { if (r.chunk.namespace === oldName) r.chunk.namespace = newName; });
    if (STATE.lastResults.length) renderResults(STATE.lastResults);
    loadNamespacesTab();
    loadNamespaceDropdowns();
  } catch (err) {
    showToast(t('toast.rename_failed', { error: err.message }), 'error');
  }
}

async function deleteNamespace(name) {
  const ok = await showConfirm({
    title: t('confirm.ns_delete_title'),
    message: t('confirm.ns_delete_msg', { name }),
    confirmText: t('common.delete'),
  });
  if (!ok) return;
  try {
    const data = await api('DELETE', `/api/namespaces/${encodeURIComponent(name)}`);
    showToast(t('toast.ns_deleted', { count: data.deleted, name }), 'success');
    STATE.lastResults = STATE.lastResults.filter(r => r.chunk.namespace !== name);
    renderResults(STATE.lastResults);
    _markDataStale();
    loadNamespacesTab();
    loadNamespaceDropdowns();
    loadStats();
  } catch (err) {
    showToast(t('toast.delete_failed', { error: err.message }), 'error');
  }
}

// ═══════════════════════════════════════════════════════════════════════════
// Phase 1a: Saved Searches — Star button + history dropdown integration
// ═══════════════════════════════════════════════════════════════════════════

// JS owns #save-star-btn's title/aria-label because the label is
// state-dependent (the next action — Save vs Remove — flips with the glyph).
// The HTML element therefore has no data-i18n-title / data-i18n-aria-label:
// applyDOM() would otherwise reset both attributes to search.save_title on
// every langchange, silently announcing "Save current search" while the
// button is in the starred (unsave) state. Mirrors the #view-toggle pattern.
function _syncSaveStar() {
  const btn = qs('save-star-btn');
  if (!btn) return;
  const q = qs('search-input').value.trim();
  const isSaved = q.length > 0 && _getSavedQueries().some(s => s.query === q);
  const label = isSaved ? t('search.unsave_title') : t('search.save_title');
  btn.textContent = isSaved ? '★' : '☆';
  btn.classList.toggle('starred', isSaved);
  btn.title = label;
  btn.setAttribute('aria-label', label);
}

qs('save-star-btn').addEventListener('click', () => {
  const q = qs('search-input').value.trim();
  if (!q) { showToast(t('toast.enter_query'), 'error'); return; }
  const list = _getSavedQueries();
  const exists = list.some(s => s.query === q);
  if (exists) {
    const idx = list.findIndex(s => s.query === q);
    list.splice(idx, 1);
    _setSavedQueries(list);
    showToast(t('toast.search_removed'), 'info');
  } else {
    const name = q.length > 40 ? q.slice(0, 40) + '…' : q;
    list.push(_savedSearchEntry(name, q));
    _setSavedQueries(list);
    showToast(t('toast.query_saved', { name }), 'success');
  }
  _syncSaveStar();
  _renderSavedSelect();
  _renderSavedBar();
});

qs('search-input').addEventListener('input', _syncSaveStar);
window.addEventListener('langchange', _syncSaveStar);

// ═══════════════════════════════════════════════════════════════════════════
// Phase 1b: Related Chunks — auto-load on detail view
// ═══════════════════════════════════════════════════════════════════════════

let _relatedResults = [];

const _loadRelated = debounce(async function _loadRelatedChunks(chunkId, content) {
  const panel = qs('related-panel');
  const list = qs('related-list');
  const preview = qs('related-preview');
  const chevron = qs('related-chevron');
  const countEl = qs('related-count');
  _relatedResults = [];
  hide(list); hide(preview);
  chevron.classList.remove('open');
  countEl.textContent = '';
  show(panel);
  try {
    const query = content.slice(0, 300);
    const params = new URLSearchParams({ q: query, top_k: 6 });
    const data = await api('GET', `/api/search?${params}`);
    _relatedResults = (data.results || []).filter(r => String(r.chunk.id) !== String(chunkId)).slice(0, 5);
    countEl.textContent = _relatedResults.length || '';
    if (!_relatedResults.length) {
      countEl.textContent = '0';
    }
    _renderRelatedList();
  } catch {
    countEl.textContent = '!';
  }
}, 500);

function _renderRelatedList() {
  const list = qs('related-list');
  if (!_relatedResults.length) {
    list.innerHTML = '<div class="empty-state" style="height:40px"><span>No related chunks</span></div>';
    return;
  }
  list.innerHTML = _relatedResults.map(r => `
    <div class="similar-item" data-id="${escapeAttr(String(r.chunk.id))}">
      <div class="similar-item-header">
        <span class="result-type-dot" style="background:${fileTypeColor(r.chunk.source_file || '')}"></span>
        <span style="font-size:0.78rem;font-family:var(--mono)">${escapeHtml(basename(r.chunk.source_file || ''))}</span>
        <span class="score-badge">${r.score.toFixed(3)}</span>
      </div>
      <div class="similar-item-snippet">${escapeHtml(_resultSnippet(r, 90, null))}</div>
    </div>
  `).join('');
  list.querySelectorAll('.similar-item').forEach(el => {
    el.addEventListener('click', () => {
      const match = _relatedResults.find(r => String(r.chunk.id) === el.dataset.id);
      if (match) _showRelatedPreview(match, el);
    });
  });
}

function _showRelatedPreview(r, itemEl) {
  const preview = qs('related-preview');
  const src = r.chunk.source_file || '';
  const isMarkdown = _isMarkdownSource(src);
  const asMarkdown = isMarkdown && typeof marked !== 'undefined';
  // A candidate block waits in the box for the server's answer, as in the
  // detail view (#3706): it is never handed to ``marked`` while it may be
  // frontmatter.
  const span = asMarkdown && _mayOpenWithFrontmatter(r.chunk)
    ? _leadingFrontmatter(r.chunk.content) : null;
  const rendered = asMarkdown
    ? _markdownHtml(r.chunk.content, span)
    : `<pre style="white-space:pre-wrap;font-size:0.82rem">${escapeHtml(r.chunk.content)}</pre>`;

  preview.innerHTML = `
    <div class="related-preview-header">
      <span style="font-family:var(--mono)">${escapeHtml(basename(src))}</span>
      <span class="score-badge">${r.score.toFixed(3)}</span>
      <span style="color:var(--muted);font-size:0.72rem">L${r.chunk.start_line}–${r.chunk.end_line}</span>
    </div>
    <div class="related-preview-content${isMarkdown ? ' md-preview' : ''}" data-note-content>${rendered}</div>
    <div class="related-preview-actions">
      <button class="btn-primary btn-xs" id="related-go-btn">Go to this chunk</button>
      <button class="btn-ghost btn-xs" id="related-preview-close">Close</button>
    </div>`;
  show(preview);
  preview.scrollIntoView({ behavior: 'smooth', block: 'nearest' });

  // Highlight active item
  qs('related-list').querySelectorAll('.similar-item').forEach(el => el.classList.remove('active'));
  if (itemEl) itemEl.classList.add('active');

  qs('related-go-btn').addEventListener('click', () => {
    document.querySelectorAll('.result-item').forEach(i => i.classList.remove('selected'));
    showDetail(r);
  });
  qs('related-preview-close').addEventListener('click', () => {
    hide(preview);
    if (itemEl) itemEl.classList.remove('active');
  });

  if (span !== null) {
    _settleRelatedFrontmatter(r.chunk, preview.querySelector('.related-preview-content'));
  }
}

// Keeps the boxed block when the server certifies it as the note's frontmatter
// (#3030), and renders the content as Markdown on a negative or failed answer.
// ``contentEl`` is the element of the preview that asked: every preview builds a
// new one, so a replaced preview's node is detached. An answer for an earlier
// detail selection is dropped, as the detail view drops it.
async function _settleRelatedFrontmatter(chunk, contentEl) {
  const gen = _frontmatterGen;
  let leading = false;
  try {
    const resp = await api('GET', `/api/chunks/${chunk.id}/frontmatter`);
    leading = !!(resp && resp.leading);
  } catch (_err) {
    // A display hint: the note renders as Markdown, as it always has.
  }
  if (leading || gen !== _frontmatterGen || !contentEl.isConnected) return;
  contentEl.innerHTML = _markdownHtml(chunk.content, null);
}

// Toggle related list open/close
qs('related-toggle').addEventListener('click', () => {
  const list = qs('related-list');
  const chevron = qs('related-chevron');
  if (list.hidden) {
    show(list);
    chevron.classList.add('open');
  } else {
    hide(list);
    hide(qs('related-preview'));
    chevron.classList.remove('open');
  }
});

// Hook into showDetail to auto-load related chunks
const _origShowDetail = showDetail;
showDetail = function(r) {
  _origShowDetail(r);
  _loadRelated(r.chunk.id, r.chunk.content);
};

// Compare removed — use dedup tab for chunk comparison

// ═══════════════════════════════════════════════════════════════════════════
// Phase 2b: Dashboard Charts — D3 Donut + GitHub-style Heatmap
// ═══════════════════════════════════════════════════════════════════════════

// Override _renderNsChart to use D3 donut
const _origRenderNsChart = _renderNsChart;
_renderNsChart = function(namespaces) {
  const chart = qs('home-ns-chart');
  if (!namespaces.length || typeof d3 === 'undefined') {
    _origRenderNsChart(namespaces);
    return;
  }

  const allSorted = [...namespaces].sort((a, b) => b.chunk_count - a.chunk_count);
  const sorted = allSorted.slice(0, 6);
  const hiddenCount = Math.max(0, allSorted.length - sorted.length);
  const total = sorted.reduce((s, ns) => s + ns.chunk_count, 0);
  const palette = ['#6c8fff', '#4caf7d', '#e0a800', '#a29bfe', '#e17055', '#00cec9', '#fd79a8', '#636e72'];

  const size = 130, radius = 55;
  chart.innerHTML = '';
  chart.classList.remove('home-bar-chart');
  chart.classList.add('home-ns-d3');

  const svg = d3.select(chart).append('svg')
    .attr('viewBox', `0 0 ${size} ${size}`)
    .attr('preserveAspectRatio', 'xMidYMid meet')
    .style('max-width', `${size}px`)
    .style('margin', '0 auto')
    .style('display', 'block');

  const g = svg.append('g').attr('transform', `translate(${size / 2},${size / 2})`);

  const pie = d3.pie().value(d => d.chunk_count).sort(null);
  const arc = d3.arc().innerRadius(radius * 0.58).outerRadius(radius);

  g.selectAll('path').data(pie(sorted)).join('path')
    .attr('d', arc)
    .attr('fill', (d, i) => safeCssColor(d.data.color, palette[i % palette.length]))
    .attr('stroke', 'var(--surface)')
    .attr('stroke-width', 2)
    .attr('tabindex', 0)
    .attr('role', 'button')
    .attr('aria-label', d => _homeNsActionLabel(d.data.namespace, d.data.chunk_count))
    .style('cursor', 'pointer')
    .on('mouseover', function(event, d) {
      d3.select(this).attr('opacity', 0.8);
      centerText.text(`${d.data.chunk_count}`);
    })
    .on('mouseout', function() {
      d3.select(this).attr('opacity', 1);
      centerText.text(total);
    })
    .on('click', (event, d) => {
      navigateToSourcesByNs(d.data.namespace);
    })
    .on('keydown', (event, d) => {
      if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        navigateToSourcesByNs(d.data.namespace);
      }
    });

  const centerText = g.append('text')
    .attr('class', 'd3-donut-center')
    .text(total);

  // Legend below the chart as a wrapping row
  const legend = document.createElement('div');
  legend.className = 'ns-legend-row';
  legend.innerHTML = sorted.map((ns, i) => {
    const c = safeCssColor(ns.color, palette[i % palette.length]);
    const nsName = String(ns.namespace || '');
    const nsAttr = escapeAttr(nsName);
    const label = escapeHtml(formatNsLabel(nsName));
    const actionLabel = escapeAttr(_homeNsActionLabel(nsName, ns.chunk_count));
    return `<div class="ns-legend-item">
      <button class="ns-legend-action" type="button" data-home-ns="${nsAttr}" aria-label="${actionLabel}">
        <span class="ns-legend-dot" style="background:${c}"></span>
        <span class="ns-legend-label" title="${nsAttr}">${label}</span>
        <span class="ns-legend-count">${ns.chunk_count.toLocaleString()}</span>
      </button>
      <details class="home-ns-detail ns-legend-detail">
        <summary aria-label="Show full namespace ${nsAttr}">Full</summary>
        <span>${escapeHtml(nsName)}</span>
      </details>
    </div>`;
  }).join('') + (hiddenCount
    ? `<button class="home-ns-more" type="button" data-home-ns-more="true">+ ${hiddenCount.toLocaleString()} more in Namespaces</button>`
    : '');
  chart.appendChild(legend);
  _bindHomeNsChartActions(chart);
};

// ═══════════════════════════════════════════════════════════════════════════
// ═══════════════════════════════════════════════════════════════════════════
// Phase 4a: Command Palette (Cmd+K)
// ═══════════════════════════════════════════════════════════════════════════

function _buildCommands() {
  // Only list destinations the current mode actually exposes — otherwise Simple
  // mode (S2.2) would offer Tags / Timeline / Dedup / Export commands that just
  // redirect away with a toast, and dev-tier entries would leak in prod. Route
  // through the same predicates the nav guards use so the palette matches the
  // visible surface. (Both are app.js globals; guard for load order.)
  const visibleTabs = new Set(
    typeof _visibleMainTabs === 'function' ? _visibleMainTabs() : [],
  );
  const visibleSections = new Set(
    typeof _visibleSettingsSections === 'function' ? _visibleSettingsSections() : [],
  );
  const tabs = [
    { icon: '🏠', label: t('cmd.nav.home'), action: () => activateTab('home'), hint: '1', tab: 'home' },
    { icon: '🔍', label: t('cmd.nav.search'), action: () => activateTab('search'), hint: '2', tab: 'search' },
    { icon: '📁', label: t('cmd.nav.sources'), action: () => activateTab('sources'), hint: '3', tab: 'sources' },
    { icon: '📥', label: t('cmd.nav.index'), action: () => activateTab('index'), hint: '4', tab: 'index' },
    { icon: '🏷', label: t('cmd.nav.tags'), action: () => activateTab('tags'), hint: '5', tab: 'tags' },
    { icon: '📅', label: t('cmd.nav.timeline'), action: () => activateTab('timeline'), hint: '6', tab: 'timeline' },
    { icon: '⚙', label: t('cmd.nav.settings'), action: () => activateTab('settings'), hint: '7', tab: 'settings' },
  ].filter(c => visibleTabs.has(c.tab));

  const settings = [
    { icon: '🔧', label: t('cmd.open.config'), action: () => { activateTab('settings'); switchSettingsSection('config'); }, section: 'config' },
    { icon: '📋', label: t('cmd.open.dedup'), action: () => { activateTab('settings'); switchSettingsSection('dedup'); }, section: 'dedup' },
    { icon: '📦', label: t('cmd.open.export_import'), action: () => { activateTab('settings'); switchSettingsSection('export'); }, section: 'export' },
  ].filter(c => visibleSections.has(c.section));

  const actions = [
    { icon: '🔍', label: t('cmd.action.focus_search'), action: () => { activateTab('search'); qs('search-input').focus(); }, hint: '/' },
    { icon: '🌗', label: t('cmd.action.toggle_theme'), action: () => qs('theme-toggle').click() },
    { icon: '⌨', label: t('cmd.action.keyboard_shortcuts'), action: () => window.openShortcutsModal(), hint: '?' },
  ];

  // Dynamic: recent sources, from Home's snapshot, which each dashboard load
  // refreshes. The Sources tab's list is its own and no longer shared (#2571).
  const sources = (STATE.homeSources || []).slice(0, 5).map(s => ({
    icon: '📄', label: t('cmd.open_source', { name: basename(s.path) }), action: () => _navigateToSource(s.path), hint: 'source',
  }));

  return [
    { group: t('cmd.group.navigation'), items: tabs },
    { group: t('cmd.group.settings'), items: settings },
    { group: t('cmd.group.actions'), items: actions },
    ...(sources.length ? [{ group: t('cmd.group.recent_sources'), items: sources }] : []),
  ];
}

let _cmdPaletteRelease = null;
function _openCmdPalette() {
  STATE.cmdPaletteOpen = true;
  const modal = qs('cmd-palette');
  const input = qs('cmd-input');
  show(modal);
  // cmd-palette navigates items with ArrowUp/Down (cmd-input keydown). The
  // helper Tab-trap is here only to prevent Tab leaking to background — a
  // single-focusable cycle just refocuses the input, which is what we want.
  _cmdPaletteRelease = window.openModalA11y(modal, {
    focusables: () => [qs('cmd-input')],
  });
  input.value = '';
  input.focus();
  _renderCmdList('');
}

function _closeCmdPalette() {
  STATE.cmdPaletteOpen = false;
  hide(qs('cmd-palette'));
  if (_cmdPaletteRelease) { _cmdPaletteRelease(); _cmdPaletteRelease = null; }
}

window.openCmdPalette = _openCmdPalette;
window.registerModalCloser(qs('cmd-palette'), _closeCmdPalette);

function _renderCmdList(filter) {
  const list = qs('cmd-list');
  const commands = _buildCommands();
  const lower = filter.toLowerCase();
  let html = '';
  let firstId = null;
  let idx = 0;

  commands.forEach(group => {
    const filtered = group.items.filter(cmd => cmd.label.toLowerCase().includes(lower));
    if (!filtered.length) return;
    html += `<div class="cmd-group-label">${escapeHtml(group.group)}</div>`;
    filtered.forEach(cmd => {
      const id = `cmd-${idx}`;
      if (!firstId) firstId = id;
      html += `<div class="cmd-item" id="${id}" data-idx="${idx}">
        <span class="cmd-item-icon">${cmd.icon}</span>
        <span class="cmd-item-label">${escapeHtml(cmd.label)}</span>
        ${cmd.hint ? `<span class="cmd-item-hint">${escapeHtml(cmd.hint)}</span>` : ''}
      </div>`;
      idx++;
    });
  });

  list.innerHTML = html || `<div class="cmd-item" style="color:var(--muted)">${t('cmd.no_match')}</div>`;

  // Store flat command list for execution
  list._commands = [];
  commands.forEach(group => {
    group.items.filter(cmd => cmd.label.toLowerCase().includes(lower)).forEach(cmd => {
      list._commands.push(cmd);
    });
  });

  // Highlight first
  if (firstId) {
    list.querySelector(`#${firstId}`)?.classList.add('cmd-active');
  }

  // Click handlers
  list.querySelectorAll('.cmd-item[data-idx]').forEach(el => {
    el.addEventListener('click', () => {
      const cmd = list._commands[parseInt(el.dataset.idx)];
      _closeCmdPalette();
      if (cmd) cmd.action();
    });
  });
}

qs('cmd-input').addEventListener('input', () => _renderCmdList(qs('cmd-input').value));

qs('cmd-input').addEventListener('keydown', e => {
  const list = qs('cmd-list');
  const items = [...list.querySelectorAll('.cmd-item[data-idx]')];
  const active = list.querySelector('.cmd-active');
  const idx = active ? items.indexOf(active) : -1;

  if (e.key === 'ArrowDown') {
    e.preventDefault();
    if (active) active.classList.remove('cmd-active');
    const next = items[(idx + 1) % items.length];
    if (next) { next.classList.add('cmd-active'); next.scrollIntoView({ block: 'nearest' }); }
  } else if (e.key === 'ArrowUp') {
    e.preventDefault();
    if (active) active.classList.remove('cmd-active');
    const prev = items[(idx - 1 + items.length) % items.length];
    if (prev) { prev.classList.add('cmd-active'); prev.scrollIntoView({ block: 'nearest' }); }
  } else if (e.key === 'Enter') {
    e.preventDefault();
    if (active) {
      const cmd = list._commands[parseInt(active.dataset.idx)];
      _closeCmdPalette();
      if (cmd) cmd.action();
    }
  } else if (e.key === 'Escape') {
    _closeCmdPalette();
  }
});

qs('cmd-palette').addEventListener('click', e => {
  if (e.target === qs('cmd-palette')) _closeCmdPalette();
});

// ═══════════════════════════════════════════════════════════════════════════
// Phase 4b: Enhanced Keyboard Navigation
// ═══════════════════════════════════════════════════════════════════════════

// Extend existing keydown handler — we add a new listener that fires before
// We need to intercept certain keys
document.addEventListener('keydown', e => {
  // A11Y-3.1: when any modal-overlay is on screen the only global shortcut
  // that fires from this listener is Cmd+K-as-close — and only when the
  // command palette itself owns the top of the stack. Everything else
  // (Cmd+K open, tab numbers 1–7, Enter, Backspace, g-then-_) defers to
  // the modal's own key handlers so a stray hotkey can't pop a second
  // overlay on top of an already-open one. Esc lives in app.js / the
  // cmd-palette's own listener — never gated here.
  if (window.isAnyModalOpen()) {
    // Cmd/Ctrl+K is a modifier shortcut some browsers map to address-bar
    // focus; always swallow it while a modal is up so the default can't
    // escape the focus trap. When the palette owns the top, also toggle
    // it closed — preserves the bare-key dismissal that opened it.
    if ((e.metaKey || e.ctrlKey) && e.key === 'k') {
      e.preventDefault();
      if (window.isTopModal(qs('cmd-palette'))) _closeCmdPalette();
    }
    return;
  }

  // Cmd+K / Ctrl+K: Command Palette (close-while-open is handled above)
  if ((e.metaKey || e.ctrlKey) && e.key === 'k') {
    e.preventDefault();
    _openCmdPalette();
    return;
  }

  // Skip if in text field (except Esc / Cmd+K)
  if (_isTextField(e.target)) return;

  // Tab number shortcuts: 1-7
  const tabMap = { '1': 'home', '2': 'search', '3': 'sources', '4': 'index', '5': 'tags', '6': 'timeline', '7': 'settings' };
  if (tabMap[e.key] && !e.metaKey && !e.ctrlKey && !e.altKey) {
    e.preventDefault();
    activateTab(tabMap[e.key]);
    return;
  }

  // Enter: open selected result detail
  if (e.key === 'Enter') {
    if (e.target.closest?.('a[href]')) return;
    const selected = document.querySelector('.result-item.selected');
    if (selected) { e.preventDefault(); selected.click(); }
    return;
  }

  // Backspace: go back from detail to results
  if (e.key === 'Backspace') {
    if (window.innerWidth <= 768) {
      const layout = document.querySelector('.results-layout');
      if (layout && layout.classList.contains('mobile-detail')) {
        e.preventDefault();
        layout.classList.remove('mobile-detail');
        return;
      }
    }
    if (qs('detail-view') && !qs('detail-view').hidden) {
      e.preventDefault();
      clearDetail();
      return;
    }
  }

  // g then s: Go to Sources (vim-style 2-key)
  if (e.key === 'g' && !STATE.pendingGKey) {
    STATE.pendingGKey = true;
    setTimeout(() => { STATE.pendingGKey = false; }, 1000);
    return;
  }
  if (STATE.pendingGKey) {
    STATE.pendingGKey = false;
    if (e.key === 's') { e.preventDefault(); activateTab('sources'); return; }
    if (e.key === 'h') { e.preventDefault(); activateTab('home'); return; }
    if (e.key === 't') { e.preventDefault(); activateTab('tags'); return; }
    if (e.key === 'i') { e.preventDefault(); activateTab('index'); return; }
  }
}, true);

// ═══════════════════════════════════════════════════════════════════════════
// Phase 4c: Mobile Touch Gestures — swipe navigation in search results
// ═══════════════════════════════════════════════════════════════════════════

(function initTouchGestures() {
  const detailPanel = qs('detail-panel');
  if (!detailPanel) return;

  detailPanel.addEventListener('touchstart', e => {
    if (e.touches.length !== 1) return;
    STATE.touchStartX = e.touches[0].clientX;
    STATE.touchStartY = e.touches[0].clientY;
  }, { passive: true });

  detailPanel.addEventListener('touchend', e => {
    if (e.changedTouches.length !== 1) return;
    const dx = e.changedTouches[0].clientX - STATE.touchStartX;
    const dy = e.changedTouches[0].clientY - STATE.touchStartY;
    if (Math.abs(dy) > Math.abs(dx)) return; // vertical scroll, not swipe
    if (Math.abs(dx) < 50) return; // too short

    const items = [...document.querySelectorAll('.result-item')];
    if (!items.length) return;
    const cur = document.querySelector('.result-item.selected');
    const idx = cur ? items.indexOf(cur) : -1;

    if (dx > 0 && idx > 0) {
      // Swipe right → previous
      items[idx - 1].click();
      items[idx - 1].scrollIntoView({ block: 'nearest' });
    } else if (dx < 0 && idx < items.length - 1) {
      // Swipe left → next
      items[idx + 1].click();
      items[idx + 1].scrollIntoView({ block: 'nearest' });
    }
  }, { passive: true });
})();

// ═══════════════════════════════════════════════════════════════════════════
// Hook: Integrate treemap into dashboard
// ═══════════════════════════════════════════════════════════════════════════

// Treemap is now rendered inline in loadDashboard() — no monkey-patch needed.

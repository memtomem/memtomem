/**
 * Timeline tab — activity heatmap, chunk timeline, source timeline.
 *
 * Depends on globals from app.js. Loaded AFTER app.js.
 */

// ---------------------------------------------------------------------------
// Timeline Tab
// ---------------------------------------------------------------------------

let tlViewMode = 'chunks';
let currentTlChunks = null;
let currentTlHasMore = false;
let tlSelectedDate = null;
let _tlSourceDebounce = null;
let _tlReqSeq = 0;

// localDateKey / localTimeShort live in app.js (loaded first) so the
// Home activity heatmap can share the same local-zone helpers. See the
// comment block above their definition.

function _tlLocale() {
  const lang = typeof I18N !== 'undefined' && typeof I18N.lang === 'function' ? I18N.lang() : 'en';
  return lang === 'ko' ? 'ko-KR' : 'en-US';
}

function _tlLocalStartIso(ymd) {
  const parts = String(ymd || '').split('-').map(Number);
  if (parts.length !== 3 || parts.some(Number.isNaN)) return null;
  return new Date(parts[0], parts[1] - 1, parts[2], 0, 0, 0, 0).toISOString();
}

function _tlLocalNextDayIso(ymd) {
  const parts = String(ymd || '').split('-').map(Number);
  if (parts.length !== 3 || parts.some(Number.isNaN)) return null;
  return new Date(parts[0], parts[1] - 1, parts[2] + 1, 0, 0, 0, 0).toISOString();
}

function _syncTlViewToggle() {
  const chunksBtn = qs('tl-view-chunks');
  const filesBtn = qs('tl-view-files');
  if (chunksBtn) {
    chunksBtn.classList.toggle('tl-view-active', tlViewMode === 'chunks');
    chunksBtn.setAttribute('aria-pressed', String(tlViewMode === 'chunks'));
  }
  if (filesBtn) {
    filesBtn.classList.toggle('tl-view-active', tlViewMode === 'files');
    filesBtn.setAttribute('aria-pressed', String(tlViewMode === 'files'));
  }
}

function resetTimelinePanel() {
  hide(qs('tl-list'));
  hide(qs('tl-heatmap'));
  hide(qs('tl-stats'));
  const tlEmpty = qs('tl-empty');
  const emptyText = typeof t === 'function' ? t('timeline.empty_text') : 'Click Load to view the timeline';
  tlEmpty.innerHTML = emptyState('🕐', emptyText);
  show(tlEmpty);
}

qs('tl-load-btn').addEventListener('click', loadTimeline);
qs('tl-empty-load-btn')?.addEventListener('click', loadTimeline);

qs('tl-view-chunks').addEventListener('click', () => {
  if (tlViewMode === 'chunks') return;
  tlViewMode = 'chunks';
  _syncTlViewToggle();
  if (currentTlChunks) renderTimeline(currentTlChunks);
});
qs('tl-view-files').addEventListener('click', () => {
  if (tlViewMode === 'files') return;
  tlViewMode = 'files';
  _syncTlViewToggle();
  if (currentTlChunks) renderTimeline(currentTlChunks);
});

qs('tl-days').addEventListener('change', () => {
  const custom = qs('tl-date-custom');
  const isCustom = qs('tl-days').value === 'custom';
  custom.hidden = !isCustom;
  if (!isCustom) {
    loadTimeline();
  } else if (qs('tl-date-from')?.value || qs('tl-date-to')?.value) {
    loadTimeline();
  }
});

qs('tl-date-from')?.addEventListener('change', () => {
  if (qs('tl-days').value === 'custom') loadTimeline();
});
qs('tl-date-to')?.addEventListener('change', () => {
  if (qs('tl-days').value === 'custom') loadTimeline();
});
qs('tl-namespace')?.addEventListener('change', loadTimeline);
qs('tl-limit')?.addEventListener('change', loadTimeline);
qs('tl-source')?.addEventListener('input', () => {
  clearTimeout(_tlSourceDebounce);
  _tlSourceDebounce = setTimeout(loadTimeline, 250);
});
qs('tl-source')?.addEventListener('keydown', (e) => {
  if (e.key === 'Enter') {
    e.preventDefault();
    clearTimeout(_tlSourceDebounce);
    loadTimeline();
  }
});

_syncTlViewToggle();

async function loadTimeline() {
  const daysVal = qs('tl-days').value;
  const source = qs('tl-source').value.trim();
  const limit = qs('tl-limit').value;
  const ns = qs('tl-namespace').value;
  const msgEl = qs('tl-msg');
  if (msgEl) { msgEl.textContent = ''; hide(msgEl); }

  const params = new URLSearchParams({ limit });
  if (daysVal === 'custom') {
    const fromVal = qs('tl-date-from').value;
    const toVal = qs('tl-date-to').value;
    if (fromVal && toVal && fromVal > toVal) {
      const errMsg = typeof t === 'function'
        ? t('timeline.invalid_range')
        : 'Start date must be on or before end date.';
      setMsg(msgEl, errMsg, true);
      return;
    }
    const sinceIso = fromVal ? _tlLocalStartIso(fromVal) : null;
    const untilIso = toVal ? _tlLocalNextDayIso(toVal) : null;
    if (sinceIso) params.set('since', sinceIso);
    if (untilIso) params.set('until', untilIso);
    if (!sinceIso && !untilIso) params.set('days', '30');
  } else {
    params.set('days', daysVal);
  }

  if (source) params.set('source', source);
  // A stored name from the dropdown, matched literally (#3280).
  if (ns) params.set('namespace_exact', ns);

  const reqSeq = ++_tlReqSeq;
  tlSelectedDate = null;

  hide(qs('tl-empty'));
  const list = qs('tl-list');
  panelLoading(list);
  show(list);

  try {
    const data = await api('GET', `/api/timeline?${params}`);
    if (reqSeq !== _tlReqSeq) return;
    currentTlChunks = Array.isArray(data.chunks) ? data.chunks : [];
    currentTlHasMore = Boolean(data.has_more);
    renderTimeline(currentTlChunks);
  } catch (err) {
    if (reqSeq !== _tlReqSeq) return;
    const errText = typeof t === 'function'
      ? t('timeline.load_error', { error: err.message })
      : ('Error: ' + err.message);
    setMsg(msgEl, errText, true);
    resetTimelinePanel();
  }
}

function renderTimeline(chunks) {
  const list = qs('tl-list');
  const tlStats = qs('tl-stats');
  const heatmap = qs('tl-heatmap');
  if (!chunks.length) {
    hide(list);
    hide(tlStats);
    hide(heatmap);
    const tlEmpty = qs('tl-empty');
    const noMemText = typeof t === 'function'
      ? t('timeline.no_memories')
      : 'No memories recorded in this period';
    tlEmpty.innerHTML = emptyState('🕐', noMemText);
    show(tlEmpty);
    return;
  }

  // Group all loaded chunks by local calendar date for the heatmap
  const allGroups = new Map();
  for (const c of chunks) {
    const date = localDateKey(c.created_at); // local YYYY-MM-DD
    if (!allGroups.has(date)) allGroups.set(date, []);
    allGroups.get(date).push(c);
  }

  if (tlSelectedDate && !allGroups.has(tlSelectedDate)) {
    tlSelectedDate = null;
  }

  const visibleGroups = tlSelectedDate
    ? new Map([[tlSelectedDate, allGroups.get(tlSelectedDate)]])
    : allGroups;
  const visibleChunks = tlSelectedDate ? allGroups.get(tlSelectedDate) : chunks;

  // (A) Activity Summary Bar + optional has_more & active date filter chip
  const totalChunks = visibleChunks.length;
  const uniqueFiles = new Set(visibleChunks.map(c => c.source_file)).size;
  let mostActiveDate = '', mostActiveCount = 0;
  for (const [date, items] of allGroups) {
    if (items.length > mostActiveCount) { mostActiveCount = items.length; mostActiveDate = date; }
  }
  const locale = _tlLocale();
  const fmtDate = mostActiveDate
    ? new Date(mostActiveDate + 'T00:00:00').toLocaleDateString(locale, { month: 'short', day: 'numeric' })
    : '';
  const summaryText = typeof t === 'function'
    ? t('timeline.stats_summary', {
        chunks: totalChunks,
        files: uniqueFiles,
        date: fmtDate,
        count: mostActiveCount,
      })
    : `${totalChunks} chunk${totalChunks !== 1 ? 's' : ''} \u00b7 ${uniqueFiles} file${uniqueFiles !== 1 ? 's' : ''} \u00b7 Most active: ${fmtDate} (${mostActiveCount} chunks)`;

  const parts = [`<span class="tl-stats-text">${escapeHtml(summaryText)}</span>`];
  if (tlSelectedDate) {
    const filterLabel = typeof t === 'function'
      ? t('timeline.date_filter_active', { date: tlSelectedDate })
      : `Filtered: ${tlSelectedDate}`;
    const clearLabel = typeof t === 'function' ? t('timeline.date_filter_clear') : 'Clear';
    parts.push(
      `<span class="tl-date-filter-chip">${escapeHtml(filterLabel)} ` +
      `<button type="button" class="btn-ghost btn-xs tl-date-filter-clear" aria-label="${escapeAttr(clearLabel)}">✕</button></span>`
    );
  }
  if (currentTlHasMore) {
    const truncText = typeof t === 'function'
      ? t('timeline.truncated_notice', { count: chunks.length })
      : `Showing top ${chunks.length} in range — narrow the date range or increase Limit`;
    parts.push(`<span class="tl-truncated-badge" role="status">${escapeHtml(truncText)}</span>`);
  }
  tlStats.innerHTML = parts.join(' ');
  tlStats.querySelector('.tl-date-filter-clear')?.addEventListener('click', () => {
    tlSelectedDate = null;
    renderTimeline(currentTlChunks);
  });
  show(tlStats);

  // Render heatmap bar chart (scrollable track)
  const maxCount = Math.max(...[...allGroups.values()].map(v => v.length));
  const cols = [...allGroups].map(([date, items]) => {
    const pct = Math.max(Math.round((items.length / maxCount) * 100), 4);
    const short = date.slice(5); // MM-DD
    const fmtTip = new Date(date + 'T00:00:00').toLocaleDateString(locale, { month: 'short', day: 'numeric', year: 'numeric' });
    const tipText = typeof t === 'function'
      ? t('timeline.heatmap_tip', { date: fmtTip, count: items.length })
      : `${fmtTip} — ${items.length} chunk${items.length !== 1 ? 's' : ''}`;
    const isActive = tlSelectedDate === date;
    return `<div class="tl-heatmap-col${isActive ? ' active' : ''}" data-tooltip="${escapeAttr(tipText)}" data-date="${date}" role="button" tabindex="0" aria-pressed="${isActive}" aria-label="${escapeAttr(tipText)}">
      <span class="tl-heatmap-count">${items.length}</span>
      <div class="tl-heatmap-bar" style="height:${pct}%"></div>
      <span class="tl-heatmap-label">${short}</span>
    </div>`;
  });
  heatmap.innerHTML = `<div class="tl-heatmap-track">${cols.join('')}</div>`;
  heatmap.querySelectorAll('.tl-heatmap-col').forEach(col => {
    const activate = () => {
      const clickedDate = col.dataset.date;
      tlSelectedDate = tlSelectedDate === clickedDate ? null : clickedDate;
      renderTimeline(currentTlChunks);
    };
    col.addEventListener('click', activate);
    col.addEventListener('keydown', e => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); activate(); }
    });
  });
  show(heatmap);
  // Scroll to latest (rightmost) only when no specific bar filter is active
  if (!tlSelectedDate) {
    requestAnimationFrame(() => { heatmap.scrollLeft = heatmap.scrollWidth; });
  }

  list.innerHTML = '';
  if (tlViewMode === 'files') {
    renderFileView(list, visibleGroups);
  } else {
    renderChunkView(list, visibleGroups);
  }
  show(list);
}

function _tlDateStatsHtml(chunkCount, fileCount) {
  const chunksLabel = typeof t === 'function'
    ? t('timeline.date_chunks', { count: chunkCount })
    : `${chunkCount} chunk${chunkCount !== 1 ? 's' : ''}`;
  const filesLabel = typeof t === 'function'
    ? t('timeline.date_files', { count: fileCount })
    : `${fileCount} file${fileCount !== 1 ? 's' : ''}`;
  return `<span class="tl-date-stats">
    <span class="tl-date-stat">${escapeHtml(chunksLabel)}</span>
    <span class="tl-date-stat">${escapeHtml(filesLabel)}</span>
  </span>`;
}

function renderChunkView(list, groups) {
  for (const [date, items] of groups) {
    const group = document.createElement('div');
    group.className = 'timeline-date-group';
    group.setAttribute('data-tl-date', date);
    const heading = document.createElement('div');
    heading.className = 'timeline-date-heading';
    const uniqueSources = new Set(items.map(c => c.source_file)).size;
    heading.innerHTML = `<span>${escapeHtml(date)}</span>${_tlDateStatsHtml(items.length, uniqueSources)}`;
    group.appendChild(heading);

    for (const c of items) {
      const item = document.createElement('div');
      item.className = 'timeline-item';

      const toggle = document.createElement('div');
      toggle.className = 'timeline-item-toggle';
      toggle.setAttribute('role', 'button');
      toggle.setAttribute('tabindex', '0');
      toggle.setAttribute('aria-expanded', 'false');
      const time = localTimeShort(c.created_at); // local HH:MM
      toggle.setAttribute('aria-label', `${basename(c.source_file)}, ${time}`);

      const tagsHtml = c.tags.map(tg => `<span class="timeline-tag">${escapeHtml(tg)}</span>`).join('');
      const dot = `<span class="tl-type-dot" style="background:${fileTypeColor(c.source_file)}"></span>`;
      const sourcePath = c.source_file || '';
      const sourceName = basename(sourcePath);
      const sourceDir = sourcePath.split('/').slice(0, -1).join('/') || '/';
      const openLabel = (typeof t === 'function')
        ? t('timeline.open_in_source') : 'Open in source';
      const copyLabel = (typeof t === 'function')
        ? t('timeline.copy') : 'Copy';
      toggle.innerHTML = `
        <div class="timeline-item-header">
          <span class="timeline-item-source" title="${escapeAttr(sourcePath)}">${dot}<span class="timeline-source-name">${escapeHtml(sourceName)}</span><span class="timeline-source-dir">${escapeHtml(truncate(sourceDir, 48))}</span></span>
          <span class="timeline-item-time">${time}</span>
        </div>
        <div class="timeline-item-snippet">${escapeHtml(c.content)}</div>
        <div class="tl-expand-tags">${tagsHtml}</div>
      `;

      const actions = document.createElement('div');
      actions.className = 'tl-expand-actions';
      actions.innerHTML = `
        <button type="button" class="tl-btn-open" data-i18n="timeline.open_in_source">${escapeHtml(openLabel)}</button>
        <button type="button" class="tl-btn-copy" data-i18n="timeline.copy">${escapeHtml(copyLabel)}</button>
      `;

      const toggleExpand = () => {
        item.classList.toggle('tl-item-expanded');
        toggle.setAttribute('aria-expanded', String(item.classList.contains('tl-item-expanded')));
      };
      toggle.addEventListener('click', toggleExpand);
      toggle.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          toggleExpand();
        }
      });
      actions.querySelector('.tl-btn-open').addEventListener('click', (e) => {
        e.stopPropagation();
        _navigateToSource(c.source_file, c.id);
      });
      actions.querySelector('.tl-btn-copy').addEventListener('click', (e) => {
        e.stopPropagation();
        copyToClipboard(c.content);
      });

      item.appendChild(toggle);
      item.appendChild(actions);
      group.appendChild(item);
    }
    list.appendChild(group);
  }
}

function renderFileView(list, groups) {
  for (const [date, items] of groups) {
    const group = document.createElement('div');
    group.className = 'timeline-date-group';
    group.setAttribute('data-tl-date', date);

    const uniqueSources = new Set(items.map(c => c.source_file)).size;
    const heading = document.createElement('div');
    heading.className = 'timeline-date-heading';
    heading.innerHTML = `<span>${escapeHtml(date)}</span>${_tlDateStatsHtml(items.length, uniqueSources)}`;
    group.appendChild(heading);

    // Sub-group by source_file
    const fileGroups = new Map();
    for (const c of items) {
      if (!fileGroups.has(c.source_file)) fileGroups.set(c.source_file, []);
      fileGroups.get(c.source_file).push(c);
    }

    for (const [filePath, fileChunks] of fileGroups) {
      const sorted = [...fileChunks].sort((a, b) => a.created_at.localeCompare(b.created_at));
      const lastTime = localTimeShort(sorted[sorted.length - 1].created_at);
      const fname = basename(filePath);
      const fdir = filePath.slice(0, filePath.length - fname.length - 1) || '/';

      const fileItem = document.createElement('div');
      fileItem.className = 'timeline-file-item';

      const header = document.createElement('div');
      header.className = 'timeline-file-header';

      const fileToggle = document.createElement('div');
      fileToggle.className = 'timeline-file-toggle';
      fileToggle.setAttribute('role', 'button');
      fileToggle.setAttribute('tabindex', '0');
      fileToggle.setAttribute('aria-expanded', 'false');
      fileToggle.setAttribute(
        'aria-label',
        typeof t === 'function'
          ? t('timeline.file_row_aria', { name: fname, count: fileChunks.length, time: lastTime })
          : `${fname}, ${fileChunks.length} chunk${fileChunks.length !== 1 ? 's' : ''}, last ${lastTime}`,
      );

      const dot = `<span class="tl-type-dot" style="background:${fileTypeColor(filePath)}"></span>`;
      const openSourceLabel = (typeof t === 'function')
        ? t('timeline.open_in_source') : 'Open in source';
      fileToggle.innerHTML = `
        <span class="tl-file-chevron">▶</span>
        ${dot}<span class="timeline-file-name" title="${escapeAttr(filePath)}">${escapeHtml(fname)}</span>
        <span class="timeline-file-dir">${escapeHtml(truncate(fdir, 50))}</span>
        <span class="tl-file-count">${fileChunks.length}</span>
        <span class="tl-file-time">${lastTime}</span>
      `;
      header.appendChild(fileToggle);

      const openBtn = document.createElement('button');
      openBtn.type = 'button';
      openBtn.className = 'tl-file-open-source';
      openBtn.setAttribute('data-i18n', 'timeline.open_in_source');
      openBtn.textContent = openSourceLabel;
      openBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        _navigateToSource(filePath);
      });
      header.appendChild(openBtn);
      fileItem.appendChild(header);

      const preview = document.createElement('div');
      preview.className = 'tl-file-preview';
      preview.textContent = truncate(sorted[0].content, 130);
      fileItem.appendChild(preview);

      // Expanded chunk list (hidden by default)
      const chunkList = document.createElement('div');
      chunkList.className = 'tl-file-chunk-list';
      chunkList.hidden = true;
      for (const c of sorted) {
        const ci = document.createElement('div');
        ci.className = 'tl-file-chunk-item';
        ci.setAttribute('role', 'button');
        ci.setAttribute('tabindex', '0');
        const time = localTimeShort(c.created_at);
        ci.setAttribute('aria-label', `${c.chunk_type}, ${time}`);
        const tagsHtml = c.tags.map(tg => `<span class="timeline-tag">${escapeHtml(tg)}</span>`).join('');
        ci.innerHTML = `
          <div class="tl-fci-header">
            <span class="tl-fci-type">${escapeHtml(c.chunk_type)}</span>
            <span class="tl-fci-time">${time}</span>
          </div>
          <div class="tl-fci-snippet">${escapeHtml(truncate(c.content, 150))}</div>
          ${tagsHtml ? `<div class="timeline-item-tags">${tagsHtml}</div>` : ''}
        `;
        const navigateChunk = () => _navigateToSource(c.source_file, c.id);
        ci.addEventListener('click', e => { e.stopPropagation(); navigateChunk(); });
        ci.addEventListener('keydown', e => {
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            e.stopPropagation();
            navigateChunk();
          }
        });
        chunkList.appendChild(ci);
      }
      fileItem.appendChild(chunkList);

      const toggleFileExpand = () => {
        const expanded = !chunkList.hidden;
        chunkList.hidden = expanded;
        fileToggle.querySelector('.tl-file-chevron').textContent = expanded ? '▶' : '▼';
        fileItem.classList.toggle('tl-file-expanded', !expanded);
        fileToggle.setAttribute('aria-expanded', String(!expanded));
      };
      fileToggle.addEventListener('click', toggleFileExpand);
      preview.addEventListener('click', toggleFileExpand);
      fileToggle.addEventListener('keydown', e => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          toggleFileExpand();
        }
      });

      group.appendChild(fileItem);
    }
    list.appendChild(group);
  }
}

window.addEventListener('langchange', () => {
  if (currentTlChunks) {
    renderTimeline(currentTlChunks);
  } else if (!qs('tl-empty')?.hidden && qs('tl-list')?.hidden) {
    resetTimelinePanel();
  }
});

function showDetailFromChunk(c) {
  // Switch to search tab and populate the detail panel
  activateTab('search');
  // Reuse score/rank from lastResults if available
  const existing = STATE.lastResults.find(r => String(r.chunk.id) === String(c.id));
  const result = existing || { chunk: c, score: 0, rank: 0, source: 'browse' };
  showDetail(result);
}

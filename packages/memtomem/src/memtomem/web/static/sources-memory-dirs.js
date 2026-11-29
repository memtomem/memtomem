/**
 * Sources tab — memory-dir actions for the Sources tree.
 *
 * The tree itself is rendered by ``app.js: _renderMemorySourceTree`` /
 * ``_renderMemoryDirGroup``. This file holds the add / remove / open /
 * reindex actions its buttons call, and the presentation constants the
 * tree reads.
 *
 * Depends on globals from app.js (api, showToast, showConfirm, t, qs,
 * STATE, btnLoading, loadStats). Loaded AFTER app.js.
 *
 * Classification is server-owned: each entry on
 * ``GET /api/memory-dirs/status`` carries ``category`` and ``provider``
 * fields from ``categorize_memory_dir`` / ``provider_for_category`` in
 * ``config.py``. The constants below are presentation-only (render
 * order, i18n label keys, default-collapse set).
 */

const _MEMORY_DIR_CATEGORY_ORDER = ['user', 'claude-memory', 'claude-plans', 'codex'];
const _MEMORY_DIR_CATEGORY_LABEL_KEY = {
  'user': 'sources.memory_dirs.category.user',
  'claude-memory': 'sources.memory_dirs.category.claude_memory',
  'claude-plans': 'sources.memory_dirs.category.claude_plans',
  'codex': 'sources.memory_dirs.category.codex',
};
// Render order for vendor groups. See ``_CATEGORY_TO_PROVIDER`` in
// ``config.py`` for the category→provider mapping (server-owned).
const _MEMORY_DIR_PROVIDER_ORDER = ['user', 'claude', 'openai'];
const _MEMORY_DIR_PROVIDER_LABEL_KEY = {
  'user': 'sources.memory_dirs.provider.user',
  'claude': 'sources.memory_dirs.provider.claude',
  'openai': 'sources.memory_dirs.provider.openai',
};
// Vendor groups that start collapsed. ``user`` is open by default
// because it is usually short; auto-discovered vendor groups can have
// 20+ entries and would push the file list below the fold.
const _MEMORY_DIR_PROVIDER_COLLAPSED = new Set(['claude', 'openai']);

// ── Module-level memory-dir actions ───────────────────────────────
// Wired from the per-row action buttons rendered by
// ``app.js: _renderMemoryDirGroup`` (and the +Add path / Reindex all
// header buttons in the unified sources sidebar). Add, remove and
// reindex reload the Sources tree on success so it reflects the new
// state without a tab toggle.
function _mdApiErrorText(err) {
  return (err && err.message) ? err.message : String(err);
}

function _memoryDirRetryOptions(classification, path) {
  // An empty/missing error set has no evidence of permanence. Preserve the
  // idempotent Retry affordance unless classification positively identifies
  // one or more permanent errors and no retryable error (#2026 review).
  const knownPermanent = classification.classificationKnown
    && classification.hasOther
    && !classification.hasRetryable;
  return knownPermanent
    ? {}
    : { action: { label: t('common.retry'), onClick: () => mdReindexOne(path, null) } };
}

function _showMemoryDirAddOutcome(resp, path) {
  const stats = resp && resp.indexed;
  const status = resp && resp.index_status;
  // Auto-index on add is a real index run, so it can leave the same
  // advisories any other run can. Reported before the status branches below
  // because every one of them returns — a per-branch call would be dropped by
  // whichever branch someone forgets (#2061 wired three of seven consumers;
  // this one was missed again for #2115).
  if (stats && typeof indexAdvisoryToast === 'function') indexAdvisoryToast(stats);
  if (status === 'failed') {
    const presentation = indexingErrorToast(
      t('toast.memory_dir.added_index_failed', { path }),
      stats,
    );
    const options = _memoryDirRetryOptions(presentation.classification, path);
    showToast(presentation.message, presentation.type, options);
    return;
  }
  if (status === 'partial') {
    const presentation = indexingErrorToast(
      t('toast.memory_dir.added_index_partial', {
        path,
        chunks: stats?.indexed_chunks || 0,
        files: stats?.total_files || 0,
      }),
      stats,
    );
    const options = _memoryDirRetryOptions(presentation.classification, path);
    showToast(presentation.message, presentation.type, options);
    return;
  }
  if (status === 'not_requested') {
    showToast(t('toast.memory_dir.added', { path }), 'info');
    return;
  }
  if (stats && typeof stats.indexed_chunks === 'number') {
    showToast(
      t('toast.memory_dir.added_indexed', {
        path,
        chunks: stats.indexed_chunks,
        files: stats.total_files,
      }),
      'success',
    );
    return;
  }
  // Backward-compatible fallback for an older server without index_status.
  showToast(t('toast.memory_dir.added', { path }), 'success');
}

async function mdAdd(path, opts = {}) {
  const trimmed = (path || '').trim();
  if (!trimmed) return;
  try {
    // ``auto_index=true`` collapses the historic two-step (register →
    // manually click Index) into a single click. The server registers,
    // then runs ``index_path`` outside the config lock, so the scan does
    // not block other config writes; the one JSON response carries its
    // result.
    const body = { path: trimmed, auto_index: true };
    // ADR-0006 PR-B: opt-in secret-redaction bypass for the auto-index scan
    // (audit-logged; ``project_shared`` stays hard-refused per ADR-0011 §5).
    if (opts.forceUnsafe) body.force_unsafe = true;
    const resp = await api('POST', '/api/memory-dirs/add', body);
    if (resp && Array.isArray(resp.memory_dirs)) {
      if (STATE.serverConfig?.indexing) {
        STATE.serverConfig.indexing.memory_dirs = [...resp.memory_dirs];
      }
      STATE.memoryDirs = [...resp.memory_dirs];
    }
    const stats = resp && resp.indexed;
    _showMemoryDirAddOutcome(resp, trimmed);
    // ADR-0006 PR-B: surface files the redaction gate skipped during
    // auto-index (silent before PR-B — the dir registered, some files dropped).
    if (stats && typeof _blockedIndexToast === 'function') {
      _blockedIndexToast(stats.blocked_files, stats.blocked_project_shared_files);
    }
    if (typeof loadSources === 'function') loadSources();
  } catch (err) {
    showToast(t('toast.memory_dir.add_failed', { error: _mdApiErrorText(err) }), 'error');
  }
}

/**
 * ``showConfirm`` options for removing a memory dir. The Sources tree's
 * ``mdRemove`` builds them through ``memoryDirRemoveConfirmFresh``.
 *
 * Chunk cleanup is an opt-in checkbox, default unchecked, offered only when
 * the status says the remove would delete something: the checkbox shows the
 * status ``delete_chunk_count`` (#2534). That count is a preview. Roots or
 * indexed files can change before the remove, and the toast counts the
 * response's ``deleted_chunks``, the number actually deleted, when it is not
 * 0 (#2537). A dir that
 * another root still contains deletes nothing, so the dialog says its chunks
 * stay instead. A status without the field (an older server) keeps the full
 * ``chunk_count``; a dir with no chunks gets the plain boolean confirm.
 *
 * The count includes chunks of held or pending sources, because the sweep
 * deletes them, and the tree does not list them. When there are any, the
 * label says how many (#2561). ``delete_chunk_count`` is either 0 or the
 * whole ``chunk_count``, so the held part of a non-zero count is
 * ``held_chunk_count``. ``project_local`` drafts need no label of their own:
 * a source is ``project_local`` only under a registered project root, which
 * then contains any root that owns it, so such a root's count is 0 (#2567).
 */
function memoryDirRemoveConfirmOptions(path, st) {
  const chunkCount = (st && st.chunk_count) || 0;
  const deleteCount = (st && st.delete_chunk_count) ?? chunkCount;
  const heldCount = (st && st.held_chunk_count) || 0;
  return {
    title: t('confirm.memory_dir_remove_title'),
    message: t('confirm.memory_dir_remove_msg', { path }),
    warningText: chunkCount > 0 && deleteCount === 0
      ? t('confirm.memory_dir_chunks_still_covered')
      : '',
    extraOption: deleteCount > 0
      ? {
          id: 'deleteChunks',
          label: heldCount > 0
            ? t('confirm.memory_dir_delete_chunks_label_held', {
                count: deleteCount,
                held: heldCount,
              })
            : t('confirm.memory_dir_delete_chunks_label', { count: deleteCount }),
          defaultChecked: false,
        }
      : null,
  };
}

/**
 * Refetch ``/api/memory-dirs/status`` and build the remove dialog from the
 * fresh entry, so the checkbox count and its held part are current when the
 * dialog opens (#2561). It is still a preview: the remove re-evaluates what
 * it deletes when it runs (#2537). A path the fresh status no longer lists
 * gets the plain confirm. When the refetch fails, the dialog offers the
 * registration-only remove and says why chunk deletion is missing, instead
 * of showing a count it could not refresh.
 */
async function memoryDirRemoveConfirmFresh(path) {
  let entry;
  try {
    const resp = await api('GET', '/api/memory-dirs/status');
    entry = ((resp && resp.dirs) || []).find(d => d && d.path === path);
  } catch (err) {
    console.warn('memory-dirs/status refresh for remove failed:', err);
    return {
      ...memoryDirRemoveConfirmOptions(path, undefined),
      warningText: t('confirm.memory_dir_counts_unavailable'),
    };
  }
  return memoryDirRemoveConfirmOptions(path, entry);
}

async function mdRemove(path) {
  const opts = await memoryDirRemoveConfirmFresh(path);
  const { extraOption } = opts;
  const result = await showConfirm(opts);
  const ok = extraOption ? result && result.ok : result;
  if (!ok) return;
  const deleteChunks = !!(extraOption && result && result.extras && result.extras.deleteChunks);
  try {
    const resp = await api('POST', '/api/memory-dirs/remove', {
      path, delete_chunks: deleteChunks,
    });
    if (resp && Array.isArray(resp.memory_dirs)) {
      if (STATE.serverConfig?.indexing) {
        STATE.serverConfig.indexing.memory_dirs = [...resp.memory_dirs];
      }
      STATE.memoryDirs = [...resp.memory_dirs];
    }
    const deleted = (resp && resp.deleted_chunks) || 0;
    if (deleteChunks && deleted > 0) {
      showToast(t('toast.memory_dir.removed_with_chunks', { path, count: deleted }), 'success');
    } else {
      showToast(t('toast.memory_dir.removed', { path }), 'success');
    }
    if (typeof hideBrowser === 'function') hideBrowser();
    if (typeof loadSources === 'function') loadSources();
    if (typeof loadStats === 'function') loadStats();
  } catch (err) {
    showToast(t('toast.memory_dir.remove_failed', { error: _mdApiErrorText(err) }), 'error');
  }
}

async function mdOpenOne(path, btn) {
  if (btn) btnLoading(btn, true);
  try {
    await api('POST', '/api/memory-dirs/open', { path });
    showToast(t('toast.memory_dir.opened', { path }), 'success');
  } catch (err) {
    showToast(t('toast.memory_dir.open_failed', { error: _mdApiErrorText(err) }), 'error');
  } finally {
    if (btn) btnLoading(btn, false);
  }
}

// SSE-streamed since #640: the previous ``POST /api/index`` was synchronous
// and held the JS request open for the full ``index_path`` walk — many
// minutes for a large memory_dir on CPU-only ONNX. The user saw the header
// "indexing" indicator on the whole time with no signal that progress was
// happening, which read like a leak (it wasn't — the engine was legitimately
// busy embedding). Switching to ``/api/index/stream`` reuses the per-file
// ``progress`` events the Index tab already consumes and surfaces them as a
// live ``done/total`` counter on the reindex button itself.
async function mdReindexOne(path, btn) {
  if (typeof _indexingTryStartOrRefresh === 'function') {
    if (!(await _indexingTryStartOrRefresh())) return;
  } else if (typeof _indexingTryStart === 'function' && !_indexingTryStart()) {
    return;
  }
  if (btn) btnLoading(btn, true);
  // Cache the original button label so we can restore it after the run —
  // ``btnLoading`` only toggles disabled+spinner, it doesn't snapshot text.
  const _origText = btn ? btn.textContent : '';
  // Slot-reuse for chunk_progress (#654): the stats badge already carries
  // mutable count text ("0/9 files, 0 chunks"), already has the
  // nowrap+ellipsis CSS guards, and is the only single-line slot near
  // the button that won't shift adjacent dirs cards when its content
  // grows. We borrow it for in-flight ``file.md — N/M chunks`` ticks
  // and snap back via ``_origMeta`` on file boundary / cleanup.
  // Renderer lives in ``app.js:_renderMemoryDirGroup`` — ``.source-group``
  // wraps the row, ``.source-group-stats`` is the count badge. The
  // progress slot lives on the source-group wrapper.
  const _item = btn ? btn.closest('.source-group') : null;
  const metaEl = _item ? _item.querySelector('.source-group-stats') : null;
  const _origMeta = metaEl ? metaEl.textContent : '';
  // Function-local renderer so two concurrent reindex clicks (one per
  // dir) don't share each other's throttle clocks. Mirrors the
  // ``runIndexStream`` closure scope in ``app.js``.
  const _chunkProgress = makeChunkProgressRenderer({
    targetEl: metaEl,
    formatKey: 'common.file_chunk_progress',
  });
  let _metaIsChunkLabel = false;
  showToast(t('toast.memory_dir.reindex_started', { path }), 'info');

  const _cleanup = () => {
    if (btn) {
      btn.textContent = _origText;
      btnLoading(btn, false);
    }
    if (metaEl) metaEl.textContent = _origMeta;
    if (typeof _indexingEnd === 'function') _indexingEnd();
    if (typeof loadSources === 'function') loadSources();
  };

  let _completed = false;
  try {
    await fetchIndexStream(
      { path, recursive: true, force: false, force_unsafe: false },
      { onEvent: (event) => {
    if (event.type === 'progress') {
      // File boundary: reset chunk throttle so the next file's first
      // chunk renders immediately, and close the [big, small, ...]
      // residue case (#654) — once a 250-chunk file ends, a stream of
      // small files won't emit ``chunk_progress`` (server-side
      // ``progress_threshold`` gate), which would otherwise leave the
      // meta row stuck on "CHANGELOG.md — 250/250" through the rest
      // of the run. The flag avoids a sub-100ms flash on big→big
      // transitions because the next ``chunk_progress`` overwrites.
      _chunkProgress.onProgressBoundary();
      if (metaEl && _metaIsChunkLabel) {
        metaEl.textContent = _origMeta;
        _metaIsChunkLabel = false;
      }
      if (btn) {
        btn.textContent = `${event.files_done}/${event.files_total}`;
      }
    } else if (event.type === 'chunk_progress') {
      if (_chunkProgress.onChunk(event)) {
        _metaIsChunkLabel = true;
      }
    } else if (event.type === 'complete') {
      _completed = true;
      const indexed = event.indexed_chunks || 0;
      const errs = Array.isArray(event.errors) ? event.errors : [];
      if (errs.length) {
        const presentation = indexingErrorToast(
          t('toast.memory_dir.reindex_partial', {
            path,
            count: indexed,
            errors: errs.length,
            first: errs[0],
          }),
          event,
        );
        showToast(presentation.message, presentation.type);
      } else {
        showToast(t('toast.memory_dir.reindex_done', { path, count: indexed }), 'success');
      }
      // #2061: a re-index preserves each file's stored namespace, so a rule
      // that has not taken effect would otherwise be reported as a clean run.
      if (typeof indexAdvisoryToast === 'function') indexAdvisoryToast(event);
      // ADR-0006 PR-B: surface files skipped by the redaction gate (no toggle
      // on per-dir reindex — surfacing only).
      if (typeof _blockedIndexToast === 'function') {
        _blockedIndexToast(event.blocked_files, event.blocked_project_shared_files);
      }
      if (typeof _markDataStale === 'function') _markDataStale();
      if (typeof loadStats === 'function') loadStats();
      _cleanup();
    } else if (event.type === 'error') {
      _completed = true;
      const presentation = indexingErrorToast(
        t('toast.memory_dir.reindex_failed', { error: event.message || 'stream error' }),
        event,
      );
      showToast(presentation.message, presentation.type);
      _cleanup();
    }
      } },
    );
  } catch (err) {
    if (_completed) return;
    showToast(t('toast.memory_dir.reindex_failed', { error: err?.message || 'stream error' }), 'error');
    _cleanup();
  }
}

async function mdReindexAll(btn) {
  if (typeof _indexingTryStartOrRefresh === 'function') {
    if (!(await _indexingTryStartOrRefresh())) return;
  } else if (typeof _indexingTryStart === 'function' && !_indexingTryStart()) {
    return;
  }
  if (btn) btnLoading(btn, true);
  try {
    const resp = await api('POST', '/api/reindex', undefined, { timeout: 300_000 });
    if (resp.errors && resp.errors.length) {
      const presentation = indexingErrorToast(
        t('toast.reindex_partial', { count: resp.errors.length, first: resp.errors[0] }),
        resp,
      );
      showToast(presentation.message, presentation.type);
    } else {
      const total = (resp.results || []).reduce((s, r) => s + (r.indexed_chunks || 0), 0);
      showToast(t('toast.reindex_complete', { count: total }), 'success');
    }
    // #2061: same placement rationale as the redaction summary below — a
    // partial run still has an advisory worth showing.
    if (typeof indexAdvisoryToastForRoots === 'function') {
      indexAdvisoryToastForRoots(resp.results);
    }
    // ADR-0006 PR-B: surface files skipped by the redaction gate across all
    // dirs (aggregate ``blocked_files`` on the /api/reindex response).
    if (typeof _blockedIndexToast === 'function') {
      _blockedIndexToast(resp.blocked_files, resp.blocked_project_shared_files);
    }
    if (typeof _markDataStale === 'function') _markDataStale();
    if (typeof loadStats === 'function') loadStats();
  } catch (err) {
    showToast(t('toast.reindex_failed', { error: _mdApiErrorText(err) }), 'error');
  } finally {
    if (btn) btnLoading(btn, false);
    if (typeof _indexingEnd === 'function') _indexingEnd();
    if (typeof loadSources === 'function') loadSources();
  }
}

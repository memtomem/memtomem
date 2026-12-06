/* #3751: a detail-panel delete closes only the panel that still shows its chunk.
 *
 * The DELETE can be pending long enough for the user to open another chunk,
 * switch it to Edit and type a draft. When the response lands, the handler
 * must not clear that selection and its edit session; it closes the panel
 * only when the deleted chunk is still the one shown. The search it then
 * refreshes keeps that selection only while it holds an unsaved draft, as a
 * plain search re-render does; without one it selects its first result.
 */

import { describe, it, expect } from 'vitest';
import { bootApp } from './setup/jsdom-app.mjs';

const A = 'a1b2c3d4-0000-4000-8000-00000000000a';
const B = 'a1b2c3d4-0000-4000-8000-00000000000b';
const C = 'a1b2c3d4-0000-4000-8000-00000000000c';
const D = 'a1b2c3d4-0000-4000-8000-00000000000d';
const HASH_B = 'b'.repeat(64);

function result(id, content, sourceFile = '/m/note.md') {
  return {
    chunk: {
      id, content, source_file: sourceFile, chunk_type: 'markdown_section',
      start_line: 1, end_line: 3, heading_hierarchy: ['# Note'], tags: [],
      namespace: 'default',
    },
    score: 0.5, rank: 1, source: 'bm25',
  };
}

// A /api/chunks?source= row; Prev/Next render it through showDetail.
const row = (id, file = '/m/note.md') => result(id, `${id.slice(-1).toUpperCase()} listed`, file).chunk;

const ok = (body) => ({ ok: true, status: 200, json: async () => body });
const settle = async (window) => {
  for (let i = 0; i < 20; i++) await new Promise((r) => window.setTimeout(r, 0));
};

async function boot({ search = null, listing = null, save = null } = {}) {
  const dom = await bootApp({ scripts: ['i18n.js', 'app.js'] });
  const { window } = dom;
  window.showToast = () => {};
  window.showConfirm = async () => true;
  window.ensureCsrfToken = async () => 'test-token';
  let releaseDelete;
  const gate = new Promise((r) => { releaseDelete = r; });
  const deletes = [];
  const searches = [];
  const upstream = window.fetch;
  window.fetch = async (input, opts) => {
    const url = typeof input === 'string' ? input : input?.url || '';
    if (url.includes(`/api/chunks/${A}`) && opts && opts.method === 'DELETE') {
      deletes.push(A);
      await gate;
      return ok({ deleted: 1, warning: null });
    }
    if (listing && url.includes('/api/chunks?source=')) {
      return ok({ chunks: await listing(decodeURIComponent(url.split('source=')[1].split('&')[0])) });
    }
    if (search && url.includes('/api/search?')) {
      searches.push(url);
      return await search();
    }
    if (save && url.endsWith(`/api/chunks/${A}`) && opts?.method === 'PATCH') {
      return await save();
    }
    if (save && url.endsWith(`/api/chunks/${A}/source`)) {
      return ok({ text: 'A source', base_hash: HASH_B, start_line: 1, end_line: 3 });
    }
    if (url.endsWith(`/api/chunks/${B}/source`)) {
      return ok({ text: '# Note\n\nB source', base_hash: HASH_B, start_line: 1, end_line: 3 });
    }
    return upstream(input, opts);
  };
  await window.I18N.init();
  return { window, releaseDelete, deletes, searches };
}

describe('detail delete — selection opened while pending (#3751)', () => {
  it('keeps a chunk opened and edited while the DELETE was pending', async () => {
    const { window, releaseDelete, deletes } = await boot();
    window.showDetail(result(A, 'A indexed'));
    window.document.getElementById('d-delete-btn').click();
    await settle(window);
    expect(deletes).toEqual([A]);

    window.showDetail(result(B, 'B indexed'));
    window._setDetailMode('edit');
    await settle(window);
    const editor = window.document.getElementById('d-editor');
    editor.value = 'B draft';
    const session = window.STATE.sourceEdit;
    expect(session?.chunkId).toBe(B);

    releaseDelete();
    await settle(window);

    expect(window.STATE.selectedChunkId).toBe(B);
    expect(window.STATE.sourceEdit).toBe(session);
    expect(editor.value).toBe('B draft');
  });

  it('still closes the panel when the deleted chunk is the one shown', async () => {
    const { window, releaseDelete } = await boot();
    window.showDetail(result(A, 'A indexed'));
    window.document.getElementById('d-delete-btn').click();
    await settle(window);

    releaseDelete();
    await settle(window);

    expect(window.STATE.selectedChunkId).toBe(null);
  });
});

describe('detail delete — the refreshed search (#3751)', () => {
  it('keeps B and its draft when the refresh ranks another chunk first', async () => {
    const { window, releaseDelete, searches } = await boot({
      search: () => ok({ results: [result(C, 'C indexed'), result(B, 'B indexed')] }),
    });
    // A query, so the post-delete ``doSearch`` really fetches and re-renders.
    window.document.getElementById('search-input').value = 'note';
    window.showDetail(result(A, 'A indexed'));
    window.document.getElementById('d-delete-btn').click();
    await settle(window);

    window.showDetail(result(B, 'B indexed'));
    window._setDetailMode('edit');
    await settle(window);
    const editor = window.document.getElementById('d-editor');
    editor.value = 'B draft';
    const session = window.STATE.sourceEdit;
    expect(session?.loaded).toBe(true);

    releaseDelete();
    await settle(window);

    expect(searches.length).toBe(1);
    const rows = [...window.document.querySelectorAll('.result-item')].map((el) => el.dataset.id);
    expect(rows).toEqual([C, B]);
    expect(window.STATE.selectedChunkId).toBe(B);
    expect(window.STATE.sourceEdit).toBe(session);
    expect(editor.value).toBe('B draft');
  });

  it('closes A before the refresh, which then selects its first result', async () => {
    let releaseSearch;
    const searchGate = new Promise((r) => { releaseSearch = r; });
    const { window, releaseDelete, searches } = await boot({
      search: async () => { await searchGate; return ok({ results: [result(C, 'C indexed')] }); },
    });
    window.document.getElementById('search-input').value = 'note';
    window.showDetail(result(A, 'A indexed'));
    window.document.getElementById('d-delete-btn').click();
    await settle(window);
    releaseDelete();
    await settle(window);
    // The handler itself closed A; the held search has not rendered yet.
    expect(searches.length).toBe(1);
    expect(window.STATE.selectedChunkId).toBe(null);

    releaseSearch();
    await settle(window);
    expect(window.STATE.selectedChunkId).toBe(C);
  });
});

describe('source navigation after a write (#3755)', () => {
  it('a list read before the delete cannot put the deleted chunk back in navigation (#3755)', async () => {
    let releaseOld;
    const oldListing = new Promise(resolve => { releaseOld = resolve; });
    let deleted = false;
    const { window, releaseDelete } = await boot({
      listing: async () => (deleted ? [row(C), row(B)] : oldListing),
    });
    const el = id => window.document.getElementById(id);
    try {
      window.showDetail(result(A, 'A indexed'));
      el('d-delete-btn').click();
      await settle(window);
      window.showDetail(result(B, 'B indexed'));
      window._setDetailMode('edit');
      await settle(window);
      el('d-editor').value = 'B draft';

      deleted = true;
      releaseDelete();
      await settle(window);
      expect(el('d-source-pos').textContent).toBe('2/2');
      expect(el('d-editor').value).toBe('B draft');
      releaseOld([row(C), row(A), row(B)]);
      await settle(window);
      expect(el('d-source-pos').textContent).toBe('2/2');
      expect(el('d-editor').value).toBe('B draft');

      el('d-prev-btn').click();
      await settle(window);
      expect(window.STATE.selectedChunkId).toBe(C);
    } finally {
      releaseOld([]);
      releaseDelete();
      window.close();
    }
  });

  it('a detail save refreshes the written source of a surviving draft (#3755)', async () => {
    const written = '/m/moved.md';
    let releaseSave;
    const saveGate = new Promise(resolve => { releaseSave = resolve; });
    let saved = false;
    const { window } = await boot({
      save: async () => {
        await saveGate;
        saved = true;
        return ok({ id: B, source_file: written });
      },
      listing: file => {
        if (file === written) return saved ? [row(B, file)] : [row(A, file), row(B, file)];
        return [row(A)];
      },
    });
    const el = id => window.document.getElementById(id);
    try {
      window.showDetail(result(A, 'A indexed'));
      window._setDetailMode('edit');
      await settle(window);
      expect(el('d-editor').value).toBe('A source');
      el('d-editor').value = 'A rewrite';
      el('d-save-btn').click();
      await settle(window);
      window.showDetail(result(B, 'B indexed', written));
      window._setDetailMode('edit');
      await settle(window);
      el('d-editor').value = 'B draft';
      expect(el('d-source-pos').textContent).toBe('2/2');

      releaseSave();
      await settle(window);
      expect(saved).toBe(true);
      expect(window.STATE.selectedChunkId).toBe(B);
      expect(el('d-editor').value).toBe('B draft');
      expect(el('d-source-pos').textContent).toBe('1/1');
      expect(el('d-prev-btn').disabled).toBe(true);
    } finally {
      releaseSave();
      window.close();
    }
  });

  it('deleting in another file leaves the open navigation usable (#3755)', async () => {
    const other = '/m/other.md';
    let otherReads = 0;
    const { window, releaseDelete } = await boot({
      listing: file => {
        if (file !== other) return [row(A)];
        otherReads += 1;
        if (otherReads > 1) throw new Error('unrelated source unavailable');
        return [row(D, file), row(B, file)];
      },
    });
    const el = id => window.document.getElementById(id);
    try {
      window.showDetail(result(A, 'A indexed'));
      el('d-delete-btn').click();
      await settle(window);
      window.showDetail(result(B, 'B indexed', other));
      await settle(window);
      expect(el('d-source-pos').textContent).toBe('2/2');
      releaseDelete();
      await settle(window);
      expect(otherReads).toBe(1);
      expect(el('d-source-pos').textContent).toBe('2/2');
      el('d-prev-btn').click();
      await settle(window);
      expect(window.STATE.selectedChunkId).toBe(D);
    } finally {
      releaseDelete();
      window.close();
    }
  });

});

describe('detail delete — source navigation after the delete (#3751)', () => {
  it('Prev on the kept chunk does not reopen the deleted one', async () => {
    let deleted = false;
    const { window, releaseDelete } = await boot({
      listing: () => (deleted ? [row(B)] : [row(A), row(B)]),
    });
    window.showDetail(result(A, 'A indexed'));
    window.document.getElementById('d-delete-btn').click();
    await settle(window);

    // Opening B caches the pre-delete listing, in which A precedes it.
    window.showDetail(result(B, 'B indexed'));
    await settle(window);
    expect(window.document.getElementById('d-source-pos').textContent).toBe('2/2');

    deleted = true;
    releaseDelete();
    await settle(window);
    expect(window.STATE.selectedChunkId).toBe(B);
    expect(window.document.getElementById('d-source-pos').textContent).toBe('1/1');
    expect(window.document.getElementById('d-prev-btn').disabled).toBe(true);

    window.document.getElementById('d-prev-btn').click();
    await settle(window);
    expect(window.STATE.selectedChunkId).toBe(B);
  });

  it('a listing for a file no longer shown does not set the shown one\'s position', async () => {
    let releaseNote;
    const noteGate = new Promise((r) => { releaseNote = r; });
    const { window } = await boot({
      listing: async (file) => {
        if (file === '/m/other.md') return [row(D, file), row(B, file)];
        await noteGate;
        return [row(A, file), row(C, file)];
      },
    });
    window.showDetail(result(A, 'A indexed'));
    await settle(window);
    window.showDetail(result(B, 'B indexed', '/m/other.md'));
    await settle(window);
    expect(window.document.getElementById('d-source-pos').textContent).toBe('2/2');

    releaseNote();
    await settle(window);
    expect(window.document.getElementById('d-source-pos').textContent).toBe('2/2');
    expect(window.document.getElementById('d-prev-btn').disabled).toBe(false);
  });
});

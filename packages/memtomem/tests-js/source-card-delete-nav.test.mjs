import { afterEach, describe, expect, it, vi } from 'vitest';
import { bootApp } from './setup/jsdom-app.mjs';

const SOURCE = '/notes/nav.md';
const OTHER = '/notes/other.md';
const A = 'a1b2c3d4-0000-4000-8000-00000000000a';
const B = 'a1b2c3d4-0000-4000-8000-00000000000b';
const C = 'a1b2c3d4-0000-4000-8000-00000000000c';
const row = (id, file, line) => ({
  id, source_file: file, content: `Chunk ${id.slice(-1)}`,
  chunk_type: 'markdown_section', start_line: line, end_line: line,
  heading_hierarchy: [], tags: [], namespace: 'default',
});
const a = row(A, SOURCE, 1);
const b = row(B, SOURCE, 2);
const c = row(C, OTHER, 1);
const result = chunk => ({ chunk, score: 0.5, rank: 1, source: 'bm25' });
const response = (body, status = 200) => ({
  ok: status === 200, status, json: async () => body,
});

let dom;
afterEach(() => {
  dom?.window.close();
  dom = undefined;
});

async function setup({ firstNav, rejectDelete = false } = {}) {
  dom = await bootApp({ scripts: ['i18n.js', 'app.js'] });
  const { window } = dom;
  window.showToast = vi.fn();
  window.showConfirm = async () => true;
  window.ensureCsrfToken = async () => 'test-token';
  const load = window.fetch;
  const navigation = [];
  let deleted = false;
  window.fetch = async (url, opts) => {
    if (url === `/api/chunks/${A}` && opts?.method === 'DELETE') {
      if (rejectDelete) return response({ detail: 'Deletion refused' }, 409);
      deleted = true;
      return response({ deleted: 1 });
    }
    if (url.startsWith('/api/chunks?source=')) {
      const query = new URL(url, 'http://localhost').searchParams;
      const source = query.get('source');
      if (query.get('limit') === '500') {
        navigation.push(source);
        if (navigation.length === 1 && firstNav) return firstNav;
      }
      const chunks = source === OTHER ? [c] : deleted ? [b] : [a, b];
      return response({ chunks, total: chunks.length });
    }
    return load(url, opts);
  };
  await window.I18N.init();
  const element = id => window.document.getElementById(id);
  const card = () => window.document.querySelector(`[data-chunk-id="${A}"] .card-delete-btn`);
  async function deleteCard() {
    await window.browseSource(SOURCE);
    card().click();
    await vi.waitFor(() => expect(window.showToast).toHaveBeenCalled());
  }
  return { window, element, card, navigation, deleteCard };
}

describe('Sources card deletion and detail navigation (#3760)', () => {
  it('refreshes the cached position of the surviving chunk', async () => {
    const { window, element, card, deleteCard } = await setup();
    window.renderResults([result(b)]);
    await vi.waitFor(() => expect(element('d-source-pos').textContent).toBe('2/2'));
    expect(element('d-prev-btn').disabled).toBe(false);
    await deleteCard();
    expect(card()).toBeNull();
    await vi.waitFor(() => expect(element('d-source-pos').textContent).toBe('1/1'));
    expect(element('d-prev-btn').disabled).toBe(true);
    element('d-prev-btn').click();
    expect(window.STATE.selectedChunkId).toBe(B);
  });

  it.each([200, 503])('ignores a pre-delete listing that settles last (%s)', async status => {
    let release;
    const firstNav = new Promise(resolve => { release = resolve; });
    const { window, element, navigation, deleteCard } = await setup({ firstNav });
    window.renderResults([result(b)]);
    await vi.waitFor(() => expect(navigation).toEqual([SOURCE]));
    try {
      await deleteCard();
      await vi.waitFor(() => expect(element('d-source-pos').textContent).toBe('1/1'));
    } finally {
      release(response({ chunks: [a, b] }, status));
      await new Promise(resolve => setTimeout(resolve, 0));
    }
    expect(element('d-source-pos').textContent).toBe('1/1');
    expect(element('d-prev-btn').disabled).toBe(true);
    expect((await window._loadSourceChunks(SOURCE)).map(chunk => chunk.id)).toEqual([B]);
  });

  it('closes only the detail of the deleted chunk', async () => {
    const { window, element, deleteCard } = await setup();
    window.renderResults([result(a), result(b)]);
    await vi.waitFor(() => expect(element('d-source-pos').textContent).toBe('1/2'));
    await deleteCard();
    expect(window.STATE.selectedChunkId).toBeNull();
    expect(element('detail-view').hidden).toBe(true);
    expect(window.document.querySelector(`.result-item[data-id="${B}"]`)).not.toBeNull();
  });

  it('drops a Prev click that already obtained the old listing when deletion finishes', async () => {
    const { window, element, deleteCard } = await setup();
    window.renderResults([result(b)]);
    await vi.waitFor(() => expect(element('d-source-pos').textContent).toBe('2/2'));

    const load = window._loadSourceChunks;
    let release;
    const gate = new Promise(resolve => { release = resolve; });
    let oldRowsReady = false;
    window._loadSourceChunks = async source => {
      const rows = await load(source);
      if (!oldRowsReady) {
        oldRowsReady = true;
        // Hold the first consumer between reading the old cache and using it.
        await gate;
      }
      return rows;
    };
    try {
      element('d-prev-btn').click();
      await vi.waitFor(() => expect(oldRowsReady).toBe(true));
      await deleteCard();
      await vi.waitFor(() => expect(element('d-source-pos').textContent).toBe('1/1'));
    } finally {
      release();
      await new Promise(resolve => setTimeout(resolve, 0));
    }
    expect(window.STATE.selectedChunkId).toBe(B);
    expect(element('d-prev-btn').disabled).toBe(true);
  });

  it('keeps a detail from another source without refreshing its listing', async () => {
    const { window, element, navigation, deleteCard } = await setup();
    window.renderResults([result(b), result(c)]);
    window.showDetail(result(c));
    await vi.waitFor(() => expect(element('d-source-pos').textContent).toBe('1/1'));
    expect(navigation).toEqual([SOURCE, OTHER]);
    await deleteCard();
    expect(window.STATE.selectedChunkId).toBe(C);
    expect(element('d-source-pos').textContent).toBe('1/1');
    expect(navigation).toEqual([SOURCE, OTHER]);
  });

  it('keeps the source position and card after a refused delete', async () => {
    const { window, element, card, navigation, deleteCard } = await setup({ rejectDelete: true });
    window.renderResults([result(b)]);
    await vi.waitFor(() => expect(element('d-source-pos').textContent).toBe('2/2'));
    await deleteCard();
    expect(card()).not.toBeNull();
    expect(navigation).toEqual([SOURCE]);
    expect(element('d-source-pos').textContent).toBe('2/2');
  });
});

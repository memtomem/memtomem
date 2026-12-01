/* #3774: the detail save keeps a chunk's edit history in localStorage
 * (``m2m-hist-<id>``). That write comes after the PATCH has committed, so
 * nothing it does may turn the committed save into a failure: a full storage,
 * a stored value that is not a list, or a malformed entry. The History panel
 * reads the same entries and must render whatever it finds.
 */

import { describe, it, expect } from 'vitest';
import { bootApp } from './setup/jsdom-app.mjs';

const A = 'a1b2c3d4-0000-4000-8000-00000000000a';
const HASH_A = 'a'.repeat(64);
const KEY_A = `m2m-hist-${A}`;

function result(id, content) {
  return {
    chunk: {
      id, content, source_file: '/m/note.md', chunk_type: 'markdown_section',
      start_line: 1, end_line: 7, heading_hierarchy: ['# Cache policy'], tags: [],
      namespace: 'default',
    },
    score: 0.5, rank: 1, source: 'bm25',
  };
}

const ok = (body) => ({ ok: true, status: 200, json: async () => body });
const settle = async (window) => {
  for (let i = 0; i < 20; i++) await new Promise((r) => window.setTimeout(r, 0));
};

async function boot({ patchBody = { id: A, source_file: '/m/note.md' } } = {}) {
  const dom = await bootApp({ scripts: ['i18n.js', 'app.js'] });
  const { window } = dom;
  const toasts = [];
  window.showToast = (msg, sev) => toasts.push({ msg, sev: sev || 'success' });
  window.ensureCsrfToken = async () => 'test-token';
  const upstream = window.fetch;
  window.fetch = async (input, opts) => {
    const url = typeof input === 'string' ? input : input?.url || '';
    if (/\/api\/chunks\/[^/?]+\/source$/.test(url)) {
      return ok({ text: 'source text', base_hash: HASH_A, start_line: 1, end_line: 7 });
    }
    if (url.includes('/api/chunks/') && opts && opts.method === 'PATCH') return ok(patchBody);
    return upstream(input, opts);
  };
  await window.I18N.init();
  return { window, toasts };
}

async function saveA(window) {
  window.renderResults([result(A, 'A indexed')], {});
  window.showDetail(result(A, 'A indexed'));
  window._setDetailMode('edit');
  await settle(window);
  window.document.getElementById('d-editor').value = 'edited';
  window.document.getElementById('d-save-btn').click();
  await settle(window);
}

const msgs = (window, toasts, key) => toasts.filter((x) => x.msg === window.t(key));

describe('a committed save never fails on its history write (#3774)', () => {
  it('a full storage warns and still runs every step after the write', async () => {
    const { window, toasts } = await boot();
    const calls = [];
    window.loadStats = () => { calls.push('stats'); };
    window._refreshBrowserAfterDetailWrite = (path, id) => { calls.push(['browser', path, id]); };
    const proto = window.Storage.prototype;
    const setItem = proto.setItem;
    proto.setItem = function (key, value) {
      if (String(key).startsWith('m2m-hist-')) {
        throw new window.DOMException('quota', 'QuotaExceededError');
      }
      return setItem.call(this, key, value);
    };
    await saveA(window);
    expect(msgs(window, toasts, 'toast.chunk_saved')).toHaveLength(1);
    expect(msgs(window, toasts, 'toast.history_not_saved').map((x) => x.sev)).toEqual(['warning']);
    expect(toasts.some((x) => x.sev === 'error')).toBe(false);
    // The refresh steps after the history write ran: stats and the source
    // browser were asked to refresh, the row is dropped and the panel this
    // save belonged to is closed.
    expect(calls).toEqual(['stats', ['browser', '/m/note.md', A]]);
    expect(window.STATE.lastResults).toEqual([]);
    expect(window.STATE.selectedChunkId).toBe(null);
  });

  it('a held re-index warning still shows beside the history warning', async () => {
    const { window, toasts } = await boot({
      patchBody: { id: A, source_file: '/m/note.md', warning: 'held for review' },
    });
    const proto = window.Storage.prototype;
    const setItem = proto.setItem;
    proto.setItem = function (key, value) {
      if (String(key).startsWith('m2m-hist-')) throw new Error('quota');
      return setItem.call(this, key, value);
    };
    await saveA(window);
    // Exactly the two warnings: the held re-index replaces the success toast.
    expect(toasts.map((x) => [x.msg, x.sev]).sort()).toEqual([
      ['held for review', 'warning'],
      [window.t('toast.history_not_saved'), 'warning'],
    ].sort());
  });

  for (const [label, stored] of [['null', 'null'], ['an object', '{}'], ['a number', '7']]) {
    it(`a stored ${label} is replaced by a list holding the new entry`, async () => {
      const { window, toasts } = await boot();
      window.localStorage.setItem(KEY_A, stored);
      await saveA(window);
      expect(toasts.some((x) => x.sev === 'error')).toBe(false);
      const hist = JSON.parse(window.localStorage.getItem(KEY_A));
      expect(hist).toHaveLength(1);
      expect(hist[0].content).toBe('A indexed');
      expect(hist[0].source).toBe('/m/note.md');
    });
  }

  it('malformed entries are dropped and a valid older entry survives', async () => {
    const { window, toasts } = await boot();
    window.localStorage.setItem(KEY_A, JSON.stringify(
      [null, 5, { content: 3 }, { content: 'old', ts: '2026-01-01T00:00:00.000Z' }],
    ));
    await saveA(window);
    expect(toasts.some((x) => x.sev === 'error')).toBe(false);
    const hist = JSON.parse(window.localStorage.getItem(KEY_A));
    expect(hist.map((h) => h.content)).toEqual(['A indexed', 'old']);
  });

  it('an entry records the path of the written row', async () => {
    const { window } = await boot({ patchBody: { id: A, source_file: '/m/moved.md' } });
    await saveA(window);
    const hist = JSON.parse(window.localStorage.getItem(KEY_A));
    expect(hist[0].source).toBe('/m/moved.md');
  });
});

describe('the History panel renders what it finds (#3774)', () => {
  it('an entry whose time cannot be read is listed with an unknown time', async () => {
    const { window } = await boot();
    // A ``ts`` that is no string is not handed to the date formatting.
    window.localStorage.setItem(KEY_A, JSON.stringify([
      { content: 'old', ts: { toString: null } },
      null,
      { content: 'older', ts: '2026-01-01T00:00:00.000Z' },
      { content: 'garbled', ts: 'garbage' },
    ]));
    window.showDetail(result(A, 'A indexed'));
    const btn = window.document.getElementById('d-history-btn');
    expect(btn.hidden).toBe(false);
    btn.click();
    const items = [...window.document.querySelectorAll('#history-list .similar-item')];
    expect(items.map((el) => el.querySelector('.similar-item-snippet').textContent))
      .toEqual(['old', 'older', 'garbled']);
    const unknown = window.t('search.detail_history_time_unknown');
    expect(items.map((el) => el.textContent.includes(unknown))).toEqual([true, false, true]);
    expect(items[2].textContent).not.toContain('Invalid Date');
    // A row diffs its own entry, not the one at its index before filtering.
    window.document.getElementById('d-editor').value = 'current';
    items[1].click();
    expect(window.document.getElementById('d-diff').textContent).toContain('older');
  });

  it('a stored value that is not a list hides the button', async () => {
    const { window } = await boot();
    // ``length`` made the unchecked value look like a non-empty list.
    window.localStorage.setItem(KEY_A, '{"length":1}');
    window.showDetail(result(A, 'A indexed'));
    expect(window.document.getElementById('d-history-btn').hidden).toBe(true);
  });
});

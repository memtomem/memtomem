import { beforeEach, describe, it, expect } from 'vitest';
import { bootApp } from './setup/jsdom-app.mjs';

// #4048: while a registered project directory is a symlink loop, GET
// /api/sources answers 409 and no row's tier can be judged. The rows of the
// last good load must not come back: not when a sort, filter or vendor click
// redraws the tree, whatever order the two requests of a load settle in, and
// not when a deletion lands in between. Every other failure keeps the rows.

const REFUSAL = 'An indexing.project_memory_dirs entry is a symbolic link loop';
const DIR = '/home/user/notes';
const A = `${DIR}/a.md`;
const B = `${DIR}/b.md`;

const STATUS = {
  dirs: [{
    path: DIR, exists: true, provider: 'user', category: 'user', kind: 'general', tier: 'user',
    file_count: 2, source_file_count: 2, chunk_count: 3, delete_chunk_count: 3,
    hidden_source_file_count: 0, hidden_chunk_count: 0,
    held_source_file_count: 0, held_chunk_count: 0,
  }],
};
const row = (path, chunks) => ({
  path, chunk_count: chunks, file_size: 64, namespaces: ['default'], memory_dir: DIR,
  kind: 'general', target_scope: 'user', last_indexed_at: '2026-09-27T00:00:00Z',
});
const SOURCES = {
  sources: [row(A, 1), row(B, 2)], total: 5, language_drift: { count: 1, current_setting: 'en' },
};

function respond(body, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: '',
    headers: { get: () => 'application/json' },
    json: async () => body,
    text: async () => JSON.stringify(body),
  };
}
const ok = (body) => respond(body);
const refused = () => respond({ detail: REFUSAL }, 409);
const failed = (detail, status = 500) => respond({ detail }, status);

function held() {
  let release;
  const promise = new Promise((resolve) => { release = resolve; });
  return { promise, release };
}

const settle = () => new Promise((resolve) => { setTimeout(resolve, 0); });

describe('Sources list after a looping project directory refuses it (#4048)', () => {
  let window;
  let document;
  let answers;

  beforeEach(async () => {
    const dom = await bootApp({
      scripts: ['i18n.js', 'icons.js', 'app.js', 'sources-memory-dirs.js', 'settings-namespaces.js'],
    });
    window = dom.window;
    document = window.document;
    window.CSS = window.CSS || { escape: (value) => String(value).replace(/"/g, '\\"') };
    window.HTMLElement.prototype.scrollIntoView = () => {};
    window.showConfirm = async () => true;
    window.showToast = () => {};
    window.ensureCsrfToken = async () => 'test-token';
    await window.I18N.init();
    await settle();
    answers = { status: ok(STATUS), sources: ok(SOURCES) };
    window.fetch = async (input, opts) => {
      const url = typeof input === 'string' ? input : input?.url || '';
      const pathname = url.split('?')[0];
      if (pathname === '/api/sources') {
        return opts?.method === 'DELETE' ? ok({ deleted: 1 }) : answers.sources;
      }
      if (pathname === '/api/sources/content-matches') return ok({ paths: [A], truncated: true });
      if (pathname === '/api/memory-dirs/status') return answers.status;
      return ok({});
    };
    await window.loadSources();
    // The good load every case starts from.
    expect(rows()).toEqual([A, B]);
    expect(hidden('sources-stats')).toBe(false);
    expect(hidden('sources-partial-note')).toBe(false);
    expect(hidden('sources-language-drift')).toBe(false);
    expect(badges()).toEqual(['2']);
    expect(emptyTabs()).toEqual(['claude', 'openai']);
  });

  const list = () => document.getElementById('sources-list');
  const rows = () => [...list().querySelectorAll('.source-item')].map((el) => el.title).sort();
  const hidden = (id) => document.getElementById(id).hidden;
  const badges = () => [...document.querySelectorAll('#sources-vendor-tabs [data-vendor-count]')]
    .filter((el) => !el.hidden).map((el) => el.textContent);
  const emptyTabs = () => [...document.querySelectorAll('.sources-vendor-tab-empty')]
    .map((el) => el.dataset.vendor);
  const sort = (by) => document.querySelector(`.sources-sort-btn[data-sort="${by}"]`).click();
  const vendor = (name) => document.querySelector(`.sources-vendor-tab[data-vendor="${name}"]`).click();
  const filter = (text) => {
    const input = document.getElementById('sources-filter');
    input.value = text;
    input.dispatchEvent(new window.Event('input'));
  };

  function expectRefusal() {
    expect(list().textContent).toContain(REFUSAL);
    expect(rows()).toEqual([]);
    expect(list().querySelector('.source-group')).toBeNull();
  }

  it('hides the truncated body-match note with the rows it describes', async () => {
    filter('a.md');
    await window._loadSourcesBodyMatches('a.md');
    expect(hidden('sources-body-filter-note')).toBe(false);

    answers.sources = refused();
    await window.loadSources();
    expectRefusal();
    expect(hidden('sources-body-filter-note')).toBe(true);
  });

  it('hides the partial-list note that a redraw during the refresh brought back', async () => {
    const sources = held();
    answers.sources = sources.promise;
    const load = window.loadSources();
    sort('chunks');
    expect(hidden('sources-partial-note')).toBe(false);

    sources.release(refused());
    await load;
    expectRefusal();
    expect(hidden('sources-partial-note')).toBe(true);
  });

  it('keeps the refusal through every redraw, and drops the rows', async () => {
    answers.sources = refused();
    await window.loadSources();
    expectRefusal();

    for (const redraw of [
      () => sort('chunks'), () => filter('a.md'), () => filter(''),
      () => vendor('claude'), () => vendor('user'),
    ]) {
      redraw();
      expectRefusal();
    }

    // Nothing around the list still counts the dropped rows.
    expect(hidden('sources-stats')).toBe(true);
    expect(hidden('sources-language-drift')).toBe(true);
    expect(badges()).toEqual([]);
    expect(emptyTabs()).toEqual([]);
    // The command palette falls back to these rows when Home has none.
    expect(window.STATE.allSources).toEqual([]);
    const recent = window._buildCommands()
      .find((g) => g.group === window.t('cmd.group.recent_sources'));
    expect((recent?.items || []).length).toBe(0);
  });

  it('counts a refusal that arrives after the status request failed', async () => {
    const sources = held();
    answers = { status: failed('status broke'), sources: sources.promise };
    await window.loadSources();
    expect(list().textContent).toContain('status broke');

    sources.release(refused());
    await settle();
    expectRefusal();
    sort('chunks');
    expectRefusal();
  });

  it('shows the refusal when both requests fail together', async () => {
    answers = { status: failed('status broke'), sources: refused() };
    await window.loadSources();
    expectRefusal();
  });

  it('counts a refusal while the status request is still out', async () => {
    const status = held();
    answers = { status: status.promise, sources: refused() };
    const load = window.loadSources();
    await settle();
    sort('chunks');
    expectRefusal();

    status.release(ok(STATUS));
    await load;
    expectRefusal();
  });

  it('counts a refusal that arrives after a deletion', async () => {
    const sources = held();
    answers.sources = sources.promise;
    const load = window.loadSources();
    await window._deleteSourceFile(A);
    expect(rows()).toEqual([B]);

    sources.release(refused());
    await load;
    expectRefusal();
    sort('chunks');
    expectRefusal();
  });

  it('counts a late refusal when the newer load failed', async () => {
    const old = held();
    answers.sources = old.promise;
    const load = window.loadSources();
    await settle();
    answers.sources = failed('server broke');
    await window.loadSources();
    expect(list().textContent).toContain('server broke');

    old.release(refused());
    await load;
    expectRefusal();
    sort('chunks');
    expectRefusal();
  });

  it('lets a newer load that succeeds replace a refusal that came in while it was out', async () => {
    const old = held();
    const newer = held();
    answers.sources = old.promise;
    const oldLoad = window.loadSources();
    await settle();
    answers.sources = newer.promise;
    const newerLoad = window.loadSources();
    await settle();

    old.release(refused());
    await oldLoad;
    expectRefusal();
    newer.release(ok(SOURCES));
    await newerLoad;
    expect(rows()).toEqual([A, B]);
    sort('chunks');
    expect(rows()).toEqual([A, B]);
  });

  it('ignores a late refusal when a newer load succeeded', async () => {
    const old = held();
    answers.sources = old.promise;
    const load = window.loadSources();
    await settle();
    answers.sources = ok(SOURCES);
    await window.loadSources();
    old.release(refused());
    await load;
    expect(rows()).toEqual([A, B]);
    sort('chunks');
    expect(rows()).toEqual([A, B]);
  });

  it('draws the tree again after the loop is repaired', async () => {
    answers.sources = refused();
    await window.loadSources();
    expectRefusal();
    answers.sources = ok(SOURCES);
    await window.loadSources();
    expect(rows()).toEqual([A, B]);
    expect(badges()).toEqual(['2']);
    expect(emptyTabs()).toEqual(['claude', 'openai']);
    sort('chunks');
    expect(rows()).toEqual([A, B]);
  });

  it('shows the refusal again when a redraw follows a later, different failure', async () => {
    answers.sources = refused();
    await window.loadSources();
    answers.sources = failed('server broke');
    await window.loadSources();
    expect(list().textContent).toContain('server broke');
    sort('chunks');
    expectRefusal();
  });

  it.each([
    ['a 500 from /api/sources', () => ({ status: ok(STATUS), sources: failed('broke') })],
    ['a 409 from /api/memory-dirs/status', () => ({ status: failed('broke', 409), sources: ok(SOURCES) })],
  ])('keeps the rows on %s', async (_name, next) => {
    answers = next();
    await window.loadSources();
    expect(list().textContent).toContain('broke');
    expect(rows()).toEqual([]);
    sort('chunks');
    expect(rows()).toEqual([A, B]);
  });
});

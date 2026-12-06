/* #3931: a saved search restores the filters it was saved with.
 *
 * Two writers fill ``m2m-saved-queries``: the Save button and the star. They
 * used to store different keys (``tagFilter`` vs ``tags``; only the star kept
 * ``namespace``), and the two readers — the saved-searches select and the
 * saved chip — read ``tagFilter`` alone and never the namespace. A star-saved
 * search therefore ran with the tag filter cleared and in whatever namespace
 * the Search tab happened to hold.
 *
 * Both writers now store one shape, and both readers restore the namespace
 * when the dropdown lists it, fall back to All Namespaces with a warning when
 * it does not, and read the star's legacy ``tags`` key.
 */

import { describe, it, expect } from 'vitest';
import { bootApp } from './setup/jsdom-app.mjs';

const SAVED_KEY = 'm2m-saved-queries';
const MISSING_KEY = 'toast.saved_search_ns_missing';
const MISSING_EN = 'Namespace "gone" is not in the namespace list — searching all namespaces';

async function flush(window) {
  for (let i = 0; i < 20; i++) await new Promise((r) => window.setTimeout(r, 0));
}

async function boot({ saved = [], namespaces = ['other', 'a,b'], localeGate = null } = {}) {
  const dom = await bootApp({
    scripts: ['i18n.js', 'app.js', 'settings-namespaces.js'],
    seedStorage: { [SAVED_KEY]: JSON.stringify(saved) },
    apiResponses: {
      '/api/namespaces': {
        namespaces: namespaces.map((namespace) => ({ namespace, chunk_count: 1 })),
      },
    },
    localeGate,
  });
  const { window } = dom;
  if (!localeGate) await window.I18N.init();
  // Fill the dropdown the way production does (names other than ``default``
  // land in an optgroup), then select a namespace the saved search does not use.
  await window.loadNamespaceDropdowns();
  const sel = window.document.getElementById('ns-filter');
  if (namespaces.includes('other')) {
    sel.value = 'other';
    expect(sel.value).toBe('other');
  }
  if (namespaces.includes('a,b')) {
    expect(sel.querySelector('optgroup option[value="a,b"]')).not.toBeNull();
  }
  const searches = [];
  const upstream = window.fetch;
  window.fetch = async (input, opts) => {
    const url = typeof input === 'string' ? input : input?.url || '';
    if (url.startsWith('/api/search?')) {
      searches.push(new URL(url, 'http://test').searchParams);
      return { ok: true, status: 200, json: async () => ({ results: [] }) };
    }
    return upstream(input, opts);
  };
  return { window, searches };
}

const READERS = {
  select: (window) => {
    const sel = window.document.getElementById('saved-queries-select');
    sel.value = '0';
    sel.dispatchEvent(new window.Event('change'));
  },
  chip: (window) => {
    window.document.querySelector('#saved-searches-bar .saved-chip-name').click();
  },
};

function toastTexts(window) {
  return [...window.document.querySelectorAll('#toast-container .toast-msg')].map(
    (el) => el.textContent,
  );
}

const STAR_ENTRY = {
  name: 'star',
  query: 'zephyr',
  namespace: 'a,b',
  tags: 'x',
  topK: 10,
  ts: '2026-12-01T00:00:00.000Z',
};

function holdNamespaceLoads(window) {
  const requests = [];
  const upstream = window.fetch;
  window.fetch = (input, opts) => {
    const url = typeof input === 'string' ? input : input?.url;
    if (url !== '/api/namespaces') return upstream(input, opts);
    return new Promise(resolve => requests.push(resolve));
  };
  return requests;
}

function namespaceReply(namespace) {
  return { ok: true, status: 200, json: async () => ({
    namespaces: [{ namespace, chunk_count: 1 }],
  }) };
}

function namespaceOptions(window) {
  return ['ns-filter', 'tl-namespace', 'exp-namespace'].map(id =>
    [...window.document.getElementById(id).options].map(option => option.value).filter(Boolean));
}

describe('concurrent namespace loading and saved searches (#3951)', () => {
  it.each(['older', 'newer'])('only applies the latest dropdown response (%s arrives first)', async (first) => {
    const { window } = await boot({ namespaces: ['initial'] });
    const replies = holdNamespaceLoads(window);
    const older = window.loadNamespaceDropdowns();
    const newer = window.loadNamespaceDropdowns();
    if (first === 'older') {
      replies[0](namespaceReply('obsolete'));
      await flush(window);
      expect(namespaceOptions(window)).toEqual(Array.from({ length: 3 }, () => ['initial']));
    }
    replies[1](namespaceReply('current'));
    await newer;
    if (first === 'newer') {
      replies[0](namespaceReply('obsolete'));
      await flush(window);
    }
    await older;
    expect(namespaceOptions(window)).toEqual(Array.from({ length: 3 }, () => ['current']));
  });

  it('restores the exact namespace after the latest load, even while the old load is pending', async () => {
    const { window, searches } = await boot({ saved: [STAR_ENTRY], namespaces: [] });
    const replies = holdNamespaceLoads(window);
    const older = window.loadNamespaceDropdowns();
    READERS.chip(window);
    await flush(window);
    expect(searches).toHaveLength(0);

    const newer = window.loadNamespaceDropdowns();
    replies[1](namespaceReply('a,b'));
    await newer;
    await flush(window);
    expect(searches).toHaveLength(1);
    expect(searches[0].get('namespace_exact')).toBe('a,b');
    replies[0](namespaceReply('obsolete'));
    await older;
    await flush(window);
    expect(window.document.getElementById('ns-filter').value).toBe('a,b');
  });

  it('lets a later saved search supersede an earlier restore', async () => {
    const { window, searches } = await boot({
      saved: [STAR_ENTRY, { ...STAR_ENTRY, name: 'later', query: 'later', namespace: 'other' }],
      namespaces: [],
    });
    const replies = holdNamespaceLoads(window);
    const load = window.loadNamespaceDropdowns();
    const chips = window.document.querySelectorAll('.saved-chip-name');
    chips[0].click();
    chips[1].click();
    replies[0](namespaceReply('other'));
    await load;
    await flush(window);
    expect(searches).toHaveLength(1);
    expect(searches[0].get('q')).toBe('later');
    expect(searches[0].get('namespace_exact')).toBe('other');
  });

  it('waits for a load started as the previous readiness promise settles', async () => {
    const { window, searches } = await boot({ saved: [STAR_ENTRY], namespaces: [] });
    const replies = holdNamespaceLoads(window);
    const first = window.loadNamespaceDropdowns();
    READERS.chip(window);
    const next = first.then(() => window.loadNamespaceDropdowns());

    replies[0](namespaceReply('obsolete'));
    await flush(window);
    expect(replies).toHaveLength(2);
    expect(searches).toHaveLength(0);

    replies[1](namespaceReply('a,b'));
    await next;
    await flush(window);
    expect(searches).toHaveLength(1);
    expect(searches[0].get('namespace_exact')).toBe('a,b');
  });

  it('lets a manual search supersede a pending restore', async () => {
    const { window, searches } = await boot({ saved: [STAR_ENTRY], namespaces: [] });
    const replies = holdNamespaceLoads(window);
    const load = window.loadNamespaceDropdowns();
    READERS.select(window);
    window.document.getElementById('search-input').value = 'manual query';
    await window.doSearch();
    replies[0](namespaceReply('a,b'));
    await load;
    await flush(window);
    expect(searches.map(params => params.get('q'))).toEqual(['manual query']);
    expect(window.document.getElementById('search-input').value).toBe('manual query');
  });

  it('cancels a pending restore as soon as the user types', async () => {
    const { window, searches } = await boot({ saved: [STAR_ENTRY], namespaces: [] });
    const replies = holdNamespaceLoads(window);
    const load = window.loadNamespaceDropdowns();
    READERS.chip(window);
    const input = window.document.getElementById('search-input');
    input.value = 'm';
    input.dispatchEvent(new window.Event('input'));

    replies[0](namespaceReply('a,b'));
    await load;
    await flush(window);
    expect(input.value).toBe('m');
    expect(searches).toHaveLength(0);
  });

  it('discards a debounced query typed before a newer saved search', async () => {
    const { window, searches } = await boot({ saved: [STAR_ENTRY], namespaces: [] });
    const replies = holdNamespaceLoads(window);
    const load = window.loadNamespaceDropdowns();
    const input = window.document.getElementById('search-input');
    input.value = 'older typed query';
    input.dispatchEvent(new window.Event('input'));
    READERS.chip(window);

    await new Promise(resolve => window.setTimeout(resolve, 425));
    expect(searches).toHaveLength(0);
    replies[0](namespaceReply('a,b'));
    await load;
    await flush(window);
    expect(searches.map(params => params.get('q'))).toEqual(['zephyr']);
  });

  it('preserves a pending tag search when the user clears the query', async () => {
    const { window, searches } = await boot();
    const tag = window.document.getElementById('tag-filter');
    const input = window.document.getElementById('search-input');
    input.value = 'old query';
    tag.value = 'project';
    tag.dispatchEvent(new window.Event('input'));
    input.value = '';
    input.dispatchEvent(new window.Event('input'));

    await new Promise(resolve => window.setTimeout(resolve, 425));
    expect(searches).toHaveLength(1);
    expect(searches[0].get('tag_filter')).toBe('project');
    expect(searches[0].has('q')).toBe(false);
  });

  it('does not broaden a saved search on a failed load and retries on the next restore', async () => {
    const { window, searches } = await boot({ saved: [STAR_ENTRY], namespaces: [] });
    const replies = holdNamespaceLoads(window);
    const failure = window.loadNamespaceDropdowns();
    READERS.chip(window);
    replies[0]({ ok: false, status: 503, json: async () => ({ detail: 'Unavailable' }) });
    await failure;
    await flush(window);
    expect(searches).toHaveLength(0);
    expect(toastTexts(window)).toContain('Could not load namespaces. Open the saved search again to retry.');

    READERS.chip(window);
    expect(replies).toHaveLength(2);
    replies[1](namespaceReply('a,b'));
    await flush(window);
    expect(searches).toHaveLength(1);
    expect(searches[0].get('namespace_exact')).toBe('a,b');
  });
});

describe.each(Object.keys(READERS))('saved search restore via %s (#3931)', (reader) => {
  it('restores a star entry: namespace and its legacy tags key', async () => {
    const { window, searches } = await boot({ saved: [STAR_ENTRY] });
    READERS[reader](window);
    await flush(window);

    expect(window.document.getElementById('saved-queries-select').value).toBe('');
    expect(window.document.getElementById('ns-filter').value).toBe('a,b');
    expect(window.document.getElementById('tag-filter').value).toBe('x');
    expect(searches).toHaveLength(1);
    expect(searches[0].get('namespace_exact')).toBe('a,b');
    expect(searches[0].get('tag_filter')).toBe('x');
    expect(searches[0].get('q')).toBe('zephyr');
  });

  it('restores the chunk type it was saved with', async () => {
    const { window } = await boot({
      saved: [{ name: 'typed', query: 'zephyr', typeFilter: 'python_function', tagFilter: '' }],
    });
    window.document.getElementById('chunk-type-filter').value = 'markdown_section';
    READERS[reader](window);
    await flush(window);

    expect(window.document.getElementById('chunk-type-filter').value).toBe('python_function');
  });

  it('prefers an explicitly empty tagFilter over a legacy tags key', async () => {
    const { window, searches } = await boot({
      saved: [{ ...STAR_ENTRY, tagFilter: '', tags: 'x' }],
    });
    window.document.getElementById('tag-filter').value = 'stale';
    READERS[reader](window);
    await flush(window);

    expect(window.document.getElementById('tag-filter').value).toBe('');
    expect(searches[0].has('tag_filter')).toBe(false);
  });

  it('keeps the current namespace when the stored namespace is not a string', async () => {
    const { window, searches } = await boot({ saved: [{ ...STAR_ENTRY, namespace: null }] });
    READERS[reader](window);
    await flush(window);

    expect(window.document.getElementById('ns-filter').value).toBe('other');
    expect(searches[0].get('namespace_exact')).toBe('other');
  });

  it('searches all namespaces with a warning when the name is not listed', async () => {
    const { window, searches } = await boot({
      saved: [{ ...STAR_ENTRY, namespace: 'gone' }],
      namespaces: ['other'],
    });
    READERS[reader](window);
    await flush(window);

    expect(window.document.getElementById('ns-filter').value).toBe('');
    expect(searches).toHaveLength(1);
    expect(searches[0].has('namespace_exact')).toBe(false);
    expect(toastTexts(window)).toContain(MISSING_EN);
  });

  it('restores All Namespaces for an entry saved without a namespace filter', async () => {
    const { window, searches } = await boot({ saved: [{ ...STAR_ENTRY, namespace: '' }] });
    READERS[reader](window);
    await flush(window);

    expect(window.document.getElementById('ns-filter').value).toBe('');
    expect(searches[0].has('namespace_exact')).toBe(false);
    expect(toastTexts(window).some((text) => text.includes('namespace list'))).toBe(false);
  });

  it('keeps the current namespace for a Save-button entry that never recorded one', async () => {
    const { window, searches } = await boot({
      saved: [{ name: 'old', query: 'zephyr', typeFilter: '', tagFilter: 'y' }],
    });
    READERS[reader](window);
    await flush(window);

    expect(window.document.getElementById('ns-filter').value).toBe('other');
    expect(searches[0].get('namespace_exact')).toBe('other');
    expect(searches[0].get('tag_filter')).toBe('y');
  });

  it('stars the restored query', async () => {
    const { window } = await boot({ saved: [STAR_ENTRY] });
    READERS[reader](window);
    await flush(window);

    const star = window.document.getElementById('save-star-btn');
    expect(star.textContent).toBe('★');
    expect(star.getAttribute('aria-label')).toBe(window.t('search.unsave_title'));
  });
});

describe('saved search restore — edges (#3931)', () => {
  it('names the namespace in the warning before the locale has loaded', async () => {
    let release;
    const localeGate = new Promise((r) => { release = r; });
    const { window } = await boot({
      saved: [{ ...STAR_ENTRY, namespace: 'gone' }],
      namespaces: ['other'],
      localeGate,
    });
    READERS.chip(window);
    await flush(window);
    release();

    expect(toastTexts(window)).toContain(MISSING_EN);
    expect(toastTexts(window).some((text) => text.includes(MISSING_KEY))).toBe(false);
  });

  it('warns in Korean with the particle resolved for the name', async () => {
    const { window } = await boot({
      saved: [{ ...STAR_ENTRY, namespace: '실험' }],
      namespaces: ['other'],
    });
    await window.I18N.setLang('ko');
    READERS.chip(window);
    await flush(window);

    expect(toastTexts(window)).toContain(
      '네임스페이스 "실험"이 네임스페이스 목록에 없어 전체 네임스페이스에서 검색합니다',
    );
  });

  it('un-stars the query when its saved chip is removed', async () => {
    const { window } = await boot({ saved: [STAR_ENTRY] });
    READERS.chip(window);
    await flush(window);
    expect(window.document.getElementById('save-star-btn').textContent).toBe('★');

    window.document.querySelector('#saved-searches-bar .saved-chip-remove').click();
    await flush(window);

    const star = window.document.getElementById('save-star-btn');
    expect(star.textContent).toBe('☆');
    expect(star.getAttribute('aria-label')).toBe(window.t('search.save_title'));
  });
});

describe('saved search writers store one shape (#3931)', () => {
  async function bootWithFilters() {
    const { window } = await boot();
    const doc = window.document;
    doc.getElementById('search-input').value = 'zephyr';
    doc.getElementById('chunk-type-filter').value = 'markdown_section';
    doc.getElementById('tag-filter').value = ' x ';
    doc.getElementById('ns-filter').value = 'a,b';
    return window;
  }

  const EXPECTED = {
    query: 'zephyr',
    typeFilter: 'markdown_section',
    tagFilter: 'x',
    namespace: 'a,b',
  };

  it('Save button', async () => {
    const window = await bootWithFilters();
    window.prompt = () => 'mine';
    window.document.getElementById('save-query-btn').click();

    const saved = JSON.parse(window.localStorage.getItem(SAVED_KEY));
    expect(saved).toEqual([{ name: 'mine', ...EXPECTED }]);
    const star = window.document.getElementById('save-star-btn');
    expect(star.textContent).toBe('★');
    expect(star.getAttribute('aria-label')).toBe(window.t('search.unsave_title'));
  });

  it('star', async () => {
    const window = await bootWithFilters();
    window.document.getElementById('save-star-btn').click();

    const saved = JSON.parse(window.localStorage.getItem(SAVED_KEY));
    expect(saved).toEqual([{ name: 'zephyr', ...EXPECTED }]);
  });
});

/* Settings and the search status line show the reranker in use (#4642).
 *
 * ``rerank`` in ``GET /api/config`` is what the config asks for;
 * ``config_rerank_live`` is what searches use. They differ while a reranker
 * loads and after a load that failed.
 */

import { describe, it, expect } from 'vitest';
import { bootApp } from './setup/jsdom-app.mjs';

const SCRIPTS = ['i18n.js', 'app.js', 'settings-config.js'];

const MATCH = { matches_config: true, active: true, provider: 'fastembed', model: 'new' };
const OFF = { matches_config: false, active: false, provider: null, model: null };
const PREVIOUS = { matches_config: false, active: true, provider: 'fastembed', model: 'old' };

const OFF_TEXT = 'The configured reranker is not in use, so searches run without reranking.';
const PREVIOUS_TEXT = 'The previous reranker settings are still active: fastembed (old).';

function payload(live, enabled = true) {
  return {
    search: { default_top_k: 10, enable_bm25: true, enable_dense: true },
    rerank: {
      enabled,
      provider: 'fastembed',
      model: 'new',
      oversample: 2,
      min_pool: 20,
      max_pool: 200,
      timeout_s: 30,
    },
    config_mtime_ns: 1000,
    config_reload_error: null,
    config_load_warnings: [],
    ...(live === undefined ? {} : { config_rerank_live: live }),
  };
}

const flush = async (times = 20) => {
  for (let i = 0; i < times; i++) await new Promise((r) => setTimeout(r, 0));
};

/** Boot with one config, then open Settings when the server answers ``live``. */
async function openSettings(live, { enabled = true, booted = MATCH } = {}) {
  // The fetch stub reads this object at every request, so a test can change the answer.
  const responses = { '/api/config': payload(booted, enabled) };
  const { window } = await bootApp({ scripts: SCRIPTS, apiResponses: responses });
  await window.I18N.init();
  await flush();
  responses['/api/config'] = payload(live, enabled);
  await window.loadConfig();
  await flush();
  return { window, document: window.document, responses };
}

const notes = (document) => document.querySelectorAll('[data-section="rerank"] .config-live-note');
const note = (document) => {
  const all = notes(document);
  expect(all.length).toBe(1);
  return all[0];
};
const status = (document) => document.getElementById('search-config-info').textContent;

function stubPatch(window, body) {
  const original = window.fetch;
  window.fetch = async (input, init = {}) => {
    const url = typeof input === 'string' ? input : input?.url;
    if (url?.startsWith('/api/config') && init.method === 'PATCH') {
      return { ok: true, status: 200, json: async () => body, text: async () => JSON.stringify(body) };
    }
    return original(input, init);
  };
}

function edit(window, key, value) {
  const input = window.document.querySelector(`[data-section="rerank"][data-key="${key}"]`);
  input.value = value;
  input.dispatchEvent(new window.Event('input', { bubbles: true }));
  input.dispatchEvent(new window.Event('change', { bubbles: true }));
  return input;
}

describe('the note in the Reranker card', () => {
  it('says that reranking is off', async () => {
    const { document } = await openSettings(OFF);
    expect(note(document).hidden).toBe(false);
    expect(note(document).textContent).toContain(OFF_TEXT);
    expect(note(document).getAttribute('role')).toBe('status');
  });

  it('names the previous reranker while that one is in use', async () => {
    const { document } = await openSettings(PREVIOUS);
    expect(note(document).hidden).toBe(false);
    expect(note(document).textContent).toBe(PREVIOUS_TEXT);
  });

  it.each([
    ['matches', MATCH],
    ['is null', null],
    ['is absent', undefined],
  ])('is hidden when the report %s', async (_name, live) => {
    const { document } = await openSettings(live);
    expect(note(document).hidden).toBe(true);
    expect(note(document).textContent).toBe('');
  });

  it('shows a model name as text', async () => {
    const { document } = await openSettings({ ...PREVIOUS, model: '<img src=x>' });
    expect(note(document).textContent).toContain('<img src=x>');
    expect(note(document).children.length).toBe(0);
  });

  it('follows a refetch, once, and keeps a field that is being edited', async () => {
    const { window, document, responses } = await openSettings(MATCH);
    const input = edit(window, 'max_pool', '77');

    responses['/api/config'] = payload(OFF);
    await window.fetchServerConfig();
    await window.fetchServerConfig();
    expect(note(document).textContent).toContain(OFF_TEXT);

    responses['/api/config'] = payload(MATCH);
    await window.fetchServerConfig();
    expect(note(document).hidden).toBe(true);
    expect(input.isConnected).toBe(true);
    expect(input.value).toBe('77');
  });

  it('goes after a save that brings the two in line', async () => {
    const { window, document, responses } = await openSettings(PREVIOUS);
    stubPatch(window, {
      applied: [{ field: 'rerank.max_pool', old_value: '200', new_value: '77' }],
      rejected: [],
      fts_rebuild: null,
    });
    edit(window, 'max_pool', '77');
    responses['/api/config'] = payload(MATCH);
    document.querySelector('.config-save-btn[data-section="rerank"]').click();
    await flush();
    expect(note(document).hidden).toBe(true);
  });

  it('stays, with the edit, after a save that was rejected', async () => {
    const { window, document } = await openSettings(PREVIOUS);
    stubPatch(window, { applied: [], rejected: ['rerank.enabled: boom'], fts_rebuild: null });
    const input = edit(window, 'max_pool', '77');
    document.querySelector('.config-save-btn[data-section="rerank"]').click();
    await flush();
    expect(note(document).textContent).toBe(PREVIOUS_TEXT);
    expect(input.value).toBe('77');
  });

  it('follows the language', async () => {
    const { window, document } = await openSettings(PREVIOUS);
    await window.I18N.setLang('ko');
    await flush();
    expect(note(document).textContent).toBe('이전 리랭커 설정이 아직 적용 중입니다: fastembed (old)');
  });

  it('comes without a card for the report itself', async () => {
    const { document } = await openSettings(OFF);
    const sections = [...document.querySelectorAll('.config-card')].map((c) => c.dataset.section);
    expect(sections).toEqual(['search', 'rerank']);
  });
});

describe('the search status line', () => {
  const OFF_BUT_ACTIVE = { ...PREVIOUS };
  it.each([
    ['on, in use', true, MATCH, true, true],
    ['on, none in use', true, OFF, false, false],
    ['on, the previous one in use', true, PREVIOUS, true, false],
    ['off, one still in use', false, OFF_BUT_ACTIVE, true, false],
    ['on, no report', true, undefined, true, true],
    ['off, no report', false, undefined, false, false],
  ])('config %s', async (_name, enabled, live, reranking, pool) => {
    // Booted with the opposite answer, so opening Settings has to update the line.
    const { document } = await openSettings(live, { enabled, booted: reranking ? OFF : MATCH });
    expect(status(document).includes('Reranking on')).toBe(reranking);
    expect(status(document).includes('Pool 20-200')).toBe(pool);
  });
});

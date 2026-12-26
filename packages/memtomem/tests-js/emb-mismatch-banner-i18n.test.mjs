/* Behavioral guard for the embedding-mismatch banner i18n (#976, PR #1184).
 *
 * ``checkEmbeddingMismatch()`` fires at module load and now builds its text
 * with ``t('banner.emb_mismatch*')``. The locale cache is only populated by
 * ``I18N.init()`` in the DOMContentLoaded path, so the module-load fetch can
 * win the race and ``t()`` would fall back to the raw key. The fix caches the
 * status payload and re-renders the banner on ``langchange`` (init dispatches
 * one once the cache is ready). See feedback_i18n_init_order_race.md.
 *
 * This test pins the *contract*, not just the wiring: it asserts the banner
 * ends up showing localized text after boot, and — critically — re-renders
 * into Korean on ``setLang('ko')``. That single toggle defeats the mutations
 * a structural grep can't catch: dropping ``_embMismatchData = data``, making
 * the render a no-op, or rendering without the ``banner.emb_mismatch*`` keys
 * all leave the banner stuck in English (or showing the raw key) and fail here.
 */

import { describe, it, expect } from 'vitest';
import { bootApp } from './setup/jsdom-app.mjs';

const MISMATCH = {
  has_mismatch: true,
  dimension_mismatch: true,
  model_mismatch: true,
  stored: { dimension: 384, provider: 'onnx', model: 'bge-small' },
  configured: { dimension: 1024, provider: 'onnx', model: 'bge-m3' },
};

async function flush(window) {
  // JSDOM defers DOMContentLoaded (→ I18N.init → locale load → langchange)
  // and the module-load /api/embedding-status fetch across several microtasks.
  for (let i = 0; i < 16; i++) await new Promise((r) => window.setTimeout(r, 0));
}

describe('embedding-mismatch banner i18n (#976)', () => {
  it('renders localized text after the init-order race, and re-renders on language toggle', async () => {
    const dom = await bootApp({ apiResponses: { '/api/embedding-status': MISMATCH } });
    const { window } = dom;
    const { document } = window;

    await flush(window);

    const msg = document.getElementById('emb-banner-msg');
    const en = msg.textContent;

    // Settled state must be real English copy, never the raw locale keys —
    // proving the langchange re-render fixed up any lost race.
    expect(en).toContain('Embedding mismatch');
    expect(en).not.toContain('banner.emb_mismatch');
    // The DB/config facts survive interpolation.
    expect(en).toContain('384');
    expect(en).toContain('bge-m3');
    expect(en).toContain('Search may not work until resolved');

    // Toggle to Korean: the banner must re-render from cached data via t(),
    // which only works if _embMismatchData was cached AND the langchange
    // listener calls renderEmbMismatchBanner().
    await window.I18N.setLang('ko');
    await flush(window);

    const ko = msg.textContent;
    expect(ko).not.toBe(en);
    expect(ko).toContain('임베딩 불일치');
    expect(ko).toContain('차원');
    expect(ko).toContain('384'); // interpolated facts preserved across locales
    expect(ko).not.toContain('banner.emb_mismatch');
  });
});

describe('embedding reset confirmation (#3295)', () => {
  it.each([
    ['en', 0, 0, 'No chunks or vectors'],
    ['ko', 0, 0, '청크와 벡터가 없습니다'],
    ['en', 0, 1, 'All indexed vectors will be deleted'],
    ['ko', 1, 0, '모든 인덱싱된 벡터가 삭제됩니다'],
    ['en', null, 0, 'All indexed vectors will be deleted'],
    ['en', 0, null, 'All indexed vectors will be deleted'],
  ])('%s with %s chunks and %s vectors', async (lang, total, vector_count, expected) => {
    const coverage = total === null ? null : { total, with_dense: 0 };
    const status = { ...MISMATCH, coverage: { total: 0 }, vector_count: 0 };
    const { window } = await bootApp({ apiResponses: { '/api/embedding-status': status } });
    await flush(window);
    await window.I18N.setLang(lang);
    // The page loaded empty. The dialog must reflect the click-time snapshot.
    Object.assign(status, { coverage, vector_count });
    window.document.getElementById('emb-reset-btn').click();
    await flush(window);
    const message = window.document.getElementById('confirm-message').textContent;
    expect(message).toContain(expected);
    expect(message).toContain('onnx/bge-m3 (dim 1024)');
    window.close();
  });

  it('allows retry after a failed refresh and stops if the mismatch cleared', async () => {
    const apiResponses = { '/api/embedding-status': MISMATCH };
    const { window } = await bootApp({ apiResponses });
    await flush(window);
    const { document } = window;
    const button = document.getElementById('emb-reset-btn');
    const modal = document.getElementById('confirm-modal');
    const banner = document.getElementById('embedding-mismatch-banner');
    const fetch = window.fetch;
    window.fetch = async () => { throw new Error('offline'); };
    button.click();
    await flush(window);
    expect(modal.hidden).toBe(true);
    expect(banner.hidden).toBe(false);
    expect(button.disabled).toBe(false);

    window.fetch = fetch;
    apiResponses['/api/embedding-status'] = { has_mismatch: false };
    button.click();
    await flush(window);
    expect(modal.hidden).toBe(true);
    expect(banner.hidden).toBe(true);
    window.close();
  });
});

describe('incomplete configured identity (#4354)', () => {
  it.each([
    ['en', 'set embedding.model in your configuration'],
    ['ko', '설정에서 embedding.model 값을 지정'],
  ])('%s names the missing setting and offers no reset', async (lang, expected) => {
    const status = {
      ...MISMATCH,
      configured: { dimension: 384, provider: 'onnx', model: '' },
      missing_setting: 'embedding.model',
    };
    const { window } = await bootApp({ apiResponses: { '/api/embedding-status': status } });
    await flush(window);
    await window.I18N.setLang(lang);
    await flush(window);
    const { document } = window;
    expect(document.getElementById('embedding-mismatch-banner').hidden).toBe(false);
    expect(document.getElementById('emb-banner-msg').textContent).toContain(expected);
    expect(document.getElementById('emb-reset-btn').hidden).toBe(true);
    window.close();
  });
});

describe('stamp changed while the server ran (#4444)', () => {
  const CHANGED = { ...MISMATCH, changed_while_open: true };

  const EN = 'The stored embedding settings changed while `mm web` was running. Check your '
    + 'configuration against them, then restart `mm web`; resetting from here could delete '
    + 'existing vectors.';
  const KO = '`mm web` 실행 중에 저장된 임베딩 설정이 바뀌었습니다. 설정을 저장된 값과 대조한 뒤 '
    + '`mm web`을 다시 시작하세요. 여기서 재설정하면 기존 벡터가 삭제될 수 있습니다.';

  it.each([
    ['en', null, EN],
    ['ko', null, KO],
    // With a missing setting as well: the restart sentence replaces that one.
    ['en', 'embedding.model', EN],
  ])('%s (missing setting: %s) names the restart and offers no reset', async (lang, missing_setting, sentence) => {
    const status = { ...CHANGED, missing_setting };
    const { window } = await bootApp({ apiResponses: { '/api/embedding-status': status } });
    await flush(window);
    const { document } = window;
    // The first render, before any language event repaints the banner.
    expect(document.getElementById('emb-reset-btn').hidden).toBe(true);
    expect(document.getElementById('emb-banner-msg').textContent.endsWith(EN)).toBe(true);
    await window.I18N.setLang(lang);
    await flush(window);
    const text = document.getElementById('emb-banner-msg').textContent;
    expect(document.getElementById('embedding-mismatch-banner').hidden).toBe(false);
    expect(text.endsWith(sentence)).toBe(true);
    expect(text).not.toContain('embedding.model');
    expect(text).not.toContain('banner.emb_');
    expect(document.getElementById('emb-reset-btn').hidden).toBe(true);
    window.close();
  });

  it('stops at the click when the stamp changed after the banner was drawn', async () => {
    const apiResponses = { '/api/embedding-status': { ...MISMATCH } };
    const { window } = await bootApp({ apiResponses });
    await flush(window);
    const { document } = window;
    const button = document.getElementById('emb-reset-btn');
    const msg = document.getElementById('emb-banner-msg');
    expect(button.hidden).toBe(false);
    expect(msg.textContent).not.toContain('restart `mm web`');

    // Hidden at the end is not enough: the dialog must never have opened.
    const modal = document.getElementById('confirm-modal');
    let opened = false;
    new window.MutationObserver(() => { if (!modal.hidden) opened = true; })
      .observe(modal, { attributes: true });

    const posts = [];
    const fetch = window.fetch;
    window.fetch = async (url, init) => {
      if ((init?.method || 'GET') !== 'GET') posts.push(String(url));
      return fetch(url, init);
    };
    apiResponses['/api/embedding-status'] = CHANGED;
    button.click();
    await flush(window);

    expect(opened).toBe(false);
    expect(modal.hidden).toBe(true);
    expect(posts).toEqual([]);
    expect(button.hidden).toBe(true);
    expect(msg.textContent.endsWith(EN)).toBe(true);

    // The fresh status is what later renders use.
    await window.I18N.setLang('ko');
    await flush(window);
    expect(msg.textContent.endsWith(KO)).toBe(true);
    expect(button.hidden).toBe(true);
    window.close();
  });
});

describe('reasons the server refuses a reset (#4458)', () => {
  const REASONS = [
    ['missing_setting', 'embedding.model', 'set embedding.model in your configuration', 'embedding.model 값을 지정'],
    ['rejected_config', ['config.json', 'config.d/20.json'], 'could not be used: config.json, config.d/20.json.', '설정 파일이 있습니다: config.json, config.d/20.json.'],
    ['restart_required', true, 'The configuration changed after `mm web` started.', '시작된 뒤 설정이 바뀌었습니다'],
  ];

  it.each(REASONS)('%s hides the reset and says what to do', async (key, value, en, ko) => {
    const { window } = await bootApp({
      apiResponses: { '/api/embedding-status': { ...MISMATCH, [key]: value } },
    });
    await flush(window);
    const msg = window.document.getElementById('emb-banner-msg');
    expect(msg.textContent).toContain(en);
    expect(window.document.getElementById('emb-reset-btn').hidden).toBe(true);
    await window.I18N.setLang('ko');
    await flush(window);
    expect(msg.textContent).toContain(ko);
    window.close();
  });

  it('names the first thing to fix when there are several reasons', async () => {
    // The order the reset route checks them in; a stamp changed by another process leads.
    const all = { missing_setting: 'embedding.model', rejected_config: ['config.d/20.json'], restart_required: true };
    const leads = [
      [{ ...all, changed_while_open: true }, 'The stored embedding settings changed'],
      [all, 'could not be used: config.d/20.json.'],
      [{ ...all, rejected_config: [] }, 'set embedding.model'],
    ];
    for (const [reasons, lead] of leads) {
      const { window } = await bootApp({
        apiResponses: { '/api/embedding-status': { ...MISMATCH, ...reasons } },
      });
      await flush(window);
      const text = window.document.getElementById('emb-banner-msg').textContent;
      const said = ['The stored embedding settings changed', 'could not be used', 'set embedding.model', 'The configuration changed after']
        .filter((part) => text.includes(part));
      expect(said).toHaveLength(1);
      expect(text).toContain(lead);
      window.close();
    }
  });

  it.each(REASONS)('%s found at the click opens no confirmation', async (key, value, en) => {
    const apiResponses = {
      '/api/embedding-status': { ...MISMATCH, rejected_config: [], restart_required: false },
    };
    const { window } = await bootApp({ apiResponses });
    await flush(window);
    const { document } = window;
    const button = document.getElementById('emb-reset-btn');
    expect(button.hidden).toBe(false);
    const modal = document.getElementById('confirm-modal');
    let opened = false;
    new window.MutationObserver(() => { if (!modal.hidden) opened = true; })
      .observe(modal, { attributes: true });

    apiResponses['/api/embedding-status'] = { ...MISMATCH, [key]: value };
    button.click();
    await flush(window);

    expect(opened).toBe(false);
    expect(button.hidden).toBe(true);
    expect(document.getElementById('emb-banner-msg').textContent).toContain(en);
    window.close();
  });
});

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

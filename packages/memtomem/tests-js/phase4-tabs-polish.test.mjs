/**
 * Phase 4 tab polish regression tests:
 *  - Index Compose Write|Preview, live metrics, and sessionStorage draft (no localStorage)
 *  - Timeline server-side since/until UTC params, empty heatmap hide, and has_more notice
 *  - Config _markConfigDirty clears dirty state when reverted to dataset.original
 */

import { describe, it, expect } from 'vitest';
import { bootApp } from './setup/jsdom-app.mjs';

describe('Phase 4 tab polish', () => {
  it('Index Compose persists draft in sessionStorage (not localStorage) and renders preview + metrics', async () => {
    const dom = await bootApp();
    const { window } = dom;
    const { document: doc, I18N } = window;
    await I18N.init();

    const ta = doc.getElementById('add-content');
    const metrics = doc.getElementById('add-metrics');
    const previewBtn = doc.getElementById('add-mode-preview');
    const previewEl = doc.getElementById('add-preview');

    ta.value = '# Hello\n\nTwo words here';
    ta.dispatchEvent(new window.Event('input', { bubbles: true }));

    expect(metrics.textContent).toContain('23');
    expect(window.sessionStorage.getItem('memtomem.compose.draft')).toContain('Two words here');
    expect(window.localStorage.getItem('memtomem.compose.draft')).toBeNull();

    previewBtn.click();
    expect(ta.hidden).toBe(true);
    expect(previewEl.hidden).toBe(false);
    expect(previewEl.textContent).toContain('Two words here');
  });

  it('Timeline custom range sends UTC since/until without days, shows has_more badge, and hides heatmap on empty', async () => {
    const seenUrls = [];
    const dom = await bootApp({
      scripts: ['i18n.js', 'icons.js', 'app.js', 'timeline.js'],
    });
    const { window } = dom;
    const { document: doc, I18N } = window;
    await I18N.init();

    const origFetch = window.fetch;
    window.fetch = async (url, init) => {
      if (String(url).startsWith('/api/timeline')) {
        seenUrls.push(String(url));
        const body = seenUrls.length === 1
          ? {
              chunks: [
                {
                  id: 'c1',
                  source_file: '/notes/a.md',
                  content: 'hello world',
                  chunk_type: 'section',
                  created_at: '2025-01-15T12:00:00Z',
                  tags: ['demo'],
                },
              ],
              total: 1,
              has_more: true,
            }
          : { chunks: [], total: 0, has_more: false };
        return {
          ok: true,
          status: 200,
          headers: new window.Headers({ 'content-type': 'application/json' }),
          json: async () => body,
          text: async () => JSON.stringify(body),
        };
      }
      return origFetch(url, init);
    };

    const daysSel = doc.getElementById('tl-days');
    daysSel.value = 'custom';
    daysSel.dispatchEvent(new window.Event('change', { bubbles: true }));
    doc.getElementById('tl-date-from').value = '2025-01-01';
    doc.getElementById('tl-date-to').value = '2025-01-31';

    await window.loadTimeline();

    expect(seenUrls).toHaveLength(1);
    const parsed = new URL(seenUrls[0], 'http://localhost');
    expect(parsed.searchParams.has('days')).toBe(false);
    expect(parsed.searchParams.get('since')).toMatch(/Z$/);
    expect(parsed.searchParams.get('until')).toMatch(/Z$/);
    expect(doc.querySelector('.tl-truncated-badge')).not.toBeNull();
    expect(doc.getElementById('tl-heatmap').hidden).toBe(false);

    // Second fetch returns empty -> heatmap must hide
    await window.loadTimeline();
    expect(doc.getElementById('tl-heatmap').hidden).toBe(true);
  });

  it('Config _markConfigDirty clears dirty dot and disables Save when value is reverted', async () => {
    const dom = await bootApp({
      scripts: ['i18n.js', 'icons.js', 'app.js', 'settings-config.js'],
      apiResponses: {
        '/api/config/defaults': { search: { default_top_k: 10 } },
        '/api/config': {
          search: { default_top_k: 10 },
          _meta: { config_path: '/tmp/config.toml', config_mtime_ns: '1' },
        },
      },
    });
    const { window } = dom;
    const { document: doc, I18N } = window;
    await I18N.init();

    await window.loadConfig();

    const inp = doc.querySelector('.config-card[data-section="search"] input[data-key="default_top_k"]');
    const saveBtn = doc.querySelector('.config-save-btn[data-section="search"]');
    expect(inp).not.toBeNull();
    expect(saveBtn.disabled).toBe(true);

    inp.value = '25';
    inp.dispatchEvent(new window.Event('input', { bubbles: true }));
    expect(saveBtn.disabled).toBe(false);
    expect(doc.querySelector('.config-section-chip[data-section="search"] .config-section-dirty')).not.toBeNull();

    // Revert to original -> dirty clears
    inp.value = inp.dataset.original;
    inp.dispatchEvent(new window.Event('input', { bubbles: true }));
    expect(saveBtn.disabled).toBe(true);
    expect(doc.querySelector('.config-section-chip[data-section="search"] .config-section-dirty')).toBeNull();
  });

  it('Tags tab hides strict 40-char SHA and from-* tags by default without hiding user tags', async () => {
    const shaTag = 'git-head-3d816f89ef79ce09ca7f17af4b4554312eeb4395';
    const dom = await bootApp({
      apiResponses: {
        '/api/tags': {
          tags: [
            { tag: shaTag, count: 13 },
            { tag: 'head-d38baccc84d117430c949582c8bef52f0f954a06', count: 15 },
            { tag: 'from-claude-code', count: 12 },
            { tag: 'memory-update', count: 10 },
            { tag: 'head-1234567', count: 4 },
            { tag: 'preference', count: 12 },
          ],
        },
      },
    });
    const { window } = dom;
    const { document: doc, I18N } = window;
    await I18N.init();

    await window.loadTags();

    // Strict 40-char SHAs + from-* are hidden; user tags (memory-update, head-1234567, preference) stay visible
    const toggleBtn = doc.getElementById('tags-hide-system-btn');
    expect(toggleBtn.hidden).toBe(false);
    expect(toggleBtn.getAttribute('aria-pressed')).toBe('true');
    const initialCloud = Array.from(doc.querySelectorAll('#tags-cloud .tag-cloud-item')).map(b => b.dataset.tag);
    expect(initialCloud).toEqual(['preference', 'memory-update', 'head-1234567']);

    // Clicking toggle reveals system tags and shortens the 40-char SHA display label
    toggleBtn.click();
    expect(toggleBtn.getAttribute('aria-pressed')).toBe('false');
    const shaBtn = doc.querySelector(`#tags-cloud .tag-cloud-item[data-tag="${shaTag}"]`);
    expect(shaBtn).not.toBeNull();
    expect(shaBtn.textContent).toContain('git-head-3d816f8…');
    expect(shaBtn.getAttribute('title')).toContain(shaTag);
  });
});

import { describe, expect, it } from 'vitest';
import { bootApp } from './setup/jsdom-app.mjs';

describe('Phase 3 — Home, Search, and Sources core UX & perf', () => {
  it('jumps to Search custom date filter on heatmap click in Simple mode', async () => {
    const dom = await bootApp();
    const { window } = dom;
    const { document, I18N } = window;
    await I18N.init();

    // Default mode is Simple (timeline hidden)
    expect(window._visibleMainTabs()).not.toContain('timeline');
    window._jumpToTimelineDate('2026-06-15');

    expect(document.querySelector('.tab-btn.active')?.dataset.tab).toBe('search');
    expect(document.getElementById('date-range-preset').value).toBe('custom');
    expect(document.getElementById('date-from').value).toBe('2026-06-15');
    expect(document.getElementById('date-to').value).toBe('2026-06-15');
    expect(document.getElementById('search-filters').hidden).toBe(false);
  });

  it('defers Related Chunks /api/search fetch until the user expands #related-toggle', async () => {
    const dom = await bootApp({
      scripts: ['i18n.js', 'icons.js', 'app.js', 'settings-namespaces.js'],
      apiResponses: {
        '/api/search': { results: [] },
        '/api/chunks': { chunks: [], total: 0 },
      },
    });
    const { window } = dom;
    const { document, I18N } = window;
    await I18N.init();

    const searchUrls = [];
    const origFetch = window.fetch;
    window.fetch = (url, opts) => {
      if (String(url).includes('/api/search')) searchUrls.push(String(url));
      return origFetch(url, opts);
    };

    window.showDetail({
      chunk: {
        id: '11111111-1111-4111-8111-111111111111',
        source_file: '/notes/a.md',
        content: 'Some sample note body for related chunks.',
        chunk_type: 'markdown_section',
        start_line: 1,
        end_line: 3,
        heading_hierarchy: [],
        tags: [],
        namespace: 'default',
      },
      score: 0.9,
      rank: 1,
      source: 'bm25',
    });

    await new Promise(r => setTimeout(r, 30));
    expect(searchUrls).toHaveLength(0);

    document.getElementById('related-toggle').click();
    await new Promise(r => setTimeout(r, 30));
    expect(searchUrls.length).toBeGreaterThanOrEqual(1);
  });

  it('lazily renders Document View for large documents (>20 chunks) only on toggle', async () => {
    const chunks = Array.from({ length: 25 }, (_, i) => ({
      id: `22222222-2222-4222-8222-${String(i).padStart(12, '0')}`,
      source_file: '/notes/large-doc.md',
      content: `Chunk body ${i}.`,
      chunk_type: 'markdown_section',
      start_line: i * 3 + 1,
      end_line: i * 3 + 3,
      heading_hierarchy: ['Section'],
      tags: [],
      namespace: 'default',
    }));
    const dom = await bootApp({
      apiResponses: {
        '/api/chunks': { total: chunks.length, chunks },
      },
    });
    const { window } = dom;
    const { document, I18N } = window;
    await I18N.init();

    await window.browseSource('/notes/large-doc.md');
    const docView = document.querySelector('#chunks-browser .document-view');
    expect(docView).not.toBeNull();
    expect(docView.hidden).toBe(true);
    expect(docView.querySelectorAll('.doc-chunk-block')).toHaveLength(0);

    const buttons = document.querySelectorAll('#chunks-browser .view-mode-btn');
    buttons[1].click();
    expect(docView.hidden).toBe(false);
    expect(docView.querySelectorAll('.doc-chunk-block')).toHaveLength(25);
  });

  it('paginates large directory groups (>50 files) into 50-item batches and lazy-renders closed details', async () => {
    const dom = await bootApp();
    const { window } = dom;
    const { document, I18N } = window;
    await I18N.init();

    const dir = '/notes/big';
    const items = Array.from({ length: 75 }, (_, i) => ({
      path: `${dir}/file-${i}.md`,
      memory_dir: dir,
      chunk_count: 2,
    }));
    const group = window._renderMemoryDirGroup(dir, items, null, 2, { open: false });
    document.body.appendChild(group);

    // Closed <details> with >50 items: zero source items materialized initially
    expect(group.open).toBe(false);
    expect(group.querySelectorAll('.source-item')).toHaveLength(0);

    // Opening materializes first 50 + Show more button
    group.open = true;
    group.dispatchEvent(new window.Event('toggle'));
    expect(group.querySelectorAll('.source-item')).toHaveLength(50);
    const moreBtn = group.querySelector('.sources-group-more-btn');
    expect(moreBtn).not.toBeNull();

    // Clicking Show more loads remaining 25
    moreBtn.click();
    expect(group.querySelectorAll('.source-item')).toHaveLength(75);
    expect(group.querySelector('.sources-group-more-btn')).toBeNull();
  });

  it('lazy source group renders through index >= 50 when pendingActivatePath or browsedSource is inside', async () => {
    const dom = await bootApp();
    const { window } = dom;
    const { document, I18N } = window;
    await I18N.init();

    const dir = '/notes/huge';
    const items = Array.from({ length: 60 }, (_, i) => ({
      path: `${dir}/file-${i}.md`,
      memory_dir: dir,
      chunk_count: 1,
    }));

    // Case 1: pendingActivatePath targets index 55 -> must materialize past 55 immediately
    window.STATE.pendingActivatePath = `${dir}/file-55.md`;
    const g1 = window._renderMemoryDirGroup(dir, items, null, 2, { open: true });
    document.body.appendChild(g1);
    expect(g1.querySelectorAll('.source-item')).toHaveLength(60);
    expect(g1.querySelector(`.source-item[title="${dir}/file-55.md"]`)).not.toBeNull();

    // Case 2: browsedSource targets index 55 during re-render -> must keep it in DOM
    window.STATE.pendingActivatePath = null;
    window.STATE.browsedSource = `${dir}/file-55.md`;
    const g2 = window._renderMemoryDirGroup(dir, items, null, 2, { open: true });
    document.body.appendChild(g2);
    expect(g2.querySelectorAll('.source-item')).toHaveLength(60);
    expect(g2.querySelector(`.source-item[title="${dir}/file-55.md"]`)).not.toBeNull();
  });

  it('Home loadDashboard falls back to /api/timeline?days=365&limit=1000 when /api/timeline/activity fails', async () => {
    const dom = await bootApp();
    const { window } = dom;
    await window.I18N.init();

    const seen = [];
    const origFetch = window.fetch;
    window.fetch = async (input, init) => {
      const url = typeof input === 'string' ? input : input?.url || '';
      seen.push(url);
      if (url.startsWith('/api/timeline/activity')) {
        return { ok: false, status: 404, json: async () => ({ detail: 'Not Found' }), text: async () => 'Not Found' };
      }
      if (url.startsWith('/api/timeline?')) {
        return { ok: true, status: 200, json: async () => ({ chunks: [{ created_at: '2026-07-01T10:00:00Z' }], has_more: false }) };
      }
      if (url.startsWith('/api/stats')) {
        return { ok: true, status: 200, json: async () => ({ total_chunks: 1, total_sources: 1, home_sources: [] }) };
      }
      if (url.startsWith('/api/config')) {
        return { ok: true, status: 200, json: async () => ({}) };
      }
      return origFetch(input, init);
    };

    await window.loadDashboard();
    expect(seen.some(u => u.startsWith('/api/timeline/activity'))).toBe(true);
    expect(seen).toContain('/api/timeline?days=365&limit=1000');
  });
});

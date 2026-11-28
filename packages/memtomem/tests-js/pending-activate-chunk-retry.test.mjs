/* Regression guards for Timeline -> Source chunk activation.
 *
 * Issue #680: a target chunk beyond the first fetch used to clear
 * ``STATE.pendingActivateChunkId`` on the initial miss, so a later Load All
 * / pagination fetch had nothing left to retry.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest';
import { bootApp } from './setup/jsdom-app.mjs';

function chunk(id) {
  return {
    id,
    chunk_type: 'paragraph',
    start_line: 1,
    end_line: 2,
    heading_hierarchy: [],
    content: `content for ${id}`,
  };
}

async function nextFrame(window) {
  await new Promise(resolve => window.requestAnimationFrame(resolve));
}

describe('browseSource pending chunk activation retry', () => {
  let window;
  let document;
  let toasts;
  let requests;

  beforeEach(async () => {
    const dom = await bootApp({ scripts: ['i18n.js', 'app.js'] });
    window = dom.window;
    document = window.document;
    toasts = [];
    requests = [];

    window.CSS = window.CSS || {};
    window.CSS.escape = window.CSS.escape || (value => String(value).replace(/"/g, '\\"'));
    window.Element.prototype.scrollIntoView = function scrollIntoViewSpy() {
      this.dataset.scrolled = 'true';
    };
    window.showToast = (msg, level) => {
      toasts.push({ msg, level });
    };
  });

  function stubChunksByLimit(responsesByLimit) {
    const originalFetch = window.fetch;
    window.fetch = async (input, init) => {
      const url = typeof input === 'string' ? input : input?.url;
      if (url && url.startsWith('/api/chunks')) {
        const parsed = new URL(url, 'http://localhost');
        const limit = Number(parsed.searchParams.get('limit'));
        requests.push({ source: parsed.searchParams.get('source'), limit });
        const chunks = await (responsesByLimit[limit] || []);
        return {
          ok: true,
          status: 200,
          json: async () => ({ chunks, total: Math.max(501, chunks.length) }),
          text: async () => '{}',
        };
      }
      return originalFetch(input, init);
    };
  }

  it('keeps the pending chunk id after a same-source miss and clears it after retry success', async () => {
    const sourcePath = '/notes/large.md';
    const targetId = 'target-501';
    stubChunksByLimit({
      100: [chunk('first-visible')],
      500: [chunk('first-visible'), chunk(targetId)],
    });
    Object.assign(window.STATE, {
      pendingActivateChunkId: targetId,
      pendingActivateChunkSourcePath: sourcePath,
    });

    await window.browseSource(sourcePath, 100);
    await nextFrame(window);

    expect(window.STATE.pendingActivateChunkId).toBe(targetId);
    expect(window.STATE.pendingActivateChunkSourcePath).toBe(sourcePath);
    expect(toasts.some(toast => toast.level === 'info')).toBe(true);

    await window.browseSource(sourcePath, 500);
    await nextFrame(window);

    const card = document.querySelector(`.chunk-card[data-chunk-id="${targetId}"]`);
    expect(card).not.toBeNull();
    expect(card?.dataset.scrolled).toBe('true');
    expect(card?.classList.contains('tl-target-flash')).toBe(true);
    expect(window.STATE.pendingActivateChunkId).toBe('');
    expect(window.STATE.pendingActivateChunkSourcePath).toBe('');
    expect(requests.map(req => req.limit)).toEqual([100, 500]);
  });

  it('does not consume a pending chunk target while browsing another source', async () => {
    stubChunksByLimit({ 100: [chunk('target-501')] });
    Object.assign(window.STATE, {
      pendingActivateChunkId: 'target-501',
      pendingActivateChunkSourcePath: '/notes/large.md',
    });

    await window.browseSource('/notes/other.md', 100);
    await nextFrame(window);

    expect(window.STATE.pendingActivateChunkId).toBe('target-501');
    expect(window.STATE.pendingActivateChunkSourcePath).toBe('/notes/large.md');
    expect(toasts).toEqual([]);
  });

  it.each([
    ['another chunk', 'next'],
    ['the same chunk', 'first'],
  ])('keeps a newer Timeline jump to %s while its source tree is loading (#3293)', async (_, nextId) => {
    const sourcePath = '/notes/timeline.md';
    stubChunksByLimit({ 500: [chunk('first'), chunk('next')] });
    window.STATE.allSources = [{ path: sourcePath, chunk_count: 2, namespaces: [] }];
    // Deliver the source tree separately from the Timeline jump and chunk fetch.
    window.loadSources = () => {};
    const frames = [];
    window.requestAnimationFrame = (callback) => frames.push(callback);
    const runFrames = () => frames.splice(0).forEach(callback => callback(0));
    const card = (id) => document.querySelector(`.chunk-card[data-chunk-id="${id}"]`);

    window._navigateToSource(sourcePath, 'first');
    window.renderSourceTree(window.STATE.allSources);
    await vi.waitFor(() => expect(card('first')).not.toBeNull());
    const earlierCard = card('first');
    expect(frames.length).toBeGreaterThan(0);

    window._navigateToSource(sourcePath, nextId);
    runFrames();
    expect(window.STATE.pendingActivateChunkId).toBe(nextId);
    expect(earlierCard.classList.contains('tl-target-flash')).toBe(false);

    window.renderSourceTree(window.STATE.allSources);
    await vi.waitFor(() => expect(card(nextId)).not.toBeNull());
    runFrames();
    expect(card(nextId).classList.contains('tl-target-flash')).toBe(true);
    expect(window.STATE.pendingActivateChunkId).toBe('');
  });

  it.each([200, 500])('ignores an older Sources response (%i) during a newer jump (#3293)', async (oldStatus) => {
    const earlierSource = '/notes/a.md';
    const latestSource = '/notes/b.md';
    const sources = [earlierSource, latestSource].map(path => ({
      path, chunk_count: 1, namespaces: [],
    }));
    let finishLatestChunks;
    const latestChunks = new Promise(resolve => { finishLatestChunks = resolve; });
    stubChunksByLimit({ 100: [chunk('first')], 500: latestChunks });

    const treeResponses = [];
    const upstream = window.fetch;
    window.fetch = (input, opts) => {
      if (input === '/api/sources?limit=10000') {
        return new Promise(resolve => treeResponses.push(resolve));
      }
      return upstream(input, opts);
    };
    const treeLoads = [];
    const loadSources = window.loadSources;
    window.loadSources = () => {
      const load = loadSources();
      treeLoads.push(load);
      return load;
    };
    const treeResponse = status => ({
      ok: status === 200, status, json: async () => ({ sources, detail: 'Old request failed' }),
    });

    window._navigateToSource(earlierSource, 'first');
    window._navigateToSource(latestSource, 'latest');
    treeResponses[1](treeResponse(200));
    await treeLoads[1];
    expect(requests).toEqual([{ source: latestSource, limit: 500 }]);

    treeResponses[0](treeResponse(oldStatus));
    await treeLoads[0];
    expect(requests).toEqual([{ source: latestSource, limit: 500 }]);
    expect(document.querySelector('.source-item.active')?.title).toBe(latestSource);

    finishLatestChunks([chunk('latest')]);
    await vi.waitFor(() => {
      expect(document.querySelector('.chunk-card.tl-target-flash')?.dataset.chunkId).toBe('latest');
    });
  });

  it('manual source item click clears a stale pending chunk target', () => {
    Object.assign(window.STATE, {
      pendingActivateChunkId: 'target-501',
      pendingActivateChunkSourcePath: '/notes/large.md',
    });
    stubChunksByLimit({ 100: [chunk('other')] });

    const item = window._renderMemorySourceItem(
      { path: '/notes/other.md', chunk_count: 1, namespaces: [] },
      1,
    );
    document.body.appendChild(item);

    item.click();

    expect(window.STATE.pendingActivateChunkId).toBe('');
    expect(window.STATE.pendingActivateChunkSourcePath).toBe('');
  });
});

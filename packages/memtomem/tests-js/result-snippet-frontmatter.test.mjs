/* #3092: a result snippet starts at the note's body, not its raw YAML frontmatter.
 *
 * Whether a result's content opens with its file's frontmatter is the server's
 * answer (``leading_frontmatter`` on each ``/api/search`` and ``/similar``
 * result): ``topic_kv`` stores the same shape as a real block. When the query's
 * only visible highlight is in the frontmatter, the snippet stays as it was, so
 * the result keeps a visible reason for being there.
 *
 * Indexed contents are the ones ``tests/test_chunk_frontmatter_route.py``
 * re-indexes and compares (``fixtures/frontmatter-indexed.json``).
 */

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, it, expect } from 'vitest';
import { bootApp } from './setup/jsdom-app.mjs';

const FIXTURE = JSON.parse(fs.readFileSync(
  path.join(path.dirname(fileURLToPath(import.meta.url)), 'fixtures/frontmatter-indexed.json'),
  'utf8',
));
const CASES = Object.fromEntries(FIXTURE.map((e) => [e.name, e]));

const A = 'a1b2c3d4-0000-4000-8000-00000000000a';
const BASIC = CASES.basic.content; // '---\ntags: [alpha]\nowner: zqxvteam\n---\n\nRedis LRU eviction.'

function result(id, content, leading, { source = '/m/note.md', start = 1 } = {}) {
  const r = {
    chunk: {
      id, content, source_file: source, chunk_type: 'markdown_section',
      start_line: start, end_line: start + 6, heading_hierarchy: [], tags: [],
      namespace: 'default', created_at: '2026-11-01T00:00:00Z',
    },
    score: 0.5, rank: 1, source: 'bm25',
  };
  if (leading !== undefined) r.leading_frontmatter = leading;
  return r;
}

const ok = (body) => ({ ok: true, status: 200, json: async () => body });

async function boot({ similar = [] } = {}) {
  const dom = await bootApp({
    scripts: [
      'vendor/purify.min.js', 'vendor/marked.umd.js',
      'i18n.js', 'app.js', 'settings-namespaces.js',
    ],
  });
  const { window } = dom;
  window.showToast = () => {};
  window.HTMLElement.prototype.scrollIntoView = () => {};
  const upstream = window.fetch;
  window.fetch = async (input, opts) => {
    const url = typeof input === 'string' ? input : input?.url || '';
    if (/\/api\/chunks\/[^/?]+\/similar/.test(url)) {
      return ok({ results: similar, total: similar.length });
    }
    if (/\/api\/chunks\/[^/?]+\/frontmatter$/.test(url)) return ok({ leading: false });
    return upstream(input, opts);
  };
  await window.I18N.init();
  return window;
}

const settle = async (window) => {
  for (let i = 0; i < 20; i++) await new Promise((r) => window.setTimeout(r, 0));
};

function searchSnippet(window, r, query) {
  window.STATE.lastQuery = query;
  window.renderResults([r], {});
  return window.document.querySelector('.result-snippet');
}

describe('search result snippet frontmatter (#3092)', () => {
  it('starts at the body when the server certifies the block', async () => {
    const w = await boot();
    const el = searchSnippet(w, result(A, BASIC, true), 'eviction');
    expect(el.textContent).toBe('Redis LRU eviction.');
    expect(el.querySelector('mark')?.textContent).toBe('eviction');
  });

  it('starts at the body for every certified fixture entry with a body', async () => {
    const w = await boot();
    for (const entry of FIXTURE.filter((e) => e.leading)) {
      const el = searchSnippet(w, result(A, entry.content, true), '');
      // The fixture's bodies follow a blank line and have no indentation.
      const rest = entry.content.slice(entry.block.length).replace(/^\s+/, '');
      // A frontmatter-only chunk has no body to start at: it stays as it was.
      expect(el.textContent, entry.name).toBe(rest || entry.content);
      if (rest) expect(el.textContent.startsWith('---'), entry.name).toBe(false);
    }
  });

  it('drops the blank lines before the body, not its indentation', async () => {
    const w = await boot();
    const content = '---\ntags: [alpha]\n---\n\n \t\n    indented code';
    const el = searchSnippet(w, result(A, content, true), '');
    expect(el.textContent).toBe('    indented code');
  });

  it('keeps the snippet when the only visible hit is in the frontmatter', async () => {
    const w = await boot();
    const el = searchSnippet(w, result(A, BASIC, true), 'zqxvteam');
    expect(el.textContent).toBe(BASIC);
    expect(el.querySelector('mark')?.textContent).toBe('zqxvteam');
  });

  it('starts at the body when the body also shows the hit', async () => {
    const w = await boot();
    const content = '---\nowner: zqxvteam\n---\n\nAsk zqxvteam first.';
    const el = searchSnippet(w, result(A, content, true), 'zqxvteam');
    expect(el.textContent).toBe('Ask zqxvteam first.');
    expect(el.querySelector('mark')?.textContent).toBe('zqxvteam');
  });

  it('judges the hit on the cut body, not the whole body', async () => {
    const w = await boot();
    const content = `---\nowner: zqxvteam\n---\n\n${'filler '.repeat(40)}zqxvteam`;
    const el = searchSnippet(w, result(A, content, true), 'zqxvteam');
    // The body's hit is past the 200-character cut: the frontmatter one is kept.
    expect(el.textContent.startsWith('---\nowner: zqxvteam')).toBe(true);
    expect(el.querySelector('mark')?.textContent).toBe('zqxvteam');
  });

  it('starts at the body when no lexical hit is visible anywhere', async () => {
    const w = await boot();
    const el = searchSnippet(w, result(A, BASIC, true), 'semantic only');
    expect(el.textContent).toBe('Redis LRU eviction.');
  });

  it('never strips content the server did not certify', async () => {
    const w = await boot();
    for (const name of ['topic_kv', 'topic_prose']) {
      const { content } = CASES[name];
      expect(searchSnippet(w, result(A, content, false), '').textContent, name).toBe(content);
    }
    // An older server sends no flag.
    expect(searchSnippet(w, result(A, BASIC), '').textContent).toBe(BASIC);
  });

  it('does not take an escaped entity in the body for a hit', async () => {
    const w = await boot();
    // ``&`` is escaped to ``&amp;``; the query must not match inside it.
    const content = '---\nowner: amp\n---\n\nA & B';
    const el = searchSnippet(w, result(A, content, true), 'amp');
    expect(el.textContent).toBe(content);
    expect([...el.querySelectorAll('mark')].map((m) => m.textContent)).toEqual(['amp']);
  });

  it('shows markup in the block as text, not as HTML', async () => {
    const w = await boot();
    const { content } = CASES.markup;
    const el = searchSnippet(w, result(A, content, true), 'pwned');
    expect(el.querySelector('img')).toBe(null);
    expect(el.textContent).toBe(content);
  });
});

describe('similar card and related list snippets (#3092)', () => {
  it('the similar card starts at the body', async () => {
    const w = await boot({ similar: [result(A, BASIC, true)] });
    w.STATE.selectedChunkId = 'b1b2c3d4-0000-4000-8000-00000000000b';
    await w.findSimilar();
    await settle(w);
    const el = w.document.querySelector('#similar-list .similar-card-content');
    expect(el.textContent).toBe('Redis LRU eviction.');
  });

  it('the similar card keeps an uncertified block', async () => {
    const { content } = CASES.topic_kv;
    const w = await boot({ similar: [result(A, content, false)] });
    w.STATE.selectedChunkId = 'b1b2c3d4-0000-4000-8000-00000000000b';
    await w.findSimilar();
    await settle(w);
    expect(w.document.querySelector('#similar-list .similar-card-content').textContent)
      .toBe(content);
  });

  it('the related list starts at the body', async () => {
    const w = await boot();
    w.eval(`_relatedResults = ${JSON.stringify([result(A, BASIC, true)])}; _renderRelatedList();`);
    const el = w.document.querySelector('#related-list .similar-item-snippet');
    expect(el.textContent).toBe('Redis LRU eviction.');
  });
});

describe('highlightText', () => {
  it('marks matches in the text and escapes everything around them', async () => {
    const w = await boot();
    expect(w.highlightText('A & B <lt> amp', 'amp lt')).toBe(
      'A &amp; B &lt;<mark>lt</mark>&gt; <mark>amp</mark>',
    );
    expect(w.highlightText('<b>x</b>', '<b>')).toBe('<mark>&lt;b&gt;</mark>x&lt;/b&gt;');
    expect(w.highlightText('a & b', '')).toBe('a &amp; b');
    expect(w.highlightText('Quote "q" QUOTE', 'quote')).toBe(
      '<mark>Quote</mark> &quot;q&quot; <mark>QUOTE</mark>',
    );
  });
});

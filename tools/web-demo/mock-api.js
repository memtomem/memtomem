// In-browser stand-in for the `mm web` API, used only by the static demo.
//
// `build.py` loads this before any of the real Web UI scripts. It wraps
// `window.fetch`: requests for `/api/*` are answered here, and other
// root-relative paths (`/locales/en.json`) are re-pointed at the folder the
// demo is served from, so the unmodified UI works under a sub-path such as
// GitHub Pages' `/<repo>/`.
//
// Answers come from `fixtures.json`, which `record.py` captured from a real
// `mm web` serving a synthetic corpus. Search, the memory list, tags, the
// timeline and adding, re-tagging or deleting a memory are computed here
// over an in-memory copy of that corpus, so a visitor can try them. Every
// other change answers with a read-only notice. Nothing leaves the tab and a
// reload starts over.
(() => {
  'use strict';

  const SCRIPT_URL = new URL(document.currentScript.src);
  const SITE_ROOT = new URL('../', SCRIPT_URL);
  const SITE_PATH = SITE_ROOT.pathname;
  const realFetch = window.fetch.bind(window);
  const READ_ONLY = {
    en: 'This is a read-only demo with synthetic data. Install memtomem to change this: ' +
      'https://github.com/memtomem/memtomem#install',
    ko: '합성 데이터로 동작하는 읽기 전용 데모라 바꿀 수 없습니다. memtomem을 설치해서 써 보세요: ' +
      'https://github.com/memtomem/memtomem/blob/main/README.ko.md',
  };
  const readOnlyText = () =>
    ((document.documentElement.lang || '').toLowerCase().startsWith('ko') ? READ_ONLY.ko : READ_ONLY.en);
  // Recorded timestamps move forward by the time since recording, so "2h ago"
  // still reads "2h ago" on a demo deployed weeks earlier.
  const DATE_KEYS = new Set(['created_at', 'updated_at', 'last_indexed_at', 'last_indexed']);
  // A short wait so loading states show the way they do against a server.
  const LATENCY_MS = 60;

  let state = null;
  const ready = realFetch(new URL('demo/fixtures.json', SITE_ROOT))
    .then((r) => {
      if (!r.ok) throw new Error(`fixtures.json: HTTP ${r.status}`);
      return r.json();
    })
    .then((fx) => { state = buildState(fx); });

  // ── Fixture index ────────────────────────────────────────────────────────

  function normKey(method, path, params) {
    const pairs = [...params.entries()].sort((a, b) =>
      a[0] === b[0] ? (a[1] < b[1] ? -1 : 1) : (a[0] < b[0] ? -1 : 1));
    const qs = new URLSearchParams(pairs).toString();
    return `${method} ${path}${qs ? `?${qs}` : ''}`;
  }

  function shiftDates(value, ms) {
    if (Array.isArray(value)) { value.forEach((v) => shiftDates(v, ms)); return value; }
    if (!value || typeof value !== 'object') return value;
    for (const [k, v] of Object.entries(value)) {
      if (DATE_KEYS.has(k) && typeof v === 'string' && !Number.isNaN(Date.parse(v))) {
        value[k] = new Date(Date.parse(v) + ms).toISOString().replace(/\.\d+Z$/, 'Z');
      } else if (v && typeof v === 'object') {
        shiftDates(v, ms);
      }
    }
    return value;
  }

  function buildState(fx) {
    const shift = Math.max(0, Date.now() - Date.parse(fx.recorded_at)) || 0;
    for (const entry of Object.values(fx.responses)) shiftDates(entry.body, shift);
    const exact = new Map();
    const byPath = new Map();
    for (const [key, entry] of Object.entries(fx.responses)) {
      const [method, rawUrl] = key.split(' ');
      const u = new URL(rawUrl, 'http://demo.invalid');
      exact.set(normKey(method, u.pathname, u.searchParams), entry);
      const pk = `${method} ${u.pathname}`;
      if (!byPath.has(pk)) byPath.set(pk, entry);
    }
    const chunks = new Map();
    for (const [key, entry] of Object.entries(fx.responses)) {
      if (key.startsWith('GET /api/chunks?') && entry.status === 200) {
        for (const c of entry.body.chunks || []) chunks.set(c.id, clone(c));
      }
    }
    const pick = (k) => clone(exact.get(k)?.body);
    const sources = pick('GET /api/sources?limit=10000')?.sources || [];
    const dirs = pick('GET /api/memory-dirs/status')?.dirs || [];
    const searchTemplate = [...exact.entries()]
      .find(([k, e]) => k.startsWith('GET /api/search?') && e.body?.results?.length)?.[1].body;
    return {
      home: fx.home,
      exact,
      byPath,
      chunks,
      sources,
      sourceTemplate: sources[0] || null,
      memoryDir: dirs[0]?.path || `${fx.home}/memories`,
      searchTemplate: searchTemplate ? clone(searchTemplate) : null,
    };
  }

  function clone(v) { return v === undefined ? v : JSON.parse(JSON.stringify(v)); }

  // ── Helpers over the in-memory corpus ───────────────────────────────────

  const allChunks = () => [...state.chunks.values()];

  function tokenize(text) {
    return (String(text).toLowerCase().match(/[\p{L}\p{N}_]+/gu) || []).filter((t) => t.length > 1);
  }

  function nsMatches(chunk, params) {
    const exact = params.get('namespace_exact');
    if (exact) return chunk.namespace === exact;
    const ns = params.get('namespace');
    if (!ns) return true;
    return ns.split(',').map((s) => s.trim()).filter(Boolean).some((p) =>
      p.endsWith('*') ? chunk.namespace.startsWith(p.slice(0, -1)) : chunk.namespace === p);
  }

  function tagMatches(chunk, params) {
    const tf = params.get('tag_filter');
    if (!tf) return true;
    const want = tf.split(',').map((s) => s.trim()).filter(Boolean);
    return want.some((t) => chunk.tags.includes(t));
  }

  // A small BM25 over content, headings, tags and file name. The real server
  // fuses BM25 with dense vectors; with the demo's keyword-only setup the
  // ranking is close to what `mm web` gives for the same corpus.
  function rank(query, pool) {
    const terms = [...new Set(tokenize(query))];
    if (!terms.length) return [];
    const docs = pool.map((c) => {
      const toks = tokenize([
        c.content, (c.heading_hierarchy || []).join(' '), (c.tags || []).join(' '),
        c.source_file.split('/').pop(),
      ].join(' '));
      const tf = new Map();
      for (const t of toks) tf.set(t, (tf.get(t) || 0) + 1);
      return { c, tf, len: toks.length };
    });
    const avg = docs.reduce((s, d) => s + d.len, 0) / Math.max(docs.length, 1);
    const scored = [];
    for (const d of docs) {
      let score = 0;
      for (const t of terms) {
        const df = docs.filter((x) => x.tf.has(t)).length;
        const f = d.tf.get(t) || 0;
        if (!f) continue;
        const idf = Math.log(1 + (docs.length - df + 0.5) / (df + 0.5));
        score += idf * ((f * 2.2) / (f + 1.2 * (0.25 + 0.75 * (d.len / avg))));
      }
      if (score > 0) scored.push({ chunk: d.c, score });
    }
    return scored.sort((a, b) => b.score - a.score);
  }

  function resultRow(chunk, score, i) {
    const content = String(chunk.content);
    return {
      chunk: clone(chunk),
      score,
      rank: i + 1,
      source: 'bm25',
      context: null,
      leading_frontmatter: content.startsWith('---\n'),
    };
  }

  function uuid() {
    if (crypto.randomUUID) return crypto.randomUUID();
    return 'xxxxxxxx-xxxx-4xxx-8xxx-xxxxxxxxxxxx'.replace(/x/g, () =>
      Math.floor(Math.random() * 16).toString(16));
  }

  function nowIso() { return new Date().toISOString().replace(/\.\d+Z$/, 'Z'); }

  function sourcesNow() {
    const byFile = new Map();
    for (const c of allChunks()) {
      if (!byFile.has(c.source_file)) byFile.set(c.source_file, []);
      byFile.get(c.source_file).push(c);
    }
    const out = [];
    const seen = new Set();
    for (const s of state.sources) {
      const rows = byFile.get(s.path);
      if (!rows) continue;
      seen.add(s.path);
      out.push({ ...s, chunk_count: rows.length, namespaces: [...new Set(rows.map((c) => c.namespace))] });
    }
    for (const [path, rows] of byFile) {
      if (seen.has(path)) continue;
      const first = rows[0];
      const text = rows.map((c) => c.content).join('\n\n');
      out.push({
        ...(state.sourceTemplate || {}),
        path,
        memory_dir: state.memoryDir,
        chunk_count: rows.length,
        namespaces: [...new Set(rows.map((c) => c.namespace))],
        last_indexed_at: first.updated_at,
        file_size: new Blob([text]).size,
        avg_tokens: tokenize(text).length,
        min_tokens: tokenize(text).length,
        max_tokens: tokenize(text).length,
        title: (first.heading_hierarchy || [])[0]?.replace(/^#+\s*/, '') || path.split('/').pop(),
        excerpt: text.replace(/\s+/g, ' ').slice(0, 200),
        ai_summary: null,
        ai_summary_language: null,
      });
    }
    return out;
  }

  // ── Routes computed here ────────────────────────────────────────────────

  const routes = [
    ['GET', /^\/api\/search$/, ({ params }) => {
      const q = params.get('q') || '';
      const topK = Math.min(Number(params.get('top_k')) || 10, 500);
      const pool = allChunks().filter((c) => nsMatches(c, params) && tagMatches(c, params));
      const hits = rank(q, pool).slice(0, topK);
      const runId = uuid();
      const base = clone(state.searchTemplate) || {};
      const stats = { ...(base.retrieval_stats || {}) };
      Object.assign(stats, {
        bm25_candidates: hits.length, dense_candidates: 0, fused_total: hits.length,
        final_total: hits.length, query_run_id: runId, cache_hit: false,
      });
      return {
        ...base,
        results: hits.map((h, i) => resultRow(h.chunk, h.score, i)),
        total: hits.length,
        query_run_id: runId,
        retrieval_stats: stats,
      };
    }],
    ['GET', /^\/api\/chunks$/, ({ params }) => {
      const source = params.get('source');
      const limit = Number(params.get('limit')) || 50;
      const rows = allChunks().filter((c) => c.source_file === source)
        .sort((a, b) => a.start_line - b.start_line);
      if (!rows.length) return [403, { detail: 'Path is not an indexed source file.' }];
      return { chunks: clone(rows.slice(0, limit)), total: rows.length };
    }],
    ['GET', /^\/api\/chunks\/([^/]+)$/, ({ m }) => {
      const c = state.chunks.get(m[1]);
      return c ? clone(c) : [404, { detail: 'Chunk not found' }];
    }],
    ['GET', /^\/api\/chunks\/([^/]+)\/frontmatter$/, ({ m }) => {
      const c = state.chunks.get(m[1]);
      return c ? { leading: String(c.content).startsWith('---\n') } : [404, { detail: 'Chunk not found' }];
    }],
    ['GET', /^\/api\/chunks\/([^/]+)\/similar$/, ({ m, params }) => {
      const c = state.chunks.get(m[1]);
      if (!c) return [404, { detail: 'Chunk not found' }];
      const topK = Number(params.get('top_k')) || 5;
      const query = [...(c.tags || []), ...(c.heading_hierarchy || [])].join(' ');
      const hits = rank(query, allChunks().filter((x) => x.id !== c.id)).slice(0, topK);
      return { results: hits.map((h, i) => resultRow(h.chunk, h.score, i)), total: hits.length };
    }],
    ['DELETE', /^\/api\/chunks\/([^/]+)$/, ({ m }) => {
      if (!state.chunks.delete(m[1])) return [404, { detail: 'Chunk not found' }];
      return { deleted: 1, warning: null };
    }],
    ['PATCH', /^\/api\/chunks\/([^/]+)\/tags$/, ({ m, body }) => {
      const c = state.chunks.get(m[1]);
      if (!c) return [404, { detail: 'Chunk not found' }];
      c.tags = [...new Set((body?.tags || []).map((t) => String(t).trim()).filter(Boolean))];
      c.updated_at = nowIso();
      return { id: c.id, tags: [...c.tags] };
    }],
    // The SPA's browser error reports: there is no server log in the demo, so
    // accept and drop them instead of answering with the read-only refusal.
    ['POST', /^\/api\/client-errors$/, () => [202, {}]],
    ['POST', /^\/api\/add$/, ({ body }) => {
      const content = String(body?.content || '').trim();
      if (!content) return [422, { detail: 'content must not be empty' }];
      const ns = (body.namespace || '').trim() || 'default';
      const day = nowIso().slice(0, 10);
      const name = (body.file || '').trim() || (ns === 'default' ? `${day}.md` : `${ns}-${day}.md`);
      const file = name.startsWith('/') ? name : `${state.memoryDir}/${name.replace(/^\.?\/+/, '')}`;
      const title = (body.title || '').trim();
      const tags = (body.tags || []).map((t) => String(t).trim()).filter(Boolean);
      const lines = content.split('\n').length;
      const prev = allChunks().filter((c) => c.source_file === file);
      const start = prev.reduce((n, c) => Math.max(n, c.end_line), 0) + 2;
      const stamp = nowIso();
      const chunk = {
        ...(state.chunks.values().next().value || {}),
        id: uuid(),
        content: title ? `## ${title}\n\n${content}` : content,
        source_file: file,
        chunk_type: 'markdown_section',
        start_line: start,
        end_line: start + lines + (title ? 2 : 0),
        heading_hierarchy: title ? [`## ${title}`] : [],
        tags,
        namespace: ns,
        created_at: stamp,
        updated_at: stamp,
        target_scope: 'user',
        redaction_count: 0,
        retrieval_context: '',
        source_read_only: false,
        warning: null,
      };
      state.chunks.set(chunk.id, chunk);
      return { file, indexed_chunks: 1, warning: null };
    }],
    ['GET', /^\/api\/sources$/, () => {
      const sources = sourcesNow();
      return { sources, total: sources.length };
    }],
    ['GET', /^\/api\/sources\/content$/, ({ params, key }) => {
      const recorded = state.exact.get(key);
      if (recorded) return [recorded.status, clone(recorded.body)];
      const path = params.get('path');
      const rows = allChunks().filter((c) => c.source_file === path);
      if (!rows.length) return [404, { detail: 'Source not found' }];
      const content = rows.map((c) => c.content).join('\n\n') + '\n';
      return { content, path };
    }],
    ['GET', /^\/api\/tags$/, () => {
      const counts = new Map();
      for (const c of allChunks()) for (const t of c.tags || []) counts.set(t, (counts.get(t) || 0) + 1);
      const tags = [...counts].map(([tag, count]) => ({ tag, count }))
        .sort((a, b) => b.count - a.count || (a.tag < b.tag ? -1 : 1));
      return { tags, total: tags.length, offset: 0, limit: 100 };
    }],
    ['GET', /^\/api\/timeline\/activity$/, ({ params }) => {
      const tz = params.get('tz') || 'UTC';
      const days = Number(params.get('days')) || 365;
      let fmt;
      try { fmt = new Intl.DateTimeFormat('en-CA', { timeZone: tz }); } catch { fmt = new Intl.DateTimeFormat('en-CA', { timeZone: 'UTC' }); }
      const cutoff = Date.now() - days * 86400e3;
      const counts = {};
      for (const c of allChunks()) {
        const t = Date.parse(c.created_at);
        if (t < cutoff) continue;
        const d = fmt.format(t);
        counts[d] = (counts[d] || 0) + 1;
      }
      return { counts, total_chunks: state.chunks.size, days, tz };
    }],
    ['GET', /^\/api\/timeline$/, ({ params }) => {
      const days = Number(params.get('days')) || 30;
      const limit = Number(params.get('limit')) || 200;
      const since = params.get('since') ? Date.parse(params.get('since')) : Date.now() - days * 86400e3;
      const until = params.get('until') ? Date.parse(params.get('until')) : Infinity;
      const source = params.get('source');
      const rows = allChunks().filter((c) => {
        const t = Date.parse(c.created_at);
        return t >= since && t < until && (!source || c.source_file === source) && nsMatches(c, params);
      }).sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at));
      return { chunks: clone(rows.slice(0, limit)), total: rows.length, has_more: rows.length > limit };
    }],
  ];

  // Recorded answers whose counts must follow the in-memory corpus.
  function patchCounts(path, body) {
    if (!body || typeof body !== 'object') return body;
    const n = state.chunks.size;
    const files = new Set(allChunks().map((c) => c.source_file)).size;
    if (path === '/api/stats') {
      if ('total_chunks' in body) body.total_chunks = n;
      if ('stored_chunks' in body) body.stored_chunks = n;
      if ('total_sources' in body) body.total_sources = files;
    } else if (path === '/api/namespaces' && Array.isArray(body.namespaces)) {
      const per = new Map();
      for (const c of allChunks()) per.set(c.namespace, (per.get(c.namespace) || 0) + 1);
      for (const ns of body.namespaces) ns.chunk_count = per.get(ns.namespace) || 0;
      for (const [namespace, count] of per) {
        if (!body.namespaces.some((x) => x.namespace === namespace)) {
          body.namespaces.push({ namespace, chunk_count: count, description: '', color: '' });
        }
      }
      body.total = body.namespaces.length;
    } else if (path === '/api/memory-dirs/status' && Array.isArray(body.dirs) && body.dirs[0]) {
      body.dirs[0].chunk_count = n;
      body.dirs[0].file_count = files;
      body.dirs[0].source_file_count = files;
    }
    return body;
  }

  // ── Banner language follows the UI's ────────────────────────────────────

  function syncBannerLang() {
    const ko = (document.documentElement.lang || '').toLowerCase().startsWith('ko');
    document.querySelectorAll('.mm-demo-banner [data-demo-lang]').forEach((el) => {
      el.hidden = (el.dataset.demoLang === 'ko') !== ko;
    });
  }
  new MutationObserver(syncBannerLang)
    .observe(document.documentElement, { attributes: true, attributeFilter: ['lang'] });
  document.addEventListener('DOMContentLoaded', syncBannerLang);

  // ── fetch wrapper ───────────────────────────────────────────────────────

  function json(status, body) {
    return new Response(JSON.stringify(body), {
      status,
      headers: { 'Content-Type': 'application/json' },
    });
  }

  async function readBody(init) {
    const b = init?.body;
    if (typeof b !== 'string') return null;
    try { return JSON.parse(b); } catch { return null; }
  }

  async function handleApi(method, url, init) {
    await ready;
    await new Promise((r) => setTimeout(r, LATENCY_MS));
    const path = url.pathname.startsWith(SITE_PATH) && SITE_PATH !== '/'
      ? '/' + url.pathname.slice(SITE_PATH.length) : url.pathname;
    const key = normKey(method, path, url.searchParams);
    for (const [m, re, fn] of routes) {
      if (m !== method) continue;
      const match = path.match(re);
      if (!match) continue;
      const out = fn({ m: match, params: url.searchParams, body: await readBody(init), key });
      return Array.isArray(out) ? json(out[0], out[1]) : json(200, out);
    }
    if (method === 'GET' || method === 'HEAD') {
      const hit = state.exact.get(key) || state.byPath.get(`GET ${path}`);
      if (hit) return json(hit.status, patchCounts(path, clone(hit.body)));
      console.info('[mm demo] no recorded answer for', key);
      return json(404, { detail: 'This view is not part of the demo.' });
    }
    return json(403, { detail: readOnlyText() });
  }

  window.fetch = function demoFetch(input, init = {}) {
    const req = input instanceof Request ? input : null;
    const url = new URL(req ? req.url : String(input), location.href);
    const method = String(init.method || req?.method || 'GET').toUpperCase();
    if (url.origin === location.origin) {
      const rel = url.pathname.startsWith(SITE_PATH) ? url.pathname.slice(SITE_PATH.length - 1) : url.pathname;
      if (rel.startsWith('/api/') || url.pathname.startsWith('/api/')) {
        if (init.signal?.aborted) return Promise.reject(init.signal.reason);
        return handleApi(method, url, init);
      }
      if (!url.pathname.startsWith(SITE_PATH)) {
        const moved = new URL(url.pathname.slice(1) + url.search, SITE_ROOT);
        return realFetch(moved.href, init);
      }
    }
    return realFetch(input, init);
  };
})();

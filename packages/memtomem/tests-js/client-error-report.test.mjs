/* Browser error reports: the SPA posts uncaught errors, unhandled rejections
 * and ``/api`` 5xx answers to its own server's ``/api/client-errors``, which
 * writes them to the local log.
 *
 * Pinned here: what a report carries (and that query strings never leave the
 * page), that it goes only to the same-origin endpoint with the CSRF token,
 * the once-per-error and per-page caps, that ordinary 4xx answers and
 * cancelled requests are not reported, and that a failing report neither
 * throws nor reports itself.
 */

import { afterEach, describe, expect, it } from 'vitest';
import { bootApp } from './setup/jsdom-app.mjs';

const ENDPOINT = '/api/client-errors';

function answer(status, body, headers = {}) {
  const h = new Map(Object.entries(headers).map(([k, v]) => [k.toLowerCase(), v]));
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: '',
    headers: { get: (k) => h.get(String(k).toLowerCase()) ?? null },
    json: async () => body,
    clone() { return answer(status, body, headers); },
  };
}

// Route ``/api/session`` (the CSRF token), the probe and the report endpoint;
// everything else goes to the harness stub. Returns the captured reports.
function install(window, { probe = () => answer(200, {}), reportFails = false } = {}) {
  const harness = window.fetch;
  const reports = [];
  window.fetch = async (url, opts = {}) => {
    const u = typeof url === 'string' ? url : url?.url;
    if (u === '/api/session') return answer(200, { csrf: 'tok-123' });
    if (u === ENDPOINT) {
      reports.push({ body: JSON.parse(opts.body), headers: opts.headers, opts });
      if (reportFails) throw new TypeError('Failed to fetch');
      return answer(204, null);
    }
    if (u && u.startsWith('/api/probe')) return probe(u);
    return harness(url, opts);
  };
  return reports;
}

const settle = () => new Promise((r) => setTimeout(r, 20));

let dom;
afterEach(() => { dom?.window.close(); dom = undefined; });

async function boot() {
  dom = await bootApp({ seedStorage: { 'm2m-lang': 'en' } });
  return dom.window;
}

describe('api() 5xx reports', () => {
  it('reports the path without its query, the status and the server request ID', async () => {
    const window = await boot();
    const reports = install(window, {
      probe: () => answer(500, { detail: 'Internal server error', request_id: 'abcdef0123456789' }),
    });

    await window.api('GET', '/api/probe?q=my+private+search').catch(() => {});
    await settle();

    expect(reports).toHaveLength(1);
    const { body, headers, opts } = reports[0];
    expect(body).toMatchObject({
      kind: 'api',
      message: 'Internal server error',
      api_path: '/api/probe',
      status: 500,
      request_id: 'abcdef0123456789',
    });
    expect(JSON.stringify(body)).not.toContain('private');
    expect(opts.method).toBe('POST');
    expect(headers['X-Memtomem-CSRF']).toBe('tok-123');
  });

  it('falls back to the X-Request-ID header when the body has no ID', async () => {
    const window = await boot();
    const reports = install(window, {
      probe: () => answer(502, null, { 'X-Request-ID': 'hdr-id-0123456' }),
    });

    await window.api('GET', '/api/probe').catch(() => {});
    await settle();

    expect(reports[0].body.request_id).toBe('hdr-id-0123456');
    expect(reports[0].body.status).toBe(502);
  });

  it('does not report a 4xx answer', async () => {
    const window = await boot();
    const reports = install(window, { probe: () => answer(404, { detail: 'Not found' }) });

    await window.api('GET', '/api/probe').catch(() => {});
    await settle();

    expect(reports).toHaveLength(0);
  });

  it('sends the same failure once, and caps the page at ten reports', async () => {
    const window = await boot();
    const reports = install(window, { probe: () => answer(500, { detail: 'x' }) });

    await window.api('GET', '/api/probe-a').catch(() => {});
    await window.api('GET', '/api/probe-a?again=1').catch(() => {});
    await settle();
    expect(reports).toHaveLength(1);

    for (let i = 0; i < 20; i += 1) {
      await window.api('GET', `/api/probe-${i}`).catch(() => {});
    }
    await settle();
    expect(reports).toHaveLength(10);
  });

  it('swallows a failed report without throwing or reporting it', async () => {
    const window = await boot();
    const reports = install(window, {
      probe: () => answer(500, { detail: 'x' }),
      reportFails: true,
    });
    const unhandled = [];
    window.addEventListener('unhandledrejection', (ev) => unhandled.push(ev.reason));

    const err = await window.api('GET', '/api/probe').catch((e) => e);
    await settle();

    expect(err.status).toBe(500);
    expect(reports).toHaveLength(1);
    expect(unhandled).toHaveLength(0);
  });
});

describe('window error events', () => {
  it('reports an uncaught error with its location and stack, query cut', async () => {
    const window = await boot();
    const reports = install(window);

    const error = new window.Error('kaput');
    window.dispatchEvent(new window.ErrorEvent('error', {
      message: 'Uncaught Error: kaput',
      filename: 'http://localhost/app.js?v=247',
      lineno: 12,
      colno: 5,
      error,
    }));
    await settle();

    expect(reports).toHaveLength(1);
    expect(reports[0].body).toMatchObject({
      kind: 'error',
      message: 'Uncaught Error: kaput',
      source: 'http://localhost/app.js',
      line: 12,
      column: 5,
    });
    expect(reports[0].body.stack).toContain('kaput');
  });

  it('reports an unhandled rejection but not a cancelled request', async () => {
    const window = await boot();
    const reports = install(window);

    const fire = (reason) => {
      const ev = new window.Event('unhandledrejection');
      ev.reason = reason;
      window.dispatchEvent(ev);
    };
    const abort = new window.Error('aborted');
    abort.name = 'AbortError';
    fire(abort);
    const boom = new window.TypeError('x is undefined');
    fire(boom);
    await settle();

    expect(reports).toHaveLength(1);
    expect(reports[0].body).toMatchObject({
      kind: 'unhandledrejection',
      message: 'TypeError: x is undefined',
    });
  });
});

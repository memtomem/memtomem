/* #3803: ``api()`` builds its thrown error from whatever a non-2xx answer
 * carries, and that body is not always the FastAPI shape the routes send.
 * A proxy, an error page or a future route can answer with JSON ``null``,
 * a non-JSON body, an empty reason phrase (HTTP/2 has none), or a Gate B
 * envelope whose ``message`` is not a string.
 *
 * Whatever the body, the error that leaves ``api()`` keeps the HTTP status and
 * a message a toast can show: never a property-access TypeError, an empty
 * string, ``[object Object]``, or a raw i18n key.
 *
 * Errors are built in the JSDOM realm, so assertions read ``.name`` rather
 * than comparing against Node's ``Error`` class.
 */

import { afterEach, describe, expect, it } from 'vitest';
import { bootApp } from './setup/jsdom-app.mjs';

const PROBE = '/api/probe-3803';

// The fields ``csrfFetch`` and ``api()`` read from a response, and nothing
// else: a hand-built object so the reason phrase and the body are exactly what
// the case says. ``body`` is the parsed JSON, or ``NOT_JSON`` for a body
// ``Response.json()`` rejects (an HTML error page, empty bytes).
const NOT_JSON = Symbol('not-json');
function answer(status, statusText, body) {
  return {
    ok: false,
    status,
    statusText,
    json: async () => {
      if (body === NOT_JSON) throw new SyntaxError('Unexpected end of JSON input');
      return body;
    },
    clone() { return answer(status, statusText, body); },
  };
}

// Route only the probe URL; locale fetches keep going to the harness stub so
// I18N loads (or stays gated) exactly as the boot arranged.
function routeProbe(window, res) {
  const harness = window.fetch;
  window.fetch = async (url, opts) => {
    const u = typeof url === 'string' ? url : url?.url;
    if (u === PROBE) return res;
    return harness(url, opts);
  };
}

async function failureOf(window, res) {
  routeProbe(window, res);
  return window.api('GET', PROBE).then(
    () => { throw new Error('api() resolved on a non-ok answer'); },
    (e) => e,
  );
}

let dom;
afterEach(() => { dom?.window.close(); dom = undefined; });

async function bootEnglish(opts = {}) {
  dom = await bootApp({ seedStorage: { 'm2m-lang': 'en' }, ...opts });
  return dom.window;
}

describe('api() with a loaded locale', () => {
  async function boot() {
    const window = await bootEnglish();
    await window.I18N.init();
    return window;
  }

  it('keeps the status when the body is JSON null', async () => {
    const window = await boot();
    const err = await failureOf(window, answer(502, 'Bad Gateway', null));
    expect(err.name).toBe('Error');
    expect(err.status).toBe(502);
    expect(err.message).toBe('Bad Gateway');
  });

  it('names the status when the body is not JSON and the reason phrase is empty', async () => {
    const window = await boot();
    const err = await failureOf(window, answer(500, '', NOT_JSON));
    expect(err.status).toBe(500);
    expect(err.message).toBe('Request failed (HTTP 500)');
  });

  it('falls back to the reason phrase when detail is an empty string', async () => {
    const window = await boot();
    const err = await failureOf(window, answer(400, 'Bad Request', { detail: '' }));
    expect(err.status).toBe(400);
    expect(err.message).toBe('Bad Request');
  });

  it.each([
    ['an array', ['x']],
    ['a number', 7],
    ['a string', 'oops'],
  ])('falls back to the reason phrase when the body is %s', async (_label, body) => {
    const window = await boot();
    const err = await failureOf(window, answer(503, 'Service Unavailable', body));
    expect(err.status).toBe(503);
    expect(err.message).toBe('Service Unavailable');
  });

  it('skips a blank nested message for the nested detail sentinel', async () => {
    const window = await boot();
    const err = await failureOf(
      window,
      answer(409, 'Conflict', { detail: { message: ' ', detail: 'edit_base_mismatch' } }),
    );
    expect(err.status).toBe(409);
    expect(err.message).toBe('edit_base_mismatch');
  });

  it('gives a Gate B refusal with a non-string message its code, and the status', async () => {
    const window = await boot();
    const err = await failureOf(window, answer(403, 'Forbidden', {
      detail: { detail: 'blocked_project_shared', surface: 'web', message: { x: 1 } },
    }));
    expect(err.name).toBe('ProjectTierBlockedError');
    expect(err.message).toBe('blocked_project_shared');
    expect(err.status).toBe(403);
  });

  it('keeps the status on a redaction refusal', async () => {
    const window = await boot();
    const err = await failureOf(window, answer(403, 'Forbidden', {
      detail: { detail: 'redaction_blocked', hits: 2, surface: 'web', scope: 'user' },
    }));
    expect(err.name).toBe('RedactionBlockedError');
    expect(err.status).toBe(403);
    expect(err.hits).toBe(2);
  });

  // A non-empty string keeps its place in the precedence, unchanged by #3803:
  // a flat detail, the nested ``detail.detail`` the chunk route's 409 sends,
  // and a nested ``message``.
  it.each([
    [{ detail: 'edit_base_mismatch' }, 409, 'edit_base_mismatch'],
    [{ detail: { detail: 'edit_base_mismatch' } }, 409, 'edit_base_mismatch'],
    [{ detail: { message: 'Chunk is read-only' } }, 400, 'Chunk is read-only'],
  ])('passes a string detail through: %j', async (body, status, message) => {
    const window = await boot();
    const err = await failureOf(window, answer(status, 'Reason', body));
    expect(err.status).toBe(status);
    expect(err.message).toBe(message);
  });

  it('keeps a Gate B string message', async () => {
    const window = await boot();
    const err = await failureOf(window, answer(403, 'Forbidden', {
      detail: { detail: 'blocked_project_shared', message: 'Shared tier needs confirmation' },
    }));
    expect(err.name).toBe('ProjectTierBlockedError');
    expect(err.message).toBe('Shared tier needs confirmation');
  });
});

describe('api() before a locale is available', () => {
  it('names the status, not the raw key, while the locale fetch is pending', async () => {
    // Never released: settings-config.js calls api() at module load, before
    // I18N.init() has a translation map to read.
    const window = await bootEnglish({ localeGate: new Promise(() => {}) });
    const err = await failureOf(window, answer(500, '', NOT_JSON));
    expect(err.status).toBe(500);
    expect(err.message).toBe('HTTP 500');
  });

  it('names the status when app.js runs without i18n.js', async () => {
    const window = await bootEnglish({ scripts: ['app.js'] });
    const err = await failureOf(window, answer(500, '', NOT_JSON));
    expect(err.name).toBe('Error');
    expect(err.status).toBe(500);
    expect(err.message).toBe('HTTP 500');
  });
});

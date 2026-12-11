/* JSDOM bootstrap for memtomem static modules.
 *
 * The static modules ship verbatim — no build step — so tests load the
 * production ``index.html`` into JSDOM, strip its ``<script>`` tags so
 * nothing auto-executes, and then inject the requested modules in a
 * controlled order. ``runScripts: 'dangerously'`` is required for
 * dynamically appended ``<script>`` elements to actually execute inside
 * the JSDOM window.
 *
 * The locale fetch goes to ``/locales/{lang}.json``; we serve those from
 * disk so ``I18N`` boots with real translation maps and ``t()`` returns
 * something other than the raw key fallback.
 */

import { JSDOM } from 'jsdom';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
export const STATIC_DIR = path.resolve(HERE, '../../src/memtomem/web/static');

function readStatic(rel) {
  return fs.readFileSync(path.join(STATIC_DIR, rel), 'utf-8');
}

// #1517: context-gateway.js was split into ordered classic-script fragments.
// Tests keep passing the sentinel 'context-gateway.js' in their ``scripts``
// arrays to mean "the whole gateway module"; ``bootApp`` expands it to these
// real files in index.html load order. Order MUST match the <script> tags in
// index.html and CTX_GATEWAY_JS_FILES in tests/helpers.py.
export const CTX_GATEWAY_SCRIPTS = [
  'context-gateway-core.js',
  'context-gateway-controls.js',
  'context-gateway-overview.js',
  'context-gateway-list.js',
  'context-gateway-conflict.js',
  'context-gateway-detail.js',
  'context-gateway-actions.js',
  'context-gateway-pull.js',
  'context-gateway-global.js',
];

// Concatenate the fragments in load order for the rare suite that greps the
// gateway source as one blob (vs. booting it).
export function readGatewayText() {
  return CTX_GATEWAY_SCRIPTS.map(readStatic).join('\n');
}

function jsonResponse(body, ok = true, status = 200) {
  // ``i18n.js`` only reads ``resp.ok`` and ``resp.json()``, so a plain
  // duck-typed object is enough — ``window.Response`` isn't exposed by
  // JSDOM and Node's global ``Response`` doesn't always reach the realm.
  return {
    ok,
    status,
    json: async () => JSON.parse(body),
    text: async () => body,
  };
}

function makeFetchStub(apiResponses = {}, localeGate = null) {
  return async function fetchStub(input) {
    const url = typeof input === 'string' ? input : input?.url;
    if (url && url.startsWith('/locales/')) {
      // Optional gate: a test can hold every locale fetch open to reproduce the
      // pre-I18N.init() window (e.g. the first-run wizard rendering before the
      // locale cache loads). Installed before scripts run, so it covers the
      // module-load init fetch that no post-bootApp override could intercept.
      if (localeGate) await localeGate;
      const lang = url.replace('/locales/', '').replace('.json', '').split('?')[0];
      const file = path.join(STATIC_DIR, 'locales', `${lang}.json`);
      if (fs.existsSync(file)) {
        return jsonResponse(fs.readFileSync(file, 'utf-8'));
      }
      return jsonResponse('{}', false, 404);
    }
    // Test-supplied API payloads, keyed by pathname (query string ignored)
    // so a test can seed e.g. ``/api/embedding-status`` before app.js's
    // module-load fetch fires. Falls through to the empty-200 default.
    if (url) {
      const pathname = url.split('?')[0];
      if (Object.prototype.hasOwnProperty.call(apiResponses, pathname)) {
        return jsonResponse(JSON.stringify(apiResponses[pathname]));
      }
    }
    // Any other URL — return an empty 200 so app.js init paths that
    // happen to be triggered (e.g. a langchange listener that calls
    // ``loadStats``) don't blow up the test on an unrelated network
    // boundary. Tests should not depend on real network.
    return jsonResponse('{}');
  };
}

function shimBrowserAPIs(window) {
  // ``initTheme`` in ``app.js`` queries ``matchMedia('(prefers-color-scheme:
  // light)')`` at top-level. JSDOM doesn't ship ``matchMedia``; missing it
  // raises a TypeError mid-script which leaves later ``const`` bindings
  // (``_SOURCES_VENDORS`` etc.) in the temporal dead zone, breaking every
  // function that references them.
  if (!window.matchMedia) {
    window.matchMedia = (query) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    });
  }
}

/**
 * Boot a JSDOM with the production HTML and the requested static modules.
 *
 * @param {object} opts
 * @param {string[]} [opts.scripts] — module filenames under ``static/``
 *   to inject, in order. Defaults to ``['i18n.js', 'app.js']``.
 * @param {object} [opts.state] — properties merged into ``window.STATE``
 *   after scripts load (e.g. ``{ memoryDirs: [...] }``).
 * @param {object} [opts.apiResponses] — map of pathname → JSON payload the
 *   fetch stub returns for matching requests (query string ignored), e.g.
 *   ``{ '/api/embedding-status': { has_mismatch: true, ... } }``. Lets a
 *   test seed an endpoint before app.js's module-load fetches fire.
 * @param {Promise} [opts.localeGate] — when set, every ``/locales/*`` fetch
 *   awaits this promise before resolving, letting a test hold the pre-init
 *   window open (e.g. asserting first-run wizard chrome before the locale loads).
 * @returns {Promise<JSDOM>}
 */
export async function bootApp({
  scripts = ['i18n.js', 'icons.js', 'app.js'],
  state = {},
  apiResponses = {},
  firstRun = false,
  storageBlock = [],
  seedStorage = {},
  localeGate = null,
} = {}) {
  let html = readStatic('index.html');
  // Strip every <script ...>...</script> element so JSDOM's loader
  // doesn't try to fetch ``/vendor/*.js`` etc. We re-inject only the
  // modules under test below.
  html = html.replace(/<script\b[^>]*>[\s\S]*?<\/script>/g, '');

  const dom = new JSDOM(html, {
    runScripts: 'dangerously',
    url: 'http://localhost/',
    pretendToBeVisual: true,
  });
  const { window } = dom;
  // jsdom 31 returns from the constructor with DOMContentLoaded not yet fired
  // (readyState is already "interactive") and dispatches it from a later task;
  // under jsdom 30 the document was complete one microtask after bootApp()
  // returned. app.js runs I18N.init() and the rest of boot from its
  // DOMContentLoaded handler, so without this wait a test asserting right after
  // bootApp() sees raw i18n keys. Listen now, before app.js registers its
  // handler, and await it before returning.
  const domContentLoaded = window.document.readyState === 'complete'
    ? Promise.resolve()
    : new Promise((resolve) => {
      window.document.addEventListener('DOMContentLoaded', resolve, { once: true });
    });

  shimBrowserAPIs(window);
  window.fetch = makeFetchStub(apiResponses, localeGate);

  // Default tests to a returning install so boot lands on the historical Search
  // default. S2.1 routes a *genuine* first run (empty localStorage) to Home,
  // which triggers a dashboard load that would clobber test-seeded STATE. Tests
  // exercising the first-run landing opt in with ``bootApp({ firstRun: true })``.
  if (!firstRun) {
    try { window.localStorage.setItem('m2m-app-initialized', '1'); } catch {}
  }

  // Test-controlled localStorage seeds, applied before scripts load so a
  // module-load read sees them (e.g. the S2.2 ``m2m-app-simple`` flag, which is
  // read once at app.js parse time). After the returning-install sentinel so a
  // test can still override it.
  for (const [k, v] of Object.entries(seedStorage)) {
    try { window.localStorage.setItem(k, v); } catch {}
  }

  // Simulate a locked-down storage (some private modes throw on access). Applied
  // after the seed and before scripts load so a module-load read that isn't
  // guarded would abort app.js — the boot must survive it. e.g. ['getItem'].
  for (const method of storageBlock) {
    window.Storage.prototype[method] = () => { throw new Error(`localStorage.${method} blocked`); };
  }

  // Expand the 'context-gateway.js' sentinel to its real fragments (#1517) so
  // the ~65 existing scripts:[...] arrays need no per-suite edits. Each
  // fragment is injected as its own <script>, exactly like production.
  const expanded = scripts.flatMap((f) =>
    f === 'context-gateway.js' ? CTX_GATEWAY_SCRIPTS : [f],
  );
  for (const filename of expanded) {
    const code = readStatic(filename);
    const el = window.document.createElement('script');
    el.textContent = code;
    window.document.body.appendChild(el);
  }

  // Top-level ``const`` / ``let`` declarations don't populate the
  // global object in browser script semantics — they live in the
  // "global lexical environment" — so ``window.STATE`` and
  // ``window.I18N`` are ``undefined`` from outside even though the
  // identifiers exist inside the realm. The bootstrap script below
  // runs in the same realm as the loaded modules, can read the
  // lexical bindings, and lifts the ones tests typically need onto
  // ``window``. Function declarations (``_renderMemorySourceTree``
  // etc.) already populate ``window`` so they don't need re-exposing.
  //
  // We also stub a few sibling-module identifiers that ``app.js`` calls
  // from its ``DOMContentLoaded`` handler (``_initTabHelp`` from
  // settings-harness.js, ``_indexingHydrateFromServer``,
  // ``_modelReadinessHydrate``). The stubs sit on ``window`` so the
  // ``var/function``-resolution lookup the handler does at fire-time
  // finds them. JSDOM defers DOMContentLoaded to a later microtask, so
  // setting the stubs synchronously here lands before the handler runs.
  //
  // Extend the stub list below when adding a new top-level call to the
  // DCL handler in ``app.js`` — otherwise tests fail loudly with
  // ``X is not a function`` mid-init rather than the actual assertion.
  const expose = window.document.createElement('script');
  expose.textContent = `
    try { window.STATE = STATE; } catch (e) {}
    try { window.I18N = I18N; } catch (e) {}
    try { window.t = t; } catch (e) {}
    for (const name of [
      '_initTabHelp',
      '_indexingHydrateFromServer',
      '_modelReadinessHydrate',
      'loadPrivacyPatterns',
      'initUiMode',
      'renderRecentChips',
    ]) {
      if (typeof window[name] === 'undefined') {
        window[name] = (name === 'initUiMode')
          ? (async () => {})
          : (() => {});
      }
    }
  `;
  window.document.body.appendChild(expose);

  if (window.STATE && state && typeof state === 'object') {
    Object.assign(window.STATE, state);
  }

  await domContentLoaded;
  return dom;
}

/* GHSA-2522-j4wr-cx3x: a rendered note stays inside its own root.
 *
 * The detail view and the related-chunks preview render a note's Markdown into
 * the UI's own document. A note is written by whoever can put a file in a
 * memory directory, so its markup must not reach the UI around it: the
 * document-wide ``data-action`` dispatcher (scratch delete and promote,
 * search-run judgments), a UI control activated by id (``label for``,
 * ``popovertarget``, ``commandfor``), a duplicated UI id, a page-wide
 * ``<style>``, a ``<form>``, or a UI class.
 *
 * Each case runs through the three render paths: the detail view, the related
 * preview, and the preview's re-render after the server rejects a frontmatter
 * candidate. ``settings-harness.js`` is loaded so ``scratch-delete`` really
 * reaches ``DELETE /api/scratch/<key>``; the positive control proves the spy
 * sees that request when a UI-built element sends it.
 */

import fs from 'node:fs';
import path from 'node:path';
import { describe, it, expect } from 'vitest';
import { bootApp, STATIC_DIR } from './setup/jsdom-app.mjs';

const A = 'a1b2c3d4-0000-4000-8000-00000000000a';

const PAYLOAD = [
  'Body qmarkxss.',
  '',
  '<span data-action="scratch-delete" data-key="victimkey" id="related-go-btn"'
    + ' class="modal-overlay" aria-label="x">Click to read more</span>',
  '',
  '<label for="host-target">Label</label> <i>it</i>'
    + ' <a href="#x" popovertarget="host-target" commandfor="host-target" command="show-modal"'
    + ' name="getElementById">Invoke</a>',
  '',
  '<form><input type="submit" form="host-form" value="go"><button>btn</button></form>',
  '',
  '<style>#host-target { display: none; }</style>',
  '',
  '<b onclick="window.pwned=1">Bold</b>',
].join('\n');

const FORBIDDEN_ATTRS = [
  'id', 'name', 'class', 'for', 'form', 'popovertarget', 'commandfor', 'command',
  'data-action', 'data-key', 'aria-label', 'onclick',
];

function result(id, content, { source = '/m/note.md', start = 1 } = {}) {
  return {
    chunk: {
      id, content, source_file: source, chunk_type: 'markdown_section',
      start_line: start, end_line: start + 6, heading_hierarchy: [], tags: [],
      namespace: 'default',
    },
    score: 0.5, rank: 1, source: 'bm25',
  };
}

const ok = (body) => ({ ok: true, status: 200, json: async () => body });

// The frontmatter answer waits on ``fmGate`` (when set) and is always negative.
async function boot({ fmGate = null } = {}) {
  const dom = await bootApp({
    scripts: [
      'vendor/purify.min.js', 'vendor/marked.umd.js',
      'i18n.js', 'app.js', 'settings-namespaces.js', 'settings-harness.js',
    ],
  });
  const { window } = dom;
  window.showToast = () => {};
  window.HTMLElement.prototype.scrollIntoView = () => {};
  const requests = [];
  const upstream = window.fetch;
  window.fetch = async (input, opts) => {
    const url = typeof input === 'string' ? input : input?.url || '';
    requests.push(`${(opts?.method || 'GET').toUpperCase()} ${url.split('?')[0]}`);
    if (/\/api\/chunks\/[^/?]+\/frontmatter$/.test(url)) {
      if (fmGate) await fmGate;
      return ok({ leading: false });
    }
    return upstream(input, opts);
  };
  // A UI control outside every note root, addressed by the payload's id refs.
  const target = window.document.createElement('button');
  target.id = 'host-target';
  let targetClicks = 0;
  target.addEventListener('click', () => { targetClicks += 1; });
  window.document.body.appendChild(target);
  await window.I18N.init();
  return { window, requests, targetClicks: () => targetClicks };
}

// ``api`` awaits the CSRF token before ``fetch``; drain timers and microtasks.
const settle = async (window) => {
  for (let i = 0; i < 20; i++) await new Promise((r) => window.setTimeout(r, 0));
};

const scratchDeletes = (requests) => requests.filter((r) => r.startsWith('DELETE /api/scratch/'));

// Each render path returns the root element the note was rendered into.
const PATHS = {
  async detail(window) {
    window.showDetail(result(A, PAYLOAD, { start: 9 }));
    await settle(window);
    return window.document.getElementById('d-code-view');
  },
  async preview(window) {
    window._showRelatedPreview(result(A, PAYLOAD, { start: 9 }), null);
    await settle(window);
    return window.document.querySelector('#related-preview .related-preview-content');
  },
  // A first chunk opening with ``---`` waits as a box; the held negative answer
  // then re-renders the same root through ``_settleRelatedFrontmatter``.
  async rerender(window, requests, release) {
    const content = `---\nStatus: draft\n---\n${PAYLOAD}`;
    window._showRelatedPreview(result(A, content), null);
    const root = window.document.querySelector('#related-preview .related-preview-content');
    await settle(window);
    expect(requests).toContain(`GET /api/chunks/${A}/frontmatter`);
    expect(root.querySelector('pre.md-frontmatter')).not.toBe(null);
    release();
    await settle(window);
    // The re-render happened in this root: the box is gone, the payload is Markdown.
    expect(window.document.querySelector('#related-preview .related-preview-content')).toBe(root);
    expect(root.querySelector('pre.md-frontmatter')).toBe(null);
    expect(root.textContent).toContain('Body qmarkxss.');
    return root;
  },
};

// Boots with the frontmatter answer held, so ``rerender`` sees both states.
async function bootFor(name) {
  let release;
  const fmGate = name === 'rerender' ? new Promise((r) => { release = r; }) : null;
  const booted = await boot({ fmGate });
  const render = () => PATHS[name](booted.window, booted.requests, release);
  return { ...booted, render };
}

describe.each(Object.keys(PATHS))('a rendered note stays inside its root (%s)', (name) => {
  it('keeps only reading markup', async () => {
    const { window, render } = await bootFor(name);
    const root = await render();

    expect(root.hasAttribute('data-note-content')).toBe(true);
    for (const el of root.querySelectorAll('*')) {
      if (el.matches('pre.md-frontmatter')) continue;
      for (const attr of FORBIDDEN_ATTRS) {
        expect(el.hasAttribute(attr), `${el.tagName} ${attr}`).toBe(false);
      }
    }
    expect(root.querySelector('style, form, button, label')).toBe(null);
    expect(root.querySelector('b')?.textContent).toBe('Bold');
    expect(root.querySelector('i')?.textContent).toBe('it');
    // The payload's submit input survives its dropped <form>, with no owner.
    const inputs = [...root.querySelectorAll('input')];
    expect(inputs.length).toBe(1);
    expect(inputs[0].form).toBe(null);
    // ``form`` and ``value`` are outside the allowlist; only ``type`` is left.
    expect(inputs[0].getAttributeNames()).toEqual(['type']);
    expect(window.document.getElementById('host-target').tagName).toBe('BUTTON');
    expect(window.getComputedStyle(window.document.getElementById('host-target')).display)
      .not.toBe('none');
  });

  it('dispatches no action and activates no UI control on a click', async () => {
    const { window, requests, targetClicks, render } = await bootFor(name);
    const root = await render();

    // The span that carried the action survives as text, and is the one clicked.
    const lure = [...root.querySelectorAll('span')]
      .find((s) => s.textContent === 'Click to read more');
    expect(lure).toBeDefined();
    lure.click();
    const invoker = [...root.querySelectorAll('a')].find((a) => a.textContent === 'Invoke');
    expect(invoker).toBeDefined();
    invoker.click();
    // The sanitizer drops <label>; if one got through, its ``for`` would click
    // ``#host-target``, which the dispatcher guard does not see.
    for (const label of root.querySelectorAll('label')) label.click();
    await settle(window);

    expect(scratchDeletes(requests)).toEqual([]);
    // Covers a forwarded <label> click. ``popovertarget`` / ``commandfor``
    // change the target's state without a click; the structural test asserts
    // those attributes are gone.
    expect(targetClicks()).toBe(0);
  });
});

describe('the data-action dispatcher ignores clicks from inside a note', () => {
  it('positive control: a UI-built action element outside a note sends the request', async () => {
    const { window, requests } = await boot();
    const el = window.document.createElement('span');
    el.dataset.action = 'scratch-delete';
    el.dataset.key = 'uikey';
    window.document.body.appendChild(el);

    el.click();
    await settle(window);

    expect(scratchDeletes(requests)).toEqual(['DELETE /api/scratch/uikey']);
  });

  it('drops an action element that reached the note root without the sanitizer', async () => {
    const { window, requests } = await boot();
    const root = await PATHS.detail(window);
    // Bypass the sanitizer: as if a future render path skipped it.
    root.insertAdjacentHTML('beforeend',
      '<span data-action="scratch-delete" data-key="victimkey">x</span>');

    root.querySelector('[data-action]').click();
    await settle(window);

    expect(scratchDeletes(requests)).toEqual([]);
  });

  it('drops a click inside a note that an action element contains', async () => {
    const { window, requests } = await boot();
    const outer = window.document.createElement('div');
    outer.dataset.action = 'scratch-delete';
    outer.dataset.key = 'uikey';
    const note = window.document.createElement('div');
    note.setAttribute('data-note-content', '');
    note.innerHTML = '<p>inside</p>';
    outer.appendChild(note);
    window.document.body.appendChild(outer);

    note.querySelector('p').click();
    await settle(window);

    expect(scratchDeletes(requests)).toEqual([]);
  });
});

describe('ordinary Markdown still renders', () => {
  const MD = [
    '# Title', '', '3. three', '4. four', '', '| a | b |', '|:--|--:|', '| 1 | 2 |', '',
    '- [x] done', '- [ ] todo', '', '[link](https://example.com "t") ![alt](/i.png)', '',
    '> quote', '', '```python', 'x = 1', '```', '', '**strong** _em_ ~~del~~ `code`',
  ].join('\n');

  it('keeps the structure marked emits, apart from the dropped class', async () => {
    const { window } = await boot();
    window.showDetail(result(A, MD, { start: 9 }));
    await settle(window);
    const root = window.document.getElementById('d-code-view');

    expect(root.querySelector('h1')?.textContent).toBe('Title');
    expect(root.querySelector('ol')?.getAttribute('start')).toBe('3');
    expect(root.querySelector('th')?.getAttribute('align')).toBe('left');
    expect(root.querySelectorAll('td')[1]?.getAttribute('align')).toBe('right');
    const boxes = [...root.querySelectorAll('input')];
    expect(boxes.map((b) => [b.type, b.checked, b.disabled]))
      .toEqual([['checkbox', true, true], ['checkbox', false, true]]);
    const a = root.querySelector('a');
    expect([a?.getAttribute('href'), a?.getAttribute('title')])
      .toEqual(['https://example.com', 't']);
    expect([root.querySelector('img')?.getAttribute('src'),
      root.querySelector('img')?.getAttribute('alt')]).toEqual(['/i.png', 'alt']);
    expect(root.querySelector('blockquote')?.textContent.trim()).toBe('quote');
    expect(root.querySelector('pre code')?.textContent).toBe('x = 1\n');
    expect(root.querySelector('pre code')?.hasAttribute('class')).toBe(false);
    expect(['strong', 'em', 'del', 'p > code'].map((s) => root.querySelector(s)?.textContent))
      .toEqual(['strong', 'em', 'del', 'code']);
  });

  it('keeps the class of the frontmatter box the UI builds', async () => {
    const { window } = await boot();
    window.showToast = () => {};
    const html = window._markdownHtml('---\na: 1\n---\nBody.', '---\na: 1\n---\n');
    const host = window.document.createElement('div');
    host.innerHTML = html;
    expect(host.querySelector('pre.md-frontmatter code')?.textContent).toBe('---\na: 1\n---');
    expect(host.querySelector('p')?.textContent).toBe('Body.');
  });

  it('cannot forge the frontmatter box from note content', async () => {
    const { window } = await boot();
    const host = window.document.createElement('div');
    host.innerHTML = window._markdownHtml('<pre class="md-frontmatter">fake</pre>', null);
    expect(host.querySelector('pre.md-frontmatter')).toBe(null);
  });
});

describe('render roots', () => {
  it('neither note root has a form ancestor, so note inputs have no owner', async () => {
    const { window } = await boot();
    for (const name of ['detail', 'preview']) {
      const root = await PATHS[name](window);
      expect(root.closest('form'), name).toBe(null);
    }
  });

  it('the sanitizer and Markdown renderer are each called in one place (tripwire)', () => {
    const files = fs.readdirSync(STATIC_DIR).filter((f) => f.endsWith('.js'));
    const count = (re) => files.reduce(
      (n, f) => n + (fs.readFileSync(path.join(STATIC_DIR, f), 'utf-8').match(re) || []).length, 0);
    // ``sanitizeNoteHtml`` holds the only call; ``_markdownHtml`` the only parses.
    expect(count(/DOMPurify\.sanitize\(/g)).toBe(1);
    expect(count(/marked\.parse\(/g)).toBe(2);
  });
});

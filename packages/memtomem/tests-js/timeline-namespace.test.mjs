/* #3280: the Timeline namespace dropdown sends a stored name literally.
 *
 * ``#tl-namespace`` lists namespace names as stored, including names from
 * before the write gate refused ',', '*' and '!system'. Sent as ``namespace``
 * the route would read a stored ``a,b`` as the two namespaces ``a`` and ``b``,
 * so the value goes out as ``namespace_exact``.
 */

import { describe, it, expect } from 'vitest';
import { bootApp } from './setup/jsdom-app.mjs';

async function bootTimeline() {
  const dom = await bootApp({ scripts: ['i18n.js', 'app.js', 'timeline.js'] });
  const { window } = dom;
  const requests = [];
  const upstream = window.fetch;
  window.fetch = async (input, opts) => {
    const url = typeof input === 'string' ? input : input?.url || '';
    if (url.startsWith('/api/timeline')) {
      requests.push(new URL(url, 'http://test'));
      return {
        ok: true,
        status: 200,
        json: async () => ({ chunks: [], total: 0, has_more: false }),
      };
    }
    return upstream(input, opts);
  };
  await window.I18N.init();
  return { window, requests };
}

function selectNamespace(window, value) {
  // A <select> only takes a value one of its options carries.
  const sel = window.document.getElementById('tl-namespace');
  const opt = window.document.createElement('option');
  opt.value = value;
  opt.textContent = value;
  sel.appendChild(opt);
  sel.value = value;
  expect(sel.value).toBe(value);
}

async function clickLoad(window) {
  window.document.getElementById('tl-load-btn').click();
  for (let i = 0; i < 20; i++) await new Promise((r) => window.setTimeout(r, 0));
}

describe('Timeline — namespace dropdown (#3280)', () => {
  it('sends a stored name holding filter syntax as one literal name', async () => {
    const { window, requests } = await bootTimeline();
    selectNamespace(window, 'a,b');

    await clickLoad(window);

    expect(requests).toHaveLength(1);
    expect(requests[0].searchParams.getAll('namespace_exact')).toEqual(['a,b']);
    expect(requests[0].searchParams.has('namespace')).toBe(false);
  });

  it('sends no namespace when the dropdown is "All"', async () => {
    const { window, requests } = await bootTimeline();
    expect(window.document.getElementById('tl-namespace').value).toBe('');

    await clickLoad(window);

    expect(requests).toHaveLength(1);
    expect(requests[0].searchParams.has('namespace')).toBe(false);
    expect(requests[0].searchParams.has('namespace_exact')).toBe(false);
  });
});

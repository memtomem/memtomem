import { describe, it, expect } from 'vitest';
import { bootApp } from './setup/jsdom-app.mjs';

// #3987: while a registered project directory is a symlink loop, GET
// /api/stats refuses the listed counts with 409 (the Sources tree lists
// nothing then). The Home dashboard loads its panels in one Promise.all, so
// an unhandled refusal discarded every other response — including the
// diagnostic /api/memory-dirs/status and /api/bootstrap answers. Only that
// refusal is tolerated, and its message is shown; any other stats failure
// still fails the dashboard.

const REFUSAL = 'An indexing.project_memory_dirs entry is a symbolic link loop';

function respond(body, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: '',
    headers: { get: () => 'application/json' },
    json: async () => body,
    text: async () => JSON.stringify(body),
  };
}

function stubFetch(window, statsStatus) {
  window.fetch = async (input) => {
    const url = typeof input === 'string' ? input : input?.url;
    const pathname = (url || '').split('?')[0];
    if (pathname === '/api/stats') {
      return respond({ detail: REFUSAL }, statsStatus);
    }
    if (pathname === '/api/memory-dirs/status') {
      return respond({ dirs: [], visibility_unavailable: 'loop' });
    }
    return respond({});
  };
}

describe('Home dashboard when /api/stats is refused (#3987)', () => {
  it('renders the other panels on a 409 and shows the repair message', async () => {
    const dom = await bootApp({ scripts: ['i18n.js', 'app.js'] });
    const { window } = dom;
    await window.I18N.init();
    stubFetch(window, 409);

    await window.loadDashboard();

    const doc = window.document;
    // The counts the refusal left unknown are not shown as an empty index.
    expect(doc.getElementById('home-chunks').textContent).toBe('—');
    expect(doc.getElementById('home-sources').textContent).toBe('—');
    expect(doc.getElementById('home-total-size').textContent).toBe('—');
    const recent = doc.getElementById('home-recent-list').textContent;
    expect(recent).toContain(REFUSAL);
    const failed = window.t('home.state.load_failed');
    expect(recent).not.toContain(failed);
    expect(doc.getElementById('home-health-info').textContent).not.toContain(failed);
  });

  it('still fails the dashboard on any other stats error', async () => {
    const dom = await bootApp({ scripts: ['i18n.js', 'app.js'] });
    const { window } = dom;
    await window.I18N.init();
    stubFetch(window, 500);

    await window.loadDashboard();

    const failed = window.t('home.state.load_failed');
    expect(window.document.getElementById('home-recent-list').textContent).toContain(failed);
  });
});

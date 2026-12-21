/* #3794: a bulk delete shows why each refused chunk was kept.
 *
 * Each selected chunk is deleted with its own ``DELETE /api/chunks/{id}``. A
 * refusal (read-only source, open fence, excluded source, project_shared Gate
 * B, …) used to be counted and nothing more, so the user saw "1 deleted, 4
 * failed" and no reason. The handler now shows each distinct reason after the
 * count, in the detail panel's wording, up to a cap; the rest are counted.
 *
 * A project_shared Gate B refusal is no longer one of these reasons: the
 * handler asks once for every such chunk and retries them with
 * ``confirm_project_shared=true`` (#3802), covered at the end of this file.
 */

import { describe, it, expect } from 'vitest';
import { bootApp } from './setup/jsdom-app.mjs';

const id = (n) => `a1b2c3d4-0000-4000-8000-00000000000${n}`;

function json(status, body) {
  return { ok: status < 400, status, statusText: '', json: async () => body };
}

// ``responses`` maps a chunk id to what its DELETE answers; the answer gets the
// request's query string, so a retry with ``confirm_project_shared=true`` is
// answered here instead of falling through to the real fetch. ``confirm`` is
// what the Gate B confirmation returns.
async function bootBulkDelete(responses, { confirm = true } = {}) {
  const dom = await bootApp({ scripts: ['i18n.js', 'app.js'] });
  const { window } = dom;
  const toasts = [];
  const confirms = [];
  window.showToast = (msg, sev) => toasts.push({ msg, sev: sev || 'success' });
  window.showConfirm = async (opts) => {
    confirms.push(opts);
    // The first confirmation is the bulk delete's own; only Gate B's follows.
    return confirms.length === 1 ? true : confirm;
  };
  window.ensureCsrfToken = async () => 'test-token';
  const upstream = window.fetch;
  const asked = [];
  window.fetch = async (input, opts) => {
    const url = typeof input === 'string' ? input : input?.url || '';
    if (opts && opts.method === 'DELETE') {
      const [path, query = ''] = url.split('?');
      const chunk = Object.keys(responses).find((k) => path.endsWith(`/api/chunks/${k}`));
      if (chunk) {
        asked.push(query ? `${chunk}?${query}` : chunk);
        return responses[chunk](query);
      }
      throw new Error(`unexpected DELETE ${url}`);
    }
    return upstream(input, opts);
  };
  await window.I18N.init();
  for (const chunk of Object.keys(responses)) window.STATE.selectedIds.add(chunk);
  const btn = window.document.getElementById('bulk-delete-btn');
  btn.disabled = false;
  btn.click();
  for (let i = 0; i < 40; i++) await new Promise((r) => window.setTimeout(r, 0));
  return { window, toasts, asked, confirms };
}

const gateB = {
  detail: 'blocked_project_shared',
  surface: 'web_api_chunk_delete',
  message: 'Deleting scope=\'project_shared\' chunks requires confirm_project_shared=true.',
};

// A project_shared chunk: refused until the retry carries the confirmation.
const sharedChunk = () => (query) => (
  query === 'confirm_project_shared=true' ? json(200, { deleted: 1 }) : json(403, { detail: gateB })
);

describe('bulk delete — refusal detail (#3794)', () => {
  it('shows each distinct refusal after the count and the held warning', async () => {
    const warning = 'The delete is on disk, but the file\'s project tier stopped being registered';
    const readOnly = 'This source is read-only; memtomem does not write to it.';
    const excluded = 'source_excluded: indexing now skips this source. Nothing was written.';
    const { window, toasts, asked } = await bootBulkDelete({
      [id(1)]: () => json(200, { deleted: 1, warning }),
      [id(2)]: () => json(409, { detail: readOnly }),
      [id(3)]: () => json(409, { detail: readOnly }),
      [id(4)]: () => json(409, { detail: excluded }),
      // Not JSON, and no status text: api() names the status (#3803).
      [id(5)]: () => ({
        ok: false, status: 500, statusText: '',
        json: async () => { throw new SyntaxError('Unexpected token'); },
      }),
    });
    const t = window.t;

    expect(asked).toEqual([id(1), id(2), id(3), id(4), id(5)]);
    expect(toasts).toEqual([
      { msg: t('toast.bulk_delete_partial', { deleted: 1, failed: 4 }), sev: 'error' },
      { msg: warning, sev: 'warning' },
      { msg: t('toast.delete_failed', { error: readOnly }), sev: 'error' },
      { msg: t('toast.delete_failed', { error: excluded }), sev: 'error' },
      // Literal, not through ``t``: a missing key would echo itself back.
      { msg: 'Delete failed: Request failed (HTTP 500)', sev: 'error' },
    ]);
  });

  it('shows at most three reasons and counts the rest', async () => {
    const blocked = 'notes.md was indexed as project, and a delete would re-index it as user.';
    const reasons = [blocked, 'Reason two.', 'Reason three.', 'Reason four.', 'Reason five.'];
    const { window, toasts } = await bootBulkDelete({
      [id(1)]: () => json(409, {
        detail: { detail: 'index_blocked', message: blocked, hits: null, held: null,
          written: false, file: 'notes.md' },
      }),
      [id(2)]: () => json(409, { detail: reasons[1] }),
      [id(3)]: () => json(409, { detail: reasons[2] }),
      [id(4)]: () => json(409, { detail: reasons[3] }),
      [id(5)]: () => json(409, { detail: reasons[4] }),
    });
    const t = window.t;

    expect(toasts).toEqual([
      { msg: t('toast.bulk_delete_partial', { deleted: 0, failed: 5 }), sev: 'error' },
      // Literal, not through ``t``: a template that lost ``{error}`` must fail.
      { msg: `Delete failed: ${blocked}`, sev: 'error' },
      { msg: t('toast.delete_failed', { error: reasons[1] }), sev: 'error' },
      { msg: t('toast.delete_failed', { error: reasons[2] }), sev: 'error' },
      // A count, not a refusal: polite (``info``), not another assertive alert.
      { msg: t('toast.bulk_delete_more_reasons', { count: 2 }), sev: 'info' },
    ]);
    expect(t('toast.bulk_delete_more_reasons', { count: 2 })).toBe('2 more reasons not shown');
  });

  it('shows only the success count when nothing is refused', async () => {
    const { window, toasts } = await bootBulkDelete({
      [id(1)]: () => json(200, { deleted: 1 }),
      [id(2)]: () => json(200, { deleted: 1 }),
    });

    expect(toasts).toEqual([
      { msg: window.t('toast.bulk_delete_ok', { count: 2 }), sev: 'success' },
    ]);
  });
});

describe('bulk delete — project_shared Gate B (#3802)', () => {
  it('asks once for every shared chunk and retries only those with the confirmation', async () => {
    const { window, toasts, asked, confirms } = await bootBulkDelete({
      [id(1)]: () => json(200, { deleted: 1 }),
      [id(2)]: sharedChunk(),
      [id(3)]: sharedChunk(),
    });

    expect(asked).toEqual([
      id(1), id(2), id(3),
      `${id(2)}?confirm_project_shared=true`, `${id(3)}?confirm_project_shared=true`,
    ]);
    expect(confirms).toHaveLength(2);
    expect(confirms[1].danger).toBe(true);
    expect(toasts).toEqual([
      { msg: window.t('toast.bulk_delete_ok', { count: 3 }), sev: 'success' },
    ]);
  });

  it('keeps the shared chunks when the confirmation is declined', async () => {
    const { window, toasts, asked } = await bootBulkDelete({
      [id(1)]: () => json(200, { deleted: 1 }),
      [id(2)]: sharedChunk(),
    }, { confirm: false });

    expect(asked).toEqual([id(1), id(2)]);
    expect(toasts).toEqual([
      { msg: window.t('toast.bulk_delete_ok', { count: 1 }), sev: 'success' },
      { msg: window.t('toast.bulk_delete_shared_kept', { count: 1 }), sev: 'info' },
    ]);
  });

  it('shows nothing and keeps the selection when only shared chunks were declined', async () => {
    const { window, toasts, asked } = await bootBulkDelete({
      [id(1)]: sharedChunk(),
      [id(2)]: sharedChunk(),
    }, { confirm: false });

    expect(asked).toEqual([id(1), id(2)]);
    expect(toasts).toEqual([]);
    expect([...window.STATE.selectedIds]).toEqual([id(1), id(2)]);
  });
});

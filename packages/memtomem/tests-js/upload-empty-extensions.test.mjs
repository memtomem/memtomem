/* #4108: an empty ``indexing.supported_extensions`` turns uploads off.
 *
 * The list can load as ``[]``, and the server then rejects every file. The UI
 * used to read that as "not loaded yet" and kept offering the previous types.
 */

import { describe, it, expect } from 'vitest';
import { bootApp } from './setup/jsdom-app.mjs';

const EXTENSIONS = ['.md', '.py'];

async function bootUpload() {
  const { window } = await bootApp({ scripts: ['i18n.js', 'app.js'] });
  await window.I18N.init();
  const toasts = [];
  const uploads = [];
  window.showToast = (msg, sev) => toasts.push({ msg, sev: sev || 'success' });
  window.uploadFilesWithRedactionRetry = async (form) => {
    uploads.push(form.getAll('files').map((f) => f.name));
    return { data: { files: [], total_indexed: 0 }, blockedFileCount: 0 };
  };
  const byId = (id) => window.document.getElementById(id);
  const drop = (id) => {
    const event = new window.Event('drop', { bubbles: true, cancelable: true });
    event.dataTransfer = { files: [new window.File(['# note'], 'note.md')] };
    byId(id).dispatchEvent(event);
  };
  return { window, toasts, uploads, byId, drop };
}

const refusal = {
  msg: 'Uploads are off because no file extensions are allowed. Add some in Settings.',
  sev: 'error',
};

describe('upload allowlist with no extensions (#4108)', () => {
  it.each([
    ['on the first load', []],
    ['after a list was loaded', [EXTENSIONS]],
  ])('refuses files %s', async (_when, earlier) => {
    const { window, toasts, uploads, byId, drop } = await bootUpload();
    for (const extensions of earlier) window._syncUploadExtensions(extensions);

    window._syncUploadExtensions([]);

    expect(window._isAllowedUploadFile('note.md')).toBe(false);
    expect(byId('upload-input').disabled).toBe(true);
    expect(byId('upload-drop-ext').textContent).toBe(refusal.msg);

    drop('tab-search');
    drop('upload-drop');
    byId('upload-drop').click();
    expect(toasts).toEqual([refusal, refusal, refusal]);
    expect(byId('upload-btn').disabled).toBe(true);
    expect(uploads).toEqual([]);
  });

  it('refuses files that were picked before the list became empty', async () => {
    const { window, toasts, uploads, byId, drop } = await bootUpload();
    window._syncUploadExtensions(EXTENSIONS);
    drop('upload-drop');

    window._syncUploadExtensions([]);
    byId('upload-btn').click();

    expect(toasts).toEqual([refusal]);
    expect(uploads).toEqual([]);
  });

  it('accepts files again once an extension is added', async () => {
    const { window, uploads, byId, drop } = await bootUpload();
    window._syncUploadExtensions([]);

    window._syncUploadExtensions(EXTENSIONS);

    expect(byId('upload-input').disabled).toBe(false);
    expect(byId('upload-input').accept).toBe('.md,.py');
    expect(byId('upload-drop-ext').textContent).toBe('.md .py');
    drop('tab-search');
    expect(uploads).toEqual([['note.md']]);
  });

  it('uses the types in the page until the config has loaded', async () => {
    const { window } = await bootUpload();

    expect(window._isAllowedUploadFile('note.md')).toBe(true);
    expect(window._isAllowedUploadFile('note.exe')).toBe(false);
  });
});

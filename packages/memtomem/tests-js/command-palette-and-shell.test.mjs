import { describe, expect, it } from 'vitest';
import { bootApp } from './setup/jsdom-app.mjs';

describe('Phase 1/2 — uiIcon fallback, Command Palette, 1-8 shortcuts, and section memory', () => {
  it('falls back cleanly when icons.js is omitted from custom test scripts', async () => {
    const dom = await bootApp({ scripts: ['i18n.js', 'app.js'] });
    const { window } = dom;
    await window.I18N.init();
    expect(typeof window.uiIcon).toBe('undefined');
    expect(() => window.emptyState('🔍', 'Nothing found')).not.toThrow();
    expect(window.emptyState('🔍', 'Nothing found')).toContain('Nothing found');
  });

  it('lists Connections + Gateway sections in Command Palette and supports fuzzy matching + ARIA', async () => {
    const dom = await bootApp({
      scripts: ['i18n.js', 'icons.js', 'app.js', 'settings-namespaces.js'],
    });
    const { window } = dom;
    const { document, I18N } = window;
    await I18N.init();

    const groups = window._buildCommands();
    const tabs = groups.flatMap(g => g.items).map(i => i.tab).filter(Boolean);
    const sections = groups.flatMap(g => g.items).map(i => i.section).filter(Boolean);
    expect(tabs).toContain('context-gateway');
    expect(sections).toEqual(expect.arrayContaining(['ctx-overview', 'ctx-wiki', 'namespaces']));

    window.openCmdPalette();
    const input = document.getElementById('cmd-input');
    const list = document.getElementById('cmd-list');
    expect(input.getAttribute('aria-activedescendant')).toBe('cmd-0');
    expect(list.querySelector('#cmd-0')?.getAttribute('role')).toBe('option');
    expect(list.querySelector('#cmd-0')?.getAttribute('aria-selected')).toBe('true');

    input.value = 'wiki';
    input.dispatchEvent(new window.Event('input'));
    expect(list.textContent).toContain('Wiki');
  });

  it('maps 1-8 shortcuts accurately and ignores hidden advanced tabs in Simple mode', async () => {
    const dom = await bootApp({
      scripts: ['i18n.js', 'icons.js', 'app.js', 'settings-namespaces.js'],
    });
    const { window } = dom;
    const { document, I18N } = window;
    await I18N.init();

    const calls = [];
    window.activateTab = (tab) => { calls.push(tab); };

    document.dispatchEvent(new window.KeyboardEvent('keydown', { key: '4', bubbles: true }));
    expect(calls).toEqual(['context-gateway']);

    document.dispatchEvent(new window.KeyboardEvent('keydown', { key: '8', bubbles: true }));
    expect(calls).toEqual(['context-gateway', 'settings']);

    // Simple mode: 6 (tags) and 7 (timeline) are hidden and must be no-ops.
    document.dispatchEvent(new window.KeyboardEvent('keydown', { key: '6', bubbles: true }));
    document.dispatchEvent(new window.KeyboardEvent('keydown', { key: '7', bubbles: true }));
    expect(calls).toEqual(['context-gateway', 'settings']);

    // Advanced mode: 6 and 7 activate tags and timeline.
    window._setAppSimple(false);
    document.dispatchEvent(new window.KeyboardEvent('keydown', { key: '6', bubbles: true }));
    document.dispatchEvent(new window.KeyboardEvent('keydown', { key: '7', bubbles: true }));
    expect(calls).toEqual(['context-gateway', 'settings', 'tags', 'timeline']);
  });

  it('does not write last-section keys on boot/restore, migrates legacy key read-only, and persists palette jumps', async () => {
    const dom = await bootApp({
      scripts: ['i18n.js', 'icons.js', 'app.js', 'settings-namespaces.js'],
      seedStorage: { memtomem_last_settings: 'ctx-skills' },
    });
    const { window } = dom;
    const { I18N } = window;
    await I18N.init();
    window.loadCtxList = () => {};
    window.loadWiki = () => {};
    window.loadConfig = () => {};

    // Read-only migration: activating context-gateway restores ctx-skills from
    // legacy memtomem_last_settings WITHOUT writing memtomem_last_gateway.
    window.activateTab('context-gateway');
    expect(window.STATE.lastGatewaySection).toBe('ctx-skills');
    expect(window.localStorage.getItem('memtomem_last_gateway')).toBeNull();

    // Navigating from a non-gateway tab via palette (sectionOverride) MUST persist.
    window.activateTab('search');
    window.switchSettingsSection('ctx-wiki');
    expect(window.localStorage.getItem('memtomem_last_gateway')).toBe('ctx-wiki');

    // Visiting Settings stays independent and does not overwrite gateway memory.
    window.activateTab('settings');
    expect(window.STATE.lastSettingsSection).toBe('config');
    expect(window.localStorage.getItem('memtomem_last_gateway')).toBe('ctx-wiki');
  });

  it('cold boot with defaultTab=context-gateway or settings does not write memtomem_last_* keys', async () => {
    for (const defaultTab of ['context-gateway', 'settings']) {
      const dom = await bootApp({
        scripts: [
          'i18n.js',
          'icons.js',
          'app.js',
          'context-gateway.js',
          'settings-config.js',
        ],
        seedStorage: { 'm2m-default-tab': defaultTab },
      });
      const { window } = dom;
      await window.I18N.init();

      // Cold boot must land on the configured default tab WITHOUT writing
      // memtomem_last_settings or memtomem_last_gateway.
      expect(window.document.querySelector('.tab-btn.active')?.dataset.tab).toBe(defaultTab);
      expect(window.localStorage.getItem('memtomem_last_settings')).toBeNull();
      expect(window.localStorage.getItem('memtomem_last_gateway')).toBeNull();
    }
  });
});

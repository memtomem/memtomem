/* =========================================================
   memtomem Web UI — Shared Inline SVG Icon Registry
   Dependency-free 24x24 stroke icons matching header utility SVGs.
   ========================================================= */
(function () {
  const PATHS = {
    home: '<path d="M3 10.5 12 3l9 7.5"/><path d="M5 9.5V20h14V9.5"/><path d="M9.5 20v-6h5v6"/>',
    search: '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.8-3.8"/>',
    folder: '<path d="M3 6.5A1.5 1.5 0 0 1 4.5 5h4.2l2 2h8.8A1.5 1.5 0 0 1 21 8.5v9A1.5 1.5 0 0 1 19.5 19h-15A1.5 1.5 0 0 1 3 17.5Z"/>',
    'folder-open': '<path d="M3 7.5A1.5 1.5 0 0 1 4.5 6h4.2l2 2H19a1.5 1.5 0 0 1 1.5 1.5v1H4.5L3 18.5Z"/><path d="M3 18.5 5.2 11h16.3l-2.2 7.5Z"/>',
    globe: '<circle cx="12" cy="12" r="9"/><path d="M3 12h18"/><path d="M12 3a13 13 0 0 1 0 18"/><path d="M12 3a13 13 0 0 0 0 18"/>',
    refresh: '<path d="M20 11a8 8 0 1 0 2 5.3"/><path d="M20 4v7h-7"/>',
    layers: '<path d="m12 3 9 4.5-9 4.5-9-4.5Z"/><path d="m3 12 9 4.5 9-4.5"/><path d="m3 16.5 9 4.5 9-4.5"/>',
    puzzle: '<path d="M14 4a2 2 0 1 1 4 0v2h2a1 1 0 0 1 1 1v4h-2a2 2 0 1 0 0 4h2v4a1 1 0 0 1-1 1h-4v-2a2 2 0 1 0-4 0v2H8a1 1 0 0 1-1-1v-4H5a2 2 0 1 1 0-4h2V7a1 1 0 0 1 1-1h6Z"/>',
    command: '<path d="M7 9a2 2 0 1 1 2-2v10a2 2 0 1 1-2-2h10a2 2 0 1 1-2 2V7a2 2 0 1 1 2 2Z"/>',
    bot: '<rect x="4" y="8" width="16" height="11" rx="2"/><path d="M12 4v4"/><circle cx="9.5" cy="13.5" r="1"/><circle cx="14.5" cy="13.5" r="1"/><path d="M9 16.5h6"/>',
    plug: '<path d="M9 3v5"/><path d="M15 3v5"/><path d="M7 8h10v3a5 5 0 0 1-10 0Z"/><path d="M12 16v5"/>',
    webhook: '<path d="M10 13a5 5 0 0 0 7.1 0l2.8-2.8a5 5 0 0 0-7.1-7.1L11 4.9"/><path d="M14 11a5 5 0 0 0-7.1 0l-2.8 2.8a5 5 0 0 0 7.1 7.1L13 19.1"/>',
    book: '<path d="M4 5.5A2.5 2.5 0 0 1 6.5 3H20v16H6.5A2.5 2.5 0 0 0 4 21.5Z"/><path d="M4 5.5v16"/>',
    sliders: '<path d="M4 6h16"/><path d="M4 12h16"/><path d="M4 18h16"/><circle cx="9" cy="6" r="2"/><circle cx="15" cy="12" r="2"/><circle cx="10" cy="18" r="2"/>',
    tag: '<path d="M20.6 13.4 12.6 21.4a2 2 0 0 1-2.8 0L3 14.6V3h11.6l6 6a2 2 0 0 1 0 2.8Z"/><circle cx="7.5" cy="7.5" r="1.2"/>',
    clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3.5 2"/>',
    'file-text': '<path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9Z"/><path d="M14 3v6h6"/><path d="M8 13h8"/><path d="M8 17h6"/>',
    code: '<path d="m8 9-4 3 4 3"/><path d="m16 9 4 3-4 3"/><path d="m13 6-2 12"/>',
    clipboard: '<rect x="5" y="4" width="14" height="17" rx="2"/><path d="M9 4V2.5h6V4"/><path d="M9 10h6"/><path d="M9 14h6"/>',
    upload: '<path d="M12 15V4"/><path d="m7 9 5-5 5 5"/><path d="M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/>',
    download: '<path d="M12 4v11"/><path d="m7 10 5 5 5-5"/><path d="M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/>',
    'arrow-up-down': '<path d="M8 5v14"/><path d="m4 9 4-4 4 4"/><path d="M16 19V5"/><path d="m12 15 4 4 4-4"/>',
    warning: '<path d="M10.3 3.9 1.8 18.5a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z"/><path d="M12 9v4.5"/><path d="M12 17h.01"/>',
    shield: '<path d="M12 3 4 6.5v5.5c0 5 3.4 8.7 8 10 4.6-1.3 8-5 8-10V6.5Z"/>',
    activity: '<path d="M3 12h4l2.5-6 4 12 2.5-6H21"/>',
    play: '<polygon points="7 5 19 12 7 19 7 5"/>',
    target: '<circle cx="12" cy="12" r="8"/><circle cx="12" cy="12" r="4"/><circle cx="12" cy="12" r="1"/>',
    sparkles: '<path d="m12 3 1.8 4.8L18.5 9.5l-4.7 1.7L12 16l-1.8-4.8-4.7-1.7 4.7-1.7Z"/><path d="m18.5 15 .8 2 2 .8-2 .8-.8 2-.8-2-2-.8 2-.8Z"/>',
    edit: '<path d="M4 20h4l10.5-10.5a2.1 2.1 0 0 0-3-3L5 17v3Z"/>',
    scroll: '<path d="M8 4h10a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2v-2h10"/><path d="M8 4a2 2 0 0 0-2 2v10"/>',
    broom: '<path d="m14 4 6 6"/><path d="M11 7 4 14l6 6 7-7Z"/><path d="M8 18 5 21"/>',
    hourglass: '<path d="M6 3h12"/><path d="M6 21h12"/><path d="M7 3v4l5 5 5-5V3"/><path d="M7 21v-4l5-5 5 5v4"/>',
    list: '<path d="M4 7h16"/><path d="M4 12h16"/><path d="M4 17h16"/>',
    grid: '<rect x="4" y="4" width="6.5" height="6.5" rx="1"/><rect x="13.5" y="4" width="6.5" height="6.5" rx="1"/><rect x="4" y="13.5" width="6.5" height="6.5" rx="1"/><rect x="13.5" y="13.5" width="6.5" height="6.5" rx="1"/>',
    star: '<polygon points="12 3.5 14.7 9 20.8 9.9 16.4 14.1 17.4 20.2 12 17.3 6.6 20.2 7.6 14.1 3.2 9.9 9.3 9 12 3.5"/>',
    'star-filled': '<polygon fill="currentColor" points="12 3.5 14.7 9 20.8 9.9 16.4 14.1 17.4 20.2 12 17.3 6.6 20.2 7.6 14.1 3.2 9.9 9.3 9 12 3.5"/>',
    keyboard: '<rect x="3" y="6" width="18" height="12" rx="2"/><path d="M7 10h.01M10.5 10h.01M14 10h.01M17 10h.01M7 14h10"/>',
    moon: '<path d="M20.2 15.4A8.5 8.5 0 0 1 8.6 3.8 8.6 8.6 0 1 0 20.2 15.4Z"/>',
    wrench: '<path d="M14.7 6.3a4 4 0 0 0-5.4 5.4L4 17v3h3l5.3-5.3a4 4 0 0 0 5.4-5.4l-2.3 2.3-2.5-2.5Z"/>',
    globe_alt: '<circle cx="12" cy="12" r="9"/><path d="M3 12h18"/>',
    plus: '<path d="M12 5v14"/><path d="M5 12h14"/>',
    x: '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>',
    check: '<path d="m5 12 4.5 4.5L19 7"/>',
    'chevron-up': '<path d="m18 15-6-6-6 6"/>',
  };

  const EMOJI_TO_ICON = {
    '🏠': 'home',
    '🔍': 'search',
    '🔎': 'search',
    '📁': 'folder',
    '📂': 'folder-open',
    '🗂': 'folder',
    '📄': 'file-text',
    '📝': 'file-text',
    '📋': 'clipboard',
    '🕐': 'clock',
    '⏳': 'hourglass',
    '⏲': 'hourglass',
    '⚠️': 'warning',
    '⚠': 'warning',
    '🏷': 'tag',
    '📥': 'download',
    '📤': 'upload',
    '⚙': 'sliders',
    '⚙️': 'sliders',
    '🔧': 'wrench',
    '🛠': 'wrench',
    '📦': 'layers',
    '🌗': 'moon',
    '⌨': 'keyboard',
    '🔄': 'refresh',
    '🌐': 'globe',
    '🧩': 'puzzle',
    '⌘': 'command',
    '🤖': 'bot',
    '🔌': 'plug',
    '📎': 'webhook',
    '📚': 'book',
    '📭': 'book',
    '🧹': 'broom',
    '⇅': 'arrow-up-down',
    '🛡': 'shield',
    '💓': 'activity',
    '📜': 'scroll',
    '✨': 'sparkles',
  };

  function uiIcon(name, cls) {
    const body = PATHS[name];
    if (!body) return '';
    const classes = cls ? `ui-icon ${cls}` : 'ui-icon';
    return `<svg class="${classes}" viewBox="0 0 24 24" aria-hidden="true" focusable="false">${body}</svg>`;
  }

  function uiIconForEmoji(emojiOrName, cls) {
    if (!emojiOrName) return '';
    if (PATHS[emojiOrName]) return uiIcon(emojiOrName, cls);
    const mapped = EMOJI_TO_ICON[String(emojiOrName).trim()];
    if (mapped) return uiIcon(mapped, cls);
    return '';
  }

  window.UI_ICONS = PATHS;
  window.uiIcon = uiIcon;
  window.uiIconForEmoji = uiIconForEmoji;
})();

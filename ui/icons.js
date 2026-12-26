// Линейные иконки 24×24, цвет — currentColor.
"use strict";
const ICONS = (() => {
  const s = (body, extra = "") =>
    `<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" ` +
    `stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" ${extra}>${body}</svg>`;
  return {
    // голос — звуковая волна
    voice: s('<path d="M4 10v4"/><path d="M8 7v10"/><path d="M12 4v16"/><path d="M16 8v8"/><path d="M20 11v2"/>'),
    // текст — облачко с строчками
    text: s('<path d="M5 5h14a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2h-7l-4.5 3.2V17H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2z"/><path d="M7.5 9.5h9"/><path d="M7.5 12.8h6"/>'),
    // голос и текст — облачко с волной
    both: s('<path d="M5 5h14a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2h-7l-4.5 3.2V17H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2z"/><path d="M8.5 10v2"/><path d="M11 8.6v4.8"/><path d="M13.5 9.6v2.8"/><path d="M16 10.4v1.2"/>'),
    // голосовой разговор — микрофон и волны с обеих сторон (слышу и говорю)
    talk: s('<rect x="9.5" y="3.5" width="5" height="10" rx="2.5"/><path d="M6.5 11a5.5 5.5 0 0 0 11 0"/><path d="M12 16.5V20"/><path d="M9 20h6"/><path d="M3 9v4"/><path d="M21 9v4"/>'),
    // замолчи — динамик перечёркнут
    hush: s('<path d="M4 9.5h3.5L12 5.5v13l-4.5-4H4z"/><path d="M16 9.5l5 5"/><path d="M21 9.5l-5 5"/>'),
    // прогулка — идущий человек (голосовой разговор с телефона на улице)
    walk: s('<circle cx="13" cy="4.5" r="1.8"/><path d="M10.5 21l2-6.5 3 2.5V21"/><path d="M12.5 14.5l1-5-3 1.5L9 14"/><path d="M13.5 9.5l2.2 2.3 2.8.7"/>'),
    // телефон
    // настройки — три ползунка
    // авторежим — голова робота
    auto: s('<rect x="5" y="8" width="14" height="11" rx="3"/><path d="M12 5v3"/><circle cx="12" cy="4" r="1"/><path d="M9 12.5v1.5"/><path d="M15 12.5v1.5"/><path d="M9.5 16.2h5"/>'),
    memory: s('<path d="m6 7 11-2 2 13-12 2L6 7Zm0 0 13 11M7 20 17 5"/><circle cx="6" cy="7" r="2" fill="var(--bg)"/><circle cx="17" cy="5" r="2" fill="var(--bg)"/><circle cx="19" cy="18" r="2" fill="var(--bg)"/><circle cx="7" cy="20" r="1.6" fill="var(--bg)"/>'),
    search: s('<circle cx="10.5" cy="10.5" r="5.5"/><path d="m15 15 4.2 4.2"/>'),
    gear: s('<path d="M4 7h10"/><path d="M18 7h2"/><circle cx="16" cy="7" r="2"/><path d="M4 12h3"/><path d="M11 12h9"/><circle cx="9" cy="12" r="2"/><path d="M4 17h8"/><path d="M16 17h4"/><circle cx="14" cy="17" r="2"/>'),
    back: s('<path d="M14.5 6l-6 6 6 6"/>'),
    phone: s('<rect x="7" y="2.8" width="10" height="18.4" rx="2"/><path d="M11 17.8h2"/>'),
    // только дома — домик
    home: s('<path d="M4 11l8-6.5 8 6.5"/><path d="M6 9.5V20h12V9.5"/><path d="M10 20v-5h4v5"/>'),
    // везде — глобус
    globe: s('<circle cx="12" cy="12" r="8.5"/><path d="M3.5 12h17"/><path d="M12 3.5c2.6 2.3 3.8 5.2 3.8 8.5s-1.2 6.2-3.8 8.5c-2.6-2.3-3.8-5.2-3.8-8.5s1.2-6.2 3.8-8.5z"/>'),
    mic: s('<rect x="9.5" y="3.5" width="5" height="10" rx="2.5"/><path d="M6.5 11a5.5 5.5 0 0 0 11 0"/><path d="M12 16.5V20"/>', 'width="13" height="13"'),
    // тишина — месяц
    silence: s('<path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z"/>'),
    pin: s('<path d="M9 4h6l-1 6 3 3H7l3-3-1-6z"/><path d="M12 13v7"/>'),
    pinned: s('<path d="M9 4h6l-1 6 3 3H7l3-3-1-6z" fill="currentColor"/><path d="M12 13v7"/>'),
    close: s('<path d="M6 6l12 12"/><path d="M18 6L6 18"/>'),
    attach: s('<path d="M20 11.5l-7.8 7.8a5 5 0 0 1-7.1-7.1l8.5-8.5a3.3 3.3 0 0 1 4.7 4.7l-8.5 8.5a1.7 1.7 0 0 1-2.4-2.4l7.8-7.8"/>'),
    shot: s('<path d="M4 8V5.5A1.5 1.5 0 0 1 5.5 4H8"/><path d="M16 4h2.5A1.5 1.5 0 0 1 20 5.5V8"/><path d="M20 16v2.5a1.5 1.5 0 0 1-1.5 1.5H16"/><path d="M8 20H5.5A1.5 1.5 0 0 1 4 18.5V16"/><circle cx="12" cy="12" r="3"/>'),
    send: s('<path d="M4 12l16-8-6 16-2.5-6.5L4 12z"/><path d="M11.5 13.5L20 4"/>'),
    file: s('<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8l-5-5z"/><path d="M14 3v5h5"/>'),
    up: s('<path d="M7 10l5-5 5 5"/><path d="M7 16l5-5 5 5" opacity=".55"/>', 'width="16" height="16"'),
    down: s('<path d="M7 9l5 5 5-5"/>', 'width="16" height="16"'),
    copy: s('<rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/>', 'width="15" height="15"'),
    // ползунки громкости в панели плеера: музыка, её голос, музыка на фоне голоса
    volMusic: s('<path d="M9 18V5l10-2v13"/><circle cx="6.5" cy="18" r="2.5"/><circle cx="16.5" cy="16" r="2.5"/>', 'width="13" height="13"'),
    volVoice: s('<path d="M4 10v4"/><path d="M8 7v10"/><path d="M12 4v16"/><path d="M16 8v8"/><path d="M20 11v2"/>', 'width="13" height="13"'),
    volDuck: s('<path d="M7 18V6l7-1.5v10"/><circle cx="4.8" cy="18" r="2.2"/><circle cx="11.8" cy="15" r="2.2"/><path d="M19 7v11"/><path d="M16.2 15.2L19 18l2.8-2.8"/>', 'width="13" height="13"'),
    thumbUp: s('<path d="M7 11v9H4v-9h3z"/><path d="M7 11l4-7a2 2 0 0 1 3 1.8V9h5a2 2 0 0 1 2 2.3l-1.2 7A2 2 0 0 1 17.8 20H7"/>', 'width="15" height="15"'),
    thumbDown: s('<path d="M7 13V4H4v9h3z"/><path d="M7 13l4 7a2 2 0 0 0 3-1.8V15h5a2 2 0 0 0 2-2.3l-1.2-7A2 2 0 0 0 17.8 4H7"/>', 'width="15" height="15"'),
    x: s('<path d="M7 7l10 10"/><path d="M17 7L7 17"/>', 'width="14" height="14"'),
    // плеер под чатом
    prev: s('<path d="M6.5 5.5v13"/><path d="M18 6.2v11.6L9.5 12z"/>', 'width="18" height="18"'),
    next: s('<path d="M17.5 5.5v13"/><path d="M6 6.2v11.6L14.5 12z"/>', 'width="18" height="18"'),
    play: s('<path d="M8 5.6v12.8L18.5 12z" fill="currentColor"/>', 'width="20" height="20"'),
    pause: s('<rect x="6.8" y="5.5" width="3.4" height="13" rx="1" fill="currentColor"/><rect x="13.8" y="5.5" width="3.4" height="13" rx="1" fill="currentColor"/>', 'width="20" height="20"'),
  };
})();

// Хизер на телефоне: до app.js. Тот же интерфейс, что на компьютере, — меняется только мост:
// вместо WebKit-окна демона сообщения идут в приложение (HeatherNative), а оттуда по
// защищённому каналу на компьютер.
"use strict";
window.HEATHER_PHONE = true;
window.webkit = { messageHandlers: { heather: { postMessage: (s) => HeatherNative.post(s) } } };
// файлы из чата лежат на компьютере: приложение достаёт их по запросу
window.HEATHER_FILE_URL = (p) => "https://heather.local/file?path=" + encodeURIComponent(p);

// Маленький безопасный markdown: сначала экранируем всё, потом размечаем.
// Поддержано: ```код```, `код`, **жирный**, *курсив*/_курсив_, ~~зачёркнутый~~, [текст](url),
// голые ссылки, заголовки #–###, списки (-, *, 1.), цитаты >, абзацы и переносы.
"use strict";
const MD = (() => {
  const esc = (s) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");

  function safeUrl(u) {
    const url = u.replace(/&amp;/g, "&").trim();
    return /^(https?:\/\/|mailto:)/i.test(url) ? url : null;
  }

  function inline(text) {
    // text уже экранирован. Код — в заглушки, чтобы внутри него ничего не размечалось.
    const codes = [];
    let t = text.replace(/`([^`\n]+)`/g, (_, c) => { codes.push(c); return `\u0000${codes.length - 1}\u0000`; });
    t = t.replace(/\[([^\]\n]+)\]\(([^)\s]+)\)/g, (m, label, url) => {
      const u = safeUrl(url);
      return u ? `<a href="#" data-href="${esc(u)}">${label}</a>` : m;
    });
    t = t.replace(/(^|[\s(])((?:https?:\/\/)[^\s<)]+[^\s<).,;:!?»"'])/g, (m, pre, url) => {
      const u = safeUrl(url);
      return u ? `${pre}<a href="#" data-href="${esc(u)}">${url}</a>` : m;
    });
    t = t.replace(/\*\*([^*\n]+)\*\*/g, "<b>$1</b>")
      .replace(/(^|[^\w*])\*([^*\n]+)\*(?!\w)/g, "$1<i>$2</i>")
      .replace(/(^|[^\w])_([^_\n]+)_(?!\w)/g, "$1<i>$2</i>")
      .replace(/~~([^~\n]+)~~/g, "<s>$1</s>");
    t = t.replace(/\u0000(\d+)\u0000/g, (_, i) => `<code>${codes[+i]}</code>`);
    return t;
  }

  function render(src) {
    if (!src) return "";
    const lines = esc(src.replace(/\r\n?/g, "\n")).split("\n");
    const out = [];
    let para = [];
    let list = null; // {tag, items}
    const flushPara = () => {
      if (para.length) { out.push(`<p>${para.map(inline).join("<br>")}</p>`); para = []; }
    };
    const flushList = () => {
      if (list) { out.push(`<${list.tag}>${list.items.map((i) => `<li>${inline(i)}</li>`).join("")}</${list.tag}>`); list = null; }
    };
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      const fence = line.match(/^\s*```\s*([\w+#.-]*)\s*$/);
      if (fence) {
        flushPara(); flushList();
        const buf = [];
        i++;
        while (i < lines.length && !/^\s*```\s*$/.test(lines[i])) { buf.push(lines[i]); i++; }
        const lang = fence[1] ? `<span class="lang">${fence[1]}</span>` : "";
        out.push(`<div class="code">${lang}<button class="copy" title="Скопировать"></button><pre><code>${buf.join("\n")}</code></pre></div>`);
        continue;
      }
      const h = line.match(/^(#{1,3})\s+(.+)$/);
      if (h) { flushPara(); flushList(); out.push(`<h${h[1].length + 2}>${inline(h[2])}</h${h[1].length + 2}>`); continue; }
      const q = line.match(/^&gt;\s?(.*)$/);
      if (q) { flushPara(); flushList(); out.push(`<blockquote>${inline(q[1])}</blockquote>`); continue; }
      const ul = line.match(/^\s*[-*•]\s+(.+)$/);
      const ol = line.match(/^\s*\d+[.)]\s+(.+)$/);
      if (ul || ol) {
        flushPara();
        const tag = ul ? "ul" : "ol";
        if (!list || list.tag !== tag) { flushList(); list = { tag, items: [] }; }
        list.items.push((ul || ol)[1]);
        continue;
      }
      if (!line.trim()) { flushPara(); flushList(); continue; }
      if (list && /^\s{2,}\S/.test(line)) { list.items[list.items.length - 1] += " " + line.trim(); continue; }
      flushList();
      para.push(line);
    }
    flushPara(); flushList();
    return out.join("");
  }

  return { render, esc };
})();

// Интерфейс Хизер. Связь с демоном:
//   JS → Python: send({cmd, ...})        (window.webkit.messageHandlers.heather)
//   Python → JS: H.receive({type, ...})  (evaluate_javascript)
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const el = (tag, cls, html) => { const e = document.createElement(tag); if (cls) e.className = cls; if (html != null) e.innerHTML = html; return e; };

// портрет под кружок нужного размера (s — лента, m — шапка и пузырь, l — веер)
function av(k) { return (S.avatars && S.avatars[k]) || S.avatar; }

function send(obj) {
  try { window.webkit.messageHandlers.heather.postMessage(JSON.stringify(obj)); }
  catch (e) { console.log("[heather] нет моста:", obj.cmd, e); }
}

const MODES = [
  { id: "voice", title: "Голосовой разговор", icon: "talk" },
  // прогулка включается с телефона; на компьютере видна, только пока идёт
  { id: "walk", title: "Прогулка (разговор с телефона)", icon: "walk", phoneOnly: true },
  { id: "both", title: "Голос и текст", icon: "both" },
  { id: "text", title: "Только текст", icon: "text" },
  { id: "silence", title: "Тишина — не пишу первой", icon: "silence" },
];
let wantMemory = false;

const S = {
  view: "hidden",
  pinned: false,
  mode: "text",
  avatar: "",
  avatars: null,        // тот же портрет, заранее уменьшенный под кружки: {s, m, l}
  oldestId: null,
  hasOlder: true,
  loadingOlder: false,
  pending: [],          // [{token, att|null, name, preview}]
  busy: false,
  unread: 0,
  fanExtra: [],         // иконки веера от модулей (после одобрения)
  lastDay: null,
  listen: "off",        // уши голосового разговора: off|loading|listening|hearing|waiting|held|muted
  deliveredUpto: 0,     // её «получила» — у сообщений хозяина до этого id
  phone: null,          // связь с телефоном: {paired, net: home|everywhere, online, talk_src}
  isPhone: !!window.HEATHER_PHONE,   // это окно — приложение на телефоне
  auto: { on: false, running: false, step: 0, next_in: 0, paused: "", last: "", ask: true },  // авторежим
  autoDeadline: 0,      // локальный монотонный срок отсчёта
  autoCheckAt: 0,       // календарное время следующей проверки для длинной паузы
  actionById: {},       // строки журнала действий по id (обновление отметки «готово / ошибка»)
};

// что показывать в шапке чата, пока идёт голосовой разговор
const LISTEN_TEXT = {
  loading: "загружаю слух…", listening: "слушаю", hearing: "слышу тебя…",
  waiting: "жду, договаривай…", held: "подожду, договаривай", muted: "говорю — микрофон глух",
  nolink: "телефон не на связи — жду",
};

// ---------------- веер ----------------
function buildFan() {
  const fan = $("#fan");
  fan.innerHTML = "";
  const modes = MODES.filter((m) => !m.phoneOnly || S.isPhone || S.mode === m.id);
  const items = [...modes.slice(0, 2), { id: "__me", title: "Чат с Хизер" }, ...modes.slice(2), ...S.fanExtra];
  // в голосовом разговоре — «замолчи»: оборвать мой голос, микрофон сразу слушает
  if (S.mode === "voice" || S.mode === "walk") items.push({ id: "__hush", title: "Замолчи (и слушай)", icon: "hush" });
  // телефон: в приложении — связь «только дома / везде»; на компьютере всё это (и сопряжение,
  // и лимиты) — в окне настроек
  if (S.phone && S.isPhone && S.phone.paired) {
    const home = S.phone.net !== "everywhere";
    items.push({ id: "__net", title: home ? "Связь с телефоном: только дома (нажми — везде)" : "Связь с телефоном: везде (нажми — только дома)", icon: home ? "home" : "globe" });
  }
  if (!S.isPhone) {
    items.push({ id: "__memory", title: "Карта памяти", icon: "memory" });
    items.push({ id: "__settings", title: "Настройки", icon: "gear" });
  }
  // Между центрами нужно 32 + 27 пикселей для портрета и соседней кнопки, плюс зазор.
  const n = items.length;
  const step = 152 * Math.PI / 180 / (n - 1);
  const radius = 64 / (2 * Math.sin(step / 2));
  const trayX = parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--tray-x")) || 190;
  const width = window.innerWidth;
  const clamp = (x, min, max) => Math.max(min, Math.min(x, max));
  const cols = clamp(Math.floor((width - 16) / 68), 1, n);
  const compact = 2 * radius + 70 > width || radius + 146 > window.innerHeight;
  const pts = items.map((it, i) => {
    const half = it.id === "__me" ? 32 : 27;
    if (compact) {
      const row = Math.floor(i / cols);
      const count = Math.min(cols, n - row * cols);
      return { dx: (i % cols - (count - 1) / 2) * 68, dy: 62 + row * 68, half };
    }
    const angle = 166 * Math.PI / 180 - step * i;
    return { dx: Math.cos(angle) * radius, dy: Math.sin(angle) * radius + 20, half };
  });
  const left = Math.min(...pts.map(p => p.dx - p.half));
  const right = Math.max(...pts.map(p => p.dx + p.half));
  const center = clamp(width - trayX, 8 - left, width - 8 - right);
  const shift = center - (width - trayX);

  // Общая подпись вне трансформируемых кнопок. Она всегда ниже всей дуги.
  const label = el("span", "fan-label");
  label.setAttribute("aria-hidden", "true");
  label.style.top = (Math.ceil(Math.max(...pts.map(p => p.dy + p.half))) + 10) + "px";
  fan.appendChild(label);
  let current = null;
  function showLabel(button, x) {
    current = button;
    label.textContent = button.getAttribute("aria-label");
    const w = label.offsetWidth;
    label.style.left = Math.round(clamp(x - w / 2, 8, width - w - 8)) + "px";
    label.classList.add("visible");
  }
  function hideLabel(button) {
    if (button === current) label.classList.remove("visible");
  }
  items.forEach((it, i) => {
    const { dx, dy } = pts[i];
    const b = el("button", "fan-item" + (it.id === "__me" ? " me" : ""));
    b.style.setProperty("--dx", `${(dx + shift).toFixed(1)}px`);
    b.style.setProperty("--dy", `${dy.toFixed(1)}px`);
    b.style.setProperty("--i", String(Math.abs(i - Math.floor(n / 2))));
    if (it.id === "__me") {
      const portrait = el("img");
      portrait.alt = "";
      portrait.src = av("l");
      b.appendChild(portrait);
      if (S.unread) b.appendChild(el("span", "badge", String(S.unread)));
      b.onclick = () => send({ cmd: "open_chat" });
    } else if (it.id === "__hush") {
      b.innerHTML = ICONS.hush;
      b.onclick = () => send({ cmd: "hush" });
    } else if (it.id === "__net") {
      b.innerHTML = ICONS[it.icon];
      b.onclick = () => send({ cmd: "phone_net", value: S.phone.net === "everywhere" ? "home" : "everywhere" });
    } else if (it.id === "__settings") {
      b.innerHTML = ICONS.gear;
      b.onclick = () => { ST.want = true; send({ cmd: "open_chat" }); };
    } else if (it.id === "__memory") {
      b.innerHTML = ICONS.memory;
      b.onclick = () => { wantMemory = true; send({ cmd: "open_chat" }); };
    } else if (it.module) {
      b.innerHTML = it.svg || ICONS.file;
      b.onclick = () => send({ cmd: "fan_action", module: it.module, action: it.id });
    } else {
      b.innerHTML = ICONS[it.icon];
      if (S.mode === it.id) b.classList.add("active");
      b.onclick = () => send({ cmd: "set_mode", mode: it.id });
    }
    b.setAttribute("aria-label", it.title);
    b.onmouseenter = b.onfocus = () => showLabel(b, center + dx);
    b.onmouseleave = b.onblur = () => hideLabel(b);
    fan.appendChild(b);
  });
}

// ---------------- лента ----------------
const fmtTime = (ts) => new Date(ts * 1000).toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
function fmtDay(ts) {
  const d = new Date(ts * 1000), now = new Date();
  const same = (a, b) => a.toDateString() === b.toDateString();
  if (same(d, now)) return "Сегодня";
  const y = new Date(now); y.setDate(now.getDate() - 1);
  if (same(d, y)) return "Вчера";
  return d.toLocaleDateString("ru-RU", { day: "numeric", month: "long", year: d.getFullYear() === now.getFullYear() ? undefined : "numeric" });
}
const fmtSize = (n) => n < 1024 ? `${n} Б` : n < 1048576 ? `${(n / 1024).toFixed(0)} КБ` : n < 1073741824 ? `${(n / 1048576).toFixed(1)} МБ` : `${(n / 1073741824).toFixed(2)} ГБ`;
// на телефоне файлы приходят с компьютера по запросу (приложение подставляет свой адрес)
const fileUrl = (p) => window.HEATHER_FILE_URL ? window.HEATHER_FILE_URL(p) : "file://" + p.split("/").map(encodeURIComponent).join("/");

function renderAtts(atts) {
  const box = el("div", "atts" + (atts.length === 1 ? " single" : ""));
  for (const a of atts) {
    const url = fileUrl(a.path);
    const kind = (a.mime || "").split("/")[0];
    if (kind === "image") {
      const img = el("img"); img.src = url; img.alt = a.name; img.loading = "lazy";
      img.onclick = () => openLightbox("img", url);
      img.onerror = () => img.replaceWith(goneCard(a));
      box.appendChild(img);
    } else if (kind === "video") {
      const v = el("video"); v.src = url; v.preload = "metadata"; v.muted = true;
      v.onclick = () => openLightbox("video", url);
      box.appendChild(v);
    } else if (kind === "audio") {
      const au = el("audio"); au.src = url; au.controls = true; au.preload = "metadata";
      box.appendChild(au);
    } else {
      const c = el("div", "file-card", `<span class="ico">${ICONS.file}</span><div style="min-width:0"><div class="fn"></div><div class="fs"></div></div>`);
      $(".fn", c).textContent = a.name; $(".fs", c).textContent = `${a.mime || "файл"} · ${fmtSize(a.size || 0)}`;
      c.onclick = () => send({ cmd: "open_file", path: a.path });
      box.appendChild(c);
    }
  }
  return box;
}

// картинки посреди текста: части уже разобраны и проверены демоном ([img:путь|подпись])
function renderParts(parts) {
  const frag = document.createDocumentFragment();
  for (const p of parts) {
    if (typeof p.text === "string") { const d = el("div", "seg"); d.innerHTML = MD.render(p.text); frag.appendChild(d); }
    else frag.appendChild(inlineImg(p));
  }
  return frag;
}

function inlineImg(p) {
  const fig = el("figure", "inline-img");
  const cap = typeof p.caption === "string" ? p.caption.trim() : "";
  if (p.img && typeof p.img.path === "string") {
    const url = fileUrl(p.img.path);
    const img = el("img"); img.src = url; img.alt = cap || "картинка"; img.loading = "lazy"; img.decoding = "async";
    img.onclick = () => openLightbox("img", url);
    img.onerror = () => img.replaceWith(noImg());
    fig.appendChild(img);
  } else fig.appendChild(noImg());
  if (cap) { const fc = el("figcaption"); fc.textContent = cap; fig.appendChild(fc); }
  return fig;
}

function noImg() {
  const c = el("div", "no-img", `<span class="ico">${ICONS.file}</span><span></span>`);
  c.lastChild.textContent = "картинка недоступна";
  return c;
}

// пока ответ пишется, метки не показываются (картинка встанет на место в готовом сообщении)
const hideMarks = (t) => String(t || "").replace(/\[img:[^\]\n]*\]/gi, "").replace(/\[img:[^\]\n]*$/i, "");

function goneCard(a) {
  const c = el("div", "file-card", `<span class="ico">${ICONS.file}</span><div style="min-width:0"><div class="fn"></div><div class="fs">файл удалён (старше двух месяцев)</div></div>`);
  $(".fn", c).textContent = a.name;
  c.style.cursor = "default";
  return c;
}

function msgNode(m) {
  if (m.role === "note") {
    const n = el("div", "note"); n.dataset.id = m.id;
    const inner = el("span", "inner"); inner.textContent = m.text; n.appendChild(inner);
    return n;
  }
  const mine = m.role === "user";
  const node = el("div", `msg ${mine ? "mine" : "her"}${m.source === "initiative" ? " initiative" : ""}${m.source === "followup" ? " followup" : ""}${m.source === "auto" ? " auto" : ""}`);
  node.dataset.id = m.id; node.dataset.role = m.role; node.dataset.ts = m.ts;
  if (!mine) { const face = el("img", "avatar"); face.src = av("s"); node.appendChild(face); }
  const body = el("div", "body");
  const bub = el("div", "bubble-msg");
  if (m.quote) {
    const ref = el("button", "lib-quote");
    ref.textContent = "↩ " + m.quote.text;
    ref.onclick = () => Library.open(m.quote.id);
    bub.appendChild(ref);
  }
  if (m.attachments && m.attachments.length) bub.appendChild(renderAtts(m.attachments));
  const txt = el("div", "txt");
  const spoken = mine && typeof m.source === "string" && m.source.startsWith("voice");
  if (spoken && m.source === "voice_unsure") {
    const u = el("span", "unsure", "[неуверенно]"); u.title = "Whisper не уверен в распознанном — возможны ослышки";
    txt.appendChild(u); txt.appendChild(document.createTextNode(" "));
  }
  if (mine) { txt.appendChild(document.createTextNode(m.text)); txt.style.whiteSpace = "pre-wrap"; }
  else if (Array.isArray(m.parts) && m.parts.length) { txt.replaceChildren(renderParts(m.parts)); bub.classList.add("has-img"); }
  else txt.innerHTML = MD.render(m.text);
  bub.appendChild(txt);
  const meta = el("div", "meta");
  if (spoken) { const mic = el("span", "spoken", "🎙"); mic.title = "сказано голосом (распознано Whisper)"; meta.appendChild(mic); }
  if (!mine && m.source === "auto") meta.appendChild(el("span", "tag", "авторежим"));
  meta.appendChild(document.createTextNode(fmtTime(m.ts)));
  if (mine) {
    const ok = el("span", "got" + (m.delivered || (typeof m.id === "number" && m.id <= S.deliveredUpto) ? " on" : ""), "✓");
    ok.title = "Хизер получила";
    meta.appendChild(ok);
  }
  if (Number.isSafeInteger(m.id) && m.id > 0) Library.controls(meta, m);
  bub.appendChild(meta);
  body.appendChild(bub);
  if (!mine && m.id > 0) body.appendChild(reactNode(m));
  node.appendChild(body);
  return node;
}

function reactNode(m) {
  const r = el("div", "react" + (m.reaction ? " set" : ""));
  const mk = (v, icon, title) => {
    const b = el("button", m.reaction === v ? "on" : "", ICONS[icon]); b.title = title;
    b.onclick = (e) => { e.stopPropagation(); const nv = m.reaction === v ? 0 : v; m.reaction = nv; send({ cmd: "react", id: m.id, value: nv }); r.replaceWith(reactNode(m)); };
    return b;
  };
  r.appendChild(mk(1, "thumbUp", "Хорошо, что написала"));
  r.appendChild(mk(-1, "thumbDown", "Не по делу"));
  return r;
}

function dayDivider(ts) { const d = el("div", "day"); d.appendChild(el("span", "", fmtDay(ts))); d.dataset.day = new Date(ts * 1000).toDateString(); return d; }

function fixTails() {
  // «хвост» (аватар и скруглённый угол) — у последнего сообщения в серии одного автора
  const nodes = [...$("#log").querySelectorAll(".msg")];
  nodes.forEach((n, i) => {
    const next = nodes[i + 1];
    const tail = !next || next.dataset.role !== n.dataset.role || n.nextElementSibling !== next ||
      (next.dataset.ts - n.dataset.ts) > 300;
    n.classList.toggle("tail", tail);
  });
}

const atBottom = () => { const l = $("#log"); return l.scrollHeight - l.scrollTop - l.clientHeight < 60; };
const toBottom = (smooth = true) => { const l = $("#log"); l.style.scrollBehavior = smooth ? "smooth" : "auto"; l.scrollTop = l.scrollHeight; };

// Layout can grow several times in one frame (action update, stream, image).
// Keep the reader's intent separately from the transient distance to the bottom.
let followAutoLog = true;
let logScrollFrame = 0;
function followLog(stuck, smooth = false) {
  if (!S.auto.on) {
    if (stuck) toBottom(smooth);
    return;
  }
  if (!followAutoLog || logScrollFrame) return;
  logScrollFrame = requestAnimationFrame(() => {
    logScrollFrame = 0;
    if (S.auto.on && followAutoLog && S.view === "chat") toBottom(false);
  });
}

function appendMessage(m, { scroll = true } = {}) {
  const log = $("#log");
  const existing = log.querySelector(`[data-id="${m.id}"]`);
  const node = m.type === "card" ? cardNode(m) : msgNode(m);
  const stick = scroll && atBottom();
  if (existing) { existing.replaceWith(node); fixTails(); if (scroll) followLog(stick); return; }
  const day = new Date(m.ts * 1000).toDateString();
  if (S.lastDay !== day) { log.appendChild(dayDivider(m.ts)); S.lastDay = day; }
  log.appendChild(node);
  if (S.oldestId == null && typeof m.id === "number") S.oldestId = m.id;
  fixTails();
  if (scroll) followLog(stick || m.role === "user", true);
}

// журнал действий авторежима: одна строка — один её инструмент. Сначала действие (▸), потом
// отметка: ✓ готово или ✕ и первая строка ошибки.
function actionNode(a) {
  const state = a.ok === false ? " err" : a.ok ? " done" : " run";
  const n = el("div", "action" + state);
  n.dataset.aid = a.id;
  n.title = fmtTime(a.ts);
  n.appendChild(el("span", "mark", a.ok === false ? "✕" : a.ok ? "✓" : "▸"));
  const t = el("span", "txt"); t.textContent = a.text || ""; n.appendChild(t);
  if (a.note) { const e = el("span", "note"); e.textContent = a.note; n.appendChild(e); }
  return n;
}

function appendAction(a) {
  const log = $("#log");
  const full = { ...(S.actionById[a.id] || {}), ...a };
  S.actionById[a.id] = full;
  const have = log.querySelector(`.action[data-aid="${a.id}"]`);
  const stick = atBottom();
  if (have) { have.replaceWith(actionNode(full)); followLog(stick); return; }
  const day = new Date(full.ts * 1000).toDateString();
  if (S.lastDay !== day) { log.appendChild(dayDivider(full.ts)); S.lastDay = day; }
  log.appendChild(actionNode(full));
  followLog(stick);
}

function setHistory(msgs, actions = []) {
  const log = $("#log");
  followAutoLog = true;
  log.innerHTML = '<div id="log-top"></div>';
  S.lastDay = null; S.oldestId = null;
  // журнал действий встает по времени между сообщениями
  const acts = [...actions].sort((x, y) => x.ts - y.ts);
  S.actionById = {};
  let ai = 0;
  const flush = (until) => {
    while (ai < acts.length && (until == null || acts[ai].ts <= until)) {
      const a = acts[ai++];
      S.actionById[a.id] = a;
      const day = new Date(a.ts * 1000).toDateString();
      if (S.lastDay !== day) { log.appendChild(dayDivider(a.ts)); S.lastDay = day; }
      log.appendChild(actionNode(a));
    }
  };
  msgs.forEach((m) => { flush(m.ts); appendMessage(m, { scroll: false }); });
  flush(null);
  const firstReal = msgs.find((x) => typeof x.id === "number");
  S.oldestId = firstReal ? firstReal.id : null;
  S.hasOlder = msgs.length >= 40;
  requestAnimationFrame(() => toBottom(false));
}

function prependOlder(msgs) {
  S.loadingOlder = false;
  if (!msgs.length) { S.hasOlder = false; $("#log-top").textContent = "начало переписки"; return; }
  const log = $("#log");
  const h0 = log.scrollHeight, top0 = log.scrollTop;
  const frag = document.createDocumentFragment();
  let lastDay = null;
  msgs.forEach((m) => {
    const day = new Date(m.ts * 1000).toDateString();
    if (day !== lastDay) { frag.appendChild(dayDivider(m.ts)); lastDay = day; }
    frag.appendChild(m.type === "card" ? cardNode(m) : msgNode(m));
  });
  // разделитель дня первого старого блока может совпасть с уже показанным — убрать дубль
  const firstShownDay = log.querySelector(".day");
  if (firstShownDay && firstShownDay.dataset.day === lastDay) firstShownDay.remove();
  $("#log-top").after(frag);
  S.oldestId = msgs[0].id;
  fixTails();
  log.style.scrollBehavior = "auto";
  log.scrollTop = top0 + (log.scrollHeight - h0);
}

// ---------------- поток ответа ----------------
let streamNode = null;
function streamDelta(id, text) {
  const log = $("#log");
  const stick = atBottom();
  if (!streamNode || streamNode.dataset.sid !== String(id)) {
    if (streamNode) streamNode.remove();
    streamNode = msgNode({ id: -1, role: "heather", text: "", ts: Date.now() / 1000, attachments: [] });
    streamNode.dataset.sid = String(id);
    streamNode.classList.add("typing");
    const day = new Date().toDateString();
    if (S.lastDay !== day) { log.appendChild(dayDivider(Date.now() / 1000)); S.lastDay = day; }
    log.appendChild(streamNode);
  }
  $(".txt", streamNode).innerHTML = MD.render(hideMarks(text));
  fixTails();
  followLog(stick);
}
function streamEnd() { if (streamNode) { streamNode.remove(); streamNode = null; } }

// ---------------- карточки (разрешения, заявки модулей) ----------------
function cardNode(c) {
  const n = el("div", "card" + (c.decided ? " done" : ""));
  n.dataset.id = c.id;
  n.appendChild(el("div", "title")).textContent = c.title;
  if (c.text) { const p = el("div"); p.style.whiteSpace = "pre-wrap"; p.textContent = c.text; n.appendChild(p); }
  if (c.detail) { const pre = el("pre"); pre.textContent = c.detail; n.appendChild(pre); }
  const act = el("div", "actions");
  const yes = el("button", "yes"); yes.textContent = c.yes || "Разрешить";
  const no = el("button"); no.textContent = c.no || "Нет";
  yes.onclick = () => { send({ cmd: "card", id: c.id, allow: true }); n.classList.add("done"); };
  no.onclick = () => { send({ cmd: "card", id: c.id, allow: false }); n.classList.add("done"); };
  act.append(yes, no); n.appendChild(act);
  if (c.decided) n.appendChild(el("div", "verdict")).textContent = c.decided;
  return n;
}

// ---------------- вложения ----------------
let tokenSeq = 0;
const cancelledUploads = new Set();
let sendingDraft = null, unconfirmedDraft = null;
const newToken = () => `t${Date.now()}_${tokenSeq++}`;

function addPendingPlaceholder(token, name) {
  S.pending.push({ token, att: null, name });
  renderPending();
}
function renderPending() {
  const box = $("#pending");
  box.innerHTML = "";
  for (const p of S.pending) {
    const chip = el("div", "chip" + (p.att ? "" : " loading"));
    const kind = p.att && !p.att.localUpload ? (p.att.mime || "").split("/")[0] : "";
    if (kind === "image") { const i = el("img"); i.src = fileUrl(p.att.path); chip.appendChild(i); }
    else if (kind === "video") { const v = el("video"); v.src = fileUrl(p.att.path); v.muted = true; v.preload = "metadata"; chip.appendChild(v); }
    else { const nm = el("div", "nm"); nm.textContent = p.name || (p.att && p.att.name) || "файл"; chip.appendChild(nm); }
    const rm = el("button", "rm", ICONS.x);
    rm.onclick = () => {
      if (!p.att) {
        cancelledUploads.add(p.token);
        if (cancelledUploads.size > 512) cancelledUploads.delete(cancelledUploads.values().next().value);
      }
      S.pending = S.pending.filter((x) => x !== p);
      renderPending();
    };
    chip.appendChild(rm);
    box.appendChild(chip);
  }
  updateSend();
  saveDraft();
  reportRects();
}

function readAsBase64(file) {
  return new Promise((res, rej) => {
    const r = new FileReader();
    r.onload = () => res(String(r.result).split(",")[1] || "");
    r.onerror = () => rej(r.error);
    r.readAsDataURL(file);
  });
}

async function takeFiles(files) {
  for (const f of files) {
    if (f.size > 512 * 1024 * 1024) { note(`«${f.name}» больше 512 МБ — перетащи его из файлового менеджера, тогда я возьму его по пути.`); continue; }
    const token = newToken();
    addPendingPlaceholder(token, f.name);
    try {
      const b64 = await readAsBase64(f);
      if (cancelledUploads.delete(token)) continue;
      send({ cmd: "attach_data", token, name: f.name || "вставка", mime: f.type || "", b64 });
    } catch (e) {
      S.pending = S.pending.filter((p) => p.token !== token); renderPending();
      note(`Не получилось прочитать «${f.name}».`);
    }
  }
}

function uriList(dt) {
  const raw = dt.getData("text/uri-list") || "";
  return raw.split(/\r?\n/).map((s) => s.trim()).filter((s) => s && !s.startsWith("#") && s.startsWith("file://"));
}

// ---------------- отправка ----------------
function updateSend() {
  const ready = S.pending.every((p) => p.att);
  const has = $("#input").value.trim() || S.pending.length;
  $("#btn-send").disabled = !!sendingDraft || !(has && ready);
}

function draftResult(m) {
  const sent = sendingDraft;
  if (!sent || sent.id !== m.draft) return;
  clearTimeout(sent.timer);
  sendingDraft = null;
  const input = $("#input");
  unconfirmedDraft = m.ok ? null : sent;
  if (m.ok) {
    if (input.value === sent.value) input.value = "";
    S.pending = S.pending.filter(p => !sent.files.includes(p));
  } else {
    note("Доставка не подтверждена. Черновик сохранён. Перед повтором проверь историю.");
  }
  autosize(); renderPending();
}

function saveDraft() {
  if (!S.isPhone || !window.HeatherNative?.saveDraft) return;
  const pending = S.pending.filter(p => p.att);
  window.HeatherNative.saveDraft(JSON.stringify({value: $("#input").value, pending, quote: S.quote}));
}

function submit() {
  if (sendingDraft) return;
  const input = $("#input");
  const text = input.value.trim();
  if (!text && !S.pending.length) return;
  if (!S.pending.every((p) => p.att)) return;
  const message = { cmd: "send", text, attachments: S.pending.map((p) => p.att) };
  if (S.quote) message.quote = S.quote.id;
  if (S.isPhone && window.HeatherNative?.enqueue) {
    if (!window.HeatherNative.enqueue(JSON.stringify({...message, draft: window.crypto?.randomUUID?.() || newToken()}))) {
      note("Не удалось сохранить в очередь. Проверь размер сообщения и свободное место.");
      return;
    }
    input.value = "";
    S.pending = [];
    Library.reply(null);
    autosize(); renderPending();
    return;
  }
  if (S.isPhone) {
    const signature = JSON.stringify(message);
    const id = unconfirmedDraft?.signature === signature ? unconfirmedDraft.id
      : (window.crypto?.randomUUID?.() || newToken());
    sendingDraft = { id, signature, value: input.value, files: [...S.pending],
      timer: setTimeout(() => draftResult({draft: id, ok: false}), 20000) };
    updateSend();
    send({ ...message, draft: id });
    return;
  }
  send(message);
  if (S.quote) Library.reply(null);
  input.value = ""; autosize();
  S.pending = []; renderPending();
}

function autosize() {
  const t = $("#input");
  t.style.height = "auto";
  t.style.height = Math.min(180, t.scrollHeight + 2) + "px";
  updateSend();
}

function note(text) { appendMessage({ id: `n${Date.now()}`, role: "note", text, ts: Date.now() / 1000 }); }

// ---------------- просмотр ----------------
function openLightbox(kind, url) {
  const lb = $("#lightbox");
  lb.innerHTML = "";
  const m = el(kind === "img" ? "img" : "video");
  m.src = url;
  if (kind === "video") { m.controls = true; m.autoplay = true; m.onclick = (e) => e.stopPropagation(); }
  lb.appendChild(m);
  lb.hidden = false;
  reportRects();
}
function closeLightbox() {
  const lb = $("#lightbox");
  if (lb.hidden) return;
  lb.querySelector("video")?.pause();
  lb.hidden = true;
  lb.replaceChildren();
  reportRects();
}

// ---------------- вид ----------------
let closeTimer = 0;
function syncChatActivity() {
  const b = document.body;
  const active = S.view === "chat" && !document.hidden && !b.classList.contains("closing");
  b.classList.toggle("chat-active", active);
  if (!active) closeAutoDetails();
  renderAutoTimer();
}

function setView(view, pinned) {
  if (view !== "chat") { Library.hide(); Activity.hide(); }
  if (closeTimer) { clearTimeout(closeTimer); closeTimer = 0; }   // открыли снова во время «ухода»
  const prev = S.view;
  S.view = view;
  if (pinned != null) S.pinned = pinned;
  const b = document.body;
  b.classList.remove("view-hidden", "view-fan", "view-chat", "view-bubble", "closing");
  b.classList.add("view-" + view);
  b.classList.toggle("popup", (view === "fan" || view === "chat") && !S.pinned);
  $("#btn-pin").innerHTML = S.pinned ? ICONS.pinned : ICONS.pin;
  $("#btn-pin").classList.toggle("on", S.pinned);
  if (view === "fan") buildFan();
  if (view === "chat") {
    if (wantMemory) {
      wantMemory = false;
      if (ST.open) closeSettings();
      MemoryMap.show();
    } else if (ST.want) { ST.want = false; openSettings(); }
    else if (prev !== "chat" && ST.open) closeSettings();      // чат открывается лентой
    if (prev !== "chat") { followAutoLog = true; requestAnimationFrame(() => toBottom(false)); }
    if (MUS.st) fitMarquee(false);
    if (!MemoryMap.isOpen()) setTimeout(() => $("#input").focus(), 60);
  }
  if (view !== "chat") { MemoryMap.hide(); closeLightbox(); }
  syncChatActivity();
  reportRects();
}

// закрытие с анимацией: показываем «уход», потом говорим демону убрать окно
function closeView() {
  Activity.hide();
  if (S.view === "hidden") { send({ cmd: "hidden" }); return; }
  MemoryMap.hide();
  document.body.classList.add("closing");
  document.body.classList.remove("view-fan", "view-chat", "view-bubble", "popup");
  syncChatActivity();
  closeLightbox();
  if (closeTimer) clearTimeout(closeTimer);
  closeTimer = setTimeout(() => { closeTimer = 0; S.view = "hidden"; document.body.classList.remove("closing"); document.body.classList.add("view-hidden"); send({ cmd: "hidden" }); }, 230);
}

// области, где окно принимает клики (вне их клики проходят к окнам под ним)
function reportRects() {
  requestAnimationFrame(() => {
    const rects = [];
    const add = (node) => { if (!node) return; const r = node.getBoundingClientRect(); if (r.width && r.height) rects.push([Math.floor(r.left) - 2, Math.floor(r.top) - 2, Math.ceil(r.width) + 4, Math.ceil(r.height) + 4]); };
    if (!$("#lightbox").hidden) rects.push([0, 0, window.innerWidth, window.innerHeight]);
    else if (S.view === "chat") { add($("#chat")); if (!MemoryMap.isOpen() && document.body.classList.contains("music-on")) add($("#player")); }
    else if (S.view === "bubble") add($("#bubble"));
    else if (S.view === "fan") document.querySelectorAll(".fan-item").forEach(add);
    send({ cmd: "input_rects", rects, full: (S.view === "fan" || S.view === "chat") && !S.pinned });
  });
}

// ---------------- цвета ----------------
function lum(hex) {
  const m = hex.replace("#", "").match(/.{2}/g); if (!m) return 0;
  const [r, g, b] = m.map((x) => { const c = parseInt(x, 16) / 255; return c <= .03928 ? c / 12.92 : Math.pow((c + .055) / 1.055, 2.4); });
  return .2126 * r + .7152 * g + .0722 * b;
}
function hexA(hex, a) {
  const m = hex.replace("#", "").match(/.{2}/g); if (!m) return hex;
  const [r, g, b] = m.map((x) => parseInt(x, 16));
  return `rgba(${r}, ${g}, ${b}, ${a})`;
}
function applyColors(c) {
  if (!c) return;
  const r = document.documentElement.style;
  const bg = c.background || "#0d0d12", fg = c.foreground || "#bfcef1";
  const accent = c.color5 || "#6a8ad1", accent2 = c.color1 || "#42527b";
  r.setProperty("--bg", bg);
  r.setProperty("--fg", fg);
  r.setProperty("--accent", accent);
  r.setProperty("--accent-2", accent2);
  r.setProperty("--accent-fg", lum(accent) > .35 ? bg : "#ffffff");
  r.setProperty("--muted", c.color8 || "#8590a8");
  r.setProperty("--panel", hexA(bg, .93));
  r.setProperty("--line", hexA(fg, .10));
  r.setProperty("--mine", hexA(accent, .22));
}

// ---------------- приём от демона ----------------
const H = {
  receive(msg) {
    try { handle(msg); } catch (e) { console.log("[heather] ошибка обработки", msg && msg.type, e); }
  },
};
window.H = H;

function usageLine(m) {
  const usage = $("#status-usage");
  const text = S.isPhone && Number.isSafeInteger(m.session_tokens)
    ? "Сессия · " + m.session_tokens.toLocaleString("ru")
    : m.text || "";
  usage.textContent = text;
  usage.title = S.isPhone ? "Токенов в контексте текущей сессии" : m.tip || "";
  usage.hidden = !text;
}

function handle(m) {
  switch (m.type) {
    case "init":
      if (S.isPhone) usageLine(m);
      S.avatar = m.avatar; S.avatars = m.avatars || null; S.mode = m.mode; S.unread = m.unread || 0; S.fanExtra = m.fan_extra || [];
      setListen(m.listen || "off");
      updateAuto(m.auto || {});
      document.querySelectorAll("img.avatar").forEach((i) => { i.src = av(i.closest(".msg") ? "s" : "m"); });
      if (m.tray_x) document.documentElement.style.setProperty("--tray-x", m.tray_x + "px");
      applyColors(m.colors);
      setHistory(m.history || [], m.actions || []);
      setStatus(m.status, !!m.busy);
      renderAuto();
      break;
    case "activity": Activity.render(m); break;
    case "library": Library.render(m); break;
    case "favorite": Library.change(m); break;
    case "colors": applyColors(m.colors); break;
    case "view": setView(m.view, m.pinned); break;
    case "close": closeView(); break;
    case "mode": S.mode = m.mode; if (S.view === "fan") buildFan(); break;
    case "unread": S.unread = m.count; if (S.view === "fan") buildFan(); break;
    case "fan_extra": S.fanExtra = m.items || []; if (S.view === "fan") buildFan(); break;
    case "message":
      if (m.message.source !== "reminder") streamEnd();
      appendMessage(m.message);
      break;
    case "remove": { const n = $(`#log [data-id="${m.id}"]`); if (n) n.remove(); fixTails(); break; }
    case "card":
      if (!S.isPhone && !m.card.decided) Activity.hide();
      appendMessage({ ...m.card, type: "card" });
      break;
    case "delta": streamDelta(m.id, m.text); break;
    case "stream_end": streamEnd(); break;
    case "status": setStatus(m.text, m.busy); break;
    case "usage": usageLine(m); break;
    case "older": prependOlder(m.messages || []); break;
    case "draft_result": draftResult(m); break;
    case "attachment": {
      if (cancelledUploads.has(m.token) || cancelledUploads.has(String(m.token).replace(/_\d+$/, ""))) break;
      const p = S.pending.find((x) => x.token === m.token);
      if (m.att) {
        if (p) p.att = m.att; else S.pending.push({ token: m.token, att: m.att, name: m.att.name });
      } else {
        S.pending = S.pending.filter((x) => x.token !== m.token);
        if (m.error) note(m.error);
      }
      renderPending();
      break;
    }
    case "bubble": {
      const b = $("#bubble");
      $(".bubble-text", b).textContent = m.text;
      $(".time", b).textContent = fmtTime(m.ts);
      $(".count", b).textContent = m.count > 1 ? `ещё ${m.count - 1}` : "";
      break;
    }
    case "note": note(m.text); break;
    case "listen": setListen(m.state); break;
    case "delivered": markDelivered(m.upto); break;
    case "focus_input": $("#input").focus(); break;
    case "phone_state": S.phone = m; if (S.view === "fan") buildFan(); break;
    case "pair": if (ST.open) stPair(m); else showPair(m); break;
    case "settings": ST.data = m; if (ST.open) renderSettings(); break;
    case "settings_saved": stSaved(m); break;
    case "settings_open": if (S.view === "chat") openSettings(); else ST.want = true; break;
    case "memory_graph": case "memory_detail": case "memory_reset":
    case "memory_link_reviewed": MemoryMap.receive(m); break;
    case "auto": updateAuto(m); renderAuto(); break;
    case "action": if (m.action) appendAction(m.action); break;
    case "music": musicState(m.state); break;
    case "music_result": musicResult(m); break;
    case "voice_volume": VOL.voice = Number.isFinite(m.value) ? m.value : null; if (MUS.st) renderMusic(); break;
  }
}

// QR сопряжения: только в этом окне, не в ленте (не сохраняется). Клик — убрать.
function showPair(m) {
  const old = $("#pair"); if (old) old.remove();
  const box = el("div", "pair"); box.id = "pair";
  if (m.svg) { const img = el("img"); img.alt = "QR"; img.src = "data:image/svg+xml;base64," + btoa(unescape(encodeURIComponent(m.svg))); box.appendChild(img); }
  const t = el("div", "pair-text");
  t.textContent = `Открой «Хизер» на телефоне и наведи камеру на код. Или введи вручную: ${m.code} (компьютер ${m.host}:${m.port}). Отпечаток: ${m.fp}… Код одноразовый, действует ${m.ttl_min} минут.`;
  box.appendChild(t);
  box.onclick = () => box.remove();
  $("#log").appendChild(box);
  toBottom();
  setTimeout(() => box.remove(), m.ttl_min * 60000);
}

function setListen(state) {
  S.listen = state || "off";
  const box = $("#listen");
  const on = S.listen !== "off" && LISTEN_TEXT[S.listen];
  box.hidden = !on;
  if (on) {
    box.className = "listen " + S.listen;
    box.innerHTML = ICONS.mic;
    box.appendChild(el("span", "", MD.esc(LISTEN_TEXT[S.listen])));
  }
}

function markDelivered(upto) {
  S.deliveredUpto = Math.max(S.deliveredUpto, upto || 0);
  document.querySelectorAll('#log .msg.mine').forEach((n) => {
    const id = Number(n.dataset.id);
    if (id > 0 && id <= S.deliveredUpto) { const g = n.querySelector(".got"); if (g) g.classList.add("on"); }
  });
}

function setStatus(text, busy) {
  const s = $("#status");
  const value = typeof text === "string" ? text.trim() : "";
  const label = value === "рядом" ? "" : value;
  if (s.textContent !== label) s.textContent = label;
  s.hidden = !label;
  s.classList.toggle("busy", !!busy);
  S.busy = !!busy;
}

// ---------------- авторежим ----------------
function updateAuto(update) {
  const starting = update.on && !S.auto.on;
  S.auto = { ...S.auto, ...update };
  if (starting) { followAutoLog = true; followLog(true); }
  const millis = Number.isFinite(update.next_ms) ? update.next_ms : update.next_in * 1000;
  if (Number.isFinite(millis)) {
    S.autoDeadline = performance.now() + Math.max(0, millis);
    S.autoCheckAt = Date.now() + Math.max(0, millis);
  }
}

function closeAutoDetails() {
  const details = $("#auto-details");
  if (!details.open) return false;
  details.open = false;
  return true;
}

function measureAutoDetail() {
  const clip = $("#auto-detail-clip");
  const text = $("#auto-detail-text");
  const distance = text.scrollWidth - clip.clientWidth;
  const scrolls = clip.clientWidth > 0 && distance > 1;
  if (scrolls) {
    text.style.setProperty("--auto-scroll-distance", `-${distance}px`);
    text.style.setProperty("--auto-scroll-duration", `${Math.max(3, distance / 22 + 1)}s`);
  }
  text.classList.toggle("scrolls", scrolls);
}

let autoClock = 0;
function renderAutoTimer() {
  clearTimeout(autoClock);
  autoClock = 0;
  const a = S.auto;
  const timer = $("#auto-timer");
  const remaining = S.autoDeadline - performance.now();
  const left = Math.max(0, Math.ceil(remaining / 1000));
  const show = a.on && !a.running && (!a.paused || left > 0);
  timer.hidden = !show;
  if (!show) return;
  const absolute = a.paused && left > 30;
  const time = absolute ? new Date(S.autoCheckAt).toLocaleTimeString("ru-RU", {
    hour: "2-digit", minute: "2-digit", second: "2-digit",
  }) : "";
  const label = absolute ? `в ${time}` : `${left} с`;
  if (timer.textContent !== label) timer.textContent = label;
  timer.title = absolute ? `Следующая проверка в ${time}` :
    `${a.paused ? "Следующая проверка" : "Следующий шаг"} через ${left} с`;
  if (!document.body.classList.contains("chat-active") || remaining <= 0) return;
  const wait = absolute ? remaining - 30_000 : remaining - (left - 1) * 1000;
  autoClock = setTimeout(renderAutoTimer, wait + 1);
}

function renderAutoStatus() {
  const a = S.auto;
  $("#auto-status").hidden = !a.on;
  const details = $("#auto-details");
  const phase = a.study ? "Самообучение · " + (a.study_phase ||
    (a.running ? "выполняю шаг" : a.paused ? "ожидаю" : "следующий шаг")) :
    a.waiting ? "Авторежим" : a.paused ? "Авторежим · пауза" : `Авторежим · шаг ${a.step + (a.running ? 0 : 1)}`;
  if (a.on && $("#auto-phase").textContent !== phase) $("#auto-phase").textContent = phase;
  const parts = a.study ? [a.paused, a.study_status, a.study_direction] : [a.paused];
  const detail = a.on ? [...new Set(parts.filter(Boolean))].join(" · ") : "";
  details.hidden = !detail;
  if (!detail) closeAutoDetails();
  const text = $("#auto-detail-text");
  if (text.textContent !== detail) {
    text.textContent = detail;
    $("#auto-detail-full").textContent = detail;
    measureAutoDetail();
  }
  renderAutoTimer();
}
function renderAuto() {
  const b = $("#btn-auto");
  if (b && !S.isPhone) {
    b.classList.toggle("on", !!S.auto.on);
    b.title = (S.auto.on ? "Авторежим включён — нажми, чтобы остановить" : "Авторежим: она сама ведёт дело по шагам")
      + " (правой кнопкой — снимок области экрана)";
  }
  if (S.view === "fan") buildFan();
  renderAutoStatus();
}

// ---------------- плеер под чатом ----------------
// Состояние приходит от демона (now.json модуля music-player): {type: "music", state|null}.
// Кнопка — сразу видимая реакция (оптимистично), команда уходит демону; пока нет ответа,
// вторая команда не уходит. Ответ {type: "music_result", op, ok, error, busy?}.
const MUS = {
  st: null,             // последнее состояние от демона; null — панель скрыта
  key: "",              // что сейчас в бегущей строке (смена — новая дорожка)
  fitW: 0,              // ширина строки, под которую посчитана прокрутка
  inflight: null,       // команда, ждущая ответа
  optim: {},            // что показываем поверх состояния, пока она выполняется
  guard: 0,
  lastPos: null,
  lastErr: undefined,   // load_error, уже виденный (первый после загрузки страницы — старый, без тоста)
  vol: null, volUntil: 0, volShowUntil: 0, volTimer: 0,
  wheelAcc: 0, wheelT: 0,
  toastTimer: 0,
  icon: "",
};

function trackText(v) {
  const a = v.artist || "", t = v.title || "";
  if (!a) return t || "что-то играет";
  if (!t) return a;
  return t.toLowerCase().includes(a.toLowerCase()) ? t : `${a} — ${t}`;   // «Tycho - Dive» без второго «Tycho»
}

const fmtDur = (sec) => {
  sec = Math.max(0, Math.floor(sec || 0));
  const h = Math.floor(sec / 3600), m = Math.floor(sec / 60) % 60, s = String(sec % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${s}` : `${m}:${s}`;
};

function setMarquee(text) {
  const box = $("#player .pl-track");
  const m = el("div", "pl-marquee");
  const a = el("span"); a.textContent = text;
  m.appendChild(a);
  box.replaceChildren(m);          // новый узел — анимация начинается сначала
  fitMarquee(true);
}

// Влезает — стоит; нет — две копии подряд, и лента едет на ширину одной копии по кругу.
function fitMarquee(force) {
  requestAnimationFrame(() => {
    const box = $("#player .pl-track"), m = box.firstElementChild;
    if (!m || !box.clientWidth) return;
    if (!force && box.clientWidth === MUS.fitW) return;
    MUS.fitW = box.clientWidth;
    m.classList.remove("run");
    while (m.children.length > 1) m.lastElementChild.remove();
    const a = m.firstElementChild;
    const over = a.getBoundingClientRect().width > box.clientWidth + 1;
    box.classList.toggle("over", over);
    if (!over) return;
    const b = a.cloneNode(true); b.setAttribute("aria-hidden", "true");
    m.appendChild(b);
    m.classList.add("run");
    const shift = a.getBoundingClientRect().width;            // с отступом до второй копии
    m.style.setProperty("--shift", `${shift.toFixed(1)}px`);
    m.style.setProperty("--dur", `${Math.max(6, shift / 30).toFixed(2)}s`);   // ~30 px/с
  });
}

function musicState(st) {
  if (st && st.load_error && MUS.lastErr !== undefined && st.load_error !== MUS.lastErr) musicToast(st.load_error);
  if (st) MUS.lastErr = st.load_error;
  MUS.st = st || null;
  renderMusic();
}

function renderMusic() {
  const p = $("#player"), body = document.body;
  const on = !!MUS.st, was = body.classList.contains("music-on");
  if (on !== was) {
    const stick = S.view === "chat" && atBottom();
    body.classList.toggle("music-on", on);            // чат уступает место плашке (или забирает)
    if (stick) requestAnimationFrame(() => toBottom(false));
    reportRects();
    setTimeout(reportRects, 300);                       // после анимации плашки
  }
  if (!on) { MUS.lastPos = null; return; }
  const v = { ...MUS.st, ...MUS.optim };
  const now = Date.now();
  if (MUS.vol != null && now < MUS.volUntil) v.volume = MUS.vol;

  const waiting = v.playing === false;
  const text = waiting ? "Радио ждёт следующую дорожку" : trackText(v);
  if (text !== MUS.key) { MUS.key = text; MUS.lastPos = null; setMarquee(text); }
  const extra = [v.radio ? "радио" : "", v.sleep_minutes_left != null ? `уснёт через ${v.sleep_minutes_left} мин` : "",
                 v.volume != null ? `громкость ${v.volume} (колесо мыши)` : ""].filter(Boolean).join(" · ");
  $(".pl-main", p).title = [text, v.why, v.radio_note, extra].filter(Boolean).join("\n");
  p.classList.toggle("paused", !!v.paused);
  p.classList.toggle("loading", !!v.loading);

  // пауза не по кнопке: модуль продолжит сам, ⏯ — продолжить сейчас
  const why = !v.paused ? "" : v.voice_paused ? "пауза: разговор" : v.auto_paused ? "пауза: твой звук" : "";
  p.classList.toggle("held", !!why);
  const play = $('[data-act="play"]', p);
  const icon = waiting || v.paused ? "play" : "pause";
  if (MUS.icon !== icon) { MUS.icon = icon; play.innerHTML = ICONS[icon]; }
  play.title = waiting ? "Включить готовый трек"
    : !v.paused ? "Пауза" : why ? `Продолжить (сейчас ${why}; продолжится и сама)` : "Продолжить";
  const like = $('[data-act="like"]', p), dis = $('[data-act="dislike"]', p);
  like.classList.toggle("on", v.my_signal === "like");
  dis.classList.toggle("on", v.my_signal === "dislike");
  like.title = v.my_signal === "like" ? "Уже отмечено: зашло" : "Зашло";
  dis.title = v.my_signal === "dislike" ? "Уже отмечено: не зашло" : "Не зашло";
  const prev = $('[data-act="prev"]', p), next = $('[data-act="next"]', p);
  prev.classList.toggle("dim", !v.has_prev);
  next.classList.toggle("dim", v.queue_length === 0 && !v.radio);
  next.title = v.queue_length === 0 ? (v.radio ? "Следующая из готового запаса" : "Следующая (очередь пуста)") : "Следующая";
  const switching = !!v.loading;
  prev.classList.toggle("wait", switching && MUS.inflight !== "next");
  next.classList.toggle("wait", switching && MUS.inflight !== "prev");

  const fill = $(".pl-fill", p), pos = v.position || 0, dur = v.duration;
  $(".pl-bar", p).style.visibility = (dur && !waiting) || switching ? "" : "hidden";
  // Плавно — только обычный ход той же дорожки. scaleX не требует перерасчёта ширины.
  const smooth = dur && !waiting && !v.paused && MUS.lastPos != null
    && pos > MUS.lastPos && pos - MUS.lastPos < 3;
  fill.classList.toggle("smooth", !!smooth);
  const fraction = dur && !waiting ? Math.min(1, Math.max(0, pos / dur)) : 0;
  fill.style.transform = `scaleX(${fraction.toFixed(4)})`;
  MUS.lastPos = pos;
  renderVols(v);
  const time = $(".pl-time", p);
  if (now < MUS.volShowUntil && v.volume != null) time.textContent = `громкость ${v.volume}`;
  else if (switching) time.textContent = waiting ? "ищу трек…" : "переключаю…";
  else if (waiting) time.textContent = v.radio_retry_seconds
    ? `попытка через ${v.radio_retry_seconds} с` : "подбор трека…";
  else if (why) time.textContent = why;
  else time.textContent = dur ? `${fmtDur(pos)} / ${fmtDur(dur)}` : fmtDur(pos);
}

function musicCmd(op, optim) {
  if (MUS.inflight || !MUS.st) return;          // одна команда за раз
  MUS.inflight = op; MUS.optim = optim || {};
  send({ cmd: "music", op });
  clearTimeout(MUS.guard);
  MUS.guard = setTimeout(() => { MUS.inflight = null; MUS.optim = {}; renderMusic(); }, 8000);  // ответа нет — вернуть как было
  renderMusic();
}

function musicResult(m) {
  const op = String(m.op || "");
  if (!m.ok && !m.busy) musicToast(m.error || "не получилось");
  if (op.startsWith("volume=") || op.startsWith("duck_level=")) return;   // ползунки — без «команды в полёте»
  if (MUS.inflight === op) { clearTimeout(MUS.guard); MUS.inflight = null; MUS.optim = {}; }
  renderMusic();
}

function musicToast(text) {
  const t = $("#player .pl-toast");
  let s = String(text || "").trim();
  if (s.length > 1 && s[0] !== s[0].toLowerCase() && s[1] === s[1].toLowerCase()) s = s[0].toLowerCase() + s.slice(1);
  const span = el("span"); span.textContent = `не получилось: ${s}`;
  t.replaceChildren(span); t.title = span.textContent;
  t.classList.add("on");
  clearTimeout(MUS.toastTimer);
  MUS.toastTimer = setTimeout(() => t.classList.remove("on"), 5000);
}

function musicAct(act) {
  const v = { ...(MUS.st || {}), ...MUS.optim };
  if (act === "play" && v.playing === false) musicCmd("next", { loading: true });
  else if (act === "play") musicCmd(v.paused ? "resume" : "pause", { paused: !v.paused, auto_paused: false, voice_paused: false });
  else if (act === "prev") musicCmd("prev", { loading: true });
  else if (act === "next") musicCmd("next", { loading: true });
  else if (act === "like" && v.my_signal !== "like") musicCmd("like", { my_signal: "like" });
  else if (act === "dislike" && v.my_signal !== "dislike") musicCmd("dislike", { my_signal: "dislike" });
}

// ---------------- ползунки громкости ----------------
// Музыка (0–80, как колесо), её голос (0–100 %, настройка демона) и музыка на фоне её голоса
// (0–100 % от громкости, настройка модуля). Пока тянешь — значение каждые 150 мс и последнее
// при отпускании; до ответа показываем то, что тянешь (hold), чтобы ползунок не прыгал.
const VOL = {
  voice: null,          // громкость её голоса от демона ({type: "voice_volume"})
  drag: null,           // ползунок, который сейчас тянут (его значение не перезаписываем)
  hold: {},             // kind → {value, until}
  last: {}, trail: {},  // когда ушло последнее значение / отложенная отправка
};
const VOL_TITLES = {
  music: (n) => `Громкость музыки: ${n} (колесо мыши над панелью — тоже она)`,
  voice: (n) => `Громкость моего голоса: ${n} %`,
  duck: (n) => `Музыка, пока я говорю: ${n} % от громкости`,
};

function volSend(kind, n) {
  VOL.last[kind] = Date.now();
  if (kind === "music") {
    MUS.vol = n; MUS.volUntil = Date.now() + 2500;
    send({ cmd: "music", op: `volume=${n}` });
  } else if (kind === "duck") send({ cmd: "music", op: `duck_level=${n}` });
  else send({ cmd: "voice_volume", value: n });
}

function volInput(kind, input, final) {
  const n = Math.round(Number(input.value));
  if (!Number.isFinite(n)) return;
  VOL.hold[kind] = { value: n, until: Date.now() + 2500 };
  paintVol(input.closest(".pl-vol"), n);
  clearTimeout(VOL.trail[kind]);
  if (final || Date.now() - (VOL.last[kind] || 0) >= 150) volSend(kind, n);
  else VOL.trail[kind] = setTimeout(() => volSend(kind, n), 150);
}

function paintVol(lab, n) {
  const input = $("input", lab), max = Number(input.max) || 100;
  input.style.setProperty("--p", `${Math.max(0, Math.min(100, (n / max) * 100)).toFixed(1)}%`);
  $(".pl-vv", lab).textContent = String(n);
  lab.title = VOL_TITLES[lab.dataset.vol](n);
}

function renderVols(v) {
  const now = Date.now();
  for (const lab of document.querySelectorAll("#player .pl-vol")) {
    const kind = lab.dataset.vol, input = $("input", lab);
    let n = kind === "music" ? v.volume : kind === "duck" ? v.duck_level : VOL.voice;
    const h = VOL.hold[kind];
    if (h && now < h.until) n = h.value;
    lab.hidden = n == null;                 // старый модуль без duck_level, голос ещё не пришёл
    if (n == null || VOL.drag === input) continue;
    input.value = String(n);
    paintVol(lab, n);
  }
}

// колесо над плашкой: громкость шагом 5 (0–80); демон шлёт модулю последнее значение.
// Над ползунком голоса или приглушения — он же, шагом 5 (0–100)
function musicWheel(e) {
  e.preventDefault();
  if (!MUS.st) return;
  const px = e.deltaMode === 1 ? e.deltaY * 16 : e.deltaMode === 2 ? e.deltaY * 400 : e.deltaY;
  const now = Date.now();
  if (now - MUS.wheelT > 400) MUS.wheelAcc = 0;      // новый жест
  MUS.wheelT = now;
  MUS.wheelAcc += px;
  if (Math.abs(MUS.wheelAcc) < 30) return;            // тачпад: шаг на ~30 px прокрутки
  const dir = MUS.wheelAcc < 0 ? 1 : -1;
  MUS.wheelAcc = 0;
  const lab = e.target.closest && e.target.closest(".pl-vol");
  if (lab && lab.dataset.vol !== "music" && !lab.hidden) {
    const input = $("input", lab);
    const cur = Math.round(Number(input.value) || 0);
    const nv = Math.max(0, Math.min(Number(input.max) || 100, Math.round(cur / 5) * 5 + dir * 5));
    if (nv !== cur) { input.value = String(nv); volInput(lab.dataset.vol, input, true); }
    return;
  }
  const cur = MUS.vol != null && now < MUS.volUntil ? MUS.vol : (MUS.st.volume != null ? MUS.st.volume : 45);
  const nv = Math.max(0, Math.min(80, Math.round(cur / 5) * 5 + dir * 5));
  MUS.volUntil = now + 2500; MUS.volShowUntil = now + 1500;
  if (nv !== cur) { MUS.vol = nv; send({ cmd: "music", op: `volume=${nv}` }); }
  else MUS.vol = cur;
  renderMusic();
  clearTimeout(MUS.volTimer);
  MUS.volTimer = setTimeout(renderMusic, 1600);       // вернуть время вместо громкости
}

function wirePlayer() {
  const p = $("#player");
  for (const act of ["prev", "next"]) $(`[data-act="${act}"]`, p).innerHTML = ICONS[act];
  $('[data-act="play"]', p).innerHTML = ICONS.pause; MUS.icon = "pause";
  $('[data-act="like"]', p).innerHTML = ICONS.thumbUp;
  $('[data-act="dislike"]', p).innerHTML = ICONS.thumbDown;
  $('.pl-vol[data-vol="music"] .pl-vi', p).innerHTML = ICONS.volMusic;
  $('.pl-vol[data-vol="voice"] .pl-vi', p).innerHTML = ICONS.volVoice;
  $('.pl-vol[data-vol="duck"] .pl-vi', p).innerHTML = ICONS.volDuck;
  // фокус остаётся в поле ввода; ползунок тянуть можно — после него фокус возвращается
  p.addEventListener("mousedown", (e) => { if (!e.target.closest(".pl-vol input")) e.preventDefault(); });
  for (const input of p.querySelectorAll(".pl-vol input")) {
    const kind = input.closest(".pl-vol").dataset.vol;
    input.addEventListener("pointerdown", () => { VOL.drag = input; });
    input.addEventListener("input", () => volInput(kind, input, false));
    input.addEventListener("change", () => {
      volInput(kind, input, true);
      VOL.drag = null;
      if (S.view === "chat") $("#input").focus();
    });
  }
  document.addEventListener("pointerup", () => { VOL.drag = null; });
  p.addEventListener("click", (e) => {
    const b = e.target.closest(".pl-btn");
    if (b) { musicAct(b.dataset.act); return; }
    if (e.target.closest(".pl-track") && MUS.st?.why) musicToast(MUS.st.why);
    if (e.target.closest(".pl-toast")) { clearTimeout(MUS.toastTimer); $("#player .pl-toast").classList.remove("on"); }
  });
  p.addEventListener("wheel", musicWheel, { passive: false });
}

// ---------------- события страницы ----------------
// ---------------- настройки ----------------
// Окно настроек — вместо ленты, в том же окне чата. Что показывать, присылает демон
// (settings.py): группы и настройки с простым описанием; модули объявляют свои сами.
const ST = { open: false, want: false, data: null, note: {}, pair: null, action: "" };

function openSettings() {
  Activity.hide();
  MemoryMap.hide();
  ST.open = true;
  document.body.classList.add("settings-on");
  $("#settings").hidden = false;
  $("#btn-settings").innerHTML = ICONS.back;
  $("#btn-settings").title = "Назад к разговору";
  $("#btn-settings").classList.add("on");
  if (ST.data) renderSettings();
  send({ cmd: "settings_get" });
}

function closeSettings() {
  ST.open = false; ST.pair = null; ST.action = "";
  document.body.classList.remove("settings-on");
  $("#settings").hidden = true;
  $("#btn-settings").innerHTML = ICONS.gear;
  $("#btn-settings").title = "Настройки";
  $("#btn-settings").classList.remove("on");
  toBottom(false);
}

// число для показа: 150000 → «150 тыс.», 3.5 → «3,5»
function stNum(v) {
  if (typeof v !== "number") return String(v ?? "");
  if (Math.abs(v) >= 10000 && v % 1000 === 0) return `${v / 1000} тыс.`;
  return String(Math.round(v * 100) / 100).replace(".", ",");
}

function stItem(it) {
  const box = el("div", "st-item"); box.dataset.id = it.id;
  const row = el("div", "st-row");
  row.appendChild(el("div", "st-title", MD.esc(it.title)));
  const val = el("div", "st-val");
  const show = (v) => { val.innerHTML = it.type === "bool" ? "" : `${MD.esc(stNum(v))} <small>${MD.esc(it.unit || "")}</small>`; };
  show(it.value);
  row.appendChild(val);
  box.appendChild(row);
  const save = (v) => { box.classList.add("changed"); send({ cmd: "settings_set", id: it.id, value: v }); };
  if (it.type === "bool") {
    const t = el("button", "st-toggle" + (it.value ? " on" : ""));
    t.setAttribute("role", "switch"); t.setAttribute("aria-checked", String(!!it.value)); t.title = it.value ? "включено" : "выключено";
    t.onclick = () => { const nv = !t.classList.contains("on"); t.classList.toggle("on", nv); save(nv); };
    row.appendChild(t);
  } else if (it.type === "time") {
    const ctl = el("div", "st-ctl");
    // обычное поле ЧЧ:ММ: системное поле времени показывает «AM/PM» в чужой локали
    const inp = el("input"); inp.type = "text"; inp.className = "st-time"; inp.inputMode = "numeric";
    inp.maxLength = 5; inp.placeholder = "ЧЧ:ММ"; inp.value = String(it.value || "00:00");
    inp.onchange = () => {
      const m = /^([01]?\d|2[0-3])[:.\s]?([0-5]\d)$/.exec(inp.value.trim());
      if (!m) { inp.value = String(it.value || "00:00"); return; }
      inp.value = `${m[1].padStart(2, "0")}:${m[2]}`; show(inp.value); save(inp.value);
    };
    inp.onkeydown = (e) => { if (e.key === "Enter") inp.blur(); };
    ctl.appendChild(inp); box.appendChild(ctl);
  } else {
    const ctl = el("div", "st-ctl");
    const step = Number(it.step) || 1, lo = Number(it.min), hi = Number(it.max);
    const inp = el("input"); inp.type = "range"; inp.min = lo; inp.max = hi; inp.step = step; inp.value = it.value;
    const paint = () => inp.style.setProperty("--p", `${hi > lo ? ((Number(inp.value) - lo) / (hi - lo)) * 100 : 0}%`);
    const cur = () => (it.type === "int" ? Math.round(Number(inp.value)) : Math.round(Number(inp.value) * 1000) / 1000);
    paint();
    inp.oninput = () => { paint(); show(cur()); };
    inp.onchange = () => save(cur());
    const nudge = (d) => { inp.value = Math.min(hi, Math.max(lo, Number(inp.value) + d * step)); paint(); show(cur()); save(cur()); };
    const minus = el("button", "st-step", "−"); minus.title = "меньше"; minus.onclick = () => nudge(-1);
    const plus = el("button", "st-step", "+"); plus.title = "больше"; plus.onclick = () => nudge(1);
    ctl.append(minus, inp, plus); box.appendChild(ctl);
  }
  if (it.about) box.appendChild(el("div", "st-desc", MD.esc(it.about)));
  const foot = el("div", "st-foot");
  if (it.default != null && it.default !== it.value) {
    const r = el("button", "st-reset", `вернуть как было: ${MD.esc(it.type === "bool" ? (it.default ? "включено" : "выключено") : stNum(it.default))}`);
    r.onclick = () => save(it.default);
    foot.appendChild(r);
  }
  const saved = el("span", "st-saved"); foot.appendChild(saved);
  const n = ST.note[it.id];
  if (n && Date.now() - n.at < 2600) { saved.textContent = n.text; saved.classList.add("show"); saved.classList.toggle("bad", !n.ok); }
  box.appendChild(foot);
  return box;
}

// кнопка с подтверждением вторым нажатием
function stDanger(text, sure, fn) {
  const b = el("button", "st-btn danger", MD.esc(text));
  let t = 0;
  b.onclick = () => {
    if (b.classList.contains("sure")) { clearTimeout(t); b.classList.remove("sure"); b.textContent = text; fn(); return; }
    b.classList.add("sure"); b.textContent = sure;
    t = setTimeout(() => { b.classList.remove("sure"); b.textContent = text; }, 3500);
  };
  return b;
}

function stMemoryExtra(g) {
  const box = el("div", "st-item");
  box.appendChild(el("div", "st-title", "Расход и сессия"));
  box.appendChild(el("div", "st-desc", "Локальная статистика включает повторное чтение кэша. Лимиты аккаунта отображаются по данным провайдера."));
  box.appendChild(el("pre", "st-usage", MD.esc(ST.data.usage || "")));
  const acts = el("div", "st-acts");
  const fresh = el("button", "st-btn", "Начать новую сессию");
  fresh.title = "Разговор продолжится с чистого листа: переписка и память останутся, она напишет себе записку";
  fresh.onclick = () => { ST.action = "…"; send({ cmd: "settings_action", action: "new_session" }); };
  acts.appendChild(fresh);
  const sel = el("select");
  [[0.5, "полчаса"], [1, "час"], [2, "2 часа"], [3, "3 часа"], [6, "6 часов"], [12, "12 часов"], [24, "сутки"]]
    .forEach(([v, t]) => { const o = el("option"); o.value = v; o.textContent = t; sel.appendChild(o); });
  sel.value = "2";
  acts.appendChild(stDanger("Забыть последние…", "Точно стереть? Нажми ещё раз", () => send({ cmd: "settings_action", action: "forget_hours", value: Number(sel.value) })));
  acts.appendChild(sel);
  box.appendChild(acts);
  box.appendChild(el("div", "st-desc", "«Забыть» стирает разговор за это время насовсем: из окна, из её памяти о разговоре и из журналов. Остальное не трогает."));
  if (ST.action && ST.action !== "…") box.appendChild(el("div", "st-note", MD.esc(ST.action)));
  g.appendChild(box);
}

function stPhone(g) {
  const ph = ST.data.phone;
  if (!ph) { g.appendChild(el("div", "st-item", '<div class="st-desc">Связь с телефоном сейчас выключена.</div>')); return; }
  const net = el("div", "st-item");
  net.appendChild(el("div", "st-title", "Откуда телефон может связаться с Хизер"));
  const seg = el("div", "st-seg");
  [["home", "Только дома"], ["everywhere", "Везде"]].forEach(([v, t]) => {
    const b = el("button", ph.net === v ? "on" : "", t);
    b.onclick = () => send({ cmd: "settings_action", action: "phone_net", value: v });
    seg.appendChild(b);
  });
  net.appendChild(seg);
  net.appendChild(el("div", "st-desc", "«Только дома» — телефон видит её в домашней сети Wi-Fi. «Везде» — ещё и через интернет, по зашифрованному туннелю: нужно для прогулок и когда ты не дома." + (ph.net === "everywhere" ? (ph.tunnel ? " Туннель сейчас работает." : " Туннель сейчас не поднят.") : "")));
  g.appendChild(net);
  const dev = el("div", "st-item");
  dev.appendChild(el("div", "st-title", "Сопряжённые телефоны"));
  if (!ph.devices.length) dev.appendChild(el("div", "st-desc", "Пока ни одного."));
  ph.devices.forEach((d) => {
    const row = el("div", "st-dev");
    row.appendChild(el("span", "dot" + (d.online ? " on" : "")));
    row.appendChild(el("div", "nm", `${MD.esc(d.name)} <small>${d.online ? "на связи" : "не на связи"}${d.added ? ", с " + MD.esc(String(d.added)) : ""}</small>`));
    row.appendChild(stDanger("Отозвать", "Точно?", () => send({ cmd: "settings_action", action: "phone_revoke", value: d.id })));
    dev.appendChild(row);
  });
  const acts = el("div", "st-acts");
  const pair = el("button", "st-btn main", "Сопрячь телефон");
  pair.onclick = () => send({ cmd: "settings_action", action: "phone_pair" });
  acts.appendChild(pair);
  dev.appendChild(acts);
  dev.appendChild(el("div", "st-desc", "Покажу QR-код: открой приложение «Хизер» на телефоне и наведи камеру. Код одноразовый и живёт 10 минут. «Отозвать» — этот телефон больше не сможет подключиться."));
  const slot = el("div"); slot.id = "st-pair"; dev.appendChild(slot);
  g.appendChild(dev);
  if (ST.pair) stPair(ST.pair);
}

function stPair(m) {
  ST.pair = m;
  const slot = $("#st-pair"); if (!slot) return;
  slot.innerHTML = "";
  const box = el("div", "pair");
  if (m.svg) { const img = el("img"); img.alt = "QR"; img.src = "data:image/svg+xml;base64," + btoa(unescape(encodeURIComponent(m.svg))); box.appendChild(img); }
  box.appendChild(el("div", "pair-text", MD.esc(`Или введи вручную: ${m.code} (компьютер ${m.host}:${m.port}). Отпечаток: ${m.fp}… Действует ${m.ttl_min} минут.`)));
  slot.appendChild(box);
  slot.scrollIntoView({ block: "nearest" });
}

function renderSettings() {
  const body = $("#st-body"), tabs = $("#st-tabs");
  const keep = body.scrollTop;
  body.innerHTML = ""; tabs.innerHTML = "";
  (ST.data.groups || []).forEach((gr) => {
    if (gr.id === "modules" && !gr.items.length) return;
    const g = el("div", "st-group"); g.id = "st-g-" + gr.id;
    g.appendChild(el("h3", "", MD.esc(gr.title)));
    g.appendChild(el("div", "st-about", MD.esc(gr.about || "")));
    let section = "";
    gr.items.forEach((it) => {
      if (it.section && it.section !== section) { section = it.section; g.appendChild(el("div", "st-section", MD.esc(section))); }
      g.appendChild(stItem(it));
    });
    if (gr.id === "memory") stMemoryExtra(g);
    if (gr.id === "phone") stPhone(g);
    body.appendChild(g);
    const tab = el("button", "st-tab", MD.esc(gr.title));
    tab.onclick = () => g.scrollIntoView({ block: "start" });
    tabs.appendChild(tab);
  });
  body.scrollTop = keep;
  stSpy();
}

// какая группа сейчас на экране — подсветить её вкладку
function stSpy() {
  const body = $("#st-body");
  const groups = [...body.querySelectorAll(".st-group")];
  const top = body.getBoundingClientRect().top + 30;
  let idx = 0;
  groups.forEach((g, i) => { if (g.getBoundingClientRect().top <= top) idx = i; });
  if (body.scrollHeight - body.scrollTop - body.clientHeight < 4) idx = groups.length - 1;   // дно — последняя
  [...$("#st-tabs").children].forEach((t, i) => {
    const on = i === idx;
    if (on && !t.classList.contains("on")) t.scrollIntoView({ block: "nearest", inline: "nearest" });
    t.classList.toggle("on", on);
  });
}

function stSaved(m) {
  const id = String(m.id || "");
  if (id.startsWith("action:")) { ST.action = m.note || ""; return; }
  ST.note[id] = { text: m.ok ? (m.note || "сохранено") : (m.note || "не получилось"), ok: !!m.ok, at: Date.now() };
}

function wire() {
  MemoryMap.init(send, reportRects);
  Library.init();
  Activity.init(send, () => { Library.hide(); if (ST.open) closeSettings(); MemoryMap.hide(); });
  const detailSize = new ResizeObserver(measureAutoDetail);
  detailSize.observe($("#auto-detail-clip"));
  detailSize.observe($("#auto-detail-text"));
  $("#st-body").addEventListener("scroll", stSpy);
  $("#btn-close").innerHTML = ICONS.close;
  $("#btn-pin").innerHTML = ICONS.pin;
  $("#btn-settings").innerHTML = ICONS.gear;
  $("#btn-settings").hidden = S.isPhone;          // настройки — только на компьютере
  $("#btn-settings").onclick = () => (ST.open ? closeSettings() : openSettings());
  $("#btn-attach").innerHTML = ICONS.attach;
  $("#btn-auto").innerHTML = ICONS.auto;
  $("#btn-send").innerHTML = ICONS.send;
  document.addEventListener("visibilitychange", syncChatActivity);
  $("#btn-close").onclick = () => send({ cmd: "close" });
  $("#btn-pin").onclick = () => send({ cmd: "toggle_pin" });
  $("#btn-attach").onclick = () => send({ cmd: "attach_pick", token: newToken() });
  $("#btn-auto").onclick = () => send({ cmd: "auto_toggle" });
  // правой кнопкой — прежнее действие этой кнопки: снимок области экрана
  $("#btn-auto").oncontextmenu = (e) => { e.preventDefault(); send({ cmd: "attach_screenshot", token: newToken() }); };
  $("#btn-send").onclick = submit;
  $("#backdrop").onclick = () => send({ cmd: "close" });
  $("#bubble").onclick = () => send({ cmd: "bubble_click" });
  $("#lightbox").onclick = closeLightbox;

  const input = $("#input");
  input.addEventListener("input", autosize);
  input.addEventListener("input", saveDraft);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); submit(); }
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (!$("#lightbox").hidden) closeLightbox();
      else if (Library.hide() || Activity.hide()) return;
      else if (closeAutoDetails()) return;
      else if (MemoryMap.isOpen()) MemoryMap.hide(true);
      else if (ST.open) closeSettings();
      else send({ cmd: "close" });
    }
  });

  input.addEventListener("paste", (e) => {
    const dt = e.clipboardData; if (!dt) return;
    const uris = uriList(dt);
    if (uris.length) { e.preventDefault(); const token = newToken(); addPendingPlaceholder(token, "файл"); send({ cmd: "attach_uris", token, uris }); return; }
    const files = [...dt.files];
    if (files.length) { e.preventDefault(); takeFiles(files); }
  });

  const chat = $("#chat");
  let dragDepth = 0;
  chat.addEventListener("dragenter", (e) => { e.preventDefault(); dragDepth++; chat.classList.add("dragging"); });
  chat.addEventListener("dragleave", () => { if (--dragDepth <= 0) { dragDepth = 0; chat.classList.remove("dragging"); } });
  chat.addEventListener("dragover", (e) => e.preventDefault());
  chat.addEventListener("drop", (e) => {
    e.preventDefault(); dragDepth = 0; chat.classList.remove("dragging");
    const dt = e.dataTransfer; if (!dt) return;
    const uris = uriList(dt);
    if (uris.length) { const token = newToken(); addPendingPlaceholder(token, uris.length > 1 ? `${uris.length} файла` : "файл"); send({ cmd: "attach_uris", token, uris }); return; }
    if (dt.files && dt.files.length) takeFiles([...dt.files]);
  });

  const chatLog = $("#log");
  let touchY = 0;
  const pauseFollowing = () => { if (S.auto.on) followAutoLog = false; };
  chatLog.addEventListener("wheel", e => { if (e.deltaY < 0) pauseFollowing(); }, { passive: true });
  chatLog.addEventListener("touchstart", e => { touchY = e.touches[0].clientY; }, { passive: true });
  chatLog.addEventListener("touchmove", e => {
    const y = e.touches[0].clientY;
    if (y > touchY + 2) pauseFollowing();
    touchY = y;
  }, { passive: true });
  chatLog.addEventListener("pointerdown", e => {
    if (e.clientX >= chatLog.getBoundingClientRect().left + chatLog.clientWidth) pauseFollowing();
  });
  chatLog.addEventListener("keydown", e => {
    if (["PageUp", "Home", "ArrowUp"].includes(e.key)) pauseFollowing();
  });
  const followAfterLayout = () => { if (S.auto.on) followLog(false); };
  for (const event of ["load", "error", "loadedmetadata"]) chatLog.addEventListener(event, followAfterLayout, true);
  new ResizeObserver(followAfterLayout).observe(chatLog);
  $("#log").addEventListener("scroll", () => {
    const l = $("#log");
    if (S.auto.on && l.clientHeight && l.scrollHeight - l.scrollTop - l.clientHeight <= 2) followAutoLog = true;
    if (l.scrollTop < 80 && S.hasOlder && !S.loadingOlder && S.oldestId != null) {
      S.loadingOlder = true; $("#log-top").textContent = "…";
      send({ cmd: "load_older", before: S.oldestId });
    }
  });
  $("#log").addEventListener("click", (e) => {
    const a = e.target.closest("a[data-href]");
    if (a) { e.preventDefault(); send({ cmd: "open_link", url: a.dataset.href }); return; }
    const cp = e.target.closest(".copy");
    if (cp) { const code = cp.parentElement.querySelector("pre code"); if (code) { send({ cmd: "copy", text: code.textContent }); cp.innerHTML = "✓"; setTimeout(() => { cp.innerHTML = ICONS.copy; }, 1200); } }
  });
  // кнопки копирования в блоках кода появляются при рендере — иконку ставим лениво
  new MutationObserver(() => document.querySelectorAll(".code .copy:empty").forEach((b) => { b.innerHTML = ICONS.copy; }))
    .observe($("#log"), { childList: true, subtree: true });

  window.addEventListener("resize", () => {
    if (S.view === "fan") buildFan();
    reportRects();
  });
  document.addEventListener("contextmenu", (e) => { if (!e.target.closest("#input, .bubble-msg")) e.preventDefault(); });
}

wire();
wirePlayer();
// На телефоне после app.js подключается обработчик состояния связи и микрофона.
if (window.HEATHER_PHONE) {
  document.addEventListener("DOMContentLoaded", () => send({ cmd: "ready" }), { once: true });
} else {
  send({ cmd: "ready" });
}

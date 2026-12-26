// Хизер на телефоне: после app.js. Чат на весь экран, режимы — листом снизу, плашка
// открытого микрофона (её не скрыть), камера вместо снимка экрана.
"use strict";
(() => {
  document.body.classList.add("phone");
  const P = { talk: false, walk: false, output: "auto", route: "", session: null, net: "home", link: { up: false, text: "соединяюсь…" } };

  // --- шапка: кнопка режимов вместо «закрепить/закрыть»
  const modesBtn = el("button", "icon-btn", ICONS.talk);
  modesBtn.id = "btn-modes"; modesBtn.title = "Режимы";
  $("#chat-head").appendChild(modesBtn);
  // на телефоне кнопка авторежима — камера (авторежим включают на компьютере; «стоп» в чате работает)
  $("#btn-auto").title = "Снять камерой";
  $("#btn-auto").classList.remove("on");
  $("#btn-auto").oncontextmenu = null;
  $("#btn-auto").innerHTML = '<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M4 8h3l2-3h6l2 3h3a1 1 0 0 1 1 1v9a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V9a1 1 0 0 1 1-1z"/><circle cx="12" cy="13" r="3.6"/></svg>';
  $("#btn-auto").onclick = () => send({ cmd: "attach_camera", token: newToken() });

  // --- плашка связи и микрофона (сверху, поверх ленты)
  const bar = el("div", "phone-bar"); bar.id = "phone-bar";
  $("#chat").insertBefore(bar, $("#log"));
  function renderBar() {
    bar.innerHTML = "";
    bar.className = "phone-bar" + (P.talk ? " talk" : "") + (P.link.up ? "" : " down");
    bar.hidden = P.link.up && !P.talk;
    if (!P.link.up && !P.talk) { bar.appendChild(el("span", "", MD.esc("Нет связи · " + P.link.text))); return; }
    if (!P.talk) return;
    const mic = el("button", "mic-dot", P.muted ? "Вкл" : ICONS.mic);
    mic.setAttribute("aria-pressed", String(P.muted));
    mic.setAttribute("aria-label", P.muted ? "Включить микрофон" : "Отключить микрофон");
    mic.onclick = () => send({cmd: "mute_mic", value: !P.muted});
    bar.appendChild(mic);
    const st = !P.link.up ? "Нет связи" : P.muted ? "Микрофон выключен" : LISTEN_TEXT[S.listen] || "микрофон открыт";
    bar.appendChild(el("span", "txt", MD.esc((P.muted ? "" : P.walk ? "Прогулка · " : "Разговор · ") + st)));
    const hush = el("button", "", "Замолчи"); hush.onclick = () => send({ cmd: "hush" });
    const off = el("button", "off", "Выключить"); off.onclick = () => send({ cmd: "set_mode", mode: "both" });
    hush.disabled = !P.link.up;
    bar.append(hush, off);
  }

  // Настройки вывода хранятся в приложении. Работают и без связи с компьютером.
  const settings = $("#btn-settings");
  settings.hidden = false;
  settings.title = "Настройки телефона";
  settings.setAttribute("aria-label", settings.title);
  modesBtn.setAttribute("aria-label", "Режимы");
  const outputs = [
    ["auto", "Авто", "Гарнитура, а без неё — разговорный динамик"],
    ["earpiece", "У уха", "Разговорный динамик телефона"],
    ["speaker", "Громкая связь", "Внешний динамик телефона"],
  ];

  function renderSettingsState() {
    const group = sheet.querySelector("#voice-outputs");
    if (!group) return;
    for (const option of group.querySelectorAll("button")) {
      const selected = P.output === option.dataset.output;
      option.classList.toggle("active", selected);
      option.setAttribute("aria-pressed", String(selected));
    }
    $("#phone-route").textContent = P.talk && P.route
      ? "Сейчас · " + P.route
      : "Выбор сохранится для голосового разговора и прогулки.";
    $("#phone-context").textContent = Number.isSafeInteger(P.session)
      ? "Токенов в контексте · " + P.session.toLocaleString("ru")
      : "Нет данных о сессии";
  }
  settings.onclick = () => {
    const panel = el("div", "sheet-body phone-settings");
    const head = el("div", "sheet-title");
    const done = el("button", "", "Готово");
    done.onclick = closeSheet;
    head.append(el("strong", "", "Настройки телефона"), done);
    const history = el("button", "", "Поиск, избранное и галерея");
    history.onclick = () => { closeSheet(); Library.open(); };
    panel.append(head, history, el("h3", "", "Звук разговора"));
    const group = el("div", "output-list");
    group.id = "voice-outputs";
    group.setAttribute("role", "group");
    group.setAttribute("aria-label", "Звук разговора");
    for (const [value, title, hint] of outputs) {
      const option = el("button", "row");
      option.dataset.output = value;
      const copy = el("span");
      copy.append(el("strong", "", title), el("small", "", hint));
      option.appendChild(copy);
      option.onclick = () => send({ cmd: "voice_output", value });
      group.appendChild(option);
    }
    const route = el("p");
    route.id = "phone-route";
    route.setAttribute("aria-live", "polite");
    const tokens = el("div");
    tokens.id = "phone-context";
    const volume = el("input");
    const level = el("label");
    volume.type = "range";
    volume.min = 0;
    volume.max = 100;
    volume.id = level.htmlFor = "voice-volume";
    const update = () => { level.textContent = "Громкость Хизер · " + volume.value + "%"; };
    volume.value = P.volume ?? 100;
    update();
    volume.oninput = () => {
      P.volume = Number(volume.value);
      update();
      send({cmd: "voice_volume", value: P.volume});
    };
    panel.append(group, route, level, volume, el("h3", "", "Текущая сессия"), tokens);
    sheet.replaceChildren(panel);
    sheet.hidden = false;
    syncState();
  };

  // --- режимы листом
  const sheet = el("div", "sheet"); sheet.id = "sheet"; sheet.hidden = true;
  document.body.appendChild(sheet);
  function openSheet() {
    sheet.innerHTML = "";
    const list = el("div", "sheet-body");
    for (const m of MODES) {
      const row = el("button", "row" + (S.mode === m.id ? " active" : ""), ICONS[m.icon]);
      row.appendChild(el("span", "", MD.esc(m.id === "walk" ? "Прогулка — короткие ответы" : m.title)));
      row.onclick = () => { send({ cmd: "set_mode", mode: m.id }); closeSheet(); };
      list.appendChild(row);
    }
    // связь: «только дома / везде». Строка есть всегда; переключает компьютер, поэтому без
    // связи она только показывает, что выбрано, и даёт попробовать соединиться ещё раз
    {
      const net = P.link.up && S.phone ? S.phone.net : P.net;
      const home = net !== "everywhere";
      const row = el("button", "row", ICONS[home ? "home" : "globe"]);
      const now = P.link.up ? "сейчас: " + P.link.text : "сейчас связи нет";
      row.appendChild(el("span", "", MD.esc((home
        ? "Связь: только дома, по Wi-Fi (нажми — везде)"
        : "Связь: везде — дома по Wi-Fi, вне дома через интернет (нажми — только дома)") + " · " + now)));
      row.onclick = () => {
        if (!P.link.up) {
          closeSheet();
          H.receive({ type: "note", text: "Связи с компьютером нет, а переключает её он. Дома подключись к своему Wi-Fi — соединюсь сама. Пробую ещё раз." });
          send({ cmd: "reconnect" });
          return;
        }
        if (!home && !confirm("Только дома: вне дома связи с Хизер не будет. Переключить?")) return;
        send({ cmd: "phone_net", value: home ? "everywhere" : "home" }); closeSheet();
      };
      list.appendChild(row);
    }
    sheet.appendChild(list);
    sheet.hidden = false;
  }
  function closeSheet() { sheet.hidden = true; sheet.replaceChildren(); }
  sheet.onclick = (e) => { if (e.target === sheet) closeSheet(); };
  modesBtn.onclick = openSheet;
  window.HEATHER_BACK = () => {
    if (!sheet.hidden) { closeSheet(); return true; }
    if (!$("#lightbox").hidden) { closeLightbox(); return true; }
    return Library.hide() || Activity.hide() || closeAutoDetails();
  };

  // Масштабируется то же полноразмерное изображение, которое выдаёт /file.
  const lightbox = $("#lightbox");
  const fingers = new Map();
  let photo = null, gesture = null, suppressTap = false, touchStartedAt = 0;
  let scale = 1, offsetX = 0, offsetY = 0;
  const tapSlop = 10;
  const clamp = (n, low, high) => Math.min(high, Math.max(low, n));

  function showPhotoTransform() {
    if (!photo) return;
    const boundX = Math.max(0, (photo.offsetWidth * scale - lightbox.clientWidth) / 2);
    const boundY = Math.max(0, (photo.offsetHeight * scale - lightbox.clientHeight) / 2);
    offsetX = clamp(offsetX, -boundX, boundX);
    offsetY = clamp(offsetY, -boundY, boundY);
    photo.style.transform = `translate(${offsetX}px, ${offsetY}px) scale(${scale})`;
  }

  function syncPhoto() {
    const child = lightbox.firstElementChild;
    const next = !lightbox.hidden && child?.tagName === "IMG" ? child : null;
    if (next === photo) return;
    photo = next;
    fingers.clear();
    gesture = null;
    suppressTap = false;
    scale = 1;
    offsetX = offsetY = 0;
    lightbox.classList.toggle("photo-zoom", !!photo);
    if (photo) photo.draggable = false;
  }
  new MutationObserver(syncPhoto).observe(lightbox, {
    childList: true, attributes: true, attributeFilter: ["hidden"],
  });

  function gesturePosition() {
    const [a, b] = fingers.values();
    if (!a) return null;
    const box = lightbox.getBoundingClientRect();
    return {
      x: (b ? (a.x + b.x) / 2 : a.x) - box.left - box.width / 2,
      y: (b ? (a.y + b.y) / 2 : a.y) - box.top - box.height / 2,
      span: b ? Math.max(1, Math.hypot(b.x - a.x, b.y - a.y)) : 0,
    };
  }

  function startGesture() {
    const position = gesturePosition();
    gesture = position && { ...position, scale, offsetX, offsetY };
  }

  lightbox.addEventListener("pointerdown", (e) => {
    syncPhoto();
    if (!photo || e.pointerType !== "touch") return;
    if (!fingers.size) {
      suppressTap = false;
      touchStartedAt = e.timeStamp;
    }
    fingers.set(e.pointerId, { x: e.clientX, y: e.clientY });
    if (fingers.size > 1) suppressTap = true;
    startGesture();
  });
  lightbox.addEventListener("pointermove", (e) => {
    if (!gesture || !fingers.has(e.pointerId)) return;
    fingers.set(e.pointerId, { x: e.clientX, y: e.clientY });
    const position = gesturePosition();
    if (!gesture.span && !suppressTap && Math.hypot(position.x - gesture.x, position.y - gesture.y) <= tapSlop) return;
    suppressTap = true;
    if (!gesture.span && scale === 1) return;
    scale = gesture.span ? clamp(gesture.scale * position.span / gesture.span, 1, 8) : gesture.scale;
    const ratio = scale / gesture.scale;
    offsetX = position.x - ratio * (gesture.x - gesture.offsetX);
    offsetY = position.y - ratio * (gesture.y - gesture.offsetY);
    showPhotoTransform();
  });
  const endGesture = (e) => {
    if (fingers.delete(e.pointerId)) startGesture();
  };
  for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) {
    lightbox.addEventListener(type, endGesture);
  }
  lightbox.addEventListener("touchend", (e) => {
    if (!photo) return;
    e.preventDefault();  // совместимый click после жеста не должен закрыть фото или попасть в чат
    if (!e.touches.length && !suppressTap && e.timeStamp - touchStartedAt < 550) closeLightbox();
  }, { passive: false });
  window.addEventListener("resize", () => {
    showPhotoTransform();
    startGesture();
  });

  function syncState() {
    try {
      const st = JSON.parse(HeatherNative.state());
      P.link = { up: !!st.up, text: st.text || "" }; P.talk = !!st.talk; P.walk = !!st.walk;
      if (st.net) P.net = st.net;
      P.muted = !!st.muted;
      P.volume = st.volume ?? 100;
      P.output = st.output || "auto";
      P.route = st.route || "";
    } catch (e) { /* приложение ещё не готово — придут события */ }
    renderBar();
    renderSettingsState();
  }

  // --- приём: свои типы (связь, микрофон) и вид «чат» всегда
  function showQueue(m) {
    const area = $("#outbox");
    area.hidden = !m.pending;
    area.textContent = (m.blocked ? "Не удалось отправить. В очереди · " : "К отправке · ") + m.pending;
    if (m.blocked) {
      for (const discard of [false, true]) {
        const button = el("button", "", discard ? "Убрать первое" : "Повторить");
        button.onclick = () => send({cmd:"retry_outbox", id:m.head, discard});
        area.append(button);
      }
    }
  }
  if (window.HeatherNative?.draft) {
    try {
      const d = JSON.parse(HeatherNative.draft() || "{}");
      $("#input").value = d.value || "";
      S.pending = Array.isArray(d.pending) ? d.pending : [];
      if (d.quote) Library.reply(d.quote);
      renderPending();
      autosize();
    } catch (e) { note("Не удалось открыть черновик"); }
  }
  const orig = H.receive;
  H.receive = (m) => {
    if (m?.type === "outbox") { showQueue(m); return; }
    if (m?.type === "staging") { Library.hide(); Activity.hide(); addPendingPlaceholder(m.token, "Загружаю…"); return; }
    if (m?.type === "shared_text") {
      Library.hide(); Activity.hide();
      const input = $("#input");
      input.value = [input.value, m.text].filter(Boolean).join("\n");
      autosize(); saveDraft(); return;
    }
    if (m && m.type === "voice_output") { syncState(); return; }
    if (m && m.type === "talk") { syncState(); P.talk = !!m.on; P.walk = !!m.walk; renderBar(); renderSettingsState(); return; }
    if (m && Number.isSafeInteger(m.session_tokens)) {
      P.session = m.session_tokens;
      renderSettingsState();
    }
    if (m && m.type === "link") { P.link = { up: !!m.up, text: m.text || "" }; syncState(); return; }
    if (m && m.type === "phone_state") P.net = m.net === "everywhere" ? "everywhere" : "home";
    orig(m);
    if (m && m.type === "init") { setView("chat", true); syncState(); }
    if (m && (m.type === "listen" || m.type === "mode")) renderBar();
    if (m && m.type === "mode" && m.mode !== "voice" && m.mode !== "walk") { P.talk = false; renderBar(); }
  };

  // долгое нажатие на картинку/видео — открыть или сохранить файл
  let pressT = 0;
  $("#log").addEventListener("touchstart", (e) => {
    const t = e.target.closest(".atts img, .atts video");
    if (!t) return;
    const url = t.getAttribute("src") || "";
    const i = url.indexOf("path=");
    if (i < 0) return;
    const path = decodeURIComponent(url.slice(i + 5));
    pressT = setTimeout(() => { pressT = 0; send({ cmd: "open_file", path }); }, 550);
  }, { passive: true });
  const cancel = () => { if (pressT) { clearTimeout(pressT); pressT = 0; } };
  $("#log").addEventListener("touchend", cancel, { passive: true });
  $("#log").addEventListener("touchmove", cancel, { passive: true });

  setView("chat", true);
  syncState();
})();

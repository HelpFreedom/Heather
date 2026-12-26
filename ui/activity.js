"use strict";

// Общая панель ПК и телефона. Содержимое переписки никогда не интерпретируется как HTML.
const Activity = (() => {
  let root, body, opener, sendCommand, beforeOpen, timer, last;
  let jobsOffset = 0;
  const phone = !!window.HEATHER_PHONE;
  const labels = {started: "В работе", ok: "Выполнено", unknown: "Нет подтверждения",
    failed: "Ошибка", partial: "Частично", waiting: "В ожидании", accepted: "Принято"};
  const actions = {music: "Музыка", timer: "Таймер", file: "Прикрепление файла",
    research: "Исследование", image: "Картинка", calendar: "Календарь", wallpaper: "Обои"};
  function add(parent, tag, text, cls) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (cls) node.className = cls;
    parent.appendChild(node);
    return node;
  }
  function request(action = "get", id) {
    sendCommand({cmd: "activity", action, id, jobs_offset: jobsOffset});
  }
  function button(parent, label, action, id) {
    const node = add(parent, "button", label);
    node.type = "button";
    node.onclick = () => { node.disabled = true; last = ""; request(action, id); };
  }
  function hide() {
    if (!root || root.hidden) return false;
    clearInterval(timer);
    root.hidden = true;
    opener.setAttribute("aria-expanded", "false");
    opener.focus({preventScroll: true});
    return true;
  }
  function show() {
    if (!root.hidden) { hide(); return; }
    beforeOpen();
    jobsOffset = 0;
    root.hidden = false;
    opener.setAttribute("aria-expanded", "true");
    body.textContent = "Получаю состояние…";
    last = "";
    request();
    body.focus({preventScroll: true});
    timer = setInterval(() => { if (!document.hidden) request(); }, 5000);
  }
  function init(send, prepare) {
    sendCommand = send;
    beforeOpen = prepare;
    root = document.getElementById("activity");
    opener = document.getElementById("btn-activity");
    body = document.getElementById("act-content");
    opener.onclick = show;
    document.getElementById("act-close").onclick = hide;
    document.addEventListener("visibilitychange", () => { if (!document.hidden && !root.hidden) request(); });
  }
  function quotaPanel(fragment, quota) {
    if (!quota) return;
    add(fragment, "h3", "Лимиты аккаунта Z.ai");
    if (quota.state !== "ready") {
      add(fragment, "p", quota.state === "loading" ? "Получаю лимиты…" : "Данные Z.ai временно недоступны",
          "act-muted");
      return;
    }
    const card = add(fragment, "article", null, "act-quota");
    const clock = {hour: "2-digit", minute: "2-digit"};
    for (const limit of quota.limits) {
      const row = add(card, "div", null, "act-line");
      add(row, "strong", limit.period);
      const percent = limit.percent.toLocaleString("ru") + "%";
      add(row, "strong", "Использовано " + percent, limit.percent >= 90 ? "act-warn" : "");
      const bar = add(card, "progress", percent);
      bar.max = 100;
      bar.value = limit.percent;
      bar.setAttribute("aria-label", "Использовано за период «" + limit.period + "»");
      if (Number.isSafeInteger(limit.remaining))
        add(card, "div", "Осталось " + limit.remaining.toLocaleString("ru") + " из " +
            limit.total.toLocaleString("ru") + " " + limit.unit);
      if (limit.reset) {
        const reset = new Date(limit.reset * 1000);
        add(card, "div", "Сброс " + reset.toLocaleString("ru", {...clock, day: "2-digit", month: "2-digit"}),
            "act-muted");
      }
    }
    add(fragment, "div", "Обновлено в " + new Date(quota.checked * 1000).toLocaleTimeString("ru", clock),
        "act-muted");
  }
  function render(data) {
    if (!root || root.hidden) return;
    const signature = JSON.stringify({...data, auto: {...data.auto, next_in: 0, next_ms: 0}});
    if (signature === last) return;
    last = signature;
    const scroll = body.scrollTop;
    const opened = new Set(Array.from(body.querySelectorAll("details[open]"), n => n.dataset.key));
    function section(key, title) {
      const el = add(fragment, "details");
      el.dataset.key = key;
      el.open = opened.has(key);
      if (title) add(el, "summary", title);
      return el;
    }
    function frames(parent, event) {
      add(parent, "p", "Заказано " + event.expected + " · Получено " + event.received +
          " · В ожидании " + event.pending);
      if (event.charged) {
        add(parent, "p", "Подтверждено " + event.rubles.replace(".", ",") + " ₽" +
            (event.unpriced ? " · Стоимость неизвестна для " + event.unpriced + " кадров" : ""));
      }
      add(parent, "small", event.verification || "Сюжет не проверен");
    }
    const fragment = document.createDocumentFragment();
    const info = add(fragment, "div", null, "act-status");
    add(info, "strong", data.busy ? data.status : data.auto.on ? "Авторежим включён" : "Рядом");
    const link = add(info, "div", null, "act-line");
    add(link, "span", data.device === "phone" ? "Общаемся на телефоне" : "Общаемся на компьютере");
    if ((data.device === "phone") !== phone) button(link, "Продолжить здесь", "here");
    if (data.auto.paused) add(info, "p", data.auto.paused);
    if (data.error) add(info, "p", data.error, "act-warn");
    if (data.auto.study) {
      add(fragment, "h3", "Самообучение");
      add(fragment, "p", data.auto.study_direction || data.auto.study_phase);
      if (data.auto.study_status) add(fragment, "p", data.auto.study_status, "act-muted");
    }
    jobsOffset = data.jobs_offset || 0;
    const total = data.jobs_total ?? data.jobs.length;
    const size = data.jobs_page_size || 20;
    const span = total > size ? (jobsOffset + 1) + "–" + (jobsOffset + data.jobs.length) + " из " : "";
    add(fragment, "h3", "Поручения · " + span + total);
    if (total > size) {
      const pages = add(fragment, "div", null, "act-controls");
      const page = (label, offset) => {
        const node = add(pages, "button", label);
        node.type = "button";
        node.onclick = () => {
          jobsOffset = offset;
          body.scrollTop = 0;
          request();
        };
      };
      if (jobsOffset) page("Предыдущие", jobsOffset - size);
      if (jobsOffset + size < total) page("Следующие", jobsOffset + size);
    }
    if (!data.jobs.length) add(fragment, "p", "Очередь свободна. Напиши «В очередь: …», чтобы добавить дело.", "act-muted");
    data.jobs.forEach((job, index) => {
      const card = add(fragment, "article");
      add(card, "small", job.phase === "paused" ? job.label + " · №" + job.id : job.label, job.phase === "check" ? "act-warn" : "");
      add(card, "p", job.title);
      if (job.note) add(card, "p", job.note, "act-muted");
      const row = add(card, "div", null, "act-controls");
      if (["active", "running"].includes(job.phase)) button(row, "Пауза", "pause", job.id);
      else if (job.waiting) add(row, "span", "Ждём уже заказанные картинки", "act-muted");
      else if (!jobsOffset && !index && (!data.auto.on || data.auto.study || data.auto.waiting)) {
        if (!phone) button(row, job.phase === "queued" ? "Запустить" :
          job.phase === "check" ? "Проверил, продолжить" : "Продолжить", "resume", job.id);
        else add(row, "span", "Запуск с компьютера", "act-muted");
      }
      if (!job.waiting && job.phase === "check") button(row, "Считаю готовым", "complete", job.id);
      button(row, "Отменить", "cancel", job.id);
    });
    add(fragment, "h3", "Напоминания по событиям · " + data.reminders.length);
    if (!data.reminders.length) add(fragment, "p", "Например, «Когда вернусь, напомни проверить почту».", "act-muted");
    for (const item of data.reminders) {
      const card = add(fragment, "article");
      add(card, "small", item.when);
      const row = add(card, "div", null, "act-line");
      add(row, "span", item.title || "Напомнить");
      button(row, "Снять", "remove_reminder", item.id);
    }
    if (data.pending_images) add(fragment, "p", "Картинок в ожидании · " + data.pending_images);
    if (data.attempts.length) {
      add(fragment, "h3", "Последние действия");
      for (const event of data.attempts) {
        const group = section("event-" + event.key);
        const row = add(group, "summary", null, "act-event");
        const when = new Date(event.updated * 1000);
        const time = when.toLocaleTimeString("ru", {hour: "2-digit", minute: "2-digit"});
        const clock = add(row, "time", time, "act-muted");
        clock.dateTime = when.toISOString();
        if (when.toDateString() !== new Date().toDateString()) {
          add(clock, "small", when.toLocaleDateString("ru", {day: "2-digit", month: "2-digit"}));
        }
        const name = event.label || actions[event.action] || event.tool || "Действие";
        add(row, "span", name + (event.repeat ? " × " + event.repeat : ""));
        add(row, "span", labels[event.status] || event.status,
            ["failed", "unknown", "partial"].includes(event.status) ? "act-warn" : "act-muted");
        if (event.detail) add(group, "p", event.detail);
        if (event.expected) frames(group, event);
        const meaning = {started: "Запрос ещё выполняется", accepted: "Задача принята, итог пока неизвестен",
          unknown: "Нет ответа о выполнении. Проверь перед повтором", failed: "Вызов завершился ошибкой",
          waiting: "Ждём уже отправленный заказ", partial: "Подтвердилась только часть результата",
          ok: "Получено подтверждение выполнения"};
        add(group, "p", meaning[event.status] || event.status, "act-muted");
        add(group, "small", (event.tool ? event.tool + " · " : "") + when.toLocaleString("ru"));
      }
    }
    if (Number.isSafeInteger(data.session_tokens)) {
      add(fragment, "h3", "Текущая сессия");
      add(fragment, "p", "Токенов в контексте · " + data.session_tokens.toLocaleString("ru"));
    }
    quotaPanel(fragment, data.quota);
    add(fragment, "h3", "Сегодня");
    const costs = data.expenses;
    add(fragment, "p", "Картинки · " + costs.frames + " шт. · " + costs.rubles.replace(".", ",") + " ₽ подтверждено");
    if (costs.unknown) add(fragment, "p", "Стоимость неизвестна для " + costs.unknown + " из них", "act-warn");
    if (data.images?.length) {
      const images = section("images", "Последние генерации");
      for (const entry of data.images) {
        const card = add(images, "article");
        add(card, "strong", new Date(entry.updated * 1000).toLocaleString("ru") + " · " + labels[entry.status]);
        frames(card, entry);
      }
    }
    if (Object.keys(data.categories || {}).length) {
      const types = section("costs", "Токены Хизер по занятиям");
      add(types, "p", "Всего с учётом кэша · " + data.tokens.toLocaleString("ru"));
      if (data.quota) add(types, "p", "Z.ai показывает расход лимита только по аккаунту в целом.", "act-muted");
      for (const [name, n] of Object.entries(data.categories).sort((a, b) => b[1] - a[1])) {
        const read = data.cached?.[name];
        const label = add(types, "p", name + " · " + n.toLocaleString("ru"));
        if (read) add(label, "span", "\nИз кэша · " + read.toLocaleString("ru"), "act-muted");
      }
    }
    const details = section("modules", "Включённые модули · " + data.modules.length);
    for (const name of data.modules) add(details, "p", name);
    for (const name of data.broken) add(fragment, "p", "Ошибка загрузки · " + name, "act-warn");
    body.replaceChildren(fragment);
    body.scrollTop = scroll;
  }
  return {init, hide, render};
})();

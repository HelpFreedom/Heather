"use strict";

// История открывается поверх ленты. Текущая прокрутка, новые реплики и ввод остаются на месте.
const Library = (() => {
  let seq = 0, timer, current, pane, body;
  function hide() {
    if (!pane || pane.hidden) return false;
    pane.hidden = true;
    body.replaceChildren();
    seq++;
    clearTimeout(timer);
    return true;
  }
  function find(mode, value = "", id = null, before = null) {
    current = {mode, value, id};
    if (!before) body.replaceChildren(el("p", "", "Ищу…"));
    send({cmd: "library", mode, value, id, before, seq: ++seq});
    clearTimeout(timer);
    timer = setTimeout(() => {
      body.replaceChildren(el("p", "", "Нет ответа от компьютера. Проверь связь."));
    }, 15000);
  }
  function open(id) {
    Activity.hide();
    if (ST.open) closeSettings();
    MemoryMap.hide();
    pane.hidden = false;
    find(id ? "around" : "search", "", id);
    if (!id) $("#lib-query").focus();
  }
  function render(data) {
    if (!pane || pane.hidden || seq !== data.seq) return;
    clearTimeout(timer);
    const frag = document.createDocumentFragment();
    if (data.promises) {
      const header = el("p");
      header.textContent = data.promises.length ?
        "Возможные обещания из переписки. Упоминание результата ещё не подтверждает выполнение." :
        "В доступной переписке обещаний не нашлось.";
      frag.append(header);
      for (const entry of data.promises) {
        const source = el("button", "lib-when");
        source.textContent = entry.text;
        source.onclick = () => open(entry.id);
        const status = el(entry.result ? "button" : "small");
        status.textContent = entry.status + (entry.result ? " · К сообщению" : "");
        if (entry.result) status.onclick = () => open(entry.result);
        const block = el("article");
        block.append(source, status);
        frag.append(block);
      }
      body.replaceChildren(frag);
      body.scrollTop = 0;
      return;
    }
    const rows = current.mode === "around" ? [...data.messages].reverse() : data.messages;
    if (!rows.length) frag.append(el("p", "", "Ничего не найдено"));
    for (const row of rows) {
      const when = el("button", "lib-when");
      when.textContent = new Date(row.ts * 1000).toLocaleString("ru") + " · К сообщению";
      when.onclick = () => open(row.id);
      const node = msgNode(row);
      if (row.id === current.id) node.classList.add("selected");
      frag.append(when, node);
    }
    if (data.before) {
      const older = el("button", "", "Ещё раньше");
      older.onclick = () => find(current.mode, current.value, current.id, data.before);
      frag.append(older);
    }
    body.replaceChildren(frag);
    body.scrollTop = 0;
    body.querySelector(".selected")?.scrollIntoView({block: "center"});
  }
  function reply(row) {
    S.quote = row ? {id: row.id, text: row.text.slice(0, 100) || "Вложение"} : null;
    const chip = $("#reply-ref");
    chip.hidden = !S.quote;
    chip.textContent = S.quote ? "×  В ответ · " + S.quote.text : "";
    if (row) {
      hide();
      $("#input").focus();
    }
    saveDraft();
  }
  function star(node, on) {
    node.textContent = on ? "★" : "☆";
    node.setAttribute("aria-pressed", String(on));
    node.title = on ? "Убрать из избранного" : "В избранное";
    node.setAttribute("aria-label", node.title);
  }
  function controls(meta, row) {
    const favorite = el("button", "lib-star");
    star(favorite, !!row.favorite);
    favorite.onclick = () => send({cmd:"library", mode:"favorite", id:row.id,
        value:favorite.getAttribute("aria-pressed") !== "true"});
    const respond = el("button", "lib-answer", "↩");
    respond.title = "Ответить";
    respond.setAttribute("aria-label", respond.title);
    respond.onclick = () => reply(row);
    meta.prepend(favorite, respond);
  }
  function change(m) {
    if (Number.isSafeInteger(m.id)) {
      for (const button of document.querySelectorAll('[data-id="' + m.id + '"] .lib-star')) star(button, m.value);
    }
  }
  function init() {
    pane = $("#library");
    body = $("#lib-results");
    $("#act-library").onclick = () => open();
    $("#lib-close").onclick = hide;
    $("#reply-ref").onclick = () => reply(null);
    $("#lib-promises").onclick = () => find("promises");
    $("#lib-stars").onclick = () => find("stars");
    $("#lib-gallery").onclick = () => find("gallery");
    $("#lib-date").onchange = e => { if (e.target.value) find("day", e.target.value); };
    $("#lib-search").onsubmit = e => {
      e.preventDefault();
      $("#lib-query").blur();
      find("search", $("#lib-query").value);
    };
  }
  return {init, hide, open, render, reply, controls, change};
})();

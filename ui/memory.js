"use strict";

const MemoryMap = (() => {
  const kinds = {
    note: ["Память", [161, 160, 255]], lesson: ["Уроки", [88, 223, 205]],
    diary: ["Дневник", [229, 153, 229]], chat: ["Переписка", [124, 169, 246]],
    meta: ["Методы", [241, 197, 120]],
  };
  const relations = {
    semantic: "Смысловая близость", group: "Общий источник", branch: "Ветка исследования",
    correction: "Поправка", related: "Связанный приём", conflict: "Противоречие",
    duplicate: "Объединённый урок",
    related_to: "Связано по теме", supports: "Подтверждает", contradicts: "Противоречит",
    supersedes: "Заменяет", extends: "Дополняет", applies_to: "Применимо к задаче",
    derived_from: "Получено на основе", requires: "Требует",
  };
  const reviewable = new Set(["semantic", "related", "conflict"]);
  const home = { yaw: -.36, pitch: .24, scale: 1, dx: 0, dy: 0 };
  const view = { ...home };
  const $ = id => document.getElementById(id);
  const tint = (rgb, opacity = 1) => "rgba(" + rgb.join(",") + "," + opacity + ")";
  const clamp = (n, lo, hi) => Math.max(lo, Math.min(hi, n));
  let dispatch, resized, panel, canvas, ctx, open = false, serial = 0, timer = 0, frame = 0;
  let nodes = [], byId = new Map(), edges = [], matches = new Set(), query = "", active = "all";
  let selected = "", details = null, projected = new Map(), drag = null, total = 0, indexed = 0;
  let reviewNotice = "";

  function element(tag, text, cls) {
    const el = document.createElement(tag);
    if (text) el.textContent = text;
    if (cls) el.className = cls;
    return el;
  }

  function seed(text) {
    let v = 2166136261;
    for (let i = 0; i < text.length; i++) v = Math.imul(v ^ text.charCodeAt(i), 16777619);
    return v >>> 0;
  }

  function random(v) {
    return () => {
      v = (Math.imul(v, 1664525) + 1013904223) >>> 0;
      return v / 4294967296;
    };
  }

  const stars = Array.from({ length: 185 }, (_, i) => {
    const rng = random(seed("heather" + i));
    return [rng(), rng(), rng() * .45 + .08, rng() * 1.15 + .15];
  });

  function layout() {
    const groups = new Map();
    for (const node of nodes) {
      const key = node.kind + "/" + node.group;
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(node);
    }
    const cells = [...groups.entries()].sort(([a], [b]) => a.localeCompare(b));
    for (let i = 0; i < cells.length; i++) {
      const [key, group] = cells[i];
      const rng = random(seed(key));
      const sweep = i * 2.39996323;
      const rad = .20 + .92 * Math.sqrt((i + .55) / Math.max(cells.length, 1));
      const x = Math.cos(sweep) * rad * 1.18;
      const y = Math.sin(sweep) * rad * .79;
      const z = (rng() * 2 - 1) * .72;
      for (let j = 0; j < group.length; j++) {
        const node = group[j], r = random(seed(node.id));
        const spread = group.length <= 1 ? 0 : Math.min(.28, .07 + group.length * .012);
        const a = j * 2.39996323 + r() * .5;
        const d = spread * Math.sqrt((j + .35) / group.length);
        node.pos = [x + d * Math.cos(a), y + d * Math.sin(a), z + (r() - .5) * spread * 2.2];
        node.colour = kinds[node.kind]?.[1] || [171, 171, 222];
        node.glow = r();
      }
    }
  }

  function ask() {
    const text = $("memory-query").value.trim();
    const history = $("memory-history").getAttribute("aria-pressed") === "true";
    dispatch({ cmd: "memory_graph", request: ++serial, query: text, focus: text === query ? selected : "", history });
  }

  function schedule() {
    if (open && !frame) frame = requestAnimationFrame(() => { frame = 0; draw(); });
  }

  function fit() {
    if (!open) return;
    const w = canvas.clientWidth, h = canvas.clientHeight;
    const ratio = Math.min(2, window.devicePixelRatio || 1);
    if (w && h && (canvas.width !== Math.round(w * ratio) ||
                   canvas.height !== Math.round(h * ratio))) {
      canvas.width = Math.round(w * ratio);
      canvas.height = Math.round(h * ratio);
    }
    schedule();
  }

  function isVisible(node) { return !!node && (active === "all" || node.kind === active); }

  function project(node, w, h) {
    const [x, y, z] = node.pos;
    const cy = Math.cos(view.yaw), sy = Math.sin(view.yaw);
    const cp = Math.cos(view.pitch), sp = Math.sin(view.pitch);
    const xx = x * cy - z * sy, z0 = x * sy + z * cy;
    const yy = y * cp - z0 * sp, zz = y * sp + z0 * cp;
    const depth = 3.45 / (3.45 - zz);
    const span = Math.min(w * .38, h * .52) * view.scale;
    return { node, x: w * .50 + view.dx + xx * depth * span,
      y: h * .51 + view.dy + yy * depth * span, z: zz, depth };
  }

  function draw() {
    const w = canvas.clientWidth, h = canvas.clientHeight;
    if (!ctx || !w || !h) return;
    ctx.setTransform(canvas.width / w, 0, 0, canvas.height / h, 0, 0);
    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = "#b3bbed";
    for (const [x, y, opacity, r] of stars) {
      ctx.globalAlpha = opacity;
      ctx.fillRect(x * w, y * h, r, r);
    }
    ctx.globalAlpha = 1;

    projected = new Map(nodes.filter(isVisible).map(n => [n.id, project(n, w, h)]));
    const linked = new Set();
    for (const edge of edges) {
      const a = projected.get(edge.from), b = projected.get(edge.to);
      if (!a || !b || verdict(edge) === "dismissed") continue;
      const focus = edge.from === selected || edge.to === selected;
      if (focus) { linked.add(edge.from); linked.add(edge.to); }
      const tentative = (reviewable.has(edge.kind) || edge.relationship_status) && verdict(edge) !== "confirmed";
      const alpha = focus ? .75 : selected || query ? .075 : tentative ? .12 : .23;
      const colours = {conflict: [240,130,152], contradicts: [240,130,152],
        supports: [130,226,176], supersedes: [243,191,112], extends: [170,163,248]};
      ctx.strokeStyle = tint(colours[edge.kind] || a.node.colour, alpha);
      ctx.lineWidth = focus ? 1.25 : tentative ? .57 : .88;
      ctx.setLineDash(tentative ? [4, 3] : []);
      ctx.beginPath();
      ctx.moveTo(a.x, a.y);
      ctx.lineTo(b.x, b.y);
      ctx.stroke();
    }
    ctx.setLineDash([]);
    const order = [...projected.values()].sort((a, b) => a.z - b.z);
    for (const p of order) {
      const n = p.node, focus = selected === n.id, hit = matches.has(n.id);
      const lit = focus || hit || linked.has(n.id);
      let fade = selected || query ? (lit ? 1 : .23) : .69 + p.depth * .15;
      const r = (focus ? 5.2 : hit ? 4.1 : 1.3 + n.glow * 1.35) *
                clamp(p.depth, .72, 1.45) * clamp(Math.sqrt(view.scale), .7, 1.6);
      const spread = r * (lit ? 4.3 : 3);
      const halo = ctx.createRadialGradient(p.x, p.y, 0, p.x, p.y, spread);
      halo.addColorStop(0, tint(n.colour, .82 * fade));
      halo.addColorStop(.29, tint(n.colour, .38 * fade));
      halo.addColorStop(1, tint(n.colour, 0));
      ctx.fillStyle = halo;
      ctx.fillRect(p.x - spread, p.y - spread, spread * 2, spread * 2);
      ctx.fillStyle = tint(n.colour.map(c => Math.round(c * .68 + 255 * .32)), fade);
      ctx.beginPath(); ctx.arc(p.x, p.y, r, 0, Math.PI * 2); ctx.fill();
      if (focus) {
        ctx.strokeStyle = tint(n.colour, .76);
        ctx.lineWidth = 1;
        ctx.beginPath(); ctx.arc(p.x, p.y, r + 5.5, 0, Math.PI * 2); ctx.stroke();
      }
      p.r = r;
    }
    const current = projected.get(selected);
    if (current) paintLabel(current.node.title, current.x, current.y, w, h);
    if (!order.length) {
      ctx.font = "14px system-ui";
      ctx.textAlign = "center";
      ctx.fillStyle = "#a8add0";
      ctx.fillText("Здесь пока нет записей", w / 2, h / 2);
      ctx.textAlign = "left";
    }
  }

  function paintLabel(title, anchorX, anchorY, w, h) {
    ctx.font = "600 12px system-ui";
    const text = title.length > 43 ? title.slice(0, 41) + "…" : title;
    const width = Math.min(w - 16, ctx.measureText(text).width + 19);
    const x = clamp(anchorX + 14, 8, w - width - 8), y = clamp(anchorY - 29, 8, h - 31);
    ctx.fillStyle = "#131628ed";
    ctx.fillRect(x, y, width, 25);
    ctx.strokeStyle = "#aaaff866";
    ctx.strokeRect(x + .5, y + .5, width - 1, 24);
    ctx.fillStyle = "#e1e3fc";
    ctx.fillText(text, x + 9, y + 16, width - 17);
  }

  function choose(id) {
    const changed = selected !== id;
    if (changed) {
      $("memory-inspector").scrollTop = 0;
      reviewNotice = "";
    }
    if (id && active !== "all" && !isVisible(byId.get(id))) pickKind("all");
    selected = id;
    details = null;
    if (id) {
      dispatch({ cmd: "memory_detail", id });
    }
    if (changed) ask();
    inspector();
    schedule();
  }

  function verdict(edge) { return edge.owner || edge.check; }

  function edgeLabel(edge, kind) {
    if (edge.kind === "group" && kind === "chat") return "Один день переписки";
    const label = relations[edge.kind];
    if (edge.owner === "confirmed") return label + " · подтверждено вами";
    if (edge.owner === "dismissed") return label + " · отклонено вами";
    if (edge.check === "confirmed" && edge.origin === "study_context") return label + " · сверено по источнику";
    if (edge.check === "confirmed") return label + (["owner", "study_feedback"].includes(edge.origin) ?
      " · подтверждено вами" : " · сверено по карточкам");
    if (edge.check === "dismissed") return label + (edge.origin === "owner" ?
      " · отклонено вами" : " · отклонено при сверке");
    if (edge.relationship_status === "candidate") return label + " · кандидат";
    if (edge.check === "uncertain") return label + " · недостаточно данных";
    return edge.kind === "conflict" || edge.kind === "related" || edge.relationship_status === "proposed"
      ? label + " · гипотеза" : label;
  }

  const origins = {study_context: "Локальный поиск", study_topic: "Сводка исследования",
    study_feedback: "Отметка о применении", study: "Самообучение", owner: "Проверка владельцем"};

  function learnList(target, items) {
    const list = element("div", "", "memory-list");
    for (const item of items) {
      const button = element("button", item.title);
      button.type = "button";
      for (const text of item.labels || [item.note]) {
        if (text) button.appendChild(element("small", text));
      }
      button.onclick = () => choose(item.id);
      list.appendChild(button);
      if (item.edge && (reviewable.has(item.edge.kind) || item.edge.relationship_status)) {
        const edge = item.edge;
        const actions = element("div", "", "memory-feedback memory-link-actions");
        actions.setAttribute("role", "group");
        actions.setAttribute("aria-label", item.title);
        for (const [vote, title] of [["confirmed", "Подтвердить"], ["dismissed", "Отклонить"]]) {
          const owner = edge.owner || (edge.origin === "owner" ? edge.check : "");
          const action = element("button", owner === vote ? "Снять отметку" : title);
          action.type = "button";
          action.setAttribute("aria-pressed", String(owner === vote));
          action.onclick = () => dispatch({ cmd: "memory_link_review", from: edge.from,
            to: edge.to, kind: edge.kind, version: edge.version, verdict: owner === vote ? null : vote,
            typed: !!edge.relationship_status });
          actions.appendChild(action);
        }
        list.appendChild(actions);
      }
    }
    target.appendChild(list);
  }

  function inspector() {
    const box = $("memory-inspector");
    const node = byId.get(selected);
    const scroll = box.scrollTop;
    box.replaceChildren();
    if (!node) {
      box.appendChild(element("h2", query ? "Результаты поиска" : "Записи на карте"));
      const picks = (query ? [...matches].map(k => byId.get(k)) : nodes)
        .filter(isVisible).slice(0, 12);
      if (picks.length) learnList(box, picks.map(n => ({id: n.id, title: n.title, note: kinds[n.kind]?.[0]})));
      else box.appendChild(element("p", query ? "Подходящих записей нет" : "Записи появятся после чтения памяти",
                                   "memory-meta"));
      return;
    }
    const d = details || node;
    box.append(element("p", d.study_status || kinds[d.kind]?.[0], "memory-meta"), element("h2", d.title),
               element("p", d.origin, "memory-meta"));
    if (d.stats) {
      const grid = element("div", "", "memory-stats");
      for (const [key, title] of [["applied", "Применений"], ["confirmed_success", "Успехов подтверждено"],
                                  ["confirmed_errors", "Ошибок подтверждено"]]) {
        const item = element("span", title);
        item.prepend(element("b", String(d.stats[key] || 0)));
        grid.appendChild(item);
      }
      box.appendChild(grid);
      for (const [key, title] of [["finding", "Вывод"], ["method", "Приём"], ["practice", "Проверка"],
                                  ["caveat", "Ограничение"]]) {
        if (d[key]) box.append(element("h3", title), element("p", d[key]));
      }
      if (d.topic) {
        box.append(element("h3", "Тема исследования"), element("p", d.topic.title));
        if (d.topic.claims.length) learnList(box, d.topic.claims);
        if (d.topic.open.length) {
          box.append(element("h3", "Открытые вопросы"));
          const list = element("ul");
          for (const gap of d.topic.open) list.append(element("li", gap));
          box.append(list);
        }
      }
      if (d.source_date) box.appendChild(element("p", "Дата источника · " + d.source_date, "memory-meta"));
      if (d.stats.recent.length) box.appendChild(element("h3", "Последние применения"));
      for (const use of d.stats.recent) {
        box.appendChild(element("p", use.evidence));
        const observed = use.owner || use.reply_outcome;
        if (observed === "unattributed") {
          box.appendChild(element("p", "Реплика относится к другой задаче", "memory-meta"));
        } else if (observed) {
          const origin = use.owner ? "Отметка владельца" : "Реплика владельца в чате";
          const label = observed === "success" ? "Подтверждён результат" : "Подтверждена ошибка";
          box.appendChild(element("p", label + " · " + origin, "memory-meta"));
        } else if (use.reported !== "applied") {
          const label = use.reported === "success" ? "Хизер наблюдала успех" : "Хизер наблюдала ошибку";
          box.appendChild(element("p", label + " · данных для подтверждения пока мало", "memory-meta"));
        }
        const actions = element("div", "", "memory-feedback");
        const choices = [["success", "Сработало"], ["error", "Ошибка"]];
        if (use.reply_outcome || use.owner === "unattributed") choices.push(["unattributed", "Не об этом уроке"]);
        for (const [outcome, value] of choices) {
          const button = element("button", value);
          button.type = "button";
          button.setAttribute("aria-pressed", String(use.owner === outcome));
          button.onclick = () => dispatch({ cmd: "memory_feedback", id: d.id,
            message_id: use.message_id, outcome: use.owner === outcome ? null : outcome });
          actions.appendChild(button);
        }
        box.appendChild(actions);
      }
    } else {
      box.appendChild(element("p", d.text, "memory-detail-text"));
    }
    const linked = edges.filter(e => e.from === selected || e.to === selected).map(e => {
      const other = byId.get(e.from === selected ? e.to : e.from);
      return other && { id: other.id, title: other.title, edge: e,
        crossKind: other.kind !== node.kind,
        labels: [edgeLabel(e, node.kind), e.origin ? other.origin + " · " + (origins[e.origin] || e.origin) : other.origin,
                 e.reason || e.note] };
    }).filter(Boolean);
    if (linked.length) {
      box.appendChild(element("h3", "Связи · " + linked.length));
      if (reviewNotice) box.appendChild(element("p", reviewNotice, "memory-meta"));
      linked.sort((a, b) => Number(verdict(a.edge) === "dismissed") - Number(verdict(b.edge) === "dismissed")
        || Number(b.crossKind) - Number(a.crossKind)
        || Number(verdict(b.edge) === "confirmed") - Number(verdict(a.edge) === "confirmed")
        || Number(reviewable.has(b.edge.kind)) - Number(reviewable.has(a.edge.kind)));
      learnList(box, linked.slice(0, 20));
    }
    box.scrollTop = scroll;
  }

  function pickKind(kind) {
    active = kind;
    for (const button of $("memory-filters").children) {
      button.setAttribute("aria-pressed", String(button.dataset.kind === kind));
    }
    if (selected && !isVisible(byId.get(selected))) {
      selected = "";
      details = null;
    }
    inspector();
    schedule();
  }

  function zoom(factor) { view.scale = clamp(view.scale * factor, .44, 4); schedule(); }

  function init(send, onResize) {
    dispatch = send; resized = onResize;
    panel = $("memory-map");
    canvas = $("memory-canvas");
    ctx = canvas.getContext("2d");
    panel.querySelector(".memory-emblem").innerHTML = ICONS.memory;
    panel.querySelector(".memory-search-icon").innerHTML = ICONS.search;
    $("memory-back").onclick = () => hide(true);
    $("memory-reload").onclick = ask;
    $("memory-history").onclick = event => {
      const button = event.currentTarget;
      button.setAttribute("aria-pressed", String(button.getAttribute("aria-pressed") !== "true"));
      ask();
    };
    $("memory-plus").onclick = () => zoom(1.22);
    $("memory-minus").onclick = () => zoom(1 / 1.22);
    $("memory-center").onclick = () => { Object.assign(view, home); schedule(); };
    const filters = $("memory-filters");
    for (const [key, title] of [["all", "Все"], ...Object.entries(kinds).map(([k, v]) => [k, v[0]])]) {
      const button = element("button", title);
      button.type = "button"; button.dataset.kind = key;
      button.setAttribute("aria-pressed", String(key === "all"));
      button.onclick = () => pickKind(key);
      filters.appendChild(button);
    }
    const input = $("memory-query");
    input.oninput = () => { clearTimeout(timer); timer = setTimeout(ask, 230); };
    canvas.onpointerdown = e => {
      drag = { id: e.pointerId, x: e.clientX, y: e.clientY, distance: 0, pan: e.shiftKey || e.button !== 0 };
      canvas.setPointerCapture(e.pointerId);
    };
    canvas.onpointermove = e => {
      if (!drag || drag.id !== e.pointerId) return;
      const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
      drag.x = e.clientX; drag.y = e.clientY; drag.distance += Math.hypot(dx, dy);
      if (drag.pan) { view.dx += dx; view.dy += dy; }
      else { view.yaw += dx * .009; view.pitch = clamp(view.pitch + dy * .009, -1.55, 1.55); }
      schedule();
    };
    canvas.onpointerup = e => {
      if (!drag || drag.id !== e.pointerId) return;
      if (drag.distance < 5 && !drag.pan) {
        const rect = canvas.getBoundingClientRect();
        let nearest = "", distance = 18;
        for (const [id, p] of projected) {
          const d = Math.hypot(e.clientX - rect.left - p.x, e.clientY - rect.top - p.y);
          if (d < distance) { nearest = id; distance = d; }
        }
        choose(nearest);
      }
      drag = null;
    };
    canvas.onpointercancel = () => { drag = null; };
    canvas.oncontextmenu = e => e.preventDefault();
    canvas.addEventListener("wheel", e => { e.preventDefault(); zoom(Math.exp(-e.deltaY * .0014)); },
                            { passive: false });
    canvas.addEventListener("keydown", e => {
      const moves = { ArrowLeft: [-.1, 0], ArrowRight: [.1, 0], ArrowUp: [0, -.1], ArrowDown: [0, .1] };
      if (moves[e.key]) {
        e.preventDefault(); view.yaw += moves[e.key][0]; view.pitch += moves[e.key][1]; schedule();
      } else if (e.key === "+" || e.key === "-") zoom(e.key === "+" ? 1.2 : 1 / 1.2);
    });
    new ResizeObserver(fit).observe(canvas);
  }

  function show() {
    if (open) return;
    open = true;
    document.body.classList.add("memory-on");
    panel.hidden = false;
    $("memory-health").textContent = "Загрузка записей…";
    $("memory-query").value = "";
    query = ""; matches.clear(); selected = ""; details = null;
    reviewNotice = "";
    pickKind("all");
    ask();
    requestAnimationFrame(() => { fit(); $("memory-query").focus(); resized(); });
  }

  function hide(back = false) {
    if (!open) return;
    open = false; ++serial; clearTimeout(timer);
    document.body.classList.remove("memory-on");
    panel.hidden = true;
    nodes = []; edges = []; byId.clear(); matches.clear(); projected.clear();
    selected = ""; details = null;
    $("memory-inspector").replaceChildren();
    $("memory-legend").replaceChildren();
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    if (back) $("input").focus();
    resized();
  }

  function receive(message) {
    if (!open) return;
    if (message.type === "memory_link_reviewed") {
      reviewNotice = message.ok ? "" : "Связь изменилась или вышла из текущей выборки. Карта обновлена.";
      ask();
    } else if (message.type === "memory_reset") {
      nodes = []; edges = []; byId.clear(); matches.clear(); selected = ""; details = null;
      inspector(); schedule(); ask();
    } else if (message.type === "memory_graph" && message.request === serial) {
      nodes = message.nodes || []; edges = message.edges || [];
      byId = new Map(nodes.map(n => [n.id, n]));
      matches = new Set(message.matches || []);
      total = message.total || 0; indexed = message.indexed || 0;
      if (query !== (message.query || "") || !byId.has(selected)) { selected = ""; details = null; }
      query = message.query || "";
      const health = $("memory-health");
      const count = query ? "Найдено " + matches.size : nodes.length + " на карте из " + total;
      health.textContent = count + " · " + (indexed ? "по смыслу и словам" : "по словам") +
        (indexed > 0 && indexed < total ? " · индекс " + indexed + "/" + total : "");
      const legend = $("memory-legend");
      legend.replaceChildren();
      for (const [kind, [name, colour]] of Object.entries(kinds)) {
        if (!nodes.some(n => n.kind === kind)) continue;
        const row = element("span", name);
        const dot = element("i", "", "memory-dot"); dot.style.color = tint(colour);
        row.prepend(dot); legend.appendChild(row);
      }
      layout(); inspector(); fit();
    } else if (message.type === "memory_detail" && message.id === selected) {
      details = message.detail;
      inspector();
      if (message.refresh_links) ask();
    }
  }

  return { init, show, hide, receive, isOpen: () => open };
})();

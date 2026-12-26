"use strict";

// This function runs in an isolated browser world. The main page never receives native messages.
function researchPage(command, expectedUrl, args) {
  const actual = new URL(location.href);
  actual.hash = "";
  if (actual.href !== expectedUrl || !document.body) {
    return {error: "document_changed"};
  }
  if (!["text/html", "text/plain", "application/xhtml+xml"].includes(document.contentType)) return {error: "page_inaccessible"};

  const excluded = "script,style,noscript,template,iframe,canvas,svg,textarea,input,select,[contenteditable],[aria-hidden='true']";
  const visibility = new WeakMap();
  function shown(node) {
    if (!node || node.nodeType !== Node.ELEMENT_NODE) return true;
    if (visibility.has(node)) return visibility.get(node);
    const style = getComputedStyle(node);
    const visible = !node.matches(excluded) && !node.hidden && style.display !== "none" &&
      style.visibility === "visible" && style.opacity !== "0" && style.contentVisibility !== "hidden" && shown(node.parentElement);
    visibility.set(node, visible);
    return visible;
  }

  const navigation = "nav,header,footer,aside,[role='navigation'],[role='banner'],[role='complementary']";
  const modals = "dialog,[role='dialog'],[aria-modal='true']";
  const noise = `${navigation},${modals}`;
  const searchSelector = "input[type='search'],input[type='text'][role='searchbox'],input:not([type])[role='searchbox']";
  const detailsSelector = "details > summary";

  function fieldIsPublic(node) {
    const labels = [node.name, node.id, node.getAttribute("aria-label"), node.autocomplete].join(" ");
    return !node.disabled && !node.readOnly && !/pass(word)?|secret|token|auth|user|login|email|phone|card|payment|credential/i.test(labels) &&
      !node.form?.querySelector("input[type='password'],[autocomplete='one-time-code'],[autocomplete^='cc-']");
  }

  function active(node, searchInput = false) {
    return Boolean(node && shown(searchInput ? node.parentElement : node) && node.getClientRects().length &&
      !node.closest("[inert], [hidden], [aria-hidden='true'], [aria-disabled='true']") &&
      (!searchInput || (getComputedStyle(node).visibility === "visible" && getComputedStyle(node).opacity !== "0")));
  }

  function byId(node) {
    return /^[a-z][a-z0-9_-]{0,79}$/i.test(node.id) ? "#" + node.id : "";
  }

  function labelOf(node) {
    return (node.getAttribute("aria-label") || node.innerText || node.getAttribute("title") || "")
      .replace(/\s+/g, " ").trim().slice(0, 200);
  }

  function publicSearch(node, text = "") {
    const form = node.form;
    if (actual.protocol !== "https:" || !form || form.method !== "get" || !fieldIsPublic(node) ||
        !/^(?:q|query|search|s|keyword|keywords|search_query|searchtext|term|text)$/i.test(node.name)) return null;
    if (Array.from(form.elements).some(field => field !== node && field.name && !field.disabled &&
        !["hidden", "button", "submit", "reset"].includes(field.type))) return null;
    let target;
    try { target = new URL(form.getAttribute("action") || actual.pathname, actual); } catch { return null; }
    if (target.origin !== actual.origin || target.username || target.password || target.search || target.hash) return null;
    if (text) target.searchParams.set(node.name, text);
    return target.href;
  }

  const exportButtons = "a[download],button[type='submit'],form button:not([type]),input[type='submit']";
  function exportTarget(node) {
    if (!node || !node.matches(exportButtons) || !active(node, node.tagName === "INPUT") || node.disabled) return null;
    if (node.matches("a[download]")) return node.hasAttribute("ping") ? null : node.href;
    if (!/(?:download|export|скачать|выгруз|экспорт)/i.test(labelOf(node) || node.value || "")) return null;
    const form = node.form;
    if (!form || (node.getAttribute("formmethod") || form.method).toLowerCase() !== "get" ||
        form.querySelector("input[type=password],input[type=file],input[type=email],[autocomplete=one-time-code]")) return null;
    const target = new URL(node.getAttribute("formaction") || form.action || actual.href, actual);
    if (target.origin !== actual.origin || target.username || target.password) return null;
    // Only the successful fields of this exact GET form, including the selected submit button.
    for (const [key, value] of new FormData(form, node)) {
      if (typeof value !== "string" || value.length > 160 || /pass|secret|token|auth|email|phone|credential|session|key/i.test(key)) return null;
      target.searchParams.append(key, value);
    }
    return target.href;
  }

  if (command === "download_target") {
    const node = /^#[a-z][a-z0-9_-]{0,79}$/i.test(args.selector) ? document.querySelector(args.selector) :
      globalThis.heatherObservedExports?.get(args.selector);
    const url = exportTarget(node);
    return url ? {url} : {error: "target_unavailable"};
  }

  function controls() {
    const found = [];
    for (const [kind, candidates] of [["details", detailsSelector], ["search", searchSelector]]) {
      const nodes = document.querySelectorAll(candidates);
      for (const node of Array.from(nodes).slice(0, 30)) {
        const searchInput = kind === "search";
        if (!active(node, searchInput) || (searchInput && !fieldIsPublic(node))) continue;
        if (!searchInput && node.parentElement.firstElementChild !== node) continue;
        const selector = byId(node) || (!searchInput && byId(node.parentElement) ? byId(node.parentElement) + " > summary" : "") ||
          (nodes.length === 1 ? (searchInput ? (node.type === "search" ? "input[type='search']" : "input[role='searchbox']")
            : detailsSelector) : "");
        if (!selector || document.querySelector(selector) !== node) continue;
        const label = (node.getAttribute("aria-label") || node.getAttribute("placeholder") || node.innerText || "")
          .replace(/\s+/g, " ").trim().slice(0, 160);
        const item = {kind, selector, label};
        if (!searchInput) item.expanded = node.parentElement.open;
        if (searchInput && publicSearch(node)) item.site_search = true;
        found.push(item);
        if (found.length >= 12) return found;
      }
    }
    const exports = new Map();
    for (const node of Array.from(document.querySelectorAll(exportButtons)).slice(0, 60)) {
      const url = exportTarget(node);
      if (!url || found.length >= 12) continue;
      const selector = byId(node) || "@" + crypto.randomUUID();
      exports.set(selector, node);
      found.push({kind: "download", selector, label: (labelOf(node) || node.value || "Скачать").slice(0, 160)});
    }
    globalThis.heatherObservedExports = exports;
    return found;
  }

  function extract(viewportOnly) {
    const onScreen = new WeakMap();
    function inViewport(node) {
      if (!viewportOnly || !node) return true;
      if (!onScreen.has(node)) {
        const box = node.getBoundingClientRect();
        onScreen.set(node, box.bottom > 0 && box.top < window.innerHeight && box.right > 0 && box.left < window.innerWidth);
      }
      return onScreen.get(node);
    }
    const primary = Array.from(document.querySelectorAll("main,[role='main'],article,#docContent,#main-content,#content")).slice(0, 20).find(
      node => !node.closest(noise) && shown(node) && node.getClientRects().length > 0 && inViewport(node) && node.textContent.trim());
    const root = primary || document.body;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT, {
      acceptNode(node) {
        const closed = node.parentElement?.closest("details:not([open])");
        const summary = closed?.querySelector(":scope > summary");
        if (closed && !summary?.contains(node)) return NodeFilter.FILTER_REJECT;
        if (node.nodeType === Node.ELEMENT_NODE && (!shown(node) || node.matches(noise))) return NodeFilter.FILTER_REJECT;
        return NodeFilter.FILTER_ACCEPT;
      },
    });
    const snippets = [];
    const links = {content: [], section: [], navigation: [], external: []};
    const seenLinks = new Set();
    function collectLink(link) {
      if (link.closest(modals) || link.closest("details:not([open])") && !link.closest("summary") ||
          !active(link) || !inViewport(link) || seenLinks.has(link.href) || link.href.length > 2048) return;
      let url;
      try { url = new URL(link.href); } catch { return; }
      if (!/^https?:$/.test(url.protocol)) return;
      const text = labelOf(link);
      if (!text) return;
      const local = url.origin === actual.origin;
      const section = local && url.pathname === actual.pathname && url.search === actual.search && Boolean(url.hash);
      const kind = section ? "section" : !local ? "external" :
        (!root.contains(link) || link.closest(navigation)) ? "navigation" : "content";
      if (links[kind].length >= (kind === "content" ? 32 : 12)) return;
      seenLinks.add(link.href);
      links[kind].push({url: link.href, text, kind});
    }
    let text = "";
    let visited = 0;
    let node;
    while (visited++ < 12_000 && (node = walker.nextNode())) {
      if (node.nodeType === Node.TEXT_NODE) {
        if (text.length < 40_000 && inViewport(node.parentElement)) {
          text += node.data.slice(0, 40_000 - text.length).replace(/\s+/g, " ");
        }
        continue;
      }
      if (!inViewport(node)) continue;
      if (text.length < 40_000 && node.matches("h1,h2,h3,h4,h5,h6,p,div,li,dt,dd,blockquote,tr,pre,br,section")) text += "\n";
      if (text.length < 40_000 && node.matches("td,th") && node.previousElementSibling) text += " | ";
      if (snippets.length < 12 && node.matches("pre,code:not(pre code)") && node.getClientRects().length > 0) {
        const code = node.innerText.slice(0, 2200).trim();
        if (code && !snippets.some(entry => entry.text === code)) snippets.push({text: code});
      }
    }
    const candidates = document.querySelectorAll("a[href]:not([download]):not([ping])");
    for (let i = 0; i < Math.min(candidates.length, 1200); i++) collectLink(candidates[i]);
    const orderedLinks = [...links.content.slice(0, 16), ...links.section.slice(0, 8), ...links.navigation.slice(0, 8),
      ...links.external, ...links.content.slice(16), ...links.section.slice(8), ...links.navigation.slice(8)].slice(0, 52);
    const pending = "[aria-busy='true'],[role='progressbar']:not([aria-valuenow]),progress:not([value])";
    const waiting = document.readyState === "loading" || root.matches(pending) ||
      Array.from(root.querySelectorAll(pending)).slice(0, 20).some(node => active(node));
    const overlay = Array.from(document.querySelectorAll("dialog[open], [role='dialog'][aria-modal='true']"))
      .slice(0, 10).some(node => active(node));
    const scroll = document.scrollingElement;
    return {title: document.title.slice(0, 250), text: text.trim().replace(/\n(?: *\n)+/g, "\n\n"),
      snippets, links: orderedLinks, waiting,
      controls: controls(), overlay, scroll: {position: Math.round(scroll?.scrollTop || 0),
        maximum: Math.max(0, Math.round((scroll?.scrollHeight || 0) - (scroll?.clientHeight || 0)))}};
  }

  if (command === "inspect") return extract(args.viewport === true);
  if (command === "scroll") {
    if (!Number.isInteger(args.delta_y) || !args.delta_y || Math.abs(args.delta_y) > 1800) return {error: "bad_argument"};
    window.scrollBy({top: args.delta_y, behavior: "instant"});
    return {scrolled: true};
  }
  if (!(typeof args.selector === "string" && args.selector.length <= 140) || /[:,*\\]/.test(args.selector)) return {error: "invalid_selector"};
  let node;
  try { node = document.querySelector(args.selector); } catch { return {error: "invalid_selector"}; }
  const searchInput = node?.matches(searchSelector);
  if (!active(node, searchInput)) return {error: "target_unavailable"};

  if (command === "search_site") {
    const target = searchInput && publicSearch(node, args.text);
    return target ? {navigate: target} : {error: "unsafe_target"};
  }

  if (command === "fill") {
    if (!searchInput || !fieldIsPublic(node)) {
      return {error: "unsafe_target"};
    }
    // Populate a draft only. Do not focus the page or dispatch input, change, key or submit events.
    node.value = args.text;
    return {filled: true};
  }

  const summary = node.closest("details > summary");
  if (command === "click" && summary && !node.closest("a,button,input,textarea,select,label") && summary.parentElement.firstElementChild === summary) {
    const details = summary.parentElement;
    details.open = !details.open;
    return {expanded: details.open};
  }
  const link = node.closest("a[href]");
  if (command !== "click" || !link || link.closest("form") || link.hasAttribute("download") ||
      link.hasAttribute("ping") || link.getAttribute("role") === "button" || link.getAttribute("aria-disabled") === "true") {
    return {error: "unsafe_target"};
  }
  const label = [link.innerText, link.getAttribute("aria-label"), link.id, link.getAttribute("title"), link.getAttribute("href")].join(" ");
  if (/(?:\b(?:delete|logout|buy|purchase|pay|submit|send|remove|cart|checkout|download|unsubscribe)\b|удалить|оплатить|купить|отправить|выйти|корзина)/i.test(label)) {
    return {error: "unsafe_target"};
  }
  // The background page validates the target and navigates directly. It does not run click handlers.
  return {navigate: link.href};
}

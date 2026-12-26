"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function chat() {
  const files = [];
  const elements = {};
  const element = () => ({children: [], style: {}, value: "", appendChild(child) { this.children.push(child); }});
  const window = { HEATHER_PHONE: true, webkit: { messageHandlers: { heather: {
    postMessage(raw) { files.push(JSON.parse(raw)); }
  } } } };
  const env = {window, ICONS: {x: "X"}, console, setTimeout, clearTimeout,
    document: {querySelector: key => elements[key] ||= element(), createElement: element}};
  const src = fs.readFileSync(path.join(__dirname, "../ui/app.js"), "utf8");
  vm.runInNewContext(src.slice(0, src.lastIndexOf("\nwire();")) +
    "\nreportRects = autosize = note = () => {}; window.state = S;", env);
  return {input: env.document.querySelector("#input"), state: window.state, files, env, elements};
}

test("offline, timeout or stale receipt leaves a draft intact", () => {
  const {input, files, env} = chat();
  input.value = "привет";
  env.submit();
  env.submit();
  assert.equal(files.length, 1);
  env.handle({type:"draft_result", draft:"wrong", ok:true});
  assert.equal(input.value, "привет");
  env.handle({type:"draft_result", draft: files[0].draft, ok:false});
  assert.equal(input.value, "привет");
  env.submit();
  assert.equal(files[0].draft, files[1].draft);
  env.handle({type:"draft_result", draft: files[1].draft, ok:true});
  assert.equal(input.value, "");
});

test("timeout never resends on its own and a late receipt cannot erase a new draft", () => {
  const {input, files, env} = chat();
  let timeout;
  env.setTimeout = (fn, ms) => { if (ms === 20000) timeout = fn; };
  input.value = "один";
  env.submit();
  env.submit();
  timeout();
  assert.equal(files.length, 1);
  assert.equal(input.value, "один");
  input.value = "другой";
  env.handle({type:"draft_result", draft:files[0].draft, ok:true});
  assert.equal(input.value, "другой");
});

test("changed and intentionally repeated messages get distinct deliveries", () => {
  const {input, files, env} = chat();
  for (const [value, ok] of [["раз", false], ["два", true], ["два", true]]) {
    input.value = value;
    env.submit();
    env.handle({type:"draft_result", draft:files.at(-1).draft, ok});
  }
  assert.equal(new Set(files.map(x => x.draft)).size, 3);
});

test("acknowledgement preserves edits and later attachments", () => {
  const {input, files, env, state} = chat();
  input.value = "первое";
  env.handle({type:"attachment", token:"a", att:{name:"a.txt"}});
  env.submit();
  input.value = "второе";
  env.handle({type:"attachment", token:"b", att:{name:"b.txt"}});
  env.handle({type:"draft_result", draft: files[0].draft, ok:true});
  assert.equal(input.value, "второе");
  assert.equal(state.pending.length, 1);
  assert.equal(state.pending[0].token, "b");
});

test("a cancelled upload and its siblings stay removed", () => {
  const {env, elements, state} = chat();
  env.addPendingPlaceholder("t12_3", "файлы");
  elements["#pending"].children.at(-1).children.at(-1).onclick();
  for (const token of ["t12_3","t12_3_1"]) env.handle({type:"attachment", token, att:{name:"a.txt"}});
  assert.equal(state.pending.length, 0);
});

"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

class Element {
  constructor(tag = "div") {
    this.tag = tag;
    this.children = [];
    this.listeners = {};
    this.attributes = {};
    this.dataset = {};
    this.checked = false;
    this.hidden = true;
    this.value = "";
    this.classList = {add() {}, toggle() {}};
  }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  addEventListener(name, callback) { this.listeners[name] = callback; }
  setAttribute(name, value) { this.attributes[name] = value; }
  removeAttribute(name) { delete this.attributes[name]; }
  contains() { return false; }
  get options() { return this.children; }
  querySelectorAll() {
    return this.children.flatMap(child => [
      ...(child.tag === "input" && child.type === "checkbox" ? [child] : []),
      ...(child.querySelectorAll?.() || [])
    ]);
  }
}

const elements = new Map();
function $(id) {
  if (!elements.has(id)) elements.set(id, new Element());
  return elements.get(id);
}
const navigation = ["browse", "tag-page", "reviews", "pending-review", "faces", "face-gallery", "trash"].map(name => {
  const entry = new Element("button");
  entry.dataset.panel = name;
  return entry;
});
const ingest = new Element("button");
ingest.dataset.panel = "ingest";
const context = vm.createContext({
  document: {
    getElementById: $,
    createElement: tag => new Element(tag),
    createTextNode: text => ({textContent: text}),
    querySelectorAll: selector => selector.startsWith("nav[") ? navigation : selector === "[data-panel]" ? [...navigation, ingest] : []
  },
  window: {addEventListener() {}},
  location: new URL("https://canalave.test/canalave/"),
  history: {pushState() {}, replaceState() {}},
  URL, URLSearchParams, AbortController, console, process,
  Option: function(text, value) { this.textContent = text; this.value = value; },
  fetch: () => new Promise(() => {}),
  setTimeout, clearTimeout, setInterval, clearInterval
});
vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), context);
context.assert = assert;
context.$ = $;
context.navigation = navigation;
context.ingest = ingest;
context.tick = () => new Promise(resolve => setImmediate(resolve));
const deadline = setTimeout(() => { throw new Error("Portal test did not finish"); }, 5000);
context.finish = () => clearTimeout(deadline);

vm.runInContext(`
(async () => {
  const calls = [];
  api = (path, body, signal) => new Promise((resolve, reject) => {
    calls.push({path, body, signal, resolve, reject});
  });
  $("nsfw").checked = true;
  activeTag = "sample";
  const old = browse();
  assert.equal(calls.length, 3, "browse must start beside collections and contributors");
  activeTag = "";
  offset = 30;
  const latest = browse();
  assert(calls.slice(0, 3).every(call => call.signal.aborted), "superseded requests must abort");
  assert.equal(calls[5].body.tag, "");
  assert.equal(calls[5].body.offset, 30);
  assert.equal(calls[5].body.include_nsfw, true);
  assert.equal(calls[5].body.nsfw_only, false);
  calls[3].resolve({collections: []});
  calls[4].resolve({contributors: ["Serena"]});
  calls[5].resolve({total: 60, more: false, items: [
    {id: "video", name: "clip.mp4", kind: "file", archived_at: true},
    {id: "photo", name: "photo.jpg", kind: "file", archived_at: true},
    {id: "other", name: "archive.zip", kind: "file", archived_at: true}
  ]});
  assert.equal(await latest, true);
  const rendered = $("results").children;
  calls[0].resolve({collections: []});
  calls[1].resolve({contributors: []});
  calls[2].resolve({total: 1, items: []});
  assert.equal(await old, false);
  assert.equal($("results").children, rendered, "stale requests must not replace results");
  const choices = $("results").querySelectorAll();
  assert.equal(choices.map(choice => choice.value).join(","), "video,photo");
  choices[0].checked = true;
  choices[0].listeners.change();
  assert(browseSelected.has("video"));
  const savedBrowse = browse;
  const mutations = [];
  api = async (path, body) => { mutations.push({path, body}); return {found: true}; };
  browse = async () => true;
  await browseApply("tag", {tag_name: "test"}, "Tagged");
  assert.equal(mutations[0].body.item_id, "video");
  assert.equal(mutations[0].body.include_nsfw, true);
  await browseApply("collection-change", {collection_id: "collection", add: true, item_kind: "media"}, "Added");
  assert.equal(mutations[1].body.item_id, "video");
  await browseApply("item-trash", {}, "Moved");
  assert.equal(mutations[2].body.item_id, "video");
  assert.equal(browseSelected.size, 0);
  browse = savedBrowse;

  let reloads = 0;
  browse = async () => { reloads++; return true; };
  $("browse").hidden = false;
  $("trash").hidden = $("ingest").hidden = true;
  api = async () => ({state: "running", files_processed: 1, analysis: {queued: 3}});
  await status();
  assert($("status").textContent.includes("Duplicate files discarded: Unavailable"));
  api = async () => ({state: "running", duplicate_files: 0, files_processed: 1, analysis: {queued: 3}});
  await status();
  assert($("status").textContent.includes("Duplicate files discarded: 0 (metadata retained)"));
  api = async () => ({state: "running", duplicate_files: 2, files_processed: 2, analysis: {queued: 2, complete: 1}});
  await status();
  assert($("status").textContent.includes("Duplicate files discarded: 2 (metadata retained)"));
  assert.equal(reloads, 0, "progress polling must not reload browse or change its offset");
  assert.equal(offset, 30);
  assert.equal($("results").children, rendered);

  await setLibraryKind("text");
  assert.equal(navigation.filter(entry => !entry.hidden).map(entry => entry.dataset.panel).join(","), "browse,trash");
  api = async path => path === "inbox-pending" ? {jobs: []} : {state: "running", analysis: {}};
  $("portal-menu").open = true;
  ingest.listeners.click();
  await tick();
  assert.equal($("ingest").hidden, false);
  assert.equal($("portal-menu").open, false);
  assert.equal($("message").textContent, "");
  await setLibraryKind("media");
  assert(navigation.every(entry => !entry.hidden));
  let resolveBrowse;
  browse = () => new Promise(resolve => { resolveBrowse = resolve; });
  const starting = startApp(true);
  panel("trash");
  resolveBrowse(true);
  await starting;
  assert.equal($("trash").hidden, false, "late login browse must not override navigation");
  assert.equal($("portal-menu").hidden, false);
  let resolveStatus;
  api = () => new Promise(resolve => { resolveStatus = resolve; });
  const pendingStatus = status();
  showLogin();
  resolveStatus({state: "running", archived_files: 999});
  await pendingStatus;
  assert.equal($("archive-stats").textContent, "", "late status must not repopulate logged-out UI");
  assert.equal($("portal-menu").hidden, true);
  finish();
})().catch(error => { finish(); console.error(error); process.exitCode = 1; });
`, context);

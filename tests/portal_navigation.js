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
    this.style = {};
    this.checked = false;
    this.hidden = true;
    this.value = "";
    this.classList = {add() {}, toggle() {}};
  }
  append(...children) { for (const child of children) { child.parent = this; this.children.push(child); } }
  prepend(...children) { for (const child of children) child.parent = this; this.children.unshift(...children); }
  replaceChildren(...children) { this.children = []; this.append(...children); }
  remove() {
    if (!this.parent) return;
    const index = this.parent.children.indexOf(this);
    if (index >= 0) this.parent.children.splice(index, 1);
    this.parent = null;
  }
  before(element) { element.parent = this.parent; this.parent.children.splice(this.parent.children.indexOf(this), 0, element); }
  insertBefore(element, next) {
    if (element.parent) element.remove();
    element.parent = this;
    this.children.splice(this.children.indexOf(next), 0, element);
  }
  addEventListener(name, callback) { this.listeners[name] = callback; }
  setAttribute(name, value) { this.attributes[name] = value; }
  removeAttribute(name) { delete this.attributes[name]; }
  setPointerCapture() {}
  getBoundingClientRect() { return {top: 100, bottom: 200, height: 100}; }
  contains() { return false; }
  get options() { return this.children; }
  querySelector(selector) {
    return this.children.find(child =>
      selector === ".no-date-heading" ? child.className === "no-date-heading" :
      selector === '.item[data-undated="true"]' ? child.className === "item" && child.dataset.undated === "true" :
      selector === ".grid" ? child.className === "grid" : false) || null;
  }
  querySelectorAll(selector) {
    if (selector === ".item") return this.children.flatMap(child => [
      ...(child.className === "item" ? [child] : []),
      ...(child.querySelectorAll?.(".item") || [])
    ]);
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
const sideEntries = ["photos-browse", "text-browse", "settings"].map(side => {
  const entry = new Element("button");
  entry.dataset.side = side;
  return entry;
});
const sections = [new Element("details"), new Element("details"), new Element("details")];
const location = new URL("https://canalave.test/canalave/");
const listeners = {};
const entries = [{state: {}, url: location.href}];
let position = 0;
const history = {
  get state() { return entries[position].state; },
  pushState(state, unused, path) {
    location.href = new URL(path, location.href).href;
    entries.splice(++position);
    entries.push({state, url: location.href});
  },
  replaceState(state, unused, path) {
    location.href = new URL(path, location.href).href;
    entries[position] = {state, url: location.href};
  },
  back() {
    if (!position) return;
    const entry = entries[--position];
    location.href = entry.url;
    listeners.popstate({state: entry.state});
  }
};
const context = vm.createContext({
  document: {
    getElementById: $,
    createElement: tag => new Element(tag),
    createTextNode: text => ({textContent: text}),
    querySelectorAll: selector => selector.startsWith("nav[") ? navigation :
      selector === "[data-panel]" ? [...navigation, ingest] :
      selector === "[data-side]" ? sideEntries :
      selector === ".sidebar-sections > details" ? sections : []
  },
  window: {
    addEventListener(name, callback) { listeners[name] = callback; },
    scrollBy(x, y) { this.scrollAdjustment = (this.scrollAdjustment || 0) + y; },
    scrollTo(position) { this.scrollY = position.top; }
  },
  location, history,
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
context.sideEntries = sideEntries;
context.sections = sections;
context.listeners = listeners;
context.tick = () => new Promise(resolve => setImmediate(resolve));
const deadline = setTimeout(() => { throw new Error("Portal test did not finish"); }, 5000);
context.finish = () => clearTimeout(deadline);

vm.runInContext(`
(async () => {
  sections[0].open = true;
  sections[1].open = true;
  sections[1].listeners.toggle();
  assert.equal(sections[0].open, false, "opening a sidebar section closes the others");
  selectSidebar("text-browse");
  assert.equal(sideEntries[1].attributes["aria-current"], "page");
  selectSidebar("photos-browse");
  assert.equal(sideEntries[0].attributes["aria-current"], "page");
  assert.equal(sideEntries[1].attributes["aria-current"], undefined);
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
  assert.equal(calls[5].body.nsfw_only, true);
  assert.equal(calls[3].body.nsfw_only, true);
  assert.equal(calls[4].body.nsfw_only, true);
  calls[5].resolve({total: 60, more: false, items: [
    {id: "video", name: "clip.mp4", kind: "file", archived_at: true},
    {id: "photo", name: "photo.jpg", kind: "file", archived_at: true},
    {id: "other", name: "archive.zip", kind: "file", archived_at: true}
  ]});
  assert.equal(await latest, true);
  assert($("results").querySelector(".grid"), "media must render without waiting for filter requests");
  calls[3].resolve({collections: []});
  calls[4].resolve({contributors: ["Serena"]});
  await tick();
  let rendered = $("results").children;
  calls[0].resolve({collections: []});
  calls[1].resolve({contributors: []});
  calls[2].resolve({total: 1, items: []});
  assert.equal(await old, false);
  assert.equal($("results").children, rendered, "stale requests must not replace results");
  const choices = $("results").querySelectorAll();
  assert.equal(choices.map(choice => choice.value).join(","), "video,photo");
  const testGrid = document.createElement("div");
  lastCollections = [{id: "favorites", system_role: "favorites"}];
  renderBrowseItems(testGrid, [
    {id: "dated", name: "dated.jpg", date: "2019-01-01", date_source: "capture"},
    {id: "undated", name: "undated.jpg", date: "2025-01-01", date_source: "ingest"}
  ], new Set(), 29);
  updateNoDateHeading(testGrid);
  assert.equal(testGrid.children.map(child => child.className).join(","), "item,no-date-heading,item");
  assert.equal(testGrid.children[2].dataset.index, "30");
  assert.equal(testGrid.children[2].dataset.date, "");
  assert(testGrid.children.every(card => !card.children.some(child => child.className === "favorite-star")),
    "grid items do not show favorite controls");
  updateNoDateHeading(testGrid);
  assert.equal(testGrid.children.length, 3, "heading must not duplicate during pagination");
  assert.equal($("date-rail").listeners.pointerdown, undefined, "rail background must not intercept scrolling");
  assert.equal(typeof $("date-handle").listeners.pointerdown, "function");
  const liveGrid = $("results").querySelector(".grid");
  const anchor = liveGrid.querySelectorAll(".item")[0];
  anchor.getBoundingClientRect = () => ({top: 100 + liveGrid.children.indexOf(anchor) * 100, bottom: 200});
  timelineStart = 60;
  timelineEnd = 63;
  timelineTotal = 100;
  currentBrowsePayload = {item_kind: "media"};
  browseController = new AbortController();
  $("browse").hidden = false;
  api = async () => ({items: [{id: "earlier", name: "earlier.jpg", date_source: "capture"}]});
  await loadPreviousBrowse();
  assert.equal(timelineStart, 30);
  assert.equal(liveGrid.children[0].dataset.index, "30");
  assert.equal(window.scrollAdjustment, 100, "prepending preserves the visible anchor");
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
  window.innerHeight = 500;
  const surviving = liveGrid.querySelectorAll(".item").find(card => card.browseItem.id === "photo");
  for (const card of liveGrid.querySelectorAll(".item")) {
    card.getBoundingClientRect = card === surviving
      ? () => ({top: 100 + liveGrid.children.indexOf(card) * 100, bottom: 500})
      : () => ({top: -200, bottom: -100});
  }
  const previousAdjustment = window.scrollAdjustment;
  await browseApply("item-trash", {}, "Moved");
  assert.equal(mutations[2].body.item_id, "video");
  assert.equal(browseSelected.size, 0);
  assert.equal(liveGrid.querySelectorAll(".item").includes(surviving), true);
  assert.equal(window.scrollAdjustment, previousAdjustment - 100, "deleting preserves the surviving visible anchor");
  $("nsfw").checked = false;
  browseSelected.add("photo");
  let tagReloads = 0;
  browse = async () => { tagReloads++; return true; };
  api = async () => ({found: true, blocked: ["nsfw"]});
  await browseApply("tag", {tag_name: "nsfw"}, "Tagged");
  assert.equal(tagReloads, 1, "uncertain safety changes reload rather than removing an unconfirmed item");
  assert(liveGrid.querySelectorAll(".item").includes(surviving));
  $("query").value = "shirt";
  $("exclude-tags").value = "baseball";
  api = async () => ({found: true, applied_tags: ["blue_shirt"], marked_nsfw: false});
  await browseApply("tag", {tag_name: "blue_shirt"}, "Tagged");
  assert.equal(tagReloads, 1, "non-disruptive tags retain filtered search cards");
  assert(liveGrid.querySelectorAll(".item").includes(surviving));
  const cachedResults = $("results").children;
  currentBrowsePayload.include_nsfw = includeNsfw();
  const cachedView = {canalave: true, panel: "browse", kind: libraryKind,
    browseToken: browseRequest, nsfw: includeNsfw(), scroll: 234};
  panel("item-page");
  await restoreView(cachedView);
  assert.equal(tagReloads, 1, "returning from an item reuses the loaded browse view");
  assert.equal($("results").children, cachedResults);
  assert.equal(window.scrollY, 234);
  api = async () => ({found: true, applied_tags: ["baseball"], marked_nsfw: false});
  await browseApply("tag", {tag_name: "baseball"}, "Tagged");
  assert(!liveGrid.querySelectorAll(".item").includes(surviving), "excluded tags remove only affected cards");
  $("query").value = "";
  $("exclude-tags").value = "";
  browseSelected.clear();
  $("nsfw").checked = true;
  browse = savedBrowse;
  let pullRefreshes = 0;
  browse = async () => { pullRefreshes++; };
  window.scrollY = 0;
  listeners.touchstart({touches: [{clientX: 10, clientY: 10}], target: {closest: () => null}});
  listeners.touchend({changedTouches: [{clientX: 15, clientY: 120}]});
  assert.equal(pullRefreshes, 1, "pulling down at the top refreshes browse");
  window.scrollY = 30;
  listeners.touchstart({touches: [{clientX: 10, clientY: 10}], target: {closest: () => null}});
  listeners.touchend({changedTouches: [{clientX: 15, clientY: 120}]});
  assert.equal(pullRefreshes, 1, "pulling while scrolled does not refresh");
  browse = savedBrowse;
  const realSetTimeout = setTimeout;
  let browseTimeout;
  setTimeout = (callback, delay, ...args) => delay === 30000
    ? (browseTimeout = callback, 0) : realSetTimeout(callback, delay, ...args);
  api = (path, body, signal) => new Promise((resolve, reject) => {
    signal.addEventListener("abort", () => reject(Object.assign(new Error("Aborted"), {name: "AbortError"})));
  });
  const timedBrowse = browse();
  browseTimeout();
  await assert.rejects(timedBrowse, /Browse timed out/);
  setTimeout = realSetTimeout;

  const filters = [];
  api = async (path, body = {}) => {
    filters.push({path, body});
    if (path === "tags") return {tags: [], more: false};
    if (path === "contributors") return {contributors: []};
    if (path === "face-groups") return {faces: [], more: false};
    if (path === "trash") return {items: [], more: false};
    if (path === "trash-purge-status") return {pending: 0, pending_blobs: 0};
    if (path === "pending-images") return {items: [], more: false};
    if (path === "collections") return {collections: [
      {id: "empty", name: "Empty", item_count: 0},
      {id: "matching", name: "Matching", item_count: 2}
    ]};
    if (path === "browse") return {items: [], total: 0, more: false};
    throw new Error("Unexpected request: " + path);
  };
  await loadTags();
  await loadContributors();
  await loadFaceGallery();
  await loadTrash();
  await loadPending();
  for (const path of ["tags", "contributors", "face-groups", "trash"])
    assert.equal(filters.find(call => call.path === path).body.nsfw_only, true, path);
  assert.equal(filters.find(call => call.path === "pending-images").body.nsfw_only, false,
    "review remains inclusive");
  const filtersApi = api;
  let resolveTags;
  api = () => new Promise(resolve => { resolveTags = resolve; });
  const staleTags = loadTags();
  $("nsfw").checked = false;
  $("tag-list").replaceChildren();
  resolveTags({tags: [{name: "stale"}], more: false});
  await staleTags;
  assert.equal($("tag-list").children.length, 0, "old mode results must not reappear");
  api = filtersApi;
  panel("trash");
  $("nsfw").checked = false;
  await $("nsfw").listeners.change();
  assert.equal($("trash").hidden, false, "mode change preserves Trash");
  assert.equal(filters.filter(call => call.path === "trash").at(-1).body.nsfw_only, false);
  panel("collection-page");
  $("nsfw").checked = true;
  await $("nsfw").listeners.change();
  assert.equal($("collection-page").hidden, false, "mode change preserves Collections");
  assert.equal(filters.filter(call => call.path === "collections").at(-1).body.nsfw_only, true);
  assert.equal($("collection-list").children.length, 1, "empty collections are not results");
  assert.equal($("collection-list").children[0].children[0].textContent, "Matching (2)");
  assert.equal($("browse-collection").children.length, 3, "empty destinations remain available");
  rendered = $("results").children;
  offset = 30;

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
  api = async () => ({
    state: "running", analysis: {}, analysis_eta_seconds: null,
    analysis_eta_reason: "No timed analysis samples", average_analysis_seconds: null,
    average_ingest_uptime_seconds: null,
    remote_worker_statistics: {files_processed: 2, untimed_files: 2, average_seconds: null, workers: []}
  });
  await status();
  assert($("analysis-eta").textContent.includes("No timed analysis samples"));
  assert($("status").textContent.includes("No timing reported; update the worker"));

  await setLibraryKind("text");
  assert.equal(navigation.filter(entry => !entry.hidden).map(entry => entry.dataset.panel).join(","), "browse,trash");
  api = async path => path === "inbox-pending" ? {jobs: []} : {state: "running", analysis: {}};
  ingest.listeners.click();
  await tick();
  assert.equal($("ingest").hidden, false);
  assert.equal($("message").textContent, "");
  panel("collection-page");
  $("page-title").textContent = "Collections";
  showItem = async () => { panel("item-page"); };
  await openItem("00000000-0000-0000-0000-000000000001");
  assert.equal($("item-page").hidden, false);
  await backFromItem();
  await tick();
  assert.equal($("collection-page").hidden, false, "browser Back restores the previous view");
  assert.equal($("page-title").textContent, "Collections");
  await setLibraryKind("media");
  assert(navigation.every(entry => !entry.hidden));
  let resolveBrowse;
  browse = () => new Promise(resolve => { resolveBrowse = resolve; });
  const starting = startApp(true);
  panel("trash");
  resolveBrowse(true);
  await starting;
  assert.equal($("trash").hidden, false, "late login browse must not override navigation");
  assert.equal($("logout").hidden, false);
  let resolveStatus;
  api = () => new Promise(resolve => { resolveStatus = resolve; });
  const pendingStatus = status();
  showLogin();
  resolveStatus({state: "running", archived_files: 999});
  await pendingStatus;
  assert.equal($("archive-stats").textContent, "", "late status must not repopulate logged-out UI");
  assert.equal($("logout").hidden, true);
  finish();
})().catch(error => { finish(); console.error(error); process.exitCode = 1; });
`, context);

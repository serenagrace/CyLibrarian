"use strict";

const $ = (id) => document.getElementById(id);
let offset = 0;
let reviewSeen = [];
let faceSeen = [];
let faceOffset = 0;
let faceRequest = 0;
let faceGroup = null;
let faceMergeSource = null;
let progressTimer = null;
let passwordBypass = false;
let activeTag = "";
let excludedItem = null;
let tagOffset = 0;
let pendingOffset = 0;
let pendingSelected = new Set();
let pendingRequest = 0;
let browseSelected = new Set();
let browseRequest = 0;
let browseBusy = false;
let trashOffset = 0;
let trashRequest = 0;
let contributorSelection = ["Serena"];
const contributorSelections = {media: contributorSelection, text: []};
let inboxSignature = null;
let messageTimer = null;
let libraryKind = "media";
let textRequest = 0;
let statusRequest = null;
let browseController = null;
let sessionRevision = 0;
let navigationRevision = 0;
let lastCollections = [];
let deletionOffset = 0;
let timelineYears = [];
let timelineTotal = 0;
let timelineStart = 0;
let timelineEnd = 0;
let moreLoading = false;
let timelineTimer = null;
let currentBrowsePayload = null;
let viewerMessage = null;
let selectedSide = "photos-browse";

function selectSidebar(side) {
  selectedSide = side;
  document.querySelectorAll("[data-side]").forEach(entry => {
    if (entry.dataset.side === side) entry.setAttribute("aria-current", "page");
    else entry.removeAttribute("aria-current");
  });
}

function message(text) {
  clearTimeout(messageTimer);
  $("message").textContent = text;
  $("message").hidden = !text;
  if (viewerMessage?.isConnected) {
    viewerMessage.textContent = text;
    viewerMessage.hidden = !text;
  }
  if (text) messageTimer = setTimeout(() => {
    $("message").hidden = true;
    if (viewerMessage?.isConnected) viewerMessage.hidden = true;
  }, 7000);
}
function tagProblemMessage(result) {
  const problems = [];
  if (result.blocked?.length) problems.push(`Blocked tags: ${result.blocked.join(", ")}.`);
  if (result.ambiguous?.length) problems.push(`Choose an existing spelling in Review: ${result.ambiguous.join(", ")}.`);
  return problems.join(" ");
}
function node(tag, text) {
  const result = document.createElement(tag);
  if (text !== undefined) result.textContent = text;
  return result;
}
function button(text, action) {
  const result = node("button", text);
  result.type = "button";
  result.addEventListener("click", () => run(action));
  return result;
}
async function run(action, clearMessage = true) {
  try { if (clearMessage) message(""); await action(); }
  catch (error) {
    if (error.name === "AbortError") return;
    if (error.status === 401) showLogin();
    message(error.message || "Request failed.");
  }
}
function showLogin() {
  sessionRevision++;
  navigationRevision++;
  browseController?.abort();
  statusRequest = null;
  $("sidebar").hidden = true;
  $("sidebar-toggle").hidden = true;
  $("filter-toggle").hidden = true;
  $("search-toggle").hidden = true;
  $("nsfw").checked = false;
  $("settings-nsfw").checked = false;
  textRequest++;
  clearInterval(progressTimer);
  progressTimer = null;
  $("app").hidden = true;
  $("logout").hidden = true;
  $("nsfw-control").hidden = true;
  $("login").hidden = false;
  $("results").replaceChildren();
  browseSelected.clear();
  browseRequest++;
  browseCount();
  $("detail").replaceChildren();
  $("review").replaceChildren();
  $("pending-images").replaceChildren();
  pendingSelected.clear();
  pendingRequest++;
  $("face").replaceChildren();
  faceRequest++;
  faceGroup = null;
  faceMergeSource = null;
  $("face-results").replaceChildren();
  $("status").textContent = "";
  $("archive-stats").textContent = "";
  $("analysis-eta").textContent = "";
}
async function api(path, body = {}, signal) {
  const options = {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body),
    credentials: "same-origin",
    cache: "no-store",
    signal
  };
  let response = await fetch(`/canalave/api/${path}`, options);
  if (response.status === 401 && passwordBypass && path !== "login") {
    const login = await fetch("/canalave/api/login", {...options, body: "{}"});
    if (login.ok) response = await fetch(`/canalave/api/${path}`, options);
  }
  if (!response.ok) {
    const error = new Error(response.status === 401 ? "Please sign in." :
      response.status === 503 ? "Canalave is unavailable or the request timed out." : `Request failed (${response.status}).`);
    error.status = response.status;
    throw error;
  }
  return response.status === 204 ? null : response.json();
}
function includeNsfw() { return $("nsfw").checked; }
function mediaUrl(id, preview = false, playback = false, trash = false) {
  return `/canalave/media/${encodeURIComponent(id)}?include_nsfw=${includeNsfw()}&preview=${preview}&playback=${playback}&trash=${trash}`;
}
function preview(container, base64) {
  if (!base64) return;
  const image = node("img");
  image.alt = "Review preview";
  image.src = `data:image/jpeg;base64,${base64}`;
  container.append(image);
}
function imageType(name) {
  return ["jpg", "jpeg", "jfif", "png", "gif", "webp", "bmp", "tif", "tiff", "heic", "heif", "avif", "crw", "svg"].includes(name.toLowerCase().split(".").pop());
}
function videoType(name) {
  return ["mp4", "m4v", "mov", "webm", "mkv", "avi", "mpg", "mpeg", "3gp", "mts", "m2ts", "wmv"].includes(name.toLowerCase().split(".").pop());
}
function panel(name) {
  navigationRevision++;
  if (name !== "item-page") textRequest++;
  for (const id of ["browse", "item-page", "tag-page", "reviews", "pending-review", "faces", "face-gallery", "ingest", "trash", "collection-page", "contributor-page", "deletion-review", "settings-page"]) $(id).hidden = id !== name;
  $("filter-toggle").hidden = name !== "browse";
  $("search-toggle").hidden = name !== "browse";
  $("date-rail").hidden = name !== "browse" || libraryKind !== "media";
  const titles = {"browse": libraryKind === "text" ? "Text" : "Media", "collection-page": "Collections",
    "contributor-page": "Contributors", "tag-page": "Tags", "reviews": "Tag Review",
    "pending-review": "Pending", "faces": "Face Review", "face-gallery": "Faces",
    "ingest": "Ingest", "trash": "Trash", "settings-page": "Settings", "deletion-review": "Suggested Deletions"};
  $("page-title").textContent = titles[name] || "Canalave";
  document.querySelectorAll("[data-panel]").forEach((entry) => {
    if (entry.dataset.panel === name || (name === "item-page" && entry.dataset.panel === "browse")) entry.setAttribute("aria-current", "page");
    else entry.removeAttribute("aria-current");
  });
}
function viewState() {
  const panels = ["browse", "item-page", "tag-page", "reviews", "pending-review", "faces",
    "face-gallery", "ingest", "trash", "collection-page", "contributor-page",
    "deletion-review", "settings-page"];
  const current = panels.find(name => !$(name).hidden) || "browse";
  const item = location.pathname.match(/^\/canalave\/item\/([0-9a-f-]{36})$/i);
  return {canalave: true, panel: current, item: item?.[1] || null, kind: libraryKind,
    sidebar: selectedSide,
    returnable: !!history.state?.returnable,
    offset, scroll: window.scrollY, browseToken: browseRequest, nsfw: includeNsfw(),
    collection: $("collection-filter").value, activeTag, excludedItem,
    contributors: [...contributorSelection], title: $("page-title").textContent,
    fields: Object.fromEntries(["query", "date-from", "date-to", "include-tags", "exclude-tags",
      "filter-contributors"].map(id => [id, $(id).value]))};
}
function rememberView() {
  history.replaceState(viewState(), "", location.href);
}
function pushView(state = {}, path = browsePath()) {
  rememberView();
  history.pushState({canalave: true, ...state}, "", path);
}
async function restoreView(state) {
  if (!state?.canalave) {
    if (await browse()) await openCurrentPath();
    return;
  }
  if (state.side) {
    await navigateSide(state.side);
    return;
  }
  libraryKind = state.kind || "media";
  libraryNavigation();
  selectSidebar(state.sidebar || (libraryKind === "text" ? "text-browse" : "photos-browse"));
  contributorSelection = state.contributors || [];
  contributorSelections[libraryKind] = contributorSelection;
  offset = state.offset || 0;
  activeTag = state.activeTag || "";
  excludedItem = state.excludedItem || null;
  for (const [id, value] of Object.entries(state.fields || {})) $(id).value = value;
  $("collection-filter").value = state.collection || "";
  if (state.panel === "item-page" && state.item) {
    await showItem(state.item);
  } else {
    panel(state.panel || "browse");
    if (state.panel === "browse") {
      const retained = state.browseToken === browseRequest && state.nsfw === includeNsfw()
        && currentBrowsePayload?.include_nsfw === includeNsfw()
        && currentBrowsePayload.item_kind === libraryKind && $("results").querySelector(".grid");
      if ((retained || await browse()) && Number.isFinite(state.scroll)) {
        window.scrollTo({top: state.scroll});
        updateDateRail();
      }
    }
    if (state.title) $("page-title").textContent = state.title;
  }
}
function libraryNavigation() {
  document.querySelectorAll('nav[aria-label="Portal sections"] [data-panel]').forEach((entry) => {
    entry.hidden = libraryKind === "text" && !["browse", "trash"].includes(entry.dataset.panel);
  });
}
document.querySelectorAll("[data-panel]").forEach((entry) => {
  entry.addEventListener("click", () => {
    pushView({panel: entry.dataset.panel, kind: libraryKind});
    panel(entry.dataset.panel);
    if (entry.dataset.panel === "ingest") run(status);
    if (entry.dataset.panel === "tag-page") run(loadTags);
    if (entry.dataset.panel === "trash") run(loadTrash);
    if (entry.dataset.panel === "pending-review") run(loadPending);
    if (entry.dataset.panel === "face-gallery") run(loadFaceGallery);
  });
});
$("login-form").addEventListener("submit", (event) => {
  event.preventDefault();
  run(async () => {
    const password = $("password").value;
    $("password").value = "";
    await api("login", {password});
    await startApp(true);
  });
});
async function startApp(showLogout) {
  sessionRevision++;
  statusRequest = null;
  $("nsfw").checked = false;
  $("settings-nsfw").checked = false;
  const url = new URL(location.href);
  url.searchParams.delete("nsfw");
  history.replaceState({}, "", url.pathname + url.search + url.hash);
  $("login").hidden = true;
  $("logout").hidden = !showLogout;
  $("nsfw-control").hidden = false;
  $("app").hidden = false;
  $("sidebar-toggle").hidden = false;
  libraryNavigation();
  selectSidebar("photos-browse");
  panel("browse");
  const navigation = navigationRevision;
  clearInterval(progressTimer);
  progressTimer = setInterval(() => status().catch((error) => {
    if (error.status === 401) showLogin();
  }), 15000);
  await Promise.all([
    browse().then((loaded) => { if (loaded && navigation === navigationRevision) return openCurrentPath(); }),
    status()
  ]);
}
run(async () => {
  const response = await fetch("/canalave/api/session-mode", {credentials: "same-origin", cache: "no-store"});
  if (!response.ok) throw new Error(`Request failed (${response.status}).`);
  passwordBypass = (await response.json()).password_bypass;
  if (passwordBypass) {
    await api("login");
    await startApp(false);
  }
});
$("logout").addEventListener("click", () => run(async () => {
  await api("logout");
  showLogin();
}));
function itemPath(id) {
  return `/canalave/item/${encodeURIComponent(id)}${includeNsfw() ? "?nsfw=1" : ""}`;
}
function browsePath() { return `/canalave/${includeNsfw() ? "?nsfw=1" : ""}`; }
async function openItem(id) {
  pushView({panel: "item-page", item: id, kind: libraryKind, returnable: true}, itemPath(id));
  await showItem(id);
}
async function openCurrentPath() {
  const match = location.pathname.match(/^\/canalave\/item\/([0-9a-f-]{36})$/i);
  if (match) await showItem(match[1]);
  else panel("browse");
}
window.addEventListener("popstate", event => run(() => restoreView(event.state)));
async function backFromItem() {
  if (history.state?.returnable) {
    history.back();
  } else {
    pushView({panel: "browse", kind: libraryKind});
    panel("browse");
    await browse();
  }
}
$("back-to-browse").addEventListener("click", () => run(async () => {
  await backFromItem();
}));
$("nsfw").addEventListener("change", () => run(async () => {
  $("settings-nsfw").checked = $("nsfw").checked;
  textRequest++;
  const navigation = navigationRevision;
  const activePanel = viewState().panel;
  offset = 0;
  tagOffset = 0;
  pendingOffset = 0;
  pendingSelected.clear();
  pendingRequest++;
  $("pending-images").replaceChildren();
  pendingCount();
  reviewSeen = [];
  faceSeen = [];
  faceOffset = 0;
  faceRequest++;
  trashRequest++;
  $("face-results").replaceChildren();
  $("trash-items").replaceChildren();
  $("tag-list").replaceChildren();
  $("collection-list").replaceChildren();
  $("contributor-list").replaceChildren();
  $("detail").replaceChildren();
  $("review").replaceChildren();
  $("face").replaceChildren();
  if (!await browse() || navigation !== navigationRevision) return;
  history.pushState({}, "", browsePath());
  const nextPanel = activePanel === "item-page" ? "browse" : activePanel;
  panel(nextPanel);
  if (nextPanel === "tag-page") await loadTags();
  else if (nextPanel === "pending-review") await loadPending();
  else if (nextPanel === "reviews") await loadReview();
  else if (nextPanel === "faces") await loadFace();
  else if (nextPanel === "face-gallery") await loadFaceGallery();
  else if (nextPanel === "trash") await loadTrash();
  else if (nextPanel === "collection-page") await loadCollections();
  else if (nextPanel === "contributor-page") await loadContributors();
  else if (nextPanel === "deletion-review") await loadDeletionReview();
}));
function pendingCount() {
  $("pending-count").textContent = `${pendingSelected.size} selected on this page.`;
  $("pending-trash-selected").disabled = pendingSelected.size === 0;
}
async function loadPending() {
  const request = ++pendingRequest;
  pendingSelected.clear();
  pendingCount();
  $("pending-images").replaceChildren(node("p", "Loading pending images."));
  const data = await api("pending-images", {offset: pendingOffset, include_nsfw: includeNsfw(), nsfw_only: false});
  if (request !== pendingRequest) return;
  if (!data.items.length && pendingOffset > 0) {
    pendingOffset = Math.max(0, pendingOffset - 30);
    return loadPending();
  }
  const target = $("pending-images");
  target.replaceChildren();
  if (!data.items.length) target.append(node("p", "No pending images."));
  for (const item of data.items) {
    const label = node("label");
    label.className = "pending-choice";
    const checkbox = node("input");
    checkbox.type = "checkbox";
    checkbox.value = item.id;
    checkbox.setAttribute("aria-label", `Select ${item.name}`);
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) pendingSelected.add(item.id);
      else pendingSelected.delete(item.id);
      label.classList.toggle("selected", checkbox.checked);
      pendingCount();
    });
    const image = node("img");
    image.alt = "Pending image";
    image.loading = "lazy";
    image.src = mediaUrl(item.id, true);
    label.append(checkbox, image);
    target.append(label);
  }
  $("pending-previous").hidden = pendingOffset === 0;
  $("pending-next").hidden = !data.more;
  pendingCount();
}
$("pending-select-all").addEventListener("click", () => {
  $("pending-images").querySelectorAll('input[type="checkbox"]').forEach((entry) => {
    entry.checked = true;
    entry.dispatchEvent(new Event("change"));
  });
});
$("pending-clear").addEventListener("click", () => {
  $("pending-images").querySelectorAll('input[type="checkbox"]').forEach((entry) => {
    entry.checked = false;
    entry.dispatchEvent(new Event("change"));
  });
});
$("pending-trash-selected").addEventListener("click", () => run(async () => {
  if (!pendingSelected.size || !window.confirm(`Move ${pendingSelected.size} selected images to Trash?`)) return;
  const result = await api("pending-trash", {
    item_ids: [...pendingSelected], include_nsfw: includeNsfw(), nsfw_only: false
  });
  await loadPending();
  await status();
  message(`Moved ${result.moved} to Trash; ${result.skipped} skipped.${result.blocked_by_collection ? ` ${result.blocked_by_collection} belong to collections; dissolve them first.` : " Skipped items may be ineligible or busy."}`);
}));
$("pending-previous").addEventListener("click", () => run(async () => { pendingOffset = Math.max(0, pendingOffset - 30); await loadPending(); }));
$("pending-next").addEventListener("click", () => run(async () => { pendingOffset += 30; await loadPending(); }));
async function loadTags() {
  const nsfw = includeNsfw();
  const data = await api("tags", {offset: tagOffset, include_nsfw: nsfw, nsfw_only: nsfw, sort: $("tag-order").value});
  if (nsfw !== includeNsfw()) return;
  const list = $("tag-list");
  list.replaceChildren();
  if (!data.tags.length) list.append(node("p", "No tags found."));
  for (const tag of data.tags) {
    list.append(button(`${tag.name} (${tag.item_count})`, async () => {
      activeTag = tag.name;
      excludedItem = null;
      $("query").value = "";
      offset = 0;
      panel("browse");
      await browse();
    }));
  }
  $("tag-previous").hidden = tagOffset === 0;
  $("tag-next").hidden = !data.more;
}
$("tag-order").addEventListener("change", () => run(async () => { tagOffset = 0; await loadTags(); }));
$("tag-previous").addEventListener("click", () => run(async () => { tagOffset = Math.max(0, tagOffset - 100); await loadTags(); }));
$("tag-next").addEventListener("click", () => run(async () => { tagOffset += 100; await loadTags(); }));
$("search-form").addEventListener("submit", (event) => {
  event.preventDefault();
  activeTag = "";
  excludedItem = null;
  offset = 0;
  run(browse);
});
function browseCount() {
  const checkboxes = $("results").querySelectorAll('input[type="checkbox"]');
  checkboxes.forEach((entry) => { entry.disabled = browseBusy; });
  $("browse-count").textContent = `${browseSelected.size} media item${browseSelected.size === 1 ? "" : "s"} selected.`;
  $("browse-select-all").disabled = browseBusy || !checkboxes.length;
  $("browse-clear").disabled = browseBusy || !browseSelected.size;
  $("browse-trash-selected").disabled = browseBusy || !browseSelected.size;
  $("browse-tag-input").disabled = browseBusy || !browseSelected.size;
  $("browse-tag-selected").disabled = browseBusy || !browseSelected.size;
  $("browse-collection").disabled = browseBusy || !browseSelected.size || $("browse-collection").options.length <= 1;
  $("browse-collection-selected").disabled = browseBusy || !browseSelected.size || !$("browse-collection").value;
}
async function browse(preserveSelection = false) {
  const request = ++browseRequest;
  browseController?.abort();
  const controller = browseController = new AbortController();
  const nsfw = includeNsfw();
  const kind = libraryKind;
  const selection = $("collection-filter").value;
  const bulkCollection = $("browse-collection").value;
  const csv = (id) => $(id).value.split(",").map(value => value.trim()).filter(Boolean);
  const filterContributors = csv("filter-contributors");
  const payload = {query: $("query").value, offset, include_nsfw: nsfw, nsfw_only: nsfw, collection_id: selection || null, tag: activeTag, exclude_item: excludedItem, contributors: filterContributors.length ? filterContributors : [...contributorSelection], item_kind: kind, date_from: $("date-from").value || null, date_to: $("date-to").value || null, include_tags: csv("include-tags"), exclude_tags: csv("exclude-tags"), deletion_suggested: $("suggested-only").checked, chronological: kind === "media", timeline: kind === "media"};
  if (!preserveSelection) browseSelected.clear();
  const placeholderGrid = node("div");
  placeholderGrid.className = "grid";
  placeholderGrid.append(...previewPlaceholders(30));
  $("results").replaceChildren(node("p", libraryKind === "text" ? "Loading texts." : "Loading media."), placeholderGrid);
  $("media-actions").hidden = libraryKind === "text";
  browseCount();
  const choices = Promise.allSettled([
    api("collections", {include_nsfw: nsfw, nsfw_only: nsfw, item_kind: kind}, controller.signal),
    api("contributors", {include_nsfw: nsfw, nsfw_only: nsfw}, controller.signal)
  ]);
  let data;
  let timedOut = false;
  const timeout = setTimeout(() => { timedOut = true; controller.abort(); }, 30000);
  try {
    data = await api("browse", payload, controller.signal);
  } catch (error) {
    if (timedOut && request === browseRequest) {
      $("results").replaceChildren(node("p", kind === "text" ? "Could not load texts." : "Could not load media."));
      throw new Error("Browse timed out. Pull down to refresh.");
    }
    if (controller.signal.aborted || request !== browseRequest) return false;
    controller.abort();
    $("results").replaceChildren(node("p", kind === "text" ? "Could not load texts." : "Could not load media."));
    throw error;
  } finally {
    clearTimeout(timeout);
  }
  if (request !== browseRequest) return false;
  currentBrowsePayload = payload;
  timelineYears = data.timeline || [];
  timelineTotal = data.total;
  timelineStart = offset;
  timelineEnd = offset + data.items.length;
  moreLoading = false;
  const lastOffset = Math.max(0, (Math.ceil(data.total / 30) - 1) * 30);
  if (offset > lastOffset) { offset = lastOffset; return browse(preserveSelection); }
  choices.then(([collectionsResult, contributorsResult]) => {
    if (controller.signal.aborted || request !== browseRequest) return;
    const errors = [collectionsResult, contributorsResult].filter(result => result.status === "rejected");
    if (errors.some(result => result.reason?.status === 401)) { showLogin(); return; }
    if (errors.length) message("Some browse filters could not be loaded.");
    if (contributorsResult.status === "fulfilled") {
      const contributorOptions = $("contributors");
      contributorOptions.replaceChildren();
      for (const name of [...new Set([...(nsfw ? [] : ["Serena"]), ...contributorsResult.value.contributors])]) {
        const label = node("label");
        const checkbox = node("input");
        checkbox.type = "checkbox";
        checkbox.checked = contributorSelection.some((selected) => selected.toLowerCase() === name.toLowerCase());
        checkbox.addEventListener("change", () => {
          contributorSelection = contributorSelection.filter((selected) => selected.toLowerCase() !== name.toLowerCase());
          if (checkbox.checked) contributorSelection.push(name);
          contributorSelections[libraryKind] = contributorSelection;
          offset = 0;
          run(() => browse());
        });
        label.append(checkbox, document.createTextNode(` ${name}`));
        contributorOptions.append(label);
      }
    }
    if (collectionsResult.status === "fulfilled") {
      const collections = collectionsResult.value.collections;
      lastCollections = collections;
      $("collection-filter").replaceChildren(new Option("All collections", ""));
      $("browse-collection").replaceChildren(new Option("Choose collection", ""));
      for (const collection of collections) {
        if (!nsfw || collection.item_count > 0)
          $("collection-filter").append(new Option(`${collection.name} (${collection.item_count})`, collection.id));
        $("browse-collection").append(new Option(collection.name, collection.id));
      }
      $("collection-filter").value = selection;
      $("collection-dissolve").disabled = !$("collection-filter").value || !!collections.find(c => c.id === selection && c.system_role);
      $("browse-collection").value = bulkCollection || "";
      browseCount();
    }
  });
  const filter = $("tag-filter");
  filter.replaceChildren();
  if (activeTag) {
    filter.append(node("span", `Tag: ${activeTag} `), button("Clear tag", async () => {
      activeTag = "";
      excludedItem = null;
      offset = 0;
      await browse();
    }));
  }
  const target = $("results");
  target.replaceChildren();
  if (!data.items.length) target.append(node("p", "No items found."));
  const grid = node("div");
  grid.className = "grid";
  if (data.items.length) target.append(grid);
  const visibleMedia = new Set();
  renderBrowseItems(grid, data.items, visibleMedia, offset);
  updateNoDateHeading(grid);
  for (const id of browseSelected) if (!visibleMedia.has(id)) browseSelected.delete(id);
  browseCount();
  updateDateRail();
  if (typeof window.requestAnimationFrame === "function") window.requestAnimationFrame(maybeLoadMore);
  return true;
}
function previewPlaceholders(count) {
  return Array.from({length: count}, () => {
    const placeholder = node("div");
    placeholder.className = "placeholder";
    placeholder.setAttribute("aria-hidden", "true");
    return placeholder;
  });
}
function renderBrowseItems(grid, items, visibleMedia = new Set(), firstIndex = timelineStart) {
  for (const item of items) {
    if (libraryKind === "text") {
      const row = node("article");
      row.className = "text-row text-card";
      row.append(button(item.text_title || item.name, () => openItem(item.id)));
      if (item.is_series) row.append(node("span", "Series"));
      row.append(node("span", [item.author || "Unknown author", item.publish_date || ""].filter(Boolean).join(" · ")));
      grid.append(row);
      continue;
    }
    const card = node("article");
    card.className = "item";
    card.browseItem = item;
    card.dataset.undated = String(item.date_source === "file" || item.date_source === "ingest");
    card.dataset.date = card.dataset.undated === "true" ? "" : item.date || "";
    card.dataset.index = String(firstIndex++);
    const open = button("", () => openItem(item.id));
    const coverName = item.cover_name || item.name;
    const coverKind = item.cover_kind || item.kind;
    open.setAttribute("aria-label", `${item.name}${item.analysis_status === "queued" ? " — classification pending" : ""}`);
    if (coverKind === "file" && item.archived_at && (imageType(coverName) || videoType(coverName))) {
      const image = node("img");
      image.alt = coverName;
      image.loading = "lazy";
      image.src = mediaUrl(item.id, true);
      open.append(image);
      if (videoType(coverName)) {
        open.classList.add("video-thumbnail");
        const play = node("span", "\u25b6");
        play.className = "play-icon";
        play.setAttribute("aria-hidden", "true");
        open.setAttribute("aria-label", `Play video: ${item.name}`);
        open.append(play);
      }
    } else open.textContent = item.is_series ? item.name : item.kind === "file" ? "Open file" : item.name;
    if (item.is_series) {
      const badge = node("span");
      badge.className = "series-badge";
      badge.setAttribute("role", "img");
      badge.setAttribute("aria-label", "Series");
      open.append(badge);
    }
    card.append(open);
    if (coverKind === "file" && item.archived_at && (imageType(coverName) || videoType(coverName))) {
      visibleMedia.add(item.id);
      const label = node("label");
      label.className = "browse-choice";
      const checkbox = node("input");
      checkbox.type = "checkbox";
      checkbox.value = item.id;
      checkbox.checked = browseSelected.has(item.id);
      checkbox.setAttribute("aria-label", `Select ${item.name}`);
      card.classList.toggle("selected", checkbox.checked);
      checkbox.addEventListener("change", () => {
        if (checkbox.checked) browseSelected.add(item.id);
        else browseSelected.delete(item.id);
        card.classList.toggle("selected", checkbox.checked);
        browseCount();
      });
      label.append(checkbox, node("span", " Select"));
      card.append(label);
    }
    if (item.analysis_status === "queued") {
      const badge = node("span", item.retry_pending ? "Pending (retry)" : "Pending");
      badge.className = "pending";
      card.append(badge);
    }
    grid.append(card);
  }
}
function updateNoDateHeading(grid) {
  grid.querySelector(".no-date-heading")?.remove();
  if (currentBrowsePayload?.query?.trim()) return;
  const first = grid.querySelector('.item[data-undated="true"]');
  if (first) {
    const heading = node("h2", "No Date");
    heading.className = "no-date-heading";
    first.before(heading);
  }
}
function updateDateRail(index = timelineStart, date = "") {
      const rail = $("date-rail");
      if (libraryKind !== "media" || !timelineYears.length || !timelineTotal) {
        rail.hidden = true;
        return;
      }
      rail.hidden = false;
      const years = $("date-years");
      years.replaceChildren();
      let count = 0;
      let last = -10;
      for (const year of timelineYears) {
        const position = 100 * count / Math.max(1, timelineTotal - 1);
        if (position - last >= 4) {
          const label = node("span", year.year);
          label.style.top = `${Math.min(100, position)}%`;
          years.append(label);
          last = position;
        }
        count += year.count;
      }
      const handle = $("date-handle");
      handle.style.top = `${100 * Math.min(index, timelineTotal - 1) / Math.max(1, timelineTotal - 1)}%`;
      handle.textContent = date ? date.slice(0, 7) : timelineYears.find((year, i) =>
        index < timelineYears.slice(0, i + 1).reduce((sum, entry) => sum + entry.count, 0))?.year || "";
    }

    async function loadMoreBrowse() {
      if (moreLoading || !currentBrowsePayload || timelineEnd >= timelineTotal || $("browse").hidden) return;
      const grid = $("results").querySelector(".grid");
      if (!grid) return;
      moreLoading = true;
      const request = browseRequest;
      const placeholders = previewPlaceholders(Math.min(30, timelineTotal - timelineEnd));
      grid.append(...placeholders);
      try {
        const data = await api("browse", {...currentBrowsePayload, offset: timelineEnd, timeline: false}, browseController.signal);
        if (request !== browseRequest || $("browse").hidden) return;
        const temporary = node("div");
        renderBrowseItems(temporary, data.items, new Set(), timelineEnd);
        for (const card of [...temporary.children]) grid.insertBefore(card, placeholders[0]);
        placeholders.forEach(item => item.remove());
        updateNoDateHeading(grid);
        timelineEnd += data.items.length;
        if (!data.items.length) timelineEnd = timelineTotal;
        browseCount();
        if (typeof window.requestAnimationFrame === "function") window.requestAnimationFrame(maybeLoadMore);
      } finally {
        placeholders.forEach(item => item.remove());
        if (request === browseRequest) moreLoading = false;
      }
    }

    let railDragging = false;
    let railHideTimer = null;
    let railJumpTimer = null;
    function showDateRail() {
      if ($("date-rail").hidden || $("browse").hidden) return;
      $("date-rail").classList.add("active");
      clearTimeout(railHideTimer);
      railHideTimer = setTimeout(() => {
        if (!railDragging) $("date-rail").classList.remove("active");
      }, 2200);
    }
    let previousScroll = 0;
    function maybeLoadMore() {
      if (!$("browse").hidden && !moreLoading && timelineEnd < timelineTotal &&
          $("load-more").getBoundingClientRect().top < window.innerHeight + 600)
        run(loadMoreBrowse, false);
    }
    async function loadPreviousBrowse() {
      if (moreLoading || !currentBrowsePayload || timelineStart <= 0 || $("browse").hidden) return;
      const grid = $("results").querySelector(".grid");
      if (!grid) return;
      moreLoading = true;
      const request = browseRequest;
      const start = Math.max(0, timelineStart - 30);
      const placeholders = previewPlaceholders(timelineStart - start);
      preserveBrowseAnchor(grid, () => grid.prepend(...placeholders));
      try {
        const data = await api("browse", {...currentBrowsePayload, offset: start, timeline: false}, browseController.signal);
        if (request !== browseRequest || $("browse").hidden) return;
        const temporary = node("div");
        renderBrowseItems(temporary, data.items, new Set(), start);
        preserveBrowseAnchor(grid, () => {
          for (const card of [...temporary.children]) grid.insertBefore(card, placeholders[0]);
          placeholders.forEach(item => item.remove());
          updateNoDateHeading(grid);
        });
        timelineStart = start;
        browseCount();
      } finally {
        preserveBrowseAnchor(grid, () => placeholders.forEach(item => item.remove()));
        if (request === browseRequest) moreLoading = false;
      }
    }
    function preserveBrowseAnchor(grid, change) {
      const anchor = [...grid.querySelectorAll(".item")].find(entry => entry.getBoundingClientRect().bottom > 80);
      const top = anchor?.getBoundingClientRect().top;
      change();
      if (anchor) window.scrollBy(0, anchor.getBoundingClientRect().top - top);
    }
    window.addEventListener("scroll", () => {
      if ($("browse").hidden) return;
      const grid = $("results").querySelector(".grid");
      if (grid && libraryKind === "media") {
        const visible = [...grid.querySelectorAll(".item")].find(entry => entry.getBoundingClientRect().bottom > 80);
        if (visible) updateDateRail(Number(visible.dataset.index), visible.dataset.date);
        showDateRail();
      }
      if (window.scrollY < previousScroll && grid && grid.getBoundingClientRect().top > -600 && timelineStart > 0)
        run(loadPreviousBrowse, false);
      previousScroll = window.scrollY;
      maybeLoadMore();
    }, {passive: true});
    let refreshTouch = null;
    window.addEventListener("touchstart", event => {
      if ($("browse").hidden || window.scrollY > 0 || browseBusy || browseSelected.size
          || event.touches.length !== 1 || event.target.closest("aside, dialog")) {
        refreshTouch = null;
        return;
      }
      refreshTouch = {x: event.touches[0].clientX, y: event.touches[0].clientY};
    }, {passive: true});
    window.addEventListener("touchend", event => {
      if (!refreshTouch || event.changedTouches.length !== 1) return;
      const dx = event.changedTouches[0].clientX - refreshTouch.x;
      const dy = event.changedTouches[0].clientY - refreshTouch.y;
      refreshTouch = null;
      if (dy > 90 && dy > Math.abs(dx) * 1.5 && window.scrollY <= 0 && !$("browse").hidden) {
        offset = 0;
        run(() => browse());
      }
    }, {passive: true});
    window.addEventListener("touchcancel", () => { refreshTouch = null; }, {passive: true});
    $("date-handle").addEventListener("pointerdown", (event) => {
      if (!timelineTotal) return;
      railDragging = true;
      event.preventDefault();
      $("date-handle").setPointerCapture(event.pointerId);
      moveDateRail(event);
    });
    $("date-handle").addEventListener("pointermove", (event) => {
      if (railDragging) moveDateRail(event);
    });
    $("date-handle").addEventListener("pointerup", (event) => {
      if (!railDragging) return;
      railDragging = false;
      moveDateRail(event);
      showDateRail();
    });
    $("date-handle").addEventListener("pointercancel", () => {
      railDragging = false;
      clearTimeout(railJumpTimer);
      showDateRail();
    });
    function moveDateRail(event) {
      const rect = $("date-rail").getBoundingClientRect();
      const fraction = Math.max(0, Math.min(1, (event.clientY - rect.top) / rect.height));
      const index = Math.floor(fraction * Math.max(0, timelineTotal - 1));
      updateDateRail(index);
      clearTimeout(railJumpTimer);
      railJumpTimer = setTimeout(() => run(async () => {
        const target = Math.floor(index / 30) * 30;
        offset = target;
        if (await browse() && offset === target) {
          window.scrollTo({top: 0});
          await loadPreviousBrowse();
        }
      }), railDragging ? 150 : 0);
    }
$("browse-select-all").addEventListener("click", () => {
  $("results").querySelectorAll('input[type="checkbox"]').forEach((entry) => {
    entry.checked = true;
    entry.dispatchEvent(new Event("change"));
  });
});
$("browse-clear").addEventListener("click", () => {
  $("results").querySelectorAll('input[type="checkbox"]').forEach((entry) => {
    entry.checked = false;
    entry.dispatchEvent(new Event("change"));
  });
});
$("browse-collection").addEventListener("change", browseCount);
function removeBrowseItems(ids) {
  const grid = $("results").querySelector(".grid");
  if (!grid || !ids.size) return;
  const cards = [...grid.querySelectorAll(".item")];
  const removed = cards.filter(card => ids.has(card.browseItem?.id));
  if (!removed.length) return;
  const visible = cards.filter(card => {
    const rect = card.getBoundingClientRect();
    return rect.bottom > 80 && rect.top < window.innerHeight;
  });
  const firstVisible = visible[0] || cards[0];
  const anchor = visible.find(card => !ids.has(card.browseItem?.id))
    || cards.slice(0, cards.indexOf(firstVisible)).reverse().find(card => !ids.has(card.browseItem?.id))
    || cards.find(card => !ids.has(card.browseItem?.id));
  const top = anchor?.getBoundingClientRect().top;
  const indices = removed.map(card => Number(card.dataset.index));
  browseRequest++;
  browseController?.abort();
  browseController = new AbortController();
  moreLoading = false;
  for (const card of removed) {
    const year = card.dataset.undated === "true" ? "No Date" : (card.dataset.date || "").slice(0, 4);
    const entry = timelineYears.find(value => value.year === year);
    if (entry) entry.count--;
    card.remove();
  }
  timelineYears = timelineYears.filter(value => value.count > 0);
  for (const card of cards) {
    if (!ids.has(card.browseItem?.id)) {
      const index = Number(card.dataset.index);
      card.dataset.index = String(index - indices.filter(removedIndex => removedIndex < index).length);
    }
  }
  timelineEnd -= removed.length;
  timelineTotal -= removed.length;
  updateNoDateHeading(grid);
  updateDateRail();
  if (anchor) window.scrollBy(0, anchor.getBoundingClientRect().top - top);
  if (!grid.querySelector(".item") && timelineTotal === 0) {
    $("results").replaceChildren(node("p", "No items found."));
  }
  if (typeof window.requestAnimationFrame === "function") window.requestAnimationFrame(maybeLoadMore);
}
async function browseApply(path, payload, verb) {
  if (browseBusy || !browseSelected.size) return;
  const ids = [...browseSelected];
  const request = browseRequest;
  const includeNsfwValue = includeNsfw();
  let confirmed = 0;
  let tagProblems = 0;
  let blockedCollections = 0;
  let blockedSeries = 0;
  const succeeded = new Set();
  const displaced = new Set();
  let tagMembershipKnown = true;
  const excludedTags = $("exclude-tags").value.split(",")
    .map(tag => tag.trim().toLowerCase().replace(/\s+/g, "_"));
  let error = null;
  browseBusy = true;
  browseCount();
  try {
    for (const item_id of ids) {
      if (request !== browseRequest) break;
      try {
        const result = await api(path, {item_id, include_nsfw: includeNsfwValue, ...payload});
        if (result.blocked_by_collection) blockedCollections++;
        else if (result.blocked_by_series) blockedSeries++;
        else if (result.found) {
          confirmed++;
          succeeded.add(item_id);
          if (tagProblemMessage(result)) tagProblems++;
          if (path === "tag") {
            if (!Array.isArray(result.applied_tags)) tagMembershipKnown = false;
            else if ((!includeNsfwValue && result.marked_nsfw)
                || result.applied_tags.some(tag => excludedTags.includes(tag))) displaced.add(item_id);
          }
          if (path === "item-trash") browseSelected.delete(item_id);
        }
      } catch (failure) {
        error = failure;
        if (failure.status === 401) showLogin();
        break;
      }
    }
    if (request === browseRequest) {
      const archive = path === "collection-change" && !$("collection-filter").value
        && lastCollections.some(entry => entry.id === payload.collection_id && entry.system_role === "archive");
      const nsfwTag = path === "tag" && !includeNsfwValue
        && payload.tag_name.split(",").some(tag => tag.trim().toLowerCase() === "nsfw");
      if (path === "tag" && tagMembershipKnown) {
        removeBrowseItems(displaced);
      } else if (path === "item-trash" || archive || (nsfwTag && !tagProblems)) {
        removeBrowseItems(succeeded);
      } else if ((nsfwTag && tagProblems) || $("query").value || activeTag || $("include-tags").value || $("exclude-tags").value) {
        try { await browse(true); }
        catch (failure) { error = failure; if (failure.status === 401) showLogin(); }
      }
    }
    const remaining = ids.length - confirmed;
    message(`${verb} ${confirmed} media item${confirmed === 1 ? "" : "s"}.${tagProblems ? ` ${tagProblems} had blocked tags or require spelling review.` : ""}${blockedCollections ? ` ${blockedCollections} belong to collections; dissolve them first.` : ""}${blockedSeries ? ` ${blockedSeries} belong to series; dissolve them first.` : ""}${remaining ? ` ${remaining} not confirmed; check before retrying.` : ""}${error ? ` ${error.message}` : ""}`);
  } finally {
    browseBusy = false;
    browseCount();
  }
}
$("browse-tag-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const tag = $("browse-tag-input").value;
  if (!tag.trim()) { message("Enter at least one tag."); return; }
  run(() => browseApply("tag", {tag_name: tag}, "Tagged"));
});
$("browse-collection-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const collection = $("browse-collection").value;
  if (collection) run(() => browseApply("collection-change", {collection_id: collection, add: true, item_kind: libraryKind}, "Added"));
});
$("browse-trash-selected").addEventListener("click", () => {
  if (!browseSelected.size || !window.confirm(`Move ${browseSelected.size} selected media items to Trash?`)) return;
  run(() => browseApply("item-trash", {}, "Moved to Trash:"));
});
$("collection-filter").addEventListener("change", () => run(async () => { offset = 0; await browse(); }));
$("collection-dissolve").addEventListener("click", () => run(async () => {
  const collection_id = $("collection-filter").value;
  if (!collection_id || !window.confirm("Dissolve this collection and remove all memberships, including hidden items? The items themselves will remain.")) return;
  const result = await api("collection-dissolve", {collection_id, confirmed: true, item_kind: libraryKind});
  if (!result.found) throw new Error("Collection not found.");
  $("collection-filter").value = "";
  offset = 0;
  await browse();
  message("Collection dissolved. Items remain in the archive.");
}));
$("mode-media").addEventListener("click", () => run(() => setLibraryKind("media")));
$("mode-text").addEventListener("click", () => run(() => setLibraryKind("text")));
async function setLibraryKind(kind, record = true) {
  if (record) pushView({panel: "browse", kind});
  if (record) selectSidebar(kind === "text" ? "text-browse" : "photos-browse");
  contributorSelections[libraryKind] = contributorSelection;
  libraryKind = kind;
  libraryNavigation();
  contributorSelection = contributorSelections[kind];
  textRequest++;
  $("mode-media").setAttribute("aria-pressed", String(kind === "media"));
  $("mode-text").setAttribute("aria-pressed", String(kind === "text"));
  $("collection-filter").value = "";
  activeTag = "";
  excludedItem = null;
  offset = 0;
  panel("browse");
  await browse();
}
$("collection-create").addEventListener("submit", (event) => {
  event.preventDefault();
  run(async () => {
    await api("collection-create", {name: $("collection-name").value, item_kind: libraryKind});
    $("collection-name").value = "";
    await browse();
  });
});
$("contributors-all").addEventListener("click", () => {
  contributorSelection = [];
  contributorSelections[libraryKind] = contributorSelection;
  offset = 0;
  run(() => browse());
});
async function textOptions(id, target, request) {
  const details = await api("text-read", {item_id: id, page: 0, include_nsfw: includeNsfw()});
  if (request !== textRequest || !details.found) return;
  const section = node("section");
  section.append(node("h3", "Text"));
  const form = node("form");
  for (const [labelText, key, value, max] of [
    ["Title", "item_title", details.title, 200],
    ["Author", "author_name", details.author, 200],
    ["Publication date", "publish_date", details.publish_date, 64],
    ["Description", "description", details.description, 4096]
  ]) {
    const label = node("label", labelText);
    const field = node("input");
    field.name = key;
    field.value = value || "";
    field.maxLength = max;
    if (key === "item_title") field.required = true;
    label.append(field);
    form.append(label);
  }
  const save = node("button", "Save metadata");
  save.type = "submit";
  form.append(save);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    run(async () => {
      const values = Object.fromEntries(new FormData(form));
      const result = await api("text-update", {item_id: id, include_nsfw: includeNsfw(), ...values});
      if (!result.found) throw new Error("Text not found.");
      await showItem(id);
      message("Metadata saved.");
    });
  });
  section.append(form);
  const pages = node("nav");
  pages.setAttribute("aria-label", "Reading options");
  if (details.pages > 1) pages.append(button("Read whole text", () => showTextReader(id, null)));
  for (let page = 0; page < details.pages; page++) {
    pages.append(button(details.pages === 1 ? "Read text" : `Page ${page + 1}`, () => showTextReader(id, page)));
  }
  section.append(pages);
  target.append(section);
}
async function showTextReader(id, page) {
  const request = ++textRequest;
  const nsfw = includeNsfw();
  const target = $("detail");
  target.replaceChildren(node("p", "Loading text."));
  let offset = 0;
  let content = "";
  let details;
  let revision = null;
  do {
    details = await api("text-read", {item_id: id, page, offset, include_nsfw: nsfw});
    if (request !== textRequest || nsfw !== includeNsfw()) return;
    if (!details.found) { target.replaceChildren(node("p", "Text not found.")); return; }
    if (revision !== null && revision !== details.revision) {
      target.replaceChildren(node("p", "Text changed while loading. Open it again."));
      return;
    }
    revision = details.revision;
    content += details.content;
    offset = details.next_offset;
  } while (offset !== null);
  target.replaceChildren();
  const controls = node("nav");
  controls.append(button("Back to text", () => showItem(id)));
  if (page !== null && page > 0) controls.append(button("Previous page", () => showTextReader(id, page - 1)));
  if (page !== null && page + 1 < details.pages) controls.append(button("Next page", () => showTextReader(id, page + 1)));
  const reader = node("article");
  reader.className = "reader";
  let light = localStorage.getItem("canalave-reader-theme") === "light";
  function applyTheme() { reader.classList.toggle("reader-light", light); }
  controls.append(button("Toggle light/dark", async () => {
    light = !light;
    localStorage.setItem("canalave-reader-theme", light ? "light" : "dark");
    applyTheme();
  }));
  target.append(controls, reader);
  reader.append(node("h2", details.title));
  if (details.author) reader.append(node("p", details.author));
  const body = node("div", content);
  body.className = "reader-body";
  reader.append(body);
  applyTheme();
  if (page !== null) {
    const edit = button("Edit page", async () => {
      edit.disabled = true;
      const editor = node("textarea");
      editor.className = "reader-editor";
      editor.value = content;
      body.replaceWith(editor);
      const save = button("Save page", async () => {
        const before = Array.from(content);
        const after = Array.from(editor.value);
        let start = 0, end = 0;
        while (start < before.length && start < after.length && before[start] === after[start]) start++;
        while (end < before.length - start && end < after.length - start &&
               before[before.length - 1 - end] === after[after.length - 1 - end]) end++;
        const change = after.slice(start, after.length - end).join("");
        if (new TextEncoder().encode(change).length > 256 * 1024) throw new Error("This edit is too large; save it in smaller changes.");
        const result = await api("text-update", {item_id: id, page, text: change, edit_start: start, edit_delete: before.length - start - end, revision, include_nsfw: includeNsfw()});
        if (!result.found) throw new Error("Text not found.");
        if (result.conflict) throw new Error("Text changed elsewhere. Reopen it before editing.");
        await showTextReader(id, page);
        message("Page saved.");
      });
      controls.append(save);
    });
    controls.append(edit);
  }
}
async function chooseSeries(itemId) {
  const dialog = node("dialog");
  dialog.setAttribute("aria-label", "Choose a series");
  const content = node("div");
  dialog.append(node("h2", "Add to series"), content, button("Cancel", async () => dialog.close()));
  document.body.append(dialog);
  dialog.addEventListener("close", () => dialog.remove(), {once: true});
  let page = 0;
  async function load() {
    content.replaceChildren(node("p", "Loading series."));
    const data = await api("series-list", {offset: page, include_nsfw: includeNsfw(), nsfw_only: includeNsfw()});
    content.replaceChildren();
    if (!data.items.length) content.append(node("p", "No editable series found."));
    const grid = node("div");
    grid.className = "grid";
    for (const series of data.items) {
      const card = node("article");
      card.className = "item";
      const select = button("", async () => {
        const result = await api("series-add", {series_id: series.id, item_id: itemId, include_nsfw: includeNsfw()});
        if (!result.found) throw new Error("The item or series is no longer available.");
        dialog.close();
        await openItem(series.id);
      });
      select.setAttribute("aria-label", `Add to ${series.name}`);
      if (series.cover_kind === "file" && (imageType(series.cover_name) || videoType(series.cover_name))) {
        const image = node("img");
        image.alt = series.name;
        image.loading = "lazy";
        image.src = mediaUrl(series.id, true);
        select.append(image);
      } else select.textContent = series.name;
      card.append(select);
      grid.append(card);
    }
    content.append(grid);
    const navigation = node("div");
    navigation.className = "row";
    if (page) navigation.append(button("Previous", async () => { page -= 30; await load(); }));
    if (data.more) navigation.append(button("Next", async () => { page += 30; await load(); }));
    content.append(navigation);
  }
  dialog.showModal();
  await load();
}

async function showItem(id, pageIndex = 0) {
  const request = ++textRequest;
  panel("item-page");
  const item = await api("item", {item_id: id, include_nsfw: includeNsfw(), nsfw_only: includeNsfw()});
  if (request !== textRequest) return;
  const target = $("detail");
  const tagsOpen = target.dataset.itemId === id ? target.querySelector(".tag-section")?.open : true;
  target.replaceChildren();
  target.dataset.itemId = id;
  if (!item.found) { target.append(node("p", "Item not found.")); return; }
  item.has_text ??= item.kind === "text";
  item.has_media ??= item.kind !== "text";
  const itemLibrary = (libraryKind === "text" ? item.has_text : item.has_media)
    ? libraryKind : item.has_text ? "text" : "media";
  if (libraryKind !== itemLibrary) {
    contributorSelections[libraryKind] = contributorSelection;
    libraryKind = itemLibrary;
    contributorSelection = contributorSelections[itemLibrary];
    $("collection-filter").value = "";
  }
  $("mode-media").setAttribute("aria-pressed", String(libraryKind === "media"));
  $("mode-text").setAttribute("aria-pressed", String(libraryKind === "text"));
  const identity = node("details");
  identity.append(node("summary", "Metadata"), node("p", item.name), node("code", item.id));
  if (item.date) identity.append(node("p", `Date: ${item.date}`));
  if (item.contributors?.length) identity.append(node("p", `From: ${item.contributors.join(", ")}`));
  target.append(identity);
  let series = null;
  let seriesPage = null;
  if (item.is_series) {
    series = await api("series-get", {series_id: id, include_nsfw: includeNsfw()});
    if (request !== textRequest) return;
    if (!series.found || !series.pages.length) throw new Error("Series is no longer available.");
    pageIndex = Math.max(0, Math.min(pageIndex, series.pages.length - 1));
    seriesPage = series.pages[pageIndex];
    const section = node("section");
    section.className = "series-controls";
    section.append(node("h3", `Series · Page ${pageIndex + 1} of ${series.pages.length}`));
    const navigation = node("div");
    navigation.className = "row";
    const previous = button("Previous page", () => showItem(id, pageIndex - 1));
    previous.disabled = pageIndex === 0;
    const next = button("Next page", () => showItem(id, pageIndex + 1));
    next.disabled = pageIndex === series.pages.length - 1;
    navigation.append(previous, next);
    section.append(navigation);
    if (series.complete) {
      section.append(node("p", "Series complete."));
      section.append(button("Edit series", async () => {
        await api("series-complete", {series_id: id, complete: false, include_nsfw: includeNsfw()});
        await showItem(id, pageIndex);
      }));
    } else {
      const edit = node("div");
      edit.className = "row";
      for (const [label, direction] of [["Move earlier", -1], ["Move later", 1]]) {
        const move = button(label, async () => {
          const ids = series.pages.map((page) => page.id);
          [ids[pageIndex], ids[pageIndex + direction]] = [ids[pageIndex + direction], ids[pageIndex]];
          await api("series-reorder", {series_id: id, item_ids: ids, include_nsfw: includeNsfw()});
          await showItem(id, pageIndex + direction);
        });
        move.disabled = pageIndex + direction < 0 || pageIndex + direction >= series.pages.length;
        edit.append(move);
      }
      edit.append(button("Remove page", async () => {
        const result = await api("series-remove", {series_id: id, item_id: seriesPage.id, include_nsfw: includeNsfw()});
        if (!result.found) throw new Error("Page is no longer in this series.");
        if (result.dissolved) { history.pushState({}, "", browsePath()); panel("browse"); await browse(); }
        else await showItem(id, pageIndex);
      }));
      edit.append(button("Mark complete", async () => {
        await api("series-complete", {series_id: id, complete: true, include_nsfw: includeNsfw()});
        await showItem(id, pageIndex);
      }));
      edit.append(button("Dissolve series", async () => {
        if (!window.confirm("Dissolve this series? Pages keep their original tags and collections. Series-only tags and collections are discarded.")) return;
        const result = await api("series-dissolve", {series_id: id, confirmed: true, include_nsfw: includeNsfw()});
        if (!result.found) throw new Error("Series is no longer available.");
        history.pushState({}, "", browsePath());
        panel("browse");
        await browse();
      }));
      section.append(edit);
    }
    target.append(section);
  } else if ((item.kind === "file" || item.kind === "text") && item.archived) {
    const actions = node("div");
    actions.className = "row";
    actions.append(button("Create series", async () => {
      const result = await api("series-create", {item_id: id, include_nsfw: includeNsfw()});
      if (!result.found) throw new Error("This item cannot be added to a series.");
      await openItem(result.series_id);
    }));
    actions.append(button("Add to series", () => chooseSeries(id)));
    target.append(actions);
  }
  if (!item.is_series && (item.kind === "file" || item.kind === "text")) {
    target.append(button("Move to trash", async () => {
      const result = await api("item-trash", {item_id: id, include_nsfw: includeNsfw()});
      if (result.blocked_by_collection) throw new Error("Dissolve this item's collections before moving it to Trash.");
      if (!result.found) throw new Error("Item could not be moved to Trash.");
      target.replaceChildren();
      history.pushState({}, "", browsePath());
      panel("browse");
      await browse();
    }));
  }
  if (item.has_text) {
    await textOptions(id, target, request);
    if (request !== textRequest) return;
  }
  if (!item.has_text) {
    if (item.content) target.append(node("pre", item.content));
    if (item.content_truncated) target.append(node("p", "Text preview truncated."));
  }
  const tagSection = node("details");
  tagSection.className = "tag-section";
  tagSection.open = tagsOpen ?? true;
  tagSection.append(node("summary", "Tags"));
  const tags = node("div");
  tags.className = "tags";
  if (item.classification === "nsfw") {
    const bubble = node("span");
    bubble.className = "tag nsfw";
    const remove = button("×", async () => {
      const result = await api("classify", {item_id: id, nsfw: false, include_nsfw: true});
      if (result.blocked_by_series) throw new Error("Remove or reclassify NSFW pages before clearing this series.");
      target.replaceChildren();
      history.pushState({}, "", browsePath());
      panel("browse");
      await browse();
    });
    remove.setAttribute("aria-label", "Remove NSFW classification");
    bubble.append(node("span", "nsfw"), remove);
    tags.append(bubble);
  }
  for (const tag of item.tags) {
    const bubble = node("span");
    bubble.className = "tag";
    bubble.append(button(`${tag} (${(item.tag_counts?.[tag] || 0) + 1})`, async () => {
      activeTag = tag;
      excludedItem = id;
      $("query").value = "";
      offset = 0;
      target.replaceChildren();
      history.pushState({}, "", browsePath());
      panel("browse");
      await browse();
      $("results").scrollIntoView({behavior: "smooth", block: "start"});
    }));
    if ((item.pending_tags || []).includes(tag)) {
      const accept = button("✓", async () => {
        await api("tag-accept", {item_id: id, tag_name: tag, include_nsfw: includeNsfw()});
        await showItem(id);
      });
      accept.setAttribute("aria-label", `Accept ${tag}`);
      bubble.append(accept);
    }
    if (!(item.is_series && tag === "meta_series")) {
      const remove = button("×", async () => {
        await api("tag-remove", {item_id: id, tag_name: tag, include_nsfw: includeNsfw()});
        await showItem(id, pageIndex);
      });
      remove.setAttribute("aria-label", `Remove ${tag}`);
      bubble.append(remove);
    }
    tags.append(bubble);
  }
  tagSection.append(tags);
  const addTag = node("form");
  const input = node("input");
  input.placeholder = "Add tags, separated by commas";
  input.maxLength = 1024;
  input.required = true;
  input.setAttribute("aria-label", "New tag");
  const submit = node("button", "Add tag");
  submit.type = "submit";
  addTag.append(input, submit);
  addTag.addEventListener("submit", (event) => {
    event.preventDefault();
    run(async () => {
      const result = await api("tag", {item_id: id, tag_name: input.value, include_nsfw: includeNsfw()});
      await showItem(id);
      await browse();
      message(tagProblemMessage(result));
    });
  });
  tagSection.append(addTag);
  if (item.suggested_tags?.length) {
    tagSection.append(node("p", "Other suggestions (low confidence):"));
    const suggestions = node("div");
    suggestions.className = "tags";
    for (const tag of item.suggested_tags) {
      const bubble = node("span");
      bubble.className = "tag";
      bubble.append(button(`✓ ${tag}`, async () => {
        const result = await api("tag", {item_id: id, tag_name: tag, include_nsfw: includeNsfw()});
        await showItem(id);
        message(tagProblemMessage(result));
      }));
      const reject = button("×", async () => {
        await api("tag-remove", {item_id: id, tag_name: tag, include_nsfw: includeNsfw()});
        await showItem(id);
      });
      reject.setAttribute("aria-label", `Reject ${tag}`);
      bubble.append(reject);
      suggestions.append(bubble);
    }
    tagSection.append(suggestions);
  }
  target.append(tagSection);
  let mediaCollections = [];
  for (const itemKind of ["media", "text"]) {
    if (itemKind === "text" ? !item.has_text : !item.has_media) continue;
    const collections = await api("collections", {item_id: id, include_nsfw: includeNsfw(), nsfw_only: includeNsfw(), item_kind: itemKind});
    if (request !== textRequest) return;
    if (itemKind === "media") mediaCollections = collections.collections;
    if (!collections.collections.length) continue;
    const list = node("div");
    list.append(node("p", item.has_text && item.has_media ? `${itemKind === "text" ? "Text" : "Media"} collections` : "Collections"));
    for (const collection of collections.collections) {
      list.append(button(`${collection.contains_item ? "Remove from" : "Add to"} ${collection.name}`, async () => {
        await api("collection-change", {collection_id: collection.id, item_id: id, add: !collection.contains_item, include_nsfw: includeNsfw(), item_kind: itemKind});
        await showItem(id);
      }));
    }
    target.append(list);
  }
  for (const source of item.source_links || []) {
    const link = node("a", "Source page");
    link.href = source;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    identity.append(link);
  }
  if (item.location) identity.append(node("p", `Location: ${item.location.latitude}, ${item.location.longitude}`));
  for (const entry of item.metadata) {
    const data = node("pre", `${entry.namespace} / ${entry.key}: ${entry.value}${entry.truncated ? " … [truncated]" : ""}`);
    data.className = "metadata";
    identity.append(data);
  }
  if (item.metadata_more) identity.append(node("p", "Additional metadata records are not shown."));
  const mediaItem = seriesPage ? {...item, ...seriesPage} : item;
  if (mediaItem.kind === "file" && item.archived) {
    const type = imageType(mediaItem.name) ? "img"
      : videoType(mediaItem.name) ? "video" : null;
    if (type) {
      const media = node(type);
      if (type === "img") media.alt = "Image preview";
      else {
        media.controls = true;
        media.preload = "metadata";
        media.addEventListener("error", () => {
          const notice = node("p", "This browser cannot play this video. Use the original download to open it in a compatible player.");
          media.replaceWith(notice);
        }, {once: true});
      }
      media.src = mediaUrl(mediaItem.id, type === "img", type === "video");
      if (series) {
        let touch = null;
        media.addEventListener("touchstart", (event) => {
          if (event.touches.length === 1) touch = [event.touches[0].clientX, event.touches[0].clientY];
        }, {passive: true});
        media.addEventListener("touchend", (event) => {
          if (!touch || event.changedTouches.length !== 1) return;
          const dx = event.changedTouches[0].clientX - touch[0];
          const dy = event.changedTouches[0].clientY - touch[1];
          touch = null;
          if (Math.abs(dx) < 50 || Math.abs(dx) <= Math.abs(dy) * 1.5) return;
          const next = pageIndex + (dx < 0 ? 1 : -1);
          if (next >= 0 && next < series.pages.length) run(() => showItem(id, next));
        }, {passive: true});
      }
      if (type === "img") {
        const frame = node("div");
        frame.className = "face-image";
        frame.append(media);
        target.append(frame);
        const similarResults = node("div");
        similarResults.className = "similar-results";
        similarResults.append(node("p", "Loading possible matches…"));
        target.append(similarResults);
        api("similar", {item_id: item.id, include_nsfw: includeNsfw(), nsfw_only: includeNsfw()}).then((similar) => {
          if (!similarResults.isConnected) return;
          similarResults.replaceChildren(node("p", "Possible matches; these are not confirmed groups."));
          const grid = node("div");
          grid.className = "grid";
          for (const match of similar.items) {
            const card = node("article");
            card.className = "item";
            const open = button("", () => openItem(match.id));
            open.setAttribute("aria-label", `Open ${match.name}`);
            const image = node("img");
            image.alt = match.name;
            image.loading = "lazy";
            image.src = mediaUrl(match.id, true);
            open.append(image);
            card.append(open);
            grid.append(card);
          }
          if (similar.items.length) similarResults.append(grid);
          else similarResults.append(node("p", "No matches found."));
        }).catch(() => {
          if (similarResults.isConnected) similarResults.replaceChildren(node("p", "Could not load possible matches."));
        });
        target.append(button("Add face", async () => {
          frame.classList.add("selecting");
          message("Drag a box around the face.");
          let start = null;
          let box = null;
          const point = (event) => {
            const rect = media.getBoundingClientRect();
            return [Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width)),
              Math.max(0, Math.min(1, (event.clientY - rect.top) / rect.height))];
          };
          frame.onpointerdown = (event) => {
            if (!media.complete || !media.naturalWidth) return;
            event.preventDefault();
            start = point(event);
            frame.setPointerCapture(event.pointerId);
            box = node("div");
            box.className = "face-box";
            frame.append(box);
          };
          frame.onpointermove = (event) => {
            if (!start) return;
            const end = point(event);
            const left = Math.min(start[0], end[0]), top = Math.min(start[1], end[1]);
            Object.assign(box.style, {left: `${left * 100}%`, top: `${top * 100}%`,
              width: `${Math.abs(end[0] - start[0]) * 100}%`, height: `${Math.abs(end[1] - start[1]) * 100}%`});
          };
          frame.onpointerup = (event) => {
            if (!start) return;
            const end = point(event);
            const selection = [Math.min(start[0], end[0]), Math.min(start[1], end[1]),
              Math.abs(end[0] - start[0]), Math.abs(end[1] - start[1])];
            start = null;
            box.remove();
            frame.classList.remove("selecting");
            frame.onpointerdown = frame.onpointermove = frame.onpointerup = null;
            if (selection[2] < 0.01 || selection[3] < 0.01) { message("Draw a larger face box."); return; }
            const name = window.prompt("Face name (leave blank for review):");
            if (name === null) return;
            run(async () => {
              const added = await api("face-add", {item_id: mediaItem.id, box: selection, include_nsfw: includeNsfw()});
              if (!added.found) throw new Error("Face could not be added.");
              if (name.trim()) await api("face-assign", {face_id: added.face_id, person_name: name, include_nsfw: includeNsfw()});
              message(name.trim() ? "Face added." : "Face added to review.");
            });
          };
        }));
      } else target.append(media);
    }
    const link = node("a", "Open or download original");
    link.href = mediaUrl(mediaItem.id);
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    const download = node("p");
    download.append(link);
    target.append(download);
  }
  if (mediaItem.kind === "file" && item.archived && (imageType(mediaItem.name) || videoType(mediaItem.name))) {
    showMediaViewer(target, item, mediaItem, series, pageIndex, mediaCollections);
  } else target.scrollIntoView({behavior: "smooth", block: "start"});
}

function showMediaViewer(target, item, mediaItem, series, pageIndex, collections) {
  const iconPaths = {
    Copy: "M9 9h11v11H9z M15 9V4H4v11h5",
    Download: "M12 3v12 M7 10l5 5 5-5 M4 18v2h16v-2",
    "Add to": "M3 6h6l2 2h10v12H3z M12 11v6 M9 14h6",
    Trash: "M4 7h16 M9 7V4h6v3 M6 7l1 13h10l1-13 M10 11v5 M14 11v5"
  };
  function viewerIcon(element, label) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("aria-hidden", "true");
    path.setAttribute("d", iconPaths[label]);
    svg.append(path);
    element.prepend(svg);
    return element;
  }
  const details = node("dialog");
  details.className = "viewer-details";
  const closeDetails = button("Close", async () => details.close());
  while (target.firstChild) details.append(target.firstChild);
  viewerMessage = node("p");
  viewerMessage.hidden = true;
  viewerMessage.setAttribute("role", "status");
  details.prepend(closeDetails, viewerMessage);

  const viewer = node("div");
  viewer.className = "media-viewer";
  const top = node("div");
  top.className = "viewer-top";
  const back = button("\u2190", backFromItem);
  back.setAttribute("aria-label", "Back");
  top.append(back);
  const date = node("strong", item.date || item.name);
  top.append(date);
  const favorites = collections.find(collection => collection.system_role === "favorites");
  if (favorites) {
    const star = button(favorites.contains_item ? "\u2605" : "\u2606", async () => {
      const result = await api("collection-change", {collection_id: favorites.id, item_id: item.id,
        add: !favorites.contains_item, include_nsfw: includeNsfw(), item_kind: "media"});
      if (!result.found) throw new Error("Could not change Favorites.");
      favorites.contains_item = !favorites.contains_item;
      star.textContent = favorites.contains_item ? "\u2605" : "\u2606";
      star.setAttribute("aria-label", favorites.contains_item ? "Remove from Favorites" : "Add to Favorites");
    });
    star.setAttribute("aria-label", favorites.contains_item ? "Remove from Favorites" : "Add to Favorites");
    top.append(star);
  }
  const menu = node("details");
  menu.className = "viewer-menu";
  const summary = node("summary", "\u22ee");
  summary.setAttribute("aria-label", "Item options");
  const options = node("div");
  const openDetails = async () => { menu.open = false; details.showModal(); };
  options.append(button("Metadata and tags", openDetails), button("Collections and series", openDetails));
  const archive = collections.find(collection => collection.system_role === "archive");
  if (archive) options.append(button(archive.contains_item ? "Remove from Archive" : "Archive", async () => {
    const changed = await api("collection-change", {collection_id: archive.id, item_id: item.id,
      add: !archive.contains_item, include_nsfw: includeNsfw(), item_kind: "media"});
    if (!changed.found) throw new Error("Could not change Archive.");
    archive.contains_item = !archive.contains_item;
    await showItem(item.id, pageIndex);
  }));
  menu.append(summary, options);
  top.append(menu);
  viewer.append(top);
  const center = node("div");
  center.className = "viewer-center";
  const type = imageType(mediaItem.name) ? "img" : "video";
  const media = node(type);
  if (type === "img") media.alt = mediaItem.name;
  else { media.controls = true; media.preload = "metadata"; }
  media.src = mediaUrl(mediaItem.id, false, type === "video");
  center.append(media);
  viewer.append(center);
  const actions = node("nav");
  actions.className = "viewer-actions";
  if (series && pageIndex > 0) actions.append(button("Previous", () => showItem(item.id, pageIndex - 1)));
  if (series && pageIndex + 1 < series.pages.length) actions.append(button("Next", () => showItem(item.id, pageIndex + 1)));
  actions.append(viewerIcon(button("Copy", async () => {
    if (!navigator.clipboard || typeof ClipboardItem === "undefined") throw new Error("Copy is not supported by this browser.");
    const response = await fetch(mediaUrl(mediaItem.id), {credentials: "same-origin", cache: "no-store"});
    if (!response.ok) throw new Error("Could not copy this file.");
    const blob = await response.blob();
    try {
      await navigator.clipboard.write([new ClipboardItem({[blob.type]: blob})]);
    } catch (error) {
      if (!blob.type.startsWith("image/") || typeof createImageBitmap === "undefined") throw error;
      const bitmap = await createImageBitmap(blob);
      try {
        const canvas = node("canvas");
        canvas.width = bitmap.width;
        canvas.height = bitmap.height;
        canvas.getContext("2d").drawImage(bitmap, 0, 0);
        const png = await new Promise(resolve => canvas.toBlob(resolve, "image/png"));
        if (!png) throw new Error("Could not copy this image.");
        await navigator.clipboard.write([new ClipboardItem({"image/png": png})]);
      } finally {
        bitmap.close();
      }
    }
    message("Copied to clipboard.");
  }), "Copy"));
  const download = node("a", "Download");
  download.href = mediaUrl(mediaItem.id);
  download.download = mediaItem.name;
  actions.append(viewerIcon(download, "Download"), viewerIcon(button("Add to", openDetails), "Add to"));
  if (!item.is_series) actions.append(viewerIcon(button("Trash", async () => {
    if (!window.confirm("Move this item to Trash?")) return;
    const result = await api("item-trash", {item_id: item.id, include_nsfw: includeNsfw()});
    if (!result.found) throw new Error(result.blocked_by_collection ? "Remove this item from its collections first." : "This item cannot be moved to Trash.");
    history.pushState({}, "", browsePath());
    panel("browse");
    await browse();
  }), "Trash"));
  viewer.append(actions);
  target.append(viewer, details);
}

$("load-review").addEventListener("click", () => run(() => loadReview()));
async function loadReview(id = null) {
  const item = await api("review", {item_id: id, excluded: reviewSeen, include_nsfw: includeNsfw()});
  const target = $("review");
  target.replaceChildren();
  if (!item.found) { target.append(node("p", "No more items in this session.")); return false; }
  const metadata = node("details");
  metadata.append(node("summary", "Metadata"), node("p", item.name), node("p", `ID: ${item.item_id} · ${item.classification}`));
  target.append(metadata);
  if (item.excerpt) target.append(node("pre", item.excerpt));
  if (videoType(item.name)) {
    const video = node("video");
    video.controls = true;
    video.preload = "metadata";
    video.src = mediaUrl(item.item_id, false, true);
    target.append(video);
  } else {
    preview(target, item.preview);
  }
  const tagSection = node("details");
  tagSection.className = "tag-section";
  tagSection.open = true;
  tagSection.append(node("summary", "Tags"));
  const tags = node("div");
  tags.className = "tags";
  async function setReviewSafety(nsfw) {
    const result = await api("classify", {item_id: item.item_id, nsfw, include_nsfw: includeNsfw()});
    if (!result.found) throw new Error("NSFW classification could not be updated.");
    if (nsfw && !includeNsfw()) {
      reviewSeen.push(item.item_id);
      await loadReview();
      message("Marked NSFW; the item is hidden in this view.");
    } else await loadReview(item.item_id);
    await browse();
  }
  const safetyTag = node("span");
  safetyTag.className = "tag nsfw";
  if (item.classification === "nsfw") {
    const remove = button("×", () => setReviewSafety(false));
    remove.setAttribute("aria-label", "Remove NSFW classification");
    safetyTag.append(node("span", "nsfw"), remove);
  } else {
    const add = button("+ nsfw", () => setReviewSafety(true));
    add.setAttribute("aria-label", "Add NSFW classification");
    safetyTag.append(add);
  }
  tags.append(safetyTag);
  for (const tag of item.tags) {
    const bubble = node("span");
    bubble.className = "tag";
    bubble.append(node("span", tag));
    const remove = button("×", async () => {
      await api("tag-remove", {item_id: item.item_id, tag_name: tag, include_nsfw: includeNsfw()});
      await loadReview(item.item_id);
    });
    remove.setAttribute("aria-label", `Remove ${tag}`);
    bubble.append(remove);
    tags.append(bubble);
  }
  tagSection.append(tags);
  for (const conflict of item.tag_conflicts || []) {
    const choices = node("div");
    choices.append(node("p", `Choose the existing tag for "${conflict.incoming}":`));
    for (const candidate of conflict.candidates) {
      choices.append(button(candidate, async () => {
        const result = await api("tag-resolve", {
          item_id: item.item_id, conflict_id: conflict.id, candidate_name: candidate, include_nsfw: includeNsfw()
        });
        if (!result.found) throw new Error("Tag conflict could not be resolved.");
        await loadReview(item.item_id);
      }));
    }
    tagSection.append(choices);
  }
  for (const tag of item.suggestions) {
    tagSection.append(button(`Accept: ${tag.suggestion}`, async () => {
      await api("accept", {item_id: item.item_id, review_id: tag.id, include_nsfw: includeNsfw()});
      await loadReview(item.item_id);
    }));
  }
  tagSection.append(button("Add tag", async () => {
    const tag = window.prompt("Tags, separated by commas:");
    if (!tag) return;
    const result = await api("tag", {item_id: item.item_id, tag_name: tag, include_nsfw: includeNsfw()});
    if (!result.found) throw new Error("Tag could not be added.");
    if (!(await loadReview(item.item_id)) && !includeNsfw()) {
      reviewSeen.push(item.item_id);
      await loadReview();
      await browse();
      message("The item is no longer visible in this view.");
    } else message(tagProblemMessage(result));
  }));
  if (item.suggestions.length) {
    tagSection.append(button("Confirm all tags", async () => {
      await api("confirm-all", {item_id: item.item_id, include_nsfw: includeNsfw()});
      await loadReview(item.item_id);
    }));
  }
  target.append(tagSection);
  if (item.safety_pending) {
    for (const [label, nsfw] of [["Mark NSFW", true], ["Mark not NSFW", false]]) {
      target.append(button(label, async () => {
        await setReviewSafety(nsfw);
      }));
    }
  }
  target.append(button(item.suggestions.length ? "Reject displayed suggestions and next" : "Mark review complete", async () => {
    const result = await api("finish", {item_id: item.item_id, review_ids: item.suggestions.map((tag) => tag.id), include_nsfw: includeNsfw()});
    if (result.found && result.remaining_tags) await loadReview(item.item_id);
    else { reviewSeen.push(item.item_id); await loadReview(); }
  }));
  target.append(button("Skip", async () => { reviewSeen.push(item.item_id); await loadReview(); }));
  target.append(button("Move to trash", async () => {
    const result = await api("item-trash", {item_id: item.item_id, include_nsfw: includeNsfw()});
    if (result.blocked_by_collection) throw new Error("Dissolve this item's collections before moving it to Trash.");
    if (!result.found) throw new Error("Item could not be moved to Trash.");
    reviewSeen.push(item.item_id);
    await loadReview();
    await browse();
  }));
  return true;
}

async function loadTrash() {
  const request = ++trashRequest;
  const data = await api("trash", {include_nsfw: includeNsfw(), nsfw_only: includeNsfw(), query: $("trash-query").value, offset: trashOffset, item_kind: libraryKind});
  if (request !== trashRequest) return;
  if (!data.items.length && trashOffset) { trashOffset = Math.max(0, trashOffset - 30); return loadTrash(); }
  const target = $("trash-items");
  target.replaceChildren();
  if (!data.items.length) target.append(node("p", $("trash-query").value.trim() ? "No items found." : "Trash is empty."));
  for (const item of data.items) {
    const card = node("article");
    card.className = "trash-card";
    if (item.kind === "file" && item.archived && (imageType(item.name) || videoType(item.name))) {
      const image = node("img");
      image.alt = item.name;
      image.loading = "lazy";
      image.src = mediaUrl(item.id, true, false, true);
      card.append(image);
    }
    card.append(node("p", item.name), button("Restore", async () => {
      const restored = await api("trash-restore", {item_id: item.id, include_nsfw: includeNsfw()});
      if (!restored.found) throw new Error("This item could not be restored; it may already have been deleted.");
      reviewSeen = reviewSeen.filter((id) => id !== item.id);
      await loadTrash();
      await browse(true);
    }));
    target.append(card);
  }
  $("trash-previous").hidden = trashOffset === 0;
  $("trash-next").hidden = !data.more;
  await loadPurgeStatus();
}
async function loadPurgeStatus() {
  const status = await api("trash-purge-status");
  $("trash-status").textContent = status.pending
    ? `Deleting ${status.pending} queued item${status.pending === 1 ? "" : "s"} in the background.${status.failed ? ` ${status.failed} failed; retrying automatically.` : ""}`
    : status.pending_blobs ? "Removing stored files in the background; failures retry automatically." : "";
}
$("trash-search").addEventListener("submit", (event) => {
  event.preventDefault();
  trashOffset = 0;
  run(loadTrash);
});
$("trash-previous").addEventListener("click", () => { trashOffset = Math.max(0, trashOffset - 30); run(loadTrash); });
$("trash-next").addEventListener("click", () => { trashOffset += 30; run(loadTrash); });
$("empty-trash").addEventListener("click", () => run(async () => {
  const scope = includeNsfw() ? "all NSFW items" : "all non-NSFW items";
  if (!window.confirm(`Permanently delete ${scope} in Trash and their stored files, including any not listed? This cannot be undone. Original Takeout archives remain untouched.`)) return;
  $("empty-trash").disabled = true;
  try {
    const result = await api("trash-queue-purge", {confirmed: true, include_nsfw: includeNsfw(), nsfw_only: includeNsfw()});
    trashOffset = 0;
    await loadTrash();
    message(`Queued ${result.queued} item${result.queued === 1 ? "" : "s"} for permanent deletion.`);
  } catch (error) {
    try { await loadTrash(); } catch (_) {}
    throw new Error(`Could not confirm trash deletion was queued. Refresh before retrying. ${error.message}`);
  } finally {
    $("empty-trash").disabled = false;
  }
}));

$("load-face").addEventListener("click", () => run(loadFace));
async function loadFace() {
  const face = await api("face", {excluded: faceSeen, include_nsfw: includeNsfw(), include_assigned: $("assigned").checked});
  const target = $("face");
  target.replaceChildren();
  if (!face.found) { target.append(node("p", "No more faces in this session.")); return; }
  target.append(node("h3", face.name), node("p", `Status: ${face.status}`));
  if (face.suggested) target.append(node("p", `Suggested: ${face.suggested}`));
  preview(target, face.preview);
  async function assign(name) {
    await api("face-assign", {face_id: face.face_id, person_name: name, include_nsfw: includeNsfw()});
    faceSeen.push(face.face_id);
    await loadFace();
  }
  if (face.suggested) target.append(button("Confirm suggestion", () => assign(face.suggested)));
  target.append(button("Name or correct", async () => {
    const name = window.prompt("Name:");
    if (name) await assign(name);
  }));
  target.append(button("Skip", async () => { faceSeen.push(face.face_id); await loadFace(); }));
}

async function loadFaceGallery() {
  const request = ++faceRequest;
  const target = $("face-results");
  target.replaceChildren(node("p", "Loading faces."));
  const data = await api(faceGroup ? "face-gallery" : "face-groups", {
    query: $("face-query").value.trim(),
    status: $("face-status").value,
    offset: faceOffset,
    include_nsfw: includeNsfw(),
    nsfw_only: includeNsfw(),
    ...(faceGroup ? {person_id: faceGroup} : {})
  });
  if (request !== faceRequest) return;
  if (!data.faces.length && faceOffset > 0) {
    faceOffset = Math.max(0, faceOffset - 20);
    return loadFaceGallery();
  }
  target.replaceChildren();
  if (faceGroup) target.append(button("Back to people", async () => {
    faceGroup = null; faceOffset = 0; await loadFaceGallery();
  }));
  if (faceMergeSource) {
    target.append(node("p", "Choose the person to keep, or cancel the merge."));
    target.append(button("Cancel merge", async () => {
      faceMergeSource = null; await loadFaceGallery();
    }));
  }
  if (!data.faces.length) target.append(node("p", "No matching faces."));
  for (const face of data.faces) {
    const card = node("article");
    card.className = "face-card";
    preview(card, face.preview);
    if (!face.preview) card.append(node("p", "Preview unavailable."));
    const person = face.person_name || (face.person_id ? `Unnamed person ${face.person_id.slice(0, 8)}` : "Unassigned");
    card.append(node("strong", person),
      node("p", faceGroup ? `${face.status} · ${face.name}` : `${face.group_count || 1} face(s)`));
    if (!faceGroup && face.person_id) {
      if (faceMergeSource && faceMergeSource !== face.person_id) {
        card.append(button("Merge into this person", async () => {
          if (!window.confirm("Merge both people across the entire archive, including hidden and trashed photos?")) return;
          const result = await api("face-merge", {source_id: faceMergeSource, target_id: face.person_id, include_nsfw: includeNsfw()});
          if (!result.found) message("A person is no longer available.");
          faceMergeSource = null;
          await loadFaceGallery();
        }));
      } else if (!faceMergeSource) {
        card.append(button("View faces", async () => {
          faceGroup = face.person_id; faceOffset = 0; await loadFaceGallery();
        }));
        card.append(button("Merge into another person", async () => {
          faceMergeSource = face.person_id; faceOffset = 0; await loadFaceGallery();
        }));
        card.append(button("Name or rename person", async () => {
          const name = window.prompt("Name this person across all their faces:", face.person_name || "");
          if (name === null) return;
          if (!name.trim() || name.trim().length > 64) { message("Enter a name of 1–64 characters."); return; }
          if (!window.confirm("Name this person across the entire archive, including hidden and trashed items?")) return;
          const result = await api("face-rename", {person_id: face.person_id, person_name: name, include_nsfw: includeNsfw()});
          if (result.conflict) { message("That name already exists. Use Merge into another person instead."); return; }
          if (!result.found) message("Person is no longer available.");
          await loadFaceGallery();
        }));
      }
      target.append(card);
      continue;
    }
    card.append(button("View photo", () => openItem(face.item_id)));
    card.append(button("Assign person", async () => {
      const name = window.prompt("Assign this face to:", face.person_name || face.suggested || "");
      if (name === null) return;
      if (!name.trim() || name.trim().length > 64) { message("Enter a name of 1–64 characters."); return; }
      const result = await api("face-assign", {face_id: face.face_id, person_name: name, include_nsfw: includeNsfw()});
      if (!result.found) message("Face is no longer available.");
      faceGroup = null;
      faceOffset = 0;
      await loadFaceGallery();
    }));
    if (face.person_id) card.append(button("Rename person", async () => {
      const name = window.prompt("Rename this person across all their faces:", face.person_name || "");
      if (name === null) return;
      if (!name.trim() || name.trim().length > 64) { message("Enter a name of 1–64 characters."); return; }
      if (!window.confirm("Rename this person across the entire archive, including hidden and trashed items?")) return;
      const result = await api("face-rename", {person_id: face.person_id, person_name: name, include_nsfw: includeNsfw()});
      if (result.conflict) { message("A person with that name already exists. People were not merged."); return; }
      if (!result.found) message("Person is no longer available.");
      await loadFaceGallery();
    }));
    card.append(button("Remove face", async () => {
      if (!window.confirm("Permanently remove this face record? This cannot be undone. The photo remains, and reanalysis may detect the face again.")) return;
      const result = await api("face-remove", {face_id: face.face_id, include_nsfw: includeNsfw()});
      if (!result.found) message("Face is no longer available.");
      await loadFaceGallery();
    }));
    target.append(card);
  }
  $("face-previous").hidden = faceOffset === 0;
  $("face-next").hidden = !data.more;
}
$("face-filter").addEventListener("submit", (event) => {
  event.preventDefault();
  faceOffset = 0;
  run(loadFaceGallery);
});
$("face-previous").addEventListener("click", () => run(async () => { faceOffset = Math.max(0, faceOffset - 20); await loadFaceGallery(); }));
$("face-next").addEventListener("click", () => run(async () => { faceOffset += 20; await loadFaceGallery(); }));

function duration(seconds) {
  if (seconds == null) return "Unavailable";
  seconds = Math.max(0, Math.round(seconds));
  const parts = [];
  for (const [unit, scale] of [["d", 86400], ["h", 3600], ["m", 60], ["s", 1]]) {
    const value = Math.floor(seconds / scale);
    if (value) parts.push(`${value}${unit}`);
    seconds %= scale;
  }
  return parts.join(" ") || "0s";
}
function timing(data, key, reason) {
  return key in data && data[key] == null ? reason : duration(data[key]);
}
function remoteTiming(data) {
  return data.average_seconds == null && data.untimed_files > 0
    ? "No timing reported; update the worker"
    : timing(data, "average_seconds", "No timed completions this uptime");
}
function diskSize(bytes) {
  if (bytes == null) return "Calculating or unavailable";
  const units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];
  let unit = 0;
  while (bytes >= 1024 && unit < units.length - 1) { bytes /= 1024; unit++; }
  return `${bytes.toFixed(1)} ${units[unit]}`;
}

function status() {
  if (!statusRequest) {
    const request = updateStatus().finally(() => { if (statusRequest === request) statusRequest = null; });
    statusRequest = request;
  }
  return statusRequest;
}
async function updateStatus() {
  const revision = sessionRevision;
  const data = await api("status");
  if (revision !== sessionRevision) return;
  $("archive-stats").textContent = `Archived files (including Trash): ${data.archived_files ?? "Unavailable"}; Canalave disk usage: ${diskSize(data.disk_usage_bytes)}.`;
  $("analysis-eta").textContent = `Analysis queue ETA: ${timing(data, "analysis_eta_seconds", data.analysis_eta_reason || "Unavailable")} (current queue only; excludes future imports).`;
  const jobs = Object.entries(data.jobs || {}).map(([key, count]) => `${key}: ${count}`).join(", ") || "none";
  const submissions = Object.entries(data.submission_jobs || {}).map(([key, count]) => `${key}: ${count}`).join(", ") || "none";
  const recent = (data.recent_jobs || []).map((job) => `${job.id} ${job.name}: ${job.status} (${job.processed} entries)${job.error ? `: ${job.error}` : ""}`);
  const recentSubmissions = (data.recent_submissions || []).map((job) => `${job.id} ${job.name}: ${job.status}${job.error ? `: ${job.error}` : ""}`);
  const remote = data.remote_worker_statistics;
  const remoteStats = remote ? [
    `Remote analyses this uptime: ${remote.files_processed}; average time: ${remoteTiming(remote)}`,
    ...remote.workers.map((worker) => `Worker ${worker.id.slice(0, 8)}: ${worker.files_processed} files; average time: ${remoteTiming(worker)}`)
  ] : [];
  $("status").textContent = [
    `State: ${data.state}`,
    `Connected desktop workers: ${data.connected_workers ?? 0}`,
    `Inbox jobs: ${jobs}`,
    `Submission jobs: ${submissions}`,
    `Duplicate files discarded: ${data.duplicate_files ?? "Unavailable"} (metadata retained)`,
    `Files queued for analysis: ${data.queued_files ?? "Unavailable"}`,
    `Files analyzed or skipped: ${data.processed_files ?? "Unavailable"}`,
    `Active ingest time since startup: ${duration(data.active_seconds)}`,
    `Average analysis time: ${timing(data, "average_analysis_seconds", "No timed analysis samples")}`,
    `Average local processing time this uptime: ${timing(data, "average_ingest_uptime_seconds", "No timed local completions this uptime")}`,
    ...remoteStats,
    ...(recent.length ? ["Recent inbox jobs:", ...recent] : []),
    ...(recentSubmissions.length ? ["Recent submission jobs:", ...recentSubmissions] : [])
  ].join("\n");
  const analysis = data.analysis || {};
  const done = (analysis.complete || 0) + (analysis.skipped || 0);
  const total = done + (analysis.queued || 0);
  const importing = (data.jobs?.queued || 0) + (data.jobs?.processing || 0);
  const state = data.state === "running" ? "" : ` (${data.state})`;
  const progress = $("progress");
  if (importing) {
    progress.removeAttribute("value");
    const active = (data.recent_jobs || []).find((job) => job.status === "processing");
    const source = active ? `Current source: ${active.processed} files imported` : "Sources waiting or importing";
    $("progress-label").textContent = `${source}; total unknown. Archive analysis: ${done}/${total}${state}.`;
  } else if (total) {
    progress.max = total;
    progress.value = done;
    $("progress-label").textContent = `Archive analysis: ${done}/${total} complete${state}.`;
  } else {
    progress.max = 1;
    progress.value = 0;
    $("progress-label").textContent = `No files queued (${data.state}).`;
  }
  if (!$("trash").hidden) await loadPurgeStatus();
  if (!$("ingest").hidden) await loadInboxPending();
}
async function loadInboxPending(force = false) {
  const data = await api("inbox-pending");
  const target = $("inbox-pending");
  const signature = JSON.stringify(data);
  if (!force && (signature === inboxSignature || target.contains(document.activeElement))) return;
  inboxSignature = signature;
  target.replaceChildren();
  if (!data.jobs.length) target.append(node("p", "No files awaiting approval."));
  for (const job of data.jobs) {
    const form = node("form");
    const label = node("label", `${job.name} (${diskSize(job.size_bytes)}) — Contributor `);
    const input = node("input");
    input.value = job.contributor || "Serena";
    input.maxLength = 100;
    input.required = true;
    label.append(input);
    const approve = node("button", "Approve ingest");
    form.append(label, approve);
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      run(async () => {
        approve.disabled = true;
        try {
          const result = await api("inbox-approve", {job_id: job.id, contributor: input.value});
          message(result.approved ? "Ingest approved." : "File changed or is still in use; wait for it to be rediscovered.");
          inboxSignature = null;
          await loadInboxPending(true);
          await status();
        } finally { approve.disabled = false; }
      });
    });
    target.append(form);
  }
  if (data.more) target.append(node("p", "More files are awaiting approval."));
}
$("refresh-status").addEventListener("click", () => run(status));
document.querySelectorAll("[data-ingest]").forEach((entry) => {
  entry.addEventListener("click", () => run(async () => {
    await api("ingest", {state: entry.dataset.ingest});
    await status();
  }));
});
$("retry-form").addEventListener("submit", (event) => {
  event.preventDefault();
  run(async () => {
    const result = await api("retry", {job_id: $("job-id").value});
    message(result.found ? (result.approval_required ? "Job awaits approval." : "Job queued.") : "Failed job not found.");
    await status();
  });
});

$("sidebar-toggle").addEventListener("click", () => {
  const sidebar = $("sidebar");
  sidebar.hidden = !sidebar.hidden;
  $("sidebar-toggle").setAttribute("aria-expanded", String(!sidebar.hidden));
});
const sidebarSections = document.querySelectorAll(".sidebar-sections > details");
sidebarSections.forEach(section => section.addEventListener("toggle", () => {
  if (section.open) sidebarSections.forEach(other => { if (other !== section) other.open = false; });
}));
$("search-toggle").addEventListener("click", () => {
  $("search-form").hidden = !$("search-form").hidden;
  if (!$("search-form").hidden) $("query").focus();
});
$("filter-toggle").addEventListener("click", () => $("filters-dialog").showModal());
$("settings-nsfw").addEventListener("change", () => {
  if ($("settings-nsfw").checked !== $("nsfw").checked) $("nsfw").click();
});
$("filters-cancel").addEventListener("click", () => $("filters-dialog").close());
$("filters-clear").addEventListener("click", () => {
  for (const id of ["date-from", "date-to", "include-tags", "exclude-tags", "filter-contributors"]) $(id).value = "";
  $("suggested-only").checked = false;
  contributorSelection = [];
  contributorSelections[libraryKind] = contributorSelection;
  $("filters-dialog").close();
  offset = 0;
  run(browse);
});
$("filters-form").addEventListener("submit", (event) => {
  event.preventDefault();
  $("filters-dialog").close();
  offset = 0;
  run(browse);
});

document.querySelectorAll("[data-side]").forEach((entry) => {
  entry.addEventListener("click", () => run(async () => {
    const side = entry.dataset.side;
    pushView({side});
    await navigateSide(side);
  }));
});

async function navigateSide(side) {
    selectSidebar(side);
    $("sidebar").hidden = true;
    $("sidebar-toggle").setAttribute("aria-expanded", "false");
    const wanted = side.startsWith("text-") ? "text" : "media";
    if (side.startsWith("photos-") || side.startsWith("text-") || ["archive", "collections", "contributors", "tags", "face-gallery"].includes(side)) {
      if (libraryKind !== wanted) await setLibraryKind(wanted, false);
    }
    if (side === "photos-browse" || side === "text-browse" || side === "archive") {
      if (side === "archive" && !lastCollections.length) {
        lastCollections = (await api("collections", {include_nsfw: includeNsfw(), nsfw_only: false, item_kind: "media"})).collections;
        const archive = lastCollections.find(collection => collection.system_role === "archive");
        if (archive && !$("collection-filter").querySelector(`option[value="${archive.id}"]`))
          $("collection-filter").append(new Option(archive.name, archive.id));
      }
      $("collection-filter").value = side === "archive"
        ? lastCollections.find(collection => collection.system_role === "archive")?.id || "" : "";
      if (side === "archive" && !$("collection-filter").value) throw new Error("Archive is unavailable.");
      activeTag = "";
      excludedItem = null;
      offset = 0;
      panel("browse");
      await browse();
      if (side === "archive") $("page-title").textContent = "Archive";
    } else if (side === "photos-trash" || side === "text-trash") {
      trashOffset = 0;
      panel("trash");
      await loadTrash();
    } else if (side === "collections") {
      panel("collection-page");
      await loadCollections();
    } else if (side === "contributors") {
      panel("contributor-page");
      await loadContributors();
    } else if (side === "settings") {
      panel("settings-page");
    } else if (side === "tags") {
      panel("tag-page");
      await loadTags();
    } else if (side === "deletion-review") {
      deletionOffset = 0;
      panel("deletion-review");
      await loadDeletionReview();
    } else {
      panel(side);
      if (side === "ingest") await status();
      if (side === "pending-review") await loadPending();
      if (side === "face-gallery") await loadFaceGallery();
      if (side === "reviews") await loadReview();
      if (side === "faces") await loadFace();
    }
}

async function loadCollections() {
  const nsfw = includeNsfw();
  const result = await api("collections", {include_nsfw: nsfw, nsfw_only: nsfw, item_kind: "media"});
  if (nsfw !== includeNsfw()) return;
  lastCollections = result.collections;
  const selection = $("collection-filter").value;
  $("collection-filter").replaceChildren(new Option("All collections", ""));
  for (const collection of result.collections) {
    if (!nsfw || collection.item_count > 0)
      $("collection-filter").append(new Option(collection.name, collection.id));
  }
  $("collection-filter").value = selection;
  const list = $("collection-list");
  list.replaceChildren();
  for (const collection of result.collections) {
    if (nsfw && !collection.item_count) continue;
    const row = node("div");
    row.className = "collection-row";
    row.append(button(`${collection.name} (${collection.item_count})`, async () => {
      pushView({panel: "browse", kind: "media", collection: collection.id});
      if (libraryKind !== "media") await setLibraryKind("media", false);
      $("collection-filter").value = collection.id;
      offset = 0;
      panel("browse");
      await browse();
      $("page-title").textContent = collection.name;
    }));
    if (!collection.system_role) row.append(button("Dissolve", async () => {
      if (!window.confirm("Dissolve this collection? Its items will remain.")) return;
      const dissolved = await api("collection-dissolve", {collection_id: collection.id, confirmed: true, item_kind: "media"});
      if (!dissolved.found) throw new Error("Collection could not be dissolved.");
      await loadCollections();
    }));
    list.append(row);
  }
}
$("new-collection").addEventListener("submit", (event) => {
  event.preventDefault();
  run(async () => {
    await api("collection-create", {name: $("new-collection-name").value, item_kind: "media"});
    $("new-collection-name").value = "";
    await loadCollections();
  });
});
async function loadContributors() {
  const nsfw = includeNsfw();
  const result = await api("contributors", {include_nsfw: nsfw, nsfw_only: nsfw});
  if (nsfw !== includeNsfw()) return;
  const list = $("contributor-list");
  list.replaceChildren();
  for (const name of result.contributors) list.append(button(name, async () => {
    pushView({panel: "browse", kind: "media", contributors: [name]});
    contributorSelection = [name];
    contributorSelections.media = contributorSelection;
    $("filter-contributors").value = "";
    offset = 0;
    panel("browse");
    await browse();
    $("page-title").textContent = name;
  }));
}

async function loadDeletionReview() {
  const result = await api("deletion-list", {offset: deletionOffset, include_nsfw: includeNsfw()});
  if ($("deletion-review").hidden) return;
  if (!result.items.length && deletionOffset) {
    deletionOffset = Math.max(0, deletionOffset - 30);
    return loadDeletionReview();
  }
  $("deletion-progress").textContent = `Media checks remaining: ${result.queued} (${result.retrying} retrying).`;
  const target = $("deletion-items");
  target.replaceChildren();
  if (!result.items.length) target.append(node("p", "No suggested deletions."));
  for (const item of result.items) {
    const card = node("article");
    card.className = "deletion-card";
    const image = node("img");
    image.alt = item.name;
    image.loading = "lazy";
    image.src = mediaUrl(item.id, true);
    card.append(image, node("strong", item.name), node("p", item.reason));
    for (const decision of ["keep", "archive", "delete"]) {
      card.append(button(decision[0].toUpperCase() + decision.slice(1), async () => {
        const response = await api("deletion-decide", {item_id: item.id, decision, include_nsfw: includeNsfw()});
        if (!response.found) throw new Error(response.blocked_by_series
          ? "Remove this item from its series first." : response.blocked_by_collection
          ? "Remove this item from its collections first." : "This suggestion is no longer available.");
        await loadDeletionReview();
      }));
    }
    target.append(card);
  }
  $("deletion-previous").hidden = deletionOffset === 0;
  $("deletion-next").hidden = !result.more;
}
$("deletion-previous").addEventListener("click", () => run(async () => {
  deletionOffset = Math.max(0, deletionOffset - 30);
  await loadDeletionReview();
}));
$("deletion-next").addEventListener("click", () => run(async () => {
  deletionOffset += 30;
  await loadDeletionReview();
}));

$("appearance").addEventListener("change", () => {
  const value = $("appearance").value;
  document.documentElement.dataset.appearance = value;
  window.localStorage.setItem("canalave-appearance", value);
});
$("accent-colors").addEventListener("change", () => {
  const value = $("accent-colors").value;
  document.documentElement.dataset.accent = value;
  window.localStorage.setItem("canalave-accent", value);
});
if (typeof document.documentElement !== "undefined" && window.localStorage) {
  const appearance = window.localStorage.getItem("canalave-appearance") || "system";
  $("appearance").value = appearance;
  document.documentElement.dataset.appearance = appearance;
  const accent = window.localStorage.getItem("canalave-accent") || "canalave";
  $("accent-colors").value = accent;
  document.documentElement.dataset.accent = accent;
}

"use strict";

const $ = (id) => document.getElementById(id);
let offset = 0;
let reviewSeen = [];
let faceSeen = [];
let progressTimer = null;
let lastProgress = null;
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
let inboxSignature = null;
let messageTimer = null;

function message(text) {
  clearTimeout(messageTimer);
  $("message").textContent = text;
  $("message").hidden = !text;
  if (text) messageTimer = setTimeout(() => { $("message").hidden = true; }, 7000);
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
async function run(action) {
  try { message(""); await action(); }
  catch (error) {
    if (error.status === 401) showLogin();
    message(error.message || "Request failed.");
  }
}
function showLogin() {
  clearInterval(progressTimer);
  progressTimer = null;
  lastProgress = null;
  $("app").hidden = true;
  $("logout").hidden = true;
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
  $("status").textContent = "";
  $("archive-stats").textContent = "";
  $("analysis-eta").textContent = "";
}
async function api(path, body = {}) {
  const options = {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body),
    credentials: "same-origin",
    cache: "no-store"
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
  for (const id of ["browse", "item-page", "tag-page", "reviews", "pending-review", "faces", "ingest", "trash"]) $(id).hidden = id !== name;
}
document.querySelectorAll("[data-panel]").forEach((entry) => {
  entry.addEventListener("click", () => {
    if (location.pathname.startsWith("/canalave/item/")) history.pushState({}, "", browsePath());
    panel(entry.dataset.panel);
    if (entry.dataset.panel === "ingest") run(status);
    if (entry.dataset.panel === "tag-page") run(loadTags);
    if (entry.dataset.panel === "trash") run(loadTrash);
    if (entry.dataset.panel === "pending-review") run(loadPending);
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
  $("login").hidden = true;
  $("logout").hidden = !showLogout;
  $("app").hidden = false;
  if (new URLSearchParams(location.search).get("nsfw") === "1") $("nsfw").checked = true;
  await browse();
  await openCurrentPath();
  await status();
  clearInterval(progressTimer);
  progressTimer = setInterval(() => status().catch((error) => {
    if (error.status === 401) showLogin();
  }), 15000);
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
  history.pushState({}, "", itemPath(id));
  await showItem(id);
}
async function openCurrentPath() {
  const match = location.pathname.match(/^\/canalave\/item\/([0-9a-f-]{36})$/i);
  if (match) await showItem(match[1]);
  else panel("browse");
}
window.addEventListener("popstate", () => run(async () => {
  $("nsfw").checked = new URLSearchParams(location.search).get("nsfw") === "1";
  await browse();
  await openCurrentPath();
}));
$("back-to-browse").addEventListener("click", () => run(async () => {
  history.pushState({}, "", browsePath());
  panel("browse");
  await browse();
}));
$("nsfw").addEventListener("change", () => run(async () => {
  const tagsOpen = !$("tag-page").hidden;
  const pendingOpen = !$("pending-review").hidden;
  offset = 0;
  tagOffset = 0;
  pendingOffset = 0;
  pendingSelected.clear();
  pendingRequest++;
  $("pending-images").replaceChildren();
  pendingCount();
  reviewSeen = [];
  faceSeen = [];
  $("detail").replaceChildren();
  $("review").replaceChildren();
  $("face").replaceChildren();
  await browse();
  history.pushState({}, "", browsePath());
  panel(tagsOpen ? "tag-page" : pendingOpen ? "pending-review" : "browse");
  if (tagsOpen) await loadTags();
  if (pendingOpen) await loadPending();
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
  const data = await api("pending-images", {offset: pendingOffset, include_nsfw: includeNsfw(), nsfw_only: includeNsfw()});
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
    item_ids: [...pendingSelected], include_nsfw: includeNsfw(), nsfw_only: includeNsfw()
  });
  await loadPending();
  await status();
  message(`Moved ${result.moved} to Trash; ${result.skipped} no longer eligible or currently busy.`);
}));
$("pending-previous").addEventListener("click", () => run(async () => { pendingOffset = Math.max(0, pendingOffset - 30); await loadPending(); }));
$("pending-next").addEventListener("click", () => run(async () => { pendingOffset += 30; await loadPending(); }));
async function loadTags() {
  const data = await api("tags", {offset: tagOffset, include_nsfw: includeNsfw(), nsfw_only: includeNsfw(), sort: $("tag-order").value});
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
  $("browse-count").textContent = `${browseSelected.size} image${browseSelected.size === 1 ? "" : "s"} selected on this page.`;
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
  if (!preserveSelection) browseSelected.clear();
  $("results").replaceChildren(node("p", "Loading images."));
  browseCount();
  const [collections, contributors] = await Promise.all([
    api("collections", {include_nsfw: includeNsfw(), nsfw_only: includeNsfw()}),
    api("contributors", {include_nsfw: includeNsfw(), nsfw_only: includeNsfw()})
  ]);
  if (request !== browseRequest) return;
  const contributorOptions = $("contributors");
  contributorOptions.replaceChildren();
  for (const name of [...new Set(["Serena", ...contributors.contributors])]) {
    const label = node("label");
    const checkbox = node("input");
    checkbox.type = "checkbox";
    checkbox.checked = contributorSelection.some((selected) => selected.toLowerCase() === name.toLowerCase());
    checkbox.addEventListener("change", () => {
      contributorSelection = contributorSelection.filter((selected) => selected.toLowerCase() !== name.toLowerCase());
      if (checkbox.checked) contributorSelection.push(name);
      offset = 0;
      run(() => browse());
    });
    label.append(checkbox, document.createTextNode(` ${name}`));
    contributorOptions.append(label);
  }
  const selection = $("collection-filter").value;
  const bulkCollection = $("browse-collection").value;
  $("collection-filter").replaceChildren(new Option("All collections", ""));
  $("browse-collection").replaceChildren(new Option("Choose collection", ""));
  for (const collection of collections.collections) {
    $("collection-filter").append(new Option(`${collection.name} (${collection.item_count})`, collection.id));
    $("browse-collection").append(new Option(collection.name, collection.id));
  }
  $("collection-filter").value = selection;
  $("browse-collection").value = bulkCollection || "";
  const data = await api("browse", {query: $("query").value, offset, include_nsfw: includeNsfw(), nsfw_only: includeNsfw(), collection_id: selection || null, tag: activeTag, exclude_item: excludedItem, contributors: contributorSelection});
  if (request !== browseRequest) return;
  const lastOffset = Math.max(0, (Math.ceil(data.total / 30) - 1) * 30);
  if (offset > lastOffset) { offset = lastOffset; await browse(preserveSelection); return; }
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
  const visibleImages = new Set();
  for (const item of data.items) {
    const card = node("article");
    card.className = "item";
    const open = button("", () => openItem(item.id));
    open.setAttribute("aria-label", `${item.name}${item.analysis_status === "queued" ? " — classification pending" : ""}`);
    if (item.kind === "file" && item.archived_at && (imageType(item.name) || videoType(item.name))) {
      const image = node("img");
      image.alt = item.name;
      image.loading = "lazy";
      image.src = mediaUrl(item.id, true);
      open.append(image);
      if (item.kind === "file" && videoType(item.name)) {
        open.classList.add("video-thumbnail");
        const play = node("span", "\u25b6");
        play.className = "play-icon";
        play.setAttribute("aria-hidden", "true");
        open.setAttribute("aria-label", `Play video: ${item.name}`);
        open.append(play);
      }
    } else open.textContent = item.kind === "file" ? "Open file" : item.name;
    card.append(open);
    if (item.kind === "file" && item.archived_at && imageType(item.name)) {
      visibleImages.add(item.id);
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
  for (const id of browseSelected) if (!visibleImages.has(id)) browseSelected.delete(id);
  browseCount();
  $("previous").hidden = offset === 0;
  $("next").hidden = !data.more;
  const pages = $("page-numbers");
  pages.replaceChildren();
  const current = Math.floor(offset / 30) + 1;
  for (const page of browsePages(current, Math.ceil(data.total / 30))) {
    if (page === null) { pages.append(node("span", "\u2026")); continue; }
    const control = button(String(page), async () => { offset = (page - 1) * 30; await browse(); });
    control.setAttribute("aria-label", `Page ${page}`);
    if (page === current) {
      control.setAttribute("aria-current", "page");
      control.disabled = true;
    }
    pages.append(control);
  }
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
async function browseApply(path, payload, verb) {
  if (browseBusy || !browseSelected.size) return;
  const ids = [...browseSelected];
  const request = browseRequest;
  const includeNsfwValue = includeNsfw();
  let confirmed = 0;
  let error = null;
  browseBusy = true;
  browseCount();
  try {
    for (const item_id of ids) {
      if (request !== browseRequest) break;
      try {
        const result = await api(path, {item_id, include_nsfw: includeNsfwValue, ...payload});
        if (result.found) {
          confirmed++;
          if (path === "item-trash") browseSelected.delete(item_id);
        }
      } catch (failure) {
        error = failure;
        if (failure.status === 401) showLogin();
        break;
      }
    }
    if (request === browseRequest) {
      try { await browse(true); }
      catch (failure) { error = failure; if (failure.status === 401) showLogin(); }
    }
    const remaining = ids.length - confirmed;
    message(`${verb} ${confirmed} image${confirmed === 1 ? "" : "s"}.${remaining ? ` ${remaining} not confirmed; check before retrying.` : ""}${error ? ` ${error.message}` : ""}`);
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
  if (collection) run(() => browseApply("collection-change", {collection_id: collection, add: true}, "Added"));
});
$("browse-trash-selected").addEventListener("click", () => {
  if (!browseSelected.size || !window.confirm(`Move ${browseSelected.size} selected images to Trash?`)) return;
  run(() => browseApply("item-trash", {}, "Moved to Trash:"));
});
function browsePages(current, last) {
  if (last < 1) return [];
  const numbers = new Set([1, last]);
  for (let page = Math.max(1, current - 2); page <= Math.min(last, current + 2); page++) numbers.add(page);
  const result = [];
  for (const page of [...numbers].sort((a, b) => a - b)) {
    const previous = result[result.length - 1];
    if (previous !== undefined && page - previous > 1) {
      if (page - previous === 2) result.push(previous + 1);
      else result.push(null);
    }
    result.push(page);
  }
  return result;
}
$("collection-filter").addEventListener("change", () => run(async () => { offset = 0; await browse(); }));
$("collection-create").addEventListener("submit", (event) => {
  event.preventDefault();
  run(async () => {
    await api("collection-create", {name: $("collection-name").value});
    $("collection-name").value = "";
    await browse();
  });
});
$("contributors-all").addEventListener("click", () => {
  contributorSelection = [];
  offset = 0;
  run(() => browse());
});
$("previous").addEventListener("click", () => run(async () => { offset = Math.max(0, offset - 30); await browse(); }));
$("next").addEventListener("click", () => run(async () => { offset += 30; await browse(); }));
async function showItem(id) {
  panel("item-page");
  const item = await api("item", {item_id: id, include_nsfw: includeNsfw(), nsfw_only: includeNsfw()});
  const target = $("detail");
  const tagsOpen = target.dataset.itemId === id ? target.querySelector(".tag-section")?.open : true;
  target.replaceChildren();
  target.dataset.itemId = id;
  if (!item.found) { target.append(node("p", "Item not found.")); return; }
  const identity = node("details");
  identity.append(node("summary", "Metadata"), node("p", item.name), node("code", item.id));
  if (item.date) identity.append(node("p", `Date: ${item.date}`));
  if (item.contributors?.length) identity.append(node("p", `From: ${item.contributors.join(", ")}`));
  target.append(identity);
  if (item.kind === "file") {
    target.append(button("Move to trash", async () => {
      const result = await api("item-trash", {item_id: id, include_nsfw: includeNsfw()});
      if (!result.found) throw new Error("Item could not be moved to Trash.");
      target.replaceChildren();
      history.pushState({}, "", browsePath());
      panel("browse");
      await browse();
    }));
  }
  if (item.content) target.append(node("pre", item.content));
  if (item.content_truncated) target.append(node("p", "Text preview truncated."));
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
      await api("classify", {item_id: id, nsfw: false, include_nsfw: true});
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
    const remove = button("×", async () => {
      await api("tag-remove", {item_id: id, tag_name: tag, include_nsfw: includeNsfw()});
      await showItem(id);
    });
    remove.setAttribute("aria-label", `Remove ${tag}`);
    bubble.append(remove);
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
      await api("tag", {item_id: id, tag_name: input.value, include_nsfw: includeNsfw()});
      await showItem(id);
      await browse();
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
        await api("tag", {item_id: id, tag_name: tag, include_nsfw: includeNsfw()});
        await showItem(id);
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
  const collections = await api("collections", {item_id: id, include_nsfw: includeNsfw(), nsfw_only: includeNsfw()});
  if (collections.collections.length) {
    const list = node("div");
    list.append(node("p", "Collections"));
    for (const collection of collections.collections) {
      list.append(button(`${collection.contains_item ? "Remove from" : "Add to"} ${collection.name}`, async () => {
        await api("collection-change", {collection_id: collection.id, item_id: id, add: !collection.contains_item, include_nsfw: includeNsfw()});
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
  if (item.kind === "file" && item.archived) {
    const type = imageType(item.name) ? "img"
      : videoType(item.name) ? "video" : null;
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
      media.src = mediaUrl(item.id, type === "img", type === "video");
      if (type === "img") {
        const frame = node("div");
        frame.className = "face-image";
        frame.append(media);
        target.append(frame);
        const similarResults = node("div");
        similarResults.className = "similar-results";
        similarResults.append(node("p", "Loading possible matches…"));
        target.append(similarResults);
        api("similar", {item_id: item.id, include_nsfw: includeNsfw()}).then((similar) => {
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
              const added = await api("face-add", {item_id: id, box: selection, include_nsfw: includeNsfw()});
              if (!added.found) throw new Error("Face could not be added.");
              if (name.trim()) await api("face-assign", {face_id: added.face_id, name, include_nsfw: includeNsfw()});
              message(name.trim() ? "Face added." : "Face added to review.");
            });
          };
        }));
      } else target.append(media);
    }
    const link = node("a", "Open or download original");
    link.href = mediaUrl(item.id);
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    const download = node("p");
    download.append(link);
    target.append(download);
  }
  target.scrollIntoView({behavior: "smooth", block: "start"});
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
    }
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
    await api("item-trash", {item_id: item.item_id, include_nsfw: includeNsfw()});
    reviewSeen.push(item.item_id);
    await loadReview();
    await browse();
  }));
  return true;
}

async function loadTrash() {
  const request = ++trashRequest;
  const data = await api("trash", {include_nsfw: includeNsfw(), query: $("trash-query").value, offset: trashOffset});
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
  const scope = includeNsfw() ? "all items" : "all non-NSFW items";
  if (!window.confirm(`Permanently delete ${scope} in Trash and their stored files, including any not listed? This cannot be undone. Original Takeout archives remain untouched.`)) return;
  $("empty-trash").disabled = true;
  try {
    const result = await api("trash-queue-purge", {confirmed: true, include_nsfw: includeNsfw()});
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
    await api("face-assign", {face_id: face.face_id, name, include_nsfw: includeNsfw()});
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
function diskSize(bytes) {
  if (bytes == null) return "Calculating or unavailable";
  const units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];
  let unit = 0;
  while (bytes >= 1024 && unit < units.length - 1) { bytes /= 1024; unit++; }
  return `${bytes.toFixed(1)} ${units[unit]}`;
}

async function status() {
  const data = await api("status");
  $("archive-stats").textContent = `Archived files (including Trash): ${data.archived_files ?? "Unavailable"}; Canalave disk usage: ${diskSize(data.disk_usage_bytes)}.`;
  $("analysis-eta").textContent = `Analysis queue ETA: ${duration(data.analysis_eta_seconds)} (current queue only; excludes future imports).`;
  const jobs = Object.entries(data.jobs || {}).map(([key, count]) => `${key}: ${count}`).join(", ") || "none";
  const submissions = Object.entries(data.submission_jobs || {}).map(([key, count]) => `${key}: ${count}`).join(", ") || "none";
  const recent = (data.recent_jobs || []).map((job) => `${job.id} ${job.name}: ${job.status} (${job.processed} entries)${job.error ? `: ${job.error}` : ""}`);
  const recentSubmissions = (data.recent_submissions || []).map((job) => `${job.id} ${job.name}: ${job.status}${job.error ? `: ${job.error}` : ""}`);
  const remote = data.remote_worker_statistics;
  const remoteStats = remote ? [
    `Remote analyses this uptime: ${remote.files_processed}; average time: ${duration(remote.average_seconds)}`,
    ...remote.workers.map((worker) => `Worker ${worker.id.slice(0, 8)}: ${worker.files_processed} files; average time: ${duration(worker.average_seconds)}`)
  ] : [];
  $("status").textContent = [
    `State: ${data.state}`,
    `Connected desktop workers: ${data.connected_workers ?? 0}`,
    `Inbox jobs: ${jobs}`,
    `Submission jobs: ${submissions}`,
    `Files queued for analysis: ${data.queued_files ?? "Unavailable"}`,
    `Files analyzed or skipped: ${data.processed_files ?? "Unavailable"}`,
    `Active ingest time since startup: ${duration(data.active_seconds)}`,
    `Average analysis time: ${duration(data.average_analysis_seconds)}`,
    `Active ingest time per completed analysis this uptime: ${duration(data.average_ingest_uptime_seconds)}`,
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
  const current = `${data.files_processed}:${done}:${total}`;
  if (lastProgress !== null && current !== lastProgress && !$("browse").hidden && !browseSelected.size && !browseBusy) await browse(true);
  lastProgress = current;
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
    input.value = "Serena";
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

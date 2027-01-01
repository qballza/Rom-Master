const $ = (id) => document.getElementById(id);
const VIEWS = ["browse", "library", "sources"];
let page = 1;
let requestId = 0;
let pollTimer;
let searchTimer;
let noticeTimer;
let startingJob = false;
let editingSourceExists = false;
let savingSource = false;
let libraryRootEdited = false;
let loadFailed = false;
let sourceId = sessionStorage.getItem("catalog-source") || "romspedia";
let consoleSlug = "";
let pendingSourceId;
let pendingDownload;
let previousJobStatus;
let dismissedJob = "";
let latest;
let drawerItem;
const rendered = {};
const cards = new Map();
$("download-confirmed").checked = sessionStorage.getItem("download-confirmed") === "1";
$("sort").value = localStorage.getItem("catalog-sort") || "title";

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  Object.assign(node, props);
  node.append(...children.filter(Boolean));
  return node;
}

function external(href, text, className = "") {
  return el("a", {href, textContent: text, className, target: "_blank", rel: "noopener noreferrer"});
}

// Rebuilding unchanged controls during polling would close menus and drop focus.
function changed(key, value) {
  const signature = JSON.stringify(value);
  if (rendered[key] === signature) return false;
  rendered[key] = signature;
  return true;
}

function showError(error) {
  $("error-text").textContent = error.message;
  $("error").hidden = false;
  $("drawer-error").textContent = error.message;
  $("drawer-error").hidden = !$("drawer").open;
}

function notify(message) {
  clearTimeout(noticeTimer);
  $("notice").textContent = message;
  $("notice").hidden = false;
  noticeTimer = setTimeout(() => { $("notice").hidden = true; }, 5000);
}

async function api(url, options) {
  const response = await fetch(url, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}

function post(url, body) {
  return api(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
}

function formatBytes(bytes) {
  const units = ["B", "KiB", "MiB", "GiB"];
  let unit = 0;
  while (bytes >= 1024 && unit < units.length - 1) {
    bytes /= 1024;
    unit++;
  }
  return `${unit ? bytes.toFixed(2) : bytes} ${units[unit]}`;
}

function romSize(item) {
  if (item.local_files.length) return `${formatBytes(item.local_files[0].size)} (local)`;
  if (item.download?.bytes_received > 0 && ["completed", "skipped"].includes(item.download.status)) {
    return `${formatBytes(item.download.bytes_received)} (downloaded)`;
  }
  const listed = item.metadata?.file_size;
  if (!listed) return "Size unknown";
  const bytes = /^(\d+) bytes$/.exec(listed);
  return `${bytes ? formatBytes(Number(bytes[1])) : listed} (listed)`;
}

function consoleName(slug) {
  return latest?.consoles.find((entry) => entry.slug === slug)?.name || slug;
}

function isActive() {
  return ["running", "stopping"].includes(latest?.crawl.status);
}

function isBusy() {
  return isActive() || startingJob;
}

function isDownloading(item) {
  const job = latest.crawl;
  return isActive() && job.kind === "download" && job.current_title === item.title &&
    job.source_id === item.catalog_source.id;
}

async function startJob(endpoint, body) {
  startingJob = true;
  dismissedJob = "";
  render();
  try {
    const job = await post(endpoint, body);
    if (job.kind === "source-register") pendingSourceId = job.source_id;
    if (job.kind === "metadata-apply") $("frontend-stopped").checked = false;
    previousJobStatus = "running";
    return true;
  } catch (error) {
    showError(error);
    return false;
  } finally {
    startingJob = false;
    await load();
  }
}

async function startDownloads(urls, downloadSource = sourceId) {
  const folder = $("library-folder").value;
  if (!$("download-confirmed").checked) {
    pendingDownload = {urls, downloadSource};
    $("confirm-summary").textContent =
      `${urls ? urls.length : latest.selected_total} game(s) will be saved to ${folder} (change this under Library).`;
    $("confirm-check").checked = false;
    $("confirm-dialog").showModal();
    return;
  }
  if (await startJob("/api/downloads", {
    folder, confirmed: true, source: downloadSource, ...(urls ? {urls} : {selected: true}),
  })) notify("Download started. You can keep browsing.");
}

// Runs a small write, then refreshes; failures are shown and the controls are redrawn.
async function mutate(control, action) {
  control.disabled = true;
  $("drawer-error").hidden = true;
  try {
    await action();
  } catch (error) {
    showError(error);
    cards.clear();
    delete rendered.drawer;
  }
  await load();
  if ($("drawer").open && !latest.items.some((item) => item.url === drawerItem.url)) $("drawer").close();
  control.disabled = false;
}

function linkFile(id, url) {
  return post("/api/library/link", {file_id: id, rom_url: url});
}

function cover(item) {
  const box = el("span", {className: "cover"});
  if (item.artwork.status === "cached") {
    box.append(el("img", {
      src: item.artwork.local_url, loading: "lazy",
      alt: `Wikimedia ${item.artwork.kind || "image"} associated with ${item.title}`,
    }));
  } else {
    let hue = 0;
    for (const char of item.console) hue = (hue * 31 + char.charCodeAt(0)) % 360;
    box.style.setProperty("--hue", hue);
    const initials = item.title.split(/\s+/).filter((word) => /^[a-z0-9]/i.test(word))
      .slice(0, 2).map((word) => word[0].toUpperCase()).join("");
    box.classList.add("placeholder");
    box.append(el("b", {textContent: initials, ariaHidden: "true"}),
      el("small", {textContent: consoleName(item.console), ariaHidden: "true"}));
  }
  return box;
}

function statusBadge(item) {
  if (isDownloading(item)) return ["busy", "Downloading"];
  if (item.downloaded) return ["ok", "In library"];
  if (item.download?.status === "failed") return ["bad", "Failed"];
  return null;
}

function downloadButton(item) {
  const button = el("button", {type: "button", className: "primary download"});
  button.textContent = isDownloading(item) ? "Downloading…" : item.downloaded ? "✓ In library" :
    item.download?.status === "failed" ? "Retry download" : "Download";
  button.disabled = item.downloaded || isBusy();
  button.title = item.downloaded ? "Already present in your library." :
    isBusy() ? "Another job is running; try again when it finishes." : `Download from ${item.catalog_source.name}`;
  button.setAttribute("aria-label", `${button.textContent} ${item.title} from ${item.catalog_source.name}`);
  button.dataset.key = "download";
  button.addEventListener("click", () => startDownloads([item.url], item.catalog_source.id));
  return button;
}

function selectBox(item) {
  const checkbox = el("input", {type: "checkbox", checked: item.selected});
  checkbox.dataset.key = "select";
  checkbox.setAttribute("aria-label", `Select ${item.title}`);
  checkbox.addEventListener("change", () => mutate(checkbox,
    () => post("/api/selection", {url: item.url, selected: checkbox.checked})));
  return checkbox;
}

function gameCard(item) {
  const art = el("button", {type: "button", className: "art"}, cover(item));
  art.setAttribute("aria-label", `Details for ${item.title}`);
  art.dataset.key = "art";
  const title = el("button", {type: "button", className: "title", textContent: item.title, title: item.title});
  title.dataset.key = "title";
  for (const control of [art, title]) control.addEventListener("click", () => openDrawer(item));
  const badge = statusBadge(item);
  const card = el("li", {className: "game"}, art,
    el("label", {className: "pick"}, selectBox(item)),
    badge && el("span", {className: `badge ${badge[0]}`, textContent: badge[1]}),
    el("div", {className: "info"}, title,
      el("span", {className: "muted small", textContent: `${consoleName(item.console)} · ${romSize(item)}`}),
      el("span", {className: "tag", textContent: item.catalog_source.name})),
    downloadButton(item));
  card.classList.toggle("selected", item.selected);
  return card;
}

function renderGames() {
  const list = $("rows");
  let refocus;
  const nodes = latest.items.map((item) => {
    const signature = JSON.stringify([item, consoleName(item.console), isBusy(), isDownloading(item)]);
    let entry = cards.get(item.url);
    if (entry?.signature !== signature) {
      const focused = entry?.node.contains(document.activeElement) ? document.activeElement.dataset.key : null;
      const node = gameCard(item);
      if (focused) refocus = node.querySelector(`[data-key="${focused}"]`);
      entry?.node.replaceWith(node);
      entry = {signature, node};
      cards.set(item.url, entry);
    }
    return entry.node;
  });
  nodes.forEach((node, index) => {
    if (list.children[index] !== node) list.insertBefore(node, list.children[index] || null);
  });
  while (list.children.length > nodes.length) list.lastElementChild.remove();
  refocus?.focus();
}

function openDrawer(item) {
  drawerItem = item;
  delete rendered.drawer;
  $("drawer-error").hidden = true;
  renderDrawer();
  $("drawer").showModal();
  $("drawer").scrollTop = 0;
}

function section(title, ...children) {
  return el("section", {}, el("h3", {textContent: title}), ...children);
}

function renderDrawer() {
  const item = drawerItem;
  if (!item || !changed("drawer", [item, isBusy(), isDownloading(item)])) return;
  const art = item.artwork;
  const meta = item.metadata || {};
  const native = item.batocera_metadata;

  const credit = el("p", {className: "muted small"});
  if (art.status === "cached") {
    credit.append([art.artist, art.attribution].filter(Boolean).join("; "), " ",
      external(art.license_url, art.license), " · ", external(art.source_page, "Commons source"));
    credit.title = art.restrictions || "";
  } else {
    credit.textContent = `Artwork: ${art.status === "pending" ? "not fetched yet" : art.status.replaceAll("_", " ")}` +
      (art.reason ? ` — ${art.reason}` : "");
  }

  const pick = el("label", {className: "chip"}, selectBox(item), el("span", {textContent: "Selected"}));

  const facts = el("dl");
  for (const [label, value] of [
    ["Size", romSize(item)],
    ["Region", meta.region || native.region], ["Language", meta.language || native.language],
    ["Genre", meta.genre || native.genre], ["Format", meta.file_format || native.file_format],
    ["File name", meta.file_name],
    ["Rating", item.rating === null ? null : `${item.rating} / 5`],
    ["Site downloads", item.downloads === null ? null : item.downloads.toLocaleString()],
    ["Tags", item.tags.join(", ")],
  ]) facts.append(el("dt", {textContent: label}), el("dd", {textContent: value || "Unknown"}));

  const status = el("div", {className: "small muted"});
  if (item.download) {
    status.append(el("p", {
      textContent: `Last download: ${item.download.status}` + (item.download.error ? ` — ${item.download.error}` : ""),
      title: item.download.local_path || "",
    }));
  }
  if (item.accompaniment) {
    status.append(el("p", {textContent: `Batocera metadata: ${item.accompaniment.status}` +
      (item.accompaniment.warning ? ` — ${item.accompaniment.warning}` : "")}));
  }

  const marker = el("input", {type: "checkbox", checked: item.downloaded, disabled: item.local_files.length > 0});
  marker.addEventListener("change", () => mutate(marker,
    () => post("/api/downloaded", {url: item.url, downloaded: marker.checked})));
  const files = el("ul", {className: "plain"});
  for (const file of item.local_files) {
    const unlink = el("button", {type: "button", className: "ghost", textContent: "Unlink"});
    unlink.setAttribute("aria-label", `Unlink ${file.relative_path}`);
    unlink.addEventListener("click", () => mutate(unlink, () => linkFile(file.id, null)));
    files.append(el("li", {className: "file"},
      el("span", {
        textContent: `${file.relative_path} · ${formatBytes(file.size)} · origin: ${file.origin_name}` +
          (file.scan_status !== "completed" ? " (may be stale)" : ""),
        title: `${file.root}\\${file.relative_path}\nCRC32: ${file.crc32 || "Not computed"}\nSHA-1: ${file.sha1 || "Not computed"}`,
      }), unlink));
  }
  const link = el("button", {type: "button", textContent: "Link local file"});
  link.addEventListener("click", () => editLocalFile(item));
  const actions = el("div", {className: "row"}, link);
  if (item.local_files.length) {
    const retry = el("button", {type: "button", textContent: "Fetch / retry metadata", disabled: isBusy()});
    retry.addEventListener("click", () => startJob("/api/metadata", {urls: [item.url]}));
    actions.append(retry);
  }

  const links = el("div", {className: "row"},
    item.catalog_source.kind === "archive" ?
      external(meta.source || item.catalog_source.url, "View archive index ↗", "button") :
      external(item.url, "View listing ↗", "button"));
  if (item.download_url) {
    const custom = external(item.download_url, "Open download source ↗", "button");
    custom.title = `User-confirmed permission: ${item.permission_reference}`;
    links.append(custom);
  }
  if (item.catalog_source.kind === "romspedia") {
    const edit = el("button", {type: "button",
      textContent: item.download_url ? "Edit custom URL" : "Set custom URL"});
    edit.addEventListener("click", () => editSource(item));
    links.append(edit);
  }

  $("drawer-body").replaceChildren(...[
    cover(item), credit,
    el("h2", {id: "drawer-title", textContent: item.title}),
    el("p", {className: "muted", textContent: `${consoleName(item.console)} · ${item.catalog_source.name}`}),
    el("div", {className: "row"}, downloadButton(item), pick),
    status,
    native.desc && el("p", {className: "small", textContent: native.desc}),
    section("Details", facts, Object.keys(native).length > 0 &&
      el("p", {className: "muted small", textContent: "Batocera gamelist metadata available"})),
    section("Your copy",
      el("label", {className: "check"}, marker, item.local_files.length ? "Detected in your library" :
        "Mark as downloaded (not checked on disk)"),
      files, actions),
    section("Links", links),
  ].filter(Boolean));
}

function editSource(item) {
  $("source-game").textContent = item.title;
  $("source-rom-url").value = item.url;
  $("source-url").value = item.download_url || "";
  $("source-permission").value = item.permission_reference || "";
  $("source-confirmed").checked = item.rights_status === "user_confirmed";
  editingSourceExists = Boolean(item.download_url);
  $("remove-source").disabled = !editingSourceExists;
  $("source-error").hidden = true;
  $("source-dialog").showModal();
}

async function saveSource(remove = false) {
  if (savingSource) return;
  savingSource = true;
  for (const id of ["save-source", "remove-source", "cancel-source"]) $(id).disabled = true;
  try {
    await post("/api/source", {
      url: $("source-rom-url").value, remove,
      download_url: $("source-url").value,
      permission_reference: $("source-permission").value,
      confirmed: $("source-confirmed").checked,
    });
    $("source-dialog").close();
    await load();
  } catch (error) {
    $("source-error").textContent = error.message;
    $("source-error").hidden = false;
  } finally {
    savingSource = false;
    $("save-source").disabled = false;
    $("remove-source").disabled = !editingSourceExists;
    $("cancel-source").disabled = false;
  }
}

async function loadLocalFiles() {
  try {
    const params = new URLSearchParams({console: $("file-console").value, q: $("file-search").value});
    const data = await api(`/api/library?${params}`);
    $("file-choice").replaceChildren(new Option("Choose a file", ""));
    for (const file of data.files) {
      $("file-choice").add(new Option(`${file.relative_path} (${file.match_status}; origin: ${file.origin_name})`, String(file.id)));
    }
    $("file-results").textContent = `${data.total} matching files; showing up to 200.`;
    $("file-error").hidden = true;
  } catch (error) {
    $("file-error").textContent = error.message;
    $("file-error").hidden = false;
  }
}

function editLocalFile(item) {
  $("file-game").textContent = item.title;
  $("file-rom-url").value = item.url;
  $("file-console").value = item.console;
  $("file-search").value = "";
  $("file-choice").replaceChildren(new Option("Choose a file", ""));
  $("file-error").hidden = true;
  $("file-dialog").showModal();
  loadLocalFiles();
}

function chooseSource(id) {
  sourceId = id;
  sessionStorage.setItem("catalog-source", id);
  consoleSlug = "";
  page = 1;
  load();
}

function chooseConsole(slug) {
  consoleSlug = slug;
  page = 1;
  load();
}

function renderFilters() {
  const data = latest;
  if (changed("sources", data.sources.map((source) => [source.id, source.name, source.cataloged, source.category]))) {
    $("catalog-source").replaceChildren(new Option("All catalog sources", "all"), ...data.sources.map((source) =>
      new Option(`${source.name} (${source.category === "system" ? "BIOS/system" : source.cataloged.toLocaleString()})`,
        source.id)));
  }
  $("catalog-source").value = sourceId;
  if (changed("consoles", [sourceId, data.catalog_total,
    data.consoles.map((entry) => [entry.slug, entry.name, entry.cataloged])])) {
    // Empty consoles can only be fetched from a single source, so list them last there and hide them in "all".
    const consoles = data.consoles.filter((entry) => entry.cataloged || sourceId !== "all")
      .sort((a, b) => !a.cataloged - !b.cataloged);
    const entries = [{slug: "", name: "All consoles", cataloged: data.catalog_total}, ...consoles];
    $("console").replaceChildren(...entries.map((entry) => new Option(
      entry.slug ? `${entry.name} (${entry.cataloged.toLocaleString()})` : entry.name, entry.slug)));
    $("console-list").replaceChildren(...entries.map((entry) => {
      const button = el("button", {type: "button", className: entry.cataloged ? "" : "unfetched"},
        el("span", {textContent: entry.name}), el("small", {textContent: entry.cataloged.toLocaleString()}));
      button.dataset.slug = entry.slug;
      button.addEventListener("click", () => chooseConsole(entry.slug));
      return el("li", {}, button);
    }));
    filterConsoles();
  }
  $("console").value = consoleSlug;
  for (const button of $("console-list").querySelectorAll("button")) {
    button.setAttribute("aria-current", String(button.dataset.slug === consoleSlug));
  }
}

function filterConsoles() {
  const query = $("console-filter").value.trim().toLowerCase();
  for (const item of $("console-list").children) {
    const button = item.firstElementChild;
    item.hidden = Boolean(button.dataset.slug) &&
      !button.firstElementChild.textContent.toLowerCase().includes(query);
  }
}

function renderContext() {
  const data = latest;
  const kind = data.source.kind;
  const system = data.source.category === "system";
  const selected = data.consoles.find((entry) => entry.slug === consoleSlug);
  const first = data.total ? (page - 1) * data.page_size + 1 : 0;
  let detail = `Showing ${first}–${Math.min(page * data.page_size, data.total)} of ${data.total.toLocaleString()}`;
  if (selected) {
    const complete = selected.discovered_pages > 0 && selected.completed_pages === selected.discovered_pages;
    detail += ` · ${selected.cataloged.toLocaleString()} cataloged` +
      (selected.advertised_count === null ? "" : ` of ${selected.advertised_count.toLocaleString()} listed on site`) +
      (complete ? " · game list complete" :
        ` · partial (${selected.completed_pages} / ${selected.discovered_pages} pages fetched)`);
  }
  $("context-title").textContent = system ? data.source.name : selected ? selected.name : "All consoles";
  $("context-detail").textContent = system ? `${data.system_asset_count} system files` : detail;
  $("crawl-console").hidden = !selected || kind === "all" || system;
  $("crawl-console").disabled = isBusy();
  $("crawl-console").textContent = selected?.cataloged ? "Refresh game list" : "Fetch game list";

  const notes = [];
  if (data.source.restricted) notes.push(
    "Archive.org marks this source restricted, so game lists and downloads may require sign-in. Browser login doesn’t authenticate the app.");
  if (kind === "all" && consoleSlug) notes.push("Choose a single source to fetch or refresh this console’s game list.");
  if (kind === "archive" && !system && !selected) notes.push("Pick a console, then fetch its game list from this source.");
  $("source-note").textContent = notes.join(" ");
  $("source-note").hidden = !notes.length;

  $("system-assets").hidden = !system;
  if (changed("assets", data.system_assets)) {
    $("system-assets-list").replaceChildren(...data.system_assets.map((asset) =>
      el("li", {}, external(asset.url, `${asset.filename} (${formatBytes(asset.size)})`))));
  }

  const filtered = Boolean($("search").value || $("selected-only").checked || $("downloaded-only").checked);
  const unfetched = Boolean(selected && !selected.cataloged && !filtered);
  $("empty").hidden = data.items.length !== 0 || system;
  $("empty-title").textContent = unfetched ? "No games fetched yet" : "No games found";
  $("empty-text").textContent = unfetched ?
    (kind === "all" ? "Choose a single source to fetch this console." : "Use “Fetch game list” above to import this console.") :
    "Try a different search, console or source.";
  $("empty-reset").hidden = !filtered && !consoleSlug;

  const maxPage = Math.max(1, Math.ceil(data.total / data.page_size));
  $("pagination").hidden = maxPage === 1;
  $("previous").disabled = page <= 1;
  $("next").disabled = page >= maxPage;
  $("page-label").textContent = `Page ${page} of ${maxPage}`;
}

function renderSelection() {
  const data = latest;
  const count = data.selected_total;
  $("selected-count").textContent = count.toLocaleString();
  $("selection-bar").hidden = count === 0 || currentView() !== "browse";
  document.body.classList.toggle("has-selection", !$("selection-bar").hidden);
  $("selection-text").textContent = `${count.toLocaleString()} selected`;
  const all = data.source.kind === "all";
  $("selection-hint").textContent = all ? "Choose one source to download as a batch" :
    isBusy() ? "Waiting for the current job" : "";
  $("download-selected").disabled = all || isBusy();
  for (const format of ["json", "csv"]) {
    $(`export-${format}`).href = `/api/export?format=${format}&source=${encodeURIComponent(sourceId)}`;
  }
}

function renderLibrary() {
  const data = latest;
  const library = data.library;
  $("stat-files").textContent = library.file_count.toLocaleString();
  $("stat-matched").textContent = library.matched_count.toLocaleString();
  $("stat-unmatched").textContent = library.unmatched_count.toLocaleString();
  $("stat-missing").textContent = library.missing_count.toLocaleString();
  if (!libraryRootEdited && library.roots.length) $("library-folder").value = library.roots[0].path;
  if (changed("roots", library.roots)) {
    $("library-roots").replaceChildren(...(library.roots.length ? library.roots.map((root) => el("li", {
      textContent: `${root.path}: ${root.status}; last complete scan ${root.last_scan ? new Date(root.last_scan).toLocaleString() : "never"}` +
        (root.error ? ` — ${root.error}` : ""),
    })) : [el("li", {textContent: "No ROM folder has been scanned yet."})]));
  }
  $("library-origins").textContent = library.origins.length ?
    `File origins — ${library.origins.map((origin) => `${origin.name}: ${origin.files}`).join(" · ")}` : "";
  const summary = data.metadata_summary;
  $("metadata-status").textContent =
    `${summary.staged} waiting to apply · ${summary.applied} applied · ${summary.failed} failed`;
  $("metadata-apply").disabled = isBusy() || !$("frontend-stopped").checked || !summary.staged;
  $("library-scan").disabled = isBusy();
  $("enrich-all").disabled = isBusy() || data.source.kind !== "romspedia";
  $("enrich-all").title = data.source.kind !== "romspedia" ? "Choose the Romspedia source under Browse first." : "";
  $("enrichment-status").textContent =
    `${data.source.name}: details for ${data.enrichment.metadata_count.toLocaleString()} of ` +
    `${data.catalog_total.toLocaleString()}; artwork checked for ${data.enrichment.completed_count.toLocaleString()}; ` +
    `${data.enrichment.artwork_count.toLocaleString()} images cached.`;
}

function renderSources() {
  const data = latest;
  $("catalog-source-add").disabled = isBusy();
  if (!changed("source-cards", [data.sources, sourceId])) return;
  $("source-cards").replaceChildren(...data.sources.map((source) => {
    const browse = el("button", {type: "button", textContent: "Browse"});
    browse.addEventListener("click", () => {
      chooseSource(source.id);
      location.hash = "browse";
    });
    return el("article", {className: `card${source.id === sourceId ? " current" : ""}`},
      el("h3", {textContent: source.name}),
      el("p", {className: "row"},
        el("span", {className: "tag", textContent: source.kind === "archive" ? "Archive.org" : "Romspedia"}),
        source.category === "system" && el("span", {className: "tag", textContent: "BIOS / system"}),
        Boolean(source.restricted) && el("span", {className: "tag warn", textContent: "Sign-in may be needed"})),
      el("p", {className: "muted small", textContent:
        `${source.category === "system" ? "System files" : `${source.cataloged.toLocaleString()} games`} · ` +
        `${source.downloaded_files.toLocaleString()} files in your library`}),
      el("div", {className: "row"}, browse, external(source.url, "Open ↗", "button")));
  }));
}

function jobName(job) {
  const names = {
    download: "Download", index: "Folder scan", enrich: "Artwork and details", metadata: "Metadata fetch",
    "metadata-apply": "Metadata merge", "source-register": "Source registration", "source-import": "Game list import",
  };
  return names[job.kind] || `Game list fetch (${consoleName(job.console)})`;
}

function jobKey(job) {
  return `${job.kind}|${job.status}|${job.current_title}|${job.error}`;
}

function renderJob() {
  const job = latest.crawl;
  const active = isActive();
  $("job").hidden = job.status === "idle" || !active && jobKey(job) === dismissedJob;
  $("job").classList.toggle("failed", job.status === "failed");
  $("stop-crawl").hidden = !active;
  $("stop-crawl").disabled = job.status === "stopping";
  $("job-dismiss").hidden = active;
  $("job-progress").hidden = !active;
  if ($("job").hidden) return;

  const done = job.files_processed || 0;
  const details = [];
  let fraction;
  if (job.kind === "download") {
    const total = job.total_files || 0;
    details.push(`${done} of ${total} games`, job.source_name, job.phase);
    if (job.phase === "waiting") details.push(`respecting the ${job.wait_seconds}s countdown`);
    if (job.expected_bytes) {
      details.push(`${formatBytes(job.file_bytes || 0)} of ${formatBytes(job.expected_bytes)}`);
      fraction = (job.file_bytes || 0) / job.expected_bytes;
    } else if (job.bytes_read) {
      details.push(`${formatBytes(job.bytes_read)} downloaded`);
    }
    if (total > 1) fraction = (done + (job.phase === "completed" ? 0 : fraction || 0)) / total;
  } else if (job.kind === "index") {
    details.push(`${done} files`, `${formatBytes(job.bytes_read || 0)} hashed`);
  } else if (job.kind.startsWith("source-")) {
    details.push(`${done} entries`, job.phase);
  } else if (job.kind.startsWith("metadata")) {
    details.push(`${done} games`, job.phase);
    if (job.total_files) fraction = done / job.total_files;
  } else if (job.kind === "crawl") {
    const entry = latest.consoles.find((item) => item.slug === job.console);
    if (entry?.discovered_pages) {
      details.push(`${entry.completed_pages} of ${entry.discovered_pages} pages`);
      fraction = entry.completed_pages / entry.discovered_pages;
    }
  }
  if (job.metadata_warnings) details.push(`${job.metadata_warnings} artwork/metadata warnings (ROMs kept)`);
  if (job.error) details.push(`${job.error} — fix the problem, then retry.`);
  $("job-title").textContent = active ?
    `${jobName(job)}${job.current_title ? `: ${job.current_title}` : ""}` +
      (job.status === "stopping" ? " — stopping after this item" : "") :
    `${jobName(job)} ${job.status}`;
  $("job-detail").textContent = details.filter(Boolean).join(" · ");
  if (fraction === undefined) $("job-progress").removeAttribute("value");
  else $("job-progress").value = Math.min(1, fraction);
}

function currentView() {
  const view = location.hash.slice(1);
  return VIEWS.includes(view) ? view : "browse";
}

function renderView() {
  const current = currentView();
  for (const view of VIEWS) $(`view-${view}`).hidden = view !== current;
  for (const tab of document.querySelectorAll(".tabs a")) {
    if (tab.dataset.view === current) tab.setAttribute("aria-current", "page");
    else tab.removeAttribute("aria-current");
  }
  if (latest) renderSelection();
}

function setLayout(layout) {
  localStorage.setItem("catalog-layout", layout);
  $("rows").className = `games ${layout}`;
  $("view-grid").setAttribute("aria-pressed", String(layout === "grid"));
  $("view-list").setAttribute("aria-pressed", String(layout === "list"));
}

function render() {
  if (!latest) return;
  $("header-stats").textContent = `${latest.catalog_total.toLocaleString()} games · ` +
    `${latest.library.file_count.toLocaleString()} files in library`;
  renderFilters();
  renderContext();
  renderGames();
  renderSelection();
  renderLibrary();
  renderSources();
  renderJob();
  if ($("drawer").open) {
    drawerItem = latest.items.find((item) => item.url === drawerItem.url) || drawerItem;
    renderDrawer();
  }
}

async function load() {
  clearTimeout(pollTimer);
  const current = ++requestId;
  const params = new URLSearchParams({
    q: $("search").value, console: consoleSlug, sort: $("sort").value,
    selected: $("selected-only").checked ? "1" : "0", page: String(page),
    downloaded: $("downloaded-only").checked ? "1" : "0",
    source: sourceId,
  });
  try {
    const data = await api(`/api/catalog?${params}`);
    if (current !== requestId) return;
    if (pendingSourceId && data.sources.some((source) => source.id === pendingSourceId)) {
      const id = pendingSourceId;
      pendingSourceId = undefined;
      latest = data;
      chooseSource(id);
      return;
    }
    const maxPage = Math.max(1, Math.ceil(data.total / data.page_size));
    if (page > maxPage) {
      page = maxPage;
      await load();
      return;
    }
    latest = data;
    if (loadFailed) $("error").hidden = true;
    loadFailed = false;
    const job = data.crawl;
    const finished = !isActive() && job.status !== "idle";
    // A job that finished before this page opened is old news; failures stay visible.
    if (previousJobStatus === undefined && finished && job.status !== "failed") dismissedJob = jobKey(job);
    if (previousJobStatus === "running" && finished) notify(`${jobName(job)} ${job.status}.`);
    previousJobStatus = isActive() ? "running" : job.status;
    render();
    if (isActive()) pollTimer = setTimeout(load, 2000);
  } catch (error) {
    if (current === requestId) {
      showError(error);
      loadFailed = true;
      pollTimer = setTimeout(load, 5000);
    }
  }
}

$("filters").addEventListener("submit", (event) => {
  event.preventDefault();
  clearTimeout(searchTimer);
  page = 1;
  load();
});
$("search").addEventListener("input", () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => { page = 1; load(); }, 250);
});
$("console").addEventListener("change", () => chooseConsole($("console").value));
$("console-filter").addEventListener("input", filterConsoles);
$("catalog-source").addEventListener("change", () => chooseSource($("catalog-source").value));
$("sort").addEventListener("change", () => {
  localStorage.setItem("catalog-sort", $("sort").value);
  page = 1;
  load();
});
$("selected-only").addEventListener("change", () => { page = 1; load(); });
$("downloaded-only").addEventListener("change", () => { page = 1; load(); });
$("view-grid").addEventListener("click", () => setLayout("grid"));
$("view-list").addEventListener("click", () => setLayout("list"));
$("empty-reset").addEventListener("click", () => {
  $("search").value = "";
  $("selected-only").checked = false;
  $("downloaded-only").checked = false;
  chooseConsole("");
});
for (const [id, step] of [["previous", -1], ["next", 1]]) {
  $(id).addEventListener("click", async () => {
    page += step;
    await load();
    scrollTo({top: 0});
  });
}
$("crawl-console").addEventListener("click", () => startJob("/api/crawl", {console: consoleSlug, source: sourceId}));
$("enrich-all").addEventListener("click", () => startJob("/api/enrich", {}));
$("download-selected").addEventListener("click", () => startDownloads());
$("clear-selection").addEventListener("click", () => mutate($("clear-selection"), async () => {
  await post("/api/selection", {clear: true, source: sourceId});
  $("selected-only").checked = false;
}));
$("download-confirmed").addEventListener("change", () => {
  sessionStorage.setItem("download-confirmed", $("download-confirmed").checked ? "1" : "0");
});
$("confirm-form").addEventListener("submit", (event) => {
  event.preventDefault();
  $("download-confirmed").checked = true;
  sessionStorage.setItem("download-confirmed", "1");
  $("confirm-dialog").close();
  startDownloads(pendingDownload.urls, pendingDownload.downloadSource);
});
$("confirm-cancel").addEventListener("click", () => $("confirm-dialog").close());
$("catalog-source-form").addEventListener("submit", (event) => {
  event.preventDefault();
  startJob("/api/sources", {url: $("catalog-source-url").value, name: $("catalog-source-name").value || undefined});
});
$("frontend-stopped").addEventListener("change", render);
$("metadata-apply").addEventListener("click", () => startJob("/api/metadata/apply", {
  folder: $("library-folder").value, frontend_stopped: $("frontend-stopped").checked,
}));
$("library-folder").addEventListener("input", () => { libraryRootEdited = true; });
$("library-form").addEventListener("submit", (event) => {
  event.preventDefault();
  startJob("/api/library/scan", {folder: $("library-folder").value, hashes: $("library-hashes").checked});
});
$("stop-crawl").addEventListener("click", async () => {
  try {
    await post("/api/crawl/stop", {});
    await load();
  } catch (error) {
    showError(error);
  }
});
$("job-dismiss").addEventListener("click", () => {
  dismissedJob = jobKey(latest.crawl);
  renderJob();
});
$("error-close").addEventListener("click", () => { $("error").hidden = true; });
$("drawer-close").addEventListener("click", () => $("drawer").close());
$("drawer").addEventListener("click", (event) => {
  if (event.target === $("drawer")) $("drawer").close();
});
$("source-form").addEventListener("submit", (event) => {
  event.preventDefault();
  saveSource();
});
$("remove-source").addEventListener("click", () => saveSource(true));
$("cancel-source").addEventListener("click", () => $("source-dialog").close());
$("source-dialog").addEventListener("cancel", (event) => {
  if (savingSource) event.preventDefault();
});
$("file-search-button").addEventListener("click", () => loadLocalFiles());
$("file-cancel").addEventListener("click", () => $("file-dialog").close());
$("file-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("file-save").disabled = true;
  try {
    await linkFile(Number($("file-choice").value), $("file-rom-url").value);
    $("file-dialog").close();
    await load();
  } catch (error) {
    $("file-error").textContent = error.message;
    $("file-error").hidden = false;
  } finally {
    $("file-save").disabled = false;
  }
});
addEventListener("hashchange", () => {
  $("drawer").close();
  renderView();
  scrollTo({top: 0});
});
addEventListener("keydown", (event) => {
  if (event.key === "/" && !/INPUT|TEXTAREA|SELECT/.test(event.target.tagName) &&
      !document.querySelector("dialog[open]")) {
    event.preventDefault();
    location.hash = "browse";
    $("search").focus();
  }
});
setLayout(localStorage.getItem("catalog-layout") === "list" ? "list" : "grid");
renderView();
load();

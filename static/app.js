/*
 * Copyright (c) 2026 Paul H. Breslin
 *
 * This program is free software: you can redistribute it and/or modify
 * it under the terms of the GNU Lesser General Public License as published by
 * the Free Software Foundation, either version 3 of the License, or
 * (at your option) any later version.
 *
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
 * GNU Lesser General Public License for more details.
 *
 * You should have received a copy of the GNU Lesser General Public License
 * along with this program. If not, see <https://www.gnu.org/licenses/>.
 */

// app.js -- vanilla JS, no build step. Talks to the Flask REST API and
// listens on /api/stream (SSE) for live updates so the queue/status panels
// never need polling once the page is open.

const el = (id) => document.getElementById(id);

// ---------------------------------------------------------------------
// Small fetch helpers
// ---------------------------------------------------------------------
async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  let body = null;
  try { body = await res.json(); } catch (e) { /* no body */ }
  if (!res.ok) {
    const msg = (body && body.error) ? body.error : `Request failed (${res.status})`;
    throw new Error(msg);
  }
  return body;
}
const apiGet = (path) => api(path);
const apiPost = (path, data) => api(path, { method: "POST", body: JSON.stringify(data || {}) });

// ---------------------------------------------------------------------
// Toasts
// ---------------------------------------------------------------------
function toast(message, isError = false) {
  const stack = el("toast-stack");
  const t = document.createElement("div");
  t.className = "toast" + (isError ? " error" : "");
  t.textContent = message;
  stack.appendChild(t);
  setTimeout(() => t.remove(), 5000);
}

// ---------------------------------------------------------------------
// Console / log panel
// ---------------------------------------------------------------------
function formatTs(ts) {
  const d = new Date(ts * 1000);
  return d.toTimeString().slice(0, 8);
}

function appendLogLine(entry) {
  const body = el("console-body");
  const line = document.createElement("div");
  line.className = `log-line ${entry.level}`;
  line.innerHTML =
    `<span class="ts">${formatTs(entry.ts)}</span>` +
    `<span class="lvl">${entry.level}</span>` +
    `<span class="msg"></span>`;
  line.querySelector(".msg").textContent = `${entry.logger}: ${entry.message}`;
  body.appendChild(line);
  // Cap DOM growth; keep it snappy on a Pi.
  while (body.children.length > 400) body.removeChild(body.firstChild);
  body.scrollTop = body.scrollHeight;
}

// Rebuilds the console from the backend's ring buffer -- the same
// "replace with current authoritative state" approach refreshStatus()
// uses for the queue, just applied to log lines instead. Needed because
// "log" SSE events published while this tab was backgrounded/suspended
// are lost for good (no replay for a reconnecting client), so the
// console otherwise goes silent after a while away, same root cause as
// the earlier stale-queue bug.
async function resyncLogs() {
  try {
    const logsData = await apiGet("/api/logs");
    const body = el("console-body");
    body.innerHTML = "";
    (logsData.logs || []).forEach(appendLogLine);
  } catch (e) { /* ignore -- next resync attempt will catch up */ }
}

el("console-toggle").addEventListener("click", () => {
  const consoleEl = el("console");
  const splitterEl = el("console-splitter");
  const collapsing = !consoleEl.classList.contains("collapsed");
  if (collapsing) {
    // Remember the height so re-expanding restores it rather than
    // snapping back to the default.
    lastConsoleHeight = consoleEl.getBoundingClientRect().height || lastConsoleHeight;
    consoleEl.classList.add("collapsed");
    splitterEl.classList.add("hidden");
  } else {
    consoleEl.classList.remove("collapsed");
    splitterEl.classList.remove("hidden");
    setConsoleHeight(lastConsoleHeight);
  }
});

// ---------------------------------------------------------------------
// Console resize (drag the splitter above it)
// ---------------------------------------------------------------------
const CONSOLE_MIN_HEIGHT = 90;          // header + a couple of visible lines
const CONSOLE_DEFAULT_HEIGHT = 240;

let lastConsoleHeight = CONSOLE_DEFAULT_HEIGHT;

// The console's max height is however much room is left after the topbar,
// the now-playing strip, the splitter, and the browse/queue panels' own
// minimum height (set in CSS on .main-grid) -- read from the actual
// layout rather than a flat
// percentage of the viewport, so dragging it as tall as it'll go can never
// itself push the page past the viewport (which was the original bug).
function getConsoleMaxHeight() {
  const topbarH = el("topbar").getBoundingClientRect().height;
  const nowPlayingH = el("now-playing").getBoundingClientRect().height;
  const splitterH = el("console-splitter").getBoundingClientRect().height;
  const mainGridFloor = parseFloat(getComputedStyle(el("main-grid")).minHeight) || 200;
  return Math.max(CONSOLE_MIN_HEIGHT, window.innerHeight - topbarH - nowPlayingH - splitterH - mainGridFloor);
}

function setConsoleHeight(px) {
  const maxH = getConsoleMaxHeight();
  const clamped = Math.min(Math.max(px, CONSOLE_MIN_HEIGHT), maxH);
  el("console").style.height = `${clamped}px`;
  lastConsoleHeight = clamped;
}

(function initConsoleResize() {
  const splitterEl = el("console-splitter");
  const consoleEl = el("console");
  let dragging = false;
  let dragStartY = 0;
  let dragStartHeight = 0;

  setConsoleHeight(CONSOLE_DEFAULT_HEIGHT);

  splitterEl.addEventListener("pointerdown", (e) => {
    if (consoleEl.classList.contains("collapsed")) return;
    dragging = true;
    dragStartY = e.clientY;
    dragStartHeight = consoleEl.getBoundingClientRect().height;
    splitterEl.setPointerCapture(e.pointerId);
    splitterEl.classList.add("dragging");
    document.body.style.userSelect = "none";
  });

  splitterEl.addEventListener("pointermove", (e) => {
    if (!dragging) return;
    // Dragging the handle up (smaller clientY) grows the console.
    const delta = dragStartY - e.clientY;
    setConsoleHeight(dragStartHeight + delta);
  });

  const stopDrag = () => {
    if (!dragging) return;
    dragging = false;
    splitterEl.classList.remove("dragging");
    document.body.style.userSelect = "";
  };
  splitterEl.addEventListener("pointerup", stopDrag);
  splitterEl.addEventListener("pointercancel", stopDrag);

  // Re-clamp on window resize so a previously-dragged height can't leave
  // the console taller than the (now smaller) viewport allows.
  window.addEventListener("resize", () => {
    if (!consoleEl.classList.contains("collapsed")) {
      setConsoleHeight(consoleEl.getBoundingClientRect().height);
    }
  });
})();

// ---------------------------------------------------------------------
// Renderer picker dropdown -- the media server is fixed at deploy time
// (see the static "MEDIA SERVER" chip above), so this is renderer-only.
// ---------------------------------------------------------------------
function openPicker() {
  el("picker-title").textContent = "Renderers";
  el("device-picker").classList.remove("hidden");
  positionPicker();
  el("picker-manual-url").value = "";
  rescanPicker();
}

// The device chips are centered in the topbar, so the dropdown is placed
// under the OUTPUT chip at open time rather than pinned to a fixed corner,
// then nudged left if that would run it off the right edge.
function positionPicker() {
  const picker = el("device-picker");
  const chip = el("renderer-chip").getBoundingClientRect();
  const margin = 20;
  // clientWidth, not innerWidth: the latter includes the scrollbar.
  const maxLeft = document.documentElement.clientWidth - picker.offsetWidth - margin;
  picker.style.left = `${Math.max(margin, Math.min(chip.left, maxLeft)) + window.scrollX}px`;
  picker.style.top = `${chip.bottom + 8 + window.scrollY}px`;
}

function closePicker() {
  el("device-picker").classList.add("hidden");
}

el("renderer-chip").addEventListener("click", () => openPicker());
el("picker-close").addEventListener("click", closePicker);
el("picker-rescan").addEventListener("click", rescanPicker);

async function rescanPicker() {
  const list = el("picker-list");
  list.innerHTML = `<div class="picker-empty">Scanning\u2026</div>`;
  try {
    const data = await apiGet("/api/renderers/discover");
    const items = data.renderers;
    if (!items || items.length === 0) {
      list.innerHTML = `<div class="picker-empty">Nothing found on the network. Devices that are asleep or powered off won't appear -- try again once it's on, or paste its URL below.</div>`;
      return;
    }
    list.innerHTML = "";
    items.forEach((item) => {
      const row = document.createElement("div");
      row.className = "picker-item";
      const name = item.friendly_name || item.desc_url;
      row.innerHTML = `<span class="name"></span><span class="url"></span>`;
      row.querySelector(".name").textContent = name;
      row.querySelector(".url").textContent = item.desc_url;
      row.addEventListener("click", () => selectRenderer(item.desc_url));
      list.appendChild(row);
    });
  } catch (e) {
    list.innerHTML = `<div class="picker-empty">Scan failed: ${e.message}</div>`;
  }
}

el("picker-manual-go").addEventListener("click", () => {
  const url = el("picker-manual-url").value.trim();
  if (url) selectRenderer(url);
});

async function selectRenderer(descUrl) {
  try {
    await apiPost("/api/renderers/select", { desc_url: descUrl });
    toast("Connected to renderer.");
    await refreshQueue();
    closePicker();
    await refreshStatus();
  } catch (e) {
    toast(`Could not connect: ${e.message}`, true);
  }
}

function setChip(kind, connected, label) {
  const led = el(`${kind}-led`);
  const value = el(`${kind}-value`);
  led.classList.remove("on", "off-state");
  if (connected) {
    led.classList.add("on");
  } else {
    led.classList.add("off-state");
  }
  value.textContent = label;
}

// ---------------------------------------------------------------------
// Browse panel
// ---------------------------------------------------------------------
function renderBreadcrumb(breadcrumb) {
  const bc = el("breadcrumb");
  bc.innerHTML = "";
  breadcrumb.forEach((crumb, i) => {
    const isLast = i === breadcrumb.length - 1;
    const span = document.createElement("span");
    span.className = "crumb";
    span.textContent = crumb.title || "Root";
    if (!isLast) {
      span.addEventListener("click", () => navigateBackTo(breadcrumb.length - 1 - i));
    } else {
      span.style.color = "var(--text)";
      span.style.cursor = "default";
    }
    bc.appendChild(span);
    if (!isLast) {
      const sep = document.createElement("span");
      sep.className = "sep";
      sep.textContent = "/";
      bc.appendChild(sep);
    }
  });
}

async function navigateBackTo(steps) {
  // Pop one entry per level being climbed -- the last one popped is the
  // folder that was dove into *from* the destination we're landing on,
  // so it's what selection should be restored to there. See
  // browseEntryStack's comment for why this is id-based, and why a
  // fully-drained stack (e.g. after a page reload) just means no
  // restoration happens, rather than an error.
  let restoreId = null;
  for (let i = 0; i < steps; i++) {
    const popped = browseEntryStack.pop();
    restoreId = popped ? popped.id : null;
  }
  try {
    for (let i = 0; i < steps; i++) {
      await apiPost("/api/browse/back");
    }
    await refreshBrowse();
    if (restoreId !== null) restoreBrowseSelectionById(restoreId);
  } catch (e) {
    toast(`Navigation failed: ${e.message}`, true);
  }
}

// Icon per file's broad media category (from DIDL-Lite's upnp:class,
// classified server-side -- see dlnabrowser.py's classify_media_type()).
// Display only, same as everywhere else in this app: never gates what
// can be queued, just which glyph shows next to it.
const MEDIA_TYPE_ICONS = {
  audio: "\u{1F3B5}",        // musical note
  video: "\u{1F3AC}",        // clapper board
  image: "\u{1F5BC}\uFE0F",  // framed picture
  other: "\u{1F4C4}",        // page facing up
};

function iconForMediaType(mediaType) {
  return MEDIA_TYPE_ICONS[mediaType] || MEDIA_TYPE_ICONS.other;
}

function setAddFolderButtonState(fileCount, limit) {
  const btn = el("add-folder-btn");
  if (fileCount === null || fileCount === undefined) {
    btn.disabled = true;
    btn.title = "";
    return;
  }
  if (fileCount === 0) {
    btn.disabled = true;
    btn.title = "This folder has no tracks directly in it.";
  } else if (fileCount > limit) {
    btn.disabled = true;
    btn.title = `This folder has ${fileCount} tracks, which exceeds the ${limit}-track queue limit.`;
  } else {
    btn.disabled = false;
    btn.title = "";
  }
}

function renderBrowseList(data) {
  const items = data.items;
  const list = el("browse-list");
  list.innerHTML = "";
  setAddFolderButtonState(data.file_count, data.queue_track_limit);
  // Tracks whether Left-arrow ("climb up the tree") has anywhere to go --
  // mirrors the same can_go_back the breadcrumb's non-last crumbs use.
  browseCanGoBack = !!data.can_go_back;
  // Every call here means the browsed folder just changed (enter, back,
  // or initial load) -- the previously typed search no longer applies
  // to a list of different rows, so clear it here rather than at each
  // call site individually.
  clearBrowseSearch();
  if (!items || items.length === 0) {
    list.innerHTML = `<div class="list-empty">This folder is empty.</div>`;
    return;
  }
  items.forEach((item) => {
    const row = document.createElement("div");
    row.className = `row ${item.type}`;
    row.dataset.itemId = item.id; // used to relocate this row when Left-arrow restores selection after climbing back up
    if (item.type === "folder") {
      row.innerHTML =
        `<span class="row-icon">\u{1F4C1}</span>` +
        `<span class="row-title"></span>`;
      row.querySelector(".row-title").textContent = item.title;
      row.querySelector(".row-title").addEventListener("click", () => enterFolder(item));

      // Direct-children-only track count, hidden entirely (not just
      // disabled) above the queue limit -- queueing an oversized folder
      // from a listing isn't offered at all, same rule "Queue All" enforces
      // for the currently-browsed folder.
      if (item.track_count > 0 && item.track_count <= data.queue_track_limit) {
        const queueBtn = document.createElement("button");
        queueBtn.className = "row-queue-folder";
        const trackWord = item.track_count === 1 ? "track" : "tracks";
        queueBtn.title = `Queue ${item.track_count} ${trackWord} from "${item.title}"`;
        queueBtn.innerHTML = `${item.track_count} \u2795\uFE0F`;
        queueBtn.addEventListener("click", (e) => {
          e.stopPropagation();
          queueFolder(item);
        });
        row.appendChild(queueBtn);
      }
    } else {
      row.innerHTML =
        `<span class="row-icon">${iconForMediaType(item.media_type)}</span>` +
        `<span class="row-title"></span>` +
        `<span class="row-duration"></span>`;
      row.querySelector(".row-title").textContent = item.title;
      row.querySelector(".row-duration").textContent = formatDuration(item.duration_seconds);
      row.querySelector(".row-title").addEventListener("click", () => addToQueue(item));
    }
    list.appendChild(row);
  });

  // Auto-select the first row so the list always has a keyboard cursor
  // to act on -- the only case where nothing's selected is now an
  // empty folder (handled by the early return above). This also
  // resolves the Up-arrow-wraps-to-the-end oddity that used to show up
  // right after entering a folder: that came from moveBrowseSelection()
  // treating "nothing selected yet" as a reason to wrap to the last
  // row, which can no longer occur here since something's always
  // selected already. navigateBackTo() still overrides this with the
  // remembered row when climbing back up -- it calls
  // restoreBrowseSelectionById() right after this function returns.
  selectBrowseRow(0);
}

async function queueFolder(item) {
  try {
    const data = await apiPost("/api/queue/add_folder", { id: item.id, title: item.title });
    toast(`Queued ${data.added} track(s) from "${item.title}".`);
  } catch (e) {
    toast(`Could not queue "${item.title}": ${e.message}`, true);
  }
}

// ---------------------------------------------------------------------
// Browse selection + search + keyboard shortcuts
//
// A single "selected row" cursor (browseSelectedIndex, into the
// currently-rendered list of .row elements in document order) backs
// three things:
//   - Search: typing selects+scrolls to the first row whose title
//     starts with the typed text (case-insensitive). Does NOT filter
//     the list -- full folder contents stay visible, this just moves
//     the cursor to a match.
//   - Up/Down arrows: move the same cursor by one row, regardless of
//     whether it lands on a search match -- plain list navigation.
//   - Enter: activates whatever's currently selected (folder -> enter
//     it, track -> queue it) by re-using each row's own click handler,
//     so this never duplicates enterFolder()/addToQueue()'s logic.
// Selection is cleared automatically on every folder change -- see
// renderBrowseList(), the one function every navigation path goes
// through (enter, back, initial load).
// ---------------------------------------------------------------------
let browseSelectedIndex = -1;

// Whether Left-arrow has anywhere to go -- kept in sync with
// data.can_go_back on every renderBrowseList() call (same value the
// breadcrumb's non-last crumbs are already clickable based on).
let browseCanGoBack = false;

// One entry per successful dive into a folder (via click, Enter, or
// Right-arrow -- all three funnel through enterFolder()), holding the
// id of the folder row that was dove into. Climbing back up (Left-
// arrow, or a breadcrumb click) pops the matching number of entries and
// restores selection to that id in the newly-rendered parent list --
// as if the dive had never happened. Deliberately keyed by item id
// rather than row index/scroll position: an id lookup still finds the
// right row if the folder's contents changed while you were down in a
// subfolder (something added/removed), where a remembered index could
// silently land on the wrong row. Lives only in this tab's memory --
// a page reload loses it, so climbing up right after a reload just
// won't restore a selection (there's nothing to restore it to).
let browseEntryStack = [];

function browseRows() {
  return Array.from(el("browse-list").querySelectorAll(".row"));
}

function clearBrowseSelection() {
  browseRows().forEach((r) => r.classList.remove("row-selected"));
  browseSelectedIndex = -1;
}

function selectBrowseRow(index, scroll = true) {
  const rows = browseRows();
  if (rows.length === 0) {
    browseSelectedIndex = -1;
    return;
  }
  index = Math.max(0, Math.min(index, rows.length - 1));
  rows.forEach((r) => r.classList.remove("row-selected"));
  browseSelectedIndex = index;
  const row = rows[index];
  row.classList.add("row-selected");
  if (scroll) row.scrollIntoView({ block: "nearest", behavior: "smooth" });
}

// Hover moves the same selection the keyboard uses, so there's only
// ever one highlighted row and arrows carry on from wherever the mouse
// left it. Listens for mousemove rather than mouseenter, and ignores
// zero-movement events: when the keyboard scrolls the list under a
// parked cursor, browsers can report the row now under the pointer as
// hovered, and that mustn't steal the keyboard's selection.
el("browse-list").addEventListener("mousemove", (e) => {
  if (e.movementX === 0 && e.movementY === 0) return;
  const row = e.target.closest(".row");
  if (!row) return;
  const index = browseRows().indexOf(row);
  if (index !== -1 && index !== browseSelectedIndex) selectBrowseRow(index, false);
});

function restoreBrowseSelectionById(id) {
  const rows = browseRows();
  const index = rows.findIndex((row) => row.dataset.itemId === String(id));
  if (index !== -1) selectBrowseRow(index);
}

function moveBrowseSelection(delta) {
  const rows = browseRows();
  if (rows.length === 0) return;
  const next = browseSelectedIndex === -1
    ? (delta > 0 ? 0 : rows.length - 1)
    : browseSelectedIndex + delta;
  selectBrowseRow(next);
}

function activateBrowseSelection() {
  const rows = browseRows();
  if (browseSelectedIndex < 0 || browseSelectedIndex >= rows.length) return;
  const title = rows[browseSelectedIndex].querySelector(".row-title");
  if (title) title.click(); // folder rows -> enterFolder(), file rows -> addToQueue()
}

function diveIntoBrowseSelection() {
  // Right-arrow: same as Enter for a folder row, but deliberately does
  // NOT queue a track row -- a no-op there rather than a "queue this"
  // shortcut, since Right is about descending the tree, not queueing.
  const rows = browseRows();
  if (browseSelectedIndex < 0 || browseSelectedIndex >= rows.length) return;
  const row = rows[browseSelectedIndex];
  if (!row.classList.contains("folder")) return;
  const title = row.querySelector(".row-title");
  if (title) title.click();
}

function queueBrowseSelectionTrack() {
  // 'q': queue the selected row only if it's a track. A folder row is a
  // no-op rather than "queue this folder", the same way Right-arrow
  // ignores track rows -- each key does one unambiguous thing.
  const rows = browseRows();
  if (browseSelectedIndex < 0 || browseSelectedIndex >= rows.length) return;
  const row = rows[browseSelectedIndex];
  if (row.classList.contains("folder")) return;
  const title = row.querySelector(".row-title");
  if (title) title.click(); // -> addToQueue()
}

function queueAllVisibleTracks() {
  // 'Q': same as the Queue All button, and only when the listing shows
  // more than one track (for a single track, 'q' is the key). Goes
  // through the button so its disabled state -- including the
  // server-enforced QUEUE_TRACK_LIMIT -- applies to the shortcut too.
  const trackRows = browseRows().filter((r) => !r.classList.contains("folder"));
  if (trackRows.length < 2) return;
  const btn = el("add-folder-btn");
  if (btn.disabled) {
    if (btn.title) toast(btn.title, true);
    return;
  }
  btn.click();
}

function clearBrowseSearch() {
  const input = el("browse-search");
  if (input) input.value = "";
  clearBrowseSelection();
}

function runBrowseSearch(query) {
  const q = query.trim().toLowerCase();
  if (!q) {
    clearBrowseSelection();
    return;
  }
  const rows = browseRows();
  const matchIndex = rows.findIndex((row) => {
    const title = row.querySelector(".row-title");
    return title && title.textContent.toLowerCase().startsWith(q);
  });
  if (matchIndex === -1) {
    clearBrowseSelection();
    return;
  }
  selectBrowseRow(matchIndex);
}

el("browse-search").addEventListener("input", (e) => {
  runBrowseSearch(e.target.value);
});

// ---------------------------------------------------------------------
// Mouse-hover vs. keyboard-selection: CSS :hover tracks literal mouse
// position regardless of whether the mouse is what's actually driving
// interaction right now, which caused two visible problems: hovering
// one row while keyboard-arrowing to another shows two competing
// highlights, and several browsers hide the cursor while typing --
// leaving it invisibly parked over whatever row it last sat on, so that
// row lights up with no visible cause. Same fix browsers use for
// :focus-visible: track which input mode is currently "live" via a body
// class, and let CSS suppress :hover while keyboard mode is active (see
// style.css). Any real key press engages it; any real mouse move
// releases it back to normal hover behavior.
// ---------------------------------------------------------------------
function setKeyboardNavMode(active) {
  document.body.classList.toggle("kbd-nav", active);
}

document.addEventListener("mousemove", () => setKeyboardNavMode(false));

// Global keyboard shortcuts -- ignored while focus is in a text field
// other than the search box itself (volume slider, playlist-name modal,
// manual renderer URL field), so they don't hijack normal typing/input
// there.
document.addEventListener("keydown", (e) => {
  setKeyboardNavMode(true);

  const active = document.activeElement;
  const isBrowseSearch = active && active.id === "browse-search";
  const isTextInput = active && (
    active.tagName === "INPUT" || active.tagName === "TEXTAREA" || active.isContentEditable
  );

  // While the track info popup is open it owns the keyboard: Esc or i
  // close it, and no other shortcut (Space, arrows, q) reaches the
  // player behind it. Keys keep their native behavior, so Tab, Enter on
  // the close button and scrolling still work.
  if (el("trackinfo")) {
    if (e.key === "Escape" || (e.key === "i" && !e.metaKey && !e.ctrlKey && !e.altKey)) {
      e.preventDefault();
      closeTrackInfo();
    }
    return;
  }

  if (e.key === "i") {
    // Same rules as q below: letters type normally in text fields, and
    // modified keys belong to the browser or OS.
    if (isTextInput || e.metaKey || e.ctrlKey || e.altKey || e.repeat) return;
    e.preventDefault();
    openTrackInfo();
    return;
  }

  if (e.key === "Escape") {
    if (isBrowseSearch) {
      clearBrowseSearch();
      active.blur();
    }
    return;
  }

  if (e.key === "/") {
    if (isTextInput) return; // let '/' type normally into whatever's already focused
    e.preventDefault();
    el("browse-search").focus();
    return;
  }

  if (e.key === "ArrowDown" || e.key === "ArrowUp") {
    if (isTextInput && !isBrowseSearch) return;
    e.preventDefault();
    moveBrowseSelection(e.key === "ArrowDown" ? 1 : -1);
    return;
  }

  if (e.key === "ArrowLeft") {
    if (isTextInput && !isBrowseSearch) return;
    // A single-line text field's own cursor movement takes priority
    // over "climb the tree" while the search box has text in it and
    // isn't empty/at position 0 -- otherwise editing what you typed
    // would be impossible.
    if (isBrowseSearch && active.selectionStart !== 0) return;
    e.preventDefault();
    if (browseCanGoBack) navigateBackTo(1);
    return;
  }

  if (e.key === "ArrowRight") {
    if (isTextInput && !isBrowseSearch) return;
    if (isBrowseSearch && active.selectionStart !== active.value.length) return;
    e.preventDefault();
    diveIntoBrowseSelection();
    return;
  }

  if (e.key === "Enter") {
    if (isTextInput && !isBrowseSearch) return;
    e.preventDefault();
    activateBrowseSelection();
    return;
  }

  if (e.key === "q" || e.key === "Q") {
    // Letters must type normally in any text field, the search box
    // included, and Cmd/Ctrl/Alt+Q belong to the browser or OS.
    // Ignoring auto-repeat stops a held key from queueing the same
    // thing over and over.
    if (isTextInput || e.metaKey || e.ctrlKey || e.altKey || e.repeat) return;
    e.preventDefault();
    if (e.key === "q") {
      queueBrowseSelectionTrack();
    } else {
      queueAllVisibleTracks();
    }
    return;
  }

  if (e.key === " ") {
    // Unlike the other shortcuts, this one excludes the search field
    // too -- typing a space while searching should type a space, not
    // toggle playback. preventDefault() matters here regardless of
    // what currently has focus: without it, Space's native behavior
    // (page scroll on most elements, or a synthetic click if a
    // <button> happens to be focused) would fire alongside our own
    // toggle call.
    if (isTextInput) return;
    e.preventDefault();
    apiPost("/api/queue/toggle").catch((err) => toast(err.message, true));
  }
});

async function enterFolder(item) {
  try {
    const data = await apiPost("/api/browse/enter", { id: item.id, title: item.title });
    browseEntryStack.push({ id: item.id });
    renderBreadcrumb(data.breadcrumb);
    renderBrowseList(data);
  } catch (e) {
    toast(`Could not open folder: ${e.message}`, true);
  }
}

async function refreshBrowse() {
  try {
    const data = await apiGet("/api/browse/current");
    renderBreadcrumb(data.breadcrumb);
    renderBrowseList(data);
  } catch (e) {
    el("browse-list").innerHTML = `<div class="list-empty">Connect a media server to browse your music.</div>`;
    el("breadcrumb").innerHTML = "";
    setAddFolderButtonState(null, null);
    browseCanGoBack = false;
  }
}

async function addToQueue(item) {
  try {
    await apiPost("/api/queue/add", {
      id: item.id, title: item.title, artist: item.artist, uri: item.uri,
      duration_seconds: item.duration_seconds,
    });
  } catch (e) {
    toast(`Could not queue "${item.title}": ${e.message}`, true);
  }
}

el("add-folder-btn").addEventListener("click", async () => {
  try {
    const data = await apiPost("/api/queue/add_current_folder");
    toast(`Queued ${data.added} track(s).`);
  } catch (e) {
    toast(`Could not queue folder: ${e.message}`, true);
  }
});

// ---------------------------------------------------------------------
// Queue panel
// ---------------------------------------------------------------------
// current_idx is the queue's cursor -- where Play will start -- and it
// stays put after Stop or the end of the queue. So "this is the current
// row" isn't the same as "this is playing": the highlight and the
// play/pause icon follow the renderer's transport state from the tick,
// and an idle queue shows no marker at all (matching "Nothing playing"
// in the now-playing strip).
let lastQueueSnapshot = null;
let queueMarker = "idle"; // "playing" | "paused" | "idle"

function queueMarkerFromTick(tick) {
  if (!tick.connected) return "idle";
  switch (tick.transport_state) {
    case "PLAYING":
    case "TRANSITIONING":
      return "playing";
    case "PAUSED_PLAYBACK":
      return "paused";
    default:
      return "idle";
  }
}

function renderQueue(snapshot) {
  lastQueueSnapshot = snapshot;
  const list = el("queue-list");
  list.innerHTML = "";
  // Independent of whether the queue itself is empty, so this must run
  // before the early-return below.
  el("shuffle-btn").classList.toggle("active", !!snapshot.shuffle);
  if (!snapshot.queue || snapshot.queue.length === 0) {
    list.innerHTML = `<div class="list-empty">Queue is empty. Browse and click "+ Queue" to add tracks.</div>`;
    return;
  }
  let activeRow = null;
  const markIdx = queueMarker === "idle" ? -1 : snapshot.current_idx;
  const markIcon = queueMarker === "paused" ? "\u23F8" : "\u25B6";
  snapshot.queue.forEach((track, idx) => {
    const row = document.createElement("div");
    row.className = "row queue-row" + (idx === markIdx ? " active" : "");
    row.innerHTML =
      `<span class="row-index"></span>` +
      `<span class="row-icon">${idx === markIdx ? markIcon : "\u{1F3B5}"}</span>` +
      `<span class="row-title"></span>` +
      `<span class="row-duration"></span>` +
      `<button class="row-add" title="Add to active playlist"${activePlaylistName ? "" : " disabled"}>\u2795</button>` +
      `<button class="row-remove" title="Remove from queue">\u{1F5D1}\uFE0F</button>`;
    row.querySelector(".row-index").textContent = idx + 1;
    row.querySelector(".row-title").textContent = track.title;
    row.querySelector(".row-duration").textContent = formatDuration(track.duration_seconds);
    row.querySelector(".row-title").addEventListener("click", () => playAt(idx));
    row.querySelector(".row-add").addEventListener("click", (e) => {
      e.stopPropagation();
      addToActivePlaylist(idx);
    });
    row.querySelector(".row-remove").addEventListener("click", (e) => {
      e.stopPropagation();
      removeFromQueue(idx);
    });
    list.appendChild(row);
    if (idx === markIdx) {
      activeRow = row;
    }
  });

  if (activeRow) {
    // block: "nearest" is a no-op if the row is already fully visible --
    // safe to call on every render rather than only when the current
    // track actually changed, no manual visibility check needed.
    activeRow.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }
}

async function removeFromQueue(idx) {
  try {
    // Render immediately from the response (same pattern as playAt) so
    // the row disappears and the highlight/now-playing update without
    // waiting on the SSE round-trip.
    const data = await apiPost("/api/queue/remove", { index: idx });
    renderQueue(data);
  } catch (e) {
    toast(`Could not remove track: ${e.message}`, true);
  }
}

async function playAt(idx) {
  try {
    // The endpoint already returns the fresh snapshot -- render it directly
    // instead of waiting on the SSE round-trip, so the highlight moves the
    // instant the click registers.
    const data = await apiPost("/api/queue/play_at", { index: idx });
    // Assume it's playing so the highlight still moves on click; the
    // next playback_tick corrects this within a second if it didn't.
    queueMarker = "playing";
    renderQueue(data);
  } catch (e) {
    toast(`Could not play track: ${e.message}`, true);
  }
}

async function refreshQueue() {
  try {
    const data = await apiGet("/api/queue");
    renderQueue(data);
  } catch (e) { /* ignore */ }
}

el("queue-clear-btn").addEventListener("click", async () => {
  try {
    // Render from the response, same pattern as removeFromQueue: a tab
    // left open overnight can have a dead event stream, and then the
    // queue_status event that would empty the panel never arrives.
    const data = await apiPost("/api/queue/clear");
    renderQueue(data);
  } catch (e) {
    toast(e.message, true);
  }
});

// ---------------------------------------------------------------------
// Transport controls
// ---------------------------------------------------------------------
el("prev-btn").addEventListener("click", () => apiPost("/api/queue/prev").catch((e) => toast(e.message, true)));
el("next-btn").addEventListener("click", () => apiPost("/api/queue/next").catch((e) => toast(e.message, true)));
el("stop-btn").addEventListener("click", () => apiPost("/api/queue/stop").catch((e) => toast(e.message, true)));
el("playpause-btn").addEventListener("click", () => apiPost("/api/queue/toggle").catch((e) => toast(e.message, true)));

el("shuffle-btn").addEventListener("click", async () => {
  const currentlyEnabled = el("shuffle-btn").classList.contains("active");
  try {
    // Render immediately from the response, same pattern as playAt/
    // removeFromQueue, so the button's state flips the instant the
    // click registers rather than waiting on the SSE round-trip.
    const data = await apiPost("/api/queue/shuffle", { enabled: !currentlyEnabled });
    renderQueue(data);
  } catch (e) {
    toast(`Could not toggle shuffle: ${e.message}`, true);
  }
});

// ---------------------------------------------------------------------
// Volume -- disabled by default; enabled/seeded from /api/status on
// load and from "renderer_volume" SSE events whenever the active
// renderer changes (see applyVolume() below).
// ---------------------------------------------------------------------
function applyVolume(vol) {
  const slider = el("volume-slider");
  const display = el("volume-value");
  if (!vol || !vol.supported) {
    slider.disabled = true;
    slider.value = 0;
    display.textContent = "--";
    return;
  }
  slider.disabled = false;
  // Don't fight the user mid-drag if a server-pushed update lands while
  // they're actively moving it (e.g. a change made from another tab).
  if (document.activeElement !== slider) {
    slider.value = vol.value;
  }
  display.textContent = String(vol.value);
}

function sendVolume(value) {
  apiPost("/api/renderer/volume", { value: Number(value) }).catch((e) => {
    toast(`Could not set volume: ${e.message}`, true);
  });
}

// "input" only updates the live number readout as the thumb moves -- no
// network call there. The actual SetVolume request fires once, on
// "change" (mouse/touch release, or a committed keyboard step), rather
// than repeatedly while dragging. The previous debounced-while-dragging
// version could let an in-flight mid-drag request's SSE echo land
// *after* the final released value, visibly snapping the slider back to
// a stale position -- sending exactly once on release removes that
// race rather than just narrowing its window.
el("volume-slider").addEventListener("input", () => {
  el("volume-value").textContent = el("volume-slider").value;
});

el("volume-slider").addEventListener("change", () => {
  sendVolume(el("volume-slider").value);
});

// ---------------------------------------------------------------------
// Playback tick (position, duration, LED bar, transport state)
// ---------------------------------------------------------------------
const LED_SEGMENTS = 40;
let ledBarBuilt = false;

function buildLedBar() {
  const bar = el("led-bar");
  bar.innerHTML = "";
  for (let i = 0; i < LED_SEGMENTS; i++) {
    const seg = document.createElement("span");
    seg.className = "seg";
    bar.appendChild(seg);
  }
  ledBarBuilt = true;
}

function toSeconds(hms) {
  if (!hms) return 0;
  const parts = hms.split(":").map((p) => parseInt(p, 10) || 0);
  if (parts.length !== 3) return 0;
  return parts[0] * 3600 + parts[1] * 60 + parts[2];
}

// Compact M:SS (H:MM:SS past an hour) for list rows -- deliberately not
// the renderer-style HH:MM:SS the transport readout uses, to keep the
// column narrow. Blank, not "0:00", when the media server didn't report
// a duration (or for tracks loaded from a pre-duration playlist).
function formatDuration(seconds) {
  if (typeof seconds !== "number" || seconds < 0) return "";
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = String(seconds % 60).padStart(2, "0");
  return h > 0 ? `${h}:${String(m).padStart(2, "0")}:${s}` : `${m}:${s}`;
}

// Only touches the <img> when the URL actually changes -- the tick
// arrives every second, and re-assigning src each time would refetch.
// Falls back to the placeholder when there's no art or it fails to load.
let currentArtUri = null;

function setAlbumArt(uri) {
  if (uri === currentArtUri) return;
  currentArtUri = uri;
  const img = el("np-art-img");
  if (uri) {
    img.src = uri;
  } else {
    img.removeAttribute("src");
    img.hidden = true;
    el("np-art-placeholder").hidden = false;
  }
}

el("np-art-img").addEventListener("load", () => {
  el("np-art-img").hidden = false;
  el("np-art-placeholder").hidden = true;
});
el("np-art-img").addEventListener("error", () => {
  el("np-art-img").hidden = true;
  el("np-art-placeholder").hidden = false;
});

// ---------------------------------------------------------------------
// Track info popup
// ---------------------------------------------------------------------
// Modeled on LocalMonitor's log viewer: built on open, removed on close,
// Esc / backdrop / ✕ close it. Data comes from /api/track_info when it
// opens (not from the 1-second tick), and is fetched again if the track
// changes while it's open (see applyTick()). Rows the media server
// doesn't supply are left out rather than shown blank.
let tickTrackKey = null;

function closeTrackInfo() {
  const v = el("trackinfo");
  if (!v) return;
  v.remove();
  el("info-btn").focus();
}

function openTrackInfo() {
  if (el("info-btn").disabled) return;
  closeTrackInfo();
  const v = document.createElement("div");
  v.id = "trackinfo";
  v.innerHTML = `<div class="ti" role="dialog" aria-modal="true" aria-label="Track info">
    <div class="ti-top"><b>TRACK INFO</b>
      <button class="btn-icon ti-close" title="Close (Esc)">✕</button></div>
    <div class="ti-content"><div class="ti-msg">Loading…</div></div></div>`;
  document.body.appendChild(v);
  v.addEventListener("click", (e) => {
    if (e.target === v || e.target.closest(".ti-close")) closeTrackInfo();
  });
  v.querySelector(".ti-close").focus();
  loadTrackInfo(v);
}

async function loadTrackInfo(v) {
  const content = v.querySelector(".ti-content");
  let info;
  try {
    info = await apiGet("/api/track_info");
  } catch (e) {
    if (v.isConnected) {
      content.innerHTML = "";
      const msg = document.createElement("div");
      msg.className = "ti-msg error";
      msg.textContent = e.message;
      content.appendChild(msg);
    }
    return;
  }
  if (v.isConnected) renderTrackInfo(content, info);
}

function formatBytes(n) {
  if (n == null) return null;
  if (n < 1024 * 1024) return `${Math.round(n / 1024)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

// MiniDLNA pads a year-only tag to YYYY-01-01, which is nearly always
// what that means; show just the year then.
function formatTrackDate(d) {
  if (!d) return null;
  return /^\d{4}-01-01$/.test(d) ? d.slice(0, 4) : d;
}

function renderTrackInfo(content, info) {
  content.innerHTML = "";
  const body = document.createElement("div");
  body.className = "ti-body";

  const art = document.createElement("div");
  art.className = "ti-art";
  art.textContent = "♪";
  if (info.album_art_uri) {
    const img = document.createElement("img");
    img.alt = "";
    img.addEventListener("load", () => { art.textContent = ""; art.appendChild(img); });
    img.src = info.album_art_uri;
  }
  body.appendChild(art);

  const main = document.createElement("div");
  const title = document.createElement("div");
  title.className = "ti-title";
  title.textContent = info.title || "Untitled";
  main.appendChild(title);

  const addList = (rows, cls) => {
    const dl = document.createElement("dl");
    if (cls) dl.className = cls;
    for (const [label, value] of rows) {
      if (value == null || value === "") continue;
      const dt = document.createElement("dt");
      dt.textContent = label;
      const dd = document.createElement("dd");
      if (value instanceof Node) dd.appendChild(value); else dd.textContent = value;
      dl.append(dt, dd);
    }
    if (dl.children.length) main.appendChild(dl);
  };

  // Comments are sometimes a source URL (archive.org downloads); make
  // those clickable.
  let comment = info.description;
  if (comment && /^https?:\/\/\S+$/.test(comment)) {
    const a = document.createElement("a");
    a.href = comment;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    a.textContent = comment;
    comment = a;
  }

  addList([
    ["Artist", info.artist],
    ["Album", info.album],
    ["Track", info.track_number],
    ["Genre", info.genre],
    ["Year", formatTrackDate(info.date)],
    ["Duration", info.duration],
    ["Comment", comment],
  ]);
  addList([
    ["Format", info.tech],
    ["Size", formatBytes(info.size_bytes)],
    ["URL", info.uri],
  ], "ti-file");

  body.appendChild(main);
  content.appendChild(body);
}

el("info-btn").addEventListener("click", openTrackInfo);

function applyTick(tick) {
  if (!ledBarBuilt) buildLedBar();

  // No track loaded / stopped -> "Nothing playing". Artist, album and
  // the tech line each blank out (and collapse via :empty in CSS) when
  // the file's tags or the media server don't supply them.
  const hasTrack = tick.connected && tick.title && tick.title !== "None";
  el("now-playing-title").textContent = !tick.connected
    ? "Renderer offline"
    : (hasTrack ? tick.title : "Nothing playing");
  el("np-artist").textContent = hasTrack ? (tick.artist || "") : "";
  el("np-album").textContent = hasTrack ? (tick.album || "") : "";
  el("np-tech").textContent = hasTrack ? (tick.tech || "") : "";
  setAlbumArt(hasTrack ? (tick.album_art_uri || null) : null);

  // Info button follows the strip: usable only while a track is shown.
  // An open popup is refreshed when the track changes, closed when
  // playback stops.
  el("info-btn").disabled = !hasTrack;
  const trackKey = hasTrack ? [tick.title, tick.artist, tick.album].join("\u0000") : null;
  if (trackKey !== tickTrackKey) {
    tickTrackKey = trackKey;
    const v = el("trackinfo");
    if (v) {
      if (trackKey) loadTrackInfo(v); else closeTrackInfo();
    }
  }

  el("position-code").textContent = tick.position || "00:00:00";
  el("duration-code").textContent = tick.duration || "00:00:00";
  el("transport-state").textContent = tick.connected ? (tick.transport_state || "UNKNOWN") : "OFFLINE";

  const cur = toSeconds(tick.position);
  const total = toSeconds(tick.duration);
  const pct = total > 0 ? cur / total : 0;
  const filledCount = Math.round(pct * LED_SEGMENTS);
  const segs = el("led-bar").children;
  for (let i = 0; i < segs.length; i++) {
    segs[i].classList.toggle("filled", i < filledCount);
  }

  const playing = tick.transport_state === "PLAYING" || tick.transport_state === "TRANSITIONING";
  el("playpause-btn").textContent = playing ? "\u23F8" : "\u25B6";

  // Re-render only when the marker actually changes, not every second.
  const marker = queueMarkerFromTick(tick);
  if (marker !== queueMarker) {
    queueMarker = marker;
    if (lastQueueSnapshot) renderQueue(lastQueueSnapshot);
  }

  setChip(
    "renderer",
    tick.connected,
    tick.connected ? el("renderer-value").dataset.name || "Connected" : "Offline"
  );
}

// ---------------------------------------------------------------------
// Overall status bootstrap
// ---------------------------------------------------------------------
async function refreshStatus() {
  try {
    const data = await apiGet("/api/status");

    if (data.server.connected) {
      const label = (data.server.friendly_name && data.server.friendly_name !== "None")
        ? data.server.friendly_name
        : new URL(data.server.desc_url).hostname;
      setChip("server", true, label);
    } else {
      setChip("server", false, "Not connected");
    }

    if (data.renderer.friendly_name) {
      el("renderer-value").dataset.name = data.renderer.friendly_name;
      setChip("renderer", data.renderer.connected, data.renderer.friendly_name);
    } else {
      setChip("renderer", false, "Not connected");
    }

    activePlaylistName = data.active_playlist || null;
    el("active-playlist-value").textContent = activePlaylistName || "Not set";

    renderQueue(data.queue);
    applyVolume(data.volume);
  } catch (e) {
    console.error("status refresh failed", e);
  }
}

// ---------------------------------------------------------------------
// Playlist save/load/active modal
// ---------------------------------------------------------------------
let modalMode = null; // "save" | "load" | "active"

function openModal(mode) {
  modalMode = mode;
  el("modal-title").textContent =
    mode === "save" ? "Save queue as playlist" :
    mode === "active" ? "Set active playlist" :
    "Load playlist";
  el("modal-input").value = "";
  el("modal-list").innerHTML = "";
  el("modal-backdrop").classList.remove("hidden");
  el("modal-input").focus();

  if (mode === "load" || mode === "active") {
    apiGet("/api/playlists").then((data) => {
      const listEl = el("modal-list");
      (data.playlists || []).forEach((name) => {
        const item = document.createElement("div");
        item.className = "item";
        item.textContent = name;
        item.addEventListener("click", () => { el("modal-input").value = name; });
        listEl.appendChild(item);
      });
    }).catch(() => {});
  }
}

function closeModal() {
  el("modal-backdrop").classList.add("hidden");
  modalMode = null;
}

el("playlist-save-btn").addEventListener("click", () => openModal("save"));
el("playlist-load-btn").addEventListener("click", () => openModal("load"));
el("active-playlist-chip").addEventListener("click", () => openModal("active"));
el("modal-cancel").addEventListener("click", closeModal);

el("modal-confirm").addEventListener("click", async () => {
  const name = el("modal-input").value.trim();
  if (!name) { closeModal(); return; }
  try {
    if (modalMode === "save") {
      await apiPost("/api/playlists/save", { name });
      toast(`Saved playlist "${name}".`);
    } else if (modalMode === "active") {
      await apiPost("/api/playlists/active", { name });
      toast(`Active playlist set to "${name}".`);
    } else {
      await apiPost("/api/playlists/load", { name });
      toast(`Loaded playlist "${name}".`);
    }
  } catch (e) {
    toast(e.message, true);
  }
  closeModal();
});

// ---------------------------------------------------------------------
// Active playlist chip + queue rows' "+" button
// ---------------------------------------------------------------------
let activePlaylistName = null;

function setActivePlaylist(name) {
  activePlaylistName = name || null;
  el("active-playlist-value").textContent = activePlaylistName || "Not set";
  // Re-render so every row's "+" button picks up the new enabled state.
  refreshQueue();
}

async function addToActivePlaylist(idx) {
  if (!activePlaylistName) return;
  try {
    const data = await apiPost("/api/playlists/add_track", { index: idx });
    if (data.added) {
      toast(`Added "${data.title}" to "${data.playlist}".`);
    } else {
      toast(`"${data.title}" is already in "${data.playlist}".`);
    }
  } catch (e) {
    toast(e.message, true);
  }
}



// ---------------------------------------------------------------------
// Live event stream
// ---------------------------------------------------------------------
let activeEventSource = null;

const STREAM_CHECK_INTERVAL_MS = 5000;
const STREAM_SILENT_MS = 40000;     // the server sends something at least every 15s
const STREAM_SUSPENDED_MS = 30000;
let lastStreamMessageAt = 0;
let lastVisibleCheckAt = Date.now();

function connectStream() {
  if (activeEventSource) activeEventSource.close();
  const src = new EventSource("/api/stream");
  activeEventSource = src;
  lastStreamMessageAt = Date.now();

  src.onmessage = (evt) => {
    lastStreamMessageAt = Date.now();
    let payload;
    try { payload = JSON.parse(evt.data); } catch (e) { return; }

    switch (payload.type) {
      case "log":
        appendLogLine(payload.data);
        break;
      case "queue_status":
        renderQueue(payload.data);
        break;
      case "playback_tick":
        applyTick(payload.data);
        break;
      case "now_playing":
        if (!payload.data.ok) {
          toast(`Could not play "${payload.data.title}" -- renderer may be offline.`, true);
        }
        break;
      case "renderer_volume":
        applyVolume(payload.data);
        break;
      case "renderer_status":
        el("renderer-value").dataset.name = payload.data.friendly_name || "Connected";
        setChip("renderer", payload.data.connected, payload.data.friendly_name || (payload.data.connected ? "Connected" : "Offline"));
        toast(
          payload.data.connected
            ? `Renderer "${payload.data.friendly_name}" is online.`
            : `Renderer "${payload.data.friendly_name}" went offline.`,
          !payload.data.connected
        );
        break;
      case "renderer_lost":
        // The backend has given up on the selected renderer after a
        // sustained stretch of unreachability (see state.py's
        // RENDERER_LOST_TIMEOUT_SECONDS) -- distinct from a brief
        // "renderer_status: offline" blip, which the app tolerates
        // quietly. Just clear the chip back to an unselected state and
        // leave it there; the browser may well be unattended when this
        // fires, so we deliberately do NOT pop the picker open -- the
        // person opens it themselves, from the chip, whenever they're
        // back and ready to choose a renderer.
        el("renderer-value").dataset.name = "";
        setChip("renderer", false, "Not connected");
        toast(`"${payload.data.friendly_name}" appears to be offline for good -- choose a renderer when ready.`, true);
        break;
      case "library_status":
        applyLibraryStatus(payload.data);
        if (payload.data.ready) revealApp();
        break;
      case "active_playlist":
        // Keeps every open tab's chip and "+" buttons in sync if the
        // active playlist is changed from elsewhere (this app has no
        // per-session state -- see state.py's module docstring).
        setActivePlaylist(payload.data.name);
        break;
      default:
        break;
    }
  };

  src.onerror = () => {
    // EventSource auto-reconnects; just note it in the console hint.
    el("console-hint").textContent = "stream reconnecting\u2026";
  };
  src.onopen = () => {
    el("console-hint").textContent = "";
    // Resync immediately on every (re)connection, not just the first one.
    // If the backend process was restarted while this tab was open, this
    // is what catches it even in the worst case -- the reconnect landing
    // *after* the new process already finished indexing, so no "not
    // ready"/"ready" events were ever seen by this tab to trigger a
    // reveal in the first place. checkLibraryStatus() is a harmless
    // no-op if nothing has actually changed.
    checkLibraryStatus();
    // Also resync general app status (queue, renderer, position) and the
    // console log. If the connection was dropped for a while -- e.g. a
    // mobile browser suspending a backgrounded tab -- any queue_status or
    // log events published during that gap are gone for good; there's no
    // replay for a reconnecting client. The "Now Playing" bar self-corrects
    // on its own (it's polled every second regardless of what changed),
    // but the queue panel and console only ever update in response to a
    // change event, so without this they can be left stale indefinitely.
    refreshStatus();
    resyncLogs();
  };
}

// Replaces a stream that can't be trusted any more; onopen then resyncs
// everything. EventSource's own reconnect isn't enough: it gives up for
// good after some errors, and doesn't notice a connection that died
// silently (e.g. while the computer slept).
//
// The check time deliberately doesn't advance while the tab is hidden, so
// a large gap means the tab was hidden or the computer was asleep. That
// forces a reconnect even if the stream still looks alive: the server
// drops the oldest events for a client that isn't reading, so what is
// still buffered may be out of date.
function checkStream() {
  if (document.visibilityState !== "visible") return;
  const now = Date.now();
  const suspended = now - lastVisibleCheckAt > STREAM_SUSPENDED_MS;
  lastVisibleCheckAt = now;
  if (
    suspended ||
    !activeEventSource ||
    activeEventSource.readyState === EventSource.CLOSED ||
    now - lastStreamMessageAt > STREAM_SILENT_MS
  ) {
    connectStream();
  }
}

// Explicitly close the SSE connection before the page is navigated away
// from -- otherwise it's left open indefinitely, since nothing else
// ever closes it. This is just good hygiene (don't leave a stream
// dangling once the page is gone) rather than a fix for anything
// specific: a "stuck on Connecting to the media server..." issue after
// Back-navigation was initially suspected to be caused by a lingering
// connection like this one, but turned out to be Firefox's Local
// Network Access feature misclassifying the page on session-history
// restores and blocking its requests outright (worked around via
// about:config's network.lna.skip-domains, not fixable from here).
// pagehide (not unload) fires in both the "really leaving" and "being
// frozen for bfcache" cases, and using it doesn't itself block bfcache
// eligibility the way an unload handler would.
window.addEventListener("pagehide", () => {
  if (activeEventSource) {
    activeEventSource.close();
    activeEventSource = null;
  }
});

// The counterpart to pagehide: a page restored from bfcache resumes with
// the stream closed above and doesn't run init() again.
window.addEventListener("pageshow", (e) => {
  if (e.persisted) checkStream();
});

// A tab returning to the foreground is the actual signal that matters
// for the "left the queue stale after a while backgrounded" case (e.g.
// iPad Safari, switching apps for a stretch while tracks keep playing) --
// more direct than relying on the SSE connection's own reconnect timing,
// since some mobile browsers can suspend JS execution for a backgrounded
// tab without necessarily tearing the connection down in a way this page
// notices promptly. refreshStatus() is cheap and safe to call redundantly.
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") {
    checkStream();
    refreshStatus();
    resyncLogs();
  }
});

// ---------------------------------------------------------------------
// Indexing overlay -- shown until the startup library crawl finishes
// (state.library_ready on the backend). Driven by an initial fetch plus
// live "library_status" SSE events, with a polling fallback in case the
// stream is slow to connect or an event gets missed.
// ---------------------------------------------------------------------
let libraryRevealed = false;
let libraryPollTimer = null;

function applyLibraryStatus(data) {
  const overlay = el("indexing-overlay");
  const card = overlay.querySelector(".indexing-card");

  const srv = data.server || {};
  if (srv.connected) {
    const label = (srv.friendly_name && srv.friendly_name !== "None")
      ? srv.friendly_name
      : (srv.desc_url ? new URL(srv.desc_url).hostname : "Connected");
    setChip("server", true, label);
  } else {
    setChip("server", false, "Not connected");
  }

  if (data.ready) {
    // Deliberately NOT hiding the overlay here -- revealApp() does that,
    // and only after the real content (refreshStatus/refreshBrowse) has
    // actually finished loading. Hiding it eagerly here would create a
    // brief window with the overlay gone but the browse panel still
    // empty, since those calls are async and haven't resolved yet.
    return;
  }

  // The backend is (re)indexing -- e.g. it just restarted while this tab
  // was already open and revealed. Un-latch so a subsequent "ready"
  // signal can properly re-trigger revealApp() instead of being silently
  // dropped by its one-shot guard, and make sure the poll fallback is
  // running in case the live SSE "ready" event lands before this tab's
  // stream reconnects (missing it entirely).
  libraryRevealed = false;
  startLibraryStatusPolling();

  overlay.classList.remove("hidden");

  if (data.error) {
    card.classList.add("error");
    el("indexing-title").textContent = "Configuration problem";
    el("indexing-detail").textContent = data.error;
    el("indexing-progress").textContent = "";
    return;
  }

  card.classList.remove("error");
  if (srv.connected) {
    el("indexing-title").textContent = "Indexing your library\u2026";
    el("indexing-detail").textContent = `Reading ${srv.friendly_name || "the media server"}\u2019s folder tree\u2026`;
    const p = data.progress || {};
    el("indexing-progress").textContent =
      `${p.folders_scanned || 0} folders scanned, ${p.tracks_found || 0} tracks found`;
  } else {
    el("indexing-title").textContent = "Starting up\u2026";
    el("indexing-detail").textContent = "Connecting to the media server\u2026";
    el("indexing-progress").textContent = "";
  }
}

async function checkLibraryStatus() {
  try {
    const data = await apiGet("/api/library_status");
    applyLibraryStatus(data);
    return data;
  } catch (e) {
    return null;
  }
}

async function revealApp() {
  if (libraryRevealed) return;
  libraryRevealed = true;
  if (libraryPollTimer) {
    clearInterval(libraryPollTimer);
    libraryPollTimer = null;
  }
  await refreshStatus();
  await refreshBrowse();
  // Only now -- content is actually loaded, so there's no gap between
  // the overlay disappearing and the real browse panel appearing.
  el("indexing-overlay").classList.add("hidden");
}

function startLibraryStatusPolling() {
  if (libraryPollTimer) return;
  libraryPollTimer = setInterval(async () => {
    const data = await checkLibraryStatus();
    if (data && data.ready) await revealApp();
  }, 1500);
}

// ---------------------------------------------------------------------
// Boot
// ---------------------------------------------------------------------
(async function init() {
  buildLedBar();
  await resyncLogs();

  // Safe to open immediately: /api/stream is reachable even while the
  // library is still indexing, so the console shows live crawl progress
  // and the "library_status" event can reveal the app as soon as it's
  // ready without waiting on the poll interval below.
  connectStream();
  setInterval(checkStream, STREAM_CHECK_INTERVAL_MS);

  const initial = await checkLibraryStatus();
  if (initial && initial.ready) {
    await revealApp();
  } else {
    startLibraryStatusPolling();
  }
})();

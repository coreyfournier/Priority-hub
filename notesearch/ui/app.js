// NoteSearch web UI: a small single-page app over /api/v1. No build step and no dependencies.
// Every piece of note text is inserted as text nodes (never as HTML), so note content cannot inject markup.
"use strict";

const API = "api/v1";

// Tables stack into cards on a phone (style.css): each cell gets its column's name, from the table's header row
function labelTableCells(root) {
  const tables = root.matches && root.matches("table.grid") ? [root] : root.querySelectorAll ? root.querySelectorAll("table.grid") : [];
  for (const t of tables) {
    const heads = [...t.querySelectorAll("thead th")].map(th => th.textContent.trim());
    if (!heads.length) continue;
    for (const tr of t.querySelectorAll("tbody tr")) {
      [...tr.children].forEach((td, i) => { if (heads[i] && !td.hasAttribute("data-label")) td.setAttribute("data-label", heads[i]); });
    }
  }
}
new MutationObserver(ms => { for (const m of ms) for (const n of m.addedNodes) if (n.nodeType === 1) labelTableCells(n); })
  .observe(document.documentElement, { childList: true, subtree: true });
// This page, on changes it makes: its live updates skip those (it has shown them already)
const CLIENT_ID = Math.random().toString(36).slice(2) + Date.now().toString(36);
const HUB = "/hub";  // the hub's routes, through the server (defined first: used by code that runs at load)

// Modules (notesearch/modules: code search, ...) bring their own scripts, loaded after this one, which add their pages,
// openers for what Ask cites and quick-search results here
const moduleViews = {}, sourceOpeners = {}, quickProviders = [];
const Hub = {
  view(name, fn) { moduleViews[name] = fn; },             // fn(params): draws the page #/name
  opener(type, fn) { sourceOpeners[type] = fn; },         // fn(source, label) -> a link for an Ask source of this type
  quickSearch(fn) { quickProviders.push(fn); },           // async fn(q) -> {label, items: [{target, title, detail}]}
};
const listPane = document.getElementById("list-pane");
const notePane = document.getElementById("note-pane");
const layout = document.getElementById("layout");
const STOP = new Set("a about an and are as at be by for from has have in is it of on or that the this to was were with".split(" "));

// ---------------------------------------------------------------- helpers

// replaceChildren skips empty parts (null, undefined, false) and flattens arrays, like h() below. The browser's own
// version writes null out as the text "null", and sections that don't apply are passed as null throughout.
for (const proto of [Element.prototype, DocumentFragment.prototype]) {
  const native = proto.replaceChildren;
  proto.replaceChildren = function (...kids) {
    return native.apply(this, kids.flat(Infinity).filter(k => k !== null && k !== undefined && k !== false));
  };
}

function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

// Behind the sign-in gate, a 401 means the sign-in ran out: load the page again, which goes through sign-in and comes
// back. At most once a minute, so a server that refuses for another reason doesn't reload in a loop.
function signedOut(res) {
  if (res.status !== 401) return;
  const last = Number(sessionStorage.getItem("signin-reload") || 0);
  if (Date.now() - last < 60000) return;
  sessionStorage.setItem("signin-reload", String(Date.now()));
  location.reload();
}

async function api(path, params) {
  const qs = params ? "?" + new URLSearchParams(Object.entries(params).filter(([, v]) => v !== "" && v != null)) : "";
  const res = await fetch(`${API}${path}${qs}`, { headers: { Accept: "application/json" } });
  signedOut(res);
  let body;
  try { body = await res.json(); } catch { body = {}; }
  if (!res.ok) throw Object.assign(new Error(body.error || `Request failed (${res.status})`), { status: res.status });
  return body;
}

// How times and dates are shown (Settings › Display; the same on every device)
let DISPLAY = { time: "12h", date: "short", slash: "on" };
const TIME_FORMATS = [["12h", "9:10 PM"], ["12h_pad", "09:10 PM"], ["24h", "21:10"]];
const DATE_FORMATS = [["short", "Sat, Dec 5, 2026"], ["medium", "Dec 5, 2026"], ["us", "12/5/2026"], ["eu", "5 Dec 2026"], ["iso", "2026-12-05"]];

function fmtDate(iso, withYear = true) {
  if (!iso) return "";
  const [y, m, d] = iso.split("-").map(Number);
  const dt = new Date(y, m - 1, d);
  const mon = dt.toLocaleDateString("en-US", { month: "short" });
  switch (DISPLAY.date) {
    case "medium": return `${mon} ${d}${withYear ? ", " + y : ""}`;
    case "us": return withYear ? `${m}/${d}/${y}` : `${m}/${d}`;
    case "eu": return `${d} ${mon}${withYear ? " " + y : ""}`;
    case "iso": return withYear ? iso.slice(0, 10) : iso.slice(5, 10);
    default: return dt.toLocaleDateString("en-US", { weekday: "short", month: "short", day: "numeric", ...(withYear ? { year: "numeric" } : {}) });
  }
}

// "HH:MM" (24-hour, as stored) in the chosen time format
function clock(hhmm) {
  const m = /^(\d{1,2}):(\d{2})/.exec(hhmm || "");
  if (!m) return hhmm || "";
  const hr = Number(m[1]), min = m[2];
  if (DISPLAY.time === "24h") return `${String(hr).padStart(2, "0")}:${min}`;
  const h12 = hr % 12 || 12;
  return `${DISPLAY.time === "12h_pad" ? String(h12).padStart(2, "0") : h12}:${min} ${hr < 12 ? "AM" : "PM"}`;
}

function fmtTime(when) {
  const d = when instanceof Date ? when : new Date(when);
  return clock(`${d.getHours()}:${String(d.getMinutes()).padStart(2, "0")}`);
}

// a moment (epoch seconds, or a date string) as date and time in the chosen formats
function fmtDateTime(when) {
  if (when === null || when === undefined || when === "") return "";
  const d = typeof when === "number" ? new Date(when * 1000) : new Date(when);
  if (isNaN(d)) return String(when);
  return `${fmtDate(isoDay(d), d.getFullYear() !== new Date().getFullYear() || DISPLAY.date === "us" || DISPLAY.date === "iso")} ${fmtTime(d)}`;
}

function isoDay(dt) {
  return `${dt.getFullYear()}-${String(dt.getMonth() + 1).padStart(2, "0")}-${String(dt.getDate()).padStart(2, "0")}`;
}

function kindLabel(kind) {
  return { note: "note", one_on_one: "1:1", todo: "to-do", email: "email", chat: "Teams chat", meeting: "meeting",
    transcript: "transcript", page: "Confluence", work_item: "work item", pull_request: "pull request",
    document: "document", ai_document: "Ask document", action_note: "Focus note" }[kind] || kind;
}

function terms(query) {
  return (query || "").toLowerCase().match(/[\w']+/g)?.filter(w => w.length > 2 && !STOP.has(w)) || [];
}

// Make one-line extracts readable: checkboxes as symbols, image markers as a short label, no "(url)" repeats
function tidy(text) {
  return text
    .replace(/(^|\s)\|?(\s*:?-{3,}:?\s*\|)+\s*:?-{0,}:?\s*(?=\s|$)/g, "$1")     // a table's |---|---| line
    .replace(/\s*\|\s*\|\s*/g, " · ").replace(/(^|\n)\s*\|\s*|\s*\|\s*($|\n)/g, "$1$2").replace(/\s\|\s/g, " · ")  // cells
    .replace(/(^|\n)\s*#{1,6}\s+/g, "$1")                                       // heading marks
    .replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, "$1 $2")                    // [label](url)
    .replace(/\\([\\`*_{}\[\]()#+\-.!|~>])/g, "$1")                              // \-escapes
    .replace(/\[image:[^\]]*(\]|$)/g, "[image]")
    .replace(/\[x\]\s*/g, "☑ ").replace(/\[ \]\s*/g, "☐ ")
    .replace(/(https?:\/\/\S+) \(\1\)/g, "$1");
}

// Text with **marked** words (search snippets) -> nodes with <mark>
function marked(text) {
  // a URL can contain marked words, so mark-up is dropped inside URLs before splitting
  const t = tidy(text).replace(/https?:\/\/[^\s<>"')\]]+/g, u => u.replace(/\*\*/g, ""));
  return t.split(/\*\*(.+?)\*\*/g).flatMap((part, i) => i % 2 ? [h("mark", null, part)] : inline(part));
}

// Plain text -> nodes with clickable http(s) links and highlighted search words
function inline(text, highlight) {
  const nodes = [];
  const urlRe = /https?:\/\/[^\s<>"')\]]+/g;
  let last = 0, m;
  while ((m = urlRe.exec(text))) {
    nodes.push(...hl(text.slice(last, m.index), highlight));
    const url = m[0].replace(/[.,;:]+$/, "");
    nodes.push(h("a", { href: url, target: "_blank", rel: "noopener noreferrer", onclick: e => e.stopPropagation() }, url));
    last = m.index + url.length;
  }
  nodes.push(...hl(text.slice(last), highlight));
  return nodes;
}

function hl(text, words) {
  if (!text || !words || !words.length) return [text];
  const re = new RegExp(`\\b(${words.map(w => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")})\\w*`, "gi");
  return text.split(re).map((part, i) => (i % 2 ? h("mark", null, part) : part)).filter(p => p !== "");
}

// ---------------------------------------------------------------- sensitive content
// Notes, chats and mail that may be sensitive (HR matters, layoffs, someone's pay or health, legal, credentials) are blurred until
// you click them, so they don't show on a shared screen. Which ones: GET /sensitive (the enricher's check and your own
// marks, from the search index). What you show stays shown until the page reloads.

let SENS = {}, SENS_CLEARED = new Set(), SENS_PREFIX = "";
const SENS_LOCAL = new Map();  // your marks from this page, until the index has them: doc id -> {mark, at}
const sensShown = new Set();   // doc ids you chose to show
const SENS_LABEL = { hr: "HR / personnel", layoffs: "Layoffs / reorg", pay: "Pay", health: "Health / personal", legal: "Legal",
  credentials: "Credentials", unsure: "May be sensitive", unchecked: "Not checked yet", marked: "Marked by you" };

async function loadSensitive() {
  try {
    const [r, m] = await Promise.all([api("/sensitive"), me()]);
    const before = JSON.stringify([SENS, [...SENS_CLEARED]]);
    const uid = ((m || {}).user || {}).id;
    SENS_PREFIX = uid && uid !== 1 ? `u${uid}.` : "";
    SENS = r.docs || {};
    SENS_CLEARED = new Set(r.cleared || []);
    for (const [id, l] of SENS_LOCAL) {  // the index catches up within a few minutes
      const applied = l.mark === "sensitive" ? SENS[id] && SENS[id].by === "you" : l.mark === "clear" ? SENS_CLEARED.has(id) : !SENS_CLEARED.has(id) && !(SENS[id] && SENS[id].by === "you");
      if (applied || Date.now() - l.at > 600000) SENS_LOCAL.delete(id);
    }
    return before !== JSON.stringify([SENS, [...SENS_CLEARED]]);
  } catch { return false; }
}

// The sensitivity of a document (null: none), your marks from this page first
function sensInfo(id) {
  if (!id) return null;
  const l = SENS_LOCAL.get(id);
  if (l) return l.mark === "sensitive" ? { category: "marked", reason: "", by: "you" }
    : l.mark === "clear" ? null : SENS[id] && SENS[id].by !== "you" ? SENS[id] : null;
  return SENS[id] || null;
}
function sensitiveOf(ids) {
  for (const id of [ids].flat()) { const info = sensInfo(id); if (info) return { id, info }; }
  return null;
}
const hubNoteDocId = id => `${SENS_PREFIX}hub:${id}`;

// content, blurred with a "show" button when any of ids is sensitive and not shown yet (inline: for a title in a line)
// quiet: blurred with no button of its own, for the names around an item (sender, people, reasons); the item's
// one "show" shows them too
function veil(content, ids, inlineVeil = false, quiet = false) {
  const hit = sensitiveOf(ids);
  if (!hit || sensShown.has(hit.id)) {
    if (!Array.isArray(content)) return content;
    const frag = document.createDocumentFragment();  // a list stays one thing to put in a page
    frag.append(...content.flat().filter(c => c !== null && c !== undefined && c !== false).map(c => c instanceof Node ? c : String(c)));
    return frag;
  }
  const tag = inlineVeil ? "span" : "div";
  const inner = h(tag, { class: "veil-content", inert: true, "aria-hidden": "true" }, content);
  const label = SENS_LABEL[hit.info.category] || "May be sensitive";
  if (quiet) return h(tag, { class: "veil quiet" + (inlineVeil ? " inline" : ""), "data-sens": hit.id }, inner);
  return h(tag, { class: "veil" + (inlineVeil ? " inline" : ""), "data-sens": hit.id }, inner,
    h("button", { class: "veil-btn", type: "button", title: "Hidden because it may be sensitive. Click to show it.",
      onclick: e => { e.preventDefault(); e.stopPropagation(); showSensitive(hit.id); } }, "🔒 ", label, inlineVeil ? "" : " · show"));
}
function showSensitive(id) {
  sensShown.add(id);
  document.querySelectorAll(`.veil[data-sens="${CSS.escape(id)}"]`).forEach(v => v.replaceWith(...v.querySelector(".veil-content").childNodes));
  document.querySelectorAll(`.sens-bar[data-sens="${CSS.escape(id)}"]`).forEach(b => b.replaceWith(sensBar(id, b.redraw)));  // now with why, and Hide
}

// Your say on a document: a line in the note view to mark it sensitive or not, or undo that
function sensBar(id, redraw) {
  const bar = sensBarOf(id, redraw);
  bar.dataset.sens = id;
  bar.redraw = redraw;
  return bar;
}
// Why it was flagged: the model's few words can say a lot ("criticism of staff performance"), so they show only
// while you hold them open, and close again on their own after 15 s
function whyBtn(reason) {
  const out = h("span", { class: "sens-why" });
  const closed = () => out.replaceChildren(h("button", { class: "linkish small", type: "button", title: "Show why it was flagged",
    onclick: e => { e.stopPropagation(); open(); } }, "Why?"));
  let timer = null;
  const open = () => {
    out.replaceChildren(h("span", { class: "muted" }, reason), " ",
      h("button", { class: "linkish small", type: "button", onclick: e => { e.stopPropagation(); clearTimeout(timer); closed(); } }, "Hide why"));
    clearTimeout(timer);
    timer = setTimeout(() => { if (document.body.contains(out)) closed(); }, 15000);
  };
  closed();
  return out;
}

function sensBarOf(id, redraw) {
  const info = sensInfo(id);
  const local = SENS_LOCAL.get(id);
  const cleared = local ? local.mark === "clear" : SENS_CLEARED.has(id);
  const mark = async m => {
    try {
      await send("PUT", `${HUB}/sensitivity`, { doc_id: id, mark: m });
      SENS_LOCAL.set(id, { mark: m, at: Date.now() });
      if (m === "sensitive") sensShown.delete(id);
      redraw();
    } catch (err) { alert(err.message); }
  };
  const btn = (label, m, title) => h("button", { class: "linkish small", type: "button", title, onclick: () => mark(m) }, label);
  if (info && info.by === "you") return h("div", { class: "sens-bar" }, "🔒 You marked this sensitive · ", btn("Undo", "auto", "Let the automatic check decide again"));
  if (info) return h("div", { class: "sens-bar" }, `🔒 May be sensitive: ${SENS_LABEL[info.category] || info.category}`,
    info.reason ? [" · ", whyBtn(info.reason)] : null, " · ",
    btn("Not sensitive", "clear", "Never blur this one"),
    sensShown.has(id) ? [" · ", h("button", { class: "linkish small", type: "button", title: "Blur it again",
      onclick: () => { sensShown.delete(id); redraw(); } }, "Hide")] : null);
  if (cleared) return h("div", { class: "sens-bar muted" }, "You marked this not sensitive · ", btn("Undo", "auto", "Let the automatic check decide again"));
  return h("div", { class: "sens-bar muted" }, btn("Mark sensitive", "sensitive", "Blur this note until clicked, everywhere it shows"));
}

function loading(el, text = "Loading…") { el.replaceChildren(h("div", { class: "loading" }, text)); }
function failed(el, err) {
  el.replaceChildren(h("div", { class: "error" }, err.message || String(err),
    unreachable(err) && route().view !== "notes"
      ? h("div", { class: "small" }, "Notes still work without the server: ", h("a", { href: "#/notes" }, "open Notes ›")) : null));
}
// the server or the network didn't answer (rather than saying no): worth trying again later
function unreachable(err) { return err instanceof TypeError || [502, 503, 504].includes(err && err.status); }

// ---------------------------------------------------------------- routing
// #/<view>?<params>; the "note" and "s" params open a note (and section) in the reading pane on any view.

function route() {
  const raw = location.hash.replace(/^#\/?/, "");
  const [view, qs] = raw.split("?");
  return { view: view || "today", params: new URLSearchParams(qs || "") };
}

function go(view, params, replace = false) {
  const p = new URLSearchParams(Object.entries(params).filter(([, v]) => v !== "" && v != null && v !== false));
  const hash = `#/${view}${p.toString() ? "?" + p : ""}`;
  if (replace) history.replaceState(null, "", hash), render();
  else location.hash = hash;
}

function withParams(changes) {
  const { view, params } = route();
  const p = Object.fromEntries(params);
  for (const [k, v] of Object.entries(changes)) {
    if (v === null || v === undefined || v === "") delete p[k]; else p[k] = v;
  }
  return { view, p };
}

// A note's own address: what its link opens in a new tab or window (beside the search that found it)
const noteHref = (noteId, sectionId, q) => `#/search?${new URLSearchParams({ ...(q ? { q } : {}), note: noteId, ...(sectionId ? { s: sectionId } : {}) })}`;
const newTab = e => e.ctrlKey || e.metaKey || e.shiftKey || e.button === 1;  // leave the click to the browser

// What was searched for and opened last, for the quick search; on this device only
function recall() {
  try { const r = JSON.parse(localStorage.getItem("quickRecent") || "{}"); return { q: r.q || [], note: r.note || [] }; } catch { return { q: [], note: [] }; }
}
function remember(kind, x) {
  const r = recall(), key = kind === "q" ? "q" : "id";
  if (!x[key]) return;
  r[kind] = [x, ...r[kind].filter(y => y[key] !== x[key])].slice(0, 5);
  try { localStorage.setItem("quickRecent", JSON.stringify(r)); } catch { /* storage is full or off */ }
}

function openNote(noteId, sectionId) {
  const { view, p } = withParams({ note: noteId, s: sectionId || null });
  go(view, p);
}

// An item opened in the reading pane without changing the address (a Focus item, an Ask source, review context,
// a code file) adds a step to the browser history, so Back closes it rather than leaving the page.
let peekOpen = false;
function openPeek() {
  if (!peekOpen) { history.pushState({ peek: true }, "", location.href); peekOpen = true; }
}
function hidePane() {
  notePane.hidden = true;
  layout.classList.remove("reading");
  document.querySelectorAll(".prio.selected").forEach(x => x.classList.remove("selected"));
}
window.addEventListener("popstate", () => { if (peekOpen) { peekOpen = false; hidePane(); } });

function closeNote() {
  if (!route().params.get("note")) {
    // opened directly, not through the address: step back over the history entry it added (that hides it)
    if (peekOpen) return history.back();
    return hidePane();
  }
  const { view, p } = withParams({ note: null, s: null });
  go(view, p);
}

// ---------------------------------------------------------------- menu (the ☰ drawer)

const drawer = document.getElementById("drawer");
const scrim = document.getElementById("scrim");
const menuBtn = document.getElementById("menu-btn");

// The menu's items with the group each is under, e.g. { name: "AI models", group: "Settings", href, el }
const menuItems = () => {
  let group = "";
  return [...drawer.children].flatMap(el => el.classList.contains("drawer-group") ? (group = el.textContent.trim(), [])
    : el.matches("a[data-view]") ? [{ el, href: el.getAttribute("href"), name: el.firstChild.textContent.trim(), group }] : []);
};
// Items whose name or group has a word starting with each typed word ("ai" finds AI models, "set" every Settings
// item), best first: the name starts with what was typed, then a word of the name does, then only the group matched.
function menuMatch(q) {
  const typed = q.toLowerCase().split(/\s+/).filter(Boolean), all = menuItems();
  if (!typed.length) return all;
  const starts = (text, w) => text.toLowerCase().split(/[\s-]+/).some(t => t.startsWith(w));
  const rank = x => !typed.every(w => starts(`${x.name} ${x.group}`, w)) ? -1
    : x.name.toLowerCase().startsWith(typed.join(" ")) ? 0 : starts(x.name, typed[0]) ? 1 : 2;
  return all.map(x => [rank(x), x]).filter(([r]) => r >= 0).sort((a, b) => a[0] - b[0]).map(([, x]) => x);
}

const menuFilter = document.getElementById("menu-filter"), menuNone = document.getElementById("menu-none");
// hide what doesn't match, and the group names left with nothing under them; Enter opens the outlined one
function filterMenu() {
  const q = menuFilter.value.trim(), hits = menuMatch(q), shown = new Set(hits.map(x => x.el));
  let head = null, any = false;
  for (const el of drawer.children) {
    if (el.classList.contains("drawer-group")) { if (head) head.hidden = !any; head = el; any = false; }
    else if (el.matches("a[data-view]")) { el.hidden = !shown.has(el); any ||= !el.hidden; el.classList.toggle("picked", !!q && el === hits[0]?.el); }
  }
  if (head) head.hidden = !any;
  menuNone.hidden = hits.length > 0;
}
const menuLinks = () => [...drawer.querySelectorAll("a[data-view]:not([hidden])")];
menuFilter.addEventListener("input", filterMenu);
menuFilter.addEventListener("keydown", e => {
  if (e.key === "Enter") { e.preventDefault(); (drawer.querySelector("a.picked") || (menuLinks().length === 1 ? menuLinks()[0] : null))?.click(); }
  else if (e.key === "ArrowDown") { e.preventDefault(); menuLinks()[0]?.focus(); }
  else if (e.key === "Escape" && menuFilter.value) { e.stopPropagation(); menuFilter.value = ""; filterMenu(); }
});
drawer.addEventListener("keydown", e => {
  if (e.target === menuFilter) return;
  const links = menuLinks(), i = links.indexOf(e.target);
  if (i >= 0 && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
    e.preventDefault();
    (e.key === "ArrowUp" && i === 0 ? menuFilter : links[(i + (e.key === "ArrowDown" ? 1 : -1) + links.length) % links.length]).focus();
  } else if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey && e.key !== " ") menuFilter.focus();  // typing on a link goes to the filter
});

// find: the filter takes the keys (the shortcut); otherwise the open page's item does (a click or tap, so no phone keyboard)
function setMenu(open, find = false) {
  drawer.hidden = scrim.hidden = !open;
  document.body.classList.toggle("menu-open", open);
  menuBtn.setAttribute("aria-expanded", String(open));
  if (!open && menuFilter.value) { menuFilter.value = ""; filterMenu(); }
  if (open) (find ? menuFilter : drawer.querySelector("a.active") || drawer.querySelector("a"))?.focus();
  else if (drawer.contains(document.activeElement)) menuBtn.focus();
}
menuBtn.addEventListener("click", () => setMenu(drawer.hidden));
document.getElementById("menu-close").addEventListener("click", () => setMenu(false));
scrim.addEventListener("click", () => setMenu(false));
drawer.addEventListener("click", e => { if (e.target.closest("a")) setMenu(false); });

function markMenu(view, params, key) {
  const section = params.get("section") || "sources";
  let current = null;
  drawer.querySelectorAll("a[data-view]").forEach(a => {
    const on = a.dataset.view === view && (!a.dataset.section || a.dataset.section === section);
    a.classList.toggle("active", on);
    if (on) current = a;
  });
  let name = current ? current.childNodes[0].textContent.trim() : "", href = current ? current.getAttribute("href") : "";
  if (!name && view === "admin") [name, href] = [(ADMIN_SECTIONS.find(([k]) => k === section) || [, "Settings"])[1], `#/admin?section=${section}`];
  crumbBase = [view === "admin" ? ["Settings", "#/admin"] : null, name ? [name, href] : null].filter(Boolean);
  if (key !== crumbKey) { crumbKey = key; crumbOpen = ""; }  // a new page: what the last one had open goes
  drawCrumbs();
}

// Where you are, in the top bar: Priority Hub › Settings › AI models, or Priority Hub › Notes › the note's title. The
// menu gives the page; a page names what it has open (a note, a PR, a document) with crumb(text).
let crumbKey = null, crumbBase = [], crumbOpen = "";
function crumb(text) { crumbOpen = text || ""; drawCrumbs(); }
function drawCrumbs() {
  const parts = [...crumbBase, crumbOpen ? [crumbOpen, null] : null].filter(Boolean);
  document.getElementById("crumbs").replaceChildren(...parts.map(([label, href], i) => i === parts.length - 1
    ? h("span", { class: "crumb here", "aria-current": "page", title: label }, label)
    : h("a", { class: "crumb", href }, label)));
  document.title = [...parts.map(p => p[0]).reverse(), "Priority Hub"].join(" · ");
}

let lastListKey = null;
// A quiet refresh (after an action on the page): the page stays as it is while the new one is built off-screen, then
// the new one replaces it at the same scroll position: no "Loading…" and no jump to the top.
let quietNext = false, pendingMount = null, renderSeq = 0;
function mount(el) {
  if (quietNext) { quietNext = false; pendingMount = el; return; }
  pendingMount = null;
  listPane.replaceChildren(el);
}
function refresh() { quietNext = true; lastListKey = null; render(); }
let lastNoteKey = null;

function render() {
  const { view, params } = route();
  // moved to another page while an item was open: close it, and forget its history step
  if (peekOpen && !(history.state && history.state.peek)) { peekOpen = false; if (!params.get("note")) hidePane(); }
  const listParams = new URLSearchParams(params);
  listParams.delete("note"); listParams.delete("s");
  const listKey = `${view}?${listParams}`;
  markMenu(view, params, listKey);
  if (listKey !== lastListKey) {
    lastListKey = listKey;
    if (view !== "notes") window.onbeforeunload = null;
    const views = { today: viewToday, search: viewSearch, todos: viewTodos, browse: viewBrowse, people: viewPeople, admin: viewAdmin, notes: viewNotes, reviews: viewReviews, focus: viewFocus, ask: viewAsk, metrics: viewMetrics, time: viewMetrics, documents: viewDocuments, ...moduleViews };
    const seq = ++renderSeq, quiet = quietNext;
    if (!quiet) pendingMount = null;
    const keep = { top: listPane.scrollTop, y: window.scrollY };
    const done = (views[view] || viewSearch)(listParams);
    if (quiet) Promise.resolve(done).catch(() => {}).finally(() => {
      quietNext = false;
      const el = pendingMount; pendingMount = null;
      if (!el || seq !== renderSeq) return;  // moved on meanwhile: that page wins
      listPane.replaceChildren(el);
      listPane.scrollTop = keep.top; window.scrollTo(0, keep.y);
    });
  }
  const noteKey = params.get("note") ? `${params.get("note")}|${params.get("s") || ""}|${params.get("q") || ""}` : "";
  if (noteKey !== lastNoteKey) {
    const sameNote = lastNoteKey && noteKey && lastNoteKey.split("|")[0] === noteKey.split("|")[0]
      && lastNoteKey.split("|")[2] === noteKey.split("|")[2];
    lastNoteKey = noteKey;
    if (!noteKey) {
      notePane.hidden = true;
      layout.classList.remove("reading");
    } else if (sameNote) {
      scrollToSection(params.get("s"));
    } else {
      showNote(params.get("note"), params.get("s"), params.get("q"));
    }
  }
  document.querySelectorAll(".card[data-sid], .todo[data-sid]").forEach(c =>
    c.classList.toggle("selected", !!params.get("note") && c.dataset.sid === (params.get("s") || "")));
}

// ---------------------------------------------------------------- search

let peopleCache = null, notebookCache = null;
async function lookups() {
  if (!peopleCache) {
    [peopleCache, notebookCache] = await Promise.all([
      api("/people").then(r => r.people).catch(() => []),
      api("/notebooks").then(r => r.notebooks).catch(() => []),
    ]);
  }
  return { people: peopleCache, notebooks: notebookCache };
}

// Search runs as you type: which box had the cursor, so the re-drawn page puts it back
let searchCaret = null;

async function viewSearch(params) {
  const q = params.get("q") || "";
  crumb(q ? `“${q}”` : "");
  const f = {
    person: params.get("person") || "", notebook: params.get("notebook") || "",
    after: params.get("after") || "", before: params.get("before") || "", kind: params.get("kind") || "",
    thread: params.get("thread") || "",
  };
  const chat = params.get("chat") || "this chat";  // the thread's name, for the chip
  const { people, notebooks } = await lookups();

  const input = h("input", { type: "search", name: "q", value: q, placeholder: "Search your notes…  (words, \"exact phrase\", name)", autocomplete: "off", "aria-label": "Search" });
  const sel = (name, options, value) => h("select", { name },
    options.map(([v, label]) => h("option", { value: v, selected: v === value }, label)));
  const form = h("form", { class: "search-form", onsubmit: e => {
      e.preventDefault();
      const data = Object.fromEntries(new FormData(form));
      go("search", data);
    } },
    h("div", { class: "searchbar" }, input, h("button", { class: "btn primary", type: "submit" }, "Search")),
    h("div", { class: "filters" },
      h("label", null, "Person", h("input", { name: "person", list: "people-list", value: f.person, placeholder: "Anyone" })),
      h("datalist", { id: "people-list" }, people.map(p => h("option", { value: p.name }))),
      h("label", null, "Notebook", sel("notebook", [["", "All notebooks"], ...notebooks.map(n => [n.name, `${n.name} (${n.notes})`])], f.notebook)),
      h("label", null, "From", h("input", { type: "date", name: "after", value: f.after })),
      h("label", null, "Before", h("input", { type: "date", name: "before", value: f.before })),
      h("label", null, "Kind", sel("kind", [["", "Any"], ["note", "Note"], ["one_on_one", "1:1"], ["todo", "To-do"], ["email", "Email"], ["meeting", "Meeting"], ["chat", "Teams chat"], ["transcript", "Transcript"], ["page", "Confluence"], ["work_item", "Work item"], ["pull_request", "Pull request"], ["document", "Document"]], f.kind)),
      Object.values(f).some(Boolean) ? h("a", { class: "clear", href: `#/search${q ? "?q=" + encodeURIComponent(q) : ""}` }, "Clear filters") : null,
    ),
    f.thread ? h("div", { class: "filters" },
      h("input", { type: "hidden", name: "thread", value: f.thread }), h("input", { type: "hidden", name: "chat", value: chat }),
      h("span", { class: "chip", title: "Only this conversation, all its days" }, `In chat: ${chat} `,
        h("button", { type: "button", class: "chip-x", title: "Search everything again", "aria-label": "Remove the chat filter",
          onclick: () => go("search", Object.fromEntries(Object.entries({ q, ...f, thread: "" }).filter(([, v]) => v))) }, "×"))) : null);
  form.querySelectorAll("select, input[type=date]").forEach(el => el.addEventListener("change", () => form.requestSubmit()));
  // typing searches after a short pause (in place of the current page in history, so Back isn't one step per word);
  // Enter or the button still searches at once
  let typing;
  form.addEventListener("input", e => {
    if (e.target.type === "date" || e.target.tagName === "SELECT" || e.isComposing) return;
    clearTimeout(typing);
    typing = setTimeout(() => {
      const data = Object.fromEntries(new FormData(form));
      const words = (data.q || "").trim();
      if (words.length === 1) return;  // one letter matches nearly everything
      if (words === q && (data.person || "") === f.person) return;
      searchCaret = { name: e.target.name, start: e.target.selectionStart, end: e.target.selectionEnd };
      go("search", data, true);
    }, 350);
  });
  const results = h("div", { class: "results-wrap" });
  mount(h("div", { class: "list-inner" }, form, results));
  if (searchCaret) {
    const box = form.elements[searchCaret.name];
    if (box) { box.focus(); try { box.setSelectionRange(searchCaret.start, searchCaret.end); } catch { /* not a text box */ } }
    searchCaret = null;
  }
  if (!q && !Object.values(f).some(Boolean)) {
    if (document.activeElement !== form.elements.person) input.focus();
    return showRecent(results, "Recently changed notes");
  }

  let offset = 0;
  const list = h("ul", { class: "results" });
  const more = h("div", { class: "more" });
  loading(results, "Searching…");
  async function page() {
    const r = await api("/search", { q, ...f, limit: 20, offset, facets: offset === 0 ? 1 : "" });
    if (offset === 0) {
      results.replaceChildren(
        h("div", { class: "summary-line" }, r.results.length
          ? `${r.total} matching section${r.total === 1 ? "" : "s"}${r.more ? ", best first" : ""}` : ""),
        searchFacets(r.facets, q, f), list, more);
      if (!r.results.length) results.replaceChildren(h("div", { class: "empty" }, "No sections matched. Try fewer or different words, or only filters."));
    }
    const words = terms(q);
    for (const hit of r.results) list.append(resultCard(hit, words, q, !!f.thread));
    more.replaceChildren(r.more ? h("button", { class: "btn", onclick: async e => {
      e.target.disabled = true; offset += 20; await page().catch(err => failed(more, err));
    } }, "Load more") : "");
    render();
  }
  await page().catch(err => failed(results, err));
}

// A chat is stored one document per day, titled "<chat> (YYYY-MM-DD)": its name without the day
const chatName = title => (title || "").replace(/\s*\(\d{4}-\d\d-\d\d\)$/, "");

// Search one conversation (a chat's thread): all its days, and nothing else
function searchChatButton(thread, title, q) {
  return h("button", { class: "chip", type: "button", title: "Search only this conversation, across all its days",
    onclick: e => { e.stopPropagation(); go("search", Object.fromEntries(Object.entries({ q: q || "", thread, chat: chatName(title) }).filter(([, v]) => v))); } },
    "Search this chat");
}

// Facet counts under the summary: each value narrows the search to it; the chosen one, clicked again, clears it
function searchFacets(facets, q, f) {
  if (!facets) return null;
  const go2 = changes => go("search", Object.fromEntries(Object.entries({ q, ...f, ...changes }).filter(([, v]) => v)));
  const monthRange = m => {
    const [y, mo] = m.split("-").map(Number);
    const next = mo === 12 ? `${y + 1}-01` : `${y}-${String(mo + 1).padStart(2, "0")}`;
    return { after: `${m}-01`, before: `${next}-01` };
  };
  const groups = [
    ["Kind", facets.kind, v => kindLabel(v), v => f.kind === v, v => ({ kind: f.kind === v ? "" : v })],
    ["Person", facets.person, v => v, v => f.person === v, v => ({ person: f.person === v ? "" : v })],
    ["Notebook", facets.notebook, v => v, v => f.notebook === v, v => ({ notebook: f.notebook === v ? "" : v })],
    ["Month", facets.month, v => new Date(`${v}-15`).toLocaleDateString(undefined, { month: "short", year: "numeric" }),
     v => f.after === `${v}-01` && f.before === monthRange(v).before,
     v => (f.after === `${v}-01` ? { after: "", before: "" } : monthRange(v))],
  ].filter(([, vals]) => vals && vals.length);
  if (!groups.length) return null;
  return h("div", { class: "facets" }, groups.map(([label, vals, show, on, pick]) => h("div", { class: "facet-group" },
    h("span", { class: "facet-label" }, label),
    vals.slice(0, 8).map(([v, n]) => h("button", { type: "button", class: "chip" + (on(v) ? " active" : ""),
      title: on(v) ? "Show all again" : `Only ${show(v)}`, onclick: () => go2(pick(v)) }, `${show(v)} `, h("span", { class: "count" }, n))))));
}

function resultCard(hit, words, q, inThread) {
  const badges = [];
  if (hit.match === "related meaning") badges.push(h("span", { class: "badge meaning", title: "Matched by meaning, not exact words" }, "related"));
  if (hit.match === "close spelling") badges.push(h("span", { class: "badge", title: "Matched a close spelling" }, "close spelling"));
  return h("li", { class: "card", "data-sid": hit.section_id, tabindex: 0,
      onclick: e => { if (!newTab(e)) openNote(hit.note_id, hit.section_id); },
      onkeydown: e => { if (e.key === "Enter" && e.target === e.currentTarget) openNote(hit.note_id, hit.section_id); } },
    h("div", { class: "card-title" }, veil([h("a", { class: "card-link", href: noteHref(hit.note_id, hit.section_id, q), onclick: e => { if (!newTab(e)) e.preventDefault(); } },
      hit.title || "(untitled)", hit.heading ? h("span", { class: "heading" }, ` › ${hit.heading}`) : "")], hit.note_id, true)),
    h("div", { class: "meta" },
      h("span", null, fmtDate(hit.date)), h("span", null, hit.notebook || "No notebook"),
      hit.kind !== "note" ? h("span", { class: "badge" }, kindLabel(hit.kind)) : null, ...badges,
      hit.more_parts ? h("span", null, `+${hit.more_parts} more part${hit.more_parts > 1 ? "s" : ""}`) : null,
      hit.thread && !inThread ? searchChatButton(hit.thread, hit.title, q) : null),
    veil([hit.snippet ? h("div", { class: "snippet" },
      hit.snippet_source === "enrichment" ? h("span", { class: "badge", title: "The words matched text read from an image or a linked page" }, "in image / link") : null,
      hit.snippet_source === "enrichment" ? " " : null,
      marked(hit.snippet)) : null,
    hit.people.length ? h("div", { class: "meta" }, hit.people.map(p => personChip(p))) : null,
    hit.summary ? h("div", { class: "ai-summary", title: madeBy(hit.summary_model) },
      hit.summary.length > 240 ? hit.summary.slice(0, 240) + "…" : hit.summary) : null], hit.note_id),
  );
}

function personChip(name) {
  return h("button", { class: "chip", type: "button", title: `Search notes involving ${name}`,
    onclick: e => { e.stopPropagation(); go("search", { person: name }); } }, name);
}

async function showRecent(el, title) {
  loading(el);
  try {
    const r = await api("/notes/recent", { limit: 20 });
    el.replaceChildren(h("div", { class: "panel-title" }, title),
      h("ul", { class: "results" }, r.notes.map(n => h("li", { class: "card", tabindex: 0, onclick: () => openNote(n.note_id) },
        h("div", { class: "card-title" }, veil(n.title || "(untitled)", n.note_id, true)),
        h("div", { class: "meta" }, h("span", null, fmtDate(n.date)), h("span", null, n.notebook || "No notebook"),
          n.kind !== "note" ? h("span", { class: "badge" }, kindLabel(n.kind)) : null,
          h("span", null, `changed ${n.modified}`)),
        n.preview ? veil(h("div", { class: "snippet" }, tidy(n.preview)), n.note_id) : null))));
  } catch (err) { failed(el, err); }
}

// ---------------------------------------------------------------- note reader

const IMAGE_RE = /\[image: (.*?), attachment_id=([\w\-]+)\]/g;
const BOX_START = /^\s*(?:- )?\[( |x)\]\s*(.*)$/;
const BOX_END = /^(.*?)\s*\[( |x)\]\s*$/;

async function showNote(noteId, sectionId, query) {
  if (!route().params.get("note")) openPeek();
  notePane.hidden = false;
  layout.classList.add("reading");
  loading(notePane);
  let n;
  try { n = await api(`/notes/${encodeURIComponent(noteId)}`); }
  catch (err) { return notePane.replaceChildren(closeBar(), h("div", { class: "error" }, err.message)); }
  remember("note", { id: noteId, s: sectionId || "", title: n.title || "" });
  const words = terms(query);
  const head = h("header", { class: "note-head" },
    h("h1", null, veil(n.title || "(untitled)", noteId, true)),
    h("div", { class: "note-meta" },
      h("span", null, fmtDate(n.date)), h("span", null, n.notebook || "No notebook"),
      n.kind !== "note" ? h("span", { class: "badge" }, kindLabel(n.kind)) : null,
      h("span", { title: `Created ${n.created}` }, `Changed ${n.modified}`),
      n.thread ? searchChatButton(n.thread, n.title, query) : null,
      n.url ? h("a", { href: n.url, target: "_blank", rel: "noopener noreferrer" }, "Open original ↗") : null,
      n.kind === "ai_document" && /doc:([0-9a-f]{12})$/.test(noteId) ? h("a", { href: `#/documents?id=${noteId.match(/doc:([0-9a-f]{12})$/)[1]}` }, "Open the document ›") : null,
      n.kind === "action_note" ? h("a", { href: `#/focus?show=notes&q=${encodeURIComponent(n.title || "")}` }, "Open in Focus notes ›") : null,
      n.tags.length ? h("span", null, `Tags: ${n.tags.join(", ")}`) : null),
    n.todo ? h("div", { class: "note-meta" }, h("span", { class: "badge " + (n.todo.done ? "" : "warn") }, n.todo.done ? "done" : "open"),
      n.todo.due ? h("span", null, `Due ${fmtDate(n.todo.due)}`) : null,
      n.todo.linked_note ? h("a", { href: "#", onclick: e => { e.preventDefault(); openNote(n.todo.linked_note.note_id); } }, `For: ${n.todo.linked_note.title}`) : null) : null,
    n.people.length ? veil(h("div", { class: "note-people" }, n.people.map(p => personChip(p))), noteId, false, true) : null,
    sensBar(noteId, () => showNote(noteId, sectionId, query)),
  );
  if (n.encrypted) {
    return notePane.replaceChildren(closeBar(n), head, h("div", { class: "empty" }, "This note is encrypted; its content can't be shown."));
  }
  const enrichBySection = {};
  for (const e of n.enrichment) (enrichBySection[e.section_id] ||= []).push(e);
  const body = h("div", { class: "note-body" });
  const names = n.kind === "chat" ? await myNames() : null;  // chats: highlight tags and convert message times
  for (const s of n.sections) {
    const lines = s.text.split("\n");
    if (s.heading && lines[0].replace(/^\s*#{1,6}\s+/, "").trim() === s.heading.trim()) lines.shift();
    body.append(h("section", { class: "section", "data-sid": s.section_id },
      s.heading ? h("h2", null, hl(s.heading, words)) : null,
      s.people.length && s.heading ? h("div", { class: "section-people" }, s.people.join(" · ")) : null,
      n.kind !== "transcript" ? sectionTranscripts(n, s.section_id) : null,
      renderLines(lines, n.note_id, words, names),
      enrichment(enrichBySection[s.section_id] || []),
    ));
  }
  const imageIds = new Set([...n.text.matchAll(IMAGE_RE)].map(m => m[2]));
  const others = n.attachments.filter(a => !imageIds.has(a.attachment_id));
  const extras = [];
  if (others.length) {
    extras.push(h("div", { class: "note-links attachments" }, h("h3", null, "Attachments"),
      h("ul", null, others.map(a => h("li", null,
        a.type === "image"
          ? h("a", { href: imgUrl(n.note_id, a.attachment_id, true), target: "_blank" }, a.name)
          : `${a.name} (${a.type}, ${Math.round(a.size / 1024)} KB)`)))));
  }
  if (n.links.length) {
    extras.push(h("div", { class: "note-links" }, h("h3", null, "Links"),
      h("ul", null, n.links.map(l => h("li", null, l.label && l.label !== l.url ? `${l.label}: ` : "",
        h("a", { href: l.url, target: "_blank", rel: "noopener noreferrer" }, l.url))))));
  }
  notePane.replaceChildren(closeBar(n), head, veil([n.kind === "transcript" ? transcriptNotes(n) : null, body, ...extras], noteId));
  notePane.scrollTop = 0;
  scrollToSection(sectionId);
}

function closeBar(n) {
  return h("div", { class: "note-tools" },
    h("button", { class: "btn small", type: "button", onclick: closeNote, title: "Close (Esc)" }, "✕ Close"),
    n ? h("button", { class: "btn small", type: "button", title: "Copy a link to this note",
      onclick: e => { navigator.clipboard?.writeText(location.href); e.target.textContent = "Link copied"; } }, "Copy link") : null);
}

function imgUrl(noteId, attId, full) {
  return `${API}/notes/${encodeURIComponent(noteId)}/images/${encodeURIComponent(attId)}${full ? "?full=1" : ""}`;
}

let mePromise = null;
function me() {
  mePromise ||= api(`${HUB}/me`).catch(() => ({ names: [], display: DISPLAY }));
  return mePromise;
}
async function myNames() { return (await me()).names || []; }
async function amAdmin() { return !!((await me()).user || {}).admin; }

// Settings shared by everyone who uses Priority Hub (which models and endpoints run, how the hub is reached): only an
// admin changes them. Everything else in Settings is each person's own. Keep in step with SYSTEM_SETTINGS in hub/store.py.
const SHARED_SETTINGS = new Set(["review_endpoint", "review_model", "planner_model", "ask_model", "ask_max_steps",
                                 "watch_minutes", "agent_hub_url", "coding_endpoint", "coding_model"]);
const SHARED_HINT = "Shared by everyone who uses Priority Hub; only an admin can change it.";
function sharedTag() { return h("span", { class: "shared-tag", title: SHARED_HINT }, "Shared"); }
// a label for a shared setting: its text, the tag, and its input (read-only for someone who isn't an admin)
function sharedLabel(text, input) {
  amAdmin().then(ok => { if (!ok) { input.disabled = true; input.title = SHARED_HINT; } });
  return h("label", null, h("span", null, text, " ", sharedTag()), input);
}
// save settings: shared ones are left out for someone who isn't an admin (they can't change them)
async function saveSettings(changes) {
  const admin = await amAdmin();
  const body = Object.fromEntries(Object.entries(changes).filter(([k]) => admin || !SHARED_SETTINGS.has(k)));
  if (Object.keys(body).length) await send("PATCH", `${HUB}/admin/settings`, body);
}

// a chat line "HH:MM Sender: text" where someone else names you
function taggedLine(line, names) {
  if (!names || !names.length) return false;
  const m = line.match(/^\d\d:\d\d ([^:]{1,80}): (.*)$/);
  if (!m) return false;
  const rx = new RegExp(`(^|[^\\w])(${names.map(n => n.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")})(?![\\w])`, "i");
  return !rx.test(m[1]) && rx.test(m[2]);
}

// A note's text as it reads: Markdown is drawn (headings, tables, lists, quotes, code, bold, links) with the search
// words highlighted; checkboxes, images and chat lines that name you as before
function renderLines(lines, noteId, words, names) {
  const out = [];
  let list = null, table = null, code = null;
  const flush = () => {
    if (list) { out.push(list); list = null; }
    if (table) { out.push(drawLineTable(table, noteId, words)); table = null; }
  };
  for (const raw of lines) {
    let line = raw.trimEnd(), m;
    if (code) {  // inside a ``` block: as written, until it closes
      if (/^\s*```/.test(line)) { out.push(h("pre", { class: "md-code" }, h("code", null, code.join("\n")))); code = null; }
      else code.push(raw);
      continue;
    }
    if (/^\s*```/.test(line)) { flush(); code = []; continue; }
    if (!line.trim()) { flush(); continue; }
    if (/^\s*\|.*\|\s*$/.test(line)) {
      if (list) { out.push(list); list = null; }
      (table ||= []).push(line);
      continue;
    }
    if (table) { out.push(drawLineTable(table, noteId, words)); table = null; }
    let content = lineContent(line, noteId, words);
    if (content.check) { flush(); out.push(content.node); continue; }
    if ((m = line.match(/^\s*(?:[-*+]|(\d+)[.)])\s+(.*)$/))) {
      const tag = m[1] ? "ol" : "ul";
      if (list && list.tagName.toLowerCase() !== tag) { out.push(list); list = null; }
      list ||= h(tag, m[1] && m[1] !== "1" ? { start: m[1] } : null);
      list.append(h("li", null, lineContent(m[2], noteId, words).node));
      continue;
    }
    flush();
    if ((m = line.match(/^(#{1,6})\s+(.*?)\s*#*$/))) { out.push(h(m[1].length <= 2 ? "h3" : "h4", { class: "md-h" }, lineContent(m[2], noteId, words).node)); continue; }
    if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(line)) { out.push(h("hr")); continue; }
    if ((m = line.match(/^\s*>\s?(.*)$/))) { out.push(h("blockquote", null, lineContent(m[1], noteId, words).node)); continue; }
    const tagged = taggedLine(line, names);
    if (names && /^\d\d:\d\d [^:]{1,80}: /.test(line)) content = lineContent(line.replace(/^\d\d:\d\d/, t => clock(t)), noteId, words);  // a chat line's time
    out.push(h("p", { class: tagged ? "tagged-line" : null }, tagged ? h("span", { class: "badge tag-you" }, "@ you") : null, tagged ? " " : null, content.node));
  }
  if (code) out.push(h("pre", { class: "md-code" }, h("code", null, code.join("\n"))));
  flush();
  return out;
}

// Markdown table rows -> a table: a |---| line after the first row makes it the header
function drawLineTable(rows, noteId, words) {
  const cells = l => l.trim().replace(/^\||\|$/g, "").split(/(?<!\\)\|/).map(c => c.trim());
  const sep = r => /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/.test(r);
  const head = rows.length > 1 && sep(rows[1]) ? cells(rows[0]) : null;
  const body = rows.filter((r, i) => !sep(r) && !(head && i === 0)).map(cells);
  const cell = (tag, c) => h(tag, null, lineContent(c, noteId, words).node);
  return h("table", { class: "md-table" },
    head ? h("thead", null, h("tr", null, head.map(c => cell("th", c)))) : null,
    h("tbody", null, body.map(r => h("tr", null, r.map(c => cell("td", c))))));
}

function lineContent(line, noteId, words) {
  let m = line.match(BOX_START);
  let done, text;
  if (m) { done = m[1] === "x"; text = m[2]; }
  else if ((m = line.match(BOX_END)) && m[1].trim()) { done = m[2] === "x"; text = m[1]; }
  if (done !== undefined) {
    return { check: true, node: h("div", { class: "check" + (done ? " done" : "") },
      h("span", { class: "box", "aria-label": done ? "done" : "open" }, done ? "✓" : ""),
      h("span", { class: "text" }, withImages(text, noteId, words))) };
  }
  return { check: false, node: h("span", null, withImages(line, noteId, words)) };
}

// Inline Markdown in a note's text: **bold**, *italic*, `code`, [links](https://…) and \-escaped characters; the rest
// as plain text with bare links and highlighted search words
function mdSpan(text, words) {
  const out = [];
  const re = /(\*\*([^*]+?)\*\*)|(`([^`]+)`)|(\[([^\]]+)\]\((https?:\/\/[^)\s]+)\))|((?<![\w*])\*([^*\s][^*]*?)\*(?![\w*]))/g;
  const plain = t => inline(t.replace(/\\([\\`*_{}\[\]()#+\-.!|~>])/g, "$1"), words);
  let last = 0, m;
  while ((m = re.exec(text))) {
    if (m.index > last) out.push(...plain(text.slice(last, m.index)));
    if (m[1]) out.push(h("strong", null, mdSpan(m[2], words)));
    else if (m[3]) out.push(h("code", null, m[4]));
    else if (m[5]) out.push(h("a", { href: m[7], target: "_blank", rel: "noopener noreferrer", onclick: e => e.stopPropagation() }, plain(m[6])));
    else out.push(h("em", null, mdSpan(m[9], words)));
    last = m.index + m[0].length;
  }
  if (last < text.length) out.push(...plain(text.slice(last)));
  return out;
}

function withImages(text, noteId, words) {
  const nodes = [];
  let last = 0;
  for (const m of text.matchAll(IMAGE_RE)) {
    nodes.push(...mdSpan(text.slice(last, m.index), words));
    const full = imgUrl(noteId, m[2], true);
    nodes.push(h("img", { class: "note-img", src: imgUrl(noteId, m[2], false), alt: m[1], loading: "lazy",
      onclick: () => lightbox(full) }));
    last = m.index + m[0].length;
  }
  nodes.push(...mdSpan(text.slice(last), words));
  return nodes;
}

// who made an enrichment result: the AI model and where it ran, when the enricher recorded it
const madeBy = (m, enricher) => m ? `Made by ${m.name} (${m.local ? "local" : "cloud"}); may contain errors.`
  : enricher === "ocr" ? "Read from the image by OCR; may contain errors."
  : enricher === "links" ? "Taken from the linked page; may contain errors."
  : "Made by AI; may contain errors.";

function enrichment(rows) {
  const shown = rows.filter(r => r.enricher !== "entities");
  if (!shown.length) return null;
  const names = { summaries: "Summary", ocr: "Text in image", links: "Linked page", image_descriptions: "Image description" };
  return shown.map(r => {
    const label = r.enricher === "summaries" ? "Summary" : r.label.replace(/^Text in image .*$/, "Text read from image")
      .replace(/^Linked page /, "Linked page: ");
    return h("details", { class: "enrich" + (r.enricher === "next_steps" ? " steps" : ""), open: r.enricher === "next_steps" },
      h("summary", null, names[r.enricher] === "Summary" ? "AI summary" : r.enricher === "next_steps" ? "Next steps (extracted)" : label),
      h("div", { class: "enrich-text" }, r.text),
      h("div", { class: "generated" }, madeBy(r.model, r.enricher)));
  });
}

function scrollToSection(sectionId) {
  if (!sectionId) return;
  const el = [...notePane.querySelectorAll(".section")].find(s => s.dataset.sid === sectionId);
  if (!el) return;
  el.scrollIntoView({ behavior: "smooth", block: "start" });
  el.classList.remove("flash"); void el.offsetWidth; el.classList.add("flash");
}

function lightbox(src) {
  const box = h("div", { class: "lightbox", onclick: () => box.remove() }, h("img", { src, alt: "" }));
  document.body.append(box);
}

// ---------------------------------------------------------------- transcripts <-> notes

async function setLink(transcriptId, sectionId, action) {
  try {
    await send("POST", `${HUB}/links`, { transcript_id: transcriptId, section_id: sectionId, action });
    const msg = { confirm: "Linked", reject: "Unlinked", clear: "Cleared" }[action];
    // the indexer applies it within ~20 seconds; reopen the note then
    notePane.querySelectorAll(".link-msg").forEach(el => { el.textContent = `${msg}. Updating within a few seconds…`; });
    setTimeout(() => { const p = route().params; if (p.get("note")) showNote(p.get("note"), p.get("s"), p.get("q")); }, 20000);
  } catch (err) { alert(err.message); }
}

function linkStatus(l) {
  if (l.status === "confirmed") return h("span", { class: "badge okb" }, "confirmed by you");
  if (l.status === "suggested") return h("span", { class: "badge meaning" }, `possible match · ${Math.round(l.score * 100)}%`);
  return h("span", { class: "badge", title: Object.entries(l.features).map(([k, v]) => `${k} ${v}`).join(", ") },
    `${l.method === "attached" ? "attached to this note" : "matched"} · ${Math.round(l.score * 100)}%`);
}

function missingSteps(l) {
  if (!l.missing_steps.length) return null;
  return h("div", { class: "gap" }, h("b", null, "In the transcript but not in your notes (assigned to you):"),
    h("ul", null, l.missing_steps.map(m => h("li", null, m.text, m.due ? ` (due ${fmtDate(m.due, false)})` : ""))));
}

function sectionTranscripts(n, sectionId) {
  const links = (n.transcript_links || []).filter(l => l.section_id === sectionId);
  if (!links.length) return null;
  return h("div", { class: "tlinks" }, links.map(l => h("div", { class: "tlink" + (l.status === "suggested" ? " suggested" : "") },
    h("span", null, "🎙 "),
    h("a", { href: "#", onclick: e => { e.preventDefault(); openNote(l.transcript_id); } }, l.status === "suggested" ? `Possible transcript: ${l.transcript_title}` : `Transcript: ${l.transcript_title}`),
    " ", linkStatus(l), " ",
    l.status === "suggested" ? h("button", { class: "btn small", onclick: () => setLink(l.transcript_id, sectionId, "confirm") }, "Confirm") : null,
    h("button", { class: "btn small", title: "This transcript is not this meeting", onclick: () => setLink(l.transcript_id, sectionId, "reject") }, "Not this meeting"),
    h("span", { class: "link-msg muted small" }),
    missingSteps(l))));
}

function transcriptNotes(n) {
  const links = n.transcript_links || [];
  const box = h("div", { class: "tlinks transcript-notes" });
  const moveSel = h("select", null, h("option", { value: "" }, "Link to a different note section…"));
  moveSel.addEventListener("focus", async () => {
    if (moveSel.options.length > 1) return;
    try {
      const r = await api(`/transcripts/${encodeURIComponent(n.note_id)}/candidates`);
      r.candidates.forEach(c => moveSel.append(h("option", { value: c.section_id }, `${fmtDate(c.date, false)} · ${c.title}${c.heading ? " › " + c.heading : ""}`)));
    } catch (err) { moveSel.append(h("option", { value: "" }, err.message)); }
  }, { once: true });
  moveSel.addEventListener("change", () => moveSel.value && setLink(n.note_id, moveSel.value, "confirm"));
  if (!links.length) box.append(h("div", null, "📝 Not linked to any of your notes yet."));
  links.forEach(l => box.append(h("div", { class: "tlink" + (l.status === "suggested" ? " suggested" : "") },
    h("span", null, "📝 "),
    h("a", { href: "#", onclick: e => { e.preventDefault(); openNote(l.note_id, l.section_id); } },
      `${l.status === "suggested" ? "Possibly your notes" : "Your notes"}: ${l.note_title}${l.heading ? " › " + l.heading : ""}`),
    " ", linkStatus(l), " ",
    l.status !== "confirmed" ? h("button", { class: "btn small", onclick: () => setLink(n.note_id, l.section_id, "confirm") }, l.status === "suggested" ? "Confirm" : "Confirm") : null,
    h("button", { class: "btn small", onclick: () => setLink(n.note_id, l.section_id, "reject") }, "Not this meeting"),
    l.alternatives.length ? h("div", { class: "muted small" }, "Other candidates: ",
      l.alternatives.map((a, i) => [i ? " · " : "", h("a", { href: "#", title: `score ${Math.round(a.score * 100)}%`, onclick: e => { e.preventDefault(); setLink(n.note_id, a.section_id, "confirm"); } },
        `${a.heading || a.title} (move here)`)])) : null,
    missingSteps(l))));
  box.append(h("div", { class: "row" }, moveSel, h("span", { class: "link-msg muted small" })));
  return box;
}

// ---------------------------------------------------------------- to-dos

async function viewTodos(params) {
  if (params.get("view") === "meetings") return viewMeetingSteps(params);
  const days = params.get("days") ?? "30";
  const person = params.get("person") || "";
  const carried = params.get("carried") === "1";
  const set = changes => go("todos", Object.fromEntries(Object.entries({ days, person, carried: carried ? "1" : "", ...changes })));
  const seg = h("div", { class: "seg", role: "group", "aria-label": "Period" },
    [["7", "7 days"], ["14", "14 days"], ["30", "30 days"], ["90", "90 days"], ["all", "All"]].map(([v, label]) =>
      h("button", { type: "button", class: v === days ? "on" : "", onclick: () => set({ days: v }) }, label)));
  const { people } = await lookups();
  const personInput = h("input", { list: "todo-people", value: person, placeholder: "Anyone",
    onchange: e => set({ person: e.target.value }) });
  const controls = h("div", { class: "filters" }, seg,
    h("label", null, "Person", personInput), h("datalist", { id: "todo-people" }, people.map(p => h("option", { value: p.name }))),
    h("label", { class: "toggle" }, h("input", { type: "checkbox", checked: carried, onchange: e => set({ carried: e.target.checked ? "1" : "" }) }),
      "Include items ticked in a later note"));
  const out = h("div");
  mount(h("div", { class: "list-inner" }, controls,
    askPanel({ title: "Ask about your to-dos", extra: { scope: "todos" }, history: { scope: "todos" },
      note: "knows your open to-dos and meeting next steps, and can read the notes behind them",
      placeholder: "e.g. \"Which of these are overdue or blocking someone?\"",
      examples: ["Which of these are overdue or blocking someone?", "Which are probably already done?", "Plan my week from these."] }),
    out));
  loading(out);
  try {
    const r = await api("/todos", { days: days === "all" ? "" : days, person, include_carried_over: carried ? "1" : "" });
    const parts = [h("div", { class: "summary-line" },
      `${r.total} open item${r.total === 1 ? "" : "s"}${r.since ? ` since ${fmtDate(r.since)}` : ""}`
      + (r.carried_over ? ` · ${r.carried_over} hidden because they were ticked in a later note` : ""))];
    let current = null, group = null;
    for (const item of r.items) {
      if (item.date !== current) {
        current = item.date;
        group = h("div", { class: "day-group" }, h("h3", null, fmtDate(item.date)));
        parts.push(group);
      }
      group.append(h("div", { class: "todo", "data-sid": item.section_id, tabindex: 0,
          onclick: e => { if (e.target.tagName !== "A") openNote(item.note_id, item.section_id); } },
        h("span", { class: "box" }),
        h("div", null, veil(h("div", null, inline(item.text)), item.note_id),
          h("div", { class: "where" }, veil([item.title, item.heading ? ` › ${item.heading}` : ""], item.note_id, true),
            item.earlier_copies ? h("span", { class: "badge", style: "margin-left:8px" }, `also in ${item.earlier_copies} earlier note${item.earlier_copies > 1 ? "s" : ""}`) : null,
            item.ticked_later ? h("span", { class: "badge", style: "margin-left:8px" }, "ticked later") : null))));
    }
    if (!r.items.length) parts.push(h("div", { class: "empty" }, "Nothing open in this period. 🎉"));
    const steps = await api(`${HUB}/next-steps`, { mine: "1", days: days === "all" ? "all" : days }).catch(() => ({ items: [] }));
    const open = steps.items.filter(s => !s.done);
    parts.push(h("div", { class: "panel-title" }, `Assigned to you in meetings (${open.length})`,
      h("a", { href: "#/todos?view=meetings", class: "small", style: "margin-left:10px;text-transform:none;letter-spacing:0" }, "all meeting next steps ›")));
    if (!open.length) parts.push(h("p", { class: "muted small" }, steps.items.length ? "All done." : "None found yet. Next steps are extracted from meeting transcripts and summaries as they arrive."));
    parts.push(...open.map(st => stepRow(st, true)));
    if (r.todos.length) {
      parts.push(h("div", { class: "panel-title" }, "Note Station to-dos"));
      parts.push(...r.todos.map(t => h("div", { class: "todo", onclick: () => openNote(t.note_id) },
        h("span", { class: "box" }),
        h("div", null, h("div", null, t.title),
          h("div", { class: "where" }, `Created ${fmtDate(t.created)}`, t.due ? ` · due ${fmtDate(t.due)}` : "")))));
    }
    out.replaceChildren(...parts);
    render();
  } catch (err) { failed(out, err); }
}

function stepRow(st, showMeeting) {
  const done = async () => {
    try { await send("POST", `${HUB}/priorities/state`, { key: st.key, changes: { done: !st.done }, title: st.text }); refresh(); }
    catch (err) { alert(err.message); }
  };
  return h("div", { class: "todo" + (st.mine ? "" : " not-mine") + (st.done ? " is-done" : ""), "data-sid": st.section_id || "", tabindex: 0,
      onclick: e => { if (!["A", "BUTTON"].includes(e.target.tagName)) openNote(st.note_id, st.section_id); } },
    h("button", { class: "box clickable", title: st.done ? "Mark as not done" : "Mark as done", onclick: e => { e.stopPropagation(); done(); } }, st.done ? "✓" : ""),
    h("div", null, veil(h("div", null, st.text), st.note_id),
      h("div", { class: "where" }, h("span", { class: "badge" + (st.mine ? " meaning" : "") }, st.owner || "unassigned"),
        showMeeting ? ` ${st.meeting} · ${fmtDate(st.date, false)}` : "",
        st.due ? h("span", { class: "badge sev-major", style: "margin-left:6px" }, `due ${fmtDate(st.due, false)}`) : null),
      st.quote ? veil(h("div", { class: "muted small quote" }, `"${st.quote}"`), st.note_id) : null));
}

async function viewMeetingSteps(params) {
  const days = params.get("days") || "30";
  const mineOnly = params.get("mine") === "1";
  const root = h("div", { class: "list-inner" });
  mount(root);
  loading(root);
  let r;
  try { r = await api(`${HUB}/next-steps`, { days, ...(mineOnly ? { mine: "1" } : {}) }); } catch (err) { return failed(root, err); }
  const seg = h("div", { class: "seg" }, [["7", "7 days"], ["30", "30 days"], ["90", "90 days"], ["all", "All"]].map(([v, l]) =>
    h("button", { type: "button", class: v === days ? "on" : "", onclick: () => go("todos", { view: "meetings", days: v, mine: mineOnly ? "1" : "" }) }, l)));
  const parts = [h("div", { class: "row" }, h("a", { href: "#/todos", class: "btn small" }, "‹ To-dos"), h("h2", { class: "page-h grow" }, "Next steps from meetings"), seg,
    h("label", { class: "toggle" }, h("input", { type: "checkbox", checked: mineOnly, onchange: e => go("todos", { view: "meetings", days, mine: e.target.checked ? "1" : "" }) }), " Only mine")),
    h("p", { class: "muted small" }, `Yours are matched by the names: ${r.my_names.join(", ") || "(none set)"} (change them in Focus › How priority is decided).`)];
  let current = null, group = null;
  for (const st of r.items) {
    if (st.note_id !== current) {
      current = st.note_id;
      group = h("div", { class: "day-group" }, h("h3", null, h("a", { href: "#", onclick: e => { e.preventDefault(); openNote(st.note_id); } }, st.meeting), ` · ${fmtDate(st.date)}`));
      parts.push(group);
    }
    group.append(stepRow(st, false));
  }
  if (!r.items.length) parts.push(h("div", { class: "empty" }, "No next steps found in meetings for this period."));
  root.replaceChildren(...parts);
  render();
}

// ---------------------------------------------------------------- browse by day

async function viewBrowse(params) {
  const dayIso = params.get("date") || isoDay(new Date());
  const shift = n => { const [y, m, d] = dayIso.split("-").map(Number); go("browse", { date: isoDay(new Date(y, m - 1, d + n)) }); };
  const nav = h("div", { class: "date-nav" },
    h("button", { class: "btn small", onclick: () => shift(-1), title: "Previous day" }, "‹"),
    h("input", { type: "date", value: dayIso, onchange: e => e.target.value && go("browse", { date: e.target.value }) }),
    h("button", { class: "btn small", onclick: () => shift(1), title: "Next day" }, "›"),
    h("button", { class: "btn small", onclick: () => go("browse", {}) }, "Today"));
  const day = h("div"), recentEl = h("div");
  mount(h("div", { class: "list-inner" }, nav, h("div", { class: "panel-title" }, fmtDate(dayIso)), day, recentEl));
  loading(day);
  try {
    const r = await api(`/dates/${dayIso}`);
    day.replaceChildren(r.notes.length
      ? h("ul", { class: "results" }, r.notes.map(n => h("li", { class: "card", tabindex: 0, onclick: () => openNote(n.note_id) },
          h("div", { class: "card-title" }, n.title || "(untitled)"),
          h("div", { class: "meta" }, n.notebook || "No notebook"),
          h("ul", { class: "sections-list" }, n.sections.filter(s => s.heading).map(s => h("li", null,
            h("a", { href: "#", onclick: e => { e.preventDefault(); e.stopPropagation(); openNote(n.note_id, s.section_id); } }, s.heading),
            s.people.length ? ` · ${s.people.join(", ")}` : ""))))))
      : h("div", { class: "empty" }, "No notes on this day."));
  } catch (err) { failed(day, err); }
  showRecent(recentEl, "Recently changed notes");
}

// ---------------------------------------------------------------- people

async function viewPeople() {
  const filter = h("input", { type: "search", placeholder: "Filter names…", "aria-label": "Filter names" });
  const grid = h("div", { class: "people-grid" });
  mount(h("div", { class: "list-inner" }, h("div", { class: "searchbar" }, filter),
    h("div", { class: "summary-line" }, "People mentioned in your notes, by number of sections. Choose one to see their notes."), grid));
  loading(grid);
  try {
    const { people } = await api("/people");
    const draw = () => {
      const f = filter.value.toLowerCase();
      grid.replaceChildren(...people.filter(p => p.name.toLowerCase().includes(f)).map(p =>
        h("div", { class: "person", tabindex: 0, onclick: () => go("search", { person: p.name }) },
          h("span", null, p.name), h("span", { class: "count" }, p.sections))));
    };
    filter.addEventListener("input", draw);
    draw();
    filter.focus();
  } catch (err) { failed(grid, err); }
}

// ---------------------------------------------------------------- admin

async function send(method, path, body) {
  const res = await fetch(`${API}${path}`, { method, headers: { "Content-Type": "application/json", Accept: "application/json", "X-Client-Id": CLIENT_ID },
    body: body === undefined ? undefined : JSON.stringify(body) });
  signedOut(res);
  let data;
  try { data = await res.json(); } catch { data = {}; }
  if (!res.ok) throw Object.assign(new Error(data.error || `Request failed (${res.status})`), { status: res.status, data });
  return data;
}

function usd(v) {
  v = v || 0;
  if (v === 0) return "$0";
  if (v < 0.01) return "$" + v.toFixed(4);
  return "$" + v.toFixed(2);
}
const num = v => (v || 0).toLocaleString();
const OPS = [
  ["summaries", "Section summaries", true],
  ["links", "Linked page summaries", true],
  ["image_descriptions", "Image descriptions", "cloud"],
  ["sensitivity", "Sensitive content check (blurs HR, layoffs, pay, health, legal)", true],
  ["embeddings", "Meaning search (embeddings)", false],
  ["entities", "Names and organizations", false],
  ["ocr", "Text in images (OCR)", false],
  ["next_steps", "Meeting next steps", "cloud"],
];
const SPEND_LABELS = { reviews: "PR reviews", review_planning: "PR review search planning", review_replies: "PR reply drafts", review_threads: "PR thread follow-up", review_verify: "PR finding checks",
  next_steps: "Meeting next steps", sensitivity: "Sensitive content check", priority: "Focus AI assessment", ask: "Ask" };

function flash(el, text, ok = true) {
  el.textContent = text;
  el.className = "save-note " + (ok ? "ok" : "bad");
  if (ok) setTimeout(() => { if (el.textContent === text) el.textContent = ""; }, 4000);
}

const ADMIN_SECTIONS = [["sources", "Sources and repositories"], ["orgs", "Organizations"], ["system", "System"], ["ai", "AI models"], ["spend", "Spending and prices"], ["agents", "Push agents"], ["tokens", "Tokens"], ["tools", "Ask tools"], ["homeassistant", "Home Assistant"], ["storage", "Storage"], ["display", "Display"], ["time", "Time"], ["you", "You"]];
const ADMIN_ONLY = new Set(["ai", "spend", "storage", "system"]);  // shared by everyone: the admin's to manage

async function viewAdmin() {
  const section = route().params.get("section") || "sources";
  const root = h("div", { class: "list-inner admin" });
  mount(root);
  loading(root);
  const admin = await amAdmin();
  const nav = h("div", { class: "seg admin-nav" }, ADMIN_SECTIONS.filter(([k]) => admin || !ADMIN_ONLY.has(k)).map(([k, label]) =>
    h("button", { type: "button", class: k === section ? "on" : "", onclick: () => go("admin", k === "sources" ? {} : { section: k }) }, label)));
  if (!admin && ADMIN_ONLY.has(section)) return root.replaceChildren(nav, h("p", { class: "muted" }, "Only an admin can manage this."));
  if (section === "you") return root.replaceChildren(nav, await youCard());
  if (section === "sources") return root.replaceChildren(nav, await sourcesCard());
  if (section === "display") return root.replaceChildren(nav, displayCard());
  if (section === "time") return root.replaceChildren(nav, await timeCard());
  if (section === "storage") return root.replaceChildren(nav, storageCard());
  if (section === "agents") return root.replaceChildren(nav, ...(await agentsCards()));
  if (section === "tokens") return root.replaceChildren(nav, ...(await tokensCards()));
  if (section === "orgs") return root.replaceChildren(nav, ...(await orgsCards()));
  if (section === "system") return root.replaceChildren(nav, await systemCard(root, nav));
  if (section === "homeassistant") return root.replaceChildren(nav, await homeAssistantCard());
  if (section === "tools") return root.replaceChildren(nav, ...(await askToolsCards()));
  let config, endpoints, cloud, status, models;
  try {
    [config, endpoints, cloud, status] = await Promise.all([
      api("/admin/config"), api("/admin/config/ollama"), api("/admin/cloud"), api("/admin/status")]);
    models = await api("/admin/cloud/models").catch(() => ({ models: [] }));
  } catch (err) { return root.replaceChildren(nav, h("div", { class: "error" }, err.message)); }
  const cloudEp = endpoints.endpoints.find(e => e.type === "openai");
  const cloudList = models.models || [];
  if (section === "ai") {
    const hubCard = await hubAiCard(endpoints.endpoints, cloudList);
    root.replaceChildren(nav, modelsCard(config, status, cloudEp, cloudList), hubCard, endpointsCard(endpoints.endpoints, cloudList));
  }
  else root.replaceChildren(nav, spendCard(cloud), await monthlySpendCard(), pricesCard(cloud, cloudEp, cloudList));
}

// ---------------------------------------------------------------- Settings › Ask tools

const TOOL_HELP = {
  web_search: "Ask may search the public web for what isn't in your data (a vendor's features, documentation, public facts) and cite the pages. Ask is told to keep names and internal details out of the searches.",
  run_code: "Ask may write and run short Python scripts in a sandbox on the GPU machine: no network and none of your data. For a QR code, a chart, a spreadsheet or a calculation; the files it makes go into the document it writes.",
  mcp: "Ask may use the tools of the MCP servers you connect below. A tool that changes something waits for you to approve each call on the Ask page.",
  memory: "Ask keeps what you ask it to remember (\"remember that I prefer tables\") and takes it into account in later questions. Other assistants connected to this hub's MCP server can recall it too, and save to it when you ask them. See and change it under Memory below.",
};
const PROVIDER_LABEL = { google: "Google, through Gemini ($0.014 per search, plus the model)", searxng: "SearXNG on the GPU machine (free)", tavily: "Tavily (free tier: about 1,000 searches a month)" };
const TOOL_LIMITS = [["code_timeout_seconds", "run_code: seconds a script may run"], ["code_memory_mb", "run_code: memory (MB)"],
  ["code_max_output_kb", "run_code: files and output it may return (KB)"], ["code_runs_per_question", "run_code: runs in one question"],
  ["mcp_max_connections", "MCP: connections each person may add"], ["mcp_max_tools", "MCP: tools offered in one question (each costs context)"],
  ["mcp_call_timeout", "MCP: seconds a tool call may take"], ["mcp_approval_minutes", "MCP: minutes Ask waits for your approval"],
  ["memory_max_entries", "Memory: entries each person may keep"], ["memory_max_chars", "Memory: characters in one entry"],
  ["memory_prompt_chars", "Memory: characters sent with each question (newest first; Ask looks up the rest)"]];

async function askToolsCards() {
  let t;
  try { t = await api(`${HUB}/tools`); } catch (err) { return [card("Ask tools", "", h("div", { class: "error" }, err.message))]; }
  const note = h("span", { class: "save-note" });
  const rows = Object.entries(t.features).map(([k, f]) => {
    const box = h("input", { type: "checkbox", checked: f.on, disabled: !f.permitted && !f.on });
    box.addEventListener("change", async () => {
      try { await send("PATCH", `${HUB}/admin/settings`, { [f.setting]: box.checked }); flash(note, "Saved"); }
      catch (err) { box.checked = !box.checked; flash(note, err.message, false); }
    });
    let status = null;
    if (k === "web_search") {
      const p = t.settings.web_search_provider;
      status = `Searches go to ${PROVIDER_LABEL[p] || p}${t.providers[p] === false ? ", which isn't set up yet: searches fail until it is" : ""}.`;
    }
    if (k === "run_code") status = t.sandbox.available ? `Sandbox ready${t.sandbox.runners[0]?.engine ? ` (${t.sandbox.runners[0].engine})` : ""}.`
      : "No sandbox runner is checking in: run_code fails until one does.";
    return h("tr", null,
      h("td", null, h("div", { class: "op" }, f.label), h("div", { class: "muted small" }, TOOL_HELP[k] || ""),
        status ? h("div", { class: "small" }, status) : null,
        f.permitted ? null : h("div", { class: "small" }, h("span", { class: "badge warn" }, "not available"), ` ${f.why}`)),
      h("td", { class: "c" }, box));
  });
  const cards = [card("Ask tools", "Extra tools Ask can use in your questions. Each one is your own choice; an admin decides who may turn them on.",
    h("table", { class: "grid" }, h("thead", null, h("tr", null, h("th", null, "Tool"), h("th", null, "On"))), h("tbody", null, rows)),
    h("div", { class: "row" }, note))];
  if (t.admin) cards.push(toolsAdminCard(t));
  cards.push(await mcpCard());
  cards.push(await memoryCard());
  return cards;
}

function toolsAdminCard(t) {
  const s = t.settings, note = h("span", { class: "save-note" });
  const policy = s.tool_policy || {};
  const features = Object.entries(t.features);
  const sels = Object.fromEntries(features.map(([k]) => [k, h("select", null, [["anyone", "Anyone"], ["admins", "Admins only"], ["nobody", "Nobody"]]
    .map(([v, l]) => h("option", { value: v, selected: (policy[k]?.default || "anyone") === v }, l)))]));
  const orgSels = {};
  const orgTable = t.orgs.length ? h("table", { class: "grid" },
    h("thead", null, h("tr", null, h("th", null, "Organization"), features.map(([, f]) => h("th", null, f.label)))),
    h("tbody", null, t.orgs.map(o => h("tr", null, h("td", null, o.name || `Organization ${o.id}`), features.map(([k]) => {
      const sel = h("select", null, [["", "The default"], ["anyone", "Anyone"], ["nobody", "Nobody"]]
        .map(([v, l]) => h("option", { value: v, selected: (policy[k]?.orgs?.[o.id] || "") === v }, l)));
      (orgSels[k] ||= {})[o.id] = sel;
      return h("td", null, sel);
    })))))
    : h("p", { class: "muted small" }, "No organizations yet: the defaults apply to everyone.");
  const provider = h("select", null, Object.entries(PROVIDER_LABEL).map(([v, l]) =>
    h("option", { value: v, selected: s.web_search_provider === v }, l + (t.providers[v] ? "" : " (not set up)"))));
  const nums = {};
  const limits = TOOL_LIMITS.map(([k, label]) => {
    const r = t.ranges[k] || [0, 100000];
    nums[k] = h("input", { type: "number", min: r[0], max: r[1], value: s[k], style: "width:7em" });
    return h("tr", null, h("td", null, label, h("div", { class: "muted small" }, `${r[0]} to ${r[1]}`)), h("td", null, nums[k]));
  });
  const save = async () => {
    const out = {};
    for (const [k] of features) {
      const orgs = {};
      for (const [id, sel] of Object.entries(orgSels[k] || {})) if (sel.value) orgs[id] = sel.value;
      out[k] = { default: sels[k].value, orgs };
    }
    const changes = { tool_policy: out, web_search_provider: provider.value };
    for (const [k, el] of Object.entries(nums)) changes[k] = Number(el.value);
    try { await send("PATCH", `${HUB}/admin/settings`, changes); flash(note, "Saved"); } catch (err) { flash(note, err.message, false); }
  };
  return card("Ask tools: who may, and the limits", "Shared by everyone; only an admin changes these. A rule for an organization replaces the default for its members (Nobody wins when two of a person's organizations disagree).",
    h("table", { class: "grid" }, h("thead", null, h("tr", null, h("th", null, "Tool"), h("th", null, "Who may turn it on"))),
      h("tbody", null, features.map(([k, f]) => h("tr", null, h("td", null, f.label), h("td", null, sels[k]))))),
    h("h3", null, "By organization"), orgTable,
    h("div", { class: "row" }, h("label", null, "Web search goes to ", provider)),
    h("table", { class: "grid" }, h("thead", null, h("tr", null, h("th", null, "Limit"), h("th", null, "Value"))), h("tbody", null, limits)),
    h("div", { class: "row" }, h("button", { class: "btn primary small", onclick: save }, "Save"), note));
}

async function mcpCard() {
  let r;
  try { r = await api(`${HUB}/mcp`); } catch (err) { return card("MCP connections", "", h("div", { class: "error" }, err.message)); }
  const list = h("div");
  const reload = async () => draw((await api(`${HUB}/mcp`)).connections);
  const connBox = c => {
    const note = h("span", { class: "save-note" });
    const enabled = h("input", { type: "checkbox", checked: c.enabled });
    enabled.addEventListener("change", async () => {
      try { await send("PATCH", `${HUB}/mcp/${c.id}`, { enabled: enabled.checked }); flash(note, "Saved"); }
      catch (err) { enabled.checked = !enabled.checked; flash(note, err.message, false); }
    });
    const boxes = c.tools.map(tl => {
      const b = h("input", { type: "checkbox", checked: c.allowed.includes(tl.name) });
      return [tl.name, b, h("label", { class: "mcp-tool" }, b, " ", h("b", null, tl.name), " ",
        tl.read_only ? h("span", { class: "badge okb" }, "read-only") : h("span", { class: "badge warn" }, "changes things: you approve each call"),
        tl.description ? h("div", { class: "muted small" }, tl.description) : null)];
    });
    const act = (label, fn, cls = "btn small") => h("button", { class: cls, type: "button", onclick: async () => {
      try { await fn(); } catch (err) { flash(note, err.message, false); }
    } }, label);
    const key = h("input", { type: "password", autocomplete: "off", size: 18, placeholder: c.has_key ? "key saved; type to replace" : "key (optional)" });
    return h("div", { class: "mcp-conn" },
      h("div", { class: "row" }, h("b", null, c.name), h("span", { class: "muted small" }, ` ${c.url} · ${c.transport === "sse" ? "SSE" : "streamable HTTP"}`),
        h("span", { class: "grow" }), h("label", { class: "inline" }, enabled, " on")),
      c.error ? h("div", { class: "error small" }, `Couldn't read its tools: ${c.error}`)
        : h("div", { class: "muted small" }, `${c.tools.length} tool(s)${c.refreshed ? `, read ${fmtDateTime(c.refreshed)}` : ""}`),
      ...boxes.map(x => x[2]),
      h("div", { class: "row wrap" },
        c.tools.length ? act("Save tools", async () => {
          await send("PATCH", `${HUB}/mcp/${c.id}`, { allowed: boxes.filter(x => x[1].checked).map(x => x[0]) }); flash(note, "Saved");
        }, "btn small primary") : null,
        act("Read tools again", async () => { note.textContent = "Reading…"; await send("POST", `${HUB}/mcp/${c.id}/refresh`, {}); await reload(); }),
        key, act("Save key", async () => { if (key.value) { await send("PATCH", `${HUB}/mcp/${c.id}`, { key: key.value }); await reload(); } }),
        c.has_key ? act("Remove key", async () => { await send("PATCH", `${HUB}/mcp/${c.id}`, { clear_key: true }); await reload(); }) : null,
        act("Remove", async () => { if (confirm(`Remove the connection ${c.name}?`)) { await send("DELETE", `${HUB}/mcp/${c.id}`); await reload(); } }, "btn small danger"),
        note));
  };
  const draw = conns => list.replaceChildren(...(conns.length ? conns.map(connBox) : [h("p", { class: "muted" }, "No connections yet.")]));
  const name = h("input", { type: "text", maxlength: 24, size: 16, placeholder: "name, e.g. homeassistant" });
  const url = h("input", { type: "url", size: 36, placeholder: "https://server.example.com/mcp" });
  const transport = h("select", null, h("option", { value: "http" }, "Streamable HTTP"), h("option", { value: "sse" }, "SSE (older servers)"));
  const header = h("input", { type: "text", value: "Authorization", size: 14, title: "The header the key is sent in" });
  const key = h("input", { type: "password", autocomplete: "off", size: 20, placeholder: "key (optional)" });
  const note = h("span", { class: "save-note" });
  const add = async () => {
    note.textContent = "Connecting…";
    try {
      await send("POST", `${HUB}/mcp`, { name: name.value.trim(), url: url.value.trim(), transport: transport.value, header: header.value.trim(), key: key.value });
      name.value = url.value = key.value = ""; note.textContent = "";
      await reload();
    } catch (err) { flash(note, err.message, false); }
  };
  draw(r.connections);
  return card("MCP connections", "MCP servers whose tools Ask may use when MCP connections is on above. Only servers on your network or the internet: nothing runs on the hub. A key is kept encrypted and never shown again. Tick the tools Ask may use; read-only ones start ticked.",
    list, h("h3", null, "Add a connection"),
    h("div", { class: "row wrap" }, name, url, transport),
    h("div", { class: "row wrap" }, h("label", null, "Key header ", header), key, h("button", { class: "btn primary small", type: "button", onclick: add }, "Connect"), note));
}

async function memoryCard() {
  const MEM_SOURCE = { ask: "saved by Ask", mcp: "saved by an assistant (MCP)", settings: "added here" };
  const list = h("div"), note = h("span", { class: "save-note" }), head = h("p", { class: "muted small" });
  const reload = async () => draw(await api(`${HUB}/memories`));
  const row = m => {
    const text = h("input", { type: "text", value: m.text, style: "width:100%" });
    const rowNote = h("span", { class: "save-note" });
    const act = (label, fn, cls = "btn small") => h("button", { class: cls, type: "button", onclick: async () => {
      try { await fn(); } catch (err) { flash(rowNote, err.message, false); }
    } }, label);
    return h("tr", null,
      h("td", null, text, h("div", { class: "muted small" }, `${MEM_SOURCE[m.source] || m.source} · ${fmtDateTime(m.updated)}`)),
      h("td", { class: "c" }, h("div", { class: "row" },
        act("Save", async () => { await send("PATCH", `${HUB}/memories/${m.id}`, { text: text.value }); flash(rowNote, "Saved"); }),
        act("Delete", async () => { if (confirm("Delete this memory?")) { await send("DELETE", `${HUB}/memories/${m.id}`); await reload(); } }, "btn small danger"),
        rowNote)));
  };
  const draw = r => {
    head.textContent = r.enabled ? `${r.memories.length} of ${r.limits.memory_max_entries} kept. Ask saves one only when you ask it to remember something.`
      : `${r.why_off} What's kept stays here until you delete it, but isn't used.`;
    list.replaceChildren(r.memories.length
      ? h("table", { class: "grid" }, h("thead", null, h("tr", null, h("th", null, "Remembered"), h("th", null, ""))), h("tbody", null, r.memories.map(row)))
      : h("p", { class: "muted" }, "Nothing remembered yet. Tell Ask \"remember that…\", or add one below."));
  };
  let r;
  try { r = await api(`${HUB}/memories`); } catch (err) { return card("Memory", "", h("div", { class: "error" }, err.message)); }
  draw(r);
  const text = h("input", { type: "text", size: 50, maxlength: r.limits.memory_max_chars, placeholder: "e.g. My team is Platform; I prefer answers as tables" });
  const add = async () => {
    try { await send("POST", `${HUB}/memories`, { text: text.value }); text.value = ""; await reload(); }
    catch (err) { flash(note, err.message, false); }
  };
  return card("Memory", "What you asked Ask, or another assistant through MCP, to remember. It goes with your questions; change or delete anything here.",
    head, list, h("h3", null, "Add one"),
    h("div", { class: "row wrap" }, text, h("button", { class: "btn primary small", type: "button", onclick: add }, "Add"), note));
}

// ---------------------------------------------------------------- Settings › Tokens

const TOKEN_PERMS = [["read", "Read", "Search and read notes and sources"],
  ["write", "Edit", "Create and change notes (never delete). Needs Read."],
  ["ingest", "Send items", "Push items from a collector or agent"]];
const TOKEN_ACTIONS = { "note.create": "created note", "note.update": "changed note", "note.append": "added to note",
  "note.replace": "changed a passage in", "note.attach": "attached a file to", "note.delete": "deleted note",
  "items.upsert": "sent items to", "items.delete": "deleted items from", "token.create": "made token",
  "token.revoke": "revoked token", "memory.add": "remembered", "memory.update": "changed memory",
  "memory.delete": "forgot" };

async function tokensCards() {
  let data;
  try { data = await api(`${HUB}/tokens`); } catch (err) { return [card("Access tokens", "", h("div", { class: "error" }, err.message))]; }
  const changes = h("div");
  const showChanges = async (token) => {
    loading(changes);
    try {
      const r = await api(token ? `${HUB}/tokens/${token.id}/changes` : `${HUB}/changes`, { limit: 100 });
      changes.replaceChildren(changesCard(r.changes, r.names, token));
    } catch (err) { changes.replaceChildren(h("div", { class: "error" }, err.message)); }
  };

  // making a token
  const name = h("input", { type: "text", maxlength: 60, placeholder: "e.g. Work PC collector, Claude Desktop" });
  const boxes = Object.fromEntries(TOKEN_PERMS.map(([k]) => [k, h("input", { type: "checkbox", checked: k === "read" })]));
  boxes.write.addEventListener("change", () => { if (boxes.write.checked) boxes.read.checked = true; });
  boxes.read.addEventListener("change", () => { if (!boxes.read.checked) boxes.write.checked = false; });
  const expires = h("select", null, [[0, "Never expires"], [30, "30 days"], [90, "90 days"], [365, "1 year"]].map(([v, l]) => h("option", { value: v }, l)));
  const note = h("span", { class: "save-note" });
  const made = h("div");
  const create = async () => {
    const permissions = TOKEN_PERMS.map(([k]) => k).filter(k => boxes[k].checked);
    try {
      const t = await send("POST", `${HUB}/tokens`, { name: name.value.trim(), permissions, expires_days: +expires.value });
      const field = h("input", { type: "text", readonly: true, value: t.token, class: "token-secret", onclick: e => e.target.select() });
      const copied = h("span", { class: "save-note" });
      made.replaceChildren(h("div", { class: "alert token-made" },
        h("p", null, h("b", null, `Token "${t.name}" made.`), " Copy it now: it won't be shown again. Treat it like a password."),
        h("div", { class: "row" }, field, h("button", { class: "btn", onclick: async () => flash(copied, await copyText(t.token) ? "Copied" : "Select it and copy", true) }, "Copy"), copied),
        h("p", { class: "muted" }, "Use it as 'Authorization: Bearer <token>'.")));
      name.value = "";
      list.replaceChildren(tokenTable((await api(`${HUB}/tokens`)).tokens));
    } catch (err) { flash(note, err.message, false); }
  };

  const tokenTable = (tokens) => tokens.length ? h("table", { class: "grid" },
    h("thead", null, h("tr", null, ["Name", "May", "Made", "Last used", "Status", ""].map(t => h("th", null, t)))),
    h("tbody", null, tokens.map(t => h("tr", { class: t.status === "active" ? "" : "muted" },
      h("td", null, t.name, t.source !== "created" ? h("span", { class: "badge", title: "Moved in from the server's .env" }, " from .env") : null),
      h("td", null, t.permissions.map(k => (TOKEN_PERMS.find(p => p[0] === k) || [k, k])[1]).join(", ")),
      h("td", null, fmtDateTime(t.created)),
      h("td", null, t.last_used ? fmtDateTime(t.last_used) : "never"),
      h("td", null, t.status === "active" && t.expires ? `active, until ${fmtDateTime(t.expires)}` : t.status),
      h("td", { class: "n" },
        h("button", { class: "btn small", onclick: () => showChanges(t) }, "Changes"),
        t.status === "active" ? h("button", { class: "btn small danger", onclick: async e => {
          if (!confirm(`Revoke "${t.name}"? Anything using it stops working within a minute.`)) return;
          try { await send("POST", `${HUB}/tokens/${t.id}/revoke`); list.replaceChildren(tokenTable((await api(`${HUB}/tokens`)).tokens)); }
          catch (err) { e.target.textContent = err.message; }
        } }, "Revoke") : null))))) : h("p", { class: "muted" }, "No tokens yet.");
  const list = h("div", null, tokenTable(data.tokens));

  showChanges(null);
  return [
    card("Access tokens", "Tokens let your agents and integrations (Claude, collectors, scripts) act for you. Each says what it may do, and every change made with one is recorded with it, so you can see what it did and revoke it.",
      list,
      h("h3", null, "Make a token"),
      h("div", { class: "row" }, h("label", null, "Name", name), h("label", null, "Expires", expires)),
      h("div", { class: "row token-perms" }, TOKEN_PERMS.map(([k, label, tip]) => h("label", { class: "inline", title: tip }, boxes[k], ` ${label}`))),
      h("div", { class: "row" }, h("button", { class: "btn primary", onclick: create }, "Make token"), note),
      made),
    changes,
  ];
}

function changesCard(rows, names, token) {
  const what = c => {
    const verb = TOKEN_ACTIONS[c.action] || c.action;
    const target = c.target && c.target.startsWith("n_")
      ? h("a", { href: `#/notes?id=${encodeURIComponent(c.target)}` }, c.detail || c.target)
      : (c.action.startsWith("token.") ? (names[c.target] || c.target) : c.target);
    return h("td", null, `${verb} `, target, c.detail && !c.target.startsWith("n_") && !c.action.startsWith("token.") ? h("span", { class: "muted" }, ` (${c.detail})`) : null);
  };
  const how = c => c.token_id ? (names[c.token_id] || c.token_id) : ({ web: "web page", ingest: "INGEST_TOKEN (.env)", mcp: "MCP_TOKEN (.env)", api: "API" }[c.via] || c.via);
  return card(token ? `Changes made with "${token.name}"` : "Recent changes",
    token ? "Newest first." : "Every change to your notes and sources, and which token or page made it. Newest first.",
    rows.length ? h("table", { class: "grid" },
      h("thead", null, h("tr", null, ["When", "By", "What"].map(t => h("th", null, t)))),
      h("tbody", null, rows.map(c => h("tr", null, h("td", null, fmtDateTime(c.at)), h("td", null, how(c)), what(c))))) :
      h("p", { class: "muted" }, "No changes recorded yet."));
}

// Copy text, also on a plain-http page (where the Clipboard API isn't available)
async function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    try { await navigator.clipboard.writeText(text); return true; } catch { /* fall back */ }
  }
  const ta = h("textarea", { style: "position:fixed;top:0;left:0;width:1px;height:1px;opacity:0" });
  ta.value = text;
  document.body.append(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch { ok = false; }
  ta.remove();
  return ok;
}

// Home Assistant over MQTT: your Focus to your own broker, and (if you allow it) done, snooze and pin back
async function homeAssistantCard() {
  let v;
  try { v = await api(`${HUB}/mqtt`); } catch (err) { return card("Home Assistant", null, h("div", { class: "error" }, err.message)); }
  const s = v.settings, st = v.status || { state: "off" };
  const note = h("span", { class: "save-note" });
  const host = h("input", { value: s.host, size: 28, placeholder: "homeassistant.local" });
  const port = h("input", { type: "number", min: 1, max: 65535, value: s.port, style: "width:6em" });
  const tls = h("input", { type: "checkbox", checked: s.tls });
  const user = h("input", { value: s.username, size: 20, autocomplete: "off" });
  const pass = h("input", { type: "password", size: 20, autocomplete: "new-password", placeholder: v.password_set ? "saved; type to replace" : "" });
  const topic = h("input", { value: s.base_topic, size: 28, placeholder: v.default_topic });
  const text = h("input", { type: "checkbox", checked: s.include_text });
  const cmds = h("input", { type: "checkbox", checked: s.commands });
  const perHour = h("input", { type: "number", min: 0, max: 1000, value: s.commands_per_hour, style: "width:5em" });
  const base = () => topic.value.trim() || v.default_topic;
  const node = () => base().replace(/[^A-Za-z0-9_]/g, "_");
  const rules = () => `# Priority Hub's account: only your topics\nuser ${user.value.trim() || "priorityhub"}\ntopic readwrite ${base()}/#\ntopic write homeassistant/+/${node()}/#\n\n`
    + `# Home Assistant and its add-ons keep every topic (once this file exists, an account it doesn't list gets nothing)\n`
    + `user homeassistant\ntopic readwrite #\n\nuser addons\ntopic readwrite #`;
  const rulesPre = h("pre", { class: "agent-prompt" }, rules());
  for (const el of [user, topic]) el.addEventListener("input", () => { rulesPre.textContent = rules(); });
  const body = extra => ({ host: host.value.trim(), port: Number(port.value), tls: tls.checked, username: user.value.trim(),
    base_topic: topic.value.trim(), include_text: text.checked, commands: cmds.checked, commands_per_hour: Number(perHour.value), ...extra });
  const save = async extra => {
    try {
      await send("PUT", `${HUB}/mqtt`, body({ ...(pass.value ? { password: pass.value } : {}), ...extra }));
      flash(note, "Saved");
      setTimeout(async () => { const fresh = await homeAssistantCard(); el.replaceWith(fresh); }, 1500);  // the new status
    } catch (err) { flash(note, err.message, false); }
  };
  const label = { off: ["", "off"], connecting: ["meaning", "connecting"], connected: ["okb", "connected"], error: ["warn", "error"] }[st.state] || ["", st.state];
  const el = card("Home Assistant",
    "Your Focus in Home Assistant over MQTT: counts by priority, an event for each new, done, snoozed or closed item, and (if you allow it) Done, Snooze and Pin back from Home Assistant. It uses your own broker account and your own topics; nobody else's items are involved. Leave the address empty to turn it off.",
    v.vault.unlocked ? null : h("div", { class: "alert" }, `The vault is locked, so the broker password can't be saved or used: ${v.vault.problem}. An admin puts the key file on the NAS.`),
    h("div", { class: "row" }, h("span", { class: "badge " + label[0] }, label[1]),
      st.error ? h("span", { class: "muted small" }, st.error) : null,
      st.last_sent ? h("span", { class: "muted small" }, `last sent ${fmtDateTime(Date.parse(st.last_sent) / 1000)}`) : null),
    h("div", { class: "row" }, h("label", null, "Broker address ", host), h("label", null, "Port ", port),
      h("label", { class: "inline", title: "Encrypted connection (port 8883), which needs certificates set up in the broker. Off: port 1883, for a broker on a network you trust." }, tls, " Use TLS")),
    h("p", { class: "muted small" }, "The address of the machine the broker runs on (Home Assistant's own address), not a web address that goes through a reverse proxy: MQTT doesn't pass through one. The NAS must be allowed to reach that port."),
    h("div", { class: "row" }, h("label", null, "Username ", user), h("label", null, "Password ", pass),
      v.password_set ? h("button", { class: "btn small", type: "button", onclick: () => save({ clear_password: true }) }, "Remove password") : null),
    h("p", { class: "muted small" }, "The password is kept encrypted in Priority Hub's vault and is never shown again."),
    h("div", { class: "row" }, h("label", null, "Base topic ", topic), h("span", { class: "muted small" }, `empty: ${v.default_topic}`)),
    h("div", { class: "row" }, h("label", { class: "inline", title: "Titles and why each item ranks where it does. Home Assistant keeps them in its history and backups." }, text, " Include item text (titles and reasons)")),
    h("div", { class: "row" }, h("label", { class: "inline", title: "Done, snooze, pin and unpin, for your own open items. Each change is in the change log as made by Home Assistant." }, cmds, " Let Home Assistant change Focus items (done, snooze, pin)")),
    h("div", { class: "row" }, h("label", { class: "inline", title: "When it's reached, Home Assistant is told to try again later. 0 stops all changes from Home Assistant." },
      "Home Assistant may make at most ", perHour, " changes an hour")),
    h("div", { class: "row" }, h("button", { class: "btn primary", type: "button", onclick: () => save() }, "Save"),
      h("button", { class: "btn small", type: "button", onclick: async () => {
        flash(note, "Sending…");
        try { const r = await send("POST", `${HUB}/mqtt/test`); flash(note, r.ok ? `Sent to ${r.topic}` : r.error, !!r.ok); }
        catch (err) { flash(note, err.message, false); }
      } }, "Send a test message"), note),
    h("h3", { class: "sub-h" }, "Broker rules"),
    h("p", { class: "muted small" }, "Optional hardening, once the connection works: Priority Hub's account may then use only your topics. "
      + "In the Mosquitto add-on, turn on customize (Configuration › customize: active true, folder mosquitto), then in /share/mosquitto put acl.conf containing "
      + "\"acl_file /share/mosquitto/accesscontrollist\" and a file accesscontrollist with these lines, and restart the add-on. "
      + "Add a \"user … / topic readwrite #\" pair for any other MQTT login you use (Zigbee2MQTT, devices), or it loses access."),
    rulesPre, h("div", { class: "row" }, copyBtn("Copy the rules", rules)),
    h("h3", { class: "sub-h" }, "Phone alerts with Done and Snooze"),
    h("p", { class: "muted small" }, "Import this blueprint in Home Assistant (Settings › Automations › Blueprints › Import), then make an automation from it: pick your Focus event entity, your phone and the priorities to alert on."),
    h("div", { class: "row" }, h("a", { class: "btn small", href: "homeassistant/priority_hub_focus_alert.yaml", download: "priority_hub_focus_alert.yaml" }, "Download the blueprint")));
  return el;
}

function copyBtn(label, text, primary) {
  const b = h("button", { class: "btn small" + (primary ? " primary" : ""), type: "button", onclick: async () => {
    const ok = await copyText(typeof text === "function" ? text() : text);
    b.textContent = ok ? "Copied ✓" : "Copy failed: select the text below";
    setTimeout(() => { b.textContent = label; }, 2500);
  } }, label);
  return b;
}

// Settings › Push agents: the instructions for the Claude Code agents that push Zoom, Teams, artifacts ..., to copy one
// by one or all together, and their push connectors made with one click
// The Teams channels the Teams agent copies (alert channels: in Focus only alerts still firing count). The agent reads
// the list from the hub (/ingest/v1/agent-config) at the start of every run.
function teamsChannelsRow(channels) {
  const input = h("input", { value: channels.join(", "), size: 40, placeholder: "e.g. Alerts - Production, Alerts - Payments" });
  const note = h("span", { class: "save-note" });
  return h("div", null, h("div", { class: "row" },
    h("label", { class: "grow" }, "Teams alert channels the Teams agent copies (comma separated)", input),
    h("button", { class: "btn small", type: "button", onclick: async () => {
      const list = input.value.split(",").map(x => x.trim()).filter(Boolean);
      try { await send("PATCH", `${HUB}/admin/settings`, { teams_channels: list }); flash(note, "Saved: the Teams agent picks it up on its next run"); }
      catch (err) { flash(note, err.message, false); }
    } }, "Save channels"), note),
    h("p", { class: "muted small" }, "The Teams agent reads this list at the start of every run, so a change needs no new prompt. Posts in these channels show in Focus only as alerts that fired and haven't been resolved, ranked high while fresh."));
}

async function agentsCards() {
  let data;
  try { data = await api(`${HUB}/admin/agents`); } catch (err) { return [h("div", { class: "error" }, err.message)]; }
  const missing = data.agents.filter(a => a.connector && a.connector_state === "missing");
  const note = h("span", { class: "save-note" });
  const makeConnector = async (a, el) => {
    try { await send("POST", `${HUB}/admin/agents/${a.id}/connector`, {}); return true; }
    catch (err) { flash(el || note, err.message, false); return false; }
  };
  const all = data.combined;
  const fallback = `${location.protocol}//${location.hostname}:8767`;
  const hubUrl = h("input", { value: data.hub_url || fallback, size: 34, placeholder: "http://nas.local:8767" });
  const fill = t => t.split("{HUB_URL}").join(hubUrl.value.trim().replace(/\/$/, "") || fallback);
  const pres = [];
  const pre = text => { const el = h("pre", { class: "agent-prompt" }, fill(text)); pres.push([el, text]); return el; };
  const urlNote = h("span", { class: "save-note" });
  hubUrl.addEventListener("input", () => pres.forEach(([el, text]) => { el.textContent = fill(text); }));
  const top = card("Push agents", "Claude Code sessions on your work PC that copy what the server can't reach itself (Zoom, Teams, Claude artifacts) into Priority Hub. Each needs a push connector to receive its items, the collector token in %USERPROFILE%\\.notesearch\\token, and its prompt pasted into a Claude Code session. One session can run them all.",
    h("div", { class: "row" }, h("label", { class: "grow" }, "Hub address the agents send to (as your work PC reaches the NAS)", hubUrl),
      h("button", { class: "btn small", type: "button", onclick: async () => {
        try { await send("PATCH", `${HUB}/admin/settings`, { agent_hub_url: hubUrl.value.trim().replace(/\/$/, "") }); flash(urlNote, "Saved"); }
        catch (err) { flash(urlNote, err.message, false); }
      } }, "Save address"), urlNote),
    data.hub_url ? null : h("p", { class: "muted small" }, "Not saved yet: the prompts use the address of this page. Save the one your work PC uses (for example over the VPN)."),
    teamsChannelsRow(data.teams_channels || []),
    h("div", { class: "row" },
      copyBtn(`Copy all agents (with /loop ${all.every})`, () => `/loop ${all.every} ${fill(all.prompt)}`, true),
      copyBtn("Copy all, prompt only", () => fill(all.prompt)),
      missing.length ? h("button", { class: "btn small", type: "button", onclick: async e => {
        e.target.disabled = true;
        for (const a of missing) if (!(await makeConnector(a))) return;
        flash(note, `Created ${missing.map(a => a.connector).join(", ")}`); setTimeout(render, 800);
      } }, `Set up ${missing.length === 1 ? "the missing connector" : `all ${missing.length} missing connectors`}`) : h("span", { class: "muted small" }, "All push connectors are set up ✓"),
      note),
    h("div", { class: "row" },
      h("a", { class: "btn small", href: "#", onclick: e => {
        e.preventDefault();
        h("a", { href: `${API}/collector.zip?${new URLSearchParams({ hub: fill("{HUB_URL}") })}`, download: "notesearch-collector.zip" }).click();
      } }, "Download the Windows setup"),
      h("span", { class: "muted small" }, "To run the agents without an open session. Unzip it on your work PC, then double-click ",
        h("code", null, "update-prompts.cmd"), " if they already run from Task Scheduler (new prompts, nothing else changes), or ",
        h("code", null, "install-tasks.cmd"), " to set them up. If you use a session instead, copy the prompt again.")),
    h("p", { class: "muted small" }, `The combined prompt runs every agent in turn every ${all.every}, and skips one until its own interval has passed (${data.agents.map(a => `${a.title} every ${a.every}`).join(", ")}).`),
    h("details", null, h("summary", null, "Show the combined prompt"), pre(all.prompt)));
  const cards = data.agents.map(a => {
    const st = a.connector_state;
    const cnote = h("span", { class: "save-note" });
    const status = !a.connector ? null
      : st === "ready" ? h("span", { class: "badge ok" }, `connector ${a.connector} ready`, a.items ? ` · ${num(a.items)} items` : " · nothing received yet",
          a.last_received ? ` · last ${fmtDateTime(a.last_received)}` : "")
      : st === "missing" ? h("span", null, h("span", { class: "badge warn" }, `no ${a.connector} connector`), " ",
          h("button", { class: "btn small primary", type: "button", onclick: async () => {
            if (await makeConnector(a, cnote)) { flash(cnote, "Created"); setTimeout(render, 800); }
          } }, `Create ${a.connector}`), cnote)
      : h("span", { class: "badge sev-blocker" }, `${a.connector} exists but isn't a push connector`);
    return h("section", { class: "admin-card agent-card", id: `agent-${a.id}` },
      h("h2", null, a.title), a.subtitle ? h("div", { class: "muted" }, a.subtitle) : null,
      h("div", { class: "row" }, status),
      h("p", { class: "sub agent-text" }, inline(a.intro)),
      h("div", { class: "row" },
        copyBtn(`Copy with /loop ${a.every}`, () => `/loop ${a.every} ${fill(a.prompt)}`, true),
        copyBtn("Copy prompt only", () => fill(a.prompt)),
        h("span", { class: "muted small" }, `Runs every ${a.every}. From ${a.file} in the collector download.`)),
      h("details", null, h("summary", null, "Setup steps"), h("div", { class: "agent-text" }, inline(fill(a.setup)))),
      h("details", null, h("summary", null, "Show the prompt"), pre(a.prompt)),
      a.running ? h("details", null, h("summary", null, "Running it without a session"), h("div", { class: "agent-text" }, inline(a.running))) : null,
      a.checking ? h("details", null, h("summary", null, "Checking it works"), h("div", { class: "agent-text" }, inline(a.checking))) : null);
  });
  return [top, ...cards];
}

// Settings › Storage: database and folder sizes from each service, measured only when you click Measure
const STORAGE_SOURCES = [["Hub", `${HUB}/admin/storage`], ["Search server", "/storage"], ["Enricher", "/admin/storage"]];

function fmtBytes(n) {
  if (n === null || n === undefined) return "–";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0, v = n;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  return `${v >= 100 || i === 0 ? Math.round(v) : v.toFixed(1)} ${units[i]}`;
}

function storageCard() {
  const out = h("div");
  const note = h("span", { class: "muted small" });
  const draw = results => {
    const measured = results.map(([, r]) => r && r.measured).filter(Boolean);
    const missing = results.filter(([, r, err]) => !err && !(r && r.folders)).map(([name]) => name);
    note.textContent = !measured.length ? "Not measured yet since the services last started."
      : `Measured ${fmtDateTime(Math.min(...measured))}` + (missing.length ? ` · not yet: ${missing.join(", ")}` : "");
    out.replaceChildren(...results.map(([name, r, err]) => {
      if (err) return h("div", { class: "alert" }, `${name}: ${err}`);
      // each service keeps its last measurement only until it restarts: say so rather than leave it out
      if (!r || !r.folders) return h("div", { class: "storage-service" }, h("h3", { class: "sub-h" }, name),
        h("p", { class: "muted small" }, "Not measured since this service last started (for example after an update). Click Measure now to include its databases."));
      return h("div", { class: "storage-service" }, h("h3", { class: "sub-h" }, name),
        Object.entries(r.folders).map(([label, f]) => h("div", { class: "storage-folder" },
          h("div", { class: "row" }, h("b", { class: "grow" }, label), h("span", null, `${fmtBytes(f.bytes)} · ${num(f.files)} files`
            + (f.snapshots ? ` · ${f.snapshots} snapshots kept` : ""))),
          f.backups ? h("div", { class: "muted small" }, f.backups.copies
            ? `Nightly backups: ${f.backups.copies} cop${f.backups.copies === 1 ? "y" : "ies"} (${fmtBytes(f.backups.bytes)}), newest ${fmtDateTime(f.backups.newest_at)}`
            : "Nightly backups: none yet (the first is made within a minute of starting, then every night)") : null,
          f.databases.map(d => h("details", { class: "storage-db" },
            h("summary", null, h("code", { class: "code" }, d.name), ` ${fmtBytes(d.file)}`, d.wal ? h("span", { class: "muted small" }, ` + ${fmtBytes(d.wal)} working files`) : null,
              d.error ? h("span", { class: "badge warn" }, d.error) : null,
              h("span", { class: "muted small" }, ` · ${d.tables.length} tables, ${num(d.tables.reduce((a, t) => a + (t.rows || 0), 0))} rows`)),
            h("table", { class: "grid" }, h("thead", null, h("tr", null, ["Table", "Rows", "Space"].map(t => h("th", null, t)))),
              h("tbody", null, d.tables.map(t => h("tr", null, h("td", null, t.name, t.virtual ? h("span", { class: "muted small" }, " (search index)") : null),
                h("td", { class: "num" }, t.rows === null ? "–" : num(t.rows)), h("td", { class: "num" }, fmtBytes(t.bytes)))))))))));
    }));
  };
  const load = measure => Promise.all(STORAGE_SOURCES.map(async ([name, path]) => {
    try { return [name, await api(path, measure ? { measure: 1 } : {})]; } catch (err) { return [name, null, err.message]; }
  })).then(draw);
  const btn = h("button", { class: "btn primary small", onclick: async () => {
    btn.disabled = true; btn.textContent = "Measuring…";
    try { await load(true); } finally { btn.disabled = false; btn.textContent = "Measure now"; }
  } }, "Measure now");
  load(false);
  return card("Storage", "How much space Priority Hub's databases and folders use, with rows and space per table. Measured only when you click Measure now: databases are opened read-only in the background, one at a time, and a result is reused for 10 minutes or until the file changes, so measuring doesn't slow the services. Older snapshots count toward their folder's size but aren't opened. Not included: the indexer's working copy (its published snapshot is) and the NAS's AI models.",
    h("div", { class: "row" }, btn, note), out);
}

function displayCard() {
  const note = h("span", { class: "save-note" });
  const now = new Date();
  const sample = h("p", { class: "muted" });
  const showSample = () => { sample.textContent = `Example: ${fmtDateTime(now.getTime() / 1000)} · a Teams message at ${clock("21:10")}`; };
  const pick = (key, options) => h("select", { onchange: async e => {
    const before = DISPLAY[key];
    DISPLAY = { ...DISPLAY, [key]: e.target.value };
    showSample();
    try { await send("PATCH", `${HUB}/admin/settings`, { display: { [key]: e.target.value } }); mePromise = null; flash(note, "Saved"); }
    catch (err) { DISPLAY = { ...DISPLAY, [key]: before }; e.target.value = before; showSample(); flash(note, err.message, false); }
  } }, options.map(([v, label]) => h("option", { value: v, selected: DISPLAY[key] === v }, label)));
  showSample();
  // Today: a chat that goes quiet this long starts a new entry, so a chat busy this morning and tonight shows at both
  const gap = h("input", { type: "number", min: 1, max: 1440, step: 1, style: "width:6em", onchange: async () => {
    const v = Number(gap.value);
    if (!Number.isInteger(v) || v < 1 || v > 1440) return flash(note, "1 to 1440 minutes", false);
    try { await send("PATCH", `${HUB}/admin/settings`, { chat_gap_minutes: v }); mePromise = null; flash(note, "Saved"); }
    catch (err) { flash(note, err.message, false); }
  } });
  me().then(m => { gap.value = m.chat_gap_minutes || 30; }).catch(() => { gap.value = 30; });
  return card("Display", "How times and dates are shown everywhere in Priority Hub, on every device. Times of Teams messages, reviews, questions and saves follow it; transcript timestamps (positions in a recording) don't change.",
    h("div", { class: "row" }, h("label", null, "Time", pick("time", TIME_FORMATS)), h("label", null, "Date", pick("date", DATE_FORMATS)), note),
    sample,
    h("div", { class: "row" }, h("label", null, "The / key jumps to search (Ctrl+K always does)", pick("slash", [["on", "On"], ["off", "Off"]]))),
    h("div", { class: "row" }, h("label", null, "Today: a chat quiet for this many minutes starts a new conversation", gap)),
    h("p", { class: "muted small" }, "Each conversation shows on Today at the time it started, with when it ended, so a chat busy this morning and again tonight shows at both times."));
}

// Settings › You: who you are in Priority Hub. Everything you add (notes, sources, Focus, reviews, questions) is yours
// alone; the settings marked Shared apply to everyone.
async function youCard() {
  const m = await me();
  const u = m.user || { id: 1, name: "", admin: true };
  const name = h("input", { value: u.name || "", size: 28, maxlength: 80, placeholder: "Your name" });
  const note = h("span", { class: "save-note" });
  return card("You", "Your notes, sources, Focus, PR reviews and questions are yours alone. Settings marked Shared (which AI models and endpoints run, and how the hub is reached) apply to everyone, and only an admin can change them.",
    h("div", { class: "row" }, h("label", null, "Name", name),
      h("button", { class: "btn small", onclick: async () => {
        try { await send("PATCH", `${HUB}/me`, { name: name.value.trim() }); mePromise = null; flash(note, "Saved"); }
        catch (err) { flash(note, err.message, false); }
      } }, "Save"), note),
    h("p", { class: "muted small" }, `User ${u.id}${u.admin ? " · admin" : ""}${u.sign_in ? ` · signs in as ${u.sign_in}` : ""}.`));
}

function card(title, sub, ...body) {
  return h("section", { class: "admin-card" }, h("h2", null, title), sub ? h("p", { class: "sub" }, sub) : null, ...body);
}

function meter(spent, limit) {
  const pct = limit > 0 ? Math.min(100, (spent / limit) * 100) : 100;
  return h("div", { class: "meter" }, h("div", { class: "meter-fill" + (pct >= 100 ? " full" : pct >= 80 ? " high" : ""), style: `width:${pct}%` }));
}

function spendCard(c) {
  const s = c.settings;
  const daily = h("input", { type: "number", min: 0, step: "0.5", value: s.daily_limit_usd });
  const monthly = h("input", { type: "number", min: 0, step: "1", value: s.monthly_limit_usd });
  const note = h("span", { class: "save-note" });
  const maxDay = Math.max(0.0001, ...c.daily_usd.map(d => d.cost_usd));
  return card("Cloud spend and limits",
    "Estimated from token counts and the prices below. When a limit is reached the cloud endpoint switches off until the next day or month; local models keep working.",
    c.blocked ? h("div", { class: "alert" }, `Cloud is paused: ${c.blocked}.`) : null,
    h("div", { class: "spend-grid" },
      h("div", null, h("div", { class: "big" }, usd(c.spent_today_usd)), h("div", { class: "muted" }, `today, of a ${usd(s.daily_limit_usd)} limit`), meter(c.spent_today_usd, s.daily_limit_usd)),
      h("div", null, h("div", { class: "big" }, usd(c.spent_month_usd)), h("div", { class: "muted" }, `this month, of a ${usd(s.monthly_limit_usd)} limit`), meter(c.spent_month_usd, s.monthly_limit_usd))),
    c.daily_usd.length ? h("div", { class: "bars", title: "Daily spend, last 31 days" },
      c.daily_usd.map(d => h("div", { class: "bar", style: `height:${Math.max(2, (d.cost_usd / maxDay) * 48)}px`, title: `${d.day}: ${usd(d.cost_usd)}` }))) : null,
    h("div", { class: "row" },
      h("label", null, "Daily limit (USD)", daily), h("label", null, "Monthly limit (USD)", monthly),
      h("button", { class: "btn primary", onclick: async () => {
        try {
          await send("PATCH", "/admin/cloud", { daily_limit_usd: +daily.value, monthly_limit_usd: +monthly.value });
          flash(note, "Saved"); viewAdmin();
        } catch (err) { flash(note, err.message, false); }
      } }, "Save limits"), note),
    c.this_month_by_operation.length ? h("table", { class: "grid" },
      h("thead", null, h("tr", null, ["Operation", "Model", "Requests", "Input tokens", "Output tokens", "Cost"].map(t => h("th", null, t)))),
      h("tbody", null, c.this_month_by_operation.map(r => h("tr", null,
        h("td", null, SPEND_LABELS[r.operation] || (OPS.find(o => o[0] === r.operation) || [0, r.operation])[1]), h("td", null, r.model),
        h("td", { class: "n" }, num(r.requests)), h("td", { class: "n" }, num(r.input_tokens)),
        h("td", { class: "n" }, num(r.output_tokens)), h("td", { class: "n" }, usd(r.cost_usd)))))) :
      h("p", { class: "muted" }, "No cloud requests this month."));
}

// Spending by month: the month as a whole, then each person's part; a person opens to their models and operations.
async function monthlySpendCard() {
  const title = "Spending by month and person";
  const sub = "Each person's AI spending, including background work on their own documents. \"Everyone\" is work that isn't one person's, such as following links.";
  let data, people = [];
  try {
    [data, people] = await Promise.all([api("/admin/cloud/monthly?months=12"),
      api(`${HUB}/admin`).then(a => a.users || []).catch(() => [])]);
  } catch (err) { return card(title, sub, h("div", { class: "error" }, err.message)); }
  if (!data.months.length) return card(title, sub, h("p", { class: "muted" }, "No cloud spending in the last 12 months."));
  const names = Object.fromEntries(people.filter(Boolean).map(u => [u.id, u.name || `Person ${u.id}`]));
  const who = id => id === 0 ? "Everyone (background)" : (names[id] || `Person ${id}`);
  const label = op => SPEND_LABELS[op] || (OPS.find(o => o[0] === op) || [0, op])[1];
  const monthName = m => new Date(`${m}-01T12:00:00`).toLocaleDateString(undefined, { month: "long", year: "numeric" });
  const maxMonth = Math.max(0.0001, ...data.months.map(m => m.cost_usd));
  const breakdown = (rows, name) => h("table", { class: "grid spend-detail" },
    h("thead", null, h("tr", null, [name, "Requests", "Cost"].map(t => h("th", null, t)))),
    h("tbody", null, rows.map(r => h("tr", null, h("td", null, name === "Operation" ? label(r.name) : r.name),
      h("td", { class: "n" }, num(r.requests)), h("td", { class: "n" }, usd(r.cost_usd))))));
  const person = (m, p) => {
    const detail = h("tr", { hidden: true }, h("td", { colspan: 5 },
      h("div", { class: "spend-breakdown" }, breakdown(p.by_model, "Model"), breakdown(p.by_operation, "Operation"))));
    const row = h("tr", { class: "clickable", title: "Show models and operations", onclick: () => { detail.hidden = !detail.hidden; } },
      h("td", null, who(p.user_id)),
      h("td", { class: "n" }, m.cost_usd > 0 ? `${Math.round((p.cost_usd / m.cost_usd) * 100)}%` : "–"),
      h("td", { class: "n" }, num(p.requests)),
      h("td", { class: "n" }, num(p.input_tokens + p.output_tokens)),
      h("td", { class: "n" }, usd(p.cost_usd)));
    return [row, detail];
  };
  return card(title, sub,
    h("div", { class: "bars", title: "Spending per month" }, [...data.months].reverse().map(m =>
      h("div", { class: "bar", style: `height:${Math.max(2, (m.cost_usd / maxMonth) * 48)}px`, title: `${monthName(m.month)}: ${usd(m.cost_usd)}` }))),
    ...data.months.map(m => h("div", { class: "spend-month" },
      h("h3", null, monthName(m.month), h("span", { class: "muted" }, ` · ${usd(m.cost_usd)} · ${num(m.requests)} requests`)),
      h("table", { class: "grid" },
        h("thead", null, h("tr", null, ["Person", "Share", "Requests", "Tokens", "Cost"].map(t => h("th", null, t)))),
        h("tbody", null, m.people.flatMap(p => person(m, p)))))));
}

function modelSelect(value, list, defaultLabel) {
  const options = [["", defaultLabel], ...list.map(m => [m, m])];
  if (value && !list.includes(value)) options.push([value, value]);
  return h("select", null, options.map(([v, label]) => h("option", { value: v, selected: v === (value || "") }, label)));
}

function modelsCard(config, status, cloudEp, cloudList) {
  const rows = OPS.map(([name, label, usesAI]) => {
    const s = config[name], st = status.enrichers[name] || {};
    const enabled = h("input", { type: "checkbox", checked: s.enabled });
    const local = usesAI ? h("input", { type: "text", value: s.model, size: 14, title: usesAI === "cloud" ? "Cloud model used for this step" : "Local (Ollama) model" }) : null;
    const cloudSel = usesAI === true ? modelSelect(s.cloud_model, cloudList, `Endpoint default (${cloudEp ? cloudEp.model : "none"})`) : null;
    const note = h("span", { class: "save-note" });
    const progress = `${num(st.done)} done` + (st.pending ? ` · ${num(st.pending)} to do` : "") + (st.failed ? ` · ${num(st.failed)} failed` : "");
    return h("tr", null,
      h("td", null, h("div", { class: "op" }, label), h("div", { class: "muted small" }, progress)),
      h("td", { class: "c" }, enabled),
      h("td", null, local || h("span", { class: "muted" }, s.model || "built in")),
      h("td", null, cloudSel || h("span", { class: "muted" }, usesAI === "cloud" ? `cloud only (endpoint ${s.endpoint}); the model is on the left` : "local only")),
      h("td", null, h("button", { class: "btn small", onclick: async () => {
        const changes = { enabled: enabled.checked };
        if (local && local.value.trim() !== s.model) {
          if (!confirm(`Changing the ${usesAI === "cloud" ? "" : "local "}model redoes every ${label.toLowerCase()} result. Continue?`)) return;
          changes.model = local.value.trim();
        }
        if (cloudSel) changes.cloud_model = cloudSel.value;
        try { await send("PATCH", `/admin/config/enrichers/${name}`, changes); flash(note, "Saved"); }
        catch (err) { flash(note, err.message, false); }
      } }, "Save"), note));
  });
  return card("Models by operation",
    "Local model: an Ollama model name, run on the GPU agent or on the NAS (an agent running Basalt uses its own model whatever is named here). Cloud model: used when a request falls through to the cloud endpoint. Changing the cloud model doesn't redo existing results. Cloud-only steps (next steps, image descriptions) always run on the cloud endpoint.",
    h("table", { class: "grid" },
      h("thead", null, h("tr", null, ["Operation", "On", "Local model", "Cloud model", ""].map(t => h("th", null, t)))),
      h("tbody", null, rows)));
}

// Settings › AI models: what Focus, Ask and PR reviews send to a model, with their models and switches in one place
async function hubAiCard(endpoints, cloudList) {
  let s;
  try { s = (await api(`${HUB}/admin`)).settings; } catch (err) { return card("AI in Focus, Ask and reviews", "", h("div", { class: "error" }, err.message)); }
  const note = h("span", { class: "save-note" });
  const listId = "hub-model-list";
  const models = h("datalist", { id: listId }, [...new Set([...cloudList, s.planner_model, s.review_model, s.ask_model, s.coding_model].filter(Boolean))].map(m => h("option", { value: m })));
  const modelInput = v => h("input", { value: v, size: 22, list: listId });
  const planner = modelInput(s.planner_model), review = modelInput(s.review_model), ask = modelInput(s.ask_model);
  const coding = h("input", { value: s.coding_model || "", size: 22, list: listId, placeholder: "none" });
  const codingEndpoint = h("select", { title: "The endpoint the coding model runs on" },
    h("option", { value: "", selected: !s.coding_endpoint }, "same endpoint as the rest"),
    [...new Set([s.coding_endpoint, ...endpoints.map(e => e.name)].filter(Boolean))].map(n => h("option", { value: n, selected: n === s.coding_endpoint }, n)));
  const steps = h("input", { type: "number", min: 1, max: 20, value: s.ask_max_steps, style: "width:4em" });
  const assess = h("input", { type: "checkbox", checked: !!s.priority_ai });
  const summ = h("input", { type: "checkbox", checked: s.priority_summary !== false });
  const endpoint = h("select", null, [...new Set([s.review_endpoint, ...endpoints.map(e => e.name)])].map(n => h("option", { value: n, selected: n === s.review_endpoint }, n)));
  const watched = (s.report_watch || []).length;
  const row = (what, detail, model, on, cost) => h("tr", null,
    h("td", null, h("div", { class: "op" }, what), h("div", { class: "muted small" }, detail)),
    h("td", { class: "c" }, on || h("span", { class: "muted small" }, "always")), h("td", null, model), h("td", { class: "muted small" }, cost));
  const same = () => h("span", { class: "muted small" }, "quick-task model ↑");
  return card("AI in Focus, Ask and reviews",
    "Everything outside search enrichment that sends text to a model. These go to the endpoint below (cloud: metered, counted in Spending), and each result is cached so the same text isn't sent twice. Changing a model affects new work only.",
    models,
    h("table", { class: "grid" },
      h("thead", null, h("tr", null, ["What", "On", "Model", "Cost"].map(t => h("th", null, t)))),
      h("tbody", null,
        row("Quick tasks (one model for all of these)", "Focus summaries, the AI assessment and automated reports below; planning a PR review and spotting duplicate comments; Ask's fallback when its own model returns nothing.", planner, null, "cheapest; most calls"),
        row("Focus: summary when you open a chat or email", "What they want from you and by when. Made once per message.", same(), summ, "one small call per message you open"),
        row("Focus: AI assessment of urgency and importance", "Rates open items 1-5 for urgency and importance, replacing the urgent-wording rule. Up to 25 items per call, at most every 10 minutes.", same(), assess, "a call every 10 minutes while Focus has unrated items"),
        row("Focus: automated reports", watched ? `Reads each watched report (${s.report_watch.join(", ")}) once into its status and numbers. Which reports, and the change thresholds: Focus › How priority is decided.` : "No reports are watched (Focus › How priority is decided).", same(),
          h("span", { class: "muted small" }, watched ? `${watched} watched` : "none watched"), "one call per report"),
        row("Ask", "The agent that searches your notes, chats and code to answer a question.", h("span", null, ask, h("label", { class: "inline muted small" }, " steps ", steps)), null, "several calls per question"),
        row("Ask: web search, code and MCP tools", "Each person turns these on in Settings › Ask tools, where an admin also decides who may and sets the search provider and limits.",
          h("span", { class: "muted small" }, "Ask's model"), h("a", { href: "#/admin?section=tools", class: "small" }, "Ask tools ›"), "Google search: $0.014 per search; SearXNG: free"),
        row("PR reviews", "The review itself, checking each finding, and judging replies to your comments.", review, null, "the largest calls; per review"),
        row("PR reviews: coding model (optional)", "Offered on a review's start page instead of the review model, for example a model made for code on its own endpoint. A review started on it keeps using it for checking findings and replies. Empty: not offered.",
          h("span", null, coding, " ", codingEndpoint), null, "per review, at that model's price")),
    ),
    h("div", { class: "row" }, h("label", null, "Endpoint for all of these", endpoint),
      h("button", { class: "btn primary small", onclick: async () => {
        try {
          await send("PATCH", `${HUB}/admin/settings`, { planner_model: planner.value.trim(), review_model: review.value.trim(), ask_model: ask.value.trim(),
            ask_max_steps: Number(steps.value), priority_ai: assess.checked, priority_summary: summ.checked, review_endpoint: endpoint.value,
            coding_model: coding.value.trim(), coding_endpoint: codingEndpoint.value });
          flash(note, "Saved"); lastListKey = null;
        } catch (err) { flash(note, err.message, false); }
      } }, "Save"), note));
}

function endpointsCard(endpoints, cloudList) {
  const items = endpoints.map((e, i) => {
    const health = e.healthy ? h("span", { class: "badge okb" }, "available")
      : e.healthy === null ? h("span", { class: "badge" }, "not checked yet") : h("span", { class: "badge warn" }, "unavailable");
    const lines = [];
    if (e.type === "agent") {
      const agents = Object.entries(e.agents || {});
      lines.push(agents.length ? "Agents: " + agents.map(([n, s]) => `${n} (seen ${s}s ago)`).join(", ") : "No agent has checked in.");
      lines.push(`${num(e.completed_jobs)} jobs done since the enricher started`);
    } else if (e.type === "ollama") {
      lines.push(`${e.url} · ${e.num_thread || "default"} threads · ${num(e.requests)} requests since start`);
    } else {
      lines.push(`${e.base_url || "Claude API"} · ${num(e.requests)} requests since start`);
    }
    if (e.last_error && !e.healthy) lines.push(`Reason: ${e.last_error}`);
    const body = [h("div", { class: "ep-head" }, h("b", null, `${i + 1}. ${e.name}`), h("span", { class: "muted" }, ` ${e.type}`), " ", health),
      ...lines.map(l => h("div", { class: "muted small" }, l))];
    if (e.type === "agent" || e.type === "ollama") {  // one context size for every request, so the model isn't reloaded
      const ctx = h("input", { type: "number", min: 2048, max: 131072, step: 1024, value: e.context || 8192, style: "width:8em" });
      const note = h("span", { class: "save-note" });
      body.push(h("div", { class: "row" },
        h("label", { title: "Every request runs at this size, so the model stays loaded; a longer prompt is cut in the middle. Home Assistant's Ollama integration uses 8192 by default: the same size lets both share the loaded model." },
          "Context window (tokens)", ctx),
        h("button", { class: "btn small", onclick: async () => {
          try { await send("PATCH", `/admin/config/endpoints/${encodeURIComponent(e.name)}`, { context: Number(ctx.value) }); flash(note, "Saved"); }
          catch (err) { flash(note, err.message, false); }
        } }, "Save"), note));
    }
    if (e.type === "openai" || e.type === "anthropic") {
      const sel = modelSelect(e.model, cloudList, e.model);
      const effort = h("select", null, ["", "none", "low", "medium", "high"].map(v =>
        h("option", { value: v, selected: v === (e.reasoning_effort || "") }, v || "provider default")));
      const key = h("input", { type: "password", placeholder: e.api_key_set ? "Key is set; paste a new one to replace it" : "Paste API key",
        autocomplete: "off", spellcheck: "false" });
      const note = h("span", { class: "save-note" });
      body.push(h("div", { class: "row" },
        h("label", null, "Default model", sel), e.type === "openai" ? h("label", null, "Thinking", effort) : null,
        h("button", { class: "btn small", onclick: async () => {
          const changes = { model: sel.value || e.model };
          if (e.type === "openai") changes.reasoning_effort = effort.value;
          try { await send("PATCH", `/admin/config/endpoints/${encodeURIComponent(e.name)}`, changes); flash(note, "Saved"); }
          catch (err) { flash(note, err.message, false); }
        } }, "Save model"), note));
      const keyNote = h("span", { class: "save-note" });
      body.push(h("div", { class: "row" },
        h("label", { class: "grow" }, `API key ${e.api_key_set ? "(set)" : "(not set)"}`, key),
        h("button", { class: "btn small", onclick: async () => {
          const v = key.value.trim();
          if (v.length < 20) return flash(keyNote, "That doesn't look like a key", false);
          try {
            await send("PATCH", `/admin/config/endpoints/${encodeURIComponent(e.name)}`, { api_key: v });
            key.value = ""; flash(keyNote, `Saved key ending …${v.slice(-4)}`); setTimeout(viewAdmin, 800);
          } catch (err) { flash(keyNote, err.message, false); }
        } }, e.api_key_set ? "Replace key" : "Save key"), keyNote),
        h("div", { class: "muted small" }, "Keys are stored on the NAS and never shown again."));
    }
    return h("div", { class: "ep" }, body);
  });
  return card("AI endpoints, in priority order",
    "Each request goes to the first available endpoint: your PC's GPU while its agent checks in, then the NAS, then the cloud.",
    ...items);
}

// Prices and caps per model. Flash models share the overall limits only; every other model also has its own daily and
// monthly cap (its own row, else the default for other models), so one expensive model can't use the whole budget.
const isFlash = m => /flash/i.test(m || "");
function pricesCard(cloud, cloudEp, cloudList) {
  const st = cloud.settings, prices = st.prices || {}, caps = st.model_limits || {}, spent = cloud.by_model || {};
  const today = new Date(Date.now() - new Date().getTimezoneOffset() * 60000).toISOString().slice(0, 10);
  const num0 = (v, step) => h("input", { type: "number", min: 0, step, value: v ?? "", style: "width:6em" });
  const note = h("span", { class: "save-note" });

  // the price list: one row per model and effective day; a call is charged at its model's latest row on or before its day
  const listId = "price-models";
  const models = h("datalist", { id: listId }, [...new Set([...cloudList, ...(st.price_list || []).map(r => r[0])])].sort().map(m => h("option", { value: m })));
  const tbody = h("tbody");
  const priceRows = [];
  const status = () => {
    const live = {};  // each model's row in effect today
    for (const r of priceRows) {
      const m = r.model.value.trim(), d = r.day.value;
      if (m && d && d <= today && (!live[m] || d > live[m].day.value)) live[m] = r;
    }
    for (const r of priceRows) {
      const m = r.model.value.trim(), d = r.day.value;
      r.badge.textContent = !m || !d ? "" : d > today ? "scheduled" : live[m] === r ? "in effect" : "earlier";
      r.badge.className = "badge" + (d > today ? " warn" : live[m] === r ? " okb" : "");
    }
  };
  const addRow = row => {
    const r = { model: h("input", { type: "text", list: listId, value: row[0], placeholder: "model", style: "width:15em", oninput: status }),
      day: h("input", { type: "date", value: row[1], onchange: status }),
      price: [num0(row[2], "0.01"), num0(row[3], "0.01")], badge: h("span", { class: "badge" }) };
    r.tr = h("tr", null, h("td", null, r.model), h("td", null, r.day), h("td", null, r.price[0]), h("td", null, r.price[1]), h("td", null, r.badge),
      h("td", null, h("button", { class: "btn small", title: "Remove this price", onclick: () => {
        priceRows.splice(priceRows.indexOf(r), 1); r.tr.remove(); status(); } }, "Remove")));
    priceRows.push(r);
    tbody.append(r.tr);
  };
  for (const row of st.price_list || []) addRow(row);
  status();
  const priceTable = h("table", { class: "grid" },
    h("thead", null, h("tr", null, ["Model", "Effective from", "Input", "Output", "", ""].map(t => h("th", null, t)))), tbody);

  // caps and spend per model
  const names = [...new Set([...(st.price_list || []).map(r => r[0]), ...Object.keys(caps), ...(cloudEp ? [cloudEp.model] : [])])].sort();
  const used = m => spent[m] || { today_usd: 0, month_usd: 0 };
  const capInputs = {};
  const capRows = names.map(m => {
    const flash = isFlash(m), cap = caps[m] || null, u = used(m), pr = prices[m];
    const eff = flash ? null : cap || st.other_model_limit;
    capInputs[m] = flash ? null : [num0(cap ? cap[0] : "", "0.5"), num0(cap ? cap[1] : "", "1")];
    if (capInputs[m]) { capInputs[m][0].placeholder = st.other_model_limit[0]; capInputs[m][1].placeholder = st.other_model_limit[1]; }
    const over = eff && (u.today_usd >= eff[0] || u.month_usd >= eff[1]);
    return h("tr", null,
      h("td", null, m, pr ? "" : h("span", { class: "badge warn", style: "margin-left:6px" }, "no price"),
        over ? h("span", { class: "badge warn", style: "margin-left:6px" }, "cap reached") : null),
      h("td", { class: "muted small" }, pr ? `${usd(pr[0])} / ${usd(pr[1])}` : "$2 / $12 (unpriced)"),
      flash ? h("td", { colspan: 2, class: "muted small" }, "Flash: shares the overall limits") : h("td", null, capInputs[m][0]),
      flash ? null : h("td", null, capInputs[m][1]),
      h("td", { class: "n" }, usd(u.today_usd), eff ? h("span", { class: "muted small" }, ` / ${usd(eff[0])}`) : null),
      h("td", { class: "n" }, usd(u.month_usd), eff ? h("span", { class: "muted small" }, ` / ${usd(eff[1])}`) : null));
  });
  const other = [num0(st.other_model_limit[0], "0.5"), num0(st.other_model_limit[1], "1")];
  capRows.push(h("tr", null, h("td", null, h("i", null, "Any other non-Flash model")), h("td", { class: "muted small" }, "unpriced: $2 / $12"),
    h("td", null, other[0]), h("td", null, other[1]), h("td"), h("td")));

  return card("Models: prices and caps",
    "Prices are USD per million tokens (thinking tokens count as output); check Google's pricing page (ai.google.dev/gemini-api/docs/pricing). A model can have several prices, each from its own day: a call is charged at the price in effect on its day, so add a row with a future date when Google announces a change. Each call's cost is worked out when it is made and kept, so editing prices never changes earlier days or months.",
    models, priceTable,
    h("div", { class: "row" }, h("button", { class: "btn", onclick: () => { addRow(["", today, "", ""]); status(); priceRows.at(-1).model.focus(); } }, "Add a price")),
    h("h3", null, "Caps"),
    h("p", { class: "sub" }, "Flash models share the overall daily and monthly limits above. Every other model also has its own cap per day and month (empty: the default for other models), so it can't use up the whole budget; its spend still counts toward the overall limits."),
    h("table", { class: "grid" }, h("thead", null, h("tr", null, ["Model", "Price today", "Own cap / day", "Own cap / month", "Today", "This month"].map(t => h("th", null, t)))), h("tbody", null, capRows)),
    h("div", { class: "row" },
      h("button", { class: "btn primary", onclick: async () => {
        const body = { price_list: [], model_limits: {}, other_model_limit: [+other[0].value || 0, +other[1].value || 0] };
        for (const r of priceRows) {
          const m = r.model.value.trim();
          if (!m && !r.price[0].value && !r.price[1].value) continue;  // an empty added row
          body.price_list.push([m, r.day.value, +r.price[0].value || 0, +r.price[1].value || 0]);
        }
        for (const [m, x] of Object.entries(capInputs)) {
          if (x) body.model_limits[m] = x[0].value !== "" && x[1].value !== "" ? [+x[0].value, +x[1].value] : null;
        }
        try { await send("PATCH", "/admin/cloud", body); flash(note, "Saved"); viewAdmin(); }
        catch (err) { flash(note, err.message, false); }
      } }, "Save prices and caps"), note));
}

// ---------------------------------------------------------------- notes: the note store

const DAILY_BODY = "## Meetings\n\n\n## To-dos\n- [ ] \n\n## Notes\n\n";

// Small Markdown renderer for the preview. Builds DOM nodes only (no HTML strings), like the rest of the UI.
function mdInline(text, noteId) {
  const out = [];
  const re = /(!\[([^\]]*)\]\(([^)\s]+)\))|(\[([^\]]+)\]\((https?:\/\/[^)\s]+|files\/[A-Za-z0-9][A-Za-z0-9._-]*)\))|(\*\*([^*]+)\*\*)|(`([^`]+)`)|(\*([^*\s][^*]*)\*)/g;
  let last = 0, m;
  while ((m = re.exec(text))) {
    if (m.index > last) out.push(...inline(text.slice(last, m.index)));
    if (m[1]) {
      const src = /^https?:\/\//.test(m[3]) ? m[3] : `${mdFilesBase || `${API}${HUB}/notes/${encodeURIComponent(noteId)}/`}${m[3].replace(/^\.?\//, "")}`;
      out.push(h("img", { class: "note-img", src, alt: m[2], loading: "lazy", onclick: () => lightbox(src) }));
    } else if (m[4] && m[6].startsWith("files/")) {  // a document's own file: a download from the hub
      if (mdFilesBase) out.push(h("a", { href: `${mdFilesBase}${m[6]}`, download: m[6].slice(6) }, m[5]));
      else out.push(...inline(m[5]));
    } else if (m[4]) out.push(h("a", { href: m[6], target: "_blank", rel: "noopener noreferrer" }, m[5]));
    else if (m[7]) out.push(h("strong", null, m[8]));
    else if (m[9]) out.push(h("code", null, m[10]));
    else if (m[11]) out.push(h("em", null, m[12]));
    last = m.index + m[0].length;
  }
  if (last < text.length) out.push(...inline(text.slice(last)));
  return out;
}

// Notes are written line by line, but standard Markdown (the visual editor) joins consecutive lines into a paragraph
// and folds a line after a list item into it: separate standalone lines with a blank line (list items, table rows
// and quotes stay together; code blocks stay as they are)
function toCommonMark(md) {
  const kind = l => !l.trim() ? "blank" : /^\s*([-*+]|\d+\.)\s/.test(l) ? "list" : /^\s*\|/.test(l) ? "table" : /^>/.test(l) ? "quote" : "text";
  const out = [];
  let fence = false, prev = "blank";
  for (const line of md.split("\n")) {
    if (/^\s*```/.test(line)) {
      if (!fence && prev !== "blank") out.push("");
      fence = !fence; out.push(line); prev = fence ? "code" : "text"; continue;
    }
    if (fence) { out.push(line); continue; }
    const k = kind(line);
    if (k !== "blank" && prev !== "blank" && !(k === prev && ["list", "table", "quote"].includes(k))) out.push("");
    out.push(line);
    prev = k;
  }
  return out.join("\n");
}

function renderMarkdown(md, noteId, onToggle, filesBase) {
  mdFilesBase = filesBase || null;
  try { return renderMarkdownLines(md, noteId, onToggle); } finally { mdFilesBase = null; }
}
let mdFilesBase = null;  // set while rendering a note whose files are served from elsewhere

function renderMarkdownLines(md, noteId, onToggle) {
  const out = [];
  const lines = md.split("\n");
  let list = null, code = null, table = null;
  const flush = () => { if (list) { out.push(list); list = null; } };
  const cells = l => l.trim().replace(/^\||\|$/g, "").split(/(?<!\\)\|/).map(c => c.trim().replace(/\\\|/g, "|"));
  const drawTable = t => h("table", { class: "md-table" }, h("thead", null, h("tr", null, t.head.map(c => h("th", null, mdInline(c, noteId))))),
    h("tbody", null, t.rows.map(r => h("tr", null, r.map(c => h("td", null, mdInline(c, noteId)))))));
  lines.forEach((line, i) => {
    if (code) {
      if (/^```/.test(line)) { out.push(h("pre", { class: "md-code" }, code.join("\n"))); code = null; }
      else code.push(line);
      return;
    }
    if (/^```/.test(line)) { flush(); code = []; return; }
    if (table) {
      if (/^\s*\|/.test(line)) { if (!/^\s*\|[\s:|-]+\|\s*$/.test(line)) table.rows.push(cells(line)); return; }
      out.push(drawTable(table)); table = null;
    }
    if (/^\s*\|/.test(line) && /^\s*\|[\s:|-]+\|\s*$/.test(lines[i + 1] || "")) { flush(); table = { head: cells(line), rows: [] }; return; }
    let m;
    // a leading backslash only stops Markdown reading the line as syntax ("\# not a heading"): plain text
    if ((m = line.match(/^(\s*)\\([#>*+\-\d].*)$/))) { flush(); out.push(h("p", null, mdInline(m[2], noteId))); return; }
    if ((m = line.match(/^(#{1,4})\s+(.*)$/))) { flush(); out.push(h("h" + Math.min(4, m[1].length + 1), { class: "md-h" }, mdInline(m[2], noteId))); return; }
    if ((m = line.match(/^\s*[-*+]\s+\[([ xX])\]\s?(.*)$/))) {
      flush();
      const done = m[1].toLowerCase() === "x";
      out.push(h("div", { class: "check" + (done ? " done" : "") },
        h("button", { class: "box clickable", type: "button", title: done ? "Mark as not done" : "Mark as done",
          onclick: () => onToggle && onToggle(i) }, done ? "✓" : ""),
        h("span", { class: "text" }, mdInline(m[2], noteId))));
      return;
    }
    if ((m = line.match(/^\s*([-*+]|\d+\.)\s+(.*)$/))) {
      const ordered = /\d/.test(m[1]);
      if (!list || list.tagName !== (ordered ? "OL" : "UL")) { flush(); list = h(ordered ? "ol" : "ul"); }
      list.append(h("li", null, mdInline(m[2], noteId)));
      return;
    }
    if (/^\s*(---|\*\*\*)\s*$/.test(line)) { flush(); out.push(h("hr")); return; }
    if ((m = line.match(/^>\s?(.*)$/))) { flush(); out.push(h("blockquote", null, mdInline(m[1], noteId))); return; }
    if (!line.trim()) { flush(); return; }
    flush();
    out.push(h("p", null, mdInline(line, noteId)));
  });
  if (code) out.push(h("pre", { class: "md-code" }, code.join("\n")));
  if (table) out.push(drawTable(table));
  flush();
  return out;
}

let notesCache = null;

// The Notes view still on screen, so moving between notes keeps its list: { kind, root, side, show(id) }
let notesView = null;

// ---- notes on this device: drafts and offline notes
// Every change in the note editor is also kept in this browser (localStorage) until the server has it, so nothing typed
// is lost when the server or the network is down, the page is left or the browser closes. New notes get their id here
// (in the server's form, see NoteStore.create), so a note written offline keeps its id and link when it reaches the
// server. What's waiting is sent when the server answers again: when the app opens, when the browser comes back online,
// and every SYNC_SECONDS while anything waits. The notes opened lately are kept too, so they open without the server;
// sw.js keeps the page itself, so the app opens offline.
const PENDING_KEY = "notesPending.v1", COPIES_KEY = "notesCopies.v1", LIST_KEY = "notesList.v1";
const OFFLINE_COPIES = 30, OFFLINE_COPY_CHARS = 300000, SYNC_SECONDS = 20, RETRY_MS = 10000;

const deviceNotes = {
  read(key, empty) { try { return JSON.parse(localStorage.getItem(key) || "null") || empty; } catch { return empty; } },
  write(key, value) { try { localStorage.setItem(key, JSON.stringify(value)); return true; } catch { return false; } },
  pending() { return this.read(PENDING_KEY, {}); },
  get(id) { return this.pending()[id] || null; },
  // keep a note's text until the server has it; rev counts the changes, so a save clears only what it sent
  put(id, entry) {
    const all = this.pending();
    all[id] = { ...entry, id, rev: (all[id]?.rev || 0) + 1 };
    let ok = this.write(PENDING_KEY, all);
    if (!ok) { this.write(COPIES_KEY, {}); ok = this.write(PENDING_KEY, all); }  // full: the copies of saved notes go first
    syncPill();
    return ok ? all[id] : null;
  },
  mark(id, fields) {
    const all = this.pending();
    if (all[id]) { Object.assign(all[id], fields); this.write(PENDING_KEY, all); }
    syncPill();
  },
  drop(id, rev) {
    const all = this.pending();
    if (all[id] && (rev === undefined || all[id].rev === rev)) { delete all[id]; this.write(PENDING_KEY, all); }
    syncPill();
  },
  // the notes opened lately, newest first, so they open without the server
  copy(n) {
    if (!n || !n.id || (n.body || "").length > OFFLINE_COPY_CHARS) return;
    const all = this.read(COPIES_KEY, {});
    all[n.id] = { id: n.id, title: n.title, notebook: n.notebook, tags: n.tags || [], body: n.body || "",
                  created: n.created, modified: n.modified, kept: Date.now() };
    const newest = Object.values(all).sort((a, b) => b.kept - a.kept);
    for (let keep = OFFLINE_COPIES; keep > 0; keep = Math.floor(keep / 2))
      if (this.write(COPIES_KEY, Object.fromEntries(newest.slice(0, keep).map(c => [c.id, c])))) return;
  },
  copyOf(id) { return this.read(COPIES_KEY, {})[id] || null; },
  forget(id) { const all = this.read(COPIES_KEY, {}); delete all[id]; this.write(COPIES_KEY, all); },
  saveList(r) { this.write(LIST_KEY, { at: Date.now(), notes: r.notes }); },
  list() { return this.read(LIST_KEY, null); },
};

function newNoteId() {
  const d = new Date(), pad = v => String(v).padStart(2, "0");
  const hex = [...crypto.getRandomValues(new Uint8Array(3))].map(b => b.toString(16).padStart(2, "0")).join("");
  return `n_${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}_${hex}`;
}

// Send a kept note to the server. A new one (local) is created with its own id; when the server already has it (the
// answer to an earlier try was lost), the text is saved over that. Any other note is saved over the version it started
// from (base), which fails with 409 when the note was changed elsewhere since.
// A refused save whose "other version" is text this same editor wrote before (e.trail: an answer lost when the server
// restarted, or another tab that sent what was kept here) isn't somebody else's change: it is saved over.
const textMark = n => {
  const s = JSON.stringify([(n.title || "").trim(), (n.notebook || "").trim(), (n.tags || []).map(t => t.trim()), (n.body || "").trimEnd()]);
  let a = 0x811c9dc5, b = 5381;
  for (let i = 0; i < s.length; i++) { a = Math.imul(a ^ s.charCodeAt(i), 0x01000193); b = (Math.imul(b, 33) + s.charCodeAt(i)) | 0; }
  return (a >>> 0).toString(36) + (b >>> 0).toString(36);
};
async function saveOver(e, fields) {
  const put = base => send("PUT", `${HUB}/notes/${encodeURIComponent(e.id)}`, { ...fields, base_modified: base });
  try { return await put(e.base); }
  catch (err) {
    if (err.status !== 409) throw err;
    const there = await api(`${HUB}/notes/${encodeURIComponent(e.id)}`), mark = textMark(there);
    if (mark === textMark(fields)) return there;  // already saved
    if (!(e.trail || []).includes(mark)) throw err;
    return await put(there.modified);
  }
}
const inFlight = new Set();  // notes being sent, so the editor and the background sync never send one twice at once
async function pushNote(e) {
  const fields = { title: e.title, notebook: e.notebook, tags: e.tags, body: e.body };
  inFlight.add(e.id);
  try {
    if (!e.local) return await saveOver(e, fields);
    const n = await send("POST", `${HUB}/notes`, { ...fields, id: e.id, created: e.created });
    if (!n.existed) return n;
    if (Math.abs(n.created - e.created) > 1e-3)
      throw Object.assign(new Error("Another note already has this note's id: copy the text into a new note."), { status: 409, taken: true });
    return await send("PUT", `${HUB}/notes/${encodeURIComponent(e.id)}`, { ...fields, base_modified: n.modified });
  } finally { inFlight.delete(e.id); }
}

// The note editor on screen: { id, active(), unsaved(), retry() }; its note is left to it, not to the background sync
let noteEditor = null;
const editingHere = id => !!noteEditor && noteEditor.active() && noteEditor.id === id;

let syncing = null;
function syncNotes() {
  if (syncing) return syncing;
  syncing = (async () => {
    if (noteEditor?.active()) noteEditor.retry();
    let changed = false;
    for (const e of Object.values(deviceNotes.pending())) {
      if (e.conflict || e.error || editingHere(e.id) || inFlight.has(e.id)) continue;
      try {
        const n = await pushNote(e);
        deviceNotes.drop(e.id, e.rev);
        deviceNotes.copy(n);
        changed = true;
      } catch (err) {
        if (unreachable(err)) break;
        deviceNotes.mark(e.id, err.status === 409 && !err.taken ? { conflict: true } : { error: err.message });
        changed = true;
      }
    }
    if (changed) { delete listCache[`${HUB}/notes`]; redrawNoteBadges(); }
  })().finally(() => { syncing = null; syncPill(); });
  return syncing;
}

function pendingBadge(e) {
  if (!e) return null;
  const [text, title] = e.conflict ? ["needs a choice", "Changed elsewhere too: open it to choose which text to keep"]
    : e.error ? ["not saved", e.error]
    : e.local ? ["on this device", "Not on the server yet: it's saved there when the server can be reached"]
    : ["not synced", "Changes kept on this device: they're saved when the server can be reached"];
  return h("span", { class: "badge pending" + (e.conflict || e.error ? " warn" : ""), title }, text);
}
function redrawNoteBadges() {
  const pend = deviceNotes.pending();
  document.querySelectorAll(".notes-side .note-item[data-id]").forEach(li => {
    li.querySelector(".badge.pending")?.remove();
    const b = pendingBadge(pend[li.dataset.id]);
    if (b) li.querySelector(".card-title")?.append(" ", b);
  });
}

// "2 notes waiting to sync" in the top bar (the open note says so itself, in the editor)
function syncPill() {
  const el = document.getElementById("sync");
  if (!el) return;
  const all = Object.values(deviceNotes.pending()).filter(e => !editingHere(e.id));
  const stuck = all.filter(e => e.conflict || e.error).length;
  el.hidden = !all.length;
  el.textContent = stuck ? `${plural(stuck, "note")} need${stuck === 1 ? "s" : ""} you` : `${plural(all.length, "note")} waiting to sync`;
  el.title = stuck ? "Open Notes: these couldn't be saved as they are" : "Kept on this device; saved when the server can be reached";
  el.classList.toggle("warn", !!stuck);
}

// The note list beside the editor can be hidden for more room (wide screens; phones show one or the other already)
function notesLayout(id) {
  const root = h("div", { class: "notes-layout" + (id ? " editing" : "") + (localStorage.getItem("notesSide") === "hidden" ? " side-hidden" : "") });
  const side = h("aside", { class: "notes-side" }), main = h("section", { class: "notes-main" });
  const toggle = h("button", { class: "side-toggle", type: "button" });
  const label = () => {
    const hidden = root.classList.contains("side-hidden");
    toggle.textContent = hidden ? "›" : "‹";
    toggle.title = hidden ? "Show the note list" : "Hide the note list";
    toggle.setAttribute("aria-label", toggle.title);
    toggle.setAttribute("aria-expanded", String(!hidden));
  };
  toggle.onclick = () => {
    localStorage.setItem("notesSide", root.classList.toggle("side-hidden") ? "hidden" : "shown");
    label();
  };
  label();
  root.append(side, toggle, main);
  return { root, side, main };
}
function reuseNotesView(kind, id) {
  const v = notesView;
  if (!v || v.kind !== kind || v.root.parentNode !== listPane || !v.fresh()) return false;
  v.root.classList.toggle("editing", !!id);
  v.side.querySelectorAll(".note-item").forEach(li => li.classList.toggle("selected", li.dataset.id === id));
  v.show(id);
  return true;
}

// The Notes list's filter: every word must match. "#sop" or "tag:sop" means a tag starting with sop; other words
// are found in the title, first line, notebook or tags.
function noteFilter(text) {
  const words = text.toLowerCase().split(/\s+/).filter(Boolean).map(w => {
    const tag = w.match(/^(?:#|tag:)(.*)$/);
    return tag ? { tag: tag[1] } : { word: w };
  });
  return n => {
    const tags = (n.tags || []).map(t => t.toLowerCase());
    const hay = [n.title, n.preview, n.notebook, ...tags].join(" ").toLowerCase();
    return words.every(w => w.tag !== undefined ? tags.some(t => t.startsWith(w.tag)) : hay.includes(w.word));
  };
}

async function viewNotes(params) {
  const id = params.get("id");
  if (reuseNotesView("notes", id)) return;
  const { root, side, main } = notesLayout(id);
  mount(root);
  const show = noteId => noteId ? openEditor(main, noteId)
    : main.replaceChildren(h("div", { class: "empty" }, "Choose a note, or start a new one."));
  notesView = { kind: "notes", root, side, show, fresh: () => !!listCache[`${HUB}/notes`] && Date.now() - listCache[`${HUB}/notes`].at < 60000 };
  await drawNoteList(side, id);
  await show(id);
}

// A note requested on touch/press (before the tap finishes), used by the view that opens it a moment later
const early = new Map();
function prefetch(path) {
  if (!early.has(path)) { const req = api(path); req.catch(() => {}); early.set(path, { at: Date.now(), req }); }
}
function fetchNote(path) {
  const hit = early.get(path);
  early.delete(path);
  return hit && Date.now() - hit.at < 10000 ? hit.req : api(path);
}

// Note lists are kept briefly, so moving between notes doesn't download and redraw the whole list each time
const listCache = {};
async function cachedList(path, fresh) {
  const hit = listCache[path];
  if (!fresh && hit && Date.now() - hit.at < 60000) return hit.data;
  const data = await api(path);
  listCache[path] = { at: Date.now(), data };
  return data;
}

async function drawNoteList(side, currentId) {
  if (!listCache[`${HUB}/notes`]) loading(side);
  let r, away = null;  // away: when the list kept on this device is from, when the server can't be reached
  try { r = await cachedList(`${HUB}/notes`); deviceNotes.saveList(r); }
  catch (err) {
    if (!unreachable(err)) return failed(side, err);
    const kept = deviceNotes.list();
    r = { notes: kept?.notes || [] };
    away = kept?.at || 0;
  }
  // notes waiting on this device: new ones first among their dates, changed ones with the text kept here
  const pend = deviceNotes.pending();
  const onServer = new Set(r.notes.map(n => n.id));
  const summary = e => ({ id: e.id, title: e.title, notebook: e.notebook, tags: e.tags, created: e.created, modified: e.modified,
    preview: ((e.body || "").split("\n").find(l => l.trim()) || "").replace(/^[#\s]+|[#\s]+$/g, "").slice(0, 160) });
  r = { ...r, notes: [...Object.values(pend).filter(e => !onServer.has(e.id)).map(summary),
                      ...r.notes.map(n => (pend[n.id] ? { ...n, ...summary(pend[n.id]) } : n))].sort((a, b) => b.modified - a.modified) };
  notesCache = r.notes;
  const filter = h("input", { type: "search", placeholder: "Filter… #tag", "aria-label": "Filter notes",
    title: "Words match the title, first line, notebook and tags. #sop or tag:sop shows only notes with a tag starting with sop. Several words: all must match." });
  const list = h("ul", { class: "note-list" });
  const byTag = t => { filter.value = "#" + t; draw(); filter.focus(); };
  const typeSel = h("select", { class: "note-type", "aria-label": "Note type", title: "Only notes of this type",
    onchange: () => { localStorage.setItem("noteType", typeSel.value); draw(); } },
    [["", "All notes"], ["daily", "Daily notes"], ["one_on_one", "1:1s"], ["todo", "With open to-dos"], ["note", "Other notes"]]
      .map(([v, l]) => h("option", { value: v }, l)));
  typeSel.value = localStorage.getItem("noteType") || "";
  const draw = () => {
    const match = noteFilter(filter.value), type = typeSel.value;
    list.replaceChildren(...r.notes.filter(n => match(n) && (!type || (n.types || ["note"]).includes(type))).map(n =>
      h("li", { class: "note-item" + (n.id === currentId ? " selected" : ""), tabindex: 0, "data-id": n.id,
        onpointerdown: () => prefetch(`${HUB}/notes/${encodeURIComponent(n.id)}`),
        onclick: () => go("notes", { id: n.id }), onkeydown: e => { if (e.key === "Enter") go("notes", { id: n.id }); } },
        h("div", { class: "card-title" }, veil(n.title || "(untitled)", hubNoteDocId(n.id), true), pend[n.id] ? " " : null, pendingBadge(pend[n.id])),
        h("div", { class: "meta" }, h("span", null, fmtDateTime(n.modified)),
          n.notebook ? h("span", null, n.notebook) : null,
          ...(n.tags || []).map(t => h("button", { type: "button", class: "tag-chip", title: `Only notes tagged ${t}`,
            onclick: e => { e.stopPropagation(); byTag(t); } }, "#" + t))),
        n.preview ? veil(h("div", { class: "muted small" }, n.preview), hubNoteDocId(n.id)) : null)));
    if (!r.notes.length) list.replaceChildren(h("li", { class: "muted small", style: "padding:10px" }, "No notes yet."));
    else if (!list.children.length) list.replaceChildren(h("li", { class: "muted small", style: "padding:10px" }, "No note matches."));
  };
  filter.addEventListener("input", draw);
  draw();
  side.replaceChildren(
    away !== null
      ? h("div", { class: "offline-note" }, h("b", null, "Can't reach the server. "),
          away ? `This list is from ${fmtDateTime(away / 1000)}. ` : "",
          "New notes and changes are kept on this device and saved when the server is back. Only the notes opened here lately open until then.")
      : "",
    h("div", { class: "row-btns" },
      h("button", { class: "btn primary small", onclick: () => newNote({ title: "", body: "" }) }, "New note"),
      h("button", { class: "btn small", onclick: () => {
        const d = new Date();
        newNote({ title: `Daily ${d.getMonth() + 1}/${d.getDate()}/${String(d.getFullYear()).slice(2)}`, notebook: "Daily Notes", body: DAILY_BODY });
      } }, "New daily note")),
    h("div", { class: "note-filters" }, filter, typeSel), list);
}


async function newNote(data) {
  const now = Date.now() / 1000, id = newNoteId();
  const fields = { title: data.title || "", notebook: data.notebook || "", tags: data.tags || [], body: data.body || "" };
  try {
    const n = await send("POST", `${HUB}/notes`, { ...fields, id, created: now });
    deviceNotes.copy(n);
  } catch (err) {
    if (!unreachable(err)) return alert(err.message);
    // offline: the note starts on this device and is saved on the server when it's back
    if (!deviceNotes.put(id, { ...fields, created: now, modified: now, local: true, base: null }))
      return alert("Can't reach the server, and this browser couldn't keep a new note (its storage is full).");
  }
  delete listCache[`${HUB}/notes`];
  go("notes", { id });
}

async function openEditor(main, id) {
  loading(main);
  if (inFlight.has(id)) await syncing;  // being sent in the background: open what the server then has
  const kept = deviceNotes.get(id);  // text kept on this device that hasn't reached the server
  let n, reach = true;
  try { n = await fetchNote(`${HUB}/notes/${encodeURIComponent(id)}`); deviceNotes.copy(n); }
  catch (err) {
    reach = !unreachable(err);
    const copy = deviceNotes.copyOf(id);
    if (kept?.local && (err.status === 404 || !reach)) n = { ...kept, files: [] };
    else if (!reach && (kept || copy)) n = { files: [], ...(copy || { ...kept, modified: kept.base }) };
    else return failed(main, reach ? err : new Error("Can't reach the server, and this note isn't kept on this device (only the notes opened here lately are). It opens when the server is back."));
  }
  const from = kept || n;
  let base = kept && !kept.local ? kept.base : n.modified, local = !!kept?.local, offline = !reach, keptOk = true;
  let dirty = false, timer = null, saving = false, conflict = false;
  const me = { id };
  const gone = () => noteEditor !== me || !main.isConnected;  // another note or page took its place
  const notice = !reach
    ? (local ? "Can't reach the server. This note is only on this device for now; it's saved on the server when it's back."
      : `Can't reach the server. This is ${kept ? "your text kept on this device" : `the copy kept on this device from ${fmtDateTime(n.modified)}`}; changes are kept here and saved when the server is back.`)
    : kept ? (local ? "This note hadn't reached the server yet; saving it now." : "Changes made on this device hadn't reached the server; they're back in the editor and being saved.") : "";
  const offlineBar = h("div", { class: "ed-offline", hidden: !notice }, notice);
  const conflictBar = h("div", { class: "ed-conflict", hidden: true });
  const compare = h("div", { class: "ed-compare", hidden: true });
  const title = h("input", { class: "ed-title", value: from.title, placeholder: "Title" });
  const notebook = h("input", { value: from.notebook, placeholder: "Notebook", list: "nb-list" });
  const tags = h("input", { value: (from.tags || []).join(", "), placeholder: "Tags, comma separated" });
  const body = h("textarea", { class: "ed-body", spellcheck: "true", placeholder: "Write in Markdown: # heading, - list, - [ ] to-do, **bold**, paste images…" });
  body.value = from.body;
  const status = h("span", { class: "muted small" }, local ? "Not on the server yet" : offline ? "Kept on this device" : `Saved ${fmtTime(n.modified * 1000)}`);
  if (route().params.get("id") === id) crumb(from.title || "(untitled)");
  title.addEventListener("input", () => { if (!gone()) crumb(title.value || "(untitled)"); });
  const preview = h("div", { class: "note-body md-preview" });
  const fileInput = h("input", { type: "file", accept: "image/*,.pdf,.txt,.md,.docx,.xlsx,.pptx", hidden: true });
  let mode = localStorage.getItem("noteMode") || "visual";
  const panes = h("div", { class: "ed-panes" });
  // Visual mode: Milkdown (ui/vendor/milkdown.js, loaded the first time it's used) edits the same Markdown
  const visualHost = h("div", { class: "ed-visual note-body md-preview" });
  const filesPrefix = `${API}${HUB}/notes/${encodeURIComponent(id)}/`;  // a note's own files: files/<name> in the Markdown
  const toVisual = md => toCommonMark(md).replace(/\]\((files\/[^)\s]+)/g, (_m, f) => `](${filesPrefix}${f}`);
  const fromVisual = md => md.split(`](${filesPrefix}files/`).join("](files/");
  let vis = null, visLoading = null, visMd = null;
  async function ensureVisual() {
    if (vis) return vis;
    if (!visLoading) visLoading = (async () => {
      if (!document.querySelector('link[href="vendor/milkdown.css"]'))
        document.head.append(h("link", { rel: "stylesheet", href: "vendor/milkdown.css" }));
      const mod = await import("./vendor/milkdown.js");
      visualHost.replaceChildren();
      visMd = body.value;
      vis = await mod.create({ root: visualHost, value: toVisual(body.value),
        onChange: md => { visMd = fromVisual(md); body.value = visMd; changed(); },
        onUpload: async file => { const r = await uploadFile(file); return r && { href: filesPrefix + r.link, name: r.name, image: file.type.startsWith("image/") }; } });
      return vis;
    })().catch(err => {
      visLoading = null;
      visualHost.replaceChildren(h("div", { class: "error" }, `The visual editor didn't load (${err.message}). Use Markdown.`));
      throw err;
    });
    return visLoading;
  }

  const draw = () => {
    if (mode !== "visual") preview.replaceChildren(...renderMarkdown(body.value, id, toggleLine));
    panes.className = "ed-panes " + mode;
    modeBtns.querySelectorAll("button").forEach(b => b.classList.toggle("on", b.dataset.mode === mode));
    // the text changed outside the visual editor (Markdown mode, history, a conflict choice): show it there
    if (mode === "visual") ensureVisual().then(v => { if (body.value !== visMd) { visMd = body.value; v.set(toVisual(body.value)); } }).catch(() => {});
  };
  const toggleLine = i => {
    const lines = body.value.split("\n");
    lines[i] = lines[i].replace(/\[([ xX])\]/, (_m, c) => (c.trim() ? "[ ]" : "[x]"));
    body.value = lines.join("\n");
    changed();
  };
  // the editor's text as it would be kept or sent
  let trail = kept ? [...(kept.trail || []), textMark(kept)] : [];  // marks of the texts written here since the last save
  const current = () => {
    const e = { id, title: title.value, notebook: notebook.value, tags: tags.value.split(",").map(t => t.trim()).filter(Boolean),
      body: body.value, base, local, created: n.created || Date.now() / 1000, modified: Date.now() / 1000 };
    const mark = textMark(e);
    if (trail[trail.length - 1] !== mark) trail = [...trail, mark].slice(-300);
    return { ...e, trail };
  };
  const keep = () => { const e = deviceNotes.put(id, current()); keptOk = !!e; return e; };
  const notKept = " (not kept on this device: its storage is full; don't close this page)";
  const changed = () => {
    dirty = true; draw(); clearTimeout(timer);
    keep();
    if (conflict) { status.textContent = "Not saved: choose how to resolve the conflict above"; return; }  // autosave waits
    status.textContent = (offline ? "Kept on this device; saved when the server is back" : "Editing…") + (keptOk ? "" : notKept);
    timer = setTimeout(save, offline ? RETRY_MS : 1500);
  };
  // Send the text to the server. Once another note or page has taken the editor's place, only what's kept on this
  // device is sent, once; the background sync (syncNotes) tries again after that.
  async function save() {
    clearTimeout(timer);
    if ((!dirty && !local) || saving) return;
    if (inFlight.has(id)) { timer = setTimeout(save, 1000); return; }
    const left = gone();
    const sent = left ? deviceNotes.get(id) : keep() || current();
    if (!sent) { dirty = false; return; }
    saving = true; dirty = false;
    if (!offline) { status.textContent = "Saving…"; status.className = "muted small"; }
    let retry = 0;
    try {
      const r = await pushNote(sent);
      base = r.modified; local = false; offline = false;
      const now = deviceNotes.get(id);
      if (now && now.rev !== sent.rev && !left) deviceNotes.put(id, { ...now, base, local: false });  // typed while it was sent
      else deviceNotes.drop(id, now?.rev);
      deviceNotes.copy(r);
      offlineBar.hidden = true;
      delete listCache[`${HUB}/notes`];
      status.textContent = `Saved ${fmtTime(r.modified * 1000)}`;
      status.className = "muted small";
      if (dirty) retry = 1500;
    } catch (err) {
      dirty = true;
      if (unreachable(err)) {
        offline = true;
        status.textContent = "Can't reach the server: kept on this device, saved when it's back" + (keptOk ? "" : notKept);
        status.className = "save-note warn";
        retry = RETRY_MS;
      } else {
        status.textContent = err.message;
        status.className = "save-note bad";
        if (err.status === 409 && !err.taken) showConflict();
      }
    } finally {
      saving = false;
      if (left) dirty = false;
      else if (retry && !conflict) timer = setTimeout(save, retry);
    }
  }

  // ---- changed elsewhere: show the other version, then keep mine, use theirs, or merge by hand
  function showConflict() {
    conflict = true;
    status.textContent = "Not saved: this note was changed elsewhere";
    conflictBar.hidden = false;
    conflictBar.replaceChildren(
      h("div", null, h("b", null, "This note was changed elsewhere since you opened it. "),
        "Your text is still here and hasn't been saved. Look at the other version, then choose."),
      h("div", { class: "row" },
        h("button", { class: "btn small primary", type: "button", onclick: () => showOther() }, "Show the other version"),
        h("button", { class: "btn small", type: "button", title: "Save your text; the other version goes into the note's history", onclick: () => keepMine() }, "Keep mine"),
        h("button", { class: "btn small", type: "button", title: "Put the other version in the editor; your text stays beside it to copy from", onclick: () => useTheirs() }, "Use theirs")));
  }
  async function latest() { return api(`${HUB}/notes/${encodeURIComponent(id)}`); }
  async function showOther() {
    let other;
    try { other = await latest(); } catch (err) { return alert(err.message); }
    showCompare(`The other version, saved ${fmtDateTime(other.modified)}`, other.body, body.value,
      "Lines marked + are only in the other version; − only in yours. Copy what you need into your text, then Keep mine.");
  }
  async function keepMine() {
    let other;
    try { other = await latest(); } catch (err) { return alert(err.message); }
    base = other.modified; conflict = false; conflictBar.hidden = true; compare.hidden = true; dirty = true;
    status.className = "muted small"; clearTimeout(timer); save();
  }
  async function useTheirs() {
    let other;
    try { other = await latest(); } catch (err) { return alert(err.message); }
    const mine = body.value;
    title.value = other.title; notebook.value = other.notebook; tags.value = other.tags.join(", "); body.value = other.body;
    base = other.modified; conflict = false; dirty = false; conflictBar.hidden = true;
    deviceNotes.drop(id);
    status.textContent = `Using the version saved ${fmtTime(other.modified * 1000)}`; status.className = "muted small";
    draw();
    showCompare("Your text (not saved)", mine, other.body,
      "Your version before you chose Use theirs. Copy anything you still need into the note.");
  }
  function showCompare(heading, text, against, hint) {
    const copyBtn = copyButton("Copy all", () => text);
    compare.hidden = false;
    compare.replaceChildren(
      h("div", { class: "row" }, h("b", { class: "grow" }, heading), copyBtn,
        h("button", { class: "btn small", type: "button", onclick: () => { compare.hidden = true; } }, "Close")),
      h("div", { class: "muted small" }, hint),
      h("div", { class: "ed-diff" }, lineDiff(against, text).map(([op, line]) =>
        h("div", { class: "diff-line " + (op === "+" ? "add" : op === "-" ? "del" : "same") },
          h("span", { class: "diff-op" }, op === " " ? "" : op === "+" ? "+" : "−"), line || "\u00a0"))));
    compare.scrollIntoView({ block: "nearest" });
  }
  const insert = (before, after = "", placeholder = "") => {
    const s0 = body.selectionStart, s1 = body.selectionEnd;
    const sel = body.value.slice(s0, s1) || placeholder;
    body.setRangeText(before + sel + after, s0, s1, "end");
    body.focus(); changed();
  };
  const lineStart = prefix => {
    const s0 = body.selectionStart;
    const start = body.value.lastIndexOf("\n", s0 - 1) + 1;
    body.setRangeText(prefix, start, start, "end");
    body.focus(); changed();
  };
  // change every line the selection touches: fn(line, index) gives the new line; the lines stay selected
  const lineRange = () => {  // [start, end) of the whole lines the selection touches
    const v = body.value, s0 = body.selectionStart, s1 = body.selectionEnd;
    let end = v.indexOf("\n", s1 > s0 && v[s1 - 1] === "\n" ? s1 - 1 : s1); if (end < 0) end = v.length;
    return [v.lastIndexOf("\n", s0 - 1) + 1, end];
  };
  const eachLine = fn => {
    const v = body.value, s0 = body.selectionStart, s1 = body.selectionEnd, [start, end] = lineRange();
    const out = v.slice(start, end).split("\n").map(fn).join("\n");
    body.setRangeText(out, start, end, "select");
    if (s0 === s1) body.setSelectionRange(start + out.length, start + out.length);
    body.focus(); changed();
  };
  const LIST = /^(\s*)(?:[-*+] \[[ xX]\] |[-*+] |\d+\. |> )?/;
  // a list or quote marker on each line; pressing it again where every line has it takes it off
  const markLines = kind => {
    const [start, end] = lineRange();
    const has = { bullet: /^\s*[-*+] (?!\[[ xX]\] )/, numbered: /^\s*\d+\. /, todo: /^\s*[-*+] \[[ xX]\] /, quote: /^\s*> / }[kind];
    const lines = body.value.slice(start, end).split("\n");
    const off = lines.every(l => !l.trim() || has.test(l));
    let n = 0;
    eachLine(l => {
      if (!l.trim() && lines.length > 1) return l;
      const [, indent] = l.match(LIST); const text = l.replace(LIST, "");
      if (off) return indent + text;
      return indent + { bullet: "- ", numbered: `${++n}. `, todo: "- [ ] ", quote: "> " }[kind] + text;
    });
  };
  const headingLines = level => eachLine(l => (level ? "#".repeat(level) + " " : "") + l.replace(/^#{1,6}\s+/, ""));
  const indentLines = out => eachLine(l => out ? l.replace(/^( {1,2}|\t)/, "") : (l.trim() ? "  " + l : l));
  const block = (text, own = false) => {  // on lines of its own
    const v = body.value, s0 = body.selectionStart, s1 = body.selectionEnd;
    const before = s0 && v[s0 - 1] !== "\n" ? "\n\n" : (s0 > 1 && v[s0 - 2] !== "\n" ? "\n" : "");
    body.setRangeText(before + text + (v[s1] === "\n" || own ? "\n" : "\n\n"), s0, s1, "end");
    body.focus(); changed();
  };
  const codeBlock = () => { const sel = body.value.slice(body.selectionStart, body.selectionEnd); block("```\n" + (sel || "code") + "\n```"); };
  const stamp = () => new Date().toLocaleString([], { weekday: "short", month: "numeric", day: "numeric", year: "2-digit", hour: "numeric", minute: "2-digit" });
  async function uploadFile(file) {
    if (local) await save();  // the server needs the note before its files
    if (local) {
      status.textContent = "Pictures and files need the server: add them when it's back";
      status.className = "save-note warn";
      return null;
    }
    status.textContent = `Uploading ${file.name}…`;
    try {
      const res = await fetch(`${API}${HUB}/notes/${encodeURIComponent(id)}/files?name=${encodeURIComponent(file.name.replace(/[^\w.\- ]+/g, "_") || "pasted.png")}`,
        { method: "POST", body: file, headers: { "Content-Type": file.type || "application/octet-stream", "X-Client-Id": CLIENT_ID } });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "upload failed");
      status.textContent = "Uploaded";
      return { name: data.name, link: `files/${encodeURIComponent(data.name)}` };
    } catch (err) {
      status.textContent = unreachable(err) ? "Pictures and files need the server: add them when it's back" : err.message;
      status.className = "save-note bad";
      return null;
    }
  }
  async function upload(file) {
    const r = await uploadFile(file);
    if (r) insert(file.type.startsWith("image/") ? `![${r.name}](${r.link})` : `[${r.name}](${r.link})`);
  }
  body.addEventListener("input", changed);
  [title, notebook, tags].forEach(el => el.addEventListener("input", changed));
  body.addEventListener("paste", e => {
    const files = [...(e.clipboardData?.files || [])];
    if (files.length) { e.preventDefault(); files.forEach(upload); }
  });
  body.addEventListener("drop", e => {
    const files = [...(e.dataTransfer?.files || [])];
    if (files.length) { e.preventDefault(); files.forEach(upload); }
  });
  body.addEventListener("keydown", e => {
    if ((e.ctrlKey || e.metaKey) && e.key === "s") { e.preventDefault(); clearTimeout(timer); save(); }
    if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && ["b", "i", "k"].includes(e.key.toLowerCase())) {
      e.preventDefault();
      ({ b: () => insert("**", "**", "bold"), i: () => insert("_", "_", "italic"), k: () => insert("[", "](https://)", "text") })[e.key.toLowerCase()]();
    }
    // Tab indents list lines (or any selected lines), Shift+Tab takes the indent off; elsewhere Tab moves on as usual
    if (e.key === "Tab" && !e.ctrlKey && !e.altKey) {
      const v = body.value, start = v.lastIndexOf("\n", body.selectionStart - 1) + 1;
      const many = v.slice(body.selectionStart, body.selectionEnd).includes("\n");
      if (many || /^\s*([-*+] |\d+\. )/.test(v.slice(start))) { e.preventDefault(); indentLines(e.shiftKey); }
    }
    if (e.key === "Enter") {
      // continue lists and checklists on Enter
      const s0 = body.selectionStart;
      const start = body.value.lastIndexOf("\n", s0 - 1) + 1;
      const line = body.value.slice(start, s0);
      const m = line.match(/^(\s*)([-*+] \[[ xX]\] |[-*+] |\d+\. )/);
      if (m) {
        e.preventDefault();
        if (line.trim() === m[2].trim()) { body.setRangeText("", start, s0, "end"); changed(); return; }
        body.setRangeText("\n" + m[1] + m[2].replace(/\[[xX]\]/, "[ ]").replace(/^\d+/, d => String(+d + 1)), s0, s0, "end");
        changed();
      }
    }
  });
  fileInput.addEventListener("change", () => {
    const files = [...fileInput.files];
    if (mode === "visual" && vis) vis.insertFiles(files); else files.forEach(upload);
    fileInput.value = "";
  });
  visualHost.addEventListener("keydown", e => { if ((e.ctrlKey || e.metaKey) && e.key === "s") { e.preventDefault(); clearTimeout(timer); save(); } });
  // Links open with Ctrl+click (⌘+click on a Mac); a plain click still places the cursor to edit the link's text
  const openLink = url => window.open(url, "_blank", "noopener,noreferrer");
  visualHost.addEventListener("click", e => {
    const a = e.target.closest?.("a[href]");
    if (!a || !(e.ctrlKey || e.metaKey)) return;
    e.preventDefault(); e.stopPropagation(); openLink(a.href);
  }, true);
  visualHost.addEventListener("mouseover", e => {  // the hint goes on the frame: the editor redraws a link that's changed
    const a = e.target.closest?.("a[href]");
    const tip = a ? `${a.getAttribute("href")}\n${/Mac|iPhone|iPad/.test(navigator.platform) ? "⌘" : "Ctrl"}+click to open` : "";
    if (visualHost.title !== tip) visualHost.title = tip;
  });
  body.addEventListener("click", e => {  // Markdown mode: the web address under the cursor
    if (!(e.ctrlKey || e.metaKey)) return;
    const at = body.selectionStart, text = body.value;
    for (const m of text.matchAll(/https?:\/\/[^\s<>()\[\]"']+/g))
      if (m.index <= at && at <= m.index + m[0].length) { e.preventDefault(); return openLink(m[0].replace(/[.,;:!?]+$/, "")); }
  });
  // the text is kept on this device as it changes, so closing the page loses nothing unless that failed
  window.onbeforeunload = () => (dirty && !keptOk ? "You have unsaved changes." : undefined);
  noteEditor = Object.assign(me, { active: () => !gone(), unsaved: () => dirty, retry: () => { if (dirty && !conflict && !saving) save(); } });
  syncPill();

  const modeBtns = h("div", { class: "seg" }, [["visual", "Visual"], ["edit", "Markdown"], ["split", "Both"], ["preview", "Preview"]].map(([m, label]) =>
    h("button", { type: "button", "data-mode": m, title: { visual: "Edit formatted text (saved as Markdown)", edit: "Edit the Markdown", split: "Markdown and preview side by side", preview: "Read only" }[m],
      onclick: () => { mode = m; localStorage.setItem("noteMode", m); draw(); if (m === "visual") ensureVisual().then(v => v.focus()).catch(() => {}); } }, label)));
  // pressing one leaves the cursor in the text (no focus taken), so typing goes on right after, e.g. in bold
  const tool = (label, title, md, visual) => h("button", { class: "btn small tool", type: "button", title, onmousedown: e => e.preventDefault(),
    onclick: () => { if (mode !== "visual" || !vis) return md(); visual(); vis.focus(); } }, label);
  const askLink = () => { const href = prompt("Link address", "https://"); return href && /^(https?:|mailto:|files\/)/.test(href) ? href : null; };
  const textStyle = h("select", { class: "tool-select", title: "Text style", "aria-label": "Text style", onmousedown: e => e.stopPropagation(),
    onchange: () => {
      const level = +textStyle.value; textStyle.value = "";
      if (mode !== "visual" || !vis) return headingLines(level);
      level ? vis.run("heading", level) : vis.run("paragraph"); vis.focus();
    } }, [["", "Style"], ["0", "Normal text"], ["1", "Title (H1)"], ["2", "Heading (H2)"], ["3", "Subheading (H3)"], ["4", "Small heading (H4)"]].map(([v, l]) => h("option", { value: v, hidden: !v }, l)));
  const sep = () => h("span", { class: "tool-sep", "aria-hidden": "true" });
  const toolbar = h("div", { class: "ed-toolbar" },
    textStyle,
    tool("B", "Bold (Ctrl+B)", () => insert("**", "**", "bold"), () => vis.run("bold")),
    tool("I", "Italic (Ctrl+I)", () => insert("_", "_", "italic"), () => vis.run("italic")),
    tool(h("s", null, "S"), "Strikethrough", () => insert("~~", "~~", "text"), () => vis.run("strike")),
    tool("</>", "Code (inline)", () => insert("`", "`", "code"), () => vis.run("code")),
    sep(),
    tool("•", "Bulleted list", () => markLines("bullet"), () => vis.run("bullet")),
    tool("1.", "Numbered list", () => markLines("numbered"), () => vis.run("ordered")),
    tool("☐", "To-do", () => markLines("todo"), () => vis.run("todo")),
    tool("⇤", "Outdent (Shift+Tab)", () => indentLines(true), () => vis.run("outdent")),
    tool("⇥", "Indent (Tab)", () => indentLines(false), () => vis.run("indent")),
    sep(),
    tool("❝", "Quote", () => markLines("quote"), () => vis.run("quote")),
    tool("{ }", "Code block", codeBlock, () => vis.run("codeblock")),
    tool("⊞", "Table", () => block("| Column | Column |\n| --- | --- |\n|  |  |"), () => vis.run("table")),
    tool("―", "Divider", () => block("---", true), () => vis.run("divider")),
    tool("📅", "Insert the date and time", () => insert(stamp()), () => vis.insertText(stamp())),
    sep(),
    tool("🔗", "Link (Ctrl+K)", () => insert("[", "](https://)", "text"), () => { const href = askLink(); if (href) vis.run("link", { href }); }),
    tool("🖼", "Image or file", () => fileInput.click(), () => fileInput.click()),
    h("span", { class: "ed-status", role: "status" }, status), modeBtns);  // here it's in view however long the note is
  panes.append(body, preview, visualHost);
  main.replaceChildren(
    h("div", { class: "ed-head" },
      h("button", { class: "btn small back", onclick: () => go("notes", {}) }, "‹ Notes"),
      veil(title, hubNoteDocId(id), true),
      h("div", { class: "ed-meta" }, notebook, tags,
        n.edited_by === "claude" ? h("span", { class: "badge", title: "The last change came from Claude through the MCP tools; History has the version before it" }, "last change by Claude") : null,
        h("button", { class: "btn small", onclick: () => showHistory(main, id, body, changed) }, "History"),
        h("button", { class: "btn small", onclick: async () => {
          if (local) {  // only on this device: nothing to tell the server
            if (!confirm("Delete this note? It hasn't reached the server, so it can't be brought back.")) return;
            dirty = false; clearTimeout(timer); deviceNotes.drop(id); go("notes", {});
            return;
          }
          if (!confirm("Move this note to the trash? (It stays in the notes folder's .trash.)")) return;
          const was = dirty;
          try {
            dirty = false; clearTimeout(timer);
            await send("DELETE", `${HUB}/notes/${encodeURIComponent(id)}`);
            deviceNotes.drop(id); deviceNotes.forget(id);
            delete listCache[`${HUB}/notes`]; go("notes", {});
          } catch (err) { dirty = was; alert(unreachable(err) ? "Can't reach the server: delete it when it's back." : err.message); }
        } }, "Delete"))),
    h("datalist", { id: "nb-list" }, [...new Set((notesCache || []).map(x => x.notebook).filter(Boolean))].map(v => h("option", { value: v }))),
    offlineBar, conflictBar, toolbar, fileInput, veil(panes, hubNoteDocId(id)), compare);
  draw();
  if (!from.body && !from.title) title.focus(); else body.focus();
  if (kept) { dirty = true; if (reach) save(); else timer = setTimeout(save, RETRY_MS); }  // kept text: send it
}

// Lines of b compared with a: [" ", line] in both, ["+", line] only in b, ["-", line] only in a (in reading order)
function lineDiff(a, b) {
  const x = (a || "").split("\n"), y = (b || "").split("\n");
  if (x.length * y.length > 4e6) return y.map(l => [" ", l]);  // too long to compare quickly: show it as is
  const m = x.length, n = y.length;
  const L = Array.from({ length: m + 1 }, () => new Uint32Array(n + 1));
  for (let i = m - 1; i >= 0; i--) for (let j = n - 1; j >= 0; j--)
    L[i][j] = x[i] === y[j] ? L[i + 1][j + 1] + 1 : Math.max(L[i + 1][j], L[i][j + 1]);
  const out = [];
  let i = 0, j = 0;
  while (i < m && j < n) {
    if (x[i] === y[j]) { out.push([" ", y[j]]); i++; j++; }
    else if (L[i + 1][j] >= L[i][j + 1]) out.push(["-", x[i++]]);
    else out.push(["+", y[j++]]);
  }
  while (i < m) out.push(["-", x[i++]]);
  while (j < n) out.push(["+", y[j++]]);
  return out;
}

function copyButton(label, text) {
  const b = h("button", { class: "btn small", type: "button", onclick: async () => {
    const ok = await copyText(text());
    b.textContent = ok ? "Copied ✓" : "Copy failed: select the text";
    setTimeout(() => { b.textContent = label; }, 2500);
  } }, label);
  return b;
}

async function showHistory(main, id, body, changed) {
  let r;
  try { r = await api(`${HUB}/notes/${encodeURIComponent(id)}/history`); } catch (err) { return alert(err.message); }
  const box = h("div", { class: "lightbox history", onclick: e => { if (e.target === box) box.remove(); } });
  const view = h("div", { class: "note-body md-preview" }, h("p", { class: "muted" }, r.versions.length ? "Choose a version." : "No earlier versions yet."));
  const list = h("ul", { class: "note-list" }, r.versions.map(v => h("li", { class: "note-item", onclick: async () => {
    const ver = await api(`${HUB}/notes/${encodeURIComponent(id)}/history/${v.version}`);
    view.replaceChildren(h("div", { class: "row-btns" },
      h("button", { class: "btn primary small", onclick: () => { body.value = ver.body; changed(); box.remove(); } }, "Restore this version")),
      ...renderMarkdown(ver.body, id));
  } }, fmtDateTime(v.saved), v.by === "claude" ? h("span", { class: "badge", title: "Saved by Claude through the MCP tools" }, " by Claude") : null,
    v.token ? h("span", { class: "badge", title: `Saved with the access token ${v.token} (Settings › Tokens)` }, v.token_name || v.token) : null)));
  box.append(h("div", { class: "history-panel" }, h("div", { class: "history-cols" }, list, view)));
  document.body.append(box);
}

// ---------------------------------------------------------------- Settings › System: what is happening right now
// One screen for the whole pipeline (sources → hub → search index → enrichment) and the GPU PC that does the AI work.
// It refreshes every 5 seconds while it is open.

const PC_STATES = {
  awake: ["okb", "Awake", "Checking in and taking AI jobs."],
  waking: ["meaning", "Waking", "A wake packet went out; AI work is held for the PC."],
  asleep: ["", "Asleep", "No agent is checking in. Work waiting for it wakes it."],
  "no answer": ["warn", "No answer", "The PC didn't check in after the last wake; work falls back until the next try."],
  off: ["", "Wake-on-LAN off", "Work runs on the fallback when the PC isn't checking in."],
};

function dot(kind) { return h("span", { class: "sys-dot " + kind }); }
function secs(n) { return n == null ? "" : n < 90 ? `${n}s` : n < 5400 ? `${Math.round(n / 60)} min` : `${Math.round(n / 3600)} h`; }

function systemStage(title, kind, lines) {
  return h("section", { class: "sys-stage" }, h("h3", null, dot(kind), title), ...lines);
}

function systemPipeline(hub, idx, enr) {
  const conns = (hub && hub.connectors) || [];
  const bad = conns.filter(c => c.ok === 0);
  const sources = systemStage("Sources", bad.length ? "warn" : "ok", [
    h("div", { class: "muted small" }, `${conns.length} connectors · ${(hub && hub.collectors || []).length} collectors`),
    h("ul", { class: "sys-list" }, conns.map(c => h("li", null,
      dot(c.ok === 0 ? "warn" : c.ok === 1 || c.items ? "ok" : ""), h("b", null, c.name), " ",
      h("span", { class: "muted small" }, c.ok === 0 ? (c.message || "error") : `last ${c.last_run ? "run " + ago(c.last_run) : c.last_received ? "item " + ago(c.last_received) : "run: never"}`)))),
    (hub && hub.collectors || []).length ? h("div", { class: "muted small" }, "Collectors: ", (hub.collectors).map(c => `${c.name} (seen ${ago(c.last_seen)})`).join(", ")) : null]);

  const hubStage = systemStage("Hub", hub ? "ok" : "bad", hub
    ? [h("div", null, `${num(hub.notes)} notes in the note store`), h("div", { class: "muted small" }, hub.snapshot ? "Publishing snapshots for the search index" : "No snapshot published yet")]
    : [h("div", { class: "error" }, "Not reachable")]);

  let idxLines = [h("div", { class: "error" }, "Not reachable")], idxKind = "bad";
  if (idx) {
    const m = (idx.snapshot || "").match(/^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})/);
    const age = m ? Math.round((Date.now() - Date.UTC(+m[1], m[2] - 1, +m[3], +m[4], +m[5], +m[6])) / 1000) : null;
    idxKind = "ok";
    idxLines = [h("div", null, `${num(idx.notes)} notes · ${num(idx.sections)} sections`),
      h("div", { class: "muted small" }, `Last change picked up ${age == null ? "?" : secs(age) + " ago"} · ${num(idx.with_meaning_search)} sections with meaning search`)];
  }
  const idxStage = systemStage("Search index", idxKind, idxLines);

  let enrStage;
  if (!enr) enrStage = systemStage("Enrichment", "bad", [h("div", { class: "error" }, "Not reachable")]);
  else {
    const rows = OPS.filter(([n]) => enr.enrichers[n]).map(([n, label]) => {
      const s = enr.enrichers[n];
      const state = !s.enabled ? h("span", { class: "muted" }, "off")
        : s.waiting ? h("span", { class: "badge meaning" }, "waiting for GPU PC")
        : s.current ? h("span", { class: "badge okb" }, "working")
        : s.pending ? h("span", { class: "badge" }, `${num(s.pending)} queued`)
        : h("span", { class: "muted" }, "up to date");
      return h("tr", null, h("td", null, label.replace(/ \(.*\)$/, "")), h("td", null, state),
        h("td", { class: "n" }, s.enabled && s.pending ? num(s.pending) : ""),
        h("td", { class: "n" }, num(s.processed_last_hour)),
        h("td", { class: "n" }, s.failed ? h("span", { title: s.last_error || "" }, num(s.failed)) : ""));
    });
    const eps = enr.ollama.endpoints.map(e => h("span", { class: "sys-ep" }, dot(e.healthy ? "ok" : e.healthy === false ? "" : ""), e.name,
      h("span", { class: "muted small" }, ` ${e.type}${e.healthy ? "" : e.last_error ? " · " + e.last_error : ""}`)));
    const busy = Object.values(enr.enrichers).some(s => s.current);
    const failing = Object.values(enr.enrichers).some(s => s.enabled && s.last_error && s.failed);
    enrStage = systemStage("Enrichment", failing ? "warn" : "ok", [
      h("div", { class: "muted small" }, busy ? "Working" : "Idle", enr.last_publish_seconds_ago != null ? ` · results published ${secs(enr.last_publish_seconds_ago)} ago` : ""),
      h("table", { class: "grid sys-grid" }, h("thead", null, h("tr", null, ["Step", "Now", "Queued", "Last hour", "Failed"].map(t => h("th", null, t)))), h("tbody", null, rows)),
      h("div", { class: "sys-eps" }, h("span", { class: "muted small" }, "AI endpoints, in order: "), eps)]);
  }
  return h("div", { class: "sys-flow" }, sources, h("div", { class: "sys-arrow" }, "→"), hubStage, h("div", { class: "sys-arrow" }, "→"), idxStage, h("div", { class: "sys-arrow" }, "→"), enrStage);
}

function systemGpu(enr, redraw) {
  const g = enr && enr.gpu;
  if (!g) return card("GPU PC", "", h("div", { class: "error" }, "The enricher isn't reachable."));
  const w = g.wake || { state: "off", settings: {} };
  const [cls, label, explain] = PC_STATES[w.state] || ["", w.state, ""];
  const extra = w.state === "waking" && w.waiting_seconds != null ? ` (${secs(w.waiting_seconds)} so far, waits up to ${secs(w.settings.wait_seconds)})`
    : w.state === "no answer" && w.retry_in_seconds != null ? ` Next try in ${secs(w.retry_in_seconds)}.` : "";
  const agents = Object.entries(g.agent_details || {}).map(([name, a]) => {
    const t = a.today || {};
    const models = (a.models || []).map(m => m.name + (m.vram_mb ? ` (${(m.vram_mb / 1024).toFixed(1)} GB)` : "")).join(", ");
    const run = (a.running || [])[0];
    return h("div", { class: "sys-agent" },
      h("div", null, h("b", null, name), h("span", { class: "muted small" }, ` · last check-in ${secs(a.seen_seconds_ago)} ago${a.gpu ? " · " + a.gpu : ""}${a.engine ? " · " + a.engine : a.ollama ? " · Ollama " + a.ollama : ""}${a.version ? "" : " · old agent: update agent.py for more detail"}`)),
      h("div", { class: "small" }, run ? `Running a ${run.model} job (${secs(run.seconds)})` : "Not running a job",
        models ? ` · loaded: ${models}` : a.version ? " · no model loaded" : ""),
      h("div", { class: "muted small" }, `Today: ${num(t.jobs)} jobs${t.failed ? `, ${num(t.failed)} failed` : ""}, ${secs(t.seconds || 0)} of work`,
        t.last ? ` · last: ${t.last.model}, ${t.last.seconds}s, ${ago(t.last.at)}` : ""));
  });
  const events = (g.events || []).slice().reverse().slice(0, 12).map(e => h("li", null, h("span", { class: "muted small" }, new Date(e.at * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })), " ", e.text));
  const note = h("span", { class: "save-note" });
  const wakeBtn = h("button", { class: "btn small", onclick: async () => {
    try { await send("POST", "/admin/wake", {}); flash(note, "Wake packet sent"); redraw(); } catch (err) { flash(note, err.message, false); }
  } }, "Wake now");
  return card("GPU PC", "The machine that runs local AI work (summaries, link summaries, the sensitive check; image descriptions run in the cloud). A PC can sleep when idle; the NAS wakes it when work is waiting.",
    h("div", { class: "sys-pc" }, h("span", { class: "badge " + cls }, label), " ", h("span", { class: "muted" }, explain + extra), " ", w.settings.mac ? wakeBtn : null, note),
    g.has_agent_endpoint ? null : h("p", { class: "error" }, "There's no agent endpoint in AI models › AI endpoints, so no work is sent to a PC."),
    agents.length ? agents : h("p", { class: "muted small" }, "No agent has checked in since the enricher started."),
    jobQueue(g, redraw),
    events.length ? h("details", { class: "sys-events", open: true }, h("summary", null, "Recent"), h("ul", null, events)) : null,
    wakeSettings(w));
}

// The job broker: every AI job waiting for or running on the GPU PC, with what holds it up, and the controls
function jobQueue(g, redraw) {
  const note = h("span", { class: "save-note" });
  const act = (method, path, body, done) => async () => {
    try { const r = await send(method, path, body); flash(note, done(r || {})); redraw(); } catch (err) { flash(note, err.message, false); }
  };
  const jobs = g.jobs || [];
  const rows = jobs.map(j => h("tr", null,
    h("td", null, j.state === "running" ? h("span", { class: "badge okb" }, "running") : `#${j.position + 1}`),
    h("td", null, h("div", null, j.purpose || "job", h("span", { class: "muted small" }, ` · ${j.submitter}`)), h("div", { class: "muted small" }, j.model)),
    h("td", { class: "small" }, j.state === "running" ? `on ${j.agent} for ${secs(j.running_seconds)}` : j.blocked_by),
    h("td", { class: "n small" }, secs(j.waited_seconds)),
    h("td", null, h("button", { class: "linkish small", title: j.state === "running" ? "Stop waiting for it (the PC still finishes it)" : "Remove it from the queue",
      onclick: act("DELETE", `/admin/broker/jobs/${j.id}`, undefined, () => "Cancelled") }, "Cancel"))));
  const queued = jobs.filter(j => j.state === "queued").length;
  return h("div", { class: "sys-queue" },
    h("div", { class: "row" }, h("b", null, "Job queue"),
      h("span", { class: "muted small" }, `${num(queued)} queued · ${num(g.running_jobs)} running · ${num(g.completed_jobs)} done · ${num(g.cancelled_jobs)} cancelled since the enricher started`),
      g.paused ? h("span", { class: "badge warn" }, "paused") : null,
      h("button", { class: "btn small", onclick: act("POST", "/admin/broker/pause", { paused: !g.paused }, r => r.paused ? "Paused" : "Resumed"),
        title: g.paused ? "Let the PC take jobs again" : "Stop giving jobs to the PC; the enricher's work falls back to the NAS" }, g.paused ? "Resume" : "Pause"),
      queued ? h("button", { class: "btn small", onclick: () => confirm(`Remove all ${queued} queued jobs?`) && act("POST", "/admin/broker/clear", {}, r => `Cleared ${r.cleared}`)() }, "Clear queue") : null,
      note),
    rows.length ? h("table", { class: "grid sys-grid" }, h("thead", null, h("tr", null, ["", "Job", "Waiting on", "Age", ""].map(t => h("th", null, t)))), h("tbody", null, rows))
      : h("p", { class: "muted small" }, "Nothing queued."));
}

function wakeSettings(w) {
  const s = w.settings || {};
  const on = h("input", { type: "checkbox", checked: !!s.enabled });
  const mac = h("input", { value: s.mac || "", placeholder: "00:11:22:33:44:55", size: 18 });
  const bcast = h("input", { value: s.broadcast || "", placeholder: "192.168.1.255", size: 15 });
  const wait = h("input", { type: "number", min: 10, max: 3600, value: s.wait_seconds, style: "width:5em" });
  const retry = h("input", { type: "number", min: 1, max: 1440, value: s.retry_minutes, style: "width:4em" });
  const fb = h("select", null, Object.entries(w.fallbacks || {}).map(([k, v]) => h("option", { value: k, selected: k === s.fallback }, v)));
  const note = h("span", { class: "save-note" });
  const save = h("button", { class: "btn small", onclick: async () => {
    try {
      await send("PATCH", "/admin/config/wake", { enabled: on.checked, mac: mac.value.trim(), broadcast: bcast.value.trim(),
        wait_seconds: +wait.value, retry_minutes: +retry.value, fallback: fb.value });
      flash(note, "Saved");
    } catch (err) { flash(note, err.message, false); }
  } }, "Save");
  return h("details", { class: "sys-wake", open: !s.mac },
    h("summary", null, "Wake-on-LAN settings"),
    h("p", { class: "muted small" }, "offload/install-windows.ps1 or install-linux.sh on the PC prints the two addresses. While the PC wakes, AI work waits for it; after the wait it runs on the fallback below."),
    h("div", { class: "row" }, h("label", null, on, " Wake the PC when AI work is waiting")),
    h("div", { class: "row" }, h("label", null, "Network-card address ", mac), h("label", null, "Broadcast address ", bcast)),
    h("div", { class: "row" }, h("label", null, "Wait up to ", wait, " seconds"), h("label", null, "After no answer, try again in ", retry, " min")),
    h("div", { class: "row" }, h("label", null, "When the PC isn't there, run AI work on ", fb)),
    h("div", { class: "row" }, save, note));
}

async function systemCard(root, nav) {
  const body = h("div");
  let timer = null, editing = false;
  const draw = async () => {
    if (timer && !document.body.contains(body)) return clearInterval(timer);  // the page was left
    // don't replace the settings form while it's being edited
    if (editing || body.contains(document.activeElement) && /INPUT|SELECT/.test(document.activeElement.tagName)) return;
    const [hub, idx, enr] = await Promise.all([api(`${HUB}/admin`).catch(() => null), api("/status").catch(() => null), api("/admin/status").catch(() => null)]);
    const openWake = body.querySelector(".sys-wake")?.open;
    body.replaceChildren(
      card("Pipeline", "Where your notes go: collectors send them to the hub, the search index picks them up, and enrichment adds summaries, meaning search and the sensitive check. Refreshes every 5 seconds.",
        systemPipeline(hub, idx, enr)),
      systemGpu(enr, draw), moduleSettingsCard(hub));
    if (openWake !== undefined) { const d = body.querySelector(".sys-wake"); if (d) d.open = openWake; }
  };
  body.addEventListener("focusin", () => { editing = true; });
  body.addEventListener("focusout", () => { editing = false; });
  await draw();
  timer = setInterval(draw, 5000);
  return body;
}

// Settings › System: the modules' limits (catalog traversal depth and size, ...), shared by everyone
function moduleSettingsCard(hub) {
  const rows = (hub && hub.module_settings) || [];
  if (!rows.length) return "";
  const note = h("span", { class: "save-note" });
  const inputs = rows.map(r => [r, h("input", { type: "number", min: r.min, max: r.max, value: hub.settings[r.key], style: "width:6em" })]);
  return card("Modules", "Limits of the modules that run. Shared by everyone.",
    ...inputs.map(([r, input]) => h("div", { class: "row" }, h("label", null, `${r.label} (${r.min}-${r.max})`, input))),
    h("div", { class: "row" }, h("button", { class: "btn primary small", onclick: async () => {
      try { await send("PATCH", `${HUB}/admin/settings`, Object.fromEntries(inputs.map(([r, i]) => [r.key, Number(i.value)]))); flash(note, "Saved"); }
      catch (err) { flash(note, err.message, false); }
    } }, "Save"), note));
}

// ---------------------------------------------------------------- admin: sources and connectors (hub)

function ago(ts) {
  if (!ts) return "never";
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 90) return `${Math.round(s)}s ago`;
  if (s < 5400) return `${Math.round(s / 60)} min ago`;
  if (s < 172800) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} days ago`;
}

async function sourcesCard() {
  let hub;
  try { hub = await api(`${HUB}/admin`); }
  catch (err) { return card("Sources and connectors", null, h("div", { class: "error" }, err.message)); }
  const s = hub.settings;
  const note = h("span", { class: "save-note" });
  const toggle = key => h("input", { type: "checkbox", checked: s[key], onchange: async e => {
    try { await send("PATCH", `${HUB}/admin/settings`, { [key]: e.target.checked }); flash(note, "Saved"); }
    catch (err) { flash(note, err.message, false); e.target.checked = !e.target.checked; }
  } });
  const toggleStation = toggle("index_note_station");
  const toggleWrite = toggle("mcp_write_notes"), toggleFocus = toggle("mcp_focus_actions");
  const perHour = h("input", { type: "number", min: 0, max: 1000, step: 1, style: "width:5em", value: s.mcp_writes_per_hour,
    onchange: async e => {
      const v = Number(e.target.value);
      try { await send("PATCH", `${HUB}/admin/settings`, { mcp_writes_per_hour: v }); s.mcp_writes_per_hour = v; flash(note, "Saved"); }
      catch (err) { flash(note, err.message, false); e.target.value = s.mcp_writes_per_hour; }
    } });
  const editor = h("div");
  let repos = [];
  try { repos = (await api(`${HUB}/admin/repos`)).repos; } catch { /* shown per connector as none */ }
  const rows = hub.connectors.map(c => connectorRow(c, hub, editor, s, repos));
  // repositories whose connector was deleted
  const names = new Set(hub.connectors.map(c => c.name));
  const orphans = repos.filter(r => r.mine && !names.has(r.connector));
  const others = repos.filter(r => !r.mine);  // found by someone else's connector in one of your organizations
  const collectors = hub.collectors.length
    ? hub.collectors.map(c => h("div", { class: "muted small" }, `${c.name}: last checked in ${ago(c.last_seen)} · ${c.platform || "unknown system"}`,
        c.status && c.status.update_needed ? h("div", { class: "badge sev-major" }, "Update needed: " + c.status.summary.replace(/^[^:]*:\s*/, "")) : null))
    : [h("div", { class: "muted small" }, "No collector has checked in yet.")];
  return card("Sources and connectors",
    "Connectors pull email, calendar, Teams chats, meeting transcripts, Confluence pages and Azure DevOps items into search. Each runs on a collector: \"nas\" (the container on the NAS) or another computer such as your work PC. Sign-in prompts appear here.",
    hub.user && hub.user.admin ? h("div", { class: "row" }, h("label", { class: "inline", title: "Off: Note Station is no longer read, and its notes leave search (for everyone) within a few minutes. On again: they are read and searched again." },
      toggleStation, " Search Note Station notes")) : null,
    h("div", { class: "row" }, h("label", { class: "inline", title: "Through the MCP tools: create notes, add to them, change exact passages and attach files. Never delete; every change is in the note's history, marked \"by Claude\"; limited per hour (below)." },
      toggleWrite, " Let Claude write notes (Notes tab only; never deletes)"), note),
    h("div", { class: "row" }, h("label", { class: "inline", title: "Through the MCP tools: mark Focus items done, snooze, pin or set their priority, and add notes about what you did. Each change is in the change log; limited per hour (below)." },
      toggleFocus, " Let Claude change Focus items (done, snooze, pin, priority, notes)")),
    h("div", { class: "row" }, h("label", { class: "inline", title: "One limit for everything Claude changes through the MCP tools: notes, Focus items and recorded reviews. When it's reached, Claude is told to try again later. Your own changes are never counted. 0 stops all changes from Claude." },
      "Claude may make at most ", perHour, " changes an hour")),
    h("h3", { class: "sub-h" }, "Collectors"), ...collectors,
    collectorSetup(hub),
    h("h3", { class: "sub-h" }, "Connectors"),
    rows.length ? h("div", { class: "conn-list" }, rows) : h("p", { class: "muted" }, "No connectors yet."),
    orphans.length ? h("details", { class: "conn-repos" }, h("summary", null, `Repositories from removed connectors (${num(orphans.length)})`),
      reposPanel(orphans, repos)) : null,
    others.length ? h("details", { class: "conn-repos" }, h("summary", null, `Repositories others in your organizations found (${num(others.length)})`),
      reposPanel(others, repos)) : null,
    h("div", { class: "row" }, h("button", { class: "btn primary", onclick: () => connectorForm(editor, hub, null) }, "Add a connector")),
    editor,
    h("h3", { class: "sub-h" }, "Recently received"), await recentItems());
}

function connectorRow(c, hub, editor, settings, repos = []) {
  const push = hub.types[c.type] && hub.types[c.type].push;
  const rc = SOURCE_CONTROL.has(c.type) ? (c.repos || { found: 0, chosen: 0 }) : null;
  const choose = rc && rc.found && !rc.chosen;
  const state = choose ? h("span", { class: "badge meaning" }, "choose repositories") : push ? h("span", { class: "badge" + (c.items ? " okb" : "") }, c.items ? "receiving" : "nothing received yet") : c.ok === 1 ? h("span", { class: "badge okb" }, "ok") : c.ok === 0 ? h("span", { class: "badge warn" }, "error")
    : c.auth_prompt ? h("span", { class: "badge meaning" }, "sign-in needed") : h("span", { class: "badge" }, c.last_run ? "waiting" : "not run yet");
  const searched = settings.index_connectors[c.name] !== false;
  const note = h("span", { class: "save-note" });
  const prompt = c.auth_prompt ? h("div", { class: "alert info" },
    h("div", null, h("b", null, "Sign-in needed. "), c.auth_prompt.message || ""),
    c.auth_prompt.url ? h("div", null, h("a", { href: c.auth_prompt.url, target: "_blank", rel: "noopener noreferrer" }, "Open the sign-in page"),
      c.auth_prompt.code ? [" and enter ", h("code", { class: "code" }, c.auth_prompt.code)] : "") : null) : null;
  return h("div", { class: "ep" },
    h("div", { class: "ep-head" }, h("b", null, c.name), h("span", { class: "muted" }, push ? " pushed by an agent or script" : ` ${c.type} · runs on ${c.runs_on} · every ${c.interval_minutes} min`), " ", state,
      c.enabled ? "" : h("span", { class: "badge" }, "off")),
    h("div", { class: "muted small" }, push ? `${num(c.items)} items · last received ${ago(c.last_received)}`
      : `${num(c.items)} items · last run ${ago(c.last_run)}${c.message ? " · " + c.message : ""}`),
    prompt,
    rc ? (!rc.found
      ? h("div", { class: "muted small" }, c.last_run ? "No repositories found yet. Check the token's access and the org or project settings." : "Its repositories appear here after its first run.")
      : h("details", { class: "conn-repos", open: !!choose },
          h("summary", null, choose ? h("b", null, `Repositories: ${num(rc.found)} found, none chosen yet`) : `Repositories · ${num(rc.chosen)} of ${num(rc.found)} collected`),
          choose ? h("div", { class: "alert info" }, "Nothing is collected from them until you tick the ones you want.") : null,
          reposPanel(repos.filter(r => r.mine && r.connector === c.name), repos))) : null,
    h("div", { class: "row" },
      h("label", { class: "inline" }, h("input", { type: "checkbox", checked: searched, onchange: async e => {
        try { await send("PATCH", `${HUB}/admin/settings`, { index_connectors: { [c.name]: e.target.checked } }); flash(note, "Saved"); }
        catch (err) { flash(note, err.message, false); }
      } }), " Searched"),
      h("button", { class: "btn small", onclick: () => connectorForm(editor, hub, c) }, push ? "Edit · agent prompt" : "Edit"),
      !push && c.enabled ? h("button", { class: "btn small", title: "Run it at the collector's next check-in (within a minute) instead of waiting for its schedule", onclick: async e => {
        const btn = e.target;
        try {
          await send("POST", `${HUB}/admin/connectors/${encodeURIComponent(c.name)}/run`, {});
          btn.disabled = true; btn.textContent = "Run requested…";
          flash(note, `Runs when ${c.runs_on} next checks in (within a minute)`);
          waitForRun(c.name, btn);
        } catch (err) { flash(note, err.message, false); }
      } }, c.run_requested ? "Run requested…" : "Run now") : null,
      h("button", { class: "btn small", onclick: async () => {
        if (!confirm(`Remove all ${num(c.items)} items from ${c.name}? They come back on its next full run.`)) return;
        try { await send("POST", `${HUB}/admin/connectors/${c.name}/purge`); viewAdmin(); } catch (err) { flash(note, err.message, false); }
      } }, "Remove items"),
      h("button", { class: "btn small", onclick: async () => {
        if (!confirm(`Delete connector ${c.name} and its items?`)) return;
        try { await send("DELETE", `${HUB}/admin/connectors/${c.name}?purge=1`); viewAdmin(); } catch (err) { flash(note, err.message, false); }
      } }, "Delete"), note));
}

function collectorSetup(hub) {
  const out = h("div", { class: "muted small" });
  const show = h("button", { class: "btn small", onclick: async () => {
    try {
      const t = await api(`${HUB}/admin/ingest-token`);
      out.replaceChildren(
        h("div", null, "1. On the computer, save this token in a file such as ", h("code", null, "%USERPROFILE%\\.notesearch\\token"), ":"),
        h("pre", { class: "md-code" }, t.token || "(ingestion is off: set INGEST_TOKEN on the NAS)"),
        h("div", null, "2. Download the collector (button above), unzip it, and run run-collector.cmd. Or from a copy of this project (Python 3.10 or later; nothing to install), run:"),
        h("pre", { class: "md-code" }, `py -m notesearch.collect --hub ${location.protocol}//${location.hostname}:8767 --name work-pc --token-file %USERPROFILE%\\.notesearch\\token`),
        h("div", null, "3. Add connectors here with \"runs on\" set to work-pc. See notesearch/collect/README.md for running it at sign-in."));
    } catch (err) { out.textContent = err.message; }
  } }, "Set up a collector on another computer");
  const zip = h("a", { class: "btn small", href: `${API}/collector.zip`, download: "notesearch-collector.zip",
    title: "Only the collector (Python standard library) and a start script for this NAS" }, "Download the collector");
  return h("div", { class: "row" }, zip, show, out);
}

const SOURCE_CONTROL = new Set(["github", "azure_devops"]);

// after "Run now": check every 10 seconds, and redraw the Admin page once the run has reported (up to 5 minutes)
function waitForRun(name, btn, tries = 0) {
  setTimeout(async () => {
    if (!document.body.contains(btn) || route().view !== "admin") return;
    try {
      const c = (await api(`${HUB}/admin`)).connectors.find(x => x.name === name);
      if (c && !c.run_requested) return viewAdmin();
    } catch { /* try again */ }
    if (tries < 30) waitForRun(name, btn, tries + 1);
    else btn.textContent = "Still waiting: is the collector running?";
  }, 10000);
}

function connectorForm(editor, hub, existing) {
  const types = hub.types;
  const typeSel = h("select", { disabled: !!existing }, Object.entries(types).map(([k, v]) =>
    h("option", { value: k, selected: existing ? existing.type === k : k === "graph" }, `${k}: ${v.label}`)));
  const name = h("input", { value: existing ? existing.name : "", placeholder: "e.g. work-m365", disabled: !!existing });
  const runsOn = h("input", { value: existing ? existing.runs_on : "work-pc", list: "collector-list" });
  const interval = h("input", { type: "number", min: 1, max: 1440, value: existing ? existing.interval_minutes : 15 });
  const enabled = h("input", { type: "checkbox", checked: existing ? existing.enabled : true });
  const fields = h("div", { class: "conn-fields" });
  const note = h("span", { class: "save-note" });
  let inputs = {}, secretInputs = {};
  const runFields = [h("label", null, "Runs on (collector)", runsOn), h("label", null, "Every (minutes)", interval),
    h("label", { class: "inline" }, enabled, " On")];
  let agents = [], agentId = null, agentHub = "";  // push connectors: the agent that sends to it, whose prompt the form shows
  const drawFields = () => {
    const t = types[typeSel.value];
    const current = existing ? existing.settings : t.settings;
    inputs = {}; secretInputs = {};
    runFields.forEach(el => { el.hidden = !!t.push; });
    if (t.push) {
      const cname = name.value.trim().toLowerCase().replace(/[\s_]+/g, "-");
      const who = cname || "<this name>";
      if (agentId === null) agentId = (agents.find(a => a.connector === cname) || {}).id || "";
      const agent = agents.find(a => a.id === agentId);
      const pick = h("select", { onchange: e => {
        agentId = e.target.value;
        const a = agents.find(x => x.id === agentId);
        // a new connector takes the agent's usual name, unless you've typed your own
        if (a && !existing && (!name.value.trim() || agents.some(x => x.connector === name.value.trim()))) name.value = a.connector;
        drawFields();
      } }, h("option", { value: "" }, "My own script (no instructions)"),
        agents.map(a => h("option", { value: a.id, selected: a.id === agentId }, `${a.title}${a.subtitle ? " — " + a.subtitle : ""}`)));
      // the prompt names its connector: if you chose another name, the copy uses yours
      const hubAddr = agentHub || `${location.protocol}//${location.hostname}:8767`;
      const prompt = !agent ? "" : (cname && cname !== agent.connector ? agent.prompt.split(agent.connector).join(cname) : agent.prompt)
        .split("{HUB_URL}").join(hubAddr);
      return fields.replaceChildren(h("p", { class: "muted small" }, t.label),
        h("label", null, "Sent by", pick),
        agent ? h("div", { class: "alert info agent-in-form" },
          h("div", null, inline(agent.intro.split("\n\n")[0])),
          h("ol", null,
            h("li", null, existing ? "This connector is saved." : "Save this connector (nothing else to set: it only labels what the agent sends)."),
            h("li", null, "On your work PC, put the collector token in ", h("code", { class: "code" }, "%USERPROFILE%\\.notesearch\\token"), " and check the agent's Claude connector works (Setup steps below)."),
            h("li", null, `Paste the prompt into a Claude Code session there. It runs every ${agent.every}.`)),
          h("div", { class: "row" }, copyBtn(`Copy with /loop ${agent.every}`, `/loop ${agent.every} ${prompt}`, true), copyBtn("Copy prompt only", prompt),
            h("a", { class: "small", href: "#/admin?section=agents" }, "All agents, or all in one session")),
          h("details", null, h("summary", null, "Setup steps"), h("div", { class: "agent-text" }, inline(agent.setup.split("{HUB_URL}").join(hubAddr)))),
          h("details", null, h("summary", null, "Show the prompt"), h("pre", { class: "agent-prompt" }, prompt)))
        : h("p", { class: "muted small" }, "Nothing runs on a collector and there is nothing to sign in to. Just give it a name and save. ",
          "Your script sends items to ", h("code", { class: "code" }, `${location.protocol}//${location.hostname}:8767/ingest/v1/items`),
          " with the collector token and ", h("code", { class: "code" }, `"connector": "${who}"`), "."));
    }
    fields.replaceChildren(
      h("p", { class: "muted small" }, t.label),
      SOURCE_CONTROL.has(typeSel.value) ? h("div", { class: "alert info" }, h("b", null, "How this works"),
        h("ol", null,
          h("li", null, "Save the connector. On its first run it only lists the repositories your token can see."),
          h("li", null, "They then appear in this connector's ", h("b", null, "Repositories"), " list (not before). Tick the ones to collect."),
          h("li", null, "From the next run on it collects pull requests", typeSel.value === "github" ? ", issues" : "", " and code from the ticked repositories only. ",
            typeSel.value === "azure_devops" ? "Work items assigned to or created by you are collected either way, since they belong to projects, not repositories." : ""))) : null,
      ...Object.entries(t.settings).map(([k, def]) => {
        const v = current[k] ?? def;
        let input;
        if (k === "organization") {  // required: its members will see this connector's code
          const orgs = hub.orgs || [], pick = v || (orgs.length === 1 ? orgs[0].id : 0);
          input = h("select", null, h("option", { value: 0, disabled: true, selected: !pick }, "Choose an organization"),
            orgs.map(o => h("option", { value: o.id, selected: o.id === pick }, `${o.name}${o.role === "admin" ? "" : " (member)"}`)));
        }
        else if (typeof def === "boolean") input = h("input", { type: "checkbox", checked: v });
        else if (Array.isArray(def)) input = h("input", { value: v.join(", "), size: 40 });
        else if (typeof def === "number") input = h("input", { type: "number", value: v });
        else input = h("input", { value: v, size: 40 });
        inputs[k] = [input, def];
        return h("label", { class: typeof def === "boolean" ? "inline" : "" }, typeof def === "boolean" ? [input, " " + k] : [k, input]);
      }),
      ...t.secrets.map(k => {
        const set = existing && existing.secrets_set[k];
        const input = h("input", { type: "password", placeholder: set ? "set; type to replace" : "not set", autocomplete: "off" });
        secretInputs[k] = input;
        return h("label", null, `${k} (secret)`, input);
      }));
  };
  typeSel.addEventListener("change", drawFields);
  name.addEventListener("change", () => { if (types[typeSel.value].push) drawFields(); });
  drawFields();
  api(`${HUB}/admin/agents`).then(r => { agents = r.agents; agentHub = r.hub_url || ""; agentId = null; if (types[typeSel.value].push) drawFields(); }).catch(() => {});
  editor.replaceChildren(h("div", { class: "conn-form" },
    h("h3", { class: "sub-h" }, existing ? `Edit ${existing.name}` : "Add a connector"),
    h("div", { class: "row" }, h("label", null, "Type", typeSel), h("label", null, "Name", name), ...runFields),
    h("datalist", { id: "collector-list" }, ["nas", "work-pc", ...hub.collectors.map(c => c.name)].filter((v, i, a) => a.indexOf(v) === i).map(v => h("option", { value: v }))),
    fields,
    h("div", { class: "row" },
      h("button", { class: "btn primary", onclick: async () => {
        const settings = {};
        for (const [k, [input, def]] of Object.entries(inputs)) {
          if (typeof def === "boolean") settings[k] = input.checked;
          else if (Array.isArray(def)) settings[k] = input.value.split(",").map(x => x.trim()).filter(Boolean);
          else if (typeof def === "number") settings[k] = Number(input.value);
          else settings[k] = input.value.trim();
        }
        const secrets = {};
        for (const [k, input] of Object.entries(secretInputs)) if (input.value.trim()) secrets[k] = input.value.trim();
        const cname = name.value.trim().toLowerCase().replace(/[\s_]+/g, "-");
        if (!/^[a-z0-9][a-z0-9-]{0,39}$/.test(cname)) {
          name.focus();
          return flash(note, cname ? "Name: use lowercase letters, digits and '-' only, e.g. zoom-agent" : "Give the connector a name, e.g. zoom-agent", false);
        }
        name.value = cname;
        try {
          await send("PUT", `${HUB}/admin/connectors/${encodeURIComponent(cname)}`, {
            type: typeSel.value, runs_on: runsOn.value.trim(), interval_minutes: Number(interval.value),
            enabled: enabled.checked, settings, secrets });
          viewAdmin();
        } catch (err) { flash(note, err.message, false); }
      } }, "Save connector"),
      h("button", { class: "btn", onclick: () => editor.replaceChildren() }, "Cancel"), note)));
  editor.scrollIntoView({ behavior: "smooth", block: "start" });
}

async function recentItems() {
  try {
    const r = await api(`${HUB}/admin/items`, { limit: 15 });
    if (!r.items.length) return h("p", { class: "muted" }, "Nothing received yet.");
    return h("table", { class: "grid" },
      h("thead", null, h("tr", null, ["When", "Connector", "Kind", "Title", "Size"].map(t => h("th", null, t)))),
      h("tbody", null, r.items.map(i => h("tr", null,
        h("td", null, fmtDateTime(i.occurred)),
        h("td", null, i.connector), h("td", null, kindLabel(i.kind)),
        h("td", null, i.url ? h("a", { href: i.url, target: "_blank", rel: "noopener noreferrer" }, i.title) : i.title),
        h("td", { class: "n" }, `${num(i.chars)} chars`)))));
  } catch (err) { return h("p", { class: "error" }, err.message); }
}

// ---------------------------------------------------------------- admin: organizations

// Settings › Organizations: who is in each organization (code and other shared data are the organization's). A hub
// admin makes organizations and adds people; an organization's admins manage its members.
async function orgsCards() {
  let d, users = [];
  try { d = await api(`${HUB}/admin/orgs`); } catch (err) { return [h("div", { class: "error" }, err.message)]; }
  try { users = (await api(`${HUB}/admin/users`)).users; } catch { /* only admins see everyone */ }
  const redraw = () => viewAdmin();
  const cards = d.orgs.map(o => {
    const note = h("span", { class: "save-note" });
    const call = async (method, path, body) => { try { await send(method, `${HUB}/admin/orgs/${o.id}${path}`, body); redraw(); } catch (err) { flash(note, err.message, false); } };
    const name = h("input", { value: o.name, size: 30, disabled: !o.admin });
    const inOrg = new Set(o.members.map(m => m.user));
    const who = h("select", null, users.filter(u => !inOrg.has(u.id)).map(u => h("option", { value: u.id }, u.name || `Person ${u.id}`)));
    const role = h("select", null, h("option", { value: "member" }, "member"), h("option", { value: "admin" }, "admin"));
    return card(o.name, `${o.members.length} member${o.members.length === 1 ? "" : "s"}. Members see the organization's code and other shared data; its admins also manage its members and its repositories' settings.`,
      o.admin ? h("div", { class: "row" }, h("label", null, "Name", name), h("button", { class: "btn small", onclick: () => call("PATCH", "", { name: name.value }) }, "Rename"), note) : null,
      h("table", { class: "plain" }, h("tbody", null, o.members.map(m => h("tr", null,
        h("td", null, m.name || `Person ${m.user}`),
        h("td", null, o.admin ? h("select", { onchange: e => call("PUT", `/members/${m.user}`, { role: e.target.value }) },
          ["member", "admin"].map(r => h("option", { value: r, selected: r === m.role }, r))) : m.role),
        h("td", null, o.admin ? h("button", { class: "btn small", onclick: () => confirm(`Take ${m.name || "this person"} out of ${o.name}?`) && call("DELETE", `/members/${m.user}`) }, "Remove") : null))))),
      o.admin && who.options.length ? h("div", { class: "row" }, h("label", null, "Add", who), h("label", null, "as", role),
        h("button", { class: "btn small", onclick: () => call("PUT", `/members/${who.value}`, { role: role.value }) }, "Add")) : null);
  });
  if (!d.hub_admin) return cards.length ? cards : [h("p", { class: "muted" }, "You aren't in an organization yet. An admin adds you.")];
  const note = h("span", { class: "save-note" });
  const orgName = h("input", { placeholder: "e.g. Contoso", size: 24 });
  const person = h("input", { placeholder: "e.g. Sam Rivera", size: 24 });
  const personEmail = h("input", { type: "email", placeholder: "sam@example.com (optional)", size: 26 });
  const act = fn => async () => { try { await fn(); redraw(); } catch (err) { flash(note, err.message, false); } };
  return [...cards, await peopleCard(users), card("Add", "New organizations, and new people (then add them to an organization above).",
    h("div", { class: "row" }, h("label", null, "Organization", orgName), h("button", { class: "btn small", onclick: act(() => send("POST", `${HUB}/admin/orgs`, { name: orgName.value })) }, "Make it")),
    h("div", { class: "row" }, h("label", null, "Person", person), h("label", null, "Signs in as", personEmail),
      h("button", { class: "btn small", onclick: act(() => send("POST", `${HUB}/admin/users`, { name: person.value, sign_in: personEmail.value.trim() })) }, "Add them"), note))];
}

// Settings › Organizations › People (a hub admin): the e-mail each person signs in with through the sign-in gate, and
// whether someone signing in with an e-mail nobody has becomes a new person.
async function peopleCard(users) {
  let s = {};
  try { s = (await api(`${HUB}/admin`)).settings; } catch { /* the switch shows as off */ }
  const note = h("span", { class: "save-note" });
  const create = h("input", { type: "checkbox", checked: !!s.signin_create_people, onchange: async e => {
    try { await send("PATCH", `${HUB}/admin/settings`, { signin_create_people: e.target.checked }); flash(note, "Saved"); }
    catch (err) { flash(note, err.message, false); e.target.checked = !e.target.checked; }
  } });
  const row = u => {
    const email = h("input", { type: "email", value: u.sign_in || "", size: 28, placeholder: "No sign-in" });
    const rowNote = h("span", { class: "save-note" });
    return h("tr", null, h("td", null, u.name || `Person ${u.id}`), h("td", { class: "muted small" }, `${u.id}${u.admin ? " · admin" : ""}`),
      h("td", null, email),
      h("td", null, h("button", { class: "btn small", onclick: async () => {
        try { await send("PATCH", `${HUB}/admin/users/${u.id}`, { sign_in: email.value.trim() }); flash(rowNote, "Saved"); }
        catch (err) { flash(rowNote, err.message, false); }
      } }, "Save"), rowNote));
  };
  return card("People", "Who signs in with which e-mail (the e-mail of their Synology account). Someone who signs in with an e-mail nobody has here becomes a new person when the switch is on; they see nothing but their own until you add them to an organization.",
    h("div", { class: "row" }, h("label", null, create, " Add people on their first sign-in"), note),
    h("table", { class: "plain" }, h("tbody", null, users.map(row))));
}

// ---------------------------------------------------------------- admin: repositories

// mine: this connector's repositories; all: every repository (for "same as")
function reposPanel(mine, all) {
  const filter = h("input", { type: "search", placeholder: "Filter by name, alias, project…" });
  const show = h("select", null, [["all", "All"], ["on", "Collected"], ["off", "Not collected"]].map(([v, l]) => h("option", { value: v }, l)));
  const list = h("div", { class: "repo-list" });
  const note = h("span", { class: "save-note" });
  const keys = all.map(r => r.key);
  const visible = () => {
    const f = filter.value.toLowerCase();
    return mine.filter(r => (show.value === "all" || (show.value === "on") === r.searchable)
      && [r.full_name, r.label, r.project, r.description, ...r.aliases].join(" ").toLowerCase().includes(f));
  };
  const draw = () => list.replaceChildren(...visible().map(r => repoRow(r, keys, all)));
  filter.addEventListener("input", draw);
  show.addEventListener("change", draw);
  draw();
  const bulk = on => async () => {
    const shown = visible();
    if (!shown.length || !confirm(`${on ? "Collect" : "Stop collecting"} ${shown.length} repositor${shown.length === 1 ? "y" : "ies"}?`)) return;
    try {
      for (const org of new Set(shown.filter(r => r.can_edit).map(r => r.org)))
        await send("PATCH", `${HUB}/admin/repos`, { org, keys: shown.filter(r => r.can_edit && r.org === org).map(r => r.key), changes: { searchable: on } });
      flash(note, "Saved"); viewAdmin();
    }
    catch (err) { flash(note, err.message, false); }
  };
  return h("div", { class: "repos-panel" },
    h("p", { class: "muted small" }, "Tick the repositories to collect: their pull requests, issues and code are collected and searched from the connector's next run on. Open one for its branch, aliases (old or informal names), project and version (to tie v1/v2 and renamed repositories together) and \"same as\" (one project in both GitHub and Azure DevOps; only the primary's code is indexed)."),
    mine.length > 6 ? h("div", { class: "row" }, filter, show,
      h("button", { class: "btn small", onclick: bulk(true) }, "Collect all shown"),
      h("button", { class: "btn small", onclick: bulk(false) }, "Stop all shown"), note) : null,
    list);
}

function repoRow(r, keys, all) {
  const note = h("span", { class: "save-note" });
  const searchable = h("input", { type: "checkbox", checked: r.searchable });
  const indexCode = h("input", { type: "checkbox", checked: r.index_code });
  const aliases = h("input", { value: r.aliases.join(", "), placeholder: "earlier or informal names" });
  const project = h("input", { value: r.project, placeholder: "e.g. Transfer Service", size: 16 });
  const version = h("input", { value: r.version, placeholder: "v1, v2…", size: 5 });
  const branch = h("input", { value: r.branch, placeholder: r.default_branch || "default", size: 12 });
  const status = h("select", null, ["active", "legacy", "deprecated", "archived"].map(s => h("option", { value: s, selected: s === r.status }, s)));
  const sameAs = h("select", null, h("option", { value: "" }, "—"), all.filter(o => o.key !== r.key && o.org === r.org).map(o => h("option", { value: o.key, selected: o.key === r.same_as }, `${o.label} (${o.full_name})`)));
  const desc = h("textarea", { rows: 2, placeholder: "What it is, what replaced it, how it relates to other repositories" });
  desc.value = r.description;
  const qnote = h("span", { class: "save-note" });
  const quick = h("input", { type: "checkbox", checked: r.searchable, title: "Collect this repository's pull requests, issues and code",
    onclick: e => e.stopPropagation(), onchange: async () => {
      try {
        await send("PATCH", `${HUB}/admin/repos`, { org: r.org, keys: [r.key], changes: { searchable: quick.checked } });
        r.searchable = searchable.checked = quick.checked;
        flash(qnote, quick.checked ? "Collected from the next run" : "No longer collected");
      } catch (err) { flash(qnote, err.message, false); quick.checked = !quick.checked; }
    } });
  if (!r.can_edit) for (const el of [quick, searchable, indexCode, aliases, project, version, branch, status, sameAs, desc]) el.disabled = true;
  const code = r.files ? `${num(r.files)} files from ${(r.indexed_commit || "").slice(0, 7)}${r.indexed_at ? ", " + ago(r.indexed_at) : ""}` : (r.searchable && r.index_code ? "waiting for the next connector run" : "not indexed");
  return h("details", { class: "repo" + (r.searchable ? " on" : "") },
    h("summary", null,
      h("span", { class: "repo-name" }, quick, " ", h("span", { class: "badge" }, r.host === "ado" ? "ADO" : "GitHub"), " ", h("b", null, r.label), h("span", { class: "muted" }, ` ${r.full_name}`),
        r.org_name ? h("span", { class: "badge", title: r.can_edit ? "Its organization" : "Its organization (only its admins change it)" }, r.org_name) : null),
      h("span", { class: "muted small" }, [r.project && `${r.project} ${r.version}`.trim(), r.status !== "active" && r.status, r.same_as && "duplicate", r.archived && "archived on host", r.searchable ? `collected · ${code}` : "not collected"].filter(Boolean).join(" · ")), qnote),
    h("div", { class: "repo-form" },
      h("label", { class: "inline" }, searchable, " Collect (pull requests, issues and code)"),
      h("label", { class: "inline" }, indexCode, " Index code"),
      h("label", null, "Aliases (comma separated)", aliases),
      h("label", null, "Project", project), h("label", null, "Version", version), h("label", null, "Status", status),
      h("label", null, "Branch to index", branch), h("label", null, "Same as", sameAs),
      h("label", { class: "wide" }, "Description", desc),
      r.source_description ? h("div", { class: "muted small wide" }, `Host description: ${r.source_description}`) : null,
      r.code_message ? h("div", { class: "muted small wide" }, `Last code sync: ${r.code_message}`) : null,
      h("div", { class: "row wide" }, h("button", { class: "btn primary small", onclick: async () => {
        try {
          await send("PATCH", `${HUB}/admin/repos`, { org: r.org, keys: [r.key], changes: {
            searchable: searchable.checked, index_code: indexCode.checked, aliases: aliases.value.split(",").map(x => x.trim()).filter(Boolean),
            project: project.value, version: version.value, status: status.value, branch: branch.value.trim(), same_as: sameAs.value, description: desc.value } });
          flash(note, "Saved");
        } catch (err) { flash(note, err.message, false); }
      } }, "Save"), note)));
}

// ---------------------------------------------------------------- PR reviews

const SEV_CLASS = { blocker: "sev-blocker", major: "sev-major", minor: "sev-minor", nit: "sev-nit", question: "sev-question" };
let reviewPoll = null;

// The Reviews page in sections, like Settings: start a review and what's waiting on you; past reviews; rules; settings
const REVIEW_SECTIONS = [["new", "Review a PR"], ["mine", "My PRs"], ["past", "Past reviews"], ["rules", "Rules"], ["settings", "Settings"]];
let reviewsLimit = 50;

async function viewReviews(params) {
  clearTimeout(reviewPoll);
  const id = params.get("id");
  const root = h("div", { class: "list-inner" });
  mount(root);
  if (id) return showReview(root, id);
  if (params.get("start")) return reviewStart(root, params.get("start"), params.get("focus") || "");
  const section = params.get("section") || "new";
  loading(root);
  const url = h("input", { type: "url", placeholder: "Pull request link (GitHub or Azure DevOps), or owner/repo#12", required: true });
  const focus = h("textarea", { rows: 2, placeholder: "Optional: what to focus on, e.g. \"check the retry logic against what we agreed in the design review\"" });
  const note = h("span", { class: "save-note" });
  let data, rules;
  try { [data, rules] = await Promise.all([api(`${HUB}/reviews`, { limit: reviewsLimit }), section === "rules" ? api(`${HUB}/review-rules`) : null]); }
  catch (err) { return failed(root, err); }
  const unread = data.reviews.reduce((n, r) => n + (r.unread || 0), 0);
  const nav = h("div", { class: "seg admin-nav" }, REVIEW_SECTIONS.map(([k, label]) =>
    h("button", { type: "button", class: k === section ? "on" : "", onclick: () => go("reviews", k === "new" ? {} : { section: k }) },
      label, k === "past" && unread ? h("span", { class: "tab-badge" }, String(unread)) : null)));
  if (section === "past") return root.replaceChildren(nav, pastReviews(data.reviews, params.get("q") || ""));
  if (section === "mine") return root.replaceChildren(nav, myPrs());
  if (section === "rules") return root.replaceChildren(nav, rulesSection(rules.rules));
  if (section === "settings") return root.replaceChildren(nav, reviewSettings(data.settings),
    h("p", { class: "muted small" }, h("a", { href: `${API}${HUB}/reviews/export`, download: "pr-reviews.jsonl" }, "Download review history for training (JSON lines)"),
      " · one record per finding: the PR, rules and context used, the model's suggestion, what you posted or changed, your rating, and the replies."));
  const form = h("form", { class: "review-start", onsubmit: e => {
    e.preventDefault();
    go("reviews", { start: url.value.trim(), ...(focus.value.trim() ? { focus: focus.value.trim() } : {}) });
  } }, h("div", { class: "searchbar" }, url, h("button", { class: "btn primary", type: "submit" }, "Review")), focus, note);
  const recent = data.reviews.slice(0, 3);
  root.replaceChildren(nav,
    h("h2", { class: "page-h" }, "Review a pull request"),
    h("p", { class: "muted small" }, "Your rules are applied, and your notes, transcripts, chats, email, pages and other repositories are searched for decisions that bear on the change. Nothing is posted until you choose comments and click Post."),
    form,
    reviewRequests(),
    recent.length ? h("div", { class: "row" }, h("div", { class: "panel-title grow" }, "Your latest reviews"),
      h("button", { class: "btn small", onclick: () => go("reviews", { section: "past" }) }, `All past reviews${unread ? ` · ${unread} new` : ""}`)) : null,
    recent.length ? reviewCards(recent) : null);
}

// A review done outside Priority Hub: only the mark, or what the reviewer recorded (Claude through the MCP server)
const OUTCOME = { approved: ["okb", "approved"], changes_requested: ["sev-major", "changes requested"], commented: ["meaning", "commented"] };
function externalReview(r) {
  const res = r.result, again = h("div", { class: "row" },
    h("button", { class: "btn small", onclick: () => go("reviews", { start: r.pr_url }) }, "Review it with Priority Hub too"));
  if (!res || !res.verdict) return h("section", { class: "admin admin-card" },
    h("p", null, `You marked this pull request reviewed on ${fmtDateTime(r.created)}. You reviewed it outside Priority Hub, so there are no findings here.`), again);
  const [cls, word] = OUTCOME[res.verdict] || ["", res.verdict];
  const md = text => h("div", { class: "note-body" }, renderLines(text.split("\n")));
  return h("div", { class: "external-review" },
    h("section", { class: "admin admin-card" },
      h("div", { class: "row" }, h("span", { class: "badge " + cls }, word),
        res.risk ? h("span", { class: "badge meaning" }, `${res.risk} risk`) : null,
        h("span", { class: "muted small" }, `Reviewed by ${res.by} outside Priority Hub, recorded ${fmtDateTime(r.finished || r.created)}. Nothing was posted to the pull request from here.`)),
      res.summary ? md(res.summary) : null),
    h("div", { class: "panel-title" }, `${res.findings.length} finding${res.findings.length === 1 ? "" : "s"}`),
    ...(res.findings.length ? res.findings.map(f => h("div", { class: "finding" },
      h("div", { class: "finding-head" }, h("span", { class: "badge " + (SEV_CLASS[f.severity] || "") }, f.severity),
        h("b", null, f.title || "(finding)"),
        f.file ? h("span", { class: "muted small" }, `${f.file}${f.line ? ":" + f.line : ""}`) : null),
      md(f.comment),
      f.rationale ? h("details", { class: "enrich" }, h("summary", null, "Why"), md(f.rationale)) : null))
      : [h("p", { class: "muted" }, "No findings.")]),
    res.notes ? h("div", null, h("div", { class: "panel-title" }, "Notes"), md(res.notes)) : null,
    again);
}

function reviewCards(list) {
  return h("ul", { class: "results" }, list.map(r => h("li", { class: "card", onclick: () => go("reviews", { id: r.id }) },
    h("div", { class: "card-title row" }, h("span", { class: "grow" }, r.title || r.pr_url),
      r.status !== "running" ? h("button", { class: "btn small icon", title: "Remove this review", onclick: e => { e.stopPropagation(); removeReview(r); } }, "✕") : null),
    h("div", { class: "meta" }, h("span", null, fmtDateTime(r.created)), h("span", null, r.repo_key),
      h("span", { class: "badge " + (r.status === "failed" ? "warn" : ["done", "reviewed"].includes(r.status) ? "okb" : "meaning") },
        r.status === "running" ? r.step : r.status === "reviewed" ? (r.step ? `reviewed by ${r.step}` : "reviewed elsewhere") : r.status),
      r.unread ? h("span", { class: "badge sev-major" }, `${r.unread} new`) : null,
      r.watch ? h("span", { class: "muted small" }, "watching") : null,
      r.pr_state && !["open", "active"].includes(r.pr_state) ? h("span", { class: "muted small" }, r.pr_state) : null))));
}

// My PRs: your open pull requests, what each needs from you first (changes requested, new comments, failing checks,
// conflicts, ready to merge), then the ones waiting on others
function myPrs() {
  const box = h("div", null, h("div", { class: "loading" }, "Checking GitHub and Azure DevOps…"));
  const VOTE = { approved: ["okb", "approved"], changes: ["sev-major", "changes requested"], rejected: ["sev-blocker", "rejected"], waiting: ["sev-major", "waiting for you"], dismissed: ["", "dismissed"] };
  const card = x => h("li", { class: "card req" + (x.needs.length ? " needs-you" : "") },
    h("div", { class: "card-title" }, h("a", { href: x.url, target: "_blank", rel: "noopener noreferrer" }, x.title || `#${x.number}`)),
    h("div", { class: "meta" },
      h("span", { class: "badge" }, x.host === "ado" ? "ADO" : "GitHub"), h("span", null, `${x.repo} #${x.number}`),
      x.draft ? h("span", { class: "badge" }, "draft") : null,
      ...x.votes.map(v => h("span", { class: "badge " + (VOTE[v.state] || ["", v.state])[0] }, `${v.who}: ${(VOTE[v.state] || ["", v.state])[1]}`)),
      x.waiting_on.length ? h("span", { class: "muted small" }, `waiting on ${x.waiting_on.join(", ")}`) : null,
      x.checks ? h("span", { class: "muted small" }, x.checks.failed.length ? "" : x.checks.pending ? `checks running (${x.checks.pending})` : x.checks.total ? "checks passed" : "") : null,
      x.activity ? h("span", { class: "muted small" }, `active ${ago(Date.parse(x.activity) / 1000)}`) : null),
    x.needs.length ? h("div", { class: "needs" }, x.needs.map(n => h("span", { class: "badge sev-major" }, n.text))) : h("div", { class: "muted small" }, "Nothing needed from you right now."),
    x.new.length ? h("ul", { class: "new-comments" }, x.new.map(c => h("li", null, h("b", null, c.who), " ", h("span", { class: "muted small" }, c.at ? ago(Date.parse(c.at) / 1000) : ""), ": ",
      c.url ? h("a", { href: c.url, target: "_blank", rel: "noopener noreferrer" }, inline(c.body.slice(0, 280))) : inline(c.body.slice(0, 280))))) : null);
  const load = refresh => api(`${HUB}/reviews/mine`, refresh ? { refresh: 1 } : {}).then(d => {
    const needs = d.prs.filter(x => x.needs.length), rest = d.prs.filter(x => !x.needs.length);
    box.replaceChildren(
      h("div", { class: "row" }, h("h2", { class: "page-h grow" }, `My pull requests · ${d.prs.length}`), listChecked(d, box, load),
        h("button", { class: "btn small", onclick: () => { box.querySelector(".results")?.classList.add("dim"); load(true); } }, "Refresh")),
      ...d.problems.map(p => h("div", { class: "alert" }, p)),
      needs.length ? h("div", { class: "panel-title" }, `Need you · ${needs.length}`) : null,
      needs.length ? h("ul", { class: "results" }, needs.map(card)) : null,
      rest.length ? h("div", { class: "panel-title" }, `Waiting on others · ${rest.length}`) : null,
      rest.length ? h("ul", { class: "results" }, rest.map(card)) : null,
      !d.prs.length ? h("p", { class: "muted" }, "You have no open pull requests.") : null,
      h("p", { class: "muted small" }, "Your open pull requests on GitHub and Azure DevOps, checked live with the connectors' tokens. The ones that need you are also in Focus."));
  }).catch(err => box.replaceChildren(h("div", { class: "error" }, err.message)));
  load(false);
  return box;
}

// Past reviews: searchable by title, repository or link; ones with new replies first in their own group
function pastReviews(all, q) {
  const input = h("input", { type: "search", value: q, placeholder: "Find a review by title, repository or link", enterkeyhint: "search" });
  const out = h("div");
  const draw = () => {
    const words = input.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const hit = r => words.every(w => `${r.title} ${r.repo_key} ${r.pr_url}`.toLowerCase().includes(w));
    const shown = all.filter(hit), fresh = shown.filter(r => r.unread), rest = shown.filter(r => !r.unread);
    out.replaceChildren(
      !all.length ? h("p", { class: "muted" }, "No reviews yet.") : !shown.length ? h("p", { class: "muted" }, "No review matches.") : null,
      fresh.length ? h("div", { class: "panel-title" }, `With new replies · ${fresh.length}`) : null,
      fresh.length ? reviewCards(fresh) : null,
      fresh.length && rest.length ? h("div", { class: "panel-title" }, "Others") : null,
      rest.length ? reviewCards(rest) : null,
      all.length >= reviewsLimit ? h("div", { class: "row" }, h("button", { class: "btn", onclick: () => { reviewsLimit += 50; refresh(); } }, "Show older reviews"),
        h("span", { class: "muted small" }, `the latest ${all.length}`)) : null);
  };
  input.addEventListener("input", draw);
  draw();
  return h("div", null, h("div", { class: "searchbar" }, input), out);
}

// Open PRs waiting on your review: requested from you (or your teams) and not yet reviewed, voted on or declined

// When a PR list was checked; while a newer one is being fetched (the kept one is shown at once), load it again
// shortly, so the page catches up without waiting
function listChecked(d, box, load) {
  if (d.refreshing) setTimeout(() => { if (box.isConnected) load(false); }, 4000);
  return h("span", { class: "muted small" }, d.refreshing ? "Checking for changes…" : d.at ? `checked ${ago(d.at)}` : "");
}

function reviewRequests() {
  const box = h("div", { class: "requests" }, h("div", { class: "panel-title" }, "Waiting on your review"),
    h("div", { class: "loading" }, "Checking GitHub and Azure DevOps…"));
  const load = refresh => api(`${HUB}/reviews/requests`, refresh ? { refresh: 1 } : {})
    .then(d => drawRequests(box, d, load))
    .catch(err => box.replaceChildren(h("div", { class: "panel-title" }, "Waiting on your review"), h("div", { class: "error" }, err.message)));
  load(false);
  return box;
}

function drawRequests(box, d, load) {
  const shown = d.prs;
  const daysOld = x => x.created ? Math.floor((Date.now() - Date.parse(x.created)) / 86400000) : null;
  box.replaceChildren(
    h("div", { class: "row" }, h("div", { class: "panel-title grow" }, `Waiting on your review · ${shown.length}`), listChecked(d, box, load),
      h("button", { class: "btn small", onclick: () => { box.querySelector(".req-list")?.classList.add("dim"); load(true); } }, "Refresh")),
    ...d.problems.map(p => h("div", { class: "alert" }, p)),
    shown.length ? h("ul", { class: "results req-list" }, shown.map(x => {
      const age = daysOld(x);
      return h("li", { class: "card req" },
        h("div", { class: "card-title" }, h("a", { href: x.url, target: "_blank", rel: "noopener noreferrer" }, x.title || `#${x.number}`)),
        h("div", { class: "meta" },
          h("span", { class: "badge" }, x.host === "ado" ? "ADO" : "GitHub"), h("span", null, `${x.repo} #${x.number}`),
          h("span", null, `by ${x.author}`),
          age !== null ? h("span", { class: age >= 7 ? "badge sev-major" : "muted small" }, age === 0 ? "today" : `${age}d old`) : null,
          x.required ? h("span", { class: "badge sev-blocker" }, "required") : null,
          x.draft ? h("span", { class: "badge" }, "draft") : null,
          x.reason === "reviewer" ? h("span", { class: "badge okb" }, "reviewer") : null,
          x.tagged ? h("span", { class: "badge meaning", title: `In "${x.tagged.chat}" at ${x.tagged.when}` }, `tagged by ${x.tagged.by}`) : null,
          h("span", { class: "grow" }),
          h("button", { class: "btn small", title: "You reviewed it elsewhere: keep it in Past reviews and take it off this list", onclick: async e => {
            e.target.disabled = true;
            try {
              const r = await send("POST", `${HUB}/reviews/reviewed`, { pr_url: x.url, title: x.title || `#${x.number}`, author: x.author || "", repo: x.repo || "" });
              d.prs = d.prs.filter(y => y !== x);
              d.marked = [{ ...x, marked_id: r.id, marked_at: r.created }, ...(d.marked || [])];
              drawRequests(box, d, load);
            } catch (err) { e.target.disabled = false; alert(err.message); }
          } }, "Reviewed"),
          x.review_id ? h("button", { class: "btn small", onclick: () => go("reviews", { id: x.review_id }) }, "Open my Priority Hub review")
            : h("button", { class: "btn small primary", onclick: () => go("reviews", { start: x.url }) }, "Review with Priority Hub")));
    })) : h("p", { class: "muted" }, "Nothing is waiting on your review."),
    (d.marked || []).length ? h("details", { class: "marked-reviewed" }, h("summary", { class: "muted small" }, `Marked reviewed, still open · ${d.marked.length}`),
      h("ul", { class: "results" }, d.marked.map(x => h("li", { class: "card req" },
        h("div", { class: "card-title" }, h("a", { href: x.url, target: "_blank", rel: "noopener noreferrer" }, x.title || `#${x.number}`)),
        h("div", { class: "meta" }, h("span", { class: "badge" }, x.host === "ado" ? "ADO" : "GitHub"), h("span", null, `${x.repo} #${x.number}`),
          h("span", null, `by ${x.author}`), h("span", { class: "muted small" }, `marked reviewed ${fmtDateTime(x.marked_at)}`), h("span", { class: "grow" }),
          h("button", { class: "btn small", title: "Put it back on the list (the mark is removed from Past reviews)", onclick: async e => {
            e.target.disabled = true;
            try {
              await send("DELETE", `${HUB}/reviews/${x.marked_id}`);
              d.marked = d.marked.filter(y => y !== x);
              const { marked_id, marked_at, ...back } = x;
              d.prs = [...d.prs, back].sort((a, b) => (a.created || "").localeCompare(b.created || ""));
              drawRequests(box, d, load);
            } catch (err) { e.target.disabled = false; alert(err.message); }
          } }, "Undo")))))) : null,
    h("p", { class: "muted small" }, "Open pull requests you haven't reviewed (GitHub) or voted on (Azure DevOps) yet, and haven't marked Reviewed here, where you're a reviewer yourself, or someone named you in a Teams chat message with the link in the last 14 days. Requests only to a team you're on aren't listed. The last list is shown at once; when it's over a minute old it's checked again in the background, and Refresh waits for a fresh one."));
}

async function removeReview(r) {
  if (!confirm(r.status === "reviewed"
    ? `Remove the "reviewed" mark on "${r.title || r.pr_url}"?\n\nIf your review is still requested, it goes back on "Waiting on your review". Nothing on the pull request changes.`
    : `Remove your Priority Hub review of "${r.title || r.pr_url}"?\n\nIts findings, ratings and reply history are deleted here. Nothing on the pull request changes.`)) return;
  try { await send("DELETE", `${HUB}/reviews/${r.id}`); if (route().params.get("id")) go("reviews", { section: "past" }); else refresh(); }
  catch (err) { alert(err.message); }
}

function rulesSection(rules) {
  const list = h("div", { class: "rule-list" });
  const draw = () => list.replaceChildren(...rules.map(r => ruleEditor(r, draw, rules)), h("button", { class: "btn small", onclick: () => {
    rules.push({ id: null, name: "", text: "", scope: "all", enabled: true }); draw();
  } }, "Add a rule"));
  draw();
  return h("section", { class: "admin admin-card", style: "margin-top:18px" }, h("h2", null, "Review rules"),
    h("p", { class: "sub" }, "Checked on every review they apply to. Scope: all repositories, project:<name> (from Admin › Repositories), or repo:<key> such as repo:github:acme/payments."),
    skillImport(rules, draw), list);
}

// Import a skill (a .zip with SKILL.md and references/*.md, or one .md) as a rule: its instructions become the rule and
// its other files the documents the rule cites. Kept here on your hub, not in any repository; nothing in it is run.
function skillImport(rules, redraw) {
  const file = h("input", { type: "file", accept: ".zip,.md" });
  const scope = h("input", { placeholder: "all", size: 26, title: "all, project:<name> or repo:<key>" });
  const note = h("span", { class: "save-note" });
  const go_ = h("button", { class: "btn small primary", type: "button", onclick: async () => {
    const f = file.files[0];
    if (!f) return flash(note, "Choose a .zip or .md file", false);
    go_.disabled = true;
    try {
      const bytes = new Uint8Array(await f.arrayBuffer());
      let bin = ""; for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
      const r = await send("POST", `${HUB}/review-rules/import`, { filename: f.name, data: btoa(bin), scope: scope.value.trim() });
      const at = rules.findIndex(x => x.id === r.id);
      if (at >= 0) rules[at] = r; else rules.push(r);
      redraw();
      flash(note, `${r.replaced ? "Replaced" : "Added"} "${r.name}" with ${Math.round(r.reference_chars / 1000)} KB of reference`);
      file.value = "";
    } catch (err) { flash(note, err.message, false); }
    go_.disabled = false;
  } }, "Import");
  return h("details", { class: "skill-import" }, h("summary", null, "Import a skill as a rule"),
    h("p", { class: "muted small" }, "A Claude skill (.zip with SKILL.md and references, or a single .md): its instructions become the rule, and its reference files are given to reviews in its scope, so findings can cite their clauses. Importing a skill with the same name again updates it. It is stored on your hub only."),
    h("div", { class: "row" }, file, h("label", { class: "inline" }, "Scope ", scope), go_, note));
}

function ruleEditor(r, redraw, rules) {
  const name = h("input", { value: r.name, placeholder: "Rule name, e.g. Idempotent money movement" });
  const scope = h("input", { value: r.scope, placeholder: "all", size: 26 });
  const enabled = h("input", { type: "checkbox", checked: r.enabled });
  const text = h("textarea", { rows: 3, placeholder: "What to check, in your words." });
  text.value = r.text;
  const note = h("span", { class: "save-note" });
  if ((r.text || "").length > 300) text.rows = 8;
  return h("div", { class: "rule" },
    h("div", { class: "row" }, h("label", { class: "grow" }, "Name", name), h("label", null, "Scope", scope), h("label", { class: "inline" }, enabled, " On")),
    text,
    r.reference_chars ? h("div", { class: "muted small" }, `Reference: ${Math.round(r.reference_chars / 1000)} KB`,
      r.reference_files && r.reference_files.length ? ` (${r.reference_files.map(f => f.split("/").pop()).join(", ")})` : "",
      r.source ? ` · ${r.source}` : "", " · included in reviews in this rule's scope; import the skill again to update it") : null,
    h("div", { class: "row" },
      h("button", { class: "btn primary small", onclick: async () => {
        try {
          const saved = await send(r.id ? "PUT" : "POST", `${HUB}/review-rules${r.id ? "/" + r.id : ""}`, { name: name.value, text: text.value, scope: scope.value.trim() || "all", enabled: enabled.checked });
          Object.assign(r, saved); flash(note, "Saved");
        } catch (err) { flash(note, err.message, false); }
      } }, "Save"),
      h("button", { class: "btn small", onclick: async () => {
        if (r.id) { if (!confirm(`Delete the rule "${r.name}"?`)) return; try { await send("DELETE", `${HUB}/review-rules/${r.id}`); } catch (err) { return flash(note, err.message, false); } }
        rules.splice(rules.indexOf(r), 1); redraw();
      } }, "Delete"), note));
}

// The groups of sources a review searches. Fewer groups means a smaller prompt (fewer tokens) per review.
const SOURCE_LABELS = [["notes", "Notes and meetings", "notes, 1:1s, meeting transcripts and summaries, to-dos"],
  ["messages", "Chats and email", "Teams chats and Outlook mail"],
  ["work", "PRs, work items and pages", "other pull requests, work items and issues, Confluence pages"],
  ["code", "Code in other repositories", "matching code and related repositories in the same project"]];

function sourcePicker(current) {
  const boxes = {};
  const summary = h("span");
  const describe = () => {
    const on = SOURCE_LABELS.filter(([k]) => boxes[k].checked).map(([, l]) => l.toLowerCase());
    summary.textContent = on.length === SOURCE_LABELS.length ? "everything" : on.length ? on.join(", ") : "nothing (the diff and your rules only)";
  };
  const el = h("div", { class: "row sources" }, SOURCE_LABELS.map(([k, label, hint]) => {
    boxes[k] = h("input", { type: "checkbox", checked: current[k] !== false, onchange: describe });
    return h("label", { class: "inline", title: hint }, boxes[k], " " + label);
  }));
  describe();
  return { el, summary, value: () => Object.fromEntries(SOURCE_LABELS.map(([k]) => [k, boxes[k].checked])) };
}

function reviewSettings(s) {
  const reviewModel = h("input", { value: s.review_model, size: 22 });
  const plannerModel = h("input", { value: s.planner_model, size: 22 });
  const endpoint = h("input", { value: s.review_endpoint, size: 10 });
  const minutes = h("input", { type: "number", min: 1, max: 1440, value: s.watch_minutes });
  const webhook = h("input", { value: s.notify_webhook || "", placeholder: "https://… (optional)", size: 34 });
  const note = h("span", { class: "save-note" });
  const pick = sourcePicker(s.review_sources || {});
  const srcNote = h("span", { class: "save-note" });
  const sourcesCard = h("section", { class: "admin admin-card" }, h("h2", null, "What reviews search by default"),
    h("p", { class: "sub" }, "Context for a review comes from these groups. Leaving some out makes each review's prompt smaller and cheaper. You can change them for one review in the form above."),
    pick.el, h("div", { class: "row" }, h("button", { class: "btn small", onclick: async () => {
      try { await send("PATCH", `${HUB}/admin/settings`, { review_sources: pick.value() }); flash(srcNote, "Saved"); }
      catch (err) { flash(srcNote, err.message, false); }
    } }, "Save"), srcNote));
  return [sourcesCard, h("section", { class: "admin admin-card" }, h("h2", null, "Review models"),
    h("p", { class: "sub" }, "Reviews run on the named AI endpoint (normally the cloud one; small local models can't review code well) and count toward the spending limits in Admin. Set a price for the review model in Admin › Prices."),
    h("div", { class: "row" }, sharedLabel("Review model", reviewModel), sharedLabel("Search-planning model", plannerModel), sharedLabel("Endpoint", endpoint)),
    h("div", { class: "row" }, sharedLabel("Check PRs for replies every (minutes)", minutes),
      h("label", { class: "grow" }, "Notify webhook (Teams workflow, Slack or ntfy)", webhook),
      h("button", { class: "btn small", onclick: async () => {
        try { await saveSettings({ review_model: reviewModel.value.trim(), planner_model: plannerModel.value.trim(), review_endpoint: endpoint.value.trim(), watch_minutes: Number(minutes.value), notify_webhook: webhook.value.trim() }); flash(note, "Saved"); }
        catch (err) { flash(note, err.message, false); }
      } }, "Save"), note))];
}

// A review's start page: what the PR changes (its facts and a short summary), what the review will use (your rules,
// the repository's instructions, the context to search, your focus), and which model runs it. Nothing runs until Start.
async function reviewStart(root, prUrl, focusText) {
  const back = h("button", { class: "btn small", onclick: () => go("reviews", {}) }, "‹ Reviews");
  root.replaceChildren(back, h("div", { class: "loading" }, "Reading the pull request…"));
  let p;
  try { p = await api(`${HUB}/reviews/prepare`, { pr_url: prUrl }); } catch (err) { return root.replaceChildren(back, h("div", { class: "error" }, err.message)); }
  if (route().params.get("start") !== prUrl) return;  // moved on while it loaded
  const pr = p.pr;
  crumb(pr.title || "Start a review");
  const head = h("header", { class: "note-head" }, back,
    h("h1", null, pr.title || prUrl),
    h("div", { class: "note-meta" }, h("span", { class: "badge meaning" }, pr.repo_label),
      pr.author ? h("span", null, `by ${pr.author}`) : null,
      pr.source_branch ? h("span", null, `${pr.source_branch} → ${pr.target_branch}`) : null,
      h("span", null, `${plural(pr.file_count, "file")} · +${pr.additions} −${pr.deletions}`),
      pr.comments ? h("span", null, plural(pr.comments, "comment thread")) : null,
      pr.state && pr.state !== "open" && pr.state !== "active" ? h("span", { class: "badge warn" }, pr.state) : null,
      h("a", { href: pr.url || prUrl, target: "_blank", rel: "noopener noreferrer" }, "Open PR ↗")));

  // 1. summary
  const summaryBody = h("div", { class: "loading" }, `Summarizing with ${p.planner_model || "the quick model"}…`);
  const settle = () => summaryBody.classList.remove("loading");
  send("POST", `${HUB}/reviews/summary`, { pr_url: prUrl }).then(s => { settle(); summaryBody.replaceChildren(
    s.summary ? h("p", null, ...inline(s.summary)) : h("p", { class: "muted" }, "The model gave no summary."),
    s.areas.length ? h("div", null, h("div", { class: "panel-title" }, "Worth a close look"), h("ul", null, s.areas.map(a => h("li", null, ...inline(a))))) : null,
    h("div", { class: "muted small" }, `Summary by ${s.model} (quick model, metered).`)); })
    .catch(err => { settle(); summaryBody.replaceChildren(h("div", { class: "muted small" }, `No summary: ${err.message}`)); });
  const summary = card("Summary", "",
    summaryBody,
    pr.description ? h("details", { class: "enrich" }, h("summary", null, "The author's description"), h("div", { class: "enrich-text md-preview" }, ...renderMarkdown(pr.description))) : h("p", { class: "muted small" }, "The PR has no description."),
    h("details", { class: "enrich" }, h("summary", null, `Changed files (${pr.file_count})`),
      h("table", { class: "grid files-table" }, h("tbody", null, pr.files.map(f => h("tr", null,
        h("td", { class: "muted small" }, f.status), h("td", null, h("code", null, f.path)),
        h("td", { class: "c small" }, h("span", { class: "add" }, `+${f.additions}`), " ", h("span", { class: "del" }, `−${f.deletions}`)))))),
      pr.file_count > pr.files.length ? h("div", { class: "muted small" }, `…and ${pr.file_count - pr.files.length} more`) : null),
    p.too_big ? h("div", { class: "alert" }, `This PR changes ${pr.file_count} files; the review reads the first ${p.max_files}.`) : null,
    p.earlier_review ? h("div", { class: "alert" }, "You reviewed this PR before. ",
      h("a", { href: `#/reviews?id=${encodeURIComponent(p.earlier_review)}` }, "Open that review"), " or start a new one below.") : null);

  // 2. rules and details
  const focus = h("textarea", { rows: 2, placeholder: "Optional: what to focus on, e.g. \"check the retry logic against what we agreed in the design review\"" });
  focus.classList.add("start-focus");
  focus.value = focusText;
  const pick = sourcePicker(p.sources || {});
  const details = card("Rules and details", "What the review applies and looks up. Change your rules under Reviews › Rules.",
    h("div", { class: "panel-title" }, `Your rules for ${pr.repo_label} (${p.rules.length})`),
    p.rules.length ? h("ol", { class: "start-rules" }, p.rules.map(r => h("li", null,
      h("details", null, h("summary", null, h("b", null, r.name), " ", h("span", { class: "badge" }, r.scope === "all" ? "all repositories" : r.scope)),
        h("div", { class: "muted small pre" }, r.text))))) : h("p", { class: "muted small" }, "No rules apply to this repository: the review uses general good practice."),
    h("div", { class: "panel-title" }, "The repository's own instructions"),
    p.conventions.length ? h("div", { class: "row" }, p.conventions.map(c => h("code", null, c))) : h("p", { class: "muted small" }, "None found (CLAUDE.md, AGENTS.md and the like)."),
    h("div", { class: "panel-title" }, "Context to search"), pick.el,
    h("div", { class: "panel-title" }, "Focus"), focus);

  // 3. model
  let chosen = (p.models.find(m => m.default) || p.models[0]).key;
  const choices = h("div", { class: "model-choices" }, p.models.map(m => h("label", { class: "model-choice" },
    h("input", { type: "radio", name: "review-model", value: m.key, checked: m.key === chosen, onchange: () => { chosen = m.key; } }),
    h("span", null, h("b", null, m.label), " ", h("code", null, m.model), h("span", { class: "muted small" }, ` on ${m.endpoint}`)))));
  const note = h("span", { class: "save-note" });
  const startBtn = h("button", { class: "btn primary", onclick: async () => {
    startBtn.disabled = true;
    try {
      const r = await send("POST", `${HUB}/reviews`, { pr_url: prUrl, focus: focus.value.trim(), sources: pick.value(), model: chosen });
      go("reviews", { id: r.id });
    } catch (err) { startBtn.disabled = false; flash(note, err.message, false); }
  } }, "Start the review");
  const modelCard = card("Model", "The model that writes the review, checks each finding and helps with replies. Planning the searches uses the quick model.",
    choices,
    p.models.some(m => m.key === "coding") ? null : h("p", { class: "muted small" }, "No coding model is set. An admin can add one in ",
      h("a", { href: "#/admin?section=ai" }, "Settings › AI models"), "."),
    h("div", { class: "row" }, startBtn, note));
  root.replaceChildren(head, summary, details, modelCard);
}

async function showReview(root, id) {
  let r;
  try { r = await api(`${HUB}/reviews/${id}`); } catch (err) { return failed(root, err); }
  if (route().params.get("id") === String(id)) crumb(r.title || "Review");
  const back = h("button", { class: "btn small", onclick: () => go("reviews", {}) }, "‹ Reviews");
  const pr = r.pr || {};
  const head = h("header", { class: "note-head" }, back,
    h("h1", null, r.title || r.pr_url),
    h("div", { class: "note-meta" }, pr.repo_label ? h("span", { class: "badge meaning" }, pr.repo_label) : null,
      pr.author ? h("span", null, `by ${pr.author}`) : null, pr.source_branch ? h("span", null, `${pr.source_branch} → ${pr.target_branch}`) : null,
      pr.files ? h("span", null, `${pr.files.length} files`) : null,
      r.models && r.models.review ? h("span", { class: "muted small", title: `On ${r.models.endpoint || "the review endpoint"}` },
        `${r.models.choice === "coding" ? "coding model" : "model"}: ${r.models.review}`) : null,
      h("a", { href: pr.url || r.pr_url, target: "_blank", rel: "noopener noreferrer" }, "Open PR ↗"),
      r.status !== "running" ? h("button", { class: "btn small", onclick: () => removeReview(r) }, "Remove") : null));
  if (r.status === "running") {
    root.replaceChildren(head, h("div", { class: "loading" }, `Working: ${r.step}…`));
    reviewPoll = setTimeout(() => { if (route().params.get("id") === id) showReview(root, id); }, 2500);
    return;
  }
  if (r.status === "failed") return root.replaceChildren(head, h("div", { class: "alert" }, `The review failed: ${r.error}`));
  if (r.status === "reviewed") return root.replaceChildren(head, externalReview(r));
  const res = r.result;
  if ((r.events || []).some(e => !e.seen)) send("POST", `${HUB}/reviews/${id}/seen`).then(updateReviewBadge).catch(() => {});
  const ctxByLabel = Object.fromEntries((r.context || []).map(c => [c.label, c]));
  const eventsFor = fid => (r.events || []).filter(e => e.finding_id === fid);
  const picks = new Map();
  const findings = res.findings.map(f => {
    const pick = h("input", { type: "checkbox", checked: ["blocker", "major"].includes(f.severity) && !f.already_raised_by });
    const text = h("textarea", { rows: Math.min(8, 2 + Math.ceil(f.comment.length / 90)) });
    text.value = f.comment;
    picks.set(f.id, { pick, text });
    return h("div", { class: "finding" + (f.decision ? " posted" : "") },
      h("div", { class: "finding-head" }, pick,
        f.decision ? h("span", { class: "badge okb" }, f.decision === "edited" ? "posted (edited)" : "posted") : null,
        h("span", { class: "badge " + SEV_CLASS[f.severity] }, f.severity),
        checkBadge(f),
        f.already_raised_by ? h("span", { class: "badge meaning", title: ((f.duplicate || {}).reason || "") + " It's unticked so it isn't posted twice." }, `already raised by ${f.already_raised_by}`) : null,
        f.duplicate && f.duplicate.closed ? h("span", { class: "badge " + (f.duplicate.still_there ? "sev-major" : ""), title: f.duplicate.reason || "" },
          f.duplicate.still_there ? `raised by ${f.duplicate.by}, marked ${f.duplicate.status}, but still in the code` : `raised before by ${f.duplicate.by} (marked ${f.duplicate.status})`) : null,
        h("b", null, f.title || "(finding)"),
        f.file ? h("span", { class: "muted small" }, `${f.file}${f.line ? ":" + f.line : " (whole file)"}`) : h("span", { class: "muted small" }, "general comment"),
        f.rule ? h("span", { class: "badge" }, `rule ${f.rule}: ${(res.rules.find(x => x.n === f.rule) || {}).name || ""}`) : null),
      h("label", { class: "muted small" }, "Comment to post (edit freely):"), text,
      f.verification && f.verification.reason && f.verification.verdict !== "not_checked" ? h("div", { class: "check-note " + f.verification.verdict },
        h("b", null, f.verification.verdict === "confirmed" ? "Checked against the code: " : f.verification.verdict === "refuted" ? "The check disagreed (restored by you): " : "The check couldn't confirm it: "),
        ...inline(f.verification.reason), f.verification.severity_before ? ` (lowered from ${f.verification.severity_before})` : "") : null,
      f.rationale ? h("details", { class: "enrich" }, h("summary", null, "Why (private, not posted)"),
        h("div", { class: "enrich-text" }, inline(f.rationale)),
        f.impact ? h("div", { class: "enrich-text" }, h("b", null, "Impact: "), inline(f.impact)) : null,
        f.evidence ? h("pre", { class: "thread-evidence" }, f.evidence) : null,
        f.sources.length ? h("div", { class: "src-list" }, f.sources.map(s => sourceLink(ctxByLabel[s]))) : null) : null,
      ratingRow(id, f),
      conversation(id, eventsFor(f.id)));
  });
  const threadKeys = new Set((r.threads || []).map(t => t.thread));
  const otherEvents = (r.events || []).filter(e => !e.finding_id && !threadKeys.has(String((e.data || {}).thread_key || (e.data || {}).thread || "")));
  const overall = h("textarea", { rows: 3 });
  overall.value = res.overall_comment || "";
  const note = h("span", { class: "save-note" });
  const postBtn = h("button", { class: "btn primary", onclick: async () => {
    const selections = res.findings.filter(f => picks.get(f.id).pick.checked).map(f => ({ id: f.id, comment: picks.get(f.id).text.value }));
    const preview = selections.map(s => { const f = res.findings.find(x => x.id === s.id); return `• ${f.file ? f.file + (f.line ? ":" + f.line : "") : "general"}: ${s.comment.slice(0, 140)}${s.comment.length > 140 ? "…" : ""}`; }).join("\n");
    if (!selections.length && !overall.value.trim()) return flash(note, "Select at least one comment.", false);
    if (!confirm(`Post to the pull request as you?\n\n${overall.value.trim() ? "Overall: " + overall.value.trim().slice(0, 200) + "\n" : ""}${preview}`)) return;
    postBtn.disabled = true;
    try { const out = await send("POST", `${HUB}/reviews/${id}/post`, { selections, overall: overall.value }); flash(note, `Posted ${out.posted} comment(s).`); }
    catch (err) { flash(note, err.message, false); }
    finally { postBtn.disabled = false; }
  } }, "Post selected comments");
  root.replaceChildren(head,
    h("div", { class: "review-summary" }, h("span", { class: "badge " + (res.risk === "high" ? "sev-blocker" : res.risk === "medium" ? "sev-major" : "okb") }, `${res.risk} risk`), " ", res.summary),
    reviewAskSection(id, res),
    threadsSection(id, r),
    r.error ? h("div", { class: "alert" }, r.error) : null,
    !res.verified ? h("div", { class: "alert info row" }, h("span", { class: "grow" }, "These findings haven't been checked against the full code (this review predates the check)."),
      h("button", { class: "btn small primary", onclick: async () => {
        try { await send("POST", `${HUB}/reviews/${id}/verify`); showReview(root, id); } catch (err) { alert(err.message); }
      } }, "Check findings against the code")) : null,
    h("div", { class: "panel-title" }, `${res.findings.length} finding${res.findings.length === 1 ? "" : "s"}`
      + (res.verified ? ` · checked against the code${(res.dropped || []).length ? `, ${res.dropped.length} dropped` : ""}` : "")),
    ...(findings.length ? findings : [h("p", { class: "muted" }, "No findings.")]),
    (res.dropped || []).length ? h("details", { class: "enrich dropped" },
      h("summary", null, `Dropped by the code check (${res.dropped.length}): the code contradicted ${res.dropped.length === 1 ? "it" : "them"}`),
      res.dropped.map(f => h("div", { class: "finding dropped-finding" },
        h("div", { class: "finding-head" }, h("span", { class: "badge " + SEV_CLASS[f.severity] }, f.severity), h("b", null, f.title || "(finding)"),
          f.file ? h("span", { class: "muted small" }, `${f.file}${f.line ? ":" + f.line : ""}`) : null),
        h("div", { class: "check-note refuted" }, h("b", null, "Why it was dropped: "), (f.verification || {}).reason || ""),
        h("details", { class: "enrich" }, h("summary", null, "What it claimed"), h("div", { class: "enrich-text" }, inline(f.comment))),
        h("button", { class: "btn small", onclick: async () => {
          try { await send("POST", `${HUB}/reviews/${id}/restore`, { finding_id: f.id }); showReview(root, id); } catch (err) { alert(err.message); }
        } }, "Restore it")))) : null,
    h("label", { class: "muted small" }, "Overall comment (optional, posted with the review):"), overall,
    h("div", { class: "row" }, postBtn, note),
    r.posted.length ? h("div", { class: "muted small" }, `Posted earlier: ${r.posted.map(p => `${p.comments.length} comment(s) on ${fmtDateTime(p.at)}`).join("; ")}`) : null,
    r.posted.length ? watchRow(id, r) : null,
    otherEvents.length ? h("div", null, h("div", { class: "panel-title" }, "Other activity on the PR"), conversation(id, otherEvents)) : null,
    h("details", { class: "enrich" }, h("summary", null, `Context used (${(r.context || []).length} sources, private)`),
      h("div", { class: "src-list" }, (r.context || []).map(c => sourceLink(c, true)))),
    (res.conventions || []).length ? h("details", { class: "enrich" }, h("summary", null, `Repository conventions used (${res.conventions.length})`),
      h("ul", null, res.conventions.map(c => h("li", null, h("code", { class: "code" }, c))))) : null,
    res.rules.length ? h("details", { class: "enrich" }, h("summary", null, `Rules applied (${res.rules.length})`),
      h("ol", null, res.rules.map(x => h("li", null, x.name)))) : h("p", { class: "muted small" }, "No rules applied to this repository."));
}

// Saved questions and answers, shown only when asked for: searchable, 25 at a time. params limits it to one context
// (a review, Focus, to-dos, a message); "Show all my questions" lifts that.
function historyList(params, onOpen) {
  const box = h("div", { class: "ask-history" });
  const q = h("input", { type: "search", placeholder: "Search your questions and answers…" });
  const list = h("ul", { class: "results" });
  const more = h("div");
  let scope = { ...params }, offset = 0, timer = null;
  const scopeLabel = a => a.review_id ? "about a PR review" : a.scope === "focus" ? "about Focus" : a.scope === "todos" ? "about to-dos"
    : (a.scope || "").startsWith("msg:") ? "about a message" : (a.scope || "").startsWith("task:") ? "about a Focus item" : "";
  const load = async append => {
    if (!append) { offset = 0; list.replaceChildren(h("li", { class: "loading" }, "Loading…")); }
    let r;
    try { r = await api(`${HUB}/ask`, { ...scope, q: q.value.trim(), limit: 25, offset }); }
    catch (err) { return list.replaceChildren(h("li", { class: "error" }, err.message)); }
    if (!append) list.replaceChildren();
    list.append(...r.asks.map(a => h("li", { class: "card", onclick: () => onOpen(a.id) },
      h("div", { class: "card-title" }, a.question),
      a.preview ? h("div", { class: "muted small" }, a.preview.replace(/\[S\d+\]/g, "").slice(0, 200) + (a.preview.length >= 240 ? "…" : "")) : null,
      h("div", { class: "meta" }, h("span", null, fmtDateTime(a.created)),
        a.parent_id ? h("span", { class: "badge" }, "follow-up") : null,
        scopeLabel(a) && !Object.keys(params).length ? h("span", { class: "badge meaning" }, scopeLabel(a)) : null,
        a.status !== "done" ? h("span", { class: "badge " + (a.status === "failed" ? "warn" : "meaning") }, a.status) : null,
        a.rating ? h("span", null, a.rating === "up" ? "👍" : "👎") : null))));
    offset += r.asks.length;
    if (!list.childElementCount) list.append(h("li", { class: "muted" }, q.value.trim() ? "Nothing matches." : "No saved questions yet."));
    more.replaceChildren(offset < r.total ? h("button", { class: "btn small", onclick: () => load(true) }, `Show more (${r.total - offset} left)`) : null);
  };
  q.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(() => load(false), 300); });
  const widen = Object.keys(params).length ? h("button", { class: "btn small", onclick: e => { scope = {}; e.target.remove(); load(false); } }, "Show all my questions") : null;
  box.append(h("div", { class: "row" }, q, widen), list, more);
  load(false);
  return box;
}

// Ask about this review: the Ask agent, with the PR (diffs, any file at its latest commit) and the findings as tools
let reviewAskPoll = null;

function reviewAskSection(reviewId, res) {
  return askPanel({ title: "Ask about this review", open: true, extra: { review_id: reviewId }, history: { review_id: reviewId },
    note: "reads the PR's code, the findings, your notes and other repositories",
    placeholder: "Ask about this PR or its findings, e.g. \"Where else is this used?\"",
    examples: [res.findings.length ? "Is finding F1 right? Check the code." : "What does this PR change, and what could break?",
      "What did we decide about this in meetings or chats, and does the PR match it?", "What should I ask the author before approving?"] });
}

// Ask boxes: Enter asks, Shift+Enter starts a new line (Ctrl+Enter still asks). Not while an input method is composing
// a word, and a held-down Enter asks once.
// on a phone or tablet (touch, no mouse) Enter starts a new line and the Ask button sends: no Shift key to reach for
const TOUCH_ONLY = matchMedia("(pointer: coarse) and (hover: none)");
const ASK_HINT = TOUCH_ONLY.matches ? "Enter for a new line · tap Ask to send" : "Enter to ask · Shift+Enter for a new line";
function askKeys(ta, form) {
  if (TOUCH_ONLY.matches) ta.setAttribute("enterkeyhint", "enter");
  ta.addEventListener("keydown", e => {
    if (TOUCH_ONLY.matches || e.key !== "Enter" || e.shiftKey || e.isComposing || e.keyCode === 229) return;
    e.preventDefault();
    if (!e.repeat) form.requestSubmit();
  });
}

// An Ask box for one context: a PR review, the Focus list or the to-dos. The conversation stays in the box.
function askPanel(o) {
  const convo = h("div");
  const input = parentId => {
    const ta = h("textarea", { rows: 2, placeholder: parentId ? "Ask a follow-up…" : o.placeholder });
    const msg = h("span", { class: "save-note" });
    const form = h("form", { class: "ask-form", onsubmit: async e => {
      e.preventDefault();
      if (!ta.value.trim()) return;
      try { const a = await send("POST", `${HUB}/ask`, { question: ta.value.trim(), parent_id: parentId || "", ...o.extra }); showThread(a.id); }
      catch (err) { flash(msg, err.message, false); }
    } }, ta, h("div", { class: "row" }, h("button", { class: "btn primary small", type: "submit" }, parentId ? "Ask follow-up" : "Ask"),
      h("span", { class: "muted small kbd-hint" }, ASK_HINT), msg));
    askKeys(ta, form);
    return { form, ta };
  };
  const showThread = async id => {
    clearTimeout(reviewAskPoll);
    let t;
    try { t = (await api(`${HUB}/ask/${id}`)).thread; } catch (err) { return convo.replaceChildren(h("div", { class: "error" }, err.message)); }
    const last = t[t.length - 1];
    convo.replaceChildren(...t.map(askTurn), last.status === "running" ? null : input(last.id).form,
      h("button", { class: "btn small", onclick: () => drawStart() }, "New question"));
    if (last.status === "running") reviewAskPoll = setTimeout(() => { if (document.body.contains(convo)) showThread(id); }, 2000);
  };
  const drawStart = () => {
    clearTimeout(reviewAskPoll);
    const first = input(null);
    const hist = h("div");
    convo.replaceChildren(first.form,
      h("div", { class: "examples" }, o.examples.map(q => h("button", { class: "chip", type: "button", onclick: () => { first.ta.value = q; first.form.requestSubmit(); } }, q)),
        h("button", { class: "btn small", type: "button", title: "Your saved questions and answers", onclick: e => {
          if (hist.childElementCount) { hist.replaceChildren(); e.target.textContent = "History"; return; }
          e.target.textContent = "Hide history";
          hist.replaceChildren(historyList(o.history, id => showThread(id)));
        } }, "History")),
      hist);
  };
  const auto = async () => {
    convo.replaceChildren(h("div", { class: "loading" }, "Loading…"));
    try {
      const r = await api(`${HUB}/ask`, { ...o.history, limit: 1 });
      if (r.asks.length) return showThread(r.asks[0].id);
      showThread((await send("POST", `${HUB}/ask`, { question: o.auto, ...o.extra })).id);
    } catch (err) { convo.replaceChildren(h("div", { class: "error" }, err.message)); }
  };
  const box = h("details", { class: "enrich ask-review", open: !!o.open,
    ontoggle: e => { if (e.target.open && !convo.childElementCount) drawStart(); } },
    h("summary", null, h("b", null, o.title), h("span", { class: "muted small" }, ` · ${o.note}; uses the Ask model`)), convo);
  if (o.open) (o.auto ? auto : drawStart)();
  return h("div", { class: "review-ask" }, box);
}

// Your comment threads on the PR (posted from here or by hand), with what each needs from you now
const VERDICT = { reply: ["needs your reply", "sev-blocker"], check: ["check their change", "sev-major"],
  waiting: ["waiting on them", "meaning"], resolved: ["resolved", "okb"], "": ["not judged yet", ""] };
const VERDICT_ORDER = { reply: 0, check: 1, "": 2, waiting: 3, resolved: 4 };

function threadsSection(reviewId, r) {
  const threads = [...(r.threads || [])].sort((a, b) => (VERDICT_ORDER[a.verdict] ?? 2) - (VERDICT_ORDER[b.verdict] ?? 2));
  if (!threads.length) return null;
  const open = threads.filter(t => t.verdict === "reply" || t.verdict === "check").length;
  const want = route().params.get("thread");
  const el = h("div", { class: "threads" },
    h("div", { class: "panel-title" }, `Your comment threads · ${open ? `${open} need${open === 1 ? "s" : ""} you` : "nothing needs you"}`),
    threads.map(t => {
      const [label, cls] = VERDICT[t.verdict] || VERDICT[""];
      const lastOther = [...t.comments].reverse().find(c => !c.mine);
      const ev = lastOther && (r.events || []).find(e => e.event_id === lastOther.event_id);
      const box = h("div", { class: "reply-box" });
      const where = t.path ? `${t.path}${t.line ? ":" + t.line : ""}` : "the PR as a whole";
      const draftBtn = ev ? h("button", { class: "btn small", onclick: async () => {
        draftBtn.disabled = true; draftBtn.textContent = "Drafting…";
        try { const d = await send("POST", `${HUB}/reviews/${reviewId}/draft-reply`, { event_id: ev.event_id }); showReplyEditor(box, reviewId, ev, d.reply, d.rationale); }
        catch (err) { box.replaceChildren(h("span", { class: "save-note bad" }, err.message)); }
        finally { draftBtn.disabled = false; draftBtn.textContent = "Draft reply"; }
      } }, "Draft reply") : null;
      return h("details", { class: "thread v-" + (t.verdict || "none"), "data-thread": t.thread, open: t.verdict === "reply" || t.verdict === "check" || t.thread === want },
        h("summary", null, h("span", { class: "badge " + cls }, label), " ", h("b", null, where),
          t.status && t.status !== "active" ? h("span", { class: "muted small" }, ` · marked ${t.status}`) : null,
          h("span", { class: "muted small" }, ` · ${t.comments.length} comment${t.comments.length === 1 ? "" : "s"}`)),
        t.reason ? h("div", { class: "thread-reason" }, inline(t.reason)) : null,
        t.evidence ? h("pre", { class: "thread-evidence" }, t.evidence) : null,
        h("div", { class: "convo" }, t.comments.map(c => h("div", { class: "msg" + (c.mine ? " mine" : "") },
          h("div", null, h("b", null, c.mine ? "You" : c.author), h("span", { class: "muted small" }, c.created ? ` · ${fmtDateTime(c.created)}` : "")),
          h("div", { class: "msg-body" }, inline(c.body))))),
        ev ? h("div", { class: "row" }, draftBtn, h("button", { class: "btn small", onclick: () => showReplyEditor(box, reviewId, ev, "", "") }, "Write reply"),
          r.pr && r.pr.url ? h("a", { class: "btn small", href: r.pr.url, target: "_blank", rel: "noopener noreferrer" }, "Open the PR ↗") : null) : null,
        box);
    }));
  if (want) setTimeout(() => el.querySelector(`[data-thread="${CSS.escape(want)}"]`)?.scrollIntoView({ block: "start" }), 50);
  return el;
}

function checkBadge(f) {
  const v = (f.verification || {}).verdict;
  if (!v || v === "not_checked") return null;
  const [label, cls] = { confirmed: ["checked ✓", "okb"], unsure: ["unverified", "meaning"], refuted: ["disputed", "warn"] }[v] || ["", ""];
  return label ? h("span", { class: "badge " + cls, title: (f.verification || {}).reason || "" }, label) : null;
}

function sourceLink(c, withQuery) {
  if (!c) return null;
  const label = `[${c.label}] ${c.kind}: ${c.title}${c.date ? " (" + c.date + ")" : ""}`;
  let el;
  if (c.note_id) el = h("a", { href: "#", onclick: e => { e.preventDefault(); showNote(c.note_id, c.section_id, ""); } }, label);
  else if (c.url) el = h("a", { href: c.url, target: "_blank", rel: "noopener noreferrer" }, label);
  else el = h("span", null, label);
  return h("div", null, el, withQuery && c.query ? h("span", { class: "muted small" }, ` · found by "${c.query}"`) : null);
}

function ratingRow(reviewId, f) {
  const note = h("input", { value: f.rating_note || "", placeholder: "Why? (optional, for improving reviews)", size: 40 });
  const msg = h("span", { class: "save-note" });
  const set = rating => async () => {
    try { Object.assign(f, await send("POST", `${HUB}/reviews/${reviewId}/rate`, { finding_id: f.id, rating, note: note.value })); up.classList.toggle("on", f.rating === "up"); down.classList.toggle("on", f.rating === "down"); flash(msg, "Saved"); }
    catch (err) { flash(msg, err.message, false); }
  };
  const up = h("button", { class: "btn small rate" + (f.rating === "up" ? " on" : ""), title: "Useful finding", onclick: set("up") }, "👍");
  const down = h("button", { class: "btn small rate" + (f.rating === "down" ? " on" : ""), title: "Not useful or wrong", onclick: set("down") }, "👎");
  return h("div", { class: "row rating" }, up, down, note, msg);
}

function conversation(reviewId, events) {
  if (!events.length) return null;
  return h("div", { class: "convo" }, events.map(e => {
    if (e.kind === "my_reply") return h("div", { class: "msg mine" }, h("b", null, "You: "), e.body);
    if (e.kind === "state" || e.kind === "thread_status") return h("div", { class: "msg status" }, e.body);
    const box = h("div", { class: "reply-box" });
    const draftBtn = h("button", { class: "btn small", onclick: async () => {
      draftBtn.disabled = true; draftBtn.textContent = "Drafting…";
      try {
        const d = await send("POST", `${HUB}/reviews/${reviewId}/draft-reply`, { event_id: e.event_id });
        showReplyEditor(box, reviewId, e, d.reply, d.rationale);
      } catch (err) { box.replaceChildren(h("span", { class: "save-note bad" }, err.message)); }
      finally { draftBtn.disabled = false; draftBtn.textContent = "Draft reply"; }
    } }, "Draft reply");
    return h("div", { class: "msg" + (e.seen ? "" : " unread") },
      h("div", null, h("b", null, `${e.author || "Someone"}`), h("span", { class: "muted small" }, ` · ${e.kind === "reply" ? "replied to your comment" : "commented"} · ${fmtDateTime(e.created)}`),
        e.url ? [" · ", h("a", { href: e.url, target: "_blank", rel: "noopener noreferrer" }, "open ↗")] : null),
      h("div", { class: "msg-body" }, inline(e.body)),
      h("div", { class: "row" }, draftBtn, h("button", { class: "btn small", onclick: () => showReplyEditor(box, reviewId, e, "", "") }, "Write reply")),
      box);
  }));
}

function showReplyEditor(box, reviewId, e, text, rationale) {
  const area = h("textarea", { rows: 4 });
  area.value = text;
  const msg = h("span", { class: "save-note" });
  box.replaceChildren(area,
    rationale ? h("details", { class: "enrich" }, h("summary", null, "Why (private)"), h("div", { class: "enrich-text" }, rationale)) : null,
    h("div", { class: "row" }, h("button", { class: "btn primary small", onclick: async () => {
      if (!area.value.trim()) return flash(msg, "Write a reply first", false);
      if (!confirm(`Post this reply to the PR as you?\n\n${area.value.trim().slice(0, 400)}`)) return;
      try { await send("POST", `${HUB}/reviews/${reviewId}/reply`, { event_id: e.event_id, text: area.value, drafted: text }); flash(msg, "Posted"); setTimeout(() => render(), 600); lastListKey = null; }
      catch (err) { flash(msg, err.message, false); }
    } }, "Post reply"), msg));
  area.focus();
}

function watchRow(reviewId, r) {
  const msg = h("span", { class: "save-note" });
  const toggle = h("input", { type: "checkbox", checked: r.watch, onchange: async ev => {
    try { await send("PATCH", `${HUB}/reviews/${reviewId}`, { watch: ev.target.checked }); flash(msg, ev.target.checked ? "Watching" : "Stopped watching"); }
    catch (err) { flash(msg, err.message, false); }
  } });
  return h("div", { class: "row" }, h("label", { class: "inline" }, toggle, " Watch this PR for replies"),
    h("span", { class: "muted small" }, r.last_checked ? `last checked ${ago(r.last_checked)}` : "not checked yet"),
    h("button", { class: "btn small", onclick: async () => {
      try { const out = await send("POST", `${HUB}/reviews/${reviewId}/check`); flash(msg, `${out.new} new`); if (out.new) { refresh(); } }
      catch (err) { flash(msg, err.message, false); }
    } }, "Check now"), msg);
}

async function updateReviewBadge() {
  const tab = document.querySelector('.drawer a[data-view="reviews"]');
  if (!tab) return;
  try {
    const u = await api(`${HUB}/reviews/unread`);
    tab.querySelector(".tab-badge")?.remove();
    if (u.count) tab.append(h("span", { class: "tab-badge", title: u.latest.map(x => `${x.author}: ${x.body}`).join("\n") }, String(u.count)));
    // the menu is usually closed: show a dot on its button too
    menuDot("reviews", u.count ? `${u.count} new PR review repl${u.count === 1 ? "y" : "ies"}` : "");
  } catch { /* hub not reachable: no badge */ }
}

// The menu button's dot: on while anything has news (review replies, new Focus items)
const menuNews = {};
function menuDot(source, text) {
  if (text) menuNews[source] = text; else delete menuNews[source];
  const btn = document.getElementById("menu-btn");
  btn.classList.toggle("has-badge", Object.keys(menuNews).length > 0);
  btn.title = Object.values(menuNews).join("; ");
}

// New Focus items since you last looked at Focus (the hub notes each item's first appearance every few minutes)
const focusSeenAt = () => Number(localStorage.getItem("focusSeenAt") || 0);
async function updateFocusBadge() {
  const tab = document.querySelector('.drawer a[data-view="focus"]');
  if (!tab) return;
  if (!focusSeenAt()) localStorage.setItem("focusSeenAt", String(Date.now() / 1000));  // first visit: nothing is new
  try {
    const r = await api(`${HUB}/priorities/new`, { since: focusSeenAt() });
    const n = r.items.length;
    tab.querySelector(".tab-badge")?.remove();
    if (n) tab.append(h("span", { class: "tab-badge", title: `${n} new since you last looked` }, String(n)));
    menuDot("focus", n ? `${n} new in Focus` : "");
  } catch { /* hub not reachable: no badge */ }
}
updateFocusBadge();
setInterval(updateFocusBadge, 120000);
updateReviewBadge();
setInterval(updateReviewBadge, 60000);

// ---------------------------------------------------------------- live updates
// The server says which part changed (Server-Sent Events, only this person's); the page shown asks for it again,
// quietly, in place. Never while you're typing, editing or have just touched the page: it waits until you've paused.

const LIVE_VIEWS = {  // what changed -> the pages that show it
  items: ["today", "focus", "metrics"], focus: ["focus"], notes: ["notes", "today", "focus", "todos"],
  reviews: ["reviews", "focus"], ask: ["ask"], today: ["today", "metrics"], documents: ["documents", "ask"], index: ["today", "todos", "browse", "people"],
};
// A desktop alert for new Focus items in the chosen bands, from any open page (Settings under Focus turns it on, per
// browser). The server says when ("focus"); one alert however many pages are open (tag).
const deskAlerts = {
  can: () => "Notification" in window && isSecureContext,
  on: () => deskAlerts.can() && Notification.permission === "granted" && localStorage.getItem("deskAlerts") === "on",
  since: Date.now() / 1000,
  async check() {
    if (!deskAlerts.on()) return;
    try {
      const r = await api(`${HUB}/priorities/new`, { since: deskAlerts.since });
      deskAlerts.since = r.now;
      const keys = new Set(r.items.filter(i => r.notify.includes(i.band)).map(i => i.key));
      if (!keys.size) return;
      const items = (await api(`${HUB}/priorities`)).items.filter(i => keys.has(i.key));
      if (!items.length) return;
      const line = i => `${i.band}` + (r.details && !sensitiveOf(i.note_id) ? ` · ${i.title.slice(0, 120)}` : "");
      const n = new Notification(items.length === 1 ? "New in Focus" : `${items.length} new in Focus`, { body: items.slice(0, 4).map(line).join("\n"), tag: "focus" });
      n.onclick = () => { window.focus(); go("focus", {}); n.close(); };
    } catch { /* the badge and the next event still show it */ }
  },
};
const LIVE_BADGES = { focus: () => { updateFocusBadge(); deskAlerts.check(); }, reviews: updateReviewBadge };
const LIVE_IDLE_MS = 15000;
let liveStale = false, liveTimer = null, lastTouch = 0;
["pointerdown", "keydown", "wheel", "touchstart"].forEach(t => addEventListener(t, () => { lastTouch = Date.now(); }, { passive: true, capture: true }));

function liveBusy() {
  const a = document.activeElement;
  if (a && (/INPUT|TEXTAREA|SELECT/.test(a.tagName) || a.isContentEditable)) return true;
  if (noteEditor?.active() && noteEditor.unsaved()) return true;  // a note not saved on the server yet
  if (String(getSelection() || "").trim()) return true;  // selecting text
  return Date.now() - lastTouch < LIVE_IDLE_MS;
}
function liveApply() {
  clearTimeout(liveTimer); liveTimer = null;
  if (!liveStale) return;
  if (document.hidden || liveBusy()) { liveTimer = setTimeout(liveApply, 3000); return; }
  liveStale = false;
  refresh();
}
// On the Notes page, a change made elsewhere redraws only the list beside the open note: the note being written stays
// as it is, and the list keeps its filter and scroll position. Not while the filter is being typed in.
let liveListTimer = null;
async function liveNoteList() {
  clearTimeout(liveListTimer);
  const v = notesView;
  if (!v || v.kind !== "notes" || !v.root.isConnected) return;
  if (v.side.contains(document.activeElement)) { liveListTimer = setTimeout(liveNoteList, 3000); return; }
  const kept = v.side.querySelector("input[type=search]")?.value || "", top = v.side.querySelector(".note-list")?.scrollTop || 0;
  await drawNoteList(v.side, route().params.get("id"));
  const filter = v.side.querySelector("input[type=search]");
  if (kept && filter) { filter.value = kept; filter.dispatchEvent(new Event("input")); }
  const list = v.side.querySelector(".note-list");
  if (list) list.scrollTop = top;
}
function liveEvent(e) {
  let ev;
  try { ev = JSON.parse(e.data); } catch { return; }
  if (!ev.topic || ev.origin === CLIENT_ID) return;
  LIVE_BADGES[ev.topic]?.();
  if (ev.topic === "notes") {
    delete listCache[`${HUB}/notes`];  // a note made or changed elsewhere (another device, or Claude): not the minute-old list
    if (route().view === "notes") return liveNoteList();
  }
  if (ev.topic === "index") loadSensitive().then(changed => {  // something was found sensitive, or cleared
    if (!changed) return;
    liveStale = true;
    clearTimeout(liveTimer); liveTimer = setTimeout(liveApply, 1500);
  });
  if (!(LIVE_VIEWS[ev.topic] || []).includes(route().view)) return;
  liveStale = true;
  clearTimeout(liveTimer); liveTimer = setTimeout(liveApply, 1500);  // a burst of changes: one refresh
}
// A new version of the page (a deploy changed its files): checked when the live connection opens (it drops and comes
// back when the server restarts), when the tab is shown again, on every move to another screen and every 10 minutes.
// A small note offers a reload on every screen; "Not now" hides it until the next screen. Nothing reloads by itself,
// so nothing being written is lost.
const pageVersion = {
  loaded: null, ready: null, hiddenOn: null,
  async check() {
    let v;
    try { v = (await api("/version")).ui; } catch { return; }
    if (!v) return;
    if (!this.loaded) { this.loaded = v; return; }  // the version this page loaded with
    if (v === this.loaded) return;
    if (v !== this.ready) { this.ready = v; this.hiddenOn = null; }
    if (this.hiddenOn === location.hash || document.querySelector(".update-note")) return;
    const note = h("div", { class: "update-note", role: "status" },
      h("span", null, "A new version of Priority Hub is ready."),
      h("button", { class: "btn small primary", type: "button", onclick: () => location.reload() }, "Reload"),
      h("button", { class: "btn small icon", type: "button", title: "Not now", "aria-label": "Not now", onclick: () => { this.hiddenOn = location.hash; note.remove(); } }, "✕"));
    document.body.append(note);
  },
};
if (window.EventSource) {
  const live = new EventSource(`${API}/events`);  // reconnects by itself
  live.onmessage = liveEvent;
  live.onopen = () => pageVersion.check();
} else pageVersion.check();
document.addEventListener("visibilitychange", () => {
  if (document.hidden) return;
  if (liveStale) liveApply();
  pageVersion.check();
});
addEventListener("hashchange", () => { liveStale = false; pageVersion.check(); });  // a new page loads fresh anyway
setInterval(() => { if (!document.hidden) pageVersion.check(); }, 10 * 60 * 1000);

// ---------------------------------------------------------------- Focus (priorities)

const KIND_LABEL = { todo: "to-do", ns_todo: "Note Station to-do", review_reply: "PR review", email: "email", chat: "Teams chat", next_step: "meeting next step", report: "automated report", ticket: "ADO ticket", my_pr: "your PR" };

const FOCUS_DEFAULTS = { bands: "P1,P2,P3", days: 14, kinds: "todo,next_step,message,review,ticket" };
const FOCUS_PAGE = 25;
let focusLimit = FOCUS_PAGE;

function focusFilters() {
  try {
    const saved = JSON.parse(localStorage.getItem("focusFilters") || "{}");
    // filters saved before tickets existed: show tickets too (once; after that, your choice stands)
    if (saved.kinds && !saved.kinds.includes("ticket") && !saved.ticketsAdded) { saved.kinds += ",ticket"; saved.ticketsAdded = true; localStorage.setItem("focusFilters", JSON.stringify(saved)); }
    return { ...FOCUS_DEFAULTS, ...saved };
  }
  catch { return { ...FOCUS_DEFAULTS }; }
}

function focusFilterBar(f, data) {
  const save = changes => { localStorage.setItem("focusFilters", JSON.stringify({ ...f, ...changes })); focusLimit = FOCUS_PAGE; refresh(); };
  const sel = (value, options, onchange) => h("select", { onchange: e => onchange(e.target.value) },
    options.map(([v, l]) => h("option", { value: v, selected: String(v) === String(value) }, l)));
  const kinds = new Set(f.kinds.split(",").filter(Boolean));
  const kindChip = (k, label) => h("button", { type: "button", class: "chip" + (kinds.has(k) ? " on" : ""), onclick: () => {
    kinds.has(k) ? kinds.delete(k) : kinds.add(k);
    save({ kinds: [...kinds].join(",") });
  } }, label);
  const hidden = data.total - data.matching;
  return h("div", { class: "focus-filters" },
    h("label", { class: "inline muted small" }, "Priority ", sel(f.bands, [["", "All"], ["P1", "P1 only"], ["P1,P2", "P1–P2"], ["P1,P2,P3", "P1–P3"]], v => save({ bands: v }))),
    h("label", { class: "inline muted small" }, "Going back ", sel(f.days, [[7, "7 days"], [14, "14 days"], [30, "30 days"], [90, "90 days"], [0, "any time"]], v => save({ days: Number(v) }))),
    h("span", { class: "chips" }, kindChip("todo", "To-dos"), kindChip("next_step", "Meeting next steps"), kindChip("message", "Chats and email"), kindChip("review", "PR reviews"), kindChip("ticket", "Tickets")),
    hidden > 0 ? h("span", { class: "muted small" }, `${hidden} hidden by filters · `, h("a", { href: "#", onclick: e => { e.preventDefault(); save({ bands: "", days: 0, kinds: FOCUS_DEFAULTS.kinds }); } }, "show all")) : null);
}

const FOCUS_TABS = [["open", "Open"], ["snoozed", "Snoozed"], ["done", "Done"], ["notes", "Notes"]];
const focusTabs = show => h("div", { class: "seg" }, FOCUS_TABS.map(([v, l]) =>
  h("button", { type: "button", class: v === show ? "on" : "", onclick: () => go("focus", v === "open" ? {} : { show: v }) }, l)));

async function viewFocus(params) {
  const show = params.get("show") || "open";
  const root = h("div", { class: "list-inner focus" });
  mount(root);
  if (show === "notes") return focusNotesView(root, params);
  loading(root);
  const f = focusFilters();
  let data;
  const query = show === "open" ? { show, bands: f.bands, days: f.days || "", kinds: f.kinds, limit: focusLimit } : { show };
  try { data = await api(`${HUB}/priorities`, query); } catch (err) { return failed(root, err); }
  const items = data.items;
  const tabs = focusTabs(show);
  if (show === "open") {
    const seenAt = focusSeenAt();
    items.forEach(i => { i.isNew = !!(seenAt && i.first_seen && i.first_seen > seenAt); });
    localStorage.setItem("focusSeenAt", String(data.generated || Date.now() / 1000));
    setTimeout(updateFocusBadge, 500);
  }
  const parts = [h("div", { class: "row" }, h("h2", { class: "page-h grow" }, "Focus"), tabs,
    h("button", { class: "btn small", onclick: () => { lastListKey = null; render(); } }, "Refresh")),
    show === "open" ? focusFilterBar(f, data) : null,
    show === "open" ? askPanel({ title: "Ask about your Focus list", extra: { scope: "focus" }, history: { scope: "focus" },
      note: "knows the ranked list and can read each item, its notes and chats",
      placeholder: "e.g. \"What should I do first today, and what can wait until next week?\"",
      examples: ["What should I do first today, and why?", "Which items can wait or be delegated?", "Group these by project or person."] }) : null];
  if (show === "open" && items.length) {
    const top = items[0];
    parts.push(h("div", { class: "next-up clickable", title: "Open where it came from", onclick: () => openFocusItem(top) }, h("div", { class: "muted small" }, "Next up"),
      h("div", { class: "next-title" }, veil(top.title, itemDocs(top), true)), h("div", { class: "muted small" }, `${KIND_LABEL[top.kind] || top.kind} · `, veil(top.detail, itemDocs(top), true, true))));
  }
  if (!items.length) parts.push(h("div", { class: "empty" }, show === "open" ? (data.total ? "Nothing matches these filters." : "Nothing waiting on you. 🎉") : `Nothing ${show}.`));
  if (show === "done") {
    parts.push(h("ul", { class: "results" }, items.map(i => h("li", { class: "card" },
      h("div", { class: "card-title" }, veil(i.title || i.key, itemDocs(i), true)),
      i.notes ? veil(notesLine(i), itemDocs(i)) : null,
      h("div", { class: "row" }, i.closed_as === "duplicate" ? h("span", { class: "badge", title: "Closed as a duplicate: nothing was done for this one" }, "duplicate") : null,
        h("span", { class: "muted small" }, (i.closed_as === "duplicate" ? "closed " : "done ") + (i.done_at ? ago(i.done_at) : "")),
        h("button", { class: "btn small", onclick: () => setPrio(i, { done: false }) }, "Reopen"),
        notesToggle(i))))));
  } else {
    const list = h("div", { class: "prio-list" });
    let current = null;
    items.forEach((it, idx) => {
      if (show === "open" && it.band !== current && !it.pinned) {
        current = it.band;
        const n = items.filter(x => x.band === it.band && !x.pinned).length;
        list.append(h("div", { class: "band-h band-" + it.band },
          h("span", { class: "band-pill" }, it.band),
          { P1: "Do now", P2: "Next", P3: "Soon", P4: "When there's time" }[it.band],
          h("span", { class: "band-count" }, `${n}${data.matching > items.length && it.band === items[items.length - 1].band ? "+" : ""}`)));
      }
      list.append(prioRow(it, idx, items, show));
    });
    parts.push(list);
    if (show === "open" && data.matching > items.length) {
      parts.push(h("div", { class: "row" }, h("button", { class: "btn", onclick: () => { focusLimit += FOCUS_PAGE; refresh(); } },
        `Show ${Math.min(FOCUS_PAGE, data.matching - items.length)} more`), h("span", { class: "muted small" }, `${items.length} of ${data.matching}`)));
    }
  }
  parts.push(focusSettings(data.settings, data.ai));
  root.replaceChildren(...parts);
}

// Open a Focus item where it came from: a chat or email preview, the note or transcript section, the review, or its link
// The search documents a Focus item comes from (its note, chat or email), for blurring sensitive ones
const itemDocs = it => [it.note_id, it.extra && it.extra.item_id, ((it.key || "").match(/^(?:item|ticket|nstodo):(.+)$/) || [])[1]].filter(Boolean);

function openFocusItem(it) {
  document.querySelectorAll(".prio.selected").forEach(x => x.classList.remove("selected"));
  document.querySelector(`.prio[data-key="${CSS.escape(it.key)}"]`)?.classList.add("selected");
  if ((it.kind === "chat" || it.kind === "email" || it.kind === "report") && it.extra && it.extra.item_id) return showFocusContext(it);
  if (it.note_id) return showNote(it.note_id, it.section_id || null, "");
  if (it.kind === "review_reply") return go("reviews", { id: it.extra.review_id, thread: it.extra.thread || "" });
  if (it.url) window.open(it.url, "_blank", "noopener");
}

function prioRow(it, idx, items, show) {
  const open = () => openFocusItem(it);
  const bandSel = h("select", { class: "band-sel", title: "Set priority", onchange: e => setPrio(it, { band: e.target.value || null }) },
    [["", it.manual ? "auto" : `${it.band} (auto)`], ["P1", "P1"], ["P2", "P2"], ["P3", "P3"], ["P4", "P4"]].map(([v, l]) =>
      h("option", { value: v, selected: v !== "" && it.manual && it.band === v }, l)));
  const snooze = h("select", { title: "Snooze", onchange: e => {
    const v = e.target.value; if (!v) return;
    const until = v === "pick" ? prompt("Snooze until (YYYY-MM-DD)") : null;
    const d = new Date();
    if (v === "tomorrow") { d.setDate(d.getDate() + 1); d.setHours(8, 0, 0, 0); }
    else if (v === "week") { d.setDate(d.getDate() + ((8 - d.getDay()) % 7 || 7)); d.setHours(8, 0, 0, 0); }
    else if (until) { const [y, m, dd] = until.split("-").map(Number); d.setFullYear(y, m - 1, dd); d.setHours(8, 0, 0, 0); }
    else return;
    setPrio(it, { snoozed_until: d.getTime() / 1000 });
  } }, h("option", { value: "" }, "Snooze…"), h("option", { value: "tomorrow" }, "Until tomorrow"), h("option", { value: "week" }, "Until next week"), h("option", { value: "pick" }, "Pick a date…"));
  const tagged = it.extra && it.extra.tagged_by;
  const row = h("div", { class: "prio prio-" + (it.band || "P4") + (it.pinned ? " pinned" : "") + (tagged ? " tagged" : ""), draggable: show === "open" ? "true" : "false", "data-key": it.key },
    h("span", { class: "grip", title: "Drag to reorder" }, "⋮⋮"),
    h("div", { class: "prio-main", onclick: open },
      h("div", { class: "prio-title" }, it.pinned ? "📌 " : "", it.isNew ? h("span", { class: "badge new-item", title: "New since you last looked" }, "New") : null, it.isNew ? " " : "", tagged ? h("span", { class: "badge tag-you", title: `${it.extra.tagged_by} tagged you` }, "@ you") : null, tagged ? " " : "", veil(inline(it.title), itemDocs(it), true)),
      h("div", { class: "meta" }, h("span", { class: "badge" }, KIND_LABEL[it.kind] || it.kind), veil(h("span", null, it.detail), itemDocs(it), true, true),
        it.due ? h("span", { class: "badge " + (it.due <= isoDay(new Date()) ? "sev-blocker" : "sev-major") }, `due ${fmtDate(it.due, false)}`) : h("span", null, fmtDate(it.date, false)),
        it.manual ? h("span", { class: "muted small" }, "set by you") : null),
      it.reasons.length ? veil(h("div", { class: "reasons" }, it.reasons.map(r => h("span", { class: "chip static" }, r))), itemDocs(it), false, true) : null,
      it.notes ? veil(notesLine(it), itemDocs(it)) : null),
    h("div", { class: "prio-actions" },
      show === "open" ? [
        h("button", { class: "btn small", title: "Move up", disabled: idx === 0, onclick: () => move(it, items, idx - 1) }, "↑"),
        h("button", { class: "btn small", title: "Move down", disabled: idx === items.length - 1, onclick: () => move(it, items, idx + 1) }, "↓"),
        bandSel,
        h("button", { class: "btn small", title: it.pinned ? "Unpin" : "Pin to the top", onclick: () => setPrio(it, { pinned: !it.pinned }) }, it.pinned ? "Unpin" : "Pin"),
        snooze,
        notesToggle(it),
        suggestBtn(it),
        askBtn(it),
        dupBtn(it),
        h("button", { class: "btn small primary", title: "Done: remove from Focus", onclick: () => setPrio(it, { done: true }) }, "Done")]
        : [notesToggle(it), suggestBtn(it), askBtn(it), h("button", { class: "btn small", onclick: () => setPrio(it, { snoozed_until: null }) }, "Wake up")]));
  row.addEventListener("dragstart", e => { e.dataTransfer.setData("text/plain", it.key); row.classList.add("dragging"); });
  row.addEventListener("dragend", () => row.classList.remove("dragging"));
  row.addEventListener("dragover", e => { e.preventDefault(); row.classList.add("drop-target"); });
  row.addEventListener("dragleave", () => row.classList.remove("drop-target"));
  row.addEventListener("drop", e => {
    e.preventDefault(); row.classList.remove("drop-target");
    const key = e.dataTransfer.getData("text/plain");
    const from = items.findIndex(x => x.key === key);
    if (from >= 0 && from !== idx) move(items[from], items, idx);
  });
  return row;
}

// Close a Focus item as a duplicate of another: it leaves Focus like Done, but the Done tab and the day's log show that
// nothing was done for it.
const dupBtn = it => h("button", { class: "btn small", title: "Duplicate: remove from Focus without marking it done",
  onclick: e => { e.stopPropagation(); setPrio(it, { duplicate: true }); } }, "Duplicate");

// Suggest how to get a Focus item done: Ask researches the item (its note, related chats, work items, code) and proposes
// the next step and a plan. Opens the item's last suggestion if there is one; "New question" asks again.
const SUGGEST_Q = "How do I get this done? Suggest the next step and a short plan.";
const suggestBtn = it => h("button", { class: "btn small", title: "Suggest how to get this done (Ask researches it)",
  onclick: e => { e.stopPropagation(); showSuggest(it); } }, "💡 Suggest");
// Ask your own question with the item as its context (the note or meeting it came from, its action notes)
const askBtn = it => h("button", { class: "btn small", title: "Ask your own question about this item; Ask starts from the item and where it came from",
  onclick: e => { e.stopPropagation(); showSuggest(it, true); } }, "Ask");

function showSuggest(it, own = false) {
  document.querySelectorAll(".prio.selected").forEach(x => x.classList.remove("selected"));
  document.querySelector(`.prio[data-key="${CSS.escape(it.key)}"]`)?.classList.add("selected");
  openPeek();
  notePane.hidden = false;
  layout.classList.add("reading");
  const scope = `task:${it.key}`;
  notePane.replaceChildren(
    h("div", { class: "note-tools" },
      h("button", { class: "btn small", type: "button", onclick: closeNote, title: "Close (Esc)" }, "✕ Close"),
      h("button", { class: "btn small", onclick: () => openFocusItem(it) }, "Open the item"),
      dupBtn(it),
      h("button", { class: "btn small", onclick: () => setPrio(it, { done: true }) }, "Done")),
    h("header", { class: "note-head" }, h("h1", null, veil(inline(it.title), itemDocs(it), true)),
      h("div", { class: "note-meta" }, h("span", { class: "badge" }, KIND_LABEL[it.kind] || it.kind), veil(h("span", null, it.detail), itemDocs(it), true, true),
        it.due ? h("span", null, `due ${fmtDate(it.due, false)}`) : null, h("span", { class: "badge" }, it.band)),
      it.reasons && it.reasons.length ? veil(h("div", { class: "reasons" }, h("span", { class: "muted small" }, "In Focus because: "), it.reasons.map(r => h("span", { class: "chip static" }, r))), itemDocs(it), false, true) : null),
    askPanel({ title: own ? "Ask about this item" : "Suggestion", open: true, auto: own ? null : SUGGEST_Q, extra: { scope }, history: { scope },
      note: "starts from the item and where it came from, and searches your notes, chats, work items and code",
      placeholder: own ? "e.g. \"What did we already decide about this?\"" : "e.g. \"Who should I involve?\"",
      examples: own ? ["What was said about this, and by whom?", "What's already been done about this?", SUGGEST_Q]
        : [SUGGEST_Q, "Draft a short reply or update I could send.", "Break this into steps I can do today."] }));
  notePane.scrollTop = 0;
  if (own) notePane.querySelector(".ask-form textarea")?.focus();
}

// A chat or email from Focus: show the conversation, why it's here and what's asked, before opening it in Teams/Outlook
async function showFocusContext(it) {
  openPeek();
  notePane.hidden = false;
  layout.classList.add("reading");
  loading(notePane);
  let c;
  try { c = await api(`${HUB}/priorities/context`, { key: it.key }); }
  catch (err) { return notePane.replaceChildren(closeBar(), h("div", { class: "error" }, err.message)); }
  const app = c.kind === "chat" ? "Teams" : "Outlook";
  const summary = h("div", { class: "fx-summary" });
  const drawSummary = r => summary.replaceChildren(
    h("div", { class: "muted small" }, "Summary"), h("div", null, r.summary || "Nothing specific asked."),
    r.ask ? h("div", { class: "fx-ask" }, "Asked of you: ", r.ask, r.due ? ` (by ${fmtDate(r.due, false)})` : "") : null);
  if (c.summary) drawSummary(c.summary);
  else {
    summary.replaceChildren(h("span", { class: "muted" }, "Summarizing…"));
    send("POST", `${HUB}/priorities/summary`, { key: it.key }).then(drawSummary)
      .catch(err => summary.replaceChildren(h("span", { class: "muted small" }, `No summary: ${err.message}`)));
  }
  let body;
  const rep = c.report;
  const report = !rep ? null : rep.pending ? h("div", { class: "muted small" }, "This report hasn't been read yet: its numbers appear within a few minutes.")
    : rep.title_only ? h("div", { class: "alert" }, "Only this report's title reached Priority Hub, not its contents (the card with the numbers). Update the Teams agent with the latest instructions (TEAMS_AGENT.md: messages from apps) so the next reports are captured in full.")
    : reportTable(rep);
  if (c.kind === "chat") {
    const waiting = c.lines.filter(l => l.waiting).length;
    body = [h("div", { class: "panel-title" }, waiting ? `Conversation · ${waiting} message${waiting === 1 ? "" : "s"} since your last reply (marked)` : "Conversation"),
      c.earlier ? h("div", { class: "muted small" }, `${c.earlier} earlier message${c.earlier === 1 ? "" : "s"} that day not shown`) : null,
      h("div", { class: "fx-chat" }, c.lines.map(l => h("div", { class: "fx-msg" + (l.mine ? " mine" : "") + (l.waiting && !rep ? " waiting" : "") + (l.tagged ? " tagged" : "") + (rep && l.time === c.report_time ? " report" : "") },
        h("div", { class: "fx-who" }, `${clock(l.time)} · ${l.mine ? "You" : l.who}`, l.tagged ? h("span", { class: "badge tag-you" }, "@ you") : null),
        h("div", { class: "fx-text" }, inline(l.text)))))];
  } else {
    body = [h("div", { class: "panel-title" }, "Message"), c.headers ? h("div", { class: "muted small fx-email" }, inline(c.headers)) : null,
      h("div", { class: "fx-email" }, inline(c.text))];
  }
  notePane.replaceChildren(
    h("div", { class: "note-tools" },
      h("button", { class: "btn small", type: "button", onclick: closeNote, title: "Close (Esc)" }, "✕ Close"),
      c.url ? h("a", { class: "btn small primary", href: c.url, target: "_blank", rel: "noopener noreferrer" }, `Open in ${app} ↗`) : null,
      dupBtn(it),
      h("button", { class: "btn small", onclick: () => setPrio(it, { done: true }) }, "Done")),
    h("header", { class: "note-head" }, h("h1", null, veil(c.title || "(untitled)", itemDocs(it), true)),
      h("div", { class: "note-meta" }, veil(h("span", null, it.detail), itemDocs(it), true, true), h("span", null, c.container || ""),
        h("span", null, fmtDateTime(c.occurred)), h("span", { class: "badge" }, it.band)),
      it.reasons && it.reasons.length ? veil(h("div", { class: "reasons" }, h("span", { class: "muted small" }, "In Focus because: "), it.reasons.map(r => h("span", { class: "chip static" }, r))), itemDocs(it), false, true) : null,
      it.extra && it.extra.item_id ? sensBar(it.extra.item_id, () => showFocusContext(it)) : null),
    veil([summary, report, ...body], itemDocs(it)),
    h("div", { class: "fx-notes" }, h("div", { class: "panel-title" }, "What I did"), notesPanel(it, { inPreview: true })),
    askPanel({ title: `Ask about this ${rep ? "report" : c.kind === "chat" ? "conversation" : "email"}`, extra: { scope: `msg:${it.key}` }, history: { scope: `msg:${it.key}` },
      note: "knows this conversation and can look up the background in your notes, meetings and other chats",
      placeholder: "e.g. \"What do they need from me, and by when?\"",
      examples: ["What do they need from me, and by when?", "What's the background? Check my notes and other chats.", "Draft a short reply."] }));
  notePane.scrollTop = 0;
  if (c.kind === "chat" && !rep) (notePane.querySelector(".fx-msg.tagged") || notePane.querySelector(".fx-msg.waiting"))?.scrollIntoView({ block: "center" });
}

// An automated report's numbers: each with the prior day's and the week-earlier report, changes over the thresholds marked
function reportTable(r) {
  const n = v => v === null || v === undefined ? "–" : Math.abs(v) >= 1000 ? Math.round(v).toLocaleString() : String(+Number(v).toPrecision(4));
  const chg = (v, big) => v === null || v === undefined ? h("td", { class: "num muted" }, "–")
    : h("td", { class: "num" + (big ? " chg-big" : "") }, `${v > 0 ? "+" : ""}${v.toFixed(Math.abs(v) < 10 ? 1 : 0)}%`);
  const status = { ok: ["All clear", "ok"], warning: ["Warnings", "warn"], alert: ["Problem flagged", "sev-blocker"] }[r.status] || [r.status, ""];
  return h("div", { class: "fx-report" },
    h("div", { class: "panel-title" }, "Report ", h("span", { class: "badge " + status[1] }, status[0])),
    r.flags && r.flags.length ? h("ul", { class: "fx-flags" }, r.flags.map(f => h("li", null, f))) : null,
    r.metrics.length ? h("table", { class: "grid" },
      h("thead", null, h("tr", null, h("th", null, "Measure"), h("th", { class: "num" }, "Now"),
        h("th", { class: "num" }, r.compared_day ? `Prior day (${fmtDate(r.compared_day, false)})` : "Prior day"), h("th", { class: "num" }, "Change"),
        h("th", { class: "num" }, r.compared_week ? `Week earlier (${fmtDate(r.compared_week, false)})` : "Week earlier"), h("th", { class: "num" }, "Change"))),
      h("tbody", null, r.metrics.map(m => h("tr", { class: m.day_big || m.week_big ? "chg-row" : "" },
        h("td", null, m.name), h("td", { class: "num" }, `${n(m.value)}${m.unit === "%" ? "%" : ""}`),
        h("td", { class: "num" }, n(m.day_prev) + (m.unit === "%" && m.day_prev !== null ? "%" : "")), chg(m.day_pct, m.day_big),
        h("td", { class: "num" }, n(m.week_prev) + (m.unit === "%" && m.week_prev !== null ? "%" : "")), chg(m.week_pct, m.week_big)))))
      : h("div", { class: "muted small" }, "No numbers in this report."),
    h("div", { class: "muted small" }, `Called out when a number changes ${r.day_threshold}% or more from the prior day's report, or ${r.week_threshold}% from the report a week earlier (change these under "How priority is decided").`
      + (!r.compared_day && !r.compared_week ? " No earlier report with numbers to compare with yet." : "")));
}

// ---------------------------------------------------------------- Today: the day as a timeline, notes around it

const isoDayOf = d => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
const DAY_ICON = { email: "✉", chat: "💬", pull_request: "⎇", work_item: "☰", document: "📄", done: "✓", action: "📝", note: "🗒" };
const DAY_KIND = { email: "Email", chat: "Chat", pull_request: "Pull request", work_item: "Work item", document: "Document",
  done: "Done in Focus", action: "Action note" };

async function viewToday(params) {
  const today = isoDayOf(new Date());
  const day = /^\d{4}-\d\d-\d\d$/.test(params.get("d") || "") ? params.get("d") : today;
  const root = h("div", { class: "list-inner today" });
  mount(root);
  loading(root);
  let r;
  try { r = await api(`${HUB}/day/${day}`); } catch (err) { return failed(root, err); }
  const shift = n => { const d = new Date(day + "T12:00:00"); d.setDate(d.getDate() + n); return isoDayOf(d); };
  const nav = h("div", { class: "row day-nav" },
    h("button", { class: "btn small", type: "button", title: "Previous day", onclick: () => go("today", { d: shift(-1) }) }, "‹"),
    h("h2", { class: "page-h grow" }, day === today ? "Today" : r.weekday, h("span", { class: "muted day-date" }, " ", fmtDate(day, true))),
    day !== today ? h("button", { class: "btn small", type: "button", onclick: () => go("today", {}) }, "Today") : null,
    h("button", { class: "btn small", type: "button", title: "Next day", onclick: () => go("today", { d: shift(1) }) }, "›"));
  const c = r.counts;
  const summary = h("div", { class: "muted small" }, [c.events && `${c.events} meeting${c.events === 1 ? "" : "s"}`,
    c.recordings && `${c.recordings} recorded`, c.chats && `${c.chats} chat${c.chats === 1 ? "" : "s"}`,
    c.emails && `${c.emails} email${c.emails === 1 ? "" : "s"}`].filter(Boolean).join(" · ") || "Nothing on the calendar or in the inbox for this day.",
    r.daily_note ? [" · ", h("a", { href: `#/notes?id=${encodeURIComponent(r.daily_note.id)}` }, "Open the whole daily note")] : null);
  const dayNotes = h("section", { class: "day-card day-notes" }, h("div", { class: "day-card-head" }, h("b", null, "Day notes")),
    sectionBox(day, "Day notes", "Day notes", r.day_notes, "Plans, thoughts, anything for the day…"));
  // the timeline, with a "now" line on today
  const list = h("div", { class: "day-timeline" });
  const nowHM = new Date().toTimeString().slice(0, 5);
  let nowShown = day !== today;
  for (const e of r.timeline) {
    if (!nowShown && e.time && e.time > nowHM) { list.append(h("div", { class: "day-now" }, h("span", null, `Now · ${clock(nowHM)}`))); nowShown = true; }
    list.append(e.type === "event" || e.type === "recording" || e.type === "section" ? dayEvent(day, e, day === today, false, r.targets) : dayRow(e, day, r.targets));
  }
  if (!nowShown) list.append(h("div", { class: "day-now" }, h("span", null, `Now · ${clock(nowHM)}`)));
  const add = h("button", { class: "btn small", type: "button", onclick: () => {
    const when = prompt("Time (HH:MM)", nowHM);
    if (!when || !/^\d{1,2}:\d\d$/.test(when.trim())) return;
    const title = prompt("What is it? (e.g. Call with Sam)", "");
    if (title === null) return;
    const hm = when.trim().padStart(5, "0");
    const heading = `${hm} · ${title.trim() || "Note"}`;
    const e = { type: "section", key: `section:${heading}`, heading, notes: "", time: hm, title: title.trim() || "Note" };
    const card = dayEvent(day, e, false, true, r.targets);
    const after = [...list.children].find(x => (x.dataset.time || "") > hm);
    list.insertBefore(card, after || null);
    card.querySelector("textarea")?.focus();
  } }, "+ Note at a time");
  const written = r.written.length ? h("section", { class: "day-card" }, h("div", { class: "day-card-head" }, h("b", null, "Notes written this day")),
    h("ul", { class: "day-written" }, r.written.map(n => h("li", null, h("a", { href: "#", onclick: ev => { ev.preventDefault(); showNote(n.note_id, null, ""); } },
      n.daily ? "🗒 " : "", veil(n.title, n.note_id, true)), n.detail ? h("span", { class: "muted small" }, ` · ${n.detail}`) : null)))) : null;
  root.replaceChildren(nav, summary, chatDigestCard(day, day === today, c.chats), dayNotes, h("div", { class: "row" }, add), list, written);
  if (day === today) list.querySelector(".day-now")?.scrollIntoView({ block: "center" });
}

// Chat summary: the day's chats summarized so far; each later click updates it with what changed since (decisions
// reversed or replaced, new topics, things resolved). Earlier summaries of the day stay viewable.
let digestPoll = null;
const DIGEST_CHANGE = { new: ["New", "meaning"], update: ["Update", "sev-major"], reversed: ["Changed course", "sev-blocker"], resolved: ["Resolved", "ok"] };
const DIGEST_STATUS = { new: "new", updated: "updated", resolved: "resolved", unchanged: "" };
const hmLabel = t => t === "24:00" ? "end of day" : clock(t);

function chatDigestCard(day, isToday, nChats) {
  const body = h("div", { class: "digest-body" });
  const card = h("section", { class: "day-card digest" }, body);
  let list = [], showing = null;
  const openChat = (d, label) => {
    const c = (d.chats || {})[label]; if (!c) return;
    showFocusContext({ key: `item:${c.item_id}`, kind: "chat", title: c.title, detail: "", reasons: [], band: "", extra: { item_id: c.item_id } });
  };
  const startIt = async fresh => {
    try { await send("POST", `${HUB}/day/${day}/digest`, { fresh: !!fresh }); load(); }
    catch (err) { body.append(h("div", { class: "error" }, err.message)); }
  };
  const topicDocs = (d, t) => t.chats.map(l => (d.chats[l] || {}).item_id).filter(Boolean);
  const topicEl = (d, t) => veil(h("details", { class: "digest-topic" + (t.status === "resolved" ? " resolved" : ""), open: t.status !== "unchanged" && t.status !== "resolved" },
    h("summary", null, h("b", null, t.title), DIGEST_STATUS[t.status] ? h("span", { class: "badge " + (t.status === "resolved" ? "ok" : "meaning") }, DIGEST_STATUS[t.status]) : null,
      t.for_me.length ? h("span", { class: "badge tag-you" }, "for you") : null),
    t.summary ? h("p", null, inline(t.summary)) : null,
    t.decisions.length ? h("div", null, h("div", { class: "muted small" }, "Decisions"), h("ul", { class: "digest-decisions" }, t.decisions.map(x =>
      h("li", { class: x.state === "current" ? "" : "superseded" },
        x.time ? h("span", { class: "muted small" }, `${clock(x.time)} `) : null,
        h("span", { class: "digest-dtext" }, inline(x.text)),
        x.state !== "current" ? h("span", { class: "muted small" }, x.state === "replaced" && x.replaced_by ? ` → replaced by: ${x.replaced_by}` : " → dropped") : null,
        x.why ? h("span", { class: "muted small" }, ` (${x.why})`) : null)))) : null,
    t.for_me.length ? h("div", null, h("div", { class: "muted small" }, "Asked of you"), h("ul", { class: "digest-forme" }, t.for_me.map(x => h("li", null, inline(x))))) : null,
    t.open.length ? h("div", null, h("div", { class: "muted small" }, "Open"), h("ul", null, t.open.map(x => h("li", null, inline(x))))) : null,
    t.chats.length ? h("div", { class: "row digest-chats" }, h("span", { class: "muted small" }, "From:"),
      t.chats.map(l => h("button", { class: "chip", type: "button", title: "Open this chat", onclick: () => openChat(d, l) }, (d.chats[l] || {}).title || l))) : null),
    topicDocs(d, t));
  const draw = () => {
    const latest = list[0];
    const d = showing ? list.find(x => x.id === showing) || latest : latest;
    const done = list.filter(x => x.status === "done");
    const running = latest && latest.status === "running";
    const prevDone = done[0];
    const btn = running ? h("button", { class: "btn small", disabled: true }, "Summarizing…")
      : h("button", { class: "btn small primary", type: "button", title: prevDone ? `Read what arrived since ${hmLabel(prevDone.upto)} and update the summary` : "Summarize the day's chats so far",
        onclick: () => { showing = null; startIt(false); } }, prevDone ? `Update: what's new since ${hmLabel(prevDone.upto)}` : (isToday ? "Summarize chats so far" : "Summarize the day's chats"));
    const picker = done.length > 1 ? h("select", { title: "Earlier summaries of this day", onchange: e => { showing = e.target.value; draw(); } },
      done.map(x => h("option", { value: x.id, selected: d && x.id === d.id }, `As of ${hmLabel(x.upto)}`))) : null;
    const head = h("div", { class: "day-card-head" }, h("b", { class: "grow" }, "💬 Chat summary"), picker, btn,
      prevDone && !running ? h("button", { class: "btn small", type: "button", title: "Summarize the whole day again from scratch", onclick: () => { showing = null; startIt(true); } }, "Start over") : null);
    const parts = [head];
    if (!d) parts.push(h("div", { class: "muted small" }, nChats ? `${nChats} chat${nChats === 1 ? "" : "s"} so far. Summarize them to see the topics, decisions and what's asked of you; click again later to see what changed.` : "No chats yet."));
    else if (d.status === "running") parts.push(h("div", { class: "muted small loading" }, d.since ? `Reading what arrived since ${hmLabel(d.since)}…` : "Reading the day's chats…"));
    else if (d.status === "failed") parts.push(h("div", { class: "alert" }, `Couldn't summarize: ${d.error}`));
    else {
      const r = d.result || {};
      const anySens = (r.topics || []).flatMap(t => topicDocs(d, t));  // a headline or change may be about one of them
      parts.push(h("div", { class: "muted small" }, `As of ${hmLabel(d.upto)}`, d.since ? ` · ${d.new_messages} new message${d.new_messages === 1 ? "" : "s"} since ${hmLabel(d.since)}` : ` · ${d.new_messages} messages`,
        d.id !== (prevDone || {}).id ? " · an earlier summary" : ""));
      if (r.headline) parts.push(veil(h("div", { class: "digest-headline" }, inline(r.headline)), anySens));
      if (d.since) parts.push(r.changes.length ? h("div", { class: "digest-changes" }, h("div", { class: "panel-title" }, `What changed since ${hmLabel(d.since)}`),
        h("ul", null, r.changes.map(c => { const [l, cls] = DIGEST_CHANGE[c.type] || DIGEST_CHANGE.update;
          const t = (r.topics || []).find(x => x.title === c.topic);
          return h("li", null, h("span", { class: "badge " + cls }, l), " ", veil([c.topic ? h("b", null, c.topic + ": ") : null, inline(c.text)], t ? topicDocs(d, t) : anySens, true)); })))
        : h("div", { class: "muted small" }, d.new_messages ? "Nothing of substance changed." : `No new messages since ${hmLabel(d.since)}.`));
      const topics = r.topics || [];
      if (topics.length) parts.push(h("div", { class: "digest-topics" }, topics.map(t => topicEl(d, t))));
      else parts.push(h("div", { class: "muted small" }, "Nothing worth summarizing yet."));
    }
    body.replaceChildren(...parts);
    clearTimeout(digestPoll);
    if (running) digestPoll = setTimeout(() => { if (document.body.contains(card)) load(); }, 3000);
  };
  const load = async () => {
    try { list = (await api(`${HUB}/day/${day}/digests`)).digests; } catch (err) { return body.replaceChildren(h("div", { class: "error" }, err.message)); }
    draw();
  };
  body.append(h("div", { class: "muted small" }, "Loading chat summary…"));
  load();
  return card;
}

// A meeting (or a recording, or a note at a time): time, title, join link, the recording, and your notes on it
// Put an item with a meeting ("" = automatic, "none" = on its own), then redraw the day
async function linkItem(day, itemId, target) {
  try { await send("PUT", `${HUB}/day/${day}/link`, { item_id: itemId, target }); refresh(); }
  catch (err) { alert(err.message); }
}

function linkPicker(day, itemId, targets, current, { automatic = false, label = "Link to a meeting…" } = {}) {
  const sel = h("select", { class: "day-link", title: "Which meeting this belongs to", onclick: e => e.stopPropagation(),
    onchange: e => { e.stopPropagation(); if (e.target.value !== "__") linkItem(day, itemId, e.target.value === "_auto" ? "" : e.target.value); } },
    h("option", { value: "__" }, label),
    (targets || []).filter(t => t.key !== current).map(t => h("option", { value: t.key }, t.label)),
    automatic ? h("option", { value: "none" }, "On its own (no meeting)") : null,
    automatic ? h("option", { value: "_auto" }, "Automatic (by time and title)") : null);
  return sel;
}

function dayEvent(day, e, isToday, editNow, targets) {
  const start = e.start ? new Date(e.start) : null, end = e.end ? new Date(e.end) : null;
  const now = new Date();
  const live = isToday && start && end && now >= new Date(start - 15 * 60000) && now <= end;
  const range = e.type === "event" && start && end && !e.all_day ? `${clock(e.time)}–${clock(end.toTimeString().slice(0, 5))}` : e.all_day ? "All day" : clock(e.time || "");
  const recs = (e.recordings || []).map(rec => veil(h("details", { class: "day-rec", open: !!rec.summary && !e.notes },
    h("summary", null, "🎥 Recorded", rec.summary ? " · summary" : "", rec.transcript_id ? " · transcript" : "", rec.next_steps.length ? ` · ${rec.next_steps.length} next step${rec.next_steps.length === 1 ? "" : "s"}` : ""),
    rec.summary ? clamp(h("div", { class: "day-summary" }, inline(rec.summary)), `summary:${rec.summary_id || e.key}`, 5) : null,
    rec.next_steps.length ? clamp(h("ul", { class: "day-steps" }, rec.next_steps.map(s => h("li", { class: (s.mine ? "mine" : "") + (s.note_id ? " clickable" : ""),
      title: s.note_id ? "Open the transcript where this was said" : "", onclick: s.note_id ? () => showNote(s.note_id, s.section_id || null, "") : null },
      s.text, s.owner ? h("span", { class: "muted small" }, ` · ${s.mine ? "you" : s.owner}`) : null, s.due ? h("span", { class: "muted small" }, ` · due ${fmtDate(s.due, false)}`) : null,
      s.quote ? h("div", { class: "day-quote" }, `“${s.quote}”`, s.note_id ? h("span", { class: "muted small" }, " · open the transcript ›") : null) : null))),
      `steps:${rec.summary_id || e.key}`, 8) : null,
    h("div", { class: "row" },
      rec.summary_id ? h("button", { class: "btn small", type: "button", onclick: () => showNote(rec.summary_id, null, "") }, "Open the summary") : null,
      rec.transcript_id ? h("button", { class: "btn small", type: "button", onclick: () => showNote(rec.transcript_id, null, "") }, "Transcript") : null,
      rec.item_ids && rec.item_ids.length ? linkPicker(day, rec.item_ids[0], targets, e.key,
        { automatic: true, label: rec.linked_by_hand ? "Belongs here (set by you) · change…" : "Belongs to… (matched automatically)" }) : null)),
    [rec.summary_id, rec.transcript_id, ...(rec.item_ids || [])]));
  const heading = `${e.time || "00:00"} · ${e.title}`;
  return h("section", { class: "day-card day-event" + (live ? " live" : "") + (e.type === "recording" ? " unplanned" : ""), "data-time": e.time || "" },
    h("div", { class: "day-card-head" },
      h("span", { class: "day-time" }, range),
      h("b", { class: "grow" }, e.title),
      live && e.join_url ? h("a", { class: "btn small primary", href: e.join_url, target: "_blank", rel: "noopener noreferrer" }, "Join") : null),
    e.type === "event" ? h("div", { class: "muted small" }, [e.location, e.people && e.people.length ? `${e.people.length} people` : ""].filter(Boolean).join(" · ")) : null,
    e.type === "recording" ? h("div", { class: "muted small" }, "Recorded, not on your calendar") : null,
    ...recs,
    (e.linked || []).length ? h("div", { class: "day-linked" }, h("div", { class: "muted small" }, "Linked to this meeting"),
      e.linked.map(x => dayRow(x, day, targets, e.key))) : null,
    sectionBox(day, e.key, heading, e.notes || "", "Add notes…", editNow));
}

// Long text shown short: a few lines, faded, with "Show more" (only when it really is longer). What you expand stays
// expanded when the page refreshes (key: which text this is).
const expandedText = new Set();
function clamp(el, key, lines = 6) {
  const wrap = h("div", { class: "clamp", style: `--clamp-lines:${lines}` }, el);
  const btn = h("button", { class: "linkish small clamp-toggle", type: "button", onclick: e => {
    e.stopPropagation();
    const open = wrap.classList.toggle("open");
    if (open) expandedText.add(key); else expandedText.delete(key);
    btn.textContent = open ? "Show less" : "Show more";
  } }, "Show more");
  if (expandedText.has(key)) { wrap.classList.add("open"); btn.textContent = "Show less"; }
  btn.hidden = true;
  const check = () => {
    if (wrap.classList.contains("open")) return;
    const over = el.offsetHeight > wrap.clientHeight + 4;
    wrap.classList.toggle("over", over);
    btn.hidden = !over;
  };
  if (window.ResizeObserver) { const ro = new ResizeObserver(check); ro.observe(wrap); ro.observe(el); }
  else btn.hidden = false;
  return h("div", { class: "clamp-box" }, wrap, btn);
}

// One section of the day's note: shown as text, edited in place, saved on its own
function sectionBox(day, key, heading, text, placeholder, editNow) {
  const box = h("div", { class: "day-section" });
  let base = text || "";
  const show = () => box.replaceChildren(base
    ? clamp(h("div", { class: "note-body md-preview day-notes-text", title: "Edit", onclick: edit }, ...renderMarkdown(base, null, null)),
            `notes:${day}:${key}`, 8)
    : h("button", { class: "linkish day-add", type: "button", onclick: edit }, placeholder));
  function edit() {
    const ta = h("textarea", { rows: Math.max(3, base.split("\n").length + 1), placeholder });
    ta.value = base;
    const msg = h("span", { class: "save-note" });
    const save = async (force) => {
      try {
        const res = await send("PUT", `${HUB}/day/${day}/section`, { key, heading, text: ta.value, base_text: force ? null : base });
        base = res.text; show();
      } catch (err) {
        if (err.status !== 409) return flash(msg, err.message, false);
        // changed elsewhere: show theirs, keep yours in the box
        const current = (err.data && err.data.current) || "";
        box.querySelector(".day-conflict")?.remove();
        box.prepend(h("div", { class: "ed-conflict day-conflict" }, h("b", null, "Changed elsewhere since you opened it. "), "Theirs:",
          h("div", { class: "note-body md-preview" }, ...renderMarkdown(current || "(empty)", null, null)),
          h("div", { class: "row" },
            h("button", { class: "btn small", type: "button", onclick: () => save(true) }, "Keep mine"),
            h("button", { class: "btn small", type: "button", onclick: () => { base = current; show(); } }, "Use theirs"))));
      }
    };
    ta.addEventListener("keydown", e => {
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); save(false); }
      if (e.key === "Escape") show();
    });
    box.replaceChildren(ta, h("div", { class: "row" },
      h("button", { class: "btn small primary", type: "button", onclick: () => save(false) }, "Save"),
      h("button", { class: "btn small", type: "button", onclick: show }, "Cancel"),
      h("span", { class: "muted small kbd-hint" }, "Ctrl+Enter"), msg));
    ta.focus();
  }
  if (editNow) edit(); else show();
  return box;
}

// Everything else of the day: one line each, opening the message, PR or note
function dayRow(e, day, targets, linkedTo) {
  const open = () => {
    if ((e.type === "chat" || e.type === "email") && e.item_id)
      return showFocusContext({ key: `item:${e.item_id}`, kind: e.type, title: e.title, detail: e.detail || "", reasons: [], band: "", extra: { item_id: e.item_id } });
    if (e.item_id) return showNote(e.item_id, null, "");
    if (e.url) window.open(e.url, "_blank", "noopener");
  };
  const clickable = !!(e.item_id || e.url);
  return h("div", { class: "day-row" + (clickable ? " clickable" : ""), "data-time": e.time || "", onclick: clickable ? open : null },
    h("span", { class: "day-time" }, clock(e.time || "")),
    h("span", { class: "day-icon", title: DAY_KIND[e.type] || e.type }, DAY_ICON[e.type] || "•"),
    h("span", { class: "grow day-row-text" }, veil(h("span", null, e.title), e.item_id, true),
      e.type === "chat" && e.until && e.until !== e.time ? h("span", { class: "muted small" }, ` · until ${clock(e.until)}`) : null,
      e.detail ? veil(h("span", { class: "muted small" }, ` · ${e.detail}`), e.item_id, true, true) : null),
    e.item_id && day && linkedTo ? h("button", { class: "btn small", type: "button", title: "Unlink from this meeting",
      onclick: ev => { ev.stopPropagation(); linkItem(day, e.item_id, ""); } }, "Unlink") : null,
    e.item_id && day && !linkedTo && (targets || []).length ? linkPicker(day, e.item_id, targets, null, { label: "Link…" }) : null);
}

// ---------------------------------------------------------------- Time: where the day and week went (estimates)

const TIME_KINDS = { meeting: "Meetings", chat: "Chats", pr: "PRs" };
function fmtMin(m) {
  m = Math.round(m || 0);
  if (m < 60) return `${m} m`;
  return `${Math.floor(m / 60)} h${m % 60 ? ` ${m % 60} m` : ""}`;
}
const toMin = hm => Number(hm.slice(0, 2)) * 60 + Number(hm.slice(3, 5));
const plural = (n, one, many) => `${n} ${n === 1 ? one : many || one + "s"}`;

// The day as a bar: work hours shaded, each block where it happened (meetings, chats, PR sittings)
function timeBar(s) {
  const blocks = s.blocks || [];
  const w0 = toMin(s.work.start), w1 = toMin(s.work.end);
  const lo = Math.min(w0, ...blocks.map(b => toMin(b.start))), hi = Math.max(w1, ...blocks.map(b => toMin(b.end)));
  const span = Math.max(60, hi - lo), pos = m => `${((m - lo) / span) * 100}%`;
  return h("div", { class: "time-bar", title: `Work hours ${clock(s.work.start)}–${clock(s.work.end)}` },
    s.workday ? h("div", { class: "time-work", style: `left:${pos(w0)};width:${((w1 - w0) / span) * 100}%` }) : null,
    blocks.map(b => h("div", { class: `time-block ${b.kind}`, style: `left:${pos(toMin(b.start))};width:max(3px,${(Math.max(1, toMin(b.end) - toMin(b.start)) / span) * 100}%)`,
      title: `${clock(b.start)}–${clock(b.end)} · ${b.title} · ${fmtMin(b.minutes)} (${b.basis})` })),
    h("span", { class: "time-tick l" }, clock(`${String(Math.floor(lo / 60)).padStart(2, "0")}:${String(lo % 60).padStart(2, "0")}`)),
    h("span", { class: "time-tick r" }, clock(`${String(Math.floor(hi / 60) % 24).padStart(2, "0")}:${String(hi % 60).padStart(2, "0")}`)));
}

function timeFacts(s) {
  const m = s.minutes, c = s.counts;
  const bits = [
    [`meeting`, `Meetings ${fmtMin(m.meetings)}`, plural(c.meetings, "meeting")],
    [`chat`, `Chats ${fmtMin(m.chats)}`, `${c.conversations_yours} of ${plural(c.conversations, "conversation")}, ${plural(c.replies, "reply", "replies")}`],
    [`pr`, `PRs ${fmtMin(m.prs)}`, [c.prs_reviewed && `${c.prs_reviewed} reviewed`, c.prs_opened && `${c.prs_opened} opened`,
      c.pushes && plural(c.pushes, "push", "pushes"), c.prs_merged && `${c.prs_merged} merged`, c.pr_comments && plural(c.pr_comments, "comment"),
      c.prs_without_activity && `${c.prs_without_activity} without activity`].filter(Boolean).join(", ") || "none"],
  ];
  const extra = [m.longest_free != null && `Longest free stretch ${fmtMin(m.longest_free)}`,
    m.outside_hours && `Outside work hours ${fmtMin(m.outside_hours)}`,
    m.during_meetings && `Chats and PRs during meetings ${fmtMin(m.during_meetings)}`].filter(Boolean);
  return [h("div", { class: "time-facts" }, bits.map(([k, label, detail]) =>
    h("span", { class: "time-fact" }, h("i", { class: `time-dot ${k}` }), h("b", null, label), h("span", { class: "muted small" }, ` · ${detail}`)))),
    extra.length ? h("div", { class: "muted small" }, extra.join(" · ")) : null];
}

// My metrics: one day (its bar and counts) and the week around it, all estimates
async function viewMetrics(params) {
  const root = h("div", { class: "list-inner time-page" });
  mount(root);
  loading(root);
  const pick = /^\d{4}-\d\d-\d\d$/.test(params.get("d") || "") ? params.get("d") : isoDayOf(new Date());
  let w, s;
  try { [w, s] = await Promise.all([api(`${HUB}/metrics/week/${pick}`), api(`${HUB}/metrics/day/${pick}`)]); } catch (err) { return failed(root, err); }
  const shift = n => { const d = new Date(w.start + "T12:00:00"); d.setDate(d.getDate() + n); return isoDayOf(d); };
  const thisWeek = w.start <= isoDayOf(new Date()) && isoDayOf(new Date()) <= w.end;
  const nav = h("div", { class: "row day-nav" },
    h("button", { class: "btn small", type: "button", title: "Previous week", onclick: () => go("metrics", { d: shift(-7) }) }, "‹"),
    h("h2", { class: "page-h grow" }, thisWeek ? "This week" : "Week", h("span", { class: "muted day-date" }, ` ${fmtDate(w.start, false)} – ${fmtDate(w.end, true)}`)),
    thisWeek ? null : h("button", { class: "btn small", type: "button", onclick: () => go("metrics", {}) }, "This week"),
    h("button", { class: "btn small", type: "button", title: "Next week", onclick: () => go("metrics", { d: shift(7) }) }, "›"));
  const m = w.minutes, c = w.counts;
  const tiles = h("div", { class: "time-tiles" }, [["Total", m.total, ""], ["Meetings", m.meetings, "meeting"], ["Chats", m.chats, "chat"], ["PRs", m.prs, "pr"]]
    .map(([label, v, k]) => h("div", { class: "time-tile" }, h("div", { class: "muted small" }, k ? h("i", { class: `time-dot ${k}` }) : null, label), h("div", { class: "time-big" }, fmtMin(v)))));
  const most = Math.max(60, ...w.days.filter(d => !d.future).map(d => d.minutes.total));
  const days = h("div", { class: "time-days" }, w.days.map(d => {
    const label = new Date(d.day + "T12:00:00").toLocaleDateString(undefined, { weekday: "short", day: "numeric" });
    if (d.future) return h("div", { class: "time-day future" }, h("span", { class: "time-day-label" }, label), h("span", { class: "muted small" }, "—"));
    const seg = (k, v) => v ? h("div", { class: `time-seg ${k}`, style: `width:${(v / most) * 100}%`, title: `${TIME_KINDS[k]} ${fmtMin(v)}` }) : null;
    return h("a", { class: "time-day" + (d.day === pick ? " picked" : ""), href: `#/metrics?d=${d.day}`, title: "Show this day" },
      h("span", { class: "time-day-label" + (d.workday ? "" : " muted") }, label),
      h("span", { class: "time-stack" }, seg("meeting", d.minutes.meetings), seg("chat", d.minutes.chats), seg("pr", d.minutes.prs)),
      h("span", { class: "time-day-total small" }, fmtMin(d.minutes.total)));
  }));
  const facts = h("ul", { class: "time-list" },
    h("li", null, `${plural(c.meetings || 0, "meeting")}`),
    h("li", null, `${c.conversations_yours || 0} of ${plural(c.conversations || 0, "chat conversation")} with you in them, ${plural(c.replies || 0, "reply", "replies")} (${plural(c.messages || 0, "message")} in all)`),
    h("li", null, `${plural(c.prs_reviewed || 0, "PR")} reviewed, ${plural(c.pr_comments || 0, "comment")}, ${plural(c.pr_votes || 0, "vote")}; ${plural(c.prs_opened || 0, "PR")} opened, ${plural(c.pushes || 0, "push", "pushes")}, ${c.prs_merged || 0} merged`),
    m.outside_hours ? h("li", null, `Outside work hours: ${fmtMin(m.outside_hours)}`) : null,
    m.during_meetings ? h("li", null, `Chats and PRs during meetings: ${fmtMin(m.during_meetings)} (counted once)`) : null,
    c.prs_without_activity ? h("li", { class: "muted" }, `${plural(c.prs_without_activity, "PR")} changed without recorded activity (counted, no time): update the collector to record PR activity`) : null);
  const top = w.top.length ? h("section", { class: "day-card" }, h("div", { class: "day-card-head" }, h("b", null, "Where the time went")),
    h("ul", { class: "time-top" }, w.top.map(t => h("li", null, h("i", { class: `time-dot ${t.kind}` }), h("span", { class: "grow" }, t.title), h("span", { class: "muted small" }, fmtMin(t.minutes)))))) : null;
  const isToday = pick === isoDayOf(new Date());
  const dayCard = h("section", { class: "day-card time-card" },
    h("div", { class: "day-card-head" }, h("b", null, isToday ? "Today" : fmtDate(pick, true)),
      h("span", { class: "grow muted small" }, ` ${fmtMin(s.minutes.total)} · estimated`),
      h("a", { class: "small", href: `#/today?d=${pick}` }, "Open the day ›")),
    timeBar(s), ...timeFacts(s));
  root.replaceChildren(nav, dayCard, h("h3", { class: "time-sub" }, "The week"), tiles, days, h("section", { class: "day-card" }, facts), top,
    h("p", { class: "muted small" }, "Estimates: meetings by the calendar or the recording's length; chats and PRs from what you wrote, voted and pushed. ",
      h("a", { href: "#/admin?section=time" }, "Change the estimates and work hours"), "."));
}

// Settings › Time: work hours, week start, which meetings count, and the minutes each thing is estimated at
async function timeCard() {
  let s;
  try { s = (await api(`${HUB}/metrics/day/${isoDayOf(new Date())}`)).settings; } catch (err) { return card("Time", err.message); }
  const note = h("span", { class: "save-note" });
  const DAYS = [[1, "Mon"], [2, "Tue"], [3, "Wed"], [4, "Thu"], [5, "Fri"], [6, "Sat"], [7, "Sun"]];
  const dayBoxes = DAYS.map(([n, label]) => h("label", { class: "inline" }, h("input", { type: "checkbox", value: n, checked: s.work_days.includes(n) }), " " + label));
  const start = h("input", { type: "time", value: s.work_start }), end = h("input", { type: "time", value: s.work_end });
  const week = h("select", null, [["monday", "Monday"], ["sunday", "Sunday"]].map(([v, l]) => h("option", { value: v, selected: s.week_start === v }, l)));
  const meetings = h("select", null, [["all", "Every meeting not cancelled or declined"], ["evidence", "Only meetings with a sign I was there (a recording, notes, something linked, or my chat during it)"]]
    .map(([v, l]) => h("option", { value: v, selected: s.meetings_count === v }, l)));
  const NUMS = [["meeting_default_minutes", "A recorded meeting with no transcript or calendar times"], ["chat_reply_minutes", "Each chat message of yours"],
    ["chat_min_minutes", "At least, for a conversation you wrote in"], ["pr_review_minutes", "Reviewing someone's PR (each sitting)"],
    ["pr_comment_minutes", "Each PR comment you write"], ["pr_vote_minutes", "Each PR vote (approve, wait, reject)"],
    ["pr_open_minutes", "Opening a PR of yours"], ["pr_push_minutes", "Each push to a PR of yours"],
    ["pr_gap_minutes", "Your PR activity this far apart is separate sittings"]];
  const nums = Object.fromEntries(NUMS.map(([k]) => [k, h("input", { type: "number", min: 0, max: 1440, step: 1, value: s[k], style: "width:6em" })]));
  return card("Time", "Where your days and weeks go, on Today and the Time page. Every figure is an estimate: meetings by the calendar or the recording's real length; chats and PRs only count time for what you wrote, voted or pushed (everything is still counted). Changing these changes past weeks too.",
    h("div", { class: "row" }, h("span", { class: "muted small" }, "Work days:"), ...dayBoxes),
    h("div", { class: "row" }, h("label", null, "Work hours from", start), h("label", null, "to", end), h("label", null, "Week starts on", week)),
    h("div", { class: "row" }, h("label", { class: "grow" }, "Which meetings count", meetings)),
    h("p", { class: "sub" }, "Minutes for each:"),
    h("div", { class: "time-settings" }, NUMS.map(([k, label]) => h("label", null, h("span", null, label), nums[k]))),
    h("div", { class: "row" }, h("button", { class: "btn primary small", type: "button", onclick: async () => {
      const metrics = { work_days: dayBoxes.map(l => l.querySelector("input")).filter(i => i.checked).map(i => Number(i.value)),
        work_start: start.value, work_end: end.value, week_start: week.value, meetings_count: meetings.value,
        ...Object.fromEntries(NUMS.map(([k]) => [k, Number(nums[k].value)])) };
      try { await send("PATCH", `${HUB}/admin/settings`, { metrics }); flash(note, "Saved"); }
      catch (err) { flash(note, err.message, false); }
    } }, "Save"), note));
}

// ---------------------------------------------------------------- Focus action notes: what you did about an item

function notesLine(it) {
  const n = it.notes;
  return h("div", { class: "notes-line muted small", title: "Your latest note on this item" },
    `📝 ${n.count === 1 ? "" : `${n.count} notes · `}${fmtDateTime(n.last_at)}: `, h("span", { class: "notes-last" }, inline(n.last)));
}

// The log of one item: notes newest first, a box to add one (and optionally mark the item done), delete per note
function notesPanel(it, { onDone, inPreview } = {}) {
  const box = h("div", { class: "notes-panel" });
  const list = h("div", { class: "notes-list" }, h("span", { class: "muted small" }, "Loading…"));
  const ta = h("textarea", { rows: 2, placeholder: "What did you do? e.g. \"Replied with feedback on the spike; he'll update the PR by Tuesday.\"" });
  const msg = h("span", { class: "save-note" });
  const draw = async () => {
    try {
      const r = await api(`${HUB}/priorities/notes`, { key: it.key, limit: 50 });
      list.replaceChildren(...(r.notes.length ? r.notes.map(n => h("div", { class: "note-entry" },
        h("div", { class: "muted small" }, fmtDateTime(n.created),
          h("button", { class: "linkish small", type: "button", title: "Delete this note", onclick: async () => {
            if (!confirm("Delete this note?")) return;
            try { await send("DELETE", `${HUB}/priorities/notes/${n.id}`); draw(); lastListKey = null; } catch (err) { flash(msg, err.message, false); }
          } }, " · delete")),
        h("div", { class: "note-text" }, inline(n.text)))) : [h("span", { class: "muted small" }, "No notes yet.")]));
    } catch (err) { list.replaceChildren(h("span", { class: "muted small" }, err.message)); }
  };
  const save = async markDone => {
    if (!ta.value.trim()) { ta.focus(); return flash(msg, "Write what you did first", false); }
    try {
      await send("POST", `${HUB}/priorities/notes`, { key: it.key, title: it.title || "", text: ta.value.trim() });
      ta.value = ""; lastListKey = null;
      if (markDone) { if (inPreview) closeNote(); return setPrio(it, { done: true }); }
      flash(msg, "Saved"); draw();
      if (onDone) onDone();
    } catch (err) { flash(msg, err.message, false); }
  };
  ta.addEventListener("keydown", e => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); save(false); } });
  draw();
  box.append(list, ta, h("div", { class: "row" },
    h("button", { class: "btn small primary", type: "button", onclick: () => save(false) }, "Add note"),
    it.status === "done" ? null : h("button", { class: "btn small", type: "button", onclick: () => save(true) }, "Add note and mark done"),
    h("span", { class: "muted small kbd-hint" }, "Ctrl+Enter"), msg));
  return box;
}

// The Notes button on a row: opens and closes the log under the item
function notesToggle(it) {
  const label = () => it.notes ? `Notes (${it.notes.count})` : "Note";
  const btn = h("button", { class: "btn small", type: "button", title: "Note what you did about this", onclick: e => {
    e.stopPropagation();
    const host = btn.closest(".prio, .card");
    const open = host.querySelector(":scope > .notes-panel");
    if (open) { open.remove(); if (host.dataset.drag) host.draggable = host.dataset.drag === "true"; return; }
    host.dataset.drag = String(host.draggable); host.draggable = false;  // typing in the box mustn't drag the row
    host.append(notesPanel(it, { onDone: () => { lastListKey = null; } }));
    host.querySelector(":scope > .notes-panel textarea").focus();
  } }, label());
  return btn;
}

// Focus › Notes: everything you noted, newest first, with search (items no longer in Focus included)
async function focusNotesView(root, params) {
  const q = params.get("q") || "";
  const input = h("input", { type: "search", value: q, placeholder: "Search your notes and the items' titles", enterkeyhint: "search" });
  const form = h("form", { class: "searchbar", onsubmit: e => { e.preventDefault(); go("focus", { show: "notes", ...(input.value.trim() ? { q: input.value.trim() } : {}) }); } },
    input, h("button", { class: "btn primary", type: "submit" }, "Search"));
  const out = h("div");
  root.replaceChildren(h("div", { class: "row" }, h("h2", { class: "page-h grow" }, "Focus"), focusTabs("notes")),
    h("p", { class: "muted small" }, "What you noted doing about Focus items, newest first. Notes stay here after an item is done or leaves Focus. Ask can read them too."),
    form, out);
  loading(out);
  let r;
  try { r = await api(`${HUB}/priorities/notes`, { q, limit: 200 }); } catch (err) { return failed(out, err); }
  if (!r.notes.length) return out.replaceChildren(h("div", { class: "empty" }, q ? "No notes match." : "No notes yet. Use Note on a Focus item to record what you did."));
  out.replaceChildren(h("div", { class: "muted small" }, `${num(r.total)} note${r.total === 1 ? "" : "s"}${q ? " matching" : ""}`),
    h("ul", { class: "results" }, r.notes.map(n => h("li", { class: "card note-card" },
      h("div", { class: "card-title" }, n.title || n.key),
      h("div", { class: "muted small" }, fmtDateTime(n.created)),
      h("div", { class: "note-text" }, inline(n.text))))));
}

async function move(it, items, to) {
  const rest = items.filter(x => x.key !== it.key);
  const target = Math.max(0, Math.min(rest.length, to));
  const above = rest[target - 1], below = rest[target];
  try {
    await send("POST", `${HUB}/priorities/reorder`, { key: it.key, above: above ? above.key : null, below: below ? below.key : null });
    refresh();
  } catch (err) { alert(err.message); }
}

async function setPrio(it, changes) {
  const row = document.querySelector(`.prio[data-key="${CSS.escape(it.key)}"]`);
  const leaves = changes.done === true || changes.duplicate === true || !!changes.snoozed_until;
  // the item leaves Focus: so does what the side panel shows about it
  if (leaves && !notePane.hidden && (!row || row.classList.contains("selected"))) closeNote();
  if (row && leaves) { row.style.maxHeight = row.offsetHeight + "px"; void row.offsetHeight; row.classList.add("leaving"); row.style.maxHeight = "0px"; }
  try { await send("POST", `${HUB}/priorities/state`, { key: it.key, changes, title: it.title || "" }); refresh(); }
  catch (err) { if (row) { row.classList.remove("leaving"); row.style.maxHeight = ""; } alert(err.message); }
}

function focusSettings(s, aiOn) {
  const vips = h("input", { value: (s.vip_people || []).join(", "), placeholder: "e.g. Sam Rivera, Priya Shah", size: 40 });
  const words = h("input", { value: (s.urgent_words || []).join(", "), placeholder: "extra urgent words, e.g. payroll, PCI", size: 40 });
  const days = h("input", { type: "number", min: 1, max: 365, value: s.priority_days });
  const reqDays = h("input", { type: "number", min: 1, max: 365, value: s.priority_request_days });
  const ai = h("input", { type: "checkbox", checked: s.priority_ai });
  const notifyBands = ["P1", "P2", "P3", "P4"].map(b => h("label", { class: "inline" }, h("input", { type: "checkbox", value: b, checked: (s.focus_notify || []).includes(b) }), " " + b));
  const hook = h("input", { placeholder: s.notify_webhook_set ? "set (type to replace; empty field keeps it)" : "https://ntfy.sh/your-private-topic", size: 40 });
  const hookNote = h("span", { class: "save-note" });
  const details = h("input", { type: "checkbox", checked: s.focus_notify_details });
  const deskNote = h("span", { class: "save-note" });
  const desk = h("input", { type: "checkbox", checked: deskAlerts.on(), disabled: !deskAlerts.can(), onchange: async () => {
    if (!desk.checked) { localStorage.setItem("deskAlerts", "off"); return flash(deskNote, "Off"); }
    if (await Notification.requestPermission() !== "granted") { desk.checked = false; return flash(deskNote, "This browser blocks notifications from Priority Hub: allow them in its site settings", false); }
    localStorage.setItem("deskAlerts", "on"); deskAlerts.since = Date.now() / 1000;
    new Notification("Priority Hub", { body: "New Focus items show up like this.", tag: "focus" });
    flash(deskNote, "On");
  } });
  const watch = h("input", { value: (s.report_watch || []).join(", "), placeholder: "e.g. Anomaly Report, SQL Queries Report", size: 40 });
  const dayPct = h("input", { type: "number", min: 1, max: 1000, value: s.report_day_pct });
  const weekPct = h("input", { type: "number", min: 1, max: 1000, value: s.report_week_pct });
  const myNames = h("input", { value: (s.my_names || []).join(", "), placeholder: (s.my_names_effective || []).join(", ") || "your names as people say them", size: 34 });
  const note = h("span", { class: "save-note" });
  const list = v => v.split(",").map(x => x.trim()).filter(Boolean);
  return h("details", { class: "admin admin-card focus-settings" }, h("summary", null, "How priority is decided"),
    h("p", { class: "sub" }, "Score 0-100: due dates (also ones written in the text, like \"by Friday\" or \"EOD\"), urgent wording, important people, someone waiting on your reply, and age for to-dos. P1 ≥ 70, P2 ≥ 45, P3 ≥ 25. Your reordering and chosen priorities always win."),
    h("div", { class: "row" }, h("label", { class: "grow" }, "Important people", vips), h("label", { class: "grow" }, "Urgent words", words)),
    h("div", { class: "row" }, h("label", { class: "grow" }, "My names (meeting next steps owned by these are yours; empty uses the server's owner names)", myNames)),
    h("div", { class: "row" }, h("label", null, "To-dos from the last (days)", days), h("label", null, "Emails/chats from the last (days)", reqDays),
      h("label", { class: "inline" }, ai, " AI assessment of urgency and importance (cached; counts toward spend)"),
      h("a", { class: "small", href: "#/admin?section=ai" }, "All AI features and their models")),
    h("p", { class: "sub" }, "Automated reports in Teams chats (a message whose first line contains one of these): each is read once by the planner model (cached; counts toward spend), and its numbers are compared with the prior day's and the week-earlier report. A problem it flags, or a change over these thresholds, puts it in P1/P2; an all-clear stays in P4."),
    h("p", { class: "sub" }, "Tell me when a new item arrives: new items show a ", h("b", null, "New"), " tag and a count on the menu. ",
      "To be told on your phone, send them to a notification address: the ntfy app (install it, subscribe to a private topic name, and use https://ntfy.sh/<that topic>) or a Teams workflow webhook. Alerts go out within seconds of a message reaching Priority Hub."),
    h("div", { class: "row" }, h("label", { class: "inline", title: deskAlerts.can() ? "" : "Browsers allow this only on an https address" }, desk,
      " Desktop alerts in this browser, while a Priority Hub page is open" + (deskAlerts.can() ? "" : " (open Priority Hub at its https address to use this)")), deskNote),
    h("div", { class: "row" }, h("label", { class: "inline", title: "Off: an alert says only the priority and what kind of item it is. ntfy.sh is a public service: anyone who knows the topic can read it." }, details,
      " Put titles and text in the alerts (Focus items and PR comments)")),
    h("div", { class: "row" }, h("span", { class: "muted small" }, "Notify for new items in:"), ...notifyBands),
    h("div", { class: "row" }, h("label", { class: "grow" }, "Notification address", hook),
      h("button", { class: "btn small", type: "button", onclick: async () => {
        try {
          if (hook.value.trim()) await send("PATCH", `${HUB}/admin/settings`, { notify_webhook: hook.value.trim() });
          await send("POST", `${HUB}/priorities/notify-test`, {}); flash(hookNote, "Sent a test");
        } catch (err) { flash(hookNote, err.message, false); }
      } }, "Save and send a test"), hookNote),
    h("div", { class: "row" }, h("label", { class: "grow" }, "Reports to watch", watch),
      h("label", null, "Change vs prior day (%)", dayPct), h("label", null, "Change vs a week earlier (%)", weekPct)),
    h("div", { class: "row" }, h("button", { class: "btn primary small", onclick: async () => {
      try {
        await send("PATCH", `${HUB}/admin/settings`, { vip_people: list(vips.value), urgent_words: list(words.value), my_names: list(myNames.value),
          priority_days: Number(days.value), priority_request_days: Number(reqDays.value), priority_ai: ai.checked,
          report_watch: list(watch.value), report_day_pct: Number(dayPct.value), report_week_pct: Number(weekPct.value),
          focus_notify_details: details.checked,
          focus_notify: notifyBands.map(l => l.querySelector("input")).filter(i => i.checked).map(i => i.value),
          ...(hook.value.trim() ? { notify_webhook: hook.value.trim() } : {}) });
        flash(note, "Saved"); setTimeout(refresh, 400);
      } catch (err) { flash(note, err.message, false); }
    } }, "Save"), note));
}

// ---------------------------------------------------------------- Ask (agentic search)

let askPoll = null;
const TOOL_LABEL = { search_notes: "Searched", read_note: "Read", notes_on_date: "Listed the day", open_todos: "Checked to-dos",
  meeting_next_steps: "Checked meeting next steps", whats_next: "Checked Focus", action_notes: "Read your action notes", search_code: "Searched code",
  read_code_file: "Read code", list_repos: "Listed repositories", list_people: "Listed people",
  write_document: "Wrote a document", revise_document: "Revised a document", read_document: "Read a document", list_documents: "Listed documents",
  web_search: "Searched the web", run_code: "Ran code" };
const EXAMPLES = [
  "What did Dana say about next year's roadmap?",
  "What did Priya and I decide about the queue redesign, and why?",
  "What's on my plate this week, most urgent first?",
  "Summarize my 1:1s with Sam over the last month.",
  "Where in the code do we handle transfer retries?",
];

async function viewAsk(params) {
  clearTimeout(askPoll);
  const id = params.get("id");
  const root = h("div", { class: "list-inner ask" });
  mount(root);
  if (id) return showAsk(root, id);
  const input = askInput(null);
  let settings = {};
  try { settings = (await api(`${HUB}/ask`, { limit: 1 })).settings || {}; } catch { /* settings unavailable */ }
  const hist = h("div");
  const histBtn = h("button", { class: "btn small", type: "button", onclick: () => {
    if (hist.childElementCount) { hist.replaceChildren(); histBtn.textContent = "History"; return; }
    histBtn.textContent = "Hide history";
    hist.replaceChildren(historyList({}, id => go("ask", { id })));
  } }, "History");
  root.replaceChildren(
    h("h2", { class: "page-h" }, "Ask"),
    h("p", { class: "muted small" }, "Ask anything about your notes, meetings, transcripts, work messages, to-dos and code. It searches step by step and cites where each answer came from. Uses the cloud model and counts toward your spending limits."),
    input,
    h("div", { class: "examples" }, EXAMPLES.map(q => h("button", { class: "chip", type: "button", onclick: () => { input.querySelector("textarea").value = q; input.requestSubmit(); } }, q))),
    h("div", { class: "row" }, histBtn, h("span", { class: "muted small" }, "Every question and answer is saved; open History to find and reopen one.")),
    hist,
    h("p", { class: "muted small" }, h("a", { href: `${API}${HUB}/ask/export`, download: "ask-history.jsonl" }, "Download question history (JSON lines)")),
    askSettings(settings));
  input.querySelector("textarea").focus();
}

function askSettings(st) {
  const model = h("input", { value: st.ask_model || "", size: 24 });
  const steps = h("input", { type: "number", min: 1, max: 20, value: st.ask_max_steps || 8 });
  const msg = h("span", { class: "save-note" });
  return h("details", { class: "admin admin-card" }, h("summary", null, "Ask settings"),
    h("p", { class: "sub" }, "gemini-3.5-flash-lite is fastest and cheapest; gemini-3.5-flash plans more thoroughly. Spend shows in Admin as \"Ask\"."),
    h("div", { class: "row" }, sharedLabel("Model", model), sharedLabel("Max steps per question", steps),
      h("button", { class: "btn small", onclick: async () => {
        try { await saveSettings({ ask_model: model.value.trim(), ask_max_steps: Number(steps.value) }); flash(msg, "Saved"); }
        catch (err) { flash(msg, err.message, false); }
      } }, "Save"), msg));
}

// How hard Ask works: Fast / Balanced / Deep set the default model, steps and how much context it keeps; a model can be
// picked over the mode's default. A conversation keeps its choice for its follow-ups (shown, and changeable, there).
const ASK_MODES = [["fast", "Fast", "Quick answers: a small model, 4 steps, less context"],
  ["balanced", "Balanced", "The usual: the Ask model and your step setting"],
  ["deep", "Deep", "Harder questions and documents: the PR review model, up to 16 steps, about 3× the context, longer answers"]];
let askModeInfo = null, askModeAt = 0;
async function loadAskModes() {
  if (askModeInfo && Date.now() - askModeAt < 60_000) return askModeInfo;  // a minute: the GPU agent comes and goes
  // the models offered: each mode's default, then the ones set up in Settings › Spending and prices (not every model
  // the account can use); any other name can still be typed
  const [r, c] = await Promise.all([api(`${HUB}/ask`, { limit: 1 }).catch(() => ({})), api("/admin/cloud").catch(() => ({}))]);
  const st = c.settings || {}, caps = st.model_limits || {};
  const notes = {};
  for (const [k, label] of ASK_MODES) { const d = (r.modes || {})[k]; if (d && d.model) notes[d.model] = [...(notes[d.model] || []), `${label} default`]; }
  for (const m of new Set([...Object.keys(st.prices || {}), ...Object.keys(caps)])) {
    notes[m] = notes[m] || [];
    if (caps[m]) notes[m].push(`own cap ${usd(caps[m][0])}/day`);
  }
  // the GPU agent's model ("local:<model>"): free, stays on your hardware, a smaller context
  const local = r.local || null;
  if (local) notes[local.model] = [`your GPU${local.served ? ` (${local.served})` : ""} · free`,
    local.available ? `${Math.round((local.context || 8192) / 1024)}k context` : `unavailable: ${local.error || "not ready"}`, ...(notes[local.model] || [])];
  const first = [...Object.values(r.modes || {}).map(d => d.model), ...(local ? [local.model] : [])];
  const models = [...new Set([...first, ...Object.keys(notes).sort()])].filter(Boolean);
  askModeInfo = { modes: r.modes || {}, local, models: models.map(m => [m, (notes[m] || []).join(" · ")]) };
  askModeAt = Date.now();
  return askModeInfo;
}

function askChoice(current) {
  let mode = current.mode || "balanced";
  const listId = `ask-models-${Math.random().toString(36).slice(2)}`;
  const model = h("input", { class: "ask-model", list: listId, value: current.model || "", size: 22, title: "Use this model for this conversation (empty: the mode's default)" });
  const list = h("datalist", { id: listId });
  const buttons = ASK_MODES.map(([k, label, tip]) => h("button", { type: "button", class: "chip" + (k === mode ? " on" : ""), title: tip, "aria-pressed": String(k === mode),
    onclick: () => { mode = k; buttons.forEach((b, i) => { const on = ASK_MODES[i][0] === k; b.classList.toggle("on", on); b.setAttribute("aria-pressed", String(on)); }); hint(); } }, label));
  const note = h("span", { class: "muted small" });
  const panel = h("div", { class: "ask-steps-info", hidden: true });
  const infoBtn = h("button", { type: "button", class: "linkish ask-info-btn", title: "What steps are, and how the modes differ", "aria-expanded": "false",
    onclick: () => { panel.hidden = !panel.hidden; infoBtn.setAttribute("aria-expanded", String(!panel.hidden)); if (!panel.hidden) fillInfo(); } }, "ⓘ");
  const pages = chars => { const p = chars / 3000; return p < 1.5 ? "about 1 page" : `about ${Math.round(p)} pages`; };
  const fillInfo = () => {
    const modes = (askModeInfo && askModeInfo.modes) || {};
    panel.replaceChildren(
      h("p", null, h("b", null, "A step is one look-up. "), "Ask searches your notes, reads a note, checks your to-dos, meetings or code, then decides whether to look again or answer. It stops as soon as it can answer, so the number of steps is a limit, not a target."),
      h("p", null, "Each step re-reads everything found so far, so a question that uses many steps costs more than one that answers quickly."),
      h("table", { class: "grid ask-modes-table" },
        h("thead", null, h("tr", null, ["", "Model", "Steps, at most", "Keeps of each result", "Keeps of the research", "Earlier turns"].map(t => h("th", null, t)))),
        h("tbody", null, ASK_MODES.map(([k, label]) => { const d = modes[k]; if (!d) return null;
          const picked = (k === mode && model.value.trim()) || d.model, L = askModeInfo && askModeInfo.local;
          // a local model keeps less: what fits its context
          const m = picked.startsWith("local:") && L ? { ...d, observation: Math.min(d.observation, L.observation), transcript: Math.min(d.transcript, L.transcript),
            earlier: Math.min(d.earlier, L.earlier) } : d;
          return h("tr", { class: k === mode ? "on" : "" }, h("td", null, h("b", null, label)), h("td", null, picked),
            h("td", { class: "n" }, String(m.steps)), h("td", null, pages(m.observation)), h("td", null, pages(m.transcript)), h("td", { class: "n" }, String(m.earlier))); }))),
      h("p", { class: "muted small" }, h("b", null, "Fast"), " for quick look-ups. ", h("b", null, "Balanced"), " for most questions. ",
        h("b", null, "Deep"), " for questions that span several people, months, or notes and code, and for writing documents: it can look further, read longer notes in full and write longer answers."),
      askModeInfo && askModeInfo.local ? h("p", { class: "muted small" }, h("b", null, askModeInfo.local.model), ` runs on your GPU agent: free, and nothing leaves your network (no web search). Its context is ${askModeInfo.local.context || 8192} tokens (Settings › AI models), so it keeps less research and writes answers of up to ${askModeInfo.local.answer} tokens.`) : null);
  };
  const hint = () => {
    const info = askModeInfo && askModeInfo.modes[mode];
    model.placeholder = info ? info.model : "default model";
    const L = askModeInfo && askModeInfo.local, picked = model.value.trim() || (info && info.model) || "";
    note.textContent = (info ? `${info.steps} steps` : "") + (L && picked.startsWith("local:") ? (L.available ? " · on your GPU, free" : " · GPU unavailable") : "");
    if (!panel.hidden) fillInfo();
  };
  model.addEventListener("input", () => { hint(); });
  loadAskModes().then(info => {
    list.replaceChildren(...info.models.map(([m, note]) => h("option", { value: m }, note)));
    hint();
  });
  hint();
  const el = h("div", { class: "row ask-choice" }, h("span", { class: "ask-modes", role: "group", "aria-label": "How hard to work" }, buttons),
    h("label", { class: "inline small" }, "Model ", model, list), note, infoBtn, panel);
  return { el, value: () => ({ mode, model: model.value.trim() }) };
}

function askInput(parentId, current = {}) {
  const ta = h("textarea", { rows: parentId ? 2 : 3, placeholder: parentId ? "Ask a follow-up…" : "e.g. What did we decide about contractor access, and what's still open?" });
  const msg = h("span", { class: "save-note" });
  const choice = askChoice(current);
  const form = h("form", { class: "ask-form", onsubmit: async e => {
    e.preventDefault();
    if (!ta.value.trim()) return;
    try { const a = await send("POST", `${HUB}/ask`, { question: ta.value.trim(), parent_id: parentId || "", ...choice.value() }); go("ask", { id: a.id }); }
    catch (err) { flash(msg, err.message, false); }
  } }, ta, choice.el, h("div", { class: "row" }, h("button", { class: "btn primary", type: "submit" }, parentId ? "Ask follow-up" : "Ask"),
    h("span", { class: "muted small kbd-hint" }, ASK_HINT), msg));
  askKeys(ta, form);
  return form;
}

async function showAsk(root, id) {
  let r;
  try { r = await api(`${HUB}/ask/${id}`); } catch (err) { return failed(root, err); }
  const thread = r.thread;
  if (route().params.get("id") === String(id)) crumb((thread[0]?.question || "Question").slice(0, 90));
  const last = thread[thread.length - 1];
  const parts = [h("div", { class: "row" }, h("button", { class: "btn small", onclick: () => go("ask", {}) }, "‹ Ask"), h("span", { class: "grow" }),
    h("button", { class: "btn small", onclick: () => go("ask", {}) }, "New question"))];
  for (const a of thread) parts.push(askTurn(a));
  if (last.status === "running") {
    askPoll = setTimeout(() => { if (route().view === "ask" && route().params.get("id") === id) showAsk(root, id); }, 2000);
  } else {
    parts.push(askInput(last.id, { mode: last.mode, model: last.model_choice }));
  }
  root.replaceChildren(...parts);
  if (last.status === "running") root.querySelector(".ask-turn:last-of-type")?.scrollIntoView({ block: "end" });
}

function askTurn(a) {
  const steps = h("details", { class: "enrich ask-steps", open: a.status === "running" },
    h("summary", null, a.status === "running" ? `Working… (${a.steps.length} step${a.steps.length === 1 ? "" : "s"})` : `How I found this (${a.steps.length} step${a.steps.length === 1 ? "" : "s"})`),
    h("ol", null, a.steps.map(st => h("li", null,
      h("b", null, `${TOOL_LABEL[st.tool] || st.tool}: `), st.summary,
      st.thought ? h("div", { class: "muted small" }, st.thought) : null))));
  const how = `${(ASK_MODES.find(m => m[0] === (a.mode || "balanced")) || ASK_MODES[1])[1]} · ${a.model || "default model"}`;
  const srcDocs = Object.values(a.sources || {}).map(x => x.note_id).filter(Boolean);
  const body = [h("div", { class: "ask-q" }, a.question, h("div", { class: "muted small ask-how" }, how)), veil(steps, srcDocs)];
  if (a.status === "running" && a.pending && a.pending.tool) body.push(askApproval(a));
  else if (a.status === "running") body.push(h("div", { class: "loading" }, "Thinking…"));
  else if (a.status === "failed") body.push(h("div", { class: "alert" }, `Couldn't answer: ${a.error}`));
  else {
    const answer = h("div", { class: "note-body md-preview ask-answer" }, ...renderMarkdown(a.answer, "", null));
    citeLinks(answer, a.sources);
    body.push(veil(answer, srcDocs));
    if ((a.documents || []).length) body.push(h("div", { class: "ask-docs" }, a.documents.map(d =>
      h("a", { class: "doc-chip", href: `#/documents?id=${encodeURIComponent(d.id)}` }, "📄 ", h("b", null, d.title),
        h("span", { class: "muted small" }, ` · ${d.action === "written" ? "new" : "revised"}, version ${d.version}`)))));
    const labels = Object.keys(a.sources).sort((x, y) => +x.slice(1) - +y.slice(1));
    if (labels.length) body.push(h("div", { class: "src-list ask-sources" }, h("b", null, "Sources"),
      labels.map(l => h("div", null, h("span", { class: "cite-n" }, l.slice(1)), " ", veil(sourceAnchor(a.sources[l]), a.sources[l].note_id, true)))));
    body.push(askRating(a));
  }
  return h("section", { class: "ask-turn" }, ...body);
}

// A tool that changes something (an MCP tool not marked read-only) waits for the person's yes or no
function askApproval(a) {
  const p = a.pending, note = h("span", { class: "save-note" });
  const answer = async yes => {
    try { await send("POST", `${HUB}/ask/${a.id}/approve`, { approve: yes }); note.textContent = yes ? "Approved" : "Declined"; }
    catch (err) { flash(note, err.message, false); }
  };
  const left = Math.max(0, Math.round((p.until * 1000 - Date.now()) / 60000));
  return h("div", { class: "alert ask-approval" },
    h("p", null, h("b", null, `Ask wants to use ${p.server_tool} on ${p.server}`), ", a tool that changes something. Nothing happens unless you approve",
      left ? ` (it waits about ${left} more minute${left === 1 ? "" : "s"}).` : "."),
    h("pre", { class: "md-code" }, JSON.stringify(p.args || {}, null, 2)),
    h("div", { class: "row" }, h("button", { class: "btn primary small", type: "button", onclick: () => answer(true) }, "Approve"),
      h("button", { class: "btn small", type: "button", onclick: () => answer(false) }, "Decline"), note));
}

function sourceAnchor(src) {
  const label = sourceOpeners[src.type] ? src.title : `${src.title || "(untitled)"}${src.heading ? " › " + src.heading : ""}${src.date ? " · " + fmtDate(src.date, false) : ""}`;
  if (src.note_id) return h("a", { href: "#", onclick: e => { e.preventDefault(); showNote(src.note_id, src.section_id || null, ""); } }, label);
  if (sourceOpeners[src.type]) return sourceOpeners[src.type](src, label);
  if (src.type === "document") return h("a", { href: `#/documents?id=${encodeURIComponent(src.doc_id)}` }, "📄 ", label);
  if (src.url) return h("a", { href: src.url, target: "_blank", rel: "noopener noreferrer" }, label);
  return h("span", null, label);
}

function citeLinks(el, sources) {
  const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
  const nodes = [];
  while (walker.nextNode()) if (/\[S\d+\]/.test(walker.currentNode.nodeValue)) nodes.push(walker.currentNode);
  for (const node of nodes) {
    const frag = document.createDocumentFragment();
    node.nodeValue.split(/(\[S\d+\])/).forEach(part => {
      const m = part.match(/^\[(S\d+)\]$/);
      if (m && sources[m[1]]) {
        const src = sources[m[1]];
        const a = sourceAnchor(src);
        a.textContent = m[1].slice(1);
        a.className = "cite";
        a.title = src.title + (src.heading ? " › " + src.heading : "");
        frag.append(a);
      } else if (part) frag.append(document.createTextNode(m ? "" : part));
    });
    node.replaceWith(frag);
  }
}

function askRating(a) {
  const note = h("input", { value: a.rating_note || "", placeholder: "What was wrong or missing? (optional)", size: 40 });
  const msg = h("span", { class: "save-note" });
  const set = rating => async () => {
    try { await send("POST", `${HUB}/ask/${a.id}/rate`, { rating, note: note.value }); a.rating = rating; up.classList.toggle("on", rating === "up"); down.classList.toggle("on", rating === "down"); flash(msg, "Thanks"); }
    catch (err) { flash(msg, err.message, false); }
  };
  const up = h("button", { class: "btn small rate" + (a.rating === "up" ? " on" : ""), onclick: set("up"), title: "Good answer" }, "👍");
  const down = h("button", { class: "btn small rate" + (a.rating === "down" ? " on" : ""), onclick: set("down"), title: "Wrong or incomplete" }, "👎");
  return h("div", { class: "row rating" }, up, down, note, msg);
}

// ---------------------------------------------------------------- status and keys

async function status() {
  try {
    const s = await api("/status");
    const m = s.snapshot.match(/^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})/);
    const when = m ? new Date(Date.UTC(+m[1], m[2] - 1, +m[3], +m[4], +m[5], +m[6])) : null;
    const mins = when ? Math.max(0, Math.round((Date.now() - when) / 60000)) : null;
    document.getElementById("status").textContent =
      `${s.notes} notes · last change ${mins === null ? "?" : mins < 1 ? "just now" : mins < 60 ? mins + " min ago"
        : mins < 2880 ? Math.round(mins / 60) + " h ago" : Math.round(mins / 1440) + " days ago"}`;
    document.getElementById("status").title = "When the index last picked up a changed note; it checks every 15 seconds.";
  } catch { document.getElementById("status").textContent = "index unavailable"; }
}

// ---------------------------------------------------------------- quick search (the box in the header; hidden on phones)
// Results drop down under it and open in the reading pane, so the page underneath stays. The Search page has the filters.
const quick = (() => {
  const box = document.getElementById("quick"), input = document.getElementById("quick-q");
  const drop = document.getElementById("quick-drop"), list = document.getElementById("quick-list"), foot = document.getElementById("quick-foot");
  const view = document.getElementById("quick-view");
  let items = [], at = 0, asked = 0, timer, viewTimer, back = null;  // items: { el, href, open, hit }
  const notes = new Map();  // note id -> its text, for the preview
  const open = on => {
    if (on) drop.style.width = `${Math.min(960, box.getBoundingClientRect().right - 12)}px`;  // pinned to the box's right edge: never past the window's left
    drop.hidden = !on; input.setAttribute("aria-expanded", String(on));
  };
  const close = () => { clearTimeout(timer); clearTimeout(viewTimer); asked++; open(false); };
  const choose = i => {
    at = i;
    items.forEach((x, n) => { x.el.setAttribute("aria-selected", String(n === i)); if (n === i) x.el.scrollIntoView({ block: "nearest" }); });
    if (items[i]) input.setAttribute("aria-activedescendant", items[i].el.id); else input.removeAttribute("aria-activedescendant");
    clearTimeout(viewTimer);
    viewTimer = setTimeout(() => preview(items[i]), 150);
  };
  const all = () => { const q = input.value.trim(); remember("q", { q }); close(); input.blur(); go("search", { q }); };
  const pick = i => { const x = items[i]; if (!x) return; if (!x.stay) { if (input.value.trim().length > 1) remember("q", { q: input.value.trim() }); close(); input.blur(); } x.open(); };
  const say = (text, link) => { foot.replaceChildren(text, link ? h("button", { class: "link", type: "button", onclick: all }, "See all (Ctrl+Enter)") : ""); open(true); };
  // a real link, so right-click, Ctrl+click and the middle button open it in a new tab or window
  const add = (group, x, title, meta, more) => {
    if (group && group !== add.group) list.append(h("li", { class: "quick-group", role: "presentation" }, group));
    add.group = group || add.group;
    const n = items.length;
    x.el = h("li", { id: `quick-${n}`, class: "quick-item", role: "option", "aria-selected": "false", onmousemove: () => { if (at !== n) choose(n); } },
      h("a", { href: x.href, tabindex: -1, onclick: e => { if (newTab(e)) return; e.preventDefault(); pick(n); } },
        h("div", { class: "quick-title" }, title), meta ? h("div", { class: "muted small" }, meta) : null, more || null));
    items.push(x); list.append(x.el);
  };
  const reset = () => { items = []; add.group = null; list.replaceChildren(); view.replaceChildren(); };
  const goTo = (q, most) => { for (const p of menuMatch(q).slice(0, most)) add("Go to", { href: p.href, open: () => { location.hash = p.href; } }, p.name, p.group); };
  const noteItem = (id, sid, q, hit) => ({ href: noteHref(id, sid, q), hit, open: () => openNote(id, sid) });
  async function preview(x) {
    view.replaceChildren();
    if (!x || !x.hit || view.offsetParent === null) return;
    const { note_id: id, section_id: sid } = x.hit;
    try {
      if (!notes.has(id)) { if (notes.size > 30) notes.clear(); notes.set(id, await api(`/notes/${encodeURIComponent(id)}`)); }
    } catch { return; }
    if (items[at] !== x || drop.hidden) return;
    const n = notes.get(id), s = n.sections.find(y => y.section_id === sid) || n.sections[0];
    view.replaceChildren(h("div", { class: "quick-title" }, veil([n.title || "(untitled)", s && s.heading ? ` › ${s.heading}` : ""], id, true, true)),
      h("div", { class: "muted small" }, [fmtDate(n.date), n.notebook, n.people.slice(0, 4).join(", ")].filter(Boolean).join(" · ")),
      h("div", { class: "quick-text note-body" }, veil(renderLines(((s ? s.text : n.text) || "").slice(0, 3000).split("\n")
        .filter((l, i) => !(i === 0 && s && s.heading && l.replace(/^\s*#{1,6}\s+/, "").trim() === s.heading.trim())), id, terms(input.value), null), id)));
  }
  // nothing typed yet: the last searches and the notes opened last, kept on this device
  function recents() {
    reset();
    const r = recall();
    for (const x of r.note) add("Recently opened", noteItem(x.id, x.s, "", { note_id: x.id, section_id: x.s }), veil([x.title || "(untitled)"], x.id, true, true));
    for (const x of r.q) add("Recent searches", { href: `#/search?${new URLSearchParams({ q: x.q })}`, stay: true, open: () => { input.value = x.q; input.focus(); search(); } }, x.q);
    if (!items.length) return open(false);
    choose(0); say("Type to search, or > to find a menu item.");
  }
  const GROUP = { note: "Notes", one_on_one: "Notes", todo: "Notes", email: "Email", chat: "Chats", meeting: "Meetings", transcript: "Meetings",
    page: "Confluence", work_item: "Work items", pull_request: "Pull requests", document: "Documents", ai_document: "Documents", action_note: "Focus notes" };
  async function search() {
    const q = input.value.trim(), mine = ++asked;
    if (!q) return recents();
    if (q.startsWith(">")) {  // the menu's items only, no search
      reset(); goTo(q.slice(1), 50);
      if (items.length) choose(0);
      return say(items.length ? "Menu items. Enter opens the chosen one." : "No menu item matches.");
    }
    reset(); goTo(q, 5);  // shown at once; the search's results join them when they come
    if (items.length) { choose(0); say(""); }
    if (q.length < 2) { if (!items.length) open(false); return; }
    const moduleAsks = q.length > 2 ? quickProviders.map(p => p(q).catch(() => null)) : [];  // shown last, when they're there
    let r;
    try { r = await api("/search", { q, limit: 8 }); }
    catch (err) { if (mine === asked) { reset(); say(err.message); } return; }
    if (mine !== asked) return;  // typed on since
    const kept = items[at]?.href;  // the menu item chosen while the search ran stays chosen
    reset(); goTo(q, 5);
    const groups = new Map();  // in the order of each group's best result
    for (const hit of r.results) { const g = GROUP[hit.kind] || "Other"; groups.has(g) ? groups.get(g).push(hit) : groups.set(g, [hit]); }
    for (const [g, hits] of groups) for (const hit of hits) add(g, noteItem(hit.note_id, hit.section_id, q, hit),
      veil([hit.title || "(untitled)", hit.heading ? h("span", { class: "heading" }, ` › ${hit.heading}`) : ""], hit.note_id, true, true),
      [fmtDate(hit.date), hit.notebook].filter(Boolean).join(" · "),
      hit.snippet ? h("div", { class: "snippet small" }, veil([marked(hit.snippet)], hit.note_id, true, true)) : null);
    choose(Math.max(0, items.findIndex(x => x.href === kept && x.open && !x.hit)));
    say(r.results.length ? `${r.total} matching. ` : items.length ? "" : "Nothing matched. ", true);
    const more = (await Promise.all(moduleAsks)).filter(g => g && g.items.length);
    if (mine !== asked || drop.hidden || !more.length) return;
    let added = 0;
    for (const g of more) for (const it of g.items) { add(g.label, it.target, it.title, it.detail); added++; }
    if (items.length === added) { choose(0); say(`Only in ${more.map(g => g.label.toLowerCase()).join(" and ")}. `, true); }
  }
  let due = false;  // typed, and the list hasn't caught up yet
  input.addEventListener("input", () => { clearTimeout(timer); asked++; due = true; timer = setTimeout(() => { due = false; search(); }, 200); });
  input.addEventListener("focus", () => { if (drop.hidden) search(); });
  input.addEventListener("keydown", e => {
    if (e.isComposing) return;
    if ((e.key === "ArrowDown" || e.key === "ArrowUp") && items.length) {
      e.preventDefault(); choose((at + (e.key === "ArrowDown" ? 1 : items.length - 1)) % items.length);
    } else if (e.key === "Enter") {
      e.preventDefault();
      if (e.ctrlKey || e.metaKey) return all();
      if (due) {  // Enter right after typing: the list for what's typed now, its menu items at once
        clearTimeout(timer); due = false;
        const s = search();
        return items[at] && !items[at].hit ? pick(at) : s;
      }
      if (timer && drop.hidden) return search();
      pick(at);
    }
    else if (e.key === "Escape") {
      e.preventDefault(); e.stopPropagation(); close(); input.blur();
      if (back && document.contains(back)) back.focus();  // where you were, e.g. in a note
    }
  });
  document.addEventListener("pointerdown", e => { if (!box.contains(e.target)) close(); });
  return { shown: () => box.offsetParent !== null,
    focus: () => { if (document.activeElement !== input) back = document.activeElement; input.focus(); input.select(); } };
})();

document.addEventListener("keydown", e => {
  if (e.key === "Escape" && !drawer.hidden) return setMenu(false);
  if (e.key === "Escape") {
    const box = document.querySelector(".lightbox");
    if (box) return box.remove();
    if (!notePane.hidden) closeNote();
  }
  const on = document.activeElement;  // typing somewhere: a text box, or an editor such as the notes' Visual mode
  const typing = on && (/INPUT|TEXTAREA|SELECT/.test(on.tagName) || on.isContentEditable);
  if (e.key.toLowerCase() === "k" && (e.ctrlKey || e.metaKey) && e.shiftKey && !e.altKey) {
    e.preventDefault();
    return drawer.hidden || document.activeElement !== menuFilter ? setMenu(true, true) : setMenu(false);  // again closes it
  }
  if (e.key.toLowerCase() === "k" && (e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && quick.shown()) {
    e.preventDefault();
    return quick.focus();  // also while typing in a note
  }
  if (e.key === "/" && DISPLAY.slash !== "off" && !typing && !e.ctrlKey && !e.metaKey && !e.altKey) {
    e.preventDefault();
    if (quick.shown() && route().view !== "search") return quick.focus();
    if (route().view !== "search") go("search", {});
    setTimeout(() => document.querySelector(".searchbar input")?.focus(), 0);
  }
});

// The modules that run: their menu entries, then their scripts (each adds itself through Hub). Without an answer (the
// server is down) only the core pages show.
async function loadModules() {
  let mods = [];
  try { mods = (await api("/modules")).modules || []; } catch { return; }
  for (const m of mods) {
    for (const n of m.nav) {
      if (drawer.querySelector(`a[data-view="${n.view}"]`)) continue;
      const a = h("a", { href: `#/${n.view}`, "data-view": n.view }, n.label);
      const after = n.after && drawer.querySelector(`a[data-view="${n.after}"]:not([data-section])`);
      after ? after.after(a) : drawer.append(a);
    }
    if (m.script) await new Promise(done => {
      const el = document.createElement("script");
      el.src = m.script; el.onload = el.onerror = done;
      document.head.append(el);
    });
  }
}

window.addEventListener("hashchange", render);
Promise.all([me().then(r => { DISPLAY = { ...DISPLAY, ...(r.display || {}) }; }), loadSensitive(), loadModules()]).finally(render);
status();
setInterval(status, 60000);
// notes kept on this device go to the server when it answers (see "notes on this device"); sw.js keeps the page itself
syncPill();
syncNotes();
addEventListener("online", () => syncNotes());
addEventListener("hashchange", () => setTimeout(syncPill));  // the note just left counts again
setInterval(() => { if (Object.keys(deviceNotes.pending()).length) syncNotes(); }, SYNC_SECONDS * 1000);
if ("serviceWorker" in navigator && window.isSecureContext) navigator.serviceWorker.register("sw.js").catch(() => {});

// ---------------------------------------------------------------- Documents: what Ask wrote (cleaned when saved)

async function viewDocuments(params) {
  if (params.get("id")) return viewDocument(params.get("id"), params.get("v"));
  const root = h("div", { class: "list-inner docs-page" });
  mount(root);
  const q = params.get("q") || "";
  const box = h("input", { type: "search", placeholder: "Search titles and summaries", value: q });
  let timer;
  box.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(() => go("documents", { q: box.value.trim() }, true), 350); });
  const list = h("div", { class: "docs-list" });
  root.replaceChildren(h("h2", { class: "page-h" }, "Documents"),
    h("p", { class: "muted small" }, "Written by Ask when you ask for a document. Open one to read it, print it to PDF or download it."),
    h("div", { class: "row" }, box), list);
  loading(list);
  let r;
  try { r = await api(`${HUB}/documents`, { q, limit: 200 }); } catch (err) { return failed(list, err); }
  if (!r.documents.length) return list.replaceChildren(h("div", { class: "empty" }, q ? "No documents match." : "No documents yet. Ask for one, e.g. “Write a one-page brief on …”.", " ", h("a", { href: "#/ask" }, "Open Ask ›")));
  list.replaceChildren(h("div", { class: "muted small" }, plural(r.total, "document")), ...r.documents.map(d =>
    h("a", { class: "doc-row", href: `#/documents?id=${d.id}` },
      h("div", { class: "doc-row-head" }, h("span", { class: "doc-icon" }, "📄"), h("b", { class: "grow" }, d.title),
        h("span", { class: "muted small" }, fmtDate(new Date(d.updated * 1000).toISOString().slice(0, 10), false))),
      d.summary ? h("div", { class: "muted small doc-summary" }, d.summary) : null,
      h("div", { class: "muted small" }, `Version ${d.version} · ${Math.max(1, Math.round(d.size / 1000))} KB`))));
  box.focus();
  box.setSelectionRange(box.value.length, box.value.length);
}

async function viewDocument(id, version) {
  const root = h("div", { class: "list-inner docs-page" });
  mount(root);
  loading(root);
  let d;
  try { d = await api(`${HUB}/documents/${encodeURIComponent(id)}`, version ? { version } : null); } catch (err) { return failed(root, err); }
  if (route().params.get("id") === String(id)) crumb(d.title);
  const old = d.shown_version !== d.version;
  const dl = (fmt, label, extra = "") => h("a", { class: "btn small", href: `${API}${HUB}/documents/${d.id}/download/${fmt}?${old ? `version=${d.shown_version}&` : ""}${extra}`, download: "" }, label);
  const csv = d.tables === 1 ? [dl("csv", "CSV")] : Array.from({ length: d.tables }, (_, i) => dl("csv", `CSV table ${i + 1}`, `table=${i + 1}`));
  const rename = async () => {
    const title = prompt("Title", d.title);
    if (!title || title.trim() === d.title) return;
    try { await send("PATCH", `${HUB}/documents/${d.id}`, { title: title.trim() }); refresh(); } catch (err) { alert(err.message); }
  };
  const remove = async () => {
    if (!confirm(`Delete “${d.title}” and all its versions?`)) return;
    try { await send("DELETE", `${HUB}/documents/${d.id}`); go("documents", {}); } catch (err) { alert(err.message); }
  };
  const restore = async () => {
    if (!confirm(`Make version ${d.shown_version} the current version? (The current one stays in the history.)`)) return;
    try { await send("POST", `${HUB}/documents/${d.id}/restore`, { version: d.shown_version }); go("documents", { id: d.id }); } catch (err) { alert(err.message); }
  };
  const versions = d.versions.length > 1 ? h("select", { title: "Versions", onchange: e => go("documents", { id: d.id, v: e.target.value === String(d.version) ? "" : e.target.value }) },
    d.versions.map(v => h("option", { value: v.version, selected: v.version === d.shown_version },
      `Version ${v.version}${v.version === d.version ? " (current)" : ""} · ${fmtDate(new Date(v.created * 1000).toISOString().slice(0, 10), false)}${v.note ? " · " + v.note : ""}`))) : null;
  const filesBase = `${API}${HUB}/documents/${encodeURIComponent(d.id)}/`;
  const sheet = h("article", { class: "doc-sheet note-body md-preview" }, h("h1", { class: "doc-title" }, d.title), ...renderMarkdown(d.body, "", null, filesBase));
  const files = (d.files || []).length ? h("div", { class: "doc-about muted small" }, h("b", null, "Files: "),
    d.files.map((f, i) => [i ? ", " : "", h("a", { href: `${filesBase}files/${encodeURIComponent(f.name)}`, download: f.name }, f.name),
      ` (${Math.max(1, Math.round(f.size / 1024))} KB)`])) : null;
  root.replaceChildren(
    h("div", { class: "row doc-actions" }, h("a", { class: "btn small", href: "#/documents" }, "‹ Documents"), h("span", { class: "grow" }),
      dl("md", "Markdown"), dl("txt", "Text"), ...csv,
      h("button", { class: "btn small", type: "button", onclick: () => printDocument() }, "Print / PDF")),
    h("div", { class: "row doc-actions" }, h("span", { class: "muted small grow" },
      `Version ${d.shown_version}${old ? ` of ${d.version}` : ""} · changed ${fmtDate(new Date(d.updated * 1000).toISOString().slice(0, 10), false)}`,
      d.ask_id ? [" · ", h("a", { href: `#/ask?id=${d.ask_id}` }, "the conversation that wrote it")] : null),
      versions,
      old ? h("button", { class: "btn small primary", type: "button", onclick: restore }, "Restore this version") : null,
      h("button", { class: "btn small", type: "button", onclick: rename }, "Rename"),
      h("button", { class: "btn small", type: "button", onclick: remove }, "Delete")),
    d.summary ? h("div", { class: "doc-about muted small" }, h("b", null, "About: "), d.summary) : null,
    files,
    old ? h("div", { class: "alert" }, `You're looking at version ${d.shown_version}. `, h("a", { href: `#/documents?id=${d.id}` }, "Show the current version")) : null,
    sheet);
}

// Print only the document (the browser's Print can save it as a PDF)
function printDocument() {
  document.body.classList.add("print-doc");
  const done = () => { document.body.classList.remove("print-doc"); window.removeEventListener("afterprint", done); };
  window.addEventListener("afterprint", done);
  window.print();
  setTimeout(done, 1000);
}

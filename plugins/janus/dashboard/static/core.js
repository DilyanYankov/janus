// Janus dashboard: constants, helpers, the theme and the DOM patcher. Loaded in order by index.html: core, render, docs, decide, live;
// they share one global scope (classic scripts), so a function in one file can call one in another.

const STAGES = ["intake","analysis","plan","implement","test","review","pr","closeout"];
const SHORT  = ["In","An","Pl","Im","Te","Re","PR","Cl"];
const NAMES  = ["Intake","Analysis","Plan","Implement","Test","Review","PR","Close-out"];
// doc and research tasks run the same stages, doing other work in three of them
const DOC_STAGES = { plan: ["Outline", "Ou"], implement: ["Draft", "Dr"], test: ["Check", "Ch"] };
const KIND_LABEL = { doc: "document", research: "research" };
const nameOf = (t, s) => (t && t.kind && t.kind !== "code" && DOC_STAGES[s]?.[0]) || NAMES[STAGES.indexOf(s)] || "";
const shortOf = (t, i) => (t && t.kind && t.kind !== "code" && DOC_STAGES[STAGES[i]]?.[1]) || SHORT[i];
const FINAL  = new Set(["done","split","aborted"]);
const ROMAN  = ["I","II","III","IV","V","VI","VII","VIII"];
let GATES = {};  // project path -> {stage: gate kind}
let DATA = { projects: [] }, lastFetch = 0, open = new Set(), tableView = new Set();

const $ = (s) => document.querySelector(s);

// The theme button shows the theme it switches to: a moon in light mode, a sun in dark mode.
const THEME_ICON = {
  dark: '<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M21 14.5A8.5 8.5 0 0 1 9.5 3a8.5 8.5 0 1 0 11.5 11.5z"/></svg>',
  light: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4.5" fill="currentColor"/><path stroke="currentColor" stroke-width="2" stroke-linecap="round" d="M12 1.5v2.5M12 20v2.5M1.5 12H4M20 12h2.5M4.6 4.6l1.8 1.8M17.6 17.6l1.8 1.8M4.6 19.4l1.8-1.8M17.6 6.4l1.8-1.8"/></svg>',
};
function syncThemeButton() {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  const b = $("#theme");
  b.innerHTML = THEME_ICON[next];
  b.title = `Switch to ${next} mode`;
  b.setAttribute("aria-label", b.title);
}
$("#theme").addEventListener("click", () => {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  try { localStorage.setItem(THEME_KEY, next); } catch {}
  applyTheme();
  syncThemeButton();
});
syncThemeButton();
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const key = (t) => t.project_path + "|" + t.id;
// What people call a task where it came from: "#105" for a GitHub issue, the key for a Jira issue
const labelOf = (t) => !t?.source?.ref ? "" : t.source.type === "github" && /^\d+$/.test(t.source.ref) ? "#" + t.source.ref
  : t.source.type === "jira" ? String(t.source.ref) : "";
const nameOfTask = (t) => labelOf(t) || t.id;                                       // short: toasts, buttons
const fullName = (t) => labelOf(t) ? `${labelOf(t)} · ${t.id}` : t.id;              // with its T-number: titles
// Work a person does by hand: a your-turn gate (steps only they can do) or a hold for a test only they can do.
// t.manual (adlc.py) keeps each one with its stage, what was asked, from/to and how it ended.
const MANUAL_KIND = { "your-turn": "Your turn", "human-test": "Your test" };
const manualNow = (t) => t.status === "awaiting-human" && t.gate?.kind === "your-turn" ? "your-turn"
  : t.status === "on-hold" && t.hold?.kind === "human-test" ? "human-test" : null;
const manualIn = (t, s) => (t.manual || []).filter(m => m.stage === s);
const manualSecs = (m) => Math.max(0, ((m.to ? Date.parse(m.to) : Date.now()) - Date.parse(m.from)) / 1000);
const taskById = (t, id) => DATA.projects.flatMap(p => p.tasks).find(x => x.project_path === t.project_path && x.id === id);
const nameOfId = (t, id) => { const x = taskById(t, id); return x ? nameOfTask(x) : id; };  // a parent, child or held-on task

function dur(s) {
  s = Math.max(0, Math.round(s));
  if (s < 60) return s + "s";
  if (s < 3600) return Math.floor(s / 60) + "m";
  if (s < 86400) return Math.floor(s / 3600) + "h " + String(Math.floor(s % 3600 / 60)).padStart(2, "0") + "m";
  return Math.floor(s / 86400) + "d " + Math.floor(s % 86400 / 3600) + "h";
}
function ago(iso) { return iso ? dur((Date.now() - Date.parse(iso)) / 1000) + " ago" : ""; }

// Stage times including the live, still-open interval.
function liveStages(t) {
  const st = {};
  for (const s of STAGES) st[s] = { ...t.stages[s] };
  if (t.mode && t.since && t.stage) st[t.stage][t.mode] += (Date.now() - Date.parse(t.since)) / 1000;
  return st;
}
function totals(t) {
  const st = liveStages(t); let work = 0, wait = 0;
  for (const s of STAGES) { work += st[s].work; wait += st[s].wait; }
  return { work, wait, st };
}
function revisions(t) { return STAGES.reduce((n, s) => n + t.stages[s].revisions, 0); }

// ---- patching the page ----
// The page is drawn from HTML strings, and every second for its clocks. Replacing a region's innerHTML
// each time would throw away focus, hover, scroll inside it and half-typed input. patch() instead
// changes only what differs: a clock going from 47s to 48s touches one text node. A row keeps its DOM
// node by its key (data-open, or id), even when rows above it come or go.
function patch(el, html) {
  const t = document.createElement("template");
  t.innerHTML = html;
  morphChildren(el, t.content);
}
const keyOf = (n) => n.nodeType === 1 ? n.getAttribute("data-open") || n.id || "" : "";
function morphChildren(from, to) {
  const next = [...to.childNodes];
  next.forEach((n, i) => {
    let o = from.childNodes[i];
    const k = keyOf(n);
    if (k && o && keyOf(o) !== k) {  // the same row further down: move it up rather than rebuild it
      const m = [...from.children].find(c => keyOf(c) === k);
      if (m) { from.insertBefore(m, o); o = m; }
    }
    if (!o) from.appendChild(n);
    else if (o.nodeType === n.nodeType && o.nodeName === n.nodeName && keyOf(o) === k) morphNode(o, n);
    else from.replaceChild(n, o);
  });
  while (from.childNodes.length > next.length) from.lastChild.remove();
}
function morphNode(o, n) {
  if (o.nodeType !== 1) { if (o.nodeValue !== n.nodeValue) o.nodeValue = n.nodeValue; return; }
  for (const { name, value } of [...n.attributes]) if (o.getAttribute(name) !== value) o.setAttribute(name, value);
  for (const { name } of [...o.attributes]) {
    // a <details> the human opened stays open
    if (!n.hasAttribute(name) && !(name === "open" && o.nodeName === "DETAILS")) o.removeAttribute(name);
  }
  if (o.nodeName === "TEXTAREA" || (o.nodeName === "INPUT" && o === document.activeElement)) return;  // what they type
  morphChildren(o, n);
}

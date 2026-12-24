// Janus dashboard: clicks, the tooltip, fetching state and live updates. Loaded in order by index.html: core, render, docs, decide, live;
// they share one global scope (classic scripts), so a function in one file can call one in another.

// interactions
document.addEventListener("click", async (e) => {
  const tb = e.target.closest("[data-table]");
  if (tb) { const id = tb.dataset.table; tableView.has(id) ? tableView.delete(id) : tableView.add(id); render(); return; }
  const ab = e.target.closest("[data-art]");
  if (ab) { const t = findTask(ab.dataset.k); if (t) openArtifact(t.project_path, t.id, ab.dataset.art); return; }
  const db = e.target.closest("[data-decide]");
  if (db) { const t = findTask(db.dataset.decide); if (t) openDecide(t); return; }
  const ot = e.target.closest("[data-open-task]");
  if (ot) { open.add(ot.dataset.openTask); render();
    document.querySelector(`#projects .row[data-open="${CSS.escape(ot.dataset.openTask)}"]`)?.scrollIntoView({ block: "center", behavior: "smooth" }); return; }
  const hb = e.target.closest("[data-hold]");
  if (hb) { const t = findTask(hb.dataset.hold); if (t) openHold(t); return; }
  const rb = e.target.closest("[data-resume]");
  if (rb) { const t = findTask(rb.dataset.resume); if (t) { rb.disabled = true; resumeTask(t); } return; }
  const gb = e.target.closest("[data-gate-act]");
  if (gb) { const t = findTask(gb.dataset.k); if (t && t.gate) barAct(t, gb.dataset.gateAct); return; }
  if (e.target.closest(".detail")) return;
  const row = e.target.closest("[data-open]");
  if (row) { const k = row.dataset.open; open.has(k) ? open.delete(k) : open.add(k); render(); }
});
$("#proj").addEventListener("change", render);
document.addEventListener("click", (e) => {
  if (!e.target.closest("[data-all-projects]")) return;
  $("#proj").value = ""; render();
});
$("#fin").addEventListener("change", render);

const tip = $("#tip");
document.addEventListener("mousemove", (e) => {
  const el = e.target.closest("[data-tip]");
  if (!el) { tip.style.display = "none"; return; }
  let html = "";
  if (el.dataset.tip === "stage") {
    const t = findTask(el.dataset.k); if (!t) return;
    const s = el.dataset.s, st = liveStages(t)[s], i = STAGES.indexOf(s);
    const gk = (GATES[t.project_path] || {})[s];
    html = `<b>${ROMAN[i]} · ${nameOf(t, s)}${t.stages[s].inherited ? " (from parent)" : ""}</b>
      ${gk === "hard" ? `<div class="k"><span>Gate after this stage</span><span>you decide</span></div>` : ""}
      <div class="k"><span>Agent working</span><span>${dur(st.work)}</span></div>
      <div class="k"><span>Visits</span><span>${st.visits}</span></div>
      <div class="k"><span>Revisions</span><span>${st.revisions}</span></div>
      ${manualIn(t, s).map(m => `<div class="k you"><span>${MANUAL_KIND[m.kind] || m.kind}${m.what ? ": " + esc(m.what.length > 60 ? m.what.slice(0, 59) + "…" : m.what) : ""}</span>
        <span>${m.to ? dur(manualSecs(m)) + (m.outcome && m.outcome !== "done" ? " · " + esc(m.outcome) : "") : "now · " + dur(manualSecs(m))}</span></div>`).join("")}`;
  } else {
    html = `<b>${el.dataset.name}</b>
      <div class="k"><span>Agent working</span><span>${dur(+el.dataset.w)}</span></div>`;
  }
  tip.innerHTML = html; tip.style.display = "block";
  const x = Math.min(e.clientX + 14, innerWidth - tip.offsetWidth - 8);
  tip.style.left = x + "px"; tip.style.top = (e.clientY + 14) + "px";
});

// Deep link: /?project=<path>&task=<T-001>&art=<file> opens that artifact (used by /janus:run).
const deepLink = new URLSearchParams(location.search);

let lastState = "";
async function poll() {
  try {
    const r = await fetch("/api/state"), text = await r.text();
    lastFetch = Date.now();
    if (text === lastState) return;  // nothing changed on the server: the clocks tick on by themselves
    lastState = text; DATA = JSON.parse(text);
    GATES = Object.fromEntries(DATA.projects.map(p => [p.path, p.gates || {}]));
    const sel = $("#proj"), cur = sel.value;
    sel.innerHTML = `<option value="">All projects</option>` +
      DATA.projects.map(p => `<option value="${esc(p.path)}">${esc(p.name)}</option>`).join("");
    sel.value = cur;
    render();
    // the open document changed on disk (an agent is writing it): reload it in place
    if ($("#docs").open && viewer.t) {
      const t = DATA.projects.flatMap(p => p.tasks).find(x => x.project_path === viewer.t.project_path && x.id === viewer.t.id);
      const d = t && (t.docs || []).find(x => x.name === viewer.name);
      if (d && d.mtime !== viewer.mtime) openArtifact(t.project_path, t.id, viewer.name, true);
      else if (t) { viewer.t = t; syncDrawerDecide(); }
    }
  } catch { $("#meta").textContent = "dashboard server unreachable"; }
}

poll().then(() => {
  if (deepLink.get("task") && deepLink.get("art")) {
    openArtifact(deepLink.get("project"), deepLink.get("task"), deepLink.get("art"));
    history.replaceState(null, "", location.pathname);
  }
});
// Live updates: the server pushes "change" the moment a task file changes; the page then refetches.
// The slow interval is only a safety net for when the stream is down (the browser reconnects it).
// Only a visible tab holds the stream. A browser allows about six open connections to one host, and
// every Explain simpler opens another dashboard tab: if hidden tabs kept their streams, the seventh
// tab could not load anything. A tab that becomes visible again reconnects and refetches.
let live = false, pendingPoll = null, events = null;
function schedulePoll() { if (!pendingPoll) pendingPoll = setTimeout(() => { pendingPoll = null; poll(); }, 60); }
function connect() {
  if (events) return;
  events = new EventSource("/api/events");
  events.addEventListener("change", schedulePoll);
  events.onopen = () => { live = true; render(); };
  events.onerror = () => { live = false; render(); };
}
function disconnect() {
  if (!events) return;
  events.close(); events = null; live = false;
}
document.addEventListener("visibilitychange", () => {
  if (document.hidden) disconnect(); else { connect(); poll(); }
});
window.addEventListener("pagehide", disconnect);
window.addEventListener("pageshow", () => { if (!document.hidden) { connect(); poll(); } });  // back from the page cache
if (!document.hidden) connect();
setInterval(() => { if (!document.hidden) poll(); }, 15000);
// The clocks (waiting 47s, updated 3s ago): render() patches the page, so a tick changes only their text
// and the page keeps its focus, hover and open rows, behind an open dialog too.
setInterval(() => { if (lastFetch && !document.hidden) render(); }, 1000);

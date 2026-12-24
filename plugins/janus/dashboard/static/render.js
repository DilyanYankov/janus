// Janus dashboard: the page itself: KPIs, Needs you, the task rows and their details. Loaded in order by index.html: core, render, docs, decide, live;
// they share one global scope (classic scripts), so a function in one file can call one in another.

// Explain simpler was asked and its explanation is not written yet. Picked up by a session, it is an
// agent's turn, not the human's; still pending, nothing happens until a session runs the task.
// A decision made in the dashboard that no session has picked up after a while: nothing acts on it until a
// session's `adlc.py wait` hears it, so the page says so instead of letting it look heard.
const UNHEARD_S = 20;
const UNHEARD_LABELS = { clarify: "Question asked", approve: "Approved", revise: "Sent back for revision", abort: "Aborted", hold: "Put on hold", resume: "Resumed" };
function unheard(t) {
  const pd = t.pending_decision;
  if (!pd || !UNHEARD_LABELS[pd.decision] || FINAL.has(t.status)) return null;
  if ((Date.now() - Date.parse(pd.t)) / 1000 < UNHEARD_S) return null;
  return `${UNHEARD_LABELS[pd.decision]} in the dashboard; no session has picked it up yet. Run /janus:run ${t.id}, or keep a session running`;
}

function explaining(t) {
  if (t.status !== "awaiting-human" || !t.gate) return null;
  const ex = explainState(t);
  if (!ex || ex.ready) return null;
  const pd = t.pending_decision;
  return { picked: !(pd && pd.decision === "explain"), what: nameOf(t, t.gate.stage).toLowerCase() || "document" };
}

// A task whose PR is open waits for the merge. It needs the human when the PR merged (close-out), or
// when checks fail, it conflicts or it was closed (pr.problem); the dashboard server checks it with gh.
function prInfo(t) {
  if (t.status !== "awaiting-merge" || !t.pr) return null;
  const n = (t.pr_url || "").match(/\/pull\/(\d+)/)?.[1];
  const name = n ? `PR #${n}` : "The PR";
  if (t.pr.state === "MERGED") return { merged: true, needsYou: true, name,
    text: `${name} merged`, ask: `${name} merged. A waiting session closes it out; if none is open, run /janus:run ${t.id}.` };
  if (t.pr.problem) return { needsYou: true, name, text: `${name}: ${t.pr.problem}`,
    ask: `${name}: ${t.pr.problem}. A waiting session asks whether to fix it; if none is open, run /janus:run ${t.id}.` };
  const checks = { pass: "checks pass", pending: "checks running", none: "no checks", fail: "checks failed" }[t.pr.checks] || "not checked yet";
  return { needsYou: false, name, text: `${name} · ${checks}${t.pr.mergeable === "MERGEABLE" ? " · mergeable" : ""}` };
}

function statusLabel(t) {
  const you = manualNow(t);
  if (you) return `<span class="status"><span class="dot you" style="background:var(--warning)"></span>${you === "your-turn" ? "Your turn" : "Needs your test"}</span>`;
  const x = explaining(t);
  if (x) return `<span class="status"><span class="dot" style="background:${x.picked ? "var(--series-1)" : "var(--warning)"}"></span>${
    x.picked ? "Agent explaining" : "Explanation not started"}</span>`;
  const map = {
    "working":        ["var(--series-1)", "Agent working"],
    "awaiting-human": ["var(--warning)",  "Needs you"],
    "paused":         ["var(--text-secondary)", "Paused"],
    "on-hold":        ["var(--text-secondary)", "On hold"],
    "blocked":        ["var(--warning)",  "Blocked"],
    "done":           ["var(--good)",     "Done"],
    "split":          ["var(--good)",     "Split into subtasks"],
    "aborted":        ["var(--critical)", "Aborted"],
    "new":            ["var(--axis)",     "New"],
  };
  const [c, l] = map[t.status] || map.new;
  const pr = prInfo(t);
  if (t.status === "awaiting-merge") {
    const [pc, pl] = pr?.merged ? ["var(--good)", "Merged · close-out next"] : pr?.needsYou ? ["var(--warning)", "PR needs you"]
      : ["var(--text-secondary)", "Waiting for merge"];
    return `<span class="status"><span class="dot" style="background:${pc}"></span>${pl}</span>`;
  }
  if (t.status === "on-hold") {
    const you = holdInfo(t)?.needsYou;
    return `<span class="status"><span aria-hidden="true" style="font-size:12px;color:${you ? "var(--warning)" : c};width:8px">⧗</span>${
      you ? "On hold · needs you" : l}</span>`;
  }
  const icon = t.status === "paused"
    ? `<span aria-hidden="true" style="font-size:10px;color:${c};width:8px">❚❚</span>`
    : `<span class="dot" style="background:${c}"></span>`;
  return `<span class="status">${icon}${l}</span>`;
}

function pipeline(t) {
  const cur = STAGES.indexOf(t.stage);
  const segs = STAGES.map((s, i) => {
    let cls = "seg";
    if (t.stages[s].inherited) cls += " inherited";
    else if (t.status === "done" || (i < cur)) cls += " done";
    else if (i === cur) cls += t.status === "aborted" ? " cur-stop"
      : manualNow(t) ? " cur-you"
      : t.status === "paused" ? " cur-paused"
      : t.status === "on-hold" ? " cur-hold"
      : explaining(t)?.picked ? " cur-work"
      : (t.status === "awaiting-human" || t.status === "blocked" || prInfo(t)?.needsYou) ? " cur-wait"
      : t.status === "awaiting-merge" ? " cur-paused"
      : FINAL.has(t.status) ? " done" : " cur-work";
    if (manualIn(t, s).length) cls += " manual";  // a person worked by hand in this stage: marked for good
    const gates = GATES[t.project_path] || {};
    if (i < STAGES.length - 1 && gates[s] === "hard") {
      cls += " gate";
      if (t.status === "done" || i < cur) cls += " passed";
    }
    return `<div class="${cls}" data-tip="stage" data-k="${esc(key(t))}" data-s="${s}"></div>`;
  }).join("");
  const labels = SHORT.map((l, i) => `<span class="${i === cur && !FINAL.has(t.status) ? "on" : ""}">${shortOf(t, i)}</span>`).join("");
  return `<div><div class="pipe">${segs}</div><div class="pipe-labels">${labels}</div></div>`;
}

// The agents' time only: the time a stage waits on the human is recorded (state.json) but not shown.
function stageTimeChart(stages, id, caption, t) {
  const rows = STAGES.map((s, i) => ({ s, name: nameOf(t, s), w: stages[s].work }));
  const max = Math.max(1, ...rows.map(r => r.w));
  const legend = `<div class="legend"><span><i style="background:var(--series-1)"></i>Agent working</span>
    <button class="tbl" data-table="${esc(id)}">${tableView.has(id) ? "Chart" : "Table"}</button></div>`;
  if (tableView.has(id)) {
    return legend + `<table class="data"><caption class="muted" style="text-align:left">${esc(caption)}</caption>
      <tr><th>Stage</th><th>Agent working</th></tr>` +
      rows.map(r => `<tr><td>${r.name}</td><td>${dur(r.w)}</td></tr>`).join("") + `</table>`;
  }
  return legend + `<div class="bars" role="img" aria-label="${esc(caption)}">` + rows.map(r => `<div class="lab">${r.name}</div>
      <div class="track" data-tip="bar" data-name="${r.name}" data-w="${r.w}">
        ${r.w > 0 ? `<div class="fill w" style="width:${r.w / max * 100}%"></div>` : ""}
      </div>
      <div class="val">${r.w > 0 ? dur(r.w) : '<span class="muted">–</span>'}</div>`).join("") + `</div>`;
}

function detail(t) {
  const { work, st } = totals(t);
  const m = t.metrics || {};
  const review = m.review_findings != null ? `${m.review_fixed ?? 0} fixed of ${m.review_findings}` : "–";
  const decisions = (t.decisions || []).slice().reverse().map(d =>
    `<li><span class="when">${new Date(d.t).toLocaleString([], {month:"short", day:"numeric", hour:"2-digit", minute:"2-digit"})}</span>
     <span><b>${esc(d.decision)}</b> · ${esc(d.stage)}${d.by === "dashboard" ? ` · <span class="muted">in the dashboard</span>` : ""}${d.note ? ` · <span class="muted">${esc(d.note)}</span>` : ""}${(d.answers || []).length
       ? ` · <span class="muted">${esc(d.answers.map(a => a.id + ": " + [].concat(a.answer).join(", ")).join("; "))}</span>` : ""}</span></li>`).join("")
     || `<li class="muted">No gate decisions yet</li>`;
  const arts = (t.docs || []).map(d =>
    `<button data-art="${esc(d.name)}" data-k="${esc(key(t))}"><span class="doc-l">${esc(d.label)}</span>
      ${d.summary ? `<span class="doc-s">${chip(d.summary, d.tone)}</span>` : ""}</button>`).join("") || `<span class="muted">none yet</span>`;
  const held = holdTime(t);
  return `<div class="detail">${gateBar(t)}${holdBar(t)}
    <div>
      <h3>Time per stage</h3>
      ${stageTimeChart(st, key(t), `Time per stage for ${nameOfTask(t)}`, t)}
      <h3>Documents</h3><div class="docs-strip">${arts}</div>
    </div>
    <div>
      <h3>Metrics</h3>
      <dl class="facts">
        <dt>Agent time</dt><dd>${dur(work)}</dd>
        ${held > 0 ? `<dt>On hold</dt><dd>${dur(held)}</dd>` : ""}
        <dt>Cost</dt><dd${t.tokens ? ` title="${esc(costTip(currencyOf(t), tokenTip(t.tokens)))}"` : ""}>${t.tokens ? `${money(t.tokens.usd, currencyOf(t), t.tokens.unpriced)} · <span class="muted">${tok(t.tokens.new)} new tokens, ${tok(t.tokens.cache_read)} cached, ${t.tokens.runs} agent run${t.tokens.runs === 1 ? "" : "s"}</span>` : '<span class="muted">none recorded</span>'}</dd>
        ${(t.manual || []).length ? `<dt>By hand</dt><dd>${t.manual.map(m => `<span title="${esc(m.what)}">${MANUAL_KIND[m.kind] || m.kind} at ${esc(nameOf(t, m.stage) || "intake")} · ${dur(manualSecs(m))}${m.to ? (m.outcome && m.outcome !== "done" ? ` · ${esc(m.outcome)}` : "") : " so far"}</span>`).join("<br>")}</dd>` : ""}
        <dt>Implementation loops</dt><dd>${t.impl_loops}</dd>
        <dt>Test runs</dt><dd>${t.test_runs} (${t.test_failures} failed)</dd>
        <dt>Revisions</dt><dd>${revisions(t)}</dd>
        <dt>Review findings</dt><dd>${review}</dd>
        ${t.branch ? `<dt>Branch</dt><dd>${esc(t.branch)}</dd>` : ""}
        ${t.pr_url ? `<dt>Pull request</dt><dd><a href="${esc(t.pr_url)}" target="_blank" rel="noopener">${esc(t.pr_url.replace(/^https:\/\/github.com\//, ""))}</a></dd>` : ""}
        ${labelOf(t) ? `<dt>Source</dt><dd>${t.source.url ? `<a href="${esc(t.source.url)}" target="_blank" rel="noopener">${esc(labelOf(t))}</a>` : esc(labelOf(t))} · <span class="muted">Janus id ${esc(t.id)}</span></dd>` : ""}
        ${t.parent ? `<dt>Parent</dt><dd>${esc(nameOfId(t, t.parent))}</dd>` : ""}
        ${t.children?.length ? `<dt>Subtasks</dt><dd>${t.children.map(c => esc(nameOfId(t, c))).join(", ")}</dd>` : ""}
      </dl>
      ${tokensByStage(t)}${tokensByAgent(t)}
      <h3>Gate decisions</h3><ul class="timeline">${decisions}</ul>
    </div>
  </div>`;
}

// ---- on hold ----
// The human holds a task: it depends on another task, needs a test only a human can do, or waits for
// another reason. No agent works on it and it asks nothing until Resume. A human test is waiting on
// the human, and so is a dependency that has finished: both are listed under Needs you.
function holdInfo(t) {
  if (t.status !== "on-hold" || !t.hold) return null;
  const h = t.hold;
  if (h.kind === "task") {
    const dep = taskById(t, h.on), on = dep ? nameOfTask(dep) : h.on;
    const ready = !!dep && FINAL.has(dep.status);
    const where = !dep ? on : ready ? `${on} is ${dep.status}` : `${on} (${nameOf(dep, dep.stage) || "not started"})`;
    return { text: ready ? `${where}: ready to resume` : `Waiting on ${where}`, note: h.note, ready, needsYou: ready, h };
  }
  if (h.kind === "human-test") return { text: "Needs your test", note: h.note, ready: false, needsYou: true, h };
  return { text: "On hold", note: h.note, ready: false, needsYou: false, h };
}
function holdBar(t) {
  if (FINAL.has(t.status)) return "";
  const h = holdInfo(t);
  if (!h) return `<div class="hold-bar"><span class="hq muted">Depends on another task, or needs a test only you can do?</span>
    <button type="button" data-hold="${esc(key(t))}">Put on hold</button></div>`;
  const back = h.h.prev?.status === "awaiting-human" ? "its gate opens again" : "a session continues it from the start of its stage";
  return `<div class="hold-bar held${h.needsYou ? " you" : ""}"><div class="hq">On hold: ${esc(h.text)}${h.note ? ` <span style="font-weight:400">· ${esc(h.note)}</span>` : ""}
      <small>Since ${ago(h.h.t)}, ${h.h.by === "dashboard" ? "from the dashboard" : "from the session"}. No agent works on it until you resume it; then ${back}.</small></div>
    <button type="button" class="${h.needsYou ? "primary" : ""}" data-resume="${esc(key(t))}">Resume</button></div>`;
}
function holdTime(t) {
  const st = liveStages(t);
  return STAGES.reduce((n, s) => n + (st[s].hold || 0), 0);
}

let holding = null;  // the task the hold dialog is for
function openHold(t) {
  holding = t;
  const others = DATA.projects.flatMap(p => p.tasks)
    .filter(x => x.project_path === t.project_path && x.id !== t.id && !FINAL.has(x.status));
  $("#hold-form").innerHTML = `
    <div class="who">${esc(t.project)} · ${esc(fullName(t))} · ${esc(nameOf(t, t.stage))} · ${esc(t.title)}</div>
    ${t.gist ? `<div class="gist-block">${esc(t.gist)}</div>` : ""}
    <div class="ques">Put ${esc(nameOfTask(t))} on hold</div>
    <div class="hint" style="margin:0">No agent works on it and it asks you nothing until you resume it. ${t.status === "working"
      ? "The agent working on it now may finish, but nothing more starts." : t.status === "awaiting-human" ? "Its open gate waits, and opens again when you resume." : ""}</div>
    <fieldset class="hold-kinds"><legend class="hint" style="margin-bottom:4px">Why</legend>
      <label><input type="radio" name="hk" value="task" ${others.length ? "checked" : "disabled"}><span>It depends on another task
        <small>${others.length ? "It waits until that task is done; then it shows up under Needs you, ready to resume." : "No other task in flight in this project."}</small>
        ${others.length ? `<select id="hold-on" aria-label="The task it waits on">${others.map(x =>
          `<option value="${esc(x.id)}">${esc(nameOfTask(x))} · ${esc(x.title)}</option>`).join("")}</select>` : ""}</span></label>
      <label><input type="radio" name="hk" value="human-test" ${others.length ? "" : "checked"}><span>It needs a test only I can do
        <small>Listed under Needs you until you resume it. Say what to test below.</small></span></label>
      <label><input type="radio" name="hk" value="other"><span>Something else<small>Say why below.</small></span></label>
    </fieldset>
    <div><textarea id="hold-note" placeholder="What to test, or why (optional when it depends on a task)"></textarea></div>
    <div class="result" id="hold-result" hidden></div>
    <div class="acts"><button type="button" class="primary" data-hold-go>Put on hold</button>
      <span class="spacer"></span><button type="submit" value="cancel">Cancel</button></div>`;
  $("#hold").showModal();
  ($("#hold-on") || $("#hold-note")).focus();
}
$("#hold-form").addEventListener("change", (e) => {
  if (e.target.id === "hold-on") $("#hold-form input[value=task]").checked = true;
});
$("#hold-form").addEventListener("click", async (e) => {
  if (!e.target.closest("[data-hold-go]") || !holding) return;
  const kind = $("#hold-form input[name=hk]:checked")?.value, note = $("#hold-note").value.trim(), out = $("#hold-result");
  const show = (msg) => { out.hidden = false; out.className = "result err"; out.textContent = msg; };
  if (kind !== "task" && !note) { show(kind === "human-test" ? "Say what to test." : "Say why it is on hold."); $("#hold-note").focus(); return; }
  const btn = e.target.closest("button"); btn.disabled = true;
  try {
    await post("/api/hold", { project: holding.project_path, id: holding.id, kind, on: kind === "task" ? $("#hold-on").value : "", note });
    const id = holding.id; holding = null; $("#hold").close();
    toast(`${id}: on hold. No agent works on it until you resume it.`, true);
    poll();
  } catch (err) { show(err.message); btn.disabled = false; }
});
async function resumeTask(t) {
  const gate = t.hold?.prev?.status === "awaiting-human";
  try {
    await post("/api/release", { project: t.project_path, id: t.id });
    toast(`${nameOfTask(t)}: resumed. ` + (gate ? "Its gate is open again." : `A session running it picks it up; if none is, run /janus:run ${t.id}.`), true);
    poll();
  } catch (err) { toast(`${nameOfTask(t)}: ${err.message}`, false); }
}

function statusSub(t, inStage) {
  if (FINAL.has(t.status)) return ago(t.finished_at);
  if (!t.stage) return "";
  const stage = nameOf(t, t.stage);
  if (t.status === "paused") return `${stage} · ${esc(t.paused_reason || "paused")} ${ago(t.paused_at)}`;
  const h = holdInfo(t);
  if (h) return `${stage} · ${esc(h.text)}${h.note ? ": " + esc(h.note) : ""}`;
  const pr = prInfo(t);
  if (pr) return `${esc(pr.text)} · ${dur(inStage)}`;
  return `${stage} · ${dur(inStage)}`;
}

// Tokens: "new" (input, cache writes, output) drive the cost; cache reads cost about a tenth as much,
// so they are shown apart and smaller. Agent runs count on their task; the sessions that drove the
// tasks serve all of them, so they are shown per project.
// Cost: priced in USD at Claude API list prices when recorded (adlc.py), shown in the project's currency.
const DEFAULT_CURRENCY = { code: "EUR", per_usd: 0.934, as_of: "" };
function currencyOf(t) {
  return DATA.projects.find(p => p.path === t.project_path)?.currency || DEFAULT_CURRENCY;
}
function money(usd, cur, unpriced) {
  const v = (usd || 0) * cur.per_usd;
  const f = n => new Intl.NumberFormat(undefined, { style: "currency", currency: cur.code,
    maximumFractionDigits: n >= 100 ? 0 : 2, minimumFractionDigits: n >= 100 ? 0 : 2 }).format(n);
  return (unpriced ? "≥ " : "") + (v > 0 && v < 0.01 ? "< " + f(0.01) : f(v));
}
function costTip(cur, extra) {
  return `Cost at Claude API list prices, in ${cur.code} at 1 USD = ${cur.per_usd} ${cur.code}${cur.as_of ? ` (${cur.as_of})` : ""}. `
    + `On a Claude subscription you are not billed per token: this is what the same use would cost on the API.`
    + (extra ? " " + extra : "");
}
function tokenTip(k) {
  return `${k.new.toLocaleString()} new tokens (input, cache writes, output) and ${k.cache_read.toLocaleString()} cache reads.`
    + (k.unpriced ? ` ${k.unpriced.toLocaleString()} tokens are from a model without a known price, so the cost is a lower bound.` : "");
}
function tok(n) {
  return n >= 1e6 ? (n / 1e6).toFixed(n >= 1e7 ? 0 : 1) + "M" : n >= 1e3 ? Math.round(n / 1e3) + "k" : String(n || 0);
}
function tokenCell(t) {
  const k = t.tokens, cur = currencyOf(t);
  return k ? `<div class="num" title="${esc(costTip(cur, tokenTip(k)))}">${money(k.usd, cur, k.unpriced)}<small>${tok(k.new)} tokens</small></div>`
           : `<div class="num"><span class="muted">–</span><small>cost</small></div>`;
}
function tokensByStage(t) {
  const k = t.tokens, cur = currencyOf(t);
  if (!k) return "";
  const rows = [...STAGES, "other"].filter(s => k.by_stage[s]).map(s => {
    const b = k.by_stage[s];
    return `<dt>${STAGES.includes(s) ? nameOf(t, s) : "Other"}</dt>
      <dd>${money(b.usd, cur)} · <span class="muted">${tok(b.new)} new · ${tok(b.cache_read)} cached · ${b.runs} run${b.runs === 1 ? "" : "s"}</span></dd>`;
  }).join("");
  return `<h3>Cost per stage</h3><dl class="facts">${rows}</dl>`;
}

// Each Janus agent's cost and the model it ran on (models.<agent> in the project config picks it).
const AGENT_ORDER = ["analyst", "planner", "implementer", "author", "tester", "reviewer", "explainer", "writer"];
function tokensByAgent(t) {
  const k = t.tokens, cur = currencyOf(t), by = k?.by_agent;
  if (!by || !Object.keys(by).length) return "";
  const names = Object.keys(by).sort((a, b) => (AGENT_ORDER.indexOf(a) + 1 || 99) - (AGENT_ORDER.indexOf(b) + 1 || 99));
  const model = m => m.replace(/^claude-/, "").replace(/-(\d+)-(\d+)$/, " $1.$2").replace(/-(\d+)$/, " $1");
  const rows = names.map(a => {
    const b = by[a], ms = (b.models || []).map(model).join(", ");
    return `<dt>${esc(a[0].toUpperCase() + a.slice(1))}</dt>
      <dd>${money(b.usd, cur)}${ms ? ` · ${esc(ms)}` : ""} · <span class="muted">${tok(b.new)} new · ${b.runs} run${b.runs === 1 ? "" : "s"}</span></dd>`;
  }).join("");
  return `<h3>Cost per agent</h3><dl class="facts">${rows}</dl>`;
}

// What the task is about, in a sentence from its analysis: for the human coming back to it
const gistLine = (t) => t.gist ? `<div class="gist" title="${esc(t.gist)}">${esc(t.gist)}</div>` : "";

function taskRow(t) {
  const { work, wait, st } = totals(t);
  const inStage = t.stage ? st[t.stage].work + st[t.stage].wait : 0;
  const x = explaining(t);
  const sub = unheard(t) || (x ? (x.picked ? `Writing a simpler explanation of the ${x.what}`
                            : `Simpler explanation asked; no session has picked it up. Run /janus:run ${t.id}`)
            : t.status === "awaiting-human" && t.gate?.question ? "Waiting on you: " + t.gate.question
            : t.summary || (t.parent ? `Subtask of ${nameOfId(t, t.parent)}`
              : labelOf(t) ? "" : t.source?.ref || ""));
  const isOpen = open.has(key(t));
  return `<div class="row" data-open="${esc(key(t))}" aria-expanded="${isOpen}">
      <span class="id">${labelOf(t) ? `<b>${esc(labelOf(t))}</b><small>${esc(t.id)}</small>` : esc(t.id)}</span>
      <div style="min-width:0"><div class="title">${KIND_LABEL[t.kind] ? `<span class="chip kind">${KIND_LABEL[t.kind]}</span>` : ""}${t.type ? `<span class="chip">${esc(t.type)}</span>` : ""}${esc(t.title)}</div>
        ${gistLine(t)}<div class="sub">${esc(sub)}</div></div>
      ${pipeline(t)}
      <div>${statusLabel(t)}<div class="sub">${statusSub(t, inStage)}</div></div>
      <div class="num">${t.impl_loops}<small>loops</small></div>
      ${tokenCell(t)}
      <div class="num">${dur(work)}<small>agents</small></div>
    </div>${isOpen ? detail(t) : ""}`;
}

function sessionNote(p) {
  const k = p.session_tokens;
  if (!k) return "";
  const calls = k.calls ? ` Model calls: ${k.calls}, each reading ${tok(k.avg_context)} tokens of context on average: the session's cost grows with both.` : "";
  const tip = costTip(p.currency || DEFAULT_CURRENCY, `The sessions that ran /janus:run here (${k.sessions}). They serve every task at once, so they are not counted on any one task. ` + tokenTip(k) + calls);
  return `<span class="h2-note muted" title="${esc(tip)}">Sessions: ${money(k.usd, p.currency || DEFAULT_CURRENCY, k.unpriced)} · ${tok(k.new)} new tokens · ${tok(k.cache_read)} cached${k.calls ? ` · ${k.calls} calls` : ""}</span>`;
}

function visibleTasks() {
  const pf = $("#proj").value, fin = $("#fin").checked;
  return DATA.projects.filter(p => !pf || p.path === pf)
    .map(p => ({ ...p, tasks: p.tasks.filter(t => fin || !FINAL.has(t.status)) }));
}

// Gates waiting in projects the picker hides: said, so none is missed, with a way to see them
const elsewhereNote = (n) => n ? `<div class="elsewhere muted">${n} more waiting on you in other projects · <button class="link" data-all-projects>Show all projects</button></div>` : "";

// The logo's doors stand open while a gate waits on you, in the header, the bar and the tab icon.
let markShown = "#jmark";
function setMark(id) {
  if (id === markShown) return id;
  markShown = id;
  $("#brand-mark").setAttribute("href", id);
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">${$(id).innerHTML}</svg>`.replaceAll("currentColor", "#8a6a3a");
  document.querySelector('link[rel="icon"]').href = "data:image/svg+xml," + encodeURIComponent(svg);
  return id;
}

const needsYou = (t) => !FINAL.has(t.status) && (((t.status === "awaiting-human" || t.status === "blocked") && !explaining(t)?.picked)
  || holdInfo(t)?.needsYou || prInfo(t)?.needsYou);

function render() {
  // everything below follows the project picker; only the logo and the note on other projects look at all of them
  const pf = $("#proj").value;
  const all = DATA.projects.filter(p => !pf || p.path === pf).flatMap(p => p.tasks);
  const inflight = all.filter(t => !FINAL.has(t.status));
  const needs = inflight.filter(needsYou).sort((a, b) => Date.parse(a.since) - Date.parse(b.since));
  const elsewhere = pf ? DATA.projects.filter(p => p.path !== pf).flatMap(p => p.tasks).filter(needsYou).length : 0;
  const paused = inflight.filter(t => t.status === "paused").length;
  const onHold = inflight.filter(t => t.status === "on-hold").length;
  const mark = setMark(needs.length || elsewhere ? "#jmark-open" : "#jmark");  // the tab icon calls you to any open gate
  const weekAgo = Date.now() - 7 * 86400e3;
  const finished = all.filter(t => t.status === "done" && !(t.children || []).length);  // split parents carry no work of their own
  const doneWeek = finished.filter(t => Date.parse(t.finished_at) >= weekAgo);
  // loops and cycle time describe code work: documents and research would skew them
  const code = finished.filter(t => (t.kind || "code") === "code");
  const avgLoops = code.length ? (code.reduce((n, t) => n + t.impl_loops, 0) / code.length).toFixed(1) : "–";
  const cycles = code.map(t => (Date.parse(t.finished_at) - Date.parse(t.created_at)) / 1000).sort((a, b) => a - b);
  const median = cycles.length ? dur(cycles[Math.floor(cycles.length / 2)]) : "–";
  // median cost per finished task, in the currency of the projects shown (if they share one)
  const priced = finished.filter(t => t.tokens);
  const curs = [...new Set(priced.map(t => currencyOf(t).code))];
  const costs = priced.map(t => t.tokens.usd * currencyOf(t).per_usd).sort((a, b) => a - b);
  const medianCost = costs.length && curs.length === 1
    ? money(costs[Math.floor(costs.length / 2)] / currencyOf(priced[0]).per_usd, currencyOf(priced[0])) : "–";

  patch($("#meta"), (live ? `<span class="live"><span class="dot" style="background:var(--good)"></span>live</span> · ` : "") +
    `${DATA.projects.length} project${DATA.projects.length === 1 ? "" : "s"} · updated ${ago(new Date(lastFetch).toISOString())}`);
  const oldestWait = needs.length ? dur((Date.now() - Date.parse(needs[0].since)) / 1000) : "–";
  patch($("#kpis"), `
    <div class="face back"><h3>◂ Looking back</h3><div class="tiles">
      <div class="kpi" title="Code tasks only"><div class="l">Median cycle time</div><div class="v">${median}</div></div>
      <div class="kpi" title="Code tasks only"><div class="l">Avg implementation loops</div><div class="v">${avgLoops}</div></div>
      <div class="kpi" title="${esc(costTip(priced.length ? currencyOf(priced[0]) : DEFAULT_CURRENCY, "Agent runs only; the sessions are shown per project."))}"><div class="l">Median cost per task</div><div class="v">${medianCost}</div></div>
      <div class="kpi"><div class="l">Done, last 7 days</div><div class="v">${doneWeek.length}</div></div>
    </div></div>
    <div class="axis" aria-hidden="true"><svg><use href="${mark}"/></svg><span>JANVS</span></div>
    <div class="face ahead"><h3>Looking ahead ▸</h3><div class="tiles">
      <div class="kpi attn"><div class="l">Needs you</div><div class="v">${needs.length}${needs.length ? `<span class="badge warn" aria-hidden="true">!</span>` : ""}</div></div>
      <div class="kpi"><div class="l">In flight</div><div class="v">${inflight.length}${paused || onHold ? `<small>${[paused && `${paused} paused`, onHold && `${onHold} on hold`].filter(Boolean).join(" · ")}</small>` : ""}</div></div>
      <div class="kpi"><div class="l">Longest wait</div><div class="v">${oldestWait}</div></div>
    </div></div>`);

  // The Temple of Janus: its doors stood open in war and were closed in peace.
  patch($("#needs"), !needs.length
    ? (inflight.length ? `<div class="card closed" style="margin-top:16px"><svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M4 21V9a8 8 0 0 1 16 0v12h-2V9a6 6 0 0 0-5-5.9V21h-2V3.1A6 6 0 0 0 6 9v12z"/></svg>
        <span><b style="font-family:var(--display);letter-spacing:.04em">The gates are closed.</b> Nothing is waiting on you${pf ? " here" : ""}; the agents are at work.</span></div>` : "")
      + explainingNote(inflight) + elsewhereNote(elsewhere)
    : `<h2>Needs you · the gates are open</h2>` + elsewhereNote(elsewhere) + `<div class="card list needs">` + needs.map(t =>
    `<div class="row" data-open="${esc(key(t))}">
      <span class="badge warn" aria-label="${holdInfo(t) ? "Waiting on you to resume it" : "Needs your decision"}">!</span>
      <div style="min-width:0"><div class="title">${esc(t.title)}</div>${gistLine(t)}<div class="sub">${esc(t.project)} · ${esc(fullName(t))} · ${nameOf(t, t.stage)} ${t.gate?.kind ? "(" + esc(gateKind(t.gate.kind)) + ")" : ""}</div></div>
      <div class="q">${prInfo(t) ? esc(prInfo(t).ask)
        : holdInfo(t) ? `On hold: ${esc(holdInfo(t).text)}${holdInfo(t).note ? " · " + esc(holdInfo(t).note) : ""}`
        : explaining(t) ? `Simpler explanation asked; no session has picked it up. Run <code>/janus:run ${esc(t.id)}</code>`
        : esc(t.gate?.question || "Run /janus:run " + t.id + " to continue")}${t.gate && explainState(t)?.ready
        ? ` <button class="chosen-link" data-art="${esc(explainState(t).name)}" data-k="${esc(key(t))}">✓ Simpler explanation ready</button>` : ""}</div>
      <div class="num">${dur((Date.now() - Date.parse(t.since)) / 1000)}<small>${holdInfo(t) ? "on hold" : "waiting"}</small></div>
      ${prInfo(t) ? `<a class="pr-btn" href="${esc(t.pr_url)}" target="_blank" rel="noopener">Open PR</a>`
        : holdInfo(t) ? `<button class="resume-btn primary" data-resume="${esc(key(t))}">Resume</button>`
        : t.gate ? `<button class="decide-btn" data-decide="${esc(key(t))}">Decide</button>` : "<span></span>"}
    </div>`).join("") + `</div>` + explainingNote(inflight));

  const vis = visibleTasks();
  const anyTasks = vis.some(p => p.tasks.length);
  patch($("#projects"), !DATA.projects.length
    ? `<div class="card empty">No projects registered yet. In a repo, run <code>/janus:run</code> to set one up.</div>`
    : !anyTasks ? `<div class="card empty">No ${$("#fin").checked ? "" : "in-flight "}tasks. Drop a task file into <code>.adlc/inbox/</code> and run <code>/janus:run</code>.</div>`
    : vis.filter(p => p.tasks.length).map(p => `<h2>${esc(p.name)}${p.missing ? ' <span class="muted">(folder missing)</span>' : ""}${sessionNote(p)}</h2>
        <div class="colhead"><span>ID</span><span>Task</span><span>Pipeline</span><span>Status</span><span class="r">Loops</span><span class="r">Cost</span><span class="r">Agent time</span></div>
        <div class="card list">${p.tasks.map(taskRow).join("")}</div>`).join(""));

  if (code.length) {
    const avg = {};
    for (const s of STAGES) avg[s] = {
      work: code.reduce((n, t) => n + t.stages[s].work, 0) / code.length };
    patch($("#agg"), `<h2>Across finished code tasks (${code.length})</h2>
      <div class="card" style="padding:16px; max-width:640px">
        <div class="muted" style="font-size:12px; margin-bottom:8px">Average time per stage</div>
        ${stageTimeChart(avg, "agg", "Average time per stage across finished tasks")}</div>`);
  } else patch($("#agg"), "");
  if ($("#docs").open) syncDrawerDecide();
  syncClarifications();
}

// Under Needs you: the gates whose explanation an agent is writing, so they do not seem to have gone.
function explainingNote(inflight) {
  const xs = inflight.filter(t => explaining(t)?.picked);
  if (!xs.length) return "";
  return `<div class="explaining-note"><span class="dot" style="background:var(--series-1)"></span>Writing simpler explanations: ${
    xs.map(t => `<button data-open-task="${esc(key(t))}">${esc(t.id)} ${esc(nameOf(t, t.gate.stage))}</button>`).join(" ")}
    <span class="muted">· each comes back here when it is written</span></div>`;
}

function findTask(k) { return DATA.projects.flatMap(p => p.tasks).find(t => key(t) === k); }

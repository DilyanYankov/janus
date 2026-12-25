// Janus dashboard: answering gates: the gate bar, the decision dialog, toasts and writes to the server. Loaded in order by index.html: core, render, docs, decide, live;
// they share one global scope (classic scripts), so a function in one file can call one in another.

// ---- gate decisions ----
const GATE_ACTIONS = {  // [decision, label, style] per gate kind, in the order the session offers them
  hard: [["approve", "Approve", "primary"], ["explain", "Explain simpler", ""], ["revise", "Revise", ""], ["abort", "Abort", "danger"]],
  light: [["approve", "Continue", "primary"], ["abort", "Abort", "danger"]],
  escalation: [["approve", "Continue", "primary"], ["revise", "Revise", ""], ["abort", "Abort", "danger"]],
  "your-turn": [["approve", "Done", "primary"], ["revise", "Can't do it", ""], ["abort", "Abort", "danger"]],
};
// "hard gate", or for steps only the human can do, "your turn"
const gateKind = (k) => k === "your-turn" ? "your turn" : `${k} gate`;
const ANSWERED = { "your-turn": { approve: "done: the check passed, and the session continues.", revise: "handed back to the session with your reason." } };
const NOTE_HINT = {
  hard: "For Revise: what should change (required). For Approve: your answers to the follow-ups (the plan's decisions, open questions, which findings to fix). Any you leave out take the recommended option.",
  light: "Optional note.",
  escalation: "For Revise: what should change (required). For Continue: anything the agents should know.",
  "your-turn": "For Can't do it: what stopped you (required). For Done: anything the agents should know. Done runs the task's check first.",
};
let deciding = null;  // the task the dialog is answering

// The open gate with its answers as buttons. Each opens the decision dialog on that answer: Approve
// lands on the follow-up questions, Revise on the feedback box, Abort armed for its confirming click.
// Explain simpler is chosen once per gate. Then its button reports progress instead: requested while the
// session writes the explanation, and a link to it once the explanation is newer than the request.
function explainState(t) {
  const g = t.gate;
  if (!g || !g.explained_at) return null;
  const name = `${g.stage}-explained.md`, doc = (t.docs || []).find(d => d.name === name);
  return { name, ready: !!doc && doc.mtime * 1000 >= Date.parse(g.explained_at),
           why: g.auto_explained ? `Written for every ${g.stage} gate (explain.${g.stage}: auto)` : "Explain simpler was chosen at this gate" };
}
function actionButton(t, d, label, cls, attr) {
  const ex = d === "explain" && explainState(t);
  if (!ex) return `<button type="button" class="${cls}" ${attr}>${label}</button>`;
  if (!ex.ready) return `<button type="button" class="chosen" disabled title="${esc(ex.why)}">${t.gate.auto_explained ? "Writing the simpler explanation…" : "Explanation requested…"}</button>`;
  return `<button type="button" class="chosen" ${attr.includes("data-act") ? `data-read="${esc(ex.name)}"` : `data-art="${esc(ex.name)}" data-k="${esc(key(t))}"`}
    title="${esc(ex.why)}">✓ Read the simpler explanation</button>`;
}

// Gate-bar state that has to survive the page re-rendering every second: an Abort armed for its
// confirming click, and answers on their way to the server.
let barArmed = null;             // {sig, until}
const barSending = new Set();    // gate signatures
const gateSig = (t) => key(t) + "|" + t.gate.opened;
const isArmed = (t) => barArmed && barArmed.sig === gateSig(t) && Date.now() < barArmed.until;

function gateBar(t) {
  if (!(t && t.status === "awaiting-human" && t.gate)) return "";
  const g = t.gate, kind = GATE_ACTIONS[g.kind] ? g.kind : "hard", n = (g.followups || []).length;
  const busy = barSending.has(gateSig(t)) ? "disabled" : "";
  return `<div class="gate-bar"><div class="gq">${g.kind === "your-turn" ? "Your turn: " : ""}${esc(g.question || "Waiting on you")}
      <small>${esc(nameOfTask(t))} · ${esc(nameOf(t, g.stage) || g.stage)} (${esc(gateKind(g.kind))})${n ? ` · <button type="button" class="link" data-gate-act="questions" data-k="${esc(key(t))}">${n} question${n > 1 ? "s" : ""}: read and ask about them</button>` : ""}${clarStatus(t)}</small></div>
    ${GATE_ACTIONS[kind].map(([d, label, cls]) => {
      const armed = d === "abort" && isArmed(t);
      return actionButton(t, d, armed ? `Abort ${esc(nameOfTask(t))}: click again` : label, cls + (armed ? " armed" : ""),
        `data-gate-act="${d}" data-k="${esc(key(t))}" ${busy}`);
    }).join("")}</div>`;
}

// A bar button answers at once when nothing more is needed: Explain simpler, and Approve or Continue at
// a gate without follow-up questions. Abort takes a second click on the same button. Revise (feedback)
// and Approve with follow-up questions open the decision dialog.
async function barAct(t, act) {
  const sig = gateSig(t);
  if (barSending.has(sig)) return;
  if (act === "questions") { openDecide(t, "questions"); return; }
  if (act === "revise" || (act === "approve" && (t.gate.followups || []).length)) { openDecide(t, act); return; }
  if (act === "abort" && !isArmed(t)) {
    barArmed = { sig, until: Date.now() + 5000 };
    refreshBars(); setTimeout(refreshBars, 5100);
    return;
  }
  barArmed = null; barSending.add(sig); refreshBars();
  try {
    await sendDecision(t, act);
    toast(`${t.id}: ` + (act === "explain" ? "asked for a simpler explanation. \"✓ Simpler explanation ready\" appears when it is written."
      : act === "abort" ? "aborted." : ANSWERED[t.gate.kind]?.[act] || (t.gate.kind === "hard" ? "approved." : "continuing.")) , true);
    await poll();
  } catch (err) {
    if (!err.message.startsWith("Not done yet:")) toast(`${nameOfTask(t)}: ${err.message}`, false);
    else {  // a failed check: its output stays in view in the dialog, where Done can be tried again
      openDecide(t, act);
      const out = $("#decide-result");
      out.hidden = false; out.className = "result err"; out.textContent = err.message;
    }
  }
  finally { barSending.delete(sig); refreshBars(); }
}
function refreshBars() { syncDrawerDecide(); render(); }

let toastTimer = null;
function toast(msg, ok) {
  const el = $("#toast");
  el.textContent = msg; el.className = ok ? "ok" : "err"; el.hidden = false;
  if ($("#docs").open && !$("#docs").contains(el)) $("#docs").append(el);  // above the drawer, which sits in the top layer
  else if (!$("#docs").open && el.parentElement !== $(".viz-root")) $(".viz-root").append(el);  // keeps the page's font and colours
  clearTimeout(toastTimer); toastTimer = setTimeout(() => { el.hidden = true; }, ok ? 4000 : 8000);
}

// The one place answers are sent: the bar and the dialog both use it.
async function sendDecision(t, decision, { note = "", answers } = {}) {
  return post("/api/decide", { project: t.project_path, id: t.id, decision, note, answers, opened: t.gate.opened });
}
async function post(path, data) {  // the dashboard's writes: answers, holds and resumes
  const r = await fetch(path, { method: "POST",
    headers: { "Content-Type": "application/json", "X-Janus-Token": TOKEN }, body: JSON.stringify(data) });
  const body = await r.json().catch(() => ({}));
  if (r.status === 403) throw new Error("The dashboard server restarted since this page loaded. Reload the page, then try again.");
  if (!r.ok) throw new Error(body.error || `failed (${r.status})`);
  return body;
}
// The drawer's copy of the gate bar, kept in step with the page's on every render. patch() leaves an
// armed Abort, a focused button and a sending state as they are, so it needs no guard of its own.
function syncDrawerDecide() {
  const t = viewer.t && findTask(key(viewer.t));
  patch($("#docs-gate"), t ? gateBar(t) || answeredBar(t) : "");
}

// Questions the human asked at this gate (decide clarify) and the agent's answers (clarify-<n>.md, via the server)
const gateClars = (t, about) => (t.clarifications || []).filter(c => t.gate && c.stage === t.gate.stage
  && Date.parse(c.t) >= Date.parse(t.gate.opened) && (about === undefined || (c.about || "") === about));
function clarStatus(t) {
  const cs = gateClars(t), ready = cs.filter(c => c.answer).length;
  return !cs.length ? "" : ` · ${cs.length} asked${ready < cs.length ? `, ${cs.length - ready} waiting for an answer` : ready ? ", answered" : ""}`;
}
function clarHtml(t, about) {
  return gateClars(t, about).map(c => `<div class="clar-item"><div class="clar-q">You asked: ${esc(c.question)}</div>${c.answer
    ? `<div class="clar-a md-body">${renderMarkdown(c.answer, [])}</div>`
    : `<div class="clar-wait muted">Waiting for the answer…</div>`}</div>`).join("");
}
const askBox = (about, what) => `<details class="ask" data-about="${esc(about)}"><summary>Ask about ${esc(what)}</summary>
  <textarea class="ask-text" placeholder="What would you like to know?" aria-label="Your question about ${esc(what)}"></textarea>
  <button type="button" class="ask-send">Ask</button><span class="hint">The gate stays open; the answer appears here.</span></details>`;

function followupsHtml(t) {
  const g = t.gate, fus = g.followups || [];
  if (!fus.length) return "";
  const approve = g.kind === "hard" ? "Approve" : "Continue";
  return `<div class="followups" id="decide-fus"><div class="fh">Answer with ${approve}</div>${fus.map((f, i) => {
    const type = f.multi ? "checkbox" : "radio", name = `fu-${i}`;
    return `<fieldset data-fu="${esc(f.id)}" data-multi="${f.multi ? 1 : 0}">
      <legend><span class="fid">${esc(f.id)}</span>${esc(f.question)}</legend>
      ${f.options.map((o, j) => `<label><input type="${type}" name="${name}" value="${esc(o.label)}" ${j === f.recommended ? "checked" : ""}>
        <span>${esc(o.label)}${j === f.recommended ? `<span class="rec">Recommended</span>` : ""}${o.description ? `<span class="od">${esc(o.description)}</span>` : ""}</span></label>`).join("")}
      <label><input type="${type}" name="${name}" value="" data-other>
        <span>Other<input type="text" class="other-text" placeholder="Your answer" aria-label="${esc(f.id)}: your own answer"></span></label>
      <div class="clar" data-clar="${esc(f.id)}">${clarHtml(t, f.id)}</div>
      ${askBox(f.id, "this question")}
    </fieldset>`; }).join("")}</div>`;
}

// Answers for Approve: [{id, answer}], the answer a label, a list of labels (multi), or the human's own
// words (other: true). Returns an error string when an "Other" was picked with nothing typed.
function collectAnswers() {
  const out = [];
  for (const fs of document.querySelectorAll("#decide-fus fieldset")) {
    const picked = [...fs.querySelectorAll("input:checked")];
    const other = picked.find(x => x.hasAttribute("data-other"));
    const typed = fs.querySelector(".other-text").value.trim();
    if (other && !typed) return { error: `${fs.dataset.fu}: type your answer, or pick an option.` };
    const labels = picked.filter(x => !x.hasAttribute("data-other")).map(x => x.value);
    if (fs.dataset.multi === "1") {
      const answer = other ? [...labels, typed] : labels;
      out.push({ id: fs.dataset.fu, answer, ...(other ? { other: true } : {}) });
    } else if (other) out.push({ id: fs.dataset.fu, answer: typed, other: true });
    else if (labels.length) out.push({ id: fs.dataset.fu, answer: labels[0] });
  }
  return { answers: out };
}

// focus: the answer the human started from (a gate-bar button); none from the Needs you list
function openDecide(t, focus) {
  const same = deciding && key(deciding) === key(t) && deciding.gate.opened === t.gate.opened && $("#decide-note");
  if (!same) {
    deciding = t;
    const g = t.gate, kind = GATE_ACTIONS[g.kind] ? g.kind : "hard";
    const stage = nameOf(t, g.stage) || g.stage;
    $("#decide-form").innerHTML = `
      <div class="who">${esc(t.project)} · ${esc(fullName(t))} · ${esc(stage)} (${esc(gateKind(g.kind))}) · ${esc(t.title)}</div>
      ${t.gist ? `<div class="gist-block">${esc(t.gist)}</div>` : ""}
      <div class="ques">${esc(g.question || "Decide this gate")}</div>
      ${g.artifact ? `<div><button type="button" data-read="${esc(g.artifact)}">Read ${esc(g.artifact)}</button></div>` : ""}
      ${followupsHtml(t)}
      <div class="clar-doc"><div class="clar" data-clar="">${clarHtml(t, "")}</div>${askBox("", g.artifact ? "this document" : "this step")}</div>
      <div><textarea id="decide-note" placeholder="Note"></textarea><div class="hint" id="decide-hint">${esc(noteHint(t, focus === "revise" ? "revise" : null))}</div></div>
      <div class="result" id="decide-result" hidden></div>
      <div class="acts">${actsHtml(t, focus === "revise" ? "revise" : null)}</div>`;
  } else if (focus) {  // reopened on another answer
    $("#decide .acts").innerHTML = actsHtml(t, focus === "revise" ? "revise" : null);
    $("#decide-hint").textContent = noteHint(t, focus === "revise" ? "revise" : null);
  }
  if (!$("#decide").open) $("#decide").showModal();
  focusDecide(focus || (same ? null : "approve"));
}

// The dialog's answers. Opened from Can't do it or Revise, it commits to that answer: it alone is shown, as the
// main button, so the green Done or Approve can't be clicked by habit after writing the reason. "Choose another
// answer" brings the others back.
function noteHint(t, commit) {
  const g = t.gate, kind = GATE_ACTIONS[g.kind] ? g.kind : "hard";
  if (commit === "revise") return g.kind === "your-turn" ? "What stopped you (required): what you did, and what happened."
    : "What should change (required).";
  return (g.followups || []).length
    ? `For Revise: what should change (required). For ${g.kind === "hard" ? "Approve" : "Continue"}: anything the agents should know besides the answers above.`
    : NOTE_HINT[kind];
}
function actsHtml(t, commit) {
  const kind = GATE_ACTIONS[t.gate.kind] ? t.gate.kind : "hard";
  const shown = commit ? GATE_ACTIONS[kind].filter(([d]) => d === commit) : GATE_ACTIONS[kind];
  return shown.map(([d, label, cls]) => actionButton(t, d, commit ? `Send: ${label}` : label, commit ? "primary" : cls, `data-act="${d}"`)).join("")
    + (commit ? `<button type="button" class="link" data-all-answers>Choose another answer</button>` : "")
    + `<span class="spacer"></span><button type="submit" value="cancel">Cancel</button>`;
}

function focusDecide(focus) {
  const ab = $("#decide [data-act=abort]");
  if (ab && focus && focus !== "abort" && ab.classList.contains("armed")) {  // reopened on another answer: disarm
    ab.classList.remove("armed"); ab.textContent = "Abort";
  }
  if (!focus) return;
  const fus = $("#decide-fus");
  if (focus === "questions" && fus) { fus.scrollIntoView({ block: "nearest" }); return; }
  if (focus === "approve" && fus) {  // the follow-ups come first: bring them into view and onto the cursor
    fus.scrollIntoView({ block: "nearest" });
    fus.classList.remove("flash"); void fus.offsetWidth; fus.classList.add("flash");
    (fus.querySelector("fieldset input:checked") || fus.querySelector("input")).focus();
  } else if (focus === "revise") $("#decide-note").focus();
  else if (focus === "abort") {
    const b = $("#decide [data-act=abort]");
    if (b && !b.classList.contains("armed")) { b.classList.add("armed"); b.textContent = `Abort ${deciding.id}: click again`; }
    b?.focus();
  } else $(`#decide [data-act=${focus}]`)?.focus();
}

// an "Other" text box: typing in it picks its option
$("#decide-form").addEventListener("input", (e) => {
  if (!e.target.classList.contains("other-text")) return;
  const box = e.target.closest("label").querySelector("input[data-other]");
  if (e.target.value.trim() && !box.checked) box.checked = true;
});

$("#decide-form").addEventListener("click", async (e) => {
  const read = e.target.closest("[data-read]");
  if (read) {  // step aside to the drawer; its gate bar brings this dialog back as it was
    $("#decide").close();
    openArtifact(deciding.project_path, deciding.id, read.dataset.read);
    return;
  }
  if (e.target.closest("[data-all-answers]") && deciding) {
    $("#decide .acts").innerHTML = actsHtml(deciding, null); $("#decide-hint").textContent = noteHint(deciding, null); return;
  }
  const ask = e.target.closest(".ask-send");
  if (ask && deciding) { askQuestion(ask.closest(".ask")); return; }
  const b = e.target.closest("[data-act]");
  if (!b || !deciding) return;
  const decision = b.dataset.act, note = $("#decide-note").value.trim(), out = $("#decide-result");
  const show = (ok, msg) => { out.hidden = false; out.className = "result " + (ok ? "ok" : "err"); out.textContent = msg;
    out.scrollIntoView({ block: "nearest" }); };
  if (decision === "revise" && !note) {
    show(false, deciding.gate.kind === "your-turn" ? "Say what stopped you: Can't do it needs a reason." : "Say what should change: Revise needs feedback.");
    $("#decide-note").focus(); return;
  }
  if (decision === "abort" && !b.classList.contains("armed")) {  // a second click confirms
    b.classList.add("armed"); b.textContent = `Abort ${deciding.id}: click again`; return;
  }
  let answers;
  if (decision === "approve") {
    const r = collectAnswers();
    if (r.error) { show(false, r.error); return; }
    answers = r.answers;
  }
  b.closest(".acts").querySelectorAll("button").forEach(x => x.disabled = true);
  try {
    await sendDecision(deciding, decision, { note, answers });
    // recorded: close at once, and confirm in the message at the bottom (errors keep the dialog open)
    const id = deciding.id, light = deciding.gate.kind !== "hard", kind = deciding.gate.kind;
    deciding = null;
    $("#decide").close();
    toast(`${id}: ` + (decision === "explain" ? "asked for a simpler explanation. \"✓ Simpler explanation ready\" appears when it is written."
      : decision === "abort" ? "aborted." : ANSWERED[kind]?.[decision]
      || (decision === "revise" ? "sent back for revision." : light ? "continuing." : "approved.")), true);
    poll();
  } catch (err) {
    show(false, err.message);
    b.closest(".acts").querySelectorAll("button").forEach(x => x.disabled = false);
  }
});

// Ask about a question (or the whole document): recorded as decide clarify; the gate stays open, the
// session has an agent answer it, and the answer shows under the question when it is written.
async function askQuestion(box) {
  const text = box.querySelector(".ask-text"), btn = box.querySelector(".ask-send"), q = text.value.trim();
  if (!q) { text.focus(); return; }
  btn.disabled = true;
  try {
    await post("/api/decide", { project: deciding.project_path, id: deciding.id, decision: "clarify", note: q,
                                about: box.dataset.about, opened: deciding.gate.opened });
    text.value = ""; box.open = false;
    toast(`${nameOfTask(deciding)}: question sent. The answer appears under it.`, true);
    await poll();
  } catch (err) { toast(`${nameOfTask(deciding)}: ${err.message}`, false); }
  finally { btn.disabled = false; }
}
// The dialog is built once when it opens; its questions' answers are kept in step on every render.
let clarSeen = null;  // answers already shown, so a new one is announced once
function syncClarifications() {
  const all = DATA.projects.flatMap(p => p.tasks);
  const now = new Set(all.flatMap(t => (t.clarifications || []).filter(c => c.answer).map(c => key(t) + "#" + c.n)));
  if (clarSeen) for (const k of now) if (!clarSeen.has(k)) {
    const t = findTask(k.split("#")[0]);
    if (t) toast(`${nameOfTask(t)}: your question is answered.`, true);
  }
  clarSeen = now;
  if (!$("#decide").open || !deciding) return;
  const t = findTask(key(deciding));
  if (!t || !t.gate) return;
  document.querySelectorAll("#decide .clar[data-clar]").forEach(el => patch(el, clarHtml(t, el.dataset.clar)));
}

// Once a gate is answered its bar goes; this says how it was answered, so a drawer left open on the steps
// or the plan does not look as if it still waits. A your-turn gate's answers keep their own names.
function answeredBar(t) {
  if (!t || (t.status === "awaiting-human" && t.gate)) return "";
  const x = [...(t.decisions || [])].reverse().find(d => d.decision !== "explain" && d.decision !== "clarify");
  if (!x) return "";
  const turn = (t.manual || []).some(m => m.kind === "your-turn" && m.to === x.t);
  const what = (turn ? { approve: "Done", revise: "Can't do it", abort: "Aborted" }
    : { approve: "Approved", edit: "Approved with your edits", revise: "Sent back for revision", abort: "Aborted" })[x.decision] || x.decision;
  const note = x.note ? (x.note.length > 240 ? x.note.slice(0, 239) + "…" : x.note) : "";
  return `<div class="answered-bar"><span>Answered: <b>${esc(what)}</b> at ${esc(nameOf(t, x.stage) || x.stage || "")}, ${esc(ago(x.t))}, from the ${esc(x.by || "session")}</span>${
    note ? `<span class="note" title="${esc(x.note)}">Your note: ${esc(note)}</span>` : ""}</div>`;
}

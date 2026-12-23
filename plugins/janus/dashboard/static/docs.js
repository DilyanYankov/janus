// Janus dashboard: the document drawer and its Markdown renderer. Loaded in order by index.html: core, render, docs, decide, live;
// they share one global scope (classic scripts), so a function in one file can call one in another.

// ---- document viewer ----
// A side panel listing the task's documents in pipeline order, rendering the open one as formatted
// markdown with chips for results, severities and verdicts. Everything is escaped before any markup
// is added, and only http(s) links are kept, so document text can never inject HTML.
let mermaidLib = null;
async function loadMermaid() {
  if (!mermaidLib) {
    mermaidLib = import("https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs").then(m => {
      const dark = getComputedStyle(document.querySelector(".viz-root")).colorScheme === "dark";
      m.default.initialize({ startOnLoad: false, securityLevel: "strict", theme: dark ? "dark" : "neutral" });
      return m.default;
    });
  }
  return mermaidLib;
}

const TONE_ICON = { good: "✓", bad: "✗", warn: "!", neutral: "" };
function chip(text, tone = "neutral") {
  return `<span class="chip-t ${tone}">${TONE_ICON[tone] ? `<span aria-hidden="true">${TONE_ICON[tone]}</span>` : ""}${esc(text)}</span>`;
}
const SEVERITY = { blocker: "bad", major: "serious", minor: "warn", nit: "neutral" };
function cellChip(raw) {
  const v = raw.trim().toLowerCase().replace(/\*/g, "");
  if (v === "pass" || v === "passed") return chip("pass", "good");
  if (v === "fail" || v === "failed") return chip("fail", "bad");
  if (v === "skip" || v === "skipped") return chip("skip", "neutral");
  if (SEVERITY[v]) return chip(v, SEVERITY[v]);
  if (v === "met") return chip("met", "good");
  if (v === "not met") return chip("not met", "bad");
  return null;
}
function verdictTone(v) {
  v = v.toLowerCase();
  return v.startsWith("ship") ? "good" : v.startsWith("rework") ? "bad" : "warn";
}

function mdInline(s) {
  const codes = [];
  s = s.replace(/`([^`]+)`/g, (_, c) => { codes.push(c); return `\u0000${codes.length - 1}\u0000`; });
  s = esc(s)
    .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>')
    .replace(/(^|[\s(])(https?:\/\/[^\s<)]+)/g, '$1<a href="$2" target="_blank" rel="noopener">$2</a>')
    .replace(/\*\*(.+?)\*\*/g, "<b>$1</b>")
    .replace(/(^|[^\w*])\*([^*\s][^*]*?)\*(?!\w)/g, "$1<i>$2</i>")
    // "AC1: met." / "AC2: not met: why" at the start of a line
    .replace(/^(AC\d+|TC\d+|F\d+):\s*(met|not met|fixed|deferred[^.]*?|open)(?=[.:,]|\s|$)/i,
      (_, id, st) => `<b>${id}</b> ${chip(st, /^(met|fixed)$/i.test(st) ? "good" : /^not met|open$/i.test(st) ? "bad" : "neutral")}`);
  return s.replace(/\u0000(\d+)\u0000/g, (_, i) => `<code>${esc(codes[i])}</code>`);
}

function slugId(s, used) {
  let id = "h-" + s.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
  while (used.has(id)) id += "-";
  used.add(id);
  return id;
}

function renderTable(rows) {
  const split = (r) => r.trim().replace(/^\|/, "").replace(/\|$/, "").split(/(?<!\\)\|/).map(c => c.trim().replace(/\\\|/g, "|"));
  const head = split(rows[0]), body = rows.slice(2).map(split);
  const cell = (c, tag) => { const ch = tag === "td" && cellChip(c); return `<${tag}>${ch || mdInline(c)}</${tag}>`; };
  return `<div class="tbl-wrap"><table class="md"><thead><tr>${head.map(c => cell(c, "th")).join("")}</tr></thead>` +
    `<tbody>${body.map(r => `<tr>${r.map(c => cell(c, "td")).join("")}</tr>`).join("")}</tbody></table></div>`;
}

function renderList(items) {
  // items: [{indent, ordered, text}] -> nested lists by indentation
  let html = "", stack = [];
  for (const it of items) {
    while (stack.length && it.indent < stack[stack.length - 1].indent) html += `</li></${stack.pop().tag}>`;
    const top = stack[stack.length - 1];
    if (!top || it.indent > top.indent) { const tag = it.ordered ? "ol" : "ul"; stack.push({ indent: it.indent, tag }); html += `<${tag}>`; }
    else html += "</li>";
    let t = it.text, box = "";
    const m = t.match(/^\[([ xX])\]\s+/);
    if (m) { box = `<span class="box ${m[1] === " " ? "" : "on"}" role="checkbox" aria-checked="${m[1] !== " "}">${m[1] === " " ? "" : "✓"}</span>`; t = t.slice(m[0].length); }
    html += `<li${box ? ' class="task"' : ""}>${box}${mdInline(t)}${it.more || ""}`;
  }
  while (stack.length) html += `</li></${stack.pop().tag}>`;
  return html;
}

function frontmatterChips(fm) {
  const pairs = [...fm.matchAll(/^(\w+):\s*(.+)$/gm)].map(m => [m[1], m[2].replace(/^"|"$/g, "")]);
  const gist = pairs.find(([k]) => k === "gist");  // a sentence, not a chip: shown as the document's lead
  return (gist ? `<p class="gist-block">${esc(gist[1])}</p>` : "") + `<div class="fm">${pairs.filter(([k]) => k !== "gist").map(([k, v]) => `<span class="fm-item"><span class="muted">${esc(k)}</span> ${esc(v)}</span>`).join("")}</div>`;
}

function codeBlock(lang, body) {
  return lang === "mermaid" ? `<div class="diagram"><pre class="mermaid-src">${esc(body)}</pre></div>`
    : lang === "diff" ? `<pre class="block">${diffLines(body)}</pre>`
    : `<div class="code"><button type="button" class="copy" data-copy title="Copy to the clipboard">Copy</button><pre class="block">${esc(body)}</pre></div>`;
}

function renderMarkdown(src, headings) {
  let text = src.replace(/\r\n/g, "\n"), html = "";
  const fm = text.match(/^---\n([\s\S]*?)\n---\n/);
  if (fm) { html += frontmatterChips(fm[1]); text = text.slice(fm[0].length); }
  const lines = text.split("\n"), used = new Set();
  const isBlockStart = (l) => /^(```|#{1,6}\s|\s*>|\s*([-*+]|\d+\.)\s|\s*\|)/.test(l) || /^\s*([-*_])\1\1+\s*$/.test(l);
  let i = 0;
  while (i < lines.length) {
    const l = lines[i];
    if (!l.trim()) { i++; continue; }
    let m;
    if ((m = l.match(/^```\s*([\w-]*)/))) {
      const buf = []; i++;
      while (i < lines.length && !lines[i].startsWith("```")) buf.push(lines[i++]);
      i++;
      html += codeBlock(m[1], buf.join("\n"));
      continue;
    }
    if ((m = l.match(/^(#{1,6})\s+(.*)$/))) {
      const n = m[1].length, id = slugId(m[2], used);
      if (n === 2) headings.push({ id, text: m[2].replace(/[*`]/g, "") });
      html += `<h${n} id="${id}">${mdInline(m[2])}</h${n}>`; i++; continue;
    }
    if (/^\s*([-*_])\1\1+\s*$/.test(l)) { html += "<hr>"; i++; continue; }
    if (l.trim().startsWith("|") && i + 1 < lines.length && /^\s*\|?\s*:?-{2,}/.test(lines[i + 1])) {
      const rows = [];
      while (i < lines.length && lines[i].trim().startsWith("|")) rows.push(lines[i++]);
      html += renderTable(rows); continue;
    }
    if (/^\s*>/.test(l)) {
      const buf = [];
      while (i < lines.length && /^\s*>/.test(lines[i])) buf.push(lines[i++].replace(/^\s*>\s?/, ""));
      html += `<blockquote>${renderMarkdown(buf.join("\n"), [])}</blockquote>`; continue;
    }
    if (/^\s*([-*+]|\d+\.)\s/.test(l)) {
      const items = []; let gap = false;
      while (i < lines.length) {
        const li = lines[i].match(/^(\s*)([-*+]|\d+\.)\s+(.*)$/);
        const last = items[items.length - 1];
        let f;
        if (li) { items.push({ indent: li[1].length, ordered: /\d/.test(li[2]), text: li[3], more: "" }); gap = false; i++; }
        else if (last && (f = lines[i].match(/^(\s+)```\s*([\w-]*)/))) {
          // a code block inside an item (the commands of a step), indented under it
          const cut = new RegExp(`^ {0,${f[1].length}}`), buf = []; i++;
          while (i < lines.length && !lines[i].trim().startsWith("```")) buf.push(lines[i++].replace(cut, ""));
          i++; last.more += codeBlock(f[2], buf.join("\n")); gap = false;
        }
        else if (last && lines[i].trim() && /^\s+/.test(lines[i])) {
          if (gap || last.more) last.more += `<p>${mdInline(lines[i].trim())}</p>`;
          else last.text += " " + lines[i].trim();
          gap = false; i++;
        }
        else if (last && !lines[i].trim()) {
          // a blank line ends the list unless the item goes on, indented, after it
          let j = i; while (j < lines.length && !lines[j].trim()) j++;
          if (j < lines.length && /^\s+\S/.test(lines[j])) { i = j; gap = true; } else break;
        }
        else break;
      }
      html += renderList(items); continue;
    }
    const buf = [];
    while (i < lines.length && lines[i].trim() && !(buf.length && isBlockStart(lines[i]))) buf.push(lines[i++]);
    if ((m = buf[0].match(/^RESULT:\s*(PASS|FAIL)\b(.*)$/))) {
      // the test report's first line becomes a banner; the rest of the paragraph follows it
      html += `<div class="banner ${m[1] === "PASS" ? "good" : "bad"}"><span aria-hidden="true">${m[1] === "PASS" ? "✓" : "✗"}</span> Tests ${m[1] === "PASS" ? "passed" : "failed"}${esc(m[2])}</div>`;
      buf.shift();
    }
    if (buf.length) {
      html += `<p>${buf.map(b => {
        const v = b.match(/^Verdict:\s*(.+)$/);
        return v ? `Verdict ${chip(v[1], verdictTone(v[1]))}` : mdInline(b);
      }).join("<br>")}</p>`;
    }
  }
  return html;
}

function diffLines(text) {
  return text.split("\n").map(l => {
    const cls = l.startsWith("+++") || l.startsWith("---") ? "hunk"
      : l.startsWith("+") ? "add" : l.startsWith("-") ? "del" : l.startsWith("@@") ? "hunk" : "";
    return cls ? `<span class="${cls}">${esc(l)}</span>` : esc(l) + "\n";
  }).join("");
}

function renderDiff(text, headings) {
  const files = text.split(/^(?=diff --git )/m).filter(f => f.startsWith("diff --git "));
  if (!files.length) return `<p class="muted">No changes.</p>`;
  const parsed = files.map(f => {
    const path = (f.match(/^\+\+\+ b\/(.+)$/m) || f.match(/^--- a\/(.+)$/m) || f.match(/^diff --git a\/(\S+)/))[1];
    const isNew = /^new file mode/m.test(f), isDel = /^deleted file mode/m.test(f);
    const add = (f.match(/^\+(?!\+\+ )/gm) || []).length, rem = (f.match(/^-(?!-- )/gm) || []).length;
    const body = f.split("\n").filter(l => !/^(diff --git|index |new file mode|deleted file mode|--- |\+\+\+ )/.test(l)).join("\n");
    return { path, isNew, isDel, add, rem, body };
  });
  const totalAdd = parsed.reduce((n, f) => n + f.add, 0), totalRem = parsed.reduce((n, f) => n + f.rem, 0);
  const bar = (add, rem) => {
    const n = add + rem, g = n ? Math.round(add / n * 5) : 0;
    return `<span class="dbar" aria-hidden="true">${"<i class='a'></i>".repeat(g)}${"<i class='r'></i>".repeat(n ? 5 - g : 0)}${"<i></i>".repeat(n ? 0 : 5)}</span>`;
  };
  const used = new Set();
  let html = `<p class="muted">${parsed.length} files changed · <span class="plus">+${totalAdd}</span> <span class="minus">−${totalRem}</span></p>`;
  for (const f of parsed) {
    const id = slugId(f.path, used);
    headings.push({ id, text: f.path.split("/").pop() });
    html += `<details class="dfile" id="${id}" ${f.add + f.rem <= 120 ? "open" : ""}>
      <summary><code>${esc(f.path)}</code>${f.isNew ? chip("new", "good") : f.isDel ? chip("deleted", "bad") : ""}
        <span class="dstat"><span class="plus">+${f.add}</span> <span class="minus">−${f.rem}</span>${bar(f.add, f.rem)}</span></summary>
      <pre>${diffLines(f.body)}</pre></details>`;
  }
  return html;
}

let viewer = { t: null, name: null };

function docNav(t, active, headings) {
  return (t.docs || []).map(d => `
    <button class="doc ${d.name === active ? "on" : ""}" data-doc="${esc(d.name)}">
      <span class="doc-l">${esc(d.label)}</span>
      ${d.summary ? `<span class="doc-s">${chip(d.summary, d.tone)}</span>` : ""}
    </button>
    ${d.name === active && headings.length > 1 ? `<div class="toc">${headings.map(h =>
      `<a href="#${h.id}" data-jump="${h.id}">${esc(h.text)}</a>`).join("")}</div>` : ""}`).join("");
}

async function openArtifact(projectPath, id, name, keepScroll = false) {
  const t = DATA.projects.flatMap(p => p.tasks).find(x => x.project_path === projectPath && x.id === id);
  if (!t) return;
  viewer = { t, name, mtime: (t.docs || []).find(d => d.name === name)?.mtime };
  const scroll = $("#docs-main").scrollTop;
  const r = await fetch(`/api/artifact?project=${encodeURIComponent(projectPath)}&id=${encodeURIComponent(id)}&name=${encodeURIComponent(name)}`);
  const text = r.ok ? await r.text() : "";
  const headings = [];
  const body = !r.ok ? `<p class="muted">This document is not available.</p>`
    : name.endsWith(".diff") ? renderDiff(text, headings) : renderMarkdown(text, headings);
  const doc = (t.docs || []).find(d => d.name === name);
  $("#docs-title").innerHTML = `<span class="muted">${esc(t.project)} · ${esc(fullName(t))}</span> ${esc(t.title)}`
    + (t.gist ? ` <span class="muted gist-inline">· ${esc(t.gist)}</span>` : "");
  $("#docs-title").title = t.gist ? `${t.title}: ${t.gist}` : t.title;
  $("#docs-nav").innerHTML = docNav(t, name, headings);
  $("#docs-main").innerHTML = `<div class="doc-head"><h1>${esc(doc?.label || name)}</h1><span class="muted">${esc(name === "document" ? t.document || name : name)}</span></div>
    <div class="md-body ${name === "human-steps.md" ? "steps" : ""}">${body}</div>`;
  if (name === "human-steps.md") restoreSteps(t);
  $("#docs-main").scrollTop = keepScroll ? scroll : 0;
  syncDrawerDecide();
  if (!$("#docs").open) $("#docs").showModal();
  const diagrams = [...$("#docs-main").querySelectorAll(".diagram")];
  if (!diagrams.length) return;
  try {
    const mermaid = await loadMermaid();
    for (const [n, d] of diagrams.entries()) {
      const { svg } = await mermaid.render(`dg-${Date.now()}-${n}`, d.querySelector(".mermaid-src").textContent);
      d.innerHTML = svg;
    }
  } catch {
    diagrams.forEach(d => d.classList.add("fallback"));  // offline, or a diagram that does not parse
  }
}

// The steps of a your-turn gate tick off as the human goes. Only this browser remembers them, per
// gate: a gate opened again starts with fresh boxes.
const stepsKey = (t) => `janus-steps:${t.project_path}:${t.id}:${t.gate?.opened || ""}`;
function restoreSteps(t) {
  let on = [];
  try { on = JSON.parse(localStorage.getItem(stepsKey(t)) || "[]"); } catch {}
  $("#docs-main").querySelectorAll(".md-body.steps .box").forEach((b, i) => {
    if (on.includes(i)) { b.classList.add("on"); b.textContent = "✓"; b.setAttribute("aria-checked", "true"); }
  });
}
document.addEventListener("click", async (e) => {
  const box = e.target.closest(".md-body.steps .box");
  if (box && viewer.t) {
    const on = box.classList.toggle("on");
    box.textContent = on ? "✓" : ""; box.setAttribute("aria-checked", String(on));
    const all = [...$("#docs-main").querySelectorAll(".md-body.steps .box")];
    localStorage.setItem(stepsKey(viewer.t), JSON.stringify(all.flatMap((b, i) => b.classList.contains("on") ? [i] : [])));
    return;
  }
  const c = e.target.closest("[data-copy]");
  if (c) {
    try { await navigator.clipboard.writeText(c.nextElementSibling.textContent); c.textContent = "Copied"; }
    catch { c.textContent = "Select and copy"; }
    setTimeout(() => { c.textContent = "Copy"; }, 1500);
  }
});

document.addEventListener("click", (e) => {
  const d = e.target.closest("[data-doc]");
  if (d && viewer.t) { openArtifact(viewer.t.project_path, viewer.t.id, d.dataset.doc); return; }
  const j = e.target.closest("[data-jump]");
  if (j) { e.preventDefault(); document.getElementById(j.dataset.jump)?.scrollIntoView({ behavior: "smooth", block: "start" }); }
});

// A click on the dimmed area beside the drawer closes it. The content fills the drawer, so only the
// backdrop targets the dialog itself. The press must start there too: selecting text in a document
// and letting go outside the drawer keeps it open.
document.querySelectorAll("dialog.drawer").forEach(dlg => {
  let downOnBackdrop = false;
  dlg.addEventListener("mousedown", (e) => { downOnBackdrop = e.target === dlg; });
  dlg.addEventListener("click", (e) => {
    if (e.target === dlg && downOnBackdrop) dlg.close();
    downOnBackdrop = false;
  });
});

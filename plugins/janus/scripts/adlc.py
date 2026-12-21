#!/usr/bin/env python3
"""adlc: state and metrics CLI for the AI Development Life Cycle plugin.

The only writer of .adlc/ state. Each task's events.jsonl is the source of
truth; state.json is derived from it after every write, so metrics (time per
stage, human wait time, loops, revisions) can never drift from what happened.

Layout inside a project:
  .adlc/config.json            project settings
  .adlc/inbox/                 local task source (default)
  .adlc/tasks/<ID>/task.md     normalized task
  .adlc/tasks/<ID>/events.jsonl
  .adlc/tasks/<ID>/state.json  derived, read by the dashboard
Global:
  ~/.adlc/registry.json        projects the dashboard watches
"""
import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

STAGES = ["intake", "analysis", "plan", "implement", "test", "review", "pr", "closeout"]
DECISIONS = ["approve", "edit", "revise", "abort", "explain"]  # explain: re-explained, gate stays open
FINAL_STATUSES = ["done", "split", "aborted"]
HOME = pathlib.Path(os.environ.get("ADLC_HOME", "~/.adlc")).expanduser()

DEFAULT_CONFIG = {
    "task_source": {"type": "local", "path": ".adlc/inbox"},
    "base_branch": "main",
    "branch_prefix": "adlc/",
    "worktree_root": "",            # empty = <ADLC_HOME>/worktrees
    "test_command": "",
    "max_test_loops": 3,
    "max_review_rounds": 2,
    "gate_answers": "terminal",     # terminal: the session asks each gate | dashboard: answered in the dashboard
    "gates": {
        "intake": "light",
        "analysis": "hard",
        "plan": "hard",
        "implement": "summary",
        "test": "escalate",
        "review": "hard",
        "pr": "hard",
        "closeout": "light",
    },
}


# ---------- helpers ----------

def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def parse_t(s):
    return dt.datetime.fromisoformat(s)


def die(msg, code=1):
    print(f"adlc: {msg}", file=sys.stderr)
    sys.exit(code)


def git(*args, cwd=None, check=True, env=None):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                       env={**os.environ, **env} if env else None)
    if check and r.returncode != 0:
        die(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip()


def gh(*args, cwd=None):
    r = subprocess.run(["gh", *args], cwd=cwd, capture_output=True, text=True)
    if r.returncode != 0:
        die(f"gh {' '.join(args[:3])} failed: {r.stderr.strip()}")
    return r.stdout.strip()


def gh_repo(root, cfg):
    """owner/name of the GitHub task source: config task_source.repo, else the origin remote."""
    return cfg["task_source"].get("repo") or gh("repo", "view", "--json", "nameWithOwner",
                                                 "--jq", ".nameWithOwner", cwd=root)


LABEL_TYPES = {"bug": "bug", "enhancement": "feature", "feature": "feature", "refactor": "refactor",
               "documentation": "docs", "docs": "docs", "chore": "chore", "spike": "spike"}


def project_root(explicit=None):
    p = pathlib.Path(explicit).expanduser().resolve() if explicit else pathlib.Path.cwd().resolve()
    for d in [p, *p.parents]:
        if (d / ".adlc" / "config.json").exists():
            return d
    top = git("rev-parse", "--show-toplevel", cwd=p, check=False)
    return pathlib.Path(top) if top else p


def adlc_dir(root):
    return root / ".adlc"


def load_config(root):
    f = adlc_dir(root) / "config.json"
    if not f.exists():
        die(f"no .adlc/config.json in {root}; run `adlc.py init` first")
    cfg = json.loads(f.read_text())
    merged = json.loads(json.dumps(DEFAULT_CONFIG))
    for k, v in cfg.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k].update(v)
        else:
            merged[k] = v
    return merged


def task_dir(root, tid):
    d = adlc_dir(root) / "tasks" / tid
    if not d.exists():
        die(f"unknown task {tid} in {root}")
    return d


def slugify(s, n=40):
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    return s[:n].rstrip("-") or "task"


def next_id(root):
    tdir = adlc_dir(root) / "tasks"
    nums = [int(m.group(1)) for p in tdir.glob("T-*") if (m := re.match(r"T-(\d+)$", p.name))]
    return f"T-{(max(nums) + 1 if nums else 1):03d}"


def append_event(root, tid, ev):
    ev = {"t": now(), **ev}
    d = adlc_dir(root) / "tasks" / tid
    with open(d / "events.jsonl", "a") as f:
        f.write(json.dumps(ev) + "\n")
    rebuild(root, tid)
    return ev


def read_events(d):
    f = d / "events.jsonl"
    if not f.exists():
        return []
    return [json.loads(line) for line in f.read_text().splitlines() if line.strip()]


# ---------- derivation ----------

def derive(root, tid):
    d = adlc_dir(root) / "tasks" / tid
    events = read_events(d)
    st = {
        "id": tid,
        "project": root.name,
        "project_path": str(root),
        "title": "",
        "type": None,
        "parent": None,
        "children": [],
        "source": {},
        "stage": None,
        "status": "new",          # working | awaiting-human | paused | done | split | aborted | blocked
        "mode": None,             # work | wait | None (paused or final: the clock is stopped)
        "since": None,            # start of the current interval (for live timers)
        "gate": None,             # open gate: {stage, kind, question, artifact, opened}
        "pending_decision": None, # a dashboard decision the session has not picked up yet (`wait`)
        "paused_at": None,
        "paused_reason": None,    # "session ended" | "not started" | the human's words
        "created_at": None,
        "updated_at": None,
        "finished_at": None,
        "stages": {s: {"work": 0, "wait": 0, "visits": 0, "revisions": 0, "inherited": False}
                   for s in STAGES},
        "test_runs": 0,
        "test_failures": 0,
        "impl_loops": 0,
        "decisions": [],
        "metrics": {},
        "summary": "",
        "branch": None,
        "worktree": None,
        "base_sha": None,
        "pr_url": None,
    }
    last_t = None

    def close_interval(t):
        if last_t and st["stage"] and st["mode"]:
            secs = max(0, int((t - last_t).total_seconds()))
            st["stages"][st["stage"]][st["mode"]] += secs

    for ev in events:
        t = parse_t(ev["t"])
        close_interval(t)
        kind = ev["ev"]
        if kind == "created":
            st["title"] = ev.get("title", "")
            st["parent"] = ev.get("parent")
            st["source"] = ev.get("source", {})
            st["type"] = ev.get("type")
            st["created_at"] = ev["t"]
            for s in ev.get("inherited", []):
                st["stages"][s]["inherited"] = True
        elif kind == "stage":
            s = ev["stage"]
            # re-entering the stage a task was paused in continues that visit; it is not a new loop
            resumed = st["status"] == "paused" and st["stage"] == s and st["stages"][s]["visits"] > 0
            st["stage"] = s
            if not resumed:
                st["stages"][s]["visits"] += 1
                if s == "implement":
                    st["impl_loops"] += 1
            st["status"], st["mode"], st["gate"] = "working", "work", None
            st["paused_at"] = st["paused_reason"] = None
        elif kind == "pause":
            # stops the clock; re-entering a stage (`stage` event) resumes it
            if ev.get("stage"):
                st["stage"] = ev["stage"]  # a queued subtask: positioned, not yet visited
            st["status"], st["mode"], st["gate"] = "paused", None, None
            st["paused_at"], st["paused_reason"] = ev["t"], ev.get("reason", "")
        elif kind == "await":
            st["status"], st["mode"] = "awaiting-human", "wait"
            st["gate"] = {"stage": st["stage"], "kind": ev.get("gate"), "question": ev.get("question", ""),
                          "artifact": ev.get("artifact"), "artifact_sha": ev.get("artifact_sha"),
                          "opened": ev["t"], "followups": ev.get("followups", [])}
        elif kind == "decision":
            dec = ev["decision"]
            st["decisions"].append({"t": ev["t"], "stage": st["stage"], "decision": dec,
                                    "note": ev.get("note", ""), "by": ev.get("by", "session"),
                                    "answers": ev.get("answers", [])})
            if ev.get("by") == "dashboard":
                st["pending_decision"] = {"t": ev["t"], "stage": st["stage"], "decision": dec,
                                          "note": ev.get("note", ""), "answers": ev.get("answers", [])}
            if dec == "explain":
                st["stages"][st["stage"]]["explanations"] = st["stages"][st["stage"]].get("explanations", 0) + 1
                if st["gate"]:  # chosen once per gate: it is not offered again until the gate reopens
                    st["gate"]["explained_at"] = ev["t"]
                last_t = t
                st["updated_at"] = ev["t"]
                continue  # the gate stays open and the wait clock keeps running
            if dec == "revise" and st["stage"]:
                st["stages"][st["stage"]]["revisions"] += 1
            st["gate"] = None
            if dec == "abort":
                st["status"], st["mode"], st["finished_at"] = "aborted", None, ev["t"]
            else:
                st["status"], st["mode"] = "working", "work"
        elif kind == "ack":
            st["pending_decision"] = None  # the session picked the dashboard decision up
        elif kind == "test":
            st["test_runs"] += 1
            if ev["result"] == "fail":
                st["test_failures"] += 1
        elif kind == "set":
            k, v = ev["key"], ev["value"]
            if k.startswith("metrics."):
                st["metrics"][k[len("metrics."):]] = v
            else:
                st[k] = v
        elif kind == "child":
            st["children"].append(ev["id"])
        elif kind == "status":
            s = ev["status"]
            st["status"] = s
            st["gate"] = None
            if s in FINAL_STATUSES:
                st["mode"], st["finished_at"] = None, ev["t"]
            elif s == "blocked":
                st["mode"] = "wait"
        last_t = t
        st["updated_at"] = ev["t"]
    st["since"] = st["updated_at"] if st["mode"] else None
    return st


def rebuild(root, tid):
    st = derive(root, tid)
    d = adlc_dir(root) / "tasks" / tid
    tmp = d / "state.json.tmp"
    tmp.write_text(json.dumps(st, indent=2))
    tmp.replace(d / "state.json")
    return st


def all_states(root):
    tdir = adlc_dir(root) / "tasks"
    if not tdir.exists():
        return []
    return [derive(root, p.name) for p in sorted(tdir.iterdir()) if (p / "events.jsonl").exists()]


# ---------- registry ----------

def load_registry():
    f = HOME / "registry.json"
    return json.loads(f.read_text()) if f.exists() else {"projects": []}


def register(root):
    HOME.mkdir(parents=True, exist_ok=True)
    reg = load_registry()
    if str(root) not in [p["path"] for p in reg["projects"]]:
        reg["projects"].append({"path": str(root), "name": root.name, "added_at": now()})
        (HOME / "registry.json").write_text(json.dumps(reg, indent=2))


# ---------- commands ----------

def cmd_init(a):
    root = project_root(a.project)
    ad = adlc_dir(root)
    (ad / "tasks").mkdir(parents=True, exist_ok=True)
    cfgf = ad / "config.json"
    existed = cfgf.exists()
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if existed:
        for k, v in json.loads(cfgf.read_text()).items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    if a.base_branch:
        cfg["base_branch"] = a.base_branch
    elif not existed:
        head = git("symbolic-ref", "--short", "refs/remotes/origin/HEAD", cwd=root, check=False)
        if head:
            cfg["base_branch"] = head.split("/", 1)[-1]
    if a.test_command is not None:
        cfg["test_command"] = a.test_command
    if a.source_path:
        cfg.setdefault("task_source", {})["path"] = a.source_path
    if a.source:
        cfg["task_source"]["type"] = a.source
    if a.repo:
        cfg["task_source"]["repo"] = a.repo
    cfgf.write_text(json.dumps(cfg, indent=2) + "\n")
    src = root / cfg["task_source"]["path"]
    if cfg["task_source"]["type"] == "local":
        src.mkdir(parents=True, exist_ok=True)
    # keep .adlc/ out of commits without touching the tracked .gitignore
    gitdir = git("rev-parse", "--git-common-dir", cwd=root, check=False)
    if gitdir:
        excl = (root / gitdir / "info" / "exclude").resolve()
        excl.parent.mkdir(parents=True, exist_ok=True)
        text = excl.read_text() if excl.exists() else ""
        if ".adlc/" not in text.split():
            excl.write_text(text.rstrip("\n") + ("\n" if text else "") + ".adlc/\n")
    register(root)
    print(json.dumps({"project": str(root), "config": str(cfgf), "source": cfg["task_source"],
                      "registry": str(HOME / "registry.json")}, indent=2))


def cmd_config(a):
    root = project_root(a.project)
    print(json.dumps(load_config(root), indent=2))


def _imported_refs(root, stype="local"):
    return {str(s["source"].get("ref")) for s in all_states(root) if s["source"].get("type") == stype}


def _title_of(text, fallback):
    for line in text.splitlines():
        line = line.strip()
        if line:
            return re.sub(r"^#+\s*", "", line)[:120]
    return fallback


BODY_EXCERPT = 1500  # enough for a menu summary and preview, without flooding the context


def _excerpt(text):
    text = (text or "").strip()
    return text if len(text) <= BODY_EXCERPT else text[:BODY_EXCERPT].rstrip() + " …"


def cmd_intake_list(a):
    root = project_root(a.project)
    cfg = load_config(root)
    if cfg["task_source"]["type"] == "github":
        done = _imported_refs(root, "github")
        issues = json.loads(gh("issue", "list", "-R", gh_repo(root, cfg), "--state", "open", "--limit", "100",
                               "--json", "number,title,labels,url,body", cwd=root))
        out = [{"ref": str(i["number"]), "title": i["title"], "labels": [l["name"] for l in i["labels"]],
                "url": i["url"], "body": _excerpt(i["body"])} for i in sorted(issues, key=lambda i: i["number"])
               if str(i["number"]) not in done]
        print(json.dumps(out, indent=2))
        return
    src = root / cfg["task_source"]["path"]
    done = _imported_refs(root)
    out = []
    for f in sorted(src.glob("*")):
        if f.is_file() and f.suffix in (".md", ".txt") and str(f.relative_to(root)) not in done:
            text = f.read_text()
            title = _title_of(text, f.stem)
            body = "\n".join(text.strip().splitlines()[1:])  # everything after the title line
            rel = str(f.relative_to(root))
            out.append({"ref": rel, "file": rel, "title": title, "body": _excerpt(body)})
    print(json.dumps(out, indent=2))


def _create(root, title, body, source, parent=None, ttype=None, inherited=()):
    tid = next_id(root)
    d = adlc_dir(root) / "tasks" / tid
    d.mkdir(parents=True)
    front = [f"id: {tid}", f"title: {json.dumps(title)}", f"source: {source.get('type', 'local')}"]
    if source.get("ref"):
        front.append(f"source_ref: {source['ref']}")
    if parent:
        front.append(f"parent: {parent}")
    (d / "task.md").write_text("---\n" + "\n".join(front) + "\n---\n\n" + body.strip() + "\n")
    append_event(root, tid, {"ev": "created", "title": title, "source": source, "parent": parent,
                             "type": ttype, "inherited": list(inherited)})
    if parent:
        append_event(root, parent, {"ev": "child", "id": tid})
    return tid, d


def _import_github(root, cfg, ref):
    n = ref.lstrip("#")
    if n in _imported_refs(root, "github"):
        die(f"issue #{n} is already imported")
    repo = gh_repo(root, cfg)
    i = json.loads(gh("issue", "view", n, "-R", repo, "--json", "number,title,body,labels,url", cwd=root))
    labels = [l["name"] for l in i["labels"]]
    ttype = next((LABEL_TYPES[l] for l in labels if l in LABEL_TYPES), None)
    body = f"# {i['title']}\n\nIssue: {i['url']}" + (f" · Labels: {', '.join(labels)}" if labels else "") \
        + "\n\n" + (i["body"] or "")
    tid, d = _create(root, i["title"], body, {"type": "github", "ref": str(i["number"]), "url": i["url"],
                                              "repo": repo}, ttype=ttype)
    append_event(root, tid, {"ev": "stage", "stage": "intake"})
    print(json.dumps({"id": tid, "dir": str(d), "issue": i["url"]}))


def cmd_intake_import(a):
    root = project_root(a.project)
    cfg = load_config(root)
    if cfg["task_source"]["type"] == "github":
        return _import_github(root, cfg, a.file)
    f = (root / a.file).resolve()
    if not f.exists():
        die(f"no such file {a.file}")
    rel = str(f.relative_to(root))
    if rel in _imported_refs(root):
        die(f"{rel} is already imported")
    text = f.read_text()
    tid, d = _create(root, _title_of(text, f.stem), text, {"type": "local", "ref": rel})
    append_event(root, tid, {"ev": "stage", "stage": "intake"})
    print(json.dumps({"id": tid, "dir": str(d)}))


def cmd_create(a):
    root = project_root(a.project)
    body = pathlib.Path(a.body_file).read_text() if a.body_file else ""
    source = {"type": a.source_type or ("subtask" if a.parent else "manual")}
    if a.source_ref:
        source["ref"] = a.source_ref
    inherited = STAGES[:STAGES.index(a.start_stage)] if a.start_stage else []
    tid, d = _create(root, a.title, body, source, a.parent, a.type, inherited)
    if a.parent:
        # queued until someone runs it; `ADLC stage <id> <stage>` starts it
        append_event(root, tid, {"ev": "pause", "stage": a.start_stage or "intake", "reason": "not started"})
    else:
        append_event(root, tid, {"ev": "stage", "stage": a.start_stage or "intake"})
    print(json.dumps({"id": tid, "dir": str(d)}))


def cmd_stage(a):
    root = project_root(a.project)
    task_dir(root, a.id)
    append_event(root, a.id, {"ev": "stage", "stage": a.stage})
    print(f"{a.id} -> {a.stage}")


def cmd_pause(a):
    root = project_root(a.project)
    task_dir(root, a.id)
    status = derive(root, a.id)["status"]
    if status != "working":
        # only a task an agent is actively on can pause; a gate keeps waiting on the human
        print(f"{a.id} is {status}; not paused")
        return
    append_event(root, a.id, {"ev": "pause", "reason": a.reason or ""})
    print(f"{a.id} paused")


def _hash(f):
    return hashlib.sha256(f.read_bytes()).hexdigest() if f.exists() else None


def _load_followups(path):
    """Follow-up questions asked after Approve, so the dashboard can ask them too:
    [{id, question, options: [{label, description}], recommended: <option index>, multi: bool}]."""
    try:
        fus = json.loads(pathlib.Path(path).read_text())
    except (OSError, json.JSONDecodeError) as e:
        die(f"--followups: cannot read {path}: {e}")
    if not isinstance(fus, list) or len(fus) > 12:
        die("--followups: expected a JSON list of at most 12 questions")
    out, seen = [], set()
    for n, f in enumerate(fus, 1):
        opts = f.get("options") if isinstance(f, dict) else None
        if not (isinstance(f, dict) and str(f.get("id", "")).strip() and str(f.get("question", "")).strip()
                and isinstance(opts, list) and 1 <= len(opts) <= 6
                and all(isinstance(o, dict) and str(o.get("label", "")).strip() for o in opts)):
            die(f"--followups: question {n} needs an id, a question and 1-6 options, each with a label")
        if f["id"] in seen:
            die(f"--followups: id {f['id']} appears twice")
        seen.add(f["id"])
        rec = f.get("recommended", 0)
        if not isinstance(rec, int) or not 0 <= rec < len(opts):
            die(f"--followups: {f['id']}: recommended must be an option index")
        out.append({"id": str(f["id"]), "question": str(f["question"]), "recommended": rec,
                    "multi": bool(f.get("multi", False)),
                    "options": [{"label": str(o["label"]), "description": str(o.get("description", ""))}
                                for o in opts]})
    return out


def cmd_await(a):
    root = project_root(a.project)
    d = task_dir(root, a.id)
    ev = {"ev": "await", "gate": a.gate, "question": a.question or ""}
    if a.followups:
        ev["followups"] = _load_followups(a.followups)
    if a.artifact:
        # fingerprint what the human is shown, so approve can tell whether they edited it
        ev["artifact"], ev["artifact_sha"] = a.artifact, _hash(d / a.artifact)
    append_event(root, a.id, ev)
    print(f"{a.id} awaiting human ({a.gate})")
    if a.gate == "hard":
        # the reminder lands next to the AskUserQuestion call, where options tend to drift
        print("Ask the gate question alone, with exactly these options in this order: "
              "Approve | Explain simpler | Revise | Abort. Once Explain simpler has been chosen at this gate, "
              "ask again with Approve | Revise | Abort. Follow-ups come only after Approve.")


def _settle(artifact, gate, answers, note, by):
    """Append the gate's outcome to the approved artifact, so later stages read the settled version."""
    if not artifact.exists():
        return
    qs = {f["id"]: f["question"] for f in gate.get("followups", [])}
    where = "in the dashboard" if by == "dashboard" else "in the session"
    lines = ["", "", f"## Settled at the {gate['stage']} gate", ""]
    for x in answers:
        ans = ", ".join(x["answer"]) if isinstance(x["answer"], list) else x["answer"]
        how = "recommended; not answered" if x.get("recommended") else f"the human's answer, {where}"
        lines.append(f"- **{x['id']}** {qs.get(x['id'], '')}: {ans} ({how})")
    if note:
        lines += ["", f"Note from the human: {note}"]
    with open(artifact, "a") as f:
        f.write("\n".join(lines) + "\n")


def cmd_decide(a):
    root = project_root(a.project)
    d = task_dir(root, a.id)
    decision, note = a.decision, a.note or ""
    # The session and the dashboard can answer the same gate: the lock makes check-and-record one step,
    # so the first answer wins and the second is refused.
    with open(d / ".decide.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        st = derive(root, a.id)
        gate = st["gate"]
        if st["status"] != "awaiting-human" or not gate:
            last = st["decisions"][-1] if st["decisions"] else None
            follow = f"pick it up with `wait {a.id} --timeout 0`" if last and last.get("by") == "dashboard" \
                else f"see `show {a.id}`"
            die(f"{a.id} has no open gate" + (f": it was already answered ({last['decision']}, from the "
                f"{last.get('by', 'session')}); {follow} and follow that answer." if last else "."))
        if a.expect_opened and gate.get("opened") != a.expect_opened:
            die(f"{a.id}'s gate changed since this answer was given; nothing recorded.")
        if decision == "explain" and gate.get("kind") != "hard":
            die("Explain simpler is offered only at hard gates.")
        if decision == "explain" and gate.get("explained_at"):
            die(f"Explain simpler was already chosen at this gate ({gate['explained_at']}); "
                "it is offered again only when the gate reopens.")
        answers = []
        if a.answers:
            try:
                answers = json.loads(a.answers)
            except json.JSONDecodeError:
                die("--answers: expected JSON")
            ids = {f["id"] for f in gate.get("followups", [])}
            if not isinstance(answers, list) or not all(
                    isinstance(x, dict) and x.get("id") in ids and isinstance(x.get("answer"), (str, list))
                    for x in answers):
                die("--answers: expected [{id, answer}] for this gate's follow-ups")
        if decision == "approve" and gate.get("artifact") and _hash(d / gate["artifact"]) != gate.get("artifact_sha"):
            decision = "edit"  # approved after the human changed the artifact
        if decision in ("approve", "edit") and gate.get("followups"):
            # every follow-up gets an answer: the human's, else the recommended option
            given = {x["id"] for x in answers}
            for f in gate["followups"]:
                if f["id"] not in given:
                    answers.append({"id": f["id"], "answer": f["options"][f["recommended"]]["label"], "recommended": True})
        ev = {"ev": "decision", "decision": decision, "note": note, "by": a.by}
        if answers:
            ev["answers"] = answers
        append_event(root, a.id, ev)
        if decision in ("approve", "edit") and gate.get("artifact") and (answers or note):
            _settle(d / gate["artifact"], gate, answers, note, a.by)
    if decision == "edit":
        print(f"{a.id} decision: edit ({gate['artifact']} was changed by the human; re-read it before going on)")
    else:
        print(f"{a.id} decision: {decision}")


def cmd_wait(a):
    """Return dashboard decisions the session has not picked up yet, waiting for one if there is none.
    Each returned decision is marked picked up, so the next call does not return it again."""
    import time
    root = project_root(a.project)
    for tid in a.ids:
        task_dir(root, tid)
    deadline = None if a.timeout is None else time.monotonic() + a.timeout
    while True:
        found = []
        for tid in a.ids:
            pd = derive(root, tid).get("pending_decision")
            if pd:
                append_event(root, tid, {"ev": "ack"})
                found.append({"id": tid, **pd})
        if found or (deadline is not None and time.monotonic() >= deadline):
            print(json.dumps(found, indent=2))
            return
        time.sleep(1)


def cmd_test(a):
    root = project_root(a.project)
    task_dir(root, a.id)
    append_event(root, a.id, {"ev": "test", "result": a.result, "note": a.note or ""})
    st = derive(root, a.id)
    cfg = load_config(root)
    print(json.dumps({"result": a.result, "test_failures": st["test_failures"],
                      "impl_loops": st["impl_loops"], "max_test_loops": cfg["max_test_loops"]}))


def cmd_set(a):
    root = project_root(a.project)
    task_dir(root, a.id)
    try:
        value = json.loads(a.value)
    except json.JSONDecodeError:
        value = a.value
    append_event(root, a.id, {"ev": "set", "key": a.key, "value": value})
    print(f"{a.id} {a.key} = {json.dumps(value)}")


def cmd_status(a):
    root = project_root(a.project)
    task_dir(root, a.id)
    append_event(root, a.id, {"ev": "status", "status": a.status, "note": a.note or ""})
    print(f"{a.id} status: {a.status}")
    # roll up: a split parent is done once every child is done or aborted
    parent = derive(root, a.id)["parent"]
    if parent and a.status in ("done", "aborted"):
        pst = derive(root, parent)
        kids = [derive(root, c)["status"] for c in pst["children"]]
        if pst["status"] == "split" and all(k in ("done", "aborted") for k in kids):
            append_event(root, parent, {"ev": "status", "status": "done", "note": "all subtasks finished"})
            print(f"{parent} status: done (all subtasks finished)")


def cmd_config_set(a):
    root = project_root(a.project)
    f = adlc_dir(root) / "config.json"
    cfg = json.loads(f.read_text())
    try:
        value = json.loads(a.value)
    except json.JSONDecodeError:
        value = a.value
    node = cfg
    *path, last = a.key.split(".")
    for k in path:
        node = node.setdefault(k, {})
    node[last] = value
    f.write_text(json.dumps(cfg, indent=2) + "\n")
    print(f"config {a.key} = {json.dumps(value)}")


def cmd_worktree(a):
    root = project_root(a.project)
    d = task_dir(root, a.id)
    cfg = load_config(root)
    st = derive(root, a.id)
    if st["worktree"] and pathlib.Path(st["worktree"]).exists():
        print(json.dumps({"branch": st["branch"], "worktree": st["worktree"], "base_sha": st["base_sha"]}))
        return
    base = cfg["base_branch"]
    git("fetch", "origin", base, cwd=root, check=False)
    has_remote = git("rev-parse", "--verify", "--quiet", f"origin/{base}", cwd=root, check=False)
    start = f"origin/{base}" if has_remote else base
    branch = f"{cfg['branch_prefix']}{a.id.lower()}-{slugify(st['title'])}"
    wt_root = pathlib.Path(cfg["worktree_root"]).expanduser() if cfg["worktree_root"] else HOME / "worktrees"
    wt = wt_root / root.name / a.id
    wt.parent.mkdir(parents=True, exist_ok=True)
    git("worktree", "add", "-b", branch, str(wt), start, cwd=root)
    base_sha = git("rev-parse", "HEAD", cwd=wt)
    for k, v in (("branch", branch), ("worktree", str(wt)), ("base_sha", base_sha)):
        append_event(root, a.id, {"ev": "set", "key": k, "value": v})
    print(json.dumps({"branch": branch, "worktree": str(wt), "base_sha": base_sha, "task_dir": str(d)}))


def _worktree_tree(wt):
    """Tree object of the worktree exactly as it is now (tracked + untracked, honoring .gitignore).
    Built in a throwaway index, so the worktree's real staging area is untouched. The index starts
    empty, so git hashes every file's content: a copy of the real index would carry cached sizes and
    timestamps, and a same-size edit could then pass as unchanged and drop out of the snapshot."""
    tmp = pathlib.Path(wt).parent / f".adlc-index-{os.getpid()}"
    tmp.unlink(missing_ok=True)
    try:
        env = {"GIT_INDEX_FILE": str(tmp)}
        git("add", "-A", cwd=wt, env=env)
        return git("write-tree", cwd=wt, env=env)
    finally:
        tmp.unlink(missing_ok=True)


def _require_worktree(st):
    if not st["worktree"] or not pathlib.Path(st["worktree"]).exists():
        die(f"{st['id']} has no worktree yet (created at the plan stage)")
    return st["worktree"]


def cmd_snapshot(a):
    root = project_root(a.project)
    st = derive(root, a.id)
    tree = _worktree_tree(_require_worktree(st))
    append_event(root, a.id, {"ev": "set", "key": "snapshot_tree", "value": tree})
    print(f"{a.id} snapshot {tree[:12]}")


def cmd_diff(a):
    """Diff of the worktree against the last snapshot (--since-snapshot) or the base commit.
    Always refreshes <task dir>/changes.diff with the full change against the base."""
    root = project_root(a.project)
    st = derive(root, a.id)
    wt = _require_worktree(st)
    now_tree = _worktree_tree(wt)
    full = git("diff", "--find-renames", st["base_sha"], now_tree, cwd=wt)
    (task_dir(root, a.id) / "changes.diff").write_text(full + ("\n" if full else ""))
    base = st.get("snapshot_tree") if a.since_snapshot else st["base_sha"]
    if a.since_snapshot and not base:
        die("no snapshot recorded; run `snapshot` before the loop")
    args = ["diff", "--find-renames"] + (["--stat"] if a.stat else []) + [base, now_tree]
    if a.path:
        args += ["--", *a.path]
    print(git(*args, cwd=wt) or "(no changes)")


WALK_DIFF_LINES = 150  # per file; the rest stays in changes.diff


def _loop_sections(report):
    """The last `## Loop` section of impl-report.md: its title, one entry per file, and the rest."""
    loops = list(re.finditer(r"^## Loop[^\n]*$", report, re.M))
    if not loops:
        return "", {}, {}
    sec = report[loops[-1].start():]
    title = sec.split("\n", 1)[0][3:].strip()
    files, other = {}, {}
    for m in re.finditer(r"^### (.+?)\n(.*?)(?=^### |\Z)", sec, re.M | re.S):
        head, body = m.group(1).strip(), m.group(2).strip()
        path = re.match(r"^`([^`]+)`$", head)
        (files if path else other)[path.group(1) if path else head.lower()] = body
    return title, files, other


def cmd_walkthrough(a):
    """This loop's change walkthrough: each changed file's implementer entry (What / Why / Approach / Risk)
    beside its diff, written to walkthrough.md for the dashboard. Prints a short digest for the chat,
    so the session shows one line per file instead of the diffs."""
    root = project_root(a.project)
    d = task_dir(root, a.id)
    st = derive(root, a.id)
    wt = _require_worktree(st)
    base = st.get("snapshot_tree")
    if not base:
        die("no snapshot recorded; run `snapshot` before the loop")
    now_tree = _worktree_tree(wt)
    full = git("diff", "--find-renames", st["base_sha"], now_tree, cwd=wt)
    (d / "changes.diff").write_text(full + ("\n" if full else ""))
    paths = [p for p in git("diff", "--find-renames", "--name-only", base, now_tree, cwd=wt).splitlines() if p]
    # not through git(): it strips the output, and the stat's first line starts with alignment spaces
    stat = subprocess.run(["git", "diff", "--find-renames", "--stat", base, now_tree], cwd=wt,
                          capture_output=True, text=True).stdout.rstrip()
    report = (d / "impl-report.md").read_text() if (d / "impl-report.md").exists() else ""
    title, entries, other = _loop_sections(report)
    label = title.split(":", 1)[1].strip() if ":" in title else ""
    paths = [p for p in entries if p in paths] + [p for p in paths if p not in entries]  # the implementer's order
    loop = st["impl_loops"]
    out = [f"# Walkthrough: loop {loop}" + (f" ({label})" if label else ""), "",
           "```", stat or "(no changes)", "```", ""]
    digest = [f"Loop {loop}" + (f" ({label})" if label else "") + f": {len(paths)} file{'s' if len(paths) != 1 else ''} changed"]
    for p in paths:
        entry = entries.get(p, "")
        diff = git("diff", "--find-renames", base, now_tree, "--", p, cwd=wt).splitlines()
        shown = diff[:WALK_DIFF_LINES]
        out += [f"## `{p}`", "", entry or "_No entry for this file in impl-report.md._", "", "```diff", *shown, "```"]
        if len(diff) > len(shown):
            out.append(f"_{len(diff) - len(shown)} more lines in changes.diff._")
        out.append("")
        what = re.search(r"\*\*What:\*\*\s*(.+)", entry)
        digest.append(f"- {p}: " + (what.group(1).strip() if what else "no entry in impl-report.md (ask why)"))
    for name, label in (("deviations from plan", "Deviations from plan"), ("tests", "Tests")):
        if other.get(name):
            out += [f"## {label}", "", other[name], ""]
    (d / "walkthrough.md").write_text("\n".join(out))
    dev = other.get("deviations from plan", "").strip()
    digest.append("Deviations: " + ("none" if not dev or dev.lower().startswith("none") else dev.splitlines()[0]))
    if other.get("tests"):
        digest.append("Tests: " + other["tests"].strip().splitlines()[0])
    digest.append(f"Walkthrough with every diff: {d / 'walkthrough.md'}")
    print("\n".join(digest))


def cmd_source_split(a):
    """GitHub write-back after an approved split: one sub-issue per subtask, linked to the parent issue."""
    root = project_root(a.project)
    st = derive(root, a.id)
    src = st["source"]
    if src.get("type") != "github":
        print(f"{a.id}: source is {src.get('type')}; subtasks stay local")
        return
    repo, parent_n = src["repo"], src["ref"]
    out = []
    for cid in st["children"]:
        c = derive(root, cid)
        if c["source"].get("type") == "github":
            continue  # already published
        body = (task_dir(root, cid) / "task.md").read_text().split("---\n", 2)[-1].strip()
        url = gh("issue", "create", "-R", repo, "--title", c["title"],
                 "--body", f"{body}\n\nPart of #{parent_n} · created by ADLC ({cid})", cwd=root)
        n = url.rstrip("/").rsplit("/", 1)[-1]
        issue_id = gh("api", f"repos/{repo}/issues/{n}", "--jq", ".id", cwd=root)
        linked = subprocess.run(["gh", "api", "-X", "POST", f"repos/{repo}/issues/{parent_n}/sub_issues",
                                 "-F", f"sub_issue_id={issue_id}"], cwd=root, capture_output=True, text=True)
        append_event(root, cid, {"ev": "set", "key": "source",
                                 "value": {"type": "github", "ref": n, "url": url, "repo": repo}})
        out.append({"id": cid, "issue": url, "linked_as_sub_issue": linked.returncode == 0})
    print(json.dumps(out, indent=2))


def cmd_source_close(a):
    """Write completion back to the task source.
    local: move the inbox file to <inbox>/done/.  github: comment the close-out summary on the issue
    (the PR's `Closes #N` closes the issue when it merges)."""
    root = project_root(a.project)
    st = derive(root, a.id)
    if st["source"].get("type") == "github":
        if not a.body_file:
            die("github source needs --body-file with the comment to post")
        url = gh("issue", "comment", st["source"]["ref"], "-R", st["source"]["repo"],
                 "--body-file", a.body_file, cwd=root)
        print(f"commented on #{st['source']['ref']}: {url}")
        return
    if st["source"].get("type") != "local":
        print(f"{a.id}: source is {st['source'].get('type')}; nothing to write back")
        return
    f = root / st["source"]["ref"]
    if f.exists():
        dest = f.parent / "done" / f.name
        dest.parent.mkdir(exist_ok=True)
        shutil.move(str(f), dest)
        print(f"moved {f.relative_to(root)} -> {dest.relative_to(root)}")


def cmd_path(a):
    root = project_root(a.project)
    print(task_dir(root, a.id))


# Bring an open dashboard tab to the front, one script per browser: a script naming a browser's own
# commands compiles only where that browser is installed, so each runs only while its browser runs.
# Each prints "ok" when it found a dashboard tab.
_FOCUS_TAB = {
    "Safari": """
on run argv
  tell application "Safari"
    repeat with w in windows
      repeat with t in tabs of w
        try
          set u to URL of t
          if u starts with ("http://localhost:" & item 1 of argv) or u starts with ("http://127.0.0.1:" & item 1 of argv) then
            set current tab of w to t
            set index of w to 1
            activate
            return "ok"
          end if
        end try
      end repeat
    end repeat
  end tell
  return ""
end run
""",
    "Google Chrome": """
on run argv
  tell application "Google Chrome"
    repeat with w in windows
      set i to 0
      repeat with t in tabs of w
        set i to i + 1
        try
          set u to URL of t
          if u starts with ("http://localhost:" & item 1 of argv) or u starts with ("http://127.0.0.1:" & item 1 of argv) then
            set active tab index of w to i
            set index of w to 1
            activate
            return "ok"
          end if
        end try
      end repeat
    end repeat
  end tell
  return ""
end run
""",
}


def _focus_dashboard_tab(port):
    """Return the browser whose dashboard tab is now in front, or "" when no running browser has one."""
    for app, script in _FOCUS_TAB.items():
        if subprocess.run(["pgrep", "-xq", app]).returncode != 0:
            continue  # not running: never launch a browser just to look
        r = subprocess.run(["osascript", "-", str(port)], input=script, capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip() == "ok":
            return app
    return ""


def cmd_open_doc(a):
    """Show a task document in the dashboard, reusing an open dashboard tab when there is one."""
    import time
    import urllib.parse
    import urllib.request
    root = project_root(a.project)
    task_dir(root, a.id)
    base = f"http://localhost:{a.port}"
    try:
        urllib.request.urlopen(f"{base}/api/state", timeout=2).close()
    except OSError:
        print("dashboard not running; start it with /janus:dashboard")
        return
    # the request the dashboard tabs watch for: the visible one opens this document
    HOME.mkdir(parents=True, exist_ok=True)
    req = {"id": str(time.time_ns()), "t": time.time(), "project": str(root), "task": a.id, "art": a.name}
    tmp = HOME / "open-request.json.tmp"
    tmp.write_text(json.dumps(req))
    tmp.replace(HOME / "open-request.json")
    if sys.platform == "darwin":
        app = _focus_dashboard_tab(a.port)
        if app:
            print(f"showing {a.name} in the open dashboard tab ({app})")
            return
    url = f"{base}/?" + urllib.parse.urlencode({"project": str(root), "task": a.id, "art": a.name})
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    try:
        subprocess.run([opener, url], check=False)
        print(f"opened {a.name} in a new dashboard tab")
    except OSError:
        print(f"open this in a browser: {url}")


def _fmt_secs(s):
    s = int(s)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


def cmd_show(a):
    root = project_root(a.project)
    task_dir(root, a.id)
    st = rebuild(root, a.id)
    print(json.dumps(st, indent=2))


def cmd_gates(a):
    """Open gates, longest wait first: the session's gate queue."""
    root = project_root(a.project)
    ids = a.ids or [st["id"] for st in all_states(root)]
    now = dt.datetime.now(dt.timezone.utc)
    rows = []
    for tid in ids:
        task_dir(root, tid)
        st = derive(root, tid)
        g = st.get("gate")
        if st["status"] != "awaiting-human" or not g:
            continue
        opened = g.get("opened") or st["since"] or st["updated_at"]
        rows.append({"id": tid, "title": st["title"], "stage": g["stage"], "gate": g["kind"],
                     "question": g["question"], "artifact": g.get("artifact"), "opened": opened,
                     "waiting_s": int((now - parse_t(opened)).total_seconds())})
    rows.sort(key=lambda r: r["opened"])
    if a.json:
        print(json.dumps(rows, indent=2))
        return
    if not rows:
        print("no open gates")
        return
    for n, r in enumerate(rows):
        print(f"{'next' if n == 0 else '    '}  {r['id']:<6} {r['stage']:<9} {r['gate']:<10} "
              f"waiting {_fmt_secs(r['waiting_s']):>6}  {r['question']}")


def cmd_list(a):
    roots = [pathlib.Path(p["path"]) for p in load_registry()["projects"]] if a.all \
        else [project_root(a.project)]
    rows = []
    for r in roots:
        for st in all_states(r):
            if not a.include_final and st["status"] in FINAL_STATUSES:
                continue
            rows.append(st)
    if a.json:
        print(json.dumps(rows, indent=2))
        return
    if not rows:
        print("no tasks")
        return
    for st in rows:
        work = sum(v["work"] for v in st["stages"].values())
        wait = sum(v["wait"] for v in st["stages"].values())
        if st["mode"] and st["since"]:  # include the still-open interval
            live = (dt.datetime.now(dt.timezone.utc) - parse_t(st["since"])).total_seconds()
            work, wait = (work + live, wait) if st["mode"] == "work" else (work, wait + live)
        print(f"{st['project']:<16} {st['id']:<6} {st['stage'] or '-':<10} {st['status']:<15} "
              f"work {_fmt_secs(work):>6}  wait {_fmt_secs(wait):>6}  loops {st['impl_loops']}  "
              f"{st['title'][:50]}")


def main():
    p = argparse.ArgumentParser(prog="adlc.py", description=__doc__.split("\n")[0])
    p.add_argument("--project", help="project root (default: nearest .adlc/ or git toplevel)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="set up .adlc/ in this project and register it")
    s.add_argument("--base-branch")
    s.add_argument("--test-command")
    s.add_argument("--source-path", help="local inbox folder")
    s.add_argument("--source", choices=["local", "github"], help="task source type")
    s.add_argument("--repo", help="owner/name for the github source (default: origin)")
    s.set_defaults(fn=cmd_init)

    sub.add_parser("config", help="print merged config").set_defaults(fn=cmd_config)
    s = sub.add_parser("config-set", help="set a config key (dotted, e.g. gates.plan)")
    s.add_argument("key")
    s.add_argument("value")
    s.set_defaults(fn=cmd_config_set)
    sub.add_parser("intake-list", help="list source tasks not yet imported (inbox files or open issues)") \
        .set_defaults(fn=cmd_intake_list)

    s = sub.add_parser("intake-import", help="import an inbox file, or an issue number for github")
    s.add_argument("file", metavar="ref")
    s.set_defaults(fn=cmd_intake_import)

    s = sub.add_parser("create", help="create a task (subtasks, or tasks from other sources)")
    s.add_argument("--title", required=True)
    s.add_argument("--body-file")
    s.add_argument("--parent")
    s.add_argument("--type")
    s.add_argument("--source-type")
    s.add_argument("--source-ref")
    s.add_argument("--start-stage", choices=STAGES)
    s.set_defaults(fn=cmd_create)

    s = sub.add_parser("stage", help="enter a stage")
    s.add_argument("id")
    s.add_argument("stage", choices=STAGES)
    s.set_defaults(fn=cmd_stage)

    s = sub.add_parser("pause", help="pause a working task (stops its clock); `stage` resumes it")
    s.add_argument("id")
    s.add_argument("--reason")
    s.set_defaults(fn=cmd_pause)

    s = sub.add_parser("await", help="open a human gate (starts the wait clock)")
    s.add_argument("id")
    s.add_argument("--gate", required=True, choices=["hard", "light", "escalation"])
    s.add_argument("--question")
    s.add_argument("--artifact", help="file in the task dir being approved (e.g. plan.md)")
    s.add_argument("--followups", metavar="FILE",
                   help="JSON file: the follow-up questions asked after Approve, so the dashboard asks them too")
    s.set_defaults(fn=cmd_await)

    s = sub.add_parser("decide", help="record the human's gate decision")
    s.add_argument("id")
    s.add_argument("decision", choices=DECISIONS)
    s.add_argument("--note")
    s.add_argument("--by", choices=["session", "dashboard"], default="session")
    s.add_argument("--answers", help="JSON [{id, answer}]: the human's answers to the gate's follow-ups")
    s.add_argument("--expect-opened", help="refuse unless the open gate is the one opened at this time")
    s.set_defaults(fn=cmd_decide)

    s = sub.add_parser("wait", help="dashboard decisions not picked up yet; waits for one if there is none")
    s.add_argument("ids", nargs="+")
    s.add_argument("--timeout", type=float, help="seconds to wait (0: just check); default: until one arrives")
    s.set_defaults(fn=cmd_wait)

    s = sub.add_parser("test", help="record a test run result")
    s.add_argument("id")
    s.add_argument("result", choices=["pass", "fail"])
    s.add_argument("--note")
    s.set_defaults(fn=cmd_test)

    s = sub.add_parser("set", help="set a field (type, summary, pr_url, metrics.<name>, ...)")
    s.add_argument("id")
    s.add_argument("key")
    s.add_argument("value")
    s.set_defaults(fn=cmd_set)

    s = sub.add_parser("status", help="set task status")
    s.add_argument("id")
    s.add_argument("status", choices=["done", "split", "aborted", "blocked"])
    s.add_argument("--note")
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("worktree", help="create the task's branch and git worktree")
    s.add_argument("id")
    s.set_defaults(fn=cmd_worktree)

    s = sub.add_parser("snapshot", help="record the worktree's current state (before an implement loop)")
    s.add_argument("id")
    s.set_defaults(fn=cmd_snapshot)

    s = sub.add_parser("walkthrough", help="write this loop's walkthrough.md (entries beside diffs); print a digest")
    s.add_argument("id")
    s.set_defaults(fn=cmd_walkthrough)

    s = sub.add_parser("diff", help="show changes in the worktree; refreshes changes.diff in the task dir")
    s.add_argument("id")
    s.add_argument("--since-snapshot", action="store_true", help="only what changed since `snapshot`")
    s.add_argument("--stat", action="store_true")
    s.add_argument("path", nargs="*", help="limit to these paths")
    s.set_defaults(fn=cmd_diff)

    s = sub.add_parser("source-split", help="publish an approved split to the source (github sub-issues)")
    s.add_argument("id")
    s.set_defaults(fn=cmd_source_split)

    s = sub.add_parser("source-close", help="write completion back to the task source")
    s.add_argument("id")
    s.add_argument("--body-file", help="github: comment to post on the issue")
    s.set_defaults(fn=cmd_source_close)

    s = sub.add_parser("path", help="print a task's directory")
    s.add_argument("id")
    s.set_defaults(fn=cmd_path)

    s = sub.add_parser("open-doc", help="show a task document in the dashboard, reusing an open tab")
    s.add_argument("id")
    s.add_argument("name", help="document in the task dir, e.g. plan-explained.md")
    s.add_argument("--port", type=int, default=4777)
    s.set_defaults(fn=cmd_open_doc)

    s = sub.add_parser("gates", help="open gates, longest wait first (the session's gate queue)")
    s.add_argument("ids", nargs="*", help="only these tasks (default: every task in the project)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_gates)

    s = sub.add_parser("show", help="print a task's derived state")
    s.add_argument("id")
    s.set_defaults(fn=cmd_show)

    s = sub.add_parser("list", help="list tasks")
    s.add_argument("--all", action="store_true", help="every registered project")
    s.add_argument("--include-final", action="store_true", help="include done/split/aborted")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_list)

    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()

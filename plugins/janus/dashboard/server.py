#!/usr/bin/env python3
"""Janus dashboard: a local view of every registered project's tasks, where gates can be answered.

Serves index.html plus these endpoints, on 127.0.0.1 only:
  GET  /api/state                          all projects and their task states
  GET  /static/<file>                      the page's scripts and styles (dashboard/static)
  GET  /api/events                         Server-Sent Events: "change" whenever any task file changes
  GET  /api/artifact?project=<path>&id=<T-001>&name=<plan.md>   one task artifact (text)
  POST /api/decide                         answer an open gate, through `adlc.py decide`
  POST /api/hold, /api/release             put a task on hold, or resume it

Every PR_CHECK_S seconds it also has adlc.py check the open PRs of tasks waiting for a merge (gh), so a
merged PR, failing checks or a conflict show up without a session running.
Every write goes through adlc.py, the single writer of task state. A write from the page needs
the token this server put into the page it served, so another website open in the browser cannot
answer gates: it can send a request to localhost but cannot read the page to learn the token. Host and
Origin are checked too, against a site that points its own domain at 127.0.0.1.
"""
import argparse
import json
import os
import pathlib
import re
import secrets
import socketserver
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = pathlib.Path(__file__).resolve().parent
HOME = pathlib.Path(os.environ.get("ADLC_HOME", "~/.adlc")).expanduser()
ARTIFACTS = {"task.md", "analysis.md", "plan.md", "impl-report.md", "walkthrough.md", "test-report.md",
             "review.md", "pr.md", "closeout.md", "changes.diff", "analysis-explained.md", "plan-explained.md",
             "review-explained.md", "pr-explained.md", "human-steps.md", "findings.md"}
TASK_ID = re.compile(r"^T-\d+$")
# the page's own files: dashboard/static/<name>.js|.css, a plain name only, so no path leads elsewhere
STATIC_NAME = re.compile(r"^/static/([a-z][a-z0-9-]*\.(js|css))$")
STATIC_TYPES = {"js": "text/javascript; charset=utf-8", "css": "text/css; charset=utf-8"}
ADLC = HERE.parent / "scripts" / "adlc.py"
PR_CHECK_S = 120
TOKEN = secrets.token_urlsafe(24)  # new on every start; only pages this server served know it
DASHBOARD_DECISIONS = {"approve", "revise", "abort", "explain", "clarify"}
# pipeline order and the label each artifact gets in the viewer
# "document" is a doc task's document, read from its worktree (state.json names it)
DOC_ORDER = ["task.md", "analysis.md", "analysis-explained.md", "plan.md", "plan-explained.md", "document", "findings.md",
             "impl-report.md", "walkthrough.md",
             "human-steps.md", "changes.diff", "test-report.md", "review.md", "review-explained.md", "pr.md", "pr-explained.md", "closeout.md"]
DOC_LABELS = {"task.md": "Task", "analysis.md": "Analysis", "analysis-explained.md": "Analysis, simply", "plan.md": "Plan", "plan-explained.md": "Plan, simply",
              "document": "Document", "findings.md": "Findings",
              "impl-report.md": "Implementation", "walkthrough.md": "Walkthrough", "human-steps.md": "Your steps", "changes.diff": "Changes", "test-report.md": "Tests",
              "review.md": "Review", "review-explained.md": "Review, simply", "pr.md": "Pull request",
              "pr-explained.md": "Pull request, simply",
              "closeout.md": "Close-out"}
M = re.M


def _frontmatter(text):
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    return dict(re.findall(r"^(\w+):\s*(.+)$", m.group(1), M)) if m else {}


GIST_MAX = 200


def task_gist(d):
    """What the task is about in one sentence, so a human coming back to it knows at a glance: the
    analysis's `gist:`, else the first sentence of its Understanding, else a subtask's Goal line."""
    def first_sentence(text):
        text = re.sub(r"\s+", " ", re.sub(r"[*`_]", "", text)).strip()
        m = re.match(r"(.+?[.!?])(\s|$)", text)
        out = m.group(1) if m else text
        out = out[:1].upper() + out[1:]
        return out if len(out) <= GIST_MAX else out[:GIST_MAX - 1].rstrip() + "…"
    try:
        a = (d / "analysis.md").read_text(encoding="utf-8", errors="replace")
        g = _frontmatter(a).get("gist", "").strip().strip('"')
        if g:
            return first_sentence(g)
        m = re.search(r"^## Understanding\s*\n+(.+?)(?:\n\s*\n|\n#|\Z)", a, re.S | M)
        if m:
            return first_sentence(m.group(1))
    except OSError:
        pass
    try:
        m = re.search(r"^Goal:\s*(.+)$", (d / "task.md").read_text(encoding="utf-8", errors="replace"), M)
        if m:
            return first_sentence(m.group(1).split(" · ")[0])
    except OSError:
        pass
    return ""


def doc_summary(name, text):
    """One short line (+ tone: good | bad | warn | neutral) describing an artifact, for chips."""
    try:
        if name == "analysis.md":
            fm = _frontmatter(text)
            acs = len(re.findall(r"^\s*- \[[ xX]\] AC\d", text, M))
            bits = [fm.get("type"), fm.get("size") and f"size {fm['size']}",
                    "split" if fm.get("split") == "yes" else None, f"{acs} AC" if acs else None]
            return " · ".join(b for b in bits if b), "warn" if fm.get("clarity") == "gaps" else "neutral"
        if name == "plan.md":
            tcs = len(set(re.findall(r"^\|\s*(TC\d+)\s*\|", text, M)))
            dec = len(set(re.findall(r"\*\*D(\d+)\.", text)))
            return " · ".join(b for b in [f"{tcs} test cases" if tcs else None,
                                          f"{dec} decisions" if dec else None] if b), "neutral"
        if name == "impl-report.md":
            loops = len(re.findall(r"^## Loop", text, M))
            return f"{loops} loop{'s' if loops != 1 else ''}" if loops else "", "neutral"
        if name == "changes.diff":
            files = len(re.findall(r"^diff --git ", text, M))
            add = len(re.findall(r"^\+(?!\+\+ )", text, M))
            rem = len(re.findall(r"^-(?!-- )", text, M))
            return f"{files} files · +{add} −{rem}", "neutral"
        if name == "test-report.md":
            r = re.search(r"^RESULT:\s*(PASS|FAIL)", text, M)
            c = re.search(r"(\d+) passed, (\d+) failed", text)
            if not r:
                return "", "neutral"
            total = f" {c.group(1)}/{int(c.group(1)) + int(c.group(2))}" if c else ""
            base = re.search(r"^Latest base:\s*(.+?)\s*$", text, M)
            collides = base and re.search(r"conflict|tests fail", base.group(1))
            note = " · collides with the latest base" if collides else ""
            tone = "bad" if r.group(1) != "PASS" else "warn" if collides else "good"
            return f"{r.group(1)}{total}{note}", tone
        if name == "review.md":
            verdicts = re.findall(r"^Verdict:\s*(.+?)\s*$", text, M)
            sev = {}
            for fid, sv in re.findall(r"^\|\s*(F\d+)\s*\|\s*(blocker|major|minor|nit)\s*\|", text, M | re.I):
                sev[fid] = sv.lower()  # later rounds restate a finding; the last mention wins
            counts = [f"{n} {k}" for k in ("blocker", "major", "minor", "nit")
                      if (n := sum(1 for v in sev.values() if v == k))]
            v = verdicts[-1] if verdicts else ""
            tone = "good" if v.startswith("ship") else "bad" if v.startswith("rework") else "warn" if v else "neutral"
            return " · ".join(b for b in [v, ", ".join(counts)] if b), tone
        if name == "human-steps.md":
            n = len(re.findall(r"^\s*[-*] \[[ xX]\]", text, M))
            return (f"{n} step{'s' if n != 1 else ''}" if n else ""), "warn"
        if name == "task.md":
            m = re.search(r"/issues/(\d+)", text)
            if m:
                return f"issue #{m.group(1)}", "neutral"
            m = re.search(r"/browse/([A-Z][A-Z0-9_]+-\d+)", text)
            return (m.group(1), "neutral") if m else ("", "neutral")
        if name == "closeout.md":
            m = re.search(r"/pull(?:-requests)?/(\d+)", text)
            return f"PR #{m.group(1)}" if m else "", "good"
        if name == "pr.md":
            return _frontmatter(text).get("title", "")[:60], "neutral"
    except Exception:
        pass
    return "", "neutral"



def registry():
    f = HOME / "registry.json"
    return json.loads(f.read_text(encoding="utf-8")).get("projects", []) if f.exists() else []


DEFAULT_GATES = {"intake": "light", "analysis": "hard", "plan": "hard", "implement": "summary",
                 "test": "escalate", "review": "hard", "pr": "hard", "closeout": "light"}
DEFAULT_CURRENCY = {"code": "EUR", "per_usd": 0.934, "as_of": "ECB reference rate, 2026-12-21"}  # as in adlc.py
POLL_S = 0.25        # how often the event stream checks for file changes
HEARTBEAT_S = 15     # keeps idle connections from being dropped by the browser


def fingerprint():
    """Cheap signature of everything the dashboard shows: name, mtime and size of every task file.
    Only stats files, so checking it several times a second costs next to nothing."""
    sig = []
    for f in (HOME / "registry.json",):
        if f.exists():
            sig.append((f.name, f.stat().st_mtime_ns))
    for p in registry():
        for name in ("usage.json",):
            try:
                st = os.stat(os.path.join(p["path"], ".adlc", name))
                sig.append((p["path"], name, st.st_mtime_ns, st.st_size))
            except OSError:
                pass
        tdir = os.path.join(p["path"], ".adlc", "tasks")
        try:
            for task in os.scandir(tdir):
                if task.is_dir():
                    for f in os.scandir(task.path):
                        st = f.stat()
                        sig.append((f.path, st.st_mtime_ns, st.st_size))
        except OSError:
            continue
    return hash(tuple(sig))


def task_document(st):
    """A doc task's document in its worktree, or None: only a .md file that stays inside the worktree."""
    wt, rel = st.get("worktree"), st.get("document")
    if not wt or not rel or not str(rel).lower().endswith(".md"):
        return None
    base = pathlib.Path(wt).resolve()
    f = (base / rel).resolve()
    return f if base in f.parents else None


_adlc_mod, _manual_cache = None, {}
CLARIFY_MAX = 6000  # an answer is a few sentences; this only guards the page against a runaway file


def manual_of(d):
    """The task's manual steps (adlc.manual_steps) for a state.json written before adlc.py recorded them:
    read from its events, which adlc.py alone writes; cached until events.jsonl changes."""
    global _adlc_mod
    f = d / "events.jsonl"
    try:
        mtime = f.stat().st_mtime
    except OSError:
        return []
    hit = _manual_cache.get(f)
    if hit and hit[0] == mtime:
        return hit[1]
    if _adlc_mod is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("janus_adlc", ADLC)
        _adlc_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(_adlc_mod)
    steps = _adlc_mod.manual_steps(_adlc_mod.read_events(d))
    _manual_cache[f] = (mtime, steps)
    return steps


def state():
    projects = []
    for p in registry():
        root = pathlib.Path(p["path"])
        tasks = []
        tdir = root / ".adlc" / "tasks"
        if tdir.exists():
            for d in sorted(tdir.iterdir()):
                f = d / "state.json"
                if f.exists():
                    try:
                        st = json.loads(f.read_text(encoding="utf-8"))
                    except json.JSONDecodeError:
                        continue  # mid-write; next poll picks it up
                    docs = []
                    for a in DOC_ORDER:
                        f = task_document(st) if a == "document" else d / a
                        if f and f.exists():
                            summary, tone = (st["document"], "neutral") if a == "document" \
                                else doc_summary(a, f.read_text(errors="replace", encoding="utf-8"))
                            docs.append({"name": a, "label": DOC_LABELS[a], "summary": summary, "tone": tone,
                                         "mtime": f.stat().st_mtime})
                    st["artifacts"] = [x["name"] for x in docs]
                    st["gist"] = task_gist(d)
                    if "manual" not in st:
                        st["manual"] = manual_of(d)
                    for c in st.get("clarifications") or []:  # the answers, written by an agent in clarify-<n>.md
                        cf = d / f"clarify-{c['n']}.md"
                        if cf.exists():
                            c["answer"] = cf.read_text(errors="replace", encoding="utf-8")[:CLARIFY_MAX]
                            c["answered_at"] = cf.stat().st_mtime
                    st["docs"] = docs
                    tasks.append(st)
        gates, currency = dict(DEFAULT_GATES), dict(DEFAULT_CURRENCY)
        try:
            cfg = json.loads((root / ".adlc" / "config.json").read_text(encoding="utf-8"))
            gates.update(cfg.get("gates", {}))
            currency.update(cfg.get("currency", {}))
        except (OSError, json.JSONDecodeError):
            pass
        projects.append({"name": p.get("name", root.name), "path": str(root),
                         "missing": not root.exists(), "tasks": tasks, "gates": gates,
                         "session_tokens": session_tokens(root), "currency": currency})
    return {"projects": projects}


def session_tokens(root):
    """Totals of the sessions that drove this project's tasks (adlc.py keeps them in usage.json)."""
    try:
        sessions = json.loads((root / ".adlc" / "usage.json").read_text(encoding="utf-8"))["sessions"]
    except (OSError, ValueError, KeyError):
        return None
    tot = {"new": 0, "cache_read": 0, "usd": 0, "unpriced": 0, "calls": 0, "context": 0, "sessions": len(sessions)}
    for e in sessions.values():
        tot["new"] += e.get("input", 0) + e.get("cache_write", 0) + e.get("output", 0)
        tot["context"] += e.get("input", 0) + e.get("cache_write", 0) + e.get("cache_read", 0)
        for k in ("cache_read", "usd", "unpriced", "calls"):
            tot[k] += e.get(k, 0)
    # what each model call read on average: a session's cost grows with calls x this
    tot["avg_context"] = tot.pop("context") // tot["calls"] if tot["calls"] else 0
    return tot


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, code, body, ctype):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def stream_changes(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        last, beat = None, time.monotonic()
        try:
            while True:
                fp = fingerprint()
                if fp != last:
                    self.wfile.write(b"event: change\ndata: {}\n\n")
                    self.wfile.flush()
                    last, beat = fp, time.monotonic()
                elif time.monotonic() - beat > HEARTBEAT_S:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    beat = time.monotonic()
                time.sleep(POLL_S)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return  # the page closed or reloaded

    def local_host(self):
        """The request names this server by a local name: refuses a foreign domain pointed at 127.0.0.1."""
        port = self.server.server_address[1]
        return self.headers.get("Host", "") in (f"localhost:{port}", f"127.0.0.1:{port}")

    def do_GET(self):
        u = urlparse(self.path)
        if not self.local_host():
            return self.send(403, "forbidden", "text/plain")
        if u.path in ("/", "/index.html"):
            page = (HERE / "index.html").read_text(encoding="utf-8").replace("__JANUS_TOKEN__", TOKEN)
            return self.send(200, page, "text/html; charset=utf-8")
        m = STATIC_NAME.match(u.path)
        if m and (HERE / "static" / m.group(1)).is_file():
            return self.send(200, (HERE / "static" / m.group(1)).read_bytes(), STATIC_TYPES[m.group(2)])
        if u.path == "/api/events":
            return self.stream_changes()
        if u.path == "/api/state":
            return self.send(200, json.dumps(state()), "application/json")
        if u.path == "/api/artifact":
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            known = {p["path"] for p in registry()}
            if q.get("project") not in known or not TASK_ID.match(q.get("id", "")) \
                    or q.get("name") not in ARTIFACTS | {"document"}:
                return self.send(404, "not found", "text/plain")
            f = pathlib.Path(q["project"]) / ".adlc" / "tasks" / q["id"] / q["name"]
            if q["name"] == "document":
                try:
                    f = task_document(json.loads((f.parent / "state.json").read_text(encoding="utf-8")))
                except (OSError, ValueError):
                    f = None
            if not f or not f.exists():
                return self.send(404, "not found", "text/plain")
            return self.send(200, f.read_text(encoding="utf-8"), "text/plain; charset=utf-8")
        self.send(404, "not found", "text/plain")


    def do_POST(self):
        def reply(code, **body):
            self.send(code, json.dumps(body), "application/json")
        port = self.server.server_address[1]
        origin = self.headers.get("Origin")
        if not self.local_host() or (origin and origin not in (f"http://localhost:{port}", f"http://127.0.0.1:{port}")) \
                or not secrets.compare_digest(self.headers.get("X-Janus-Token", ""), TOKEN):
            return reply(403, error="forbidden")
        route = urlparse(self.path).path
        if route not in ("/api/decide", "/api/hold", "/api/release"):
            return reply(404, error="not found")
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if not 0 < n <= 64_000 or not self.headers.get("Content-Type", "").startswith("application/json"):
                return reply(400, error="expected a JSON body")
            q = json.loads(self.rfile.read(n))
        except (ValueError, json.JSONDecodeError):
            return reply(400, error="expected a JSON body")
        project, tid, decision = q.get("project"), q.get("id", ""), q.get("decision")
        note, opened = str(q.get("note") or "").strip(), q.get("opened")
        if project not in {p["path"] for p in registry()} or not TASK_ID.match(tid):
            return reply(400, error="unknown project or task")
        if route != "/api/decide":
            return self.hold(reply, route, project, tid, q, note)
        if decision not in DASHBOARD_DECISIONS:
            return reply(400, error="unknown decision")
        if decision == "clarify" and not note:
            return reply(400, error="Say what you want to know.")
        if decision == "revise" and not note:
            return reply(400, error="Say what should change: Revise needs feedback.")
        cmd = [sys.executable, str(ADLC), "--project", project, "decide", tid, decision,
               "--note", note, "--by", "dashboard"]
        if opened:
            cmd += ["--expect-opened", str(opened)]
        if decision == "clarify" and q.get("about"):
            cmd += ["--about", str(q["about"])]  # adlc.py checks it is one of the gate's questions
        answers = q.get("answers")
        if decision == "approve" and answers:
            if not isinstance(answers, list):
                return reply(400, error="answers must be a list")
            cmd += ["--answers", json.dumps(answers)]  # adlc.py checks them against the gate's follow-ups
        # Done at a your-turn gate runs its check (adlc.py allows it 120 s), so it gets longer than other answers
        self.run_adlc(reply, cmd, timeout=150 if decision == "approve" else 20)

    def hold(self, reply, route, project, tid, q, note):
        """Hold a task (it depends on another task, or needs a test only a human can do), or release it."""
        cmd = [sys.executable, str(ADLC), "--project", project]
        if route == "/api/release":
            cmd += ["release", tid, "--by", "dashboard"]
        else:
            kind, on = q.get("kind"), q.get("on") or ""
            if kind == "task":
                if not TASK_ID.match(on):
                    return reply(400, error="Pick the task it waits on.")
                cmd += ["hold", tid, "--on", on] + (["--reason", note] if note else [])
            elif kind in ("human-test", "other"):
                if not note:
                    return reply(400, error="Say what to test." if kind == "human-test" else "Say why it is on hold.")
                cmd += ["hold", tid, "--human-test" if kind == "human-test" else "--reason", note]
            else:
                return reply(400, error="unknown hold reason")
            cmd += ["--by", "dashboard"]
        self.run_adlc(reply, cmd)

    def run_adlc(self, reply, cmd, timeout=20):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace")
        except subprocess.TimeoutExpired:
            return reply(500, error="recording it timed out")
        if r.returncode != 0:
            msg = (r.stderr or r.stdout).strip().removeprefix("adlc: ")
            if msg.startswith("Not done yet:"):
                return reply(409, error=msg)  # a your-turn check that failed: its output, as it stands
            # adlc.py writes for the session; after the ";" come instructions only the session can follow
            return reply(409, error=msg.split("; ")[0].rstrip(".") + ".")
        return reply(200, ok=True, message=r.stdout.strip())


class Server(ThreadingHTTPServer):
    daemon_threads = True  # open event streams must not keep the server from exiting

    def server_bind(self):
        # the standard bind looks up 127.0.0.1's host name, which can stall for a long time on macOS;
        # this server answers only on localhost, so the name is known
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "localhost", self.server_address[1]


def follow_prs():
    """Have adlc.py check the PRs of tasks waiting for a merge, in every registered project, now and then."""
    while True:
        for p in registry():
            tdir = pathlib.Path(p["path"]) / ".adlc" / "tasks"
            try:
                waiting = any(json.loads((d / "state.json").read_text(encoding="utf-8")).get("status") == "awaiting-merge"
                              for d in tdir.iterdir() if (d / "state.json").exists())
            except (OSError, ValueError):
                continue
            if waiting:
                try:
                    subprocess.run([sys.executable, str(ADLC), "--project", p["path"], "pr-check"],
                                   capture_output=True, timeout=300, encoding="utf-8", errors="replace")
                except subprocess.TimeoutExpired:
                    pass
        time.sleep(PR_CHECK_S)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", type=int, default=4777)
    a = ap.parse_args()
    try:
        srv = Server(("127.0.0.1", a.port), Handler)
    except OSError as e:
        print(f"port {a.port} unavailable ({e}); is the dashboard already running?", file=sys.stderr)
        sys.exit(2)
    threading.Thread(target=follow_prs, daemon=True).start()  # GitHub through gh, Bitbucket through its API
    print(f"Janus dashboard on http://localhost:{a.port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()

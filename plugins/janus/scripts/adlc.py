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
import base64
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import shutil
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt

STAGES = ["intake", "analysis", "plan", "implement", "test", "review", "pr", "closeout"]
DECISIONS = ["approve", "edit", "revise", "abort", "explain", "clarify"]  # explain, clarify: the gate stays open
FINAL_STATUSES = ["done", "split", "aborted"]
AGENTS = ["analyst", "planner", "implementer", "author", "tester", "reviewer", "explainer", "writer"]
MODEL_ALIASES = ["opus", "sonnet", "haiku", "fable"]  # what the Agent tool's model parameter takes
HOME = pathlib.Path(os.environ.get("ADLC_HOME", "~/.adlc")).expanduser()

DEFAULT_CONFIG = {
    "task_source": {"type": "local", "path": ".adlc/inbox"},
    # where PRs go: auto reads the origin remote (github.com or bitbucket.org); or {"type", "repo": "owner/name"}
    "code_host": {"type": "auto"},
    "base_branch": "main",
    "branch_prefix": "adlc/",
    "worktree_root": "",            # empty = <ADLC_HOME>/worktrees
    "test_command": "",
    "max_test_loops": 3,
    "max_review_rounds": 2,
    "gate_answers": "terminal",     # terminal: the session asks each gate | dashboard: answered in the dashboard
    # costs are priced in USD (what the API bills) and shown in this currency; per_usd = units per 1 USD
    "currency": {"code": "EUR", "per_usd": 0.934, "as_of": "ECB reference rate, 2026-12-21"},
    # the model each agent runs on: an alias the Agent tool takes, or "" for the session's own model
    "models": {
        "analyst": "", "planner": "", "implementer": "sonnet", "author": "", "reviewer": "",
        "tester": "sonnet", "explainer": "sonnet", "writer": "sonnet",
    },
    # Explain simpler at hard gates: ask (when the human chooses it) | auto (written as soon as the gate opens)
    "explain": {"analysis": "ask", "plan": "ask", "review": "ask", "pr": "ask"},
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
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def die(msg, code=1):
    print(f"adlc: {msg}", file=sys.stderr)
    sys.exit(code)


def git(*args, cwd=None, check=True, env=None):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                       env={**os.environ, **env} if env else None, encoding="utf-8", errors="replace")
    if check and r.returncode != 0:
        die(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip()


def gh(*args, cwd=None):
    r = subprocess.run(["gh", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        die(f"gh {' '.join(args[:3])} failed: {r.stderr.strip()}")
    return r.stdout.strip()


def gh_repo(root, cfg):
    """owner/name of the GitHub task source: config task_source.repo, else the origin remote."""
    return cfg["task_source"].get("repo") or gh("repo", "view", "--json", "nameWithOwner",
                                                 "--jq", ".nameWithOwner", cwd=root)


LABEL_TYPES = {"bug": "bug", "enhancement": "feature", "feature": "feature", "refactor": "refactor",
               "documentation": "docs", "docs": "docs", "chore": "chore", "spike": "spike"}


# ---------- Jira (task source) and Bitbucket Cloud (code host) ----------
# Both are reached through their REST APIs with an Atlassian API token, read from the environment and never
# stored: JIRA_EMAIL + JIRA_API_TOKEN, and BITBUCKET_API_TOKEN (its email: BITBUCKET_EMAIL, else JIRA_EMAIL).

JIRA_TYPES = {"bug": "bug", "story": "feature", "feature": "feature", "improvement": "feature",
              "new feature": "feature", "epic": "feature", "spike": "spike", "chore": "chore",
              "documentation": "docs"}
JIRA_KEY = re.compile(r"^[A-Z][A-Z0-9_]+-\d+$")
BITBUCKET_API = "https://api.bitbucket.org/2.0"
BITBUCKET_PR = re.compile(r"bitbucket\.org/([^/]+)/([^/]+)/pull-requests/(\d+)")
# Bitbucket Server / Data Center: <base>/projects/<PROJECT>/repos/<repo>/pull-requests/<n>, the base with any context path
SERVER_PR = re.compile(r"^(https?://[^?#]+?)/projects/([^/]+)/repos/([^/]+)/pull-requests/(\d+)")


class HttpError(Exception):
    pass


def _tls():
    """The system's trusted CAs, plus an internal CA bundle when SSL_CERT_FILE or REQUESTS_CA_BUNDLE names one:
    self-hosted servers often use a company CA, and Atlassian Cloud still needs the public ones."""
    ctx = ssl.create_default_context()
    for var in ("REQUESTS_CA_BUNDLE", "SSL_CERT_FILE"):
        if os.environ.get(var):
            try:
                ctx.load_verify_locations(cafile=os.environ[var])
            except (OSError, ssl.SSLError) as e:
                raise HttpError(f"{var}={os.environ[var]} is not a readable CA bundle: {e}")
    return ctx


def _http(method, url, auth=None, body=None, timeout=30, bearer=None):
    """JSON over HTTPS with basic auth (email, token) or a bearer token. Raises HttpError with the status and the
    start of the reply."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Accept": "application/json"})
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if auth:
        req.add_header("Authorization", "Basic " + base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode())
    if bearer:
        req.add_header("Authorization", f"Bearer {bearer}")
    try:
        ctx = _tls() if url.startswith("https:") else None
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raise HttpError(f"HTTP {e.code} from {method} {url.split('?')[0]}: "
                        f"{e.read().decode('utf-8', 'replace')[:300].strip()}")
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise HttpError(f"{method} {url.split('?')[0]}: {e}")
    try:
        return json.loads(raw) if raw.strip() else {}
    except ValueError:
        raise HttpError(f"{method} {url.split('?')[0]} gave no JSON")


def _env_auth(email_vars, token_var):
    email = next((os.environ[v] for v in email_vars if os.environ.get(v)), None)
    token = os.environ.get(token_var)
    return (email, token) if email and token else None


def _jira_site(cfg):
    site = (cfg["task_source"].get("site") or "").rstrip("/")
    if not site:
        die("the jira source needs its site: adlc.py init --source jira --site https://<yours>.atlassian.net")
    return site


def _jira(cfg, method, path, body=None):
    auth = _env_auth(["JIRA_EMAIL"], "JIRA_API_TOKEN")
    if not auth:
        die("Jira needs JIRA_EMAIL (your Atlassian account email) and JIRA_API_TOKEN (an API token from "
            "https://id.atlassian.com/manage-profile/security/api-tokens) in the environment")
    try:
        return _http(method, f"{_jira_site(cfg)}/rest/api/2/{path}", auth, body)
    except HttpError as e:
        die(f"Jira: {e}")


def _md_inline(t):
    t = re.sub(r"`([^`]+)`", r"{{\1}}", t)
    t = re.sub(r"\*\*(.+?)\*\*", r"*\1*", t)
    return re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"[\1|\2]", t)


def _md_to_jira(md):
    """The Markdown Janus writes (headings, lists, tables, code, bold, links) as Jira wiki markup."""
    sep = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")
    lines, out, code = md.splitlines(), [], False
    for i, line in enumerate(lines):
        if line.strip().startswith("```"):
            out.append("{code}")
            code = not code
            continue
        if code:
            out.append(line)
            continue
        if sep.match(line) and "|" in line:
            continue
        if line.strip().startswith("|"):
            cells = [_md_inline(c.strip()) for c in line.strip().strip("|").split("|")]
            head = i + 1 < len(lines) and sep.match(lines[i + 1]) and "|" in lines[i + 1]
            out.append(("||" + "||".join(cells) + "||") if head else ("|" + "|".join(cells) + "|"))
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m:
            out.append(f"h{len(m.group(1))}. {_md_inline(m.group(2))}")
            continue
        m = re.match(r"^(\s*)([-*]|\d+\.)\s+(.*)$", line)
        if m:
            mark = "#" if m.group(2)[0].isdigit() else "*"
            out.append(mark * (len(m.group(1)) // 2 + 1) + " " + _md_inline(m.group(3)))
            continue
        out.append(_md_inline(line))
    return "\n".join(out)


def _code_host(root, cfg):
    """{"type": github | bitbucket | bitbucket-server | unknown, "repo": "owner/name", "url": server base}: the
    config, filled in from the origin remote."""
    h = dict(cfg.get("code_host") or {})
    if h.get("type", "auto") == "auto" or not h.get("repo"):
        url = git("remote", "get-url", "origin", cwd=root, check=False) or ""
        found = _host_of_remote(url)
        if found and h.get("type", "auto") in ("auto", found["type"]):
            for k, v in found.items():
                h[k] = v if k == "type" else h.get(k) or v
    if h.get("type", "auto") == "auto":
        h["type"] = "unknown"
    return h


def _host_of_remote(url):
    m = re.search(r"(github\.com|bitbucket\.org)[:/]+([^/]+)/([^/]+?)(?:\.git)?/?$", url)
    if m:
        return {"type": "github" if m.group(1) == "github.com" else "bitbucket", "repo": f"{m.group(2)}/{m.group(3)}"}
    # Bitbucket Server over HTTPS: https://host[:port][/context]/scm/<PROJECT>/<repo>.git (any user@ dropped)
    m = re.match(r"^(https?)://(?:[^@/]+@)?([^/]+)(/.*?)?/scm/([^/]+)/([^/]+?)(?:\.git)?/?$", url)
    if m:
        return {"type": "bitbucket-server", "url": f"{m.group(1)}://{m.group(2)}{m.group(3) or ''}",
                "repo": f"{m.group(4)}/{m.group(5)}"}
    # over SSH on Bitbucket Server's port: ssh://git@host:7999/<project>/<repo>.git. The web address can't be
    # read from it; https://<host> is a guess that code_host.url corrects.
    m = re.match(r"^ssh://(?:[^@/]+@)?([^/:]+):7999/([^/]+)/([^/]+?)(?:\.git)?/?$", url)
    if m:
        return {"type": "bitbucket-server", "url": f"https://{m.group(1)}", "url_guessed": True,
                "repo": f"{m.group(2)}/{m.group(3)}"}
    return None


def _server_token():
    return os.environ.get("BITBUCKET_SERVER_TOKEN")


def _server_repo_api(h):
    project, repo = h["repo"].split("/", 1)
    return f"{h['url'].rstrip('/')}/rest/api/1.0/projects/{project}/repos/{repo}"


def _server_pr_view(url):
    m = SERVER_PR.match(url)
    token = _server_token()
    if not token:
        return {"error": "no BITBUCKET_SERVER_TOKEN: tell Janus when the PR merges (pr-check <id> --state merged)"}
    base, project, repo, n = m.groups()
    api = f"{base}/rest/api/1.0/projects/{project}/repos/{repo}/pull-requests/{n}"
    try:
        pr = _http("GET", api, bearer=token)
        sha = ((pr.get("fromRef") or {}).get("latestCommit"))
        builds = _http("GET", f"{base}/rest/build-status/1.0/commits/{sha}?limit=100", bearer=token).get("values", []) \
            if sha else []
        merge = _http("GET", api + "/merge", bearer=token) if pr.get("state") == "OPEN" else {}
    except HttpError as e:
        return {"error": str(e)}
    failed = sorted({b.get("name") or b.get("key") or "build" for b in builds
                     if b.get("state") in ("FAILED", "CANCELLED")})
    pending = any(b.get("state") == "INPROGRESS" for b in builds)
    conflicted = merge.get("conflicted") or merge.get("outcome") == "CONFLICTED"
    return {"state": {"OPEN": "OPEN", "MERGED": "MERGED"}.get(pr.get("state"), "CLOSED"),
            "mergeable": "CONFLICTING" if conflicted else "MERGEABLE" if merge else None,
            "checks": "fail" if failed else "pending" if pending else "pass" if builds else "none",
            "failed": failed}


def _bitbucket_auth():
    return _env_auth(["BITBUCKET_EMAIL", "JIRA_EMAIL"], "BITBUCKET_API_TOKEN")


def _bitbucket_pr_view(cfg, url):
    m = BITBUCKET_PR.search(url)
    if not m:
        return {"error": f"not a Bitbucket PR link: {url}"}
    auth = _bitbucket_auth()
    if not auth:
        return {"error": "no BITBUCKET_API_TOKEN: tell Janus when the PR merges (pr-check <id> --state merged)"}
    api = ((cfg.get("code_host") or {}).get("api") or BITBUCKET_API).rstrip("/")
    base = f"{api}/repositories/{m.group(1)}/{m.group(2)}/pullrequests/{m.group(3)}"
    try:
        pr = _http("GET", base, auth)
        statuses = _http("GET", base + "/statuses?pagelen=100", auth).get("values", [])
        diffstat = _http("GET", base + "/diffstat?pagelen=500", auth).get("values", [])
    except HttpError as e:
        return {"error": str(e)}
    failed = sorted({s.get("name") or s.get("key") or "build" for s in statuses
                     if s.get("state") in ("FAILED", "STOPPED")})
    pending = any(s.get("state") == "INPROGRESS" for s in statuses)
    return {"state": {"OPEN": "OPEN", "MERGED": "MERGED"}.get(pr.get("state"), "CLOSED"),
            "mergeable": "CONFLICTING" if any("conflict" in (d.get("status") or "") for d in diffstat) else "MERGEABLE",
            "checks": "fail" if failed else "pending" if pending else "pass" if statuses else "none",
            "failed": failed}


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
    cfg = json.loads(f.read_text(encoding="utf-8"))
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


def source_label(src):
    """What people call the task where it came from: "#105" for a GitHub issue, the key for a Jira issue,
    None for an inbox file, a manual task or an unpublished subtask (those go by their T-number)."""
    ref = str(src.get("ref") or "")
    if src.get("type") == "github" and ref.isdigit():
        return f"#{ref}"
    if src.get("type") == "jira" and ref:
        return ref
    return None


def task_name(st):
    """The task as a person reads it: "#105 (T-058)", or the T-number alone when it has no source ID."""
    return f"{st['label']} ({st['id']})" if st.get("label") else st["id"]


def _source_holders(root, src_type, ref):
    """Ids of the tasks whose source is this issue, read from their state.json (cheap: no re-derive)."""
    out = []
    for f in sorted((adlc_dir(root) / "tasks").glob("T-*/state.json")):
        try:
            src = json.loads(f.read_text(encoding="utf-8")).get("source") or {}
        except (OSError, ValueError):
            continue
        r = str(src.get("ref") or "")
        if src.get("type") == src_type and (r.upper() == ref.upper()):
            out.append(f.parent.name)
    return out


def resolve_id(root, given):
    """A task named by its T-number, its GitHub issue number (105 or #105) or its Jira key (PROJ-12).
    The T-number wins when both exist; an issue held by two tasks must be named by T-number."""
    s = str(given).strip()
    if re.fullmatch(r"[Tt]-\d+", s) and (adlc_dir(root) / "tasks" / s.upper()).exists():
        return s.upper()
    if (adlc_dir(root) / "tasks" / s).exists():
        return s
    n = s[1:] if s.startswith("#") else s
    if n.isdigit():
        hits = _source_holders(root, "github", n)
    elif re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*-\d+", n):
        hits = _source_holders(root, "jira", n)
    else:
        return s
    if len(hits) > 1:
        die(f"{s} is the source of {', '.join(hits)}: name the task by its T-number")
    return hits[0] if hits else s


def append_event(root, tid, ev):
    ev = {"t": now(), **ev}
    d = adlc_dir(root) / "tasks" / tid
    with open(d / "events.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(ev) + "\n")
    rebuild(root, tid)
    return ev


def read_events(d):
    f = d / "events.jsonl"
    if not f.exists():
        return []
    return [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines() if line.strip()]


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
        "kind": "code",           # code | doc (a document committed by PR) | research (findings, no PR)
        "document": None,         # doc tasks: the document's path in the worktree
        "parent": None,
        "children": [],
        "source": {},
        "stage": None,
        "status": "new",          # working | awaiting-human | awaiting-merge | paused | on-hold | done | split | aborted | blocked
        "mode": None,             # work | wait | hold | None (paused or final: the clock is stopped)
        "since": None,            # start of the current interval (for live timers)
        "gate": None,             # open gate: {stage, kind, question, artifact, opened}
        "pending_decision": None, # a dashboard decision the session has not picked up yet (`wait`)
        "hold": None,             # on hold: {kind: task|human-test|other, on, note, by, t, prev}; see `hold`
        "paused_at": None,
        "paused_reason": None,    # "session ended" | "not started" | the human's words
        "created_at": None,
        "updated_at": None,
        "finished_at": None,
        "stages": {s: {"work": 0, "wait": 0, "hold": 0, "visits": 0, "revisions": 0, "inherited": False}
                   for s in STAGES},
        "test_runs": 0,
        "test_failures": 0,
        "impl_loops": 0,
        "decisions": [],
        "clarifications": [],     # the human's questions at a gate: n, stage, about (a follow-up id or ""), question
        "metrics": {},
        "summary": "",
        "branch": None,
        "worktree": None,
        "base_sha": None,
        "pr_url": None,
        "pr": None,               # the open PR as last checked: {state, checks, mergeable, failed, problem}
        "tokens": None,           # {new, cache_read, input, cache_write, output, usd, unpriced, runs, by_stage}
    }
    last_t = None
    runs = {}                     # agent run id -> its latest usage event

    def close_interval(t):
        if last_t and st["stage"] and st["mode"]:
            secs = max(0, int((t - last_t).total_seconds()))
            st["stages"][st["stage"]][st["mode"]] += secs

    for ev in events:
        if ev["ev"] == "usage":   # token counts, recorded when an agent finishes: not a step, so no clock moves
            runs[ev["agent_id"]] = ev
            continue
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
            if ev.get("check"):
                st["gate"]["check"] = ev["check"]
            if ev.get("explain") == "auto":  # explained without being asked: Explain simpler is not offered again
                st["gate"]["explained_at"], st["gate"]["auto_explained"] = ev["t"], True
        elif kind == "decision":
            dec = ev["decision"]
            st["decisions"].append({"t": ev["t"], "stage": st["stage"], "decision": dec,
                                    "note": ev.get("note", ""), "by": ev.get("by", "session"),
                                    "answers": ev.get("answers", [])})
            if ev.get("by") == "dashboard":
                st["pending_decision"] = {"t": ev["t"], "stage": st["stage"], "decision": dec,
                                          "note": ev.get("note", ""), "answers": ev.get("answers", [])}
            if dec == "clarify":  # a question about the gate, answered by an agent in clarify-<n>.md
                n = len(st["clarifications"]) + 1
                st["clarifications"].append({"n": n, "stage": st["stage"], "about": ev.get("about", ""),
                                             "question": ev.get("note", ""), "t": ev["t"], "by": ev.get("by", "session")})
                if ev.get("by") == "dashboard":
                    st["pending_decision"].update({"n": n, "about": ev.get("about", "")})
                last_t = t
                st["updated_at"] = ev["t"]
                continue  # the gate stays open and the wait clock keeps running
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
        elif kind == "hold":
            # the human holds the task: no agent works on it, it asks nothing, its clock counts hold time
            st["hold"] = {"kind": ev.get("kind", "other"), "on": ev.get("on"), "note": ev.get("note", ""),
                          "by": ev.get("by", "session"), "t": ev["t"],
                          "prev": {"status": st["status"], "gate": st["gate"]}}
            st["status"], st["mode"], st["gate"] = "on-hold", "hold", None
            if ev.get("by") == "dashboard":
                st["pending_decision"] = {"t": ev["t"], "stage": st["stage"], "decision": "hold",
                                          "note": _hold_text(st["hold"]), "answers": []}
        elif kind == "release":
            prev = (st["hold"] or {}).get("prev") or {}
            if prev.get("status") == "awaiting-human" and prev.get("gate"):
                st["status"], st["mode"], st["gate"] = "awaiting-human", "wait", prev["gate"]  # the gate reopens
            else:  # nobody is driving it now: like a paused task, a session resumes it
                st["status"], st["mode"], st["gate"] = "paused", None, None
                st["paused_at"], st["paused_reason"] = ev["t"], "released from hold"
            st["hold"] = None
            if ev.get("by") == "dashboard":
                st["pending_decision"] = {"t": ev["t"], "stage": st["stage"], "decision": "resume",
                                          "note": "", "answers": []}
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
            if k == "pr_url" and v and st["stage"] == "pr" and st["status"] == "working":
                # the PR is open: what happens next is the human's merge, so the clock counts waiting
                st["status"], st["mode"] = "awaiting-merge", "wait"
                st["pr"] = {"state": "OPEN", "checks": None, "mergeable": None, "failed": [], "problem": None}
        elif kind == "pr":
            # a check of the open PR found something new (`pr-check`)
            pr = {**(st["pr"] or {}), **{k: ev.get(k) for k in ("state", "checks", "mergeable", "failed")}}
            before, pr["problem"] = (st["pr"] or {}).get("problem"), _pr_problem(pr)
            st["pr"] = pr
            if st["status"] == "awaiting-merge":
                if pr["state"] == "MERGED":
                    st["pending_decision"] = {"t": ev["t"], "stage": st["stage"], "decision": "merged",
                                              "note": "", "answers": []}
                elif pr["problem"] and pr["problem"] != before:
                    st["pending_decision"] = {"t": ev["t"], "stage": st["stage"], "decision": "pr-problem",
                                              "note": pr["problem"], "answers": []}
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
    if runs:
        tok = {**{k: 0 for k in SUM_KEYS}, "runs": len(runs), "by_stage": {}, "by_agent": {}}
        for ev in runs.values():
            ba = tok["by_agent"].setdefault((ev.get("agent") or "other").removeprefix("janus:"),
                                            {"new": 0, "cache_read": 0, "usd": 0, "runs": 0, "models": []})
            ba["runs"] += 1
            ba["new"] += _new(ev)
            ba["cache_read"] += ev.get("cache_read", 0)
            ba["usd"] += ev.get("usd", 0)
            ba["models"] = sorted(set(ba["models"]) | set(ev.get("models", [])))
            bs = tok["by_stage"].setdefault(ev.get("stage") or "other",
                                            {"new": 0, "cache_read": 0, "usd": 0, "runs": 0})
            bs["runs"] += 1
            for k in SUM_KEYS:
                tok[k] += ev.get(k, 0)
            bs["new"] += _new(ev)
            bs["cache_read"] += ev.get("cache_read", 0)
            bs["usd"] += ev.get("usd", 0)
        tok["new"] = _new(tok)
        st["tokens"] = tok
    st["label"] = source_label(st["source"])
    st["manual"] = manual_steps(events)
    return st


def manual_steps(events):
    """The work a person did by hand, oldest first: each your-turn gate (steps only they can do) and each
    hold for a human test, with its stage, what was asked, when it began and ended (None while open) and,
    for a your-turn gate, how it ended (done | couldn't | aborted)."""
    out, stage, turn, test = [], None, None, None
    for ev in events:
        kind = ev.get("ev")
        if kind == "stage" or (kind == "pause" and ev.get("stage")):
            stage = ev["stage"]
        elif kind == "await" and ev.get("gate") == "your-turn":
            turn = {"kind": "your-turn", "stage": stage, "what": ev.get("question", ""),
                    "from": ev["t"], "to": None, "outcome": None}
            out.append(turn)
        elif kind == "decision" and turn and ev.get("decision") != "explain":
            turn["to"] = ev["t"]
            turn["outcome"] = {"approve": "done", "revise": "couldn't", "abort": "aborted"}.get(ev["decision"], ev["decision"])
            turn = None
        elif kind == "hold" and ev.get("kind") == "human-test":
            test = {"kind": "human-test", "stage": stage, "what": ev.get("note", ""),
                    "from": ev["t"], "to": None, "outcome": None}
            out.append(test)
        elif kind == "release" and test:
            test["to"], test["outcome"], test = ev["t"], "done", None
        elif kind == "status" and ev.get("status") in ("aborted", "done"):
            for x in (turn, test):
                if x and not x["to"]:
                    x["to"], x["outcome"] = ev["t"], "aborted" if ev["status"] == "aborted" else "done"
            turn = test = None
    return out


def _pr_problem(pr):
    """What stops the PR from merging, in a few words, or None."""
    if pr.get("state") == "CLOSED":
        return "the PR was closed without merging"
    if pr.get("checks") == "fail":
        return "checks failed: " + ", ".join(pr.get("failed") or ["?"])
    if pr.get("mergeable") == "CONFLICTING":
        return "it conflicts with the base branch"
    return None


def _hold_text(h):
    if h["kind"] == "task":
        return f"waiting on {h['on']}" + (f": {h['note']}" if h.get("note") else "")
    if h["kind"] == "human-test":
        return "needs a human test" + (f": {h['note']}" if h.get("note") else "")
    return h.get("note") or "on hold"


def _not_on_hold(root, tid, doing):
    """Stop a command that would move a held task: the human holds it until they release it."""
    st = derive(root, tid)
    if st["status"] == "on-hold":
        die(f"{tid} is on hold ({_hold_text(st['hold'])}); nothing recorded. Do not {doing} for it; "
            f"it continues once the human releases it (Resume in the dashboard, or `release {tid}`).")
    return st


def rebuild(root, tid):
    st = derive(root, tid)
    d = adlc_dir(root) / "tasks" / tid
    tmp = d / "state.json.tmp"
    tmp.write_text(json.dumps(st, indent=2), encoding="utf-8")
    _replace(tmp, d / "state.json")
    return st


def _replace(tmp, dst):
    for attempt in range(50):
        try:
            tmp.replace(dst)
            return
        except PermissionError:  # Windows: the dashboard has dst open for a moment
            if attempt == 49:
                raise
            time.sleep(0.05)


def all_states(root):
    tdir = adlc_dir(root) / "tasks"
    if not tdir.exists():
        return []
    return [derive(root, p.name) for p in sorted(tdir.iterdir()) if (p / "events.jsonl").exists()]


# ---------- token usage ----------
# Claude Code logs every model call with its token counts. Janus records them per task, for each agent
# run (from the agent's log when it finishes), and per project, for the sessions that drove the tasks
# (they serve every task at once, so they are not split between tasks).
# "New" tokens (input, cache writes, output) drive the cost; cache reads cost about a tenth as much.

USAGE_KEYS = ("input", "cache_write", "cache_read", "output")
SUM_KEYS = USAGE_KEYS + ("usd", "unpriced")  # usd: cost at API list prices; unpriced: tokens of unknown models
TASK_REF = re.compile(r"\bT-\d{3,}\b")

# Claude API list prices in USD per million tokens: input, 5-minute cache write, 1-hour cache write,
# cache read, output. From platform.claude.com/docs/en/about-claude/pricing, 2026-12-22.
# A model id matches the longest key it starts with. Update this table when prices change; costs
# already recorded keep the prices of the day they were recorded.
PRICES_AS_OF = "2026-12-22"
PRICES = {
    "claude-fable-5-2": (8, 10, 16, 0.20, 40), "claude-mythos-5-2": (8, 10, 16, 0.20, 40),
    "claude-fable-5-1": (10, 12.5, 20, 0.25, 50), "claude-mythos-5-1": (10, 12.5, 20, 0.25, 50),
    "claude-fable-5": (10, 12.5, 20, 1, 50), "claude-mythos-5": (10, 12.5, 20, 1, 50),
    "claude-opus-5-6": (4, 5, 8, 0.20, 20), "claude-opus-5-5": (4, 5, 8, 0.20, 20),
    "claude-opus-5": (5, 6.25, 10, 0.50, 25), "claude-opus-4-8": (5, 6.25, 10, 0.50, 25),
    "claude-opus-4-7": (5, 6.25, 10, 0.50, 25), "claude-opus-4-6": (5, 6.25, 10, 0.50, 25),
    "claude-opus-4-5": (5, 6.25, 10, 0.50, 25),
    "claude-sonnet-5-6": (2, 2.5, 4, 0.10, 10), "claude-sonnet-5-5": (2, 2.5, 4, 0.10, 10),
    "claude-sonnet-5": (2, 2.5, 4, 0.20, 10), "claude-sonnet-4-6": (3, 3.75, 6, 0.30, 15),
    "claude-sonnet-4-5": (3, 3.75, 6, 0.30, 15),
    "claude-haiku-5-5": (0.10, 0.125, 0.20, 0.01, 0.50), "claude-haiku-4-5": (1, 1.25, 2, 0.10, 5),
}
HAIKU_LONG = ("claude-haiku-5-5", 100_000, (0.50, 0.625, 1, 0.05, 2.50))  # prompts over 100k tokens
FAST_MULTIPLIER = 2.0   # fast mode: twice the standard prices (Opus 5.5/5.6, Opus 5, Fable 5.2)
US_ONLY_MULTIPLIER = 1.1  # inference_geo "us"


def _new(c):
    return c.get("input", 0) + c.get("cache_write", 0) + c.get("output", 0)


def _price(model):
    model = (model or "").lower()
    keys = [k for k in PRICES if model.startswith(k)]
    return PRICES[max(keys, key=len)] if keys else None


def _counts(u, model=None):
    """Token counts of one model call, and its cost at API list prices."""
    c = {"input": u.get("input_tokens") or 0, "cache_write": u.get("cache_creation_input_tokens") or 0,
         "cache_read": u.get("cache_read_input_tokens") or 0, "output": u.get("output_tokens") or 0,
         "usd": 0.0, "unpriced": 0}
    tokens = sum(c[k] for k in USAGE_KEYS)
    price = _price(model)
    if not tokens:
        return c
    if not price:
        if model != "<synthetic>":  # Claude Code's own placeholder messages carry no real usage
            c["unpriced"] = tokens
        return c
    if model.startswith(HAIKU_LONG[0]) and c["input"] + c["cache_write"] + c["cache_read"] > HAIKU_LONG[1]:
        price = HAIKU_LONG[2]
    split = u.get("cache_creation") or {}
    w1h = split.get("ephemeral_1h_input_tokens") or 0
    w5m = c["cache_write"] - w1h
    usd = (c["input"] * price[0] + w5m * price[1] + w1h * price[2] + c["cache_read"] * price[3]
           + c["output"] * price[4]) / 1e6
    if u.get("speed") == "fast":
        usd *= FAST_MULTIPLIER
    if u.get("inference_geo") == "us":
        usd *= US_ONLY_MULTIPLIER
    c["usd"] = usd
    return c


def _scan_usage(path, offset=0, last=None, sidechain=True):
    """Add up the token counts in a Claude Code log from byte `offset` on.
    One message can be logged several times in a row (once per content block); `last`, [message id,
    its counts], carries the latest one between calls so it is counted once.
    sidechain=False skips records of subagents, for a main session's log.
    Returns (counts, with the models seen and the number of model calls; new offset; last; time of the
    first prompt or reply read)."""
    c = {**{k: 0 for k in SUM_KEYS}, "calls": 0}
    first, models = None, set()
    with open(path, "rb") as f:
        f.seek(offset)
        for raw in f:
            if not raw.endswith(b"\n"):
                break  # still being written: read it next time
            offset += len(raw)
            try:
                r = json.loads(raw)
            except ValueError:
                continue
            if r.get("type") in ("user", "assistant"):  # earlier records can be copies from the session
                first = first or r.get("timestamp")
            m = r.get("message") if r.get("type") == "assistant" else None
            if not isinstance(m, dict) or not m.get("usage") or (r.get("isSidechain") and not sidechain):
                continue
            mid, cur = m.get("id") or r.get("uuid"), _counts(m["usage"], m.get("model"))
            if m.get("model") and m["model"] != "<synthetic>":
                models.add(m["model"])
            if last and last[0] == mid:  # the same message again: its latest counts replace the earlier ones
                for k in SUM_KEYS:
                    c[k] -= last[1].get(k, 0)
            else:
                c["calls"] += 1
            for k in SUM_KEYS:
                c[k] += cur[k]
            last = [mid, cur]
    c["models"] = sorted(models)
    return c, offset, last, first


def _janus_root(explicit):
    """The project root if it uses Janus, else None: hooks run in every project."""
    root = project_root(explicit)
    return root if (adlc_dir(root) / "config.json").exists() else None


def _agent_task(path):
    """(task id, agent type) of a subagent log: from its .meta.json description ("Test T-018"),
    else from the first task id in its prompt."""
    meta = {}
    mf = path.with_name(path.name[:-len(".jsonl")] + ".meta.json")
    try:
        meta = json.loads(mf.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    m = TASK_REF.search(meta.get("description") or "")
    if not m:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for i, line in zip(range(200), f):
                    r = json.loads(line)
                    if r.get("type") == "user":
                        c = (r.get("message") or {}).get("content")
                        text = c if isinstance(c, str) else " ".join(
                            x.get("text", "") for x in (c or []) if isinstance(x, dict))
                        m = TASK_REF.search(text)
                        break
        except (OSError, ValueError):
            pass
    return (m.group(0) if m else None), meta.get("agentType")


def _stage_at(events, when):
    """The stage a task was in at time `when` (ISO), from its events."""
    stage, t = None, parse_t(when)
    for ev in events:
        if ev["ev"] in ("stage", "pause") and ev.get("stage"):
            if parse_t(ev["t"]) > t:
                break
            stage = ev["stage"]
    return stage


def _record_agent(root, path, agent_type=None, tid=None):
    """Record one agent run's tokens on its task. Returns the task id, or None if the run is not a task's.
    Recording the same run again replaces its counts, so this can run as often as needed."""
    path = pathlib.Path(path)
    found, meta_type = _agent_task(path)
    tid = tid or found
    d = adlc_dir(root) / "tasks" / (tid or "-")
    if not tid or not (d / "events.jsonl").exists() or not path.exists():
        return None
    counts, _, _, first = _scan_usage(path)
    if not any(counts[k] for k in USAGE_KEYS):
        return None
    counts["usd"] = round(counts["usd"], 6)
    run = path.name[:-len(".jsonl")].removeprefix("agent-")
    events = read_events(d)
    prev = [e for e in events if e["ev"] == "usage" and e.get("agent_id") == run]
    if prev and all(prev[-1].get(k) == counts[k] for k in SUM_KEYS):
        return tid  # already recorded
    append_event(root, tid, {"ev": "usage", "agent_id": run, "agent": agent_type or meta_type,
                             "stage": (prev[-1].get("stage") if prev else None)
                             or (_stage_at(events, first) if first else None) or derive(root, tid)["stage"],
                             "started": first, **counts})
    return tid


def _usage_file(root):
    return adlc_dir(root) / "usage.json"


def _record_session(root, path, sid=None):
    """Add what a session's log gained since the last call to the project's session totals."""
    path = pathlib.Path(path)
    sid = sid or path.name[:-len(".jsonl")]
    f = _usage_file(root)
    with open(adlc_dir(root) / ".usage.lock", "w", encoding="utf-8") as lock:
        _lock(lock)
        data = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {"sessions": {}}
        fresh = {**{k: 0 for k in SUM_KEYS}, "calls": 0, "offset": 0, "last": None, "first": None}
        e = data["sessions"].get(sid) or fresh
        # rewritten, or counted before costs or calls were: count it again from the start
        if path.stat().st_size < e["offset"] or "usd" not in e or "calls" not in e:
            e = fresh
        c, e["offset"], e["last"], first = _scan_usage(path, e["offset"], e["last"], sidechain=False)
        for k in (*SUM_KEYS, "calls"):  # calls: model calls, each re-reading the session's context
            e[k] += c[k]
        e["usd"] = round(e["usd"], 6)
        e["first"] = e["first"] or first
        e["updated"] = now()
        data["sessions"][sid] = e
        tmp = f.with_name("usage.json.tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        _replace(tmp, f)
    return e


def _claude_logs(root):
    """Where Claude Code keeps the logs of sessions run in this project."""
    base = pathlib.Path(os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude")).expanduser() / "projects"
    return base / re.sub(r"[^A-Za-z0-9]", "-", str(root))


# ---------- registry ----------

def load_registry():
    f = HOME / "registry.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {"projects": []}


def register(root):
    HOME.mkdir(parents=True, exist_ok=True)
    reg = load_registry()
    if str(root) not in [p["path"] for p in reg["projects"]]:
        reg["projects"].append({"path": str(root), "name": root.name, "added_at": now()})
        (HOME / "registry.json").write_text(json.dumps(reg, indent=2), encoding="utf-8")


# ---------- commands ----------

def cmd_init(a):
    root = project_root(a.project)
    ad = adlc_dir(root)
    (ad / "tasks").mkdir(parents=True, exist_ok=True)
    cfgf = ad / "config.json"
    existed = cfgf.exists()
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if existed:
        for k, v in json.loads(cfgf.read_text(encoding="utf-8")).items():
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
    if a.site:
        cfg["task_source"]["site"] = a.site.rstrip("/")
    if cfg["task_source"]["type"] == "jira" and not cfg["task_source"].get("site"):
        die("the jira source needs --site https://<yours>.atlassian.net")
    if a.repo:
        cfg["task_source"]["repo"] = a.repo
    cfgf.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    src = root / cfg["task_source"]["path"]
    if cfg["task_source"]["type"] == "local":
        src.mkdir(parents=True, exist_ok=True)
    # keep .adlc/ out of commits without touching the tracked .gitignore
    gitdir = git("rev-parse", "--git-common-dir", cwd=root, check=False)
    if gitdir:
        excl = (root / gitdir / "info" / "exclude").resolve()
        excl.parent.mkdir(parents=True, exist_ok=True)
        text = excl.read_text(encoding="utf-8") if excl.exists() else ""
        if ".adlc/" not in text.split():
            excl.write_text(text.rstrip("\n") + ("\n" if text else "") + ".adlc/\n", encoding="utf-8")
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
    if cfg["task_source"]["type"] == "jira":
        print("[]")
        print("Jira tasks come in by key: adlc.py intake-import ABC-123 ABC-124", file=sys.stderr)
        return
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
            text = f.read_text(encoding="utf-8")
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
    (d / "task.md").write_text("---\n" + "\n".join(front) + "\n---\n\n" + body.strip() + "\n", encoding="utf-8")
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


def _import_jira(root, cfg, ref):
    key = ref.strip().upper()
    if not JIRA_KEY.match(key):
        die(f"{ref} is not a Jira issue key (like ABC-123)")
    if key in _imported_refs(root, "jira"):
        die(f"{key} is already imported")
    i = _jira(cfg, "GET", f"issue/{key}?fields=summary,description,issuetype,labels,status,project")
    f, site = i["fields"], _jira_site(cfg)
    url = f"{site}/browse/{i['key']}"
    itype, labels = (f.get("issuetype") or {}).get("name", ""), f.get("labels") or []
    ttype = JIRA_TYPES.get(itype.lower()) or next((LABEL_TYPES[l] for l in labels if l in LABEL_TYPES), None)
    body = f"# {f['summary']}\n\nIssue: {url} · Type: {itype}" + (f" · Labels: {', '.join(labels)}" if labels else "") \
        + "\n\n" + (f.get("description") or "")
    tid, d = _create(root, f["summary"], body, {"type": "jira", "ref": i["key"], "url": url, "site": site,
                                                "project": (f.get("project") or {}).get("key")}, ttype=ttype)
    append_event(root, tid, {"ev": "stage", "stage": "intake"})
    print(json.dumps({"id": tid, "dir": str(d), "issue": url}))


def cmd_intake_import(a):
    root = project_root(a.project)
    cfg = load_config(root)
    for ref in a.refs:
        _import_one(root, cfg, ref)


def _import_one(root, cfg, ref):
    if cfg["task_source"]["type"] == "github":
        return _import_github(root, cfg, ref)
    if cfg["task_source"]["type"] == "jira":
        return _import_jira(root, cfg, ref)
    f = (root / ref).resolve()
    if not f.exists():
        die(f"no such file {ref}")
    rel = str(f.relative_to(root))
    if rel in _imported_refs(root):
        die(f"{rel} is already imported")
    text = f.read_text(encoding="utf-8")
    tid, d = _create(root, _title_of(text, f.stem), text, {"type": "local", "ref": rel})
    append_event(root, tid, {"ev": "stage", "stage": "intake"})
    print(json.dumps({"id": tid, "dir": str(d)}))


def cmd_create(a):
    root = project_root(a.project)
    body = pathlib.Path(a.body_file).read_text(encoding="utf-8") if a.body_file else ""
    source = {"type": a.source_type or ("subtask" if a.parent else "manual")}
    if a.source_ref:
        source["ref"] = a.source_ref
    inherited = STAGES[:STAGES.index(a.start_stage)] if a.start_stage else []
    tid, d = _create(root, a.title, body, source, a.parent, a.type, inherited)
    kind = a.kind or (derive(root, a.parent)["kind"] if a.parent else "code")  # a subtask is its parent's kind
    if kind != "code":
        append_event(root, tid, {"ev": "set", "key": "kind", "value": kind})
    if a.parent:
        # queued until someone runs it; `ADLC stage <id> <stage>` starts it
        append_event(root, tid, {"ev": "pause", "stage": a.start_stage or "intake", "reason": "not started"})
    else:
        append_event(root, tid, {"ev": "stage", "stage": a.start_stage or "intake"})
    print(json.dumps({"id": tid, "dir": str(d)}))


def cmd_stage(a):
    """Enter a stage, with what the stage always needs first: Plan gets the task's branch and worktree,
    Implement a snapshot of the worktree (the walkthrough shows what changed since). One call, not three."""
    root = project_root(a.project)
    task_dir(root, a.id)
    st = _not_on_hold(root, a.id, "start a stage or an agent")
    extra = None
    if a.stage == "plan" and _is_git(root):
        extra = json.dumps(_ensure_worktree(root, a.id))
    elif a.stage == "implement" and st["worktree"] and pathlib.Path(st["worktree"]).exists():
        tree = _worktree_tree(st["worktree"])
        append_event(root, a.id, {"ev": "set", "key": "snapshot_tree", "value": tree})
        extra = f"snapshot {tree[:12]}"
    append_event(root, a.id, {"ev": "stage", "stage": a.stage})
    print(f"{a.id} -> {a.stage}")
    if extra:
        print(extra)


def _is_git(root):
    return git("rev-parse", "--is-inside-work-tree", cwd=root, check=False) == "true"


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
        fus = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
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
    _not_on_hold(root, a.id, "open a gate")
    ev = {"ev": "await", "gate": a.gate, "question": a.question or ""}
    if a.check:
        if a.gate != "your-turn":
            die("--check belongs to a your-turn gate")
        ev["check"] = a.check
    if a.gate == "your-turn" and not a.artifact:
        die("a your-turn gate needs --artifact: the steps file the human follows (human-steps.md)")
    if a.followups:
        ev["followups"] = _load_followups(a.followups)
    if a.artifact:
        # fingerprint what the human is shown, so approve can tell whether they edited it
        ev["artifact"], ev["artifact_sha"] = a.artifact, _hash(d / a.artifact)
    stage = derive(root, a.id)["stage"]
    cfg = load_config(root)
    # Answers given in the dashboard meanwhile, for any task: the session hears them here instead of
    # checking with a `wait` of its own before each gate. With gate_answers: dashboard its running wait hears them.
    picked = [] if cfg.get("gate_answers") == "dashboard" or getattr(a, "no_pickup", False) \
        else _pick_up(root, _task_ids(root))
    auto = a.gate == "hard" and cfg.get("explain", {}).get(stage) == "auto"
    if auto:
        ev["explain"] = "auto"
    append_event(root, a.id, ev)
    print(f"{a.id} awaiting human ({a.gate})")
    if auto:
        print(f"This gate is explained automatically (explain.{stage}: auto). Spawn janus:explainer now, in the "
              "background, and ask the gate only when it returns, with Approve | Revise | Abort.")
    elif a.gate == "your-turn":
        print("Ask it with exactly: Done | Can't do it (the human says why) | Abort. On Done, `decide <id> approve` "
              "runs the check" + (f" ({a.check})" if a.check else "") + " and refuses while it fails.")
    elif a.gate == "hard":
        # the reminder lands next to the AskUserQuestion call, where options tend to drift
        print("Ask the gate question alone, with exactly these options in this order: "
              "Approve | Explain simpler | Revise | Abort. Once Explain simpler has been chosen at this gate, "
              "ask again with Approve | Revise | Abort. Follow-ups come only after Approve.")
    if picked:
        print("Answered in the dashboard meanwhile, now picked up: act on these first, as in "
              "Answers from the dashboard, then ask this gate:\n" + json.dumps(picked))


def _pick_up(root, ids):
    """Dashboard answers no session has picked up yet, marked picked up."""
    found = []
    for tid in ids:
        pd = derive(root, tid).get("pending_decision")
        if pd:
            append_event(root, tid, {"ev": "ack"})
            found.append({"id": tid, **pd})
    return found


def cmd_your_turn(a):
    """Hand the task to the human for steps only they can do (record real data, a manual check on a device).
    The steps file holds the instructions; --check verifies the result when they say Done."""
    a.gate, a.question, a.artifact, a.followups = "your-turn", a.title, a.steps, None
    if not (task_dir(project_root(a.project), a.id) / a.steps).exists():
        die(f"no {a.steps} in {a.id}'s task dir: write the steps first")
    cmd_await(a)


CHECK_TIMEOUT_S = 120


def _run_check(root, st, cmd):
    """Run a your-turn gate's check where the task's code is. Returns (ok, the end of its output)."""
    wt = st.get("worktree")
    cwd = wt if wt and pathlib.Path(wt).exists() else str(root)
    try:
        r = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=CHECK_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return False, f"it did not finish in {CHECK_TIMEOUT_S} s"
    out = (r.stdout + r.stderr).strip()
    return r.returncode == 0, "\n".join(out.splitlines()[-15:])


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
    with open(artifact, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def _lock(f):
    """Hold an exclusive lock on open file f until it is closed."""
    if fcntl:
        fcntl.flock(f, fcntl.LOCK_EX)
        return
    while True:  # msvcrt gives up after 10 s of trying; keep waiting, as flock does
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
            return
        except OSError:
            continue


def cmd_decide(a):
    root = project_root(a.project)
    d = task_dir(root, a.id)
    decision, note = a.decision, a.note or ""
    # The session and the dashboard can answer the same gate: the lock makes check-and-record one step,
    # so the first answer wins and the second is refused.
    with open(d / ".decide.lock", "w", encoding="utf-8") as lock:
        _lock(lock)
        st = _not_on_hold(root, a.id, "record an answer")
        gate = st["gate"]
        if st["status"] != "awaiting-human" or not gate:
            last = st["decisions"][-1] if st["decisions"] else None
            follow = f"see `show {a.id}` and follow that answer."
            if last and last.get("by") == "dashboard":
                picked = [] if a.by == "dashboard" else _pick_up(root, [a.id])
                follow = ("follow that answer, picked up now: " + json.dumps(picked[0]) if picked
                          else "follow that answer (already picked up).")
            die(f"{a.id} has no open gate" + (f": it was already answered ({last['decision']}, from the "
                f"{last.get('by', 'session')}); {follow}" if last else "."))
        if a.expect_opened and gate.get("opened") != a.expect_opened:
            die(f"{a.id}'s gate changed since this answer was given; nothing recorded.")
        your_turn = gate.get("kind") == "your-turn"
        if your_turn and decision == "revise" and not note:
            die("Can't do it needs a reason: say what stopped you.")
        check = None
        if your_turn and decision == "approve" and gate.get("check"):
            ok, out = _run_check(root, st, gate["check"])
            if not ok:
                die(f"Not done yet: the check failed, so nothing was recorded.\n$ {gate['check']}\n{out}")
            check = {"cmd": gate["check"], "ok": True}
        if decision == "clarify":
            if not note:
                die("A question needs its words: say what you want to know (--note).")
            if a.about and a.about not in {f["id"] for f in gate.get("followups", [])}:
                die(f"--about: {a.about} is not one of this gate's questions")
        elif a.about:
            die("--about belongs to clarify")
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
        if decision == "approve" and not your_turn and gate.get("artifact") \
                and _hash(d / gate["artifact"]) != gate.get("artifact_sha"):
            decision = "edit"  # approved after the human changed the artifact
        if decision in ("approve", "edit") and gate.get("followups"):
            # every follow-up gets an answer: the human's, else the recommended option
            given = {x["id"] for x in answers}
            for f in gate["followups"]:
                if f["id"] not in given:
                    answers.append({"id": f["id"], "answer": f["options"][f["recommended"]]["label"], "recommended": True})
        ev = {"ev": "decision", "decision": decision, "note": note, "by": a.by}
        if decision == "clarify":
            ev["about"] = a.about or ""
        if answers:
            ev["answers"] = answers
        if check:
            ev["check"] = check
        append_event(root, a.id, ev)
        if decision in ("approve", "edit") and not your_turn and gate.get("artifact") and (answers or note):
            _settle(d / gate["artifact"], gate, answers, note, a.by)
    if decision == "clarify":
        n = len(derive(root, a.id)["clarifications"])
        print(f"{a.id} decision: clarify #{n}" + (f" about {a.about}" if a.about else "")
              + f"; the gate stays open. The answer goes to {d / f'clarify-{n}.md'} (janus:explainer, job: clarify).")
        return
    if decision == "edit":
        print(f"{a.id} decision: edit ({gate['artifact']} was changed by the human; re-read it before going on)")
    else:
        print(f"{a.id} decision: {decision}")
    if decision == "abort":
        # an abort is complete here, whoever gave it: no session has to pick it up for its parent to roll up
        _roll_up(root, a.id)


PR_CHECK_S = 60  # how often a waiting session checks its tasks' open PRs


def _task_ids(root):
    tdir = adlc_dir(root) / "tasks"
    return sorted(p.name for p in tdir.iterdir() if (p / "events.jsonl").exists()) if tdir.exists() else []


def cmd_wait(a):
    """Return dashboard decisions the session has not picked up yet, waiting for one if there is none.
    Each returned decision is marked picked up, so the next call does not return it again. With no ids it
    watches every task in the project, including tasks created or put on hold after it started."""
    root = project_root(a.project)
    for tid in a.ids:
        task_dir(root, tid)
    deadline = None if a.timeout is None else time.monotonic() + a.timeout
    next_pr_check = time.monotonic()
    seen = {}  # task -> its event log's size and mtime when last read: unchanged logs are not derived again
    while True:
        ids = a.ids or _task_ids(root)
        if a.timeout != 0 and time.monotonic() >= next_pr_check:  # a merged or failing PR wakes the session too
            for tid in ids:
                _pr_check(root, tid)
            next_pr_check = time.monotonic() + PR_CHECK_S
        found = []
        for tid in ids:
            try:
                f = (adlc_dir(root) / "tasks" / tid / "events.jsonl").stat()
            except OSError:
                continue
            if seen.get(tid) == (f.st_size, f.st_mtime_ns):
                continue
            seen[tid] = (f.st_size, f.st_mtime_ns)
            pd = derive(root, tid).get("pending_decision")
            if pd:
                append_event(root, tid, {"ev": "ack"})
                found.append({"id": tid, **pd})
        if found or (deadline is not None and time.monotonic() >= deadline):
            print(json.dumps(found))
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


KINDS = ("code", "doc", "research")


def _doc_path(v):
    """A doc task's document: a Markdown file inside the worktree, given relative to it."""
    p = pathlib.PurePosixPath(str(v).replace("\\", "/"))
    if p.is_absolute() or ".." in p.parts or p.suffix.lower() != ".md" or ":" in str(v):
        die(f"document must be a .md path inside the worktree, relative to it (docs/adr/0007-x.md): {v}")
    return str(p)


def cmd_set(a):
    root = project_root(a.project)
    task_dir(root, a.id)
    try:
        value = json.loads(a.value)
    except json.JSONDecodeError:
        value = a.value
    if a.key == "kind" and value not in KINDS:
        die(f"kind is one of {', '.join(KINDS)}")
    if a.key == "document":
        value = _doc_path(value)
    append_event(root, a.id, {"ev": "set", "key": a.key, "value": value})
    print(f"{a.id} {a.key} = {json.dumps(value)}")


def cmd_status(a):
    root = project_root(a.project)
    task_dir(root, a.id)
    if a.status != "aborted":
        _not_on_hold(root, a.id, "change its status")
    append_event(root, a.id, {"ev": "status", "status": a.status, "note": a.note or ""})
    print(f"{a.id} status: {a.status}")
    if a.status in ("done", "aborted"):
        _roll_up(root, a.id)


def _roll_up(root, tid):
    """A split parent is done once every child is done or aborted."""
    parent = derive(root, tid)["parent"]
    if not parent:
        return
    pst = derive(root, parent)
    kids = [derive(root, c)["status"] for c in pst["children"]]
    if pst["status"] == "split" and all(k in ("done", "aborted") for k in kids):
        append_event(root, parent, {"ev": "status", "status": "done", "note": "all subtasks finished"})
        print(f"{parent} status: done (all subtasks finished)")


def cmd_hold(a):
    """Hold a task: it depends on another task, needs a test only a human can do, or waits for another
    reason. Agents and gates stop for it until `release`."""
    root = project_root(a.project)
    task_dir(root, a.id)
    st = derive(root, a.id)
    if st["status"] in FINAL_STATUSES or st["status"] == "on-hold":
        die(f"{a.id} is {st['status']}; not held")
    kind = "task" if a.on else "human-test" if a.human_test is not None else "other"
    note = (a.human_test if kind == "human-test" else a.reason) or ""
    if a.on:
        if a.on == a.id:
            die("a task cannot wait on itself")
        if not (adlc_dir(root) / "tasks" / a.on / "events.jsonl").exists():
            die(f"unknown task {a.on} in {root}")
    elif not note:
        die("say why: --on <task>, --human-test <what to test>, or --reason <why>")
    append_event(root, a.id, {"ev": "hold", "kind": kind, "on": a.on, "note": note, "by": a.by})
    after = "; its agent may finish, but nothing more starts" if st["status"] == "working" else ""
    print(f"{a.id} on hold: {_hold_text({'kind': kind, 'on': a.on, 'note': note})}{after}")


def cmd_release(a):
    root = project_root(a.project)
    task_dir(root, a.id)
    if derive(root, a.id)["status"] != "on-hold":
        die(f"{a.id} is not on hold")
    append_event(root, a.id, {"ev": "release", "by": a.by})
    st = derive(root, a.id)
    print(f"{a.id} released: " + ("its gate is open again" if st["status"] == "awaiting-human"
                                   else f"resume it (re-run {st['stage']} from its start)"))


def cmd_config_set(a):
    root = project_root(a.project)
    if a.key.startswith("explain."):
        stage = a.key[len("explain."):]
        if stage not in ("analysis", "plan", "review", "pr"):
            die("explain is set for the hard-gate stages: analysis, plan, review, pr")
        if a.value not in ("ask", "auto"):
            die("explain.<stage> is ask (when the human chooses it) or auto (as soon as the gate opens)")
    if a.key.startswith("models."):
        agent = a.key[len("models."):]
        if agent not in AGENTS:
            die(f"no agent {agent!r}; agents: {', '.join(AGENTS)}")
        if a.value not in MODEL_ALIASES + ["", "inherit"]:
            die(f"model {a.value!r} unknown; use {', '.join(MODEL_ALIASES)}, or inherit for the session's model")
        a.value = "" if a.value == "inherit" else a.value
    f = adlc_dir(root) / "config.json"
    cfg = json.loads(f.read_text(encoding="utf-8"))
    try:
        value = json.loads(a.value)
    except json.JSONDecodeError:
        value = a.value
    node = cfg
    *path, last = a.key.split(".")
    for k in path:
        node = node.setdefault(k, {})
    node[last] = value
    f.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    print(f"config {a.key} = {json.dumps(value)}")


def cmd_worktree(a):
    root = project_root(a.project)
    task_dir(root, a.id)
    print(json.dumps(_ensure_worktree(root, a.id)))


def _ensure_worktree(root, tid):
    """The task's branch and worktree, created from the latest base branch the first time."""
    d = task_dir(root, tid)
    cfg = load_config(root)
    st = derive(root, tid)
    if st["worktree"] and pathlib.Path(st["worktree"]).exists():
        return {"branch": st["branch"], "worktree": st["worktree"], "base_sha": st["base_sha"], "task_dir": str(d)}
    base = cfg["base_branch"]
    git("fetch", "origin", base, cwd=root, check=False)
    has_remote = git("rev-parse", "--verify", "--quiet", f"origin/{base}", cwd=root, check=False)
    start = f"origin/{base}" if has_remote else base
    key = st["source"].get("ref") if st["source"].get("type") == "jira" else None
    # a Jira key in the branch name links the branch, its commits and its PR to the issue;
    # a GitHub issue number names the branch so people find it by the number they know
    src = st["source"]
    if not key and src.get("type") == "github" and str(src.get("ref") or "").isdigit() \
            and _source_holders(root, "github", str(src["ref"])) in ([], [tid]):
        key = str(src["ref"])
    branch = f"{cfg['branch_prefix']}{key or tid.lower()}-{slugify(st['title'])}"
    wt_root = pathlib.Path(cfg["worktree_root"]).expanduser() if cfg["worktree_root"] else HOME / "worktrees"
    wt = wt_root / root.name / tid
    wt.parent.mkdir(parents=True, exist_ok=True)
    git("worktree", "add", "-b", branch, str(wt), start, cwd=root)
    base_sha = git("rev-parse", "HEAD", cwd=wt)
    for k, v in (("branch", branch), ("worktree", str(wt)), ("base_sha", base_sha)):
        append_event(root, tid, {"ev": "set", "key": k, "value": v})
    return {"branch": branch, "worktree": str(wt), "base_sha": base_sha, "task_dir": str(d)}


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


# A throwaway commit object for the merge check; never on a branch, so it needs no real author.
SCRATCH_IDENTITY = {"GIT_AUTHOR_NAME": "Janus", "GIT_AUTHOR_EMAIL": "janus@localhost",
                    "GIT_COMMITTER_NAME": "Janus", "GIT_COMMITTER_EMAIL": "janus@localhost"}


def _latest_base(root, cfg):
    """The base branch as it is now: (ref, sha), from origin when there is one."""
    base = cfg["base_branch"]
    git("fetch", "origin", base, cwd=root, check=False)
    has_remote = git("rev-parse", "--verify", "--quiet", f"origin/{base}", cwd=root, check=False)
    ref = f"origin/{base}" if has_remote else base
    return ref, git("rev-parse", ref, cwd=root)


def _conflicts(cwd):
    return [f for f in git("diff", "--name-only", "--diff-filter=U", cwd=cwd, check=False).splitlines() if f]


def _merge_dir(st):
    return pathlib.Path(st["worktree"]).with_name(f"{st['id']}-merge")


def _remove_merge_dir(root, d):
    if d.exists():
        git("worktree", "remove", "--force", str(d), cwd=root, check=False)
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)
    git("worktree", "prune", cwd=root, check=False)


def cmd_merge_check(a):
    """Put the task's change on the latest base branch in a throwaway worktree, so the tester can run
    the tests where the PR will land. Prints JSON; --cleanup removes the throwaway worktree."""
    root = project_root(a.project)
    st = derive(root, a.id)
    wt = _require_worktree(st)
    d = _merge_dir(st)
    _remove_merge_dir(root, d)
    if a.cleanup:
        print(f"{a.id} merge check removed")
        return
    ref, sha = _latest_base(root, load_config(root))
    out = {"base": ref, "base_sha": sha, "behind": 0, "conflicts": [], "dir": None}
    out["behind"] = int(git("rev-list", "--count", f"{st['base_sha']}..{sha}", cwd=root) or 0)
    if not out["behind"]:
        result = "current"
    else:
        change = git("commit-tree", _worktree_tree(wt), "-p", st["base_sha"], "-m", f"{a.id} merge check",
                     cwd=wt, env=SCRATCH_IDENTITY)
        git("worktree", "add", "--detach", str(d), sha, cwd=root)
        git("cherry-pick", "--no-commit", change, cwd=d, check=False)
        out["conflicts"] = _conflicts(d)
        if out["conflicts"]:
            _remove_merge_dir(root, d)
            result = "conflicts"
        else:
            git("reset", "-q", cwd=d)  # the change as plain edits on the new base, like the task's worktree
            out["dir"], result = str(d), "clean"
    append_event(root, a.id, {"ev": "set", "key": "metrics.merge_check", "value": result})
    out["result"] = result
    print(json.dumps(out, indent=2))


def cmd_update_branch(a):
    """Bring the task's worktree up to the latest base branch.
    Before the PR (no commits yet): move to the latest base and put the uncommitted change back on top.
    After it (the branch has commits): merge the latest base into the branch.
    Conflicting files keep both sides between conflict markers; base_sha follows, so diffs stay the task's own."""
    root = project_root(a.project)
    st = _not_on_hold(root, a.id, "update its branch")
    wt = _require_worktree(st)
    ref, sha = _latest_base(root, load_config(root))
    if git("rev-parse", "HEAD", cwd=wt) != st["base_sha"]:
        return _merge_base_into_branch(root, a.id, wt, ref, sha)
    if sha == st["base_sha"]:
        print(json.dumps({"base": ref, "base_sha": sha, "behind": 0, "conflicts": []}))
        return
    r = subprocess.run(["git", "merge-base", "--is-ancestor", st["base_sha"], sha], cwd=wt, capture_output=True)
    if r.returncode:
        die(f"{ref} no longer contains {a.id}'s base commit (rewritten history); update the branch by hand")
    behind = int(git("rev-list", "--count", f"{st['base_sha']}..{sha}", cwd=wt))
    dirty = bool(git("status", "--porcelain", cwd=wt))
    if dirty:
        git("stash", "push", "--include-untracked", "-m", f"janus {a.id}: before update-branch", cwd=wt)
    git("merge", "--ff-only", "-q", sha, cwd=wt)
    conflicts, backup = [], None
    if dirty:
        popped = subprocess.run(["git", "stash", "pop"], cwd=wt, capture_output=True, text=True,
                                encoding="utf-8", errors="replace")
        if popped.returncode:
            conflicts = _conflicts(wt)
            if not conflicts:
                die(f"{a.id}: the change could not be put back on {ref}: {popped.stderr.strip()} "
                    f"It is kept in `git -C {wt} stash list`.")
            git("reset", "-q", cwd=wt)  # leave the markers as plain edits; the stash stays as a backup
            backup = "stash@{0}"
    append_event(root, a.id, {"ev": "set", "key": "base_sha", "value": sha})
    print(json.dumps({"base": ref, "base_sha": sha, "behind": behind, "conflicts": conflicts,
                      "backup": backup}, indent=2))


CHECK_FAILED = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"}
CHECK_PENDING = {"", "PENDING", "EXPECTED", "QUEUED", "IN_PROGRESS", "WAITING", "REQUESTED"}


def _pr_summary(d):
    """gh pr view JSON -> {state, mergeable, checks: pass | fail | pending | none, failed: [check names]}."""
    rollup = d.get("statusCheckRollup") or []
    failed, pending = set(), False
    for c in rollup:
        result = (c.get("conclusion") or c.get("state") or "").upper()  # check runs | commit statuses
        if result in CHECK_FAILED:
            failed.add(c.get("name") or c.get("context") or "check")
        elif (c.get("status") or "COMPLETED").upper() != "COMPLETED" or result in CHECK_PENDING:
            pending = True
    checks = "fail" if failed else "pending" if pending else "pass" if rollup else "none"
    return {"state": d.get("state"), "mergeable": d.get("mergeable"), "checks": checks, "failed": sorted(failed)}


def _pr_view(root, url):
    """The PR's state from GitHub or Bitbucket, or {"error": ...}: never stops the caller (wait, the dashboard)."""
    if BITBUCKET_PR.search(url or ""):
        return _bitbucket_pr_view(load_config(root), url)
    if SERVER_PR.match(url or ""):
        return _server_pr_view(url)
    try:
        r = subprocess.run(["gh", "pr", "view", url, "--json", "state,mergeable,statusCheckRollup"], cwd=root,
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"error": str(e)}
    if r.returncode:
        return {"error": (r.stderr or r.stdout).strip()}
    try:
        return _pr_summary(json.loads(r.stdout))
    except ValueError:
        return {"error": "gh gave no JSON"}


def _pr_check(root, tid):
    """Check a task's open PR; record it when anything changed. None if the task waits on no PR."""
    st = derive(root, tid)
    if st["status"] != "awaiting-merge" or not st["pr_url"]:
        return None
    now_pr = _pr_view(root, st["pr_url"])
    if "error" not in now_pr and any(now_pr[k] != (st["pr"] or {}).get(k) for k in now_pr):
        append_event(root, tid, {"ev": "pr", **now_pr})
    return {"id": tid, "url": st["pr_url"], **now_pr, "problem": derive(root, tid)["pr"]["problem"]
            if "error" not in now_pr else None}


def cmd_pr_check(a):
    """Check the open PRs of the given tasks (default: every task waiting for a merge) with gh."""
    root = project_root(a.project)
    if a.state:
        # by hand, when no API can see the PR (a Bitbucket repo without a token)
        if len(a.ids) != 1:
            die("--state needs exactly one task id")
        st = derive(root, a.ids[0])
        if st["status"] != "awaiting-merge":
            die(f"{a.ids[0]} is not waiting for a merge ({st['status']})")
        append_event(root, a.ids[0], {"ev": "pr", "state": a.state.upper(), "checks": None, "mergeable": None,
                                       "failed": [], "by": "hand"})
        print(f"{a.ids[0]}: PR recorded as {a.state}")
        return
    ids = a.ids or [s["id"] for s in all_states(root) if s["status"] == "awaiting-merge"]
    out = []
    for tid in ids:
        task_dir(root, tid)
        r = _pr_check(root, tid)
        if r:
            out.append(r)
    print(json.dumps(out, indent=2))


def _pr_md(d):
    f = d / "pr.md"
    if not f.exists():
        die(f"no pr.md in {d}")
    text = f.read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n?", text, re.S)
    front = dict(re.findall(r"^(\w+):\s*(.+?)\s*$", m.group(1), re.M)) if m else {}
    return front, text[m.end():].strip() if m else text.strip()


def cmd_pr_preflight(a):
    """Can this project's PRs be opened from here? {host, repo, mode: gh | api | manual, problems}."""
    root = project_root(a.project)
    cfg = load_config(root)
    h = _code_host(root, cfg)
    out = {"host": h["type"], "repo": h.get("repo"), "mode": None, "problems": []}
    if h["type"] == "github":
        out["mode"] = "gh"
        if not shutil.which("gh"):
            out["problems"].append("the GitHub CLI (gh) is not installed")
        elif subprocess.run(["gh", "auth", "status"], capture_output=True).returncode:
            out["problems"].append("gh is not logged in: run gh auth login")
    elif h["type"] == "bitbucket":
        auth = _bitbucket_auth()
        out["mode"] = "api" if auth else "manual"
        if auth:
            api = (h.get("api") or BITBUCKET_API).rstrip("/")
            try:
                _http("GET", f"{api}/repositories/{h['repo']}", auth)
            except HttpError as e:
                out["problems"].append(f"the Bitbucket token does not reach {h['repo']}: {e}")
    elif h["type"] == "bitbucket-server":
        out["url"] = h.get("url")
        if not h.get("url") or "/" not in (h.get("repo") or ""):
            out["problems"].append('set code_host in .adlc/config.json: {"type": "bitbucket-server", '
                                   '"url": "https://<host>", "repo": "<PROJECT>/<repo>"}')
        else:
            if h.get("url_guessed"):
                out["note"] = f"{h['url']} is guessed from the SSH remote; set code_host.url if the web address differs"
            token = _server_token()
            out["mode"] = "api" if token else "manual"
            if token:
                try:
                    _http("GET", _server_repo_api(h), bearer=token)
                except HttpError as e:
                    out["problems"].append(f"the Bitbucket Server token does not reach {h['repo']} at {h['url']}: {e}")
    else:
        out["problems"].append("origin is not on github.com, bitbucket.org or a Bitbucket Server; set code_host in the config")
    print(json.dumps(out, indent=2))
    if out["problems"]:
        sys.exit(1)


def cmd_pr_create(a):
    """Open the PR described by pr.md (title and base in its front matter, the body below), once the branch is
    pushed, and record its link. Bitbucket without a token: print the link that opens a filled-in PR form."""
    root = project_root(a.project)
    cfg = load_config(root)
    st = derive(root, a.id)
    front, body = _pr_md(task_dir(root, a.id))
    title, base, head = front.get("title"), front.get("base") or cfg["base_branch"], st["branch"]
    if not title or not head:
        die("pr.md needs a title, and the task a branch")
    h = _code_host(root, cfg)
    if h["type"] == "github":
        bodyf = task_dir(root, a.id) / "pr-body.md"
        bodyf.write_text(body + "\n", encoding="utf-8")
        url = gh("pr", "create", "--repo", h["repo"], "--base", base, "--head", head, "--title", title,
                 "--body-file", str(bodyf), cwd=root).splitlines()[-1]
    elif h["type"] == "bitbucket":
        auth = _bitbucket_auth()
        if not auth:
            link = (f"https://bitbucket.org/{h['repo']}/pull-requests/new?"
                    + urllib.parse.urlencode({"source": head, "dest": base}))
            print(json.dumps({"manual": True, "create_url": link, "title": title,
                              "next": f"Create the PR there with pr.md's title and body, then: "
                                      f"adlc.py set {a.id} pr_url <its link>"}, indent=2))
            return
        api = (h.get("api") or BITBUCKET_API).rstrip("/")
        try:
            r = _http("POST", f"{api}/repositories/{h['repo']}/pullrequests", auth,
                      {"title": title, "description": body, "close_source_branch": True,
                       "source": {"branch": {"name": head}}, "destination": {"branch": {"name": base}}})
        except HttpError as e:
            die(f"Bitbucket: {e}")
        url = r["links"]["html"]["href"]
    elif h["type"] == "bitbucket-server":
        if not h.get("url") or "/" not in (h.get("repo") or ""):
            die('set code_host in .adlc/config.json: {"type": "bitbucket-server", "url": "https://<host>", '
                '"repo": "<PROJECT>/<repo>"}')
        api, token = _server_repo_api(h), _server_token()
        project, repo = h["repo"].split("/", 1)
        if not token:
            link = (f"{h['url'].rstrip('/')}/projects/{project}/repos/{repo}/pull-requests?create&"
                    + urllib.parse.urlencode({"sourceBranch": f"refs/heads/{head}", "targetBranch": f"refs/heads/{base}"}))
            print(json.dumps({"manual": True, "create_url": link, "title": title,
                              "next": f"Create the PR there with pr.md's title and body, then: "
                                      f"adlc.py set {a.id} pr_url <its link>"}, indent=2))
            return
        ref = {"repository": {"slug": repo, "project": {"key": project}}}
        try:
            r = _http("POST", api + "/pull-requests", bearer=token, body={
                "title": title, "description": body,
                "fromRef": {"id": f"refs/heads/{head}", **ref}, "toRef": {"id": f"refs/heads/{base}", **ref}})
        except HttpError as e:
            die(f"Bitbucket Server: {e}")
        url = r["links"]["self"][0]["href"]
    else:
        die("origin is not on github.com, bitbucket.org or a Bitbucket Server; set code_host in the config")
    append_event(root, a.id, {"ev": "set", "key": "pr_url", "value": url})
    print(json.dumps({"url": url}))


def _merge_base_into_branch(root, tid, wt, ref, sha):
    if git("status", "--porcelain", "--untracked-files=no", cwd=wt):
        die(f"{tid}'s branch has commits and uncommitted changes; commit them first")
    if subprocess.run(["git", "merge-base", "--is-ancestor", sha, "HEAD"], cwd=wt).returncode == 0:
        print(json.dumps({"base": ref, "base_sha": sha, "behind": 0, "conflicts": [], "merged": False}))
        return
    behind = int(git("rev-list", "--count", f"HEAD..{sha}", cwd=wt))
    r = subprocess.run(["git", "merge", "--no-edit", "-m", f"Merge {ref} into {tid}", sha], cwd=wt,
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    conflicts = _conflicts(wt)
    if r.returncode and not conflicts:
        die(f"{tid}: merging {ref} failed: {(r.stderr or r.stdout).strip()}")
    append_event(root, tid, {"ev": "set", "key": "base_sha", "value": sha})
    # with conflicts the merge stays open: resolve the files, then `git -C <worktree> commit --no-edit`
    print(json.dumps({"base": ref, "base_sha": sha, "behind": behind, "conflicts": conflicts, "merged": True,
                      "finish": f"git -C {wt} commit --no-edit" if conflicts else None}, indent=2))


def cmd_diff(a):
    """Diff of the worktree against the last snapshot (--since-snapshot) or the base commit.
    Always refreshes <task dir>/changes.diff with the full change against the base."""
    root = project_root(a.project)
    st = derive(root, a.id)
    wt = _require_worktree(st)
    now_tree = _worktree_tree(wt)
    full = git("diff", "--find-renames", st["base_sha"], now_tree, cwd=wt)
    (task_dir(root, a.id) / "changes.diff").write_text(full + ("\n" if full else ""), encoding="utf-8")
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
    (d / "changes.diff").write_text(full + ("\n" if full else ""), encoding="utf-8")
    paths = [p for p in git("diff", "--find-renames", "--name-only", base, now_tree, cwd=wt).splitlines() if p]
    # not through git(): it strips the output, and the stat's first line starts with alignment spaces
    stat = subprocess.run(["git", "diff", "--find-renames", "--stat", base, now_tree], cwd=wt,
                          capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.rstrip()
    report = (d / "impl-report.md").read_text(encoding="utf-8") if (d / "impl-report.md").exists() else ""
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
    (d / "walkthrough.md").write_text("\n".join(out), encoding="utf-8")
    dev = other.get("deviations from plan", "").strip()
    digest.append("Deviations: " + ("none" if not dev or dev.lower().startswith("none") else dev.splitlines()[0]))
    if other.get("tests"):
        digest.append("Tests: " + other["tests"].strip().splitlines()[0])
    digest.append(f"Walkthrough with every diff: {d / 'walkthrough.md'}")
    print("\n".join(digest))


def cmd_usage_agent(a):
    root = _janus_root(a.project)
    tid = _record_agent(root, a.transcript, a.agent_type, a.id) if root else None
    print(f"recorded on {tid}" if tid else "not a Janus task's agent; nothing recorded")


def cmd_usage_session(a):
    root = _janus_root(a.project)
    if not root:
        return print("not a Janus project; nothing recorded")
    e = _record_session(root, a.transcript, a.session_id)
    print(f"session: {_new(e):,} new tokens, {e['cache_read']:,} cache reads")


def cmd_usage_import(a):
    """Record token use from Claude Code's logs of this project: every agent run of a task, and every
    session that ran adlc.py. Safe to run again: runs are replaced and sessions continue where they were."""
    root = project_root(a.project)
    load_config(root)
    logs = _claude_logs(root)
    if not logs.exists():
        die(f"no Claude Code logs for this project in {logs}")
    tasks, runs, sessions = set(), 0, 0
    for main_log in sorted(logs.glob("*.jsonl")):
        sid = main_log.name[:-len(".jsonl")]
        if a.session and sid != a.session:
            continue
        for agent_log in sorted((logs / sid / "subagents").glob("agent-*.jsonl")):
            tid = _record_agent(root, agent_log)
            if tid:
                tasks.add(tid)
                runs += 1
        with open(main_log, "rb") as f:
            janus = b"adlc.py" in f.read()
        if janus:
            _record_session(root, main_log, sid)
            sessions += 1
    print(f"{runs} agent runs on {len(tasks)} tasks; {sessions} Janus sessions")


def cmd_source_split(a):
    """GitHub write-back after an approved split: one sub-issue per subtask, linked to the parent issue."""
    root = project_root(a.project)
    st = derive(root, a.id)
    src = st["source"]
    if src.get("type") == "jira":
        return _split_jira(root, load_config(root), st)
    if src.get("type") != "github":
        print(f"{a.id}: source is {src.get('type')}; subtasks stay local")
        return
    repo, parent_n = src["repo"], src["ref"]
    out = []
    for cid in st["children"]:
        c = derive(root, cid)
        if c["source"].get("type") == "github":
            continue  # already published
        body = (task_dir(root, cid) / "task.md").read_text(encoding="utf-8").split("---\n", 2)[-1].strip()
        url = gh("issue", "create", "-R", repo, "--title", c["title"],
                 "--body", f"{body}\n\nPart of #{parent_n} · created by ADLC ({cid})", cwd=root)
        n = url.rstrip("/").rsplit("/", 1)[-1]
        issue_id = gh("api", f"repos/{repo}/issues/{n}", "--jq", ".id", cwd=root)
        linked = subprocess.run(["gh", "api", "-X", "POST", f"repos/{repo}/issues/{parent_n}/sub_issues",
                                 "-F", f"sub_issue_id={issue_id}"], cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace")
        append_event(root, cid, {"ev": "set", "key": "source",
                                 "value": {"type": "github", "ref": n, "url": url, "repo": repo}})
        out.append({"id": cid, "issue": url, "linked_as_sub_issue": linked.returncode == 0})
    print(json.dumps(out, indent=2))


def _split_jira(root, cfg, st):
    """One Jira issue per subtask, under the parent issue: sub-tasks under a story or task, the project's
    standard type (task_source.child_type, default Task) under an epic. A sub-task can't have children."""
    parent = st["source"]["ref"]
    p = _jira(cfg, "GET", f"issue/{parent}?fields=issuetype,project")["fields"]
    level, project = p["issuetype"].get("hierarchyLevel", -1 if p["issuetype"].get("subtask") else 0), p["project"]["key"]
    if level < 0:
        print(f"{parent} is a sub-task, and Jira can't nest them: the subtasks stay local")
        return
    meta = _jira(cfg, "GET", f"issue/createmeta/{project}/issuetypes?maxResults=100")
    types = meta.get("issueTypes") or meta.get("values") or []
    if level >= 1:
        want = (cfg["task_source"].get("child_type") or "Task").lower()
        itype = next((t for t in types if t.get("name", "").lower() == want and not t.get("subtask")), None)
    else:
        itype = next((t for t in types if t.get("subtask") or t.get("hierarchyLevel") == -1), None)
    if not itype:
        die(f"{project} has no {'child' if level >= 1 else 'sub-task'} issue type Janus can use"
            + (" (set task_source.child_type)" if level >= 1 else ""))
    site, out = _jira_site(cfg), []
    for cid in st["children"]:
        c = derive(root, cid)
        if c["source"].get("type") == "jira":
            continue  # already published
        body = (task_dir(root, cid) / "task.md").read_text(encoding="utf-8").split("---\n", 2)[-1].strip()
        r = _jira(cfg, "POST", "issue", {"fields": {
            "project": {"key": project}, "parent": {"key": parent}, "issuetype": {"id": itype["id"]},
            "summary": c["title"], "description": _md_to_jira(f"{body}\n\nCreated by Janus ({cid}) from {parent}.")}})
        url = f"{site}/browse/{r['key']}"
        append_event(root, cid, {"ev": "set", "key": "source",
                                 "value": {"type": "jira", "ref": r["key"], "url": url, "site": site, "project": project}})
        out.append({"id": cid, "issue": url, "type": itype.get("name")})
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
    if st["source"].get("type") == "jira":
        if not a.body_file:
            die("jira source needs --body-file with the comment to post")
        text = pathlib.Path(a.body_file).read_text(encoding="utf-8")
        r = _jira(load_config(root), "POST", f"issue/{st['source']['ref']}/comment", {"body": _md_to_jira(text)})
        print(f"commented on {st['source']['ref']}: {st['source'].get('url', '')}?focusedCommentId={r.get('id', '')}")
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


def cmd_followups_create(a):
    """Create the follow-up tasks a close-out proposed (follow-up-tasks.json in the task dir), where the
    project's tasks come from: GitHub issues, Jira issues, or files in the local inbox."""
    root = project_root(a.project)
    d = task_dir(root, a.id)
    st, cfg = derive(root, a.id), load_config(root)
    try:
        proposed = json.loads((d / "follow-up-tasks.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        die(f"no readable follow-up-tasks.json in {a.id}'s task dir: {e}")
    if not isinstance(proposed, list) or not all(isinstance(x, dict) and x.get("id") and x.get("title")
                                                 for x in proposed):
        die("follow-up-tasks.json: expected a list of {id, title, body}")
    only = {x.strip() for x in a.only.split(",")} if a.only else None
    if only and only - {x["id"] for x in proposed}:
        die(f"--only names follow-ups that are not proposed: {', '.join(sorted(only - {x['id'] for x in proposed}))}")
    recorded = list(st.get("follow_ups") or [])
    done = {x["id"] for x in recorded}
    src, kind = st["source"], cfg["task_source"]["type"]
    out = []
    for x in proposed:
        if (only and x["id"] not in only) or x["id"] in done:
            continue
        ref = f"#{src['ref']}" if src.get("type") == "github" else src.get("ref") or a.id
        body = f"{x.get('body', '').strip()}\n\nFollow-up from {ref} · proposed by Janus ({a.id})".strip()
        if kind == "github":
            where = gh("issue", "create", "-R", gh_repo(root, cfg), "--title", x["title"], "--body", body, cwd=root)
        elif kind == "jira":
            project = src.get("project") or (src["ref"].split("-")[0] if src.get("type") == "jira" else None) \
                or cfg["task_source"].get("project")
            if not project:
                die("no Jira project to create the follow-ups in: set task_source.project")
            itype = cfg["task_source"].get("followup_type") or "Task"
            r = _jira(cfg, "POST", "issue", {"fields": {"project": {"key": project}, "issuetype": {"name": itype},
                                                         "summary": x["title"], "description": _md_to_jira(body)}})
            where = f"{_jira_site(cfg)}/browse/{r['key']}"
        else:
            inbox = root / cfg["task_source"].get("path", ".adlc/inbox")
            inbox.mkdir(parents=True, exist_ok=True)
            f = inbox / f"{slugify(x['title'])}.md"
            n = 2
            while f.exists():
                f, n = inbox / f"{slugify(x['title'])}-{n}.md", n + 1
            f.write_text(f"# {x['title']}\n\n{body}\n", encoding="utf-8")
            where = f.relative_to(root).as_posix()  # the same on every OS
        out.append({"id": x["id"], "title": x["title"], "created": where})
        # recorded after each one, so a failure halfway leaves the ones made so far known, and not made twice
        append_event(root, a.id, {"ev": "set", "key": "follow_ups", "value": recorded + out})
    print(json.dumps(out))


def cmd_path(a):
    root = project_root(a.project)
    print(task_dir(root, a.id))


def _fmt_secs(s):
    s = int(s)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


def cmd_family(a):
    """A subtask's parent and siblings, for agents that must see the whole split: the parent's goal is in its
    analysis.md, each sibling's spec in its task.md. Subtasks are created in split order, so a sibling's place
    among the parent's children is its S-number (`Depends on: S3` in a spec)."""
    root = project_root(a.project)
    task_dir(root, a.id)
    st = derive(root, a.id)
    if not st["parent"]:
        print(json.dumps({"id": a.id, "parent": None}))
        return
    pst = derive(root, st["parent"])
    pdir = task_dir(root, st["parent"])
    sibs = []
    for n, cid in enumerate(pst["children"], 1):
        c = derive(root, cid)
        sibs.append({"id": cid, "ref": f"S{n}", "title": c["title"], "status": c["status"],
                     "stage": c["stage"], "dir": str(task_dir(root, cid)), "pr_url": c["pr_url"],
                     "this": cid == a.id})
    print(json.dumps({"id": a.id, "parent": {"id": pst["id"], "title": pst["title"], "dir": str(pdir),
                                             "analysis": str(pdir / "analysis.md")},
                      "siblings": sibs}, indent=2))


def cmd_rebuild(a):
    """Derive state.json again from events.jsonl: after an update changes how state is derived."""
    root = project_root(a.project)
    ids = a.ids or sorted(d.name for d in (adlc_dir(root) / "tasks").iterdir() if (d / "events.jsonl").exists())
    for tid in ids:
        task_dir(root, tid)
        rebuild(root, tid)
    print(f"rebuilt {len(ids)} task{'s' if len(ids) != 1 else ''}")


BRIEF_KEYS = ("id", "label", "title", "kind", "document", "stage", "status", "gate", "hold", "pending_decision", "parent", "children",
              "worktree", "branch", "base_sha", "pr_url", "impl_loops", "test_failures")


def cmd_show(a):
    root = project_root(a.project)
    task_dir(root, a.id)
    st = rebuild(root, a.id)
    if a.brief:  # what the session needs to decide what happens next, without the history
        st = {k: st[k] for k in BRIEF_KEYS if st.get(k) not in (None, [], "")}
        if st.get("gate"):
            st["gate"] = {k: v for k, v in st["gate"].items() if k not in ("artifact_sha", "followups") and v}
        print(json.dumps(st))
        return
    print(json.dumps(st, indent=2))


def cmd_brief(a):
    """An agent's inputs in a few lines, so the session's prompt for it can stay short: where the task's
    files and code are, what loop it is in, and the human's latest answer."""
    root = project_root(a.project)
    d = task_dir(root, a.id)
    st = derive(root, a.id)
    cfg = load_config(root)
    review_rounds = st["stages"]["review"]["visits"]
    lines = [f"{task_name(st)} · {st['title']} · {st['kind']} task · stage {st['stage']} (implementation loops {st['impl_loops']}, "
             f"test failures {st['test_failures']}, review rounds {review_rounds})",
             f"project: {root}",
             f"task dir: {d} (files: {', '.join(sorted(f.name for f in d.iterdir() if f.is_file() and not f.name.startswith('.') and f.name not in ('events.jsonl', 'state.json')))})"]
    if st["worktree"]:
        lines.append(f"worktree: {st['worktree']} · branch {st['branch']} · base commit {st['base_sha']} "
                     f"(base branch {cfg['base_branch']})")
    if st["document"]:
        lines.append(f"document: {st['document']} (in the worktree)")
    if cfg.get("test_command") and st["kind"] == "code":
        lines.append(f"test command: {cfg['test_command']}")
    src = st["source"]
    if src.get("ref") or src.get("url"):
        lines.append(f"source: {src['type']} {src.get('ref', '')} {src.get('url', '')}".rstrip())
    if st["pr_url"]:
        lines.append(f"PR: {st['pr_url']}")
    asked = [c for c in st["clarifications"] if (d / f"clarify-{c['n']}.md").exists()]
    if asked:
        lines.append("clarifications (the human's questions, answered): " + ", ".join(
            f"clarify-{c['n']}.md ({c['about'] or c['stage']})" for c in asked))
    if st["decisions"]:
        x = st["decisions"][-1]
        ans = "; ".join(f"{y['id']}: " + (", ".join(y["answer"]) if isinstance(y["answer"], list) else str(y["answer"]))
                        for y in x.get("answers", []))
        lines.append(f"latest answer: {x['decision']} at the {x['stage']} gate, from the {x['by']}"
                     + (f' · note: "{x["note"]}"' if x.get("note") else "") + (f" · {ans}" if ans else ""))
    print("\n".join(lines))


def cmd_gates(a):
    """Open gates, longest wait first: the session's gate queue. Before listing them it picks up the
    answers the dashboard gave for these tasks (gate_answers: terminal), so a gate answered there is not asked."""
    root = project_root(a.project)
    ids = a.ids or [st["id"] for st in all_states(root)]
    picked = [] if a.json or a.no_pickup or load_config(root).get("gate_answers") == "dashboard" \
        else _pick_up(root, ids)
    if picked:
        print("Answered in the dashboard meanwhile, now picked up: act on these first, as in "
              "Answers from the dashboard:\n" + json.dumps(picked))
    now = dt.datetime.now(dt.timezone.utc)
    rows = []
    for tid in ids:
        task_dir(root, tid)
        st = derive(root, tid)
        g = st.get("gate")
        if st["status"] != "awaiting-human" or not g:
            continue
        opened = g.get("opened") or st["since"] or st["updated_at"]
        rows.append({"id": tid, "label": st["label"], "title": st["title"], "stage": g["stage"], "gate": g["kind"],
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
        name = f"{r['label']} {r['id']}" if r["label"] else r["id"]
        print(f"{'next' if n == 0 else '    '}  {name:<12} {r['stage']:<9} {r['gate']:<10} "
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
        name = f"{st['label']} {st['id']}" if st["label"] else st["id"]
        print(f"{st['project']:<16} {name:<12} {st['stage'] or '-':<10} {st['status']:<15} "
              f"work {_fmt_secs(work):>6}  wait {_fmt_secs(wait):>6}  loops {st['impl_loops']}  "
              f"{st['title'][:50]}")


def main():
    for stream in (sys.stdout, sys.stderr):  # Windows pipes default to the system code page
        stream.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(prog="adlc.py", description=__doc__.split("\n")[0])
    p.add_argument("--project", help="project root (default: nearest .adlc/ or git toplevel)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="set up .adlc/ in this project and register it")
    s.add_argument("--base-branch")
    s.add_argument("--test-command")
    s.add_argument("--source-path", help="local inbox folder")
    s.add_argument("--source", choices=["local", "github", "jira"], help="task source type")
    s.add_argument("--site", help="Jira site for the jira source, e.g. https://acme.atlassian.net")
    s.add_argument("--repo", help="owner/name for the github source (default: origin)")
    s.set_defaults(fn=cmd_init)

    sub.add_parser("config", help="print merged config").set_defaults(fn=cmd_config)
    s = sub.add_parser("config-set", help="set a config key (dotted, e.g. gates.plan)")
    s.add_argument("key")
    s.add_argument("value")
    s.set_defaults(fn=cmd_config_set)
    sub.add_parser("intake-list", help="list source tasks not yet imported (inbox files or open issues)") \
        .set_defaults(fn=cmd_intake_list)

    s = sub.add_parser("intake-import", help="import inbox files, GitHub issue numbers or Jira issue keys")
    s.add_argument("refs", nargs="+", metavar="ref")
    s.set_defaults(fn=cmd_intake_import)

    s = sub.add_parser("create", help="create a task (subtasks, or tasks from other sources)")
    s.add_argument("--title", required=True)
    s.add_argument("--body-file")
    s.add_argument("--parent")
    s.add_argument("--type")
    s.add_argument("--kind", choices=KINDS, help="default: the parent's kind for a subtask, else code")
    s.add_argument("--source-type")
    s.add_argument("--source-ref")
    s.add_argument("--start-stage", choices=STAGES)
    s.set_defaults(fn=cmd_create)

    s = sub.add_parser("stage", help="enter a stage")
    s.add_argument("id")
    s.add_argument("stage", choices=STAGES)
    s.set_defaults(fn=cmd_stage)

    s = sub.add_parser("hold", help="hold a task: no agent or gate until `release` (depends on a task, needs a human test)")
    s.add_argument("id")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--on", help="the task it waits on")
    g.add_argument("--human-test", help="what the human has to test")
    s.add_argument("--reason", help="why, when it is neither (or more about the task it waits on)")
    s.add_argument("--by", choices=["session", "dashboard"], default="session")
    s.set_defaults(fn=cmd_hold)
    s = sub.add_parser("release", help="end a hold: a held gate opens again; other work resumes like a pause")
    s.add_argument("id")
    s.add_argument("--by", choices=["session", "dashboard"], default="session")
    s.set_defaults(fn=cmd_release)

    s = sub.add_parser("pause", help="pause a working task (stops its clock); `stage` resumes it")
    s.add_argument("id")
    s.add_argument("--reason")
    s.set_defaults(fn=cmd_pause)

    s = sub.add_parser("await", help="open a human gate (starts the wait clock)")
    s.add_argument("id")
    s.add_argument("--gate", required=True, choices=["hard", "light", "escalation", "your-turn"])
    s.add_argument("--question")
    s.add_argument("--check", help="your-turn gates: a command that must succeed before Done is recorded")
    s.add_argument("--artifact", help="file in the task dir being approved (e.g. plan.md)")
    s.add_argument("--followups", metavar="FILE",
                   help="JSON file: the follow-up questions asked after Approve, so the dashboard asks them too")
    s.add_argument("--no-pickup", action="store_true",
                   help="leave dashboard answers for other tasks alone (another Janus session works in this project)")
    s.set_defaults(fn=cmd_await)

    s = sub.add_parser("your-turn", help="hand the task to the human for steps only they can do")
    s.add_argument("id")
    s.add_argument("--title", required=True, help="what the human does, in a few words")
    s.add_argument("--steps", default="human-steps.md", help="the steps file in the task dir")
    s.add_argument("--check", help="a command that must succeed before Done is recorded (run in the worktree)")
    s.set_defaults(fn=cmd_your_turn)

    s = sub.add_parser("decide", help="record the human's gate decision")
    s.add_argument("id")
    s.add_argument("decision", choices=DECISIONS)
    s.add_argument("--note")
    s.add_argument("--by", choices=["session", "dashboard"], default="session")
    s.add_argument("--answers", help="JSON [{id, answer}]: the human's answers to the gate's follow-ups")
    s.add_argument("--expect-opened", help="refuse unless the open gate is the one opened at this time")
    s.add_argument("--about", help="clarify: the follow-up question it is about (D1, Q2, …); none: the whole document")
    s.set_defaults(fn=cmd_decide)

    s = sub.add_parser("wait", help="dashboard decisions not picked up yet; waits for one if there is none")
    s.add_argument("ids", nargs="*", help="only these tasks (default: every task in the project)")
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

    s = sub.add_parser("pr-check", help="check open PRs on GitHub or Bitbucket and record what changed (merged, checks, conflicts)")
    s.add_argument("ids", nargs="*", help="only these tasks (default: every task waiting for a merge)")
    s.add_argument("--state", choices=["merged", "closed"], help="record by hand what happened to one task's PR")
    s.set_defaults(fn=cmd_pr_check)

    s = sub.add_parser("pr-preflight", help="can PRs be opened from here: host, repo, mode (gh | api | manual)")
    s.set_defaults(fn=cmd_pr_preflight)

    s = sub.add_parser("pr-create", help="open the PR from pr.md on GitHub or Bitbucket and record its link")
    s.add_argument("id")
    s.set_defaults(fn=cmd_pr_create)

    s = sub.add_parser("merge-check", help="the task's change on the latest base branch, in a throwaway worktree")
    s.add_argument("id")
    s.add_argument("--cleanup", action="store_true", help="remove the throwaway worktree")
    s.set_defaults(fn=cmd_merge_check)

    s = sub.add_parser("update-branch", help="move the task's worktree to the latest base, keeping its change")
    s.add_argument("id")
    s.set_defaults(fn=cmd_update_branch)

    s = sub.add_parser("snapshot", help="record the worktree's current state (before an implement loop)")
    s.add_argument("id")
    s.set_defaults(fn=cmd_snapshot)

    s = sub.add_parser("walkthrough", help="write this loop's walkthrough.md (entries beside diffs); print a digest")
    s.add_argument("id")
    s.set_defaults(fn=cmd_walkthrough)

    s = sub.add_parser("usage-agent", help="record a finished agent run's tokens on its task (SubagentStop hook)")
    s.add_argument("--transcript", required=True, help="the agent's log (agent-*.jsonl)")
    s.add_argument("--agent-type")
    s.add_argument("--id", help="task id (default: from the agent's description or prompt)")
    s.set_defaults(fn=cmd_usage_agent)
    s = sub.add_parser("usage-session", help="add a session's new tokens to the project's totals (Stop hook)")
    s.add_argument("--transcript", required=True, help="the session's log")
    s.add_argument("--session-id")
    s.set_defaults(fn=cmd_usage_session)
    s = sub.add_parser("usage-import", help="record token use from Claude Code's logs of this project")
    s.add_argument("--session", help="only this session id")
    s.set_defaults(fn=cmd_usage_import)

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

    s = sub.add_parser("gates", help="open gates, longest wait first (the session's gate queue)")
    s.add_argument("ids", nargs="*", help="only these tasks (default: every task in the project)")
    s.add_argument("--json", action="store_true", help="list only: dashboard answers are not picked up")
    s.add_argument("--no-pickup", action="store_true", help="list only: leave dashboard answers alone")
    s.set_defaults(fn=cmd_gates)

    s = sub.add_parser("family", help="a subtask's parent and siblings (ids, S-numbers, status, dirs)")
    s.add_argument("id")
    s.set_defaults(fn=cmd_family)

    s = sub.add_parser("rebuild", help="derive state.json again from each task's events (after an update)")
    s.add_argument("ids", nargs="*", help="only these tasks (default: all)")
    s.set_defaults(fn=cmd_rebuild)

    s = sub.add_parser("show", help="print a task's derived state")
    s.add_argument("id")
    s.add_argument("--brief", action="store_true", help="only what decides the next step, on one line")
    s.set_defaults(fn=cmd_show)

    s = sub.add_parser("followups-create", help="create the follow-up tasks a close-out proposed, in the task source")
    s.add_argument("id")
    s.add_argument("--only", help="comma-separated follow-up ids (default: all proposed)")
    s.set_defaults(fn=cmd_followups_create)

    s = sub.add_parser("brief", help="an agent's inputs: task dir, worktree, loop, test command, latest answer")
    s.add_argument("id")
    s.set_defaults(fn=cmd_brief)

    s = sub.add_parser("list", help="list tasks")
    s.add_argument("--all", action="store_true", help="every registered project")
    s.add_argument("--include-final", action="store_true", help="include done/split/aborted")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_list)

    a = p.parse_args()
    _resolve_ids(a)
    a.fn(a)


ID_ARGS = ("id", "parent", "on")  # arguments that name one task; "ids" names several


def _resolve_ids(a):
    """Let every command take a task by its issue number or Jira key as well as its T-number."""
    named = [k for k in ID_ARGS if isinstance(getattr(a, k, None), str)] + (["ids"] if getattr(a, "ids", None) else [])
    if not named:
        return
    try:
        root = project_root(a.project)
    except SystemExit:
        return  # no project here: the command reports that itself
    for k in named:
        v = getattr(a, k)
        setattr(a, k, [resolve_id(root, x) for x in v] if k == "ids" else resolve_id(root, v))


if __name__ == "__main__":
    main()

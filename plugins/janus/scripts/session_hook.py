#!/usr/bin/env python3
"""Claude Code hooks: keep ADLC tasks in step with the session driving them, and count its tokens.

  track  (PostToolUse, Bash): when a command runs adlc.py on task ids, remember them for this session
  agent  (SubagentStop):      record the finished agent's tokens on its task
  turn   (Stop):              add this session's new tokens to its projects' totals
  end    (SessionEnd):        count the session's tokens a last time, pause every remembered task
                              that is still working, then forget them

Tasks waiting at a gate are left alone: they still need the human, session or not.
Hooks must never break the session, so every failure exits 0 silently.
"""
import json
import os
import pathlib
import re
import subprocess
import sys

HOME = pathlib.Path(os.environ.get("ADLC_HOME", "~/.adlc")).expanduser()
ADLC = pathlib.Path(__file__).resolve().parent / "adlc.py"
TASK_ID = re.compile(r"\bT-\d{3,}\b")


def session_file(sid):
    return HOME / "sessions" / f"{re.sub(r'[^A-Za-z0-9_-]', '', sid)}.json"


def track(h):
    cmd = (h.get("tool_input") or {}).get("command", "")
    if "adlc.py" not in cmd:
        return
    resp = h.get("tool_response")
    out = resp.get("stdout", "") if isinstance(resp, dict) else str(resp or "")
    ids = set(TASK_ID.findall(cmd)) | set(TASK_ID.findall(out))
    if not ids:
        return
    m = re.search(r"--project[= ](\S+)", cmd)
    root = os.path.abspath(os.path.join(h.get("cwd", "."), os.path.expanduser(m.group(1)))) if m \
        else h.get("cwd", ".")
    f = session_file(h["session_id"])
    data = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {"tasks": []}
    known = {(r, t) for r, t in data["tasks"]}
    added = [[root, t] for t in sorted(ids) if (root, t) not in known]
    if added:
        f.parent.mkdir(parents=True, exist_ok=True)
        data["tasks"] += added
        f.write_text(json.dumps(data), encoding="utf-8")


def adlc(root, *args, timeout=10):
    subprocess.run([sys.executable, str(ADLC), "--project", root, *args], capture_output=True,
                   timeout=timeout, encoding="utf-8", errors="replace")


def session_roots(sid):
    f = session_file(sid)
    return sorted({r for r, _ in json.loads(f.read_text(encoding="utf-8"))["tasks"]}) if f.exists() else []


def agent(h):
    path = h.get("agent_transcript_path")
    if path:  # adlc.py finds the task from the agent's description or prompt, and skips other agents
        adlc(h.get("cwd", "."), "usage-agent", "--transcript", path, *(
            ["--agent-type", h["agent_type"]] if h.get("agent_type") else []))


def turn(h):
    for root in session_roots(h["session_id"]):  # only sessions that drove Janus tasks
        adlc(root, "usage-session", "--transcript", h["transcript_path"], "--session-id", h["session_id"])


def end(h):
    f = session_file(h["session_id"])
    if not f.exists():
        return
    for root in session_roots(h["session_id"]):
        try:  # also catches agent runs whose last counts landed after their SubagentStop
            adlc(root, "usage-import", "--session", h["session_id"], timeout=15)
        except subprocess.TimeoutExpired:
            pass
    for root, tid in json.loads(f.read_text(encoding="utf-8"))["tasks"]:
        subprocess.run([sys.executable, str(ADLC), "--project", root, "pause", tid,
                        "--reason", "session ended"], capture_output=True, timeout=10, encoding="utf-8", errors="replace")
    f.unlink()


if __name__ == "__main__":
    try:
        sys.stdin.reconfigure(encoding="utf-8")  # Claude Code sends UTF-8; Windows would read the system code page
        hook = json.load(sys.stdin)
        {"track": track, "agent": agent, "turn": turn, "end": end}[sys.argv[1]](hook)
    except Exception:
        pass
    sys.exit(0)

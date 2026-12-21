#!/usr/bin/env python3
"""Claude Code hook: pause ADLC tasks when the session driving them ends.

  track  (PostToolUse, Bash): when a command runs adlc.py on task ids, remember them for this session
  end    (SessionEnd):        pause every remembered task that is still working, then forget them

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


def end(h):
    f = session_file(h["session_id"])
    if not f.exists():
        return
    for root, tid in json.loads(f.read_text(encoding="utf-8"))["tasks"]:
        subprocess.run([sys.executable, str(ADLC), "--project", root, "pause", tid,
                        "--reason", "session ended"], capture_output=True, timeout=10, encoding="utf-8", errors="replace")
    f.unlink()


if __name__ == "__main__":
    try:
        sys.stdin.reconfigure(encoding="utf-8")  # Claude Code sends UTF-8; Windows would read the system code page
        hook = json.load(sys.stdin)
        {"track": track, "end": end}[sys.argv[1]](hook)
    except Exception:
        pass
    sys.exit(0)

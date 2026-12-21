---
name: dashboard
description: Open the Janus dashboard, a local page showing every project's tasks, their stage, and time and loop metrics.
disable-model-invocation: true
---

# Janus dashboard

1. Check whether it is already up: `curl -s -o /dev/null -w "%{http_code}" http://localhost:4777/api/state`.
2. If that does not print `200`, start it with the Bash tool's `run_in_background`:
   `python3 ${CLAUDE_PLUGIN_ROOT}/dashboard/server.py --port 4777`
   Then repeat step 1 until it prints `200` (a few seconds at most).
3. `open http://localhost:4777` (on Linux, `xdg-open`).

Tell the human the URL. The page updates live as tasks change and lists every project that has been set up with `/janus:run`. Each gate waiting on them has a **Decide** button. The server binds to localhost only; its one write, answering a gate, goes through `adlc.py` and needs the token the server puts into the page.

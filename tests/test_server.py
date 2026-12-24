"""The dashboard server: what it serves, who may write through it, and what its writes do."""
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import time
import unittest

from helpers import SERVER, JanusTest


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server(JanusTest):
    def setUp(self):
        super().setUp()
        self.port = free_port()
        # output goes to a file: reading a pipe of a server that is still running would wait forever
        self.log = self.home / "server.log"
        self.home.mkdir(parents=True, exist_ok=True)
        log = open(self.log, "wb")
        self.addCleanup(log.close)
        self.proc = subprocess.Popen([sys.executable, str(SERVER), "--port", str(self.port)],
                                     stdout=log, stderr=subprocess.STDOUT, env=os.environ.copy())
        self.addCleanup(self.stop)
        deadline = time.monotonic() + 30
        while True:
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=1).close()
                break
            except OSError:
                if self.proc.poll() is not None or time.monotonic() > deadline:
                    self.stop()
                    self.fail("the dashboard server did not start:\n" + self.log.read_text(errors="replace"))
                time.sleep(0.1)
        page = self.request("GET", "/")[1]
        self.token = re.search(r'const TOKEN = "([^"]+)"', page).group(1)

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)

    def request(self, method, path, body=None, host=None, origin=None, token=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        headers = {"Host": host or f"localhost:{self.port}"}
        if origin:
            headers["Origin"] = origin
        if token:
            headers["X-Janus-Token"] = token
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        c.request(method, path, body=data, headers=headers)
        r = c.getresponse()
        text = r.read().decode("utf-8")
        c.close()
        return r.status, text

    def post(self, path, body, **kw):
        status, text = self.request("POST", path, body, token=kw.pop("token", self.token), **kw)
        return status, json.loads(text)

    def decide(self, tid, decision, **extra):
        return self.post("/api/decide", {"project": str(self.project), "id": tid, "decision": decision, **extra})

    # ---- reading ----

    def test_the_page_carries_a_fresh_token(self):
        self.assertNotIn("__JANUS_TOKEN__", self.request("GET", "/")[1])
        self.assertGreater(len(self.token), 20)

    def test_the_page_loads_its_own_scripts_and_styles_only(self):
        page = self.request("GET", "/")[1]
        names = re.findall(r'(?:src|href)="/static/([^"]+)"', page)
        self.assertEqual(names, ["dashboard.css", "core.js", "render.js", "docs.js", "decide.js", "live.js"])
        for n in names:
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
            c.request("GET", "/static/" + n, headers={"Host": f"localhost:{self.port}"})
            r = c.getresponse()
            body = r.read()
            c.close()
            self.assertEqual(r.status, 200, n)
            self.assertIn("text/css" if n.endswith(".css") else "text/javascript", r.getheader("Content-Type"))
            self.assertGreater(len(body), 100)
        for bad in ("/static/nope.js", "/static/../server.py", "/static/%2e%2e/server.py", "/static/core.py",
                    "/static/sub/core.js", "/static/index.html"):
            self.assertEqual(self.request("GET", bad)[0], 404, bad)
        self.assertEqual(self.request("GET", "/static/core.js", host="evil.example:80")[0], 403)

    def test_state_lists_projects_and_tasks(self):
        tid = self.new_task("Visible")
        projects = json.loads(self.request("GET", "/api/state")[1])["projects"]
        mine = next(p for p in projects if p["path"] == str(self.project))
        self.assertEqual([(t["id"], t["title"]) for t in mine["tasks"]], [(tid, "Visible")])
        self.assertEqual(mine["currency"]["code"], "EUR")

    def test_only_known_artifacts_of_known_projects_are_served(self):
        tid = self.new_task()
        self.write(tid, "plan.md", "# The plan\n")
        q = f"/api/artifact?project={self.project}&id={tid}&name="
        self.assertEqual(self.request("GET", q + "plan.md"), (200, "# The plan\n"))
        for bad in (q + "events.jsonl", q + "../../config.json",
                    f"/api/artifact?project=/etc&id={tid}&name=plan.md",
                    f"/api/artifact?project={self.project}&id=../x&name=plan.md"):
            self.assertEqual(self.request("GET", bad)[0], 404, bad)

    def test_a_doc_tasks_document_is_read_from_its_worktree_only(self):
        tid = self.new_task("Record the cache decision")
        wt = self.project.parent / "wt"
        (wt / "docs").mkdir(parents=True)
        (wt / "docs" / "adr.md").write_text("# ADR 7\n", encoding="utf-8")
        (self.project.parent / "secret.md").write_text("no\n", encoding="utf-8")
        self.ok("set", tid, "worktree", str(wt))
        self.ok("set", tid, "kind", "doc")
        self.ok("set", tid, "document", "docs/adr.md")
        self.write(tid, "findings.md", "# Findings\n")
        q = f"/api/artifact?project={self.project}&id={tid}&name="
        self.assertEqual(self.request("GET", q + "document"), (200, "# ADR 7\n"))
        task = next(t for p in json.loads(self.request("GET", "/api/state")[1])["projects"]
                    if p["path"] == str(self.project) for t in p["tasks"])
        docs = {d["name"]: (d["label"], d["summary"]) for d in task["docs"]}
        self.assertEqual(docs["document"], ("Document", "docs/adr.md"))
        self.assertEqual(docs["findings.md"][0], "Findings")
        if hasattr(os, "symlink") and sys.platform != "win32":  # a link out of the worktree is not followed
            os.symlink(self.project.parent / "secret.md", wt / "docs" / "out.md")
            self.ok("set", tid, "document", "docs/out.md")
            self.assertEqual(self.request("GET", q + "document")[0], 404)

    def test_each_task_carries_a_one_line_gist(self):
        own = self.new_task("With a gist")
        self.write(own, "analysis.md", "---\ngist: Prices show in divines above 1 divine.\ntype: feature\n---\n"
                                       "# Analysis\n\n## Understanding\nSomething longer. And more.\n")
        older = self.new_task("Analysed before gists")
        self.write(older, "analysis.md", "---\ntype: bug\n---\n# Analysis\n\n## Understanding\n"
                                         "The **watch** mode\nstops after one hour. Users lose prices.\n\n## Acceptance criteria\n")
        sub = self.new_task("A subtask")
        self.write(sub, "task.md", "# A subtask\n\nGoal: answer two questions with recorded data · Depends on: none\n")
        long = self.new_task("Long")
        self.write(long, "analysis.md", "---\ngist: " + "word " * 60 + "\n---\n")
        bare = self.new_task("Not analysed")
        gists = {t["id"]: t["gist"] for p in json.loads(self.request("GET", "/api/state")[1])["projects"]
                 if p["path"] == str(self.project) for t in p["tasks"]}
        self.assertEqual(gists[own], "Prices show in divines above 1 divine.")
        self.assertEqual(gists[older], "The watch mode stops after one hour.")
        self.assertEqual(gists[sub], "Answer two questions with recorded data")
        self.assertTrue(gists[long].endswith("…") and len(gists[long]) <= 200, gists[long])
        self.assertEqual(gists[bare], "")

    def test_manual_steps_reach_the_page_also_for_older_state(self):
        tid = self.new_task("Record fixtures")
        self.ok("stage", tid, "test")
        self.ok("hold", tid, "--human-test", "Play the alert on a phone")
        f = self.task_dir(tid) / "state.json"
        st = json.loads(f.read_text(encoding="utf-8"))
        del st["manual"]  # as written by an adlc.py from before manual steps were kept
        f.write_text(json.dumps(st), encoding="utf-8")
        tasks = {t["id"]: t for p in json.loads(self.request("GET", "/api/state")[1])["projects"]
                 if p["path"] == str(self.project) for t in p["tasks"]}
        self.assertEqual([(m["kind"], m["stage"], m["what"]) for m in tasks[tid]["manual"]],
                         [("human-test", "test", "Play the alert on a phone")])

    def test_a_question_from_the_page_and_its_answer(self):
        tid = self.new_task("Plan with a decision")
        self.at_gate(tid, "plan", artifact="plan.md", followups=[{"id": "D1", "question": "Which file?", "recommended": 0,
                                                                   "options": [{"label": "New"}, {"label": "Old"}]}])
        self.assertEqual(self.decide(tid, "clarify")[0], 400, "a question needs its words")
        self.assertEqual(self.decide(tid, "clarify", note="Why new?", about="D9")[0], 409, "and a real follow-up (adlc.py refuses)")
        self.assertEqual(self.decide(tid, "clarify", note="Why new?", about="D1")[0], 200)
        self.write(tid, "clarify-1.md", "Because the old one is shared.\n")
        tasks = {t["id"]: t for p in json.loads(self.request("GET", "/api/state")[1])["projects"]
                 if p["path"] == str(self.project) for t in p["tasks"]}
        c = tasks[tid]["clarifications"]
        self.assertEqual([(x["about"], x["question"], x["answer"]) for x in c], [("D1", "Why new?", "Because the old one is shared.\n")])
        self.assertEqual(tasks[tid]["status"], "awaiting-human", "the gate stays open")

    def test_a_foreign_host_name_is_refused(self):
        self.assertEqual(self.request("GET", "/api/state", host="evil.example:80")[0], 403)

    # ---- writing ----

    def test_writes_need_the_token_and_a_local_origin(self):
        tid = self.new_task()
        self.at_gate(tid)
        body = {"project": str(self.project), "id": tid, "decision": "approve"}
        self.assertEqual(self.post("/api/decide", body, token="wrong")[0], 403)
        self.assertEqual(self.post("/api/decide", body, origin="https://evil.example")[0], 403)
        self.assertEqual(self.post("/api/decide", body, host=f"evil.example:{self.port}")[0], 403)
        self.assertEqual(self.state(tid)["status"], "awaiting-human")

    def test_an_answer_is_recorded_once(self):
        tid = self.new_task()
        gate = self.at_gate(tid, "plan")
        status, body = self.decide(tid, "approve", opened=gate["opened"])
        self.assertEqual((status, body["ok"]), (200, True))
        st = self.state(tid)
        self.assertEqual((st["status"], st["decisions"][-1]["by"]), ("working", "dashboard"))
        status, body = self.decide(tid, "approve")
        self.assertEqual(status, 409)
        self.assertIn("already answered", body["error"])
        self.assertNotIn(";", body["error"], "instructions meant for the session are cut off")

    def test_your_turn_shows_its_steps_and_done_shows_a_failed_check(self):
        tid = self.new_task()
        self.ok("stage", tid, "implement")
        self.write(tid, "human-steps.md", "# Record\n\n- [ ] One\n- [ ] Two; then three\n")
        check = f'"{sys.executable}" -c "print(\'no fixture; record it first\'); raise SystemExit(1)"'
        self.ok("your-turn", tid, "--title", "Record", "--check", check)
        task = next(t for p in json.loads(self.request("GET", "/api/state")[1])["projects"]
                    if p["path"] == str(self.project) for t in p["tasks"])
        doc = next(d for d in task["docs"] if d["name"] == "human-steps.md")
        self.assertEqual((doc["label"], doc["summary"]), ("Your steps", "2 steps"))
        q = f"/api/artifact?project={self.project}&id={tid}&name=human-steps.md"
        self.assertEqual(self.request("GET", q)[0], 200)
        status, body = self.decide(tid, "approve")
        self.assertEqual(status, 409)
        self.assertTrue(body["error"].startswith("Not done yet"), body["error"])
        self.assertIn("no fixture; record it first", body["error"], "the output is not cut at its ;")
        self.assertEqual(self.state(tid)["status"], "awaiting-human")

    def test_bad_answers_are_refused_before_anything_runs(self):
        tid = self.new_task()
        self.at_gate(tid)
        self.assertEqual(self.decide(tid, "revise")[1]["error"], "Say what should change: Revise needs feedback.")
        self.assertEqual(self.decide(tid, "edit")[0], 400)
        self.assertEqual(self.post("/api/decide", {"project": "/elsewhere", "id": tid, "decision": "approve"})[0], 400)
        self.assertEqual(self.post("/api/nope", {})[0], 404)
        self.assertEqual(self.state(tid)["status"], "awaiting-human")

    def test_hold_and_release(self):
        tid, other = self.new_task(), self.new_task()
        base = {"project": str(self.project), "id": tid}
        self.assertEqual(self.post("/api/hold", {**base, "kind": "task"})[1]["error"], "Pick the task it waits on.")
        self.assertEqual(self.post("/api/hold", {**base, "kind": "human-test"})[1]["error"], "Say what to test.")
        self.assertEqual(self.post("/api/hold", {**base, "kind": "task", "on": other, "note": "API first"})[0], 200)
        st = self.state(tid)
        self.assertEqual((st["status"], st["hold"]["on"], st["hold"]["by"]), ("on-hold", other, "dashboard"))
        self.assertEqual(self.post("/api/hold", {**base, "kind": "other", "note": "again"})[0], 409)
        self.assertEqual(self.post("/api/release", base)[0], 200)
        self.assertEqual(self.state(tid)["status"], "paused")


if __name__ == "__main__":
    unittest.main()

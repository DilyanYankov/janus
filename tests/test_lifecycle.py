"""A task's way through the stages: status, the work and wait clocks, pauses, loops, splits."""
import json
import unittest

from helpers import JanusTest


class Setup(JanusTest):
    def test_init_writes_config_and_registers_the_project(self):
        cfg = json.loads((self.project / ".adlc" / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["base_branch"], "main")
        self.assertEqual(cfg["gates"]["plan"], "hard")
        reg = json.loads((self.home / "registry.json").read_text(encoding="utf-8"))
        self.assertIn(str(self.project), [p["path"] for p in reg["projects"]])

    def test_init_again_keeps_settings(self):
        self.ok("config-set", "gates.closeout", "summary")
        self.ok("init")
        self.assertEqual(self.ok("config").json()["gates"]["closeout"], "summary")

    def test_config_set_parses_json_values(self):
        self.ok("config-set", "max_review_rounds", "4")
        self.assertEqual(self.ok("config").json()["max_review_rounds"], 4)

    def test_each_agent_has_a_model_setting(self):
        models = self.ok("config").json()["models"]
        self.assertEqual((models["tester"], models["implementer"]), ("sonnet", "sonnet"))
        self.assertEqual(models["planner"], "", "empty: the session's own model")
        self.ok("config-set", "models.planner", "opus")
        self.ok("config-set", "models.tester", "inherit")
        models = self.ok("config").json()["models"]
        self.assertEqual((models["planner"], models["tester"], models["writer"]), ("opus", "", "sonnet"))
        self.assertIn("unknown", self.refused("config-set", "models.planner", "gpt-9"))
        self.assertIn("no agent", self.refused("config-set", "models.intern", "opus"))

    def test_unknown_task_is_refused(self):
        self.assertIn("unknown task T-404", self.refused("stage", "T-404", "plan"))


class Intake(JanusTest):
    def test_import_from_the_local_inbox(self):
        inbox = self.project / ".adlc" / "inbox"
        (inbox / "dark-mode.md").write_text("# Dark mode\n\nAdd a dark theme.\n", encoding="utf-8")
        listed = self.ok("intake-list").out
        self.assertIn("dark-mode.md", listed)
        tid = self.ok("intake-import", ".adlc/inbox/dark-mode.md").json()["id"]
        st = self.state(tid)
        self.assertEqual((tid, st["title"], st["stage"], st["status"]), ("T-001", "Dark mode", "intake", "working"))
        self.assertIn("Add a dark theme.", (self.task_dir(tid) / "task.md").read_text(encoding="utf-8"))
        self.assertIn("already imported", self.refused("intake-import", ".adlc/inbox/dark-mode.md"))

    def test_ids_count_up(self):
        self.assertEqual([self.new_task() for _ in range(3)], ["T-001", "T-002", "T-003"])


class Clocks(JanusTest):
    def test_work_and_wait_are_counted_per_stage(self):
        tid = self.new_task()
        self.clock.advance(60)
        self.ok("await", tid, "--gate", "light")
        self.clock.advance(30)
        self.ok("decide", tid, "approve")
        self.ok("stage", tid, "analysis")
        self.clock.advance(300)
        self.ok("await", tid, "--gate", "hard")
        self.clock.advance(120)
        self.ok("decide", tid, "approve")
        st = self.state(tid)
        self.assertEqual((st["stages"]["intake"]["work"], st["stages"]["intake"]["wait"]), (60, 30))
        self.assertEqual((st["stages"]["analysis"]["work"], st["stages"]["analysis"]["wait"]), (300, 120))
        self.assertEqual(st["status"], "working")

    def test_a_pause_stops_the_clock_and_resuming_continues_the_visit(self):
        tid = self.new_task()
        self.ok("stage", tid, "plan")
        self.clock.advance(100)
        self.ok("pause", tid, "--reason", "lunch")
        st = self.state(tid)
        self.assertEqual((st["status"], st["mode"], st["paused_reason"]), ("paused", None, "lunch"))
        self.clock.advance(3600)
        self.ok("stage", tid, "plan")
        self.clock.advance(50)
        self.ok("await", tid, "--gate", "hard")
        st = self.state(tid)
        self.assertEqual(st["stages"]["plan"]["work"], 150)
        self.assertEqual(st["stages"]["plan"]["visits"], 1, "resuming a paused stage is not a new visit")

    def test_pause_leaves_a_waiting_gate_alone(self):
        tid = self.new_task()
        self.at_gate(tid)
        self.assertIn("not paused", self.ok("pause", tid).out)
        self.assertEqual(self.state(tid)["status"], "awaiting-human")

    def test_a_blocked_task_counts_wait(self):
        tid = self.new_task()
        self.ok("status", tid, "blocked")
        self.clock.advance(40)
        self.ok("stage", tid, "intake")
        self.assertEqual(self.state(tid)["stages"]["intake"]["wait"], 40)

    def test_done_stops_the_clock(self):
        tid = self.new_task()
        self.clock.advance(10)
        self.ok("status", tid, "done")
        st = self.state(tid)
        self.assertEqual((st["status"], st["mode"], st["since"]), ("done", None, None))
        self.assertEqual(st["finished_at"], self.clock.now())


class Loops(JanusTest):
    def test_implement_loops_and_test_runs(self):
        tid = self.new_task()
        for result in ("fail", "pass"):
            self.ok("stage", tid, "implement")
            self.ok("stage", tid, "test")
            out = self.ok("test", tid, result).json()
        self.assertEqual((out["test_failures"], out["impl_loops"], out["max_test_loops"]), (1, 2, 3))
        st = self.state(tid)
        self.assertEqual((st["test_runs"], st["test_failures"], st["impl_loops"]), (2, 1, 2))
        self.assertEqual(st["stages"]["implement"]["visits"], 2)

    def test_set_fields_and_metrics(self):
        tid = self.new_task()
        self.ok("set", tid, "pr_url", "https://example.invalid/pull/1")
        self.ok("set", tid, "metrics.files", "3")
        st = self.state(tid)
        self.assertEqual((st["pr_url"], st["metrics"]), ("https://example.invalid/pull/1", {"files": 3}))


class Splits(JanusTest):
    def test_subtasks_wait_until_started_and_the_parent_finishes_with_them(self):
        parent = self.new_task("Big feature")
        kids = [self.new_task(f"Part {n}", "--parent", parent, "--start-stage", "plan") for n in (1, 2)]
        self.assertEqual(self.state(parent)["children"], kids)
        kid = self.state(kids[0])
        self.assertEqual((kid["status"], kid["stage"], kid["paused_reason"]), ("paused", "plan", "not started"))
        self.assertTrue(kid["stages"]["intake"]["inherited"] and kid["stages"]["analysis"]["inherited"])
        self.assertFalse(kid["stages"]["plan"]["inherited"])
        self.ok("status", parent, "split")
        self.ok("status", kids[0], "done")
        self.assertEqual(self.state(parent)["status"], "split")
        self.ok("status", kids[1], "aborted")
        self.assertEqual(self.state(parent)["status"], "done")


class Rebuild(JanusTest):
    def test_rebuild_derives_state_again_from_the_events(self):
        a, b = self.new_task(), self.new_task()
        f = self.task_dir(a) / "state.json"
        f.write_text("{}", encoding="utf-8")  # as written by an older version
        self.assertIn("rebuilt 2 tasks", self.ok("rebuild").out)
        self.assertEqual(self.state(a)["id"], a)
        self.assertIn("rebuilt 1 task", self.ok("rebuild", b).out)


class Family(JanusTest):
    def test_a_subtask_sees_its_parent_and_siblings(self):
        parent = self.new_task("Price check")
        self.write(parent, "analysis.md", "# Analysis\n")
        s1 = self.new_task("Parse items", "--parent", parent, "--start-stage", "plan")
        s2 = self.new_task("Live search", "--parent", parent, "--start-stage", "plan", "--source-ref", "42")
        self.ok("stage", s1, "plan")
        fam = self.ok("family", s2).json()
        self.assertEqual((fam["parent"]["id"], fam["parent"]["title"]), (parent, "Price check"))
        self.assertEqual(fam["parent"]["analysis"], str(self.task_dir(parent) / "analysis.md"))
        self.assertEqual([(x["id"], x["ref"], x["status"], x["this"]) for x in fam["siblings"]],
                         [(s1, "S1", "working", False), (s2, "S2", "paused", True)])
        self.assertIsNone(self.ok("family", parent).json()["parent"])


class Listing(JanusTest):
    def test_list_and_show(self):
        a, b = self.new_task("Alpha"), self.new_task("Beta")
        self.ok("status", b, "done")
        ids = [t["id"] for t in self.ok("list", "--json").json()]
        self.assertEqual(ids, [a])
        ids = [t["id"] for t in self.ok("list", "--json", "--include-final").json()]
        self.assertEqual(sorted(ids), [a, b])
        self.assertEqual(self.ok("show", a).json()["title"], "Alpha")
        self.assertEqual(self.ok("path", a).out.strip(), str(self.task_dir(a)))

    def test_show_brief_keeps_what_decides_the_next_step(self):
        tid = self.new_task("Alpha")
        self.at_gate(tid, "plan", artifact="plan.md", followups=[
            {"id": "D1", "question": "Where?", "options": [{"label": "Here"}, {"label": "There"}]}])
        brief = self.ok("show", tid, "--brief")
        self.assertEqual(len(brief.out.strip().splitlines()), 1)
        got = brief.json()
        self.assertEqual((got["stage"], got["status"], got["gate"]["kind"]), ("plan", "awaiting-human", "hard"))
        self.assertNotIn("followups", got["gate"])
        self.assertNotIn("stages", got)
        self.assertLess(len(brief.out), len(self.ok("show", tid).out) / 3)


class Brief(JanusTest):
    def test_an_agent_gets_its_inputs_from_brief(self):
        tid = self.new_task("Greet the user")
        self.at_gate(tid, "plan", artifact="plan.md", followups=[
            {"id": "D1", "question": "Where?", "options": [{"label": "Here"}, {"label": "There"}]}])
        self.ok("decide", tid, "approve", "--note", "keep it small", "--answers", '[{"id": "D1", "answer": "There"}]')
        self.ok("config-set", "test_command", "npm test")
        self.ok("stage", tid, "implement")
        out = self.ok("brief", tid).out
        self.assertIn(f"{tid} · Greet the user · code task · stage implement", out)
        self.assertIn(f"task dir: {self.task_dir(tid)} (files: followups.json, plan.md, task.md)", out)
        self.assertIn("test command: npm test", out)
        self.assertIn('latest answer: approve at the plan gate, from the session · note: "keep it small" · D1: There', out)
        self.assertNotIn("events.jsonl", out)
        self.assertNotIn("source:", out, "a task made by hand has no source to point at")


if __name__ == "__main__":
    unittest.main()

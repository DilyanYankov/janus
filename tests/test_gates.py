"""Gates: who may answer, what each answer does, follow-up questions, and dashboard answers."""
import json
import unittest

from helpers import JanusTest

FOLLOWUPS = [
    {"id": "fix", "question": "Which findings should be fixed?", "recommended": 0,
     "options": [{"label": "Blockers and majors"}, {"label": "All"}, {"label": "None"}]},
    {"id": "d1", "question": "Cache where?", "recommended": 1, "multi": True,
     "options": [{"label": "Memory"}, {"label": "Disk"}]},
]


class Answers(JanusTest):
    def test_approve_closes_the_gate(self):
        tid = self.new_task()
        gate = self.at_gate(tid, "plan", artifact="plan.md")
        self.assertEqual((gate["stage"], gate["kind"], gate["artifact"]), ("plan", "hard", "plan.md"))
        self.ok("decide", tid, "approve")
        st = self.state(tid)
        self.assertEqual((st["status"], st["gate"]), ("working", None))
        self.assertEqual(st["decisions"][-1]["decision"], "approve")

    def test_approving_an_artifact_the_human_changed_records_edit(self):
        tid = self.new_task()
        self.at_gate(tid, "plan", artifact="plan.md")
        self.write(tid, "plan.md", "# plan.md\n\nThe human changed step 2.\n")
        self.assertIn("edit", self.ok("decide", tid, "approve").out)
        self.assertEqual(self.state(tid)["decisions"][-1]["decision"], "edit")

    def test_revise_counts_a_revision(self):
        tid = self.new_task()
        self.at_gate(tid, "review")
        self.ok("decide", tid, "revise", "--note", "Fix F1")
        st = self.state(tid)
        self.assertEqual(st["stages"]["review"]["revisions"], 1)
        self.assertEqual(st["decisions"][-1]["note"], "Fix F1")

    def test_abort_ends_the_task(self):
        tid = self.new_task()
        self.at_gate(tid)
        self.ok("decide", tid, "abort")
        st = self.state(tid)
        self.assertEqual((st["status"], st["mode"]), ("aborted", None))
        self.assertIsNotNone(st["finished_at"])

    def test_no_open_gate(self):
        tid = self.new_task()
        self.assertIn("has no open gate", self.refused("decide", tid, "approve"))

    def test_a_second_answer_points_at_the_first(self):
        tid = self.new_task()
        self.at_gate(tid)
        self.ok("decide", tid, "approve", "--by", "dashboard")
        err = self.refused("decide", tid, "approve")
        self.assertIn("already answered (approve, from the dashboard)", err)
        self.assertIn(f'picked up now: {{"id": "{tid}"', err, "the refusal hands the answer over itself")
        self.assertEqual(self.ok("wait", tid, "--timeout", "0").json(), [])
        self.assertIn("already picked up", self.refused("decide", tid, "approve"))

    def test_an_answer_for_an_older_gate_is_refused(self):
        tid = self.new_task()
        old = self.at_gate(tid)["opened"]
        self.ok("decide", tid, "revise", "--note", "again")
        self.clock.advance(60)
        self.ok("await", tid, "--gate", "hard")
        self.assertIn("changed since", self.refused("decide", tid, "approve", "--expect-opened", old))
        self.ok("decide", tid, "approve", "--expect-opened", self.state(tid)["gate"]["opened"])


class ExplainSimpler(JanusTest):
    def test_offered_once_per_gate_and_the_wait_clock_keeps_running(self):
        tid = self.new_task()
        self.at_gate(tid, "plan")
        self.clock.advance(100)
        self.ok("decide", tid, "explain")
        st = self.state(tid)
        self.assertEqual(st["status"], "awaiting-human")
        self.assertEqual(st["gate"]["explained_at"], self.clock.now())
        self.assertEqual(st["stages"]["plan"]["explanations"], 1)
        self.assertIn("already chosen", self.refused("decide", tid, "explain"))
        self.clock.advance(50)
        self.ok("decide", tid, "approve")
        self.assertEqual(self.state(tid)["stages"]["plan"]["wait"], 150)

    def test_offered_again_when_the_gate_reopens(self):
        tid = self.new_task()
        self.at_gate(tid, "plan")
        self.ok("decide", tid, "explain")
        self.ok("decide", tid, "revise", "--note", "smaller")
        self.ok("await", tid, "--gate", "hard")
        self.ok("decide", tid, "explain")
        self.assertEqual(self.state(tid)["stages"]["plan"]["explanations"], 2)

    def test_only_at_hard_gates(self):
        tid = self.new_task()
        self.at_gate(tid, "intake", gate="light")
        self.assertIn("only at hard gates", self.refused("decide", tid, "explain"))


class ExplainAutomatically(JanusTest):
    def test_an_auto_gate_is_explained_as_it_opens(self):
        self.ok("config-set", "explain.plan", "auto")
        tid = self.new_task()
        self.ok("stage", tid, "plan")
        r = self.ok("await", tid, "--gate", "hard", "--question", "Approve the plan?")
        self.assertIn("Spawn janus:explainer now", r.out)
        st = self.state(tid)
        self.assertEqual(st["gate"]["explained_at"], st["gate"]["opened"])
        self.assertTrue(st["gate"]["auto_explained"])
        self.assertEqual(st["stages"]["plan"].get("explanations", 0), 0)  # counts only the ones the human asked for
        self.assertIn("already chosen", self.refused("decide", tid, "explain"))

    def test_a_reopened_gate_is_explained_again(self):
        self.ok("config-set", "explain.plan", "auto")
        tid = self.new_task()
        self.at_gate(tid, "plan")
        self.ok("decide", tid, "revise", "--note", "smaller")
        self.clock.advance(60)
        self.ok("await", tid, "--gate", "hard")
        self.assertEqual(self.state(tid)["gate"]["explained_at"], self.clock.now())

    def test_other_gates_still_ask(self):
        self.ok("config-set", "explain.plan", "auto")
        tid = self.new_task()
        r = self.ok("stage", tid, "analysis") and self.ok("await", tid, "--gate", "hard")
        self.assertNotIn("explained automatically", r.out)
        self.assertNotIn("explained_at", self.state(tid)["gate"])
        self.ok("decide", tid, "explain")

    def test_a_light_gate_is_never_explained(self):
        self.ok("config-set", "explain.review", "auto")
        tid = self.new_task()
        self.at_gate(tid, "review", gate="light")
        self.assertNotIn("explained_at", self.state(tid)["gate"])

    def test_the_setting_is_checked(self):
        self.assertIn("hard-gate stages", self.refused("config-set", "explain.intake", "auto"))
        self.assertIn("ask", self.refused("config-set", "explain.plan", "always"))


class Followups(JanusTest):
    def test_unanswered_questions_take_the_recommended_option(self):
        tid = self.new_task()
        self.at_gate(tid, "review", artifact="review.md", followups=FOLLOWUPS)
        self.ok("decide", tid, "approve", "--answers", json.dumps([{"id": "d1", "answer": ["Memory", "Disk"]}]))
        answers = {a["id"]: a for a in self.state(tid)["decisions"][-1]["answers"]}
        self.assertEqual(answers["d1"]["answer"], ["Memory", "Disk"])
        self.assertEqual((answers["fix"]["answer"], answers["fix"]["recommended"]), ("Blockers and majors", True))

    def test_answers_are_written_into_the_approved_artifact(self):
        tid = self.new_task()
        self.at_gate(tid, "review", artifact="review.md", followups=FOLLOWUPS)
        self.ok("decide", tid, "approve", "--by", "dashboard", "--note", "ship it",
                "--answers", json.dumps([{"id": "fix", "answer": "All"}]))
        text = (self.task_dir(tid) / "review.md").read_text(encoding="utf-8")
        self.assertIn("## Settled at the review gate", text)
        self.assertIn("**fix** Which findings should be fixed?: All (the human's answer, in the dashboard)", text)
        self.assertIn("**d1** Cache where?: Disk (recommended; not answered)", text)
        self.assertIn("Note from the human: ship it", text)

    def test_answers_to_unknown_questions_are_refused(self):
        tid = self.new_task()
        self.at_gate(tid, "review", followups=FOLLOWUPS)
        err = self.refused("decide", tid, "approve", "--answers", json.dumps([{"id": "nope", "answer": "x"}]))
        self.assertIn("this gate's follow-ups", err)
        self.assertEqual(self.state(tid)["status"], "awaiting-human")

    def test_malformed_followups_are_refused(self):
        tid = self.new_task()
        self.ok("stage", tid, "review")
        for bad, msg in (([{"id": "x", "question": "?", "options": []}], "1-6 options"),
                         ([FOLLOWUPS[0], FOLLOWUPS[0]], "appears twice"),
                         ([{**FOLLOWUPS[0], "recommended": 9}], "recommended must be")):
            f = self.write(tid, "bad.json", json.dumps(bad))
            self.assertIn(msg, self.refused("await", tid, "--gate", "hard", "--followups", f))


class DashboardAnswers(JanusTest):
    def test_wait_hands_a_dashboard_answer_to_the_session_once(self):
        a, b = self.new_task(), self.new_task()
        self.at_gate(a)
        self.at_gate(b, "plan")
        self.ok("decide", b, "revise", "--note", "split it", "--by", "dashboard")
        got = self.ok("wait", a, b, "--timeout", "0").json()
        self.assertEqual([(g["id"], g["decision"], g["note"], g["stage"]) for g in got],
                         [(b, "revise", "split it", "plan")])
        self.assertIsNone(self.state(b)["pending_decision"])
        self.assertEqual(self.ok("wait", a, b, "--timeout", "0").json(), [])

    def test_without_ids_every_task_is_heard(self):
        # the session waits on the gate it just opened; the human answers somewhere else
        a, b, c = self.new_task(), self.new_task(), self.new_task()
        self.at_gate(a)
        self.at_gate(b, "plan")
        self.ok("hold", c, "--on", a)
        self.ok("decide", b, "abort", "--by", "dashboard")
        self.ok("release", c, "--by", "dashboard")
        got = self.ok("wait", "--timeout", "0").json()
        self.assertEqual(sorted((g["id"], g["decision"]) for g in got), [(b, "abort"), (c, "resume")])
        self.assertEqual(self.ok("wait", "--timeout", "0").json(), [])

    def test_a_dashboard_abort_finishes_a_split_parent_by_itself(self):
        parent = self.new_task("Parent")
        kids = [self.ok("create", "--title", t, "--parent", parent).json()["id"] for t in ("A", "B")]
        self.ok("status", parent, "split")
        self.ok("stage", kids[0], "plan")
        self.ok("status", kids[0], "done")
        self.at_gate(kids[1], "plan")
        self.ok("decide", kids[1], "abort", "--by", "dashboard")
        self.assertEqual(self.state(parent)["status"], "done")  # before any session picks the abort up
        self.ok("status", kids[1], "aborted")  # what the session then runs changes nothing more
        self.assertEqual([e["ev"] for e in self.events(parent)].count("status"), 2)

    def test_opening_a_gate_hands_over_answers_given_meanwhile(self):
        # terminal mode: no `wait` of its own before each gate; `await` brings what the dashboard answered
        a, b = self.new_task(), self.new_task()
        self.at_gate(a)
        self.ok("decide", a, "revise", "--note", "smaller", "--by", "dashboard")
        self.ok("stage", b, "plan")
        out = self.ok("await", b, "--gate", "hard", "--question", "Approve the plan?").out
        self.assertIn("Answered in the dashboard meanwhile", out)
        picked = json.loads(out[out.index("["):])
        self.assertEqual([(p["id"], p["decision"], p["note"]) for p in picked], [(a, "revise", "smaller")])
        self.assertEqual(self.ok("wait", "--timeout", "0").json(), [], "handed over once")
        self.assertNotIn("meanwhile", self.ok("await", b, "--gate", "hard", "--question", "Again?").out)

    def test_with_dashboard_answers_the_running_wait_hears_them_instead(self):
        a, b = self.new_task(), self.new_task()
        self.at_gate(a)
        self.ok("decide", a, "approve", "--by", "dashboard")
        self.ok("config-set", "gate_answers", "dashboard")
        self.ok("stage", b, "plan")
        self.assertNotIn("meanwhile", self.ok("await", b, "--gate", "hard", "--question", "Approve?").out)
        self.ok("config-set", "gate_answers", "terminal")
        self.assertNotIn("meanwhile", self.ok("await", b, "--gate", "hard", "--question", "Approve?",
                                              "--no-pickup").out)
        self.assertEqual([g["id"] for g in self.ok("wait", "--timeout", "0").json()], [a])

    def test_session_answers_are_not_handed_back(self):
        tid = self.new_task()
        self.at_gate(tid)
        self.ok("decide", tid, "approve")
        self.assertEqual(self.ok("wait", tid, "--timeout", "0").json(), [])


class Queue(JanusTest):
    def test_gates_lists_the_longest_wait_first(self):
        a, b, c = self.new_task("A"), self.new_task("B"), self.new_task("C")
        self.at_gate(b, "plan")
        self.clock.advance(60)
        self.at_gate(a)
        self.clock.advance(60)
        self.at_gate(c, "review")
        self.ok("decide", c, "approve")
        rows = self.ok("gates", "--json").json()
        self.assertEqual([(r["id"], r["stage"]) for r in rows], [(b, "plan"), (a, "analysis")])
        self.assertEqual(self.ok("gates", c).out.strip(), "no open gates")

    def test_a_gate_answered_in_the_dashboard_leaves_the_queue_with_its_answer(self):
        a, b, other = self.new_task("A"), self.new_task("B"), self.new_task("Another session's")
        self.at_gate(a)
        self.at_gate(b, "plan")
        self.at_gate(other)
        self.ok("decide", a, "approve", "--by", "dashboard")
        self.ok("decide", other, "approve", "--by", "dashboard")
        out = self.ok("gates", a, b).out
        self.assertIn("Answered in the dashboard meanwhile", out)
        self.assertIn(f'"id": "{a}"', out)
        self.assertNotIn(f'"id": "{other}"', out, "only the tasks named are picked up")
        self.assertTrue(out.rstrip().endswith("Approve the plan?"), out)
        self.assertNotIn(f"  {a} ", out.split("]")[-1], "the answered gate is not listed")
        self.assertEqual([g["id"] for g in self.ok("wait", "--timeout", "0").json()], [other])


if __name__ == "__main__":
    unittest.main()

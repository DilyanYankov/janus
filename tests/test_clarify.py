"""Questions about a gate: the human asks before answering; the gate stays open and an agent answers."""
import json
import unittest

from helpers import JanusTest

FOLLOWUPS = [{"id": "D1", "question": "Where should the recording go?", "recommended": 0,
              "options": [{"label": "New file"}, {"label": "Existing file"}]}]


class Clarify(JanusTest):
    def plan_gate(self):
        tid = self.new_task()
        self.at_gate(tid, "plan", artifact="plan.md", followups=FOLLOWUPS)
        return tid

    def test_a_question_keeps_the_gate_open(self):
        tid = self.plan_gate()
        gate = self.state(tid)["gate"]
        out = self.ok("decide", tid, "clarify", "--about", "D1", "--note", "Why not the existing file?").out
        self.assertIn("clarify-1.md", out)
        st = self.state(tid)
        self.assertEqual((st["status"], st["gate"]), ("awaiting-human", gate), "nothing else changes")
        self.assertEqual([(c["n"], c["stage"], c["about"], c["question"]) for c in st["clarifications"]],
                         [(1, "plan", "D1", "Why not the existing file?")])
        self.ok("decide", tid, "clarify", "--note", "What does the plan leave out?")
        self.assertEqual([(c["n"], c["about"]) for c in self.state(tid)["clarifications"]], [(1, "D1"), (2, "")])
        self.ok("decide", tid, "approve")
        self.assertEqual(self.state(tid)["status"], "working", "the gate is still answered as usual")

    def test_a_question_needs_words_and_a_real_follow_up(self):
        tid = self.plan_gate()
        self.assertIn("say what you want to know", self.refused("decide", tid, "clarify"))
        self.assertIn("not one of this gate's questions", self.refused("decide", tid, "clarify", "--about", "D9", "--note", "?"))
        self.assertIn("belongs to clarify", self.refused("decide", tid, "approve", "--about", "D1"))
        self.assertEqual(self.state(tid)["clarifications"], [])

    def test_the_session_picks_up_a_dashboard_question(self):
        tid = self.plan_gate()
        self.ok("decide", tid, "clarify", "--about", "D1", "--note", "Why?", "--by", "dashboard")
        picked = self.ok("wait", "--timeout", "0").json()
        self.assertEqual([(p["id"], p["decision"], p["n"], p["about"], p["note"]) for p in picked],
                         [(tid, "clarify", 1, "D1", "Why?")])
        self.assertEqual(self.state(tid)["status"], "awaiting-human")

    def test_brief_lists_the_answered_questions(self):
        tid = self.plan_gate()
        self.ok("decide", tid, "clarify", "--about", "D1", "--note", "Why?")
        self.ok("decide", tid, "clarify", "--note", "And this?")
        self.assertNotIn("clarifications", self.ok("brief", tid).out, "nothing answered yet")
        self.write(tid, "clarify-1.md", "Because the existing file is shared.\n")
        self.assertIn("clarifications (the human's questions, answered): clarify-1.md (D1)", self.ok("brief", tid).out)


if __name__ == "__main__":
    unittest.main()

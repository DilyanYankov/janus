"""Your turn: a gate for steps only the human can do, closed by Done once its check passes."""
import pathlib
import sys
import unittest

from helpers import JanusTest

STEPS = "# Record the fixtures\n\n- [ ] Run the recorder\n\n  ```\n  npm run record\n  ```\n- [ ] Commit nothing\n"


def check_for(name):
    """A check that passes once `name` exists where it runs, the same on every OS."""
    return (f'"{sys.executable}" -c "import os, sys; print(\'looking for {name}\'); '
            f'sys.exit(0 if os.path.exists(\'{name}\') else 1)"')


class YourTurn(JanusTest):
    def open_turn(self, tid, check=None):
        self.ok("stage", tid, "implement")
        self.write(tid, "human-steps.md", STEPS)
        args = ["your-turn", tid, "--title", "Record the fixtures"]
        if check:
            args += ["--check", check]
        out = self.ok(*args).out
        return out, self.state(tid)["gate"]

    def test_it_opens_a_your_turn_gate_on_the_steps(self):
        tid = self.new_task()
        out, gate = self.open_turn(tid, check_for("fixture.json"))
        self.assertEqual((gate["kind"], gate["artifact"], gate["question"]),
                         ("your-turn", "human-steps.md", "Record the fixtures"))
        self.assertEqual(gate["check"], check_for("fixture.json"))
        self.assertEqual(self.state(tid)["status"], "awaiting-human")
        self.assertIn("Done | Can't do it", out)

    def test_the_steps_come_first(self):
        tid = self.new_task()
        self.ok("stage", tid, "implement")
        self.assertIn("write the steps first", self.refused("your-turn", tid, "--title", "Record"))

    def test_a_check_belongs_to_a_your_turn_gate_only(self):
        tid = self.new_task()
        self.ok("stage", tid, "plan")
        self.write(tid, "plan.md", "# Plan\n")
        err = self.refused("await", tid, "--gate", "hard", "--question", "Approve?", "--artifact", "plan.md",
                           "--check", "true")
        self.assertIn("--check belongs to a your-turn gate", err)

    def test_done_waits_for_the_check(self):
        tid = self.new_task()
        self.open_turn(tid, check_for("fixture.json"))
        err = self.refused("decide", tid, "approve")
        self.assertIn("Not done yet", err)
        self.assertIn("looking for fixture.json", err, "the check's output tells the human what is missing")
        self.assertEqual(self.state(tid)["status"], "awaiting-human", "a failed check records nothing")

        (self.project / "fixture.json").write_text("{}", encoding="utf-8")
        self.ok("decide", tid, "approve", "--note", "recorded both")
        st = self.state(tid)
        self.assertEqual(st["status"], "working")
        last = st["decisions"][-1]
        self.assertEqual((last["decision"], last["note"]), ("approve", "recorded both"))
        self.assertEqual(self.events(tid)[-1]["check"], {"cmd": check_for("fixture.json"), "ok": True})

    def test_done_without_a_check_is_taken_at_its_word(self):
        tid = self.new_task()
        self.open_turn(tid)
        self.ok("decide", tid, "approve")
        self.assertEqual(self.state(tid)["status"], "working")

    def test_cant_do_it_needs_a_reason(self):
        tid = self.new_task()
        self.open_turn(tid, check_for("fixture.json"))
        self.assertIn("needs a reason", self.refused("decide", tid, "revise"))
        self.ok("decide", tid, "revise", "--note", "the account is locked")
        st = self.state(tid)
        self.assertEqual((st["status"], st["decisions"][-1]["note"]), ("working", "the account is locked"))

    def test_the_steps_file_is_left_as_written(self):
        tid = self.new_task()
        self.open_turn(tid)
        self.ok("decide", tid, "approve")
        self.assertEqual((self.task_dir(tid) / "human-steps.md").read_text(encoding="utf-8"), STEPS)
        self.assertNotEqual(self.state(tid)["decisions"][-1]["decision"], "edit")


class ByHand(JanusTest):
    """Each piece of work a person did by hand stays in the task's state, for the dashboard to mark."""
    open_turn = YourTurn.open_turn

    def test_a_your_turn_gate_is_kept_with_its_stage_time_and_outcome(self):
        tid = self.new_task()
        self.open_turn(tid)
        self.assertEqual(self.state(tid)["manual"], [{"kind": "your-turn", "stage": "implement", "what": "Record the fixtures",
                                                      "from": self.clock.now(), "to": None, "outcome": None}])
        start = self.clock.now()
        self.clock.advance(600)
        self.ok("decide", tid, "revise", "--note", "the recorder needs a login I don't have")
        self.clock.advance(60)
        self.ok("your-turn", tid, "--title", "Record with the shared login")
        self.clock.advance(300)
        self.ok("decide", tid, "approve")
        m = self.state(tid)["manual"]
        self.assertEqual([(x["what"], x["from"], x["outcome"]) for x in m],
                         [("Record the fixtures", start, "couldn't"), ("Record with the shared login", m[1]["from"], "done")])
        self.assertTrue(all(x["to"] for x in m))

    def test_a_hold_for_a_human_test_is_kept_too(self):
        tid = self.new_task()
        self.ok("stage", tid, "test")
        self.ok("hold", tid, "--human-test", "Play the alert on a phone")
        m = self.state(tid)["manual"]
        self.assertEqual([(x["kind"], x["stage"], x["what"], x["to"]) for x in m],
                         [("human-test", "test", "Play the alert on a phone", None)])
        self.clock.advance(900)
        self.ok("release", tid)
        m = self.state(tid)["manual"]
        self.assertEqual((m[0]["outcome"], m[0]["to"]), ("done", self.clock.now()))

    def test_other_holds_and_gates_are_not_by_hand(self):
        tid = self.new_task()
        self.at_gate(tid, "plan")
        self.ok("decide", tid, "approve")
        self.ok("hold", tid, "--reason", "waiting for a decision upstairs")
        self.ok("release", tid)
        self.assertEqual(self.state(tid)["manual"], [])


class InTheWorktree(JanusTest):
    use_git = True

    def test_the_check_runs_where_the_code_is(self):
        tid = self.new_task()
        self.ok("stage", tid, "plan")
        self.ok("worktree", tid)
        wt = pathlib.Path(self.state(tid)["worktree"])
        self.ok("stage", tid, "implement")
        self.write(tid, "human-steps.md", STEPS)
        self.ok("your-turn", tid, "--title", "Record", "--check", check_for("fixture.json"))
        (self.project / "fixture.json").write_text("{}", encoding="utf-8")
        self.assertIn("Not done yet", self.refused("decide", tid, "approve"), "the project root is not the code")
        (wt / "fixture.json").write_text("{}", encoding="utf-8")
        self.ok("decide", tid, "approve")


if __name__ == "__main__":
    unittest.main()

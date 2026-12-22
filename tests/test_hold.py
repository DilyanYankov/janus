"""On hold: a task that waits on another task or on a human test. Nothing moves it until it is released."""
import unittest

from helpers import JanusTest


class Holding(JanusTest):
    def test_a_held_task_refuses_every_step(self):
        tid, other = self.new_task(), self.new_task()
        self.ok("stage", tid, "implement")
        self.assertIn("its agent may finish", self.ok("hold", tid, "--on", other, "--reason", "needs the API").out)
        st = self.state(tid)
        self.assertEqual((st["status"], st["mode"]), ("on-hold", "hold"))
        self.assertEqual((st["hold"]["kind"], st["hold"]["on"], st["hold"]["note"]), ("task", other, "needs the API"))
        for args in (("stage", tid, "test"), ("await", tid, "--gate", "hard"), ("status", tid, "done")):
            err = self.refused(*args)
            self.assertIn(f"{tid} is on hold (waiting on {other}: needs the API); nothing recorded", err)
        self.assertEqual(self.state(tid)["status"], "on-hold")

    def test_hold_time_is_counted_apart_from_work(self):
        tid = self.new_task()
        self.ok("stage", tid, "implement")
        self.clock.advance(100)
        self.ok("hold", tid, "--reason", "waiting for design")
        self.clock.advance(1000)
        self.ok("release", tid)
        stage = self.state(tid)["stages"]["implement"]
        self.assertEqual((stage["work"], stage["hold"], stage["wait"]), (100, 1000, 0))

    def test_releasing_work_in_progress_leaves_it_paused_for_a_session(self):
        tid = self.new_task()
        self.ok("stage", tid, "implement")
        self.ok("hold", tid, "--reason", "later")
        self.assertIn("re-run implement", self.ok("release", tid).out)
        st = self.state(tid)
        self.assertEqual((st["status"], st["paused_reason"], st["hold"]), ("paused", "released from hold", None))
        self.ok("stage", tid, "implement")
        self.assertEqual(self.state(tid)["status"], "working")

    def test_a_held_gate_reopens_as_it_was(self):
        tid = self.new_task()
        gate = self.at_gate(tid, "review", artifact="review.md")
        self.ok("hold", tid, "--human-test", "Try it on a phone")
        self.assertEqual(self.ok("gates").out.strip(), "no open gates")
        self.assertIn("is on hold (needs a human test: Try it on a phone)", self.refused("decide", tid, "approve"))
        self.clock.advance(500)
        self.assertIn("its gate is open again", self.ok("release", tid).out)
        st = self.state(tid)
        self.assertEqual(st["status"], "awaiting-human")
        self.assertEqual(st["gate"]["opened"], gate["opened"])
        self.ok("decide", tid, "approve", "--expect-opened", gate["opened"])
        self.assertEqual(self.state(tid)["stages"]["review"]["hold"], 500)

    def test_an_abort_is_still_allowed(self):
        tid = self.new_task()
        self.ok("hold", tid, "--reason", "maybe never")
        self.ok("status", tid, "aborted")
        self.assertEqual(self.state(tid)["status"], "aborted")

    def test_dashboard_holds_and_releases_wake_the_session(self):
        tid = self.new_task()
        self.ok("hold", tid, "--human-test", "Check the printer", "--by", "dashboard")
        got = self.ok("wait", tid, "--timeout", "0").json()
        self.assertEqual([(g["decision"], g["note"]) for g in got], [("hold", "needs a human test: Check the printer")])
        self.ok("release", tid, "--by", "dashboard")
        self.assertEqual([g["decision"] for g in self.ok("wait", tid, "--timeout", "0").json()], ["resume"])


class Refusals(JanusTest):
    def test_a_reason_is_required(self):
        tid = self.new_task()
        self.assertIn("say why", self.refused("hold", tid))

    def test_a_task_cannot_wait_on_itself_or_an_unknown_task(self):
        tid = self.new_task()
        self.assertIn("cannot wait on itself", self.refused("hold", tid, "--on", tid))
        self.assertIn("unknown task T-099", self.refused("hold", tid, "--on", "T-099"))

    def test_finished_or_held_tasks_cannot_be_held(self):
        done, held = self.new_task(), self.new_task()
        self.ok("status", done, "done")
        self.assertIn("is done; not held", self.refused("hold", done, "--reason", "x"))
        self.ok("hold", held, "--reason", "x")
        self.assertIn("is on-hold; not held", self.refused("hold", held, "--reason", "y"))

    def test_only_a_held_task_can_be_released(self):
        tid = self.new_task()
        self.assertIn("is not on hold", self.refused("release", tid))


if __name__ == "__main__":
    unittest.main()

"""Behaviour that needs real processes: racing answers, the session hooks, and git worktrees."""
import json
import os
import subprocess
import sys
import unittest

from helpers import ADLC, HOOK, JanusTest, git, run_cli


class RacingAnswers(JanusTest):
    def test_two_answers_at_once_record_exactly_one(self):
        tid = self.new_task()
        for round_ in range(3):
            self.at_gate(tid, "review")
            procs = [subprocess.Popen([sys.executable, str(ADLC), "--project", str(self.project), "decide", tid,
                                       decision, "--note", f"{who} {round_}", "--by", who],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
                     for decision, who in (("revise", "session"), ("approve", "dashboard"))]
            codes = [p.wait(timeout=30) for p in procs]
            for p in procs:
                p.stdout.close()
                p.stderr.close()
            self.assertEqual(sorted(codes), [0, 1], f"round {round_}: exactly one answer wins")
            decisions = [e for e in self.events(tid) if e["ev"] == "decision" and e["note"].endswith(str(round_))]
            self.assertEqual(len(decisions), 1)
            self.ok("wait", tid, "--timeout", "0")


class SessionHook(JanusTest):
    def hook(self, kind, payload):
        r = subprocess.run([sys.executable, str(HOOK), kind], input=json.dumps(payload), capture_output=True,
                           text=True, encoding="utf-8", timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_ending_a_session_pauses_its_working_tasks_but_not_its_gates(self):
        working, gated, untouched = self.new_task(), self.new_task(), self.new_task()
        self.ok("stage", working, "implement")
        self.at_gate(gated)
        cmd = f"python3 {ADLC} --project {self.project} stage {working} implement && echo {gated}"
        self.hook("track", {"session_id": "s1", "cwd": str(self.project), "tool_input": {"command": cmd},
                            "tool_response": {"stdout": f"{gated} awaiting human"}})
        self.hook("track", {"session_id": "s1", "cwd": str(self.project), "tool_input": {"command": "ls"}})
        self.hook("end", {"session_id": "s1", "cwd": str(self.project), "transcript_path": "/nonexistent"})
        self.assertEqual(self.state(working)["status"], "paused")
        self.assertEqual(self.state(working)["paused_reason"], "session ended")
        self.assertEqual(self.state(gated)["status"], "awaiting-human")
        self.assertEqual(self.state(untouched)["status"], "working", "only the session's own tasks are paused")
        self.assertFalse((self.home / "sessions" / "s1.json").exists())

    def test_bad_input_never_breaks_the_session(self):
        r = subprocess.run([sys.executable, str(HOOK), "track"], input="not json", capture_output=True,
                           text=True, encoding="utf-8", timeout=30)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))


class Worktrees(JanusTest):
    use_git = True

    def test_worktree_diff_and_snapshot(self):
        tid = self.new_task("Greet the user")
        made = self.ok("worktree", tid).json()
        wt = made["worktree"]
        self.assertEqual(made["branch"], f"adlc/{tid.lower()}-greet-the-user")
        self.assertEqual(self.ok("worktree", tid).json()["worktree"], wt, "a second call reuses it")
        self.assertEqual(made["base_sha"], git(self.project, "rev-parse", "HEAD"))
        self.assertTrue(str(wt).startswith(str(self.home / "worktrees")))

        with open(os.path.join(wt, "README.md"), "a", encoding="utf-8") as f:
            f.write("more\n")
        self.ok("snapshot", tid)
        with open(os.path.join(wt, "new.txt"), "w", encoding="utf-8") as f:
            f.write("new file\n")
        since = self.ok("diff", tid, "--since-snapshot").out
        self.assertIn("new.txt", since)
        self.assertNotIn("README.md", since)
        full = (self.task_dir(tid) / "changes.diff").read_text(encoding="utf-8")
        self.assertIn("+more", full)
        self.assertIn("+new file", full)
        self.assertEqual(git(wt, "status", "--porcelain").count("A "), 0, "the real index is untouched")

    def test_diff_needs_a_worktree(self):
        tid = self.new_task()
        self.assertIn("has no worktree yet", self.refused("diff", tid))


class Cli(JanusTest):
    def test_errors_and_non_ascii_text_survive_a_real_process(self):
        tid = self.new_task("Café ☕ menu")
        r = run_cli(self.project, "show", tid, env={"PYTHONIOENCODING": "ascii"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["title"], "Café ☕ menu")
        r = run_cli(self.project, "decide", tid, "approve")
        self.assertEqual(r.returncode, 1)
        self.assertTrue(r.stderr.startswith("adlc: "))


if __name__ == "__main__":
    unittest.main()

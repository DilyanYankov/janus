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

    def test_entering_a_stage_does_what_the_stage_needs_first(self):
        tid = self.new_task("Greet the user")
        out = self.ok("stage", tid, "plan").out.splitlines()
        self.assertEqual(out[0], f"{tid} -> plan")
        made = json.loads(out[1])
        self.assertEqual(made["worktree"], self.state(tid)["worktree"], "Plan makes the worktree")
        self.assertEqual(json.loads(self.ok("stage", tid, "plan").out.splitlines()[1])["worktree"],
                         made["worktree"], "a revised plan keeps it")
        with open(os.path.join(made["worktree"], "README.md"), "a", encoding="utf-8") as f:
            f.write("more\n")
        self.assertIn("snapshot", self.ok("stage", tid, "implement").out, "Implement takes the snapshot")
        with open(os.path.join(made["worktree"], "new.txt"), "w", encoding="utf-8") as f:
            f.write("new file\n")
        since = self.ok("diff", tid, "--since-snapshot").out
        self.assertIn("new.txt", since)
        self.assertNotIn("README.md", since)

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


class LatestBase(JanusTest):
    """The base branch moves on while a task works: merge-check tests the change there, update-branch moves it."""
    use_git = True

    def setUp(self):
        super().setUp()
        (self.project / "app.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")
        git(self.project, "add", "-A")
        git(self.project, "commit", "-m", "app")
        self.tid = self.new_task("Change two")
        self.wt = self.ok("worktree", self.tid).json()["worktree"]
        self.edit(self.wt, "app.txt", "one\nTWO\nthree\n")
        self.edit(self.wt, "added.txt", "new file of the task\n")

    def edit(self, where, name, text):
        with open(os.path.join(where, name), "w", encoding="utf-8") as f:
            f.write(text)

    def base_moves(self, name, text):
        self.edit(self.project, name, text)
        git(self.project, "add", "-A")
        git(self.project, "commit", "-m", f"base changes {name}")

    def test_nothing_to_do_while_the_base_stands_still(self):
        out = self.ok("merge-check", self.tid).json()
        self.assertEqual((out["result"], out["behind"], out["dir"]), ("current", 0, None))
        self.assertEqual(self.state(self.tid)["metrics"]["merge_check"], "current")
        self.assertEqual(self.ok("update-branch", self.tid).json()["behind"], 0)

    def test_merge_check_puts_the_change_on_the_new_base(self):
        self.base_moves("other.txt", "from another PR\n")
        out = self.ok("merge-check", self.tid).json()
        self.assertEqual((out["result"], out["behind"], out["conflicts"]), ("clean", 1, []))
        d = out["dir"]
        with open(os.path.join(d, "app.txt"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "one\nTWO\nthree\n")
        self.assertTrue(os.path.exists(os.path.join(d, "other.txt")), "the base's new work is there")
        self.assertTrue(os.path.exists(os.path.join(d, "added.txt")), "and so is the task's new file")
        self.assertEqual(git(self.wt, "status", "--porcelain").count("other.txt"), 0, "the task's worktree is untouched")
        self.ok("merge-check", self.tid, "--cleanup")
        self.assertFalse(os.path.exists(d))
        self.assertNotIn(d, git(self.project, "worktree", "list"))

    def test_merge_check_reports_conflicts(self):
        self.base_moves("app.txt", "one\nzwei\nthree\n")
        out = self.ok("merge-check", self.tid).json()
        self.assertEqual((out["result"], out["conflicts"], out["dir"]), ("conflicts", ["app.txt"], None))
        self.assertEqual(self.state(self.tid)["metrics"]["merge_check"], "conflicts")

    def test_update_branch_moves_the_task_onto_the_new_base(self):
        self.base_moves("other.txt", "from another PR\n")
        new_base = git(self.project, "rev-parse", "HEAD")
        out = self.ok("update-branch", self.tid).json()
        self.assertEqual((out["behind"], out["conflicts"], out["base_sha"]), (1, [], new_base))
        self.assertEqual(git(self.wt, "rev-parse", "HEAD"), new_base)
        self.assertEqual(self.state(self.tid)["base_sha"], new_base)
        diff = self.ok("diff", self.tid, "--stat").out
        self.assertIn("app.txt", diff)
        self.assertIn("added.txt", diff)
        self.assertNotIn("other.txt", diff, "the diff stays the task's own")

    def test_update_branch_leaves_conflict_markers_and_a_backup(self):
        self.base_moves("app.txt", "one\nzwei\nthree\n")
        out = self.ok("update-branch", self.tid).json()
        self.assertEqual((out["conflicts"], out["backup"]), (["app.txt"], "stash@{0}"))
        with open(os.path.join(self.wt, "app.txt"), encoding="utf-8") as f:
            text = f.read()
        self.assertIn("<<<<<<<", text)
        self.assertIn("TWO", text)
        self.assertIn("zwei", text)
        self.assertTrue(os.path.exists(os.path.join(self.wt, "added.txt")))
        self.assertEqual(git(self.wt, "diff", "--name-only", "--diff-filter=U"), "", "no half-done merge state")

    def commit_task(self):
        git(self.wt, "add", "-A")
        git(self.wt, "commit", "-m", "task work")

    def test_after_the_pr_update_branch_merges_the_base_in(self):
        self.commit_task()
        self.base_moves("other.txt", "from another PR\n")
        new_base = git(self.project, "rev-parse", "HEAD")
        out = self.ok("update-branch", self.tid).json()
        self.assertEqual((out["merged"], out["behind"], out["conflicts"]), (True, 1, []))
        self.assertEqual(git(self.wt, "rev-list", "--count", f"{new_base}..HEAD"), "2", "task commit + merge commit")
        self.assertEqual(self.state(self.tid)["base_sha"], new_base)
        diff = self.ok("diff", self.tid, "--stat").out
        self.assertIn("app.txt", diff)
        self.assertNotIn("other.txt", diff)
        self.assertEqual(self.ok("update-branch", self.tid).json()["behind"], 0, "nothing left to merge")

    def test_after_the_pr_a_conflicting_merge_stays_open_for_the_implementer(self):
        self.commit_task()
        self.base_moves("app.txt", "one\nzwei\nthree\n")
        out = self.ok("update-branch", self.tid).json()
        self.assertEqual(out["conflicts"], ["app.txt"])
        self.assertIn("commit --no-edit", out["finish"])
        with open(os.path.join(self.wt, "app.txt"), encoding="utf-8") as f:
            self.assertIn("<<<<<<<", f.read())

    def test_uncommitted_changes_on_a_branch_with_commits_are_refused(self):
        self.commit_task()
        self.edit(self.wt, "app.txt", "half done\n")
        self.assertIn("commit them first", self.refused("update-branch", self.tid))


class LongWait(JanusTest):
    def test_a_waiting_session_hears_a_task_created_after_it_started(self):
        env = {**os.environ, "ADLC_HOME": str(self.home)}
        w = subprocess.Popen([sys.executable, str(ADLC), "--project", str(self.project), "wait", "--timeout", "20"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", env=env)
        self.addCleanup(lambda: w.poll() is None and w.kill())
        tid = run_cli(self.project, "create", "--title", "Later").stdout and json.loads(
            run_cli(self.project, "list", "--json").stdout)[-1]["id"]
        run_cli(self.project, "await", tid, "--gate", "light")
        run_cli(self.project, "decide", tid, "approve", "--by", "dashboard")
        out, _ = w.communicate(timeout=15)
        self.assertEqual([(g["id"], g["decision"]) for g in json.loads(out)], [(tid, "approve")])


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

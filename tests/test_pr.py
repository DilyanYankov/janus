"""Following the PR once it is open: waiting for the merge, failing checks, conflicts, and the merge itself."""
import unittest

from helpers import JanusTest, load_adlc

adlc = load_adlc()


class Summary(unittest.TestCase):
    def summary(self, rollup, state="OPEN", mergeable="MERGEABLE"):
        return adlc._pr_summary({"state": state, "mergeable": mergeable, "statusCheckRollup": rollup})

    def test_check_runs_and_commit_statuses(self):
        ok = {"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"}
        skipped = {"name": "deploy", "status": "COMPLETED", "conclusion": "SKIPPED"}
        running = {"name": "lint", "status": "IN_PROGRESS", "conclusion": ""}
        failed = {"name": "test (windows)", "status": "COMPLETED", "conclusion": "FAILURE"}
        status_pending = {"__typename": "StatusContext", "context": "ci/legacy", "state": "PENDING"}
        status_error = {"context": "ci/legacy", "state": "ERROR"}
        self.assertEqual(self.summary([ok, skipped])["checks"], "pass")
        self.assertEqual(self.summary([ok, running])["checks"], "pending")
        self.assertEqual(self.summary([ok, status_pending])["checks"], "pending")
        s = self.summary([ok, running, failed, status_error])
        self.assertEqual((s["checks"], s["failed"]), ("fail", ["ci/legacy", "test (windows)"]))
        self.assertEqual(self.summary([])["checks"], "none")

    def test_what_stops_a_merge(self):
        self.assertIsNone(adlc._pr_problem({"state": "OPEN", "checks": "pending", "mergeable": "UNKNOWN"}))
        self.assertEqual(adlc._pr_problem({"state": "OPEN", "checks": "fail", "failed": ["test"]}),
                         "checks failed: test")
        self.assertEqual(adlc._pr_problem({"state": "OPEN", "checks": "pass", "mergeable": "CONFLICTING"}),
                         "it conflicts with the base branch")
        self.assertEqual(adlc._pr_problem({"state": "CLOSED"}), "the PR was closed without merging")


class Following(JanusTest):
    URL = "https://github.com/example/repo/pull/7"

    def setUp(self):
        super().setUp()
        self.github = {"state": "OPEN", "mergeable": "UNKNOWN", "checks": "pending", "failed": []}
        self.adlc._pr_view = lambda root, url: dict(self.github)
        self.tid = self.new_task()
        self.ok("stage", self.tid, "pr")
        self.clock.advance(30)
        self.ok("set", self.tid, "pr_url", self.URL)

    def github_says(self, **kw):
        self.github.update(kw)

    def test_an_open_pr_waits_for_the_merge_and_counts_as_waiting(self):
        st = self.state(self.tid)
        self.assertEqual((st["status"], st["mode"], st["pr"]["state"]), ("awaiting-merge", "wait", "OPEN"))
        self.clock.advance(3600)
        self.ok("stage", self.tid, "closeout")
        pr = self.state(self.tid)["stages"]["pr"]
        self.assertEqual((pr["work"], pr["wait"]), (30, 3600))

    def test_a_merge_hands_close_out_to_the_session(self):
        self.ok("pr-check")
        self.assertIsNone(self.state(self.tid)["pending_decision"], "pending checks need nobody")
        self.github_says(checks="pass", mergeable="MERGEABLE")
        self.ok("pr-check")
        self.github_says(state="MERGED")
        out = self.ok("pr-check").json()
        self.assertEqual((out[0]["state"], out[0]["problem"]), ("MERGED", None))
        got = self.ok("wait", self.tid, "--timeout", "0").json()
        self.assertEqual([g["decision"] for g in got], ["merged"])
        self.ok("stage", self.tid, "closeout")
        self.assertEqual(self.ok("pr-check").json(), [], "a task in close-out has no PR to follow")

    def test_failing_checks_and_conflicts_need_the_human_once_each(self):
        self.github_says(checks="fail", failed=["test (windows)"])
        self.ok("pr-check")
        self.ok("pr-check")
        st = self.state(self.tid)
        self.assertEqual(st["pr"]["problem"], "checks failed: test (windows)")
        self.assertEqual(len([e for e in self.events(self.tid) if e["ev"] == "pr"]), 1, "unchanged: not recorded again")
        got = self.ok("wait", self.tid, "--timeout", "0").json()
        self.assertEqual([(g["decision"], g["note"]) for g in got], [("pr-problem", "checks failed: test (windows)")])
        self.github_says(checks="pass", failed=[], mergeable="CONFLICTING")
        self.ok("pr-check")
        got = self.ok("wait", self.tid, "--timeout", "0").json()
        self.assertEqual([g["note"] for g in got], ["it conflicts with the base branch"])

    def test_a_waiting_session_checks_its_prs(self):
        self.github_says(state="MERGED")
        got = self.ok("wait", self.tid, "--timeout", "3").json()
        self.assertEqual([g["decision"] for g in got], ["merged"])

    def test_github_errors_change_nothing(self):
        self.adlc._pr_view = lambda root, url: {"error": "gh: not logged in"}
        out = self.ok("pr-check").json()
        self.assertEqual(out[0]["error"], "gh: not logged in")
        self.assertEqual(self.state(self.tid)["status"], "awaiting-merge")

    def test_ending_the_session_leaves_a_pr_waiting(self):
        self.assertIn("not paused", self.ok("pause", self.tid).out)


if __name__ == "__main__":
    unittest.main()

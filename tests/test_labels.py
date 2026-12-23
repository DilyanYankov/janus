"""A task goes by its source's ID (#105, PROJ-12) wherever a person reads it; T-numbers stay the key."""
import json
import unittest

from helpers import JanusTest


class Labels(JanusTest):
    def gh_task(self, n, title="Search armour"):
        return self.new_task(title, "--source-type", "github", "--source-ref", str(n))

    def test_the_label_is_the_issue_number_or_the_jira_key(self):
        gh = self.gh_task(105)
        jira = self.new_task("Price rings", "--source-type", "jira", "--source-ref", "ABC-12")
        manual = self.new_task("Tidy up")
        self.assertEqual(self.state(gh)["label"], "#105")
        self.assertEqual(self.state(jira)["label"], "ABC-12")
        self.assertIsNone(self.state(manual)["label"], "no source ID: it goes by its T-number")

    def test_commands_take_the_issue_number_or_the_key(self):
        gh = self.gh_task(105)
        jira = self.new_task("Price rings", "--source-type", "jira", "--source-ref", "ABC-12")
        for given in ("105", "#105"):
            self.assertEqual(self.ok("show", given, "--brief").json()["id"], gh)
        self.assertEqual(self.ok("show", "abc-12", "--brief").json()["id"], jira, "a Jira key in any case")
        self.assertEqual(self.ok("show", gh.lower(), "--brief").json()["id"], gh, "and the T-number, as before")
        self.ok("stage", "105", "analysis")
        self.assertEqual(self.state(gh)["stage"], "analysis")
        self.assertIn("unknown task", self.refused("show", "999"), "an issue no task comes from")

    def test_several_ids_and_the_task_held_on(self):
        a, b = self.gh_task(105), self.gh_task(106, "Search rings")
        self.ok("hold", "106", "--on", "105")
        self.assertEqual(self.state(b)["hold"]["on"], a)
        self.ok("stage", a, "analysis")
        self.ok("await", "105", "--gate", "hard", "--question", "Approve the #105 analysis?")
        rows = self.ok("gates", "105", "106", "--json").json()
        self.assertEqual([(r["id"], r["label"]) for r in rows], [(a, "#105")])
        self.assertIn(f"#105 {a}", self.ok("gates", "105").out)

    def test_an_issue_two_tasks_share_must_be_named_by_t_number(self):
        a, b = self.gh_task(105), self.gh_task(105, "Again")
        msg = self.refused("show", "105")
        self.assertIn(a, msg)
        self.assertIn(b, msg)

    def test_brief_and_list_name_the_issue(self):
        gh = self.gh_task(105)
        self.assertTrue(self.ok("brief", gh).out.startswith(f"#105 ({gh}) · Search armour"))
        self.assertIn(f"#105 {gh}", self.ok("list").out)
        self.assertEqual(self.ok("show", gh, "--brief").json()["label"], "#105")


class IssueBranch(JanusTest):
    use_git = True

    def test_the_branch_carries_the_issue_number(self):
        tid = self.new_task("Search armour", "--source-type", "github", "--source-ref", "105")
        self.assertEqual(self.ok("worktree", tid).json()["branch"], "adlc/105-search-armour")

    def test_a_shared_issue_falls_back_to_the_t_number(self):
        self.new_task("First", "--source-type", "github", "--source-ref", "105")
        tid = self.new_task("Second", "--source-type", "github", "--source-ref", "105")
        self.assertEqual(self.ok("worktree", tid).json()["branch"], f"adlc/{tid.lower()}-second")


if __name__ == "__main__":
    unittest.main()

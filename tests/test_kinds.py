"""Doc and research tasks: a task's kind, a doc task's document, and the follow-up tasks a close-out proposes."""
import json
import os
import pathlib
import stat
import sys
import unittest
from unittest import mock

from helpers import JanusTest
from test_atlassian import AtlassianTest

PROPOSED = [{"id": "N1", "title": "Cache the exchange rate", "body": "Goal: one fetch an hour."},
            {"id": "N2", "title": "Show the rate's age", "body": "Goal: the age next to the price."}]


class Kinds(JanusTest):
    def test_a_task_is_code_until_the_analysis_says_otherwise(self):
        tid = self.new_task()
        self.assertEqual(self.state(tid)["kind"], "code")
        self.ok("set", tid, "kind", "research")
        self.assertEqual(self.state(tid)["kind"], "research")
        self.assertIn("kind is one of", self.refused("set", tid, "kind", "essay"))

    def test_subtasks_take_their_parents_kind(self):
        parent = self.new_task("Design the cache")
        self.ok("set", parent, "kind", "doc")
        kid = self.ok("create", "--title", "Part one", "--parent", parent).json()["id"]
        self.assertEqual(self.state(kid)["kind"], "doc")
        other = self.ok("create", "--title", "Part two", "--parent", parent, "--kind", "code").json()["id"]
        self.assertEqual(self.state(other)["kind"], "code")

    def test_a_document_stays_inside_the_worktree(self):
        tid = self.new_task()
        self.ok("set", tid, "document", "docs/adr/0007-cache.md")
        self.assertEqual(self.state(tid)["document"], "docs/adr/0007-cache.md")
        for bad in ("/etc/passwd.md", "../outside.md", "docs/../../x.md", "docs/adr/0007.txt", "C:/x.md"):
            self.assertIn("inside the worktree", self.refused("set", tid, "document", bad), bad)

    def test_brief_tells_the_agent_its_kind_and_document(self):
        tid = self.new_task("Record the cache decision")
        self.ok("config-set", "test_command", "npm test")
        self.ok("set", tid, "kind", "doc")
        self.ok("set", tid, "document", "docs/adr/0007-cache.md")
        out = self.ok("brief", tid).out
        self.assertIn("· doc task ·", out)
        self.assertIn("document: docs/adr/0007-cache.md (in the worktree)", out)
        self.assertNotIn("test command", out, "a document has no test command")
        self.assertEqual(self.ok("show", tid, "--brief").json()["kind"], "doc")


class FollowUps(JanusTest):
    def propose(self, tid, proposed=PROPOSED):
        self.write(tid, "follow-up-tasks.json", json.dumps(proposed))

    def test_follow_ups_land_in_the_local_inbox(self):
        tid = self.new_task("Which cache?")
        self.propose(tid)
        out = self.ok("followups-create", tid, "--only", "N2").json()
        self.assertEqual([(o["id"], o["created"]) for o in out], [("N2", ".adlc/inbox/show-the-rate-s-age.md")])
        text = (self.project / ".adlc/inbox/show-the-rate-s-age.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# Show the rate's age\n"))
        self.assertIn(f"Follow-up from {tid}", text)
        out = self.ok("followups-create", tid).json()
        self.assertEqual([o["id"] for o in out], ["N1"], "the one made already is not made twice")
        self.assertEqual([x["id"] for x in self.state(tid)["follow_ups"]], ["N2", "N1"])
        self.assertEqual(self.ok("followups-create", tid).json(), [])

    def test_a_bad_proposal_creates_nothing(self):
        tid = self.new_task()
        self.assertIn("follow-up-tasks.json", self.refused("followups-create", tid))
        self.propose(tid)
        self.assertIn("not proposed: N9", self.refused("followups-create", tid, "--only", "N1,N9"))
        self.propose(tid, [{"title": "no id"}])
        self.assertIn("expected a list", self.refused("followups-create", tid))
        self.assertFalse((self.project / ".adlc/inbox").exists() and
                         any(f.suffix == ".md" for f in (self.project / ".adlc/inbox").iterdir()))


@unittest.skipIf(sys.platform == "win32", "a script without an extension cannot stand in for gh on Windows")
class GitHubFollowUps(JanusTest):
    def test_follow_ups_become_issues_that_point_back(self):
        bin_dir = self.project.parent / "bin"
        bin_dir.mkdir()
        calls = self.project.parent / "gh-calls.json"
        gh = bin_dir / "gh"
        gh.write_text(f"#!{sys.executable}\nimport json, sys\n"
                      f"with open({str(calls)!r}, 'a') as f: f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
                      "print('https://github.com/o/r/issues/12')\n", encoding="utf-8")
        gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
        with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}):
            self.ok("init", "--source", "github", "--repo", "o/r")
            tid = self.ok("create", "--title", "Which cache?", "--source-type", "github", "--source-ref", "7").json()["id"]
            self.write(tid, "follow-up-tasks.json", json.dumps(PROPOSED[:1]))
            out = self.ok("followups-create", tid).json()
        self.assertEqual(out[0]["created"], "https://github.com/o/r/issues/12")
        args = json.loads(calls.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(args[:4], ["issue", "create", "-R", "o/r"])
        self.assertIn("Follow-up from #7", args[args.index("--body") + 1])


class JiraFollowUps(AtlassianTest):
    def test_follow_ups_become_issues_in_the_tasks_project(self):
        self.jira()
        tid = self.ok("intake-import", "ABC-1").json()["id"]
        self.write(tid, "follow-up-tasks.json", json.dumps(PROPOSED))
        out = self.ok("followups-create", tid).json()
        self.assertEqual([o["created"].rsplit("/", 1)[-1] for o in out], ["ABC-101", "ABC-102"])
        fields = self.fake.last("POST", "/rest/api/2/issue")["body"]["fields"]
        self.assertEqual((fields["project"], fields["issuetype"], fields["summary"]),
                         ({"key": "ABC"}, {"name": "Task"}, "Show the rate's age"))
        self.assertIn("Follow-up from ABC-1", fields["description"])


if __name__ == "__main__":
    unittest.main()

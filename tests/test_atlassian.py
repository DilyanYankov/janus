"""Jira as the task source and Bitbucket Cloud as the code host, against a fake of both REST APIs."""
import base64
import json
import os
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from helpers import JanusTest, git, load_adlc

JIRA_ENV = {"JIRA_EMAIL": "me@example.invalid", "JIRA_API_TOKEN": "jira-token"}
BB_ENV = {"BITBUCKET_API_TOKEN": "bb-token"}


class FakeAtlassian:
    """Jira's /rest/api/2 and Bitbucket's /2.0, with just the data the tests need. Records every request."""

    def __init__(self):
        self.requests = []
        self.issues = {
            "ABC-1": {"summary": "Show prices in divines", "description": "Prices *should* use divines.",
                      "issuetype": {"name": "Story", "hierarchyLevel": 0}, "labels": ["ui"],
                      "project": {"key": "ABC"}},
            "ABC-50": {"summary": "Price history", "description": "",
                       "issuetype": {"name": "Epic", "hierarchyLevel": 1}, "labels": [], "project": {"key": "ABC"}},
            "ABC-60": {"summary": "A sub-task", "description": "",
                       "issuetype": {"name": "Subtask", "hierarchyLevel": -1, "subtask": True}, "labels": [],
                       "project": {"key": "ABC"}},
        }
        self.next_key = 100
        self.pr = {"state": "OPEN", "statuses": [], "diffstat": [{"status": "modified"}]}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def handle_any(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                path = urllib.parse.urlparse(self.path).path
                fake.requests.append({"method": method, "path": path, "body": body,
                                      "auth": self.headers.get("Authorization")})
                code, out = fake.route(method, path, body)
                self.reply(code, out)

            def do_GET(self):
                self.handle_any("GET")

            def do_POST(self):
                self.handle_any("POST")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def route(self, method, path, body):
        j, pr = "/rest/api/2/", "/2.0/repositories/ws/repo/pullrequests"
        if method == "GET" and path.startswith(j + "issue/createmeta/ABC/issuetypes"):
            return 200, {"issueTypes": [{"id": "10001", "name": "Task", "subtask": False, "hierarchyLevel": 0},
                                        {"id": "10003", "name": "Subtask", "subtask": True, "hierarchyLevel": -1}]}
        if method == "POST" and path == j + "issue":
            self.next_key += 1
            return 201, {"id": str(self.next_key), "key": f"ABC-{self.next_key}"}
        if method == "POST" and path.endswith("/comment"):
            return 201, {"id": "55"}
        if method == "GET" and path.startswith(j + "issue/"):
            key = path.rsplit("/", 1)[-1]
            if key not in self.issues:
                return 404, {"errorMessages": ["Issue does not exist or you do not have permission to see it."]}
            return 200, {"key": key, "fields": self.issues[key]}
        if method == "GET" and path == "/2.0/repositories/ws/repo":
            return 200, {"full_name": "ws/repo"}
        if method == "POST" and path == pr:
            return 201, {"id": 7, "links": {"html": {"href": "https://bitbucket.org/ws/repo/pull-requests/7"}}}
        if method == "GET" and path == pr + "/7":
            return 200, {"id": 7, "state": self.pr["state"]}
        if method == "GET" and path == pr + "/7/statuses":
            return 200, {"values": self.pr["statuses"]}
        if method == "GET" and path == pr + "/7/diffstat":
            return 200, {"values": self.pr["diffstat"]}
        return 404, {"error": f"no route {method} {path}"}

    def last(self, method, suffix=""):
        return [r for r in self.requests if r["method"] == method and r["path"].endswith(suffix)][-1]


class AtlassianTest(JanusTest):
    def setUp(self):
        super().setUp()
        self.fake = FakeAtlassian()
        self.addCleanup(self.fake.server.server_close)
        self.addCleanup(self.fake.server.shutdown)  # cleanups run last-first: shut down, then close
        env = mock.patch.dict(os.environ, {**JIRA_ENV})
        env.start()
        self.addCleanup(env.stop)

    def jira(self):
        self.ok("init", "--source", "jira", "--site", self.fake.url + "/")


class JiraIntake(AtlassianTest):
    def test_an_issue_is_imported_by_its_key(self):
        self.jira()
        r = self.ok("intake-import", "abc-1").json()
        st = self.state(r["id"])
        self.assertEqual(st["title"], "Show prices in divines")
        self.assertEqual(st["type"], "feature")  # a Story
        self.assertEqual(st["source"]["ref"], "ABC-1")
        self.assertEqual(st["source"]["url"], f"{self.fake.url}/browse/ABC-1")
        task = (self.task_dir(r["id"]) / "task.md").read_text(encoding="utf-8")
        self.assertIn("Prices *should* use divines.", task)
        auth = base64.b64encode(b"me@example.invalid:jira-token").decode()
        self.assertEqual(self.fake.last("GET", "/ABC-1")["auth"], "Basic " + auth)
        self.assertIn("already imported", self.refused("intake-import", "ABC-1"))

    def test_several_keys_at_once_and_bad_keys(self):
        self.jira()
        self.fake.issues["ABC-2"] = dict(self.fake.issues["ABC-1"], summary="Second")
        out = self.ok("intake-import", "ABC-1", "ABC-2").out.strip().splitlines()
        self.assertEqual([json.loads(l)["id"] for l in out], ["T-001", "T-002"])
        self.assertIn("not a Jira issue key", self.refused("intake-import", "12"))
        self.assertIn("HTTP 404", self.refused("intake-import", "ABC-9"))

    def test_the_setup_is_checked(self):
        self.assertIn("--site", self.refused("init", "--source", "jira"))
        self.jira()
        self.assertEqual(self.ok("intake-list").json(), [])
        with mock.patch.dict(os.environ, {"JIRA_API_TOKEN": ""}):
            self.assertIn("JIRA_API_TOKEN", self.refused("intake-import", "ABC-1"))


class JiraWriteBack(AtlassianTest):
    def split(self, parent_key):
        self.jira()
        tid = self.ok("intake-import", parent_key).json()["id"]
        for title in ("Parse divines", "Show divines"):
            self.write(tid, "s.md", f"# {title}\n\n## What\n- **bold** and `code`\n")
            self.ok("create", "--title", title, "--body-file", self.task_dir(tid) / "s.md", "--parent", tid)
        return tid

    def test_split_creates_sub_tasks_under_a_story(self):
        tid = self.split("ABC-1")
        out = self.ok("source-split", tid).json()
        self.assertEqual([o["issue"].rsplit("/", 1)[-1] for o in out], ["ABC-101", "ABC-102"])
        fields = self.fake.last("POST", "/issue")["body"]["fields"]
        self.assertEqual((fields["parent"], fields["issuetype"], fields["project"]),
                         ({"key": "ABC-1"}, {"id": "10003"}, {"key": "ABC"}))
        self.assertIn("* *bold* and {{code}}", fields["description"])
        self.assertEqual(self.state("T-003")["source"]["ref"], "ABC-102")
        self.assertEqual(self.ok("source-split", tid).json(), [])  # already published

    def test_split_under_an_epic_creates_tasks(self):
        tid = self.split("ABC-50")
        self.ok("source-split", tid)
        self.assertEqual(self.fake.last("POST", "/issue")["body"]["fields"]["issuetype"], {"id": "10001"})

    def test_a_sub_task_keeps_its_subtasks_local(self):
        tid = self.split("ABC-60")
        self.assertIn("can't nest", self.ok("source-split", tid).out)
        self.assertFalse([r for r in self.fake.requests if r["method"] == "POST"])

    def test_close_out_comments_in_jira_markup(self):
        self.jira()
        tid = self.ok("intake-import", "ABC-1").json()["id"]
        f = self.write(tid, "closeout.md", "# Close-out\n\n## Metrics\n| Stage | Time |\n|---|---|\n| Plan | 7m |\n")
        self.assertIn("commented on ABC-1", self.ok("source-close", tid, "--body-file", f).out)
        self.assertEqual(self.fake.last("POST", "/comment")["body"]["body"],
                         "h1. Close-out\n\nh2. Metrics\n||Stage||Time||\n|Plan|7m|")


class MarkdownToJira(JanusTest):
    def test_lists_code_and_links(self):
        md = "1. first\n  - nested [docs](https://x.test)\n```\n**not bold**\n```"
        self.assertEqual(self.adlc._md_to_jira(md),
                         "# first\n** nested [docs|https://x.test]\n{code}\n**not bold**\n{code}")


class JiraBranch(AtlassianTest):
    use_git = True

    def test_the_branch_carries_the_key(self):
        self.jira()
        tid = self.ok("intake-import", "ABC-1").json()["id"]
        self.assertEqual(self.ok("worktree", tid).json()["branch"], "adlc/ABC-1-show-prices-in-divines")


class Bitbucket(AtlassianTest):
    use_git = True

    def setUp(self):
        super().setUp()
        git(self.project, "remote", "add", "origin", "git@bitbucket.org:ws/repo.git")
        self.ok("config-set", "code_host.api", self.fake.url + "/2.0")

    def at_pr(self):
        tid = self.new_task("Show prices")
        self.ok("stage", tid, "pr")
        self.ok("set", tid, "branch", "adlc/t-001-show-prices")
        self.write(tid, "pr.md", "---\ntitle: Show prices in divines\nbase: main\nhead: x\n---\n## Summary\nDone.\n")
        return tid

    def test_the_host_is_read_from_origin(self):
        host = self.adlc._code_host(self.project, self.adlc.load_config(self.project))
        self.assertEqual((host["type"], host["repo"]), ("bitbucket", "ws/repo"))
        git(self.project, "remote", "set-url", "origin", "https://github.com/me/thing.git")
        host = self.adlc._code_host(self.project, self.adlc.load_config(self.project))
        self.assertEqual((host["type"], host["repo"]), ("github", "me/thing"))

    def test_without_a_token_the_human_opens_the_pr(self):
        tid = self.at_pr()
        self.assertEqual(self.ok("pr-preflight").json()["mode"], "manual")
        out = self.ok("pr-create", tid).json()
        self.assertTrue(out["manual"])
        self.assertEqual(out["create_url"], "https://bitbucket.org/ws/repo/pull-requests/new?"
                                            "source=adlc%2Ft-001-show-prices&dest=main")
        self.assertIsNone(self.state(tid)["pr_url"])
        self.ok("set", tid, "pr_url", "https://bitbucket.org/ws/repo/pull-requests/7")
        self.assertIn("no BITBUCKET_API_TOKEN", self.ok("pr-check").json()[0]["error"])
        self.ok("pr-check", tid, "--state", "merged")
        self.assertEqual(self.state(tid)["pr"]["state"], "MERGED")

    def test_with_a_token_janus_opens_and_follows_the_pr(self):
        tid = self.at_pr()
        with mock.patch.dict(os.environ, BB_ENV):
            self.assertEqual(self.ok("pr-preflight").json()["mode"], "api")
            self.ok("pr-create", tid)
            sent = self.fake.last("POST", "/pullrequests")
            self.assertEqual(sent["body"]["source"], {"branch": {"name": "adlc/t-001-show-prices"}})
            self.assertEqual((sent["body"]["title"], sent["body"]["destination"]["branch"]["name"],
                              sent["body"]["description"]), ("Show prices in divines", "main", "## Summary\nDone."))
            st = self.state(tid)
            self.assertEqual((st["status"], st["pr_url"]),
                             ("awaiting-merge", "https://bitbucket.org/ws/repo/pull-requests/7"))

            self.fake.pr["statuses"] = [{"state": "FAILED", "name": "build"}, {"state": "SUCCESSFUL", "name": "lint"}]
            self.ok("pr-check")
            self.assertEqual(self.state(tid)["pr"]["problem"], "checks failed: build")
            self.fake.pr.update(statuses=[{"state": "SUCCESSFUL", "name": "build"}],
                                diffstat=[{"status": "merge conflict"}])
            self.ok("pr-check")
            self.assertEqual(self.state(tid)["pr"]["problem"], "it conflicts with the base branch")
            self.fake.pr.update(state="MERGED", diffstat=[])
            self.ok("pr-check")
            self.assertEqual(self.state(tid)["pr"]["state"], "MERGED")

    def test_a_declined_pr_is_closed(self):
        tid = self.at_pr()
        self.ok("set", tid, "pr_url", "https://bitbucket.org/ws/repo/pull-requests/7")
        self.fake.pr["state"] = "DECLINED"
        with mock.patch.dict(os.environ, BB_ENV):
            self.ok("pr-check")
        self.assertEqual(self.state(tid)["pr"]["problem"], "the PR was closed without merging")

    def test_a_token_that_cannot_reach_the_repo_fails_preflight(self):
        git(self.project, "remote", "set-url", "origin", "git@bitbucket.org:ws/other.git")
        with mock.patch.dict(os.environ, BB_ENV):
            r = self.run_adlc("pr-preflight")
        self.assertEqual(r.code, 1)
        self.assertIn("does not reach ws/other", r.out)

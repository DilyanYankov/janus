"""Shared setup for Janus's tests.

JanusTest gives each test a scratch project and a scratch ADLC_HOME, and runs adlc.py's commands
in-process with a fake clock, so stage and wait times can be checked to the second.
run_cli() runs adlc.py as a real process, for tests that need several at once.
"""
import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[1]
PLUGIN = REPO / "plugins" / "janus"
ADLC = PLUGIN / "scripts" / "adlc.py"
HOOK = PLUGIN / "scripts" / "session_hook.py"
SERVER = PLUGIN / "dashboard" / "server.py"


def load_adlc():
    """A fresh copy of adlc.py as a module, so patching one test's copy never leaks into another."""
    spec = importlib.util.spec_from_file_location("adlc_under_test", ADLC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Clock:
    """Stands in for adlc.now(): time moves only when a test says so."""

    def __init__(self):
        self.t = dt.datetime(2026, 1, 5, 9, 0, 0, tzinfo=dt.timezone.utc)

    def now(self):
        return self.t.isoformat(timespec="seconds")

    def advance(self, seconds):
        self.t += dt.timedelta(seconds=seconds)


class Result:
    def __init__(self, code, out, err):
        self.code, self.out, self.err = code, out, err

    def json(self):
        return json.loads(self.out)


def _text_stream():
    # main() reconfigures stdout and stderr, which a plain StringIO cannot do
    return io.TextIOWrapper(io.BytesIO(), encoding="utf-8", write_through=True)


def _read(stream):
    stream.seek(0)
    return stream.buffer.read().decode("utf-8")


def remove_tree(path):
    """Delete a scratch folder. Git marks its object files read-only, which Windows will not delete."""
    def make_writable(func, p, _exc):
        os.chmod(p, stat.S_IWRITE)
        func(p)
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=make_writable)
    else:
        shutil.rmtree(path, onerror=make_writable)


def git(cwd, *args):
    r = subprocess.run(["git", "-c", "user.name=Janus Test", "-c", "user.email=test@example.invalid",
                        "-c", "init.defaultBranch=main", "-c", "commit.gpgsign=false", *args],
                       cwd=cwd, capture_output=True, text=True, encoding="utf-8")
    if r.returncode:
        raise AssertionError(f"git {' '.join(args)} failed: {r.stderr}")
    return r.stdout.strip()


class JanusTest(unittest.TestCase):
    """A scratch project with Janus set up in it."""

    use_git = False

    def setUp(self):
        base = pathlib.Path(tempfile.mkdtemp(prefix="janus-test-")).resolve()
        self.addCleanup(remove_tree, base)
        self.home = base / "adlc-home"
        self.project = base / "project"
        self.project.mkdir()
        env = mock.patch.dict(os.environ, {"ADLC_HOME": str(self.home),
                                           "CLAUDE_CONFIG_DIR": str(base / "claude"),
                                           # commits adlc.py makes (merges) need an author on CI machines
                                           "GIT_AUTHOR_NAME": "Janus Test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
                                           "GIT_COMMITTER_NAME": "Janus Test",
                                           "GIT_COMMITTER_EMAIL": "test@example.invalid"})
        env.start()
        self.addCleanup(env.stop)
        if self.use_git:
            git(self.project, "init")
            (self.project / "README.md").write_text("hello\n", encoding="utf-8")
            git(self.project, "add", "-A")
            git(self.project, "commit", "-m", "first")
        self.adlc = load_adlc()
        self.adlc.HOME = self.home
        self.clock = Clock()
        self.adlc.now = self.clock.now
        self.ok("init", "--base-branch", "main")

    # ---- running commands ----

    def run_adlc(self, *args):
        out, err = _text_stream(), _text_stream()
        code = 0
        argv = ["adlc.py", "--project", str(self.project), *map(str, args)]
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            try:
                self.adlc.main()
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else 1
        return Result(code, _read(out), _read(err))

    def ok(self, *args):
        r = self.run_adlc(*args)
        if r.code:
            self.fail(f"adlc {' '.join(map(str, args))} failed ({r.code}): {r.err or r.out}")
        return r

    def refused(self, *args):
        """Run a command that must fail; returns its error message."""
        r = self.run_adlc(*args)
        if not r.code:
            self.fail(f"adlc {' '.join(map(str, args))} succeeded but should have been refused: {r.out}")
        return r.err

    # ---- reading state ----

    def task_dir(self, tid):
        return self.project / ".adlc" / "tasks" / tid

    def state(self, tid):
        """The task's state.json, after checking it matches a fresh derivation from its events."""
        stored = json.loads((self.task_dir(tid) / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(stored, self.adlc.derive(self.project, tid), "state.json drifted from events.jsonl")
        return stored

    def events(self, tid):
        return self.adlc.read_events(self.task_dir(tid))

    # ---- common setups ----

    def new_task(self, title="Add a thing", *extra):
        return self.ok("create", "--title", title, *extra).json()["id"]

    def write(self, tid, name, text):
        f = self.task_dir(tid) / name
        f.write_text(text, encoding="utf-8")
        return f

    def at_gate(self, tid, stage="analysis", gate="hard", artifact=None, followups=None):
        """Move a task into `stage` and open a gate there."""
        self.ok("stage", tid, stage)
        args = ["await", tid, "--gate", gate, "--question", f"Approve the {stage}?"]
        if artifact:
            if not (self.task_dir(tid) / artifact).exists():
                self.write(tid, artifact, f"# {artifact}\n")
            args += ["--artifact", artifact]
        if followups is not None:
            f = self.write(tid, "followups.json", json.dumps(followups))
            args += ["--followups", f]
        self.ok(*args)
        return self.state(tid)["gate"]


def run_cli(project, *args, env=None, timeout=30):
    """adlc.py as its own process: the way the session and the dashboard server run it."""
    return subprocess.run([sys.executable, str(ADLC), "--project", str(project), *map(str, args)],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          env={**os.environ, **(env or {})}, timeout=timeout)

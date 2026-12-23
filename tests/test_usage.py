"""Tokens and cost: pricing one model call, reading Claude Code's logs, and recording agent and session use."""
import json
import os
import pathlib
import re
import unittest

from helpers import JanusTest, load_adlc

adlc = load_adlc()

OPUS_CALL = {"input_tokens": 1000, "cache_creation_input_tokens": 3000, "cache_read_input_tokens": 10000,
             "output_tokens": 500, "cache_creation": {"ephemeral_1h_input_tokens": 1000}}
# Opus 5.5 per million: input 4, 5-minute write 5, 1-hour write 8, cache read 0.20, output 20
OPUS_USD = (1000 * 4 + 2000 * 5 + 1000 * 8 + 10000 * 0.20 + 500 * 20) / 1e6


class Pricing(unittest.TestCase):
    def test_a_call_is_priced_by_token_kind(self):
        c = adlc._counts(OPUS_CALL, "claude-opus-5-5")
        self.assertEqual((c["input"], c["cache_write"], c["cache_read"], c["output"]), (1000, 3000, 10000, 500))
        self.assertAlmostEqual(c["usd"], OPUS_USD)

    def test_fast_mode_and_us_only_routing(self):
        self.assertAlmostEqual(adlc._counts({**OPUS_CALL, "speed": "fast"}, "claude-opus-5-5")["usd"], OPUS_USD * 2)
        self.assertAlmostEqual(adlc._counts({**OPUS_CALL, "inference_geo": "us"}, "claude-opus-5-5")["usd"],
                               OPUS_USD * 1.1)

    def test_the_longest_matching_model_name_wins(self):
        self.assertEqual(adlc._price("claude-opus-5-5"), adlc.PRICES["claude-opus-5-5"])
        self.assertEqual(adlc._price("claude-opus-5"), adlc.PRICES["claude-opus-5"])
        self.assertEqual(adlc._price("claude-sonnet-5-5-preview"), adlc.PRICES["claude-sonnet-5-5"])

    def test_haiku_long_prompts_cost_more(self):
        short = {"input_tokens": 50_000, "cache_read_input_tokens": 40_000, "output_tokens": 100}
        long = {**short, "cache_read_input_tokens": 60_000}
        self.assertAlmostEqual(adlc._counts(short, "claude-haiku-5-5")["usd"],
                               (50_000 * 0.10 + 40_000 * 0.01 + 100 * 0.50) / 1e6)
        self.assertAlmostEqual(adlc._counts(long, "claude-haiku-5-5")["usd"],
                               (50_000 * 0.50 + 60_000 * 0.05 + 100 * 2.50) / 1e6)

    def test_unknown_models_are_counted_but_not_priced(self):
        c = adlc._counts(OPUS_CALL, "some-other-model")
        self.assertEqual((c["usd"], c["unpriced"]), (0.0, 14_500))
        self.assertEqual(adlc._counts(OPUS_CALL, "<synthetic>")["unpriced"], 0)


def record(mid, ts, usage, model="claude-opus-5-5", sidechain=False):
    return {"type": "assistant", "timestamp": ts, "isSidechain": sidechain, "uuid": mid + "-u",
            "message": {"id": mid, "model": model, "usage": usage}}


def write_log(path, records, tail=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records) + tail, encoding="utf-8")
    return path


U1 = {"input_tokens": 10, "output_tokens": 100}
U2 = {"input_tokens": 20, "output_tokens": 200}


class ReadingLogs(JanusTest):
    def test_a_message_logged_several_times_counts_once(self):
        log = write_log(self.project / "a.jsonl", [
            {"type": "user", "timestamp": "2026-01-05T09:00:00Z", "message": {"content": "go"}},
            record("m1", "2026-01-05T09:00:01Z", {"input_tokens": 10, "output_tokens": 5}),
            record("m1", "2026-01-05T09:00:02Z", U1),
            record("m2", "2026-01-05T09:00:03Z", U2)])
        c, offset, last, first = self.adlc._scan_usage(log)
        self.assertEqual((c["input"], c["output"]), (30, 300))
        self.assertEqual((offset, last[0], first), (log.stat().st_size, "m2", "2026-01-05T09:00:00Z"))

    def test_reading_continues_where_it_stopped_and_skips_a_half_written_line(self):
        log = write_log(self.project / "a.jsonl", [record("m1", "2026-01-05T09:00:01Z", U1)],
                        tail='{"type": "assistant", "mess')
        c, offset, last, _ = self.adlc._scan_usage(log)
        self.assertEqual(c["output"], 100)
        self.assertLess(offset, log.stat().st_size)
        with open(log, "a", encoding="utf-8") as f:  # the half line is finished, then the same message again
            f.write('age": {}}\n' + json.dumps(record("m1", "2026-01-05T09:00:02Z", U2)) + "\n")
        c, _, _, _ = self.adlc._scan_usage(log, offset, last)
        self.assertEqual(c["output"], 100, "a later copy of m1 replaces its earlier counts")

    def test_a_session_log_skips_its_subagents(self):
        log = write_log(self.project / "a.jsonl", [record("m1", "2026-01-05T09:00:01Z", U1),
                                                   record("m2", "2026-01-05T09:00:02Z", U2, sidechain=True)])
        self.assertEqual(self.adlc._scan_usage(log, sidechain=False)[0]["output"], 100)


class Recording(JanusTest):
    def logs_dir(self):
        return pathlib.Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / re.sub(r"[^A-Za-z0-9]", "-",
                                                                                   str(self.project))

    def agent_log(self, sid, run, description, ts, usages):
        d = self.logs_dir() / sid / "subagents"
        write_log(d / f"agent-{run}.jsonl",
                  [{"type": "user", "timestamp": ts, "message": {"content": "Do the work"}}]
                  + [record(f"{run}-{n}", ts, u, sidechain=True) for n, u in enumerate(usages)])
        (d / f"agent-{run}.meta.json").write_text(json.dumps({"description": description,
                                                              "agentType": "janus:tester"}), encoding="utf-8")
        return d / f"agent-{run}.jsonl"

    def test_an_agent_run_is_recorded_on_its_task_and_stage(self):
        tid = self.new_task()
        self.ok("stage", tid, "implement")
        started = self.clock.now()
        self.clock.advance(600)
        self.ok("stage", tid, "test")
        before = self.state(tid)["stages"]
        log = self.agent_log("s1", "a1", f"Implement {tid}", started.replace("+00:00", "Z"), [U1, U2])
        self.assertIn(f"recorded on {tid}", self.ok("usage-agent", "--transcript", log).out)
        self.ok("usage-agent", "--transcript", log)  # again: replaces, never adds
        st = self.state(tid)
        tok = st["tokens"]
        self.assertEqual((tok["runs"], tok["new"], tok["output"]), (1, 330, 300))
        self.assertEqual(list(tok["by_stage"]), ["implement"], "counted where the agent started, not where it ended")
        self.assertEqual(len([e for e in self.events(tid) if e["ev"] == "usage"]), 1)
        self.assertEqual(st["stages"], before, "recording tokens moves no clock")

    def test_cost_per_agent_names_the_models_it_ran_on(self):
        tid = self.new_task()
        ts = self.clock.now().replace("+00:00", "Z")
        log = self.agent_log("s1", "a1", f"Test {tid}", ts, [U1])
        self.ok("usage-agent", "--transcript", log, "--agent-type", "janus:tester")
        d = log.parent
        sonnet = record("b1", ts, U2, model="claude-sonnet-5-5", sidechain=True)
        write_log(d / "agent-a2.jsonl", [{"type": "user", "timestamp": ts, "message": {"content": "x"}}, sonnet,
                                         record("b2", ts, U1, model="<synthetic>", sidechain=True)])
        (d / "agent-a2.meta.json").write_text(json.dumps({"description": f"Review {tid}",
                                                          "agentType": "janus:reviewer"}), encoding="utf-8")
        self.ok("usage-agent", "--transcript", d / "agent-a2.jsonl")
        by = self.state(tid)["tokens"]["by_agent"]
        self.assertEqual(set(by), {"tester", "reviewer"})
        self.assertEqual((by["tester"]["models"], by["tester"]["runs"]), (["claude-opus-5-5"], 1))
        self.assertEqual(by["reviewer"]["models"], ["claude-sonnet-5-5"])
        self.assertAlmostEqual(by["reviewer"]["usd"], (20 * 2 + 200 * 10) / 1e6)

    def test_agents_of_other_work_are_ignored(self):
        self.new_task()
        log = self.agent_log("s1", "a1", "Explore the codebase", "2026-01-05T09:00:00Z", [U1])
        self.assertIn("nothing recorded", self.ok("usage-agent", "--transcript", log).out)

    def test_a_session_is_counted_as_its_log_grows(self):
        log = write_log(self.logs_dir() / "s1.jsonl", [record("m1", "2026-01-05T09:00:01Z", U1)])
        self.ok("usage-session", "--transcript", log)
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps(record("m2", "2026-01-05T09:00:02Z", U2)) + "\n")
            f.write(json.dumps(record("m2", "2026-01-05T09:00:02Z", U2)) + "\n")  # logged once per content block
        self.ok("usage-session", "--transcript", log)
        self.ok("usage-session", "--transcript", log)
        s = json.loads((self.project / ".adlc" / "usage.json").read_text(encoding="utf-8"))["sessions"]["s1"]
        self.assertEqual((s["input"], s["output"], s["calls"]), (30, 300, 2))
        self.assertAlmostEqual(s["usd"], (30 * 4 + 300 * 20) / 1e6)

    def test_import_finds_task_agents_and_janus_sessions(self):
        tid = self.new_task()
        self.agent_log("s1", "a1", f"Test {tid}", "2026-01-05T09:00:00Z", [U1])
        self.agent_log("s1", "a2", "Something else", "2026-01-05T09:00:00Z", [U2])
        write_log(self.logs_dir() / "s1.jsonl", [
            {"type": "user", "timestamp": "2026-01-05T09:00:00Z", "message": {"content": "python3 adlc.py list"}},
            record("m1", "2026-01-05T09:00:01Z", U1)])
        write_log(self.logs_dir() / "s2.jsonl", [record("m9", "2026-01-05T09:00:01Z", U2)])
        out = self.ok("usage-import").out
        self.assertIn("1 agent runs on 1 tasks; 1 Janus sessions", out)
        self.assertEqual(self.ok("usage-import").out, out, "running it again changes nothing")
        self.assertEqual(self.state(tid)["tokens"]["output"], 100)


if __name__ == "__main__":
    unittest.main()

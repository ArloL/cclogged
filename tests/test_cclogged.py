"""Usage-log tests. Run: python3 -m unittest discover -s tests"""

import glob
import gzip
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TESTS = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(TESTS)
SCRIPT = os.path.join(SRC, "cclogged")
FIX = os.path.join(TESTS, "fixtures")
SAMPLE = os.path.join(TESTS, "sample.json")
NOW = 1797790000  # 2026-12-20T18:06:40Z
H = 3600
D = 86400


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = self.tmp.name
        self.dir = os.path.join(self.t, "usage")
        self.env = dict(os.environ, CLAUDE_USAGE_DIR=self.dir, CLAUDE_USAGE_NOW=str(NOW),
                        CLAUDE_USAGE_MACHINE="testmac", CLAUDE_CONFIG_DIR=self.t)
        self.env.pop("CLAUDE_ENV_FILE", None)
        self.env.pop("CLAUDE_USAGE_SESSION", None)
        self.env.pop("CLAUDE_USAGE_TRANSCRIPT", None)
        self.env.pop("CLAUDE_USAGE_PROBE", None)
        self.env.pop("CCLOGGED_URL", None)

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, args, stdin="", env=None):
        return subprocess.run([sys.executable, SCRIPT] + args, input=stdin, capture_output=True,
                              text=True, env=env or self.env)

    def quiet(self, args, stdin="", env=None):
        p = self.run_cli(args, stdin, env)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""), args)

    def lines(self):
        out = []
        if not os.path.isdir(self.dir):
            return out
        for name in sorted(os.listdir(self.dir)):
            path = os.path.join(self.dir, name)
            if name.endswith(".jsonl.gz"):
                text = gzip.open(path, "rt").read()
            elif name.endswith(".jsonl"):
                text = open(path).read()
            else:
                continue
            out += [json.loads(l) for l in text.splitlines() if l]
        return out

    def kind(self, k):
        return [l for l in self.lines() if l.get("kind") == k]


class TurnTests(Base):
    def stop(self, event, transcript, env=None):
        self.quiet(["hook"], json.dumps({"hook_event_name": event, "session_id": "s1",
                                         "transcript_path": transcript, "cwd": "/p"}), env)

    def subagent(self, transcript):
        self.quiet(["hook"], json.dumps({"hook_event_name": "SubagentStop", "session_id": "s1",
                                         "transcript_path": "/nonexistent/main.jsonl", "agent_id": "ag1",
                                         "agent_type": "Explore", "agent_transcript_path": transcript}))

    def by_model(self, model):
        return [l for l in self.kind("turn") if l["model"] == model]

    def test_sums_and_dedupes(self):
        self.stop("Stop", f"{FIX}/main.jsonl")
        self.assertEqual(len(self.lines()), 2, "one line per model, C held back")
        opus = self.by_model("claude-opus-5-5")[0]
        self.assertEqual(
            {k: opus.get(k) for k in ["in", "out", "thinking", "cache_read", "cache_w1h", "api_calls", "tools",
                                      "web_search", "permission_mode", "session", "project", "branch", "effort", "t0"]},
            {"in": 10, "out": 100, "thinking": 40, "cache_read": 1000, "cache_w1h": 50, "api_calls": 1,
             "tools": {"Bash": 1}, "web_search": 1, "permission_mode": "auto", "session": "s1", "project": "/p",
             "branch": "b", "effort": "high", "t0": "2026-12-20T10:00:00Z"})
        self.assertEqual(
            {k: opus.get(k) for k in ["v", "kind", "machine", "entrypoint", "cc_version", "requested_model",
                                      "speed", "tier", "ts"]},
            {"v": 1, "kind": "turn", "machine": "testmac", "entrypoint": "cli", "cc_version": "9.9.9",
             "requested_model": "opus", "speed": "standard", "tier": "standard", "ts": "2026-12-20T10:00:01Z"})
        self.assertFalse({"cache_w5m", "agent", "web_fetch"} & set(opus), "zero and missing values omitted")
        self.assertEqual(self.by_model("claude-haiku-5-5")[0]["tools"], {"Read": 1})

    def test_session_end_flushes(self):
        self.stop("Stop", f"{FIX}/main.jsonl")
        self.stop("SessionEnd", f"{FIX}/main.jsonl")
        self.assertEqual(self.by_model("claude-opus-5-5")[-1]["out"], 7, "C logged on flush")
        self.assertEqual(len(self.lines()), 3)

    def test_second_run_only_new(self):
        self.stop("Stop", f"{FIX}/main.jsonl")
        self.stop("Stop", f"{FIX}/main.jsonl")
        self.assertEqual(len(self.lines()), 2)

    def test_skips_sidechain_in_main(self):
        self.stop("SessionEnd", f"{FIX}/main.jsonl")
        self.assertFalse([l for l in self.lines() if l.get("in") == 999])

    def test_partial_last_line(self):
        m = f"{self.t}/m.jsonl"
        open(m, "w").write(open(f"{FIX}/main.jsonl").read().rstrip("\n"))
        self.stop("SessionEnd", m)
        self.assertEqual(sum(l["out"] for l in self.by_model("claude-opus-5-5")), 100, "C incomplete, not read")
        open(m, "a").write("\n")
        self.stop("SessionEnd", m)
        self.assertEqual(sum(l["out"] for l in self.by_model("claude-opus-5-5")), 107, "C read once complete")

    def test_subagent_stop_uses_agent_transcript(self):
        self.subagent(f"{FIX}/agent.jsonl")
        l = self.lines()[0]
        self.assertEqual({k: l.get(k) for k in ["session", "agent", "agent_type", "in", "out", "tools"]},
                         {"session": "s1", "agent": "ag1", "agent_type": "Explore", "in": 3, "out": 30,
                          "tools": {"Grep": 1}})

    def with_subagent(self, shape):
        """A main transcript with a web-fetch subagent, for which Claude Code fires no SubagentStop."""
        main, subs = f"{self.t}/s1.jsonl", f"{self.t}/s1/subagents"
        os.makedirs(subs)
        shutil.copy(f"{FIX}/main.jsonl", main)
        shutil.copy(f"{FIX}/agent.jsonl", f"{subs}/agent-ag1.jsonl")
        with open(f"{subs}/agent-ag1.meta.json", "w") as f:
            json.dump({"agentType": "web-fetch", "requestShape": shape}, f)
        return main

    def agent_turns(self):
        return [(l["agent"], l["agent_type"], l["out"]) for l in self.kind("turn") if "agent_type" in l]

    def test_stop_logs_foreground_subagents_once(self):
        main = self.with_subagent("foreground")
        self.stop("Stop", main)
        self.assertEqual(self.agent_turns(), [("ag1", "web-fetch", 30)])
        self.stop("SessionEnd", main)
        self.assertEqual(len(self.agent_turns()), 1)

    def test_background_subagent_flushed_at_session_end(self):
        main = self.with_subagent("background")
        self.stop("Stop", main)
        self.assertEqual(self.agent_turns(), [], "may still be running, last message held back")
        self.stop("SessionEnd", main)
        self.assertEqual(self.agent_turns(), [("ag1", "web-fetch", 30)])

    def test_subagent_without_meta_does_not_block(self):
        main = self.with_subagent("foreground")
        os.remove(f"{self.t}/s1/subagents/agent-ag1.meta.json")
        self.stop("SessionEnd", main)
        self.assertEqual(self.agent_turns(), [("ag1", "subagent", 30)])

    def test_accounts_share_offsets(self):
        env = dict(self.env, HOME=self.t)
        del env["CLAUDE_USAGE_DIR"]
        self.stop("SessionEnd", f"{FIX}/main.jsonl", dict(env, CLAUDE_CONFIG_DIR=f"{self.t}/.claude"))
        self.stop("SessionEnd", f"{FIX}/main.jsonl", dict(env, CLAUDE_CONFIG_DIR=f"{self.t}/.claude-work"))
        self.assertEqual(glob.glob(f"{self.t}/.claude/usage/*.jsonl"), [f"{self.t}/.claude/usage/2026-12-20.jsonl"])
        self.assertEqual(glob.glob(f"{self.t}/.claude-work/usage/*.jsonl"), [], "already logged by the other account")

    def test_bad_offset_file_does_not_block(self):
        os.makedirs(f"{self.dir}/.offsets")
        open(f"{self.dir}/.offsets/main", "w").write("garbage")
        self.stop("Stop", f"{FIX}/main.jsonl")
        self.assertEqual(len(self.lines()), 2)
        self.assertEqual(sorted(os.listdir(f"{self.dir}/.offsets")), [".lock", "main"], "no temp files left")

    def test_survives_bad_input(self):
        self.stop("Stop", f"{self.t}/missing.jsonl")
        self.assertEqual(self.lines(), [])
        m = f"{self.t}/m.jsonl"
        open(m, "w").write("not json\n\n" + open(f"{FIX}/main.jsonl").read())
        self.stop("Stop", m)
        self.assertEqual(len(self.lines()), 2, "valid lines still logged")
        self.stop("Stop", f"{FIX}/main.jsonl", dict(self.env, CLAUDE_USAGE_DIR="/dev/null/x"))
        self.quiet(["hook"], "garbage")

    def test_day_file_from_now(self):
        self.stop("Stop", f"{FIX}/main.jsonl", dict(self.env, CLAUDE_USAGE_NOW="1797811200"))
        self.assertTrue(os.path.isfile(f"{self.dir}/2026-12-21.jsonl"))


class PctTests(Base):
    def render(self, path):
        self.quiet(["pct"], open(path).read())

    def sample_with(self, fn):
        d = json.load(open(SAMPLE))
        fn(d)
        p = f"{self.t}/s.json"
        json.dump(d, open(p, "w"))
        return p

    def test_first_render(self):
        self.render(SAMPLE)
        self.assertEqual(self.lines(), [{"v": 1, "kind": "pct", "ts": "2026-12-20T18:06:40Z", "machine": "testmac",
                                         "session": "abc123...", "h5": 23.5, "h5_resets": 1738425600,
                                         "d7": 41.2, "d7_resets": 1738857600}])

    def test_skips_unchanged(self):
        self.render(SAMPLE)
        self.render(SAMPLE)
        self.assertEqual(len(self.lines()), 1)

    def test_writes_on_reset_change(self):
        self.render(SAMPLE)
        self.render(self.sample_with(lambda d: d["rate_limits"]["five_hour"].update(resets_at=1738443600)))
        self.assertEqual(len(self.lines()), 2)

    def test_heartbeat_after_10_min(self):
        self.render(SAMPLE)
        self.quiet(["pct"], open(SAMPLE).read(), dict(self.env, CLAUDE_USAGE_NOW=str(NOW + 300)))
        self.assertEqual(len(self.lines()), 1, "unchanged within 10 min")
        self.quiet(["pct"], open(SAMPLE).read(), dict(self.env, CLAUDE_USAGE_NOW=str(NOW + 600)))
        self.assertEqual(len(self.lines()), 2, "heartbeat after 10 min")

    def account(self, text, path=".claude.json"):
        with open(os.path.join(self.t, path), "w") as f:
            f.write(text)

    def test_names_the_tier(self):
        self.account(json.dumps({"oauthAccount": {"organizationRateLimitTier": "org", "userRateLimitTier": "user",
                                                  "seatTier": "seat", "emailAddress": "a@example.com"}}))
        self.render(SAMPLE)
        self.assertEqual(self.lines()[0]["limit_tier"], "org/user/seat")
        self.assertNotIn("example", json.dumps(self.lines()))

    def test_names_each_part_of_the_tier_once(self):
        self.account(json.dumps({"oauthAccount": {"organizationRateLimitTier": "a", "userRateLimitTier": "a",
                                                  "seatTier": None}}))
        self.render(SAMPLE)
        self.assertEqual(self.lines()[0]["limit_tier"], "a")

    def test_tier_of_the_default_account(self):
        env = dict(self.env, HOME=self.t)
        del env["CLAUDE_CONFIG_DIR"]
        self.account('{"oauthAccount":{"organizationRateLimitTier":"home"}}')
        self.quiet(["pct"], open(SAMPLE).read(), env)
        self.assertEqual(self.lines()[0]["limit_tier"], "home")

    def test_logs_without_a_readable_tier(self):
        for text in ("{", "[]", "{}", '{"oauthAccount":null}', '{"oauthAccount":{"seatTier":5}}', "[" * 200000):
            shutil.rmtree(self.dir, ignore_errors=True)
            self.account(text)
            self.render(SAMPLE)
            self.assertEqual([l["h5"] for l in self.lines()], [23.5], text[:50])
            self.assertNotIn("limit_tier", self.lines()[0], text[:50])

    def test_absent_rate_limits(self):
        self.render(self.sample_with(lambda d: d.pop("rate_limits")))
        self.assertEqual(self.lines(), [])


class SessionStartTests(Base):
    def start(self, env=None):
        self.quiet(["hook"], json.dumps({"hook_event_name": "SessionStart", "session_id": "s1",
                                         "transcript_path": "/my dir/s1.jsonl"}), env)

    def test_exports_id(self):
        envfile = f"{self.t}/env"
        open(envfile, "w").write("export OTHER=1\n")
        self.start(dict(self.env, CLAUDE_ENV_FILE=envfile))
        self.assertEqual(open(envfile).read(), "export OTHER=1\nexport CLAUDE_USAGE_SESSION=s1\nexport CLAUDE_USAGE_TRANSCRIPT='/my dir/s1.jsonl'\n")

    def test_without_env_file(self):
        self.start()

    def test_gzips_days_older_than_8(self):
        os.makedirs(self.dir)
        for d in ["2026-12-11", "2026-12-12", "2026-12-19", "2026-12-20"]:
            open(f"{self.dir}/{d}.jsonl", "w").write("{}\n")
        self.start()
        self.assertEqual(sorted(os.listdir(self.dir)),
                         ["2026-12-11.jsonl.gz", "2026-12-12.jsonl", "2026-12-19.jsonl", "2026-12-20.jsonl"])
        self.assertEqual(gzip.open(f"{self.dir}/2026-12-11.jsonl.gz", "rt").read(), "{}\n")

    def test_leaves_existing_gz(self):
        os.makedirs(self.dir)
        p = f"{self.dir}/2026-12-01.jsonl.gz"
        with gzip.open(p, "wt") as f:
            f.write("{}\n")
        before = zlib.crc32(open(p, "rb").read())
        self.start()
        self.assertEqual(zlib.crc32(open(p, "rb").read()), before)


class ReportBase(Base):
    def write(self, obj):
        os.makedirs(self.dir, exist_ok=True)
        with open(f"{self.dir}/2026-12-20.jsonl", "a") as f:
            f.write(json.dumps(obj) + "\n")

    def pct(self, off, h5, h5r, d7, d7r, tier=None):
        self.write(dict({"v": 1, "kind": "pct", "ts": iso(NOW + off), "machine": "testmac",
                         "h5": h5, "h5_resets": h5r, "d7": d7, "d7_resets": d7r},
                        **({"limit_tier": tier} if tier else {})))

    def turn(self, off, session, model, tin, tout, t0_off=None):
        self.write({"v": 1, "kind": "turn", "ts": iso(NOW + off), "machine": "testmac", "session": session,
                    "model": model, "in": tin, "out": tout, "t0": iso(NOW + (off if t0_off is None else t0_off))})

    def history(self, tiers=(None,) * 7):
        """Six whole hours calibrating k to 0.001 % per unit; h5 at 16 at 18:00Z, reset in 3h."""
        start = 1797789600 - 6 * H
        for h in range(7):
            self.pct(start + h * H - NOW, 10 + h, NOW + 3 * H, 20, NOW + 5 * D, tiers[h])
        for h in range(6):
            self.turn(start + h * H + 1800 - NOW, "other", "claude-opus-5-5", 1000, 0)

    def report(self):
        p = self.run_cli(["--json", "--session", "s1"])
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)


class ReportTests(ReportBase):
    def text(self):
        p = self.run_cli(["--session", "s1"], env=dict(self.env, TZ="UTC"))
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        return p.stdout.splitlines()

    def test_points_left(self):
        self.pct(0, 91, NOW + 4 * H, 59, NOW + 5 * D)
        w = self.report()["windows"]
        self.assertEqual([w["h5"]["points_left"], w["d7"]["points_left"]], [9, 41])

    def test_gives_no_verdict(self):
        self.pct(0, 99, NOW + 4 * H, 99, NOW + 5 * D)
        r = self.report()
        self.assertEqual({"verdict", "until", "limited_by", "use_5h"} & set(r), set())
        self.assertEqual({"verdict", "until", "cap"} & set(r["windows"]["h5"]), set())
        self.assertNotIn("verdict", self.kind("advice")[-1])

    def test_burst_shows_in_the_short_pace(self):
        self.pct(-H, 40, NOW + 3 * H, 20, NOW + 5 * D)
        self.pct(-600, 41, NOW + 3 * H, 20, NOW + 5 * D)
        self.pct(0, 50, NOW + 3 * H, 20, NOW + 5 * D)
        h5 = self.report()["windows"]["h5"]
        self.assertEqual([h5["burn_10m"], h5["burn_60m"]], [54, 10])

    def test_no_pace_from_less_than_10_minutes(self):
        self.pct(-300, 1, NOW + 4 * H, 20, NOW + 5 * D)
        self.pct(0, 9, NOW + 4 * H, 20, NOW + 5 * D)
        h5 = self.report()["windows"]["h5"]
        self.assertEqual(["burn_10m" in h5, "burn_60m" in h5], [False, False])
        self.assertEqual(self.text()[0], "5h 9% used, 91% left (size not measured yet, 0 of 5), resets in 4h00m (22:06)")

    def test_no_reading_since_the_reset(self):
        self.pct(-600, 50, NOW - 60, 20, NOW + 5 * D)
        self.assertEqual(self.report()["windows"]["h5"], {"last_reset": NOW - 60})
        self.assertEqual(self.text()[0], "5h no reading since the reset at 18:05")

    def test_no_data(self):
        self.assertEqual(self.report()["windows"], {"h5": {}, "d7": {}})
        self.assertEqual(self.text(), ["5h no limit data", "7d no limit data"])

    def test_one_window_missing(self):
        self.write({"v": 1, "kind": "pct", "ts": iso(NOW), "machine": "testmac", "d7": 20, "d7_resets": NOW + 5 * D})
        w = self.report()["windows"]
        self.assertEqual([w["h5"], w["d7"]["pct"]], [{}, 20])

    def test_text(self):
        self.split()
        self.assertEqual(self.text(), [
            "5h 22% used, 78% left (~0.08M units), resets in 3h00m (21:06) | 6%/h (10m), 6%/h (60m) ~ 2 this session + 3 others here + 1 elsewhere",
            "7d 20% used, 80% left (size not measured yet, 0 of 5), resets in 5d0h (Fri 18:06), 0.7%/h uses it up | 0.4%/h (since reset) -> 70%"])

    def test_advice_keeps_the_numbers(self):
        self.split()
        w = self.report()["windows"]
        a = self.kind("advice")[-1]
        self.assertEqual([a[k] for k in ("session", "h5", "d7", "burn_h5", "burn_h5_10m", "machine_h5", "elsewhere_h5")],
                         ["s1", 22, 20, 6, 6, 3, 1])
        self.assertEqual([a["burn_d7"], a["machine_d7"], a["elsewhere_d7"], a["projected_d7_since_reset"]],
                         [w["d7"][k] for k in ("burn_since_reset", "machine_per_h", "elsewhere_per_h",
                                               "projected_since_reset")])

    def busy_day(self):
        """20 points in the first 48 h, 12 in the last 24."""
        self.pct(-D, 5, NOW - 20 * H, 20, NOW + 4 * D)
        self.pct(-H, 5, NOW + 4 * H, 28, NOW + 4 * D)
        self.pct(0, 7, NOW + 4 * H, 32, NOW + 4 * D)

    def test_7d_projects_both_paces(self):
        self.busy_day()
        d7 = self.report()["windows"]["d7"]
        self.assertEqual([d7["burn_24h"], d7["projected_24h"]], [0.5, 80])
        self.assertEqual([d7["burn_since_reset"], d7["projected_since_reset"]], [0.44, 74.67])

    def test_7d_text_shows_both_paces(self):
        self.busy_day()
        self.assertEqual(self.text()[1],
                         "7d 32% used, 68% left (size not measured yet, 0 of 5), resets in 4d0h (Thu 18:06), 0.7%/h uses it up | 0.5%/h (24h) -> 80%, 0.4%/h (since reset) -> 75%")

    def test_pace_that_uses_up_the_week(self):
        self.pct(0, 8, NOW + 4 * H, 38, NOW + 62 * H)
        w = self.report()["windows"]
        self.assertEqual([w["d7"]["burn_to_use_up"], "burn_to_use_up" in w["h5"]], [1, False])
        self.assertIn("62% left (size not measured yet, 0 of 5), resets in 2d14h (Wed 08:06), 1%/h uses it up |", self.text()[1])

    def test_no_pace_for_a_used_up_week(self):
        self.pct(0, 8, NOW + 4 * H, 100, NOW + 62 * H)
        self.assertNotIn("burn_to_use_up", self.report()["windows"]["d7"])
        self.assertIn("100% used, 0% left (size not measured yet, 0 of 5), resets in", self.text()[1])

    def test_no_pace_in_the_last_hour(self):
        self.pct(0, 8, NOW + 4 * H, 38, NOW + H / 2)
        self.assertNotIn("burn_to_use_up", self.report()["windows"]["d7"])

    def test_7d_without_older_readings(self):
        self.pct(0, 7, NOW + 4 * H, 24, NOW + 5 * D)
        d7 = self.report()["windows"]["d7"]
        self.assertEqual(["burn_24h" in d7, d7["burn_since_reset"], d7["projected_since_reset"]], [False, 0.5, 84])

    def test_7d_projects_nothing_on_the_first_day(self):
        self.pct(0, 7, NOW + 4 * H, 6, NOW + 7 * D - 2 * H)
        d7 = self.report()["windows"]["d7"]
        self.assertEqual([d7["burn_since_reset"], "projected_since_reset" in d7], [3, False])
        self.assertNotIn("->", self.text()[1])

    def agent(self, name, model, tokens, off=-2 * H):
        self.write({"v": 1, "kind": "turn", "ts": iso(NOW + off), "t0": iso(NOW + off), "machine": "testmac",
                    "session": "other", "agent": name, "agent_type": "general-purpose", "model": model, "in": tokens})

    def test_cost_of_a_subagent(self):
        self.pct(0, 22, NOW + 4 * H, 20, NOW + 5 * D)
        for i in range(10):
            self.agent(f"a{i}", "claude-opus-5-5", (i + 1) * 100000)
        self.agent("a0", "claude-opus-5-5", 100000)  # continued: still one agent
        self.assertEqual(self.report()["subagents"], {"opus": {"n": 10, "median": 3.5, "p90": 6.3}})
        self.assertEqual(self.text()[-1], "subagent, 5h: opus ~3.5pt, p90 6.3pt (n=10)")

    def test_cost_of_a_subagent_by_model(self):
        self.pct(0, 22, NOW + 4 * H, 20, NOW + 5 * D)
        for i in range(5):
            self.agent(f"o{i}", "claude-opus-5-5", 100000)
            self.agent(f"h{i}", "claude-haiku-5-5", 100000)
        r = self.report()["subagents"]
        self.assertEqual([r["opus"]["median"], r["haiku"]["median"]], [0.7, 0.02])

    def cost(self, model, **tokens):
        """Of a subagent, relative to one of 1M Opus input tokens."""
        shutil.rmtree(self.dir, ignore_errors=True)
        self.pct(0, 22, NOW + 4 * H, 20, NOW + 5 * D)
        for i in range(5):
            self.write(dict({"v": 1, "kind": "turn", "ts": iso(NOW - 2 * H), "session": "other", "agent": f"a{i}",
                             "model": model}, **tokens))
        (cost,) = self.report()["subagents"].values()
        return round(cost["median"] / 7, 2)

    def test_weighs_input_by_model(self):
        for model, weight in {"claude-fable-5": 2.5, "claude-fable-5-2": 2, "claude-mythos-5-2": 2, "claude-opus-4-8": 1.25,
                              "claude-opus-5": 1.25, "claude-opus-5-20260101": 1.25, "claude-opus-5-6": 1,
                              "claude-opus-6": 1, "claude-sonnet-4-6": 0.75, "claude-sonnet-5": 0.5,
                              "claude-sonnet-5-6": 0.5, "claude-haiku-4-5-20251001": 0.25}.items():
            self.assertEqual(self.cost(model, **{"in": 1000000}), weight, model)

    def test_weighs_cache_reads_by_model(self):
        for model, weight in {"claude-fable-5-1": 0.63, "claude-fable-5-2": 0.5, "claude-opus-5": 1.25,
                              "claude-opus-5-5": 0.5, "claude-opus-5-6": 0.5, "claude-sonnet-5": 0.5,
                              "claude-sonnet-5-6": 0.25}.items():
            self.assertAlmostEqual(self.cost(model, cache_read=10000000), weight, delta=0.01, msg=model)

    def test_haiku_costs_more_for_long_prompts(self):
        self.assertAlmostEqual(self.cost("claude-haiku-5-5", **{"in": 10000000, "api_calls": 100}), 0.25, delta=0.01)
        self.assertAlmostEqual(self.cost("claude-haiku-5-5", **{"in": 10000000, "api_calls": 99}), 1.25, delta=0.01)

    def test_text_leaves_out_cheap_subagents(self):
        self.pct(0, 22, NOW + 4 * H, 20, NOW + 5 * D)
        for i in range(5):
            self.agent(f"o{i}", "claude-opus-5-5", 100000)
            self.agent(f"h{i}", "claude-haiku-5-5", 100000)
        self.assertEqual(self.text()[-1], "subagent, 5h: opus ~0.7pt, p90 0.7pt (n=5)")

    def test_cost_needs_five_subagents(self):
        self.pct(0, 22, NOW + 4 * H, 20, NOW + 5 * D)
        for i in range(4):
            self.agent(f"a{i}", "claude-opus-5-5", 100000)
        self.assertNotIn("subagents", self.report())

    def test_advice_keeps_the_cost(self):
        self.pct(0, 22, NOW + 4 * H, 20, NOW + 5 * D)
        for i in range(5):
            self.agent(f"a{i}", "claude-opus-5-5", 100000)
        self.report()
        self.assertEqual(self.kind("advice")[-1]["subagents"], {"opus": {"n": 5, "median": 0.7, "p90": 0.7}})

    def test_reset_in_span(self):
        self.pct(-3000, 80, NOW - 600, 20, NOW + 5 * D)
        self.pct(-1200, 3, NOW + 4 * H, 20, NOW + 5 * D)
        self.pct(0, 5, NOW + 4 * H, 20, NOW + 5 * D)
        h5 = self.report()["windows"]["h5"]
        self.assertEqual([h5["burn_10m"], h5["burn_60m"]], [6, 6])

    def test_default_k_without_history(self):
        self.pct(0, 22, NOW + 4 * H, 20, NOW + 5 * D)
        self.turn(-300, "s1", "claude-opus-5-5", 1000000, 0)
        w = self.report()["windows"]
        self.assertEqual([w["h5"]["self_per_h"], w["d7"]["self_per_h"]], [7, 0.02], "7d since its reset, 48 h ago")

    def test_self_share(self):
        r5, start = NOW + 3 * H, 1797789600 - 6 * H  # 12:00Z
        for h in range(7):
            self.pct(start + h * H - NOW, 10 + h, r5, 20, NOW + 5 * D)
        for h in range(6):
            self.turn(start + h * H + 1800 - NOW, "other", "claude-opus-5-5", 1000, 0)
        self.pct(-60, 20, r5, 20, NOW + 5 * D)
        self.turn(-300, "s1", "claude-opus-5-5", 2000, 0)
        r = self.report()
        h5 = r["windows"]["h5"]
        self.assertEqual([r["k"], h5["burn_60m"], h5["self_per_h"], h5["machine_per_h"], h5["elsewhere_per_h"]],
                         [0.001, 4.5, 2, 1, 1.5])

    def split(self):
        """5h rises 6% in the last hour: 2 from this session, 3 from others on this machine."""
        self.history()
        self.pct(-H, 16, NOW + 3 * H, 20, NOW + 5 * D)
        self.pct(0, 22, NOW + 3 * H, 20, NOW + 5 * D)
        self.turn(-300, "s1", "claude-opus-5-5", 2000, 0)
        self.turn(-300, "s2", "claude-opus-5-5", 2000, 0)  # history() has another 1000 in this hour

    def test_splits_burn_by_origin(self):
        self.split()
        h5 = self.report()["windows"]["h5"]
        self.assertEqual([h5[k] for k in ["burn_60m", "self_per_h", "machine_per_h", "elsewhere_per_h"]], [6, 2, 3, 1])

    def test_elsewhere_is_never_negative(self):
        self.split()
        self.turn(-300, "s2", "claude-opus-5-5", 9000, 0)
        self.assertEqual(self.report()["windows"]["h5"]["elsewhere_per_h"], 0)

    def test_burn_spans_unobserved_gap(self):
        self.pct(-3 * H, 10, NOW + 2 * H, 20, NOW + 5 * D)
        self.pct(0, 70, NOW + 2 * H, 20, NOW + 5 * D)
        self.assertEqual(self.report()["windows"]["h5"]["burn_60m"], 20)

    def test_burn_ignores_stale_low_render(self):
        self.pct(-2400, 58, NOW + 4 * H, 20, NOW + 5 * D)
        self.pct(-1200, 60, NOW + 4 * H, 20, NOW + 5 * D)
        self.pct(-600, 20, NOW + 4 * H, 20, NOW + 5 * D)
        self.pct(0, 62, NOW + 4 * H, 20, NOW + 5 * D)
        h5 = self.report()["windows"]["h5"]
        self.assertEqual([h5["pct"], h5["burn_10m"]], [62, 12])

    def test_stale_low_latest_render(self):
        self.pct(-1200, 60, NOW + 4 * H, 20, NOW + 5 * D)
        self.pct(0, 20, NOW + 4 * H, 20, NOW + 5 * D)
        self.assertEqual(self.report()["windows"]["h5"]["pct"], 60)

    def early_reset(self):
        """The 7d % falls to 0 and a new 5h window starts, but the 7d reset time stays."""
        self.pct(-3 * H, 47, NOW + H, 98, NOW + 4 * D)
        self.pct(-2 * H, 1, NOW + 3 * H, 0, NOW + 4 * D)

    def test_early_7d_reset(self):
        self.early_reset()
        self.pct(0, 28, NOW + 3 * H, 6, NOW + 4 * D)
        d7 = self.report()["windows"]["d7"]
        self.assertEqual([d7["pct"], d7["burn_since_reset"]], [6, 3])

    def test_stale_render_after_early_7d_reset(self):
        self.early_reset()
        self.pct(-H, 28, NOW + 3 * H, 6, NOW + 4 * D)
        self.pct(-600, 47, NOW + H, 98, NOW + 4 * D)
        self.pct(0, 28, NOW + 3 * H, 6, NOW + 4 * D)
        self.assertEqual(self.report()["windows"]["d7"]["pct"], 6)

    def test_low_7d_render_from_the_same_5h_window_is_stale(self):
        self.pct(-H, 47, NOW + 3 * H, 60, NOW + 4 * D)
        self.pct(0, 10, NOW + 3 * H, 40, NOW + 4 * D)
        self.assertEqual(self.report()["windows"]["d7"]["pct"], 60)

    def test_small_7d_drop_is_no_reset(self):
        self.pct(-H, 47, NOW - 1800, 60, NOW + 4 * D)
        self.pct(0, 1, NOW + 4 * H, 58, NOW + 4 * D)
        self.assertEqual(self.report()["windows"]["d7"]["pct"], 60)

    def test_self_spreads_long_turn(self):
        self.history()
        self.turn(0, "s1", "claude-opus-5-5", 3000, 0, t0_off=-2 * H)
        r = self.report()
        self.assertEqual(r["windows"]["h5"]["self_per_h"], round(1500 * r["k"], 2), "half the turn in the last hour")

    def test_self_includes_unlogged_tail(self):
        self.history()
        tr = f"{self.t}/s1.jsonl"
        msg = {"type": "assistant", "sessionId": "s1", "timestamp": iso(NOW - 300) + "",
               "message": {"id": "X", "model": "claude-opus-5-5", "content": [], "usage": {"input_tokens": 1000}}}
        open(tr, "w").write(json.dumps(msg) + "\n")
        self.env["CLAUDE_USAGE_TRANSCRIPT"] = tr
        self.assertEqual(self.report()["windows"]["h5"]["self_per_h"], 1)
        self.assertEqual(self.kind("turn") and [t for t in self.kind("turn") if t["session"] == "s1"], [],
                         "tail is read, not logged")

    def test_text_shows_no_weekday_within_a_day(self):
        self.pct(0, 22, NOW + 8 * H, 20, NOW + 5 * D)
        p = self.run_cli(["--session", "s1"], env=dict(self.env, TZ="UTC"))
        self.assertIn("5h 22% used, 78% left (size not measured yet, 0 of 5), resets in 8h00m (02:06)", p.stdout)



class TierTests(ReportBase):
    def h5(self):
        h5 = self.report()["windows"]["h5"]
        return h5["k"], h5["k_spans"], h5.get("k_guessed", False)

    def test_measures_the_present_tier(self):
        self.history(["big"] * 7)
        self.assertEqual(self.h5(), (0.001, 6, False))
        self.assertEqual(self.report()["limit_tier"], "big")

    def test_logs_without_tiers_measure_as_before(self):
        self.history()
        self.assertEqual(self.h5(), (0.001, 6, False))
        self.assertNotIn("limit_tier", self.report())

    def test_begins_anew_in_another_tier(self):
        self.history(["big"] * 4 + ["small"] * 3)
        self.assertEqual(self.h5(), (0.001, 2, True))
        self.assertEqual(self.report()["limit_tier"], "small")

    def test_hours_before_the_first_name_do_not_count(self):
        self.history([None] * 4 + ["big"] * 3)
        self.assertEqual(self.h5(), (0.001, 2, True))

    def test_a_reading_without_a_name_is_of_the_last_one(self):
        self.history(["big", None, "big", "big", None, "big", None])
        self.assertEqual(self.h5(), (0.001, 6, False))

    def test_hours_of_an_earlier_stay_in_the_tier_count(self):
        self.history(["big"] * 7)
        self.pct(-180, 16, NOW + 3 * H, 20, NOW + 5 * D, "small")
        self.pct(-60, 16, NOW + 3 * H, 20, NOW + 5 * D, "big")
        self.assertEqual(self.h5(), (0.001, 6, False))

    def test_an_hour_with_another_tier_in_between_does_not_count(self):
        self.history(["big"] * 7)
        self.write({"v": 1, "kind": "pct", "ts": iso(1797789600 - 9000), "h5": 13.5, "h5_resets": NOW + 3 * H,
                    "d7": 20, "d7_resets": NOW + 5 * D, "limit_tier": "small"})
        self.assertEqual(self.h5(), (0.001, 5, False))

    def test_lower_percentage_in_a_larger_tier_is_not_stale(self):
        self.pct(-2 * H, 80, NOW + 3 * H, 60, NOW + 5 * D, "small")
        self.pct(-H, 20, NOW + 3 * H, 12, NOW + 5 * D, "big")
        self.pct(0, 22, NOW + 3 * H, 13, NOW + 5 * D, "big")
        w = self.report()["windows"]
        self.assertEqual([w["h5"]["pct"], w["h5"]["burn_60m"], w["d7"]["pct"]], [22, 2, 13])

    def test_text_says_when_the_rate_is_a_guess(self):
        self.history(["big"] * 4 + ["small"] * 3)
        lines = self.run_cli([]).stdout.splitlines()
        self.assertIn("84% left (size not measured yet, 2 of 5), resets", lines[0])
        self.assertIn("shares and costs are guesses until the 5h size is measured", lines)

    def test_guesses_from_the_history_until_the_tier_is_measured(self):
        for tiers in (["big"] * 6 + ["small"], [None] * 6 + ["big"]):
            shutil.rmtree(self.dir, ignore_errors=True)
            self.history(tiers)
            self.assertEqual(self.h5(), (0.001, 0, True))
            self.assertFalse({"units_per_point", "units_left"} & set(self.report()["windows"]["h5"]))

    def test_guesses_from_days_the_report_leaves_out(self):
        self.history(["big"] * 7)
        old = self.lines()
        shutil.rmtree(self.dir)
        self.pct(0, 22, NOW + 4 * H, 20, NOW + 5 * D, "small")
        for r in old:
            r["ts"] = r["ts"].replace("2026-12-20", "2026-11-20")
            if "t0" in r:
                r["t0"] = r["t0"].replace("2026-12-20", "2026-11-20")
        with gzip.open(f"{self.dir}/2026-11-20.jsonl.gz", "wt") as f:
            f.write("".join(json.dumps(r) + "\n" for r in old))
        self.assertEqual(self.h5(), (0.001, 0, True))

    def test_no_lower_bound_from_a_guess(self):
        for last, bound in (("big", ">="), ("small", "~")):
            shutil.rmtree(self.dir, ignore_errors=True)
            self.history(["big"] * 6 + [last])
            for i in range(5):
                self.write({"v": 1, "kind": "turn", "ts": iso(NOW - 60), "session": "other", "agent": f"a{i}",
                            "model": "claude-opus-5-6", "in": 2000})
            self.assertEqual(self.run_cli([]).stdout.splitlines()[-1], f"subagent, 5h: opus {bound}2pt, p90 2pt (n=5)")

    def test_text_trusts_shares_and_costs_without_a_7d_size(self):
        self.history(["big"] * 7)
        text = self.run_cli([]).stdout
        self.assertIn("80% left (size not measured yet, 0 of 5), resets", text)
        self.assertNotIn("guesses", text)

    def test_old_percentage_under_the_new_name_is_stale(self):
        """The name is read when a line is written, the percentage can be from an idle session's last answer."""
        r5, r7 = NOW + 3 * H, NOW + 5 * D
        self.pct(-3 * H, 78, r5, 59, r7, "small")
        self.pct(-2 * H, 80, r5, 60, r7, "small")
        self.pct(-7000, 80, r5, 60, r7, "big")  # first line with the name
        self.pct(-H, 20, r5, 12, r7, "big")
        self.pct(-600, 78, r5, 59, r7, "big")
        self.pct(0, 21, r5, 12, r7, "big")
        w = self.report()["windows"]
        self.assertEqual([w["h5"]["pct"], w["h5"]["burn_60m"], w["d7"]["pct"]], [21, 1, 12])

    def test_first_name_counts_at_an_unchanged_percentage(self):
        r5, r7, start = NOW + 3 * H, NOW + 5 * D, 1797789600 - 6 * H - NOW
        self.history(["big"] * 7)
        self.pct(start - 60, 10, r5, 20, r7)
        path = f"{self.dir}/2026-12-20.jsonl"
        lines = open(path).read().splitlines(True)
        open(path, "w").write(lines[-1] + "".join(lines[:-1]))
        self.assertEqual(self.h5(), (0.001, 6, False))

    def test_7d_span_ends_at_an_early_reset(self):
        """Used early, a reset keeps its time: the rise after it is not the rest of the one before."""
        start = -10 * H - NOW % H
        for h, d7 in enumerate([50, 54, 0, 5, 10, 15, 20, 25]):
            self.pct(start + h * H, 1, NOW + (h > 1) * H, d7, NOW + 5 * D)
            self.turn(start + h * H + 1800, "other", "claude-opus-5-5", 5000, 0)
        self.assertEqual(self.report()["windows"]["d7"]["units_per_point"], 1000)

    def test_damaged_lines_do_not_stop_the_report(self):
        self.history()
        self.pct(-60, 16, NOW + 3 * H, 20, NOW + 5 * D, ["a"])
        self.write({"v": 1, "kind": "turn", "ts": iso(NOW - 60), "model": "claude-haiku-5-5", "in": 5, "api_calls": None})
        self.assertEqual(self.h5(), (0.001, 6, False))


class SizeTests(ReportBase):
    def test_units_per_point_and_left(self):
        self.history()
        h5 = self.report()["windows"]["h5"]
        self.assertEqual([h5["points_left"], h5["units_per_point"], h5["units_left"]], [84, 1000, 84000])

    def test_no_size_from_a_guessed_rate(self):
        self.history()
        self.assertFalse({"units_per_point", "units_left"} & set(self.report()["windows"]["d7"]))

    def test_text(self):
        for tokens, size in ((1000, "0.08M"), (100000, "8.4M"), (1000000, "84M")):
            shutil.rmtree(self.dir, ignore_errors=True)
            self.history()
            for h in range(6):
                self.turn(1797789600 - 6 * H + h * H + 1800 - NOW, "other", "claude-opus-5-5", tokens - 1000, 0)
            h5, d7 = self.run_cli([]).stdout.splitlines()[:2]
            self.assertIn(f"16% used, 84% left (~{size} units), resets in", h5)
            self.assertIn("20% used, 80% left (size not measured yet, 0 of 5), resets in", d7)

    def test_7d_size_does_not_depend_on_the_pace(self):
        for pace in (0.3, 0.5, 1.1):
            shutil.rmtree(self.dir, ignore_errors=True)
            hours = min(150, int(99 / pace))
            for h in range(hours + 1):
                off = (h - hours) * H - NOW % H
                self.pct(off, 1, NOW + 3 * H, round(h * pace), NOW + D // 2)
                if h < hours:
                    self.turn(off + 1800, "other", "claude-opus-5-5", int(pace * 2500000), 0)
            self.assertAlmostEqual(self.report()["windows"]["d7"]["units_per_point"], 2500000, delta=300000, msg=pace)


class CommandTests(Base):
    def test_runs_as_a_command(self):
        p = subprocess.run([SCRIPT, "--json"], capture_output=True, text=True, env=self.env)
        self.assertEqual((p.returncode, json.loads(p.stdout)["windows"]), (0, {"h5": {}, "d7": {}}))

    def test_ignores_python3_on_the_path(self):
        """A mise shim refuses to run in a project with an untrusted mise.toml."""
        shims = f"{self.t}/shims"
        os.makedirs(shims)
        with open(f"{shims}/python3", "w") as f:
            f.write("#!/bin/sh\nexit 1\n")
        os.chmod(f"{shims}/python3", 0o755)
        env = dict(self.env, PATH=shims + os.pathsep + os.environ["PATH"])
        p = subprocess.run([SCRIPT, "--json"], capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_usage_names_the_command(self):
        p = self.run_cli(["--nonsense"])
        self.assertEqual((p.returncode, p.stderr), (2, "usage: cclogged [--json] [--session ID]\n"))


class ProbeTests(ReportBase):
    """cclogged asks a nested `claude` for the percentages where no status line runs."""

    def setUp(self):
        super().setUp()
        self.bin = f"{self.t}/bin"
        os.makedirs(self.bin)
        self.env.update(PATH=self.bin + os.pathsep + os.environ["PATH"], CLAUDE_USAGE_PROBE="1")
        self.fake(json.dumps({"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {
            "five_hour": {"utilization": 0.29, "resetsAt": NOW + 4 * H},
            "seven_day": {"utilization": 0.2, "resetsAt": NOW + 5 * D}}}}))

    def fake(self, out, code=0):
        with open(f"{self.t}/out", "w") as f:
            f.write('{"type":"system"}\nnot json\n' + out + "\n")
        with open(f"{self.bin}/claude", "w") as f:
            f.write(f"#!/bin/sh\necho call >> '{self.t}/calls'\ncat '{self.t}/out'\nexit {code}\n")
        os.chmod(f"{self.bin}/claude", 0o755)

    def calls(self):
        p = f"{self.t}/calls"
        return len(open(p).readlines()) if os.path.exists(p) else 0

    def test_logs_percentages(self):
        r = self.report()
        self.assertEqual([r["windows"]["h5"]["pct"], r["windows"]["d7"]["pct"]], [29, 20])
        self.assertEqual(self.kind("pct"), [{"v": 1, "kind": "pct", "ts": iso(NOW), "machine": "testmac",
                                             "session": "s1", "h5": 29, "h5_resets": NOW + 4 * H,
                                             "d7": 20, "d7_resets": NOW + 5 * D}])

    def test_reuses_a_recent_reading(self):
        self.pct(-599, 20, NOW + 4 * H, 20, NOW + 5 * D)
        self.report()
        self.assertEqual(self.calls(), 0)

    def test_replaces_an_old_reading(self):
        self.pct(-600, 20, NOW + 4 * H, 20, NOW + 5 * D)
        self.assertEqual([self.report()["windows"]["h5"]["burn_60m"], self.calls()], [54, 1])

    def test_off_by_default(self):
        self.env.pop("CLAUDE_USAGE_PROBE")
        self.assertEqual([self.report()["windows"]["h5"], self.calls()], [{}, 0])

    def test_failures_leave_no_data(self):
        self.fake("", 1)
        self.assertEqual(self.report()["windows"]["h5"], {})
        self.fake('{"type":"rate_limit_event","rate_limit_info":{"status":"allowed"}}')
        self.assertEqual(self.report()["windows"]["h5"], {})
        self.env["PATH"] = os.path.dirname("/bin/sh")
        self.assertEqual(self.report()["windows"]["h5"], {}, "no claude on PATH")


class Collector(BaseHTTPRequestHandler):
    """Stands in for server/records.php; the test sets how it answers."""

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        s = self.server
        s.requests.append((self.path, dict(self.headers), body.decode().split("\n")))
        time.sleep(s.delay)
        try:
            self.send_response(s.failures.pop(0) if s.failures else s.code)
            if s.location:
                self.send_header("Location", s.location)
            self.send_header("Content-Length", str(len(s.answer)))
            self.end_headers()
            self.wfile.write(s.answer)
        except OSError:
            pass  # the client gave up

    def do_GET(self):
        self.server.requests.append((self.path, dict(self.headers), []))
        self.send_error(404)

    def log_message(self, *args):
        pass


class ServerBase(ReportBase):
    def setUp(self):
        super().setUp()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
        self.server.requests, self.server.delay, self.server.code, self.server.failures = [], 0, 200, []
        self.server.location, self.server.answer = None, b'{"added":1,"known":0,"rejected":[]}'
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = "http://127.0.0.1:%d" % self.server.server_port
        os.makedirs(self.dir)
        self.configure(self.url)
        self.env["CLAUDE_USAGE_QUICK_RETRIES"] = "0 0 0"
        self.env["CLAUDE_USAGE_RETRIES"] = ""

    def configure(self, url):
        with open(f"{self.dir}/server.json", "w") as f:
            json.dump({"url": url, "token": "secret"}, f)

    def hook(self, event="Stop", at=NOW, **payload):
        self.quiet(["hook"], json.dumps(dict({"hook_event_name": event, "session_id": "s1"}, **payload)),
                   dict(self.env, CLAUDE_USAGE_NOW=str(at)))

    def note(self, n, name="2026-12-20"):
        with open(f"{self.dir}/{name}.jsonl", "a") as f:
            f.write(json.dumps({"v": 1, "kind": "pct", "ts": iso(NOW), "h5": n}) + "\n")

    def sent(self):
        """The h5 of each uploaded line, per request. Leaves out the records of failed uploads."""
        return [[l.get("h5") for l in map(json.loads, lines) if l.get("kind") != "upload"]
                for _, _, lines in self.server.requests]


class UploadTests(ServerBase):
    def test_sends_a_finished_turn(self):
        self.hook(transcript_path=f"{FIX}/main.jsonl")
        path, headers, lines = self.server.requests[0]
        self.assertEqual([path, headers["Authorization"], headers["User-Agent"]],
                         ["/records.php", "Bearer secret", "cclogged"])
        logged = self.kind("turn")
        self.assertEqual({t["project"] for t in logged}, {"/p"}, "the local log keeps it")
        for t in logged:
            t.pop("project", None), t.pop("branch", None)
        self.assertEqual([json.loads(l) for l in lines], logged)

    def test_cloud_sends_no_authorization(self):
        os.remove(f"{self.dir}/server.json")
        self.env["CCLOGGED_URL"] = self.url + "/"
        self.note(1)
        self.hook()
        path, headers, _ = self.server.requests[0]
        self.assertEqual([path, headers.get("Authorization")], ["/records.php", None])

    def test_sends_only_what_is_new(self):
        self.note(1)
        self.hook()
        self.hook()
        self.note(2)
        self.hook("SubagentStop")
        self.note(3)
        self.hook("SessionEnd")
        self.assertEqual(self.sent(), [[1], [2], [3]])

    def test_leaves_a_line_still_being_written(self):
        self.note(1)
        with open(f"{self.dir}/2026-12-20.jsonl", "a") as f:
            f.write('{"v":1')
        self.hook()
        with open(f"{self.dir}/2026-12-20.jsonl", "a") as f:
            f.write(',"h5":2}\n')
        self.hook()
        self.assertEqual(self.sent(), [[1], [2]])

    def test_day_change(self):
        self.note(1, "2026-12-19")
        self.hook()
        self.note(2, "2026-12-19")
        self.note(3)
        self.hook()
        self.assertEqual(self.sent(), [[1], [2, 3]])

    def test_continues_in_a_gzipped_day(self):
        self.note(1, "2026-12-01")
        self.hook()
        self.note(2, "2026-12-01")
        self.hook("SessionStart")
        self.assertTrue(os.path.exists(f"{self.dir}/2026-12-01.jsonl.gz"))
        self.hook()
        self.assertEqual(self.sent(), [[1], [2]])

    def test_one_batch_of_500_lines_per_hook(self):
        for n in range(501):
            self.note(n)
        self.hook()
        self.assertEqual([len(b) for b in self.sent()], [500])
        self.hook()
        self.assertEqual(self.sent()[1], [500])

    def test_batch_stays_under_1_mb(self):
        with open(f"{self.dir}/2026-12-20.jsonl", "w") as f:
            for n in range(400):
                f.write(json.dumps({"h5": n, "x": "x" * 4000}) + "\n")
        self.hook()
        self.hook()
        for _, _, lines in self.server.requests:
            self.assertLessEqual(len("\n".join(lines)), 1024 * 1024)
        self.assertEqual([n for batch in self.sent() for n in batch], list(range(400)))

    def test_skips_garbage(self):
        with open(f"{self.dir}/2026-12-20.jsonl", "w") as f:
            f.write("garbage\n[]\n")
        self.note(1)
        self.hook()
        self.assertEqual(self.sent(), [[1]])

    def test_rejected_lines_are_not_retried(self):
        self.server.answer = b'{"added":0,"known":0,"rejected":[1]}'
        self.note(1)
        self.hook()
        self.hook()
        self.assertEqual(self.sent(), [[1]])

    def test_failure_pauses_for_5_minutes_and_loses_nothing(self):
        self.server.code = 500
        self.note(1)
        self.hook()
        self.note(2)
        self.server.code = 200
        self.hook(at=NOW + 299)
        self.assertEqual(self.sent(), [[1]])
        self.hook(at=NOW + 300)
        self.assertEqual(self.sent(), [[1], [1, 2]])

    def test_brief_failure_is_retried_at_once(self):
        self.server.failures = [502, 502, 502]
        self.note(1)
        self.hook()
        self.assertEqual(self.sent(), [[1]] * 4)
        self.assertNotIn("server:", self.run_cli([]).stdout)

    def test_refused_token_is_not_retried_at_once(self):
        self.server.code = 401
        self.note(1)
        self.hook()
        self.assertEqual(self.sent(), [[1]])

    def test_brief_failure_pauses_for_30_seconds(self):
        self.server.failures = [502, 503, 502, 504]
        self.note(1)
        self.hook()
        self.hook(at=NOW + 29)
        self.assertEqual(self.sent(), [[1]] * 4)
        self.hook(at=NOW + 30)
        self.assertEqual(self.sent(), [[1]] * 5)

    def test_outage_costs_one_attempt_after_the_first_hook(self):
        self.server.code = 502
        self.note(1)
        self.hook()
        self.hook(at=NOW + 30)
        self.assertEqual(len(self.server.requests), 5)

    def test_slow_server_stays_within_the_hook_timeout(self):
        self.env["CLAUDE_USAGE_QUICK_RETRIES"] = "1 1 1"
        self.server.delay = 5
        self.note(1)
        start = time.monotonic()
        self.hook()
        self.assertLess(time.monotonic() - start, 8)
        self.assertEqual(len(self.server.requests), 2)
        self.hook()
        self.assertEqual(len(self.server.requests), 2, "paused")

    def test_session_start_sends_what_an_earlier_session_left(self):
        self.note(1)
        self.hook("SessionStart")
        self.assertEqual(self.sent(), [[1]])

    def test_an_answer_that_is_not_the_servers_is_a_failure(self):
        self.server.answer = b"<html>parked</html>"
        self.note(1)
        self.hook()
        self.server.answer = b'{"added":1,"known":0,"rejected":[]}'
        self.hook(at=NOW + 300)
        self.assertEqual(self.sent(), [[1], [1]])

    def test_token_does_not_follow_a_redirect(self):
        self.server.code, self.server.location = 302, "/elsewhere"
        self.note(1)
        self.hook()
        self.assertEqual([path for path, _, _ in self.server.requests], ["/records.php"])

    def test_token_is_not_sent_unencrypted(self):
        self.configure("http://cclogged.invalid")
        self.note(1)
        self.hook()
        self.assertIn("server: URL is not https", self.run_cli([]).stdout)

    def test_report_uploads_and_status_line_does_not(self):
        self.quiet(["pct"], open(SAMPLE).read())
        self.assertEqual(self.server.requests, [])
        p = self.run_cli([])
        self.assertEqual([json.loads(l)["kind"] for l in self.server.requests[0][2]], ["pct", "advice"])
        self.assertNotIn("server:", p.stdout)

    def test_report_names_the_failure(self):
        self.env["TZ"] = "UTC"
        self.note(1)
        self.hook()
        self.server.code = 401
        self.env["CLAUDE_USAGE_NOW"] = str(NOW + 60)
        p = self.run_cli([])
        self.assertEqual((p.returncode, p.stdout.splitlines()[-1]),
                         (0, "server: token refused, last reached 18:06"))
        self.assertEqual(json.loads(self.run_cli(["--json"]).stdout)["server"],
                         {"error": "token refused", "reached": NOW})

    def test_report_names_a_server_never_reached(self):
        self.server.code = 500
        self.assertEqual(self.run_cli([]).stdout.splitlines()[-1], "server: HTTP 500, never reached")

    def test_broken_configuration_is_named(self):
        with open(f"{self.dir}/server.json", "w") as f:
            f.write("{")
        self.note(1)
        self.hook()
        self.assertEqual(self.run_cli([]).stdout.splitlines()[-1], "server: server.json is not valid, never reached")

    def test_without_url_nothing_changes(self):
        os.remove(f"{self.dir}/server.json")
        self.hook(transcript_path=f"{FIX}/main.jsonl")
        self.assertNotIn("server", self.run_cli([]).stdout)
        self.assertEqual(sorted(os.listdir(self.dir)), [".offsets", "2026-12-20.jsonl"])


class FailureRecordTests(ServerBase):
    """Each failed attempt leaves a record, which the next successful upload takes along."""

    def test_says_what_answered(self):
        self.server.failures, self.server.answer = [502], b'{"added":1}\n' + b"x" * 200
        self.note(1)
        self.hook()
        record = self.kind("upload")[0]
        self.assertEqual({k: record.get(k) for k in ("v", "ts", "machine", "session", "error", "attempt", "via")},
                         {"v": 1, "ts": iso(NOW), "machine": "testmac", "session": "s1", "error": "HTTP 502",
                          "attempt": 1, "via": "hook"})
        self.assertTrue(record["server"].startswith("BaseHTTP"), record)
        self.assertEqual(record["detail"], '{"added":1} ' + "x" * 88)
        self.assertLess(record["ms"], 2000)

    def test_arrives_with_the_upload_that_succeeds(self):
        self.server.failures = [502, 503]
        self.note(1)
        self.hook()
        self.assertEqual([(l["error"], l["attempt"]) for l in map(json.loads, self.server.requests[-1][2])
                          if l["kind"] == "upload"], [("HTTP 502", 1), ("HTTP 503", 2)])

    def test_counts_until_a_success(self):
        self.server.code = 500
        self.note(1)
        self.hook()
        self.hook(at=NOW + 300)
        self.server.code = 200
        self.hook(at=NOW + 600)
        self.server.code = 500
        self.note(2)
        self.hook(at=NOW + 900)
        self.assertEqual([r["attempt"] for r in self.kind("upload")], [1, 2, 1])

    def test_success_leaves_none(self):
        self.note(1)
        self.hook()
        self.assertEqual(self.kind("upload"), [])

    def test_no_answer(self):
        self.configure("http://127.0.0.1:1")
        self.env["CLAUDE_USAGE_QUICK_RETRIES"] = ""
        self.note(1)
        self.hook()
        record = self.kind("upload")[0]
        self.assertEqual(record["error"], "no answer")
        self.assertIn("refused", record["detail"])
        self.assertNotIn("server", record)

    def test_background_and_report_say_so(self):
        self.env["CLAUDE_USAGE_QUICK_RETRIES"], self.env["CLAUDE_USAGE_RETRIES"] = "", "0"
        self.server.code = 502
        self.note(1)
        self.hook()
        end = time.monotonic() + 5
        while len(self.kind("upload")) < 2 and time.monotonic() < end:
            time.sleep(0.02)
        self.run_cli(["--session", "s2"], env=dict(self.env, CLAUDE_USAGE_NOW=str(NOW + 30)))
        self.assertEqual([(r["via"], r["session"]) for r in self.kind("upload")],
                         [("hook", "s1"), ("background", "s1"), ("report", "s2")])


class BackgroundRetryTests(ServerBase):
    """An idle session has no next hook to send what is left."""

    def wait_for(self, requests):
        end = time.monotonic() + 5
        while len(self.server.requests) < requests and time.monotonic() < end:
            time.sleep(0.02)
        time.sleep(0.4)  # one too many would show up
        self.assertEqual(len(self.server.requests), requests)

    def test_delivers_after_the_hook_has_ended(self):
        self.env["CLAUDE_USAGE_RETRIES"] = "0.5 0.1 0.1"
        self.server.failures = [502] * 5
        self.note(1)
        self.hook()
        self.assertEqual(len(self.server.requests), 4, "the hook doesn't wait")
        self.wait_for(6)
        self.assertNotIn("server:", self.run_cli([]).stdout)

    def test_sends_what_was_logged_meanwhile(self):
        self.env["CLAUDE_USAGE_RETRIES"] = "0.5"
        self.server.failures = [502] * 4
        self.note(1)
        self.hook()
        self.note(2)
        self.wait_for(5)
        self.assertEqual(self.sent()[-1], [1, 2])

    def test_gives_up(self):
        self.env["CLAUDE_USAGE_RETRIES"] = "0.1 0.1"
        self.server.code = 502
        self.note(1)
        self.hook()
        self.wait_for(6)

    def test_one_at_a_time(self):
        self.env["CLAUDE_USAGE_RETRIES"] = "1 0.1"
        self.server.code = 502
        self.note(1)
        self.hook()
        self.hook(at=NOW + 30)
        self.wait_for(7)

    def test_not_for_a_refused_token(self):
        self.env["CLAUDE_USAGE_RETRIES"] = "0.1"
        self.server.code = 401
        self.note(1)
        self.hook()
        self.wait_for(1)


class DuringTurnTests(ServerBase):
    """Tool hooks log a turn that is still running."""

    def setUp(self):
        super().setUp()
        self.main = f"{self.t}/s1.jsonl"
        shutil.copy(f"{FIX}/main.jsonl", self.main)

    def tool(self, event="PostToolUse", at=NOW):
        self.hook(event, at, transcript_path=self.main, tool_name="Bash")

    def logged_before(self, seconds):
        """The transcript was read to the start that long ago."""
        os.makedirs(f"{self.dir}/.offsets", exist_ok=True)
        with open(f"{self.dir}/.offsets/s1", "w") as f:
            f.write("0")
        os.utime(f"{self.dir}/.offsets/s1", (NOW - seconds, NOW - seconds))

    def test_first_tool_call_logs_and_sends(self):
        self.tool()
        self.assertEqual([t["out"] for t in self.kind("turn")], [100, 20], "C held back")
        self.assertEqual(len(self.server.requests[0][2]), 2)

    def test_logs_at_most_every_5_minutes(self):
        self.logged_before(299)
        self.tool()
        self.assertEqual((self.kind("turn"), self.server.requests), ([], []))
        self.logged_before(300)
        self.tool()
        self.assertEqual(len(self.kind("turn")), 2)

    def test_before_a_tool_logs_at_any_time(self):
        self.logged_before(1)
        self.tool("PreToolUse")
        self.assertEqual(len(self.kind("turn")), 2)
        self.assertEqual(len(self.server.requests), 1)

    def test_failed_upload_does_not_wait_5_minutes(self):
        self.server.failures = [502] * 4
        self.tool()
        os.utime(f"{self.dir}/.offsets/s1", (NOW, NOW))
        self.tool(at=NOW + 30)
        self.assertEqual([len(lines) for lines in self.sent()], [2] * 5)
        self.tool(at=NOW + 60)
        self.assertEqual(len(self.server.requests), 5)

    def test_running_foreground_subagent_is_not_flushed(self):
        subs = f"{self.t}/s1/subagents"
        os.makedirs(subs)
        shutil.copy(f"{FIX}/agent.jsonl", f"{subs}/agent-ag1.jsonl")
        with open(f"{subs}/agent-ag1.meta.json", "w") as f:
            json.dump({"agentType": "web-fetch", "requestShape": "foreground"}, f)
        agent = lambda: [t["out"] for t in self.kind("turn") if "agent_type" in t]
        self.tool()
        self.tool("PreToolUse")
        self.assertEqual(agent(), [], "its last message may still be arriving")
        self.tool("Stop")
        self.assertEqual(agent(), [30])

    def test_parallel_hooks_log_each_call_once(self):
        last = json.loads(open(self.main).read().splitlines()[-1])
        with open(self.main, "w") as f:
            for n in range(3001):
                last["message"]["id"] = "m%d" % n
                f.write(json.dumps(last) + "\n")
        payload = json.dumps({"hook_event_name": "PreToolUse", "session_id": "s1", "transcript_path": self.main})
        hooks = [subprocess.Popen([sys.executable, SCRIPT, "hook"], stdin=subprocess.PIPE, env=self.env, text=True)
                 for _ in range(8)]
        for h in hooks:
            h.stdin.write(payload)
        for h in hooks:
            h.stdin.close()
        for h in hooks:
            h.wait()
        self.assertEqual(sum(t["api_calls"] for t in self.kind("turn")), 3000)


class ResumeTests(ServerBase):
    """A session continued where its transcript is, but not its read position."""

    def resume(self, source="resume"):
        main, subs = f"{self.t}/s1.jsonl", f"{self.t}/s1/subagents"
        os.makedirs(subs)
        shutil.copy(f"{FIX}/main.jsonl", main)
        shutil.copy(f"{FIX}/agent.jsonl", f"{subs}/agent-ag1.jsonl")
        self.hook("SessionStart", source=source, transcript_path=main)
        return main

    def test_earlier_usage_is_not_logged_again(self):
        main = self.resume()
        self.hook("SessionEnd", transcript_path=main)
        self.assertEqual(self.kind("turn"), [])

    def test_later_usage_is_logged(self):
        main = self.resume()
        last = open(f"{FIX}/main.jsonl").read().splitlines()[-1]
        with open(main, "a") as f:
            f.write(last + "\n")
        self.hook("SessionEnd", transcript_path=main)
        self.assertEqual([t["out"] for t in self.kind("turn")], [7])

    def test_saved_position_is_kept(self):
        os.makedirs(f"{self.dir}/.offsets")
        with open(f"{self.dir}/.offsets/s1", "w") as f:
            f.write("0")
        self.hook("SessionEnd", transcript_path=self.resume())
        self.assertEqual(len([t for t in self.kind("turn") if "agent_type" not in t]), 2)

    def test_compaction_during_the_first_turn_marks_nothing(self):
        self.hook("SessionEnd", transcript_path=self.resume("compact"))
        self.assertTrue(self.kind("turn"))

    def test_without_server_it_is_logged_as_before(self):
        os.remove(f"{self.dir}/server.json")
        self.hook("SessionEnd", transcript_path=self.resume())
        self.assertTrue(self.kind("turn"))


if __name__ == "__main__":
    unittest.main()

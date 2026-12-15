"""Offline CLI and stdio tests. Only temporary profiles and a fake Codex binary."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import ccpool
import pool_codex

CLI = Path(__file__).with_name("ccpool.py").resolve()
SERVER = r'''
import json, os, sys, time
from pathlib import Path
assert os.environ["CODEX_HOME"] == os.environ["EXPECTED_HOME"]
if sys.argv[1:] != ["app-server"]:
    print(json.dumps({"launched": sys.argv[1:]}))
    sys.exit(0)
assert json.loads(input())["method"] == "initialize"
print('{"id":1,"result":{}}', flush=True)
assert json.loads(input())["method"] == "initialized"
assert json.loads(input())["method"] == "account/rateLimits/read"
mode = os.environ.get("MODE")
replacement = os.environ.get("REPLACE_PROFILE")
if replacement:
    registry = Path(os.environ["CCPOOL_HOME"]) / "codex-profiles.json"
    profiles = json.loads(registry.read_text())
    profiles[os.environ["REPLACE_ACCOUNT"]]["home"] = replacement
    registry.write_text(json.dumps(profiles))
if mode == "timeout":
    time.sleep(20)
if mode == "error":
    print('{"id":2,"error":{"message":"secret"}}')
    sys.exit(0)
print('{"method":"other","params":{"secret":"secret"}}')
view = {"primary":{"windowDurationMins":300,"usedPercent":100 if mode == "full" else 25,
                   "resetsAt":int(time.time())+600}}
print(json.dumps({"id":2,"result":{"rateLimitsByLimitId":{"codex":view},
                                    "rateLimits":{"primary":None}, "private":"secret"}}))
'''


class PoolCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.profile = self.root / "profile with spaces"
        self.profile.mkdir()
        self.home = self.root / "pool"
        self.env = {"PATH": str(self.root) + os.pathsep + os.defpath, "HOME": str(self.root),
                    "CCPOOL_HOME": str(self.home), "EXPECTED_HOME": str(self.profile)}
        stub = self.root / "codex"
        stub.write_text("#!" + sys.executable + "\n" + SERVER)
        stub.chmod(0o700)
        self.cli("register", "work", str(self.profile))

    def cli(self, *args, data="", fails=False):
        result = subprocess.run([sys.executable, "-B", str(CLI), "pool", *args],
                                env=self.env, input=data, text=True, capture_output=True, timeout=8)
        self.assertEqual(result.returncode, 2 if fails else 0, result.stderr + result.stdout)
        self.assertNotIn("secret", result.stdout + result.stderr)
        if fails:
            self.assertFalse(result.stdout)
            return json.loads(result.stderr)["error"]
        if args[0] == "observe":
            return [json.loads(s) for s in result.stdout.splitlines()]
        return json.loads(result.stdout)

    def launch(self, *args, fails=False):
        result = subprocess.run([sys.executable, "-B", str(CLI), "launch", *args],
                                env=self.env, text=True, capture_output=True, timeout=8)
        self.assertEqual(result.returncode, 2 if fails else 0, result.stderr + result.stdout)
        if fails:
            self.assertFalse(result.stdout)
            self.assertTrue(result.stderr)
        else:
            return json.loads(result.stdout)

    def test_provider_dispatch(self):
        self.assertEqual(self.launch("--list-providers"), {"providers": ["claude", "codex"]})
        codex = ("--provider", "codex")
        self.launch(*codex, fails=True)  # No observations, never try Claude.
        self.assertEqual(self.launch(*codex, "--account", "work"), {"launched": []})
        argv = ["--model", "a; b", "--", "--account"]
        self.assertEqual(self.launch(*codex, "--session", "new", "--threshold", "80", "--", *argv),
                         {"launched": argv})
        self.cli("hold", "work")
        self.launch(*codex, fails=True)
        self.launch(*codex, "--account", "work", fails=True)

    def test_refuse_mixed_launch_options(self):
        self.cli("refresh", "work")
        for options in [("--port", "8790"), ("tool",), ("--account", "work", "--session", "a"),
                        ("--account", "work", "--threshold", "90"), ("--threshold", "1")]:
            self.launch("--provider", "codex", *options, fails=True)
        self.launch("--account", "work", fails=True)
        self.launch("--provider", "invalid", fails=True)
        self.launch("--list-providers", "--provider", "codex", fails=True)

    def test_scoped_refresh_and_launch(self):
        self.cli("register", "duplicate", str(self.profile), fails=True)
        self.cli("refresh", "work")
        self.assertEqual(self.cli("check", "codex", "work")["state"], "available")
        self.assertEqual(self.cli("launch", "work", "--", "a; b"), {"launched": ["a; b"]})
        for name in ("codex-profiles.json", "codex-usage.jsonl"):
            path = self.home / name
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("secret", path.read_text())
        self.cli("hold", "work")
        self.assertIn("held", self.cli("launch", "work", fails=True))
        self.assertFalse(self.cli("status")["providers"]["codex"]["capacity"])
        self.cli("release", "work")
        self.env["MODE"] = "full"
        self.assertIn("exhausted", self.cli("launch", "work", fails=True))
        self.cli("forget", "work")
        self.assertTrue(self.profile.exists())
        self.assertFalse(self.cli("status")["providers"]["codex"]["accounts"])
        self.cli("register", "work", str(self.profile))
        self.assertIn("unknown", self.cli("check", "codex", "work", fails=True))

    def codex_sample(self, account="work", session=None, at=None, used=25):
        now = time.time() if at is None else at
        row = {"at": now, "provider": "codex", "account": account,
               "limits": {"five_hour": {"used_percent": used,
                                           "resets_at": now + 600,
                                           "window_minutes": 300}}}
        if session is not None:
            row["session"] = session
        return row

    def test_select_and_launch_auto_use_fresh_registered_codex_status(self):
        now = time.time()
        (self.home / "codex-usage.jsonl").write_text(json.dumps(
            self.codex_sample(session="same", at=now)) + "\n")
        selected = self.cli("select", "codex", "--session", "same", "--threshold", "100")
        self.assertEqual(selected["account"], "work")
        self.assertEqual(selected["reason"], "pinned")
        self.assertNotIn("same", json.dumps(selected))
        self.assertEqual(
            self.cli("launch-auto", "--session", "same", "--threshold", "100", "--", "a; b"),
            {"launched": ["a; b"]},
        )
        self.assertEqual(self.cli("launch-auto", "--session", "same"), {"launched": []})

    def test_explicit_auto_label_and_no_fallback_after_refresh_refusal(self):
        other = self.root / "explicit auto"
        other.mkdir()
        self.cli("register", "auto", str(other))
        self.env["EXPECTED_HOME"] = str(other)
        self.assertEqual(self.cli("launch", "auto", "--", "--help"), {"launched": ["--help"]})
        log = self.home / "codex-usage.jsonl"
        with log.open("a") as stream:
            print(json.dumps(self.codex_sample("work", used=5)), file=stream)
        self.assertEqual(self.cli("select", "codex")["account"], "work")
        self.env.update(EXPECTED_HOME=str(self.profile), MODE="full")
        self.assertIn("exhausted", self.cli("launch-auto", fails=True))
        self.assertEqual(self.cli("select", "codex")["account"], "auto")
        self.assertEqual(len(log.read_text().splitlines()), 3)

    def test_invalid_placement_threshold_fails_before_launch(self):
        for value in ("49", "101", "not-a-number"):
            self.assertIn("threshold", self.cli("launch-auto", "--threshold", value, fails=True))
        self.assertFalse((self.home / "codex-usage.jsonl").exists())

    def test_launch_auto_fails_closed_without_fresh_codex_status(self):
        self.assertFalse((self.home / "codex-usage.jsonl").exists())
        self.cli("launch-auto", "--", "should-not-run", fails=True)
        self.assertFalse((self.home / "codex-usage.jsonl").exists())

    def test_launch_auto_fails_if_selected_profile_changes_during_refresh(self):
        other = self.root / "other profile"
        replacement = self.root / "replacement profile"
        other.mkdir()
        replacement.mkdir()
        self.cli("register", "other", str(other))
        now = time.time()
        (self.home / "codex-usage.jsonl").write_text(json.dumps(
            self.codex_sample(account="other", session="target", at=now)) + "\n")
        self.env.update({"EXPECTED_HOME": str(other), "REPLACE_PROFILE": str(replacement),
                         "REPLACE_ACCOUNT": "other"})
        error = self.cli("launch-auto", "--session", "target", "--", "should-not-run", fails=True)
        self.assertIn("profile changed", error)

    def test_select_claude_is_advisory_from_recent_local_usage(self):
        now = int(time.time())
        row = {"t": now, "acct": "claude-work", "model": "opus", "conv": "same/",
               "usage": {"input_tokens": 10, "output_tokens": 2},
               "limits": {"five_hour": {"utilization": "0.2", "reset": str(now + 600)}}}
        (self.home / "usage.jsonl").write_text(json.dumps(row) + "\n")
        selected = self.cli("select", "claude", "--session", "same")
        self.assertEqual(selected["account"], "claude-work")
        self.assertEqual(selected["reason"], "pinned")
        self.assertNotIn("same", json.dumps(selected))

    def test_claude_learned_capacity_and_soft_threshold_with_no_writes(self):
        now = int(time.time())
        rows = []
        # The larger plan has more absolute headroom even at 80% used.
        for name, usage, tokens in (("large", .8, 12000), ("small", .2, 1000)):
            for used in (usage - .1, usage):
                rows.append(dict(t=now, acct=name, model="opus", usage={"output_tokens": tokens},
                                 limits={"five_hour": {"utilization": used, "reset": now + 600}}))
        (self.home / "usage.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        (self.home / "vault.json").write_text("must not be read")
        before = {p.name: p.read_bytes() for p in self.home.iterdir()}
        self.assertEqual(self.cli("select", "claude")["account"], "large")
        self.env["CCPOOL_PLACEMENT_THRESHOLD"] = "80"
        self.assertEqual(self.cli("select", "claude")["account"], "small")
        self.assertEqual(self.cli("select", "claude", "--threshold", "90")["account"], "large")
        self.assertEqual({p.name: p.read_bytes() for p in self.home.iterdir()}, before)

    def test_error_and_timeout(self):
        self.env["MODE"] = "error"
        self.cli("refresh", "work", fails=True)
        self.assertFalse((self.home / "codex-usage.jsonl").exists())
        with patch.dict(os.environ, dict(self.env, MODE="timeout"), clear=True):
            with self.assertRaisesRegex(ValueError, "timed out"):
                pool_codex.refresh(self.profile, timeout=.2)

    def test_provider_isolation_and_usage(self):
        now = int(time.time())
        row = {"t": now, "acct":"work", "conv":"same/", "usage":{"input_tokens":11},
               "limits":{"five_hour":{"utilization":"0.4","reset":str(now+600)}}}
        (self.home / "usage.jsonl").write_text(json.dumps(row) + "\n{bad")
        (self.home / "vault.json").write_text("deliberately unreadable JSON")
        quota = {"method":"account/rateLimits/updated","params":{"rateLimits":{"secondary":{
            "windowDurationMins":10080,"usedPercent":50,"resetsAt":now+600}}}}
        def counts(n):
            return {"method":"thread/tokenUsage/updated", "params":{
                "threadId":"same", "irrelevant":"secret", "tokenUsage":{"total":{
                    "inputTokens":n, "cachedInputTokens":5, "outputTokens":2}}}}
        events = [quota, counts(10), counts(27), counts(27)]
        self.cli("observe", "work", data="".join(json.dumps(e) + "\n" for e in events))
        self.assertNotIn("secret", (self.home / "codex-usage.jsonl").read_text())
        pools = self.cli("status")["providers"]
        self.assertEqual(pools["claude"]["capacity"]["five_hour"]["free"], .6)
        self.assertEqual(pools["codex"]["capacity"]["seven_day"]["free"], .5)
        for provider in pools:
            self.assertEqual(self.cli("pin", provider, "same")["account"], "work")
        self.assertIsNone(self.cli("pin", "codex", "absent")["account"])
        self.assertEqual({s["provider"]:s["input"] for s in self.cli("usage")["sessions"]},
                         {"claude":11, "codex":17})
        (self.home / "state.json").write_text(json.dumps({
            "accounts":{"work":{"cooldown":{"five_hour":now + 200}}}}))
        self.assertIn("held", self.cli("check", "claude", "work", fails=True))
        self.assertEqual(self.cli("check", "codex", "work")["state"], "available")

    def test_dynamic_windows_and_profile_validation(self):
        quota = {"method": "account/rateLimits/updated", "params": {"rateLimits": {"primary": {
            "windowDurationMins": 60, "usedPercent": 32, "resetsAt": int(time.time()) + 600}}}}
        self.cli("observe", "work", data=json.dumps(quota))
        entry = self.cli("check", "codex", "work")
        self.assertEqual(entry["limits"]["60m"]["used_percent"], 32)
        ignored = {"method": "account/rateLimits/updated", "params": {"rateLimits": {"limitId": "other"}}}
        self.assertEqual(self.cli("observe", "work", data=json.dumps(ignored)), [])
        self.cli("refresh", "work")
        current = self.cli("check", "codex", "work")
        self.assertEqual(list(current["limits"]), ["five_hour"])
        (self.home / "codex-profiles.json").write_text('{"work":{}}')
        self.cli("launch", "work", fails=True)

    @staticmethod
    def token_event(thread, n):
        return json.dumps({"method": "thread/tokenUsage/updated", "params": {
            "threadId": thread, "tokenUsage": {"total": {"inputTokens": n, "outputTokens": 1}}
        }}).encode()

    def test_observe_skips_bad_lines_and_keeps_good_samples(self):
        lines = [self.token_event("before", 10), b"secret invalid", self.token_event("secret", -1),
                 b'{"method":"thread/tokenUsage/updated","params":{}}',
                 b'{"method":"account/rateLimits/updated","params":{}}',
                 b"\xff", b'{"method":"unrelated"}', self.token_event("after", 12)]
        result = subprocess.run([sys.executable, "-B", str(CLI), "pool", "observe", "work"],
                                env=self.env, input=b"\n".join(lines), capture_output=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr)
        errors = [json.loads(line) for line in result.stderr.splitlines()]
        self.assertEqual([e["line"] for e in errors], [2, 3, 4, 5, 6])
        self.assertTrue(all(e["error"] for e in errors))
        self.assertNotIn(b"secret", result.stderr + result.stdout)
        samples = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([row["session"] for row in samples], ["before", "after"])
        saved = (self.home / "codex-usage.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(line) for line in saved], samples)

    def test_observe_stops_on_profile_change(self):
        initial = {"work": {"home": str(self.profile), "since": 1}}
        with (
            patch.object(ccpool, "HOME", self.home),
            patch("pool_cli.profiles", side_effect=[initial, {}]),
            patch("sys.stdin", io.TextIOWrapper(io.BytesIO(self.token_event("s", 1)))),
            patch("sys.stderr", new_callable=io.StringIO) as errors,
        ):
            self.assertEqual(ccpool.main(["pool", "observe", "work"]), 2)
        self.assertIn("profile changed", json.loads(errors.getvalue())["error"])
        self.assertFalse((self.home / "codex-usage.jsonl").exists())

    def test_reject_invalid_telemetry(self):
        for view in ({"limitId":"other"}, {"primary":{"usedPercent":101}},
                     {"primary":None}, {"primary":[]}):
            with self.assertRaises(ValueError):
                pool_codex.limits({"rateLimits":view})


if __name__ == "__main__":
    unittest.main()

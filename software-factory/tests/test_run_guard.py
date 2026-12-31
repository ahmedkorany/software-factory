#!/usr/bin/env python3
"""Run guard hook tests. Run: python3 software-factory/tests/test_run_guard.py"""
import ast
import json
import os
from datetime import datetime
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
RUN_GUARD = ROOT / "hooks" / "run_guard.py"
HOOKS_JSON = ROOT / "hooks" / "hooks.json"


class RunGuardTest(unittest.TestCase):
    def run_guard(self, cmd, env=None, interpreter=sys.executable):
        p = subprocess.run([interpreter, str(RUN_GUARD)],
                           input=json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}}),
                           capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        if not p.stdout.strip():
            return None, None
        out = json.loads(p.stdout)["hookSpecificOutput"]
        return out["permissionDecision"], out["permissionDecisionReason"]

    def denied(self, cmd, replacement):
        decision, reason = self.run_guard(cmd)
        self.assertEqual(decision, "deny", cmd)
        self.assertTrue(reason.startswith("Factory policy:"), reason)
        self.assertIn(replacement, reason, reason)

    def test_denies(self):
        self.denied("bash -c 'until [ -f .factory/runs/a/result.json ]; do sleep 5; done'",
                    "fx wait")
        self.denied("timeout 600 sh -c \"while [ ! -f .factory/runs/a/result.json ]; do sleep 5; done\"",
                    "fx wait")
        self.denied("zsh -c 'while ! test -f .factory/runs/a/result.json; do sleep 2; done'",
                    "fx wait")
        self.denied("{ while [ ! -e .factory/runs/a/.exited ]; do sleep 1; done; }",
                    "fx wait")
        self.denied("! while [ ! -f x/result.json ]; do sleep 1; done", "fx wait")
        self.denied("pkill -f relay.mjs", "fx kill")
        self.denied("killall node", "fx kill")
        self.denied("until [ -f r/result.json ]; do sleep 5; done", "fx wait")
        self.denied("while ! test -e x/.exited; do sleep 1; done", "fx wait")
        self.denied("until test -f r/result.json; do sleep 5; done", "fx wait")
        self.denied("while true; do [ -f .factory/runs/a/result.json ] && break; sleep 5; done",
                    "fx wait")
        self.denied("while sleep 5; do test -e r/.exited && break; done", "fx wait")
        self.denied('L="a b"; for n in $L; do ls $n/result.json; done', "fx wait")
        self.denied("node ~/.agents/skills/codex-delegate/scripts/relay.mjs --brief b", "fx run")
        self.denied("node --no-warnings ~/.agents/skills/codex-delegate/scripts/relay.mjs --brief b",
                    "fx run")
        self.denied("bun ~/.agents/skills/codex-delegate/scripts/relay.mjs --brief b", "fx run")
        self.denied("deno run --allow-all ~/.agents/skills/codex-delegate/scripts/relay.mjs --brief b",
                    "fx run")
        self.denied("cat .factory/runs/a/events.jsonl", "fx runs")
        self.denied("tail -f /tmp/x/events.jsonl", "fx runs")
        self.denied("tail -F /tmp/x/events.jsonl", "fx runs")
        self.denied("tail --follow .factory/runs/a/events.jsonl", "fx runs")
        self.denied("tail -f .factory/runs/a/events.jsonl", "fx watch")
        self.denied("tail -n 20 -f .factory/runs/a/events.jsonl", "fx runs")
        self.denied("tail -fn 20 .factory/runs/a/events.jsonl", "fx runs")
        self.denied("less events.jsonl", "fx runs")
        self.denied("cd /tmp && pkill -f relay.mjs", "fx kill")
        self.denied("sudo killall node", "fx kill")
        self.denied("ps aux | xargs pkill", "fx kill")
        self.denied("/usr/bin/pkill -f relay.mjs", "fx kill")
        self.denied("command pkill -f x", "fx kill")

    def test_allows(self):
        for cmd in ("for f in $FILES; do wc -l $f; done",
                    'for n in "$@"; do echo $n/result.json; done',
                    "tail -n 5 .factory/runs/a/events.jsonl",
                    "tail -n 20 .factory/runs/t25-fix/events.jsonl",
                    "python3 /x/scripts/fx wait a b",
                    "python3 /x/scripts/fx watch",
                    "python3 /x/scripts/fx watch a",
                    "python3 /x/scripts/fx watch a b --no-follow",
                    "grep -c error events.jsonl",
                    "git commit -m \"stop using pkill\"",
                    "git commit -m \"run_guard: deny node --flags before relay.mjs\"",
                    "grep -n \"python\" ~/.agents/skills/codex-delegate/scripts/relay.mjs",
                    "cat ~/.agents/skills/codex-delegate/scripts/relay.mjs",
                    "git log --oneline | grep -i while; test -f result.json && echo ok",
                    "git commit -m \"fix: handle while loops\" && [ -f x/result.json ] && echo y",
                    "grep -n \"while\" f; [ -f result.json ] && cat result.json",
                    "git commit -m \"while waiting\"; test -f result.json",
                    "grep -n killall notes.md",
                    "echo pkill",
                    "if [ -f r/result.json ]; then echo done; fi; "
                    "while read l; do echo $l; done < list",
                    "npm test"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.run_guard(cmd), (None, None))

    def test_watch_deny_reason_names_an_owner_only_live_follow(self):
        # Agents read runs with fx runs or a --no-follow snapshot: a live
        # follow blocks the calling agent (the hang this hook prevents);
        # only the owner, in a visible terminal, should follow live.
        cmd = "cat .factory/runs/a/events.jsonl"
        decision, reason = self.run_guard(cmd)
        self.assertEqual(decision, "deny", cmd)
        self.assertTrue(reason.startswith("Factory policy:"), reason)
        self.assertIn("fx runs <name>", reason)
        self.assertIn("--no-follow", reason)
        self.assertIn("owner", reason)

    def test_runs_on_old_python(self):
        seen = False
        for interpreter in ("/usr/bin/python3", shutil.which("python3.9"), shutil.which("python3.8")):
            if not interpreter:
                continue
            try:
                out = subprocess.run([interpreter, "-c", "import sys; print(tuple(sys.version_info[:3]))"],
                                     capture_output=True, text=True, check=True).stdout
            except (OSError, subprocess.CalledProcessError):
                continue
            if ast.literal_eval(out.strip()) >= (3, 12, 0):
                continue
            seen = True
            with self.subTest(interpreter=interpreter):
                self.assertEqual(self.run_guard("ls", interpreter=interpreter), (None, None))
                decision, reason = self.run_guard("pkill -f x", interpreter=interpreter)
                self.assertEqual(decision, "deny")
                self.assertIn("fx kill", reason)
        if not seen:
            self.skipTest("no python older than 3.12 is available")

    def test_allow_raw_logged(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "allow-raw.log"
            env = dict(os.environ, FX_ALLOW_RAW_LOG=str(log))
            self.assertEqual(self.run_guard("pkill -f x  # fx:allow-raw", env=env), (None, None))
            lines = log.read_text().splitlines()
            self.assertEqual(len(lines), 1)
            stamp, cwd, command = lines[0].split("\t")
            datetime.fromisoformat(stamp)
            self.assertTrue(cwd)
            self.assertIn("pkill -f x", command)

    def test_allow_raw_default_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, HOME=tmp)
            env.pop("FX_ALLOW_RAW_LOG", None)
            self.assertEqual(self.run_guard("pkill -f x  # fx:allow-raw", env=env), (None, None))
            log = Path(tmp) / ".software-factory" / "allow-raw.log"
            self.assertIn("pkill -f x", log.read_text())

    def test_allow_raw_log_failure_does_not_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "blocker"
            blocker.write_text("a file\n")
            env = dict(os.environ, FX_ALLOW_RAW_LOG=str(blocker / "child" / "log"))
            self.assertEqual(self.run_guard("pkill -f x  # fx:allow-raw", env=env), (None, None))

    def test_hooks_json(self):
        hooks = json.loads(HOOKS_JSON.read_text())
        entries = [e for e in hooks["hooks"]["PreToolUse"] if e.get("matcher") == "Bash|Monitor"]
        self.assertEqual(len(entries), 1)
        commands = [hook["args"][0] for entry in entries for hook in entry["hooks"]]
        self.assertTrue(any(c.endswith("merge_guard.py") for c in commands), commands)
        self.assertTrue(any(c.endswith("run_guard.py") for c in commands), commands)


if __name__ == "__main__":
    unittest.main()
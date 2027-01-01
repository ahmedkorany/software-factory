#!/usr/bin/env python3
"""Tests for fx supervised runs: Task 1 (fx run, records, pre-flight),
Task 2 (fx wait, fx kill) and Task 3 (fx runs, fleet lanes in fx route).

Run the whole gate: python3 software-factory/tests/test_fx.py
Must not import test_fx (test_fx imports this module instead).
"""
import argparse
import calendar
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import contextlib
import io
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FX = os.path.join(ROOT, "scripts", "fx")
RELAY = os.path.join(ROOT, "tests", "fake_relay.py")

__all__ = ["RunsBase", "RunTest", "WaitKillTest", "ProgressTest", "RunsRouteTest",
           "PrintLimitIncompleteTest"]


# `opencode models` as the real CLI prints it. FAKE_OPENCODE picks the version:
# 2 (default; checked on 2.0.28 and 2.6.7) rejects a provider argument with
# usage on stdout and exit 1; 1 (source of 1.17.13) filters by it; usage0 prints
# that usage with exit 0; fail and empty list nothing.
FAKE_OPENCODE = r"""#!/bin/sh
[ "$1" = "models" ] || exit 0
usage() {
  printf 'DESCRIPTION\n  List all available models\n\nUSAGE\n  opencode models [flags]\n'
  printf '\nERROR\n  Unexpected positional argument: "%s"\n' "$1" >&2
}
all='lmstudio/google/gemma-4-31b
ollama/x
ollama-cloud/glm-5.3-flash
ollama-cloud/gpt-oss:120b'
case "${FAKE_OPENCODE:-2}" in
  fail) echo 'service did not start' >&2; exit 1;;
  empty) exit 0;;
  usage0) usage "$2"; exit 0;;
  1) if [ -n "$2" ]; then
       printf '%s\n' "$all" | grep "^$2/" && exit 0
       echo "Error: Provider not found: $2" >&2; exit 1
     fi;;
  *) if [ -n "$2" ]; then usage "$2"; exit 1; fi;;
esac
printf '%s\n' "$all"
"""


class RunsBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        subprocess.run(["git", "init", "-q", "-b", "feat"], cwd=self.dir, check=True)
        self.bin = os.path.join(self.dir, "bin")
        os.makedirs(self.bin)
        for name in ("muse", "codex", "grok", "opencode", "claude", "agy"):
            p = os.path.join(self.bin, name)
            with open(p, "w", encoding="utf-8") as f:
                if name == "opencode":
                    f.write(FAKE_OPENCODE)
                else:
                    f.write("#!/bin/sh\nexit 0\n")
            os.chmod(p, 0o755)
        self.base_env = dict(os.environ)
        self.base_env["XDG_CONFIG_HOME"] = os.path.join(self.dir, "xdg")
        self.base_env["PATH"] = self.bin + os.pathsep + self.base_env.get("PATH", "")
        # Hermetic pre-flight: the real ~/.codex/config.toml may point at a local
        # Ollama that is down in this sandbox; tests opt in via their own configs.
        self.base_env["FX_CODEX_CONFIG"] = os.path.join(self.dir, "noconfig", "codex.toml")
        self.base_env["FX_OPENCODE_CONFIG"] = os.path.join(self.dir, "noconfig", "opencode.json")

    def tearDown(self):
        try:
            runs = os.path.join(self.dir, ".factory", "runs")
            if os.path.isdir(runs):
                for entry in os.listdir(runs):
                    try:
                        with open(os.path.join(runs, entry, "run.json"), encoding="utf-8") as f:
                            rec = json.load(f)
                    except (OSError, ValueError):
                        continue
                    self._kill_rec(rec)
        finally:
            shutil.rmtree(self.dir, ignore_errors=True)

    def _kill_rec(self, rec):
        """TERM then KILL a recorded relay's whole process group (the relay is
        detached, so pid == pgid), only when pid_start still matches. Killing
        the pid alone would orphan its tree (fake_relay is a child of the
        spawner) — the leak the brief's proof checks for."""
        try:
            pid = int(rec.get("pid") or 0)
        except (TypeError, ValueError):
            return
        if not pid or not rec.get("pid_start"):
            return
        try:
            p = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)],
                               capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return
        if (p.stdout or "").strip() != rec.get("pid_start"):
            return

        def sweep(sig):
            for target in (rec.get("pgid"), pid):
                try:
                    if target:
                        os.killpg(int(target), sig)
                except (OSError, ValueError):
                    try:
                        os.kill(int(target), sig)
                    except (OSError, TypeError, ValueError):
                        pass

        sweep(signal.SIGTERM)
        for _ in range(10):
            time.sleep(0.2)
            r = subprocess.run(["ps", "-p", str(pid)], capture_output=True, timeout=5)
            if r.returncode != 0:
                return
        sweep(signal.SIGKILL)

    def fx(self, *args, ok=True, env=None):
        e = dict(self.base_env)
        e.update(env or {})
        p = subprocess.run([sys.executable, FX, *args], cwd=self.dir,
                           capture_output=True, text=True, env=e)
        if ok is True:
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p

    def relay_env(self, mode="busy"):
        return {"FX_RELAY_CMD": f"{sys.executable} {RELAY}", "FAKE_RELAY_MODE": mode}

    def start(self, name, mode, *extra, env=None):
        """Run `fx run <name> <extra...>` with the fake relay; creates the
        referenced brief file when it does not exist yet."""
        args = list(extra)
        base = self.relay_env(mode)
        if env:
            base.update(env)
        if "--brief" in args:
            b = args[args.index("--brief") + 1]
            bp = b if os.path.isabs(b) else os.path.join(self.dir, b)
            if not os.path.exists(bp):
                d = os.path.dirname(bp)
                if d:
                    os.makedirs(d, exist_ok=True)
                with open(bp, "w", encoding="utf-8") as f:
                    f.write("# brief\n")
        return self.fx("run", name, *args, env=base)

    def write(self, rel, text):
        p = os.path.join(self.dir, rel)
        d = os.path.dirname(p)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return p

    def run_record(self, name):
        with open(os.path.join(self.dir, ".factory", "runs", name, "run.json"),
                  encoding="utf-8") as f:
            return json.load(f)

    def relay_argv(self, name):
        p = os.path.join(self.dir, ".factory", "runs", name, "argv.json")
        self.assertTrue(self.wait_file(p), f"relay never wrote {p}")
        with open(p, encoding="utf-8") as f:
            return json.load(f)

    def wait_file(self, path, timeout=10):
        """The relay is a freshly spawned interpreter; its files land shortly
        after `fx run` exits. Poll instead of assuming they are already there."""
        end = time.time() + timeout
        while time.time() < end:
            if os.path.exists(path):
                return True
            time.sleep(0.05)
        return False

    def closed_port(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    def wait_gone(self, pid, timeout=25):
        end = time.time() + timeout
        while time.time() < end:
            r = subprocess.run(["ps", "-p", str(pid)], capture_output=True, timeout=5)
            if r.returncode != 0:
                return True
            time.sleep(0.2)
        return False


class RunTest(RunsBase):
    # ---------------------------------------------------------------- tests
    def test_run_starts_and_records(self):
        self.write("b.md", "# brief\n")
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md", "--cd", ".")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("run a started (codex", p.stdout)
        rec = self.run_record("a")
        self.assertEqual(rec["state"], "running")
        self.assertEqual(rec["pgid"], rec["pid"])
        self.assertTrue(rec.get("pid_start"))
        self.assertEqual(rec["timeout_s"], 5400)
        self.assertEqual(rec["stall_s"], 900)
        argv = self.relay_argv("a")
        self.assertIn("--timeout", argv["argv"])
        self.assertIn("5400s", argv["argv"])
        i = argv["argv"].index("--out-dir")
        self.assertEqual(os.path.realpath(argv["argv"][i + 1]),
                         os.path.realpath(os.path.join(self.dir, ".factory", "runs", "a")))

    def test_run_copies_brief(self):
        self.write("b.md", "# brief\n")
        os.mkdir(os.path.join(self.dir, "sub"))
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md", "--cd", "sub")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        dest = os.path.join(self.dir, ".factory", "runs", "a", "brief.md")
        self.assertTrue(os.path.exists(dest))
        with open(dest, encoding="utf-8") as f:
            self.assertEqual(f.read(), "# brief\n")
        argv = self.relay_argv("a")
        i = argv["argv"].index("--brief")
        self.assertEqual(os.path.realpath(argv["argv"][i + 1]), os.path.realpath(dest))
        self.assertTrue(os.path.isabs(argv["argv"][i + 1]))

    def test_run_cd_forwarded_absolute(self):
        self.write("b.md", "# brief\n")
        os.makedirs(os.path.join(self.dir, "sub", "dir"))
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md",
                       "--cd", "sub/dir")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        argv = self.relay_argv("a")
        i = argv["argv"].index("--cd")
        self.assertTrue(os.path.isabs(argv["argv"][i + 1]))
        self.assertEqual(os.path.realpath(argv["argv"][i + 1]),
                         os.path.realpath(os.path.join(self.dir, "sub", "dir")))

    def test_run_name_rules(self):
        self.write("b.md", "# brief\n")
        env = self.relay_env("done")
        p = self.fx("run", "a b", "--via", "codex", "--brief", "b.md", "--cd", ".",
                    ok=None, env=env)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        p1 = self.start("a", "done", "--via", "codex", "--brief", "b.md", "--cd", ".")
        self.assertEqual(p1.returncode, 0, p1.stdout + p1.stderr)
        p2 = self.fx("run", "a", "--via", "codex", "--brief", "b.md", "--cd", ".",
                     ok=None, env=env)
        self.assertEqual(p2.returncode, 3, p2.stdout + p2.stderr)
        self.assertIn("already running", p2.stdout + p2.stderr)
        pid_file = os.path.join(self.dir, ".factory", "runs", "a", "relay.pid")
        self.assertTrue(self.wait_file(pid_file), "relay never wrote relay.pid")
        relay_pid = int(open(pid_file, encoding="utf-8").read().strip())
        self.assertTrue(self.wait_gone(relay_pid), "done relay never exited")
        p3 = self.start("a", "done", "--via", "codex", "--brief", "b.md", "--cd", ".")
        self.assertEqual(p3.returncode, 0, p3.stdout + p3.stderr)
        archived = [d for d in os.listdir(os.path.join(self.dir, ".factory", "runs"))
                    if d.startswith("a.")]
        self.assertEqual(len(archived), 1, archived)

    def test_run_flags_passthrough(self):
        self.write("b.md", "# brief\n")
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md", "--cd", ".",
                       "--model", "m", "--effort", "high", "--read-only",
                       "--session", "s1", "--lane", "L",
                       "--timeout", "2h", "--stall", "5m")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        rec = self.run_record("a")
        self.assertEqual(rec["timeout_s"], 7200)
        self.assertEqual(rec["stall_s"], 300)
        argv = self.relay_argv("a")["argv"]
        for flag in ("--model", "m", "--effort", "high", "--read-only",
                     "--session", "s1", "--lane", "L", "--timeout", "7200s"):
            self.assertIn(flag, argv)
        p2 = self.fx("run", "b", "--via", "opencode", "--brief", "b.md", "--cd", ".",
                     "--effort", "high", "--variant", "v", ok=None)
        self.assertEqual(p2.returncode, 2, p2.stdout + p2.stderr)

    def test_run_session_flag_per_relay(self):
        # agy's relay calls the resume flag --conversation (issue #108).
        self.write("b.md", "# brief\n")
        for via, flag, other in (("agy", "--conversation", "--session"),
                                 ("muse", "--session", "--conversation"),
                                 ("codex", "--session", "--conversation"),
                                 ("grok", "--session", "--conversation"),
                                 ("opencode", "--session", "--conversation"),
                                 ("claude", "--session", "--conversation")):
            with self.subTest(via=via):
                p = self.start(via, "busy", "--via", via, "--brief", "b.md",
                               "--cd", ".", "--session", "s1",
                               "--lane", "L")  # opencode needs a lane or a model
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                argv = self.relay_argv(via)["argv"]
                self.assertEqual(argv[argv.index(flag) + 1], "s1")
                self.assertNotIn(other, argv)

    def test_preflight_codex_down(self):
        port = self.closed_port()
        codex = self.write("codex.toml",
                           f'openai_base_url = "http://127.0.0.1:{port}/v1"\n')
        self.write("b.md", "# brief\n")
        env = dict(self.relay_env("busy"), FX_CODEX_CONFIG=codex)
        p = self.fx("run", "a", "--via", "codex", "--brief", "b.md", "--cd", ".",
                    ok=None, env=env)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn(f"Codex endpoint 127.0.0.1:{port} is down: open Ollama", p.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.dir, ".factory", "runs", "a")))

    def test_preflight_codex_up_records_endpoint(self):
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", 0))
        s.listen(5)
        port = s.getsockname()[1]
        try:
            codex = self.write("codex.toml",
                               f'openai_base_url = "http://127.0.0.1:{port}/v1"\n')
            self.write("b.md", "# brief\n")
            env = dict(self.relay_env("busy"), FX_CODEX_CONFIG=codex)
            p = self.fx("run", "a", "--via", "codex", "--brief", "b.md", "--cd", ".",
                        env=env)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertEqual(self.run_record("a")["endpoint"], f"127.0.0.1:{port}")
        finally:
            s.close()

    def test_preflight_opencode(self):
        self.write("b.md", "# brief\n")
        env = self.relay_env("busy")
        p = self.fx("run", "a", "--via", "opencode", "--brief", "b.md", "--cd", ".",
                    ok=None, env=env)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("needs --model", p.stdout + p.stderr)
        port = self.closed_port()
        cfg = self.write("opencode.json", json.dumps(
            {"provider": {"ollama": {"options": {"baseURL": f"http://localhost:{port}/v1"}}}}))
        env2 = dict(self.relay_env("busy"), FX_OPENCODE_CONFIG=cfg)
        p2 = self.fx("run", "a", "--via", "opencode", "--brief", "b.md", "--cd", ".",
                     "--model", "ollama/x", ok=None, env=env2)
        self.assertEqual(p2.returncode, 3, p2.stdout + p2.stderr)
        self.assertIn("is down: open Ollama", p2.stdout + p2.stderr)

    def opencode_run(self, model, version, ok=True):
        self.write("b.md", "# brief\n")
        return self.fx("run", "a", "--via", "opencode", "--brief", "b.md", "--cd", ".",
                       "--model", model, ok=ok,
                       env=dict(self.relay_env("busy"), FAKE_OPENCODE=version))

    def assert_opencode_refused(self, p, why):
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertEqual((p.stdout + p.stderr).strip().splitlines(), [f"fx error: {why}"])
        self.assertFalse(os.path.exists(os.path.join(self.dir, ".factory", "runs", "a")))

    def test_preflight_opencode_listed_provider_starts_on_2x(self):
        self.opencode_run("ollama-cloud/glm-5.3-flash", "2")

    def test_preflight_opencode_listed_provider_starts_on_1x(self):
        self.opencode_run("ollama-cloud/glm-5.3-flash", "1")

    def test_preflight_opencode_unknown_provider(self):
        # "ollama-clou" and "google" are only part of a listed line, not a provider.
        for version in ("2", "1"):
            for provider in ("wat", "ollama-clou", "google"):
                with self.subTest(version=version, provider=provider):
                    self.assert_opencode_refused(
                        self.opencode_run(f"{provider}/x", version, ok=None),
                        f"opencode provider {provider} is not configured"
                        " (opencode models does not list it)")

    def test_preflight_opencode_usage_text_is_not_a_model_list(self):
        for provider in ("ollama-cloud", "DESCRIPTION", "opencode"):
            with self.subTest(provider=provider):
                self.assert_opencode_refused(
                    self.opencode_run(f"{provider}/x", "usage0", ok=None),
                    f"opencode provider {provider} is not configured"
                    " (opencode models does not list it)")

    def test_preflight_opencode_empty_list_refuses(self):
        self.assert_opencode_refused(
            self.opencode_run("ollama-cloud/x", "empty", ok=None),
            "opencode provider ollama-cloud is not configured"
            " (opencode models does not list it)")

    def test_preflight_opencode_models_failure_is_not_a_missing_provider(self):
        self.assert_opencode_refused(
            self.opencode_run("ollama-cloud/x", "fail", ok=None),
            "opencode models failed; is the opencode CLI working?")

    def test_preflight_opencode_models_timeout_skips_check(self):
        loader = importlib.machinery.SourceFileLoader("fxmod_task1", FX)
        spec = importlib.util.spec_from_loader(loader.name, loader)
        fxmod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fxmod)
        fxmod._factory_dir[:] = [os.path.join(self.dir, ".factory")]
        real_run = subprocess.run

        def hanging(*a, **k):
            raise subprocess.TimeoutExpired(cmd=a[0] if a else None, timeout=15)

        old_relay = os.environ.get("FX_RELAY_CMD")
        old_cfg = os.environ.get("FX_OPENCODE_CONFIG")
        os.environ["FX_RELAY_CMD"] = "true"
        os.environ["FX_OPENCODE_CONFIG"] = os.path.join(self.dir, "noconfig", "opencode.json")
        subprocess.run = hanging
        try:
            self.assertIsNone(fxmod.preflight("opencode", model="wat/x"))
        finally:
            subprocess.run = real_run
            if old_relay is None:
                os.environ.pop("FX_RELAY_CMD", None)
            else:
                os.environ["FX_RELAY_CMD"] = old_relay
            if old_cfg is None:
                os.environ.pop("FX_OPENCODE_CONFIG", None)
            else:
                os.environ["FX_OPENCODE_CONFIG"] = old_cfg

    def test_preflight_missing_binary(self):
        self.write("b.md", "# brief\n")
        os.remove(os.path.join(self.bin, "grok"))
        # A real grok may exist on this machine's PATH; hide everything but the
        # fake bin plus the tools fx itself needs (git for factory_dir, ps for
        # pid_start) so the absence is genuine.
        tools = os.path.join(self.dir, "tools")
        os.makedirs(tools)
        for t in ("git", "ps", "sh"):
            p = shutil.which(t)
            if p:
                os.symlink(p, os.path.join(tools, t))
        env = dict(self.relay_env("busy"), PATH=self.bin + os.pathsep + tools)
        p = self.fx("run", "a", "--via", "grok", "--brief", "b.md", "--cd", ".",
                    ok=None, env=env)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("grok not found on PATH", p.stdout + p.stderr)

    def test_preflight_limit_cooldown(self):
        self.write("b.md", "# brief\n")
        old = os.path.join(self.dir, ".factory", "runs", "old")
        os.makedirs(old)
        with open(os.path.join(old, "run.json"), "w", encoding="utf-8") as f:
            json.dump({"name": "old", "via": "codex", "model": None, "state": "limit",
                       "limit_until": time.time() + 600}, f)
        p = self.fx("run", "a", "--via", "codex", "--brief", "b.md", "--cd", ".",
                    ok=None, env=self.relay_env("busy"))
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("codex is at its usage limit until", p.stdout + p.stderr)
        self.assertIn("fx route --fallback codex", p.stdout + p.stderr)

    def test_run_json_atomic_write(self):
        loader = importlib.machinery.SourceFileLoader("fxmod_task1", FX)
        spec = importlib.util.spec_from_loader(loader.name, loader)
        fxmod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fxmod)
        fxmod._factory_dir[:] = [os.path.join(self.dir, ".factory")]
        failures = []

        def hammer(n):
            try:
                for i in range(100):
                    fxmod.save_run({"name": "a", "via": "codex", "n": n, "i": i,
                                    "state": "running"})
            except Exception as e:  # noqa: BLE001
                failures.append(e)

        threads = [threading.Thread(target=hammer, args=(n,)) for n in range(2)]
        for t in threads:
            t.start()
        for _ in range(200):
            try:
                with open(os.path.join(self.dir, ".factory", "runs", "a", "run.json"),
                          encoding="utf-8") as f:
                    json.load(f)
            except FileNotFoundError:
                pass
            except ValueError as e:
                failures.append(e)
        for t in threads:
            t.join()
        self.assertEqual(failures, [])

    def test_gitignore_has_runs(self):
        self.write("b.md", "# brief\n")
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md", "--cd", ".")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        with open(os.path.join(self.dir, ".factory", ".gitignore"), encoding="utf-8") as f:
            self.assertIn("runs/", f.read())

    def test_run_bad_cd(self):
        self.write("b.md", "# brief\n")
        # An unreachable remote endpoint: pre-flight would fail with
        # "is unreachable" if it ran, proving the --cd check runs first.
        # No socket I/O is needed to prove it (the --cd check raises first).
        codex = self.write("codex.toml",
                           'openai_base_url = "http://203.0.1.99:9/v1"\n')
        env = dict(self.relay_env("busy"), FX_CODEX_CONFIG=codex)
        p = self.fx("run", "a", "--via", "codex", "--brief", "b.md",
                    "--cd", "nope", ok=None, env=env)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("--cd nope is not a directory", p.stdout + p.stderr)
        self.assertNotIn("is unreachable", p.stdout + p.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.dir, ".factory", "runs", "a")))

    def test_run_bad_duration_does_not_archive(self):
        self.write("b.md", "# brief\n")
        rd = os.path.join(self.dir, ".factory", "runs", "a")
        os.makedirs(rd)
        with open(os.path.join(rd, "run.json"), "w", encoding="utf-8") as f:
            json.dump({"name": "a", "via": "codex", "state": "done",
                       "ended_at": 1700000000}, f)
        env = self.relay_env("busy")
        p = self.fx("run", "a", "--via", "codex", "--brief", "b.md", "--cd", ".",
                    "--timeout", "90mins", ok=None, env=env)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertTrue(os.path.exists(os.path.join(rd, "run.json")))
        self.assertFalse(os.path.exists(
            os.path.join(self.dir, ".factory", "runs", "a.1700000000")))

    def test_wait_kill_runs_validate_names(self):
        for bad in ("../x", ".", "..", ".hidden"):
            with self.subTest(bad=bad):
                for cmd in ("wait", "kill"):
                    p = self.fx(cmd, bad, ok=None)
                    self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                    self.assertIn("bad run name", p.stdout + p.stderr)
                p = self.fx("runs", bad, ok=None)
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                self.assertIn("bad run name", p.stdout + p.stderr)

    def test_run_refuses_second_relay_when_tree_unknown(self):
        # FX_PS=false makes the process table unreadable: the tree is unknown.
        self.write("b.md", "# brief\n")
        rd = os.path.join(self.dir, ".factory", "runs", "a")
        os.makedirs(rd)
        with open(os.path.join(rd, "run.json"), "w", encoding="utf-8") as f:
            json.dump({"name": "a", "via": "codex", "state": "running",
                       "pid": 999999, "pgid": 999999, "pid_start": "x",
                       "started_at": time.time(), "timeout_s": 5400,
                       "stall_s": 900, "endpoint": None, "probe_fails": 0,
                       "verdict": "", "ended_at": None, "limit_until": None,
                       "pgids": []}, f)
        env = dict(self.relay_env("busy"), FX_PS="false")
        p = self.fx("run", "a", "--via", "codex", "--brief", "b.md", "--cd", ".",
                    ok=None, env=env)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("cannot verify run 'a' has ended", p.stdout + p.stderr)
        self.assertIn("not starting a second relay", p.stdout + p.stderr)

    def test_run_records_role(self):
        self.write("b.md", "# brief\n")
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--for", "build")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.run_record("a").get("role"), "build")

    def test_reroute_hint_names_role(self):
        self.write("b.md", "# brief\n")
        old = os.path.join(self.dir, ".factory", "runs", "old")
        os.makedirs(old)
        with open(os.path.join(old, "run.json"), "w", encoding="utf-8") as f:
            json.dump({"name": "old", "via": "codex", "model": "m1", "state": "limit",
                       "verdict": "usage limit: x", "pid": 1, "pgid": 1,
                       "pid_start": "x", "started_at": time.time() - 60,
                       "timeout_s": 5400, "stall_s": 900, "endpoint": None,
                       "probe_fails": 0, "ended_at": time.time(),
                       "limit_until": time.time() + 600, "pgids": []}, f)
        env = self.relay_env("busy")
        p = self.fx("run", "a", "--via", "codex", "--brief", "b.md", "--cd", ".",
                    "--model", "m1", "--for", "build", ok=None, env=env)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("reroute: fx route --fallback codex --model m1 --for build",
                      p.stdout + p.stderr)
        p = self.fx("run", "a", "--via", "codex", "--brief", "b.md", "--cd", ".",
                    "--model", "m1", ok=None, env=env)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("reroute: fx route --fallback codex --model m1 "
                      "(add --for build|review|qa)", p.stdout + p.stderr)

    def test_run_archive_collision(self):
        self.write("b.md", "# brief\n")
        rd = os.path.join(self.dir, ".factory", "runs", "a")
        os.makedirs(rd)
        with open(os.path.join(rd, "run.json"), "w", encoding="utf-8") as f:
            json.dump({"name": "a", "via": "codex", "state": "done",
                       "ended_at": 1700000000}, f)
        os.makedirs(os.path.join(self.dir, ".factory", "runs", "a.1700000000"))
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md", "--cd", ".")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue(os.path.isdir(
            os.path.join(self.dir, ".factory", "runs", "a.1700000000-2")))


class WaitKillTest(RunsBase):
    # FX_WAIT_POLL=0.2, FX_TIMEOUT_GRACE=0, FX_KILL_GRACE=1 for every test.
    def wenv(self, mode="busy", extra=None):
        e = dict(self.relay_env(mode))
        e.update({"FX_WAIT_POLL": "0.2", "FX_TIMEOUT_GRACE": "0",
                  "FX_KILL_GRACE": "1"})
        if extra:
            e.update(extra)
        return e

    def fxmod(self):
        loader = importlib.machinery.SourceFileLoader("fxmod_task2", FX)
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod._factory_dir[:] = [os.path.join(self.dir, ".factory")]
        return mod

    def start_wait(self, name, mode, *extra, env=None):
        args = ["--via", "codex", "--brief", "b.md", "--cd", ".", *extra]
        p = self.start(name, mode, *args, env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return self.fx("wait", name, ok=None, env=self.wenv(mode))

    # ---------------------------------------------------------------- tests
    def test_wait_done(self):
        t0 = time.time()
        p = self.start_wait("a", "done")
        dt = time.time() - t0
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertLess(dt, 30, f"fx wait took {dt:.1f}s")
        lines = p.stdout.strip().splitlines()
        self.assertEqual(len(lines), 1, p.stdout)
        self.assertRegex(lines[0],
                         r"^a done [\dhms]+ · \d+ files · \".*\" · final: .*final\.txt$")
        self.assertEqual(self.run_record("a")["state"], "done")

    def test_wait_dead(self):
        p = self.start_wait("a", "dead")
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("exited without result.json", p.stdout)

    def test_wait_failed_status(self):
        p = self.start_wait("a", "failed")
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("failed: boom", p.stdout)

    def test_wait_silent_stall(self):
        p = self.start("a", "silent", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--stall", "2s")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        p = self.fx("wait", "a", ok=None, env=self.wenv("silent"))
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("no event for 2s", p.stdout)
        self.assertEqual(self.fxmod().run_tree(self.run_record("a")), set())

    def test_wait_reconnect_loop(self):
        p = self.start_wait("a", "reconnect")
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertRegex(p.stdout, r"\d+ reconnect events in a row")

    def test_wait_endpoint_down(self):
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", 0))
        s.listen(5)
        port = s.getsockname()[1]
        try:
            codex = self.write("codex.toml",
                               f'openai_base_url = "http://127.0.0.1:{port}/v1"\n')
            env = dict(self.relay_env("busy"), FX_CODEX_CONFIG=codex)
            p = self.start("a", "busy", "--via", "codex", "--brief", "b.md",
                           "--cd", ".", env=env)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        finally:
            s.close()
        p = self.fx("wait", "a", ok=None, env=self.wenv("busy"))
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn(f"endpoint 127.0.0.1:{port} refused 3×", p.stdout)

    def test_wait_timeout(self):
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--timeout", "3s")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        p = self.fx("wait", "a", ok=None, env=self.wenv("busy"))
        self.assertEqual(p.returncode, 4, p.stdout + p.stderr)
        self.assertEqual(self.fxmod().run_tree(self.run_record("a")), set())

    def test_wait_limit(self):
        p = self.start_wait("a", "limit")
        self.assertEqual(p.returncode, 5, p.stdout + p.stderr)
        rec = self.run_record("a")
        self.assertTrue(rec["verdict"].startswith(
            "usage limit: You've hit your usage limit"), rec["verdict"])
        self.assertGreater(rec["limit_until"], time.time())

    def test_wait_ignores_tool_output_limit_words(self):
        p = self.start_wait("a", "toolread")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.run_record("a")["state"], "done")

    def test_error_event_text(self):
        fxmod = self.fxmod()
        cases = [
            # Non-JSON line: raw CLI output counts as an error text.
            ("usage limit reached",
             "usage limit reached"),
            # type == "error".
            (json.dumps({"type": "error",
                         "message": "You've hit your usage limit. Upgrade or try again later."}),
             "You've hit your usage limit. Upgrade or try again later."),
            # Kind suffix ".error".
            (json.dumps({"type": "stream_error", "message": "stream_error: quota gone"}),
             "stream_error: quota gone"),
            # Kind suffix "_error".
            (json.dumps({"kind": "socket_error", "message": "socket_error boom"}),
             "socket_error boom"),
            # Codex turn.failed with error.message.
            (json.dumps({"type": "turn.failed",
                         "error": {"message": "turn failed: quota exceeded"}}),
             "turn failed: quota exceeded"),
            # run.terminal.failed via event.type.
            (json.dumps({"event": {"type": "run.terminal.failed"},
                         "message": "run failed: balance exhausted"}),
             "run failed: balance exhausted"),
            # Codex non-fatal error item.
            (json.dumps({"type": "item.completed",
                         "item": {"type": "error", "message": "codex item boom"}}),
             "codex item boom"),
            # OpenCode error object.
            (json.dumps({"type": "error", "error": {"message": "opencode blew a quota"}}),
             "opencode blew a quota"),
            # Muse terminal failure with a string payload error.
            (json.dumps({"payload_type": "run.terminal.failed",
                         "payload": {"error": "muse ran out of quota"}}),
             "muse ran out of quota"),
            # payload.message wins when it comes first and message is absent.
            (json.dumps({"payload_type": "error",
                         "payload": {"message": "payload quota message"}}),
             "payload quota message"),
            # payload.error.message fallback.
            (json.dumps({"payload_type": "error",
                         "payload": {"error": {"message": "nested quota failure"}}}),
             "nested quota failure"),
            # Error event with no text field: its top-level scalars only.
            (json.dumps({"type": "error", "code": 402}),
             json.dumps({"type": "error", "code": 402})),
            # ...nested objects (where tool output lives) never reach the text.
            (json.dumps({"type": "error", "code": 500, "details": {"output": "docs say usage limit"}}),
             json.dumps({"type": "error", "code": 500})),
            # Muse: one of the agent's own commands failed — tool lifecycle, not a CLI error.
            (json.dumps({"payload_type": "task.lifecycle.failed",
                         "payload": {"event": {"kind": "failed", "reason": "usage limit test failed"}}}),
             None),
            (json.dumps({"payload_type": "tool.call.failed", "error": "quota.py: exit 1"}),
             None),
            # Top-level string error with no message field.
            (json.dumps({"type": "weird", "error": "top level quota boom"}),
             "top level quota boom"),
            # Non-error events are never error text, even with trigger words.
            (json.dumps({"type": "item.completed",
                         "item": {"type": "command_execution",
                                  "aggregated_output": "the plan mentions usage limit"}}),
             None),
            (json.dumps({"payload_type": "tool.result",
                         "payload": {"output": "file content: quota is enforced"}}),
             None),
            (json.dumps({"type": "task.lifecycle",
                         "message": "notes mention Reconnecting... waiting for network"}),
             None),
            # Plain progress/text events are not errors either.
            (json.dumps({"type": "progress", "message": "working through quota docs"}),
             None),
            (json.dumps({"type": "text", "text": "usage limit upgrade guide"}),
             None),
        ]
        for line, expected in cases:
            with self.subTest(line=line):
                self.assertEqual(fxmod.error_event_text(line), expected)

    def test_kill_ends_wait(self):
        p = self.start("a", "grandchild", "--via", "codex", "--brief", "b.md",
                       "--cd", ".")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        relay_pid_file = os.path.join(
            self.dir, ".factory", "runs", "a", "relay.pid")
        self.assertTrue(self.wait_file(relay_pid_file),
                        "relay never wrote relay.pid")
        relay_pid = int(open(relay_pid_file, encoding="utf-8").read().strip())
        self.assertTrue(self.wait_file(os.path.join(
            self.dir, ".factory", "runs", "a", "grandchild.pid")))
        gpid = int(open(os.path.join(
            self.dir, ".factory", "runs", "a", "grandchild.pid"),
            encoding="utf-8").read().strip())
        w = subprocess.Popen([sys.executable, FX, "wait", "a"], cwd=self.dir,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, env=self.wenv("grandchild"))
        self.addCleanup(self._reap, w)
        decoy = subprocess.Popen(["sleep", "60"], start_new_session=True,
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        self.addCleanup(self._kill_pid, decoy.pid)
        k = self.fx("kill", "a", env=self.wenv("grandchild"))
        self.assertEqual(k.returncode, 0, k.stdout + k.stderr)
        t0 = time.time()
        rc = w.wait(timeout=10)
        self.assertLess(time.time() - t0, 6)
        self.assertEqual(rc, 6, (w.stdout.read() if w.stdout else "",
                                w.stderr.read() if w.stderr else ""))
        self.assertTrue(self.wait_gone(relay_pid, timeout=10),
                        "relay survived fx kill")
        self.assertTrue(self.wait_gone(gpid, timeout=10),
                        "grandchild survived fx kill")
        self.assertIsNone(decoy.poll(), "decoy sleep was killed")

    def _reap(self, p):
        try:
            p.wait(timeout=10)
        except Exception:  # noqa: BLE001
            try:
                p.kill()
            except OSError:
                pass

    def _kill_pid(self, pid):
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.kill(pid, sig)
            except OSError:
                return
            time.sleep(0.5)

    def test_kill_pid_reuse(self):
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md",
                       "--cd", ".")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        rec = self.run_record("a")
        pid = int(rec["pid"])
        orig_start = rec["pid_start"]
        rec["pid_start"] = "x"
        with open(os.path.join(self.dir, ".factory", "runs", "a", "run.json"),
                  "w", encoding="utf-8") as f:
            json.dump(rec, f, indent=1, sort_keys=True)
        try:
            k = self.fx("kill", "a", env=self.wenv("busy"))
            self.assertEqual(k.returncode, 0, k.stdout + k.stderr)
            self.assertIn("a: process changed; marked dead", k.stdout)
            self.assertEqual(self.run_record("a")["state"], "dead")
            self.assertEqual(self.fxmod().pid_start(pid), orig_start,
                             "fx kill touched a live process it no longer owns")
        finally:
            self._kill_pid(pid)

    def test_kill_after_relay_exit(self):
        self.write("b.md", "# brief\n")
        p = self.start("a", "grandchild", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", env={"FAKE_RELAY_EXIT_EARLY": "1"})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        relay_pid_file = os.path.join(
            self.dir, ".factory", "runs", "a", "relay.pid")
        self.assertTrue(self.wait_file(relay_pid_file),
                        "relay never wrote relay.pid")
        relay_pid = int(open(relay_pid_file, encoding="utf-8").read().strip())
        self.assertTrue(self.wait_file(os.path.join(
            self.dir, ".factory", "runs", "a", "grandchild.pid")))
        gpid = int(open(os.path.join(
            self.dir, ".factory", "runs", "a", "grandchild.pid"),
            encoding="utf-8").read().strip())
        # Learn the grandchild's pgid while the relay is still alive.
        fxmod = self.fxmod()
        gpgid = os.getpgid(gpid)
        end = time.time() + 5
        while time.time() < end:
            fxmod.run_tree(fxmod.load_run("a"))
            if gpgid in fxmod.load_run("a")["pgids"]:
                break
            time.sleep(0.2)
        self.assertIn(gpgid, fxmod.load_run("a")["pgids"])
        # The relay exits (result.json completed stays behind); the detached
        # implementer keeps running.
        self.assertTrue(self.wait_gone(relay_pid, timeout=10),
                        "relay never exited")
        k = self.fx("kill", "a", env=self.wenv("grandchild"))
        self.assertEqual(k.returncode, 0, k.stdout + k.stderr)
        self.assertIn("a killed", k.stdout)
        self.assertTrue(self.wait_gone(gpid, timeout=10),
                        "grandchild survived fx kill")
        self.assertEqual(self.run_record("a")["state"], "killed")

    def test_kill_finished_run(self):
        self.start("a", "done", "--via", "codex", "--brief", "b.md",
                   "--cd", ".")
        p = self.fx("wait", "a", env=self.wenv("done"))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        k = self.fx("kill", "a", env=self.wenv("done"))
        self.assertEqual(k.returncode, 0, k.stdout + k.stderr)
        self.assertIn("a already done", k.stdout)

    def test_evaluate_completed_race(self):
        fxmod = self.fxmod()
        rec = {"name": "a", "via": "codex", "model": None, "state": "running",
               "pid": 1, "pgid": 1, "pid_start": "x",
               "started_at": time.time(), "timeout_s": 5400, "stall_s": 900,
               "endpoint": None, "probe_fails": 0, "verdict": "",
               "ended_at": None, "limit_until": None, "pgids": []}
        fxmod.save_run(rec)
        with open(os.path.join(self.dir, ".factory", "runs", "a",
                               "result.json"), "w", encoding="utf-8") as f:
            json.dump({"status": "completed", "exitCode": 0,
                       "finalMessage": "hi", "touchedFiles": [],
                       "error": None}, f)
        calls = []
        real_tree_alive = fxmod.tree_alive

        def flapping(r, **kw):
            calls.append(1)
            return len(calls) == 1

        fxmod.tree_alive = flapping
        try:
            state, _ = fxmod.evaluate(fxmod.load_run("a"), time.time())
        finally:
            fxmod.tree_alive = real_tree_alive
        self.assertEqual(len(calls), 1,
                         "evaluate must take one liveness snapshot")
        self.assertIn(state, ("done", "running"),
                      "a completed result must never report dead on a race")

    def test_pgids_recorded_and_pruned(self):
        self.write("b.md", "# brief\n")
        p = self.start("a", "grandchild", "--via", "codex", "--brief", "b.md",
                       "--cd", ".")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue(self.wait_file(os.path.join(
            self.dir, ".factory", "runs", "a", "grandchild.pid")))
        gpid = int(open(os.path.join(
            self.dir, ".factory", "runs", "a", "grandchild.pid"),
            encoding="utf-8").read().strip())
        fxmod = self.fxmod()
        try:
            gpgid = os.getpgid(gpid)
        except OSError:
            self.fail("grandchild exited before its pgid was observed")
        tree = fxmod.run_tree(fxmod.load_run("a"))
        self.assertIn(gpid, tree)
        self.assertIn(gpgid, fxmod.load_run("a")["pgids"])
        os.kill(gpid, signal.SIGKILL)
        end = time.time() + 10
        pruned = False
        while time.time() < end:
            tree = fxmod.run_tree(fxmod.load_run("a"))
            if gpid not in tree and gpgid not in fxmod.load_run("a")["pgids"]:
                pruned = True
                break
            time.sleep(0.2)
        self.assertTrue(pruned, "grandchild pgid was not pruned")

    def test_wait_waits_for_detached_child(self):
        # Accepted limit: a relay that crashes within one poll of spawning a
        # detached child can still be missed (FAKE_RELAY_EXIT_EARLY sleeps
        # 1.5 s after writing result.json so the 0.2 s-poll waiter learns
        # the grandchild's pgid while the relay is alive).
        self.write("b.md", "# brief\n")
        p = self.start("a", "grandchild", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", env={"FAKE_RELAY_EXIT_EARLY": "1"})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue(self.wait_file(os.path.join(
            self.dir, ".factory", "runs", "a", "grandchild.pid")))
        gpid = int(open(os.path.join(
            self.dir, ".factory", "runs", "a", "grandchild.pid"),
            encoding="utf-8").read().strip())
        w = subprocess.Popen([sys.executable, FX, "wait", "a"], cwd=self.dir,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, env=self.wenv("grandchild"))
        self.addCleanup(self._reap, w)
        try:
            time.sleep(1)
            self.assertIsNone(w.poll(), "fx wait exited while a detached child lives")
            self._kill_pid(gpid)
            rc = w.wait(timeout=10)
            self.assertEqual(rc, 0, (w.stdout.read() if w.stdout else "",
                                     w.stderr.read() if w.stderr else ""))
        finally:
            self._kill_pid(gpid)

    def test_wait_tolerates_garbage_events(self):
        p = self.start("a", "done", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", env={"FAKE_RELAY_GARBAGE": "1"})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        p = self.fx("wait", "a", env=self.wenv("done"))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_wait_unknown_name(self):
        self.start("a", "done", "--via", "codex", "--brief", "b.md",
                   "--cd", ".")
        p = self.fx("wait", "a", env=self.wenv("done"))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        p = self.fx("wait", "a", "nope", ok=None, env=self.wenv("done"))
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("a done", p.stdout)
        self.assertIn("fx error: no run 'nope'", p.stderr)

    def test_multi_wait_shells(self):
        for name, mode in (("a", "done"), ("b", "dead"), ("c", "done")):
            self.start(name, mode, "--via", "codex", "--brief", "b.md",
                       "--cd", ".")
        for name in ("a", "b", "c"):
            p = self.fx("wait", name, ok=None, env=self.wenv())
            self.assertIn(self.run_record(name)["state"], ("done", "dead"))
        for shell in ("zsh", "bash"):
            if shutil.which(shell) is None:
                continue
            e = dict(self.base_env)
            p = subprocess.run(
                [shell, "-c", f"{sys.executable} {FX} wait a b c"],
                cwd=self.dir, capture_output=True, text=True, env=e)
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
            lines = p.stdout.strip().splitlines()
            self.assertEqual(len(lines), 3, p.stdout)
            for line, name in zip(lines, ("a", "b", "c")):
                self.assertTrue(line.startswith(name + " "),
                                f"{line!r} is not the {name} digest")


    def test_fmt_dur_hours(self):
        fxmod = self.fxmod()
        self.assertEqual(fxmod._fmt_dur(59), "59s")
        self.assertEqual(fxmod._fmt_dur(14 * 60), "14m")
        self.assertEqual(fxmod._fmt_dur(65 * 60), "1h05m")

    # --- state-machine edge cases (fxmod-level: sandbox blocks ps/sockets) ---
    def running_rec(self, name="a", **over):
        rec = {"name": name, "via": "codex", "model": None, "state": "running",
               "pid": 999999, "pgid": 999999, "pid_start": "x",
               "started_at": time.time(), "timeout_s": 5400, "stall_s": 900,
               "endpoint": None, "probe_fails": 0, "verdict": "",
               "ended_at": None, "limit_until": None, "pgids": []}
        rec.update(over)
        return rec

    def write_result(self, name, data):
        rd = os.path.join(self.dir, ".factory", "runs", name)
        os.makedirs(rd, exist_ok=True)
        with open(os.path.join(rd, "result.json"), "w", encoding="utf-8") as f:
            json.dump(data, f)

    # ------------------------------------------------- issue #140: stall clocks
    def test_agy_log_is_its_sign_of_life(self):
        # agy's relay never writes events.jsonl: agy.log (and stderr.txt) grow instead.
        fxmod = self.fxmod()
        fxmod.tree_alive = lambda rec, persist=True: True
        now = time.time()
        fxmod.save_run(self.running_rec(via="agy", started_at=now - 1000, stall_s=900))
        rd = os.path.join(self.dir, ".factory", "runs", "a")
        log = os.path.join(rd, "agy.log")
        with open(log, "w", encoding="utf-8") as f:
            f.write("I1231 17:20:00 running a long background test\n")
        os.utime(log, (now - 60, now - 60))
        rec = fxmod.load_run("a")
        self.assertEqual(fxmod.evaluate(rec, now, skip_progress=True), ("running", ""))
        self.assertIn(" 1m ", fxmod._run_row(rec, now)[0])
        os.utime(log, (now - 950, now - 950))
        self.assertEqual(fxmod.evaluate(rec, now, skip_progress=True),
                         ("stalled", "no event for 15m"))
        # Another relay's log never counts: only its events do.
        os.utime(log, (now, now))
        self.assertEqual(fxmod.evaluate(dict(rec, via="codex"), now, skip_progress=True)[0],
                         "stalled")

    def _slept(self, fxmod, seconds):
        """Make fxmod see `seconds` of sleep since the run's clock was recorded."""
        real = fxmod._sleep_offset()
        fxmod._sleep_offset = lambda: real + seconds

    def test_silence_clock_ignores_sleep(self):
        fxmod = self.fxmod()
        fxmod.tree_alive = lambda rec, persist=True: True
        now = time.time()
        offset = fxmod._sleep_offset()
        fxmod.save_run(self.running_rec(started_at=now - 3700, stall_s=900,
                                        clock_offset=offset))
        self._slept(fxmod, 3600)
        self.assertEqual(fxmod.evaluate(fxmod.load_run("a"), now, skip_progress=True)[0],
                         "running")
        # Awake silence still ends the run: 100 s before the sleep, 800 s after it.
        self.assertEqual(fxmod.evaluate(fxmod.load_run("a"), now + 700, skip_progress=True)[0],
                         "running")
        self.assertEqual(fxmod.evaluate(fxmod.load_run("a"), now + 801, skip_progress=True),
                         ("stalled", "no event for 15m"))
        # `fx runs` reads only: it sees the sleep without saving it.
        fxmod.save_run(self.running_rec(started_at=now - 3700, stall_s=900,
                                        clock_offset=offset))
        self.assertEqual(fxmod.evaluate(fxmod.load_run("a"), now, persist=False,
                                        skip_progress=True)[0], "running")
        self.assertNotIn("slept", fxmod.load_run("a"))

    def test_sleep_before_the_last_event_does_not_count(self):
        fxmod = self.fxmod()
        now = time.time()
        rec = {"slept": [[now - 1000, 3600]]}
        self.assertEqual(fxmod._awake_since(rec, now - 900, now), 900)
        self.assertEqual(fxmod._awake_since(rec, now - 1100, now), 1000)
        self.assertEqual(fxmod._awake_since({}, now - 900, now), 900)
        # Two sleeps with awake time between them.
        rec = {"slept": [[now - 2000, 500], [now - 100, 600]]}
        self.assertEqual(fxmod._awake_since(rec, now - 3000, now), 1900)

    def test_dark_wakes_join_into_one_sleep(self):
        fxmod = self.fxmod()
        now = time.time()
        base = fxmod._sleep_offset()
        rec = self.running_rec(started_at=now - 9000, clock_offset=base)
        fxmod.save_run(rec)
        for i in range(1, 60):
            fxmod._sleep_offset = lambda i=i: base + 90 * i
            fxmod._note_sleep(rec, now - 6000 + 100 * i, True)
        self.assertEqual(len(rec["slept"]), 1)
        self.assertEqual(rec["slept"][0][1], 90 * 59)
        self.assertEqual(fxmod.load_run("a")["slept"], rec["slept"])

    def test_clock_nudges_and_old_records_are_not_sleep(self):
        fxmod = self.fxmod()
        now = time.time()
        for rec, jump in ((self.running_rec(clock_offset=fxmod._sleep_offset()), 2),
                          (self.running_rec(clock_offset=fxmod._sleep_offset()), -500),
                          (self.running_rec(), 3600)):
            self._slept(fxmod, jump)
            fxmod._note_sleep(rec, now, False)
            self.assertFalse(rec.get("slept"), jump)

    def test_no_file_change_clock_ignores_sleep(self):
        fxmod = self.fxmod()
        fxmod.tree_alive = lambda rec, persist=True: True
        fxmod.progress_fingerprint = lambda rec: "same"
        now = time.time()
        fxmod.save_run(self.running_rec(started_at=now - 5000, stall_s=99999, timeout_s=99999,
                                        progress_s=1200, progress_fp="same", progress_at=now - 3700,
                                        clock_offset=fxmod._sleep_offset()))
        self._slept(fxmod, 3600)
        self.assertEqual(fxmod.evaluate(fxmod.load_run("a"), now)[0], "running")
        self.assertEqual(fxmod.evaluate(fxmod.load_run("a"), now + 1101),
                         ("ask", "no file change for 20m"))

    def test_run_records_its_clock(self):
        self.start("a", "busy", "--via", "codex", "--brief", "b.md", "--cd", ".")
        self.assertAlmostEqual(self.run_record("a")["clock_offset"],
                               self.fxmod()._sleep_offset(), delta=5)

    def test_the_sleep_clock_is_the_same_in_every_process(self):
        """Python 3.9 on macOS starts time.monotonic() near zero in each process."""
        fxmod = self.fxmod()
        with mock.patch.object(time, "monotonic", return_value=0.001):
            here = fxmod._sleep_offset()
        self.assertLess(here, time.time() - 1)
        code = ("import importlib.machinery as m, sys; sys.dont_write_bytecode = True; "
                "print(m.SourceFileLoader('fx_clock', sys.argv[1]).load_module()._sleep_offset())")
        for python in {sys.executable, *filter(os.path.exists, ["/usr/bin/python3"])}:
            p = subprocess.run([python, "-W", "ignore", "-c", code, FX], capture_output=True, text=True, timeout=60)
            if p.returncode and python != sys.executable:
                continue  # a stub without the developer tools
            with self.subTest(python=python):
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertAlmostEqual(float(p.stdout), here, delta=2)

    # ------------------------------------------------- issue #140: limit reset
    def test_limit_reset_time(self):
        fxmod = self.fxmod()
        at = lambda *t: time.mktime(t + (0,) * (6 - len(t)) + (0, 0, -1))
        said = at(2026, 12, 31, 15, 16)
        codex = ("You\u2019ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), "
                 "visit https://chatgpt.com/settings/usage to purchase more credits or try again at ")
        for text, want in (
                (codex + "3:29 PM.", at(2026, 12, 31, 15, 30)),
                (codex + "1:31 AM.", None),  # Codex names the date of any other day: this one is over
                (codex + "3:16 PM.", at(2026, 12, 31, 15, 17)),
                (codex + "Dec 30th, 2026 4:20 PM.", None),
                ("usage limit reached, resets 9am", at(2027, 1, 1, 9, 1)),
                ("usage limit reached, resets in 0s", None),
                (f"usage limit reached, resets in {'9' * 400}s", None),
                ("usage limit reached, resets 9am (Mars/Base)", None),
                ("usage limit reached, resets 9am PST", None),
                (codex + "Jan 3rd, 2027 4:20 PM.", at(2027, 1, 3, 16, 21)),
                ("error: Individual quota reached. Please upgrade your subscription to increase "
                 "your limits. Resets in 54m23s. (response may be truncated)", said + 54 * 60 + 23),
                ("usage limit reached; try again in 2 days 3 hours 5 minutes.",
                 said + 2 * 86400 + 3 * 3600 + 300),
                ("usage limit reached, resets 5pm", at(2026, 12, 31, 17, 1)),
                ("You've hit your usage limit. Upgrade or try again later.", None),
                ("usage limit; try again at 25:99 PM", None),
                ("usage limit; try again at Foo 3rd, 2027 4:20 PM", None),
                ("quota resets in 400 days", None)):
            with self.subTest(text=text[-40:]):
                self.assertEqual(fxmod._limit_reset(text, said), want)
        utc = lambda *t: calendar.timegm(t + (0,))
        said = utc(2026, 12, 31, 13, 16)  # 8:16 in New York; the same answers in every local time zone
        for text, want in (("resets at 11:45 PM UTC", utc(2026, 12, 31, 23, 46)),
                           ("resets 1pm (UTC)", utc(2027, 1, 1, 13, 1)),
                           ("resets 9am (America/New_York)", utc(2026, 12, 31, 14, 1))):
            with self.subTest(text=text):
                self.assertEqual(fxmod._limit_reset("usage limit reached, " + text, said), want)

    def test_a_limit_can_be_lifted_early(self):
        """Credits bought after a limit: one run may ignore it, and its success frees the lane."""
        fxmod = self.fxmod()
        now = time.time()
        fxmod.save_run(self.running_rec("old", via="codex", state="limit", started_at=now - 900,
                                        ended_at=now - 600, limit_until=now + 86400 * 6))
        args = ("--via", "codex", "--brief", "b.md", "--cd", ".")
        self.write("b.md", "# brief\n")
        p = self.fx("run", "a", *args, ok=None, env=self.wenv("done"))
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("--ignore-limit", p.stderr)
        self.assertIsNotNone(fxmod.active_limit("codex"))
        p = self.start("a", "done", *args, "--ignore-limit")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.fx("wait", "a", ok=None, env=self.wenv("done")).returncode, 0)
        self.assertIsNone(fxmod.active_limit("codex"))

    def test_limit_cooldown_uses_the_reported_reset(self):
        fxmod = self.fxmod()
        fxmod.kill_tree = lambda rec: None
        fxmod.save_run(self.running_rec(via="agy"))
        err = os.path.join(self.dir, ".factory", "runs", "a", "stderr.txt")
        with open(err, "w", encoding="utf-8") as f:
            f.write("error: Individual quota reached. Resets in 3h10m.\n")
        said = os.path.getmtime(err)
        state, verdict = fxmod.evaluate(fxmod.load_run("a"), time.time())
        self.assertEqual(state, "limit")
        rec = fxmod.finish(fxmod.load_run("a"), state, verdict)
        self.assertAlmostEqual(rec["limit_until"], said + 3 * 3600 + 600, delta=2)
        # No reset time in the message: the configured cooldown.
        fxmod.save_run(self.running_rec("b", via="agy"))
        with open(os.path.join(self.dir, ".factory", "runs", "b", "stderr.txt"), "w",
                  encoding="utf-8") as f:
            f.write("quota reached\n")
        rec = fxmod.finish(fxmod.load_run("b"), "limit", "usage limit: quota reached")
        self.assertAlmostEqual(rec["limit_until"], rec["ended_at"] + 3600, delta=2)

    def test_limit_on_another_day_names_the_date(self):
        until = time.time() + 3 * 86400
        self.write(".factory/runs/old/run.json", json.dumps(
            {"name": "old", "via": "codex", "model": None, "state": "limit", "limit_until": until}))
        self.write("b.md", "# brief\n")
        p = self.fx("run", "a", "--via", "codex", "--brief", "b.md", "--cd", ".",
                    ok=None, env=self.relay_env("busy"))
        self.assertIn("until " + time.strftime("%Y-%m-%d %H:%M", time.localtime(until)),
                      p.stdout + p.stderr)

    def test_timeout_arm_only_while_tree_alive(self):
        fxmod = self.fxmod()
        fxmod.process_table = lambda: []  # readable table, empty tree
        # Ended run past its timeout with a limit signal → limit, not timeout.
        fxmod.save_run(self.running_rec(started_at=time.time() - 7200, timeout_s=60))
        self.write_result("a", {"status": "failed", "exitCode": 1,
                                "error": "usage limit exceeded"})
        self.assertEqual(fxmod.evaluate(fxmod.load_run("a"), time.time())[0], "limit")
        # Ended run past its timeout with no result → dead, not timeout.
        os.remove(os.path.join(self.dir, ".factory", "runs", "a", "result.json"))
        fxmod.save_run(self.running_rec(started_at=time.time() - 7200, timeout_s=60))
        self.assertEqual(fxmod.evaluate(fxmod.load_run("a"), time.time())[0], "dead")

    def test_finish_never_overwrites_terminal(self):
        fxmod = self.fxmod()
        fxmod.save_run(self.running_rec(state="limit", verdict="usage limit: x",
                                        ended_at=time.time(),
                                        limit_until=time.time() + 600))
        out = fxmod.finish(fxmod.load_run("a"), "dead", "exited without result.json")
        self.assertEqual(out["state"], "limit")
        self.assertEqual(out["verdict"], "usage limit: x")
        self.assertEqual(fxmod.load_run("a")["state"], "limit")

    def test_kill_marks_killed_before_kill_tree(self):
        fxmod = self.fxmod()
        fxmod.process_table = lambda: []  # readable table, empty tree
        fxmod.save_run(self.running_rec())
        seen = {}
        real_kill = fxmod.kill_tree
        fxmod.kill_tree = lambda r: seen.setdefault("disk", fxmod.load_run("a").get("state"))
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                code = fxmod.cmd_kill(types.SimpleNamespace(names=["a"]))
        finally:
            fxmod.kill_tree = real_kill
        self.assertEqual(code, 0)
        self.assertIn("a killed", buf.getvalue())
        self.assertEqual(seen.get("disk"), "killed")
        self.assertEqual(fxmod.load_run("a")["state"], "killed")

    def test_wait_adopts_fresh_terminal_without_reevaluating(self):
        fxmod = self.fxmod()
        fxmod.save_run(self.running_rec())
        self.write_result("a", {"status": "completed", "exitCode": 0,
                                "finalMessage": "hi", "touchedFiles": [],
                                "error": None})
        real_load = fxmod.load_run
        calls = []

        def flaky(name):
            r = real_load(name)
            calls.append(1)
            if len(calls) > 1:
                r = dict(r)
                r.update(state="done", verdict="", ended_at=time.time())
            return r

        def boom(rec, now):
            raise AssertionError("cmd_wait must not re-evaluate a stored terminal state")

        fxmod.load_run = flaky
        fxmod.evaluate = boom
        old_poll = os.environ.get("FX_WAIT_POLL")
        os.environ["FX_WAIT_POLL"] = "0.01"
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                code = fxmod.cmd_wait(types.SimpleNamespace(
                    names=["a"], auto=False, check=None))
        finally:
            os.environ.pop("FX_WAIT_POLL", None)
            if old_poll is not None:
                os.environ["FX_WAIT_POLL"] = old_poll
            fxmod.load_run = real_load
        self.assertEqual(code, 0)
        self.assertRegex(buf.getvalue().strip(), r"^a done [\dhms]+ · ")

    def test_completed_lingering_tree_waits_then_dones(self):
        fxmod = self.fxmod()
        fxmod.save_run(self.running_rec(started_at=time.time() - 100, stall_s=1))
        self.write_result("a", {"status": "completed", "exitCode": 0,
                                "finalMessage": "hi", "touchedFiles": [],
                                "error": None})
        fxmod.tree_alive = lambda r, **kw: True
        old_linger = os.environ.get("FX_LINGER")
        os.environ["FX_LINGER"] = "1"
        try:
            state, _ = fxmod.evaluate(fxmod.load_run("a"), time.time())
            self.assertEqual(state, "running")  # grace not elapsed; never stalled
            rp = os.path.join(self.dir, ".factory", "runs", "a", "result.json")
            old = time.time() - 5
            os.utime(rp, (old, old))
            kills = []
            real_kill = fxmod.kill_tree
            fxmod.kill_tree = lambda r: kills.append(1)
            try:
                state, verdict = fxmod.evaluate(fxmod.load_run("a"), time.time())
            finally:
                fxmod.kill_tree = real_kill
            self.assertEqual(state, "done")
            self.assertEqual(verdict, "done; stopped lingering processes")
            fxmod.kill_tree = lambda r: kills.append(1)
            try:
                out = fxmod.finish(fxmod.load_run("a"), state, verdict)
            finally:
                fxmod.kill_tree = real_kill
            self.assertEqual(out["state"], "done")
            self.assertEqual(kills, [1])
        finally:
            os.environ.pop("FX_LINGER", None)
            if old_linger is not None:
                os.environ["FX_LINGER"] = old_linger

    def test_runs_writes_back_done_and_dead(self):
        fxmod = self.fxmod()
        fxmod.process_table = lambda: []  # readable table, empty tree
        fxmod.save_run(self.running_rec("a"))
        self.write_result("a", {"status": "completed", "exitCode": 0,
                                "finalMessage": "hi", "touchedFiles": [],
                                "error": None})
        _, state = fxmod._run_row(fxmod.load_run("a"), time.time(), {})
        self.assertEqual(state, "done")
        self.assertEqual(fxmod.load_run("a")["state"], "done")
        fxmod.save_run(self.running_rec("b"))
        self.write_result("b", {"status": "failed", "exitCode": 1, "error": "boom"})
        _, state = fxmod._run_row(fxmod.load_run("b"), time.time(), {})
        self.assertEqual(state, "dead")
        self.assertEqual(fxmod.load_run("b")["state"], "dead")

    def test_runs_probes_each_endpoint_once_with_short_timeout(self):
        fxmod = self.fxmod()
        for name in ("a", "b"):
            fxmod.save_run(self.running_rec(name, endpoint="127.0.0.1:9"))
            rd = os.path.join(self.dir, ".factory", "runs", name)
            with open(os.path.join(rd, "events.jsonl"), "w", encoding="utf-8") as f:
                f.write('{"type": "progress", "message": "working"}\n')
        fxmod.tree_alive = lambda r, **kw: True
        calls = []
        real_probe = fxmod.probe

        def counting(ep, timeout=3.0):
            calls.append((ep, timeout))
            return False

        fxmod.probe = counting
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                fxmod.cmd_runs(types.SimpleNamespace(name=None, all=True))
        finally:
            fxmod.probe = real_probe
        self.assertEqual(len(calls), 1, calls)
        self.assertEqual(calls[0][1], 1.0)
        self.assertEqual(len(buf.getvalue().strip().splitlines()), 2)


    def test_unknown_process_table_never_reports_dead(self):
        fxmod = self.fxmod()
        fxmod.process_table = lambda: None  # ps unreadable
        # Completed result + unknown tree → done (trust the file, no kill).
        fxmod.save_run(self.running_rec())
        self.write_result("a", {"status": "completed", "exitCode": 0,
                                "finalMessage": "hi", "touchedFiles": [],
                                "error": None})
        self.assertEqual(fxmod.evaluate(fxmod.load_run("a"), time.time()),
                         ("done", ""))
        # Failed result + unknown tree → running, never dead.
        fxmod.save_run(self.running_rec())
        self.write_result("a", {"status": "failed", "exitCode": 1,
                                "error": "boom"})
        rd = os.path.join(self.dir, ".factory", "runs", "a")
        with open(os.path.join(rd, "events.jsonl"), "w", encoding="utf-8") as f:
            f.write('{"type": "progress", "message": "working"}\n')
        self.assertEqual(fxmod.evaluate(fxmod.load_run("a"), time.time()),
                         ("running", ""))
        # fx kill refuses instead of killing blind, record unchanged.
        with self.assertRaises(fxmod.FxError) as ctx:
            fxmod.cmd_kill(types.SimpleNamespace(names=["a"]))
        self.assertIn("cannot read the process table", str(ctx.exception))
        self.assertEqual(fxmod.load_run("a")["state"], "running")

    def test_finish_keeps_kill_that_lands_during_kill_tree(self):
        fxmod = self.fxmod()
        fxmod.process_table = lambda: []  # readable table, empty tree
        fxmod.save_run(self.running_rec())
        rec = fxmod.load_run("a")

        def killer(r):
            killed = fxmod.load_run("a")
            killed.update(state="killed", verdict="killed by fx kill",
                          ended_at=time.time())
            fxmod.save_run(killed)

        real_kill = fxmod.kill_tree
        fxmod.kill_tree = killer
        try:
            out = fxmod.finish(rec, "stalled", "no event for 900s")
        finally:
            fxmod.kill_tree = real_kill
        self.assertEqual(out["state"], "killed")
        self.assertEqual(fxmod.load_run("a")["state"], "killed")

    def test_stale_saves_do_not_resurrect_a_killed_record(self):
        fxmod = self.fxmod()
        fxmod.process_table = lambda: []  # readable table, empty tree
        stale = self.running_rec(pgids=[12345], endpoint="127.0.0.1:9")
        fxmod.save_run(dict(stale))
        killed = fxmod.load_run("a")
        killed.update(state="killed", verdict="killed by fx kill",
                      ended_at=time.time())
        fxmod.save_run(killed)
        # A pgid prune computed from a stale copy must not save it back.
        fxmod.run_tree(dict(stale))
        self.assertEqual(fxmod.load_run("a")["state"], "killed")
        # A probe miss computed from a stale copy must not save it back.
        fxmod.tree_alive = lambda r, **kw: True
        fxmod.probe = lambda ep, timeout=3.0: False
        rd = os.path.join(self.dir, ".factory", "runs", "a")
        with open(os.path.join(rd, "events.jsonl"), "w", encoding="utf-8") as f:
            f.write('{"type": "progress", "message": "working"}\n')
        fxmod.evaluate(dict(stale), time.time())
        self.assertEqual(fxmod.load_run("a")["state"], "killed")

    def test_runs_does_not_persist_probe_fails(self):
        # The run stays alive with a refusing endpoint; two `fx runs` calls
        # must leave probe_fails at 0. A persisting evaluate stores 1, which
        # proves this test actually reaches the probe.
        fxmod = self.fxmod()
        fxmod.tree_alive = lambda r, **kw: True
        fxmod.probe = lambda ep, timeout=3.0: False
        fxmod.save_run(self.running_rec(endpoint="127.0.0.1:9"))
        rd = os.path.join(self.dir, ".factory", "runs", "a")
        with open(os.path.join(rd, "events.jsonl"), "w", encoding="utf-8") as f:
            f.write('{"type": "progress", "message": "working"}\n')
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            fxmod.cmd_runs(types.SimpleNamespace(name=None, all=False))
            fxmod.cmd_runs(types.SimpleNamespace(name=None, all=False))
        self.assertIn("running", buf.getvalue())
        self.assertEqual(fxmod.load_run("a").get("probe_fails"), 0)
        fxmod.evaluate(fxmod.load_run("a"), time.time(), persist=True)
        self.assertEqual(fxmod.load_run("a").get("probe_fails"), 1)


    def test_finish_marks_kill_skipped_when_ps_unreadable(self):
        fxmod = self.fxmod()
        fxmod.process_table = lambda: None  # ps unreadable
        fxmod.save_run(self.running_rec(started_at=time.time() - 100, stall_s=1))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            out = fxmod.finish(fxmod.load_run("a"), "stalled", "no event for 1s")
        self.assertEqual(out["state"], "stalled")
        self.assertTrue(out.get("kill_skipped"))
        self.assertTrue(fxmod.load_run("a").get("kill_skipped"))
        line = fxmod.digest(fxmod.load_run("a"))
        self.assertIn("NOT killed (ps unreadable)", line)
        self.assertIn("run fx kill a before rerouting", line)

    def test_kill_marks_kill_skipped_when_ps_blips_mid_kill(self):
        fxmod = self.fxmod()
        fxmod.save_run(self.running_rec(pid=100, pgid=100, pgids=[100],
                                        pid_start="t0"))
        calls = []

        def pt():
            calls.append(1)
            return [(100, 1, 100, "S")] if len(calls) <= 2 else None

        fxmod.process_table = pt
        fxmod.pid_start = lambda pid: "t0"
        sent = []
        real_kill = os.kill
        fxmod.os.kill = lambda pid, sig: sent.append((pid, sig))
        old_grace = os.environ.get("FX_KILL_GRACE")
        os.environ["FX_KILL_GRACE"] = "0"
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                with self.assertRaises(fxmod.FxError) as ctx:
                    fxmod.cmd_kill(types.SimpleNamespace(names=["a"]))
            self.assertIn("cannot read the process table", str(ctx.exception))
            rec = fxmod.load_run("a")
            self.assertEqual(rec["state"], "killed")
            self.assertTrue(rec.get("kill_skipped"))
            self.assertEqual(sent, [])
            # After ps recovers, a retried fx kill reaches the tree.
            fxmod.process_table = lambda: [(100, 1, 100, "S")]
            with contextlib.redirect_stdout(buf):
                code = fxmod.cmd_kill(types.SimpleNamespace(names=["a"]))
            self.assertEqual(code, 0)
            self.assertIn("a killed", buf.getvalue())
            self.assertIn((100, signal.SIGTERM), sent)
            self.assertNotIn("kill_skipped", fxmod.load_run("a"))
        finally:
            fxmod.os.kill = real_kill
            if old_grace is None:
                os.environ.pop("FX_KILL_GRACE", None)
            else:
                os.environ["FX_KILL_GRACE"] = old_grace

    def test_digest_done_with_kill_skipped_warns(self):
        fxmod = self.fxmod()
        now = time.time()
        fxmod.save_run(self.running_rec(started_at=now - 60, state="done",
                                        verdict="", ended_at=now,
                                        kill_skipped=True))
        self.write_result("a", {"status": "completed", "exitCode": 0,
                                "finalMessage": "hi", "touchedFiles": [],
                                "error": None})
        line = fxmod.digest(fxmod.load_run("a"))
        self.assertIn("lingering processes NOT stopped (ps unreadable)", line)
        self.assertIn("run fx kill a", line)
        self.assertEqual(fxmod.WAIT_EXIT.get("done"), 0)

    def test_kill_retries_kill_skipped_record(self):
        fxmod = self.fxmod()
        fxmod.process_table = lambda: []  # readable table, empty tree
        fxmod.save_run(self.running_rec(state="stalled",
                                        verdict="no event for 900s",
                                        ended_at=time.time(),
                                        kill_skipped=True, pgids=[]))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = fxmod.cmd_kill(types.SimpleNamespace(names=["a"]))
        self.assertEqual(code, 0)
        self.assertIn("a killed", buf.getvalue())
        rec = fxmod.load_run("a")
        self.assertNotIn("kill_skipped", rec)

    def test_run_tree_keeps_learned_pgids_for_sigkill(self):
        fxmod = self.fxmod()
        fxmod.save_run(self.running_rec(pid=100, pgid=100, pgids=[100],
                                        pid_start="t0"))
        rec = fxmod.load_run("a")
        # Relay 100 with a child 150 and grandchild 201 in another group.
        fxmod.process_table = lambda: [(100, 1, 100, "S"),
                                       (150, 100, 200, "S"),
                                       (201, 150, 200, "S")]
        fxmod.pid_start = lambda pid: "t0" if pid == 100 else None
        self.assertIn(201, fxmod.run_tree(rec))
        self.assertEqual(sorted(rec["pgids"]), [100, 200])
        # Relay and middle die (TERM got them); the grandchild survives and
        # traps SIGTERM. The SIGKILL pass must still reach it.
        fxmod.process_table = lambda: [(201, 1, 200, "S")]
        fxmod.pid_start = lambda pid: None
        sent = []
        real_kill = os.kill
        fxmod.os.kill = lambda pid, sig: sent.append((pid, sig))
        old_grace = os.environ.get("FX_KILL_GRACE")
        os.environ["FX_KILL_GRACE"] = "0"
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                fxmod.kill_tree(rec)
        finally:
            fxmod.os.kill = real_kill
            if old_grace is None:
                os.environ.pop("FX_KILL_GRACE", None)
            else:
                os.environ["FX_KILL_GRACE"] = old_grace
        self.assertIn((201, signal.SIGTERM), sent)
        self.assertIn((201, signal.SIGKILL), sent)

    def test_second_finish_adopts_first_claim(self):
        fxmod = self.fxmod()
        fxmod.process_table = lambda: None  # ps unreadable: kill is skipped
        fxmod.save_run(self.running_rec())
        out1 = fxmod.finish(fxmod.load_run("a"), "stalled", "no event for 900s")
        self.assertEqual(out1["state"], "stalled")
        out2 = fxmod.finish(fxmod.load_run("a"), "dead",
                            "exited without result.json")
        self.assertEqual(out2["state"], "stalled")
        self.assertEqual(out2["verdict"], "no event for 900s")
        self.assertEqual(fxmod.load_run("a")["state"], "stalled")

    def test_runs_linger_row_kills_nothing(self):
        fxmod = self.fxmod()
        fxmod.save_run(self.running_rec())
        self.write_result("a", {"status": "completed", "exitCode": 0,
                                "finalMessage": "hi", "touchedFiles": [],
                                "error": None})
        rp = os.path.join(self.dir, ".factory", "runs", "a", "result.json")
        old = time.time() - 5
        os.utime(rp, (old, old))
        fxmod.tree_alive = lambda r, **kw: True

        def boom(r):
            raise AssertionError("fx runs must never kill")

        fxmod.kill_tree = boom
        old_linger = os.environ.get("FX_LINGER")
        os.environ["FX_LINGER"] = "1"
        try:
            row, state = fxmod._run_row(fxmod.load_run("a"), time.time(), {})
        finally:
            if old_linger is None:
                os.environ.pop("FX_LINGER", None)
            else:
                os.environ["FX_LINGER"] = old_linger
        self.assertEqual(state, "done")
        self.assertIn("done", row)
        self.assertEqual(fxmod.load_run("a")["state"], "running")

    def test_digest_format(self):
        fxmod = self.fxmod()
        fxmod.process_table = lambda: []  # readable table, empty tree
        now = time.time()
        fxmod.save_run(self.running_rec(started_at=now - 14 * 60, state="done",
                                        verdict="", ended_at=now))
        self.write_result("a", {"status": "completed", "exitCode": 0,
                                "finalMessage": "Implemented the thing",
                                "touchedFiles": ["f"], "error": None})
        line = fxmod.digest(fxmod.load_run("a"))
        self.assertTrue(line.startswith("a done 14m · "), line)
        self.assertNotIn("done:", line)
        fxmod.save_run(self.running_rec("b", started_at=now - 65 * 60,
                                        state="done", verdict="",
                                        ended_at=now))
        self.write_result("b", {"status": "completed", "exitCode": 0,
                                "finalMessage": "hi", "touchedFiles": [],
                                "error": None})
        self.assertIn("1h05m", fxmod.digest(fxmod.load_run("b")))
        fxmod.save_run(self.running_rec("c", started_at=now - 3, state="dead",
                                        verdict="exited without result.json",
                                        ended_at=now))
        self.assertEqual(fxmod.digest(fxmod.load_run("c")),
                         "c dead 3s · exited without result.json")


    def test_evaluate_unknown_liveness_uses_file_and_clock_rules(self):
        fxmod = self.fxmod()
        fxmod.process_table = lambda: None  # ps unreadable
        completed = {"status": "completed", "exitCode": 0, "finalMessage": "hi",
                     "touchedFiles": [], "error": None}
        # Completed result ends the wait even with an unknown tree.
        fxmod.save_run(self.running_rec())
        self.write_result("a", completed)
        self.assertEqual(fxmod.evaluate(fxmod.load_run("a"), time.time()),
                         ("done", ""))
        # A long-expired timeout ends the wait; it is never dead.
        rp = os.path.join(self.dir, ".factory", "runs", "a", "result.json")
        if os.path.exists(rp):
            os.remove(rp)
        fxmod.save_run(self.running_rec(started_at=time.time() - 27 * 3600,
                                        timeout_s=60))
        state, _ = fxmod.evaluate(fxmod.load_run("a"), time.time())
        self.assertEqual(state, "timeout")
        # Quiet events trip the stall rule without any liveness.
        fxmod.save_run(self.running_rec(started_at=time.time() - 100, stall_s=1))
        state, _ = fxmod.evaluate(fxmod.load_run("a"), time.time())
        self.assertEqual(state, "stalled")
        # A failed result with fresh events is neither dead nor done.
        fxmod.save_run(self.running_rec())
        self.write_result("a", {"status": "failed", "exitCode": 1, "error": "boom"})
        rd = os.path.join(self.dir, ".factory", "runs", "a")
        with open(os.path.join(rd, "events.jsonl"), "w", encoding="utf-8") as f:
            f.write('{"type": "progress", "message": "working"}\n')
        self.assertEqual(fxmod.evaluate(fxmod.load_run("a"), time.time()),
                         ("running", ""))

    def test_wait_ends_with_unknown_process_table(self):
        # FX_PS=false makes the process table unreadable, so every subtest runs
        # with an unknown tree; fx wait must still end with the file/clock verdict.
        cases = [
            ("done", {"status": "completed", "exitCode": 0, "finalMessage": "hi",
                      "touchedFiles": [], "error": None},
             {}, 0, False),
            ("tout", None, {"started_at": time.time() - 27 * 3600,
                            "timeout_s": 60}, 4, True),
            ("stall", None, {"started_at": time.time() - 100, "stall_s": 1},
             3, True),
        ]
        for name, result, over, code, skipped in cases:
            with self.subTest(name=name):
                fxmod_h = self.fxmod()
                fxmod_h.save_run(self.running_rec(name, **over))
                if result is not None:
                    self.write_result(name, result)
                env = dict(self.base_env, FX_WAIT_POLL="0.2", FX_PS="false",
                           FX_RELAY_CMD="%s %s" % (sys.executable, RELAY),
                           FAKE_RELAY_MODE="busy")
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    p = self.fx("wait", name, ok=None, env=env)
                self.assertEqual(p.returncode, code, p.stdout + p.stderr)
                rec = self.run_record(name)
                self.assertEqual(rec.get("kill_skipped", False), skipped)
                if skipped:
                    self.assertIn("NOT killed", p.stdout)


class RunsRouteTest(RunsBase):
    """Task 3: `fx runs` table/detail and fleet lanes in `fx route`."""
    FAKE_GH = os.path.join(ROOT, "tests", "fake_gh.py")
    WENV = {"FX_WAIT_POLL": "0.2", "FX_TIMEOUT_GRACE": "0", "FX_KILL_GRACE": "1"}

    def fxmod(self):
        loader = importlib.machinery.SourceFileLoader("fxmod_task3", FX)
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod._factory_dir[:] = [os.path.join(self.dir, ".factory")]
        return mod

    def gh_env(self):
        return {"FX_GH": self.FAKE_GH,
                "FAKE_GH_STATE": os.path.join(self.dir, "gh.json")}

    def add_issue(self, n, labels=()):
        state = os.path.join(self.dir, "gh.json")
        s = json.load(open(state)) if os.path.exists(state) else {}
        s.setdefault("issues", {})
        s["issues"][str(n)] = dict(number=n, id=1000 + n, title=f"bug {n}",
                                   body="", labels=list(labels), state="OPEN",
                                   html_url=f"https://github.com/acme/app/issues/{n}")
        json.dump(s, open(state, "w"))

    def set_record(self, name, **fields):
        p = os.path.join(self.dir, ".factory", "runs", name, "run.json")
        rec = json.load(open(p, encoding="utf-8"))
        rec.update(fields)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(rec, f)
        return rec

    # ------------------------------------------------------------------ runs
    def test_runs_table(self):
        self.start("a", "done", "--via", "codex", "--brief", "b.md", "--cd", ".")
        self.start("b", "busy", "--via", "codex", "--brief", "b.md", "--cd", ".")
        self.start("c", "silent", "--via", "codex", "--brief", "b.md",
                   "--cd", ".", "--stall", "1s")
        p = self.fx("wait", "a", ok=None, env=self.WENV)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        time.sleep(2)  # c's 1s stall trips while b keeps emitting events
        p = self.fx("runs")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        rows = {}
        for line in p.stdout.strip().splitlines():
            rows[line.split()[0]] = line
        self.assertEqual(set(rows), {"a", "b", "c"}, p.stdout)
        self.assertIn("done", rows["a"])
        self.assertIn("running", rows["b"])
        self.assertIn("stalled", rows["c"])
        for line in rows.values():
            # name · via/model · age · last event · ev/10m · state · endpoint
            self.assertGreaterEqual(len(line.split()), 7, line)
        self.assertNotIn("⚠️", rows["b"])
        fxmod = self.fxmod()
        self.assertTrue(fxmod.tree_alive(fxmod.load_run("c")),
                        "fx runs killed a stalled run")
        # A running run older than 30 min gets the check mark.
        self.set_record("b", started_at=time.time() - 31 * 60)
        rows = {line.split()[0]: line
                for line in self.fx("runs").stdout.strip().splitlines()}
        self.assertIn("⚠️ check", rows["b"])
        # A run ended 25 h ago is hidden unless --all.
        self.set_record("a", ended_at=time.time() - 25 * 3600)
        names = [line.split()[0]
                 for line in self.fx("runs").stdout.strip().splitlines()]
        self.assertNotIn("a", names)
        names = [line.split()[0]
                 for line in self.fx("runs", "--all").stdout.strip().splitlines()]
        self.assertIn("a", names)

    def test_runs_detail(self):
        self.start("a", "busy", "--via", "codex", "--brief", "b.md", "--cd", ".")
        time.sleep(3)  # start + ~5 progress events
        p = self.fx("runs", "a")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        lines = p.stdout.strip().splitlines()
        self.assertTrue(lines[0].startswith("a "), lines[0])
        self.assertIn("running", lines[0])
        events = lines[1:]
        self.assertEqual(len(events), 5, p.stdout)
        for line in events:
            self.assertRegex(line, r"^[^:]+: .{1,100}$", line)

    # ------------------------------------------------------------------ route
    def test_route_fleet_default(self):
        p = self.fx("route", "--fleet", "--for", "build")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(p.stdout.strip(),
                         "via=muse model=muse-spark-1.3 effort=high")
        p = self.fx("route", "--fleet", "--for", "review")
        self.assertEqual(p.stdout.strip(),
                         "via=muse model=muse-spark-1.3 effort=high")
        p = self.fx("route", "--fleet", "--for", "qa")
        self.assertEqual(p.stdout.strip(),
                         "via=opencode model=ollama-cloud/glm-5.3-flash variant=high")

    def test_route_fallback(self):
        p = self.fx("route", "--fallback", "muse", "--effort", "high",
                    "--for", "build")
        self.assertEqual(p.stdout.strip(),
                         "via=muse model=muse-spark-1.3 effort=xhigh")
        p = self.fx("route", "--fallback", "muse", "--effort", "xhigh",
                    "--for", "build")
        self.assertEqual(p.stdout.strip(),
                         "via=muse model=muse-spark-1.3 effort=high")
        p = self.fx("route", "--fleet", "--for", "review",
                    "--not", "muse:muse-spark-1.3", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("no fallback lane", p.stdout)
        p = self.fx("route", "--fleet", "--for", "review", "--not", "codex")
        self.assertEqual(p.stdout.strip(),
                         "via=muse model=muse-spark-1.3 effort=high")
        p = self.fx("route", "--fallback", "opencode",
                    "--model", "ollama-cloud/glm-5.3-flash", "--for", "qa")
        self.assertEqual(p.stdout.strip(),
                         "via=opencode model=ollama-cloud/minimax-m3.1-flash variant=high")
        p = self.fx("route", "--fallback", "opencode",
                    "--model", "ollama-cloud/minimax-m3.1-flash", "--for", "qa")
        self.assertEqual(p.stdout.strip(),
                         "via=opencode model=ollama-cloud/deepseek-v4.1-flash variant=high")
        p = self.fx("route", "--fallback", "opencode",
                    "--model", "ollama-cloud/deepseek-v4.1-flash", "--for", "qa")
        self.assertEqual(p.stdout.strip(),
                         "via=opencode model=ollama-cloud/glm-5.3-flash variant=high")

    def test_route_skips_limited(self):
        self.write(".factory/runs/old/run.json", json.dumps({
            "name": "old", "via": "muse", "model": "muse-spark-1.3",
            "effort": "high", "state": "limit", "verdict": "usage limit: x",
            "pid": 1, "pgid": 1, "pid_start": "x",
            "started_at": time.time() - 60, "timeout_s": 5400, "stall_s": 900,
            "endpoint": None, "probe_fails": 0, "ended_at": time.time(),
            "limit_until": time.time() + 600, "pgids": []}))
        p = self.fx("route", "--fallback", "muse", "--effort", "high",
                    "--for", "build", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("no fallback lane", p.stdout)

    def test_fallback_excludes_matched_lane(self):
        self.write(".factory/fleet.json", json.dumps(
            {"build": [{"via": "codex", "model": "gpt-9", "effort": "high"}]}))
        p = self.fx("route", "--fallback", "codex", "--effort", "high",
                    "--for", "build", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("no fallback lane", p.stdout)

    def test_route_fleet_file(self):
        self.write(".factory/fleet.json", json.dumps(
            {"build": [{"via": "codex", "model": "gpt-9", "effort": "high"}]}))
        p = self.fx("route", "--fleet", "--for", "build")
        self.assertEqual(p.stdout.strip(), "via=codex model=gpt-9 effort=high")
        self.write(".factory/fleet.json", '{"build": "nope"}')
        p = self.fx("route", "--fleet", "--for", "build", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)

    def test_route_issue_unchanged(self):
        env = self.gh_env()
        self.add_issue(5)
        p = self.fx("route", "5", env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("agent=software-factory:implementer model=sonnet "
                      "kind=feature attempt=1", p.stdout)
        p = self.fx("route", env=env, ok=None)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)


class ProgressTest(RunsBase):
    """Task 1: `fx wait` ends or surfaces runs that talk but make no
    progress (attended ask vs unattended --auto kill), plus the 30-minute
    check-in. Short clocks via --progress/--settle and FX_WAIT_POLL=0.2."""

    def setUp(self):
        super().setUp()
        # A committed HEAD: the progress fingerprint needs one (a repo with
        # no commits reads as unknown, never as "no change").
        subprocess.run(["git", "config", "user.email", "t@t"], cwd=self.dir, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=self.dir, check=True)
        self.write("seed.txt", "seed\n")
        subprocess.run(["git", "add", "-A"], cwd=self.dir, check=True)
        subprocess.run(["git", "commit", "-qm", "seed"], cwd=self.dir, check=True)

    def wenv(self, extra=None):
        e = {"FX_WAIT_POLL": "0.2", "FX_TIMEOUT_GRACE": "0",
             "FX_KILL_GRACE": "1"}
        if extra:
            e.update(extra)
        return e

    def fxmod(self):
        loader = importlib.machinery.SourceFileLoader("fxmod_progress", FX)
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod._factory_dir[:] = [os.path.join(self.dir, ".factory")]
        return mod

    def bg_wait(self, name, *args, env=None):
        e = dict(self.base_env)
        e.update(self.wenv(env))
        return subprocess.Popen([sys.executable, FX, "wait", name, *args],
                                cwd=self.dir, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, env=e)

    def relay_alive(self, name):
        """True while the relay pid is still a live process (os.kill probe:
        no `ps` needed, so it holds even where the process table is unreadable)."""
        pid_file = os.path.join(self.dir, ".factory", "runs", name, "relay.pid")
        self.assertTrue(self.wait_file(pid_file), "relay never wrote relay.pid")
        with open(pid_file, encoding="utf-8") as f:
            pid = int(f.read().strip())
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def settle(self, proc, timeout=30):
        """Wait for a background `fx wait`; kill it on timeout (a hang is a
        failure, not a result). Returns (returncode, stdout)."""
        try:
            out, _ = proc.communicate(timeout=timeout)
            return proc.returncode, out
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            self.fail("background fx wait hung")

    def test_no_progress_auto_kills(self):
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--progress", "2s", "--settle", "90m")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        p = self.fx("wait", "a", "--auto", ok=None, env=self.wenv())
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("no file change for 2s", p.stdout)
        rec = self.run_record("a")
        self.assertEqual(rec["state"], "stalled")
        self.assertEqual(self.fxmod().run_tree(rec), set())

    def test_no_progress_attended_asks(self):
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--progress", "2s", "--settle", "90m")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        p = self.fx("wait", "a", ok=None, env=self.wenv())
        self.assertEqual(p.returncode, 8, p.stdout + p.stderr)
        self.assertIn("no file change for 2s", p.stdout)
        lines = p.stdout.splitlines()
        head = next(i for i, l in enumerate(lines) if l.startswith("events (last "))
        tail = next(i for i, l in enumerate(lines) if l.startswith("tree "))
        shown = [l for l in lines[head + 1:tail]
                 if re.match(r"^[^:]+: .{1,100}$", l)]
        self.assertGreaterEqual(len(shown), 1, p.stdout)
        self.assertLessEqual(len(shown), 10, p.stdout)
        self.assertIn("files changed", p.stdout)
        rec = self.run_record("a")
        self.assertEqual(rec["state"], "running")
        self.assertTrue(self.relay_alive("a"), "attended ask killed the tree")
        self.fx("kill", "a")
        self.assertFalse(self.relay_alive("a"), "tree survived fx kill")

    def test_keep_restarts_clock(self):
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--progress", "2s", "--settle", "90m")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        p = self.fx("wait", "a", ok=None, env=self.wenv())
        self.assertEqual(p.returncode, 8, p.stdout + p.stderr)
        asked = self.run_record("a").get("asked_at")
        self.assertIsNotNone(asked)
        self.assertIsNone(self.run_record("a").get("kept_at"),
                          "the ask itself is not the keep")
        self.assertIn("no file change", p.stdout)
        t0 = time.time()
        proc = self.bg_wait("a")
        code, _ = self.settle(proc)
        self.assertEqual(code, 8)
        # The clock restarted at kept_at: no second ask before a full window.
        self.assertGreaterEqual(time.time() - t0, 1.8)
        self.fx("kill", "a")

    def test_keep_restarts_output_clock(self):
        op = self.start_output_run("a")  # settled output, --settle 1s
        p = self.fx("wait", "a", ok=None, env=self.wenv())
        self.assertEqual(p.returncode, 8, p.stdout + p.stderr)
        self.assertIn("output written", p.stdout)
        rec = self.run_record("a")
        self.assertIsNotNone(rec.get("asked_at"))
        self.assertIsNone(rec.get("kept_at"))
        t0 = time.time()
        proc = self.bg_wait("a")
        code, _ = self.settle(proc)
        self.assertEqual(code, 8)
        # The settle clock restarted at kept_at: no second ask for the output
        # rule before a full settle window (mtime alone would ask instantly).
        self.assertGreaterEqual(time.time() - t0, 0.8)
        self.fx("kill", "a")

    def test_progress_resets_on_change(self):
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--progress", "2s", "--settle", "90m")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        stop = threading.Event()

        def churn():
            i = 0
            while not stop.is_set():
                with open(os.path.join(self.dir, "work.txt"), "w",
                          encoding="utf-8") as f:
                    f.write(f"v{i}\n")
                i += 1
                time.sleep(0.3)

        t = threading.Thread(target=churn, daemon=True)
        t.start()
        try:
            proc = self.bg_wait("a")
            time.sleep(3.5)  # past the 2s progress window
            self.assertIsNone(proc.poll(), "wait ended while the tree kept changing")
        finally:
            stop.set()
            t.join()
        self.fx("kill", "a")
        code, _ = self.settle(proc)
        self.assertEqual(code, 6)

    def test_progress_not_git_is_unknown(self):
        ext = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, ext, True)
        probe = subprocess.run(["git", "-C", ext, "rev-parse", "--git-dir"],
                               capture_output=True, text=True)
        self.assertNotEqual(probe.returncode, 0, "scratch dir is inside a git repo")
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md",
                       "--cd", ext, "--progress", "2s", "--settle", "90m")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        proc = self.bg_wait("a", "--auto")
        time.sleep(3.5)
        self.assertIsNone(proc.poll(), "non-git cwd tripped the progress rule")
        self.fx("kill", "a")
        code, _ = self.settle(proc)
        self.assertEqual(code, 6)

    def test_progress_git_timeout_is_unknown(self):
        real_git = shutil.which("git")
        wrapper = os.path.join(self.dir, "gitwrap")
        os.makedirs(wrapper)
        with open(os.path.join(wrapper, "git"), "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\n"
                    'for a in "$@"; do\n'
                    '  if [ "$a" = "status" ]; then sleep 15; fi\n'
                    "done\n"
                    f'exec "{real_git}" "$@"\n')
        os.chmod(os.path.join(wrapper, "git"), 0o755)
        env = {"PATH": wrapper + os.pathsep + self.base_env["PATH"],
               "FX_GIT_TIMEOUT": "0.2"}
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--progress", "2s", "--settle", "90m",
                       env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        proc = self.bg_wait("a", "--auto", env=env)
        time.sleep(3.5)
        self.assertIsNone(proc.poll(), "git timeout counted as no change")
        self.fx("kill", "a")
        code, _ = self.settle(proc)
        self.assertEqual(code, 6)

    def test_progress_counts_output_writes(self):
        op = os.path.join(self.dir, ".factory", "runs", "a", "probe.json")
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--progress", "2s", "--settle", "90m",
                       "--output", op)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        stop = threading.Event()

        def churn():
            i = 0
            while not stop.is_set():
                with open(op, "w", encoding="utf-8") as f:
                    json.dump({"n": i}, f)
                i += 1
                time.sleep(0.3)

        t = threading.Thread(target=churn, daemon=True)
        t.start()
        try:
            proc = self.bg_wait("a", "--auto")
            time.sleep(3.5)
            self.assertIsNone(proc.poll(), "ignored output writes did not count")
        finally:
            stop.set()
            t.join()
        self.fx("kill", "a")
        code, _ = self.settle(proc)
        self.assertEqual(code, 6)

    def start_output_run(self, name, *relay_env):
        op = os.path.join(self.dir, ".factory", "runs", name, "results.json")
        env = {"FAKE_RELAY_OUTPUT": op}
        env.update(dict(relay_env))
        p = self.start(name, "output", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--progress", "90m", "--settle", "1s",
                       "--output", op, env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return op

    def test_output_settled_auto_done(self):
        self.start_output_run("a")
        proc = self.bg_wait("a", "--auto")
        code, out = self.settle(proc, timeout=60)
        self.assertEqual(code, 0, out)
        rec = self.run_record("a")
        self.assertEqual(rec["state"], "done")
        self.assertEqual(rec["verdict"], "output written; run lingered")
        self.assertEqual(self.fxmod().run_tree(rec), set())

    def test_output_settled_attended_asks(self):
        self.start_output_run("a")
        p = self.fx("wait", "a", ok=None, env=self.wenv())
        self.assertEqual(p.returncode, 8, p.stdout + p.stderr)
        self.assertIn("output written", p.stdout)
        rec = self.run_record("a")
        self.assertEqual(rec["state"], "running")
        self.assertTrue(self.relay_alive("a"), "attended ask killed the tree")
        self.fx("kill", "a")
        self.assertFalse(self.relay_alive("a"), "tree survived fx kill")

    def test_runs_row_shows_running_not_ask(self):
        # fx runs must not surface the attended 'ask' verdict as a state
        # (no other code knows it) nor pay for the progress git reads.
        self.start_output_run("a")
        time.sleep(1.3)  # past the settle window: an attended wait would ask
        p = self.fx("runs", "a")
        row = p.stdout.splitlines()[0]
        self.assertIn(" running ", row, p.stdout)
        self.assertNotIn(" ask ", row, p.stdout)
        self.fx("kill", "a")

    def test_output_invalid_or_changing_keeps_running(self):
        for name, extra in (("a", {"FAKE_RELAY_OUTPUT_INVALID": "1"}),
                            ("b", {"FAKE_RELAY_OUTPUT_REWRITE": "1"})):
            with self.subTest(name=name):
                self.start_output_run(name, *extra.items())
                proc = self.bg_wait(name, "--auto")
                time.sleep(2.5)
                self.assertIsNone(proc.poll(), f"{name}: wait ended on bad outputs")
                self.fx("kill", name)
                code, _ = self.settle(proc)
                self.assertEqual(code, 6)

    def test_stale_output_from_previous_run_never_settles(self):
        # fx brief reuses fixed output paths (qa<PR>.results.json, …), so a
        # rerun starts with last round's valid JSON still on disk: it must
        # not count as settled — only an output this run wrote does.
        op = os.path.join(self.dir, "round.json")
        self.write("round.json", json.dumps({"status": "ok", "round": 1}))
        past = time.time() - 120
        os.utime(op, (past, past))
        self.start("a", "busy", "--via", "codex", "--brief", "b.md",
                   "--cd", ".", "--progress", "90m", "--settle", "1s",
                   "--output", "round.json")
        proc = self.bg_wait("a", "--auto")
        time.sleep(2.5)
        self.assertIsNone(proc.poll(), "stale output auto-done the fresh run")
        self.fx("kill", "a")
        code, _ = self.settle(proc)
        self.assertEqual(code, 6)
        rec = self.run_record("a")
        self.assertEqual(rec["state"], "killed")

    def test_progress_untracked_dir_edits(self):
        # A new untracked directory collapses to one `?? dir/` line: editing
        # files inside it changes neither the porcelain text nor the dir
        # mtime, so the fingerprint must list every untracked file.
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--progress", "2s", "--settle", "90m")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        os.makedirs(os.path.join(self.dir, "newdir"))
        target = os.path.join(self.dir, "newdir", "f.txt")
        with open(target, "w", encoding="utf-8") as f:
            f.write("v0\n")
        stop = threading.Event()

        def churn():
            i = 0
            while not stop.is_set():
                with open(target, "w", encoding="utf-8") as f:
                    f.write(f"v{i}\n")
                i += 1
                time.sleep(0.3)

        t = threading.Thread(target=churn, daemon=True)
        t.start()
        try:
            proc = self.bg_wait("a", "--auto")
            time.sleep(3.5)
            self.assertIsNone(proc.poll(),
                              "edits inside a new untracked dir were hidden")
        finally:
            stop.set()
            t.join()
        self.fx("kill", "a")
        code, _ = self.settle(proc)
        self.assertEqual(code, 6)

    def test_check_in(self):
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--progress", "90m", "--settle", "90m")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        t0 = time.time()
        p = self.fx("wait", "a", "--check", "1s", ok=None, env=self.wenv())
        dt = time.time() - t0
        self.assertEqual(p.returncode, 7, p.stdout + p.stderr)
        self.assertIn("· check-in ·", p.stdout)
        self.assertLess(dt, 30, f"check-in took {dt:.1f}s")
        self.assertEqual(self.run_record("a")["state"], "running")
        # A later wait resumes the still-running run.
        p = self.fx("wait", "a", "--check", "1s", ok=None, env=self.wenv())
        self.assertEqual(p.returncode, 7, p.stdout + p.stderr)
        self.fx("kill", "a")

    def test_ask_never_changes_state(self):
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--progress", "2s", "--settle", "90m")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        p = self.fx("wait", "a", ok=None, env=self.wenv())
        self.assertEqual(p.returncode, 8, p.stdout + p.stderr)
        rec = self.run_record("a")
        self.assertEqual(rec["state"], "running")
        self.assertEqual(rec["verdict"], "")
        self.assertIsNone(rec["ended_at"])
        self.assertIsNotNone(rec.get("asked_at"))
        self.fx("kill", "a")

    def test_late_keep_not_reasked_at_rewait(self):
        # kept_at is stamped when a NEW wait starts on a run that asked (that
        # wait IS the owner's keep), not at ask time: an owner who answers
        # after a long gap must still get a full window before the next ask.
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--progress", "2s", "--settle", "90m")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        p = self.fx("wait", "a", ok=None, env=self.wenv())
        self.assertEqual(p.returncode, 8, p.stdout + p.stderr)
        rec = self.run_record("a")
        self.assertIsNotNone(rec.get("asked_at"))
        for key in ("asked_at", "progress_at", "started_at"):
            rec[key] -= 600  # the owner answers 10 min later: far more than one full window
        self.fxmod().save_run(rec)
        t0 = time.time()
        code, _ = self.settle(self.bg_wait("a"))
        self.assertEqual(code, 8)
        # No ask before a full window from the re-wait start.
        self.assertGreaterEqual(time.time() - t0, 1.8)
        kept = self.run_record("a").get("kept_at")
        self.assertIsNotNone(kept)
        self.assertGreaterEqual(kept, t0)
        self.fx("kill", "a")

    def test_wait_ask_survives_vanishing_record(self):
        # update_run/load_run returning None (record vanished or was
        # terminalized by another waiter mid-poll) must not crash cmd_wait
        # and must not print an ask for a run that is no longer running.
        for scenario in ("vanished", "ended_first"):
            with self.subTest(scenario=scenario):
                name = f"ak-{scenario}"
                self.start_output_run(name)
                time.sleep(1.3)  # past the settle window: evaluate() asks
                fxmod = self.fxmod()
                real_load = fxmod.load_run
                calls = {"n": 0}

                def load(n, real_load=real_load, calls=calls, name=name):
                    calls["n"] += 1
                    if scenario == "ended_first" and calls["n"] > 1:
                        return {"name": name, "via": "codex", "state": "stalled",
                                "verdict": "no event for 2s",
                                "started_at": time.time() - 10,
                                "ended_at": time.time()}
                    if calls["n"] > 1:
                        raise fxmod.FxError("run vanished")
                    return real_load(n)

                fxmod.load_run = load
                fxmod.update_run = lambda n, fields: None
                saved = os.environ.get("FX_WAIT_POLL")
                os.environ["FX_WAIT_POLL"] = "0.2"
                out = io.StringIO()
                try:
                    with contextlib.redirect_stdout(out), \
                            contextlib.redirect_stderr(io.StringIO()):
                        code = fxmod.cmd_wait(argparse.Namespace(
                            names=[name], check=None, auto=False))
                finally:
                    if saved is None:
                        os.environ.pop("FX_WAIT_POLL", None)
                    else:
                        os.environ["FX_WAIT_POLL"] = saved
                self.assertEqual(code, 3 if scenario == "ended_first" else 2)
                self.assertNotIn("needs a decision", out.getvalue())
                self.fx("kill", name)

    def test_settled_unknown_liveness_asks_but_never_auto_dones(self):
        fxmod = self.fxmod()
        fxmod.process_table = lambda: None  # ps unreadable
        op = os.path.join(self.dir, "out.json")
        with open(op, "w", encoding="utf-8") as f:
            json.dump({"ok": True}, f)
        past = time.time() - 10
        os.utime(op, (past, past))
        fxmod.save_run({"name": "a", "via": "codex", "model": None,
                        "state": "running", "verdict": "",
                        "pid": 999999, "pgid": 999999, "pid_start": "x",
                        "cwd": self.dir, "started_at": past - 60,
                        "timeout_s": 5400, "stall_s": 900,
                        "endpoint": None, "probe_fails": 0,
                        "ended_at": None, "limit_until": None, "pgids": [],
                        "progress_s": 3600, "settle_s": 3, "outputs": [op],
                        "progress_fp": None, "progress_at": None,
                        "kept_at": None})
        state, verdict = fxmod.evaluate(fxmod.load_run("a"), time.time())
        self.assertEqual(state, "ask")
        self.assertIn("output written", verdict)
        self.assertEqual(fxmod.evaluate(fxmod.load_run("a"), time.time(),
                                        auto=True)[0], "running")
        # A visibly alive tree with settled outputs ends done in auto mode.
        fxmod.tree_alive = lambda rec, **kw: True
        self.assertEqual(fxmod.evaluate(fxmod.load_run("a"), time.time(),
                                        auto=True),
                         ("done", "output written; run lingered"))

    def test_kill_digest_mentions_changed_files(self):
        fxmod = self.fxmod()
        now = time.time()
        for state in ("stalled", "timeout"):
            with self.subTest(state=state):
                fxmod.ensure_factory_gitignore()
                fxmod.save_run({"name": "a", "via": "codex", "model": None,
                                "state": state, "verdict": "no event for 2s",
                                "pid": 999999, "pgid": 999999, "pid_start": "x",
                                "cwd": self.dir, "started_at": now - 10,
                                "timeout_s": 5400, "stall_s": 900,
                                "endpoint": None, "probe_fails": 0,
                                "ended_at": now, "limit_until": None, "pgids": []})
                self.write("dirty.txt", "x\n")
                line = fxmod.digest(fxmod.load_run("a"))
                self.assertIn("files changed in", line)
                os.remove(os.path.join(self.dir, "dirty.txt"))
                line = fxmod.digest(fxmod.load_run("a"))
                self.assertNotIn("files changed in", line)

    def _fp_rec(self, fxmod, cwd=None):
        """A minimal running record for direct progress_fingerprint tests."""
        rec = {"name": "fpraw", "via": "codex", "model": None, "state": "running",
               "verdict": "", "pid": 999999, "pgid": 999999, "pid_start": "x",
               "cwd": cwd or self.dir, "started_at": time.time() - 10,
               "timeout_s": 5400, "stall_s": 900, "endpoint": None,
               "probe_fails": 0, "ended_at": None, "limit_until": None,
               "pgids": [], "progress_s": 90, "settle_s": 90, "outputs": [],
               "progress_fp": None, "progress_at": None, "kept_at": None}
        fxmod.save_run(rec)
        return fxmod.load_run("fpraw")

    def test_progress_reads_never_lock_git_index(self):
        # The fingerprint polls the agent's tree while the agent commits:
        # a plain `git status` takes .git/index.lock (and rewrites the index),
        # which makes the agent's own git add/commit fail. The fingerprint
        # must poll lock-free (--no-optional-locks).
        fxmod = self.fxmod()
        rec = self._fp_rec(fxmod)
        self.write("seed.txt", "seed edited\n")  # dirty tracked: status wants an index refresh
        idx = os.path.join(self.dir, ".git", "index")
        before = os.stat(idx).st_mtime_ns
        fp = fxmod.progress_fingerprint(rec)
        after = os.stat(idx).st_mtime_ns
        self.assertIsInstance(fp, str)
        self.assertEqual(before, after, "the fingerprint rewrote .git/index (index.lock taken)")
        self.assertFalse(os.path.exists(os.path.join(self.dir, ".git", "index.lock")))
        fp2 = fxmod.progress_fingerprint(rec)
        self.assertEqual(fp, fp2)

    def test_progress_subdir_cwd_counts_reedited_dirty_file(self):
        # A run cwd inside the repo (monorepo `fx run --cd apps/ios`):
        # porcelain paths are repo-root-relative, so joining cwd made every
        # signature 'missing' and a re-edit of an already-dirty file invisible.
        fxmod = self.fxmod()
        os.makedirs(os.path.join(self.dir, "app"))
        self.write("app/f.txt", "v0\n")
        subprocess.run(["git", "add", "app/f.txt"], cwd=self.dir, check=True)
        subprocess.run(["git", "commit", "-qm", "app"], cwd=self.dir, check=True)
        rec = self._fp_rec(fxmod, cwd=os.path.join(self.dir, "app"))
        fp1 = fxmod.progress_fingerprint(rec)
        with open(os.path.join(self.dir, "app", "f.txt"), "a", encoding="utf-8") as f:
            f.write("more\n")
        fp2 = fxmod.progress_fingerprint(rec)
        self.assertNotEqual(fp1, fp2, "re-editing a dirty file inside cwd must count as progress")
        self.write("root.txt", "x\n")  # outside the cwd: not this run's progress
        fp3 = fxmod.progress_fingerprint(rec)
        self.assertEqual(fp2, fp3, "a file changed outside cwd counted as progress")

    def test_progress_worktree_rename_is_one_entry_old_to_new(self):
        # `git add -N` on a moved file: the -z fields are new then orig, with
        # the rename flags in the worktree column (' R'/' C') — the orig path
        # must not leak in as a bogus entry, and display reads old -> new.
        fxmod = self.fxmod()
        self.write("old.txt", "v\n")
        subprocess.run(["git", "add", "old.txt"], cwd=self.dir, check=True)
        subprocess.run(["git", "commit", "-qm", "old"], cwd=self.dir, check=True)
        os.rename(os.path.join(self.dir, "old.txt"), os.path.join(self.dir, "new.txt"))
        subprocess.run(["git", "add", "-N", "new.txt"], cwd=self.dir, check=True)
        entries = fxmod._porcelain_entries(self.dir)
        self.assertEqual(len(entries), 1, f"the orig path became a bogus entry: {entries}")
        self.assertEqual(entries[0][1], "new.txt")
        self.assertEqual(entries[0][2], "old.txt")
        lines = fxmod._changed_entries(self.dir)
        self.assertIn(" R old.txt -> new.txt", lines, str(lines))

    def test_progress_nested_repo_counts(self):
        # A submodule / nested repo shows up as one silent line (' M sm' or
        # '?? nest/') that no further edit changes: fold the child repo's
        # HEAD and status into the fingerprint so work there counts.
        fxmod = self.fxmod()
        nest = os.path.join(self.dir, "nest")
        os.makedirs(nest)
        subprocess.run(["git", "init", "-q", nest], check=True)
        subprocess.run(["git", "-C", nest, "config", "user.email", "t@t"], check=True)
        subprocess.run(["git", "-C", nest, "config", "user.name", "t"], check=True)
        with open(os.path.join(nest, "a.txt"), "w", encoding="utf-8") as f:
            f.write("v0\n")
        subprocess.run(["git", "-C", nest, "add", "-A"], check=True)
        subprocess.run(["git", "-C", nest, "commit", "-qm", "n"], check=True)
        rec = self._fp_rec(fxmod)
        fp1 = fxmod.progress_fingerprint(rec)  # untracked nested repo: '?? nest/'
        with open(os.path.join(nest, "a.txt"), "a", encoding="utf-8") as f:
            f.write("x\n")
        fp2 = fxmod.progress_fingerprint(rec)
        self.assertNotEqual(fp1, fp2, "an edit inside a nested repo was invisible")
        subprocess.run(["git", "add", "nest"], cwd=self.dir, check=True)
        subprocess.run(["git", "commit", "-qm", "link"], cwd=self.dir, check=True)
        fp3 = fxmod.progress_fingerprint(rec)  # committed gitlink: 'M  nest' -> ' M nest' on child change
        subprocess.run(["git", "-C", nest, "commit", "-qm", "wip", "--allow-empty"], check=True)
        fp4 = fxmod.progress_fingerprint(rec)
        self.assertNotEqual(fp3, fp4, "a commit inside the nested repo was invisible")
        with open(os.path.join(nest, "other.txt"), "w", encoding="utf-8") as f:
            f.write("y\n")
        fp5 = fxmod.progress_fingerprint(rec)
        self.assertNotEqual(fp4, fp5, "an untracked file inside the nested repo was invisible")

    def test_progress_non_utf8_names_never_crash(self):
        # -z output with a raw 0xff byte in a name (Linux hosts) arrives as
        # bytes: strict UTF-8 decode would raise and kill `fx wait` forever.
        fxmod = self.fxmod()
        rec = self._fp_rec(fxmod)
        real_run = fxmod.subprocess.run

        def fake_run(cmd, **kw):
            if "status" in cmd:
                return subprocess.CompletedProcess(cmd, 0, b"?? na\xffme.txt\0\0", b"")
            return real_run(cmd, **kw)

        fxmod.subprocess.run = fake_run
        try:
            entries = fxmod._porcelain_entries(self.dir)
            fp = fxmod.progress_fingerprint(rec)
        finally:
            fxmod.subprocess.run = real_run
        self.assertEqual(len(entries), 1, str(entries))
        self.assertEqual(entries[0][1], "na\udcffme.txt")
        self.assertIsInstance(fp, str, "a non-UTF-8 name crashed the fingerprint")

    def test_progress_unexpected_error_is_unknown(self):
        # Any unexpected failure inside the fingerprint reads as 'unknown',
        # which skips the progress rule — never a false stall.
        fxmod = self.fxmod()
        rec = self._fp_rec(fxmod)
        saved = fxmod._porcelain_entries

        def boom(cwd):
            raise RuntimeError("boom")

        fxmod._porcelain_entries = boom
        try:
            self.assertIsNone(fxmod.progress_fingerprint(rec))
        finally:
            fxmod._porcelain_entries = saved

    def test_late_seed_never_stalls_first_poll(self):
        # The first readable poll only seeds the fingerprint baseline — and
        # stamps progress_at at seeding time. A wait that starts long after
        # `fx run` (or a tree git could not read for a while) must never
        # stall on the poll right after the seed.
        fxmod = self.fxmod()
        now = time.time()
        fxmod.save_run({"name": "latefp", "via": "codex", "model": None,
                        "state": "running", "verdict": "",
                        "pid": 999999, "pgid": 999999, "pid_start": "x",
                        "cwd": self.dir, "started_at": now - 1500,
                        "timeout_s": 5400, "stall_s": 90000,
                        "endpoint": None, "probe_fails": 0,
                        "ended_at": None, "limit_until": None, "pgids": [],
                        "progress_s": 1200, "settle_s": 900, "outputs": [],
                        "progress_fp": None, "progress_at": None,
                        "kept_at": None})
        fxmod.tree_alive = lambda rec, **kw: True
        state, verdict = fxmod.evaluate(fxmod.load_run("latefp"), now)
        self.assertEqual(state, "running", verdict)
        seeded = self.run_record("latefp")
        self.assertIsNotNone(seeded.get("progress_fp"))
        self.assertIsNotNone(seeded.get("progress_at"),
                             "the seed left the window measuring from started_at")
        state, verdict = fxmod.evaluate(fxmod.load_run("latefp"), now + 15)
        self.assertEqual(state, "running", verdict)

    def test_run_rejects_nonpositive_durations(self):
        # progress/settle of 0 would fire every poll and is stored as unset
        # (the default wins); negatives are already a bad duration. The CLI
        # rejects 0 with a clear fx error.
        self.write("b.md", "# brief\n")
        for flag, value in (("--progress", "0s"), ("--settle", "0s"),
                            ("--progress", "-5s")):
            with self.subTest(flag=flag, value=value):
                name = f"z{flag[2:]}{value.replace('-', 'neg')}"
                p = self.fx("run", name, "--via", "codex", "--brief", "b.md",
                            "--cd", ".", flag, value,
                            env=self.relay_env("busy"), ok=None)
                self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                self.assertIn("fx error:", p.stderr)
                if value == "0s":
                    self.assertIn(flag[2:], p.stderr)

    def test_runs_config_nonpositive_falls_back_to_default(self):
        # runs.progress/settle of 0 (or negative) in .factory/config.json
        # follows the same rule as the CLI: never a firing-every-poll clock;
        # it falls back to the default. (`fx run` rejects its CLI flag.)
        fxmod = self.fxmod()
        fxmod.runs_config = lambda: {"progress": "0s", "settle": "-5m",
                                     "check": 0, "timeout": "90m"}
        self.assertEqual(fxmod._runs_dur("progress", "20m"), 1200)
        self.assertEqual(fxmod._runs_dur("settle", "3m"), 180)
        self.assertEqual(fxmod._runs_dur("check", "30m"), 1800)
        fxmod.runs_config = lambda: {"progress": "5m"}
        self.assertEqual(fxmod._runs_dur("progress", "20m"), 300)

    def test_exit8_wins_over_checkin(self):
        # Exit 8 beats exit 7 when both fire in the same poll: the ask block
        # is printed, no check-in line. The fingerprint is pre-seeded so the
        # progress window measures from started_at (<= wait start) and both
        # conditions mature on the same poll (a first-poll seed would start
        # the window one poll later and check in first).
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--progress", "1s", "--settle", "90m")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        fxmod = self.fxmod()
        fp = fxmod.progress_fingerprint(self.run_record("a"))
        self.assertIsInstance(fp, str)
        fxmod.update_run("a", {"progress_fp": fp})
        p = self.fx("wait", "a", "--check", "1s", ok=None, env=self.wenv())
        self.assertEqual(p.returncode, 8, p.stdout + p.stderr)
        self.assertIn("needs a decision", p.stdout)
        self.assertIn("no file change for 1s", p.stdout)
        self.assertNotIn("· check-in ·", p.stdout)
        self.fx("kill", "a")

    def test_brief_writes_outputs_json(self):
        state = os.path.join(self.dir, "gh.json")
        self.write("gh.json", json.dumps({"diffs": {"7": "diff --git a/x b/x\n+1\n"}}))
        gh_env = {"FX_GH": os.path.join(ROOT, "tests", "fake_gh.py"),
                  "FAKE_GH_STATE": state}
        self.write("docs/plan.md", "### Task 1: wait progress\n\n- [ ] slice\n")
        self.write("docs/plan.fx.json", json.dumps(
            {"tasks": {"T1": {"number": 42, "title": "wait progress"}}}))
        env = dict(self.relay_env("busy"))
        env.update(gh_env)
        p = self.fx("brief", "42", "--role", "qa", "--pr", "7", env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        brief = p.stdout.strip()
        with open(os.path.splitext(brief)[0] + ".outputs.json",
                  encoding="utf-8") as f:
            data = json.load(f)
        expect_qa = os.path.join(os.path.dirname(brief), "qa7.results.json")
        self.assertEqual(data, {"outputs": [expect_qa]})
        p = self.fx("brief", "42", "--role", "build", env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        with open(os.path.splitext(p.stdout.strip())[0] + ".outputs.json",
                  encoding="utf-8") as f:
            data = json.load(f)
        expect_build = os.path.join(os.path.dirname(p.stdout.strip()),
                                    "report-42.json")
        self.assertEqual(data, {"outputs": [expect_build]})
        p = self.fx("run", "r", "--via", "codex", "--brief", brief,
                    "--cd", ".", "--output", "extra.json", env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        rec = self.run_record("r")
        self.assertEqual(rec["outputs"],
                         [expect_qa, os.path.join(rec["cwd"], "extra.json")])
        self.fx("kill", "r")
        self.assertFalse(self.relay_alive("r"), "tree survived fx kill")


class PrintLimitIncompleteTest(RunsBase):
    """Issue #105 (spec #104): agy --print-timeout passthrough + cut-off
    detection, and `incomplete` (exit 9) for completed runs missing briefed
    outputs across all relays."""

    def setUp(self):
        super().setUp()
        subprocess.run(["git", "config", "user.email", "t@t"], cwd=self.dir, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=self.dir, check=True)
        self.write("seed.txt", "seed\n")
        subprocess.run(["git", "add", "-A"], cwd=self.dir, check=True)
        subprocess.run(["git", "commit", "-qm", "seed"], cwd=self.dir, check=True)

    def wenv(self, extra=None):
        e = {"FX_WAIT_POLL": "0.2", "FX_TIMEOUT_GRACE": "0",
             "FX_KILL_GRACE": "1", "FX_LINGER": "0"}
        if extra:
            e.update(extra)
        return e

    def fxmod(self):
        loader = importlib.machinery.SourceFileLoader("fxmod_105", FX)
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod._factory_dir[:] = [os.path.join(self.dir, ".factory")]
        return mod

    def running_rec(self, name="a", **over):
        rec = {"name": name, "via": "agy", "model": None, "state": "running",
               "pid": 999999, "pgid": 999999, "pid_start": "x",
               "cwd": self.dir, "started_at": time.time(), "timeout_s": 5400,
               "stall_s": 900, "endpoint": None, "probe_fails": 0,
               "verdict": "", "ended_at": None, "limit_until": None,
               "pgids": [], "outputs": []}
        rec.update(over)
        return rec

    def write_result(self, name, data):
        rd = os.path.join(self.dir, ".factory", "runs", name)
        os.makedirs(rd, exist_ok=True)
        p = os.path.join(rd, "result.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(data, f)
        return p

    # ------------------------------------------------- 1. Pass the limit
    def test_agy_passes_print_timeout_and_watchdog_grace(self):
        self.write("b.md", "# brief\n")
        p = self.start("a", "busy", "--via", "agy", "--brief", "b.md",
                       "--cd", ".", "--timeout", "30m")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        rec = self.run_record("a")
        self.assertEqual(rec["timeout_s"], 1800)
        self.assertEqual(rec.get("print_timeout_s"), 1800)
        argv = self.relay_argv("a")["argv"]
        pi = argv.index("--print-timeout")
        self.assertEqual(argv[pi + 1], "1800s")
        ti = argv.index("--timeout")
        self.assertEqual(argv[ti + 1], "1860s")

    def test_non_agy_relay_argv_and_record_unchanged(self):
        self.write("b.md", "# brief\n")
        p = self.start("c", "busy", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--timeout", "30m")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        rec = self.run_record("c")
        self.assertEqual(rec["timeout_s"], 1800)
        self.assertNotIn("print_timeout_s", rec)
        argv = self.relay_argv("c")["argv"]
        self.assertNotIn("--print-timeout", argv)
        ti = argv.index("--timeout")
        self.assertEqual(argv[ti + 1], "1800s")

    # ------------------------------------------------- 2. Cut-off is timeout
    def test_cutoff_completed_is_timeout_exit4(self):
        self.write("b.md", "# brief\n")
        env = {"FAKE_RELAY_FAST": "1",
               "FAKE_RELAY_STARTED_AT": "2026-04-01T10:00:00.000Z",
               "FAKE_RELAY_FINISHED_AT": "2026-04-01T10:30:00.000Z"}
        p = self.start("a", "done", "--via", "agy", "--brief", "b.md",
                       "--cd", ".", "--timeout", "30m", env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        w = self.fx("wait", "a", ok=None, env=self.wenv())
        self.assertEqual(w.returncode, 4, w.stdout + w.stderr)
        self.assertIn("agy stopped at its print limit of 1800s; the work is partial",
                      w.stdout)
        self.assertEqual(self.run_record("a")["state"], "timeout")

    def test_cutoff_failed_is_timeout_exit4(self):
        self.write("b.md", "# brief\n")
        env = {"FAKE_RELAY_STARTED_AT": "2026-04-01T10:00:00+02:00",
               "FAKE_RELAY_FINISHED_AT": "2026-04-01T08:30:05.500Z"}
        p = self.start("a", "failed", "--via", "agy", "--brief", "b.md",
                       "--cd", ".", "--timeout", "30m", env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        w = self.fx("wait", "a", ok=None, env=self.wenv())
        self.assertEqual(w.returncode, 4, w.stdout + w.stderr)
        self.assertIn("agy stopped at its print limit of 1800s; the work is partial",
                      w.stdout)
        self.assertEqual(self.run_record("a")["state"], "timeout")

    def test_under_print_limit_not_flagged_as_timeout(self):
        fxmod = self.fxmod()
        fxmod.process_table = lambda: []
        fxmod.save_run(self.running_rec("a", print_timeout_s=1800))
        self.write_result("a", {
            "status": "completed", "exitCode": 0, "finalMessage": "ok",
            "touchedFiles": [], "error": None,
            "startedAt": "2026-04-01T10:00:00.000Z",
            "finishedAt": "2026-04-01T10:29:59.900Z",
        })
        self.assertEqual(fxmod.evaluate(fxmod.load_run("a"), time.time()),
                         ("done", ""))
        fxmod.save_run(self.running_rec("b", print_timeout_s=1800))
        self.write_result("b", {
            "status": "failed", "exitCode": 1, "error": "boom",
            "startedAt": "2026-04-01T10:00:00.000Z",
            "finishedAt": "2026-04-01T10:29:59.900Z",
        })
        self.assertEqual(fxmod.evaluate(fxmod.load_run("b"), time.time()),
                         ("dead", "failed: boom"))

    def test_cutoff_bad_or_missing_times_skipped(self):
        fxmod = self.fxmod()
        fxmod.process_table = lambda: []
        cases = [
            ("missing_both", 1800, {}),
            ("missing_finished", 1800, {"startedAt": "2026-04-01T10:00:00Z"}),
            ("missing_started", 1800, {"finishedAt": "2026-04-01T10:30:00Z"}),
            ("unparseable", 1800, {"startedAt": "nope", "finishedAt": "also-nope"}),
            ("non_string_time", 1800, {"startedAt": 100, "finishedAt": 9999}),
            ("non_numeric_limit", "bad", {
                "startedAt": "2026-04-01T10:00:00Z",
                "finishedAt": "2026-04-01T11:00:00Z"}),
            ("bool_limit", True, {
                "startedAt": "2026-04-01T10:00:00Z",
                "finishedAt": "2026-04-01T11:00:00Z"}),
        ]
        for label, limit, times in cases:
            with self.subTest(label=label):
                fxmod.save_run(self.running_rec(label, print_timeout_s=limit))
                res = {"status": "completed", "exitCode": 0,
                       "finalMessage": "ok", "touchedFiles": [], "error": None}
                res.update(times)
                self.write_result(label, res)
                self.assertEqual(fxmod.evaluate(fxmod.load_run(label), time.time()),
                                 ("done", ""))

    def test_cutoff_precedes_incomplete_when_both_apply(self):
        fxmod = self.fxmod()
        fxmod.process_table = lambda: []
        missing = os.path.join(self.dir, "report.json")
        fxmod.save_run(self.running_rec("a", print_timeout_s=1800,
                                        outputs=[missing]))
        self.write_result("a", {
            "status": "completed", "exitCode": 0, "finalMessage": "partial",
            "touchedFiles": [], "error": None,
            "startedAt": "2026-04-01T10:00:00Z",
            "finishedAt": "2026-04-01T10:30:00Z",
        })
        self.assertEqual(
            fxmod.evaluate(fxmod.load_run("a"), time.time()),
            ("timeout", "agy stopped at its print limit of 1800s; the work is partial"))

    # ------------------------------------------------- 3. No report is incomplete
    def test_missing_output_is_incomplete_exit9(self):
        self.write("b.md", "# brief\n")
        p = self.start("a", "done", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--output", "report.json",
                       env={"FAKE_RELAY_FAST": "1"})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        w = self.fx("wait", "a", ok=None, env=self.wenv())
        self.assertEqual(w.returncode, 9, w.stdout + w.stderr)
        expected_path = os.path.join(self.run_record("a")["cwd"], "report.json")
        self.assertIn(f"missing output: {expected_path}", w.stdout)
        self.assertEqual(self.run_record("a")["state"], "incomplete")

    def test_multiple_outputs_reports_only_missing_and_stale(self):
        fxmod = self.fxmod()
        fxmod.process_table = lambda: []
        now = time.time()
        fresh = self.write("fresh.txt", "ok\n")
        stale = self.write("stale.txt", "old\n")
        os.utime(stale, (now - 60, now - 60))
        os.utime(fresh, (now + 1, now + 1))
        fxmod.save_run(self.running_rec(
            "m", via="codex", started_at=now,
            outputs=["fresh.txt", "stale.txt", "gone.txt"]))
        self.write_result("m", {"status": "completed", "exitCode": 0,
                                "finalMessage": "ok", "touchedFiles": [],
                                "error": None})
        self.assertEqual(
            fxmod.evaluate(fxmod.load_run("m"), time.time()),
            ("incomplete", "missing output: stale.txt, gone.txt"))

    def test_stale_output_is_incomplete_exit9(self):
        self.write("b.md", "# brief\n")
        op = self.write("report.json", '{"old": true}\n')
        past = time.time() - 120
        os.utime(op, (past, past))
        p = self.start("a", "done", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--output", "report.json",
                       env={"FAKE_RELAY_FAST": "1"})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        w = self.fx("wait", "a", ok=None, env=self.wenv())
        self.assertEqual(w.returncode, 9, w.stdout + w.stderr)
        self.assertIn("missing output:", w.stdout)
        self.assertEqual(self.run_record("a")["state"], "incomplete")

    def test_fresh_output_is_done_exit0(self):
        self.write("b.md", "# brief\n")
        op = os.path.join(self.dir, "report.json")
        p = self.start("a", "done", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--output", op,
                       env={"FAKE_RELAY_FAST": "1", "FAKE_RELAY_OUTPUT": op})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        w = self.fx("wait", "a", ok=None, env=self.wenv())
        self.assertEqual(w.returncode, 0, w.stdout + w.stderr)
        self.assertEqual(self.run_record("a")["state"], "done")

    def test_no_outputs_stays_done_exit0(self):
        self.write("b.md", "# brief\n")
        p = self.start("a", "done", "--via", "agy", "--brief", "b.md",
                       "--cd", ".", env={"FAKE_RELAY_FAST": "1"})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        w = self.fx("wait", "a", ok=None, env=self.wenv())
        self.assertEqual(w.returncode, 0, w.stdout + w.stderr)
        self.assertEqual(self.run_record("a")["state"], "done")

    def test_readonly_result_with_missing_output_stays_done_exit0(self):
        self.write("b.md", "# brief\n")
        p = self.start("a", "done", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--read-only", "--output", "report.json",
                       env={"FAKE_RELAY_FAST": "1"})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        w = self.fx("wait", "a", ok=None, env=self.wenv())
        self.assertEqual(w.returncode, 0, w.stdout + w.stderr)
        self.assertEqual(self.run_record("a")["state"], "done")

    def test_linger_window_applies_before_cutoff_and_incomplete(self):
        fxmod = self.fxmod()
        fxmod.tree_alive = lambda r, **kw: True
        old_linger = os.environ.get("FX_LINGER")
        os.environ["FX_LINGER"] = "10"
        try:
            # 1) completed + cut-off while alive
            fxmod.save_run(self.running_rec("c1", print_timeout_s=1800))
            rp1 = self.write_result("c1", {
                "status": "completed", "exitCode": 0, "finalMessage": "x",
                "touchedFiles": [], "error": None,
                "startedAt": "2026-04-01T10:00:00Z",
                "finishedAt": "2026-04-01T10:30:00Z",
            })
            self.assertEqual(fxmod.evaluate(fxmod.load_run("c1"), time.time()),
                             ("running", ""))
            past = time.time() - 20
            os.utime(rp1, (past, past))
            self.assertEqual(
                fxmod.evaluate(fxmod.load_run("c1"), time.time()),
                ("timeout", "agy stopped at its print limit of 1800s; the work is partial"))

            # 2) failed + cut-off while alive
            fxmod.save_run(self.running_rec("c2", print_timeout_s=1800))
            rp2 = self.write_result("c2", {
                "status": "failed", "exitCode": 1, "error": "boom",
                "startedAt": "2026-04-01T10:00:00Z",
                "finishedAt": "2026-04-01T10:30:00Z",
            })
            self.assertEqual(fxmod.evaluate(fxmod.load_run("c2"), time.time()),
                             ("running", ""))
            os.utime(rp2, (past, past))
            self.assertEqual(
                fxmod.evaluate(fxmod.load_run("c2"), time.time()),
                ("timeout", "agy stopped at its print limit of 1800s; the work is partial"))

            # 3) completed + missing output while alive
            fxmod.save_run(self.running_rec("c3", via="codex",
                                            outputs=["missing.json"]))
            rp3 = self.write_result("c3", {
                "status": "completed", "exitCode": 0, "finalMessage": "x",
                "touchedFiles": [], "error": None,
            })
            self.assertEqual(fxmod.evaluate(fxmod.load_run("c3"), time.time()),
                             ("running", ""))
            os.utime(rp3, (past, past))
            self.assertEqual(
                fxmod.evaluate(fxmod.load_run("c3"), time.time()),
                ("incomplete", "missing output: missing.json"))
        finally:
            if old_linger is None:
                os.environ.pop("FX_LINGER", None)
            else:
                os.environ["FX_LINGER"] = old_linger

    # ------------------------------------------------- 4. Where the state shows
    def test_digest_incomplete_lists_changed_files_and_continue_hint(self):
        fxmod = self.fxmod()
        fxmod.ensure_factory_gitignore()
        now = time.time()
        fxmod.save_run(self.running_rec(
            "a", via="codex", state="incomplete",
            verdict="missing output: report.json",
            started_at=now - 30, ended_at=now))
        self.write("dirty.txt", "work\n")
        line = fxmod.digest(fxmod.load_run("a"))
        self.assertIn("a incomplete 30s", line)
        self.assertIn("missing output: report.json", line)
        self.assertIn(f"files changed in {self.dir}", line)
        self.assertIn("continue on the same tree", line)
        self.assertNotIn("final:", line)  # no final.txt: nothing to point at
        final = os.path.join(self.dir, ".factory", "runs", "a", "final.txt")
        with open(final, "w", encoding="utf-8") as f:
            f.write("I stopped before the report\n")
        self.assertIn(f"final: {os.path.relpath(final, os.getcwd())}",
                      fxmod.digest(fxmod.load_run("a")))
        os.remove(os.path.join(self.dir, "dirty.txt"))
        clean_line = fxmod.digest(fxmod.load_run("a"))
        self.assertNotIn("files changed in", clean_line)
        self.assertIn("continue on the same tree", clean_line)

    def test_wait_kills_leftover_processes_of_incomplete_run(self):
        self.write("b.md", "# brief\n")
        p = self.start("a", "grandchild", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--output", "missing.json",
                       env={"FAKE_RELAY_EXIT_EARLY": "1"})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        gpid_file = os.path.join(self.dir, ".factory", "runs", "a", "grandchild.pid")
        self.assertTrue(self.wait_file(gpid_file), "grandchild never started")
        with open(gpid_file, encoding="utf-8") as f:
            gpid = int(f.read().strip())
        try:
            # FX_LINGER=1 lets fx wait poll while the relay is still in its
            # 1.5 s linger and learn the grandchild's pgid before ending.
            w = self.fx("wait", "a", ok=None,
                        env=self.wenv({"FX_LINGER": "1"}))
            self.assertEqual(w.returncode, 9, w.stdout + w.stderr)
            self.assertIn("incomplete", w.stdout)
            self.assertTrue(self.wait_gone(gpid, timeout=10),
                            "grandchild survived incomplete fx wait")
        finally:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.kill(gpid, sig)
                except OSError:
                    break
                time.sleep(0.2)

    def test_runs_shows_incomplete_and_cutoff_without_saving_or_killing(self):
        fxmod = self.fxmod()
        fxmod.process_table = lambda: []
        fxmod.kill_tree = lambda r: (_ for _ in ()).throw(
            AssertionError("fx runs must never kill"))
        # Incomplete run
        fxmod.save_run(self.running_rec("inc", via="codex",
                                        outputs=["missing.json"]))
        self.write_result("inc", {"status": "completed", "exitCode": 0,
                                  "finalMessage": "ok", "touchedFiles": [],
                                  "error": None})
        row, state = fxmod._run_row(fxmod.load_run("inc"), time.time(), {})
        self.assertEqual(state, "incomplete")
        self.assertIn(" incomplete ", row)
        self.assertEqual(fxmod.load_run("inc")["state"], "running")
        # Cut-off run
        fxmod.save_run(self.running_rec("cut", print_timeout_s=1800))
        self.write_result("cut", {
            "status": "completed", "exitCode": 0, "finalMessage": "partial",
            "touchedFiles": [], "error": None,
            "startedAt": "2026-04-01T10:00:00Z",
            "finishedAt": "2026-04-01T10:30:00Z",
        })
        row, state = fxmod._run_row(fxmod.load_run("cut"), time.time(), {})
        self.assertEqual(state, "timeout")
        self.assertIn(" timeout ", row)
        self.assertEqual(fxmod.load_run("cut")["state"], "running")

    def test_watch_ends_on_incomplete(self):
        fxmod = self.fxmod()
        fxmod.process_table = lambda: []
        fxmod.save_run(self.running_rec("a", via="codex",
                                        outputs=["missing.json"]))
        self.write_result("a", {"status": "completed", "exitCode": 0,
                                "finalMessage": "ok", "touchedFiles": [],
                                "error": None})
        ended = fxmod._watch_ended(fxmod.load_run("a"), time.time())
        self.assertEqual(ended, ("incomplete", "missing output: missing.json"))
        # End-to-end CLI check: fx watch terminates on incomplete.
        self.write("b.md", "# brief\n")
        p = self.start("w", "done", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--output", "missing.json",
                       env={"FAKE_RELAY_FAST": "1"})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        watch = self.fx("watch", "w", env={"FX_WATCH_POLL": "0.1", "FX_LINGER": "0"})
        self.assertEqual(watch.returncode, 0, watch.stdout + watch.stderr)
        self.assertIn("ended: incomplete (missing output:", watch.stdout)

    def test_digest_incomplete_kill_skipped_says_not_killed(self):
        fxmod = self.fxmod()
        now = time.time()
        fxmod.save_run(self.running_rec(
            "a", via="codex", state="incomplete",
            verdict="missing output: report.json",
            started_at=now - 30, ended_at=now, kill_skipped=True))
        line = fxmod.digest(fxmod.load_run("a"))
        self.assertIn("NOT killed", line)
        self.assertIn("fx kill a", line)

    def test_readonly_run_record_without_result_readonly_stays_done(self):
        # Real codex/grok/opencode relays omit readOnly from result.json, so
        # cmd_run records read_only in run.json to protect --read-only runs.
        self.write("b.md", "# brief\n")
        p = self.start("ro", "done", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--read-only", "--output", "missing.json",
                       env={"FAKE_RELAY_FAST": "1"})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        fxmod = self.fxmod()
        rec = fxmod.load_run("ro")
        self.assertTrue(rec.get("read_only"))
        # Strip readOnly from result.json to simulate codex/grok/opencode.
        fxmod.process_table = lambda: []
        self.write_result("ro", {"status": "completed", "exitCode": 0,
                                 "finalMessage": "ok", "touchedFiles": [],
                                 "error": None})
        self.assertEqual(fxmod.evaluate(fxmod.load_run("ro"), time.time()),
                         ("done", ""))

    def test_unreadable_ps_cutoff_and_incomplete(self):
        fxmod = self.fxmod()
        fxmod.process_table = lambda: None
        fxmod.save_run(self.running_rec("cut", print_timeout_s=60))
        self.write_result("cut", {
            "status": "completed", "exitCode": 0, "finalMessage": "partial",
            "touchedFiles": [], "error": None,
            "startedAt": "2026-04-01T10:00:00Z",
            "finishedAt": "2026-04-01T10:01:00Z",
        })
        self.assertEqual(
            fxmod.evaluate(fxmod.load_run("cut"), time.time()),
            ("timeout", "agy stopped at its print limit of 60s; the work is partial"))
        fxmod.save_run(self.running_rec("inc", via="codex",
                                        outputs=["missing.json"]))
        self.write_result("inc", {"status": "completed", "exitCode": 0,
                                  "finalMessage": "ok", "touchedFiles": [],
                                  "error": None})
        state, verdict = fxmod.evaluate(fxmod.load_run("inc"), time.time())
        self.assertEqual((state, verdict),
                         ("incomplete", "missing output: missing.json"))
        stored = fxmod.finish(fxmod.load_run("inc"), state, verdict)
        self.assertTrue(stored.get("kill_skipped"))
        self.assertIn("NOT killed", fxmod.digest(stored))

    def test_edge_cases_cutoff_and_missing_outputs(self):
        fxmod = self.fxmod()
        fxmod.process_table = lambda: []
        # Non-positive print_timeout_s ignored; float integer formats cleanly.
        for name, pt, expected in [
            ("zero", 0, ("done", "")),
            ("neg", -10, ("done", "")),
            ("flt", 1800.0,
             ("timeout", "agy stopped at its print limit of 1800s; the work is partial")),
        ]:
            fxmod.save_run(self.running_rec(name, print_timeout_s=pt))
            self.write_result(name, {
                "status": "completed", "exitCode": 0, "finalMessage": "x",
                "touchedFiles": [], "error": None,
                "startedAt": "2026-04-01T10:00:00",
                "finishedAt": "2026-04-01T10:30:00Z",
            })
            self.assertEqual(fxmod.evaluate(fxmod.load_run(name), time.time()),
                             expected, name)
        # Directory at output path is treated as missing; non-list outputs ignored.
        os.makedirs(os.path.join(self.dir, "out_dir"), exist_ok=True)
        fxmod.save_run(self.running_rec("dir", via="codex", outputs=["out_dir"]))
        self.write_result("dir", {"status": "completed", "exitCode": 0,
                                  "finalMessage": "ok", "touchedFiles": [],
                                  "error": None})
        self.assertEqual(fxmod.evaluate(fxmod.load_run("dir"), time.time()),
                         ("incomplete", "missing output: out_dir"))
        fxmod.save_run(self.running_rec("badout", via="codex",
                                        outputs="not-a-list.json"))
        self.write_result("badout", {"status": "completed", "exitCode": 0,
                                     "finalMessage": "ok", "touchedFiles": [],
                                     "error": None})
        self.assertEqual(fxmod.evaluate(fxmod.load_run("badout"), time.time()),
                         ("done", ""))


if __name__ == "__main__":
    unittest.main(verbosity=1)

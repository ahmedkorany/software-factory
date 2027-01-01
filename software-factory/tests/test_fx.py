#!/usr/bin/env python3
"""End-to-end tests for fx and the merge guard, against a fake gh. Run: python3 tests/test_fx.py"""
import selectors
import argparse
import base64
import contextlib
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import pty
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FX = os.path.join(ROOT, "scripts", "fx")
FAKE = os.path.join(ROOT, "tests", "fake_gh.py")
GUARD = os.path.join(ROOT, "hooks", "merge_guard.py")

PLAN = """# Invoices Implementation Plan

### Task 1: Schema
Create the schema.

### Task 2: API
Build the API.

### Task 3: UI list
List page.

### Task 4: Export
CSV export.

```json fx-tasks
{"tasks": [
 {"id": "T1", "title": "Schema", "priority": "P2", "size": "S", "depends_on": [], "files": ["db/schema.sql"]},
 {"id": "T2", "title": "API", "priority": "P0", "size": "M", "depends_on": ["T1"], "files": ["api/inv.py"]},
 {"id": "T3", "title": "UI list", "priority": "P1", "size": "M", "depends_on": ["T1"], "files": ["ui/list.tsx", "api/inv.py"]},
 {"id": "T4", "title": "Export", "priority": "P3", "size": "S", "depends_on": [], "files": ["api/export.py"]}
]}
```
"""


UC_PATH = "use-cases/UC-012-subscribe.md"
TC_PATH = "qa/test-cases/UC-012/TC-ios-012-01.md"
UC12 = """---
id: UC-012
title: Subscribe to premium
area: monetization
status: active
platforms: [ios, android]
specs: [specs/premium.md]
---
Goal: a free user unlocks premium.
Acceptance:
- AC1 premium unlocks within 5 s
- AC2 ads disappear for premium users
"""
TC_IOS = """---
id: TC-ios-012-01
verifies: [UC-012.AC1, UC-012.AC2]
platform: ios
type: e2e
priority: P1
automation: .maestro/subscribe.yaml   # or none
status: active
known-failing: null
---
Pre: free account, Arabic UI
1. Open Premium → plans shown · AR "اشترك الآن" / EN "Subscribe now"
2. Tap Monthly → premium badge in 5 s, no ads on Home
"""


class FxBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.state = os.path.join(self.dir, "gh.json")
        subprocess.run(["git", "init", "-q", "-b", "feat"], cwd=self.dir, check=True)
        os.makedirs(os.path.join(self.dir, "docs/superpowers/plans"))
        self.plan = "docs/superpowers/plans/2026-10-26-invoices.md"
        open(os.path.join(self.dir, self.plan), "w").write(PLAN)
        open(os.path.join(self.dir, "spec.md"), "w").write("# Invoices\n\nWhat we build.\n")

    def fx(self, *args, ok=True, env=None):
        # the developer's own preferences, tokens, session and delegation mark never reach a test
        base = {k: v for k, v in os.environ.items()
                if k not in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
                             "FX_DELEGATED", "CLAUDE_CODE_SESSION_ID")}
        base["XDG_CONFIG_HOME"] = os.path.join(self.dir, "xdg")
        env = dict(base, FX_GH=FAKE, FAKE_GH_STATE=self.state, FX_WRITE_DELAY="0", FX_CLOSE_WAIT="0", **(env or {}))
        for key in [k for k, v in env.items() if v is None]:
            del env[key]
        # Rate-limit tests exercise the real backoff calculation without waiting on the clock.
        runner = ("import runpy, sys, time; sleep = time.sleep; "
                  "time.sleep = lambda seconds: sleep(seconds) if seconds < 60 else None; "
                  "sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')")
        p = subprocess.run([sys.executable, "-c", runner, FX, *args], cwd=self.dir, capture_output=True,
                           text=True, env=env)
        if ok is True:
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p

    def fake_ssh(self, **hosts):
        """An `ssh` that only answers `-G -- <host>` from this table, and the PATH that finds it first."""
        self.write("sshbin/ssh", f"#!{sys.executable}\nimport sys\nopen({os.path.join(self.dir, 'ssh.log')!r}, 'a')"
                   ".write(repr(sys.argv[1:]) + '\\n')\n"
                   f"hosts = {hosts!r}\nif sys.argv[1:3] != ['-G', '--'] or len(sys.argv) != 4:\n    sys.exit(97)\n"
                   "name = hosts.get(sys.argv[3], sys.argv[3])\nif not name:\n    sys.exit(255)\n"
                   "print('user git\\nhostname ' + name + '\\nport 22')\n")
        os.chmod(os.path.join(self.dir, "sshbin/ssh"), 0o755)
        return {"PATH": os.path.join(self.dir, "sshbin") + os.pathsep + os.environ["PATH"]}

    def st(self):
        return json.load(open(self.state))

    def patch_state(self, **kw):
        s = self.st() if os.path.exists(self.state) else {}
        s.update(kw)
        json.dump(s, open(self.state, "w"))

    def qa_pass(self, sha):
        s = self.st()
        s["statuses"].append({"context": "factory/qa", "state": "success", "sha": sha})
        json.dump(s, open(self.state, "w"))

    def report(self, sha):
        """A QA report comment for `sha` (author_association defaults to COLLABORATOR, like fx's own)."""
        s = self.st()
        s.setdefault("issue_comments", []).append(
            {"id": 800 + len(s["issue_comments"]), "issue": "77",
             "body": f"<!-- fx-qa sha={sha} -->\n<!-- fx:cases {{}} -->\n## 🧪 QA report — PASS\n",
             "user": {"login": "factory-bot"}})
        json.dump(s, open(self.state, "w"))

    def side(self):
        return json.load(open(os.path.join(self.dir, self.plan.replace(".md", ".fx.json"))))

    def board(self):
        self.patch_state()
        self.fx("board-setup", "--project", "3")

    def write(self, rel, text):
        p = os.path.join(self.dir, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8", newline="") as f:
            f.write(text)

    def _plain(self, n, state="OPEN", labels=()):
        s = self.st() if os.path.exists(self.state) else {}
        s.setdefault("issues", {})
        s["issues"][str(n)] = dict(number=n, id=1000 + n, title=f"bug {n}", body="", labels=list(labels), state=state,
                                   html_url=f"https://github.com/acme/app/issues/{n}")
        json.dump(s, open(self.state, "w"))

    def _plain_lane(self, n):
        opts = {v: k for k, v in json.load(open(os.path.join(self.dir, ".factory/config.json")))["board"]["options"].items()}
        item = self.st().get("items", {}).get(f"I_{n}")
        return opts.get(item.get("option")) if item else None



class FxTest(FxBase):
    # ---------------------------------------------------------------- tests
    def test_setup_and_free_private_fallback(self):
        out = self.fx("setup").stdout
        self.assertIn("conversation resolution required", out)
        prot = self.st()["protection"]
        self.assertTrue(prot["required_conversation_resolution"])
        self.assertTrue(prot["enforce_admins"])
        self.assertEqual(prot["required_status_checks"]["contexts"], ["factory/review-gate"])
        self.patch_state(free_private=True)
        p = self.fx("setup", ok=None)
        self.assertEqual(p.returncode, 2)
        self.assertIn("NOT APPLIED", p.stdout)

    def test_spec_create_then_update(self):
        self.assertIn("spec #1 created", self.fx("spec", "spec.md").stdout)
        self.assertIn("spec #1 updated", self.fx("spec", "spec.md").stdout)
        self.assertEqual(len(self.st()["issues"]), 1)
        self.assertTrue(self.st()["issues"]["1"]["title"].startswith("Spec: Invoices"))

    def test_tasks_waves_priority_parallel_and_idempotent(self):
        self.fx("spec", "spec.md")
        out = self.fx("tasks", self.plan, "--spec", "1").stdout
        s = self.st()
        side = json.load(open(os.path.join(self.dir, self.plan.replace(".md", ".fx.json"))))
        t = side["tasks"]
        self.assertEqual(t["T1"]["wave"], 1)
        self.assertEqual(t["T2"]["wave"], 2)
        self.assertEqual(t["T1"]["priority"], "P0", "blocker inherits P0 from T2")
        self.assertEqual(t["T4"]["priority"], "P3")
        lab = {k: s["issues"][str(v["number"])]["labels"] for k, v in t.items()}
        self.assertIn("parallel-conflict", lab["T2"])  # T2/T3 share api/inv.py in wave 2
        self.assertIn("parallel-conflict", lab["T3"])
        self.assertIn("parallel-ok", lab["T1"])
        self.assertIn("wave:2", lab["T2"])
        self.assertEqual(len(s["deps"]), 2)  # T2<-T1, T3<-T1
        self.assertIn([side["plan_issue"]["number"], t["T1"]["id"]], s["subs"])
        self.assertIn([1, side["plan_issue"]["id"]], s["subs"])  # plan under spec
        body = s["issues"][str(t["T2"]["number"])]["body"]
        self.assertIn(f"#{t['T1']['number']} (T1)", body)
        self.assertIn("Build the API.", body)
        plan_text = open(os.path.join(self.dir, self.plan)).read()
        self.assertIn(f"### Task 2: API (#{t['T2']['number']})", plan_text)
        self.assertIn("4 tasks · 2 waves", out)
        n_before = len(s["issues"])
        self.fx("tasks", self.plan, "--spec", "1")
        s2 = self.st()
        self.assertEqual(len(s2["issues"]), n_before, "rerun must not duplicate issues")
        self.assertEqual(len(s2["deps"]), 2, "rerun must not duplicate links")
        self.assertEqual(open(os.path.join(self.dir, self.plan)).read().count("(#"), 4)

    def test_cycle_and_unknown_dep_rejected(self):
        bad = PLAN.replace('"depends_on": []', '"depends_on": ["T2"]', 1)
        open(os.path.join(self.dir, self.plan), "w").write(bad)
        p = self.fx("tasks", self.plan, ok=None)
        self.assertEqual(p.returncode, 3)
        self.assertIn("cycle", p.stderr)
        open(os.path.join(self.dir, self.plan), "w").write(PLAN.replace('["T1"]', '["T9"]', 1))
        self.assertIn("unknown task T9", self.fx("tasks", self.plan, ok=None).stderr)

    def test_ready_batches_claim_and_unblock(self):
        self.fx("tasks", self.plan)
        side = json.load(open(os.path.join(self.dir, self.plan.replace(".md", ".fx.json"))))
        n = {k: v["number"] for k, v in side["tasks"].items()}
        out = self.fx("ready").stdout
        self.assertIn(f"batch 1 (parallel): #{n['T1']} T1 P0", out)
        self.assertIn(f"#{n['T4']} T4", out.splitlines()[0])
        self.assertIn("blocked:", out)
        self.fx("claim", str(n["T1"]))
        self.assertIn("in progress", self.fx("ready").stdout)
        s = self.st(); s["issues"][str(n["T1"])]["state"] = "CLOSED"; json.dump(s, open(self.state, "w"))
        out = self.fx("ready").stdout
        # T2 and T3 both unblocked but share a file -> separate batches, P0 first
        self.assertIn(f"batch 1 (parallel): #{n['T2']} T2 P0", out)
        lines = out.splitlines()
        self.assertTrue(any(f"#{n['T3']} T3" in l and l.startswith("batch 2") for l in lines), out)

    def test_pr_body_format(self):
        self.fx("spec", "spec.md")
        self.fx("tasks", self.plan, "--spec", "1")
        side = json.load(open(os.path.join(self.dir, self.plan.replace(".md", ".fx.json"))))
        n1, n4 = side["tasks"]["T1"]["number"], side["tasks"]["T4"]["number"]
        open(os.path.join(self.dir, "sum.md"), "w").write("- Added schema and export\n- Tests pass")
        out = self.fx("pr", str(n1), str(n4), "--summary-file", "sum.md").stdout
        self.assertIn("pull/77", out)
        s = self.st()
        self.assertIn(f"- Closes #{n1} — **T1** Schema", s["pr_body"])
        self.assertIn(f"- Closes #{n4} — **T4** Export", s["pr_body"])
        self.assertIn("Spec: #1", s["pr_body"])
        self.assertTrue(s["pr_title"].startswith("[T1, T4] Added schema"))
        self.fx("pr", "--refs", "1", "--title", "docs: spec", "--summary-file", "sum.md")
        self.assertIn("- Refs #1", self.st()["pr_body"])

    def test_pr_title_strips_markdown_and_cuts_at_word_boundary(self):
        self.fx("spec", "spec.md")
        self.fx("tasks", self.plan, "--spec", "1")
        side = json.load(open(os.path.join(self.dir, self.plan.replace(".md", ".fx.json"))))
        n1 = side["tasks"]["T1"]["number"]
        open(os.path.join(self.dir, "sum.md"), "w").write(
            "- **What:** hard rules (factory/SKILL.md): stop every background task the agent started\n- more")
        self.fx("pr", str(n1), "--summary-file", "sum.md")
        title = self.st()["pr_title"]
        self.assertNotIn("*", title)
        self.assertTrue(title.startswith("[T1] What: hard rules"))
        core = title[len("[T1] "):]
        self.assertLessEqual(len(core), 60, title)
        self.assertTrue(title.endswith("…"), title)
        self.assertNotIn("`", title)

    def test_pr_refresh_filters_forks_and_refuses_ambiguous_matches(self):
        def row(n, fork=False, base="main"):
            return dict(number=n, url=f"https://github.com/acme/app/pull/{n}", state="OPEN",
                        headRefName="feat", baseRefName=base, isCrossRepository=fork)

        self.patch_state(pr_create_exists=True, pr_history=[row(75, fork=True), row(76, base="release"), row(77)])
        self.assertIn("pull/77", self.fx("pr", "--refs", "12").stdout)
        self.patch_state(calls=[], pr_history=[row(75, fork=True), row(77), row(78)])
        p = self.fx("pr", "--refs", "12", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("#77", p.stderr)
        self.assertIn("#78", p.stderr)
        self.assertFalse(any(c[:2] == ["pr", "edit"] for c in self.st()["calls"]))

    def test_pr_updates_existing_open_pr(self):
        self.fx("spec", "spec.md")
        self.fx("tasks", self.plan, "--spec", "1")
        side = json.load(open(os.path.join(self.dir, self.plan.replace(".md", ".fx.json"))))
        n1 = side["tasks"]["T1"]["number"]
        open(os.path.join(self.dir, "sum.md"), "w").write("- Added schema and export\n")
        self.assertIn("pull/77", self.fx("pr", str(n1), "--summary-file", "sum.md").stdout)
        s = self.st()
        s["pr_body"] += "\n## Rollout\nOwner rollout plan\n"
        s["pr_create_exists"] = True
        s["pr_heads"] = {"77": "feat"}
        json.dump(s, open(self.state, "w"))
        open(os.path.join(self.dir, "sum.md"), "w").write("- Added schema, index, and export\n")
        out = self.fx("pr", str(n1), "--summary-file", "sum.md",
                      "--title", "Custom title").stdout
        self.assertIn("pull/77", out)
        self.assertIn("updated", out)
        s = self.st()
        self.assertEqual(s["pr_title"], "Custom title")
        self.assertIn("Added schema, index, and export", s["pr_body"])
        self.assertIn("## Rollout\nOwner rollout plan", s["pr_body"])
        self.assertEqual(s["pr_body"].count("## Summary"), 1)
        self.assertEqual(s["pr_body"].count("## Tasks"), 1)

    def test_pr_refresh_drops_old_fx_sections_and_summary_headings(self):
        self.fx("spec", "spec.md")
        self.fx("tasks", self.plan, "--spec", "1")
        side = json.load(open(os.path.join(self.dir, self.plan.replace(".md", ".fx.json"))))
        n1 = side["tasks"]["T1"]["number"]
        with open(os.path.join(self.dir, "sum.md"), "w") as f:
            f.write("- First cut\n\n## Notes\nold note\n")
        self.fx("pr", str(n1), "--summary-file", "sum.md", "--no-behavior-change", "refactor only")
        s = self.st()
        s["pr_body"] += "\n## Rollout\nOwner rollout plan\n"
        s["pr_create_exists"] = True
        s["pr_heads"] = {"77": "feat"}
        with open(self.state, "w") as f:
            json.dump(s, f)
        with open(os.path.join(self.dir, "sum.md"), "w") as f:
            f.write("- Second cut\n")
        self.assertIn("updated", self.fx("pr", str(n1), "--summary-file", "sum.md").stdout)
        body = self.st()["pr_body"]
        self.assertNotIn("old note", body)
        self.assertEqual(body.count("fx:nbc"), 1)  # kept once, never duplicated
        self.assertIn("## Rollout\nOwner rollout plan", body)
        self.assertIn("Second cut", body)

    def _refresh_setup(self, extra_args=()):
        self.fx("spec", "spec.md")
        self.fx("tasks", self.plan, "--spec", "1")
        side = json.load(open(os.path.join(self.dir, self.plan.replace(".md", ".fx.json"))))
        n1 = side["tasks"]["T1"]["number"]
        with open(os.path.join(self.dir, "sum.md"), "w") as f:
            f.write("- First cut\n\n## Notes\nold note\n")
        self.fx("pr", str(n1), "--summary-file", "sum.md", *extra_args)
        return n1

    def _refresh(self, n1, body_edit, *args):
        s = self.st()
        s["pr_body"] = body_edit(s["pr_body"])
        s["pr_create_exists"] = True
        s["pr_heads"] = {"77": "feat"}
        with open(self.state, "w") as f:
            json.dump(s, f)
        with open(os.path.join(self.dir, "sum.md"), "w") as f:
            f.write("- Second cut\n")
        self.assertIn("updated", self.fx("pr", str(n1), "--summary-file", "sum.md", *args).stdout)
        return self.st()["pr_body"]

    def test_pr_refresh_keeps_owner_section_right_after_summary(self):
        n1 = self._refresh_setup()
        body = self._refresh(n1, lambda b: b.replace("## Tasks", "## Test plan\nowner steps\n\n## Tasks", 1))
        self.assertIn("## Test plan\nowner steps", body)
        self.assertNotIn("old note", body)
        self.assertEqual(body.count("<!-- fx:summary-end -->"), 1)

    def test_pr_refresh_keeps_no_behavior_change_declaration(self):
        n1 = self._refresh_setup(("--no-behavior-change", "refactor only"))
        body = self._refresh(n1, lambda b: b)
        self.assertEqual(body.count("<!-- fx:nbc refactor only -->"), 1)
        self.assertEqual(body.count("## No behavior change"), 1)
        self.assertLess(body.index("## No behavior change"), body.index("## Merge policy"))

    def test_pr_title_keeps_code_spans_and_whole_last_word(self):
        mod = _load_fx_module("fx_pr_title_mod")
        self.assertEqual(mod.pr_title_from_summary("- **What:** fix `__init__` ordering"),
                         "What: fix __init__ ordering")
        self.assertEqual(mod.pr_title_from_summary("x" * 54 + " word more words"), "x" * 54 + " word…")

    def test_review_post_inline_filelevel_nits_and_own_pr_fallback(self):
        patch = "@@ -0,0 +1,3 @@\n+a\n+b\n+c"
        self.patch_state(files=[{"filename": "api/inv.py", "patch": patch}], own_pr=True)
        findings = {"summary": "Two issues.", "findings": [
            {"path": "api/inv.py", "line": 2, "severity": "major", "title": "Missing auth", "body": "x"},
            {"path": "api/inv.py", "line": 99, "severity": "minor", "title": "Edge", "body": "y"},
            {"path": "other.py", "line": 1, "severity": "critical", "title": "Secret", "body": "z"},
            {"path": "api/inv.py", "line": 1, "severity": "nit", "title": "Naming", "body": "n"},
            {"path": "api/inv.py", "line": 3, "severity": "minor", "title": "Dropped", "body": "d", "status": "dropped"}]}
        open(os.path.join(self.dir, "f.json"), "w").write(json.dumps(findings))
        out = self.fx("review-post", "77", "f.json").stdout
        self.assertIn("1 inline + 2 file-level threads, 1 nits", out)
        s = self.st()
        rv = s["reviews"][0]
        self.assertEqual(rv["event"], "COMMENT")  # fell back from REQUEST_CHANGES on own PR
        self.assertIn("<!-- fx-review sha=fff0000aaa1111", rv["body"])
        self.assertIn("Naming", rv["body"])
        self.assertEqual(rv["comments"][0]["line"], 2)
        self.assertTrue(all(c["subject_type"] == "file" for c in s["comments"]))
        self.assertTrue(s["comments"][0]["body"].startswith("**[critical] Secret**"))  # severity order

    def test_review_post_refuses_disputed_findings_and_posts_nothing(self):
        patch = "@@ -0,0 +1,3 @@\n+a\n+b\n+c"
        self.patch_state(files=[{"filename": "api/inv.py", "patch": patch}])
        findings = {"summary": "s", "findings": [
            {"path": "api/inv.py", "line": 2, "severity": "major", "title": "Kept one", "body": "x"},
            {"path": "api/inv.py", "line": 3, "severity": "minor", "title": "Still disputed", "body": "y", "status": "disputed"}]}
        open(os.path.join(self.dir, "f.json"), "w").write(json.dumps(findings))
        p = self.fx("review-post", "77", "f.json", ok=None)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("disputed", p.stderr)
        self.assertIn("Still disputed", p.stderr)
        self.assertEqual(self.st().get("reviews", []), [])   # refused before any gh call
        self.assertEqual(self.st().get("comments", []), [])

    def _gql_calls(self):
        return sum(1 for c in self.st()["calls"] if c[:2] == ["api", "graphql"])

    def test_successful_response_mentioning_rate_limit_is_not_retried(self):
        th = self._threads(False)
        th[0]["comments"]["nodes"][0]["body"] = "**[major] Bug** handle the API rate limit (HTTP 429) here"
        self.patch_state(files=[{"filename": "a.py", "patch": "@@ -0,0 +1 @@\n+a"}], threads=th)
        p = self.fx("threads", "77", env={"FX_RETRY_BASE": "5"})  # the old code retried 3 times on the words alone
        self.assertNotIn("waiting", p.stderr)
        self.assertEqual(self._gql_calls(), 1)

    def test_real_rate_limit_retries_says_so_and_succeeds(self):
        self.patch_state(files=[{"filename": "a.py", "patch": "@@ -0,0 +1 @@\n+a"}], threads=self._threads(False),
                         gql_fail_first=2)
        p = self.fx("threads", "77", env={"FX_RETRY_BASE": "0.05"})
        self.assertIn("fx: GitHub rate limit, waiting 60s (retry 1/3)", p.stderr)
        self.assertIn("(retry 2/3)", p.stderr)
        self.assertEqual(self._gql_calls(), 3)
        self.assertIn("1 unresolved", p.stdout)

    def test_persistent_rate_limit_gives_up_after_three_retries(self):
        self.patch_state(files=[{"filename": "a.py", "patch": "@@ -0,0 +1 @@\n+a"}], threads=self._threads(False),
                         gql_fail_first=99)
        p = self.fx("threads", "77", ok=None, env={"FX_RETRY_BASE": "0.01"})
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(p.stderr.count("fx: GitHub rate limit, waiting"), 3)
        self.assertEqual(self._gql_calls(), 4)

    def _threads(self, *resolved):
        return [{"id": f"PRRT_{i}", "isResolved": r, "isOutdated": False, "path": "a.py", "line": 3,
                 "comments": {"nodes": [{"body": "**[major] Bug** text", "author": {"login": "bot"}}]}}
                for i, r in enumerate(resolved)]

    def test_gate_reply_merge(self):
        self.patch_state(files=[{"filename": "api/x.py", "patch": "@@ -0,0 +1 @@\n+a"}],
                         threads=self._threads(False, False))
        p = self.fx("gate", "77", ok=None)
        self.assertEqual(p.returncode, 1)
        self.assertIn("no factory review", p.stdout)
        self.assertIn("2 unresolved", p.stdout)
        self.assertEqual(self.st()["statuses"][-1]["state"], "failure")
        self.assertIn("refused", self.fx("merge", "77", ok=None).stdout)
        self.assertEqual(self.st()["merged"], [])
        open(os.path.join(self.dir, "f.json"), "w").write('{"summary":"ok","findings":[]}')
        self.fx("review-post", "77", "f.json")
        self.assertIn("2 unresolved / 2", self.fx("threads", "77").stdout)
        self.assertEqual(self.fx("reply", "77", "PRRT_0", "--fixed", "deadbeef", ok=None).returncode, 3)
        self.fx("reply", "77", "PRRT_0", "--fixed", "abc1234")
        self.assertEqual(self.fx("reply", "77", "PRRT_1", "--ig", "x", ok=None).returncode, 2)  # no abbreviations
        self.fx("reply", "77", "PRRT_1", "--ignore", "out of scope for v1")
        s = self.st()
        self.assertIn("Fixed in abc1234def", s["replies"][0][1])
        self.assertIn("Waived by the owner: out of scope", s["replies"][1][1])
        self.patch_state(checks=[{"name": "ci", "bucket": "fail"}])
        self.assertIn("failing checks: ci", self.fx("gate", "77", ok=None).stdout)
        self.patch_state(checks=[{"name": "ci", "bucket": "pass"}])
        self.assertIn("QA not run on the latest commit", self.fx("gate", "77", ok=None).stdout)
        self.qa_pass("fff0000aaa1111")
        self.assertIn("PASS", self.fx("gate", "77").stdout)
        self.assertEqual(self.st()["statuses"][-1]["state"], "success")
        self.assertIn("merged #77", self.fx("merge", "77").stdout)
        self.assertEqual(self.st()["merged"], ["77"])

    def test_docs_folder_is_docs_only_whatever_its_case(self):
        self.patch_state(files=[{"filename": "Docs/guide.md", "patch": "@@ -0,0 +1 @@\n+a"}])
        self.assertIn("PASS", self.fx("gate", "77").stdout)

    def test_docs_lookalike_folder_is_not_docs_only(self):
        self.patch_state(files=[{"filename": "docs-site/app.py", "patch": "@@ -0,0 +1 @@\n+a"}])
        self.assertNotIn("PASS", self.fx("gate", "77", ok=False).stdout)

    def test_tasks_with_no_dependencies_at_all(self):
        flat = PLAN.replace('"depends_on": ["T1"]', '"depends_on": []')
        open(os.path.join(self.dir, self.plan), "w").write(flat)
        out = self.fx("tasks", self.plan)
        self.assertNotIn("Traceback", out.stderr)
        self.assertIn("4 tasks", out.stdout)
        self.assertEqual(self.st()["deps"], [])

    def test_hung_label_create_does_not_hang_fx(self):
        self.fx("tasks", self.plan)
        self.patch_state(label_hang=True)
        t0 = time.time()
        out = self.fx("claim", "2", env={"FX_LABEL_TIMEOUT": "1"})
        self.assertIn("claimed #2", out.stdout)
        self.assertLess(time.time() - t0, 15, "fx waited for the hung label call")

    def test_hung_gh_call_times_out_with_a_clear_error(self):
        self.patch_state(issue_hang=True)
        p = self.fx("close", "1", env={"FX_GH_TIMEOUT": "1"}, ok=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("timed out", p.stderr + p.stdout)
        self.assertNotIn("Traceback", p.stderr)

    def test_close_closes_issues_as_completed_or_not_planned(self):
        self.fx("tasks", self.plan)
        out = self.fx("close", "2").stdout
        self.assertIn("closed #2", out)
        i = self.st()["issues"]["2"]
        self.assertEqual((i["state"], i.get("state_reason")), ("closed", "completed"))
        self.fx("close", "3", "4", "--not-planned")
        self.assertEqual(self.st()["issues"]["4"]["state_reason"], "not_planned")

    def test_close_refuses_pull_requests_and_unknown_issues(self):
        self.patch_state(pr_numbers=[77])
        p = self.fx("close", "77", ok=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("pull request", p.stderr + p.stdout)
        self.assertNotEqual(self.fx("close", "999", ok=False).returncode, 0)

    def test_docs_only_pr_needs_no_review(self):
        self.patch_state(files=[{"filename": "docs/superpowers/plans/p.md", "patch": "@@ -0,0 +1 @@\n+a"}])
        self.assertIn("PASS", self.fx("gate", "77").stdout)


    def test_stale_review_needs_fix_citation(self):
        self.patch_state(files=[{"filename": "api/x.py", "patch": "@@ -0,0 +1 @@\n+a"}], head="abc1234def5678",
                         threads=[])
        open(os.path.join(self.dir, "f.json"), "w").write('{"summary":"ok","findings":[]}')
        self.fx("review-post", "77", "f.json")           # reviewed at abc1234
        self.patch_state(head="fff0000aaa1111")           # a new commit was pushed afterwards
        out = self.fx("gate", "77", ok=None).stdout
        self.assertIn("1 commit(s) since the last review", out)
        t = {"id": "PRRT_9", "isResolved": True, "isOutdated": False, "path": "a.py", "line": 1,
             "comments": {"nodes": [{"body": "**[major] Bug**", "author": {"login": "bot"}},
                                    {"body": "✅ Fixed in fff0000aaa.", "author": {"login": "me"}}]}}
        self.patch_state(threads=[t])
        self.qa_pass("fff0000aaa1111")
        self.assertIn("PASS", self.fx("gate", "77").stdout)
        self.patch_state(head="eee9999bbb2222", commits=[{"oid": "eee9999bbb2222", "messageHeadline": "rebased"}])
        self.assertIn("rewritten", self.fx("gate", "77", ok=None).stdout)

    def test_empty_file_list_is_not_docs_only(self):
        self.patch_state(files=[])
        self.assertIn("no factory review", self.fx("gate", "77", ok=None).stdout)

    def test_merge_queue_requires_a_fresh_merged_state(self):
        self._plain(5, labels=["factory"])
        self.board()
        self.patch_state(files=[{"filename": "docs/a.md"}], closing=[5], merge_queue=True,
                         closes_on_merge=[5], calls=[], lane_sets=[])
        p = self.fx("merge", "77", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertEqual(p.stdout.strip(), "queued, not merged yet")
        state = self.st()
        self.assertEqual(state["issues"]["5"]["state"], "OPEN")
        self.assertFalse(state.get("issue_comments"))
        self.assertFalse(state.get("lane_sets"))
        i = next(i for i, c in enumerate(state["calls"]) if c[:2] == ["pr", "merge"])
        self.assertEqual(sum(c[:2] == ["pr", "view"] for c in state["calls"][i + 1:]), 3)
        self.patch_state(queued=None, queue_state_reads=2, calls=[])
        self.assertIn("merged #77", self.fx("merge", "77").stdout)
        calls = self.st()["calls"]
        i = next(i for i, c in enumerate(calls) if c[:2] == ["pr", "merge"])
        self.assertEqual(sum(c == ["pr", "view", "77", "--json", "state"] for c in calls[i + 1:]), 2)
        self.assertTrue(self.st().get("issue_comments"))

    def test_merge_closes_linked_and_marked_issues_on_a_non_default_base(self):
        for n in (5, 6, 7):
            self._plain(n)
        self.patch_state(files=[{"filename": "docs/a.md"}], base_branch="release",
                         pr_body="Closes #7\n<!-- fx:pr 5,6 -->", closing=[5, 6, 7],
                         manual_closing=[6], closes_on_merge=[5, 6, 7])
        self.assertIn("merged #77", self.fx("merge", "77").stdout)
        self.assertEqual([self.st()["issues"][str(n)]["state"] for n in (5, 6, 7)],
                         ["closed", "closed", "OPEN"])

    def bookkeeping(self, *issues):
        """What a merge leaves on each issue: (state, merged report entries, lane events)."""
        s, out = self.st(), {}
        for n in issues:
            bodies = [c["body"] for c in s.get("issue_comments", []) if c["issue"] == str(n)]
            out[n] = (s["issues"][str(n)]["state"].lower(), sum(b.count('"event": "merged"') for b in bodies),
                      sum(len(json.loads(b.split("<!-- fx:status ", 1)[1].rsplit(" -->", 1)[0])["events"])
                          for b in bodies if "<!-- fx:status " in b))
        return out

    def test_late_merge_is_finished_once_without_gate_status_or_merge_call(self):
        """A queued PR that GitHub merged later: fx merge finishes the reports, issues, lanes and board, once."""
        for n in (5, 6, 7):
            self._plain(n, labels=["factory", "lane:quick"])
        self.board()
        self.patch_state(files=[{"filename": "src/a.py"}], base_branch="release", pr_body="Closes #7\n<!-- fx:pr 5,6 -->",
                         closing=[7], merged=["77"], calls=[], statuses=[])
        p = self.fx("merge", "77")
        self.assertIn("#77 was already merged", p.stdout)
        self.assertIn("did not check the gate", p.stdout)
        self.assertNotIn("merged #77 (", p.stdout)
        self.assertIn("closed #5 #6 (completed)", p.stdout)
        done = {5: ("closed", 1, 1), 6: ("closed", 1, 1), 7: ("open", 0, 0)}
        self.assertEqual(self.bookkeeping(5, 6, 7), done)
        s = self.st()
        self.assertEqual(s["statuses"], [])
        self.assertEqual([c for c in s["calls"] if c[:2] == ["pr", "merge"]], [])
        reports = [c["body"] for c in s["issue_comments"] if "<!-- fx:report -->" in c["body"]]
        self.assertEqual(len(reports), 2, s["issue_comments"])
        for body in reports:
            self.assertIn("was already merged", body)
            self.assertIn("did not check the gate", body)
        self.assertEqual([self._plain_lane(n) for n in (5, 6, 7)], ["Done", "Done", "Ready"])
        comments = s["issue_comments"]
        self.patch_state(calls=[])
        self.fx("merge", "77")
        self.assertEqual(self.st()["issue_comments"], comments)
        self.assertEqual([c for c in self.st()["calls"] if {"POST", "PATCH", "DELETE"} & set(c)], [])
        # an issue that the owner opened again stays open
        s = self.st(); s["issues"]["5"]["state"] = "OPEN"; json.dump(s, open(self.state, "w"))
        self.fx("merge", "77")
        self.assertEqual(self.st()["issues"]["5"]["state"], "OPEN")
        self.assertNotEqual(self._plain_lane(5), "Done")

    def test_next_names_the_merge_again_while_its_bookkeeping_is_open(self):
        for n in (5, 6):
            self._plain(n, labels=["factory", "lane:quick"])
        self.patch_state(files=[{"filename": "docs/a.md"}], closing=[5, 6], closes_on_merge=[5, 6],
                         comment_fail_issues=[6])
        self.assertEqual(self.fx("merge", "77", ok=None).returncode, 3)
        p = self.fx("next", "77")
        self.assertIn("next #77: merge — PR is MERGED, but the merge is not recorded on #6", p.stdout)
        self.assertNotIn("#5", p.stdout)
        self.patch_state(comments_fail=True)
        self.assertIn("next #77: done — PR is MERGED (its reports could not be read", self.fx("next", "77").stdout)
        self.patch_state(comments_fail=False, comment_fail_issues=[])
        self.fx("merge", "77")
        self.assertIn("next #77: done — PR is MERGED\n", self.fx("next", "77").stdout)
        self.patch_state(merged=[], pr_state="CLOSED", issue_comments=[])  # nothing to record on a PR that was closed
        self.assertIn("next #77: done — PR is CLOSED\n", self.fx("next", "77").stdout)

    def test_merge_then_rerun_posts_nothing_twice(self):
        self._plain(5, labels=["factory", "lane:quick"])
        self.patch_state(files=[{"filename": "docs/a.md"}], closing=[5], closes_on_merge=[5])
        self.assertIn("merged #77 (squash)", self.fx("merge", "77").stdout)
        comments = self.st()["issue_comments"]
        self.assertEqual(self.bookkeeping(5), {5: ("closed", 1, 1)})
        self.assertNotIn("already merged", json.dumps(comments))
        self.assertIn("already merged", self.fx("merge", "77").stdout)
        self.assertEqual(self.st()["issue_comments"], comments)

    def old_report(self, base, moved_by_old_fx):
        """#5's report as fx wrote it before 0.16.0: PR #70 merged, and the entry doesn't name it. The issue is
        open again for PR #77. An old fx may already have moved the report to that PR, with this event;
        "" means this fx moves it, None that nothing did."""
        self._plain(5, labels=["factory"])
        self.patch_state(files=[{"filename": "docs/a.md"}], base_branch=base, closing=[5], closes_on_merge=[5],
                         pr_body="<!-- fx:pr 5 -->", merged=[], issue_comments=[])
        self.fx("merge", "70")
        s = self.st()
        s["issues"]["5"]["state"], s["merged"] = "OPEN", []
        self.assertEqual(len(s["issue_comments"]), 1)
        body = s["issue_comments"][0]["body"]
        self.assertIn('"event": "merged", "pr": 70, ', body)
        body = body.replace('"event": "merged", "pr": 70, ', '"event": "merged", ')
        if moved_by_old_fx:
            head, data = body.split("<!-- fx:data ", 1)
            d = json.loads(data.rsplit(" -->", 1)[0])
            self.assertEqual(d["pr"], 70)
            d.update(pr=77, status="In Review")
            d["timeline"].append({"ts": "2026-12-01 10:00", "event": moved_by_old_fx, "text": ""})
            body = head + "<!-- fx:data " + json.dumps(d) + " -->\n"
        s["issue_comments"][0]["body"] = body
        json.dump(s, open(self.state, "w"))
        if moved_by_old_fx == "":
            self.fx("report", "5", "done", "--pr", "77")

    def test_an_old_report_never_hides_a_merge(self):
        for base in ("main", "release"):
            for moved_by_old_fx in ("", "done"):
                with self.subTest(base=base, moved_by_old_fx=moved_by_old_fx):
                    self.old_report(base, moved_by_old_fx)
                    self.assertIn("merged #77 (squash)", self.fx("merge", "77").stdout)
                    self.assertEqual(self.bookkeeping(5), {5: ("closed", 2, 0)})
                    comments = self.st()["issue_comments"]
                    self.assertIn("Done ✅", comments[0]["body"])
                    self.fx("merge", "77")
                    self.assertEqual(self.st()["issue_comments"], comments)

    def test_an_old_merge_entry_stays_with_its_own_pr(self):
        """fx names the PR on an old entry before the report moves on, so a later run can tell the two merges apart."""
        self.old_report("release", "")
        self.patch_state(merged=["77"])  # the merge queue merged it: this run only finishes the bookkeeping
        self.assertIn("already merged", self.fx("merge", "77").stdout)
        self.assertEqual(self.bookkeeping(5), {5: ("closed", 2, 0)})
        comments = self.st()["issue_comments"]
        self.patch_state(merged=["70", "77"])
        for pr in ("70", "77"):
            self.fx("merge", pr)
            self.assertEqual(self.st()["issue_comments"], comments, pr)

    def test_a_late_merge_is_recorded_on_a_report_an_old_fx_moved(self):
        """Work after an old merge entry means the report has moved on: the entry is not the present PR's merge."""
        for event in ("done", "review", "qa"):
            for fx_wrote_since in (False, True):  # a later update must not put the present PR on that entry
                with self.subTest(event=event, fx_wrote_since=fx_wrote_since):
                    self.old_report("release", event)
                    if fx_wrote_since:
                        self.fx("report", "5", "note", "--pr", "77")
                    self.patch_state(merged=["77"])
                    self.fx("merge", "77")
                    self.assertEqual(self.bookkeeping(5), {5: ("closed", 2, 0)})
                    comments = self.st()["issue_comments"]
                    self.fx("merge", "77")
                    self.assertEqual(self.st()["issue_comments"], comments)

    def test_an_old_merge_entry_still_counts_for_the_reports_pr(self):
        self.old_report("release", None)
        comments = self.st()["issue_comments"]
        self.patch_state(merged=["70"])
        self.fx("merge", "70")
        self.assertEqual(self.st()["issue_comments"], comments)
        self.assertEqual(self.st()["issues"]["5"]["state"], "OPEN")

    def test_an_old_merge_is_known_by_its_time_when_the_report_moved_on(self):
        """An entry without a PR on a report that an old fx moved to PR #77: the time tells that it is #70's merge."""
        self.old_report("release", "done")
        comments = self.st()["issue_comments"]
        data = json.loads(comments[0]["body"].split("<!-- fx:data ", 1)[1].rsplit(" -->", 1)[0])
        ts = next(e["ts"] for e in data["timeline"] if e["event"] == "merged")
        at = time.mktime(time.strptime(ts, "%Y-%m-%d %H:%M"))
        iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
        self.patch_state(merged=["70"], merged_at=iso(at + 40))
        self.fx("merge", "70")
        self.assertEqual(self.st()["issue_comments"], comments)
        self.assertEqual(self.st()["issues"]["5"]["state"], "OPEN")
        self.assertIn("next #70: done", self.fx("next", "70").stdout)
        self.patch_state(merged=["77"], merged_at=iso(at + 7200))  # hours later: another PR's merge
        self.fx("merge", "77")
        self.assertEqual(self.bookkeeping(5), {5: ("closed", 2, 0)})

    def test_late_merge_on_the_default_base_leaves_closing_to_github(self):
        self._plain(5)
        self.patch_state(files=[{"filename": "docs/a.md"}], closing=[5], merged=["77"])
        self.fx("merge", "77")
        self.assertEqual(self.bookkeeping(5), {5: ("open", 1, 0)})

    def test_one_bad_issue_does_not_stop_the_rest_and_a_rerun_finishes(self):
        """An issue that can't be read, closed or reported warns with exit 3, in a normal merge and in a late one."""
        for late in (False, True):
            for fault, state in (({"issue_get_fail": [5]}, "open"), ({"close_fail": [5]}, "open"),
                                 ({"comment_fail_issues": [5]}, "closed")):
                with self.subTest(late=late, fault=fault):
                    for n in (5, 6):
                        self._plain(n, labels=["lane:quick"])
                    self.patch_state(files=[{"filename": "docs/a.md"}], base_branch="release",
                                     pr_body="<!-- fx:pr 5,6 -->", merged=["77"] if late else [], issue_comments=[],
                                     **fault)
                    p = self.fx("merge", "77", ok=None)
                    self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                    self.assertEqual(self.st()["merged"], ["77"])
                    self.assertEqual(p.stdout.count("⚠️ #5"), 1, p.stdout)
                    self.assertIn("fx merge 77", p.stderr)
                    self.assertEqual(self.bookkeeping(6), {6: ("closed", 1, 1)})
                    self.assertEqual(self.bookkeeping(5)[5][:2], (state, 0))
                    self.patch_state(**{k: [] for k in fault})
                    self.fx("merge", "77")
                    self.assertEqual(self.bookkeeping(5, 6), {5: ("closed", 1, 1), 6: ("closed", 1, 1)})

    def test_merge_says_when_the_state_cannot_be_read(self):
        self.patch_state(files=[{"filename": "docs/a.md"}], state_read_fail=True)
        p = self.fx("merge", "77", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertNotIn("queued", p.stdout + p.stderr)
        self.assertIn("state could not be read", p.stderr)
        self.assertIn("fx merge 77", p.stderr)
        self.assertEqual(sum(c == ["pr", "view", "77", "--json", "state"] for c in self.st()["calls"]), 3)

    def test_closed_unmerged_pr_is_still_refused(self):
        self._plain(5)
        self.patch_state(files=[{"filename": "docs/a.md"}], base_branch="release", pr_body="<!-- fx:pr 5 -->",
                         pr_state="CLOSED")
        p = self.fx("merge", "77", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("merge refused #77: PR is CLOSED", p.stdout)
        self.assertEqual(self.bookkeeping(5), {5: ("open", 0, 0)})
        self.assertEqual(self.st()["statuses"][-1]["state"], "failure")

    def test_review_markers_require_trusted_associations(self):
        self.patch_state(files=[{"filename": "src/a.py"}])
        self.write(".factory/config.json", '{"qa":{"required":false}}')
        for association in ("NONE", "CONTRIBUTOR", None, "UNKNOWN"):
            with self.subTest(association=association):
                self.patch_state(reviews=[{"body": "<!-- fx-review sha=fff0000aaa1111 -->",
                                           "author_association": association}])
                p = self.fx("gate", "77", "--no-status", ok=None)
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertIn("no factory review", p.stdout)

    def test_fixed_citations_require_trusted_associations(self):
        self.patch_state(files=[{"filename": "src/a.py"}],
                         reviews=[{"body": "<!-- fx-review sha=abc1234def5678 -->", "author_association": "MEMBER"}])
        self.write(".factory/config.json", '{"qa":{"required":false}}')
        for association in ("NONE", "CONTRIBUTOR", None, "UNKNOWN"):
            with self.subTest(association=association):
                self.patch_state(threads=[{"isResolved": True, "comments": {"nodes": [
                    {"body": "Fixed in fff0000aaa", "authorAssociation": association}]}}])
                p = self.fx("gate", "77", "--no-status", ok=None)
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertIn("since the last review", p.stdout)

    def test_merge_reports_success_when_local_cleanup_fails(self):
        self.patch_state(files=[{"filename": "docs/a.md", "patch": "@@ -0,0 +1 @@\n+a"}], merge_local_fail=True)
        self.assertIn("merged #77", self.fx("merge", "77").stdout)
        self.assertNotIn("--delete-branch", json.dumps(self.st()["calls"]))

    def test_merge_is_pinned_to_the_gated_head(self):
        self.patch_state(files=[{"filename": "docs/a.md", "patch": "@@ -0,0 +1 @@\n+a"}],
                         heads=["fff0000aaa1111", "eee9999bbb2222"])  # a push lands right after the gate
        p = self.fx("merge", "77", ok=None)
        self.assertEqual(p.returncode, 3)
        self.assertIn("Head branch was modified", p.stderr)
        self.assertEqual(self.st()["merged"], [])
        m = [c for c in self.st()["calls"] if c[:2] == ["pr", "merge"]][-1]
        self.assertEqual(m[m.index("--match-head-commit") + 1], "fff0000aaa1111")
        self.assertIn("merged #77", self.fx("merge", "77").stdout)  # gated again, now on the new head

    def test_rerun_keeps_claim_and_human_labels(self):
        self.fx("tasks", self.plan)
        side = json.load(open(os.path.join(self.dir, self.plan.replace(".md", ".fx.json"))))
        n = side["tasks"]["T1"]["number"]
        self.fx("claim", str(n))
        s = self.st(); s["issues"][str(n)]["labels"].append("customer-ask"); json.dump(s, open(self.state, "w"))
        self.fx("tasks", self.plan)
        labels = self.st()["issues"][str(n)]["labels"]
        self.assertIn("in-progress", labels)
        self.assertIn("customer-ask", labels)
        self.assertEqual(sum(l.startswith("wave:") for l in labels), 1)

    def test_ready_takes_a_reopened_task_out_of_done(self):
        self.fx("tasks", self.plan)
        self.board()
        t1 = self.side()["tasks"]["T1"]["number"]
        self.fx("close", str(t1))
        self.assertEqual(self._plain_lane(t1), "Done")
        s = self.st()
        s["issues"][str(t1)].update(state="OPEN", state_reason="reopened")  # the owner reopens it on GitHub
        s["calls"] = []
        json.dump(s, open(self.state, "w"))
        self.assertIn(f"#{t1} T1", self.fx("ready").stdout)
        self.assertEqual(self._plain_lane(t1), "Ready")
        s = self.st()
        s["issues"][str(t1)]["state_reason"] = None
        s["calls"] = []
        json.dump(s, open(self.state, "w"))
        self.fx("ready")
        self.assertFalse([c for c in self.st()["calls"] if "projectItems" in " ".join(c)])  # no board read without one

    def test_ready_holds_tasks_sharing_files_with_in_progress(self):
        plan = PLAN.replace('"files": ["api/export.py"]', '"files": ["db/schema.sql"]')
        open(os.path.join(self.dir, self.plan), "w").write(plan)
        self.fx("tasks", self.plan)
        side = json.load(open(os.path.join(self.dir, self.plan.replace(".md", ".fx.json"))))
        self.fx("claim", str(side["tasks"]["T1"]["number"]))
        self.assertIn("T4 ← files in progress", self.fx("ready").stdout)

    def test_bad_task_id_rejected(self):
        open(os.path.join(self.dir, self.plan), "w").write(PLAN.replace('"id": "T4"', '"id": "export"'))
        self.assertIn("must be T<number>", self.fx("tasks", self.plan, ok=None).stderr)


    # ------------------------------------------------------------- v0.2
    def test_board_setup_never_wipes_existing_status(self):
        self.board()
        cfg = json.load(open(os.path.join(self.dir, ".factory/config.json")))["board"]
        self.assertEqual(cfg["field"], "Factory Lane", "default: own field, Status untouched")
        self.assertNotIn("F_status", self.st().get("field_updates", []))
        self.assertEqual(sorted(cfg["options"]), sorted(["Backlog", "Ready", "In Progress", "In Review", "QA", "Done"]))
        self.assertIn("routing.json", open(os.path.join(self.dir, ".factory/.gitignore")).read())
        self.assertIn("board-dirty.json", open(os.path.join(self.dir, ".factory/.gitignore")).read())
        # --use-status on a project with items is refused
        self.patch_state(project_items=4)
        p = self.fx("board-setup", "--project", "3", "--use-status", ok=None)
        self.assertEqual(p.returncode, 3)
        self.assertIn("would clear", p.stderr)
        # --use-status on an empty project replaces Status
        self.patch_state(project_items=0)
        self.fx("board-setup", "--project", "3", "--use-status")
        self.assertEqual(json.load(open(os.path.join(self.dir, ".factory/config.json")))["board"]["field"], "Status")
        # Status that already has the six lanes is used as is, without any field update; user-owned project works
        self.patch_state(owner_kind="user", field_updates=[])
        self.fx("board-setup", "--project", "3")
        self.assertEqual(self.st()["field_updates"], [])

    def test_lanes_follow_facts(self):
        self.fx("tasks", self.plan)
        self.board()
        n = {k: v["number"] for k, v in self.side()["tasks"].items()}
        opts = json.load(open(os.path.join(self.dir, ".factory/config.json")))["board"]["options"]
        lane_of = lambda num: next(k for k, v in opts.items() if v == [o for i, o in self.st()["lane_sets"]
                                                                     if i == f"ITEM_I_{num}"][-1])
        self.assertEqual(lane_of(n["T1"]), "Ready")
        self.assertEqual(lane_of(n["T2"]), "Backlog")
        self.fx("claim", str(n["T1"]))
        self.assertEqual(lane_of(n["T1"]), "In Progress")
        # PR opened, not reviewed yet -> In Review
        self.patch_state(issue_prs={str(n["T1"]): [{"number": 77, "state": "OPEN", "isDraft": False}]},
                         files=[{"filename": "db/schema.sql", "patch": "@@ -0,0 +1 @@\n+a"}], threads=[],
                         closing=[n["T1"]])
        self.fx("sync")
        self.assertEqual(lane_of(n["T1"]), "In Review")
        open(os.path.join(self.dir, "f.json"), "w").write('{"summary":"ok","findings":[]}')
        self.fx("review-post", "77", "f.json")       # review done, no threads -> QA lane
        self.assertEqual(lane_of(n["T1"]), "QA")
        before = len(self.st()["lane_sets"])
        self.fx("sync")
        self.assertEqual(len(self.st()["lane_sets"]), before, "unchanged lanes are not rewritten")
        s = self.st(); s["issues"][str(n["T1"])]["state"] = "CLOSED"; json.dump(s, open(self.state, "w"))
        self.fx("sync")
        self.assertEqual(lane_of(n["T1"]), "Done")
        self.assertEqual(lane_of(n["T2"]), "Ready")   # its blocker closed

    def test_routing_defaults_escalation_pin_and_learning(self):
        plan = PLAN.replace('"title": "Schema", "priority": "P2"', '"title": "Schema", "kind": "config", "priority": "P2"')
        plan = plan.replace('"title": "Export", "priority": "P3"', '"title": "Export", "kind": "copy", "model": "haiku", "priority": "P3"')
        open(os.path.join(self.dir, self.plan), "w").write(plan)
        self.fx("tasks", self.plan)
        n = {k: v["number"] for k, v in self.side()["tasks"].items()}
        self.assertIn("model=haiku kind=config attempt=1", self.fx("route", str(n["T1"])).stdout)
        self.assertIn("model=sonnet kind=feature", self.fx("route", str(n["T2"])).stdout)
        self.assertIn("agent=software-factory:implementer", self.fx("route", str(n["T2"])).stdout)
        out = self.fx("outcome", str(n["T1"]), "--result", "fail").stdout
        self.assertIn("escalate: retry on sonnet", out)
        self.assertIn("model=sonnet kind=config attempt=2", self.fx("route", str(n["T1"])).stdout)
        self.assertIn("pinned", self.fx("route", str(n["T4"])).stdout)
        self.assertIn("model pinned by owner", self.fx("outcome", str(n["T4"]), "--result", "fail").stdout)
        self.assertIn("recorded fail for #%s (qa" % n["T2"], self.fx("outcome", str(n["T2"]), "--result", "fail",
                                                                     "--stage", "qa").stdout)
        self.assertIn("model=sonnet", self.fx("route", str(n["T2"])).stdout, "QA failures never escalate the build model")

    def test_routing_learning_counts_each_task_once(self):
        plan = PLAN.replace('"depends_on": ["T1"], "files": ["ui/list.tsx", "api/inv.py"]',
                            '"depends_on": ["T1"], "files": ["ui/list.tsx"]')
        open(os.path.join(self.dir, self.plan), "w").write(plan)
        self.fx("tasks", self.plan)
        n = {k: v["number"] for k, v in self.side()["tasks"].items()}
        pin = lambda num: self.patch_state(issues={**self.st()["issues"], str(num): {**self.st()["issues"][str(num)],
            "labels": [l for l in self.st()["issues"][str(num)]["labels"] if not l.startswith("model:")] + ["model:sonnet"]}})
        for _ in range(3):                       # one hard task failing again and again
            pin(n["T2"]); self.fx("outcome", str(n["T2"]), "--result", "fail")
        self.assertNotIn("feature", json.load(open(os.path.join(self.dir, ".factory/routing.json")))["defaults"])
        pin(n["T3"]); self.fx("outcome", str(n["T3"]), "--result", "pass")
        pin(n["T1"]); out = self.fx("outcome", str(n["T1"]), "--result", "fail").stdout   # T1 is 'feature' too
        self.assertIn("'feature' default sonnet → opus (2/3 tasks failed)", out)

    def test_sync_places_factory_labelled_open_closed_and_skips_prs(self):
        self.board()
        self._plain(3, labels=["factory"]); self._plain(4, state="CLOSED", labels=["factory"])
        self.patch_state(pr_numbers=[9])
        self.fx("sync")
        self.assertEqual(self._plain_lane(3), "Ready")
        self.assertEqual(self._plain_lane(4), "Done")
        self.assertIsNone(self._plain_lane(9))
        self.assertNotIn("I_9", self.st().get("items", {}))
        self.fx("sync", "9", "3")  # an explicit PR number is skipped, not fatal
        self.assertNotIn("I_9", self.st().get("items", {}))

    def test_no_arg_sync_never_touches_issues_without_the_factory_label(self):
        self.board()
        self._plain(3, labels=["bug"]); self._plain(4); self._plain(5, labels=["factory"])
        self._plain(6, state="CLOSED")
        self.fx("sync", "3")                      # the user named #3: it lands in Ready
        s = self.st(); opts = json.load(open(os.path.join(self.dir, ".factory/config.json")))["board"]["options"]
        s["items"]["I_3"]["option"] = opts["QA"]; json.dump(s, open(self.state, "w"))  # a human put it in QA
        out = self.fx("sync").stdout
        self.assertEqual(self._plain_lane(3), "QA", "an existing card of a non-factory issue stays put")
        self.assertIsNone(self._plain_lane(4), "a non-factory issue is not added")
        self.assertIsNone(self._plain_lane(6))
        self.assertEqual(self._plain_lane(5), "Ready", "a factory-labelled issue is still placed")
        self.assertNotIn("#3", out)
        s = self.st(); s["items"]["I_5"]["option"] = opts["QA"]; json.dump(s, open(self.state, "w"))
        self.assertIn("#5→Ready", self.fx("sync").stdout)   # ...and moved
        self.assertEqual(self._plain_lane(3), "QA")

    def test_board_setup_places_only_factory_issues(self):
        self.patch_state(issues={})
        self._plain(3); self._plain(4, labels=["factory"])
        self.board()
        self.assertIsNone(self._plain_lane(3))
        self.assertEqual(self._plain_lane(4), "Ready")

    def test_explicit_sync_and_claim_and_close_move_unlabelled_issues(self):
        self.board()
        self._plain(5)
        self.fx("sync", "5")
        self.assertEqual(self._plain_lane(5), "Ready")
        self.fx("claim", "5")
        self.assertEqual(self._plain_lane(5), "In Progress")
        self.fx("close", "5")
        self.assertEqual(self._plain_lane(5), "Done")

    def _bulk(self, n_issues, n_prs):
        s = self.st()
        for n in range(1, n_issues + 1):
            s["issues"][str(n)] = dict(number=n, id=1000 + n, title=f"b{n}", body="", labels=["factory"], state="OPEN",
                                       html_url="x")
        s["pr_numbers"] = list(range(n_issues + 1, n_issues + 1 + n_prs))
        json.dump(s, open(self.state, "w"))

    def test_sync_caps_factory_issues_and_notices_only_when_more_exist(self):
        self.board(); self._bulk(230, 150)   # PRs are listed newest-first, ahead of the issues
        out = self.fx("sync").stdout
        self.assertIn("only the 200 most recent issues", out)
        items = self.st().get("items", {})
        self.assertIn("I_230", items); self.assertIn("I_31", items); self.assertNotIn("I_30", items)
        self.assertFalse(any(int(k[2:]) > 230 for k in items), "no PR is placed")

    def test_sync_exactly_at_the_cap_has_no_notice(self):
        self.board(); self._bulk(200, 0)
        out = self.fx("sync").stdout
        self.assertNotIn("only the", out)
        self.assertIn("I_1", self.st().get("items", {}))

    def test_sync_issue_list_failure_warns_and_still_syncs_tasks(self):
        self.fx("tasks", self.plan)
        self.board()
        self._plain(6, labels=["factory"])
        self.patch_state(issues_list_fail=True)
        p = self.fx("sync", ok=None)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("board: factory issues skipped (cannot list issues", p.stdout)
        self.assertIsNone(self._plain_lane(6))
        n1 = self.side()["tasks"]["T1"]["number"]
        self.assertEqual(self._plain_lane(n1), "Ready", "plan tasks are still synced")
        self.fx("board-setup", "--project", "3")  # does not fail after saving its config

    def test_no_arg_sync_window_applies_to_closed_issues_only(self):
        self.board()
        for n, state in ((7, "CLOSED"), (8, "CLOSED"), (9, "OPEN")):
            self._plain(n, state=state, labels=["factory"])
        s = self.st()
        s["issues"]["7"]["updated_at"] = "2020-01-01T00:00:00Z"   # old closed: not placed
        s["issues"]["8"]["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        s["issues"]["9"]["updated_at"] = "2020-01-01T00:00:00Z"   # old but open: the board shows all open work
        json.dump(s, open(self.state, "w"))
        self.fx("sync")
        self.assertIsNone(self._plain_lane(7))
        self.assertEqual(self._plain_lane(8), "Done")
        self.assertEqual(self._plain_lane(9), "Ready")
        self.fx("sync", "7")  # explicit numbers are unaffected
        self.assertEqual(self._plain_lane(7), "Done")

    def test_sync_corrects_manual_drags_and_tolerates_deleted_issues(self):
        self.fx("tasks", self.plan)
        self.board()
        n1 = self.side()["tasks"]["T1"]["number"]
        opts = json.load(open(os.path.join(self.dir, ".factory/config.json")))["board"]["options"]
        s = self.st(); s["items"][f"I_{n1}"]["option"] = opts["Done"]; json.dump(s, open(self.state, "w"))  # drag
        self.assertIn(f"#{n1}→Ready", self.fx("sync").stdout)
        self.assertIn("already in the right lane", self.fx("sync").stdout)
        s = self.st(); del s["issues"][str(self.side()["tasks"]["T4"]["number"])]; json.dump(s, open(self.state, "w"))
        self.assertIn("batch 1", self.fx("ready").stdout)          # one deleted issue doesn't break ready
        self.fx("sync")

    def test_foreign_closing_refs_ignored_and_report_size_bounded(self):
        self.fx("tasks", self.plan)
        n1 = self.side()["tasks"]["T1"]["number"]
        self.patch_state(closing=[n1], foreign_closing=[n1 + 100], files=[{"filename": "db/schema.sql", "patch": "@@ -0,0 +1 @@\n+a"}])
        open(os.path.join(self.dir, "f.json"), "w").write('{"summary":"ok","findings":[]}')
        self.fx("review-post", "77", "f.json")
        reported = {c["issue"] for c in self.st().get("issue_comments", []) if "fx:report" in c["body"]}
        self.assertEqual(reported, {str(n1)})
        arabic = "تم إنشاء جدول الفواتير " * 400
        j = os.path.join(self.dir, "r.json")
        for i in range(120):
            open(j, "w").write(json.dumps({"summary": arabic, "decisions": [{"title": f"قرار {i} " * 20, "why": arabic[:900]}]}))
            self.fx("report", str(n1), "note", "--json", "r.json")
        body = [c for c in self.st()["issue_comments"] if c["issue"] == str(n1) and "fx:report" in c["body"]][0]["body"]
        self.assertLess(len(body), 65536)
        self.assertIn("تم إنشاء", body, "Arabic kept as text, not \\u escapes")

    def test_qa_threads_never_request_changes(self):
        self.patch_state(files=[{"filename": "a.py", "patch": "@@ -0,0 +1 @@\n+a"}])
        open(os.path.join(self.dir, "qa.json"), "w").write(json.dumps({"checks": [
            {"name": "x", "kind": "e2e", "status": "fail", "path": "a.py", "line": 1, "severity": "critical"}]}))
        self.fx("qa-post", "77", "qa.json", ok=None)
        self.assertEqual(self.st()["reviews"][-1]["event"], "COMMENT")
        self.assertEqual([x for x in self.st()["statuses"] if x["context"] == "factory/qa"][-1]["state"], "failure")

    def test_report_living_comment_blockers_decisions_and_context(self):
        self.fx("tasks", self.plan)
        n = {k: v["number"] for k, v in self.side()["tasks"].items()}
        t1 = str(n["T1"])
        self.fx("claim", t1)
        j = os.path.join(self.dir, "r.json")
        open(j, "w").write(json.dumps({"blockers": [{"what": "No DB credentials", "needs": "owner: staging DB URL"}]}))
        self.fx("report", t1, "blocked", "--json", "r.json")
        self.assertIn("blocked", self.st()["issues"][t1]["labels"])
        open(j, "w").write(json.dumps({"summary": "Created invoices table.\nAdded migration.",
                                       "tests": {"passed": 12, "failed": 0, "command": "pytest"},
                                       "decisions": [{"title": "Amounts stored as integer cents", "why": "avoid float errors"},
                                                     {"title": "Soft-delete or hard-delete?", "why": "spec silent",
                                                      "needs_owner": True}]}))
        self.patch_state(files=[{"filename": "db/schema.sql", "patch": "@@ -0,0 +1 @@\n+a"},
                                {"filename": "db/extra.sql", "patch": "@@ -0,0 +1 @@\n+a"}])
        self.fx("report", t1, "unblocked")
        self.fx("report", t1, "done", "--json", "r.json", "--pr", "77")
        comments = [c for c in self.st()["issue_comments"] if c["issue"] == t1]
        reports = [c for c in comments if "<!-- fx:report -->" in c["body"]]
        self.assertEqual(len(reports), 1, "one living report comment, edited in place")
        body = reports[0]["body"]
        for text in ["Task report — T1 Schema", "12 passed, 0 failed", "integer cents", "unplanned: `db/extra.sql`",
                     "~~No DB credentials~~", "**started**", "**blocked**", "**done**", "In Review"]:
            self.assertIn(text, body)
        self.assertEqual(sum("🚧 **Blocked**" in c["body"] for c in comments), 1)
        self.assertEqual(sum("❓ **Decision needs your input**" in c["body"] for c in comments), 1)
        self.assertIn("needs-owner", self.st()["issues"][t1]["labels"])
        self.assertNotIn("blocked", self.st()["issues"][t1]["labels"])
        out = self.fx("context", str(n["T2"])).stdout
        self.assertIn("T1 #%s: Amounts stored as integer cents" % t1, out)
        self.assertIn("no upstream decisions", self.fx("context", t1).stdout)

    def test_qa_post_status_threads_and_report(self):
        self.fx("tasks", self.plan)
        n1 = self.side()["tasks"]["T1"]["number"]
        self.patch_state(files=[{"filename": "db/schema.sql", "patch": "@@ -0,0 +1,2 @@\n+a\n+b"}], closing=[n1])
        res = {"summary": "Acceptance + RTL screenshots.", "env": "Playwright vs local dev server", "checks": [
            {"name": "Invoice total shown", "kind": "acceptance", "status": "pass", "task": "T1", "evidence": "test_total"},
            {"name": "Arabic layout mirrors", "kind": "visual", "status": "fail", "task": "T1",
             "path": "db/schema.sql", "line": 2, "details": "Back arrow points the wrong way in RTL"},
            {"name": "Pay with test card on device", "kind": "device", "status": "manual"}]}
        open(os.path.join(self.dir, "qa.json"), "w").write(json.dumps(res))
        p = self.fx("qa-post", "77", "qa.json", ok=None)
        self.assertEqual(p.returncode, 1)
        self.assertIn("FAIL · 1 passed, 1 failed (1 threads), 1 manual", p.stdout)
        s = self.st()
        self.assertEqual([x for x in s["statuses"] if x["context"] == "factory/qa"][-1]["state"], "failure")
        qa_comment = [c for c in s["issue_comments"] if c["issue"] == "77"][-1]["body"]
        self.assertIn("QA report — FAIL", qa_comment)
        self.assertIn("Playwright vs local dev server", qa_comment)
        self.assertIn("QA: Arabic layout mirrors", s["reviews"][-1]["comments"][0]["body"])
        self.assertNotIn("<!-- fx-review", s["reviews"][-1]["body"], "QA must not count as a code review")
        report = [c for c in s["issue_comments"] if c["issue"] == str(n1)][-1]["body"]
        self.assertIn("1 passed · 1 failed · 1 manual", report)
        res["checks"][1]["status"] = "pass"
        open(os.path.join(self.dir, "qa.json"), "w").write(json.dumps(res))
        self.assertIn("PASS", self.fx("qa-post", "77", "qa.json").stdout)   # manual items don't block by default

    def test_qa_post_refuses_when_the_status_write_fails(self):
        self.patch_state(files=[{"filename": "api/x.py", "patch": "@@ -0,0 +1 @@\n+a"}])
        res = {"sha": "fff0000aaa1111", "summary": "green", "env": "sim",
               "checks": [{"name": "smoke", "kind": "e2e", "status": "pass"}]}
        open(os.path.join(self.dir, "qa.json"), "w").write(json.dumps(res))
        for knob in (403, [422, "Validation Failed"]):
            self.patch_state(status_post_fail=knob)
            p = self.fx("qa-post", "77", "qa.json", ok=None)
            self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertIn("refused the factory/qa status", p.stderr, p.stdout + p.stderr)
            self.assertIn("nothing posted", p.stderr)
            self.assertNotIn("Traceback", p.stderr)
            s = self.st()
            self.assertEqual([x for x in s.get("statuses", []) if x.get("context") == "factory/qa"], [])
            self.assertEqual(s.get("issue_comments", []), [], "no QA report when the status write failed")
            self.assertEqual(s.get("reviews", []), [])
            self.patch_state(status_post_fail=None)

    def test_gate_warns_when_the_gate_status_write_fails(self):
        # the gate result is unchanged; the stage just learns its status never reached the merge gate
        self.patch_state(files=[{"filename": "api/x.py", "patch": "@@ -0,0 +1 @@\n+a"}])
        open(os.path.join(self.dir, "f.json"), "w").write('{"summary":"ok","findings":[]}')
        self.fx("review-post", "77", "f.json")
        self.qa_pass("fff0000aaa1111")
        self.patch_state(status_post_fail=403)
        p = self.fx("gate", "77")
        self.assertIn("gate #77: PASS", p.stdout)
        self.assertIn("refused the factory/review-gate status", p.stderr)
        self.assertIn("did not reach the merge gate", p.stderr)
        p = self.fx("merge", "77")  # same refusal, merge still goes through protection as it always must
        self.assertIn("merged #77", p.stdout)
        self.assertIn("refused the factory/review-gate status", p.stderr)
        self.assertEqual(self.st()["merged"], ["77"])

    def test_gate_reports_unreadable_checks(self):
        # gh pr checks failing with EMPTY stdout and no 'no checks reported' message is an unknown state:
        # the gate must report the error, qa-carry and next must refuse — never treat it as 'no checks'
        self.patch_state(checks_fail=True)
        for cmd in ("gate", "next", "qa-carry"):
            p = self.fx(cmd, "77", ok=None)
            self.assertNotEqual(p.returncode, 0, f"{cmd}: {p.stdout} {p.stderr}")
            self.assertIn("cannot read the checks", p.stderr, f"{cmd}: {p.stdout} {p.stderr}")
            self.assertIn("cannot prove the checks state", p.stderr)

    def test_review_post_folds_findings_github_refused(self):
        self.patch_state(files=[{"filename": "api/inv.py", "patch": "@@ -0,0 +1,3 @@\n+a\n+b\n+c"}],
                         thread_post_fail=[422, "Validation Failed"])
        findings = {"summary": "Two issues.", "findings": [
            {"path": "api/inv.py", "line": 2, "severity": "major", "title": "Missing auth", "body": "x"},
            {"path": "other.py", "line": 1, "severity": "critical", "title": "Secret", "body": "z"}]}
        open(os.path.join(self.dir, "f.json"), "w").write(json.dumps(findings))
        p = self.fx("review-post", "77", "f.json", ok=None)
        self.assertNotEqual(p.returncode, 0, "a stage must notice a finding that lost its thread")
        self.assertIn("1 finding(s) could not be posted as a thread — in the summary", p.stdout)
        s = self.st()
        self.assertEqual(s["comments"], [], "GitHub refused it: no thread was stored")
        self.assertIn("Findings that could not be posted as threads", s["reviews"][0]["body"])
        self.assertIn("Secret", s["reviews"][0]["body"])
        self.assertEqual(len(s["reviews"][0]["comments"]), 1, "the inline one is still a thread")

    def test_review_post_run_twice_creates_no_duplicate_file_threads(self):
        # re-running review-post (e.g. after some findings folded) must not duplicate file-level threads:
        # an existing thread with the same path and first-line title is skipped, not re-posted nor folded
        self.patch_state(files=[{"filename": "api/inv.py", "patch": "@@ -0,0 +1,3 @@\n+a\n+b\n+c"}])
        findings = {"summary": "s", "findings": [
            {"path": "api/inv.py", "line": 99, "severity": "major", "title": "Edge", "body": "y"}]}
        open(os.path.join(self.dir, "f.json"), "w").write(json.dumps(findings))
        p1 = self.fx("review-post", "77", "f.json")
        self.assertIn("0 inline + 1 file-level threads", p1.stdout)
        s1 = self.st()
        self.assertEqual(len(s1["comments"]), 1)
        p2 = self.fx("review-post", "77", "f.json")
        self.assertEqual(p2.returncode, 0, "a skipped thread is not folded: the finding is already a thread")
        s2 = self.st()
        self.assertEqual(len(s2["comments"]), 1, "second run must not create a new file-level thread")
        self.assertEqual(len(s2["threads"]), len(s1["threads"]))
        self.assertIn("0 file-level", p2.stdout)
        self.assertNotIn("could not be posted as a thread", p2.stdout)

    def test_review_post_run_twice_creates_no_duplicate_inline_threads(self):
        # the same skip applies to inline findings: a re-run over one inline + one file-level finding
        # creates no new threads at all, because both already have open threads with the same key
        self.patch_state(files=[{"filename": "api/inv.py", "patch": "@@ -0,0 +1,3 @@\n+a\n+b\n+c"}])
        findings = {"summary": "s", "findings": [
            {"path": "api/inv.py", "line": 2, "severity": "major", "title": "Missing auth", "body": "x"},
            {"path": "api/inv.py", "line": 99, "severity": "critical", "title": "Edge", "body": "y"}]}
        open(os.path.join(self.dir, "f.json"), "w").write(json.dumps(findings))
        p1 = self.fx("review-post", "77", "f.json")
        self.assertIn("1 inline + 1 file-level threads", p1.stdout)
        s1 = self.st()
        p2 = self.fx("review-post", "77", "f.json")
        self.assertEqual(p2.returncode, 0)
        s2 = self.st()
        self.assertEqual(len(s2["threads"]), 2, "second run must create no new threads at all")
        self.assertEqual(len(s2["comments"]), len(s1["comments"]),
                         "and no new file-level comments")

    def test_rerun_reposts_findings_whose_earlier_thread_was_resolved(self):
        # a finding whose earlier thread was resolved (the problem came back) must be posted again:
        # the dedupe set is built from open threads only, so a resolved thread cannot hide it
        # — for review findings and for QA failures alike
        self.patch_state(files=[{"filename": "api/inv.py", "patch": "@@ -0,0 +1,3 @@\n+a\n+b\n+c"}])
        findings = {"summary": "s", "findings": [
            {"path": "api/inv.py", "line": 99, "severity": "major", "title": "Edge", "body": "y"}]}
        open(os.path.join(self.dir, "f.json"), "w").write(json.dumps(findings))
        self.fx("review-post", "77", "f.json")
        t1 = self.st()["threads"][-1]
        self.fx("reply", "77", t1["id"], "--fixed", "fff0000")
        p = self.fx("review-post", "77", "f.json")
        self.assertIn("1 file-level threads", p.stdout, "the finding is re-reported: post it again")
        s = self.st()
        self.assertEqual(len(s["threads"]), 2, "a resolved thread does not suppress the re-report")
        self.assertFalse(s["threads"][-1]["isResolved"])

        res = {"summary": "red", "env": "sim", "checks": [
            {"name": "Arabic layout mirrors", "kind": "visual", "status": "fail",
             "path": "api/inv.py", "line": 1, "details": "wrong arrow"}]}
        open(os.path.join(self.dir, "qa.json"), "w").write(json.dumps(res))
        self.fx("qa-post", "77", "qa.json", ok=None)
        t2 = self.st()["threads"][-1]
        self.assertFalse(t2["isResolved"])
        self.fx("reply", "77", t2["id"], "--fixed", "fff0000")
        p = self.fx("qa-post", "77", "qa.json", ok=None)
        s = self.st()
        self.assertEqual(p.returncode, 1, "the QA failure came back: it is reported again")
        self.assertEqual(len(s["threads"]), 4, "a resolved QA failure that came back is posted again")
        self.assertFalse(s["threads"][-1]["isResolved"])

    def test_review_post_folded_wording_does_not_claim_gate_block(self):
        # folded findings are not threads: the summary must never claim they block the merge gate
        self.patch_state(files=[])
        findings = {"summary": "One issue.", "findings": [
            {"path": "api/x.py", "line": 1, "severity": "major", "title": "Missing auth", "body": "x"}]}
        open(os.path.join(self.dir, "f.json"), "w").write(json.dumps(findings))
        p = self.fx("review-post", "77", "f.json", ok=None)
        self.assertNotEqual(p.returncode, 0)
        body = self.st()["reviews"][0]["body"]
        self.assertIn("these do NOT block the merge gate", body)
        self.assertNotIn("they still block", body)

    def test_review_post_folds_findings_without_diff_files(self):
        # a path-less finding must not vanish: files empty → no file-level thread → folded into the summary
        self.patch_state(files=[])
        findings = {"summary": "One issue.", "findings": [
            {"path": "api/x.py", "line": 1, "severity": "major", "title": "Missing auth", "body": "x"}]}
        open(os.path.join(self.dir, "f.json"), "w").write(json.dumps(findings))
        p = self.fx("review-post", "77", "f.json", ok=None)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("1 finding(s) could not be posted as a thread — in the summary", p.stdout)
        s = self.st()
        self.assertEqual(s["comments"], [])
        self.assertIn("Missing auth", s["reviews"][0]["body"])

    def test_qa_post_notes_unpostable_failure_threads(self):
        self.patch_state(files=[{"filename": "db/schema.sql", "patch": "@@ -0,0 +1,2 @@\n+a\n+b"}],
                         thread_post_fail=[403, "secondary rate limit"])
        res = {"summary": "one failure", "env": "sim",
               "checks": [{"name": "RTL mirrored", "kind": "visual", "status": "fail",
                           "path": "db/schema.sql", "line": 99}]}  # line off the diff: file-level
        open(os.path.join(self.dir, "qa.json"), "w").write(json.dumps(res))
        p = self.fx("qa-post", "77", "qa.json", ok=None)
        self.assertEqual(p.returncode, 1)
        self.assertIn("could not be posted as a thread", p.stderr + p.stdout)
        s = self.st()
        self.assertEqual([c for c in s["comments"] if c.get("path")], [])


class PendingReviewTest(FxBase):
    """#67/#80: a stranded draft must not hide a fix reply behind a resolved thread."""

    def setUp(self):
        super().setUp()
        self.patch_state(threads=[{
            "id": "PRRT_0", "isResolved": False, "isOutdated": False, "path": "a.py", "line": 1,
            "comments": {"nodes": [{"body": "**[major] Bug**", "author": {"login": "reviewer"}}]}}],
            reviews=[{"id": 42, "state": "PENDING", "user": {"login": "factory-bot"},
                      "body": "<!-- fx-review sha=abc1234def5678 -->\nStranded review"}])

    def test_fix_reply_is_published_before_thread_is_resolved(self):
        p = self.fx("reply", "77", "PRRT_0", "--fixed", "abc1234")
        thread = self.st()["threads"][0]
        self.assertTrue(thread["isResolved"])
        self.assertIn("Fixed in abc1234def", thread["comments"]["nodes"][-1]["body"])
        self.assertEqual(self.st()["reviews"][0]["state"], "COMMENTED")
        self.assertIn("recovered pending review 42 (0 hidden replies now visible)", p.stdout)

    def test_review_post_recovers_fx_replies_before_posting_findings(self):
        review = self.st()["reviews"][0]
        review["replies"] = [["PRRT_0", "✅ Fixed in abc1234def."],
                             ["PRRT_0", "⏭️ Waived by the owner: Accepted risk"]]
        other = {"id": 43, "state": "PENDING", "user": {"login": "reviewer"}, "body": "Private draft"}
        self.patch_state(reviews=[review, other], files=[{"filename": "a.py", "patch": "@@ -0,0 +1,2 @@\n+a\n+b"}])
        self.write("findings.json", json.dumps({"findings": [
            {"path": "a.py", "line": 2, "severity": "major", "title": "Missing auth", "body": "Details"}]}))
        p = self.fx("review-post", "77", "findings.json")
        reviews = self.st()["reviews"]
        self.assertEqual(reviews[0]["state"], "COMMENTED")
        self.assertEqual(reviews[0]["body"], review["body"])
        self.assertEqual(reviews[1], other)
        self.assertEqual(len(reviews), 3)
        self.assertEqual(len(self.st()["threads"]), 2)
        self.assertEqual(len(self.st()["threads"][0]["comments"]["nodes"]), 3)
        self.assertIn("recovered pending review 42 (2 hidden replies now visible)", p.stdout)

    def test_non_fx_draft_comments_stop_both_commands_without_writes(self):
        self.write("findings.json", '{"findings": []}')
        for body in ("Private unfinished review", "✅ Fixed in invalid.", "⏭️ Waived by the owner:"):
            for command in (("reply", "77", "PRRT_0", "--fixed", "abc1234"),
                            ("review-post", "77", "findings.json")):
                with self.subTest(body=body, command=command[0]):
                    draft = self.st()["reviews"][0]
                    draft["comments"] = [{"body": "✅ Fixed in abc1234def."}] * 100 + [{"body": body}]
                    self.patch_state(reviews=[draft], calls=[])
                    p = self.fx(*command, ok=None)
                    self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                    self.assertIn("42", p.stderr)
                    self.assertIn("77", p.stderr)
                    self.assertEqual(self.st()["reviews"], [draft])
                    self.assertFalse(self.st()["threads"][0]["isResolved"])
                    self.assertFalse(any("POST" in c or any(a.startswith("query=mutation") for a in c)
                                         for c in self.st()["calls"]))

    def test_unreadable_draft_comments_stop_before_writing(self):
        draft = self.st()["reviews"][0]
        draft["comments"] = [{"body": "✅ Fixed in abc1234def."}] * 100
        self.patch_state(reviews=[draft], review_comments_fail_page=2)
        p = self.fx("reply", "77", "PRRT_0", "--fixed", "abc1234", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertEqual(self.st()["reviews"], [draft])
        self.assertFalse(self.st()["threads"][0]["isResolved"])

    def test_incomplete_api_payloads_fail_without_tracebacks_or_resolution(self):
        for patch, message in (({"reviews": [{"id": 42, "state": "PENDING", "node_id": None}]},
                                "cannot determine ownership"),
                               ({"reviews": [], "reply_comments_response": {}}, "cannot read replies"),
                               ({"reviews": [], "reply_comments_response": {"comments": {}}},
                                "cannot read replies")):
            with self.subTest(patch=patch):
                self.patch_state(**patch)
                p = self.fx("reply", "77", "PRRT_0", "--fixed", "abc1234", ok=None)
                self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                self.assertIn(message, p.stderr)
                self.assertNotIn("Traceback", p.stderr)
                self.assertFalse(self.st()["threads"][0]["isResolved"])

    def test_missing_review_node_id_fails_without_traceback_or_writes(self):
        self.patch_state(reviews_omit_node_id=True)
        p = self.fx("reply", "77", "PRRT_0", "--fixed", "abc1234", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("cannot determine ownership of pending review 42", p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        self.assertEqual(self.st()["reviews"][0]["state"], "PENDING")
        self.assertFalse(self.st()["threads"][0]["isResolved"])

    def test_failed_reply_write_recovers_once_and_reports_visible_reply_count(self):
        self.patch_state(reviews=[], reply_creates_pending=True, reply_write_fail=True)
        p = self.fx("reply", "77", "PRRT_0", "--fixed", "abc1234", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("Reply Bad Gateway", p.stderr)
        self.assertIn("1 of 1 replies posted; re-run fx reply 77", p.stderr)
        self.assertEqual(self.st()["reviews"][0]["state"], "COMMENTED")
        self.assertFalse(self.st()["threads"][0]["isResolved"])
        self.fx("reply", "77", "PRRT_0", "--fixed", "abc1234")
        self.assertEqual(len(self.st()["threads"][0]["comments"]["nodes"]), 2)

    def test_failed_reply_and_failed_recovery_preserve_original_error(self):
        self.patch_state(reviews=[], reply_creates_pending=True, reply_write_fail=True, review_submit_fail=True)
        p = self.fx("reply", "77", "PRRT_0", "--fixed", "abc1234", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("Reply Bad Gateway", p.stderr)
        self.assertIn("recovery failed", p.stderr)
        self.assertIn("0 of 1 replies posted; re-run fx reply 77", p.stderr)
        self.assertEqual(self.st()["reviews"][0]["state"], "PENDING")
        self.assertFalse(self.st()["threads"][0]["isResolved"])
        submits = [c for c in self.st()["calls"] if any(a.endswith("/events") for a in c)]
        self.assertEqual(len(submits), 1)

    def test_failed_review_write_recovers_empty_orphan_and_keeps_failure(self):
        self.patch_state(reviews=[], review_post_orphan=True)
        self.write("findings.json", '{"findings": []}')
        p = self.fx("review-post", "77", "findings.json", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("Bad Gateway", p.stderr)
        self.assertIn("review not posted; re-run fx review-post 77", p.stderr)
        self.assertEqual(self.st()["reviews"][0]["state"], "COMMENTED")

    def test_failed_resolution_retains_visible_reply_and_reports_rerun(self):
        self.patch_state(reviews=[], resolve_write_fail=True)
        p = self.fx("reply", "77", "PRRT_0", "--fixed", "abc1234", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("Resolve Bad Gateway", p.stderr)
        self.assertIn("1 of 1 replies posted; re-run fx reply 77", p.stderr)
        self.assertFalse(self.st()["threads"][0]["isResolved"])
        self.fx("reply", "77", "PRRT_0", "--fixed", "abc1234")
        self.assertTrue(self.st()["threads"][0]["isResolved"])
        self.assertEqual(len(self.st()["threads"][0]["comments"]["nodes"]), 2)

    def test_failed_recovery_never_resolves_thread_or_posts_new_review(self):
        self.write("findings.json", '{"findings": []}')
        for command in (("reply", "77", "PRRT_0", "--fixed", "abc1234"),
                        ("reply", "77", "PRRT_0", "--ignore", "Owner accepted"),
                        ("review-post", "77", "findings.json")):
            with self.subTest(command=command[0:1] + command[3:5]):
                self.patch_state(review_submit_fail=True)
                p = self.fx(*command, ok=None)
                self.assertNotEqual(p.returncode, 0)
                self.assertNotIn("resolved (", p.stdout)
                self.assertNotIn("review posted", p.stdout)
                self.assertFalse(self.st()["threads"][0]["isResolved"])
                self.assertEqual(len(self.st()["reviews"]), 1)

    def test_pending_review_on_second_page_is_recovered(self):
        draft = self.st()["reviews"][0]
        submitted = [{"id": n, "state": "COMMENTED", "body": "Older review",
                      "user": {"login": "reviewer"}} for n in range(100, 200)]
        self.patch_state(reviews=submitted + [draft])
        self.fx("reply", "77", "PRRT_0", "--fixed", "abc1234")
        self.assertEqual(self.st()["reviews"][-1]["state"], "COMMENTED")

    def test_retry_after_recovery_failure_publishes_fix_reply_only_once(self):
        self.patch_state(review_submit_fail=True)
        self.assertNotEqual(self.fx("reply", "77", "PRRT_0", "--fixed", "abc1234", ok=None).returncode, 0)
        self.patch_state(review_submit_fail=False)
        self.fx("reply", "77", "PRRT_0", "--fixed", "abc1234")
        replies = self.st()["threads"][0]["comments"]["nodes"][1:]
        self.assertEqual(len(replies), 1)
        self.assertIn("Fixed in abc1234def", replies[0]["body"])

    def test_recovered_draft_reply_is_not_posted_again(self):
        draft = self.st()["reviews"][0]
        draft["replies"] = [["PRRT_0", "✅ Fixed in abc1234def."]]
        self.patch_state(reviews=[draft])
        self.fx("reply", "77", "PRRT_0", "--fixed", "abc1234")
        self.assertEqual(len(self.st()["threads"][0]["comments"]["nodes"]), 2)

    def test_recovered_reply_after_first_comment_page_is_not_duplicated(self):
        thread = self.st()["threads"][0]
        thread["comments"]["nodes"] += [{"body": f"Discussion {n}", "author": {"login": "reviewer"}}
                                         for n in range(100)]
        draft = self.st()["reviews"][0]
        draft["replies"] = [["PRRT_0", "✅ Fixed in abc1234def."]]
        self.patch_state(threads=[thread], reviews=[draft])
        self.fx("reply", "77", "PRRT_0", "--fixed", "abc1234")
        self.assertEqual(len(self.st()["threads"][0]["comments"]["nodes"]), 102)

    def test_draft_created_during_reply_is_published_before_resolution(self):
        self.patch_state(reviews=[], reply_creates_pending=True, review_submit_fail=True)
        failed = self.fx("reply", "77", "PRRT_0", "--fixed", "abc1234", ok=None)
        self.assertNotEqual(failed.returncode, 0)
        self.assertFalse(self.st()["threads"][0]["isResolved"])
        self.assertEqual(len(self.st()["reviews"][0]["replies"]), 1)
        self.patch_state(review_submit_fail=False)
        self.fx("reply", "77", "PRRT_0", "--fixed", "abc1234")
        self.assertTrue(self.st()["threads"][0]["isResolved"])
        self.assertEqual(len(self.st()["threads"][0]["comments"]["nodes"]), 2)

    def test_other_users_identical_reply_does_not_replace_our_fix_reply(self):
        thread = self.st()["threads"][0]
        thread["comments"]["nodes"].append({"body": "✅ Fixed in abc1234def.", "author": {"login": "reviewer"}})
        self.patch_state(reviews=[], threads=[thread])
        self.fx("reply", "77", "PRRT_0", "--fixed", "abc1234")
        comments = self.st()["threads"][0]["comments"]["nodes"]
        self.assertEqual(len(comments), 3)
        self.assertEqual(comments[-1]["author"]["login"], "factory-bot")

    def test_no_pending_review_needs_no_user_lookup(self):
        self.patch_state(reviews=[], user_fail=True)
        self.write("findings.json", '{"findings": []}')
        self.fx("reply", "77", "PRRT_0", "--fixed", "abc1234")
        self.fx("review-post", "77", "findings.json")
        self.assertTrue(self.st()["threads"][0]["isResolved"])
        self.assertEqual(self.st()["reviews"][0]["state"], "COMMENTED")

    def test_pending_bot_review_recovers_with_an_installation_token(self):
        self.patch_state(user_fail=True)
        self.fx("reply", "77", "PRRT_0", "--fixed", "abc1234")
        self.assertEqual(self.st()["reviews"][0]["state"], "COMMENTED")
        self.assertTrue(self.st()["threads"][0]["isResolved"])

    def test_unknown_identity_with_pending_review_does_not_write(self):
        self.patch_state(review_identity_fail=True)
        p = self.fx("reply", "77", "PRRT_0", "--fixed", "abc1234", ok=None)
        self.assertNotEqual(p.returncode, 0)
        self.assertFalse(self.st()["threads"][0]["isResolved"])
        self.assertEqual(self.st()["reviews"][0]["state"], "PENDING")
        self.assertNotIn("replies", self.st()["reviews"][0])

    def test_unreadable_second_page_does_not_allow_thread_resolution(self):
        self.patch_state(reviews=[{"body": "Earlier review"}] * 100 + self.st()["reviews"],
                         reviews_list_fail_page=2)
        p = self.fx("reply", "77", "PRRT_0", "--fixed", "abc1234", ok=None)
        self.assertNotEqual(p.returncode, 0)
        self.assertFalse(self.st()["threads"][0]["isResolved"])

    def test_rerun_after_github_5xx_publishes_orphan_without_duplicate_findings(self):
        self.patch_state(reviews=[], review_post_orphan=True,
                         files=[{"filename": "a.py", "patch": "@@ -0,0 +1 @@\n+a"}])
        self.write("findings.json", json.dumps({"findings": [
            {"path": "a.py", "line": 1, "severity": "major", "title": "Auth", "body": "Missing auth"}]}))
        failed = self.fx("review-post", "77", "findings.json", ok=None)
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(self.st()["reviews"][0]["state"], "PENDING")
        self.assertIn("review not posted; re-run fx review-post 77", failed.stderr)
        self.assertIn("Bad Gateway", failed.stderr)
        self.assertIn("recovery failed", failed.stderr)
        blocked = self.fx("review-post", "77", "findings.json", ok=None)
        self.assertEqual(blocked.returncode, 3)
        self.assertEqual(len(self.st()["reviews"]), 1)
        # A finding draft needs explicit submission by its author before fx may proceed.
        review = self.st()["reviews"][0]
        review["state"] = "COMMENTED"
        thread = {"id": "PRRT_1", "isResolved": False, "isOutdated": False, "path": "a.py", "line": 1,
                  "comments": {"nodes": [{"body": review["comments"][0]["body"], "author": review["user"]}]}}
        self.patch_state(reviews=[review], threads=self.st()["threads"] + [thread])
        self.fx("review-post", "77", "findings.json")
        self.assertEqual([r["state"] for r in self.st()["reviews"]], ["COMMENTED", "CHANGES_REQUESTED"])
        self.assertEqual(len(self.st()["threads"]), 2)


class ReportShapeTest(FxBase):
    """#48: fx report never ends in a traceback on an agent-written --json file."""
    MARK = "<!-- fx:report -->"

    def setUp(self):
        super().setUp()
        self.fx("tasks", self.plan)
        self.n = {k: str(v["number"]) for k, v in self.side()["tasks"].items()}

    def put(self, data, name="r.json"):
        raw = data if isinstance(data, bytes) else (data if isinstance(data, str) else json.dumps(data)).encode("utf-8")
        with open(os.path.join(self.dir, name), "wb") as f:
            f.write(raw)
        return name

    def report_body(self, n):
        rs = [c["body"] for c in self.st().get("issue_comments", []) if c["issue"] == n and self.MARK in c["body"]]
        return rs[0] if rs else None

    def test_landed_is_an_internal_report_event(self):
        """A caller cannot mark a report Done by passing landed to fx report."""
        n = self.n["T1"]
        for _ in range(2):
            p = self.fx("report", n, "landed", ok=None)
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
            self.assertIn("invalid choice", p.stderr)
            self.assertIsNone(self.report_body(n))

    def test_report_accepts_short_forms(self):
        t1 = self.n["T1"]
        self.fx("report", t1, "note", "--json", self.put({"decisions": ["Kept the old API", "Used integer cents"],
                                                          "summary": "ok"}))
        self.fx("report", t1, "note", "--json", self.put({"decisions": ["Kept the old API", {"title": "Third", "why": "w"}]}))
        self.fx("report", t1, "note", "--json", self.put({"decisions": {"title": "Unwrapped one", "why": "single"}}))
        self.fx("report", t1, "note", "--json", self.put({"decisions": None, "blockers": None, "tests": None}))
        self.fx("report", t1, "blocked", "--json", self.put({"blockers": "No staging DB URL"}))
        body = self.report_body(t1)
        for text in ["**Kept the old API** — ", "**Used integer cents**", "**Third** — w", "**Unwrapped one** — single",
                     "No staging DB URL — needs: ?"]:
            self.assertIn(text, body)
        self.assertEqual(body.count("**Kept the old API**"), 1, "string decisions dedupe by title")
        self.assertNotIn("(needs owner)", body)
        comments = [c["body"] for c in self.st()["issue_comments"] if c["issue"] == t1]
        self.assertEqual(sum("🚧 **Blocked** — No staging DB URL" in c for c in comments), 1)
        self.assertIn("Kept the old API", self.fx("context", self.n["T2"]).stdout)

    BAD = [
        ('["a"]', "the top level must be a JSON object"),
        ('"just text"', "the top level must be a JSON object"),
        ('{"decisions": [', "invalid JSON"),
        (b'\xff\xfe{"a": 1}', "not UTF-8 text"),
        ({"decisions": 5}, "decisions must be a list of strings or objects"),
        ({"decisions": [5]}, 'decisions[0] must be a non-empty string or an object with a non-empty "title" string'),
        ({"decisions": ["ok", {"why": "no title"}]}, 'decisions[1] must be a non-empty string or an object'),
        ({"decisions": ["  "]}, 'decisions[0] must be a non-empty string'),
        ({"decisions": [{"title": "t", "why": 3}]}, "decisions[0].why must be a string"),
        ({"decisions": [{"title": "t", "needs_owner": 1}]}, "decisions[0].needs_owner must be true or false"),
        ({"blockers": 7}, "blockers must be a list of strings or objects"),
        ({"blockers": [{"needs": "x"}]}, 'blockers[0] must be a non-empty string or an object with a non-empty "what" string'),
        ({"blockers": [{"what": "w", "needs": ["x"]}]}, "blockers[0].needs must be a string"),
        ({"tests": "12 passed"}, "tests must be an object"),
        ({"tests": {"passed": True}}, "tests.passed must be a whole number ≥ 0"),
        ({"tests": {"failed": "3"}}, "tests.failed must be a whole number ≥ 0"),
        ({"tests": {"passed": -1}}, "tests.passed must be a whole number ≥ 0"),
        ({"tests": {"passed": 3, "command": 5}}, "tests.command must be a string"),
        ({"summary": ["a", "b"]}, "summary must be a string"),
        ({"note": 5}, "note must be a string"),
        ({"qa": "pass"}, "qa must be an object"),
        ({"qa": {"passed": 1.5}}, "qa.passed must be a whole number ≥ 0"),
        ({"qa": {"passed": 1, "failed": 0, "env": 3}}, "qa.env must be a string"),
        ({"qa": {"passed": 1, "failed": 0, "cases": {"TC-1": 1}}}, "qa.cases must be an object of strings"),
        ({"qa": {}}, "qa.passed must be a whole number ≥ 0"),
        ({"qa": {"passed": 2, "env": "staging"}}, "qa.failed must be a whole number ≥ 0"),
        ("[" * 200000, "invalid JSON (nested too deeply or a number too large)"),
        ('{"tests": {"passed": 1' + "0" * 6000 + '}}', "invalid JSON (nested too deeply or a number too large)"),
    ]

    def test_report_bad_json_shapes_post_nothing(self):
        t1 = self.n["T1"]
        self.fx("report", t1, "note", "--json", self.put({"decisions": ["first"]}))
        for data, msg in self.BAD + [(None, "cannot read file")]:
            with self.subTest(data=repr(data)[:60]):
                name = "missing.json" if data is None else self.put(data)
                before = self.st()
                p = self.fx("report", t1, "done", "--json", name, "--pr", "77", ok=None)
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                self.assertNotIn("Traceback", p.stderr)
                self.assertEqual(p.stderr.strip().splitlines(), [p.stderr.strip()], "one line")
                self.assertTrue(p.stderr.startswith(f"fx error: {name}: "), p.stderr)
                self.assertIn(msg, p.stderr)
                after = self.st()
                self.assertEqual(after["calls"], before["calls"], "nothing read from or written to GitHub")
                self.assertEqual(after.get("issue_comments"), before.get("issue_comments"))

    def test_report_unknown_keys_warn(self):
        t1 = self.n["T1"]
        p = self.fx("report", t1, "note", "--json", self.put({"decisions": ["Kept it"], "fixed": ["F1"], "notes": "x"}))
        self.assertIn("fx report: ignored keys: fixed, notes", p.stderr)
        self.assertIn("**Kept it**", self.report_body(t1))
        self.assertNotIn("F1", self.report_body(t1))

    def test_report_cleans_stored_data(self):
        t1 = self.n["T1"]
        data = {"decisions": ["str decision", 5, {"why": "no title"}, {"title": "ok", "why": "w"}],
                "blockers": ["old blocker", {"needs": "x"}], "tests": "x", "summary": 5,
                "facts": {"qa": {"passed": "x"}, "review": {"fixed": 1}, "unplanned": 5, "untouched": "a.py",
                          "commits": "x", "touched": [1]},
                "timeline": [{"ts": "2026-11-01 10:00", "event": "started"}, "junk"]}
        s = self.st()
        s.setdefault("issue_comments", []).append(
            {"id": 900, "issue": t1, "user": {"login": "factory-bot"},
             "body": f"{self.MARK}\n## 🧾 Task report\n<!-- fx:data {json.dumps(data)} -->\n"})
        json.dump(s, open(self.state, "w"))
        self.fx("report", t1, "note", "--note", "hi")
        body = self.report_body(t1)
        for text in ["**str decision** — ", "**ok** — w", "old blocker — needs: ?", "**started**", "**note** hi"]:
            self.assertIn(text, body)
        out = self.fx("context", self.n["T2"]).stdout
        self.assertIn("str decision", out)
        self.assertIn("ok — w", out)

    def test_report_titles_stay_one_line(self):
        t1 = self.n["T1"]
        self.fx("report", t1, "blocked", "--json", self.put({"decisions": ["line one\nline two"],
                                                             "blockers": [{"what": "a\n- b", "needs": "c\nd"}]}))
        body = self.report_body(t1)
        self.assertIn("**line one line two**", body)
        self.assertIn("a - b — needs: c d", body)


class PostShapeTest(FxBase):
    """#52: fx review-post and fx qa-post never end in a traceback, and never silently drop a finding or a check."""
    PATCH = [{"filename": "api/inv.py", "patch": "@@ -0,0 +1,3 @@\n+a\n+b\n+c"}]

    def setUp(self):
        super().setUp()
        self.patch_state(files=self.PATCH)

    def put(self, data, name):
        raw = data if isinstance(data, bytes) else (data if isinstance(data, str) else json.dumps(data)).encode("utf-8")
        with open(os.path.join(self.dir, name), "wb") as f:
            f.write(raw)
        return name

    COMMON_BAD = [
        ('["a"]', "the top level must be a JSON object"),
        ('"just text"', "the top level must be a JSON object"),
        ('{"x": [', "invalid JSON"),
        (b'\xff\xfe{"a": 1}', "not UTF-8 text"),
        ("[" * 200000, "invalid JSON (nested too deeply or a number too large)"),
        (None, "cannot read file"),
    ]
    F = {"title": "t", "severity": "major"}
    REVIEW_BAD = [
        ({"summary": "s"}, "findings must be a list of objects (use [] for none)"),
        ({"findings": "none"}, "findings must be a list of objects (use [] for none)"),
        ({"findings": {"title": "t"}}, "findings must be a list of objects (use [] for none)"),
        ({"findings": ["a string"]}, "findings[0] must be an object"),
        ({"findings": [F, 5]}, "findings[1] must be an object"),
        ({"findings": [{"severity": "major"}]}, "findings[0].title must be a non-empty string"),
        ({"findings": [{"title": "  "}]}, "findings[0].title must be a non-empty string"),
        ({"findings": [{"title": 7}]}, "findings[0].title must be a non-empty string"),
        ({"findings": [dict(F, severity="high")]}, "findings[0].severity must be one of critical, major, minor, nit"),
        ({"findings": [dict(F, severity=3)]}, "findings[0].severity must be one of critical, major, minor, nit"),
        ({"findings": [dict(F, status="maybe")]}, "findings[0].status must be one of keep, disputed, dropped"),
        ({"findings": [dict(F, path=5)]}, "findings[0].path must be a string"),
        ({"findings": [dict(F, body=["x"])]}, "findings[0].body must be a string"),
        ({"findings": [dict(F, suggestion=1)]}, "findings[0].suggestion must be a string"),
        ({"findings": [dict(F, source={})]}, "findings[0].source must be a string"),
        ({"findings": [dict(F, line="42")]}, "findings[0].line must be a whole number ≥ 1"),
        ({"findings": [dict(F, line=0)]}, "findings[0].line must be a whole number ≥ 1"),
        ({"findings": [dict(F, line=-3)]}, "findings[0].line must be a whole number ≥ 1"),
        ({"findings": [dict(F, line=True)]}, "findings[0].line must be a whole number ≥ 1"),
        ({"findings": [dict(F, line=1.5)]}, "findings[0].line must be a whole number ≥ 1"),
        ({"summary": ["a"], "findings": []}, "summary must be a string"),
    ]
    C = {"name": "n", "status": "pass"}
    QA_BAD = [
        ({"summary": "s"}, "checks must be a list of objects (use [] for none)"),
        ({"checks": {"name": "n"}}, "checks must be a list of objects (use [] for none)"),
        ({"checks": ["x"]}, "checks[0] must be an object"),
        ({"checks": [{"status": "pass"}]}, "checks[0].name must be a non-empty string"),
        ({"checks": [{"name": "", "status": "pass"}]}, "checks[0].name must be a non-empty string"),
        ({"checks": [{"name": "n"}]}, "checks[0].status must be one of pass, fail, skip, manual"),
        ({"checks": [C, dict(C, status="failed")]}, "checks[1].status must be one of pass, fail, skip, manual"),
        ({"checks": [dict(C, status=None)]}, "checks[0].status must be one of pass, fail, skip, manual"),
        ({"checks": [dict(C, severity="blocker")]}, "checks[0].severity must be one of critical, major, minor, nit"),
        ({"checks": [dict(C, kind=3)]}, "checks[0].kind must be a string"),
        ({"checks": [dict(C, case=5)]}, "checks[0].case must be a string"),
        ({"checks": [dict(C, evidence=["x"])]}, "checks[0].evidence must be a string"),
        ({"checks": [dict(C, details={})]}, "checks[0].details must be a string"),
        ({"checks": [dict(C, path=1)]}, "checks[0].path must be a string"),
        ({"checks": [dict(C, task=1.5)]}, "checks[0].task must be a string or a whole number ≥ 1"),
        ({"checks": [dict(C, task=True)]}, "checks[0].task must be a string or a whole number ≥ 1"),
        ({"checks": [dict(C, task=0)]}, "checks[0].task must be a string or a whole number ≥ 1"),
        ({"checks": [dict(C, line="2")]}, "checks[0].line must be a whole number ≥ 1"),
        ({"summary": 5, "checks": []}, "summary must be a string"),
        ({"env": ["sim"], "checks": []}, "env must be a string"),
        ({"group": 3, "checks": []}, "group must be a string"),
        ({"sha": 123, "checks": []}, "sha must be a string"),
    ]

    def assert_rejected(self, cmd, table):
        for data, msg in self.COMMON_BAD + table:
            with self.subTest(cmd=cmd, data=repr(data)[:70]):
                name = "missing.json" if data is None else self.put(data, "in.json")
                before = self.st()
                p = self.fx(cmd, "77", name, ok=None)
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                self.assertNotIn("Traceback", p.stderr)
                self.assertEqual(p.stderr.strip().splitlines(), [p.stderr.strip()], "one line")
                self.assertTrue(p.stderr.startswith(f"fx error: {name}: "), p.stderr)
                self.assertIn(msg, p.stderr)
                self.assertEqual(self.st(), before, "nothing read from or written to GitHub")

    def test_review_post_bad_json_shapes_post_nothing(self):
        self.assert_rejected("review-post", self.REVIEW_BAD)

    def test_qa_post_bad_json_shapes_post_nothing(self):
        self.assert_rejected("qa-post", self.QA_BAD)

    def test_review_post_accepts_case_variants_and_nulls(self):
        data = {"summary": "s", "dropped": [{"title": "x", "reason": "y"}], "findings": [
            {"title": "Missing auth", "severity": " Major ", "status": "Keep", "path": "api/inv.py", "line": 2,
             "body": None, "suggestion": None, "source": None},
            {"title": "Edge case", "severity": None, "status": None, "path": None, "line": None},
            {"title": "Gone", "severity": "MINOR", "status": "DROPPED"}]}
        p = self.fx("review-post", "77", self.put(data, "f.json"))
        self.assertIn("1 inline + 1 file-level threads, 0 nits", p.stdout)
        self.assertEqual(p.stderr, "")
        s = self.st()
        self.assertTrue(s["reviews"][0]["comments"][0]["body"].startswith("**[major] Missing auth**"))
        self.assertTrue(s["comments"][0]["body"].startswith("**[minor] Edge case**"))  # null severity = minor
        self.assertIn("critical 0 · major 1 · minor 1 · nit 0", s["reviews"][0]["body"])

    def test_review_post_disputed_still_refused_after_shape_check(self):
        data = {"findings": [{"title": "Still open", "severity": "major", "status": "Disputed"}]}
        p = self.fx("review-post", "77", self.put(data, "f.json"), ok=None)
        self.assertEqual(p.returncode, 3)
        self.assertIn("disputed", p.stderr)
        self.assertEqual(self.st().get("reviews", []), [])

    def test_qa_post_accepts_case_variants(self):
        data = {"summary": "s", "env": "sim", "group": "acceptance", "checks": [
            {"name": "Total shown", "status": "PASS", "task": 48, "kind": None},
            {"name": "Arabic layout", "status": " Fail ", "severity": None, "path": "api/inv.py", "line": 2},
            {"name": "Tap through", "status": "Manual"}, {"name": "No device", "status": "skip"}]}
        p = self.fx("qa-post", "77", self.put(data, "qa.json"), ok=None)
        self.assertEqual(p.returncode, 1)
        self.assertIn("FAIL · 1 passed, 1 failed (1 threads), 1 manual, 1 skipped", p.stdout)
        self.assertTrue(self.st()["reviews"][-1]["comments"][0]["body"].startswith("**[major] QA: Arabic layout**"))

    def test_qa_post_empty_checks_list_is_accepted(self):
        p = self.fx("qa-post", "77", self.put({"summary": "nothing applies", "checks": []}, "qa.json"))
        self.assertIn("PASS · 0 passed, 0 failed", p.stdout)

    def test_review_post_accepts_a_reviewer_file_without_warning(self):
        # the address stage posts the verify reviewer's file, which carries a top-level "lens" (agents/reviewer.md)
        p = self.fx("review-post", "77", self.put({"lens": "verify", "summary": "ok", "findings": []}, "f.json"))
        self.assertEqual(p.stderr, "")
        self.assertIn("review posted on #77", p.stdout)

    def test_review_and_qa_post_warn_on_unknown_keys(self):
        p = self.fx("review-post", "77", self.put({"findings": [], "verdict": "ok", "kept": 0}, "f.json"))
        self.assertIn("fx review-post: ignored keys: kept, verdict", p.stderr)
        self.assertIn("review posted on #77", p.stdout)
        p = self.fx("qa-post", "77", self.put({"checks": [{"name": "n", "status": "pass"}], "notes": "x"}, "qa.json"))
        self.assertIn("fx qa-post: ignored keys: notes", p.stderr)
        self.assertIn("PASS", p.stdout)


class NextTest(FxBase):
    BASE_INFO = {"state": "OPEN", "isDraft": False, "mergeable": "MERGEABLE", "headRefOid": "abc1234def"}

    @classmethod
    def setUpClass(cls):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("fx_next_test_mod", FX)
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(mod)
        cls.mod = mod

    def facts(self, **kw):
        d = {"info": dict(self.BASE_INFO), "docs_only": False, "reviewed": True,
             "unreviewed": [], "unresolved": 0, "bad": [], "pending": [], "qa": "success"}
        d.update(kw)
        return d

    def scope_d(self, **kw):
        d = {"mode": "radius", "tests": ["A", "B", "C"], "base": None, "failed": None, "reason": "", "pr": 61}
        d.update(kw)
        return d

    def test_a_run_waiting_for_approval_does_not_hide_review(self):
        """Someone reads the code before approving its run: the approval is named where CI would be."""
        ask = "approve the workflow run for CI on GitHub"
        for fields, stage in (({"reviewed": False}, "review"), ({"unreviewed": None}, "review"),
                              ({"unresolved": 1}, "address"), ({"unreviewed": ["abc"]}, "verify"),
                              ({"bad": ["lint"]}, "wait"), ({"qa": None}, "wait"), ({}, "wait")):
            with self.subTest(fields=fields):
                got, reason = self.mod.next_stage(self.facts(approvals=[ask], **fields), [], True, None)
                self.assertEqual(got, stage, reason)
                self.assertEqual(reason == ask, stage == "wait", reason)
        self.patch_state(files=[{"filename": "src/a.py"}], no_ci=True, workflow_runs=[
            {"id": 1, "workflow_id": 1, "name": "CI", "event": "pull_request", "status": "completed",
             "conclusion": "action_required", "created_at": "2026-01-01T00:00:00Z"}])
        self.assertIn("next #77: review", self.fx("next", "77").stdout)
        p = self.fx("gate", "77", "--no-status", ok=None)
        self.assertEqual(p.returncode, 1)
        self.assertIn(ask, p.stdout)

    def test_qa_reason_with_radius(self):
        self.assertEqual(self.mod.next_stage(self.facts(qa=None), [], True, None, None, {"name": "quick"}, self.scope_d()),
                         ("qa", "first QA run on abc1234 \u2014 lane quick: radius 3 tests (fx qa-scope 61)"))

    def test_qa_reason_full_scope(self):
        d = self.scope_d(mode="full", reason="unmapped: scripts/fx@cmd_brief", tests=[])
        self.assertEqual(self.mod.next_stage(self.facts(qa=None), [], True, None, None, {"name": "quick"}, d)[1],
                         "first QA run on abc1234 \u2014 full (unmapped: scripts/fx@cmd_brief)")

    def test_qa_reason_full_lane_scope_keeps_lane_text(self):
        d = self.scope_d(mode="full", reason="lane full", tests=[])
        self.assertEqual(self.mod.next_stage(self.facts(qa=None), [], True, None, None, {"name": "full"}, d)[1],
                         "first QA run on abc1234 \u2014 lane full: all groups")

    def test_qa_reason_lane_scope_keeps_old_text(self):
        d = self.scope_d(mode="lane")
        self.assertEqual(self.mod.next_stage(self.facts(qa=None), [], True, None, None, {"name": "quick"}, d)[1],
                         "first QA run on abc1234 \u2014 lane quick: test suite + 1 smoke e2e")

    def test_qa_reason_delta(self):
        d = self.scope_d(base="abc9999ff")
        self.assertEqual(self.mod.next_stage(self.facts(qa=None), [], True, None, None, {"name": "quick"}, d),
                         ("qa", "QA on abc1234: radius since abc9999 (fx qa-scope 61)"))

    def test_qa_reason_failure_with_delta(self):
        d = self.scope_d(failed="def5678aa", base="abc9999ff")
        self.assertEqual(self.mod.next_stage(self.facts(qa=None), [], True, "def5678aa", None, {"name": "quick"}, d)[1],
                         "re-run the checks that failed on def5678 + radius since abc9999 (fx qa-scope 61)")

    def test_qa_reason_failure_with_full_scope(self):
        d = self.scope_d(mode="full", reason="map edited", failed="def5678aa", tests=[])
        self.assertEqual(self.mod.next_stage(self.facts(qa=None), [], True, "def5678aa", None, {"name": "quick"}, d)[1],
                         "re-run the checks that failed on def5678 + full (map edited)")

    def test_qa_reason_after_failure_with_scope(self):
        d = self.scope_d(failed="def5678aa")
        self.assertEqual(self.mod.next_stage(self.facts(qa=None), [], True, "def5678aa", None, {"name": "quick"}, d),
                         ("qa", "re-run the checks that failed on def5678 + radius (fx qa-scope 61)"))

    def test_next_stage_table(self):
        ns = self.mod.next_stage
        self.assertEqual(ns(self.facts(info={**self.BASE_INFO, "state": "MERGED"}), [], True, None)[0], "done")
        self.assertEqual(ns(self.facts(info={**self.BASE_INFO, "isDraft": True}), [], True, None), ("ready-pr", "PR is a draft"))
        self.assertEqual(ns(self.facts(reviewed=False, qa=None), [], True, None)[0], "review")
        self.assertEqual(ns(self.facts(unreviewed=None, qa=None), [], True, None)[0], "review")      # rewritten
        self.assertEqual(ns(self.facts(unresolved=3, qa=None), [], True, None), ("address", "3 open thread(s)"))
        self.assertEqual(ns(self.facts(unreviewed=["a1b2c3d4"], qa=None), [], True, None)[0], "verify")
        self.assertEqual(ns(self.facts(info={**self.BASE_INFO, "mergeable": "CONFLICTING"}, qa=None), [], True, None)[0], "resolve-conflicts")
        self.assertEqual(ns(self.facts(bad=["ci", "lint"], qa=None), [], True, None), ("fix-ci", "failing checks: ci, lint"))
        self.assertEqual(ns(self.facts(qa=None), [], True, None), ("qa", "first QA run on abc1234"))
        self.assertEqual(ns(self.facts(qa=None), [], True, "def5678aa"),
                         ("qa", "re-run failed groups + one smoke e2e (last QA failed on def5678)"))
        # QA failed on the head itself with no open thread: re-running qa on the same unchanged head is
        # the wasted QA run the spec rules out — fix first, then QA re-runs the failed groups
        self.assertEqual(ns(self.facts(qa="failure"), [], True, None),
                         ("address", "QA failed on abc1234 and no thread is open — fix the failures in the QA "
                                     "report, then QA re-runs the failed groups"))
        self.assertEqual(ns(self.facts(qa="failure"), [], True, "def5678aa")[0], "address")
        self.assertEqual(ns(self.facts(), ["TC-web-1-01: no QA result on this commit"], True, None),
                         ("qa", "TC-web-1-01: no QA result on this commit"))
        # only reasons a QA run itself can clear go back to qa
        self.assertEqual(ns(self.facts(), ["QA report does not match its status — re-run qa-post"], True, None),
                         ("qa", "QA report does not match its status — re-run qa-post"))
        # every other cases reason is a catalog job, not a QA run: the cases stage
        self.assertEqual(ns(self.facts(), ["code changed but no test case did — add or update one, "
                                           "or open the PR with --no-behavior-change"], True, None),
                         ("cases", "code changed but no test case did — add or update one, "
                                   "or open the PR with --no-behavior-change"))
        self.assertEqual(ns(self.facts(), ["2 malformed case file(s): qa/test-cases/UC-1/TC-ios-1-01.md"],
                          True, None),
                         ("cases", "2 malformed case file(s): qa/test-cases/UC-1/TC-ios-1-01.md"))
        self.assertEqual(ns(self.facts(), ["1 test case change(s) by non-case-writer commits — "
                                           "review thread opened"], True, None),
                         ("cases", "1 test case change(s) by non-case-writer commits — review thread opened"))
        self.assertEqual(ns(self.facts(pending=["ci"]), [], True, None), ("wait", "pending checks: ci"))
        self.assertEqual(ns(self.facts(), [], True, None), ("merge", "gate clear"))
        # docs-only: no review/verify/qa
        self.assertEqual(ns(self.facts(docs_only=True, reviewed=False, unreviewed=None, qa="success"), [], True, None)[0], "merge")
        # docs-only does not bypass the cases gate: catalog reasons route to the cases stage like any PR
        self.assertEqual(ns(self.facts(docs_only=True, qa="success"), ["use case UC-1 removed"], True, None),
                         ("cases", "use case UC-1 removed"))
        # QA not required
        self.assertEqual(ns(self.facts(qa=None), [], False, None)[0], "merge")

    def test_next_stage_order(self):
        ns = self.mod.next_stage
        self.assertEqual(ns(self.facts(unresolved=1, unreviewed=["a1b2c3d"], qa=None), [], True, None)[0], "address")
        self.assertEqual(ns(self.facts(bad=["ci"], qa=None), [], True, None)[0], "fix-ci")
        self.assertEqual(ns(self.facts(pending=["ci"], qa=None), [], True, None)[0], "qa")

    def test_next_walks_the_pipeline(self):
        self.patch_state(files=[{"filename": "api/x.py", "patch": "@@ -0,0 +1,3 @@\n+a\n+b\n+c"}])
        # fresh PR -> review
        self.assertIn("next #77: review —", self.fx("next", "77").stdout)
        # review with two findings -> address
        findings = {"summary": "Two issues.", "findings": [
            {"path": "api/x.py", "line": 1, "severity": "major", "title": "Auth missing", "body": "x"},
            {"path": "api/x.py", "line": 2, "severity": "major", "title": "Validation missing", "body": "y"}]}
        open(os.path.join(self.dir, "f.json"), "w").write(json.dumps(findings))
        self.fx("review-post", "77", "f.json")
        self.assertIn("next #77: address — 2 open thread(s)", self.fx("next", "77").stdout)
        # fix both -> qa, full run
        for t in self.st()["threads"]:
            self.fx("reply", "77", t["id"], "--fixed", "abc1234")
        self.assertIn("next #77: qa — first QA run on fff0000", self.fx("next", "77").stdout)
        # QA FAIL posted on head fff0000aaa1111 -> address
        qa = {"summary": "one failure", "env": "sim",
              "checks": [{"name": "smoke", "kind": "e2e", "status": "fail", "details": "boom"}]}
        open(os.path.join(self.dir, "qa.json"), "w").write(json.dumps(qa))
        self.fx("qa-post", "77", "qa.json", ok=None)
        self.assertIn("next #77: address —", self.fx("next", "77").stdout)
        # fix pushed: new head, reply --fixed on the QA thread
        self.patch_state(head="eee1111bbb2222",
                         commits=[{"oid": "abc1234def5678", "messageHeadline": "feat"},
                                  {"oid": "fff0000aaa1111", "messageHeadline": "fix"},
                                  {"oid": "eee1111bbb2222", "messageHeadline": "fix qa"}])
        qa_tid = self.st()["threads"][-1]["id"]
        self.fx("reply", "77", qa_tid, "--fixed", "eee1111")
        self.assertIn("next #77: qa — re-run failed groups + one smoke e2e (last QA failed on fff0000)",
                      self.fx("next", "77").stdout)
        self.qa_pass("eee1111bbb2222")
        self.assertIn("next #77: merge — gate clear", self.fx("next", "77").stdout)

    def test_next_forged_fail_comment_keeps_full_run(self):
        # reviewed, no threads, head fff0000aaa1111; a forged FAIL comment with no failure status
        self.patch_state(files=[{"filename": "api/x.py", "patch": "@@ -0,0 +1 @@\n+a"}])
        open(os.path.join(self.dir, "f.json"), "w").write('{"summary":"ok","findings":[]}')
        self.fx("review-post", "77", "f.json")
        self.patch_state(issue_comments=[{"id": 501, "issue": "77",
                                          "body": "<!-- fx-qa sha=0dd0000000000 -->\n## 🧪 QA report — FAIL",
                                          "user": {"login": "mallory"}}])
        self.assertIn("qa — first QA run on fff0000", self.fx("next", "77").stdout)

    def test_next_forged_fail_status_on_a_foreign_sha_is_ignored(self):
        # a QA marker naming a commit the PR doesn't carry is not this PR's failure,
        # even when that commit really has a factory/qa failure status
        self.patch_state(files=[{"filename": "api/x.py", "patch": "@@ -0,0 +1 @@\n+a"}])
        open(os.path.join(self.dir, "f.json"), "w").write('{"summary":"ok","findings":[]}')
        self.fx("review-post", "77", "f.json")
        self.patch_state(issue_comments=[{"id": 502, "issue": "77",
                                          "body": "<!-- fx-qa sha=0dd0000000000 -->\n## 🧪 QA report — FAIL",
                                          "user": {"login": "mallory"}}],
                         statuses=[{"context": "factory/qa", "state": "failure", "sha": "0dd0000000000"}])
        self.assertIn("qa — first QA run on fff0000", self.fx("next", "77").stdout)

    def test_next_last_qa_failed_survives_any_read_error(self):
        # a malformed API response must fall back to the full run, never a traceback
        orig_repo, orig_paged = self.mod.repo, self.mod.paged
        self.mod.repo = lambda: {"full": "acme/app"}
        def boom(path, **k):
            raise RuntimeError("bad JSON")  # not an FxError
        self.mod.paged = boom
        try:
            self.assertIsNone(self.mod.last_qa_failed(77, "abc1234"))
        finally:
            self.mod.repo, self.mod.paged = orig_repo, orig_paged

    def test_next_comments_unreadable_falls_back(self):
        # reviewed, no threads; comments unreadable -> full run, no traceback
        self.patch_state(files=[{"filename": "api/x.py", "patch": "@@ -0,0 +1 @@\n+a"}])
        open(os.path.join(self.dir, "f.json"), "w").write('{"summary":"ok","findings":[]}')
        self.fx("review-post", "77", "f.json")
        self.patch_state(comments_fail=True)
        p = self.fx("next", "77")
        self.assertIn("qa — first QA run", p.stdout)
        self.assertNotIn("Traceback", p.stderr)

    def test_next_stage_unknown_mergeability_waits_and_holds_the_carry(self):
        ns = self.mod.next_stage
        self.assertEqual(ns(self.facts(info={**self.BASE_INFO, "mergeable": "UNKNOWN"}), [], True, None),
                         ("wait", "GitHub is still computing mergeability"))
        # rule 8 stays closed while mergeability is unknown, so qa-carry is never dispatched on it
        self.assertFalse(self.mod.rule8_applies(
            self.facts(info={**self.BASE_INFO, "mergeable": "UNKNOWN"}, qa=None), True))

    def test_next_stage_unknown_mergeability_after_the_review_rules(self):
        # UNKNOWN sits directly before resolve-conflicts, not before the review rules:
        # a fresh unreviewed PR still routes to review; a reviewed clean one waits
        ns = self.mod.next_stage
        self.assertEqual(ns(self.facts(reviewed=False, unreviewed=None,
                                       info={**self.BASE_INFO, "mergeable": "UNKNOWN"}), [], True, None)[0],
                         "review")
        self.assertEqual(ns(self.facts(info={**self.BASE_INFO, "mergeable": "UNKNOWN"}), [], True, None),
                         ("wait", "GitHub is still computing mergeability"))

    def test_next_is_read_only(self):
        self.patch_state(files=[{"filename": "api/x.py", "patch": "@@ -0,0 +1 @@\n+a"}])
        open(os.path.join(self.dir, "f.json"), "w").write('{"summary":"ok","findings":[]}')
        self.fx("review-post", "77", "f.json")
        before = self.st()
        self.fx("next", "77")
        after = self.st()
        self.assertEqual(before.get("statuses"), after.get("statuses"))
        self.assertEqual(before.get("issue_comments"), after.get("issue_comments"))
        for key in ("reviews", "comments", "threads"):  # next must not create reviews/comments/threads either
            if key in before:
                self.assertEqual(before[key], after[key], f"next must not change {key}")

    TC_PATCH = "@@ -3,2 +3,2 @@\n 1. Open Premium → plans shown\n-2. Tap Monthly → badge in 5 s\n+2. Tap Monthly → badge in 9 s"

    def test_next_is_read_only_with_cases_and_a_protected_case_change(self):
        # cases on + a step change by a non-case-writer commit: fx next computes the reasons and routes
        # to the cases stage, posting nothing; fx gate / fx cases check keep opening the thread
        self.fx("setup", "--platform", "ios", "--product-repo", "acme/product")
        self.patch_state(repos={"acme/app": {"files": {TC_PATH: TC_IOS}}, "acme/product": {"files": {UC_PATH: UC12}}})
        self.patch_state(files=[{"filename": TC_PATH, "patch": "@@ -0,0 +1 @@\n+x"}])
        self.write("qa.json", json.dumps({"sha": "fff0000aaa1111", "summary": "s", "env": "sim",
                                          "checks": [{"name": "sub", "kind": "e2e", "status": "pass",
                                                      "case": "TC-ios-012-01"}]}))
        self.fx("qa-post", "77", "qa.json", ok=None)
        self.patch_state(commits=[{"oid": "abc1234def5678", "messageHeadline": "tweak steps"},
                                   {"oid": "fff0000aaa1111", "messageHeadline": "fix"}],
                         commit_files={"abc1234def5678": [{"filename": TC_PATH, "patch": self.TC_PATCH}]})
        open(os.path.join(self.dir, "f.json"), "w").write('{"summary":"ok","findings":[]}')
        self.fx("review-post", "77", "f.json")
        before = self.st()
        p = self.fx("next", "77")
        after = self.st()
        self.assertIn("next #77: cases — 1 test case change(s) by non-case-writer commits", p.stdout)
        for key in ("statuses", "issue_comments", "reviews", "comments", "threads"):
            self.assertEqual(before.get(key), after.get(key), f"next must not change {key}")

    def test_next_qa_failure_without_an_open_thread_routes_to_address(self):
        # QA failed on the head and the owner waived its threads: saying qa again on the same unchanged
        # head re-runs QA for nothing — address must fix the failures in the report first
        self.patch_state(files=[{"filename": "api/x.py", "patch": "@@ -0,0 +1 @@\n+a"}])
        open(os.path.join(self.dir, "f.json"), "w").write('{"summary":"ok","findings":[]}')
        self.fx("review-post", "77", "f.json")
        qa = {"summary": "one failure", "env": "sim",
              "checks": [{"name": "smoke", "kind": "e2e", "status": "fail", "details": "boom",
                          "path": "api/x.py", "line": 1}]}
        open(os.path.join(self.dir, "qa.json"), "w").write(json.dumps(qa))
        self.fx("qa-post", "77", "qa.json", ok=None)
        self.assertIn("next #77: address — 1 open thread(s)", self.fx("next", "77").stdout)
        self.fx("reply", "77", self.st()["threads"][-1]["id"], "--ignore", "owner waived")
        self.assertIn("next #77: address — QA failed on fff0000 and no thread is open — "
                      "fix the failures in the QA report, then QA re-runs the failed groups",
                      self.fx("next", "77").stdout)

    def test_gate_blocked_line_names_next_stage(self):
        # reviewed, no threads, checks pass, QA missing
        self.patch_state(files=[{"filename": "api/x.py", "patch": "@@ -0,0 +1 @@\n+a"}])
        open(os.path.join(self.dir, "f.json"), "w").write('{"summary":"ok","findings":[]}')
        self.fx("review-post", "77", "f.json")
        self.assertTrue(self.fx("gate", "77", ok=None).stdout.rstrip().endswith("→ next: qa"))
        self.qa_pass("fff0000aaa1111")
        self.assertNotIn("→ next", self.fx("gate", "77").stdout)


class QaCarryTest(FxBase):
    QA = "fff0000aaa1111"
    MERGE = "mmm0000aaa1111"
    BASE_C = "bbb2222ccc3333"

    @classmethod
    def setUpClass(cls):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("fx_carry_test_mod", FX)
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(mod)
        cls.mod = mod

    def reviewed(self):
        self.patch_state(files=[{"filename": "api/x.py", "patch": "@@ -0,0 +1 @@\n+a"}])
        open(os.path.join(self.dir, "f.json"), "w").write('{"summary":"ok","findings":[]}')
        self.fx("review-post", "77", "f.json")

    def qa_pass_with_report(self):
        qa = {"sha": self.QA, "summary": "all green", "env": "sim",
              "checks": [{"name": "login flow", "kind": "e2e", "status": "pass", "case": "TC-web-1-01"}]}
        open(os.path.join(self.dir, "qa.json"), "w").write(json.dumps(qa))
        self.fx("qa-post", "77", "qa.json")

    def merged_head(self, files=None, status="behind", compares=None):
        commits = [{"oid": "abc1234def5678", "messageHeadline": "feat"},
                   {"oid": self.QA, "messageHeadline": "fix"},
                   {"oid": self.MERGE, "messageHeadline": "Merge main into feat",
                    "parents": [self.QA, self.BASE_C]}]
        compares = compares if compares is not None else dict([
            (f"main...{self.BASE_C}", {"status": status}),
            (f"main...{self.QA}", {"files": [{"filename": "api/x.py"}]}),
            (f"{self.QA}...{self.MERGE}", {"status": "ahead",
                                           "files": files if files is not None else [{"filename": "README.md"}]})])
        self.patch_state(head=self.MERGE, commits=commits, compare=compares)

    def forge_report(self, body, author=None):
        s = self.st()
        c = {"id": 900 + len(s.get("issue_comments", [])), "issue": "77", "body": body, "user": {"login": "mallory"}}
        if author:
            c["author_association"] = author
        s.setdefault("issue_comments", []).append(c)
        json.dump(s, open(self.state, "w"))

    def qa_status(self, sha):
        return [s for s in self.st().get("statuses", [])
                if s.get("sha") == sha and s.get("context") == "factory/qa"]

    def test_next_stage_carry_rows(self):
        ns = self.mod.next_stage
        base = dict(NextTest.BASE_INFO)
        f = dict(info=dict(base),
                 docs_only=False, reviewed=True, unreviewed=[], unresolved=0, bad=[], pending=[], qa=None)
        self.assertEqual(ns(f, [], True, None, self.QA),
                         ("qa-carry", "merge from main touched none of the PR's files; QA passed on fff0000"))
        f2 = dict(f, info={**base, "baseRefName": "develop"})
        self.assertEqual(ns(f2, [], True, None, self.QA)[1],
                         "merge from develop touched none of the PR's files; QA passed on fff0000")
        f3 = dict(f, pending=["ci"])
        self.assertEqual(ns(f3, [], True, None, self.QA),
                         ("wait", "pending checks: ci — then qa-carry from fff0000"))
        self.assertEqual(ns(f, [], True, None, None)[0], "qa")  # no carry: full run
        fok = dict(f, qa="success")
        self.assertEqual(ns(fok, [], True, None, self.QA)[0], "merge")  # QA passed: rule 8 skipped

    def test_qa_carry_end_to_end(self):
        self.reviewed()
        self.qa_pass_with_report()
        self.merged_head()
        self.assertIn("next #77: qa-carry — merge from main touched none of the PR's files; QA passed on fff0000",
                      self.fx("next", "77").stdout)
        p = self.fx("qa-carry", "77")
        self.assertIn("qa-carry #77: carried QA from fff0000 to mmm0000", p.stdout)
        got = self.qa_status(self.MERGE)
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0]["description"].startswith("carried from fff0000 · "), got[0]["description"])
        self.assertIn("cases#", got[0]["description"])
        rep = [c for c in self.st().get("issue_comments", []) if "<!-- fx-qa sha=%s -->" % self.MERGE in c["body"]]
        self.assertEqual(len(rep), 1)
        self.assertIn("<!-- fx:cases ", rep[0]["body"])
        self.assertIn("## 🧪 QA report — PASS (carried from fff0000)", rep[0]["body"])
        gate = self.fx("gate", "77")
        self.assertIn("gate #77: PASS", gate.stdout)

    def test_carry_needs_the_host_only_checks_on_the_qa_run(self):
        """A host-only check that the QA'd commit never ran can't be carried; one that ran is, more than once."""
        self.MERGE = "ddd0000aaa1111"  # the report marker takes real commit ids only
        self.reviewed()
        self.qa_pass_with_report()
        self.merged_head()
        host = {"name": "ios sim | arm64", "run": "make ios", "why": "needs a simulator"}
        db = {"name": "db", "run": "make db", "why": "needs postgres", "paths": ["db/**"]}
        self.write(".factory/config.json", json.dumps({"qa": {"host_only_checks": [host, db]}}))
        self.refused_posts_nothing("QA on fff0000 shows no result for host-only check(s): ios sim | arm64")
        self.patch_state(head=self.QA, statuses=[], issue_comments=[
            c for c in self.st()["issue_comments"] if "fx-qa" not in c["body"]])
        self.write("qa.json", json.dumps({"sha": self.QA, "summary": "all green", "env": "sim", "checks": [
            *({"name": f"flow {i}", "kind": "e2e", "status": "pass"} for i in range(160)),
            {"name": host["name"], "status": "pass"}]}))  # the report shows 150 rows
        self.fx("qa-post", "77", "qa.json")
        self.merged_head()
        self.assertIn("carried QA from fff0000 to ddd0000", self.fx("qa-carry", "77").stdout)
        again = "eee0000aaa1111"
        s = self.st()
        s["commits"].append({"oid": again, "messageHeadline": "Merge main", "parents": [self.MERGE, self.BASE_C]})
        s["compare"].update({f"main...{self.MERGE}": {"files": [{"filename": "api/x.py"}]},
                             f"{self.MERGE}...{again}": {"status": "ahead", "files": [{"filename": "README.md"}]}})
        s["head"] = again
        json.dump(s, open(self.state, "w"))
        self.assertIn("carried QA from ddd0000 to eee0000", self.fx("qa-carry", "77").stdout)

    def test_no_ci_is_no_checks_error_and_carry_still_holds(self):
        # a repo with no checks configured: 'gh pr checks' exits 1 with empty stdout and says so —
        # the gate must treat it as no checks (not an unknown state) and a clean merge from the base
        # still gets qa-carry (the owner chose to carry QA even with no CI)
        self.reviewed()
        self.qa_pass_with_report()
        self.merged_head()
        self.patch_state(no_ci=True)
        self.assertIn("next #77: qa-carry — merge from main touched none of the PR's files; QA passed on fff0000",
                      self.fx("next", "77").stdout)
        self.assertIn("qa-carry #77: carried QA from fff0000 to mmm0000", self.fx("qa-carry", "77").stdout)
        self.assertIn("gate #77: PASS", self.fx("gate", "77").stdout)

    def refused_posts_nothing(self, frag, nxt_frag="qa — first QA run"):
        before = (len(self.st().get("statuses", [])), len(self.st().get("issue_comments", [])))
        p = self.fx("qa-carry", "77", ok=None)
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn(frag, p.stderr, p.stdout + p.stderr)
        self.assertIn("nothing posted", p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        after = (len(self.st().get("statuses", [])), len(self.st().get("issue_comments", [])))
        self.assertEqual(before, after)
        nxt = self.fx("next", "77").stdout
        self.assertIn(nxt_frag, nxt)
        self.assertNotIn("qa-carry", nxt)

    def test_qa_carry_refuses_normal_commit(self):
        self.reviewed()
        self.qa_pass_with_report()
        self.patch_state(head="ggg0000aaa1111",
                         commits=[{"oid": "abc1234def5678", "messageHeadline": "feat"},
                                  {"oid": self.QA, "messageHeadline": "fix"},
                                  {"oid": "ggg0000aaa1111", "messageHeadline": "fix more"}])
        self.refused_posts_nothing("rule 8", "verify — 1 commit(s) since the review")

    def test_qa_carry_refuses_merge_touching_pr_file(self):
        self.reviewed()
        self.qa_pass_with_report()
        self.merged_head(files=[{"filename": "api/x.py"}])
        self.refused_posts_nothing("merge touched PR file(s): api/x.py")

    def test_qa_carry_refuses_merge_of_branch_not_on_base(self):
        self.reviewed()
        self.qa_pass_with_report()
        self.merged_head(status="diverged")
        self.refused_posts_nothing("diverged")

    def test_qa_carry_refuses_capped_compare(self):
        self.reviewed()
        self.qa_pass_with_report()
        self.merged_head(files=[{"filename": f"d/{i}.py"} for i in range(300)])
        self.refused_posts_nothing("capped")

    def test_qa_carry_refuses_without_earlier_pass(self):
        self.reviewed()
        self.merged_head()
        self.refused_posts_nothing("no earlier QA pass")

    def test_qa_carry_refuses_on_read_error(self):
        self.reviewed()
        self.qa_pass(self.QA)
        self.merged_head()
        self.patch_state(commits_fail=True)
        self.refused_posts_nothing("nothing posted", "wait — cannot read the PR's commit list:")

    def test_qa_carry_refuses_without_qa_report(self):
        self.reviewed()
        self.qa_pass(self.QA)  # status but no report comment: nothing to copy the marker from
        self.merged_head()
        self.refused_posts_nothing("no earlier QA pass")

    def test_carry_probe_reads_no_commit_status_without_a_qa_report(self):
        # a first-QA PR (the normal case) has no fx-qa report comment at all: the carry probe must
        # return without reading any commit status — it used to walk up to 20 statuses on every call
        self.reviewed()
        self.merged_head()
        before = self.st().get("status_gets", 0)
        self.assertIn("qa — first QA run on mmm0000", self.fx("next", "77").stdout)
        self.assertEqual(self.st().get("status_gets", 0), before + 1,
                         "only gate_facts' own head read: the carry probe read no commit status")

    def test_carry_probe_reads_statuses_when_a_qa_report_exists(self):
        self.reviewed()
        self.qa_pass_with_report()
        self.merged_head()
        before = self.st().get("status_gets", 0)
        self.assertIn("next #77: qa-carry", self.fx("next", "77").stdout)
        self.assertGreaterEqual(self.st().get("status_gets", 0), before + 2,
                                "the probe walks the chain's commit statuses to find the pass")

    def test_qa_carry_ignores_a_forged_report(self):
        # anyone can comment a QA report; only the report whose cases marker matches the cases# hash
        # in the writer-set factory/qa status is copied
        self.reviewed()
        self.qa_pass_with_report()
        self.merged_head()
        self.forge_report(f"<!-- fx-qa sha={self.QA} -->\n"
                          '<!-- fx:cases {"TC-web-1-01": "fail"} -->\n## 🧪 QA report — PASS\n')
        self.assertIn("next #77: qa-carry", self.fx("next", "77").stdout)
        self.fx("qa-carry", "77")
        rep = [c for c in self.st().get("issue_comments", []) if "<!-- fx-qa sha=%s -->" % self.MERGE in c["body"]]
        self.assertEqual(len(rep), 1)
        self.assertIn('<!-- fx:cases {"TC-web-1-01": "pass"} -->', rep[0]["body"],
                      "the real report's marker, not the forged one")
        self.assertNotIn('"fail"', rep[0]["body"])
        self.assertIn("gate #77: PASS", self.fx("gate", "77").stdout)

    def test_qa_carry_refuses_only_a_forged_report(self):
        self.reviewed()
        self.merged_head()
        self.patch_state(statuses=[{"context": "factory/qa", "state": "success", "sha": self.QA,
                                    "description": "1 passed, 0 failed · cases#"
                                    + self.mod.cases_hash({"TC-web-1-01": "pass"})}])
        self.forge_report(f"<!-- fx-qa sha={self.QA} -->\n"
                          '<!-- fx:cases {"TC-web-1-01": "fail"} -->\n## 🧪 QA report — PASS\n')
        self.refused_posts_nothing("matches the cases#")

    def test_qa_carry_refuses_delete_of_pr_file(self):
        self.reviewed()
        self.qa_pass_with_report()
        self.merged_head(files=[{"filename": "api/x.py", "status": "removed"}])
        self.refused_posts_nothing("merge touched PR file(s): api/x.py")

    def test_qa_carry_refuses_merge_touching_a_pr_rename_old_path(self):
        self.reviewed()
        self.patch_state(files=[{"filename": "api/x_new.py", "previous_filename": "api/x_old.py",
                                 "patch": "@@ -0,0 +1 @@\n+a"}])
        self.qa_pass_with_report()
        self.merged_head(files=[{"filename": "api/y_new.py", "previous_filename": "api/x_old.py",
                                 "status": "renamed"}])
        self.refused_posts_nothing("merge touched PR file(s): api/x_old.py")

    def test_qa_carry_refuses_capped_merge_base_compare(self):
        self.reviewed()
        self.qa_pass_with_report()
        self.merged_head(compares={"main...%s" % self.BASE_C: {"status": "behind"},
                                   "main...%s" % self.QA: {"files": [{"filename": f"d/{i}.py"} for i in range(300)]},
                                   "%s...%s" % (self.QA, self.MERGE): {"status": "ahead",
                                                                       "files": [{"filename": "README.md"}]}})
        self.refused_posts_nothing("capped at 300")

    def test_qa_carry_accepts_octopus_merge_with_every_parent_on_base(self):
        second = "ccc0000aaa1111"
        self.reviewed()
        self.qa_pass_with_report()
        self.merged_head(compares={
            f"main...{self.BASE_C}": {"status": "behind"}, f"main...{second}": {"status": "behind"},
            f"main...{self.QA}": {"files": [{"filename": "api/x.py"}]},
            f"{self.QA}...{self.MERGE}": {"status": "ahead", "files": [{"filename": "README.md"}]}})
        self.patch_state(commits=[{"oid": "abc1234def5678", "messageHeadline": "feat"},
                                  {"oid": self.QA, "messageHeadline": "fix"},
                                  {"oid": self.MERGE, "messageHeadline": "Merge main into feat",
                                   "parents": [self.QA, self.BASE_C, second]}])
        p = self.fx("qa-carry", "77")
        self.assertIn("qa-carry #77: carried QA from fff0000 to mmm0000", p.stdout)
        self.assertIn("gate #77: PASS", self.fx("gate", "77").stdout)

    def test_qa_carry_refuses_octopus_parent_off_base(self):
        second = "ccc0000aaa1111"
        self.reviewed()
        self.qa_pass_with_report()
        self.merged_head(compares={
            f"main...{self.BASE_C}": {"status": "behind"}, f"main...{second}": {"status": "diverged"},
            f"main...{self.QA}": {"files": [{"filename": "api/x.py"}]},
            f"{self.QA}...{self.MERGE}": {"status": "ahead", "files": [{"filename": "README.md"}]}})
        self.patch_state(commits=[{"oid": "abc1234def5678", "messageHeadline": "feat"},
                                  {"oid": self.QA, "messageHeadline": "fix"},
                                  {"oid": self.MERGE, "messageHeadline": "Merge main into feat",
                                   "parents": [self.QA, self.BASE_C, second]}])
        self.refused_posts_nothing("diverged")

    def test_qa_carry_refuses_when_qa_sha_is_not_an_ancestor(self):
        self.reviewed()
        self.qa_pass_with_report()
        self.merged_head(compares={"main...%s" % self.BASE_C: {"status": "behind"},
                                   "main...%s" % self.QA: {"files": [{"filename": "api/x.py"}]},
                                   "%s...%s" % (self.QA, self.MERGE): {"status": "diverged",
                                                                       "files": [{"filename": "README.md"}]}})
        self.refused_posts_nothing("not an ancestor")

    def test_qa_carry_refuses_open_review_threads(self):
        self.reviewed()
        findings = {"summary": "One issue.", "findings": [
            {"path": "api/x.py", "line": 1, "severity": "major", "title": "Auth missing", "body": "x"}]}
        open(os.path.join(self.dir, "f2.json"), "w").write(json.dumps(findings))
        self.fx("review-post", "77", "f2.json")
        self.merged_head()
        self.refused_posts_nothing("rule 8", "address — 1 open thread(s)")

    def test_qa_carry_refuses_failing_checks(self):
        self.reviewed()
        self.qa_pass_with_report()
        self.merged_head()
        self.patch_state(checks=[{"name": "ci", "bucket": "fail"}])
        self.refused_posts_nothing("failing checks: ci", "fix-ci — failing checks")

    def test_qa_carry_refuses_pending_checks(self):
        self.reviewed()
        self.qa_pass_with_report()
        self.merged_head()
        self.patch_state(checks=[{"name": "ci", "bucket": "pending"}])
        before = (len(self.st().get("statuses", [])), len(self.st().get("issue_comments", [])))
        p = self.fx("qa-carry", "77", ok=None)
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("pending checks: ci", p.stderr, p.stdout + p.stderr)
        self.assertIn("nothing posted", p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        after = (len(self.st().get("statuses", [])), len(self.st().get("issue_comments", [])))
        self.assertEqual(before, after)
        nxt = self.fx("next", "77").stdout
        self.assertIn("wait — pending checks: ci", nxt)
        self.assertIn("qa-carry from fff0000", nxt)

    def test_qa_carry_refuses_when_compare_fails(self):
        self.reviewed()
        self.qa_pass_with_report()
        self.merged_head()
        for fail in ([404, "Not Found"], [403, "API rate limit exceeded"]):
            self.patch_state(compare_fail=fail)
            p = self.fx("qa-carry", "77", ok=None)
            self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)  # fail closed
            self.assertIn("cannot compare", p.stderr, p.stdout + p.stderr)
            self.assertIn("nothing posted", p.stderr)
            self.assertNotIn("Traceback", p.stderr)
            self.assertEqual([s for s in self.st().get("statuses", []) if s.get("sha") == self.MERGE], [])
            self.patch_state(compare_fail=None)
            self.patch_state(compare={"main...%s" % self.BASE_C: {"status": "behind"},
                                      "main...%s" % self.QA: {"files": [{"filename": "api/x.py"}]},
                                      "%s...%s" % (self.QA, self.MERGE): {"status": "ahead",
                                                                          "files": [{"filename": "README.md"}]}})

    def test_qa_carry_comment_post_failure_names_the_status(self):
        self.reviewed()
        self.qa_pass_with_report()
        self.merged_head()
        self.patch_state(comment_post_fail=True)
        p = self.fx("qa-carry", "77", ok=None)
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        self.assertIn("status was written", p.stderr, p.stdout + p.stderr)
        self.assertIn("report comment failed", p.stderr)
        got = self.qa_status(self.MERGE)
        self.assertEqual(len(got), 1, "the status write stands")
        self.assertTrue(got[0]["description"].startswith("carried from fff0000 · "), got[0]["description"])

    def test_qa_carry_refuses_when_comments_unreadable(self):
        # a read failure before any write: refused, nothing posted
        self.reviewed()
        self.qa_pass(self.QA)
        self.merged_head()
        self.patch_state(comments_fail=True)
        self.refused_posts_nothing("nothing posted")

    def test_qa_carry_refuses_when_the_status_write_fails(self):
        self.reviewed()
        self.qa_pass_with_report()
        self.merged_head()
        for knob in (403, [422, "Validation Failed"]):
            self.patch_state(status_post_fail=knob)
            p = self.fx("qa-carry", "77", ok=None)
            self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertIn("refused the factory/qa status", p.stderr, p.stdout + p.stderr)
            self.assertIn("nothing posted", p.stderr)
            self.assertNotIn("Traceback", p.stderr)
            self.assertEqual(self.qa_status(self.MERGE), [], "no status, no comment — the carry aborted")
            rep = [c for c in self.st().get("issue_comments", []) if "carried from" in c["body"]]
            self.assertEqual(rep, [])
            self.patch_state(status_post_fail=None)

    def test_qa_carry_writes_one_carry_level_and_keeps_the_hash(self):
        self.reviewed()
        h = self.mod.cases_hash({"TC-web-1-01": "pass"})
        src = "carried from eee1111bbb2222 · 3 passed, 0 failed, 1 manual, 2 skipped · " + "details " * 12 \
              + f" · cases#{h}"
        self.patch_state(statuses=[{"context": "factory/qa", "state": "success", "sha": self.QA, "description": src}])
        self.forge_report(f"<!-- fx-qa sha={self.QA} -->\n"
                          '<!-- fx:cases {"TC-web-1-01": "pass"} -->\n## 🧪 QA report — PASS\n')
        self.merged_head()
        self.assertGreater(len(src), 139)
        p = self.fx("qa-carry", "77")
        got = self.qa_status(self.MERGE)[0]["description"]
        self.assertLessEqual(len(got), 139, got)
        self.assertTrue(got.startswith("carried from fff0000 · "), got)
        self.assertEqual(got.count("carried from"), 1, f"chain stripped: {got}")
        self.assertTrue(got.endswith(f"cases#{h}"), f"hash kept: {got}")
        self.assertIn(f"cases#{h}", got)

    def test_four_chained_carries_keep_the_cases_hash(self):
        self.reviewed()
        self.qa_pass_with_report()
        h = self.mod.cases_hash({"TC-web-1-01": "pass"})
        prev = self.QA
        for i in range(4):
            head = f"aaa{i + 1}0000bbb2222"
            self.patch_state(head=head,
                             commits=[{"oid": "abc1234def5678", "messageHeadline": "feat"},
                                      {"oid": self.QA, "messageHeadline": "fix"},
                                      *[{"oid": f"aaa{j + 1}0000bbb2222", "messageHeadline": "Merge main into feat",
                                         "parents": [f"aaa{j}0000bbb2222" if j else self.QA, self.BASE_C]}
                                        for j in range(i + 1)]],
                             compare={"main...%s" % self.BASE_C: {"status": "behind"},
                                      "main...%s" % prev: {"files": [{"filename": "api/x.py"}]},
                                      "%s...%s" % (prev, head): {"status": "ahead",
                                                                 "files": [{"filename": "README.md"}]}})
            self.fx("qa-carry", "77")
            self.assertIn("gate #77: PASS", self.fx("gate", "77").stdout)
            desc = self.qa_status(head)[0]["description"]
            self.assertIn(f"cases#{h}", desc, f"carry {i + 1} kept the hash: {desc}")
            self.assertEqual(desc.count("carried from"), 1, f"one level per carry: {desc}")
            prev = head

    def test_qa_carry_refuses_when_cases_enabled_and_no_cases_hash(self):
        self.reviewed()
        self.qa_pass(self.QA)  # status without a description: no cases hash anywhere
        self.report(self.QA)   # a writer QA report comment exists, so the probe walks the chain
        self.merged_head()
        self.write(".factory/config.json", json.dumps({"qa": {"required": True}, "platform": "ios"}))
        before = (len(self.st().get("statuses", [])), len(self.st().get("issue_comments", [])))
        p = self.fx("qa-carry", "77", ok=None)
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("no cases# in its factory/qa status", p.stderr, p.stdout + p.stderr)
        self.assertIn("nothing posted", p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        after = (len(self.st().get("statuses", [])), len(self.st().get("issue_comments", [])))
        self.assertEqual(before, after)

    def test_gate_sees_qa_status_beyond_30_contexts(self):
        self.reviewed()
        for n_others, note in ((35, "past the default page of 30"), (105, "onto a second page")):
            others = [{"context": f"ci/{i:03d}", "state": "success", "sha": "fff0000aaa1111"}
                      for i in range(n_others)]
            self.patch_state(statuses=[*others, {"context": "factory/qa", "state": "success",
                                                 "sha": "fff0000aaa1111"}])
            self.assertIn("gate #77: PASS", self.fx("gate", "77").stdout, note)
            self.assertIn(self.qa_status("fff0000aaa1111")[-1]["state"], "success")

    # --- delta chain: a delta pass counts only when every link back to a full pass is verified ---
    HEAD = "fff0000aaa1111"
    Q = "abc1234def5678"
    P = "aaa1111bbb2222"

    def delta_setup(self, head_desc, q=("success", "plain"), p=None, ahead=("Q", "P"), extra_commits=False):
        """H (= the PR head) is a delta from Q; Q is described by `q`; optional P below Q."""
        self.reviewed()
        sts = [{"context": "factory/qa", "state": "success", "sha": self.HEAD, "description": head_desc}]
        if q:
            sts.append({"context": "factory/qa", "state": q[0], "sha": self.Q,
                        "description": "all green · cases#deadbeef" if q[1] == "plain" else q[1]})
        if p:
            sts.append({"context": "factory/qa", "state": p[0], "sha": self.P, "description": "plain pass"})
        commits = [{"oid": self.Q, "messageHeadline": "feat"}, {"oid": self.HEAD, "messageHeadline": "fix"}]
        if p:
            commits.insert(0, {"oid": self.P, "messageHeadline": "base"})
        cmp = {f"{self.Q}...{self.HEAD}": {"status": "ahead"}, f"{self.P}...{self.Q}": {"status": "ahead"}}
        self.patch_state(statuses=sts, commits=commits, compare=cmp)

    DELTA_Q = "2 passed · delta from abc1234 · cases#deadbeefdeadbeefdeadbeef"

    def blocked_msg(self, base7="abc1234"):
        return f"QA on fff0000 covers only the delta from {base7}, which has no valid QA pass — re-run QA"

    def test_gate_delta_base_passed(self):
        self.delta_setup(self.DELTA_Q)
        self.assertIn("gate #77: PASS", self.fx("gate", "77", "--no-status").stdout)

    def test_gate_delta_base_failed_blocks(self):
        self.delta_setup(self.DELTA_Q, q=("failure", "plain"))
        p = self.fx("gate", "77", "--no-status", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn(self.blocked_msg(), p.stdout)

    def test_gate_delta_base_missing_blocks(self):
        self.delta_setup(self.DELTA_Q, q=None)
        p = self.fx("gate", "77", "--no-status", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn(self.blocked_msg(), p.stdout)

    def test_gate_delta_not_ancestor_blocks(self):
        self.delta_setup(self.DELTA_Q)
        self.patch_state(compare={f"{self.Q}...{self.HEAD}": {"status": "diverged"}})
        p = self.fx("gate", "77", "--no-status", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn(self.blocked_msg(), p.stdout)

    def test_gate_delta_base_not_on_the_pr_blocks(self):
        self.delta_setup(self.DELTA_Q)
        self.patch_state(commits=[{"oid": self.HEAD, "messageHeadline": "fix"}])
        p = self.fx("gate", "77", "--no-status", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn(self.blocked_msg(), p.stdout)

    def test_gate_chain_two_links(self):
        qd = "1 passed · delta from aaa1111 · cases#deadbeefdeadbeefdeadbeef"
        self.delta_setup(self.DELTA_Q, q=("success", qd), p=("success", ""))
        self.assertIn("gate #77: PASS", self.fx("gate", "77", "--no-status").stdout)
        self.delta_setup(self.DELTA_Q, q=("success", qd), p=("failure", ""))
        p = self.fx("gate", "77", "--no-status", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("which has no valid QA pass", p.stdout)

    def test_gate_chain_cycle_terminates_blocked(self):
        # Q claims to be a delta from H: a loop must end blocked, not hang
        self.delta_setup(self.DELTA_Q, q=("success", "x · delta from fff0000 · cases#deadbeefdeadbeefdeadbeef"))
        self.patch_state(compare={f"{self.Q}...{self.HEAD}": {"status": "ahead"},
                                  f"{self.HEAD}...{self.Q}": {"status": "ahead"}})
        p = self.fx("gate", "77", "--no-status", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("which has no valid QA pass", p.stdout)

    def test_gate_plain_pass_unchanged(self):
        self.delta_setup("all green · cases#deadbeefdeadbeefdeadbeef", q=None)
        self.assertIn("gate #77: PASS", self.fx("gate", "77", "--no-status").stdout)

    def test_chain_unreadable_blocks(self):
        self.delta_setup(self.DELTA_Q)
        for fail in ({"compare_fail": [502, "Bad Gateway"]}, {"commits_fail": True}):
            self.patch_state(**fail)
            p = self.fx("gate", "77", "--no-status", ok=None)
            self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertNotIn("gate #77: PASS", p.stdout)
            self.assertRegex(p.stdout, r"cannot verify the QA delta chain|QA on fff0000 covers only the delta")
            self.patch_state(compare_fail=None, commits_fail=None)

    def test_chain_unreadable_pieces_block_in_process(self):
        mod = self.mod
        saved = (mod.pr_commits, mod.commit_status_full, mod.compare)

        def boom(*a, **k):
            raise mod.FxError("boom")
        try:
            mod.pr_commits = lambda pr: [self.Q, self.HEAD]
            mod.commit_status_full = lambda sha, ctx: ("success", "plain")
            mod.compare = lambda a, b: {"status": "ahead"}
            self.assertIsNone(mod.qa_chain_problem(77, self.HEAD, self.DELTA_Q))
            mod.commit_status_full = boom
            self.assertIn("cannot verify the QA delta chain", mod.qa_chain_problem(77, self.HEAD, self.DELTA_Q))
            mod.commit_status_full = lambda sha, ctx: ("success", "plain")
            mod.compare = boom
            self.assertIn("cannot verify the QA delta chain", mod.qa_chain_problem(77, self.HEAD, self.DELTA_Q))
            mod.compare = lambda a, b: {"status": "ahead"}
            mod.pr_commits = boom
            self.assertIn("cannot verify the QA delta chain", mod.qa_chain_problem(77, self.HEAD, self.DELTA_Q))
            mod.pr_commits = lambda pr: [self.Q, self.HEAD]
            self.assertIsNone(mod.qa_chain_problem(77, self.HEAD, "no marker"))  # plain pass: untouched
        finally:
            mod.pr_commits, mod.commit_status_full, mod.compare = saved

    def test_carry_keeps_delta_marker(self):
        h = "deadbeefdeadbeefdeadbeef"
        d = self.mod.carried_status_desc("fff0000aaa", "x" * 200 + " · delta from abc1234 · cases#" + h)
        self.assertIn("delta from abc1234", d)
        self.assertIn("cases#" + h, d)
        self.assertLessEqual(len(d), 139)

    def test_carry_keeps_delta_marker_after_cases_hash(self):
        h = "deadbeefdeadbeefdeadbeef"
        d = self.mod.carried_status_desc("fff0000aaa", "ok · cases#" + h + " · delta from abc1234")
        self.assertIn("delta from abc1234", d)
        self.assertIn("cases#" + h, d)

    def test_carry_decoy_short_cases_token(self):
        h = "deadbeefdeadbeefdeadbeef"
        d = self.mod.carried_status_desc("fff0000aaa", "ok cases#ab · delta from abc1234 · cases#" + h)
        self.assertIn("delta from abc1234", d)
        self.assertIn("cases#" + h, d)

    def test_carry_two_delta_markers_refuse(self):
        with self.assertRaises(self.mod.FxError):
            self.mod.carried_status_desc("fff0000aaa", "ok · delta from 1111111 · delta from 2222222 · cases#deadbeefdeadbeefdeadbeef")

    def chain_of(self, n, ok):
        chain = [f"{i:07x}" + "0" * 7 for i in range(1, n + 1)] + [self.HEAD]  # chain[0] is the plain pass
        self.reviewed()
        sts, cmp = [], {}
        for i, sha in enumerate(chain):
            desc = "plain pass" if i == 0 else f"1 passed · delta from {chain[i-1][:7]} · cases#deadbeefdeadbeefdeadbeef"
            sts.append({"context": "factory/qa", "state": "success", "sha": sha, "description": desc})
            if i:
                cmp[f"{chain[i-1]}...{sha}"] = {"status": "ahead"}
        self.patch_state(statuses=sts, compare=cmp, commits=[{"oid": x, "messageHeadline": "c"} for x in chain])
        p = self.fx("gate", "77", "--no-status", ok=None)
        if ok:
            self.assertIn("gate #77: PASS", p.stdout)
        else:
            self.assertEqual(p.returncode, 1, p.stdout)
            self.assertIn("QA on fff0000", p.stdout)

    def test_gate_chain_exactly_20_links_ends_at_plain_pass(self):
        self.chain_of(20, ok=True)  # 20 links walked, the 20th is the plain pass

    def test_gate_chain_21_links_blocks(self):
        self.chain_of(21, ok=False)

    def test_gate_ambiguous_prefix_blocks(self):
        self.delta_setup(self.DELTA_Q)
        self.patch_state(commits=[{"oid": self.Q, "messageHeadline": "a"},
                                  {"oid": "abc1234" + "9" * 7, "messageHeadline": "b"},
                                  {"oid": self.HEAD, "messageHeadline": "fix"}])
        p = self.fx("gate", "77", "--no-status", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn(self.blocked_msg(), p.stdout)

    def test_qa_carry_refuses_a_250_commit_pr(self):
        self.reviewed()
        self.qa_pass_with_report()
        commits = [{"oid": "abc1234def5678", "messageHeadline": "feat"},
                   {"oid": self.QA, "messageHeadline": "fix"},
                   *[{"oid": f"m{i:03d}aaa1111", "messageHeadline": "Merge branch 'm/a' into feat"}
                     for i in range(247)]]
        self.patch_state(head="ggg0000aaa1111",
                         commits=commits + [{"oid": "ggg0000aaa1111", "messageHeadline": "Merge branch 'm/b' into feat"}])
        p = self.fx("qa-carry", "77", ok=None)
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("cannot prove the commit chain", p.stderr, p.stdout + p.stderr)
        self.assertIn("nothing posted", p.stderr)

    def test_qa_carry_refuses_when_the_newest_verdict_is_a_failure(self):
        # a failure on a later commit wins over an older pass: the scan stops at the first verdict
        mid = "ddd0000aaa1111"
        self.reviewed()
        self.qa_pass_with_report()
        self.merged_head()
        s = self.st()
        s["statuses"] = [*s["statuses"], {"context": "factory/qa", "state": "failure", "sha": mid}]
        json.dump(s, open(self.state, "w"))
        self.patch_state(commits=[{"oid": "abc1234def5678", "messageHeadline": "feat"},
                                  {"oid": self.QA, "messageHeadline": "fix"},
                                  {"oid": mid, "messageHeadline": "Merge main into feat", "parents": [self.QA, self.BASE_C]},
                                  {"oid": self.MERGE, "messageHeadline": "Merge main into feat",
                                   "parents": [mid, self.BASE_C]}])
        self.refused_posts_nothing(f"failure on {mid[:7]}", "qa — first QA run on mmm0000")

    def test_qa_carry_refuses_unknown_mergeability(self):
        self.reviewed()
        self.qa_pass_with_report()
        self.merged_head()
        self.patch_state(mergeable="UNKNOWN")
        p = self.fx("qa-carry", "77", ok=None)
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("computing mergeability", p.stderr, p.stdout + p.stderr)
        self.assertIn("nothing posted", p.stderr)
        self.assertEqual(self.qa_status(self.MERGE), [])
        self.assertIn("next #77: wait — GitHub is still computing mergeability", self.fx("next", "77").stdout)

    def test_qa_carry_ignores_a_report_from_an_outsider(self):
        # comments only count when their author can write statuses (OWNER/MEMBER/COLLABORATOR):
        # with no writer report anywhere the probe refuses before reading any commit status
        self.reviewed()
        self.qa_pass(self.QA)
        self.merged_head()
        self.forge_report(f"<!-- fx-qa sha={self.QA} -->\n"
                          '<!-- fx:cases {"TC-web-1-01": "pass"} -->\n## 🧪 QA report — PASS\n', author="NONE")
        p = self.fx("qa-carry", "77", ok=None)
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("no earlier QA pass", p.stderr, p.stdout + p.stderr)
        self.assertEqual(self.qa_status(self.MERGE), [])

    def test_qa_carry_ignores_a_report_with_its_marker_off_line_2(self):
        # the cases marker is read only at the exact line-2 position parse_cases_marker uses
        self.reviewed()
        self.qa_pass(self.QA)  # status only: nothing binds the report, so the forged one must not match
        self.merged_head()
        self.forge_report(f"<!-- fx-qa sha={self.QA} -->\n\n"
                          '<!-- fx:cases {"TC-web-1-01": "pass"} -->\n## 🧪 QA report — PASS\n')
        p = self.fx("qa-carry", "77", ok=None)
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("no test-case marker", p.stderr, p.stdout + p.stderr)
        self.assertEqual(self.qa_status(self.MERGE), [])

    def test_qa_carry_refuses_merge_touching_a_file_only_in_the_compare(self):
        # GitHub drops a file from pulls/N/files when the merge-base moved on; the base...qa_sha
        # compare still proves the PR had changed it, and the union catches the merge's delete
        self.reviewed()
        self.qa_pass_with_report()
        self.merged_head(files=[{"filename": "lib/y.py", "status": "removed"}],
                         compares={"main...%s" % self.BASE_C: {"status": "behind"},
                                   "main...%s" % self.QA: {"files": [{"filename": "api/x.py"},
                                                                      {"filename": "lib/y.py"}]},
                                   "%s...%s" % (self.QA, self.MERGE): {"status": "ahead",
                                                                       "files": [{"filename": "lib/y.py",
                                                                                  "status": "removed"}]}})
        self.refused_posts_nothing("merge touched PR file(s): lib/y.py")

    def test_qa_carry_refuses_non_merge_after_qa_when_tied_to_a_fixed_thread(self):
        # rule 8 passed (the fix commit is tied to a resolved thread): the 'not a merge commit' refusal shows
        self.reviewed()
        self.qa_pass_with_report()
        findings = {"summary": "One issue.", "findings": [
            {"path": "api/x.py", "line": 1, "severity": "minor", "title": "Wording", "body": "x"}]}
        open(os.path.join(self.dir, "f2.json"), "w").write(json.dumps(findings))
        self.fx("review-post", "77", "f2.json")
        self.patch_state(head="ccc0000aaa1111",
                         commits=[{"oid": "abc1234def5678", "messageHeadline": "feat"},
                                  {"oid": self.QA, "messageHeadline": "fix"},
                                  {"oid": "ccc0000aaa1111", "messageHeadline": "fix qa"}])
        self.fx("reply", "77", self.st()["threads"][-1]["id"], "--fixed", "ccc0000")
        self.refused_posts_nothing("not a merge commit", "qa — first QA run on ccc0000")

    def test_qa_carry_base_falls_back_to_the_repo_default_branch(self):
        # baseRefName missing (as gh can emit during repo moves): the repo default is used, not 'main'
        self.reviewed()
        self.qa_pass_with_report()
        self.patch_state(default_branch="trunk", omit_base=True)
        self.merged_head(compares={"trunk...%s" % self.BASE_C: {"status": "behind"},
                                   "trunk...%s" % self.QA: {"files": [{"filename": "api/x.py"}]},
                                   "%s...%s" % (self.QA, self.MERGE): {"status": "ahead",
                                                                       "files": [{"filename": "README.md"}]}})
        self.fx("qa-carry", "77")
        rep = [c for c in self.st().get("issue_comments", []) if "carried from" in c["body"]]
        self.assertEqual(len(rep), 1)
        self.assertIn("from trunk;", rep[0]["body"])
        self.assertIn("gate #77: PASS", self.fx("gate", "77").stdout)

    def test_skill_texts_mention_qa_carry(self):
        qa = open(os.path.join(ROOT, "skills", "qa", "SKILL.md"), encoding="utf-8").read()
        self.assertIn("scripts/fx qa-carry", qa)
        factory = open(os.path.join(ROOT, "skills", "factory", "SKILL.md"), encoding="utf-8").read()
        self.assertIn("qa-carry", factory)


class GuardTest(unittest.TestCase):
    def run_guard(self, cmd):
        p = subprocess.run([sys.executable, GUARD], input=json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}}),
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 0)
        return json.loads(p.stdout)["hookSpecificOutput"]["permissionDecision"] if p.stdout.strip() else None

    def test_decisions(self):
        fx = "python3 /x/scripts/fx"
        self.assertEqual(self.run_guard("gh pr merge 5 --squash"), "deny")
        self.assertEqual(self.run_guard("gh pr merge 5 --admin"), "deny")
        self.assertEqual(self.run_guard("gh api repos/a/b/pulls/5/merge -X PUT"), "deny")
        self.assertEqual(self.run_guard("gh api graphql -f query='mutation{mergePullRequest(...)}'"), "deny")
        self.assertEqual(self.run_guard("git push origin main"), "deny")
        self.assertEqual(self.run_guard("git push origin HEAD:main"), "deny")
        self.assertEqual(self.run_guard("gh api graphql -f query='mutation{resolveReviewThread(...)}'"), "deny")
        self.assertEqual(self.run_guard(f"{fx} reply 5 PRRT_1 --ignore 'later'"), "ask")
        self.assertIsNone(self.run_guard(f"{fx} merge 5"))
        self.assertIsNone(self.run_guard(f"{fx} reply 5 PRRT_1 --fixed abc"))
        self.assertIsNone(self.run_guard("git push -u origin task/12-api"))
        self.assertIsNone(self.run_guard("git push origin maintenance-fix"))
        self.assertIsNone(self.run_guard("npm test"))
        # audit: bypasses that must now be caught
        self.assertEqual(self.run_guard(f"{fx} gate 5 && gh pr merge 5 --admin"), "deny")
        self.assertEqual(self.run_guard(f"{fx} threads 5; gh api graphql -f q='resolveReviewThread'"), "deny")
        self.assertEqual(self.run_guard("gh pr -R acme/app merge 5"), "deny")
        self.assertEqual(self.run_guard('gh api repos/a/b/pulls/$N/merge -X PUT'), "deny")
        self.assertEqual(self.run_guard("git push origin x:refs/heads/main"), "deny")
        self.assertEqual(self.run_guard("git push origin +main"), "deny")
        self.assertEqual(self.run_guard("gh api -X DELETE repos/a/b/pulls/comments/9"), "deny")
        self.assertEqual(self.run_guard(f"{fx} reply 5 PRRT_1 \\\n  --ig 'later'"), "ask")
        self.assertIsNone(self.run_guard("gh pr view 5 --json mergeable,mergedAt"))
        self.assertIsNone(self.run_guard("gh api repos/a/b/pulls/comments/9"))


class CasesTest(FxBase):
    def lint(self, **files):
        for rel, text in files.items():
            self.write(rel, text)
        return self.fx("cases", "lint", ok=None)

    def test_lint_accepts_valid_catalog(self):
        self.write(UC_PATH, UC12)
        self.write(TC_PATH, TC_IOS)
        p = self.fx("cases", "lint")
        self.assertIn("cases lint: 1 use case(s), 1 test case(s), 0 problem(s)", p.stdout)

    def test_lint_reports_path_and_field(self):
        bad = UC12.replace("area: monetization\n", "").replace("status: active", "status: live")
        self.write(UC_PATH, bad)
        p = self.fx("cases", "lint", ok=None)
        self.assertEqual(p.returncode, 1)
        self.assertIn(f"{UC_PATH}: missing 'area'", p.stdout)
        self.assertIn("status 'live'", p.stdout)

    def test_lint_duplicate_ids_and_bad_refs(self):
        self.write(UC_PATH, UC12)
        self.write("use-cases/UC-012-copy.md", UC12)
        self.write(TC_PATH, TC_IOS.replace("UC-012.AC2", "UC-12-AC2"))
        out = self.fx("cases", "lint", ok=None).stdout
        self.assertIn("duplicate id UC-012", out)
        self.assertIn("verifies entry 'UC-12-AC2'", out)

    def test_lint_needs_an_expected_result_and_valid_known_failing(self):
        self.write(UC_PATH, UC12)
        self.write(TC_PATH, TC_IOS.replace(" → plans shown", "").replace(" → premium badge in 5 s, no ads on Home", "")
                   .replace("known-failing: null", 'known-failing: "#abc"'))
        out = self.fx("cases", "lint", ok=None).stdout
        self.assertIn("needs a numbered step with an expected result (→)", out)
        self.assertIn("known-failing '#abc' must be null or #<issue number>", out)

    def test_known_failing_issue_number_is_valid(self):
        self.write(UC_PATH, UC12)
        self.write(TC_PATH, TC_IOS.replace("known-failing: null", 'known-failing: "#123"'))
        self.assertEqual(self.fx("cases", "lint", ok=None).returncode, 0)

    def test_known_failing_written_bare_is_the_issue_not_a_comment(self):
        self.write(UC_PATH, UC12)
        for kf in ("#123", "#123   # the login bug"):
            self.write(TC_PATH, TC_IOS.replace("known-failing: null", f"known-failing: {kf}"))
            self.assertEqual(self.fx("cases", "lint", ok=None).returncode, 0, kf)
        self.write(TC_PATH, TC_IOS.replace("known-failing: null", "known-failing: #abc"))
        self.assertIn("known-failing '#abc' must be null or #<issue number>", self.fx("cases", "lint", ok=None).stdout)

    def test_lint_survives_bom_crlf_and_unclosed_front_matter(self):
        self.write(UC_PATH, "\ufeff" + UC12.replace("\n", "\r\n"))
        self.write(TC_PATH, TC_IOS.replace("\n", "\r\n"))
        self.assertEqual(self.fx("cases", "lint", ok=None).returncode, 0)
        self.write("use-cases/UC-013-x.md", "---\nid: UC-013\n")
        self.assertIn("no front matter", self.fx("cases", "lint", ok=None).stdout)

    def test_lint_caps_output_at_20_lines(self):
        for i in range(100, 125):
            self.write(f"use-cases/UC-{i}-x.md", UC12.replace("UC-012", f"UC-{i}").replace("title: Subscribe to premium\n", ""))
        out = self.fx("cases", "lint", ok=None).stdout.splitlines()
        self.assertEqual(len(out), 1 + 20 + 1)
        self.assertIn("… and 5 more", out[-1])


    def test_lint_list_valued_id_is_a_problem_not_a_crash(self):
        self.write(UC_PATH, UC12.replace("id: UC-012", "id: [UC-012]"))
        self.write(TC_PATH, TC_IOS.replace("id: TC-ios-012-01", "id: [TC-ios-012-01]"))
        p = self.fx("cases", "lint", ok=None)
        self.assertEqual(p.returncode, 1)
        self.assertNotIn("Traceback", p.stderr)
        self.assertIn(f"{UC_PATH}: id ", p.stdout)
        self.assertIn(f"{TC_PATH}: id ", p.stdout)

    def cfg(self):
        return json.load(open(os.path.join(self.dir, ".factory", "config.json")))

    def test_setup_records_layout_and_keeps_qa_settings(self):
        self.write(".factory/config.json", json.dumps({"qa": {"required": False}}))
        out = self.fx("setup", "--platform", "ios", "--product-repo", "acme/product").stdout
        self.assertIn("cases: platform=ios product=acme/product", out)
        c = self.cfg()
        self.assertEqual((c["platform"], c["product_repo"], c["qa"]), ("ios", "acme/product", {"required": False}))

    def test_setup_product_repo_lists_platform_repos(self):
        self.fx("setup", "--platform-repos", "acme/ios", "acme/android")
        self.assertEqual(self.cfg()["platform_repos"], ["acme/ios", "acme/android"])

    def test_setup_rejects_bad_platform_and_repo(self):
        p = self.fx("setup", "--platform", "windows", ok=None)
        self.assertEqual(p.returncode, 3)
        self.assertIn("platform must be one of", p.stderr)
        p = self.fx("setup", "--product-repo", "not-a-repo", ok=None)
        self.assertEqual(p.returncode, 3)

    def test_setup_always_leaves_the_marker(self):
        # the hooks act only in repos that have one of fx's files in .factory/
        self.assertIn("marker: .factory/config.json written — commit it", self.fx("setup").stdout)
        self.assertEqual(self.cfg(), {})
        self.assertNotIn("marker:", self.fx("setup").stdout)

    def test_setup_with_a_platform_also_says_to_commit(self):
        self.assertIn("commit it", self.fx("setup", "--platform", "ios").stdout)
        self.assertEqual(self.cfg(), {"platform": "ios"})
        self.assertNotIn("commit it", self.fx("setup", "--platform", "ios").stdout)

    def test_setup_leaves_an_existing_config_alone(self):
        text = '{"qa": {"required": false}}'
        self.write(".factory/config.json", text)
        self.assertNotIn("marker:", self.fx("setup").stdout)
        with open(os.path.join(self.dir, ".factory", "config.json"), encoding="utf-8") as f:
            self.assertEqual(f.read(), text)

    def test_setup_leaves_the_marker_when_protection_is_refused(self):
        self.patch_state(free_private=True)
        p = self.fx("setup", ok=None)
        self.assertEqual(p.returncode, 2)
        self.assertIn("marker:", p.stdout)
        self.assertEqual(self.cfg(), {})

    def test_lint_reads_a_remote_repo(self):
        self.patch_state(repos={"acme/product": {"files": {UC_PATH: UC12, "README.md": "x"}}})
        out = self.fx("cases", "lint", "--repo", "acme/product").stdout
        self.assertIn("1 use case(s), 0 test case(s), 0 problem(s)", out)

    def test_remote_failures_name_the_repo(self):
        p = self.fx("cases", "lint", "--repo", "acme/missing", ok=None)
        self.assertEqual(p.returncode, 3)
        self.assertIn("cannot read acme/missing", p.stderr)
        self.assertIn("404", p.stderr)
        self.patch_state(repos={"acme/private": {"files": {}, "denied": True}})
        p = self.fx("cases", "lint", "--repo", "acme/private", ok=None)
        self.assertIn("403", p.stderr)
        self.patch_state(repos={"acme/huge": {"files": {}, "truncated": True}})
        p = self.fx("cases", "lint", "--repo", "acme/huge", ok=None)
        self.assertIn("too large", p.stderr)

    PLAN_V = PLAN.replace('"depends_on": [], "files": ["db/schema.sql"]',
                          '"depends_on": [], "verifies": ["UC-012.AC1"], "files": ["db/schema.sql"]')

    def tasks_with(self, plan_text):
        self.write(self.plan, plan_text)
        self.fx("spec", "spec.md")
        return self.fx("tasks", self.plan, "--spec", "1", ok=None)

    def test_manifest_rejects_bad_verifies(self):
        p = self.tasks_with(self.PLAN_V.replace("UC-012.AC1", "UC12"))
        self.assertEqual(p.returncode, 3)
        self.assertIn("must look like UC-12.AC1", p.stderr)

    def test_tasks_carry_verifies_when_requirement_is_merged(self):
        self.patch_state(repos={"acme/app": {"files": {UC_PATH: UC12}}})
        p = self.tasks_with(self.PLAN_V)
        self.assertEqual(p.returncode, 0, p.stderr)
        n = self.side()["tasks"]["T1"]
        self.assertEqual(n["verifies"], ["UC-012.AC1"])
        self.assertIn("| **Verifies** | UC-012.AC1 |", self.st()["issues"][str(n["number"])]["body"])

    def test_tasks_refuse_unmerged_requirement_and_create_nothing(self):
        self.patch_state(repos={"acme/app": {"files": {UC_PATH: UC12.replace("status: active", "status: draft")}}})
        p = self.tasks_with(self.PLAN_V)
        self.assertEqual(p.returncode, 3)
        self.assertIn("UC-012.AC1: UC-012 is draft, not active", p.stderr)
        self.assertEqual([i for i in self.st()["issues"].values() if "task" in i["labels"]], [])
        self.patch_state(repos={"acme/app": {"files": {}}})
        self.assertIn("requirement not merged yet", self.fx("tasks", self.plan, "--spec", "1", ok=None).stderr)


class CasesCheckTest(FxBase):
    def on(self, platform="ios", product="acme/product"):
        self.fx("setup", "--platform", platform, "--product-repo", product)

    def pr_changes(self, *names, **extra):
        self.patch_state(files=[dict({"filename": n, "patch": "@@ -0,0 +1 @@\n+x"}, **extra) for n in names])

    def check(self, pr="77"):
        return self.fx("cases", "check", pr, ok=None)

    def good_repos(self, tc=TC_IOS, uc=UC12):
        self.patch_state(repos={"acme/app": {"files": {TC_PATH: tc}}, "acme/product": {"files": {UC_PATH: uc}}})
        self.pr_changes(TC_PATH)

    HEAD = "fff0000aaa1111"

    def qa(self, *checks, sha=HEAD):
        self.write("qa.json", json.dumps({"summary": "s", "env": "sim", "sha": sha, "checks": list(checks)}))
        return self.fx("qa-post", "77", "qa.json", ok=None)

    def qa_ok(self):
        """A passing QA run on the head for the standard case, so a test can focus on another rule."""
        self.qa(self.chk("pass"))

    def chk(self, status, case="TC-ios-012-01", name="Subscribe monthly"):
        return {"name": name, "kind": "e2e", "status": status, "case": case, "path": TC_PATH, "line": 1}

    def test_qa_post_stores_results_per_case(self):
        self.on(); self.good_repos(); self.pr_changes(TC_PATH)
        self.qa(self.chk("pass"), self.chk("fail", name="second run"))
        body = [c for c in self.st()["issue_comments"] if c["issue"] == "77"][0]["body"]
        self.assertIn('<!-- fx:cases {"TC-ios-012-01": "fail"} -->', body, "worst status wins")

    def test_gate_needs_a_qa_result_for_each_active_case(self):
        self.on(); self.good_repos(); self.pr_changes(TC_PATH, "qa/test-cases/UC-012/TC-ios-012-02.md")
        self.assertIn("no QA test-case report for this commit", self.check().stdout, "#12: always a reason")
        self.qa(self.chk("pass", case="TC-ios-012-99"))
        self.assertIn("TC-ios-012-01: no QA result on this commit", self.check().stdout)
        self.qa(self.chk("fail"))
        self.assertIn("TC-ios-012-01: QA failed", self.check().stdout)
        self.qa(self.chk("pass"))
        self.assertEqual(self.check().returncode, 0)
        # qa-post now refuses manual for an automated case, so post it while the case is `automation: none`
        # and automate the case afterwards: the gate still rejects the stale manual result
        self.good_repos(tc=TC_IOS.replace("automation: .maestro/subscribe.yaml", "automation: none"))
        self.qa(self.chk("manual"))
        self.good_repos()
        self.assertIn("reported manual but the case is automated", self.check().stdout)
        self.qa(self.chk("skip"))
        self.assertIn("QA skipped it", self.check().stdout)

    def test_qa_post_refuses_manual_for_an_automated_case(self):
        self.on(); self.good_repos()
        p = self.qa(self.chk("manual"))
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("TC-ios-012-01", p.stderr)
        self.assertIn("automation", p.stderr)
        self.assertEqual(self.st()["statuses"], [])
        self.assertEqual([c for c in self.st().get("issue_comments", []) if c["issue"] == "77"], [])

    def test_qa_post_accepts_manual_for_automation_none_and_non_case_manual(self):
        self.on(); self.good_repos(tc=TC_IOS.replace("automation: .maestro/subscribe.yaml", "automation: none"))
        self.assertEqual(self.qa(self.chk("manual")).returncode, 0)
        self.patch_state(statuses=[])
        self.good_repos()
        self.assertEqual(self.qa(self.chk("manual", case=None), self.chk("pass")).returncode, 0)

    def test_qa_post_manual_with_unreadable_catalog_is_refused(self):
        self.on(); self.good_repos()
        self.patch_state(repos={"acme/app": {"files": {}, "denied": True}})
        p = self.qa(self.chk("manual"))
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.st()["statuses"], [])
        # no manual case check: catalog is never needed
        self.assertEqual(self.qa(self.chk("pass", case=None)).returncode, 0)

    def test_draft_cases_do_not_count(self):
        self.on(); self.good_repos(tc=TC_IOS.replace("status: active", "status: draft"))
        self.qa(self.chk("pass", case="TC-ios-012-99"))
        self.assertEqual(self.check().returncode, 0)

    def test_deprecated_case_of_a_deprecated_use_case_passes(self):
        self.on(); self.good_repos(tc=TC_IOS.replace("status: active", "status: deprecated"),
                                   uc=UC12.replace("status: active", "status: deprecated"))
        self.qa(self.chk("pass", case="TC-ios-012-99"))
        p = self.check()
        self.assertEqual(p.returncode, 0, p.stdout)

    def test_draft_case_of_a_draft_use_case_passes(self):
        self.on(); self.good_repos(tc=TC_IOS.replace("status: active", "status: draft"),
                                   uc=UC12.replace("status: active", "status: draft"))
        self.qa(self.chk("pass", case="TC-ios-012-99"))
        p = self.check()
        self.assertEqual(p.returncode, 0, p.stdout)

    def test_active_case_of_a_draft_use_case_still_blocks(self):
        self.on(); self.good_repos(uc=UC12.replace("status: active", "status: draft"))
        self.assertIn("UC-012 is draft", self.check().stdout)

    def test_qa_post_without_a_head_sha_is_a_clean_error(self):
        self.on(); self.good_repos(); self.patch_state(head="")
        p = self.qa(self.chk("pass"))
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("cannot determine PR #77 head", p.stderr)
        self.assertNotIn("Traceback", p.stderr)

    def test_known_failing_may_fail_except_in_the_pr_that_closes_its_bug(self):
        self.on(); self.good_repos(tc=TC_IOS.replace("known-failing: null", 'known-failing: "#123"'))
        self.qa(self.chk("fail"))
        self.assertEqual(self.check().returncode, 0)
        self.patch_state(closing=[123])
        self.assertIn("TC-ios-012-01: QA failed", self.check().stdout)

    KF = TC_IOS.replace("known-failing: null", 'known-failing: "#123"')

    def qa_state(self):
        return [x for x in self.st()["statuses"] if x["context"] == "factory/qa"][-1]["state"]

    def test_qa_post_known_failing_failure_does_not_block_unrelated_prs(self):
        self.on(); self.good_repos(tc=self.KF)
        p = self.qa(self.chk("fail"))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.qa_state(), "success")
        self.assertEqual(self.st()["reviews"], [], "no QA thread for an exempt failure")
        body = [c for c in self.st()["issue_comments"] if c["issue"] == "77"][0]["body"]
        self.assertIn("known-failing #123", body, "still reported in the table")
        self.assertIn('"TC-ios-012-01": "fail"', body, "marker keeps the real result")
        self.assertEqual(self.check().returncode, 0)

    def test_qa_post_known_failing_blocks_in_the_pr_that_closes_the_bug(self):
        self.on(); self.good_repos(tc=self.KF); self.patch_state(closing=[123])
        p = self.qa(self.chk("fail"))
        self.assertEqual(p.returncode, 1)
        self.assertEqual(self.qa_state(), "failure")
        self.assertEqual(len(self.st()["reviews"]), 1, "QA thread opened")

    def test_qa_post_known_failing_exemption_is_strict(self):
        for tc in (self.KF.replace("status: active", "status: draft"),
                   TC_IOS.replace("known-failing: null", 'known-failing: "#abc"'),
                   TC_IOS):
            self.on(); self.good_repos(tc=tc); self.patch_state(statuses=[], reviews=[])
            self.assertEqual(self.qa(self.chk("fail")).returncode, 1, tc)
            self.assertEqual(self.qa_state(), "failure")
        # a failing check with no case, or for another case, is never exempt
        self.good_repos(tc=self.KF); self.patch_state(statuses=[], reviews=[])
        self.assertEqual(self.qa(self.chk("fail", case=None)).returncode, 1)
        self.assertEqual(self.qa(self.chk("fail", case="TC-ios-012-02")).returncode, 1)

    def test_qa_post_known_failing_unreadable_catalog_or_links_is_not_exempt(self):
        self.on(); self.good_repos(tc=self.KF); self.patch_state(closing_fail=True)
        self.assertEqual(self.qa(self.chk("fail")).returncode, 1)
        self.good_repos(tc=self.KF); self.patch_state(closing_fail=False, statuses=[], reviews=[],
                                                      repos={"acme/app": {"files": {}, "denied": True}})
        self.assertEqual(self.qa(self.chk("fail")).returncode, 1)
        self.assertEqual(self.qa_state(), "failure")

    def test_closing_the_bug_after_qa_post_blocks_until_qa_post_is_rerun(self):
        # the failing case is outside the PR's own criteria: only the stored marker knows it failed
        self.on(); self.good_repos(tc=self.KF)
        other = "qa/test-cases/UC-012/TC-ios-012-02.md"
        kf2 = self.KF.replace("TC-ios-012-01", "TC-ios-012-02").replace("verifies: [UC-012.AC1, UC-012.AC2]", "verifies: [UC-012.AC9]")
        self.patch_state(repos={"acme/app": {"files": {TC_PATH: TC_IOS, other: kf2}},
                               "acme/product": {"files": {UC_PATH: UC12}}})
        self.pr_changes(TC_PATH)
        self.assertEqual(self.qa(self.chk("pass"), self.chk("fail", case="TC-ios-012-02")).returncode, 0)
        self.assertEqual(self.check().returncode, 0)
        self.patch_state(closing=[123])
        out = self.check().stdout
        self.assertIn("TC-ios-012-02: known-failing #123 is closed by this PR but QA exempted it — re-run qa-post", out)
        self.patch_state(closing_fail=True)
        self.assertIn("cannot be checked", self.check().stdout)
        self.patch_state(closing_fail=False)
        self.assertEqual(self.qa(self.chk("pass"), self.chk("fail", case="TC-ios-012-02")).returncode, 1)
        self.assertEqual(self.qa_state(), "failure")
        self.assertEqual(len(self.st()["reviews"]), 1)

    def test_newest_qa_report_on_the_head_decides(self):
        self.on(); self.good_repos()
        self.qa(self.chk("fail"))
        self.qa(self.chk("pass"))
        self.assertEqual(self.check().returncode, 0, "older failing report is superseded")
        self.qa(self.chk("fail"))
        self.assertIn("QA failed", self.check().stdout)

    def test_qa_comment_lookup_pages_past_one_page(self):
        self.on(); self.good_repos()
        self.qa(self.chk("fail"))
        extra = [{"id": 900 + i, "issue": "77", "body": "chatter"} for i in range(100)]
        self.patch_state(issue_comments=self.st()["issue_comments"] + extra)
        self.assertIn("QA failed", self.check().stdout, "QA report on page 1 of 2 must still be found")

    def test_qa_comment_listing_failure_blocks(self):
        self.on(); self.good_repos()
        self.qa(self.chk("pass"))
        self.patch_state(comments_fail=True)
        p = self.check()
        self.assertEqual(p.returncode, 1)
        self.assertIn("cannot be checked", p.stdout)

    def test_unreadable_case_marker_blocks(self):
        self.on(); self.good_repos()
        self.qa(self.chk("pass"))
        cs = self.st()["issue_comments"]
        cs[0]["body"] = cs[0]["body"].replace('{"TC-ios-012-01": "pass"}', '{"TC-ios-012-01": ')
        cs[0]["body"] += "<!-- fx:cases {not json} -->\n"
        self.patch_state(issue_comments=cs)
        self.assertIn("cannot be checked", self.check().stdout)

    def test_task_report_lists_test_case_results(self):
        self.fx("tasks", self.plan)
        t1 = self.side()["tasks"]["T1"]["number"]
        self.patch_state(closing=[t1])
        self.qa(self.chk("pass"))
        reports = [c for c in self.st()["issue_comments"] if c["issue"] == str(t1) and "fx:report" in c["body"]]
        self.assertIn("TC-ios-012-01 ✅", reports[0]["body"])

    def test_check_with_a_non_numeric_pr_is_a_usage_error(self):
        p = self.fx("cases", "check", "abc", ok=None)
        self.assertEqual(p.returncode, 3)
        self.assertIn("usage: fx cases check <pr>", p.stderr)
        self.assertNotIn("Traceback", p.stderr)

    def test_check_is_a_noop_until_cases_are_set_up(self):
        self.pr_changes("src/app.py")
        self.assertIn("PASS", self.check().stdout)

    def test_check_passes_when_requirement_is_merged(self):
        self.on(); self.good_repos(); self.qa_ok()
        p = self.check()
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn("cases #77: PASS", p.stdout)

    def test_check_blocks_unmerged_draft_and_missing_criteria(self):
        self.on()
        self.good_repos(uc=UC12.replace("status: active", "status: draft"))
        self.assertIn("UC-012 is draft", self.check().stdout)
        self.good_repos(uc=UC12.replace("- AC2 ads disappear for premium users\n", ""))
        self.assertIn("UC-012 has no AC2", self.check().stdout)
        self.patch_state(repos={"acme/app": {"files": {TC_PATH: TC_IOS}}, "acme/product": {"files": {}}})
        p = self.check()
        self.assertEqual(p.returncode, 1)
        self.assertIn("requirement not merged yet", p.stdout)

    def test_check_blocks_malformed_case_files(self):
        self.on(); self.good_repos(tc=TC_IOS.replace("priority: P1\n", ""))
        self.assertIn("malformed case file(s)", self.check().stdout)

    TC_PATCH_STEPS = "@@ -3,2 +3,2 @@\n 1. Open Premium → plans shown\n-2. Tap Monthly → badge in 5 s\n+2. Tap Monthly → badge in 9 s"
    TC_PATCH_FRONT = "@@ -6,1 +6,1 @@\n-automation: none\n+automation: .maestro/s.yaml"

    def commits(self, msg, patch, oid="abc1234def5678"):
        f = {"filename": TC_PATH}
        if patch is not None:
            f["patch"] = patch
        self.patch_state(commits=[{"oid": oid, "messageHeadline": msg}],
                         commit_files={oid: [f]})

    def test_non_case_writer_changing_steps_opens_one_thread(self):
        self.on(); self.good_repos(); self.qa_ok()
        self.commits("tweak steps", self.TC_PATCH_STEPS)
        out = self.check().stdout
        self.assertIn("1 test case change(s) by non-case-writer commits — review thread opened", out)
        self.assertIn(f"Case protection: {TC_PATH} @ abc1234", json.dumps(self.st()["comments"]))
        before = len(self.st()["comments"])
        self.patch_state(threads=[{"id": "T1", "isResolved": True, "isOutdated": False, "path": TC_PATH, "line": None,
                                   "comments": {"nodes": [{"body": f"**[major] Case protection: {TC_PATH} @ abc1234**",
                                                           "author": {"login": "x"}}]}}])
        self.assertEqual(self.check().returncode, 0, "a waived thread no longer blocks and is not re-opened")
        self.assertEqual(len(self.st()["comments"]), before)

    def test_case_writer_trailer_and_front_matter_edits_are_allowed(self):
        self.on(); self.good_repos(); self.qa_ok()
        self.commits("tc: steps\n\nFactory-Role: case-writer", self.TC_PATCH_STEPS)
        self.assertEqual(self.check().returncode, 0)
        self.commits("automate it", self.TC_PATCH_FRONT)
        self.assertEqual(self.check().returncode, 0)

    def test_case_writer_commit_that_also_changes_code_is_flagged(self):
        self.on(); self.good_repos(); self.qa_ok()
        msg = "tc: steps\n\nFactory-Role: case-writer"
        self.patch_state(commits=[{"oid": "abc1234def5678", "messageHeadline": msg}],
                         commit_files={"abc1234def5678": [{"filename": TC_PATH, "patch": self.TC_PATCH_STEPS},
                                                          {"filename": "src/app.py", "patch": "@@\n+x"}]})
        out = self.check().stdout
        self.assertIn("review thread opened", out)
        posted = json.dumps(self.st()["comments"])
        self.assertIn("Case protection: src/app.py @ abc1234", posted)
        self.assertIn("case-writer commit", posted)
        self.assertEqual(posted.count("Case protection:"), 1, "the catalog file itself is fine")
        self.patch_state(commit_files={"abc1234def5678": [{"filename": TC_PATH, "patch": self.TC_PATCH_STEPS},
                                                         {"filename": "docs/x.md"}]}, comments=[])
        self.assertEqual(self.check().returncode, 0, "catalog and docs files only: allowed")

    def test_trivial_trailer_edit_does_not_hide_a_later_merge_commit_steps_edit(self):
        self.on(); self.good_repos(); self.qa_ok()
        writer = {"oid": "bbb1234def5678", "messageHeadline": "prio\n\nFactory-Role: case-writer"}
        merge = {"oid": "abc1234def5678", "messageHeadline": "Merge main", "parents": 2}
        prio = "@@ -5,1 +5,1 @@\n-priority: P1\n+priority: P2"
        self.patch_state(commits=[writer, merge], commit_files={"bbb1234def5678": [{"filename": TC_PATH, "patch": prio}]})
        self.assertIn("review thread opened", self.check().stdout)
        self.patch_state(comments=[], commit_files={"bbb1234def5678": [{"filename": TC_PATH, "patch": self.TC_PATCH_STEPS}]})
        self.assertEqual(self.check().returncode, 0, "a trailer commit that really changed the steps covers the file")

    def test_non_writer_cannot_switch_the_qa_rule_off_via_front_matter(self):
        self.on(); self.good_repos(); self.qa_ok()
        for i, patch in enumerate(['@@ -8,1 +8,1 @@\n-known-failing: null\n+known-failing: "#999"',
                                   "@@ -7,1 +7,1 @@\n-status: active\n+status: deprecated",
                                   '@@ -6,1 +6,1 @@\n-automation: .maestro/s.yaml\n+automation: "None"  # manual now']):
            # a distinct sha per patch: on real GitHub each non-writer edit is a new commit, and its
            # unprotected change must open its own thread even when an older thread is still open
            self.commits("tweak", patch, oid=f"aa{i+1}1234def5678")
            self.assertIn("review thread opened", self.check().stdout)
            self.patch_state(comments=[])
            self.commits("tweak\n\nFactory-Role: case-writer", patch)
            self.assertEqual(self.check().returncode, 0)

    def test_qa_success_without_report_comment_blocks(self):
        self.on(); self.good_repos()
        self.assertIn("no QA test-case report for this commit", self.check().stdout)
        self.qa(self.chk("pass"))  # sets the success status
        self.patch_state(issue_comments=[])  # ... but the report comment POST "failed"
        self.assertIn("report for this commit was not found", self.check().stdout)

    def test_marker_survives_a_huge_body_and_is_bounded(self):
        self.on(); self.good_repos()
        many = [dict(self.chk("manual", name="m" * 100 + str(i)), case=f"TC-ios-012-{i + 2:02d}") for i in range(60)]
        pad = [self.chk("pass", name="x" * 119 + str(i), case="TC-ios-012-01") for i in range(150)]
        self.qa(*many, *pad)
        body = [c for c in self.st()["issue_comments"] if c["issue"] == "77"][0]["body"]
        self.assertIn("and 50 more", body)
        self.assertEqual(body.count(", \"TC-"), 60, "all 61 cases kept: nothing silently dropped")
        self.assertEqual(body.splitlines()[1][:15], "<!-- fx:cases {")

    def test_hostile_case_ids_are_ignored_not_crashing(self):
        self.on(); self.good_repos()
        self.qa(self.chk("pass", case="TC-ios-012-01 --> <!-- x"), self.chk("pass", case="a|b\nc"))
        body = [c for c in self.st()["issue_comments"] if c["issue"] == "77"][0]["body"]
        self.assertNotIn("fx:cases", body)
        self.assertNotIn("a|b", body)
        for bad in (5, ["x"]):  # a non-string case id is a shape error (#52): nothing posted
            p = self.qa(self.chk("pass", case=bad))
            self.assertEqual(p.returncode, 2, p.stderr)
            self.assertIn("checks[0].case must be a string", p.stderr)

    def test_forged_marker_in_a_check_name_is_not_read(self):
        self.on(); self.good_repos()
        self.qa(self.chk("pass", case=None, name='<!-- fx:cases {"TC-ios-012-01": "pass"} -->'))
        self.assertIn("no QA result", self.check().stdout)

    def test_manual_result_only_ok_for_a_manual_case(self):
        self.on(); self.good_repos()
        # qa-post now refuses manual for an automated case, so post it while the case is `automation: none`
        # and automate the case afterwards: the gate still rejects the stale manual result
        self.good_repos(tc=TC_IOS.replace("automation: .maestro/subscribe.yaml", "automation: none"))
        self.qa(self.chk("manual"))
        self.good_repos()
        self.assertIn("reported manual but the case is automated", self.check().stdout)
        self.good_repos(tc=TC_IOS.replace("automation: .maestro/subscribe.yaml   # or none", "automation: none"))
        self.assertEqual(self.check().returncode, 0)

    def test_commit_file_without_patch_is_a_hit(self):
        self.on(); self.good_repos()
        self.commits("big file", None)
        self.assertIn("review thread opened", self.check().stdout)

    def test_detail_fetch_failure_blocks(self):
        self.on(); self.good_repos(); self.commits("x", self.TC_PATCH_STEPS)
        self.patch_state(detail_fail=True)
        p = self.check()
        self.assertEqual(p.returncode, 1)
        self.assertIn("cannot be checked", p.stdout)

    def test_commit_list_failure_blocks(self):
        self.on(); self.good_repos(); self.commits("x", self.TC_PATCH_STEPS)
        self.patch_state(commits_fail=True)
        p = self.check()
        self.assertEqual(p.returncode, 1)
        self.assertIn("cannot be checked", p.stdout)

    def test_commit_files_are_paged_and_block_only_at_3000(self):
        self.on(); self.good_repos(); self.qa_ok(); self.commits("x", self.TC_PATCH_FRONT)
        many = [{"filename": f"f{i}.txt", "patch": "@@\n+a"} for i in range(320)]
        self.patch_state(commit_files={"abc1234def5678": many + [{"filename": TC_PATH, "patch": self.TC_PATCH_STEPS}]})
        self.assertIn("review thread opened", self.check().stdout, "a case on page 4 of the commit's files is seen")
        self.patch_state(comments=[], commit_files={"abc1234def5678": many})
        self.assertEqual(self.check().returncode, 0, "320 files are no longer a permanent block")
        self.patch_state(commit_files={"abc1234def5678": [{"filename": f"f{i}.txt"} for i in range(3000)]})
        p = self.check()
        self.assertEqual(p.returncode, 1)
        self.assertIn("3000+ files", p.stdout)

    def test_revert_nets_to_nothing_and_merge_commits_are_skipped(self):
        self.on(); self.good_repos(); self.qa_ok()
        self.commits("revert", self.TC_PATCH_STEPS)
        self.patch_state(files=[])  # the PR's net diff no longer touches the case
        self.assertEqual(self.check().returncode, 0)
        self.assertEqual(self.st()["comments"], [])
        self.good_repos()
        self.patch_state(files=[], commits=[{"oid": "abc1234def5678", "messageHeadline": "Merge main", "parents": 2}])
        self.assertEqual(self.check().returncode, 0, "main merged in: its changes are not in the PR's net diff")

    MERGE = {"oid": "abc1234def5678", "messageHeadline": "Merge main", "parents": 2}

    def test_steps_edited_inside_a_merge_commit_are_flagged_from_the_net_diff(self):
        self.on(); self.good_repos(); self.qa_ok()
        self.patch_state(commits=[self.MERGE])
        out = self.check().stdout
        self.assertIn("1 test case change(s) by non-case-writer commits — review thread opened", out)
        self.assertIn(f"Case protection: {TC_PATH} @ {self.HEAD[:7]}", json.dumps(self.st()["comments"]))
        before = len(self.st()["comments"])
        self.patch_state(threads=[{"id": "T1", "isResolved": True, "isOutdated": False, "path": TC_PATH, "line": None,
                                   "comments": {"nodes": [{"body": f"**[major] Case protection: {TC_PATH} @ {self.HEAD[:7]}**",
                                                           "author": {"login": "x"}}]}}])
        self.assertEqual(self.check().returncode, 0, "a waived thread is not re-opened")
        self.assertEqual(len(self.st()["comments"]), before)

    def test_merge_commit_net_hit_is_cleared_by_a_case_writer_commit(self):
        self.on(); self.good_repos(); self.qa_ok()
        writer = {"oid": "bbb1234def5678", "messageHeadline": "tc: steps\n\nFactory-Role: case-writer"}
        self.patch_state(commits=[self.MERGE, writer],
                         commit_files={"bbb1234def5678": [{"filename": TC_PATH, "patch": self.TC_PATCH_STEPS}]})
        self.assertEqual(self.check().returncode, 0, self.check().stdout)

    def test_fixed_refused_on_protection_thread_but_ignore_resolves(self):
        th = {"id": "PRRT_9", "isResolved": False, "isOutdated": False, "path": TC_PATH, "line": None,
              "comments": {"nodes": [{"body": f"**[major] Case protection: {TC_PATH} @ abc1234**", "author": {"login": "x"}}]}}
        self.patch_state(threads=[th])
        p = self.fx("reply", "77", "PRRT_9", "--fixed", "abc1234", ok=None)
        self.assertEqual(p.returncode, 3)
        self.assertIn("owner waiver", p.stdout + p.stderr)
        self.fx("reply", "77", "PRRT_9", "--ignore", "owner accepts")
        self.assertIn("Waived by the owner", self.st()["replies"][-1][1])

    def test_check_blocks_when_product_repo_unreadable(self):
        self.on(); self.good_repos()
        self.patch_state(repos={"acme/app": {"files": {TC_PATH: TC_IOS}}, "acme/product": {"files": {}, "denied": True}})
        out = self.check().stdout
        self.assertIn("product repo unreadable: cannot read acme/product", out)
        self.assertIn("403", out)

    def test_single_repo_requirement_in_same_pr_passes_without_it_fails(self):
        self.fx("setup", "--platform", "ios")              # product repo = this repo
        head = "fff0000aaa1111"
        self.patch_state(repos={"acme/app": {"files": {}, "refs": {head: {UC_PATH: UC12, TC_PATH: TC_IOS}}}})
        self.pr_changes(UC_PATH, TC_PATH)
        self.qa_ok()
        self.assertEqual(self.check().returncode, 0)
        self.patch_state(repos={"acme/app": {"files": {}, "refs": {head: {TC_PATH: TC_IOS}}}})
        self.assertIn("requirement not merged yet", self.check().stdout)

    def test_gate_reports_case_reasons(self):
        self.on(); self.good_repos(uc=UC12.replace("status: active", "status: draft"))
        out = self.fx("gate", "77", "--no-status", ok=None).stdout
        self.assertIn("cases: UC-012.AC1: UC-012 is draft", out)

    PLAN_V = PLAN.replace('"depends_on": [], "files": ["db/schema.sql"]',
                          '"depends_on": [], "verifies": ["UC-012.AC1"], "files": ["db/schema.sql"]')

    def linked_task(self, uc):
        """A task verifying UC-012.AC1 (created while merged), a PR closing it, product repo then holds `uc`."""
        self.patch_state(repos={"acme/app": {"files": {UC_PATH: UC12}}})
        self.write(self.plan, self.PLAN_V)
        self.fx("spec", "spec.md")
        self.fx("tasks", self.plan, "--spec", "1")
        n = self.side()["tasks"]["T1"]["number"]
        self.on()
        self.patch_state(repos={"acme/app": {"files": {}}, "acme/product": {"files": {UC_PATH: uc}}}, closing=[n])
        self.pr_changes("src/app.py")
        self.patch_state(pr_body="<!-- fx:nbc criteria test only -->")

    def test_linked_task_criteria_block_on_draft_requirement(self):
        self.linked_task(UC12.replace("status: active", "status: draft"))
        p = self.check()
        self.assertEqual(p.returncode, 1)
        self.assertIn("UC-012.AC1: UC-012 is draft", p.stdout)

    def test_linked_task_criteria_pass_when_merged(self):
        self.linked_task(UC12)
        p = self.check()
        self.assertEqual(p.returncode, 0, p.stdout)

    def test_unreadable_pr_links_fail_closed(self):
        self.linked_task(UC12)
        self.patch_state(closing_fail=True)
        p = self.check()
        self.assertEqual(p.returncode, 1)
        self.assertIn("BLOCKED", p.stdout)
        self.assertIn("cannot be checked", p.stdout)
        out = self.fx("gate", "77", "--no-status", ok=None).stdout
        self.assertIn("cases: cannot be checked", out)


    def test_code_without_a_test_case_is_blocked_unless_declared(self):
        self.on(); self.good_repos()
        self.pr_changes("src/app.py")
        self.assertIn("code changed but no test case did", self.check().stdout)
        self.patch_state(pr_body="x\n<!-- fx:nbc rename only -->\n")
        self.assertEqual(self.check().returncode, 0)

    def test_docs_and_qa_only_changes_need_no_test_case(self):
        self.on(); self.good_repos()
        self.pr_changes("README.md", "docs/a.txt", "qa/notes.txt")
        self.assertEqual(self.check().returncode, 0)

    def test_code_plus_changed_test_case_passes(self):
        self.on(); self.good_repos(); self.qa_ok()
        self.pr_changes("src/app.py", TC_PATH)
        self.assertEqual(self.check().returncode, 0)

    def test_deleting_a_test_case_is_blocked(self):
        self.on(); self.good_repos()
        self.patch_state(repos={"acme/app": {"files": {}}, "acme/product": {"files": {UC_PATH: UC12}}})
        self.pr_changes(TC_PATH, status="removed")
        self.assertIn("test cases are never deleted", self.check().stdout)

    def test_renaming_a_test_case_is_blocked(self):
        self.on(); self.good_repos()
        self.pr_changes("attic/x.md", status="renamed", previous_filename=TC_PATH)
        self.assertIn("never deleted or renamed", self.check().stdout)

    def test_deleting_or_renaming_a_use_case_is_blocked(self):
        self.on(); self.good_repos()
        self.pr_changes(UC_PATH, status="removed")
        out = self.check().stdout
        self.assertIn("use cases are never deleted or renamed", out)
        self.assertIn("status: deprecated", out)
        self.pr_changes("attic/uc.md", status="renamed", previous_filename=UC_PATH)
        self.assertIn("use cases are never deleted or renamed", self.check().stdout)

    def test_editing_a_use_case_is_not_blocked(self):
        self.on(); self.good_repos()
        self.pr_changes(UC_PATH, status="modified")
        self.assertNotIn("use cases are never deleted", self.check().stdout)

    def test_use_case_removal_is_blocked_with_platform_repos_only(self):
        self.fx("setup", "--platform-repos", "acme/app", "--product-repo", "acme/product")
        self.good_repos()
        self.pr_changes(UC_PATH, status="removed")
        self.assertIn("use cases are never deleted or renamed", self.check().stdout)

    def test_use_case_removal_is_blocked_in_single_repo_mode(self):
        self.on(product="acme/app")
        self.good_repos()
        self.pr_changes(UC_PATH, status="renamed", previous_filename=UC_PATH)
        self.assertIn("use cases are never deleted or renamed", self.check().stdout)

    def test_moving_code_into_docs_still_counts_as_code(self):
        self.on(); self.good_repos()
        self.pr_changes("docs/app.py", status="renamed", previous_filename="src/app.py")
        self.assertIn("code changed but no test case did", self.check().stdout)

    def test_blank_nbc_marker_does_not_count(self):
        self.on(); self.good_repos()
        self.pr_changes("src/app.py")
        self.patch_state(pr_body="<!-- fx:nbc  -->")
        self.assertIn("code changed but no test case did", self.check().stdout)

    def test_no_behavior_check_is_off_without_cases(self):
        self.pr_changes("src/app.py")
        self.assertIn("PASS", self.check().stdout)

    def test_pr_declares_no_behavior_change(self):
        self.fx("tasks", self.plan)
        t1 = str(self.side()["tasks"]["T1"]["number"])
        self.write("s.md", "- did a rename")
        self.fx("pr", t1, "--summary-file", "s.md", "--no-behavior-change", "Rename only\n  nothing -->visible")
        body = self.st()["pr_body"]
        self.assertIn("<!-- fx:nbc Rename only nothing visible -->", body)
        self.assertIn("## No behavior change", body)
        p = self.fx("pr", t1, "--summary-file", "s.md", "--no-behavior-change", " --> ", ok=None)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("needs a reason", p.stderr)

    def tasks_verifying(self):
        self.patch_state(repos={"acme/product": {"files": {UC_PATH: UC12}}})
        self.fx("setup", "--platform", "ios", "--product-repo", "acme/product")
        self.write(self.plan, PLAN.replace('"depends_on": [], "files": ["db/schema.sql"]',
                                           '"depends_on": [], "verifies": ["UC-012.AC1"], "files": ["db/schema.sql"]'))
        self.fx("spec", "spec.md"); self.fx("tasks", self.plan, "--spec", "1")
        return self.side()["tasks"]["T1"]["number"]

    def test_view_for_task_is_compact_and_scoped(self):
        n = self.tasks_verifying()
        self.write(TC_PATH, TC_IOS)
        self.write("qa/test-cases/UC-012/TC-ios-012-02.md",
                   TC_IOS.replace("TC-ios-012-01", "TC-ios-012-02").replace("[UC-012.AC1, UC-012.AC2]", "[UC-012.AC2]"))
        out = self.fx("cases", "--for-task", str(n)).stdout
        self.assertIn("cases for #%d (T1): 1 criteria, 1 test case(s)" % n, out)
        self.assertIn("UC-012.AC1 premium unlocks within 5 s", out)
        self.assertIn("TC-ios-012-01 [e2e P1 active auto] verifies UC-012.AC1, UC-012.AC2", out)
        self.assertIn('  1. Open Premium → plans shown', out)
        self.assertNotIn("TC-ios-012-02", out)

    def test_view_for_pr_uses_changed_cases(self):
        self.on(); self.good_repos()
        out = self.fx("cases", "--for-pr", "77").stdout
        self.assertIn("TC-ios-012-01", out)
        self.assertIn("UC-012.AC2 ads disappear for premium users", out)

    def test_coverage_table_and_open_drift(self):
        self.fx("setup", "--platform-repos", "acme/ios", "acme/android")
        self.patch_state(repos={
            "acme/app": {"files": {UC_PATH: UC12, "use-cases/DRIFT.md":
                                   "| id | area | kind | doc | code | decision |\n|---|---|---|---|---|---|\n"
                                   "| D-001 | m | requirement | a | b | later |\n| D-002 | m | requirement | a | b | update docs |\n"}},
            "acme/ios": {"files": {TC_PATH: TC_IOS}}, "acme/android": {"files": {}}})
        out = self.fx("cases", "coverage").stdout
        self.assertIn("coverage: 4 criterion×platform", out)
        self.assertIn("| UC-012.AC1 | ✅ | ❌ |", out)
        self.assertIn("drift: 1 open item(s)", out)

    def test_coverage_marks_manual_only(self):
        self.fx("setup", "--platform-repos", "acme/ios")
        self.patch_state(repos={"acme/app": {"files": {UC_PATH: UC12.replace("[ios, android]", "[ios]")}},
                                "acme/ios": {"files": {TC_PATH: TC_IOS.replace("automation: .maestro/subscribe.yaml", "automation: none")}}})
        self.assertIn("| UC-012.AC1 | manual |", self.fx("cases", "coverage").stdout)

    def test_index_is_generated_and_idempotent(self):
        self.write(UC_PATH, UC12)
        self.fx("cases", "index")
        first = open(os.path.join(self.dir, "use-cases/INDEX.md"), encoding="utf-8").read()
        self.assertIn("| UC-012 | Subscribe to premium | monetization | active | ios, android |", first)
        self.fx("cases", "index")
        self.assertEqual(first, open(os.path.join(self.dir, "use-cases/INDEX.md"), encoding="utf-8").read())

    def test_history_lists_changes_to_a_use_case_and_its_cases(self):
        git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=self.dir, check=True,
                                        capture_output=True)
        self.write(UC_PATH, UC12); git("add", "-A"); git("commit", "-m", "UC-012 first version (#5)")
        self.write(TC_PATH, TC_IOS); git("add", "-A"); git("commit", "-m", "tc for UC-012")
        out = self.fx("cases", "history", "UC-012").stdout
        self.assertIn("UC-012: 2 change(s)", out)
        self.assertIn("UC-012 first version (#5)", out)
        self.assertIn("spec: specs/premium.md", out)

    def test_view_errors_are_clean(self):
        self.on()
        p = self.fx("cases", "--for-task", "999", ok=None)
        self.assertEqual(p.returncode, 3); self.assertIn("not a factory task", p.stderr); self.assertNotIn("Traceback", p.stderr)
        p = self.fx("cases", "history", ok=None)
        self.assertIn("usage: fx cases history", p.stderr)
        self.assertIn("unknown cases action", self.fx("cases", "bogus", ok=None).stderr)
        self.assertIn("usage", self.fx("cases", "check", ok=None).stderr)

    # ------------------------------------------------------- final audit fix wave
    def qa_comments(self):
        return [c for c in self.st().get("issue_comments", []) if c["issue"] == "77"]

    def qa_status(self):
        return [x for x in self.st()["statuses"] if x["context"] == "factory/qa"][-1]

    def test_qa_status_carries_the_cases_hash(self):
        self.on(); self.good_repos()
        self.qa(self.chk("pass"))
        want = hashlib.sha256(json.dumps({"TC-ios-012-01": "pass"}, sort_keys=True).encode()).hexdigest()[:24]
        self.assertTrue(self.qa_status()["description"].endswith(" · cases#" + want), self.qa_status())
        self.qa(dict(self.chk("pass"), case=None))
        self.assertIn("cases#" + hashlib.sha256(b"{}").hexdigest()[:24], self.qa_status()["description"])

    def test_forged_later_comment_cannot_clear_a_skip(self):
        self.on(); self.good_repos()
        self.qa(self.chk("skip"))
        forged = {"id": 990, "issue": "77", "user": {"login": "outsider"},
                  "body": f'<!-- fx-qa sha={self.HEAD} -->\n<!-- fx:cases {{"TC-ios-012-01": "pass"}} -->\n## QA — PASS'}
        self.patch_state(issue_comments=self.st()["issue_comments"] + [forged])
        p = self.check()
        self.assertEqual(p.returncode, 1)
        self.assertIn("TC-ios-012-01: QA skipped it", p.stdout)

    def test_edited_qa_report_does_not_match_its_status(self):
        self.on(); self.good_repos()
        self.qa(self.chk("skip"))
        cs = self.st()["issue_comments"]
        for c in cs:
            if c["issue"] == "77":
                c["body"] = c["body"].replace('"TC-ios-012-01": "skip"', '"TC-ios-012-01": "pass"')
        self.patch_state(issue_comments=cs)
        self.assertIn("QA report does not match its status — re-run qa-post", self.check().stdout)

    def test_legacy_status_without_a_hash_blocks(self):
        self.on(); self.good_repos()
        self.patch_state(issue_comments=[{"id": 1, "issue": "77",
                                          "body": f'<!-- fx-qa sha={self.HEAD} -->\n<!-- fx:cases {{"TC-ios-012-01": "pass"}} -->\n'}])
        self.qa_pass(self.HEAD)  # an old-style status: no cases hash
        self.assertIn("QA report does not match its status", self.check().stdout)

    def test_status_read_failure_blocks(self):
        self.on(); self.good_repos(); self.qa_ok()
        self.patch_state(status_fail=True)
        p = self.check()
        self.assertEqual(p.returncode, 1)
        self.assertIn("cannot be checked", p.stdout)

    def test_bare_known_failing_lets_its_case_fail(self):
        self.on(); self.good_repos(tc=TC_IOS.replace("known-failing: null", "known-failing: #123  # login bug"))
        self.qa(self.chk("fail"))
        self.assertEqual(self.check().returncode, 0, self.check().stdout)

    def test_only_an_active_case_satisfies_the_code_needs_a_test_rule(self):
        code = {"filename": "src/app.py", "patch": "@@ -0,0 +1 @@\n+x"}
        case = {"filename": TC_PATH, "status": "added", "patch": "@@ -0,0 +1 @@\n+step"}
        self.on()
        for status in ("draft", "deprecated"):
            self.good_repos(tc=TC_IOS.replace("status: active", f"status: {status}"))
            self.patch_state(files=[code, case])
            self.assertIn("code changed but no test case did", self.check().stdout, status)
        self.good_repos(); self.patch_state(files=[code, case]); self.qa_ok()
        self.assertEqual(self.check().returncode, 0, self.check().stdout)

    def test_trivial_test_case_edit_does_not_count_as_a_test(self):
        self.on(); self.good_repos(); self.qa_ok()
        code = {"filename": "src/app.py", "patch": "@@ -0,0 +1 @@\n+x"}
        for patch in ("@@ -5,1 +5,1 @@\n-priority: P1\n+priority: P2", "@@ -9,0 +10,1 @@\n+"):
            self.patch_state(files=[code, {"filename": TC_PATH, "status": "modified", "patch": patch}])
            self.assertIn("code changed but no test case did", self.check().stdout)
        self.patch_state(files=[code, {"filename": TC_PATH, "status": "added", "patch": "@@ -0,0 +1 @@\n+priority: P1"}])
        self.assertEqual(self.check().returncode, 0, "a newly added case counts")

    def test_gate_judges_one_head(self):
        self.on(); self.good_repos(); self.qa_ok()
        self.patch_state(heads=[self.HEAD, "eee9999bbb2222"], calls=[])  # a push lands after the first read
        out = self.fx("gate", "77", "--no-status", ok=None).stdout
        self.assertNotIn("cases:", out)
        reads = [c for c in self.st()["calls"] if c[:2] == ["pr", "view"] and "headRefOid" in c[c.index("--json") + 1]]
        self.assertEqual(len(reads), 1)

    def test_qa_post_refuses_results_from_another_commit(self):
        self.on(); self.good_repos()
        p = self.qa(self.chk("pass"), sha="abc1234def5678")
        self.assertEqual(p.returncode, 3)
        self.assertIn("QA ran on abc1234def56, head is fff0000aaa11", p.stderr)
        self.write("qa.json", json.dumps({"checks": [self.chk("pass")]}))
        p = self.fx("qa-post", "77", "qa.json", ok=None)
        self.assertEqual(p.returncode, 3)
        self.assertIn('results need "sha"', p.stderr)
        self.assertEqual([x for x in self.st()["statuses"] if x["context"] == "factory/qa"], [], "nothing posted")
        self.assertEqual(self.qa_comments(), [])
        self.assertEqual(self.qa(self.chk("pass"), sha="fff0000").returncode, 0, "a 7-char prefix of the head is fine")

    def test_non_utf8_case_file_blocks_with_a_reason(self):
        self.on(); self.good_repos(); self.qa_ok()
        bad = {"b64": base64.b64encode(TC_IOS.replace("Arabic UI", "café").encode("latin-1", "replace")).decode()}
        self.patch_state(repos={"acme/app": {"files": {TC_PATH: bad}}, "acme/product": {"files": {UC_PATH: UC12}}})
        p = self.check()
        self.assertEqual(p.returncode, 1)
        self.assertIn(f"{TC_PATH}: not UTF-8", p.stdout)
        p = self.fx("gate", "77", "--no-status", ok=None)
        self.assertIn("cases: cannot be checked", p.stdout)
        self.assertNotIn("Traceback", p.stderr)

    def test_unexpected_errors_block_with_a_reason_not_a_traceback(self):
        self.linked_task(UC12)
        side = self.side()
        side["tasks"]["T1"]["verifies"] = ["UC-012"]  # hand-edited sidecar
        json.dump(side, open(os.path.join(self.dir, self.plan.replace(".md", ".fx.json")), "w"))
        p = self.fx("gate", "77", "--no-status", ok=None)
        self.assertIn("cases: cannot be checked: ValueError", p.stdout)
        self.assertNotIn("Traceback", p.stderr)

    def test_3000_file_pr_cannot_be_checked(self):
        self.on(); self.good_repos(); self.qa_ok()
        docs = [{"filename": f"docs/f{i}.md", "patch": "@@ -0,0 +1 @@\n+x"} for i in range(3000)]
        self.patch_state(files=docs + [{"filename": "src/app.py", "patch": "@@ -0,0 +1 @@\n+x"}])
        p = self.check()
        self.assertEqual(p.returncode, 1)
        self.assertIn("3000+ files (GitHub's cap)", p.stdout)
        self.assertIn("no factory review", self.fx("gate", "77", "--no-status", ok=None).stdout,
                      "a capped file list can't prove the PR is docs-only")

    def test_task_criteria_survive_a_removed_closing_link(self):
        self.linked_task(UC12.replace("status: active", "status: draft"))
        n = self.side()["tasks"]["T1"]["number"]
        self.patch_state(closing=[], pr_body=f"<!-- fx:pr {n} -->\n<!-- fx:nbc criteria test only -->")
        self.assertIn("UC-012.AC1: UC-012 is draft", self.check().stdout)

    def test_more_than_30_cases_pass_and_over_1000_are_refused(self):
        self.on()
        ids = [f"TC-ios-012-{i:02d}" for i in range(1, 36)]
        tcs = {f"qa/test-cases/UC-012/{i}.md": TC_IOS.replace("TC-ios-012-01", i) for i in ids}
        self.patch_state(repos={"acme/app": {"files": tcs}, "acme/product": {"files": {UC_PATH: UC12}}})
        self.pr_changes(*tcs)
        self.qa(*[self.chk("pass", case=i) for i in ids])
        p = self.check()
        self.assertEqual(p.returncode, 0, p.stdout)
        before = len(self.qa_comments())
        p = self.qa(*[self.chk("pass", case=f"TC-ios-012-{i}") for i in range(1001)])
        self.assertEqual(p.returncode, 3)
        self.assertIn("at most 1000", p.stderr)
        self.assertEqual(len(self.qa_comments()), before, "nothing posted")

    def contents_calls(self):
        return sum(1 for c in self.st()["calls"] if c[0] == "api" and "/contents/" in c[1])

    def test_unchanged_catalog_files_are_not_fetched_again(self):
        self.on(); self.good_repos(); self.qa_ok()
        gi = os.path.join(self.dir, ".factory", ".gitignore")
        open(gi, "w").write("routing.json")  # an older .gitignore without the cache entry
        self.assertEqual(self.check().returncode, 0)
        before = self.contents_calls()
        self.assertEqual(self.check().returncode, 0)
        self.assertEqual(self.contents_calls(), before, "cached by blob sha")
        self.assertEqual(open(gi).read().split(), ["routing.json", "blobs/", "board-dirty.json", "runs/"], "appended once")
        blobs = os.path.join(self.dir, ".factory", "blobs")
        for n in os.listdir(blobs):
            open(os.path.join(blobs, n), "w").write("corrupt")
        self.assertEqual(self.check().returncode, 0)
        self.assertEqual(self.contents_calls(), before + 2, "corrupt cache entries are fetched again")

    def test_large_files_and_symlinks(self):
        self.on(); self.good_repos(); self.qa_ok()
        link = "qa/test-cases/UC-012/TC-ios-012-02.md"
        self.patch_state(repos={"acme/app": {"files": {TC_PATH: TC_IOS, link: {"symlink": TC_PATH}}},
                                "acme/product": {"files": {UC_PATH: UC12}}})
        self.assertEqual(self.check().returncode, 0, "symlinked case entries are skipped")
        self.patch_state(repos={"acme/app": {"files": {TC_PATH: {"text": TC_IOS + "\n", "encoding": "none"}}},
                                "acme/product": {"files": {UC_PATH: UC12}}})
        self.assertIn(f"{TC_PATH}: too large or not a regular file", self.check().stdout)


INVENTORY = """# Inventory
| area | sources | use cases | status |
|---|---|---|---|
| premium | acme/ios:Sources/Premium | 4 | todo |
| profile | acme/ios:Sources/Profile | 2 | todo |
| ghost | acme/ios:Sources/Nope | 1 | todo |
"""


class CostTest(FxBase):
    def setUp(self):
        super().setUp()
        self.write("use-cases/INVENTORY.md", INVENTORY)
        self.patch_state(repos={"acme/ios": {"files": {
            "Sources/Premium/Pay.swift": "x" * 7000, "Sources/Profile/P.swift": "x" * 700, "PRD.md": "x" * 3500}}})

    def test_estimate_range_per_model_and_dollars(self):
        self.write(".factory/config.json", json.dumps({"pricing": {"sonnet": {"in": 3, "out": 15}}}))
        out = self.fx("cost", "estimate", "premium").stdout
        self.assertIn("cost estimate", out.splitlines()[0])
        self.assertIn("| premium | 4 | 8 | - | 9k\u201321k ($0.06\u20130.14) | ", out)
        out = self.fx("cost", "estimate", "premium", "--verify").stdout
        self.assertIn("31k\u201370k", out)

    def test_unknown_area_and_empty_prefix_are_errors(self):
        p = self.fx("cost", "estimate", "nope", ok=None)
        self.assertEqual(p.returncode, 3)
        self.assertIn("unknown area 'nope'", p.stderr)
        p = self.fx("cost", "estimate", "ghost", ok=None)
        self.assertEqual(p.returncode, 3)
        self.assertIn("no files under acme/ios:Sources/Nope", p.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.dir, ".factory/cost.json")))

    def test_bad_inventory_input_is_a_clear_error(self):
        self.write("use-cases/INVENTORY.md", INVENTORY.replace("| 4 |", "| four |"))
        p = self.fx("cost", "estimate", "premium", ok=None)
        self.assertEqual(p.returncode, 3)
        self.assertIn("must be a whole number", p.stderr)
        os.remove(os.path.join(self.dir, "use-cases/INVENTORY.md"))
        p = self.fx("cost", "estimate", ok=None)
        self.assertEqual(p.returncode, 3)
        self.assertIn("INVENTORY.md not found", p.stderr)
        self.assertNotIn("Traceback", p.stderr)

    def test_record_calibrates_the_next_estimate(self):
        self.fx("cost", "estimate", "premium")
        self.assertIn("recorded premium: 26400", self.fx("cost", "record", "premium", "26400", "--done", ok=None).stdout)
        out = self.fx("cost", "estimate", "premium").stdout
        self.assertIn("calibration \u00d72.00", out)
        self.assertIn("18k\u201342k", out)

    def test_reestimating_a_done_area_keeps_its_base_and_ratio(self):
        cost = lambda: json.load(open(os.path.join(self.dir, ".factory/cost.json")))["areas"]
        self.fx("cost", "estimate", "premium", "profile")
        self.fx("cost", "record", "premium", "26400", "--done", ok=None)
        before = cost()["premium"]
        self.write("use-cases/INVENTORY.md", INVENTORY.replace("| 4 |", "| 9 |"))
        self.fx("cost", "estimate", "premium", "profile")
        after = cost()
        self.assertEqual((after["premium"]["base"], after["premium"]["ratio"]), (before["base"], before["ratio"]))
        self.assertNotEqual(after["profile"]["ratio"], before["ratio"], "an open area takes the new calibration")

    def test_brake_over_150_percent(self):
        self.fx("cost", "estimate", "premium")
        self.assertEqual(self.fx("cost", "record", "premium", "19800", ok=None).returncode, 0)
        p = self.fx("cost", "record", "premium", "19801", ok=None)
        self.assertEqual(p.returncode, 1)
        self.assertIn("BRAKE premium", p.stdout)

    def test_record_needs_an_estimate_first(self):
        p = self.fx("cost", "record", "premium", "5", ok=None)
        self.assertEqual(p.returncode, 3)
        self.assertIn("run fx cost estimate first", p.stderr)

    def test_record_rejects_bad_tokens(self):
        self.fx("cost", "estimate", "premium")
        for bad in ("-5", "abc", "1.5", "\u00b2"):
            p = self.fx("cost", "record", "premium", bad, ok=None)
            self.assertEqual(p.returncode, 3, bad)
            self.assertIn("usage: fx cost record", p.stderr)

    def test_inventory_step_has_its_own_estimate(self):
        self.patch_state(repos={"acme/ios": {"files": {"a.swift": "x"}}, "acme/app": {"files": {"PRD.md": "x"}}})
        self.fx("setup", "--platform-repos", "acme/ios")
        out = self.fx("cost", "estimate", "--inventory").stdout
        self.assertIn("inventory (haiku)", out)


def run(fx_path, *args):
    """Invoke an fx script by path (a copy, a symlink to a copy, or the repo's own)."""
    return subprocess.run([sys.executable, fx_path, *args], capture_output=True, text=True)


def make_copy(version=None, plugin_json=None):
    """Copy scripts/fx into a fresh temp dir, optionally with a VERSION file beside it, or as a plugin install
    (plugin/scripts/fx with plugin/.claude-plugin/plugin.json). Returns the temp dir."""
    d = tempfile.mkdtemp()
    shutil.copy(FX, os.path.join(d, "fx"))
    if version is not None:
        with open(os.path.join(d, "VERSION"), "w") as f:
            f.write(version)
    if plugin_json is not None:
        os.makedirs(os.path.join(d, "plugin", "scripts"))
        shutil.copy(FX, os.path.join(d, "plugin", "scripts", "fx"))
        os.makedirs(os.path.join(d, "plugin", ".claude-plugin"))
        with open(os.path.join(d, "plugin", ".claude-plugin", "plugin.json"), "w") as f:
            f.write(plugin_json)
    return d


class VersionTest(unittest.TestCase):
    """fx version prints the installed version; --check compares it against a plugin dir's plugin.json."""

    def available_dir(self, version):
        """A temp plugin dir whose plugin.json declares version -- the target of fx version --check."""
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, ".claude-plugin"))
        with open(os.path.join(d, ".claude-plugin", "plugin.json"), "w") as f:
            f.write(json.dumps({"name": "software-factory", "version": version}))
        return d

    def check(self, installed, available):
        """fx version --check from a copy whose own plugin.json says installed, against a dir saying available."""
        d = make_copy(plugin_json=json.dumps({"name": "software-factory", "version": installed}))
        return run(os.path.join(d, "plugin", "scripts", "fx"), "version", "--check", self.available_dir(available))

    def test_check_rejects_malformed_versions(self):
        for bad in ("-1", "1_0", "1.", ".1", "a.b", "", "1.0-beta", "\u0663.1"):
            with self.subTest(bad=bad):
                p = self.check("0.4.0", bad)
                self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                self.assertIn("fx error:", p.stderr)

    def test_check_rejects_non_string_available(self):
        for bad in (1, 0.4, None, ["0.4.0"]):
            with self.subTest(bad=bad):
                p = self.check("0.4.0", bad)
                self.assertEqual(p.returncode, 3, p.stdout + p.stderr)

    def test_check_pads_unequal_lengths(self):
        self.assertEqual(self.check("0.4", "0.4.0").stdout, "current (0.4)\n")
        self.assertEqual(self.check("0.4", "0.4.1").returncode, 1)

    def test_version_from_plugin_json(self):
        with open(os.path.join(ROOT, ".claude-plugin", "plugin.json")) as f:
            want = json.load(f)["version"]
        p = run(FX, "version")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, f"software-factory {want}\n")

    def test_version_from_version_file(self):
        p = run(os.path.join(make_copy(version="0.9.1\n"), "fx"), "version")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, "software-factory 0.9.1\n")

    def test_local_version_precedes_plugin_json_with_unreadable_fallback(self):
        variants = [("valid", "0.9.1\n", "0.9.1"), ("missing", None, "0.3.1"),
                    ("empty", "  \n", "0.3.1"), ("non-utf-8", b"\xff\xfe", "0.3.1"),
                    ("directory", None, "0.3.1")]
        for kind, contents, expected in variants:
            with self.subTest(kind=kind):
                d = make_copy(plugin_json=json.dumps({"name": "software-factory", "version": "0.3.1"}))
                self.addCleanup(shutil.rmtree, d)
                base = os.path.join(d, "plugin", "scripts")
                version_path = os.path.join(base, "VERSION")
                if kind == "directory":
                    os.mkdir(version_path)
                elif contents is not None:
                    if isinstance(contents, bytes):
                        with open(version_path, "wb") as f:
                            f.write(contents)
                    else:
                        with open(version_path, "w") as f:
                            f.write(contents)
                p = run(os.path.join(base, "fx"), "version")
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(p.stdout, f"software-factory {expected}\n")

    def test_version_missing_everywhere(self):
        p = run(os.path.join(make_copy(), "fx"), "version")
        self.assertEqual(p.returncode, 3)
        self.assertTrue(p.stderr.startswith("fx error:"), p.stderr)
        self.assertNotIn("Traceback", p.stderr)

    def test_version_through_symlink(self):
        link = os.path.join(tempfile.mkdtemp(), "fx")
        os.symlink(os.path.join(make_copy(version="0.9.1"), "fx"), link)
        p = run(link, "version")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, "software-factory 0.9.1\n")

    def test_check_current(self):
        p = self.check("0.3.1", "0.3.1")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, "current (0.3.1)\n")

    def test_check_stale(self):
        p = self.check("0.3.1", "0.4.0")
        self.assertEqual(p.returncode, 1)
        self.assertEqual(p.stdout, "stale: installed 0.3.1, available 0.4.0\n")

    def test_check_ahead_is_current(self):
        p = self.check("0.5.0", "0.4.0")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, "current (0.5.0)\n")

    def test_check_numeric_not_lexical(self):
        p = self.check("0.10.0", "0.9.0")  # lexically 0.10 < 0.9; must compare as integers
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, "current (0.10.0)\n")

    def test_version_file_ignores_invalid_plugin_json(self):
        d = make_copy()
        os.makedirs(os.path.join(d, "scripts"))  # real layout: fx at <root>/scripts/fx, plugin.json at <root>/.claude-plugin/
        shutil.copy(FX, os.path.join(d, "scripts", "fx"))
        os.makedirs(os.path.join(d, ".claude-plugin"))
        with open(os.path.join(d, ".claude-plugin", "plugin.json"), "w") as f:
            f.write("[]")  # invalid parent metadata must not override the local VERSION
        with open(os.path.join(d, "scripts", "VERSION"), "w") as f:
            f.write("0.9.1")
        p = run(os.path.join(d, "scripts", "fx"), "version")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, "software-factory 0.9.1\n")

    def test_version_plugin_json_is_a_directory(self):
        d = make_copy()
        os.makedirs(os.path.join(d, "scripts"))
        shutil.copy(FX, os.path.join(d, "scripts", "fx"))
        os.makedirs(os.path.join(d, ".claude-plugin", "plugin.json"))
        p = run(os.path.join(d, "scripts", "fx"), "version")
        self.assertEqual(p.returncode, 3)
        self.assertTrue(p.stderr.startswith("fx error:"), p.stderr)
        self.assertNotIn("Traceback", p.stderr)

    def test_version_empty_version_file(self):
        p = run(os.path.join(make_copy(version="  \n"), "fx"), "version")
        self.assertEqual(p.returncode, 3)
        self.assertTrue(p.stderr.startswith("fx error:"), p.stderr)
        self.assertNotIn("Traceback", p.stderr)

    def test_scripts_parse_on_old_python(self):
        """scripts/fx, install_agents and both guards must py_compile on Python < 3.12."""
        import ast
        cands = ["/usr/bin/python3"]
        for name in ("python3.8", "python3.9", "python3.10", "python3.11"):
            p = shutil.which(name)
            if p and p not in cands:
                cands.append(p)
        scripts = [os.path.join(ROOT, "scripts", "fx"),
                   os.path.join(ROOT, "scripts", "install_agents.py"),
                   os.path.join(ROOT, "hooks", "factory_scope.py"),  # both guards import it
                   os.path.join(ROOT, "hooks", "push_rule.py"),  # the merge guard imports it
                   os.path.join(ROOT, "hooks", "fx_rule.py"),  # and this one
                   os.path.join(ROOT, "hooks", "merge_guard.py"),
                   os.path.join(ROOT, "hooks", "run_guard.py")]
        seen = False
        for interp in cands:
            if not interp or not os.path.exists(interp):
                continue
            try:
                out = subprocess.run([interp, "-c", "import sys; print(tuple(sys.version_info[:3]))"],
                                     capture_output=True, text=True, check=True).stdout
            except (OSError, subprocess.CalledProcessError):
                continue
            if ast.literal_eval(out.strip()) >= (3, 12, 0):
                continue
            seen = True
            with self.subTest(interpreter=interp):
                with tempfile.TemporaryDirectory() as tmp:
                    for src in scripts:
                        base = os.path.basename(src)
                        dst = os.path.join(
                            tmp, base if base.endswith(".py") else base + ".py")
                        shutil.copyfile(src, dst)
                        env = dict(os.environ, PYTHONPYCACHEPREFIX=tmp)
                        p = subprocess.run([interp, "-m", "py_compile", dst],
                                           capture_output=True, text=True, env=env)
                        self.assertEqual(p.returncode, 0, p.stderr)
                    # Import-time 3.10+ constructs (e.g. `str | None` without
                    # a future import) pass py_compile but fail at import:
                    # run every entry point under the old interpreter.
                    env = dict(os.environ, PYTHONPYCACHEPREFIX=tmp)
                    p = subprocess.run(
                        [interp, os.path.join(tmp, "fx.py"), "--help"],
                        capture_output=True, text=True, env=env)
                    self.assertEqual(p.returncode, 0, p.stderr)
                    p = subprocess.run(
                        [interp, os.path.join(tmp, "install_agents.py"), "--help"],
                        capture_output=True, text=True, env=env)
                    self.assertEqual(p.returncode, 0, p.stderr)
                    for hook in ("merge_guard.py", "run_guard.py"):
                        p = subprocess.run(
                            [interp, os.path.join(tmp, hook)],
                            input=json.dumps({"tool_input": {"command": "ls"}}),
                            capture_output=True, text=True, env=env)
                        self.assertEqual(p.returncode, 0, p.stderr)
        if not seen:
            self.skipTest("no python older than 3.12 is available")

    def test_version_unreadable_version_file_reports_no_version(self):
        for kind in ("directory", "non-utf-8"):
            with self.subTest(kind=kind):
                d = make_copy()
                self.addCleanup(shutil.rmtree, d)
                version_path = os.path.join(d, "VERSION")
                if kind == "directory":
                    os.mkdir(version_path)
                else:
                    with open(version_path, "wb") as f:
                        f.write(b"\xff\xfe")
                p = run(os.path.join(d, "fx"), "version")
                self.assertEqual(p.returncode, 3, p.stderr)
                self.assertTrue(p.stderr.startswith("fx error: no version found"), p.stderr)
                self.assertNotIn("Traceback", p.stderr)

    def test_check_empty_path_reports_missing_plugin_json(self):
        d = make_copy(version="0.9.1")
        self.addCleanup(shutil.rmtree, d)
        p = subprocess.run([sys.executable, os.path.join(d, "fx"), "version", "--check", ""],
                           cwd=d, capture_output=True, text=True)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertTrue(p.stderr.startswith("fx error: no plugin.json under "), p.stderr)
        self.assertNotIn("Traceback", p.stderr)

    def test_check_plugin_json_is_a_directory(self):
        d = make_copy(plugin_json=json.dumps({"name": "software-factory", "version": "0.3.1"}))
        target = tempfile.mkdtemp()
        os.makedirs(os.path.join(target, ".claude-plugin", "plugin.json"))
        p = run(os.path.join(d, "plugin", "scripts", "fx"), "version", "--check", target)
        self.assertEqual(p.returncode, 3)
        self.assertTrue(p.stderr.startswith("fx error:"), p.stderr)
        self.assertNotIn("Traceback", p.stderr)

    def test_check_plugin_json_is_a_list(self):
        d = make_copy(plugin_json=json.dumps({"name": "software-factory", "version": "0.3.1"}))
        target = tempfile.mkdtemp()
        os.makedirs(os.path.join(target, ".claude-plugin"))
        with open(os.path.join(target, ".claude-plugin", "plugin.json"), "w") as f:
            f.write("[]")
        p = run(os.path.join(d, "plugin", "scripts", "fx"), "version", "--check", target)
        self.assertEqual(p.returncode, 3)
        self.assertTrue(p.stderr.startswith("fx error:"), p.stderr)
        self.assertNotIn("Traceback", p.stderr)

    def test_check_missing_plugin_json(self):
        d = make_copy(plugin_json=json.dumps({"name": "software-factory", "version": "0.3.1"}))
        p = run(os.path.join(d, "plugin", "scripts", "fx"), "version", "--check", tempfile.mkdtemp())
        self.assertEqual(p.returncode, 3)
        self.assertTrue(p.stderr.startswith("fx error:"), p.stderr)
        self.assertNotIn("Traceback", p.stderr)

    def test_check_rejects_non_numeric_version(self):
        d = make_copy(plugin_json=json.dumps({"name": "software-factory", "version": "0.3.1"}))
        p = run(os.path.join(d, "plugin", "scripts", "fx"), "version", "--check", self.available_dir("beta"))
        self.assertEqual(p.returncode, 3)
        self.assertTrue(p.stderr.startswith("fx error:"), p.stderr)
        self.assertNotIn("Traceback", p.stderr)

    def test_router_lists_every_stage(self):
        """Every stage skill under skills/ (except the router itself) is routed from skills/factory/SKILL.md."""
        with open(os.path.join(ROOT, "skills", "factory", "SKILL.md")) as f:
            router = f.read()
        stages = sorted(d for d in os.listdir(os.path.join(ROOT, "skills"))
                        if os.path.isdir(os.path.join(ROOT, "skills", d)) and d != "factory")
        self.assertIn("version", stages)
        for stage in stages:
            self.assertIn(f"skills/{stage}/SKILL.md", router)


class SidecarSourceTest(FxBase):
    def git(self, *args):
        return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
                              cwd=self.dir, capture_output=True, text=True, check=True)

    def origin(self):
        bare = self.dir + "-origin"
        self.git("init", "--bare", "-q", bare)
        self.addCleanup(shutil.rmtree, bare)
        self.git("remote", "add", "origin", bare)
        self.git("add", ".")
        self.git("commit", "-qm", "plan tasks")
        self.git("push", "-q", "origin", "HEAD:main")

    def lane(self, n):
        s = self.st()
        option = s["items"][f"I_{n}"]["option"]
        return next(o["name"] for o in s["lane_options"] if o["id"] == option)

    def test_sync_finds_sidecars_in_capitalised_Docs(self):
        os.rename(os.path.join(self.dir, "docs"), os.path.join(self.dir, "Docs"))
        self.plan = self.plan.replace("docs/", "Docs/", 1)
        self.fx("tasks", self.plan)
        tasks = self.side()["tasks"]
        self.board()
        self.fx("sync")
        self.assertEqual(self.lane(tasks["T2"]["number"]), "Backlog")
        self.assertEqual(self.lane(tasks["T1"]["number"]), "Ready")
        self.assertEqual(self.lane(tasks["T4"]["number"]), "Ready")

    def test_sync_reads_sidecar_from_default_branch_not_stale_worktree(self):
        self.fx("tasks", self.plan)
        tasks = self.side()["tasks"]
        self.origin()
        os.remove(os.path.join(self.dir, self.plan.replace(".md", ".fx.json")))
        self.board()
        self.fx("sync")
        self.assertEqual(self.lane(tasks["T2"]["number"]), "Backlog")
        self.assertEqual(self.lane(tasks["T3"]["number"]), "Backlog")
        self.assertEqual(self.lane(tasks["T1"]["number"]), "Ready")

    def test_tree_and_disk_case_mismatch_is_one_sidecar(self):
        self.fx("tasks", self.plan)
        self.origin()
        os.rename(os.path.join(self.dir, "docs"), os.path.join(self.dir, "docs_tmp"))
        os.rename(os.path.join(self.dir, "docs_tmp"), os.path.join(self.dir, "Docs"))
        self.plan = self.plan.replace("docs/", "Docs/", 1)
        local = self.side()
        local["tasks"]["T2"]["depends_on"] = []
        self.write(self.plan.replace(".md", ".fx.json"), json.dumps(local))
        for args in ((), ("--plan", self.plan)):
            with self.subTest(args=args):
                out = self.fx("ready", *args).stdout
                self.assertEqual(out.count(f"#{local['tasks']['T4']['number']} T4"), 1, out)
                self.assertNotIn(f"#{local['tasks']['T2']['number']} T2", out.split("blocked:")[0])
        self.board()
        self.fx("sync")
        self.assertEqual(self.lane(local["tasks"]["T2"]["number"]), "Backlog")

    def test_capitalised_Docs_found_on_default_branch(self):
        os.rename(os.path.join(self.dir, "docs"), os.path.join(self.dir, "docs_tmp"))
        os.rename(os.path.join(self.dir, "docs_tmp"), os.path.join(self.dir, "Docs"))
        self.plan = self.plan.replace("docs/", "Docs/", 1)
        self.fx("tasks", self.plan)
        tasks = self.side()["tasks"]
        self.origin()
        os.remove(os.path.join(self.dir, self.plan.replace(".md", ".fx.json")))
        self.board()
        self.fx("sync")
        self.assertEqual(self.lane(tasks["T2"]["number"]), "Backlog")

    def test_distinct_docs_directories_stay_separate(self):
        if os.path.exists(os.path.join(self.dir, "Docs")):
            self.skipTest("requires a case-sensitive filesystem")
        self.fx("tasks", self.plan)
        lower = self.side()
        self.origin()
        self.plan = self.plan.replace("docs/", "Docs/", 1)
        self.write(self.plan, PLAN)
        self.fx("tasks", self.plan)
        upper = self.side()
        out = self.fx("ready").stdout
        for side in (lower, upper):
            self.assertEqual(out.count(f"#{side['tasks']['T4']['number']} T4"), 1, out)

    def test_worktree_only_tasks_are_merged_in(self):
        self.fx("tasks", self.plan)
        saved = self.side()
        reduced = self.side()
        del reduced["tasks"]["T4"]
        sidepath = self.plan.replace(".md", ".fx.json")
        self.write(sidepath, json.dumps(reduced))
        self.origin()
        self.write(sidepath, json.dumps(saved))
        out = self.fx("ready").stdout
        self.assertEqual(out.count(f"#{saved['tasks']['T4']['number']} T4"), 1, out)

    def test_fetch_failure_warns_and_uses_local_ref(self):
        self.fx("tasks", self.plan)
        tasks = self.side()["tasks"]
        self.origin()
        self.git("remote", "set-url", "origin", "/nonexistent")
        os.remove(os.path.join(self.dir, self.plan.replace(".md", ".fx.json")))
        self.board()
        out = self.fx("sync").stdout
        self.assertEqual(self.lane(tasks["T2"]["number"]), "Backlog")
        warning = "⚠️ fx: could not fetch origin/main; using the last fetched copy"
        self.assertEqual(out.count(warning), 1, out)

    def test_invalid_default_branch_sidecar_falls_back_to_worktree(self):
        self.fx("tasks", self.plan)
        saved = self.side()
        self.origin()
        sidepath = self.plan.replace(".md", ".fx.json")
        self.write(sidepath, "{bad")
        self.git("add", sidepath)
        self.git("commit", "-qm", "invalid sidecar")
        self.git("push", "-q", "origin", "HEAD:main")
        self.write(sidepath, json.dumps(saved))
        self.board()
        out = self.fx("sync").stdout
        self.assertIn(f"⚠️ board: {sidepath} on origin/main is not valid JSON; using the local copy", out)
        self.assertEqual(self.lane(saved["tasks"]["T2"]["number"]), "Backlog")

    def test_non_ascii_sidecar_found_on_default_branch(self):
        # core.quotePath C-quotes this name. The issue body says T2 is free; only the sidecar blocks it.
        arabic = "docs/superpowers/plans/2026-10-26-خطة.md"
        with open(os.path.join(self.dir, self.plan), encoding="utf-8") as plan_file:
            self.write(arabic, plan_file.read())
        self.plan = arabic
        self.fx("tasks", self.plan)
        tasks = self.side()["tasks"]
        self.origin()
        self.git("config", "core.quotePath", "true")
        os.remove(os.path.join(self.dir, self.plan.replace(".md", ".fx.json")))
        t2 = tasks["T2"]["number"]
        s = self.st()
        s["deps"] = []
        s["issues"][str(t2)]["body"] = "\n".join(
            "| **Blocked by** | nothing — can start now |" if line.startswith("| **Blocked by** |") else line
            for line in s["issues"][str(t2)]["body"].splitlines())
        json.dump(s, open(self.state, "w"))
        self.board()
        self.fx("sync")
        self.assertEqual(self.lane(t2), "Backlog")

    def test_fetch_updates_tracking_ref_without_default_refspec(self):
        # No remote.origin.fetch: `git fetch origin <branch>` updates FETCH_HEAD only.
        self.fx("tasks", self.plan)
        tasks = self.side()["tasks"]
        self.origin()
        self.git("config", "--unset-all", "remote.origin.fetch")
        bare = self.dir + "-origin"
        subprocess.run(["git", "--git-dir", bare, "symbolic-ref", "HEAD", "refs/heads/main"], check=True)
        clone = self.dir + "-clone"
        subprocess.run(["git", "clone", "-q", bare, clone], check=True)
        self.addCleanup(shutil.rmtree, clone)
        side = os.path.join(clone, self.plan.replace(".md", ".fx.json"))
        with open(side, encoding="utf-8") as side_file:
            data = json.load(side_file)
        data["tasks"]["T2"]["depends_on"] = []
        with open(side, "w", encoding="utf-8") as side_file:
            json.dump(data, side_file)
        git = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
        subprocess.run([*git, "commit", "-qam", "unblock T2"], cwd=clone, check=True)
        subprocess.run(["git", "push", "-q", "origin", "HEAD:main"], cwd=clone, check=True)
        self.board()
        self.fx("sync")
        self.assertEqual(self.lane(tasks["T2"]["number"]), "Ready")


class SpecParentTest(FxBase):
    def test_spec_from_records_parent_and_sub_issue(self):
        self._plain(500)
        out = self.fx("spec", "spec.md", "--from", "500").stdout
        self.assertIn("spec #1 created", out)
        body = self.st()["issues"]["1"]["body"]
        self.assertIn("<!-- fx:parent 500 -->", body)
        self.assertIn([500, 1001], self.st()["subs"])      # link from the feature issue to the spec issue
        self.assertIn("parent #500", out)
        self.fx("spec", "spec.md")                          # an update without --from keeps the parent marker
        self.assertIn("<!-- fx:parent 500 -->", self.st()["issues"]["1"]["body"])
        self.assertEqual(len(self.st()["subs"]), 1, "no second sub-issue POST")

    def test_spec_from_rejects_pull_request(self):
        self.patch_state(pr_numbers=[90])
        p = self.fx("spec", "spec.md", "--from", "90", ok=False)
        self.assertEqual(p.returncode, 3)
        self.assertIn("is a pull request", p.stderr)

    def test_tasks_records_parent_from_spec(self):
        self._plain(500)
        self.fx("spec", "spec.md", "--from", "500")
        self.fx("tasks", self.plan, "--spec", "1")
        self.assertEqual(self.side()["parent"], 500)

    def test_spec_from_changes_parent(self):
        self._plain(500); self._plain(501)
        self.fx("spec", "spec.md", "--from", "500")
        out = self.fx("spec", "spec.md", "--from", "501").stdout
        body = self.st()["issues"]["1"]["body"]
        self.assertIn("<!-- fx:parent 501 -->", body)
        self.assertNotIn("<!-- fx:parent 500 -->", body)
        self.assertEqual(self.st()["subs"], [[501, 1001]])   # moved under the new parent, not a second one
        self.assertIn("parent #501", out)
        self.assertNotIn("unavailable", out)

    def test_spec_from_link_failure_is_reported(self):
        self._plain(500)
        self.patch_state(sub_issue_fail=True)
        p = self.fx("spec", "spec.md", "--from", "500")      # best effort: the spec itself succeeded
        self.assertIn("parent #500 (sub-issue link unavailable)", p.stdout)

    def test_tasks_clears_parent_when_spec_has_none(self):
        self._plain(500)
        self.fx("spec", "spec.md", "--from", "500")
        self.fx("tasks", self.plan, "--spec", "1")
        self.assertEqual(self.side()["parent"], 500)
        self.write("spec2.md", "# Next feature\n\nNo --from here.\n")
        self.fx("spec", "spec2.md")
        self.fx("tasks", self.plan, "--spec", "2")
        self.assertNotIn("parent", self.side())

    def test_tasks_survives_unreadable_spec(self):
        self.fx("tasks", self.plan, "--spec", "999")         # issue 999 does not exist
        self.assertEqual(sorted(self.side()["tasks"]), ["T1", "T2", "T3", "T4"])

    def test_spec_refresh_refuses_when_existing_spec_unreadable(self):
        self._plain(500)
        self.fx("spec", "spec.md", "--from", "500")
        before = self.st()["issues"]["1"]["body"]
        self.assertIn("<!-- fx:parent 500 -->", before)
        self.patch_state(issue_get_fail=[1])
        p = self.fx("spec", "spec.md", ok=False)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("cannot read spec #1", p.stderr)
        self.assertIn("parent link would be lost", p.stderr)
        self.assertEqual(self.st()["issues"]["1"]["body"], before)
        self.assertNotIn("Traceback", p.stderr)

    def test_parent_marker_inside_spec_text_is_not_recorded(self):
        self.write("spec.md", "# Invoices\n\nThe prose still says <!-- fx:parent 42 -->.\n")
        self.fx("spec", "spec.md")
        self.fx("spec", "spec.md")
        header = self.st()["issues"]["1"]["body"].split("**Spec file:**", 1)[0]
        self.assertNotIn("fx:parent", header)
        self.fx("tasks", self.plan, "--spec", "1")
        self.assertNotIn("parent", self.side())

    def test_spec_from_retries_link_after_failure(self):
        self._plain(500)
        self.patch_state(sub_issue_fail=True)
        first = self.fx("spec", "spec.md", "--from", "500")
        self.assertIn("sub-issue link unavailable", first.stdout)
        self.assertEqual(self.st()["subs"], [])
        self.patch_state(sub_issue_fail=False)
        second = self.fx("spec", "spec.md", "--from", "500")
        self.assertIn("parent #500", second.stdout)
        self.assertNotIn("unavailable", second.stdout)
        self.assertIn([500, self.st()["issues"]["1"]["id"]], self.st()["subs"])

    def test_spec_from_moves_a_hand_linked_parent(self):
        self._plain(500)
        self._plain(600)
        self.fx("spec", "spec.md")
        spec_id = self.st()["issues"]["1"]["id"]
        self.assertNotIn("fx:parent", self.st()["issues"]["1"]["body"])
        self.patch_state(subs=[[600, spec_id]])
        out = self.fx("spec", "spec.md", "--from", "500").stdout
        self.assertIn("<!-- fx:parent 500 -->", self.st()["issues"]["1"]["body"])
        self.assertEqual(self.st()["subs"], [[500, spec_id]])
        self.assertNotIn("unavailable", out)

    def test_spec_from_rerun_accepts_an_existing_link(self):
        self._plain(500)
        self.fx("spec", "spec.md", "--from", "500")
        spec_id = self.st()["issues"]["1"]["id"]
        second = self.fx("spec", "spec.md", "--from", "500")
        self.assertIn("parent #500", second.stdout)
        self.assertNotIn("unavailable", second.stdout)
        self.assertEqual(self.st()["subs"], [[500, spec_id]])


class FailSafeDepsTest(FxBase):
    def _without_sidecar(self):
        self.fx("tasks", self.plan)
        tasks = self.side()["tasks"]
        self.board()
        os.remove(os.path.join(self.dir, self.plan.replace(".md", ".fx.json")))
        return tasks

    def test_blocked_task_stays_in_backlog_when_sidecar_missing_but_native_blocked_by_open(self):
        tasks = self._without_sidecar()
        s = self.st()
        s["issues"][str(tasks["T2"]["number"])]["body"] = ""
        json.dump(s, open(self.state, "w"))
        self.fx("sync")
        self.assertEqual(self._plain_lane(tasks["T2"]["number"]), "Backlog")
        self.assertEqual(self._plain_lane(tasks["T1"]["number"]), "Ready")

    def test_body_blocked_by_row_used_when_native_missing(self):
        tasks = self._without_sidecar()
        s = self.st()
        s["deps"] = []
        json.dump(s, open(self.state, "w"))
        self.fx("sync")
        self.assertEqual(self._plain_lane(tasks["T2"]["number"]), "Backlog")
        self.assertEqual(self._plain_lane(tasks["T3"]["number"]), "Backlog")
        self.assertEqual(self._plain_lane(tasks["T1"]["number"]), "Ready")
        self.assertEqual(self._plain_lane(tasks["T4"]["number"]), "Ready")
        self.fx("close", str(tasks["T1"]["number"]))
        self.fx("sync")
        self.assertEqual(self._plain_lane(tasks["T2"]["number"]), "Ready")

    def test_unknown_deps_keep_current_lane(self):
        tasks = self._without_sidecar()
        t2 = tasks["T2"]["number"]
        s = self.st()
        s["deps"] = []
        s["issues"][str(t2)]["body"] = ""
        opts = json.load(open(os.path.join(self.dir, ".factory/config.json")))["board"]["options"]
        s["items"][f"I_{t2}"]["option"] = opts["QA"]
        json.dump(s, open(self.state, "w"))
        self.fx("sync")
        self.assertEqual(self._plain_lane(t2), "QA")
        s = self.st()
        del s["items"][f"I_{t2}"]
        json.dump(s, open(self.state, "w"))
        self.fx("sync")
        self.assertEqual(self._plain_lane(t2), "Backlog")

    def _unknown(self, tasks):
        """Sidecar already gone. Wipe native links and the body row so blockers are unknown."""
        t2 = tasks["T2"]["number"]
        s = self.st()
        s["deps"] = []
        s["issues"][str(t2)]["body"] = ""
        json.dump(s, open(self.state, "w"))
        return t2

    def test_unknown_deps_closed_task_goes_done(self):
        tasks = self._without_sidecar()
        t2 = self._unknown(tasks)
        self.fx("close", str(t2))
        self.assertEqual(self._plain_lane(t2), "Done")

    def test_unknown_deps_claimed_task_goes_in_progress(self):
        tasks = self._without_sidecar()
        t2 = self._unknown(tasks)
        self.fx("claim", str(t2))
        self.assertEqual(self._plain_lane(t2), "In Progress")

    def test_unknown_deps_open_pr_goes_in_review(self):
        tasks = self._without_sidecar()
        t2 = self._unknown(tasks)
        self.patch_state(issue_prs={str(t2): [{"number": 77, "state": "OPEN", "isDraft": False}]},
                         files=[{"filename": "db/schema.sql", "patch": "@@ -0,0 +1 @@\n+a"}], threads=[],
                         closing=[t2])
        self.fx("sync")
        lane = self._plain_lane(t2)
        self.assertIn(lane, ("In Review", "QA"))
        self.assertNotIn(lane, ("Ready", "Backlog"))

    def test_sync_places_card_when_checks_unreadable(self):
        # the board only needs review and thread facts: one PR's unreadable checks (rate limit/auth)
        # must not abort the whole sync — phase_of must not read 'gh pr checks' at all
        tasks = self._without_sidecar()
        t2 = self._unknown(tasks)
        self.patch_state(checks_fail=True,
                         issue_prs={str(t2): [{"number": 77, "state": "OPEN", "isDraft": False}]},
                         files=[{"filename": "db/schema.sql", "patch": "@@ -0,0 +1 @@\n+a"}], threads=[],
                         closing=[t2])
        self.fx("sync")
        lane = self._plain_lane(t2)
        self.assertIn(lane, ("In Review", "QA"), lane)
        self.assertNotIn(lane, ("Ready", "Backlog"), lane)

    def test_body_blocked_by_row_with_crlf(self):
        tasks = self._without_sidecar()
        t2 = tasks["T2"]["number"]
        s = self.st()
        s["deps"] = []
        s["issues"][str(t2)]["body"] = s["issues"][str(t2)]["body"].replace("\n", "\r\n")
        opts = json.load(open(os.path.join(self.dir, ".factory/config.json")))["board"]["options"]
        s["items"][f"I_{t2}"]["option"] = opts["Ready"]  # already Backlog would not show a missed row
        json.dump(s, open(self.state, "w"))
        self.fx("sync")
        self.assertEqual(self._plain_lane(t2), "Backlog")


BOARD_OWNERS_WITHOUT_LOGIN = (None, False, 0, 5, "  ", ["acme"], "")


class BoardAuthTest(FxBase):
    def _hidden_board(self):
        self.fx("tasks", self.plan)
        self.board()
        self.patch_state(project_hidden=True, me="other-acct")
        return {k: v["number"] for k, v in self.side()["tasks"].items()}

    def test_falsy_board_values_keep_the_board_unconfigured(self):
        """Legacy empty board values keep sync, status, and settings suggest working."""
        for board in ({}, False, "", []):
            self.write(".factory/config.json", json.dumps({"board": board}))
            for args in (("sync", "5"), ("status",), ("settings", "suggest")):
                with self.subTest(board=board, args=args):
                    self._plain(5, state="CLOSED", labels=("factory", "in-progress"))
                    p = self.fx(*args, ok=None, env={"GH_REPO": ""})
                    self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                    self.assertEqual(p.stderr, "")
                    if args[0] == "settings":
                        self.assertEqual(p.stdout.strip(), "suggest: nothing")
                    else:
                        self.assertIn("board: not configured (run board-setup)", p.stdout)
                        self.assertNotIn("in-progress", self.st()["issues"]["5"]["labels"])

    def test_board_commands_accept_owner_values_without_logins(self):
        """An owner is only an account hint. Board access and writes use the project ID."""
        self.board()
        with open(os.path.join(self.dir, ".factory", "config.json")) as f:
            cfg = json.load(f)
        for owner in BOARD_OWNERS_WITHOUT_LOGIN:
            cfg["board"]["owner"] = owner
            self.write(".factory/config.json", json.dumps(cfg))
            for visible in (True, False):
                for args in (("sync", "5"), ("status",), ("claim", "5")):
                    with self.subTest(owner=owner, visible=visible, command=args[0]):
                        self._plain(5, labels=("factory",))
                        boards = ("PVT_1",) if visible else ()
                        self.patch_state(**account_state(active_repos=("acme/app",), active_boards=boards,
                                                         owner_boards=()), items={})
                        p = self.fx(*args, ok=None, env={"GH_REPO": "acme/app"})
                        output = p.stdout + p.stderr
                        self.assertEqual(p.returncode, 0 if visible or args[0] == "claim" else 3, output)
                        if visible:
                            self.assertNotIn("board not updated", output)
                            if args[0] == "claim":
                                self.assertEqual(self._plain_lane(5), "In Progress")
                        else:
                            self.assertEqual(output.count("not visible"), 1, output)
                            self.assertNotIn("Traceback", output)
                            self.assertNotIn("gh auth switch --user", output)
                            auth = [c for c in self.st()["calls"] if c[:2] == ["auth", "token"]]
                            self.assertEqual(auth, [["auth", "token", "--user", "acme", "--hostname", "github.com"]])

    def test_sync_exits_nonzero_and_names_account_when_project_unresolvable(self):
        self.board()
        self.patch_state(project_hidden=True, me="other-acct")
        before = self.st().get("lane_sets", [])
        p = self.fx("sync", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("not visible to gh account 'other-acct'", p.stderr)
        self.assertIn("gh auth switch --user acme", p.stderr)
        self.assertEqual(self.st().get("lane_sets", []), before)

    def test_unknown_account_when_user_lookup_fails(self):
        self.board()
        self.patch_state(project_hidden=True, me="other-acct", user_fail=True)
        p = self.fx("sync", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("gh account 'unknown'", p.stderr)

    def test_network_error_is_not_reported_as_visibility(self):
        self.board()
        self.patch_state(node_error=True)
        p = self.fx("sync", ok=None, env={"FX_RETRY_BASE": "0"})
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("cannot check project access", p.stderr)
        self.assertIn("API rate limit exceeded", p.stderr)
        self.assertNotIn("not visible to gh account", p.stderr)

    def test_auto_sync_warns_and_marks_dirty_on_auth_failure(self):
        nums = self._hidden_board()
        dirty = os.path.join(self.dir, ".factory/board-dirty.json")
        p = self.fx("claim", str(nums["T1"]))
        self.assertIn("⚠️ board not updated", p.stdout)
        self.assertIn(" — run fx sync after fixing", p.stdout)
        plan = self.side()["plan_issue"]["number"]  # claim moves the plan with the task
        self.assertEqual(json.load(open(dirty)), {"issues": sorted([nums[k] for k in ("T1", "T2", "T3")] + [plan])})
        p = self.fx("claim", str(nums["T4"]))
        self.assertIn("⚠️ board not updated", p.stdout)
        self.assertEqual(json.load(open(dirty)), {"issues": sorted(list(nums.values()) + [plan])})

    def test_next_sync_retries_and_clears_dirty(self):
        nums = self._hidden_board()
        for task in ("T1", "T4"):
            self.fx("claim", str(nums[task]))
        self.assertEqual(self._plain_lane(nums["T1"]), "Ready")
        self.patch_state(project_hidden=False)
        self.fx("sync", str(nums["T4"]))
        self.assertEqual(self._plain_lane(nums["T1"]), "In Progress")
        self.assertEqual(self._plain_lane(nums["T4"]), "In Progress")
        dirty = os.path.join(self.dir, ".factory/board-dirty.json")
        self.assertTrue(not os.path.exists(dirty) or json.load(open(dirty)) == {"issues": []})

    def test_auto_sync_warns_and_marks_dirty_on_network_failure(self):
        nums = self._hidden_board()
        self.patch_state(project_hidden=False, node_error=True, calls=[])
        p = self.fx("claim", str(nums["T1"]), env={"FX_RETRY_BASE": "0"})
        self.assertEqual(p.stdout.count("⚠️ board not updated: board: cannot check project access"), 1)
        self.assertEqual(p.stderr, "")
        calls = self.st()["calls"]
        self.assertEqual(calls.count(["api", "rate_limit"]), 1)
        self.assertEqual(sum(any("node(id:" in arg for arg in c) for c in calls), 1)
        self.assertIn("API rate limit exceeded; resets at 2027-01-15 08:00:00 UTC", p.stdout)
        self.assertNotIn("not visible to gh account", p.stdout)
        plan = self.side()["plan_issue"]["number"]  # claim moves the plan with the task
        with open(os.path.join(self.dir, ".factory/board-dirty.json")) as f:
            self.assertEqual(json.load(f), {"issues": sorted([nums[k] for k in ("T1", "T2", "T3")] + [plan])})

    def test_graphql_http_error_is_fx_error(self):
        self.board()
        self.patch_state(graphql_http_error=[401, "Bad credentials"])
        p = self.fx("sync", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("Bad credentials", p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        self.assertNotIn("Traceback", p.stdout)

    def test_auto_sync_survives_graphql_http_error(self):
        self.fx("tasks", self.plan)
        self.board()
        n = self.side()["tasks"]["T1"]["number"]
        self.patch_state(graphql_http_error=[401, "Bad credentials"])
        p = self.fx("claim", str(n))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("⚠️ board not updated", p.stdout)
        dirty = json.load(open(os.path.join(self.dir, ".factory/board-dirty.json")))
        self.assertIn(n, dirty["issues"])

    def test_corrupt_dirty_file_is_ignored(self):
        self.board()
        dirty = os.path.join(self.dir, ".factory/board-dirty.json")
        for corrupt in (b"nope", b"\xff\xfe\x00"):
            with self.subTest(corrupt=corrupt):
                with open(dirty, "wb") as f:
                    f.write(corrupt)
                self.fx("sync")
                if os.path.exists(dirty):
                    with open(dirty, encoding="utf-8") as f:
                        self.assertEqual(json.load(f), {"issues": []})


class ReleaseClaimTest(FxBase):
    """GitHub keeps labels when an issue closes, so fx takes the claim label off itself."""
    def _claimed(self, *keys):
        self.fx("tasks", self.plan)
        nums = [str(self.side()["tasks"][k]["number"]) for k in keys]
        self.fx("claim", *nums)
        return nums

    def _labels(self, n):
        return self.st()["issues"][n]["labels"]

    def _close_on_github(self, n):
        s = self.st()
        s["issues"][n]["state"] = "CLOSED"
        json.dump(s, open(self.state, "w"))

    def test_close_takes_only_the_claim_label_off(self):
        self.board()
        t1, t4 = self._claimed("T1", "T4")
        before = [l for l in self._labels(t1) if l != "in-progress"]
        self.fx("close", t1)
        self.assertEqual(self._labels(t1), before)
        self.assertIn("in-progress", self._labels(t4))

    def test_close_without_a_board_takes_the_claim_label_off(self):
        t1, t4 = self._claimed("T1", "T4")
        self.fx("close", t1)
        self.assertNotIn("in-progress", self._labels(t1))
        self.assertIn("in-progress", self._labels(t4))

    def test_sync_heals_an_issue_closed_outside_fx(self):
        self.board()
        t1, t4 = self._claimed("T1", "T4")
        self._close_on_github(t1)
        self.fx("sync")
        self.assertNotIn("in-progress", self._labels(t1))
        self.assertIn("in-progress", self._labels(t4))

    def test_sync_without_a_board_heals_an_issue_closed_outside_fx(self):
        t1, t4 = self._claimed("T1", "T4")
        self._close_on_github(t1)
        self.assertIn("board: not configured", self.fx("sync").stdout)
        self.assertNotIn("in-progress", self._labels(t1))
        self.assertIn("in-progress", self._labels(t4))

    def _merge(self, closed_by_github):
        t1, t4 = self._claimed("T1", "T4")
        self.patch_state(files=[{"filename": "docs/a.md", "patch": "@@ -0,0 +1 @@\n+a"}], closing=[int(t1)],
                         closes_on_merge=[int(t1)] if closed_by_github else [])
        self.assertIn("merged #77", self.fx("merge", "77").stdout)
        self.assertIn("in-progress", self._labels(t4))
        return t1

    def test_merge_without_a_board_takes_the_claim_label_off(self):
        self.assertNotIn("in-progress", self._labels(self._merge(True)))

    def test_merge_with_a_board_takes_the_claim_label_off(self):
        self.board()
        self.assertNotIn("in-progress", self._labels(self._merge(True)))

    def test_issue_github_closes_late_keeps_the_label_until_the_next_sync(self):
        self.board()
        t1 = self._merge(False)
        self.assertIn("in-progress", self._labels(t1))
        self._close_on_github(t1)
        self.fx("sync")
        self.assertNotIn("in-progress", self._labels(t1))

    def test_broken_board_does_not_keep_the_label(self):
        self.board()
        t1, = self._claimed("T1")
        cfg_path = os.path.join(self.dir, ".factory/config.json")
        with open(cfg_path) as f:
            cfg = json.load(f)
        cfg["board"]["options"] = {}
        with open(cfg_path, "w") as f:
            json.dump(cfg, f)
        self.assertIn("board not updated", self.fx("close", t1).stdout)
        self.assertNotIn("in-progress", self._labels(t1))

    def test_refused_label_delete_warns_and_the_close_still_succeeds(self):
        self.board()
        t1, t4 = self._claimed("T1", "T4")
        self.patch_state(label_delete_fail=[int(t1)])
        out = self.fx("close", t1, t4).stdout
        self.assertEqual(out.count(f"could not take in-progress off #{t1} (gh: Forbidden"), 1, out)
        self.assertNotIn("in-progress", self._labels(t4))
        self.assertEqual(self._plain_lane(t1), "Done")


class LifecycleTest(FxBase):
    """Spec, plan and the feature issue follow their tasks. The feature issue stays put until work starts."""

    def setUp(self):
        super().setUp()
        self._plain(500, labels=["feature"])
        self.fx("spec", "spec.md", "--from", "500")
        self.fx("tasks", self.plan, "--spec", "1")
        self.board()
        side = self.side()
        self.spec = side["spec"]
        self.plan_n = side["plan_issue"]["number"]
        self.tasks = {k: v["number"] for k, v in side["tasks"].items()}

    def _put(self, n, lane):
        opts = json.load(open(os.path.join(self.dir, ".factory/config.json")))["board"]["options"]
        s = self.st()
        s.setdefault("items", {})[f"I_{n}"] = {"id": f"ITEM_I_{n}", "option": opts[lane]}
        json.dump(s, open(self.state, "w"))

    def test_parent_without_card_stays_off_board_until_work_starts(self):
        self.assertIsNone(self._plain_lane(500))
        self.assertEqual(self._plain_lane(self.spec), "Ready")
        self.assertEqual(self._plain_lane(self.plan_n), "Ready")
        self._put(500, "Backlog")
        self.fx("sync")
        self.assertEqual(self._plain_lane(500), "Backlog")

    def test_parent_issue_moves_to_in_progress_when_first_task_starts(self):
        self.fx("claim", str(self.tasks["T1"]))
        for n in (500, self.spec, self.plan_n):
            self.assertEqual(self._plain_lane(n), "In Progress", n)

    def test_spec_and_plan_move_to_done_when_all_tasks_closed(self):
        self.fx("close", *[str(self.tasks[k]) for k in ("T1", "T2", "T3", "T4")])
        for n in (self.spec, self.plan_n, 500):
            self.assertEqual(self._plain_lane(n), "Done", n)
            self.assertEqual(self.st()["issues"][str(n)]["state"].upper(), "OPEN", n)

    def test_close_finished_flag_closes_spec_and_plan(self):
        cfg_path = os.path.join(self.dir, ".factory/config.json")
        cfg = json.load(open(cfg_path))
        cfg["board"]["close_finished"] = True
        json.dump(cfg, open(cfg_path, "w"))
        out = self.fx("close", *[str(self.tasks[k]) for k in ("T1", "T2", "T3", "T4")]).stdout
        issues = self.st()["issues"]
        for n in (self.spec, self.plan_n):
            self.assertEqual(issues[str(n)]["state"], "closed", n)
            self.assertEqual(issues[str(n)]["state_reason"], "completed", n)
        self.assertEqual(issues["500"]["state"].upper(), "OPEN")
        self.assertIn(f"closed #{self.spec}", out)
        self.assertIn(f"closed #{self.plan_n}", out)
        self.assertNotIn("closed #500", out)
        self.assertIn("(all tasks done)", out)

    def test_spec_with_two_plans_aggregates(self):
        second = "docs/superpowers/plans/2026-10-26-second.md"
        cut = (
            ',\n {"id": "T3", "title": "UI list", "priority": "P1", "size": "M", "depends_on": ["T1"], '
            '"files": ["ui/list.tsx", "api/inv.py"]},\n {"id": "T4", "title": "Export", "priority": "P3", '
            '"size": "S", "depends_on": [], "files": ["api/export.py"]}'
        )
        self.write(second, PLAN.replace(cut, ""))
        self.fx("tasks", second, "--spec", str(self.spec))
        side2 = json.load(open(os.path.join(self.dir, second.replace(".md", ".fx.json"))))
        self.assertEqual(sorted(side2["tasks"]), ["T1", "T2"])
        self.fx("close", *[str(self.tasks[k]) for k in ("T1", "T2", "T3", "T4")])
        self.assertEqual(self._plain_lane(self.plan_n), "Done")
        self.assertEqual(self._plain_lane(side2["plan_issue"]["number"]), "Ready")
        self.assertEqual(self._plain_lane(self.spec), "In Progress")
        self.fx("close", *[str(v["number"]) for v in side2["tasks"].values()])
        self.assertEqual(self._plain_lane(self.spec), "Done")

    def test_close_failure_does_not_abort_sync(self):
        cfg_path = os.path.join(self.dir, ".factory/config.json")
        cfg = json.load(open(cfg_path))
        cfg["board"]["close_finished"] = True
        json.dump(cfg, open(cfg_path, "w"))
        self.patch_state(close_fail=[self.spec])
        self.fx("close", *[str(self.tasks[k]) for k in ("T1", "T2", "T3", "T4")])
        p = self.fx("sync")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn(f"could not close #{self.spec}", p.stdout)
        reason = p.stdout.split(f"could not close #{self.spec} (", 1)[1].split(")", 1)[0]
        self.assertIn("Forbidden", reason)
        self.assertNotIn("documentation_url", reason)
        issues = self.st()["issues"]
        self.assertEqual(issues[str(self.plan_n)]["state"], "closed")
        self.assertEqual(issues[str(self.spec)]["state"].upper(), "OPEN")
        self.assertEqual(self._plain_lane(self.spec), "Done")
        self.assertEqual(self._plain_lane(self.plan_n), "Done")

    def test_consulted_tasks_skip_gate_reads(self):
        t1 = self.tasks["T1"]
        self.patch_state(issue_prs={str(t1): [{"number": 77, "state": "OPEN", "isDraft": False}]},
                         files=[{"filename": "db/schema.sql", "patch": "@@ -0,0 +1 @@\n+a"}], threads=[],
                         closing=[t1])
        before = len(self.st()["calls"])
        self.fx("claim", str(self.tasks["T4"]))
        new = self.st()["calls"][before:]

        def gate_call(call):
            text = " ".join(call)
            return (call[:3] == ["pr", "view", "77"] or "pulls/77/reviews" in text or "/status" in text)

        self.assertEqual([c for c in new if gate_call(c)], [])
        self.assertEqual(self._plain_lane(self.plan_n), "In Progress")


class GithubParentTest(FxBase):
    """A factory issue whose work sits in GitHub sub-issues, with no sidecar naming it as the parent."""

    def setUp(self):
        super().setUp()
        self._plain(600, labels=["factory"])
        for n in (601, 602):
            self._plain(n, labels=["factory"])
        self._link(600, 601, 602)
        self.board()

    def _link(self, parent, *kids):
        s = self.st()
        s.setdefault("subs", []).extend([parent, 1000 + k] for k in kids)
        with open(self.state, "w") as f:
            json.dump(s, f)

    def test_parent_follows_its_sub_issues_from_ready_to_done(self):
        self.assertEqual(self._plain_lane(600), "Ready")
        self.assertIn("#600→In Progress", self.fx("claim", "601").stdout)
        self.assertEqual(self._plain_lane(600), "In Progress")
        self.fx("close", "601")
        self.assertEqual(self._plain_lane(600), "In Progress")
        self.fx("close", "602")
        self.assertEqual(self._plain_lane(600), "Done")
        self.assertEqual(self.st()["issues"]["600"]["state"], "OPEN")

    def test_new_sub_issue_takes_a_done_parent_back_to_in_progress(self):
        self.fx("close", "601", "602")
        self._plain(603, labels=["factory"])
        self._link(600, 603)
        self.fx("sync")
        self.assertEqual(self._plain_lane(600), "In Progress")

    def test_grandparent_moves_too(self):
        self._plain(500, labels=["factory"])
        self._link(500, 600)
        self.fx("claim", "601")
        self.assertEqual(self._plain_lane(500), "In Progress")
        self.fx("close", "601", "602")
        self.assertEqual(self._plain_lane(500), "Done")

    def _feature(self, parent):
        self.fx("spec", "spec.md", "--from", str(parent))
        spec = next(n for n, i in self.st()["issues"].items() if "spec" in i["labels"])
        self.fx("tasks", self.plan, "--spec", spec)
        return spec, [str(t["number"]) for t in self.side()["tasks"].values()]

    def test_tasks_of_a_sidecar_move_the_parent_above_their_feature(self):
        spec, tasks = self._feature(601)
        self.fx("claim", tasks[0])
        self.assertEqual(self._plain_lane(601), "In Progress")
        self.assertEqual(self._plain_lane(600), "In Progress")
        self.fx("close", "602", *tasks)
        self.assertEqual(self._plain_lane(600), "Done")

    def test_partial_sync_reads_an_untargeted_middle_level(self):
        """600 -> 601, 602, 610 -> 611. The middle issue is finished; closing its siblings must finish 600."""
        for n in (610, 611):
            self._plain(n, labels=["factory"])
        self._link(600, 610)
        self._link(610, 611)
        self.fx("close", "611")
        self.assertEqual((self._plain_lane(610), self._plain_lane(600)), ("Done", "In Progress"))
        self.fx("close", "601", "602")
        self.assertEqual(self._plain_lane(600), "Done")
        self.assertIn("already in the right lane", self.fx("sync").stdout)

    def test_partial_sync_reads_the_tasks_of_an_untargeted_feature(self):
        spec, tasks = self._feature(601)
        self.fx("close", *tasks)
        self.assertEqual((self._plain_lane(601), self._plain_lane(600)), ("Done", "In Progress"))
        self.fx("close", "602")
        self.assertEqual(self._plain_lane(600), "Done")
        self.assertIn("already in the right lane", self.fx("sync").stdout)

    def test_extra_sub_issue_leaves_a_plan_and_a_blocked_task_where_they_were(self):
        spec, tasks = self._feature(601)
        plan = self.side()["plan_issue"]["number"]
        blocked = next(t["number"] for t in self.side()["tasks"].values() if t.get("depends_on"))
        self.assertEqual(self._plain_lane(blocked), "Backlog")
        for n, above in ((900, blocked), (901, plan)):
            self._plain(n, labels=["factory"])
            self._link(above, n)
        self.fx("sync", "900")
        self.assertEqual(self._plain_lane(blocked), "Backlog")
        self.fx("close", *tasks)
        self.assertEqual(self._plain_lane(plan), "Done")
        self.fx("claim", "901")
        self.assertEqual(self._plain_lane(plan), "Done")
        self.fx("sync")
        self.assertEqual(self._plain_lane(plan), "Done")

    def test_parent_without_the_factory_label_is_never_moved(self):
        self._plain(700, labels=["bug"])
        self._plain(701, labels=["factory"])
        self._link(700, 701)
        self.fx("claim", "701")
        self.fx("close", "701")
        self.fx("sync")
        self.assertIsNone(self._plain_lane(700))

    def test_naming_a_parent_without_the_label_keeps_the_plain_rule(self):
        """Its own card ignores the sub-issues, but a factory issue above it still sees them."""
        self._plain(500, labels=["factory"])
        self._plain(700, labels=["bug"])
        self._plain(701, labels=["factory"])
        self._link(500, 700)
        self._link(700, 701)
        self.fx("close", "701")
        self.fx("sync", "700", "500")
        self.assertEqual((self._plain_lane(700), self._plain_lane(500)), ("Ready", "Done"))
        self.fx("claim", "700")
        self.assertEqual(self._plain_lane(700), "In Progress")
        self.fx("unclaim", "700")
        self.assertEqual(self._plain_lane(700), "Ready")

    def test_parents_own_open_pr_decides_first(self):
        self.patch_state(issue_prs={"600": [{"number": 77, "state": "OPEN", "isDraft": False}]})
        self.fx("close", "601", "602")
        self.assertIn(self._plain_lane(600), ("In Review", "QA"))

    def test_open_sub_issue_in_another_repo_keeps_the_parent_out_of_done(self):
        self.patch_state(far_subs={"600": ["OPEN"]})
        self.fx("close", "601", "602")
        self.assertEqual(self._plain_lane(600), "In Progress")
        self.patch_state(far_subs={"600": ["CLOSED"]})
        self.fx("sync")
        self.assertEqual(self._plain_lane(600), "Done")


class StatusTest(FxBase):
    def _factory_with_pr(self, board=True):
        self.fx("tasks", self.plan)
        if board:
            self.board()
        self.patch_state(open_prs=[77], threads=[],
                         files=[{"filename": "api/x.py", "patch": "@@ -0,0 +1 @@\n+a"}])

    def test_status_command_runs_sync_ready_and_gates(self):
        self._factory_with_pr()
        p = self.fx("status")
        self.assertIn("board:", p.stdout)
        self.assertIn("batch 1", p.stdout)
        self.assertIn("gate #77:", p.stdout)

    def test_status_still_reports_when_sync_fails(self):
        self._factory_with_pr()
        self.patch_state(project_hidden=True)
        p = self.fx("status", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("batch 1", p.stdout)
        self.assertIn("gate #77:", p.stdout)
        self.assertIn("not visible to gh account", p.stderr)

    def test_status_gate_error_does_not_hide_other_prs(self):
        self._factory_with_pr()
        self.patch_state(open_prs=[77, 78], pr_view_fail=[77])
        p = self.fx("status")
        self.assertIn("gate #77: error", p.stdout)
        self.assertIn("gate #78:", p.stdout)

    def test_status_reports_when_pr_listing_fails(self):
        self._factory_with_pr()
        self.patch_state(pr_list_fail=True)
        p = self.fx("status")
        self.assertIn("prs: cannot list (", p.stdout)

    def test_status_ignores_open_prs_without_the_factory_label(self):
        self._factory_with_pr()
        self.patch_state(open_prs=[77, 78], open_pr_labels={"78": ["bug"]})
        p = self.fx("status")
        self.assertIn("gate #77:", p.stdout)
        self.assertNotIn("gate #78:", p.stdout)

    def test_status_without_board(self):
        self._factory_with_pr(board=False)
        p = self.fx("status")
        self.assertIn("board: not configured", p.stdout)
        self.assertIn("batch 1", p.stdout)


BRIEF_DIFF = ("diff --git a/api/export.py b/api/export.py\nnew file mode 100644\n"
              "@@ -0,0 +1,2 @@\n+def export():\n+    pass\n")


class BriefTest(FxBase):
    def _publish(self):
        self.fx("spec", "spec.md")
        self.fx("tasks", self.plan, "--spec", "1")
        return {k: v["number"] for k, v in self.side()["tasks"].items()}

    def test_role_prompt_path_layouts(self):
        """Role prompts resolve next to the running fx, never to some other install."""
        import importlib.machinery
        import importlib.util

        def load(fx_path):
            loader = importlib.machinery.SourceFileLoader("fx_layout_" + str(abs(hash(fx_path))), fx_path)
            mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
            loader.exec_module(mod)
            return mod

        plugin = load(FX)  # <plugin>/scripts/fx -> <plugin>/agents/
        self.assertEqual(plugin.role_prompt_path("implementer.md"),
                         os.path.join(ROOT, "agents", "implementer.md"))
        inst = os.path.join(self.dir, "inst")  # ~/.software-factory/fx -> ~/.software-factory/agents/
        os.makedirs(os.path.join(inst, "agents"))
        shutil.copyfile(FX, os.path.join(inst, "fx"))
        open(os.path.join(inst, "agents", "qa.md"), "w").write("# qa\n")
        self.assertEqual(load(os.path.join(inst, "fx")).role_prompt_path("qa.md"),
                         os.path.join(inst, "agents", "qa.md"))

    def test_brief_without_cases_catalog(self):
        n = self._publish()
        body = open(self.fx("brief", str(n["T2"]), "--role", "build").stdout.strip(), encoding="utf-8").read()
        self.assertNotIn("fx cases", body, "no catalog configured: no cases target")
        self.assertNotIn("blob/", body, "plan is read from the working tree, never a default-branch URL")
        self.assertIn(f"`{self.plan}` in your working tree", body)

    def test_brief_build(self):
        n = self._publish()
        cfg = os.path.join(self.dir, ".factory", "config.json")
        c = json.load(open(cfg)) if os.path.exists(cfg) else {}
        c["platform"] = "ios"  # catalog on: the brief names the cases target
        os.makedirs(os.path.dirname(cfg), exist_ok=True)
        json.dump(c, open(cfg, "w"))
        p = self.fx("brief", str(n["T2"]), "--role", "build")
        self.assertEqual(len(p.stdout.strip().splitlines()), 1, "brief prints only the output path")
        path = p.stdout.strip()
        self.assertTrue(path.endswith(f"briefs/build-{n['T2']}.md"), path)
        body = open(path, encoding="utf-8").read()
        self.assertIn("acme/app", body)
        self.assertIn(f"#{n['T2']}", body)
        self.assertIn(self.plan, body)
        self.assertIn("### Task 2", body)
        self.assertIn("Branch: the branch checked out in your working directory", body)
        self.assertIn("do not create or switch branches", body)
        self.assertNotIn("task/", body)
        self.assertIn(f"fx cases --for-task {n['T2']}", body)
        self.assertIn("Do not commit", body)
        self.assertIn(f"report-{n['T2']}.json", body)
        self.assertNotIn("Build the API.", body)

    def test_brief_review_uses_pr_head_branch(self):
        n = self._publish()
        self.patch_state(pr_numbers=[5], diffs={"5": BRIEF_DIFF},
                         pr_heads={"5": "feat/19-supervised-runs"})
        p = self.fx("brief", str(n["T4"]), "--role", "review", "--pr", "5", "--lens", "risk")
        body = open(p.stdout.strip(), encoding="utf-8").read()
        self.assertIn("Branch: feat/19-supervised-runs", body)
        self.assertNotIn("task/", body)

    def test_brief_unknown_pr(self):
        n = self._publish()
        self.patch_state(pr_numbers=[5], diffs={"5": BRIEF_DIFF})
        p = self.fx("brief", str(n["T4"]), "--role", "review", "--pr", "99", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("no pull requests found", p.stdout + p.stderr)

    def test_brief_address_uses_note(self):
        n = self._publish()
        self.patch_state(pr_numbers=[5], diffs={"5": BRIEF_DIFF},
                         pr_heads={"5": "feat/19-supervised-runs"})
        p = self.fx("brief", str(n["T1"]), "--role", "address", "--pr", "5")
        body = open(p.stdout.strip(), encoding="utf-8").read()
        self.assertIn(f"fx report {n['T1']} note --json", body)
        self.assertIn("decisions", body)
        self.assertNotIn("done --json", body)
        self.assertIn("Branch: feat/19-supervised-runs", body)

    def test_brief_review(self):
        n = self._publish()
        self.patch_state(pr_numbers=[5], diffs={"5": BRIEF_DIFF})
        p = self.fx("brief", str(n["T4"]), "--role", "review", "--pr", "5", "--lens", "risk")
        self.assertEqual(len(p.stdout.strip().splitlines()), 1, "brief prints only the output path")
        body = open(p.stdout.strip(), encoding="utf-8").read()
        self.assertIn("briefs/pr5.diff", body)
        diff_path = os.path.join(self.dir, ".factory", "runs", "briefs", "pr5.diff")
        self.assertTrue(os.path.isfile(diff_path))
        self.assertEqual(open(diff_path, encoding="utf-8").read(), BRIEF_DIFF)
        self.assertIn("risk", body)
        self.assertIn("Write only the findings JSON; edit nothing else", body)
        self.assertNotIn("read-only", body)
        self.assertIn("pr5-risk.json", body)
        self.assertNotIn("def export():", body)

    def test_brief_gates(self):
        n = self._publish()
        self.write(".factory/config.json", json.dumps({"gates": ["npm test"]}))
        p = self.fx("brief", str(n["T1"]), "--role", "build")
        self.assertIn("npm test", open(p.stdout.strip(), encoding="utf-8").read())
        os.remove(os.path.join(self.dir, ".factory", "config.json"))
        p = self.fx("brief", str(n["T1"]), "--role", "build")
        self.assertIn("the test commands in CLAUDE.md/AGENTS.md",
                      open(p.stdout.strip(), encoding="utf-8").read())

    def test_brief_review_checks_not_gates(self):
        """The review brief swaps the Gates line for a Checks rule; build keeps Gates."""
        n = self._publish()
        self.patch_state(pr_numbers=[5], diffs={"5": BRIEF_DIFF})
        p = self.fx("brief", str(n["T4"]), "--role", "review", "--pr", "5", "--lens", "risk")
        body = open(p.stdout.strip(), encoding="utf-8").read()
        self.assertNotIn("- Gates:", body)
        self.assertNotIn("test commands in CLAUDE.md", body)
        self.assertIn("- Checks: review by reading the diff and the code", body)
        self.assertIn("do NOT run the repo's test suite or the CLAUDE.md/AGENTS.md check list", body)
        self.assertIn("only the one test that covers it", body)
        p = self.fx("brief", str(n["T1"]), "--role", "build")
        self.assertIn("- Gates: run the test commands in CLAUDE.md/AGENTS.md",
                      open(p.stdout.strip(), encoding="utf-8").read())
        self.assertNotIn("- Checks:", open(p.stdout.strip(), encoding="utf-8").read())

    def test_brief_unknown_issue(self):
        p = self.fx("brief", "99", "--role", "build", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("#99 is not a factory task", p.stderr)

    def test_brief_review_default_path_includes_lens(self):
        """Two lenses on one PR must not share a default brief path (#89)."""
        n = self._publish()
        self.patch_state(pr_numbers=[5], diffs={"5": BRIEF_DIFF})
        p = self.fx("brief", str(n["T4"]), "--role", "review", "--pr", "5", "--lens", "risk")
        path = p.stdout.strip()
        self.assertTrue(path.endswith(f"briefs/review-5-risk.md"), path)
        p2 = self.fx("brief", str(n["T4"]), "--role", "review", "--pr", "5", "--lens", "correctness")
        self.assertTrue(p2.stdout.strip().endswith("briefs/review-5-correctness.md"))
        self.assertTrue(os.path.isfile(path), "the lens brief file still exists after the second lens")
        for f in (path, p2.stdout.strip()):  # each sidecar points at its own findings
            outs = json.load(open(os.path.splitext(f)[0] + ".outputs.json"))
            self.assertEqual(len(outs["outputs"]), 1)
            self.assertIn("-risk" if f == path else "-correctness", outs["outputs"][0])

    def test_brief_cd_build_outputs_in_worktree(self):
        """With --cd every named output lives inside the delegate's tree (#90)."""
        n = self._publish()
        out = os.path.realpath(os.path.join(self.dir, "wt"))
        p = self.fx("brief", str(n["T2"]), "--role", "build", "--cd", "wt")
        self.assertTrue(p.stdout.strip().endswith(f"briefs/build-{n['T2']}.md"), p.stdout)
        body = open(p.stdout.strip(), encoding="utf-8").read()
        report = os.path.join(out, ".factory", "runs", "briefs", f"report-{n['T2']}.json")
        self.assertIn(report, body)
        self.assertIn("runs/", open(os.path.join(out, ".factory", ".gitignore")).read())
        outs = json.load(open(os.path.splitext(p.stdout.strip())[0] + ".outputs.json"))
        self.assertEqual(outs["outputs"], [report])
        self.assertTrue(os.path.isdir(os.path.join(out, ".factory", "runs", "briefs")))
        self.assertFalse(os.path.exists(report), "the brief names it, the delegate writes it")

    def test_brief_cd_review_and_qa_outputs_in_worktree(self):
        n = self._publish()
        self.patch_state(pr_numbers=[5], diffs={"5": BRIEF_DIFF},
                         pr_heads={"5": "feat/5"})
        out = os.path.realpath(os.path.join(self.dir, "wt"))
        shared = os.path.join(self.dir, ".factory", "runs", "briefs")
        p = self.fx("brief", str(n["T4"]), "--role", "review", "--pr", "5", "--lens", "risk", "--cd", "wt")
        body = open(p.stdout.strip(), encoding="utf-8").read()
        self.assertIn(os.path.join(out, ".factory", "runs", "briefs", "pr5.diff"), body)
        self.assertIn(os.path.join(out, ".factory", "runs", "briefs", "pr5-risk.json"), body)
        self.assertTrue(os.path.isfile(os.path.join(out, ".factory", "runs", "briefs", "pr5.diff")))
        self.assertIn("runs/", open(os.path.join(out, ".factory", ".gitignore")).read())
        outs = json.load(open(os.path.splitext(p.stdout.strip())[0] + ".outputs.json"))
        self.assertEqual(outs["outputs"],
                         [os.path.join(out, ".factory", "runs", "briefs", "pr5-risk.json")])
        self.assertEqual(sorted(os.listdir(shared)),
                         sorted(["review-5-risk.md", "review-5-risk.outputs.json"]),
                         "only the brief itself lives in the shared runs dir")
        p = self.fx("brief", str(n["T4"]), "--role", "qa", "--pr", "5", "--cd", "wt")
        body = open(p.stdout.strip(), encoding="utf-8").read()
        self.assertIn(os.path.join(out, ".factory", "runs", "briefs", "qa5.results.json"), body)
        outs = json.load(open(os.path.splitext(p.stdout.strip())[0] + ".outputs.json"))
        self.assertEqual(outs["outputs"],
                         [os.path.join(out, ".factory", "runs", "briefs", "qa5.results.json")])

    def test_brief_without_cd_unchanged(self):
        n = self._publish()
        self.patch_state(pr_numbers=[5], diffs={"5": BRIEF_DIFF})
        p = self.fx("brief", str(n["T4"]), "--role", "review", "--pr", "5", "--lens", "all")
        body = open(p.stdout.strip(), encoding="utf-8").read()
        self.assertIn("briefs/pr5.diff", body)
        self.assertIn("briefs/pr5-all.json", body)


try:
    from test_runs import *
except ModuleNotFoundError as e:
    if e.name != "test_runs":
        raise
try:
    from test_run_guard import *
except ModuleNotFoundError as e:
    if e.name != "test_run_guard":
        raise
try:
    from test_install_agents import InstallAgentsTest  # so the qa-map runner and the full run reach it too
except ModuleNotFoundError as e:
    if e.name != "test_install_agents":
        raise
try:
    from test_factory_scope import FactoryScopeTest, HookScopeTest
except ModuleNotFoundError as e:
    if e.name != "test_factory_scope":
        raise
try:
    from test_push_rule import FxCallGuardTest, LandGuardTest, PushGuardTest, PushLookTest, PushReadTest
except ModuleNotFoundError as e:
    if e.name != "test_push_rule":
        raise


class RunBriefOutTest(RunsBase):
    """`fx run` warns when a sandboxed relay can't write an output the brief names (#90)."""

    def _outside(self, name="out1"):
        b = self.write("b.md", "# brief\n")
        opath = os.path.join(self.dir, ".factory", "runs", "briefs", f"{name}.json")
        with open(os.path.splitext(b)[0] + ".outputs.json", "w", encoding="utf-8") as f:
            json.dump({"outputs": [opath]}, f)
        os.makedirs(os.path.join(self.dir, "wt"))
        return opath

    def test_run_warns_codex_outside_cd(self):
        opath = self._outside()
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md", "--cd", "wt")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn(f"warning: {opath} is outside --cd", p.stdout)
        self.assertIn("use fx brief --cd", p.stdout)

    def test_run_warns_grok_outside_cd(self):
        opath = self._outside()
        p = self.start("a", "busy", "--via", "grok", "--brief", "b.md", "--cd", "wt")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn(f"warning: {opath} is outside --cd; grok sandboxes", p.stdout)

    def test_run_no_warning_opencode_outside_cd(self):
        opath = self._outside()
        p = self.start("a", "busy", "--via", "opencode", "--brief", "b.md", "--cd", "wt",
                       "--model", "ollama/x")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("outside --cd", p.stdout)

    def test_run_no_warning_inside_cd(self):
        b = self.write("b.md", "# brief\n")
        opath = os.path.join(self.dir, "wt", "res.json")
        with open(os.path.splitext(b)[0] + ".outputs.json", "w", encoding="utf-8") as f:
            json.dump({"outputs": [opath]}, f)
        os.makedirs(os.path.join(self.dir, "wt"))
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md", "--cd", "wt")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("outside --cd", p.stdout)


class WatchTest(RunsBase):
    """`fx watch`: live, human-readable view of delegated runs (issue #82)."""

    def start_busy(self, name="w1"):
        self.write("b.md", "# brief\n")
        p = self.start(name, "busy", "--via", "codex", "--brief", "b.md", "--cd", ".")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        rd = os.path.join(self.dir, ".factory", "runs", name)
        self.assertTrue(self.wait_file(os.path.join(rd, "events.jsonl")),
                                      "relay never wrote events.jsonl")
        return rd

    def start_quiet(self, name="w1"):
        """A run whose relay stays alive but stops writing after one event:
        file injections below can't interleave with relay writes."""
        self.write("b.md", "# brief\n")
        p = self.start(name, "limit", "--via", "codex", "--brief", "b.md", "--cd", ".")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        rd = os.path.join(self.dir, ".factory", "runs", name)
        self.assertTrue(self.wait_file(os.path.join(rd, "events.jsonl")),
                                      "relay never wrote events.jsonl")
        time.sleep(0.2)  # the error line is the last write; settle past it
        return rd

    def watch_env(self, extra=None):
        env = dict(self.base_env)
        env["FX_WATCH_POLL"] = "0.05"
        env.update(extra or {})
        return env

    def run_watch(self, *args, env=None, timeout=60):
        e = self.watch_env(env)
        return subprocess.run([sys.executable, FX, "watch", *args], cwd=self.dir,
                              capture_output=True, text=True, env=e, timeout=timeout)

    def run_watch_bg(self, *args, env=None):
        p = subprocess.Popen([sys.executable, FX, "watch", *args], cwd=self.dir,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, env=self.watch_env(env))
        sel = selectors.DefaultSelector()
        reg = sel.register(p.stdout, selectors.EVENT_READ)
        # (selector, stdout): reading must only happen when select() says the
        # pipe has bytes — that is exactly what block buffering fails.
        return p, (sel, reg.fileobj)

    def watch_readline(self, watcher, timeout):
        """One line of watch stdout when it has actually been flushed, or
        None after `timeout` seconds (block buffering keeps it back)."""
        sel, out = watcher
        if not sel.select(timeout):
            return None
        return out.readline()

    def watch_finish_like_waiter(self, rd, name="w1"):
        rec = self.run_record(name)
        rec.update({"state": "done", "verdict": "", "ended_at": time.time()})
        with open(os.path.join(rd, "run.json"), "w", encoding="utf-8") as f:
            json.dump(rec, f, indent=1, sort_keys=True)

    def watch_poll_fixture(self):
        mod = _load_fx_module("fx_watch_poll_mod")
        mod._factory_dir[:] = [os.path.join(self.dir, ".factory")]
        self.write(".factory/runs/w1/run.json", json.dumps({
            "name": "w1", "state": "running", "pid": 100, "pgids": [100],
            "pid_start": "t0", "started_at": time.time(), "probe_fails": 0,
        }))
        return mod, os.path.join(self.dir, ".factory", "runs", "w1")

    def test_run_prints_watch_line(self):
        self.write("b.md", "# brief\n")
        p = self.start("w1", "busy", "--via", "codex", "--brief", "b.md", "--cd", ".")
        self.assertIn(f"watch: python3 {os.path.abspath(FX)} watch w1", p.stdout)

    def test_watch_no_follow_prints_tail_with_prefixes(self):
        rd = self.start_busy()
        with open(os.path.join(rd, "events.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "progress", "message": "tail-marker-ev"}) + "\n")
        with open(os.path.join(rd, "relay.log"), "a", encoding="utf-8") as f:
            f.write("tail-marker-log\n")
        p = self.run_watch("w1", "--no-follow")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("[w1] progress: tail-marker-ev", p.stdout)
        self.assertIn("[w1] tail-marker-log", p.stdout)

    def test_watch_snapshot_shows_last_twenty_complete_lines_without_blank_sentinel(self):
        # PR #86: empty/one/20/21 complete lines, with or without a partial
        # trailing line; neither EOF sentinel nor partial line uses a slot.
        self.write(".factory/runs/w1/run.json", json.dumps({"name": "w1", "state": "done"}))
        for count in (0, 1, 20, 21):
            for partial in (False, True):
                with self.subTest(count=count, partial=partial):
                    events = "".join(json.dumps({"type": "progress", "message": f"event-{i}"})
                                     + "\n" for i in range(count))
                    logs = "".join(f"log-{i}\n" for i in range(count))
                    self.write(".factory/runs/w1/events.jsonl", events + (
                        '{"type":"progress","message":"unfinished' if partial else ""))
                    self.write(".factory/runs/w1/relay.log", logs + ("unfinished" if partial else ""))
                    p = self.run_watch("w1", "--no-follow")
                    self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                    expected = [f"[w1] progress: event-{i}" for i in range(max(0, count - 20), count)]
                    expected += [f"[w1] log-{i}" for i in range(max(0, count - 20), count)]
                    self.assertEqual(p.stdout.splitlines(), expected)

    def test_watch_follow_prints_appended_lines_and_ends_when_waiter_records_done(self):
        """A waiter (fx wait/fx kill) writing a terminal run.json still end a
        follow; actual delegate exits are covered without a waiter below."""
        rd = self.start_busy()
        proc = subprocess.Popen([sys.executable, FX, "watch", "w1"], cwd=self.dir,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, env=self.watch_env())
        try:
            time.sleep(1.0)  # let the watch print its tail and settle into follow
            with open(os.path.join(rd, "events.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps({"type": "progress", "message": "follow-marker-ev"}) + "\n")
            with open(os.path.join(rd, "relay.log"), "a", encoding="utf-8") as f:
                f.write("follow-marker-log\n")
            rec = self.run_record("w1")
            rec.update({"state": "done", "verdict": "", "ended_at": time.time()})
            with open(os.path.join(rd, "run.json"), "w", encoding="utf-8") as f:
                json.dump(rec, f, indent=1, sort_keys=True)
            out, _ = proc.communicate(timeout=20)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("[w1] progress: follow-marker-ev", out)
        self.assertIn("[w1] follow-marker-log", out)
        self.assertIn("[w1] ended: done", out)

    def test_watch_follow_ends_on_delegate_exit_without_waiter(self):
        # The fake relay writes result.json ~0.6 s in, then exits ~5 s in;
        # nothing ever updates run.json — watch must print ended and exit.
        self.write("b.md", "# brief\n")
        p = self.start("w1", "done", "--via", "codex", "--brief", "b.md", "--cd", ".")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        rd = os.path.join(self.dir, ".factory", "runs", "w1")
        self.assertTrue(self.wait_file(os.path.join(rd, "events.jsonl")),
                        "relay never wrote events.jsonl")
        with open(os.path.join(rd, "run.json"), "rb") as f:
            before = f.read()
        proc, sel = self.run_watch_bg("w1")
        try:
            out, _ = proc.communicate(timeout=30)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("[w1] ended: done", out)
        # read-only completion: watch never wrote the record (byte-identical,
        # including the pgids pruned by a completion check) or killed
        with open(os.path.join(rd, "run.json"), "rb") as f:
            self.assertEqual(f.read(), before)
        self.assertEqual(self.run_record("w1")["state"], "running")

    def test_watch_follow_reports_dead_without_result(self):
        self.write("b.md", "# brief\n")
        p = self.start("w1", "dead", "--via", "codex", "--brief", "b.md", "--cd", ".")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue(self.wait_file(os.path.join(
            self.dir, ".factory", "runs", "w1", "events.jsonl")))
        proc, sel = self.run_watch_bg("w1")
        try:
            out, _ = proc.communicate(timeout=20)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("[w1] ended: dead (exited without result.json)", out)
        self.assertEqual(self.run_record("w1")["state"], "running")

    def test_watch_exited_timeout_and_usage_limit_end_without_waiter(self):
        # PR #86: these outcomes used to follow forever after relay exit.
        # An empty ps snapshot models the confirmed exit without requiring
        # permission to inspect unrelated processes in the sandbox.
        ps = self.write("bin/empty-ps", "#!/bin/sh\nexit 0\n")
        os.chmod(ps, 0o755)
        outcomes = [
            ({"status": "timeout", "error": "timed out"}, None, "timeout"),
            ({"status": "failed", "error": "usage limit reached"}, None, "limit"),
            (None, {"type": "error", "message": "usage limit reached"}, "limit"),
        ]
        relay_script = (
            "import json, pathlib, sys\n"
            "for filename, payload in zip(('result.json', 'events.jsonl'), sys.argv[1:]):\n"
            "    if payload != 'null':\n"
            "        pathlib.Path(filename).write_text(payload + '\\n', encoding='utf-8')\n"
            "sys.exit(1)\n"
        )
        for i, (result, event, expected) in enumerate(outcomes):
            name = f"w{i}"
            with self.subTest(outcome=expected, result=result):
                rd = os.path.join(self.dir, ".factory", "runs", name)
                os.makedirs(rd)
                with subprocess.Popen([sys.executable, "-c", relay_script,
                                       json.dumps(result), json.dumps(event)], cwd=rd) as relay:
                    self.assertEqual(relay.wait(timeout=5), 1)
                record = self.write(f".factory/runs/{name}/run.json", json.dumps({
                    "name": name, "state": "running", "pid": relay.pid,
                    "pgid": relay.pid, "pgids": [relay.pid], "pid_start": "exited",
                    "started_at": time.time(), "timeout_s": 5400, "probe_fails": 0,
                }))
                with open(record, "rb") as f:
                    before = f.read()
                p = self.run_watch(name, env={"FX_PS": ps}, timeout=2)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertIn(f"[{name}] ended: {expected}", p.stdout)
                with open(record, "rb") as f:
                    self.assertEqual(f.read(), before)

    def test_watch_timeout_and_limit_keep_following_live_or_unknown_trees(self):
        mod, rd = self.watch_poll_fixture()
        for status, error in (("timeout", "timed out"), ("failed", "usage limit reached")):
            for table in (None, [(100, 1, 100, "S")]):
                with self.subTest(status=status, tree=table):
                    self.write(".factory/runs/w1/result.json", json.dumps({
                        "status": status, "error": error,
                    }))
                    with open(os.path.join(rd, "run.json"), "rb") as f:
                        before = f.read()
                    out = io.StringIO()
                    with mock.patch.object(mod, "process_table", return_value=table), \
                         mock.patch.object(mod, "pid_start", return_value="t0"), \
                         mock.patch.object(mod.time, "sleep", side_effect=[None, KeyboardInterrupt]), \
                         contextlib.redirect_stdout(out):
                        code = mod.cmd_watch(argparse.Namespace(names=["w1"], no_follow=False))
                    self.assertEqual(code, 0)
                    self.assertNotIn("ended:", out.getvalue())
                    with open(os.path.join(rd, "run.json"), "rb") as f:
                        self.assertEqual(f.read(), before)

    def test_watch_drains_output_appended_during_completion_check(self):
        mod, rd = self.watch_poll_fixture()
        self.write(".factory/runs/w1/result.json", json.dumps({"status": "completed"}))
        self.write(".factory/runs/w1/events.jsonl", json.dumps({
            "type": "progress", "message": "initial-event",
        }) + "\n")
        self.write(".factory/runs/w1/relay.log", "initial-log\n")

        def exiting_process_table():
            # PR #86: the relay finishes between reading output and checking ps.
            with open(os.path.join(rd, "events.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps({"type": "progress", "message": "FINAL-EVENT"}) + "\n")
            with open(os.path.join(rd, "relay.log"), "a", encoding="utf-8") as f:
                f.write("FINAL-LOG\n")
            return []

        out = io.StringIO()
        with open(os.path.join(rd, "run.json"), "rb") as f:
            before = f.read()
        with mock.patch.object(mod, "process_table", side_effect=exiting_process_table), \
             mock.patch.object(mod.time, "sleep", side_effect=[None, KeyboardInterrupt]), \
             contextlib.redirect_stdout(out):
            code = mod.cmd_watch(argparse.Namespace(names=["w1"], no_follow=False))
        self.assertEqual(code, 0)
        lines = out.getvalue().splitlines()
        self.assertEqual(lines[-3:], ["[w1] progress: FINAL-EVENT", "[w1] FINAL-LOG",
                                     "[w1] ended: done"])
        self.assertEqual(lines.count("[w1] progress: FINAL-EVENT"), 1)
        self.assertEqual(lines.count("[w1] FINAL-LOG"), 1)
        with open(os.path.join(rd, "run.json"), "rb") as f:
            self.assertEqual(f.read(), before)

    def test_watch_follow_keeps_partial_line_beyond_the_tail(self):
        rd = self.start_quiet()
        with open(os.path.join(rd, "events.jsonl"), "ab") as f:
            f.write(b'{"type": "progress", "mess')
        proc, sel = self.run_watch_bg("w1")
        try:
            time.sleep(1.0)  # tail printed and the follow cursor set
            with open(os.path.join(rd, "events.jsonl"), "ab") as f:
                f.write(b'age": "partial-marker"}\n')
            time.sleep(0.3)  # let the follow poll display the completed line
            self.watch_finish_like_waiter(rd)
            out, _ = proc.communicate(timeout=20)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("[w1] progress: partial-marker", out)

    def test_watch_follow_splits_multibyte_in_progress_without_replacement(self):
        # Arabic event appended across the poll boundary, cut inside a
        # character: held-back bytes must stay bytes until the line completes.
        rd = self.start_quiet()
        prefix = '{"type": "progress", "message": "مرحبا'
        pb = prefix.encode("utf-8")
        with open(os.path.join(rd, "events.jsonl"), "ab") as f:
            f.write(pb[:-1])
        proc, sel = self.run_watch_bg("w1")
        try:
            time.sleep(1.0)
            with open(os.path.join(rd, "events.jsonl"), "ab") as f:
                f.write(pb[-1:] + b' world"}\n')
            time.sleep(0.3)  # let the follow poll display the completed line
            self.watch_finish_like_waiter(rd)
            out, _ = proc.communicate(timeout=20)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertEqual(proc.returncode, 0, out)
        self.assertNotIn("\N{REPLACEMENT CHARACTER}", out)
        self.assertIn("[w1] progress: مرحبا world", out)

    def test_watch_flushes_live_lines_over_a_pipe(self):
        rd = self.start_busy()
        proc, watcher = self.run_watch_bg("w1")
        try:
            self.assertIsNotNone(self.watch_readline(watcher, 20),
                                 "watch never flushed its initial tail")
            with open(os.path.join(rd, "events.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps({"type": "progress", "message": "flush-marker"})
                        + "\n")
            deadline = time.time() + 5  # skip busy-relay lines, never blocks
            line = self.watch_readline(watcher, 5)
            while line is not None and "flush-marker" not in line:
                if time.time() > deadline:
                    line = None
                    break
                line = self.watch_readline(watcher, 5)
            self.assertIsNotNone(line, "watch is block-buffered over a pipe")
            self.assertIn("flush-marker", line)
            self.watch_finish_like_waiter(rd)
            out, _ = proc.communicate(timeout=20)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertEqual(proc.returncode, 0, out)

    def test_watch_poll_non_finite_follows_the_default(self):
        for bad in ("nan", "inf"):
            with self.subTest(FX_WATCH_POLL=bad):
                rd = self.start_busy()
                proc, sel = self.run_watch_bg("w1", env={"FX_WATCH_POLL": bad})
                try:
                    time.sleep(1.0)  # settle into follow: the first sleep hits bad
                    self.watch_finish_like_waiter(rd)
                    out, _ = proc.communicate(timeout=20)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.communicate()
                self.assertEqual(proc.returncode, 0, out)
                self.assertIn("[w1] ended: done", out)

    def test_watch_strips_control_sequences(self):
        rd = self.start_quiet()
        with open(os.path.join(rd, "events.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "progress",
                                "message": "\x1b[31mred-marker\x1b[0m"}) + "\n")
        p = self.run_watch("w1", "--no-follow")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("[w1] progress: red-marker", p.stdout)
        self.assertNotIn("\x1b", p.stdout)

    def test_watch_ctrl_c_exits_cleanly(self):
        rd = self.start_busy()
        proc, sel = self.run_watch_bg("w1")
        try:
            time.sleep(0.7)  # inside tail printing or the follow loop
            proc.send_signal(signal.SIGINT)
            out, err = proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertEqual(proc.returncode, 0, out + err)
        self.assertNotIn("Traceback", err)

    def test_watch_completion_check_never_writes_run_json(self):
        # evaluate(persist=False) must be genuinely read-only: run_tree's pgid
        # learning (a live tree gaining a new process group) writes nothing.
        mod = _load_fx_module("fx_watch_ro_mod")
        mod._factory_dir[:] = [os.path.join(self.dir, ".factory")]
        os.makedirs(os.path.join(self.dir, ".factory", "runs", "w1"))
        now = time.time()
        mod.save_run({"name": "w1", "via": "codex", "model": None,
                      "state": "running", "pid": 100, "pgid": 100,
                      "pid_start": "t0", "started_at": now, "timeout_s": 5400,
                      "stall_s": 900, "endpoint": None, "probe_fails": 0,
                      "verdict": "", "ended_at": None, "limit_until": None,
                      "pgids": [100]})
        mod.process_table = lambda: [(100, 1, 100, "S"), (200, 100, 20000, "S")]
        mod.pid_start = lambda pid: "t0"
        with open(os.path.join(self.dir, ".factory", "runs", "w1", "run.json"),
                  "rb") as f:
            before = f.read()
        state, verdict = mod.evaluate(mod.load_run("w1"), time.time(),
                                      persist=False, skip_progress=True)
        self.assertEqual((state, verdict), ("running", ""))
        with open(os.path.join(self.dir, ".factory", "runs", "w1", "run.json"),
                  "rb") as f:
            self.assertEqual(f.read(), before)

    def test_watch_unknown_name(self):
        p = self.run_watch("nosuch", "--no-follow")
        self.assertEqual(p.returncode, 2)
        self.assertIn("fx error: no run 'nosuch'", p.stderr)

    def test_watch_leaves_wait_fingerprint_untouched(self):
        mod = _load_fx_module("fx_watch_mod")
        subprocess.run(["git", "config", "user.email", "t@t"], cwd=self.dir, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=self.dir, check=True)
        self.write("b.md", "# brief\n")
        subprocess.run(["git", "add", "-A"], cwd=self.dir, check=True)
        subprocess.run(["git", "commit", "-qm", "seed"], cwd=self.dir, check=True)
        p = self.start("w1", "silent", "--via", "codex", "--brief", "b.md", "--cd", ".")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        rd = os.path.join(self.dir, ".factory", "runs", "w1")
        self.assertTrue(self.wait_file(os.path.join(rd, "relay.pid")),
                                      "relay never wrote relay.pid")
        rec = self.run_record("w1")
        before_fp = mod.progress_fingerprint(rec)
        self.assertIsNotNone(before_fp)
        with open(os.path.join(rd, "run.json"), "rb") as f:
            before_rec = f.read()
        p = self.run_watch("w1", "--no-follow")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        with open(os.path.join(rd, "run.json"), "rb") as f:
            self.assertEqual(f.read(), before_rec)
        self.assertEqual(mod.progress_fingerprint(self.run_record("w1")), before_fp)


class NextSkillTextTest(unittest.TestCase):
    def read(self, stage):
        return open(os.path.join(ROOT, "skills", stage, "SKILL.md"), encoding="utf-8").read()

    def test_stages_follow_fx_next(self):
        for stage in ("build", "review", "address", "qa", "merge", "factory"):
            self.assertIn("scripts/fx next", self.read(stage), stage)

    def test_address_no_longer_reruns_qa_after_every_fix(self):
        self.assertNotIn("Every fix commit invalidates the last QA run", self.read("address"))

    def test_skills_follow_lanes(self):
        factory = self.read("factory")
        self.assertIn("fx intake", factory)
        self.assertIn("ask-owner", factory)
        review = self.read("review")
        self.assertIn("fan-out from the", review)
        self.assertNotIn("≤150 changed lines", review)
        self.assertIn("--issue", self.read("tasks"))
        self.assertIn("lane", self.read("spec"))
        self.assertIn("lane", self.read("qa"))

    def test_factory_commit_limit_asks_owner_to_squash_or_split(self):
        """The factory's commit-limit guidance directs the owner to shrink the PR."""
        row = next(line for line in self.read("factory").splitlines() if "what's next for a PR" in line)
        advice = row.split("ask-owner →", 1)[1].split(" · ", 1)[0]
        for phrase in ("commit limit", "squash or split", "without extending"):
            self.assertIn(phrase, advice)

    def test_qa_skill_names_qa_scope(self):
        text = self.read("qa")
        for needle in ("fx qa-scope", '"scope"', "delta from"):
            self.assertIn(needle, text)
        self.assertIn("fx qa-scope", self.read("factory"))

    def test_qa_dispatch_hands_agents_the_scope(self):
        # the radius must reach the agents that run the tests: step 4 passes the run line, tests and groups
        text = self.read("qa")
        step4 = next(line for line in text.splitlines() if line.startswith("4. Dispatch"))
        for needle in ("`run:`", "tests", "groups", "scope#"):
            self.assertIn(needle, step4)
        self.assertIn("is always run", step4)  # review PR #61: never a PASS that ran nothing
        self.assertIn("acceptance group", step4)
        agent = open(os.path.join(ROOT, "agents", "qa.md"), encoding="utf-8").read()
        self.assertIn("run exactly that command", agent)

    def test_rerun_rule_matches_fx_next(self):
        # with a qa-map a re-run is the failed checks + the radius (what fx next prints), not "failed groups + smoke"
        for stage in ("qa", "factory"):
            text = self.read(stage)
            self.assertIn("failed checks + the radius", text, stage)
            for line in text.splitlines():
                if "failed groups + one smoke e2e" in line:
                    self.assertIn("without a", line, stage)

    def test_router_rule_qa_only_when_next_says_qa(self):
        self.assertIn("QA runs only when `fx next` says `qa`", self.read("factory"))

    def test_wave_and_plan_tasks_start_from_the_integration_branch(self):
        """Cases, build, fleet lane and implementer give a task one starting point: origin's integration branch."""
        cases = next(line for line in self.read("cases").splitlines() if "`cases/<N>-<slug>`" in line)
        self.assertIn("from `origin/<integration>` when the prompt names an integration branch, "
                      "otherwise from `origin/<default>`", cases)
        for role, branch in (("case-writer", "cases"), ("implementer", "task")):
            with open(os.path.join(ROOT, "agents", role + ".md"), encoding="utf-8") as f:
                prompt = f.read()
            for base in ("integration", "default"):
                self.assertIn(f"`git switch -c {branch}/<N>-<slug> origin/<{base} branch>`", prompt)
            if role == "case-writer":  # a second run continues the pushed branch, an open PR's fix goes to its head
                self.assertIn("If that branch already exists on origin, start there: "
                              "`git switch --detach origin/<branch>`", prompt)
                self.assertIn("or to the PR's head branch if the prompt names one", prompt)
                self.assertIn("`git push origin HEAD:refs/heads/<branch>`", prompt)
        self.assertIn("If `task/<N>-<slug>` already exists on origin, it starts there instead", cases)
        reason = next(line for line in self.read("cases").splitlines() if "missing or stale cases" in line)
        self.assertIn("name the PR's head branch in the prompt as the branch to push to", reason)
        build = self.read("build")
        step2 = build.split("## Wave and plan mode", 1)[1].split("\n2. ", 1)[1].split("\n3. ", 1)[0]
        for phrase in ("Name the integration branch in the cases stage's prompt and in the implementer's",
                       "Don't create a local `task/<N>-<slug>` yourself", "`git worktree list`",
                       "`git worktree prune` and `git worktree add <dir> task/<N>-<slug>`"):
            self.assertIn(phrase, step2)
        step4 = build.split("## Wave and plan mode", 1)[1].split("\n4. ", 1)[1].split("\n5. ", 1)[0]
        # names the branch: the fleet lane's fresh branch has the integration branch as its upstream
        self.assertIn("run `git pull --ff-only origin task/<N>-<slug>` in the task worktree, "
                      "then repeat both checks on the new commit", step4)
        fleet = next(line for line in build.splitlines() if line.startswith("**Fleet lanes**"))
        self.assertIn("`git worktree add -b task/<N>-<slug> <dir> origin/<default>` "
                      "(`origin/<integration>` in wave and plan mode)", fleet)

    def test_review_skill_explains_exit_1_from_review_post(self):
        text = self.read("review")
        self.assertIn("Exit 1 from `fx review-post` means some findings could not be posted as threads: "
                      "re-run it once (it skips threads that already exist); if it still fails, tell the "
                      "owner and list those findings.", text)

    def test_skills_rerun_wait_with_all_names_still_running(self):
        # A multi-run wait exits 7/8 while siblings may still be running: the
        # rerun must wait on ALL names, after reading every digest line fx
        # printed in the same poll (stalled/limit/NOT-killed siblings).
        for stage in ("build", "review", "qa", "address", "factory"):
            self.assertIn("all names still running", self.read(stage), stage)

    def test_setup_skill_step7_commits_config_and_workflows(self):
        text = self.read("setup")
        step7 = text.split("\n7. ", 1)[1]
        last = step7.strip().splitlines()[-1]
        self.assertIn("Commit `.factory/config.json`", last)
        self.assertIn("workflow edits", last)


class ReadCacheTest(FxBase):
    QA = "fff0000aaa1111"
    MERGE = "mmm0000aaa1111"
    BASE_C = "bbb2222ccc3333"
    Q_GRAPHQL_ISSUE = 'query($o:String!,$r:String!){repository(owner:$o,name:$r){i5:issue(number:5){body}}}'

    @classmethod
    def setUpClass(cls):
        import importlib.machinery
        import importlib.util
        os.environ["FX_GH"] = FAKE
        os.environ.setdefault("FX_WRITE_DELAY", "0")
        os.environ.setdefault("FX_CLOSE_WAIT", "0")
        loader = importlib.machinery.SourceFileLoader("fx_cache_test_mod", FX)
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(mod)
        cls.mod = mod

    def _is_write(self, call):
        """The read/write split fx uses (fail closed): gh api without -X or with
        -X GET is a read UNLESS parameters are added (payload/--input/-f/-F/
        --raw-field, which gh defaults to POST); GraphQL documents not clearly
        starting with `query`/`{` are writes; gh pr view|checks|list|diff,
        issue list|view, repo view are reads."""
        if not call:
            return True
        if call[0] == "api":
            if call[1] == "graphql":
                q = next((a[6:] for a in call if a.startswith("query=")), "")
                return not self.mod._gql_is_read(q)
            if any(s.startswith(("-f", "-F", "--field", "--raw-field", "--input")) for s in call[1:]):
                return True
            if "-X" in call:
                return call[call.index("-X") + 1] in ("POST", "PATCH", "PUT", "DELETE")
            return False
        if call[:2] in (["pr", "view"], ["pr", "checks"], ["pr", "list"], ["pr", "diff"],
                        ["issue", "list"], ["issue", "view"], ["repo", "view"]):
            return False
        return True

    def _assert_no_repeated_reads(self):
        seg = []
        for c in self.st()["calls"]:
            c = list(c)
            if self._is_write(c):
                seg = []
            else:
                self.assertNotIn(c, seg, f"identical read sent twice with no write between: {c}")
                seg.append(c)

    def _reset_calls(self):
        self.patch_state(calls=[])

    def _threads(self, *resolved):
        return [{"id": f"PRRT_{i}", "isResolved": r, "isOutdated": False, "path": "a.py", "line": 3,
                 "comments": {"nodes": [{"body": "**[major] Bug** text", "author": {"login": "bot"}}]}}
                for i, r in enumerate(resolved)]

    def _populated(self):
        self.fx("tasks", self.plan)
        n1 = self.side()["tasks"]["T1"]["number"]
        self.board()
        self.patch_state(open_prs=[77], threads=[], closing=[n1],
                         files=[{"filename": "api/x.py", "patch": "@@ -0,0 +1 @@\n+a"}])
        open(os.path.join(self.dir, "f.json"), "w").write('{"summary":"ok","findings":[]}')
        qa = {"sha": self.QA, "summary": "all green", "env": "sim",
              "checks": [{"name": "login flow", "kind": "e2e", "status": "pass"}]}
        open(os.path.join(self.dir, "qa.json"), "w").write(json.dumps(qa))
        return n1

    def _write_catalog(self):
        os.makedirs(os.path.join(self.dir, "use-cases"), exist_ok=True)
        os.makedirs(os.path.join(self.dir, "qa/test-cases/UC-012"), exist_ok=True)
        open(os.path.join(self.dir, "use-cases/UC-012-subscribe.md"), "w").write(
            "---\nid: UC-012\ntitle: Subscribe to premium\narea: monetization\nstatus: active\n"
            "platforms: [ios, android]\nspecs: [specs/premium.md]\n---\nGoal: a free user unlocks premium.\n"
            "Acceptance:\n- AC1 premium unlocks within 5 s\n- AC2 ads disappear for premium users\n")
        open(os.path.join(self.dir, "qa/test-cases/UC-012/TC-ios-012-01.md"), "w").write(
            "---\nid: TC-ios-012-01\nverifies: [UC-012.AC1, UC-012.AC2]\nplatform: ios\ntype: e2e\n"
            "priority: P1\nautomation: .maestro/subscribe.yaml\nstatus: active\nknown-failing: null\n---\n"
            "Pre: free account\n1. Open Premium\n2. Tap Monthly\n")

    def _remove_catalog(self):
        import shutil
        shutil.rmtree(os.path.join(self.dir, "use-cases"), ignore_errors=True)
        shutil.rmtree(os.path.join(self.dir, "qa"), ignore_errors=True)

    def _mod_ready(self):
        """Point the loaded fx module at this test's fake gh and reset its caches; returns the old cwd."""
        mod = self.mod
        os.environ["FAKE_GH_STATE"] = self.state
        self.old_cwd = os.getcwd()
        os.chdir(self.dir)
        mod._factory_dir[:] = []
        mod._repo_cache.clear()
        mod._board_access_ok.clear()
        mod._cache_clear()
        return self.old_cwd

    def _issue_gets(self, n):
        return [c for c in self.st()["calls"] if c[:2] == ["api", f"repos/acme/app/issues/{n}"]
                and "-X" not in c]

    def _gql_reads(self):
        return [c for c in self.st()["calls"] if c[:2] == ["api", "graphql"]
                and self.mod._gql_is_read(
                    next(a for a in c if a.startswith("query="))[6:])]

    def _repo_views(self):
        return [c for c in self.st()["calls"] if c[:2] == ["repo", "view"]]

    def _pr_views(self):
        return [c for c in self.st()["calls"] if c[:2] == ["pr", "view"] and "mergeable" in " ".join(c)]

    def test_no_repeated_reads(self):
        self._populated()
        self._write_catalog()
        # review first: the rule-8/QA-missing path re-reads commits, comments and statuses
        self._reset_calls()
        self.fx("review-post", "77", "f.json")
        self._assert_no_repeated_reads()
        self._reset_calls()
        self.fx("gate", "77", ok=None)
        self._assert_no_repeated_reads()
        self._reset_calls()
        self.fx("next", "77")
        self._assert_no_repeated_reads()
        self._reset_calls()
        self.fx("qa-post", "77", "qa.json")
        self._assert_no_repeated_reads()
        self._reset_calls()
        self.fx("sync")
        self._assert_no_repeated_reads()
        self._reset_calls()
        self.fx("status")
        self._assert_no_repeated_reads()
        # qa-carry and merge run without the catalog (the carry binds no per-case results here)
        self._remove_catalog()
        # qa-carry: review + QA pass already posted above; land a clean merge from the base
        commits = [{"oid": "abc1234def5678", "messageHeadline": "feat"},
                   {"oid": self.QA, "messageHeadline": "fix"},
                   {"oid": self.MERGE, "messageHeadline": "Merge main into feat",
                    "parents": [self.QA, self.BASE_C]}]
        compares = {f"main...{self.BASE_C}": {"status": "behind"},
                    f"main...{self.QA}": {"files": [{"filename": "api/x.py"}]},
                    f"{self.QA}...{self.MERGE}": {"status": "ahead", "files": [{"filename": "README.md"}]}}
        self.patch_state(head=self.MERGE, commits=commits, compare=compares)
        self._reset_calls()
        self.fx("qa-carry", "77")
        self._assert_no_repeated_reads()
        self._reset_calls()
        self.fx("merge", "77")
        self._assert_no_repeated_reads()
        self.assertEqual(self.st()["merged"], ["77"])

    def test_read_after_write_is_fresh(self):
        """qa-post writes the factory/qa status and a gate check in the same process sees PASS."""
        import io
        from contextlib import redirect_stdout
        mod = self.mod
        self._populated()
        old = os.getcwd()
        os.chdir(self.dir)
        os.environ["FAKE_GH_STATE"] = self.state
        mod._factory_dir[:] = []
        mod._repo_cache.clear()
        mod._board_access_ok.clear()
        mod._cache_clear()
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                mod.cmd_review_post(type("A", (), {"pr": 77, "findings": "f.json"})())
                mod.cmd_qa_post(type("A", (), {"pr": 77, "results": "qa.json"})())
                rc = mod.cmd_gate(type("A", (), {"pr": 77, "no_status": True})())
        finally:
            os.chdir(old)
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertIn("gate #77: PASS", buf.getvalue())

    def test_write_invalidates_gh_json(self):
        """A write through gh_json clears the cache: the same read is then sent again and
        the fake's new answer comes back — a no-op _cache_clear() FAILS this."""
        self._plain(5)
        old = self._mod_ready()
        try:
            mod = self.mod
            mod.gh_json("repos/acme/app/issues/5")          # the first read stores
            mod.gh_json("repos/acme/app/issues/5")          # served from the cache
            self.assertEqual(len(self._issue_gets(5)), 1,
                             "an identical read with no write between must not reach the fake")
            mod.gh_json("repos/acme/app/issues/5", "-X", "PATCH", payload={"title": "cache-buster"})
            data, _ = mod.gh_json("repos/acme/app/issues/5")
        finally:
            os.chdir(old)
        self.assertEqual(data.get("title"), "cache-buster", "the read after the write must re-fetch")
        self.assertEqual(len(self._issue_gets(5)), 2)

    def test_write_invalidates_graphql(self):
        """A GraphQL mutation clears the cache: the same query is then sent again and sees
        the answer GitHub would give now — a no-op _cache_clear() FAILS this."""
        self._plain(5)
        old = self._mod_ready()
        try:
            mod = self.mod
            q = self.Q_GRAPHQL_ISSUE
            mut = ('mutation($i:ID!,$o:String!){updateProjectV2ItemFieldValue(input:{projectId:"PVT_1",'
                   'itemId:$i,fieldId:"F_lane",value:{singleSelectOptionId:$o}}){clientMutationId}}')
            mod.graphql(q, o="acme", r="app")
            mod.graphql(q, o="acme", r="app")
            self.assertEqual(len(self._gql_reads()), 1,
                             "an identical read with no write between must not reach the fake")
            mod.graphql(mut, i="I_5", o="o3")   # the mutation clears
            self.patch_state(issues={**self.st()["issues"],
                                     "5": {**self.st()["issues"]["5"], "body": "fresh body in GitHub"}})
            d2 = mod.graphql(q, o="acme", r="app")
        finally:
            os.chdir(old)
        self.assertEqual(d2["repository"]["i5"]["body"], "fresh body in GitHub",
                         "the read after the mutation must re-fetch")
        self.assertEqual(len(self._gql_reads()), 2)

    def test_write_invalidates_gh_read(self):
        """A direct gh() write (issue edit) clears the cache: the same gh_read is then sent
        again and sees the fake's new answer — a no-op _cache_clear() FAILS this."""
        self._plain(5)
        old = self._mod_ready()
        try:
            mod = self.mod
            mod.gh_read("repo", "view", "--json", "nameWithOwner,defaultBranchRef")
            mod.gh_read("repo", "view", "--json", "nameWithOwner,defaultBranchRef")
            self.assertEqual(len(self._repo_views()), 1,
                             "an identical read with no write between must not reach the fake")
            mod.gh("issue", "edit", "5", "--title", "cache-buster")
            self.patch_state(default_branch="develop")
            p3 = mod.gh_read("repo", "view", "--json", "nameWithOwner,defaultBranchRef")
        finally:
            os.chdir(old)
        self.assertEqual(json.loads(p3.stdout)["defaultBranchRef"]["name"], "develop",
                         "the read after the write must re-fetch")
        self.assertEqual(len(self._repo_views()), 2)

    def test_failures_not_cached(self):
        """A read that fails once then succeeds is sent twice and the command succeeds.
        gh_json, gh_read and graphql never store a failed read; the next read re-fetches."""
        self.patch_state(files=[{"filename": "a.py", "patch": "@@ -0,0 +1 @@\n+a"}],
                         threads=self._threads(False), gql_fail_first=1)
        p = self.fx("threads", "77", env={"FX_RETRY_BASE": "0.01"})
        self.assertIn("1 unresolved", p.stdout)
        gql = [c for c in self.st()["calls"] if c[:2] == ["api", "graphql"]]
        self.assertEqual(len(gql), 2)
        # gh_json: a failing read (HTTP 500) is not stored — the next read goes to GitHub
        self._plain(5)
        old = self._mod_ready()
        try:
            mod = self.mod
            self.patch_state(issue_get_fail=[5])
            data, pr = mod.gh_json("repos/acme/app/issues/5", check=False)
            self.assertFalse(data)
            self.assertNotEqual(pr.returncode, 0)
            self.patch_state(issue_get_fail=[])
            data, pr = mod.gh_json("repos/acme/app/issues/5", check=False)
            self.assertEqual(data["number"], 5)
            self.assertEqual(len(self._issue_gets(5)), 2, "the failed read must be sent again")
            # gh_read: same for a failing `pr view`
            n0 = len(self._pr_views())
            self.patch_state(pr_view_fail=[77])
            pr = mod.gh_read("pr", "view", "77", "--json", "mergeable", check=False)
            self.assertNotEqual(pr.returncode, 0)
            self.patch_state(pr_view_fail=[])
            pr = mod.gh_read("pr", "view", "77", "--json", "mergeable", check=False)
            self.assertEqual(pr.returncode, 0)
            self.assertEqual(len(self._pr_views()) - n0, 2, "the failed read must be sent again")
            # graphql: same for a failing HTTP response
            n0 = len(self._gql_reads())
            self.patch_state(graphql_http_error=401)
            with self.assertRaises(mod.FxError):
                mod.graphql(self.Q_GRAPHQL_ISSUE, o="acme", r="app")
            self.patch_state(graphql_http_error=None)
            mod.graphql(self.Q_GRAPHQL_ISSUE, o="acme", r="app")
        finally:
            os.chdir(old)
        self.assertEqual(len(self._gql_reads()) - n0, 2, "the failed query must be sent again")

    def test_poll_loop_fresh(self):
        """pr_head(pr) then pr_head(pr, fresh=True) in one process, with the fake answering
        differently each time (mergeable UNKNOWN then MERGEABLE): the fresh re-read must be
        sent again and see the new answer — a cached read FAILS this. And after a failing
        merge call, the state re-read issues a new `pr view` in the same process."""
        mod = self.mod
        old = self._mod_ready()
        try:
            self.patch_state(mergeable_seq=["UNKNOWN", "MERGEABLE"])
            first = mod.pr_head(77)
            second = mod.pr_head(77, fresh=True)
            self.assertEqual(first["mergeable"], "UNKNOWN")
            self.assertEqual(second["mergeable"], "MERGEABLE",
                             "the fresh re-read must ignore the cache — a cached read fails here")
            # after the failing merge write, the state re-read: a new `pr view`, the new head
            self.patch_state(heads=[self.QA, self.MERGE], mergeable_seq=None)
            mod._cache_clear()
            mod.pr_head(77)  # the head the merge is pinned to
            pr = mod.gh("pr", "merge", "77", "--squash", "--match-head-commit", self.QA, check=False)
            self.assertNotEqual(pr.returncode, 0)
            re_read = mod.pr_head(77)
            self.assertEqual(re_read["headRefOid"], self.MERGE)
        finally:
            os.chdir(old)
        views = self._pr_views()
        self.assertEqual(len(views), 4, "every re-read after a write must reach GitHub, never the cache")

    def test_cache_returns_copies(self):
        """A caller that mutates returned JSON must not change the next reader's data."""
        mod = self.mod
        os.environ["FAKE_GH_STATE"] = self.state
        mod._cache_clear()
        data1, _ = mod.gh_json("user", check=False)
        data1["login"] = "MUTATED"
        data1["injected"] = True
        data2, _ = mod.gh_json("user", check=False)
        self.assertNotIn("injected", data2)
        self.assertNotEqual(data2.get("login"), "MUTATED")
        p1 = mod.gh_read("repo", "view", "--json", "nameWithOwner,defaultBranchRef,url")
        p2 = mod.gh_read("repo", "view", "--json", "nameWithOwner,defaultBranchRef,url")
        self.assertIsNot(p1, p2)
        self.assertEqual(p1.stdout, p2.stdout)
        calls = [c for c in self.st()["calls"] if c == ["api", "user"]]
        self.assertEqual(len(calls), 1)
        views = [c for c in self.st()["calls"] if c[:2] == ["repo", "view"]]
        self.assertEqual(len(views), 1)

    def test_gh_json_fail_closed_classification(self):
        """gh api POSTs whenever parameters are added (payload, --input, -f/-F/--raw-field)
        even without -X: such calls must classify as writes — never cached, and they clear
        the cache. A missing -X previously made them reads (fail-open)."""
        self._plain(5)
        old = self._mod_ready()
        try:
            mod = self.mod
            mod.gh_json("repos/acme/app/issues/5")
            mod.gh_json("repos/acme/app/issues/5")
            self.assertEqual(len(self._issue_gets(5)), 1)
            for extra in (("-f", "title=w"), ("-F", "title=w"), ("--raw-field", "title=w")):
                n0 = len(self._issue_gets(5))
                mod.gh_json("repos/acme/app/issues/5", *extra, check=False)  # reaches the fake
                mod.gh_json("repos/acme/app/issues/5", *extra, check=False)  # writes are never cached
                mod.gh_json("repos/acme/app/issues/5")                       # the write cleared the cache
                self.assertEqual(len(self._issue_gets(5)), n0 + 3,
                                 f"{extra} must POST (never cached, clears on the way)")
            n0 = len(self._issue_gets(5))
            mod.gh_json("repos/acme/app/issues/5", payload={"title": "p"}, check=False)
            mod.gh_json("repos/acme/app/issues/5", payload={"title": "p"}, check=False)
            self.assertEqual(len(self._issue_gets(5)), n0 + 2, "a payload without -X is a write, not a cached read")
            self.assertFalse(mod._gh_api_write(["repos/acme/app/issues/5"], None))
            self.assertTrue(mod._gh_api_write(["repos/acme/app/issues/5"], {"a": 1}))
            for argv in (["-X", "GET"], ["--method", "GET"], ["--method=GET"]):
                self.assertFalse(mod._gh_api_write(argv, None), f"{argv} is clearly a read")
            for argv in (["--input", "-"], ["-X", "POST"], ["-x", "post"], ["--method", "DELETE"],
                         ["--method=PATCH"], ["-f", "k=v"], ["-Fk=2"], ["--raw-field", "k=v"]):
                self.assertTrue(mod._gh_api_write(argv, None), argv)
        finally:
            os.chdir(old)

    def test_graphql_mutation_behind_comment_or_bom_is_a_write(self):
        """GraphQL ignores a BOM, comments and commas before the first token;
        keywords are case-sensitive. Only `query` and `{` clearly start a read
        — a mutation behind such a prefix must clear the cache, an unknown
        first token (subscription, fragment, bad case) fails closed to write."""
        self._plain(5)
        old = self._mod_ready()
        try:
            mod = self.mod
            for doc in ("subscription{s}", "fragment f on Query{s}", "Mutation{s}", "queryfoo{s}", "# only"):
                self.assertFalse(mod._gql_is_read(doc), doc)
            for doc in ("query{a}", "{a}", "query ($v:String){a}", "query{a}# tail", "# c\n,query{a}",
                        "\ufeff# note\n{a}"):
                self.assertTrue(mod._gql_is_read(doc), doc)
            q = self.Q_GRAPHQL_ISSUE
            mut = ('mutation($i:ID!,$o:String!){updateProjectV2ItemFieldValue(input:{projectId:"PVT_1",'
                   'itemId:$i,fieldId:"F_lane",value:{singleSelectOptionId:$o}}){clientMutationId}}')
            for prefix in ("# note\n", "\ufeff", "# note\n,"):
                with self.subTest(prefix=repr(prefix)):
                    mod._cache_clear()
                    mod.graphql(q, o="acme", r="app")   # seed a cached read
                    mod.graphql(prefix + mut, i="I_5", o="o3")   # must clear the cache
                    self.patch_state(issues={**self.st()["issues"],
                                             "5": {**self.st()["issues"]["5"], "body": "fresh"}})
                    d = mod.graphql(q, o="acme", r="app")
                    self.assertEqual(d["repository"]["i5"]["body"], "fresh",
                                     f"the mutation behind {repr(prefix)} must clear the read cache")
        finally:
            os.chdir(old)

    def test_secondary_rate_limit_wait_and_primary_reset(self):
        old = self._mod_ready()
        self.addCleanup(os.chdir, old)
        mod = self.mod
        with mock.patch.dict(os.environ), mock.patch.object(mod, "time", wraps=mod.time) as clock:
            clock.sleep = sleep = mock.Mock()
            os.environ.pop("FX_RETRY_BASE", None)
            for retry_after, wait in ((None, 60), (120, 120), (5, 60)):
                with self.subTest(retry_after=retry_after):
                    self.patch_state(calls=[], gql_fail_first=1, gql_failed=0, retry_after=retry_after)
                    sleep.reset_mock()
                    mod._cache_clear()
                    mod.review_threads(77)
                    sleep.assert_called_once_with(wait)
            self.patch_state(calls=[], gql_fail_first=99, gql_failed=0, retry_after=None,
                             gql_rate_message="API rate limit exceeded", limit_reset=1800000000)
            sleep.reset_mock()
            mod._cache_clear()
            with self.assertRaisesRegex(mod.FxError, "2027-01-15 08:00:00 UTC"):
                mod.review_threads(77)
            sleep.assert_not_called()
            self.assertEqual(len(self._gql_reads()), 1)
            self.assertIn(["api", "rate_limit"], self.st()["calls"])

    def test_primary_limit_wordings_of_graphql_commands_show_the_reset(self):
        for word in ("", "already "):
            with self.subTest(word=word):
                self.patch_state(cli_error=f"API rate limit {word}exceeded for user ID 1.", limit_reset=1800000000)
                p = self.fx("gate", "77", "--no-status", ok=None)
                self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                self.assertIn("resets at 2027-01-15 08:00:00 UTC", p.stderr)

    def test_checks_json_exit_zero_and_legacy_exit_codes(self):
        self.patch_state(checks=[{"name": "ci", "bucket": "fail"}])
        cmd = [FAKE, "pr", "checks", "77", "--json", "name,bucket"]
        for bucket, legacy in (("fail", 1), ("pending", 8)):
            with self.subTest(bucket=bucket):
                self.patch_state(files=[{"filename": "docs/a.md"}], checks=[{"name": "ci", "bucket": bucket}],
                                 legacy_checks_exit=0)
                p = subprocess.run(cmd, env=dict(os.environ, FAKE_GH_STATE=self.state),
                                   stdin=subprocess.DEVNULL, capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                for code in (0, legacy):
                    self.patch_state(legacy_checks_exit=code)
                    p = self.fx("gate", "77", "--no-status", ok=None)
                    self.assertEqual(p.returncode, 1, p.stdout + p.stderr)

    def test_pr_checks_pending_and_failing_are_cached(self):
        """Both current and legacy JSON exports cache; a real error with empty stdout never caches."""
        old = self._mod_ready()
        try:
            mod = self.mod

            def calls(n):
                return [c for c in self.st()["calls"]
                        if c[:2] == ["pr", "checks"] and c[2] == str(n)]

            read = lambda n: mod.gh_read("pr", "checks", str(n), "--json", "name,bucket",
                                         check=False, ok_codes=(1, 8))
            self.patch_state(checks=[{"name": "ci", "bucket": "pending"}], legacy_checks_exit=8)
            read(77)
            read(77)
            self.assertEqual(len(calls(77)), 1, "exit 8 (pending) with valid JSON must be cached")
            self.assertEqual(read(77).returncode, 8)
            self.patch_state(checks=[{"name": "ci", "bucket": "fail"}], legacy_checks_exit=1)
            read(78)
            read(78)
            self.assertEqual(len(calls(78)), 1, "exit 1 (failing) with valid JSON must be cached")
            self.patch_state(checks_fail=1)
            read(79)
            read(79)
            self.assertEqual(len(calls(79)), 2, "a real error (exit 1, empty stdout) must never be cached")
        finally:
            os.chdir(old)

    def test_graphql_partial_errors_not_cached(self):
        """partial=True keeps data through NOT_FOUND errors, but such a response is
        not a success: it must not enter the read cache — the identical read is sent again."""
        self._plain(5)
        old = self._mod_ready()
        try:
            mod = self.mod
            q = 'query{repository(owner:"acme",name:"app"){i99:issue(number:99){body}}}'
            d1 = mod.graphql(q, partial=True)
            self.assertIsNone(d1["repository"]["i99"])
            mod.graphql(q, partial=True)
            gql = [c for c in self.st()["calls"] if c[:2] == ["api", "graphql"]]
            self.assertEqual(len(gql), 2, "a partial response carrying errors must not be cached")
        finally:
            os.chdir(old)

    def test_no_cache_env(self):
        """FX_NO_CACHE=1 restores today's (un-deduplicated) call counts, exactly: the plan
        names `fx status` (no dedupable reads here, so its count is identical with and
        without the cache — asserted exactly); `fx next` has dedupable reads and must show
        savings. Both no-cache counts are measured against a restored state, twice, and
        must be identical, so a partly disabled cache would not pass."""
        self._populated()
        self._write_catalog()
        self.fx("review-post", "77", "f.json")   # review state: `fx next` then has dedupable reads
        base = open(self.state).read()
        for cmd in ("status", "next"):
            self._reset_calls()
            self.fx(cmd, "77", env={"FX_NO_CACHE": "1"}) if cmd == "next" else self.fx(cmd, env={"FX_NO_CACHE": "1"})
            plain1 = len(self.st()["calls"])
            open(self.state, "w").write(base)
            self._reset_calls()
            self.fx(cmd, "77", env={"FX_NO_CACHE": "1"}) if cmd == "next" else self.fx(cmd, env={"FX_NO_CACHE": "1"})
            plain2 = len(self.st()["calls"])
            open(self.state, "w").write(base)
            self._reset_calls()
            self.fx(cmd, "77") if cmd == "next" else self.fx(cmd)
            cached = len(self.st()["calls"])
            open(self.state, "w").write(base)
            self.assertEqual(plain1, plain2, f"FX_NO_CACHE=1 {cmd} runs must make the identical call set")
            if cmd == "next":
                self.assertGreater(plain1, cached, f"FX_NO_CACHE=1 {cmd}: {plain1} calls vs cached {cached}")
            else:
                self.assertEqual(plain1, cached, f"FX_NO_CACHE=1 {cmd}: {plain1} calls vs cached {cached}")


def _load_fx_module(name):
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader(name, FX)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


class IntakeTest(FxBase):
    def status_comments(self, n=5):
        return [c for c in self.st().get("issue_comments", [])
                if c["issue"] == str(n) and "<!-- fx:status " in c["body"]]

    def status_data(self, n=5):
        import re as _re
        body = self.status_comments(n)[-1]["body"]
        return json.loads(_re.search(r"<!-- fx:status (.*?) -->", body, _re.S).group(1))

    def test_intake_sets_lane_label_and_status(self):
        self._plain(5)
        out = self.fx("intake", "5", "--lane", "standard", "--why", "two files").stdout
        self.assertIn("lane:standard", self.st()["issues"]["5"]["labels"])
        self.assertEqual(len(self.status_comments()), 1)
        self.assertEqual(out.splitlines()[0], "intake #5: standard — two files")

    def test_quick_adds_factory_label(self):
        self._plain(5)
        self.fx("intake", "5", "--lane", "quick", "--why", "typo")
        labels = self.st()["issues"]["5"]["labels"]
        self.assertIn("factory", labels)
        self.assertIn("lane:quick", labels)

    def test_rerun_keeps_one_status_comment(self):
        self._plain(5)
        self.fx("intake", "5", "--lane", "quick", "--why", "a")
        self.fx("intake", "5", "--lane", "standard", "--why", "b")
        self.assertEqual(len(self.status_comments()), 1)
        self.assertEqual(len(self.status_data()["events"]), 2)

    def test_plain_rerun_cannot_downgrade(self):
        self._plain(5)
        self.fx("intake", "5", "--lane", "full", "--why", "a")
        p = self.fx("intake", "5", "--lane", "quick", "--why", "b", ok=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("lane only goes up; use --owner to lower it", p.stderr)
        labels = self.st()["issues"]["5"]["labels"]
        self.assertIn("lane:full", labels)
        self.assertNotIn("lane:quick", labels)

    def test_owner_downgrade(self):
        self._plain(5)
        self.fx("intake", "5", "--lane", "full", "--why", "a")
        self.fx("intake", "5", "--lane", "quick", "--why", "owner says small", "--owner")
        labels = [l for l in self.st()["issues"]["5"]["labels"] if l.startswith("lane:")]
        self.assertEqual(labels, ["lane:quick"])

    def test_unknown_lane_rejected(self):
        self._plain(5)
        p = self.fx("intake", "5", "--lane", "tiny", "--why", "x", ok=False)
        self.assertEqual(p.returncode, 2)

    def test_two_lane_labels_highest_wins(self):
        mod = _load_fx_module("fx_lane_mod")
        self.assertEqual(mod.lane_from_labels(["lane:quick", "lane:full", "bug"]), "full")
        self.assertIsNone(mod.lane_from_labels(["bug"]))
        self.assertEqual(mod.higher_lane("quick", None), "full")
        self.assertEqual(mod.higher_lane("quick", "standard"), "standard")

    def test_status_recovers_from_broken_json_and_deleted_comment(self):
        self._plain(5)
        s = self.st()
        s.setdefault("issue_comments", []).append({"id": 900, "issue": "5", "body": "<!-- fx:status {not json -->",
                                                   "user": {"login": "factory-bot"}})
        json.dump(s, open(self.state, "w"))
        self.fx("intake", "5", "--lane", "quick", "--why", "a")
        self.assertEqual(self.status_data()["lane"], "quick")
        s = self.st()
        s["issue_comments"] = [c for c in s["issue_comments"] if "<!-- fx:status " not in c["body"]]
        json.dump(s, open(self.state, "w"))
        self.fx("intake", "5", "--extend", "--owner", "--why", "one more")
        self.assertEqual(len(self.status_comments()), 1)

    def test_extend_resets_clock_and_adds_rounds(self):
        self._plain(5)
        self.fx("intake", "5", "--lane", "quick", "--why", "a")
        before = self.status_data()["clock_base"]
        self.fx("intake", "5", "--extend", "--owner", "--why", "one more QA run")
        d = self.status_data()
        self.assertEqual(d["extra"], 1)
        self.assertGreaterEqual(d["clock_base"], before)
        self.assertEqual(d["events"][-1]["text"], "budget extended (owner): one more QA run")
        self.assertEqual(d["why"], "a", "the reason for the lane is kept")

    def test_extend_needs_the_owner_and_a_reason(self):
        self._plain(5)
        self.fx("intake", "5", "--lane", "quick", "--why", "a")
        for args in ((), ("--owner",), ("--why", "x"), ("--owner", "--why", "  ")):
            p = self.fx("intake", "5", "--extend", *args, ok=False)
            self.assertIn("--extend needs the owner's yes", p.stdout + p.stderr)
        self.assertEqual(self.status_data().get("extra"), 0)

    def test_no_risk_json_warns(self):
        self._plain(5)
        out = self.fx("intake", "5", "--lane", "quick", "--why", "a").stdout
        self.assertEqual(out.splitlines()[1], "no .factory/risk.json — lanes will not upgrade from the diff")


class RiskLaneTest(FxBase):
    RISK = {"areas": {"user-data": {"paths": ["meetings/**"], "patterns": ["os\\.remove"]}}}

    @classmethod
    def setUpClass(cls):
        cls.mod = _load_fx_module("fx_risk_mod")

    def setup_pr(self, files, risk=True):
        self._plain(5, labels=["lane:quick", "factory"])
        self.patch_state(closing=[5], files=files)
        if risk is True:
            self.write(".factory/risk.json", json.dumps(self.RISK))
        elif risk:
            self.write(".factory/risk.json", risk)

    def lane_in(self, *args):
        env = dict(os.environ, FX_GH=FAKE, FAKE_GH_STATE=self.state, FX_WRITE_DELAY="0",
                   XDG_CONFIG_HOME=os.path.join(self.dir, "xdg"))
        code = ("import sys,json; sys.argv=['fx']; exec(open(%r).read().split('\\nif __name__')[0]); "
                "print(json.dumps(pr_lane(77)))") % FX
        p = subprocess.run([sys.executable, "-c", code], cwd=self.dir, capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout.strip().splitlines()[-1])

    def test_path_glob_upgrades_quick_to_full(self):
        self.setup_pr([{"filename": "meetings/store.py"}])
        self.assertEqual(self.lane_in(), ["full", ["risk: user-data, meetings/store.py"], [5]])

    def test_no_hit_keeps_label_lane(self):
        self.setup_pr([{"filename": "web/app.js", "patch": "+x = 1"}])
        self.assertEqual(self.lane_in(), ["quick", [], [5]])

    def test_pattern_on_added_lines_only(self):
        risk = self.RISK["areas"]["user-data"]
        self.assertEqual(self.mod.risk_hits([{"filename": "a.py", "patch": "-os.remove(p)\n+keep(p)"}], self.RISK), [])
        self.assertEqual(self.mod.risk_hits([{"filename": "a.py", "patch": "+os.remove(p)"}], self.RISK),
                         [("user-data", "a.py")])
        self.assertEqual(self.mod.risk_hits([{"filename": "a.py", "patch": "+++ b/os.remove"}], self.RISK), [])
        self.assertTrue(risk)

    def test_deleted_and_renamed_files_match(self):
        self.assertEqual(self.mod.risk_hits([{"filename": "x.py", "previous_filename": "meetings/a.wav",
                                              "status": "renamed"}], self.RISK), [("user-data", "x.py")])
        self.assertEqual(self.mod.risk_hits([{"filename": "meetings/b.wav", "status": "removed"}], self.RISK),
                         [("user-data", "meetings/b.wav")])

    def test_double_star_matches_root(self):
        risk = {"areas": {"schema": {"paths": ["**/migrations/**"]}}}
        self.assertEqual(self.mod.risk_hits([{"filename": "migrations/001.sql"}], risk),
                         [("schema", "migrations/001.sql")])

    def test_review_post_raises_label_and_logs(self):
        self.setup_pr([{"filename": "meetings/store.py", "patch": "+x"}])
        open(os.path.join(self.dir, "f.json"), "w").write(json.dumps({"summary": "Clean.", "findings": []}))
        self.fx("review-post", "77", "f.json")
        labels = self.st()["issues"]["5"]["labels"]
        self.assertIn("lane:full", labels)
        self.assertNotIn("lane:quick", labels)
        bodies = [c["body"] for c in self.st().get("issue_comments", []) if c["issue"] == "5"]
        self.assertTrue(any("lane quick→full: risk: user-data, meetings/store.py" in b for b in bodies), bodies)

    def test_bad_risk_json(self):
        self.setup_pr([{"filename": "web/app.js"}], risk="{")
        p = self.fx("intake", "5", "--lane", "standard", "--why", "x", ok=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn(".factory/risk.json", p.stderr)
        self.assertEqual(self.lane_in(), ["full", ["risk.json unreadable"], [5]])

    def test_bad_regex(self):
        self.setup_pr([{"filename": "web/app.js"}], risk=json.dumps({"areas": {"auth": {"patterns": ["("]}}}))
        p = self.fx("intake", "5", "--lane", "standard", "--why", "x", ok=False)
        self.assertIn("auth", p.stderr)

    def test_no_linked_issue_is_full(self):
        self.patch_state(closing=[], files=[{"filename": "web/app.js"}])
        self.assertEqual(self.lane_in(), ["full", [], []])

    def test_next_does_not_write_lane(self):
        self.setup_pr([{"filename": "meetings/store.py"}])
        self.fx("next", "77", ok=None)
        self.assertIn("lane:quick", self.st()["issues"]["5"]["labels"])
        self.assertNotIn("lane:full", self.st()["issues"]["5"]["labels"])


class BudgetTest(FxBase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_fx_module("fx_budget_mod")

    def status(self, n=5):
        import re as _re
        cs = [c for c in self.st().get("issue_comments", []) if c["issue"] == str(n) and "<!-- fx:status " in c["body"]]
        return json.loads(_re.search(r"<!-- fx:status (.*?) -->", cs[-1]["body"], _re.S).group(1)) if cs else None

    def laned(self, *issues, lane="quick"):
        for n in issues:
            self._plain(n, labels=[f"lane:{lane}", "factory"])
        self.patch_state(closing=list(issues), files=[{"filename": "a.py", "patch": "@@ -0,0 +1 @@\n+a"}],
                         threads=[{"id": f"PRRT_{i}", "isResolved": False, "isOutdated": False, "path": "a.py",
                                   "line": 1, "comments": {"nodes": [{"body": "**[major] Bug** t",
                                                                      "author": {"login": "bot"}}]}}
                                  for i in range(3)])
        open(os.path.join(self.dir, "f.json"), "w").write('{"summary":"ok","findings":[]}')
        open(os.path.join(self.dir, "qa.json"), "w").write(json.dumps({"checks": [
            {"name": "x", "kind": "e2e", "status": "pass"}]}))

    def test_rounds_count_per_command(self):
        self.laned(5)
        self.fx("review-post", "77", "f.json")
        for t in ("PRRT_0", "PRRT_1", "PRRT_2"):
            self.fx("reply", "77", t, "--fixed", "abc1234")
        self.fx("qa-post", "77", "qa.json", ok=None)
        self.assertEqual(self.status()["rounds"], {"review": 1, "fix": 1, "qa": 1})

    def test_second_review_round_allows_second_fix_round(self):
        self.laned(5)
        self.fx("review-post", "77", "f.json")
        self.fx("reply", "77", "PRRT_0", "--fixed", "abc1234")
        self.patch_state(head="fff1111bbb2222")  # the fix was pushed
        self.fx("review-post", "77", "f.json")
        self.fx("reply", "77", "PRRT_1", "--fixed", "abc1234")
        self.assertEqual(self.status()["rounds"]["fix"], 2)

    def test_budget_over_reason(self):
        now = 1_000_000
        d = {"rounds": {"review": 3, "fix": 0, "qa": 0}, "extra": 0, "clock_base": now - 4200}
        lim = {"hours": 1, "review": 2, "fix": 1, "qa": 2}
        self.assertEqual(self.mod.budget_over(d, lim, now), "budget: 3/2 review rounds, 1h10m/1h")
        self.assertIsNone(self.mod.budget_over(dict(d, rounds={"review": 2, "fix": 1, "qa": 2}, clock_base=now), lim, now))

    def test_extend_adds_one_round_each(self):
        now = 1_000_000
        lim = {"hours": 1, "review": 2, "fix": 2, "qa": 2}
        d = {"rounds": {"review": 3, "fix": 0, "qa": 0}, "extra": 1, "clock_base": now}
        self.assertIsNone(self.mod.budget_over(d, lim, now))
        d["rounds"]["review"] = 4
        self.assertEqual(self.mod.budget_over(d, lim, now), "budget: 4/3 review rounds")

    def test_one_extension_unblocks_an_issue_far_past_the_cap(self):
        # e.g. 4 reviews from before 0.14: one yes from the owner must buy one round, not another question
        lim = {"hours": 1, "review": 2, "fix": 2, "qa": 2}
        d = {"rounds": {"review": 4, "fix": 1, "qa": 2}, "extra": 0, "clock_base": 1_000_000}
        d["caps"] = self.mod.extended_caps(d, lim)
        self.assertEqual(d["caps"], {"review": 5, "fix": 3, "qa": 3})
        self.assertIsNone(self.mod.budget_over(d, lim, 1_000_000))
        self.assertEqual(self.mod.rounds_spent(d, lim), {})
        self.assertEqual(self.mod.clean_status(dict(d, caps={"review": 5, "qa": "x", "z": 1}))["caps"], {"review": 5})

    def test_posting_again_on_the_same_head_is_one_round(self):
        self.laned(5)
        for _ in range(2):
            self.fx("review-post", "77", "f.json")
            self.fx("qa-post", "77", "qa.json", ok=None)
        self.assertEqual(self.status()["rounds"], {"review": 1, "fix": 0, "qa": 1})
        # another QA run on the same commit (a flaky re-run) is a new round
        open(os.path.join(self.dir, "qa.json"), "w").write(json.dumps({"checks": [
            {"name": "x", "kind": "e2e", "status": "pass", "evidence": "second run"}]}))
        self.fx("qa-post", "77", "qa.json", ok=None)
        self.assertEqual(self.status()["rounds"]["qa"], 2)

    def test_default_rounds_are_the_owner_cap(self):
        # one review + the check of its fixes, one QA + one re-run, in every lane (owner, 2026-12-26)
        for lane, lim in self.mod.LANE_DEFAULTS.items():
            self.assertEqual({k: lim[k] for k in ("review", "fix", "qa")}, {"review": 2, "fix": 2, "qa": 2}, lane)

    def test_rounds_spent_names_only_used_up_kinds(self):
        lim = {"hours": 1, "review": 2, "fix": 2, "qa": 2}
        self.assertEqual(self.mod.rounds_spent({"rounds": {"review": 2, "fix": 2, "qa": 1}}, lim),
                         {"review": "budget: 2/2 review rounds used"})
        self.assertEqual(self.mod.rounds_spent({"rounds": {"qa": 2}}, lim), {"qa": "budget: 2/2 QA rounds used"})
        self.assertEqual(self.mod.rounds_spent({"rounds": {"review": 2, "qa": 2}, "extra": 1}, lim), {})

    def test_pr_with_no_linked_issue_counts_nothing(self):
        self.laned(5)
        self.patch_state(closing=[])
        self.fx("review-post", "77", "f.json")
        self.assertFalse([c for c in self.st().get("issue_comments", []) if "<!-- fx:status " in c["body"]])

    def test_unlaned_issue_gets_no_status(self):
        self._plain(6)
        self.patch_state(closing=[6], files=[{"filename": "a.py"}])
        open(os.path.join(self.dir, "f.json"), "w").write('{"summary":"ok","findings":[]}')
        self.fx("review-post", "77", "f.json")
        self.assertIsNone(self.status(6))

    def test_mixed_lanes_counts_all(self):
        self.laned(5)
        self._plain(6, labels=["lane:standard"])
        self.patch_state(closing=[5, 6])
        self.fx("review-post", "77", "f.json")
        self.assertEqual(self.status(5)["rounds"]["review"], 1)
        self.assertEqual(self.status(6)["rounds"]["review"], 1)

    def test_status_write_failure_does_not_fail_command(self):
        self.laned(5)
        self.patch_state(comment_post_fail=True)
        p = self.fx("review-post", "77", "f.json", ok=None)
        self.assertIn("status: not updated", p.stdout)


class LaneNextTest(FxBase):
    BASE_INFO = {"state": "OPEN", "isDraft": False, "mergeable": "MERGEABLE", "headRefOid": "abc1234def"}

    @classmethod
    def setUpClass(cls):
        cls.mod = _load_fx_module("fx_lane_next_mod")

    def facts(self, **kw):
        d = {"info": dict(self.BASE_INFO), "docs_only": False, "reviewed": True,
             "unreviewed": [], "unresolved": 0, "bad": [], "pending": [], "qa": "success"}
        d.update(kw)
        return d

    def lane(self, name, over=None, changed=10, **spent):
        return {"name": name, "over": over, "changed": changed, "spent": spent}

    def test_no_review_or_qa_starts_past_the_cap(self):
        ns = self.mod.next_stage
        lane = self.lane("full", review="R", qa="Q")
        for f, why in ((self.facts(reviewed=False), "R; next would be review: no factory review yet"),
                       (self.facts(unreviewed=["a1b2c3d4"]), "R; next would be verify: "),
                       (self.facts(qa=None), "Q; next would be qa: first QA run on abc1234"),
                       # QA failed on this head and no QA round is left to check a fix with
                       (self.facts(qa="failure", unresolved=2), "Q; next would be address: 2 open thread(s)")):
            stage, reason = ns(f, [], True, None, lane=lane)
            self.assertEqual(stage, "ask-owner")
            self.assertTrue(reason.startswith(why), reason)

    def test_address_says_who_checks_the_fixes(self):
        ns = self.mod.next_stage
        def note(f, **spent):
            return ns(f, [], True, None, lane=self.lane("full", **spent))[1]
        self.assertTrue(note(self.facts(unresolved=1, qa=None)).endswith("critical/major fixes get one verify review"))
        self.assertIn("no verify review", note(self.facts(unresolved=1, qa=None), review="R"))
        self.assertIn("no verify review: the QA re-run", note(self.facts(unresolved=1, qa="failure")))
        self.assertEqual(ns(self.facts(unresolved=1), [], True, None)[1], "1 open thread(s)")

    def test_work_the_cap_already_paid_for_goes_on(self):
        ns = self.mod.next_stage
        spent = self.lane("full", review="R", qa="Q")
        self.assertEqual(ns(self.facts(), [], True, None, lane=spent)[0], "merge")
        self.assertEqual(ns(self.facts(unresolved=1, qa=None), [], True, None, lane=spent)[0], "address")
        self.assertEqual(ns(self.facts(qa=None), [], True, None, lane=self.lane("full", review="R"))[0], "qa")
        self.assertEqual(ns(self.facts(qa="failure", unresolved=1), [], True, None,
                            lane=self.lane("full", review="R"))[0], "address")

    def test_ask_owner_before_review(self):
        over = "budget: 3/2 review rounds (lane quick)"
        self.assertEqual(self.mod.next_stage(self.facts(reviewed=False), [], True, None, lane=self.lane("quick", over)),
                         ("ask-owner", over))

    def test_merged_pr_never_asks_owner(self):
        f = self.facts(info={**self.BASE_INFO, "state": "MERGED"})
        self.assertEqual(self.mod.next_stage(f, [], True, None, lane=self.lane("quick", "budget: x"))[0], "done")

    def test_review_fanout_by_lane(self):
        ns = self.mod.next_stage
        f = self.facts(reviewed=False, qa=None)
        self.assertTrue(ns(f, [], True, None, lane=self.lane("quick"))[1].endswith(
            "lane quick: 1 reviewer (lens all); judge only on major+"))
        self.assertTrue(ns(f, [], True, None, lane=self.lane("standard", changed=312))[1].endswith(
            "lane standard: 2 reviewers (correctness, risk) + judge (312 changed lines)"))
        self.assertTrue(ns(f, [], True, None, lane=self.lane("standard", changed=150))[1].endswith(
            "lane standard: 1 reviewer (lens all) (150 changed lines)"))
        self.assertTrue(ns(f, [], True, None, lane=self.lane("full"))[1].endswith("lane full: debate pair + judge"))
        self.assertEqual(ns(self.facts(unreviewed=["a1b2c3d4"], qa=None), [], True, None, lane=self.lane("quick"))[1],
                         "1 commit(s) since the review not tied to a fixed thread")

    def test_qa_scope_by_lane(self):
        ns = self.mod.next_stage
        self.assertEqual(ns(self.facts(qa=None), [], True, None, lane=self.lane("quick")),
                         ("qa", "first QA run on abc1234 — lane quick: test suite + 1 smoke e2e"))
        self.assertEqual(ns(self.facts(qa=None), [], True, None, lane=self.lane("standard"))[1],
                         "first QA run on abc1234 — lane standard: groups that apply to the changed files")
        self.assertEqual(ns(self.facts(qa=None), [], True, None, lane=self.lane("full"))[1],
                         "first QA run on abc1234 — lane full: all groups")
        self.assertEqual(ns(self.facts(qa=None), [], True, "def5678aa", lane=self.lane("quick")),
                         ("qa", "re-run failed groups + one smoke e2e (last QA failed on def5678)"))

    def test_lane_none_unchanged(self):
        self.assertEqual(self.mod.next_stage(self.facts(reviewed=False, qa=None), [], True, None),
                         ("review", "no factory review yet"))

    def test_cmd_next_reports_upgrade(self):
        self._plain(5, labels=["lane:quick", "factory"])
        self.patch_state(closing=[5], files=[{"filename": "meetings/store.py", "additions": 3, "deletions": 1}])
        self.write(".factory/risk.json", json.dumps({"areas": {"user-data": {"paths": ["meetings/**"]}}}))
        out = self.fx("next", "77").stdout
        self.assertIn("lane full: debate pair + judge (risk: user-data, meetings/store.py); label says quick", out)

    def test_cmd_next_budget_ask_owner(self):
        self._plain(5, labels=["lane:quick", "factory"])
        self.patch_state(closing=[5], files=[{"filename": "web/a.js"}])
        self.fx("intake", "5", "--lane", "quick", "--why", "x")
        s = self.st()
        import re as _re
        for c in s["issue_comments"]:
            if "<!-- fx:status " in c["body"]:
                d = json.loads(_re.search(r"<!-- fx:status (.*?) -->", c["body"], _re.S).group(1))
                d["rounds"]["review"] = 3
                c["body"] = "<!-- fx:status " + json.dumps(d) + " -->"
        json.dump(s, open(self.state, "w"))
        out = self.fx("next", "77").stdout
        self.assertIn("next #77: ask-owner — budget: 3/2 review rounds (lane quick, #5)", out)

    def test_cmd_next_stops_before_the_round_past_the_cap(self):
        self._plain(5, labels=["lane:standard", "factory"])
        self.patch_state(closing=[5], files=[{"filename": "web/a.js"}])
        self.fx("intake", "5", "--lane", "standard", "--why", "x")
        s = self.st()
        import re as _re
        for c in s["issue_comments"]:
            if "<!-- fx:status " in c["body"]:
                d = json.loads(_re.search(r"<!-- fx:status (.*?) -->", c["body"], _re.S).group(1))
                d["rounds"]["review"] = 2
                c["body"] = "<!-- fx:status " + json.dumps(d) + " -->"
        json.dump(s, open(self.state, "w"))
        self.assertIn("next #77: ask-owner — budget: 2/2 review rounds used (lane standard, #5); next would be review",
                      self.fx("next", "77").stdout)
        self.assertIn("→ next: ask-owner", self.fx("gate", "77", ok=None).stdout)  # the gate gives the same answer
        self.fx("intake", "5", "--extend", "--owner", "--why", "yes, one more")
        self.assertIn("next #77: review", self.fx("next", "77").stdout)

    def test_cmd_next_unlaned_unchanged(self):
        self._plain(5)
        self.patch_state(closing=[5], files=[{"filename": "web/a.js"}])
        out = self.fx("next", "77").stdout
        self.assertNotIn("lane", out)


class LaneTasksTest(FxBase):
    BLOCK = ('## Spec\nSmall change.\n\n```json fx-tasks\n{"tasks": [\n'
             ' {"id": "T1", "title": "API", "priority": "P1", "size": "S", "depends_on": [], "files": ["api/a.py"]},\n'
             ' {"id": "T2", "title": "UI", "priority": "P1", "size": "S", "depends_on": ["T1"], "files": ["ui/a.tsx"]}\n'
             ']}\n```\n')

    def issue9(self, lane="standard", body=None):
        self._plain(9, labels=[f"lane:{lane}"])
        s = self.st()
        s["issues"]["9"]["body"] = self.BLOCK if body is None else body
        s["issues"]["9"]["title"] = "Move a part"
        json.dump(s, open(self.state, "w"))

    def tasks(self):
        return [i for i in self.st()["issues"].values() if "task" in i["labels"]]

    def test_tasks_from_issue_body(self):
        self.issue9()
        self.fx("tasks", "--issue", "9")
        ts = self.tasks()
        self.assertEqual(len(ts), 2)
        for t in ts:
            self.assertIn("lane:standard", t["labels"])
            self.assertIn("factory", t["labels"])
        self.assertTrue(os.path.exists(os.path.join(self.dir, "docs/factory/issue-plans/issue-9.md")))
        plan_issue = next(i for i in self.st()["issues"].values() if "plan" in i["labels"])
        self.assertIn([9, plan_issue["id"]], self.st()["subs"])
        self.assertIn("https://github.com/acme/app/issues/9", plan_issue["body"])
        self.assertEqual(self.st()["issues"]["9"]["body"], self.BLOCK, "the issue's spec is never overwritten")

    def test_tasks_from_issue_without_block(self):
        self.issue9(body="## Spec\nno block")
        p = self.fx("tasks", "--issue", "9", ok=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("issue #9 has no fx-tasks block in its ## Spec section", p.stderr)

    def test_spec_from_copies_lane(self):
        self.issue9()
        self.fx("spec", "spec.md", "--from", "9")
        spec = next(i for i in self.st()["issues"].values() if "spec" in i["labels"])
        self.assertIn("lane:standard", spec["labels"])

    def test_tasks_inherit_lane_via_spec_parent(self):
        self.issue9(lane="full")
        self.fx("spec", "spec.md", "--from", "9")
        spec = next(i for i in self.st()["issues"].values() if "spec" in i["labels"])
        self.fx("tasks", self.plan, "--spec", str(spec["number"]))
        for t in self.tasks():
            self.assertIn("lane:full", t["labels"])

    def test_tasks_without_lane_unchanged(self):
        self.fx("tasks", self.plan)
        for t in self.tasks():
            self.assertFalse([l for l in t["labels"] if l.startswith("lane:")])


class LaneFinalFixTest(FxBase):
    """Regression tests for the final whole-branch review findings (C1, C2, I1–I5, M1)."""
    BLOCK = LaneTasksTest.BLOCK

    def status(self, n):
        import re as _re
        cs = [c for c in self.st().get("issue_comments", []) if c["issue"] == str(n) and "<!-- fx:status " in c["body"]]
        return json.loads(_re.search(r"<!-- fx:status (.*?) -->", cs[-1]["body"], _re.S).group(1)) if cs else None

    def set_status(self, n, d):
        s = self.st()
        for c in s["issue_comments"]:
            if c["issue"] == str(n) and "<!-- fx:status " in c["body"]:
                c["body"] = "<!-- fx:status " + json.dumps(d) + " -->"
        json.dump(s, open(self.state, "w"))

    def test_c1_standard_tasks_visible_to_ready_context_brief(self):
        self._plain(9, labels=["lane:standard"])
        s = self.st(); s["issues"]["9"]["body"] = self.BLOCK; json.dump(s, open(self.state, "w"))
        self.fx("tasks", "--issue", "9")
        t1 = next(i["number"] for i in self.st()["issues"].values() if i["title"].startswith("[T1]"))
        self.assertIn(f"#{t1}", self.fx("ready").stdout)
        self.fx("context", str(t1))
        self.fx("brief", str(t1), "--role", "build")
        self.assertTrue(os.path.exists(os.path.join(self.dir, "docs/factory/issue-plans/issue-9.fx.json")))

    def test_c2_quick_issue_is_a_buildable_task(self):
        self._plain(5)
        self.fx("intake", "5", "--lane", "quick", "--why", "typo")
        self.assertIn("#5", self.fx("ready").stdout)
        self.fx("context", "5")
        self.fx("brief", "5", "--role", "build")

    def test_i1_wrong_types_in_status_do_not_crash(self):
        self._plain(5, labels=["lane:quick", "factory"])
        self.patch_state(closing=[5], files=[{"filename": "a.py"}])
        self.fx("intake", "5", "--lane", "quick", "--why", "x")
        self.set_status(5, {"lane": "quick", "rounds": {"review": "1"}, "prs": None, "events": "x", "clock_base": "now"})
        out = self.fx("next", "77").stdout
        self.assertIn("next #77:", out)
        open(os.path.join(self.dir, "f.json"), "w").write('{"summary":"ok","findings":[]}')
        self.fx("review-post", "77", "f.json")
        self.assertEqual(self.status(5)["rounds"]["review"], 2)   # "1" is read as 1, then one more round
        self.assertIsInstance(self.status(5)["prs"], list)

    def test_i2_unreadable_comments_never_post_a_second_status(self):
        self._plain(5, labels=["lane:quick", "factory"])
        self.patch_state(closing=[5], files=[{"filename": "a.py"}])
        self.fx("intake", "5", "--lane", "quick", "--why", "x")
        open(os.path.join(self.dir, "f.json"), "w").write('{"summary":"ok","findings":[]}')
        self.patch_state(comments_fail=True)
        p = self.fx("review-post", "77", "f.json", ok=None)
        self.assertIn("status: not updated", p.stdout)
        self.patch_state(comments_fail=False)
        self.assertEqual(len([c for c in self.st()["issue_comments"] if "<!-- fx:status " in c["body"]]), 1)

    def test_i3_budget_follows_the_current_label(self):
        self._plain(5)
        self.patch_state(closing=[5], files=[{"filename": "a.py"}])
        self.fx("intake", "5", "--lane", "quick", "--why", "x")
        s = self.st(); s["issues"]["5"]["labels"] = ["factory", "lane:full"]; json.dump(s, open(self.state, "w"))
        d = self.status(5); d["clock_base"] -= 2 * 3600; self.set_status(5, d)  # past quick's 1h, inside full's 8h
        self.assertNotIn("ask-owner", self.fx("next", "77").stdout)

    def test_i4_task_rounds_roll_up_to_the_intake_issue(self):
        self._plain(9, labels=["lane:standard"])
        s = self.st(); s["issues"]["9"]["body"] = self.BLOCK; json.dump(s, open(self.state, "w"))
        self.fx("intake", "9", "--lane", "standard", "--why", "x")
        self.fx("tasks", "--issue", "9")
        t1 = next(i["number"] for i in self.st()["issues"].values() if i["title"].startswith("[T1]"))
        self.patch_state(closing=[t1], files=[{"filename": "api/a.py"}])
        open(os.path.join(self.dir, "f.json"), "w").write('{"summary":"ok","findings":[]}')
        self.fx("review-post", "77", "f.json")
        self.assertEqual(self.status(9)["rounds"]["review"], 1)   # rounds roll up; the parent is bounded by its clock

    def test_i5_next_names_the_risk_reason_and_unreadable_file(self):
        self._plain(5, labels=["lane:quick", "factory"])
        self.patch_state(closing=[5], files=[{"filename": "meetings/a.py"}])
        self.write(".factory/risk.json", json.dumps({"areas": {"user-data": {"paths": ["meetings/**"]}}}))
        self.assertIn("(risk: user-data, meetings/a.py); label says quick", self.fx("next", "77").stdout)
        self.write(".factory/risk.json", "{")
        self.assertIn("risk.json unreadable", self.fx("next", "77").stdout)

    def test_m1_risk_lists_must_be_lists_of_strings(self):
        self._plain(5)
        for bad in ({"areas": {"a": {"patterns": "x"}}}, {"areas": {"a": {"paths": "meetings/**"}}},
                    {"areas": {"a": {"paths": [None]}}}):
            self.write(".factory/risk.json", json.dumps(bad))
            p = self.fx("intake", "5", "--lane", "standard", "--why", "x", ok=False)
            self.assertIn("list of strings", p.stderr)


class LaneReviewFixTest(FxBase):
    """PR #57 review threads."""
    BLOCK = LaneTasksTest.BLOCK

    def status(self, n):
        import re as _re
        cs = [c for c in self.st().get("issue_comments", []) if c["issue"] == str(n) and "<!-- fx:status " in c["body"]]
        return json.loads(_re.search(r"<!-- fx:status (.*?) -->", cs[-1]["body"], _re.S).group(1)) if cs else None

    def test_marker_survives_arrow_in_text(self):
        self._plain(5)
        self.fx("intake", "5", "--lane", "quick", "--why", "a --> b")
        self.fx("intake", "5", "--extend", "--owner", "--why", "ok")
        d = self.status(5)
        self.assertEqual(d["why"], "a --> b")
        self.assertEqual(d["extra"], 1)

    def test_marker_text_in_why_cannot_spoof_status(self):
        self._plain(5)
        self.fx("intake", "5", "--lane", "quick", "--why", "see <!-- fx:status {} --> here")
        self.fx("intake", "5", "--extend", "--owner", "--why", "ok")
        import re as _re
        body = [c for c in self.st()["issue_comments"] if "fx:status" in c["body"]][-1]["body"]
        d = json.loads(_re.findall(r"<!-- fx:status (.*?) -->", body, _re.S)[-1])
        self.assertEqual(d["lane"], "quick")
        self.assertEqual(d["extra"], 1)
        self.assertEqual(body.count("<!-- fx:status "), 1, "visible text never opens a second marker")

    def _three_tasks(self):
        block = self.BLOCK.replace(
            ' {"id": "T2", "title": "UI", "priority": "P1", "size": "S", "depends_on": ["T1"], "files": ["ui/a.tsx"]}\n',
            ' {"id": "T2", "title": "UI", "priority": "P1", "size": "S", "depends_on": [], "files": ["ui/a.tsx"]},\n'
            ' {"id": "T3", "title": "Docs", "priority": "P1", "size": "S", "depends_on": [], "files": ["d.md"]}\n')
        self._plain(9, labels=["lane:standard"])
        s = self.st(); s["issues"]["9"]["body"] = block; json.dump(s, open(self.state, "w"))
        self.fx("intake", "9", "--lane", "standard", "--why", "x")
        self.fx("tasks", "--issue", "9")
        return sorted(i["number"] for i in self.st()["issues"].values() if "task" in i["labels"])

    def test_parent_rounds_do_not_trip_on_healthy_tasks(self):
        tasks = self._three_tasks()
        open(os.path.join(self.dir, "qa.json"), "w").write(json.dumps({"checks": [{"name": "x", "kind": "e2e", "status": "pass"}]}))
        for t in tasks:
            self.patch_state(closing=[t], files=[{"filename": "a.py"}])
            self.fx("qa-post", "77", "qa.json", ok=None)
        self.assertEqual(self.status(9)["rounds"]["qa"], 3)
        self.assertNotIn("ask-owner", self.fx("next", "77").stdout)

    def test_parent_clock_still_bounds_the_feature(self):
        tasks = self._three_tasks()
        self.patch_state(closing=[tasks[0]], files=[{"filename": "a.py"}])
        s = self.st()
        import re as _re
        for c in s["issue_comments"]:
            if c["issue"] == "9" and "<!-- fx:status " in c["body"]:
                d = json.loads(_re.search(r"<!-- fx:status (.*?) -->", c["body"], _re.S).group(1))
                d["clock_base"] -= 4 * 3600
                c["body"] = "<!-- fx:status " + json.dumps(d) + " -->"
        json.dump(s, open(self.state, "w"))
        out = self.fx("next", "77").stdout
        self.assertIn("ask-owner", out)
        self.assertIn("#9", out)

    def test_tasks_issue_needs_a_lane(self):
        self._plain(9)
        s = self.st(); s["issues"]["9"]["body"] = self.BLOCK; json.dump(s, open(self.state, "w"))
        p = self.fx("tasks", "--issue", "9", ok=False)
        self.assertIn("run fx intake 9 --lane standard first", p.stderr)


class RiskFromOriginTest(SidecarSourceTest):
    """#59: risk.json comes from origin/<default> when it is there; the working tree is only a fallback."""
    def lane_of_77(self):
        env = dict(os.environ, FX_GH=FAKE, FAKE_GH_STATE=self.state, FX_WRITE_DELAY="0",
                   XDG_CONFIG_HOME=os.path.join(self.dir, "xdg"))
        code = ("import sys,json; sys.argv=['fx']; exec(open(%r).read().split('\\nif __name__')[0]); "
                "print(json.dumps(pr_lane(77)))") % FX
        p = subprocess.run([sys.executable, "-c", code], cwd=self.dir, capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout.strip().splitlines()[-1])

    def setup_pr(self):
        self._plain(5, labels=["lane:quick", "factory"])
        self.patch_state(closing=[5], files=[{"filename": "meetings/a.py"}])

    def test_merged_risk_json_wins_over_a_stale_working_tree(self):
        self.write(".factory/risk.json", json.dumps({"areas": {"user-data": {"paths": ["meetings/**"]}}}))
        self.origin()
        self.write(".factory/risk.json", json.dumps({"areas": {}}))   # stale or edited local copy
        self.setup_pr()
        self.assertEqual(self.lane_of_77()[0], "full")

    def test_local_file_used_when_origin_has_none(self):
        self.origin()
        self.write(".factory/risk.json", json.dumps({"areas": {"user-data": {"paths": ["meetings/**"]}}}))
        self.setup_pr()
        self.assertEqual(self.lane_of_77()[0], "full")

    def test_bad_json_on_origin_fails_closed(self):
        self.write(".factory/risk.json", "{")
        self.origin()
        self.write(".factory/risk.json", json.dumps({"areas": {}}))   # a valid local copy must not win
        self.setup_pr()
        self.assertEqual(self.lane_of_77(), ["full", ["risk.json unreadable"], [5]])

    def test_intake_warns_when_neither_has_one(self):
        self.origin()
        self._plain(6)
        out = self.fx("intake", "6", "--lane", "quick", "--why", "x").stdout
        self.assertIn("no .factory/risk.json — lanes will not upgrade from the diff", out)

    def test_fetch_warning_is_not_board_specific(self):
        self.write(".factory/risk.json", json.dumps({"areas": {}}))
        self.origin()
        subprocess.run(["git", "remote", "set-url", "origin", self.dir + "-gone"], cwd=self.dir, check=True)
        self._plain(6)
        out = self.fx("intake", "6", "--lane", "quick", "--why", "x").stdout
        self.assertIn("⚠️ fx: could not fetch origin/main; using the last fetched copy", out)

    def test_intake_warns_only_when_neither_has_one(self):
        self.write(".factory/risk.json", json.dumps({"areas": {"user-data": {"paths": ["meetings/**"]}}}))
        self.origin()
        os.remove(os.path.join(self.dir, ".factory/risk.json"))
        self._plain(6)
        out = self.fx("intake", "6", "--lane", "quick", "--why", "x").stdout
        self.assertNotIn("no .factory/risk.json", out)



QA_MAP = {"runner": "t {tests}", "full": "t", "always": ["GuardTest"], "ignore": ["docs/**"],
          "rules": [{"name": "next", "patterns": ["def _?next_stage\\b"], "tests": ["NextTest"], "groups": ["acceptance"]},
                    {"name": "tests", "paths": ["tests/test_fx.py"], "enclosing": "^class (\\w+)\\("},
                    {"name": "release", "paths": ["**/plugin.json"], "tests": ["*"]}]}
TEST_SRC = "class NextTest(X):\n    def a(self):\n        pass\n"


def _no_read(path):
    raise AssertionError(f"unexpected read of {path}")


class QaScopeTest(FxBase):
    """Blast-radius QA: .factory/qa-map.json -> the tests and groups a PR's changes can reach."""
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_fx_module("fx_qa_scope_mod")

    def radius(self, files, read=_no_read):
        return self.mod.qa_radius(files, QA_MAP, read)

    def test_path_rule_covers(self):
        r = self.radius([{"filename": "tests/test_fx.py", "patch": "@@ -2,1 +2,2 @@ class NextTest(X):\n+        x = 1"}],
                        read=lambda p: TEST_SRC)
        self.assertIsNone(r["full"])
        self.assertEqual(r["tests"], {"NextTest"})

    def test_pattern_on_header_covers(self):
        r = self.radius([{"filename": "scripts/fx", "patch": "@@ -10,2 +10,3 @@ def _next_stage(f):\n+    y"}])
        self.assertIsNone(r["full"])
        self.assertEqual(r["tests"], {"NextTest"})
        self.assertEqual(r["groups"], {"acceptance"})

    def test_one_unmatched_hunk_is_full(self):
        patch = "@@ -10,2 +10,3 @@ def _next_stage(f):\n+    y\n@@ -90,2 +91,3 @@ def cmd_brief(a):\n+    z"
        self.assertEqual(self.radius([{"filename": "scripts/fx", "patch": patch}])["full"],
                         "unmapped: scripts/fx@cmd_brief")

    def test_hunk_without_header_uses_lines(self):
        self.assertIsNone(self.radius([{"filename": "scripts/fx", "patch": "@@ -1 +1 @@\n+def next_stage(x):"}])["full"])
        self.assertEqual(self.radius([{"filename": "scripts/fx", "patch": "@@ -1 +1 @@\n+zzz"}])["full"],
                         "unmapped: scripts/fx@line 1")

    def test_removed_lines_count(self):
        self.assertIsNone(self.radius([{"filename": "scripts/fx", "patch": "@@ -1,2 +1 @@\n-def next_stage(x):"}])["full"])

    def test_no_patch_is_full(self):
        self.assertEqual(self.radius([{"filename": "scripts/fx"}])["full"], "no patch: scripts/fx")

    def test_ignored_needs_nothing(self):
        r = self.radius([{"filename": "docs/a.md"}])
        self.assertIsNone(r["full"])
        self.assertEqual(r["tests"], set())

    def test_map_edit_is_full(self):
        self.assertEqual(self.radius([{"filename": ".factory/qa-map.json", "patch": "+{}"}])["full"], "map edited")

    def test_star_rule_is_full(self):
        self.assertEqual(self.radius([{"filename": "x/plugin.json", "patch": "+1"}])["full"], "rule release: *")

    def test_enclosing_no_match_is_full(self):
        f = [{"filename": "tests/test_fx.py", "patch": "@@ -1 +1,2 @@\n+x = 1"}]
        self.assertEqual(self.radius(f, read=lambda p: "def f():\n    pass\n")["full"], "unmapped: tests/test_fx.py@line 1")

        def boom(p):
            raise self.mod.FxError("404")
        self.assertEqual(self.radius(f, read=boom)["full"], "cannot read tests/test_fx.py")

    def test_hunks_parse(self):
        self.assertEqual(self.mod.hunks("@@ -3,2 +5,4 @@ def g(a):\n x\n+y\n-z\n\\ No newline at end of file"),
                         [{"start": 5, "header": "def g(a):", "lines": ["y", "z"],
                           "body": [(" ", "x", 5), ("+", "y", 6), ("-", "z", 7)]}])

    def test_hunks_keep_plus_minus_lines(self):
        h = self.mod.hunks("@@ -1,2 +1,2 @@\n+++i\n--- sql\n\\ No newline at end of file")
        self.assertEqual(h[0]["lines"], ["++i", "-- sql"])

    def test_helper_after_class_is_full(self):
        src = "class NextTest(X):\n    def a(self):\n        pass\n\ndef helper():\n    return 1\n"
        f = [{"filename": "tests/test_fx.py", "patch": "@@ -5,2 +5,2 @@ class NextTest(X):\n def helper():\n-    return 1\n+    return 2"}]
        self.assertTrue(self.radius(f, read=lambda p: src)["full"].startswith("unmapped: tests/test_fx.py"))

    def test_new_class_in_hunk_is_covered_by_its_name(self):
        src = "class NextTest(X):\n    def a(self):\n        pass\n\nclass B(X):\n    def b(self):\n        pass\n"
        f = [{"filename": "tests/test_fx.py", "patch": "@@ -3,1 +3,5 @@ class NextTest(X):\n         pass\n+\n+class B(X):\n+    def b(self):\n+        pass"}]
        r = self.radius(f, read=lambda p: src)
        self.assertIsNone(r["full"])
        self.assertEqual(r["tests"], {"NextTest", "B"})  # the added blank line sits in NextTest's body

    def test_header_def_is_not_the_changed_def(self):
        hd = "@@ -10,3 +10,4 @@ def _next_stage(f):\n"
        self.assertEqual(self.radius([{"filename": "scripts/fx", "patch": hd + " def cmd_other(a):\n+    danger()"}])["full"],
                         "unmapped: scripts/fx@cmd_other")
        self.assertEqual(self.radius([{"filename": "scripts/fx", "patch": hd + " x\n+def cmd_other(): danger()"}])["full"],
                         "unmapped: scripts/fx@cmd_other")

    def test_column0_line_resets_definition(self):
        f = [{"filename": "scripts/fx", "patch": "@@ -10,2 +10,3 @@ def _next_stage(f):\n+X = 1"}]
        self.assertEqual(self.radius(f)["full"], "unmapped: scripts/fx@line 10")
        f = [{"filename": "scripts/fx", "patch": "@@ -10,2 +10,3 @@ def _next_stage(f):\n X = 1\n+    y"}]
        self.assertEqual(self.radius(f)["full"], "unmapped: scripts/fx@line 11")

    def test_blank_changed_lines_need_coverage(self):
        f = [{"filename": "scripts/fx", "patch": "@@ -10,1 +10,2 @@ def _next_stage(f):\n+"}]
        self.assertIsNone(self.radius(f)["full"])
        f = [{"filename": "scripts/fx", "patch": "@@ -10,1 +10,2 @@ def _next_stage(f):\n X = 1\n+"}]
        self.assertEqual(self.radius(f)["full"], "unmapped: scripts/fx@line 11")

    def test_map_rename_away_is_full(self):
        f = [{"filename": "old.json", "previous_filename": ".factory/qa-map.json", "patch": "+{}"}]
        self.assertEqual(self.radius(f)["full"], "map edited")

    BASE_SRC = ("class Base(X):\n    def helper(self):\n        return 1\n\n"
                "class NextTest(Base):\n    def test_a(self):\n        pass\n")

    def test_base_class_edit_is_full(self):
        # a class other head classes inherit from reaches all of them: decided in code, not listed in the map
        f = [{"filename": "tests/test_fx.py", "patch": "@@ -3,1 +3,1 @@ class Base(X):\n-        return 1\n+        return 2"}]
        self.assertEqual(self.radius(f, read=lambda p: self.BASE_SRC)["full"],
                         "base class Base: tests/test_fx.py@Base")
        f = [{"filename": "tests/test_fx.py", "patch": "@@ -6,1 +6,1 @@ class NextTest(Base):\n-        pass\n+        x = 1"}]
        r = self.radius(f, read=lambda p: self.BASE_SRC)
        self.assertIsNone(r["full"])
        self.assertEqual(r["tests"], {"NextTest"})

    def test_deleted_class_is_full(self):
        # head has no GuardTest: the removed lines must not name a class that no longer exists
        src = "class NextTest(X):\n    def a(self):\n        pass\n"
        f = [{"filename": "tests/test_fx.py",
              "patch": "@@ -3,5 +3,1 @@ class NextTest(X):\n         pass\n-\n-class GuardTest(X):\n-    def b(self):\n-        pass"}]
        self.assertEqual(self.radius(f, read=lambda p: src)["full"], "GuardTest is not a class at head: tests/test_fx.py")

    def test_renamed_class_is_full(self):
        src = "class GuardTest2(X):\n    def b(self):\n        pass\n"
        f = [{"filename": "tests/test_fx.py", "patch": "@@ -1,1 +1,1 @@\n-class GuardTest(X):\n+class GuardTest2(X):"}]
        self.assertEqual(self.radius(f, read=lambda p: src)["full"], "GuardTest is not a class at head: tests/test_fx.py")

    def test_removed_body_lines_name_the_head_class(self):
        # a removed method sits at its head position: the class above it at head encloses it
        src = "class NextTest(X):\n    def a(self):\n        pass\n"
        f = [{"filename": "tests/test_fx.py", "patch": "@@ -3,3 +3,1 @@ class NextTest(X):\n         pass\n-    def b(self):\n-        pass"}]
        r = self.radius(f, read=lambda p: src)
        self.assertIsNone(r["full"])
        self.assertEqual(r["tests"], {"NextTest"})

    def test_class_header_edit_keeps_its_name(self):
        src = "class NextTest(Y):\n    def a(self):\n        pass\n"
        f = [{"filename": "tests/test_fx.py", "patch": "@@ -1,1 +1,1 @@\n-class NextTest(X):\n+class NextTest(Y):"}]
        r = self.radius(f, read=lambda p: src)
        self.assertIsNone(r["full"])
        self.assertEqual(r["tests"], {"NextTest"})

    def test_nested_def_does_not_cover_the_outer_function(self):
        # a nested def with a mapped name must not make the rest of an unmapped function look covered
        qmap = dict(QA_MAP, rules=[{"name": "fin", "patterns": ["def (finish)\\b"], "tests": ["RunTest"]}])
        patch = "@@ -90,3 +90,4 @@ def cmd_brief(a):\n     def finish():\n         pass\n+    danger()"
        self.assertEqual(self.mod.qa_radius([{"filename": "scripts/fx", "patch": patch}], qmap, _no_read)["full"],
                         "unmapped: scripts/fx@cmd_brief")

    # ---- fx qa-scope (CLI) ----
    A, Q, F, H = "aaa0000aaa1111", "bbb0000bbb2222", "fff0000ccc3333", "ddd0000ddd4444"
    HUNK = {"filename": "scripts/fx", "patch": "@@ -10,2 +10,3 @@ def _next_stage(f):\n+    y"}

    def pr77(self, files=None, lane="lane:quick", qmap=True, commits=None, compare=None, statuses=()):
        self._plain(5, labels=[lane, "factory"])
        if qmap:
            self.write(".factory/qa-map.json", json.dumps(QA_MAP))
        commits = commits or [self.A, self.Q, self.H]
        self.patch_state(closing=[5], files=[self.HUNK] if files is None else files, head=self.H,
                         commits=[{"oid": c, "messageHeadline": "c"} for c in commits], compare=compare or {})
        for sha, state in statuses:
            s = self.st()
            s.setdefault("statuses", []).append({"context": "factory/qa", "state": state, "sha": sha})
            json.dump(s, open(self.state, "w"))

    def scope(self, *extra):
        return self.fx("qa-scope", "77", *extra).stdout

    def reviewed77(self, **kw):
        self.pr77(**kw)
        open(os.path.join(self.dir, "f.json"), "w").write('{"summary":"ok","findings":[]}')
        self.fx("review-post", "77", "f.json")

    def test_next_cli_prints_radius(self):
        self.reviewed77()
        out = self.fx("next", "77").stdout
        self.assertIn("radius 2 tests (fx qa-scope 77)", out)

    def test_next_cli_scope_error_falls_back_to_lane_text(self):
        self.reviewed77()
        self.write(".factory/qa-map.json", "{not json")
        p = self.fx("next", "77")
        self.assertIn("qa \u2014 first QA run on ddd0000 \u2014 lane quick: test suite + 1 smoke e2e", p.stdout)
        self.assertIn("; qa-scope: .factory/qa-map.json", p.stdout)

    def test_next_cli_scope_error_silent_on_non_qa_stage(self):
        self.pr77()
        self.write(".factory/qa-map.json", "{not json")
        out = self.fx("next", "77").stdout
        self.assertIn("next #77: review", out)
        self.assertNotIn("qa-scope", out)

    def test_next_cli_without_map_is_lane_text(self):
        self.reviewed77(qmap=False)
        self.assertIn("lane quick: test suite + 1 smoke e2e", self.fx("next", "77").stdout)

    def test_scope_radius_whole_pr(self):
        self.pr77()
        out = self.scope()
        self.assertTrue(out.startswith("qa-scope #77: radius \u2014 whole PR (1 files) \u00b7 scope#"), out)
        self.assertIn("run: t GuardTest NextTest", out)
        self.assertIn("groups: acceptance", out)

    def test_scope_delta(self):
        self.pr77(compare={f"{self.Q}...{self.H}": {"status": "ahead", "files": [self.HUNK]}},
                  statuses=[(self.Q, "success")])
        self.assertIn(f"radius \u2014 delta from {self.Q[:7]}", self.scope())
        d = json.loads(self.scope("--json"))
        self.assertEqual((d["mode"], d["base"], d["pr"]), ("radius", self.Q, 77))

    def test_radius_without_groups_dispatches_acceptance(self):
        # review PR #61: a radius whose rules carry no groups must still hand the run: command to a group agent
        src = "class NextTest(X):\n    def a(self):\n        pass\n"
        self.pr77(files=[{"filename": "tests/test_fx.py", "patch": "@@ -2,1 +2,2 @@ class NextTest(X):\n+        x = 1"}])
        self.patch_state(repos={"acme/app": {"files": {"tests/test_fx.py": src}}})
        d = json.loads(self.scope("--json"))
        self.assertEqual((d["mode"], d["tests"], d["groups"]), ("radius", ["GuardTest", "NextTest"], ["acceptance"]))
        self.assertIn("groups: acceptance", self.scope())

    def test_qa_post_with_map_refuses_results_that_ran_nothing(self):
        self.pr77()
        d = json.loads(self.scope("--json"))
        for checks in ([], [{"name": "n", "status": "skip"}]):
            p = self.post77(dict(self.RES, scope=d["id"], checks=checks), ok=None)
            self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
            self.assertIn("ran nothing", p.stderr)
            self.assertNotIn("Traceback", p.stderr)
            self.assertEqual(self.qa_statuses(), [])
            self.assertEqual(self.st().get("issue_comments", []), [])

    def qa_chain77(self, n):
        """n QA passes before the head: chain[0] a plain pass, each later one a delta from the one before."""
        chain = [f"{i:07x}" + "0" * 7 for i in range(1, n + 1)]
        cmp = {f"{chain[i - 1]}...{chain[i]}": {"status": "ahead"} for i in range(1, n)}
        cmp[f"{chain[-1]}...{self.H}"] = {"status": "ahead", "files": [self.HUNK]}
        self.pr77(commits=chain + [self.H], compare=cmp)
        s = self.st()
        s["statuses"] = [{"context": "factory/qa", "state": "success", "sha": sha,
                          "description": "plain pass" if i == 0 else
                          f"1 passed · delta from {chain[i - 1][:7]} · cases#deadbeefdeadbeefdeadbeef"}
                         for i, sha in enumerate(chain)]
        json.dump(s, open(self.state, "w"))
        return chain

    def test_delta_base_the_gate_would_reject_scopes_whole_pr(self):
        # review PR #61: a delta on top of a 20-link chain is a 21-link chain the gate rejects -> whole PR, no base
        self.qa_chain77(21)
        d = json.loads(self.scope("--json"))
        self.assertEqual((d["mode"], d["base"], d["reason"]), ("radius", None, "whole PR"))

    def test_delta_base_the_gate_accepts_keeps_delta(self):
        chain = self.qa_chain77(20)  # the new head would be the 20th link: still accepted
        d = json.loads(self.scope("--json"))
        self.assertEqual((d["mode"], d["base"]), ("radius", chain[-1]))

    def test_delta_base_with_a_broken_link_scopes_whole_pr(self):
        self.qa_chain77(3)
        s = self.st()
        s["statuses"][1]["state"] = "failure"  # a link overwritten after the fact
        json.dump(s, open(self.state, "w"))
        d = json.loads(self.scope("--json"))
        self.assertEqual((d["base"], d["reason"]), (None, "whole PR"))

    def test_next_without_map_never_computes_a_scope(self):
        # review PR #61: no map -> fx next is v0.9.1: no qa_scope (no pr_lane re-reads, no "; qa-scope:" text)
        self.reviewed77(qmap=False)
        env = dict(os.environ, FX_GH=FAKE, FAKE_GH_STATE=self.state, FX_WRITE_DELAY="0",
                   XDG_CONFIG_HOME=os.path.join(self.dir, "xdg"))
        code = ("import sys,argparse; sys.argv=['fx']; exec(open(%r).read().split('\\nif __name__')[0]); "
                "qa_scope = lambda *a, **k: sys.exit('qa_scope called'); "
                "cmd_next(argparse.Namespace(pr=77))") % FX
        p = subprocess.run([sys.executable, "-c", code], cwd=self.dir, capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("qa \u2014 first QA run on ddd0000 \u2014 lane quick: test suite + 1 smoke e2e", p.stdout)
        self.assertNotIn("qa-scope", p.stdout)

    def test_scope_prints_why(self):
        # spec §2: which change pulled in which tests, one entry per rule + location
        two = {"filename": "scripts/fx", "patch": "@@ -10,2 +10,4 @@ def _next_stage(f):\n+    y\n+    z"}
        self.pr77(files=[two])
        out = self.scope()
        self.assertIn("\nwhy: next (scripts/fx@_next_stage)\n", out + "\n")
        self.assertEqual(json.loads(self.scope("--json"))["why"], ["next (scripts/fx@_next_stage)"])

    def test_scope_why_is_capped(self):
        m = self.mod
        self.assertEqual(m.qa_why_line([f"r{i} (f@g)" for i in range(12)] + ["r0 (f@g)"]),
                         "why: " + ", ".join(f"r{i} (f@g)" for i in range(10)) + ", …")

    def test_rewritten_base_uses_whole_pr(self):
        self.pr77(compare={f"{self.Q}...{self.H}": {"status": "diverged", "files": []}},
                  statuses=[(self.Q, "success")])
        self.assertIn("whole PR", self.scope())

    def test_failed_after_pass_adds_note(self):
        self.pr77(commits=[self.A, self.Q, self.F, self.H],
                  compare={f"{self.Q}...{self.H}": {"status": "ahead", "files": [self.HUNK]}},
                  statuses=[(self.Q, "success"), (self.F, "failure")])
        out = self.scope()
        self.assertIn(f"+ re-run the checks that failed on {self.F[:7]}", out)
        self.assertIn(f"delta from {self.Q[:7]}", out)

    def test_pending_after_pass_is_not_a_failure(self):
        # a QA run still in progress is not a verdict: no re-run note
        self.pr77(commits=[self.A, self.Q, self.F, self.H],
                  compare={f"{self.Q}...{self.H}": {"status": "ahead", "files": [self.HUNK]}},
                  statuses=[(self.Q, "success"), (self.F, "pending")])
        out = self.scope()
        self.assertNotIn("re-run the checks", out)
        self.assertIn(f"delta from {self.Q[:7]}", out)

    def test_failure_older_than_the_pass_adds_no_note(self):
        self.pr77(commits=[self.A, self.F, self.Q, self.H],
                  compare={f"{self.Q}...{self.H}": {"status": "ahead", "files": [self.HUNK]}},
                  statuses=[(self.Q, "success"), (self.F, "failure")])
        self.assertNotIn("re-run the checks", self.scope())

    def test_scope_id_is_sha256_of_mode_base_tests_groups(self):
        # spec §2: first 8 hex of sha256 over the canonical {mode, base, tests, groups}
        self.pr77()
        d = json.loads(self.scope("--json"))
        blob = json.dumps({k: d[k] for k in ("mode", "base", "tests", "groups")}, sort_keys=True)
        self.assertEqual(d["id"], "scope#" + hashlib.sha256(blob.encode()).hexdigest()[:8])

    def test_full_lane_is_full(self):
        self.pr77(lane="lane:full")
        out = self.scope()
        self.assertIn("full \u2014 lane full", out)
        self.assertIn("run: t\n", out)

    def test_unmapped_is_full(self):
        patch = self.HUNK["patch"] + "\n@@ -90,2 +91,3 @@ def cmd_brief(a):\n+    z"
        self.pr77(files=[{"filename": "scripts/fx", "patch": patch}])
        self.assertIn("full \u2014 unmapped: scripts/fx@cmd_brief", self.scope())

    def test_no_map_is_lane(self):
        self.pr77(qmap=False)
        self.assertEqual(self.scope().strip(),
                         "qa-scope #77: lane \u2014 no .factory/qa-map.json; lane quick: test suite + 1 smoke e2e")

    def test_empty_file_list_is_full(self):
        self.pr77(files=[])
        self.assertIn("full \u2014 no changed files listed", self.scope())

    def test_compare_cap_is_full(self):
        many = [{"filename": f"docs/{i}.md"} for i in range(300)]
        self.pr77(compare={f"{self.Q}...{self.H}": {"status": "ahead", "files": many}},
                  statuses=[(self.Q, "success")])
        self.assertIn("full \u2014 compare lists 300 files", self.scope())
        self.assertIsNone(json.loads(self.scope("--json"))["base"])

    def test_full_after_a_pass_carries_no_delta(self):
        # a full run stands on its own: no base, so qa-post writes no "delta from" marker
        unmapped = {"filename": "scripts/fx", "patch": "@@ -90,2 +91,3 @@ def cmd_brief(a):\n+    z"}
        self.pr77(compare={f"{self.Q}...{self.H}": {"status": "ahead", "files": [unmapped]}},
                  statuses=[(self.Q, "success")])
        d = json.loads(self.scope("--json"))
        self.assertEqual((d["mode"], d["base"]), ("full", None))
        self.assertNotIn("delta from", self.scope())
        p = self.post77(dict(self.RES, scope=d["id"]))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("delta from", self.qa_statuses()[-1]["description"])

    def test_bad_runner_template_exits_3(self):
        self.reviewed77()
        for key in ("runner", "full"):
            self.write(".factory/qa-map.json", json.dumps(dict(QA_MAP, **{key: "cd ${ROOT} && t {tests}"})))
            p = self.fx("qa-scope", "77", ok=None)
            self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
            self.assertIn(f"{key} may only use the {{tests}} placeholder", p.stderr)
            self.assertNotIn("Traceback", p.stderr)
            n = self.fx("next", "77")
            self.assertIn("lane quick: test suite + 1 smoke e2e", n.stdout)
            self.assertIn("; qa-scope: .factory/qa-map.json", n.stdout)

    def test_scope_id_stable(self):
        m = _load_fx_module("fx_scope_id_mod")
        d = {"mode": "radius", "base": None, "failed": None, "tests": ["A"], "groups": [], "run": "t A"}
        self.assertEqual(m.scope_id(d), m.scope_id(dict(d)))
        self.assertRegex(m.scope_id(d), r"^scope#[0-9a-f]{8}$")
        self.assertNotEqual(m.scope_id(d), m.scope_id(dict(d, tests=["A", "B"])))

    # ---- fx qa-post binds results to the scope ----
    def post77(self, data, ok=None):
        open(os.path.join(self.dir, "qa.json"), "w").write(json.dumps(data))
        return self.fx("qa-post", "77", "qa.json", ok=ok)

    def qa_statuses(self):
        return [x for x in self.st().get("statuses", []) if x.get("context") == "factory/qa" and x.get("sha") == self.H]

    def delta77(self):
        self.pr77(compare={f"{self.Q}...{self.H}": {"status": "ahead", "files": [self.HUNK]}},
                  statuses=[(self.Q, "success")])

    RES = {"sha": H, "summary": "ok", "checks": [{"name": "n", "status": "pass"}]}

    def test_qa_post_needs_scope_with_map(self):
        self.pr77()
        p = self.post77(self.RES)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("run fx qa-scope", p.stderr)
        self.assertEqual(self.qa_statuses(), [])
        self.assertEqual(self.st().get("issue_comments", []), [])

    def test_qa_post_stale_scope(self):
        self.pr77()
        p = self.post77(dict(self.RES, scope="scope#00000000"))
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("results are for scope#00000000, the head's radius is scope#", p.stderr)
        self.assertEqual(self.qa_statuses(), [])
        self.assertEqual(self.st().get("issue_comments", []), [])

    def test_qa_post_delta_status(self):
        self.delta77()
        d = json.loads(self.scope("--json"))
        p = self.post77(dict(self.RES, scope=d["id"]))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        desc = self.qa_statuses()[-1]["description"]
        self.assertRegex(desc, rf" \u00b7 delta from {self.Q[:7]} \u00b7 cases#[0-9a-f]+$")
        body = [c["body"] for c in self.st()["issue_comments"] if "QA report" in c["body"]][-1]
        self.assertIn(f"**Scope:** radius \u2014 delta from {self.Q[:7]}", body)
        self.assertIn("run: t GuardTest NextTest", body)

    def test_qa_post_delta_status_fits_with_long_counts(self):
        self.delta77()
        d = json.loads(self.scope("--json"))
        checks = [{"name": f"c{i}", "status": "pass"} for i in range(1000)] + [{"name": "f", "status": "skip"}]
        p = self.post77(dict(self.RES, scope=d["id"], checks=checks), ok=None)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        desc = self.qa_statuses()[-1]["description"]
        self.assertLessEqual(len(desc), 139)
        self.assertIn(f"delta from {self.Q[:7]}", desc)
        self.assertRegex(desc, r"cases#[0-9a-f]+$")

    def test_qa_post_no_map_unchanged(self):
        self.pr77(qmap=False)
        p = self.post77(self.RES)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("delta", self.qa_statuses()[-1]["description"])

    def test_qa_post_whole_pr_scope_has_no_delta(self):
        self.pr77()
        d = json.loads(self.scope("--json"))
        self.assertEqual(self.post77(dict(self.RES, scope=d["id"])).returncode, 0)
        self.assertNotIn("delta", self.qa_statuses()[-1]["description"])

    def test_scope_must_be_string(self):
        self.pr77()
        p = self.post77(dict(self.RES, scope=5), ok=None)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("scope must be a string", p.stderr)

    def test_bad_map(self):
        self._plain(5, labels=["lane:quick", "factory"])
        self.patch_state(closing=[5], files=[self.HUNK], head=self.H)
        for bad in ("{", json.dumps({"always": "GuardTest"}), json.dumps({"rules": [{"name": "x", "patterns": ["("]}]})):
            self.write(".factory/qa-map.json", bad)
            p = self.fx("qa-scope", "77", ok=False)
            self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
            self.assertIn(".factory/qa-map.json", p.stderr)

    def test_commits_fail_in_scope_next_and_qa_post(self):
        """Failed commit pages make next wait, qa-scope exit 3 and qa-post exit 3 without posting.
        A read that fails only in qa-scope keeps the next-stage lane text and appends '; qa-scope: …'."""
        self.pr77(lane="lane:standard")
        self.patch_state(
            commits_fail=True,
            reviews=[{"id": 1, "state": "COMMENTED", "body": f"<!-- fx-review sha={self.H} -->",
                      "user": {"login": "factory-bot"}}],
            statuses=[],
            issue_comments=[],
        )
        p_scope = self.fx("qa-scope", "77", ok=None)
        self.assertEqual(p_scope.returncode, 3, p_scope.stdout + p_scope.stderr)
        self.assertEqual(len(p_scope.stderr.strip().splitlines()), 1, p_scope.stderr)
        self.assertIn("fx error:", p_scope.stderr)

        p_post = self.post77(dict(self.RES, scope="scope#00000000"), ok=None)
        self.assertEqual(p_post.returncode, 3, p_post.stdout + p_post.stderr)
        self.assertEqual(self.st()["statuses"], [])
        self.assertEqual(self.st().get("issue_comments", []), [])

        # Either commit page failing stops next before it selects a review or QA run.
        p_next_p1 = self.fx("next", "77")
        self.assertIn("next #77: wait — cannot read the PR's commit list:", p_next_p1.stdout)
        self.assertIn("— try again", p_next_p1.stdout)

        many = [{"oid": f"{i:014x}", "messageHeadline": f"c{i}"} for i in range(1, 100)]
        many.append({"oid": self.H, "messageHeadline": "reviewed"})
        many.append({"oid": "ddd44440000000", "messageHeadline": "after"})
        self.patch_state(commits_fail=False, commits_fail_page=2, commits=many)
        p_next_p2 = self.fx("next", "77")
        self.assertIn("next #77: wait — cannot read the PR's commit list:", p_next_p2.stdout)
        self.assertIn("— try again", p_next_p2.stdout)

        # With a passing base, only qa_scope tries to compare that base with the current head.
        self.patch_state(commits_fail_page=None, commits=many[:-1], compare_fail=[502, "Bad Gateway"],
                         statuses=[{"sha": many[-3]["oid"], "context": "factory/qa", "state": "success"}])
        p_next = self.fx("next", "77")
        self.assertIn("next #77: qa", p_next.stdout)
        self.assertIn("lane standard", p_next.stdout)
        self.assertIn("; qa-scope: cannot compare", p_next.stdout)


class QaMapOriginTest(SidecarSourceTest):
    def load(self):
        env = dict(os.environ, FX_GH=FAKE, FAKE_GH_STATE=self.state, FX_WRITE_DELAY="0",
                   XDG_CONFIG_HOME=os.path.join(self.dir, "xdg"))
        code = ("import sys,json; sys.argv=['fx']; exec(open(%r).read().split('\\nif __name__')[0]); "
                "print(json.dumps(load_qa_map()))") % FX
        return subprocess.run([sys.executable, "-c", code], cwd=self.dir, capture_output=True, text=True, env=env)

    def test_origin_map_wins(self):
        self.write(".factory/qa-map.json", json.dumps(QA_MAP))
        self.origin()
        self.write(".factory/qa-map.json", json.dumps({"rules": []}))
        p = self.load()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout.strip().splitlines()[-1])["rules"], QA_MAP["rules"])

    def test_no_map_is_none(self):
        self.origin()
        p = self.load()
        self.assertEqual(p.stdout.strip().splitlines()[-1], "null")

    def test_bad_maps_raise(self):
        self.origin()
        for bad in ("{", json.dumps({"rules": [{"name": "x", "patterns": ["("]}]}), json.dumps({"always": "GuardTest"}),
                    json.dumps({"rules": [{"name": "x", "tests": "A"}]}), json.dumps([]),
                    json.dumps({"rules": [{"name": "x", "paths": ["a"], "enclosing": "^class \\w+"}]})):
            self.write(".factory/qa-map.json", bad)
            p = self.load()
            self.assertNotEqual(p.returncode, 0, bad)
            self.assertIn(".factory/qa-map.json", p.stderr, bad)


class RepoQaMapTest(unittest.TestCase):
    """The real .factory/qa-map.json can't rot silently: its names exist and probe edits get the right radius."""
    REPO = os.path.dirname(ROOT)

    @classmethod
    def setUpClass(cls):
        if not os.path.isdir(os.path.join(cls.REPO, ".factory")):
            raise unittest.SkipTest("the public copy has no .factory/")
        cls.mod = _load_fx_module("fx_repo_map_mod")
        with open(os.path.join(cls.REPO, ".factory", "qa-map.json"), encoding="utf-8") as f:
            cls.qmap = json.load(f)
        with open(FX, encoding="utf-8") as f:
            cls.fx_src = f.read()
        cls.tracked = subprocess.run(["git", "-C", cls.REPO, "ls-files"], capture_output=True, text=True).stdout.split()

    def read(self, path):
        with open(os.path.join(self.REPO, path), encoding="utf-8") as f:
            return f.read()

    def test_the_public_files_pass_the_leak_check(self):
        """The publish script's rules on the files as they are here: a hit shows before the merge, not when publishing."""
        loader = importlib.machinery.SourceFileLoader("fx_publish", os.path.join(self.REPO, "scripts", "publish_public.py"))
        pub = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(pub)
        found, checked = [], 0
        for path in self.tracked:
            full = os.path.join(self.REPO, path)
            if any(path == top or path.startswith(top + "/") for top in pub.PUBLIC) and os.path.exists(full):
                checked += 1
                with open(full, "rb") as f:
                    found += pub.leaks(path, f.read())
        self.assertGreater(checked, 20)
        self.assertEqual(found, [])

    def test_every_test_name_exists(self):
        names = list(self.qmap["always"]) + [t for r in self.qmap["rules"] for t in r.get("tests", []) if t != "*"]
        for name in names:
            cls, _, meth = name.partition(".")
            self.assertIn(cls, globals(), f"{name}: no such test class in test_fx.py")
            if meth:
                self.assertTrue(hasattr(globals()[cls], meth), f"{name}: no such test method")

    def test_every_pattern_names_a_top_level_def(self):
        defs = set(re.findall(r"^def (\w+)", self.fx_src, re.M))
        for r in self.qmap["rules"]:
            on_fx = "software-factory/scripts/fx" in r.get("paths", [])
            src = self.fx_src if on_fx else "\n".join(
                self.read(f) for f in self.tracked if any(self.mod._glob_hit(f, g) for g in r.get("paths", [])))
            for pat in r.get("patterns", []):
                self.assertTrue(pat.startswith("^"), f"{r['name']}: {pat} must be anchored")
                self.assertTrue(re.findall(pat, src, re.M), f"{r['name']}: {pat} matches nothing in its files")
                if not on_fx:
                    continue
                m = re.match(r"\^def \(([\w|]+)\)", pat)
                for fn in (m.group(1).split("|") if m else []):
                    self.assertIn(fn, defs, f"{r['name']}: {fn} is no top-level def in fx")

    def test_full_runs_every_test_file(self):
        here = self.read("software-factory/tests/test_fx.py")
        for f in sorted(os.listdir(os.path.join(ROOT, "tests"))):
            if f.startswith("test_") and f.endswith(".py") and f != "test_fx.py":
                self.assertIn(f"from {f[:-3]} import", here, f)
        self.assertEqual(self.qmap["full"], "python3 software-factory/tests/test_fx.py")

    def probe(self, path, needle):
        """qa_radius of a one-line edit to the first line under the line starting with `needle` in `path`."""
        src = self.read(path).splitlines()
        i = next(n for n, line in enumerate(src) if line.startswith(needle))
        patch = f"@@ -{i + 2},1 +{i + 2},1 @@ {src[i]}\n-{src[i + 1]}\n+{src[i + 1]}  # edited"
        return self.mod.qa_radius([{"filename": path, "patch": patch}], self.qmap, self.read)

    def test_probe_edits(self):
        self.assertEqual(self.probe("software-factory/tests/test_fx.py", "class FxBase(")["full"],
                         "base class FxBase: software-factory/tests/test_fx.py@FxBase")
        self.assertTrue(self.probe("software-factory/tests/test_fx.py", "class SidecarSourceTest(")["full"]
                        .startswith("base class SidecarSourceTest"))
        self.assertTrue(self.probe("software-factory/tests/test_runs.py", "class RunsBase(")["full"]
                        .startswith("base class RunsBase"))
        # learned by fx qa-map learn (#71, re-run in #98): what every test runs stays shared, the former shared
        # helpers get the classes that ran them (gh_read is narrow since #98)
        for fn in ("run", "main"):
            self.assertEqual(self.probe("software-factory/scripts/fx", f"def {fn}(")["full"], "rule fx:shared: *", fn)
        r = self.probe("software-factory/scripts/fx", "def gh_read(")
        self.assertIsNone(r["full"])
        self.assertIn("BriefTest", r["tests"])
        # exception classes run no code of their own, so the tracer can't see them: hand-kept rules (#98)
        self.assertEqual(self.probe("software-factory/scripts/fx", "class FxError(")["full"], "rule fx:errors: *")
        r = self.probe("software-factory/scripts/fx", "class AgentFileError(")
        self.assertIsNone(r["full"])
        self.assertEqual(r["tests"], {"PostShapeTest", "ReportShapeTest"})
        for fn in ("compare", "factory_text", "clip", "commit_status_full", "set_status", "pr_lane", "remote_file"):
            r = self.probe("software-factory/scripts/fx", f"def {fn}(")
            self.assertIsNone(r["full"], fn)
            self.assertTrue(r["tests"], fn)
        self.assertIn("QaScopeTest", self.probe("software-factory/scripts/fx", "def compare(")["tests"])
        self.assertIn("QaScopeTest", self.probe("software-factory/scripts/fx", "def qa_radius(")["tests"])
        self.assertIn("QaMapLearnTest", self.probe("software-factory/scripts/fx", "def qa_map_learn(")["tests"])
        self.assertIn("QaMapSetupTest", self.probe("software-factory/scripts/fx", "def qa_map_draft(")["tests"])
        r = self.probe("software-factory/scripts/fx", "def cmd_brief(")
        self.assertIsNone(r["full"])
        self.assertIn("BriefTest", r["tests"])
        r = self.probe("software-factory/tests/test_fx.py", "class BriefTest(")
        self.assertIsNone(r["full"])
        self.assertEqual(r["tests"], {"BriefTest"})
        skill = self.mod.qa_radius([{"filename": "software-factory/skills/qa/SKILL.md", "patch": "@@ -1 +1 @@\n+x"}],
                                   self.qmap, self.read)
        self.assertLessEqual({"QaCarryTest.test_skill_texts_mention_qa_carry", "InstallAgentsTest"}, skill["tests"])

    def test_constant_rules_cover_their_readers(self):
        """A hand-kept fx rule for module-level constants runs every test the learned rules give the fx functions
        that read those constants (#78 review): an edit to the constant changes what those functions do."""
        lines = self.fx_src.splitlines()
        defs = self.mod.learn_defs(self.fx_src)
        learned = [r for r in self.qmap["rules"] if r["name"].startswith("fx:")]
        for r in self.qmap["rules"]:
            if r["name"].startswith("fx:") or "software-factory/scripts/fx" not in r.get("paths", []) \
                    or not r.get("patterns"):
                continue
            names = {m.group(1) for line in lines for p in r["patterns"] if re.search(p, line)
                     for m in [re.match(r"^(\w+)\s*=", line)] if m}
            need = set()
            for name, kind, first, last, line, _ in defs:
                if any(re.search(rf"\b{n}\b", "\n".join(lines[first - 1:last])) for n in names):
                    need |= {t for lr in learned if any(re.search(p, line) for p in lr["patterns"]) for t in lr["tests"]}
            if "*" not in r["tests"]:
                self.assertLessEqual(need - {"*"}, set(r["tests"]), r["name"])

    def test_release_bump_and_ignored_files(self):
        """A version-only plugin.json bump runs the version readers, not every test; any other plugin.json change
        is still full. Repo housekeeping files no test reads are ignored (#75)."""
        pj = "software-factory/.claude-plugin/plugin.json"
        src = self.read(pj).splitlines()
        i = next(n for n, line in enumerate(src) if '"version"' in line)
        edit = lambda j: self.mod.qa_radius(
            [{"filename": pj, "patch": f"@@ -{j + 1},1 +{j + 1},1 @@\n-{src[j]}\n+{src[j]} "}], self.qmap, self.read)
        bump = edit(i)
        self.assertIsNone(bump["full"])
        self.assertEqual(bump["tests"], {"VersionTest", "InstallAgentsTest"})
        d = next(n for n, line in enumerate(src) if '"description"' in line)
        self.assertIsNotNone(edit(d)["full"])
        same_line = f"@@ -{i + 1},1 +{i + 1},1 @@\n-{src[i]}\n+{src[i].rstrip(',')}, \"hooks\": \"x\","
        mixed = (f"@@ -{i + 1},{d - i + 1} +{i + 1},{d - i + 1} @@\n-{src[i]}\n+{src[i]} \n"
                 + "".join(f" {line}\n" for line in src[i + 1:d]) + f"-{src[d]}\n+{src[d]} ")
        for patch in (same_line, mixed):  # anything beyond the version string is still full
            r = self.mod.qa_radius([{"filename": pj, "patch": patch}], self.qmap, self.read)
            self.assertIsNotNone(r["full"], patch)
        for f in (".gitignore", ".factory/.gitignore", ".factory/config.json", ".factory/cost.json",
                  ".claude-plugin/marketplace.json"):
            r = self.mod.qa_radius([{"filename": f, "patch": "@@ -1 +1 @@\n-x\n+y"}], self.qmap, self.read)
            self.assertEqual((r["full"], r["tests"]), (None, set()), f)

    def test_fx_qa_map_check_passes_on_the_repo_map(self):
        p = subprocess.run([sys.executable, FX, "qa-map", "check"], cwd=self.REPO, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("qa-map ok", p.stdout)


class QaMapSetupTest(FxBase):
    """fx qa-map draft proposes a first map from the repo; fx qa-map check verifies one before it ships (#63).
    A drafted map may over-test but must never give a radius that skips a test the change can break."""

    def files(self, mapping):
        for rel, text in mapping.items():
            self.write(rel, text)

    def qmap(self):
        with open(os.path.join(self.dir, ".factory", "qa-map.json"), encoding="utf-8") as f:
            return json.load(f)

    def rule(self, qmap, name):
        return next(r for r in qmap["rules"] if r["name"] == name)

    def radius(self, qmap, path):
        mod = _load_fx_module("fx_qa_map_draft_mod")
        return mod.qa_radius([{"filename": path, "patch": "@@ -1 +1 @@\n-x\n+y"}], qmap, lambda p: "")

    def test_draft_pytest_project(self):
        self.files({"pyproject.toml": "[tool.pytest.ini_options]\n", "src/cart/service.py": "def add(): pass\n",
                    "src/cart/models.py": "class Cart: pass\n", "src/payments/stripe_client.py": "x = 1\n",
                    "src/checkout/flow.py": "from cart.service import add\n", "src/utils/dates.py": "def today(): pass\n",
                    "tests/conftest.py": "\n", "tests/test_cart.py": "def test_add(): pass\n",
                    "tests/test_cart_service.py": "def test_s(): pass\n",
                    "tests/test_order.py": "from checkout.flow import pay\n\ndef test_pay(): pass\n",
                    "docs/guide.md": "guide\n", "README.md": "hi\n", "src/content/page.md": "# page\n"})
        p = self.fx("qa-map", "draft")
        m = self.qmap()
        self.assertEqual(m["runner"], "python3 -m pytest {tests}")
        self.assertEqual(m["full"], "python3 -m pytest")
        self.assertIn("docs/**", m["ignore"])
        self.assertIn("README.md", m["ignore"])
        self.assertNotIn("*.md", m["ignore"])  # content markdown elsewhere is not docs
        shared = self.rule(m, "shared")
        self.assertEqual(shared["tests"], ["*"])
        for g in ("pyproject.toml", "**/conftest.py", "**/utils/**"):
            self.assertIn(g, shared["paths"])
        cart = self.rule(m, "src/cart")
        self.assertEqual(cart["paths"], ["src/cart/*.py"])  # source files only
        # name matches + tests that import the area, directly or through other code (test_order → checkout → cart)
        self.assertEqual(cart["tests"], ["tests/test_cart.py", "tests/test_cart_service.py", "tests/test_order.py"])
        self.assertEqual(self.rule(m, "tests/test_cart.py")["tests"], ["tests/test_cart.py"])
        self.assertFalse([r for r in m["rules"] if r["name"] == "src/payments"])
        self.assertFalse([r for r in m["rules"] if r["name"] == "src/utils"])  # shared, not an area
        self.assertIn("src/cart/*.py → tests/test_cart.py, tests/test_cart_service.py, tests/test_order.py", p.stdout)
        self.assertIn("unmapped (full QA when changed): src/payments/*.py", p.stdout)
        self.assertIn("test files: 3 rules, each test file runs itself", p.stdout)
        self.assertIn("fx qa-map check", p.stdout)
        rad = self.radius(m, "src/cart/service.py")
        self.assertIsNone(rad["full"])
        self.assertEqual(rad["tests"], {"tests/test_cart.py", "tests/test_cart_service.py", "tests/test_order.py"})
        self.assertIsNotNone(self.radius(m, "src/content/page.md")["full"])  # unmapped content → full, not ignored
        self.assertEqual(self.fx("qa-map", "check").returncode, 0)

    def test_draft_top_level_package_keeps_subdir_tests(self):
        self.files({"pytest.ini": "[pytest]\n", "shop/cart/service.py": "def add(): pass\n",
                    "shop/checkout.py": "def pay(): pass\n",
                    "tests/test_cart.py": "from shop.cart.service import add\n", "tests/test_checkout.py": "import shop.checkout\n"})
        self.fx("qa-map", "draft")
        rad = self.radius(self.qmap(), "shop/cart/service.py")
        self.assertIsNone(rad["full"])
        self.assertIn("tests/test_cart.py", rad["tests"])

    def test_draft_relative_and_multiline_python_imports(self):
        self.files({"pytest.ini": "[pytest]\n", "app/core/rates.py": "R = 1\n",
                    "app/core/money.py": "from .rates import R\n", "app/api/views.py": "from ..core import (\n    money,\n)\n",
                    "tests/test_views.py": "from app.api.views import x\n"})
        self.fx("qa-map", "draft")
        self.assertIn("tests/test_views.py", self.radius(self.qmap(), "app/core/rates.py")["tests"])

    def test_draft_unittest_full_discovers_the_test_folders(self):
        self.files({"lib/a.py": "\n", "tests/test_a.py": "import lib.a\n", "other/tests/test_b.py": "\n"})
        self.fx("qa-map", "draft")
        m = self.qmap()
        self.assertEqual(m["runner"], "python3 -m unittest {tests}")
        self.assertEqual(m["full"], "python3 -m unittest discover -s other/tests && python3 -m unittest discover -s tests")

    def test_draft_node_project_uses_the_package_manager(self):
        self.files({"package.json": json.dumps({"scripts": {"test": "vitest run"}}), "yarn.lock": "\n",
                    "src/api/client.ts": "export const a = 1\n", "src/api/client.test.ts": "test('a', () => {})\n",
                    "src/__tests__/home.spec.tsx": "import Page from '../home/page'\n",
                    "src/home/page.tsx": "import { a } from '@/api/client'\n",
                    "src/app/[slug]/view.tsx": "\n", "src/app/[slug]/view.test.tsx": "import V from './view'\n"})
        self.fx("qa-map", "draft")
        m = self.qmap()
        self.assertEqual((m["runner"], m["full"]), ("yarn test {tests}", "yarn test"))
        self.assertEqual(self.rule(m, "src/api")["tests"], ["src/__tests__/home.spec.tsx", "src/api/client.test.ts"])
        self.assertEqual(self.rule(m, "src/home")["tests"], ["src/__tests__/home.spec.tsx"])
        self.assertIn("**/package.json", self.rule(m, "shared")["paths"])
        # a [slug] path is escaped for fnmatch, so a test file's own rule still matches it
        rad = self.radius(m, "src/app/[slug]/view.test.tsx")
        self.assertIsNone(rad["full"])
        self.assertIn("src/app/[slug]/view.test.tsx", rad["tests"])
        c = self.fx("qa-map", "check")
        self.assertNotIn("matches no file", c.stdout)

    def test_draft_npm_default_test_script_is_no_runner(self):
        self.files({"package.json": json.dumps({"scripts": {"test": 'echo "Error: no test specified" && exit 1'}}),
                    "index.js": "\n"})
        p = self.fx("qa-map", "draft")
        self.assertEqual(self.qmap()["runner"], "")
        self.assertIn("runner: not detected", p.stdout)
        c = self.fx("qa-map", "check", ok=None)
        self.assertEqual(c.returncode, 1)
        self.assertIn("runner is empty", c.stdout)

    def test_draft_go_project_maps_packages(self):
        self.files({"go.mod": "module x\n", "cart/cart.go": "package cart\n", "cart/cart_test.go": "package cart\n",
                    "cart/sub/sub.go": "package sub\n", "pay/pay.go": 'package pay\n\nimport (\n\t"fmt"\n\t"x/cart"\n)\n',
                    "pay/pay_test.go": "package pay\n", "ship/ship.go": "package ship\n",
                    "vendor/github.com/y/y.go": "package y\n"})
        p = self.fx("qa-map", "draft")
        m = self.qmap()
        self.assertEqual((m["runner"], m["full"]), ("go test {tests}", "go test ./..."))
        self.assertEqual(self.rule(m, "cart"), {"name": "cart", "paths": ["cart/cart.go", "cart/cart_test.go"],
                                                "tests": ["./cart", "./pay"]})
        self.assertIn("unmapped (full QA when changed): cart/sub, ship", p.stdout)
        self.assertIsNotNone(self.radius(m, "cart/sub/sub.go")["full"])  # a subpackage is not ./cart's
        self.assertNotIn("vendor/**", m["ignore"])
        self.assertIn("vendor/**", self.rule(m, "shared")["paths"])
        self.assertEqual(self.fx("qa-map", "check").returncode, 0)

    def test_draft_python_import_forms(self):
        self.files({"pytest.ini": "[pytest]\n", "src/billing/charge.py": "def charge(): pass\n",
                    "src/orders/ship.py": "def ship(): pass\n",
                    "tests/test_billing.py": "\n",
                    "tests/test_refund.py": "from billing.charge import (charge)  # one line\n",
                    "tests/test_delivery.py": "from orders.ship import ship, \\\n    ship as s\n",
                    "tests/test_both.py": "import os; import orders.ship\n",
                    "tests/test_base.py": "class BaseCase: pass\n",
                    "tests/test_audit.py": "from tests.test_base import BaseCase\n"})
        self.fx("qa-map", "draft")
        m = self.qmap()
        self.assertIn("tests/test_refund.py", self.radius(m, "src/billing/charge.py")["tests"])
        ship = self.radius(m, "src/orders/ship.py")["tests"]
        self.assertLessEqual({"tests/test_delivery.py", "tests/test_both.py"}, ship)
        # a test file other tests import runs them too
        self.assertEqual(self.radius(m, "tests/test_base.py")["tests"], {"tests/test_base.py", "tests/test_audit.py"})

    def test_draft_node_resolution(self):
        self.files({"package.json": json.dumps({"scripts": {"test": "vitest run"}, "workspaces": ["packages/*"],
                                                "devDependencies": {"vitest": "1"}}),
                    "tsconfig.json": '{\n  // aliases\n  "compilerOptions": {"baseUrl": ".", "paths": {"@app/*": ["src/*"]}}\n}\n',
                    "src/cart/total.ts": "export const total = 1\n",
                    "src/checkout/flow.test.ts": "import {total} from '../cart/total.js'\nimport {vi} from 'vitest'\nimport fs from 'node:fs'\n",
                    "src/pay/pay.ts": "export const p = 1\n", "src/orders/order.test.ts": "import {p} from '@app/pay/pay'\n",
                    "src/__tests__/factory.ts": "export const f = 1\n",
                    "src/__tests__/order.test.ts": "import {f} from './factory'\n",
                    "src/tax/tax.ts": "export const t = 1\n", "src/tax/rates.json": "{}\n",
                    "src/tax/tax.test.ts": "import rates from './rates.json'\n",
                    "packages/ui/package.json": json.dumps({"name": "@acme/ui"}),
                    "packages/ui/src/button.tsx": "export const B = 1\n",
                    "apps/web/src/home.test.tsx": "import {B} from '@acme/ui'\n"})
        p = self.fx("qa-map", "draft")
        m = self.qmap()
        self.assertIn("src/checkout/flow.test.ts", self.radius(m, "src/cart/total.ts")["tests"])
        self.assertIn("src/orders/order.test.ts", self.radius(m, "src/pay/pay.ts")["tests"])
        self.assertIn("apps/web/src/home.test.tsx", self.radius(m, "packages/ui/src/button.tsx")["tests"])
        self.assertIn("src/__tests__/order.test.ts", self.radius(m, "src/__tests__/factory.ts")["tests"])
        # a non-source file under an area is not covered by the area: full until mapped
        self.assertIsNotNone(self.radius(m, "src/tax/rates.json")["full"])
        self.assertNotIn("unresolved", p.stdout)

    def test_draft_node_unresolved_import_leaves_areas_unmapped(self):
        self.files({"package.json": json.dumps({"scripts": {"test": "jest"}, "dependencies": {"react": "18"}}),
                    "src/cart/total.ts": "export const total = 1\n", "src/cart/total.test.ts": "import React from 'react'\n",
                    "src/home/page.test.ts": "import {total} from '$lib/cart/total'\n"})
        p = self.fx("qa-map", "draft")
        m = self.qmap()
        self.assertIn("unresolved imports: $lib/cart/total (src/home/page.test.ts)", p.stdout)
        self.assertFalse([r for r in m["rules"] if r["name"] == "src/cart"])
        self.assertIsNotNone(self.radius(m, "src/cart/total.ts")["full"])

    def test_check_name_forms_per_plain_runner(self):
        self.files({"tests/test_cart.py": "class CartTest:\n    def test_total(self): pass\n"})
        for runner, ok, bad in (
                ("python3 -m pytest", ["tests/test_cart.py", "tests/test_cart.py::CartTest::test_total"],
                 ["tests.test_cart", "tests.test_cart.CartTest.test_total"]),
                ("python3 -m unittest", ["tests/test_cart.py", "tests.test_cart.CartTest.test_total"],
                 ["tests/test_cart.py::CartTest::test_total"])):
            self.write(".factory/qa-map.json", json.dumps({"runner": runner + " {tests}", "full": runner, "rules": [
                {"name": "t", "paths": ["tests/test_cart.py"], "tests": ok + bad}]}))
            p = self.fx("qa-map", "check", ok=None)
            self.assertEqual(p.returncode, 1, p.stdout)
            for name in bad:
                self.assertIn(f"rule t: {name}: {runner} can't run that name", p.stdout)
            for name in ok:
                self.assertNotIn(f"rule t: {name}: ", p.stdout)

    def test_draft_django_tests_py_is_a_test(self):
        self.files({"pytest.ini": "[pytest]\n", "shop/models.py": "class Item: pass\n",
                    "shop/tests.py": "from shop.models import Item\n", "orders/views.py": "from shop.models import Item\n"})
        self.fx("qa-map", "draft")
        m = self.qmap()
        self.assertIn("shop/tests.py", self.radius(m, "shop/models.py")["tests"])
        self.assertEqual(self.rule(m, "shop/tests.py")["tests"], ["shop/tests.py"])

    def test_draft_node_commented_tsconfig_and_asset_imports(self):
        self.files({"package.json": json.dumps({"scripts": {"test": "vitest run"}}),
                    "tsconfig.json": '/* Visit https://aka.ms/tsconfig */\n{\n  "compilerOptions": {\n'
                                     '    "baseUrl": ".", /* base */\n    "paths": {"@app/*": ["src/*"]}, // aliases\n  }\n}\n',
                    "src/pay/pay.ts": "export const p = 1\n",
                    "src/orders/order.test.ts": "import {p} from '@app/pay/pay'\nimport '@app/styles/theme.css'\nimport logo from '~/logo.svg'\n"})
        p = self.fx("qa-map", "draft")
        self.assertNotIn("unresolved", p.stdout)
        self.assertIn("src/orders/order.test.ts", self.radius(self.qmap(), "src/pay/pay.ts")["tests"])

    def test_check_plain_pytest_takes_a_directory(self):
        self.files({"tests/test_a.py": "def test_a(): pass\n"})
        self.write(".factory/qa-map.json", json.dumps({"runner": "python3 -m pytest {tests}", "full": "python3 -m pytest",
                                                       "rules": [{"name": "t", "paths": ["tests/**"], "tests": ["tests"]}]}))
        p = self.fx("qa-map", "check")
        self.assertIn("qa-map ok", p.stdout)

    def test_draft_refuses_to_overwrite_without_force(self):
        self.write(".factory/qa-map.json", "{}\n")
        p = self.fx("qa-map", "draft", ok=None)
        self.assertEqual(p.returncode, 3)
        self.assertIn("exists", p.stderr)
        self.write("go.mod", "module x\n")
        self.fx("qa-map", "draft", "--force")
        self.assertEqual(self.qmap()["runner"], "go test {tests}")

    def test_check_reports_missing_tests_and_dead_globs(self):
        self.files({"src/app.py": "def run():\n    pass\n",
                    "tests/test_app.py": "class AppTest:\n    def test_run(self): pass\n# AppTest.test_gone was removed\n",
                    "tests/run.py": "\n"})
        self.write(".factory/qa-map.json", json.dumps({
            "runner": "python3 tests/run.py {tests}", "full": "python3 tests/run.py", "always": ["tests/test_gone.py", " "],
            "ignore": ["nothing/**"],
            "rules": [{"name": "app", "paths": ["src/app.py"], "patterns": ["^def (run|missing)\\b", "^def nope\\b"],
                       "tests": ["tests/test_app.py", "AppTest.test_run", "AppTest.test_missing", "AppTest.test_gone",
                                 "./src", "tests.test_app.AppTest.test_run", "tests.test_app.AppTest.test_nope"]},
                      {"name": "old", "paths": ["lib/**"], "tests": ["*"]},
                      {"name": "empty", "paths": ["src/**"], "tests": []}]}))
        p = self.fx("qa-map", "check", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("always: tests/test_gone.py: no such test", p.stdout)
        self.assertIn("always: ' ': blank test name", p.stdout)
        self.assertIn("rule app: AppTest.test_missing: no such test", p.stdout)
        self.assertIn("rule app: AppTest.test_gone: no such test", p.stdout)  # a comment is no definition
        self.assertIn("rule app: tests.test_app.AppTest.test_nope: no such test", p.stdout)
        self.assertNotIn("AppTest.test_run:", p.stdout)
        self.assertNotIn("./src:", p.stdout)
        self.assertIn("rule empty: no tests and no groups", p.stdout)
        self.assertIn("warning: ignore nothing/** matches no file", p.stdout)
        self.assertIn("warning: rule old: path lib/** matches no file", p.stdout)
        self.assertIn("warning: rule app: pattern ^def nope\\b matches nothing", p.stdout)

    def test_check_bare_class_names_need_a_runner_that_takes_them(self):
        self.files({"tests/test_app.py": "class AppTest:\n    def test_run(self): pass\n"})
        self.write(".factory/qa-map.json", json.dumps({
            "runner": "python3 -m pytest {tests}", "full": "python3 -m pytest",
            "rules": [{"name": "t", "paths": ["tests/test_app.py"], "enclosing": "^class (\\w+)",
                       "tests": ["AppTest", "tests/test_app.py::AppTest::test_run"]}]}))
        p = self.fx("qa-map", "check", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("rule t: AppTest: python3 -m pytest can't run that name", p.stdout)
        self.assertIn("rule t: enclosing names classes, which python3 -m pytest can't run", p.stdout)
        self.assertNotIn("test_run:", p.stdout)

    def test_check_shape_errors_exit_3(self):
        self.write(".factory/qa-map.json", '{"runner": "x {tests}", "rules": [{"name": "a", "patterns": ["("]}]}')
        p = self.fx("qa-map", "check", ok=None)
        self.assertEqual(p.returncode, 3)
        self.assertIn("bad regex", p.stderr)
        os.remove(os.path.join(self.dir, ".factory", "qa-map.json"))
        p = self.fx("qa-map", "check", ok=None)
        self.assertEqual(p.returncode, 3)
        self.assertIn("fx qa-map draft", p.stderr)

    def test_runner_without_placeholder_is_an_error(self):
        self.files({"tests/test_a.py": "\n"})
        self.write(".factory/qa-map.json", json.dumps({"runner": "pytest", "full": "pytest", "rules": []}))
        p = self.fx("qa-map", "check", ok=None)
        self.assertEqual(p.returncode, 1)
        self.assertIn("runner needs {tests}", p.stdout)


LEARN_CORE = """import sys

LIMIT = 3


def add(a, b):
    return a + b


def mul(a, b):
    return a * b


def unused():
    return 0


def deco(f):
    return f


@deco
def shout(s):
    return s.upper()


class Box:
    def size(self):
        return LIMIT


if __name__ == "__main__":
    print(add(int(sys.argv[1]), 1))
"""

LEARN_TESTS = """import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from app import core  # noqa: E402
CORE = os.path.join(HERE, "..", "app", "core.py")


def cli(path, arg):
    return subprocess.run([sys.executable, path, arg], capture_output=True, text=True).stdout.strip()


class AddTest(unittest.TestCase):
    def test_add(self):
        self.assertEqual(core.add(1, 2), 3)


class SubprocTest(unittest.TestCase):
    def test_cli(self):
        self.assertEqual(cli(CORE, "2"), "3")


class CopyTest(unittest.TestCase):
    def test_copy(self):
        d = tempfile.mkdtemp()
        shutil.copy(CORE, os.path.join(d, "core.py"))
        self.assertEqual(cli(os.path.join(d, "core.py"), "4"), "5")


class MulBase(unittest.TestCase):
    def check(self):
        self.assertEqual(core.mul(2, 3), 6)


class MulTest(MulBase):
    def test_mul(self):
        self.check()


class BoxTest(unittest.TestCase):
    def test_box(self):
        def inner():
            return core.Box().size()
        self.assertEqual(inner(), 3)


class ThreadTest(unittest.TestCase):
    def test_thread(self):
        out = []
        t = threading.Thread(target=lambda: out.append(core.shout("a")))
        t.start()
        t.join()
        self.assertEqual(out, ["A"])
"""


def shlex_quote(text):
    import shlex
    return shlex.quote(text)


class QaMapLearnTest(FxBase):
    """fx qa-map learn traces each test class once and maps every top-level definition to the classes that ran it
    (#71). A definition no class runs stays unmapped (full QA); one most classes run goes to "*"."""

    CLASSES = ["AddTest", "BoxTest", "CopyTest", "MulTest", "SubprocTest", "ThreadTest"]

    def setUp(self):
        super().setUp()
        self.write("app/__init__.py", "")
        self.write("app/core.py", LEARN_CORE)
        self.write("tests/test_core.py", LEARN_TESTS + '\n\nif __name__ == "__main__":\n    unittest.main()\n')
        self.write_map(f"{sys.executable} tests/test_core.py {{tests}}")

    def write_map(self, runner):
        self.write(".factory/qa-map.json", json.dumps({
            "runner": runner, "full": f"{sys.executable} tests/test_core.py",
            "always": ["AddTest"], "ignore": ["docs/**"],
            "rules": [{"name": "core", "paths": ["app/core.py"], "patterns": ["^def (add|mul)\\b", "^LIMIT\\b"],
                       "tests": ["*"]},
                      {"name": "core-tests", "paths": ["tests/test_core.py"], "enclosing": "^class (\\w+)\\("}]},
            indent=2))

    def qmap(self):
        with open(os.path.join(self.dir, ".factory", "qa-map.json"), encoding="utf-8") as f:
            return json.load(f)

    def rule(self, qmap, name):
        return next(r for r in qmap["rules"] if r["name"] == name)

    def radius(self, qmap, needle):
        """qa_radius of a one-line edit just under the line starting with `needle` in app/core.py."""
        mod = _load_fx_module("fx_qa_map_learn_mod")
        src = LEARN_CORE.splitlines()
        i = next(n for n, line in enumerate(src) if line.startswith(needle))
        patch = f"@@ -{i + 2},1 +{i + 2},1 @@ {src[i]}\n-{src[i + 1]}\n+{src[i + 1]}  # edited"
        return mod.qa_radius([{"filename": "app/core.py", "patch": patch}], qmap, lambda p: LEARN_CORE)

    def test_learn_maps_each_definition_to_the_classes_that_ran_it(self):
        p = self.fx("qa-map", "learn")
        m = self.qmap()
        add = self.rule(m, "core.py:add")
        self.assertEqual(add["paths"], ["app/core.py"])
        self.assertEqual(add["patterns"], ["^def (add)\\b"])
        # in-process, a subprocess, and a byte-identical copy run from a temp dir all count
        self.assertEqual(add["tests"], ["AddTest", "CopyTest", "SubprocTest"])
        self.assertEqual(self.rule(m, "core.py:mul")["tests"], ["MulTest"])  # through an inherited helper
        box = self.rule(m, "core.py:Box")
        self.assertEqual((box["patterns"], box["tests"]), (["^class (Box)\\b"], ["BoxTest"]))  # a method counts
        self.assertEqual(self.rule(m, "core.py:shout")["tests"], ["ThreadTest"])  # a thread + a decorated def
        shared = self.rule(m, "core.py:shared")  # deco runs at import in every class: > 70% → every test
        self.assertEqual((shared["patterns"], shared["tests"]), (["^def (deco)\\b"], ["*"]))
        self.assertFalse([r for r in m["rules"] if "unused" in json.dumps(r.get("patterns", []))])
        core = self.rule(m, "core")  # module-level patterns keep their rule and tests
        self.assertEqual((core["patterns"], core["tests"]), (["^LIMIT\\b"], ["*"]))
        self.assertEqual(self.rule(m, "core-tests")["enclosing"], "^class (\\w+)\\(")
        self.assertEqual((m["always"], m["ignore"]), (["AddTest"], ["docs/**"]))
        self.assertIn("qa-map learn: 6 test classes traced", p.stdout)
        self.assertIn("app/core.py: 6 definitions — 4 narrow, 1 every test (*), 1 unmapped", p.stdout)
        self.assertIn("* → narrow: 2 (add, mul)", p.stdout)
        self.assertIn("unmapped → narrow: 2 (shout, Box)", p.stdout)
        self.assertIn("unmapped → *: 1 (deco)", p.stdout)
        self.assertIn("no test runs: unused", p.stdout)
        self.assertIn("rules: 5 added (core.py:add, ", p.stdout)
        self.assertIn("1 changed (core)", p.stdout)
        self.assertIn("kept: core ^LIMIT\\b", p.stdout)
        self.assertEqual(self.radius(m, "def mul(")["tests"], {"MulTest"})
        self.assertEqual(self.radius(m, "def unused(")["full"], "unmapped: app/core.py@unused")
        self.assertEqual(self.radius(m, "def deco(")["full"], "rule core.py:shared: *")
        self.assertEqual(self.fx("qa-map", "check").returncode, 0)

    def test_learn_summary_omits_definitions_covered_by_kept_rules(self):
        m = self.qmap()
        m["rules"].append({"name": "hand", "patterns": ["^def (unused)\\b"],
                          "tests": ["HandTest"]})
        self.write(".factory/qa-map.json", json.dumps(m))
        p = self.fx("qa-map", "learn")
        self.assertNotIn("no test runs", p.stdout)
        m = self.qmap()
        self.assertEqual(self.rule(m, "hand")["tests"], ["HandTest"])

    def test_setprofile_fallback_and_a_project_sitecustomize(self):
        self.fx("qa-map", "learn")
        first = self.qmap()
        self.write_map(f"{sys.executable} tests/test_core.py {{tests}}")
        self.write("site/sitecustomize.py", "import os\nopen(os.environ['MARK'], 'a').write('x')\n")
        mark = os.path.join(self.dir, "mark")
        self.fx("qa-map", "learn", env={"FX_TRACE_PROFILE": "1", "MARK": mark,
                                        "PYTHONPATH": os.path.join(self.dir, "site")})
        self.assertEqual(self.qmap(), first)  # Python < 3.12 path learns the same map
        self.assertTrue(os.path.exists(mark))  # the project's own sitecustomize still runs under the tracer

    def test_relearn_is_stable(self):
        self.fx("qa-map", "learn")
        first = self.qmap()
        p = self.fx("qa-map", "learn")
        self.assertEqual(self.qmap(), first)
        self.assertIn("rules: 0 added, 0 changed, 0 removed", p.stdout)

    def test_shared_threshold_and_named_tests(self):
        self.fx("qa-map", "learn", "--shared", "0.4")
        self.assertEqual(self.rule(self.qmap(), "core.py:shared")["patterns"], ["^def (add|deco)\\b"])
        self.write_map(f"{sys.executable} tests/test_core.py {{tests}}")
        # --tests adds names discovery can't find; it never shrinks the traced set (#77 review)
        p = self.fx("qa-map", "learn", "--tests", "AddTest.test_add")
        m = self.qmap()
        self.assertIn("qa-map learn: 7 test classes traced", p.stdout)
        self.assertEqual(self.rule(m, "core.py:add")["tests"], ["AddTest", "AddTest.test_add", "CopyTest", "SubprocTest"])
        self.assertEqual(self.rule(m, "core.py:mul")["tests"], ["MulTest"])

    def test_a_name_defined_twice_keeps_the_tests_of_both(self):
        self.write("app/core.py", LEARN_CORE.replace("def unused():", "def pick():\n    return 1\n\n\n"
                                                     "pick_a = pick\n\n\ndef pick():\n    return 2\n\n\ndef unused():"))
        self.write("tests/test_core.py", LEARN_TESTS + "\n\nclass PickATest(unittest.TestCase):\n"
                   "    def test_a(self):\n        self.assertEqual(core.pick_a(), 1)\n\n\n"
                   "class PickBTest(unittest.TestCase):\n    def test_b(self):\n        self.assertEqual(core.pick(), 2)\n"
                   '\n\nif __name__ == "__main__":\n    unittest.main()\n')
        self.fx("qa-map", "learn")
        rule = next(r for r in self.qmap()["rules"] if "pick" in json.dumps(r.get("patterns", [])))
        self.assertEqual((rule["patterns"], rule["tests"]), (["^def (pick)\\b"], ["PickATest", "PickBTest"]))

    def test_a_timeout_stops_the_whole_test_tree(self):
        pidfile = os.path.join(self.dir, "child.pid")
        code = ("import subprocess, sys, time; c = subprocess.Popen(['sleep', '30']); "
                f"open({pidfile!r}, 'w').write(str(c.pid)); time.sleep(30)")
        self.write_map(f"{sys.executable} -c {shlex_quote(code)} {{tests}}")
        p = self.fx("qa-map", "learn", "--tests", "AddTest", "--timeout", "2s", "--jobs", "8", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("AddTest: timed out after 2s", p.stdout)
        pid = int(open(pidfile).read())
        for _ in range(40):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            os.kill(pid, 9)
            self.fail("the test's child process outlived the timeout")

    def test_groups_carry_over(self):
        m = self.qmap()
        m["rules"][0]["groups"] = ["acceptance"]
        self.write(".factory/qa-map.json", json.dumps(m))
        self.fx("qa-map", "learn")
        m = self.qmap()
        self.assertEqual(self.rule(m, "core.py:mul")["groups"], ["acceptance"])
        self.assertEqual(self.rule(m, "core.py:Box")["groups"], ["acceptance"])  # new defs take the file's groups

    def test_dry_run_leaves_the_map(self):
        before = self.qmap()
        p = self.fx("qa-map", "learn", "--dry-run")
        self.assertEqual(self.qmap(), before)
        self.assertIn("dry run: .factory/qa-map.json not changed", p.stdout)

    def test_a_failing_class_stops_learn(self):
        self.write("tests/test_core.py", LEARN_TESTS + "\n\nclass FailTest(unittest.TestCase):\n"
                   "    def test_no(self):\n        self.fail('boom')\n"
                   '\n\nif __name__ == "__main__":\n    unittest.main()\n')
        before = self.qmap()
        p = self.fx("qa-map", "learn", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("FailTest: exit 1", p.stdout)
        self.assertIn("map not changed", p.stdout)
        self.assertEqual(self.qmap(), before)

    def test_test_files_the_runner_cannot_load_are_named(self):
        """A runner that is one test file knows only its own classes. learn skips the other files when `full` runs
        that file alone, and stops when `full` runs more: a narrow rule would then miss their classes."""
        # Python 3.14 adds "Did you mean: 'CopyTest'?" for CopyTests.
        self.write("tests/test_other.py", "import unittest\nfrom app import core\n\n\n"
                   "class OtherTest(unittest.TestCase):\n    def test_x(self):\n        core.add(1, 1)\n\n\n"
                   "class CopyTests(unittest.TestCase):\n    def test_y(self):\n        pass\n")
        p = self.fx("qa-map", "learn")
        self.assertIn("not traced: tests/test_other.py (OtherTest, CopyTests) — the runner can't load them", p.stdout)
        self.assertIn("qa-map learn: 6 test classes traced", p.stdout)
        self.assertEqual(self.rule(self.qmap(), "core.py:add")["tests"], ["AddTest", "CopyTest", "SubprocTest"])
        m = self.qmap()
        m["full"] = f"{sys.executable} -m unittest discover tests"
        self.write(".factory/qa-map.json", json.dumps(m))
        before = self.qmap()
        p = self.fx("qa-map", "learn", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("tests/test_other.py: the runner can't load OtherTest, CopyTests, but the full command", p.stdout)
        self.assertEqual(self.qmap(), before)
        p = self.fx("qa-map", "learn", "--tests", "NoSuchTest", ok=None)  # a name the owner gave is never skipped
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("NoSuchTest: exit 1: AttributeError: ", p.stdout)

    def test_a_file_changed_during_learn_stops_it(self):
        self.write("tests/test_core.py", LEARN_TESTS + "\n\nclass EditTest(unittest.TestCase):\n"
                   "    def test_edit(self):\n        open(CORE, 'a').write('# edited\\n')\n"
                   '\n\nif __name__ == "__main__":\n    unittest.main()\n')
        before = self.qmap()
        p = self.fx("qa-map", "learn", "--jobs", "1", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("app/core.py: changed while learn ran", p.stdout)
        self.assertEqual(self.qmap(), before)

    def test_a_runner_without_python_stops_learn(self):
        self.write_map("true {tests}")
        p = self.fx("qa-map", "learn", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("no Python process", p.stdout)

    def test_no_map_or_no_python_file(self):
        os.remove(os.path.join(self.dir, ".factory", "qa-map.json"))
        p = self.fx("qa-map", "learn", ok=None)
        self.assertEqual(p.returncode, 3)
        self.assertIn("fx qa-map draft", p.stderr)
        self.write(".factory/qa-map.json", json.dumps({"runner": "x {tests}", "full": "x", "rules": []}))
        p = self.fx("qa-map", "learn", ok=None)
        self.assertEqual(p.returncode, 3)
        self.assertIn("--file", p.stderr)

    def test_test_class_names_follow_the_runner(self):
        mod = _load_fx_module("fx_qa_map_learn_names")
        texts = {"tests/test_core.py": LEARN_TESTS + "\n\ndef test_free():\n    pass\n",
                 "app/core.py": LEARN_CORE,
                 "tests/base.py": "import unittest\n\n\nclass BaseCase(unittest.TestCase):\n    pass\n",
                 "tests/test_more.py": "from base import BaseCase\nfrom rest_framework.test import APITestCase\n\n\n"
                                       "class HelperTest(BaseCase):\n    def test_h(self):\n        pass\n\n\n"
                                       "class ApiTest(APITestCase):\n    def test_api(self):\n        pass\n\n\n"
                                       "class Mixin:\n    def test_m(self):\n        pass\n"}
        read = lambda root, rel: texts[rel]
        names = lambda runner: mod.learn_test_names(runner, self.dir, list(texts), read)
        got, problems = names("python3 tests/test_core.py {tests}")
        # MulBase has no test_ of its own; a base in a helper file and an unknown base both count; a mixin doesn't
        self.assertEqual(sorted(got), sorted(self.CLASSES + ["ApiTest", "HelperTest"]))
        self.assertEqual(problems, [])  # unittest never collects module-level test functions
        got, problems = names("python3 -m pytest {tests}")
        self.assertEqual(got[0], "tests/test_core.py::AddTest")
        self.assertIn("tests/test_core.py::test_free", got)
        self.assertEqual(names("python3 -m unittest {tests}")[0][0], "tests.test_core.AddTest")
        got, problems = names("python3 -m pytest -k fast {tests}")
        self.assertIn("1 module-level test function (tests/test_core.py::test_free)", problems[0])
        texts["tests/test_other.py"] = "import unittest\n\n\nclass AddTest(unittest.TestCase):\n    def test_x(self):\n        pass\n"
        got, problems = names("python3 tests/test_core.py {tests}")
        self.assertIn("test class AddTest is in tests/test_core.py, tests/test_other.py", problems[0])
        got, problems = names("python3 -m pytest {tests}")
        self.assertIn("tests/test_other.py::AddTest", got)  # path::Class tells them apart
        self.assertEqual(problems, [])

    def test_discovery_problems_stop_learn(self):
        self.write("tests/test_other.py", "import unittest\n\n\nclass AddTest(unittest.TestCase):\n"
                   "    def test_x(self):\n        pass\n")
        before = self.qmap()
        p = self.fx("qa-map", "learn", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("learn can't trace every test: test class AddTest is in", p.stderr)
        self.assertEqual(self.qmap(), before)

class RunTaskTest(RunsBase):
    """#94 T2: `fx run --task` records the task; `fx runs --task` filters by it."""

    def test_run_sets_fx_delegated(self):
        """The relay receives FX_DELEGATED=1 even when the parent did not set it."""
        self.write("relay.py", "import os\nfrom pathlib import Path\n"
                   "Path('delegated').write_text(os.environ.get('FX_DELEGATED', 'missing'))\n")
        self.start("mark", "busy", "--via", "codex", "--brief", "b.md", "--cd", ".",
                   env={"FX_RELAY_CMD": f"{sys.executable} {os.path.join(self.dir, 'relay.py')}", "FX_DELEGATED": "0"})
        path = os.path.join(self.dir, "delegated")
        for _ in range(100):
            if os.path.exists(path):
                break
            time.sleep(0.02)
        with open(path) as f:
            self.assertEqual(f.read(), "1")

    def test_run_task_flag_stored(self):
        self.write("b.md", "# brief\n")
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--task", "94")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.run_record("a")["task"], 94)

    def test_run_task_parsed_from_brief(self):
        self.write("b.md", "# Brief: build \u2014 issue #94 in acme/app\n")
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md", "--cd", ".")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.run_record("a")["task"], 94)

    def test_run_task_not_taken_from_handwritten_first_line(self):
        self.write("b.md", "# Notes on issue #5 for the reviewer\n")
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md", "--cd", ".")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIsNone(self.run_record("a").get("task"))

    def test_run_task_flag_beats_brief(self):
        self.write("b.md", "# Brief: build \u2014 issue #95 in acme/app\n")
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md",
                       "--cd", ".", "--task", "94")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.run_record("a")["task"], 94)

    def test_run_without_task_stores_none(self):
        self.write("b.md", "# my handwritten notes\n")
        p = self.start("a", "busy", "--via", "codex", "--brief", "b.md", "--cd", ".")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIsNone(self.run_record("a").get("task"))

    def test_run_runs_help_name_task(self):
        self.assertIn("--task", self.fx("run", "--help").stdout)
        self.assertIn("--task", self.fx("runs", "--help").stdout)

    def test_runs_task_filters_table(self):
        self.write("b.md", "# brief\n")
        self.start("ra", "busy", "--via", "codex", "--brief", "b.md",
                   "--cd", ".", "--task", "94")
        self.start("rb", "busy", "--via", "codex", "--brief", "b.md",
                   "--cd", ".", "--task", "95")
        names = [line.split()[0] for line in
                 self.fx("runs", "--task", "94").stdout.strip().splitlines()]
        self.assertEqual(names, ["ra"], names)
        names = [line.split()[0] for line in
                 self.fx("runs", "--task", "95").stdout.strip().splitlines()]
        self.assertEqual(names, ["rb"], names)

    def test_runs_task_ignores_bool_task_value(self):
        self.write("b.md", "# brief\n")
        self.start("ra", "busy", "--via", "codex", "--brief", "b.md",
                   "--cd", ".", "--task", "1")
        p = os.path.join(self.dir, ".factory", "runs", "ra", "run.json")
        rec = self.run_record("ra")
        rec["task"] = True
        json.dump(rec, open(p, "w"))
        self.assertEqual(self.fx("runs", "--task", "1").stdout.strip(), "")

    def test_runs_name_with_task_is_rejected(self):
        self.write("b.md", "# brief\n")
        self.start("ra", "busy", "--via", "codex", "--brief", "b.md",
                   "--cd", ".", "--task", "94")
        p = self.fx("runs", "ra", "--task", "95", ok=False)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("fx error", p.stderr)
        self.assertNotIn("ra ", p.stdout)

    def test_runs_task_ignores_records_without_task(self):
        self.write("b.md", "# brief\n")
        self.start("ra", "busy", "--via", "codex", "--brief", "b.md",
                   "--cd", ".", "--task", "94")
        self.start("rc", "busy", "--via", "codex", "--brief", "b.md", "--cd", ".")
        self.assertIsNone(self.run_record("rc").get("task"))
        # An old record from before --task existed carries no task key at all.
        p = os.path.join(self.dir, ".factory", "runs", "rc", "run.json")
        old = self.run_record("rc")
        del old["task"]
        json.dump(old, open(p, "w"))
        names = [line.split()[0] for line in
                 self.fx("runs", "--task", "94").stdout.strip().splitlines()]
        self.assertEqual(names, ["ra"], names)
        names = [line.split()[0] for line in
                 self.fx("runs").stdout.strip().splitlines()]
        self.assertEqual(sorted(names), ["ra", "rc"], names)


class ReportLiveRunsTest(FxBase):
    """#94 T2: `fx report done`/`blocked` warns about live runs of that task."""

    FAKE_START = "Mon Jan  1 00:00:00 2024"

    def setUp(self):
        super().setUp()
        self.fx("tasks", self.plan)
        self.n = {k: int(v["number"]) for k, v in self.side()["tasks"].items()}
        # Hermetic process table: fx reads ps via FX_PS, so a fake ps makes
        # the liveness check deterministic with no real relay process.
        self.table = os.path.join(self.dir, "ps-table.txt")
        with open(self.table, "w", encoding="utf-8") as f:
            f.write("")
        fake = os.path.join(self.dir, "fakebin", "ps")
        os.makedirs(os.path.dirname(fake), exist_ok=True)
        with open(fake, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\n"
                    'if [ "$1" = "-o" ] && [ "$2" = "lstart=" ]; then\n'
                    f'  echo "{self.FAKE_START}"\n'
                    "  exit 0\n"
                    "fi\n"
                    'cat "$FAKE_PS_TABLE"\n')
        os.chmod(fake, 0o755)
        old_ps, old_table = os.environ.get("FX_PS"), os.environ.get("FAKE_PS_TABLE")
        os.environ["FX_PS"] = fake
        os.environ["FAKE_PS_TABLE"] = self.table
        self.addCleanup(self._restore_env, old_ps, old_table)
        self._next_pid = 40000

    def _restore_env(self, old_ps, old_table):
        if old_ps is None:
            os.environ.pop("FX_PS", None)
        else:
            os.environ["FX_PS"] = old_ps
        if old_table is None:
            os.environ.pop("FAKE_PS_TABLE", None)
        else:
            os.environ["FAKE_PS_TABLE"] = old_table

    def _record(self, name, live=True, **fields):
        self._next_pid += 1
        pid = self._next_pid
        rec = {"name": name, "via": "codex", "model": None, "state": "running",
               "verdict": "", "pid": pid, "pgid": pid, "pgids": [pid],
               "pid_start": self.FAKE_START, "started_at": time.time(),
               "timeout_s": 5400, "stall_s": 900, "endpoint": None,
               "probe_fails": 0, "ended_at": None}
        rec.update(fields)
        if live:
            with open(self.table, "a", encoding="utf-8") as f:
                f.write(f"{pid} 1 {pid} S\n")
        d = os.path.join(self.dir, ".factory", "runs", name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "run.json"), "w", encoding="utf-8") as f:
            json.dump(rec, f)
        return rec

    def test_report_done_warns_for_live_run_of_task(self):
        t1 = self.n["T1"]
        self._record("ra", task=t1)
        p = self.fx("report", str(t1), "done")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn(f"warning: runs still alive for #{t1}: ra "
                      f"\u2014 stop them with fx kill ra", p.stderr)

    def test_report_blocked_warns_note_does_not(self):
        t1 = self.n["T1"]
        self._record("ra", task=t1)
        p = self.fx("report", str(t1), "blocked")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn(f"warning: runs still alive for #{t1}: ra", p.stderr)
        p = self.fx("report", str(t1), "note", "--note", "hi")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("runs still alive", p.stderr)

    def test_report_done_ignores_other_tasks_done_and_unknown(self):
        t1, t2 = self.n["T1"], self.n["T2"]
        self._record("ro", task=t2)  # live, but another task's run
        self._record("rd", task=t1, state="done", ended_at=time.time(),
                     verdict="", live=False)
        old = self._record("rx", task=None)  # live, but an unknown record with no task
        del old["task"]
        d = os.path.join(self.dir, ".factory", "runs", "rx", "run.json")
        json.dump(old, open(d, "w"))
        p = self.fx("report", str(t1), "done")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("runs still alive", p.stderr + p.stdout)

    def test_report_kill_suggestion_is_runnable_for_two_runs(self):
        t1 = self.n["T1"]
        self._record("ra", task=t1)
        self._record("rb", task=t1)
        p = self.fx("report", str(t1), "done")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn(f"runs still alive for #{t1}: ra, rb "
                      f"\u2014 stop them with fx kill ra rb\n", p.stderr)

    def test_report_warns_for_live_tree_whatever_its_state(self):
        # #92's zombies: a run nobody waits on (still running on record, shown as
        # timed out), and a run whose kill could not read the tree (kill_skipped)
        # both still have live processes and fx kill can stop them.
        t1 = self.n["T1"]
        self._record("rs", task=t1, state="stalled", verdict="no events for 20m",
                     ended_at=time.time(), kill_skipped=True)
        self._record("rt", task=t1, started_at=time.time() - 99999)
        p = self.fx("report", str(t1), "done")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("fx kill rs rt\n", p.stderr)

    def test_report_ignores_ended_record_with_live_pgid(self):
        # An ended record fx kill would only answer "already done" for; its
        # recorded pgid may since belong to an unrelated process.
        t1 = self.n["T1"]
        self._record("rd", task=t1, state="done", ended_at=time.time() - 5000)
        self._record("rk", task=t1, state="killed", ended_at=time.time() - 5000)
        p = self.fx("report", str(t1), "done")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("runs still alive", p.stderr)

    def test_report_live_check_leaves_run_records_unchanged(self):
        t1 = self.n["T1"]
        self._record("ra", task=t1, started_at=time.time() - 99999)
        self._record("rd", task=t1, live=False)  # running on record, process gone
        paths = [os.path.join(self.dir, ".factory", "runs", n, "run.json") for n in ("ra", "rd")]
        before = [open(x, encoding="utf-8").read() for x in paths]
        p = self.fx("report", str(t1), "done")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("fx kill ra\n", p.stderr)
        self.assertEqual([open(x, encoding="utf-8").read() for x in paths], before)


class QaProgressTest(RunsBase):
    """#101 bug 4: `--for qa` runs without `--progress` use `runs.qa_progress`
    (default 45m); build/review runs keep `runs.progress` (20m)."""

    def evaluate_at(self, role, idle_s, extra=None):
        mod = _load_fx_module("fx_qa_progress_mod")
        mod._factory_dir[:] = [os.path.join(self.dir, ".factory")]
        mod.tree_alive = lambda rec, persist=True: True
        mod.progress_fingerprint = lambda rec: "fp"
        now = time.time()
        rec = {"name": "q", "via": "codex", "state": "running", "verdict": "",
               "pid": 1, "pgid": 1, "pid_start": "x", "cwd": self.dir,
               "started_at": now - idle_s, "timeout_s": 5400, "stall_s": 99999,
               "endpoint": None, "probe_fails": 0, "role": role,
               "progress_fp": "fp", "progress_at": now - idle_s,
               "progress_s": None, "settle_s": None, "outputs": [],
               "ended_at": None, "limit_until": None}
        rec.update(extra or {})
        return mod.evaluate(rec, now, persist=False, auto=True)

    def test_qa_runs_get_longer_no_file_change_limit(self):
        idle = 25 * 60  # past the 20m build limit, inside the 45m QA one
        self.assertEqual(self.evaluate_at("build", idle),
                         ("stalled", "no file change for 20m"))
        self.assertEqual(self.evaluate_at("qa", idle), ("running", ""))
        # an explicit --progress still wins for QA runs
        self.assertEqual(self.evaluate_at("qa", idle, {"progress_s": 60})[0], "stalled")

    def test_qa_progress_config_key_overrides_default(self):
        os.makedirs(os.path.join(self.dir, ".factory"), exist_ok=True)
        with open(os.path.join(self.dir, ".factory", "config.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"runs": {"qa_progress": "30m"}}, f)
        idle = 33 * 60  # past the configured 30m, inside the 45m default
        self.assertEqual(self.evaluate_at("qa", idle),
                         ("stalled", "no file change for 30m"))
        self.assertEqual(self.evaluate_at("build", idle),
                         ("stalled", "no file change for 20m"))


class SetupProtectionTest(FxBase):
    """`fx setup` on a branch that may already be protected: keep every rule, add only what the factory needs."""
    GATE = {"context": "factory/review-gate", "app": None}
    CI = {"context": "ci/build", "app": {"id": "APP_1"}}
    # a team's own strict rule, with settings REST's GET never shows (deployments, force-push exceptions)
    TEAM = dict(
        id="BPR_1", pattern="main", allowsDeletions=True, allowsForcePushes=True, blocksCreations=True,
        dismissesStaleReviews=True, isAdminEnforced=False, lockAllowsFetchAndMerge=False, lockBranch=False,
        requireLastPushApproval=True, requiredApprovingReviewCount=2, requiredDeploymentEnvironments=["staging"],
        requiresApprovingReviews=True, requiresCodeOwnerReviews=True, requiresCommitSignatures=True,
        requiresConversationResolution=False, requiresDeployments=True, requiresLinearHistory=True,
        requiresStatusChecks=True, requiresStrictStatusChecks=True, restrictsPushes=True,
        restrictsReviewDismissals=True, requiredStatusChecks=[CI], pushAllowances=3, reviewDismissalAllowances=1,
        bypassPullRequestAllowances=1, bypassForcePushAllowances=0)
    NEEDED = dict(requiresConversationResolution=True, isAdminEnforced=True, allowsForcePushes=False,
                  allowsDeletions=False)

    def rule(self, **kw):
        self.patch_state(rule=dict(self.TEAM, **kw))

    def bare(self, **kw):
        """Protected, but with nothing switched on except what `kw` says."""
        off = {k: False for k, v in self.TEAM.items() if isinstance(v, bool)}
        self.rule(**dict(off, requiredStatusChecks=[], requiredDeploymentEnvironments=[],
                         requiredApprovingReviewCount=None, pushAllowances=0, reviewDismissalAllowances=0,
                         bypassPullRequestAllowances=0, **kw))

    def writes(self):
        """Every protection write sent to GitHub."""
        return [c for c in self.st()["calls"] if c[0] == "api" and (
            ("-X" in c and "/protection" in c[1]) or any("updateBranchProtectionRule" in x for x in c))]

    def setup_stops(self, *args):
        p = self.fx("setup", *args, ok=None)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        return [l for l in p.stdout.splitlines() if l.startswith("protection:")][0]

    def test_land_enabled_skips_new_protection_unless_requested(self):
        """Setup explains the skip with land enabled, --protect adds the normal rule and setup keeps it."""
        self.write(".factory/config.json", '{"land":{"enabled":true}}')
        self.assertIn("land.enabled", self.fx("setup").stdout)
        self.assertEqual(self.writes(), [])
        self.fx("setup", "--protect", "--no-gate-check")
        rule = self.st()["rule"]
        self.assertTrue(rule["requiresConversationResolution"])
        self.fx("setup", "--no-gate-check")
        self.assertEqual(self.st()["rule"], rule)

    def test_land_enabled_completes_existing_protection(self):
        """Land opt-in skips first-time classic protection only and preserves the team's existing settings."""
        self.write(".factory/config.json", '{"land":{"enabled":true}}')
        self.rule()
        p = self.fx("setup")
        self.assertIn("existing rules kept", p.stdout)
        self.assertEqual(self.st()["rule"], dict(self.TEAM, **self.NEEDED, requiredStatusChecks=[self.CI, self.GATE]))
        self.assertNotIn("PUT", [arg for call in self.writes() for arg in call])

    def test_land_enabled_refuses_unreadable_classic_protection(self):
        """An ambiguous classic protection read still reports exit 2 without writing protection."""
        self.write(".factory/config.json", '{"land":{"enabled":true}}')
        self.patch_state(protection_get_error=[404, "Not Found"])
        self.assertIn("current protection could not be read", self.setup_stops())
        self.assertEqual(self.writes(), [])

    def test_keeps_every_existing_rule_and_prints_what_it_added(self):
        self.rule()
        out = self.fx("setup").stdout
        self.assertEqual(self.st()["rule"], dict(self.TEAM, **self.NEEDED, requiredStatusChecks=[self.CI, self.GATE]))
        self.assertIn("protection: main -> added: conversation resolution required, admins included, "
                      "force pushes blocked, deletions blocked, required check 'factory/review-gate'; "
                      "existing rules kept", out)
        self.assertNotIn("PUT", [x for c in self.writes() for x in c])

    def test_sends_only_what_is_missing(self):
        self.rule(**dict(self.NEEDED, allowsDeletions=True), requiredStatusChecks=[self.CI, self.GATE])
        out = self.fx("setup").stdout
        self.assertIn("added: deletions blocked; existing rules kept", out)
        self.assertEqual(len(self.writes()), 1)
        self.assertNotIn("isAdminEnforced", " ".join(self.writes()[0]))

    def test_second_run_changes_nothing(self):
        self.rule()
        self.fx("setup")
        before, n = self.st()["rule"], len(self.writes())
        out = self.fx("setup").stdout
        self.assertIn("protection: main -> already has what the factory needs; nothing changed", out)
        self.assertEqual((self.st()["rule"], len(self.writes())), (before, n))

    def test_second_run_after_a_fresh_setup_changes_nothing(self):
        self.fx("setup")
        self.assertEqual(len(self.writes()), 1)
        self.assertIn("nothing changed", self.fx("setup").stdout)
        self.assertEqual(len(self.writes()), 1)

    def test_unprotected_branch_gets_the_same_put_as_before(self):
        out = self.fx("setup").stdout
        self.assertEqual(self.st()["protection"], {
            "required_status_checks": {"strict": False, "contexts": ["factory/review-gate"]}, "enforce_admins": True,
            "required_pull_request_reviews": None, "restrictions": None, "required_conversation_resolution": True,
            "allow_force_pushes": False, "allow_deletions": False})
        self.assertIn("labels: ok\nprotection: main -> conversation resolution required, admins included, "
                      "required check 'factory/review-gate'\n", out)

    def test_gate_check_is_switched_on_when_the_rule_has_no_checks(self):
        self.bare()
        self.fx("setup")
        r = self.st()["rule"]
        self.assertEqual((r["requiresStatusChecks"], r["requiresStrictStatusChecks"], r["requiredStatusChecks"]),
                         (True, False, [self.GATE]))
        self.assertFalse(r["requiresApprovingReviews"])

    def test_no_gate_check_neither_adds_nor_removes_it(self):
        self.rule()
        self.assertNotIn("review-gate", self.fx("setup", "--no-gate-check").stdout)
        self.assertEqual(self.st()["rule"]["requiredStatusChecks"], [self.CI])
        self.rule(requiredStatusChecks=[self.CI, self.GATE])
        self.fx("setup", "--no-gate-check")
        self.assertEqual(self.st()["rule"]["requiredStatusChecks"], [self.CI, self.GATE])

    def test_no_gate_check_on_an_unprotected_branch(self):
        self.fx("setup", "--no-gate-check")
        self.assertIsNone(self.st()["protection"]["required_status_checks"])

    def test_require_pr_adds_the_rule_only_when_there_is_none(self):
        self.bare()
        self.assertIn("pull request required", self.fx("setup", "--require-pr").stdout)
        r = self.st()["rule"]
        self.assertEqual((r["requiresApprovingReviews"], r["requiredApprovingReviewCount"]), (True, 0))
        self.rule()
        self.assertNotIn("pull request required", self.fx("setup", "--require-pr").stdout)
        self.assertEqual(self.st()["rule"]["requiredApprovingReviewCount"], 2)

    def test_require_pr_on_an_unprotected_branch(self):
        self.fx("setup", "--require-pr")
        self.assertEqual(self.st()["protection"]["required_pull_request_reviews"],
                         {"required_approving_review_count": 0})

    def test_unreadable_protection_is_never_overwritten(self):
        for err in ([404, "Not Found"], [404, "Branch not found"], [403, "Resource not accessible"],
                    [500, "Server Error"]):
            self.rule()
            self.patch_state(protection_get_error=err)
            line = self.setup_stops()
            self.assertIn("protection: NOT APPLIED on main", line)
            self.assertIn("could not be read", line)
            self.assertIn(err[1], line)
            self.assertEqual((self.writes(), self.st()["rule"]), ([], self.TEAM), err)

    def test_a_rule_graphql_cannot_show_stops_setup(self):
        for knob in ({"rule_hidden": True}, {"rule_hidden": False, "rule_read_fail_at": 2}):
            self.rule()
            self.patch_state(**knob)
            self.assertIn("could not be read", self.setup_stops())
            self.assertEqual(self.writes(), [])

    def test_a_rule_shared_with_other_branches_is_left_alone(self):
        self.rule(pattern="ma*")
        line = self.setup_stops()
        self.assertIn("'ma*'", line)
        self.assertIn("other branches", line)
        self.assertEqual(self.writes(), [])

    def test_a_shared_rule_with_everything_needed_is_fine(self):
        self.rule(pattern="ma*", requiredStatusChecks=[self.GATE], **self.NEEDED)
        self.assertIn("nothing changed", self.fx("setup").stdout)

    def test_a_setting_lost_by_the_write_is_named(self):
        self.rule()
        self.patch_state(rule_update_drops={"requiresCommitSignatures": False, "requiredApprovingReviewCount": 1,
                                            "requiredStatusChecks": [], "pushAllowances": 2})
        line = self.setup_stops()
        for x in ("signed commits (was on)", "required approvals (was 2)", "required check 'ci/build'",
                  "push allowances (was 3)"):
            self.assertIn(x, line)

    def test_a_check_untied_from_its_app_is_named(self):
        self.rule()
        self.patch_state(rule_update_drops={"requiredStatusChecks": [{"context": "ci/build", "app": None}]})
        self.assertIn("required check 'ci/build'", self.setup_stops())

    def test_a_setting_that_did_not_take_is_named(self):
        self.rule()
        self.patch_state(rule_update_drops={"allowsDeletions": True})
        self.assertIn("NOT added: deletions blocked (GitHub accepted it, but it did not take effect)",
                      self.setup_stops())

    def test_refused_update_changes_nothing(self):
        self.rule()
        self.patch_state(rule_update_error="Must have admin rights to Repository.")
        self.assertIn("Must have admin rights", self.setup_stops())
        self.assertEqual(self.st()["rule"], self.TEAM)

    def test_a_write_that_landed_behind_an_error_is_reported_as_added(self):
        self.rule()
        self.patch_state(rule_update_lands_then_fails=True)
        line = self.setup_stops()  # the check is not attempted after an error
        self.assertIn("protection: main -> added: conversation resolution required, admins included, "
                      "force pushes blocked, deletions blocked; NOT added: required check", line)
        self.assertNotIn("NOT APPLIED", line)
        self.assertIn("added: required check 'factory/review-gate'; existing rules kept", self.fx("setup").stdout)

    def test_a_loss_behind_an_error_is_named(self):
        self.rule()
        self.patch_state(rule_update_lands_then_fails=True, rule_update_drops={"requiresCommitSignatures": False})
        self.assertIn("signed commits (was on)", self.setup_stops())

    def test_an_error_that_cannot_be_checked_does_not_claim_anything(self):
        self.rule()
        self.patch_state(rule_update_lands_then_fails=True, rule_read_fail_at=2)
        line = self.setup_stops()
        self.assertIn("could not be checked", line)
        self.assertNotIn("NOT APPLIED", line)
        self.assertNotIn("-> added", line)

    def test_refused_check_says_what_was_added_and_what_was_not(self):
        self.rule()
        self.patch_state(contexts_error=[422, "Validation Failed"])
        line = self.setup_stops()
        self.assertIn("added: conversation resolution required", line)
        self.assertIn("NOT added: required check 'factory/review-gate' (", line)
        self.assertIn("Validation Failed", line)

    def test_unverified_write_is_not_called_done(self):
        self.rule()
        self.patch_state(rule_read_fail_at=2)
        self.assertIn("could not be checked", self.setup_stops())

    def test_force_push_exceptions_are_kept_and_mentioned(self):
        self.rule(bypassForcePushAllowances=2, allowsForcePushes=False)
        self.assertIn("note: 2 force-push exception(s) on main were kept", self.fx("setup").stdout)
        self.assertEqual(self.st()["rule"]["bypassForcePushAllowances"], 2)

    def test_the_named_branch_is_the_one_changed(self):
        self.rule(pattern="develop")
        self.assertIn("protection: develop -> added:", self.fx("setup", "--branch", "develop").stdout)

    def test_refused_put_still_says_not_applied(self):
        self.patch_state(protection_put_error=[403, "Forbidden"])
        self.assertIn("NOT APPLIED on main", self.setup_stops())


class SettingsTest(FxBase):
    """Layered settings: built-in, then global preferences, then the project's merged config."""
    git = SidecarSourceTest.git
    origin = SidecarSourceTest.origin

    CHECK = {"name": "ios", "run": "make ios", "why": "needs a simulator"}

    def prefs(self, data):
        self.write("xdg/software-factory/preferences.json", data if isinstance(data, str) else json.dumps(data))

    def project(self, data):
        self.write(".factory/config.json", data if isinstance(data, str) else json.dumps(data))

    def settings(self):
        """{key: (value, source)} as `fx settings` prints them."""
        out = self.fx("settings").stdout
        rows = re.findall(r"^(\S+) = (.*?)  \((built-in|global|project)\)$", out, re.M)
        return {k: (json.loads(v), src) for k, v, src in rows}

    def test_enabling_land_warns_about_protection(self):
        """Enabling landing saves the setting and names protection that will make fx land refuse."""
        self.patch_state(rule=dict(SetupProtectionTest.TEAM, requiresConversationResolution=True))
        p = self.fx("settings", "set", "land.enabled", "true")
        self.assertIn("set land.enabled = true", p.stdout)
        self.assertIn("fx land", p.stderr)
        self.assertIn("conversation resolution", p.stderr)

    def test_defaults(self):
        """no files → every key at its built-in value, source `built-in`."""
        got = self.settings()
        self.assertEqual({k: src for k, (_, src) in got.items()}, {k: "built-in" for k in got})
        self.assertEqual({k: v for k, (v, _) in got.items()}, {
            "ci.draft_until_qa_pass": False, "delivery.mode": "per_task", "docs.paths": ["docs/**"],
            "docs.never": ["**/SKILL.md", "**/CLAUDE.md", "**/AGENTS.md", "**/GEMINI.md", "**/skills/**", "**/agents/**",
                           "**/commands/**", "**/prompts/**", "**/.claude/**", "**/.github/**", "**/.factory/**",
                           "**/test-cases/**", "**/use-cases/**"],
            "land.enabled": False, "qa.host_only_checks": [], "github.user": None})

    def test_order(self):
        """global `delivery.mode="plan"` → `plan`/`global`; project `"wave"` → `wave`/`project`; project `"per_task"`
        beats global `"plan"`."""
        self.prefs({"delivery": {"mode": "plan"}})
        self.assertEqual(self.settings()["delivery.mode"], ("plan", "global"))
        for mode in ("wave", "per_task"):
            self.project({"delivery": {"mode": mode}})
            self.assertEqual(self.settings()["delivery.mode"], (mode, "project"))

    def test_never_lists_add_up(self):
        """global `["a/**"]` + project `["b/**"]` → both, plus the built-in list."""
        built_in = self.settings()["docs.never"][0]
        self.prefs({"docs": {"never": ["a/**"]}})
        self.assertEqual(self.settings()["docs.never"], (built_in + ["a/**"], "global"))
        self.project({"docs": {"never": ["b/**"]}})
        self.assertEqual(self.settings()["docs.never"], (built_in + ["a/**", "b/**"], "project"))

    def test_unmerged_edit_has_no_effect(self):
        """origin's `config.json` lacks the key, the working file sets `land.enabled` → `false`."""
        self.project({"qa": {"required": True}})
        self.origin()
        self.project({"land": {"enabled": True}, "github": {"user": "octo"}})
        got = self.settings()
        self.assertEqual(got["land.enabled"], (False, "built-in"))
        # github.user is needed before any GitHub call, so the checkout's own file counts
        self.assertEqual(got["github.user"], ("octo", "project"))
        # nor can an unmerged bad value elsewhere in the file stop the account lookup
        self.project({"ci": 5, "github": {"user": "octo"}})
        self.assertEqual(self.settings()["github.user"], ("octo", "project"))

    def test_bad_values_name_file_and_key(self):
        """bad JSON; `delivery.mode="weekly"`; `ci.draft_until_qa_pass="yes"`; a host check without `run` → exit 3,
        one line with the file and key."""
        no_run = {k: v for k, v in self.CHECK.items() if k != "run"}
        cases = [({"delivery": {"mode": "weekly"}}, "delivery.mode"),
                 ({"ci": {"draft_until_qa_pass": "yes"}}, "ci.draft_until_qa_pass"),
                 ({"qa": {"host_only_checks": [no_run]}}, "qa.host_only_checks"),
                 ({"qa": {"host_only_checks": [self.CHECK, self.CHECK]}}, "qa.host_only_checks"),
                 ({"qa": {"host_only_checks": [dict(self.CHECK, paths=[""])]}}, "qa.host_only_checks"),
                 ({"docs": {"paths": "docs/**"}}, "docs.paths"),
                 ({"github": {"user": ""}}, "github.user"),
                 ({"land": True}, "land"),
                 ("{nope", "not valid JSON")]
        for where, put in (("preferences.json", self.prefs), (".factory/config.json", self.project)):
            for data, key in cases:
                with self.subTest(where=where, data=data):
                    put(data)
                    p = self.fx("settings", ok=None)
                    self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                    self.assertEqual(len(p.stderr.strip().splitlines()), 1, p.stderr)
                    self.assertIn(where, p.stderr)
                    self.assertIn(key, p.stderr)
            put({})

        path = os.path.join(self.dir, ".factory/config.json")
        mod = self.module()
        self.addCleanup(os.chmod, path, 0o644)
        for name, body, mode in (("a list", b"[]", 0o644), ("not UTF-8", b'{"a": "\xff"}', 0o644),
                                 ("mode 000", b"{}", 0)):
            if not mode and os.geteuid() == 0:
                continue  # root reads it anyway
            with open(path, "wb") as f:
                f.write(body)
            os.chmod(path, mode)
            for args in (("settings",), ("settings", "set", "ci.draft_until_qa_pass", "true")):
                with self.subTest(name, args=args):
                    p = self.fx(*args, ok=None)
                    self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                    self.assertEqual(len(p.stderr.strip().splitlines()), 1, p.stderr)
                    self.assertIn(".factory/config.json", p.stderr)
            with self.subTest(name, call="github_user"):
                with self.assertRaises(mod.FxError) as caught:
                    mod.github_user()
                self.assertIn(".factory/config.json", str(caught.exception))
            os.chmod(path, 0o644)

        with open(path, "wb") as f:
            f.write(b'{"a": "\xff"}')
        self.origin()
        self.project({})  # only the merged copy, read with `git show`, is bad now
        with self.subTest("merged copy not UTF-8"):
            p = self.fx("settings", ok=None)
            self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
            self.assertEqual(len(p.stderr.strip().splitlines()), 1, p.stderr)
            self.assertIn(".factory/config.json (origin/main)", p.stderr)

    def module(self):
        """fx loaded in this process, reading this test's factory folder."""
        loader = importlib.machinery.SourceFileLoader("fx_settings_test_mod", FX)
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(mod)
        mod._factory_dir.append(os.path.join(self.dir, ".factory"))
        env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": os.path.join(self.dir, "xdg")})
        env.start()
        self.addCleanup(env.stop)
        return mod

    def test_unknown_key_warns(self):
        """`ci.drafts` → stderr warning, exit 0."""
        self.project({"ci": {"drafts": True}, "board": {"x": 1}, "qa": {"required": False}, "lanes": {}, "platform": "ios"})
        p = self.fx("settings")
        self.assertEqual(len(p.stderr.strip().splitlines()), 1, p.stderr)
        self.assertIn(".factory/config.json", p.stderr)
        self.assertIn("unknown setting ci.drafts", p.stderr)

    def test_set_project_and_global(self):
        """writes one key, keeps the others and their order; project output contains `takes effect once merged`;
        a bad value writes nothing."""
        self.project({"qa": {"required": False}, "board": {"n": 1}, "ci": {"other": 1}})
        out = self.fx("settings", "set", "ci.draft_until_qa_pass", "true").stdout
        self.assertIn("takes effect once merged", out)
        path = os.path.join(self.dir, ".factory/config.json")
        data = json.load(open(path))
        self.assertEqual(list(data), ["qa", "board", "ci"])
        self.assertEqual(data, {"qa": {"required": False}, "board": {"n": 1},
                                "ci": {"other": 1, "draft_until_qa_pass": True}})

        prefs = os.path.join(self.dir, "xdg/software-factory/preferences.json")
        for args in (("--global", "delivery.mode", '"wave"'), ("land.enabled", "true", "--global")):
            out = self.fx("settings", "set", *args).stdout
            self.assertNotIn("once merged", out)
        self.assertEqual(json.load(open(prefs)), {"delivery": {"mode": "wave"}, "land": {"enabled": True}})
        self.assertEqual(json.load(open(path)), data)

        before = open(path).read(), open(prefs).read()
        for key, value in (("delivery.mode", '"weekly"'), ("delivery.mode", "wave"), ("ci.drafts", "true"),
                           ("board", "{}")):
            for extra in ((), ("--global",)):
                with self.subTest(key=key, value=value, extra=extra):
                    p = self.fx("settings", "set", key, value, *extra, ok=None)
                    self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                    self.assertIn(key, p.stderr)
        self.assertEqual((open(path).read(), open(prefs).read()), before)

    def test_set_replaces_the_file_whole_and_never_ends_in_a_traceback(self):
        self.project({"qa": {"required": False}})
        path = os.path.join(self.dir, ".factory/config.json")
        os.chmod(path, 0o640)
        with open(path, "rb") as held:  # a reader that has the old file open keeps all of it
            before = held.read()
            self.fx("settings", "set", "land.enabled", "true")
            held.seek(0)
            self.assertEqual(held.read(), before)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o640)
        self.assertEqual([f for f in os.listdir(os.path.dirname(path)) if ".tmp" in f], [])
        prefs, kept = os.path.join(self.dir, "xdg/software-factory/preferences.json"), os.path.join(self.dir, "dotfiles.json")
        os.makedirs(os.path.dirname(prefs), exist_ok=True)
        self.write("dotfiles.json", "{}")
        os.symlink(kept, prefs)  # preferences kept in a dotfiles folder stay there
        self.fx("settings", "set", "land.enabled", "true", "--global")
        self.assertTrue(os.path.islink(prefs))
        self.assertEqual(json.load(open(kept)), {"land": {"enabled": True}})
        if os.geteuid() == 0:
            return  # root writes anything
        now = open(path).read()
        for target, mode in ((path, 0o444), (os.path.dirname(path), 0o555)):
            old = os.stat(target).st_mode & 0o777
            os.chmod(target, mode)
            try:
                p = self.fx("settings", "set", "land.enabled", "false", ok=None)
            finally:
                os.chmod(target, old)
            with self.subTest(target=target):
                self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                self.assertEqual(len(p.stderr.strip().splitlines()), 1, p.stderr)
                self.assertIn(".factory", p.stderr)
                self.assertEqual(open(path).read(), now)

    def test_github_user_reads_local_files_only(self):
        """`github_user()` never calls `gh`; the project value wins over the global one."""
        mod = self.module()
        with mock.patch.object(mod, "run", side_effect=AssertionError("no command may run")):
            self.assertIsNone(mod.github_user())
            self.prefs({"github": {"user": "me"}})
            self.assertEqual(mod.github_user(), "me")
            self.project({"github": {"user": "work"}})
            self.assertEqual(mod.github_user(), "work")
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "relative"}):
            self.assertEqual(mod.prefs_path(), os.path.expanduser("~/.config/software-factory/preferences.json"))


def account_state(active_repos=(), active_boards=(), owner_repos=("acme/app",), owner_boards=("PVT_1",)):
    return {"active": "active", "accounts": {
        "active": {"token": "fake-active-token", "repos": active_repos, "boards": active_boards},
        "acme": {"token": "fake-owner-token", "repos": owner_repos, "boards": owner_boards},
    }, "calls": [], "call_accounts": []}


class AccountTest(FxBase):
    prefs = SettingsTest.prefs
    git = SidecarSourceTest.git
    origin = SidecarSourceTest.origin

    def setUp(self):
        super().setUp()
        self.addCleanup(shutil.rmtree, self.dir)
        self._plain(5)

    def close(self, ok=True, **env):
        return self.fx("close", "5", ok=ok, env=dict(GH_REPO="acme/app", **env))

    def token_calls(self):
        return [c for c in self.st()["calls"] if c[:2] == ["auth", "token"]]

    def test_gh_repo_is_passed_explicitly_to_repo_view(self):
        self.patch_state(checkout_repo="other/local")
        self.close()
        view = next(c for c in self.st()["calls"] if c[:2] == ["repo", "view"])
        self.assertIn("acme/app", view)
        self.assertEqual(self.st()["issues"]["5"]["state"], "closed")

    def test_fallback_matches_account_case_and_a_renamed_repo_id(self):
        self.patch_state(**account_state(), checkout_repo="acme/app",
                         repo_rows={"acme/old": {"id": 1, "full_name": "acme/app"}})
        p = self.fx("close", "5", env={"GH_REPO": "AcMe/old"})
        self.assertIn("using gh account 'acme'", p.stderr)
        self.assertIn(["auth", "token", "--user", "acme", "--hostname", "github.com"], self.token_calls())
        self.assertEqual(self.st()["issues"]["5"]["state"], "closed")
        self.patch_state(**account_state(), repo_rows={"acme/old": {"id": 99, "full_name": "acme/app"}})
        p = self.fx("close", "5", ok=None, env={"GH_REPO": "AcMe/old"})
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertNotIn("using gh account", p.stderr)

    def test_server_ignores_configured_user_and_warns_once(self):
        self.prefs({"github": {"user": "acme"}})
        self.git("remote", "add", "origin", "forge.example:acme/app.git")
        path = self.fake_ssh()
        for env in ({}, {"GH_HOST": "forge.example"}, {"GH_REPO": "forge.example/acme/app"}):
            with self.subTest(env=env):
                self.patch_state(**account_state(active_repos=("acme/app",)), checkout_host="forge.example")
                p = self.fx("close", "5", env={**path, **env})
                self.assertEqual(len(p.stderr.splitlines()), 1, p.stderr)
                self.assertIn("github.user", p.stderr)
                self.assertIn("active", p.stderr)
                self.assertEqual([c for c in self.token_calls() if "--user" in c], [])
                self.assertEqual({login for _, login in self.st()["call_accounts"]}, {"active"})

    ALIASES = {"github-work": "github.com", "Work.Case": "SSH.github.com", "ghe-work": "acme.ghe.com", "broken": ""}

    def remote(self, url, name="origin"):
        subprocess.run(["git", "remote", "remove", name], cwd=self.dir, capture_output=True)
        self.git("remote", "add", name, url)

    def test_other_names_of_github_keep_the_chosen_account_and_the_fallback(self):
        env = self.fake_ssh(**self.ALIASES)
        for url in ("git@github-work:acme/app.git", "github-work:acme/app.git", "ssh://Work.Case:443/acme/app.git",
                    "ssh://ssh.github.com:443/acme/app.git", "https://www.github.com/acme/app"):
            self.remote(url)
            for prefs in ({"github": {"user": "acme"}}, {}):
                with self.subTest(url=url, prefs=prefs):
                    self.prefs(prefs)
                    self.patch_state(**account_state(active_repos=("acme/app",) if prefs else ()), call_hosts=[])
                    p = self.fx("close", "5", env=env)
                    self.assertNotIn("ignored", p.stderr)
                    self.assertEqual("using gh account 'acme'" in p.stderr, not prefs, p.stderr)
                    writes = {login for c, login in self.st()["call_accounts"] if "PATCH" in c}
                    self.assertEqual(writes, {"acme"})
                    self.assertEqual({host for _, host in self.st()["call_hosts"]}, {"github.com"})

    def test_ssh_is_asked_once_per_alias_and_never_for_github_itself(self):
        env = self.fake_ssh(**self.ALIASES)
        log = os.path.join(self.dir, "ssh.log")
        for url in ("git@github.com:acme/app.git", "https://forge.example/acme/app"):
            self.remote(url)
            self.patch_state(checkout_host="github.com" if "github" in url else "forge.example")
            self.fx("close", "5", env=env)
            self.assertFalse(os.path.exists(log), url)
        self.patch_state(checkout_host="github.com")
        self.remote("git@github-work:acme/app.git")
        self.fx("close", "5", env=env)
        self.assertEqual(Path(log).read_text().splitlines(), ["['-G', '--', 'github-work']"])

    def test_ssh_host_keeps_its_name_when_ssh_fails(self):
        mod = _load_fx_module("fx_ssh_host")
        with mock.patch.dict(os.environ, self.fake_ssh(**self.ALIASES)):
            for url, host in (("git@broken:acme/app.git", "broken"), ("git@-oProxyCommand=x:acme/app.git", None),
                              ("ssh://-Fx/acme/app", "-fx"), ("git@ghe-work:acme/app.git", "acme.ghe.com")):
                with self.subTest(url=url):
                    self.assertEqual((mod._remote_identity(url) or (None,))[0], host)
            mod._remote_identity("git@ghe-work:acme/other.git")  # a known alias isn't looked up again
            asked = Path(self.dir, "ssh.log").read_text().splitlines()
            self.assertEqual(asked, [f"['-G', '--', '{name}']" for name in ("broken", "-Fx", "ghe-work")])
        for failure in (FileNotFoundError("ssh"), subprocess.TimeoutExpired("ssh", 5)):
            mod = _load_fx_module("fx_ssh_host_failure")
            with mock.patch.object(mod.subprocess, "run", side_effect=failure) as call:
                self.assertEqual(mod._remote_identity("git@github-work:acme/app.git"), ("github-work", "acme/app"))
                self.assertLessEqual(call.call_args[1]["timeout"], 10)

    def ghe_state(self, **fields):
        """gh signed in to github.com and acme.ghe.com; the repository is on acme.ghe.com."""
        data = account_state(active_repos=("acme/app",))
        data["accounts"]["active"]["host"] = "acme.ghe.com"
        data["accounts"]["acme"]["host"] = "acme.ghe.com"
        data["accounts"]["public"] = {"token": "fake-public-token", "repos": ["acme/app"], "boards": [],
                                      "host": "github.com"}
        return dict(data, checkout_host="acme.ghe.com", call_hosts=[], **fields)

    def test_every_gh_command_goes_to_the_repository_host(self):
        env = self.fake_ssh(**self.ALIASES)
        self.write("spy.py", "import os, runpy, sys\nfx = sys.argv[1]\nsys.argv = sys.argv[1:]\ntry:\n"
                   "    runpy.run_path(fx, run_name='__main__')\nfinally:\n    print('parent', os.environ.get('GH_HOST'))\n")
        for url, repo_env in (("https://acme.ghe.com/acme/app.git", {}), ("git@ghe-work:acme/app.git", {}),
                              ("https://github.com/acme/other.git", {"GH_REPO": "acme.ghe.com/acme/app"})):
            self.remote(url)
            for prefs, login in (({}, "active"), ({"github": {"user": "acme"}}, "acme")):
                with self.subTest(url=url, login=login):
                    self.prefs(prefs)
                    self.patch_state(**self.ghe_state())
                    p = self.fx("close", "5", env={**env, **repo_env})
                    self.assertEqual(p.stderr, "")
                    self.assertEqual({host for _, host in self.st()["call_hosts"]}, {"acme.ghe.com"})
                    self.assertTrue([c for c, _ in self.st()["call_hosts"] if c[0] == "api"])
                    self.assertEqual({who for _, who in self.st()["call_accounts"]}, {login})
                    if prefs:
                        self.assertEqual(self.token_calls(),
                                         [["auth", "token", "--user", "acme", "--hostname", "acme.ghe.com"]])
        self.patch_state(**self.ghe_state())
        base = self.account_env(**env)
        del base["GH_REPO"]
        self.remote("https://acme.ghe.com/acme/app.git")
        p = subprocess.run([sys.executable, "spy.py", FX, "close", "5"], cwd=self.dir, env=base,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual((p.returncode, p.stdout.splitlines()[-1]), (0, "parent None"), p.stdout + p.stderr)

    def test_a_repository_on_github_com_with_gh_signed_in_only_elsewhere(self):
        """`gh api` goes to the only host gh is signed in to, `gh pr` to the remote's: fx names the host for both."""
        self.remote("https://github.com/acme/app.git")
        for env in ({}, {"GH_TOKEN": "exported"}):
            with self.subTest(env=env):
                self.patch_state(checkout_host="github.com", signed_in=["acme.ghe.com"], call_hosts=[], calls=[])
                self.fx("close", "5", env=env)
                self.assertEqual({host for _, host in self.st()["call_hosts"]}, {"github.com"})
        self.patch_state(signed_in=["github.com", "acme.ghe.com"], call_hosts=[], calls=[])
        self.fx("close", "5")
        self.assertEqual({host for _, host in self.st()["call_hosts"]}, {"github.com"})

    def test_a_timeout_while_looking_up_the_fallback_keeps_the_first_error(self):
        mod = _load_fx_module("fx_fallback_timeout")
        self.patch_state(**account_state())
        old = os.getcwd()
        self.addCleanup(os.chdir, old)
        os.chdir(self.dir)
        real = mod.run

        def run(cmd, **kw):
            if cmd[1:3] == ["auth", "token"]:
                return subprocess.CompletedProcess(cmd, 124, "", "gh auth token... timed out after 120s")
            return real(cmd, **kw)

        err = io.StringIO()
        with mock.patch.dict(os.environ, self.account_env(), clear=True), mock.patch.object(mod, "GH", FAKE),                 mock.patch.object(mod, "run", side_effect=run), contextlib.redirect_stderr(err),                 self.assertRaisesRegex(mod.FxError, "Not Found|Could not resolve"):
            mod.repo()
        self.assertIn("gh auth token timed out for account 'acme'", err.getvalue())

    def test_only_fx_own_timeouts_are_reported_as_timeouts(self):
        """A program that ends with 124 and says "timed out after" by itself still gets its command named."""
        mod = _load_fx_module("fx_timeouts")
        with self.assertRaisesRegex(mod.FxError, r"^sh -c .*\.\.\. failed: proxy timed out after 3s"):
            mod.run(["sh", "-c", "echo proxy timed out after 3s >&2; exit 124"])
        slow = mod.run([sys.executable, "-c", "import time; time.sleep(9)"], check=False, timeout=0.2)
        with self.assertRaisesRegex(mod.FxError, r"^[^\n]*\.\.\. timed out after 0\.2s$"):
            mod.check_run(slow, True)

    def test_a_board_fallback_needs_write_access(self):
        self.board()
        for access in ("read", "write"):
            with self.subTest(access=access):
                data = account_state(active_repos=("acme/app",))
                data["accounts"]["acme"]["board_access"] = access
                self.patch_state(**data)
                p = self.fx("sync", "5", ok=None, env={"GH_REPO": "acme/app"})
                if access == "write":
                    self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                    self.assertIn("using gh account 'acme'", p.stderr)
                else:
                    self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                    self.assertNotIn("using gh account", p.stderr)
                    self.assertIn("gh account 'acme' can only read the board", p.stderr)
                    self.assertIn("not visible to gh account", p.stderr)

    def test_an_account_whose_repo_does_not_match_is_named(self):
        """An old remote URL whose name now belongs to another repository: the account is skipped, and fx says so."""
        self.remote("https://github.com/acme/old.git")
        for ident, code in ((1, 0), (99, 3)):  # renamed: the same id under both names
            with self.subTest(ident=ident):
                self.patch_state(**account_state(), checkout_repo="acme/old",
                                 repo_rows={"acme/old": {"id": ident, "full_name": "acme/app"}})
                p = self.fx("close", "5", ok=None)
                self.assertEqual(p.returncode, code, p.stdout + p.stderr)
                self.assertEqual("using gh account 'acme'" in p.stderr, not code, p.stderr)
                self.assertEqual("gh account 'acme' was not used: acme/old and acme/app are not shown to be the same "
                                 "repository" in p.stderr, bool(code), p.stderr)

    def test_access_errors_behind_a_prefix(self):
        """gh's merge and checks commands put their own words before GitHub's error."""
        mod = _load_fx_module("fx_access_prefix")
        denied = lambda err: mod._access_denied(subprocess.CompletedProcess([], 1, "", err))
        for err in ("HTTP 404: Not Found (https://api.github.com/x)", "gh: Not Found (HTTP 404)",
                    "failed to merge pull request: HTTP 403: Resource not accessible by integration",
                    "failed to run merge: HTTP 404: Not Found (https://api.github.com/graphql)",
                    "error fetching checks: HTTP 403: Forbidden (https://api.github.com/x)",
                    "failed to fetch checks: GraphQL: Could not resolve to a Repository with the name 'a/b'. (repository)"):
            with self.subTest(err=err):
                self.assertTrue(denied(err))
        for err in ("failed to merge pull request: HTTP 405: not mergeable", "HTTP 502: Bad Gateway",
                    "GraphQL: Could not resolve to a PullRequest with the number of 7. (repository.pullRequest)",
                    "could not find pull request diff: HTTP 406: too large", "no checks reported on the 'x' branch"):
            with self.subTest(err=err):
                self.assertFalse(denied(err))

    def test_a_bracket_in_an_ssh_user_name_is_no_known_host(self):
        """git decodes the user name first: with `%5Bforge.example%5D` as the user it connects to forge.example."""
        mod = _load_fx_module("fx_bracket_host")
        address = "ssh://{}@github.com/acme/app".format
        for user in ("%5Bforge.example%5D", "%5bforge.example%5d", "a%5Bb"):
            with self.subTest(user=user):
                self.assertIsNone(mod._remote_identity(address(user)))
        self.assertEqual(mod._remote_identity(address("a%40b")), ("github.com", "acme/app"))

    def test_the_fallback_account_brings_no_gh_host_to_git(self):
        mod = _load_fx_module("fx_fallback_env")
        self.remote("https://acme.ghe.com/acme/app.git")
        data = self.ghe_state()
        data["accounts"]["active"]["repos"] = []
        self.patch_state(**data)
        env = self.account_env()
        del env["GH_REPO"]
        old = os.getcwd()
        self.addCleanup(os.chdir, old)
        os.chdir(self.dir)
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(mod, "GH", FAKE), \
                contextlib.redirect_stderr(io.StringIO()):
            mod.repo()
            self.assertEqual(mod.gh_env(), {"GH_TOKEN": "fake-owner-token"})
            self.assertEqual(mod._gh_host_env(), {"GH_HOST": "acme.ghe.com"})

    def test_enterprise_server_gets_every_command_and_an_exported_host_wins(self):
        self.remote("https://forge.example/acme/app.git")
        for env in ({}, {"GH_HOST": "forge.example"}):
            with self.subTest(env=env):
                self.patch_state(checkout_host="forge.example", signed_in=["forge.example", "github.com"], call_hosts=[],
                                 calls=[])
                self.fx("close", "5", env=env)
                self.assertEqual({host for _, host in self.st()["call_hosts"]}, {"forge.example"})
                self.assertEqual(len(self.token_calls()), 0 if env else 1)
        self.patch_state(call_hosts=[])
        self.fx("close", "5", ok=None, env={"GH_HOST": "github.com"})
        self.assertEqual({host for _, host in self.st()["call_hosts"]}, {"github.com"})

    def test_a_host_gh_does_not_know_never_becomes_gh_host(self):
        """A mirror elsewhere must not take the commands away from the repository gh can reach."""
        self.remote("https://github.com/acme/app.git")
        self.remote("https://mirror.example/acme/app.git", "upstream")
        self.prefs({"github": {"user": "acme"}})
        self.patch_state(**account_state(active_repos=("acme/app",)), call_hosts=[])
        self.assertEqual(self.fx("close", "5").stderr, "")
        self.assertEqual({who for _, who in self.st()["call_accounts"]}, {"acme"})
        self.git("remote", "remove", "origin")
        self.patch_state(call_hosts=[])
        self.fx("close", "5", env={"GH_REPO": "acme/app"})
        self.assertEqual({host for _, host in self.st()["call_hosts"]}, {"github.com"})

    def test_an_exported_token_does_not_make_a_host_known(self):
        """gh offers an exported token to any server or *.ghe.com name; only signed-in hosts and github.com count."""
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(self.dir)
        self.remote("https://github.com/acme/app.git")
        for mirror, env in (("mirror.example", {"GH_ENTERPRISE_TOKEN": "fake-exported-token"}),
                            ("mirror.example", {"GITHUB_ENTERPRISE_TOKEN": "fake-exported-token"}),
                            ("mirror.ghe.com", {"GH_TOKEN": "fake-exported-token"}),
                            ("mirror.ghe.com", {"GITHUB_TOKEN": "fake-exported-token"})):
            self.remote(f"https://{mirror}/acme/app.git", "upstream")
            for resolved in (False, True):
                if resolved:
                    self.git("config", "remote.upstream.gh-resolved", "base")
                for signed_in in (["github.com"], ["github.com", "other.example"], ["other.example", "third.example"]):
                    with self.subTest(mirror=mirror, env=env, signed_in=signed_in, resolved=resolved):
                        self.patch_state(signed_in=signed_in, call_hosts=[])
                        p = self.fx("close", "5", env=env)
                        self.assertEqual({host for _, host in self.st()["call_hosts"]}, {"github.com"})
                        self.assertNotIn("fake-exported-token", p.stdout + p.stderr)
                        mod = _load_fx_module("fx_known_hosts")  # fx itself means the same repository
                        with mock.patch.dict(os.environ, {**self.account_env(), **env, "GH_REPO": ""}), \
                                mock.patch.object(mod, "GH", FAKE):
                            self.assertEqual(mod._remote_repo(), ("github.com", "acme/app"))

    def test_an_exported_token_never_chooses_the_host(self):
        """fx can't tell an Enterprise server from a GitLab one: like gh, it waits for GH_HOST, GH_REPO or a sign-in."""
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(self.dir)
        for host, key, others in (("forge.example", "GH_ENTERPRISE_TOKEN", ()),
                                  ("forge.example", "GITHUB_ENTERPRISE_TOKEN", ()), ("acme.ghe.com", "GH_TOKEN", ()),
                                  ("forge.example", "GH_ENTERPRISE_TOKEN", ("mirror.example",))):
            env = {key: "fake-exported-token"}
            self.remote(f"https://{host}/acme/app.git")
            for other in others:
                self.remote(f"https://{other}/acme/app.git", "upstream")
            with self.subTest(host=host, env=env, others=others):
                self.patch_state(checkout_host=host, signed_in=["github.com"], call_hosts=[])
                mod = _load_fx_module("fx_exported_host")
                with mock.patch.dict(os.environ, {**self.account_env(), **env, "GH_REPO": ""}), \
                        mock.patch.object(mod, "GH", FAKE):
                    self.assertEqual(mod._gh_host_env(), {})
                p = self.fx("close", "5", ok=None, env=env)
                self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                self.assertIn("known GitHub host", p.stderr)
                self.assertNotIn("fake-exported-token", p.stdout + p.stderr)
                for named in ({"GH_HOST": host}, {"GH_REPO": f"{host}/acme/app"}):
                    self.patch_state(call_hosts=[])
                    self.fx("close", "5", env={**env, **named})
                    self.assertEqual({h for _, h in self.st()["call_hosts"]}, {host})

    def test_an_encoded_character_before_the_path_names_no_repository(self):
        """git decodes an ssh:// address: with the user name `evil.example%2F` it connects to evil.example."""
        mod = _load_fx_module("fx_encoded_host")
        for form, user in (("ssh://{}@github.com/acme/app.git", "evil.example%2F"),
                           ("ssh://{}@github%2Ecom/acme/app.git", "git"),
                           ("ssh://{}@github.com/acme/app", "git:evil%2f"),
                           ("https://{}@github.com/acme/app.git", "evil.example%2F"),
                           ("{}@github.com:acme/app.git", "evil%2F")):
            url = form.format(user)
            with self.subTest(url=url):
                self.assertIsNone(mod._land_remote_identity(url))
                self.assertIsNone(mod._remote_identity(url))
        for form, user in (("https://{}@acme.ghe.com/acme/app.git", "me%40corp.example"),
                           ("ssh://{}@acme.ghe.com:22/acme/app", "me%40x"),
                           ("{}@acme.ghe.com:acme/app.git", "me%40x")):  # a plain user name: landing alone stays strict
            url = form.format(user)
            with self.subTest(url=url), mock.patch.object(mod, "_ssh_hostname", side_effect=lambda host: host):
                self.assertIsNone(mod._land_remote_identity(url))
                self.assertEqual(mod._remote_identity(url), ("acme.ghe.com", "acme/app"))
        self.prefs({"github": {"user": "acme"}})
        self.remote("https://{}@acme.ghe.com/acme/app.git".format("me%40corp.example"))
        self.patch_state(**self.ghe_state())
        self.assertEqual(self.fx("close", "5").stderr, "")
        self.assertEqual({h for _, h in self.st()["call_hosts"]}, {"acme.ghe.com"})
        self.assertEqual({who for _, who in self.st()["call_accounts"]}, {"acme"})
        self.prefs({})
        self.patch_state(accounts=None)
        env = self.fake_ssh(**self.ALIASES)
        self.remote("https://forge.example/acme/app.git")
        self.remote("ssh://{}@mirror.example/acme/app.git".format("git%2F"), "upstream")
        self.patch_state(checkout_host="forge.example", call_hosts=[])
        self.fx("close", "5", env=env)
        self.assertEqual({h for _, h in self.st()["call_hosts"]}, {"forge.example"})

    def test_chosen_token_reaches_only_git_on_its_own_host(self):
        """git asks for a password for the remote's host: another host gets neither fx's helper nor its token."""
        env = self.fake_ssh(**self.ALIASES)
        self.write("bin/git", f"#!{sys.executable}\nimport os, subprocess, sys\nfrom urllib.parse import urlsplit\n"
                   f"git, args = {shutil.which('git')!r}, sys.argv[1:]\nif args[:1] != ['fetch']:\n    os.execv(git, [git, *args])\n"
                   "url = subprocess.run([git, 'remote', 'get-url', 'origin'], capture_output=True, text=True).stdout.strip()\n"
                   "host = urlsplit(url).netloc\n"
                   "p = subprocess.run([git, 'credential', 'fill'], input=f'protocol=https\\nhost={host}\\n\\n',\n"
                   "                   capture_output=True, text=True)\n"
                   "open('git.log', 'a').write(f\"{host} {os.environ.get('GH_TOKEN')} \"\n"
                   "                           f\"{'fake-owner-token' in p.stdout}\\n\")\nsys.exit(1)\n")
        os.chmod(os.path.join(self.dir, "bin/git"), 0o755)
        env = {"PATH": os.path.join(self.dir, "bin") + os.pathsep + env["PATH"], "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_ASKPASS": "false", "GH_REPO": "acme.ghe.com/acme/app"}
        self.prefs({"github": {"user": "acme"}})
        for url, target, own in (("https://github.com/acme/app.git", "acme.ghe.com/acme/app", False),
                                 ("https://acme.ghe.com/acme/app.git", "acme.ghe.com/acme/app", True),
                                 ("https://acme.ghe.com.evil.example/acme/app.git", "acme.ghe.com/acme/app", False),
                                 ("https://www.github.com/acme/app.git", "github.com/acme/app", True)):
            with self.subTest(url=url):
                self.remote(url)
                state = self.ghe_state() if "ghe" in target else account_state()
                self.patch_state(**dict({"checkout_host": "github.com"}, **state), credentials=[])
                log = Path(self.dir, "git.log")
                if log.exists():
                    log.unlink()
                self.fx("settings", env={**env, "GH_REPO": target})
                host = url.split("/")[2]
                self.assertEqual(set(log.read_text().splitlines()),
                                 {f"{host} fake-owner-token True" if own else f"{host} None False"})
                self.assertEqual(bool(self.st()["credentials"]), own)

    def test_chosen_token_helper_is_added_only_for_its_own_host(self):
        """Landing adds the helper by itself, so the helper function checks the host too."""
        mod = _load_fx_module("fx_helper_host")
        with mock.patch.dict(os.environ, GH_REPO="acme.ghe.com/acme/app"):
            for url, own in (("https://acme.ghe.com/acme/app", True), ("https://github.com/acme/app", False),
                             ("https://other.ghe.com/acme/app", False), ("acme.ghe.com:acme/app.git", False)):
                with self.subTest(url=url):
                    env = mod._git_credential_env({}, url, {"GH_TOKEN": "fake-owner-token"})
                    self.assertEqual(any("credential." in str(v) for v in env.values()), own, env)

    def test_env_token_wins(self):
        """GH_TOKEN set and github.user set → no auth token call."""
        self.prefs({"github": {"user": "active"}})
        for key in ("GH_TOKEN", "GITHUB_TOKEN"):
            with self.subTest(key=key):
                self.patch_state(**account_state())
                p = self.close(**{key: "fake-owner-token"})
                self.assertEqual(p.stderr, "")
                self.assertEqual(self.token_calls(), [])
                self.assertEqual({login for _, login in self.st()["call_accounts"]}, {"acme"})

    def test_github_user_used_once(self):
        """One auth token --user call for a command with many reads."""
        self.patch_state(**account_state())
        self.prefs({"github": {"user": "acme"}})
        p = self.close()
        self.assertEqual(p.stderr, "")
        self.assertEqual(self.token_calls(), [["auth", "token", "--user", "acme", "--hostname", "github.com"]])
        self.assertGreater(len(self.st()["call_accounts"]), 3)
        self.assertEqual({login for _, login in self.st()["call_accounts"]}, {"acme"})

    def test_not_signed_in_uses_active(self):
        """Not signed in as github.user → one note, command works."""
        self.patch_state(**account_state(active_repos=("acme/app",)))
        self.prefs({"github": {"user": "missing"}})
        p = self.close()
        self.assertEqual(len(p.stderr.splitlines()), 1, p.stderr)
        self.assertIn("missing", p.stderr)
        self.assertIn("active", p.stderr)
        self.assertEqual(self.token_calls(), [["auth", "token", "--user", "missing", "--hostname", "github.com"]])

    def test_old_gh_uses_active(self):
        """An older gh without auth token --user → one note, command works."""
        self.patch_state(**account_state(active_repos=("acme/app",)), no_token_user=True)
        self.prefs({"github": {"user": "acme"}})
        p = self.close()
        self.assertEqual(len(p.stderr.splitlines()), 1, p.stderr)
        self.assertIn("active", p.stderr)
        self.assertEqual(self.token_calls(), [["auth", "token", "--user", "acme", "--hostname", "github.com"]])

    def test_fallback_to_board_owner_then_repo_owner(self):
        """Active gets 404 → works, one line containing fx settings set github.user; also for 403."""
        self.board()
        with open(os.path.join(self.dir, ".factory/config.json")) as f:
            cfg = json.load(f)
        cfg["board"]["owner"] = "board-owner"
        self.write(".factory/config.json", json.dumps(cfg))
        for status, board_repos, chosen in ((404, ["acme/app"], "board-owner"), (403, [], "acme"),
                                            (404, [], "acme")):
            with self.subTest(status=status, chosen=chosen):
                data = account_state()
                data["accounts"]["board-owner"] = {"token": "fake-board-token", "repos": board_repos,
                                                    "boards": ["PVT_1"]}
                self.patch_state(**data, repo_denied_status=status,
                                 repo_graphql_error=(status == 404 and chosen == "acme"))
                p = self.close()
                self.assertEqual(len(p.stderr.splitlines()), 1, p.stderr)
                self.assertIn("fx settings set github.user", p.stderr)
                self.assertIn(chosen, p.stderr)
                tried = ["board-owner"] if chosen == "board-owner" else ["board-owner", "acme"]
                self.assertEqual(self.token_calls(), [["auth", "token", "--user", name, "--hostname", "github.com"] for name in tried])
                confirmations = [login for call, login in self.st()["call_accounts"] if call == ["api", "repos/acme/app"]]
                self.assertEqual(confirmations, ["active", "board-owner"] if status == 403 else [])
                writes = [login for call, login in self.st()["call_accounts"] if "-X" in call]
                self.assertEqual(writes, [chosen])

    def test_ambiguous_graphql_error_needs_rest_denial(self):
        """REST success, a server error, or an unknown repo leaves the GraphQL failure intact."""
        message = "This organization enforces SAML SSO"
        for status, target in ((0, "acme/app"), (502, "acme/app"), (403, "")):
            with self.subTest(status=status, target=target):
                self.patch_state(**account_state(active_repos=("acme/app",)),
                                 repo_view_errors={"active": message},
                                 repo_errors={"active": [status, "REST probe failed"]})
                p = self.fx("close", "5", ok=None, env={"GH_REPO": target})
                self.assertEqual(p.returncode, 3)
                self.assertIn("GraphQL: " + message, p.stderr)
                self.assertEqual(self.token_calls(), [])
                calls = self.st()["calls"]
                self.assertEqual(calls.count(["api", "repos/acme/app"]), int(bool(target)), calls)

    def test_repo_target_remote_formats(self):
        """Find the GitHub target in HTTPS, SSH, SCP, partial clone and resolved remotes."""
        mod = _load_fx_module("fx_repo_target")
        for url, annotation, resolved, expected in (
                ("https://github.com/acme/app.git", "", "", "acme/app"),
                ("ssh://git@github.com:22/acme/app.git", "", "", "acme/app"),
                ("git@github.com:acme/app.git", "", "", "acme/app"),
                ("https://github.com/acme/app.git", " [blob:none]", "", "acme/app"),
                ("https://github.com/acme/fork.git", "", "github.com/acme/app", "acme/app")):
            with self.subTest(url=url, annotation=annotation, resolved=resolved):
                lines = f"origin\t{url} (fetch){annotation}\norigin\t{url} (push)\n"
                replies = [subprocess.CompletedProcess([], 0, answer, "") for answer in (lines, resolved)]
                with mock.patch.dict(os.environ, GH_REPO=""), mock.patch.object(mod, "run", side_effect=replies):
                    self.assertEqual(mod._repo_target(), expected)

    def test_board_only_failure(self):
        """The other account sees the board but not the repo → not used."""
        self.board()
        self.patch_state(**account_state(active_repos=("acme/app",), owner_repos=()))
        p = self.fx("sync", "5", ok=None, env={"GH_REPO": "acme/app"})
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("not visible to gh account 'active'", p.stderr)
        self.assertNotIn("fx settings set github.user", p.stderr)
        self.assertEqual(self.token_calls(), [["auth", "token", "--user", "acme", "--hostname", "github.com"]])

    def test_nobody_can_see_it(self):
        """Nobody can see the repo → today's error, unchanged."""
        self.patch_state(**account_state(owner_repos=()))
        p = self.close(ok=None)
        self.assertEqual(p.returncode, 3)
        self.assertEqual(p.stderr, "fx error: " + FAKE + " repo view --json... failed: gh: Not Found (HTTP 404)\n")
        self.assertEqual(self.token_calls(), [["auth", "token", "--user", "acme", "--hostname", "github.com"]])

    def test_no_switch_during_a_write(self):
        """A 403 on a write is reported, not retried with another account."""
        for login in ("active", "acme"):
            with self.subTest(login=login):
                self.patch_state(**account_state(active_repos=("acme/app",) if login == "active" else ()),
                                 close_fail=[5])
                p = self.close(ok=None)
                self.assertEqual(p.returncode, 3)
                self.assertIn("Forbidden (HTTP 403)", p.stderr)
                self.assertEqual(self.token_calls(), [] if login == "active" else
                                 [["auth", "token", "--user", "acme", "--hostname", "github.com"]])
                self.assertEqual([who for c, who in self.st()["call_accounts"] if "PATCH" in c], [login])
                self.assertEqual(self.st()["issues"]["5"]["state"], "OPEN")

    def test_late_board_check_does_not_switch_after_a_write(self):
        """Board fallback precedes claim and close, and feeds the same account to auto-sync."""
        self.board()
        for cmd in ("claim", "close"):
            with self.subTest(cmd=cmd):
                self.patch_state(**account_state(active_repos=("acme/app",)), items={}, lane_sets=[])
                p = self.fx(cmd, "5", env={"GH_REPO": "acme/app"})
                self.assertIn("fx settings set github.user", p.stderr)
                self.assertNotIn("board not updated", p.stdout)
                calls = self.st()["call_accounts"]
                board_checks = [login for c, login in calls if any("node(id:" in arg for arg in c)]
                self.assertEqual(board_checks, ["active", "acme"])
                writes = [(c, login) for c, login in calls if c[0] == "label" or c[:2] == ["issue", "edit"]
                          or "PATCH" in c or any("mutation" in arg for arg in c)]
                self.assertGreaterEqual(len(writes), 2)
                self.assertEqual({login for _, login in writes}, {"acme"})
                self.assertLess(calls.index(next(c for c in calls if c[1] == "acme")), calls.index(list(writes[0])))
        self.assertEqual(self.st()["issues"]["5"]["state"], "closed")

    def test_board_check_cannot_change_account_after_a_write(self):
        """A write outside auto-sync still locks the account before a later denied board check."""
        self.board()
        self.patch_state(**account_state(active_repos=("acme/app",)))
        code = ("import runpy, sys; fx = runpy.run_path(sys.argv[1]); "
                "fx['gh']('label', 'create', 'example'); "
                "fx['board_access'](fx['load_factory']('config.json')['board'])")
        p = subprocess.run([sys.executable, "-c", code, FX], cwd=self.dir, env=self.account_env(),
                           capture_output=True, text=True, timeout=15)
        self.assertIn("not visible to gh account 'active'", p.stderr)
        self.assertEqual(self.token_calls(), [])
        self.assertEqual({login for _, login in self.st()["call_accounts"]}, {"active"})

    def test_failed_board_preflight_is_reported_only_by_auto_sync(self):
        """The write proceeds with the active login and the failed board query is not repeated."""
        self.board()
        self.patch_state(**account_state(active_repos=("acme/app",), owner_boards=()))
        p = self.close()
        self.assertEqual(p.stderr, "")
        self.assertEqual(p.stdout.count("board not updated"), 1)
        self.assertIn("not visible to gh account 'active'", p.stdout)
        self.assertEqual(self.st()["issues"]["5"]["state"], "closed")
        calls = self.st()["call_accounts"]
        board_checks = [(idx, login) for idx, (c, login) in enumerate(calls)
                        if any("node(id:" in arg for arg in c)]
        self.assertEqual([login for _, login in board_checks], ["active", "acme"])
        write = next(idx for idx, (c, _) in enumerate(calls) if "PATCH" in c)
        self.assertLess(board_checks[-1][0], write)

    def test_healthy_board_access_is_moved_not_repeated(self):
        """With a healthy active account, close checks the board once before writing."""
        self.board()
        self.patch_state(**account_state(active_repos=("acme/app",), active_boards=("PVT_1",)))
        p = self.close()
        self.assertEqual(p.stderr, "")
        self.assertEqual(self.token_calls(), [])
        calls = self.st()["calls"]
        board_checks = [idx for idx, c in enumerate(calls) if any("node(id:" in arg for arg in c)]
        self.assertEqual(len(board_checks), 1, calls)
        self.assertLess(board_checks[0], next(idx for idx, c in enumerate(calls) if "PATCH" in c))

    def test_board_setup_can_use_the_requested_owner(self):
        """Board setup selects the requested owner before creating a project field."""
        data = account_state(active_repos=("acme/app",))
        data["accounts"]["board-owner"] = {"token": "fake-board-token", "repos": ["acme/app"],
                                            "boards": ["PVT_1"]}
        self.patch_state(**data)
        p = self.fx("board-setup", "--project", "3", "--owner", "board-owner", env={"GH_REPO": "acme/app"})
        self.assertIn("fx settings set github.user", p.stderr)
        self.assertEqual(self.token_calls(), [["auth", "token", "--user", "board-owner", "--hostname", "github.com"]])
        self.assertEqual([login for c, login in self.st()["call_accounts"]
                          if any("createProjectV2Field" in arg for arg in c)], ["board-owner"])
        data["accounts"]["board-owner"]["board_access"] = "read"
        data["accounts"]["acme"]["boards"] = []
        self.patch_state(**dict(data, lane_options=None, call_accounts=[]))
        p = self.fx("board-setup", "--project", "3", "--owner", "board-owner", ok=None, env={"GH_REPO": "acme/app"})
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("gh account 'board-owner' can only read the board", p.stderr)
        self.assertFalse([c for c, _ in self.st()["call_accounts"] if any("createProjectV2Field" in arg for arg in c)])

    def test_fetch_gets_token_and_keeps_git_env(self):
        """Git's credential helper receives the selected token alongside the fetch safeguards."""
        self.origin()
        self.patch_state(**account_state())
        self.prefs({"github": {"user": "acme"}})
        real_git = shlex_quote(shutil.which("git"))
        self.write("bin/git", "#!/bin/sh\n"
                   'if [ "$1" = "fetch" ]; then\n'
                   '  [ "$GH_TOKEN" = "fake-owner-token" ] && [ "$GIT_TERMINAL_PROMPT" = "0" ] || exit 97\n'
                   '  [ "$GIT_SSH_COMMAND" = "$EXPECTED_SSH" ] || exit 98\n'
                   '  touch fetch-checked\n'
                   "fi\n"
                   f'exec {real_git} "$@"\n')
        os.chmod(os.path.join(self.dir, "bin", "git"), 0o755)
        p = self.fx("settings", env={"PATH": os.path.join(self.dir, "bin") + os.pathsep + os.environ["PATH"],
                                     "GIT_SSH_COMMAND": "ssh -v", "EXPECTED_SSH": "ssh -v"})
        self.assertNotIn("could not fetch", p.stdout)
        self.assertTrue(os.path.isfile(os.path.join(self.dir, "fetch-checked")))

    def test_network_failures_do_not_switch(self):
        """A rate limit, timeout or server error does not establish missing access."""
        for status, message in ((403, "API rate limit exceeded"), (502, "Bad Gateway"), (0, "timeout")):
            with self.subTest(status=status):
                self.patch_state(**account_state(), repo_errors={"active": [status, message]},
                                 repo_view_hang=not status)
                p = self.close(ok=None, **({"FX_GH_TIMEOUT": "0.1"} if not status else {}))
                self.assertEqual(p.returncode, 3)
                self.assertIn(message if status else "timed out", p.stderr)
                self.assertEqual(self.token_calls(), [])

    def test_switch_invalidates_reads(self):
        """Cached reads made by the active account cannot survive a board access fallback."""
        self.board()
        for cache in ("0", "1"):
            with self.subTest(FX_NO_CACHE=cache):
                self.patch_state(**account_state(active_repos=("acme/app",)))
                code = ("import runpy, sys; fx = runpy.run_path(sys.argv[1]); "
                        "print(fx['gh_login']()); fx['repo'](); "
                        "fx['board_access'](fx['load_factory']('config.json')['board']); print(fx['gh_login']())")
                env = self.account_env(FX_NO_CACHE=cache)
                p = subprocess.run([sys.executable, "-c", code, FX], cwd=self.dir, env=env,
                                   capture_output=True, text=True, timeout=15)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertEqual(p.stdout.splitlines(), ["active", "acme"])

    def account_env(self, **extra):
        env = {k: v for k, v in os.environ.items()
               if k not in ("GH_TOKEN", "GITHUB_TOKEN", "FX_DELEGATED", "CLAUDE_CODE_SESSION_ID")}
        env.update(FX_GH=FAKE, FAKE_GH_STATE=self.state, FX_WRITE_DELAY="0", GH_REPO="acme/app",
                   XDG_CONFIG_HOME=os.path.join(self.dir, "xdg"), **extra)
        return env

    def test_token_stays_inside(self):
        """Picked tokens never reach the relay, and exported credentials reach it unchanged."""
        data = account_state(active_repos=("acme/app",))
        exported = "fake-exported-token"
        data["accounts"]["exported"] = {"token": exported, "repos": ["acme/app"], "boards": []}
        self.patch_state(**data, close_fail=[5], echo_token_on_close=True)
        self.prefs({"github": {"user": "acme"}})
        token = "fake-owner-token"
        self.write("brief.md", "# brief\n")
        self.write("bin/claude", "#!/bin/sh\nexit 0\n")
        os.chmod(os.path.join(self.dir, "bin", "claude"), 0o755)
        code = ("import runpy, sys; fx = runpy.run_path(sys.argv[1]); "
                "fx['repo'](); sys.exit(fx['main'](sys.argv[2:]))")
        for key in (None, "GH_TOKEN", "GITHUB_TOKEN"):
            with self.subTest(key=key):
                inherited = {key: exported} if key else {}
                failed = self.close(ok=None, **inherited)
                self.assertEqual(failed.returncode, 3)
                self.assertIn("Forbidden", failed.stderr)
                for secret in (token, exported):
                    self.assertNotIn(secret, failed.stdout + failed.stderr)
                env = self.account_env(PATH=os.path.join(self.dir, "bin") + os.pathsep + os.environ["PATH"],
                                       FX_RELAY_CMD=f"{sys.executable} {os.path.join(ROOT, 'tests', 'fake_relay.py')}",
                                       FAKE_RELAY_MODE="dead", FAKE_RELAY_PRINT_GH_ENV="1", **inherited)
                name = key or "stored"
                p = subprocess.run([sys.executable, "-c", code, FX, "run", name, "--via", "claude",
                                    "--brief", "brief.md", "--cd", "."], cwd=self.dir, env=env,
                                   capture_output=True, text=True, timeout=15)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                for secret in (token, exported):
                    self.assertNotIn(secret, p.stdout + p.stderr)
                log = os.path.join(self.dir, ".factory", "runs", name, "relay.log")
                end = time.monotonic() + 5
                while os.stat(log).st_size == 0 and time.monotonic() < end:
                    time.sleep(0.05)
                with open(log) as f:
                    self.assertEqual(json.loads(f.readline()), {
                        k: hashlib.sha256(v.encode()).hexdigest() for k, v in inherited.items()})
        for root, _, files in os.walk(os.path.join(self.dir, ".factory")):
            for name in files:
                with open(os.path.join(root, name), "rb") as f:
                    content = f.read()
                for secret in (token, exported):
                    self.assertNotIn(secret.encode(), content, name)


class SuggestTest(FxBase):
    """Suggestions from repo workflows and markdown layout, plus the draft-setting warning."""
    git = SidecarSourceTest.git
    origin = SidecarSourceTest.origin
    module = SettingsTest.module

    def wf(self, name, body):
        self.write(f".github/workflows/{name}", body)

    def test_suggest_names_protection_that_blocks_land(self):
        """Settings suggestions name a default-branch rule that makes fx land refuse."""
        self.patch_state(rule=SetupProtectionTest.TEAM)
        p = self.fx("settings", "suggest", env={"GH_REPO": "acme/app"})
        self.assertIn("fx land", p.stdout)
        self.assertIn("required deployments", p.stdout)

    def test_suggest_names_the_account(self):
        """The active account can't see the repo or board, another can → suggests github.user."""
        for repo_works in (False, True):
            with self.subTest(repo_works=repo_works):
                if repo_works:
                    self.patch_state(accounts=None)
                    self.board()
                self.patch_state(**account_state(active_repos=("acme/app",) if repo_works else ()))
                p = self.fx("settings", "suggest", env={"GH_REPO": "acme/app"})
                self.assertRegex(p.stdout, r"(?m)^- github\.user: .*acme")

    def test_suggest_reports_bad_board_setting(self):
        """A bad board section is a file-specific settings error."""
        for board, problem in ((True, "must be an object"), ({"owner": "acme"}, "project_id")):
            with self.subTest(board=board):
                self.write(".factory/config.json", json.dumps({"board": board}))
                p = self.fx("settings", "suggest", ok=None, env={"GH_REPO": "acme/app"})
                self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                self.assertEqual(len(p.stderr.splitlines()), 1, p.stderr)
                self.assertIn(".factory/config.json", p.stderr)
                self.assertIn(problem, p.stderr)

    def test_suggest_does_not_need_board_owner_to_try_repo_owner(self):
        """A missing or unusable board owner still permits the repo owner to prove access to both."""
        for owner in ({}, *({"owner": value} for value in BOARD_OWNERS_WITHOUT_LOGIN)):
            with self.subTest(owner=owner):
                board = dict(number=3, project_id="PVT_1", **owner)
                self.write(".factory/config.json", json.dumps({"board": board}))
                self.patch_state(**account_state(active_repos=("acme/app",)))
                p = self.fx("settings", "suggest", env={"GH_REPO": "acme/app"})
                self.assertRegex(p.stdout, r"(?m)^- github\.user: .*acme")
                auth = [c for c in self.st()["calls"] if c[:2] == ["auth", "token"]]
                self.assertEqual(auth, [["auth", "token", "--user", "acme", "--hostname", "github.com"]])

    def fx_in(self, cwd, *args, ok=True, env=None):
        base = {k: v for k, v in os.environ.items()
                if k not in ("GH_TOKEN", "GITHUB_TOKEN", "FX_DELEGATED", "CLAUDE_CODE_SESSION_ID")}
        base.update(XDG_CONFIG_HOME=os.path.join(self.dir, "xdg"), FX_GH=FAKE, FAKE_GH_STATE=self.state,
                    FX_WRITE_DELAY="0", FX_CLOSE_WAIT="0")
        base.update(env or {})
        p = subprocess.run([sys.executable, FX, *args], cwd=cwd, capture_output=True, text=True, env=base)
        if ok is True:
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p

    def test_workflow_facts(self):
        """`on: pull_request`, `on: [push, pull_request]`, the mapping form, `types: [...]` and the dash list,
        quoted `"on":`, comments containing `ready_for_review` (not counted), `pull_request_target`, an anchor
        (`sure` false)."""
        wf_facts = self.module().workflow_facts
        cases = [
            ("scalar pr", "name: CI\non: pull_request\njobs:\n  t:\n    runs-on: ubuntu-latest\n",
             {"name": "CI", "pull_request": True, "draft_guard": False, "draft_unclear": False,
              "ready": False, "push_all": False, "sure": True}),
            ("inline list", "on: [push, pull_request]\n",
             {"name": "", "pull_request": True, "draft_guard": False, "draft_unclear": False,
              "ready": False, "push_all": True, "sure": True}),
            ("mapping with types list",
             "name: 'Build'\non:\n  push:\n    branches: [main]\n  pull_request:\n"
             "    types: [opened, synchronize, reopened, ready_for_review]\n"
             "jobs:\n  t:\n    if: github.event.pull_request.draft == false\n",
             {"name": "Build", "pull_request": True, "draft_guard": True, "draft_unclear": False,
              "ready": True, "push_all": False, "sure": True}),
            ("dash list types",
             "on:\n  pull_request:\n    types:\n      - opened\n      - synchronize\n      - ready_for_review\n",
             {"name": "", "pull_request": True, "draft_guard": False, "draft_unclear": False,
              "ready": True, "push_all": False, "sure": True}),
            ("quoted on",
             '"on":\n  pull_request:\n    branches: [main]\n',
             {"name": "", "pull_request": True, "draft_guard": False, "draft_unclear": False,
              "ready": False, "push_all": False, "sure": True}),
            ("comment with ready_for_review and draft guard",
             "on:\n  pull_request:\n    # ready_for_review\n    types: [opened, synchronize] # ready_for_review\n"
             "jobs:\n  t:\n    # if: !github.event.pull_request.draft\n"
             "    if: always() # github.event.pull_request.draft == false\n"
             "    steps:\n      - run: echo '!github.event.pull_request.draft'\n",
             {"name": "", "pull_request": True, "draft_guard": False, "draft_unclear": False,
              "ready": False, "push_all": False, "sure": True}),
            ("pull_request_target",
             "on: pull_request_target\njobs:\n  t:\n    steps:\n      - if: '!github.event.pull_request.draft'\n",
             {"name": "", "pull_request": True, "draft_guard": True, "draft_unclear": False,
              "ready": False, "push_all": False, "sure": True}),
            ("anchor in on",
             "on: &triggers\n  pull_request:\n",
             {"name": "", "pull_request": False, "draft_guard": False, "draft_unclear": False,
              "ready": False, "push_all": False, "sure": False}),
            ("alias in on",
             "x-ref: &b\n  - main\non:\n  push:\n    branches: *b\n",
             {"name": "", "pull_request": False, "draft_guard": False, "draft_unclear": False,
              "ready": False, "push_all": False, "sure": False}),
            ("schedule cron stars are fine",
             "name: Nightly\non:\n  schedule:\n    - cron: '0 0 * * *'\n  workflow_dispatch:\n",
             {"name": "Nightly", "pull_request": False, "draft_guard": False, "draft_unclear": False,
              "ready": False, "push_all": False, "sure": True}),
            ("zero-indent dash list and sibling if after run block",
             "on:\n- pull_request\njobs:\n  t:\n    steps:\n      - run: |\n          echo hi\n"
             "        if: ${{ !(github.event.pull_request.draft) }}\n",
             {"name": "", "pull_request": True, "draft_guard": True, "draft_unclear": False,
              "ready": False, "push_all": False, "sure": True}),
            ("plain if continued on next line",
             "on: pull_request\njobs:\n  t:\n    if: github.event_name == 'push' ||\n"
             "      github.event.pull_request.draft == false\n    runs-on: ubuntu-latest\n",
             {"name": "", "pull_request": True, "draft_guard": True, "draft_unclear": False,
              "ready": False, "push_all": False, "sure": True}),
            ("negated conjunction draft guard",
             "on: pull_request\njobs:\n  t:\n"
             "    if: ${{ !(github.event_name == 'pull_request' && github.event.pull_request.draft) }}\n",
             {"name": "", "pull_request": True, "draft_guard": True, "draft_unclear": False,
              "ready": False, "push_all": False, "sure": True}),
            ("multiline negated conjunction draft guard",
             "on: pull_request\njobs:\n  t:\n"
             "    if: >-\n      !(github.event_name == 'pull_request' &&\n"
             "        github.event.pull_request.draft)\n",
             {"name": "", "pull_request": True, "draft_guard": True, "draft_unclear": False,
              "ready": False, "push_all": False, "sure": True}),
            ("unknown draft condition sets draft_unclear",
             "on: pull_request\njobs:\n  t:\n"
             "    if: contains(toJSON(github.event.pull_request.draft), 'false')\n",
             {"name": "", "pull_request": True, "draft_guard": False, "draft_unclear": True,
              "ready": False, "push_all": False, "sure": True}),
            ("double negation is draft-only, not a guard",
             "on: pull_request\njobs:\n  t:\n"
             "    if: ${{ !(github.event.pull_request.draft == false) }}\n",
             {"name": "", "pull_request": True, "draft_guard": False, "draft_unclear": False, "draft_only": True,
              "ready": False, "push_all": False, "sure": True}),
            ("draft-only condition is clear, and not a guard",
             "on: pull_request\njobs:\n  t:\n"
             "    if: github.event.pull_request.draft == true\n",
             {"name": "", "pull_request": True, "draft_guard": False, "draft_unclear": False, "draft_only": True,
              "ready": False, "push_all": False, "sure": True}),
            ("a draft-only job beside one that runs on drafts too",
             "on: pull_request\njobs:\n  t:\n    if: github.event.pull_request.draft\n  u:\n    runs-on: x\n",
             {"name": "", "pull_request": True, "draft_guard": False, "draft_unclear": True,
              "ready": False, "push_all": False, "sure": True}),
            ("a draft-only step can tell the other jobs to skip",
             "on: pull_request\njobs:\n  t:\n    steps:\n      - run: echo skip=1 >> $GITHUB_OUTPUT\n"
             "        if: github.event.pull_request.draft == true\n",
             {"name": "", "pull_request": True, "draft_guard": False, "draft_unclear": True,
              "ready": False, "push_all": False, "sure": True}),
            ("a guard beside a draft-only job is still a guard",
             "on: pull_request\njobs:\n  t:\n    if: github.event.pull_request.draft\n"
             "  u:\n    if: '!github.event.pull_request.draft'\n",
             {"name": "", "pull_request": True, "draft_guard": True, "draft_unclear": False,
              "ready": False, "push_all": False, "sure": True}),
            ("a condition that is true for every PR",
             "on: pull_request\njobs:\n  t:\n"
             "    if: github.event.pull_request.draft == true || github.event.pull_request.draft == false\n",
             {"name": "", "pull_request": True, "draft_guard": False, "draft_unclear": True,
              "ready": False, "push_all": False, "sure": True}),
            ("only `if` of a job or a step is a condition",
             "on:\n  pull_request:\nenv:\n  if: github.event.pull_request.draft == false\njobs:\n  t:\n"
             "    env:\n      if: github.event.pull_request.draft == false\n    steps:\n    - uses: a/b@v1\n"
             "      with:\n        if: github.event.pull_request.draft == false\n    outputs:\n"
             "      if: contains(github.event.pull_request.draft, 'x')\n",
             {"name": "", "pull_request": True, "draft_guard": False, "draft_unclear": False,
              "ready": False, "push_all": False, "sure": True}),
            ("a step of a list at its key's own indent",
             "on: pull_request\njobs:\n  t:\n    steps:\n    - uses: a/b@v1\n      with:\n        x: y\n"
             "    - run: make\n      if: github.event.pull_request.draft == false\n",
             {"name": "", "pull_request": True, "draft_guard": True, "draft_unclear": False,
              "ready": False, "push_all": False, "sure": True}),
            ("types that no new commit starts",
             "on:\n  pull_request:\n    types: [closed]\n  pull_request_target:\n    types: [labeled]\n",
             {"name": "", "pull_request": False, "draft_guard": False, "draft_unclear": False,
              "ready": False, "push_all": False, "sure": True}),
            ("closed beside opened", "on:\n  pull_request:\n    types: [opened, closed]\n",
             {"name": "", "pull_request": True, "draft_guard": False, "draft_unclear": False,
              "ready": False, "push_all": False, "sure": True}),
            ("a branch filter that lets every branch in", "on:\n  push:\n    branches: ['**']\n",
             {"name": "", "pull_request": False, "draft_guard": False, "draft_unclear": False,
              "ready": False, "push_all": True, "sure": True}),
            ("every branch but some", "on:\n  push:\n    branches: ['**', '!wave/**']\n",
             {"name": "", "pull_request": False, "draft_guard": False, "draft_unclear": False,
              "ready": False, "push_all": False, "sure": True}),
        ]
        for label, text, want in cases:
            with self.subTest(label):
                self.assertEqual(wf_facts(text), {"draft_only": False, **want})

    def test_draft_guard_without_ready(self):
        """guard `github.event.pull_request.draft != true`, `== false` and `!github.event.pull_request.draft` →
        suggests `types: [opened, synchronize, reopened, ready_for_review]`."""
        guards = [
            "github.event.pull_request.draft != true",
            "github.event.pull_request.draft == false",
            "'!github.event.pull_request.draft'",
            "${{ !github.event.pull_request.draft }}",
        ]
        for expr in guards:
            with self.subTest(expr=expr):
                self.wf("ci.yml", f"on: pull_request\njobs:\n  test:\n    if: {expr}\n    runs-on: ubuntu-latest\n")
                out = self.fx("settings", "suggest").stdout
                lines = out.strip().splitlines()
                self.assertEqual(len(lines), 1, out)
                self.assertTrue(lines[0].startswith("- .github/workflows/ci.yml: "), lines[0])
                self.assertIn("types: [opened, synchronize, reopened, ready_for_review]", lines[0])
                self.assertIn(" — ", lines[0])

    def test_no_draft_guard(self):
        """runs on `pull_request` with no draft condition → suggests adding one (and `ready_for_review` when
        missing); unclear draft condition and unreadable `on:` say could not read."""
        self.wf("ci.yml", "on: pull_request\njobs:\n  test:\n    # if: !github.event.pull_request.draft\n"
                          "    runs-on: ubuntu-latest\n")
        self.wf("ready.yml", "on:\n  pull_request:\n    types: [opened, synchronize, reopened, ready_for_review]\n"
                             "jobs:\n  test:\n    runs-on: ubuntu-latest\n")
        self.wf("unclear.yml", "on: pull_request\njobs:\n  test:\n"
                               "    if: contains(toJSON(github.event.pull_request.draft), 'false')\n")
        self.wf("weird.yml", "on: &shared\n  pull_request:\n")
        out = self.fx("settings", "suggest").stdout
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 4, out)
        # ci.yml: ready is false → must also name types: [opened, synchronize, reopened, ready_for_review]
        self.assertTrue(lines[0].startswith("- .github/workflows/ci.yml: "), lines[0])
        self.assertIn("draft", lines[0].lower())
        self.assertIn("types: [opened, synchronize, reopened, ready_for_review]", lines[0])
        self.assertIn(" — ", lines[0])
        # ready.yml: ready is already true → keep the draft-guard line without ready_for_review
        self.assertTrue(lines[1].startswith("- .github/workflows/ready.yml: "), lines[1])
        self.assertIn("draft", lines[1].lower())
        self.assertNotIn("ready_for_review", lines[1])
        self.assertIn(" — ", lines[1])
        # unclear.yml: unfamiliar draft condition → never guess "add a draft guard"
        self.assertTrue(lines[2].startswith("- .github/workflows/unclear.yml: "), lines[2])
        self.assertIn("could not read the draft condition — check it by hand", lines[2])
        self.assertNotIn("add a draft guard", lines[2])
        # weird.yml: unreadable on:
        self.assertTrue(lines[3].startswith("- .github/workflows/weird.yml: "), lines[3])
        self.assertIn("could not read", lines[3])
        self.assertIn(" — ", lines[3])

    def test_workflows_with_nothing_to_suggest(self):
        self.wf("closed.yml", "on:\n  pull_request:\n    types: [closed]\njobs:\n  t:\n    runs-on: x\n")
        self.wf("drafts.yml", "on: pull_request\njobs:\n  t:\n    if: github.event.pull_request.draft\n")
        self.assertEqual(self.fx("settings", "suggest").stdout.strip(), "suggest: nothing")
        self.wf("all.yml", "on:\n  push:\n    branches: ['**']\n")
        self.assertIn("all.yml: add a branches filter to push", self.fx("settings", "suggest").stdout)

    def test_push_without_branches(self):
        """runs on every `push` with no branch filter → suggests adding one; workflows are read from `origin/<default>`
        when a remote exists; `tags-ignore` counts as a filter."""
        self.wf("release-ignore.yml", "on:\n  push:\n    tags-ignore: ['v*-beta']\n")
        self.assertEqual(self.fx("settings", "suggest").stdout.strip(), "suggest: nothing")

        self.wf("ci.yml", "on:\n  push:\njobs:\n  test:\n    runs-on: ubuntu-latest\n")
        self.wf("release.yml", "on:\n  push:\n    tags: ['v*']\n")
        self.wf("main.yml", "on:\n  push:\n    branches: [main]\n")
        out = self.fx("settings", "suggest").stdout
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 1, out)
        self.assertTrue(lines[0].startswith("- .github/workflows/ci.yml: "), lines[0])
        self.assertIn("push", lines[0].lower())
        self.assertIn(" — ", lines[0])

        # With a remote, origin/main wins over an unmerged working-tree edit
        self.origin()
        self.wf("ci.yml", "on:\n  push:\n    branches: [main]\n")
        out = self.fx("settings", "suggest").stdout
        self.assertIn(".github/workflows/ci.yml", out)

    def test_subfolder_with_origin(self):
        """from a subfolder in a repo with an origin remote, `settings suggest` and the enable-drafts warning
        still see `.github/workflows/`."""
        self.wf("ci.yml", "on: pull_request\njobs:\n  test:\n    if: github.event.pull_request.draft == false\n"
                          "    runs-on: ubuntu-latest\n")
        self.write("sub/file.txt", "hi\n")
        self.origin()
        sub = os.path.join(self.dir, "sub")
        out = self.fx_in(sub, "settings", "suggest").stdout
        self.assertIn(".github/workflows/ci.yml", out)
        self.assertIn("types: [opened, synchronize, reopened, ready_for_review]", out)
        p = self.fx_in(sub, "settings", "set", "ci.draft_until_qa_pass", "true")
        self.assertIn(".github/workflows/ci.yml", p.stderr)
        self.assertIn("ready_for_review", p.stderr)

    def test_listing_errors_fail_closed(self):
        """failed `git ls-tree` or `git ls-files` raises FxError (exit 3) instead of `suggest: nothing`."""
        mod = self.module()
        fail = subprocess.CompletedProcess([], 128, "", "fatal: bad tree")
        with mock.patch.object(mod, "default_ref", return_value="origin/main"), \
                mock.patch.object(mod, "run", return_value=fail):
            with self.assertRaises(mod.FxError):
                mod.repo_workflows()
        with mock.patch.object(mod, "repo_top", return_value=self.dir), \
                mock.patch.object(mod, "run", return_value=fail):
            with self.assertRaises(mod.FxError):
                mod.markdown_outside_docs()

        outside = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, outside)
        p = self.fx_in(outside, "settings", "suggest", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertNotIn("suggest: nothing", p.stdout)

    def test_markdown_outside_docs(self):
        """tracked `.md` files outside `docs/`, grouped by top folder with count; leaves out built-in never list
        and repo-root files."""
        files = [
            "README.md",
            "docs/guide.md",
            "guides/intro.md",
            "guides/nested/setup.md",
            "handbook/values.md",
            "skills/setup/SKILL.md",
            "pkg/CLAUDE.md",
            "pkg/AGENTS.md",
            "pkg/GEMINI.md",
            "use-cases/UC-001.md",
            "qa/test-cases/TC-01.md",
            ".github/PULL_REQUEST_TEMPLATE.md",
            ".claude/notes.md",
            ".factory/notes.md",
            "prompts/system.md",
            "agents/qa.md",
            "commands/deploy.md",
            "guides/code.py",
        ]
        for f in files:
            self.write(f, "# x\n")
        self.git("add", *files)
        # Untracked markdown outside docs/ must not be counted
        self.write("untracked/draft.md", "# x\n")
        out = self.fx("settings", "suggest").stdout
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 1, out)
        self.assertTrue(lines[0].startswith("- docs.paths: "), lines[0])
        self.assertIn("guides/ (2)", lines[0])
        self.assertIn("handbook/ (1)", lines[0])
        for excluded in ("README", "skills", "pkg", "use-cases", "qa", ".github", ".claude", ".factory",
                         "prompts", "agents", "commands", "untracked"):
            self.assertNotIn(excluded, lines[0])

    def test_nothing_to_suggest(self):
        """prints `suggest: nothing`; no write reaches the fake."""
        self.wf("ci.yml", "name: CI\non:\n  push:\n    branches: [main]\n  pull_request:\n"
                          "    types: [opened, synchronize, reopened, ready_for_review]\n"
                          "jobs:\n  test:\n    if: github.event.pull_request.draft == false\n"
                          "    runs-on: ubuntu-latest\n")
        out = self.fx("settings", "suggest").stdout
        self.assertEqual(out.strip(), "suggest: nothing")
        self.assertFalse(os.path.exists(self.state))

        self.origin()
        out = self.fx("settings", "suggest").stdout
        self.assertEqual(out.strip(), "suggest: nothing")
        calls = self.st()["calls"] if os.path.exists(self.state) else []
        writes = [c for c in calls if any(w in c for w in ("POST", "PUT", "PATCH", "DELETE", "create", "edit", "close", "merge"))]
        self.assertEqual(writes, [], calls)

    def test_enable_drafts_warns(self):
        """`settings set ci.draft_until_qa_pass true` with a guard and no `ready_for_review` → the warning names the
        workflow; also warns for unreadable workflows, unclear draft conditions, and when workflows can't be listed."""
        self.wf("ci.yml", "on: pull_request\njobs:\n  test:\n    if: github.event.pull_request.draft == false\n"
                          "    runs-on: ubuntu-latest\n")
        p = self.fx("settings", "set", "ci.draft_until_qa_pass", "true")
        self.assertIn("takes effect once merged", p.stdout)
        self.assertIn(".github/workflows/ci.yml", p.stderr)
        self.assertIn("ready_for_review", p.stderr)

        # No warning when turning it off or when ready_for_review is present
        p_off = self.fx("settings", "set", "ci.draft_until_qa_pass", "false")
        self.assertEqual(p_off.stderr, "")
        self.wf("ci.yml", "on:\n  pull_request:\n    types: [opened, synchronize, reopened, ready_for_review]\n"
                          "jobs:\n  test:\n    if: github.event.pull_request.draft == false\n")
        p_ok = self.fx("settings", "set", "ci.draft_until_qa_pass", "true")
        self.assertEqual(p_ok.stderr, "")

        # Unreadable file, unreadable on:, and unclear draft condition each warn naming the workflow
        self.wf("weird.yml", "on: &shared\n  pull_request:\n")
        self.wf("unclear.yml", "on: pull_request\njobs:\n  test:\n"
                               "    if: contains(toJSON(github.event.pull_request.draft), 'false')\n")
        with open(os.path.join(self.dir, ".github/workflows/bad.yml"), "wb") as f:
            f.write(b"\xff\xfe")
        p_bad = self.fx("settings", "set", "ci.draft_until_qa_pass", "true")
        self.assertIn("could not read .github/workflows/weird.yml, check it by hand", p_bad.stderr)
        self.assertIn("could not read .github/workflows/bad.yml, check it by hand", p_bad.stderr)
        self.assertIn(".github/workflows/unclear.yml", p_bad.stderr)
        self.assertIn("could not read the draft condition", p_bad.stderr)

        # When workflows can't be listed at all (e.g. gh signed out), setting is written, warn and exit 0
        self.origin()
        bad_gh = os.path.join(self.dir, "signed_out_gh")
        with open(bad_gh, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\necho 'not logged into any GitHub hosts' >&2\nexit 1\n")
        os.chmod(bad_gh, 0o755)
        p_out = self.fx_in(self.dir, "settings", "set", "ci.draft_until_qa_pass", "true", env={"FX_GH": bad_gh})
        self.assertIn("takes effect once merged", p_out.stdout)
        self.assertIn("could not check the workflows", p_out.stderr)
        self.assertIn("not logged into", p_out.stderr)


class WaveTest(FxBase):
    git = SidecarSourceTest.git
    branch = "wave/invoices-w1"

    @classmethod
    def setUpClass(cls):
        cls.mod = _load_fx_module("fx_wave_test_mod")

    def setUp(self):
        super().setUp()
        self.invoice_tasks = {
            "T1": self.task(2, "P0", files=["work.py"]),
            "T2": self.task(3, "P1", wave=2, depends_on=["T1"], files=["work.py"]),
            "T3": self.task(4, "P2"),
        }
        self.write_side(self.plan, self.invoice_tasks)
        self.git("add", "docs", "spec.md")
        self.git("commit", "-qm", "base")
        self.base = self.head()
        self.git("update-ref", "refs/remotes/origin/main", self.base)

    def task(self, n, priority, wave=1, **fields):
        self._plain(n, labels=["task", "factory"])
        return dict(number=n, priority=priority, wave=wave, **fields)

    def write_side(self, plan, tasks):
        self.write(plan.replace(".md", ".fx.json"), json.dumps({"tasks": tasks}))

    def head(self):
        return self.git("rev-parse", "HEAD").stdout.strip()

    def advance(self):
        self.git("commit", "--allow-empty", "-qm", "task changes")
        return self.head()

    def mark(self, n, sha, carried=()):
        self.write(f".factory/runs/local/{n}.json", json.dumps(
            dict(issue=n, sha=sha, rounds={"review": 9, "qa": 9}, carried=list(carried), **{"pass": True})))

    def ready(self, *args, **kw):
        return self.fx("ready", *args, **kw)

    def pr_setup(self, branch=None):
        branch = branch or self.branch
        self.git("branch", "main", self.base)
        bare = os.path.join(self.dir, "remote.git")
        self.git("init", "--bare", "-q", bare)
        self.git("remote", "add", "origin", bare)
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-qc", branch)
        head = self.advance()
        self.git("push", "-q", "origin", branch)
        self.patch_state(head=head, closing=[2, 4], files=[{
            "filename": "work.py", "patch": "@@ -0,0 +1,2 @@\n+a\n+b"}])
        return head

    def test_integration_branch_names(self):
        """Dated plan names have stable wave and plan branches, with new names after same-repo closed PRs."""
        extra = "docs/superpowers/plans/2026-10-26-weekly report~.md"
        self.write_side(extra, {"T1": self.task(5, "P1")})
        self.assertIn(self.branch, self.ready("--mode", "wave").stdout)
        self.assertIn("plan/invoices", self.ready("--mode", "plan").stdout)
        self.assertIn("wave/weekly-report--w1", self.ready("--mode", "wave").stdout)
        def row(state, cross=False, branch=self.branch):
            return dict(headRefName=branch, state=state, isCrossRepository=cross)
        self.patch_state(pr_history=[row("MERGED", True), row("OPEN")])
        self.assertIn(f"[{self.branch}]", self.ready("--mode", "wave").stdout)
        self.patch_state(pr_history=[row("MERGED"), row("OPEN", branch=self.branch + "-2")])
        self.assertIn(f"[{self.branch}-2]", self.ready("--mode", "wave").stdout)
        self.patch_state(pr_history=[row("MERGED"), row("CLOSED", branch=self.branch + "-2")])
        self.assertIn(f"[{self.branch}-3]", self.ready("--mode", "wave").stdout)
        self.patch_state(pr_list_fail=True)
        p = self.ready("--mode", "wave", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)

    def test_ready_groups_and_default_output(self):
        """Wave batches keep plans and waves separate, while default output stays byte for byte."""
        self.write_side("docs/superpowers/plans/renewals.md", {"T1": self.task(5, "P1")})
        self.invoice_tasks["T4"] = self.task(6, "P0", wave=2)
        self.write_side(self.plan, self.invoice_tasks)
        legacy = "batch 1 (parallel): #2 T1 P0 [M]   #6 T4 P0 [M]   #5 T1 P1 [M] \n"
        legacy += "batch 2 (single): #4 T3 P2 [M] \nblocked: #3 T2 ← #2\n"
        implicit = self.ready()
        self.assertEqual((implicit.stdout, implicit.stderr), (legacy, ""))
        calls = self.st()["calls"]
        self.assertFalse(any(c[:2] == ["pr", "list"] for c in calls))
        self.patch_state(calls=[])
        explicit = self.ready("--mode", "per_task")
        self.assertEqual((explicit.stdout, explicit.stderr), (implicit.stdout, implicit.stderr))
        self.assertEqual(self.st()["calls"], calls)
        output = self.ready("--mode", "wave").stdout
        batches = [line for line in output.splitlines() if line.startswith("batch")]
        self.assertEqual(len(batches), 3, output)
        for line, branch, issues in zip(batches, (self.branch, "wave/invoices-w2", "wave/renewals-w1"),
                                       ([2, 4], [6], [5])):
            self.assertIn(f"[{branch}]", line)
            self.assertEqual([int(n) for n in re.findall(r"#(\d+)", line)], issues)
        self.write(".factory/config.json", '{"delivery":{"mode":"plan"}}')
        self.assertIn("[plan/invoices]", self.ready().stdout)
        self.assertEqual(self.ready("--mode", "per_task").stdout, legacy)
        ns = argparse.Namespace(plan=None, max=3)
        with mock.patch.object(self.mod, "setting", return_value="plan"), \
                mock.patch.object(self.mod, "default_ref", return_value=None), \
                mock.patch.object(self.mod, "integration_default", return_value=None), \
                mock.patch.object(self.mod, "all_sidecars", return_value=[]), \
                mock.patch.object(self.mod, "issue_facts", return_value={}), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.mod.cmd_ready(ns), 0)

    def test_ready_skips_closed_group_and_stops_on_failed_history(self):
        """Only open groups read PR history, and a failed read produces an error before any batch."""
        self.write_side("docs/superpowers/plans/closed.md", {"T1": self.task(5, "P1")})
        self._plain(5, state="CLOSED")
        for mode, heads in (("wave", [self.branch, "wave/invoices-w2"]), ("plan", ["plan/invoices"])):
            with self.subTest(mode=mode):
                self.patch_state(calls=[])
                self.ready("--mode", mode)
                calls = [c for c in self.st()["calls"] if c[:2] == ["pr", "list"]]
                self.assertEqual([c[c.index("--head") + 1] for c in calls], heads)
        self.patch_state(calls=[], pr_list_fail=True)
        p = self.ready("--mode", "wave", ok=None)
        self.assertEqual((p.returncode, p.stdout), (3, ""))
        self.assertIn("pr list", p.stderr)
        self.assertIn("Bad Gateway", p.stderr)
        for n in (2, 3, 4):
            self._plain(n, state="CLOSED")
        self.patch_state(calls=[])
        self.assertEqual(self.ready("--mode", "wave").stdout, "ready: none\n")
        self.assertFalse(any(c[:2] == ["pr", "list"] for c in self.st()["calls"]))

    def test_pr_reads_reftable_branch_and_detached_head(self):
        """An integration branch is checked with reftable, while detached HEAD uses the ordinary PR path."""
        self.git("switch", "-qc", self.branch)
        p = subprocess.run(["git", "refs", "migrate", "--ref-format=reftable"], cwd=self.dir,
                           capture_output=True, text=True)
        if "not a git command" in p.stderr or "unknown option" in p.stderr:
            self.skipTest("Git cannot migrate refs to reftable")
        self.assertEqual(p.returncode, 0, p.stderr)
        for tag in (False, True):
            with self.subTest(tag=tag):
                if tag:
                    self.git("tag", self.branch)
                p = self.fx("pr", "2", ok=None)
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertIn("not integrated: #2", p.stdout)
        self.git("switch", "--detach")
        self.patch_state(calls=[])
        p = self.fx("pr", "2")
        self.assertEqual((p.stdout, p.stderr), ("https://github.com/acme/app/pull/77\n", ""))
        self.assertFalse(any(c[:2] == ["pr", "list"] for c in self.st()["calls"]))

    def test_missing_commits_in_a_non_english_locale(self):
        """A missing task commit is absent, while a missing origin tip can be fetched."""
        sha = "0" * 40
        ref = f"refs/heads/{self.branch}"

        def localized_git(cmd, **kwargs):
            english = kwargs.get("env", {}).get("LC_ALL") == "C"
            if cmd[1:3] == ["merge-base", "--is-ancestor"]:
                message = "Not a valid commit name" if english else "Nom de commit non valide"
                return subprocess.CompletedProcess(cmd, 128, "", f"fatal: {message} {sha}\n")
            if cmd[1:3] == ["cat-file", "-t"] and cmd[-1] == sha:
                message = ("git cat-file: could not get object info" if english else
                           "git cat-file : impossible de lire les informations de l'objet")
                return subprocess.CompletedProcess(cmd, 128, "", f"fatal: {message}\n")
            return subprocess.CompletedProcess(cmd, 0, "commit\n" if cmd[-1] == ref else "", "")

        with mock.patch.object(self.mod, "run", side_effect=localized_git) as run, \
                mock.patch.object(self.mod, "origin_branch_head", return_value=sha):
            self.assertFalse(self.mod.commit_ancestor(sha, ref))
            self.assertEqual(self.mod.origin_integration_ref(self.branch, None),
                             f"refs/remotes/origin/{self.branch}")
            self.assertTrue(any(call.args[0][1] == "fetch" for call in run.call_args_list))

    def test_integrated_tasks_and_dependencies(self):
        """Integrated tasks free files and unblock plan dependencies, while wave waits for closure."""
        self._plain(2, labels=["in-progress"])
        self._plain(4, labels=["in-progress"])
        head = self.advance()
        unrelated = self.advance()
        self.git("branch", "plan/invoices", head)
        self.git("update-ref", f"refs/remotes/origin/{self.branch}", head)
        self.mark(2, self.base)
        self.mark(4, unrelated)
        for mode in ("plan", "wave"):
            self.assertNotIn("integrated:", self.ready("--mode", mode).stdout)
        self.mark(2, "0" * 40)
        self.assertNotIn("integrated:", self.ready("--mode", "plan").stdout)
        self.mark(2, head)
        plan = self.ready("--mode", "plan").stdout
        self.assertIn("integrated: #2 T1", plan)
        self.assertIn("batch 1 (single) [plan/invoices]: #3", plan)
        self.assertIn("in progress: #4 T3", plan)
        wave = self.ready("--mode", "wave").stdout
        self.assertIn("integrated: #2 T1", wave)
        self.assertIn("blocked: #3 T2 ← #2", wave)
        bare = os.path.join(self.dir, "remote.git")
        self.git("init", "--bare", "-q", bare)
        self.git("remote", "add", "origin", bare)
        self.git("push", "-q", "origin", f"{self.base}:refs/heads/main", f"{head}:refs/heads/{self.branch}")
        self.git("update-ref", "-d", f"refs/remotes/origin/{self.branch}")
        self.assertIn("integrated: #2 T1", self.ready("--mode", "wave").stdout)
        self._plain(2, state="CLOSED", labels=["in-progress"])
        self.assertIn("batch 1 (single) [wave/invoices-w2]: #3", self.ready("--mode", "wave").stdout)
        self._plain(2, labels=["in-progress"])
        self.write(".factory/runs/local/2.json", "{")
        p = self.ready("--mode", "plan", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("cannot read local marker", p.stderr)

    def test_pr_checks_complete_pushed_wave(self):
        """A mismatched issue set or unpushed head refuses before writes; a complete wave opens one PR."""
        head = self.pr_setup()
        self.mark(2, head)
        self.mark(4, head)
        p = self.fx("pr", "2", "3", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("not integrated: #3", p.stdout)
        self.assertIn("integrated but missing: #4", p.stdout)
        self.advance()
        p = self.fx("pr", "2", "4", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("origin/" + self.branch, p.stdout)
        self.assertFalse(any(c[:2] in (["pr", "create"], ["pr", "edit"], ["label", "create"])
                             for c in self.st()["calls"]))
        self.git("push", "-q", "origin", self.branch)
        self.fx("pr", "2", "4", "--base", "elsewhere")
        s = self.st()
        self.assertIn("Closes #2", s["pr_body"])
        self.assertIn("Closes #4", s["pr_body"])
        calls = [c for c in s["calls"] if c[:2] == ["pr", "create"]]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][calls[0].index("--base") + 1], "main")

    def test_pr_posts_carried_findings_and_retries(self):
        """Carried inline and file findings block as threads, and a failed post retries only what is missing."""
        head = self.pr_setup("plan/invoices")
        self.mark(2, head, [
            {"path": "work.py", "line": 1, "severity": "major", "title": "Inline issue"},
            {"path": "outside.py", "line": 40, "severity": "minor", "title": "Outside the diff"},
        ])
        self.mark(4, head)
        self.patch_state(thread_post_fail=422)
        p = self.fx("pr", "2", "4", ok=None)
        self.assertEqual((p.returncode, self.st()["threads"]), (3, []), p.stdout + p.stderr)
        self.patch_state(thread_post_fail=False, file_post_fail=422, pr_create_exists=True,
                         pr_heads={"77": "plan/invoices"})
        p = self.fx("pr", "2", "4", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("Outside the diff", p.stderr)
        self.assertIn("fx pr", p.stderr)
        self.assertEqual(len(self.st()["threads"]), 1)
        self.patch_state(file_post_fail=False)
        self.fx("pr", "2", "4")
        self.fx("pr", "2", "4")
        s = self.st()
        self.assertEqual([(t["path"], t["line"]) for t in s["threads"]], [("work.py", 1), ("work.py", None)])
        self.assertNotIn("<!-- fx-review", "".join(r["body"] for r in s["reviews"]))
        p = self.fx("gate", "77", "--no-status", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("review", p.stdout)
        self.assertIn("2 unresolved", p.stdout)

    def test_carried_findings_post_once_after_a_reorder_or_an_edited_comment(self):
        """A carried finding is known by its content: not by its place in the marker, nor by where the tag is (#140)."""
        head = self.pr_setup("plan/invoices")
        one = {"path": "work.py", "line": 1, "severity": "major", "title": "One"}
        two = {"path": "outside.py", "line": 40, "severity": "minor", "title": "Two"}
        self.mark(2, head, [one, two])
        self.mark(4, head)
        self.fx("pr", "2", "4")
        self.patch_state(pr_create_exists=True, pr_heads={"77": "plan/invoices"})
        titles = lambda: sorted(t["comments"]["nodes"][0]["body"].split("\n")[0] for t in self.st()["threads"])
        before = titles()
        self.assertEqual(len(before), 2)
        self.mark(2, head, [two, one])
        self.fx("pr", "2", "4")
        self.assertEqual(titles(), before)
        threads = self.st()["threads"]
        for t in threads:  # someone added a line; an older fx wrote the finding's place into the tag
            first = t["comments"]["nodes"][0]
            first["body"] = re.sub(r"(fx:carried 2/)", r"\g<1>1/", first["body"]) + "\n\nnoted"
        self.patch_state(threads=threads)
        self.fx("pr", "2", "4")
        self.assertEqual(titles(), before)
        # The same finding on another task, or a second identical one, is still its own thread.
        self.mark(4, head, [one])
        self.mark(2, head, [two, one, one])
        self.fx("pr", "2", "4")
        self.fx("pr", "2", "4")
        self.assertEqual(len(titles()), 4)

    def check_pr_for_later_plan(self, plan):
        branch = "plan/invoices-2"
        head = self.pr_setup(branch)
        for n in (2, 3, 4):
            self._plain(n, state="CLOSED")
        self.write_side(f"docs/superpowers/plans/{plan}.md", {"T1": self.task(8, "P0")})
        self.patch_state(pr_history=[dict(state="MERGED", headRefName="plan/invoices", isCrossRepository=False)])
        self.assertIn(f"[{branch}]: #8", self.ready("--mode", "plan").stdout)
        self.mark(8, head)
        self.fx("pr", "8")
        self.assertIn("Closes #8", self.st()["pr_body"])

    def test_pr_reuses_stem_of_closed_plan(self):
        """A later plan can use the numbered branch that ready gives it."""
        self.check_pr_for_later_plan("2026-12-01-invoices")

    def test_pr_accepts_plan_with_a_numbered_stem(self):
        """A closed plan's retired branch names do not block a later plan's literal suffix."""
        self.check_pr_for_later_plan("2026-12-01-invoices-2")

    def test_pr_omits_closed_task_in_squash_successor(self):
        """A squash-merged task's original commit can remain in the next branch without reopening its issue."""
        self.pr_setup("plan/invoices")
        self.write("work.py", "first task\n")
        self.git("add", "work.py")
        self.git("commit", "-qm", "first task")
        old_head = self.head()
        self.mark(2, old_head, [{"path": "work.py", "line": 1, "severity": "minor", "title": "Old finding"}])
        self.git("switch", "main")
        self.git("merge", "--squash", "plan/invoices")
        self.git("commit", "-qm", "squash first task")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-qc", "plan/invoices-2", old_head)
        self.advance()
        self.git("push", "-q", "origin", "plan/invoices-2")
        self._plain(2, state="CLOSED")
        self._plain(3, state="CLOSED")
        self.patch_state(head=self.head(), closing=[4], pr_history=[
            dict(state="MERGED", headRefName="plan/invoices", isCrossRepository=False)])
        self.mark(4, self.head())
        out = self.ready("--mode", "plan").stdout
        self.assertIn("integrated: #4 T3 [plan/invoices-2]", out)
        self.assertNotIn("#2", out)
        p = self.fx("pr", "2", "4", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertRegex(p.stdout, r"(?i)closed.*#2|#2.*closed")
        self.assertNotIn("pr_body", self.st())
        self.fx("pr", "4")
        self.assertIn("Closes #4", self.st()["pr_body"])
        self.assertNotIn("Closes #2", self.st()["pr_body"])
        self.assertEqual(self.st()["threads"], [])

    def test_pr_refresh_preserves_closed_issues_it_already_lists(self):
        """Refreshing a combined PR keeps a closed task listed even if its local marker is gone."""
        head = self.pr_setup("plan/invoices")
        self.mark(2, head)
        self.mark(4, head)
        self.fx("pr", "2", "4")
        self._plain(2, state="CLOSED")
        self.patch_state(closing=[4])
        os.unlink(os.path.join(self.dir, ".factory/runs/local/2.json"))
        self.fx("pr", "4")
        self.assertIn("Closes #2", self.st()["pr_body"])
        self.fx("pr", "2", "4")
        self.assertIn("Closes #2", self.st()["pr_body"])
        self._plain(3, state="CLOSED")
        self._plain(4, state="CLOSED")
        self.patch_state(closing=[])
        self.fx("pr", "4")
        self.assertIn("Closes #2", self.st()["pr_body"])
        self.assertIn("Closes #4", self.st()["pr_body"])

    def test_pr_refuses_unreadable_issue_state(self):
        """An unavailable task state blocks validation before writes."""
        head = self.pr_setup()
        self.mark(2, head)
        issues = self.st()["issues"]
        del issues["4"]
        self.patch_state(issues=issues)
        p = self.fx("pr", "2", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("state", p.stderr)
        self.assertIn("#4", p.stderr)
        self.assertNotIn("pr_body", self.st())

    def test_pr_refuses_failed_task_already_in_branch(self):
        """An open task with a failing check in HEAD would ship and must block the PR."""
        head = self.pr_setup()
        self.mark(2, head)
        self.write(".factory/runs/local/4.json", json.dumps(
            {"issue": 4, "sha": head, "pass": False, "rounds": {"review": 1, "qa": 1}}))
        p = self.fx("pr", "2", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("in the branch without a passing check: #4", p.stdout)
        self.assertNotIn("pr_body", self.st())
        self.write(".factory/runs/local/4.json", json.dumps(
            {"issue": 4, "sha": self.base, "pass": False, "rounds": {"review": 1, "qa": 1}}))
        self.fx("pr", "2")
        self.assertIn("Closes #2", self.st()["pr_body"])
        self.assertNotIn("Closes #4", self.st()["pr_body"])

    def test_pr_unmatched_plan_prefix_follows_delivery_setting(self):
        """An ordinary branch with a plan prefix can open a refs-only PR in per-task mode."""
        ordinary = self.fx("pr", "--refs", "2")
        calls = self.st()["calls"]
        self.git("switch", "-qc", "plan/new-billing-docs")
        self.patch_state(calls=[])
        p = self.fx("pr", "--refs", "2")
        self.assertEqual((p.stdout, p.stderr), (ordinary.stdout, ordinary.stderr))
        self.assertEqual(self.st()["calls"], calls)
        for mode in ("plan", "wave"):
            with self.subTest(mode=mode):
                self.write(".factory/config.json", json.dumps({"delivery": {"mode": mode}}))
                p = self.fx("pr", "--refs", "2", ok=None)
                self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                self.assertIn("must identify one plan", p.stderr)

    def test_pr_refuses_retired_integration_branch_in_per_task_mode(self):
        """An open group still requires its current integration branch after a one-run override."""
        head = self.pr_setup("plan/invoices")
        self.mark(2, head, [{"path": "work.py", "line": 1, "severity": "minor", "title": "Carried issue"}])
        self.patch_state(pr_history=[dict(state="CLOSED", headRefName="plan/invoices", isCrossRepository=False)])
        self.assertIn("[plan/invoices-2]", self.ready("--mode", "plan").stdout)
        p = self.fx("pr", "2", "4", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("plan/invoices-2", p.stderr)
        self.assertNotIn("pr_body", self.st())

    def test_pr_retries_carried_finding_after_issue_closes(self):
        """A failed thread post can still be retried after the linked issue closes."""
        head = self.pr_setup("plan/invoices")
        self.mark(2, head, [{"path": "work.py", "line": 99, "severity": "minor", "title": "Carried issue"}])
        self.mark(4, head)
        self.patch_state(thread_post_fail=422)
        p = self.fx("pr", "2", "4", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("Carried issue", p.stderr)
        self.assertEqual(self.st()["threads"], [])
        self._plain(2, state="CLOSED")
        self.patch_state(thread_post_fail=False, closing=[4])
        self.fx("pr", "4")
        threads = self.st()["threads"]
        self.assertEqual(len(threads), 1)
        self.assertIn("Carried issue", threads[0]["comments"]["nodes"][0]["body"])
        threads[0]["isResolved"] = True
        self.patch_state(threads=threads)
        self.fx("pr", "4")
        self.assertEqual(self.st()["threads"], threads)

    def test_merge_and_ready_continue_after_missing_group_state(self):
        """A completed merge still reports readiness when an unrelated group has a missing issue."""
        broken = "docs/superpowers/plans/archived.md"
        self.write_side(broken, {"T1": self.task(99, "P0"), "T2": self.task(5, "P1")})
        issues = self.st()["issues"]
        del issues["99"]
        self.patch_state(issues=issues, files=[{"filename": "docs/guide.md", "patch": "@@ -0,0 +1 @@\n+a"}])
        self.write(".factory/config.json", '{"delivery":{"mode":"plan"}}')
        p = self.fx("merge", "77")
        self.assertIn("merged #77", p.stdout)
        self.assertIn("[plan/invoices]", p.stdout)
        self.assertNotIn("#5", p.stdout)
        self.assertEqual(len(p.stderr.splitlines()), 1, p.stderr)
        self.assertIn(broken, p.stderr)
        self.assertIn("#99", p.stderr)
        p = self.ready("--mode", "wave")
        self.assertIn("[wave/invoices-w1]", p.stdout)
        self.assertNotIn("#5", p.stdout)
        self.assertIn(broken, p.stderr)
        self.assertIn("#99", p.stderr)

    def test_ready_skips_both_groups_with_colliding_branches(self):
        """Both ambiguous groups are skipped while an unrelated group still gets a batch."""
        other = "docs/superpowers/plans/2026-12-01-invoices.md"
        self.write_side(other, {"T1": self.task(8, "P0")})
        self.write_side("docs/superpowers/plans/renewals.md", {"T1": self.task(9, "P0")})
        for mode in ("wave", "plan"):
            with self.subTest(mode=mode):
                p = self.ready("--mode", mode)
                batch = [line for line in p.stdout.splitlines() if line.startswith("batch")]
                self.assertEqual(len(batch), 1, p.stdout)
                self.assertIn("#9", batch[0])
                self.assertNotIn("#2", batch[0])
                self.assertNotIn("#8", batch[0])
                self.assertEqual(len(p.stderr.splitlines()), 1, p.stderr)
                self.assertIn(self.plan, p.stderr)
                self.assertIn(other, p.stderr)

    def test_pr_refresh_refuses_an_open_listed_issue_without_marker(self):
        """Refreshing an open PR cannot remove a listed open task that lost its local check."""
        head = self.pr_setup("plan/invoices")
        self.mark(2, head)
        self.mark(4, head)
        self.fx("pr", "2", "4")
        original = self.st()["pr_body"]
        os.unlink(os.path.join(self.dir, ".factory/runs/local/4.json"))
        self.patch_state(closing=[2], calls=[])
        p = self.fx("pr", "2", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("listed by the open PR but not integrated: #4", p.stdout)
        self.assertEqual(self.st()["pr_body"], original)
        self.assertFalse(any(c[:2] == ["pr", "edit"] for c in self.st()["calls"]))

    def test_pr_refresh_keeps_owner_section_with_outside_closing_link(self):
        """Owner-added links outside the plan are preserved without looking up their issue state."""
        head = self.pr_setup("plan/invoices")
        self.mark(2, head)
        self.mark(4, head)
        self.fx("pr", "2", "4")
        section = "## Follow-up\n\nCloses #50"
        body = self.st()["pr_body"].rstrip() + "\n\n" + section + "\n"
        self._plain(50)
        for readable in (True, False):
            with self.subTest(readable=readable):
                issues = self.st()["issues"]
                if not readable:
                    del issues["50"]
                self.patch_state(issues=issues, pr_body=body, closing=[2, 4, 50], calls=[])
                p = self.fx("pr", "2", "4", ok=None)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertIn("updated", p.stdout)
                s = self.st()
                self.assertRegex(s["pr_body"], r"(?m)^## Follow-up\n+Closes #50$")
                self.assertFalse(any("i50:issue(number:50)" in arg for call in s["calls"] for arg in call))

    def test_pr_lane_and_rounds(self):
        """The combined PR uses the highest issue lane, starts at review and ignores marker rounds at the gate."""
        head = self.pr_setup()
        self._plain(2, labels=["lane:quick", "factory"])
        self._plain(4, labels=["lane:standard", "factory"])
        self.mark(2, head)
        p = self.fx("pr", "2", "4", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.mark(4, head)
        self.fx("pr", "2", "4")
        out = self.fx("next", "77").stdout
        self.assertIn("review", out)
        self.assertIn("standard", out)
        p = self.fx("gate", "77", "--no-status", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("review", p.stdout)
        self.assertNotIn("ask-owner", out)


class LocalCheckTest(FxBase):
    """Local verdicts and snapshots use a real task checkout and the issue's existing workflow."""
    git = SidecarSourceTest.git
    issue = "5"

    def setUp(self):
        super().setUp()
        self._plain(5, labels=["factory", "in-progress"])
        self.git("add", "docs", "spec.md")
        self.git("commit", "-qm", "base")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.commit("db/migrate.py", "one\n")
        self.marker_path = os.path.join(self.dir, ".factory/runs/local", self.issue + ".json")
        self.routing_path = os.path.join(self.dir, ".factory/routing.json")

    def commit(self, path, content):
        self.write(path, content)
        self.git("add", "--", path)
        self.git("commit", "-qm", f"update {path}")

    def head(self):
        return self.git("rev-parse", "HEAD").stdout.strip()

    def marker(self):
        with open(self.marker_path, encoding="utf-8") as f:
            return json.load(f)

    def history(self):
        if not os.path.exists(self.routing_path):
            return []
        with open(self.routing_path, encoding="utf-8") as f:
            return json.load(f)["history"]

    @staticmethod
    def finding(severity, title="Bug"):
        return {"severity": severity, "title": title, "path": "db/migrate.py", "line": 1}

    @staticmethod
    def check(status, **extra):
        return {"status": status, "name": "tests", **extra}

    def local(self, *args, review=None, qa=None):
        self.write("review.json", json.dumps(dict({"sha": self.head(), "findings": []}, **(review or {}))))
        self.write("qa.json", json.dumps(dict({"sha": self.head()[:7], "checks": [self.check("pass")]}, **(qa or {}))))
        return self.fx("local-check", self.issue, "--review", "review.json", "--qa", "qa.json", *args, ok=None)

    def test_pass_records_once_and_keeps_issue_in_progress(self):
        """A pass writes a marker, one outcome and report counts without moving the issue or rewriting a retry."""
        self.board()
        self.fx("report", self.issue, "started")
        self.fx("sync", self.issue)
        before = self.st()
        p = self.local()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("PASS", p.stdout)
        marker = self.marker()
        self.assertEqual((marker["issue"], marker["sha"], marker["pass"], marker["posted"]),
                         (5, self.head(), True, False))
        self.assertEqual(marker["rounds"], {"review": 1, "qa": 1})
        self.assertEqual(marker["qa"]["pass"], 1)
        self.assertEqual([h["result"] for h in self.history()], ["pass"])
        after = self.st()
        self.assertEqual(after["issues"], before["issues"])
        self.assertEqual(after["items"], before["items"])
        body = after["issue_comments"][-1]["body"]
        self.assertIn("In Progress", body)
        self.assertIn("0 critical", body)
        self.assertIn("1 passed", body)
        mtimes = [os.stat(f).st_mtime_ns for f in (self.marker_path, self.routing_path)]
        p = self.local()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("PASS", p.stdout)
        self.assertEqual([os.stat(f).st_mtime_ns for f in (self.marker_path, self.routing_path)], mtimes)
        self.assertEqual(self.st()["issue_comments"], after["issue_comments"])
        p = self.local(review={"summary": "Another review of the same commit"})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(len(self.history()), 1)
        self.assertEqual(self.marker()["rounds"], {"review": 2, "qa": 1})

    def test_blocking_findings_and_qa(self):
        """Critical, major, minor, failed QA and no QA run each fail, consuming rounds without an outcome."""
        for severity in ("critical", "major", "minor"):
            with self.subTest(severity=severity):
                p = self.local(review={"findings": [self.finding(severity)]})
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertIn(severity, p.stdout + p.stderr)
                self.assertFalse(self.marker()["pass"])
        for status, reason in (("fail", "failed"), ("skip", "nothing ran")):
            with self.subTest(status=status):
                p = self.local(qa={"checks": [self.check(status)]})
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertIn(reason, p.stdout + p.stderr)
        self.assertEqual(self.marker()["rounds"], {"review": 4, "qa": 3})
        self.assertEqual(self.history(), [])

    def test_form_refusals_leave_no_marker(self):
        """Missing or wrong sha, tracked edits and missing host checks exit 1 without consuming a round."""
        for bad in (None, "1234567", self.head()[:6]):
            for role in ("review", "qa"):
                with self.subTest(sha=bad, role=role):
                    p = self.local(**{role: {"sha": bad}})
                    self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                    self.assertIn("sha", p.stderr.lower())
        self.write("db/migrate.py", "dirty\n")
        p = self.local()
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("tracked", p.stderr)
        self.git("add", "db/migrate.py")
        p = self.local()
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("tracked", p.stderr)
        self.git("restore", "--staged", "--worktree", "db/migrate.py")
        self.write(".factory/config.json", json.dumps({"qa": {"host_only_checks": [HostCheckTest.DB]}}))
        p = self.local()
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("db-migrations", p.stderr)
        self.assertFalse(os.path.exists(self.marker_path))
        self.assertEqual(self.history(), [])
        self.assertEqual(self.st().get("issue_comments", []), [])

    def test_nits_known_failing_and_bad_shape(self):
        """Nits and exempt known-failing cases pass; bad shape exits 2 and writes nothing."""
        for role, payload in (("review", {"findings": [False]}), ("qa", {"checks": "pass"})):
            p = self.local(**{role: payload})
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
            self.assertIn(role + ".json", p.stderr)
        self.assertFalse(os.path.exists(self.marker_path))
        self.write(".factory/config.json", json.dumps({"platform": "ios"}))
        self.commit(TC_PATH, CasesCheckTest.KF)
        qa = {"checks": [self.check("fail", case="TC-ios-012-01")]}
        p = self.local(review={"findings": [self.finding("nit")]}, qa=qa)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.marker()["review"]["nit"], 1)
        self.assertEqual(self.marker()["qa"]["fail"], 1)
        self._plain(123)
        self.issue = "123"
        p = self.local(qa=qa)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)

    def test_carry_uses_finding_order(self):
        """Carry counts from one in file order and keeps exactly the selected finding."""
        findings = [self.finding("nit", "One"), self.finding("major", "Two"), self.finding("nit", "Three")]
        for bad in ("9", "0", "two"):
            p = self.local("--carry", bad, review={"findings": findings})
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertIn("--carry", p.stderr)
        self.assertFalse(os.path.exists(self.marker_path))
        p = self.local("--carry", "2", review={"findings": findings})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual([f["title"] for f in self.marker()["carried"]], ["Two"])

    def test_lane_budget_and_extension(self):
        """Third new round asks the owner; an extension allows it and an unlaned issue has no cap."""
        self._plain(5, labels=["lane:quick", "factory", "in-progress"])
        for i in range(2):
            p = self.local(review={"summary": str(i)})
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        p = self.local(review={"summary": "third"})
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("ask-owner", p.stderr)
        self.assertIn("fx intake 5 --extend", p.stderr)
        self.assertEqual(self.marker()["rounds"], {"review": 2, "qa": 1})
        self.fx("intake", self.issue, "--extend", "--owner", "--why", "One more round")
        p = self.local(review={"summary": "third"})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.marker()["rounds"], {"review": 3, "qa": 1})
        self._plain(5, labels=["factory", "in-progress"])
        p = self.local(review={"summary": "fourth"})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.marker()["rounds"], {"review": 4, "qa": 1})

    def test_malformed_marker_and_unreadable_lane_status(self):
        """Corrupt local or lane records fail closed before any verdict is saved."""
        self._plain(5, labels=["lane:quick"])
        rel = os.path.relpath(self.marker_path, self.dir)
        self.write(rel, json.dumps({"issue": 5, "sha": self.head(), "pass": True,
                                    "rounds": {"review": True, "qa": 1}}))
        p = self.local()
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("marker", p.stderr)
        for bad_kb in ([], {"k": "not-a-sha"}):
            with self.subTest(key_bases=bad_kb):
                self.write(rel, json.dumps({"issue": 5, "sha": self.head(), "pass": True,
                                            "rounds": {"review": 1, "qa": 1}, "key_bases": bad_kb}))
                p = self.local()
                self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                self.assertIn("marker", p.stderr)
        os.unlink(self.marker_path)
        os.symlink("missing.json", self.marker_path)
        p = self.local()
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("marker", p.stderr)
        os.unlink(self.marker_path)
        self.patch_state(issue_comments=[{"id": 800, "issue": "5", "body": "<!-- fx:status broken -->"}])
        p = self.local()
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("status", p.stderr)
        self.assertFalse(os.path.exists(self.marker_path))

    def test_retry_after_integration_never_rewrites_the_pass(self):
        """Advancing an integration ref to the checked commit doesn't invalidate an identical verdict."""
        self.write(".factory/config.json", json.dumps({"qa": {"host_only_checks": [HostCheckTest.DB]}}))
        qa = {"checks": [self.check("pass"), self.check("pass", name=HostCheckTest.DB["name"])]}
        p = self.local(qa=qa)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        before = os.stat(self.marker_path).st_mtime_ns
        self.git("branch", "wave/integrated")
        p = self.local(qa=qa)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("PASS", p.stdout)
        self.assertEqual(os.stat(self.marker_path).st_mtime_ns, before)

    def test_manual_checks_and_bookkeeping_errors(self):
        """Manual QA follows the catalog and config; bookkeeping failures leave a passing marker."""
        self.write(".factory/config.json", json.dumps({"platform": "ios", "qa": {"manual_blocks": True}}))
        self.commit(TC_PATH, TC_IOS)
        qa = {"checks": [self.check("pass"), self.check("manual", case="TC-ios-012-01")]}
        p = self.local(qa=qa)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("automated", p.stderr)
        self.assertFalse(os.path.exists(self.marker_path))
        self.commit(TC_PATH, TC_IOS.replace(".maestro/subscribe.yaml", "none"))
        p = self.local(qa=qa)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("manual", p.stderr)
        self.assertEqual(self.marker()["qa"]["manual"], 1)
        self.assertEqual(self.history(), [])
        self.write(".factory/routing.json", "{broken")
        self.patch_state(comment_post_fail=True)
        p = self.local()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("outcome failed", p.stderr)
        self.assertIn("task report failed", p.stderr)
        self.assertTrue(self.marker()["pass"])

    def test_task_snapshot_preserves_diff_line_endings(self):
        self.git("config", "core.autocrlf", "false")
        self.commit("db/migrate.py", "one\r\ntwo\rthree\n")
        self.fx("snapshot", "--task", self.issue, "--for", "review", "--dir", "snapshot")
        diff = Path(self.dir, "snapshot", "task5.diff").read_bytes()
        self.assertIn(b"+one\r\n+two\rthree\n", diff)

    def test_task_snapshot_uses_the_closest_base(self):
        """Default and integration bases use local Git, real filenames and the QA map without PR calls."""
        # A fetch would fail and print a warning. The already-tracked default ref is sufficient.
        self.git("remote", "add", "origin", os.path.join(self.dir, "unavailable.git"))
        self.write(".factory/qa-map.json", json.dumps(QA_MAP))
        path = 'tests/test_fx.py'
        self.git("update-ref", "refs/remotes/origin/wave/example-w1", "HEAD")
        self.git("branch", "plan/older", "origin/main")
        self.commit(path, TEST_SRC)
        extra = 'résumé "draft".md'
        self.commit(extra, "Task notes")
        self.write(path, "class ContraryTest(X):\n    pass\n")
        p = self.fx("snapshot", "--task", self.issue, "--for", "qa", "--dir", "snapshot")
        self.assertEqual(p.stdout.splitlines(),
                         ["snapshot/task5.diff", "snapshot/task5.json", "snapshot/task5.context.json"])
        with open(os.path.join(self.dir, "snapshot/task5.context.json"), encoding="utf-8") as f:
            ctx = json.load(f)
        self.assertEqual(set(ctx), {"pr", "files", "issues", "scope", "failed_checks", "cases", "qa",
                                    "host_only_checks"})
        self.assertEqual(ctx["pr"], {"number": None, "title": "bug 5", "body": "",
                                     "url": "https://github.com/acme/app/issues/5", "base": "origin/wave/example-w1",
                                     "branch": "feat", "head": self.head()})
        self.assertEqual(ctx["files"], [extra, path])
        self.assertEqual(ctx["failed_checks"], [])
        # Ignore the added notes in the map so the enclosing rule exercises reading the committed class.
        qmap = dict(QA_MAP, ignore=["docs/**", extra])
        self.write(".factory/qa-map.json", json.dumps(qmap))
        self.fx("snapshot", "--task", self.issue, "--for", "review", "--dir", "snapshot")
        with open(os.path.join(self.dir, "snapshot/task5.context.json"), encoding="utf-8") as f:
            scope = json.load(f)["scope"]
        self.assertEqual(scope["tests"], ["GuardTest", "NextTest"])
        self.assertNotIn("id", scope)
        self.git("update-ref", "-d", "refs/remotes/origin/wave/example-w1")
        self.git("branch", "-D", "plan/older")
        self.fx("snapshot", "--task", self.issue, "--for", "qa", "--dir", "snapshot")
        with open(os.path.join(self.dir, "snapshot/task5.context.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["pr"]["base"], "origin/main")
        self.assertFalse(any(c[0] == "pr" for c in self.st()["calls"]))

    def test_brief_local_and_snapshot_read_failure(self):
        """Both local brief roles work without a PR; bad options and failed reads write no snapshot."""
        nums = BriefTest._publish(self)
        self.issue = str(nums["T1"])
        side = self.side()
        side["tasks"]["T1"]["verifies"] = ["UC-012.AC1"]
        self.write(self.plan.replace(".md", ".fx.json"), json.dumps(side))
        self.write(".factory/config.json", json.dumps({"platform": "ios"}))
        self.commit(UC_PATH, UC12)
        self.commit(TC_PATH, TC_IOS)
        cases = self.fx("cases", "--for-task", self.issue).stdout.rstrip("\n")
        self.assertIn("TC-ios-012-01", cases)
        for role in ("review", "qa"):
            p = self.fx("brief", self.issue, "--role", role, "--local", "--cd", self.dir)
            with open(p.stdout.strip(), encoding="utf-8") as f:
                brief = f.read()
            self.assertIn(f"task{self.issue}.context.json", brief)
            self.assertNotIn("prNone", brief)
            self.assertNotIn("qaNone", brief)
            ctx = os.path.join(self.dir, ".factory", "runs", "briefs", f"task{self.issue}.context.json")
            with open(ctx, encoding="utf-8") as f:
                self.assertEqual(json.load(f)["cases"], cases)
        for args in (("--role", "build"), ("--role", "review", "--pr", "77")):
            p = self.fx("brief", self.issue, "--local", *args, ok=None)
            self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.patch_state(issue_get_fail=[int(self.issue)])
        p = self.fx("snapshot", "--task", self.issue, "--for", "review", "--dir", "failed", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "failed")))
        self.git("branch", "wave/already-there")
        p = self.fx("snapshot", "--task", self.issue, "--for", "qa", "--dir", "failed", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("no changes to check", p.stderr)
        self.assertIn("wave/already-there", p.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "failed")))

    def test_review_post_accepts_sha_without_using_it(self):
        """A review file carrying sha keeps the PR's original review round and prints no unknown-key warning."""
        self._plain(5, labels=["lane:quick"])
        self.patch_state(closing=[5], files=[])
        self.write("review.json", json.dumps({"findings": []}))
        self.fx("review-post", "77", "review.json")
        self.write("review.json", json.dumps({"findings": [], "sha": self.head()}))
        p = self.fx("review-post", "77", "review.json")
        self.assertNotIn("ignored keys", p.stderr)
        self.assertEqual(BudgetTest.status(self)["rounds"]["review"], 1)

    def test_marker_is_shared_between_checkouts(self):
        """A verdict in a linked worktree is discoverable from the main checkout."""
        with tempfile.TemporaryDirectory() as temp:
            worktree = os.path.join(temp, "task")
            self.git("worktree", "add", "-q", "--detach", worktree, "HEAD")
            main, self.dir = self.dir, worktree
            try:
                p = self.local()
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertTrue(self.marker()["pass"])
                self.assertFalse(os.path.exists(os.path.join(worktree, ".factory", "runs", "local")))
            finally:
                self.dir = main

    def test_local_brief_reads_the_delegate_checkout(self):
        """Both local roles read the checkout named by --cd from either worktree."""
        self.issue = str(BriefTest._publish(self)["T1"])
        side = self.side()
        side["tasks"]["T1"]["verifies"] = ["UC-012.AC1"]
        side_path = self.plan.replace(".md", ".fx.json")
        self.commit(side_path, json.dumps(side))
        self.commit(UC_PATH, UC12)
        self.git("branch", "wave/integration")
        self.write(".factory/config.json", json.dumps({"platform": "ios"}))
        self.commit(TC_PATH, TC_IOS.replace("premium badge", "main checkout badge"))
        main = self.dir
        with tempfile.TemporaryDirectory() as temp:
            delegate = os.path.join(temp, "delegate")
            self.git("worktree", "add", "-qb", "task/delegate", delegate, "wave/integration")
            try:
                self.dir = delegate
                self.commit(TC_PATH, TC_IOS.replace("premium badge", "delegate checkout badge"))
                self.commit("delegate.py", "delegate_change = True\n")
                heads = {delegate: self.head()}
                self.dir = main
                heads[main] = self.head()
                for caller, target, branch, badge in ((main, delegate, "task/delegate", "delegate"),
                                                       (delegate, main, "feat", "main")):
                    self.dir = caller
                    for role in ("review", "qa"):
                        with self.subTest(branch=branch, role=role):
                            p = self.fx("brief", self.issue, "--local", "--role", role,
                                        "--cd", os.path.relpath(target, caller), "--out", "brief.md")
                            self.assertEqual(os.path.realpath(p.stdout.strip()),
                                             os.path.realpath(os.path.join(caller, "brief.md")))
                            dest = os.path.join(target, ".factory", "runs", "briefs", f"task{self.issue}")
                            with open(dest + ".context.json", encoding="utf-8") as f:
                                ctx = json.load(f)
                            self.assertEqual(ctx["pr"]["head"], heads[target])
                            self.assertEqual(ctx["pr"]["branch"], branch)
                            self.assertEqual(ctx["pr"]["base"], "wave/integration")
                            self.assertIn(f"{badge} checkout badge", ctx["cases"])
                            self.assertEqual(ctx["files"], (["delegate.py"] if badge == "delegate" else []) + [TC_PATH])
                            with open(dest + ".diff", encoding="utf-8") as f:
                                self.assertIn(f"{badge} checkout badge", f.read())
            finally:
                self.dir = main

    def test_local_brief_refuses_an_unrelated_checkout(self):
        """An unrelated repository or a missing checkout gets no brief or snapshot."""
        self.issue = str(BriefTest._publish(self)["T1"])
        with tempfile.TemporaryDirectory() as foreign:
            subprocess.run(["git", "init", "-q", foreign], check=True)
            for target in (foreign, os.path.join(foreign, "missing")):
                with self.subTest(target=target):
                    p = self.fx("brief", self.issue, "--local", "--role", "qa", "--cd", target, ok=None)
                    self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                    self.assertIn("--cd", p.stderr)
                    self.assertFalse(os.path.exists(os.path.join(target, ".factory")))
                    self.assertFalse(os.path.exists(os.path.join(self.dir, ".factory", "runs", "briefs")))

    def test_manual_checks_read_nested_and_subfolder_catalogs(self):
        """Automated cases cannot pass as manual when the catalog or the caller is nested."""
        self.write(".factory/config.json", json.dumps({"platform": "ios"}))
        qa = {"checks": [self.check("pass"), self.check("manual", case="TC-ios-012-01")]}
        root = self.dir
        nested = "apps/ios/" + TC_PATH
        self.commit(nested, TC_IOS)
        with self.subTest(catalog="nested"):
            p = self.local(qa=qa)
            self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
            self.assertIn("automated", p.stderr)
        os.makedirs(os.path.join(root, os.path.dirname(TC_PATH)))
        self.git("mv", nested, TC_PATH)
        self.git("commit", "-qm", "move catalog to root")
        try:
            self.dir = os.path.join(root, "db")
            with self.subTest(caller="subfolder"):
                p = self.local(qa=qa)
                self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                self.assertIn("automated", p.stderr)
        finally:
            self.dir = root
        self.assertFalse(os.path.exists(self.marker_path))

    def test_local_catalog_skips_catalog_symlinks(self):
        """The catalog reader only opens regular Git blobs."""
        self.commit(TC_PATH, TC_IOS)
        link = os.path.join(os.path.dirname(TC_PATH), "TC-ios-012-link.md")
        os.symlink(os.path.basename(TC_PATH), os.path.join(self.dir, link))
        self.git("add", "--", link)
        self.git("commit", "-qm", "add catalog symlink")
        mod = _load_fx_module("fx_local_catalog_symlink")
        cwd = os.getcwd()
        try:
            os.chdir(self.dir)
            with mock.patch.object(mod, "_local_git_file", wraps=mod._local_git_file) as read:
                _, cases, _ = mod._local_catalog(self.head())
                self.assertIn("TC-ios-012-01", cases)
                read.assert_called_once_with(self.head(), TC_PATH)
        finally:
            os.chdir(cwd)

    def test_subfolder_matches_root_for_local_check_and_snapshot(self):
        """A subfolder sees the same refs, files, QA map, host rules and tracked edits."""
        self.issue = str(BriefTest._publish(self)["T1"])
        self.git("add", "--", self.plan)
        self.git("commit", "-qm", "record published plan")
        self.git("branch", "plan/integration")
        self.commit("tests/test_fx.py", TEST_SRC)
        self.write(".factory/qa-map.json", json.dumps(QA_MAP))
        host = dict(HostCheckTest.DB, paths=["tests/**"])
        self.write(".factory/config.json", json.dumps({"platform": "ios", "qa": {"host_only_checks": [host]}}))
        root = self.dir
        self.fx("snapshot", "--task", self.issue, "--for", "qa", "--dir", "snapshot")
        try:
            self.dir = os.path.join(root, "db")
            self.fx("snapshot", "--task", self.issue, "--for", "qa", "--dir", "snapshot")
            for ext in ("diff", "json", "context.json"):
                name = f"task{self.issue}.{ext}"
                with open(os.path.join(root, "snapshot", name), "rb") as first, \
                     open(os.path.join(self.dir, "snapshot", name), "rb") as second:
                    self.assertEqual(first.read(), second.read(), name)
            p = self.local()
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertIn(host["name"], p.stderr)
            self.write("../tests/test_fx.py", "dirty outside the caller\n")
            qa = {"checks": [self.check("pass"), self.check("pass", name=host["name"])]}
            p = self.local(qa=qa)
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertIn("tracked files changed", p.stderr)
            self.git("restore", "--", "../tests/test_fx.py")
            p = self.local(qa=qa)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        finally:
            self.dir = root

    def test_old_tracked_gitignore_stays_as_it_is(self):
        """A committed .factory/.gitignore without runs/ isn't edited: the second check would refuse the edit (#140)."""
        self.commit(".factory/.gitignore", "routing.json\n")
        for _ in range(2):
            p = self.local()
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertEqual(self.git("status", "--porcelain", "--", ".factory").stdout, "")

    def test_dirty_checkout_refusal_names_the_files(self):
        """The refusal says which tracked files changed (#140)."""
        for i in range(5):
            self.commit(f"many/{i}.txt", "a\n")
        self.write("many/0.txt", "b\n")
        self.assertIn("tracked files changed (many/0.txt)", self.local().stderr)
        for i in range(5):
            self.write(f"many/{i}.txt", "b\n")
        self.assertIn("tracked files changed (many/0.txt, many/1.txt, many/2.txt +2 more)", self.local().stderr)

    def test_brief_local_says_why_the_task_is_unknown(self):
        """An uncommitted sidecar isn't in the task worktree: the error names the file and the cure (#140)."""
        issue = str(BriefTest._publish(self)["T1"])
        side = self.plan.replace(".md", ".fx.json")
        tree = os.path.join(self.dir, "..", os.path.basename(self.dir) + "-task")
        self.addCleanup(shutil.rmtree, tree, True)
        self.git("worktree", "add", "-q", "-b", "task/other", tree)
        self.assertFalse(os.path.exists(os.path.join(tree, side)))
        args = ("--role", "review", "--local", "--cd", tree)
        p = self.fx("brief", issue, *args, ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn(f"#{issue} is not a factory task in {os.path.realpath(tree)}", p.stderr)
        self.assertIn(f"{side} in {os.path.realpath(self.dir)} names it", p.stderr)
        self.assertIn("commit", p.stderr)
        p = self.fx("brief", "4040", *args, ok=None)
        self.assertIn("#4040 is not a factory task in", p.stderr)
        self.assertNotIn("names it", p.stderr)

    def test_marker_ignore_precedes_bookkeeping(self):
        """A saved marker is ignored even when routing fails, while a form refusal touches no ignore file."""
        self.write(".factory/routing.json", "{broken")
        path = os.path.join(self.dir, ".factory/.gitignore")
        for i, before in enumerate((None, "custom/\n# runs/")):
            with self.subTest(ignore=before):
                if before is not None:
                    self.write(".factory/.gitignore", before)
                p = self.local("--carry", "5")
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                if before is None:
                    self.assertFalse(os.path.exists(path))
                else:
                    with open(path, encoding="utf-8") as f:
                        self.assertEqual(f.read(), before)
                p = self.local(review={"summary": str(i)})
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertIn("outcome failed", p.stderr)
                with open(path, encoding="utf-8") as f:
                    after = f.read()
                self.assertTrue(after.startswith(before or ""))
                self.assertIn("runs/", after.splitlines())
                self.git("check-ignore", self.marker_path)

    def test_outcome_keeps_routing_file_permissions(self):
        """An existing routing file keeps its mode, while a new one follows the umask."""
        old_umask = os.umask(0o027)
        try:
            self.fx("outcome", self.issue, "--result", "pass")
            with self.subTest(routing="new"):
                self.assertEqual(os.stat(self.routing_path).st_mode & 0o777, 0o640)
            os.chmod(self.routing_path, 0o664)
            self.fx("outcome", self.issue, "--result", "pass")
            with self.subTest(routing="existing"):
                self.assertEqual(os.stat(self.routing_path).st_mode & 0o777, 0o664)
        finally:
            os.umask(old_umask)

    def test_unrelated_commands_load_without_fcntl(self):
        """fx can load commands that do not use the local record lock without fcntl."""
        with mock.patch.dict(sys.modules, {"fcntl": None}):
            mod = _load_fx_module("fx_without_fcntl")
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as result:
                mod.main(["--help"])
            self.assertEqual(result.exception.code, 0)

    def test_host_only_results_do_not_count_as_a_qa_run(self):
        """A host check supplements a QA run. A host check by itself consumes a failing round."""
        self.write(".factory/config.json", json.dumps({"qa": {"host_only_checks": [HostCheckTest.DB]}}))
        host = self.check("pass", name=HostCheckTest.DB["name"])
        p = self.local(qa={"checks": [host]})
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("nothing ran", p.stderr)
        self.assertFalse(self.marker()["pass"])
        self.assertEqual(self.history(), [])
        p = self.local(qa={"checks": [host, self.check("pass")]})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue(self.marker()["pass"])

    def test_marker_records_diff_base_and_legacy_marker_still_works(self):
        """local-check records the task diff base and still accepts older markers that omit base."""
        origin_base = self.git("rev-parse", "origin/main").stdout.strip()
        p = self.local()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.marker().get("base"), origin_base)
        legacy = self.marker()
        del legacy["base"]
        self.write(os.path.relpath(self.marker_path, self.dir), json.dumps(legacy))
        self.git("branch", "plan/x")
        first = self.head()
        self.commit("db/extra.py", "two\n")
        p = self.local()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.marker().get("base"), first)

    def test_base_change_refuses_reused_payloads_without_consuming_rounds(self):
        """When the diff base widens, reusing an old review or QA payload refuses without using a round."""
        origin_base = self.git("rev-parse", "origin/main").stdout.strip()
        self.git("branch", "plan/x")
        first = self.head()
        self.commit("db/second.py", "two\n")
        p = self.local()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.marker().get("base"), first)
        self.assertEqual(self.marker()["rounds"], {"review": 1, "qa": 1})
        self.git("branch", "-D", "plan/x")
        for label, kw in (("both reused", {}),
                          ("qa reused", {"review": {"summary": "new review"}}),
                          ("review reused", {"qa": {"summary": "new qa"}})):
            with self.subTest(case=label):
                p = self.local(**kw)
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertIn("default branch", p.stderr)
                self.assertEqual(self.marker().get("base"), first)
                self.assertEqual(self.marker()["rounds"], {"review": 1, "qa": 1})
        # New results on the wider base that fail must not allow old narrow results to pass afterwards
        p = self.local(review={"findings": [self.finding("critical")]}, qa={"summary": "wide qa pass"})
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertEqual(self.marker().get("base"), origin_base)
        self.assertFalse(self.marker()["pass"])
        self.assertEqual(self.marker()["rounds"], {"review": 2, "qa": 2})
        raw_after_review_fail = open(self.marker_path, "rb").read()
        mtime_after_review_fail = os.stat(self.marker_path).st_mtime_ns
        for label, kw in (("narrow both after wide review fail", {}),
                          ("narrow review with wide qa after wide review fail", {"qa": {"summary": "wide qa pass"}})):
            with self.subTest(case=label):
                p = self.local(**kw)
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertIn("default branch", p.stderr)
                self.assertEqual(open(self.marker_path, "rb").read(), raw_after_review_fail)
                self.assertEqual(os.stat(self.marker_path).st_mtime_ns, mtime_after_review_fail)
        p = self.local(review={"summary": "wide review pass"}, qa={"checks": [self.check("fail")]})
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertEqual(self.marker().get("base"), origin_base)
        self.assertFalse(self.marker()["pass"])
        self.assertEqual(self.marker()["rounds"], {"review": 3, "qa": 3})
        raw_after_qa_fail = open(self.marker_path, "rb").read()
        mtime_after_qa_fail = os.stat(self.marker_path).st_mtime_ns
        p = self.local(review={"summary": "wide review pass"})
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("default branch", p.stderr)
        self.assertEqual(open(self.marker_path, "rb").read(), raw_after_qa_fail)
        self.assertEqual(os.stat(self.marker_path).st_mtime_ns, mtime_after_qa_fail)
        # Recombining the passing review and QA already recorded on the wider base passes without extra rounds
        p = self.local(review={"summary": "wide review pass"}, qa={"summary": "wide qa pass"})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        marker = self.marker()
        self.assertEqual(marker.get("base"), origin_base)
        self.assertTrue(marker["pass"])
        self.assertEqual(marker["rounds"], {"review": 3, "qa": 3})
        stored_keys = {k for items in marker["keys"].values() for k in items}
        self.assertEqual(set(marker.get("key_bases", {})), stored_keys)


class SnapshotTest(FxBase):
    """`fx snapshot` saves PR diff, metadata and QA context to files; QA briefs work offline."""
    git = SidecarSourceTest.git
    origin = SidecarSourceTest.origin

    def _seed_pr(self, pr=77, head="abc1234def5678", branch="feat/77-snap", files=None,
                 closing=None, diff="diff --git a/src/a.py b/src/a.py\n+x = 1\n",
                 title="Add snapshot support"):
        self.fx("spec", "spec.md")
        self.fx("tasks", self.plan, "--spec", "1")
        nums = {k: v["number"] for k, v in self.side()["tasks"].items()}
        closing = [nums["T1"]] if closing is None else closing
        files = [{"filename": "src/a.py", "status": "modified",
                  "patch": "@@ -1 +1 @@\n+x = 1"}] if files is None else files
        self.patch_state(
            pr_numbers=[pr],
            diffs={str(pr): diff},
            pr_heads={str(pr): branch},
            head=head,
            pr_title=title,
            pr_body=f"Closes #{closing[0]}\n" if closing else "Summary\n",
            files=files,
            closing=closing,
        )
        return nums

    def test_qa_snapshot_combines_same_repo_links_and_markers_on_a_non_default_base(self):
        self._plain(5)
        self._plain(6)
        self.patch_state(diffs={"77": "+data"}, files=[{"filename": "src/a.py"}],
                         base_branch="release", closing=[99], foreign_closing=[7], manual_closing=[6],
                         pr_body="<!-- fx:pr 5,6 -->")
        self.fx("snapshot", "77", "--for", "qa", "--dir", self.dir)
        with open(os.path.join(self.dir, "qa77.context.json"), encoding="utf-8") as f:
            self.assertEqual([i["number"] for i in json.load(f)["issues"]], [5, 6])

    def test_large_diff_falls_back_to_the_fetched_head_and_reports_both_errors(self):
        self.origin()
        env = {"GIT_ALLOW_PROTOCOL": "file", "GH_REPO": None}
        self.write("src/a.py", "new line\r\n")
        self.git("add", "src/a.py")
        self.git("commit", "-qm", "feature")
        head = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("update-ref", "refs/pull/77/head", head)
        self.git("-C", self.dir + "-origin", "fetch", "-q", self.dir,
                 "refs/pull/77/head:refs/pull/77/head")
        for files, diff in (([{"filename": f"f{i}"} for i in range(301)], "too big"),
                            ([{"filename": "src/a.py"}], "+x\n" * 20001)):
            with self.subTest(files=len(files)):
                self.patch_state(head=head, diffs={"77": diff}, files=files)
                self.fx("snapshot", "77", "--for", "review", "--dir", self.dir, env=env)
                self.assertIn(b"+new line\r\n", Path(self.dir, "pr77.diff").read_bytes())
        self.patch_state(head="9" * 40)
        dest = os.path.join(self.dir, "mismatch")
        p = self.fx("snapshot", "77", "--for", "review", "--dir", dest, ok=None, env=env)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("HTTP 406", p.stderr)
        self.assertIn("fetched head", p.stderr)
        self.assertFalse(os.path.exists(dest))

    def test_large_diff_uses_only_matching_or_implicit_local_origin(self):
        mod = _load_fx_module("fx_large_diff_source")
        source = "https://github.com/acme/app"
        alias = "https://alias.invalid/acme/app.git"
        ssh = "ssh://ssh.github.com:443/acme/app.git"
        self.git("config", f"url.{ssh}.insteadOf", alias)
        path = self.fake_ssh(**{"github-work": "github.com"})

        def run(cmd, **kwargs):
            if cmd[:2] == ["git", "fetch"]:
                raise mod.FxError(cmd[cmd.index("--") + 1])
            return subprocess.run(cmd, cwd=self.dir, capture_output=True, text=True)

        for origin, explicit, expected in (
                (source + ".git", "acme/app", "origin"),
                ("git@github.com:Acme/App.git", "", "origin"),
                (ssh, "", "origin"),
                (alias, "", "origin"),
                ("./local:repo.git", "", "origin"),
                ("file:///tmp/repo.git", "", "origin"),
                ("./local.git", "acme/app", source),
                ("git@github-work:acme/app.git", "", "origin"),
                ("https://www.github.com/acme/app", "", "origin"),
                ("git@other-work:acme/app.git", "", source),
                ("git@github.com:acme/fork.git", "", source),
                ("https://forge.invalid/acme/app.git", "", source),
                ("https://[invalid/acme/app.git", "", source),
                ("ext::remote-helper", "", source),
                (None, "", source)):
            with self.subTest(origin=origin, explicit=explicit):
                if origin is None:
                    self.git("remote", "remove", "origin")
                else:
                    self.git("config", "remote.origin.url", origin)
                with mock.patch.dict(os.environ, GH_REPO=explicit, **path), \
                        mock.patch.object(mod, "run", side_effect=run), \
                        mock.patch.object(mod, "repo", return_value={"url": source, "full": "acme/app"}):
                    with self.assertRaises(mod.FxError) as caught:
                        mod._large_pr_diff(77, {"headRefOid": "a" * 40, "baseRefName": "main"})
                    self.assertEqual(str(caught.exception), expected)

    def test_pr_diff_escape_retry_and_raw_line_endings(self):
        expected = b"diff --git a/a b/a\n-a\r\n+\x1b[31mb\rc\n"
        for old in (False, True):
            with self.subTest(old=old):
                self.patch_state(old_gh_diff=old, diffs={"77": {"b64": base64.b64encode(expected).decode()}},
                                 calls=[])
                self.fx("snapshot", "77", "--for", "review", "--dir", self.dir)
                self.assertEqual(Path(self.dir, "pr77.diff").read_bytes(), expected)
                calls = [c for c in self.st()["calls"] if c[:2] == ["pr", "diff"]]
                self.assertEqual(["--allow-escape-sequences" in c for c in calls], [False] if old else [False, True])

    def test_review_files(self):
        """A review snapshot is the diff, and the title, body and file names as JSON; nothing else."""
        diff = "diff --git a/src/a.py b/src/a.py\n+x = 1\n"
        self._seed_pr(pr=77, diff=diff)
        snap_dir = os.path.join(self.dir, "snap-rev")
        p = self.fx("snapshot", "77", "--for", "review", "--dir", snap_dir)
        paths = p.stdout.strip().splitlines()
        self.assertEqual(paths, [os.path.join(snap_dir, "pr77.diff"),
                                 os.path.join(snap_dir, "pr77.json")])
        self.assertEqual(sorted(os.listdir(snap_dir)), ["pr77.diff", "pr77.json"])
        self.assertEqual(open(paths[0], encoding="utf-8").read(), diff)
        meta = json.load(open(paths[1], encoding="utf-8"))
        self.assertEqual(set(meta.keys()), {"title", "body", "files"})
        self.assertEqual(meta["title"], "Add snapshot support")
        self.assertIn("Closes #", meta["body"])
        self.assertEqual(meta["files"], ["src/a.py"])

    def test_qa_files(self):
        """names, keys, head commit; `scope` null without a qa-map; `cases` empty without a catalog."""
        head = "abc1234def5678"
        nums = self._seed_pr(pr=77, head=head, branch="feat/77-snap")
        self.write(".factory/config.json", json.dumps({
            "qa": {
                "required": True,
                "targets": {"web": {"url": "http://localhost:3000"}},
                "host_only_checks": [
                    {"name": "always-host", "run": "make host", "why": "needs host"},
                    {"name": "db-only", "run": "make db", "why": "needs db", "paths": ["db/**"]},
                ],
            }
        }))
        snap_dir = os.path.join(self.dir, "snap-qa")
        p = self.fx("snapshot", "77", "--for", "qa", "--dir", snap_dir)
        paths = p.stdout.strip().splitlines()
        self.assertEqual(paths, [os.path.join(snap_dir, "pr77.diff"),
                                 os.path.join(snap_dir, "pr77.json"),
                                 os.path.join(snap_dir, "qa77.context.json")])
        self.assertEqual(sorted(os.listdir(snap_dir)), ["pr77.diff", "pr77.json", "qa77.context.json"])
        ctx = json.load(open(paths[2], encoding="utf-8"))
        self.assertEqual(set(ctx.keys()),
                         {"pr", "files", "issues", "scope", "failed_checks", "cases", "qa", "host_only_checks"})
        self.assertEqual(ctx["failed_checks"], [])
        self.assertEqual(set(ctx["pr"].keys()), {"number", "title", "body", "url", "base", "branch", "head"})
        self.assertEqual(ctx["pr"]["number"], 77)
        self.assertEqual(ctx["pr"]["title"], "Add snapshot support")
        self.assertEqual(ctx["pr"]["base"], "main")
        self.assertEqual(ctx["pr"]["branch"], "feat/77-snap")
        self.assertEqual(ctx["pr"]["head"], head)
        self.assertEqual(ctx["pr"]["url"], "https://github.com/acme/app/pull/77")
        self.assertEqual(ctx["files"], ["src/a.py"])
        self.assertEqual(len(ctx["issues"]), 1)
        self.assertEqual(set(ctx["issues"][0].keys()), {"number", "title", "body"})
        self.assertEqual(ctx["issues"][0]["number"], nums["T1"])
        self.assertTrue(ctx["issues"][0]["title"])
        self.assertTrue(ctx["issues"][0]["body"])
        self.assertIsNone(ctx["scope"])
        self.assertEqual(ctx["cases"], "")
        self.assertEqual(ctx["qa"]["targets"]["web"]["url"], "http://localhost:3000")
        self.assertEqual([c["name"] for c in ctx["host_only_checks"]], ["always-host"])

        # With a qa-map and a cases catalog, `scope` and `cases` are populated (and `fx cases` is unchanged)
        self.write(".factory/qa-map.json", json.dumps(QA_MAP))
        self.write(".factory/config.json", json.dumps({"platform": "ios", "qa": {"required": True}}))
        self.patch_state(
            files=[{"filename": TC_PATH, "status": "added", "patch": "+x"}],
            repos={"acme/app": {"files": {UC_PATH: UC12, TC_PATH: TC_IOS}}},
        )
        cases_out = self.fx("cases", "--for-pr", "77").stdout
        snap_dir2 = os.path.join(self.dir, "snap-qa-full")
        self.fx("snapshot", "77", "--for", "qa", "--dir", snap_dir2)
        ctx2 = json.load(open(os.path.join(snap_dir2, "qa77.context.json"), encoding="utf-8"))
        self.assertIsInstance(ctx2["scope"], dict)
        self.assertEqual(ctx2["scope"]["pr"], 77)
        self.assertTrue(ctx2["scope"]["id"].startswith("scope#"))
        self.assertEqual(ctx2["failed_checks"], [])
        self.assertEqual(ctx2["cases"], cases_out.rstrip("\n"))
        self.assertIn("TC-ios-012-01", ctx2["cases"])

    def test_failed_read_writes_nothing(self):
        """diff, issue or scope read fails → exit 3, folder still empty."""
        nums = self._seed_pr(pr=77)
        # 1. Diff read fails
        d1 = os.path.join(self.dir, "fail-diff")
        os.makedirs(d1)
        self.patch_state(diffs={})
        p = self.fx("snapshot", "77", "--for", "qa", "--dir", d1, ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertEqual(os.listdir(d1), [])

        # 2. Issue read fails
        d2 = os.path.join(self.dir, "fail-issue")
        os.makedirs(d2)
        self.patch_state(diffs={"77": "diff --git a/a b/a\n+1\n"}, issue_get_fail=[nums["T1"]])
        p = self.fx("snapshot", "77", "--for", "qa", "--dir", d2, ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertEqual(os.listdir(d2), [])

        # 3. Scope read fails (broken qa-map)
        d3 = os.path.join(self.dir, "fail-scope")
        os.makedirs(d3)
        self.patch_state(issue_get_fail=[])
        self.write(".factory/qa-map.json", "{broken")
        p = self.fx("snapshot", "77", "--for", "qa", "--dir", d3, ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertEqual(os.listdir(d3), [])

        # 4. Product repo unreadable -> snapshot fails (exit 3, nothing written), while `fx cases` keeps its output
        os.remove(os.path.join(self.dir, ".factory", "qa-map.json"))
        d4 = os.path.join(self.dir, "fail-product")
        os.makedirs(d4)
        self.write(".factory/config.json", json.dumps({"platform": "ios", "product_repo": "acme/product"}))
        self.patch_state(
            files=[{"filename": TC_PATH, "status": "added", "patch": "+x"}],
            repos={"acme/app": {"files": {TC_PATH: TC_IOS}}, "acme/product": {"denied": True, "files": {}}},
        )
        p_cases = self.fx("cases", "--for-pr", "77")
        self.assertIn("(criteria unavailable:", p_cases.stdout)
        p = self.fx("snapshot", "77", "--for", "qa", "--dir", d4, ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertEqual(os.listdir(d4), [])

        # 5. Comment read fails when scope.failed is set -> exit 3, folder still empty
        d5 = os.path.join(self.dir, "fail-comments")
        os.makedirs(d5)
        self.write(".factory/config.json", json.dumps({"qa": {"required": True}}))
        self.write(".factory/qa-map.json", json.dumps(QA_MAP))
        st = self.st()
        st["issues"][str(nums["T1"])]["labels"].append("lane:standard")
        self.patch_state(
            issues=st["issues"],
            head="bbb22220000000",
            commits=[{"oid": "aaa11110000000", "messageHeadline": "first"},
                     {"oid": "bbb22220000000", "messageHeadline": "fix"}],
            statuses=[{"sha": "aaa11110000000", "context": "factory/qa", "state": "failure",
                       "description": "1 failed · cases#0"}],
            comments_fail=True,
            files=[{"filename": "scripts/fx", "patch": "@@ -10,2 +10,3 @@ def _next_stage(f):\n+    y"}],
        )
        p = self.fx("snapshot", "77", "--for", "qa", "--dir", d5, ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertEqual(os.listdir(d5), [])

    def test_push_during_snapshot_writes_nothing(self):
        """A push landing mid-snapshot causes exit 3 and writes nothing, for both review and qa."""
        self._seed_pr(pr=77)
        for role in ("review", "qa"):
            with self.subTest(role=role):
                d = os.path.join(self.dir, f"push-{role}")
                os.makedirs(d)
                self.patch_state(heads=["aaa11110000000", "bbb22220000000"])
                p = self.fx("snapshot", "77", "--for", role, "--dir", d, ok=None)
                self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                self.assertIn("push", p.stderr.lower())
                self.assertEqual(os.listdir(d), [])

    def test_failed_checks_from_prior_qa_report(self):
        """`failed_checks` parses real `fx qa-post` reports completely or returns null: handles \\r\\n in evidence,
        U+2028 in check names, a 5-column ❌ table in the summary, clipped comments, forged comments, and empty scope.failed."""
        nums = self._seed_pr(pr=77, head="aaa11110000000",
                             files=[{"filename": "scripts/fx", "patch": "@@ -10,2 +10,3 @@ def _next_stage(f):\n+    y"}])
        self.write(".factory/qa-map.json", json.dumps(QA_MAP))
        st = self.st()
        st["issues"][str(nums["T1"])]["labels"].append("lane:standard")
        self.patch_state(issues=st["issues"])

        def post_and_snapshot(tag, summary, checks, mutate_comment=None):
            self.patch_state(
                head="aaa11110000000",
                commits=[{"oid": "aaa11110000000", "messageHeadline": "first"}],
                statuses=[],
                issue_comments=[],
                reviews=[],
                threads=[],
            )
            sc = json.loads(self.fx("qa-scope", "77", "--json").stdout)
            self.write("qa.json", json.dumps({
                "summary": summary, "env": "local", "sha": "aaa11110000000",
                "scope": sc["id"], "checks": checks,
            }))
            p = self.fx("qa-post", "77", "qa.json", ok=None)
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            if mutate_comment:
                cur = self.st()
                for c in cur["issue_comments"]:
                    if c["issue"] == "77":
                        c["body"] = mutate_comment(c["body"])
                self.patch_state(issue_comments=cur["issue_comments"])
            self.patch_state(
                head="bbb22220000000",
                commits=[{"oid": "aaa11110000000", "messageHeadline": "first"},
                         {"oid": "bbb22220000000", "messageHeadline": "fix"}],
            )
            d = os.path.join(self.dir, f"fc-{tag}")
            self.fx("snapshot", "77", "--for", "qa", "--dir", d)
            return json.load(open(os.path.join(d, "qa77.context.json"), encoding="utf-8"))

        # 1. Normal report posted via fx qa-post -> exact names (case id kept)
        ctx = post_and_snapshot("normal", "Two failures.", [
            {"name": "Subscribe monthly", "kind": "e2e", "status": "fail", "case": "TC-ios-012-01", "evidence": "trace.zip"},
            {"name": "Invoice total", "kind": "acceptance", "status": "fail", "evidence": "test_inv"},
            {"name": "Smoke", "kind": "acceptance", "status": "pass", "evidence": "ok"},
        ])
        self.assertEqual(ctx["scope"]["failed"], "aaa11110000000")
        self.assertEqual(ctx["failed_checks"], ["[TC-ios-012-01] Subscribe monthly", "Invoice total"])

        # 2. Evidence of the first check contains \r\n (3 failed) -> all 3 returned
        ctx_crlf = post_and_snapshot("crlf", "CRLF evidence.", [
            {"name": "check 1", "kind": "e2e", "status": "fail", "evidence": "line1\r\nline2"},
            {"name": "check 2", "kind": "e2e", "status": "fail", "evidence": "ok"},
            {"name": "check 3", "kind": "e2e", "status": "fail", "evidence": "ok"},
        ])
        self.assertEqual(ctx_crlf["failed_checks"], ["check 1", "check 2", "check 3"])

        # 3. A check name contains U+2028 (2 failed) -> both returned
        ctx_ls = post_and_snapshot("u2028", "U+2028 in name.", [
            {"name": "one\u2028line", "kind": "e2e", "status": "fail", "evidence": "e1"},
            {"name": "two", "kind": "e2e", "status": "fail", "evidence": "e2"},
        ])
        self.assertEqual(ctx_ls["failed_checks"], ["one\u2028line", "two"])

        # 4. Summary holds a five-column table with a ❌ row (2 failed) -> ignores summary table, returns real 2
        fake_tbl = ("See summary:\n\n"
                    "| | Kind | Check | Task | Evidence |\n"
                    "|---|---|---|---|---|\n"
                    "| ❌ | e2e | login | T1 | fake |\n")
        ctx_tbl = post_and_snapshot("summary-tbl", fake_tbl, [
            {"name": "real 1", "kind": "acceptance", "status": "fail", "evidence": "e1"},
            {"name": "real 2", "kind": "acceptance", "status": "fail", "evidence": "e2"},
        ])
        self.assertEqual(ctx_tbl["failed_checks"], ["real 1", "real 2"])

        # 5. Clipped report (comment lost rows at size limit without a "more checks" row) -> null
        ctx_clip = post_and_snapshot(
            "clipped", "Clipped.",
            [{"name": "first fail", "kind": "e2e", "status": "fail", "evidence": "e1"},
             {"name": "second fail", "kind": "e2e", "status": "fail", "evidence": "e2"}],
            mutate_comment=lambda b: b[:b.index("second fail") - 10] + "…",
        )
        self.assertIsNone(ctx_clip["failed_checks"])

        # 6. Status description without `N failed` -> null
        self.patch_state(statuses=[{"sha": "aaa11110000000", "context": "factory/qa",
                                    "state": "failure", "description": "failed without counts"}])
        d_bad_desc = os.path.join(self.dir, "fc-bad-desc")
        self.fx("snapshot", "77", "--for", "qa", "--dir", d_bad_desc)
        self.assertIsNone(json.load(open(os.path.join(d_bad_desc, "qa77.context.json"), encoding="utf-8"))["failed_checks"])

        # 7. Forged comment from non-writer is ignored -> null
        self.patch_state(
            statuses=[{"sha": "aaa11110000000", "context": "factory/qa", "state": "failure",
                       "description": "0 passed, 1 failed, 0 manual · cases#0"}],
            issue_comments=[{
                "id": 502, "issue": "77", "author_association": "NONE",
                "body": ("<!-- fx-qa sha=aaa11110000000 -->\n"
                         "| | Kind | Check | Task | Evidence |\n"
                         "|---|---|---|---|---|\n"
                         "| ❌ | e2e | Forged | T1 | x |\n"),
            }],
        )
        d2 = os.path.join(self.dir, "fc-forged")
        self.fx("snapshot", "77", "--for", "qa", "--dir", d2)
        ctx2 = json.load(open(os.path.join(d2, "qa77.context.json"), encoding="utf-8"))
        self.assertIsNone(ctx2["failed_checks"])

        # 8. No failed commit in scope -> []
        self.patch_state(statuses=[], issue_comments=[])
        d4 = os.path.join(self.dir, "fc-empty")
        self.fx("snapshot", "77", "--for", "qa", "--dir", d4)
        ctx4 = json.load(open(os.path.join(d4, "qa77.context.json"), encoding="utf-8"))
        self.assertIsNone(ctx4["scope"]["failed"])
        self.assertEqual(ctx4["failed_checks"], [])

    def failed_qa(self, sha, names, ok=None, **kw):
        """Post a QA run on `sha` where `names` failed."""
        self.write("qa.json", json.dumps({"summary": "s", "env": "local", "sha": sha, "checks": [
            {"name": n, "kind": "e2e", "status": "fail", "evidence": "e"} for n in names]}))
        return self.fx("qa-post", "77", "qa.json", ok=ok)

    def qa_context(self):
        self.fx("snapshot", "77", "--for", "qa", "--dir", os.path.join(self.dir, "ctx"))
        return json.load(open(os.path.join(self.dir, "ctx", "qa77.context.json"), encoding="utf-8"))

    def test_failed_checks_from_a_qa_run_many_commits_back(self):
        first = "aaa11110000000"
        self._seed_pr(head=first)
        self.failed_qa(first, ["login", "pay"])
        later = [f"{i:02d}bb2222000000" for i in range(30)]
        self.patch_state(head=later[-1], commits=[{"oid": c, "messageHeadline": "x"} for c in [first, *later]])
        self.assertEqual(self.qa_context()["failed_checks"], ["login", "pay"])
        self.qa_pass(later[20])  # a newer pass: nothing to run again
        self.assertEqual(self.qa_context()["failed_checks"], [])

    def test_failed_check_names_are_not_cut(self):
        head = "aaa11110000000"
        self._seed_pr(head=head)
        long = ["start " + "x" * 200 + f" end {i}" for i in range(3)]
        self.failed_qa(head, long)
        self.patch_state(head="bbb22220000000", commits=[{"oid": c, "messageHeadline": "x"}
                                                         for c in (head, "bbb22220000000")])
        self.assertEqual(self.qa_context()["failed_checks"], long)
        body = [c["body"] for c in self.st()["issue_comments"] if "fx-qa sha=" in c["body"]][-1]
        self.assertLess(len(body), 65000)

    def test_failed_checks_of_a_run_whose_comment_was_refused_are_unknown(self):
        """Two runs on one commit, one failure each: the older report must not stand in for the second one."""
        head = "aaa11110000000"
        self._seed_pr(head=head)
        self.failed_qa(head, ["old failure"])
        s = self.st()
        for x in s["statuses"] + s["issue_comments"]:
            x["created_at"] = "2026-01-01T00:00:00Z"
        json.dump(s, open(self.state, "w"))
        self.patch_state(comment_post_fail=True)
        self.assertEqual(self.failed_qa(head, ["new failure"]).returncode, 3)
        self.patch_state(comment_post_fail=False, head="bbb22220000000",
                         commits=[{"oid": c, "messageHeadline": "x"} for c in (head, "bbb22220000000")])
        self.assertIsNone(self.qa_context()["failed_checks"])
        self.patch_state(head=head)
        self.failed_qa(head, ["new failure"])
        self.patch_state(head="bbb22220000000")
        self.assertEqual(self.qa_context()["failed_checks"], ["new failure"])

    def test_qa_snapshot_has_the_issues_a_pr_only_refers_to(self):
        for n in (5, 6, 8):
            self._plain(n)
        self.patch_state(diffs={"77": "+data"}, files=[{"filename": "src/a.py"}], pr_numbers=[9], closing=[6],
                         pr_body="## Tasks\n- Closes #6\n- Refs #5\n- Refs #9\n- Refs #6\n- Refs #404\n- Refs #410\n\nSee #8. xRefs #8\n",
                         deleted_issues=[410])
        got = self.qa_context()["issues"]  # 9 is a pull request, 404 doesn't exist, 410 was deleted
        self.assertEqual([(i["number"], i.get("refs_only", False)) for i in got], [(6, False), (5, True)])
        self.patch_state(issue_get_fail=[5])
        p = self.fx("snapshot", "77", "--for", "qa", "--dir", os.path.join(self.dir, "bad"), ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)

    def test_failed_checks_across_lanes_and_without_map(self):
        """Through real `fx qa-post` + next-commit snapshot: lane full, unlaned, and no qa-map list prior failed checks;
        a pass after a failure and no earlier QA give []; a status read failure exits 3 with nothing written."""
        nums = self._seed_pr(pr=77, head="aaa11110000000",
                             files=[{"filename": "scripts/fx", "patch": "@@ -10,2 +10,3 @@ def _next_stage(f):\n+    y"}])
        t1 = str(nums["T1"])
        qmap_path = os.path.join(self.dir, ".factory", "qa-map.json")
        fail_checks = [
            {"name": "Subscribe monthly", "kind": "e2e", "status": "fail", "case": "TC-ios-012-01", "evidence": "t.zip"},
            {"name": "Invoice total", "kind": "acceptance", "status": "fail", "evidence": "test_inv"},
            {"name": "Smoke", "kind": "acceptance", "status": "pass", "evidence": "ok"},
        ]

        def set_lane(lane):
            st = self.st()
            st["issues"][t1]["labels"] = [l for l in st["issues"][t1]["labels"] if not l.startswith("lane:")]
            if lane:
                st["issues"][t1]["labels"].append(f"lane:{lane}")
            self.patch_state(issues=st["issues"])

        def post_qa(sha, checks, with_map, expect_rc):
            self.patch_state(head=sha)
            payload = {"summary": "qa", "env": "local", "sha": sha, "checks": checks}
            if with_map:
                sc = json.loads(self.fx("qa-scope", "77", "--json").stdout)
                payload["scope"] = sc["id"]
            self.write("qa.json", json.dumps(payload))
            p = self.fx("qa-post", "77", "qa.json", ok=None)
            self.assertEqual(p.returncode, expect_rc, p.stdout + p.stderr)

        def snap(tag):
            d = os.path.join(self.dir, f"fc2-{tag}")
            self.fx("snapshot", "77", "--for", "qa", "--dir", d)
            return json.load(open(os.path.join(d, "qa77.context.json"), encoding="utf-8"))

        # 1. Lane full with qa-map -> lists failed names; scope stays lane full (scope.failed is None)
        self.write(".factory/qa-map.json", json.dumps(QA_MAP))
        set_lane("full")
        self.patch_state(commits=[{"oid": "aaa11110000000", "messageHeadline": "first"}],
                         statuses=[], issue_comments=[], reviews=[], threads=[])
        post_qa("aaa11110000000", fail_checks, with_map=True, expect_rc=1)
        self.patch_state(head="bbb22220000000",
                         commits=[{"oid": "aaa11110000000", "messageHeadline": "first"},
                                  {"oid": "bbb22220000000", "messageHeadline": "fix"}])
        want_scope = json.loads(self.fx("qa-scope", "77", "--json").stdout)
        ctx_full = snap("lane-full")
        self.assertEqual(ctx_full["scope"], want_scope)
        self.assertIsNone(ctx_full["scope"]["failed"])
        self.assertEqual(ctx_full["failed_checks"], ["[TC-ios-012-01] Subscribe monthly", "Invoice total"])

        # 2. Unlaned with qa-map -> lists failed names; scope equals fx qa-scope
        set_lane(None)
        want_unlaned = json.loads(self.fx("qa-scope", "77", "--json").stdout)
        ctx_unlaned = snap("unlaned")
        self.assertEqual(ctx_unlaned["scope"], want_unlaned)
        self.assertEqual(ctx_unlaned["failed_checks"], ["[TC-ios-012-01] Subscribe monthly", "Invoice total"])

        # 3. No qa-map -> lists failed names; scope is None
        os.remove(qmap_path)
        self.patch_state(commits=[{"oid": "aaa11110000000", "messageHeadline": "first"}],
                         statuses=[], issue_comments=[], reviews=[], threads=[])
        post_qa("aaa11110000000", fail_checks, with_map=False, expect_rc=1)
        self.patch_state(head="bbb22220000000",
                         commits=[{"oid": "aaa11110000000", "messageHeadline": "first"},
                                  {"oid": "bbb22220000000", "messageHeadline": "fix"}])
        ctx_nomap = snap("no-map")
        self.assertIsNone(ctx_nomap["scope"])
        self.assertEqual(ctx_nomap["failed_checks"], ["[TC-ios-012-01] Subscribe monthly", "Invoice total"])

        # 4. A pass after the failure gives [] (without map and with map)
        post_qa("bbb22220000000", [{"name": "Smoke", "kind": "acceptance", "status": "pass"}],
                with_map=False, expect_rc=0)
        self.patch_state(head="ccc33330000000",
                         commits=[{"oid": "aaa11110000000", "messageHeadline": "first"},
                                  {"oid": "bbb22220000000", "messageHeadline": "pass"},
                                  {"oid": "ccc33330000000", "messageHeadline": "next"}])
        self.assertEqual(snap("pass-after-nomap")["failed_checks"], [])
        self.write(".factory/qa-map.json", json.dumps(QA_MAP))
        self.assertEqual(snap("pass-after-map")["failed_checks"], [])

        # 5. No earlier QA gives [], with and without a map
        self.patch_state(statuses=[], issue_comments=[])
        self.assertEqual(snap("none-map")["failed_checks"], [])
        os.remove(qmap_path)
        self.assertEqual(snap("none-nomap")["failed_checks"], [])

        # 6. A status read that fails gives exit 3 and writes no files
        d_fail = os.path.join(self.dir, "fc2-status-fail")
        os.makedirs(d_fail)
        self.patch_state(status_fail=True)
        p = self.fx("snapshot", "77", "--for", "qa", "--dir", d_fail, ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertEqual(os.listdir(d_fail), [])

    def _run_failing_read_sweep(self, lane, with_map):
        """Post a real failing QA report on H1, advance to H2, then fail each GitHub read of `fx snapshot 77 --for qa`
        one at a time with HTTP 502: every failing run must either exit 3 with stderr + empty folder, or match the clean run."""
        nums = self._seed_pr(pr=77, head="aaa11110000000",
                             files=[{"filename": "scripts/fx", "patch": "@@ -10,2 +10,3 @@ def _next_stage(f):\n+    y"}])
        t1 = str(nums["T1"])
        st = self.st()
        st["issues"][t1]["labels"] = [l for l in st["issues"][t1]["labels"] if not l.startswith("lane:")]
        if lane:
            st["issues"][t1]["labels"].append(f"lane:{lane}")
        self.patch_state(issues=st["issues"], commits=[{"oid": "aaa11110000000", "messageHeadline": "first"}])
        payload = {
            "summary": "qa fail", "env": "local", "sha": "aaa11110000000",
            "checks": [
                {"name": "Subscribe monthly", "kind": "e2e", "status": "fail", "case": "TC-ios-012-01", "evidence": "t.zip"},
                {"name": "Smoke", "kind": "acceptance", "status": "pass", "evidence": "ok"},
            ],
        }
        if with_map:
            self.write(".factory/qa-map.json", json.dumps(QA_MAP))
            sc = json.loads(self.fx("qa-scope", "77", "--json").stdout)
            payload["scope"] = sc["id"]
        self.write("qa.json", json.dumps(payload))
        p_post = self.fx("qa-post", "77", "qa.json", ok=None)
        self.assertEqual(p_post.returncode, 1, p_post.stdout + p_post.stderr)
        self.patch_state(
            head="bbb22220000000",
            commits=[{"oid": "aaa11110000000", "messageHeadline": "first"},
                     {"oid": "bbb22220000000", "messageHeadline": "fix"}],
        )
        wrap = os.path.join(self.dir, "fail-one-gh.py")
        cnt = os.path.join(self.dir, "gh-calls.log")
        script = (
            f"#!{sys.executable}\n"
            "import os, sys\n"
            'log = os.environ["FX_SWEEP_LOG"]\n'
            'seen = open(log).read().splitlines() if os.path.exists(log) else []\n'
            'open(log, "a").write(" ".join(sys.argv[1:]) + "\\n")\n'
            'if len(seen) == int(os.environ["FX_SWEEP_FAIL"]):\n'
            '    sys.stderr.write("gh: Bad Gateway (HTTP 502)\\n")\n'
            "    sys.exit(1)\n"
            f"os.execv(sys.executable, [sys.executable, {FAKE!r}, *sys.argv[1:]])\n"
        )
        with open(wrap, "w", encoding="utf-8") as f:
            f.write(script)
        os.chmod(wrap, 0o755)

        def snap_once(fail_idx, name):
            if os.path.exists(cnt):
                os.remove(cnt)
            out = os.path.join(self.dir, name)
            os.makedirs(out, exist_ok=True)
            env = dict(os.environ, FX_GH=wrap, FAKE_GH_STATE=self.state,
                       FX_WRITE_DELAY="0", FX_CLOSE_WAIT="0",
                       XDG_CONFIG_HOME=os.path.join(self.dir, "xdg"),
                       FX_SWEEP_LOG=cnt, FX_SWEEP_FAIL=str(fail_idx))
            p = subprocess.run([sys.executable, FX, "snapshot", "77", "--for", "qa", "--dir", out],
                               cwd=self.dir, env=env, capture_output=True, text=True)
            got = {fn: open(os.path.join(out, fn), encoding="utf-8").read() for fn in sorted(os.listdir(out))}
            calls = open(cnt, encoding="utf-8").read().splitlines() if os.path.exists(cnt) else []
            return p, got, calls

        p_ref, ref, calls = snap_once(10**6, "sweep-ref")
        self.assertEqual(p_ref.returncode, 0, p_ref.stdout + p_ref.stderr)
        self.assertEqual(json.loads(ref["qa77.context.json"])["failed_checks"],
                         ["[TC-ios-012-01] Subscribe monthly"])
        for i, call in enumerate(calls):
            with self.subTest(i=i, call=call):
                p, got, _ = snap_once(i, f"sweep-{i}")
                if p.returncode == 0:
                    self.assertEqual(got, ref, f"silent partial snapshot on failed read #{i}: {call}")
                else:
                    self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                    self.assertTrue(p.stderr.strip(), f"empty stderr on failed read #{i}: {call}")
                    self.assertEqual(got, {}, f"files left after failed read #{i}: {call}")

    def test_sweep_failing_reads_no_map(self):
        """Failing any single GitHub read during qa snapshot (no qa-map) exits 3 with empty dir or matches clean run."""
        self._run_failing_read_sweep(lane=None, with_map=False)

    def test_sweep_failing_reads_lane_full(self):
        """Failing any single GitHub read during qa snapshot (lane full + qa-map) exits 3 with empty dir or matches clean run."""
        self._run_failing_read_sweep(lane="full", with_map=True)

    def test_sweep_failing_reads_lane_standard(self):
        """Failing any single GitHub read during qa snapshot (lane standard + qa-map) exits 3 with empty dir or matches clean run."""
        self._run_failing_read_sweep(lane="standard", with_map=True)

    def test_commits_second_page_fail_writes_nothing(self):
        """A PR with >100 commits whose second commits page fails with 502 exits 3 and writes no files."""
        self._seed_pr(pr=77, head="bbb22220000000")
        many = [{"oid": f"{i:014x}", "messageHeadline": f"c{i}"} for i in range(1, 104)]
        many.append({"oid": "aaa11110000000", "messageHeadline": "fail"})
        many.append({"oid": "bbb22220000000", "messageHeadline": "head"})
        self.patch_state(
            commits=many,
            commits_fail_page=2,
            statuses=[{"sha": "aaa11110000000", "context": "factory/qa", "state": "failure",
                       "description": "0 passed, 1 failed, 0 manual · cases#0"}],
        )
        out = os.path.join(self.dir, "page2-fail")
        os.makedirs(out)
        p = self.fx("snapshot", "77", "--for", "qa", "--dir", out, ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertEqual(os.listdir(out), [])

    def test_qa_skill_and_agent_offline_contract(self):
        """agents/qa.md and skills/qa/SKILL.md align with the offline brief, scope, failed_checks, fresh host snapshot
        and detached worktree check."""
        agent = open(os.path.join(ROOT, "agents", "qa.md"), encoding="utf-8").read()
        skill = open(os.path.join(ROOT, "skills", "qa", "SKILL.md"), encoding="utf-8").read()
        self.assertIn("working from a brief", agent)
        self.assertIn("never switch the checkout", agent)
        self.assertIn("scope.run", agent)
        self.assertIn("scope.groups", agent)
        self.assertIn("scope.id", agent)
        self.assertIn("scope.mode` is `radius`", agent)
        self.assertIn("`full` mode every group that applies runs", agent)
        self.assertIn("failed_checks", agent)
        self.assertNotIn("no qa-map", agent)
        self.assertNotIn("fx cases --for-pr", skill)
        step5 = skill.split("\n5. Merge", 1)[1].split("\n6. ", 1)[0]
        self.assertIn("after every QA agent has ended", step5)
        self.assertIn("FX snapshot <PR> --for qa --dir", step5)
        self.assertIn("never from a context file an agent was given", step5)
        self.assertIn("temporary worktree outside the checkout detached at `pr.head`", step5)
        self.assertIn("git rev-parse HEAD", step5)
        self.assertIn("remove the temporary worktree", step5)

    def test_non_utf8_diff_snapshot_and_briefs(self):
        """Non-UTF-8 PR diffs succeed in snapshot (review, qa) and brief (review, address, qa) with surrounding lines intact."""
        raw = b"diff --git a/a.txt b/a.txt\n+before\n+caf\xe9\n+after\n"
        nums = self._seed_pr(pr=77, diff={"b64": base64.b64encode(raw).decode("ascii")})
        for role in ("review", "qa"):
            d = os.path.join(self.dir, f"latin1-{role}")
            self.fx("snapshot", "77", "--for", role, "--dir", d)
            text = open(os.path.join(d, "pr77.diff"), encoding="utf-8").read()
            self.assertIn("+before\n", text)
            self.assertIn("+caf\ufffd\n", text)
            self.assertIn("+after\n", text)
        for role, extra in (("review", ("--lens", "risk")), ("address", ()), ("qa", ())):
            wt = os.path.join(self.dir, f"wt-{role}")
            p = self.fx("brief", str(nums["T1"]), "--role", role, "--pr", "77", "--cd", wt, *extra)
            self.assertTrue(os.path.isfile(p.stdout.strip()))
            text = open(os.path.join(wt, ".factory", "runs", "briefs", "pr77.diff"), encoding="utf-8").read()
            self.assertIn("+before\n", text)
            self.assertIn("+caf\ufffd\n", text)
            self.assertIn("+after\n", text)

    def test_qa_brief_is_offline(self):
        """`fx brief N --role qa --pr 77 --cd W` names the three files under `W/.factory/runs/briefs/` and contains
        neither `gh pr` nor `fx cases`; its rules say to compare `git rev-parse HEAD` with the head."""
        nums = self._seed_pr(pr=77, files=[{"filename": "db/001.sql", "status": "added", "patch": "+create"}])
        self.write(".factory/config.json", json.dumps({
            "platform": "ios",
            "qa": {
                "host_only_checks": [
                    {"name": "db-migrations", "run": "make db", "why": "needs local postgres", "paths": ["db/**"]},
                    {"name": "ios-sim", "run": "make ios", "why": "needs simulator", "paths": ["ios/**"]},
                ]
            }
        }))
        self.patch_state(repos={"acme/app": {"files": {UC_PATH: UC12, TC_PATH: TC_IOS}}})
        wt = os.path.realpath(os.path.join(self.dir, "W"))
        p = self.fx("brief", str(nums["T1"]), "--role", "qa", "--pr", "77", "--cd", wt)
        body = open(p.stdout.strip(), encoding="utf-8").read()
        brief_dir = os.path.join(wt, ".factory", "runs", "briefs")
        for name in ("pr77.diff", "pr77.json", "qa77.context.json"):
            full = os.path.join(brief_dir, name)
            self.assertIn(full, body)
            self.assertTrue(os.path.isfile(full), full)
        self.assertNotIn("gh pr", body)
        self.assertNotIn("fx cases", body)
        self.assertIn("git rev-parse HEAD", body)
        self.assertIn("skip `git fetch`", body)
        self.assertIn("db-migrations", body)
        self.assertNotIn("ios-sim", body)


class HostCheckTest(FxBase):
    """Host-only QA checks: glob matching on changed paths and refusal in `fx qa-post`."""
    git = SidecarSourceTest.git
    origin = SidecarSourceTest.origin

    DB = {"name": "db-migrations", "run": "make db", "why": "needs local postgres", "paths": ["db/**"]}
    IOS = {"name": "ios-sim", "run": "make ios", "why": "needs simulator"}

    def module(self):
        loader = importlib.machinery.SourceFileLoader("fx_host_check_test_mod", FX)
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(mod)
        mod._factory_dir.append(os.path.join(self.dir, ".factory"))
        mod._default_ref[:] = [None]
        env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": os.path.join(self.dir, "xdg")})
        env.start()
        self.addCleanup(env.stop)
        return mod

    def test_host_checks_match_paths(self):
        """no `paths` → applies; `["db/**"]` applies only when a changed file matches."""
        self.write(".factory/config.json", json.dumps({"qa": {"host_only_checks": [self.IOS, self.DB]}}))
        mod = self.module()
        self.assertEqual([c["name"] for c in mod.host_checks([])], ["ios-sim"])
        self.assertEqual([c["name"] for c in mod.host_checks(["src/app.py"])], ["ios-sim"])
        self.assertEqual([c["name"] for c in mod.host_checks(["db/001.sql"])], ["ios-sim", "db-migrations"])
        self.assertEqual([c["name"] for c in mod.host_checks(["src/a.py", "db/sub/002.sql"])],
                         ["ios-sim", "db-migrations"])
        self.assertEqual(mod.missing_host_checks([{"name": "ios-sim", "status": "pass"},
                                                  {"name": "db-migrations", "status": "skip"}],
                                                 ["db/001.sql"]), ["db-migrations"])
        self.assertEqual(mod.missing_host_checks([{"name": "ios-sim", "status": "pass"},
                                                  {"name": "db-migrations", "status": "fail"}],
                                                 ["db/001.sql"]), [])

    def test_qa_post_needs_host_checks(self):
        """missing → exit 3, names it, nothing posted; `skip` does not count; `pass` posts."""
        self.write(".factory/config.json", json.dumps({"qa": {"host_only_checks": [self.IOS, self.DB]}}))
        self.origin()
        # A PR trying to drop host-only checks in the working tree must not bypass the merged config
        self.write(".factory/config.json", json.dumps({"qa": {"host_only_checks": []}}))
        self.patch_state(
            head="fff0000aaa1111",
            files=[{"filename": "db/001.sql", "status": "added"}],
        )

        def post(checks):
            self.write("qa.json", json.dumps({
                "summary": "s", "env": "local", "sha": "fff0000aaa1111", "checks": checks
            }))
            return self.fx("qa-post", "77", "qa.json", ok=None)

        # Missing both -> exit 3, names both, nothing posted
        p = post([{"name": "unit", "status": "pass"}])
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("ios-sim", p.stderr)
        self.assertIn("db-migrations", p.stderr)
        self.assertEqual(self.st()["statuses"], [])
        self.assertEqual(self.st().get("issue_comments", []), [])

        # `skip` does not count -> exit 3, names db-migrations, nothing posted
        p = post([{"name": "ios-sim", "status": "pass"}, {"name": "db-migrations", "status": "skip"}])
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("db-migrations", p.stderr)
        self.assertNotIn("ios-sim", p.stderr)
        self.assertEqual(self.st()["statuses"], [])
        self.assertEqual(self.st().get("issue_comments", []), [])

        # Both pass -> exit 0, posts comment and status
        p = post([{"name": "ios-sim", "status": "pass"}, {"name": "db-migrations", "status": "pass"}])
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(len(self.st()["statuses"]), 1)
        self.assertEqual(self.st()["statuses"][0]["state"], "success")
        self.assertEqual(len(self.st().get("issue_comments", [])), 1)

        # No host-only checks configured -> no extra pulls/files GitHub call
        self.write(".factory/config.json", json.dumps({"qa": {"required": True}}))
        self.git("add", ".factory/config.json")
        self.git("commit", "-qm", "clear host checks")
        self.git("push", "-q", "origin", "HEAD:refs/heads/main")
        self.patch_state(calls=[], statuses=[], issue_comments=[])
        p = post([{"name": "unit", "status": "pass"}])
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertFalse(any("pulls/77/files" in " ".join(c) for c in self.st()["calls"]),
                         self.st()["calls"])

    def test_pr_files_cap_applies_all_host_checks(self):
        """At PR_FILES_CAP (3000 files), every configured host-only check applies in both snapshot and qa-post."""
        self.write(".factory/config.json", json.dumps({"qa": {"host_only_checks": [self.DB]}}))
        self.origin()
        many = [{"filename": f"src/f{i}.py", "status": "added"} for i in range(3000)]
        for row in many:
            self.write(row["filename"], "x = 1\n")
        self.git("add", "src")
        self.git("commit", "-qm", "large feature")
        self.git("push", "-q", "origin", "HEAD:refs/pull/77/head")
        head = self.git("rev-parse", "HEAD").stdout.strip()
        self.patch_state(
            pr_numbers=[77],
            diffs={"77": "diff --git a/src/f0.py b/src/f0.py\n+x = 1\n"},
            pr_heads={"77": "feat/77"},
            head=head,
            files=many,
            closing=[],
        )
        snap_dir = os.path.join(self.dir, "snap-cap")
        self.fx("snapshot", "77", "--for", "qa", "--dir", snap_dir,
                env={"GIT_ALLOW_PROTOCOL": "file", "GH_REPO": None})
        ctx = json.load(open(os.path.join(snap_dir, "qa77.context.json"), encoding="utf-8"))
        self.assertEqual([c["name"] for c in ctx["host_only_checks"]], ["db-migrations"])

        self.write("qa.json", json.dumps({
            "summary": "s", "env": "local", "sha": head,
            "checks": [{"name": "unit", "status": "pass"}],
        }))
        p = self.fx("qa-post", "77", "qa.json", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("db-migrations", p.stderr)
        self.assertEqual(self.st()["statuses"], [])

        self.write("qa.json", json.dumps({
            "summary": "s", "env": "local", "sha": head,
            "checks": [{"name": "db-migrations", "status": "pass"}],
        }))
        p = self.fx("qa-post", "77", "qa.json", ok=None)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(len(self.st()["statuses"]), 1)

    def test_scope_ran_nothing_excludes_host_checks(self):
        """With a qa-map, host-only pass/fail checks do not satisfy 'scope ran nothing'."""
        self.write(".factory/config.json", json.dumps({"qa": {"host_only_checks": [self.IOS]}}))
        self.write(".factory/qa-map.json", json.dumps(QA_MAP))
        self.origin()
        self.patch_state(
            head="fff0000aaa1111",
            files=[{"filename": "src/a.py", "status": "modified", "patch": "+x"}],
        )
        sc = json.loads(self.fx("qa-scope", "77", "--json").stdout)
        self.assertEqual(sc["mode"], "full")

        # e2e skip + passing host-only check -> exit 3, nothing posted
        self.write("qa.json", json.dumps({
            "summary": "s", "env": "local", "sha": "fff0000aaa1111", "scope": sc["id"],
            "checks": [
                {"name": "e2e", "status": "skip"},
                {"name": "ios-sim", "status": "pass"},
            ],
        }))
        p = self.fx("qa-post", "77", "qa.json", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("ran nothing", p.stderr)
        self.assertEqual(self.st()["statuses"], [])
        self.assertEqual(self.st().get("issue_comments", []), [])

        # Same plus one ordinary passing check -> exit 0, posted
        self.write("qa.json", json.dumps({
            "summary": "s", "env": "local", "sha": "fff0000aaa1111", "scope": sc["id"],
            "checks": [
                {"name": "e2e", "status": "skip"},
                {"name": "ios-sim", "status": "pass"},
                {"name": "unit", "status": "pass"},
            ],
        }))
        p = self.fx("qa-post", "77", "qa.json", ok=None)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(len(self.st()["statuses"]), 1)
        self.assertEqual(len(self.st().get("issue_comments", [])), 1)


class DraftTest(FxBase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_fx_module("fx_draft_test_mod")

    def clean_draft(self, **fields):
        self.patch_state(**{"draft": True, "files": [{"filename": "docs/notes.md"}], **fields})

    def pr(self, *flags, **kwargs):
        return self.fx("pr", "--refs", "12", *flags, **kwargs)

    def ready_calls(self):
        return [c for c in self.st()["calls"] if c[:2] == ["pr", "ready"]]

    def test_draft_stage_order(self):
        """A draft clears review, address, verify, mergeability, conflicts, CI, QA, cases and pending checks in order."""
        info = dict(NextTest.BASE_INFO, isDraft=True)
        facts = dict(info=dict(info, mergeable="UNKNOWN"), docs_only=False, reviewed=False, unreviewed=["abc"],
                     unresolved=1, bad=["CI"], qa=None, pending=["other"])
        cases = ["catalog needs attention"]
        for stage, remaining in (
            ("review", {"reviewed": True}), ("address", {"unresolved": 0}), ("verify", {"unreviewed": []}),
            ("wait", {"info": dict(info, mergeable="CONFLICTING")}), ("resolve-conflicts", {"info": info}),
            ("fix-ci", {"bad": []}), ("qa", {"qa": "success"}), ("cases", {})):
            with self.subTest(stage=stage):
                self.assertEqual(self.mod.next_stage(facts, cases, True, None)[0], stage)
                facts.update(remaining)
        self.assertEqual(self.mod.next_stage(facts, [], True, None), ("wait", "pending checks: other"))
        self.assertEqual(self.mod.next_stage(dict(facts, pending=[]), [], True, None), ("ready-pr", "PR is a draft"))

    def test_draft_gate_and_merge(self):
        """Gate and merge refuse a clean draft and next says ready-pr."""
        self.clean_draft()
        p = self.fx("gate", "77", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("PR is a draft → next: ready-pr", p.stdout)
        self.assertIn("ready-pr — PR is a draft", self.fx("next", "77").stdout)
        p = self.fx("merge", "77", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("PR is a draft", p.stdout)
        self.assertEqual(self.st()["merged"], [])

    def test_qa_carry_on_a_draft(self):
        """A clean merge from base can carry QA while the PR is still a draft."""
        self.patch_state(draft=True, files=[{"filename": "api/x.py"}],
                         reviews=[{"body": "<!-- fx-review sha=fff0000aaa1111 -->"}],
                         statuses=[{"context": "factory/qa", "state": "success", "sha": "fff0000aaa1111",
                                    "description": "1 passed"}])
        self.report("fff0000aaa1111")
        QaCarryTest.merged_head(self)
        self.assertIn("qa-carry —", self.fx("next", "77").stdout)
        self.assertIn("carried QA", self.fx("qa-carry", "77").stdout)
        self.assertIn("ready-pr —", self.fx("next", "77").stdout)
        self.assertTrue(self.st()["draft"])

    QA, MERGE, BASE_C = QaCarryTest.QA, QaCarryTest.MERGE, QaCarryTest.BASE_C

    def test_pr_draft_setting_and_overrides(self):
        """PR drafts only with the setting or --draft, --ready overrides the setting, and both flags are a usage error."""
        self.patch_state()
        for enabled, flags, draft in ((False, (), False), (False, ("--draft",), True),
                                      (True, (), True), (True, ("--ready",), False)):
            with self.subTest(enabled=enabled, flags=flags):
                self.write(".factory/config.json", json.dumps({"ci": {"draft_until_qa_pass": enabled}}))
                self.pr(*flags)
                self.assertEqual(self.st().get("draft", False), draft)
                self.assertEqual("--draft" in [c for c in self.st()["calls"] if c[:2] == ["pr", "create"]][-1], draft)
        before = self.st()["calls"]
        p = self.pr("--draft", "--ready", ok=None)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertEqual(self.st()["calls"], before)

    def test_pr_draft_refused_by_plan(self):
        """Draft support refused by GitHub retries once as a normal PR and prints a note."""
        self.patch_state(no_drafts=True)
        p = self.pr("--draft")
        self.assertIn("pull/77", p.stdout)
        self.assertIn("draft pull requests are not supported in this repository", p.stderr.lower())
        attempts = [c for c in self.st()["calls"] if c[:2] == ["pr", "create"]]
        self.assertEqual(["--draft" in c for c in attempts], [True, False])
        self.assertFalse(self.st().get("draft", False))

    def test_pr_other_error_does_not_retry(self):
        """An unrelated PR creation failure keeps the original error and sends one create."""
        self.patch_state(pr_create_error="A different error")
        p = self.pr("--draft", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("A different error", p.stderr)
        self.assertEqual(sum(c[:2] == ["pr", "create"] for c in self.st()["calls"]), 1)

    def test_explicit_draft_and_ready_on_an_existing_pr(self):
        self.patch_state(pr_create_exists=True, pr_heads={"77": "feat"}, draft=False)
        self.pr("--draft")
        self.assertTrue(self.st()["draft"])
        self.assertEqual(self.ready_calls(), [["pr", "ready", "77", "--undo"]])
        self.patch_state(calls=[])
        self.assertIn("fx ready-pr 77", self.pr("--ready").stdout)
        self.assertTrue(self.st()["draft"])
        self.assertFalse(self.ready_calls())

    def test_pr_update_keeps_draft_state(self):
        """An existing PR is refreshed from either attempt; only an explicit --draft can change its state."""
        for draft, no_drafts, flag, attempts in ((True, False, "--ready", [False]),
                                                (False, False, "--draft", [True]),
                                                (True, True, "--draft", [True, False])):
            with self.subTest(draft=draft, no_drafts=no_drafts):
                self.patch_state(pr_create_exists=True, pr_heads={"77": "feat"},
                                 draft=draft, no_drafts=no_drafts, calls=[])
                self.assertIn("updated", self.pr(flag).stdout)
                self.assertTrue(self.st()["draft"])
                creates = [c for c in self.st()["calls"] if c[:2] == ["pr", "create"]]
                self.assertEqual(["--draft" in c for c in creates], attempts)
                self.assertEqual(self.ready_calls(), [] if draft else [["pr", "ready", "77", "--undo"]])

    def test_ready_pr_refuses_with_stage(self):
        """A draft with more gate reasons, pending checks, or unknown mergeability stays draft without a write."""
        for extra, stage in (({"files": [{"filename": "src/main.py"}]}, "review"),
                             ({"checks": [{"name": "CI", "bucket": "pending"}]}, "wait"),
                             ({"mergeable": "UNKNOWN"}, "wait")):
            with self.subTest(stage=stage, extra=extra):
                self.clean_draft(checks=[], mergeable="MERGEABLE")
                self.patch_state(**extra)
                next_line = self.fx("next", "77").stdout
                self.assertIn(f": {stage} —", next_line)
                p = self.fx("ready-pr", "77", ok=None)
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertEqual(p.stdout, next_line)
                self.assertEqual(self.ready_calls(), [])
                self.assertEqual(self.st()["statuses"], [])

    def test_ready_pr_clean_and_already_ready(self):
        """One ready call marks a clean draft ready, with CI guidance; an already-ready PR needs no write."""
        self.clean_draft()
        p = self.fx("ready-pr", "77")
        self.assertEqual(len(p.stdout.splitlines()), 1)
        self.assertIn("CI starts now", p.stdout)
        self.assertIn("fx next 77", p.stdout)
        self.assertIn("2 minutes", p.stdout)
        self.assertFalse(self.st()["draft"])
        self.assertIn("already ready", self.fx("ready-pr", "77").stdout)
        self.assertEqual(self.ready_calls(), [["pr", "ready", "77"]])

    def test_ready_pr_respects_lane_budget(self):
        """A clean draft over its lane budget stays draft until the owner decides."""
        self._plain(12, labels=["factory", "task", "lane:quick"])
        status = self.mod.new_status(lane="quick")
        status["rounds"]["review"] = 3
        self.clean_draft(closing=[12], issue_comments=[{"id": 501, "issue": "12",
                                                       "body": f"<!-- fx:status {json.dumps(status)} -->"}])
        self.assertIn("PR is a draft → next: ask-owner", self.fx("gate", "77", ok=None).stdout)
        next_line = self.fx("next", "77").stdout
        self.assertIn("ask-owner — budget:", next_line)
        p = self.fx("ready-pr", "77", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertEqual(p.stdout, next_line)
        self.assertEqual(self.ready_calls(), [])
        self.assertTrue(self.st()["draft"])

    def test_ready_pr_stops_when_the_linked_issues_cannot_be_read(self):
        """The budget lives on the linked issues: unread links must not look like a PR without a lane (#140)."""
        self.clean_draft(closing_fail=True)
        p = self.fx("next", "77")
        self.assertIn("lane: not read (cannot read PR #77 links", p.stdout)
        p = self.fx("ready-pr", "77", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("cannot read PR #77 links", p.stderr)
        self.assertEqual(self.ready_calls(), [])
        self.assertTrue(self.st()["draft"])
        self._plain(12, labels=["factory", "lane:quick"])
        self.patch_state(closing_fail=False, closing=[12], comments_fail=True)  # the lane's own status comment
        p = self.fx("ready-pr", "77", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertEqual(self.ready_calls(), [])

    def test_ready_pr_undo(self):
        """Undo invokes gh pr ready --undo and succeeds even for a PR already in draft."""
        self.clean_draft()
        self.fx("ready-pr", "77", "--undo")
        self.assertTrue(self.st()["draft"])
        self.assertEqual(self.ready_calls(), [["pr", "ready", "77", "--undo"]])

    def test_ready_pr_closed(self):
        """A closed PR refuses either operation and sends no write."""
        self.clean_draft(pr_state="CLOSED")
        for flags in ((), ("--undo",)):
            p = self.fx("ready-pr", "77", *flags, ok=None)
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertIn("PR is CLOSED", p.stdout)
        self.assertEqual(self.ready_calls(), [])

    def test_commit_list_second_page_unreadable(self):
        """Gate, next and merge fail closed on page two of 101 commits; board sync puts the card In Review."""
        self.board()
        self._plain(12, labels=["factory", "task"])
        commits = [{"oid": f"{i:014x}", "messageHeadline": "Merge main"} for i in range(1, 102)]
        commits[-1]["messageHeadline"] = "unreviewed feature"
        self.patch_state(issue_prs={"12": [{"number": 77, "state": "OPEN", "isDraft": False}]},
                         closing=[12], files=[{"filename": "src/main.py"}],
                         commits=commits, head=commits[-1]["oid"], commits_fail_page=2,
                         reviews=[{"body": f"<!-- fx-review sha={commits[0]['oid']} -->"}],
                         statuses=[{"context": "factory/qa", "state": "success", "sha": commits[-1]["oid"]}])
        for cmd, code, line in (("gate", 1, "gate #77: BLOCKED"), ("next", 0, "next #77: wait"),
                                ("merge", 1, "merge refused #77")):
            with self.subTest(cmd=cmd):
                p = self.fx(cmd, "77", ok=None)
                self.assertEqual(p.returncode, code, p.stdout + p.stderr)
                self.assertIn(line, p.stdout)
                self.assertNotIn("PASS", p.stdout)
                self.assertIn("cannot read the PR's commit list:", p.stdout)
                self.assertIn("/commits", p.stdout)
                self.assertIn("— try again", p.stdout)
        self.assertEqual(self.st()["merged"], [])
        self.fx("sync", "12")
        self.assertEqual(self._plain_lane(12), "In Review")

    def reviewed_commit_history(self, count, reviewed):
        self.board()
        self._plain(12, labels=["factory", "task"])
        commits = [{"oid": f"{i:040x}", "messageHeadline": "Merge main" if i <= 250 else "unreviewed feature"}
                   for i in range(1, count + 1)]
        commits[reviewed - 1]["messageHeadline"] = "reviewed feature"
        head = commits[-1]["oid"]
        self.patch_state(closing=[12], commits=commits, head=head, files=[{"filename": "src/main.py"}],
                         issue_prs={"12": [{"number": 77, "state": "OPEN", "isDraft": False}]},
                         reviews=[{"body": f"<!-- fx-review sha={commits[reviewed - 1]['oid']} -->"}],
                         statuses=[{"context": "factory/qa", "state": "success", "sha": head}])
        return commits

    def assert_commit_list_refusal(self, stage, reason, retry):
        for cmd, code, line in (("gate", 1, "gate #77: BLOCKED"), ("next", 0, f"next #77: {stage}"),
                                ("merge", 1, "merge refused #77")):
            with self.subTest(cmd=cmd):
                p = self.fx(cmd, "77", ok=None)
                self.assertEqual(p.returncode, code, p.stdout + p.stderr)
                self.assertIn(line, p.stdout)
                self.assertIn(reason, p.stdout)
                self.assertEqual("try again" in p.stdout, retry, p.stdout)
        with self.subTest(board=True):
            self.fx("sync", "12")
            self.assertEqual(self._plain_lane(12), "In Review")
        self.assertEqual(self.st()["merged"], [])

    def test_commit_list_cap_hides_unreviewed_code(self):
        """Ten unreviewed commits beyond the 250-commit cap block gate and merge and keep sync going."""
        self.reviewed_commit_history(260, 240)
        self.assert_commit_list_refusal("ask-owner", "GitHub's 250-commit limit", retry=False)

    def test_commit_list_at_cap_with_head_is_unproven(self):
        """Even with the head present, a response of exactly 250 needs the owner to squash or split the PR."""
        self.reviewed_commit_history(250, 240)
        self.assert_commit_list_refusal("ask-owner", "squash the branch or split the PR", retry=False)

    def test_empty_second_commit_page_waits(self):
        """An empty second page that omits the head makes next wait and lets board sync finish."""
        commits = self.reviewed_commit_history(101, 100)
        self.patch_state(commits=commits[:100])
        self.assert_commit_list_refusal("wait", "doesn't contain the PR's head yet", retry=True)
        self.assertTrue(any("/pulls/77/commits?per_page=100&page=2" in c[1]
                            for c in self.st()["calls"] if c[0] == "api"))

    def test_docs_only_ignores_commit_read_error(self):
        """A docs-only PR with a review marker keeps its gate, merge, next and board behavior during an outage."""
        self.reviewed_commit_history(101, 100)
        self.patch_state(files=[{"filename": "docs/notes.md"}], commits_fail_page=2)
        self.assertIn("gate #77: PASS", self.fx("gate", "77", "--no-status").stdout)
        self.assertIn("next #77: merge — gate clear", self.fx("next", "77").stdout)
        self.fx("sync", "12")
        self.assertEqual(self._plain_lane(12), "QA")
        self.assertIn("merged #77", self.fx("merge", "77").stdout)


class CiReadyTest(FxBase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_fx_module("fx_ci_ready_test_mod")

    def set_ci(self, **fields):
        self.write(".factory/config.json", '{"ci":{"draft_until_qa_pass":true}}')
        self.patch_state(files=[{"filename": "docs/notes.md"}], **fields)

    def skipped(self, workflow="CI", **fields):
        return {"name": "tests", "bucket": "skipping", "workflow": workflow, "event": "pull_request", **fields}

    def workflow_run(self, **fields):
        return {"name": "CI", "event": "pull_request", "id": 2, "workflow_id": 1,
                "created_at": "1970-01-01T00:16:50Z", "status": "completed", "conclusion": "success", **fields}

    def ci(self, checks, runs=(), now=1600, ready_at=1000):
        return self.mod.ci_after_ready(checks, runs, ready_at, now)

    def test_recorded_workflow_with_ready_for_review(self):
        """Recorded PR 1 waits at 5 s, 30 s and 3 min; its completed new run clears CI."""
        t = 1798647122  # 2026-12-30T16:12:02Z
        old = self.workflow_run(id=52788622068, workflow_id=474578615, created_at="2026-12-30T16:11:05Z")
        new = dict(old, id=52788804957, created_at="2026-12-30T16:12:05Z")
        skipped = self.skipped(startedAt="2026-12-30T16:11:06Z")
        early = [{"name": name, "bucket": "pending", "event": "pull_request", "workflow": "CI"}
                 for name in ("lint", "tests (a)", "tests (b)")]
        for offset in (5, 30, 180):
            with self.subTest(offset=offset):
                queued = dict(new, status="queued", conclusion=None)
                self.assertEqual(self.ci(early + [skipped], [queued, old], t + offset, t)[0], "wait")
        finished = [dict(c, bucket="pass") for c in early]
        finished.append(dict(skipped, link="https://github.com/acme/app/actions/runs/52788622068/job/163395751377"))
        self.assertIsNone(self.ci(finished, [new, old], t + 1200, t))

    def test_recorded_workflow_without_ready_for_review(self):
        """Recorded PR 2 blocks after 10 minutes, even with late lint or a rerun of the draft's workflow."""
        t = 1798647123  # 2026-12-30T16:12:03Z
        old = self.workflow_run(id=52788630872, workflow_id=474578615, created_at="2026-12-30T16:11:08Z")
        skipped = self.skipped(startedAt="2026-12-30T16:11:09Z")
        lint = {"name": "lint", "bucket": "pending", "event": "pull_request", "workflow": "CI"}
        for offset in (5, 30, 180):
            with self.subTest(offset=offset):
                self.assertEqual(self.ci([lint, skipped], [old], t + offset, t)[0], "wait")
        self.assertEqual(self.ci([skipped], [old], t + 600, t)[0], "blocked")
        link = "https://github.com/acme/app/actions/runs/52788630872/job/"
        finished = [dict(lint, bucket="pass", startedAt="2026-12-30T16:31:55Z", link=link + "163395777965"),
                    dict(skipped, link=link + "163395780680")]
        self.assertEqual(self.ci(finished, [old], t + 1200, t)[0], "blocked")
        rerun = [dict(finished[0], startedAt="2026-12-30T16:33:07Z", link=link + "163409555333"),
                 dict(finished[1], event=None, startedAt="2026-12-30T16:33:00Z", link=link + "163409558491")]
        self.assertEqual(self.ci(rerun, [dict(old, run_started_at="2026-12-30T16:32:57Z", run_attempt=2)],
                                 t + 1300, t)[0], "blocked")

    def test_settle_window(self):
        """No event clears CI, a future event or the first 90 seconds waits, and no checks at 90 seconds clears CI."""
        self.assertIsNone(self.ci([self.skipped()], ready_at=None))
        for now in (999, 1089):
            self.assertEqual(self.ci([], now=now)[0], "wait")
        self.assertIsNone(self.ci([], now=1090))

    def test_old_run_and_light_job(self):
        """An old run waits until 10 minutes, and a passed light job can't hide a skipped matrix job."""
        checks = [{"name": "lint", "bucket": "pass", "workflow": "CI"}, self.skipped()]
        old = self.workflow_run(created_at="1970-01-01T00:15:00Z")
        self.assertEqual(self.ci(checks, [old], now=1200)[0], "wait")
        state, reason = self.ci(checks, [old])
        self.assertEqual(state, "blocked")
        self.assertIn("CI", reason)
        self.assertIn("ready_for_review", reason)

    def test_newest_matching_run_decides(self):
        """A run created at or after T counts; the newest can wait indefinitely or block with its conclusion."""
        checks = [self.skipped()]
        good = self.workflow_run(created_at="1970-01-01T00:16:40Z")
        for result in ("success", "skipped", "neutral"):
            with self.subTest(result=result):
                self.assertIsNone(self.ci(checks, [dict(good, conclusion=result)]))
        self.assertIsNone(self.ci(checks, [self.workflow_run()]))
        self.assertEqual(self.ci(checks, [self.workflow_run(id=3, status="queued", conclusion=None), good], now=5000)[0],
                         "wait")
        for conclusion in ("cancelled", None):
            with self.subTest(conclusion=conclusion):
                state, reason = self.ci(checks, [good, self.workflow_run(id=3, conclusion=conclusion)])
                self.assertEqual(state, "blocked")
                self.assertIn(str(conclusion or "no conclusion"), reason)
        self.assertEqual(self.ci(checks, [self.workflow_run(conclusion="action_required")]),
                         ("approval", "approve the workflow run for CI on GitHub"))

    def test_overlapping_runs_wait_and_choose_latest_non_skipped(self):
        """An overlapping run must finish, and a skipped run cannot replace a non-skipped verdict."""
        older = self.workflow_run(id=1, created_at="1970-01-01T00:16:40Z")
        newer = self.workflow_run(id=2, conclusion="skipped")
        for first, second, expected, reason in (
                (dict(older, status="in_progress", conclusion=None), newer, "wait", "waiting for CI to finish"),
                (dict(older, conclusion="failure"), newer, "blocked", "ended with failure"),
                (dict(older, conclusion="cancelled"), newer, "blocked", "ended with cancelled"),
                (older, newer, None, None),
                (dict(older, conclusion="failure"), dict(newer, conclusion="success"), None, None),
                (dict(older, conclusion="skipped"), newer, None, None)):
            with self.subTest(older=first["conclusion"], newer=second["conclusion"]):
                result = self.ci([self.skipped()], [second, first])
                if expected is None:
                    self.assertIsNone(result)
                else:
                    self.assertEqual(result[0] if result else None, expected, result)
                    self.assertIn(reason, result[1])

    def test_unreadable_run_times_are_treated_as_old(self):
        """Missing or garbage created_at proves no new run."""
        missing = self.workflow_run()
        del missing["created_at"]
        for run in (missing, self.workflow_run(created_at="garbage")):
            self.assertEqual(self.ci([self.skipped()], [run])[0], "blocked")

    def test_only_uncovered_workflows_block(self):
        """Each workflow needs its own run, including workflows with identical names when the links identify them."""
        state, reason = self.ci([self.skipped("Alpha"), self.skipped("Beta")],
                                [self.workflow_run(name="Alpha")])
        self.assertEqual(state, "blocked")
        self.assertIn("Beta", reason)
        self.assertNotIn("Alpha", reason)
        prefix = "https://github.com/acme/app/actions/runs/"
        checks = [self.skipped(link=prefix + "20/job/100"), self.skipped(link=prefix + "30/job/100")]
        old_runs = [self.workflow_run(id=i, workflow_id=i, created_at="1970-01-01T00:15:00Z") for i in (20, 30)]
        new = self.workflow_run(id=21, workflow_id=20)
        self.assertIsNone(self.ci(checks[:1], old_runs + [new]))
        self.assertEqual(self.ci(checks, old_runs + [new])[0], "blocked")
        self.assertIsNone(self.ci(checks, old_runs + [new, self.workflow_run(id=31, workflow_id=30)]))
        self.assertIsNone(self.ci([self.skipped(link=prefix + "999/job/100")], [new]))

    def test_event_matching_and_unrelated_checks(self):
        """Only matching PR events count, while non-PR skips, other apps and checks without skips clear CI."""
        for event in ("push", "workflow_dispatch", "pull_request_target"):
            with self.subTest(event=event):
                self.assertEqual(self.ci([self.skipped()], [self.workflow_run(event=event)])[0], "blocked")
        target = self.workflow_run(event="pull_request_target")
        self.assertIsNone(self.ci([self.skipped(event=None)], [target]))
        self.assertIsNone(self.ci([self.skipped(event="pull_request_target")], [target]))
        check = self.skipped(workflow="", link="https://github.com/acme/app/actions/runs/1/job/5")
        self.assertIsNone(self.ci([check], [self.workflow_run(id=1, created_at="1970-01-01T00:15:00Z"),
                                            self.workflow_run()]))
        self.assertIsNone(self.ci([self.skipped(event="push"), {"name": "external", "bucket": "skipping",
                                                             "link": "https://example.com/check"},
                                   {"name": "lint", "bucket": "pass", "workflow": "CI"}]))

    def ci_calls(self, fragment):
        return [c for c in self.st()["calls"] if any(fragment in a for a in c)]

    def test_unseen_workflow_runs_block_without_a_draft_setting(self):
        for event, status, conclusion, stage, message in (
                ("pull_request", "completed", "startup_failure", "fix-ci", "Startup"),
                ("pull_request_target", "completed", "action_required", "wait", "approve the workflow run"),
                ("push", "queued", None, "wait", "pending checks"),
                ("push", "completed", "timed_out", "fix-ci", "Startup")):
            with self.subTest(event=event, conclusion=conclusion):
                self.patch_state(files=[{"filename": "docs/a.md"}], no_ci=True, calls=[],
                                 workflow_runs=[self.workflow_run(name="Startup", event=event, status=status,
                                                                  conclusion=conclusion)])
                p = self.fx("gate", "77", "--no-status", ok=None)
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertIn(message, p.stdout)
                self.assertEqual(len(self.ci_calls("/actions/runs?")), 1)
                self.assertIn(f"next #77: {stage}", self.fx("next", "77").stdout)

    def test_duplicate_check_names_do_not_hide_workflows_or_other_apps(self):
        same_name = [{"name": "tests", "bucket": bucket, "workflow": "CI", "event": "pull_request",
                      "startedAt": f"2026-01-01T00:00:0{i}Z"} for i, bucket in enumerate(("fail", "pass"))]
        self.patch_state(files=[{"filename": "docs/a.md"}], checks=same_name,
                         workflow_runs=[self.workflow_run(id=1, workflow_id=10, conclusion="failure"),
                                        self.workflow_run(id=2, workflow_id=20)])
        p = self.fx("gate", "77", "--no-status", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("failing checks: CI", p.stdout)
        app_checks = [{"id": i, "name": "external", "status": "completed", "conclusion": "success",
                       "app": {"slug": "external"}} for i in range(100)]
        app_checks += [dict(app_checks[0], id=101, conclusion="failure")]
        self.patch_state(workflow_runs=[], check_runs=app_checks, calls=[],
                         checks=[dict(c, workflow="", event="") for c in same_name])
        p = self.fx("gate", "77", "--no-status", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("failing checks: external", p.stdout)
        self.assertEqual(len(self.ci_calls("/check-runs?filter=latest")), 2)
        self.patch_state(check_runs_fail_page=2)
        p = self.fx("merge", "77", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("Bad Gateway", p.stderr)

    def test_a_failing_check_posted_with_the_workflow_token_counts(self):
        """Actions posts a job's check itself; a check from the API carries the same app but is no job."""
        shown = [{"name": "report", "bucket": bucket, "workflow": "CI", "event": "pull_request",
                  "startedAt": f"2026-01-01T00:00:0{i}Z"} for i, bucket in enumerate(("fail", "pass"))]
        job = "https://github.com/acme/app/actions/runs/7/job/70"
        # a job's check run has the job's own id; one posted by hand can link to the job's page, but not take its id
        for url, ident, code in (("https://github.com/acme/app/runs/1", 70, 1), (None, 70, 1),
                                 ("https://reports.example/1", 70, 1),
                                 ("https://github.com/acme/app/actions/runs/7", 70, 1), (job, 70, 0),
                                 (job + "?pr=77", 70, 0), (job, 71, 1), (job, None, 1)):
            with self.subTest(url=url, ident=ident):
                rows = [{"id": i, "name": "report", "status": "completed", "conclusion": c, "details_url": url,
                         "app": {"slug": "github-actions", "id": 15368}}
                        for i, c in ((ident, "failure"), (99, "success"))]
                self.patch_state(files=[{"filename": "docs/a.md"}], checks=shown, check_runs=rows)
                p = self.fx("gate", "77", "--no-status", ok=None)
                self.assertEqual(p.returncode, code, p.stdout + p.stderr)
                self.assertEqual("failing checks: report" in p.stdout, bool(code), p.stdout)

    def test_newer_run_clears_an_old_failure_but_a_skip_and_a_re_run_do_not(self):
        old = self.workflow_run(id=1, event="push", conclusion="failure")
        new = self.workflow_run(id=2, event="push", created_at="1970-01-01T00:17:00Z")
        rerun = dict(old, run_started_at="1970-01-01T00:18:00Z", run_attempt=2)
        self.patch_state(files=[{"filename": "docs/a.md"}], no_ci=True)
        for replacement, code in ((new, 0), (dict(new, conclusion="skipped"), 1),
                                  (dict(new, event="pull_request"), 1)):
            with self.subTest(replacement=replacement):
                self.patch_state(workflow_runs=[rerun, replacement])
                p = self.fx("gate", "77", "--no-status", ok=None)
                self.assertEqual(p.returncode, code, p.stdout + p.stderr)

    def test_unreadable_runs_block_even_without_a_draft_setting(self):
        self.patch_state(files=[{"filename": "docs/a.md"}], runs_fail_page=1)
        p = self.fx("merge", "77", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("cannot read workflow runs", p.stderr)
        self.assertIn("Bad Gateway", p.stderr)
        self.assertEqual(self.st()["merged"], [])

    def test_setting_off_reads_ci_without_a_ready_event_query(self):
        """With the setting off, the gate reads both CI endpoints and skips the ready event."""
        self.patch_state(files=[{"filename": "docs/notes.md"}], checks=[self.skipped()], ready_events=[{}])
        self.assertIn("PASS", self.fx("gate", "77", "--no-status").stdout)
        self.assertEqual(self.ci_calls("name,bucket"), [["pr", "checks", "77", "--json",
                                                       "name,bucket,workflow,event,link"]])
        self.assertEqual(self.ci_calls("READY_FOR_REVIEW_EVENT"), [])
        self.assertEqual(len(self.ci_calls("/actions/runs?")), 1)
        self.assertEqual(len(self.ci_calls("/check-runs?")), 1)

    def test_setting_on_reads_runs_once_for_all_pr_states(self):
        """Drafts skip the ready event, and every PR reads the head's runs once."""
        for draft, events, checks, event_calls, stage in (
                (True, [{}], [self.skipped()], 0, "ready-pr"),
                (False, [], [self.skipped()], 1, "merge"),
                (False, [{"createdAt": "1970-01-01T00:16:40Z"}], [dict(self.skipped(), bucket="pass")], 1, "merge")):
            with self.subTest(draft=draft, events=events):
                self.set_ci(draft=draft, ready_events=events, checks=checks, calls=[])
                self.assertIn(f": {stage} —", self.fx("next", "77").stdout)
                self.assertEqual(len(self.ci_calls("READY_FOR_REVIEW_EVENT")), event_calls)
                self.assertEqual(len(self.ci_calls("/actions/runs?")), 1)
                self.assertEqual(self.ci_calls("name,bucket"), [["pr", "checks", "77", "--json",
                                                                  "name,bucket,workflow,event,link"]])

    def test_ci_wait_and_block_gate_next_and_merge(self):
        """Wait or blocked CI keeps the gate and merge closed; next prioritizes pending checks."""
        for runs, stage in (([self.workflow_run(status="queued", conclusion=None)], "wait"), ([], "fix-ci")):
            with self.subTest(stage=stage):
                self.set_ci(ready_events=[{"createdAt": "1970-01-01T00:16:40Z"}],
                            checks=[self.skipped()], workflow_runs=runs)
                for cmd in ("gate", "merge"):
                    p = self.fx(cmd, "77", ok=None)
                    self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                    self.assertIn("CI", p.stdout)
                self.assertIn(f": {stage} —", self.fx("next", "77").stdout)
                self.patch_state(checks=[self.skipped(), {"name": "other", "bucket": "pending"}])
                self.assertIn("wait — pending checks: other", self.fx("next", "77").stdout)
        self.assertEqual(self.st()["merged"], [])

    def test_newer_skipped_run_keeps_gate_next_and_merge_closed(self):
        """A later skipped run doesn't let gate or merge pass an ongoing or failed run."""
        newer = self.workflow_run(id=2, conclusion="skipped")
        older = self.workflow_run(id=1, created_at="1970-01-01T00:16:42Z")
        for run, stage, reason in (
                (dict(older, status="in_progress", conclusion=None), "wait", "waiting for CI to finish"),
                (dict(older, conclusion="failure"), "fix-ci", "CI ended with failure")):
            self.set_ci(checks=[self.skipped()], workflow_runs=[newer, run], merged=[],
                        ready_events=[{"createdAt": "1970-01-01T00:16:40Z"}])
            for cmd, code, line in (("gate", 1, "gate #77: BLOCKED"), ("next", 0, f"next #77: {stage}"),
                                    ("merge", 1, "merge refused #77")):
                with self.subTest(stage=stage, cmd=cmd):
                    p = self.fx(cmd, "77", ok=None)
                    self.assertEqual(p.returncode, code, p.stdout + p.stderr)
                    self.assertIn(line, p.stdout)
                    self.assertIn(reason, p.stdout)
            with self.subTest(stage=stage, merged=True):
                self.assertEqual(self.st()["merged"], [])

    def test_failed_workflow_undo_hint_only_in_next(self):
        """A bad run gets one undo hint, including when another workflow did not start."""
        failed = self.workflow_run(conclusion="failure")
        hint = " — run fx ready-pr 77 --undo before pushing the fix"
        for checks, runs, reasons, count in (
                ([self.skipped()], [failed], ("CI ended with failure",), 1),
                ([self.skipped()], [], ("CI did not start", "add ready_for_review"), 0),
                ([self.skipped("Build"), self.skipped()], [failed],
                 ("Build did not start", "CI ended with failure"), 1)):
            with self.subTest(reasons=reasons):
                self.set_ci(checks=checks, workflow_runs=runs,
                            ready_events=[{"createdAt": "1970-01-01T00:16:40Z"}])
                gate = self.fx("gate", "77", "--no-status", ok=None)
                self.assertEqual(gate.returncode, 1, gate.stdout + gate.stderr)
                self.assertNotIn("--undo", gate.stdout)
                out = self.fx("next", "77").stdout
                self.assertIn("next #77: fix-ci", out)
                for reason in reasons:
                    self.assertIn(reason, gate.stdout)
                    self.assertIn(reason, out)
                self.assertEqual(out.count(hint), count, out)

    def test_after_ready_requires_approval_without_a_fix_hint(self):
        self.set_ci(checks=[self.skipped()], workflow_runs=[self.workflow_run(conclusion="action_required")],
                    ready_events=[{"createdAt": "1970-01-01T00:16:40Z"}])
        p = self.fx("next", "77")
        self.assertIn("wait — approve the workflow run for CI on GitHub", p.stdout)
        self.assertNotIn("fix-ci", p.stdout)
        self.assertNotIn("--undo", p.stdout)
        self.assertEqual(len(self.ci_calls("/actions/runs?")), 1)

    def test_unreadable_ready_event_and_runs_page(self):
        """An unreadable event or failed, malformed or short second page of runs ends gate and merge with exit 3."""
        ready = [{"createdAt": "1970-01-01T00:16:40Z"}]
        runs = [self.workflow_run(id=i + 1) for i in range(101)]
        for fields, error in (
                ({"ready_events": None}, "ready"),
                ({"ready_events": [{}]}, "ready"),
                ({"ready_events": [{"createdAt": "bad"}]}, "ready"),
                ({"ready_events": ready, "workflow_runs": runs, "runs_fail_page": 2}, "runs"),
                ({"ready_events": ready, "workflow_runs": runs, "runs_pages": {"2": []}}, "runs"),
                ({"ready_events": ready, "workflow_runs": runs,
                  "runs_pages": {"2": {"total_count": 101, "workflow_runs": []}}}, "runs")):
            with self.subTest(error=error, fields=list(fields)):
                self.set_ci(checks=[self.skipped()], workflow_runs=[], runs_fail_page=None, runs_pages={})
                self.patch_state(**fields)
                for cmd in ("gate", "merge"):
                    p = self.fx(cmd, "77", ok=None)
                    self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                    self.assertIn(error, p.stderr.lower())
                    self.assertNotIn("PASS", p.stdout)
        self.assertEqual(self.st()["merged"], [])

    def test_new_run_can_be_on_second_page(self):
        """The same SHA is queried on every page, and a matching new run on the second page clears the gate."""
        old = [self.workflow_run(id=i + 1, created_at="1970-01-01T00:15:00Z") for i in range(100)]
        self.set_ci(checks=[self.skipped()], ready_events=[{"createdAt": "1970-01-01T00:16:40Z"}],
                    workflow_runs=old + [self.workflow_run(id=101)])
        self.assertIn("PASS", self.fx("gate", "77", "--no-status").stdout)
        paths = [c[1] for c in self.ci_calls("/actions/runs?")]
        self.assertEqual(paths, [f"repos/acme/app/actions/runs?head_sha=fff0000aaa1111&per_page=100&page={page}"
                                 for page in (1, 2)])

    def test_head_runs_refuses_empty_sha(self):
        """A missing head SHA must never turn the read into a repository-wide runs query."""
        with mock.patch.object(self.mod, "gh_json") as call:
            with self.assertRaises(self.mod.FxError):
                self.mod.head_runs("")
            call.assert_not_called()

    def test_failing_checks_suggest_undo_only_on_ready_pr(self):
        """With the setting on, failing checks suggest undo only after ready."""
        self.set_ci(checks=[{"name": "lint", "bucket": "fail"}])
        self.assertIn("fix-ci — failing checks: lint", self.fx("next", "77").stdout)
        self.assertIn("fx ready-pr 77 --undo", self.fx("next", "77").stdout)
        self.patch_state(draft=True)
        self.assertNotIn("--undo", self.fx("next", "77").stdout)
        self.patch_state(draft=False)
        self.write(".factory/config.json", "{}")
        self.assertNotIn("--undo", self.fx("next", "77").stdout)


class DocsRuleTest(FxBase):
    """What counts as docs: docs/**, docs.paths, docs.never, renames, risk, and branch_files."""
    git = SidecarSourceTest.git
    module = SettingsTest.module
    project = SettingsTest.project

    def setUp(self):
        super().setUp()
        self.mod = self.module()

    def _in_dir(self, path=None):
        old = os.getcwd()
        os.chdir(path or self.dir)
        self.addCleanup(os.chdir, old)

    def test_docs_folder_and_renames(self):
        """`Docs/a.md` → true; `docs/a.py` new → true; `src/a.py` renamed to `docs/a.py` → false."""
        m = self.mod
        self.assertTrue(m.docs_only_files([{"filename": "Docs/a.md", "patch": "@@ -0,0 +1 @@\n+a"}], [], m.DOCS_NEVER, None))
        self.assertTrue(m.docs_only_files([{"filename": "docs/a.py", "patch": "@@ -0,0 +1 @@\n+a"}], [], m.DOCS_NEVER, None))
        self.assertTrue(m.docs_only_files([{"filename": "docs/SKILL.md", "patch": "@@ -0,0 +1 @@\n+a"}], [], m.DOCS_NEVER, None))
        self.assertTrue(m.docs_only_files(
            [{"filename": "docs/b.py", "previous_filename": "docs/a.py", "status": "renamed"}], [], m.DOCS_NEVER, None))
        moved = [{"filename": "docs/a.py", "previous_filename": "src/a.py", "status": "renamed"}]
        self.assertFalse(m.docs_only_files(moved, ["**/*.md"], m.DOCS_NEVER, None))

        # All files (old names too) under docs/ never read settings or risk
        with mock.patch.object(m, "setting", side_effect=AssertionError("must not read settings")), \
                mock.patch.object(m, "load_risk", side_effect=AssertionError("must not read risk")):
            self.assertTrue(m.is_docs_only([{"filename": "Docs/a.md"}]))
            self.assertTrue(m.is_docs_only([{"filename": "docs/b.py", "previous_filename": "Docs/a.py"}]))

        # End-to-end through fx gate
        self.patch_state(files=[{"filename": "Docs/a.md", "patch": "@@ -0,0 +1 @@\n+a"}])
        self.assertIn("PASS", self.fx("gate", "77", "--no-status").stdout)
        self.patch_state(files=[{"filename": "docs/a.py", "patch": "@@ -0,0 +1 @@\n+a"}])
        self.assertIn("PASS", self.fx("gate", "77", "--no-status").stdout)
        self.patch_state(files=moved)
        p = self.fx("gate", "77", "--no-status", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertNotIn("PASS", p.stdout)

    def test_docs_paths_and_never_list(self):
        """`paths=["**/*.md"]`: `site/help/x.md` → true; `skills/x/SKILL.md`, `Agents/a.md`, `CLAUDE.md`,
        `sub/agents.md`, `.github/x.md`, `.factory/x.md`, a test case, a use case → false."""
        m = self.mod
        paths = ["**/*.md"]
        p_ok = "@@ -0,0 +1 @@\n+hello"
        self.assertTrue(m.docs_only_files([{"filename": "site/help/x.md", "patch": p_ok}], paths, m.DOCS_NEVER, None))
        never_cases = [
            "skills/x/SKILL.md", "Agents/a.md", "CLAUDE.md", "sub/agents.md",
            ".github/x.md", ".factory/x.md", ".claude/x.md",
            TC_PATH, UC_PATH,
        ]
        for name in never_cases:
            with self.subTest(name=name):
                self.assertFalse(m.docs_only_files([{"filename": name, "patch": p_ok}], paths, m.DOCS_NEVER, None))
                # Moving a never-file into docs/ or another docs path stays non-docs
                self.assertFalse(m.docs_only_files(
                    [{"filename": "docs/x.md", "previous_filename": name, "status": "renamed"}], paths, m.DOCS_NEVER, None))
                self.assertFalse(m.docs_only_files(
                    [{"filename": "site/help/x.md", "previous_filename": name, "status": "renamed"}], paths, m.DOCS_NEVER, None))

        # Valid renames across docs/ and docs.paths
        self.assertTrue(m.docs_only_files(
            [{"filename": "docs/x.md", "previous_filename": "site/help/x.md", "status": "renamed"}],
            paths, m.DOCS_NEVER, None))
        self.assertTrue(m.docs_only_files(
            [{"filename": "site/help/x.md", "previous_filename": "docs/x.md", "status": "renamed"}],
            ["site/**"], m.DOCS_NEVER, None))

        # docs.paths is matched as written (case-sensitive); prose extension is case-insensitive
        self.assertTrue(m.docs_only_files([{"filename": "site/help/x.MD", "patch": p_ok}], ["site/**"], m.DOCS_NEVER, None))
        self.assertFalse(m.docs_only_files([{"filename": "Site/help/x.md", "patch": p_ok}], ["site/**"], m.DOCS_NEVER, None))

        # End-to-end gate with docs.paths configured
        self.project({"docs": {"paths": ["**/*.md"]}})
        self.patch_state(files=[{"filename": "site/help/x.md", "patch": p_ok}])
        self.assertIn("PASS", self.fx("gate", "77", "--no-status").stdout)
        self.patch_state(files=[{"filename": "Agents/a.md", "patch": p_ok}])
        self.assertEqual(self.fx("gate", "77", "--no-status", ok=None).returncode, 1)

        # markdown_outside_docs matches docs.never case-insensitively
        for f in ("guides/intro.md", "Agents/a.md", "sub/agents.md", "pkg/claude.md"):
            self.write(f, "# x\n")
        self.git("add", "guides/intro.md", "Agents/a.md", "sub/agents.md", "pkg/claude.md")
        self._in_dir()
        self.project({})
        self.assertEqual(m.markdown_outside_docs(), {"guides": 1})

    def test_nested_agent_and_factory_folders_are_never_docs(self):
        """Nested .claude/, .github/ and .factory/ paths never count as docs, in any letter case."""
        m = self.mod
        paths = ["**/*.md"]
        p_ok = "@@ -0,0 +1 @@\n+hello"
        nested = [
            "packages/app/.claude/rules/security.md",
            "packages/app/.CLAUDE/rules/security.md",
            "packages/app/.github/ISSUE_TEMPLATE/bug.md",
            "packages/app/.GiTHub/guide.md",
            "packages/app/.factory/notes.md",
            "packages/app/.FACTORY/notes.md",
        ]
        for name in nested:
            with self.subTest(name=name):
                self.assertFalse(m.docs_only_files([{"filename": name, "patch": p_ok}], paths, m.DOCS_NEVER, None))
                self.assertFalse(m.docs_only_files(
                    [{"filename": "docs/x.md", "previous_filename": name, "status": "renamed"}],
                    paths, m.DOCS_NEVER, None))
        for f in ("guides/intro.md", *nested):
            self.write(f, "# x\n")
        self.git("add", "guides/intro.md", *nested)
        self._in_dir()
        self.project({})
        self.assertEqual(m.markdown_outside_docs(), {"guides": 1})

    def test_prose_extensions_only(self):
        """`paths=["**"]`: `src/a.py`, `site/a.html`, `a.mdx` → false."""
        m = self.mod
        p_ok = "@@ -0,0 +1 @@\n+x"
        for bad in ("src/a.py", "site/a.html", "a.mdx"):
            with self.subTest(bad=bad):
                self.assertFalse(m.docs_only_files([{"filename": bad, "patch": p_ok}], ["**"], m.DOCS_NEVER, None))
        for good in ("site/a.md", "site/a.markdown", "site/a.rst", "site/a.adoc", "site/a.MD", "site/a.RST"):
            with self.subTest(good=good):
                self.assertTrue(m.docs_only_files([{"filename": good, "patch": p_ok}], ["**"], m.DOCS_NEVER, None))

    def test_risk_areas_and_missing_patch(self):
        """with a risk area on `site/legal/**` or pattern `DELETE FROM`: `site/legal/x.md`, or an added line in
        another `.md` of the PR → false; the same line in `docs/plan.md` alone → true."""
        m = self.mod
        risk = {"areas": {"legal": {"paths": ["site/legal/**"]}, "sql": {"patterns": ["DELETE FROM"]}}}
        paths = ["**/*.md"]
        clean = "@@ -0,0 +1 @@\n+hello"
        risky = "@@ -0,0 +1 @@\n+DELETE FROM users"

        self.assertTrue(m.docs_only_files([{"filename": "site/help/x.md", "patch": clean}], paths, m.DOCS_NEVER, risk))
        self.assertFalse(m.docs_only_files([{"filename": "site/legal/x.md", "patch": clean}], paths, m.DOCS_NEVER, risk))
        self.assertFalse(m.docs_only_files([{"filename": "site/help/x.md", "patch": risky}], paths, m.DOCS_NEVER, risk))
        # Once a file outside docs/ is accepted, risk counts over docs/ files in the same PR too
        self.assertFalse(m.docs_only_files(
            [{"filename": "site/help/x.md", "patch": clean}, {"filename": "docs/plan.md", "patch": risky}],
            paths, m.DOCS_NEVER, risk))
        # The same risky line in docs/plan.md alone still counts as docs-only
        self.assertTrue(m.docs_only_files([{"filename": "docs/plan.md", "patch": risky}], paths, m.DOCS_NEVER, risk))

        # Fail closed when a risk area has patterns and a file has changes with no patch (large or binary)
        self.assertFalse(m.docs_only_files(
            [{"filename": "site/big.md", "status": "modified", "changes": 500}], paths, m.DOCS_NEVER, risk))
        self.assertFalse(m.docs_only_files(
            [{"filename": "site/help/x.md", "patch": clean}, {"filename": "docs/img.png", "status": "added", "changes": 0}],
            paths, m.DOCS_NEVER, risk))
        self.assertFalse(m.docs_only_files(
            [{"filename": "site/help/x.md", "patch": clean}, {"filename": "docs/img.png", "status": "added", "patch": "", "binary": True}],
            paths, m.DOCS_NEVER, risk))
        # A binary file with changes is uninspectable even when a type-change also carries a text patch
        self.assertFalse(m.docs_only_files(
            [{"filename": "site/help/x.md", "patch": clean},
             {"filename": "docs/x.md", "status": "changed", "patch": "@@ -1 +0,0 @@\n-old_target", "binary": True}],
            paths, m.DOCS_NEVER, risk))
        # A removed binary file adds no lines and does not block pattern scanning
        self.assertTrue(m.docs_only_files(
            [{"filename": "site/help/x.md", "patch": clean},
             {"filename": "docs/old.bin", "status": "removed", "patch": "", "binary": True}],
            paths, m.DOCS_NEVER, risk))
        self.assertFalse(m.docs_only_files(
            [{"filename": "site/new.md", "previous_filename": "site/old.md", "status": "renamed", "changes": 5}],
            paths, m.DOCS_NEVER, risk))
        # A pure rename without changes has no patch and is fine
        self.assertTrue(m.docs_only_files(
            [{"filename": "site/new.md", "previous_filename": "site/old.md", "status": "renamed", "changes": 0}],
            paths, m.DOCS_NEVER, risk))
        # With only path risk areas (no patterns), a missing patch does not block
        path_only_risk = {"areas": {"legal": {"paths": ["site/legal/**"]}}}
        self.assertTrue(m.docs_only_files(
            [{"filename": "site/big.md", "status": "modified", "changes": 500}], paths, m.DOCS_NEVER, path_only_risk))

    def test_unreadable_risk_cap_and_empty(self):
        """unreadable `risk.json` with a file outside `docs/` → gate error, never docs-only; 3,000 files → false;
        empty list → false."""
        m = self.mod
        self.assertFalse(m.docs_only_files([], ["**/*.md"], m.DOCS_NEVER, None))
        self.assertFalse(m.is_docs_only([]))
        many = [{"filename": f"docs/f{i}.md", "patch": "@@ -0,0 +1 @@\n+x"} for i in range(3000)]
        self.assertFalse(m.docs_only_files(many, ["**/*.md"], m.DOCS_NEVER, None))
        self.assertFalse(m.is_docs_only(many))

        # Unreadable risk.json with a file accepted by docs.paths -> gate exit 3, never PASS
        self.project({"docs": {"paths": ["**/*.md"]}})
        self.write(".factory/risk.json", "{not json")
        self.patch_state(files=[{"filename": "site/help/x.md", "patch": "@@ -0,0 +1 @@\n+x"}])
        p = self.fx("gate", "77", "--no-status", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertNotIn("PASS", p.stdout)

        # Unreadable risk.json when docs.paths does NOT accept the file -> risk is not read, returns false (exit 1)
        self.patch_state(files=[{"filename": "src/a.py", "patch": "@@ -0,0 +1 @@\n+x"}])
        p = self.fx("gate", "77", "--no-status", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("no factory review", p.stdout)

        # With default settings (no docs.paths), unreadable risk.json is never read for files outside docs/
        self.project({})
        self.patch_state(files=[{"filename": "site/help/x.md", "patch": "@@ -0,0 +1 @@\n+x"}])
        p = self.fx("gate", "77", "--no-status", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)

        # In gate_facts(checks=False) (board sync), an unreadable risk or config file counts as not docs-only
        self.project({"docs": {"paths": ["**/*.md"]}})
        self._in_dir()
        for bad_kind in ("risk", "config"):
            with self.subTest(bad_kind=bad_kind):
                if bad_kind == "config":
                    self.write(".factory/config.json", "{bad")
                    self.write(".factory/risk.json", '{"areas": {}}')
                with mock.patch.object(m, "pr_head", return_value={"headRefOid": "abc", "state": "OPEN"}), \
                        mock.patch.object(m, "repo", return_value={"full": "acme/app", "default": "main"}), \
                        mock.patch.object(m, "paged", return_value=[]), \
                        mock.patch.object(m, "pr_files", return_value=[{"filename": "site/help/x.md", "patch": "@@ -0,0 +1 @@\n+x"}]), \
                        mock.patch.object(m, "review_threads", return_value=[]), \
                        mock.patch.object(m, "commit_status", return_value=None):
                    facts = m.gate_facts(77, checks=False)
                self.assertFalse(facts["docs_only"])

    def test_branch_files_names(self):
        """`مرحبا.md`, `a b.md`, `a\"b.md`, a rename, a binary, a deletion."""
        m = self.mod
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "Test")
        # Turn on every repo config that can distort git diff output
        for k, v in (
                ("diff.external", "/usr/bin/false"),
                ("diff.custom.textconv", "/usr/bin/false"),
                ("color.diff", "always"),
                ("color.ui", "always"),
                ("diff.noprefix", "true"),
                ("diff.mnemonicPrefix", "true"),
                ("diff.renameLimit", "1"),
                ("diff.renames", "false"),
                ("diff.relative", "true"),
                ("diff.suppressBlankEmpty", "true"),
                ("core.quotePath", "true")):
            self.git("config", k, v)
        self.write(".gitattributes", "*.md diff=custom\n")
        self.write("del.md", "bye\n")
        self.write("old name.md", "unchanged\n")
        self.write("r1.md", "l1\nl2\nl3\nl4\n")
        self.write("r2.md", "m1\nm2\nm3\nm4\n")
        self.write("tc.md", "regular\n")
        os.symlink("old_target", os.path.join(self.dir, "tc_bin.md"))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")

        os.remove(os.path.join(self.dir, "del.md"))
        os.rename(os.path.join(self.dir, "old name.md"), os.path.join(self.dir, "new name.md"))
        os.rename(os.path.join(self.dir, "r1.md"), os.path.join(self.dir, "r1_new.md"))
        self.write("r1_new.md", "l1\nl2\nl3\nl4\nplus1\n")
        os.rename(os.path.join(self.dir, "r2.md"), os.path.join(self.dir, "r2_new.md"))
        self.write("r2_new.md", "m1\nm2\nm3\nm4\nplus2\n")
        os.remove(os.path.join(self.dir, "tc.md"))
        os.symlink("new name.md", os.path.join(self.dir, "tc.md"))
        os.remove(os.path.join(self.dir, "tc_bin.md"))
        with open(os.path.join(self.dir, "tc_bin.md"), "wb") as f:
            f.write(b"\x00\x01\x02\xff")
        self.write("مرحبا.md", "اهلا\n")
        self.write("a b.md", "space\n")
        self.write('a"b.md', "quote\n")
        with open(os.path.join(self.dir, "bin.dat"), "wb") as f:
            f.write(b"\x00\x01\x02\xff")
        os.makedirs(os.path.join(self.dir, "sub"), exist_ok=True)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "head")
        self.git("config", "diff.orderFile", "/nonexistent/orderfile")

        # Run from a subdirectory to verify diff.relative=true does not strip paths
        self._in_dir(os.path.join(self.dir, "sub"))
        got = m.branch_files("HEAD~1", "HEAD")
        by_name = {f["filename"]: f for f in got}
        self.assertEqual(set(by_name),
                         {"مرحبا.md", "a b.md", 'a"b.md', "new name.md", "r1_new.md", "r2_new.md",
                          "bin.dat", "del.md", "tc.md", "tc_bin.md"})
        self.assertEqual(by_name["مرحبا.md"]["patch"], "@@ -0,0 +1 @@\n+اهلا")
        self.assertFalse(by_name["مرحبا.md"]["binary"])
        self.assertEqual(by_name["a b.md"]["patch"], "@@ -0,0 +1 @@\n+space")
        self.assertEqual(by_name['a"b.md']["patch"], "@@ -0,0 +1 @@\n+quote")
        self.assertEqual(by_name["new name.md"]["previous_filename"], "old name.md")
        self.assertEqual(by_name["new name.md"]["patch"], "")
        self.assertFalse(by_name["new name.md"]["binary"])
        self.assertEqual(by_name["r1_new.md"]["previous_filename"], "r1.md")
        self.assertIn("+plus1", by_name["r1_new.md"]["patch"])
        self.assertEqual(by_name["r2_new.md"]["previous_filename"], "r2.md")
        self.assertIn("+plus2", by_name["r2_new.md"]["patch"])
        self.assertTrue(by_name["bin.dat"]["binary"])
        self.assertEqual(by_name["bin.dat"]["patch"], "")
        self.assertEqual(by_name["del.md"]["status"], "removed")
        self.assertEqual(by_name["del.md"]["patch"], "@@ -1 +0,0 @@\n-bye")
        self.assertFalse(by_name["del.md"]["binary"])
        self.assertEqual(by_name["tc.md"]["status"], "changed")
        self.assertIn("-regular", by_name["tc.md"]["patch"])
        self.assertIn("+new name.md", by_name["tc.md"]["patch"])
        self.assertFalse(by_name["tc.md"]["binary"])
        self.assertEqual(by_name["tc_bin.md"]["status"], "changed")
        self.assertIn("-old_target", by_name["tc_bin.md"]["patch"])
        self.assertTrue(by_name["tc_bin.md"]["binary"])
        risk = {"areas": {"sql": {"patterns": ["DELETE FROM"]}}}
        self.assertFalse(m.docs_only_files(
            [{"filename": "site/a.md", "patch": "@@ -0,0 +1 @@\n+ok"},
             dict(by_name["tc_bin.md"], filename="docs/tc_bin.md")],
            ["**/*.md"], m.DOCS_NEVER, risk))
        self.assertEqual(m.branch_files("HEAD", "HEAD"), [])

        # Git failure raises FxError, never returns a short list
        with self.assertRaises(m.FxError):
            m.branch_files("no-such-ref", "HEAD")

    def test_branch_files_keeps_ignored_submodules(self):
        """`diff.ignoreSubmodules=all` and `.gitmodules` `ignore = all` cannot hide a submodule commit change."""
        m = self.mod
        sub = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, sub)
        gs = lambda *a: subprocess.run(["git", "-C", sub, *a], capture_output=True, text=True, check=True)
        gs("init", "-q", "-b", "main")
        gs("config", "user.email", "t@example.com")
        gs("config", "user.name", "Test")
        with open(os.path.join(sub, "f.txt"), "w") as f:
            f.write("v1\n")
        gs("add", "-A")
        gs("commit", "-q", "-m", "sub1")
        sha1 = gs("rev-parse", "HEAD").stdout.strip()
        with open(os.path.join(sub, "f.txt"), "w") as f:
            f.write("v2\n")
        gs("add", "-A")
        gs("commit", "-q", "-m", "sub2")
        sha2 = gs("rev-parse", "HEAD").stdout.strip()

        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "Test")
        self.write("docs/a.md", "v1\n")
        self.git("update-index", "--add", "--cacheinfo", f"160000,{sha1},lib")
        self.git("add", "docs/a.md")
        self.git("commit", "-q", "-m", "base")

        self.write("docs/a.md", "v2\n")
        self.git("update-index", "--cacheinfo", f"160000,{sha2},lib")
        self.git("add", "docs/a.md")
        self.git("commit", "-q", "-m", "bump-sub-config")

        self._in_dir()
        # Case 1: diff.ignoreSubmodules=all config (no .gitmodules ignore)
        self.git("config", "diff.ignoreSubmodules", "all")
        got = m.branch_files("HEAD~1", "HEAD")
        self.assertEqual({f["filename"] for f in got}, {"docs/a.md", "lib"})
        self.assertFalse(m.docs_only_files(got, ["docs/**"], m.DOCS_NEVER, None))
        self.git("config", "--unset", "diff.ignoreSubmodules")

        # Case 2: committed .gitmodules with ignore = all (no diff.ignoreSubmodules config)
        self.write(".gitmodules", f'[submodule "lib"]\n\tpath = lib\n\turl = {sub}\n\tignore = all\n')
        self.git("add", ".gitmodules")
        self.git("commit", "-q", "-m", "add-gitmodules")
        self.write("docs/a.md", "v3\n")
        self.git("update-index", "--cacheinfo", f"160000,{sha1},lib")
        self.git("add", "docs/a.md")
        self.git("commit", "-q", "-m", "bump-sub-gitmodules")
        got2 = m.branch_files("HEAD~1", "HEAD")
        self.assertEqual({f["filename"] for f in got2}, {"docs/a.md", "lib"})
        self.assertFalse(m.docs_only_files(got2, ["docs/**"], m.DOCS_NEVER, None))


class LandTest(FxBase):
    """The real command against a bare origin and the fake GitHub API."""
    git = SidecarSourceTest.git

    def setUp(self):
        super().setUp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.bare = os.path.join(self.dir, "origin.git")
        self.git("init", "-q", "--bare", "-b", "main", self.bare)
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@example.com")
        self.git("remote", "add", "origin", "git@github.com:acme/app.git")
        self.git("config", "core.sshCommand", self._local_ssh_helper({"acme/app.git": self.bare}))
        self.write("docs/plan.md", "base\n")
        self.write(".factory/config.json", '{"land":{"enabled":true}}')
        self.write(".factory/.gitignore", "runs/\nblobs/\nboard-dirty.json\n")
        self.git("add", "docs/plan.md", ".factory")
        self.git("commit", "-qm", "base")
        self.git("push", "-q", "origin", "HEAD:refs/heads/main")
        self.base = self.tip()
        self._plain(5)
        self.journal = os.path.join(self.dir, ".factory/runs/local/5.land.json")
        common = self.git("rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
        name = hashlib.sha256(common.encode()).hexdigest()[:16]
        self.note = f"xdg/software-factory/land/{name}-5.json"

    def tip(self, revision="refs/heads/main"):
        return self.git("--git-dir", self.bare, "rev-parse", revision).stdout.strip()

    def head(self):
        return self.git("rev-parse", "HEAD").stdout.strip()

    def change(self, path="docs/plan.md", body="plan\n", message="finish #5"):
        self.write(path, body)
        self.git("add", "--", path)
        self.git("commit", "-qm", message)

    def git_wrapper(self, body):
        path = os.path.join(self.dir, "bin/git")
        self.write("bin/git", f"#!{sys.executable}\nimport os, subprocess, sys\n"
                   f"git = {shutil.which('git')!r}\nargs = sys.argv[1:]\nbare = {self.bare!r}\n"
                   f"{body}\nos.execv(git, [git, *args])\n")
        os.chmod(path, 0o755)
        return {"PATH": os.path.dirname(path) + os.pathsep + os.environ["PATH"]}

    def advance(self, path="docs/upstream.md"):
        worktree = os.path.join(self.dir, "upstream")
        self.git("worktree", "add", "-q", "-b", "main", worktree, self.base)
        with open(os.path.join(worktree, path), "w") as f:
            f.write("upstream\n")
        self.git("-C", worktree, "add", path)
        self.git("-C", worktree, "commit", "-qm", "upstream")
        self.git("-C", worktree, "push", "-q", "origin", "main")
        return worktree

    def fx(self, *args, ok=True, env=None):
        merged = {"CLAUDE_CODE_SESSION_ID": "abc"}
        if env:
            merged.update(env)
        return super().fx(*args, ok=ok, env=merged)

    def approve(self, **fields):
        data = dict(issue=5, head=self.head(), skip_ci=False, session="abc", time=time.time())
        data.update(fields)
        self.write(self.note, json.dumps(data))
        path = os.path.join(self.dir, self.note)
        os.chmod(os.path.dirname(path), 0o700)
        os.chmod(path, 0o600)

    def refused(self, reason, *args, env=None, tip=None):
        expected_tip, issue = tip or self.tip(), self.st()["issues"]["5"]
        reasons = (reason,) if isinstance(reason, str) else reason
        commands = [args]
        if "--check" in args:
            commands.append(tuple(arg for arg in args if arg != "--check"))
        outputs = []
        for flags in commands:
            if flags != args:
                self.approve(skip_ci="--skip-ci" in flags)
            p = self.fx("land", "5", *flags, env=env, ok=None)
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            for text in reasons:
                self.assertIn(text, p.stdout + p.stderr)
            self.assertEqual(self.tip(), expected_tip)
            self.assertEqual(self.st()["issues"]["5"], issue)
            self.assertFalse(os.path.exists(self.journal))
            outputs.append(p)
        return outputs[0]

    def read_journal(self):
        with open(self.journal) as f:
            return json.load(f)

    def terminal_land(self, answer, env=None):
        run_env = {k: v for k, v in os.environ.items()
                   if k not in ("GH_TOKEN", "GITHUB_TOKEN", "FX_DELEGATED", "CLAUDE_CODE_SESSION_ID")}
        run_env.update(XDG_CONFIG_HOME=os.path.join(self.dir, "xdg"), FX_GH=FAKE, FAKE_GH_STATE=self.state,
                       FX_WRITE_DELAY="0", FX_CLOSE_WAIT="0")
        if env:
            run_env.update(env)
            for key in [k for k, v in run_env.items() if v is None]:
                del run_env[key]
        master, slave = pty.openpty()
        try:
            with subprocess.Popen([sys.executable, FX, "land", "5"], cwd=self.dir, env=run_env,
                                  stdin=slave, stderr=slave, stdout=subprocess.PIPE, text=True) as proc:
                os.write(master, answer)
                try:
                    out, _ = proc.communicate(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate()
                    raise
                os.set_blocking(master, False)
                stderr = os.read(master, 4096).decode()
                self.assertIn("Type 5 to approve", stderr)
                return proc.returncode, out + stderr
        finally:
            os.close(slave)
            os.close(master)

    def quick(self, risk=True, path="src/app.py", body="value = 1\n", **marker):
        self._plain(5, labels=["lane:quick"])
        if risk:
            self.write(".factory/risk.json", json.dumps(risk if isinstance(risk, dict) else {"areas": {}}))
        self.change(path, body)
        base = self.git("merge-base", self.tip(), self.head()).stdout.strip()
        data = dict(issue=5, sha=self.head(), base=base, rounds={"review": 1, "qa": 2}, carried=[], **{"pass": True})
        data.update(marker)
        self.write(".factory/runs/local/5.json", json.dumps(data))

    def test_docs_land_and_close(self):
        """Docs become one commit with HEAD's tree, the issue and card are Done, and branch names stay put."""
        self.board()
        self.git("add", ".factory/config.json")
        self.git("commit", "--amend", "-qm", "base with board")
        self.git("push", "-q", "--force", "origin", "HEAD:refs/heads/main")
        self.base = self.tip()
        other = self.advance()
        self.change('docs/مرحبا "a".md')
        self.approve()
        self.fx("land", "5")
        self.assertEqual(self.tip("main^"), self.git("-C", other, "rev-parse", "HEAD").stdout.strip())
        self.assertEqual(self.tip("main^{tree}"), self.git("rev-parse", "HEAD^{tree}").stdout.strip())
        self.assertEqual(self.git("--git-dir", self.bare, "log", "-1", "--format=%B", "main").stdout.strip(), "bug 5 (#5)")
        self.assertEqual(self.git("branch", "--show-current").stdout.strip(), "feat")
        self.assertEqual(self.git("-C", other, "branch", "--show-current").stdout.strip(), "main")
        self.assertEqual(self.st()["issues"]["5"]["state"], "closed")
        self.assertEqual(self._plain_lane(5), "Done")
        report = next(c["body"] for c in self.st()["issue_comments"] if "<!-- fx:report -->" in c["body"])
        self.assertIn(self.tip(), report)
        self.assertIn("docs rule", report)
        self.assertFalse(os.path.exists(os.path.join(self.dir, self.note)))
        self.assertEqual(self.fx("land", "5").stdout.strip(), "already landed")

    def test_check_is_read_only_and_says_docs_would_rebase(self):
        """A preview fetches the default and displays files, kind, CI and the pending rebase without writing."""
        self.advance()
        self.change()
        head = self.head()
        self.approve(skip_ci=True)
        p = self.fx("land", "5", "--check", "--skip-ci")
        self.assertIn("docs", p.stdout)
        self.assertIn("docs/plan.md", p.stdout)
        self.assertIn("CI will be skipped", p.stdout)
        self.assertIn("would be rebased", p.stdout)
        self.assertEqual(self.head(), head)
        self.assertTrue(os.path.exists(os.path.join(self.dir, self.note)))
        self.assertFalse(os.path.exists(self.journal))
        self.assertFalse(os.path.exists(os.path.join(self.dir, ".git/FETCH_HEAD")))
        self.assertFalse(any("-X" in c for c in self.st()["calls"]))

    def test_commit_title_strips_all_skip_ci_forms(self):
        """Only --skip-ci adds the CI skip marker; issue titles produce exactly one line."""
        state = self.st()
        state["issues"]["5"]["title"] = ("Plan [SKIP CI] [ci skip] [No Ci]\n"
                                         "[skip actions] [Actions Skip]\nSKIP-CHECKS: TRUE [skip [ci skip]ci]")
        self.patch_state(issues=state["issues"])
        self.change()
        self.approve()
        self.fx("land", "5")
        title = self.git("--git-dir", self.bare, "log", "-1", "--format=%B", "main").stdout.strip()
        self.assertEqual(title, "Plan (#5)")

    def test_skip_ci_flag_adds_marker(self):
        """A matching approval allows the explicit CI skip trailer."""
        self.change()
        self.approve(skip_ci=True)
        self.fx("land", "5", "--skip-ci")
        self.assertEqual(self.git("--git-dir", self.bare, "log", "-1", "--format=%B", "main").stdout.strip(),
                         "bug 5 (#5) [skip ci]")

    def test_classic_rules_each_refuse(self):
        """Required reviews, checks, signatures, deployments, restricted pushes, lock and conversations block."""
        self.change()
        for field, reason in (("requiresApprovingReviews", "pull request required"),
                              ("requiresStatusChecks", "status checks required"),
                              ("requiresCommitSignatures", "signed commits"),
                              ("requiresDeployments", "required deployments"), ("restrictsPushes", "push restrictions"),
                              ("lockBranch", "branch locked"), ("requiresConversationResolution", "conversation resolution")):
            with self.subTest(field=field):
                rule = {k: False if isinstance(v, bool) else v for k, v in SetupProtectionTest.TEAM.items()}
                rule.update(requiredStatusChecks=[], requiredDeploymentEnvironments=[], requiredApprovingReviewCount=None,
                            pushAllowances=0, **{field: True})
                self.patch_state(rule=rule)
                self.refused(reason, "--check")

    def test_rulesets_are_paginated_and_fail_closed(self):
        """Each restrictive ruleset type blocks, including unknown types; known harmless ones do not."""
        self.change()
        harmless = [{"type": field} for field in ("deletion", "non_fast_forward", "creation", "required_linear_history")]
        self.patch_state(branch_rules_pages=[harmless, []])
        self.fx("land", "5", "--check")
        for field in ("pull_request", "required_status_checks", "required_signatures", "required_deployments",
                      "update", "required_conversation_resolution", "future_rule"):
            with self.subTest(field=field):
                self.patch_state(branch_rules_pages=[harmless, [{"type": field}]])
                self.refused(field, "--check")
        self.patch_state(branch_rules_pages=[harmless, {"message": "unexpected response"}])
        self.refused("rulesets", "--check")
        self.patch_state(branch_rules_pages=[harmless], branch_rules_error=[404, "Not Found"])
        self.refused("rulesets", "--check")

    def test_ruleset_branch_name_is_url_encoded(self):
        """Slashes in the default branch travel as percent escapes in the rulesets endpoint."""
        self.git("--git-dir", self.bare, "update-ref", "refs/heads/trunk/main", self.base)
        self.patch_state(default_branch="trunk/main")
        self.change()
        self.fx("land", "5", "--check")
        self.assertTrue(any("/rules/branches/trunk%2Fmain" in a for c in self.st()["calls"] for a in c))

    def test_ambiguous_protection_refuses_but_upgrade_means_no_rule(self):
        """A generic 404 is unreadable; the specific GitHub plan limitation allows landing."""
        self.change()
        self.patch_state(protection_get_error=[404, "Not Found"])
        self.refused("protection", "--check")
        self.patch_state(protection_get_error=None, free_private=True)
        self.approve()
        self.fx("land", "5")
        self.assertNotEqual(self.tip(), self.base)

    def test_disabled_and_other_refusals_print_together(self):
        """Disabled, a closed issue, dirty checkout and missing commit reference are reported together."""
        self.git("rm", "--cached", "-q", ".factory/config.json")
        self.write(".factory/config.json", '{"land":{"enabled":false}}')
        self.git("add", ".factory/config.json")
        self.git("commit", "--amend", "-qm", "disabled")
        self.git("push", "-q", "--force", "origin", "HEAD:refs/heads/main")
        self.change(message="finish #55")
        self.write("docs/plan.md", "dirty\n")
        self._plain(5, state="CLOSED")
        p = self.refused(("land.enabled", "issue", "tracked files", "must name #5"), "--check")
        for reason in ("land.enabled", "issue", "tracked files", "must name #5"):
            self.assertTrue(any(reason in line for line in (p.stdout + p.stderr).splitlines()), p.stdout + p.stderr)

    def test_pr_empty_default_and_detached_refuse(self):
        """An empty diff, a PR, a default checkout and a detached HEAD are independently refused."""
        self.refused("no changed files", "--check")
        self.change()
        self.patch_state(pr_numbers=[5])
        self.refused("pull request", "--check")
        self.patch_state(pr_numbers=[])
        self.git("switch", "-c", "main")
        self.refused("another branch", "--check")
        self.git("switch", "--detach")
        self.refused("another branch", "--check")

    def test_default_checkout_with_same_named_tag_refuses(self):
        """A tag sharing the default branch's name does not disguise the checkout's actual branch."""
        self.change()
        self.git("tag", "main", self.base)
        self.git("switch", "-c", "main")
        self.refused("another branch", "--check")

    def test_protected_paths_include_old_names_and_case(self):
        """Old and new names under .github/, .factory/ or .claude/ always block, including capitalized names."""
        self.change(".GiTHub/secret.md")
        self.git("push", "-q", "origin", "HEAD:refs/heads/main")
        self.git("mv", ".GiTHub/secret.md", "docs/renamed.md")
        self.git("commit", "-qm", "rename #5")
        self.refused(".GiTHub/secret.md", "--check")

    def test_regular_files_only(self):
        """A symlink, gitlink and type change each refuse even under docs/."""
        os.symlink("plan.md", os.path.join(self.dir, "docs/link.md"))
        os.remove(os.path.join(self.dir, "docs/plan.md"))
        os.symlink("link.md", os.path.join(self.dir, "docs/plan.md"))
        self.git("add", "docs")
        self.git("update-index", "--add", "--cacheinfo", f"160000,{self.base},docs/sub")
        self.git("commit", "-qm", "change #5")
        p = self.refused("regular file", "--check")
        for path in ("docs/link.md", "docs/plan.md", "docs/sub"):
            self.assertTrue(any(path in line and "regular file" in line for line in (p.stdout + p.stderr).splitlines()))

    def test_risk_path_pattern_and_missing_patch(self):
        """Both paths and patterns apply inside docs; an omitted patch with active patterns fails closed."""
        risk = {"areas": {"path risk": {"paths": ["docs/path.md"]}, "pattern risk": {"patterns": ["sensitive"]}}}
        self.write(".factory/risk.json", json.dumps(risk))
        self.change("docs/path.md")
        self.change("docs/plan.md", "sensitive\n")
        self.change("docs/binary.md", "\x00binary")
        p = self.refused(("path risk", "pattern risk", "cannot inspect 'docs/binary.md'"), "--check")
        self.assertIn("pattern risk", p.stdout + p.stderr)
        self.assertTrue(any("docs/binary.md" in line and "inspect" in line for line in (p.stdout + p.stderr).splitlines()))

    def test_fetch_failure_and_delegation(self):
        """Delegated runs stop before even reading gh; a failed fetch never trusts a cached ref."""
        self.change()
        self.approve()
        p = self.refused("delegated", env={"FX_DELEGATED": "1"})
        self.assertIn("delegated", p.stdout + p.stderr)
        self.assertFalse(self.st().get("calls"))
        self.git("config", "core.sshCommand", self._local_ssh_helper({"acme/app.git": os.path.join(self.dir, "missing")}))
        self.refused("fetch", "--check")

    def test_shallow_history_cannot_prove_commit_range(self):
        """A shallow boundary makes commit enumeration and recovery ancestry uncertain."""
        self.git("fetch", "--depth=1", "origin", "refs/heads/main")
        self.change()
        self.refused("shallow", "--check")

    def test_approval_is_bound_to_issue_head_ci_and_time(self):
        """A missing note or one for another issue, HEAD, skip mode or time refuses without a terminal."""
        self.change()
        self.refused("owner")
        for fields, args in (({"issue": 55}, ()), ({"head": self.base}, ()), ({}, ("--skip-ci",)),
                             ({"time": time.time() - 13 * 3600}, ()), ({"time": time.time() + 60}, ())):
            with self.subTest(fields=fields, args=args):
                self.approve(**fields)
                self.refused("owner", *args)
                self.assertFalse(os.path.exists(os.path.join(self.dir, self.note)))

    def test_terminal_accepts_the_issue_number(self):
        """Typing the issue number with stdin and stderr attached to a terminal allows landing."""
        self.change()
        code, out = self.terminal_land(b"5\n")
        self.assertEqual(code, 0, out)
        self.assertNotEqual(self.tip(), self.base)
        self.assertEqual(self.st()["issues"]["5"]["state"], "closed")

    def test_terminal_refuses_other_issue_empty_line_and_eof(self):
        """A different issue number, enter alone and terminal EOF each refuse without changing GitHub."""
        self.change()
        issue = self.st()["issues"]["5"]
        for answer in (b"55\n", b"\n", b"\x04"):
            with self.subTest(answer=answer):
                code, out = self.terminal_land(answer)
                self.assertEqual(code, 1, out)
                self.assertIn("owner confirmation required", out)
                self.assertEqual(self.tip(), self.base)
                self.assertEqual(self.st()["issues"]["5"], issue)

    def test_fx_uses_the_hooks_path_and_refusals_keep_note(self):
        """The hook and fx agree on the per-repo note path; policy refusals do not consume it."""
        self.change()
        env = dict(os.environ, XDG_CONFIG_HOME=os.path.join(self.dir, "xdg"))
        data = {"cwd": self.dir, "session_id": "abc", "permission_mode": "default",
                "tool_name": "Bash", "tool_input": {"command": "fx land 5"}}
        p = subprocess.run([sys.executable, GUARD], input=json.dumps(data), env=env, text=True, capture_output=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(os.path.isfile(os.path.join(self.dir, self.note)))
        self.patch_state(rule=SetupProtectionTest.TEAM)
        self.refused("protection")
        self.assertTrue(os.path.isfile(os.path.join(self.dir, self.note)))
        self.patch_state(rule=None)
        self.fx("land", "5")
        self.assertFalse(os.path.exists(os.path.join(self.dir, self.note)))

    def test_quick_requires_risk_file(self):
        """A current and passing local check still refuses when risk.json is missing."""
        self.quick(risk=False)
        self.refused("risk.json", "--check")

    def test_quick_requires_current_marker(self):
        """A passing local check for another HEAD alone blocks landing."""
        self.quick(sha=self.base)
        self.refused("local-check must pass on HEAD", "--check")

    def test_quick_requires_passing_marker(self):
        """A failed local check for the current HEAD alone blocks landing."""
        self.quick(**{"pass": False})
        self.refused("needs a passing fx local-check", "--check")

    def test_quick_refuses_carried_findings(self):
        """A carried finding in an otherwise passing local check alone blocks landing."""
        self.quick(carried=[{"title": "known"}])
        self.refused("local-check has carried findings", "--check")

    def test_quick_requires_text(self):
        """A quick change containing a non-text blob refuses with current review and QA."""
        self.quick(path="src/blob", body="\x00binary")
        self.refused("text", "--check")

    def test_quick_catalog_and_success_report(self):
        """With a catalog, quick code needs a reason; a pass posts local review and QA counts."""
        self.write(TC_PATH, TC_IOS)
        self.git("add", TC_PATH)
        self.git("commit", "--amend", "-qm", "base with catalog")
        self.git("push", "-q", "--force", "origin", "HEAD:refs/heads/main")
        self.quick(review={"minor": 0, "nit": 1}, qa={"pass": 3, "fail": 0, "skip": 1, "manual": 0})
        self.refused("--no-behavior-change", "--check")
        self.approve()
        self.fx("land", "5", "--no-behavior-change", "refactor")
        report = next(c["body"] for c in self.st()["issue_comments"] if "<!-- fx:report -->" in c["body"])
        self.assertIn("Review", report)
        self.assertIn("3 passed", report)
        self.assertIn(self.tip(), report)

    def test_quick_cannot_change_catalog_files(self):
        """A quick code change that edits a test case or use case refuses even with a reason."""
        self.quick()
        self.change(TC_PATH, TC_IOS)
        self.change(UC_PATH, UC12)
        self.refused("test cases or use cases", "--check", "--no-behavior-change", "refactor")

    def test_quick_behind_and_docs_conflict(self):
        """Behind quick branches refuse; conflicting docs are restored to their original HEAD on refusal."""
        self.advance("docs/plan.md")
        self.quick()
        self.refused("behind", "--check")
        self.git("reset", "--hard", self.base)
        self.change(body="different\n")
        head = self.head()
        self.approve()
        self.refused("rebase", tip=self.tip())
        self.assertEqual(self.head(), head)
        self.assertEqual(self.git("status", "--porcelain", "-uno").stdout, "")

    def test_moving_origin_does_not_close_issue(self):
        """An advance after evaluation races the normal push, which refuses and removes the journal."""
        self.change()
        tree = self.tip("main^{tree}")
        other = self.git("--git-dir", self.bare, "commit-tree", tree, "-p", self.base, "-m", "other").stdout.strip()
        env = self.git_wrapper(f"if args[:1] == ['push']:\n"
                               f"    subprocess.run([git, '--git-dir', bare, 'update-ref', 'refs/heads/main', {other!r}], check=True)")
        self.approve()
        self.refused("push", env=env, tip=other)

    def test_origin_rewind_cannot_look_like_a_fast_forward(self):
        """Even a rewind after the remote read changes the push's expected old object and refuses."""
        self.change("docs/two.md", message="base advance")
        self.git("push", "-q", "origin", "HEAD:refs/heads/main")
        self.change()
        env = self.git_wrapper(f"if args[:1] == ['push']:\n"
                               f"    subprocess.run([git, '--git-dir', bare, 'update-ref', 'refs/heads/main', {self.base!r}], check=True)")
        self.approve()
        self.refused("push", env=env, tip=self.base)

    def test_failed_close_recovers_without_repeating_report_or_push(self):
        """A failed close names the recovery command; rerun without a new yes finishes the remaining steps."""
        self.change()
        self.patch_state(close_fail=[5])
        self.approve()
        p = self.fx("land", "5", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertEqual(len(p.stderr.splitlines()), 1, p.stderr)
        self.assertIn("fx land 5", p.stderr)
        commit = self.tip()
        with open(self.journal) as f:
            saved = json.load(f)
        self.assertEqual((saved["commit"], saved["steps"]), (commit, ["report"]))
        self.patch_state(close_fail=[])
        env = self.git_wrapper("if args[:1] == ['push']:\n    raise SystemExit('unexpected second push')")
        self.fx("land", "5", env=env)
        self.assertEqual(self.tip(), commit)
        self.assertEqual(self.st()["issues"]["5"]["state"], "closed")
        self.assertEqual(len(self.st()["issue_comments"]), 1)
        self.assertEqual(self.fx("land", "5").stdout.strip(), "already landed")

    def test_push_error_with_commit_on_origin_lands(self):
        """A lost push response is decided by origin, and the pre-push journal is available for recovery."""
        self.change()
        self.approve()
        env = self.git_wrapper(f"if args[:1] == ['push']:\n"
                               f"    assert os.path.isfile({self.journal!r})\n"
                               "    subprocess.run([git, *args], check=True)\n    raise SystemExit('lost reply')")
        self.fx("land", "5", env=env)
        self.assertNotEqual(self.tip(), self.base)
        self.assertEqual(self.st()["issues"]["5"]["state"], "closed")

    def test_push_outcome_unreadable_recovers_from_empty_journal(self):
        """If the verification read fails, keep the pre-push journal and recover without another approval."""
        self.change()
        self.approve()
        env = self.git_wrapper("if args[:1] == ['ls-remote']:\n"
                               "    tip = subprocess.check_output([git, '--git-dir', bare, 'rev-parse',"
                               " 'refs/heads/main'], text=True).strip()\n"
                               f"    if tip != {self.base!r}:\n        raise SystemExit('temporary connection failure')")
        p = self.fx("land", "5", env=env, ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("fx land 5", p.stderr)
        with open(self.journal) as f:
            record = json.load(f)
        self.assertEqual((record["commit"], record["steps"]), (self.tip(), []))
        self.assertEqual(self.st()["issues"]["5"]["state"].lower(), "open")
        self.assertIn("run fx land 5 to finish", self.fx("land", "5", "--check").stdout)
        env = self.git_wrapper("if args[:1] == ['push']:\n    raise SystemExit('unexpected second push')")
        self.fx("land", "5", env=env)
        self.assertEqual(self.st()["issues"]["5"]["state"], "closed")

    def start_uncertain_push(self, body="raise SystemExit('lost connection')"):
        env = self.git_wrapper("if args[:1] == ['push']:\n    " + body)
        self.approve()
        started = time.time()
        p = self.fx("land", "5", env=dict(env, GIT_COMMITTER_DATE="2026-01-01T00:00:00Z"), ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("fx land 5", p.stderr)
        self.assertEqual(self.tip(), self.base)
        self.assertEqual(self.st()["issues"]["5"]["state"].lower(), "open")
        record = self.read_journal()
        self.assertEqual((record["base"], record["steps"]), (self.base, []))
        self.assertGreaterEqual(record["time"], started)
        self.assertLessEqual(record["time"], time.time())
        return record

    def test_killed_push_keeps_journal(self):
        """A killed Git process has an uncertain outcome even when the branch still shows the base."""
        self.change()
        self.start_uncertain_push("os.kill(os.getpid(), 9)")

    def test_remote_refusal_clears_journal(self):
        """An explicit server-side reply that rejects the ref leaves no unresolved push to recover."""
        self.change()
        self.approve()
        hook = "origin.git/hooks/pre-receive"
        self.write(hook, "#!/bin/sh\nexit 1\n")
        os.chmod(os.path.join(self.dir, hook), 0o700)
        self.refused("push did not land")

    def detached_receive_pack(self):
        """Run the bare origin's receive-pack in its own session to model a remote server surviving client timeout."""
        path = os.path.join(self.dir, "bin/receive-pack")
        self.write("bin/receive-pack", f"#!{sys.executable}\nimport os, signal, sys\n"
                   "signal.signal(signal.SIGTERM, signal.SIG_IGN)\nos.setsid()\n"
                   f"os.execv({shutil.which('git')!r}, [{shutil.which('git')!r}, 'receive-pack', *sys.argv[1:]])\n")
        os.chmod(path, 0o755)
        self.git("config", "remote.origin.receivepack", path)

    def test_timed_out_push_that_lands_late_is_recovered(self):
        """A slow receive hook can finish the first push after fx times out; recovery sends no second push."""
        self.detached_receive_pack()
        self.change()
        self.approve()
        hook = "origin.git/hooks/pre-receive"
        started, release = (os.path.join(self.dir, name) for name in ("receive-started", "receive-release"))
        self.write(hook, f"#!{sys.executable}\nimport os, sys, time\n"
                   f"with open({started!r}, 'a') as f:\n    f.write(sys.stdin.read())\n"
                   "for _ in range(400):\n"
                   f"    if os.path.exists({release!r}):\n        sys.exit(0)\n"
                   "    time.sleep(0.02)\nraise SystemExit(1)\n")
        os.chmod(os.path.join(self.dir, hook), 0o700)
        try:
            p = self.fx("land", "5", env={"FX_PUSH_TIMEOUT": "3.0"}, ok=None)
            self.assertTrue(os.path.exists(started), p.stdout + p.stderr)
            self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
            self.assertIn("fx land 5", p.stderr)
            self.assertEqual(self.tip(), self.base)
            self.assertEqual(self.st()["issues"]["5"]["state"].lower(), "open")
            commit = self.read_journal()["commit"]
        finally:
            self.write("receive-release", "")
            for _ in range(200):
                if self.tip() != self.base:
                    break
                time.sleep(0.02)
        self.assertEqual(self.tip(), commit)
        env = self.git_wrapper("if args[:1] == ['push']:\n    raise SystemExit('unexpected second push')")
        self.fx("land", "5", env=env)
        self.assertEqual(self.tip("main^"), self.base)
        self.assertEqual(self.tip(), commit)
        self.assertEqual(self.st()["issues"]["5"]["state"], "closed")
        with open(started) as f:
            self.assertEqual(len(f.read().splitlines()), 1)

    def test_uncertain_push_at_same_base_reuses_commit_after_fresh_approval(self):
        """A retry at the same base needs approval and reuses the identical commit even at a new time."""
        self.change()
        saved = self.start_uncertain_push()
        p = self.fx("land", "5", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("owner confirmation", p.stderr)
        self.assertEqual(self.read_journal(), saved)
        self.approve()
        env = self.git_wrapper(f"if args[:1] == ['push']:\n"
                               f"    assert args[-1].split(':', 1)[0] == {saved['commit']!r}")
        self.fx("land", "5", env=dict(env, GIT_COMMITTER_DATE="2026-01-02T00:00:00Z"))
        self.assertEqual(self.tip(), saved["commit"])
        self.assertEqual(self.st()["issues"]["5"]["state"], "closed")

    def test_uncertain_push_with_changed_tree_or_message_waits_then_starts_fresh(self):
        """At the old base, changing the tree or message waits ten minutes before a fresh landing can proceed."""
        self.change()
        saved = self.start_uncertain_push()
        for changed in ("message", "tree"):
            with self.subTest(changed=changed):
                if changed == "tree":
                    self.change("docs/second.md", "another change\n")
                    self._plain(5)
                else:
                    issue = dict(self.st()["issues"]["5"], title="new title")
                    self.patch_state(issues={"5": issue})
                self.approve()
                for flags in (("--check",), ()):
                    p = self.fx("land", "5", *flags, ok=None)
                    self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                    self.assertIn("10 minutes", p.stderr)
                    self.assertEqual(self.read_journal(), saved)
                    self.assertEqual(self.tip(), self.base)
                    self.assertEqual(self.st()["issues"]["5"]["state"].lower(), "open")
        self.write(os.path.relpath(self.journal, self.dir), json.dumps(dict(saved, time=time.time() - 601)))
        self.approve()
        self.fx("land", "5")
        self.assertNotEqual(self.tip(), saved["commit"])
        self.assertEqual(self.tip("main^"), self.base)
        self.assertEqual(self.st()["issues"]["5"]["state"], "closed")

    def test_timed_out_retry_resets_wait_from_latest_push(self):
        """A timed-out retry refreshes the wait from the latest push so a different change cannot replace it."""
        self.detached_receive_pack()
        self.change()
        saved = self.start_uncertain_push()
        old_time = time.time() - 599
        self.write(os.path.relpath(self.journal, self.dir), json.dumps(dict(saved, time=old_time)))
        hook = "origin.git/hooks/pre-receive"
        started, release, seen = (os.path.join(self.dir, name) for name in ("receive-started", "receive-release", "seen-time"))
        self.write(hook, f"#!{sys.executable}\nimport json, os, sys, time\n"
                   f"with open({self.journal!r}) as f, open({seen!r}, 'w') as out:\n"
                   "    out.write(str(json.load(f)['time']))\n"
                   f"with open({started!r}, 'a') as f:\n    f.write(sys.stdin.read())\n"
                   "for _ in range(1500):\n"
                   f"    if os.path.exists({release!r}):\n        sys.exit(0)\n"
                   "    time.sleep(0.02)\nraise SystemExit(1)\n")
        os.chmod(os.path.join(self.dir, hook), 0o700)
        try:
            self.approve()
            retry_started = time.time()
            p = self.fx("land", "5", env={"FX_PUSH_TIMEOUT": "3.0"}, ok=None)
            self.assertTrue(os.path.exists(started), p.stdout + p.stderr)
            self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
            self.assertIn("fx land 5", p.stderr)
            self.assertEqual(self.tip(), self.base)
            self.assertEqual(self.st()["issues"]["5"]["state"].lower(), "open")
            retry_record = self.read_journal()
            self.assertEqual(retry_record["commit"], saved["commit"])
            self.assertGreaterEqual(retry_record["time"], retry_started)
            with open(seen) as f:
                self.assertGreaterEqual(float(f.read()), retry_started)
            while time.time() < old_time + 601:
                time.sleep(0.05)
            self.change("docs/second.md", "different change\n")
            self.approve()
            for flags in (("--check",), ()):
                p = self.fx("land", "5", *flags, ok=None)
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertIn("latest push", p.stderr)
                self.assertEqual(self.read_journal(), retry_record)
                self.assertEqual(self.tip(), self.base)
                self.assertEqual(self.st()["issues"]["5"]["state"].lower(), "open")
        finally:
            self.write("receive-release", "")
            for _ in range(200):
                if self.tip() != self.base:
                    break
                time.sleep(0.02)
        self.assertEqual(self.tip(), saved["commit"])
        env = self.git_wrapper("if args[:1] == ['push']:\n    raise SystemExit('unexpected second push')")
        finish = self.fx("land", "5", env=env, ok=None)
        self.assertEqual(finish.returncode, 1, finish.stdout + finish.stderr)
        self.assertIn("not landed", finish.stderr)
        self.assertEqual(self.tip("main^"), self.base)
        self.assertEqual(self.tip(), saved["commit"])
        self.assertEqual(self.st()["issues"]["5"]["state"], "closed")
        with open(started) as f:
            self.assertEqual(len(f.read().splitlines()), 1)

    def test_refused_retry_keeps_young_journal_time_and_clears_old_journal(self):
        """A definite refusal keeps a young earlier push's wait time and clears an expired one."""
        self.change()
        saved = self.start_uncertain_push()
        young = dict(saved, time=time.time() - 300)
        self.write(os.path.relpath(self.journal, self.dir), json.dumps(young))
        seen = os.path.join(self.dir, "seen-time")
        hook = "origin.git/hooks/pre-receive"
        self.write(hook, f"#!{sys.executable}\nimport json, sys\n"
                   f"with open({self.journal!r}) as f, open({seen!r}, 'w') as out:\n"
                   "    out.write(str(json.load(f)['time']))\n"
                   "sys.exit(1)\n")
        os.chmod(os.path.join(self.dir, hook), 0o700)
        self.approve()
        retry_started = time.time()
        p = self.fx("land", "5", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("refused", p.stderr)
        self.assertIn("unresolved", p.stderr)
        self.assertIn("fx land 5", p.stderr)
        self.assertEqual(self.tip(), self.base)
        self.assertEqual(self.st()["issues"]["5"]["state"].lower(), "open")
        with open(seen) as f:
            self.assertGreaterEqual(float(f.read()), retry_started)
        self.assertEqual(self.read_journal(), young)
        self.write(os.path.relpath(self.journal, self.dir), json.dumps(dict(saved, time=time.time() - 601)))
        self.approve()
        self.refused("push did not land")

    def test_uncertain_push_with_advanced_origin_is_rejudged(self):
        """If origin advanced without the commit, the old journal is discarded only by a real run."""
        self.change()
        saved = self.start_uncertain_push()
        self.advance()
        advanced = self.tip()
        preview = self.fx("land", "5", "--check")
        self.assertIn("would be rebased", preview.stdout)
        self.assertEqual(self.read_journal(), saved)
        p = self.fx("land", "5", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("owner confirmation", p.stderr)
        self.assertFalse(os.path.exists(self.journal))
        self.assertEqual(self.tip(), advanced)
        self.approve()
        self.fx("land", "5")
        self.assertEqual(self.tip("main^"), advanced)
        self.assertEqual(self.st()["issues"]["5"]["state"], "closed")

    def test_landed_commit_missing_names_journal_and_recovery(self):
        """A finished landing that left the default branch names the journal and a way to resolve it."""
        self.change()
        self.approve()
        self.fx("land", "5")
        commit = self.tip()
        self.git("--git-dir", self.bare, "update-ref", "refs/heads/main", self.base)
        p = self.fx("land", "5", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn(self.journal, p.stderr)
        self.assertIn("restore", p.stderr)
        self.assertIn(commit, p.stderr)
        self.assertEqual(self.tip(), self.base)
        self.assertEqual(self.st()["issues"]["5"]["state"], "closed")

    def assert_pre_push_token(self, hook_check, push_check, env=None):
        self.change()
        self.approve()
        self.git("config", "core.hooksPath", "custom-hooks")
        self.write("custom-hooks/pre-push", f"#!/bin/sh\n{hook_check} || exit 97\ntouch original-hook-ran\n")
        os.chmod(os.path.join(self.dir, "custom-hooks/pre-push"), 0o700)
        git_env = self.git_wrapper(f"if args[:1] == ['push']:\n    assert {push_check}")
        self.fx("land", "5", env={**git_env, **(env or {})})
        self.assertTrue(os.path.exists(os.path.join(self.dir, "original-hook-ran")))

    def test_selected_token_is_available_to_git_but_not_the_original_hook(self):
        """Git receives the selected token and the user's original pre-push hook receives neither token."""
        self.patch_state(**account_state())
        self.write("xdg/software-factory/preferences.json", '{"github":{"user":"acme"}}')
        self.assert_pre_push_token('[ -z "${GH_TOKEN+x}" ] && [ -z "${GITHUB_TOKEN+x}" ]',
                                   "os.environ.get('GH_TOKEN') == 'fake-owner-token'")

    def test_original_hook_keeps_user_exported_tokens(self):
        """Both credential variables exported by the user pass through to the original hook verbatim."""
        self.patch_state(**account_state())
        self.assert_pre_push_token('[ "$GH_TOKEN" = fake-owner-token ] && [ "$GITHUB_TOKEN" = user-export ]',
                                   "os.environ.get('GH_TOKEN') == 'fake-owner-token'",
                                   {"GH_TOKEN": "fake-owner-token", "GITHUB_TOKEN": "user-export"})

    def test_land_honors_original_pre_push_hook(self):
        """The exact-base push still runs an installed hook and honors its refusal."""
        self.change()
        self.approve()
        self.git("config", "core.hooksPath", "custom-hooks")
        self.write("custom-hooks/pre-push", "#!/bin/sh\n"
                   "git config --get core.hooksPath > original-hook-path\ncat > original-hook-input\nexit 1\n")
        os.chmod(os.path.join(self.dir, "custom-hooks/pre-push"), 0o700)
        self.refused("push")
        with open(os.path.join(self.dir, "original-hook-path")) as f:
            self.assertEqual(f.read().strip(), "custom-hooks")
        with open(os.path.join(self.dir, "original-hook-input")) as f:
            self.assertEqual(f.read().split()[-2:], ["refs/heads/main", self.base])

    def test_reopened_issue_with_new_commits_lands_again(self):
        """A finished journal answers already landed only when HEAD has nothing new."""
        self.change()
        self.approve()
        self.fx("land", "5")
        first = self.tip()
        first_journal = self.read_journal()
        self.git("switch", "-q", "-c", "reopen", "origin/main")
        self.change("docs/more.md", "more\n", "follow-up #5")
        # Closed issue with new commits runs normal checks and refuses instead of claiming already landed
        self.approve()
        for flags in (("--check",), ()):
            p = self.fx("land", "5", *flags, ok=None)
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertIn("must be open", p.stderr)
            self.assertNotIn("already landed", p.stdout + p.stderr)
            self.assertEqual(self.tip(), first)
            self.assertEqual(self.read_journal(), first_journal)
        # Reopen issue: preview and refusal keep the old journal on disk until the new push
        os.unlink(os.path.join(self.dir, self.note))
        self._plain(5, state="OPEN")
        preview = self.fx("land", "5", "--check")
        self.assertIn("docs/more.md", preview.stdout)
        self.assertNotIn("already landed", preview.stdout)
        self.assertEqual(self.read_journal(), first_journal)
        refused = self.fx("land", "5", ok=None)
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("owner confirmation", refused.stderr)
        self.assertEqual(self.read_journal(), first_journal)
        self.approve()
        self.fx("land", "5")
        second = self.tip()
        self.assertNotEqual(second, first)
        self.assertEqual(self.tip("main^"), first)
        self.assertEqual(self.read_journal()["commit"], second)
        self.assertEqual(self.st()["issues"]["5"]["state"], "closed")
        # Reopen with nothing new (same tree, or empty base..HEAD) still reports already landed
        self._plain(5, state="OPEN")
        self.assertEqual(self.fx("land", "5").stdout.strip(), "already landed")
        self.git("switch", "-q", "-c", "empty-reopen", "origin/main")
        self.assertEqual(self.fx("land", "5").stdout.strip(), "already landed")

    def test_open_steps_with_new_commits_finishes_then_exits_one(self):
        """With steps still open and new commits on HEAD, preview and run flag unlanded commits and exit 1."""
        self.change()
        self.patch_state(close_fail=[5])
        self.approve()
        p = self.fx("land", "5", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        landed_commit = self.tip()
        self.git("switch", "-q", "-c", "extra", "origin/main")
        self.change("docs/more.md", "more\n", "follow-up #5")
        preview = self.fx("land", "5", "--check", ok=None)
        self.assertEqual(preview.returncode, 1, preview.stdout + preview.stderr)
        self.assertIn("fx land 5", preview.stdout)
        self.assertIn("not landed", preview.stderr)
        self.assertEqual(self.read_journal()["steps"], ["report"])
        self.assertEqual(self.st()["issues"]["5"]["state"].lower(), "open")
        self.patch_state(close_fail=[])
        env = self.git_wrapper("if args[:1] == ['push']:\n    raise SystemExit('unexpected second push')")
        finish = self.fx("land", "5", env=env, ok=None)
        self.assertEqual(finish.returncode, 1, finish.stdout + finish.stderr)
        self.assertIn("not landed", finish.stderr)
        self.assertEqual(self.tip(), landed_commit)
        self.assertEqual(self.st()["issues"]["5"]["state"], "closed")
        self.assertEqual(self.read_journal()["steps"], ["report", "close", "card"])

    def test_note_requires_matching_session_and_stays_intact_on_mismatch(self):
        """Missing, empty or foreign CLAUDE_CODE_SESSION_ID ignores the note without consuming it."""
        self.change()
        self.approve()
        note_path = os.path.join(self.dir, self.note)
        for env in ({"CLAUDE_CODE_SESSION_ID": None}, {"CLAUDE_CODE_SESSION_ID": ""},
                    {"CLAUDE_CODE_SESSION_ID": "   "}, {"CLAUDE_CODE_SESSION_ID": "other"}):
            with self.subTest(env=env):
                self.refused("owner", env=env)
                self.assertTrue(os.path.isfile(note_path))
        code, out = self.terminal_land(b"55\n", env={"CLAUDE_CODE_SESSION_ID": "other"})
        self.assertEqual(code, 1, out)
        self.assertTrue(os.path.isfile(note_path))
        self.fx("land", "5")
        self.assertFalse(os.path.exists(note_path))
        self.assertNotEqual(self.tip(), self.base)

    def test_quick_refuses_missing_or_mismatched_local_check_base(self):
        """Quick landing requires local-check's base to match the merge base with origin/<default>."""
        self.quick()
        marker_path = os.path.join(self.dir, ".factory/runs/local/5.json")
        with open(marker_path, encoding="utf-8") as f:
            data = json.load(f)
        del data["base"]
        self.write(".factory/runs/local/5.json", json.dumps(data))
        self.refused("fx local-check", "--check")
        # End-to-end reproduction: plan/x sits on the first commit so local-check covers only the second file
        os.unlink(marker_path)
        self.git("branch", "plan/x")
        first = self.head()
        self.change("src/b.py", "value = 2\n")
        self.write("review.json", json.dumps({"sha": self.head(), "findings": []}))
        self.write("qa.json", json.dumps({"sha": self.head(), "checks": [{"status": "pass", "name": "tests"}]}))
        self.fx("local-check", "5", "--review", "review.json", "--qa", "qa.json")
        with open(marker_path, encoding="utf-8") as f:
            self.assertEqual(json.load(f).get("base"), first)
        self.refused("fx local-check", "--check")
        self.git("branch", "-D", "plan/x")
        p = self.fx("local-check", "5", "--review", "review.json", "--qa", "qa.json", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("default branch", p.stderr)
        self.write("review.json", json.dumps({"sha": self.head(), "findings": [], "summary": "full diff"}))
        self.write("qa.json", json.dumps({"sha": self.head(), "summary": "full diff",
                                          "checks": [{"status": "pass", "name": "tests"}]}))
        self.fx("local-check", "5", "--review", "review.json", "--qa", "qa.json")
        self.approve()
        self.fx("land", "5")
        self.assertNotEqual(self.tip(), self.base)

    def test_nested_protected_paths_refuse(self):
        """Nested .claude/, .github/ and .factory/ segments block landing in any letter case."""
        for path in ("docs/.claude/rules.md", "packages/app/.GiTHub/note.md", "sub/.FACTORY/x.md"):
            with self.subTest(path=path):
                self.git("reset", "--hard", self.base)
                self.change(path)
                self.refused("protected path", "--check")

    def assert_pid_gone(self, pid, timeout=5.0):
        deadline = time.monotonic() + timeout
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            if time.monotonic() >= deadline:
                self.fail(f"child process {pid} is still alive after {timeout:g}s")
            time.sleep(0.01)

    def wait_for_file(self, path, timeout=20.0, message="expected file did not appear"):
        deadline = time.monotonic() + timeout
        while not os.path.isfile(path):
            if time.monotonic() >= deadline:
                self.fail(f"{message} within {timeout:g}s")
            time.sleep(0.02)

    def test_pre_push_timeout_defaults_message_and_stops_children(self):
        """A repo pre-push hook gets a 10-minute default; timeouts name FX_PUSH_TIMEOUT and kill child groups."""
        mod = _load_fx_module("fx_push_timeout")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FX_PUSH_TIMEOUT", None)
            self.assertEqual(mod._land_push_timeout(False), 60.0)
            self.assertEqual(mod._land_push_timeout(True), 600.0)
            os.environ["FX_PUSH_TIMEOUT"] = "12.5"
            self.assertEqual(mod._land_push_timeout(False), 12.5)
            self.assertEqual(mod._land_push_timeout(True), 12.5)
        self.change()
        self.approve()
        self.git("config", "core.hooksPath", "custom-hooks")
        pid_file = os.path.join(self.dir, "grandchild.pid")
        self.write("custom-hooks/pre-push", f"#!/bin/sh\n(trap '' TERM; exec sleep 30) &\nchild=$!\n"
                   f"echo $child > {pid_file}.tmp && mv {pid_file}.tmp {pid_file}\nwait\n")
        os.chmod(os.path.join(self.dir, "custom-hooks/pre-push"), 0o700)
        child_pid = None
        try:
            started = time.monotonic()
            p = self.fx("land", "5", env={"FX_PUSH_TIMEOUT": "2.0"}, ok=None)
            elapsed = time.monotonic() - started
            self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
            self.assertLess(elapsed, 20, p.stderr)
            self.assertIn("FX_PUSH_TIMEOUT", p.stderr)
            self.assertIn("pre-push", p.stderr)
            self.assertIn("includes", p.stderr)
            self.assertNotIn("may still be running", p.stderr)
            self.assertTrue(os.path.isfile(pid_file))
            with open(pid_file) as f:
                child_pid = int(f.read().strip())
            self.assert_pid_gone(child_pid)
        finally:
            if child_pid is not None:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        # Without a repository pre-push hook, timeout still names FX_PUSH_TIMEOUT and does not blame a hook
        os.unlink(self.journal)
        self.git("config", "--unset", "core.hooksPath")
        hook = "origin.git/hooks/pre-receive"
        self.write(hook, "#!/bin/sh\nsleep 30\n")
        os.chmod(os.path.join(self.dir, hook), 0o700)
        self.approve()
        p = self.fx("land", "5", env={"FX_PUSH_TIMEOUT": "0.5"}, ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("FX_PUSH_TIMEOUT", p.stderr)
        self.assertNotIn("pre-push", p.stderr)

    def test_sigint_during_slow_pre_push_stops_children_and_keeps_journal(self):
        """Interrupting fx during a slow pre-push hook stops git's process group and keeps the journal."""
        self.change()
        self.approve()
        self.git("config", "core.hooksPath", "custom-hooks")
        pid_file = os.path.join(self.dir, "sigint-child.pid")
        self.write("custom-hooks/pre-push", f"#!/bin/sh\nsleep 30 &\nchild=$!\n"
                   f"echo $child > {pid_file}.tmp && mv {pid_file}.tmp {pid_file}\nwait\n")
        os.chmod(os.path.join(self.dir, "custom-hooks/pre-push"), 0o700)
        env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN", "FX_DELEGATED")}
        env.update(XDG_CONFIG_HOME=os.path.join(self.dir, "xdg"), FX_GH=FAKE, FAKE_GH_STATE=self.state,
                   FX_WRITE_DELAY="0", FX_CLOSE_WAIT="0", CLAUDE_CODE_SESSION_ID="abc")
        child_pid = None
        proc = subprocess.Popen([sys.executable, FX, "land", "5"], cwd=self.dir, env=env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.wait_for_file(pid_file, message="pre-push hook did not start")
            with open(pid_file) as f:
                child_pid = int(f.read().strip())
            proc.send_signal(signal.SIGINT)
            proc.communicate(timeout=20)
            self.assertNotEqual(proc.returncode, 0)
            self.assert_pid_gone(child_pid)
            self.assertTrue(os.path.isfile(self.journal))
            self.assertEqual(self.read_journal()["steps"], [])
            self.assertEqual(self.tip(), self.base)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
            if child_pid is not None:
                try:
                    os.killpg(os.getpgid(child_pid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_sigterm_and_sighup_during_slow_pre_push_stop_children_and_keep_journal(self):
        """SIGTERM/SIGHUP stop the push group, exit 128+sig without traceback, keep journal, and respect nohup."""
        import threading
        self.change()
        env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN", "FX_DELEGATED")}
        env.update(XDG_CONFIG_HOME=os.path.join(self.dir, "xdg"), FX_GH=FAKE, FAKE_GH_STATE=self.state,
                   FX_WRITE_DELAY="0", FX_CLOSE_WAIT="0", CLAUDE_CODE_SESSION_ID="abc")
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(sig=sig):
                self.git("config", "core.hooksPath", "custom-hooks")
                pid_file = os.path.join(self.dir, f"sig-{int(sig)}.pid")
                self.write("custom-hooks/pre-push", f"#!/bin/sh\n(trap '' TERM; exec sleep 30) &\nchild=$!\n"
                           f"echo $child > {pid_file}.tmp && mv {pid_file}.tmp {pid_file}\nwait\n")
                os.chmod(os.path.join(self.dir, "custom-hooks/pre-push"), 0o700)
                self.approve()
                child_pid = None
                proc = subprocess.Popen([sys.executable, FX, "land", "5"], cwd=self.dir, env=env,
                                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True, preexec_fn=lambda s=sig: signal.signal(s, signal.SIG_DFL))
                try:
                    self.wait_for_file(pid_file, message="pre-push hook did not start")
                    with open(pid_file) as f:
                        child_pid = int(f.read().strip())
                    proc.send_signal(sig)
                    _, err = proc.communicate(timeout=20)
                    self.assertEqual(proc.returncode, 128 + int(sig), err)
                    self.assertNotIn("Traceback", err)
                    self.assert_pid_gone(child_pid)
                    self.assertTrue(os.path.isfile(self.journal))
                    self.assertEqual(self.read_journal()["steps"], [])
                    self.assertEqual(self.tip(), self.base)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.communicate()
                    if child_pid is not None:
                        try:
                            os.killpg(os.getpgid(child_pid), signal.SIGKILL)
                        except (ProcessLookupError, PermissionError):
                            pass
                        try:
                            os.kill(child_pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
        # Subsequent landing with the slow hook removed can go on from the kept journal
        self.git("config", "--unset", "core.hooksPath")
        # Also verify nohup (ignored SIGHUP stays ignored) and non-main thread safety
        hook_file = os.path.join(self.dir, "nohup-started")
        self.git("config", "core.hooksPath", "custom-hooks")
        self.write("custom-hooks/pre-push", f"#!/bin/sh\n: > {hook_file}\nsleep 0.5\n")
        os.chmod(os.path.join(self.dir, "custom-hooks/pre-push"), 0o700)
        self.approve()
        proc = subprocess.Popen([sys.executable, FX, "land", "5"], cwd=self.dir, env=env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN))
        try:
            self.wait_for_file(hook_file, message="nohup pre-push hook did not start")
            proc.send_signal(signal.SIGHUP)
            out, err = proc.communicate(timeout=20)
            self.assertEqual(proc.returncode, 0, out + err)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertEqual(self.st()["issues"]["5"]["state"], "closed")
        mod = _load_fx_module("fx_thread_push")
        errors = []
        def run_in_thread():
            try:
                p = mod._run_land_push([sys.executable, "-c", "print('ok')"], {}, 20, "timed out")
                if p.returncode != 0 or p.stdout.strip() != "ok":
                    errors.append(p)
            except BaseException as e:
                errors.append(e)
        t = threading.Thread(target=run_in_thread)
        t.start()
        t.join(timeout=20)
        self.assertFalse(t.is_alive())
        self.assertEqual(errors, [])

    def test_signal_during_popen_stops_child_restores_handlers_and_raises(self):
        """Signals arriving during Popen or stop never leak children, never get lost, and restore earlier handlers."""
        mod = _load_fx_module("fx_popen_signal")
        real_popen = subprocess.Popen
        orig_handlers = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)}
        try:
            for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
                with self.subTest(sig=sig):
                    sentinel = signal.default_int_handler if sig == signal.SIGINT else (lambda s, f: None)
                    signal.signal(sig, sentinel)
                    pid_file = os.path.join(self.dir, f"popen-sig-{int(sig)}.pid")
                    cmd = ["/bin/sh", "-c", f"(trap '' TERM; exec sleep 30) & child=$!; "
                           f"echo $child > {pid_file}.tmp && mv {pid_file}.tmp {pid_file}; wait"]
                    started, child_pid = [], None

                    def popen_then_signal(*args, **kwargs):
                        p = real_popen(*args, **kwargs)
                        started.append(p)
                        self.wait_for_file(pid_file, message="popen child did not start")
                        os.kill(os.getpid(), sig)
                        return p

                    try:
                        expected = KeyboardInterrupt if sig == signal.SIGINT else mod._LandPushSignal
                        with mock.patch.object(mod, "gh_env", return_value={}), \
                                mock.patch.object(mod, "_lock_gh_account"), \
                                mock.patch.object(mod.subprocess, "Popen", side_effect=popen_then_signal):
                            with self.assertRaises(expected) as cm:
                                mod._run_land_push(cmd, {}, 20, "timed out")
                        if sig != signal.SIGINT:
                            self.assertEqual(cm.exception.signum, int(sig))
                        self.assertIs(signal.getsignal(sig), sentinel)
                        self.assertTrue(os.path.isfile(pid_file))
                        with open(pid_file) as f:
                            child_pid = int(f.read().strip())
                        self.assertIsNotNone(started[0].poll())
                        self.assert_pid_gone(child_pid)
                    finally:
                        for p in started:
                            if p.poll() is None:
                                try:
                                    os.killpg(p.pid, signal.SIGKILL)
                                except (ProcessLookupError, PermissionError):
                                    pass
                                p.wait(timeout=5)
                        if child_pid is not None:
                            try:
                                os.kill(child_pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
            # Ignored SIGINT stays ignored
            signal.signal(signal.SIGINT, signal.SIG_IGN)

            def popen_with_ignored_sigint(*args, **kwargs):
                p = real_popen(*args, **kwargs)
                os.kill(os.getpid(), signal.SIGINT)
                return p

            with mock.patch.object(mod, "gh_env", return_value={}), \
                    mock.patch.object(mod, "_lock_gh_account"), \
                    mock.patch.object(mod.subprocess, "Popen", side_effect=popen_with_ignored_sigint):
                p = mod._run_land_push([sys.executable, "-c", "print('ok')"], {}, 20, "timed out")
            self.assertEqual((p.returncode, p.stdout.strip()), (0, "ok"))
            self.assertEqual(signal.getsignal(signal.SIGINT), signal.SIG_IGN)
            # Missing binary error stays unchanged when no signal came
            signal.signal(signal.SIGINT, signal.default_int_handler)
            with mock.patch.object(mod, "gh_env", return_value={}), \
                    mock.patch.object(mod, "_lock_gh_account"):
                with self.assertRaises(FileNotFoundError):
                    mod._run_land_push(["/nonexistent/fx-missing-git"], {}, 20, "timed out")
            self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
            # Signal arriving while stopping after a timeout is not lost
            sentinel_term = lambda s, f: None
            signal.signal(signal.SIGTERM, sentinel_term)
            real_stop = mod._stop_land_push

            def stop_then_signal(proc):
                real_stop(proc)
                os.kill(os.getpid(), signal.SIGTERM)

            with mock.patch.object(mod, "gh_env", return_value={}), \
                    mock.patch.object(mod, "_lock_gh_account"), \
                    mock.patch.object(mod, "_stop_land_push", side_effect=stop_then_signal):
                with self.assertRaises(mod._LandPushSignal) as cm:
                    mod._run_land_push([sys.executable, "-c", "import time; time.sleep(30)"], {}, 0.2, "timed out")
            self.assertEqual(cm.exception.signum, int(signal.SIGTERM))
            self.assertIs(signal.getsignal(signal.SIGTERM), sentinel_term)
        finally:
            for s, h in orig_handlers.items():
                signal.signal(s, h)

    def test_reopened_docs_rebase_is_undone_if_landing_fails_before_new_journal(self):
        """After a reopen, an error after docs rebase and before writing the new journal still restores HEAD."""
        self.change()
        self.approve()
        self.fx("land", "5")
        self.base = self.tip()
        first_journal = self.read_journal()
        self._plain(5, state="OPEN")
        self.git("switch", "-q", "-c", "reopen-behind", "origin/main")
        self.change("docs/more.md", "more\n", "follow-up #5")
        head_before = self.head()
        self.advance("docs/upstream.md")
        env = self.git_wrapper("if args[:1] == ['commit-tree']:\n    raise SystemExit('simulated commit-tree failure')")
        self.approve()
        p = self.fx("land", "5", env=env, ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertEqual(self.head(), head_before)
        self.assertEqual(self.read_journal(), first_journal)
        self.assertEqual(self.git("status", "--porcelain", "-uno").stdout, "")

    def test_commit_title_breaks_github_closing_keywords(self):
        """Closing keywords with issue references are broken while keeping the title readable and trailing (#N)."""
        close_re = re.compile(
            r"\b(?:close[ds]?|fix(?:e[ds])?|resolve[ds]?):?\s+"
            r"(?:(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#\d+\b|gh-\d+\b|https?://\S+/issues/\d+\b)",
            re.I,
        )
        raw = ("Follow-up: fixes #40, fixes GH-40, Close: #41, resolved acme/app#42, "
               "CLOSED https://github.com/acme/app/issues/43, Fix [skip ci] #44, prefix #45")
        state = self.st()
        state["issues"]["5"]["title"] = raw
        self.patch_state(issues=state["issues"])
        self.change()
        self.approve()
        self.fx("land", "5")
        title = self.git("--git-dir", self.bare, "log", "-1", "--format=%B", "main").stdout.strip()
        self.assertTrue(title.endswith(" (#5)"), title)
        self.assertIsNone(close_re.search(title), title)
        for token in ("#40", "GH-40", "#41", "acme/app#42", "https://github.com/acme/app/issues/43", "#44", "prefix #45"):
            self.assertIn(token, title)

    def test_docs_rebase_works_without_no_update_refs_flag(self):
        """Docs rebase uses -c rebase.updateRefs=false instead of git 2.38's --no-update-refs flag."""
        self.advance()
        self.change()
        self.git("branch", "stacked", "HEAD")
        stacked_before = self.head()
        self.git("config", "rebase.updateRefs", "true")
        log_path = os.path.join(self.dir, "rebase-args.json")
        env = self.git_wrapper(
            "if 'rebase' in args:\n"
            f"    import json\n    open({log_path!r}, 'w').write(json.dumps(args))\n"
            "    if '--no-update-refs' in args:\n"
            "        raise SystemExit('error: unknown option `no-update-refs\\'')\n"
        )
        self.approve()
        self.fx("land", "5", env=env)
        with open(log_path) as f:
            rebase_args = json.load(f)
        self.assertIn("rebase.updateRefs=false", rebase_args)
        self.assertNotIn("--no-update-refs", rebase_args)
        self.assertEqual(self.git("rev-parse", "stacked").stdout.strip(), stacked_before)

    def test_m1_slurp_error_free_plan_and_mixed_pages(self):
        """Slurped single-object Free-plan 403 means no rule; mixed data or multiple items stay unreadable."""
        self.change()
        self.patch_state(free_private=True)
        self.fx("land", "5", "--check")
        upgrade = {"message": "Upgrade to GitHub Pro or make this repository public to enable this feature.",
                   "status": "403"}
        stderr_403 = f"gh: {upgrade['message']} (HTTP 403)"
        for label, body, err in (
            ("page plus error", [[{"type": "deletion"}], upgrade], stderr_403),
            ("two error objects", [upgrade, upgrade], stderr_403),
            ("nested list", [[upgrade]], stderr_403),
            ("wrong status in array", [{**upgrade, "status": "404"}], f"gh: {upgrade['message']} (HTTP 404)"),
            ("wrong message in array", [{"message": "Forbidden", "status": "403"}], "gh: Forbidden (HTTP 403)"),
        ):
            with self.subTest(label=label):
                self.patch_state(free_private=False, branch_rules_raw_error=[body, err])
                self.refused("rulesets", "--check")

    def test_m2_ssh_command_respects_core_sshcommand_and_git_ssh(self):
        """core.sshCommand and GIT_SSH are preserved; BatchMode default applies only when none are set."""
        ssh_log = os.path.join(self.dir, "ssh.log")
        plain_ssh = os.path.join(self.dir, "sshbin", "ssh")
        custom_ssh = os.path.join(self.dir, "sshbin", "custom-ssh")
        self.write("sshbin/ssh", f"#!/bin/sh\necho \"plain:$*\" >> {ssh_log}\nexit 255\n")
        self.write("sshbin/custom-ssh", f"#!/bin/sh\necho \"custom:$*\" >> {ssh_log}\nexit 255\n")
        os.chmod(plain_ssh, 0o755)
        os.chmod(custom_ssh, 0o755)
        self.git("remote", "set-url", "origin", "git@github.com:acme/app.git")
        subprocess.run(["git", "config", "--unset-all", f"url.{self.bare}.insteadOf"], cwd=self.dir)
        base_env = {"PATH": os.path.dirname(plain_ssh) + os.pathsep + os.environ["PATH"],
                    "GIT_SSH_COMMAND": None, "GIT_SSH": None}

        # 1. core.sshCommand configured -> used by both land fetch and default_ref (settings)
        self.git("config", "core.sshCommand", custom_ssh)
        for cmd in (("land", "5", "--check"), ("settings",)):
            if os.path.exists(ssh_log):
                os.unlink(ssh_log)
            self.fx(*cmd, ok=None, env=base_env)
            with open(ssh_log) as f:
                lines = f.read().splitlines()
            self.assertTrue(lines and all(line.startswith("custom:") for line in lines), (cmd, lines))

        # 2. GIT_SSH set (without core.sshCommand or GIT_SSH_COMMAND) -> GIT_SSH used, GIT_SSH_COMMAND unset
        self.git("config", "--unset", "core.sshCommand")
        for cmd in (("land", "5", "--check"), ("settings",)):
            if os.path.exists(ssh_log):
                os.unlink(ssh_log)
            self.fx(*cmd, ok=None, env={**base_env, "GIT_SSH": custom_ssh})
            with open(ssh_log) as f:
                lines = f.read().splitlines()
            self.assertTrue(lines and all(line.startswith("custom:") for line in lines), (cmd, lines))

        # 3. None set -> plain ssh with -o BatchMode=yes
        for cmd in (("land", "5", "--check"), ("settings",)):
            if os.path.exists(ssh_log):
                os.unlink(ssh_log)
            self.fx(*cmd, ok=None, env=base_env)
            with open(ssh_log) as f:
                lines = f.read().splitlines()
            self.assertTrue(lines and all(line.startswith("plain:-o BatchMode=yes") for line in lines), (cmd, lines))

    def _start_https_git_server(self, seen, *, upload_tip=None, receive_status=403):
        """Local TLS CONNECT proxy that demands Basic auth, records decoded creds, and answers smart-HTTP."""
        import http.server
        import ssl
        import threading

        cert = os.path.join(self.dir, "server.crt")
        key = os.path.join(self.dir, "server.key")
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", key, "-out", cert, "-days", "1", "-subj", "/CN=github.com",
            "-addext", "subjectAltName=DNS:github.com",
        ], check=True, capture_output=True)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=cert, keyfile=key)

        def pkt(data):
            return f"{len(data) + 4:04x}".encode() + data

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_CONNECT(self):
                self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                self.wfile.flush()
                self.connection = ctx.wrap_socket(self.connection, server_side=True)
                self.rfile = self.connection.makefile("rb", self.rbufsize)
                self.wfile = self.connection.makefile("wb", self.wbufsize)
                self.close_connection = False
                while not self.close_connection:
                    self.handle_one_request()

            def do_GET(self):
                auth = self.headers.get("Authorization", "")
                if not auth:
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="test"')
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                creds = base64.b64decode(auth.split()[1]).decode()
                seen.append((self.path, creds))
                if upload_tip and "service=git-upload-pack" in self.path:
                    body = (pkt(b"# service=git-upload-pack\n") + b"0000"
                            + pkt(f"{upload_tip} refs/heads/main\x00multi_ack\n".encode()) + b"0000")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-git-upload-pack-advertisement")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if receive_status == 200 and "service=git-receive-pack" in self.path:
                    body = (pkt(b"# service=git-receive-pack\n") + b"0000"
                            + pkt(f"{upload_tip} refs/heads/main\x00report-status side-band-64k\n".encode()) + b"0000")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-git-receive-pack-advertisement")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(receive_status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0"))
                if n:
                    self.rfile.read(n)
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        return f"http://127.0.0.1:{server.server_port}", cert

    def test_m3_https_git_uses_selected_account_and_hides_helper_from_pre_push_hook(self):
        """Injected tokens reach HTTPS fetch/ls-remote/push over a competing helper, preserve GIT_CONFIG_COUNT,
        stay out of config/output, and are stripped before the repository's own pre-push hook."""
        seen = []
        proxy_url, cert = self._start_https_git_server(seen, upload_tip=self.base, receive_status=200)
        competing_log = os.path.join(self.dir, "competing.log")
        competing = os.path.join(self.dir, "competing-helper")
        self.write("competing-helper", f"#!/bin/sh\necho \"$1\" >> {competing_log}\n"
                   "printf 'username=keychain-user\\npassword=keychain-pass\\n'\n")
        os.chmod(competing, 0o755)
        gc = os.path.join(self.dir, "global.gitconfig")
        with open(gc, "w") as f:
            f.write(f"[credential]\n\thelper = {competing}\n[http]\n\tsslCAInfo = {cert}\n\tproxy = {proxy_url}\n")

        self.patch_state(**account_state())
        self.write("xdg/software-factory/preferences.json", '{"github":{"user":"acme"}}')
        self.git("remote", "set-url", "origin", "https://github.com/acme/app.git")
        subprocess.run(["git", "config", "--unset", "core.sshCommand"], cwd=self.dir)

        # Preserve a pre-existing GIT_CONFIG_COUNT entry and inspect what git push & repo pre-push hook see
        hook_dump = os.path.join(self.dir, "hook-env.json")
        self.git("config", "core.hooksPath", "custom-hooks")
        self.write("custom-hooks/pre-push",
                   f"#!{sys.executable}\nimport json, os, sys\n"
                   f"open({hook_dump!r}, 'w').write(json.dumps({{k: v for k, v in os.environ.items() "
                   "if k.startswith('GIT_CONFIG_') or k in ('GH_TOKEN', 'GITHUB_TOKEN')}))\n"
                   "sys.exit(0)\n")
        os.chmod(os.path.join(self.dir, "custom-hooks/pre-push"), 0o700)

        git_dump = os.path.join(self.dir, "git-env.jsonl")
        env = self.git_wrapper(
            "if args[:1] in (['fetch'], ['ls-remote'], ['push']):\n"
            f"    import json\n    open({git_dump!r}, 'a').write(json.dumps([args[:1], "
            "{k: v for k, v in os.environ.items() if k.startswith('GIT_CONFIG_')}]) + '\\n')\n"
        )
        env.update(
            GH_HOST="github.com",
            GH_REPO=None,
            GIT_CONFIG_GLOBAL=gc,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="user.signingkey",
            GIT_CONFIG_VALUE_0="keep-me",
        )

        # 1. fetch (via default_ref in fx settings) uses selected account token, never competing helper
        p = self.fx("settings", env=env)
        self.assertTrue(seen, "expected HTTPS fetch request")
        self.assertTrue(all(creds == "acme:fake-owner-token" for _, creds in seen), seen)
        self.assertFalse(os.path.exists(competing_log), "competing helper should not run when fx injects token")
        self.assertNotIn("fake-owner-token", p.stdout + p.stderr)

        # 2. ls-remote + push (via fx land) use selected token; pre-existing GIT_CONFIG_COUNT kept;
        #    token never appears in GIT_CONFIG_*; original pre-push hook sees original GIT_CONFIG_* only
        self.change()
        self.approve()
        seen.clear()
        p = self.fx("land", "5", env=env, ok=None)
        self.assertNotIn("fake-owner-token", p.stdout + p.stderr)
        self.assertTrue(seen, "expected HTTPS ls-remote/push requests")
        self.assertTrue(all(creds == "acme:fake-owner-token" for _, creds in seen), seen)
        self.assertFalse(os.path.exists(competing_log), "competing helper should not run during land")

        with open(git_dump) as f:
            entries = [json.loads(line) for line in f]
        self.assertTrue(entries)
        for subcmd, gcfg in entries:
            self.assertEqual(gcfg.get("GIT_CONFIG_KEY_0"), "user.signingkey", (subcmd, gcfg))
            self.assertEqual(gcfg.get("GIT_CONFIG_VALUE_0"), "keep-me", (subcmd, gcfg))
            self.assertNotIn("fake-owner-token", json.dumps(gcfg))
            keys = [gcfg[f"GIT_CONFIG_KEY_{i}"] for i in range(int(gcfg["GIT_CONFIG_COUNT"]))]
            vals = [gcfg[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(gcfg["GIT_CONFIG_COUNT"]))]
            expected_key = "credential.https://github.com.helper"
            idx = [i for i, k in enumerate(keys) if k == expected_key]
            self.assertEqual(len(idx), 2, (subcmd, keys, vals))
            self.assertEqual(vals[idx[0]], "", (subcmd, vals))
            self.assertTrue(vals[idx[1]].startswith("!") and "auth git-credential" in vals[idx[1]], vals[idx[1]])

        self.assertTrue(os.path.isfile(hook_dump), "original pre-push hook should have run")
        with open(hook_dump) as f:
            hook_env = json.load(f)
        self.assertEqual(hook_env, {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_GLOBAL": gc,
            "GIT_CONFIG_KEY_0": "user.signingkey",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_VALUE_0": "keep-me",
        })

        # 3. No token passed by fx -> nothing injected, competing helper runs as before
        self.write("xdg/software-factory/preferences.json", "{}")
        self.patch_state(**account_state(active_repos=("acme/app",)))
        seen.clear()
        self.fx("settings", env=env)
        self.assertTrue(os.path.exists(competing_log), "competing helper should run when fx injects no token")
        self.assertTrue(any(creds == "keychain-user:keychain-pass" for _, creds in seen), seen)

    def test_land_push_redacts_enterprise_tokens(self):
        mod = _load_fx_module("fx_land_push_redaction")
        cmd = [sys.executable, "-c", "import os, sys; print(os.environ['GH_ENTERPRISE_TOKEN']); "
               "print(os.environ['GITHUB_ENTERPRISE_TOKEN'], file=sys.stderr)"]
        env = {"GH_ENTERPRISE_TOKEN": "test-enterprise-token", "GITHUB_ENTERPRISE_TOKEN": "test-other-token"}
        with mock.patch.object(mod, "gh_env", return_value={}):
            p = mod._run_land_push(cmd, env, 5, "push timed out")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, "<redacted>\n")
        self.assertEqual(p.stderr, "<redacted>\n")

    def test_m4_behind_docs_branch_with_merge_commit_refuses_without_rebasing(self):
        """A behind docs branch containing a merge commit in base..head refuses in --check and run without rebasing."""
        self.change("docs/b.md", "one\n", "add b #5")
        up = self.advance("docs/c.md")
        self.git("merge", "-q", "--no-ff", "--no-commit", "origin/main")
        self.write("docs/b.md", "one\nedited while merging\n")
        self.git("add", "docs/b.md")
        self.git("commit", "-qm", "merge main and refine wording #5")
        with open(os.path.join(up, "docs/d.md"), "w") as f:
            f.write("upstream d\n")
        self.git("-C", up, "add", "docs/d.md")
        self.git("-C", up, "commit", "-qm", "upstream d")
        self.git("-C", up, "push", "-q", "origin", "main")
        head_before = self.head()
        p = self.refused(("merge commit", "by hand"), "--check")
        self.assertNotIn("would be rebased", p.stdout)
        self.assertEqual(self.head(), head_before)
        with open(os.path.join(self.dir, "docs/b.md")) as f:
            self.assertEqual(f.read(), "one\nedited while merging\n")

    def test_minor1_copilot_code_review_ruleset_is_harmless(self):
        """copilot_code_review does not block direct landing; unknown rule types still refuse."""
        self.change()
        self.patch_state(branch_rules_pages=[[{"type": "copilot_code_review"}]])
        self.fx("land", "5", "--check")
        self.patch_state(branch_rules_pages=[[{"type": "copilot_code_review"}, {"type": "unknown_rule_xyz"}]])
        self.refused("unknown_rule_xyz", "--check")

    def test_minor2_classic_protection_404_not_found_says_admin_required(self):
        """Plain 404 Not Found on classic protection still refuses and explains that an admin must land it."""
        self.change()
        self.patch_state(protection_get_error=[404, "Not Found"])
        p = self.refused(("protection", "admin"), "--check")
        self.assertIn("only", (p.stdout + p.stderr).lower())

    def test_land_push_gives_the_chosen_token_only_to_its_own_host(self):
        """git asks the user's own helper for another https host, and that helper may be gh, which hands GH_TOKEN over."""
        mod = _load_fx_module("fx_land_push_host")
        log = os.path.join(self.dir, "push-token.log")
        env = self.git_wrapper("if args[:1] == ['push']:\n"
                               f"    open({log!r}, 'w').write(str(os.environ.get('GH_TOKEN')))\n    sys.exit(0)")
        self.git("remote", "set-url", "origin", "https://github.com/acme/app.git")
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(self.dir)
        for push_to, own in (("https://github.com/", True), ("https://mirror.example/", False),
                             ("https://github.com.evil.example/", False)):
            with self.subTest(push_to=push_to), \
                    mock.patch.dict(os.environ, dict(env, GH_REPO="github.com/acme/app")), \
                    mock.patch.object(mod, "gh_env", return_value={"GH_TOKEN": "fake-owner-token"}):
                for key in mod.GH_TOKEN_KEYS:
                    os.environ.pop(key, None)
                self.git("config", f"url.{push_to}.pushInsteadOf", "https://github.com/")
                url = self.git("remote", "get-url", "--push", "origin").stdout.strip()
                self.assertEqual(url, push_to + "acme/app.git")
                p, _, _ = mod._land_git_push("main", self.base, self.head(), url)
                self.git("config", "--unset-all", f"url.{push_to}.pushInsteadOf")
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(Path(log).read_text(), "fake-owner-token" if own else "None")

    def test_minor3_config_pre_push_hook_and_http_403_refusal_vs_uncertain(self):
        """Config pre-push hooks get the 10-minute timeout and refuse cleanly; HTTP 403 refuses cleanly;
        a lost connection after sending, or an empty answer, stays uncertain."""
        import http.server
        import threading

        # 1. Config-based pre-push hook refusal -> exit 1 (refused, journal removed)
        self.change()
        chook = os.path.join(self.dir, "config-pre-push")
        self.write("config-pre-push", "#!/bin/sh\necho 'config hook rejected' >&2\nexit 1\n")
        os.chmod(chook, 0o755)
        self.git("config", "hook.policy.event", "pre-push")
        self.git("config", "hook.policy.command", chook)
        self.approve()
        self.refused("push did not land")

        # 2. Config-based pre-push hook counts for 10-minute timeout and timeout message
        mod = _load_fx_module("fx_config_hook_timeout")
        cwd = os.getcwd()
        try:
            os.chdir(self.dir)
            self.assertTrue(mod._config_pre_push_hooks())
        finally:
            os.chdir(cwd)
        self.write("config-pre-push", "#!/bin/sh\nsleep 30\n")
        os.chmod(chook, 0o755)
        self.approve()
        p = self.fx("land", "5", env={"FX_PUSH_TIMEOUT": "0.5"}, ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("pre-push", p.stderr)
        os.unlink(self.journal)
        self.git("config", "--unset", "hook.policy.event")
        self.git("config", "--unset", "hook.policy.command")

        # 3. HTTP 403 on push while origin tip is still base -> exit 1 (refused, journal removed)
        def pkt(data):
            return f"{len(data) + 4:04x}".encode() + data

        tip_sha = self.base
        bare_path = self.bare
        git_bin = shutil.which("git")
        mode = ["403"]

        class PushServer(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if "service=git-upload-pack" in self.path:
                    res = subprocess.run([git_bin, "upload-pack", "--stateless-rpc", "--advertise-refs", bare_path],
                                         capture_output=True, check=True)
                    body = pkt(b"# service=git-upload-pack\n") + b"0000" + res.stdout
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-git-upload-pack-advertisement")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif mode[0] == "403":
                    self.send_response(403)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:
                    body = (pkt(b"# service=git-receive-pack\n") + b"0000"
                            + pkt(f"{tip_sha} refs/heads/main\x00report-status side-band-64k\n".encode()) + b"0000")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-git-receive-pack-advertisement")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0"))
                data = self.rfile.read(n) if n else b""
                if self.path.endswith("/git-upload-pack"):
                    res = subprocess.run([git_bin, "upload-pack", "--stateless-rpc", bare_path],
                                         input=data, capture_output=True, check=True)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-git-upload-pack-result")
                    self.send_header("Content-Length", str(len(res.stdout)))
                    self.end_headers()
                    self.wfile.write(res.stdout)
                elif mode[0] == "post_403":
                    self.send_response(403)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif mode[0] in ("empty", "slow_empty"):
                    if mode[0] == "slow_empty":
                        time.sleep(1)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-git-receive-pack-result")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:
                    self.connection.close()

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), PushServer)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)
        # Route http://github.com/acme/app.git through the local HTTP proxy (never contacts real GitHub)
        self.git("remote", "set-url", "origin", "http://github.com/acme/app.git")
        subprocess.run(["git", "config", "--unset", "core.sshCommand"], cwd=self.dir)
        self.git("config", "http.proxy", f"http://127.0.0.1:{srv.server_port}")
        for m in ("403", "post_403"):
            with self.subTest(http_mode=m):
                mode[0] = m
                self.approve()
                self.refused("push did not land")

        # 4. Lost connection after sending (TCP drop on POST) -> stays uncertain (exit 3, journal kept)
        mode[0] = "drop"
        self.approve()
        p = self.fx("land", "5", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("uncertain", p.stderr)
        self.assertTrue(os.path.isfile(self.journal))

        # 5. A hook prints git's exact refusal line and the server answers the pack with an empty 200, so the push may
        #    still land. Only what git prints after the hooks counts -> uncertain
        os.unlink(self.journal)
        mode[0] = "empty"
        self.git("config", "core.hooksPath", "noisy-hooks")
        self.write("noisy-hooks/pre-push", "#!/bin/sh\n"
                   "echo 'error: RPC failed; HTTP 403 curl 22 The requested URL returned error: 403' >&2\n")
        os.chmod(os.path.join(self.dir, "noisy-hooks/pre-push"), 0o755)
        self.approve()
        p = self.fx("land", "5", ok=None)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("uncertain", p.stderr)
        self.assertTrue(os.path.isfile(self.journal))

        # 6. The same line from a process the hook left running, after the hook ended and before the answer (#140)
        mode[0] = "slow_empty"
        noisy = "noisy-hooks/pre-push"
        self.write(noisy, "#!/bin/sh\necho 'hook says hello' >&2\n(sleep 0.4; echo 'error: RPC failed; HTTP 403 "
                   "curl 22 The requested URL returned error: 403' >&2) &\n")
        for kind in ("file", "config"):
            with self.subTest(hook=kind):
                os.unlink(self.journal)
                if kind == "config":
                    self.git("config", "--unset", "core.hooksPath")
                    self.git("config", "hook.left over.event", "pre-push")
                    self.git("config", "hook.left over.command", os.path.join(self.dir, noisy))
                self.approve()
                p = self.fx("land", "5", ok=None)
                self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                self.assertIn("uncertain", p.stderr)
                self.assertTrue(os.path.isfile(self.journal))

    def test_config_hooks_run_with_the_users_own_environment(self):
        """Hooks set in the config never see the token fx chose, and run once, before the file hook (#140)."""
        mod = _load_fx_module("fx_config_hook_env")
        log = os.path.join(self.dir, "hooks.log")
        self.change()
        self.write("cfg-hook", f"#!/bin/sh\necho \"$1 token=${{GH_TOKEN-none}} count=${{GIT_CONFIG_COUNT-none}}\" >> {log}\n"
                   f"cat >> {log}\necho \"said by $1\" >&2\n")
        os.chmod(os.path.join(self.dir, "cfg-hook"), 0o755)
        self.git("config", "hook.my policy.event", "pre-push")
        self.git("config", "hook.my policy.command", os.path.join(self.dir, "cfg-hook") + " config")
        # git runs this one itself, in the middle of the fetch and the push, where the token must be in its environment
        self.git("config", "hook.refs.event", "reference-transaction")
        self.git("config", "hook.refs.command", f"echo ${{GH_TOKEN-none}} >> {log}.refs; cat > /dev/null; true")
        self.git("config", "core.hooksPath", "hooks-dir")
        self.write("hooks-dir/pre-push", f"#!/bin/sh\nexec {self.dir}/cfg-hook file\n")
        os.chmod(os.path.join(self.dir, "hooks-dir/pre-push"), 0o755)
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(self.dir)
        url = self.git("remote", "get-url", "--push", "origin").stdout.strip()
        with mock.patch.dict(os.environ), \
                mock.patch.object(mod, "gh_env", return_value={"GH_TOKEN": "fake-owner-token"}):
            for key in (*mod.GH_TOKEN_KEYS, "GIT_CONFIG_COUNT"):
                os.environ.pop(key, None)
            mod._land_fetch("main")
            p, refused, ran = mod._land_git_push("main", self.base, self.head(), url)
        self.assertEqual((p.returncode, refused, ran), (0, False, True), p.stderr)
        seen = Path(log + ".refs").read_text().split() if os.path.exists(log + ".refs") else []
        self.assertNotIn("fake-owner-token", seen)
        update = f"{self.head()} {self.head()} refs/heads/main {self.base}\n"
        self.assertEqual(Path(log).read_text(), "config token=none count=none\n" + update
                         + "file token=none count=none\n" + update)
        self.assertIn("said by config", p.stderr)
        self.assertEqual(self.tip(), self.head())

    def test_signal_at_any_moment_of_the_push_stops_it(self):
        """A signal between any two lines of the push stops git, restores the handlers and is raised (#140)."""
        mod = _load_fx_module("fx_push_signal_lines")
        code = mod._run_land_push.__code__
        real_popen = subprocess.Popen
        old = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, old)
        for at in range(200):
            started, count = [], [0]

            def popen(*args, **kwargs):
                started.append(real_popen(*args, **kwargs))
                return started[-1]

            def lines(frame, event, arg):
                if event == "line" and started and signal.getsignal(signal.SIGTERM) is not sentinel:
                    count[0] += 1
                    if count[0] == at + 1:
                        os.kill(os.getpid(), signal.SIGTERM)
                return lines

            sentinel = lambda s, f: None
            signal.signal(signal.SIGTERM, sentinel)
            error = None
            with mock.patch.object(mod, "gh_env", return_value={}), \
                    mock.patch.object(mod, "_lock_gh_account"), \
                    mock.patch.object(mod.subprocess, "Popen", side_effect=popen):
                sys.settrace(lambda frame, event, arg: lines if frame.f_code is code else None)
                try:
                    mod._run_land_push(["sleep", "30"], {}, 0.05, "timed out")
                except mod._LandPushSignal as e:
                    error = e
                finally:
                    sys.settrace(None)
                    stopped = started[0].poll() is not None
                    if not stopped:
                        started[0].kill()
                        started[0].wait()
            self.assertTrue(stopped, f"git was left running by a signal at line event {at}")
            self.assertIs(signal.getsignal(signal.SIGTERM), sentinel)
            if count[0] <= at:
                break
            self.assertIsNotNone(error, f"the signal at line event {at} was lost")
        self.assertGreater(at, 5)

    def test_the_conflict_check_uses_the_merge_rules_of_the_new_base(self):
        """A rebase reads .gitattributes from the tree it applies to; the checkout may be older (#140)."""
        self.change("docs/a.md", "base\nmine\n", "a #5")
        mine, branch = self.head(), self.git("branch", "--show-current").stdout.strip()
        self.git("checkout", "-q", "--detach", self.base)
        self.write(".gitattributes", "*.md merge=union\n")
        self.write("docs/a.md", "base\ntheirs\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "union")
        base = self.head()
        self.git("checkout", "-q", branch)
        self.assertEqual(self.head(), mine)
        mod = _load_fx_module("fx_land_attributes")
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(self.dir)
        self.assertEqual(mod._land_rebase_conflicts({"base": base, "head": mine}), [])
        self.git("rebase", "-q", base)

    def test_check_says_when_the_docs_rebase_would_conflict(self):
        """--check replays the docs commits on the default branch and names the files that conflict (#140)."""
        self.change("docs/a.md", "mine\n", "a #5")
        self.change("docs/z.md", "z\n", "z #5")
        self.advance("docs/a.md")
        before = self.head()
        p = self.fx("land", "5", "--check", ok=None)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("docs/a.md", p.stderr)
        self.assertIn("would conflict", p.stderr)
        self.assertIn("git rebase origin/main", p.stderr)
        self.assertEqual((self.head(), self.git("status", "--porcelain", "-uno").stdout), (before, ""))
        # A git that can't replay the commits: the preview says so and stays usable.
        env = self.git_wrapper("if 'merge-tree' in args:\n    sys.exit(129)")
        p = self.fx("land", "5", "--check", env=env)
        self.assertIn("could not check it for conflicts", p.stdout)
        # Later commits that undo the conflict still conflict in a rebase; a clean one stays clean.
        self.git("reset", "-q", "--hard", self.base)
        self.change("docs/new.md", "n\n", "n #5")
        p = self.fx("land", "5", "--check")
        self.assertIn("would be rebased", p.stdout)
        self.assertNotIn("conflict", p.stdout + p.stderr)

    def test_minor4_local_path_origin_is_refused(self):
        """An origin configured directly as a local path or file:// URL is refused."""
        self.change()
        subprocess.run(["git", "config", "--unset-all", f"url.{self.bare}.insteadOf"], cwd=self.dir)
        for local_url in (self.bare, "file://" + self.bare):
            with self.subTest(local_url=local_url):
                self.git("remote", "set-url", "origin", local_url)
                self.refused("must match", "--check")

    def test_minor5_origin_mismatch_hints_for_ssh_alias_and_renamed_repo(self):
        """Host mismatch hints that SSH aliases aren't supported; repo mismatch prints git remote set-url."""
        self.change()
        subprocess.run(["git", "config", "--unset-all", f"url.{self.bare}.insteadOf"], cwd=self.dir)
        self.git("remote", "set-url", "origin", "git@github-work:acme/app.git")
        p = self.refused("must match", "--check")
        self.assertIn("alias", (p.stdout + p.stderr).lower())
        self.git("remote", "set-url", "origin", "https://github.com/old-owner/old-repo.git")
        p = self.refused(("must match", "git remote set-url origin https://github.com/acme/app"), "--check")
        self.assertIn("acme/app", p.stdout + p.stderr)

    def test_minor6_git_lfs_pointer_counts_as_binary_old_and_new(self):
        """A Git LFS pointer counts as binary in both the new and the old version of a file."""
        lfs = "version https://git-lfs.github.com/spec/v1\noid sha256:" + "a" * 64 + "\nsize 12345\n"
        # 1. Quick branch adding an LFS pointer
        self.quick(path="src/icon.png", body=lfs)
        self.refused("text", "--check")

        # 2. Quick branch replacing an existing LFS pointer with plain text (old version is LFS)
        self.git("reset", "--hard", self.base)
        self.write("src/icon.png", lfs)
        self.git("add", "src/icon.png")
        self.git("commit", "-qm", "base lfs")
        self.git("push", "-q", "origin", "HEAD:refs/heads/main")
        self.base = self.tip()
        self.quick(path="src/icon.png", body="plain text now\n")
        self.refused("text", "--check")

        # 3. Docs branch with risk patterns: new LFS pointer and old LFS pointer both refuse
        self.git("reset", "--hard", self.base)
        self.write(".factory/risk.json", '{"areas":{"sec":{"patterns":["secret"]}}}')
        self.write("docs/old-lfs.md", lfs)
        self.git("add", ".factory/risk.json", "docs/old-lfs.md")
        self.git("commit", "-qm", "base risk and lfs doc")
        self.git("push", "-q", "origin", "HEAD:refs/heads/main")
        self.base = self.tip()
        self.change("docs/new-lfs.md", lfs)
        self.refused("cannot inspect 'docs/new-lfs.md'", "--check")
        self.git("reset", "--hard", self.base)
        self.change("docs/old-lfs.md", "replaced with text\n")
        self.refused("cannot inspect 'docs/old-lfs.md'", "--check")

    def test_minor7_partial_clone_docs_rebase_refusal_says_rebase_by_hand(self):
        """In a partial clone where docs rebase cannot read a missing blob, refusal says git rebase origin/<default>."""
        self.git("--git-dir", self.bare, "config", "uploadpack.allowFilter", "true")
        self.change("docs/z.md", "z\n", "z base")
        self.git("push", "-q", "origin", "HEAD:refs/heads/main")
        self.base = self.tip()
        partial = os.path.join(self.dir, "partial")
        self.git("clone", "-q", "--filter=blob:none", "file://" + self.bare, partial)
        self.git("-C", partial, "config", "user.name", "test")
        self.git("-C", partial, "config", "user.email", "test@example.com")
        self.git("-C", partial, "remote", "set-url", "origin", "git@github.com:acme/app.git")
        self.git("-C", partial, "config", "core.sshCommand", self._local_ssh_helper({"acme/app.git": self.bare}))
        self.git("-C", partial, "switch", "-qc", "docs-fix")
        with open(os.path.join(partial, "docs/plan.md"), "w") as f:
            f.write("updated\n")
        self.git("-C", partial, "add", "docs/plan.md")
        self.git("-C", partial, "commit", "-qm", "update plan #5")
        head_before = self.git("-C", partial, "rev-parse", "HEAD").stdout.strip()
        self.advance("docs/upstream2.md")
        common = self.git("-C", partial, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
        note_name = hashlib.sha256(common.encode()).hexdigest()[:16]
        note_rel = f"xdg/software-factory/land/{note_name}-5.json"
        self.write(note_rel, json.dumps(dict(issue=5, head=head_before, skip_ci=False, session="abc", time=time.time())))
        note_path = os.path.join(self.dir, note_rel)
        os.chmod(os.path.dirname(note_path), 0o700)
        os.chmod(note_path, 0o600)
        env = {k: v for k, v in os.environ.items()
               if k not in ("GH_TOKEN", "GITHUB_TOKEN", "FX_DELEGATED", "CLAUDE_CODE_SESSION_ID")}
        env.update(XDG_CONFIG_HOME=os.path.join(self.dir, "xdg"), FX_GH=FAKE, FAKE_GH_STATE=self.state,
                   FX_WRITE_DELAY="0", FX_CLOSE_WAIT="0", CLAUDE_CODE_SESSION_ID="abc")
        p = subprocess.run([sys.executable, FX, "land", "5"], cwd=partial, capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("git rebase origin/main", p.stderr)
        self.assertEqual(self.git("-C", partial, "rev-parse", "HEAD").stdout.strip(), head_before)

    def _local_ssh_helper(self, repo_map):
        """Local core.sshCommand script mapping GitHub owner/repo paths to local bare repos."""
        script = os.path.join(self.dir, "bin/local-ssh")
        self.write("bin/local-ssh", f"#!{sys.executable}\nimport os, shlex, sys\n"
                   f"repos = {repo_map!r}\n"
                   "cmd = shlex.split(sys.argv[-1])\n"
                   "target = cmd[-1].lstrip('/')\n"
                   "if target not in repos:\n"
                   "    sys.stderr.write(f'unexpected remote repo: {target}\\n')\n"
                   "    sys.exit(128)\n"
                   "cmd[-1] = repos[target]\n"
                   "os.execvp(cmd[0], cmd)\n")
        os.chmod(script, 0o755)
        return script

    def _start_https_smart_proxy(self, bare_path):
        """Local HTTPS CONNECT proxy backed by git upload-pack/receive-pack on a bare repo."""
        import http.server
        import ssl
        import threading

        cert = os.path.join(self.dir, "gh-proxy.crt")
        key = os.path.join(self.dir, "gh-proxy.key")
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", key, "-out", cert, "-days", "1", "-subj", "/CN=github.com",
            "-addext", "subjectAltName=DNS:github.com",
        ], check=True, capture_output=True)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=cert, keyfile=key)
        git_bin = shutil.which("git")

        def pkt(data):
            return f"{len(data) + 4:04x}".encode() + data

        class Proxy(http.server.BaseHTTPRequestHandler):
            def do_CONNECT(self):
                self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                self.wfile.flush()
                self.connection = ctx.wrap_socket(self.connection, server_side=True)
                self.rfile = self.connection.makefile("rb", self.rbufsize)
                self.wfile = self.connection.makefile("wb", self.wbufsize)
                self.close_connection = False
                while not self.close_connection:
                    self.handle_one_request()

            def do_GET(self):
                if "service=git-upload-pack" in self.path:
                    svc = "upload-pack"
                elif "service=git-receive-pack" in self.path:
                    svc = "receive-pack"
                else:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                res = subprocess.run([git_bin, svc, "--stateless-rpc", "--advertise-refs", bare_path],
                                     capture_output=True, check=True)
                body = pkt(f"# service=git-{svc}\n".encode()) + b"0000" + res.stdout
                self.send_response(200)
                self.send_header("Content-Type", f"application/x-git-{svc}-advertisement")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                svc = "upload-pack" if self.path.endswith("/git-upload-pack") else "receive-pack"
                n = int(self.headers.get("Content-Length", "0"))
                data = self.rfile.read(n) if n else b""
                res = subprocess.run([git_bin, svc, "--stateless-rpc", bare_path],
                                     input=data, capture_output=True, check=True)
                self.send_response(200)
                self.send_header("Content-Type", f"application/x-git-{svc}-result")
                self.send_header("Content-Length", str(len(res.stdout)))
                self.end_headers()
                self.wfile.write(res.stdout)

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)
        return f"http://127.0.0.1:{srv.server_port}", cert

    def test_b3_1_push_instead_of_and_gh_rewrite_and_repo_identity(self):
        """Rewritten fetch/push URLs are judged alongside configured URLs; pushInsteadOf to a mirror
        in sync refuses before pushing; gh: insteadOf lands again; gh repo mismatch refuses."""
        self.change()
        mirror = os.path.join(self.dir, "mirror.git")
        self.git("clone", "-q", "--bare", self.bare, mirror)
        self.assertEqual(self.git("--git-dir", mirror, "rev-parse", "refs/heads/main").stdout.strip(), self.base)

        ssh_helper = self._local_ssh_helper({"acme/app.git": self.bare, "other/repo.git": mirror})
        subprocess.run(["git", "config", "--unset-all", f"url.{self.bare}.insteadOf"], cwd=self.dir)
        self.git("remote", "set-url", "origin", "git@github.com:acme/app.git")
        self.git("config", "core.sshCommand", ssh_helper)

        other = "git@github.com:other/repo.git"

        # 1. pushInsteadOf to a mirror in sync -> refused on --check AND real push never touches mirror
        self.git("config", f"url.{other}.pushInsteadOf", "git@github.com:acme/app.git")
        self.refused("must match", "--check")
        self.assertEqual(self.git("--git-dir", mirror, "rev-parse", "refs/heads/main").stdout.strip(), self.base)
        self.git("config", "--unset-all", f"url.{other}.pushInsteadOf")

        # 2. insteadOf to another repo (while gh still resolves acme/app, e.g. via gh repo set-default)
        self.git("config", f"url.{other}.insteadOf", "git@github.com:acme/app.git")
        self.refused("must match", "--check")
        self.assertEqual(self.git("--git-dir", mirror, "rev-parse", "refs/heads/main").stdout.strip(), self.base)
        self.git("config", "--unset-all", f"url.{other}.insteadOf")

        # 3. gh resolves a different repo (e.g. gh repo set-default other/repo) -> refused before push
        self.patch_state(checkout_repo="other/repo")
        self.refused("must match", "--check")
        self.patch_state(checkout_repo="acme/app")

        # 4. Rewritten local-path and 127.0.0.1 targets are refused (cannot prove they are acme/app)
        self.git("config", f"url.{mirror}.pushInsteadOf", "git@github.com:acme/app.git")
        self.refused("must match", "--check")
        self.git("config", "--unset-all", f"url.{mirror}.pushInsteadOf")
        self.git("config", "url.http://127.0.0.1:9999/acme/app.git.pushInsteadOf", "git@github.com:acme/app.git")
        self.refused("must match", "--check")
        self.git("config", "--unset-all", "url.http://127.0.0.1:9999/acme/app.git.pushInsteadOf")

        # 5. url.https://github.com/.insteadOf gh: lands again (both --check and real land)
        proxy_url, cert = self._start_https_smart_proxy(self.bare)
        self.git("config", "--unset", "core.sshCommand")
        self.git("remote", "set-url", "origin", "gh:acme/app.git")
        self.git("config", "url.https://github.com/.insteadOf", "gh:")
        self.git("config", "http.proxy", proxy_url)
        self.git("config", "http.sslCAInfo", cert)
        self.fx("land", "5", "--check")
        self.approve()
        self.fx("land", "5")
        self.assertNotEqual(self.tip(), self.base)
        self.assertEqual(self.st()["issues"]["5"]["state"], "closed")

    def test_each_origin_url_is_judged_alone(self):
        """One wrong URL is enough to refuse, as configured or as rewritten, for fetch and for push."""
        self.change()
        mirror = os.path.join(self.dir, "mirror.git")
        self.git("clone", "-q", "--bare", self.bare, mirror)
        self.git("config", "core.sshCommand", self._local_ssh_helper({"acme/app.git": self.bare, "other/repo.git": mirror}))
        right, other = "git@github.com:acme/app.git", "git@github.com:other/repo.git"
        right_too = "ssh://git@github.com/acme/app.git"
        for label, fetch, push, rewritten, to in (
                ("rewritten fetch", right, right_too, right, other), ("rewritten push", right_too, right, right, other),
                ("configured fetch", other, right, other, right), ("configured push", right, other, other, right),
                ("configured, both", other, None, other, right)):
            with self.subTest(wrong=label):
                self.git("remote", "set-url", "origin", fetch)
                if push:
                    self.git("config", "remote.origin.pushurl", push)
                self.git("config", f"url.{to}.insteadOf", rewritten)
                self.refused("must match", "--check")
                self.git("config", "--unset-all", f"url.{to}.insteadOf")
                if push:
                    self.git("config", "--unset-all", "remote.origin.pushurl")
                self.assertEqual(self.git("--git-dir", mirror, "rev-parse", "refs/heads/main").stdout.strip(), self.base)
        # R4: git decodes the address and would connect to another host
        self.git("remote", "set-url", "origin", "ssh://{}@github.com/acme/app.git".format("evil.example%2F"))
        self.refused("must match", "--check")

    def test_b3_2_hook_403_text_never_turns_uncertain_push_into_refused(self):
        """A pre-push hook printing 401/403 text (even git's exact lines) never turns a dropped
        push that lands late into a refusal; whole-line matching and uncertain-wins apply."""
        mod = _load_fx_module("fx_push_refused_b3")
        # Direct unit checks on _land_push_refused
        cases = [
            ("informal HTTP 403", "note: HTTP 403 from hook\n", True, False),
            ("informal returned error", "warning: returned error: 403\n", True, False),
            ("access 403 with hangup",
             "fatal: unable to access 'https://github.com/acme/app.git/': The requested URL returned error: 403\n"
             "fatal: the remote end hung up unexpectedly\n", False, False),
            ("access 403 after hook ran",
             "fatal: unable to access 'https://github.com/acme/app.git/': The requested URL returned error: 403\n",
             True, False),
            ("rpc 403 with curl 52 drop",
             "error: RPC failed; HTTP 403 curl 22 The requested URL returned error: 403\n"
             "error: RPC failed; curl 52 Empty reply from server\n", True, False),
            ("rpc 403 with hangup without sentinel",
             "error: RPC failed; HTTP 403\nfatal: the remote end hung up unexpectedly\n", True, False),
            ("genuine access 401",
             "fatal: unable to access 'https://github.com/acme/app.git/': The requested URL returned error: 401\n",
             False, True),
            ("genuine rpc 401 alone",
             "error: RPC failed; HTTP 401 curl 22 The requested URL returned error: 401\n", True, True),
        ]
        for label, stderr, hook_ran, expected in cases:
            with self.subTest(case=label):
                proc = subprocess.CompletedProcess(["git", "push"], 1, "", stderr)
                self.assertEqual(
                    mod._land_push_refused(proc, "main", False, tip_unchanged=True, hook_ran=hook_ran),
                    expected,
                )

        # End-to-end probe: pre-push hook prints exact 403 lines, then the connection drops after send
        # while the remote finishes updating the branch late -> must stay uncertain (exit 3, journal kept)
        # and recover cleanly on the next `fx land 5`.
        self.change()
        started, release = (os.path.join(self.dir, name) for name in ("drop-started", "drop-release"))
        pre_receive = "origin.git/hooks/pre-receive"
        self.write(pre_receive, f"#!{sys.executable}\nimport os, sys, time\n"
                   f"open({started!r}, 'a').write(sys.stdin.read())\n"
                   "for _ in range(400):\n"
                   f"    if os.path.exists({release!r}):\n        sys.exit(0)\n"
                   "    time.sleep(0.02)\nraise SystemExit(1)\n")
        os.chmod(os.path.join(self.dir, pre_receive), 0o700)
        # receive-pack wrapper: hands stdin to detached real receive-pack, then drops connection once pack arrives
        rp_wrapper = os.path.join(self.dir, "bin/drop-receive-pack")
        self.write("bin/drop-receive-pack", f"#!{sys.executable}\nimport os, subprocess, sys, time\n"
                   f"p = subprocess.Popen([{shutil.which('git')!r}, 'receive-pack', *sys.argv[1:]], "
                   "stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)\n"
                   "while True:\n"
                   "    hdr = p.stdout.read(4)\n"
                   "    if not hdr:\n"
                   "        break\n"
                   "    sys.stdout.buffer.write(hdr)\n"
                   "    if hdr == b'0000':\n"
                   "        sys.stdout.buffer.flush()\n"
                   "        break\n"
                   "    n = int(hdr, 16) - 4\n"
                   "    if n > 0:\n"
                   "        sys.stdout.buffer.write(p.stdout.read(n))\n"
                   "    sys.stdout.buffer.flush()\n"
                   "pack = sys.stdin.buffer.read()\n"
                   "p.stdin.write(pack); p.stdin.close()\n"
                   "for _ in range(200):\n"
                   f"    if os.path.exists({started!r}):\n        break\n"
                   "    time.sleep(0.01)\n"
                   "os._exit(1)\n")
        os.chmod(rp_wrapper, 0o755)
        self.git("config", "remote.origin.receivepack", rp_wrapper)

        # File pre-push hook AND config pre-push hook printing exact git 403 lines before succeeding
        self.git("config", "core.hooksPath", "noisy-hooks")
        self.write("noisy-hooks/pre-push", "#!/bin/sh\n"
                   "echo \"error: RPC failed; HTTP 403 curl 22 The requested URL returned error: 403\" >&2\n"
                   "echo \"fatal: unable to access 'https://github.com/acme/app.git/': "
                   "The requested URL returned error: 403\" >&2\n"
                   "exit 0\n")
        os.chmod(os.path.join(self.dir, "noisy-hooks/pre-push"), 0o755)
        cfg_hook = os.path.join(self.dir, "cfg-noisy-hook")
        self.write("cfg-noisy-hook", "#!/bin/sh\n"
                   "echo \"error: RPC failed; HTTP 401 curl 22 The requested URL returned error: 401\" >&2\n"
                   "exit 0\n")
        os.chmod(cfg_hook, 0o755)
        self.git("config", "hook.noisy cfg.event", "pre-push")
        self.git("config", "hook.noisy cfg.command", cfg_hook)

        try:
            self.approve()
            p = self.fx("land", "5", ok=None)
            self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
            self.assertIn("uncertain", p.stderr)
            self.assertNotIn("__fx_land_hook_done_", p.stdout + p.stderr)
            self.assertTrue(os.path.isfile(self.journal))
            commit = self.read_journal()["commit"]
        finally:
            self.write("drop-release", "")
            for _ in range(200):
                if self.tip() != self.base:
                    break
                time.sleep(0.02)
        self.assertEqual(self.tip(), commit)
        self.fx("land", "5")
        self.assertEqual(self.st()["issues"]["5"]["state"], "closed")

    def test_b3_3_and_5_config_hook_600s_timeout_and_space_in_name(self):
        """Config pre-push hooks (including names with spaces) pass the 600s timeout to _run_land_push."""
        mod = _load_fx_module("fx_config_hook_600s")
        seen = []

        def fake_run_push(cmd, env, timeout, timeout_msg):
            seen.append((timeout, timeout_msg))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        cwd = os.getcwd()
        env_no_override = {k: v for k, v in os.environ.items() if k != "FX_PUSH_TIMEOUT"}
        try:
            os.chdir(self.dir)
            with mock.patch.dict(os.environ, env_no_override, clear=True), \
                    mock.patch.object(mod, "_run_land_push", side_effect=fake_run_push), \
                    mock.patch.object(mod, "gh_env", return_value={}):
                # 1. No hooks -> 60s
                mod._land_git_push("main", self.base, self.head(), "git@github.com:acme/app.git")
                self.assertEqual(seen[-1][0], 60.0)

                # 2. Config hook without space -> 600s (fails if 600s limit for config hooks is dropped)
                self.git("config", "hook.policy.event", "pre-push")
                mod._land_git_push("main", self.base, self.head(), "git@github.com:acme/app.git")
                self.assertEqual(seen[-1][0], 600.0)
                self.assertIn("600s", seen[-1][1])
                self.git("config", "--unset", "hook.policy.event")

                # 3. Config hook with a space in its name -> 600s
                self.git("config", "hook.my pre push.event", "pre-push")
                self.assertTrue(mod._config_pre_push_hooks())
                mod._land_git_push("main", self.base, self.head(), "git@github.com:acme/app.git")
                self.assertEqual(seen[-1][0], 600.0)
                self.assertIn("600s", seen[-1][1])
        finally:
            os.chdir(cwd)

    def test_b3_4_pushurl_mismatch_hint_names_push_flag(self):
        """When only remote.origin.pushurl is wrong, the refusal hint names `git remote set-url --push`."""
        self.change()
        subprocess.run(["git", "config", "--unset-all", f"url.{self.bare}.insteadOf"], cwd=self.dir)
        self.git("remote", "set-url", "origin", "https://github.com/acme/app.git")
        self.git("remote", "set-url", "--push", "origin", "https://github.com/other/repo.git")
        p = self.refused(("must match", "git remote set-url --push origin https://github.com/acme/app"), "--check")
        self.assertIn("--push", p.stdout + p.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=1)

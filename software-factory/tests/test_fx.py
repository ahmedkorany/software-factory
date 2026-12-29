#!/usr/bin/env python3
"""End-to-end tests for fx and the merge guard, against a fake gh. Run: python3 tests/test_fx.py"""
import selectors
import argparse
import base64
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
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
        env = dict(os.environ, FX_GH=FAKE, FAKE_GH_STATE=self.state, FX_WRITE_DELAY="0", FX_CLOSE_WAIT="0", **(env or {}))
        p = subprocess.run([sys.executable, FX, *args], cwd=self.dir, capture_output=True, text=True, env=env)
        if ok is True:
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p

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
        self.assertIn("fx: GitHub rate limit, waiting 0.05s (retry 1/3)", p.stderr)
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
        self.patch_state(commits=[{"oid": "zzz", "messageHeadline": "rebased"}])
        self.assertIn("rewritten", self.fx("gate", "77", ok=None).stdout)

    def test_empty_file_list_is_not_docs_only(self):
        self.patch_state(files=[])
        self.assertIn("no factory review", self.fx("gate", "77", ok=None).stdout)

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
        self.assertEqual(ns(self.facts(info={**self.BASE_INFO, "isDraft": True}), [], True, None), ("wait", "PR is a draft"))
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
        self.refused_posts_nothing("nothing posted", "branch rewritten since the review")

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


class BoardAuthTest(FxBase):
    def _hidden_board(self):
        self.fx("tasks", self.plan)
        self.board()
        self.patch_state(project_hidden=True, me="other-acct")
        return {k: v["number"] for k, v in self.side()["tasks"].items()}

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
        self.patch_state(project_hidden=False, node_error=True)
        p = self.fx("claim", str(nums["T1"]), env={"FX_RETRY_BASE": "0"})
        self.assertIn("⚠️ board not updated: board: cannot check project access", p.stdout)
        self.assertIn("API rate limit exceeded", p.stdout)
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
    from test_push_rule import PushGuardTest, PushLookTest, PushReadTest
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

    def test_pr_checks_pending_and_failing_are_cached(self):
        """gh pr checks exits 1 (failing) or 8 (pending) with the JSON on stdout — the
        states the gate re-reads most. Same args, same process: cache them like a
        success (ok_codes); a real error (exit 1, empty stdout) is never cached."""
        old = self._mod_ready()
        try:
            mod = self.mod

            def calls(n):
                return [c for c in self.st()["calls"]
                        if c[:2] == ["pr", "checks"] and c[2] == str(n)]

            read = lambda n: mod.gh_read("pr", "checks", str(n), "--json", "name,bucket",
                                         check=False, ok_codes=(1, 8))
            self.patch_state(checks=[{"name": "ci", "bucket": "pending"}])
            read(77)
            read(77)
            self.assertEqual(len(calls(77)), 1, "exit 8 (pending) with valid JSON must be cached")
            self.assertEqual(read(77).returncode, 8)
            self.patch_state(checks=[{"name": "ci", "bucket": "fail"}])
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
        env = dict(os.environ, FX_GH=FAKE, FAKE_GH_STATE=self.state, FX_WRITE_DELAY="0")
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
        env = dict(os.environ, FX_GH=FAKE, FAKE_GH_STATE=self.state, FX_WRITE_DELAY="0")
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
        env = dict(os.environ, FX_GH=FAKE, FAKE_GH_STATE=self.state, FX_WRITE_DELAY="0")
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


class QaMapOriginTest(SidecarSourceTest):
    def load(self):
        env = dict(os.environ, FX_GH=FAKE, FAKE_GH_STATE=self.state, FX_WRITE_DELAY="0")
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


if __name__ == "__main__":
    unittest.main(verbosity=1)

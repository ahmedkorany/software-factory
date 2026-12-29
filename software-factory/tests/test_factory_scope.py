#!/usr/bin/env python3
"""Which repos the hooks act in. Run: python3 software-factory/tests/test_factory_scope.py"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HOOKS = Path(__file__).resolve().parents[1] / "hooks"
sys.path.insert(0, str(HOOKS))

import factory_scope  # noqa: E402


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],
                   cwd=str(cwd), check=True, capture_output=True)


class ScopeRepos(unittest.TestCase):
    """A temp folder with `plain` (never opted in) and `fac` (a factory repo)."""

    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.plain = self.repo("plain")
        self.fac = self.repo("fac", "config.json")

    def repo(self, name, *markers):
        d = self.tmp / name
        d.mkdir(parents=True)
        git(d, "init", "-q", "-b", "main")
        for m in markers:
            self.mark(d, m)
        return d

    def mark(self, d, name):
        p = d / ".factory" / name
        if name.endswith("/") or name == "runs":
            p.mkdir(parents=True, exist_ok=True)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("{}")

    def commit(self, d):
        git(d, "add", "-A", "-f")
        git(d, "commit", "-q", "--allow-empty", "-m", "x")


class FactoryScopeTest(ScopeRepos):
    def s(self, cmd, cwd=None, project=None, env=None):
        env = dict(env or {})
        if project:
            env["CLAUDE_PROJECT_DIR"] = str(project)
        with mock.patch.dict(os.environ, env):
            if not project:
                os.environ.pop("CLAUDE_PROJECT_DIR", None)
            return factory_scope.scope({"cwd": str(cwd or self.plain)}, cmd)

    def check(self, want, cmds, **kw):
        for cmd in cmds:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.s(cmd, **kw), want)

    # ------------------------------------------------------------ what a factory repo is
    def test_plain_repo_is_outside(self):
        self.assertEqual(self.s("git push origin main"), "outside")
        nogit = self.tmp / "nogit"
        nogit.mkdir()
        self.assertEqual(self.s("git push origin main", cwd=nogit), "outside")

    def test_each_marker_guards(self):
        self.assertEqual(set(factory_scope.MARKERS), {"config.json", "routing.json", "risk.json", "qa-map.json",
                                                      "cost.json", "fleet.json", "runs"})
        for m in factory_scope.MARKERS:
            with self.subTest(marker=m):
                self.assertEqual(self.s("x", cwd=self.repo("m-" + m, m)), "guarded")

    def test_droid_folder_is_outside(self):
        d = self.repo("droid", "settings.json", "mcp.json", "hooks.json", "droids/", "skills/")
        self.assertEqual(self.s("x", cwd=d), "outside")
        self.commit(d)
        git(d, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.assertEqual(self.s("x", cwd=d), "outside")

    def test_droid_model_file_in_the_home_folder_is_outside(self):
        # Droid's legacy custom-models file is ~/.factory/config.json; a session may be opened in ~
        home = self.tmp / "home"
        self.mark(home, "config.json")
        (home / ".factory" / "config.json").write_text('{"custom_models": [{"model": "x"}]}')
        self.assertEqual(self.s("x", cwd=home), "outside")
        self.assertEqual(self.s("x", project=home), "outside")
        self.assertEqual(self.s("cd ~ && x", env={"HOME": str(home)}), "outside")
        (home / ".factory" / "config.json").write_text("not json")
        self.assertEqual(self.s("x", cwd=home), "guarded")
        self.mark(home, "runs")
        (home / ".factory" / "config.json").write_text('{"custom_models": []}')
        self.assertEqual(self.s("x", cwd=home), "guarded")

    def test_old_git_without_path_format(self):
        """git before 2.31 prints an option it does not know and exits 0."""
        real = shutil.which("git")
        old = self.tmp / "bin"
        old.mkdir()
        (old / "git").write_text(f"""#!/bin/bash
args=()
for a in "$@"; do case "$a" in --path-format=*) echo "$a";; *) args+=("$a");; esac; done
exec {real} "${{args[@]}}"
""")
        (old / "git").chmod(0o755)
        env = {"PATH": f"{old}:{os.environ['PATH']}"}
        sub = self.fac / "sub"
        sub.mkdir()
        d = self.repo("wtmain")
        self.commit(d)
        self.mark(d, "config.json")
        git(d, "worktree", "add", "-q", str(self.tmp / "wt"), "-b", "w")
        for cwd in (self.fac, sub, self.tmp / "wt"):
            self.assertEqual(self.s("x", cwd=cwd, env=env), "guarded", cwd)
        self.assertEqual(self.s("x", env=env), "outside")

    def test_a_broken_ref_read_guards(self):
        real, bad = shutil.which("git"), self.tmp / "bin"
        bad.mkdir()
        (bad / "git").write_text(f'#!/bin/sh\ncase "$*" in *--verify*) exit 128;; esac\nexec {real} "$@"\n')
        (bad / "git").chmod(0o755)
        self.assertEqual(self.s("x", env={"PATH": f"{bad}:{os.environ['PATH']}"}), "guarded")

    def test_bare_repo_with_worktrees(self):
        self.commit(self.plain)
        top = self.tmp / "bare"
        top.mkdir()
        git(self.tmp, "clone", "-q", "--bare", str(self.plain), str(top / ".bare"))
        (top / ".git").write_text("gitdir: ./.bare\n")
        self.assertEqual(self.s("x", cwd=top), "outside")
        self.mark(top, "config.json")
        self.assertEqual(self.s("x", cwd=top), "guarded")
        self.assertEqual(self.s("x", cwd=self.fac / ".git"), "guarded")

    def test_subfolder_counts(self):
        sub = self.fac / "src" / "deep"
        sub.mkdir(parents=True)
        self.assertEqual(self.s("x", cwd=sub), "guarded")

    def test_worktree_uses_the_main_checkout(self):
        d = self.repo("wtmain")
        self.commit(d)
        git(d, "worktree", "add", "-q", str(self.tmp / "wt"), "-b", "w")
        self.assertEqual(self.s("x", cwd=self.tmp / "wt"), "outside")
        self.mark(d, "config.json")  # never committed
        self.assertEqual(self.s("x", cwd=self.tmp / "wt"), "guarded")

    def test_marker_on_origin_survives_a_local_delete(self):
        self.commit(self.fac)
        clone = self.tmp / "clone"
        git(self.tmp, "clone", "-q", str(self.fac), str(clone))
        shutil.rmtree(str(clone / ".factory"))
        self.commit(clone)
        sub = clone / "sub"
        sub.mkdir()
        self.assertEqual(self.s("x", cwd=clone), "guarded")
        self.assertEqual(self.s("x", cwd=sub), "guarded")
        git(clone, "remote", "set-head", "origin", "-d")  # no origin/HEAD: origin/main is read
        self.assertEqual(self.s("x", cwd=clone), "guarded")

    def test_folder_outside_git_with_marker(self):
        d = self.tmp / "nogit"
        self.mark(d, "config.json")
        self.assertEqual(self.s("x", cwd=d), "guarded")

    # ------------------------------------------------------------ folders the command names
    def test_folders_named_in_the_command(self):
        f = self.fac
        self.check("guarded", [
            f"cd {f} && x", f"cd {self.tmp} && cd fac && x", "cd ../fac && x", f"pushd {f}; x",
            f"git -C {f} push origin main", f"git -c a=b -C {f} push origin main",
            f"git --git-dir={f}/.git push", f"git --git-dir {f}/.git push", f"git --work-tree={f} push",
            f"GIT_DIR={f}/.git git push", f'bash -c "cd {f} && x"', f"(cd {f}; x)",
            f"cat {f}/.factory/runs/a/events.jsonl", f"cd {self.plain} && x; cd {f} && x"])

    def test_cd_behind_a_shell_prefix(self):
        f = self.fac
        self.check("guarded", [f"if cd {f}; then x; fi", f"while cd {f}; do x; done", f"builtin cd {f} && x",
                               f"command cd {f} && x", f"A=1 cd {f} && x", f'eval "cd {f} && x"',
                               f"x\ncd {f}\nx", f"x || cd {f}", f"{{ cd {f}; x; }}", f"[ -d {f} ] && cd -P {f} && x"])

    def test_the_word_cd_in_text_is_not_a_folder(self):
        self.check("outside", ['git commit -m "cd into the folder" && git push origin main', "echo cd nowhere; x",
                               "cat docs/cd/notes; x", "abcd efgh; x", "cd.sh foo; x"])

    def test_home_paths(self):
        self.check("guarded", ["cd ~/fac && x", "cd $HOME/fac && x", "cd ${HOME}/fac && x", 'cd "$HOME/fac" && x',
                               "cd && cd fac && x"], env={"HOME": str(self.tmp)})

    def test_quoted_path_with_spaces(self):
        d = self.repo("My App", "config.json")
        self.check("guarded", [f'cd "{d}" && x', f"cd '{d}' && x", f'git -C "{d}" push', f"cd {self.tmp}/My\\ App && x"])

    def test_path_in_several_quoted_parts(self):
        d = self.repo("My App/Sub X", "config.json")
        t = d.parent.parent
        self.check("guarded", [f'cd "{t}/My App"/"Sub X" && x', f"cd '{t}/My App'/'Sub X' && x",
                               f'cd "{t}"/"My App"/"Sub X" && x', f'cd {t}/"My App"/"Sub X" && x',
                               f'cd "{t}/My"" App/Sub X" && x', f'git -C {t}/"My App"/"Sub X" push',
                               f'cd {t}/My" App/Sub X" && x', f"bash -c 'cd \"{t}/My App\"/\"Sub X\" && x'"])

    def test_other_ways_to_change_folder(self):
        f = self.fac
        self.check("guarded", [f"\\cd {f} && x", f"chdir {f} && x", f"case x in x) cd {f} && x;; esac",
                               f"env -C {f} git push origin main", f"env A=1 --chdir={f} git push origin main",
                               f"sudo -D {f} git push origin main",
                               f"node x/relay.mjs --cd {f} --brief b", f"node x/relay.mjs --cd={f}"])
        self.check("unknown", ["find .. -name fac -execdir git push origin main \\;"])

    def test_a_link_then_dot_dot(self):
        """`..` after a link is the real parent for git and `cd -P`, the written one for a plain `cd`."""
        (self.fac / "sub").mkdir()
        out = self.tmp / "out"
        out.mkdir()
        (out / "link").symlink_to(self.fac / "sub")
        self.check("guarded", ["cd -P link/.. && x", "cd -LP link/.. && x", "cd -P -- link/.. && x", "git -C link/.. push",
                               "git --git-dir=link/../.git push", "cd link && cd -P .. && x", "set -P; cd link/.. && x",
                               "set -o physical && cd link/.. && x", "env -C link/.. x", "cd link && x"], cwd=out)
        self.check("outside", ["cd link/.. && x", "cd -L link/.. && x"], cwd=out)

    def test_a_long_path_with_cd_p_is_quick(self):
        for text in ("cd -P " + "a/" * 60000, ";cd -P ." * 15000):
            t = time.time()
            self.s(text)
            self.assertLess(time.time() - t, 7)

    def test_a_redirection_around_cd(self):
        f = self.fac
        self.check("guarded", [f"cd >/dev/null {f} && x", f"cd &>/dev/null {f} && x", f"cd < /dev/null {f} && x",
                               f">/dev/null cd {f} && x", f"2>/dev/null cd {f} && x", f"cd 2>/dev/null {f} && x",
                               f"pushd >/dev/null {f} && x", f"cd -P 2>&1 >/dev/null -- {f} && x", f"cd {f} 2>/dev/null && x"])
        self.check("outside", [f"cd >/dev/null {self.plain} && x"])

    def test_a_committed_droid_model_file_is_outside(self):
        for text, want in (('{"custom_models": []}', "outside"), ('{"custom_models": [], "board": {}}', "guarded"), ("{}", "guarded")):
            with self.subTest(text=text):
                d = self.repo("droid" + str(len(text)))
                (d / ".factory").mkdir()
                (d / ".factory" / "config.json").write_text(text)
                self.assertEqual(self.s("x", cwd=d), want)
                self.commit(d)
                git(d, "update-ref", "refs/remotes/origin/main", "HEAD")
                shutil.rmtree(d / ".factory")
                self.assertEqual(self.s("x", cwd=d), want)

    def test_cd_chain_outside(self):
        (self.tmp / "a" / "b").mkdir(parents=True)
        self.assertEqual(self.s(f"cd {self.tmp}/a && cd b && x"), "outside")
        self.assertEqual(self.s(f"cd {self.tmp}/a; (cd {self.plain}); x"), "outside")

    def test_session_folder_counts(self):
        self.assertEqual(self.s("x", project=self.fac), "guarded")
        self.assertEqual(self.s("x", project=self.plain), "outside")

    # ------------------------------------------------------------ targets that can't be checked here
    def test_unknown_targets(self):
        git(self.plain, "remote", "add", "origin", "https://github.com/me/plain.git")
        self.check("unknown", [
            "gh pr merge 5 -R other/repo", "gh pr merge 5 -Rother/repo", "gh pr merge 5 --repo=other/repo",
            "gh pr merge 5 --repo other/repo", "gh pr merge 5 -R $R", 'gh pr merge 5 -R "$R"',
            "GH_REPO=other/repo gh pr merge 5", "gh pr merge https://github.com/other/repo/pull/5",
            "gh api repos/other/repo/pulls/5/merge -X PUT", "gh api repos/$O/$R/pulls/5/merge -X PUT",
            "gh api /repos/$FULL/pulls/5/merge -X PUT", "gh pr merge $URL",
            "gh pr merge 5 -sdR other/repo", "gh pr merge 5 -dR=other/repo",
            "P=pulls/5/merge; gh api -X PUT repos/other/repo/$P", "gh api -X PUT repositories/99/pulls/5/merge",
            "git remote add f https://github.com/other/repo && git push f main",
            "git push $REMOTE main", "git push -f $REMOTE main", "git push --repo=$REMOTE main",
            "git push work:other/repo main", "git push ../elsewhere main",
            "git push https://github.com/other/repo main", "git push git@github.com:other/repo.git main",
            "cd $D && x", "cd $(pwd) && x", "cd `pwd` && x", "cd - && x", "git -C $D push origin main"])
        self.check("unknown", [f"gh api graphql -f query='mutation{{{m}(input:{{}})}}'" for m in (
            "mergePullRequest", "enablePullRequestAutoMerge", "mergeBranch", "resolveReviewThread",
            "minimizeComment", "deletePullRequestReview")])

    def test_a_push_to_another_remote(self):
        git(self.plain, "remote", "add", "origin", "https://github.com/me/plain.git")
        git(self.plain, "remote", "add", "up", "https://github.com/other/repo.git")
        git(self.plain, "remote", "add", "ssh", "git@github.com:me/plain.git")
        self.check("unknown", ["git push up main", "git push -f up main", "git push -o ci.skip up main"])
        self.check("outside", ["git push ssh main", "git push -o ci.skip origin main"])
        self.assertEqual(self.s(f"cd {self.plain} && git push up main", cwd=self.repo("else")), "unknown")

    def test_names_that_only_look_like_github_writes(self):
        self.check("outside", ["rg mergeBranch src", "npm test -- mergeBranch", "git commit -m 'add mergeBranch helper'",
                               "grep -rn resolveReviewThread src", "git commit -m 'docs: pulls/N/merge'",
                               "git stash push -- src/a.py && git push origin main",
                               "git commit -m 'push fixes/all' && git push origin main"])
        self.check("unknown", ["curl https://api.github.com/graphql -d '{\"query\": \"mutation{mergeBranch}\"}'"])

    def test_own_repo_named_is_outside(self):
        cmds = ["gh pr merge 5 -R me/plain", "gh pr merge 5 -R github.com/ME/Plain",
                "gh pr merge https://github.com/me/plain/pull/5", "gh api repos/me/plain/pulls/5/merge -X PUT",
                "gh api repos/{owner}/{repo}/pulls/5/merge -X PUT", "gh api repos/:owner/:repo/pulls/5/merge -X PUT"]
        git(self.plain, "remote", "add", "origin", "https://github.com/me/plain.git")
        self.check("outside", cmds)
        git(self.plain, "remote", "set-url", "origin", "git@github.com:me/plain.git")
        self.check("outside", cmds)

    def test_ordinary_commands_are_checked_not_unknown(self):
        git(self.plain, "remote", "add", "origin", "https://github.com/me/plain.git")
        self.check("outside", ["git push -u origin main", "git push origin HEAD:main", "git push origin $B:main",
                               "cp -R a b && git push origin main", "grep -R foo . ; git push origin main",
                               'git commit -m "see https://github.com/x/y/pull/5" && git push origin main'])

    def test_a_huge_command_is_quick(self):
        for text in ("gh pr merge " * 8000, "cd a " * 20000, ";cd ." * 20000, "git -c a=b " * 9000, '"' * 60000,
                     "a/" * 60000, "git push " * 9000, "a" * 100000, "'\\\"" * 30000, "a@" * 50000, "x=" * 50000,
                     "pulls/" * 30000, "a/pulls/" * 30000, "'x'" * 40000, "cd a'" * 15000, ";cd a'b" * 15000,
                     ">a " * 30000, ";>a cd >a " * 10000, "cd " + ">a " * 30000,
                     "$(cat <<'E'\n" + "text; more \"quoted\" text\n" * 4000 + "E\n)"):
            with self.subTest(text=text[:12]):
                t = time.time()
                self.s("git push origin main # " + text)
                self.assertLess(time.time() - t, 7)

    def test_guarded_beats_unknown(self):
        self.assertEqual(self.s(f"cd {self.fac} && gh pr merge 5 -R $R"), "guarded")
        self.assertEqual(self.s("gh pr merge 5 -R other/repo", cwd=self.fac), "guarded")

    # ------------------------------------------------------------ a check that fails keeps the guard on
    def test_missing_folders_guard(self):
        self.assertEqual(factory_scope.scope({}, "x"), "guarded")
        self.assertEqual(self.s("x", cwd=self.tmp / "gone"), "guarded")

    def test_a_missing_folder_in_the_command_is_unknown(self):
        self.check("unknown", [
            "cd /no/such/dir && x", "mkdir -p build && cd build && git push origin main", "git -C gone push origin main",
            "git clone https://github.com/me/x && cd x && git push origin main", "docker exec web sh -c 'cd /no/app && x'",
            "git commit -m 'docs: run (cd web && gh pr merge 5)'"])

    def test_a_factory_path_that_is_not_found_guards(self):
        d = self.repo("a b/fac", "config.json")  # the space cuts the path short
        self.check("guarded", [f"cat '{d}/.factory/runs/a/events.jsonl'", f"cat \"{d.parent}\"/fac/.factory/runs/a/events.jsonl",
                               f"cat {str(d).replace(' ', chr(92) + ' ')}/.factory/runs/a/events.jsonl"])

    def test_too_many_missing_folders_guard(self):
        self.assertEqual(self.s("cd a;" * 1000), "guarded")

    def test_a_missing_folder_never_hides_a_factory_repo(self):
        f = self.fac
        self.check("guarded", [f"mkdir {f}/new && cd {f}/new && x", f"cd {f}/a/b/c && x", "cd ../fac/new && x",
                               "mkdir b && cd b && cd ../../fac && x", f"cd /no/such/dir; cd {f} && x",
                               f"cd {f} && cd new && x", f"cat {f}/new/.factory/x"])
        self.check("guarded", ["mkdir b && cd b && x", "cd /no/such/dir && x"], cwd=self.fac)
        self.check("guarded", ["mkdir b && cd b && x"], project=self.fac)

    def test_git_failures_guard(self):
        empty = self.tmp / "bin"
        empty.mkdir()
        self.assertEqual(self.s("x", env={"PATH": str(empty)}), "guarded")
        fake = empty / "git"
        fake.write_text("#!/bin/sh\necho 'fatal: something broke' >&2\nexit 128\n")
        fake.chmod(0o755)
        self.assertEqual(self.s("x", env={"PATH": str(empty)}), "guarded")

    def test_slow_git_guards_in_time(self):
        slow = self.tmp / "bin"
        slow.mkdir()
        (slow / "git").write_text("#!/bin/sh\nexec /bin/sleep 30\n")
        (slow / "git").chmod(0o755)
        t = time.time()
        self.assertEqual(self.s("x", env={"PATH": str(slow)}), "guarded")
        self.assertLess(time.time() - t, 8)



class HookScopeTest(ScopeRepos):
    """The real hook scripts, given the current folder as Claude Code does."""

    def hook(self, name, cmd, cwd=None, script=None, env=None):
        e = {k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"}
        e.update(env or {})
        return subprocess.run([sys.executable, str(script or HOOKS / f"{name}_guard.py")], env=e, text=True,
                              input=json.dumps({"cwd": str(cwd or self.plain), "tool_name": "Bash",
                                                "tool_input": {"command": cmd}}), capture_output=True)

    def decision(self, name, cmd, **kw):
        p = self.hook(name, cmd, **kw)
        self.assertEqual(p.returncode, 0, p.stderr)
        if not p.stdout.strip():
            return None, ""
        out = json.loads(p.stdout)["hookSpecificOutput"]
        return out["permissionDecision"], out["permissionDecisionReason"]

    MERGE = (("git push origin main", "no direct pushes to the default branch"),
             ("gh pr merge 5", "merge only with `fx merge <pr>`"),
             ("git commit -m 'docs: explain gh pr merge'", "merge only with `fx merge <pr>`"),
             ("gh api -X DELETE repos/{owner}/{repo}/pulls/comments/9", "review threads are resolved only with"))
    RUN = (("pkill node", "stop a run only with `fx kill <name>`"), ("killall node", "stop a run only with"),
           ("until [ -f r/result.json ]; do sleep 5; done", "`fx wait <name"),
           ("node x/relay.mjs --brief b", "`fx run <name>"), ("cat r/events.jsonl", "`fx runs <name>`"))

    def test_outside_passes(self):
        for name, rows in (("merge", self.MERGE), ("run", self.RUN)):
            for cmd, _ in rows:
                with self.subTest(cmd=cmd):
                    self.assertEqual(self.decision(name, cmd), (None, ""))

    def test_factory_repo_denies(self):
        for name, rows in (("merge", self.MERGE), ("run", self.RUN)):
            for cmd, reason in rows:
                with self.subTest(cmd=cmd):
                    decision, why = self.decision(name, cmd, cwd=self.fac)
                    self.assertEqual(decision, "deny")
                    self.assertIn(reason, why)

    def test_from_outside_into_factory(self):
        self.assertEqual(self.decision("merge", f"cd {self.fac} && git push origin main")[0], "deny")
        self.assertEqual(self.decision("run", f"cd {self.fac} && pkill node")[0], "deny")
        env = {"CLAUDE_PROJECT_DIR": str(self.fac)}
        self.assertEqual(self.decision("merge", "git push origin main", env=env)[0], "deny")
        self.assertEqual(self.decision("run", "pkill node", env=env)[0], "deny")

    def test_unknown_asks_on_merge_only(self):
        self.assertEqual(self.decision("merge", "gh pr merge 5 -R other/repo"), (
            "ask", "Factory policy: this command acts on a repo the guard can't check from here. If that repo uses "
                   "the software factory, say no and merge with `fx merge <pr>`; otherwise approve."))
        self.assertEqual(self.decision("run", "cd $D && pkill node"), (None, ""))
        self.assertEqual(self.decision("merge", "mkdir b && cd b && git push origin main")[0], "ask")
        self.assertEqual(self.decision("run", "mkdir b && cd b && pkill node"), (None, ""))

    def test_waiver_asks_everywhere(self):
        for cmd in ("python3 /x/fx reply 5 T --ignore 'later'",
                    "git push origin main; python3 /x/fx reply 5 T --ignore 'later'"):
            decision, why = self.decision("merge", cmd)
            self.assertEqual(decision, "ask")
            self.assertIn("Waiving a review comment", why)

    def test_missing_module_blocks(self):
        for name in ("merge", "run"):
            script = self.tmp / f"{name}_guard.py"
            shutil.copy(str(HOOKS / f"{name}_guard.py"), str(script))
            self.assertNotEqual(self.hook(name, "ls", script=script).returncode, 0)

    def test_safe_path_python_still_finds_the_module(self):
        self.assertEqual(self.decision("merge", "ls", env={"PYTHONSAFEPATH": "1"}), (None, ""))
        self.assertEqual(self.decision("run", "ls", env={"PYTHONSAFEPATH": "1"}), (None, ""))


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Which pushes land on the default branch. Run: python3 software-factory/tests/test_push_rule.py"""
import json
import hashlib
import os
import shlex
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_factory_scope import HOOKS, ScopeRepos, git  # noqa: E402

import push_rule  # noqa: E402
from factory_scope import Git  # noqa: E402


class PushReadTest(unittest.TestCase):
    def cmds(self, text):
        return [words for kind, words in push_rule.read(text) if kind == "cmd"]

    def check(self, text, *want):
        with self.subTest(text=text):
            self.assertEqual(self.cmds(text), [w.split("|") for w in want])

    def test_separators(self):
        self.check("a b; c && d || e | f & g\nh", "a|b", "c", "d", "e", "f", "g", "h")
        self.check("if a; then b; fi", "if|a", "then|b", "fi")
        self.check("case x in main) a;; *) b;; esac", "case|x|in|main", "a", "*", "b", "esac")

    def test_redirections_are_not_words(self):
        self.check("git push origin main>log 2>&1 </dev/null", "git|push|origin|main")
        self.check("a &>x b >>y c >|z d 2>/dev/null", "a|b|c|d")
        self.check("a >&2 b", "a|b")

    def test_quotes_stay_in_one_word(self):
        self.check("""a "b c; d" 'e "f' g\\ h i"j k"l""", """a|"b c; d"|'e "f'|g\\ h|i"j k"l""")

    def test_brackets(self):
        self.assertEqual(push_rule.read("(a b) c"), [("enter", None), ("cmd", ["a", "b"]), ("leave", None), ("cmd", ["c"])])
        self.check("(cd x && git push origin main)", "cd|x", "git|push|origin|main")
        self.check("f() { a; }", "f", "{|a", "}")

    def test_commands_inside_words(self):
        self.check('a "x $(b "c d") y"', 'b|"c d"', 'a|"x $(b "c d") y"')
        self.check("a `b c` d", "b|c", "a|`b c`|d")
        self.check("a <(b) d", "b", "a|d")
        self.check('a "${x:-$(b)}" ${y:-c d}', "b", 'a|"${x:-$(b)}"|${y:-c d}')

    def test_comments_and_arithmetic(self):
        self.check("a # b; c\nd", "a", "d")
        self.check("a#b", "a#b")
        self.check("a $((1<<2))\nb", "a|$((1<<2))", "b")
        self.check("((i<<2))\nb", "b")

    def test_heredocs(self):
        self.check("cat <<'E' > f\ngit push\nE\nb", "cat", "b")
        self.check("cat <<-E\n\tgit push\n\tE\nb", "cat", "b")
        self.check("git commit -m \"$(cat <<'EOF'\nit's text\ngit push\nEOF\n)\"; b", "cat",
                   "git|commit|-m|\"$(cat <<'EOF'\nit's text\ngit push\nEOF\n)\"", "b")
        self.check("bash <<E\ngit push\nE\nb", "bash", "git|push", "b")
        self.check("cat <<E | sh\ngit push\nE", "cat", "sh", "git|push")
        self.check("cat <<E\ntext $(a b) more\nE", "cat", "a|b")
        self.check("cat <<'E'\ntext $(a b) more\nE", "cat")
        self.check("cat <<E\na\nb", "cat", "a", "b")  # no end mark: nothing is hidden
        self.check("bash <<< 'a b'", "a|b", "bash")

    def test_scripts_in_quotes(self):
        self.check('bash -c "a b"', "a|b", 'bash|-c|"a b"')
        self.check("zsh -lc 'a b'", "a|b", "zsh|-lc|'a b'")
        self.check("/bin/sh -e -c 'a; b' x", "a", "b", "/bin/sh|-e|-c|'a; b'|x")
        self.check("bash -o pipefail -c 'a b'", "a|b", "bash|-o|pipefail|-c|'a b'")
        self.check("""bash -c "bash -c \\"a b\\"" """, "a|b", 'bash|-c|"a b"', """bash|-c|"bash -c \\"a b\\"\"""")
        self.check("docker exec web sh -c 'a b'", "a|b", "docker|exec|web|sh|-c|'a b'")
        self.check("eval 'a b' c", "a|b|c", "eval|'a b'|c")
        self.check("trap 'a b' EXIT", "a|b", "trap|'a b'|EXIT")
        self.check("bash x.sh -c 'a b'", "bash|x.sh|-c|'a b'")

    def test_script_options_and_quoting(self):
        for opts in ("-euo pipefail -c", "-eo pipefail -c", "-euxo pipefail -c", "-eu -o pipefail -c", "--norc -c"):
            self.assertEqual(self.cmds(f"bash {opts} 'a b'")[0], ["a", "b"], opts)
        self.assertEqual(self.cmds("bash -c $'set -e\\na b'")[:2], [["set", "-e"], ["a", "b"]])
        self.assertEqual(self.cmds("bash <<E\n\\`a b\\`\nE")[1], ["a", "b"])

    def test_only_the_shell_s_own_heredoc_is_a_script(self):
        self.check("which bash && cat > n <<'E'\na b\nE", "which|bash", "cat")
        self.check("cat > r.sh <<'E' && bash -n r.sh\na b\nE", "cat", "bash|-n|r.sh")
        self.check("cat <<'E' | tr x y | bash\na b\nE", "cat", "tr|x|y", "bash", "a|b")

    def test_a_heredoc_read_by_a_shell_in_a_group(self):
        for text in ("(bash) <<'E'\na b\nE", "{ bash; } <<'E'\na b\nE", "cat <<'E' | (cd . && bash)\na b\nE",
                     "cat <<'E' | { bash; }\na b\nE", "bash -c \"$(cat <<'E'\na b\nE\n)\"", "eval \"$(cat <<E\na b\nE\n)\""):
            with self.subTest(text=text):
                self.assertIn(["a", "b"], self.cmds(text))
        self.assertNotIn(["a", "b"], self.cmds("(bash x); cat <<'E'\na b\nE"))

    def test_a_line_that_continues(self):
        self.check("a \\\nb", "a|b")
        self.assertEqual([push_rule.value(w) for w in self.cmds("git pu\\\nsh")[0]], ["git", "push"])
        self.check("# x \\\na b", "a|b")

    def test_commands_given_to_git(self):
        self.assertIn(["a", "b"], self.cmds("git rebase -x 'a b' HEAD~1"))
        self.assertIn(["a", "b"], self.cmds("git rebase --exec='a b' HEAD~1"))
        self.assertIn(["a", "b"], self.cmds("git submodule foreach --recursive 'a b'"))
        self.assertIn(["a", "b"], self.cmds("git submodule foreach a b"))

    def test_an_open_quote_hides_nothing(self):
        self.assertIn(["git", "push"], self.cmds("a 'b\ngit push"))

    def test_too_deep_is_an_error(self):
        for text in ("$(" * 5000, "(" * 5000, '"$(' * 5000):
            with self.assertRaises(push_rule.Unreadable):
                push_rule.read(text)

    def test_value(self):
        for raw, want in (("a", "a"), ('"a b"', "a b"), ("a'b'\"c\"", "abc"), ("a\\ b", "a b"), ('"a\\"b"', 'a"b'),
                          ("$x", None), ('"$x"', None), ("'$x'", "$x"), ("`x`", None), ("\\$x", "$x"), ("-", "-"),
                          ("~/a", os.path.expanduser("~/a")), ("$HOME/a", os.path.expanduser("~/a")), ("''", "")):
            self.assertEqual(push_rule.value(raw), want, raw)


class PushRepos(ScopeRepos):
    """`fac` is on main with a `feat` branch and an origin; `out` is an ordinary folder."""

    def setUp(self):
        super().setUp()
        self.commit(self.fac)
        self.commit(self.plain)
        self.origin = self.tmp / "origin.git"
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        git(self.fac, "remote", "add", "origin", str(self.origin))
        git(self.fac, "push", "-q", "origin", "main")
        git(self.fac, "remote", "set-head", "origin", "main")
        git(self.fac, "branch", "feat")
        self.out = self.tmp / "out"
        self.out.mkdir()

    def on(self, branch):
        git(self.fac, "switch", "-q", branch)


class PushLookTest(PushRepos):
    def look(self, cmd, cwd=None, **kw):
        try:
            push_rule.examine(cmd, str(cwd or self.fac), **kw)  # look() would turn a bug into "unsure"
        except push_rule.Unreadable:
            pass
        return push_rule.look(cmd, str(cwd or self.fac), **kw)

    def check(self, want, *cmds, **kw):
        for cmd in cmds:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.look(cmd, **kw), want)

    BARE = ("git push", "git push origin", "git push -u origin HEAD", "git push origin @", "git push --force-with-lease",
            "git push -f origin", "git push origin +HEAD", "git push -o ci.skip origin", "git push --follow-tags",
            "git -c a=b push", "git --no-pager push", "git push origin $(git branch --show-current)",
            'git push -u origin "$(git rev-parse --abbrev-ref HEAD)"', "x && git push 2>&1 | tail -3", "GIT_TRACE=1 git push",
            "timeout 60 git push", "/usr/bin/git push", "git push&", "git push>log")

    def test_a_push_of_the_current_branch(self):
        self.check("here", *self.BARE)
        self.on("feat")
        self.check(None, *self.BARE)

    def test_a_named_default_branch(self):
        self.on("feat")
        self.check("named", "git push origin main", "git -C . push origin main", "git -c a=b push origin main",
                   'bash -c "git push origin main"', "(cd x && git push origin main)", "$(git push origin main)",
                   "git push origin feat && git push origin main", "git push origin feat main", "git push origin HEAD:main",
                   "git push origin +main", "git push origin :main", "git push -d origin main", "git push origin 'main'",
                   "git push origin feat:refs/heads/main", "git push origin heads/main", "git push origin main>log",
                   "git push origin $B:main", "git push $REMOTE main", "git $OPTS push origin main", "git push --repo origin x main",
                   "git -C $D push origin main", "bash <<E\ngit push origin main\nE", "eval git push origin main",
                   "git push origin master", "git --git-dir=.git --work-tree . push origin main")

    def test_the_repo_s_own_default_branch(self):
        d = self.repo("dev")
        self.commit(d)
        git(d, "branch", "-m", "develop")
        git(d, "update-ref", "refs/remotes/origin/develop", "HEAD")
        git(d, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/develop")
        self.check("named", f"git -C {d} push origin develop", f"cd {d} && git push origin develop")
        self.check("here", f"git -C {d} push", f"cd {d} && git push")
        self.check(None, "git push origin develop")
        self.check("named", "git push origin trunk", extra=("trunk",))

    def test_every_branch_at_once(self):
        self.on("feat")
        self.check("named", "git push --all", "git push origin --all", "git push --mirror", "git push --mirr", "git push --al",
                   "git push --branches origin", "git push origin :", "git push origin +:",
                   "git push origin 'refs/heads/*:refs/heads/*'", "git push origin 'm*'")
        self.check(None, "git push origin 'task/*:task/*'", "git push --atomic origin feat")

    def test_pushes_that_send_no_branch(self):
        self.check(None, "git push --tags", "git push origin --tags", "git push origin v1.0", "git push origin tag v1.0",
                   "git push origin refs/tags/main", "git push origin 'refs/tags/*'")
        git(self.fac, "switch", "-q", "--detach")
        self.check(None, "git push")

    def test_text_is_not_a_command(self):
        self.check(None, "git stash push", "git stash push -m main", 'git commit -m "git push origin main"',
                   "git commit -m 'explain git push --all'", "git commit -m \"$(cat <<'EOF'\nfix\n\ngit push\nEOF\n)\"",
                   "gh pr create --body 'run git push --mirror'", "# git push", "echo 'git push'", "grep -rn 'git push' .",
                   "cat > f.sh <<'E'\ngit push origin main\nE", "git log --grep push", "git config push.default simple",
                   "npm run push", "git commit -m 'POST repos/o/r/merges'", "gh pr create --body 'see repos/o/r/merges'")

    def test_a_switch_in_the_same_command(self):
        self.check(None, "git switch -c fix && git commit -m x && git push -u origin HEAD", "git switch feat && git push",
                   "git checkout -b fix && git push", "git checkout feat && git push", "git switch -c fix\ngit add .\ngit push",
                   "git checkout -b fix origin/main && git push -u origin HEAD", "git checkout --orphan new && git push",
                   "git switch -c a && git switch -c b && git switch a && git push", "git switch -C feat main && git push",
                   "git branch -M work && git push", "git switch --detach && git push",
                   "(git switch -c fix) && git push", "git -C . switch -c fix && git push")
        self.on("feat")
        self.check("here", "git switch main && git push", "git checkout main && git merge feat && git push",
                   "git checkout -q main; git push origin HEAD", "git branch -M main && git push",
                   "mkdir -p d; git switch main && cd .factory && git push", "git -C . switch main && git push")
        self.check(None, "git checkout main -- a.txt && git push", "git checkout -- main && git push",
                   "git checkout a.txt && git push", "git checkout main a.txt && git push", "git switch main && git switch feat && git push")

    def test_a_switch_that_would_fail(self):
        self.check("here", "git switch -c feat; git push", "git checkout -b feat; git push -u origin HEAD", "git switch gone; git push")
        self.on("feat")
        self.check(None, "git fetch && git switch new && git push")

    def test_a_switch_that_may_not_run(self):
        self.check("here", '[ -n "$(git status --porcelain)" ] && git switch -c wip; git push',
                   "if ! git diff --quiet; then git switch -c wip; git commit -am x; fi\ngit push -u origin HEAD",
                   "test -f a || git switch -c wip; git push", "git diff --quiet || git switch -c wip\ngit push",
                   "case $x in a) git switch -c wip;; esac; git push", "for i in $x; do git switch -c wip; done; git push",
                   "if a; then git switch -c wip; else git status; fi; git push",
                   "git switch -c feat 2>&1 | tail -1 && git push", "git switch gone || true; git push",
                   "case $x in a) git switch -c wip;; b) git push;; esac")
        self.check(None, '[ -n "$x" ] && git switch -c wip && git push', "if a; then git switch -c wip; git push; fi",
                   "git switch new || git switch -c new; git push", "git switch feat 2>/dev/null || git switch -c feat\ngit push",
                   "git rev-parse --verify new && git switch new || git switch -c new; git push -u origin HEAD",
                   "git switch gone || exit 1; git push", "git switch gone || { echo no; exit 1; }\ngit push",
                   "if a; then git switch -c wip; else git switch -c wop; fi; git push",
                   "if a; then echo no; exit 1; fi; git switch -c wip; git push", "git fetch && git switch new && git push",
                   "git add . && git switch -c wip\ngit commit -m x\ngit push -u origin HEAD")
        self.check("here", "exit 1; git push", "(exit 1); git push", "if a; then exit 1; fi; git push")
        self.on("feat")
        self.check("here", "[ -f a ] && git switch main; git push", "for i in 1 2; do git push; git switch main; done",
                   "if a; then git switch main; fi && git push")
        self.check("unsure", f"[ -d x ] && cd {self.plain}; git push")
        self.check(None, "[ -d .factory ] && cd .factory; git push")

    def test_leaving_early_keeps_the_branch_in_play(self):
        self.check("here", "( [ -d nope ] && git switch -c fix || exit 1 ); git push",
                   "if a; then exit 1; else git switch -c fix; fi; git push")
        self.check(None, "git switch gone || { echo no; return 1; }; git push", "cd .factory || exit 1\ngit switch -c x\ngit push")
        self.on("feat")
        self.check("unsure", 'for b in main master; do git switch "$b" 2>/dev/null && break; done; git push')
        self.check("here", "sync() { if [ -d sub ]; then git switch main; return 0; fi; git switch wip; }; sync; git push",
                   "for i in 1 2; do if a; then git switch main; break; fi; git switch feat; done; git push",
                   "f() { for i in 1; do git switch main; return; done; git switch feat; }; f; git push",
                   "out=()\n{ git switch main; git push; } 2>&1 | cat")
        self.check(None, "cleanup() { git switch main; }\ntrap cleanup EXIT\ngit push", "trap 'git switch main' EXIT; git push")
        self.check("here", "git switch main; f() { git push; }\ntrap f EXIT")

    def test_any_check_before_a_switch_may_fail(self):
        self.check("here", *(c + " && git switch -c fix; git push" for c in (
            "{ [ -d nope ]; }", "command -v zzz", "ls zz", "diff -q a b", "git config --get x.y", "(exit 1)", "npm test",
            "git diff --quiet", "! true")), "t() { [ -d nope ]; }; t && git switch -c fix; git push",
                   "[ -d nope ] && git branch fix; git switch fix; git push")
        self.check("unsure", "cd nope && git switch -c fix; git push")
        self.check(None, "npm test && git switch -c fix && git push", "mkdir -p d && git switch -c fix\ngit push",
                   "cd .factory && git add . && git switch -c fix\ngit push")

    def test_a_switch_in_one_of_several_folders(self):
        self.check("unsure", "popd && git checkout -b fix gone; git push -f origin HEAD", "cd nope; git checkout -b feat; git push -f",
                   "cd - && git switch -c feat; git push")
        self.check(None, "cd $D && git switch -c x && git push", "cd $D; git switch -c x; git push")
        self.on("feat")
        self.check("unsure", "git checkout -q main || popd && git switch -c feat; git push -u origin HEAD")

    def test_a_branch_or_worktree_that_exists_already(self):
        self.on("feat")
        self.check("here", "git switch main && git branch feat && git switch feat; git push",
                   "git switch -C fix && git switch main && git branch fix && git switch feat; git push",
                   "git worktree add ../w feat && git switch wip || git switch main; git push")
        self.check(None, "git switch main && git branch -f feat && git switch feat; git push")

    def test_a_branch_the_command_renames_or_deletes(self):
        self.check("here", "git branch -m feat old; git switch feat; git push", "git branch -D feat; git switch feat; git push")
        self.check(None, "git branch -m feat old; git switch old; git push", "git branch -D feat; git switch -c feat; git push")

    def test_a_value_attached_to_an_option(self):
        self.check("here", "git push -onotify", "git push -uonotify", "git push -ofoo origin HEAD")
        self.check("named", "git -C . push -onotify origin main")
        self.check(None, "git switch --create=fix && git push -u origin HEAD", "git switch --cre=fix && git push", "git push -fn")
        self.on("feat")
        self.check("named", "git -C . push -ofoo origin main", "git -C . push -o foo origin main", "git -C . push -uo foo origin main")
        self.check("here", "git switch --force-create=main && git push", "git switch --force-create main && git push",
                   "git checkout --orphan=main && git push", "git switch --discard-changes main && git push")

    def test_a_branch_that_may_have_been_created(self):
        self.check("here", "if a; then git branch fix feat; fi; git switch -c fix; git push",
                   "f() { if a; then git branch fix feat; fi; git switch -c fix; }; f; git push")

    def test_worktrees_share_their_branches(self):
        git(self.fac, "worktree", "add", "-q", "-b", "wtb", str(self.tmp / "wt"))
        self.check("here", "git -C ../wt branch fix; git switch -c fix; git push")
        self.check(None, "git -C ../wt branch fix; git switch fix; git push")

    def test_a_switch_somewhere_unknown_is_not_forgotten(self):
        self.on("feat")
        self.check("unsure", "git -C $D switch main; if a; then git switch -C fix; fi; git push")

    def test_a_branch_the_command_made_already(self):
        self.check("here", "git switch -c fix; git switch main; git switch -c fix; git push")
        self.check(None, "git switch -c fix; git switch main; git switch fix; git push", "git stash branch fix && git push")

    def test_functions_run_where_they_are_called(self):
        self.check(None, "f() { git push; }", "f() { git push; }; git switch -c wip; f", "f() { git switch -c wip; }; f; git push",
                   "function f { git push; }\ngit switch -c wip\nf")
        self.check("here", "f() { git push; }; f", "function f() { git push; }; f")
        self.on("feat")
        self.check("here", "deploy() { git push -u origin HEAD; }; git switch main; deploy",
                   "g() { git push; }; f() { g; f; }; git switch main; f", "f() { f() { git switch main; git push; }; f; }; f")
        self.check("named", "f() { if a; then git push origin main; fi; }; f x", "f() { git push origin main", "f() ( git push origin main )")

    def test_a_branch_open_in_another_worktree(self):
        git(self.fac, "worktree", "add", "-q", str(self.tmp / "wt"), "feat")
        self.check("here", "git switch feat; git push", "git switch -c fix nonexist; git push")
        self.check(None, "git switch feat && git push", "git switch --ignore-other-worktrees feat; git push",
                   "git switch -c fix feat; git push")

    def test_a_new_worktree(self):
        self.check(None, "git worktree add -b fix ../fix && cd ../fix && git push -u origin HEAD",
                   "git worktree add ../fix -b fix origin/main && git -C ../fix push -u origin HEAD",
                   "git worktree add ../fix && cd ../fix && git push", "git worktree add ../w feat && cd ../w && git push")
        self.check("here", "git worktree add ../fix && git push", "git worktree add -f ../w main && cd ../w && git push")

    def test_a_new_worktree_that_git_would_refuse(self):
        self.check("unsure", "git worktree add -b feat ../f; cd ../f; git push")
        self.check(None, "git worktree add ../f -b fix && cd ../f/sub && git push -u origin HEAD")
        self.check("here", "git worktree add ../f2 feat && git switch feat; git push")
        git(self.fac, "worktree", "add", "-q", "-b", "wtb", str(self.tmp / "wt"))
        self.check("unsure", "git worktree add ../f wtb; cd ../f; git push")
        self.check("here", "cd ../wt | cat; git push")

    def test_other_ways_to_change_the_branch(self):
        self.check(None, "git branch fix && git switch fix && git push -u origin HEAD", "git branch -f fix main; git switch fix; git push",
                   'git switch -c "fix-$(date +%s)" && git push -u origin HEAD', "git checkout -b fix-$N; git push")
        self.check("unsure", 'git switch -c "$B" && git push', 'git switch -c "ma$B" && git push')
        self.on("feat")
        self.check("here", "git rebase feat main && git push", "git branch -Mq main && git push -f origin HEAD",
                   "git symbolic-ref HEAD refs/heads/main && git push")
        self.check(None, "git rebase main && git push -f", "git rebase --onto main feat && git push", "git rebase -i main; git push")

    def test_moving_between_folders(self):
        self.on("feat")
        (self.fac / "sub").mkdir()
        self.check(None, 'cd "$(git rev-parse --show-toplevel)" && git push', "cd $PWD/sub && git push", "cd $(pwd) && git push",
                   "cd sub && ls && cd - && git push", "pushd sub && ls && popd && git push",
                   'git -C "$(git rev-parse --show-toplevel)" push')
        self.check("here", 'git -C "$PWD" switch main && git push', 'git -C "$(git rev-parse --show-toplevel)" switch main && git push',
                   '(cd "$PWD" && git switch main); git push', f"cd {self.out} && cd - && git switch main && git push")
        self.check("unsure", "git -C $D switch main && git push", "cd $D && cd ../x && git push")
        self.check(None, "git -C $D switch fix && git push", "cd $A && git switch main; cd $B && git switch -c x && git push")
        self.check("unsure", "git switch -c fix && git -C $R switch main && git push")
        self.check("here", "git checkout --conflict merge main; git push")

    def test_other_spellings_of_the_current_branch(self):
        names = ('"$(git branch --show-current 2>/dev/null)"', "`git branch --show-current`", "$(git rev-parse --abbrev-ref @)",
                 "$(git symbolic-ref HEAD)", "$(git symbolic-ref --short -q HEAD)", "$(git -C . branch --show-current)",
                 'HEAD:"$(git branch --show-current)"', "HEAD:refs/heads/$(git rev-parse --abbrev-ref HEAD)")
        self.check("here", *("git push origin " + n for n in names))
        self.on("feat")
        self.check(None, *("git push origin " + n for n in names))
        self.check("named", "git push origin {main,feat}", "git push origin {feat,HEAD:main}")
        self.check(None, "git push origin {feat,fix}")

    def test_settings_written_by_the_command(self):
        self.on("feat")
        self.check("here", "git config remote.origin.push HEAD:main && git push", "git config set push.default matching; git push",
                   "git branch -u origin/main && git -c push.default=upstream push",
                   "git branch --set-upstream-to=origin/main; git -c push.default=upstream push",
                   "git switch -c x origin/main && git -c push.default=upstream push",
                   "git switch -c x origin/main && git -c push.default=upstream push origin x")
        self.check(None, "git config push.autoSetupRemote true && git push", "git config push.default current && git push",
                   "git switch -c x && git -c push.default=upstream push -u origin x")

    def test_a_detached_head_with_settings(self):
        git(self.fac, "switch", "-q", "--detach")
        self.check("here", "git -c push.default=matching push", "git -c remote.origin.mirror=true push",
                   "git -c remote.origin.push=HEAD:main push", "git -c remote.origin.push=refs/heads/*:refs/heads/* push",
                   "git -c remote.origin.push=: push")
        self.check(None, "git push", "git push origin HEAD:x")

    def test_pushes_that_send_nothing(self):
        self.check(None, "echo Now run git push", "git push --dry-run", "git push -n", "git push --help", "git push --all --dry-run",
                   "which git push", "git branch --merged | xargs git push origin --delete")
        self.check("named", "git send-pack origin main", "git subtree push --prefix=x origin main", "git subtree push -P x origin main",
                   "echo x | xargs git push origin main")
        self.check(None, "git subtree push --prefix=x origin pages")

    def test_the_branch_cant_be_worked_out(self):
        self.check("unsure", "git switch - && git push", "git switch $B && git push", "git checkout @{-1} && git push",
                   "cd $D && git push", "cd gone && git push", "gh pr checkout 5 && git push", "cd - && git push",
                   "env -C x git push", "git -C $D push", "popd && git push", "git checkout - && git push")
        self.check(None, "cd $D && git switch -c x && git push -u origin HEAD", "cd $D && git push origin feat",
                   "git switch - && git push origin feat")
        self.assertEqual(push_rule.look("git push", None), "unsure")

    def test_folders(self):
        wt = self.tmp / "wt"
        git(self.fac, "worktree", "add", "-q", str(wt), "feat")
        self.check(None, f"cd {wt} && git push", f"git -C {wt} push", f"cd {self.tmp} && cd wt && git push",
                   f"pushd {wt} && git push", f"(cd {self.fac}); cd {wt}; git push", f"GIT_DIR={wt}/.git git push")
        self.check("here", f"cd {self.fac} && git push", f"git -C {self.fac} push", f"(cd {self.fac} && git push)",
                   f"cd {self.fac}/.factory && git push", cwd=wt)
        self.check(None, f"(cd {self.fac} && ls); git push", f"X=$(cd {self.fac} && ls); git push",
                   f"cd {self.fac} && git switch main; cd {wt} && git push", cwd=wt)
        link = self.out / "link"
        (self.fac / "sub").mkdir()
        link.symlink_to(self.fac / "sub")
        self.check("here", "cd -P link/.. && git push", "git -C link/.. push", "cd link && git push", cwd=self.out)
        self.check(None, "cd link/.. && git push", cwd=self.out)

    def test_git_settings_that_send_the_branch_elsewhere(self):
        self.on("feat")
        git(self.fac, "branch", "-q", "--set-upstream-to=origin/main")
        self.check(None, "git push", "git push origin feat")
        self.check("here", "git -c push.default=upstream push")
        git(self.fac, "config", "push.default", "upstream")
        self.check("here", "git push", "git push origin HEAD", "git push origin feat")
        self.check(None, "git push origin feat:feat")
        git(self.fac, "config", "push.default", "matching")
        self.check("here", "git push")
        self.check(None, "git push origin HEAD")
        git(self.fac, "config", "push.default", "nothing")
        self.check(None, "git push")
        git(self.fac, "config", "--unset", "push.default")
        git(self.fac, "config", "remote.origin.push", "HEAD:refs/heads/main")
        self.check("here", "git push")
        git(self.fac, "config", "remote.origin.push", "refs/heads/feat:refs/heads/main")
        self.check("here", "git push", "git push origin feat")
        git(self.fac, "config", "remote.origin.push", "refs/heads/feat:refs/for/review")
        self.check(None, "git push")
        git(self.fac, "config", "--unset", "remote.origin.push")
        git(self.fac, "config", "remote.origin.mirror", "true")
        self.check("here", "git push")

    def test_the_merges_api(self):
        self.check("api", "gh api -X POST repos/o/r/merges", "gh api repos/{owner}/{repo}/merges -f base=main",
                   'gh api "repos/$O/$R/merges" -f base=main', "gh api /repos/$FULL/merges", "bash -c 'gh api repos/o/r/merges'",
                   "gh api repos/$(gh repo view -q .x)/merges", "curl -d '{}' https://api.github.com/repos/o/r/merges",
                   "gh api --method POST repos/o/r/merges?x=1", "curl -X POST $GITHUB_API_URL/repos/o/r/merges",
                   'gh api -X POST "$API/repos/o/r/merges"', "curl ${API:-https://x}/repos/o/r/merges",
                   "curl --url=https://api.github.com/repos/o/r/merges", "curl --url https://api.github.com/repos/o/r/merges")
        self.check(None, "gh api repos/o/r/merges-list", "gh api repos/o/r/contents/merges.md", "cat repos/o/r/merges")

    def test_the_most_serious_wins(self):
        self.check("named", "git push; git switch -; git push; git push origin main")
        self.check("here", "git switch - ; git push; git switch main; git push")

    def test_failures_are_unsure(self):
        self.check("unsure", "$(" * 5000 + "git push")
        self.check(None, "$(" * 5000)
        deep = "; " + "(" * 45 + "a" + ")" * 45
        self.check("api", "gh api -X POST repos/o/r/merges" + deep, "curl $API/repos/o/r/merges" + deep)
        self.check(None, "cat repos/o/r/merges" + deep)
        bad = self.tmp / "bin"
        bad.mkdir()
        (bad / "git").write_text("#!/bin/sh\nexec /bin/sleep 30\n")
        (bad / "git").chmod(0o755)
        g = Git(1)
        g.env["PATH"] = str(bad)
        old, os.environ["PATH"] = os.environ["PATH"], str(bad)
        try:
            t = time.time()
            self.check("unsure", "git push; git push; git push origin HEAD", git=g)
            self.check("named", "git push origin main", git=g)
            self.check(None, "git push origin feat", git=g)
            self.assertLess(time.time() - t, 4)
        finally:
            os.environ["PATH"] = old


class PushGuardTest(PushRepos):
    """The real hook script."""

    def decision(self, cmd, cwd=None, python=sys.executable, project=None):
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"}
        if project:
            env["CLAUDE_PROJECT_DIR"] = str(project)
        p = subprocess.run([python, str(HOOKS / "merge_guard.py")], env=env, text=True, capture_output=True,
                           input=json.dumps({"cwd": str(cwd or self.fac), "tool_name": "Bash", "tool_input": {"command": cmd}}))
        self.assertEqual(p.returncode, 0, p.stderr)
        if not p.stdout.strip():
            return None, ""
        out = json.loads(p.stdout)["hookSpecificOutput"]
        return out["permissionDecision"], out["permissionDecisionReason"]

    FORMS = ("git push", "git push -u origin HEAD", "git -C . push origin main", "git -c a=b push origin main", "git push --all",
             "git push --mirror", 'bash -c "git push origin main"', "(cd . && git push origin main)",
             "gh api -X POST repos/o/r/merges")
    ORDINARY = ("git push -u origin feat", "git switch -c fix && git push -u origin HEAD", 'git commit -m "x: git push --all"',
                "git stash push", "git push origin --tags", "git pull", "gh pr view 5")

    def test_inside(self):
        for cmd in self.FORMS:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.decision(cmd)[0], "deny")
        for cmd in self.ORDINARY:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.decision(cmd), (None, ""))
        self.on("feat")
        self.assertEqual(self.decision("git push"), (None, ""))

    def test_integration_branch_pushes(self):
        """The merge guard allows named pushes of integration branches."""
        for branch in ("wave/invoices-w1", "plan/invoices"):
            with self.subTest(branch=branch):
                self.assertEqual(self.decision(f"git push -u origin {branch}"), (None, ""))

    def test_the_messages(self):
        self.assertEqual(self.decision("git push")[1],
                         "Factory policy: no direct pushes to the default branch — this push could land on it. Open a PR "
                         "with `fx pr`, or name your feature branch: `git push -u origin <branch>`.")
        self.assertEqual(self.decision("git switch - && git push")[1],
                         "Factory policy: the guard can't tell which branch this push would send. Name it: "
                         "`git push -u origin <branch>`.")
        self.assertIn("open a PR with `fx pr`", self.decision("git push --all")[1])
        self.assertIn("merge only with `fx merge <pr>`", self.decision("gh api repos/o/r/merges")[1])

    def test_outside_nothing_new_is_blocked(self):
        for cmd in ("git push origin main && curl https://x.com/merges", "git push", "git push -u origin HEAD", "git -C . push origin main", "git push --all", "git push --mirror",
                    'bash -c "git push origin main"', "cd $D && git push", "mkdir b && cd b && git push", "git switch - && git push"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.decision(cmd, cwd=self.plain), (None, ""))

    def test_outside_a_named_push_that_cant_be_checked_asks(self):
        for cmd in ("git -C $D push origin main", 'bash -c "cd $D && git push origin main"', "git push --mirror work:o/r",
                    "gh api -X POST repos/other/repo/merges"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.decision(cmd, cwd=self.plain)[0], "ask")

    def test_from_outside_into_a_factory_repo(self):
        link = self.out / "link"
        (self.fac / "sub").mkdir()
        link.symlink_to(self.fac / "sub")
        for cmd in (f"cd {self.fac} && git push", f"git -C {self.fac} push origin main", "cd -P link/.. && gh pr merge 5",
                    "git -C link/.. push origin main"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.decision(cmd, cwd=self.out)[0], "deny")
        self.assertEqual(self.decision("git push", cwd=self.plain, project=self.fac)[0], "deny")

    def test_loosening_settings_ask(self):
        """`fx settings set docs.paths …`, `docs.never`, `land.enabled`, with `--global` before or after → `ask`;
        `fx settings set delivery.mode '"wave"'` and `fx settings` → no answer."""
        fx = "python3 /x/scripts/fx settings"
        loosening = (f"""{fx} set docs.paths '["**/*.md"]'""", f"""{fx} set docs.never '[]'""",
                     f"{fx} set land.enabled true", f"{fx} set --global land.enabled true",
                     f"""{fx} set docs.paths '["a/**"]' --global""", f"{fx} set 'land.enabled' true",
                     f"{fx} set \\\n  land.enabled true",
                     f"""{fx} set qa.host_only_checks '[]'""",
                     f"""{fx} set qa.host_only_checks '[]' --global""",
                     f"""{fx} set --global qa.host_only_checks '[]'""")
        for cmd in loosening:
            for cwd in (self.fac, self.plain):
                with self.subTest(cmd=cmd, cwd=cwd):
                    decision, reason = self.decision(cmd, cwd=cwd)
                    self.assertEqual(decision, "ask")
                    self.assertIn("loosen", reason)
        for cmd in (f"""{fx} set delivery.mode '"wave"'""", fx, "python3 /x/scripts/fx settings suggest"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.decision(cmd), (None, ""))

    def test_a_settings_key_the_guard_cant_read_asks(self):
        """`fx settings set` asks unless every key it is given is, literally, one that can't loosen the gate."""
        fx = "python3 /x/scripts/fx settings"
        for cmd in (f"{fx} set $KEY true", f'{fx} set "${{K}}" true', f"{fx} set $(cat k) true", f"{fx} set `cat k` true",
                    f"""{fx} set "docs.paths" '[]'""", f"{fx} set 'land.enabled' true", f"""{fx} set docs"."paths '[]'""",
                    f"{fx} set land\\.enabled true", f"{fx} set ci.drafts true", f"{fx} set delivery.mode$X true",
                    f"{fx} set delivery.\\\nmode$X true", f"{fx} set --global $KEY true", f"{fx} set", f"echo k | xargs {fx} set",
                    f"{fx} $G set land.enabled true", f"""{fx} "set" $KEY true""",
                    f"""{fx} set delivery.mode '"wave"' && {fx} set $KEY true""",
                    f"""{fx} set ci.draft_until_qa_pass true; {fx} set docs.never '[]'""",
                    # quote/backslash-split `set` verb must ask
                    f"{fx} s'e't land.enabled true", f"{fx} se\\t land.enabled true",
                    f'{fx} "se"t land.enabled true', f"""{fx} s'e't delivery.mode '"wave"'""",
                    # a redirect before `set` is not the end of the command
                    f"{fx} &>/tmp/l set land.enabled true", f"{fx} >|/tmp/l set land.enabled true",
                    f"{fx} &>>/tmp/l set land.enabled true", f"{fx} 2>&1 set land.enabled true",
                    f"{fx} <&3 set land.enabled true"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.decision(cmd)[0], "ask")
        for key in ("ci.draft_until_qa_pass", "delivery.mode", "github.user"):
            for cmd in (f"{fx} set {key} x", f"{fx} set '{key}' x", f'{fx} set "{key}" x',
                        f"{fx} set --global {key} x", f"{fx} set {key} x --global"):
                with self.subTest(cmd=cmd):
                    self.assertEqual(self.decision(cmd), (None, ""))
        for cmd in (fx, f"{fx} suggest", f"{fx} | grep set", f"{fx} && set -e", f"{fx} |& grep set",
                    f"{fx} || set -e", f"{fx} 2>&1 | grep set", f"{fx} & set -e",
                    f"""{fx} set delivery.mode '"wave"' && {fx} set github.user me"""):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.decision(cmd), (None, ""))

    @unittest.skipUnless(os.path.exists("/usr/bin/python3"), "no system python")
    def test_old_python(self):
        self.assertEqual(self.decision("git push", python="/usr/bin/python3")[0], "deny")
        self.assertEqual(self.decision("git push origin feat", python="/usr/bin/python3"), (None, ""))

    def test_a_huge_command_is_quick(self):
        texts = ["git push " * 11000, "git push origin feat; " * 4500, "'x'" * 33000, '"' * 60001, "$(git push origin feat) " * 4000,
                 "<<a " * 25000, "((" * 50000, "`a` " * 25000, "git -c " * 14000, "git switch -c a; git push; " * 3500,
                 "bash -c 'git push origin feat'; " * 3000, "cd a; git push origin feat; " * 3500, "a" * 100000,
                 "git commit -m \"$(cat <<'E'\n" + "text; it's \"quoted\" git push\n" * 3500 + "E\n)\" && git push origin feat",
                 "repos/" * 16000 + "/merges", "echo; " + "x git a " * 12000 + "; git push", "f() { " * 12000, "f() { f; f; }; f; git push;" * 3000,
                 "f() { g; g; }; g() { h; h; }; h() { f; f; }; f; " * 1500, "if a; then git switch x; fi; git push; " * 2500, "\\" * 100000, "${a" * 30000, "git push origin " + "a/" * 50000]
        texts += ["[ -d $a ] && cd $a; " * 4000 + "git push", "if [ x ]; then cd $d; fi; " * 3500 + "git push",
                  "cd $a; " * 14000 + "git push", "}\n" * 40000 + "git push", "{ " * 20000 + "a; " + "}; " * 20000 + "git push",
                  "{ a; }; " * 11000 + "git push", "f() { return; }; f; " * 5000 + "git push", "x || { a; exit; }; " * 5000 + "git push"]
        slow, old = [], ["/usr/bin/python3"] if os.path.exists("/usr/bin/python3") else []
        for text in texts:
            for python in [sys.executable] + (old if "$" in text[:20] else []):
                t = time.time()
                self.decision(text, python=python)
                if time.time() - t > 5:
                    slow.append((python, text[:20], time.time() - t))
        self.assertEqual(slow, [])


class FxCallGuardTest(PushRepos):
    """Waivers and settings changes: text that can't run never asks, words from a variable do (#140)."""
    WAIVER = "fx reply 7 T1 --ignore later"
    SETTING = "fx settings set land.enabled true"

    decision = PushGuardTest.decision

    def each(self, want, *commands):
        for cmd in commands:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.decision(cmd)[0], want)

    def test_text_that_cannot_run_is_no_command(self):
        for text in (self.WAIVER, self.SETTING):
            self.each(None, f"cat > brief.md <<'EOF'\nThe owner runs {text} later.\nEOF",
                      f"mkdir -p d && cat > d/brief.md <<EOF\n{text}\nEOF\nls d",
                      f"cat > b.md <<'EOF'\n{text}\nEOF\npython3 /x/scripts/fx run a --via codex --brief b.md --cd .",
                      f"git commit -m '{text}'", f"git add -A && git commit -qm '{text}' && git push -u origin feat",
                      f"git commit -m \"$(cat <<'EOF'\n{text}\n\nit's done\nEOF\n)\"",
                      f"cd /x && git commit -m '{text}' | tail -1", f"B=\"$(cat <<'EOF'\n{text} (later)\nEOF\n)\"; gh pr create --body \"$B\"",
                      f"gh issue comment 5 --body '{text}'", f"echo '{text}'", f"grep -rn '{text}' docs | head -5",
                      f"git commit -q \\\n  -m 'Title' \\\n  -m \"The owner's \\\"{text}\\\" (#140)\" 2>&1 | tail -3",
                      f"# {text}\nfx next 7\ngit status --short # {text}",
                      f"git commit -qm '{text}' && git push -u origin feat 2>&1 | tail -2 && git log --oneline -3",
                      f"git commit -m \"$(cat <<'EOF'\nTitle (see #140) (#141)\n\n- {text}: a; b & c\nEOF\n)\" && echo '(done)'", f"gh pr comment 7 --body-file - <<'EOF'\n{text}\n\tEOF\nEOF\nfx next 7",
                      f"ls # {text}")
        self.each(None, "fx reply 7 T1 --fixed abc --note 'we no longer --ignore this'",
                  "fx reply 7 T1 --fixed abc; fx run a --via codex --brief b.md --cd . --ignore-limit",
                  "fx reply 7 T1 --fixed abc; git switch --ignore-other-worktrees feat",
                  "fx report 5 done --summary 'fx settings set land.enabled is next'")

    def test_text_that_may_run_still_asks(self):
        for text in (self.WAIVER, self.SETTING):
            self.each("ask", f"bash <<'EOF'\n{text}\nEOF", f"cat <<'EOF' | sh\n{text}\nEOF", f"echo '{text}' | bash",
                      f"cat > a.sh <<'EOF'\n{text}\nEOF\nbash a.sh", f"cat > a.sh <<'EOF'\n{text}\nEOF\n./a.sh",
                      f"echo '{text}' > a.sh; . ./a.sh", f"python3 - <<'EOF'\nimport os; os.system('{text}')\nEOF",
                      f"python3 -c \"import os; os.system('{text}')\"", f"ssh host '{text}'", f"ssh host <<< '{text}'",
                      f"bash -c '{text}'", f"eval '{text}'", f"echo $({text})", f"echo \"`{text}`\"",
                      f"git commit -m \"$({text})\"", f"cat <<EOF\n$({text})\nEOF", f"trap '{text}' EXIT",
                      f"git -c alias.w='!{text}' w", f"GIT_EDITOR='{text}' git commit", f"git rebase -x '{text}' main~1",
                      f"git commit -m '{text}'; git log -1 --format=%B | sh",
                      f"git() {{ eval \"$3\"; }}; git commit -m '{text}'", f"alias w='{text}'; w",
                      f"cat > .git/hooks/post-commit <<'EOF'\n{text}\nEOF\ngit commit -m x",
                      f"find . -exec {text} ';'", f"xargs {text}", f"timeout 60 {text}", f"env A=1 {text}",
                      f"(cd . && {text})", f"if true; then {text}; fi", f"echo 'open {text}", f"{text} # note",
                      "; " + "(" * 45 + "a" + ")" * 45 + f"; echo '{text}'")
        self.each("ask", "fx reply 7 T1 '--ignore' x", "fx reply 7 T1 --ig\"nore\" x", "fx reply 7 T1 --ignore=x",
                  "fx reply 7 T1 2>/dev/null --ignore x", "fx reply 7 T1 {--ignore,x}", "fx r'e'ply 7 T1 --ignore x",
                  "f() { fx reply 7 T1 \"$@\"; }; f --ignore x", "alias f='fx reply'; f 7 T1 --ignore x",
                  "set -- reply 7 T1 --ignore x; fx \"$@\"", "for c in 'reply 7 T1 --ignore x'; do fx $c; done")

    def test_what_asked_before_still_asks(self):
        """Commands an audit ran with a fake fx: each one waived or loosened, and an earlier version let it pass (#140)."""
        for text in (self.WAIVER, self.SETTING):
            script = f"#!/bin/sh\n{text}\nexit 1"
            self.each("ask", f"H=$(git rev-parse --git-path hooks); cat > $H/pre-commit <<'E'\n{script}\nE\ngit commit -m x",
                      f"cd .git\ncat > hooks/pre-commit <<'E'\n{script}\nE\ncd ..\ngit commit -m x",
                      f"cat > a.md <<'E'\n{script}\nE\ncp a.md .git/hooks/pre-commit\ngit commit -m x",
                      f"cat > ed.sh <<'E'\n{script}\nE\nexport GIT_EDITOR=./ed.sh\ngit commit",
                      f"cat > ed.txt <<'E'\n{script}\nE\nGIT_EDITOR='sh ed.txt' git commit",
                      f"cat > b/ls <<'E'\n{script}\nE\nPATH=\"$PWD/b:$PATH\"\nls",
                      f"cat > fx <<'E'\n{script}\nE\n./fx next 5", f"FX=bash; $FX -c '{text}'",
                      f"gh issue create --body '{text}'; gh issue view 5 -q .body | tee a.sh; sh a.sh",
                      f"gh issue create --body '{text}'; gh issue view 5 -q .body &>a.sh; sh a.sh",
                      f"xargs fx <<< '{text[3:]}'", f"function git {{ eval \"$3\"; }}\ngit commit -m '{text}'",
                      f"[[ $b =~ ^(a|b)#[0-9]+ ]] && {text}", f"ls @(a|b)#c; {text}", f"echo x\u00a0# a; {text}",
                      f"read x <<'E'\n$({text})\nE\necho ${{(e)x}}", f"echo *(e:'{text}':)", f"echo ${{(e):-'$({text})'}}",
                      f"[[ 'a[$({text})0]' -eq 0 ]]", f"read x <<< 'a[$({text})0]'; echo $((x))",
                      f"git fetch --upload-pack='{text}' .", f"git commit -m '{text}'; python3 t.py", f"npm exec -- {text}",
                      f"B='{text}'; python3 -c \"import os; os.system('$B')\"", f"X=$(python3 -) <<< \"os.system('{text}')\"",
                      f"date '+os.system(\"{text}\")' | python3 -", f"printf '-v' FX bash; $FX -c '{text}'",
                      f"printf '%d' 'a[$({text})0]'",
                      f"echo \"$\\\n({text})\"", f"x=a; i='x[$({text})1]'; echo $x[i]", f"A='*(e:{text}:)'; ls $~A",
                      f"B='{text}'; git fetch --upload-pack=\"$B\" .", f"git fetch --upload-pack='{text.replace(' ', ' ' + chr(92) + chr(10), 1)}' .",
                      f"git commit -m '{text}'; git log -1 --format=%B \"--output=a.sh\"",
                      f"O=--output=a.sh; git commit -m '{text}'; git log -1 --format=%B $O",
                      f"git commit -m \"$(cat <<'X'\n)\"b \n{text}\nX\n)\"", f"echo $['a[$({text})0]']",
                      f"git commit -m \"$(cat <<'EOF'\nfirst\nEOF)\"\n{text}\ngit commit -m \"$(cat <<'EOF'\nsecond\nEOF\n)\"",
                      f"B=$(cat <<'EOF'\nfix: a) b\n{text}\nEOF\n)", f"cat > a.md <<EOF\nEO\\\nF\n{text}\nEOF",
                      f"cat > a.md <<'EOF'\n\tEOF\ncat <<'X'\nEOF\n{text}\nX", f"cat <\\\n<EOF\ncat <<'X'\nEOF\n{text}\nX",
                      f"git commit -m '{text}'; git log -1 --format=%B --output=.git/hooks/pre-commit; git commit -m y",
                      # a third audit: the list of dangers was replaced by a grammar of what is plain
                      f"echo \"$(#)\" ; {text} ; echo \"\n)\"", f"git commit -m \"$(#140 done)\" ; {text} ; echo \"\n)\"",
                      f"true || echo \"$(echo a # )\" ; {text} ; echo \"\n)\"", f"X='PATH[$({text})]'; echo \"$#PATH[X] chars\"",
                      f"git commit -m \"$(cat <<'EOF'\n<<'X'\n#(\nEOF\n)\"; cat > a.md <<'EOF'\n)\"b \n{text}\nEOF",
                      f"git commit -m \"$(cat <<'EOF'\nEO\\\nF\n{text}\nEOF\n)\"; echo 'a)\" ;\n EOF\n'",
                      # a fourth audit: the grammar took too much
                      f"echo '{text}' > a.md; echo issue#140; . ./a.md", f"echo a#b | sh a.md; echo '{text}'",
                      f"git commit -m '{text}'#140; sh .git/COMMIT_EDITMSG", f"fx next 7#x; sh -c '{text}'",
                      f"echo '{text}' > a.md; git fetch --upload-pack=sh ./a.md", f"echo '{text}' > a.md; git push --receive-pack=sh ./a.md feat",
                      f"echo '{text}' > a.md; git push --exec sh ./a.md feat",
                      f"git commit -m \"$(cat <<'EOF'\nit's\nEOF\n)\" ; echo 'x) \" ; {text} #'",
                      f"git commit -m \"$(cat <<'EOF'\na \\(b) \" \n{text}\nz\nEOF\n)\"",
                      f"git commit -m \"$(cat <<'EOF'\n# (\n) $({text})\nEOF\n)\"",
                      f"git commit -m \"$(cat <<'EOF'\nfix: x #140 (part\none) $({text})\nEOF\n)\"",
                      f"git commit -m \"$(cat <<'EOF'\n(#1 (\n)\n) $({text})\nEOF\n)\"",
                      # not fx: an assignment, a variable that may be empty and an option come before the program
                      *(f"echo '{text}' > a.md; {first} a.md" for first in (
                          "X=/fx sh", "X+=/fx bash", "X=a/fx .", "X=/fx Y=/fx source", "$FX sh", "${FX} source",
                          "python3 -W/fx", "python3 -X/fx", "python3 $FX", "python3 ${FX}", "X=/fx python3")),
                      f"GID='PATH[$({text})]'", f"git fetch --upload-pack=$'{text.replace(' ', chr(92) + '040 ', 1)};:' .",
                      f"git commit -m 'fsmonitor = \"{text}\"'; git log -1 --format=%B --{{output=.git/config,no-color}}; git status",
                      f"printf $'\\x25d' 'PATH[$({text})]'", f"cat > a.md <<'E'\n{text} \nE\nF=$(<a.md)/fx; $F",
                      f"cat > a.md <<'EOF'\n\tcat > b.txt <<'EOF'\n\tx\n\tEOF\n\tcat > c.txt <<'END'\nEOF\n{text}\ncat > d.txt <<'END'\nx\nEND",
                      f"cat <<E > a.md\na\\\nE\ncat > b.md <<'X'\nE\n{text}\nX")
        self.each("ask", "f() { fx reply \"${@}\"; }; f 7 T1 --ignore x", "f() { fx reply 7 \"${@:1}\"; }; f T1 --ignore x",
                  "f() { fx reply 7 T1 --note=\"$@\"; }; f a --ignore x", "f() { fx reply 7 T1 --note \"${@}\"; }; f a --ignore x",
                  "f() { fx reply \"${(@)argv}\"; }; f 7 T1 --ignore x", "FX='fx reply 7'; $FX T1 --ignore x",
                  "for f in 'fx next' 'fx reply 7'; do $f T1 --ignore x; done", "set -- 7 T1 --ignore x; fx reply \"${@}\"",
                  "mkdir reply; fx reply* 7 T1 --ignore x", "fx reply 7 T1 -$'\\x2d'ignore x # reply --ignore",
                  "git commit -m '--ignore x'; X=$(git log -1 --format=%H --format=%s); fx reply 7 T1 $X",
                  "fx reply 7 T1 --{ignore,note} x", "fx reply 7 T1 $'\\x2d-ignore' x", "fx settings se\\\nt land.enabled true",
                  "gh issue create --body 'T1 --ignore x'; fx reply 7 $(gh issue view 5 --json body -q .body)")

    def test_a_script_written_here_is_read_like_a_command(self):
        """Found by running random commands with a fake fx (#140)."""
        for script in ("a=--; fx reply 7 T1 ${a}ignore x", "fx reply 7 T1 '--ignore' x", "k=set; fx settings $k land.enabled true"):
            self.each("ask", f"cat > a.sh <<'EOF'\n{script}\nEOF\nsh a.sh", f"echo {shlex.quote(script)} | sh",
                      f"bash <<'EOF'\n{script}\nEOF")
        self.each("ask", "cat > a.sh <<'E'\necho 7 T1 --ignore > w; fx reply $(cat w) x\nE\nchmod +x a.sh; ./a.sh")
        self.each("ask", "fx reply 7 T1 $(git rev-parse --ignore) later", "X=$(git rev-parse --ignore); fx reply 7 T1 $X later",
                  "O=--ignore; X=$(git rev-parse $O); fx reply 7 T1 $X later")
        self.each("ask", "echo $(( $(fx reply 7 T1 --ignore x) + 1 ))", "b=; fx ${b}reply 7 T1 --ignore x", "f() { fx \"$1\" set land.enabled true; }; f settings")

    def test_a_huge_command_is_quick(self):
        for text in ("fx reply 7 $T --fixed a; " * 4000, "k=a; " * 5000 + "fx $k " * 3000, "a=$b; b=$a; " * 3000 + "fx $a; " * 2000,
                     "fx \"$@\"; " * 3000 + "f $x; " * 3000, "bash -c 'fx $k'; " * 4000, "fx " + "$a" * 30000,
                     "echo 'fx reply $a'; " * 4000 + "sh x", "fx threads 7 " + "| read t " * 8000,
                     "git commit -m \"$(cat <<'E'\n" + "\n" * 90000 + "E\n)\"\nfx next 7", "fx next 7; echo " + "a/" * 40000, "cat <<E\nfx $k reply\nE\n" * 4000 + "sh x", "fx reply " * 9000,
                     "a=x; " + "".join(f"a{i}=$a$a; a=$a{i}; " for i in range(2000)) + "fx $a"):
            with self.subTest(text=text[:30]):
                started = time.time()
                self.decision(text)
                self.assertLess(time.time() - started, 5)

    def test_words_from_a_variable_ask(self):
        self.each("ask", "k='settings set land.enabled true'; fx $k", "k='settings set land.enabled true'\n\"$FX\" $k",
                  "k='--ignore'; fx reply 7 T1 $k x", "k=--ignore; fx reply 7 T1 \"$k\" x", "k=ignore; fx reply 7 T1 --$k x",
                  "a=--; b=ignore; fx reply 7 T1 $a$b x", "export k='--ignore x'; python3 /x/scripts/fx reply 7 T1 $k",
                  "T='T1 --ignore x'; fx reply 7 $T", "k=reply; fx $k 7 T1 --ignore x", "k=set; fx settings $k land.enabled true",
                  "k=\"$(cat words)\"; fx $k", "fx $(cat words)", "fx $UNSET_HERE", "fx reply 7 $(cat words)",
                  "read -r k < words; fx $k", "cat words | while read t; do fx reply 7 $t; done", "fx reply 7 T1 ${k:---ignore} x", "k=(reply 7 T1 --ignore x); fx \"${k[@]}\"",
                  "F=/x/scripts/fx; k='settings set land.enabled true'; $F $k", "F='python3 /x/scripts/fx'; $F reply 7 T1 --ignore x",
                  "k='settings set land.enabled true'; timeout 60 fx $k", "k='settings set land.enabled true'; bash -c \"fx $k\"",
                  "set -- settings set land.enabled true; fx \"$@\"", "k='land 5'; fx $k", "k='next 5'; k=\"$(cat w)\"; fx $k")
        self.assertIn("variable", self.decision("fx $UNSET_HERE")[1])
        self.assertIn("loosen", self.decision("k='settings set land.enabled true'; fx $k")[1])

    def test_ordinary_variables_stay_silent(self):
        self.each(None, "for pr in 5 6; do fx next $pr; done", "fx gate $PR --no-status", "fx pr $N --title \"$T\"",
                  "fx reply 7 \"$T\" --fixed \"$SHA\"", "PR=7; fx reply $PR \"$T\" --fixed abc --note \"$why\"",
                  "for t in PRRT_1 PRRT_2; do fx reply 7 $t --fixed abc1234; done",
                  "SHA=$(git rev-parse HEAD); fx reply 7 T1 --fixed $SHA", "fx reply 7 T1 --fixed $(git rev-parse --short HEAD)",
                  "for t in $(fx threads 7 | jq -r .id); do fx reply 7 $t --fixed abc; done",
                  "fx threads 7 | while read -r t; do fx reply 7 \"$t\" --fixed abc; done",
                  "SHA=$(git rev-parse HEAD); fx threads 7 | grep open | awk '{print $1}' | while read t; do "
                  "fx reply 7 $t --fixed $SHA; done",
                  "for c in 'next 5' 'gate 5'; do fx $c; done", "f() { python3 /x/scripts/fx \"$@\"; }; f next 5; f threads 5",
                  "for c in 'next 5' ready; do fx ${=c}; done", "cp /x/scripts/fx $D/old; python3 t.py; bash run.sh",
                  "T=$(fx threads 7 | awk 'NR>1{print $1}'); fx reply 7 $T --fixed $(git rev-parse --short HEAD)",
                  "b() { fx \"$@\"; }; b settings set delivery.mode '\"wave\"'; b settings suggest; set -e",
                  "SHA=$(cd . && git rev-parse HEAD 2>/dev/null || echo none); fx reply 7 T1 --fixed $SHA",
                  "SHA=$(git -C \"my dir\" show -s --format=%H); fx reply 7 T1 --fixed ${SHA:0:7}",
                  "PR=$(gh pr view --json number -q .number); fx reply $PR T1 --fixed abc",
                  "for t in $(jq -r '.[].id' threads.json); do fx reply 7 $t --fixed abc; done",
                  "for p in T1:abc T2:def; do fx reply 7 ${p%%:*} --fixed ${p##*:}; done", "fx ${1:-next} --help",
                  "fx() { python3 ~/x/scripts/fx \"${@}\"; }; fx next 7", "echo \"fx reply 7 $T done\"; ./gradlew test",
                  "fx next $PR || echo \"fx $STAGE failed\"; ./gradlew test",
                  "F=$PWD/scripts/fx; T=$(python3 $F threads 9 | awk 'NR>1{print $1}'); python3 $F reply 9 $T --fixed abc",
                  "F=/x/scripts/fx; $F threads 9 | while read -r t; do $F reply 9 $t --fixed abc; done",
                  "fx settings set github.user $U", "FX=/x/scripts/fx; $FX next 5", "echo $UNSET_HERE fx", "grep fx $F")


class LandGuardTest(PushRepos):
    def setUp(self):
        super().setUp()
        self.xdg = self.tmp / "xdg"
        common = subprocess.check_output(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                         text=True, cwd=self.fac).strip()
        name = hashlib.sha256(common.encode()).hexdigest()[:16]
        self.note = self.xdg / "software-factory" / "land" / f"{name}-5.json"

    def decision(self, cmd, omit=(), timeout=None, **overrides):
        data = dict(cwd=str(self.fac), session_id="abc", permission_mode="default",
                    tool_name="Bash", tool_input={"command": cmd})
        data.update(overrides)
        for key in omit:
            del data[key]
        p = self.run_payload(json.dumps(data), timeout=timeout)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)["hookSpecificOutput"] if p.stdout else {}

    def run_payload(self, payload, timeout=None):
        return subprocess.run([sys.executable, str(HOOKS / "merge_guard.py")], text=True, capture_output=True,
                              env=dict(os.environ, XDG_CONFIG_HOME=str(self.xdg)), input=payload, timeout=timeout)

    def test_land_prompts_and_denies_take_priority(self):
        """Landing asks and describes PR and CI effects; a check is silent; a raw push still wins."""
        out = self.decision("fx land 5")
        self.assertEqual(out["permissionDecision"], "ask")
        self.assertIn("No PR", out["permissionDecisionReason"])
        out = self.decision("fx land 5 --skip-ci")
        self.assertIn("CI will be skipped", out["permissionDecisionReason"])
        self.assertTrue(json.loads(self.note.read_text())["skip_ci"])
        self.assertEqual(self.decision("fx land 5 --check"), {})
        self.assertEqual(self.decision("fx land 5 && git push origin main")["permissionDecision"], "deny")
        self.assertFalse(self.note.exists())

    def test_single_use_note_and_session_cleanup(self):
        """A private note is written for a plain command and discarded on the next command of its session."""
        self.assertEqual(self.decision("python3 /path/scripts/fx land 5")["permissionDecision"], "ask")
        data = json.loads(self.note.read_text())
        self.assertEqual(data["head"], subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.fac,
                                                               text=True).strip())
        self.assertEqual((data["issue"], data["session"], data["skip_ci"]), (5, "abc", False))
        self.assertAlmostEqual(data["time"], time.time(), delta=5)
        self.assertEqual(self.note.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.note.parent.stat().st_mode & 0o777, 0o700)
        self.decision("pwd", session_id="other")
        self.assertTrue(self.note.exists())
        self.decision("pwd")
        self.assertFalse(self.note.exists())

    def test_subagent_command_keeps_session_land_note(self):
        """A payload carrying agent_id neither clears nor writes landing notes."""
        self.assertEqual(self.decision("fx land 5")["permissionDecision"], "ask")
        original = self.note.read_text()
        for agent_id in ("subagent", None):
            with self.subTest(agent_id=agent_id):
                self.assertEqual(self.decision("ls", agent_id=agent_id), {})
                self.assertTrue(self.note.exists())
                self.assertEqual(self.note.read_text(), original)
        out = self.decision("fx land 5", agent_id="subagent")
        self.assertEqual(out["permissionDecision"], "ask")
        self.assertEqual(self.note.read_text(), original)
        self.decision("pwd")
        self.assertFalse(self.note.exists())
        self.assertEqual(self.decision("fx land 5", agent_id="subagent")["permissionDecision"], "ask")
        self.assertFalse(self.note.exists())

    def test_land_combines_with_waiver_and_settings_prompts(self):
        """Combined land, waiver and gate-loosening commands ask once with every reason and no note."""
        out = self.decision("fx land 5; fx reply 7 T --ignore 'waived'")
        self.assertEqual(out["permissionDecision"], "ask")
        self.assertIn("No PR", out["permissionDecisionReason"])
        self.assertIn("ignored", out["permissionDecisionReason"])
        self.assertFalse(self.note.exists())
        out = self.decision("""fx land 5; fx settings set docs.paths '["**"]'""")
        self.assertEqual(out["permissionDecision"], "ask")
        self.assertIn("No PR", out["permissionDecisionReason"])
        self.assertIn("loosen", out["permissionDecisionReason"])
        self.assertFalse(self.note.exists())
        out = self.decision("fx land 5; fx reply 7 T --ignore 'waived'; fx settings set land.enabled true")
        self.assertEqual(out["permissionDecision"], "ask")
        for phrase in ("No PR", "ignored", "loosen"):
            self.assertIn(phrase, out["permissionDecisionReason"])
        self.assertFalse(self.note.exists())
        out = self.decision("fx land 5; fx reply 7 T --ignore 'waived'; git push origin main")
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertFalse(self.note.exists())

    def test_note_only_for_one_plain_landing(self):
        """Compound, redirected, substituted, variable and unknown-flag forms ask without a note."""
        for cmd in ("cd . && fx land 5", "fx land 5 && pwd", "fx land 5 > out", "fx land $N",
                    "fx land $(cat n)", "fx land 5 --odd", "fx land 5; fx land 6", '"$FX" land 5',
                    "\x60fx land 5\x60", "fx land 5 --no-behavior-change $(cat why)"):
            with self.subTest(cmd=cmd):
                out = self.decision(cmd)
                self.assertEqual(out["permissionDecision"], "ask")
                self.assertIn("alone", out["permissionDecisionReason"])
                self.assertFalse(self.note.exists())

    def test_nonplain_land_commands_answer_promptly_and_clear_the_old_note(self):
        """Redirection, a trailing comment and an oversized word all ask quickly and remove a prior note."""
        command = "python3 /path/to/local/plugins/cache/software-factory/scripts/fx land 5"
        long_word = "python3 /" + "x" * 5000 + "/scripts/fx land 5"
        for case, line in (("redirect", command + " 2>&1"), ("comment", command + " # ok"),
                           ("oversized word", long_word + " 2>&1")):
            with self.subTest(case=case):
                self.decision("fx land 5")
                self.assertTrue(self.note.exists())
                started = time.monotonic()
                out = self.decision(line, timeout=2)
                self.assertLess(time.monotonic() - started, 2)
                self.assertEqual(out["permissionDecision"], "ask")
                self.assertIn("alone", out["permissionDecisionReason"])
                self.assertFalse(self.note.exists())

    def test_session_notes_clear_before_command_parsing(self):
        """Even a malformed Bash payload that fails command parsing cannot leave the old note behind."""
        self.decision("fx land 5")
        data = {"cwd": str(self.fac), "session_id": "abc", "tool_input": {"command": [1]}}
        subprocess.run([sys.executable, str(HOOKS / "merge_guard.py")], text=True, capture_output=True,
                       env=dict(os.environ, XDG_CONFIG_HOME=str(self.xdg)), input=json.dumps(data), timeout=2)
        self.assertFalse(self.note.exists())

    def test_non_object_payloads_fail_closed(self):
        """A JSON value that cannot carry a hook payload fails with one plain error line."""
        for data in (None, [], [1], "command", 5, False):
            with self.subTest(data=data):
                p = self.run_payload(json.dumps(data), timeout=2)
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertEqual(p.stdout, "")
                self.assertEqual(len(p.stderr.splitlines()), 1, p.stderr)
                self.assertIn("object", p.stderr)

    def test_non_string_commands_clear_notes_and_fail_closed(self):
        """A present non-string command fails after invalidating the session's saved approval."""
        for cmd in (None, False, 0, [], [1], {"text": "pwd"}):
            with self.subTest(cmd=cmd):
                self.decision("fx land 5")
                self.assertTrue(self.note.exists())
                data = {"cwd": str(self.fac), "session_id": "abc", "tool_input": {"command": cmd}}
                p = self.run_payload(json.dumps(data), timeout=2)
                self.assertFalse(self.note.exists())
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertEqual(p.stdout, "")
                self.assertEqual(len(p.stderr.splitlines()), 1, p.stderr)
                self.assertIn("command", p.stderr)

    def test_missing_empty_and_non_json_commands_stay_silent(self):
        """Absent or empty commands and invalid JSON still produce no hook decision."""
        for payload in ("{}", '{"tool_input": {}}', '{"tool_input": {"command": ""}}', "not JSON", ""):
            with self.subTest(payload=payload):
                p = self.run_payload(payload, timeout=2)
                self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))

    def test_all_land_calls_must_check_to_stay_silent(self):
        """Only a command whose land calls are all previews avoids the prompt."""
        self.assertEqual(self.decision('fx land --check 5 && "$FX" land 6 --check'), {})
        for cmd in ('fx land 5 --check && "$FX" land 6', 'fx land 5 --no-behavior-change "--check"'):
            self.assertEqual(self.decision(cmd)["permissionDecision"], "ask")

    def test_only_owner_asked_modes_leave_a_note(self):
        """Only interactive ask modes with a session and no agent ID may leave a note."""
        for mode in ("default", "plan", "acceptEdits", "auto"):
            with self.subTest(mode=mode):
                self.assertEqual(self.decision("fx land 5", permission_mode=mode)["permissionDecision"], "ask")
                self.assertTrue(self.note.exists())
                self.note.unlink()
        for fields in ({"permission_mode": "dontAsk"}, {"permission_mode": "bypassPermissions"},
                       {"permission_mode": "unrecognized"}, {"omit": ("permission_mode",)},
                       {"session_id": ""}, {"omit": ("session_id",)}, {"agent_id": "subagent"}, {"agent_id": None}):
            with self.subTest(fields=fields):
                self.assertEqual(self.decision("fx land 5", **fields)["permissionDecision"], "ask")
                self.assertFalse(self.note.exists())

    def test_unwritable_note_still_asks(self):
        """The guard still asks when the approval directory cannot be created."""
        self.note.parent.parent.mkdir(parents=True)
        self.note.parent.write_text("not a directory")
        self.assertEqual(self.decision("fx land 5")["permissionDecision"], "ask")
        self.assertFalse(self.note.exists())

    def test_fx_variable_prompts(self):
        """Bare or double-quoted FX variables, with or without braces, preserve the owner prompts."""
        for fx in ("$FX", '${FX}', '"$FX"', '"${FX}"'):
            for args in ("land 5", "settings set land.enabled true", "reply 5 T --ignore 'waived'"):
                with self.subTest(fx=fx, args=args):
                    self.assertEqual(self.decision(f"{fx} {args}")["permissionDecision"], "ask")
                    self.assertFalse(self.note.exists())

    def test_m5_monitor_tool_denies_push_and_never_writes_land_note(self):
        """hooks.json matches Bash|Monitor; Monitor denies pushes and run-guard commands and never writes a land note."""
        hooks = json.loads((HOOKS / "hooks.json").read_text())
        entries = [e for e in hooks["hooks"]["PreToolUse"] if e.get("matcher") == "Bash|Monitor"]
        self.assertEqual(len(entries), 1, hooks)
        commands = [h["args"][0] for e in entries for h in e["hooks"]]
        self.assertTrue(any(c.endswith("merge_guard.py") for c in commands), commands)
        self.assertTrue(any(c.endswith("run_guard.py") for c in commands), commands)
        # Denied push through Monitor
        out = self.decision("git push origin main", tool_name="Monitor")
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertFalse(self.note.exists())
        # fx land through Monitor asks but NEVER writes a landing note
        out = self.decision("fx land 5", tool_name="Monitor")
        self.assertEqual(out["permissionDecision"], "ask")
        self.assertFalse(self.note.exists())
        # run_guard through Monitor reads tool_input.command the same way and denies
        payload = json.dumps(dict(cwd=str(self.fac), session_id="abc", permission_mode="default",
                                  tool_name="Monitor", tool_input={"command": "pkill -f relay.mjs"}))
        p = subprocess.run([sys.executable, str(HOOKS / "run_guard.py")], text=True, capture_output=True, input=payload)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")


if __name__ == "__main__":
    unittest.main()

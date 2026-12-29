#!/usr/bin/env python3
"""PreToolUse guard for the Software Factory (Bash tool).

- Blocks every merge path except `fx merge` (which runs the review gate first).
- Blocks every push that would land on the default branch (push_rule.py works out where a push goes).
- Blocks resolving, hiding or deleting review comments by hand (use `fx reply`).
- Turns any `fx reply ... --ignore` (owner waiver) into a permission prompt.

The whole command line is checked; mentioning fx elsewhere in it exempts nothing.

The blocks act only in repos that use the factory (factory_scope.py). Elsewhere a command passes, or asks
when it names a repo that can't be checked from here. The waiver prompt is the same everywhere.
"""
import functools
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from factory_scope import Git, scope  # noqa: E402 — not in a try: without it the hook must fail, and so block
from push_rule import GIT_TOTAL, look  # noqa: E402 — the same

try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(0)

cmd = (data.get("tool_input") or {}).get("command") or ""
flat = re.sub(r"\\\n", " ", cmd)  # join backslash-continued lines


def decide(decision, reason):
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": decision,
        "permissionDecisionReason": reason,
    }}))
    sys.exit(0)


@functools.lru_cache(maxsize=None)
def where():
    return scope(data, flat)


def block(reason):
    """Deny in a factory repo, ask when the target can't be checked, else let the next rule look."""
    if where() == "guarded":
        decide("deny", reason)
    if where() == "unknown":
        decide("ask", "Factory policy: this command acts on a repo the guard can't check from here. If that repo uses "
                      "the software factory, say no and merge with `fx merge <pr>`; otherwise approve.")


def default_branches(git):
    names = {"main", "master"}
    try:
        p = git(data.get("cwd") or ".", "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
        if p.returncode == 0 and "/" in p.stdout:
            names.add(p.stdout.strip().split("/", 1)[1])
    except Exception:
        pass
    return names


MERGE = [
    r"\bgh\s+pr\s+(?:(?:-R|--repo)[\s=]\S+\s+)?merge\b",          # gh pr merge, gh pr -R o/r merge
    r"pulls/\S+/merge\b",                                          # REST merge endpoint (any number/variable)
    r"mergePullRequest|enablePullRequestAutoMerge|mergeBranch",     # GraphQL merges / auto-merge
]
ONLY_FX_MERGE = ("Factory policy: merge only with `fx merge <pr>`, which first checks that every review thread "
                 "is resolved and checks pass.")
if any(re.search(p, flat, re.S) for p in MERGE):
    block(ONLY_FX_MERGE)

NO_PUSH = "Factory policy: no direct pushes to the default branch — "
reads = Git(GIT_TOTAL)
defaults = default_branches(reads)
branches = "|".join(re.escape(b) for b in sorted(defaults))
push = re.search(r"\bgit\s+push\b([^;&|\n]*)", flat)
if push and re.search(rf"(^|[\s:+])(refs/heads/)?({branches})(\s|$)", push.group(1)):
    block(NO_PUSH + "open a PR with `fx pr`.")

found = look(cmd, data.get("cwd"), reads, defaults - {"main", "master"})
if found == "api":
    block(ONLY_FX_MERGE)
elif found == "named":
    block(NO_PUSH + "open a PR with `fx pr`.")
elif found and where() == "guarded":  # a push that names no branch is never questioned elsewhere
    decide("deny", NO_PUSH + "this push could land on it. Open a PR with `fx pr`, or name your feature branch: "
                             "`git push -u origin <branch>`." if found == "here" else
           "Factory policy: the guard can't tell which branch this push would send. Name it: "
           "`git push -u origin <branch>`.")

if re.search(r"resolveReviewThread|minimizeComment|deletePullRequestReview", flat) or \
        (re.search(r"pulls/comments/\S+", flat) and re.search(r"(-X|--method)\s*DELETE", flat)):
    block("Factory policy: review threads are resolved only with `fx reply <pr> <thread> --fixed <sha>` "
          "(or `--ignore` with the owner's approval); comments are never deleted.")

if re.search(r"\bfx\b.*\breply\b.*\s--ig", flat, re.S):
    decide("ask", "Waiving a review comment needs the owner's confirmation. Approve only if you agree this "
                  "finding should be ignored.")

sys.exit(0)

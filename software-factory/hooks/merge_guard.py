#!/usr/bin/env python3
"""PreToolUse guard for the Software Factory (Bash tool).

- Blocks every merge path except `fx merge` (which runs the review gate first).
- Blocks every push that would land on the default branch (push_rule.py works out where a push goes).
- Blocks resolving, hiding or deleting review comments by hand (use `fx reply`).
- Turns any `fx reply ... --ignore` (owner waiver) into a permission prompt.
- Turns `fx settings set` into a permission prompt, unless it can read a key that can't loosen the gate.
- Asks the owner before `fx land` writes to the default branch.

The whole command line is checked; mentioning fx elsewhere in it exempts nothing.

The blocks act only in repos that use the factory (factory_scope.py). Elsewhere a command passes, or asks
when it names a repo that can't be checked from here. The prompts are the same everywhere.
"""
import functools
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from factory_scope import Git, ScopeError, scope  # noqa: E402 — not in a try: without it the hook must fail, and so block
from push_rule import GIT_TOTAL, Unreadable, look, parts, read  # noqa: E402 — the same

try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(0)

if not isinstance(data, dict):
    print("merge_guard: expected a JSON object payload", file=sys.stderr)
    sys.exit(1)


def land_note_dir():
    base = os.environ.get("XDG_CONFIG_HOME", "")
    if not os.path.isabs(base):
        base = os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "software-factory", "land")


def clear_land_notes():
    """A command after a declined prompt invalidates the unused notes of its session."""
    if "agent_id" in data:
        return
    session = data.get("session_id")
    if not isinstance(session, str) or not session.strip():
        return
    try:
        directory = land_note_dir()
        mode = os.lstat(directory).st_mode
        if not stat.S_ISDIR(mode) or stat.S_IMODE(mode) != 0o700:
            return
        with os.scandir(directory) as files:
            for entry in files:
                if not re.fullmatch(r"[0-9a-f]{16}-[0-9]+\.json", entry.name) or not entry.is_file(follow_symlinks=False):
                    continue
                try:
                    with open(entry.path, encoding="utf-8") as f:
                        note = json.load(f)
                    if isinstance(note, dict) and note.get("session") == session:
                        os.unlink(entry.path)
                except (OSError, ValueError, RecursionError):
                    pass
    except OSError:
        pass  # the permission decision must still reach the owner


clear_land_notes()
tool_input = data.get("tool_input")
if tool_input is None:
    sys.exit(0)
if not isinstance(tool_input, dict):
    print("merge_guard: expected tool_input to be an object", file=sys.stderr)
    sys.exit(1)
if "command" not in tool_input:
    sys.exit(0)
cmd = tool_input["command"]
if not isinstance(cmd, str):
    print("merge_guard: expected tool_input.command to be a string", file=sys.stderr)
    sys.exit(1)
if not cmd:
    sys.exit(0)
flat = re.sub(r"\\\n", " ", cmd)  # join backslash-continued lines


def write_land_note(issue, skip_ci):
    session = data.get("session_id")
    if (data.get("tool_name") != "Bash"
            or data.get("permission_mode") not in ("default", "plan", "acceptEdits", "auto")
            or "agent_id" in data or not isinstance(session, str) or not session.strip()):
        return
    tmp = None
    try:
        git = Git(GIT_TOTAL)
        cwd = data.get("cwd") or "."
        common = git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
        head = git(cwd, "rev-parse", "--verify", "HEAD")
        if common.returncode or head.returncode:
            return
        repo_hash = hashlib.sha256(os.fsencode(common.stdout.strip())).hexdigest()[:16]
        directory = land_note_dir()
        os.makedirs(directory, mode=0o700, exist_ok=True)
        mode = os.lstat(directory).st_mode
        if not stat.S_ISDIR(mode) or stat.S_IMODE(mode) != 0o700:
            return
        path = os.path.join(directory, f"{repo_hash}-{issue}.json")
        fd, tmp = tempfile.mkstemp(dir=directory)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(f.fileno(), 0o600)
            json.dump(dict(issue=issue, head=head.stdout.strip(), skip_ci=skip_ci, session=session, time=time.time()), f)
        os.replace(tmp, path)
        tmp = None
    except (OSError, ScopeError, ValueError):
        pass
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def decide(decision, reason, land_note=None):
    if land_note:
        write_land_note(*land_note)
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": decision,
        "permissionDecisionReason": reason,
    }}))
    sys.exit(0)


@functools.lru_cache(maxsize=None)
def where():
    return scope(data, flat)


asks = []


def block(reason):
    """Deny in a factory repo, ask when the target can't be checked, else let the next rule look."""
    if where() == "guarded":
        decide("deny", reason)
    if where() == "unknown":
        msg = ("Factory policy: this command acts on a repo the guard can't check from here. If that repo uses "
               "the software factory, say no and merge with `fx merge <pr>`; otherwise approve.")
        if msg not in asks:
            asks.append(msg)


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

FX_WORD = r"(?:\bfx\b|\$\{FX\}|\$FX\b)"

# the only settings that can't loosen the gate, written out literally (quoted as a whole is fine)
HARMLESS = r"(?:ci\.draft_until_qa_pass|delivery\.mode|github\.user)"
AFTER_SET = re.compile(r"""["']?\s+(?:--global\s+)*(["']?)""" + HARMLESS + r"""\1(?=\s|$|[)<>])""")
SET_VERB = re.compile(r"(?<![\w-])set(?![\w-])")


def loosening_settings():
    """True when some `fx settings set` here doesn't name a harmless key: what the guard can't read, asks."""
    fx = re.search(FX_WORD, flat)
    ends = r"[;\n]|(?<!>)\|(?!&)|(?<![<>])&(?!>)"  # the & or | of a redirect (&> >| 2>&1 <&) ends nothing
    for command in re.split(ends, flat[fx.end():]) if fx else ():
        for args in re.split(r"\bsettings(?![\w.-])", command)[1:]:
            verb = SET_VERB.search(args)
            if verb:
                if not (re.fullmatch(r"""(?:["'\s]|--global)*""", args[:verb.start()])
                        and AFTER_SET.match(args, verb.end())):
                    return True
            elif SET_VERB.search(re.sub(r"""["'\\]""", "", args)):
                return True
    return False


PLAIN_WORD = r"""(?:[A-Za-z0-9_./=:+-]|"[^"$`\\\r\n]*"|'[^'$`\\\r\n]*')+"""
PLAIN_COMMAND = re.compile(PLAIN_WORD + r"(?:[ \t]+" + PLAIN_WORD + r")*")


def land_args(words):
    """Arguments after a literal fx path or the FX variable, including calls inside shell constructs."""
    for i, (word, verb) in enumerate(zip(words, words[1:])):
        fx_var = word in ("$FX", "${FX}", '"$FX"', '"${FX}"')
        if (parts(word)[0].rsplit("/", 1)[-1] == "fx" or fx_var) and parts(verb)[0] == "land":
            yield i, words[i + 2:]


def land_options(words):
    """Parse the known flags and single issue number without letting a reason stand in for a flag."""
    flags, argv = set(), iter(parts(w) for w in words)
    issue, known = None, True
    for arg, literal in argv:
        if not literal or arg == "--":
            known = False
        elif arg in ("--check", "--skip-ci") and arg not in flags:
            flags.add(arg)
        elif arg == "--no-behavior-change":
            value, exact = next(argv, ("", False))
            known = known and exact and bool(value.strip()) and not value.startswith("--")
        elif arg.startswith("--no-behavior-change="):
            known = known and bool(arg.split("=", 1)[1].strip())
        elif issue is None and re.fullmatch(r"[1-9][0-9]{0,15}", arg):
            issue = int(arg)
        else:
            known = False
    return issue, flags, known and issue is not None


def land_prompt():
    if not re.search(FX_WORD, flat):
        return None, None
    try:
        events = read(cmd)
    except Unreadable:
        if re.search(FX_WORD + r"""["']?\s+land\b""", flat):
            return "Landing needs the owner's confirmation. Run the command alone. No PR will be opened.", None
        return None, None
    calls = [(words, index, args) for event, words in events if event == "cmd" for index, args in land_args(words)]
    land_asks = []
    for words, index, args in calls:
        issue, flags, known = land_options(args)
        if "--check" not in flags or not known:
            land_asks.append((words, index, issue, "--skip-ci" in flags, known))
    if not land_asks:
        return None, None
    words, index, issue, skip_ci, known = land_asks[0]
    interpreter = index == 1 and re.fullmatch(r"python3(?:\.[0-9]+)?", parts(words[0])[0].rsplit("/", 1)[-1])
    plain = (len(calls) == 1 and len(events) == 1 and issue and known and (index == 0 or interpreter)
             and PLAIN_COMMAND.fullmatch(cmd.strip()))
    target = f" #{issue}" if issue else ""
    ci = " CI will be skipped." if any(call[3] for call in land_asks) else ""
    alone = "" if plain else " Run the command alone with a literal fx path and issue number."
    reason = f"Land issue{target} directly on the default branch? No PR will be opened.{ci}{alone}"
    return reason, ((issue, skip_ci) if plain and data.get("tool_name") == "Bash" else None)


land_reason, note = land_prompt()
if land_reason:
    asks.append(land_reason)
if re.search(FX_WORD + r".*\breply\b.*\s--ig", flat, re.S):
    asks.append("Waiving a review comment needs the owner's confirmation. Approve only if you agree this "
                "finding should be ignored.")
if loosening_settings():
    asks.append("This setting can loosen the gate (what needs no review or QA). Approve only if you want this "
                "change.")
if asks:
    decide("ask", " ".join(asks), land_note=note if len(asks) == 1 else None)
sys.exit(0)

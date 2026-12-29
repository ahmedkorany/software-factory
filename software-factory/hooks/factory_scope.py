"""Does a Bash command touch a repo that uses the software factory? Shared by both PreToolUse guards.

`scope(data, command)` answers:
- "guarded": the current folder, the folder the session was opened in, or a folder the command names
  belongs to a factory repo — or the check failed, which must never switch a guard off;
- "unknown": none does, but the command names a target that can't be checked here (another GitHub repo,
  a shell variable, a GraphQL write by ID, a folder that does not exist yet);
- "outside": none does, and every target was checked.

A factory repo has one of fx's own files in `.factory/`. The bare folder is not enough: Factory's Droid
CLI keeps its settings there too, and its old model list is a `config.json`. Local `git` reads only, no network.
"""
import bisect
import json
import os
import re
import subprocess
import time
from pathlib import Path

MARKERS = ("config.json", "routing.json", "risk.json", "qa-map.json", "cost.json", "fleet.json", "runs")
GIT_TIMEOUT = 2   # seconds per git call
TOTAL_TIMEOUT = 6  # seconds for one scope() call; the hook itself is stopped at 10
MAX_MISSING = 50  # missing folders in one command; more is not worth the time
MAX_PATH = 4096  # characters; the system refuses longer paths

QUOTED = r"\"(?:\\.|[^\"\\])*\"|'[^']*'"
BARE = r"(?:\\.|[^\s;&|()\"'<>\\])"
# Parts written together are one word: "/x/My App"/"Sub X". A quote with nothing after it is left out: it may close
# an outer `sh -c "…"` (see Targets.word).
WORD = rf"(?:{QUOTED}|{BARE})(?:{BARE}|(?=[\"'][^\s;&|)\"'])(?:{QUOTED}))*"

REDIR = rf"(?:\d*|&)[<>]+&?[ \t]*{WORD}"

# `cd` where a command starts: after a boundary, a shell keyword or prefix, or the opening quote of `sh -c`/`eval`.
CD = re.compile(rf"(?:^|[\n;&|(){{`]|\s-\w*c\s+[\"']|\beval\s+[\"']?|"
                rf"\b(?:if|elif|while|until|then|do|else|command|builtin|time)\s|!\s|(?<!\S)\w+=\S*\s)"
                rf"[ \t]*(?:{REDIR}[ \t]+)*\\?(cd|chdir|pushd)\b(?![\w./=-])"
                rf"((?:[ \t]+(?:(?:--|-[LPe@]+)(?=\s)|{REDIR}))*)(?:[ \t]+({WORD}))?")
PHYSICAL = re.compile(r"\bset\s+-(?:\w*P|o\s+physical\b)")  # `cd` follows links from here on
RUN_IN = re.compile(rf"\b(?:env(?:\s+(?:-(?!C|-chdir)\S+|\w+=\S*))*\s+(?:-C\s*|--chdir[=\s]\s*)|"
                    rf"sudo(?:\s+-(?!D|-chdir)\S+)*\s+(?:-D\s*|--chdir[=\s]\s*)|\s--cd[=\s]\s*)({WORD})")  # --cd: relay.mjs
GIT = re.compile(r"\bgit(?=\s)")
GIT_OPT = re.compile(rf"\s+(?:(-C|-c|--git-dir|--work-tree|--namespace)(?:\s+|=)({WORD})|--?[\w-]+(?:=(?:{WORD}))?)")
GIT_ENV = re.compile(rf"\b(?:GIT_DIR|GIT_WORK_TREE)=({WORD})")
PUSH = re.compile(rf"\s+push\b((?:\s+(?:-o\s+\S+|-\S+))*)(?:\s+({WORD}))?")
FACTORY_PATH = re.compile(r"(?<![^\s\"'=:()<>;&|])((?:[^\s\"'=:()<>;&|]*/)?)\.factory/")

# One simple command: up to a separator that is not inside quotes.
SIMPLE = re.compile(rf"(?:{QUOTED}|\\.|[^;&|\n\\\"']|[\\\"'])+", re.S)
GH = re.compile(r"\bgh\b")
REPO_FLAG = re.compile(rf"\s(?:-[a-zA-Z]*R[\s=]*|--repo[\s=]+)({WORD})")
PR_LINK = re.compile(r"github\.com/([\w.$-]+/[\w.$-]+)/pull/")
MERGE = re.compile(r"\smerge\b")
SHELL_VALUE = re.compile(r"\s[\"']?[$`]")
REPO_ENV = re.compile(rf"\bGH_REPO=({WORD})")
TOKEN = re.compile(r"[^\s\"'=]+")
MERGES = re.compile(r"(?<=/)merges/?(?:\?.*)?$")
SENDS = re.compile(r"\b(?:gh|curl|wget)\b|https?:|graphql", re.I)  # else a name like mergeBranch is only text
BY_ID = re.compile(r"mergePullRequest|enablePullRequestAutoMerge|mergeBranch|"
                   r"resolveReviewThread|minimizeComment|deletePullRequestReview")


class ScopeError(Exception):
    """The check could not be done."""


class Git:
    """Local git reads under one deadline."""

    def __init__(self, total=TOTAL_TIMEOUT):
        self.end = time.monotonic() + total
        self.env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE")}
        self.env["LC_ALL"] = "C"

    def __call__(self, folder, *args):
        left = min(GIT_TIMEOUT, self.end - time.monotonic())
        if left <= 0:
            raise ScopeError("out of time")
        try:
            return subprocess.run(["git", "-C", folder, *args], capture_output=True, text=True,
                                  timeout=left, env=self.env)
        except (OSError, ValueError, subprocess.TimeoutExpired) as e:
            raise ScopeError(str(e))


def is_marked(names, read_config):
    """Do these `.factory/` file names mark a factory repo? Droid's old model list alone does not."""
    found = [n for n in names if n in MARKERS]
    if found == ["config.json"]:
        try:
            return set(json.loads(read_config())) != {"custom_models"}
        except (OSError, ValueError, TypeError):
            return True
    return bool(found)


def has_marker(folder):
    folder = Path(folder, ".factory")
    return is_marked([m for m in MARKERS if (folder / m).exists()],
                     lambda: (folder / "config.json").read_text(encoding="utf-8"))


def is_factory_repo(path, git=None):
    """True when `path` is inside a factory repo. ScopeError when that can't be told."""
    git = git or Git()
    if not os.path.isdir(path):
        raise ScopeError(f"no such folder: {path}")
    p = git(path, "rev-parse", "--show-toplevel")
    if p.returncode == 0:
        path = p.stdout.rstrip("\n")
        if not (os.path.isabs(path) and os.path.isdir(path)):
            raise ScopeError(f"unexpected answer from git: {path}")
    elif "not a git repository" in p.stderr:
        return has_marker(path)
    elif "work tree" not in p.stderr:  # a git dir or a bare repo has no work tree; anything else is a failure
        raise ScopeError(p.stderr.strip())
    p = git(path, "rev-parse", "--git-common-dir")
    common = os.path.normpath(os.path.join(path, p.stdout.rstrip("\n")))
    if p.returncode != 0 or not os.path.isdir(common):
        raise ScopeError(f"unexpected answer from git: {p.stderr.strip() or common}")
    if has_marker(path) or (os.path.basename(common) == ".git" and has_marker(os.path.dirname(common))):
        return True
    for ref in ("origin/HEAD", "origin/main", "origin/master"):
        ref = "refs/remotes/" + ref
        p = git(path, "rev-parse", "--verify", "--quiet", ref)
        if p.returncode == 1:  # no such ref
            continue
        if p.returncode == 0:
            p = git(path, "ls-tree", "--name-only", "--full-tree", ref, ".factory/")
        if p.returncode != 0:
            raise ScopeError(p.stderr.strip())
        return is_marked([os.path.basename(line) for line in p.stdout.splitlines()],
                         lambda: git(path, "show", f"{ref}:.factory/config.json").stdout)
    return False


def plain(word):
    """The text of a shell word, or None when only the shell knows it."""
    text = re.sub(r"\"((?:\\.|[^\"\\])*)\"|'([^']*)'|\\(.)", lambda m: next(g for g in m.groups() if g is not None),
                  word)
    text = re.sub(r"\$(?:HOME\b|\{HOME\})", lambda m: os.path.expanduser("~"), text)
    if text.startswith("~"):
        text = os.path.expanduser(text)
    return None if text == "-" or re.search(r"[$`*?]|^~", text) else text


def resolve(base, path, physical):
    """The folder `path` names, seen from `base`. After a link, `..` is the real parent when `physical` (git, `cd -P`),
    else the written one (a plain `cd`)."""
    full = os.path.join(base, path)
    return os.path.realpath(full) if physical and len(full) <= MAX_PATH else os.path.normpath(full)


class Targets:
    """What a command names: folders, pushes, and whether anything can't be checked."""

    def __init__(self, cwd, command):
        self.cwd, self.command, self.folders, self.unknown = cwd, command, {cwd: None}, False
        self.pushes = {}  # (folder, flags, remote) as keys, in order
        self.missing = 0

    def word(self, m, group):
        """The matched word; ScopeError when a quote that follows it opens another part of it."""
        text, end = m.group(group), m.end(group)
        quote = self.command[end:end + 1]
        if quote and quote in "\"'" and self.command.count(quote, 0, m.start(group)) % 2 == 0:
            raise ScopeError(f"can't read the path at {text}")
        return text

    def add(self, base, word, physical=True):
        """Record the folder `word` names, seen from `base` and from cwd; returns it as the next base."""
        path = plain(word)
        if path is None:
            self.unknown = True
            return base
        found, missing = [], []
        # The written path stays in the list too: it was always checked, and checking more is never less safe.
        for start, real in ((base, physical), (self.cwd, physical), (base, False), (self.cwd, False)):
            parts = resolve(start, path, real).split(os.sep)
            if ".git" in parts:  # a git dir stands for its checkout
                parts = parts[:parts.index(".git")]
            folder = os.sep.join(parts) or os.sep
            (found if folder in self.folders or os.path.isdir(folder) else missing).append(folder)
        self.folders.update(dict.fromkeys(found))
        if found:
            return found[0]
        self.missing += 1
        if self.missing > MAX_MISSING:
            raise ScopeError("too many missing folders")
        self.unknown = True  # the command may create it; the folder it would be in is still checked
        for folder in missing:
            while not os.path.isdir(folder):
                folder = os.path.dirname(folder)
            self.folders[folder] = None
        return missing[0]


def read_targets(cwd, command):
    t = Targets(cwd, command)
    t.unknown = " -execdir " in command
    linked = PHYSICAL.search(command)
    starts, current = [0], [cwd]  # current[i] is the folder from position starts[i] on
    for m in CD.finditer(command):
        word = t.word(m, 3) if m.group(3) else "-" if m.group(1) == "pushd" else "~"
        flags = re.sub(r"[<>].*", "", m.group(2))
        current.append(t.add(current[-1], word, "P" in flags or bool(linked and linked.start() < m.start())))
        starts.append(m.end())

    def base(pos):
        return current[bisect.bisect_right(starts, pos) - 1]

    for m in GIT.finditer(command):
        here, pos = base(m.start()), m.end()
        while True:
            opt = GIT_OPT.match(command, pos)
            if not opt:
                break
            pos = opt.end()
            if opt.group(1) in ("-C", "--git-dir", "--work-tree"):
                moved = t.add(here, t.word(opt, 2))
                here = here if opt.group(1) == "--work-tree" else moved
        push = PUSH.match(command, pos)
        if push:
            t.pushes[(here, push.group(1), push.group(2))] = None
    for rx in (GIT_ENV, RUN_IN):
        for m in rx.finditer(command):
            t.add(base(m.start()), t.word(m, 1))
    for m in FACTORY_PATH.finditer(command):
        missing = t.missing
        t.add(base(m.start()), m.group(1) or ".")
        if t.missing > missing:  # a space or quote may have cut the path short
            raise ScopeError(f"can't find {m.group(0)}")
    return t


def slug(text):
    """owner/repo in lower case from a slug, host/owner/repo or remote URL; None when it isn't one."""
    m = re.fullmatch(r"(?:(?:\w+://)?(?:[^@/\s]+@)?(?:www\.)?github\.com[/:])?([\w.-]+/[\w.-]+?)(?:\.git)?/?", text or "")
    return m.group(1).lower() if m else None


def remote(git, folder, name):
    """owner/repo of a remote (its URL when it is not on GitHub), or None when there is no such remote."""
    p = git(folder, "remote", "get-url", name)
    url = p.stdout.strip() if p.returncode == 0 else None
    return slug(url) or url


def names_other_repo(git, t):
    """True when the command names a GitHub repo that is not the current folder's own origin."""
    for folder, flags, name in t.pushes:
        if "--repo" in flags:
            return True
        name = plain(name or "origin")
        if name is None or re.search(r"[/:]", name):
            return True
        if name != "origin":
            other = remote(git, folder, name)
            if other is None or other != remote(git, folder, "origin"):
                return True
    named = [plain(m.group(1)) for m in REPO_ENV.finditer(t.command)]
    for simple in SIMPLE.findall(t.command):
        gh = GH.search(simple)
        if gh:
            rest = simple[gh.end():]
            merge = MERGE.search(rest)
            if merge and SHELL_VALUE.search(rest, merge.end()):
                return True
            named += [plain(m.group(1)) for rx in (REPO_FLAG, PR_LINK) for m in rx.finditer(rest)]
    if SENDS.search(t.command):
        if BY_ID.search(t.command):
            return True
        for token in TOKEN.findall(t.command):
            path, pulls, _ = token.partition("pulls/")
            if not pulls and "repos/" in token and MERGES.search(token):  # the REST merges endpoint
                path, pulls = MERGES.sub("", token), True
            if pulls:
                repo = re.search(r"(?:^|/)repos/([^/]+/[^/]+)/$", path)
                if not repo:
                    return True
                if repo.group(1) not in ("{owner}/{repo}", ":owner/:repo"):
                    named.append(plain(repo.group(1)))
    if not named:
        return False
    own = slug(remote(git, t.cwd, "origin"))
    return own is None or any(slug(n) != own for n in named)


def scope(data, command):
    """"guarded", "unknown" or "outside" for a hook input and its command (continuation lines joined)."""
    try:
        cwd = data["cwd"]
        git, t = Git(), read_targets(cwd, command)
        folders = [*t.folders, *filter(None, [os.environ.get("CLAUDE_PROJECT_DIR")])]
        if any(is_factory_repo(f, git) for f in dict.fromkeys(os.path.realpath(f) for f in folders)):
            return "guarded"
        return "unknown" if t.unknown or names_other_repo(git, t) else "outside"
    except Exception:  # whatever went wrong, the guard stays on
        return "guarded"

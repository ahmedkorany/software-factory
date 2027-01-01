"""Would a Bash command push to the default branch? Used by the merge guard.

`look(command, cwd)` reads the command into the simple commands it runs, walks them in order while following
`cd` and branch switches, and returns the most serious thing it finds:
- "api":    a call to the REST merges endpoint;
- "named":  a push that names the default branch, or every branch (`--all`, `--mirror`, `:`);
- "here":   a push of the current branch, which is (or is sent to) the default branch;
- "unsure": a push of the current branch when that branch can't be worked out;
- None:     nothing of the kind.

Text is not a command: commit messages, PR bodies, comments and heredoc text are skipped, but the script in
`sh -c "…"`, `eval` or `bash <<EOF` is read. Local `git` reads only, no network.
"""
import os
import re

from factory_scope import Git, ScopeError, resolve

GIT_TOTAL = 2.5  # seconds for all git reads of one look(); factory_scope needs 6 of the hook's 10
MAX_DEPTH = 40   # commands inside commands
MAX_STEPS = 150000  # commands followed in one look(), loops and function calls included

SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish", "su"}
KEYWORDS = {"if", "then", "elif", "else", "while", "until", "do", "{", "!", "time", "command", "builtin", "exec", "nohup"}
TALK = {"echo", "printf", "man", "which", "type", "grep", "rg", "alias"}  # their words are not commands
LEAVE = {"exit", "return", "break", "continue"}
# Commands taken to work, so that what follows `&&` runs. Any other one may fail.
WORKS = {"echo", "printf", "cd", "pushd", "popd", "mkdir", "export", "set", "true", ":", "cp", "mv", "rm", "touch", "sleep"}
WORKS_GIT = re.compile(r"git (?:-C \S+ |-c \S+ )*(?:add|am|branch|checkout|cherry-pick|clone|commit|fetch|init|log|merge|mv|pull|"
                       r"push|rebase|remote|reset|restore|revert|rm|stash|status|submodule|switch|tag|worktree)\b")
WEB = {"curl", "wget", "http", "https", "xh"}
SERIOUS = ("api", "named", "here", "unsure")

RUN = re.compile(r"[^\s;&|()<>\"'`$\\]+")
RUN_QUOTED = re.compile(r"[^\"\\$`]+")
RUN_BRACES = re.compile(r"[^}\"'\\$`]+")
BLANK = re.compile(r"[^\S\n]+")
ANSI = re.compile(r"\$'(?:\\.|[^'\\])*'", re.S)
BACKTICKS = re.compile(r"`((?:\\.|[^`\\])*)`", re.S)
ARITHMETIC = re.compile(r"\$?\(\((?:[^()\n]|\([^()\n]*\))*\)\)")
OPERATOR = re.compile(r"&&|\|\||\|&|;;&|;;|;&|[;|&]")
REDIRECT = re.compile(r"&?[<>]+[&|]?")

SIMPLE = re.compile(r"[\w./:@%+=,-]+")
PART = re.compile(r"\"((?:\\.|[^\"\\])*)\"|(?<!\$)'([^']*)'|\$'((?:\\.|[^'\\])*)'|\\(.)|((?:[^\"'\\$]|\$(?!'))+)", re.S)
HOME = re.compile(r"\$(?:HOME\b|\{HOME\})")
ASSIGN = re.compile(r"\w+\+?=")
CAT = re.compile(r"\s*\$\(\s*cat\s*<<-?\s*([\"'\\]?)(\w+)[\"']?[ \t]*\n(.*)\n\s*\2\s*\)\s*", re.S)  # $(cat <<'EOF' … EOF)
# Ways to write the current branch's name.
CURRENT = re.compile(r"(?:\$\(|`)\s*git\s+(?:-C\s+\S+\s+)?(?:branch\s+--show-current|rev-parse\s+(?:--\S+\s+)+(?:HEAD|@)|"
                     r"symbolic-ref\s+(?:-\S+\s+)*HEAD)\s*(?:2>\s*[^\s)`]+\s*)?(?:\)|`)")
# Ways to write the current folder, or (group 1) the top of the checkout; group 2: a path inside it.
HERE = re.compile(r"(?:\$PWD|\$\{PWD\}|\$\(\s*pwd\s*\)|`pwd`|"
                  r"(\$\(\s*git\s+rev-parse\s+--show-toplevel\s*(?:2>\s*[^\s)]+\s*)?\)))(/[^$`*?]*)?")
MERGES = re.compile(r"(?:--url=)?(?:(?:https?://[^/\s]+|\$\w+|\$\{[^}]*\})(?:/api/v3)?)?/?(?:repos|repositories)/.+/merges/?(?:\?.*)?", re.S)
MERGES_CALL = re.compile(r"\b(?:curl|wget|https?|xh|gh\s+api)\s[^\n;|&]*?\b(?:repos|repositories)/[^\s;|&]+/merges(?![\w.-])")
SETTING = re.compile(r"(?:push|remote|branch)\.", re.I)


class Unreadable(Exception):
    """The command is nested too deeply to read."""


def parts(raw):
    """(text of a shell word, whether that is all of it): `$x` and `$(…)` are known only to the shell."""
    if SIMPLE.fullmatch(raw):
        return raw, True
    out, known = [], True
    for m in PART.finditer(raw):
        double, single, ansi, escaped, bare = m.groups()
        if ansi is not None:
            out.append(re.sub(r"\\(.)", lambda c: {"n": "\n", "t": "\t"}.get(c.group(1), c.group(1)), ansi, flags=re.S))
        elif double is not None or bare is not None:
            text = HOME.sub(lambda _: os.path.expanduser("~"), double if bare is None else bare)
            if re.search(r"[$`]", re.sub(r"\\.", "", text, flags=re.S)):
                known = False
            out.append(re.sub(r"\\([$`\"\\])", r"\1", text.replace("\\\n", "")) if bare is None else text)
        else:
            out.append(single if single is not None else escaped if escaped != "\n" else "")
    text = "".join(out)
    return (os.path.expanduser(text) if raw.startswith("~") else text), known


def value(raw):
    """The text of a shell word, or None when only the shell knows it."""
    text, known = parts(raw)
    return text if known else None


def base(text):
    return (text or "").rsplit("/", 1)[-1]


def first(words):
    """Index of the word that names the command, after keywords, `VAR=x` and the like."""
    for i, w in enumerate(words):
        if w not in KEYWORDS and not ASSIGN.match(w):
            return i
    return len(words)


def scripts(words, here):
    """Shell code a command is given as text."""
    found = _scripts(words, here)
    return [m.group(3) if m else text for text in found for m in [CAT.fullmatch(text)]]


def _scripts(words, here):
    at = first(words)
    if words[at:at + 1] == ["eval"]:
        return [" ".join(parts(w)[0] for w in words[at + 1:])]
    if words[at:at + 1] == ["trap"]:
        return [parts(w)[0] for w in words[at + 1:at + 2]]
    if words[at:at + 1] == ["watch"]:
        return [parts(w)[0] for w in words[at + 1:] if w[0] in "\"'"]
    if words[at:at + 1] == ["git"]:
        for i, w in enumerate(words[at + 1:], at + 1):
            if w == "rebase":
                return [parts(words[j + 1] if t in ("-x", "--exec") else t.split("=", 1)[1])[0]
                        for j, t in enumerate(words) if t in ("-x", "--exec") and j + 1 < len(words) or t.startswith("--exec=")]
            if w == "submodule" and "foreach" in words[i:]:
                rest = [t for t in words[words.index("foreach", i) + 1:] if t != "--recursive"]
                return ["cd $submodule; " + " ".join(parts(t)[0] for t in rest)]
    for i, w in enumerate(words):
        if base(value(w)) in SHELLS:
            found, j = [parts(h)[0] for h in here], i + 1
            while j < len(words):
                option = parts(words[j])[0]
                if re.fullmatch(r"-\w*c\w*|--command", option):
                    return found + [parts(s)[0] for s in words[j + 1:j + 2]]
                if re.fullmatch(r"[-+]\w*[oO]", option):
                    j += 1
                elif option[:1] not in ("-", "+"):
                    if base(value(w)) != "su":  # `su user -c …`
                        break
                j += 1
            return found
    return []


class Full(list):
    """Events that also have ("text", …): heredocs and here-strings that no shell here reads."""


class Reader:
    """Reads shell text into events: ("cmd", words), ("op", what follows it: `&&`, `||`, `|`, `;` or `;;`), and
    ("enter"/"leave", None) around a subshell."""

    def __init__(self, text, events, depth=0):
        self.text, self.events, self.depth = text, events, depth
        self.pos, self.open, self.lines = 0, None, None

    def read(self):
        while self.pos < len(self.text):
            self.script(False)
        return self

    def nested(self, text=None, aside=None):
        """A subshell: the text given, or from here to its `)`. `aside`: it runs later, not here (`trap`)."""
        if self.depth >= MAX_DEPTH:
            raise Unreadable
        self.events.append(("enter", aside))
        if text is None:
            self.depth += 1
            self.script(True)
            self.depth -= 1
        else:
            Reader(text, self.events, self.depth + 1).read()
        self.events.append(("leave", aside))

    def script(self, bracket):
        """Commands up to the end of the text, or to the closing `)` when `bracket`."""
        t = self.text
        words, here, docs = [], [], []
        piped = []  # heredocs of the current `a | b | c`: a shell anywhere in it may be the one that reads them
        cases, word_end, group = 0, -1, False  # group: a `(…)` or `{…}` that just ended runs a shell

        opened, seen, last = [], len(self.events), -1  # the open `{`s; events checked for a shell, and the last with one

        def is_shell(start):
            nonlocal seen, last
            for at in range(seen, len(self.events)):
                kind, ws = self.events[at]
                if kind == "cmd" and any(base(value(w)) in SHELLS for w in ws):
                    last = at
            seen = len(self.events)
            return last >= start

        def end():
            nonlocal words, here, cases, group
            if words:
                if words[0] == "}":
                    group = bool(opened) and is_shell(opened.pop())
                if piped and (group or any(base(value(w)) in SHELLS for w in words)):
                    for doc in piped:
                        doc[2] = True
                name = words[min(first(words), len(words) - 1)]
                cases += (name == "case") - (name == "esac" and cases > 0)
                if isinstance(self.events, Full):
                    self.events += [("text", parts(h)[0]) for h in here]
                for s in scripts(words, here):
                    if name == "eval":
                        if self.depth >= MAX_DEPTH:
                            raise Unreadable
                        Reader(s, self.events, self.depth + 1).read()
                    else:
                        self.nested(s, "later" if name == "trap" else None)
                if words[0] == "{":
                    opened.append(len(self.events))
                self.events.append(("cmd", words))
            words, here = [], []

        while self.pos < len(t):
            c = t[self.pos]
            if c == "\n":
                end()
                self.pos += 1
                self.events.append(("op", ";"))
                for doc in docs:
                    self.heredoc(*doc)
                docs, piped, group = [], [], False
            elif t.startswith("\\\n", self.pos):
                self.pos += 2
            elif c.isspace():
                m = BLANK.match(t, self.pos)
                self.pos = m.end() if m else self.pos + 1
            elif c == "#":
                self.pos = t.find("\n", self.pos) % (len(t) + 1)  # -1, no more lines: the end
            elif c in "<>" or t.startswith("&>", self.pos):
                if word_end == self.pos and words and words[-1].isdigit():
                    words.pop()  # the 2 of `2>file`
                before = len(docs)
                self.redirect(here, docs)
                for doc in docs[before:]:
                    doc[2] = group
                    piped.append(doc)
            elif c in ";|&":
                end()
                op = OPERATOR.match(t, self.pos).group()
                self.pos += len(op)
                op = {"|&": "|", "&": ";", ";&": ";;", ";;&": ";;"}.get(op, op)
                self.events.append(("op", op))
                group = False
                if op != "|":
                    piped = []
            elif c == "(":
                m = self.arithmetic()
                if m:
                    self.pos = m.end()
                else:
                    end()
                    self.pos += 1
                    start = len(self.events)
                    self.nested()
                    if piped or t[self.pos:self.pos + 40].lstrip(" \t0123456789").startswith(("<", ">", "&>")):
                        group = is_shell(start)
                        for doc in piped:
                            doc[2] = doc[2] or group
            elif c == ")":
                end()
                self.pos += 1
                if bracket and not cases:  # else it ends a pattern of `case`
                    return
            else:
                words.append(self.word())
                word_end = self.pos
        end()

    def arithmetic(self):
        m = ARITHMETIC.match(self.text, self.pos)
        # `$(( $(a) + 1 ))` runs a; only the Full events tell, so that pushes are read as before
        return None if m and isinstance(self.events, Full) and re.search(r"\$\([^(]|`", m.group()) else m

    def unclosed(self, start):
        if self.open is None:
            self.open = start
        self.pos = len(self.text)

    def word(self):
        t, start = self.text, self.pos
        while self.pos < len(t):
            m = RUN.match(t, self.pos)
            if m:
                self.pos = m.end()
                continue
            c = t[self.pos]
            if c not in "\"'`$\\" or not self.special(c, False):
                break
        return t[start:self.pos]

    def special(self, c, in_double):
        """Step over a quote, an escape or an expansion that starts here."""
        t, start = self.text, self.pos
        if c == "\\":
            self.pos += 2
        elif c == "'":
            close = t.find("'", start + 1)
            if close < 0:
                self.unclosed(start)
            else:
                self.pos = close + 1
        elif c == '"':
            self.pos += 1
            self.until('"', RUN_QUOTED, True, start)
        elif c == "`":
            m = BACKTICKS.match(t, start)
            if m:
                self.pos = m.end()
                self.nested(re.sub(r"\\([`\\$])", r"\1", m.group(1)))
            else:
                self.unclosed(start)
        elif t.startswith("$'", start) and not in_double:
            m = ANSI.match(t, start)
            if m:
                self.pos = m.end()
            else:
                self.unclosed(start + 1)
        elif t.startswith("$(", start):
            m = self.arithmetic()
            if m:
                self.pos = m.end()
            else:
                self.pos += 2
                self.nested()
        elif t.startswith("${", start):
            if self.depth >= MAX_DEPTH:
                raise Unreadable
            self.pos += 2
            self.depth += 1
            self.until("}", RUN_BRACES, in_double, start + 1)
            self.depth -= 1
        else:
            self.pos += 1
        return True

    def until(self, close, run, in_double, start):
        t = self.text
        while self.pos < len(t):
            m = run.match(t, self.pos)
            if m:
                self.pos = m.end()
                continue
            c = t[self.pos]
            if c == close:
                self.pos += 1
                return
            if c == "'" and in_double:
                self.pos += 1
            else:
                self.special(c, in_double)
        self.unclosed(start)

    def redirect(self, here, docs):
        t = self.text
        if t.startswith(("<(", ">("), self.pos):
            self.pos += 2
            self.nested()
            return
        kind = "<<<" if t.startswith("<<<", self.pos) else "<<" if t.startswith("<<", self.pos) else ""
        if kind:
            self.pos += len(kind)
            if kind == "<<" and t.startswith("-", self.pos):
                self.pos += 1
        else:
            self.pos = REDIRECT.match(t, self.pos).end()
        m = BLANK.match(t, self.pos)
        if m:
            self.pos = m.end()
        target = self.word()
        if target and kind == "<<<":
            here.append(target)
        elif target and kind == "<<":
            docs.append([parts(target)[0], bool(re.search(r"[\"'\\]", target)), False])

    def heredoc(self, name, quoted, shell):
        """Step over the text of a heredoc. One with no end mark hides nothing: it is read as commands."""
        t = self.text
        if self.lines is None:
            self.lines, at = {}, 0
            for line in t.split("\n"):
                self.lines.setdefault(line.lstrip("\t"), []).append(at)
                at += len(line) + 1
        marks = self.lines.get(name, [])
        while marks and marks[0] < self.pos:
            marks.pop(0)
        if not marks:
            return
        body, self.pos = t[self.pos:marks[0]], min(marks[0] + len(t[marks[0]:].split("\n", 1)[0]), len(t))
        if not shell and isinstance(self.events, Full):
            self.events.append(("text", body))
        if shell:
            self.nested(body if quoted else re.sub(r"\\([`$\\])", r"\1", body))
        elif not quoted and re.search(r"[$`]", body):  # the shell runs `$(…)` in it
            if self.depth >= MAX_DEPTH:
                raise Unreadable
            inner = Reader(body, self.events, self.depth + 1)
            inner.until("", RUN_QUOTED, True, 0)


def read(text, strict=False):
    """The commands `text` runs, as events in order. Unreadable when it is nested too deeply.
    `strict`: the events are Full, and a quote that never closes is Unreadable too."""
    events = Full() if strict else []
    try:
        reader = Reader(text, events).read()
        if strict and reader.open is not None:
            raise Unreadable
        if reader.open is not None:  # a quote that never closes: read on after it, so that it hides nothing
            Reader(text[reader.open + 1:], events).read()
    except RecursionError:
        raise Unreadable
    return events


class Unknown(str):
    """A folder only the shell knows, named by how it was reached."""


def unknown(folder, how):
    return Unknown(("?" * (not isinstance(folder, Unknown)) + f"{folder} {how}")[-1000:])


SEVERAL = Unknown("? one of several")


class State:
    """Where the command stands: its folder, and the branches each checkout may be on."""

    def __init__(self, cwd):
        self.cwd, self.back, self.pushed, self.physical = cwd, None, (), False
        self.heads = {}  # top folder -> branches after a switch; None: can't tell, "": on no branch

    def copy(self):
        new = State(self.cwd)
        new.back, new.pushed, new.physical, new.heads = self.back, self.pushed, self.physical, dict(self.heads)
        return new


class Chain:
    """One `a && b || c` list: how it may have ended so far, besides the current state."""

    def __init__(self):
        self.failed = []    # states in which a command before `&&` failed
        self.skipped = []   # states that skip what follows `||`
        self.leaves = False  # what follows `||` ends in `exit` or the like: only the skipped states go on


LOOPS = ("for", "select", "while", "until")


def leaves(events, i):
    """Does the command or `{…}` at events[i] end in `exit`, `return`, `break` or `continue`?"""
    deep, braces, last = 0, 0, None
    for kind, words in events[i:i + 60]:
        if kind in ("enter", "leave"):
            deep += 1 if kind == "enter" else -1
            if deep < 0:
                return False
        elif kind == "cmd" and not deep:
            at = first(words)
            if words[0] == "}":
                braces -= 1
            else:
                braces += words[:at].count("{")
                last = words[at] if at < len(words) else last
            if braces <= 0:
                return last in LEAVE
    return False


class Block:
    """An open `if`, `case` or loop."""

    def __init__(self, kind, entry=None):
        self.kind, self.entry, self.start = kind, entry, None
        self.ends, self.has_else = [], False


class Walk:
    """Follows the folder and the branch through the commands and collects verdicts.

    A command that may not run (after a test, in an `if`, after `||`) leaves two possible states; both are kept."""

    def __init__(self, cwd, git, extra):
        self.now = State(cwd if cwd and os.path.isdir(cwd) else unknown("", cwd))
        self.git, self.extra, self.found = git, set(extra), set()
        self.chains, self.blocks, self.saved = [Chain()], [], []
        self.escapes = []     # per open loop, function and subshell: states in which it was left early
        self.fails = None     # the state if the last command failed, when git would refuse it
        self.doubt = False    # may the last command fail?
        self.created = {}     # repo -> branches the command creates
        self.maybe = {}       # the same for branches it may create
        self.gone = set()     # (repo, branch) the command renames or deletes
        self.tracks = {}      # branch created from a remote's branch -> that branch
        self.trees = {}       # folder of a worktree the command adds -> the checkout it is added from
        self.config = []      # git settings the command writes, as `-c` options
        self.functions, self.running, self.steps = {}, set(), 0
        self.cache = {}

    def walk(self, events):
        i, looping = 0, "{"
        while i < len(events):
            self.steps += 1
            if self.steps > MAX_STEPS:
                raise Unreadable
            kind, words = events[i]
            if kind == "op":
                self.operator(words, events, i)
            elif kind == "enter":
                self.saved.append((self.now, self.chains, self.blocks, self.fails))
                self.now, self.chains, self.blocks, self.fails = self.now.copy(), [Chain()], [], None
                self.escapes.append([])
            elif kind == "leave":
                self.settle()
                inner = self.merge([self.now, *self.escapes.pop()])
                self.now, self.chains, self.blocks, self.fails = self.saved.pop()
                if words is None:  # a subshell gives the folder back, not the branch
                    self.now.heads = inner.heads
                self.doubt = True
            else:
                body = self.function(events, i) if looping else None
                if body == "open":  # its end was not found: read it as plain commands, and look for no more
                    looping = None
                elif body:
                    i = body
                    continue
                self.command(words, events, i)
            i += 1

    # ------------------------------------------------------------ what may have run
    def merge(self, states):
        """One state that allows for all of `states`."""
        one = states[0].copy()
        for other in states[1:]:
            if other.heads != one.heads:
                for key in set(one.heads) | set(other.heads):
                    one.heads[key] = self.head(one, key) | self.head(other, key)
            if other.cwd != one.cwd and self.top(other.cwd) != self.top(one.cwd):
                one.cwd = SEVERAL
            one.physical = one.physical or other.physical
        return one

    def head(self, state, key):
        return state.heads.get(key) or self.keep(state, key, ())

    def go_on(self):
        """The states in which an `a || b` ends well."""
        chain = self.chains[-1]
        if chain.skipped:
            self.now = self.merge(chain.skipped if chain.leaves else [self.now, *chain.skipped])
            chain.skipped = []
        chain.leaves = False

    def settle(self):
        """The end of an `a && b || c` list: every way it may have ended goes on from here."""
        chain = self.chains[-1]
        if self.fails and not chain.leaves:
            chain.failed.append(self.fails)
        self.fails = None
        self.go_on()
        if chain.failed:
            self.now, chain.failed = self.merge([self.now, *chain.failed]), []

    def operator(self, op, events, i):
        chain, failed = self.chains[-1], [self.fails] if self.fails else [self.now.copy()] if self.doubt else []
        if op == "&&":
            self.fails = None
            if not chain.leaves:
                chain.failed += failed
            self.go_on()
        elif op == "||":
            self.fails = None
            chain.skipped.append(self.now)
            self.now, chain.failed = self.merge(chain.failed + failed or [self.now]), []
            chain.leaves = leaves(events, i + 1)
        elif op == "|":
            if self.fails:
                self.now = self.merge([self.now, self.fails])
            self.now.cwd, self.fails = self.came_from, None  # each part of a pipe runs in a subshell
        else:
            self.settle()
            if op == ";;" and self.blocks and self.blocks[-1].kind == "case":
                self.blocks[-1].ends.append(self.now)
                self.now = self.blocks[-1].entry.copy()
        self.doubt = False

    def keyword(self, word, words, events, i):
        block = self.blocks[-1] if self.blocks else None
        if word == "{":
            self.chains.append(Chain())
        elif word in ("if", "while", "until"):
            self.open_block(Block(word))
        elif not block:
            return
        elif word == "then":
            block.entry, self.now = self.now, self.now.copy()
        elif word in ("else", "elif"):
            block.ends.append(self.now)
            block.has_else = word == "else"
            self.now = (block.entry or self.now).copy()
        elif word == "do":
            block.entry, block.start = self.now, (i, words[words.index("do") + 1:])
            self.now = self.now.copy()

    def open_block(self, block):
        self.blocks.append(block)
        if block.kind in LOOPS:
            self.escapes.append([])

    def close(self, events, i):
        """`fi`, `esac` or `done`: any of the ways through the block may have been taken."""
        block = self.blocks.pop()
        ends = [self.now, *block.ends] + ([block.entry] if block.entry and not block.has_else else [])
        self.now = self.merge(ends + (self.escapes.pop() if block.kind in LOOPS else []))
        if block.start and (self.now.heads, self.now.cwd) != (block.entry.heads, block.entry.cwd):
            at, words = block.start  # the next round of the loop starts where this one ended
            self.replay(("loop", at), [("cmd", words)] * bool(words) + events[at + 1:i])

    def replay(self, name, events):
        if name in self.running:
            return
        self.running.add(name)
        chains, blocks, self.chains, self.blocks = self.chains, self.blocks, [Chain()], []
        before = [self.now.copy()] if name[0] == "loop" else []
        open_loops = len(self.escapes)
        self.escapes.append([])
        self.walk(events)
        self.settle()
        self.now = self.merge([self.now, *self.escapes[open_loops], *before])
        del self.escapes[open_loops:]
        self.chains, self.blocks = chains, blocks
        self.running.discard(name)

    def function(self, events, i):
        """Keep the body of a function that is defined at events[i]; returns the event after it."""
        words, j = events[i][1], i + 1
        if words[0] == "function" and len(words) > 1:
            name, rest = words[1], words[2:]
        elif len(words) == 1 and [e[0] for e in events[j:j + 2]] == ["enter", "leave"]:
            name, rest = words[0], []
        else:
            return None
        if not re.fullmatch(r"[\w.:@+-]+", name):  # `x=()` is an empty list
            return None
        if [e[0] for e in events[j:j + 2]] == ["enter", "leave"]:
            j += 2
        while not rest and j < len(events) and events[j][0] in ("op", "cmd"):
            rest = events[j][1] if events[j][0] == "cmd" else []
            j += 1
        if rest[:1] != ["{"]:
            return None
        start, deep = j, 1 + rest[1:].count("{") * (rest[1:2] == ["{"])
        while j < len(events):
            if events[j][0] == "cmd":
                inner = events[j][1]
                deep += sum(w == "{" for w in inner[:first(inner)]) - (inner[0] == "}")
                if deep == 0:
                    body = [("cmd", rest[1:])] * bool(rest[1:]) + events[start:j]
                    self.functions[name] = body
                    return j + 1
            j += 1
        return "open"

    # ------------------------------------------------------------ git reads
    def ask(self, folder, opts, *args):
        """(exit code, output) of a local git read."""
        key = (folder, tuple(opts), args)
        if key not in self.cache:
            at = self.trees.get(folder, folder)
            if isinstance(at, Unknown):
                raise ScopeError("unknown folder")
            p = self.git(at, *opts, *args)
            if p.returncode not in (0, 1) and "not a git repository" not in p.stderr:
                raise ScopeError(p.stderr.strip())
            self.cache[key] = p.returncode, p.stdout
        return self.cache[key]

    def top(self, folder, opts=()):
        if isinstance(folder, Unknown) or folder in self.trees:
            return folder
        try:
            code, out = self.ask(folder, opts, "rev-parse", "--show-toplevel")
        except ScopeError:
            return folder
        return out.rstrip("\n") if code == 0 else folder

    def on_disk(self, folder, opts):
        """The branch the checkout is on before the command."""
        try:
            code, out = self.ask(folder, opts, "symbolic-ref", "-q", "--short", "HEAD")
        except ScopeError:
            return {None}
        return {out.strip() if code == 0 else ""}

    def branches(self, folder, opts):
        """The branches the checkout may be on at this point of the command."""
        heads = self.now.heads
        if not heads:
            return self.on_disk(folder, opts)
        known = heads.get(self.top(folder, opts))
        if known:
            return known
        names = self.on_disk(folder, opts)
        elsewhere = [b for key in heads if isinstance(key, Unknown) for b in heads[key]]
        if any(b is None or b in self.defaults(folder, opts) for b in elsewhere):
            names = names | {None}  # a folder that can't be read, maybe this one, was switched
        return names

    def defaults(self, folder, opts):
        names = {"main", "master"} | self.extra
        try:
            code, out = self.ask(folder, opts, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD")
        except ScopeError:
            return names
        if code == 0 and "/" in out:
            names.add(out.strip().split("/", 1)[1])
        return names

    def settings(self, folder, opts):
        code, out = self.ask(folder, [*self.config, *opts], "config", "-z", "--get-regexp", r"^(push|remote|branch)\.")
        found = {}
        for entry in out.split("\0") if code == 0 else ():
            key, _, val = entry.partition("\n")
            found.setdefault(key, []).append(val)
        return found

    # ------------------------------------------------------------ commands
    def command(self, words, events, i):
        at = first(words)
        self.came_from = self.now.cwd
        for word in words[:at]:
            if word in ("{", "if", "while", "until", "then", "else", "elif", "do"):
                self.keyword(word, words, events, i)
        name = value(words[at]) if at < len(words) else None
        if name == "}":
            self.settle()
            if len(self.chains) > 1:
                self.chains.pop()
        elif name in ("for", "select"):
            self.open_block(Block(name))
        elif name == "case":
            self.open_block(Block(name, self.now.copy()))
        elif name in ("fi", "done", "esac") and self.blocks:
            self.close(events, i)
        if name is None and at >= len(words):
            return
        if name in LEAVE:
            for escaped in self.escapes:
                escaped.append(self.now.copy())
        elif name in ("cd", "chdir", "pushd", "popd"):
            self.cd(name, words[at + 1:])
        elif name == "set":
            args = words[at + 1:]
            if any(re.match(r"-\w*P", w) for w in args) or "physical" in args:
                self.now.physical = True
        elif name in self.functions:
            self.replay(("call", id(self.functions[name])), self.functions[name])
        elif name not in TALK:
            self.tools(words)
        self.doubt = "!" in words[:at] or not (name in WORKS or WORKS_GIT.match(" ".join(words[at:at + 6])))

    def move(self, folder, raw, physical):
        """The folder `raw` names, seen from `folder`."""
        here = HERE.fullmatch(re.sub(r"[\"']", "", raw))
        if here and not isinstance(folder, Unknown):
            path = (self.top(folder) if here.group(1) else folder) + (here.group(2) or "")
        else:
            path = value(raw)
        if path is not None and not (isinstance(folder, Unknown) and not os.path.isabs(path)):
            full = resolve("/" if isinstance(folder, Unknown) else folder, path, physical)
            if os.path.isdir(full):
                return full
            for tree in self.trees:
                if full == tree or full.startswith(tree + os.sep):
                    return tree
        return unknown(folder, raw)

    def cd(self, name, args):
        now, target = self.now, None
        physical = now.physical
        for raw in args:
            if re.fullmatch(r"-[LPe@]+", raw):
                physical = "P" in raw or ("L" not in raw and physical)
            elif raw != "--":
                target = raw
                break
        old, sure = now.cwd, True
        if name == "popd":
            sure = bool(now.pushed)
            now.cwd = now.pushed[-1] if now.pushed else unknown(old, name)
            now.pushed = now.pushed[:-1]
        elif target == "-":
            sure = bool(now.back)
            now.cwd = now.back or unknown(old, target)
        elif name == "pushd" and target is None:
            now.cwd, now.pushed, sure = unknown(old, name), (), False
        else:
            now.cwd = self.move(old, target or "~", physical)
            sure = not isinstance(now.cwd, Unknown) or value(target or "~") is None  # else: no such folder, yet
            if name == "pushd":
                now.pushed = (*now.pushed, old)[-20:]
        if not sure:
            self.fails = now.copy()
            self.fails.cwd = old
        now.back = old

    def tools(self, words):
        folder, opts, seen, hidden, i = self.now.cwd, [], 0, False, 0
        while i < len(words):
            tool = base(value(words[i]))
            if tool == "git":
                for raw in words[seen:i]:
                    if re.match(r"-C|-D|--chdir|-execdir", raw):  # env -C, sudo -D, find -execdir
                        folder = unknown(folder, raw)
                    elif raw.startswith("GIT_DIR="):
                        folder, opts = self.git_dir(folder, opts, raw[8:])
                    hidden = hidden or base(raw) == "xargs"
                seen = i
                i = self.git_command(words, i, folder, opts, hidden)
                continue
            if tool == "gh" and words[i + 1:i + 3] == ["pr", "checkout"]:
                self.now.heads[self.top(self.now.cwd)] = {None}
            if tool in WEB or (tool == "gh" and words[i + 1:i + 2] == ["api"]):
                if any(MERGES.fullmatch(re.sub(r"[\"']", "", w)) for w in words[i + 1:]):
                    self.found.add("api")
                return
            i += 1

    def git_command(self, words, i, folder, opts, hidden):
        """Handle the git command at words[i]; returns where to look for the next one."""
        j = i + 1
        while j < len(words):
            text, known = parts(words[j])
            following = words[j + 1] if j + 1 < len(words) else ""
            if text == "-C":
                folder = self.move(folder, following, True)
                j += 2
            elif text == "-c":
                setting = value(following)
                if setting and SETTING.match(setting):
                    opts = opts + ["-c", setting]
                j += 2
            elif text == "--git-dir":
                folder, opts = self.git_dir(folder, opts, following)
                j += 2
            elif text.startswith("--git-dir="):
                folder, opts = self.git_dir(folder, opts, words[j].split("=", 1)[1])
                j += 1
            elif text in ("--work-tree", "--namespace", "--config-env", "--attr-source", "--super-prefix"):
                j += 2
            elif text.startswith("-") or not known:
                j += 1
            else:
                break
        name, args = value(words[j]) if j < len(words) else None, words[j + 1:]
        if name in ("push", "send-pack"):
            self.push(folder, opts, args, hidden)
        elif name == "subtree" and args[:1] == ["push"]:
            names = [value(a) for a in args[1:] if not a.startswith("-")]
            if names and names[-1] and self.is_default(folder, opts, names[-1].rpartition(":")[2]):
                self.found.add("named")
        elif name in ("switch", "checkout"):
            self.switch(name, folder, opts, args)
        elif name == "branch":
            self.branch(folder, opts, args)
        elif name == "worktree" and args[:1] == ["add"]:
            self.worktree(folder, opts, args[1:])
        elif name == "rebase":
            self.rebase(folder, opts, args)
        elif name == "stash" and args[:1] == ["branch"] and len(args) > 1:
            self.fails = self.now.copy()
            self.set_heads(folder, opts, {self.new_name(folder, opts, args[1])})
        elif name == "symbolic-ref":
            names = [value(a) for a in args if not a.startswith("-")]
            if len(names) > 1 and names[0] == "HEAD":
                self.set_heads(folder, opts, {names[1] and re.sub(r"^refs/heads/", "", names[1])})
        elif name == "config":
            names = [a for a in args if not a.startswith("-") and a != "set"]
            setting = [value(a) for a in names[:2]]
            if len(names) == 2 and None not in setting and SETTING.match(setting[0]):
                self.config = self.config + ["-c", "=".join(setting)]
        else:
            return j
        return len(words)

    def git_dir(self, folder, opts, raw):
        path = value(raw)
        return (unknown(folder, raw), opts) if path is None else (folder, opts + ["--git-dir", path])

    # ------------------------------------------------------------ branch switches
    def set_heads(self, folder, opts, names):
        key, heads = self.top(folder, opts), self.now.heads
        if isinstance(key, Unknown) and any(n is None or self.is_default(folder, opts, n) for n in names):
            for other in heads:  # it may be any of the folders seen so far
                heads[other] = heads[other] | {None}
        heads[key] = names

    def repo(self, folder, opts):
        """The repo of a checkout: its worktrees share the branches."""
        folder = self.trees.get(folder, folder)
        try:
            code, out = self.ask(folder, opts, "rev-parse", "--git-common-dir")
        except ScopeError:
            return folder
        return os.path.realpath(os.path.join(folder, out.rstrip("\n"))) if code == 0 else folder

    def create(self, folder, opts, names):
        key = self.repo(folder, opts)
        self.gone.difference_update((key, n) for n in names)
        may = self.blocks or self.chains[-1].failed or self.chains[-1].skipped
        (self.maybe if may else self.created).setdefault(key, set()).update(n for n in names if n)

    def exists(self, folder, opts, name):
        """(is it a local branch, is it a branch of a remote)."""
        if re.search(r"[*?\[\\$`\s]", name) or not name:
            return False, False
        _, out = self.ask(folder, opts, "for-each-ref", "--format=%(refname)", "refs/heads/" + name,
                          "refs/remotes/*/" + name)
        refs = out.split("\n")
        here = "refs/heads/" + name in refs and not (self.gone and (self.repo(folder, opts), name) in self.gone)
        return here, any(r.startswith("refs/remotes/") and r.endswith("/" + name) for r in refs)

    def open_elsewhere(self, folder, opts, name):
        """Is the branch checked out in another worktree? git then refuses to switch to it."""
        if any(tree != folder and name in self.now.heads.get(tree, ()) for tree in self.trees):
            return True
        if isinstance(folder, Unknown) or folder in self.trees:
            return False
        _, out = self.ask(folder, opts, "worktree", "list", "--porcelain")
        for entry in out.split("\n\n"):
            lines = entry.split("\n")
            if "branch refs/heads/" + name in lines and lines[0] != "worktree " + self.top(folder, opts):
                return True
        return False

    def starts(self, folder, opts, start, name):
        """Can a branch be created at `start`? Notes the remote's branch it would follow."""
        text = value(start)
        if text is None or text.startswith("-") or text in self.created.get(self.repo(folder, opts), ()):
            return True
        _, out = self.ask(folder, opts, "for-each-ref", "--format=%(refname)", "refs/remotes/" + text)
        if "refs/remotes/" + text in out.split("\n") and "/" in text:
            self.tracks[name] = "refs/heads/" + text.split("/", 1)[1]
            return True
        return self.ask(folder, opts, "rev-parse", "-q", "--verify", text + "^{commit}")[0] == 0

    def new_name(self, folder, opts, raw):
        """The name of a branch the command creates. "fix-$N" will do: it can't be the default branch."""
        text, known = parts(raw)
        start = re.split(r"[$`]", text)[0]
        if known or (start and not any(d.startswith(start) for d in self.defaults(folder, opts))):
            return text
        return None

    def switch(self, command, folder, opts, args):
        letters = "cC" if command == "switch" else "bB"
        new, force, track, shared, rest, i = None, False, False, False, [], 0
        while i < len(args):
            text, following = parts(args[i])[0], args[i + 1] if i + 1 < len(args) else ""
            option, attached, _ = text.partition("=")
            long = re.fullmatch(r"--(?:cr[eat]*|force-[creat]+|or[phan]*)", option)  # git takes shortened options
            m = re.fullmatch(rf"-[a-zA-Z]*?([{letters}])(.*)", text, re.S)
            if text == "--":
                if command == "checkout" and (args[i + 1:] or not rest):
                    return  # files, not a branch
            elif m or long:
                name = m.group(2) if m else args[i].partition("=")[2]
                new = name or following
                force = m.group(1).isupper() if m else not option.startswith("--c")
                i += not (name or attached and long)
            elif re.fullmatch(r"-[a-zA-Z]*d|--detach", text):
                self.set_heads(folder, opts, {""})
                return
            elif text == "--conflict":
                i += 1
            elif command == "checkout" and text in ("-p", "--patch", "--ours", "--theirs") or \
                    text.startswith("--pathspec-from-file"):
                return
            elif text in ("-t", "--track") or text.startswith("--track="):
                track = True
            elif text == "--ignore-other-worktrees":
                shared = True
            elif text == "-" or not text.startswith("-"):
                rest.append(args[i])
            i += 1
        if new is None and (not rest or (command == "checkout" and len(rest) > 1)):
            return
        name = value(rest[0]) if new is None else self.new_name(folder, opts, new)
        if name is None or name == "-" or "@{" in name:
            self.set_heads(folder, opts, {None})
            return
        if new is None and track and "/" in name:
            name = name.split("/", 1)[1]
        created = self.created.get(self.repo(folder, opts), ())
        before = self.now.copy()
        try:
            local, remote = self.exists(folder, opts, name)
            if new is None:
                works = local or remote or name in created
            else:
                works = (force or not (local or name in created)) and (not rest or self.starts(folder, opts, rest[0], name))
            works = works and name not in self.maybe.get(self.repo(folder, opts), ())
            if works and not shared:
                works = not self.open_elsewhere(folder, opts, name)
        except ScopeError:
            local, works = False, self.top(folder, opts) != SEVERAL  # one of those folders may refuse it
        self.set_heads(folder, opts, {name})
        if not works:  # git refuses, and the old branch stays; `checkout <file>` ends here too
            self.fails = before
            if new is None and command == "checkout" and not track:
                self.set_heads(folder, opts, {name} | self.keep(before, folder, opts))
        if new is not None and not local:
            self.create(folder, opts, [name])

    def keep(self, state, folder, opts):
        """The branches of `folder` in another state."""
        now, self.now = self.now, state
        try:
            return self.branches(folder, opts)
        finally:
            self.now = now

    def branch(self, folder, opts, args):
        texts = [parts(a)[0] for a in args]
        flags = [t for t in texts if t.startswith("-")]
        names = [value(a) for a, t in zip(args, texts) if not t.startswith("-")]
        key, before = self.top(folder, opts), self.branches(folder, opts)
        upstream = [t.partition("=")[2] for t in flags if t.startswith("--set-upstream-to=")]
        if "-u" in flags or "--set-upstream-to" in flags:
            upstream, names = [n or "" for n in names[:1]], names[1:]
        if upstream:
            for b in names or before:
                if b:
                    self.config = self.config + ["-c", f"branch.{b}.merge=refs/heads/{upstream[0].partition('/')[2]}"]
        elif any(re.fullmatch(r"-[a-zA-Z]*[mM][a-zA-Z]*|--move", t) for t in flags):
            repo = self.repo(folder, opts)
            self.gone.update((repo, n) for n in (names[:1] if len(names) == 2 else before) if n)
            if len(names) == 1:
                self.now.heads[key] = {names[0]}
            elif len(names) == 2 and (names[0] in before or names[0] is None or None in before):
                self.now.heads[key] = (before - {names[0]}) | {names[1]}
            self.create(folder, opts, names[-1:])
        elif any(re.fullmatch(r"-[a-zA-Z]*[dD][a-zA-Z]*|--delete", t) for t in flags):
            repo = self.repo(folder, opts)
            self.gone.update((repo, n) for n in names if n and n not in before)
        elif names and not any(re.fullmatch(r"-[a-zA-Z]*[dDral][a-zA-Z]*|--(?:delete|list|all|remotes|contains|merged|"
                                            r"no-merged|points-at|edit-description|unset-upstream).*", t) for t in flags):
            copies = any(re.fullmatch(r"-[a-zA-Z]*[cC][a-zA-Z]*|--copy", t) for t in flags)
            name = names[-1] if copies else names[0]
            try:
                taken = name and (name in self.created.get(self.repo(folder, opts), ()) or self.exists(folder, opts, name)[0])
            except ScopeError:
                taken = False
            if taken and not any(re.fullmatch(r"-[a-zA-Z]*[fC][a-zA-Z]*|--force", t) for t in flags):
                self.fails = self.now.copy()  # git refuses: it exists
            self.create(folder, opts, [name])

    def worktree(self, folder, opts, args):
        """`git worktree add`: the new folder, and the branch it is on."""
        name, detach, rest, i = None, False, [], 0
        force = any(re.fullmatch(r"-[a-zA-Z]*[fB]|--force", a) for a in args)
        while i < len(args):
            if re.fullmatch(r"-[a-zA-Z]*[bB]|--orphan", args[i]):
                name = self.new_name(folder, opts, args[i + 1]) if i + 1 < len(args) else None
                i += 1
            elif re.fullmatch(r"-[a-zA-Z]*d|--detach", args[i]):
                detach = True
            elif args[i] == "--reason":
                i += 1
            elif not args[i].startswith("-"):
                rest.append(args[i])
            i += 1
        path = value(rest[0]) if rest else None
        if path is None or isinstance(folder, Unknown):
            return
        if name is None and not detach and not any(re.fullmatch(r"-[a-zA-Z]*[bB]", a) for a in args):
            name = value(rest[1]) if len(rest) > 1 else os.path.basename(path.rstrip("/"))
        try:
            created = any(re.fullmatch(r"-[a-zA-Z]*b", a) for a in args)
            local = name and (self.exists(folder, opts, name)[0] or name in self.created.get(self.repo(folder, opts), ()))
            if name and not force and (created and local or self.open_elsewhere(folder, opts, name) or
                                       name in self.branches(folder, opts)):
                self.fails = self.now.copy()
                return  # git refuses: the folder will not be there
        except ScopeError:
            pass
        if len(self.trees) > 50:
            return
        for physical in (True, False):  # as `git -C` and as `cd` will name it
            full = resolve(folder, path, physical)
            if not os.path.isdir(full):
                self.trees[full] = folder
                self.now.heads[full] = {"" if detach else name}

    def rebase(self, folder, opts, args):
        """`git rebase <upstream> <branch>` switches to the branch first."""
        names, i = [], 0
        while i < len(args):
            if args[i] in ("--onto", "-x", "--exec", "-s", "--strategy", "-X", "--strategy-option", "-C", "--whitespace"):
                i += 1
            elif not args[i].startswith("-"):
                names.append(value(args[i]))
            i += 1
        if len(names) == 2 or (len(names) == 1 and "--root" in args):
            self.fails = self.now.copy()
            self.set_heads(folder, opts, {names[-1]})

    # ------------------------------------------------------------ pushes
    def push(self, folder, opts, args, hidden):
        names, repo, tags, every, i = [], None, False, False, 0
        only_names = False
        while i < len(args):
            text = parts(args[i])[0]
            option = text.split("=", 1)[0]
            if only_names or text == "-" or not text.startswith("-"):
                names.append(args[i])
            elif text == "--":
                only_names = True
            elif re.fullmatch(r"-[a-np-zA-Z]*n[a-zA-Z]*|-h|--help", text) or len(option) > 3 and "--dry-run".startswith(option):
                return  # sends nothing
            elif len(option) > 3 and "--all".startswith(option) or \
                    len(option) > 2 and ("--mirror".startswith(option) or "--branches".startswith(option)):
                every = True
            elif len(option) > 3 and "--tags".startswith(option):
                tags = True
            elif option == "--repo":
                repo = args[i].split("=", 1)[1] if "=" in text else args[i + 1] if i + 1 < len(args) else ""
                i += "=" not in text
            elif re.fullmatch(r"-[a-np-zA-Z]*o|--push-option|--receive-pack|--exec|--recurse-submodules", text):
                i += 1
            i += 1
        if every:
            self.found.add("named")
            return
        remote = value(names[0] if names else repo) if names or repo else ""
        if len(names) < 2:
            if not tags and not hidden:  # `… | xargs git push origin` reads its branches from the input
                self.current(folder, opts, remote, True)
            return
        specs = iter(names[1:])
        for raw in specs:
            if raw == "tag":
                next(specs, None)
                continue
            raw = CURRENT.sub("HEAD", raw)
            choice = re.fullmatch(r"([^{}$]*)\{([^{}$]*,[^{}$]*)\}([^{}$]*)", raw)  # {main,fix}
            for one in choice.group(2).split(",") if choice else ():
                self.refspec(folder, opts, remote, choice.group(1) + one + choice.group(3))
            if not choice:
                self.refspec(folder, opts, remote, raw)

    def refspec(self, folder, opts, remote, raw):
        text = value(raw)
        if text is None:  # `$B:main`: what follows the last colon may still be plain
            text = value(re.sub(r"[\"']", "", raw).rpartition(":")[2]) if ":" in raw else None
            if not text:
                return
            text = "x:" + text
        text = text.lstrip("+")
        src, colon, dst = text.rpartition(":")
        if text == ":":
            self.found.add("named")
        elif self.is_default(folder, opts, dst):
            self.found.add("named")
        elif re.sub(r"^(?:refs/)?heads/", "", dst) in ("HEAD", "@"):
            self.current(folder, opts, remote, False)
        elif not colon:
            try:
                self.lands(folder, opts, remote, dst, False)
            except ScopeError:
                pass  # its name says where it goes, unless git's settings say otherwise

    def is_default(self, folder, opts, name):
        """Is this the default branch, or a pattern that covers it?"""
        full = name if name.startswith("refs/") else "refs/" + name if name.startswith("heads/") else "refs/heads/" + name
        start, star, end = full.partition("*")
        for default in self.defaults(folder, opts):
            ref = "refs/heads/" + default
            if ref == full or (star and len(ref) >= len(start + end) and ref.startswith(start) and ref.endswith(end)):
                return True
        return False

    def current(self, folder, opts, remote, bare):
        """A push of the branch the checkout is on."""
        for branch in self.branches(folder, opts):
            if branch is None:
                self.found.add("unsure")
            elif self.is_default(folder, opts, branch) and not bare:
                self.found.add("here")
            elif branch or bare:
                try:
                    self.lands(folder, opts, remote, branch, bare)
                except ScopeError:
                    # The settings can't be read: go by the branch, when that is known from the command itself.
                    known = isinstance(folder, Unknown) or not branch
                    self.found.add("here" if self.is_default(folder, opts, branch) else "unsure" if not known else "")

    def lands(self, folder, opts, remote, branch, bare):
        """Add "here" when git's settings, or the branch's own name, send `branch` ("": none) to the default branch."""
        cfg = self.settings(folder, opts)

        def last(key):
            return (cfg.get(key) or [""])[-1]

        if remote == "":
            remote = last(f"branch.{branch}.pushremote") or last("remote.pushdefault") or \
                last(f"branch.{branch}.remote") or "origin"
        mode = last("push.default").lower()
        merge = cfg.get(f"branch.{branch}.merge") or ([self.tracks[branch]] if branch in self.tracks else [])
        specs = [s.lstrip("+") for s in cfg.get(f"remote.{remote}.push", [])]
        if bare and last(f"remote.{remote}.mirror").lower() in ("true", "yes", "on", "1"):
            targets = ["*"]
        elif bare and specs:
            targets = ["*" if s == ":" else s.rpartition(":")[2] for s in specs]
            targets = [branch if t in ("HEAD", "@") else t for t in targets]
        elif bare and mode in ("matching", "nothing"):
            targets = ["*"] if mode == "matching" else []
        elif not bare and any(":" in s and re.sub(r"^refs/heads/", "", s.split(":")[0]) == branch for s in specs):
            targets = [s.split(":")[1] for s in specs if re.sub(r"^refs/heads/", "", s.split(":")[0]) == branch]
        elif mode in ("upstream", "tracking"):
            targets = merge or [branch]
        else:
            targets = [branch]
        if any(self.is_default(folder, opts, t) for t in targets):
            self.found.add("here")


def examine(command, cwd, git=None, extra=()):
    """look() without its safety net."""
    walk = Walk(cwd, git or Git(GIT_TOTAL), extra)
    walk.walk(read(command))
    return next((v for v in SERIOUS if v in walk.found), None)


def look(command, cwd, git=None, extra=()):
    """The most serious push (or merges API call) in `command`, run in `cwd`; `extra`: more default branch names."""
    joined = command.replace("\\\n", "")
    if "/merges" not in command and not ("git" in joined and ("push" in joined or "send-pack" in joined)):
        return None
    try:
        return examine(command, cwd, git, extra)
    except Exception:  # whatever went wrong, a push is not let through unseen
        if MERGES_CALL.search(joined):
            return "api"
        git_word = re.search(r"\bgit\b", command)
        return "unsure" if git_word and re.compile(r"\b(?:push|send-pack)\b").search(command, git_word.end()) else None

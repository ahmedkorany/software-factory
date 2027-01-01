"""Does a Bash command waive a review comment or change a setting that can loosen the gate? Used by the merge guard.

`judge(command)` returns the reasons to ask the owner: "waiver", "settings", "land" (a landing named by a
variable) and "unsure" (`fx` gets words from a variable or a command that the guard can't read).

- The whole command is searched as text, as it stands, unless all of it fits a small grammar of commands that run
  nothing (`spoken_only`): then a commit message, an issue text, a comment, an `echo` or a heredoc written to a .md or
  .txt file is only text. A variable, a glob, a loop, another program: anything the grammar doesn't name brings the search back.
- Each `fx` call is also judged word by word, with the values its variables get in the same command, and so are
  the scripts a command writes or pipes here: that finds words in quotes, variables and `"$@"`.
- A command that can't be read this way is searched whole.
"""
import re

from push_rule import ASSIGN, HOME, PART, SHELLS, Unreadable, base, first, parts, read, value

FX_WORD = r"(?:\bfx\b|\$\{FX\}|\$FX\b)"
FX_VAR = ("$FX", "${FX}", '"$FX"', '"${FX}"')

# the only settings that can't loosen the gate, written out literally (quoted as a whole is fine)
HARMLESS = r"(?:ci\.draft_until_qa_pass|delivery\.mode|github\.user)"
AFTER_SET = re.compile(r"""["']?\s+(?:--global\s+)*(["']?)""" + HARMLESS + r"""\1(?=\s|$|[)<>])""")
SET_VERB = re.compile(r"(?<![\w-])set(?![\w-])")
WAIVER = [re.compile(p) for p in (FX_WORD, r"\breply\b", r"\s--ig")]  # one after the other, with anything between
MAX_STEPS = 20000  # words filled in for one command; the hook has 10 seconds

# The grammar of a plain command (`spoken_only`). Only what is written here counts; there is no list of dangers to keep up.
LITERAL = r"[\w./:,@%+=-]"
QUOTED = r"""'[^']*'|"(?:[^"$`\\]|\\.)*"|\\'"""
WORD = re.compile(rf"(?:{LITERAL}|{QUOTED})+", re.A)
LITERALS = re.compile(rf"{LITERAL}+", re.A)
KNOWN = re.compile(r"""\$FX|\$\{FX\}|"\$FX"|"\$\{FX\}"|(?P<q>"?)\$\(git rev-parse (?:--short )?HEAD\)(?P=q)(?![^\s;&|])""")
NAME = r"(?:BODY|TITLE|NOTE|MSG|B|T)"
TEXT = re.compile(rf'"\${NAME}"(?![^\s;&|])', re.A)
SET = re.compile(rf"{NAME}=(?![\s;&|])", re.A)
CAT = re.compile(r""""\$\(cat <<'(\w+)'\n((?:(?!\1\n).*\n)*)\1\n\)"(?![^\s;&|])""", re.A)  # the usual commit message
PAIR = re.compile(r"""\([^()'"`\\]*\)""")
ISSUE = re.compile(r"""\([^()#'"`\\\n]*#\w+\)""")  # (see #140): can't end anything too early
PROGRAM = re.compile(r"(?!-)(?:[\w./-]*/)?fx", re.A)  # written out: `X=/fx sh a.md` runs sh, and so does `$FX sh a.md` without an FX
SPACE = re.compile(r"[ \t]+(?:\\\n[ \t]*)*")
GAP = re.compile(r"(?:[ \t\n]|#[^\n]*)*")
NEXT = re.compile(r"&&|\|\||;(?!;)|(?=\n)|\Z")
DOCUMENT = r"(?:[\w.+-]*/)*[\w+][\w.+-]*\.(?:md|txt)"
REDIRECT = re.compile(rf"(?:2?>>? ?/dev/null|2>&1|>&2|>>? ?{DOCUMENT})(?![^\s;&|])", re.A)
HEREDOC = re.compile(r"<< ?(?:'(\w+)'|(\w+))(?![^\s;&|])", re.A)
TRIM = re.compile(r"\| (?:head|tail)(?: -n)? -?\d+(?![^\s;&|])", re.A)
STRANGE = re.compile(r"[^\S \t\n]|[\x00-\x08\x0e-\x1f\x7f]")  # blanks and marks that shells and Python split differently

READERS = {"cat", "head", "tail", "wc", "ls", "mkdir", "cd", "pwd", "true", "sleep", "date"}
GIT_PLAIN = {"add", "push", "status", "switch", "checkout", "restore", "rev-parse", "log", "show", "diff", "branch"}
GIT_OPTION = re.compile(r"-[A-Za-z]+|-\d+|--(?:oneline|stat|short|all|cached|staged|porcelain|name-only|name-status|quiet|"
                        r"set-upstream|show-current|abbrev-ref|force-with-lease|ignore-other-worktrees)")  # none runs a program or writes a file
GH_PLAIN = {"create", "comment", "edit", "close", "reopen", "review", "view", "list"}
FX_RUNS = {"land", "local-check", "qa-map"}  # they run a project's own commands, or need their own question

WRAPPERS = {"env", "sudo", "timeout", "gtimeout", "nice", "caffeinate", "stdbuf", "setsid", "arch"}
FILTERS = {"awk", "sed", "jq", "grep", "head", "tail", "cut", "tr", "sort", "uniq", "echo"}

EXPANSION = re.compile(r"""\\. | \$\{=?(\w*[A-Za-z_]\w*)\} | \$([A-Za-z_]\w*) | \$[#?$!-]
                       | \$(?P<param>[@*\d]) | \$\{(?P<params>[@*]|\d+)(?P<op1>[^}$`]*)\}
                       | \$\{(?P<cut>[A-Za-z_]\w*)(?P<op2>(?::\d|%|\#)[^}$`]*)\} | (?P<odd>[$`])""", re.S | re.X)
SUBSTITUTION = re.compile(r'"?(?:\$\((.*)\)|`([^`]*)`)"?', re.S)
ONE_WORD = re.compile(r'"(?:\\.|[^"\\])*"', re.S)
MANY = re.compile(r"\$[@*]|\$\{(?!\w)|\$\{[^}]*[@*]")  # "$@", "${@:2}", "${a[@]}", "${(f)a}": quoted, and still many words
CODED = re.compile(r"\$'[^']*\\[xuUcNM0-7]")  # $'\x2d-ignore'
GIT_ID = re.compile(r"""git\ (?:-C\ (?:"[^"]*"|\S+)\ )?(?:rev-parse|merge-base
                    |(?:log|show)(?=\ .*--(?:format|pretty)=(?:format:)?["']?%[hH]["']?(?:\ |$)))\b""", re.X)
# these print any text: the last of two formats, a path, a file (`git show HEAD:notes.md`)
GIT_TELLS = re.compile(r"--(?:format|pretty).*--(?:format|pretty)|\s--show-|\s[\w@^~/.]+:\S", re.S)
IDS = "$(git rev-parse HEAD)"  # stands for any value that is such an id
# Marks of a word: the words of a function call or `set --`; what git, gh, jq or fx print; a part of a known text.
PARAMS, DATA, PART_OF = object(), object(), object()


def loosening(flat):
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


def waives(text):
    at = 0
    for pattern in WAIVER:
        m = pattern.search(text, at)
        if not m:
            return False
        at = m.end()
    return True


def search(text):
    return {name for name, hit in (("waiver", waives(text)), ("settings", loosening(text))) if hit}


def found_by_old_bash(mark, text, after):
    """True when bash 3.2 finds the end of `"$(cat <<'mark' … )"` where it is: it counts the quotes and brackets of the text."""
    if re.search(rf"^[ \t]*{mark}|<<|\\\n", text, re.M) or re.search(r"[()]", PAIR.sub("", text)):
        return False
    bare = ISSUE.sub("", text)
    if re.search(r"(?:^|\W)#", bare, re.M) and re.search(r"[()]", bare):  # a comment to it: `# (` opens nothing
        return False
    return not re.search(r"['\"`\\]", text) or not re.search(r"[()]", text) and ")" not in after


def spoken_only(command):
    """(the command without the words that are only text in it, the words of its fx calls), or None when it isn't plain.

    Plain: simple commands from a short list, one after the other, in words whose text is the same in every shell. The
    only text it takes out is what `git commit`, `gh issue` and the like, `grep`, `echo`, comments and heredocs are given."""
    if STRANGE.search(command):
        return None
    kept, calls, docs, at = [], [], [], GAP.match(command).end()
    while at < len(command):
        words, line = [], at  # (the word, True when it is quoted text)
        while True:
            m = REDIRECT.match(command, at) or TRIM.match(command, at)
            if not m:
                m = HEREDOC.match(command, at)
                if m:
                    docs.append(m)
            if not m:
                m = SET.match(command, at) if not words else None
                start = m.end() if m else at
                body = CAT.match(command, start)
                if body and not found_by_old_bash(body.group(1), body.group(2), command[body.end():]):
                    return None
                m = body or TEXT.match(command, start) or KNOWN.match(command, start) or WORD.match(command, start)
                if not m or start > at and m.re is KNOWN:
                    return None
                words.append((command[at:m.end()], start > at or not LITERALS.fullmatch(m.group())))
            at = m.end()
            m = SPACE.match(command, at)
            if not m:
                break
            at = m.end()
            if command[at:at + 1] in ("", "\n", "#", ";", "&") or command.startswith("||", at):
                break
        if docs and "\n" in command[line:at] or command[at:at + 1] == "#" and command[at - 1] not in " \t":  # a#b is a word
            return None
        rest = spoken_call(words, calls)
        if rest is None:
            return None
        kept.append(rest)
        m = NEXT.match(command, at) if command[at:at + 1] != "#" else None
        if not m and command[at:at + 1] != "#":
            return None
        at = m.end() if m else at
        if docs:
            end = command.find("\n", at)
            if command[at:end if end >= 0 else None].strip(" \t"):
                return None
            for doc in docs:
                mark = re.compile(rf"^{doc.group(1) or doc.group(2)}$", re.M)
                m = mark.search(command, end + 1) if end >= 0 else None
                if not m or doc.group(2) and re.search(r"[$`\\]", command[end:m.start()]):
                    return None
                at = end = m.end()
            docs = []
        at = GAP.match(command, at).end()
    return "\n".join(kept), calls


def spoken_call(words, calls):
    """One simple command without its text, or None when it isn't on the list. An fx call goes to `calls`."""
    if not words:
        return None
    (name, quoted), args = words[0], words[1:]
    if SET.match(name):
        return "" if not args else None
    bare = [w for w, text in args if not text]
    if name == "python3" and args:
        (name, quoted), args = args[0], args[1:]
        if not PROGRAM.fullmatch(name):
            return None
    if PROGRAM.fullmatch(name):
        calls.append([w for w, _ in args])  # judged word by word (`Calls.call`)
        return "" if args and LITERALS.fullmatch(args[0][0]) and args[0][0][0] != "-" and args[0][0] not in FX_RUNS else None
    if quoted:
        return None
    if name == "git":
        if args[:1] == [("-C", False)]:
            args = args[2:]
        if not args or args[0][1]:
            return None
        if args[0][0] == "commit":
            return "git " + " ".join(w for w, text in args if not text)
        if args[0][0] not in GIT_PLAIN or any(
                text or w[0] == "-" and not GIT_OPTION.fullmatch(w) for w, text in args):  # --output=a.sh, --upload-pack=sh
            return None
    elif name == "gh":
        if len(args) < 2 or args[0] not in [(w, False) for w in ("issue", "pr", "release")] or args[1][1] or args[1][0] not in GH_PLAIN:
            return None
        return "gh " + " ".join(bare)
    elif name == "echo":
        return ""
    elif name == "grep":
        return "grep " + " ".join(bare) if not any(w.startswith("--") for w, _ in args) else None
    elif name not in READERS:
        return None
    return " ".join([name] + [w for w, _ in args])


class TooLong(Exception):
    """The command has more in it than the guard can follow in time."""


def judge(command, deep=0, steps=None):
    flat = re.sub(r"\\\n", " ", command)
    if not re.search(FX_WORD, flat):
        return set()
    try:
        plain = spoken_only(command)
        return Calls(read(command, strict=True), flat, deep, [MAX_STEPS] if steps is None else steps).judge(plain)
    except TooLong:
        return search(flat) | {"unsure"}
    except Exception:  # whatever went wrong, nothing is let through unseen
        return search(flat) | ({"unsure"} if not deep and re.search(FX_WORD + r"[\"']?[ \t][^;|&\n]*[$`]", flat) else set())


class Calls:
    def __init__(self, events, flat, deep=0, steps=None):
        self.events, self.flat, self.deep, self.steps = events, flat, deep, steps or [MAX_STEPS]
        self.words = self.passed = None
        self.inside = 0  # how many `$(…)` in variables deep
        self.values = {}
        for _ in range(2):  # again, because `$F threads 7 | while read t` needs F
            self.values = self.assigned()

    # ------------------------------------------------------------ what can run
    def judge(self, plain=None):
        calls = [self.fx_call(words) if event == "cmd" else None for event, words in self.events]
        found = search(plain[0] if plain else self.flat)
        if plain:
            calls += [(0, words) for words in plain[1]]
        elif self.deep < 4:
            shell = any(event == "cmd" and any(base(value(w)) in SHELLS or w in (".", "source") or w.endswith(".sh") for w in words)
                        for event, words in self.events)
            for script in self.scripts(calls):  # an unreadable word in it matters only where a shell runs something
                found |= judge(script, self.deep + 1, self.steps) & {"waiver", "settings", "unsure" if shell else ""}
        for call in calls:
            if call:
                found |= self.call(call[1])
        return found

    def scripts(self, calls):
        """Text that a command here may run: it is read as a script too."""
        for (event, words), call in zip(self.events, calls):
            if event == "text":
                yield words
            elif event == "cmd" and not call and value(words[min(first(words), len(words) - 1)]) in ("echo", "printf", "git", "gh"):
                yield " ".join(parts(w)[0] for w in words[1:])
                yield from (parts(w)[0] for w in words[1:] if " " in w)

    def fx_call(self, words, deep=0):
        at = first(words)
        while at < len(words) and value(words[at]) in WRAPPERS:
            at += 1
            while at < len(words) and (words[at][0] == "-" or ASSIGN.match(words[at]) or re.fullmatch(r"[\d.]+[smhd]?", words[at])):
                at += 1
        if at < len(words) and re.fullmatch(r"python\d*(?:\.\d+)*", base(value(words[at]))):
            at += 1
            while at < len(words) and re.fullmatch(r"-[A-Zu]+", words[at]):
                at += 1
        if at >= len(words):
            return None
        if words[at] in FX_VAR or base(value(words[at])) == "fx":
            return at, words[at + 1:]
        if value(words[at]) is None and deep < 3:  # F=/path/to/fx; $F …
            for known in self.expand(words[at])[0]:
                call = self.fx_call(known.split() + words[at + 1:], deep + 1) if known.split() else None
                if call:
                    return at, call[1]
        return None

    # ------------------------------------------------------------ where a word comes from
    def assigned(self):
        """variable -> the raw values it gets in this command; None among them: one the guard can't read."""
        found = {}
        for i, (event, words) in enumerate(self.events):
            if event != "cmd":
                continue
            at = first(words)
            name = words[at] if at < len(words) else ""
            pairs = [w for w in words[:at] if ASSIGN.match(w)]
            if name in ("export", "local", "declare", "readonly", "typeset"):
                pairs += [w for w in words[at + 1:] if ASSIGN.match(w)]
            for w in pairs:
                var, _, raw = w.partition("=")
                array = not raw and w is words[-1] and self.events[i + 1:i + 2] == [("enter", None)]
                found.setdefault(var.rstrip("+"), []).append(None if array or var.endswith("+") else raw)
            if name in ("for", "select") and len(words) > at + 1:
                found.setdefault(words[at + 1], []).extend(words[at + 3:] if words[at + 2:at + 3] == ["in"] else ['"$@"'])
            elif name in ("read", "mapfile", "readarray", "printf", "getopts"):
                for w in words[at + 1:]:
                    found.setdefault(w, []).append(IDS if name == "read" and self.ids(self.piped_into(i)) else None)
        return {name: list(dict.fromkeys(raws)) for name, raws in found.items()}

    def expand(self, raw, deep=0):
        """(texts a word may stand for, marks): None in the marks for a part whose text isn't known."""
        self.steps[0] -= 1 + len(raw) // 100
        if self.steps[0] < 0:
            raise TooLong
        whole = SUBSTITUTION.fullmatch(raw)
        if whole:
            return [""], {DATA if self.prints_ids(whole.group(1) or whole.group(2) or "") else None}
        texts, marks = [""], set()
        for m in PART.finditer(raw):
            if m.group(1) is None and m.group(5) is None:
                pieces = [[parts(m.group())[0]]]
            else:
                pieces, at, text = [], 0, HOME.sub(lambda _: "~", m.group(1) or m.group(5) or "")
                for e in EXPANSION.finditer(text):
                    pieces.append([text[at:e.start()]])
                    at, name = e.end(), e.group(1) or e.group(2) or e.group("cut")
                    if e.group("odd") or "ig" in (e.group("op1") or e.group("op2") or ""):
                        marks.add(None)
                    elif e.group("param") or e.group("params"):
                        marks.add(PARAMS)
                    elif name:
                        if e.group("cut"):
                            marks.add(PART_OF)
                        known = []
                        for v in self.values.get(name, [None]):
                            inner, more = ([""], {None}) if v is None or deep > 3 else self.expand(v, deep + 1)
                            known += inner
                            self.steps[0] -= len(inner)
                            marks |= more
                        pieces.append(list(dict.fromkeys(known)))
                pieces.append([text[at:]])
            for piece in pieces:
                if len(texts) * len(piece) > 200:
                    return texts, marks | {None}
                texts = [a + b for a in texts for b in piece]
        return texts, marks

    def prints_ids(self, script):
        """`git rev-parse HEAD`, `fx threads 7 | jq -r .id`: what it prints is no option."""
        if self.inside > 3:
            return False
        self.inside += 1
        try:
            return self.ids([words for event, words in read(script, strict=True) if event == "cmd"])
        except Unreadable:
            return False
        finally:
            self.inside -= 1

    def ids(self, commands):
        while commands and commands[0][0] == "cd":
            commands = commands[1:]
        if not commands or any("ig" in w for words in commands[1:] for w in words):
            return False
        if any("--ig" in text for w in commands[0] for text in self.expand(w)[0]):  # `git rev-parse` prints it back
            return False
        name, line = commands[0][0], " ".join(commands[0])
        # an issue's text may say anything, so only where this command mentions no such option
        fields = (name == "jq" or name == "gh" and re.search(r" --json | api ", line)) and "--ig" not in self.flat
        return (bool(fields or self.fx_call(commands[0], 2) or GIT_ID.match(line) and not GIT_TELLS.search(line))
                and all(words[0] in FILTERS for words in commands[1:]))

    def piped_into(self, i):
        """The commands of `a | b | while read x`, before the one at events[i]."""
        found = []
        while i > 1 and self.events[i - 1] == ("op", "|") and self.events[i - 2][0] == "cmd":
            i -= 2
            found.insert(0, self.events[i][1])
            self.steps[0] -= 1
            if self.steps[0] < 0:
                raise TooLong
        return found

    # ------------------------------------------------------------ one fx call
    def call(self, args, deep=0):
        args = [w.replace("\\\n", "") for w in args]
        args = [w for w in args if w]
        while args and args[0][0] == "-":
            args = args[1:]
        if not args:
            return set()
        sub, rest = value(args[0]), args[1:]
        if sub is None:
            texts, marks = self.expand(args[0])
            found = {"unsure"} if marks - {PARAMS} or deep > 3 else set()
            if PARAMS in marks:
                found |= self.hidden() | ({"settings"} if any(value(w) == "set" for w in rest) else set())
            elif not marks and deep < 4:
                for text in texts:
                    words = text.split()
                    found |= {"land"} if words[:1] == ["land"] else self.call(words + rest, deep + 1)
            return found
        if "{" in args[0] or CODED.search(args[0]):  # {reply,7,…}
            return {"unsure"}
        if sub == "reply":
            return self.reply(rest)
        if sub == "settings":
            return self.settings(rest)
        return set()

    def spoken(self):
        """The words of every command here, filled in, a line for each."""
        if self.words is None:
            self.words = "\n".join(" ".join(t for w in ws for t in self.expand(w)[0])
                                   for event, ws in self.events if event == "cmd")
        return self.words

    def hidden(self):
        """What the words of a function call or a `set --` may add up to after `fx`."""
        if self.passed is None:
            words = self.spoken()
            self.passed = ({"waiver"} if "--ig" in words and re.search(r"\breply\b", words) else set()) | (
                {"settings"} if loosening("fx " + words) else set())
        return self.passed

    def settings(self, args):
        verb = next((w for w in args if value(w) != "--global"), "suggest")
        unread = value(verb) is None or "{" in verb or CODED.search(verb)
        return {"settings"} if unread or loosening(re.sub(r"\\\n", " ", "fx settings " + " ".join(args))) else set()

    def reply(self, args):
        """A waiver is the option --ignore: look for a word that is one, or that could turn into one."""
        found, doubtful, positional, after = set(), [], 0, False
        for raw in args:
            text, known = parts(raw)
            one = bool(ONE_WORD.fullmatch(raw)) and not MANY.search(raw)
            if CODED.match(raw) or re.search(r"(?<!\$)\{[^}]*,", raw) and raw[0] == "-":
                found.add("unsure")
            if text.startswith("--ig") or "--ig" in text and "{" in raw and raw[0] not in "\"'":
                found.add("waiver")
            elif text in ("--fixed", "--note"):
                after = True
                continue
            elif text.startswith("-") and not known:
                option = re.match(r"--(?:fixed|note)=(.*)", raw, re.S)
                if not (option and ONE_WORD.fullmatch(option.group(1)) and not MANY.search(raw)):
                    doubtful.append(raw)
            elif after:  # fx takes one word here, and no option
                doubtful += [] if known or one else [raw]
            else:
                positional += 1
                if not known:
                    doubtful.append((raw,) if one else raw)
            after = False
        for raw in doubtful:
            if isinstance(raw, tuple):  # one word in the place of the PR or the thread: an option there is an error
                if positional <= 2:
                    continue
                raw = raw[0]
            texts, marks = self.expand(raw)
            if None in marks:
                found.add("unsure")
            if any(w.startswith("--ig") or "--ig" in w and ("{" in w or PART_OF in marks) for t in texts for w in t.split()) or \
                    PARAMS in marks and "--ig" in self.spoken():
                found.add("waiver")
        return found

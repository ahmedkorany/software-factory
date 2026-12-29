#!/usr/bin/env python3
"""PreToolUse run guard for the Software Factory (Bash tool).

- Blocks raw kills of delegated runs (`pkill`, `killall`) — stop runs with `fx kill <name>`.
- Blocks hand-rolled wait loops over run files — run one background `fx wait <name…>`.
- Blocks starting a relay.mjs directly — dispatch with `fx run <name> --via …`.
- Blocks dumping events.jsonl — watch live with `fx watch <name>`, inspect with `fx runs <name>`.
- A `# fx:allow-raw` comment waives all of the above for that one command and appends
  `<ISO time>\t<cwd>\t<command>` to `$FX_ALLOW_RAW_LOG` (default `~/.software-factory/allow-raw.log`).

The whole command line is checked; mentioning fx elsewhere in it exempts nothing.
The rules act only in repos that use the factory (factory_scope.py).
"""
import functools
import json
import os
import re
import sys

from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from factory_scope import scope  # noqa: E402 — not in a try: without it the hook must fail, and so block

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
    """Deny in a factory repo, else let the next rule look."""
    if where() == "guarded":
        decide("deny", reason)


def allow_raw():
    """Waive every run-guard rule for this command and log the waiver."""
    try:
        log = os.environ.get("FX_ALLOW_RAW_LOG") or os.path.join(
            os.path.expanduser("~"), ".software-factory", "allow-raw.log")
        os.makedirs(os.path.dirname(os.path.abspath(log)), exist_ok=True)
        one_line = re.sub(r"[\r\n]+", " ", flat)
        stamp = datetime.now().isoformat(timespec="seconds")
        with open(log, "a", encoding="utf-8") as f:
            f.write(stamp + "\t" + (data.get("cwd") or os.getcwd()) + "\t" + one_line + "\n")
    except Exception:
        pass  # a logging failure must never block the command
    sys.exit(0)


if re.search(r"#\s*fx:allow-raw\b", flat):
    allow_raw()

# Files whose presence marks hand-rolled run supervision (spec §9: for-$VAR rule needs one of these).
RUN_FILES = r"result\.json|\.exited|events\.jsonl|relay\.mjs|\.factory/runs"

# Only when pkill/killall is the command being run: at the start, after ;, &&, ||, |, (, $(
# or a newline, optionally behind a sudo/xargs/env/nohup/time/command prefix or a
# /usr/bin-style path — not inside other words.
KILL_CMD = (r"(?:^|\n|[;&|(]\s*|\$\(\s*)"
            r"(?:\b(?:sudo|xargs|env|nohup|time|command)\s+)*"
            r"(?:[\w./-]*\/)?(?:pkill|killall)\b")

if re.search(KILL_CMD, flat):
    block("Factory policy: stop a run only with `fx kill <name>` — it kills the recorded process group "
          "and its descendants; pkill/killall match by command text and hit the wrong processes.")

# The loop keyword must start the loop (command start or after a boundary), and
# the file test must come after it and before its `done`: either in the loop's
# condition or in its body (… && break). A `while` inside quotes or other words
# is not a loop.
if re.search(r"(?:^|[;&|({!\n]\s*|\bdo\s+|\bthen\s+|\b(?:ba|z|k|da)?sh\s+-\w*c\s+['\"])(?:until|while)\s"
             r"(?:(?!\bdone\b).)*?(?:\[|\btest\b)[^;\n]*-[fes]\s+\S*(?:result\.json|\.exited)", flat, re.S):
    block("Factory policy: that hand-rolled wait loop can spin forever — run one background "
          "`fx wait <name…>` in its place; it always ends and prints one digest line per run.")

if re.search(r"\bfor\s+\w+\s+in\s+[^\"';&|\n]*\$", flat) and re.search(RUN_FILES, flat):
    block("Factory policy: an unquoted `$VAR` loop word-splits under zsh and hangs as a polling tool — "
          "run one background `fx wait <name…>` instead of looping over run files.")

# A relay that is the command being run: at the start or after a boundary, with
# only prefixes (sudo/nohup/env VAR=…/time/exec/command), an optional path and
# a runner (node/bun/deno/npx/python) plus flags (or deno's `run`) between the
# boundary and relay.mjs — or a bare relay path right after a boundary.
if re.search(r"(?:^|\n|[;&|(]\s*|\$\(\s*)(?:(?:sudo|nohup|time|exec|command)\s+|env(?:\s+[A-Za-z_]\w*=\S+)*\s+)*"
             r"(?:[\w./~-]*/)?(?:node|bun|deno|npx|python\d?(?:\.\d+)?)\b"
             r"(?:\s+(?:run|-\S+))*\s+\S*relay[-.\w]*\.mjs\b|"
             r"(?:^|\n|[;&|(]\s*)(?:[^\s;&|\n]*[/\\])?relay[-.\w]*\.mjs\b", flat):
    block("Factory policy: start delegated runs only with `fx run <name> --via <implementer> "
          "--brief <file>` — it pre-flights the endpoint and records the process tree and timeouts.")

# A tail that follows events.jsonl: -f/-F must be a standalone option token
# (never the -f inside a path like t25-fix/), or --follow.
if re.search(r"\b(?:cat|less|more|bat)\b[^;&|\n]*events\.jsonl|"
             r"\btail\b[^\n;&|]*?\s(?:-[a-zA-Z]*[fF]|--follow\b)[^\n;&|]*events\.jsonl", flat):
    block("Factory policy: inspect runs with `fx runs <name>` (or one "
          "`fx watch <name> --no-follow` snapshot) — a live follow blocks "
          "the calling agent until the run ends; the owner can follow live "
          "with `fx watch <name>`. Never cat or tail -f events.jsonl.")

sys.exit(0)
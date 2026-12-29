---
name: status
description: Factory status — board lanes, ready/in-progress/blocked tasks, open PRs and what each is waiting for.
disable-model-invocation: true
allowed-tools: Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx *) Bash(gh issue list *)
---

1. `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx status` — syncs the board, prints the ready batches and runs the gate on every open factory PR in one command. Exit 3 with an `fx error:` line means the board sync failed; gate and ready errors are printed inline — relay them and carry on.
2. `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx runs` — delegated runs still running or ended in the last 24 h (⚠️ check after 30 min running); `fx runs <name>` adds the last 5 events. Relay only the rows that need attention (stalled, limit, ⚠️ check).
3. `gh issue list --label needs-owner --json number,title --jq '.[] | "#\(.number) \(.title)"'` and the same for `blocked` — these are waiting on the owner.
4. `fx cases coverage` (when the repo is a product repo or single-repo app): keep the ❌ cells and the `drift: N open` line for the reply.
5. Reply in at most 12 lines: waiting on the owner (decisions, blockers) first, then ready batch, in progress, blocked, each PR with PASS or its blocking reason **and its `→ next:` stage**. End with the single most useful next action.

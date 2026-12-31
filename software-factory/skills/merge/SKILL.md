---
name: merge
description: Merge a PR through the review and QA gate, then close out the task reports and show newly unblocked tasks.
disable-model-invocation: true
argument-hint: "<pr#> [--method squash|merge|rebase]"
allowed-tools: Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx gate *) Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx next *) Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx ready*) Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx ready-pr *) Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx merge *) Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx runs *) Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx kill *)
---

1. `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx merge $ARGUMENTS` (pre-approved by the owner, #5: the gate below is the only check, so there is no extra permission prompt).
   The gate refuses when: no factory review yet (docs-only PRs exempt), commits pushed after the review that no "Fixed in <sha>" reply accounts for (→ verify review), any unresolved thread, QA not passed on the latest commit, failing or pending checks, a draft awaiting `ready-pr`, CI still required after ready, or merge conflicts. It also sets the `factory/review-gate` status that branch protection requires.
2. Refused → run `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx next <PR>` and offer the stage it names. Never work around the gate.
   - `ready-pr` → run `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx ready-pr <PR>`.
   - After marking it ready, wait for CI, then run `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx next <PR>` again. Merge when it says `merge`.
   - `queued, not merged yet` → run the same `fx merge` again once GitHub has merged the PR. On a PR that is already merged it checks no gate and merges nothing: it only finishes the reports, issues and board, and it is safe to repeat.
   - `bookkeeping is not complete` (exit 3) → the PR is merged; fix what the ⚠️ lines name and run the same command again.
3. Merged → fx marks each task report Done, moves the cards to Done, and prints the newly unblocked batch. You (the orchestrator) stop each merged task's background agent (Claude Code: `TaskStop` on its task id), then its leftover delegated runs: `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx runs --task <N>`, then `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx kill <names>`. Relay the batch and offer to build it.

## Land without a PR

When `land.enabled` is on, run `fx land N --check` for the task issue and show the owner its lines. If the check passes, run `fx land N` alone with the resolved executable path spelled out. Landing always asks for the owner's approval. Never use landing to get around a refused PR gate.

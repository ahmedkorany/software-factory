---
name: cases
description: Write or update use cases and test cases for a spec or task — before the code is built.
disable-model-invocation: true
argument-hint: "<spec path | task issue # | PR #>"
allowed-tools: Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx *) Bash(git add *) Bash(git commit *) Bash(git push *) Bash(git switch *)
---

FX = `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx`. Input: `$ARGUMENTS`.

**Spec path → use cases (product repo).** Run in the product repo checkout (a single-repo app: this repo).
1. Dispatch the `software-factory:case-writer` agent (default model: sonnet), mode `use-cases`, with the spec path. It adds, changes or retires `use-cases/UC-*.md`.
2. `FX cases lint` must print 0 problems; `FX cases index` regenerates the index.
3. Commit on the spec branch (same PR as the spec). That PR is the owner's approval of the requirement change — say so in one line and list the affected `UC-` IDs for the spec issue.

**Task issue # → test cases (platform repo).**
1. `FX context <N>` and read the task's `Verifies` row. Dispatch `case-writer`, mode `test-cases`, with the issue number, the branch name `task/<N>-<slug>` and, if the build stage gave one, the integration branch in the prompt; `FX cases --for-task <N>` shows the criteria and cases for the task.
2. The case writer runs `git fetch origin`, creates a local branch `cases/<N>-<slug>` from `origin/<integration>` when the prompt names an integration branch, otherwise from `origin/<default>` (never a local branch named `task/<N>-<slug>`, so the implementer's worktree can claim that name). If `task/<N>-<slug>` already exists on origin, it starts there instead, with `git switch --detach origin/task/<N>-<slug>`. It writes the cases, `FX cases lint` clean, commits with the `Factory-Role: case-writer` trailer and pushes with `git push origin HEAD:refs/heads/task/<N>-<slug>`. The implementer creates its own `task/<N>-<slug>` from the remote branch and continues there.

**PR # → clear a cases reason** (when `fx next <PR>` says `cases`).
1. `FX cases check <PR>` — it opens any "Case protection:" thread that the read-only `fx next` only reported.
2. Per reason: **case protection** → split the commit (case changes go in a `Factory-Role: case-writer` commit) or ask the owner for a waiver on that thread (address stage, step 5); **code changed but no test case did / missing or stale cases** → task mode above for the task the PR closes, but name the PR's head branch in the prompt as the branch to push to (for a wave or plan PR that is the integration branch): the case writer starts from it and pushes to it; **product repo unreadable / cannot be checked** → tell the owner, with the reason.
3. `FX next <PR>` and follow the stage it names.

Spec mode: pass the spec branch name (`spec/<slug>`) in the dispatch prompt so the case writer commits there.

The case writer does not write `automation` scripts; QA does. Never write cases yourself and never let the implementer change what a test case expects; if a case is wrong, the case writer fixes it.

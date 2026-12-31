---
name: factory
description: GitHub software factory on top of superpowers. Use when the user asks to publish a spec to GitHub, turn specs or plans into tasks/issues, prioritize work, find what can run in parallel or what is blocked, build the next tasks, open a PR for tasks, review a PR, run QA, address review comments, merge, or update the project board.
---

# Software Factory

GitHub is the system of record. `fx` does every GitHub read/write; you run one command and relay its short output. Never compose issue bodies, PR bodies, review payloads, board moves or task reports by hand.

`FX = python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx` (write the full path in each command; shell state does not persist).

## Pipeline — read the stage file, then follow it

| User says | Stage file to Read |
|---|---|
| implement / build / fix issue N (no `lane:` label yet) | read the issue (`gh issue view N`), pick a lane — **quick** (small, low-risk, no new interface), **standard** (a few files or 1–3 tasks), **full** (new subsystem, or it touches user data, schema/migrations, auth/security, money) — then `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx intake N --lane <lane> --why "<one line>"`, relay its line and carry on without waiting. quick → build stage on N itself (intake wrote its one-task sidecar `docs/factory/issue-plans/issue-N.fx.json`; commit it in that PR); standard → write the issue's `## Spec` section (spec stage) then tasks stage with `--issue N`; full → spec stage as today |
| first use in a repo / connect a board | `${CLAUDE_PLUGIN_ROOT}/skills/setup/SKILL.md` |
| set up QA / test environments | `${CLAUDE_PLUGIN_ROOT}/skills/qa-setup/SKILL.md` |
| publish / add the spec to GitHub | `${CLAUDE_PLUGIN_ROOT}/skills/spec/SKILL.md` |
| turn spec into tasks / plan / issues | `${CLAUDE_PLUGIN_ROOT}/skills/tasks/SKILL.md` |
| build / implement / next tasks [--mode per_task\|wave\|plan] | `${CLAUDE_PLUGIN_ROOT}/skills/build/SKILL.md` |
| open a PR for task(s) | `${CLAUDE_PLUGIN_ROOT}/skills/pr/SKILL.md` |
| review a PR | `${CLAUDE_PLUGIN_ROOT}/skills/review/SKILL.md` |
| QA / test a PR | `${CLAUDE_PLUGIN_ROOT}/skills/qa/SKILL.md` |
| fix / address review or QA comments | `${CLAUDE_PLUGIN_ROOT}/skills/address/SKILL.md` |
| write use cases / test cases for a spec or task | `${CLAUDE_PLUGIN_ROOT}/skills/cases/SKILL.md` |
| backfill the catalog for an existing app | `${CLAUDE_PLUGIN_ROOT}/skills/cases-backfill/SKILL.md` |
| merge | `${CLAUDE_PLUGIN_ROOT}/skills/merge/SKILL.md` |
| status / board / what's next | `${CLAUDE_PLUGIN_ROOT}/skills/status/SKILL.md` |
| what's next for a PR | run `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx next <PR>` — ask-owner → send the owner ONE message (fx's budget line, what is left, your recommendation) and stop; name what one more round costs; only after their yes run `fx intake N --extend --owner --why "<their answer>"` (one more round of each kind), never on your own (if the reason names the commit limit, relay its advice to squash or split and stop without extending) · review → review stage · address → address stage · verify → review stage with lens `verify` on the commits since the review · qa → qa stage · qa-carry → run `scripts/fx qa-carry <PR>` (qa stage, no agents) · cases → cases stage, "PR #" mode · fix-ci / resolve-conflicts → if the reason names `--undo`, run `fx ready-pr <PR> --undo` first; fix on the branch with superpowers:systematic-debugging, then `fx next` · ready-pr → run `fx ready-pr <PR>`, then `fx next` again in about 2 minutes · wait → wait, then `fx next` · merge → merge stage · done → nothing |
| version / which version is installed | `${CLAUDE_PLUGIN_ROOT}/skills/version/SKILL.md` |

Lifecycle per task: Backlog → Ready → In Progress → In Review → QA → Done. fx moves board cards itself after every step (`fx sync` fixes any drift).
With `delivery.mode` set to `wave` or `plan`, the build stage checks each task locally and opens one PR from the integration branch.

## Hard rules

- **Lanes:** follow the lane `fx next` names — never add reviewers, stages or QA groups beyond it, and never pick a lane lower than the work's risk. A lane only goes up; only the owner lowers it (`fx intake N --lane L --owner`). When `fx next` says `cases` on a quick-lane PR, the change needs a test case: run `fx intake N --lane standard` first, then the cases stage.
- Merge PRs only through `fx merge`. An eligible task may land without a PR through `fx land` when `land.enabled` is on and the owner approves that landing. A hook blocks `gh pr merge`, merge API calls and pushes to the default branch. The gate needs a fresh review, zero open threads, QA passed on the latest commit, and green checks. A draft goes through `ready-pr` before merge.
- QA runs only when `fx next` says `qa` — once per PR, after the last review fix (a QA failure fix re-runs only the failed groups + one smoke e2e in a repo without a qa-map). When `fx next` says `qa-carry`, run `scripts/fx qa-carry <PR>` and dispatch no QA agents. In a repo with `.factory/qa-map.json`, the QA scope is the radius `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx qa-scope <PR>` prints (tests, groups, `scope#` id); the QA results carry that id as `"scope"`, and after a fix QA re-runs the failed checks + the radius over the delta since the last QA pass, as `fx next` says.
- Resolve a review thread only with `fx reply <pr> <thread> --fixed <sha>` after the fix is pushed, or `--ignore "<reason>"` after the owner waived that specific thread in chat (a permission prompt confirms it). Never resolve a thread you disagree with — report it and let the owner decide.
- Test-case steps and expected results change only in commits with the `Factory-Role: case-writer` trailer (the gate opens a "Case protection:" thread otherwise); the same goes for a case's `id`, `verifies`, `platform`, `status` and `known-failing`, and for setting `automation: none`. Only an owner waiver (`fx reply --ignore`) clears such a thread.
- The `Factory-Role: case-writer` trailer and the `<!-- fx:nbc -->` marker are honour-system controls (all agents commit under one identity), backed up by the judge and reviewers. A trailer commit that also touches product code is flagged with a "Case protection:" thread.
- Dispatch every task or QA job with the agent and model `fx route` prints. Never pick a bigger model "to be safe"; on failure run `fx outcome … --result fail`, which escalates one step (unless the owner pinned the model).
- Every delegated run goes through `fx brief` → `fx run` → one background `fx wait`; stop runs only with `fx kill`; `fx wait` wakes you at 30 minutes (exit 7: check-in line, then one `fx wait` again with all names still running — same on exit 8, after reading every digest line fx printed; exit 9 `incomplete`: read the final message, review the tree, then one continuation run on the same tree (a new brief needs `--output <report path>`, or fx can't check the report)). Never read `events.jsonl` or `result.json` directly — `fx wait`/`fx runs` print what you need.
- Before your final reply, stop every background task you started yourself — shell jobs, watches, monitors, `until`-loops, leftover `fx wait` calls (Claude Code: `TaskStop` on each task id; `fx kill` does not reach them) — then stop your delegated runs still alive: `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx runs --task <N>`, `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx kill <names>`.
- Never wait on another issue inside an agent: reply `WAITING-ON #N | PR #P | <steps left>` and end; the orchestrator keeps the task claimed, notes the wait on the task (`fx report <task> note`), and resumes the agent with one message when #N merges.
- The orchestrator stops a task's background agent (Claude Code: `TaskStop` on its task id) and its leftover delegated runs after `fx merge` of that task's PR and whenever it replaces that agent (`fx runs --task <N>`, then `fx kill <names>`).
- The agent that checks work (reviewer, QA) is never the agent that wrote it.
- Every task commit ends with `Refs #<issue>`; every PR body comes from `fx pr`; every task's GitHub issue gets its report through `fx report`.
- On any failing test, build, QA or CI check, use superpowers:systematic-debugging before changing code. Two failed attempts at the same model → `fx outcome` decides; at the top model, stop and report.

## Token discipline

- **Owner messages only at four points:** PR opened, ask-owner or a decision needed, ready to merge, done. Never relay intermediate steps ("review started", "commit running"); the issue's status comment shows progress.
- **Fresh after each merge:** hand the next task to a fresh session where the host supports it (Claude desktop's session start), else compact first. The next session needs only the issue number; the status comment holds the state.
- Delegated agents return one line plus a file path.
- Relay `fx` output as-is or summarized; don't re-fetch what it already printed.
- Give subagents issue numbers and file paths, not pasted content; they read what they need.
- Large outputs (diffs, findings, QA results, task reports) go to files in the scratchpad; pass the path.

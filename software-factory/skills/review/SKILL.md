---
name: review
description: Debate code review of a PR — independent reviewers, an Opus judge, findings posted as resolvable PR threads.
disable-model-invocation: true
argument-hint: "<pr#>"
allowed-tools: Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx *) Bash(gh pr diff *) Bash(gh pr view *)
---

PR = `$ARGUMENTS`. Scratch dir = your scratchpad. Run `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx next <PR>` first: if it says `ask-owner`, start no reviewer — send the owner its line, what one more round costs and your recommendation, and wait.

1. Save context to files (never paste them into prompts):
   - `gh pr diff <PR> > <scratch>/pr<PR>.diff`
   - `gh pr view <PR> --json title,body,files > <scratch>/pr<PR>.json` (body lists the `Closes #N` tasks)
   Count changed lines from the diff (`+`/`-` lines).
2. Round 1 — independent reviews, **in one message, in parallel**, `software-factory:reviewer` agents. Take the fan-out from the `fx next` line (`python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx next <PR>`):
   - `lane quick: 1 reviewer (lens all); judge only on major+` → one reviewer, lens `all`; skip round 2 unless it reports a major or critical finding.
   - `lane standard: 1 reviewer (lens all)` → one reviewer, lens `all`. `lane standard: 2 reviewers (correctness, risk) + judge` → two reviewers, lens `correctness` and lens `risk`.
   - `lane full: debate pair + judge`, or no lane in the line → two reviewers, lens `correctness` and lens `risk` (the fleet's debate pair when it is in use).
   Prompt: `Lens: <lens>. PR #<PR> in <owner/repo>. Diff: <path>. PR meta: <path>. Write findings JSON to <scratch>/pr<PR>-<lens>.json.`
3. Round 2 — debate: one `software-factory:judge` agent.
   Prompt: `PR #<PR>. Diff: <path>. Reviewer findings: <paths>. Write final findings to <scratch>/pr<PR>-final.json.`
   The judge checks every finding against the code, drops false positives and duplicates, and settles severity. For a finding it marks `disputed`, send that one finding back to the reviewer that raised it (SendMessage) with the judge's objection, then give the judge the rebuttal. One rebuttal round, max.
4. `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx review-post <PR> <scratch>/pr<PR>-final.json`
   Each critical/major/minor finding becomes its own PR thread (inline when the line is in the diff, file-level otherwise); nits go in the review summary only. Every thread must be resolved before merge.
   fx also adds the review to each linked task report and moves the cards (In Review while threads are open, QA once clear).
   Exit 2 (`fx error: <file>: <field> …`) means the findings file has a bad shape and nothing was posted: have the judge fix that field and re-run.
   Exit 1 from `fx review-post` means some findings could not be posted as threads: re-run it once (it skips threads that already exist); if it still fails, tell the owner and list those findings.
5. Reply with fx's one-line result and the top findings (severity + title). Then `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx next <PR>` — relay the stage and reason it names.

**Fleet lanes** (the debate pair runs only when `fx next` asks for two reviewers; when the owner's fleet is in use — asked for in chat, or `.factory/fleet.json` exists): lane from `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx route --fleet --for review [--not <implementer>]` → `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx brief <task> --role review --pr <PR> --lens <lens> --cd <PR checkout>` → `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx run <name> --via <via> --brief <brief path> --cd <PR checkout> --for review <lane flags>` (`--model`, and `--effort` or `--variant`, from the route line — no `--read-only`: the reviewer must write the findings JSON, its brief forbids other edits) → one background `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx wait <names…>` (in Claude Code, `run_in_background: true`; no polling). Exit 3, 4 or 5 (endpoint, timeout, limit): if the digest says NOT killed, stop and tell the owner (do not reroute onto a live tree); else `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx route --fallback <via> …`, re-dispatch, tell the owner in one line. Exit 9 (incomplete — missing or stale briefed output): if the digest says NOT killed, stop and tell the owner; else read the final message, review the tree, then run one continuation on the same tree (a new brief needs `--output <report path>`, or fx can't check the report). Pass `--auto` to `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx wait` only in an unattended session (headless run, routine, `/loop`, or the owner said so). Exit 7 or 8 → read EVERY digest line `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx wait` printed first: siblings that ended in the same poll may be stalled, timed out, hit their limit or ended incomplete (exit 3, 4, 5 or 9 — handle each by the rule above; a NOT killed digest means stop and tell the owner). Exit 8 → show fx's output to the owner, ask kill or keep; kill → `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx kill <name>`, keep any useful work in its tree, then reroute; keep → no reroute. Then run ONE `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx wait` again with all names still running. Exit 7 → tell the owner the check-in line (attended); unattended: `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx runs <name>`, and if files are no longer changing, `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx kill <name>`, then the same one `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx wait` with all names still running. Claude Agent-tool subagents (steps 2–3, the default) are unchanged; the harness already supervises them. When the host has a terminal panel the owner can see, open `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx watch <names…>` there for the owner and never read its output yourself; otherwise mention the watch command once in the PR-opened message.

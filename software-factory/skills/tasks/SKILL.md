---
name: tasks
description: Turn a published spec into a superpowers plan and GitHub task issues with priority, dependencies and parallel waves.
disable-model-invocation: true
argument-hint: "[spec issue # or spec path]"
allowed-tools: Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx *) Bash(git add *) Bash(git commit *) Bash(git push *) Bash(gh issue view *)
---

**Standard lane** (issue has `lane:standard`): no plan file and no docs PR. Put the manifest block (shape below, 1–3 tasks) at the end of the issue's `## Spec` section, then run `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx tasks --issue N`; it writes `docs/factory/issue-plans/issue-N.md` + `.fx.json` — commit both in the first task's PR (no separate docs PR). Skip sections 1–2 below. **Quick lane:** no tasks — the issue is the task.

Input: `$ARGUMENTS` (spec issue number or path). Find the spec issue number from `<!-- fx:spec` if only a path is given (`gh issue list --label spec`).

## 1. Write the plan
Use superpowers:writing-plans with these factory additions (they override its defaults):
- Task headings stay `### Task N: <name>`.
- Append ONE manifest block at the end of the plan, exactly this shape:

````
```json fx-tasks
{"tasks": [
  {"id": "T1", "title": "DB schema for invoices", "priority": "P1", "size": "S", "kind": "migration",
   "depends_on": [], "files": ["src/db/schema.sql", "tests/db/test_schema.py"]},
  {"id": "T2", "title": "Invoice API", "priority": "P0", "size": "M", "kind": "backend",
   "depends_on": ["T1"], "files": ["src/api/invoices.py", "tests/api/test_invoices.py"]},
  {"id": "T3", "title": "Invoice list screen", "priority": "P1", "size": "M", "kind": "ui",
   "agent": "frontend-dev", "depends_on": ["T2"], "files": ["app/invoices/list.tsx"]}
]}
```
````
- `id` = `T` + the task number. `depends_on` only for real blockers (needs another task's interface, schema or files) — over-linking kills parallelism.
- `files` = every file the task creates or modifies; fx uses overlaps to decide what can run in parallel.
- Priority: P0 = critical path / unblocks most work or core user value; P1 = required for the feature; P2 = normal; P3 = polish. fx raises a blocker to the priority of what it blocks.
- Size: S ≤ 1h, M ≤ half day, L = split it.
- `kind` (drives the default model — the cheapest that does this kind of work right): `copy`, `config`, `docs`, `rename`, `chore` → Haiku; `feature`, `backend`, `ui`, `test`, `refactor`, `migration`, `infra`, `bugfix` → Sonnet; `payment`, `security`, `auth` → Opus. Pick the kind honestly; it is the main cost lever.
- `agent` / `model` only when the spec or the user names them (e.g. a frontend-design agent for a UI task). A manifest `model` pins it: fx won't auto-escalate. The owner can change both later with the `agent:` / `model:` labels on the issue (or board).
- Every manifest task gets a `"verifies": ["UC-12.AC1", …]` list naming the merged acceptance criteria it implements (fx rejects criteria that are missing or not merged in the product repo). A task with no behavior change may leave it empty.
- Skip writing-plans' execution-method question: the factory build stage executes.

## 2. Publish
`python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx tasks <plan.md> --spec <N>`
Split mode (`fx setup --platform P --product-repo O/R`): the spec issue lives in the PRODUCT repo, so omit `--spec` (it links issue #N of the repo you run in, which would be an unrelated issue). Run `fx tasks <plan.md>` from the platform repo; pass `--spec` only when the spec issue is in that same repo.
fx creates the issues, labels (priority, wave:N, kind:, model:, parallel-ok / parallel-conflict), native blocked-by links, board cards in Backlog/Ready (if a board is set up), a Plan issue with the wave table as a sub-issue of the spec, and writes `(#issue)` into each task heading plus a `.fx.json` sidecar. Re-running is safe and updates instead of duplicating.

## 3. Commit, open the docs PR, report
1. Single repo: commit the plan and its `.fx.json` on the spec branch, push. Split mode: commit them on a `plan/<slug>` branch in the platform repo (the spec branch is in the product repo), push.
2. Write a 2–3 bullet summary to a scratch file, then `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx pr --refs <spec#> <plan#> --title "docs: <feature> spec & plan" --summary-file <file>`. This PR is where the owner comments on the spec/plan; docs-only PRs need no factory review, but open threads still block merging.
3. Reply with fx's summary as a short table (wave · issue · priority · parallel/sequential · blocked by) and the docs PR link. Building starts once the docs PR is merged (`fx merge`), so task branches contain the plan.

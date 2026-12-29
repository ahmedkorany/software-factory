---
name: cases-backfill
description: Build the use-case and test-case catalog for an existing app, area by area, with a drift check against PRD/ARD/specs and an owner-approved cost estimate.
disable-model-invocation: true
argument-hint: "[area] [--verify]"
allowed-tools: Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx *) Bash(git add *) Bash(git commit *) Bash(git push *) Bash(git switch *)
---

FX = `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx`. Work in the product repo checkout. No step spends tokens before the owner approves its estimate.

1. **Inventory.** `FX cost estimate --inventory` → show the line, ask approval. Then dispatch an Agent on `haiku` to read file trees and entry points of every repo in `.factory/config.json` (`platform_repos`) and write `use-cases/INVENTORY.md` with the columns `area | sources | use cases | status` (`sources` = `owner/repo:path-prefix, …`, `status` = `todo`), plus a list of every PRD/ARD/spec found. Ask the owner which areas go first and any extra document paths.
2. **Estimate.** `FX cost estimate <areas…> [--verify]` → show the table, ask: approve all / selected areas / cancel.
3. **Per approved area** (independent areas in parallel, one message): dispatch `software-factory:case-writer` mode `backfill` with the area row, the documents, and a scratch path for its drift items. After each batch run `FX cost record <area> <tokens> [--done]`; exit 1 prints `BRAKE` (actual above 150% of the estimate) — stop and ask the owner before continuing.
4. **Drift check.** Write `use-cases/DRIFT.md` from the case writer's items as a table `| id | area | kind | document says | code does | decision |` (`kind`: requirement / architecture / platform-mismatch). Ask the owner per area, in one batch, for each item: **update the documents** (use case = current behavior; correct the doc in the same PR), **fix the implementation** (use case = documented behavior; open a `bug` issue per platform — `refactor` for architecture — and have the case writer set the test case `known-failing: "#<issue>"`, quoted, e.g. `known-failing: "#45"`), or **decide later** (use case stays `draft` with the question; decision cell `later`).
5. **Test cases** per platform repo: dispatch `case-writer` mode `test-cases` (`automation: none`, `status: draft`) for each platform. With `--verify`, run QA agents once against a running build and fix cases that do not match.
6. **PRs.** `FX cases lint` clean; one product-repo PR per area (use cases + `DRIFT.md` + `INVENTORY.md` status `drafted`) and one PR per platform repo, opened with `FX pr … --no-behavior-change "catalog backfill"`. The owner or QA lead answers the questions and approves; merging marks cases `active` (the case writer flips `status` in the approval PR, with the trailer).

Drafts never count for the gate. If backfill finds no documents, say "as built" in the PR and keep every disagreement between platforms as a question.

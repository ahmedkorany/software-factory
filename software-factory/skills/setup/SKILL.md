---
name: setup
description: One-time factory setup for the current GitHub repo — labels, merge protection, and optionally the project board lanes.
disable-model-invocation: true
argument-hint: "[--board <project number> [--owner <org or user>]]"
allowed-tools: Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx *) Bash(gh auth status*)
---

1. `gh auth status` — if not logged in, ask the user to run `gh auth login` and stop. For a board the token also needs the `project` scope: if board setup reports a scope error, ask the user to run `gh auth refresh -s project`.
2. `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx setup` (pass `--no-gate-check`, `--require-pr` or `--protect` only if the user asked). Make the `land.enabled` choice in step 7 before applying protection. If the owner enables it, run setup once the setting takes effect.
   - Labels: spec, plan, task, P0–P3, wave:N, kind:/model:/agent:, parallel-ok/-conflict, in-progress, blocked, needs-owner, model-pinned, factory.
   - Default branch protection: conversation resolution required, admins included, required check `factory/review-gate`, no force pushes or deletions. Rules the branch already has are kept; fx prints what it added.
   - Marker: writes `.factory/config.json` when there is none. Commit it: the plugin's guards act only in repos that have it, so without the commit they stay off in fresh clones.
3. Board (if the user gave a GitHub Project number, or asks for one): `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx board-setup --project <N> [--owner <login>]`
   - Adds a "Factory Lane" field with Backlog · Ready · In Progress · In Review · QA · Done and places every task card. The project's own Status field is never changed (unless it already has exactly these lanes, then it is used). `--use-status` replaces Status options, and only on an empty project.
   - Writes `.factory/config.json` — commit it.
   - Tell the user, in one line, to set the board view's "Group by" to Factory Lane. Manual drags and project workflows are corrected on the next sync, so nothing needs turning off.
4. If the repo has no `qa` section in `.factory/config.json`, offer the qa-setup stage.
5. Relay fx's output lines. If protection was NOT applied, give fx's reason in one line (GitHub Free + private repo, current rules unreadable, or a rule shared with other branches) and add: the plugin hook still blocks Claude from merging, but humans could merge in the GitHub UI. If fx lists settings changed by GitHub, show the whole list: the user must set them back by hand. Never write branch protection yourself.
6. Ask: is this app split per platform repo (default) or a single repo? Which repo is the product repo (the repo holding `specs/` and `use-cases/`; a single-repo app: this repo)? Which platform is this repo (`ios|android|web|backend`)? Run `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx setup --platform <p> --product-repo <owner/repo>`; in the product repo run `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx setup --platform-repos <owner/repo> …` listing the platform repos. Commit `.factory/config.json`. Until this is done the catalog is not enforced in this repo.
7. Settings and workflow suggestions: run `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx settings suggest` and relay its lines. Ask the owner one question per item below with a recommended answer each, then for any setting to save ask "this project or all your projects?" and run `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx settings set <key> <json> [--global]`:
   - `ci.draft_until_qa_pass`: should fx open drafts until QA passes? Recommend on for a private repo whose CI takes a long time, off otherwise.
   - `docs.paths`: if `suggest` lists markdown folders outside `docs/`, ask which count as docs vs product (recommended: keep `["docs/**"]` unless those folders are pure documentation).
   - `land.enabled`: should eligible tasks be able to land without a PR with your approval? Recommend off. Required PR reviews, checks, signatures, deployments, push restrictions, branch locks, conversation resolution and restrictive rulesets make `fx land` refuse. Setup's protection requires conversation resolution even with `--no-gate-check`.
   - `github.user`: ask which `gh` account `fx` should use (recommended: the account `suggest` names if any, otherwise leave unset to use the active `gh` account).
   - Workflow edits: if `suggest` flags `.github/workflows/` changes (missing `ready_for_review`, missing draft guard, or unfiltered `push`), show the proposed diff to the owner first; apply only approved edits and include them in the same PR as `.factory/config.json`.
   Merge required `ready_for_review` edits together with the project setting. For a global preference, merge the workflow edits before enabling it.
   Commit `.factory/config.json` together with any approved workflow edits (project settings other than `github.user` take effect only once merged).

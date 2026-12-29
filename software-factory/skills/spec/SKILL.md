---
name: spec
description: Publish a superpowers spec to GitHub as a spec issue.
disable-model-invocation: true
argument-hint: "[path to spec .md]"
allowed-tools: Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx *) Bash(git add *) Bash(git commit *) Bash(git push *) Bash(git switch *) Bash(git checkout -b *) Bash(gh issue view *) Bash(gh issue edit *)
---

**Lane first** (`lane:` label on the feature issue): **quick** → skip this stage. **standard** → no spec file, no docs PR: write a short `## Spec` section (goal, approach, files, tests, then the fx-tasks manifest) into the issue body with `gh issue edit N --body-file <file>` — the one body you write by hand — and go to the tasks stage with `--issue N`. **full** (or no lane) → as below.

Input: `$ARGUMENTS`, or the newest file in `docs/superpowers/specs/`. No spec yet → run superpowers:brainstorming first; it writes the spec.

1. If the repo has no `spec` label yet, follow the setup stage first.
2. If on the default branch, `git switch -c spec/<slug>` (slug from the spec file name). Commit the spec, push the branch. Never push to the default branch.
2b. In the product repo, run the cases stage on the spec path (case writer adds use cases in this same PR); the spec issue lists the affected UC- IDs. If the spec touches an area with no use cases, run the cases-backfill stage for just that area first.
3. `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx spec <path>` — creates the issue (or refreshes it on re-run; the issue mirrors the file). When the spec came from a feature issue, add `--from <issue#>` so the spec hangs under it as a sub-issue.
4. Reply with the issue number and link, nothing more. Next step offered: "turn it into tasks".

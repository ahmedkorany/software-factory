---
name: pr
description: Open a PR for one or more task issues with the factory PR format.
disable-model-invocation: true
argument-hint: "<issue#> [issue# …]"
allowed-tools: Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx *) Bash(git push *) Bash(git log *)
---

1. Be on the task branch with everything pushed (`git push -u origin HEAD`).
   For wave or plan delivery, use the pushed integration branch and give `fx pr` every integrated issue in that branch.
2. Write the summary (≤5 bullets: what changed, how it was tested, anything the reviewer should look at) to a scratch file. Base it on `git log --oneline origin/<default>..HEAD`, not on re-reading the code.
3. `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx pr $ARGUMENTS --summary-file <file>`
   The body gets `Closes #N — Tn title (priority, wave)` per task, links to the spec and plan issues, and the merge policy. GitHub links the PR to each issue and closes them on merge.
   With `ci.draft_until_qa_pass` on, fx opens a draft. Pass `--draft` or `--ready` only if the owner asked. Relay fx's note if GitHub refuses drafts.
   For a PR that changes no behavior (rename, config, docs-in-code) add `--no-behavior-change "<reason>"`; the judge checks the claim. Otherwise the PR must carry its test cases.
4. Reply with the PR link, then run the review stage unless the user said not to.

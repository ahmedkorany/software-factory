# Software Factory

Turns superpowers into a GitHub-driven software factory: specs and tasks live as GitHub issues with priority, dependencies and parallel waves; each task is built by the cheapest agent and model that can do it; PRs close their tasks; debate code reviews and automated QA are posted to the PR; a GitHub Project board and a living task report on each issue stay up to date by themselves; and nothing merges until review and QA are clear.

---

## 🧭 The flow

| Step | You say | What happens | Board lane |
|---|---|---|---|
| 0 | "set up the factory" (once per repo) | Labels, branch protection, board lanes, QA targets | — |
| 1 | brainstorm a feature | superpowers writes the spec | — |
| 2 | "publish the spec" | Spec issue (mirrors the file) | — |
| 3 | "turn the spec into tasks" | One issue per task: priority, `wave:N`, *blocked by* links, parallel flags, `kind:` and `model:`; Plan issue with the wave table; docs PR | Backlog / Ready |
| 4 | "build the next tasks" | Top file-disjoint batch → one agent per task with its routed model, in parallel worktrees, TDD; task report starts | In Progress |
| 5 | (automatic) | PR per task: `Closes #N — Tn title (priority, wave)` | In Review |
| 6 | (automatic) | Debate review → every finding is a resolvable PR thread | In Review |
| 7 | (automatic) | Independent QA agents: acceptance, e2e, Arabic/English visual, payment, device builds → QA report + `factory/qa` status | QA |
| 8 | "address the comments" | Fix → "Fixed in <sha>" → resolve; waivers need your click; then `fx next` names the next stage | In Review → QA |
| 9 | "merge #77" | Gate → merge → reports closed → next batch | Done |

*QA runs once, after the last review fix (`fx next`).*

*Slash commands: `/software-factory:setup`, `qa-setup`, `spec`, `cases`, `cases-backfill`, `tasks`, `build`, `pr`, `review`, `qa`, `address`, `merge`, `status`, `version`. Plain language works too.*

---

## 🛣️ Lanes — process sized to the work

- **`fx intake N --lane quick|standard|full --why "…"`** picks the lane at the start; the label `lane:<name>` is the source of truth and the owner corrects it any time (`--owner` to lower it).
- **quick:** no spec, no tasks; 1 reviewer (judge only on major+); QA = test suite + 1 smoke e2e.
- **standard:** a `## Spec` section in the issue (no docs PR, no plan file), `fx tasks --issue N` for 1–3 tasks; review by diff size; QA once on the groups that apply.
- **full:** today's pipeline — spec, plan, debate review + judge, all QA groups.
- **Risk ratchet:** `.factory/risk.json` (read from `origin/<default>` when merged there, else the main checkout) lists areas that always need full; `fx pr` / `fx review-post` raise the lane when the real diff hits one, and `fx next` reports it.

```json
{"areas": {
  "user-data": {"paths": ["meetings/**"], "patterns": ["shutil\\.move", "os\\.remove"]},
  "schema":    {"paths": ["**/migrations/**"]},
  "auth":      {"paths": ["**/auth*"]},
  "money":     {"paths": ["**/billing/**"]}
}}
```

- **A PR's lane** is the highest lane of the issues it closes (raised by `risk.json`); it sets review depth only — the merge gate is the same in every lane.
- **Budget:** hours and review / fix / QA rounds per lane (`.factory/config.json` → `lanes`); `fx next` says `ask-owner` **before** a review or QA round past the budget, and when the time is up. The work stops until the owner answers; `fx intake N --extend --owner --why "<their answer>"` then adds one round of each and restarts the clock. Rounds are counted per issue, so a second PR for the same issue uses the same budget; posting the same results file again on the same commit is not a new round.
- **One status comment** per issue, edited in place: lane, stage, budget used, last event, PRs.

| Lane | Time | Review | Fix | QA |
|---|---|---|---|---|
| quick | 1h | 2 | 2 | 2 |
| standard | 3h | 2 | 2 | 2 |
| full | 8h | 2 | 2 | 2 |

*Default budgets: one review + the check of its fixes, one QA + one re-run of what failed. A round is one `fx review-post`, one `fx qa-post` or one round of fixes.*

---

## 🗂️ Board lanes

- **Computed, not dragged:** `fx sync` places each task card from facts — closed → Done; open PR with review open → In Review; review clear → QA; claimed → In Progress; blockers closed → Ready; else Backlog. A task whose blockers cannot be read is never moved to Ready on a guess.
- **Factory issues only:** `fx sync` (and `board-setup`) places only issues the factory owns: its sidecar tasks, the spec, plan and feature (parent) issue named by `fx spec --from`, and any issue labelled `factory` (open ones plus those closed in the last 14 days, newest 200). Other issues are never placed or moved, even if already on the board. Add the `factory` label by hand to opt an issue in, or name it: `fx sync N…`, `fx claim N` and similar steps act on the issues you name; they follow the same lane rules (claimed → In Progress, closed → Done, else Ready).
- **Parent issues:** an issue labelled `factory` that has GitHub sub-issues follows them when no sidecar names it (a sidecar's tasks, spec, plan and parent keep following their tasks): In Progress once any of them starts, Done when all are done. Its own open PR or claim decides first. fx moves the card only; closing the parent stays with you.
- **Spec, plan and feature issue follow their tasks:** Ready (spec/plan) until a task starts → In Progress → Done when every task is closed. The feature issue is placed only once work starts and is never closed by fx.
- **Automatic:** every fx step that changes a task updates its card and the cards it unblocks.
- **Self-correcting:** sync compares each card's real lane on GitHub, so manual drags, project workflows and deleted cards are fixed on the next sync (`/software-factory:status` runs one).
- **Safe setup:** `fx board-setup --project <N>` adds a "Factory Lane" field and never changes your existing Status field. Needs `gh auth refresh -s project`.
- **Auto-close (opt-in):** with `"board": {"close_finished": true}` in `.factory/config.json`, `fx sync` closes a spec or plan issue once every one of its tasks is closed. A reopened spec or plan whose tasks are all closed is closed again on the next sync. Feature issues are the owner's and never close automatically.
- **Missed updates retry themselves:** a step that cannot reach the board prints `⚠️ board not updated: …` and saves the issue numbers in the machine-local, git-ignored `.factory/board-dirty.json`; the next `fx sync` retries them and clears the file.

*Set the board view's "Group by" to Factory Lane. `--use-status` uses Status instead, only on an empty project.*

| Command | What it does |
|---|---|
| `fx sync [N…]` | Correct every factory card's lane; with no numbers, every factory issue |
| `fx status [--max N]` | `sync`, then the next ready batches and the gate verdict for each open factory PR |
| `fx next <pr>` | The single next stage for the PR (review, address, qa, merge, …) with its reason. On a merged PR it says `merge` while the merge is not recorded on its issues: `fx merge <pr>` finishes that |
| `fx spec <path> --from N` | Publish or refresh a spec under the feature issue it came from, as its sub-issue |

*`fx sync` with no numbers also places the spec, plan and feature issue. fx never closes the feature issue.*

---

## 🤖 Agent and model per task

- **Set at plan time, visible on the issue:** `agent:` and `model:` labels; edit them on the issue or board before a batch starts.
- **Default = cheapest for the kind of work:** Haiku for copy/config/docs/chores, Sonnet for features/UI/backend/tests, Opus for payment/security/auth and the review judge.
- **One step up on failure:** `fx outcome --result fail` moves Haiku → Sonnet → Opus and retries; a `model-pinned` label (or a model named in the plan) stops that.
- **Learns from history:** if a kind's default model fails more than a third of its last attempts (3+), its default moves up. History lives in `.factory/routing.json`.
- **Checker ≠ writer:** review and QA never run as the agent that wrote the code.

---

## ▶️ Supervised runs

- **Every delegated run is supervised:** `fx brief` → `fx run` → one background `fx wait`; stop runs only with `fx kill`; `fx wait` wakes you at 30 min (exit 7 check-in). On exit 7 or 8, read every digest line fx printed (siblings may have ended stalled/timeout/limit/incomplete/NOT killed) and rerun `fx wait` once with all names still running. Never read `events.jsonl` or `result.json` directly — `fx wait`/`fx runs` print what you need.
- **Fleet lanes:** `fx route --fleet --for build|review|qa [--not VIA[:MODEL]]` picks the first eligible lane; a run that stalls (exit 3), times out (exit 4) or hits its usage limit (exit 5) → `fx route --fallback <via> …` for the next lane. A run that ends `incomplete` (exit 9, missing or stale briefed output) is partial work: read the final message, review the tree, then run one continuation on the same tree (a new brief needs `--output <report path>`, or fx can't check the report).
- **Run guard hook:** in factory repos, a second PreToolUse Bash/Monitor hook blocks raw `pkill`/`killall`, hand wait loops on `result.json`/`.exited`, direct `relay.mjs` starts and `events.jsonl` dumps — the deny reason names the `fx` replacement; a `# fx:allow-raw` comment lets a command through (logged).

| Command | What it does |
|---|---|
| `fx brief <issue> --role build\|review\|qa\|address [--pr <PR>] [--lens <lens>] [--out <file>] [--cd <dir>]` | Write a reference-only brief (repo, issue, plan task, branch, report contract) and print its path — no issue body or diff pasted. `--cd <dir>` puts every output the delegate writes (findings, reports, QA results, the saved diff) under `<dir>/.factory/runs/briefs/`, so sandboxed Muse/Codex runs can write them; the brief file itself stays in the shared runs dir. Build/address/qa briefs carry gates (run the repo's check list); review briefs carry a checks rule instead (review by reading the diff, never run the repo's test suite) |
| `fx run <name> --via muse\|codex\|grok\|opencode\|claude\|agy --brief <file> --cd <dir> [--model M] [--effort E \| --variant V] [--lane L] [--for build\|review\|qa] [--read-only] [--session ID] [--timeout 90m] [--stall 15m] [--progress D] [--settle D] [--ignore-limit] [--output PATH]…` | Pre-flight check (endpoint, binary, usage-limit cooldown), then spawn the delegate detached and return at once; the run is recorded in `.factory/runs/<name>/` (git-ignored, shared by worktrees). For `--via agy`, `--timeout` is passed as `--print-timeout` (with +60s watchdog grace on `--timeout`) so agy uses fx's limit instead of its 30m default, and `--session` is passed as `--conversation` (the ID is `conversationId` in the run's `result.json`) |
| `fx wait <name…> [--auto] [--check D]` | Block until every named run ends, one digest line per run — done (exit 0) · dead 2 · stalled 3 (for `--via agy` a growing `agy.log` counts as life; it can also grow in a run that hangs, which then ends at the no-file-change limit or `--timeout`) · timeout 4 (including `--via agy` runs cut off at their print limit) · limit 5 (the fleet skips that lane until the reset time the message names, else for `runs.limit_cooldown`, 60m; if you lifted the limit early, such as by buying credits, one `fx run … --ignore-limit` that finishes frees the lane) · killed 6 · check-in 7 (still running after `--check`, default 30m) · owner decision 8 (no file progress or settled outputs in attended mode; the no-file-change limit is `runs.progress`, 20m, or `runs.qa_progress`, 45m, for `--for qa` runs — longer than a full test suite that writes nothing until it ends; `--progress` overrides both; time the computer sleeps doesn't count, except for `--timeout` and `--check`) · incomplete 9 (completed run with a missing or stale briefed output — stops leftover processes and lists changed files; read the final message, review the tree, then one continuation run on the same tree (a new brief needs `--output <report path>`, or fx can't check the report)); doomed runs are killed by fx itself (`--auto` only in unattended sessions) |
| `fx runs [--all]` · `fx runs <name>` | One row per running or ended (last 24 h) run — age, state, endpoint, ⚠️ check after 30 min running; the detail view adds the last 5 events |
| `fx watch <name…> [--no-follow]` | Live human-readable view of run output for the owner — last 20 lines of each run's `events.jsonl` and `relay.log`, then follows until the runs end (read-only; Ctrl-C exits cleanly) |
| `fx kill <name…>` | Stop a run's whole process tree — TERM, then KILL; never matches by command text |
| `fx route --fleet --for build\|review\|qa [--not VIA[:MODEL]]` · `fx route --fallback <via> …` | First eligible fleet lane · the next lane after that one (skips lanes at their usage limit) |

*Fleet lanes are `.factory/fleet.json` per repo, or the built-in default; with no fleet, Claude Agent-tool subagents work exactly as before.*

---

## 🧾 Task reports on each issue

- **One living "Task report" comment,** edited in place: status, agent/model (and escalations), PR, commits, files changed vs planned (unplanned or untouched files flagged), tests, review (fixed/waived/open), QA results, timeline.
- **Agent writes only three things:** summary, decisions (with why), blockers. Everything else comes from GitHub.
- **New comments only when you must act:** 🚧 blocker comments and ❓ decisions that need you (labels `blocked`, `needs-owner`). Edits don't notify; new comments do.
- **Decisions flow downstream:** `fx context` gives each task the decisions recorded by the tasks it depended on.

---

## 🧪 QA

- **Before merge:** QA runs on the PR; the gate requires `factory/qa` success on the latest commit, so merged means tested.
- **Independent:** QA agents write acceptance tests from the spec's criteria, never from the implementer's tests.
- **Groups:** acceptance · e2e (Playwright / Maestro / API) · visual (Arabic RTL and English, small and large screens, screenshots inspected by the agent) · payment (subscriptions, restore, ads for free users) · device (Play internal sharing / TestFlight builds, tap-through steps listed as manual).
- **Targets:** `/software-factory:qa-setup` detects what can run and records it in `.factory/config.json`. Without targets, QA runs acceptance tests only and says so in the report.

*Manual checks are listed for a person but don't block merge unless `qa.manual_blocks` is true.*

---

## 🎯 Blast-radius QA

- **What it does:** QA runs only the tests and groups a PR's changes can reach. After a QA failure fix, it re-runs the failed checks + the radius of what changed since the last QA pass. A full run happens when the radius can't be proven and on the full lane.
- **Getting a map:** `/software-factory:qa-setup` runs `fx qa-map draft` (detects the runner — pytest, unittest, npm/yarn/pnpm, go — ignores root docs and `docs/**`, sends config, dependency, vendored and shared-helper files to every test, maps each source area's source files to the tests named after it plus every test that imports it through static imports (python, JS/TS with workspace packages and tsconfig `paths`, go; a JS import it can't resolve leaves the areas unmapped), lets each test file run itself, and lists what is left unmapped: full QA there), reviews the rules, adds a self-check test that fails when the map names a missing test, runs `fx qa-map check` (exit 1 on a missing or blank test, a bare class name plain pytest/unittest can't run, a rule with no tests, or an unusable runner; dead globs and unmapped files are warnings) and ships the map as its own PR. That PR gets full QA; the next laned PR gets a radius.
- **Learning the map from test runs (python):** `fx qa-map learn [--tests A B …] [--file PATH] [--shared 0.7] [--jobs 4] [--timeout 30m] [--dry-run]` runs the map's `runner` once per test class with a tracer on `PYTHONPATH` (a `sitecustomize.py` that every Python process the run starts loads, subprocesses included; `sys.monitoring` on 3.12+, `setprofile` before) and records which top-level `def`/`class` of each traced file ran. Traced files are the python files named in `paths` of rules with `patterns` (`--file` adds more); tests come from the python test files: every class with a `test_` method (own or inherited) unless all its bases are known and none reaches a `TestCase` and it isn't a `Test*` class — bases resolve through every python file, and an unknown base counts — plus module-level `test_*` functions for plain pytest. They are named the way the runner takes them (`path::Class` / `path::func` for plain pytest, `module.Class` for plain unittest, else the bare class). `--tests` adds names discovery can't find; it never replaces the discovered set. Same-named classes under a bare-name runner, or module-level test functions under a pytest runner that isn't plain, stop learn (exit 3) before anything runs. It rewrites the `^def (…)\b` / `^class (…)\b` / `^async def (…)\b` patterns of those rules: one rule per set of classes that ran the same definitions (groups carry over), `*` for a definition more than 70% of classes run, nothing (full QA) for one no class runs. Other patterns (module-level code and constants), path, `enclosing`, `always` and `ignore` rules are kept. A copy of a traced file with the same bytes counts as the file. A class made only of methods counts when a method runs; a class with attributes keeps its import hits (shared or unmapped). A definition name defined twice gets the classes of both. Any red class, timeout (the run's whole process group is killed) or run with no Python process, or a traced file that changed while learn ran, prints `fail:` and leaves the map alone (exit 1). A test file the runner can't load is named as `not traced` and left out when `full` is the runner without `{tests}`, since QA never runs it either; with another `full` it fails. It prints a summary per file (narrow / `*` / unmapped, defs that moved between them, defs no test runs) and the rules added, changed and removed. Re-run it when tests or functions change; ship the map as its own PR (full QA by design). **Limit:** a test that starts Python with a fresh environment (no `PYTHONPATH`) or with `-I`/`-E`/`-S` hides its calls, so a definition only it runs is under-mapped — keep `os.environ` in test subprocess envs.
- **The map:** `.factory/qa-map.json` in the project. It is read from `origin/<default>` first (like `risk.json`), so a PR can't shrink its own radius. Bad JSON, a bad regex or a wrong key type stops fx with exit 3. Keys:
  - `runner` (a command with `{tests}`, the only placeholder allowed: any other `{` or `}` in `runner` or `full` is exit 3), `full`, `always` (tests that run every time), `ignore` (globs that need no test)
  - `rules[]`: `name`, `paths` (globs), `patterns` (regexes on the hunk's function header and changed lines; anchor them, e.g. `^def (…)\b`, so a nested or indented def never matches), `tests`, `groups`, and `enclosing` (a regex with one capture group; the test name is taken from head lines only, the nearest matching line above the change, so editing a test class runs that class)
- **Coverage per changed line:** a line is covered when a pattern matches it or its enclosing function or class. A rule with only `paths` covers the whole file. `paths` plus `patterns` means the patterns apply only to those files.
- **When it widens to full:** any unmapped file or hunk (fx names the first: `unmapped: src/app.py@cmd_brief`), a file with no patch, an edit to the map itself, a rule with `"tests": ["*"]`, an `enclosing` name that is no class at head (a deleted or renamed test class), or one that other classes in the head file inherit from (a shared test base class).
- **`fx qa-scope <PR> [--json]`:** read-only. Prints mode (`lane` when there is no map, `full`, `radius`), the run command, groups, why (each rule and `file@function` that pulled tests in, once each, the first 10) and a `scope#<8 hex>` id. The diff base is the newest earlier PR commit with a `factory/qa` pass (`delta from <sha7>`); otherwise the whole PR. If a newer verdict failed, it adds `+ re-run the checks that failed on <sha7>`.
- **`fx next`:** the `qa` reason ends with the radius and `(fx qa-scope N)`. Without a map it is unchanged.
- **`fx qa-post`:** with a map, the results JSON needs `"scope": "scope#…"` matching the head's current radius; a missing or stale one, or results with no pass or fail check, posts nothing (exit 3). A radius whose rules name no groups dispatches the acceptance group, so the `run:` command always runs. The status gets ` · delta from <sha7>` and the report a `**Scope:**` line.
- **`fx gate` and `fx merge`:** a `delta from X` pass counts only if X is a PR commit, has its own QA pass, and is an ancestor of the next link. fx follows up to 20 links. Anything unreadable blocks.
- **Where a full run still happens:** the full lane, unmapped changes, `*` rules, and before a deploy with the project's own gate. There is no nightly run.
- **Release bumps:** a `*` rule on the version file makes every release PR a full run. To avoid that, map only the version line with `paths` + an anchored `patterns` rule (e.g. `^\s*"version"\s*:\s*"[^"]*"\s*,?\s*$`) to the tests that read the version; any other change to that file stays unmapped, so full.

*fx does not check which tests the agent ran; `scope` ties the results to the radius the agent was given.*

---

## 📚 Use cases & test cases

- **The flow:** spec → use cases written in the spec PR → tasks carry `verifies` (the use cases/cases they deliver) → the case writer commits test cases first → implementer builds to them → review → QA runs per test-case ID → gate.
- **Where files live:** use cases in the product repo (`use-cases/`); test cases in each platform repo (`qa/test-cases/`). A single-repo project keeps both in the same repo.
- **New stages:** `/software-factory:cases` (write or update the catalog for a spec or task) and `/software-factory:cases-backfill` (build the catalog for an existing app, area by area, with a drift check against PRD/ARD/specs; nothing spends tokens before you approve its estimate).
- **Setup records the layout:** `fx setup --platform P --product-repo owner/repo --platform-repos owner/repo …`.

| Command | What it does |
|---|---|
| `fx cases lint` / `check` | Validate catalog files / check a change against the rules |
| `fx cases coverage` / `history` / `index` | Coverage per use case, case history, generated index |
| `fx cases --for-task N` / `--for-pr N` | The cases a task or PR must satisfy |
| `fx cost estimate [areas…] [--inventory] [--verify]` | Token/cost estimate for backfill, shown before approval |
| `fx cost record <area> <tokens> [--done]` | Record actual spend to calibrate later estimates |
| `fx pr … --no-behavior-change "<reason>"` | Open a PR that changes code without changing behaviour (refactor, chore) |

*All of it runs through `fx`; Claude relays one short line.*

- **Gate rules:** blocked on malformed or duplicate cases; on `verifies` missing or pointing at an unmerged use case; on edits to protected case fields without the case-writer trailer; on code changes with no test case (unless `--no-behavior-change`); on a deleted or renamed use case or test case file (set `status: deprecated` instead); and without a QA result for every active case. A case marked `known-failing` is excepted. If the product repo cannot be read, the PR is blocked.
- **QA manual results:** `fx qa-post` refuses a `manual` check for a case that is automated (`automation` other than `none`); `fx review-post` refuses findings still marked `disputed`.
- **Opt-in:** enforcement starts only after `/software-factory:setup` records a platform. Repos set up under v0.2 keep v0.2 gate behaviour until then.

*Draft cases are ignored by the gate until they become active.*

---

## 🔒 What blocks a merge

- **On GitHub:** branch protection requires every conversation resolved and the `factory/review-gate` status, admins included.
- **In Claude Code, in factory repos:** a hook blocks `gh pr merge` (any form), REST/GraphQL merge and auto-merge, pushes to the default branch, and resolving, hiding or deleting review comments by hand. Waivers (`fx reply --ignore`) always ask you.
- **Your other repos are left alone.** Both hooks act only where `.factory/` holds one of fx's own files (`config.json`, `routing.json`, `risk.json`, `qa-map.json`, `cost.json`, `fleet.json` or `runs/`) — in the checkout, its main checkout, or the default branch as last fetched. A session opened on a factory repo stays guarded wherever it moves, and so does a command that moves into one (`cd`).
- **Waivers and settings changes are read like commands:** the guard asks when `fx reply --ignore` or a gate-loosening `fx settings set` would really run, also with its words in quotes, in a variable set in the same command, or in a script the same command writes and runs. Text that only mentions one asks nothing when the whole command is plain: a `git commit -m`, a `gh issue comment`, an `echo` or a `<<'EOF'` heredoc written to a `.md` or `.txt` file, next to commands that run nothing else. A `-m "$(cat <<'EOF' …)"` message with a quote, a backtick or a backslash as well as a bracket (`the owner's … (#140)`) still asks, because the Mac's old bash can read it differently; `git commit -F - <<'EOF'` takes the same text and asks nothing. In any other command (a variable, a loop, a script, another program) a mention still asks. When fx gets words the guard can't read (`fx $(cat file)`, a variable set outside the command), it asks; write them out to avoid the prompt. It does not see inside a script file that was already there.
- **When the target can't be checked** — from outside a factory repo, a merge aimed at another GitHub repo, a shell variable, a GraphQL ID, or a folder that doesn't exist yet — the merge guard asks you. If the check itself fails, both guards stay on.
- **Pushes:** the guard works out where a push would land, from the command and your local git settings. A bare `git push` (or `git push origin HEAD`) is blocked when it would land on the default branch and passes on a feature branch, also after a `git switch` in the same command. If that switch might not run (`[ … ] && git switch -c fix; git push`, or after a test that can fail), the push is blocked too: join the steps with `&&`, or name the branch (`git push -u origin fix`). When the branch can't be worked out (`git switch -`, `cd $DIR`), it is blocked and the message says to name the branch. `--all`, `--mirror` and the REST `repos/…/merges` call are always blocked.
- **Known limits:** the guard reads the command's text, so it does not see a branch name held in a variable (`git push origin $B`) or piped in through `xargs`, a git alias, a push inside a script file or in text piped into a shell, or other GitHub API writes to the default branch (such as moving the ref). Branch protection covers those. `pkill` in a session that has nothing to do with a factory repo is allowed, even though it could stop a factory run elsewhere.
- **Pending review recovery:** `fx reply` and `fx review-post` submit the authenticated account's pending review as `COMMENT` only when every draft comment matches an fx fix or owner-waiver reply (empty drafts are allowed). Recovery preserves the review body and prints the review id and hidden reply count. A draft containing other comments stops the command without writes and names the review and PR; submit or discard that draft manually before retrying. Other accounts' reviews are left alone. `reply` recovers before posting and again before resolving; a retry skips an identical published reply from that account. `review-post` recovers before deduplicating findings. Both commands attempt recovery once after a failed write and retain the write error with rerun guidance; `reply` also reports how many replies are visible. Recovery fails closed on unreadable review or comment lists, unknown ownership, or failed submission: no new reply, review, or thread resolution follows. After a GitHub 5xx, follow the error's guidance and rerun the same command.
- **The gate** requires a fresh factory review (commits after it must be cited fixes), zero open threads, QA passed on the latest commit, green checks, a PR marked ready, and no conflicts. Docs-only PRs skip review and QA.
- **Docs-only PRs:** `docs/**` (in any letter case) always counts; `docs.paths` adds prose files (`.md`, `.markdown`, `.rst`, `.adoc`) outside `docs/` unless they match `docs.never` (built-in agent, workflow, factory and case files, plus any project or global additions) or the PR hits `.factory/risk.json`. For renames, the old name must count as docs too.
- **Land without a PR.** With `land.enabled` on, `fx land N --check` previews an eligible docs or quick task and names the files that would conflict with the default branch. `fx land N` requires your approval each time and refuses when default-branch protection blocks direct pushes.
- **One PR per wave or plan.** Set `delivery.mode` to `wave` or `plan`, or pass `--mode` to build for one run. Each task passes local review and QA before it joins the combined PR.
- **Drafts until QA passes.** Turn on `ci.draft_until_qa_pass` to open draft PRs by default. Use `fx pr --draft` or `fx pr --ready` to override the setting for one PR. When `fx next` says `ready-pr`, run `fx ready-pr <PR>` and check again in about two minutes. With the setting on, the gate waits 90 seconds after the PR leaves draft. Each PR-triggered Actions workflow with a skipped check needs a run created at or after the ready event and completed with `success`, `skipped`, or `neutral`. If a workflow has no new run after ten minutes, the gate asks you to add `ready_for_review` to its triggers or push a commit. If CI fails after you mark the PR ready, run `fx ready-pr <PR> --undo` before pushing the fix.

*GitHub Free can't protect private repos; setup tells you. The Claude-side hook still works.*

---

## 💸 Token efficiency

- **Scripts do the GitHub work:** issues, PR bodies, reviews, QA reports, board moves and task reports are built by `fx`; Claude reads one line back.
- **Lazy instructions:** only the router's description sits in context; stage instructions load when used.
- **Cheapest capable model per job,** escalating only on a detectable failure.
- **Files, not pastes:** diffs, findings, QA results and reports move as files; subagents get issue numbers and paths.
- **No redundant board writes:** cards already in the right lane are skipped (one query reads them all).

---

## ⚙️ Settings

- **Nothing changes until you turn it on.** The built-in values keep one PR per task, no drafts and no landing without a PR.
- **Two levels:** `~/.config/software-factory/preferences.json` for all your projects, `.factory/config.json` for one. The project wins; the `docs.never` lists add up.
- **Setup suggests, you pick:** `/software-factory:setup` runs `fx settings suggest`, asks you, then writes the values.
- **A PR can't loosen its own gate:** project settings count once they are merged on the default branch. Only `github.user` is read from your main checkout.

| Key | Built-in | What it does |
|---|---|---|
| `ci.draft_until_qa_pass` | `false` | `fx pr` opens a draft; the expensive CI runs once, after review and QA |
| `delivery.mode` | `"per_task"` | `"wave"` or `"plan"`: one PR per wave or per plan |
| `docs.paths` | `["docs/**"]` | Files that count as docs. Outside `docs/`, only prose files |
| `docs.never` | agent, workflow, factory and case files | Files that never count as docs. You can add to the list, not shorten it |
| `land.enabled` | `false` | Allows `fx land`: a docs or quick change without a PR, with your yes each time |
| `qa.host_only_checks` | `[]` | Checks a sandbox can't run: `{"name", "run", "why", "paths"?}`. The orchestrator runs them |
| `github.user` | none | The signed-in `gh` account that fx uses for this project |

*Changing a `docs.*`, `land.*` or `qa.host_only_checks` value always asks you first.*

| Command | What it does |
|---|---|
| `fx settings` | Every value and where it comes from |
| `fx settings suggest` | Reads the repo and names settings that fit, each with its reason. It leaves alone workflows that opening or updating a PR doesn't start, and those that run only on drafts |
| `fx settings set <key> <json value> [--global]` | Checks and writes one value |
| `fx ready-pr <PR> [--undo]` | Marks a draft ready once review and QA are clear, or turns it back |
| `fx snapshot <PR> \| --task N --for review\|qa --dir D` | Saves all a sandboxed agent needs, so it never calls GitHub |
| `fx local-check N --review F --qa F` | Records a review and QA of a task's branch before there is a PR |
| `fx ready --mode wave\|plan` | The next tasks, with the branch they join |
| `fx land N [--check] [--skip-ci]` | Puts a docs or quick change on the default branch without a PR |

*To save the most minutes, turn on drafts, add a draft condition and `ready_for_review` to your heavy workflows (`fx settings suggest` names them), and use `wave` for plans with many small tasks.*

- **CI counts only when it really ran:** the gate reads the workflow runs of the PR's last commit, not just its check list. A run that failed before its first job blocks, a run still going waits, and a run that needs an approval says so.
- **Which GitHub account:** `GH_TOKEN` if it is set, then `github.user`, then the active `gh` account. When the active account can't see the repo, fx tries the board's owner and the repo's owner, if they are signed in here. For the board it takes only an account that can change it, and it says why it left an account out. The token goes only to `gh` and to fx's own `git` calls for the same host, never to a delegated run.
- **Which GitHub host:** a three-part `GH_REPO`, then `GH_HOST`, then the git remote. An ssh alias counts as the host it stands for (`ssh -G`). When the remotes are on different hosts, only github.com and the hosts `gh` is signed in to count; an exported token alone is not enough. On another host than github.com where `gh` is signed in, fx sets `GH_HOST` for its `gh` calls, so all of them go to the same server. With only an exported token for such a host, set `GH_HOST` yourself. When the remote is on github.com, fx names that host too, so `gh` signed in only to another host isn't asked instead.

---

## 📖 Skills reference

Run any stage as `/software-factory:<stage>` (or plain `/software-factory <stage>`; the router picks the stage). On Codex, OpenCode and agy the same skills are named `software-factory-<stage>`.

### 🏗️ One-time setup

| Skill | Use it to | Key command |
|---|---|---|
| `setup [--board N [--owner X]]` | Create labels, merge protection and (optionally) the board lanes for this repo | `fx setup`, `fx board-setup` |
| `qa-setup` | Detect what can be tested (web, API, Android, iOS), install the tools, record targets in `.factory/config.json`, add one smoke test per target, propose a first `.factory/qa-map.json` | `fx pr --refs` |

### 📝 Plan

| Skill | Use it to | Key command |
|---|---|---|
| `spec [path]` | Publish a superpowers spec as a spec issue (under its feature issue) | `fx spec <path> --from <feature #>` |
| `cases <spec \| task #>` | Write or update use cases and test cases before the code is built | `fx cases --for-task <N>` |
| `cases-backfill [area] [--verify]` | Build the catalog for an existing app, area by area, with a drift check against PRD/ARD/specs and an owner-approved cost estimate | `fx cost estimate`, `fx cost record` |
| `tasks [spec # \| path]` | Turn a spec into a plan and task issues with priority, dependencies and parallel waves | `fx tasks <plan> --spec <N>` |

### 🔨 Build and review

| Skill | Use it to | Key command |
|---|---|---|
| `build [issues]` | Run the next ready tasks in parallel worktrees, each with its routed agent and model | `fx ready`, `fx route`, `fx claim` |
| `pr <issue#…>` | Open a PR that closes its tasks, in the factory format (title from the summary's first line, markdown removed, cut at a word); re-running it on a branch with an open PR updates that PR's title and fx sections and keeps sections the owner added | `fx pr` |
| `review <pr#>` | Debate review: independent reviewers, an Opus judge, findings posted as resolvable threads | `fx review-post` |
| `qa <pr#>` | Automated QA by independent agents: acceptance, end-to-end, Arabic/English visual, payment, device | `fx qa-post` |
| `address <pr#>` | Fix open review and QA threads, reply with the commit, resolve; escalate disagreements to the owner | `fx threads`, `fx reply` |

- Before opening a PR, use `fx snapshot --task N` or `fx brief N --role review|qa --local` for the task diff and context, then `fx local-check N --review F --qa F` to verify the checked-out commit.

### 🚦 Ship and observe

| Skill | Use it to | Key command |
|---|---|---|
| `merge <pr#> [--method]` | Merge through the review and QA gate, close out the task reports, show what is unblocked | `fx gate`, `fx merge` |
| `status` | Board lanes, ready/in-progress/blocked tasks, open PRs and what each waits for | `fx status`, `fx cases coverage` |
| `version` | Show the installed version; with a source checkout, say whether it is stale | `fx version [--check <dir>]` |
| `factory` | The router: maps plain requests ("review PR 12") to the right stage | none |

*Each skill runs one `fx` command and relays its short output; fx does every GitHub read and write.*

---

## 🛠️ Install

1. Requirements: Claude Code ≥ 2.1.295, Python ≥ 3.9, `gh` logged in (`gh auth login`, plus `gh auth refresh -s project` for boards).
2. In Claude Code, install [superpowers](https://github.com/obra/superpowers) and this plugin, then restart:
   ```
   /plugin marketplace add obra/superpowers-marketplace
   /plugin install superpowers@superpowers-marketplace
   /plugin marketplace add ahmedkorany/software-factory
   /plugin install software-factory@korany-skills
   ```
3. In each repo: `/software-factory:setup --board <project number>`, then `/software-factory:qa-setup`. Commit the `.factory/config.json` it writes: that file turns the hooks on for the repo, in every clone. Repos you never set up are not affected.
4. **Upgrading from before 0.15.0:** in each repo you set up earlier, check that `.factory/config.json` is committed. If it isn't, run `/software-factory:setup` once more and commit the file; until then a fresh clone of that repo has no guards.

---

## 🔌 Other tools (Codex, OpenCode, agy)

The same stages run from tools other than Claude Code via one installer:

- **The command:** `python3 software-factory/scripts/install_agents.py`, run from a checkout of [ahmedkorany/software-factory](https://github.com/ahmedkorany/software-factory).
- **What it installs:** `fx`, a `VERSION` file and the role prompts (`agents/*.md`) under `~/.software-factory/`, plus portable skills named `software-factory-<stage>` in `~/.agents/skills` — the shared skills directory that Codex and OpenCode both read (verified 2026-10-28: each listed all 15 skills and ran `fx version`). agy reads `~/.gemini/skills` instead, so for it run `python3 software-factory/scripts/install_agents.py --skills-dir ~/.gemini/skills` (the default `~/.agents/skills` is always included too). `--skills-dir DIR` adds any further install destination (repeatable).
- **agy headless:** agy's headless print mode cannot run shell commands without a `permissions.allow` rule in its settings — run `/software-factory-version` (or ask for the version) in an interactive agy session, or add an allow rule for the command.
- **Flags:** `--dry-run` (list actions without writing anything), `--uninstall`, `--skills-dir DIR` (add destinations alongside `~/.agents/skills`, repeatable and de-duplicated by realpath), `--home DIR` (redirect the home directory, mainly for testing). Uninstall covers the default destination and each added destination.
- **Idempotent and bounded:** re-running the installer updates everything in place. It only touches paths carrying its `.software-factory-generated` marker and reports `skipped (not ours)` for anything else, so it never clobbers your own skills.
- **Skill names and invocation:** on other tools the installed skills are named `software-factory-<stage>`: the router is `software-factory-factory`, and version checking is `software-factory-version`. Invoke a skill by that name or ask in plain language; there is no `/software-factory` slash command on these tools.
- **Which version is installed:** `python3 ~/.software-factory/fx version` prints `software-factory <version>`; add `--check <dir>` to compare with a checkout of the plugin source (a folder containing `.claude-plugin/plugin.json`): `current (<v>)` exit 0, or `stale: installed A, available B` exit 1. The `software-factory-version` skill runs these commands using the full installed path.
- **Known limits:** there is no merge or run guard on these tools — `fx merge` still enforces the gate, but merging by hand through the `gh` CLI is not blocked there, and raw `pkill`/event dumps are not either. Waivers (`fx reply --ignore`) are not hook-confirmed on these tools, so agents must get the owner's explicit OK for that specific waiver in chat in the current session first. Role prompts in `~/.software-factory/agents/` are not registered as native agents: a dispatched subagent must read its role file first. Where a tool cannot dispatch subagents, review and QA run inline and are not independent, and the skill says so. Every installed skill and role prompt explains how to run bare `fx` commands through the full installed path.

---

## 🔄 Updating

- **Claude Code:** `/plugin marketplace update korany-skills`, then `/plugin update software-factory@korany-skills`, then restart Claude Code.
- **Other tools:** re-run the installer (`python3 software-factory/scripts/install_agents.py`); `python3 ~/.software-factory/fx version --check <plugin-dir>` tells you when — it prints `stale: installed A, available B`.

---

## 📁 Layout

- `scripts/fx` — the GitHub CLI (stdlib Python + `gh`); `fx --help` lists commands
- `scripts/install_agents.py` — installs portable skills for other tools (see "Other tools")
- `hooks/` — two PreToolUse Bash/Monitor hooks (installed with the plugin): merge guard + run guard; `factory_scope.py` tells both which repos to act in, `push_rule.py` and `fx_rule.py` read pushes and fx calls for the merge guard
- `skills/` — `factory` router + 13 stage skills + `version` (15 skills)
- `agents/` — implementer, reviewer, judge, qa, qa-device, case-writer. Each has a short `tools:` list, so it does not load the connectors and skills of the session that starts it; only `qa-device` has the store connectors, and `qa.agents.<group>` in `.factory/config.json` swaps the agent for one group
- `tests/` — `python3 tests/test_fx.py` runs fx and the hook against a fake `gh`
- Per repo: `.factory/config.json` (board + QA targets — commit it) and `.factory/routing.json` (model history, kept on your machine and git-ignored), both in the main checkout so worktrees share them

*The plan's machine-readable part is one ```` ```json fx-tasks ```` block (id, title, priority, size, kind, depends_on, files, optional agent/model). Issue numbers live in a `<plan>.fx.json` sidecar so re-runs update instead of duplicating.*

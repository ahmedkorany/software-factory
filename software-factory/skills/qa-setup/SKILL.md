---
name: qa-setup
description: Set up automated QA for this repo — detect what can run (web, API, Android, iOS), install the test tools, record targets in .factory/config.json, add one smoke test per target, and propose a first .factory/qa-map.json for blast-radius QA.
disable-model-invocation: true
allowed-tools: Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx *)
---

Goal: every PR can be started somewhere and tested by an agent, without a person.

1. Detect targets from the repo (don't ask what you can read):
   - **web**: package.json with a dev/start script, Next/Vite/etc. → Playwright.
   - **api**: server entry point + how it starts (Docker compose, npm/pnpm, gunicorn, dotnet…) → HTTP contract tests against a local instance or the staging URL if one is in env/config.
   - **android / ios**: `android/`, `ios/`, Flutter or React Native → Maestro flows on an emulator/simulator; build commands from the project.
   - Existing staging or preview deployments (CI deploy steps, vercel/netlify config, env files) → prefer those over local runs.
2. Ask the user only for what can't be detected (staging URLs, test accounts, StoreKit/Play billing test setup), in one message.
3. Add the `qa` section to `.factory/config.json` (keep other keys):
```json
{"qa": {
  "required": true, "manual_blocks": false,
  "targets": {
    "web": {"start": "npm run dev", "url": "http://localhost:3000", "ready": "curl -sf http://localhost:3000"},
    "api": {"start": "docker compose up -d api", "base_url": "http://localhost:8080"},
    "android": {"build": "./gradlew assembleDebug", "flows": ".maestro/", "device": "emulator"},
    "ios": {"build": "xcodebuild … -sdk iphonesimulator", "flows": ".maestro/"}
  },
  "locales": ["ar", "en"], "viewports": ["390x844", "1280x800"],
  "device_builds": {"play_internal": false, "testflight": false},
  "agents": {}
}}
```
   `agents` may override per check kind, e.g. `{"visual": {"agent": "software-factory:qa", "model": "haiku"}}`.
4. Install tools (`npx playwright install --with-deps`, Maestro CLI) and write ONE passing smoke test per target (app starts, home screen renders in Arabic and English).
5. Ship it through the factory like any change: create a tracking issue (`gh issue create --title "QA setup" --label factory`), branch, `fx pr --refs <that issue>` with a summary, then the review stage. Report which targets are now automated and which still need a person.

## Blast-radius map (`.factory/qa-map.json`)

Do this after step 5, or on its own when QA is already set up and the repo has no map (`fx qa-scope <PR>` says `no .factory/qa-map.json`). FX = `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx`.

6. On a new branch: `FX qa-map draft`. It writes the map and prints one line per part: runner, `ignore` (root docs and `docs/**`), `shared → every test` (config, dependencies, vendored code, shared helpers: `"tests": ["*"]`), one line per source area → the tests named after it plus every test that imports it (static imports, followed through other code), test files that run themselves and the tests that import them, and what is left unmapped. An `unresolved imports:` line means a JS/TS alias it couldn't follow: add it to tsconfig `paths` (or map those areas by hand) and run `FX qa-map draft --force`. Relay its lines; don't re-read the repo for what it printed.
7. Review it — this is the only judgement step:
   - **Runner:** not detected (gradle, xcodebuild, …) → set `runner` (with `{tests}`) and `full` by hand.
   - **Areas:** fix a wrong area → tests pair; add tests reached in ways the draft can't see (dynamic imports, plugin registries, files read at runtime). Map an `unmapped` area only when you can name every test that can break. Leaving it unmapped is safe: changes there get full QA.
   - **One file, many areas** (a big module, a router): split it with `patterns` (anchored: `^def (a|b)\b`) instead of a `paths`-only rule.
   - **Python, many functions in one file:** don't list functions by hand — give the file one `patterns` rule (any anchored `^def (…)\b`), then `FX qa-map learn` (runs each test class once under a tracer and writes one rule per set of classes that ran the same functions; `*` for functions most classes run, unmapped for ones none run). Relay its summary; a `fail:` line means a red test or a runner with no Python process: fix that and run it again. Re-run learn whenever tests or functions change.
   - **Test names are classes** (JUnit, XCTest, a suite with its own main like this plugin's `test_fx.py`): first make sure `runner` accepts bare class names (`python3 -m pytest` and `python3 -m unittest` don't — `fx qa-map check` refuses that pair), then replace the per-file test rules with one `enclosing` rule (`"enclosing": "^class (\\w+)\\("`) on the test files.
   - Anything unsure → `"tests": ["*"]`. A map can widen QA but must never miss a test.
8. Add a self-check test in the project's own test framework that fails when the map names a test that doesn't exist (read the map, check each name in `always` and `rules[].tests`; see `RepoQaMapTest` in this plugin's `tests/test_fx.py`). Put its name in `always`.
9. `FX qa-map check` — fix every error line (missing or blank test, a bare class name the runner can't run, a rule with no tests, empty runner, runner without `{tests}`); warnings are dead globs/patterns and the unmapped count, fix what is wrong. Then run the self-check and one `runner` command with two real test names.
10. Ship the map as its own PR (tracking issue `QA map`, `fx pr --refs <it>`, review). It gets full QA by design — fx reads the map only from `origin/<default>`. After it merges, `fx qa-scope <PR>` on the next laned PR prints `radius`. Tell the owner the rule count, what is unmapped, and anything you set by hand.

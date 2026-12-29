# korany-skills

A Claude Code plugin marketplace by Ahmed Korany.

| What | What it does |
|---|---|
| [**software-factory**](software-factory/README.md) (plugin) | Turns [superpowers](https://github.com/obra/superpowers) into a GitHub software factory: specs and tasks as issues, parallel builds, reviews and QA posted on the PR, and no merge until both are clear |
| **venture-blueprint** ([`venture-blueprint.skill`](venture-blueprint.skill)) | A standalone skill that turns product ideas into a business plan, financial model, PRD and technical specs |

*The marketplace installs software-factory only. venture-blueprint is a separate skill file.*

---

## 🏭 What software-factory gives you

- **Issues from specs:** each task gets a priority, its dependencies and the wave it can run in.
- **Parallel builds:** each task goes to the cheapest agent and model that can do it, in its own git worktree.
- **Reviews you can resolve:** independent reviewers and a judge post findings as PR threads.
- **QA before merge:** separate agents test the PR and post a report.
- **A merge gate:** nothing merges while a thread is open, QA has not passed or checks fail.
- **A board that updates itself:** GitHub Project lanes and a task report on each issue.

---

## 🛠️ Install

**You need:**

- Claude Code 2.1.295 or newer
- Python 3.9 or newer
- [GitHub CLI](https://cli.github.com), logged in with `gh auth login`; for project boards, also run `gh auth refresh -s project`

**In Claude Code:**

1. Install superpowers, which software-factory builds on:

   ```
   /plugin marketplace add obra/superpowers-marketplace
   /plugin install superpowers@superpowers-marketplace
   ```

2. Add this marketplace and install the plugin:

   ```
   /plugin marketplace add ahmedkorany/software-factory
   /plugin install software-factory@korany-skills
   ```

3. Restart Claude Code. Then, in each repo you want to run this way:

   ```
   /software-factory:setup
   ```

   For the project board, add its number: `/software-factory:setup --board <project number>`. Existing branch protection is kept; see [what setup changes](#-what-it-changes-on-your-machine).

   Commit the `.factory/config.json` it writes.

*Using Codex, OpenCode or agy? See [Other tools](software-factory/README.md#-other-tools-codex-opencode-agy).*

---

## 🔒 What it changes on your machine

- **Two hooks on Claude Code's Bash tool.** In repos you set up, they block merges that skip the gate, direct pushes to the default branch, resolving or deleting review comments by hand, and raw `pkill`.
- **Your other repos are left alone.** There, a hook asks you only when a merge, a push to the default branch or a change to review comments aims at a repo it can't check, or when a command waives a review comment.
- **`setup` changes the GitHub repo:** it adds labels and turns on automatic branch deletion after merge.
- **`setup` keeps the default branch's protection rules and adds what the factory needs:** resolved conversations, admins included, the `factory/review-gate` check, no force pushes and no deletions. It prints what it added; a second run changes nothing. If it can't read the current rules, or a rule also covers other branches, it leaves them alone and says so.
- **fx reads and writes GitHub through your own `gh` login.**

*Details and known limits: [What blocks a merge](software-factory/README.md#-what-blocks-a-merge).*

---

## 📄 Licence

[MIT](LICENSE)

---
name: version
description: Which software-factory version is installed and whether the marketplace source is newer.
disable-model-invocation: true
allowed-tools: Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx *)
---

1. `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx version` — relay the line.
2. If the user asked whether it is current, also run `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx version --check <dir>`, where `<dir>` is a checkout of the software-factory source (the folder that contains `.claude-plugin/plugin.json`, e.g. the `software-factory` folder of the korany-skills repo) that the user names or that is already open in this session. Exit 1 prints `stale: ...`: tell the user to run the update steps in the README. If no source checkout is known, say the check cannot be done; never guess a path.

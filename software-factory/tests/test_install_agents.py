#!/usr/bin/env python3
"""Portable installer tests. Run: python3 software-factory/tests/test_install_agents.py"""
import importlib.util
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

PLUGIN = Path(__file__).resolve().parents[1]
SCRIPT = PLUGIN / "scripts" / "install_agents.py"
MARKER = ".software-factory-generated"
ROLES = ["case-writer", "implementer", "judge", "qa", "qa-device", "reviewer"]

spec = importlib.util.spec_from_file_location("install_agents", SCRIPT)
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class InstallAgentsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name) / "home"
        self.home.mkdir()
        self.runtime = self.home / ".software-factory"
        self.skills = self.home / ".agents" / "skills"
        self.version = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text())["version"]
        home_env = patch.dict(os.environ, {"HOME": str(self.home)})
        home_env.start()
        self.addCleanup(home_env.stop)

    def transform(self, text, fx_cmd_path=None):
        return installer.transform_skill(text, "x", fx_cmd_path or str(self.runtime / "fx"),
                                         str(self.skills), ROLES)

    def snapshot(self):
        return {str(p.relative_to(self.home)): p.read_bytes() if p.is_file() else None
                for p in self.home.rglob("*")}

    def test_transform_rewrites_paths_and_frontmatter(self):
        text = """---
name: x
description: Keep this description.
allowed-tools: Bash(*)
disable-model-invocation: true
argument-hint: "[issue]"
---
Run `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/fx`.
Read `${CLAUDE_PLUGIN_ROOT}/skills/build/SKILL.md`.
"""
        portable = self.transform(text)
        self.assertTrue(portable.startswith("---\nname: software-factory-x\n"))
        self.assertIn("description: Keep this description.", portable)
        for key in ("allowed-tools:", "disable-model-invocation:", "argument-hint:", "CLAUDE_PLUGIN_ROOT"):
            self.assertNotIn(key, portable)
        self.assertIn(str(self.runtime / "fx"), portable)
        self.assertIn(str(self.skills / "software-factory-build" / "SKILL.md"), portable)

    def test_transform_quotes_path_with_space(self):
        portable = self.transform("---\nname: x\n---\n${CLAUDE_PLUGIN_ROOT}/scripts/fx\n",
                                  fx_cmd_path="/Users/a b/.software-factory/fx")
        self.assertIn("'/Users/a b/.software-factory/fx'", portable)

    def test_transform_agent_names_and_fallback_note(self):
        for mention in ("software-factory:reviewer", "subagent_type = routed agent"):
            with self.subTest(mention=mention):
                portable = self.transform("---\nname: x\n---\nDispatch " + mention + ".\n")
                self.assertNotIn("software-factory:", portable.split("## Agents and role prompts")[0])
                self.assertIn(mention.replace("software-factory:", ""), portable)
                self.assertIn("## Agents and role prompts", portable)
                self.assertIn(f"`{self.runtime}/agents/<role>.md`", portable)
                self.assertIn("`software-factory:implementer` printed by `fx route`", portable)
                self.assertIn("dispatch one and tell it to read that role file first", portable)
                self.assertIn("not registered as a native agent", portable)
                self.assertIn("tell the owner the review/QA was not independent", portable)
        self.assertNotIn("## Agents and role prompts", self.transform("---\nname: x\n---\nRun fx.\n"))

    def test_subagent_skills_explain_dispatching_role_prompts(self):
        installer.install(str(self.home), str(PLUGIN))
        for stage in ("build", "review", "qa"):
            with self.subTest(stage=stage):
                portable = (self.skills / f"software-factory-{stage}" / "SKILL.md").read_text()
                self.assertIn("## Agents and role prompts", portable)
                self.assertIn("If your tool can dispatch subagents", portable)
                self.assertIn("If it cannot dispatch subagents", portable)
                self.assertIn(f"`{self.runtime}/agents/<role>.md`", portable)
        status = (self.skills / "software-factory-status" / "SKILL.md").read_text()
        self.assertNotIn("## Agents and role prompts", status)

    def test_agent_with_crlf_is_rewritten(self):
        text = "---\r\nname: judge\r\n---\r\nRun ${CLAUDE_PLUGIN_ROOT}/scripts/fx now\r\n"
        out = installer._portable_agent(text, "/x/fx", "/x/skills", ["judge"])
        self.assertNotIn("CLAUDE_PLUGIN_ROOT", out)
        self.assertNotIn("\r", out)

    def test_transform_no_frontmatter_raises(self):
        for text in ("", "name: x\n---\nBody", "---\nname: x\nBody", "\n---\nname: x\n---\n"):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "^x: no frontmatter$"):
                self.transform(text)

    def test_install_creates_everything(self):
        installer.install(str(self.home), str(PLUGIN))
        fx = self.runtime / "fx"
        self.assertEqual(fx.read_bytes(), (PLUGIN / "scripts" / "fx").read_bytes())
        self.assertEqual(fx.stat().st_mode & 0o777, 0o755)
        self.assertTrue(os.access(fx, os.X_OK))
        self.assertEqual((self.runtime / "VERSION").read_text().strip(), self.version)
        self.assertEqual((self.runtime / MARKER).read_text().strip(), self.version)
        self.assertEqual(sorted(p.stem for p in (self.runtime / "agents").glob("*.md")), ROLES)
        for role in ROLES:
            portable = (self.runtime / "agents" / f"{role}.md").read_text()
            original = (PLUGIN / "agents" / f"{role}.md").read_text()
            self.assertEqual(portable.split("---", 2)[1], original.split("---", 2)[1])
        installed = sorted(self.skills.glob("software-factory-*"))
        self.assertEqual(len(installed), 15)
        for target in installed:
            with self.subTest(stage=target.name):
                self.assertEqual((target / MARKER).read_text().strip(), self.version)
                portable = (target / "SKILL.md").read_text()
                self.assertIn(f"name: {target.name}\n", portable)
                self.assertNotIn("CLAUDE_PLUGIN_ROOT", portable)
        router = (self.skills / "software-factory-factory" / "SKILL.md").read_text()
        self.assertIn(str(self.skills / "software-factory-build" / "SKILL.md"), router)

    def test_every_agent_has_a_short_tool_list(self):
        # without a `tools:` line an agent inherits every connector and skill of the session that starts it
        for agent in (PLUGIN / "agents").glob("*.md"):
            front = agent.read_text(encoding="utf-8").split("\n---\n")[0]
            tools = [line for line in front.splitlines() if line.startswith("tools: ")]
            self.assertEqual(len(tools), 1, agent.name)
            names = [t.strip() for t in tools[0][len("tools: "):].split(",")]
            self.assertIn("Bash", names, agent.name)
            for wide in ("*", "mcp__*", "Skill"):
                self.assertNotIn(wide, names, agent.name)

    def test_device_agent_follows_the_installed_qa_role(self):
        installer.install(str(self.home), str(PLUGIN))
        text = (self.runtime / "agents" / "qa-device.md").read_text(encoding="utf-8")
        self.assertIn(f"{self.runtime}/agents/qa.md", text)
        self.assertNotIn("CLAUDE_PLUGIN_ROOT", text)

    def test_installed_agents_have_portable_paths(self):
        home = self.home / "a b"
        installer.install(str(home), str(PLUGIN))
        agents = home / ".software-factory" / "agents"
        for agent in agents.glob("*.md"):
            with self.subTest(role=agent.stem):
                portable = agent.read_text()
                self.assertNotIn("CLAUDE_PLUGIN_ROOT", portable)
                self.assertNotIn("software-factory:", portable)
        self.assertIn(f"'{home}/.software-factory/fx'", (agents / "judge.md").read_text())

    def test_agent_role_and_skill_refs_rewritten(self):
        source = self.home / "source"
        shutil.copytree(PLUGIN, source)
        judge = source / "agents" / "judge.md"
        original = judge.read_text()
        judge.write_text(original + "\nDispatch software-factory:reviewer; read "
                         "`${CLAUDE_PLUGIN_ROOT}/skills/build/SKILL.md`.\n")
        installer.install(str(self.home), str(source), skills_dir=str(self.skills))
        portable = (self.runtime / "agents" / "judge.md").read_text()
        self.assertIn("Dispatch reviewer; read", portable)
        self.assertIn(str(self.skills / "software-factory-build" / "SKILL.md"), portable)
        self.assertEqual(portable.split("---", 2)[1], original.split("---", 2)[1])

    def test_portable_merge_instructions_describe_actual_protection(self):
        installer.install(str(self.home), str(PLUGIN))
        prompts = [self.skills / f"software-factory-{stage}" / "SKILL.md"
                   for stage in ("factory", "address", "setup", "merge")]
        prompts += [self.runtime / "agents" / f"{role}.md" for role in ("judge", "reviewer")]
        for prompt in prompts:
            with self.subTest(prompt=prompt.name, directory=prompt.parent.name):
                portable = prompt.read_text()
                self.assertIn("## No merge guard on this tool", portable)
                self.assertIn("No hook protects merges here.", portable)
                self.assertIn("Never run `fx reply --ignore` unless the owner explicitly approved "
                              "that specific waiver in chat in this session.", portable)
                self.assertIn("Never merge or push to the default branch by any means except `fx merge <pr>`.",
                              portable)
                for claim in ("A hook blocks", "a permission prompt confirms it",
                              "a permission prompt asks them to confirm", "the plugin hook still blocks Claude"):
                    self.assertNotIn(claim, portable)
        status = (self.skills / "software-factory-status" / "SKILL.md").read_text()
        self.assertNotIn("## No merge guard on this tool", status)

    def test_portable_run_guard_note(self):
        installer.install(str(self.home), str(PLUGIN))
        for stage in ("factory", "build", "review", "qa", "address"):
            portable = (self.skills / f"software-factory-{stage}" / "SKILL.md").read_text()
            with self.subTest(stage=stage):
                self.assertIn("## No run guard on this tool", portable)
                self.assertIn("`pkill`", portable)
                self.assertIn("`killall`", portable)
                self.assertIn("until-loops over `result.json`", portable)
                self.assertIn("direct `relay.mjs` calls", portable)
                self.assertIn("`cat`/`tail -f` of `events.jsonl`", portable)
                self.assertIn("`fx run <name> --via …`", portable)
                self.assertIn("`fx wait <name…>`", portable)
                self.assertIn("`fx kill <name>`", portable)
                self.assertIn("`fx runs <name>`", portable)
        for stage in ("status", "setup"):
            portable = (self.skills / f"software-factory-{stage}" / "SKILL.md").read_text()
            self.assertNotIn("## No run guard on this tool", portable, stage)

    def test_every_installed_prompt_starts_with_fx_instructions(self):
        home = self.home / "a b"
        skills = home / ".agents" / "skills"
        installer.install(str(home), str(PLUGIN), skills_dir=str(skills))
        prompts = [*skills.glob("software-factory-*/SKILL.md"),
                   *(home / ".software-factory" / "agents").glob("*.md")]
        self.assertEqual(len(prompts), 21)
        for prompt in prompts:
            with self.subTest(prompt=str(prompt.relative_to(home))):
                body = prompt.read_text().split("---", 2)[2].lstrip()
                self.assertTrue(body.startswith("## Running fx here\n"), body[:100])
                self.assertIn(f"The installed fx is `python3 '{home}/.software-factory/fx'`", body)
                self.assertIn(f"run `python3 '{home}/.software-factory/fx' <command>`", body)
                self.assertIn("`$ARGUMENTS` means whatever the user typed after the skill name", body)
                self.assertIn("Plugin-root references have already been replaced.", body)

    def test_installed_fx_version_works(self):
        installer.install(str(self.home), str(PLUGIN))
        completed = subprocess.run([sys.executable, str(self.runtime / "fx"), "version"],
                                   capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), f"software-factory {self.version}")

    def test_installed_version_skill_command_runs_with_space_in_home(self):
        home = self.home / "a b"
        skills = home / ".agents" / "skills"
        installer.install(str(home), str(PLUGIN), skills_dir=str(skills))
        portable = (skills / "software-factory-version" / "SKILL.md").read_text()
        step = next(line for line in portable.splitlines() if line.startswith("1. "))
        command = step.split("`")[1]
        completed = subprocess.run(shlex.split(command), capture_output=True, text=True,
                                   env=dict(os.environ, HOME=str(home)))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), f"software-factory {self.version}")

    def test_install_is_idempotent(self):
        installer.install(str(self.home), str(PLUGIN))
        before = self.snapshot()
        installer.install(str(self.home), str(PLUGIN))
        self.assertEqual(self.snapshot(), before)

    def test_reinstall_replaces_file_symlinks_without_touching_referents(self):
        installer.install(str(self.home), str(PLUGIN))
        outside = self.home / "outside-files"
        outside.mkdir()
        build = self.skills / "software-factory-build"
        targets = [self.runtime / "fx", self.runtime / "VERSION", self.runtime / MARKER,
                   self.runtime / "agents" / "judge.md", build / "SKILL.md", build / MARKER]
        referents = []
        for index, target in enumerate(targets):
            foreign = outside / str(index)
            foreign.write_text(f"Untouched outside content {index}.\n")
            target.unlink()
            target.symlink_to(foreign)
            referents.append(foreign)
        installer.install(str(self.home), str(PLUGIN))
        for index, (target, foreign) in enumerate(zip(targets, referents)):
            with self.subTest(target=str(target.relative_to(self.home))):
                self.assertEqual(foreign.read_text(), f"Untouched outside content {index}.\n")
                self.assertFalse(target.is_symlink())
                self.assertTrue(target.is_file())
        self.assertEqual((self.runtime / "fx").stat().st_mode & 0o777, 0o755)

    def test_reinstall_skips_interior_directory_symlinks(self):
        for kind in ("agents", "skill-interior"):
            with self.subTest(kind=kind):
                home = self.home / kind
                skills = home / ".agents" / "skills"
                runtime = home / ".software-factory"
                installer.install(str(home), str(PLUGIN), skills_dir=str(skills))
                foreign = home / "foreign-directory"
                foreign.mkdir()
                (foreign / "sentinel").write_text("Keep this.\n")
                target = runtime if kind == "agents" else skills / "software-factory-build"
                if kind == "agents":
                    shutil.rmtree(runtime / "agents")
                    (runtime / "agents").symlink_to(foreign, target_is_directory=True)
                else:
                    (target / "nested").symlink_to(foreign, target_is_directory=True)
                owned_file = target / ("fx" if kind == "agents" else "SKILL.md")
                owned_file.write_text("Leave this target unchanged.\n")
                lines = installer.install(str(home), str(PLUGIN), skills_dir=str(skills))
                self.assertIn(f"skipped (not ours): {target}", lines)
                self.assertEqual(owned_file.read_text(), "Leave this target unchanged.\n")
                self.assertEqual(sorted(path.name for path in foreign.iterdir()), ["sentinel"])
                self.assertEqual((foreign / "sentinel").read_text(), "Keep this.\n")

    def test_unmarked_dir_untouched(self):
        build = self.skills / "software-factory-build"
        build.mkdir(parents=True)
        (build / "SKILL.md").write_text("My existing build skill.\n")
        lines = installer.install(str(self.home), str(PLUGIN))
        self.assertEqual((build / "SKILL.md").read_text(), "My existing build skill.\n")
        self.assertFalse((build / MARKER).exists())
        self.assertIn(f"skipped (not ours): {build}", lines)

    def test_stale_marked_skill_removed(self):
        stale = self.skills / "software-factory-gone"
        stale.mkdir(parents=True)
        (stale / MARKER).write_text("old-version")
        (stale / "SKILL.md").write_text("Outdated generated skill.\n")
        installer.install(str(self.home), str(PLUGIN))
        self.assertFalse(stale.exists())

    def test_dry_run_writes_nothing(self):
        lines = installer.install(str(self.home), str(PLUGIN), skills_dir=str(self.skills), dry_run=True)
        self.assertTrue(lines)
        self.assertTrue(all(line.startswith("would ") for line in lines))
        with self.subTest(action="install"):
            self.assertIn(f"would install: {self.runtime}", lines)
            self.assertIn(f"would install: {self.skills / 'software-factory-build'}", lines)
        self.assertEqual(list(self.home.iterdir()), [])
        stale = self.skills / "software-factory-gone"
        stale.mkdir(parents=True)
        (stale / MARKER).write_text("old-version")
        before = self.snapshot()
        lines = installer.install(str(self.home), str(PLUGIN), skills_dir=str(self.skills), dry_run=True)
        self.assertEqual(self.snapshot(), before)
        with self.subTest(action="remove"):
            self.assertIn(f"would remove: {stale}", lines)

    def test_uninstall_removes_only_marked(self):
        installer.install(str(self.home), str(PLUGIN))
        for name in ("another-skill", "software-factory-x"):
            target = self.skills / name
            target.mkdir()
            (target / "SKILL.md").write_text("User content.\n")
        lines = installer.uninstall(str(self.home))
        self.assertFalse(self.runtime.exists())
        self.assertEqual(sorted(p.name for p in self.skills.iterdir()), ["another-skill", "software-factory-x"])
        for name in ("another-skill", "software-factory-x"):
            self.assertEqual((self.skills / name / "SKILL.md").read_text(), "User content.\n")
        self.assertIn(f"skipped (not ours): {self.skills / 'software-factory-x'}", lines)

    def test_multiple_skills_dirs(self):
        first, second = self.home / "A", self.home / "B"
        command = [sys.executable, str(SCRIPT), "--home", str(self.home),
                   "--skills-dir", str(first), "--skills-dir", str(second)]
        preview = subprocess.run([*command, "--dry-run"], capture_output=True, text=True)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertTrue(all(line.startswith("would install: ") for line in preview.stdout.splitlines()[:-1]))
        with self.subTest(output="preview-runtime"):
            self.assertEqual(preview.stdout.splitlines().count(f"would install: {self.runtime}"), 1)
        with self.subTest(output="preview-summary"):
            self.assertEqual(preview.stdout.splitlines()[-1], f"software-factory {self.version} would install")
        self.assertEqual(list(self.home.iterdir()), [])
        completed = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.splitlines()[-1], f"software-factory {self.version} installed")
        with self.subTest(output="runtime"):
            self.assertEqual(completed.stdout.splitlines().count(f"installed: {self.runtime}"), 1)
        for skills_dir in (self.skills, first, second):
            self.assertEqual(len(list(skills_dir.glob("software-factory-*"))), 15)
            router = (skills_dir / "software-factory-factory" / "SKILL.md").read_text()
            self.assertIn(str(skills_dir / "software-factory-build" / "SKILL.md"), router)
        self.assertTrue(self.skills.exists())

    def test_cli_skills_destinations_deduplicate_realpaths(self):
        extra = self.home / "extra"
        extra.mkdir()
        alias = self.home / "alias"
        alias.symlink_to(extra, target_is_directory=True)
        completed = subprocess.run([sys.executable, str(SCRIPT), "--home", str(self.home),
                                    "--skills-dir", str(extra), "--skills-dir", str(alias),
                                    "--skills-dir", str(self.skills)], capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        lines = completed.stdout.splitlines()
        for destination in (self.skills, extra):
            self.assertEqual(lines.count(f"installed: {destination / 'software-factory-version'}"), 1)
        self.assertNotIn(f"installed: {alias / 'software-factory-version'}", lines)
        self.assertTrue((self.skills / "software-factory-version" / "SKILL.md").is_file())
        self.assertTrue((extra / "software-factory-version" / "SKILL.md").is_file())

    def test_unmarked_runtime_untouched(self):
        self.runtime.mkdir()
        (self.runtime / "fx").write_text("User script.\n")
        lines = installer.install(str(self.home), str(PLUGIN))
        self.assertEqual((self.runtime / "fx").read_text(), "User script.\n")
        self.assertFalse((self.runtime / MARKER).exists())
        self.assertIn(f"skipped (not ours): {self.runtime}", lines)
        self.assertEqual(lines[-1], f"warning: skills reference {self.runtime / 'fx'} "
                         "which was not installed by this tool")
        lines = installer.uninstall(str(self.home))
        self.assertEqual((self.runtime / "fx").read_text(), "User script.\n")
        self.assertIn(f"skipped (not ours): {self.runtime}", lines)

    def test_cli_skipped_runtime_warns_owner(self):
        foreign = self.home / "foreign"
        foreign.mkdir()
        (foreign / MARKER).write_text(self.version)
        (foreign / "fx").write_text("Foreign script.\n")
        for kind in ("unmarked", "symlink"):
            with self.subTest(kind=kind):
                home = self.home / kind
                home.mkdir()
                runtime = home / ".software-factory"
                if kind == "symlink":
                    runtime.symlink_to(foreign, target_is_directory=True)
                else:
                    runtime.mkdir()
                    (runtime / "fx").write_text("User script.\n")
                skills = home / ".agents" / "skills"
                completed = subprocess.run([sys.executable, str(SCRIPT), "--home", str(home),
                                            "--skills-dir", str(skills)],
                                           capture_output=True, text=True)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                lines = completed.stdout.splitlines()
                warning = f"warning: skills reference {runtime / 'fx'} which was not installed by this tool"
                self.assertEqual(lines[-1], warning)
                self.assertEqual(lines.count(warning), 1)
                self.assertIn(f"skipped (not ours): {runtime}", lines)
                self.assertTrue((skills / "software-factory-version" / "SKILL.md").is_file())
                self.assertEqual((runtime / "fx").read_text(),
                                 "Foreign script.\n" if kind == "symlink" else "User script.\n")

    def test_cli_uninstall_multiple_skills_dirs(self):
        first, second = self.home / "A", self.home / "B"
        for skills_dir in (self.skills, first, second):
            installer.install(str(self.home), str(PLUGIN), skills_dir=str(skills_dir))
        command = [sys.executable, str(SCRIPT), "--uninstall", "--home", str(self.home),
                   "--skills-dir", str(first), "--skills-dir", str(second)]
        before = self.snapshot()
        preview = subprocess.run([*command, "--dry-run"], capture_output=True, text=True)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertTrue(all(line.startswith("would remove: ") for line in preview.stdout.splitlines()[:-1]))
        with self.subTest(output="preview-runtime"):
            self.assertEqual(preview.stdout.splitlines().count(f"would remove: {self.runtime}"), 1)
        with self.subTest(output="preview-summary"):
            self.assertEqual(preview.stdout.splitlines()[-1], f"software-factory {self.version} would remove")
        self.assertEqual(self.snapshot(), before)
        completed = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.splitlines()[-1], f"software-factory {self.version} removed")
        self.assertEqual(completed.stdout.splitlines().count(f"removed: {self.runtime}"), 1)
        self.assertFalse(self.runtime.exists())
        self.assertEqual(list(first.iterdir()), [])
        self.assertEqual(list(second.iterdir()), [])
        self.assertEqual(list(self.skills.iterdir()), [])

    def test_cli_invalid_frontmatter_exits_three_without_writes(self):
        source = self.home / "source"
        shutil.copytree(PLUGIN, source)
        (source / "skills" / "build" / "SKILL.md").write_text("No frontmatter.\n")
        completed = subprocess.run([sys.executable, str(source / "scripts" / "install_agents.py"),
                                    "--home", str(self.home), "--skills-dir", str(self.skills)],
                                   capture_output=True, text=True)
        self.assertEqual(completed.returncode, 3, completed.stdout + completed.stderr)
        self.assertEqual(completed.stderr.strip(), "install error: build: no frontmatter")
        self.assertFalse(self.runtime.exists())
        self.assertFalse(self.skills.exists())

    def test_cli_os_errors_exit_three_without_traceback(self):
        blocked = self.home / "parent-file"
        blocked.write_text("A file cannot contain a home directory.\n")
        source = self.home / "no-metadata" / "scripts" / "install_agents.py"
        source.parent.mkdir(parents=True)
        shutil.copyfile(SCRIPT, source)
        for script, home in ((SCRIPT, blocked / "home"), (source, self.home)):
            with self.subTest(script=script, home=home):
                completed = subprocess.run([sys.executable, str(script), "--home", str(home),
                                            "--skills-dir", str(self.skills)],
                                           capture_output=True, text=True)
                self.assertEqual(completed.returncode, 3, completed.stderr)
                self.assertTrue(completed.stderr.startswith("install error:"), completed.stderr)
                self.assertNotIn("Traceback", completed.stderr)


if __name__ == "__main__":
    unittest.main()

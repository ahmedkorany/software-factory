#!/usr/bin/env python3
"""Install portable Software Factory skills and their shared fx runtime."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sys

MARKER = ".software-factory-generated"
SKILL_PREFIX = "software-factory-"


def _rewrite_frontmatter(text, stage):
    """Keep portable metadata and preserve the skill body."""
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        raise ValueError(f"{stage}: no frontmatter")
    try:
        closing = lines.index("---", 1)
    except ValueError:
        raise ValueError(f"{stage}: no frontmatter") from None
    dropped = ("allowed-tools:", "disable-model-invocation:", "argument-hint:")
    metadata = [f"name: {SKILL_PREFIX}{stage}" if line.startswith("name:") else line
                for line in lines[1:closing] if not line.startswith(dropped)]
    if not any(line.startswith("name:") for line in metadata):
        metadata.insert(0, f"name: {SKILL_PREFIX}{stage}")
    portable = "\n".join(["---", *metadata, "---", *lines[closing + 1:]])
    return portable + ("\n" if text.endswith(("\n", "\r")) else "")


def _rewrite_references(text, fx_cmd_path, skills_dir, roles):
    """Use the same portable paths and role names in skills and agent prompts."""
    portable = text.replace("${CLAUDE_PLUGIN_ROOT}/scripts/fx", shlex.quote(fx_cmd_path))
    portable = re.sub(r"\$\{CLAUDE_PLUGIN_ROOT\}/skills/([^/\s]+)/SKILL\.md",
                      lambda match: str(Path(skills_dir) / f"{SKILL_PREFIX}{match[1]}" / "SKILL.md"),
                      portable)
    portable = portable.replace("${CLAUDE_PLUGIN_ROOT}/agents/", f"{Path(fx_cmd_path).parent / 'agents'}/")
    for role in roles:
        portable = portable.replace(f"software-factory:{role}", role)
    return portable


def _portable_agent(text, fx_cmd_path, skills_dir, roles):
    text = text.replace("\r\n", "\n")
    metadata, separator, body = text.partition("\n---\n")
    portable = metadata + separator + _rewrite_references(body, fx_cmd_path, skills_dir, roles)
    return _running_fx_note(portable, fx_cmd_path)


def _running_fx_note(text, fx_cmd_path):
    metadata, separator, body = text.partition("\n---")
    command = f"python3 {shlex.quote(fx_cmd_path)}"
    note = (f"## Running fx here\n\nThe installed fx is `{command}`; wherever this file says "
            f"`fx <command>`, run `{command} <command>`. `$ARGUMENTS` means whatever the user "
            "typed after the skill name. Plugin-root references have already been replaced.")
    return metadata + separator + "\n\n" + note + "\n\n" + body.lstrip("\r\n")


def _merge_guard_guidance(text, stage):
    """Replace Claude-only protection claims in generated copies."""
    claims = {
        "A hook blocks `gh pr merge`, merge API calls and pushes to the default branch. ": "",
        "(a permission prompt confirms it)": "(the owner must approve that waiver in this chat session)",
        "(a permission prompt asks them to confirm)": "(the owner must approve that waiver in this chat session)",
        "the plugin hook still blocks Claude from merging, but humans could merge in the GitHub UI.":
            "no plugin hook blocks merges here; humans and tools can merge outside the gate.",
    }
    needed = stage in ("factory", "address", "setup", "merge", "judge", "reviewer") or any(
        claim in text for claim in claims)
    for claim, replacement in claims.items():
        text = text.replace(claim, replacement)
    if needed:
        text = text.rstrip() + (
            "\n\n## No merge guard on this tool\n\nNo hook protects merges here. "
            "Never run `fx reply --ignore` unless the owner explicitly approved that specific waiver "
            "in chat in this session. Never merge or push to the default branch by any means "
            "except `fx merge <pr>`.\n")
    return text


def _run_guard_guidance(text, stage):
    """Add the supervised-runs note where an agent would dispatch, wait on or stop delegated runs."""
    if stage not in ("factory", "build", "review", "qa", "address"):
        return text
    return text.rstrip() + (
        "\n\n## No run guard on this tool\n\nNo hook guards delegated runs here; nothing stops "
        "`pkill`, `killall`, until-loops over `result.json`, direct `relay.mjs` calls, or "
        "`cat`/`tail -f` of `events.jsonl`. Supervise runs yourself with the fx commands only: "
        "dispatch with `fx run <name> --via …`, wait with one background `fx wait <name…>`, "
        "stop with `fx kill <name>`, inspect with `fx runs <name>`.\n")


def transform_skill(text: str, stage: str, fx_cmd_path: str, skills_dir: str, roles: list[str]) -> str:
    """Translate a Claude plugin skill into a standalone portable skill."""
    portable = _rewrite_references(_rewrite_frontmatter(text, stage), fx_cmd_path, skills_dir, roles)
    if "CLAUDE_PLUGIN_ROOT" in portable:
        raise ValueError(f"{stage}: unsupported CLAUDE_PLUGIN_ROOT reference")
    if "software-factory:" in text or "subagent_type" in text:
        agents_dir = Path(fx_cmd_path).parent / "agents"
        portable = portable.rstrip() + (
            "\n\n## Agents and role prompts\n\n"
            "Role names like `implementer`, `reviewer`, `judge`, `qa`, and `case-writer`, and "
            "`software-factory:implementer` printed by `fx route`, refer to the role prompt files "
            f"in `{agents_dir}/<role>.md`. If your tool can dispatch subagents, dispatch one and "
            "tell it to read that role file first; it is not registered as a native agent. "
            "If it cannot dispatch subagents, do the step yourself from the role file and "
            "tell the owner the review/QA was not independent.\n")
    return _running_fx_note(_merge_guard_guidance(_run_guard_guidance(portable, stage), stage), fx_cmd_path)


def _plugin_version(plugin_dir):
    """Read the version shared by the runtime and generation markers."""
    metadata = json.loads((plugin_dir / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    if not isinstance(metadata, dict) or not isinstance(metadata.get("version"), str) or not metadata["version"]:
        raise ValueError("plugin.json has no readable version")
    return metadata["version"]


def _skills_path(home, skills_dir):
    return Path(skills_dir).expanduser().absolute() if skills_dir is not None else home / ".agents" / "skills"


def _marked(target):
    return target.is_dir() and not target.is_symlink() and (target / MARKER).is_file()


def _not_ours(target):
    return (target.exists() or target.is_symlink()) and not _marked(target)


def _unsafe_install_target(target):
    """Directory links cannot grant ownership of their referents."""
    return (_not_ours(target) or (target / "agents").is_symlink() or
            any(path.is_symlink() and path.is_dir() for path in target.rglob("*")))


def _unlink_file_symlink(target):
    if target.is_symlink():
        os.unlink(target)


def _write_text(target, text):
    _unlink_file_symlink(target)
    target.write_text(text, encoding="utf-8")


def _remove_marked(targets, dry_run=False):
    """Remove only owned directories, leaving user paths in place."""
    lines = []
    prefix = "would " if dry_run else ""
    action = "would remove" if dry_run else "removed"
    for target in targets:
        if _not_ours(target):
            lines.append(f"{prefix}skipped (not ours): {target}")
        elif _marked(target):
            if not dry_run:
                shutil.rmtree(target)
            lines.append(f"{action}: {target}")
    return lines


def _install_runtime(runtime, plugin_dir, version, dry_run):
    """Keep fx at a stable location shared by portable skills and role prompts."""
    prefix = "would " if dry_run else ""
    if _unsafe_install_target(runtime):
        return f"{prefix}skipped (not ours): {runtime}"
    if not dry_run:
        (runtime / "agents").mkdir(parents=True, exist_ok=True)
        _unlink_file_symlink(runtime / "fx")
        shutil.copyfile(plugin_dir / "scripts" / "fx", runtime / "fx")
        (runtime / "fx").chmod(0o755)
        _write_text(runtime / "VERSION", version + "\n")
        _write_text(runtime / MARKER, version + "\n")
    action = "would install" if dry_run else "installed"
    return f"{action}: {runtime}"


def _install_skill(target, portable, version, dry_run):
    prefix = "would " if dry_run else ""
    if _unsafe_install_target(target):
        return f"{prefix}skipped (not ours): {target}"
    if not dry_run:
        target.mkdir(parents=True, exist_ok=True)
        _write_text(target / "SKILL.md", portable)
        _write_text(target / MARKER, version + "\n")
    action = "would install" if dry_run else "installed"
    return f"{action}: {target}"


def install(home: str, plugin_dir: str, skills_dir: str | None = None, dry_run: bool = False) -> list[str]:
    """Refresh generated skills and the shared runtime without claiming user directories."""
    home = Path(home).expanduser().absolute()
    plugin_dir = Path(plugin_dir)
    skills = _skills_path(home, skills_dir)
    runtime = home / ".software-factory"
    version = _plugin_version(plugin_dir)
    agents = sorted((plugin_dir / "agents").glob("*.md"))
    roles = [agent.stem for agent in agents]
    sources = sorted((plugin_dir / "skills").glob("*/SKILL.md"))
    transformed = {source.parent.name: transform_skill(source.read_text(encoding="utf-8"),
                   source.parent.name, str(runtime / "fx"), str(skills), roles) for source in sources}
    portable_agents = {agent.name: _merge_guard_guidance(_portable_agent(agent.read_text(encoding="utf-8"),
                       str(runtime / "fx"), str(skills), roles), agent.stem) for agent in agents}
    runtime_skipped = _unsafe_install_target(runtime)
    lines = [_install_runtime(runtime, plugin_dir, version, dry_run)]
    if not dry_run and not runtime_skipped:
        for name, portable in portable_agents.items():
            _write_text(runtime / "agents" / name, portable)
    for stage, portable in transformed.items():
        target = skills / f"{SKILL_PREFIX}{stage}"
        lines.append(_install_skill(target, portable, version, dry_run))
    stale = [target for target in sorted(skills.glob(f"{SKILL_PREFIX}*"))
             if target.name[len(SKILL_PREFIX):] not in transformed]
    lines.extend(_remove_marked(stale, dry_run))
    if runtime_skipped:
        lines.append(f"warning: skills reference {runtime / 'fx'} which was not installed by this tool")
    return lines


def _uninstall(home, skills_dir=None, dry_run=False):
    home = Path(home).expanduser().absolute()
    skills = _skills_path(home, skills_dir)
    targets = [*sorted(skills.glob(f"{SKILL_PREFIX}*")), home / ".software-factory"]
    return _remove_marked(targets, dry_run)


def uninstall(home: str, skills_dir: str | None = None) -> list[str]:
    """Remove generated skills and the marked shared runtime."""
    return _uninstall(home, skills_dir)


def _destinations(home, extras):
    """Always include shared skills, installing once per physical destination."""
    home = Path(home).expanduser().absolute()
    destinations = []
    seen = set()
    for candidate in [home / ".agents" / "skills", *(extras or [])]:
        path = Path(candidate).expanduser().absolute()
        realpath = path.resolve()
        if realpath not in seen:
            seen.add(realpath)
            destinations.append(str(path))
    return destinations


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="show actions without writing")
    parser.add_argument("--uninstall", action="store_true", help="remove generated files")
    parser.add_argument("--skills-dir", action="append", metavar="DIR", help="additional skill destination (repeatable)")
    parser.add_argument("--home", default="~", metavar="DIR", help="home directory (default: ~)")
    args = parser.parse_args(argv)
    plugin_dir = Path(__file__).resolve().parent.parent
    try:
        version = _plugin_version(plugin_dir)
        warnings = set()
        printed_actions = set()
        for skills_dir in _destinations(args.home, args.skills_dir):
            if args.uninstall:
                lines = _uninstall(args.home, skills_dir, args.dry_run)
            else:
                lines = install(args.home, str(plugin_dir), skills_dir, args.dry_run)
            for line in lines:
                if line.startswith("warning:"):
                    warnings.add(line)
                elif line not in printed_actions:
                    print(line)
                    printed_actions.add(line)
        action = "removed" if args.uninstall else "installed"
        if args.dry_run:
            action = "would remove" if args.uninstall else "would install"
        print(f"software-factory {version} {action}")
        for warning in sorted(warnings):
            print(warning)
    except (OSError, ValueError) as error:
        print(f"install error: {error}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())

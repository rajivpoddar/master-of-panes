#!/usr/bin/env python3
"""Prepare the dedicated workspace; do not create or start a pane or edit global settings."""
import argparse
import json
from pathlib import Path
import secrets
import shlex
import stat
import sys


def install_file(target, contents):
    try:
        with target.open("x") as stream:
            stream.write(contents)
    except FileExistsError:
        if target.read_text() != contents:
            raise SystemExit(f"Refusing to overwrite {target}")


RECALL_BEGIN = "<!-- mop-cto-recall:begin -->"


AGENT_NAME = "heydonna-cto"
SPRINTO_NOTE = """
## Sprinto

There are no agy MCP servers. MoP stays script-based. Query Sprinto by piping a
JSON-RPC request body to `{bin}`. It POSTs to https://mcp.sprinto.com/mcp using
headers from ~/.claude/scripts/sprinto-mcp-headers.py and never prints the token.
"""


def install_persona(workspace, source, persona):
    """Write the --agent persona outside the app repo. agy discovers it by name."""
    body_path = persona or (source / "cto-agent-body.md")
    if not body_path.is_file():
        raise SystemExit(f"Missing CTO persona: {body_path}")
    body = body_path.read_text()
    if body.startswith("+ ") or "\n+ " in body:
        raise SystemExit(f"Refusing persona with a stray diff marker: {body_path}")
    agent_dir = workspace / "agents" / AGENT_NAME
    if agent_dir.is_symlink():
        raise SystemExit(f"Expected a local agent directory: {agent_dir}")
    agent_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    script_src = source / "sprinto-query.py"
    bin_dir = workspace / "bin"
    bin_dir.mkdir(mode=0o700, exist_ok=True)
    script = bin_dir / "sprinto-query"
    install_file(script, script_src.read_text())
    script.chmod(stat.S_IRWXU)
    note = SPRINTO_NOTE.format(bin=script)
    recall = (source / "cto-agy-recall-section.md").read_text().rstrip("\n")
    agent = "\n".join([
        "---",
        f"name: {AGENT_NAME}",
        "description: HeyDonna CTO (Abhijit) on the agy pane. Architectural review and PM guidance, not the default coder.",
        "mainAgent: true",
        "subagent: false",
        "---",
        body.rstrip("\n"),
        "",
        recall,
        note,
    ])
    install_file(agent_dir / "agent.md", agent)


def install_recall(workspace, source, target):
    """Expose the recall skill to agy and add its --no-index usage to AGENTS.md.

    The skill is a symlink to the live ~/.claude/skills/recall, so updates to
    recall.py reach agy without a reinstall. AGENTS.md is the role file authored
    at cutover: it is never created or rewritten here, only given one marked
    block, once.
    """
    skills = workspace / ".agents" / "skills"
    skills.mkdir(mode=0o700, parents=True, exist_ok=True)
    if skills.is_symlink():
        raise SystemExit(f"Expected a local skills directory: {skills}")
    recall_src = (Path.home() / ".claude" / "skills" / "recall").resolve(strict=True)
    if not (recall_src / "SKILL.md").is_file():
        raise SystemExit(f"Missing recall skill: {recall_src}")
    link = skills / "recall"
    if link.is_symlink():
        if link.resolve() != recall_src:
            raise SystemExit(f"Refusing to retarget {link}")
    elif link.exists():
        raise SystemExit(f"Refusing to replace {link}")
    else:
        link.symlink_to(recall_src, target_is_directory=True)
    section = (source / "cto-agy-recall-section.md").read_text()
    install_file(target / "recall-section.md", section)
    agents = workspace / "AGENTS.md"
    if not agents.is_file() or agents.is_symlink():
        print(f"{agents} not present yet; add {target / 'recall-section.md'} to it, or rerun this installer afterwards")
    elif RECALL_BEGIN not in agents.read_text():
        with agents.open("a") as stream:
            stream.write("\n" + section)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", type=Path)
    parser.add_argument("--persona", type=Path, default=None,
                        help="persona body; default is cto-agent-body.md beside this installer")
    args = parser.parse_args()
    path = args.workspace.resolve(strict=True)
    if path == Path.home() or (path / ".git").exists():
        raise SystemExit("Expected a dedicated CTO workspace, not HOME or a repo root")
    target = path / ".mop"
    target.mkdir(mode=0o700, exist_ok=True)
    if target.is_symlink() or target.stat().st_mode & 0o077:
        raise SystemExit(f"Expected a private workspace configuration directory: {target}")
    source = Path(__file__).resolve().parent
    for name in ("launch-cto-agy.sh", "agy-hook-relay.py"):
        install_file(target / name, (source / name).read_text())
    install_persona(path, source, args.persona)
    token = target / "hook-token"
    try:
        with token.open("x") as stream:
            stream.write(secrets.token_hex(32) + "\n")
    except FileExistsError:
        if token.is_symlink() or token.stat().st_mode & 0o077 or len(token.read_text().strip()) != 64:
            raise SystemExit(f"Invalid existing hook token: {token}")
    command = shlex.join([sys.executable, "-I", str(target / "agy-hook-relay.py")])
    hooks_dir = path / ".agents"
    hooks_dir.mkdir(mode=0o700, exist_ok=True)
    if hooks_dir.is_symlink():
        raise SystemExit(f"Expected a local hooks directory: {hooks_dir}")
    hooks = {"mop-cto-lifecycle": {event: [{"command": command}]
                                  for event in ("PreInvocation", "PostInvocation", "Stop")}}
    install_file(hooks_dir / "hooks.json", json.dumps(hooks, indent=2) + "\n")
    install_recall(path, source, target)
    print(f"Prepared agy launcher and hooks in {target}; nothing started")


if __name__ == "__main__":
    import os
    os.umask(0o077)
    main()

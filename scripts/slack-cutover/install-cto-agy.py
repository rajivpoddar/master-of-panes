#!/usr/bin/env python3
"""Prepare the dedicated workspace; do not create or start a pane or edit global settings."""
import argparse
import json
import os
from pathlib import Path
import re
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


def install_managed(target, contents):
    """Write a file this installer owns, replacing older content atomically (no partial reads)."""
    if target.is_symlink():
        raise SystemExit(f"Refusing to write through a symlink: {target}")
    if target.exists() and target.read_text() == contents:
        return
    mode = target.stat().st_mode & 0o777 if target.exists() else 0o600
    tmp = target.with_name(f".{target.name}.tmp{os.getpid()}")
    with tmp.open("w") as stream:
        stream.write(contents)
    tmp.chmod(mode)
    os.replace(tmp, target)


RECALL_BEGIN = "<!-- mop-cto-recall:begin -->"


AGENT_NAME = "heydonna-cto"
SPRINTO_NOTE = """
## Sprinto

There are no agy MCP servers. MoP stays script-based. Query Sprinto by piping a
JSON-RPC request body to `{bin}`. It POSTs to https://mcp.sprinto.com/mcp using
headers from ~/.claude/scripts/sprinto-mcp-headers.py and never prints the token.
"""


RULE_PREFIX = "mop-cto-"
RULE_FRONTMATTER = "---\ntrigger: always_on\n---\n"
# agy truncates any one rule file past 24,000 bytes. Stay far below it so nothing is cut.
RULE_TARGET_BYTES = 8000
RULE_HARD_BYTES = 20000


def split_blocks(text):
    """Split markdown into heading-led blocks (fence-aware); oversized blocks split at blank lines."""
    blocks, current, fenced = [], [], False
    for line in text.rstrip("\n").split("\n"):
        if line.startswith("```"):
            fenced = not fenced
        if line.startswith("## ") and not fenced and current:
            blocks.append("\n".join(current))
            current = []
        current.append(line)
    blocks.append("\n".join(current))
    out = []
    for block in blocks:
        if len(block.encode()) <= RULE_TARGET_BYTES:
            out.append(block)
            continue
        piece = ""
        for para in block.split("\n\n"):
            if piece and len((piece + "\n\n" + para).encode()) > RULE_TARGET_BYTES:
                out.append(piece)
                piece = para
            else:
                piece = piece + "\n\n" + para if piece else para
        out.append(piece)
    return out


def pack_parts(blocks):
    parts, current = [], ""
    for block in blocks:
        if current and len((current + "\n\n" + block).encode()) > RULE_TARGET_BYTES:
            parts.append(current)
            current = block
        else:
            current = current + "\n\n" + block if current else block
    parts.append(current)
    return parts


def install_rules(workspace, source, persona):
    """Write the CTO persona as always-on agy rule files in <workspace>/.agents/rules.

    Plain `agy` loads ~/.gemini/config/rules for every session, so the persona
    must not live there. It loads <dir>/.agents/rules/*.md only for a process
    whose cwd is that directory or which was started with --add-dir <dir>.
    The launcher passes --add-dir of this workspace and does not publish the
    files globally. Every part stays far below agy's 24,000-byte per-file
    truncation and carries a numbered marker, so a pane can prove all parts loaded.
    """
    body_path = persona or (source / "cto-agent-body.md")
    if not body_path.is_file():
        raise SystemExit(f"Missing CTO persona: {body_path}")
    body = body_path.read_text()
    if body.startswith("+ ") or "\n+ " in body:
        raise SystemExit(f"Refusing persona with a stray diff marker: {body_path}")
    bin_dir = workspace / "bin"
    bin_dir.mkdir(mode=0o700, exist_ok=True)
    script = bin_dir / "sprinto-query"
    install_managed(script, (source / "sprinto-query.py").read_text())
    script.chmod(stat.S_IRWXU)
    recall = (source / "cto-agy-recall-section.md").read_text().rstrip("\n")
    blocks = split_blocks(body) + [recall + "\n" + SPRINTO_NOTE.format(bin=script).rstrip("\n")]
    parts = pack_parts(blocks)
    agents = workspace / ".agents"
    if agents.is_symlink():
        raise SystemExit(f"Expected a local agents directory: {agents}")
    agents.mkdir(mode=0o700, exist_ok=True)
    rules = agents / "rules"
    if rules.is_symlink():
        raise SystemExit(f"Expected a local rules directory: {rules}")
    rules.mkdir(mode=0o700, exist_ok=True)
    wanted = set()
    for index, text in enumerate(parts, 1):
        name = f"{RULE_PREFIX}{index:02d}.md"
        marker = f"<!-- mop-cto-persona part {index}/{len(parts)} -->"
        contents = f"{RULE_FRONTMATTER}{marker}\n{text.rstrip(chr(10))}\n"
        if len(contents.encode()) >= RULE_HARD_BYTES:
            raise SystemExit(f"Persona part {name} is too large for agy ({len(contents.encode())} bytes)")
        install_managed(rules / name, contents)
        wanted.add(name)
    for old in rules.glob(f"{RULE_PREFIX}[0-9][0-9].md"):
        if old.name not in wanted:
            old.unlink()  # generated by this installer; superseded by the current numbering
    # The previous cutover wrote the same parts at <workspace>/rules and symlinked
    # them into ~/.gemini/config/rules, which made every agy session the CTO.
    legacy = workspace / "rules"
    if legacy.is_dir() and not legacy.is_symlink():
        for old in legacy.glob(f"{RULE_PREFIX}[0-9][0-9].md"):
            old.unlink()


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
        install_managed(target / name, (source / name).read_text())
        (target / name).chmod(0o700)
    install_rules(path, source, args.persona)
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
    lifecycle = {event: [{"command": command}] for event in ("PreInvocation", "PostInvocation", "Stop")}
    # PreToolUse is grouped by matcher: the guard answers allow/deny for run_command only.
    lifecycle["PreToolUse"] = [{"matcher": "run_command", "hooks": [{"command": command}]}]
    install_managed(hooks_dir / "hooks.json", json.dumps({"mop-cto-lifecycle": lifecycle}, indent=2) + "\n")
    install_recall(path, source, target)
    print(f"Prepared agy launcher and hooks in {target}; nothing started")


if __name__ == "__main__":
    import os
    os.umask(0o077)
    main()

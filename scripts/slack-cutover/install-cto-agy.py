#!/usr/bin/env python3
"""Prepare the dedicated workspace; do not create or start a pane or edit global settings."""
import argparse
import json
from pathlib import Path
import secrets
import shlex
import sys


def install_file(target, contents):
    try:
        with target.open("x") as stream:
            stream.write(contents)
    except FileExistsError:
        if target.read_text() != contents:
            raise SystemExit(f"Refusing to overwrite {target}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", type=Path)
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
    print(f"Prepared agy launcher and hooks in {target}; nothing started")


if __name__ == "__main__":
    import os
    os.umask(0o077)
    main()

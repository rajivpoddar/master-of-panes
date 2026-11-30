"""Exercise the launcher and real pi RPC process without sending a model request off-host."""
import json
import os
import re
import shutil
import subprocess
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from xml.etree import ElementTree

import pytest

ASSETS = Path(__file__).parents[1] / "shared-assets/claude/scripts"
LAUNCHER = (ASSETS / "proxy-agent.sh").read_text()
PI_BIN = shutil.which("pi")


@contextmanager
def _relay(messages):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            messages.extend(request["messages"])
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            chunk = {"id": "local", "object": "chat.completion.chunk", "created": 1, "model": request["model"],
                     "choices": [{"index": 0, "delta": {"role": "assistant", "content": "DONE: fixture"},
                                  "finish_reason": "stop"}]}
            self.wfile.write(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode())

        def log_message(self, *_args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join()


def _slice(start, end):
    first = LAUNCHER.index(start)
    return LAUNCHER[first:LAUNCHER.index(end, first)]


def _skill(root, name, description="fixture", body="", declared=None):
    path = root / name / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(f"---\nname: {declared or name}\ndescription: {description}\n---\n{body}\n", encoding="utf-8")
    return path


@pytest.mark.skipif(not PI_BIN, reason="pi CLI is not installed")
@pytest.mark.parametrize("pm,disabled", [(False, False), (True, False), (False, True)])
def test_pi_launch_prompt_receives_skill_note_filtered_index_and_agent_doc(tmp_path, pm, disabled):
    home, cwd, job = (tmp_path / name for name in ("home space", "checkout space", "job space"))
    job.mkdir()
    gen = home / ".claude/scripts/proxy-skill-overrides.py"
    gen.parent.mkdir(parents=True)
    gen.symlink_to(ASSETS / gen.name)
    user_skills = home / ".claude/skills"
    known = _skill(user_skills, "launch-agent", "Dispatch a proxy lane.", "Read Skill(transitive-extra).")
    chain = _skill(user_skills, "transitive-extra")
    _skill(user_skills, "unrelated")
    related = _skill(user_skills, "vitest-fixture", "ABCDEFGHIJKLMNOPQRSTUVWXYZ" * 5)
    explicit = _skill(user_skills, "only-via-env", "ABCDEFGHIJKLMNOPQRSTUVWXYZ" * 5)
    alias = _skill(user_skills, "only-via-brief", declared="fixture-alias")
    command = home / ".claude/commands/launch-agent-command.md"
    command.parent.mkdir()
    command.write_text("command-only fixture\n")
    if pm:
        repo_root = home / "Downloads/projects/heydonna-app/.claude/skills"
        plugin = home / ".claude/pm-skills-plugin/skills"
        plugin.parent.mkdir()
        plugin.symlink_to(repo_root)
        invocation = "pm-skills:repo-special"
    else:
        repo_root = cwd / ".claude/skills"
        invocation = "repo-special"
    _skill(repo_root, "repo-special", ">-\n  Project description\n  folded onto one line.")
    _skill(cwd / ".pi/skills", "autodiscovery-must-stay-off")
    agent = cwd / ".claude/agents/fixture.md"
    agent.parent.mkdir(parents=True, exist_ok=True)
    agent.write_text(f"---\nname: fixture\ntools: Bash, Read\n---\nAgent policy: use Skill({invocation}).\n")
    prompt = job / "brief.md"
    prompt.write_text("Current resume brief\n")
    original = job / "original.md"
    original.write_text("Use Skill(only-via-brief) and Skill(launch-agent-command).\n")
    settings = job / "settings.json"
    settings.write_text("{}\n")
    shim = home / ".claude/scripts/pi-lane"
    shim.symlink_to(ASSETS / "pi-lane", target_is_directory=True)
    env = {
        "HOME": str(home), "PATH": os.environ["PATH"], "CWD": str(cwd), "TYPE": "fixture",
        "PM_ROLE": str(int(pm)), "MODEL_ID": "pi/inkling-2-mini", "LAUNCH_MODEL": "pi/inkling-2-mini",
        "STAMP": "fixture", "MAX_TURNS": "3", "SETTING_SOURCES": "user", "SAFETY_SETTINGS": str(settings),
        "PROMPT_FILE": str(prompt), "PROXY_RESUME_ORIGINAL": str(original), "JOB_DIR": str(job),
        "LOG": str(job / "runner.log"), "PROXY_PI_BIN": PI_BIN,
        "PROXY_PI_STATE_DIR": str(job / "pi-state"), "TMPDIR": str(job),
        "PROXY_AGENT_SKILL_ALLOWLIST": "0" if disabled else "1",
        "PROXY_AGENT_SKILL_ALLOW_EXTRA": "only-via-env", "PROXY_AGENT_SKILL_DESC_CHARS": "80",
    }
    script = ("set -euo pipefail\n"
              + _slice('AGENT_FILE=""', "# CLIProxyAPI env")
              + _slice("ARGS=(-p ", "# Measure after launch preparation")
              + _slice("# Pi uses the same NOTE", '[[ "$OUT" = /* ]]')
              + "{\n" + _slice("  printf '{ cat %q;", "  # Structured exit result contract")
              + '[[ " ${ARGS[*]} " == *" --strict-mcp-config "* ]]\n'
              + 'printf "%q " "$CLAUDE_BIN" "${ARGS[@]}"; printf "< %q\\n" "$JOB_DIR/prompt0.md"\n'
              + '} > "$JOB_DIR/runner.sh"\n'
              + 'bash "$JOB_DIR/runner.sh"\n')
    messages = []
    with _relay(messages) as base_url:
        run = subprocess.run(["/bin/bash", "-c", script], cwd=cwd, env={**env, "PROXY_PI_BASE_URL": base_url},
                             capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    text = next(m["content"] for m in messages if m["role"] == "user")
    system = next(m["content"] for m in messages if m["role"] in ("system", "developer"))
    assert "NOTE: Project skills may not be discoverable through Skill in proxy sessions." in str(text)
    assert "Current resume brief" in str(text)
    assert f"Agent policy: use Skill({invocation})." in system
    listing = re.search(r"<available_skills>.*?</available_skills>", system, re.S)
    assert listing, "native pi skill listing missing"
    skills = ElementTree.fromstring(listing.group())
    entries = {s.findtext("name"): (s.findtext("description"), Path(s.findtext("location")).resolve()) for s in skills}
    assert entries["launch-agent"] == ("Dispatch a proxy lane.", known.resolve())
    assert entries["repo-special"] == ("Project description folded onto one line.", (repo_root / "repo-special/SKILL.md").resolve())
    assert entries["fixture-alias"] == ("fixture", alias.resolve())
    assert entries["transitive-extra"][1] == chain.resolve()
    description = "ABCDEFGHIJKLMNOPQRSTUVWXYZ" * 5
    assert entries["only-via-env"] == (description[:79] + "…", explicit.resolve())
    related_cap = 80 if disabled else 64
    assert entries["vitest-fixture"] == (description[:related_cap - 1] + "…", related.resolve())
    assert ("unrelated" in entries) == disabled
    assert "launch-agent-command" not in entries and "autodiscovery-must-stay-off" not in entries

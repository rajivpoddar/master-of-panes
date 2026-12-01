"""A capacity-stop relaunch exposes its actual brief without losing resume semantics."""
import importlib.util
import shlex
import subprocess
from pathlib import Path

SCRIPTS = Path(__file__).parents[1] / 'shared-assets/claude/scripts'


def test_capacity_resume_command_exposes_brief_and_preserves_resume(monkeypatch, tmp_path):
    path = SCRIPTS / 'proxy-run-state.py'
    module_spec = importlib.util.spec_from_file_location('proxy_run_state', path)
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    monkeypatch.setenv('PROXY_AGENT_LAUNCHER', '/tmp/launcher with spaces')
    brief = str(tmp_path / 'brief with spaces.md')
    cmd = module.resume_command('proxy-lane', {'brief': brief, 'type': 'hd-builder'}, {'model': 'inkling-2-mini'})
    words = shlex.split(cmd)
    assert words == ['env', 'PROXY_AGENT_NAME=proxy-lane', '/tmp/launcher with spaces',
                     'hd-builder', brief, '--resume', 'proxy-lane', '--model', 'inkling-2-mini']
    source = (SCRIPTS / 'proxy-agent.sh').read_text()
    parser = source[source.index('RESUME_NAME=""'):source.index('MODEL_EXPLICIT=0')]
    shell = parser + '\nprintf "%s\\n%s\\n%s\\n%s\\n" "$RESUME_NAME" "$TYPE" "$PROMPT_FILE" "$1"\n'
    result = subprocess.run(['bash', '-c', shell, 'parser', *words[3:]], text=True, capture_output=True, check=True)
    assert result.stdout.splitlines() == ['proxy-lane', 'resume', '', '--model']


def test_legacy_resume_command_remains_supported():
    source = (SCRIPTS / 'proxy-agent.sh').read_text()
    parser = source[source.index('RESUME_NAME=""'):source.index('MODEL_EXPLICIT=0')]
    shell = parser + '\nprintf "%s\\n%s\\n" "$RESUME_NAME" "$1"\n'
    result = subprocess.run(['bash', '-c', shell, 'parser', '--resume', 'proxy-lane', '--model', 'm'],
                            text=True, capture_output=True, check=True)
    assert result.stdout.splitlines() == ['proxy-lane', '--model']

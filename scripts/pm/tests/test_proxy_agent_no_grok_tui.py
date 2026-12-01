"""Exercise the launcher's quota loader without starting a lane or calling a provider."""
import json
import os
from pathlib import Path
import re
import subprocess


LAUNCHER = Path(__file__).resolve().parents[1] / 'shared-assets/claude/scripts/proxy-agent.sh'


def test_quota_loader_never_spawns_grok_tui(tmp_path):
    source = LAUNCHER.read_text()
    # The launcher performs work at top level, so load only the real quota functions.
    names = ('read_cache', 'write_cache', 'norm_rf', 'load_probes')
    funcs = '\n'.join(re.search(rf'(?ms)^proxy_agent_{name}\(\) \{{\n.*?^\}}$', source)[0] for name in names)
    stub = tmp_path / '.claude/scripts/grok-weekly-usage.sh'
    stub.parent.mkdir(parents=True)
    stub.write_text('#!/bin/bash\nprintf called > "$HOME/grok-tui-started"\n'
                    'printf \'{"used_pct":42,"resets":"tomorrow"}\\n\'\n')
    stub.chmod(0o755)
    script = funcs + '''
proxy_agent_probe_gemini() { printf '0.5\\n0.6\\n0.7\\n0.8\\n'; }
proxy_agent_probe_grok() { printf '200\\n'; }
proxy_agent_read_until() { printf '0\\n'; }
proxy_agent_clarify_claude() { printf '%s\\n%s\\n' "$1" "$3"; }
proxy_agent_load_probes "$HOME"
'''

    def load():
        return subprocess.run(['/bin/bash', '-eu', '-c', script], timeout=10, check=True,
                              env={'HOME': str(tmp_path), 'PATH': os.environ['PATH']},
                              capture_output=True, text=True).stdout.splitlines()

    assert load() == ['0.5', '200', '0.6', '0.7', 'none', '', '0.8']
    cache = tmp_path / 'quota.json'
    old = json.loads(cache.read_text())
    assert (old['grok_used_pct'], old['grok_resets']) == ('none', '')
    cache.write_text(json.dumps({**old, 'grok_used_pct': '42', 'grok_resets': 'tomorrow'}))
    assert load() == ['0.5', '200', '0.6', '0.7', 'none', '', '0.8']
    assert not (tmp_path / 'grok-tui-started').exists()

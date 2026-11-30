"""Exercise the launcher's tool and MCP argument preparation without launching a lane."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


LAUNCHER = (Path(__file__).parents[1] /
            "shared-assets/claude/scripts/proxy-agent.sh").read_text()
TOOLS = LAUNCHER[LAUNCHER.index('TOOLS="$(awk'):LAUNCHER.index('# CLIProxyAPI env')]
MCP = LAUNCHER[LAUNCHER.index('CLAUDE_BIN="$(command -v claude)"'):
               LAUNCHER.index('[[ "$OUT" = /* ]]')]


class ProxyAgentMcpTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.agent = self.home / 'agent.md'
        self.config = self.home / '.claude.json'
        self.job = self.home / 'job'
        self.job.mkdir()
        self.mcp_config = self.job / 'mcp.json'
        self.server = {'type': 'http', 'url': 'https://example.invalid/mcp',
                       'headersHelper': 'synthetic-header-helper'}
        self.config.write_text(json.dumps({'mcpServers': {
            'review_data': self.server, 'unrelated': {'command': 'must-not-run'},
        }}))

    def launch_args(self, definition, model='claude-example'):
        self.agent.write_text(definition)
        return subprocess.run(
            ['bash', '-c', 'AGENT_FILE=$1; JOB_DIR=$2; MODEL_ID=$3; ARGS=()\n'
             + TOOLS + MCP + '\nfor arg in "${ARGS[@]}"; do printf "%s\\n" "$arg"; done',
             'test', str(self.agent), str(self.job), model],
            env={**os.environ, 'HOME': str(self.home)}, text=True, capture_output=True,
        )

    def test_default_is_strict_on_each_claude_route_but_not_pi(self):
        definition = ('---\ntools: Bash # mcp__review_data__comment\n---\n'
                      'Mention mcp__review_data__body without declaring it.')
        self.config.write_text('this config must not be read')
        for model in ('claude-example', 'gpt-example', 'inkling-2-mini', 'pi/inkling-2-mini'):
            with self.subTest(model=model):
                run = self.launch_args(definition, model)
                self.assertEqual(run.returncode, 0, run.stderr)
                expected = [] if model.startswith('pi/') else ['--strict-mcp-config']
                self.assertEqual(run.stdout.splitlines(), expected)
                self.assertFalse(self.mcp_config.exists())

    def test_loads_only_declared_servers_from_the_selected_definition(self):
        run = self.launch_args('---\ntools:\n  - Bash\n  - "mcp__review_data__get"\n'
                               '  - mcp__review_data__getSummary\n---\n')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.splitlines(),
                         ['--strict-mcp-config', '--mcp-config', str(self.mcp_config)])
        self.assertEqual(json.loads(self.mcp_config.read_text()),
                         {'mcpServers': {'review_data': self.server}})
        self.assertEqual(self.mcp_config.stat().st_mode & 0o777, 0o600)

    def test_missing_registration_refuses_instead_of_inheriting_other_servers(self):
        run = self.launch_args('---\ntools: [Bash, mcp__not_registered__get]\n---\n')
        self.assertEqual(run.returncode, 2)
        self.assertIn('mcp_server_not_registered names=not_registered', run.stderr)
        self.assertFalse(self.mcp_config.exists())

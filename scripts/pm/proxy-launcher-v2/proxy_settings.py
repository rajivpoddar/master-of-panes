"""Per-lane settings; never edits the operator's UserPromptSubmit chain."""
import json
import os
from pathlib import Path
import re
import shlex
import subprocess

import harness_guard
import proxy_last_run
from proxy_launcher import HOME, PM_REPO, PY, WORKTREES, atomic, helper
from proxy_pools import INK, first_line, runner_of

PM_PRETOOL = ('block-cto-mention-without-ladder', 'block-invalid-backlog-issue-create',
              'block-status-todo-without-ready-pool', 'block-missing-directive-contract-issue-create',
              'block-modal-secret-create')
# typescript-language-server indexes a whole worktree (hundreds of MB each), so it stays out of capped proxy lanes (Rajiv, CTO
# C0ALZJHGE49 ts 1796432756.879899). Interactive sessions keep it; pyright-lsp is left enabled. A --settings file outranks user settings.
LANE_PLUGINS_OFF = ('typescript-lsp@claude-plugins-official',)
COMPANION_ROLES = {'codex-diag-reviewer', 'codex-plan-reviewer', 'codex-code-reviewer', 'codex-qa-reviewer',
                   'codex-arch-reviewer', 'hd-planner', 'hd-builder', 'hd-proof-qa'}


def hook(matcher, command):
    return {'matcher': matcher, 'hooks': [{'type': 'command', 'command': command, 'timeout': 8}]}


def shared_hooks():
    pm = json.loads((PM_REPO / '.claude/settings.json').read_text())
    hooks = []
    for group in pm.get('hooks', {}).get('PreToolUse', []):
        selected = [h for h in group.get('hooks', []) if any(s in h.get('command', '') for s in PM_PRETOOL)]
        if selected:
            hooks.append({'matcher': group.get('matcher', ''), 'hooks': selected})
    if not all(any(s in h.get('command', '') for g in hooks for h in g['hooks']) for s in PM_PRETOOL):
        raise ValueError('PM_safety_hooks_incomplete')
    guards = HOME / '.claude/hooks'
    slot_guard = guards / 'block-raw-tmux-slot.sh'
    wrapper = guards / 'pretooluse-reason-wrapper.sh'
    if not all(path.is_file() and os.access(path, os.R_OK) for path in (slot_guard, wrapper)):
        raise ValueError('PM_slot_guard_missing')
    relay = HOME / '.local/share/master-of-panes/current/scripts/bulk_read_guard.py'
    hooks += [hook('Bash', shlex.join(['bash', str(wrapper), 'bash', str(slot_guard)])),
              hook('Bash', shlex.join(['bash', str(guards / 'block-force-push-rebase.sh')])),
              hook('Bash', shlex.join(['bash', str(guards / 'pretooluse-reason-wrapper.sh'),
                                        str(guards / 'block-rm-rf-with-clean-next-hint.py')]))]
    bulk_cmd = shlex.join(['bash', '-c', 'if [ -f "$1" ]; then python3 -I "$1"; fi; exit 0', '_', str(relay)])
    hooks += [hook(matcher, bulk_cmd) for matcher in ('Read', 'Bash')]
    fence_cmd = shlex.join(['bash', '-c', 'if [ -f "$1" ]; then python3 -I "$1" hook; [ "$?" = 2 ] && exit 2; fi; exit 0',
                          '_', helper('proxy-fence.py')])
    hooks.append(hook('Bash', fence_cmd))
    hooks.append(hook('Bash', shlex.join(['python3', '-I', str(HOME / '.local/share/master-of-panes/current/scripts/ssh_fence.py')])))
    return hooks


def read_block_hooks(job):
    """hd-builder lanes: deny Read, Grep, Glob and read-only Bash while the harness read-block marker exists (turn 25 with
    no progress). The shell test keeps the common case, no marker, free of a python start; a missing script allows."""
    script = Path(__file__).resolve().with_name('read_block_hook.py')
    marker = harness_guard.block_marker(job['dir'])
    cmd = shlex.join(['bash', '-c', 'if [ -f "$2" ] && [ -f "$1" ]; then python3 -I "$1" "$2"; [ "$?" = 2 ] && exit 2; fi; exit 0',
                      '_', str(script), str(marker)])
    return [hook(matcher, cmd) for matcher in ('Read', 'Grep', 'Glob', 'Bash')]


def wrapup_hooks(job, env):
    script = Path(__file__).resolve().with_name('read_block_hook.py')
    marker = harness_guard.block_marker(job['dir'])
    wrap = Path(job['dir']) / 'wrapup-block'
    try:
        snapshot = proxy_last_run.snapshot(job['original_brief'], env)
        handoff = str(snapshot[0]) if snapshot else ''
    except (OSError, ValueError):
        handoff = ''
    cmd = shlex.join(['bash', '-c', 'if [ -f "$3" ] && [ -f "$1" ]; then python3 -I "$1" "$2" "$4"; [ "$?" = 2 ] && exit 2; fi; exit 0',
                      '_', str(script), str(marker), str(wrap), handoff])
    return [hook('', cmd)]


def settings(job, env, brief, log):
    tmp = Path(job['dir'])
    pi = job['model'] == 'pi/' + INK
    native = job['model'] == INK and env.get('PROXY_AGENT_INKLING_FENCE') == '1'
    deny = ['git reset --hard*', 'git restore *', 'gh pr merge *', 'git push --force*', 'git push -f*']
    if any(marker in job['name'] for marker in ('heartbeat', 'hourly')) or re.match(r'^MODE:\s*(heartbeat|hourly)\b', first_line(brief), re.I):
        deny += ['gh run rerun*', 'gh run cancel*', 'gh workflow run*', 'gh pr ready*', 'gh pr close*', 'gh pr edit*',
                 '*pm-admit-ci.sh*', 'git push*']
    roots = ['/tmp', '/private/tmp'] + [str(HOME / p) for p in ('.heydonna/qa-convex-leases', '.npm', '.bun', '.cache',
                                                                 '.claude/state', '.claude/projects')]
    if os.environ.get('PROXY_AGENT_WORKTREES'):  # Linux worktree root outside /tmp (e.g. /srv/heydonna/worktrees); Mac default unchanged
        roots.append(str(WORKTREES))
    if job['type'] in COMPANION_ROLES:
        base = HOME / '.codex-companions'
        roots.extend(str(base / p) for p in ('sqlite', 'sessions', 'shell_snapshots', 'thread-writer-locks', 'log', 'ipc',
                     'tmp', 'cache', 'rollout-migrations', 'session_index.jsonl', '.sqlite-maintenance.lock',
                     '.tmp/plugins.sync.lock', '.tmp/rollout-compression.lock', '.tmp/rollout-maintenance.lock'))
        roots.extend(str(db) + suffix for db in sorted(base.glob('*.sqlite')) for suffix in ('', '-wal', '-shm'))
    exclusions = [prefix + script + ' *' for prefix in (str(HOME / '.claude/scripts') + '/', '~/.claude/scripts/')
                  for script in ('remote-test-box.sh', 'remote-browser-box.sh', 'remote-qa-spec.sh')]
    exclusions.append(str(HOME / '.local/share/master-of-panes/current/scripts/bulk-read-lane') + ' *')
    watched_claude = runner_of(job['model']) == 'claude' and harness_guard.lane_scope(job['name'], job['type'])
    pretool = shared_hooks() + (wrapup_hooks(job, env) if watched_claude else []) + (read_block_hooks(job) if job['type'] == 'hd-builder' else [])
    data = {'hooks': {'PreToolUse': pretool}, 'enabledPlugins': {name: False for name in LANE_PLUGINS_OFF}, 'permissions': {'deny': [f'Bash({d})' for d in deny]},
            'sandbox': {'enabled': pi, 'failIfUnavailable': pi, 'autoAllowBashIfSandboxed': True,
                        'allowUnsandboxedCommands': False, 'enableWeakerNetworkIsolation': True, 'excludedCommands': exclusions,
                        'filesystem': {'allowWrite': roots, 'denyWrite': [], 'denyRead': []}}}
    skill_args = ['--agent-file', job['agent_doc'], '--brief', job['original_brief']]
    if not job['pm_role']:
        skill_args += ['--cwd', job['cwd']]
    if env.get('PROXY_AGENT_SKILL_ALLOWLIST', '1') != '0':
        try:
            r = subprocess.run([*PY, helper('proxy-skill-overrides.py'), *skill_args], stdout=subprocess.PIPE,
                               stderr=log, env=env, timeout=15, text=True, check=True)
            overrides = json.loads(r.stdout)
            if isinstance(overrides.get('skillOverrides'), dict):
                data['skillOverrides'] = overrides['skillOverrides']
        except (OSError, subprocess.SubprocessError, ValueError):
            pass  # same discovery fallback as V1; not a permissions fallback
    path = tmp / 'settings.json'
    atomic(path, data)
    profile = None
    if native:
        resolved = sorted({os.path.realpath(p) for p in roots})
        if '/' in resolved:
            raise ValueError('unbounded_write_fence')
        profile = tmp / 'sandbox.sb'
        profile.write_text('\n'.join(['(version 1)', '(allow default)', '(deny file-write*)',
                                    '(allow file-write-data (literal "/dev/null"))'] +
                                    [f'(allow file-write* (subpath {json.dumps(p, ensure_ascii=False)}))' for p in resolved]))
    return path, profile, skill_args
"""Queued launch argv: options may lead, trail or sit between role and brief (queue-drain brief_unreadable:<repo>/<model> bug)."""
import importlib.util
import json
from pathlib import Path
import shlex
import sys

import pytest

LAUNCHER_DIR = Path(__file__).resolve().parents[1] / 'proxy-launcher-v2'
sys.path.insert(0, str(LAUNCHER_DIR))
import proxy_launcher as launcher  # noqa: E402

spec = importlib.util.spec_from_file_location('queue_argv_test_drain', LAUNCHER_DIR / 'proxy-queue-drain.py')
drain = importlib.util.module_from_spec(spec)
spec.loader.exec_module(drain)

MODEL = 'gpt-6.1-terra'


def row(tmp_path, words, name='lane-a', brief='', env=''):
    return {'name': name, 'cwd': str(tmp_path), 'brief': brief, 'type': '', 'issue': None, 'pr': None,
            'cmd': f'env {env} PROXY_AGENT_NAME={name} /launcher/proxy-agent.sh ' + ' '.join(shlex.quote(w) for w in words)}


@pytest.fixture
def brief(tmp_path):
    path = tmp_path / 'brief.md'
    path.write_text('MODE: IMPLEMENT\n')
    return path


@pytest.mark.parametrize('order', ['leading', 'interspersed', 'trailing'])
def test_model_position_does_not_move_the_brief(tmp_path, brief, order):
    words = {'leading': ['--model', MODEL, 'hd-builder', 'brief.md'],
             'interspersed': ['hd-builder', '--model', MODEL, 'brief.md'],
             'trailing': ['hd-builder', 'brief.md', '--model', MODEL]}[order]
    entry = row(tmp_path, words)
    assert drain.brief_problem(entry) is None
    assert drain.brief_path(entry) == str(brief)
    routed, argv = drain.v2_argv(entry, {})
    req = drain.v2_request(entry, routed, argv)
    assert (req.role, req.model, req.rung, req.resume) == ('hd-builder', MODEL, 1, False)
    assert 'MODE: IMPLEMENT' in req.brief


def test_plain_positional_order_and_rung(tmp_path, brief):
    entry = row(tmp_path, ['hd-builder', str(brief), '--rung', '2'])
    assert drain.brief_problem(entry) is None
    routed, argv = drain.v2_argv(entry, {})
    req = drain.v2_request(entry, routed, argv)
    assert (req.model, req.rung) == ('auto', 2)


def resume_row(tmp_path, runs, words, name='lane-a', brief=''):
    (runs / name).mkdir(parents=True, exist_ok=True)
    return row(tmp_path, words, name, brief, env=f'PROXY_AGENT_RUN_STATE_DIR={runs}')


def manifest(runs, name, **extra):
    (runs / name).mkdir(parents=True, exist_ok=True)
    (runs / name / 'manifest.json').write_text(json.dumps({'name': name, **extra}))


@pytest.mark.parametrize('words', [['--resume', 'lane-a'], ['--resume', 'lane-a', '--model', MODEL],
                                   ['--model', MODEL, '--resume', 'lane-a']])
def test_v2_resume_uses_the_stored_brief_only_when_argv_names_none(tmp_path, brief, words):
    runs = tmp_path / 'runs'
    manifest(runs, 'lane-a', launcher_v2='1', model_arg=MODEL)
    entry = resume_row(tmp_path, runs, words, brief=str(brief))
    assert drain.brief_problem(entry) is None
    assert drain.brief_path(entry) == str(brief)
    routed, argv = drain.v2_argv(entry, {})
    req = drain.v2_request(entry, routed, argv)
    assert (req.model, req.resume) == (MODEL, True)


def test_queue_compatible_resume_form_reads_argv_brief_not_the_stored_one(tmp_path, brief):
    runs = tmp_path / 'runs'
    manifest(runs, 'lane-a', launcher_v2='1', model_arg=MODEL)
    other = tmp_path / 'other.md'
    other.write_text('stored\n')
    entry = resume_row(tmp_path, runs, ['hd-builder', 'brief.md', '--resume', 'lane-a', '--model', MODEL], brief=str(other))
    assert drain.brief_path(entry) == str(brief)
    assert drain.brief_problem(entry) is None


def test_resume_for_another_lane_is_refused(tmp_path, brief):
    runs = tmp_path / 'runs'
    manifest(runs, 'lane-b', launcher_v2='1', model_arg=MODEL)
    entry = resume_row(tmp_path, runs, ['--resume', 'lane-b'], brief=str(brief))
    assert drain.brief_problem(entry) == 'resume_lane_mismatch'


@pytest.mark.parametrize('words', [['--model'], ['--model', MODEL], ['hd-builder'], ['hd-builder', 'brief.md', '--rung', '9'],
                                   ['hd-builder', 'brief.md', '--mod', MODEL], ['hd-builder', 'brief.md', '--nope'],
                                   ['hd-builder', 'brief.md', 'extra']])
def test_malformed_argv_is_rejected(tmp_path, brief, words):
    assert drain.brief_problem(row(tmp_path, words)).startswith('argv_malformed:')
    assert drain.brief_path(row(tmp_path, words)) == ''


def test_v1_keeps_its_positional_grammar(tmp_path, brief):
    runs = tmp_path / 'runs'
    manifest(runs, 'lane-a')  # no launcher_v2: the legacy launcher owns this lane
    ok = resume_row(tmp_path, runs, ['hd-builder', 'brief.md', '--resume', 'lane-a', '--model', MODEL])
    assert drain.launch_of(ok)[0] == 'v1'
    assert drain.brief_problem(ok) is None
    lead = resume_row(tmp_path, runs, ['--model', MODEL, '--resume', 'lane-a'])
    assert drain.brief_problem(lead).startswith('argv_malformed:')
    bare = resume_row(tmp_path, runs, ['--resume', 'lane-a', '--model', MODEL], brief=str(brief))
    assert drain.brief_problem(bare) is None


def test_launcher_and_queue_share_one_grammar(tmp_path, brief):
    for words in (['--model', MODEL, 'hd-builder', str(brief)], ['hd-builder', '--model', MODEL, str(brief)]):
        a = launcher.parse(words, {'PROXY_AGENT_NAME': 'lane-a'})
        assert (a.role, str(a.brief), a.model) == ('hd-builder', str(brief), MODEL)
    with pytest.raises(launcher.ArgvError):
        launcher.parse_launch(['hd-builder', str(brief), '--mod', MODEL])
    with pytest.raises(SystemExit):
        launcher.parse(['--model', MODEL], {})

"""Focused proof for lane-exit remote test-box lease release (proxy_lane_leases + the worker's finish()). A stub stands in for remote-test-box.sh."""
import fcntl
import json
import os
import threading
from pathlib import Path
import subprocess
import time

import pytest
import proxy_lane_leases as leases
import proxy_wt_reclaim
import proxy_worker as worker

LANE = 'proxy-build-99001'
A, B, C = 'rtbl-6c6e962124d46495-181033', 'rtbl-4d4917ae6e326f9b-182607', 'rtbl-72b9776069719e53-175025'
D, E, F = 'rtbl-aaaaaaaaaaaaaaaa-111111', 'rtbl-bbbbbbbbbbbbbbbb-222222', 'rtbl-cccccccccccccccc-333333'
MAC, EPH = 'rtb-mac-0557f2b85d7a46e3bd5e04171f38ad5b', 'rtb-eph-pm-1796380000'
LIST = f'''== Mac test boxes ==
BOX                          TYPE     OWNER            PR     AGE_MIN  TTL_MIN  BRANCH
{MAC} mac      {LANE}     15836  1        118      hd-builder/13364-x
rtb-mac-12a2e53e5178417b99a424dafc4cacca mac      proxy-other-1    15845  6        53       proxy-build-15456
boxes: 2/3
BOX                          TYPE     OWNER            PR     AGE_MIN  TTL_MIN  BRANCH
{EPH} cx33     {LANE}     15900  5        55       some/branch
boxes: 1/20
== browser pool (cx43, rtb-pool-NN, target 5) ==
POOL_BOX               STATE      OWNER                    TTL_MIN  LEASE_ALIAS/TICKET             PRIO
rtb-pool-02-232421     leased     qa-spec-s3-055ba567-85670 140      rtbl-53def4568a65b344-185658   P1
pool: 0 free / 1, 0 queued
== test pool (cx33, rtb-tpool-NN, target 8) ==
POOL_BOX               STATE      OWNER                    TTL_MIN  LEASE_ALIAS/TICKET             PRIO
rtb-tpool-01-054749    leased     {LANE}    3        {A}   P1
rtb-tpool-02-000528    leased     {LANE}-r2 148      rtbl-e224130251922fbc-190524   P1
rtb-tpool-03-043721    broken     {LANE}  -        {B}   P1
rtb-tpool-04-043128    releasing  {LANE}  -        rtbl-46dcefe80c5bbc07-185230   P1
rtb-tpool-05-043308    borrowed (test) {LANE} 118      {C}   P1
rtb-tpool-06-184905    leased     proxy-build-133880       119      rtbl-8caf63791f60e18c-190627   P1
queue:152a999eb35c     waiting    {LANE} - - P1
queue:19dd84f398a6     waiting    proxy-other-2  - - P1
pool: 0 free / 6, 2 queued
'''


@pytest.mark.parametrize('lane,want', [
    (LANE, [(MAC, ''), (EPH, ''), (A, 'rtb-tpool-01-054749'), (C, 'rtb-tpool-05-043308')]),
    (LANE + '-r2', [('rtbl-e224130251922fbc-190524', 'rtb-tpool-02-000528')]),  # a successor's lease is its own
    ('proxy-build-1338', []),  # a prefix of another lane's name is not that lane
    ('proxy-other-2', []),  # a queue ticket is not a lease
    ('qa-spec-s3-055ba567-85670', [('rtbl-53def4568a65b344-185658', 'rtb-pool-02-232421')]),
    ('nobody', []),
])
def test_only_this_lanes_held_boxes_are_found(lane, want):
    assert leases.owned(LIST, lane) == want


class Stub:
    """remote-test-box.sh stand-in: list prints LIST; down logs its argument and exits with rc-<target> (default 0), after sleep-<target> s."""

    def __init__(self, tmp):
        self.dir = tmp / 'stub'
        self.dir.mkdir()
        self.path = self.dir / 'rtb.sh'
        self.path.write_text('#!/bin/bash\nd=$(dirname "$0")\necho "$@" >> "$d/calls"\n'
                             'if [ "$1" = list ]; then [ ! -f "$d/list-fails" ] || exit 1; cat "$d/list.txt"; exit 0; fi\n'
                             '[ "$1" = down ] || exit 2\n[ ! -f "$d/sleep-$2" ] || sleep "$(cat "$d/sleep-$2")"\n'
                             'exit "$(cat "$d/rc-$2" 2>/dev/null || echo 0)"\n')
        self.path.chmod(0o755)
        (self.dir / 'list.txt').write_text(LIST)
        self.state = tmp / 'state'
        for pool in ('pool-cx33', 'pool'):
            (self.state / pool).mkdir(parents=True)
            (self.state / pool / '.lock').touch()

    def ledger(self, box, alias, pool='pool-cx33', **fields):
        (self.state / pool / (box + '.lease')).write_text(json.dumps({'box': box, 'alias': alias, 'owner': LANE, 'gen': 1, 'state': 'leased', **fields}))

    def extra_leases(self):
        """The PM 5 Dec shape: one lane owning many leases at once, in both ledgers and in states `down` cannot all finish."""
        self.ledger('rtb-tpool-03-043721', B, state='expired')
        self.ledger('rtb-pool-04-043128', D, pool='pool', borrowed_by_test=True)  # a cx43 box borrowed for tests
        self.ledger('rtb-tpool-04-043128', E, state='releasing')
        self.ledger('rtb-tpool-06-043308', F, state='broken')

    def calls(self):
        f = self.dir / 'calls'
        return f.read_text().splitlines() if f.exists() else []

    def set(self, name, text):
        (self.dir / name).write_text(str(text))

    def release(self, **kw):
        kw.setdefault('wait_s', 20)
        return leases.release(LANE, rtb=self.path, env={**os.environ, 'RTB_STATE': str(self.state)}, **kw)


@pytest.fixture
def stub(tmp_path):
    s = Stub(tmp_path)
    s.ledger('rtb-tpool-01-054749', A, last_cmd=1)  # no keepalive: nothing was running when the lane died
    s.ledger('rtb-tpool-05-043308', C, last_keepalive=int(time.time()) - 30)  # a foreground remote job was running
    return s


def test_exit_keeps_fresh_run_and_releases_missing_keepalive(stub):
    result = stub.release()
    assert sorted(c for c in stub.calls() if c.startswith('down')) == sorted(f'down {t}' for t in (MAC, EPH, A))
    assert set(result.released) == {MAC, EPH, A}
    assert (C, 'run_active_keepalive_fresh') in result.left
    assert f'{C}:run_active_keepalive_fresh' in result.note()


def test_a_stale_keepalive_does_not_count_as_live(stub):
    stub.ledger('rtb-tpool-05-043308', C, last_keepalive=int(time.time()) - 3600)
    assert C in stub.release().released


@pytest.mark.parametrize('rc', [75, 2, 1])
def test_a_down_refusal_is_left_noted_and_not_retried(stub, rc):
    stub.set(f'rc-{A}', rc)
    result = stub.release()
    assert (A, f'down_rc_{rc}') in result.left and A not in result.released
    assert f'{A}:down_rc_{rc}' in result.note()
    assert stub.calls().count(f'down {A}') == 1


def test_a_down_still_running_after_the_wait_is_left_pending(stub):
    stub.set(f'sleep-{A}', 4)
    started = time.monotonic()
    result = stub.release(wait_s=1)
    assert time.monotonic() - started < 3.5 and (A, 'down_pending') in result.left and MAC in result.released


def test_an_unverifiable_keepalive_is_left(stub):
    stub.ledger('rtb-tpool-01-054749', A, last_keepalive='soon')
    result = stub.release()
    assert (A, 'unverified') in result.left and f'down {A}' not in stub.calls()


def test_lock_contention_waits_then_reads(stub):
    with (stub.state / 'pool-cx33' / '.lock').open('r') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        timer = threading.Timer(0.3, lambda: fcntl.flock(lock, fcntl.LOCK_UN))
        timer.start()
        try:
            result = stub.release()
        finally:
            timer.join()
    assert A in result.released and (C, 'run_active_keepalive_fresh') in result.left


def test_a_lease_down_cannot_finish_is_left_and_named(stub):
    stub.ledger('rtb-tpool-01-054749', A, state='releasing')
    result = stub.release()
    assert (A, 'state_releasing') in result.left and A not in result.released and f'down {A}' not in stub.calls()


def test_an_expired_lease_of_the_lane_is_released(stub):
    stub.ledger('rtb-tpool-01-054749', A, state='expired')
    assert A in stub.release().released and f'down {A}' in stub.calls()


def test_multi_lease_exit_releases_every_lease_and_reports_the_rest(stub):
    stub.extra_leases()
    result = stub.release()
    assert set(result.released) == {MAC, EPH, A, B, D}
    assert set(result.left) == {(C, 'run_active_keepalive_fresh'), (E, 'state_releasing'), (F, 'state_broken')}
    assert sorted(c for c in stub.calls() if c.startswith('down')) == sorted(f'down {t}' for t in (MAC, EPH, A, B, D))
    note = result.note()
    assert all(t in note for t in (A, B, D, f'{E}:state_releasing', f'{F}:state_broken'))


def test_a_lease_record_with_a_bad_alias_is_reported_not_dropped(stub):
    stub.ledger('rtb-tpool-07-000001', 'not-an-alias')
    result = stub.release()
    assert ('rtb-tpool-07-000001', 'bad_alias') in result.left and 'not-an-alias' not in stub.calls()


def test_only_valid_targets_are_ever_passed_to_down(stub):
    stub.set('list.txt', LIST + f'rtb-tpool-07-105137    leased     {LANE}    3        rtb-tpool-07-105137   P1\n'
             f'rtb-pool-01-201609-x mac {LANE} 1 2 3 b\nrtb-$(touch-pwned) mac {LANE} 1 2 3 b\n')
    stub.release()
    downs = [c.split()[1] for c in stub.calls() if c.startswith('down')]
    assert all(leases.ALIAS.fullmatch(t) or leases.BOX.fullmatch(t) for t in downs) and not any('pool' in t and 'rtbl' not in t for t in downs)


def test_a_lane_name_still_live_elsewhere_releases_nothing(stub):
    result = stub.release(lane_live=lambda: 'live_lane_process')
    assert not any(c.startswith('down') for c in stub.calls())
    assert set(result.left) == {(t, 'live_lane_process') for t in (MAC, EPH, A)} | {(C, 'run_active_keepalive_fresh')}


def test_list_failures_and_a_missing_tool_fail_open(stub, tmp_path):
    stub.set('list-fails', 1)
    result = stub.release()
    assert ('list', 'unavailable') in result.left and (C, 'run_active_keepalive_fresh') in result.left
    assert result.released == [A] and f'down {A}' in stub.calls()
    assert leases.release(LANE, rtb=tmp_path / 'nope.sh').note() == ''
    stub.set('list.txt', LIST.replace(LANE, 'someone-else'))
    (stub.dir / 'list-fails').unlink()
    assert set(stub.release().released) == {A}  # ledger, not listing, owns pool attribution


def test_other_and_qa_owners_are_never_released(stub):
    stub.ledger('rtb-tpool-01-054749', A, owner=LANE + '-other')
    stub.ledger('rtb-tpool-05-043308', C, owner='qa-runner')
    result = stub.release()
    assert A not in result.released and C not in result.released
    assert f'down {A}' not in stub.calls() and f'down {C}' not in stub.calls()
    assert not leases.pool_owned(stub.state, 'qa-runner')[0]


def test_down_fences_old_generation_and_verified_reset_frees_box(tmp_path):
    root = Path.home() / '.claude/scripts'
    source = (root / 'remote-test-box.sh').read_text()
    functions = source.split('sub="${1:-}"; shift || true')[0].replace('\nmain() {\n', '\n', 1)
    (tmp_path / 'functions.sh').write_text(functions)
    fence = tmp_path / 'fence'
    fence.mkdir()
    (fence / 'gen').write_text('159')
    pool = tmp_path / 'pool'
    pool.mkdir()
    box = 'rtb-pool-03-115937'
    (pool / 'members').write_text(box + '\n')
    (pool / (box + '.gen')).write_text('159')
    (pool / (box + '.lease')).write_text(json.dumps(dict(box=box, alias=A, owner=LANE, gen=159, state='leased', leased_at=1, last_cmd=1, last_keepalive=int(time.time()), expires_at=1, prio=2)))
    reset = (root / 'rtb-pool-reset.sh').read_text().split('# ---- 2. fail-closed')[0]
    reset = reset.replace('R=/var/lib/rtb', 'R=' + str(fence)).replace('^(|[XRF]?[0-9]+|NONE)$', '^([XRF]?[0-9]+|NONE)?$')
    (tmp_path / 'cas.sh').write_text(reset + '\necho POOL_RESET_OK\n')
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    for name, body in [('flock', 'exit 0'), ('systemd-run', 'touch "$T/acted"')]:
        p = bindir / name
        p.write_text('#!/bin/sh\n' + body + '\n')
        p.chmod(0o755)
    script = '''source "$T/functions.sh"
pssh() { cat "$T/fence/gen"; }
mux_close() { :; }
rtb_provider_receipt() { :; }
pool_burst_destroy() { :; }
pool_reset() {
  POOL_RESET_OUT=$(bash "$T/cas.sh" "$2" "$3" "$4" "$5") || return $?
  printf 'F%s' "$4" > "$T/fence/gen"
}
cmd_down "$A"
'''
    env = dict(os.environ, T=str(tmp_path), A=A, RTB_STATE=str(tmp_path), RTB_POOL_KIND='browser', RTB_LEASE_PY=str(root / 'rtb-pool-lease.py'), PATH=str(bindir) + ':' + os.environ['PATH'])
    down = subprocess.run(['bash', '-c', script], env=env, capture_output=True, text=True)
    assert down.returncode == 0, down.stderr
    assert not (pool / (box + '.lease')).exists()
    assert (fence / 'gen').read_text() == 'F160'
    exec_source = source.split('cat > /usr/local/sbin/rtb-exec <<"EOF"\n', 1)[1].split('\nEOF', 1)[0]
    exec_source = exec_source.replace('/var/lib/rtb', str(fence))
    exe = tmp_path / 'rtb-exec'
    exe.write_text(exec_source)
    result = subprocess.run(['bash', str(exe), '159', 'touch', str(tmp_path / 'acted')], env=env, capture_output=True, text=True)
    assert result.returncode == 75 and 'RTB_FENCED' in result.stderr
    assert not (tmp_path / 'acted').exists()


# --- the worker's finish(): the note reaches the PROXY_STOP line; every exit releases except unknown custody; the switch keeps them ---

def make_lane(tmp_path, monkeypatch, stub, **job_env):
    root = tmp_path / 'proxy-worktrees'
    root.mkdir()
    jobdir = tmp_path / 'job'
    jobdir.mkdir()
    seen = tmp_path / 'stop-note'
    stop = tmp_path / 'stop.sh'
    stop.write_text(f'#!/bin/bash\nprintf %s "${{PROXY_AGENT_STOP_WT-UNSET}}" > {seen}\nexit 0\n')
    stop.chmod(0o700)
    monkeypatch.setattr(worker, 'helper', lambda n: str(stop) if n == 'proxy-agent-stop.sh' else '/nonexistent/' + n)
    monkeypatch.setattr(worker, 'WORKTREES', root)
    monkeypatch.setattr(proxy_wt_reclaim, 'lane_live', lambda lane: '')  # host process table and tmux never decide a test
    job = {'name': LANE, 'type': 'claude', 'model': 'm', 'token': 't', 'dir': str(jobdir), 'cwd': str(root / LANE),
           'out': str(jobdir / 'out.md'), 'jsonl': str(jobdir / 'e.jsonl'), 'log': str(jobdir / 'log'), 'original_brief': str(jobdir / 'b'),
           'env': {'PROXY_QUEUE_DRAIN': '0', 'PROXY_AGENT_RTB': str(stub.path), 'RTB_STATE': str(stub.state), **job_env}}
    lane = worker.Lane(job, jobdir / 'job.json')
    lane.log.write_text('')
    return lane, seen, jobdir


def test_finish_releases_the_lanes_leases_and_reports_them_on_the_stop_line(stub, tmp_path, monkeypatch):
    lane, seen, jobdir = make_lane(tmp_path, monkeypatch, stub)
    assert lane.finish(143) == 143
    released, left = seen.read_text().split(' lease_left=')
    assert set(released.removeprefix('lease_released=').split(',')) == {MAC, EPH, A}
    assert left == f'{C}:run_active_keepalive_fresh'
    assert json.loads((jobdir / 'receipt.json').read_text())['rc'] == 143


def test_a_capacity_stop_also_releases(stub, tmp_path, monkeypatch):
    lane, seen, _ = make_lane(tmp_path, monkeypatch, stub)
    lane.stop_reason = 'capacity-stop'
    assert lane.finish(75) == 75
    assert f'down {A}' in stub.calls() and 'lease_released=' in seen.read_text()


def test_keep_leases_switch_and_unknown_custody_touch_nothing(stub, tmp_path, monkeypatch):
    lane, seen, _ = make_lane(tmp_path, monkeypatch, stub, PROXY_AGENT_KEEP_LEASES='1')
    assert lane.finish(0) == 0 and seen.read_text() == 'UNSET' and stub.calls() == []
    lane2, seen2, _ = make_lane(tmp_path / 'b' if (tmp_path / 'b').mkdir() is None else tmp_path, monkeypatch, stub)
    lane2.survivors = [(1, 'ssh')]
    assert lane2.finish(0) == 2 and stub.calls() == [] and not seen2.exists()


def test_finish_leaves_leases_when_the_name_is_live_elsewhere(stub, tmp_path, monkeypatch):
    lane, seen, _ = make_lane(tmp_path, monkeypatch, stub)
    monkeypatch.setattr(proxy_wt_reclaim, 'lane_live', lambda name: 'live_lane_process' if name == LANE else '')
    assert lane.finish(0) == 0 and not any(c.startswith('down') for c in stub.calls())
    assert seen.read_text().startswith('lease_left=') and 'lease_released' not in seen.read_text()


def test_a_lease_tooling_error_never_blocks_the_stop(stub, tmp_path, monkeypatch):
    lane, seen, _ = make_lane(tmp_path, monkeypatch, stub)
    monkeypatch.setattr(leases, 'release', lambda *a, **k: (_ for _ in ()).throw(OSError('boom')))
    assert lane.finish(1) == 1 and seen.read_text() == 'UNSET'


def test_finish_prints_every_released_and_left_lease_on_the_stop_line(stub, tmp_path, monkeypatch):
    stub.extra_leases()
    lane, seen, _ = make_lane(tmp_path, monkeypatch, stub)
    assert lane.finish(143) == 143
    released, left = seen.read_text().split(' lease_left=')
    assert set(released.removeprefix('lease_released=').split(',')) == {MAC, EPH, A, B, D}
    assert set(left.split(',')) == {f'{C}:run_active_keepalive_fresh', f'{E}:state_releasing', f'{F}:state_broken'}

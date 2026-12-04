"""Tier rework contract (CTO C0ALZJHGE49 thread 1796262301.674619, ts 1796267067.081959; Rajiv ts 1796266986.532909)."""
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'proxy-launcher-v2'))
import proxy_pools as pools
from proxy_pools import (FABLE, GROK, HAIKU, INK, LUNA, OC, OPUS, POOLS, SAR, SOL, SONNET, TERRA, TIERS, ULTRA, Request,
                         candidates, decide, pool_of, policy_reason, sizing)


def req(role, brief='', *, rung=1, model='auto', **kw):
    return Request(role, model, rung, brief, {}, **kw)


def test_spark_pool_is_inkling_only():
    spark = next(p for p in POOLS if p.key == 'spark')
    assert spark.models == (INK, 'pi/' + INK)
    assert not hasattr(pools, 'ORN') and not hasattr(pools, 'QWEN')
    for gone in ('ornith-1.5-35b-a3b', 'qwen3.8-flash-next'):
        assert pool_of(gone) == ''
        assert gone not in {m for tier in TIERS for m in tier}
        assert policy_reason(req('hd-builder'), gone) == 'unsupported_model'
        with pytest.raises(KeyError):
            sizing(gone)
    assert 'ornith_ineligible' not in Path(pools.__file__).read_text()


def test_tier_orders():
    assert TIERS[0] == (INK, *OC, *SAR, LUNA, HAIKU)
    assert TIERS[1] == (INK, SONNET, ULTRA[1], TERRA, GROK, *OC, *SAR)
    assert TIERS[2] == (INK, OPUS, SONNET, ULTRA[1], FABLE, SOL, GROK)
    assert [pool_of(m) for m in TIERS[0][:3]] == ['spark', 'opencode', 'opencode']


@pytest.mark.parametrize('role, brief', [
    ('cleanup-pr-runner', ''), ('pm-triage-agent', ''), ('pm-backlog-promoter', ''), ('main-red-skip', ''),
    ('ci-status-investigator', ''), ('remote-qa-runner', ''), ('remote-test-runner', ''),
    ('claude', 'MODE: heartbeat'), ('claude', 'MODE: digest'),
])
def test_light_ops_lanes_are_tier_0(role, brief):
    r = req(role, brief)
    assert r.tier == 0 and candidates(r) == TIERS[0]


@pytest.mark.parametrize('role, brief', [
    ('hd-builder', ''), ('hd-builder', 'PRIORITY: P2\nWORK_SHAPE: small-rework'), ('hd-builder', 'PRIORITY: P3'),
    ('hd-builder', 'MODE: IMPLEMENT\nSPECIALIST: security-reviewer'), ('hd-proof-qa', ''), ('pm-proof-qa', ''),
    ('mop-main-repair', ''), ('pm-ops-tooling', ''), ('ci-repair-agent', ''),
    ('claude', 'MODE: ops'),
])
def test_standard_workflow_lanes_are_tier_1(role, brief):
    r = req(role, brief)
    assert r.tier == 1 and candidates(r) == TIERS[1]


@pytest.mark.parametrize('role, brief', [
    ('hd-builder', 'PRIORITY: P0'), ('hd-builder', 'PRIORITY: P1\nWORK_SHAPE: small-rework'),
    ('hd-builder', 'WORKSTREAM: save-lockout'), ('hd-builder', 'WORK_FLAVOR: sync-lockout'),
    ('hd-builder', 'WORKSTREAM: m88'), ('hd-builder', 'MODE: IMPLEMENT\nSPECIALIST: sync-manager-specialist'),
    ('hd-builder', 'WORKSTREAM: billing-metering'), ('hd-builder', 'WORKSTREAM: save-v2'),
    ('hd-investigator', ''), ('explore-issue-agent', ''), ('hd-planner', ''),
    ('growth', ''), ('blog-post-builder', ''),
])
def test_frontier_lanes_are_tier_2(role, brief):
    r = req(role, brief)
    assert r.tier == 2 and candidates(r) == TIERS[2]


REVIEW_ROLES = ('pm-admission-reviewer', 'pm-arch-reviewer', 'codex-plan-reviewer', 'codex-code-reviewer', 'codex-arch-reviewer',
                'codex-qa-reviewer', 'codex-diag-reviewer', 'security-reviewer')


@pytest.mark.parametrize('role', REVIEW_ROLES)
def test_review_roles_never_get_inkling_but_keep_their_tier_order(role):
    r = req(role)
    got = candidates(r)
    assert INK not in got and 'pi/' + INK not in got and all(pool_of(m) != 'spark' for m in got)
    assert got == tuple(m for m in TIERS[r.tier] if m != INK)
    # also under P0/rung escalation and the pi default env
    for rr in (req(role, 'PRIORITY: P0'), req(role, rung=2), Request(role, 'auto', 1, '', {'PROXY_AGENT_PI_DEFAULT': '1'})):
        assert all(pool_of(m) != 'spark' for m in candidates(rr))


@pytest.mark.parametrize('role', REVIEW_ROLES)
def test_review_roles_never_get_inkling_even_with_spark_open(role):
    ok = dict.fromkeys(('opencode', 'claude', 'ultra', 'codex', 'grok', 'sarvam'), (True, 'ok'))
    d = decide(req(role), Meter(**ok), {}, lambda m: True, 10, spark_throughput=lambda n: (True, 'ok'))
    assert d.model not in (INK, 'pi/' + INK) and pool_of(d.model) != 'spark'


@pytest.mark.parametrize('role', ('hd-builder', 'hd-proof-qa', 'mop-main-repair', 'cleanup-pr-runner', 'hd-planner', 'pm-ops-tooling'))
def test_non_review_roles_still_get_inkling_first_with_spark_open(role):
    ok = dict.fromkeys(('opencode', 'claude', 'ultra', 'codex', 'grok', 'sarvam'), (True, 'ok'))
    assert candidates(req(role))[0] == INK
    assert decide(req(role), Meter(**ok), {}, lambda m: True, 10, spark_throughput=lambda n: (True, 'ok')).model == INK


def test_exact_pin_still_bypasses_the_reviewer_spark_skip():
    assert candidates(req('pm-admission-reviewer', model=INK)) == (INK,)


def test_p0_and_p1_hd_builder_are_tier_2_but_p0_override_env_counts_too():
    assert req('hd-builder', 'PRIORITY: P1').tier == 2
    assert Request('hd-builder', 'auto', 1, '', {'PROXY_AGENT_CAP_OVERRIDE': 'P0:123'}).tier == 2
    assert req('hd-builder', 'PRIORITY: P2').tier == 1


def test_pm_admission_reviewer_is_the_only_tier_1_reviewer():
    assert req('pm-admission-reviewer').tier == 1
    assert req('pm-arch-reviewer').tier == 2 and req('security-reviewer').tier == 2


def test_rung_2_moves_tier_1_into_tier_2_and_never_past_it():
    assert req('hd-builder', rung=2).tier == 2
    assert candidates(req('hd-proof-qa', rung=2)) == TIERS[2]
    assert req('cleanup-pr-runner', rung=2).tier == 1
    assert req('hd-builder', 'PRIORITY: P0', rung=3).tier == 2


def test_handoff_ban_skips_inkling_in_every_tier():
    for role, brief in (('cleanup-pr-runner', ''), ('hd-builder', ''), ('hd-builder', 'PRIORITY: P0')):
        got = candidates(req(role, brief, ban_source='handoff'))
        assert INK not in got and all(pool_of(m) != 'spark' for m in got)
        assert got == tuple(m for m in TIERS[req(role, brief).tier] if m != INK)


def test_save_v2_ban_skips_inkling_and_keeps_claude_ultra_codex_only():
    got = candidates(req('hd-builder', 'WORKSTREAM: save-v2', ban_source='save-v2'))
    assert got == (OPUS, SONNET, ULTRA[1], FABLE, SOL)


class Meter:
    def __init__(self, **details):
        self.details = details

    def check(self, pool, live):
        return self.details.get(pool, (False, 'over_budget'))

    def cooldown(self, model, pool):
        return ''


@pytest.mark.parametrize('role, brief, first_cloud', [
    ('cleanup-pr-runner', '', OC[0]), ('hd-builder', '', SONNET), ('hd-builder', 'PRIORITY: P0', SONNET),
])
def test_cloud_walk_starts_after_inkling_at_the_tiers_first_pool(role, brief, first_cloud):
    ok = dict.fromkeys(('opencode', 'claude', 'ultra', 'codex', 'grok', 'sarvam'), (True, 'ok'))
    r = req(role, brief)
    assert decide(r, Meter(**ok), {}, lambda m: True, 10, spark_throughput=lambda n: (True, 'ok')).model == INK
    d = decide(r, Meter(**ok), {}, lambda m: False, 10, spark_throughput=lambda n: (True, 'ok'))
    assert d.model == first_cloud

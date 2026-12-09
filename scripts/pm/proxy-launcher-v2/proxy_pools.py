"""Side-effect-free routing policy shared by the V2 launcher and drain."""
import re
from dataclasses import dataclass
from time import time


@dataclass(frozen=True)
class Pool:
    key: str
    models: tuple[str, ...]
    nested: tuple[str, str, str]
    window: int = 200_000
    output: int = 32_000


INK = 'inkling-2-mini'
HAIKU, SONNET, OPUS, FABLE = ('claude-haiku-5-5', 'claude-sonnet-5-5', 'claude-opus-5-5', 'claude-fable-5-2')
LUNA, TERRA, SOL, ASTRA = ('gpt-6-luna', 'gpt-6.1-terra', 'gpt-6.2-sol', 'gpt-6-astra')
SOL_XHIGH_UNTIL = 1796886000  # 2026-12-10T07:00:00Z, temporary approval ts 1796798178.710309
GROK = 'grok-4.7'
OC = ('deepseek-v4.1-flash', 'glm-5.3')
# Antigravity CLI (agy) runs, explicit pin only (Rajiv C0ALZJHGE49 thread 1796391905.282169, ts 1796396279.673499: "add support for agy
# harness in proxy launcher with pm subagent"). The ids are `agy models` (Gemini 4 groups) behind an `agy/` prefix. No tier lists
# them, so an unpinned launch can never pick agy and routing for every other pool is unchanged.
AGY = tuple(f'agy/gemini-4-{family}-{effort}' for family, efforts in (('neon', ('low', 'medium', 'high', 'xhigh')),
            ('carbon', ('low', 'medium', 'high')), ('hydrogen', ('low', 'medium', 'high', 'xhigh'))) for effort in efforts)
# Legacy raw pins (not auto candidates). Preserve the router spelling and
# meter them as OpenCode; never substitute a backend for the literal pin.
OC_PIN_ONLY = ('opencode-go', 'opencode-go-deepseek-v4.1-flash')
SAR = ('sarvam-glm-5.3', 'sarvam-deepseek-v4.1-flash', 'sarvam-105b', 'sarvam-gemma4')
KIMI = 'sarvam-kimi-k3'
TEAM = (HAIKU, SONNET, OPUS)
ULTRA = tuple('ultra/' + model for model in TEAM)
POOLS = (
    Pool('spark', (INK, 'pi/' + INK), ('', '', ''), 262_144),
    Pool('claude', (*TEAM, FABLE), TEAM, output=64_000),
    Pool('ultra', ULTRA, ULTRA, output=64_000),
    Pool('codex', (LUNA, TERRA, SOL, ASTRA, 'gpt-6.1-sol'), (LUNA, TERRA, SOL), 1_050_000, 128_000),
    Pool('grok', (GROK,), (GROK,) * 3, 500_000),
    Pool('opencode', (*OC, *OC_PIN_ONLY), ('', '', '')),
    Pool('sarvam', (*SAR, KIMI), ('', '', ''), 1_048_576),
    Pool('agy', AGY, ('', '', '')),
)
BY_MODEL = {model: pool for pool in POOLS for model in pool.models}
ALIASES = dict(zip(('haiku', 'sonnet', 'opus', 'fable', 'luna', 'terra', 'sol', 'astra', 'grok'),
                   (HAIKU, SONNET, OPUS, FABLE, LUNA, TERRA, SOL, ASTRA, GROK)))
# Tier 0 Light/Ops, Tier 1 Standard full-workflow, Tier 2 Frontier/high-risk (CTO C0ALZJHGE49 thread 1796262301.674619, ts 1796267067.081959;
# Rajiv ts 1796266986.532909: Spark serves only the fine-tuned Inkling). Inkling is first in every tier for every role and workstream
# (Rajiv D0AMF0XE6TS ts 1796379047.500769); only the per-issue handoff ban (a model that stalled with zero progress) skips it in candidates().
TIERS = (
    (INK, *OC, *SAR, LUNA, HAIKU),
    (INK, TERRA, SONNET, ULTRA[1], GROK, *OC, *SAR),
    (INK, SOL, OPUS, ULTRA[2], SONNET, ULTRA[1], FABLE, GROK),
)
LOW_TYPES = frozenset({'cleanup-pr-runner', 'pm-triage-agent', 'pm-backlog-promoter'})
# Tier 0 also takes the ops lanes that run no builder workflow (CI-status/log checks, box-only proof runs, main-red-skip). LOW_TYPES
# stays the P3/housekeeping set, so priority and preemption are unchanged.
LIGHT_TYPES = LOW_TYPES | frozenset({'main-red-skip', 'ci-status-investigator', 'remote-qa-runner', 'remote-test-runner'})
# Tier 2 roles. Reviewers are Tier 2 too, except pm-admission-reviewer (Tier 1); see Request.tier.
TOP_TYPES = frozenset({'hd-planner', 'hd-investigator', 'explore-issue-agent', 'growth', 'donna-influencer',
                       'marketing-site-builder', 'blog-post-builder', 'spark-lab', 'pm-arch-reviewer'})
# A builder whose brief names the save/sync or billing path is Tier 2 whatever its priority.
SENSITIVE_BUILD = re.compile(r'^\s*(?:WORKSTREAM|WORK_FLAVOR|SPECIALIST)\s*:.*\b(?:save|sync|lockout|billing|metering|m88)', re.I | re.M)
PM_TYPES = LOW_TYPES | frozenset({'growth', 'pm-ops-tooling', 'customer-artifact-investigator', 'pm-admission-reviewer',
    'donna-influencer', 'explore-issue-agent', 'pm-arch-reviewer', 'e2e-failure-investigator', 'ci-status-investigator',
    'mop-main-repair', 'sutra-main-repair', 'autoscaler-main-repair', 'explee-outreach', 'superproofer', 'spark-lab', 'main-red-skip',
    'issue-contract-auditor', 'lifecycle-email-agent', 'pm-lock-release'})
REVIEW_TYPES = frozenset({'pm-admission-reviewer', 'hd-proof-qa'})
MODE = re.compile(r'^\s*MODE\s*[:\-]\s*([\w-]+)(?![\w-])', re.I)
# Incoming priority uses the same header the preemption helper reads on a victim's brief (proxy-preempt.py BRIEF_PRIO), so the
# two sides of "strictly lower" are compared with one rule. An unlabelled brief is P2 (never guessed higher; the queue drain
# does the same); housekeeping roles are P3 and can never preempt.
PRIORITY = re.compile(r'^\s*priority\s*:\s*(P[0-3])\b', re.I | re.M)
P0_OVERRIDE = re.compile(r'P0:[0-9]+')
DESTRUCTIVE = re.compile(r'^\s*MODE:\s*(?:cleanup|deletion|prune|retention)\b|'
                         r'\b(?:delete|trash|prune|clean up) (?:files|directories|worktrees|scratch|caches|artifacts)', re.I | re.M)


def identity(model):
    return re.split(r'[(\[]', model.strip().lower(), maxsplit=1)[0].strip()


def pool_of(model):
    pool = BY_MODEL.get(identity(model))
    return pool.key if pool else ''


def resolved_type(role, text):
    if role == 'pm-proof-qa':
        return 'hd-proof-qa'
    m = MODE.match(first_line(text))
    if role == 'pm-hotfix':
        return 'hd-planner' if m and m[1].lower() == 'plan' else 'hd-builder'
    return role


def first_line(text):
    return next((line for line in text.splitlines() if line.strip()), '')


def resolve_pin(model):
    # Do not reinterpret case/decorated aliases as `auto`. Validate the entire
    # argument before ever handing it to the router; identity alone is insufficient.
    if not re.fullmatch(r'[a-z0-9][a-z0-9./-]*(?:\([a-z0-9_-]+\)|\[[a-z0-9_-]+\])?', model):
        return ''
    return ALIASES.get(model, model)


@dataclass(frozen=True)
class Request:
    role: str
    model: str
    rung: int
    brief: str
    env: dict
    resume: bool = False
    ban_issue: int | None = None
    ban_source: str = ''

    @property
    def mode(self):
        m = MODE.match(first_line(self.brief))
        return m[1].lower() if m else ''

    @property
    def low(self):
        return self.role in LOW_TYPES or (self.role == 'claude' and self.mode in {'heartbeat', 'digest'})

    @property
    def light(self):
        return self.role in LIGHT_TYPES or (self.role == 'claude' and self.mode in {'heartbeat', 'digest'})

    @property
    def frontier(self):
        if self.role == 'hd-builder':
            return (self.priority in {'P0', 'P1'} or self.ban_source == 'save-v2' or
                    bool(SENSITIVE_BUILD.search(self.brief[:4096])))
        return self.role in TOP_TYPES or (self.role.endswith('-reviewer') and self.role != 'pm-admission-reviewer')

    @property
    def tier(self):
        level = 0 if self.light else 2 if self.frontier else 1
        return min(2, level + self.rung - 1)

    @property
    def priority(self):
        """P0..P3 of the incoming launch: the brief's PRIORITY: header, a P0:<issue> cap-override identity, else the default."""
        if P0_OVERRIDE.fullmatch(self.env.get('PROXY_AGENT_CAP_OVERRIDE', '')):
            return 'P0'
        m = PRIORITY.search(self.brief[:4096])
        if m:
            return m[1].upper()
        return 'P3' if self.low else 'P2'

    @property
    def p0(self):
        return self.priority == 'P0'

    @property
    def pm_role(self):
        return (self.role in PM_TYPES or self.env.get('PROXY_AGENT_PM_ROLE') == '1' or
                (self.role == 'claude' and self.mode == 'heartbeat'))

    @property
    def in_process(self):
        """PM in-process is the LAST pool for any auto launch, gated only by PM burn headroom in decide().

        Only an exact pin (which includes every resume) and a destructive brief stay out of PM: a pin names its route, and a
        deletion brief must keep the worker sandbox's runaway-delete protection.
        """
        return self.model == 'auto' and not DESTRUCTIVE.search(self.brief)


def policy_reason(req, model, no_codex=False):
    name = identity(model)
    # Vetted ids only. Never let a new/decorated alias fall through to Router Auto.
    if name == 'auto':
        return 'unresolved_auto'
    if re.search(r'(?:^|[/_-])(?:hy4|muse-spark)', name):
        return 'free_model_guard'
    if not model or name not in BY_MODEL:
        return 'unsupported_model'
    pool = pool_of(name)
    if name == KIMI:
        return 'provisioned_throughput_unpriced'
    if pool == 'codex' and no_codex:
        return 'codex_disabled'
    if pool == 'spark':
        if model != name:
            return 'local_suffix_unsupported'
    if name in (OPUS, ULTRA[2]):
        if req.role != 'hd-builder' or not re.search(r'^PRIORITY:\s*P[01]\b', req.brief, re.M | re.I) or not re.search(
                r'^(?:WORKSTREAM|WORK_FLAVOR):\s*(?:(?:save|sync)-)?lockout\s*$', req.brief, re.M | re.I):
            return 'opus_priority_scope'
    return ''


def candidates(req):
    """Walk eligible auto pools in order; exact pins bypass issue bans."""
    if req.model != 'auto':
        pin = resolve_pin(req.model)
        # The Claude Code CLI is the only runner for new launches (Rajiv C0ALZJHGE49 thread 1795941578.477919, ts 1796350022.624479:
        # "we should not be using pi at all"). A pi pin runs on the claude CLI; only --resume of a live pi lane keeps its pi runner.
        return (INK if identity(pin) == 'pi/' + INK and not req.resume else pin,)
    # PROXY_AGENT_PI_DEFAULT is no longer read: tier candidates never become pi/ models.
    models = TIERS[req.tier]
    # Only the per-issue handoff ban (a model that stalled with zero progress on this issue) drops Inkling. No role, review role or
    # workstream (save-v2, save/sync/billing) skips it (Rajiv D0AMF0XE6TS ts 1796379047.500769: "all lanes should go to inkling first").
    if req.ban_source == 'handoff':
        models = tuple(m for m in models if pool_of(m) != 'spark')
    elif req.ban_source == 'save-v2':
        models = tuple(m for m in models if pool_of(m) in {'spark', 'claude', 'ultra', 'codex'})
    return models


def model_arg(model):
    if model != identity(model) or model == KIMI or model in OC_PIN_ONLY:
        return model
    if model == SOL and time() < SOL_XHIGH_UNTIL:
        return model + '(xhigh)'
    return model + '(high)' if pool_of(model) in {'codex', 'grok', 'sarvam', 'opencode'} else model


def runner_of(model):
    """The CLI that runs a lane: claude, except a live pi/ lane (in-flight or resumed) that finishes on its pi shim and an explicit
    agy/<id> pin, which runs on the Antigravity CLI behind agy-lane/claude (the same claude-shaped wrapper contract as pi-lane/claude)."""
    name = identity(model)
    return 'pi' if name.startswith('pi/') else 'agy' if name.startswith('agy/') else 'claude'


def sizing(model):
    model = identity(model)
    overrides = {ASTRA: (200_000, 32_000), SAR[2]: (128_000, 16_000), SAR[3]: (262_144, 32_000)}
    pool = BY_MODEL[model]
    return overrides.get(model, (pool.window, pool.output))


def nested_models(req, model):
    pool = BY_MODEL[identity(model)]
    # Opus can be the primary for an independently authorized task; never
    # silently escalate an ordinary Sonnet/Haiku nested request to Opus.
    return {role: model_arg(n) if n and not policy_reason(req, n) else ''
            for role, n in zip(('HAIKU', 'SONNET', 'OPUS'), pool.nested)}


@dataclass(frozen=True)
class Decision:
    model: str | None
    reasons: tuple[tuple[str, str], ...]
    preempt: tuple[str, str] | None = None  # first full (model, pool); intent only
    offer: str = ''
    refused: bool = False
    preempt_pools: tuple[str, ...] = ()  # every full pool the launch could use, in walk order
    note: str = ''  # receipt reason when the walk order was changed (else the launcher says first_usable)


def ultra_first(models):
    """Each ultra/X ahead of team X within one tier; every other model keeps its place."""
    paired = {t: u for t, u in zip(TEAM, ULTRA) if t in models and u in models}
    out = []
    for m in models:
        if m not in paired.values():
            out.extend((paired[m], m) if m in paired else (m,))
    return tuple(out)


def ultra_preferred(models, burn, live, lane_starts=None):
    """Auto launches only (the caller checks): team Claude is over its WEEKLY pace (the dial's Claude pool DOWN) and Ultra passes
    its own check. Read-only; decided before any rotate_team. Any meter error keeps today's order."""
    if not (set(models) & set(ULTRA) and set(models) & set(TEAM)):
        return False
    try:
        return bool(burn.team_weekly_over()) and bool(
            (burn.check('ultra', live.get('ultra', 0), lane_starts.get('ultra') or []) if lane_starts is not None
             else burn.check('ultra', live.get('ultra', 0)))[0])
    except Exception:
        return False


def decide(req, burn, live, spark_health, spark_limit, no_codex=False, *, offer=True, spark_throughput, rotate_team=None,
           grok_pace=None, lane_starts=None):
    pinned = req.model != 'auto'
    rejections, preempt = [], []
    models = candidates(req)
    note = ''
    if not pinned and ultra_preferred(models, burn, live, lane_starts):
        models, note = ultra_first(models), 'ultra_preferred_team_over_pace'
    for model in models:
        reason = policy_reason(req, model or req.model, no_codex)
        if reason:
            if pinned:
                return Decision(None, ((req.model, reason),), refused=True)
            continue
        pool = pool_of(model)
        cooldown = burn.cooldown(identity(model), pool)
        if cooldown:
            rejections.append((model, cooldown))
            continue
        if pool == 'spark':
            if spark_limit == 0:
                ok, detail = False, 'spark_disabled'
            elif not spark_health(model):
                ok, detail = False, 'spark_unavailable'
            elif live.get(pool, 0) >= spark_limit:
                ok, detail = False, 'spark_full'
            else:
                ok, detail = spark_throughput(live.get(pool, 0))
        else:
            count = live.get(pool, 0)
            ok, detail = (burn.check(pool, count, lane_starts.get(pool) or []) if lane_starts is not None
                          else burn.check(pool, count))
            if ok and pool == 'grok' and grok_pace is not None:
                pace = grok_pace()
                if pace:
                    ok, detail = False, pace
            if not ok and pool == 'claude' and rotate_team is not None:
                ok, rotated = rotate_team(count)
                if not ok:
                    detail += ' rotation=' + rotated
                rotate_team = None  # a rank can contain several Claude models
        if ok:
            return Decision(model, tuple(rejections), note=note if pool == 'ultra' else '')
        rejections.append((model, detail))
        if detail.split(' ', 1)[0] in {'spark_full', 'over_budget'}:
            preempt.append((model, pool))
    # PM in-process is the last pool: any auto launch may take it while PM burn has headroom (same check as before).
    if offer and req.in_process:
        ok, detail = (burn.check('pm', live.get('pm', 0), lane_starts.get('pm') or []) if lane_starts is not None
                      else burn.check('pm', live.get('pm', 0)))
        if ok:
            return Decision(None, tuple(rejections), offer=detail)
    # Every pool is full. Only a FULL pool (capacity, not a missing meter, cooldown or health failure) can be freed, and only
    # by stopping a lane STRICTLY lower than this launch; the helper enforces that. P3/housekeeping has nothing lower: it queues.
    if preempt and req.priority != 'P3':
        return Decision(None, tuple(rejections), preempt[0], preempt_pools=tuple(dict.fromkeys(p for _, p in preempt)))
    return Decision(None, tuple(rejections))

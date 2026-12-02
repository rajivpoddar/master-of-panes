"""Side-effect-free routing policy shared by the V2 launcher and drain."""
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Pool:
    key: str
    models: tuple[str, ...]
    nested: tuple[str, str, str]
    window: int = 200_000
    output: int = 32_000


INK = 'inkling-2-mini'
ORN = 'ornith-1.5-35b-a3b'
QWEN = 'qwen3.8-flash-next'
HAIKU, SONNET, OPUS, FABLE = ('claude-haiku-5-5', 'claude-sonnet-5-5', 'claude-opus-5-5', 'claude-fable-5-2')
LUNA, TERRA, SOL, ASTRA = ('gpt-6-luna', 'gpt-6.1-terra', 'gpt-6.2-sol', 'gpt-6-astra')
GROK = 'grok-4.7'
OC = ('deepseek-v4.1-flash', 'glm-5.3')
# Legacy raw pins (not auto candidates). Preserve the router spelling and
# meter them as OpenCode; never substitute a backend for the literal pin.
OC_PIN_ONLY = ('opencode-go', 'opencode-go-deepseek-v4.1-flash')
SAR = ('sarvam-glm-5.3', 'sarvam-deepseek-v4.1-flash', 'sarvam-105b', 'sarvam-gemma4')
KIMI = 'sarvam-kimi-k3'
TEAM = (HAIKU, SONNET, OPUS)
ULTRA = tuple('ultra/' + model for model in TEAM)
POOLS = (
    Pool('spark', (INK, 'pi/' + INK, ORN, QWEN), ('', '', ''), 262_144),
    Pool('claude', (*TEAM, FABLE), TEAM, output=64_000),
    Pool('ultra', ULTRA, ULTRA, output=64_000),
    Pool('codex', (LUNA, TERRA, SOL, ASTRA, 'gpt-6.1-sol'), (LUNA, TERRA, SOL), 1_050_000, 128_000),
    Pool('grok', (GROK,), (GROK,) * 3, 500_000),
    Pool('opencode', (*OC, *OC_PIN_ONLY), ('', '', '')),
    Pool('sarvam', (*SAR, KIMI), ('', '', ''), 1_048_576),
)
BY_MODEL = {model: pool for pool in POOLS for model in pool.models}
ALIASES = dict(zip(('haiku', 'sonnet', 'opus', 'fable', 'luna', 'terra', 'sol', 'astra', 'grok'),
                   (HAIKU, SONNET, OPUS, FABLE, LUNA, TERRA, SOL, ASTRA, GROK)))
TIERS = (
    (INK, ORN, *SAR, LUNA, HAIKU),
    (INK, *OC, SONNET, ULTRA[1], TERRA, GROK, *SAR),
    (INK, OPUS, SONNET, ULTRA[1], FABLE, SOL, GROK),
)
LOW_TYPES = frozenset({'cleanup-pr-runner', 'pm-triage-agent', 'pm-backlog-promoter'})
TOP_TYPES = frozenset({'hd-planner', 'hd-investigator', 'explore-issue-agent', 'growth', 'donna-influencer',
                       'marketing-site-builder', 'blog-post-builder', 'spark-lab'})
PM_TYPES = LOW_TYPES | frozenset({'growth', 'pm-ops-tooling', 'customer-artifact-investigator', 'pm-admission-reviewer',
    'donna-influencer', 'explore-issue-agent', 'pm-arch-reviewer', 'e2e-failure-investigator', 'ci-status-investigator',
    'mop-main-repair', 'autoscaler-main-repair', 'explee-outreach', 'superproofer', 'spark-lab', 'main-red-skip',
    'issue-contract-auditor', 'lifecycle-email-agent', 'pm-lock-release'})
REVIEW_TYPES = frozenset({'pm-admission-reviewer', 'hd-proof-qa'})
# Urgent roles that may also take the PM in-process offer (rc 73) once every pool is full (Rajiv DM D0AMF0XE6TS
# ts 1796215772.888419). Builders, planners and QA stay queued. No static cap: the PM burn damping in decide() governs.
URGENT_TYPES = frozenset({'hd-investigator', 'customer-artifact-investigator', 'e2e-failure-investigator',
                          'ci-repair-agent', 'pm-admission-reviewer'})
INK_DEFAULT_TYPES = frozenset({'hd-proof-qa', 'remote-test-runner', 'remote-qa-runner', 'qa-tester',
                               'ci-repair-agent', 'e2e-failure-investigator', 'ci-status-investigator'})
MODE = re.compile(r'^\s*MODE\s*[:\-]\s*([\w-]+)(?![\w-])', re.I)
INK_SHAPES = frozenset({'small-rework', 'test-only', 'spec-only', 'run-commands'})
# V1 spelled the lockout header WORKSTREAM:, V2's first draft WORK_FLAVOR:; accept both.
LOCKOUT = re.compile(r'^(?:WORKSTREAM|WORK_FLAVOR):\s*(?:(?:save|sync)-)?lockout\s*$|^(?:WORKSTREAM|WORK_FLAVOR):\s*m88\b',
                     re.I | re.M)
PROTECTED_SPECIALIST = re.compile(r'^SPECIALIST:[ \t]*(?:sync-manager|security)(?:-specialist|-reviewer)?\s*$', re.I | re.M)
REWORK_PR = re.compile(r'^PR:[ \t]*#?\d+\b', re.I | re.M)
P0 = re.compile(r'^PRIORITY:\s*P0\b', re.I)
DATED_OVERRIDE = re.compile(r'rajiv:[0-9]+\.[0-9]+')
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

    @property
    def mode(self):
        m = MODE.match(first_line(self.brief))
        return m[1].lower() if m else ''

    @property
    def low(self):
        return self.role in LOW_TYPES or (self.role == 'claude' and self.mode in {'heartbeat', 'digest'})

    @property
    def tier(self):
        level = 0 if self.low else 2 if self.role in TOP_TYPES or self.role.endswith('-reviewer') else 1
        return min(2, level + self.rung - 1)

    @property
    def p0(self):
        return bool(P0.match(first_line(self.brief)) or re.fullmatch(r'P0:[0-9]+', self.env.get('PROXY_AGENT_CAP_OVERRIDE', '')))

    @property
    def protected_builder(self):
        if self.role != 'hd-builder':
            return False
        if LOCKOUT.search(self.brief):
            return True
        rework = self.mode == 'rework' or (not self.mode and REWORK_PR.search(self.brief))
        shape = re.search(r'^WORK_SHAPE:[ \t]*([a-z-]+)\s*$', self.brief, re.I | re.M)
        small_rework = rework and shape and shape[1].lower() in INK_SHAPES
        return not small_rework and bool(PROTECTED_SPECIALIST.search(self.brief))

    @property
    def pm_role(self):
        return (self.role in PM_TYPES or self.env.get('PROXY_AGENT_PM_ROLE') == '1' or
                (self.role == 'claude' and self.mode == 'heartbeat'))

    @property
    def in_process(self):
        return (self.model == 'auto' and not self.resume and not self.p0 and not DESTRUCTIVE.search(self.brief) and
                (self.role in LOW_TYPES | URGENT_TYPES | {'growth'} or self.role == 'claude' and self.mode in
                 {'morning-brief', 'growth', 'heartbeat', 'hourly', 'digest', 'pm-escalation-ladder', 'ladder'}))

    @property
    def inkling(self):
        """Inkling is free local GPU: saturate it first (Rajiv ts 1796128988.026949).

        Builder rework and CI/test/QA roles use Spark before cloud pools
        (Rajiv ts 1796141815.294609). Keep explicit judgment and lockout off Spark.
        """
        if DATED_OVERRIDE.fullmatch(self.env.get('PROXY_AGENT_INKLING_TYPE_OK', '')):
            return True
        if self.p0 or self.protected_builder:
            return False
        if self.low:
            return True
        shape = re.search(r'^WORK_SHAPE:[ \t]*([a-z-]+)\s*$', self.brief, re.I | re.M)
        small = bool(shape and shape[1].lower() in INK_SHAPES)
        if self.role in INK_DEFAULT_TYPES or self.role == 'hd-builder':
            return (shape is None or small) and not LOCKOUT.search(self.brief)
        return self.role == 'pm-ops-tooling' and small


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
        if name in (INK, 'pi/' + INK) and not req.inkling:
            return 'inkling_ineligible'
        if name in (ORN, QWEN) and (not req.low or req.p0):
            return 'ornith_ineligible'
    if name in (OPUS, ULTRA[2]):
        if req.role != 'hd-builder' or not re.search(r'^PRIORITY:\s*P[01]\b', req.brief, re.M | re.I) or not re.search(
                r'^(?:WORKSTREAM|WORK_FLAVOR):\s*(?:(?:save|sync)-)?lockout\s*$', req.brief, re.M | re.I):
            return 'opus_priority_scope'
    return ''


def candidates(req):
    if req.model != 'auto':
        return (resolve_pin(req.model),)
    models = TIERS[req.tier]
    if req.protected_builder:
        return tuple(m for pool in ('codex', 'claude', 'ultra') for m in models if pool_of(m) == pool)
    if req.role in {'hd-builder', 'hd-proof-qa'} and req.env.get('PROXY_AGENT_PI_DEFAULT', '0') != '0':
        models = tuple('pi/' + INK if m == INK else m for m in models)
    return models


def model_arg(model):
    if model != identity(model) or model == KIMI or model in OC_PIN_ONLY:
        return model
    return model + '(high)' if pool_of(model) in {'codex', 'grok', 'sarvam', 'opencode'} else model


def sizing(model):
    model = identity(model)
    overrides = {ASTRA: (200_000, 32_000), ORN: (240_000, 16_384), QWEN: (240_000, 16_384),
                 SAR[2]: (128_000, 16_000), SAR[3]: (262_144, 32_000)}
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
    preempt: tuple[str, str] | None = None  # model, pool; intent only
    offer: str = ''
    refused: bool = False


def decide(req, burn, live, spark_health, spark_limit, no_codex=False, *, offer=True, spark_throughput, rotate_team=None):
    pinned = req.model != 'auto'
    considered, rejections, preempt = [], [], []
    for model in candidates(req):
        reason = policy_reason(req, model or req.model, no_codex)
        if reason:
            if pinned:
                return Decision(None, ((req.model, reason),), refused=True)
            continue
        pool = pool_of(model)
        cooldown = burn.cooldown(identity(model), pool)
        if cooldown:
            considered.append('cooldown')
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
            ok, detail = burn.check(pool, count)
            if not ok and pool == 'claude' and rotate_team is not None:
                ok, rotated = rotate_team(count)
                if not ok:
                    detail += ' rotation=' + rotated
                rotate_team = None  # a rank can contain several Claude models
        if ok:
            return Decision(model, tuple(rejections))
        reason_code = detail.split(' ', 1)[0]
        considered.append(reason_code)
        rejections.append((model, detail))
        if reason_code in {'spark_full', 'over_budget'}:
            preempt.append((model, pool))
    if req.p0 and preempt:
        spark = next((p for p in preempt if p[1] == 'spark'), None)
        if spark or all(reason == 'over_budget' for reason in considered):
            return Decision(None, tuple(rejections), spark or preempt[0])
    if offer and req.in_process:
        ok, detail = burn.check('pm', live.get('pm', 0))
        if ok:
            return Decision(None, tuple(rejections), offer=detail)
    return Decision(None, tuple(rejections))

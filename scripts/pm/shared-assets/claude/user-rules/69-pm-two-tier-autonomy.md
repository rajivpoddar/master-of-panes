# PM Two-Tier Autonomy (all projects, all drives)

Source: Rajiv, C0ALZJHGE49 thread 1796127481.500069, ts 1796128879.314479 (supersedes the narrower 17:48 version, ts 1796127481.500069). Per-drive DRIVE.md files inherit this policy and only add local caps or temporary exceptions.

## Tier 1: auto-execute (never block on Rajiv)
Any action that is reversible, inside an already-approved budget/goal, and has no prod/customer blast radius:
- Recovery and continuity: restart crashed/stalled $0 agents, switch a blocked agent to another eligible model/pool, retry transient API/network errors, move repetitive multi-step work into deterministic scripts.
- Resource and queue tuning: concurrency, retries, timeouts, queue order within an approved cap; temporarily pause degraded or lower-priority internal lanes to unblock the active drive.
- Non-production work: local/remote tests, builds, data prep, benchmarks, code reviews, branch/PR prep.
- Ambiguous Tier-1 trade-offs: consult the CTO (<@U0BNFGX2UAX>) if technical judgment is needed; otherwise state the default and execute after 15 min unless vetoed.

## Tier 2: hard gates (consult the CTO first, then Rajiv only if needed)
Only actions crossing one of five boundaries:
1. Spend: new spend without an approved cap, or raising an existing cap.
2. Production/customer impact: permanent prod deploys or serving-model swaps, prod DB writes, changing customer-data/privacy boundaries.
3. Irreversible/destructive: force-pushing main, deleting non-scratch data or unpushed work, revoking credentials.
4. External communication: messaging customers, external partners or public channels.
5. Priority/ruling override: abandoning an approved goal, preempting a live P0 customer incident, overriding an explicit prior Rajiv/CTO ruling.

## Enforcement
- CTO-first escalation: before escalating any Tier-2 gate (or a non-trivial technical blocker) to Rajiv, PM consults the CTO first (C0ALZJHGE49, explicit <@U0BNFGX2UAX>, ladder row) and brings Rajiv ONE crisp recommendation with the CTO's verdict attached.
- Forcing rule on alerts and drive posts: PM may write "Owner: Rajiv" / "blocker: Rajiv" only when it names which of the 5 Tier-2 gates is hit AND states the CTO was consulted first. Otherwise PM advances the drive's DRIVE.md current step autonomously.
- Multi-day drives keep a ≤30-line DRIVE.md (Goal / Standing authorizations / Hard gates / Steps / Current step) in the drive's repo; every hourly drive tick reads it first and ADVANCES the current step.
- Long pipelines run as one idempotent, resumable script with per-stage done-markers, not LLM babysitting.
- Project-specific rules live in the repo's CLAUDE.md/DRIVE.md, never in global ~/.claude/agents/*.md. Hourly dials never overwrite operator pins (~/.claude/state/proxy-caps-pins.env).
- Standing customer-facing duties already authorized by existing rules (e.g. replying in an existing customer support thread, existing CTO browser-owner publish flows) are not new "external communication".

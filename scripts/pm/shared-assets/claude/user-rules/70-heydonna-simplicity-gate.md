# HeyDonna: Simplicity Gate (No Defensive Architecture Creep in REVISE Loops)
Pre-trim: `~/.claude/archive/70-heydonna-simplicity-gate-2026-12-04-pre-trim.md` (Source quote, Violation/Required pattern).

Product rule for every HeyDonna planner, implementer, reviewer and PM/CTO lane.
Source: Rajiv, C0ALZJHGE49 ts 1796129460.273229 (01 Dec 2026). Trigger: save-v2 Slice A (#15487) REVISE added a Modal esbuild service, a 15-min cron, a new index and R2 tombstones.

## Rule
1. **New-infrastructure gate.** No new Modal app, cron job, Convex table or index, or background state machine inside a REVISE loop (plan/code/QA/12b rework) without Rajiv's explicit OK, quoted with ts in the plan/PR. Infrastructure the issue's approved plan already names is not "new".
2. **Simplicity check + PM pushback.** A reviewer (CTO, Codex, 12b) demanding a new mechanism must state (a) realistic frequency × user impact and (b) why an existing primitive (R2 Content-MD5 / lifecycle rule, version history, existing tables/routes, an existing retry) isn't enough. Without both, the finding is "other". PM may push back ONCE with "simplest 99% option + accepted residual risk"; the reviewer must answer with a concrete likely failure, otherwise the simple option stands.
3. **Core invariants vs accepted residual risks.** Ironclad (always block): no silent data loss; server is sole writer authority; no content through Convex (rule 68); never lock a user out on a client error; one-click recovery (rule 55). Everything else with low realistic probability (e.g. a PUT landing 16 min after deletion) goes in the PR's `## Accepted residual risks` section (risk, estimated frequency, impact, detection/telemetry, follow-up issue), not new mechanisms.
4. **Rule and checklist budget.** Adding a rule, S-clause or reviewer checklist clause retires or merges an obsolete one in the same change (named in the diff); without a retirement it's a review defect. Consolidation passes need Rajiv's OK.

Violation: a REVISE round adds `modal/save_v2/bundle_verifier.py` (new Modal app), `crons.interval("abandon-uploads", {minutes: 15}, ...)` and `.index("by_status_createdAt", ...)` for a theoretical late PUT, with no Rajiv OK and no frequency estimate. Required pattern: keep the planned primitives (presigned PUT with signed Content-MD5 + metadata HEAD + Convex CAS) and add to the PR body `## Accepted residual risks`: "Late PUT after deletion: frequency unmeasured; orphan object only (no user data loss); the R2 lifecycle rule expires private staging keys after 24 hours; follow-up #NNNN."

## Hard gate
Reviewers BLOCK a diff that adds new infrastructure (item 1) inside a REVISE loop without a quoted Rajiv OK, and BLOCK a new rule/checklist clause without a retirement (item 4). A finding demanding a new mechanism without frequency × impact and the "why not an existing primitive" answer is downgraded to "other". Core-invariant findings stay blockers.

# HeyDonna: Simplicity Gate (No Defensive Architecture Creep in REVISE Loops)

Product rule for every HeyDonna planner, implementer, reviewer and PM/CTO lane.
Source: Rajiv, C0ALZJHGE49 thread 1796129460.273229 (01 Dec 2026): "Neither PM nor CTO may add a *new Modal app, cron job, DB table/index, or background state machine* inside a REVISE loop without Rajiv's explicit approval." / "Before CTO demands a new mechanism in a REVISE, state (a) realistic frequency/impact and (b) why an existing primitive (e.g., R2 Content-MD5, R2 Lifecycle Rule, Version History) isn't enough. Explicitly authorize PM to push back once with 'simplest 99% option + accepted residual risk' instead of blindly complying with defensive additions." / "Separate ironclad invariants (no silent data loss, server sole writer authority, no content through Convex, never lock out on client errors, 1-click recovery) from 0.01% theoretical races that should be documented as accepted residual risks rather than engineered away." / "When adding a new rule or reviewer clause, retire or merge an obsolete one instead of stacking indefinitely."
Trigger: save-v2 Slice A (#15487), where 15 minutes of REVISE turned a 3-part browser → R2 → Convex save into a Modal esbuild microservice, a 15-min abandonment cron, a new index and permanent zero-byte R2 tombstones.

## Rule
1. **New-infrastructure gate.** No new Modal app, cron job, Convex table or index, or background state machine may be added inside a REVISE loop (plan/code/QA/12b rework) without Rajiv's explicit OK, quoted with ts in the plan/PR. Infrastructure the issue's approved plan already names is not "new".
2. **Simplicity check + PM pushback.** A reviewer (CTO, Codex, 12b) that demands a new mechanism must state (a) realistic frequency × user impact and (b) why an existing primitive (R2 Content-MD5 / lifecycle rule, version history, existing tables/routes, an existing retry) is not enough. Without both, the finding is "other". PM may push back ONCE with "simplest 99% option + accepted residual risk"; the reviewer must answer with a concrete likely failure, otherwise the simple option stands.
3. **Core invariants vs accepted residual risks.** Ironclad (always block): no silent data loss; the server is the sole writer authority; no content through Convex (rule 68); never lock a user out on a client error; one-click recovery (rule 55). Everything else with low realistic probability (e.g. a PUT landing 16 min after deletion) goes in the PR's `## Accepted residual risks` section (risk, estimated frequency, impact, detection/telemetry, follow-up issue), not into new mechanisms.
4. **Rule and checklist budget.** Adding a rule, S-clause or reviewer checklist clause retires or merges an obsolete one in the same change (named in the diff). Adding without a retirement is a review defect. Consolidation passes need Rajiv's OK.

## Violation
A REVISE round adds `modal/save_v2/bundle_verifier.py` (new Modal app), `crons.interval("abandon-uploads", {minutes: 15}, ...)` and `.index("by_status_createdAt", ...)` to handle a theoretical late PUT, with no Rajiv OK and no frequency estimate.

## Required pattern
Keep the planned primitives (presigned PUT with signed Content-MD5 + metadata HEAD + Convex CAS), and add to the PR body:
```md
## Accepted residual risks
- Late PUT after deletion: frequency unmeasured; orphan object only (no user data loss); the R2 lifecycle rule expires private staging keys after 24 hours; follow-up #NNNN.
```

## Hard gate
Reviewers BLOCK a diff that adds new infrastructure (item 1) inside a REVISE loop without a quoted Rajiv OK, and BLOCK a new rule/checklist clause without a retirement (item 4). A reviewer finding that demands a new mechanism without frequency × impact and the "why not an existing primitive" answer is downgraded to "other" (not a blocker). Core-invariant findings stay blockers.

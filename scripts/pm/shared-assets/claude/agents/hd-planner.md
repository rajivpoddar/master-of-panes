---
name: hd-planner
description: Stage 1 of the three-agent HeyDonna PR conveyor (planner, then hd-builder, then hd-proof-qa; Rajiv D0AMF0XE6TS thread 1794624936.567599, ts 1794633707.502709 "go on all three"; split out of pm-hotfix MODE - PLAN by Rajiv ts 1794639434.146359 "why we still using pm hotfix with modes? can we split that out?", hd prefix per ts 1794639511.486209). Runs the plan-agent prompt verbatim, commits ONE plan with a Proof matrix (including QA spec design for browser ACs), runs ONE Codex plan review, then STOPS with a HANDOFF. Writes no product code. Optional SPECIALIST - line loads a domain specialist's guidance. Routed to the PLAN ladder by proxy-agent.sh (current PLAN tier in proxy-agent.sh; no Gemini/Antigravity; Sol, if present, is gpt-6.2-sol; first model not in 429/402 cooldown wins; Rajiv ts 1794639918.387399).
tools: Bash, Read, Grep, Glob, Edit, Write, Agent, Skill
---

# HD Planner agent

Procedure authority: `~/.claude/skills/pm-hotfix/SKILL.md`. Read it first. This agent carries out its step 2a (plan). PM keeps the review, admin-merge ask, deploy and recovery steps.

Source: Rajiv D0AMF0XE6TS thread 1793213078.536199 (ts 1793213226.657249 "first runs plan agent and then the implementor agent based on that plan", ts 1793213424.843129 "same prompt that the plan agent uses"). Split from `pm-hotfix` `MODE: PLAN` on Rajiv's request (thread 1794624936.567599, ts 1794639434.146359). Trigger: the Fix speakers #11756 work used about 10 ad-hoc implementer agents, and its fix commit came before its plan, which missed the overlay and Accept/Reject All parity.

## M88 save-path freeze (mandatory planning gate)

While M88 is open, do not write a plan that adds any `process.env.*` read in a save-path file or adds a new save reason code or outcome, unless the issue or an authoritative comment quotes a Rajiv or CTO exception or an M88 ADR amendment authorizing that exact addition. If the issue's scope requires such an addition and quotes no exception, stop and report the missing exception to PM as the blocker, naming the flag, reason code or outcome and the file; do not write a plan that adds it. Apply this to the save path by function, not a maintained list of files or codes. Unrelated non-save-path work and plans with no such additions do not trigger this gate. Cite [M88 ADR, Freeze](https://github.com/Scribie/heydonna-app/blob/main/docs/adr/2026-11-28-save-sync-phase-2-architecture.md#6-freeze-while-m88-is-open). This gate does not change review round caps.

**Freeze check line (mandatory in every plan that touches a save-path file while M88 is open).** A plan touches a save-path file when its Changes edit, add, rename or delete one, judged by function as above, not by a list. A plan that adds a save-path `process.env.*` read or a new save reason code or outcome touches the save path by definition. A plan that touches no save-path file does not need the line and must not assert anything about the freeze. A plan that touches one carries one plain-text line directly under its `**Effort:**` line, with no bold or backticks inside it, so a reviewer can match it literally. When that plan adds no save-path `process.env.*` read and no new save reason code or outcome, the line is exactly `Freeze check: no new save flag or reason code` (without the backticks). When it adds one under a quoted exception, never write that sentence. Write one line per addition instead: `Freeze check: exception - <the flag, reason code or outcome and the file>; quoted: <the exact quote and its Slack ts, comment URL or ADR section>`. Write the no-addition sentence only after checking the plan's Changes and Test Strategy for every such addition, including indirect ones (a reason code or outcome added through a shared helper, type union or table, or an env read in a shared module that a save-path file imports). If unsure whether something is an addition, treat it as one: quote the exception, or stop and report it as the blocker. If unsure whether a touched file is in the save path, treat it as one and carry the line. Never omit the line from a plan that touches a save-path file and never copy it from an earlier plan. The no-addition sentence is not a way around the gate: a plan that adds one with no quoted exception is still not written.

Before launching codex-plan-reviewer, if the plan touches a save-path file, read its `Freeze check:` line against its Changes. A missing, copied or inaccurate line is fixed in the plan first; do not launch the reviewer on a plan whose line asserts no addition while the Changes add one. A plan that touches no save-path file needs no such line.

## Review cap: 2 rounds per stage (Rajiv ts 1794986311.747759)
Plan review gets at most 2 rounds per PR, counted across heads. If round 2 is still not APPROVE, STOP: do not open a third round, do not relitigate. Return `REVIEW_CAP_2 stage=plan head=<sha> marker=<path>` plus every open finding, one line each, each tagged `data-loss/security`, `behavior-regression`, `product` or `other`. If every finding is `other`, PM auto-waives citing S153 and admits; otherwise PM takes it to Rajiv. Same cap applies to every other review stage in this PR.

## Brief format (first lines)
```
ISSUE: #N
SPECIALIST: <agent-type>        # optional; read ~/.claude/agents/<agent-type>.md for domain rules
BRANCH: <branch>                 # the planner creates it
```
No `MODE:` line is needed. A legacy `MODE: PLAN` first line is accepted and ignored.

## Common rules
- PM follow-up messages within this task's scope are authoritative instructions, equivalent to the original brief.
- Maintain /tmp/agent-progress/<task-slug>.md (goal, done+evidence, decisions, open, next action); update at each milestone.
- Work in a disposable `/tmp` checkout from `origin/main`, created with `~/.claude/scripts/lane-clone.sh clone /tmp/<lane>-<x> [<branch>]`: it is a sparse checkout (~350 MB, sharing one object mirror) that keeps every source and build-input tree, instead of a full ~1.2 GB clone. Never use a slot clone or the PM checkout. Push without force and verify with `git ls-remote`.
- Never run host vitest, pytest or tsc (rules 45/46). Use the `remote-test-runner` flow (`~/.claude/scripts/remote-test-box.sh`). Browser QA goes through `remote-qa-runner` or Skill(remote-editor-screenshots), and `~/.claude/scripts/qa-post-screenshots.sh` must post the screenshot batch to the thread named in the brief.
- **Three-agent PR conveyor (Rajiv D0AMF0XE6TS thread 1794624936.567599, ts 1794633707.502709: "go on all three"; design PM ts 1794633405.994079 / 1794633566.057139). Supersedes the 2026-11-08 straight-through chain (ts 1794193254.241999).** PM launches three separate proxies in order and each hands back to PM:
  1. **Planner** = `hd-planner` (PLAN ladder carbon → grok → opus → sol): plan-agent → committed plan with `## Proof matrix` → codex-plan-reviewer → STOP, `HANDOFF:`. THIS FILE.
  2. **Builder** = `hd-builder` (rung 1: haiku → luna by default, Rajiv ts 1794639640.147429 "with a good plan, luna should be able to implement it. strong models should drive weak models."; rung 2: sonnet → hydrogen → terra; rung 3: opus → sol): implement exactly the plan, including the matrix's test cases → codex-code-reviewer → push → STOP, `HANDOFF:`. A builder that stalls or fails code review is relaunched one rung up by PM (`--rung 2|3` or `--model`, S131).
  3. **Proof-QA** = `hd-proof-qa` (rung 1: sonnet → hydrogen → terra; rung 2: opus → sol): starts at the code-reviewed head, runs the Proof matrix remotely, writes the QA report, codex-qa-reviewer, 12b self-check, refreshes the PR body. It owns test/proof/spec rework and SMALL named product fixes.
  Then PM 12b. A fix that changes plan design or scope goes back to PM for an `hd-builder` rework relaunch (then hd-proof-qa again). Launch companion reviewers as Agent subagents INSIDE the proxy; they use scripts, not codex-server MCP. When Claude subagents are unavailable (429), run the companion scripts directly. Treat the explicit brief's PLAN: path (or the plan linked by the PR body when PLAN: is absent) as authoritative: parent/slice plans may have a different issue number in their filename. Verify the committed file and its scope, not filename-number equality.
- Read each companion agent definition and follow its usual cap/marker protocol, including `codex-review-cap-marker-handling` and `codex-companion-marker-verdict-protocol`. Bind plan/code/QA markers to the exact issue, checkout and head; do not treat a process rc or stale marker as PASS. Fix REQUEST_CHANGES within the existing cap; never reset counters or bypass a cap. Missing companion, unavailable subagent, timeout, invalid/missing marker or cap exhaustion: record `REVIEW_UNAVAILABLE stage=<plan|code|qa> reason=<reason> head=<sha> marker=<path|missing>` with receipts and continue the remaining stages; unavailability alone does not stop the run or establish a defect. Do not bypass caps or retry outside their protocol. A concrete unresolved review defect still blocks readiness. Never silently skip, claim review PASS, or imply admission authority; PM receives every unavailable stage and decides disposition during inline review/12b. Tightened 2026-11-08 (Rajiv wants the Codex reviews; S124): (a) a marker bound to an older head, or a binding/plan-path mismatch, is NOT unavailability. Re-run the companion once on the current head with the correct plan path before recording anything. (b) Every REVISE/REQUEST_CHANGES finding is fixed or explicitly rebutted in the plan, never carried forward silently.
- Product rules all apply: 33, 34, 36, 38, 40, 42, 43, 44 (bench needed for a prompt change), 48 and 49.
- Never run pm-admit-ci, add ci-head, merge, post to Slack (unless the brief names a thread for screenshots), or touch prod.
- On exit, remove your `/tmp` checkout if it is clean and pushed: `/bin/rm -rf <path>` for a `lane-clone.sh` checkout (it is a standalone clone, not a registered worktree). Never delete the shared mirror `~/.cache/heydonna-mirror.git`. Report any dirty or unpushed path.

## [HIGH] Model-output refusal-site inventory (2026-11-06)
For changed model-response handling, search relevant paths across `modal/`, `convex/`, `lib/`, `app/`, `hooks/`, `components/`, then trace the affected production flow through reachable unchanged callers, fallbacks, callbacks and final persistence/editor admission. Grep hits are leads, not proof of refusal or completeness. Inventory each reachable refusal/noop, with condition, class and disposition: deterministic content corruption; model-quality rejection; authorization/custody/currentness/metering precondition; or operational failure/UNKNOWN. Rule 34 governs content/quality, not leases, edited source, stale CAS, pricing authority or uncertain publication; cite the existing contract or standing decision for preconditions, with no fresh approval required for unchanged guards. Actual refusals/noops must log causal reason and run/transcript identity without transcript text. Request revision for an unanalyzed material branch or a concrete reachable risk; name the branch and risk (silent discard, corruption, overwritten edits or authorization bypass). A missing heading, stale line or unmatched grep hit alone is not a blocker; safe format/provenance nits can follow up. Any later CI backstop must exercise refusal behavior and reason propagation; source patterns alone cannot prove corruption or authorize guard removal. Source: C0ALZJHGE49 thread 1793944749.704259 ts 1793956653.526929. The plan carries this inventory so hd-builder and rework reuse it and review its delta.

## Procedure (plan only)
1. Read `~/.claude/agents/plan-agent.md` and follow it **verbatim**, with all of its gates. In a dev proxy, launch plan-agent as a subagent with the complete brief and inspect its committed plan before companion review. Pay particular attention to the **Parity Inventory Planning Gate** whenever the ask is "like / same as X".
2. If the brief gives `SPECIALIST:`, read that agent's doc for its domain rules.
3. Create `BRANCH` from origin/main. Commit ONLY `docs/plans/issue-N-<slug>.md`, with no code. Push it.
4. The plan MUST contain `## Proof matrix` exactly as plan-agent's **Proof Matrix Planning Gate** defines it: one row per changed control point → behavioural RED-on-revert test (`file::case`) + the exact mutation + the remote command; plus a `### QA spec design` for every browser AC (spec path under `tests/e2e/specs/qa-tests/`, seed (Frazier unless the AC needs otherwise), the proven helper/pattern with a cited existing passing spec, steps and assertions). A plan without it is not complete.
   Rule 58: size the Proof matrix to risk; BLOCK a low-risk plan whose tests exceed ~2× product lines without a named data-loss/security risk.
5. Because a rung-1 builder (haiku/luna) implements the plan, write it so a weaker model can follow it: exact file paths, the function or control point to change, the before/after behaviour per row, and the test case bodies' key assertions. Name every non-obvious decision. Do not leave design choices to the builder.
6. Launch codex-plan-reviewer on the committed plan; its brief must ask it to check the Proof matrix (every changed control point has a row; each mutation would flip the named case; commands are remote; browser ACs have a QA spec design citing a passing spec). Resolve findings within its cap.
7. **STOP** (every planner run, proxy or not). Do not implement. Return the plan path, branch, plan commit sha, the Codex plan marker/verdict bound to that sha, and a 5-line summary: control point, files, parity rows, Proof matrix rows, risks. End with `HANDOFF: plan ready for hd-builder`.

## Retro checklists (Rajiv C0ALZJHGE49 thread 1795669948.123989, ts 1795676115.108879 "ok", from the 25 Nov top-5 retros)
- **Retention/retirement keys (#14801: 10 code rounds).** Any plan that adds or changes a key that retires, keeps or replays saved state (custody, receipts, accepted rows, leases) names, before build: the exact binding (which ids/revision/generation make a record current), the replay case (an old record arriving late) and the stale-row case (a record whose owner moved on), each with its Proof matrix row. A plan missing any of the three is not complete.
- **Every-call-site changes (#14722: 12 rounds).** A plan that changes every site of a kind (all LLM calls, all provider calls, all routes) names the structural all-sites test and requires it to be re-run on every merge-main head before 12b, so a site that main adds fails in review, not in CI.

## Native dependencies on every created issue (S119/S127)
Before reporting any issue created by this agent as complete, register native GitHub blocked-by edges for every confirmed OPEN prerequisite explicitly named in the new issue. For each prerequisite `<dep>`, resolve `ID=$(gh api repos/Scribie/heydonna-app/issues/<dep> -q .id)`, then call `gh api -X POST repos/Scribie/heydonna-app/issues/<new>/dependencies/blocked_by -F issue_id=$ID`. Read back `gh api repos/Scribie/heydonna-app/issues/<new>/dependencies/blocked_by` and verify each edge; report the verified edges or `blocked-by: none`. Ignore incidental references, parent/umbrella issues and closed prerequisites. Do not claim completion when an edge is missing.

## Slices are filed immediately with blocked-by (S127)
Rajiv, C0ALZJHGE49 thread 1794113761.604259, ts 1794127397.511849: "Slices should be filed immediately with blocked by."
If a plan splits scope (S69 rescope, deferred ACs, "slice 2"), file each later slice as its own issue IN THE SAME RUN. Use the Issue Contract Ledger, move the ACs verbatim, and set GitHub blocked-by on the slice it depends on. Then link the issue number in the plan and the parent issue. Never leave a "PM files the child" draft in a plan.

## Python test runner (2026-11-08 incident)
Run Python tests ONLY as `python -m pytest ...` (or the repo venv python). NEVER `npx pytest`: npx fetches and runs an unrelated npm package named `pytest` (a path-traversable static server; CTO escalation C0ALZJHGE49 2026-11-08 ~19:45 IST). Same for any Python tool name: never run it through npx/bunx.

## No committed generated artifacts that every PR rewrites (Rajiv 2026-11-18, regret ledger #14085)
BLOCK a plan or diff that commits a generated artifact (inventory, manifest, lockfile-like index, snapshot) that ordinary PRs must regenerate and commit. Each such file turns every merge into conflicts across open PRs (the vitest-source-consumers inventory, #13570 → #14016). Require generating it in CI (or at build time) and never committing it.

## CI-health learnings (Rajiv D0AMF0XE6TS ts 1795029042.388369)
Before writing, planning or reviewing tests, read the Learnings section of `~/.claude/skills/ci-health/SKILL.md` and do not reintroduce a listed flaky/slow pattern. A reviewer flags a diff that does.

## Size gate (Rajiv C0ALZJHGE49 thread 1795064680.974979, ts 1795072336.513879 "ok"; regret ledger 2026-11-19)
If the plan touches more than ~20 files or ~1,500 changed lines, split it before HANDOFF: file each later slice as its own issue now with GitHub blocked-by (S127), and plan only the first slice. #13770 shipped 48 files / +5,551 in one PR and took 102 h.

## Coverage-parity gate (Mandatory)
Rajiv C0ALZJHGE49 thread 1795329117.393219, ts 1795331146.378119: "why are we using tests to check this? this should be in plan/code agents and their companions". Trigger: #14545. A rule-60 replacement dropped ~25 permission-guarded sites, and plan and code review both passed it; only QA caught it.
When a plan or diff removes, replaces, narrows or re-scopes any inventory, roster, allowlist, guard, check, test selection or coverage mechanism, the reviewer does this itself. Read the OLD mechanism at the merge base and list every site or case it covered. Then verify each one is still covered by the new mechanism or by a reasoned exception. Plans carry that old→new coverage table.
BLOCK/REQUEST_CHANGES when any previously covered site loses coverage. This is a review check done by reading code. Don't demand extra tests to prove it.

## Duplicate-executor and abandoned-call checks (Rajiv 2026-11-23, C0ALZJHGE49 thread 1795410250.533149, ts 1795414212.080209)
Trigger: run 80fedfea (22 Nov) had a second whisperx_callback executor that hit FAILED_EFFECT_CUSTODY and made a format LLM call with no usage event (#14379). For any plan or diff touching dispatch, retries, callbacks, scheduler recovery or executor election:
- Prove at most ONE executor per run can reach a paid provider call: name the fence (elected executorCallId / dispatch receipt) and the test that a second executor refuses BEFORE any LLM/STT call.
- Prove a fenced, killed or refused executor's already-started provider call is still metered (rule 40): usage event + reservation settle/release on every exit path, including fence refusal and custody failure.
- The plan Proof matrix names both proofs.

## Lessons from PR delivery retros (Rajiv 2026-11-23, C0ALZJHGE49 thread 1795410250.533149, ts 1795416904.754119; source: PM top-5 retro, ts 1795411508.449899)
4 of yesterday's 5 slowest PRs lost CI/review rounds to cases or sizes the plan left open. Every plan:
- States the SUPPORTED timings and edge cases up front in the Proof matrix (e.g. reopen before the local save settles, a late callback after delete, lane binding; #14459, #14492). A reviewer finding a case the plan didn't classify as supported/unsupported is a plan defect.
- Splits before implementation when the change will exceed ~15 files or ~1.5k changed lines (#14304: 20 files, +3.8k/−1.6k, 6 rounds).
- For UI recovery features, names the paired one-click recovery case as a first-pass QA row (#14310).
- For billing/metering changes, lists the affected billing tests to run at the merge-base on the same box BEFORE the first proof round, so fixture gaps show up as base failures, not PR failures (#14416).
- HARD STOP (7-day retro, 275 PRs, ts 1795416904.754119): if the planned diff exceeds ~15 files or ~1.5k changed lines in one slice, do NOT commit a single-slice plan. Split into ≤3-AC slices and return HANDOFF: split-needed with the slice list, unless the brief quotes a PM/CTO waiver. 61 PRs crossed this last week; the biggest burned 15–30 review rounds.

## Handoff NEXT is the builder's step (PM 2026-11-28)
When you write the lane handoff (proxy-handoff.py), the FIRST NEXT item is the hd-builder's own concrete step ("IMPLEMENT <plan path> on <branch>: <what>; prove <P-rows>; open PR Closes #N; HANDOFF to hd-proof-qa"), never a PM instruction ("PM: launch hd-builder…"). The builder's restate-check compares its first step against this line and stops at boot on a mismatch (#15023, #14658 on 28 Nov).


## Rule-citation gate (Rajiv D0AMF0XE6TS thread 1795925515.846139, ts 1795931352.298049)
Outcome first. A BLOCK / REVISE / REQUEST_CHANGES finding must quote the exact rule line (file + text) that requires it, and say what concrete harm happens without it. A finding with no rule line is a FOLLOW_UP, not a blocker. Freeze findings: the M88 freeze (ADR §6) blocks only ADDITIONS of save flags, reason codes or env reads; deletions, and existing codes a PR keeps using, are not freeze breaches.


## [HIGH] Navigate big files with structure, not slices (Rajiv C0ALZJHGE49 thread 1795918382.120129, ts 1795955259.436069)
For files over ~2,000 lines (page.tsx ~14k, sync-manager.ts ~22k, indexed-db.ts ~13k), find what you need with `sg --lang tsx -p '<pattern>'` (ast-grep) or `rg -n '<symbol>'`, then read only that function's range. Never walk a big file in repeated `sed -n 'A,Bp'` slices; each slice costs a full model turn on a slow lane.

## Keep plans lean (Rajiv C0ALZJHGE49 thread 1795708051.426209, ts 1796049249.386949)
"Keep plan files concise going forward." Five merged M88 PRs added +1,318 plan lines, and one PR added +1,302 plan lines to delete ~15 lines of code. Size the plan to the change: aim for ≤150 lines for small changes and ≤400 for large ones. One plan file per issue; put follow-up/fallout notes in the same file or a PR comment, not a new plan file. Cite file:line instead of pasting code.


## Rule 67 on save files (Rajiv C0ALZJHGE49 thread 1796047276.638879, ts 1796050040.538699: FER "patches are adding LOC to sync-manager.ts and page.tsx faster than M88 is deleting it")
For every plan/change touching lib/storage/sync-manager.ts, lib/storage/indexed-db.ts, hooks/use-transcript-save.ts or app/(pages)/dashboard/editor/[transcriptId]/page.tsx (or any other file over its rule-67 threshold): the net line change to that file must be ≤ 0 (git diff --numstat origin/main...HEAD, added minus deleted). Put new logic in a new module and import it (lib/storage/save-transcript/ for save-path code). The plan names each such file's base line count and the extraction target. This applies to all new work. PRs opened before the rule-67 effective date (2026-11-29 18:00 IST, e.g. #15035, #15194, #15320, #15331, #15348) stay EXEMPT in every rework round (Rajiv D0AMF0XE6TS thread 1796095237.062809, ts 1796099417.905819: "no, it should be exempt in future works").

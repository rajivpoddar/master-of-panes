---
name: proxy-agent
description: Proxy launcher (out-of-process PM agents via CLIProxyAPI) that Skill(launch-agent) calls for every launch (burn-only, no cap: Rajiv D0AMF0XE6TS ts 1796094323.538239). Runs a file-based PM agent out of process while the PM stays on direct Claude. Do not use this as the entry point — Skill(launch-agent) comes first. Follow launch-agent for the 12b routing exception. Runs are named peer sessions steerable with native SendMessage; safety hooks stay on.
---

# proxy-agent

Source: Rajiv, DM D0AMF0XE6TS thread 1794087326.732679:
- ts 1794102850.404149: "can we use these instead of hotfixes now? the model has to chosen based on how urgent the work is."
- ts 1794103421.702049: "create a skill for the proxy subagents and wire it up in buddhi."

Admission = burn pace + provider cooldown + physical limits (memory/disk/Spark); no count caps (Rajiv 1 Dec / 3 Dec ts 1796263719.690959).

On rc 73 `IN_PROCESS_AVAILABLE type=… burn=… ceiling=…`, launch the same eligible brief once as an in-process Agent. On rc 74, use the existing queue receipt. Start at `Skill(launch-agent)`.

## [HIGH] Model routing = THREE tiers (v2 launcher, proxy_pools.py; CTO C0ALZJHGE49 thread 1796262301.674619, ts 1796267067.081959; Rajiv ts 1796266986.532909 "ornith can be dropped. we are going to use our fine tuned inklings exclusively on spark")
Supersedes the earlier THREE-levels text and the PLAN/TOP/REVIEW/MID/LIGHT/BUILD1-3/PROOF1-2 lists below (kept for history). Spark = Inkling only (inkling-2-mini, pi/inkling-2-mini); ornith and qwen3.8-flash-next are removed and refused as pins.
- Tier 0 Light/Ops (cleanup, triage, backlog, CI-status/log checks, box-only proof runs, main-red-skip, heartbeats): Inkling → OpenCode (deepseek-v4.1-flash, glm-5.3) → Sarvam → gpt-6-luna → claude-haiku-5-5.
- Tier 1 Standard full-workflow (P2/P3 hd-builder, hd-proof-qa, pm-admission-reviewer, mop-main-repair, pm-ops-tooling, default for any unlisted type): Inkling → claude-sonnet-5-5 → ultra/claude-sonnet-5-5 → gpt-6.1-terra → grok-4.7 → OpenCode → Sarvam.
- Tier 2 Frontier/high-risk (P0/P1 hd-builder, save/sync and billing builders, hd-investigator, explore-issue-agent, pm-arch-reviewer, standalone hd-planner, growth/blog and other *-reviewer types): Inkling (skipped on save-v2 and handoff bans) → claude-opus-5-5 (P0/P1 lockout only) → claude-sonnet-5-5 → ultra/claude-sonnet-5-5 → claude-fable-5-2 → gpt-6.2-sol → grok-4.7.
- `--rung 2` moves Tier 1 into Tier 2; `ban_source=handoff` skips Inkling. SPARK_PROXY_CAP is read from proxy-caps.env and is unchanged.

## Why
The PM runs on direct Claude because PM quality degrades behind cliproxy. In-process subagents always share the PM's endpoint, so they bill Claude. A proxy agent is a separate `claude -p` process pointed at CLIProxyAPI (127.0.0.1:8317), which routes to Claude, Codex, Grok and OpenCode Go accounts. Prompt caching works there because session-affinity was turned on 2026-11-08.

## Launch (always Bash `run_in_background: true`)
1. Write the brief to a file with the **Write tool**, never a heredoc in the launch command. PM hooks scan Bash text: for example, a brief that mentions an issue-create command gets blocked. The brief must be complete and one-shot, and it keeps the agent's usual header contract, e.g. hd-planner / hd-builder (pm-hotfix is a compatibility shim) / `ISSUE:` / `PR:` / `PLAN:` / `SPECIALIST:`. hd-builder briefs also carry one line `PROPERTIES: <2-4 precise engineering terms for this issue>` (terms from the HeyDonna Vocabulary Contract in .claude/agent-guides/hd-builder.md, e.g. wire-contract parity, real-producer proof, fenced CAS write, idempotent replay, fail-closed missing evidence, crash-restart lineage).
2. Launch it:
   ```bash
   PROXY_AGENT_NAME=proxy-<short-task> PROXY_AGENT_OUT_DIR=<scratchpad>/proxy \
     ~/.claude/scripts/proxy-agent.sh <agent-type> <brief-file> [--model <exact-id>] [--max-turns N] [--out <file>]
   ```
   - `<agent-type>` must exist as `~/.claude/agents/<type>.md` or as `.claude/agents/<type>.md` in `--cwd`. Built-in agents such as claude-code-guide and Explore cannot run this way.
   - Omit `--model` for the tier pick (the literal `auto` also works). When an approved exact pin is needed, use the complete model ID: gpt-6.2-sol for Sol, gpt-6.1-terra for Terra. An alias is not evidence of the resolved model; read the resolved id from the launch log. An explicit `--model` is a PIN, aliases included (Rajiv D0AMF0XE6TS thread 1795921348.786679, ts 1795921496.807969 "ok"; trigger: pools full, so `--model gpt-6.1-terra` ran three lanes on hy4-flash-free; "explicit --model is honored, exception none"): `luna`, `haiku`, `terra`, `sonnet`, `opus`, `sol`, `fable`, `astra` and raw ids resolve to their one model (gpt-6-luna, claude-haiku-5-5, gpt-6.1-terra, claude-sonnet-5-5, claude-opus-5-5, gpt-6.2-sol ...). When admission is blocked by pacing, a physical limit, or a recorded 402/429 cooldown the launch QUEUES (rc 74, CAPACITY_WAIT row, never an in-process offer) and never falls through to another model; a known cooldown is read before any P0 preemption, so a cooled pinned lane never preempts an incumbent. Only `auto` (or no `--model`) walks the tier levels. Queued pins relaunch from the PM queue, not by re-passing a different model.
   - The PM is notified when the Bash job exits. The last line is `PROXY_AGENT_DONE rc=<n> ... out=<file> log=<file>`. Read the `--out` file for the report. Read the `.log` only for errors, and never print keys.
3. Record ownership with `pm-ops.py obligation-upsert ... --owner "proxy-agent <model> (<name>, <time>) ..."`.

## Checkout and tmux
- The single `PM_ROLE_TYPES` allowlist contains `growth`, `pm-ops-tooling`, `pm-triage-agent`, `customer-artifact-investigator`, `cleanup-pr-runner`, `pm-admission-reviewer`, `donna-influencer` and `explore-issue-agent`. These start in `/Users/rajiv/Downloads/projects/heydonna-app`, including when `--cwd` is supplied. Other types retain dev routing (explicit `--pm-role` remains available). Dev agents must create their own worktree; the launcher does not yet create one automatically.
- Before the tracked-changes guard, ordinary unstaged tracked-file modifications in the exact dedicated setup checkout are saved as a binary-capable `git diff` in `~/.heydonna/proxy-setup-dirt/<UTC>.patch`, then restored with `git checkout -- <files>`. Success logs `PROXY_SETUP_DIR_RESTORED patch=<path>`. HEAD is never moved by this restore; untracked/ignored files are untouched. Staged changes, deletions, renames, conflicts, submodule dirt and other checkouts retain the existing refusal. Archive/checkout errors refuse the launch. Offline proof: `python3 -I ~/.claude/scripts/tests/test_proxy_agent_routing.py`; normal `PROXY_AGENT_DRY_RUN=1` reports routing without touching git.
- Default cwd: `/Users/rajiv/Downloads/projects/heydonna-app-proxy` (PORT 3009); override with `PROXY_AGENT_CHECKOUT` (or `--cwd`). The untouched 3005 checkout remains an explicit fallback. Missing clones, live slots 3001–3004, PM cwd and tracked changes are refused; untracked files are allowed. Never edit/commit in this rule-source clone: create a separate worktree for edits.
- The dedicated checkout has its own Convex dev project `heydonna-proxy` / `small-setter-918`; do not reuse a slot deployment. Provider/Modal endpoints and seeded browser-QA readiness must be provisioned separately before local app use; app proof stays on remote boxes. No MoP slot registration or local MoP relay is installed.
- Each named peer runs in a detached `0:px-<name>` window of the attached session, without changing the selected window or PM pane layout. `PROXY_AGENT_TMUX_SESSION` is a test/alternate-session override. Clean exits close automatically; failed windows remain dead for review.
- A wrapper EXIT trap reports normal completion and early shell termination via `~/.claude/scripts/proxy-agent-stop.sh` → the existing `message-pm.sh` MoP relay. The message includes name, rc, output path and the final RESULT line (or UNAVAILABLE reason). This is verified PM pane delivery, NOT a claim of native SendMessage transport. Delivery is fail-open and recorded in `<out>.delivery`; Bash completion remains available. SIGKILL/machine failure cannot run an EXIT trap.
- The wrapper waits via `tmux wait-for`; output/log paths and native `--name` steering remain unchanged.

## Model routing: Claude haiku/sonnet/opus/fable (CURRENT, Rajiv 2026-11-13)

Source: Rajiv, DM D0AMF0XE6TS thread 1794573312.657559, ts 1794577100.350209: *"enable only dc53c2ad-dev@heydonna.law and dc53c2ad-qa@heydonna.law. disable the rest of the accounts. configure proxy agents to use haiku/sonnet/opus/fable. fable should be used only for planning and P0's which get stuck. update the skill."*

- S138's two-account pin is dropped (S142). Enable only the proxy Claude account with the greatest verified weekly headroom (Rajiv ts 1795051389.930029, Nov 19); pace from that enabled account and keep the PM pane's Ultra login outside CLIProxyAPI. The four team accounts are inventory, not four simultaneously enabled accounts.

- **Ultra first while the team Claude account is DOWN (Rajiv C0ALZJHGE49 thread 1796345432.273279, ts 1796348369.245659: "why is the claude ultra account not being used?").** The tier walk reaches ultra/claude-sonnet-5-5 only after the team claude-sonnet-5-5, and explicit pins (claude-haiku-5-5, claude-sonnet-5-5) always bill the team account. When proxy-burn-dial shows the Claude pool DOWN and ultra headroom > 0, pin Claude-bound lanes `--model ultra/claude-sonnet-5-5` (haiku-sized lanes too). Verify the launch line says launch_model=ultra/... .
- Aliases: `haiku`=`claude-haiku-5-5`, `sonnet`=`claude-sonnet-5-5`, `opus`=`claude-opus-5-5`, `fable`=`claude-fable-5-2`. All 200k window / 64k out. Nested subagents always map haiku/sonnet/opus to the same Claude ids.
- **Ladders (CURRENT = buddhi S142/S143; S138/S139/S140 are dropped).** No Gemini, Hydrogen, Carbon or Antigravity proxies. No habitual Sol pin (Rajiv ts 1794720589.429929: "apply 4. cut down sol usage on proxies."); where an approved rung or scoped directive uses Sol, use exact gpt-6.2-sol (S149), never gpt-6.1-sol. The default urgent sync/lockout/security route stays gpt-6.1-terra, and Terra stays in its tiers.
  - LIGHT: claude-haiku-5-5 → gpt-6-luna. MID: claude-sonnet-5-5 → gpt-6.1-terra. TOP: claude-opus-5-5 → grok-4.7. REVIEW: claude-fable-5-2 → TOP. First model not in 429/402 cooldown wins. Use launch-agent's live role/rung selection: prefer supported Claude options, eligible OpenCode, Grok, then Codex within the tier; default rung for new work except named pins; escalate on evidence (stall, failed review), not just priority.
  - hd-builder rung 1 haiku→luna, rung 2 sonnet→terra, rung 3 opus. hd-proof-qa rung 1 sonnet→terra, rung 2 opus. hd-planner is TOP. Reviewer proxies use REVIEW. Do not pass `hydrogen`, `carbon`, `ag-*` or a `sol` alias; an approved Sol pin uses exact gpt-6.2-sol.
  - For 12b, follow launch-agent’s in-process review-round reservation procedure. hd-proof-qa remains proxy-only.
  - OpenCode Go models route through CLIProxyAPI. Nested haiku/sonnet/opus aliases stay on the Claude/Grok/Codex routes.
  - Free-model guard, UNCONDITIONAL (Rajiv DM D0AMF0XE6TS ts 1794984605.382609 "yes"; CTO REVISE of 970d140, C0ALZJHGE49 thread 1794985651.254889, ts 1794987952.900739: grant eligibility only from an existing restricted execution profile, else leave the two IDs ineligible). `muse-spark-1.3-contributor` and every alias/decorated `hy4*` form are never eligible for any launch, `--resume` or auto-continuation: no `--data-scope` declaration, QA replay mode, role or brief check, or recorded verdict lifts it. ONLY exception (Rajiv ts 1795104956.054309 / 1795106112.425109, CTO PASS ts 1795105257.323399): the exact id `hy4-flash-free` may be tier-selected for resolved hd-builder/hd-proof-qa during the approved free window, within the approved window; keep the normal proven fallback (`--data-scope` and `--qa-mode` are still parsed so a stale caller does not fail, but ignored with a notice). The deny runs on the router-equivalent identity (CTO REVISE ts 1794989163.540309): CLIProxyAPI strips a reasoning suffix `model(value)` and resolves the provider from the base model, so the guard lowercases, cuts at the first `(` or `[` and trims before comparing, and `hy4-flash-free(high)`, `muse-spark-1.3-contributor[1m]` and the router aliases `hy4-flash` / `opencode-go-muse-spark-1.3-contributor` are the same restricted models. Tier picks skip them (except exact `hy4-flash-free` for resolved hd-builder/hd-proof-qa) and fall to the next model; a raw `--model` (or a `--resume --model`) of any of them exits 75 `REFUSED free-model guard`; a generated run never continues on them (the continuation `case` is keyed on that identity). A permitted model's original `--model` argument is passed through unchanged. An unresolved automatic selection is refused the same way (CTO REVISE ts 1794991405.296039): only the literal `auto` is a tier request, and a decorated `auto(high)` / `AUTO` / `auto[1m]` would let CLIProxyAPI pick any registered model, so a raw `--model` or `--resume --model` whose router identity is `auto` exits 75 `REFUSED unresolved automatic selection` (the continuation `case` also stops on it). Use a vetted model for customer-content and prod work and for everything else. The Muse emergency gate, deepseek, glm and paid-route eligibility are unchanged.
  - Grok balance exhaustion (402) and provider 429 responses still trigger cooldowns.
  - Rung bounds (S144/S131): a run with no meaningful progress for >1h and no named external wait is promoted ONCE to the next eligible rung at the first hourly check; the 3h bound applies only to progressing but unresolved work. At the top rung send one CTO decision packet. A run waiting on an external event (CI, CTO decision, box lease) pauses its clock.
  - Explicit `luna`/`haiku`/`terra`/`sonnet`/`opus` are exact models and are pinned, not LIGHT/MID/TOP levels (29 Nov correction); for Sol pin the exact id gpt-6.2-sol (S149). Nested haiku/sonnet/opus stay Claude ids. `fable` is the reviewer tier, not a 12b route.
- Do not launch `gemini-*`, `hydrogen`, `carbon`, or `ag-*`.
- Pace from the hourly account line, not a heartbeat usage section.

The sections below are LEGACY and must not be followed. S142 dropped S138/S139/S140. S143 removed Gemini/Antigravity.

## LEGACY: Model by urgency (S120 / S129, superseded 2026-11-13)

Hydrogen (`gemini-4-hydrogen-xhigh`) is preferred when available, per Rajiv's 13 Nov directive (ts 1794573397.310359); `luna`/`terra` auto-remap; `sol` never. Per Rajiv's approved 13 Nov per-agent default (ts 1794573982.972709), dev proxies default to Luna and PM/admin proxies to Terra when Hydrogen is unavailable; an explicit `--model` always wins except for the approved Luna/Terra-to-Hydrogen remap.
| alias | use for | window / max out |
|---|---|---|
| `auto` (default) | Omit `--model`. Order, before the main model and the `ANTHROPIC_DEFAULT_*_MODEL` exports: `ag-opus` when Antigravity Claude Opus is not exhausted, else `gemini-pro` (`gemini-4-argon-high`, separate Antigravity quota from `gemini-3.8-flash`), else `gemini-flash` (`gemini-3.8-flash-high`), else `grok` (`grok-4.7`), else `luna` (`gpt-6-luna`). No round-robin. Gemini Flash is usable when `quotaInfo.remainingFraction` >= 0.10, or when listed with no `quotaInfo`; a `quotaInfo` containing only `resetTime` is treated as `0.00` (exhausted). Antigravity Claude and Gemini Pro `none` (missing `quotaInfo`) are UNKNOWN, not available: auto probes `claude-opus-5-5-high`, `claude-sonnet-5-5-high` and `gemini-4-argon-high` with a 1-token `/v1/messages` call, and only HTTP 200 (with no future `exhausted_until`) selects them. Never treats a 1-token probe 200 as available while a recorded `exhausted_until` is in the future. A 429 marks that exact model id exhausted for the `Resets in …` window parsed from the body, else 1 hour (`exhausted_until[<model_id>]` plus `ag_opus_exhausted_until` / `ag_sonnet_exhausted_until` / `gemini_pro_exhausted_until` / `gemini_flash_exhausted_until` / `grok_exhausted_until`, kept past the 5-minute cache). When a launched run exits `rc≠0` with a 429 `Individual quota reached … Resets in …` in the run's output file (`/tmp/proxy-agent/<run>.md`) or log, the parsed window is recorded for the exact model id (for every model, including `gemini-pro`, `gemini-flash` and `grok`) and the wrapper prints one clear `PROXY_AGENT_MODEL_EXHAUSTED model=<id> resets_in=<..> seconds=<..> until=<..>` line so PM can relaunch it. Each launch prints `proxy-agent: model=<alias> id=<id> window=<n> max_out=<n> haiku=<..> sonnet=<..> opus=<..> reason=<ag_opus=0.00 ag_sonnet=0.00 gemini_pro=1.00 gemini_rf=0.00 grok=200 rr=->`. Explicit `--model` skips this. | selected model's window |
| `ag-opus` / `ag-sonnet` | Explicit Antigravity Claude. `ag-opus` is `claude-opus-5-5-high`; `ag-sonnet` is `claude-sonnet-5-5-high` (`owned_by=antigravity`, the `-high` effort variants of Opus 5.5 / Sonnet 5.5). Skips the quota selector. Nested models stay the explicit fallback: haiku→`gemini-3.8-flash-high`, sonnet/opus→`grok-4.7`. | 1M / 128k |
| `sol` | **ONLY P0s and other genuinely urgent work** (live lockout/data-loss, P0 security- or sync-sensitive implementation). Never for investigations, analyses, reports, specs, ops tooling or non-P0 reworks; those use `luna` or `grok`/`gemini-flash` (Rajiv DM D0AMF0XE6TS thread 1794361418.525529, 07:14/07:16 IST 2026-11-11: "sol should only be used for P0s and other urgent work. do this with luna"; "update the proxy agent skill and add this rule"). Honored unchanged; not rewritten by `auto`. | 1.05M / 128k |
| `gemini-pro` (`gemini-4-argon-high`) / `gemini-flash` (`gemini-3.8-flash-high`) / `grok` (`grok-4.7`) | Subscription models `auto` spends after Antigravity Claude (`gemini-pro` → `gemini-flash` → `grok`): P1 rework, P2/P3, docs/body rework, CI classification/repair, investigations, triage, cleanup, heartbeat, issue filing. Passing an alias explicitly skips the quota selector. Nested subagents inside an explicit launch stay haiku→gemini-3.8-flash-high, sonnet/opus→grok-4.7 (Rajiv ts 1794144618.272919). | pro/flash 1.05M / 64k; grok 500k / 32k |
| `terra` / `luna` | Explicit GPT aliases, and `auto`'s fallback when the Antigravity, Gemini and Grok subscriptions are unusable. `luna` is gpt-6-luna; nested sonnet/opus falls through to `gpt-6.1-terra`. | 1.05M / 128k |

## Steering
Each run is a named peer session (`--name`). Find it with `ListAgents` under "Peer sessions" and send it messages with native `SendMessage` (`to: "<PROXY_AGENT_NAME>"`). The message is delivered at the agent's next tool round and treated as authoritative within the task's scope. Use this for CTO rulings or corrections that arrive mid-run. Launch a follow-up run only after the original has exited. Verified 2026-11-08: a probe was received verbatim.

## Safety (do not weaken)
- `--setting-sources user,project` keeps every user-level guard: block-all-pr-merge, block-secret-dump, block-convex-prod-destructive, the no-host-tsc/vitest rule, the issue-contract audits and the CI-rerun gate. It also keeps the deny rules for `git reset --hard`, `git restore`, `gh pr merge` and `git push --force`.
- A generated settings file re-adds the project safety hooks: the CTO-ladder gate, the issue validators, modal-secret, raw-tmux and block-force-push-rebase.
- Project settings/rules load from the proxy checkout; local settings (including MoP relays) are excluded. `PROXY_AGENT_RUN=1` suppresses reporting/state-writing hooks, not safety guards. UserPromptSubmit scripts are unchanged.
- Never go back to `disableAllHooks`. Verified 2026-11-08: a merge was blocked and a force-push was denied.

## Moving open PRs (the conveyor)

The Who column is the agent type. Launch each role in the table through `Skill(launch-agent)`, which always calls proxy-agent.sh; rc 73 means launch the same brief in-process once (burn-only); do not call the Agent tool directly.
| PR state | Next action | Who |
|---|---|---|
| rework (12b / Codex / CTO block) | `hd-builder` / `PR:` / `PLAN:` | proxy agent; escalate with `--rung N` |
| CI red | `ci-repair-agent` (classify, then rerun a flake or fix test/config) | proxy agent, `auto` (haiku) |
| conflicts with main | `hd-builder`, conflict-only brief | proxy agent; escalate with `--rung N` |
| plan needed | `hd-planner` (plan-agent incl. `## Proof matrix` + QA spec design, Codex plan companion; STOP + HANDOFF) | proxy agent, planner TOP |
| plan reviewed | `hd-builder` (code + matrix tests + QA spec, Codex code companion, push, DRAFT PR; STOP + HANDOFF) | proxy agent, rung 1 by default |
| code-reviewed head | `hd-proof-qa` (matrix RED→GREEN, affected tests, typecheck, QA spec + video blank check, QA report, Codex QA, 12b self-check, PR body refresh) | proxy agent, proof-QA rung 1 |
| proof needs design/scope change | `hd-builder` (plan delta + plan review if scope changes, code review, push, STOP) then `hd-proof-qa` again | proxy agent, rung 1 by default |
| 12b | `pm-admission-reviewer` | in-process via launch-agent’s review-round reservation |
| admission | `~/.claude/scripts/ci/pm-admit-ci.sh <PR>` | PM, Bash background |
| dual green | head-pinned CTO merge ask | PM |
| merged | `cleanup-pr-runner` (served-revision readback, tracker) | proxy agent, `auto` (haiku) |

PM gates are unchanged:
- **Three-agent conveyor** (Rajiv D0AMF0XE6TS thread 1794624936.567599, ts 1794633707.502709; supersedes the straight-through dev chain): PM launches the planner (`hd-planner`, TOP: plan-agent → codex-plan-reviewer, which checks the Proof matrix; STOP) → on handback the implementer (`hd-builder`, rung 1: implementation → codex-code-reviewer → push; STOP, no self-QA) → on handback `hd-proof-qa` (rung 1: remote RED→GREEN per matrix row, affected tests, typecheck, QA spec, codex-qa-reviewer, 12b self-check) → PM 12b. hd-proof-qa owns test/spec rework and small named product fixes; design/scope changes return to PM for an `hd-builder` rework relaunch. Run companion scripts as subagents inside the proxy, or directly via `node ~/.claude/skills/codex-review-companion/codex-review-companion.mjs` when Claude subagents are 429-cooled; never via codex-server MCP. REWORK reuses an already-reviewed committed plan when scope is unchanged (no repeat plan review), otherwise reviews the plan delta. The brief's PLAN: path, or the PR body's linked committed plan, is authoritative even for parent/slice issue filenames.
- Follow the companion definitions' cap and exact-head marker handling; missing companions, timeouts, invalid markers and exhausted caps return `REVIEW_UNAVAILABLE stage=<stage> reason=<reason> head=<sha> marker=<path|missing>` with receipts and continue remaining work; unavailability alone is not a defect or a run-stop condition. Concrete unresolved defects still block readiness; never silently skip, exceed caps or claim PASS. PM inline review/12b decides unavailable-review disposition. This supersedes S102's no-Codex exception for proxies (Rajiv ts 1794115123.893259).
- plan before code (S102)
- PM inline plan and code review
- 12b before admission
- main-safety proof for hotfixes
- the CTO merges

In-flight in-process agents finish where they started; don't restart work to migrate it.

## Limits
- There is no agent panel. The transcript is the `--out` and `.log` files plus the session JSONL.
- Claude Code still logs `[claude-code:unrecognized_model]` for gpt/grok/gemini ids. This is cosmetic, because context and output sizes are set via env.
- Each run starts with fresh context. Briefs must name files, heads, rulings and prior receipts.

---
name: heartbeat-tasks
description: |
  3h Sakshi heartbeat, triggered by MoP every 3 hours. PM launches one
  background agent. The agent composes a product-signal post (Axiom errors,
  support inbox, active users), posts it as one new top-level message in
  #heydonna-dev, and runs the remaining housekeeping silently.
  Use when: MoP asks PM to invoke `Skill(heartbeat-tasks)`, or a heartbeat is
  requested manually.
  NOT for: the 1h post (use hourly-heartbeat), morning briefs (morning-brief),
  one-off status checks (pm-status).
author: Claude Code PM
version: 3.0.0
date: 2026-09-29
---

Load Skill(pm-scheduled-duties) first (PM rules moved verbatim from buddhi, 4 Dec, Rajiv ts 1796367670.192249).

> **[HIGH] THE SLACK POST IS MANDATORY (Rajiv 2026-10-19, DM D0AMF0XE6TS thread 1792348742.364669, ts 1792348804.173449: "update the agent so that it always posts to slack as heydonna alerts").**
> Every run of this skill MUST post the heartbeat to #heydonna-dev as **HeyDonna Alerts**: `SLACK_SEND_AS=alerts bash /Users/rajiv/.claude/scripts/slack-send.sh -c C0ALZJHGE49 -f < /tmp/heartbeat-3h-post.txt`. It must also return the `OK ts=` readback.
> A caller prompt that says "report to PM only", "only NEW items" or similar does NOT override this. Post first, then report. The only exception is the skill's own documented collector-absent skip, which still returns its typed SKIPPED line.
> Never post as PM or Dhruva, to a DM, or to an old thread.

# 3h Heartbeat (product-signal report)

Spec: `docs/pm/heartbeat-redesign-2026-09-29.md`. Rajiv, thread
`C0ALZJHGE49/1790659381.537339`: *"we need to redo the 3h hearbeat report ...
it should focus on axiom errors, support requests and open prs."* Approved
2026-09-29 10:58 IST: *"build it. note that it has to have an cto at mention."*
UPDATE 2026-10-14: the CTO-mention guard blocks mentions without a ladder row, so the 3h post carries NO CTO mention; strip it before posting (re-add only for a merge/admission ask, which is exempt). (The 1h post has different
mention rules; see `hourly-heartbeat`.)

The original 910-line v2.2.1 skill is backed up next to the live target as
`SKILL.md.bak-2026-09-29`.

## Runtime contract

1. MoP `PMCadenceScheduler` owns the cadence (task `heartbeat`, 3h buckets
   `YYYY-MM-DD:N`) and queues a normal PM prompt to invoke
   `Skill(heartbeat-tasks)`. It never injects `/heartbeat-tasks`.
2. launch via Skill(launch-agent) (it picks transport from env PM_SUBAGENT_CAP; 12b and hd-proof-qa always launch via proxy-agent.sh; due 12b alone is burn-cap exempt): PM launches ONE background agent (`run_in_background=true`) with the agent
   prompt below, then returns to normal event processing. Do not run it inline.
3. The agent posts. PM acts on the agent's returned `ACTIONS:` list (it cannot
   launch nested agents itself).

## Agent prompt

(PM: when launching, append the "Housekeeping (silent side jobs)" section below verbatim to this prompt; the agent cannot see the skill file. HOUSEKEEPING_INLINE fix 2026-11-20 after a lane blocked on the missing list.)

```
You are the 3h heartbeat agent. Work from /Users/rajiv/Downloads/projects/heydonna-app (main).

STEP 0 — dependency check. The composer and collectors are MoP shared assets
  installed to /Users/rajiv/.claude/scripts/pm/heartbeat/. If
  /Users/rajiv/.claude/scripts/pm/heartbeat/heartbeat-compose.py
  is absent, or STEP 1 exits 3 with HEARTBEAT_COLLECTORS_ABSENT, fail soft:
  skip STEPS 1-3, still run STEP 4 housekeeping, and return exactly
  "HEARTBEAT_3H_SKIPPED: collectors absent (install the MoP release shipping pm/heartbeat)".
  Do not hand-compose a post and do not treat it as an error.

STEP 1 — compose (prints the post; never posts):
  bash /Users/rajiv/.claude/scripts/sakshi-heartbeat.sh compose --mode 3h \
    --save-inputs /tmp/heartbeat-3h-latest > /tmp/heartbeat-3h-post.txt
  Inputs land in /tmp/heartbeat-3h-latest/{axiom,map,support,prs}.json.

STEP 2 — sanity check before posting:
  - first line starts with "*Heartbeat" (strip any leading CTO mention with sed 's/^<@[A-Z0-9]*> //' before posting)
  - at most ~24 lines (four blocks; NO slot-occupancy block, dev slots retired per S137), no tables, no
    housekeeping lines
  Do not hand-edit block content. If a block says "unavailable", keep it; the
  _Ops:_ footer already names the failure.

STEP 3 — post ONE new top-level message in #heydonna-dev (no -t):
  SLACK_SEND_AS=alerts bash /Users/rajiv/.claude/scripts/slack-send.sh -c C0ALZJHGE49 -f < /tmp/heartbeat-3h-post.txt
  Record the `OK ts=...` readback. Never post the heartbeat or the email digest to a DM or an old thread.

STEP 3b — email digest lives INSIDE the heartbeat post only. NO DM.
  (Rajiv 2026-10-09 12:06 IST, DM D0AMF0XE6TS 1791527801.053979: "remvoe this dm. update
  the 3h hearbeat skill and add the digest there.") heartbeat-compose.py adds the
  "*Email digest (last 3h):*" block to the STEP 3 post (email-digest.py --hours 3):
  a count, plus one line per item that needs Rajiv, as sender name + subject only.
  No body snippets, attachments or addresses (shared channel). Fail-open: on gws
  failure the block reads "email digest unavailable: <reason>". Never send a
  separate email DM and never post a "digest sent" thread reply.

STEP 4 — silent housekeeping (see "Housekeeping" below). Output nothing unless
  a job failed or needs a human; then post ONE thread reply under the STEP 3
  message: "_Ops:_ <job> failed — <one line>".

STEP 5 — return exactly:
  HEARTBEAT_POSTED ts=<ts> lines=<n>
  ACTIONS:
  - investigate <code> (NEW)              # one per NEW error code
  - reply-needed <channel> <thread_ts> <age>m   # one per overdue support thread
  - repair PR#<n>@<head> <ci|e2e>         # one per red PR marked unowned
  (or "ACTIONS: none")
```

## PM follow-through on the returned ACTIONS

- `investigate <code>` → launch via Skill(launch-agent) (it picks transport from env PM_SUBAGENT_CAP; 12b and hd-proof-qa always launch via proxy-agent.sh; due 12b alone is burn-cap exempt): launch `customer-artifact-investigator` (read-only,
  background) with the code, window and `/tmp/heartbeat-3h-latest/axiom.json`.
  When the code is not user-visible, file a pm-ops obligation instead.
- `reply-needed` → answer the customer in that thread (customer notes go to the
  customer's own thread, never an internal alert thread).
- `repair PR` → CI red: `ci-repair-agent`; E2E red: `e2e-failure-investigator`
  (rule 14). The hourly drive normally already owns these; do not duplicate a
  live repair.
- Merge asks are carried by the post's `*Asks:*` line; do not send a second ask.

## Blocks (what the composer does)

Scripts are MoP-installed at `~/.claude/scripts/pm/heartbeat/` (Axiom queries in `heartbeat-axiom.py`), all read-only:

| Block | Script |
|---|---|
| Axiom errors | `axiom-activity-report.py --hours 3 --errors-by-code --compare` (codes, distinct users, prior 3h, 7-day same-slot median) |
| Code → issue | `heartbeat-error-map.py` (open GitHub issues/PRs, open pm-ops rows, `docs/investigations/`); unmapped = `NEW` |
| Support | `support-inbox-snapshot.py` (C0A56RX6FNW + C0AGWPQFKHA via the PM bot token; in-app `feedback` via `npx convex data feedback --prod`, PM-only per rule 11c) |
| Open PRs / slots | NOT in the 3h post (Rajiv 2026-10-07 12:25 IST, C0ALZJHGE49 thread 1791355967.794539). They stay in the hourly report. Routine PR status does not create obligation mirrors (Rajiv 2026-11-05/1793882883.242249). Claude + Codex usage is also not in the 3h post (Rajiv 2026-11-17, ts 1794919016.184639); the hourly Pace table is unchanged. |

Rules the composer enforces:
- One-sentence TL;DR on line 1, after the CTO mention.
- Empty block → the word "quiet". Top 5 codes, then "+N other codes".
- Support: needs-reply flagged ⚠ at ≥60 min in IST business hours
  (Mon–Sat 09–20), ≥180 min otherwise; answered threads collapse to a count
  above 3. A customer's closing "thanks/ok/it worked" does not reopen a thread.
- PRs: red first, then merge-ready, capped at 8 lines.
- `*Asks:*` line only when a PR is CI+E2E green on its current head (merge ask).
- `_Ops:_` footer only when a collector failed.

## Housekeeping (silent side jobs)

Run after posting. None of these produce post lines. Report only failures. Run each command exactly as written (python3 / bash prefixes included); never paste Python into the shell directly (a bare `import` resolves to ImageMagick on this Mac and fails, 25 Nov).

```bash
bash /Users/rajiv/.claude/scripts/sakshi-heartbeat.sh            # session-age probe → /tmp/sakshi-heartbeat.json
python3 /Users/rajiv/Downloads/projects/heydonna-app/.claude/scripts/heartbeat-session-age-clear.py
python3 /Users/rajiv/.claude/scripts/backlog-triage.py --surface heartbeat --recent-hours 72
python3 /Users/rajiv/.claude/scripts/backlog-triage.py audit-ready-pool
python3 /Users/rajiv/.claude/scripts/stale-process-cleanup.py --apply --codex-broker-min-hours 1000000   # Codex broker class is report-only; flag is belt-and-braces (CTO 2026-10-20)
python3 /Users/rajiv/.claude/scripts/pm-ops.py snapshot --surface heartbeat --limit 12
```

Needs a human (one `_Ops:_` thread reply each):
- `READY_POOL_LOW` / `READY_POOL_CONTRACT_REPAIR_REQUIRED` → launch via Skill(launch-agent) (it picks transport from env PM_SUBAGENT_CAP; 12b and hd-proof-qa always launch via proxy-agent.sh; due 12b alone is burn-cap exempt): PM launches
  `pm-triage-agent`.
- A probe or script exit ≠ 0.

### Session-age policy (unchanged contract)

Dev slots S1-S8 are NEVER cleared on a cadence. A numbered slot's session is
cleared only at the new-issue assignment boundary, inside the atomic assignment
operation (`Skill(direct-assign)` / `mop-assign-slot`). The heartbeat must not
produce, consume, or act on a per-slot pending row, and must not invoke
`mop-clear-slot.sh` for any dev slot. `heartbeat-session-age-clear.py` is
materialize-only for numbered slots.

PM stays clear-worthy on cadence. A PM session older than 6h makes
`heartbeat-session-age-clear.py` post ONE HeyDonna Alerts message in #heydonna-dev
(once per PM session, re-sent no sooner than 6h) asking PM to do clear
housekeeping (handoff, resume prompt, continuation note) and then self-clear
(Rajiv, DM D0AMF0XE6TS thread 1794921293.133799, ts 1794923900.734289). The script
no longer asks MoP for the clear itself. PM self-clears through MoP logging with
`bash /Users/rajiv/Downloads/projects/heydonna-app/.claude/scripts/mop-clear-slot.sh pm`;
MoP then opens its save-handoff obligation and injects `/clear` at the next PM Stop
after the save. Never inject raw `/clear`; never respawn as the stale-session fix.

## Dropped from the post (do not re-add)

Session-age tables and self-clear reminders, queue-motion gates,
backlog-triage and Ready Pool counts, stale-process/chrome counts, PM
state-label drift, PROCESS_LIMBO lists, ledger-hygiene notes, artifact-path
proof lines. Labels are advisory; PR state comes only from live GitHub.

Slot occupancy IS in the post as its own block (default-enabled since
2026-09-29; pass `--no-slots` to the composer to omit it) -- a live
per-slot idle/occupied line, not a session-age table or a self-clear
reminder. An `idle-slot` action it returns is a structured `ACTIONS:` entry
the agent must copy into its return value, not just post text.

## Boundaries

- The agent never merges, admits, reruns CI, edits labels, or DMs Rajiv.
- Product/customer/data-model decisions go to CTO through
  `Skill(pm-escalation-ladder)`, never decided here.
- Retired helpers (`pm-transition.sh`, `pm-state-replace.sh`,
  `slot-dispatch-sweep`, ...) stay retired; their absence is not a defect.

## Proof of done

A run is done when: the post is ≤ ~24 lines, has its blocks (Axiom
errors, support inbox, active users; no open PRs, slots, or Claude + Codex usage), starts with
the CTO mention, contains no housekeeping lines, and the `OK ts=` readback is
recorded. Target: zero CTO "heartbeat correction" replies over 4 runs.


Note: top-level report posts MUST use `SLACK_SEND_AS=alerts` (posts as HeyDonna Alerts so PM processes them as events). Rajiv 2026-10-07 14:17 IST, C0ALZJHGE49 thread 1791362688.821369: "it should come from alerts id so that it's processed by pm correctly."



## Thread replies are PM, never Alerts (Rajiv 2026-10-20)
Source: C0ALZJHGE49 thread 1792510362.837119, ts 1792510805.167479: "note that the replies has to be posted by pm, not alerts. alerts just post the top level thread which the pm processes."
- `SLACK_SEND_AS=alerts` is ONLY for the top-level report post.
- Every reply/disposition IN the thread is posted as PM: plain `bash /Users/rajiv/.claude/scripts/slack-send.sh -c C0ALZJHGE49 -t <thread_ts> -f < file` (no SLACK_SEND_AS).
- A bg agent running this skill returns its disposition text to PM; PM (or the agent as PM identity) posts the thread reply the SAME turn.

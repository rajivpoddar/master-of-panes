---
name: hourly-heartbeat
description: |
  1h heartbeat, triggered by MoP every hour at :13. PM launches one background
  agent that posts ONE new top-level "Hourly — HH:MM IST" message in
  #heydonna-dev (Axiom errors + open-PR status), records its ts as the current
  hourly thread, and returns an ACTIONS list that PM executes (the open-PR
  drive). Replaces the session-only "HOURLY OPEN-PR DRIVE" cron.
  Use when: MoP asks PM to invoke `Skill(hourly-heartbeat)`, or an hourly drive
  is requested manually.
  NOT for: the 3h report (heartbeat-tasks), morning brief (morning-brief).
author: Claude Code PM
version: 1.0.0
date: 2026-09-29
---

Load Skill(pm-scheduled-duties) first (PM rules moved verbatim from buddhi, 4 Dec, Rajiv ts 1796367670.192249).

> **[HIGH] THE SLACK POST IS MANDATORY (Rajiv 2026-10-19, DM D0AMF0XE6TS thread 1792348742.364669, ts 1792348804.173449: "update the agent so that it always posts to slack as heydonna alerts").**
> Every run of this skill MUST post the heartbeat to #heydonna-dev as **HeyDonna Alerts**: `SLACK_SEND_AS=alerts bash /Users/rajiv/.claude/scripts/slack-send.sh -c C0ALZJHGE49 -f < /tmp/heartbeat-1h-post.txt`. It must also return the `OK ts=` readback.
> A caller prompt that says "report to PM only", "only NEW items" or similar does NOT override this. Post first, then report. The only exception is the skill's own documented collector-absent skip, which still returns its typed SKIPPED line.
> Never post as PM or Dhruva, to a DM, or to an old thread.

# Hourly Heartbeat + Open-PR Drive

Rajiv 2026-09-29 11:02 IST, thread `C0ALZJHGE49/1790659381.537339`:
*"how do we also add a 1h heartbeat from MoP. it should just focus on axiom
errors and open pr status. the current 1h timer processing should be moved to
this skill. cto has to be mentioned for any merges or escalations. the hourly
thread should be used for any further tracking or pr's. all the pr tracking
messages are being sent to an old thread right now."*

Absorbed drive sources (all Rajiv): 09-27 23:27 "drive all pr's to merge."; 09-28
06:21 "all open pr's are checked each cycle."; 08:23 "pm has to basically take
over the pr terminal processing."; 08:34 "use the cto escalation ladder."; 08:36
"reduce the cto load as much as possible."; 08:46 "all ci failures have to
handled by pm. fix and then re-trigger ci workflow rerun directly. no need to
readmit."

## Runtime contract

1. MoP `PMCadenceScheduler` task `hourly-heartbeat` (bucket `YYYY-MM-DD:HH`,
   fires at :13 local) queues "Invoke Skill(hourly-heartbeat)".
2. PM runs STEP 1 (compose) and STEP 3 (post) itself as ONE Bash command with `run_in_background=true`
   (no agent). They are deterministic scripts; an agent adds tokens, and agent types such as `pm-ops-tooling`
   are forbidden to post to Slack (the 20:16 IST 11-13 run refused). Before STEP 3, cap every line at 2,900
   chars (Slack rejects a block over 3,000 with `invalid_blocks`; the 20:16 report bounced on a 3,141-char
   superseded-saves line):
   `awk 'length($0)>2900{print substr($0,1,2800) " … (truncated; full list in /tmp/heartbeat-1h-latest)";next}{print}'`.
   A send that returns `SLACK_SEND_FAILED ... invalid_blocks` delivered nothing: record that in the bucket claim
   (`reconcile.txt`), fix the text, and retry once into the same claim. STEP 4 ACTIONS are PM's hourly processing.
   (Changed 2026-11-13 after two manual workarounds on the 20:16 report.)
   One command does all of it: `bash ~/.claude/scripts/pm-hourly-post.sh` (Bash run_in_background:true); it prints POSTED ts=… / HOURLY_ALREADY_POSTED / HOURLY_POST_UNCERTAIN.
   The wrapper claims the bucket BEFORE composing and passes `--sample-usage-claim <claim>`; that is the only path that runs the
   quota sampler (`usage-snapshot.py`). A posted/uncertain bucket returns before any quota call, and a bare `compose --mode 1h`
   (saved-input render, agent-prompt STEP 1 below) never samples: it reads the cache only, so burn shows UNKNOWN (deny) once the
   last sample is over 7200 s old. The wrapper releases its claim only while it is still empty (no Slack send started).
   The same claimed hourly adds one `*Claude RSS:*` line (PM pane 0:0.0 claude RSS, plus px-* claude processes over 1.5GB).
   When PM RSS is at least 2.0GB (`MOP_PM_RSS_EXIT_BYTES` overrides), that claimed run arms the existing PM-only
   `POST /exit-pending` (pm_only, not with_devs) at most once per 6h and says so on the line. The arm is conditional at the
   MoP server (`condition: pm_rss`): any existing owner state (a pending exit episode, a refused-exit terminal, a pending clear
   or clear handoff, a held maintenance request) answers 409 `owner_state_preserved` and changes nothing. At the threshold
   crossing it posts ONE HeyDonna Alerts message in #heydonna-dev asking PM to do restart housekeeping (handoff, resume
   prompt, continuation note) and then restart (Rajiv, DM D0AMF0XE6TS thread 1794921293.133799, ts 1794923900.734289). The
   message follows the crossing, not the arm outcome (armed, uncertain, already pending or preserved each post the same
   single message, whose text says which), under the same 6h throttle; MoP unreachable posts nothing and retries next hour.
   The daily 04:00 IST restart is retired; this is the PM restart trigger.
   If the process snapshot cannot be read the line says `px over 1.5GB: unavailable`, never `none`. A bare compose is a
   dry-run and does not arm or post. `MOP_PM_RSS_EXIT_ARM=0` disables the arm. MoP unreachable fails open and does not gate
   PM input.
3. The confirmed sender receipt handed to `hourly-thread-ts` requests processing
   through MoP's existing PM relay, keyed by the exact parent ts. PM consumes
   `Skill(hourly-report-processing)`, including Step 3, as well as `ACTIONS:`.
   Reconcile an existing processing owner/receipt before launching anything;
   the heartbeat agent's return must not cause duplicate inspection or sends.
4. The old session-only cron (`:13`, thread `1790531842.023499`) is retired.
   Delete it with CronDelete if it is still armed; do not re-arm it after a clear.

## Agent prompt

```
You are the hourly heartbeat agent. Work from /Users/rajiv/Downloads/projects/heydonna-app (main).

STEP 0 — dependency check: the composer/collectors are MoP shared assets installed
  to /Users/rajiv/.claude/scripts/pm/heartbeat/. If
  /Users/rajiv/.claude/scripts/pm/heartbeat/heartbeat-compose.py is absent, or STEP 1
  exits 3 with HEARTBEAT_COLLECTORS_ABSENT, post nothing and return "HOURLY_SKIPPED:
  collectors absent (install the MoP release shipping pm/heartbeat)" with an empty
  ACTIONS list.

STEP 1 — compose (prints; never posts). Record the report bucket at compose time:
  date +%Y-%m-%d:%H > /tmp/heartbeat-1h-bucket
  bash /Users/rajiv/.claude/scripts/sakshi-heartbeat.sh compose --mode 1h \
    --save-inputs /tmp/heartbeat-1h-latest > /tmp/heartbeat-1h-post.txt
  If PM passed ladder-approved escalations, add one `--escalation "<text>"` each.

STEP 1b — Training is not part of the hourly report or TL;DR. It has its own
  thread (1794326745.821609) and Skill(training-run-processing) (Rajiv C0ALZJHGE49
  thread 1794325620.830029, ts 1794326704.859239).

STEP 2 — check: first line is "*Hourly — HH:MM IST*", or starts with
  "<@U0BNFGX2UAX> " ONLY when an "*Asks:*" line (merge/admission/escalation)
  exists. Keep blocks compact, no tables. Do not hand-edit blocks.
  - After Slots, verify the report-only "*Agents:*" line (Rajiv 2026-10-23,
    C0ALZJHGE49 thread 1792770386.754829, ts 1792770807.935489: "fix the report
    to count the subagents correctly"). Count what the PM pane lists: DIRECT
    subagents (spawnDepth 1, not nested) of the session chain since the CURRENT PM
    claude process started (only transcripts written in the last 3h; completed agents only if their final write was within 60m, the pane's retention; inactive = unended, idle 60m-3h; older assumed dropped by TaskStop//clear), INCLUDING sessions before a /clear (a
    /clear starts a new JSONL but the pane keeps its agents), excluding prior
    processes and agents whose meta says finished (result already delivered). Classify each: running = transcript written in the last 60m and not
    ended; completed = last record is a final assistant end_turn (it still sits
    in the pane until PM TaskStops it); inactive = not ended, no write ≥60m.
    Print "*Agents:* N listed · R running · C completed · I inactive — PM stops
    C+I in Step 3c", with up to 4 completed/inactive descriptions then "+N more".
    Never print "none inactive" while completed agents are listed. No PM pane
    session found → "unavailable". This composer never stops agents.
  - Verify "*Decisions pending on Rajiv:*" with ONE blank spacer line before it
    (after Agents). Read-only pm-ops ledger: open decision-kind / Rajiv-owned
    rows updated within 7 days, at most 6 target/phrase/age/held-by-Rajiv-or-via-CTO
    lines plus "+N more"; older rows appear only as "+N stale (ledger triage)".
    Show "None." when no recent rows, "unavailable" on a read failure.
  Sources: Rajiv C0ALZJHGE49 thread 1792637124.844719, ts 1792637256.052779;
  DM D0AMF0XE6TS thread 1792637361.212159, ts 1792638231.158209.

  - "*Remote boxes:*" line (Rajiv 2026-11-02, C0ALZJHGE49 thread 1793619957.716719, ts 1793620021.219069: "Add a blank line before remote boxes"): it goes after Slots, preceded by ONE blank line. If the composer doesn't emit it, add it from `timeout 60 ~/.claude/scripts/remote-test-box.sh list`, using the same blank line.

STEP 3 — post ONE NEW TOP-LEVEL message (no -t):
  In one shell, claim the bucket once and persist the sender receipt before interpreting it:
  ```bash
  BUCKET=$(cat /tmp/heartbeat-1h-bucket)
  CLAIM="$HOME/.claude/hourly-heartbeat-posts/$BUCKET"
  mkdir -p "$HOME/.claude/hourly-heartbeat-posts"
  if ! mkdir "$CLAIM"; then
    printf 'HOURLY_POST_UNCERTAIN bucket=%s; reconcile existing claim before any retry\n' "$BUCKET" >&2
    exit 1
  fi
  if SLACK_SEND_AS=alerts bash /Users/rajiv/.claude/scripts/slack-send.sh -c C0ALZJHGE49 -f < /tmp/heartbeat-1h-post.txt > "$CLAIM/receipt" 2> "$CLAIM/errors"; then :; else SEND_RC=$?; fi
  RECEIPT=$(<"$CLAIM/receipt")
  VALID_COUNT=$(grep -Ec '^OK ts=[0-9]+\.[0-9]+ channel=C0ALZJHGE49$' "$CLAIM/receipt" || true)
  if [ "$VALID_COUNT" -ne 1 ]; then
    printf 'HOURLY_POST_UNCERTAIN bucket=%s; reconcile Alerts delivery before retry (sender_rc=%s)\n' "$BUCKET" "${SEND_RC:-0}" >&2
    exit 1
  fi
  TS=$(sed -n 's/^OK ts=\([0-9][0-9]*\.[0-9][0-9]*\) channel=C0ALZJHGE49$/\1/p' "$CLAIM/receipt")
  /Users/rajiv/.claude/scripts/hourly-thread-ts --set "$TS" --bucket "$BUCKET" --receipt "$RECEIPT"
  ```
  If no unique valid receipt is persisted, delivery is UNKNOWN: do not resend; reconcile
  the Alerts parent in Slack first and record its receipt, or establish that no delivery
  occurred before a deliberate retry. Never remove a claim after timeout or later reply
  failure. The scheduled parent uses `SLACK_SEND_AS=alerts`; existing automated per-PR,
  tracked-features and issue-lifecycle reports attach as Alerts reports. PM-authored
  dispositions reply in the thread with the ordinary PM sender, never the Alerts identity.
  This records the thread from the readback `OK ts=<ts>` AND clears this bucket's report debt.
  MoP opens a pm-ops `hourly_report_due` obligation per bucket when it injects this
  skill (Rajiv D0AMF0XE6TS ts 1793784122.949659: "hourly report should never be
  missed"). Only --set with the compose bucket and the successful post receipt
  resolves it; exit 3 means the post was recorded but the debt was NOT resolved.

STEP 4 — build ACTIONS from /tmp/heartbeat-1h-latest/prs.json (live GitHub; re-read
  a head with `gh pr view <n> --json headRefOid` right before listing it):
  - red on current head, CI      → "ci-repair PR#<n>@<head40> run=<id>"
  - red on current head, E2E     → "e2e-investigate PR#<n>@<head40> run=<id>"
  - not admitted, owner PM, next "PM 12b review" / "12b done -> admit"
                                 → "review-admit PR#<n>@<head40>"   (12b, then pm-admit-ci.sh)
  - next "rework-queued (no slot)" (12b BLOCK on this head or a pm-rework-queued
    row) → no review-admit; assign the queued rework to a free slot
  - next "merge-ask-pending" (CI-exempt, merge ask already with PR Merges) → no action
  - next "CI-exempt -> merge ask" → CI-exempt exact-head merge ask, never review-admit
  - head moved since admission   → "review-admit PR#<n>@<head40>"
  - CI+E2E green                 → already in the post's merge ask; no action
  - capture terminal (green/red) → "capture PR#<n> <green|red> run=<id>"
  - no movement ≥ 60 min with no armed wait (LIMBO) → "limbo PR#<n>@<head40> <why>"
  - Codex wait comes ONLY from live review threads on the current head, never the
    `pm-blocked:codex` label: a wait = ≥1 unresolved thread by the Codex bot
    (`chatgpt-codex-connector` / login matching /codex/i) with a P0/P1 badge
    (state "held (codex P1 xN)").
    - only isOutdated such threads → no wait; state notes
      "codex P1 outdated — owner confirm" (owner confirms fixed, then resolve)
    - `pm-blocked:codex` label but 0 live threads → the snapshot's
      "stale pm-blocked:codex label PR#<n>@<head40>" ACTION: remove the label
      (`gh pr edit <n> --remove-label pm-blocked:codex`); never report it as waiting.
  Copy every `actions` entry from prs.json into ACTIONS verbatim.
  Run ids: `gh run list --commit <head40> --json databaseId,name,conclusion`.
  Also check main's latest CI/E2E: a red main → "ci-repair main run=<id>".
  NEW error codes in /tmp/heartbeat-1h-latest/map.json → "investigate <code>".

STEP 5 — return exactly:
  HOURLY_POSTED ts=<ts> prs=<N>/<N> checked
  ACTIONS:
  - ...            (or "ACTIONS: none")
```

## Mandatory: same-turn `hourly-report-processing` (incl. slot checkout review)

[HIGH] Rajiv 2026-10-14, C0ALZJHGE49 thread 1791945910.806879, ts 1791946284.802109: *"are slot checkouts being reviewed on this alert? S1, S3 and S4 are in interrupted state. S5 and S8 are idle"*, then ts 1791946355.104529: *"why was it missed? is there a gap in the workflow?"* The gap: this skill's agent only composes and posts the report. PM read the agent's summary as "done" and never ran `Skill(hourly-report-processing)` on the posted report, so Step 3 (the all-slot checkout review) never ran.

Rule: the receipt-bound `cadence-hourly-processing-<ts>` PM handoff consumes this exact report through `Skill(hourly-report-processing)`, including the read-only all-slot Step 3 inspection and PM-owned direction. On `HOURLY_POSTED ts=…`, reconcile that handoff and any already-running/completed inspection first; never launch a second inspector or replay an issued/UNKNOWN direction. If the handoff failed or is uncertain, retain its evidence and report the processing blocker; do not blindly repeat it. The heartbeat agent's ACTIONS summary does not certify processing, and a launched inspector does not certify delivered steering. PM's reply must carry each current lane's evidence, tailored direction, native communication disposition and next checkpoint; the existing +5m CTO verification checks it. Normal agent limits apply, with no short-proxy exception. No new completion gate blocks customer recovery or product merges.

Numbered dev slots S1–S4 are retired (S137): assign new issues through the hd-* proxy conveyor with the full persisted packet. The old `mop-assign-slot.py --task-file` rule (S2/S6/S7 null-task incident, 2026-10-14) is historical only.

## PM follow-through (the open-PR drive)

PM owns all CI/E2E/capture terminals, on PRs and on main (rule 14):

- `ci-repair` → `ci-repair-agent` (test/config/infra) or a free slot (product).
  After a pushed fix, apply the applicable exact-head review and fresh admission for the new head; do not rerun jobs from the prior commit (same-head S60 infrastructure/flake reruns only).
- `e2e-investigate` → one `e2e-failure-investigator`. Proven flake →
  `gh run rerun <id> --failed`; otherwise a slot does repro + rework, then a
  direct rerun on the new head.
- `capture` green → strict-replay pair via `pm-admit-ci.sh`; red → bg agent or slot.
- `review-admit` → PM 12b review (`pm-admission-reviewer`), then
  `~/.claude/scripts/ci/pm-admit-ci.sh <PR>`.
- A merge → `Skill(cleanup-pr)`.
- `investigate <code>` → `customer-artifact-investigator` (read-only, background).
- Anything needing a decision → `Skill(pm-escalation-ladder)`; only a `cto` /
  `reserved_direct` result is sent to CTO.

## Where PR tracking goes (the hourly thread)

Every PR tracking reply — admission/merge asks, PR status, CI/E2E/capture
follow-ups, terminal-alert receipts that are not already threaded under their
own alert — goes to the CURRENT hourly thread:

```bash
TS=$(/Users/rajiv/.claude/scripts/hourly-thread-ts) && \
  bash /Users/rajiv/.claude/scripts/slack-send.sh -c C0ALZJHGE49 -t "$TS" -f < /tmp/msg.txt
```

`hourly-thread-ts` exits 1 when no thread is recorded or the record is older than
150 min; then post top-level instead and say so. Never reply to the retired
thread `1790531842.023499`. Capture/CI alert receipts still reply in the alert's
own thread (rule 14); the hourly thread carries the summary.

## CTO mention rules (hourly)

Mention `<@U0BNFGX2UAX>` ONLY when the post carries a merge ask, an exact-head
admission ask, or a ladder-approved escalation. The composer does this: the
mention is prefixed to line 1 only when an `*Asks:*` line exists. Batch asks
into that one line (one entry per PR with its exact head). Never mention CTO
for status, acks or "noted". (The 3h heartbeat always mentions CTO; that is a
different rule.)

## Boundaries

- The agent never merges, admits, reruns, edits labels, or DMs Rajiv. PM acts.
- PR state comes only from live GitHub on the current `headRefOid`, never from
  pm-ops rows or pm-state labels.
- Scripts (MoP-installed, read-only) in `~/.claude/scripts/pm/heartbeat/`: `heartbeat-compose.py`,
  `heartbeat-axiom.py --hours 1 --errors-by-code --compare` / `--active-users`,
  `heartbeat-error-map.py`, `pr-open-snapshot.py`, plus MoP `/slots` (read-only GET).


Note: top-level report posts MUST use `SLACK_SEND_AS=alerts` (posts as HeyDonna Alerts so PM processes them as events). Rajiv 2026-10-07 14:17 IST, C0ALZJHGE49 thread 1791362688.821369: "it should come from alerts id so that it's processed by pm correctly."



## Thread replies are PM, never Alerts (Rajiv 2026-10-20)
Source: C0ALZJHGE49 thread 1792510362.837119, ts 1792510805.167479: "note that the replies has to be posted by pm, not alerts. alerts just post the top level thread which the pm processes."
- `SLACK_SEND_AS=alerts` is ONLY for the top-level report post.
- Every reply/disposition IN the thread is posted as PM: plain `bash /Users/rajiv/.claude/scripts/slack-send.sh -c C0ALZJHGE49 -t <thread_ts> -f < file` (no SLACK_SEND_AS).
- A bg agent running this skill returns its disposition text to PM; PM (or the agent as PM identity) posts the thread reply the SAME turn.

## Unblockable now (Rajiv 2026-10-25, C0ALZJHGE49 thread 1792910728.369929, ts 1792910836.320109)
Rajiv: "why are highlighting stale MoP labels in hourly review? we need to unblock the dependencies, not fix the labels."

Since 2026-10-27 (Rajiv C0ALZJHGE49 thread 1793116023.781399, ts 1793118979.539329) tracked features and issue lifecycle are NOT in the top-level body: after the Alerts Hourly parent posts, slack-send.sh runs `pr-status-report.py`, `tracked-features-report.py` and `issue-lifecycle-report.py` (all in `~/.claude/scripts/pm/heartbeat/`, `--thread <ts>`; no `--thread` = dry-run print), giving THREE replies. The lifecycle reply carries the section formerly composed as `*Unblockable now / issue lifecycle:*` (Rajiv DM D0AMF0XE6TS thread 1793084931.341779, ts 1793086564.280889). The deterministic `issue-lifecycle.py` collector reports unowned in-review/in-progress issues, done-but-open / merged-Closes-but-open issues, resolved dependency blocks (including the existing backlog check), and open parents of Part of / Refs merges since its last successful run. It renders counts plus ten items and upserts ALL findings as issue-keyed `orphaned_issue` obligations. GitHub/MoP remain read-only; only the existing pm-ops CLI writes obligations. An unavailable source is reported as unavailable, not zero.

PM invokes `hourly-report-processing` on the posted thread and dispositions every open `orphaned_issue`, including overflow: re-queue through `ready-pool-contract-repair` using the exact next unchecked AC, close with evidence, unblock after live verification, or park with a reason/owner/wake. Never invent ACs or hand-roll a Ready Pool contract. Copy the composer's orphaned_issue ACTIONS entry into the return packet; this section does not replace PR or slot processing.

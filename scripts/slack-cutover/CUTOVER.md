# CTO → Mac / Pushya → Superproofer (PM + CTO operator checklist)

Do not run the switch until PM confirms. The old Superproofer listener is the only
consumer of its existing queue until then. Do not post test messages to Slack.

| Role | Slack identity | Listener | Destination |
|---|---|---|---|
| Abhijit CTO | existing `U0BNFGX2UAX` and existing CTO token pair/DM | Mac `com.heydonna.cto-tmux-bridge` | dedicated `cto-agy` window, immutable pane ID |
| Pushya | distinct Slack bot/user ID from `SLACK_PUSHYA_USER_ID` | Superproofer `com.heydonna.browser-owner-bridge` | existing Social Media Codex Desktop chat `01a11e3d-d8bb-73c1-8593-8ff56019d842` |
| Dhurva PM | existing `U0ALEAYCAUT`, unchanged | Mac `com.heydonna.slack-bridge` | existing PM pane, no hook changes |

`Pushya` in MoP `/slots` is the unrelated numbered dev slot 6. Do not use it.
CTO subscriptions must include `app_mention` and `message.im`. In channels where
its Slack app is a member, `message.channels`/`message.groups` supply additional
visible events. Join the missing target channels if broad coverage is required;
Socket Mode cannot receive private-channel events the app is not entitled to see.
Pushya needs a separate Slack app (do not rename/reuse CTO or PM) with Socket Mode,
`connections:write`, `app_mention`, `message.im`, `message.channels` and, for the
private ingress channels it joins, `message.groups`; add the corresponding history
and postback/readback scopes. Invite it to `C0C7U35LBKR` and other intended channels.
The owner provisions a mode-0600 `~/.config/heydonna/browser-owner-bridge.env` on
Superproofer with `SLACK_PUSHYA_BOT_TOKEN`, `SLACK_PUSHYA_APP_TOKEN`,
`SLACK_PUSHYA_USER_ID`, and `PUSHYA_CODEX_THREAD_ID` (existing chat above). Never
send credentials in Slack or copy them into these packages. Only copy the verified
Pushya *user ID* to the Mac for the PM growth-author check.

## 1. Prepare and validate, with no listeners changed

**Mac** (commands in `/bin/bash`; none changes existing MoP or PM panes):

```bash
set -euo pipefail
umask 077
D="$HOME/.claude/state/pushya-cutover-20261201"
B="$HOME/Downloads/projects/tmux-slack-bridge"
AGY=$(command -v agy) || { printf 'Install the Antigravity CLI before cutover.\n' >&2; exit 1; }
test -x "$AGY"
AGY_HOME="$HOME/.local/share/heydonna-cto-agy"
install -d -m 700 "$AGY_HOME"
test ! -e "$AGY_HOME/AGENTS.md"
install -m 600 "$D/CTO-AGENTS.md.pending" "$AGY_HOME/AGENTS.md"
cmp "$D/CTO-AGENTS.md.pending" "$AGY_HOME/AGENTS.md"
! tmux list-windows -t '=0' -F '#{window_name}' | grep -Fx 'cto-agy' || exit 1
CTO_PANE=$(tmux new-window -P -F '#{pane_id}' -d -t '=0:' -n cto-agy -c "$AGY_HOME" /bin/bash -c 'exec "$1"' _ "$AGY")
test ! -e "$HOME/.config/heydonna/cto-tmux-pane.env"
CTO_SESSION=$(tmux display-message -t "$CTO_PANE" -p '#{session_id}')
printf "CTO_TMUX_PANE='%s'\nCTO_TMUX_SESSION='%s'\n" "$CTO_PANE" "$CTO_SESSION" > "$HOME/.config/heydonna/cto-tmux-pane.env"
tmux display-message -t "$CTO_PANE" -p '#{session_id} #{pane_id} #{window_name} #{pane_current_command}'
for f in policy.ts role-bridge.ts; do test ! -e "$B/$f"; install -m 600 "$D/$f" "$B/$f"; cmp "$D/$f" "$B/$f"; done
bash "$D/launch-role-bridge.sh" cto --check
```

Verify the CTO pane displays the authenticated agy UI and has actually loaded the
CTO role from `AGENTS.md`. If its native startup doesn't discover the draft, load
it explicitly into the same pane before bootstrapping the listener. Confirm the
pane's runtime name is `agy`. Never point the receiver at a login shell. Choose a
new immutable pane ID and update `cto-tmux-pane.env` if the original pane dies.

**Superproofer** (SSH in and use `/bin/bash`):

```bash
set -euo pipefail
D="$HOME/.codex/cutover-20261201"
B="$HOME/projects/tmux-slack-bridge"
for f in policy.ts role-bridge.ts; do test ! -e "$B/$f"; install -m 600 "$D/$f" "$B/$f"; cmp "$D/$f" "$B/$f"; done
bash "$D/launch-role-bridge.sh" browser-owner --check
```

In the Desktop UI confirm the destination chat still owns its native browser.
Reconcile old queue/ack/claims/receipts in `~/.claude/state/cto-bridge`; finish or
explicitly assign each pending wake and preserve `attempted`/UNKNOWN keys. Do not
import old queue files or replay accepted/uncertain actions. The two legacy
relay fallback automations were already PAUSED; keep them paused. Snapshot the
old queue, role and plist, then pause CTO DMs/Decisions residency automations in
Desktop after their turns finish (preserve schedules for rollback). Keep the
browser residency and growth automations, but review the next publish window:
`donna-daily-social-digest` (including Kamaria) and `heydonna-linkedin-prospecting-3h`
currently reference the CTO helper. Back up their automation files and use the
Desktop editor to switch only the Slack postback command/identity to Pushya;
leave prompts' growth policy, schedules, states and effect keys intact. Check the
Reddit/browser monitors for indirect calls. If a workflow cannot use verified
Pushya postback yet, hold its sends, not its read-only checks. In Pushya's
separately authorized future posting turns, use:

```bash
set -a; source "$HOME/.config/heydonna/browser-owner-bridge.env"; set +a
python3 "$HOME/.codex/cutover-20261201/pushya-slack-rest.py.pending" \
  --channel "$SOURCE_CHANNEL" --thread-ts "$SOURCE_THREAD_TS" --text-file "$PAYLOAD_FILE"
```

On Mac, prepare the single new growth report author so PM still receives those
reports without broadening any channel or author allowlist:

```bash
D="$HOME/.claude/state/pushya-cutover-20261201"
python3 "$D/prepare-pm-growth-author.py" "$VERIFIED_PUSHYA_USER_ID"
diff -u "$D/slack-bridge.ts.before" "$D/slack-bridge.ts.pending"
```

## 2. Switch after PM confirmation

Confirm the old active role SHA matches `AGENTS.md.before` and the Mac's existing
bridge SHA matches `slack-bridge.ts.before`. Run the original PM outbox normally;
there is no PM pane pause, input gate, or hook change. After the last old turn
ends, first stop the old Socket Mode consumer on Superproofer so the same CTO app
token cannot split events across two hosts. Do not delete anything.

```bash
# Superproofer
set -euo pipefail
D="$HOME/.codex/cutover-20261201"
G="gui/$(id -u)"
cmp "$D/AGENTS.md.before" "$HOME/.codex/AGENTS.md"
launchctl disable "$G/com.heydonna.cto-bridge"
launchctl bootout "$G/com.heydonna.cto-bridge"
! launchctl print "$G/com.heydonna.cto-bridge" >/dev/null 2>&1 || exit 1
install -m 600 "$D/Pushya-AGENTS.md.pending" "$HOME/.codex/AGENTS.md"
cmp "$D/Pushya-AGENTS.md.pending" "$HOME/.codex/AGENTS.md"
# Verify the resident Codex Desktop owner has loaded the new role before starting ingress.
```

```bash
# Mac — restore CTO intake before starting growth intake
set -euo pipefail
D="$HOME/.claude/state/pushya-cutover-20261201"
G="gui/$(id -u)"
B="$HOME/Downloads/projects/tmux-slack-bridge"
A="$HOME/Library/LaunchAgents"
test ! -e "$A/com.heydonna.cto-tmux-bridge.plist"
install -m 600 "$D/com.heydonna.cto-tmux-bridge.plist.pending" "$A/com.heydonna.cto-tmux-bridge.plist"
launchctl enable "$G/com.heydonna.cto-tmux-bridge"
launchctl bootstrap "$G" "$A/com.heydonna.cto-tmux-bridge.plist"
cmp "$D/slack-bridge.ts.before" "$B/slack-bridge.ts"
install -m 644 "$D/slack-bridge.ts.pending" "$B/slack-bridge.ts"
launchctl kickstart -k "$G/com.heydonna.slack-bridge"
launchctl print "$G/com.heydonna.cto-tmux-bridge" | grep -E 'state =|pid ='
```

```bash
# Superproofer — distinct app and native browser-owner thread
set -euo pipefail
D="$HOME/.codex/cutover-20261201"
G="gui/$(id -u)"
A="$HOME/Library/LaunchAgents"
test ! -e "$A/com.heydonna.browser-owner-bridge.plist"
install -m 600 "$D/com.heydonna.browser-owner-bridge.plist.pending" "$A/com.heydonna.browser-owner-bridge.plist"
launchctl enable "$G/com.heydonna.browser-owner-bridge"
launchctl bootstrap "$G" "$A/com.heydonna.browser-owner-bridge.plist"
launchctl print "$G/com.heydonna.browser-owner-bridge" | grep -E 'state =|pid ='
```

Verify connected identities in `~/Library/Logs/<label>.log`. Follow the next
naturally occurring CTO mention to the agy transcript (tmux submission alone is
not an agy receipt), the next non-CTO growth event to a Codex `queued` receipt and
Desktop consumption, and the next established PM event to its unchanged pane.
Check for cross-role duplicates. Attachments are referenced by original Slack file
ID; the bridge does not copy their bytes between hosts. If a receipt is missing
or uncertain, reconcile that exact source tuple once; do not blindly resend.

## 3. Rollback

Stop both new listeners before the legacy consumer starts. Keep their spool files
under `~/.claude/state/slack-role-bridge/`, the dedicated pane and all native
browser state. These commands assume both new labels reached bootstrap; omit the
`bootout` for a label that never loaded. Reconcile outstanding sends before any
resume. When restoring an automation use the backed-up prompt in Desktop without
resetting its schedule, owner or delivery history.

```bash
# Mac
set -euo pipefail
D="$HOME/.claude/state/pushya-cutover-20261201"
G="gui/$(id -u)"
B="$HOME/Downloads/projects/tmux-slack-bridge"
launchctl disable "$G/com.heydonna.cto-tmux-bridge"
launchctl bootout "$G/com.heydonna.cto-tmux-bridge"
cmp "$D/slack-bridge.ts.pending" "$B/slack-bridge.ts"
install -m 644 "$D/slack-bridge.ts.before" "$B/slack-bridge.ts"
cmp "$D/slack-bridge.ts.before" "$B/slack-bridge.ts"
launchctl kickstart -k "$G/com.heydonna.slack-bridge"
```

```bash
# Superproofer
set -euo pipefail
D="$HOME/.codex/cutover-20261201"
G="gui/$(id -u)"
launchctl disable "$G/com.heydonna.browser-owner-bridge"
launchctl bootout "$G/com.heydonna.browser-owner-bridge"
cmp "$D/Pushya-AGENTS.md.pending" "$HOME/.codex/AGENTS.md"
install -m 644 "$D/AGENTS.md.before" "$HOME/.codex/AGENTS.md"
cmp "$D/AGENTS.md.before" "$HOME/.codex/AGENTS.md"
cmp "$D/com.heydonna.cto-bridge.plist.before" "$HOME/Library/LaunchAgents/com.heydonna.cto-bridge.plist"
# Restore the old Desktop automation prompts/residency and verify Abhijit has loaded.
launchctl enable "$G/com.heydonna.cto-bridge"
launchctl bootstrap "$G" "$HOME/Library/LaunchAgents/com.heydonna.cto-bridge.plist"
launchctl print "$G/com.heydonna.cto-bridge" | grep -E 'state =|pid ='
```

The new code is an operator package, not a MoP server or shared-assets change.
An install-release activation by itself neither loads the role files nor starts
these bridges. Treat any separately approved MoP activation as a distinct change:
re-read live `current`, drift, `MOP_DB_PATH`, slots and release ancestry first.

# CTO → Mac / Pushya → Superproofer

**Do not execute the switch until PM confirms it.** Review both managed-pane branches and the exact-head proof packet first. This replaces the standalone Mac CTO bridge: **do not install `com.heydonna.cto-tmux-bridge.plist.pending`, run `launch-role-bridge.sh cto`, or patch `slack-bridge.ts` with the old growth-author generator.** No test posts to Slack.

| Role | Slack identity | Intake | Destination |
|---|---|---|---|
| CTO | Existing `U0BNFGX2UAX` | Dedicated CTO Socket Mode connection in the Mac bridge, plus explicit mentions visible to the PM bridge | MoP `/cto/send` → pinned pane `0:0.1` |
| Pushya | Distinct verified `SLACK_PUSHYA_USER_ID` | Superproofer `com.heydonna.browser-owner-bridge` | Existing Social Media Codex Desktop chat `01a11e3d-d8bb-73c1-8593-8ff56019d842` |
| PM | Existing `U0ALEAYCAUT` | Existing Mac `com.heydonna.slack-bridge` PM connection and outbox | Existing PM pane; no hook, input, pause, or gating change |

The former Slot 6 alias is retired. No numbered dev slot is used. CTO still needs `app_mention`, `message.im`, and membership in intended channels. For visibility beyond these subscriptions, grant the documented `message.channels` / `message.groups` subscriptions only for intended channels. A Slack app cannot see a private channel it has not joined.

## 1. Prepare without switching listeners

- [ ] Record the approved MoP and bridge SHAs; confirm live source/launchd drift, release ancestry and the pinned `MOP_DB_PATH`. Record the old versions for rollback. Keep the PM outbox active and retain the bridge DB; if the bridge source will run from a new checkout, point `DB_PATH` to the same existing absolute DB path. Do not copy or deploy checkout DB files.
- [ ] Confirm `agy` is installed, the CTO app token pair still matches the existing CTO user and Slack `B…` bot ID, and the separate Pushya app/token pair exists. Store CTO credentials and `SLACK_CTO_BOT_ID` in protected bridge environment config, with `BRIDGE_CTO_ENABLED=1` only at the switch. Set `SLACK_PUSHYA_USER_ID` to the verified Pushya `U…` ID on Mac. Keep PM’s tokens, channels, tmux target and config intact.
- [ ] On Superproofer, provision the distinct Pushya app with Socket Mode (`connections:write`, `app_mention`, `message.im`, and the appropriate channel/history scopes). Invite it to `C0C7U35LBKR` and other intended channels. Its mode-0600 `~/.config/heydonna/browser-owner-bridge.env` holds `SLACK_PUSHYA_BOT_TOKEN`, `SLACK_PUSHYA_APP_TOKEN`, `SLACK_PUSHYA_USER_ID`, `PUSHYA_CODEX_THREAD_ID`. Only the verified user ID goes to the Mac PM growth-author config.
- [ ] Confirm the Desktop destination chat still owns its native browser. Prepare only the **browser-owner** packaging from the prior cutover bundle (`launch-role-bridge.sh browser-owner --check`). Reconcile old queue/ACK/claims/receipts in `~/.claude/state/cto-bridge`: finish or explicitly assign pending wakes, preserve attempted/UNKNOWN keys, do not import or blindly replay. Keep both legacy relay fallback automations paused. Snapshot the old role, plist and schedules.
- [ ] Prepare the CTO workspace on Mac from the approved MoP checkout. This writes only dedicated workspace artifacts, not live MoP, tmux, PM or global agy config. The installer splits `cto-agent-body.md` (plus the recall and Sprinto notes) into numbered always-on rule files `.agents/rules/mop-cto-NN.md` (each far below agy's 24,000-byte per-file truncation, each carrying a `<!-- mop-cto-persona part N/M -->` marker) and writes `bin/sprinto-query`. There is no `agents/` persona and no `CTO-AGENTS.md.pending` left to install. Installer-owned files (launcher, relay, `hooks.json`, rule parts) are replaced atomically on rerun; the role file `AGENTS.md` and the hook token are never replaced. The installer also links the `recall` skill into `.agents/skills/recall` and, when `AGENTS.md` already exists, appends the marked `--no-index` recall block once (run it again after `AGENTS.md` is installed, or paste `.mop/recall-section.md`). Native agy does not read this workspace unless the launcher passes `--add-dir` (next section). Do not symlink the rules or `hooks.json` into `~/.gemini/config`: those paths load for every agy session.

```bash
# Mac; from the approved MoP checkout, after prior review.
set -euo pipefail
umask 077
CTO_WORKSPACE="$HOME/.local/share/heydonna-cto-agy"
install -d -m 700 "$CTO_WORKSPACE"
CTO_WORKSPACE=$(cd "$CTO_WORKSPACE" && pwd -P)
python3 -I scripts/slack-cutover/install-cto-agy.py "$CTO_WORKSPACE"
```

## 2. Switch only after PM confirmation

1. Use the existing pane `0:0.1` for CTO, with cwd `/Users/rajiv/Downloads/projects/heydonna-app` (the same checkout as PM `0:0.0`). The pane runs plain `agy` (no `--agent`: an agent file without `tools:` has no shell tool) with `--dangerously-skip-permissions` and `--add-dir` of the dedicated workspace. That is how this pane alone loads `.agents/rules/mop-cto-NN.md` and `.agents/hooks.json`. The launcher removes only symlinks it previously published into `~/.gemini/config` (`hooks.json` and `rules/mop-cto-NN.md`); a different file stays, and it drops only a legacy `agents/heydonna-cto` link it created earlier. A published hook that returns `{}` denies `run_command` for every agy, so the hook must not stay global. The `PreToolUse` hook (matcher `run_command`) denies a missing, blank, or non-string command, recursive remove, `git reset --hard`, `git restore`, `git clean -f` and `git push --force`/`-f`, and allows everything else (including `gh pr merge`). `--dangerously-skip-permissions` does not skip that hook. It acts only in the pinned pane. Hooks and the hook token stay under `~/.local/share/heydonna-cto-agy`, outside the app repo. PM stays at `0:0.0`; the tail pane has moved to window 4. Confirm pane 1 is available for CTO before respawning it. Set `remain-on-exit` only on the CTO pane. Write tmux's `%…` pane ID, `$…` session ID, `AGY_HOME` and `AGY_BIN` to `~/.config/heydonna/cto-tmux-pane.env` (0600) **before** the respawn, so the launcher can refuse any other pane. The launcher then writes `.mop/launcher-context` (pane id, its pid, `AGY_HOME`) and only then execs agy. Recovery respawns the same launcher, which rebinds that context before agy starts. The hook returns before reading a prompt or the hook token unless `TMUX_PANE` is that pinned id and the context matches. Keep `AGY_HOME` outside the PM checkout. Set `MOP_PORT` in the launcher environment only if it is not 3100. Do not install a second Mac CTO listener.

```bash
# Mac; CTO_WORKSPACE from preparation, after confirming 0:0.1 is the CTO pane.
set -euo pipefail
umask 077
APP_CWD="$HOME/Downloads/projects/heydonna-app"
AGY_BIN=$(command -v agy)
PANE_ENV="$HOME/.config/heydonna/cto-tmux-pane.env"
test -x "$AGY_BIN"
test -d "$APP_CWD"
test ! -e "$PANE_ENV"
install -d -m 700 "$(dirname "$PANE_ENV")"
CTO_PANE=$(tmux display-message -t '0:0.1' -p '#{pane_id}')
[[ "$CTO_PANE" =~ ^%[0-9]+$ ]]
[[ $(tmux display-message -t "$CTO_PANE" -p '#{session_name}:#{window_index}.#{pane_index}') == '0:0.1' ]]
CTO_SESSION=$(tmux display-message -t "$CTO_PANE" -p '#{session_id}')
printf "CTO_TMUX_PANE='%s'\nCTO_TMUX_SESSION='%s'\nAGY_HOME='%s'\nAGY_BIN='%s'\nMOP_PORT='%s'\n" "$CTO_PANE" "$CTO_SESSION" "$CTO_WORKSPACE" "$AGY_BIN" "${MOP_PORT:-3100}" > "$PANE_ENV"
chmod 600 "$PANE_ENV"
tmux set-option -p -t "$CTO_PANE" remain-on-exit on
tmux respawn-pane -k -t "$CTO_PANE" -c "$APP_CWD" /usr/bin/env "AGY_BIN=$AGY_BIN" "MOP_PORT=${MOP_PORT:-3100}" /bin/bash "$CTO_WORKSPACE/.mop/launch-cto-agy.sh"
```

2. Trust the app checkout if agy asks. Confirm authentication, the persona is loaded in full (ask the pane to quote each `mop-cto-persona part N/M` marker), and `/hooks` shows `mop-cto-lifecycle` (`PreInvocation`, `PostInvocation`, `Stop`, `PreToolUse`) from the workspace `.agents/hooks.json` loaded by `--add-dir`, not from a `~/.gemini/config/hooks.json` symlink. An ordinary agy started outside this workspace loads no `mop-cto` rule. Sprinto is not an MCP server: the persona calls `bin/sprinto-query`. Activate the approved MoP artifacts via the existing operator release flow; verify served revision, preserved DB pin, and `/cto/health` reporting the expected immutable pane, cwd of the app checkout, and `command: agy`. If the pane is removed rather than dead, MoP does not guess a replacement. A retained dead pane recovers in place with `--continue` under the CTO-only budget. The launcher adds no agent flag.
3. After the last old CTO turn, stop the Superproofer `com.heydonna.cto-bridge` Socket Mode consumer and verify it is stopped **before** starting the Mac CTO connection on the same token. Pause old CTO DM/decision residency automations after their turns finish. Keep the PM pane accepting input throughout. Switch the Mac bridge to the approved revision and enable its CTO socket; preserve the existing PM connection configuration and upstream catch-up. Verify the startup revision/source attestation and `CTO Slack socket connected` before enabling Pushya.
4. On Superproofer, install the prepared Pushya role and verify its Desktop chat owns the browser. In `donna-daily-social-digest` (including Kamaria), `heydonna-linkedin-prospecting-3h`, and any Reddit/browser monitors using the CTO helper, switch only the Slack postback identity/command to Pushya. Preserve schedules, growth policy and effect keys. Hold unverified **sends**, not read-only checks. Start only `com.heydonna.browser-owner-bridge`; keep rollback copies.
5. Verify naturally occurring events (not test posts): an explicit CTO mention, including a PM-authored mention, lands **only** in CTO; the CTO socket receives a real CTO DM; a general broadcast never reaches CTO; a Pushya growth post and an ordinary PM event still reach PM. For the first CTO delivery, verify digest-matched `/cto/send-status` is `accepted` and a matching `cto_hook` reported the turn; `tmux` submission alone is not proof. Confirm `Stop` records `fullyIdle` and the next pending CTO row drains. Confirm Pushya’s independent Desktop `queued` receipt and native consumption. Check no duplicate routes.

## 3. Rollback

- Disable the new CTO socket and Pushya listener before returning the old CTO app consumer to Superproofer. Restore the old Mac bridge runtime/config and PM settings without replaying mailbox events. Keep MoP/bridge DBs (`cto_deliveries` and MoP custody), the dedicated pane, and Pushya’s spool and browser state. The bridge startup attestation must match the rollback version.
- Remove only the config links this cutover created. From the CTO workspace, `launch-cto-agy.sh --rollback-links` trashes `~/.gemini/config/hooks.json`, `~/.gemini/config/rules/mop-cto-NN.md` and any legacy `~/.gemini/config/agents/heydonna-cto` only when those paths are symlinks to this workspace. A regular file, a different symlink, any other agent, and the workspace itself stay in place.

```bash
/bin/bash "$CTO_WORKSPACE/.mop/launch-cto-agy.sh" --rollback-links
```
- Restore the prior role and Desktop automation configuration, preserving state and schedules. Only then start the old named Superproofer CTO listener. A removed pane may need an operator to provision a new immutable ID at `0:0.1`; never retarget to a login shell or the PM pane `0:0.0`.
- Reconcile the exact source tuple before any manual recovery. Retry only proven zero-effect rows using the same key. `started`, `ambiguous`, digest mismatch and missing custody are not delivery and are not authority to replay. Read the original event in Slack if a row cannot be proven delivered.

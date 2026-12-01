# CTO agy branch proof — 2026-12-01

Branch `wip/cto-agy-pane-20261201` in both repos. Bridge head: [`4f469ce88a04292e7a2e122dc839023e29e1f56c`](https://github.com/rajivpoddar/tmux-slack-bridge/commit/4f469ce88a04292e7a2e122dc839023e29e1f56c). Implementation and proof were run by Claude Code (gpt-6.2-sol). This evidence is for branch review, not cutover approval.

| Scope | Evidence |
|---|---|
| Dedicated pane | The pin includes the immutable tmux pane and session, the dedicated window and directory, and the process generation. Real isolated tmux test retained a dead pane and booted a replacement under the same pane ID with a new PID. The PM identity verifier is unchanged. |
| Health | `checkAll()` invokes a separate CTO checker. Fake-agy frames cover idle, long reviews, redraw and frozen turns; dead recovery, foreign process refusal, and failed launches counting toward the independent budget. No Claude JSONL inputs. |
| Hooks and acceptance | Native agy 1.5.21 strictly validated the installed workspace hook definitions. A fake-agy launcher exercised PreInvocation/PostInvocation/Stop over loopback, with process binding and fail-open behavior when MoP is down. Route fixtures require post-submit matching hook evidence, observe `active_turn_state`, and refuse to replay an unverified write. |
| Slack custody | Explicit mentions, PM→CTO, CTO-only DMs, no self-loop or broadcasts, digest-matched reconciliation, busy retry after SQLite reopen, no PM reply-context/cursor movement, and Pushya growth author config. No live Slack requests or posts were needed for the fixtures. |
| Slot 6 | The retired label and rule replace the old alias; numbered APIs refuse retired assignment and reject the CTO ID. Two changed heartbeat fixtures pass. |

## Commands and results

**MoP, Node 24.22.1:** **102 pass, 0 fail**.

```bash
node --import tsx --test test/agy-adapter.test.ts test/cto-pane.test.ts \
  test/cto-routes.test.ts test/cto-health.test.ts test/cto-hook-install.test.ts \
  test/cto-slack-route.test.ts test/composer-recovery.test.ts test/eight-slot-runtime.test.ts \
  test/decommissioned-slots.test.ts test/jsonl-activity.test.ts test/responsiveness.test.ts \
  test/pm-delivery-contract.test.ts test/hooks-config.test.ts
node_modules/.bin/tsc --noEmit
bash -n scripts/slack-cutover/launch-cto-agy.sh
```

**Heartbeat:** Both changed cases pass (`pytest`, two selected tests). The whole touched heartbeat file returned 94 pass / 5 fail on both the branch and base `7191023bee4222d1d5b7d4f42136fd23c53f6252`, with the same failed tests: `test_support_paginates_and_keeps_partial_results`, `test_red_is_unowned_only_without_slot_mop_or_pm_wait`, `test_ops_footer_only_on_failure`, `test_active_users_excludes_cohort_and_domain_independently`, and `test_compose_1h_includes_active_users_block_under_line_budget`. None exercises the cutover changes.

```bash
pytest scripts/pm/tests/test_heartbeat_redesign.py::test_slot_block_shows_unprovisioned_s7_s8_without_idle_actions \
  scripts/pm/tests/test_heartbeat_redesign.py::test_slot_block_omits_free_decommissioned_slots_above_active_max \
  -q -p no:cacheprovider
pytest scripts/pm/tests/test_heartbeat_redesign.py -q -p no:cacheprovider # candidate and base
```

**Bridge, Node 22.13.1** (matches existing `better-sqlite3` ABI): **89 pass, 0 fail**.

```bash
node node_modules/vitest/vitest.mjs run cto-intake.test.ts pm-delivery.test.ts \
  slack-bridge-pm-delivery.test.ts slack-bridge.test.ts broadcast-mention.test.ts
```

**agy:** `python3 -I scripts/slack-cutover/install-cto-agy.py "$scratch"` and `agy plugin validate "$fixture_plugin" --strict` passed, with generated hooks copied into the isolated validator fixture. An unauthenticated scratch `/hooks` probe did not run live lifecycle hooks. Confirm role/trust, real agy `/hooks` discovery, a native turn receipt, and natural Slack delivery on the authorized cutover canary, not by activating this branch early. No full MoP suite, CI dispatch, staging, activation, or main push was performed.

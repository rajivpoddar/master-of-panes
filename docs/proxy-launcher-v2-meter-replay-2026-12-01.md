# Proxy launcher V2 meter replay — 2026-12-01

**No activation.** The isolated live-meter preview ran at 09:17 UTC on `9102f56de7a15bbc6f2b14d6105848bd36879a96`. No account switch, install, restart, timer, inference, queue launch or override was performed. Active MoP release remained `5a41b7e82fb03ce2f3914dd01a1b48e74e6a3ec0`; `/slots` returned HTTP 200. The replay used scratch-only lane-rate estimates, no Sarvam seed and no Kimi price.

| Cohort | Strict CLI preview | Routing-only preview |
| --- | --- | --- |
| 20 archived intents | 13 admits (11 Claude, 2 Spark), 5 review holds, 2 unsupported resume dry-runs | 18 admits (16 Claude, 2 Spark), 2 queues |
| 84 exact prior Phase C queue IDs, current state | 28 admits (25 Claude, 3 Spark), 1 queue, 1 review hold, 54 not executable | 29 admits (26 Claude, 3 Spark), 1 queue; the same 54 not previewed |
| 84 currently open queue rows | 28 admits (25 Claude, 3 Spark), 2 unsupported resume dry-runs, 54 not executable | 30 admits (27 Claude, 3 Spark); the same 54 not previewed |

The 54 non-executable rows in each queue cohort comprised 27 with no command, 26 with unreadable briefs and one duplicate. Queue CLI results are previews, not claims that a live row is eligible. Twenty-nine open rows still had a PM park hold. Routing-only previews do not imply review or resume proof.

| Pool | Readout | Distinct policy rejections: archive / prior queue / current queue |
| --- | --- | ---: |
| Codex | Weekly effective 0.7778 vs 0.7233 pp/h; over pace, not waiting for 5h | 2 / 1 / 0 |
| Claude team | Current 5h effective 12.6232 vs 15.1592 pp/h; headroom on current pin. Read-only alternate lookup also found a valid replacement. | 0 / 0 / 0 |
| OpenCode | Monthly was tightest: 0.1956 vs 0.1272 pp/h | 9 / 2 / 1 |
| Grok | The installed weekly probe could not parse the usage panel. `grok usage` on the installed build also did not expose the plan reading. No numeric Grok admission was claimed. | 0 / 0 / 0 |
| Sarvam | `sarvam_credit_seed_unset`; Kimi K3 has no admission under the per-token rule | 0 / 0 / 0 |
| Ultra / PM | No fresh 5h rows; no PM in-process offers | 0 / 0 / 0 |
| Spark | Live dashboard 10 active, 0 queued, 11.13 decode tok/s/request; two live proxy processes. Sample age at replay end 4.39s. Preview used the existing proxy limit of 10, not a proposed canary guard. | 0 / 0 / 0 |

Rejections count only reached routes and may overlap. Refresh exit `1` means partial meter availability, not a replay error. All replay artifacts were written to a new private directory; the raw queue data is not committed.

**Checks:** MoP `dist` build, `git diff --check`, changed Python/Bash syntax and Sarvam asset digest passed. Focused tests are supplied but not run in this lane. PM can run these on the pushed WIP branch, from the MoP repo root:

```bash
PYTHONDONTWRITEBYTECODE=1 pytest -q -p no:cacheprovider \
  scripts/pm/tests/test_proxy_launcher_v2_meter_rules.py \
  scripts/pm/tests/test_proxy_launcher_v2.py \
  scripts/pm/tests/test_proxy_launcher_v2_worker.py \
  scripts/pm/shared-assets/claude/scripts/cost/tests/test_sarvam_usage.py
```

Re-run the read-only replay with `python3 -IB scripts/pm/tests/replay_proxy_v2_phase_c.py --prior-results /path/to/prior/replay-results.json`. Keep the Grok paid canary held until a valid weekly observation can be read, and leave Sarvam unseeded until PM sets the initial credit reading.

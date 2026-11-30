"""Unit tests for the 3h/1h heartbeat redesign scripts (pure functions only)."""

import importlib.util
import json
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1] / "shared-assets/claude/scripts/pm/heartbeat"


def _load(name: str, base: Path = HERE):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), base / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


axiom = _load("heartbeat-axiom")
errmap = _load("heartbeat-error-map")
support = _load("support-inbox-snapshot")
prsnap = _load("pr-open-snapshot")
compose = _load("heartbeat-compose")

NOW = datetime(2026, 9, 29, 5, 30, tzinfo=timezone.utc)  # 11:00 IST


@pytest.mark.parametrize("with_threads", [True, False])
def test_hourly_never_renders_legacy_pr_fixture_cache(tmp_path, monkeypatch, with_threads):
    # The incident contaminated both the raw budget cache and the composer's
    # independent last-good fallback. A low quota on cutover must not serve either.
    cache = tmp_path / "collector"
    cache.mkdir()
    number, sha = 7, "a" * 40
    legacy = "pr-open-snapshot" if with_threads else "pr-open-snapshot-no-threads"
    prsnap.gh_budget.store(legacy, [{"number": number, "headRefOid": sha}])
    (cache / "prs.json").write_text(json.dumps({"at": time.time(), "value": [
        {"number": number, "head": sha[:7], "state": "unknown: PR details unavailable", "owner": "", "next": ""},
    ]}))
    live = [{"number": 123, "head": "bcdef01", "state": "CI+E2E green", "owner": "PM", "next": "review"}]
    monkeypatch.setattr(prsnap, "_fetch_open_prs_live", lambda _with_threads: live)

    def collect():
        return compose.parallel_collect({"prs": lambda: prsnap.fetch_open_prs(with_threads)}, cache_dir=cache)[0]["prs"]

    monkeypatch.setenv("GH_BUDGET_REMAINING", "1")
    assert compose.pr_block(collect())[0] == ["*Open PRs:* unavailable"]
    monkeypatch.setenv("GH_BUDGET_REMAINING", "1000")
    lines = compose.pr_block(collect())[0]
    assert any("#123 bcdef01" in line for line in lines)
    assert not any("#7 aaaaaaa" in line for line in lines)


# --- axiom ---------------------------------------------------------------


def test_build_error_code_report_top_rest_and_deltas():
    codes = [{"code": f"c{i}", "events": i, "users": 1} for i in range(1, 8)]
    r = axiom.build_error_code_report(codes, {"events": 28, "users": 4}, {"events": 20}, [{"events": n} for n in (5, 30, 10, 12, 8, 40, 11)])
    assert [c["code"] for c in r["top"]] == ["c7", "c6", "c5", "c4", "c3"]
    assert r["other_codes"] == 2 and r["other_events"] == 3
    assert r["delta_vs_prior"] == 8
    assert r["same_slot_median_events"] == 11
    assert r["delta_vs_median"] == 17


def test_cli_reports_failure_before_query_without_leaking_secrets(monkeypatch, capsys):
    def fail():
        raise RuntimeError("Axiom query token not found in environment or AXIOM_ENV_FILE")
    monkeypatch.setattr(axiom, "load_token", fail)
    monkeypatch.setattr(sys, "argv", ["heartbeat-axiom", "--hours", "1", "--active-users"])
    assert axiom.cli() == 1
    assert "token not found" in json.loads(capsys.readouterr().out)["ops_error"]
    monkeypatch.setattr(axiom, "main", lambda: (_ for _ in ()).throw(ValueError("secret-value")))
    assert axiom.cli() == 1
    error = json.loads(capsys.readouterr().out)["ops_error"]
    assert "ValueError" in error and "secret-value" not in error


def test_active_users_430_is_unavailable_with_at_most_two_queries(monkeypatch, capsys):
    from urllib.error import HTTPError
    import io
    calls = []
    def fail(request, timeout):
        calls.append(request)
        raise HTTPError(request.full_url, 430, "unavailable", {}, io.BytesIO(b""))
    monkeypatch.setattr(axiom, "urlopen", fail)
    monkeypatch.setattr(axiom, "load_token", lambda: "token")
    monkeypatch.setattr(sys, "argv", ["heartbeat-axiom", "--hours", "1", "--active-users"])
    axiom.AXIOM_QUERY_FAILED.clear()
    try:
        assert axiom.main() == 1
        result = json.loads(capsys.readouterr().out)
        assert len(calls) <= 2 and "UNAVAILABLE" in result["ops_error"] and "430" in result["ops_error"]
        assert "count" not in result
    finally:
        axiom.AXIOM_QUERY_FAILED.clear()


def test_axiom_430_stops_error_comparison_fanout(monkeypatch, capsys):
    from urllib.error import HTTPError
    import io

    calls = []
    def fail(request, timeout):
        calls.append(request)
        raise HTTPError(request.full_url, 430, "unavailable", {}, io.BytesIO(b""))

    monkeypatch.setattr(axiom, "urlopen", fail)
    monkeypatch.setattr(axiom, "load_token", lambda: "token")
    monkeypatch.setattr(sys, "argv", ["heartbeat-axiom", "--hours", "1", "--errors-by-code", "--compare"])
    axiom.AXIOM_QUERY_FAILED.clear()
    try:
        assert axiom.main() == 1
        output = capsys.readouterr()
        assert len(calls) == 1
        assert "430" in json.loads(output.out)["ops_error"]
        assert "UNAVAILABLE" in output.err
    finally:
        axiom.AXIOM_QUERY_FAILED.clear()


def test_compare_windows_prior_and_same_slot():
    start = datetime(2026, 9, 29, 2, 30, tzinfo=timezone.utc)
    w = axiom.compare_windows(start, NOW)
    assert w["prior"] == (datetime(2026, 9, 28, 23, 30, tzinfo=timezone.utc), start)
    assert len(w["same_slot"]) == 7
    assert w["same_slot"][0][1] == datetime(2026, 9, 28, 5, 30, tzinfo=timezone.utc)


def test_median_even_and_empty():
    assert axiom.median([1, 3, 2, 4]) == 2.5
    assert axiom.median([]) is None


# --- error map -----------------------------------------------------------


def test_classify_mapping_new_when_nothing_matches():
    assert errmap.classify_mapping("x_failed", [], [], [])["status"] == "NEW"


def test_classify_mapping_orders_refs():
    m = errmap.classify_mapping(
        "x", [{"number": 8401, "is_pr": False}], [{"id": 7, "pr": 8402, "issue": None}], ["/a/docs/investigations/r.md"]
    )
    assert m["status"] == "mapped"
    assert m["refs"] == ["#8401 (issue)", "obl 7 PR#8402", "r.md"]


def test_search_pm_ops_only_open_rows(tmp_path):
    db = tmp_path / "pm-ops.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE obligations (id INTEGER PRIMARY KEY, status TEXT, target_id TEXT, pr INTEGER, issue INTEGER,"
        " title TEXT, required_action TEXT, blocker TEXT, evidence_json TEXT)"
    )
    conn.execute("INSERT INTO obligations VALUES (1,'open','','',NULL,'sync_save_failed spike','','','{}')")
    conn.execute("INSERT INTO obligations VALUES (2,'resolved','','',NULL,'sync_save_failed old','','','{}')")
    conn.commit()
    conn.close()
    assert [r["id"] for r in errmap.search_pm_ops("sync_save_failed", db)] == [1]


# --- support -------------------------------------------------------------

CUST = "UCUSTOMER1"


def _m(user, ts, text="hello", bot=None):
    d = {"user": user, "ts": f"{ts}.000000", "text": text}
    if bot:
        d["bot_id"] = bot
    return d


def test_customer_last_is_needs_reply():
    t = support.classify_thread([_m(CUST, 1000, "audio won't load"), _m("U0ALEAYCAUT", 1100, bot="B1"), _m(CUST, 1200, "still broken")], 1200 + 95 * 60)
    assert t["state"] == "needs_reply" and t["age_min"] == 95


def test_team_last_is_answered_and_pm_bot_counts_as_team():
    t = support.classify_thread([_m(CUST, 1000), _m("U0ALEAYCAUT", 1100, "Fixed in #8405", bot="B1")], 2000)
    assert t["state"] == "answered" and t["answered_by"] == "PM" and t["links"] == [8405]


def test_customer_thanks_does_not_reopen():
    t = support.classify_thread([_m(CUST, 1000), _m("UEQTTB97A", 1100, "done"), _m(CUST, 1200, "It worked!")], 2000)
    assert t["state"] == "answered"


def test_bot_and_team_roots_are_excluded_but_abi_root_is_support():
    assert support.classify_thread([_m("UALERT", 1000, bot="B9")], 2000) is None
    assert support.classify_thread([_m("U0BNFGX2UAX", 1000)], 2000) is None
    assert support.classify_thread([_m("U09L1CTGP9T", 1000, "roster q")], 2000)["state"] == "needs_reply"


def test_threshold_business_hours():
    assert support.needs_reply_threshold_minutes(NOW) == 60  # Tue 11:00 IST
    assert support.needs_reply_threshold_minutes(datetime(2026, 9, 28, 20, 0, tzinfo=timezone.utc)) == 180


def test_select_items_keeps_open_old_threads():
    rows = [{"state": "answered", "last_activity": 10}, {"state": "needs_reply", "last_activity": 10}, {"state": "answered", "last_activity": 500}]
    assert len(support.select_items(rows, 100)) == 2


def test_old_open_thread_outside_lookback_is_carried_forward_until_answered(tmp_path):
    # Root older than the 24h lookback: not in this run's history, but open last run.
    old = support.classify_thread([_m(CUST, 1000, "export broken")], 1000 + 30 * 3600)
    fetched = []

    def fetch(ts):
        fetched.append(ts)
        return old

    threads, _ = support.carry_forward([], ["1000.000000"], fetch)
    assert fetched == ["1000.000000"] and threads[0]["state"] == "needs_reply"
    assert support.select_items(threads, 1000 + 27 * 3600) == [dict(threads[0], overdue=True)]
    path = tmp_path / "open.json"
    support.save_open_state({"C1": support.open_roots(threads)}, path)
    assert support.load_open_state(path) == {"C1": {"1000.000000": 0.0}}  # legacy list format still loads
    # Once answered it drops out of the persisted open set.
    answered = support.classify_thread([_m(CUST, 1000), _m("UEQTTB97A", 1100, "done")], 2000)
    answered_threads, _ = support.carry_forward([], ["1000.000000"], lambda ts: answered)
    assert support.open_roots(answered_threads) == []
    # Already-fetched roots are not refetched.
    fetched.clear()
    support.carry_forward([old], ["1000.000000"], fetch)
    assert fetched == []


def test_support_deadline_and_failure_are_visible(monkeypatch):
    monkeypatch.setattr(support, "DEADLINE", support.time.monotonic() - 1)
    with pytest.raises(TimeoutError, match="deadline"):
        support.remaining_budget()
    # Fixed-text failure shape (CTO REVISE of 6c135e49: no raw error text reaches Slack).
    lines, status = compose.support_block({"failures": ["slack: fetch failed (timeout)"], "slack": [], "in_app": []}, "3h")
    assert "UNAVAILABLE" in lines[0] and "fetch failed (timeout)" in lines[0]
    assert status == "support unavailable"


def test_support_paginates_and_keeps_partial_results(monkeypatch):
    calls = []
    def get(token, method, params):
        calls.append(dict(params))
        if params.get('cursor'):
            raise TimeoutError('timed out')
        return {'messages': [_m(CUST, 1000)], 'response_metadata': {'next_cursor': 'next'}}
    monkeypatch.setattr(support, 'slack_get', get)
    with pytest.raises(support.PartialChannel) as error:
        support.fetch_channel('token', 'C0A56RX6FNW', 0, 1300)
    assert len(error.value.threads) == 1 and calls[1]['cursor'] == 'next'
    lines, summary = compose.support_block({'failures': [str(error.value)], 'slack': error.value.threads}, '3h')
    assert 'PARTIAL' in lines[0] and 'partial' in summary


def test_fetch_channel_skips_replies_for_internal_roots(monkeypatch):
    calls = []
    roots = [dict(_m("U0BNFGX2UAX", 1000), reply_count=3),
             dict(_m(CUST, 1100), reply_count=1)]

    def get(token, method, params):
        calls.append((method, params))
        if method == "conversations.history":
            return {"messages": roots}
        return {"messages": [roots[1], _m("UEQTTB97A", 1200, "done")]}

    monkeypatch.setattr(support, "slack_get", get)
    result = support.fetch_channel("token", "C0A56RX6FNW", 0, 1300)
    assert len(result) == 1 and result[0]["state"] == "answered"
    assert [p["ts"] for method, p in calls if method == "conversations.replies"] == ["1100.000000"]


def test_feedback_rows_window_and_link():
    rows = [
        {"_id": "a", "createdAt": 5000, "type": "bug", "title": "blank page, see #8405", "status": "new"},
        {"_id": "b", "createdAt": 10, "type": "bug", "title": "old", "status": "new"},
        {"_id": "c", "createdAt": 6000, "type": "feature", "title": "x", "status": "new"},
    ]
    out = support.classify_feedback_rows(rows, 1000)
    assert [(r["id"], r["state"]) for r in out] == [("a", "linked"), ("c", "needs_triage")]


# --- PR snapshot ---------------------------------------------------------

HEAD = "a" * 40


def _pr(checks, labels=(), draft=False, number=8400, ready=False):
    return {"number": number, "headRefOid": HEAD, "isDraft": draft, "title": "t",
            "labels": [{"name": x} for x in labels], "statusCheckRollup": checks,
            "ci_reconciliation": ({"pr": str(number), "head_sha": HEAD,
                                   "status": "resolved", "resolution": "merge_ready"} if ready else None)}


def _c(name, conclusion, status="COMPLETED", workflow="CI"):
    return {"name": name, "conclusion": conclusion, "status": status, "workflowName": workflow}


def test_duplicate_skipped_placeholder_does_not_hide_success():
    s = prsnap.summarize_checks([_c("e2e", "SKIPPED"), _c("e2e", "SUCCESS"), _c("test", "SUCCESS")])
    assert s["green"] == ["e2e", "test"] and not s["red"]


def test_green_gates_with_exact_head_readiness_is_merge_ask():
    r = prsnap.classify_pr(_pr([_c("test", "SUCCESS"), _c("e2e", "SUCCESS")], [f"ci-head:{HEAD}"], ready=True))
    assert r["state"] == "CI+E2E green" and r["next"] == "CTO merge ask" and r["owner"] == "PM"


def test_no_merge_ask_for_open_slot_lane_or_unadmitted_head():
    r = prsnap.classify_pr(_pr([_c("test", "SUCCESS"), _c("e2e", "SUCCESS")], ["slot:4"]))
    assert r["next"] != "CTO merge ask" and r["owner"] == "S4"
    r = prsnap.classify_pr(_pr([_c("test", "SUCCESS"), _c("e2e", "SUCCESS")]))
    assert r["next"] != "CTO merge ask"


def test_exemption_placeholder_plus_skipped_real_ci_is_not_green():
    ex = "CI Exemption (control-plane-only stable check)"
    checks = [_c("test", "SUCCESS", workflow=ex), _c("test", "SKIPPED"),
              _c("e2e", "SUCCESS", workflow=ex), _c("e2e", "SKIPPED", workflow="E2E Smoke Tests")]
    r = prsnap.classify_pr(_pr(checks, [f"ci-head:{HEAD}"]))
    assert r["state"] != "CI+E2E green" and r["next"] != "CTO merge ask"


def test_admitted_head_with_stale_slot_label_is_pm_owned():
    r = prsnap.classify_pr(_pr([_c("e2e", None, "IN_PROGRESS")], ["slot:1", f"ci-head:{HEAD}"]))
    assert r["owner"] == "PM" and r["state"] == "CI running"


def test_red_unowned_routes_to_repair():
    r = prsnap.classify_pr(_pr([_c("test", "FAILURE"), _c("e2e", "SKIPPED")]))
    assert r["state"] == "red: test, unowned" and r["next"] == "ci-repair-agent"
    r = prsnap.classify_pr(_pr([_c("e2e", "FAILURE")], ["slot:2"]))
    assert r["next"] == "e2e-failure-investigator"
    assert "unowned" not in r["state"]


def test_red_is_unowned_only_without_slot_mop_or_pm_wait():
    """Rajiv 2026-10-02 thread 1790937915.525459: a red PR a slot or a PM wait
    (CI, review, capture) already owns is not unowned."""
    assert prsnap.red_is_unowned(slot_label=False, mop_owned=False, pm_wait=False)
    assert not prsnap.red_is_unowned(slot_label=True, mop_owned=False, pm_wait=False)
    assert not prsnap.red_is_unowned(slot_label=False, mop_owned=True, pm_wait=False)
    assert not prsnap.red_is_unowned(slot_label=False, mop_owned=False, pm_wait=True)
    # Admitted red PR with a slot:N label used to be forced to owner PM, then unowned.
    admitted = _pr([_c("e2e", "FAILURE")], ["slot:2", f"ci-head:{HEAD}"])
    assert "unowned" not in prsnap.classify_pr(admitted)["state"]
    # MoP slot owner.
    red = _pr([_c("test", "FAILURE")])
    assert "unowned" not in prsnap.classify_pr(red, mop_owned_prs={red["number"]})["state"]
    # CI wait: a required gate is still running beside the red one.
    running = _pr([_c("test", "FAILURE"), _c("e2e", None, "IN_PROGRESS")])
    assert "unowned" not in prsnap.classify_pr(running)["state"]
    # Review wait: head-bound 12b block.
    review = _pr([_c("e2e", "FAILURE")])
    review["comments"] = [{"body": f"PM_OPUS_REVIEW: BLOCK {HEAD[:7]}"}]
    assert "unowned" not in prsnap.classify_pr(review)["state"]
    # Capture wait whose suppress_until already lapsed, owner still names capture.
    row = {"owner": "pm-wait-8716-then-recapture", "suppress_until": None}
    wait = prsnap.pm_wait_from_row(row)
    assert wait == {"owner": "pm-wait-8716-then-recapture", "until": None}
    assert prsnap.pm_wait_from_row({"owner": "PM", "suppress_until": None}) is None
    assert prsnap.pm_wait_from_row({"owner": "pm-x", "suppress_until": None}) is None
    owned = prsnap.classify_pr(_pr([_c("e2e", "FAILURE")], number=8689), claims={8689: wait})
    assert owned["state"] == "red: e2e"
    assert owned["owner"] == "owner: pm-wait-8716-then-recapture"
    assert "unowned" not in prsnap.format_line(owned)


def test_pm_obligation_claim_counts_as_owned():
    from datetime import timedelta
    now = datetime.now(timezone.utc)
    iso = lambda d: d.isoformat().replace("+00:00", "Z")
    live = prsnap.active_claim({"owner": "pm-capture-8629", "suppress_until": iso(now + timedelta(minutes=30))}, now)
    assert live and live["owner"] == "pm-capture-8629"
    assert prsnap.active_claim({"owner": "pm-x", "suppress_until": iso(now - timedelta(minutes=1))}, now) is None
    assert prsnap.active_claim({"owner": "", "suppress_until": iso(now + timedelta(minutes=30))}, now) is None
    assert prsnap.active_claim({"owner": "pm-x", "suppress_until": None}, now) is None
    pr = _pr([_c("test", "FAILURE")], number=8629)
    r = prsnap.classify_pr(pr, claims={8629: live})
    assert r["state"] == "red: test"
    assert r["owner"].startswith("owner: pm-capture-8629 (until ")
    assert "unowned" not in prsnap.format_line(r)
    assert "unowned" in prsnap.classify_pr(pr, claims={1: live})["state"]
    r = prsnap.classify_pr(_pr([_c("test", "SUCCESS")], number=8629), claims={8629: live})
    assert r["owner"].startswith("owner: pm-capture-8629")


def test_running_on_admitted_head():
    r = prsnap.classify_pr(_pr([_c("typescript", None, "IN_PROGRESS")], [f"ci-head:{HEAD}"]))
    assert r["state"] == "CI running" and r["admitted"]


def test_stale_admission_label_is_not_admitted():
    r = prsnap.classify_pr(_pr([_c("test", "SKIPPED")], [f"ci-head:{'b' * 40}"]))
    assert r["state"] == "stale admission" and not r["admitted"]


def test_advisory_pm_state_label_is_ignored():
    r = prsnap.classify_pr(_pr([_c("test", "SUCCESS"), _c("e2e", "SUCCESS")], ["pm-state:qa-passed-awaiting-ci"]))
    assert r["state"] == "CI+E2E green"


def test_pm_blocked_green_admitted_head_never_gets_merge_ask():
    r = prsnap.classify_pr(_pr([_c("test", "SUCCESS"), _c("e2e", "SUCCESS")],
                               [f"ci-head:{HEAD}", "pm-blocked:product"]))
    assert r["next"] != "CTO merge ask" and r["state"].startswith("held (product)")


def _thread(author="chatgpt-codex-connector", body="![P1 Badge] bug", resolved=False, outdated=False):
    return {"author": author, "body": body, "isResolved": resolved, "isOutdated": outdated}


def test_stale_codex_label_with_zero_live_threads_is_not_a_wait_and_emits_action():
    pr = _pr([_c("test", "SUCCESS"), _c("e2e", "SUCCESS")], [f"ci-head:{HEAD}", "pm-blocked:codex"], ready=True)
    pr["reviewThreads"] = [_thread(resolved=True), _thread(author="rajiv", body="P1 nit")]
    r = prsnap.classify_pr(pr)
    assert "codex" not in r["state"] and "codex" not in r["next"]
    assert r["next"] == "CTO merge ask"
    assert r["actions"] == [
        f"stale pm-blocked:codex label PR#8400@{HEAD} (0 live Codex P0/P1 threads) -> remove label",
        f"PR#8400@{HEAD} -> CTO merge ask; reconcile existing owner/ask custody first",
    ]


def test_unresolved_codex_p1_thread_is_a_wait_even_without_label():
    pr = _pr([_c("test", "SUCCESS"), _c("e2e", "SUCCESS")], [f"ci-head:{HEAD}"])
    pr["reviewThreads"] = [_thread()]
    r = prsnap.classify_pr(pr)
    assert r["state"].startswith("held (codex P1 x1)") and r["next"] != "CTO merge ask"
    assert r["actions"] == []


def test_outdated_codex_p1_is_owner_confirm_not_wait_and_p2_ignored():
    pr = _pr([_c("test", "SUCCESS"), _c("e2e", "SUCCESS")], [f"ci-head:{HEAD}"], ready=True)
    pr["reviewThreads"] = [_thread(outdated=True), _thread(body="![P2 Badge] style")]
    r = prsnap.classify_pr(pr)
    assert "codex P1 outdated x1 — owner confirm" in r["state"] and r["next"] == "CTO merge ask"


def test_thread_fetch_failure_falls_back_to_label_hold():
    r = prsnap.classify_pr(_pr([_c("test", "SUCCESS")], ["pm-blocked:codex"]))
    assert r["state"].startswith("held (codex)") and r["actions"] == []


def test_advisory_check_red_does_not_block_merge_ask():
    checks = [_c("test", "SUCCESS"), _c("e2e", "SUCCESS"),
              _c("core-large-file-correctness", "FAILURE", workflow="E2E Large File Correctness")]
    r = prsnap.classify_pr(_pr(checks, [f"ci-head:{HEAD}"], ready=True))
    assert r["next"] == "CTO merge ask"
    assert r["state"].startswith("CI+E2E green") and "advisory red: core-large-file-correctness" in r["state"]
    pend = [_c("test", "SUCCESS"), _c("e2e", "SUCCESS"), _c("core-large-file-correctness", None, "IN_PROGRESS")]
    assert prsnap.classify_pr(_pr(pend, [f"ci-head:{HEAD}"], ready=True))["next"] == "CTO merge ask"


# --- composer ------------------------------------------------------------

AXIOM = {"events": 14, "users": 6, "prior_events": 9, "same_slot_median_events": 11,
         "top": [{"code": "sync_save_failed", "events": 6, "users": 3}, {"code": "export_docx_error", "events": 4, "users": 1}],
         "other_codes": 3, "other_events": 4}
MAP = {"sync_save_failed": {"status": "mapped", "refs": ["#8401 (issue)"]}, "export_docx_error": {"status": "NEW", "refs": []}}
PRS = [
    {"number": 8425, "head": "4c15294", "state": "CI+E2E green", "owner": "S2", "next": "CTO merge ask"},
    {"number": 8430, "head": "9ab12cd", "state": "red: test, unowned", "owner": "PM", "next": "ci-repair-agent"},
]
SUPPORT = {"threshold_min": 60, "in_app": [],
           "slack": [{"channel": "#heydonna-feedback", "state": "needs_reply", "age_min": 95, "summary": "audio won't load", "links": []}]}


def test_3h_does_not_mention_cto():
    out = compose.compose("3h", NOW, {"events": 0, "users": 0, "top": []}, {}, [], support={"slack": [], "in_app": []})
    first = out.splitlines()[0]
    assert first.startswith("*Heartbeat 11:00 IST*")
    assert "<@U0BNFGX2UAX>" not in out
    assert "quiet" in out and "Asks" not in out


def test_3h_full_post_shape():
    out = compose.compose("3h", NOW, AXIOM, MAP, PRS, support=SUPPORT)
    lines = out.splitlines()
    assert len([line for line in lines if line.strip()]) <= 20
    assert "|---" not in out  # no tables
    assert "NEW → launch customer-artifact-investigator" in out
    assert "NEEDS REPLY (95m) ⚠" in out
    # Rajiv 2026-11-17 (ts 1794919016.184639): the 3h post drops Claude + Codex usage.
    # Open PRs/slots stay out (Rajiv 2026-10-07, thread 1791355967.794539).
    assert "*Usage (Claude + Codex):*" not in out
    assert "usage ok" not in out and "usage WARN" not in out and "usage UNAVAILABLE" not in out
    assert "#8425" not in out and "merge ask" not in out


def test_1h_mentions_cto_only_with_asks():
    no_ask = compose.compose("1h", NOW, AXIOM, MAP, [PRS[1]])
    assert no_ask.startswith("*Hourly — 11:00 IST*") and "<@U0BNFGX2UAX>" not in no_ask
    assert "Support" not in no_ask
    ask = compose.compose("1h", NOW, AXIOM, MAP, PRS)
    assert ask.startswith("<@U0BNFGX2UAX> *Hourly — 11:00 IST*")
    esc = compose.compose("1h", NOW, AXIOM, MAP, [], escalations=["ladder row 12: product call on #8401"])
    assert esc.startswith("<@U0BNFGX2UAX>") and "escalation: ladder row 12" in esc


def test_ops_footer_only_on_failure():
    assert "_Ops:_" not in compose.compose("1h", NOW, AXIOM, MAP, PRS)
    out = compose.compose("1h", NOW, None, {}, PRS, failures=["axiom: rc=1"])
    assert out.splitlines()[-1].startswith("_Ops:_ 1 failed") and "unavailable" in out


@pytest.mark.parametrize("n", [3, 20])
def test_pr_list_is_capped(n):
    prs = [{"number": 8000 + i, "head": "abc1234", "state": "not admitted", "owner": "PM", "next": "x"} for i in range(n)]
    out = compose.compose("3h", NOW, AXIOM, MAP, prs, support=SUPPORT)
    assert len([line for line in out.splitlines() if line.strip()]) <= 22


def test_3h_blank_lines_separate_sections_and_bullets_stay_unjoined():
    """Rajiv ts 1794919016.184639: one empty line between 3h sections, bullets not folded with '; '."""
    emails = {"status": "ok", "total": 8, "items": [
        {"name": f"Sender {i}", "subject": f"Subject {i}"} for i in range(8)
    ]}
    decisions = {"items": [
        {"id": i, "pr": 8000 + i, "title": f"Decision {i}", "owner": "rajiv", "created_at": "2026-11-17T00:00:00+00:00"}
        for i in range(6)
    ]}
    out = compose.compose(
        "3h", NOW, AXIOM, MAP, PRS, support=SUPPORT, include_active=True,
        active={"count": 2, "users": [{"user": "ada@law.com", "actions": 3, "files": 1}]},
        email_doc=emails, decisions=decisions,
        usage_lines=["Claude rajiv@scribie.com (keychain) weekly: 10% used, resets 21:30 IST"],
        failures=["axiom: rc=1"],
    )
    assert "*Usage (Claude + Codex):*" not in out
    lines = out.splitlines()
    headers = [i for i, line in enumerate(lines) if line.startswith(("*Active users", "*Axiom errors", "*Support", "*Email digest", "*Decisions pending", "_Ops:_"))]
    assert [lines[i].split(":")[0] for i in headers] == [
        "*Active users (3h)", "*Axiom errors (3h)", "*Support (3h)",
        "*Email digest (last 3h)", "*Decisions pending on Rajiv", "_Ops",
    ]
    assert all(lines[i - 1] == "" and lines[i - 2] != "" for i in headers)
    bullets = [line for line in lines if line.startswith("• ")]
    assert len(bullets) >= 8
    assert all("; " not in line for line in bullets)
    assert not any(line.startswith("↳ ") for line in lines)


def test_1h_pace_table_is_unchanged_when_3h_drops_usage():
    pace = "\n".join([
        "| Account | Used | Burn %/h | Target %/h | Runs out at |",
        "|---|---|---|---|---|",
        "| Claude rajiv | 10% | 0.20 ✅ | ≤1.00 to Wed | Friday |",
    ])
    out = compose.compose(
        "1h", NOW, AXIOM, MAP, PRS, pace=pace, burn=("*Burn:* Claude rajiv 0.20%/h", {}),
        usage_lines=["Claude rajiv@scribie.com (keychain) weekly: 10% used"],
    )
    assert "| Account | Used | Burn %/h | Target %/h | Runs out at |" in out
    assert "Claude rajiv | 10%" in out
    assert "*Burn:* Claude rajiv 0.20%/h" in out
    assert "*Usage (Claude + Codex):*" not in out


@pytest.mark.parametrize("mode", ["1h", "3h"])
def test_sections_have_one_blank_separator(mode):
    out = compose.compose(mode, NOW, AXIOM, MAP, PRS, support=SUPPORT,
                          training=("*Training:* healthy", []),
                          failures=["collector unavailable"])
    lines = out.splitlines()
    headers = [i for i, line in enumerate(lines)
               if i and (line.startswith("*") or line.startswith("_Ops:_"))]
    assert len(headers) >= 4
    assert all(lines[i - 1] == "" and (i < 2 or lines[i - 2] != "") for i in headers)
    assert "\n\n\n" not in out


# --- active users (Rajiv 2026-09-29 13:17 IST) ---------------------------


def test_active_users_report_groups_by_userid_and_splits_internal():
    rows = [
        # same person, two loggers with different masks -> ONE user
        {"userId": "user_A", "emails": ["b**in**i@gmail.com", "unknown", "userId-only"], "actions": 50, "files": 2},
        {"userId": "user_A", "emails": ["b***@gmail.com"], "actions": 5, "files": 1},
        {"userId": "user_B", "emails": ["bob@law.com"], "actions": 9, "files": 4},
        {"userId": "user_C", "emails": ["a**la**ha@scribie.com"], "actions": 30, "files": 2},
        {"userId": "user_D", "emails": ["e**-r**ne*@gmail.com"], "actions": 3, "files": 1},
        {"userId": "pseudonymous", "emails": ["not_collected"], "actions": 900, "files": 0},
        {"userId": "unknown", "emails": ["cron"], "actions": 9, "files": 0},
    ]
    prior = [{"userId": "user_A", "emails": ["b***@gmail.com"], "actions": 1, "files": 1}]
    db = {f"user_{letter}": {"cohort": "organic", "email": "person@other.com"} for letter in "ABCD"}
    db["user_C"] = {"cohort": "scribie"}
    r = axiom.build_active_users_report(rows, prior, db)
    assert r["count"] == 2 and r["non_scribie_count"] == 3
    assert r["internal"] == 1 and r["excluded_scribie"] == 1
    assert r["prior_count"] == 1 and r["prior_non_scribie_count"] == 1
    assert [u["user"] for u in r["users"]] == ["bo***@law.com", "b**in**i@gmail.com"]


def test_active_users_excludes_cohort_and_domain_independently():
    rows = [{"userId": f"user_{x}", "emails": ["person@scribie.com"], "actions": 1} for x in "ABCD"]
    db = {"user_A": {"cohort": "scribie", "email": "person@other.com"},
          "user_B": {"cohort": "organic", "email": "person@scribie.com"},
          "user_C": {"email": "person@scribie.com"},
          "user_D": {"cohort": "organic", "email": "person@other.com"}}
    result = axiom.build_active_users_report(rows, rows, db)
    assert result["count"] == 1 and result["non_scribie_count"] == 1
    assert result["prior_count"] == 1 and result["prior_non_scribie_count"] == 1
    assert result["excluded_scribie"] == 3 and "cohort" in result["method"]
    line = compose.active_users_block(result, "1h")[0][0]
    assert "1 non-Scribie" in line and "3 Scribie excluded" in line and "independently" in line
    missing = axiom.build_active_users_report(rows, None, {})
    assert missing["unclassified"] == 4 and missing["count"] == 0
    no_email = axiom.build_active_users_report([rows[0]], None, {"user_A": {"cohort": "organic"}})
    assert no_email["unclassified"] == 1 and no_email["unclassified_users"] == ["***user_A"]
    assert "unclassified 1 (***user_A)" in compose.active_users_block(no_email, "1h")[0][0]


def test_active_user_domain_exclusion_without_cohort_and_in_cached_snapshot():
    rows = [{'userId': 'user_a', 'emails': ['masked@TEAM.SCRIBIE.COM'], 'actions': 1}]
    result = axiom.build_active_users_report(rows, None, {'user_a': {'email': 'person@Team.Scribie.Com'}})
    assert result['count'] == 0 and result['excluded_scribie'] == 1
    assert not axiom.scribie_user({'email': 'person@notscribie.com'})
    snapshot = {'count': 2, 'non_scribie_count': 2, 'excluded_scribie': 3, 'internal': 0,
                'users': [{'user': 'masked@SCRIBIE.COM', 'files': 1},
                          {'user': 'masked@other.com', 'files': 1}]}
    lines, _ = compose.active_users_block(snapshot, '1h')
    assert '1 non-Scribie' in lines[0] and '4 Scribie excluded' in lines[0]
    assert not any('@SCRIBIE.COM' in line for line in lines)
    assert snapshot['count'] == 2  # Rendering does not modify the source snapshot.


def test_active_users_missing_user_does_not_hide_known_users():
    rows = [{"userId": "user_3Goiv26LLvSOCHFTKYZVwBhM7F9", "actions": 2},
            {"userId": "user_known", "emails": ["customer@example.org"], "actions": 1}]
    result = axiom.build_active_users_report(rows, rows, {"user_known": {"email": "customer@example.org"}})
    assert result["unclassified"] == 1 and result["unclassified_users"] == ["***BhM7F9"]
    assert result["count"] == 1 and result["prior_count"] == 1
    assert result["users"][0]["user"] == "cu***@example.org"


def test_internal_matching_survives_masking():
    assert axiom.is_internal_identity("user_x", "e**-r**ne*@gmail.com")
    assert axiom.is_internal_identity("user_x", "q*-b**@gmail.com")
    assert not axiom.is_internal_identity("user_x", "a**@scribie.com")
    assert not axiom.is_internal_identity("user_x", "e***@gmail.com")
    assert not axiom.is_internal_identity("user_x", "b**in**i@gmail.com")
    # 12b must-fix: masked customer names must not hit separator-terminated prefixes
    assert not axiom.is_internal_identity("u", "qa*im@gmail.com")   # e.g. Qasim
    assert not axiom.is_internal_identity("u", "t**t*r*@x.com")     # e.g. Trotter
    assert axiom.is_internal_identity("u", "p*a*w*i*h*@gmail.com")  # playwright keeps 2-char min


def test_active_users_query_excludes_none_fileid_and_groups_by_userid(monkeypatch):
    seen = {}
    monkeypatch.setattr(axiom, "run_apl_query", lambda t, apl, s, e: seen.setdefault("apl", apl) and {})
    monkeypatch.setattr(axiom, "extract_aggregations", lambda raw: [])
    axiom.query_active_user_files("t", "s", "e")
    assert "['fileId'] != 'none'" in seen["apl"] and "by ['userId']" in seen["apl"]


def test_compose_1h_includes_active_users_block_under_line_budget():
    active = {"count": 3, "prior_count": 5, "internal": 1,
              "users": [{"user": f"u{i}***@x.com", "files": i, "actions": 1} for i in range(3)]}
    prs = [{"number": str(8000 + i), "head": "abc1234", "state": "open", "owner": "s1", "next": "wait"} for i in range(8)]
    msg = compose.compose("1h", NOW, {"events": 0, "users": 0}, {}, prs, active=active, include_active=True)
    lines = msg.splitlines()
    assert "*Active users (1h):* 3 (prior 5) +1 internal" in lines
    assert "• u0***@x.com (0f), u1***@x.com (1f), u2***@x.com (2f)" in lines
    assert "3 active users" in lines[0]
    pending = lines.index('*Pending PM actions:*')
    assert lines[pending + 1:pending + 3] == ['• obligations: UNAVAILABLE (collector not run)', '• GitHub: UNAVAILABLE (collector not run)']
    assert len(lines) - 4 <= 24  # Existing budget excludes the newly required section and spacer.


def test_compose_without_flag_omits_active_users():
    msg = compose.compose("1h", NOW, {"events": 0, "users": 0}, {}, [])
    assert "Active users" not in msg


# --- slots (Rajiv 2026-09-29 13:23 IST) -----------------------------------

SLOTS_FIXTURE = {"slots": [
    {"slot": 1, "name": "Rohini", "occupied": True, "issue": 8153, "pr": 8473, "idle": False,
     "active_turn_state": "active", "last_meaningful_work_at": "2026-09-29T05:29:00Z",
     "last_activity": "2026-09-29T05:29:30.000"},
    {"slot": 2, "name": "Hasta", "occupied": True, "issue": 8478, "pr": None, "idle": True,
     "active_turn_state": "idle", "last_meaningful_work_at": "2026-09-29T05:05:00Z",
     "last_activity": "2026-09-29T05:06:00.000"},
    {"slot": 3, "name": "Ashwini", "occupied": False, "issue": None, "pr": None, "idle": True,
     "active_turn_state": None, "last_meaningful_work_at": None, "last_activity": "2026-09-29T04:50:00.000"},
    {"slot": 4, "name": "Chitra", "occupied": False, "issue": None, "pr": None, "idle": True,
     "active_turn_state": None, "last_meaningful_work_at": None, "last_activity": "2026-09-29T05:20:00.000"},
]}


def test_slot_block_flags_idle_occupied_and_free_over_20m():
    lines, tldr, actions = compose.slot_block(SLOTS_FIXTURE, NOW)
    text = "\n".join(lines)
    assert "S1 Rohini: #8153/PR#8473 working" in text
    assert "S2 Hasta: #8478 idle 25m ⚠" in text
    assert "S3 Ashwini: free 40m ⚠" in text
    assert "S4 Chitra: free 10m" in text and "S4 Chitra: free 10m ⚠" not in text
    assert actions == ["idle-slot S2 #8478 idle 25m", "idle-slot S3 free idle 40m"]
    assert tldr.startswith("2 idle slot(s)")


def test_slot_block_mop_unreachable_does_not_fail():
    lines, tldr, actions = compose.slot_block(None, NOW)
    assert lines == ["*Slots:* MoP unreachable"] and actions == []


def test_compose_with_slots_active_users_agents_and_empty_decisions_stays_under_27_lines():
    active = {"count": 3, "prior_count": 5, "internal": 1,
              "users": [{"user": f"u{i}***@x.com", "files": i, "actions": 1} for i in range(5)]}
    prs = [{"number": str(8000 + i), "head": "abc1234", "state": "open", "owner": "s1", "next": "wait"} for i in range(12)]
    six = {"slots": SLOTS_FIXTURE["slots"] + [dict(SLOTS_FIXTURE["slots"][0], slot=5), dict(SLOTS_FIXTURE["slots"][0], slot=6)]}
    msg = compose.compose("1h", NOW, {"events": 3, "users": 1, "top": [{"code": "x", "events": 3, "users": 1}]},
                          {}, prs, active=active, include_active=True, slots=six, include_slots=True,
                          training=("*Training:* no run active", []))  # hermetic: never probe the live Spark
    lines = msg.splitlines()
    assert not any('idle-slot' in line or '*Slots' in line for line in lines)
    # Rajiv's Agents line + the spacer and empty Decisions section add 3 lines.
    pending = lines.index('*Pending PM actions:*')
    assert lines[pending + 1:pending + 3] == ['• obligations: UNAVAILABLE (collector not run)', '• GitHub: UNAVAILABLE (collector not run)']
    assert len(lines) - 4 <= 30  # Preserve the existing budget apart from the new section.


def test_known_codes_map_marks_code_mapped_not_new(tmp_path):
    kc = tmp_path / "known.json"
    kc.write_text('{"contact_config_error": "missing TURNSTILE_SECRET_KEY (thread 1790662166.619739)"}')
    known = errmap.load_known_codes(kc)
    r = errmap.classify_mapping("contact_config_error", [], [], [], known)
    assert r["status"] == "mapped" and r["refs"] == ["missing TURNSTILE_SECRET_KEY (thread 1790662166.619739)"]
    assert errmap.classify_mapping("other", [], [], [], known)["status"] == "NEW"
    assert errmap.load_known_codes(tmp_path / "absent.json") == {}


def test_shipped_known_codes_seed():
    assert "TURNSTILE_SECRET_KEY" in errmap.load_known_codes()["contact_config_error"]


# --- Codex round 2 on MoP #7 ------------------------------------------------


def test_answered_thread_is_tracked_and_reopens_on_new_customer_reply(tmp_path):
    answered = support.classify_thread([_m(CUST, 1000, "export broken"), _m("UEQTTB97A", 1100, "fixed now")], 2000)
    assert answered["state"] == "answered"
    tracked = support.tracked_roots([answered], 2000)
    assert tracked == {"1000.000000": 1100.0}
    path = tmp_path / "open.json"
    support.save_open_state({"C1": tracked}, path)
    prev = support.load_open_state(path)["C1"]
    # Next run: root is outside the lookback, customer wrote again after PM's reply.
    reopened = support.classify_thread(
        [_m(CUST, 1000, "export broken"), _m("UEQTTB97A", 1100, "fixed now"), _m(CUST, 5000, "still failing on page 3")],
        6000)
    fetched = []
    threads, _ = support.carry_forward([], prev, lambda ts: fetched.append(ts) or reopened)
    assert fetched == [answered["ts"]]
    assert threads[0]["state"] == "needs_reply"
    assert support.select_items(threads, 5900) == [dict(threads[0], overdue=True)]


def test_tracked_roots_retains_stale_answered_and_open():
    now = 100 * 86400
    old_answered = {"ts": "1", "state": "answered", "last_activity": 1.0}
    old_open = {"ts": "2", "state": "needs_reply", "last_activity": 2.0}
    # Codex #7 P1: answered roots are retained indefinitely so a later customer reply is rediscovered.
    assert list(support.tracked_roots([old_answered, old_open], now)) == ["1", "2"]


def test_free_slot_idle_measured_from_release_not_stale_work():
    now = NOW
    # Released 5 min ago; last_meaningful_work_at is 3h old (pre-release) and must be ignored.
    doc = {"slots": [{"slot": 3, "name": "Ashwini", "occupied": False, "assignment_epoch": 801,
                      "last_meaningful_work_at": "2026-09-29T02:30:00Z", "last_activity": None}]}
    prev = {"3": {"sig": [800, True], "since": "2026-09-29T01:00:00+00:00"}}
    changed, state = compose.slot_transitions(doc, now - __import__("datetime").timedelta(minutes=5), prev)
    lines, _, actions = compose.slot_block(doc, now, changed)
    assert "S3 Ashwini: free 5m" in "\n".join(lines) and actions == []
    # Unchanged signature keeps the original release time -> flagged once >= 20m.
    changed2, _ = compose.slot_transitions(doc, now + __import__("datetime").timedelta(minutes=30), state)
    _, _, actions2 = compose.slot_block(doc, now + __import__("datetime").timedelta(minutes=30), changed2)
    assert actions2 == ["idle-slot S3 free idle 35m"]


def test_error_users_count_by_userid_not_sentinel_email():
    rows = [("user_A", "not_collected"), ("user_B", "not_collected"), ("user_C", "none"),
            ("unknown", "b***@gmail.com"), ("pseudonymous", "not_collected")]
    who = {axiom.error_identity(u, e) for u, e in rows} - {""}
    assert who == {"user_A", "user_B", "user_C", "b***@gmail.com"}
    ext = axiom.ERROR_CODE_EXTEND
    assert "case(isnotempty(uid)" in ext and "'not_collected'" in ext and "'none'" in ext
    assert ext.index("uid, isnotempty(em)") > 0  # userId branch precedes email fallback


# --- PM-bot replies + closing thanks (false "needs_reply" on answered threads, 2026-09-30) ---------
# Sanitized shapes of the two real threads. The PM bot posts as user U0ALEAYCAUT *and* carries
# bot_id/app_id/bot_profile; requester closings are synthetic paraphrases (no customer text).

PM_ID = "U0ALEAYCAUT"
ABI = "U09L1CTGP9T"


def _pm_bot(ts, text, requester, **extra):
    d = {
        "type": "message", "user": PM_ID, "bot_id": "B0ALH9R1LRK", "app_id": "A0ALQA1BVLL",
        "bot_profile": {"id": "B0ALH9R1LRK", "name": "Dhurva PM", "app_id": "A0ALQA1BVLL", "deleted": False},
        "parent_user_id": requester, "ts": f"{ts}.000000", "text": text,
    }
    d.update(extra)
    return d


def _req(user, ts, text):
    return {"type": "message", "user": user, "client_msg_id": f"m{ts}", "ts": f"{ts}.000000", "text": text}


def test_feedback_thread_pm_bot_reply_then_closing_thanks_is_answered():
    # #heydonna-feedback shape: root, PM bot reply, requester closes with "... it worked. thank you!"
    msgs = [
        _req(CUST, 1000, "Is there an autocorrect feature?"),
        _pm_bot(1100, "Yes, under Settings > Text replacement.", CUST),
        _req(CUST, 1900, "I turned it on and it worked. thank you!"),
    ]
    t = support.classify_thread(msgs, 1900 + 79 * 60)
    assert t["state"] == "answered" and t["answered_by"] == "PM"


def test_pm_channel_thread_abi_root_pm_bot_replies_then_closing_confirmation_is_answered():
    # #heydonna-pm shape: Abi (in TEAM) is the requester; mention-prefixed closings after PM bot replies.
    msgs = [
        _req(ABI, 1000, "Got an error creating a project"),
        _pm_bot(1010, "Got it, looking.", ABI),
        _req(ABI, 1400, "Same error on the second file"),
        _pm_bot(2000, "Fixed, please retry.", ABI),
        _req(ABI, 3000, f"<@{PM_ID}> thanks for this, I re-ran it and it went through"),
        _pm_bot(3010, "Thanks Abi, glad it went through. Did the second file also create fine?", ABI),
        _req(ABI, 3050, f"<@{PM_ID}> Was able to create both projects."),
    ]
    t = support.classify_thread(msgs, 3050 + 183 * 60)
    assert t["state"] == "answered" and t["answered_by"] == "PM"
    assert support.select_items([t], 3050 + 183 * 60 + 1) == []  # answered + stale -> not reported


def test_bot_id_only_pm_reply_counts_as_answer():
    # Defensive: a bot_message-shaped post from the PM bot carries bot_id but no user.
    reply = {"type": "message", "subtype": "bot_message", "bot_id": "B0ALH9R1LRK", "username": "Dhurva PM",
             "ts": "1100.000000", "text": "Fixed."}
    t = support.classify_thread([_req(CUST, 1000, "export blank"), reply], 2000)
    assert t["state"] == "answered" and t["answered_by"] == "PM"
    # ...and a bot_id-only PM post is never a support root.
    assert support.classify_thread([reply], 2000) is None


@pytest.mark.parametrize("text", [
    "It worked!",
    "thanks",
    "Thank you!",
    "I tried that and it worked. thank you!",
    f"<@{PM_ID}> thanks for this, I re-ran it and it went through",
    f"<@{PM_ID}> Was able to create both projects.",
    "Perfect, thanks a lot for the quick fix",
    "all set, appreciate the help",
])
def test_closing_ack_recognised(text):
    assert support.is_closing_ack(text)


@pytest.mark.parametrize("text", [
    "Thanks, but it still does not work",                                   # Codex #7 P1
    "It worked for the first file but not the second",
    "thanks! can you also check the second file?",
    "that worked, however the export is blank",
    "thanks. the second file failed with an error",
    "Yes, it is about 40 pages",                                            # bare 'yes' + new info
    "still broken",
    "audio won't load",
    "Thanks. Also please process the attached file and send me the transcript when it is ready tonight.",
    f"<@{PM_ID}> can you look at this again",
    "",
])
def test_non_closing_messages_still_reopen(text):
    assert not support.is_closing_ack(text)


def test_thanks_with_new_problem_after_pm_reply_stays_needs_reply():
    msgs = [_req(CUST, 1000, "export blank"), _pm_bot(1100, "Fixed.", CUST),
            _req(CUST, 1200, "Thanks, but it still does not work")]
    assert support.classify_thread(msgs, 2000)["state"] == "needs_reply"


def test_requester_self_closing_ack_without_team_reply_answers():
    # Live edit (synced): a requester self-resolving ("Thanks. Found it") closes the thread
    # even with no team reply; answered_at is the self-close ts, answered_by stays None.
    msgs = [_req(CUST, 1000, "export blank"), _req(CUST, 1100, "Thanks. Found it")]
    item = support.classify_thread(msgs, 2000)
    assert item["state"] == "answered"
    assert item["answered_by"] is None and item["answered_at"] == 1100.0


def test_answered_pm_threads_compose_without_needs_reply_or_overdue():
    feedback = support.classify_thread(
        [_req(CUST, 1000, "autocorrect?"), _pm_bot(1100, "Yes.", CUST), _req(CUST, 1900, "it worked. thank you!")], 1900 + 79 * 60)
    pm = support.classify_thread(
        [_req(ABI, 1000, "error"), _pm_bot(1100, "Fixed?", ABI), _req(ABI, 1200, f"<@{PM_ID}> Was able to create both projects.")], 1200 + 183 * 60)
    for t, ch in ((feedback, "#heydonna-feedback"), (pm, "#heydonna-pm")):
        t["channel"] = ch
    lines, tldr = compose.support_block({"threshold_min": 60, "slack": [feedback, pm], "in_app": []}, "3h")
    assert tldr == "support answered"
    assert "NEEDS REPLY" not in "\n".join(lines) and "overdue" not in tldr


def test_slot_block_shows_time_on_lane_and_flags_split_over_4h():
    # Rajiv C0ALZJHGE49/1791337506.322739: "track how long has the slot been on the issue/pr".
    doc = {"slots": [
        {"slot": 1, "name": "Rohini", "occupied": True, "issue": 9013, "pr": None, "idle": False,
         "active_turn_state": "active", "assigned_at": (NOW - timedelta(minutes=125)).isoformat()},
        {"slot": 2, "name": "Hasta", "occupied": True, "issue": 8973, "pr": 9005, "idle": False,
         "active_turn_state": "active", "assigned_at": None,
         "lane_started_at": (NOW - timedelta(hours=5)).isoformat()},
    ]}
    lines, tldr, actions = compose.slot_block(doc, NOW)
    text = "\n".join(lines)
    assert "S1 Rohini: on #9013 for 2h 5m working" in text
    assert "S2 Hasta: on #8973/PR#9005 for 5h 0m ⏱ working" in text
    assert actions == ["split-check S2 on #8973/PR#9005 for 5h 0m ⏱"]
    assert tldr == "slots busy, 1 lane(s) ≥4h"


def test_lane_start_from_events_uses_newest_contiguous_run():
    ev = lambda ts, issue: {"timestamp": ts, "payload": json.dumps({"issue_projection": {"issue": issue}})}
    events = [ev("2026-10-07T02:00:00", 1), ev("2026-10-07T01:00:00", 1), ev("2026-10-06T23:00:00", 2),
              ev("2026-10-06T20:00:00", 1)]
    assert compose.lane_start_from_events(events, 1) == "2026-10-07T01:00:00"
    assert compose.lane_start_from_events(events, 3) is None


def test_slot_block_shows_unprovisioned_s7_s8_without_idle_actions(monkeypatch):
    monkeypatch.setenv("PM_ACTIVE_SLOT_MAX", "8")  # provisioning pin, not the decommission cap
    monkeypatch.setattr(compose, "slot_provisioned", lambda n: int(n) <= 6)
    doc = {"slots": [
        {"slot": 6, "name": "Pushya", "occupied": False, "last_activity": "2026-09-29T00:00:00Z"},
        {"slot": 7, "name": "Swati", "occupied": False, "last_activity": None},
        {"slot": 8, "name": "Anuradha", "occupied": False, "last_activity": None},
    ]}
    lines, _, actions = compose.slot_block(doc, NOW)
    text = "\n".join(lines)
    assert "S7 Swati: not provisioned" in text
    assert "S8 Anuradha: not provisioned" in text
    assert not any("S7" in a or "S8" in a for a in actions)
    assert any("S6" in a for a in actions)


def test_slot_block_omits_free_decommissioned_slots_above_active_max(monkeypatch):
    # Rajiv C0ALZJHGE49 thread 1793753137.367399, ts 1793753271.871029:
    # "Remove S5-S8 from the report. They have been decommissioned."
    monkeypatch.delenv("PM_ACTIVE_SLOT_MAX", raising=False)  # default 4
    monkeypatch.setattr(compose, "slot_provisioned", lambda n: True)
    stale = "2026-09-29T00:00:00Z"
    doc = {"slots": [
        {"slot": 3, "name": "Ashwini", "occupied": False, "last_activity": stale},
        {"slot": 4, "name": "Chitra", "occupied": True, "issue": 44, "last_activity": stale},
        {"slot": 5, "name": "Revati", "occupied": False, "last_activity": stale},
        {"slot": 6, "name": "Pushya", "occupied": True, "issue": 66, "last_activity": stale},
        {"slot": 7, "name": "Swati", "occupied": False, "last_activity": None},
        {"slot": 8, "name": "Anuradha", "occupied": False, "last_activity": stale},
    ]}
    lines, tldr, actions = compose.slot_block(doc, NOW)
    text = "\n".join(lines)
    assert lines[0] == "*Slots (3):*"
    for gone in ("S5", "S7", "S8"):
        assert gone not in text
        assert not any(a.startswith(f"idle-slot {gone} ") for a in actions)
    assert "S6 Pushya" in text, "occupied slots above the max still show"
    assert any(a.startswith("idle-slot S6 #66") for a in actions)
    idle = [a for a in actions if a.startswith("idle-slot")]
    assert sorted(a.split()[1] for a in idle) == ["S3", "S4", "S6"]
    assert tldr.startswith("3 idle slot(s)")
    monkeypatch.setenv("PM_ACTIVE_SLOT_MAX", "8")
    lines8, _, _ = compose.slot_block(doc, NOW)
    assert lines8[0] == "*Slots (6):*"


EMAIL_EMPTY = ({"events": 0, "users": 0, "top": []}, {}, [])


def _digest_rows(msgs, snippets):
    digest = _load("email-digest")
    return digest.collect(msgs, lambda m: snippets.get(m["id"], ""))


def test_email_producer_snippet_with_em_dash_never_emitted():
    # CTO REVISE (C0ALZJHGE49 1791527549.296399): snippets may contain " — "; producer emits name+subject only.
    msgs = [{"id": "1", "from": "Alice Synth <alice@synthetic.invalid>", "subject": "Contract question?"}]
    rows = _digest_rows(msgs, {"1": "call me — SNIPPETSECRET — re terms"})
    assert rows == [{"name": "Alice Synth", "subject": "Contract question?"}]
    out = compose.compose("3h", NOW, *EMAIL_EMPTY, support={"slack": [], "in_app": []}, email_doc={"status": "ok", "total": 1, "items": rows})
    assert "• Alice Synth — Contract question?" in out
    assert "SNIPPETSECRET" not in out and "alice@synthetic.invalid" not in out


def test_email_missing_display_name_uses_placeholder_never_address():
    msgs = [{"id": "2", "from": "bob@synthetic.invalid", "subject": "Need your reply"},
            {"id": "3", "from": "\"carol@synthetic.invalid\" <carol@synthetic.invalid>", "subject": "ping dave@synthetic.invalid?"}]
    rows = _digest_rows(msgs, {})
    assert [r["name"] for r in rows] == ["(unknown sender)", "(unknown sender)"]
    assert "dave@synthetic.invalid" not in json.dumps(rows)
    # Composer is independently safe even if a producer row carries an address.
    doc = {"status": "ok", "total": 1, "items": [{"name": "eve@synthetic.invalid", "subject": "x — y@synthetic.invalid", "snippet": "LEAK"}]}
    out = compose.compose("3h", NOW, *EMAIL_EMPTY, support={"slack": [], "in_app": []}, email_doc=doc)
    assert "• (unknown sender) — x — [address]" in out
    assert "@synthetic.invalid" not in out and "LEAK" not in out


def test_email_ordinary_name_subject_and_hourly_has_no_block():
    doc = {"status": "ok", "total": 2, "items": [{"name": "Frank Synth", "subject": "Invoice due"}, {"name": "Grace", "subject": "Lunch?"}]}
    out = compose.compose("3h", NOW, *EMAIL_EMPTY, support={"slack": [], "in_app": []}, email_doc=doc)
    assert "*Email digest (last 3h):* 2 unread need your attention" in out
    assert "• Frank Synth — Invoice due" in out and "• Grace — Lunch?" in out
    hourly = compose.compose("1h", NOW, *EMAIL_EMPTY, email_doc=doc)
    assert "Email digest" not in hourly and "Frank Synth" not in hourly


def test_email_absent_or_malformed_input_fails_open():
    for doc in (None, {}, {"status": "unavailable", "items": []}, {"status": "ok", "items": "• raw — text — snippet"}, ["x"]):
        out = compose.compose("3h", NOW, *EMAIL_EMPTY, support={"slack": [], "in_app": []}, email_doc=doc)
        assert "*Email digest (last 3h):* unavailable" in out
    empty = compose.compose("3h", NOW, *EMAIL_EMPTY, support={"slack": [], "in_app": []}, email_doc={"status": "ok", "total": 0, "items": []})
    assert "nothing unread needs your attention" in empty

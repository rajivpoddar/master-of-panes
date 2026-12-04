"""Antigravity (agy) rows in the 1h pace table (first table of the hourly post).

Rajiv C0ALZJHGE49 thread 1796366797.228739, ts 1796367019.074819: "how to add the agy usage stats in the first table?".
Hermetic: a tmp usage log, a missing burn-horizons file, no network, no Slack. Rows are logged as usage-snapshot.py writes
them (agy:gemini:session|weekly, agy:3p:session|weekly; pct = USED percent, reset = epoch).

Runs out at (Rajiv C0ALZJHGE49 ts 1796403573.313299): always the projected time; " (after reset)" past the weekly reset;
"n/a (no burn)" with zero or unknown burn. The old byte-identical-Ultra test is retired with this intentional contract change.
"""
import importlib.util
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

SRC = Path(__file__).parents[1] / "shared-assets/claude/scripts/pm/heartbeat/heartbeat-compose.py"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hc = _load("heartbeat_compose_agy_under_test", SRC)

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
T = NOW.timestamp()
H = 3600.0
RESET = T + 4.1 * 24 * H  # 2026-12-08T14:24Z, close to the real Gemini weekly reset
HEADER = ["Account", "Used", "Burn %/h", "Target %/h", "Runs out at"]
GEMINI = "Antigravity: Gemini (agy)"
THREEP = "Antigravity: Claude/GPT (agy)"
ULTRA = "Claude: Ultra route (rpoddar)"


def agy(group, window, ts, pct, reset):
    return {"ts": ts, "key": f"agy:{group}:{window}", "pct": pct, "reset": reset}


GEMINI_ROWS = [agy("gemini", "weekly", T - 4.5 * H, 28.0, RESET), agy("gemini", "weekly", T - 0.5 * H, 32.0, RESET)]
ULTRA_ROWS = [{"ts": T - 4.5 * H, "key": "claude:ultra-x@y.z:weekly", "pct": 10, "reset": RESET},
              {"ts": T - 0.5 * H, "key": "claude:ultra-x@y.z:weekly", "pct": 18, "reset": RESET}]


@pytest.fixture(autouse=True)
def hermetic(tmp_path, monkeypatch):
    monkeypatch.setenv("PROXY_BURN_HORIZONS", str(tmp_path / "no-burn-horizons.json"))  # no agy/ultra override


def render(tmp_path, rows, ultra=True, module=None):
    module = module or hc
    log = tmp_path / "usage-snapshots.jsonl"
    log.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return module.pace_table(NOW, ultra=ultra, snapshot=log, config=tmp_path / "no-pace-config.json", state=tmp_path / "pace-state.json")


def cells(md_row):
    return [c.strip() for c in md_row.strip().strip("|").split("|")]


def block(out):
    rows, started = [], False
    for ln in out.splitlines():
        if ln.startswith("|"):
            rows.append(ln)
            started = True
        elif started:
            break
    return rows


def row_of(out, account):
    found = [ln for ln in block(out) if ln.startswith(f"| {account} ")]
    return cells(found[0]) if found else None


def notes(out, head):
    return [ln for ln in out.splitlines() if ln.startswith(f"Pace note: {head}")]


def test_a_gemini_row_sits_right_after_the_ultra_row_in_the_same_contiguous_5_column_table(tmp_path):
    out = render(tmp_path, ULTRA_ROWS + GEMINI_ROWS)
    rows = block(out)
    assert cells(rows[0]) == HEADER and all(len(cells(ln)) == 5 for ln in rows)
    names = [cells(ln)[0] for ln in rows[2:]]
    assert names[-2:] == [ULTRA, GEMINI]  # Gemini directly after Ultra; Claude/GPT is absent (no 3p rows)
    assert not any(ln.startswith("|") for ln in out.splitlines()[len(rows):])  # everything under the table is a note


def test_the_gemini_row_shows_used_burn_with_mark_target_to_the_weekly_reset_and_runs_out(tmp_path):
    # 32% used, 4.00 over 4.0h = 1.00 %/h; weekly reset = T+98.4h from now, sample at T-0.5h -> 98.9h; ceiling 68/98.9 = 0.69
    out = render(tmp_path, GEMINI_ROWS)
    used, burn, target, runs_out = row_of(out, GEMINI)[1:]
    assert used == "32%" and burn == "1.00 ⚠️"  # 1.00 > 0.69
    assert target == "≤0.69 to Tue 08 Dec 19:54 IST"  # RESET = 2026-12-08T14:24Z, written out by hand
    assert runs_out.endswith("IST") and "(after reset)" not in runs_out  # 68 / 1.00 = 68h < 98.9h to the reset
    # projected from the sample (T-0.5h) + 68h = T+67.5h = 2026-12-07T07:30Z = Mon 07 Dec 13:00 IST
    assert runs_out == "Mon 07 Dec 13:00 IST"


def test_before_reset_after_reset_and_zero_burn_always_show_the_projected_time(tmp_path):
    # Rajiv C0ALZJHGE49 ts 1796403573.313299: Ultra/agy rows used to say "lasts to reset"; now the ETA is always printed.
    # after the reset: 0.10 %/h from 30.4% -> 69.6 / 0.1 = 696h; sample T-0.5h -> T+695.5h = 2027-01-02T11:30Z, long past RESET
    slow = [agy("gemini", "weekly", T - 4.5 * H, 30.0, RESET), agy("gemini", "weekly", T - 0.5 * H, 30.4, RESET)]
    assert row_of(render(tmp_path, slow), GEMINI)[4] == "Sat 02 Jan 17:00 IST (after reset)"
    # zero burn (flat usage over the 4h window) and unknown burn (one sample) have no rate to project
    flat = [agy("gemini", "weekly", T - 4.5 * H, 30.0, RESET), agy("gemini", "weekly", T - 0.5 * H, 30.0, RESET)]
    zero = row_of(render(tmp_path, flat), GEMINI)
    assert zero[2] == "0.00 ✅" and zero[4] == "n/a (no burn)"
    # the Ultra row follows the same rule: ETA before the reset has no suffix (8% over 4h = 2.0 %/h; 82 / 2 = 41h)
    ultra = row_of(render(tmp_path, ULTRA_ROWS), ULTRA)
    assert ultra[4] == "Sun 06 Dec 10:00 IST" and "lasts to reset" not in ultra
    # the single-line form carries the same cell text
    line = hc.ultra_pace_line(NOW, tmp_path / "usage-snapshots.jsonl")
    assert "runs out Sun 06 Dec 10:00 IST at this burn" in line


def test_a_burn_below_target_shows_the_check_mark_and_the_eta_marked_after_reset(tmp_path):
    rows = [agy("gemini", "weekly", T - 4.5 * H, 30.0, RESET), agy("gemini", "weekly", T - 0.5 * H, 30.4, RESET)]
    used, burn, target, runs_out = row_of(render(tmp_path, rows), GEMINI)[1:]
    assert used == "30%" and burn == "0.10 ✅" and runs_out.endswith(" IST (after reset)")


def test_no_fresh_agy_sample_keeps_the_gemini_row_unavailable_with_the_reason_in_the_note(tmp_path):
    for rows in ([agy("gemini", "weekly", T - 3 * H, 30.0, RESET)], []):
        out = render(tmp_path, rows)
        assert row_of(out, GEMINI) == [GEMINI, "UNAVAILABLE", "UNAVAILABLE", "UNAVAILABLE", "UNAVAILABLE"]
        assert notes(out, GEMINI) == [f"Pace note: {GEMINI}: UNAVAILABLE (no Antigravity usage sample in the last 2h)"]
        assert row_of(out, THREEP) is None


def test_a_missing_usage_log_still_leaves_the_gemini_row_and_ultra_row(tmp_path):
    out = hc.pace_table(NOW, ultra=True, snapshot=tmp_path / "absent.jsonl", config=tmp_path / "c.json", state=tmp_path / "s.json")
    assert row_of(out, ULTRA)[1:] == ["UNAVAILABLE"] * 4 and row_of(out, GEMINI)[1:] == ["UNAVAILABLE"] * 4


def test_the_claude_gpt_row_appears_only_with_a_fresh_3p_weekly_sample(tmp_path):
    assert row_of(render(tmp_path, GEMINI_ROWS), THREEP) is None
    stale = [agy("3p", "weekly", T - 3 * H, 5.0, RESET)]
    assert row_of(render(tmp_path, GEMINI_ROWS + stale), THREEP) is None
    fresh = [agy("3p", "weekly", T - 0.5 * H, 5.0, RESET), agy("3p", "session", T - 0.5 * H, 2.0, T + 3 * H)]
    out = render(tmp_path, GEMINI_ROWS + fresh)
    names = [cells(ln)[0] for ln in block(out)[2:]]
    assert names[-2:] == [GEMINI, THREEP] and row_of(out, THREEP)[1] == "5%"
    assert "5h 2% used (resets " in notes(out, THREEP)[0]


def test_burn_comes_from_the_trailing_same_key_baseline_not_other_agy_keys(tmp_path):
    # Gemini history rows 3h apart plus 3p rows at very different pct: only agy:gemini:weekly feeds the Gemini burn
    rows = [agy("gemini", "weekly", T - 3.5 * H, 20.0, RESET), agy("gemini", "weekly", T - 0.5 * H, 23.0, RESET),
            agy("3p", "weekly", T - 3.5 * H, 90.0, RESET), agy("3p", "weekly", T - 0.5 * H, 91.0, RESET)]
    out = render(tmp_path, rows)
    assert row_of(out, GEMINI)[2] .startswith("1.00 ") and row_of(out, THREEP)[2].startswith("0.33 ")
    assert "burn measured over 3.0h" in notes(out, GEMINI)[0] and "thin data" not in notes(out, GEMINI)[0]
    assert notes(out, GEMINI)[0].endswith("sample 0.5h old")


def test_thin_data_and_unknown_burn_are_flagged_never_guessed(tmp_path):
    thin = render(tmp_path, [agy("gemini", "weekly", T - 2.5 * H, 20.0, RESET), agy("gemini", "weekly", T - 0.5 * H, 22.0, RESET)])
    assert "burn measured over 2.0h, thin data" in notes(thin, GEMINI)[0]
    young = render(tmp_path, [agy("gemini", "weekly", T - 600, 32.87, RESET)])  # only one sample so far
    used, burn, target, runs_out = row_of(young, GEMINI)[1:]
    assert (used, burn, runs_out) == ("33%", "UNKNOWN", "n/a (no burn)") and target.startswith("≤")
    assert "burn UNKNOWN (baseline only 0.0h old)" in notes(young, GEMINI)[0]


def test_an_agy_window_that_has_not_started_writes_no_rows_and_a_1970_reset_is_not_trusted(tmp_path):
    out = render(tmp_path, [agy("gemini", "weekly", T - 600, 10.0, 0.0), agy("gemini", "weekly", T - 300, 10.0, None)])
    used, burn, target, runs_out = row_of(out, GEMINI)[1:]
    assert target == "UNKNOWN" and runs_out == "UNKNOWN"


def test_the_plain_and_3h_style_paths_are_unchanged_without_the_ultra_flag(tmp_path):
    out = render(tmp_path, ULTRA_ROWS + GEMINI_ROWS, ultra=False)
    assert "Antigravity" not in out and "Ultra" not in out


def test_no_at_sign_or_login_in_any_agy_line(tmp_path):
    for rows in (GEMINI_ROWS, [], GEMINI_ROWS + [agy("3p", "weekly", T - 600, 5.0, RESET)]):
        out = render(tmp_path, rows)
        lines = [ln for ln in out.splitlines() if "Antigravity" in ln]
        assert lines and not any("@" in ln for ln in lines)
        # note lines are plain prose, not a fold prefix
        assert all(ln.startswith("Pace note: ") for ln in lines if not ln.startswith("|"))


def test_an_agy_read_that_raises_leaves_ultra_intact_and_an_unavailable_gemini_row(tmp_path, monkeypatch):
    real = hc._ultra_pace_read

    def maybe_boom(*args, **kwargs):
        if kwargs.get("label") == "Antigravity":
            raise RuntimeError("secret detail must not leak")
        return real(*args, **kwargs)
    monkeypatch.setattr(hc, "_ultra_pace_read", maybe_boom)
    out = render(tmp_path, ULTRA_ROWS)
    assert row_of(out, ULTRA)[1] == "18%" and row_of(out, GEMINI)[1:] == ["UNAVAILABLE"] * 4
    assert "RuntimeError, Antigravity pace row failed" in out and "secret detail" not in out and row_of(out, THREEP) is None


def test_the_four_account_usage_line_ignores_the_samplers_antigravity_lines():
    good = [f"{k} {e}: weekly: 10% used" for k, e in hc.USAGE_ACCOUNTS]
    noisy = ["Antigravity (agy): UNAVAILABLE (timeout)", "Antigravity (agy): gemini weekly 32.87% used", *good]
    assert hc.account_usage_lines(noisy) == hc.account_usage_lines(good) == good
    assert hc._usage_tldr(hc.account_usage_lines(noisy)) == "usage ok"


def test_agy_used_cell_is_a_whole_percent_and_burn_and_target_keep_two_decimals(tmp_path):
    # Rajiv C0ALZJHGE49 ts 1796371855.972769: "drop the decimals from the agy used columns" (33.32% -> 33%)
    rows = [agy("gemini", "weekly", T - 4.5 * H, 29.0, RESET), agy("gemini", "weekly", T - 0.5 * H, 33.32, RESET),
            agy("3p", "weekly", T - 4.5 * H, 4.0, RESET), agy("3p", "weekly", T - 0.5 * H, 4.5, RESET),
            agy("3p", "session", T - 0.5 * H, 2.5, T + 3 * H)]
    out = render(tmp_path, rows)
    gem, three = row_of(out, GEMINI), row_of(out, THREEP)
    assert gem[1] == "33%" and three[1] == "5%"  # 4.5 rounds half up
    assert gem[2] == "1.08 ⚠️" and gem[3].startswith("≤0.67 to ")  # 4.32 over 4.0h; 66.68 / 98.9h; still 2 decimals
    assert three[2].startswith("0.12 ") and three[3].startswith("≤")
    assert "5h 3% used (resets " in notes(out, THREEP)[0]  # the note's 5h figure is whole too
    # the single-line form's weekly figure is whole for agy too (and keeps its decimals without whole=True)
    log = tmp_path / "usage-snapshots.jsonl"
    kw = dict(row_re=hc.AGY_GEMINI_ROW, head=hc.AGY_GEMINI_HEAD, horizon_key="agy", label="Antigravity")
    assert hc._ultra_pace_read(NOW, log, whole=True, **kw)["weekly_part"].startswith("weekly 33% used")
    assert hc._ultra_pace_read(NOW, log, **kw)["weekly_part"].startswith("weekly 33.32% used")


def test_agy_integer_samples_are_unchanged(tmp_path):
    out = render(tmp_path, GEMINI_ROWS)
    assert row_of(out, GEMINI)[1] == "32%" and row_of(out, GEMINI)[2] == "1.00 ⚠️"


def test_ultra_used_cell_keeps_its_decimals(tmp_path):
    rows = [{"ts": T - 4.5 * H, "key": "claude:ultra-x@y.z:weekly", "pct": 10, "reset": RESET},
            {"ts": T - 0.5 * H, "key": "claude:ultra-x@y.z:weekly", "pct": 18.25, "reset": RESET}]
    assert row_of(render(tmp_path, rows), ULTRA)[1] == "18.25%"

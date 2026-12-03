"""Source-inspection guard: the hourly CTO review reminder anchors on the posted parent ts."""
from pathlib import Path

WRAPPER = (Path(__file__).resolve().parents[1] / "shared-assets" / "claude" / "scripts" / "pm-hourly-post.sh")


def test_cto_reminder_is_anchored_to_posted_parent_ts():
    text = WRAPPER.read_text()
    # post_at = ceil(posted ts) + 300 s, computed from the receipt-confirmed $TS.
    assert 'math.ceil(float(sys.argv[1]))+300' in text
    assert '"$TS" 2>/dev/null)' in text
    # The old wrapper-exit anchor must be gone.
    assert 'd.datetime.now(d.timezone.utc)+d.timedelta(minutes=5)' not in text
    # Scheduled only through the existing alerts scheduler, with --at derived from the anchor.
    assert '--at "$_AT"' in text
    cto_schedule = next(line for line in text.splitlines() if '--at "$_AT"' in line)
    assert 'alerts-schedule.py' in cto_schedule


def test_processing_prompt_requests_pace_not_legacy_count_caps():
    text = WRAPPER.read_text()
    reminder = next(line for line in text.splitlines() if '--at "$_PM_AT"' in line)
    assert 'burn pace, provider cooldowns, physical limits + account switch' in reminder
    assert '11/11a caps' not in reminder

"""Prepare the existing verified postback tool for the separate Pushya identity."""
import pathlib

home = pathlib.Path.home()
source = home / '.codex/skills/heydonna-slack-postback/scripts/cto_slack_rest.py'
target = pathlib.Path(__file__).with_name('pushya-slack-rest.py.pending')
text = source.read_text()
old = 'EXPECTED_USER_ID = "U0BNFGX2UAX"'
if text.count(old) != 1 or 'os.environ.get("SLACK_CTO_BOT_TOKEN")' not in text:
    raise SystemExit('Unexpected postback helper; reconcile before adapting')
text = text.replace(old, '''EXPECTED_USER_ID = os.environ.get("SLACK_PUSHYA_USER_ID")
if not EXPECTED_USER_ID or EXPECTED_USER_ID == "U0BNFGX2UAX":
    raise SystemExit("A separate Pushya Slack user ID is required")''')
text = text.replace('SLACK_CTO_BOT_TOKEN', 'SLACK_PUSHYA_BOT_TOKEN').replace('cto_identity_mismatch', 'pushya_identity_mismatch')
compile(text, str(target), 'exec')
with target.open('x') as output:
    output.write(text)
print(target)

"""Generate, but never install, the one-line PM report-author addition."""
import pathlib
import re
import sys

if len(sys.argv) != 2 or not re.fullmatch(r'U[A-Z0-9]+', sys.argv[1]) or sys.argv[1] == 'U0BNFGX2UAX':
    raise SystemExit('Pass the verified distinct Pushya Slack bot user ID')
root = pathlib.Path(__file__).resolve().parent
baseline = root / 'slack-bridge.ts.before'
source = pathlib.Path.home() / 'Downloads/projects/tmux-slack-bridge/slack-bridge.ts'
if baseline.read_bytes() != source.read_bytes():
    raise SystemExit('PM bridge source changed since backup; reconcile before patching')
text = source.read_text()
old = '  if (msg.user === CTO_BOT_USER_ID) return true;'
if text.count(old) != 1:
    raise SystemExit('Cannot identify the existing growth author guard')
with (root / 'slack-bridge.ts.pending').open('x') as output:
    output.write(text.replace(old, old + f'\n  if (msg.user === "{sys.argv[1]}") return true; // Pushya growth/browser reports'))

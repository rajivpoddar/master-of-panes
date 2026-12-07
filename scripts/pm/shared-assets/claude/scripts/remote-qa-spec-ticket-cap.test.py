#!/usr/bin/env python3
"""Host-safe focused test of the candidate spec controller's pool-cap check."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

script = Path(os.environ.get('QA_SCRIPTS', Path.home() / '.claude/scripts')) / 'remote-qa-spec.sh'
text = script.read_text()
start = text.index('# BEGIN QA_PR_TICKET_CAP_CHECK')
end = text.index('# END QA_PR_TICKET_CAP_CHECK', start)
function = text[start:end]
assert text.index('qa_pr_ticket_cap_check || { qa_cap_refused=1; exit 2; }', end) < text.index('"$rtb" up --owner', end)
assert 'if [ "${qa_cap_refused:-}" = 1 ] && [ "$pre_label_rc" = 2 ]; then rc=2;' in text
head = 'a' * 40
with tempfile.TemporaryDirectory() as tmp:
    pool = Path(tmp) / 'pool'
    (pool / 'queue').mkdir(parents=True)
    (pool / '.lock').touch()
    (pool / 'box.lease').write_text(json.dumps({'owner': 'qa-spec-s1-aaaaaaaa-10', 'state': 'leased', 'alias': 'lease-one'}))
    (pool / 'queue' / 'waiting.json').write_text(json.dumps({'owner': 'qa-spec-s2-aaaaaaaa-11'}))
    def run(h=head, cap='2'):
        env = dict(os.environ, RTB_STATE=tmp, QA_PR_TICKET_CAP=cap, TEST_HEAD=h)
        return subprocess.run(['bash', '-c', function + '\nhead=$TEST_HEAD\nqa_pr_ticket_cap_check'], env=env, text=True, capture_output=True)
    r = run()
    assert r.returncode == 2 and 'QA_PR_TICKET_CAP:' in r.stderr and 'lease-one' in r.stderr and 'waiting' in r.stderr, r
    print('PASS two live tickets refuse third and identify both')
    r = run('b' * 40)
    assert r.returncode == 0, r
    print('PASS another PR head unaffected')
    r = run(cap='3')
    assert r.returncode == 0, r
    print('PASS override permits third')
    (pool / 'queue' / 'waiting.json').write_text('{')
    r = run()
    assert r.returncode == 0 and 'QA_PR_TICKET_CAP_UNAVAILABLE' in r.stderr, r
    print('PASS unreadable ledger fails open')
print('FAIL 0')

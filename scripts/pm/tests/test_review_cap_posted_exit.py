import importlib.util
import json
import os
import time
from pathlib import Path

HELPER = Path(__file__).parents[1] / 'shared-assets/claude/scripts/proxy-review-cap.py'


def test_completed_lane_counts_only_posted_verdict(tmp_path):
    spec = importlib.util.spec_from_file_location('cap', HELPER)
    assert spec and spec.loader
    cap = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cap)
    token = 'a' * 32
    output = tmp_path / 'out'
    output.write_text(f'PM 12b: REVISE at abcdef1\nREVIEW_ROUND_RECEIPT: {token}\n')
    completion = tmp_path / 'receipt.json'
    completion.write_text(json.dumps({'rc': 0}))
    entry = {'token': token, 'created_at': 1, 'out_file': str(output), 'completion_file': str(completion)}
    assert cap.round_counts('12b', {}, [entry]) == (1, 0, 1)
    assert cap.round_counts('12b', {'1': token}, [entry]) == (1, 1, 1)
    output.write_text('runner ended without a verdict\n')
    old = time.time() - cap.OUT_ACTIVE_S - 1
    os.utime(output, (old, old))
    assert cap.round_counts('12b', {}, [entry]) == (0, 0, 0)
    assert cap.round_counts('12b', {'1': token}, [entry]) == (1, 1, 1)

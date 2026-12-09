"""Unrelated V2 launcher model arguments do not change during the SOL window."""
from datetime import datetime
import unittest
from unittest.mock import patch

from proxy_pools import KIMI, OC_PIN_ONLY, POOLS, SOL, model_arg

RESET = datetime.fromisoformat('2026-12-10T07:00:00+00:00').timestamp()


class OtherLaunchEffort(unittest.TestCase):
    def test_other_models_keep_their_existing_args_on_both_sides_of_reset(self):
        router_effort_pools = {'codex', 'grok', 'opencode', 'sarvam'}
        pass_through = {KIMI, *OC_PIN_ONLY}
        for now in (RESET - 1, RESET + 1):
            with patch('proxy_pools.time', return_value=now):
                for pool in POOLS:
                    for model in pool.models:
                        if model == SOL:
                            continue
                        with self.subTest(model=model, now=now):
                            suffix = '(high)' if pool.key in router_effort_pools and model not in pass_through else ''
                            self.assertEqual(model_arg(model), model + suffix)

    def test_unrelated_explicit_effort_is_not_rewritten(self):
        with patch('proxy_pools.time', return_value=RESET - 1):
            for arg in ('gpt-6.1-terra(xhigh)', 'grok-4.7(low)'):
                with self.subTest(arg=arg):
                    self.assertEqual(model_arg(arg), arg)


if __name__ == '__main__':
    unittest.main()

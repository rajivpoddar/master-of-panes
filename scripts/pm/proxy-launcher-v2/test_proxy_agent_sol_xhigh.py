"""V2 SOL launch formatting, including the one-time quota reset cutoff."""
from datetime import datetime
import unittest
from unittest.mock import patch

from proxy_pools import SOL, identity, model_arg, pool_of, resolve_pin

RESET = datetime.fromisoformat('2026-12-10T07:00:00+00:00').timestamp()


class SolLaunchEffort(unittest.TestCase):
    def test_sol_and_its_alias_get_xhigh_before_reset(self):
        with patch('proxy_pools.time', return_value=RESET - 0.001):
            for pin in (SOL, 'sol'):
                with self.subTest(pin=pin):
                    arg = model_arg(resolve_pin(pin))
                    self.assertEqual(arg, 'gpt-6.2-sol(xhigh)')
                    self.assertEqual(identity(arg), SOL)
                    self.assertEqual(pool_of(arg), 'codex')

    def test_sol_reverts_to_high_at_and_after_reset(self):
        for now in (RESET, RESET + 1):
            with self.subTest(now=now), patch('proxy_pools.time', return_value=now):
                self.assertEqual(model_arg(SOL), 'gpt-6.2-sol(high)')

    def test_explicit_and_saved_effort_suffixes_are_preserved(self):
        for now in (RESET - 1, RESET + 1):
            with self.subTest(now=now), patch('proxy_pools.time', return_value=now):
                for arg in ('gpt-6.2-sol(high)', 'gpt-6.2-sol(xhigh)'):
                    self.assertEqual(model_arg(arg), arg)


if __name__ == '__main__':
    unittest.main()

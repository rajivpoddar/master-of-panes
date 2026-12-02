"""Inactive MoP release directories are deleted; the active one never is."""
from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location("install_release_prune", ROOT / "scripts" / "install-release.py")
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

NOW = 1_700_000_000


class PruneReleaseTests(unittest.TestCase):
    def test_keeps_active_recent_hold_and_symlink_deletes_old(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "master-of-panes"
            releases = base / "releases"
            releases.mkdir(parents=True)
            active, old, recent, held = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
            for name in (active, old, recent, held):
                (releases / name).mkdir()
                (releases / name / "marker").write_text(name)
            for name in (active, old, held):
                os.utime(releases / name, (NOW - 10_000, NOW - 10_000))
            os.utime(releases / recent, (NOW - 60, NOW - 60))
            outside = base / "outside-target"
            outside.mkdir()
            link_name = "e" * 40
            os.symlink(outside, releases / link_name)
            (releases / "notes.txt").write_text("not a release")
            current = base / "current"
            os.symlink(releases / active, current)
            hold = base / "hold.json"
            hold.write_text(json.dumps({"paths": {held: NOW - 10}}))

            dry = MODULE.prune_inactive_releases(
                releases_root=releases, current=current, now=NOW, hold_file=hold, apply=False,
            )
            self.assertEqual({Path(row["path"]).name for row in dry["removed"]}, {old})
            self.assertTrue((releases / old).is_dir())

            applied = MODULE.prune_inactive_releases(
                releases_root=releases, current=current, now=NOW, hold_file=hold, apply=True,
            )
            self.assertFalse((releases / old).exists())
            self.assertTrue((releases / active / "marker").is_file())
            self.assertTrue((releases / recent).is_dir())
            self.assertTrue((releases / held).is_dir())
            self.assertTrue((releases / link_name).is_symlink())
            self.assertTrue(outside.is_dir())
            self.assertTrue((releases / "notes.txt").is_file())
            self.assertTrue(releases.is_dir())
            self.assertIsNone(applied["error"])
            self.assertEqual(current.resolve(), (releases / active).resolve())

    def test_refuses_when_current_is_not_a_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "master-of-panes"
            releases = base / "releases"
            releases.mkdir(parents=True)
            current = base / "current"
            current.mkdir()
            with self.assertRaises(MODULE.InstallerError):
                MODULE.prune_inactive_releases(releases_root=releases, current=current, now=NOW, apply=True)
            self.assertTrue(releases.is_dir())


if __name__ == "__main__":
    unittest.main()

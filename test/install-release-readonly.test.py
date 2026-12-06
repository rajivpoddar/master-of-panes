"""A staged release is read-only (chmod -R a-w); activation, rollback, restage, shared-install and prune still work."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("readonly_installer", Path(__file__).parents[1] / "scripts/install-release.py")
assert SPEC and SPEC.loader
m = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(m)

ASSET_SOURCE = "claude/scripts/pm/readonly-probe.py"
ASSET_TARGET = "/Users/rajiv/.claude/scripts/pm/readonly-probe.py"
ASSET_BYTES = b"#!/usr/bin/env python3\nprint('probe')\n"


def writable_entries(root: Path) -> list[str]:
    found = []
    for directory, names, files in os.walk(root, followlinks=False):
        for name in [*names, *files]:
            full = os.path.join(directory, name)
            if not os.path.islink(full) and os.lstat(full).st_mode & 0o222:
                found.append(full)
    if os.lstat(root).st_mode & 0o222:
        found.append(str(root))
    return found


@unittest.skipIf(os.geteuid() == 0, "root ignores write bits")
class ReadOnlyReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.addCleanup(self.cleanup_tree)
        self.releases = self.root / "master-of-panes" / "releases"
        self.releases.mkdir(parents=True)
        self.current = self.root / "master-of-panes" / "current"
        self.targets = self.root / "live"
        self.targets.mkdir()
        self.repo = self.root / "repo"
        self.tracked = [m.SHARED_ASSET_MANIFEST, "scripts/pm/shared-assets/" + ASSET_SOURCE,
                        "scripts/release-slot-reset-and-ack.py", "src/app.ts"]
        for relative, data, mode in [
            (self.tracked[1], ASSET_BYTES, 0o755),
            (self.tracked[2], b"#!/usr/bin/env python3\n", 0o755),
            (self.tracked[3], b"export const a = 1\n", 0o644),
        ]:
            path = self.repo / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(mode)
        manifest = {"schema": "mop_shared_operational_assets", "version": 1,
                    "inventory": {"selected_count": 1},
                    "entries": [{"source_path": ASSET_SOURCE, "canonical_target": ASSET_TARGET,
                                 "sha256": hashlib.sha256(ASSET_BYTES).hexdigest(), "mode": 0o755,
                                 "dependencies": [], "dependency_status": "closed"}]}
        meta = self.repo / m.SHARED_ASSET_MANIFEST
        meta.write_text(json.dumps(manifest))
        tools = self.root / "tools"
        tools.mkdir()
        self.node = tools / "node"
        self.node.touch()
        (tools / "npm").touch()

    def cleanup_tree(self):
        # Locked releases cannot be removed by TemporaryDirectory until write is restored.
        for child in self.releases.iterdir() if self.releases.exists() else []:
            if child.is_dir() and not child.is_symlink():
                m.unlock_release(child)
        self.temp.cleanup()

    def build(self, command, *, cwd=None, env=None):
        if command[:2] == ["bun", "install"]:
            package = cwd / "node_modules" / "pkg"
            package.mkdir(parents=True)
            (package / "index.js").write_text("module.exports = 1\n")
            (cwd / "node_modules" / ".bin").mkdir()
            os.symlink("../pkg/index.js", cwd / "node_modules" / ".bin" / "pkg")
        if command[:2] == ["bun", "run"]:
            (cwd / "dist").mkdir()
            (cwd / "dist" / "server.js").write_text("built server\n")
            (cwd / "dist" / "server.js").chmod(0o644)
        return subprocess.CompletedProcess(command, 0, "", "")

    def stage(self, candidate: str):
        with patch.object(m, "assert_clean_source", return_value="tree"), \
             patch.object(m, "assert_no_live_drift", return_value={}), \
             patch.object(m, "_tracked_paths", return_value=self.tracked), \
             patch.object(m, "_run", side_effect=self.build):
            return m.stage_release(repo=self.repo, candidate=candidate, base="0" * 40, patch_id="patch",
                                   release_root=self.releases, node_bin=str(self.node),
                                   current=self.current, shared_target_root=self.targets)

    def verify(self, candidate: str, release: Path):
        with patch.object(m, "assert_clean_source", return_value="tree"):
            return m.verify_staged(repo=self.repo, release_dir=release, candidate=candidate)

    def activate(self, release: Path, old: Path, *, health=None, calls=None):
        calls = calls if calls is not None else []
        return m.activate(release_dir=release, current=self.current, expected_old=old, delete_targets=[],
                          rollback_bundle=self.root / f"bundle-{release.name[:4]}",
                          restart=lambda: calls.append("restart"),
                          health=health or (lambda: {"status": 200}), canary=lambda: {"slots": []})

    def test_stage_locks_every_entry_and_keeps_it_verifiable(self):
        first = "a" * 40
        result = self.stage(first)
        release = Path(result["release_dir"])
        self.assertEqual(result["status"], "STAGED")
        self.assertEqual(writable_entries(release), [])
        self.assertTrue(os.path.islink(release / "node_modules/.bin/pkg"))
        self.verify(first, release)  # raises InstallerError if a locked release no longer matches its manifest
        with self.assertRaises(PermissionError):
            (release / "dist/server.js").write_text("tampered\n")
        with self.assertRaises(PermissionError):
            (release / "scripts/pm/new-file.py").write_text("x")
        with self.assertRaises(PermissionError):
            (release / "src/app.ts").unlink()
        # the executable bit survives, only write is removed
        self.assertEqual(stat.S_IMODE((release / "scripts/release-slot-reset-and-ack.py").stat().st_mode), 0o555)

    def test_restage_is_already_staged_and_next_candidate_stages_beside_locked_release(self):
        first, second = "a" * 40, "b" * 40
        self.stage(first)
        self.assertEqual(self.stage(first)["status"], "ALREADY_STAGED")
        result = self.stage(second)
        self.assertEqual(result["status"], "STAGED")
        self.assertEqual(writable_entries(Path(result["release_dir"])), [])
        self.assertEqual(writable_entries(self.releases / first), [])

    def test_activate_and_failed_health_rollback_work_on_locked_releases(self):
        old_sha, new_sha = "a" * 40, "b" * 40
        old = Path(self.stage(old_sha)["release_dir"])
        new = Path(self.stage(new_sha)["release_dir"])
        self.current.symlink_to(old)
        calls: list[str] = []
        self.assertEqual(self.activate(new, old, calls=calls)["status"], "ACTIVATED")
        self.assertEqual(self.current.resolve(), new)
        self.assertEqual(calls, ["restart"])

        def fail_health():
            if self.current.resolve() == old:
                raise RuntimeError("candidate health failed")
            return {"status": 200}
        calls.clear()
        with self.assertRaisesRegex(m.InstallerError, "baseline restored"):
            self.activate(old, new, health=fail_health, calls=calls)
        self.assertEqual(self.current.resolve(), new)
        self.assertEqual(writable_entries(old), [])
        self.assertEqual(writable_entries(new), [])

    def test_shared_install_from_locked_release_lands_at_manifest_mode_and_stays_writable(self):
        release = Path(self.stage("a" * 40)["release_dir"])
        result = m.install_shared_assets(release_dir=release, target_root=self.targets,
                                         rollback_bundle=self.root / "shared-bundle")
        self.assertTrue(result)
        target = self.targets / ASSET_TARGET.lstrip("/")
        self.assertEqual(target.read_bytes(), ASSET_BYTES)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o755)
        target.write_text("live edit stays possible\n")
        self.assertEqual(writable_entries(release), [])

    def test_prune_removes_a_locked_inactive_release(self):
        old_sha, new_sha = "a" * 40, "b" * 40
        old = Path(self.stage(old_sha)["release_dir"])
        new = Path(self.stage(new_sha)["release_dir"])
        self.current.symlink_to(new)
        then = time.time() + 7200
        result = m.prune_inactive_releases(releases_root=self.releases, current=self.current, now=then, apply=True)
        self.assertEqual(result["status"], "APPLY")
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
        self.assertEqual(writable_entries(new), [])


if __name__ == "__main__":
    unittest.main()

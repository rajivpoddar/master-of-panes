"""Focused proof: an unlinked dir whose git read exits 128 is kept as unreadable, never raised, never a self-check error."""
from __future__ import annotations

import importlib.util
import io
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location(
    "worktree_lru_unreadable", ROOT / "scripts/pm/shared-assets/claude/scripts/worktree-lru-cleanup.py")
assert SPEC and SPEC.loader
M = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(M)


class UnlinkedUnreadableTests(unittest.TestCase):
    def test_git_into_raises_unreadable_only_for_rc_128(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(M.GitUnreadable):
                M._git_into(io.BytesIO(), ["-C", os.path.join(tmp, "missing"), "diff-index", "-p", "HEAD"], 1 << 20)
            # rc 1 from git is a plain RuntimeError, not GitUnreadable
            with self.assertRaises(RuntimeError) as cm:
                M._git_into(io.BytesIO(), ["diff", "--no-index", "--quiet", "/etc/hosts", "/etc/passwd"], 1 << 20)
            self.assertNotIsInstance(cm.exception, M.GitUnreadable)

    def test_unlinked_rc128_is_kept_unreadable_and_not_a_run_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            clone = root / "wt-unreadable"
            clone.mkdir()
            for args in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"]):
                subprocess.check_call(["git", "-C", str(clone), *args])
            (clone / "a.txt").write_text("base\n")
            subprocess.check_call(["git", "-C", str(clone), "add", "a.txt"])
            subprocess.check_call(["git", "-C", str(clone), "commit", "-qm", "base"])
            (clone / "a.txt").write_text("dirty\n")  # dirty -> risky -> a patch is attempted

            def boom(*_a, **_k):
                M._git_into(io.BytesIO(), ["-C", str(root / "missing"), "diff-index", "-p", "HEAD"], 1 << 20)

            saved = (M.save_clone_patch, M.lane_link, M.cwd_paths, M.open_file_paths, M.process_refs_text,
                     M.tmux_worktree_paths, M.tmp_worktree_path, M.CLONE_PATCH_DIR)
            M.RUN_ERRORS.clear()
            try:
                M.save_clone_patch = boom
                M.lane_link = lambda p, is_wt=False: ("closed", [], None)
                M.cwd_paths = lambda: set()
                M.open_file_paths = lambda: set()
                M.process_refs_text = lambda: ""
                M.tmux_worktree_paths = lambda: set()
                M.tmp_worktree_path = lambda p: os.path.dirname(p) == str(root)  # fixture root only: nothing real is in scope
                res = M.cleanup_unlinked_clones(apply=True, root=str(root), now=time.time() + 4 * 3600, reclaim_clean=True)
            finally:
                (M.save_clone_patch, M.lane_link, M.cwd_paths, M.open_file_paths, M.process_refs_text,
                 M.tmux_worktree_paths, M.tmp_worktree_path, M.CLONE_PATCH_DIR) = saved
            self.assertTrue(clone.exists(), "unreadable dir must never be removed")
            self.assertEqual(res["removed"], [])
            self.assertEqual([r for p, r in res["kept"] if p == str(clone)], ["unreadable(git-rc=128)"])
            self.assertEqual(M.RUN_ERRORS, [], "unreadable must not page the self-check")


if __name__ == "__main__":
    unittest.main()

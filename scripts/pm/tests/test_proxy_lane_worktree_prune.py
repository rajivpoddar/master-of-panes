"""Focused proof for proxy-lane worktree pruning.

Active = a live `name <lane> ` process, or an open PR/issue. A closed issue's
worktree is removed only after its unpushed commit is parked and its dirty
tree is patched. The parent directory, dot git dir and symlinks stay.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location(
    "worktree_lru_prune",
    ROOT / "scripts/pm/shared-assets/claude/scripts/worktree-lru-cleanup.py",
)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def git(cwd: Path, *args: str) -> None:
    subprocess.check_call(["git", "-C", str(cwd), *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class ProxyLanePruneTests(unittest.TestCase):
    def test_open_and_live_stay_closed_wip_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            main = base / "main-repo"
            main.mkdir()
            git(main, "init")
            git(main, "config", "user.email", "prune-test@example.com")
            git(main, "config", "user.name", "prune-test")
            (main / "a.txt").write_text("base\n")
            git(main, "add", "a.txt")
            git(main, "commit", "-m", "base")
            bare = base / "origin.git"
            subprocess.check_call(["git", "init", "--bare", str(bare)], stdout=subprocess.DEVNULL)
            git(main, "remote", "add", "origin", str(bare))
            git(main, "push", "origin", "HEAD:refs/heads/main")
            root = base / "proxy-worktrees"
            root.mkdir()

            def add(name: str) -> Path:
                path = root / name
                subprocess.check_call(
                    ["git", "-C", str(main), "worktree", "add", "--detach", str(path), "HEAD"],
                    stdout=subprocess.DEVNULL,
                )
                return path

            open_wt = add("wt-open")
            live_wt = add("wt-live")
            closed = add("wt-closed")
            (closed / "wip.txt").write_text("KEEP-ME-WIP\n")
            git(closed, "add", "wip.txt")
            git(closed, "commit", "-m", "wip")
            (closed / "wip.txt").write_text("KEEP-ME-WIP\nextra\n")
            outside = base / "outside"
            outside.mkdir()
            os.symlink(outside, root / "wt-link")
            (root / ".source.git").mkdir()
            (root / ".source.git" / "HEAD").write_text("ref: refs/heads/main\n")
            pushed: list[tuple[str, str]] = []

            def push(path: str, ref: str) -> str:
                pushed.append((os.path.basename(path), ref))
                return ref

            def link(path: str, _is_wt: bool):
                name = os.path.basename(path)
                if name == "wt-open":
                    return "open", ["PR#9:OPEN"], ""
                if name == "wt-closed":
                    return "closed", ["ISSUE#8:CLOSED"], ""
                return "none", [], ""

            now = time.mktime((2026, 12, 2, 12, 0, 0, 0, 0, -1))
            patch_dir = base / "patches"
            report = MODULE.cleanup_proxy_lane_worktrees(
                apply=True, root=str(root), now=now, ps_text="claude --name wt-live \n",
                link_fn=link, push_fn=push, patch_dir=str(patch_dir), measure=False, read_ps=False,
            )
            self.assertIsNone(report["error"])
            self.assertTrue(open_wt.is_dir(), "open PR worktree was removed")
            self.assertTrue(live_wt.is_dir(), "live lane worktree was removed")
            self.assertFalse(closed.exists(), "closed-issue worktree was kept")
            self.assertTrue((root / ".source.git" / "HEAD").is_file())
            self.assertTrue((root / "wt-link").is_symlink())
            self.assertTrue(outside.is_dir())
            self.assertTrue(root.is_dir())
            self.assertEqual([os.path.basename(row["path"]) for row in report["removed"]], ["wt-closed"])
            self.assertEqual(pushed, [("wt-closed", "pm-park/wt-closed-20261202")])
            patches = list(patch_dir.glob("*.patch"))
            self.assertEqual(len(patches), 1)
            text = patches[0].read_text()
            self.assertIn("KEEP-ME-WIP", text)
            self.assertIn("extra", text)

    def test_push_failure_keeps_the_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            main = base / "main-repo"
            main.mkdir()
            git(main, "init")
            git(main, "config", "user.email", "prune-test@example.com")
            git(main, "config", "user.name", "prune-test")
            (main / "a.txt").write_text("base\n")
            git(main, "add", "a.txt")
            git(main, "commit", "-m", "base")
            root = base / "proxy-worktrees"
            root.mkdir()
            path = root / "wt-fail"
            subprocess.check_call(
                ["git", "-C", str(main), "worktree", "add", "--detach", str(path), "HEAD"],
                stdout=subprocess.DEVNULL,
            )
            (path / "only.txt").write_text("local\n")
            git(path, "add", "only.txt")
            git(path, "commit", "-m", "local")

            def boom(_path: str, _ref: str) -> str:
                raise RuntimeError("origin refused")

            report = MODULE.cleanup_proxy_lane_worktrees(
                apply=True, root=str(root), now=1_700_000_000, ps_text="",
                link_fn=lambda *_a: ("none", [], ""), push_fn=boom, patch_dir=str(base / "patches"),
                measure=False, read_ps=False,
            )
            self.assertTrue(path.is_dir())
            self.assertTrue(any(row["reason"].startswith("push-failed") for row in report["kept"]))
            self.assertEqual(report["removed"], [])

    def test_bad_root_deletes_nothing(self) -> None:
        report = MODULE.cleanup_proxy_lane_worktrees(
            apply=True, root="/", ps_text="", read_ps=False, measure=False,
            link_fn=lambda *_a: ("none", [], ""),
        )
        self.assertEqual(report["error"], "bad-root")
        self.assertEqual(report["removed"], [])


if __name__ == "__main__":
    unittest.main()

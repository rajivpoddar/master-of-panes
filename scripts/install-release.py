#!/usr/bin/env python3
"""Stage, atomically activate, check, and roll back a MoP release.

This is deployment plumbing only.  It owns no MoP slot, session, or PM state.
The only persistent files it creates are immutable release payloads and a
rollback bundle for files explicitly supplied by the inventory.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterable


SCHEMA = "master_of_panes_release"
MANIFEST = "RELEASE_MANIFEST.json"
ROLLBACK_MANIFEST = "ROLLBACK_MANIFEST.json"
# A bundle holding this file beside its manifest is evidence only: restore refuses.
UNSAFE_RESTORE_MARKER = "UNSAFE_FOR_RESTORE.json"
SHARED_ASSET_MANIFEST = "scripts/pm/shared-assets/manifest.json"
RUNTIME_ONLY_RECORD = "RUNTIME_ONLY.json"
EXIT_RUNTIME_PATHS = {"src/hooks.ts", "src/relay.ts", "src/health.ts"}
PROTECTED_NAMES = {".git"}
# These files are part of the running service contract, not optional payload.
# Keep the list deliberately narrow so release packaging remains additive.
REQUIRED_RUNTIME_FILES = {
    "dist/server.js": 0o644,
    "scripts/release-slot-reset-and-ack.py": 0o755,
}


class InstallerError(RuntimeError):
    pass


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def file_record(path: Path, relative: str) -> dict[str, Any]:
    metadata = path.lstat()
    mode = stat.S_IMODE(metadata.st_mode)
    if stat.S_ISLNK(metadata.st_mode):
        return {"path": relative, "kind": "symlink", "mode": mode, "target": os.readlink(path)}
    if not stat.S_ISREG(metadata.st_mode):
        raise InstallerError(f"unsupported non-file payload: {path}")
    return {"path": relative, "kind": "file", "mode": mode, "sha256": sha256(path)}


WRITE_BITS = 0o222


def _release_mode(mode: int) -> int:
    """A staged release is locked read-only, so release-side mode checks ignore the write bits."""
    return mode & ~WRITE_BITS


def _same_release_record(observed: dict[str, Any], expected: dict[str, Any]) -> bool:
    def normalized(record: dict[str, Any]) -> dict[str, Any]:
        return {**record, "mode": _release_mode(record["mode"])} if isinstance(record.get("mode"), int) else record
    return normalized(observed) == normalized(expected)


def _chmod_tree(root: Path, *, clear: int = 0, add: int = 0) -> None:
    """Clear or add permission bits on every non-symlink entry under root (children before their directory)."""
    def change(path: str) -> None:
        mode = stat.S_IMODE(os.lstat(path).st_mode)
        os.chmod(path, (mode & ~clear) | add)
    if add:  # a directory must be writable/searchable before its children can be reached or removed
        if not os.path.islink(root):
            change(str(root))
        for directory, subdirectories, files in os.walk(root, followlinks=False):
            for name in [*subdirectories, *files]:
                full = os.path.join(directory, name)
                if not os.path.islink(full):
                    change(full)
        return
    for directory, subdirectories, files in os.walk(root, topdown=False, followlinks=False):
        for name in files:
            full = os.path.join(directory, name)
            if not os.path.islink(full):
                change(full)
        change(directory)


def lock_release(release_dir: Path) -> None:
    """Make a staged release read-only (chmod -R a-w) so no lane can mutate a live release in place."""
    _chmod_tree(release_dir, clear=WRITE_BITS)


def unlock_release(release_dir: Path) -> None:
    """Restore owner write so a locked release can be deleted (prune-releases)."""
    _chmod_tree(release_dir, add=0o200)


def _safe_relative(value: str) -> Path:
    candidate = Path(value)
    if candidate.is_absolute() or ".." in candidate.parts or any(part in PROTECTED_NAMES for part in candidate.parts):
        raise InstallerError(f"unsafe relative path: {value}")
    return candidate


def _run(
    command: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(command, cwd=cwd, env=env, text=True, capture_output=True, check=True)
    except FileNotFoundError as exc:
        raise InstallerError(f"required command is unavailable: {command[0]}") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip().splitlines()[-1:] or ["command failed"]
        raise InstallerError(f"command failed: {' '.join(command)}: {detail[0]}") from exc


def assert_clean_source(repo: Path, candidate: str) -> str:
    observed = _run(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()
    if observed != candidate:
        raise InstallerError(f"source candidate drift: expected={candidate} actual={observed}")
    dirty = _run(["git", "status", "--porcelain=v1"], cwd=repo).stdout
    if dirty:
        raise InstallerError("source repository is dirty")
    return _run(["git", "rev-parse", "HEAD^{tree}"], cwd=repo).stdout.strip()


def _copy_payload(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    metadata = source.lstat()
    if stat.S_ISLNK(metadata.st_mode):
        os.symlink(os.readlink(source), destination)
    elif stat.S_ISREG(metadata.st_mode):
        shutil.copy2(source, destination, follow_symlinks=False)
    else:
        raise InstallerError(f"tracked path is not a file or symlink: {source}")


def _tracked_paths(repo: Path) -> list[str]:
    output = _run(["git", "ls-files", "-z"], cwd=repo).stdout
    return [value for value in output.split("\0") if value]


def _write_json(path: Path, value: dict[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600 if "ROLLBACK" in path.name else 0o644)
    with temporary.open("rb") as handle:
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _payload_records(root: Path, paths: Iterable[str]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for relative in sorted(paths):
        safe = _safe_relative(relative)
        path = root / safe
        if path.exists() or path.is_symlink():
            records.append(file_record(path, relative))
    return records


def _verify_required_runtime_files(root: Path, records: Iterable[dict[str, Any]] | None = None) -> None:
    """Refuse a release that cannot service the running MoP contract."""
    indexed = {record.get("path"): record for record in records or []}
    for relative, expected_mode in REQUIRED_RUNTIME_FILES.items():
        path = root / _safe_relative(relative)
        if not path.is_file() or path.is_symlink():
            raise InstallerError(f"required runtime file is missing or unsafe: {path}")
        observed = file_record(path, relative)
        if _release_mode(observed["mode"]) != _release_mode(expected_mode):
            raise InstallerError(
                f"required runtime file mode mismatch: {path} expected={oct(expected_mode)} actual={oct(observed['mode'])}"
            )
        if records is not None and not _same_release_record(observed, indexed.get(relative) or {}):
            raise InstallerError(f"required runtime file is absent from release manifest: {path}")


CLAUDE_PLUGIN_CACHE = Path.home() / ".claude" / "plugins" / "cache"


def refuse_claude_plugin_cache(path: Path, *, label: str) -> None:
    """Claude Code garbage-collects its plugin cache on relaunch.

    On 2026-10-03 a relaunch removed the whole releases/ tree (active release
    included) from under the running server.  Releases and the current pointer
    must live in a MoP-owned root such as ~/.local/share/master-of-panes.
    """
    # Check the literal path AND its symlink-resolved destination (parents
    # included), so an alias outside the cache that resolves into it is refused.
    absolute = Path(os.path.abspath(os.path.expanduser(str(path))))
    resolved = Path(os.path.realpath(absolute))
    caches = {CLAUDE_PLUGIN_CACHE, Path(os.path.realpath(CLAUDE_PLUGIN_CACHE))}
    for candidate in (absolute, resolved):
        if any(candidate == cache or cache in candidate.parents for cache in caches):
            raise InstallerError(
                f"{label} must not live in the Claude Code plugin cache (it is garbage-collected): "
                f"{absolute} -> {resolved}"
            )


def service_node(service: str, requested: str | None = None) -> str:
    if not re.fullmatch(r"[A-Za-z0-9._-]+", service):
        raise InstallerError("invalid service name")
    plist_path = Path.home() / "Library/LaunchAgents" / f"{service}.plist"
    try:
        with plist_path.open("rb") as handle:
            arguments = plistlib.load(handle).get("ProgramArguments", [])
        node = Path(arguments[0]).resolve(strict=True)
        if requested and Path(requested).resolve(strict=True) != node:
            raise InstallerError("--node-bin differs from the launchd service runtime")
    except (OSError, ValueError, IndexError, TypeError, plistlib.InvalidFileException) as exc:
        raise InstallerError(f"cannot determine service Node runtime from {plist_path}") from exc
    return str(node)


def verify_native_runtime(release: Path, node_bin: str) -> None:
    _run([node_bin, "-e", "const D=require('./node_modules/better-sqlite3'); new D(':memory:').close()"], cwd=release)


def stage_release(
    *,
    repo: Path,
    candidate: str,
    base: str,
    patch_id: str,
    release_root: Path,
    bun: str = "bun",
    node_bin: str | None = None,
    current: Path | None = None,
    shared_target_root: Path | None = None,
    accept_overwrite: Iterable[str] = (),
    runtime_only: bool = False,
    expected_old: Path | None = None,
    preimage_bundle: Path | None = None,
) -> dict[str, Any]:
    tree = assert_clean_source(repo, candidate)
    if runtime_only:
        if not current or not expected_old or not preimage_bundle or accept_overwrite:
            raise InstallerError("runtime-only stage requires current, expected-old, private preimage bundle; no overwrite")
        _assert_runtime_scope(repo, candidate, base, current, expected_old)
    else:
        assert_no_live_drift(
            active_release=_active_release(current if current is not None else release_root.parent / "current"),
            candidate_root=repo,
            target_root=shared_target_root,
            accept_overwrite=accept_overwrite,
        )
    if not node_bin:
        raise InstallerError("stage requires --node-bin for the pinned native runtime rebuild")
    release_root.mkdir(parents=True, exist_ok=True)
    release_dir = release_root / candidate
    if release_dir.exists() or release_dir.is_symlink():
        manifest_path = release_dir / MANIFEST
        if not manifest_path.is_file():
            raise InstallerError(f"release path exists without manifest: {release_dir}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("commit") != candidate or manifest.get("tree") != tree:
            raise InstallerError("existing release manifest does not bind the candidate")
        if bool(manifest.get("runtime_only")) != runtime_only:
            raise InstallerError("existing release has a different install scope")
        if runtime_only:
            _verify_runtime_preimages(release_dir, expected_old, shared_target_root)
        verify_native_runtime(release_dir, node_bin)
        return {"status": "ALREADY_STAGED", "release_dir": str(release_dir), "manifest": manifest}

    runtime_record = _capture_runtime_preimages(repo, expected_old, shared_target_root, preimage_bundle) if runtime_only else None
    temporary = Path(tempfile.mkdtemp(prefix=f".{candidate}.", dir=release_root))
    try:
        for relative in _tracked_paths(repo):
            safe = _safe_relative(relative)
            _copy_payload(repo / safe, temporary / safe)
        # Native dependencies are rebuilt explicitly below with the pinned
        # runtime.  Letting Bun run lifecycle scripts here can select the
        # host Node ABI before that check, producing an unusable release.
        _run([bun, "install", "--frozen-lockfile", "--ignore-scripts"], cwd=temporary)
        _run([bun, "run", "build"], cwd=temporary)
        node_modules = temporary / "node_modules"
        node_path = Path(node_bin).resolve(strict=True)
        npm_bin = node_path.with_name("npm")
        if not npm_bin.is_file():
            raise InstallerError(f"matching npm binary is missing beside node: {npm_bin}")
        environment = dict(os.environ)
        environment["PATH"] = str(node_path.parent) + os.pathsep + environment.get("PATH", "")
        _run([str(npm_bin), "rebuild", "better-sqlite3", "--no-audit", "--no-fund"], cwd=temporary, env=environment)
        verify_native_runtime(temporary, str(node_path))
        tracked = _tracked_paths(repo)
        generated = [str(path.relative_to(temporary)) for path in (temporary / "dist").rglob("*") if path.is_file()]
        if runtime_record is not None:
            _write_json(temporary / RUNTIME_ONLY_RECORD, runtime_record)
            _verify_runtime_preimages(temporary, expected_old, shared_target_root)
            generated.append(RUNTIME_ONLY_RECORD)
        dependencies = [
            str(path.relative_to(temporary))
            for path in node_modules.rglob("*")
            if path.is_file() or path.is_symlink()
        ]
        _verify_required_runtime_files(temporary)
        files = _payload_records(temporary, [*tracked, *generated, *dependencies])
        shared_metadata: dict[str, Any] | None = None
        if (temporary / SHARED_ASSET_MANIFEST).is_file():
            shared = _load_shared_manifest(temporary)
            shared_metadata = {
                "manifest": SHARED_ASSET_MANIFEST,
                "sha256": sha256(temporary / SHARED_ASSET_MANIFEST),
                "entry_count": len(shared["entries"]),
            }
        manifest = {
            "schema": SCHEMA,
            "version": 1,
            "commit": candidate,
            "tree": tree,
            "base": base,
            "stable_patch_id": patch_id,
            "source_repo": str(repo),
            "files": files,
        }
        if shared_metadata is not None:
            manifest["shared_assets"] = shared_metadata
        if runtime_record is not None:
            manifest["runtime_only"] = True
        _write_json(temporary / MANIFEST, manifest)
        os.replace(temporary, release_dir)
        temporary = Path()
        lock_release(release_dir)
        return {"status": "STAGED", "release_dir": str(release_dir), "manifest": manifest}
    finally:
        if temporary != Path() and temporary.exists():
            shutil.rmtree(temporary)


def verify_staged(*, repo: Path, release_dir: Path, candidate: str) -> dict[str, Any]:
    tree = assert_clean_source(repo, candidate)
    manifest_path = release_dir / MANIFEST
    if not manifest_path.is_file():
        raise InstallerError(f"staged manifest missing: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("commit") != candidate or manifest.get("tree") != tree:
        raise InstallerError("staged manifest candidate/tree mismatch")
    _verify_required_runtime_files(release_dir, manifest.get("files", []))
    shared_manifest_path = release_dir / SHARED_ASSET_MANIFEST
    if shared_manifest_path.is_file():
        shared = _load_shared_manifest(release_dir)
        metadata = manifest.get("shared_assets")
        expected = {
            "manifest": SHARED_ASSET_MANIFEST,
            "sha256": sha256(shared_manifest_path),
            "entry_count": len(shared["entries"]),
        }
        if metadata != expected:
            raise InstallerError("staged shared asset metadata mismatch")
    for record in manifest.get("files", []):
        path = release_dir / _safe_relative(record["path"])
        if not (path.exists() or path.is_symlink()):
            raise InstallerError(f"staged file missing: {path}")
        observed = file_record(path, record["path"])
        if not _same_release_record(observed, record):
            raise InstallerError(f"staged digest/mode/link mismatch: {path}")
    return manifest


def _assert_runtime_scope(repo: Path, candidate: str, base: str, current: Path, old: Path) -> None:
    if not re.fullmatch(r"[0-9a-f]{40}", base) or old.resolve().name != base or current.resolve() != old.resolve():
        raise InstallerError("runtime-only base must be the exact current immutable release")
    _run(["git", "merge-base", "--is-ancestor", base, candidate], cwd=repo)
    changed = _run(["git", "diff", "--name-only", base, candidate], cwd=repo).stdout.splitlines()
    if any(path not in EXIT_RUNTIME_PATHS and path != "scripts/install-release.py" and not path.startswith("test/") for path in changed):
        raise InstallerError("runtime-only candidate exceeds the three exit runtime paths and installer/tests")
    if not set(changed).intersection(EXIT_RUNTIME_PATHS):
        raise InstallerError("runtime-only candidate has no exit runtime correction")
    if sha256(repo / SHARED_ASSET_MANIFEST) != sha256(old / SHARED_ASSET_MANIFEST):
        raise InstallerError("runtime-only candidate changes the shared manifest")


def _runtime_targets(release: Path, target_root: Path | None) -> list[Path]:
    return sorted({_shared_target_path(name, target_root) for entry in _load_shared_manifest(release)["entries"]
                   for name in _shared_entry_targets(entry)})


def _runtime_record(path: Path) -> dict[str, Any]:
    try:
        path.lstat()
    except FileNotFoundError:
        return {"path": str(path), "present": False}
    return {**file_record(path, str(path)), "present": True}


def _capture_runtime_preimages(release: Path, old: Path, target_root: Path | None, bundle: Path) -> dict[str, Any]:
    targets = _runtime_targets(old, target_root)
    before = [_runtime_record(path) for path in targets]
    backup = create_rollback_bundle(targets, bundle)
    captured = [{key: value for key, value in entry.items() if key != "payload"} for entry in backup["entries"]]
    if captured != before or [_runtime_record(path) for path in targets] != before:
        raise InstallerError("runtime-only shared preimage changed during capture; backup retained")
    record = {"schema": "mop_exit_runtime_only", "version": 1, "baseline": str(old.resolve()),
              "shared_manifest_sha256": sha256(old / SHARED_ASSET_MANIFEST), "targets": before,
              "private_preimage_bundle": str(bundle.resolve())}
    _write_json(bundle / RUNTIME_ONLY_RECORD, record)
    return record


def _verify_runtime_preimages(release: Path, old: Path, target_root: Path | None) -> dict[str, Any]:
    try:
        return _read_runtime_preimages(release, old, target_root)
    except InstallerError:
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise InstallerError(f"runtime-only preimage evidence unavailable: {type(exc).__name__}") from exc


def _read_runtime_preimages(release: Path, old: Path, target_root: Path | None) -> dict[str, Any]:
    record = json.loads((release / RUNTIME_ONLY_RECORD).read_text())
    if record.get("schema") != "mop_exit_runtime_only" or record.get("version") != 1 or record.get("baseline") != str(old.resolve()):
        raise InstallerError("runtime-only baseline record mismatch")
    if record.get("shared_manifest_sha256") != sha256(old / SHARED_ASSET_MANIFEST) or sha256(release / SHARED_ASSET_MANIFEST) != sha256(old / SHARED_ASSET_MANIFEST):
        raise InstallerError("runtime-only shared manifest changed")
    expected = record.get("targets")
    actual = [_runtime_record(path) for path in _runtime_targets(old, target_root)]
    if expected != actual:
        raise InstallerError("runtime-only shared preimage changed; preserve newer bytes and refuse")
    bundle = Path(record["private_preimage_bundle"])
    backup = json.loads((bundle / ROLLBACK_MANIFEST).read_text())
    if [{key: value for key, value in entry.items() if key != "payload"} for entry in backup["entries"]] != expected:
        raise InstallerError("runtime-only backup manifest mismatch")
    for entry in backup["entries"]:
        if entry.get("present"):
            _assert_rollback_payload(bundle / entry["payload"], _rollback_entry_expected(entry))
    return record


def _load_shared_manifest(release_dir: Path) -> dict[str, Any]:
    """Validate the deterministic, additive shared-operational mapping."""
    path = release_dir / SHARED_ASSET_MANIFEST
    if not path.is_file() or path.is_symlink():
        raise InstallerError(f"shared asset manifest missing: {path}")
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise InstallerError(f"shared asset manifest is not valid JSON: {path}") from exc
    if manifest.get("schema") != "mop_shared_operational_assets" or manifest.get("version") != 1:
        raise InstallerError("unsupported shared asset manifest schema")
    entries = manifest.get("entries")
    if not isinstance(entries, list) or entries != sorted(entries, key=lambda item: item.get("source_path", "")):
        raise InstallerError("shared asset entries must be a deterministic sorted list")
    targets: set[str] = set()
    sources: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise InstallerError("shared asset entry is not an object")
        source = entry.get("source_path")
        target = entry.get("canonical_target")
        additional_targets = entry.get("additional_targets", [])
        digest = entry.get("sha256")
        mode = entry.get("mode")
        if (
            not isinstance(source, str)
            or not isinstance(target, str)
            or not isinstance(additional_targets, list)
            or not all(isinstance(value, str) for value in additional_targets)
            or not isinstance(digest, str)
        ):
            raise InstallerError("shared asset entry is incomplete")
        source_path = release_dir / Path(SHARED_ASSET_MANIFEST).parent / _safe_relative(source)
        if not source_path.is_file() or source_path.is_symlink():
            raise InstallerError(f"shared asset source is not a regular file: {source}")
        if source in sources:
            raise InstallerError(f"duplicate shared asset source: {source}")
        sources.add(source)
        for target_value in [target, *additional_targets]:
            target_path = Path(target_value)
            if not target_path.is_absolute() or target_path in {Path("/"), Path.home()} or ".." in target_path.parts:
                raise InstallerError(f"shared asset target is too broad: {target_value}")
            if target_value in targets:
                raise InstallerError(f"duplicate shared asset target: {target_value}")
            targets.add(target_value)
        if not isinstance(mode, int) or mode < 0 or mode > 0o777:
            raise InstallerError(f"invalid shared asset mode: {target}")
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise InstallerError(f"invalid shared asset digest: {target}")
        if sha256(source_path) != digest or _release_mode(stat.S_IMODE(source_path.stat().st_mode)) != _release_mode(mode):
            raise InstallerError(f"shared asset source digest/mode mismatch: {source}")
        if entry.get("dependency_status") != "closed" or entry.get("dependencies") != []:
            raise InstallerError(f"shared asset dependency closure is unresolved: {source}")
    compatibility = manifest.get("rollback_compatibility", [])
    if not isinstance(compatibility, list):
        raise InstallerError("rollback compatibility entries must be a list")
    compatibility_targets: set[str] = set()
    for entry in compatibility:
        if not isinstance(entry, dict):
            raise InstallerError("rollback compatibility entry is not an object")
        source = entry.get("source_path")
        target = entry.get("canonical_target")
        digest = entry.get("sha256")
        mode = entry.get("mode")
        if not isinstance(source, str) or not isinstance(target, str) or not isinstance(digest, str):
            raise InstallerError("rollback compatibility entry is incomplete")
        source_path = release_dir / Path(SHARED_ASSET_MANIFEST).parent / _safe_relative(source)
        if not source_path.is_file() or source_path.is_symlink():
            raise InstallerError(f"rollback compatibility source is not a regular file: {source}")
        target_path = Path(target)
        if not target_path.is_absolute() or target_path in {Path("/"), Path.home()} or ".." in target_path.parts:
            raise InstallerError(f"rollback compatibility target is too broad: {target}")
        if target in targets or target in compatibility_targets:
            raise InstallerError(f"duplicate shared asset target: {target}")
        compatibility_targets.add(target)
        if not isinstance(mode, int) or mode < 0 or mode > 0o777:
            raise InstallerError(f"invalid rollback compatibility mode: {target}")
        preimage_modes = entry.get("preimage_modes", [mode])
        if (
            not isinstance(preimage_modes, list)
            or not preimage_modes
            or any(not isinstance(value, int) or value < 0 or value > 0o777 for value in preimage_modes)
            or sorted(set(preimage_modes)) != preimage_modes
            or mode not in preimage_modes
        ):
            raise InstallerError(f"invalid rollback compatibility preimage modes: {target}")
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise InstallerError(f"invalid rollback compatibility digest: {target}")
        if sha256(source_path) != digest or _release_mode(stat.S_IMODE(source_path.stat().st_mode)) != _release_mode(mode):
            raise InstallerError(f"rollback compatibility source digest/mode mismatch: {source}")
    inventory = manifest.get("inventory")
    if not isinstance(inventory, dict) or inventory.get("selected_count") != len(entries):
        raise InstallerError("shared asset inventory count mismatch")
    return manifest


def _shared_target_path(target: str, target_root: Path | None) -> Path:
    path = Path(target)
    if target_root is None:
        return path
    if not target_root.is_absolute() or target_root in {Path("/"), Path.home()}:
        raise InstallerError(f"shared asset target root is too broad: {target_root}")
    return target_root / path.relative_to("/")


def _shared_entry_targets(entry: dict[str, Any]) -> list[str]:
    """Return the one source payload's explicitly mapped canonical targets."""
    return [entry["canonical_target"], *entry.get("additional_targets", [])]


def _validate_compatibility_preimage(target: Path, entry: dict[str, Any]) -> None:
    """Only an absent or exact validator may be replaced during rollback."""
    if not (target.exists() or target.is_symlink()):
        return
    if target.is_dir() or target.is_symlink():
        raise InstallerError(f"rollback compatibility target drift: {target}")
    record = file_record(target, str(target))
    preimage_modes = entry.get("preimage_modes", [entry["mode"]])
    expected = {"path": str(target), "kind": "file", "sha256": entry["sha256"]}
    if (
        record.get("path") != expected["path"]
        or record.get("kind") != expected["kind"]
        or record.get("sha256") != expected["sha256"]
        or record.get("mode") not in preimage_modes
    ):
        raise InstallerError(f"rollback compatibility target drift: {target}")


def _fsync_directory(path: Path) -> None:
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError as exc:
        raise InstallerError(f"cannot open directory for fsync: {path}") from exc
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _read_shared_entries(root: Path | None) -> list[dict[str, Any]]:
    """Lightweight read of a shared-asset manifest's entries (no validation)."""
    if root is None:
        return []
    path = root / SHARED_ASSET_MANIFEST
    if not path.is_file():
        return []
    try:
        entries = json.loads(path.read_text(encoding="utf-8")).get("entries", [])
    except (OSError, json.JSONDecodeError) as exc:
        raise InstallerError(f"shared asset manifest is not valid JSON: {path}") from exc
    return [entry for entry in entries if isinstance(entry, dict)]


def _active_release(current: Path | None) -> Path | None:
    if current is None or not (current.exists() or current.is_symlink()):
        return None
    try:
        return current.resolve(strict=True)
    except OSError:
        return None


def _shared_baseline(active_release: Path | None) -> dict[str, str] | None:
    """Target -> sha the ACTIVE release installed; None when that identity is unknown."""
    if active_release is None or not (active_release / SHARED_ASSET_MANIFEST).is_file():
        return None
    baseline: dict[str, str] = {}
    for entry in _read_shared_entries(active_release):
        for target_name in _shared_entry_targets(entry):
            baseline[target_name] = entry.get("sha256", "")
    return baseline


def live_drift_report(
    *,
    active_release: Path | None,
    candidate_root: Path | None,
    target_root: Path | None,
    accept_overwrite: Iterable[str] = (),
) -> dict[str, Any]:
    """Classify every deployed shared-asset target before anything is overwritten.

    A deployed target is acceptable when it is absent, equals the sha the ACTIVE
    release installed, equals the candidate source sha (already committed), or is
    named in ``accept_overwrite``.  Anything else is drift.  When the active
    identity/manifest is unknown (dangling pointer, missing manifest) there is no
    baseline: every existing non-candidate-equal target is drift.  The candidate
    is never used as the old baseline.

    Returns ``drift`` records plus ``allowed``: target path -> set of digests
    (None = absent) the writer may replace at its last replacement point.
    """
    accepted = {str(Path(value)) for value in accept_overwrite}
    baseline = _shared_baseline(active_release)
    candidate_sha: dict[str, str] = {}
    sources: dict[str, str | None] = {}
    for entry in _read_shared_entries(candidate_root):
        for target_name in _shared_entry_targets(entry):
            candidate_sha[target_name] = entry.get("sha256", "")
            sources[target_name] = entry.get("source_path")
    if baseline is None and candidate_root is None:
        raise InstallerError(
            "REFUSE: unknown baseline: the active release identity/shared manifest is missing and no "
            "candidate was given; cannot prove deployed files are unedited"
        )
    if baseline:
        for entry in _read_shared_entries(active_release):
            for target_name in _shared_entry_targets(entry):
                sources.setdefault(target_name, entry.get("source_path"))
    # A retired, relocated home copy may hold the declared preimage (a synced live edit).
    relocated_sha: dict[str, str] = {}
    if candidate_root is not None and active_release is not None:
        old_records = {name: {"sha256": entry.get("sha256", ""), "mode": entry.get("mode")}
                       for entry in _read_shared_entries(active_release) for name in _shared_entry_targets(entry)}
        new_digests = {name: (entry.get("sha256", ""), entry.get("mode"))
                       for entry in _read_shared_entries(candidate_root) for name in _shared_entry_targets(entry)}
        try:
            relocated_sha = {name: record["sha256"] for name, record in
                             _relocation_records(candidate_root, old_records, set(new_digests), new_digests).items()}
        except InstallerError:
            relocated_sha = {}
    drift: list[dict[str, Any]] = []
    allowed: dict[str, set[str | None]] = {}
    for target_name in sorted(set(candidate_sha) | set(baseline or {})):
        target = _shared_target_path(target_name, target_root)
        active_sha = (baseline or {}).get(target_name)
        deployed = _current_digest(target)
        permitted: set[str | None] = {None}
        for digest in (active_sha, candidate_sha.get(target_name), relocated_sha.get(target_name)):
            if digest:
                permitted.add(digest)
        if deployed is not None and (target_name in accepted or str(target) in accepted):
            permitted.add(deployed)
        allowed[str(target)] = permitted
        if deployed not in permitted:
            drift.append(
                {
                    "target": target_name,
                    "deployed_path": str(target),
                    "source_path": sources.get(target_name),
                    "deployed_sha256": deployed,
                    "active_sha256": active_sha,
                    "baseline": "known" if baseline is not None else "unknown",
                }
            )
    return {"drift": drift, "allowed": allowed, "baseline_known": baseline is not None}


def detect_live_drift(**kwargs: Any) -> list[dict[str, Any]]:
    return live_drift_report(**kwargs)["drift"]


def assert_no_live_drift(**kwargs: Any) -> dict[str, set[str | None]]:
    """Refuse on drift; return the per-target allowed preimages for the writer."""
    report = live_drift_report(**kwargs)
    drift = report["drift"]
    if drift:
        lines = "; ".join(
            f"{item['target']} deployed={item['deployed_sha256']} active={item['active_sha256']}"
            f" baseline={item['baseline']}"
            for item in drift
        )
        raise InstallerError(
            f"REFUSE: live drift ({len(drift)} file(s)): {lines}. Run drift-check --sync-drift --repo <worktree>, "
            "commit the synced files to main, then rerun; or pass --accept-overwrite <target> per file."
        )
    return report["allowed"]


def _file_preimage(path: Path) -> dict[str, Any]:
    metadata = path.lstat()
    return {**file_record(path, str(path)), "dev": metadata.st_dev, "ino": metadata.st_ino,
            "mtime_ns": metadata.st_mtime_ns, "ctime_ns": metadata.st_ctime_ns,
            "address": os.path.realpath(path.parent) + "/" + path.name}


def _validate_receiver_path(repo: Path, path: Path) -> None:
    relative = path.relative_to(repo)
    if any((repo / Path(*relative.parts[:n])).is_symlink() for n in range(1, len(relative.parts) + 1)):
        raise InstallerError(f"REFUSE: selected receiving path has symlink ancestry: {path}")
    if not path.is_file():
        raise InstallerError(f"REFUSE: selected receiving path is not a regular file: {path}")


def _committed_receiver_digest(repo: Path, receiver: Path, held_digest: str | None) -> str | None:
    if not (repo / ".git").exists():
        return held_digest
    relative = receiver.relative_to(repo).as_posix()
    record = _run(["git", "ls-tree", "HEAD", "--", relative], cwd=repo).stdout.split()
    if len(record) < 3 or record[0] not in {"100644", "100755"}:
        return None
    # Read committed bytes, never a locally edited manifest, as the source baseline.
    result = subprocess.run(["git", "cat-file", "blob", record[2]], cwd=repo, capture_output=True, check=True)
    return hashlib.sha256(result.stdout).hexdigest()


def sync_live_drift(*, repo: Path, drift: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copy drifted deployed files back into the source tree and update manifest digests.

    Every selected receiver (source file) and alias is validated BEFORE any write:
    one deployed version per source, the receiver must still hold committed/active
    bytes or already equal the deployed bytes, and the deployed bytes are snapshotted
    and re-hashed.  Unselected/unrelated files in the tree are never touched.
    """
    manifest_path = repo / SHARED_ASSET_MANIFEST
    _validate_receiver_path(repo, manifest_path)
    manifest_preimage = _file_preimage(manifest_path)
    manifest_bytes = manifest_path.read_bytes()
    manifest = json.loads(manifest_bytes.decode("utf-8"))
    by_target: dict[str, dict[str, Any]] = {}
    for entry in manifest.get("entries", []):
        for target_name in _shared_entry_targets(entry):
            by_target[target_name] = entry
    plan: dict[str, tuple[dict[str, Any], bytes, str, dict[str, Any]]] = {}
    deployed_paths: dict[str, list[str]] = {}
    for item in drift:
        entry = by_target.get(item["target"])
        if entry is None:
            raise InstallerError(f"REFUSE: drifted target is not in the source manifest: {item['target']}")
        if item.get("deployed_sha256") is None:
            raise InstallerError(f"REFUSE: drifted target vanished: {item['target']}")
        source = entry["source_path"]
        data = Path(item["deployed_path"]).read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest != item["deployed_sha256"]:
            raise InstallerError(f"REFUSE: deployed file changed during sync: {item['target']}")
        if source in plan and plan[source][2] != digest:
            raise InstallerError(f"REFUSE: conflicting live edits for one source across alias targets: {source}")
        receiver = repo / Path(SHARED_ASSET_MANIFEST).parent / _safe_relative(source)
        _validate_receiver_path(repo, receiver)
        receiver_preimage = _file_preimage(receiver)
        receiver_digest = receiver_preimage.get("sha256")
        baseline_digest = _committed_receiver_digest(repo, receiver, item.get("active_sha256"))
        if receiver_digest != digest and (baseline_digest is None or receiver_digest != baseline_digest):
            raise InstallerError(
                f"REFUSE: receiving source has uncommitted edits: {receiver} has={receiver_digest} "
                f"committed_or_held={baseline_digest} deployed={digest}"
            )
        plan[source] = (entry, data, digest, receiver_preimage)
        deployed_paths.setdefault(source, []).append(item["deployed_path"])
    synced: list[dict[str, Any]] = []
    for source, (entry, data, digest, receiver_preimage) in sorted(plan.items()):
        destination = repo / Path(SHARED_ASSET_MANIFEST).parent / _safe_relative(source)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(f".{destination.name}.sync.{os.getpid()}.tmp")
        try:
            temporary.write_bytes(data)
            os.chmod(temporary, entry["mode"])
            _before_sync_write_hook(destination)
            _validate_receiver_path(repo, destination)
            if _file_preimage(destination) != receiver_preimage:
                raise InstallerError(
                    f"REFUSE: receiving source changed during sync: {destination}; kept the fresh bytes "
                    f"(synced so far: {[item['source_path'] for item in synced]})"
                )
            os.replace(temporary, destination)
        finally:
            if temporary.exists() or temporary.is_symlink():
                temporary.unlink()
        entry["sha256"] = digest
        synced.append({"source_path": source, "sha256": digest})
    if synced:
        _write_json_preserving_mode(manifest_path, manifest, expected_preimage=manifest_preimage)
    # Post-write proof: source bytes == manifest digest == deployed bytes, or fail.
    written = {entry.get("source_path"): entry.get("sha256") for entry in json.loads(manifest_path.read_text("utf-8")).get("entries", [])}
    mismatches = []
    for source, (_, _, digest, _) in sorted(plan.items()):
        destination = repo / Path(SHARED_ASSET_MANIFEST).parent / _safe_relative(source)
        observed = {"source": _current_digest(destination), "manifest": written.get(source)}
        for index, deployed in enumerate(deployed_paths[source]):
            observed[f"deployed[{index}]"] = _current_digest(Path(deployed))
        if any(value != digest for value in observed.values()):
            mismatches.append(f"{source} expected={digest} observed={observed}")
    if mismatches:
        raise InstallerError("REFUSE: sync-back verification mismatch: " + "; ".join(mismatches))
    return synced


def _write_json_preserving_mode(path: Path, value: dict[str, Any], *, expected_preimage: dict[str, Any]) -> None:
    mode = stat.S_IMODE(path.stat().st_mode)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(temporary, mode)
        _before_sync_write_hook(path)
        if _file_preimage(path) != expected_preimage:
            raise InstallerError(f"REFUSE: source manifest changed during sync: {path}")
        os.replace(temporary, path)
    finally:
        if temporary.exists() or temporary.is_symlink():
            temporary.unlink()


def _before_sync_write_hook(path: Path) -> None:
    """Test seam: called immediately before a sync-back receiver/manifest preimage recheck."""


def _before_replace_hook(target: Path) -> None:
    """Test seam: called immediately before the last-moment preimage check."""


def install_shared_assets(
    *,
    release_dir: Path,
    target_root: Path | None,
    rollback_bundle: Path,
    fail_after: int | None = None,
    allowed_preimages: dict[str, set[str | None]] | None = None,
) -> dict[str, Any]:
    """Atomically install only manifest-listed files; never prune unlisted files.

    Each target is re-hashed at the last replacement point and must still equal
    the preimage captured in the rollback bundle (and, when given, one of the
    drift-gate ``allowed_preimages``).  A target edited after the gate or after
    the backup is refused, and recovery only restores targets this run wrote.
    """
    manifest = _load_shared_manifest(release_dir)
    target_records = [
        (entry, target_name, _shared_target_path(target_name, target_root))
        for entry in manifest["entries"]
        for target_name in _shared_entry_targets(entry)
    ]
    targets = [target for _, _, target in target_records]
    for entry in manifest.get("rollback_compatibility", []):
        _validate_compatibility_preimage(_shared_target_path(entry["canonical_target"], target_root), entry)
    rollback = create_rollback_bundle(targets, rollback_bundle)
    compatibility = manifest.get("rollback_compatibility", [])
    if compatibility:
        rollback_manifest_path = rollback_bundle / ROLLBACK_MANIFEST
        rollback_manifest = json.loads(rollback_manifest_path.read_text(encoding="utf-8"))
        compatibility_records: list[dict[str, Any]] = []
        compatibility_root = rollback_bundle / "compatibility"
        compatibility_root.mkdir(mode=0o700)
        for index, entry in enumerate(compatibility):
            source = release_dir / Path(SHARED_ASSET_MANIFEST).parent / _safe_relative(entry["source_path"])
            payload = compatibility_root / f"{index:04d}"
            _copy_payload(source, payload)
            os.chmod(payload, entry["mode"])
            _fsync_directory(compatibility_root)
            compatibility_records.append(
                {
                    "path": str(_shared_target_path(entry["canonical_target"], target_root)),
                    "kind": "file",
                    "mode": entry["mode"],
                    "preimage_modes": entry.get("preimage_modes", [entry["mode"]]),
                    "sha256": entry["sha256"],
                    "payload": str(payload.relative_to(rollback_bundle)),
                }
            )
        rollback_manifest["compatibility_entries"] = compatibility_records
        _write_json(rollback_manifest_path, rollback_manifest)
    backed_up: dict[str, str | None] = {}
    for record in rollback.get("entries", []):
        backed_up[record["path"]] = record.get("sha256") if record.get("present") else None
    written: dict[str, str] = {}
    staged: list[Path] = []
    replaced = 0
    try:
        for index, (entry, target_name, target) in enumerate(target_records):
            source = release_dir / Path(SHARED_ASSET_MANIFEST).parent / _safe_relative(entry["source_path"])
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_name(f".{target.name}.shared.{os.getpid()}.{index}.tmp")
            if temporary.exists() or temporary.is_symlink():
                temporary.unlink()
            staged.append(temporary)
            with source.open("rb") as source_handle, temporary.open("xb") as destination:
                shutil.copyfileobj(source_handle, destination)
                destination.flush()
                os.fsync(destination.fileno())
            os.chmod(temporary, entry["mode"])
            _before_replace_hook(target)
            current = _current_digest(target)
            if current != backed_up.get(str(target), "<not-backed-up>") or (
                allowed_preimages is not None and current not in allowed_preimages.get(str(target), set())
            ):
                raise InstallerError(
                    f"REFUSE: live drift at replacement: {target} changed after the drift gate/backup "
                    f"(now={current} backup={backed_up.get(str(target))}); kept the fresh bytes"
                )
            os.replace(temporary, target)
            written[str(target)] = entry["sha256"]
            _fsync_directory(target.parent)
            replaced += 1
            observed = file_record(target, target_name)
            expected = {"path": target_name, "kind": "file", "mode": entry["mode"], "sha256": entry["sha256"]}
            if observed != expected:
                raise InstallerError(f"shared asset target readback mismatch: {target}")
            if fail_after is not None and replaced >= fail_after:
                raise InstallerError("injected shared asset installation failure")
        return {
            "status": "SHARED_ASSETS_INSTALLED",
            "count": len(targets),
            "targets": [str(path) for path in targets],
            "rollback_bundle": str(rollback_bundle),
        }
    except Exception as exc:
        restore_rollback_bundle(rollback_bundle, only_if_current=written)
        raise InstallerError(
            f"shared asset installation failed; targets this run wrote were restored, fresh bytes kept: {exc}"
        ) from exc
    finally:
        for temporary in staged:
            if temporary.exists() or temporary.is_symlink():
                temporary.unlink()


def install_one_shared_asset(
    *,
    release_dir: Path,
    target_root: Path | None,
    target_name: str,
    expected_preimage_sha256: str,
    expected_preimage_mode: int,
    rollback_bundle: Path,
) -> dict[str, Any]:
    """Install ONE manifest-listed shared asset bound to a reviewed preimage.

    No blanket overwrite and no drift sync: the fresh deployed bytes and mode must
    equal the reviewed preimage (hash AND mode) or the install refuses and changes
    nothing. The reviewed preimage is backed up into ``rollback_bundle`` (kept), the
    manifest replacement is bound by its manifest digest/mode, and the target is
    re-hashed at the last replacement point. Runtime (pointer) rollback does NOT
    restore this file; recovery is ``restore_rollback_bundle(rollback_bundle)``,
    whose baseline is exactly the reviewed preimage.
    """
    manifest = _load_shared_manifest(release_dir)
    matches = [
        entry for entry in manifest["entries"]
        if target_name in _shared_entry_targets(entry)
    ]
    if len(matches) != 1:
        raise InstallerError(f"REFUSE: {target_name} is not exactly one manifest-listed shared asset")
    entry = matches[0]
    target = _shared_target_path(target_name, target_root)
    if not target.is_file() or target.is_symlink():
        raise InstallerError(f"REFUSE: one-file install target is not a regular file: {target}")
    preimage = file_record(target, target_name)
    if preimage.get("sha256") != expected_preimage_sha256 or preimage.get("mode") != expected_preimage_mode:
        raise InstallerError(
            f"REFUSE: preimage differs from the reviewed value for {target} "
            f"(sha={preimage.get('sha256')} mode={oct(preimage.get('mode', 0))}; "
            f"reviewed sha={expected_preimage_sha256} mode={oct(expected_preimage_mode)}); nothing changed"
        )
    source = release_dir / Path(SHARED_ASSET_MANIFEST).parent / _safe_relative(entry["source_path"])
    create_rollback_bundle([target], rollback_bundle)
    temporary = target.with_name(f".{target.name}.shared.{os.getpid()}.one.tmp")
    written: dict[str, str] = {}
    try:
        if temporary.exists() or temporary.is_symlink():
            temporary.unlink()
        with source.open("rb") as source_handle, temporary.open("xb") as destination:
            shutil.copyfileobj(source_handle, destination)
            destination.flush()
            os.fsync(destination.fileno())
        os.chmod(temporary, entry["mode"])
        if file_record(temporary, target_name).get("sha256") != entry["sha256"]:
            raise InstallerError("one-file replacement does not match its manifest digest")
        _before_replace_hook(target)
        fresh = file_record(target, target_name)
        if fresh != preimage:
            raise InstallerError(
                f"REFUSE: live drift at replacement: {target} changed after the preimage check; kept the fresh bytes"
            )
        os.replace(temporary, target)
        written[str(target)] = entry["sha256"]
        _fsync_directory(target.parent)
        expected = {"path": target_name, "kind": "file", "mode": entry["mode"], "sha256": entry["sha256"]}
        if file_record(target, target_name) != expected:
            raise InstallerError(f"shared asset target readback mismatch: {target}")
    except Exception as exc:
        if written:
            restore_rollback_bundle(rollback_bundle, only_if_current=written)
        raise InstallerError(f"one-file shared install failed; backup kept at {rollback_bundle}: {exc}") from exc
    finally:
        if temporary.exists() or temporary.is_symlink():
            temporary.unlink()
    return {
        "status": "SHARED_ONE_INSTALLED",
        "target": str(target),
        "preimage_sha256": preimage["sha256"],
        "preimage_mode": preimage["mode"],
        "installed_sha256": entry["sha256"],
        "installed_mode": entry["mode"],
        "rollback_bundle": str(rollback_bundle),
    }


def _target_absent(target: Path) -> bool:
    """True only on an affirmative ENOENT; any other lstat failure is UNKNOWN, never absence."""
    try:
        target.lstat()
    except FileNotFoundError:
        return True
    except OSError as exc:
        raise InstallerError(f"REFUSE: shared target absence unknown: {target}: {exc}") from exc
    return False


def _assert_absent_target(target: Path) -> None:
    if not _target_absent(target):
        raise InstallerError(f"REFUSE: new shared target is no longer absent: {target}; kept the fresh bytes")


def create_absent_shared_asset(
    *,
    release_dir: Path,
    target_root: Path | None,
    target_name: str,
    entry: dict[str, Any],
    written: dict[str, str],
) -> dict[str, Any]:
    """Create ONE brand-new shared target that the pinned old manifest never listed.

    Only a target that is affirmatively absent is created; the create is
    ``os.link`` onto a fully written, fsynced, digest-checked temporary file, so it
    can never replace bytes that appear at the last moment (``EEXIST`` refuses and
    the fresh bytes are kept). The path is recorded in ``written`` as soon as the
    link exists, so the caller's recovery (``restore_rollback_bundle`` with
    ``only_if_current``) deletes it again only while it still holds exactly these
    bytes. The captured rollback preimage for the target is ``present: False``.
    """
    target = _shared_target_path(target_name, target_root)
    source = release_dir / Path(SHARED_ASSET_MANIFEST).parent / _safe_relative(entry["source_path"])
    temporary = target.with_name(f".{target.name}.shared.{os.getpid()}.new.tmp")
    expected = {"path": target_name, "kind": "file", "mode": entry["mode"], "sha256": entry["sha256"]}
    try:
        if temporary.exists() or temporary.is_symlink():
            temporary.unlink()
        with source.open("rb") as source_handle, temporary.open("xb") as destination:
            shutil.copyfileobj(source_handle, destination)
            destination.flush()
            os.fsync(destination.fileno())
        os.chmod(temporary, entry["mode"])
        if file_record(temporary, target_name).get("sha256") != entry["sha256"]:
            raise InstallerError("new shared asset does not match its manifest digest")
        _before_replace_hook(target)
        _assert_absent_target(target)
        try:
            os.link(temporary, target)
        except FileExistsError as exc:
            raise InstallerError(
                f"REFUSE: new shared target appeared at creation: {target}; kept the fresh bytes"
            ) from exc
        written[str(target)] = entry["sha256"]
        _fsync_directory(target.parent)
        if file_record(target, target_name) != expected:
            raise InstallerError(f"shared asset target readback mismatch: {target}")
    finally:
        if temporary.exists() or temporary.is_symlink():
            temporary.unlink()
    return {
        "status": "SHARED_ABSENT_CREATED",
        "target": str(target),
        "installed_sha256": entry["sha256"],
        "installed_mode": entry["mode"],
    }


def check_shared_assets(*, release_dir: Path, target_root: Path | None) -> dict[str, Any]:
    manifest = _load_shared_manifest(release_dir)
    checked: list[str] = []
    for entry in manifest["entries"]:
        for target_name in _shared_entry_targets(entry):
            target = _shared_target_path(target_name, target_root)
            expected = {"path": target_name, "kind": "file", "mode": entry["mode"], "sha256": entry["sha256"]}
            if not target.is_file() or target.is_symlink() or file_record(target, target_name) != expected:
                raise InstallerError(f"shared asset target parity mismatch: {target}")
            checked.append(str(target))
    return {"status": "SHARED_ASSETS_PASS", "count": len(checked), "targets": checked}


def _inventory_paths(inventory: Path, disposition: str, installed_roots: list[Path]) -> list[Path]:
    if not installed_roots:
        raise InstallerError("at least one narrow --installed-root is required")
    for root in installed_roots:
        if not root.is_absolute() or root == Path("/") or root == Path.home():
            raise InstallerError(f"installed root is too broad: {root}")
    payload = json.loads(inventory.read_text(encoding="utf-8"))
    paths: list[Path] = []
    for item in payload.get("items", []):
        if item.get("disposition") != disposition:
            continue
        value = item.get("absolute_current_path")
        if not value:
            continue
        path = Path(value)
        if not path.is_absolute() or path == Path("/") or path.is_dir():
            raise InstallerError(f"inventory target is not an explicit file/symlink: {value}")
        if not any(path == root or root in path.parents for root in installed_roots):
            continue
        paths.append(path)
    return sorted(set(paths))


def _bundle_target(bundle: Path, index: int, target: Path) -> Path:
    return bundle / "payload" / f"{index:04d}"


def create_rollback_bundle(targets: list[Path], bundle: Path) -> dict[str, Any]:
    if bundle.exists():
        raise InstallerError(f"rollback bundle already exists: {bundle}")
    bundle.mkdir(mode=0o700, parents=True)
    (bundle / "payload").mkdir(mode=0o700)
    entries: list[dict[str, Any]] = []
    for index, target in enumerate(targets):
        if target.is_dir() and not target.is_symlink():
            raise InstallerError(f"rollback target must be a file or symlink: {target}")
        if not (target.exists() or target.is_symlink()):
            entries.append({"path": str(target), "present": False})
            continue
        record = file_record(target, str(target))
        payload = _bundle_target(bundle, index, target)
        _copy_payload(target, payload)
        if record["kind"] == "file":
            os.chmod(payload, record["mode"])
            with payload.open("rb") as handle:
                os.fsync(handle.fileno())
        elif hasattr(os, "lchmod"):
            # chmod follows backup symlinks to the live referent. Preserve
            # link metadata where supported without touching that referent.
            os.lchmod(payload, record["mode"])
        _assert_rollback_payload(payload, record)
        entries.append({**record, "path": str(target), "present": True, "payload": str(payload.relative_to(bundle))})
    manifest = {"schema": "master_of_panes_rollback", "version": 1, "entries": entries}
    _write_json(bundle / ROLLBACK_MANIFEST, manifest)
    _fsync_directory(bundle / "payload")
    _fsync_directory(bundle)
    return manifest


def _rollback_entry_expected(entry: dict[str, Any]) -> dict[str, Any]:
    keys = ("path", "kind", "mode", "sha256", "target")
    return {key: entry[key] for key in keys if key in entry}


def _rollback_payload_record(payload: Path, expected: dict[str, Any]) -> dict[str, Any]:
    """Kind-aware backup record that never follows a symlink referent.

    Regular-file backups are bound to recorded bytes and mode; symlink backups
    are bound to recorded link metadata (kind plus link target) using lstat, so
    an activation-symlink rollback is supported without dereferencing it or
    requiring the referent to exist.
    """
    try:
        metadata = payload.lstat()
    except OSError as exc:
        raise InstallerError(f"rollback payload is unreadable: {expected['path']}") from exc
    if stat.S_ISLNK(metadata.st_mode):
        return {
            "path": expected["path"],
            "kind": "symlink",
            "mode": stat.S_IMODE(metadata.st_mode),
            "target": os.readlink(payload),
        }
    if stat.S_ISREG(metadata.st_mode):
        return {
            "path": expected["path"],
            "kind": "file",
            "mode": stat.S_IMODE(metadata.st_mode),
            "sha256": sha256(payload),
        }
    raise InstallerError(f"rollback payload is not a regular file or symlink: {expected['path']}")


def _assert_rollback_payload(payload: Path, expected: dict[str, Any]) -> None:
    """Refuse a backup that does not match its recorded entry before any effect."""
    if _rollback_payload_record(payload, expected) != expected:
        raise InstallerError(f"rollback payload mismatch: {expected['path']}")


def _current_digest(path: Path) -> str | None:
    """sha256 of a regular file, or None when absent (other kinds get a sentinel)."""
    if not (path.exists() or path.is_symlink()):
        return None
    if path.is_symlink() or not path.is_file():
        return "<non-regular>"
    return sha256(path)


def _refuse_unsafe_restore(bundle: Path) -> None:
    """Refuse to restore a bundle marked UNSAFE for operational restore.

    The marker is an added file; the bundle's hash-pinned preimages stay in place
    as evidence. A cutover bundle's children (shared-preimages, shared-one-NNNN)
    are covered by the marker on their parent. Any marker, even an unreadable or
    dangling one, refuses (fail closed). Fresh bundles never carry a marker.
    """
    directories = [bundle]
    if (bundle.parent / "CUTOVER.json").is_file():
        directories.append(bundle.parent)
    for directory in directories:
        marker = directory / UNSAFE_RESTORE_MARKER
        if not (marker.exists() or marker.is_symlink()):
            continue
        try:
            details = json.loads(marker.read_text(encoding="utf-8"))
            reason = details.get("reason", "no reason recorded")
            alternative = details.get("safe_alternative", "select a clean release explicitly")
        except (OSError, ValueError, AttributeError):
            reason, alternative = "marker is unreadable", "select a clean release explicitly"
        raise InstallerError(
            f"REFUSE: rollback bundle is marked UNSAFE for operational restore: {bundle} "
            f"(marker: {marker}). Reason: {reason} Its preimages are kept as evidence only. "
            f"Instead: {alternative}"
        )


def restore_rollback_bundle(bundle: Path, *, only_if_current: dict[str, str] | None = None) -> dict[str, Any]:
    """Restore a rollback bundle.

    With ``only_if_current`` (target path -> digest this run wrote), restore a
    normal entry only when the target still holds exactly what this run wrote.
    A target that was never replaced, or was changed again after replacement,
    keeps its fresh bytes: recovery must never overwrite them with an older backup.
    A bundle marked UNSAFE (``UNSAFE_RESTORE_MARKER``) is refused before any read or write.
    """
    _refuse_unsafe_restore(bundle)
    manifest = json.loads((bundle / ROLLBACK_MANIFEST).read_text(encoding="utf-8"))
    compatibility_entries = manifest.get("compatibility_entries", [])
    normal_entries = manifest.get("entries", [])
    if only_if_current is not None:
        # Shared-install recovery owns only targets actually replaced this run.
        compatibility_entries = [entry for entry in compatibility_entries if entry["path"] in only_if_current]

    # Preflight every backup, normal and compatibility, before touching any
    # target. A corrupt normal backup must never leave a compatibility (or any
    # other) target already replaced when the restore refuses.
    compatibility_prepared: list[tuple[dict[str, Any], Path, dict[str, Any]]] = []
    for entry in compatibility_entries:
        target = Path(entry["path"])
        _validate_compatibility_preimage(target, entry)
        expected = _rollback_entry_expected(entry)
        _assert_rollback_payload(bundle / entry["payload"], expected)
        compatibility_prepared.append((entry, target, expected))
    for entry in normal_entries:
        if not entry.get("present"):
            continue
        _assert_rollback_payload(bundle / entry["payload"], _rollback_entry_expected(entry))

    staged_compatibility: list[tuple[dict[str, Any], Path, Path, dict[str, Any]]] = []
    try:
        for index, (entry, target, expected) in enumerate(compatibility_prepared):
            payload = bundle / entry["payload"]
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_name(f".{target.name}.rollback.{os.getpid()}.{index}.tmp")
            if temporary.exists() or temporary.is_symlink():
                temporary.unlink()
            _copy_payload(payload, temporary)
            os.chmod(temporary, entry["mode"])
            with temporary.open("rb") as handle:
                os.fsync(handle.fileno())
            if _rollback_payload_record(temporary, expected) != expected:
                raise InstallerError(f"rollback compatibility staging mismatch: {target}")
            staged_compatibility.append((entry, target, temporary, expected))
        for entry, target, temporary, expected in staged_compatibility:
            os.replace(temporary, target)
            _fsync_directory(target.parent)
            if _rollback_payload_record(target, expected) != expected:
                raise InstallerError(f"rollback compatibility verification failed: {target}")
    finally:
        for _, _, temporary, _ in staged_compatibility:
            if temporary.exists() or temporary.is_symlink():
                temporary.unlink()
    for entry in normal_entries:
        target = Path(entry["path"])
        current_preimage = None
        if only_if_current is not None:
            if str(target) not in only_if_current or not target.is_file() or target.is_symlink():
                continue
            current_preimage = _file_preimage(target)
            if current_preimage.get("sha256") != only_if_current[str(target)]:
                continue
        if not entry.get("present"):
            if target.exists() or target.is_symlink():
                if target.is_dir() and not target.is_symlink():
                    raise InstallerError(f"cannot remove directory during rollback: {target}")
                if current_preimage is not None and _file_preimage(target) != current_preimage:
                    raise InstallerError(f"fresh shared drift during rollback: {target}; kept fresh bytes")
                target.unlink()
            continue
        payload = bundle / entry["payload"]
        target.parent.mkdir(parents=True, exist_ok=True)
        expected = _rollback_entry_expected(entry)
        temporary = target.with_name(f".{target.name}.restore.{os.getpid()}.tmp")
        try:
            _copy_payload(payload, temporary)
            if entry["kind"] == "file":
                os.chmod(temporary, entry["mode"])
            _assert_rollback_payload(temporary, expected)
            if current_preimage is not None and _file_preimage(target) != current_preimage:
                continue
            os.replace(temporary, target)
            _fsync_directory(target.parent)
        finally:
            if temporary.exists() or temporary.is_symlink():
                temporary.unlink()
        if _rollback_payload_record(target, expected) != expected:
            raise InstallerError(f"rollback verification failed: {target}")
    return manifest


def atomic_switch(current: Path, release_dir: Path, expected_old: Path) -> None:
    if not current.is_symlink():
        raise InstallerError(f"current release is not a symlink: {current}")
    try:
        observed = current.resolve(strict=True)
        expected = expected_old.resolve(strict=True)
    except FileNotFoundError as exc:
        raise InstallerError(f"current release target is missing: {current}") from exc
    if observed != expected:
        raise InstallerError(f"current release drift: expected={expected_old} actual={observed}")
    temporary = current.with_name(f".{current.name}.switch.{os.getpid()}")
    if temporary.exists() or temporary.is_symlink():
        temporary.unlink()
    os.symlink(str(release_dir), temporary)
    os.replace(temporary, current)
    if current.resolve(strict=True) != release_dir.resolve(strict=True):
        raise InstallerError("atomic release switch readback failed")


def _service_observation(label: str, port: int) -> tuple[bool, str]:
    """Recognize ownership/absence explicitly; failed probes are not absence."""
    owner = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{label}"],
                           capture_output=True, text=True, timeout=10)
    listeners = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fp"],
                               capture_output=True, text=True, timeout=10)
    absent = (owner.returncode == 113 and "Could not find service" in owner.stdout + owner.stderr)
    clean = listeners.returncode == 1 and not listeners.stdout and not listeners.stderr
    if absent and clean:
        return False, ""
    match = re.search(r"^\s*pid = (\d+)", owner.stdout, re.M)
    if owner.returncode == 0:
        pid = match.group(1) if match else ""
        observed = set(re.findall(r"^p(\d+)", listeners.stdout, re.M))
        if (pid and listeners.returncode == 0 and observed == {pid}) or clean:
            return True, pid
    raise InstallerError("service/listener custody UNKNOWN; no start or pointer/asset recovery")


def _old_service_running_pair(label: str, port: int) -> bool:
    """True ONLY for an actual bound running child: launchd reports a pid and
    exactly that pid listens on the port. A loaded label with no child, or no
    listener, is not a running pair (CTO REVISE ts 1794018596.287469). Probe
    failures are never a running pair."""
    try:
        owner = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{label}"],
                               capture_output=True, text=True, timeout=10)
        listeners = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fp"],
                                   capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    match = re.search(r"^\s*pid = (\d+)", owner.stdout, re.M)
    if owner.returncode != 0 or not match:
        return False
    return listeners.returncode == 0 and set(re.findall(r"^p(\d+)", listeners.stdout, re.M)) == {match.group(1)}


def _default_stop(label: str, port: int = 3100) -> None:
    owned, original_pid = _service_observation(label, port)
    if owned:
        # A nonzero/response-loss result is reconciled, never blindly repeated.
        try:
            subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{label}"],
                           capture_output=True, text=True, timeout=20)
        except subprocess.TimeoutExpired:
            pass
    # bootout can return before its child has finished shutting down. Reconcile
    # that one request for a finite interval; never stop a replacement child.
    deadline = time.monotonic() + 10.0
    while True:
        owned, observed_pid = _service_observation(label, port)
        if not owned:
            return
        if observed_pid and observed_pid != original_pid:
            raise InstallerError("service child changed during shutdown; preserve successor custody")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise InstallerError("bootout did not establish stopped-service custody within 10 seconds")
        time.sleep(min(0.2, remaining))


def _default_restart(label: str, port: int = 3100) -> None:
    owned, _ = _service_observation(label, port)
    if owned:
        raise InstallerError("refusing bootstrap: service already owns a child")
    plist = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    try:
        started = subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(plist)],
                                 capture_output=True, text=True, timeout=20)
    except subprocess.TimeoutExpired:
        # A timeout may have started the service. Observe before any recovery.
        started = None
    owned, _ = _service_observation(label, port)
    if not owned:
        detail = "response lost" if started is None else (started.stderr or started.stdout).strip()
        raise InstallerError(f"bootstrap has no observed owner: {detail}")
    # EIO/response loss with an actual launchd child proceeds to bound health;
    # there is no second bootstrap or kickstart.


# One finite startup budget shared by the installer and the launchd healthcheck
# (~/.claude/scripts/mop-healthcheck.sh reads the same MOP_STARTUP_GRACE_SECONDS
# default). A launchd child that was started but has not bound :3100 yet is
# "starting", not "down", until this deadline passes.
STARTUP_GRACE_SECONDS = 150.0
HEALTH_PROBE_TIMEOUT_SECONDS = 5.0


def startup_grace_seconds() -> float:
    raw = os.environ.get("MOP_STARTUP_GRACE_SECONDS", "")
    try:
        value = float(raw)
    except ValueError:
        return STARTUP_GRACE_SECONDS
    return value if value > 0 else STARTUP_GRACE_SECONDS


def _probe_health(url: str) -> dict[str, Any]:
    with urllib.request.urlopen(url, timeout=HEALTH_PROBE_TIMEOUT_SECONDS) as response:
        body = response.read().decode("utf-8", errors="replace")
        if response.status != 200:
            raise InstallerError(f"health status={response.status}")
        return {"status": response.status, "body": body}


def _capture(command: list[str]) -> str:
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InstallerError(f"identity probe failed: {command[0]}: {exc}") from exc
    return done.stdout if done.returncode == 0 else ""


def check_listener_identity(
    *,
    label: str,
    port: int,
    release: Path,
    capture: Callable[[list[str]], str] = _capture,
    uid: int | None = None,
) -> dict[str, Any]:
    """Bind readiness to the process: the :port listener must be the launchd child
    of ``label`` and its cwd must be the pointer-selected release (not just a 200)."""
    uid = os.getuid() if uid is None else uid
    printed = capture(["launchctl", "print", f"gui/{uid}/{label}"])
    match = re.search(r"^\s*pid = (\d+)", printed, re.M)
    if not match:
        raise InstallerError(f"launchd service {label} has no running child pid")
    child = int(match.group(1))
    listeners = sorted({int(v) for v in re.findall(r"^p(\d+)", capture(
        ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fp"]), re.M)})
    if listeners != [child]:
        raise InstallerError(f"listener pid(s) {listeners} on :{port} are not the launchd child {child}")
    cwd_match = re.search(r"^n(.+)$", capture(["lsof", "-a", "-p", str(child), "-d", "cwd", "-Fn"]), re.M)
    if not cwd_match:
        raise InstallerError(f"cannot read cwd of listener pid {child}")
    cwd = Path(cwd_match.group(1))
    if os.path.realpath(cwd) != os.path.realpath(release):
        raise InstallerError(f"listener pid {child} cwd {cwd} is not the selected release {release}")
    return {"pid": child, "cwd": str(cwd), "release": str(release)}


def _default_health(
    url: str,
    *,
    grace: float | None = None,
    probe: Callable[[str], dict[str, Any]] | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    identity: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Poll until healthy AND (when given) the listener identity binds, or the
    finite startup deadline passes (never earlier)."""
    budget = startup_grace_seconds() if grace is None else grace
    probe = probe or _probe_health
    started = clock()
    deadline = started + budget
    last_error: Exception | None = None
    attempt = 0
    while True:
        attempt += 1
        try:
            result = probe(url)
            if identity is not None:
                result = {**result, "identity": identity()}
            return {**result, "attempt": attempt}
        except (OSError, InstallerError) as exc:
            last_error = exc
        if clock() >= deadline:
            break
        sleep(min(1.0, max(0.0, deadline - clock())))
    raise InstallerError(f"health unavailable after {budget:.0f}s startup budget ({attempt} probes): {last_error}")


def _bound_health(url: str, *, service: str, current: Path) -> dict[str, Any]:
    """Production readiness: URL health plus listener pid/cwd/release binding to
    whatever release the pointer selects at call time (so recovery binds the
    restored release)."""
    port = urllib.parse.urlparse(url).port or 80
    return _default_health(
        url,
        identity=lambda: check_listener_identity(label=service, port=port, release=current.resolve(strict=True)),
    )


def _default_canary(url: str) -> dict[str, Any]:
    last_error: Exception | None = None
    for attempt in range(10):
        try:
            with urllib.request.urlopen(url.rstrip("/") + "/slots", timeout=5) as response:
                body = response.read().decode("utf-8", errors="replace")
                if response.status != 200:
                    raise InstallerError(f"slot canary status={response.status}")
                value = json.loads(body)
                if not isinstance(value, (list, dict)):
                    raise InstallerError("slot canary is not structured JSON")
                return {"status": response.status, "slots": value, "attempt": attempt + 1}
        except (OSError, ValueError, InstallerError) as exc:
            last_error = exc
            if attempt < 9:
                time.sleep(1)
    raise InstallerError(f"slot canary unavailable after bounded retry: {last_error}")


def delete_after_readiness(targets: list[Path], rollback: dict[str, Any]) -> None:
    by_path = {entry["path"]: entry for entry in rollback["entries"]}
    for target in targets:
        if target.is_dir() and not target.is_symlink():
            raise InstallerError(f"refusing directory deletion: {target}")
        if target.exists() or target.is_symlink():
            entry = by_path.get(str(target))
            if not entry or not entry.get("present"):
                raise InstallerError(f"target appeared after rollback capture: {target}")
            expected = {key: entry[key] for key in ("path", "kind", "mode", "sha256", "target") if key in entry}
            if file_record(target, str(target)) != expected:
                raise InstallerError(f"DELETE target drifted after rollback capture: {target}")
            target.unlink()


RETIREMENT_MANIFEST = "scripts/pm/shared-assets/retirements.json"


def _load_retirement_manifest(release_dir: Path) -> dict[str, Any]:
    """Validate the canonical shared-asset retirement inventory."""
    path = release_dir / RETIREMENT_MANIFEST
    if not path.is_file() or path.is_symlink():
        raise InstallerError(f"retirement manifest missing: {path}")
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise InstallerError(f"retirement manifest is not valid JSON: {path}") from exc
    if manifest.get("schema") != "mop_shared_retirements" or manifest.get("version") != 1:
        raise InstallerError("unsupported retirement manifest schema")
    items = manifest.get("items")
    if not isinstance(items, list) or items != sorted(items, key=lambda item: item.get("absolute_current_path", "")):
        raise InstallerError("retirement items must be a deterministic sorted list")
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise InstallerError("retirement item is not an object")
        target = item.get("absolute_current_path")
        digest = item.get("preimage_sha256")
        mode = item.get("preimage_mode")
        if not isinstance(target, str) or not target:
            raise InstallerError("retirement item is missing absolute_current_path")
        target_path = Path(target)
        if not target_path.is_absolute() or target_path in {Path("/"), Path.home()} or ".." in target_path.parts:
            raise InstallerError(f"retirement target is too broad: {target}")
        if target in seen:
            raise InstallerError(f"duplicate retirement target: {target}")
        seen.add(target)
        if not isinstance(digest, str) or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise InstallerError(f"invalid retirement preimage digest: {target}")
        if not isinstance(mode, int) or mode < 0 or mode > 0o777:
            raise InstallerError(f"invalid retirement preimage mode: {target}")
        if item.get("disposition") not in {"DELETE", "HOLD_UNTIL_OPERATOR_LIVE"}:
            raise InstallerError(f"unsupported retirement disposition: {target}")
        if not str(item.get("replacement") or "").strip():
            raise InstallerError(f"retirement item lacks an explicit replacement contract: {target}")
        destination = item.get("relocated_to")
        if destination is not None:
            destination_path = Path(destination) if isinstance(destination, str) and destination else None
            if (
                destination_path is None
                or not destination_path.is_absolute()
                or ".." in destination_path.parts
                or destination == target
            ):
                raise InstallerError(f"invalid retirement relocated_to: {target}")
    return manifest


def _relocation_records(
    release_dir: Path,
    baseline: dict[str, dict[str, Any]],
    candidate_targets: set[str],
    candidate_digests: dict[str, tuple[Any, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Baseline shared target -> declared preimage record, for each deliberate relocation.

    A target may leave the shared manifest only when the candidate's canonical
    retirement inventory declares it DELETE with ``relocated_to`` naming a
    candidate shared target, and the declared preimage equals the pinned old
    manifest entry (same bytes and mode).  When ``candidate_digests`` is given,
    the declared preimage may instead equal the (sha256, mode) of the
    ``relocated_to`` destination in the candidate: a live edit that was synced
    into main (at the destination) while the retired home copy still holds the
    same edited bytes.  Such a target is still pinned and captured as a rollback
    preimage by ``activate``, which never writes or deletes it; ``shared-retire``
    removes it afterwards under its own exact-preimage drift check and rollback
    bundle.
    """
    if not (release_dir / RETIREMENT_MANIFEST).is_file():
        return {}
    relocated: dict[str, dict[str, Any]] = {}
    for item in _load_retirement_manifest(release_dir)["items"]:
        name = item["absolute_current_path"]
        prior = baseline.get(name)
        destination = item.get("relocated_to")
        if not (
            item.get("disposition") == "DELETE"
            and prior is not None
            and name not in candidate_targets
            and destination in candidate_targets
        ):
            continue
        declared = (item["preimage_sha256"], item["preimage_mode"])
        accepted = {(prior["sha256"], prior["mode"])}
        if candidate_digests is not None and destination in candidate_digests:
            accepted.add(tuple(candidate_digests[destination]))
        if declared in accepted:
            relocated[name] = {"path": name, "kind": "file", "mode": declared[1], "sha256": declared[0]}
    return relocated


def _relocated_baseline_targets(
    release_dir: Path,
    baseline: dict[str, dict[str, Any]],
    candidate_targets: set[str],
    candidate_digests: dict[str, tuple[Any, Any]] | None = None,
) -> set[str]:
    """Names of the baseline shared targets the candidate deliberately relocates."""
    return set(_relocation_records(release_dir, baseline, candidate_targets, candidate_digests))


def _assert_no_symlink_components(path: Path) -> None:
    """Refuse any path whose components include a symlink.

    Physical containment: a symlinked installed root (or a symlinked ancestor
    anywhere above or below it) aliases a different physical tree, so deletion
    must refuse rather than follow it.
    """
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current = current / part
        if current.is_symlink():
            raise InstallerError(f"refusing symlinked path component: {current}")


def _containment_fence(paths: list[Path]) -> dict[str, tuple[int, int]]:
    """Record no-follow (device, inode) for every existing ancestor directory.

    Refuses symlinked or non-directory components. The fence is captured before
    the rollback capture and re-verified at the deletion effect boundary so a
    directory swapped during capture (for example replaced by a symlink to
    another physical tree) cannot redirect the later unlink outside the
    approved root.
    """
    fence: dict[str, tuple[int, int]] = {}
    for path in paths:
        directory = path.parent
        current = Path(directory.anchor)
        for part in directory.parts[1:]:
            current = current / part
            try:
                metadata = current.lstat()
            except FileNotFoundError:
                break
            if stat.S_ISLNK(metadata.st_mode):
                raise InstallerError(f"refusing symlinked path component: {current}")
            if not stat.S_ISDIR(metadata.st_mode):
                raise InstallerError(f"refusing non-directory path component: {current}")
            fence[str(current)] = (metadata.st_dev, metadata.st_ino)
    return fence


def _assert_containment_fence(fence: dict[str, tuple[int, int]]) -> None:
    """Re-verify a previously captured ancestor fence before any deletion."""
    for path, identity in fence.items():
        try:
            metadata = Path(path).lstat()
        except FileNotFoundError as exc:
            raise InstallerError(f"containment drifted; path component missing: {path}") from exc
        if stat.S_ISLNK(metadata.st_mode):
            raise InstallerError(f"refusing symlinked path component: {path}")
        if not stat.S_ISDIR(metadata.st_mode) or (metadata.st_dev, metadata.st_ino) != identity:
            raise InstallerError(f"containment drifted for path component: {path}")


def _assert_capture_matches_preimage(
    targets: list[Path],
    declared: dict[str, dict[str, Any]],
    rollback: dict[str, Any],
    rollback_bundle: Path,
) -> None:
    """Bind the rollback capture to the canonical manifest-authorized preimage.

    The capture runs between the pre-check and the unlink, so a target rewritten
    mid-capture (or a payload corrupted during copy) must refuse here rather than
    delete an unreviewed file or ship an unrestorable backup.
    """
    captured = {entry["path"]: entry for entry in rollback["entries"]}
    for target in targets:
        item = declared[str(target)]
        entry = captured.get(str(target))
        if entry is None:
            raise InstallerError(f"rollback capture missing for the canonical preimage: {target}")
        if not entry.get("present"):
            continue
        if (
            entry.get("kind") != "file"
            or entry.get("sha256") != item["preimage_sha256"]
            or entry.get("mode") != item["preimage_mode"]
        ):
            raise InstallerError(f"rollback capture drifted from the canonical preimage: {target}")
        payload = rollback_bundle / entry["payload"]
        if not payload.is_file() or payload.is_symlink():
            raise InstallerError(f"rollback payload is not a regular file: {target}")
        if (
            sha256(payload) != item["preimage_sha256"]
            or stat.S_IMODE(payload.stat().st_mode) != item["preimage_mode"]
        ):
            raise InstallerError(f"rollback payload drifted from the canonical preimage: {target}")


def retire_shared_assets(
    *,
    release_dir: Path,
    installed_roots: list[Path],
    rollback_bundle: Path,
) -> dict[str, Any]:
    """Retire canonically inventoried legacy surfaces; never prune unlisted files.

    Reuses the reviewed deletion primitives: an exact preimage is captured into a
    rollback bundle, a drift check compares the live bytes/mode against the
    canonical retirement manifest, and only then is the file unlinked.  Absent
    targets are idempotent no-ops.  Directories and non-regular files are refused.
    """
    retirement = _load_retirement_manifest(release_dir)
    declared = {
        item["absolute_current_path"]: item
        for item in retirement["items"]
        if item.get("disposition") == "DELETE"
    }
    for root in installed_roots:
        _assert_no_symlink_components(root)
    targets = _inventory_paths(release_dir / RETIREMENT_MANIFEST, "DELETE", installed_roots)
    if not targets:
        raise InstallerError("no DELETE targets matched the narrow installed roots")
    for target in targets:
        _assert_no_symlink_components(target.parent)
        item = declared.get(str(target))
        if item is None:
            raise InstallerError(f"retirement target is not declared in the canonical manifest: {target}")
        if target.is_dir() and not target.is_symlink():
            raise InstallerError(f"refusing directory deletion: {target}")
        if not (target.exists() or target.is_symlink()):
            continue
        record = file_record(target, str(target))
        if record.get("kind") != "file":
            raise InstallerError(f"retirement target is not a regular file: {target}")
        if record.get("sha256") != item["preimage_sha256"] or record.get("mode") != item["preimage_mode"]:
            raise InstallerError(f"retirement target drifted from the canonical preimage: {target}")
    fence = _containment_fence(targets)
    rollback = create_rollback_bundle(targets, rollback_bundle)
    _assert_capture_matches_preimage(targets, declared, rollback, rollback_bundle)
    _assert_containment_fence(fence)
    delete_after_readiness(targets, rollback)
    return {
        "status": "RETIRED",
        "release_dir": str(release_dir),
        "retired": [str(target) for target in targets],
        "held": sorted(
            item["absolute_current_path"]
            for item in retirement["items"]
            if item.get("disposition") == "HOLD_UNTIL_OPERATOR_LIVE"
        ),
        "rollback_bundle": str(rollback_bundle),
    }


# Decommissioned numbered-slot mappings may have an absent old preimage.
# Never recreate or remove a reappearing file; present targets remain protected.
RETIRED_ABSENT_TARGETS = frozenset(
    str(Path.home() / "Downloads/projects" / f"heydonna-app-{slot}" / suffix)
    for slot in range(3001, 3009)
    for suffix in (".claude/skills/respawn/SKILL.md", ".claude/skills/respawn/scripts/respawn.sh")
)
# Managed skills that Rajiv's 2026-11-22 skills cleanup moved to ~/.claude/skills-archive/2026-11-22/ (restore.sh brings one back, and
# then it is an ordinary managed asset again). Their manifest entries stay; while the target is absent it is skipped, never recreated.
# Without this an activation crashed with FileNotFoundError on the first missing target. Kept apart from RETIRED_ABSENT_TARGETS.
ARCHIVED_SKILL_TARGETS = frozenset(
    str(Path.home() / target)
    for target in (
        ".claude/skills/anthropic-529-overload-inline-fallback/SKILL.md",
        ".claude/skills/bash-single-quote-python-c-inner-quote-collision/SKILL.md",
        ".claude/skills/macos-word-window-screenshot/SKILL.md",
        ".claude/skills/macos-word-window-screenshot/scripts/capture-word-window.swift",
    )
)


def activate(
    *,
    release_dir: Path,
    current: Path,
    expected_old: Path,
    delete_targets: list[Path],
    rollback_bundle: Path,
    restart: Callable[[], None],
    health: Callable[[], dict[str, Any]],
    canary: Callable[[], dict[str, Any]],
    stop: Callable[[], None] = lambda: None,
    install_shared: bool = False,
    shared_target_root: Path | None = None,
    reconcile_stopped: Callable[[], bool] = lambda: False,
    shared_preimage_check: Callable[[], Any] = lambda: None,
    old_service_running: Callable[[], bool] = lambda: False,
) -> dict[str, Any]:
    if not release_dir.is_dir() or release_dir.is_symlink():
        raise InstallerError(f"release is not an immutable directory: {release_dir}")
    _verify_required_runtime_files(release_dir)
    # Retain the OLD manifest and full installed records before moving current.
    # Candidate equality/absence is not evidence of the old preimage.
    old = expected_old.resolve(strict=True)
    old_manifest = old / SHARED_ASSET_MANIFEST
    baseline_digest = sha256(old_manifest) if install_shared else None
    planned: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    old_preimages: dict[str, dict[str, Any]] = {}
    retired_absent: set[str] = set()
    # Brand-new shared targets: absent from the pinned old manifest AND affirmatively
    # absent on disk. They are created inside the stop/switch/write/restart
    # transaction and removed again (only while they hold exactly our bytes) on rollback.
    created_absent: dict[str, dict[str, Any]] = {}

    def verify_retired_absent() -> None:
        for name in retired_absent:
            target = _shared_target_path(name, shared_target_root)
            try:
                target.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise InstallerError(f"REFUSE: retired target absence unknown: {target}: {exc}") from exc
            raise InstallerError(f"REFUSE: retired absent target reappeared: {target}; preserved")

    if install_shared:
        baseline = {target: entry for entry in _load_shared_manifest(old)["entries"]
                    for target in _shared_entry_targets(entry)}
        candidate_manifest = _load_shared_manifest(release_dir)
        candidate_targets = {name for entry in candidate_manifest["entries"] for name in _shared_entry_targets(entry)}
        absent_ok = RETIRED_ABSENT_TARGETS | ARCHIVED_SKILL_TARGETS
        retired_absent = (baseline.keys() - candidate_targets) & absent_ok
        candidate_digests = {name: (entry["sha256"], entry["mode"])
                             for entry in candidate_manifest["entries"] for name in _shared_entry_targets(entry)}
        relocation_records = _relocation_records(release_dir, baseline, candidate_targets, candidate_digests)
        relocated = set(relocation_records)
        if baseline.keys() - candidate_targets - absent_ok - relocated:
            raise InstallerError("REFUSE: candidate removes unapproved shared targets")
        for name in baseline.keys() & candidate_targets & absent_ok:
            try:
                _shared_target_path(name, shared_target_root).lstat()
            except FileNotFoundError:
                retired_absent.add(name)
            except OSError as exc:
                raise InstallerError(f"REFUSE: retired target absence unknown: {name}: {exc}") from exc
        verify_retired_absent()
        # Candidate equality is not evidence of the old preimage, EXCEPT while
        # the old release's service is running and owned: then the live bytes
        # are the proven current running pair (a live edit synced into main
        # under a runtime-only release that pins an older manifest). A failed
        # recovery leaves the service stopped and keeps refusing. The observed
        # bytes are pinned and captured as the rollback preimage; no write is
        # planned for them. Every other mismatch still refuses.
        # Ops ruling: pm-escalation-ladder row pel-mw5rdoqk-fad6ae96 (pm_act).
        candidate_records = {name: {"path": name, "kind": "file", "mode": entry["mode"], "sha256": entry["sha256"]}
                             for entry in candidate_manifest["entries"] for name in _shared_entry_targets(entry)}
        # A relocated home copy that holds exactly the declared (synced) preimage is the
        # same proven running pair: pinned and captured, never written.
        for name, record in relocation_records.items():
            candidate_records.setdefault(name, record)
        running_pair: bool | None = None
        for name, prior in baseline.items():
            if name in retired_absent:
                continue
            expected = {"path": name, "kind": "file", "mode": prior["mode"], "sha256": prior["sha256"]}
            observed = file_record(_shared_target_path(name, shared_target_root), name)
            if observed != expected:
                if observed != candidate_records.get(name):
                    raise InstallerError(f"REFUSE: pinned old preimage drift: {name}")
                if running_pair is None:
                    running_pair = bool(old_service_running())
                if not running_pair:
                    raise InstallerError(f"REFUSE: pinned old preimage drift: {name} (candidate-equal bytes need the running old service)")
                expected = observed
            old_preimages[name] = expected
        for entry in _load_shared_manifest(release_dir)["entries"]:
            for name in _shared_entry_targets(entry):
                if name in retired_absent:
                    continue
                prior = baseline.get(name)
                if prior is None:
                    # A shared target added on main after the running release, already
                    # deployed with exactly the candidate bytes. Adopt that live file
                    # as the preimage (no write). Any other byte still refuses.
                    # The running service is required, same as candidate-equal drift.
                    target = _shared_target_path(name, shared_target_root)
                    if _target_absent(target):
                        # Brand-new target (never in the old manifest, not on disk): create
                        # it transactionally. The parent directory must already exist; the
                        # installer never creates directories. Anything PRESENT below keeps
                        # the adopt-or-refuse rule, so unexpected bytes still refuse.
                        if not target.parent.is_dir() or target.parent.is_symlink():
                            raise InstallerError(
                                f"REFUSE: no pinned old manifest preimage for {name} (target absent and parent directory missing)")
                        created_absent[name] = entry
                        continue
                    try:
                        live = file_record(target, name)
                    except OSError:
                        live = None
                    candidate_record = {"path": name, "kind": "file", "mode": entry["mode"], "sha256": entry["sha256"]}
                    if live == candidate_record and old_service_running():
                        old_preimages[name] = live
                        continue
                    raise InstallerError(f"REFUSE: no pinned old manifest preimage for {name}")
                target = _shared_target_path(name, shared_target_root)
                expected = old_preimages.get(name) or {"path": name, "kind": "file", "mode": prior["mode"], "sha256": prior["sha256"]}
                if file_record(target, name) != expected:
                    raise InstallerError(f"REFUSE: pinned old preimage drift: {target}")
                if (entry["sha256"], entry["mode"]) != (expected["sha256"], expected["mode"]):
                    planned.append((name, expected, entry))
    rollback = create_rollback_bundle(delete_targets, rollback_bundle)
    shared_bundle = rollback_bundle / "shared-preimages"
    if install_shared:
        captured = create_rollback_bundle(
            [_shared_target_path(name, shared_target_root) for name in old_preimages]
            + [_shared_target_path(name, shared_target_root) for name in sorted(retired_absent)]
            + [_shared_target_path(name, shared_target_root) for name in sorted(created_absent)], shared_bundle
        )
        for record, (name, expected) in zip(captured["entries"], old_preimages.items()):
            if not record.get("present") or any(record.get(key) != expected[key] for key in ("kind", "mode", "sha256")):
                raise InstallerError(f"REFUSE: captured old preimage changed: {name}")
        retired_end = len(old_preimages) + len(retired_absent)
        for record in captured["entries"][len(old_preimages):retired_end]:
            if record.get("present"):
                raise InstallerError(f"REFUSE: retired target appeared during capture: {record['path']}")
        for record in captured["entries"][retired_end:]:
            if record.get("present"):
                raise InstallerError(f"REFUSE: new shared target appeared during capture: {record['path']}; kept the fresh bytes")
        _write_json(rollback_bundle / "CUTOVER.json", {
            "old_release": str(old), "old_manifest_sha256": baseline_digest,
            "candidate": str(release_dir), "preimages": list(old_preimages.values()),
            "retired_absent": sorted(retired_absent),
            "created_absent": sorted(created_absent),
        })
        _fsync_directory(rollback_bundle)
    planned_names = {name for name, _, _ in planned}

    def verify_captured(stage: str) -> None:
        """Every captured target still holds exactly its pinned bytes (or, once
        replaced, exactly this run's write). Fresh bytes are preserved and the
        activation stops as UNKNOWN; recovery never overwrites them."""
        if not install_shared:
            return
        for name, preimage in old_preimages.items():
            target = _shared_target_path(name, shared_target_root)
            observed = file_record(target, name)
            if name in planned_names and str(target) in written:
                entry = next(e for n, _, e in planned if n == name)
                expected = {"path": name, "kind": "file", "mode": entry["mode"], "sha256": entry["sha256"]}
            else:
                expected = preimage
            if observed != expected:
                raise InstallerError(f"UNKNOWN: fresh shared bytes on captured target {name} {stage}; preserved, not overwritten")
        for name, entry in created_absent.items():
            target = _shared_target_path(name, shared_target_root)
            if str(target) in written:
                expected_new = {"path": name, "kind": "file", "mode": entry["mode"], "sha256": entry["sha256"]}
                if file_record(target, name) != expected_new:
                    raise InstallerError(f"UNKNOWN: fresh shared bytes on new target {name} {stage}; preserved, not overwritten")
            elif not _target_absent(target):
                raise InstallerError(f"UNKNOWN: fresh shared bytes on new target {name} {stage}; preserved, not overwritten")

    switched = False
    stop_attempted = False
    start_attempted = False
    start_returned = False
    written: dict[str, str] = {}
    installed: list[dict[str, Any]] = []
    try:
        shared_preimage_check()
        if current.resolve(strict=True) != old:
            raise InstallerError("current pointer changed before shutdown")
        if install_shared:
            if sha256(old_manifest) != baseline_digest:
                raise InstallerError("pinned old manifest changed before shutdown")
            verify_retired_absent()
            for name, preimage in old_preimages.items():
                if file_record(_shared_target_path(name, shared_target_root), name) != preimage:
                    raise InstallerError(f"pinned preimage changed before shutdown: {name}")
            for name in created_absent:
                _assert_absent_target(_shared_target_path(name, shared_target_root))
        stop_attempted = True
        stop()
        shared_preimage_check()
        verify_retired_absent()
        atomic_switch(current, release_dir, expected_old)
        switched = True
        for index, (name, preimage, entry) in enumerate(planned):
            result = install_one_shared_asset(
                release_dir=release_dir, target_root=shared_target_root, target_name=name,
                expected_preimage_sha256=preimage["sha256"], expected_preimage_mode=preimage["mode"],
                rollback_bundle=rollback_bundle / f"shared-one-{index:04d}",
            )
            written[str(_shared_target_path(name, shared_target_root))] = entry["sha256"]
            installed.append(result)
        for name in sorted(created_absent):
            # Create-only (os.link): never replaces bytes that appear at the last moment.
            installed.append(create_absent_shared_asset(
                release_dir=release_dir, target_root=shared_target_root, target_name=name,
                entry=created_absent[name], written=written,
            ))
        verify_retired_absent()
        shared_preimage_check()
        verify_captured("before startup")
        start_attempted = True
        restart()
        start_returned = True
        health_result = health()
        canary_result = canary()
        shared_preimage_check()
        verify_retired_absent()
        verify_captured("at readiness")
        delete_after_readiness(delete_targets, rollback)
        return {
            "status": "ACTIVATED",
            "release_dir": str(release_dir),
            "current": str(current),
            "health": health_result,
            "canary": canary_result,
            "rollback_bundle": str(rollback_bundle),
            "deleted": [str(path) for path in delete_targets],
            "shared_assets": installed,
            "old_release": str(old),
            "old_manifest_sha256": baseline_digest,
        }
    except Exception as exc:
        activation_error = f"{type(exc).__name__}: {exc}"
        if not stop_attempted:
            # The switch never happened: the prior release is still selected and
            # the service was never touched, so no recovery restart is due.
            raise InstallerError(f"activation refused before switch: {activation_error}") from exc
        phases: dict[str, str] = {}
        # Stop/reconcile the candidate first. BOTH assets and pointer must match
        # the baseline before starting the old server; never boot a mixed pair.
        try:
            if not start_returned:
                # An initial stop refusal or uncertain bootstrap owns no
                # candidate child we may stop. Reconcile without a new bootout.
                if not reconcile_stopped():
                    raise InstallerError("service ownership not affirmatively absent; no recovery stop or start")
            else:
                stop()
            phases["service"] = "stopped"
            verify_retired_absent()
            if current.resolve(strict=True) not in {old, release_dir.resolve(strict=True)}:
                raise InstallerError("pointer changed after cutover; preserve newer custody")
            for name, preimage, entry in planned:
                observed = file_record(_shared_target_path(name, shared_target_root), name)
                replacement = {"path": name, "kind": "file", "mode": entry["mode"], "sha256": entry["sha256"]}
                if observed != preimage and (str(_shared_target_path(name, shared_target_root)) not in written or observed != replacement):
                    raise InstallerError(f"fresh shared drift during recovery: {name}; kept fresh bytes")
            for name, entry in created_absent.items():
                target = _shared_target_path(name, shared_target_root)
                if _target_absent(target):
                    continue
                replacement = {"path": name, "kind": "file", "mode": entry["mode"], "sha256": entry["sha256"]}
                if str(target) not in written or file_record(target, name) != replacement:
                    raise InstallerError(f"fresh shared drift during recovery: {name}; kept fresh bytes")
            if install_shared:
                restore_rollback_bundle(shared_bundle, only_if_current=written)
                for name, preimage in old_preimages.items():
                    if file_record(_shared_target_path(name, shared_target_root), name) != preimage:
                        raise InstallerError(f"shared preimage recovery incomplete: {name}")
                for name in created_absent:
                    if not _target_absent(_shared_target_path(name, shared_target_root)):
                        raise InstallerError(f"shared preimage recovery incomplete: {name}")
            restore_rollback_bundle(rollback_bundle)
            phases["assets"] = "restored"
            if switched:
                atomic_switch(current, expected_old, release_dir)
            if current.resolve(strict=True) != old:
                raise InstallerError("prior pointer recovery incomplete")
            phases["pointer"] = "restored to prior release"
            if not start_returned and not reconcile_stopped():
                raise InstallerError("bootstrap ownership changed during restoration; no recovery start")
            # Recheck the paired baseline immediately before the one recovery start.
            verify_retired_absent()
            if current.resolve(strict=True) != old:
                raise InstallerError("prior pointer changed before recovery start")
            for name, preimage in old_preimages.items():
                if file_record(_shared_target_path(name, shared_target_root), name) != preimage:
                    raise InstallerError(f"shared preimage changed before recovery start: {name}")
            for name in created_absent:
                if not _target_absent(_shared_target_path(name, shared_target_root)):
                    raise InstallerError(f"new shared target present before recovery start: {name}")
            restart()
            health()
            phases["service"] = "prior release healthy"
        except Exception as recovery_exc:
            phases["error"] = f"{type(recovery_exc).__name__}: {recovery_exc}"
            raise InstallerError("RECOVERY_BLOCKED " + json.dumps({
                "activation_error": activation_error, "phases": phases,
                "current": str(current), "release_dir": str(release_dir),
            }, sort_keys=True)) from exc
        raise InstallerError(f"activation failed and baseline restored: {activation_error} | recovery="
                             + json.dumps(phases, sort_keys=True)) from exc


def check_install(
    *, release_dir: Path, current: Path, delete_targets: list[Path], keep_targets: list[Path], rollback_bundle: Path
) -> dict[str, Any]:
    if current.resolve(strict=True) != release_dir.resolve(strict=True):
        raise InstallerError("current pointer does not select requested release")
    missing = [str(path) for path in delete_targets if path.exists() or path.is_symlink()]
    absent_keep = [str(path) for path in keep_targets if not (path.exists() or path.is_symlink())]
    if missing:
        raise InstallerError(f"DELETE targets remain: {missing[:3]}")
    if absent_keep:
        raise InstallerError(f"KEEP targets are absent: {absent_keep[:3]}")
    rollback_manifest = rollback_bundle / ROLLBACK_MANIFEST
    if not rollback_manifest.is_file():
        raise InstallerError("rollback bundle manifest is missing")
    return {
        "status": "PASS",
        "release_dir": str(release_dir),
        "current": str(current),
        "delete_absent": len(delete_targets),
        "keep_present": len(keep_targets),
        "rollback_bundle": str(rollback_bundle),
    }


def _check_launchd(*, current: Path, service: str) -> dict[str, Any]:
    output = _run(["launchctl", "print", f"gui/{os.getuid()}/{service}"]).stdout
    if f"working directory = {current}" not in output:
        raise InstallerError("launchd working directory does not use current release")
    if "state = running" not in output or "pid = " not in output:
        raise InstallerError("launchd service is not running")
    pid = next(
        (line.split("=", 1)[1].strip() for line in output.splitlines() if line.strip().startswith("pid = ")),
        None,
    )
    return {"service": service, "pid": pid, "working_directory": str(current), "state": "running"}


RELEASE_DIR_NAME = re.compile(r"^[0-9a-f]{40}$")
RELEASE_PRUNE_GRACE_S = 30 * 60


def prune_inactive_releases(
    *,
    releases_root: Path,
    current: Path,
    now: float | None = None,
    grace_s: int = RELEASE_PRUNE_GRACE_S,
    hold_file: Path | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Keep only the active release directory.

    Rajiv ts 1796198355.584199: old MoP releases are not retained; forward-fix
    instead. Never deletes the releases parent, a symlink, or the directory
    `current` points at. Re-resolves `current` before each delete. Skips a
    directory whose own mtime is inside the grace window, and any sha named in
    a hold file inside that window (the release we might still roll back to).
    """
    if releases_root.is_symlink() or not releases_root.is_dir():
        raise InstallerError("REFUSE: releases root is not a real directory")
    root = Path(os.path.realpath(releases_root))
    if root.is_symlink() or not root.is_dir():
        raise InstallerError("REFUSE: releases root path escapes")
    if root.name != "releases" or root.parent.name != "master-of-panes":
        raise InstallerError("REFUSE: releases root is not master-of-panes/releases")
    if str(root) in {"/", str(Path.home())} or root.parent == Path.home():
        raise InstallerError("REFUSE: releases root is too broad")
    if not current.is_symlink():
        raise InstallerError("REFUSE: current is not a symlink; deleting nothing")

    def active_path() -> Path | None:
        try:
            target = current.resolve(strict=True)
        except FileNotFoundError:
            return None
        if target.is_symlink() or not target.is_dir():
            return None
        try:
            if target.parent.resolve() != root.resolve():
                return None
        except OSError:
            return None
        if not RELEASE_DIR_NAME.fullmatch(target.name):
            return None
        return target

    if active_path() is None:
        raise InstallerError("REFUSE: active release is unresolved; deleting nothing")

    hold: dict[str, float] = {}
    if hold_file is not None and hold_file.exists():
        if hold_file.is_symlink() or not hold_file.is_file():
            raise InstallerError("REFUSE: hold file is not a regular file; deleting nothing")
        try:
            payload = json.loads(hold_file.read_text())
        except (OSError, ValueError) as exc:
            raise InstallerError(f"REFUSE: hold file unreadable; deleting nothing: {exc}") from exc
        paths = payload.get("paths") if isinstance(payload, dict) else None
        if not isinstance(paths, dict):
            raise InstallerError("REFUSE: hold file has no paths object; deleting nothing")
        for name, ts in paths.items():
            if not isinstance(name, str) or not RELEASE_DIR_NAME.fullmatch(name) or not isinstance(ts, (int, float)):
                raise InstallerError("REFUSE: hold file entry is invalid; deleting nothing")
            hold[name] = float(ts)

    now_s = time.time() if now is None else now
    removed: list[dict[str, Any]] = []
    kept: list[dict[str, Any]] = []
    error = None

    def keep(path: Path, reason: str) -> None:
        kept.append({"path": str(path), "reason": reason})

    for child in sorted(root.iterdir(), key=lambda item: item.name):
        name = child.name
        if child.is_symlink() or not RELEASE_DIR_NAME.fullmatch(name) or not child.is_dir():
            keep(child, "not-a-release-directory")
            continue
        try:
            if child.resolve() != child:
                keep(child, "path-escapes")
                continue
            modified = child.lstat().st_mtime
        except OSError as exc:
            keep(child, f"unreadable:{type(exc).__name__}")
            continue
        active = active_path()
        if active is None:
            error = "active-disappeared"
            break
        try:
            if child.samefile(active):
                keep(child, "active")
                continue
        except OSError:
            keep(child, "samefile-failed")
            continue
        if now_s - modified < grace_s:
            keep(child, "activated-within-30m")
            continue
        held_at = hold.get(name)
        if held_at is not None and now_s - held_at < grace_s:
            keep(child, "rollback-hold")
            continue
        nbytes = 0
        try:
            du = subprocess.run(["/usr/bin/du", "-sk", str(child)], capture_output=True, text=True, timeout=600)
            if du.returncode == 0 and du.stdout.split():
                nbytes = int(du.stdout.split()[0]) * 1024
        except (OSError, subprocess.TimeoutExpired, ValueError):
            nbytes = 0
        if not apply:
            removed.append({"path": str(child), "bytes": nbytes, "reason": "inactive"})
            continue
        active = active_path()
        if active is None:
            error = "active-disappeared"
            keep(child, "active-disappeared")
            break
        try:
            same = child.samefile(active)
        except OSError:
            keep(child, "samefile-failed")
            continue
        if same or child.parent.resolve() != root.resolve() or child.name != name:
            keep(child, "active-reresolve" if same else "path-changed")
            continue
        try:
            unlock_release(child)  # staged releases are read-only; rm cannot remove entries of a non-writable directory
        except OSError:
            pass  # rm below reports the failure
        proc = subprocess.run(["/bin/rm", "-rf", "--", str(child)], capture_output=True, text=True, timeout=900)
        if child.exists() or proc.returncode != 0:
            keep(child, "rm-failed")
            continue
        removed.append({"path": str(child), "bytes": nbytes, "reason": "inactive"})
    return {
        "status": "APPLY" if apply else "DRY",
        "root": str(root),
        "active": str(active_path() or ""),
        "removed": removed,
        "kept": kept,
        "error": error,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "mode", choices=("stage", "activate", "check", "shared-install", "shared-install-one", "shared-check", "shared-retire", "drift-check", "prune-releases")
    )
    parser.add_argument("--repo", type=Path)
    parser.add_argument("--candidate")
    parser.add_argument("--base")
    parser.add_argument("--patch-id")
    parser.add_argument("--node-bin")
    parser.add_argument("--release-root", type=Path, required=True)
    parser.add_argument("--current", type=Path)
    parser.add_argument("--expected-old", type=Path)
    parser.add_argument("--rollback-bundle", type=Path)
    parser.add_argument("--sync-drift", action="store_true", help="drift-check: copy live edits back into --repo")
    parser.add_argument("--accept-overwrite", action="append", default=[], help="explicit target to overwrite")
    parser.add_argument("--shared-assets-root", type=Path)
    parser.add_argument("--inventory", type=Path)
    parser.add_argument("--installed-root", type=Path, action="append", default=[])
    parser.add_argument("--target", help="shared-install-one: canonical target of the single manifest asset")
    parser.add_argument("--expect-preimage-sha256", help="shared-install-one: reviewed preimage sha256")
    parser.add_argument("--expect-preimage-mode", help="shared-install-one: reviewed preimage mode (octal, e.g. 700)")
    parser.add_argument("--service", default="com.heydonna.mop-server")
    parser.add_argument("--runtime-only", action="store_true", help="exit repair only: active baseline, pinned shared preimages, no shared writes")
    parser.add_argument("--health-url", default="http://127.0.0.1:3100/health")
    parser.add_argument("--canary-url", default="http://127.0.0.1:3100")
    parser.add_argument("--prune-apply", action="store_true", help="prune-releases: delete inactive releases")
    parser.add_argument("--hold-file", type=Path, help="prune-releases: sha → epoch hold, kept for the grace window")
    args = parser.parse_args(argv)
    try:
        if args.runtime_only and (args.mode not in {"stage", "activate", "check"} or args.accept_overwrite or args.sync_drift):
            raise InstallerError("runtime-only cannot install/sync/overwrite shared assets")
        refuse_claude_plugin_cache(args.release_root, label="--release-root")
        refuse_claude_plugin_cache(args.current, label="--current")
        if args.mode == "prune-releases":
            if args.current is None:
                raise InstallerError("prune-releases requires --current")
            result = prune_inactive_releases(
                releases_root=args.release_root, current=args.current, hold_file=args.hold_file, apply=args.prune_apply,
            )
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        if args.mode != "drift-check" and args.rollback_bundle is None:
            raise InstallerError("--rollback-bundle is required")
        current_pointer = args.current if args.current is not None else args.release_root.parent / "current"
        if args.mode == "drift-check":
            if args.sync_drift and not args.repo:
                raise InstallerError("--sync-drift requires --repo (a clean worktree to receive the edits)")
            drift = detect_live_drift(
                active_release=_active_release(current_pointer),
                candidate_root=args.repo,
                target_root=args.shared_assets_root,
                accept_overwrite=args.accept_overwrite,
            )
            synced = sync_live_drift(repo=args.repo, drift=drift) if args.sync_drift and drift else []
            result = {"status": "DRIFT" if drift else "NO_DRIFT", "drift": drift, "synced": synced}
            print(json.dumps(result, indent=2, sort_keys=True))
            return 3 if drift and not args.sync_drift else 0
        if args.mode == "stage":
            if not args.repo or not args.candidate or not args.base or not args.patch_id:
                raise InstallerError("stage requires --repo, --candidate, --base, and --patch-id")
            result = stage_release(repo=args.repo, candidate=args.candidate, base=args.base, patch_id=args.patch_id, release_root=args.release_root, node_bin=service_node(args.service, args.node_bin), current=current_pointer, shared_target_root=args.shared_assets_root, accept_overwrite=args.accept_overwrite, runtime_only=args.runtime_only, expected_old=args.expected_old, preimage_bundle=args.rollback_bundle)
        elif args.mode == "shared-retire":
            release_dir = args.release_root / args.candidate if args.candidate else None
            if release_dir is None:
                raise InstallerError("shared-retire requires --candidate")
            result = retire_shared_assets(
                release_dir=release_dir,
                installed_roots=args.installed_root,
                rollback_bundle=args.rollback_bundle,
            )
        elif args.mode == "shared-install-one":
            if not (args.candidate and args.target and args.expect_preimage_sha256 and args.expect_preimage_mode):
                raise InstallerError(
                    "shared-install-one requires --candidate, --target, --expect-preimage-sha256, --expect-preimage-mode"
                )
            result = install_one_shared_asset(
                release_dir=args.release_root / args.candidate,
                target_root=args.shared_assets_root,
                target_name=args.target,
                expected_preimage_sha256=args.expect_preimage_sha256,
                expected_preimage_mode=int(args.expect_preimage_mode, 8),
                rollback_bundle=args.rollback_bundle,
            )
        elif args.mode in {"shared-install", "shared-check"}:
            release_dir = args.release_root / args.candidate if args.candidate else None
            if release_dir is None:
                raise InstallerError("shared asset modes require --candidate")
            if args.mode == "shared-install":
                allowed = assert_no_live_drift(
                    active_release=_active_release(current_pointer),
                    candidate_root=release_dir,
                    target_root=args.shared_assets_root,
                    accept_overwrite=args.accept_overwrite,
                )
                result = install_shared_assets(
                    release_dir=release_dir,
                    target_root=args.shared_assets_root,
                    rollback_bundle=args.rollback_bundle,
                    allowed_preimages=allowed,
                )
            else:
                result = check_shared_assets(release_dir=release_dir, target_root=args.shared_assets_root)
        else:
            if not args.candidate:
                raise InstallerError("activate/check requires --candidate")
            release_dir = args.release_root / args.candidate
            repo = args.repo
            if args.mode == "activate":
                if not args.current or not args.expected_old or not args.repo or (not args.runtime_only and not args.inventory):
                    raise InstallerError("activate requires --repo, --current, --expected-old, and explicit --inventory")
                staged = verify_staged(repo=args.repo, release_dir=release_dir, candidate=args.candidate)
                if bool(staged.get("runtime_only")) != args.runtime_only:
                    raise InstallerError("activation install scope differs from staged scope")
                if args.runtime_only:
                    _assert_runtime_scope(args.repo, args.candidate, staged["base"], args.current, args.expected_old)
                    if args.inventory and any(item.get("disposition") == "DELETE" for item in json.loads(args.inventory.read_text()).get("items", [])):
                        raise InstallerError("runtime-only cannot retire shared targets")
                    delete_targets = []
                    _verify_runtime_preimages(release_dir, args.expected_old, args.shared_assets_root)
                else:
                    delete_targets = _inventory_paths(args.inventory, "DELETE", args.installed_root)
                    assert_no_live_drift(active_release=_active_release(args.current), candidate_root=release_dir,
                                         target_root=args.shared_assets_root, accept_overwrite=args.accept_overwrite)
                port = urllib.parse.urlparse(args.health_url).port or 80
                result = activate(release_dir=release_dir, current=args.current, expected_old=args.expected_old,
                                  delete_targets=delete_targets, rollback_bundle=args.rollback_bundle,
                                  stop=lambda: _default_stop(args.service, port),
                                  restart=lambda: _default_restart(args.service, port),
                                  reconcile_stopped=lambda: not _service_observation(args.service, port)[0],
                                  old_service_running=lambda: _old_service_running_pair(args.service, port),
                                  install_shared=not args.runtime_only, shared_target_root=args.shared_assets_root,
                                  shared_preimage_check=(lambda: _verify_runtime_preimages(release_dir, args.expected_old, args.shared_assets_root)) if args.runtime_only else (lambda: None),
                                  health=lambda: _bound_health(args.health_url, service=args.service, current=args.current),
                                  canary=lambda: _default_canary(args.canary_url))
            else:
                if not args.current or (not args.runtime_only and not args.inventory):
                    raise InstallerError("check requires --current and explicit --inventory")
                if args.runtime_only:
                    if not args.expected_old:
                        raise InstallerError("runtime-only check requires --expected-old")
                    _verify_runtime_preimages(release_dir, args.expected_old, args.shared_assets_root)
                    delete_targets, keep_targets = [], []
                else:
                    delete_targets = _inventory_paths(args.inventory, "DELETE", args.installed_root)
                    keep_targets = _inventory_paths(args.inventory, "KEEP_IN_HEYDONNA_APP", args.installed_root)
                result = check_install(release_dir=release_dir, current=args.current, delete_targets=delete_targets, keep_targets=keep_targets, rollback_bundle=args.rollback_bundle)
                result["launchd"] = _check_launchd(current=args.current, service=args.service)
                result["health"] = _bound_health(args.health_url, service=args.service, current=args.current)
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except InstallerError as exc:
        print(json.dumps({"status": "REFUSED", "error": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

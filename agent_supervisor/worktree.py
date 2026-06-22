"""Ephemeral scoped worktrees + clean validation checkouts.

The work loop needs two isolated trees:

  * the IMPLEMENTER WORKTREE — a throwaway copy of the latest canonical repo the implementer may read
    and run advisory smoke checks against (it still hands back complete files + a manifest, never
    editing canonical state); and
  * the CLEAN VALIDATION CHECKOUT — a fresh tree that is exactly the canonical baseline with ONLY the
    harvested manifest files overlaid, so authoritative validation never sees stray drop-box scratch.

The runner repo can be a git repo (baseline_rev = a real SHA) or a plain directory (baseline_rev =
a synthesized `rr-<timestamp>` runner revision). Both are supported; we use filesystem snapshots so
no git is required, with a git SHA recorded when one is available.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from typing import Dict, List, Optional

from .core import atomic_write_bytes, ts_compact

# Directories never copied into a worktree/checkout (runner state, VCS, build scratch, caches).
_IGNORE = {"_runner", "_historical_files", ".git", ".hg", ".svn", "__pycache__", ".mypy_cache",
           ".pytest_cache", "build", "_build", ".cache"}


def _ignore(_dir, names):
    return [n for n in names if n in _IGNORE]


def is_git_repo(repo_root: str, git: str = "git") -> bool:
    try:
        r = subprocess.run([git, "-C", repo_root, "rev-parse", "--is-inside-work-tree"],
                           capture_output=True, text=True, timeout=20)
        return r.returncode == 0 and r.stdout.strip() == "true"
    except Exception:
        return False


def current_baseline(repo_root: str, git: str = "git") -> str:
    """The baseline revision of the repo: a git HEAD SHA when available, else a synthesized
    `rr-<ts>` runner revision — so a run always has a real baseline to diff against, git or not."""
    if is_git_repo(repo_root, git):
        try:
            r = subprocess.run([git, "-C", repo_root, "rev-parse", "HEAD"],
                               capture_output=True, text=True, timeout=20)
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.strip()
        except Exception:
            pass
    return "rr-" + ts_compact()


def snapshot_tree(repo_root: str, dest_dir: str, ignore_names=None) -> str:
    """Copy the canonical repo tree into `dest_dir` (created fresh), skipping runner/VCS/build dirs.
    `ignore_names` adds PROJECT-SPECIFIC regenerable dirs (from the infra descriptor's `ignore`) to the
    always-skipped set, so a large repo's caches (Unity Library/, node_modules/, target/, obj/, ...) are
    not deep-copied into every worktree/checkout. Returns dest_dir."""
    skip = set(_IGNORE) | set(ignore_names or [])

    def _ig(_dir, names):
        return [n for n in names if n in skip]

    if os.path.exists(dest_dir):
        shutil.rmtree(dest_dir, ignore_errors=True)
    if os.path.isdir(repo_root):
        shutil.copytree(repo_root, dest_dir, ignore=_ig, dirs_exist_ok=False)
    else:
        os.makedirs(dest_dir, exist_ok=True)
    return dest_dir


def make_implementer_worktree(repo_root: str, work_dir: str, wp_id: str, ignore_names=None) -> str:
    """Create an ephemeral worktree for an implementer turn under work_dir. Named
    `<ts>_<wp_id>_impl` — timestamp first (so work/ lists chronologically), role tag `impl` last."""
    dest = os.path.join(work_dir, f"{ts_compact()}_{_safe(wp_id)}_impl")
    return snapshot_tree(repo_root, dest, ignore_names)


def make_validation_checkout(repo_root: str, work_dir: str, wp_id: str,
                             overlay: Dict[str, bytes], ignore_names=None) -> str:
    """Create a fresh checkout = canonical baseline + ONLY the harvested files overlaid. Named
    `<ts>_<wp_id>_val` (same timestamp-first convention, role tag `val` last). `overlay` maps a
    destination relative path -> file bytes. Returns the checkout path."""
    dest = os.path.join(work_dir, f"{ts_compact()}_{_safe(wp_id)}_val")
    snapshot_tree(repo_root, dest, ignore_names)
    for rel, data in overlay.items():
        target = os.path.join(dest, *rel.split("/"))
        atomic_write_bytes(target, data)
    return dest


def apply_overlay(tree_dir: str, overlay: Dict[str, bytes]) -> None:
    """Overlay {dest: bytes} onto an EXISTING tree -- used to seed a rework worktree with the
    package's prior attempt so the implementer edits its last drop instead of a clean baseline."""
    for rel, data in (overlay or {}).items():
        atomic_write_bytes(os.path.join(tree_dir, *rel.split("/")), data)


def cleanup(path: Optional[str]) -> None:
    """Remove an ephemeral tree, best-effort."""
    if path and os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)


def _safe(s: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in s)[:64]

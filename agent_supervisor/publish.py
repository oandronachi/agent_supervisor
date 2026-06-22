"""Repository publishing + completion artifacts.

The runner is the SOLE applier of canonical state. This module:

  * publishes an accepted increment atomically — backing up any existing destination, then copying
    ONLY the manifest-listed files into the implementation repository (`publish_increment`);
  * rewrites the command center's `status` / `review_rework_ledger` for a package as runner-authored
    changes (`write_status`) — keeping rolling pre-write backups and integrity-checking each write so
    a corrupting rewrite is refused, with `find_last_known_good` / `restore_command_center` to recover;
  * archives a finished turn's drop-box + worktree scratch under `_runner/_history/` and quarantines
    malformed or scope-violating output under `_runner/quarantine/`; and
  * at completion, writes `implementation-manifest.json`, `final-status-summary.md`, and `run.log`
    at the implementation root, stating the validation mode and any upstream escalations.
"""

from __future__ import annotations

import os
import shutil
from typing import Dict, List, Optional

from . import command_center as cc
from .core import (atomic_write_json, atomic_write_text, backup_if_exists, append_runlog,
                   read_text, ts_compact, utcnow)


# --------------------------------------------------------------------------- #
# Harvest + publish.
# --------------------------------------------------------------------------- #
def is_container_dest(dest: str, all_dests) -> bool:
    """True if `dest` denotes a DIRECTORY/container rather than a file: it ends with a path separator,
    or it is a strict PARENT of another declared dest (e.g. 'src/pkg/schemas' when 'src/pkg/schemas/x.py'
    is also declared). Such a dest must NEVER be written as a file -- a declared directory artifact is
    realized by the files inside it; writing the bare directory collides with its own contents (the
    children's parent dir already exists as a file) -> FileExistsError. See harvest_overlay."""
    d = dest.replace("\\", "/").strip()
    if d.endswith("/"):
        return True
    pfx = d.rstrip("/") + "/"
    return any(o != dest and o.replace("\\", "/").strip().startswith(pfx) for o in all_dests)


def harvest_overlay(drop, manifest) -> Dict[str, bytes]:
    """Read the manifest-listed files from the drop-box into a {dest: bytes} overlay used to build a
    clean validation checkout. Only declared files are read (nothing else in the drop-box is trusted).
    DIRECTORY/container dests (see `is_container_dest`) are skipped -- a declared directory artifact is
    realized by the files inside it, so writing the bare directory as a file would collide with them."""
    dests = [f.dest for f in manifest.files]
    overlay: Dict[str, bytes] = {}
    for f in manifest.files:
        if is_container_dest(f.dest, dests):
            continue
        src_abs = drop.staged_file(f.src)
        if os.path.isfile(src_abs):
            with open(src_abs, "rb") as fh:
                overlay[f.dest] = fh.read()
    return overlay


def publish_increment(cfg, manifest, overlay: Dict[str, bytes]) -> List[str]:
    """Copy the accepted, validated files into the implementation repository atomically. A
    pre-existing destination is backed up (timestamp-prefixed) before being overwritten. Returns the
    list of published destination paths (relative)."""
    repo_root = cfg.implementation_root
    published: List[str] = []
    for f in manifest.files:
        data = overlay.get(f.dest)
        if data is None:
            continue
        dest_abs = os.path.join(repo_root, *f.dest.split("/"))
        os.makedirs(os.path.dirname(dest_abs) or repo_root, exist_ok=True)
        # Back up any existing file FIRST — moved into <repo_root>/_historical_files/, never clobbered —
        # then atomically write the new bytes, so a crash mid-publish can't lose the prior version.
        bk = backup_if_exists(dest_abs, archive_root=repo_root)
        from .core import atomic_write_bytes
        atomic_write_bytes(dest_abs, data)
        published.append(f.dest)
        append_runlog(cfg.runlog_path,
                      f"{utcnow()} | publish | wp={manifest.work_package_id} | {f.dest}"
                      + (f" (existing -> {os.path.basename(bk)})" if bk else ""))
    return published


def apply_deletions(root: str, deletions) -> List[tuple]:
    """SOFT-delete each declared in-tree path the SAME way a superseded file is handled on replace: MOVE it
    out of the tree into '<root>/_historical_files/<dir>/<ts>_deleted_<name>_' (timestamp-PREFIXED, trailing
    underscore so a 'glob *.ext' never picks it up) and record it in _historical_files/_moved.log. Nothing is
    destroyed -- the bytes are preserved in the archive -- but the original path is gone, so consumers and the
    repo-shape existence check no longer see it. Idempotent: a missing path is skipped. Used for BOTH the
    validation checkout and the canonical repo so they agree. Returns (rel_path, archived_abs) per move.
    Callers must scope-check the paths first."""
    done: List[tuple] = []
    for rel in deletions or []:
        rel = str(rel).replace("\\", "/").strip().strip("/")
        if not rel:
            continue
        src = os.path.join(root, *rel.split("/"))
        if not os.path.exists(src):                       # already gone / never existed -> no-op
            continue
        bk = backup_if_exists(src, archive_root=root, tag="deleted")   # move -> _historical_files (not destroyed)
        if bk:
            done.append((rel, bk))
    return done


def publish_deletions(cfg, manifest) -> List[str]:
    """Apply the manifest's soft-deletions to the canonical repository: each declared in-scope path is MOVED
    to _historical_files as a '<ts>_deleted_<name>_' archive (the same mechanism as a replaced file) and
    logged. Returns the archived paths (relative to the repo root)."""
    out: List[str] = []
    for rel, bk in apply_deletions(cfg.implementation_root, getattr(manifest, "deletions", []) or []):
        relbk = os.path.relpath(bk, cfg.implementation_root).replace(os.sep, "/")
        out.append(relbk)
        append_runlog(cfg.runlog_path,
                      f"{utcnow()} | delete | wp={manifest.work_package_id} | {rel} -> {relbk}")
    return out


# --------------------------------------------------------------------------- #
# Command-center status writes (runner-authored; definitions stay input-only).
# --------------------------------------------------------------------------- #
class CommandCenterError(Exception):
    """Raised when a status/ledger write would corrupt the command center (defense-in-depth)."""


_CC_HISTORY_KEEP = 12


def _cc_history_dir(cfg) -> str:
    return os.path.join(cfg.runner_root, "cc_history")


def _rolling_backup(cfg) -> None:
    """Snapshot the current (known-good) command center BEFORE a write: a one-time
    `command-center.orig.md` plus a rolling `cc_history/<ts>_command-center.md` (newest
    `cc_history_keep` (config; default 12) kept). These are the points `find_last_known_good` can self-heal back to."""
    if not os.path.isfile(cfg.command_center_path):
        return
    os.makedirs(cfg.runner_root, exist_ok=True)
    orig = os.path.join(cfg.runner_root, "command-center.orig.md")
    if not os.path.exists(orig):
        shutil.copyfile(cfg.command_center_path, orig)
    hist = _cc_history_dir(cfg)
    os.makedirs(hist, exist_ok=True)
    dest = os.path.join(hist, f"{ts_compact()}_command-center.md")
    i = 0
    while os.path.exists(dest):
        i += 1
        dest = os.path.join(hist, f"{ts_compact()}_{i}_command-center.md")
    try:
        shutil.copyfile(cfg.command_center_path, dest)
    except OSError:
        return
    backups = sorted(f for f in os.listdir(hist) if f.endswith("_command-center.md"))
    keep = max(1, int(getattr(cfg, "cc_history_keep", _CC_HISTORY_KEEP) or _CC_HISTORY_KEEP))
    for old in backups[:-keep]:
        try:
            os.remove(os.path.join(hist, old))
        except OSError:
            pass


def write_status(cfg, wp_id: str, *, status: Optional[str] = None,
                 ledger: Optional[List[dict]] = None) -> None:
    """Rewrite a package's `status` and/or `review_rework_ledger` in the command center, atomically.
    Only these two fields are touched; everything else is preserved byte-for-byte. A pre-write
    rolling backup is kept, and the result is integrity-checked BEFORE it is committed — a write that
    would drop a package, lose the target, or fail to take effect is refused (CommandCenterError)
    rather than corrupting canonical state."""
    _rolling_backup(cfg)
    text = read_text(cfg.command_center_path)
    before = cc.parse(text)
    new_text = cc.update_package(text, wp_id, status=status, ledger=ledger)
    after = cc.parse(new_text)
    bad = None
    if len(after.packages) != len(before.packages):
        bad = f"package count {len(before.packages)} -> {len(after.packages)}"
    elif wp_id not in after.by_id:
        bad = f"package {wp_id} vanished"
    elif status is not None and after.by_id[wp_id].status != status:
        bad = f"status did not take effect (got {after.by_id[wp_id].status})"
    if bad:
        append_runlog(cfg.runlog_path,
                      f"{utcnow()} | cc-guard | refused corrupting write for {wp_id}: {bad}")
        raise CommandCenterError(f"status write for {wp_id} would corrupt the command center: {bad}")
    atomic_write_text(cfg.command_center_path, new_text)
    append_runlog(cfg.runlog_path,
                  f"{utcnow()} | status | wp={wp_id} -> {status if status else '(ledger)'}")


def find_last_known_good(cfg) -> Optional[str]:
    """The newest backup (rolling history first, then the one-time orig) that parses into a non-empty
    backlog — the point the runner self-heals back to if the live command center is found corrupt."""
    cands = []
    hist = _cc_history_dir(cfg)
    if os.path.isdir(hist):
        cands += [os.path.join(hist, f) for f in sorted(os.listdir(hist), reverse=True)
                  if f.endswith("_command-center.md")]
    orig = os.path.join(cfg.runner_root, "command-center.orig.md")
    if os.path.isfile(orig):
        cands.append(orig)
    for path in cands:
        try:
            if cc.parse(read_text(path)).packages:
                return path
        except Exception:
            continue
    return None


def restore_command_center(cfg) -> Optional[str]:
    """Restore the live command center from the last known good backup (preserving the corrupt file
    as a timestamped backup for inspection). Returns the source path, or None if none is available."""
    good = find_last_known_good(cfg)
    if not good:
        return None
    backup_if_exists(cfg.command_center_path)
    shutil.copyfile(good, cfg.command_center_path)
    append_runlog(cfg.runlog_path,
                  f"{utcnow()} | cc-restore | restored from {os.path.basename(good)}")
    return good


# --------------------------------------------------------------------------- #
# Archival + quarantine.
# --------------------------------------------------------------------------- #
def archive_turn(cfg, drop, worktree_path: Optional[str], wp_id: str, role: str,
                 turn_seq: int) -> str:
    """Move a finished turn's drop-box scratch (and the ephemeral worktree, if any) into
    `_runner/_history/<utc-timestamp>_<wp>_<role>/`. Nothing is wiped."""
    # One clock sample, reused for both the folder name and the run.log column, so the
    # compact timestamp in the log matches the _history folder name exactly.
    iso = utcnow()
    ts = iso.replace("-", "").replace(":", "")  # e.g. 20260612T192929Z
    sub = os.path.join(cfg.history_dir, f"{ts}_{_safe(wp_id)}_{role}")
    os.makedirs(sub, exist_ok=True)
    drop.archive_to(os.path.join(sub, "drop"))
    if worktree_path and os.path.isdir(worktree_path):
        try:
            shutil.move(worktree_path, os.path.join(sub, "worktree"))
        except Exception:
            pass
    append_runlog(cfg.runlog_path,
                  f"{iso} | {ts} | history | turn {turn_seq} wp={wp_id} ({role}) -> "
                  f"_history/{os.path.basename(sub)}")
    return sub


def quarantine_output(cfg, drop, wp_id: str, reason: str) -> str:
    """Move malformed or scope-violating drop-box output into `_runner/quarantine/` for inspection.
    Returns the quarantine path. Folder name is `<ts>_<wp>_quarantine` — timestamp-first, role tag last,
    matching `_history`/`work` so quarantine entries sort chronologically like everything else."""
    dest = os.path.join(cfg.quarantine_dir, f"{ts_compact()}_{_safe(wp_id)}_quarantine")
    os.makedirs(dest, exist_ok=True)
    drop.archive_to(dest)
    atomic_write_text(os.path.join(dest, "_reason.txt"), f"{utcnow()}\n{reason}\n")
    append_runlog(cfg.runlog_path,
                  f"{utcnow()} | quarantine | wp={wp_id} -> quarantine/{os.path.basename(dest)} | {reason}")
    return dest


# --------------------------------------------------------------------------- #
# Completion artifacts.
# --------------------------------------------------------------------------- #
def write_completion_artifacts(cfg, command_center, *, mode: str, infra_degraded: bool,
                               degraded_review_used: bool, terminal_gate: dict,
                               package_meta: Dict[str, dict],
                               upstream_escalations: List[str]) -> dict:
    """Write the three completion artifacts at the implementation root and return the
    implementation-manifest dict. `package_meta` maps wp_id -> {review_mode, validation_mode,
    artifacts}."""
    finalized, total = command_center.counts()
    packages = []
    for p in command_center.non_superseded():
        meta = package_meta.get(p.id, {})
        packages.append({
            "id": p.id, "class": p.wp_class, "status": p.status,
            "artifacts": p.artifact_paths(),
            "review_mode": meta.get("review_mode"),
            "validation_mode": meta.get("validation_mode"),
            "ledger": f"_runner/ledgers/{p.id}.jsonl",
        })
    impl_manifest = {
        "run_slug": cfg.run_slug,
        "completed_at": utcnow(),
        "mode": mode,
        "infra_degraded": infra_degraded,
        "degraded_review_used": degraded_review_used,
        "packages_finalized": finalized,
        "packages_total": total,
        "terminal_gate": terminal_gate,
        "upstream_escalations": upstream_escalations,
        "packages": packages,
    }
    os.makedirs(cfg.implementation_root, exist_ok=True)
    atomic_write_json(os.path.join(cfg.implementation_root, "implementation-manifest.json"),
                      impl_manifest)
    atomic_write_text(os.path.join(cfg.implementation_root, "final-status-summary.md"),
                      _render_summary(cfg, impl_manifest))
    # Canonical run.log twin at the implementation root.
    if os.path.isfile(cfg.runlog_path):
        try:
            shutil.copyfile(cfg.runlog_path, os.path.join(cfg.implementation_root, "run.log"))
        except Exception:
            pass
    return impl_manifest


def _render_summary(cfg, m: dict) -> str:
    tg = m.get("terminal_gate") or {}
    esc = m.get("upstream_escalations") or []
    lines = [
        f"# {cfg.run_slug} — implementation final status",
        "",
        f"Completed: {m['completed_at']}",
        f"Validation mode: **{m['mode']}**"
        + ("  (infra-degraded)" if m["infra_degraded"] else "")
        + ("  (degraded-review used)" if m["degraded_review_used"] else ""),
        f"Packages finalized: **{m['packages_finalized']}/{m['packages_total']}**",
        f"Terminal integration gate: **{tg.get('result', 'n/a')}**"
        + (f" ({tg.get('id')})" if tg.get('id') else ""),
        "",
    ]
    if esc:
        lines.append("## Upstream escalation artifacts")
        lines.append("")
        for e in esc:
            lines.append(f"- {e}")
        lines.append("")
    lines.append("## Packages")
    lines.append("")
    lines.append("| id | class | status | review | validation |")
    lines.append("|----|-------|--------|--------|------------|")
    for p in m["packages"]:
        lines.append(f"| {p['id']} | {p['class']} | {p['status']} | "
                     f"{p.get('review_mode') or '-'} | {p.get('validation_mode') or '-'} |")
    lines.append("")
    return "\n".join(lines)


def _safe(s: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in s)[:64]

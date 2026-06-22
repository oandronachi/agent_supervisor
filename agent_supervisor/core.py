"""Shared crash-safe primitives — the small, domain-agnostic core.

Everything the runner persists (the DevBaton, command-center rewrites, ledgers, run.log, published
files) goes through these helpers so a crash can never leave a half-written file on disk. The
atomic write is `temp file in the same dir + fsync + os.replace`, which is atomic only WITHIN one
volume — hence the spec's requirement that control state and the project repo live on a local fixed
NTFS drive (no UNC / OneDrive / WSL2 for the control folder).

Every persistence path in the runner funnels through these helpers, so the crash-safety guarantee
holds uniformly across the baton, ledgers, command-center rewrites, and published files.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone
from typing import Any


def utcnow() -> str:
    """Current UTC time as an ISO-8601 'Z' string (e.g. 2026-06-11T13:33:11Z). Used for every
    timestamp so logs, deadlines, ledger events, and archive names are all comparable."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ts_compact() -> str:
    """utcnow() with ':' and '-' stripped (e.g. 20260611T133311Z) — safe as a file/folder name."""
    return utcnow().replace("-", "").replace(":", "")


def sha256_bytes(data: bytes) -> str:
    """SHA-256 hex of a byte string."""
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str) -> str:
    """Streaming SHA-256 of a file's bytes (64 KiB chunks, so it scales to large artifacts). The
    runner uses this to verify a manifest-declared hash matches the file the agent actually wrote."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def normalize_lf(text: str) -> str:
    """Normalize CRLF/CR line endings to LF. Agents on Windows (notably Codex) emit CRLF; the
    runner stores everything LF so hashes and diffs are stable across platforms."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def atomic_write_text(path: str, text: str) -> None:
    """Crash-safe text write: write to a unique temp file in the SAME directory, flush + fsync, then
    os.replace() it over the destination. os.replace is atomic only within one volume."""
    # The temp file must sit in the SAME directory as the destination: os.replace() is only atomic
    # when source and target are on one volume, and writing the temp alongside the target guarantees that.
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    # Unique temp name (process id + millisecond clock) so two concurrent writers can't collide.
    tmp = os.path.join(d, f".{os.path.basename(path)}.tmp.{os.getpid()}.{int(time.time() * 1000)}")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())   # force buffered bytes to the physical disk BEFORE the swap — a crash here loses only the temp
    os.replace(tmp, path)       # the atomic swap: a reader always sees either the old file or the whole new one, never a partial


def atomic_write_bytes(path: str, data: bytes) -> None:
    """Crash-safe binary write (same temp+fsync+replace dance as atomic_write_text). Used when
    publishing arbitrary agent-produced source files, which may not be UTF-8 text."""
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, f".{os.path.basename(path)}.tmp.{os.getpid()}.{int(time.time() * 1000)}")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def atomic_write_json(path: str, obj: Any) -> None:
    """Atomically write `obj` as pretty JSON (the on-disk format for the DevBaton, the
    implementation manifest, and validation summaries)."""
    atomic_write_text(path, json.dumps(obj, indent=2, sort_keys=False) + "\n")


def read_json(path: str) -> Any:
    """Load JSON, tolerating a UTF-8 BOM (utf-8-sig) because some agents prefix files with one."""
    with open(path, "r", encoding="utf-8-sig") as fh:
        return json.load(fh)


def read_text(path: str) -> str:
    """Read a text file as utf-8-sig (tolerates a BOM)."""
    with open(path, "r", encoding="utf-8-sig") as fh:
        return fh.read()


def append_jsonl(path: str, obj: Any) -> None:
    """Append one JSON object as a line to a .jsonl file (the package-ledger format). The append
    itself is the durability boundary: each event is a complete, self-contained line."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(obj, sort_keys=False) + "\n")


def read_jsonl(path: str) -> list:
    """Read all events from a .jsonl ledger (skipping blank/garbage lines), oldest first."""
    out = []
    if not os.path.isfile(path):
        return out
    with open(path, "r", encoding="utf-8-sig") as fh:
        for line in fh:
            s = line.strip()
            if not s:
                continue
            try:
                out.append(json.loads(s))
            except ValueError:
                continue
    return out


# --------------------------------------------------------------------------- #
# run.log — the human-readable, append-only audit trail of every turn / event.
# --------------------------------------------------------------------------- #
_RUNLOG_HEADER = (
    "# run.log - agent_supervisor progress log.\n"
    "# <ts> | <kind> | wp=<id> | role=<role> | agent=<id> | <detail>\n"
)


def append_runlog(runlog_path: str, line: str) -> None:
    """Append one audit line to run.log, writing the column header first if the file is new. The
    log is created on the fly, so a first run needs no pre-existing file."""
    os.makedirs(os.path.dirname(os.path.abspath(runlog_path)), exist_ok=True)
    new = not os.path.exists(runlog_path)
    with open(runlog_path, "a", encoding="utf-8", newline="\n") as fh:
        if new:
            fh.write(_RUNLOG_HEADER)
        fh.write(line.rstrip("\n") + "\n")


HISTORICAL_DIR = "_historical_files"   # superseded files are archived here, at the output-folder root
HISTORICAL_LOG = "_moved.log"          # self-documenting record of every archived move, inside _historical_files


def _record_historical_move(archive_root: str, original_path: str, backup_path: str) -> None:
    """Append one line to <archive_root>/_historical_files/_moved.log noting WHAT was superseded, WHERE
    it was archived, and WHEN -- so the archive is self-documenting. Best-effort (never fails a publish)."""
    log = os.path.join(archive_root, HISTORICAL_DIR, HISTORICAL_LOG)
    try:
        was = os.path.relpath(original_path, archive_root).replace(os.sep, "/")
        now = os.path.relpath(backup_path, archive_root).replace(os.sep, "/")
        first = not os.path.exists(log)
        with open(log, "a", encoding="utf-8") as fh:
            if first:
                fh.write("# agent_supervisor -- _historical_files move log\n"
                         "# A line is appended whenever a published artifact would have overwritten an\n"
                         "# existing file: the prior file is MOVED here instead of being clobbered.\n"
                         "# format:  <when, UTC>  |  was: <original path, relative to the output root>  "
                         "|  archived to: <path under _historical_files>\n\n")
            fh.write(f"{utcnow()}  |  was: {was}  |  archived to: {now}\n")
    except OSError:
        pass


def backup_if_exists(path: str, archive_root: str = None, tag: str = "existing") -> str | None:
    """If `path` exists, move it aside to a timestamped backup and return the backup path (else None).
    The name is `<ts>_<tag>_<name>_` (tag defaults to 'existing' for a file superseded on replace; pass
    tag='deleted' for an intentional removal): the sortable timestamp PREFIX keeps versions ordered, and the
    TRAILING underscore changes the extension (scope.hpp -> ..._existing_scope.hpp_) so a bulk include /
    glob like '*.hpp' never picks the backup up by mistake.

    When `archive_root` is given, the backup is MOVED OUT of the source tree into
    `<archive_root>/_historical_files/<dir-of-path-relative-to-archive_root>/`, so superseded files
    never pollute the published output tree, and the move is recorded in `_historical_files/_moved.log`
    (what / where / when). `archive_root` is the project/output root (where `_runner/` is created). The
    relative directory is preserved for traceability; a path outside archive_root (or on another volume)
    is archived flat. Without `archive_root` the backup stays beside the original (legacy behavior)."""
    if not os.path.exists(path):
        return None                          # nothing to supersede — the caller may write a brand-new file
    ts = ts_compact()
    src_dir = os.path.dirname(path)
    base = os.path.basename(path)
    if archive_root:
        # Mirror the file's sub-path under _historical_files/ so the archive stays traceable, e.g.
        #   <archive_root>/src/x.hpp  ->  <archive_root>/_historical_files/src/<ts>_existing_x.hpp_
        rel_dir = ""
        try:
            r = os.path.relpath(src_dir, archive_root)
            # Keep that sub-path only if the file genuinely lives inside archive_root (not "..", not absolute).
            if r not in (".", "") and not r.startswith("..") and not os.path.isabs(r):
                rel_dir = r
        except ValueError:
            rel_dir = ""    # different drive -> archive flat
        out_dir = os.path.join(archive_root, HISTORICAL_DIR, *(rel_dir.split(os.sep) if rel_dir else []))
        os.makedirs(out_dir, exist_ok=True)
    else:
        out_dir = src_dir                    # legacy mode: leave the backup right beside the original
    # Backup name is "<ts>_<tag>_<name>_"; if two land in the same millisecond, disambiguate with a counter.
    backup = os.path.join(out_dir, f"{ts}_{tag}_{base}_")
    i = 0
    while os.path.exists(backup):
        i += 1
        backup = os.path.join(out_dir, f"{ts}_{i}_{tag}_{base}_")
    try:
        os.replace(path, backup)            # atomic within one volume
    except OSError:
        import shutil
        shutil.move(path, backup)           # cross-volume fallback (non-atomic, but it's only a backup)
    if archive_root:
        _record_historical_move(archive_root, path, backup)   # self-document the move in _historical_files/_moved.log
    return backup


def safe_relpath(ref: str) -> str | None:
    """Normalize a relative path to a SAFE form (forward slashes, no leading slash, no drive letter,
    no '..' traversal) so a nested destination like src/app/feature.py is preserved while
    still being confined under a root. Returns None if empty or unsafe. The runner uses this to
    guarantee no manifest `dest` or output reference can escape the project tree."""
    s = (ref or "").strip().replace("\\", "/")   # accept Windows '\' too, normalize to '/'
    if not s or s.startswith("/"):
        return None                              # reject empty input and absolute-from-root paths
    if len(s) >= 2 and s[1] == ":":  # drive letter, e.g. C:\...
        return None                              # reject absolute Windows paths
    parts = [p for p in s.split("/") if p not in ("", ".")]   # drop empty and '.' segments
    if not parts or any(p == ".." for p in parts):
        return None                              # reject '..' so a dest can never climb out of the project root
    return "/".join(parts)

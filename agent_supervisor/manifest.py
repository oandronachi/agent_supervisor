"""patch_manifest.json — the implementer's structured handback.

An implementer never edits canonical state. It writes complete changed files under
`<drop-box>/files/<relative-destination>` and describes them in a manifest the runner harvests,
hash-verifies, and (after the scope guard) publishes. The runner computes diffs itself; unified
diffs are advisory only.

Manifest shape (schema_version 1):
    {
      "schema_version": 1,
      "work_package_id": "...",
      "role": "implementer",
      "baseline_rev": "...",
      "files": [
        {"src": "files/include/example.hpp", "dest": "include/example.hpp",
         "sha256": "hex", "work_product_class": "<class>"}
      ],
      "deletions": ["path/to/remove.ext"],   # optional: in-scope paths to remove (the runner MOVES each to
                                             # _historical_files as <ts>_deleted_<name>; nothing is destroyed)
      "commands_run": [{"cmd": "...", "cwd": "...", "exit_code": 0, "summary": "..."}],
      "smoke_results": [],
      "notes": ""
    }
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from .core import read_json, safe_relpath, sha256_file


@dataclass
class ManifestFile:
    src: str
    dest: str
    sha256: Optional[str]
    work_product_class: Optional[str]


@dataclass
class Manifest:
    schema_version: int
    work_package_id: str
    role: str
    baseline_rev: Optional[str]
    files: List[ManifestFile]
    deletions: list = field(default_factory=list)   # repo paths to remove (moved to _historical_files/<ts>_deleted_<name>)
    commands_run: list = field(default_factory=list)
    smoke_results: list = field(default_factory=list)
    notes: str = ""
    raw: dict = field(default_factory=dict)


def parse(path: str) -> Manifest:
    """Load and shape a manifest. Raises ValueError on a manifest that can't even be parsed into the
    basic structure (a hard reject)."""
    d = read_json(path)
    if not isinstance(d, dict):
        raise ValueError("manifest is not a JSON object")
    files = []
    for f in d.get("files", []) or []:
        if not isinstance(f, dict):
            raise ValueError("a files[] entry is not an object")
        files.append(ManifestFile(
            src=str(f.get("src", "")).strip(),
            dest=str(f.get("dest", "")).strip(),
            sha256=(str(f["sha256"]).strip() if f.get("sha256") else None),
            work_product_class=(str(f["work_product_class"]).strip().upper()
                                if f.get("work_product_class") else None),
        ))
    deletions = [str(x).strip().replace("\\", "/").strip("/")
                 for x in (d.get("deletions", []) or []) if str(x).strip()]
    return Manifest(
        schema_version=int(d.get("schema_version", 0)),
        work_package_id=str(d.get("work_package_id", "")).strip(),
        role=str(d.get("role", "")).strip(),
        baseline_rev=(str(d["baseline_rev"]).strip() if d.get("baseline_rev") else None),
        files=files,
        deletions=deletions,
        commands_run=list(d.get("commands_run", []) or []),
        smoke_results=list(d.get("smoke_results", []) or []),
        notes=str(d.get("notes", "")),
        raw=d,
    )


def validate(manifest: Manifest, drop, expected_wp_id: str, require_hash: bool,
             expected_class: Optional[str] = None) -> Tuple[bool, List[str]]:
    """Structurally validate a parsed manifest against the drop-box that produced it. Checks:
      * schema_version == 1 and work_package_id matches the assigned package;
      * at least one file is declared;
      * every `src` exists under the drop-box and its declared sha256 (required iff require_hash)
        matches the bytes on disk;
      * every `dest` is a safe relative path;
      * declared work_product_class agrees with the package class (when given).
    Returns (ok, errors). This is the hash + presence gate; the SCOPE guard is applied separately.
    """
    errors: List[str] = []
    if manifest.schema_version != 1:
        errors.append(f"unsupported schema_version {manifest.schema_version} (expected 1)")
    if manifest.work_package_id != expected_wp_id:
        errors.append(f"manifest work_package_id '{manifest.work_package_id}' "
                      f"!= assigned '{expected_wp_id}'")
    if not manifest.files and not manifest.deletions:
        errors.append("manifest declares no files or deletions")
    for f in manifest.files:
        if not f.src or not f.dest:
            errors.append(f"file entry missing src/dest: {f}")
            continue
        if safe_relpath(f.dest) is None:
            errors.append(f"unsafe dest path: {f.dest}")   # dest must stay inside the tree (no abs path, no '..')
        src_abs = drop.staged_file(f.src)
        import os
        if not os.path.isfile(src_abs):
            errors.append(f"declared src not in drop-box: {f.src}")   # agent listed a file it didn't actually write
            continue
        if f.sha256:
            # Re-hash the staged bytes and compare: catches truncation/corruption and proves the file
            # the agent hashed is byte-for-byte the file we're about to publish.
            actual = sha256_file(src_abs)
            if actual.lower() != f.sha256.lower():
                errors.append(f"sha256 mismatch for {f.dest} (declared {f.sha256[:12]}…, "
                              f"actual {actual[:12]}…)")
        elif require_hash:
            errors.append(f"missing required sha256 for {f.dest}")   # a shelled agent must always hash its output
        if expected_class and f.work_product_class and f.work_product_class != expected_class:
            errors.append(f"file {f.dest} class {f.work_product_class} != package class {expected_class}")
    for dp in manifest.deletions:
        if safe_relpath(dp) is None:
            errors.append(f"unsafe deletion path: {dp}")   # a deletion must stay inside the tree (no abs, no '..')
    return (len(errors) == 0), errors

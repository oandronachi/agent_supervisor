"""The agent drop-box — the only place an agent may write.

Agents never edit canonical project state. An implementer turn writes complete changed files plus a
manifest into a write-scoped drop-box; a reviewer turn writes a verdict. The runner reads the markers
and produced artifacts from here, validates them, and is the SOLE applier of canonical state.

Implementer drop-box layout:
    started.json              written when the agent begins (agent_id, turn_seq, role, wp_id)
    heartbeat                 touched periodically so the runner can detect a stall
    patch_manifest.json       the manifest (see manifest.py): files[], commands_run[], smoke_results[]
    files/<relative-dest>     each complete changed file, laid out by its destination path
    output-references.txt     optional list of extra produced paths
    <package-id>.done         completion marker (JSON: agent_id, turn_seq, wp_id)
    error.txt                 written instead, if the agent is blocked

Reviewer drop-box layout:
    started.json, heartbeat, <package-id>.done as above, plus
    review.json               {verdict: approved|rework, reason, artifact_ptr, clause_ptr, notes}
"""

from __future__ import annotations

import json
import os
import time
from typing import List, Optional

from .core import read_json, ts_compact, utcnow


class DropBox:
    """A thin accessor over an agent's write-scoped folder. Reads markers + produced files; can
    archive a finished turn's contents into the consolidated history."""

    OUTPUT_LIST = "output-references.txt"
    MANIFEST = "patch_manifest.json"
    REVIEW = "review.json"

    def __init__(self, path: str):
        self.path = path

    def ensure(self) -> None:
        os.makedirs(self.path, exist_ok=True)

    def _p(self, name: str) -> str:
        return os.path.join(self.path, name)

    # ---- liveness markers ------------------------------------------------- #
    def read_started(self) -> Optional[dict]:
        p = self._p("started.json")
        if os.path.isfile(p):
            try:
                return read_json(p)
            except Exception:
                return {"raw": True}
        if os.path.isfile(self._p("started")):
            return {"touch": True}
        return None

    def heartbeat_age_sec(self) -> Optional[float]:
        for cand in ("heartbeat", "heartbeat.json", "heartbeat.txt"):
            p = self._p(cand)
            if os.path.isfile(p):
                return max(0.0, time.time() - os.path.getmtime(p))
        return None

    def find_done(self) -> Optional[str]:
        self.ensure()
        for name in sorted(os.listdir(self.path)):
            if name.endswith(".done") and os.path.isfile(self._p(name)):
                return self._p(name)
        return None

    def read_done(self, done_path: str) -> dict:
        try:
            return read_json(done_path)
        except Exception:
            return {"raw": True}

    def find_error(self) -> Optional[str]:
        p = self._p("error.txt")
        return p if os.path.isfile(p) else None

    def read_error(self) -> str:
        p = self._p("error.txt")
        if not os.path.isfile(p):
            return ""
        try:
            with open(p, "r", encoding="utf-8-sig") as fh:
                return fh.read().strip()[:20000]
        except OSError:
            return ""

    # ---- implementer output ----------------------------------------------- #
    def manifest_path(self) -> str:
        return self._p(self.MANIFEST)

    def has_manifest(self) -> bool:
        return os.path.isfile(self.manifest_path())

    def files_root(self) -> str:
        return self._p("files")

    def staged_file(self, src_rel: str) -> str:
        """Absolute path of a manifest `src` entry (e.g. 'files/include/x.hpp') inside the drop-box."""
        return os.path.join(self.path, *src_rel.split("/"))

    def read_output_references(self) -> List[str]:
        p = self._p(self.OUTPUT_LIST)
        if not os.path.isfile(p):
            return []
        refs = []
        try:
            with open(p, "r", encoding="utf-8-sig") as fh:
                for line in fh:
                    s = line.strip()
                    if s and not s.startswith("#"):
                        refs.append(s)
        except OSError:
            pass
        return refs

    # ---- reviewer output -------------------------------------------------- #
    def has_review(self) -> bool:
        return os.path.isfile(self._p(self.REVIEW))

    def read_review(self) -> Optional[dict]:
        p = self._p(self.REVIEW)
        if not os.path.isfile(p):
            return None
        try:
            return read_json(p)
        except Exception:
            return {"verdict": "rework", "reason": "review-finding",
                    "notes": "unparseable review.json"}

    # ---- housekeeping ----------------------------------------------------- #
    def loose_entries(self) -> List[str]:
        if not os.path.isdir(self.path):
            return []
        return [n for n in os.listdir(self.path) if not n.startswith(".keep")]

    def write_rejection(self, reason: str) -> None:
        from .core import atomic_write_text
        atomic_write_text(self._p("rejection.txt"), f"{utcnow()}\n{reason}\n")

    def archive_to(self, dest: str, skip=None) -> Optional[str]:
        """Move this drop-box's loose entries (files and dirs) into `dest` (created if needed);
        names in `skip` are left in place. Returns dest if anything moved, else None."""
        self.ensure()
        skip = set(skip or ())
        loose = [n for n in self.loose_entries() if n not in skip]
        if not loose:
            return None
        os.makedirs(dest, exist_ok=True)
        for n in loose:
            try:
                os.replace(os.path.join(self.path, n), os.path.join(dest, n))
            except OSError:
                pass
        return dest

    def clear(self) -> None:
        """Remove all loose entries (used after a turn is fully archived)."""
        import shutil
        if not os.path.isdir(self.path):
            return
        for n in self.loose_entries():
            full = os.path.join(self.path, n)
            try:
                if os.path.isdir(full):
                    shutil.rmtree(full, ignore_errors=True)
                else:
                    os.remove(full)
            except OSError:
                pass


def write_started(drop_path: str, agent_id: str, turn_seq: int, role: str, wp_id: str) -> None:
    """Convenience used by the mock agent (and documenting the contract): write a started.json."""
    from .core import atomic_write_json
    os.makedirs(drop_path, exist_ok=True)
    atomic_write_json(os.path.join(drop_path, "started.json"),
                      {"agent_id": agent_id, "turn_seq": turn_seq, "role": role,
                       "wp_id": wp_id, "at": utcnow()})


def touch_heartbeat(drop_path: str) -> None:
    os.makedirs(drop_path, exist_ok=True)
    with open(os.path.join(drop_path, "heartbeat"), "w", encoding="utf-8") as fh:
        fh.write(ts_compact())


def write_done(drop_path: str, agent_id: str, turn_seq: int, wp_id: str, extra: dict = None) -> None:
    from .core import atomic_write_json
    rec = {"agent_id": agent_id, "turn_seq": turn_seq, "wp_id": wp_id, "at": utcnow()}
    if extra:
        rec.update(extra)
    atomic_write_json(os.path.join(drop_path, f"{wp_id}.done"), rec)

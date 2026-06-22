"""Unified, self-resolving escalation for contested/infeasible specs — pure decision logic.

A spec-decision (from either entry point — the spec-feasibility debate on a stuck VALIDATE, or the
reviewer deliberation on a stuck REVIEW) is a HYPOTHESIS. The runner records it, applies it, then
verifies it against the next outcome. If the SAME failure persists, the package escalates one rung;
the ladder is bounded and its terminal rung is a deterministic AUTO-RESOLVE the runner can always
complete on its own — so a package never escalates to a human and never livelocks to the rework cap.

Rungs (each recorded as a spec-decision):
    1 advisory     "spec is satisfiable — fix the implementation/lock"
    2 override     advisory didn't resolve it -> relax/repin the offending constraint
    3 auto-resolve terminal: runner relaxes/waives the blocking clause and finalizes (never human)

This module is intentionally PURE and domain-agnostic: it reasons only about whether the failure
changed after the last decision, never about Python/wheels/specific tools.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from typing import List, Optional

RUNG_NONE, RUNG_ADVISORY, RUNG_OVERRIDE, RUNG_AUTO = 0, 1, 2, 3


def failure_signature(detail: str) -> str:
    """A stable fingerprint of a failure that ignores volatile bits (numbers/versions, hex/hashes,
    file-system paths, temp names, timestamps) so "the same failure" can be recognized across attempts
    regardless of stack or wording. Empty input -> ''."""
    s = (detail or "").lower()
    if not s.strip():
        return ""
    s = re.sub(r"[a-z]:\\[^\s\"']+", " ", s)          # windows paths
    s = re.sub(r"/[^\s\"']+", " ", s)                   # unix paths
    s = re.sub(r"0x[0-9a-f]+", " ", s)                  # hex addresses
    s = re.sub(r"\b[0-9a-f]{8,}\b", " ", s)             # hashes/ids
    s = re.sub(r"\d+", " ", s)                          # versions / line numbers / counts
    s = re.sub(r"[^a-z ]+", " ", s)                     # punctuation
    s = re.sub(r"\s+", " ", s).strip()
    return hashlib.sha1(s.encode("utf-8", "ignore")).hexdigest()[:12]


def plan(stage: Optional[dict], *, stuck: bool, signature: str, rework_iter: int,
         verify_after: int) -> tuple:
    """Decide the next action for a stuck package. Returns (action, rung):

      ('none', 0)          nothing to do (not stuck, no pending decision)
      ('debate', rung)     run a spec-feasibility debate at `rung` (1=advisory, 2=override)
      ('reset', 0)         the last decision CHANGED the failure -> progress; clear the stage
      ('wait', rung)       a decision is pending but hasn't had `verify_after` attempts yet
      ('auto-resolve', 3)  both attempt rungs exhausted on the SAME failure -> terminal self-resolve

    Pure + bounded: the rung only ever increases, and it tops out at auto-resolve, so escalation
    always terminates."""
    if not stage:
        return ("debate", RUNG_ADVISORY) if stuck else ("none", RUNG_NONE)
    if signature and signature != stage.get("signature"):
        return ("reset", RUNG_NONE)                     # the decision moved the failure -> progress
    if rework_iter - int(stage.get("rework_at", 0)) < max(1, verify_after):
        return ("wait", int(stage.get("rung", RUNG_ADVISORY)))
    nxt = int(stage.get("rung", RUNG_ADVISORY)) + 1
    if nxt >= RUNG_AUTO:
        return ("auto-resolve", RUNG_AUTO)
    return ("debate", nxt)


def make_stage(rung: int, signature: str, rework_iter: int, dec_id: str = "") -> dict:
    """The escalation state stashed per package after a decision is recorded."""
    return {"rung": int(rung), "signature": signature or "", "rework_at": int(rework_iter),
            "dec_id": dec_id}


def pick_review_resolution(positions: List[dict]) -> Optional[str]:
    """Deterministic tie-break for a non-converging REVIEW (so the terminal auto-resolve isn't
    arbitrary): the resolution proposed by the most reviewers; else an independent/cross-vendor
    reviewer's proposal; else any proposal; else None (caller relaxes the contested clause)."""
    props = [str(p.get("proposed_resolution")).strip() for p in (positions or [])
             if str(p.get("proposed_resolution") or "").strip()]
    if not props:
        return None
    common, n = Counter(props).most_common(1)[0]
    if n >= 2:
        return common
    for p in (positions or []):
        if p.get("independent") and str(p.get("proposed_resolution") or "").strip():
            return str(p["proposed_resolution"]).strip()
    return props[0]

"""DevBaton (per-turn durable state) + per-package ledgers.

`DevBaton` is the single source of truth for "what is the runner doing right now": which package,
which agent, which role, which phase, on which baseline. It is written atomically at every phase
transition, so a crash can never leave the runner unsure where it was.

Package ledgers are append-only JSONL files under `<output-folder>/_runner/ledgers/<wp_id>.jsonl`.
Every implement / validate / review / rework / block / finalize event is one line. The ledger is the
durable, replayable history the runner uses to RESUME: it recomputes a package's status from the
canonical command-center field plus the latest ledger event, and if they disagree it quarantines
loose drop-box/worktree output and resumes from the last consistent canonical state.
"""

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass, field
from typing import List, Optional

from .core import append_jsonl, atomic_write_json, read_json, read_jsonl, utcnow

# Baton phases — the value of the baton's `phase` field, i.e. where one turn is in its lifecycle.
PHASE_AWAITING_OUTPUT = "awaiting-output"   # armed; waiting for the agent to write its drop-box output
PHASE_APPLYING = "applying"                 # output received; runner is harvesting/validating it
PHASE_PAUSED = "paused"                     # quota-pause: waiting until pause_until
PHASE_COMPLETE = "complete"                 # the run is finished

ROLE_IMPLEMENTER = "implementer"
ROLE_REVIEWER = "reviewer"


@dataclass
class DevBaton:
    """Per-turn durable JSON, written atomically by the runner. These field names ARE the on-disk
    `dev_baton.json` contract — the file a resumed run reads back to recover exactly where it was."""
    run_slug: str
    run_id: str
    turn_seq: int
    active_agent: Optional[str]
    vendor: Optional[str]
    role: str
    phase: str
    project_root: str
    canonical_root: str
    command_center_path: str
    work_package_id: Optional[str]
    work_package_class: Optional[str]
    baseline_rev: Optional[str]
    expected_manifest: str = "patch_manifest.json"
    drop_box: str = ""
    worktree_path: str = ""
    attempt: int = 1
    rework_iter: int = 0
    review_required_vendor: Optional[str] = None
    last_validation_summary: Optional[dict] = None
    deadline: Optional[str] = None
    pause_until: Optional[str] = None
    failure_class: Optional[str] = None
    updated_at: str = ""

    @staticmethod
    def new_run_id() -> str:
        return str(uuid.uuid4())

    def to_dict(self) -> dict:
        d = asdict(self)
        d["_written_by"] = "agent_supervisor"
        return d

    @staticmethod
    def from_path(path: str) -> "DevBaton":
        d = read_json(path)
        d.pop("_written_by", None)
        # Tolerate older/partial batons: only the structural keys are required.
        return DevBaton(
            run_slug=d["run_slug"], run_id=d.get("run_id", DevBaton.new_run_id()),
            turn_seq=int(d.get("turn_seq", 1)), active_agent=d.get("active_agent"),
            vendor=d.get("vendor"), role=d.get("role", ROLE_IMPLEMENTER),
            phase=d.get("phase", PHASE_AWAITING_OUTPUT), project_root=d.get("project_root", ""),
            canonical_root=d.get("canonical_root", ""),
            command_center_path=d.get("command_center_path", ""),
            work_package_id=d.get("work_package_id"), work_package_class=d.get("work_package_class"),
            baseline_rev=d.get("baseline_rev"),
            expected_manifest=d.get("expected_manifest", "patch_manifest.json"),
            drop_box=d.get("drop_box", ""), worktree_path=d.get("worktree_path", ""),
            attempt=int(d.get("attempt", 1)), rework_iter=int(d.get("rework_iter", 0)),
            review_required_vendor=d.get("review_required_vendor"),
            last_validation_summary=d.get("last_validation_summary"),
            deadline=d.get("deadline"), pause_until=d.get("pause_until"),
            failure_class=d.get("failure_class"), updated_at=d.get("updated_at", ""),
        )

    def write(self, path: str) -> None:
        """Stamp updated_at and atomically persist. Called at every phase transition."""
        self.updated_at = utcnow()
        atomic_write_json(path, self.to_dict())


# --------------------------------------------------------------------------- #
# Package ledgers (append-only JSONL).
# --------------------------------------------------------------------------- #
@dataclass
class LedgerEvent:
    """One durable event in a package's ledger. `kind` tags the lifecycle action
    (implement / validate / review / rework / block / finalize / quota-pause)."""
    kind: str
    turn_seq: int
    role: str
    agent_id: Optional[str]
    vendor: Optional[str]
    next_status: Optional[str]
    baseline_rev: Optional[str] = None
    manifest_sha256: Optional[str] = None
    validation_summary: Optional[dict] = None
    review_verdict: Optional[str] = None
    reason: Optional[str] = None
    artifact_ptr: Optional[str] = None
    clause_ptr: Optional[str] = None
    notes: Optional[str] = None
    event_id: str = ""
    timestamp: str = ""

    def to_dict(self) -> dict:
        d = asdict(self)
        if not d["event_id"]:
            d["event_id"] = str(uuid.uuid4())
        if not d["timestamp"]:
            d["timestamp"] = utcnow()
        return d


def ledger_path(ledgers_dir: str, wp_id: str) -> str:
    """Path of a package's ledger file. The wp_id is used verbatim (work-package ids are required to
    be filesystem-safe: letters, digits, underscore, hyphen)."""
    import os
    safe = wp_id.replace("/", "_")
    return os.path.join(ledgers_dir, f"{safe}.jsonl")


def append_event(ledgers_dir: str, wp_id: str, event: LedgerEvent) -> dict:
    """Append one event to a package's ledger and return the written record."""
    rec = event.to_dict()
    append_jsonl(ledger_path(ledgers_dir, wp_id), rec)
    return rec


def read_events(ledgers_dir: str, wp_id: str) -> List[dict]:
    """All ledger events for a package, oldest first."""
    return read_jsonl(ledger_path(ledgers_dir, wp_id))


def latest_status(ledgers_dir: str, wp_id: str) -> Optional[str]:
    """The most recent `next_status` recorded for a package in its ledger, or None if no events."""
    events = read_events(ledgers_dir, wp_id)
    for ev in reversed(events):
        if ev.get("next_status"):
            return ev["next_status"]
    return None


def latest_block_reason(ledgers_dir: str, wp_id: str) -> Optional[str]:
    """The reason recorded on the most recent `block` event for a package, or None. Used on resume to
    decide whether a `blocked` package was blocked for a TRANSIENT/external condition (reviewer or agent
    availability, quota) that should auto-requeue, vs. a genuine block that must stay put."""
    for ev in reversed(read_events(ledgers_dir, wp_id)):
        if ev.get("kind") == "block":
            return ev.get("reason")
    return None


def latest_rework_iter(ledgers_dir: str, wp_id: str) -> int:
    """Count the rework rows in a package's ledger (= how many times it has been returned for
    rework). Used to enforce the K-iteration rework bound before a package is blocked and escalated."""
    return sum(1 for ev in read_events(ledgers_dir, wp_id) if ev.get("kind") == "rework")

"""Authoritative validation — infra harness when present, fallback lanes when not.

The runner runs validation itself, in a CLEAN checkout (canonical baseline + only the harvested
files), so a package is judged on exactly what would be published — never on drop-box scratch or an
agent's self-reported smoke checks.

When the infra descriptor (`infra-adapter.json`) defines a validate command, the runner invokes THAT
in a clean checkout and parses its result per the descriptor (see `infra.run_harness`); mode `full`.
Nothing stack-specific is hardcoded here.

Without infra the run is `infra-degraded` and uses fallback lanes:
    repo-shape         expected paths exist
    build-auto         run a detected project build/test command if a known build file exists
    declared-command   run a package-declared validation command if present
    manifest-scope     destinations + hashes validated (carried in from the scope guard)
    review             mandatory reviewer approval (enforced by the work loop, not here)

No-infra success is reported as `infra-degraded`, never as full harness validation.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from typing import List, Optional

from .core import utcnow

# Known build files -> a conservative build/test command for the build-auto fallback lane.
_BUILD_DETECT = [
    ("CMakeLists.txt", ["ctest", "--output-on-failure"]),
    ("Makefile", ["make", "test"]),
    ("pyproject.toml", ["python", "-m", "pytest", "-q"]),
    ("setup.py", ["python", "-m", "pytest", "-q"]),
    ("Cargo.toml", ["cargo", "test"]),
    ("package.json", ["npm", "test"]),
]


@dataclass
class LaneResult:
    name: str
    ok: bool
    detail: str = ""
    skipped: bool = False
    exit_code: Optional[int] = None


@dataclass
class ValidationResult:
    ok: bool
    mode: str                       # 'full' | 'infra-degraded'
    lanes: List[LaneResult] = field(default_factory=list)
    summary: dict = field(default_factory=dict)
    raw: str = ""

    def to_summary_dict(self) -> dict:
        return {
            "ok": self.ok, "mode": self.mode, "at": utcnow(),
            "lanes": [{"name": l.name, "ok": l.ok, "skipped": l.skipped,
                       "exit_code": l.exit_code, "detail": l.detail[:300]} for l in self.lanes],
            "summary": self.summary,
        }


def _run(cmd: List[str], cwd: str, timeout: int):
    """Run a command, capturing output; returns (exit_code, combined_output). A missing executable
    or timeout is surfaced as a non-zero synthetic code rather than an exception."""
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except FileNotFoundError as exc:
        return 127, f"executable not found: {exc}"
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s"
    except Exception as exc:  # pragma: no cover - defensive
        return 1, f"error: {exc}"


def run_fallback_lanes(checkout_dir: str, wp, manifest, scope_ok: bool,
                       timeout: int) -> ValidationResult:
    """Run the infra-degraded fallback lanes (used when no infra descriptor defines a validate
    command). Returns mode='infra-degraded'. The `review` lane is enforced by the work loop, not here."""
    lanes: List[LaneResult] = []

    # repo-shape: every declared artifact path now exists in the checkout.
    missing = [p for p in wp.artifact_paths()
               if not os.path.exists(os.path.join(checkout_dir, *p.split("/")))]
    lanes.append(LaneResult("repo-shape", not missing,
                            detail=("missing: " + ", ".join(missing)) if missing else "all present"))

    # manifest-scope: carried in from the scope guard + manifest hash checks.
    lanes.append(LaneResult("manifest-scope", scope_ok,
                            detail="scope+hashes ok" if scope_ok else "scope/hash violation"))

    # build-auto: run a detected build/test command if a known build file exists, else skip.
    build_lane = LaneResult("build-auto", True, detail="no recognized build file", skipped=True)
    for fname, cmd in _BUILD_DETECT:
        if os.path.isfile(os.path.join(checkout_dir, fname)):
            code, out = _run(cmd, checkout_dir, timeout)
            build_lane = LaneResult("build-auto", code == 0, detail=(out or "")[-1000:],
                                    exit_code=code, skipped=False)
            break
    lanes.append(build_lane)

    # declared-command: a package-declared validation command, if any.
    decl = _declared_command(wp)
    if decl:
        code, out = _run(decl, checkout_dir, timeout)
        lanes.append(LaneResult("declared-command", code == 0, detail=(out or "")[-1000:],
                                exit_code=code))
    else:
        lanes.append(LaneResult("declared-command", True, detail="none declared", skipped=True))

    ok = all(l.ok for l in lanes if not l.skipped)
    return ValidationResult(ok=ok, mode="infra-degraded", lanes=lanes,
                            summary={"lanes": [l.name for l in lanes]})


def _declared_command(wp) -> Optional[List[str]]:
    """A package may declare a validation command via a `validation_command` field or a lane string
    like 'cmd: <...>'. Returns an argv list, or None."""
    raw = wp.fields.get("validation_command")
    if isinstance(raw, list) and raw:
        return [str(x) for x in raw]
    if isinstance(raw, str) and raw.strip():
        return raw.split()
    for lane in wp.lanes:
        s = str(lane).strip()
        if s.lower().startswith("cmd:"):
            return s[4:].strip().split()
    return None


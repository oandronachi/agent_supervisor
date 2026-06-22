"""Destination Scope Guard — the deterministic allowlist that keeps agents in their lane.

Before publishing, the runner validates every manifest `dest` against a per-package scope allowlist.
A destination is allowed only if it is:

  1. a DECLARED package artifact — a literal path, a directory (trailing slash → its whole subtree),
     or a glob in the package's `artifacts` field; or
  2. inside an ADAPTER-declared class root for the package's class — the writable globs the project's
     infra descriptor maps to that class (e.g. an "API" class confined to `include/**`, a "TESTS" class
     to `tests/**`). The class names and their roots are whatever the descriptor declares; no taxonomy
     is built in.

Shared project files (testing/infra_lanes.json, testing/CMakeLists.txt, Unity metadata, package
manifests, lockfiles, generated indexes, shared helpers) are NOT implicit exceptions: they are
allowed only when explicitly listed in a package's `artifacts` (which routes them through rule 1),
or owned by an integration/infra/terminal package whose declared artifacts include them. The
`_runner/**` namespace is runner-owned and never writable by an agent.

Clean validation and reviewer approval cannot override a scope violation: a rejected dest makes the
runner quarantine the output and append a `spec-gap` row, then block or route upstream.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import List, Optional, Tuple

from .core import safe_relpath


# --------------------------------------------------------------------------- #
# Glob matching: '**' matches across '/', '*' within a segment, '?' one char.
# --------------------------------------------------------------------------- #
def _glob_to_regex(pattern: str) -> str:
    rx: List[str] = []
    i, n = 0, len(pattern)
    while i < n:
        if pattern[i:i + 2] == "**":
            rx.append(".*")
            i += 2
            if i < n and pattern[i] == "/":
                rx.append("/?")          # '**/' also matches zero directories
                i += 1
        elif pattern[i] == "*":
            rx.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            rx.append("[^/]")
            i += 1
        else:
            rx.append(re.escape(pattern[i]))
            i += 1
    return "^" + "".join(rx) + "$"


def glob_match(path: str, pattern: str) -> bool:
    """True if `path` (forward-slashed relative path) matches `pattern`. A pattern with no wildcard
    must match exactly; a directory pattern like 'testing/tests/**' matches anything beneath it."""
    path = path.replace("\\", "/").strip("/")
    pattern = pattern.replace("\\", "/").strip("/")
    if not any(ch in pattern for ch in "*?"):
        return path == pattern
    return re.match(_glob_to_regex(pattern), path) is not None


# --------------------------------------------------------------------------- #
# Adapters: declare class roots for a project type.
# --------------------------------------------------------------------------- #
class Adapter:
    """Base adapter: no implicit class roots. Only explicitly-declared artifacts are writable."""
    name = "generic"

    def class_roots(self, wp_class: str) -> List[str]:
        return []

    def class_of_path(self, rel_path: str) -> Optional[str]:
        """Which work-product class a path belongs to by adapter convention, or None if unknown.
        Used by the command center's mixed-class artifact check."""
        return None


def select_adapter(infra_root: Optional[str], infra_subdir: str = "") -> Adapter:
    """Back-compat shim. The runner is DESCRIPTOR-DRIVEN: real class roots come from an InfraSpec via
    `infra.DescriptorAdapter` once `_prep_infra` resolves the project's infra-adapter.json. Before that
    (and when there is no descriptor at all) the adapter is the GENERIC one — no implicit class roots,
    so an agent may write only its declared artifacts. No stack is sniffed or privileged here."""
    return Adapter()


# --------------------------------------------------------------------------- #
# The guard.
# --------------------------------------------------------------------------- #
RUNNER_NAMESPACE = "_runner"


@dataclass
class ScopeResult:
    allowed: bool
    reason: str           # short machine tag: declared-artifact | adapter-class-root:<CLASS> | …
    dest: str


class ScopeGuard:
    """Validates manifest destinations for a single work package against the scope allowlist
    (rule 1: a declared artifact; rule 2: a class root the infra descriptor maps to the package's class)."""

    def __init__(self, adapter: Adapter, grants: Optional[dict] = None):
        self.adapter = adapter
        self.grants = grants if grants is not None else {}   # wp_id -> [granted path/glob] from scope-decisions

    def check(self, dest: str, wp) -> ScopeResult:
        rel = safe_relpath(dest)
        if rel is None:
            return ScopeResult(False, "unsafe-path", dest)
        # The runner namespace is never writable by an agent.
        first = rel.split("/", 1)[0]
        if first == RUNNER_NAMESPACE:
            return ScopeResult(False, "runner-owned-namespace", rel)
        # 1. Declared package artifact (literal, directory subtree, or glob). A '<placeholder>' segment in
        #    a declared path (e.g. 'reports/runs/<run_id>/metrics.json') is a SPEC token, not a literal
        #    folder name: treat it as a single-segment wildcard so a CONCRETE run dir is in scope.
        for pat in wp.artifact_paths():
            patn = pat.replace("\\", "/")
            sp = safe_relpath(pat) or patn.strip("/")
            spw = re.sub(r"<[^<>/]+>", "*", sp)     # '<run_id>' -> '*'
            # A declared DIRECTORY artifact (trailing slash, e.g. 'src/pkg/schemas/') authorizes the
            # whole subtree beneath it. Without this a package can declare the dir (and repo-shape can
            # require it) yet be unable to write ANY file into it -- scope forbids 'src/pkg/schemas/x.py'
            # while repo-shape reports the dir 'missing': an unsatisfiable package.
            if patn.rstrip().endswith("/") and (rel == sp or rel.startswith(sp + "/")
                                                or rel.startswith(re.sub(r"<[^<>/]+>", "*", sp).rstrip("/") + "/")):
                return ScopeResult(True, "declared-artifact-dir", rel)
            if glob_match(rel, spw):
                return ScopeResult(True, "declared-artifact", rel)
        # 2. Adapter-declared class root for this package's class.
        for root in self.adapter.class_roots(wp.wp_class):
            if glob_match(rel, root):
                return ScopeResult(True, f"adapter-class-root:{wp.wp_class}", rel)
        # 3. Runtime scope GRANT — a recorded scope-decision widened this package's lane (its fix needs a
        #    path that is unowned or owned by an already-finalized package). Generic: path-based, never the
        #    _runner namespace (rejected above), no project specifics.
        for pat in (self.grants.get(getattr(wp, "id", ""), ()) if self.grants else ()):
            sp = safe_relpath(pat) or pat.replace("\\", "/").strip("/")
            if rel == sp or (pat.rstrip().endswith("/") and rel.startswith(sp + "/")) or glob_match(rel, sp):
                return ScopeResult(True, "granted-scope", rel)
        return ScopeResult(False, "out-of-scope", rel)

    def check_all(self, dests: List[str], wp) -> Tuple[bool, List[ScopeResult]]:
        """Check every dest; (all_allowed, per-dest results)."""
        results = [self.check(d, wp) for d in dests]
        return all(r.allowed for r in results), results

    def class_of_path(self, rel_path: str) -> Optional[str]:
        return self.adapter.class_of_path(rel_path)

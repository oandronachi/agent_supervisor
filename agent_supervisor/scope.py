"""Destination Scope Guard — the deterministic allowlist that keeps agents in their lane.

Before publishing, the runner validates every manifest `dest` against a per-package scope allowlist.
A destination is allowed only if it is:

  1. a DECLARED package artifact — a literal path or glob in the package's `artifacts` field; or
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

    def __init__(self, adapter: Adapter):
        self.adapter = adapter

    def check(self, dest: str, wp) -> ScopeResult:
        rel = safe_relpath(dest)
        if rel is None:
            return ScopeResult(False, "unsafe-path", dest)
        # The runner namespace is never writable by an agent.
        first = rel.split("/", 1)[0]
        if first == RUNNER_NAMESPACE:
            return ScopeResult(False, "runner-owned-namespace", rel)
        # 1. Declared package artifact (literal or glob).
        for pat in wp.artifact_paths():
            sp = safe_relpath(pat) or pat.replace("\\", "/").strip("/")
            if glob_match(rel, sp):
                return ScopeResult(True, "declared-artifact", rel)
        # 2. Adapter-declared class root for this package's class.
        for root in self.adapter.class_roots(wp.wp_class):
            if glob_match(rel, root):
                return ScopeResult(True, f"adapter-class-root:{wp.wp_class}", rel)
        return ScopeResult(False, "out-of-scope", rel)

    def check_all(self, dests: List[str], wp) -> Tuple[bool, List[ScopeResult]]:
        """Check every dest; (all_allowed, per-dest results)."""
        results = [self.check(d, wp) for d in dests]
        return all(r.allowed for r in results), results

    def class_of_path(self, rel_path: str) -> Optional[str]:
        return self.adapter.class_of_path(rel_path)

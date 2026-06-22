"""The command center — parse, validate, and schedule the work-package backlog.

The backlog is a single Markdown file containing fenced ```wp blocks. Prose between blocks explains
packages for humans; scheduling reads ONLY the parsed blocks. Each block is a YAML-ish set of
top-level `key: value` fields (scalars, inline `[]` lists, indented `- ` block lists, and folded
multi-line scalars are all tolerated). This module:

  * parses every wp block into a WorkPackage (parse);
  * validates the backlog as a graph + schema (CommandCenter.validate);
  * computes the deterministic ready set honoring the dependency DAG and gates (ready_set);
  * answers completion queries (is_complete, terminal_gates); and
  * rewrites a single package's `status` / `review_rework_ledger` in place so the runner — the SOLE
    canonical writer — can publish status transitions without disturbing package definitions
    (update_package).

Package definitions and acceptance criteria are INPUT-ONLY during a dev run: the runner only ever
edits status and the review ledger. Everything else in a block is preserved byte-for-byte.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

# The six status tokens a work package moves through over its lifecycle.
STATUS_TOKENS = {
    "not-started", "in-progress", "awaiting-review", "in-rework", "blocked", "finalized",
}
READY_STATUSES = {"not-started", "in-rework"}

# The four allowed reasons a package can be sent back for rework.
REWORK_REASONS = {"discovered-bug", "spec-gap", "failed-validation", "review-finding"}


# --------------------------------------------------------------------------- #
# Block iteration + field parsing.
# --------------------------------------------------------------------------- #
def iter_wp_blocks(text: str):
    """Yield (start_idx, end_idx, inner_text) for every fenced ```wp ... ``` block, where start/end
    are character offsets of the inner text (between the fences) in `text`. Used by both the parser
    and the in-place status rewriter so they always agree on block boundaries."""
    lines = text.splitlines(keepends=True)
    pos = 0
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if line.strip() == "```wp":
            inner_start = pos + len(line)
            j = i + 1
            inner_end = inner_start
            while j < n:
                if lines[j].strip() == "```":
                    break
                inner_end += len(lines[j])
                j += 1
            yield inner_start, inner_end, text[inner_start:inner_end]
            # advance past the closing fence
            pos = inner_end
            if j < n:
                pos += len(lines[j])
            i = j + 1
            continue
        pos += len(line)
        i += 1


def _is_top_key(line: str) -> Optional[str]:
    """If `line` is a top-level `key:` (no indentation), return the key, else None."""
    if line[:1] in (" ", "\t"):
        return None
    m = re.match(r"^([A-Za-z_][\w]*):(?:\s|$)", line)
    return m.group(1) if m else None


def _coerce(inline: str, body: List[str]):
    """Turn a field's inline remainder + following indented lines into a Python value:
      * 'key: []'                        -> []
      * 'key: [a, b]   # comment'        -> ['a','b'] (trailing comment ignored)
      * a bracketed list spanning lines  -> ['a','b',...] (joined until the closing ']')
      * a block of '- item' lines        -> ['item', ...] (continuation lines fold into the item)
      * otherwise                        -> a folded scalar string (inline + body joined by spaces).
    """
    inline = inline.strip()
    # Bracketed inline list — may span body lines and may carry a trailing ` # comment` after the
    # closing ']'. We accumulate until the bracket closes, then split the interior on commas.
    if inline.startswith("["):
        buf = inline
        bi = 0
        while "]" not in buf and bi < len(body):
            buf += " " + body[bi].strip()
            bi += 1
        interior = buf[1:buf.index("]")] if "]" in buf else buf[1:]
        return [x.strip().strip("'\"") for x in interior.split(",") if x.strip()]
    has_list = any(re.match(r"^\s*-\s+", b) for b in body)
    if not has_list:
        # Folded scalar: join the inline value with any indented continuation lines.
        parts = [inline] if inline else []
        for b in body:
            s = b.strip()
            if s:
                parts.append(s)
        return " ".join(parts).strip()
    # Block list: each '- ' opens an item; less-indented or further '-' lines delimit items.
    items: List[str] = []
    cur: Optional[List[str]] = None
    for b in body:
        m = re.match(r"^\s*-\s+(.*)$", b)
        if m:
            if cur is not None:
                items.append(" ".join(cur).strip())
            cur = [m.group(1).strip()]
        elif cur is not None and b.strip():
            cur.append(b.strip())
    if cur is not None:
        items.append(" ".join(cur).strip())
    return items


def parse_block_fields(block_text: str) -> Dict[str, object]:
    """Parse one wp block's inner text into {key: value}. Tolerant of blank lines, '#' comments, and
    the folded/list value shapes above. First occurrence of a key wins."""
    lines = block_text.split("\n")
    fields: Dict[str, object] = {}
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        key = _is_top_key(line)
        if key is None:
            i += 1
            continue
        inline = line.split(":", 1)[1] if ":" in line else ""
        body: List[str] = []
        i += 1
        while i < n:
            nxt = lines[i]
            if nxt.strip() and _is_top_key(nxt) is not None:
                break
            body.append(nxt)
            i += 1
        if key not in fields:
            fields[key] = _coerce(inline, body)
    return fields


# --------------------------------------------------------------------------- #
# WorkPackage model.
# --------------------------------------------------------------------------- #
def _as_list(v) -> List[str]:
    if v is None:
        return []
    if isinstance(v, list):
        return [str(x).strip() for x in v if str(x).strip()]
    s = str(v).strip()
    return [s] if s else []


def _as_bool(v) -> bool:
    return str(v).strip().lower() in ("true", "yes", "1") if v is not None else False


@dataclass
class WorkPackage:
    id: str
    wp_class: str
    title: str
    status: str
    depends_on: List[str]
    artifacts: List[str]
    acceptance: List[str]
    lanes: List[str]
    review_rework_ledger: object              # list (possibly empty); None means the key was absent
    fields: Dict[str, object]
    foundation_gate: bool = False
    terminal_gate: bool = False
    superseded_by: Optional[str] = None
    effort_estimation: Optional[str] = None   # OPTIONAL free-form effort estimate (e.g. "3d", "5 pts", "M"); recorded, not enforced
    inner_span: Tuple[int, int] = (0, 0)      # char offsets of the block's inner text

    @property
    def is_superseded(self) -> bool:
        return bool(self.superseded_by)

    def artifact_paths(self) -> List[str]:
        """Artifact entries that denote DESTINATION paths/globs (not 'symbols:' declarations or
        prose). An entry's head token is a path if it has a '/' or '**', OR a file extension, OR is a
        DOTFILE (e.g. `.python-version`, `.gitignore`), OR is a common extensionless repo file
        (e.g. `LICENSE`, `Makefile`, `Dockerfile`). The dotfile/bare-file cases matter because such
        files are legitimately declared as artifacts but have no '/' and no `.ext`; missing them here
        would drop them from the scope allowlist while acceptance criteria still require them — an
        impossible-to-satisfy package (scope forbids the file, review demands it)."""
        bare = {"license", "licence", "copying", "notice", "authors", "contributors", "codeowners",
                "readme", "changelog", "makefile", "dockerfile", "procfile", "vagrantfile",
                "jenkinsfile", "gemfile", "rakefile", "brewfile"}
        out = []
        for a in self.artifacts:
            s = a.strip()
            low = s.lower()
            if low.startswith(("symbols:", "symbol:", "note:", "notes:")):
                continue
            head = (s.split()[0] if s.split() else s).rstrip(",;")
            base = head.rsplit("/", 1)[-1]
            is_path = (
                "/" in head or "**" in head
                or re.search(r"\.[A-Za-z0-9]{1,6}$", head) is not None   # has a file extension
                or (base.startswith(".") and len(base) > 1)              # a dotfile (.python-version, .gitignore)
                or base.lower() in bare                                  # a bare repo file (LICENSE, Makefile, …)
            )
            if is_path:
                out.append(head)
        return out


def _wp_from_fields(fields: Dict[str, object], span: Tuple[int, int]) -> WorkPackage:
    return WorkPackage(
        id=str(fields.get("id", "")).strip(),
        wp_class=str(fields.get("class", "")).strip().upper(),
        title=str(fields.get("title", "")).strip(),
        status=str(fields.get("status", "")).strip(),
        depends_on=_as_list(fields.get("depends_on")),
        artifacts=_as_list(fields.get("artifacts")),
        acceptance=_as_list(fields.get("acceptance")),
        lanes=_as_list(fields.get("lanes")),
        review_rework_ledger=(fields["review_rework_ledger"]
                              if "review_rework_ledger" in fields else None),
        fields=fields,
        foundation_gate=_as_bool(fields.get("foundation_gate")),
        terminal_gate=_as_bool(fields.get("terminal_gate")),
        superseded_by=(str(fields["superseded_by"]).strip()
                       if fields.get("superseded_by") else None),
        effort_estimation=(str(fields["effort_estimation"]).strip()
                           if fields.get("effort_estimation") else None),
        inner_span=span,
    )


# --------------------------------------------------------------------------- #
# CommandCenter.
# --------------------------------------------------------------------------- #
class CommandCenter:
    """A parsed backlog: the ordered work packages plus an id index and the original source text."""

    def __init__(self, text: str, packages: List[WorkPackage]):
        self.text = text
        self.packages = packages
        self.by_id: Dict[str, WorkPackage] = {p.id: p for p in packages if p.id}

    def owner_of(self, path: str) -> Optional[WorkPackage]:
        """The non-superseded package whose DECLARED artifacts cover `path` (literal, directory subtree,
        or glob), or None if no package declares it. Lets the runner decide whether an out-of-scope path
        may be granted to a stuck package (unowned, or owned by an already-finalized package) or must be
        routed to its still-unfinalized owner -- the generic, project-agnostic basis for scope auto-resolution."""
        from .scope import glob_match
        rel = (path or "").replace("\\", "/").strip("/")
        if not rel:
            return None
        for p in self.packages:
            if p.is_superseded:
                continue
            for pat in p.artifact_paths():
                sp = pat.replace("\\", "/").strip("/")
                spw = re.sub(r"<[^<>/]+>", "*", sp)   # a '<placeholder>' segment matches any concrete value
                if rel == sp or (pat.rstrip().endswith("/") and rel.startswith(sp + "/")) or glob_match(rel, spw):
                    return p
        return None

    # ---- graph helpers ---------------------------------------------------- #
    def _dependents(self) -> Dict[str, List[str]]:
        """Reverse edges: {pkg_id: [ids that depend on it]} over non-superseded packages."""
        rev: Dict[str, List[str]] = {p.id: [] for p in self.packages}
        for p in self.packages:
            if p.is_superseded:
                continue
            for d in p.depends_on:
                rev.setdefault(d, []).append(p.id)
        return rev

    def _detect_cycles(self) -> List[List[str]]:
        """Return any dependency cycles (each as an id list). Colors: 0=unvisited,1=on-stack,2=done."""
        color: Dict[str, int] = {}
        stack: List[str] = []
        cycles: List[List[str]] = []

        def dfs(u: str):
            color[u] = 1
            stack.append(u)
            node = self.by_id.get(u)
            for v in (node.depends_on if node else []):
                if v not in self.by_id:
                    continue
                c = color.get(v, 0)
                if c == 0:
                    dfs(v)
                elif c == 1 and v in stack:
                    idx = stack.index(v)
                    cycles.append(stack[idx:] + [v])
            stack.pop()
            color[u] = 2

        for p in self.packages:
            if color.get(p.id, 0) == 0:
                dfs(p.id)
        return cycles

    def depth(self, pkg_id: str, _seen=None) -> int:
        """Longest dependency-chain length from a root to this package (roots == depth 0). Cycle-safe
        via a visited guard. Used as the primary ready-set ordering key."""
        _seen = _seen or set()
        if pkg_id in _seen:
            return 0
        p = self.by_id.get(pkg_id)
        if not p or not p.depends_on:
            return 0
        _seen = _seen | {pkg_id}
        best = 0
        for d in p.depends_on:
            if d in self.by_id:
                best = max(best, 1 + self.depth(d, _seen))
        return best

    def closure(self, pkg_id: str) -> set:
        """Transitive set of all packages `pkg_id` depends on (excluding itself)."""
        out: set = set()
        node = self.by_id.get(pkg_id)
        stack = list(node.depends_on if node else [])
        while stack:
            d = stack.pop()
            if d in out or d not in self.by_id:
                continue
            out.add(d)
            stack.extend(self.by_id[d].depends_on)
        return out

    def terminal_gates(self) -> List[WorkPackage]:
        return [p for p in self.packages if p.terminal_gate and not p.is_superseded]

    def leaf_packages(self) -> List[WorkPackage]:
        """Non-superseded, non-terminal packages that no other non-superseded, NON-terminal package
        depends on (the graph's endpoints). Edges from a terminal gate are ignored, since a leaf is
        precisely a package the terminal gate must reach — so being depended on by the gate does not
        make a package a non-leaf."""
        rev: Dict[str, List[str]] = {}
        for p in self.packages:
            if p.is_superseded or p.terminal_gate:
                continue
            for d in p.depends_on:
                rev.setdefault(d, []).append(p.id)
        return [p for p in self.packages
                if not p.is_superseded and not p.terminal_gate and not rev.get(p.id)]

    # ---- validation ------------------------------------------------------- #
    def validate(self, class_of_path: Optional[Callable[[str], Optional[str]]] = None) -> List[str]:
        """Structural + graph validation. Returns a list of human-readable errors (empty == valid).
        `class_of_path` (path -> a class name | None), if supplied by the scope adapter, enables the
        mixed-class artifact check. No class name is privileged -- the classes are whatever the work
        packages declare and the descriptor's class_roots map."""
        errors: List[str] = []
        if not self.packages:
            errors.append("no wp blocks found in command center")
            return errors

        # Duplicate IDs.
        seen: set = set()
        for p in self.packages:
            if not p.id:
                errors.append("a wp block is missing 'id'")
                continue
            if p.id in seen:
                errors.append(f"duplicate package id '{p.id}'")
            seen.add(p.id)

        _classes = {p.wp_class for p in self.packages if p.wp_class}
        for p in self.packages:
            if not p.id:
                continue
            # Class.
            if not p.wp_class:
                errors.append(f"[{p.id}] missing 'class'")
            # Status token.
            if p.status not in STATUS_TOKENS:
                errors.append(f"[{p.id}] invalid status token '{p.status}'")
            # Review ledger presence (present-but-empty is fine; absent is an error).
            if p.review_rework_ledger is None:
                errors.append(f"[{p.id}] missing 'review_rework_ledger' (use [] if none)")
            # Acceptance OR lanes required.
            if not p.acceptance and not p.lanes:
                errors.append(f"[{p.id}] must declare 'acceptance' or 'lanes'")
            # Unknown dependencies.
            for d in p.depends_on:
                if d not in self.by_id:
                    errors.append(f"[{p.id}] depends_on unknown package '{d}'")
            # superseded_by must reference a real package.
            if p.superseded_by and p.superseded_by not in self.by_id:
                errors.append(f"[{p.id}] superseded_by unknown package '{p.superseded_by}'")
            # ID-suffix vs class consistency (generic): if the id ends in a token that is ITSELF one
            # of the classes used in THIS backlog, it must equal the package's class. No class is special.
            m = re.search(r"-([A-Za-z][A-Za-z0-9_]*)$", p.id)
            if m and m.group(1).upper() in _classes and m.group(1).upper() != p.wp_class:
                errors.append(f"[{p.id}] id suffix '{m.group(1)}' disagrees with class '{p.wp_class}'")
            # Mixed-class artifacts via the adapter classifier (works for any descriptor-defined class).
            if class_of_path:
                for path in p.artifact_paths():
                    cls = class_of_path(path)
                    if cls and cls != p.wp_class:
                        errors.append(
                            f"[{p.id}] class {p.wp_class} but artifact '{path}' is a {cls} location")

        # Cycles.
        for cyc in self._detect_cycles():
            errors.append("dependency cycle: " + " -> ".join(cyc))

        # Terminal-gate closure must cover every non-superseded leaf.
        gates = self.terminal_gates()
        if gates:
            leaves = {p.id for p in self.leaf_packages()}
            for g in gates:
                cl = self.closure(g.id) | {g.id}
                missing = sorted(leaves - cl)
                if missing:
                    errors.append(
                        f"[{g.id}] terminal gate closure omits non-superseded leaves: {missing}")
        return errors

    # ---- scheduling ------------------------------------------------------- #
    def is_ready(self, p: WorkPackage) -> bool:
        """A package is ready when it is not superseded, its status is not-started or in-rework, and
        every dependency is finalized."""
        if p.is_superseded or p.status not in READY_STATUSES:
            return False
        for d in p.depends_on:
            dep = self.by_id.get(d)
            if dep is None or dep.status != "finalized":
                return False
        return True

    def ready_set(self, class_priority: Optional[Dict[str, int]] = None) -> List[WorkPackage]:
        """All ready packages, ordered deterministically by (dependency depth, class priority,
        package id). The runner then takes the first as the single active package, so this stable
        ordering is what makes scheduling reproducible from one run to the next."""
        class_priority = class_priority or {}   # per-project: filled from the infra descriptor by the runner
        ready = [p for p in self.packages if self.is_ready(p)]
        ready.sort(key=lambda p: (self.depth(p.id),
                                  class_priority.get(p.wp_class, 99),
                                  p.id))
        return ready

    def non_superseded(self) -> List[WorkPackage]:
        return [p for p in self.packages if not p.is_superseded]

    def is_complete(self) -> bool:
        """True when every non-superseded package is finalized (the package-level completion gate;
        the terminal integration gate is checked separately by the runner)."""
        pkgs = self.non_superseded()
        return bool(pkgs) and all(p.status == "finalized" for p in pkgs)

    def counts(self) -> Tuple[int, int]:
        """(finalized, total) over non-superseded packages — for progress reporting."""
        pkgs = self.non_superseded()
        return sum(1 for p in pkgs if p.status == "finalized"), len(pkgs)


def parse(text: str) -> CommandCenter:
    """Parse a backlog Markdown document into a CommandCenter."""
    packages = []
    for start, end, inner in iter_wp_blocks(text):
        fields = parse_block_fields(inner)
        packages.append(_wp_from_fields(fields, (start, end)))
    return CommandCenter(text, packages)


# --------------------------------------------------------------------------- #
# In-place status / ledger rewrite (runner is the sole canonical writer).
# --------------------------------------------------------------------------- #
def _replace_field_in_block(inner: str, key: str, rendered_lines: List[str]) -> str:
    """Within a block's inner text, replace the whole `key: ...` field (its line plus any indented
    continuation) with `rendered_lines`. If the key is absent, append the rendered field at the end.
    """
    lines = inner.split("\n")
    out: List[str] = []
    i, n = 0, len(lines)
    replaced = False
    while i < n:
        if _is_top_key(lines[i]) == key:
            # Skip this field's line and its indented continuation.
            i += 1
            while i < n and (not lines[i].strip() or _is_top_key(lines[i]) is None):
                # stop if we hit a blank line that's followed by a new top key handled next loop
                if lines[i].strip() == "" and i + 1 < n and _is_top_key(lines[i + 1]):
                    break
                if lines[i].strip() == "" and i + 1 >= n:
                    break
                i += 1
            out.extend(rendered_lines)
            replaced = True
            continue
        out.append(lines[i])
        i += 1
    if not replaced:
        out.extend(rendered_lines)
    return "\n".join(out)


def render_ledger(entries: List[dict]) -> List[str]:
    """Render a review_rework_ledger as YAML-ish lines. Empty -> 'review_rework_ledger: []'. Each
    entry is a compact flow-mapping the parser round-trips and a human can read."""
    if not entries:
        return ["review_rework_ledger: []"]
    lines = ["review_rework_ledger:"]
    for e in entries:
        kv = ", ".join(f"{k}: {e[k]}" for k in e)
        lines.append(f"  - {{{kv}}}")
    return lines


def update_package(text: str, wp_id: str, *, status: Optional[str] = None,
                   ledger: Optional[List[dict]] = None) -> str:
    """Return `text` with package `wp_id`'s `status` and/or `review_rework_ledger` rewritten in
    place. Only these two fields are ever touched; package definitions and acceptance are input-only.
    Raises KeyError if the package isn't found."""
    model = parse(text)
    p = model.by_id.get(wp_id)
    if p is None:
        raise KeyError(f"package not found: {wp_id}")
    start, end = p.inner_span
    inner = text[start:end]
    if status is not None:
        inner = _replace_field_in_block(inner, "status", [f"status: {status}"])
    if ledger is not None:
        inner = _replace_field_in_block(inner, "review_rework_ledger", render_ledger(ledger))
    return text[:start] + inner + text[end:]

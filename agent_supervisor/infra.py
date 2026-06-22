"""AI-generated infra adapter — make the runner harness-agnostic by READING a descriptor instead of
hardcoding one project's stack.

Historically a C++ project's class roots and a `tools/run_tests.py` invocation were baked into code.
This module instead keeps them as DATA the runner reads, and (the "reason" half) lets an AI prompt PRODUCE that data
from the infra's own Markdown docs:

  1. READ (deterministic):   the runner parses an `infra-adapter.json` descriptor every run — where
     the harness lives, what to seed into the repo, the per-class roots (the scope allowlist), the
     validate command, and how to parse its pass/fail result. No LLM in the build loop.
  2. REASON (once, persisted): if no descriptor exists yet, an agent is given the infra's MD docs + a
     file-tree listing (`build_analyst_prompt`) and asked to emit `infra-adapter.json`. The runner
     validates it, persists it under `_runner/`, and from then on just reads it.

This mirrors the pipeline's own discipline: an AI artifact is produced once and reviewed; the
deterministic runner only ever consumes the committed descriptor.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from . import scope
from .core import atomic_write_json, read_json, read_text
from .validate import LaneResult, ValidationResult

ADAPTER_FILENAME = "infra-adapter.json"
INFRA_WP_ID = "__infra__"

# The runner's OWN result protocol (any harness can opt in by printing `SUMMARY result=<TOKEN>`);
# descriptors may override it. There is deliberately NO default validate COMMAND and NO default stack
# file path here -- those are per-project and MUST come from the infra descriptor (validate_descriptor
# requires validate.command). Nothing stack-specific is hardcoded.
DEFAULT_SUMMARY_REGEX = r"SUMMARY\b.*?result=([A-Za-z_]+)"
DEFAULT_PASS_TOKEN = "OK"


# --------------------------------------------------------------------------- #
# The descriptor.
# --------------------------------------------------------------------------- #
@dataclass
class InfraSpec:
    """A data-driven description of how to build/validate one project's artifacts.

      name           free-form label
      harness_subdir folder under --infra holding the harness (tools/, testing/, …); "" = the root
      seed           globs (relative to harness_subdir) copied into the implementation repo so the
                     harness can run there; empty = seed the whole harness tree
      class_roots    {CLASS: [glob, …]} — where each work-product class's artifacts may land (the scope allowlist)
      class_priority {CLASS: int} ready-set scheduling tie-break (lower first); empty = class_roots order
      command        the validate invocation, run in the clean checkout
      cwd            working dir for the command, relative to the checkout root
      summary_regex  regex with one capture group for the result token on stdout
      pass_token     the capture value that means success
      summary_json   optional machine-readable result file to attach (relative to cwd)
    """
    name: str = "infra"
    harness_subdir: str = ""
    seed: List[str] = field(default_factory=list)
    ignore: List[str] = field(default_factory=list)
    class_roots: Dict[str, List[str]] = field(default_factory=dict)
    class_priority: Dict[str, int] = field(default_factory=dict)
    command: List[str] = field(default_factory=list)         # from the descriptor's validate.command (required)
    cwd: str = "."
    summary_regex: str = DEFAULT_SUMMARY_REGEX
    pass_token: str = DEFAULT_PASS_TOKEN
    summary_json: str = ""
    warnings: List[str] = field(default_factory=list)   # non-fatal descriptor notes (not serialized)

    def adapter(self) -> "DescriptorAdapter":
        return DescriptorAdapter(self)

    def to_dict(self) -> dict:
        return {
            "name": self.name, "harness_subdir": self.harness_subdir, "seed": self.seed,
            "ignore": self.ignore, "class_roots": self.class_roots,
            "class_priority": self.class_priority,
            "validate": {"command": self.command, "cwd": self.cwd,
                         "summary_regex": self.summary_regex, "pass_token": self.pass_token,
                         "summary_json": self.summary_json},
        }


_KNOWN_TOP = {"name", "harness_subdir", "seed", "ignore", "class_roots",
              "class_priority", "validate", "command"}
_KNOWN_VALIDATE = {"command", "cwd", "summary_regex", "pass_token", "summary_json"}


def validate_descriptor(d: dict):
    """Sanity-check an infra-adapter.json against what the runner can actually consume, BEFORE use.
    Returns (errors, warnings). Philosophy: missing/garbled REQUIRED data is an ERROR (the run cannot
    proceed correctly); a field the runner does not understand is a WARNING (ignored, so newer
    descriptors stay forward-compatible); a permissive-but-valid shape (e.g. empty class_roots) is a
    warning. parse_spec raises on any error; the runner logs the warnings."""
    errors, warnings = [], []
    if not isinstance(d, dict):
        return (["descriptor is not a JSON object"], [])
    for k in d:
        if not str(k).startswith("_") and k not in _KNOWN_TOP:
            warnings.append("unknown field '%s' (ignored)" % k)
    v = d.get("validate")
    if v is not None and not isinstance(v, dict):
        errors.append("'validate' must be an object")
        v = {}
    v = v or {}
    for k in v:
        if not str(k).startswith("_") and k not in _KNOWN_VALIDATE:
            warnings.append("unknown validate.%s (ignored)" % k)
    cmd = v.get("command") or d.get("command")
    if cmd is None:
        errors.append("missing required 'validate.command' (the build/validate invocation)")
    elif not isinstance(cmd, list) or not cmd or not all(isinstance(x, str) for x in cmd):
        errors.append("'validate.command' must be a non-empty list of strings")
    for fld in ("seed", "ignore"):
        val = d.get(fld)
        if val is not None and (not isinstance(val, list) or not all(isinstance(x, str) for x in val)):
            errors.append("'%s' must be a list of strings" % fld)
    if d.get("harness_subdir") is not None and not isinstance(d.get("harness_subdir"), str):
        errors.append("'harness_subdir' must be a string")
    cr = d.get("class_roots")
    if cr is None or (isinstance(cr, dict) and not cr):
        warnings.append("no/empty 'class_roots' -- implementers may write only their declared artifacts")
    elif not isinstance(cr, dict):
        errors.append("'class_roots' must be an object of {class: [glob, ...]}")
    else:
        for cls, roots in cr.items():
            if not isinstance(roots, list) or not all(isinstance(x, str) for x in roots):
                errors.append("class_roots['%s'] must be a list of glob strings" % cls)
    cp = d.get("class_priority")
    if cp is not None:
        if not isinstance(cp, dict) or not all(
                isinstance(x, int) and not isinstance(x, bool) for x in cp.values()):
            errors.append("'class_priority' must be an object of {class: int}")
        elif isinstance(cr, dict) and cr:
            known = {str(k).upper() for k in cr}
            for cls in cp:
                if str(cls).upper() not in known:
                    warnings.append("class_priority names '%s', absent from class_roots" % cls)
    sr = v.get("summary_regex")
    if sr is not None:
        if not isinstance(sr, str):
            errors.append("'validate.summary_regex' must be a string")
        else:
            try:
                re.compile(sr)
            except re.error as exc:
                errors.append("'validate.summary_regex' does not compile: %s" % exc)
    return errors, warnings


def parse_spec(d: dict) -> InfraSpec:
    """Shape a descriptor dict (the JSON the AI emits, or a persisted/explicit file) into an
    InfraSpec, filling defaults. Raises ValueError on a structurally unusable descriptor."""
    if not isinstance(d, dict):
        raise ValueError("descriptor is not a JSON object")
    errs, warns = validate_descriptor(d)
    if errs:
        raise ValueError("infra-adapter.json invalid: " + "; ".join(errs))
    v = d.get("validate", {}) if isinstance(d.get("validate"), dict) else {}
    cr_raw = d.get("class_roots", {}) or {}
    class_roots = {str(k).upper(): [str(x) for x in (val or [])]
                   for k, val in cr_raw.items()} if isinstance(cr_raw, dict) else {}
    cp_raw = d.get("class_priority", {}) or {}
    class_priority = ({str(k).upper(): int(val) for k, val in cp_raw.items()}
                      if isinstance(cp_raw, dict) else {})
    command = v.get("command") or d.get("command")
    if not isinstance(command, list) or not command:
        raise ValueError("validate.command must be a non-empty list")
    spec = InfraSpec(
        name=str(d.get("name", "infra")),
        harness_subdir=str(d.get("harness_subdir", "") or "").strip("/\\"),
        seed=[str(s) for s in (d.get("seed") or [])],
        ignore=[str(x) for x in (d.get("ignore") or [])],
        class_roots=class_roots,
        class_priority=class_priority,
        command=[str(c) for c in command],
        cwd=str(v.get("cwd", ".") or "."),
        summary_regex=str(v.get("summary_regex", DEFAULT_SUMMARY_REGEX) or DEFAULT_SUMMARY_REGEX),
        pass_token=str(v.get("pass_token", DEFAULT_PASS_TOKEN) or DEFAULT_PASS_TOKEN),
        summary_json=str(v.get("summary_json", "") or ""),
    )
    spec.warnings = warns
    re.compile(spec.summary_regex)   # validate the regex compiles (raises on garbage)
    return spec


def load_spec(path: str) -> InfraSpec:
    return parse_spec(read_json(path))


def save_spec(path: str, spec: InfraSpec) -> None:
    atomic_write_json(path, spec.to_dict())


# --------------------------------------------------------------------------- #
# The adapter the scope guard consumes.
# --------------------------------------------------------------------------- #
class DescriptorAdapter(scope.Adapter):
    """A scope adapter whose class roots come from an InfraSpec rather than from hardcoded C++ rules."""

    def __init__(self, spec: InfraSpec):
        self.spec = spec
        self.name = spec.name

    def class_roots(self, wp_class: str) -> List[str]:
        return list(self.spec.class_roots.get((wp_class or "").upper(), []))

    def class_of_path(self, rel_path: str) -> Optional[str]:
        """The class a path belongs to, or None when it cannot be uniquely determined. When roots OVERLAP
        but one is MORE SPECIFIC (e.g. CHECK `src/__checks__/**` nested under MAIN `src/**`), the most
        specific wins -- specificity = leading literal (wildcard-free) path segments. When two DIFFERENT
        classes match equally well (e.g. both declare `src/**`), the location is genuinely AMBIGUOUS and
        this returns None, so the mixed-class check does not flag a path that is valid for the package's
        own class. (Scope is still enforced by each package's own class_roots, not by this classifier.)"""
        best_cls, best_score, tie = None, -1, False
        for cls, roots in self.spec.class_roots.items():
            for r in roots:
                if scope.glob_match(rel_path, r):
                    segs, score = r.replace("\\", "/").strip("/").split("/"), 0
                    for s in segs:
                        if "*" in s or "?" in s:
                            break
                        score += 1
                    if score > best_score:
                        best_cls, best_score, tie = cls, score, False
                    elif score == best_score and cls != best_cls:
                        tie = True
        return None if tie else best_cls


# --------------------------------------------------------------------------- #
# Harness location, seeding, and the result-parsing harness runner.
# --------------------------------------------------------------------------- #
def find_harness_dir(infra_root: Optional[str]) -> Optional[str]:
    """Best-effort locate the harness dir under an infra stage by common multi-stack build markers (a
    tools/, testing/, or tests/ dir, or CMakeLists.txt / package.json / pyproject.toml / Cargo.toml /
    Makefile / go.mod). The AUTHORITATIVE location is the descriptor's harness_subdir; this only hints
    the degraded + analyst paths, privileging no stack. Returns None if none found. (Used for the built-in fallback + tree listing.)"""
    if not infra_root or not os.path.isdir(infra_root):
        return None
    cands = [infra_root]
    try:
        cands += [os.path.join(infra_root, e) for e in sorted(os.listdir(infra_root))
                  if os.path.isdir(os.path.join(infra_root, e)) and not e.startswith("_")]
    except OSError:
        pass
    _mfiles = ("CMakeLists.txt", "package.json", "pyproject.toml", "setup.py", "Cargo.toml",
               "Makefile", "build.gradle", "go.mod", "pom.xml")
    _mdirs = ("tools", "testing", "tests", "test", "harness")
    for base in cands:
        try:
            if (any(os.path.isfile(os.path.join(base, f)) for f in _mfiles)
                    or any(os.path.isdir(os.path.join(base, d)) for d in _mdirs)):
                return base
        except OSError:
            pass
    return None


def _harness_root(infra_root: str, spec: InfraSpec) -> str:
    return os.path.join(infra_root, *spec.harness_subdir.split("/")) if spec.harness_subdir else infra_root


# Never seeded into the implementation repo: runner/VCS scratch, build output and caches (a harness
# keeps its build tree under build/), and timestamped backup snapshots. These are pruned even when a
# seed glob like "testing/**" would otherwise match them, so the buildable tree the agents drop into
# stays clean and a stale build cache never poisons validation.
_SEED_SKIP_DIRS = {"_runner", "_historical_files", "_history", ".git", ".hg", ".svn", "build",
                   "_build", "out", ".cache", "__pycache__", ".mypy_cache", ".pytest_cache", "CMakeFiles"}
_SEED_SKIP_EXTS = {".o", ".obj", ".a", ".lib", ".so", ".dylib", ".exe", ".pdb", ".ilk", ".bin"}


def _seed_skip_file(rel: str) -> bool:
    base = rel.rsplit("/", 1)[-1]
    if os.path.splitext(base)[1].lower() in _SEED_SKIP_EXTS:
        return True
    # timestamped backup snapshots a debate leaves beside the live files (…_existing_…, *.orig/.bak)
    return "_existing_" in base or base.endswith((".orig", ".bak"))


def setup_seed(infra_root: str, spec: InfraSpec, impl_root: str) -> int:
    """Copy the harness into the implementation repo per the descriptor: every file under
    `<infra_root>/<harness_subdir>` whose relative path matches a `seed` glob (or all of them when
    `seed` is empty) is copied to the same relative path under `impl_root`. Returns the file count.
    Skips runner/VCS scratch, build output/caches, and backup snapshots. Idempotent (overwrites)."""
    src_root = _harness_root(infra_root, spec)
    if not os.path.isdir(src_root):
        return 0
    copied = 0
    _ig = set(spec.ignore)
    for dirpath, dirs, files in os.walk(src_root):
        dirs[:] = [d for d in dirs if d not in _SEED_SKIP_DIRS and d not in _ig]
        for fn in files:
            ab = os.path.join(dirpath, fn)
            rel = os.path.relpath(ab, src_root).replace("\\", "/")
            if _seed_skip_file(rel):
                continue
            if spec.seed and not any(scope.glob_match(rel, g) for g in spec.seed):
                continue
            dst = os.path.join(impl_root, *rel.split("/"))
            os.makedirs(os.path.dirname(dst) or impl_root, exist_ok=True)
            try:
                shutil.copyfile(ab, dst)
                copied += 1
            except OSError:
                pass
    return copied


def run_harness(spec: InfraSpec, checkout_dir: str, timeout: int, scope_ok: bool = True) -> ValidationResult:
    """Invoke the descriptor's validate command in the clean checkout and parse its result per the
    descriptor (summary_regex / pass_token / summary_json). mode='full'. A scope violation can never
    be overridden."""
    cwd = os.path.join(checkout_dir, *spec.cwd.split("/")) if spec.cwd not in ("", ".") else checkout_dir
    code, out = _run(list(spec.command), cwd, timeout)
    m = re.search(spec.summary_regex, out, re.IGNORECASE) if spec.summary_regex else None
    parsed = (m.group(1).upper() if m else None)
    summary: dict = {"exit_code": code, "summary_result": parsed, "harness_cwd": cwd,
                     "adapter": spec.name}
    if spec.summary_json:
        sj = os.path.join(cwd, *spec.summary_json.split("/"))
        if os.path.isfile(sj):
            try:
                summary["summary_json"] = read_json(sj)
            except Exception as exc:
                summary["summary_json_error"] = str(exc)
    if parsed is not None:
        ok = (parsed == spec.pass_token.upper())
    else:
        ok = (code == 0)
    # Preserve the harness's own result markers even when a noisy command (e.g. a dependency BUILD) floods
    # the output past the 12000-char cap: otherwise FAILED_COMMAND= (the environment-classification signal,
    # i.e. WHICH step failed) gets truncated out and a provisioning failure is misread as a code failure.
    detail = (out or "")[-12000:]
    markers = [ln for ln in (out or "").splitlines()
               if ln.upper().startswith(("FAILED_COMMAND=", "MISSING_COMMAND=", "FAILED_EXIT=", "VALIDATION_RESULT="))]
    if markers and not all(m in detail for m in markers):
        mtext = "\n".join(markers)
        detail = mtext + "\n...[harness output truncated]...\n" + detail[-(12000 - len(mtext) - 30):]
    lanes = [LaneResult("infra-harness", ok, detail=detail, exit_code=code)]
    if not scope_ok:
        ok = False
        lanes.append(LaneResult("manifest-scope", False, "scope violation (forced fail)"))
    return ValidationResult(ok=ok, mode="full", lanes=lanes, summary=summary, raw=out)


def _run(cmd: List[str], cwd: str, timeout: int):
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except FileNotFoundError as exc:
        return 127, f"executable not found: {exc}"
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s"
    except Exception as exc:  # pragma: no cover - defensive
        return 1, f"error: {exc}"


# --------------------------------------------------------------------------- #
# Inputs for the AI analyst: the infra MD doc(s) + a file-tree listing.
# --------------------------------------------------------------------------- #
_DOC_PREFS = (
    re.compile(r"00-final-.*infra.*\.md$", re.IGNORECASE),
    re.compile(r".*infra.*\.md$", re.IGNORECASE),
    re.compile(r"readme\.md$", re.IGNORECASE),
)


def find_infra_doc(infra_root: Optional[str]) -> Optional[str]:
    """Find the best Markdown doc describing the harness: an infra debate `00-final-…infra….md`, any
    `*infra*.md`, or a README.md — searching the infra root and one level down."""
    if not infra_root or not os.path.isdir(infra_root):
        return None
    cands: List[str] = []
    for base in [infra_root] + [os.path.join(infra_root, e) for e in _safe_listdir(infra_root)
                                if os.path.isdir(os.path.join(infra_root, e))]:
        for fn in _safe_listdir(base):
            if fn.lower().endswith(".md"):
                cands.append(os.path.join(base, fn))
    for pat in _DOC_PREFS:
        for c in sorted(cands):
            if pat.search(os.path.basename(c)):
                return c
    return sorted(cands)[0] if cands else None


def list_tree(infra_root: str, max_entries: int = 2000) -> str:
    """A textual listing of files under the infra root (relative paths), capped — the structural
    context the analyst reasons over alongside the prose docs."""
    out: List[str] = []
    for dirpath, dirs, files in os.walk(infra_root):
        dirs[:] = [d for d in dirs if d not in _SEED_SKIP_DIRS]
        for fn in sorted(files):
            rel = os.path.relpath(os.path.join(dirpath, fn), infra_root).replace("\\", "/")
            out.append(rel)
            if len(out) >= max_entries:
                out.append("… (truncated)")
                return "\n".join(out)
    return "\n".join(out)


def _safe_listdir(d: str) -> List[str]:
    try:
        return sorted(os.listdir(d))
    except OSError:
        return []


# --------------------------------------------------------------------------- #
# The AI prompt that turns the infra MD into a descriptor.
# --------------------------------------------------------------------------- #
_SCHEMA_EXAMPLE = """{
  "name": "<short label for this harness>",
  "harness_subdir": "<folder under the infra root holding the harness, or \\"\\" for the root>",
  "seed": ["<glob of harness files to copy into the build repo>", "..."],
  "ignore": ["<regenerable dir for THIS stack>", "build", "node_modules", "target", "..."],
  "class_roots": {
    "<CLASS_A>": ["<glob: the only dirs an implementer of CLASS_A may write>"],
    "<CLASS_B>": ["<glob>"]
  },
  "class_priority": {"<CLASS_A>": 0, "<CLASS_B>": 1},
  "validate": {
    "command": ["<argv>", "..."],
    "cwd": ".",
    "summary_regex": "<regex with ONE capture group for the result token>",
    "pass_token": "<capture value meaning success>",
    "summary_json": "<optional machine-readable result file, or omit>"
  }
}"""


def build_analyst_prompt(infra_root: str, infra_md_text: str, tree_listing: str, drop_box: str,
                         agent_name: str) -> str:
    """The prompt for the infra-analyst turn: read the infra docs + tree and emit infra-adapter.json.
    No code is written; this only produces the descriptor the deterministic runner will consume."""
    doc = (infra_md_text or "(no infra documentation found)")[:60000]
    tree = (tree_listing or "(empty)")[:20000]
    return (
        f"You are the {agent_name} INFRA ANALYST for an agent_supervisor build. Read the project's "
        f"build/validate infrastructure documentation and file tree below, then emit a single JSON "
        f"descriptor that tells the deterministic runner how to USE that infrastructure. Write ONLY "
        f"the descriptor file; do not modify anything else.\n"
        f"The infrastructure may be a whole FOLDER or a single FILE, organized in ANY way -- do NOT "
        f"assume any layout, file names, directory conventions, or stack. Infer the harness location, "
        f"what to build/run, how to read pass/fail, and where each work-product class's files belong "
        f"from whatever you are given; if something is unclear, choose the most reasonable "
        f"interpretation and proceed.\n\n"
        f"The infra you were given is at: {infra_root}\n\n"
        f"=== INFRA DOCUMENTATION (Markdown) ===\n{doc}\n\n"
        f"=== INFRA FILE TREE (relative paths) ===\n{tree}\n\n"
        f"Produce a JSON object with exactly these fields:\n"
        f"  name           — a short label for the harness.\n"
        f"  harness_subdir — the folder UNDER the infra root that holds the harness (the dir with "
        f"tools/ and/or testing/); use \"\" if the harness is at the infra root.\n"
        f"  seed           — a list of globs (relative to harness_subdir) for the files to copy into "
        f"the build repo so the harness can run there (its build scripts, testing/ tree, cmake, etc.); "
        f"include everything the harness needs but NOT the agent-produced source.\n"
        f"  ignore         — directory names that are REGENERABLE/large and must never be snapshotted "
        f"into a worktree or seeded (build caches and dependency dirs for THIS stack, e.g. build, "
        f"Library, Temp, node_modules, obj, target, .gradle). Project-specific; list what applies.\n"
        f"  class_roots    — an object mapping each work-product CLASS to the directory globs where "
        f"that class's files belong. CLASSES ARE PROJECT-DEFINED labels you choose to fit the layout "
        f"(no fixed taxonomy): a library might use API + TESTS; a game SCRIPTS + EDIT_TESTS; a service "
        f"HANDLERS + MIGRATIONS + TESTS. These globs are the ONLY places the runner lets an implementer "
        f"of that class write; get them right.\n"
        f"  class_priority — OPTIONAL {{CLASS: int}} ready-set scheduling tie-break (lower scheduled "
        f"first); omit to use the order you list class_roots.\n"
        f"  validate       — {{command, cwd, summary_regex, pass_token, summary_json}}: the command "
        f"that builds + runs everything (run from cwd, relative to the repo root after seeding), a "
        f"regex with ONE capture group for the result token the command prints, the capture value "
        f"that means success, and an optional machine-readable result file.\n\n"
        f"Example shape (adapt every value to THIS project; do not copy blindly):\n{_SCHEMA_EXAMPLE}\n\n"
        f"Drop-box protocol (write ONLY inside your drop-box):\n"
        f"  1. Write started.json (agent_id, role=infra, wp_id={INFRA_WP_ID}) when you begin.\n"
        f"  2. Write {ADAPTER_FILENAME} containing the JSON object (and nothing else).\n"
        f"  3. Write {INFRA_WP_ID}.done (JSON: agent_id, wp_id={INFRA_WP_ID}) last.\n"
        f"  If you cannot determine the infrastructure, write error.txt explaining why and stop.\n"
        f"  (drop-box: {drop_box})\n"
    )


# --------------------------------------------------------------------------- #
# Built-in fallback (preserves today's behavior when inference is off/unavailable).
# --------------------------------------------------------------------------- #
def builtin_spec(infra_root: Optional[str], infra_subdir: str, infra_command: List[str]) -> Optional[InfraSpec]:
    """Last-resort GENERIC fallback when no descriptor was supplied, persisted, or inferred: locate the
    harness directory and use the configured validate command, with NO implicit class roots (so agents
    may write only their declared artifacts). It privileges no stack -- a project's class roots must
    come from a descriptor (an infra-adapter.json, supplied or AI-generated). Returns None if there is
    no infra. This fallback is intentionally minimal; the descriptor path is the supported route."""
    if not infra_root:
        return None
    harness = find_harness_dir(infra_root)
    sub = infra_subdir or ""
    if harness:
        rel = os.path.relpath(harness, infra_root).replace("\\", "/")
        sub = "" if rel == "." else rel
    cmd = list(infra_command or [])
    if not cmd:
        return None    # no command and no descriptor -> stay infra-degraded (generic fallback lanes)
    return InfraSpec(name="infra-degraded", harness_subdir=sub, seed=[],
                     class_roots={}, command=cmd)

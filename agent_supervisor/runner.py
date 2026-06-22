"""The orchestrator — the deterministic engine that drives a backlog to a finalized codebase.

One package, end to end:
  1. mark the package `in-progress`; arm a DevBaton for an implementer;
  2. create an ephemeral scoped worktree from the latest canonical state;
  3. the implementer writes complete changed files + `patch_manifest.json` into its drop-box
     (advisory smoke checks allowed, but they do not finalize);
  4. the runner harvests manifest files, verifies hashes, runs the destination SCOPE guard, and runs
     authoritative validation in a clean checkout (infra harness, or fallback lanes when degraded);
  5. on validation failure -> `failed-validation` rework; on success -> `awaiting-review`;
  6. a DIFFERENT-vendor reviewer (or a stamped degraded same-vendor review) approves or returns
     rework with a reason, `artifact_ptr`, and `clause_ptr`;
  7. finalize only when validation passed AND review approved; else `in-rework` or `blocked`.

The runner is the SOLE writer of canonical state (published files + command-center status/ledger).
Scheduling is role-biased per agent via role_bias (e.g. the default config has codex implement and
claude review); when explicit turn weights are set (e.g. --ratio codex=6 --ratio claude=3) implementer
turns are distributed by D'Hondt highest-averages, interleaved as evenly as possible. The infra is made
harness-agnostic by READING a descriptor (or having an AI generate one from the infra docs at
run start; see infra.py). One package is active at a time in v1. On resume it reloads the DevBaton
and, if an implementer turn was in flight with a completed increment already in the drop-box, REUSES
that increment instead of re-launching the agent (crash recovery). The failure ladder is retry ->
vendor-handoff -> quarantine -> bounded needs-human, with a K-iteration rework bound and
dependency-deadlock detection. Completion requires every non-superseded package finalized and a
terminal integration gate (explicit package or runner-synthesized) green.
"""

from __future__ import annotations

import os
import re
import shutil
import textwrap
import time
from typing import Optional, Tuple

from . import command_center as cc
from . import manifest as manifest_mod
from . import escalation, infra, publish, review, scope, skills, validate, worktree
from .agents import (CliAgentDriver, build_implementer_prompt, build_reviewer_prompt,
                     get_driver, api_keys_present)
from .config import DevRunnerConfig
from .core import append_runlog, read_json, read_text, ts_compact, utcnow
from .dropbox import DropBox
from .notify import Notifier
from .state import (DevBaton, LedgerEvent, PHASE_APPLYING, PHASE_AWAITING_OUTPUT, PHASE_PAUSED,
                    ROLE_IMPLEMENTER, ROLE_REVIEWER, append_event, latest_rework_iter)

# Failure classes — the tag recorded when a turn or package does not make clean progress.
FC_CONTENT_REJECT = "content-reject"
FC_VALIDATION_FAIL = "validation-fail"
FC_MISSING_TOOL = "missing-tool"
FC_AGENT_STALL = "agent-stall"
FC_AGENT_TIMEOUT = "agent-timeout"
FC_QUOTA_PAUSE = "quota-pause"
FC_NEEDS_UPSTREAM = "needs-upstream"
FC_REVIEW_UNAVAILABLE = "review-unavailable"
FC_REVIEW_DISAGREEMENT = "review-disagreement"

# Block reasons that are TRANSIENT / external -- never the package's fault (a reviewer/agent subscription
# or session limit, a quota pause, an agent timeout). A package blocked for one of these is NOT a real
# blocker: it auto-requeues on the next resume so the run SELF-HEALS once the condition clears (e.g. the
# quota resets), with no human edit. Genuine blocks (needs-upstream, review-disagreement) are NOT requeued.
_TRANSIENT_BLOCK_REASONS = frozenset({FC_REVIEW_UNAVAILABLE, FC_AGENT_TIMEOUT, FC_QUOTA_PAUSE})

_QUOTA_SIGNS = ("quota", "credit", "usage limit", "rate limit", "insufficient_quota",
                "too many requests", "subscription", "out of credit")

# The agent's drop-box lives INSIDE its worktree under this name. A sandboxed CLI (codex
# --sandbox workspace-write) only permits writes under its working dir (cwd = the worktree) plus
# tmp, so a drop-box that is a sibling of the worktree is unwritable ("Access denied") and the turn
# produces nothing. Keeping it a subdir of the cwd is what lets the agent hand back its output.
DROP_DIRNAME = ".agent-drop"


def dhondt_pick(weights: dict, counts: dict, order: list) -> Optional[str]:
    """One step of D'Hondt highest-averages apportionment: return the name in
    `order` maximizing weight/(count+1). Weight <= 0 means 'never schedule'. Ties go to the earlier
    name in `order` (callers put first_agent first, so 1:1 weights reproduce strict alternation).
    Returns None if every weight is <= 0."""
    best, best_q = None, None
    for name in order:
        w = weights.get(name, 1)
        if w <= 0:
            continue
        q = w / (counts.get(name, 0) + 1)
        if best_q is None or q > best_q:
            best, best_q = name, q
    return best


def dhondt_sequence(weights: dict, n: int, order: list) -> list:
    """The first `n` picks of repeated D'Hondt selection from zero usage — used to PREVIEW the
    interleave at startup (e.g. weights {codex:6, claude:3} -> codex,codex,claude,codex,codex,…)."""
    counts = {name: 0 for name in order}
    seq = []
    for _ in range(max(0, int(n))):
        pick = dhondt_pick(weights, counts, order)
        if pick is None:
            break
        seq.append(pick)
        counts[pick] = counts.get(pick, 0) + 1
    return seq


def find_harness_dir(infra_root: Optional[str]) -> Optional[str]:
    """Best-effort locate the harness dir under an infra stage by common multi-stack build markers (a
    tools/, testing/, or tests/ dir, or CMakeLists.txt / package.json / pyproject.toml / Cargo.toml /
    Makefile / go.mod). The AUTHORITATIVE location is the descriptor's harness_subdir; this only hints
    the degraded + analyst paths, privileging no stack. Returns None if none found."""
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


# Signatures that a failure is rooted in an UNREALISTIC SPEC (a constraint that cannot be satisfied as
# written) rather than an implementation bug: an impossible dependency/version resolution, a toolchain
# that doesn't exist for the platform, or contradictory pins. Language/ecosystem-agnostic.
_SPEC_INFEASIBLE_SIGNS = (
    "no source distribution or wheel", "no matching distribution found",
    "could not find a version that satisfies", "can't be installed", "cannot be installed",
    "conflicting dependencies", "incompatible", "unsatisfiable", "resolution-impossible",
    "requires-python", "requires a different python", "no compatible version",
    "version solving failed", "because there is no version", "are incompatible",
)


def _build_spec_debate_prompt(wp, failure_text: str, clause: str, trigger: str, drop_box: str,
                              rung: int = 1) -> str:
    """Prompt for one spec-feasibility debate turn. The agent judges whether the package's spec is
    REALISTIC; if not, it proposes the MINIMAL overriding decision and writes a JSON verdict. At rung>=2
    a prior decision already failed to resolve the SAME failure, so another advisory is FORBIDDEN — the
    agent must commit to an override."""
    accept = "\n".join(f"  - {a}" for a in (wp.acceptance or wp.lanes or []))
    escalated = rung >= 2
    stance = (
        ("ESCALATED ROUND: a prior spec-decision was applied and the SAME failure still recurs, so the "
         "'just fix the implementation' reading has been ruled out. You must now treat the spec as the "
         "cause and return feasible=false WITH a concrete override; do NOT return another advisory.\n\n")
        if escalated else
        ("DECIDE, on the evidence: is the spec REALISTIC and satisfiable as written? Judge the SPEC, not "
         "the agent's effort. An ordinary implementation bug the next attempt could fix ⇒ FEASIBLE. A "
         "constraint that CANNOT be satisfied as written (a pinned version/dependency with no installable "
         "artifact, an absent toolchain, contradictory requirements) ⇒ INFEASIBLE.\n\n"))
    return (
        "You are a SPEC-FEASIBILITY adjudicator for an agent_supervisor build. A work package is STUCK: "
        f"repeated attempts keep failing for the same reason.\n\n"
        f"PACKAGE: {wp.id} — {getattr(wp, 'title', '')}\n"
        f"WHY THIS DEBATE FIRED: {trigger}\n"
        f"CONTESTED CLAUSE: {clause}\n"
        f"ACCEPTANCE / CONSTRAINTS:\n{accept or '  (none stated)'}\n\n"
        f"RECURRING FAILURE (verbatim, most recent):\n-----\n{(failure_text or '')[:12000]}\n-----\n\n"
        + stance +
        "If INFEASIBLE, propose the MINIMAL overriding decision that makes the package buildable while "
        "preserving its intent (relax/repin exactly what's necessary, and no more).\n\n"
        f"Write ONLY a JSON object to {drop_box}\\review.json with these fields, then signal completion "
        "(your usual done-marker):\n"
        '  {"feasible": true|false, "clause": "<the clause you judged>", '
        '"override": "<if infeasible: the exact minimal amended constraint to adopt; else empty>", '
        '"rationale": "<one or two sentences>"}\n'
        "Do not edit any project files; this is a judgement turn only."
    )


def _build_env_heal_prompt(wp, test_cmd, last_output: str, checkout: str, drop_box: str) -> str:
    """Prompt for the opt-in AI environment-repair turn (degraded validation). The agent may set up the
    project's environment so the validation command can RUN, but must not touch the judged source."""
    arts = ", ".join(wp.artifact_paths()) or "(none)"
    return (
        "You are a one-shot ENVIRONMENT REPAIR agent for an agent_supervisor build. The runner tried to "
        "validate a work package in a clean checkout by running:\n"
        f"    {' '.join(test_cmd)}\n"
        f"in `{checkout}`, but the command could not START — the project's runtime, toolchain, or "
        "dependencies are not provisioned here. The captured output was:\n"
        f"-----\n{(last_output or '')[:12000]}\n-----\n\n"
        "GOAL: make that exact command RUNNABLE in this checkout using the project's OWN tooling and "
        "package manager — create/sync a virtual environment, install the project's declared "
        "dependencies, fetch the required toolchain, etc. You may run shell commands to set up the "
        "environment.\n\n"
        "HARD CONSTRAINTS (your turn is rejected if you break them):\n"
        "- ENVIRONMENT ONLY. Do NOT modify, add, or delete any of this package's source/deliverable "
        f"files — its declared artifacts: {arts}. Prefer LOCKED/FROZEN installs (e.g. a frozen sync, a "
        "clean lockfile install) so committed lockfiles are not rewritten.\n"
        "- Do NOT edit tests or source to make the command pass. You are fixing the ENVIRONMENT, not the "
        "code. A genuinely failing test must remain free to fail.\n"
        "- If you cannot provision the environment, stop and report why.\n\n"
        f"When finished, signal completion via your drop-box at `{drop_box}` (write your usual done "
        "marker) with a short note of what you installed or changed, so the runner can re-run the command."
    )


def _is_scope_clause(clause) -> bool:
    """True if a rework's clause pointer denotes a SCOPE-allowlist rejection (vs a spec/acceptance gap).
    Generic: keys only off the word 'scope', no project specifics."""
    return bool(clause) and "scope" in str(clause).lower()


def _first_path(s) -> str:
    """The bare destination path from a rework artifact pointer (strips any '(reason)' decoration)."""
    if not s:
        return ""
    tok = str(s).strip().split("(")[0].strip()
    tok = (tok.split()[0] if tok.split() else tok).rstrip(",;")
    return tok.replace("\\", "/").strip("/")


UNSAFE_PATH_CHARS = '<>:"|?*'   # illegal in a Windows path component, and a SUPERSET of POSIX (which
                                # only forbids '/' and NUL). Rejecting them on every OS keeps generated
                                # repos portable; '<' and '>' also catch a leftover spec placeholder.

# Names Windows reserves for legacy DOS devices: unusable as a file/dir name even with an extension
# (e.g. 'nul.json' or 'COM1'). Matched case-insensitively, per path component.
_RESERVED_WIN_NAMES = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + [f"COM{i}" for i in range(1, 10)]
    + [f"LPT{i}" for i in range(1, 10)]
)

# Prefix marking a package the RUNNER synthesized (not authored in the backlog) -- e.g. the foundation
# build floor the backlog omitted. Such scaffold is validated by EXISTENCE (shape_only), never the
# feature suite, because it is what the harness needs in order to build at all.
_RUNNER_SYNTH_PREFIX = "RUNNER-"


def _illegal_dest(dest) -> str:
    """Return a reason if a manifest destination is unsafe to create on disk on ANY common OS, else ''.
    Windows is the strict case, so validating against it everywhere keeps generated repos portable. Each
    class below would otherwise crash os.makedirs / open mid-run (e.g. WinError 123) instead of being
    recovered as a rework:
      1. an OS-illegal / control character, or a leftover spec PLACEHOLDER such as '<run_id>';
      2. a Windows RESERVED device name (CON, PRN, AUX, NUL, COM1-9, LPT1-9), with or without extension;
      3. a path component ending in a dot or space (silently stripped / rejected by Windows)."""
    d = str(dest or "").replace("\\", "/")
    bad = sorted({c for c in d if c in UNSAFE_PATH_CHARS or ord(c) < 32})
    if bad:
        return "contains a leftover placeholder / illegal path char(s): " + " ".join(repr(c) for c in bad)
    for comp in d.split("/"):
        if not comp or comp in (".", ".."):
            continue
        if comp.split(".")[0].upper() in _RESERVED_WIN_NAMES:
            return f"path component {comp!r} is a reserved device name on Windows"
        if comp[-1] in " .":
            return f"path component {comp!r} ends with a dot or space (unsafe on Windows)"
    return ""


def _relabel_classes_in_cc_text(text: str, relabels: dict) -> str:
    """Return `text` with the `class:` line of each ```wp block whose id is in `relabels` rewritten to
    the new class. Block-buffered (robust to field order); only matched blocks are touched. Used by the
    command-center self-heal to correct a class that diverged from where its artifacts live."""
    lines = text.splitlines()
    out, i, n = [], 0, len(lines)
    while i < n:
        line = lines[i]
        if line.strip() == "```wp":
            j = i + 1
            block = []
            while j < n and lines[j].strip() != "```":
                block.append(lines[j])
                j += 1
            bid = None
            for bl in block:
                m = re.match(r"\s*id:\s*(\S+)", bl)
                if m:
                    bid = m.group(1).strip()
                    break
            if bid in relabels:
                for k, bl in enumerate(block):
                    mc = re.match(r"(\s*)class:\s*\S+\s*$", bl)
                    if mc:
                        block[k] = f"{mc.group(1)}class: {relabels[bid]}"
                        break
            out.append(line)
            out.extend(block)
            if j < n:
                out.append(lines[j])      # the closing fence
            i = j + 1
        else:
            out.append(line)
            i += 1
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


def _inject_depends_on(block: list, new_deps: list) -> list:
    """Append `new_deps` to a ```wp block's depends_on, returning a NEW block. Handles the inline list
    form (`depends_on: [a, b]`, including empty `[]`) and the block-list form (`depends_on:` then
    indented `- item` lines); if depends_on is absent it inserts an inline one after the id line. Dedupes
    while preserving existing order. Helper for _add_gate_deps_in_cc_text (terminal-gate-closure heal)."""
    di = None
    for k, bl in enumerate(block):
        if re.match(r"\s*depends_on\s*:", bl):
            di = k
            break
    if di is None:                                      # no depends_on -> insert inline after the id line
        ins_at, indent = len(block), ""
        for k, bl in enumerate(block):
            mid = re.match(r"(\s*)id\s*:", bl)
            if mid:
                ins_at, indent = k + 1, mid.group(1)
                break
        return block[:ins_at] + [f"{indent}depends_on: [{', '.join(new_deps)}]"] + block[ins_at:]
    indent = re.match(r"(\s*)", block[di]).group(1)
    m = re.match(r"\s*depends_on\s*:\s*\[(.*)\]\s*$", block[di])
    if m is not None:                                   # inline list form (incl. empty [])
        existing = [x.strip() for x in m.group(1).split(",") if x.strip()]
        merged = existing + [d for d in new_deps if d not in existing]
        block = list(block)
        block[di] = f"{indent}depends_on: [{', '.join(merged)}]"
        return block
    k, item_indent, existing = di + 1, None, []        # block-list form: gather following '- item' lines
    while k < len(block):
        mm = re.match(r"(\s*)-\s*(\S.*)$", block[k])
        if mm and len(mm.group(1)) > len(indent):
            item_indent = mm.group(1)
            existing.append(mm.group(2).strip())
            k += 1
        else:
            break
    to_add = [d for d in new_deps if d not in existing]
    if not to_add:
        return block
    ii = item_indent or (indent + "  ")
    return block[:k] + [f"{ii}- {d}" for d in to_add] + block[k:]


def _add_gate_deps_in_cc_text(text: str, additions: dict) -> str:
    """Return `text` with each ```wp block whose id is in `additions` ({id: [dep_ids]}) having those ids
    appended to its depends_on. Block-buffered (robust to field order); only matched blocks are touched.
    Used by the terminal-gate-closure self-heal to wire a gate to the leaves it must reach (e.g. a
    runner-synthesized foundation added after the backlog was authored)."""
    lines = text.splitlines()
    out, i, n = [], 0, len(lines)
    while i < n:
        line = lines[i]
        if line.strip() == "```wp":
            j = i + 1
            block = []
            while j < n and lines[j].strip() != "```":
                block.append(lines[j])
                j += 1
            bid = None
            for bl in block:
                m = re.match(r"\s*id:\s*(\S+)", bl)
                if m:
                    bid = m.group(1).strip()
                    break
            if bid in additions:
                block = _inject_depends_on(block, list(additions[bid]))
            out.append(line)
            out.extend(block)
            if j < n:
                out.append(lines[j])      # the closing fence
            i = j + 1
        else:
            out.append(line)
            i += 1
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


class DevRunner:
    def __init__(self, cfg: DevRunnerConfig, notifier: Optional[Notifier] = None):
        self.cfg = cfg
        self.notify = notifier or Notifier(cfg)
        self.adapter = scope.select_adapter(cfg.infra_root, cfg.infra_subdir)
        self._scope_grants = self._load_scope_grants()   # wp_id -> [granted paths]; durable scope-decisions
        self.guard = scope.ScopeGuard(self.adapter, grants=self._scope_grants)
        self.infra_spec = None              # data-driven infra descriptor (resolved in _prep_infra)
        self._consecutive_failures = 0
        self._decision_to_apply = {}        # wp_id -> a settled spec decision to apply next implement turn
        self._spec_stage = {}               # wp_id -> escalation stage {rung,signature,rework_at,dec_id}
        self._usage = {a.name: 0 for a in cfg.agents}
        # D'Hondt turn-allocation counters. With ratio_scope='all' the implement + review counters
        # are the SAME dict, so the ratio becomes a GLOBAL call ratio across every turn; with
        # 'implement' (default) they are separate (ratio governs implements; reviews stay independent).
        self._global_ratio = (getattr(cfg, "ratio_scope", "implement") == "all")
        self._turn_counts = {a.name: 0 for a in cfg.agents}
        self._impl_counts = self._turn_counts if self._global_ratio else {a.name: 0 for a in cfg.agents}
        self._review_counts = self._turn_counts if self._global_ratio else {a.name: 0 for a in cfg.agents}
        self._package_meta: dict = {}
        self._skills_by_agent: dict = {}   # per-client SkillPrepResult (skills_enabled/root are per-agent)
        self._last_periodic = 0.0
        self._turns = 0

    # ------------------------------------------------------------------ #
    # Public entrypoint.
    # ------------------------------------------------------------------ #
    def _prep_output_folder(self) -> None:
        """Prepare the output folder BEFORE any control state is created. The folder is used AS-IS -- no
        stage subfolders are assumed, and the infra descriptor + all control state live INSIDE it. A run
        is RESUMED when the folder already holds this runner's durable state (`_runner/dev_baton.json`)
        from a prior run; then its content is left in place to continue. Otherwise, if the folder already
        exists with content, that content is MOVED aside into a newly-created `<ts>_existing/` subfolder
        so the run starts clean (nothing is ever deleted)."""
        import shutil
        from .core import ts_compact
        cfg = self.cfg
        out = cfg.implementation_root
        resumed = os.path.isfile(cfg.baton_path)   # <out>/_runner/dev_baton.json
        os.makedirs(out, exist_ok=True)
        if resumed:
            append_runlog(cfg.runlog_path, f"{utcnow()} | output | resuming in place (dev_baton.json present)")
            return
        runner_dir = os.path.basename(cfg.runner_root.rstrip("/\\")) or "_runner"
        try:
            entries = [e for e in os.listdir(out) if e != runner_dir]   # never archive the tool's own namespace
        except OSError:
            entries = []
        if not entries:
            return
        archive = os.path.join(out, f"{ts_compact()}_existing")
        os.makedirs(archive, exist_ok=True)
        moved = 0
        for e in entries:
            src = os.path.join(out, e)
            if os.path.abspath(src) == os.path.abspath(archive):
                continue
            try:
                shutil.move(src, os.path.join(archive, e)); moved += 1
            except OSError:
                pass
        if moved == 0:
            try:
                os.rmdir(archive)
            except OSError:
                pass
            return
        os.makedirs(cfg.runner_root, exist_ok=True)
        plural = "y" if moved == 1 else "ies"
        self.notify.send("output folder not empty (fresh run)",
                         f"archived {moved} existing entr{plural} into {os.path.basename(archive)}/", "progress")
        append_runlog(cfg.runlog_path,
                      f"{utcnow()} | output | fresh run: archived {moved} pre-existing entr{plural} "
                      f"into {os.path.basename(archive)}/")

    def run(self, once: bool = False, max_turns: Optional[int] = None) -> str:
        """Drive the backlog. Returns 'complete' | 'stopped' | 'needs-human' | 'needs-upstream'."""
        cfg = self.cfg
        self._prep_output_folder()
        for d in (cfg.runner_root, cfg.ledgers_dir, cfg.validation_dir, cfg.history_dir,
                  cfg.quarantine_dir, os.path.join(cfg.runner_root, "drops")):
            os.makedirs(d, exist_ok=True)

        # Intake preflight: is there actually a backlog to build from? (else escalate)
        pre = self._preflight()
        if pre is not None:
            return pre

        if api_keys_present():
            self.notify.send("API key env var(s) set; the runner scrubs them per the "
                             "personal-subscription model", ", ".join(api_keys_present()), "progress")

        # Skills prep: equip each agent with the workspace's skills before it runs.
        for a in cfg.agents:
            sk = skills.prep_skills(cfg, a, self.notify)
            self._skills_by_agent[a.name] = sk
            self.notify.send(f"skills [{a.name}]: {sk.status}", sk.detail, "progress")

        # Resolve the infra adapter — read a descriptor, or have an AI generate one from the infra
        # docs — then build the scope guard from it.
        self._prep_infra()

        # Seed the implementation repo with the infra harness (once).
        self._setup_repo()

        # Parse + validate the backlog.
        command_center = cc.parse(read_text(cfg.command_center_path))
        errs = command_center.validate(class_of_path=self.guard.class_of_path)
        if errs:
            command_center, errs = self._self_heal_command_center(command_center, errs)
        if errs:                                            # terminal-gate closure dimension: wire each gate
            command_center, _chg = self._apply_gate_closure_repairs(command_center)   # to a leaf it omits
            if _chg:                                        # (e.g. a runner-synthesized foundation)
                errs = command_center.validate(class_of_path=self.guard.class_of_path)
        if errs:
            self.notify.send("command center failed validation", f"{len(errs)} error(s)", "needs-human")
            for e in errs[:20]:
                append_runlog(cfg.runlog_path, f"{utcnow()} | backlog-error | {e}")
            return "needs-human"

        command_center = self._ensure_foundation_package(command_center)   # build floor if the backlog omits a foundation
        self._usage = self._count_usage(command_center)

        # Resume: reconcile on-disk state, and (crash recovery) reuse a pending implementer
        # increment already in the drop-box instead of re-launching the agent (crash recovery).
        pending = self._resume(command_center)
        if pending is not None:
            wp, recover = pending
            res = self._safe_drive(wp, self._read_cc(), recover=recover)
            if res in ("needs-human", "stopped"):
                return res
            self._turns += 1
            if once or (max_turns and self._turns >= max_turns):
                return "stopped"

        # Main loop.
        while True:
            command_center = self._read_cc()   # re-read canonical truth (self-heals if corrupt)
            wp = self._pick_package(command_center)
            if wp is None:
                if command_center.is_complete():
                    return self._complete_run(command_center)
                # Nothing ready but not complete -> dependency deadlock or all blocked.
                return self._handle_deadlock(command_center)

            res = self._safe_drive(wp, command_center)
            if res == "needs-human":
                return "needs-human"
            self._turns += 1
            if once or (max_turns and self._turns >= max_turns):
                return "stopped"

    def _safe_drive(self, wp, command_center, recover=None) -> str:
        """Drive a package, converting a CommandCenterError (integrity guard) into a clean
        needs-human halt rather than an uncaught crash."""
        try:
            return self._drive_package(wp, command_center, recover=recover)
        except publish.CommandCenterError as exc:
            self.notify.send("command center integrity error; halting", str(exc), "needs-human")
            return "needs-human"

    def _read_cc(self):
        """Read + parse the command center, self-healing from the last known good backup if the live
        file is ever found unreadable/empty."""
        text = read_text(self.cfg.command_center_path)
        try:
            model = cc.parse(text)
        except Exception:
            model = cc.CommandCenter(text, [])
        if not model.packages:
            good = publish.restore_command_center(self.cfg)
            if good:
                self.notify.send("command center was unreadable; restored last known good",
                                 os.path.basename(good), "progress")
                model = cc.parse(read_text(self.cfg.command_center_path))
        return model

    # ------------------------------------------------------------------ #
    # Preflight / intake.
    # ------------------------------------------------------------------ #
    def _preflight(self) -> Optional[str]:
        cfg = self.cfg
        if cfg.intake_state == "ready" and cfg.command_center_path and os.path.isfile(cfg.command_center_path):
            return None
        # Missing upstream planning/docs.
        if cfg.intake_state in ("needs-upstream-planning", "missing-command-center"):
            if cfg.auto_upstream:
                return self._auto_upstream()
            self.notify.send(cfg.intake_state,
                             "command center missing; pass --auto-upstream (with an upstream planning "
                             "runner configured) or supply the backlog file", "needs-human")
            return "needs-upstream"
        self.notify.send("needs-upstream-docs",
                         "no planning backlog and no documentation to build from", "needs-human")
        return "needs-upstream"

    def _auto_upstream(self) -> str:
        """Invoke the configured upstream planning runner to produce a command center, then resume
        intake. The runner never infers a backlog from docs. If no upstream runner is configured,
        escalate."""
        cfg = self.cfg
        if not cfg.upstream_runner_path or not os.path.isdir(cfg.upstream_runner_path):
            self.notify.send("auto-upstream requested but upstream_runner_path not configured",
                             "", "needs-human")
            return "needs-upstream"
        # The concrete invocation depends on the upstream runner's CLI + a planning seed; we record the
        # escalation artifact and leave the launch to the configured upstream driver (kept explicit, not
        # silently inferred). v1 surfaces this as a bounded escalation rather than a blind launch.
        append_runlog(cfg.runlog_path,
                      f"{utcnow()} | auto-upstream | would invoke upstream planning runner at {cfg.upstream_runner_path}")
        self.notify.send("auto-upstream: a command center must be produced first",
                         "see run.log; resume the dev run once the backlog exists", "needs-human")
        return "needs-upstream"

    # ------------------------------------------------------------------ #
    # Infra adapter (read a descriptor, or have an AI generate one).
    # ------------------------------------------------------------------ #
    def _prep_infra(self) -> None:
        """Resolve the infra adapter that drives seeding, the per-class roots, and validation. Order:
        an explicit `--infra-descriptor`; a persisted `_runner/infra-adapter.json`; else an AI-inferred
        one from the infra docs; else a generic harness fallback (no class roots). Absent infra leaves the run
        infra-degraded. The resolved descriptor is persisted so later runs just read it."""
        cfg = self.cfg
        if not cfg.infra_root:
            return
        spec = None
        descriptor = getattr(cfg, "infra_descriptor_path", None)
        persisted = os.path.join(cfg.runner_root, infra.ADAPTER_FILENAME)
        try:
            if descriptor and os.path.isfile(descriptor):
                spec = infra.load_spec(descriptor)
                self.notify.send("infra: using descriptor", os.path.basename(descriptor), "progress")
            elif os.path.isfile(persisted):
                spec = infra.load_spec(persisted)
                self.notify.send("infra: reusing generated adapter", infra.ADAPTER_FILENAME, "progress")
            elif getattr(cfg, "infer_infra", True):
                spec = self._infer_infra()
        except Exception as exc:
            append_runlog(cfg.runlog_path, f"{utcnow()} | infra | descriptor load failed: {exc}")
            self.notify.send("infra: descriptor INVALID -> running degraded", str(exc)[:200], "progress")
            spec = None
        if spec is None:
            spec = infra.builtin_spec(cfg.infra_root, cfg.infra_subdir, cfg.infra_command)
            if spec is not None:
                self.notify.send("infra: built-in fallback adapter", spec.name, "progress")
        if spec is not None:
            self.infra_spec = spec
            self.adapter = infra.DescriptorAdapter(spec)
            self.guard = scope.ScopeGuard(self.adapter, grants=self._scope_grants)
            cfg.infra_command = spec.command
            # class_priority is PER-PROJECT: take the descriptor's, else the order classes are declared
            # in class_roots. (The tool config no longer hardcodes a class taxonomy.)
            if not cfg.class_priority:
                cfg.class_priority = dict(spec.class_priority) or {c: i for i, c in enumerate(spec.class_roots)}
            for _w in getattr(spec, "warnings", []) or []:
                self.notify.send("infra: descriptor warning", _w, "progress")
                append_runlog(cfg.runlog_path, f"{utcnow()} | infra | descriptor warning: {_w}")
            try:
                infra.save_spec(persisted, spec)
            except Exception:
                pass
            append_runlog(cfg.runlog_path,
                          f"{utcnow()} | infra | adapter '{spec.name}' "
                          f"classes={list(spec.class_roots.keys())} cmd={' '.join(spec.command)}")

    def _infer_infra(self):
        """Launch a one-time infra-analyst turn: the agent reads the infra MD docs + file tree and
        emits `infra-adapter.json`, which the runner validates and persists. Returns an InfraSpec, or
        None if inference produced nothing usable (the caller then falls back)."""
        cfg = self.cfg
        # an explicit doc (when --infra pointed at a file) wins over auto-discovery in the infra root
        doc = getattr(cfg, "infra_doc_path", None) or infra.find_infra_doc(cfg.infra_root)
        md_text = read_text(doc) if doc and os.path.isfile(doc) else ""
        tree = infra.list_tree(cfg.infra_root)
        agent_name = self._pick_implementer() or cfg.first_agent
        agent = cfg.agent(agent_name)
        # A dedicated, WRITABLE infra work dir: a copy of the infra root (build/cache excluded) that
        # serves as the analyst's cwd, with its drop-box a subdir of it. This lets a sandboxed CLI
        # read the harness AND write the descriptor under its cwd, without ever writing into the
        # user's canonical infra stage and without disturbing an implementer's drop-box.
        infra_wt = os.path.join(cfg.runner_root, "work", f"{ts_compact()}_infra")  # <ts>_infra: timestamp-first, role tag last (matches the impl/val worktrees; no wp_id here)
        worktree.snapshot_tree(cfg.infra_root, infra_wt)
        drop = self._worktree_drop(infra_wt)
        baton = DevBaton(
            run_slug=cfg.run_slug, run_id=DevBaton.new_run_id(), turn_seq=self._turns + 1,
            active_agent=agent.name, vendor=agent.vendor, role="infra",
            phase=PHASE_AWAITING_OUTPUT, project_root=cfg.project_root,
            canonical_root=cfg.implementation_root, command_center_path=cfg.command_center_path,
            work_package_id=infra.INFRA_WP_ID, work_package_class=None, baseline_rev="rr-infra",
            drop_box=drop.path, worktree_path=infra_wt)
        prompt = infra.build_analyst_prompt(cfg.infra_root, md_text, tree, drop.path, agent.name)
        self.notify.send("infra: generating adapter from docs",
                         os.path.basename(doc) if doc else "(no doc)", "progress")
        status, _payload = self._execute_turn(baton, agent, prompt, drop)
        spec = None
        if status != "done":
            append_runlog(cfg.runlog_path, f"{utcnow()} | infra | inference produced no adapter ({status})")
        else:
            path = os.path.join(drop.path, infra.ADAPTER_FILENAME)
            if not os.path.isfile(path):
                append_runlog(cfg.runlog_path, f"{utcnow()} | infra | agent wrote no {infra.ADAPTER_FILENAME}")
            else:
                try:
                    spec = infra.load_spec(path)
                except Exception as exc:
                    append_runlog(cfg.runlog_path, f"{utcnow()} | infra | invalid adapter: {exc}")
                    spec = None
        self._archive(drop, None, infra.INFRA_WP_ID, "infra", self._turns + 1)
        worktree.cleanup(infra_wt)
        return spec

    # ------------------------------------------------------------------ #
    # AI environment self-heal (opt-in: cfg.ai_self_heal) for degraded validation.
    # ------------------------------------------------------------------ #
    def _make_ai_heal(self, wp):
        """Build the environment-only AI repair hook passed to the degraded validation lanes. The hook
        signature is `(cwd, test_cmd, last_output) -> bool` (see validate._build_lane)."""
        return lambda cwd, test_cmd, last_output: self._ai_env_heal(wp, cwd, test_cmd, last_output)

    def _ai_env_heal(self, wp, checkout: str, test_cmd, last_output: str) -> bool:
        """Run ONE bounded AI turn to make the project's environment RUNNABLE in the validation
        checkout, when the deterministic provision+retry could not. ENVIRONMENT-ONLY: the package's
        DECLARED artifacts are hashed before and after; if the turn changed any of them the heal is
        REJECTED (returns False) so validation still judges the harvested source, never AI-edited code.
        Returns True iff a turn completed AND the declared source is byte-for-byte intact (the caller
        then retries the command)."""
        from .core import sha256_file
        cfg = self.cfg

        def _digest():
            d = {}
            for p in wp.artifact_paths():
                fp = os.path.join(checkout, *p.split("/"))
                d[p] = sha256_file(fp) if os.path.isfile(fp) else None
            return d

        before = _digest()
        agent = cfg.agent(self._pick_implementer() or cfg.first_agent)
        drop = self._worktree_drop(checkout)
        baton = DevBaton(
            run_slug=cfg.run_slug, run_id=DevBaton.new_run_id(), turn_seq=self._turns + 1,
            active_agent=agent.name, vendor=agent.vendor, role="heal",
            phase=PHASE_AWAITING_OUTPUT, project_root=cfg.project_root,
            canonical_root=cfg.implementation_root, command_center_path=cfg.command_center_path,
            work_package_id=wp.id, work_package_class=wp.wp_class, baseline_rev="rr-heal",
            drop_box=drop.path, worktree_path=checkout)
        prompt = _build_env_heal_prompt(wp, test_cmd, last_output, checkout, drop.path)
        self.notify.send("validate: AI environment self-heal", " ".join(test_cmd)[:80], "progress")
        # Cap the heal turn at the harness budget (min with turn_timeout so a higher harness value can't
        # extend it) -- a doomed env-repair gives up fast instead of riding the full agent hour.
        status, _payload = self._execute_turn(baton, agent, prompt, drop,
                                              timeout_sec=min(self._harness_timeout(), cfg.turn_timeout_sec))
        self._archive(drop, None, wp.id, "heal", self._turns + 1)
        if status != "done":
            append_runlog(cfg.runlog_path, f"{utcnow()} | heal | AI env-heal turn did not complete ({status})")
            return False
        changed = [p for p, h in before.items() if h != _digest().get(p)]
        if changed:
            append_runlog(cfg.runlog_path,
                          f"{utcnow()} | heal | REJECTED (env-only): AI heal modified declared source {changed[:4]}")
            return False
        append_runlog(cfg.runlog_path, f"{utcnow()} | heal | AI env-heal complete; declared source intact -> retry")
        return True

    # ------------------------------------------------------------------ #
    # Repo setup.
    # ------------------------------------------------------------------ #
    def _setup_repo(self) -> None:
        """Seed the implementation repository (the buildable tree at the implementation root) with the
        infra harness once, so the harness can build/validate agent artifacts that drop into its
        convention-based layout. Idempotent via a marker; never clobbers published files on resume."""
        cfg = self.cfg
        os.makedirs(cfg.implementation_root, exist_ok=True)
        marker = os.path.join(cfg.runner_root, ".repo-seeded")
        if os.path.exists(marker):
            return
        if cfg.infra_root and self.infra_spec is not None:
            # Descriptor-driven seeding: copy the harness per the adapter's seed globs.
            n = infra.setup_seed(cfg.infra_root, self.infra_spec, cfg.implementation_root)
            append_runlog(cfg.runlog_path, f"{utcnow()} | seed | harness ({self.infra_spec.name}) "
                          f"-> implementation root ({n} files)")
        else:
            harness = find_harness_dir(cfg.infra_root)
            if harness:
                for entry in os.listdir(harness):
                    if entry in ("_history", "_runner", ".git"):
                        continue
                    src = os.path.join(harness, entry)
                    dst = os.path.join(cfg.implementation_root, entry)
                    try:
                        if os.path.isdir(src):
                            shutil.copytree(src, dst, dirs_exist_ok=True)
                        elif not os.path.exists(dst):
                            shutil.copyfile(src, dst)
                    except Exception as exc:
                        append_runlog(cfg.runlog_path, f"{utcnow()} | seed | skip {entry}: {exc}")
                append_runlog(cfg.runlog_path, f"{utcnow()} | seed | harness -> implementation root")
        with open(marker, "w", encoding="utf-8") as fh:
            fh.write(utcnow())

    # ------------------------------------------------------------------ #
    # Resume reconciliation + crash recovery.
    # ------------------------------------------------------------------ #
    def _resume(self, command_center):
        """Reload the persisted DevBaton and reconcile on-disk state. If an
        IMPLEMENTER turn was in flight (baton role=implementer, its package still `in-progress`) and a
        completed increment is already waiting in that agent's drop-box, return (wp, recover) so the
        runner REUSES that increment rather than re-launching the (expensive) agent. Otherwise
        reconcile normally and return None."""
        cfg = self.cfg
        baton = None
        if os.path.isfile(cfg.baton_path):
            try:
                baton = DevBaton.from_path(cfg.baton_path)
            except Exception:
                baton = None
        recover = None
        agent_names = [a.name for a in cfg.agents]
        if (baton and baton.role == ROLE_IMPLEMENTER and baton.work_package_id
                and baton.active_agent in agent_names):
            wp = command_center.by_id.get(baton.work_package_id)
            if wp and wp.status == "in-progress":
                # The drop-box now lives inside the (saved) worktree; trust the baton's recorded
                # path, falling back to the legacy fixed location for older batons.
                drop = DropBox(baton.drop_box or cfg.drop_box_path(baton.active_agent))
                if drop.find_done() and drop.has_manifest():
                    recover = (wp, {"agent": baton.active_agent, "drop": drop, "baton": baton})
        skip_wp = recover[0].id if recover else None
        skip_agent = recover[1]["agent"] if recover else None
        self._reconcile(command_center, skip_wp=skip_wp, skip_agent=skip_agent)
        return recover

    def _reconcile(self, command_center, skip_wp=None, skip_agent=None) -> None:
        """Recompute each package's status from the canonical command-center field plus the latest
        ledger event; trust the canonical state on disagreement. Any package stuck mid-turn in
        `in-progress` is reset to a ready state, and loose drop-box scratch from an interrupted turn is
        quarantined. The package/agent being crash-recovered (skip_wp/skip_agent) is left untouched."""
        cfg = self.cfg
        from .state import latest_status, latest_block_reason
        disagreements = 0
        for p in command_center.packages:
            if p.id == skip_wp:
                continue
            led = latest_status(cfg.ledgers_dir, p.id)
            # `in-progress` and `awaiting-review` are TRANSIENT mid-turn states: after a restart no turn is
            # actually running, so they must be reset to a READY state. Leaving a package `awaiting-review`
            # strands it (neither ready nor blocked) -> the scheduler reports 'no ready packages' and halts.
            if led and led != p.status and p.status not in ("in-progress", "awaiting-review"):
                disagreements += 1
                append_runlog(cfg.runlog_path,
                              f"{utcnow()} | resume | wp={p.id} cc={p.status} ledger={led}; trusting cc")
            if p.status == "awaiting-review":
                publish.write_status(cfg, p.id, status="in-rework")   # resume from the validated increment
                append_runlog(cfg.runlog_path,
                              f"{utcnow()} | resume | wp={p.id} awaiting-review -> in-rework (re-validate + re-review)")
            elif p.status == "in-progress":
                publish.write_status(cfg, p.id, status="in-rework" if led == "in-rework" else "not-started")
            elif p.status == "blocked":
                # A TRANSIENT block (reviewer/agent unavailable, quota/session limit) is NOT the package's
                # fault, so requeue it -> the run self-heals once the condition clears (e.g. the quota reset),
                # no human edit. If it recurs, the package simply re-blocks. Genuine blocks stay put.
                reason = latest_block_reason(cfg.ledgers_dir, p.id)
                if reason in _TRANSIENT_BLOCK_REASONS:
                    publish.write_status(cfg, p.id, status="in-rework" if led == "in-rework" else "not-started")
                    append_runlog(cfg.runlog_path,
                                  f"{utcnow()} | resume | wp={p.id} blocked({reason}) -> requeued "
                                  f"(transient — not a real blocker)")
        for a in cfg.agents:
            if a.name == skip_agent:
                continue
            drop = DropBox(cfg.drop_box_path(a.name))
            if drop.loose_entries():
                publish.quarantine_output(cfg, drop, "resume-sweep", "loose scratch on resume")
        if disagreements:
            self.notify.send(f"resume: reconciled {disagreements} status disagreement(s)", "", "progress")

    # ------------------------------------------------------------------ #
    # Scheduling.
    # ------------------------------------------------------------------ #
    def _weight_of(self, name: str) -> int:
        try:
            w = int((self.cfg.agent_ratio or {}).get(name, 1))
        except Exception:
            w = 1
        return w if w >= 0 else 1

    def _count_usage(self, command_center) -> dict:
        """Tally authored turns per agent from the ledgers (durable across restarts)."""
        counts = {a.name: 0 for a in self.cfg.agents}
        from .state import read_events
        for p in command_center.packages:
            for ev in read_events(self.cfg.ledgers_dir, p.id):
                aid = ev.get("agent_id") or ""
                for a in self.cfg.agents:
                    if aid.startswith(a.name):
                        counts[a.name] += 1
                        break
        return counts

    def _impl_order(self) -> list:
        """Implementer-capable agents, first_agent first (so D'Hondt ties favor it and 1:1 weights
        reproduce a clean alternation starting with first_agent)."""
        names = [a.name for a in self.cfg.agents_with_role(ROLE_IMPLEMENTER)]
        return sorted(names, key=lambda n: n != self.cfg.first_agent)

    def _pick_implementer(self) -> Optional[str]:
        """Choose the implementer agent. When explicit turn weights are configured (e.g.
        --codex-ratio 6 --claude-ratio 3), distribute implementer turns by D'Hondt highest-averages
        — interleaving 6:3 as evenly as possible. A weight of
        0 excludes a vendor. With no weights set, fall back to role bias (Codex implements), then
        lower implementer usage, then name."""
        order = [n for n in self._impl_order() if self._weight_of(n) > 0]
        if not order:
            return None
        if self.cfg.agent_ratio:
            weights = {n: self._weight_of(n) for n in order}
            pick = dhondt_pick(weights, self._impl_counts, order)
            if pick:
                return pick
        cands = [self.cfg.agent(n) for n in order]
        cands.sort(key=lambda a: (a.role_bias != ROLE_IMPLEMENTER,
                                  self._impl_counts.get(a.name, 0), a.name))
        return cands[0].name

    def _pick_package(self, command_center):
        ready = command_center.ready_set(self.cfg.class_priority)
        return ready[0] if ready else None

    def _choose_reviewer(self, names: list):
        """Pick one reviewer among eligible `names` by the SAME D'Hondt ratio used for implementer
        turns (weighted by review-turn usage), so review turns follow --codex-ratio/--claude-ratio
        where the cross-vendor + rotation rules leave a choice. Falls back to the first name."""
        if not names:
            return None
        if self.cfg.agent_ratio:
            weights = {n: self._weight_of(n) for n in names}
            return dhondt_pick(weights, self._review_counts, names) or names[0]
        return names[0]

    def _agent_skills(self, agent):
        """The per-client skill state (workspace + available skills) for `agent`, resolved at
        startup from its own skills_enabled/skills_root (falling back to the global config)."""
        return self._skills_by_agent.get(agent.name) or skills.SkillPrepResult("skills-absent", "")

    def _attestation_required(self, wp, available) -> list:
        """The relevant skills actually AVAILABLE to the acting agent -- the ones it must attest it
        consulted (L2). Empty when that client's skills are absent/disabled."""
        rel = skills.relevant_skills(available, wp)
        return [s for s in rel if s in available]

    # ------------------------------------------------------------------ #
    # Drive one package through implement -> validate -> review -> finalize.
    # ------------------------------------------------------------------ #
    def _drive_package(self, wp, command_center, recover=None) -> str:
        """Drive one package through implement -> validate -> review -> finalize. Returns 'ok' to
        continue, or 'needs-human' to stop the run. When `recover` is provided (resume crash
        recovery), the implementer turn already ran pre-crash and its increment is waiting in the
        drop-box, so the launch is SKIPPED and that increment is reused instead of wasting a turn."""
        cfg = self.cfg

        if recover is None:
            # Non-convergence guard: reviewers keep flipping approve<->rework on the same finding
            # (genuine disagreement / ambiguous spec). Route it through the same self-resolving ladder
            # instead of thrashing for hours.
            # --- Unified, self-resolving spec-decision escalation (NEVER escalates to a human) ----- #
            # Both stuck entry points feed ONE ladder: advisory -> override -> auto-resolve. A recorded
            # decision is a HYPOTHESIS; if the SAME failure persists it climbs a rung, and the terminal
            # rung is a deterministic AUTO-RESOLVE the runner completes itself (record a decision, waive
            # the unsatisfiable lane / adopt a resolution, finalize). Every rung lands in spec-decisions.md.
            if getattr(cfg, "spec_feasibility_debate", True) and not self._try_scope_resolution(wp):
                osc = self._oscillation(wp.id)
                if osc is not None:
                    # reviewer non-convergence: was a human block -> now the SAME self-resolve terminal.
                    self._auto_resolve_review(wp, osc)
                else:
                    sig = self._failure_sig(wp.id)
                    rwk = latest_rework_iter(cfg.ledgers_dir, wp.id)
                    action, rung = escalation.plan(
                        self._spec_stage.get(wp.id), stuck=bool(self._spec_debate_trigger(wp)),
                        signature=sig, rework_iter=rwk,
                        verify_after=getattr(cfg, "spec_decision_verify_after", 2))
                    if action == "reset":
                        self._spec_stage.pop(wp.id, None)
                    elif action == "debate":
                        try:
                            did = self._run_spec_feasibility_debate(wp, rung)
                            if did:
                                self._spec_stage[wp.id] = escalation.make_stage(rung, sig, rwk, did)
                        except Exception as exc:
                            append_runlog(cfg.runlog_path, f"{utcnow()} | spec-debate | wp={wp.id} | error: {exc}")
                    elif action == "auto-resolve":
                        self._queue_auto_resolve_spec(wp)
            # K-iteration rework bound -> self-resolve (never halt/needs-human) unless the feature is off.
            if latest_rework_iter(cfg.ledgers_dir, wp.id) >= cfg.max_rework_iters:
                if getattr(cfg, "spec_feasibility_debate", True):
                    self._queue_auto_resolve_spec(wp)         # cap reached -> auto-resolve, never halt
                else:
                    stop = self._on_rework_exhausted(wp)
                    if stop is not None:
                        return stop

            impl_name = self._pick_implementer()
            if impl_name is None:
                return self._block_package(wp, FC_MISSING_TOOL, "no implementer agent available")
            self._impl_counts[impl_name] = self._impl_counts.get(impl_name, 0) + 1  # D'Hondt tally

            publish.write_status(cfg, wp.id, status="in-progress")

            # --- implementer turn ------------------------------------------ #
            impl = cfg.agent(impl_name)
            baseline = worktree.current_baseline(cfg.implementation_root, cfg.git_executable)
            wt = worktree.make_implementer_worktree(cfg.implementation_root,
                                                    os.path.join(cfg.runner_root, "work"), wp.id,
                                                    ignore_names=(self.infra_spec.ignore if self.infra_spec else None))
            # Rework continuity: seed the worktree with this package's PRIOR attempt (its last drop)
            # so the implementer EDITS its previous work to address the finding instead of starting
            # from a clean baseline. It still resubmits the COMPLETE manifest each turn.
            prior = self._load_last_increment(wp.id)
            if prior:
                worktree.apply_overlay(wt, prior)
            feedback = self._last_rework_feedback(wp.id)
            _findings = self._rework_findings(wp.id)   # the FULL set of distinct findings so far, not just the last
            if _findings:
                feedback = {**(feedback or {}), "findings": _findings}
            # Decision-apply turn: a settled reviewer-consensus spec decision is queued for this package.
            # Hand it to the implementer (also as SPEC-DECISION.txt in the worktree) so it applies the
            # agreed reading AND embeds a source comment citing the decision id.
            _decision = self._decision_to_apply.get(wp.id)
            if _decision:
                feedback = {**(feedback or {}), "decision": _decision}
                self._write_decision_marker(wt, _decision)
            drop = self._worktree_drop(wt)   # drop-box INSIDE the worktree (sandbox-writable cwd)
            baton = self._baton(wp, impl, ROLE_IMPLEMENTER, drop.path, wt, baseline,
                                rework_iter=latest_rework_iter(cfg.ledgers_dir, wp.id))
            _sk = self._agent_skills(impl)
            _rel = skills.relevant_skills(_sk.available, wp)
            _paths = {s: skills.skill_md_path(_sk.workspace, s, impl.vendor) for s in _rel}
            prompt = build_implementer_prompt(cfg, impl, baton, wp,
                                              skills.skill_pointer_text(_rel, ROLE_IMPLEMENTER, _paths),
                                              rework_feedback=feedback, has_prior=bool(prior))
            status, payload = self._execute_turn(baton, impl, prompt, drop)
            if status != "done":
                self._archive(drop, None, wp.id, ROLE_IMPLEMENTER, baton.turn_seq)  # keep CLI logs
                worktree.cleanup(wt)
                return self._on_turn_failure(wp, impl, ROLE_IMPLEMENTER, status, payload)
        else:
            # --- crash recovery: reuse the implementer increment already in the drop-box --- #
            impl = cfg.agent(recover["agent"])
            drop = recover["drop"]
            baton = recover["baton"]
            baseline = baton.baseline_rev
            # Clean the saved worktree only if it is a real ephemeral one under _runner/work (a real
            # crash); never the implementation root itself (the self-test's recovery shortcut).
            wt = baton.worktree_path if self._ephemeral(baton.worktree_path) else None
            self.notify.send("resume: reusing pending implementer increment",
                             f"{wp.id} ({impl.name})", "progress")
            append_runlog(cfg.runlog_path, f"{utcnow()} | resume | reusing pending increment "
                          f"wp={wp.id} agent={impl.name} (no re-launch)")

        # --- harvest + scope + validate ------------------------------------ #
        outcome = self._harvest_and_validate(wp, impl, drop, wt, baseline)
        if outcome[0] != "validated":
            self._archive(drop, None, wp.id, ROLE_IMPLEMENTER, baton.turn_seq)  # preserve the increment
            worktree.cleanup(wt)
            return "needs-human" if outcome[0] == "needs-human" else "ok"
        manifest, overlay, vresult, checkout = outcome[1], outcome[2], outcome[3], outcome[4]

        # validation passed -> awaiting-review
        publish.write_status(cfg, wp.id, status="awaiting-review")
        self._record_meta(wp.id, validation_mode=vresult.mode)
        append_event(cfg.ledgers_dir, wp.id, LedgerEvent(
            kind="validate", turn_seq=baton.turn_seq, role=ROLE_IMPLEMENTER,
            agent_id=self._agent_id(impl, baton), vendor=impl.vendor, next_status="awaiting-review",
            baseline_rev=baseline, manifest_sha256=self._manifest_sha(drop),
            validation_summary=vresult.to_summary_dict()))
        self._save_validation(wp.id, vresult)

        # Decision application: this candidate applied a settled spec-decision.
        #  * AUTO-RESOLVE terminal -> the runner has already decided to finalize itself (an unsatisfiable
        #    lane was waived, or a non-converging review was self-resolved); it finalizes DIRECTLY, since
        #    finalizing IS the terminal rung's whole purpose.
        #  * ANY OTHER decision (reviewer-consensus, spec-override, spec-advisory) -> the deliberation/
        #    debate settled WHAT to do, but no reviewer has seen the ACTUAL APPLIED DIFF yet, so the
        #    applied change still goes through a fresh INDEPENDENT REVIEW below before it may finalize.
        _pend = self._decision_to_apply.pop(wp.id, None)
        if _pend is not None and _pend.get("verdict") == "auto-resolve":
            append_runlog(cfg.runlog_path,
                          f"{utcnow()} | decision-applied | wp={wp.id} | {_pend.get('id')} | finalize via auto-resolve terminal")
            self.notify.send(f"spec decision {_pend.get('id')} applied -> finalize", wp.id, "progress")
            self._finalize_package(wp, manifest, overlay, impl, vresult)
            self._archive(drop, None, wp.id, ROLE_IMPLEMENTER, baton.turn_seq)
            worktree.cleanup(wt)
            worktree.cleanup(checkout)
            self._maybe_periodic(command_center=cc.parse(read_text(cfg.command_center_path)),
                                 current=wp.id, last_lane="pass")
            return "ok"
        # A reviewer-CONSENSUS decision was applied -> VERIFY it (a reviewer confirms DEC applied + cited
        # WITHOUT re-opening the settled point). spec-override/spec-advisory came from a feasibility DEBATE
        # (their implementation was never reviewed) -> a normal fresh review.
        _verify = _pend if (_pend is not None and _pend.get("verdict") not in ("spec-override", "spec-advisory")) else None
        if _pend is not None:
            append_runlog(cfg.runlog_path,
                          f"{utcnow()} | decision-applied | wp={wp.id} | {_pend.get('id')} | "
                          + ("verify-review" if _verify else f"{_pend.get('verdict')} -> review"))

        # --- reviewer turn(s) ---------------------------------------------- #
        # Require N CONSECUTIVE approving reviews of THIS validated candidate before finalizing
        # (cfg.required_approvals). A genuine rework verdict breaks the streak and re-implements; a
        # REVIEW FAULT (reviewer produced no trusted verdict -- crash/garbled/attestation miss) does
        # NOT re-implement: the SAME validated candidate is re-reviewed (handoff), bounded by
        # consecutive_failure_factor * reviewer-count, then BLOCKED for a human. Prior approvals in the
        # streak are preserved across faults.
        need = max(1, getattr(cfg, "required_approvals", 1))
        reviewers_n = max(1, len([a for a in cfg.agents_with_role("reviewer") if self._weight_of(a.name) > 0]))
        fault_budget = max(1, cfg.consecutive_failure_factor) * reviewers_n
        approvals, res, approved_by, faults, t = 0.0, "approved", [], 0, 0
        cand_reviews, deliberated = [], False
        while approvals < need:
            res, rname, finding = self._review_package(wp, impl, vresult, checkout, baton.turn_seq + t,
                                                       exclude=approved_by, defer_rework=True, verify_decision=_verify)
            t += 1
            if res == "approved":
                # WEIGHTED approval (no hard floor): a skill-attested verdict is a full reviewer (1.0);
                # a well-formed but UN-attested verdict counts as a fraction (default 0.25), so finalizing
                # purely on un-attested reviews needs proportionally more of them. Only a full approval
                # claims the independent-reviewer slot (approved_by); an un-attested one may be re-reviewed
                # so its fractions can accumulate toward `need`.
                _att = (finding or {}).get("attested", True)
                w = 1.0 if _att else getattr(cfg, "unattested_approval_weight", 0.25)
                approvals += w
                if rname:
                    cand_reviews.append({"reviewer": rname, "verdict": "approved", "weight": w})
                    if _att:
                        approved_by.append(rname)
                continue
            if res == "review-fault":
                faults += 1
                if faults >= fault_budget:
                    res = self._block_package(
                        wp, FC_REVIEW_UNAVAILABLE,
                        "no reviewer produced a trusted verdict after %d attempts" % faults,
                        as_block=True)
                    break
                continue
            # res == "rework" (DEFERRED, not yet recorded). If a prior reviewer APPROVED this same
            # candidate, reviewers DISAGREE -> run a consensus deliberation before re-implementing.
            cand_reviews.append({"reviewer": rname, "verdict": "rework", **(finding or {})})
            if cfg.reviewer_consensus and not deliberated and approvals >= 1 and reviewers_n >= 2 and not _verify:
                deliberated = True
                self._resolve_disagreement(wp, impl, vresult, checkout, baton.turn_seq + t,
                                           cand_reviews, finding, rname)
                res = "rework"
                break
            # not a disagreement (no prior approval) or consensus disabled -> a normal rework
            self._commit_rework(wp, rname, finding, f"review rework: {((finding or {}).get('notes') or '')[:2000]}")
            res = "rework"
            break
        if approvals >= need:
            self._finalize_package(wp, manifest, overlay, impl, vresult)
        # 'rework'/'blocked' already recorded inside _review_package. Archive the implementer
        # increment BEFORE discarding the worktree it now lives in.
        self._archive(drop, None, wp.id, ROLE_IMPLEMENTER, baton.turn_seq)
        worktree.cleanup(wt)
        worktree.cleanup(checkout)
        if res == "needs-human":
            return "needs-human"
        self._maybe_periodic(command_center=cc.parse(read_text(cfg.command_center_path)), current=wp.id,
                             last_lane="pass" if approvals >= need else "fail")
        return "ok"

    # ------------------------------------------------------------------ #
    def _harness_timeout(self) -> int:
        """Timeout for build/test VALIDATION (the infra harness + the degraded fallback lanes). Defaults to
        turn_timeout_sec, but cfg.harness_timeout_sec (when > 0) caps it shorter so a doomed build / hang
        gives up sooner -- without shortening agent turns."""
        return getattr(self.cfg, "harness_timeout_sec", 0) or self.cfg.turn_timeout_sec

    def _should_skip_harness(self, wp) -> bool:
        """Once the environment is confirmed broken THIS run (the degrade memo is non-empty), the harness
        will only re-fail the same way -- and since it fails at PROVISIONING, the package's own tests never
        run regardless, so skipping it loses no test coverage. cfg.env_reprobe_every>0 enables skipping the
        (doomed) harness for such packages and degrading directly, while RE-PROBING with the real harness
        every Nth package to catch a recovered environment (so it is never fully blind). 0 (default) =
        always run the harness."""
        n = getattr(self.cfg, "env_reprobe_every", 0)
        if n <= 0 or not self._ensure_env_memo():
            return False
        cnt = getattr(self, "_env_skip_count", 0)
        self._env_skip_count = cnt + 1
        return (cnt % n) != 0          # cnt 0, n, 2n, ... -> re-probe (run real harness); in between -> skip

    def _degrade_env_directly(self, wp, mani, checkout, scope_ok, waive):
        """Degrade a package WITHOUT running the harness (env already confirmed broken this run, and this is
        not a re-probe turn). The harness would fail at provisioning before any test runs, so this loses no
        coverage -- it only assumes the env is still broken, which the periodic re-probe verifies. Validates
        by existence + scope exactly like a normal env-degrade, just without the doomed build."""
        key = next(iter(self._ensure_env_memo()), "environment-degraded")
        append_runlog(self.cfg.runlog_path, f"{utcnow()} | env-skip | {wp.id} | harness skipped "
                      f"(memoized degrade; re-probe every {getattr(self.cfg, 'env_reprobe_every', 0)})")
        return self._degrade_env(wp, mani, checkout, scope_ok, waive,
                                 "environment unavailable (harness skipped; degraded earlier this run)",
                                 key, memoized=True)

    def _harvest_and_validate(self, wp, impl, drop, wt, baseline) -> Tuple:
        """Parse + hash-verify the manifest, run the scope guard, then run authoritative validation
        in a clean checkout. Returns one of:
            ('validated', manifest, overlay, vresult, checkout_dir)
            ('rework', )           # content reject / scope violation / validation fail (handled)
            ('needs-human', )      # escalation
        """
        cfg = self.cfg
        if not drop.has_manifest():
            self._fail_content(wp, impl, "no patch_manifest.json in drop-box")
            return ("rework",)
        try:
            mani = manifest_mod.parse(drop.manifest_path())
        except Exception as exc:
            self._fail_content(wp, impl, f"unparseable manifest: {exc}")
            return ("rework",)

        ok, errs = manifest_mod.validate(mani, drop, wp.id, impl.require_hash, expected_class=wp.wp_class)
        if not ok:
            self._fail_content(wp, impl, "; ".join(errs[:4]))
            return ("rework",)

        # Path safety: reject any dest that is unsafe to CREATE on disk -- a leftover spec placeholder
        # ('<run_id>') or an OS-illegal char -- BEFORE any write/overlay/checkout. Otherwise os.makedirs
        # throws WinError 123 and crashes the whole run; instead make it a recoverable content rework.
        for f in mani.files:
            why = _illegal_dest(f.dest)
            if why:
                self._rework(wp, impl, "spec-gap", artifact_ptr=f.dest, clause_ptr="artifact path",
                             detail=(f"unsafe artifact path '{f.dest}' {why}. Write to a CONCRETE path "
                                     f"(e.g. a real run id under reports/runs/), not a literal spec "
                                     f"placeholder like <run_id>."))
                return ("rework",)

        # Skills accounting (cite-or-justify): when skills exist in the workspace, the implementer
        # must EITHER cite + verify the relevant skill(s) OR justify (in the manifest) why none is needed.
        _sk = self._agent_skills(impl)
        if _sk.available:
            att_req = self._attestation_required(wp, _sk.available)
            reported, justification = None, ""
            try:
                _m = read_json(drop.manifest_path())
                reported = _m.get("skills_consulted")
                justification = _m.get("skills_justification", "") or ""
            except Exception:
                reported, justification = None, ""
            aok, aerrs = skills.verify_skill_attestation(_sk.workspace, att_req, reported, justification)
            if not aok:
                self._rework(wp, impl, "spec-gap", artifact_ptr="patch_manifest.json",
                             clause_ptr="skills-attestation",
                             detail="skill attestation failed: " + "; ".join(aerrs[:3]))
                return ("rework",)

        # Destination scope guard — never overridable, even by a clean validation + approval. Declared
        # DELETIONS are scope-checked too: a package may only remove paths it owns.
        dests = [f.dest for f in mani.files]
        del_dests = list(getattr(mani, "deletions", []) or [])
        scope_ok, results = self.guard.check_all(dests + del_dests, wp)
        if not scope_ok:
            bad = [r for r in results if not r.allowed]
            reason = "scope violation: " + "; ".join(f"{r.dest}({r.reason})" for r in bad[:4])
            publish.quarantine_output(cfg, drop, wp.id, reason)
            self._rework(wp, impl, "spec-gap",
                         artifact_ptr=bad[0].dest, clause_ptr="scope allowlist", detail=reason)
            return ("rework",)

        # Authoritative validation in a clean checkout = baseline + only the harvested files.
        overlay = publish.harvest_overlay(drop, mani)
        self._save_last_increment(wp.id, overlay)   # persist this drop so a later rework continues from it
        checkout = worktree.make_validation_checkout(cfg.implementation_root,
                                                     os.path.join(cfg.runner_root, "work"),
                                                     wp.id, overlay,
                                                     ignore_names=(self.infra_spec.ignore if self.infra_spec else None))
        if del_dests:
            # Soft-delete the declared paths IN THE CHECKOUT (rename to <path>.deleted_at_<ts>) so validation
            # -- repo-shape existence and the harness -- sees the removal, exactly as the canonical repo will.
            publish.apply_deletions(checkout, del_dests)
        # A queued AUTO-RESOLVE decision waives its named lane(s) so the package can finalize.
        _waive = set((self._decision_to_apply.get(wp.id) or {}).get("waive_lanes") or [])
        if str(getattr(wp, "id", "")).startswith(_RUNNER_SYNTH_PREFIX):
            # Runner-synthesized scaffold (e.g. the foundation build floor): validate by EXISTENCE of its
            # declared artifacts only -- it is scaffold the harness needs in order to build, not a feature,
            # so it must never be gated on the full feature suite.
            vresult = validate.run_fallback_lanes(checkout, wp, mani, scope_ok, cfg.turn_timeout_sec,
                                                  waive=_waive, shape_only=True)
        elif self.infra_spec is not None:
            if self._should_skip_harness(wp):
                vresult = self._degrade_env_directly(wp, mani, checkout, scope_ok, _waive)
            else:
                vresult = infra.run_harness(self.infra_spec, checkout, self._harness_timeout(), scope_ok)
                if _waive:
                    vresult = validate.apply_waivers(vresult, _waive)
                if not vresult.ok and validate.is_environment_failure(vresult):
                    vresult = self._heal_or_degrade_env(wp, mani, checkout, scope_ok, vresult, _waive)
                elif vresult.ok and getattr(self, "_env_degraded_sigs", None):
                    self._env_degraded_sigs = set()      # a re-probe PASSED -> env recovered -> stop skipping
                    self._env_skip_count = 0
                    append_runlog(self.cfg.runlog_path, f"{utcnow()} | env-reprobe | {wp.id} | "
                                  f"harness recovered -> resume full validation")
        else:
            # No resolved descriptor -> infra-degraded: GENERIC multi-stack fallback lanes (repo-shape,
            # build-auto by detected build file, package-declared command). Nothing stack-specific is
            # hardcoded; a harness command, when one exists, comes only from the infra descriptor.
            ai_heal = self._make_ai_heal(wp) if getattr(cfg, "ai_self_heal", False) else None
            vresult = validate.run_fallback_lanes(checkout, wp, mani, scope_ok, self._harness_timeout(),
                                                  ai_heal=ai_heal, waive=_waive)
        if not vresult.ok:
            # Record whether THIS failure was environment-class, so the spec-feasibility debate can skip it
            # (an env failure is owned by the env-degrade lane, not the spec lane). True even for an env
            # recurrence-gate rework, since _heal_or_degrade_env returns the original env-failing result.
            self._fail_was_env = getattr(self, "_fail_was_env", {})
            self._fail_was_env[wp.id] = validate.is_environment_failure(vresult)
            self._save_validation(wp.id, vresult)
            worktree.cleanup(checkout)
            self._rework(wp, impl, "failed-validation",
                         artifact_ptr=(dests[0] if dests else None),
                         clause_ptr="acceptance/lanes",
                         detail=f"validation failed (mode={vresult.mode})")
            return ("rework",)
        self._fail_was_env = getattr(self, "_fail_was_env", {})
        self._fail_was_env[wp.id] = False        # a clean validation clears any prior env-failure flag
        return ("validated", mani, overlay, vresult, checkout)

    def _conduct_review(self, wp, reviewer, mode, impl, vresult, checkout, turn_seq, peer_positions=None,
                        verify_decision=None):
        """Run ONE reviewer turn with NO canonical side effects (no selection, no rework/approve
        recording). Returns (status, finding, aid): status in 'approved' | 'rework' | 'review-fault';
        finding is a dict (reason/artifact_ptr/clause_ptr/notes) on rework, or {kind,detail} on a
        fault, else None. `peer_positions` switches the prompt to a consensus-deliberation frame."""
        cfg = self.cfg
        rdrop = self._worktree_drop(checkout)
        baton = self._baton(wp, reviewer, ROLE_REVIEWER, rdrop.path, checkout,
                            vresult.summary.get("baseline_rev"), turn_seq=turn_seq)
        baton.review_required_vendor = (None if mode == review.MODE_CROSS_VENDOR else reviewer.vendor)
        _sk = self._agent_skills(reviewer)
        _rel = skills.relevant_skills(_sk.available, wp)
        _paths = {s: skills.skill_md_path(_sk.workspace, s, reviewer.vendor) for s in _rel}
        prompt = build_reviewer_prompt(cfg, reviewer, baton, wp, impl.name, vresult.to_summary_dict(),
                                       skills.skill_pointer_text(_rel, ROLE_REVIEWER, _paths),
                                       peer_positions=peer_positions, verify_decision=verify_decision)
        status, payload = self._execute_turn(baton, reviewer, prompt, rdrop)
        aid = self._agent_id(reviewer, baton)
        if status != "done":
            self._archive(rdrop, None, wp.id, ROLE_REVIEWER, baton.turn_seq)
            return ("review-fault", {"kind": status, "detail": payload}, aid)
        review_doc = rdrop.read_review() or {}
        verdict = review.parse_verdict(review_doc, mode=mode)
        self._archive(rdrop, None, wp.id, ROLE_REVIEWER, baton.turn_seq)
        if not verdict.well_formed:
            return ("review-fault", {"kind": "no-verdict", "detail": "reviewer produced no usable verdict"}, aid)
        _attested = True
        if _sk.available:
            att_req = self._attestation_required(wp, _sk.available)
            aok, aerrs = skills.verify_skill_attestation(
                _sk.workspace, att_req, review_doc.get("skills_consulted"),
                review_doc.get("skills_justification", "") or "")
            if not aok:
                # The reviewer produced a WELL-FORMED verdict (checked just above); a missing skills
                # attestation is an AUDIT signal, not a correctness gate. Rather than discard the verdict
                # (and, after a few misses, BLOCK the package over missing METADATA -- a transient reviewer
                # blip permanently blocked AEG-008 this way), keep the verdict but mark it UN-attested so
                # the caller can weight it as a FRACTION of a reviewer. Set attestation_blocks=true to
                # restore the hard gate.
                if getattr(cfg, "attestation_blocks", False):
                    return ("review-fault", {"kind": "skills-attestation",
                            "detail": "reviewer did not confirm skill consultation: " + "; ".join(aerrs[:3])}, aid)
                append_runlog(cfg.runlog_path, f"{utcnow()} | review-warning | wp={wp.id} | "
                              f"reviewer={reviewer.name} | skills-attestation missing (counted as fractional approval): "
                              + "; ".join(aerrs[:2]))
                _attested = False
        pr = getattr(verdict, "proposed_resolution", "") or ""
        if verdict.approved:
            return ("approved", {"attested": _attested, **({"proposed_resolution": pr} if pr else {})}, aid)
        return ("rework", {"reason": verdict.reason or "review-finding", "artifact_ptr": verdict.artifact_ptr,
                           "clause_ptr": verdict.clause_ptr, "notes": verdict.notes,
                           "proposed_resolution": pr}, aid)

    def _review_package(self, wp, impl, vresult, checkout, impl_turn, exclude=(), defer_rework=False,
                        verify_decision=None):
        """Select a reviewer, run one review, and record the outcome. Returns (result, reviewer_name,
        finding). With defer_rework=True a rework is NOT recorded (the caller decides -- e.g. to run a
        consensus deliberation first); the finding is returned so it can be acted on."""
        cfg = self.cfg
        reviewer_name, mode = review.select_reviewer(cfg, impl.name, self._weight_of, exclude=exclude,
                                                     choose=self._choose_reviewer,
                                                     hard_independence=not self._global_ratio)
        if reviewer_name is None:
            self._record_meta(wp.id, review_mode=mode)
            return (self._block_package(wp, "review-blocked",
                                        f"{review.BLOCKED_NO_INDEPENDENT}", as_block=True), None, None)
        reviewer = cfg.agent(reviewer_name)
        self._review_counts[reviewer_name] = self._review_counts.get(reviewer_name, 0) + 1  # D'Hondt
        if not exclude:   # the package headline review_mode reflects the FIRST (independent) review
            self._record_meta(wp.id, review_mode=mode)
        status, finding, aid = self._conduct_review(wp, reviewer, mode, impl, vresult, checkout, impl_turn + 1,
                                                    verify_decision=verify_decision)
        if status == "review-fault":
            return (self._on_review_fault(wp, reviewer, (finding or {}).get("kind"),
                                          (finding or {}).get("detail")), reviewer_name, None)
        if status == "approved":
            append_event(cfg.ledgers_dir, wp.id, LedgerEvent(
                kind="review", turn_seq=impl_turn + 1, role=ROLE_REVIEWER, agent_id=aid,
                vendor=reviewer.vendor, next_status="awaiting-review", review_verdict="approved",
                reason=f"review_mode:{mode}"))
            return ("approved", reviewer_name, finding)   # finding carries {"attested": bool} for weighting
        # rework
        if defer_rework:
            return ("rework", reviewer_name, finding)
        self._commit_rework(wp, reviewer_name, finding, f"review rework ({mode}): {(finding.get('notes') or '')[:2000]}")
        return ("rework", reviewer_name, finding)

    def _commit_rework(self, wp, reviewer_name, finding, detail):
        """Record a (deferred) review rework: status -> in-rework, the finding carried to the implementer."""
        reviewer = self.cfg.agent(reviewer_name) if reviewer_name else None
        f = finding or {}
        self._rework(wp, reviewer, f.get("reason") or "review-finding",
                     artifact_ptr=f.get("artifact_ptr"), clause_ptr=f.get("clause_ptr"), detail=detail,
                     role=ROLE_REVIEWER, review_verdict="rework",
                     agent_id=(reviewer.name if reviewer else None),
                     vendor=(reviewer.vendor if reviewer else None))

    def _tally_consensus(self, votes):
        """From one deliberation round's votes -> (consensus, resolution_text). Reviewers CONVERGE either
        by a unanimous verdict OR by stating the SAME proposed_resolution (a synthesis) even with mixed
        verdicts -- so an apparently contradictory spec can still be resolved by an agreed concrete fix."""
        decided = [v for v in votes if v["verdict"] in ("approved", "rework")]
        proposals = [str(v.get("proposed_resolution", "")).strip() for v in votes
                     if str(v.get("proposed_resolution", "")).strip()]
        agreed = ""
        if proposals:
            from collections import Counter
            cnts = Counter(p.lower() for p in proposals)
            top, c = cnts.most_common(1)[0]
            if c >= 2 or len(cnts) == 1:   # >=2 reviewers state it, or everyone who proposed agrees
                agreed = next(p for p in proposals if p.lower() == top)
        if decided and all(v["verdict"] == "approved" for v in decided):
            return "accept", ""
        if agreed:
            return "change", agreed
        if decided and all(v["verdict"] == "rework" for v in decided):
            res = next((v.get("proposed_resolution") or v.get("notes") for v in votes
                        if v["verdict"] == "rework" and (v.get("proposed_resolution") or v.get("notes"))), "")
            return "change", str(res or "")
        return "none", ""

    def _deliberate(self, wp, impl, vresult, checkout, turn_seq, cand_reviews):
        """Consensus deliberation across up to cfg.deliberation_rounds rounds. Each round every reviewer
        re-reviews the SAME candidate shown the LATEST positions/proposals of the others and is urged to
        PROPOSE and converge on a concrete resolution. Stops as soon as a round reaches consensus. Returns
        {consensus,resolution,votes,positions,finding}."""
        cfg = self.cfg
        rounds = max(1, getattr(cfg, "deliberation_rounds", 2))
        reviewers = list(dict.fromkeys(c["reviewer"] for c in cand_reviews if c.get("reviewer")))
        positions = list(cand_reviews)
        append_runlog(cfg.runlog_path, f"{utcnow()} | deliberation | wp={wp.id} | (<= {rounds} rounds) | "
                      + ", ".join(f"{c['reviewer']}={c['verdict']}" for c in cand_reviews))
        offset, votes, consensus, resolution = 0, [], "none", ""
        for r in range(rounds):
            votes = []
            for rn in reviewers:
                reviewer = cfg.agent(rn)
                mode = (review.MODE_CROSS_VENDOR if reviewer.vendor != impl.vendor
                        else (review.MODE_SELF_REVIEW if rn == impl.name else review.MODE_DEGRADED_SAME_VENDOR))
                peers = [p for p in positions if p.get("reviewer") != rn]
                st, finding, aid = self._conduct_review(wp, reviewer, mode, impl, vresult, checkout,
                                                        turn_seq + offset, peer_positions=peers)
                offset += 1
                vote = {"reviewer": rn, "verdict": st, **(finding or {})}
                votes.append(vote)
                append_event(cfg.ledgers_dir, wp.id, LedgerEvent(
                    kind="deliberation", turn_seq=turn_seq + offset, role=ROLE_REVIEWER, agent_id=aid,
                    vendor=reviewer.vendor, next_status="awaiting-review",
                    review_verdict=(st if st in ("approved", "rework") else "review-fault"),
                    reason=(finding or {}).get("reason"), artifact_ptr=(finding or {}).get("artifact_ptr"),
                    clause_ptr=(finding or {}).get("clause_ptr"), notes=(finding or {}).get("notes")))
                positions = [p for p in positions if p.get("reviewer") != rn] + [vote]
            consensus, resolution = self._tally_consensus(votes)
            append_runlog(cfg.runlog_path, f"{utcnow()} | deliberation-round | wp={wp.id} | r{r + 1}/{rounds} | "
                          f"consensus={consensus} | " + ", ".join(f"{v['reviewer']}={v['verdict']}" for v in votes))
            if consensus != "none":
                break
        rwk = next((v for v in votes if v["verdict"] == "rework"), None)
        if not rwk:
            rwk = next((c for c in cand_reviews if c.get("verdict") == "rework"), {})
        return {"consensus": consensus, "resolution": resolution, "votes": votes,
                "positions": cand_reviews, "finding": rwk}

    def _consensus_rationale(self, d):
        bits = [f"{v['reviewer']}: {str(v.get('notes'))[:4000]}" for v in d["votes"] if v.get("notes")]
        return " | ".join(bits) or "(reviewers converged; see ledger deliberation rows)"

    def _resolve_disagreement(self, wp, impl, vresult, checkout, turn_seq, cand_reviews, rework_finding, rework_reviewer):
        """Reviewers disagreed -> DELIBERATE (multi-round, synthesis-seeking). On CONSENSUS, record a
        spec-decision carrying the agreed concrete RESOLUTION and queue an apply turn (implementer applies
        it + a citing source comment). On NO consensus, a CONSERVATIVE rework (tagged 'review-disagreement'
        so ONLY these count toward the last-resort escalation)."""
        d = self._deliberate(wp, impl, vresult, checkout, turn_seq, cand_reviews)
        finding = d["finding"] or rework_finding or {}
        artifact, clause = finding.get("artifact_ptr"), finding.get("clause_ptr")
        if d["consensus"] in ("accept", "change"):
            rationale = self._consensus_rationale(d)
            if d["consensus"] == "accept":
                verdict = "accept the candidate's implementation as correct as-is"
            else:
                res = (d.get("resolution") or finding.get("notes") or finding.get("reason") or "").strip()
                verdict = f"apply the agreed resolution: {res[:8000]}"
            did = self._append_decision(wp, status=f"resolved-by-consensus ({d['consensus']})",
                                        artifact=artifact, clause=clause, positions=d["votes"],
                                        decision_text=f"{verdict}. Rationale: {rationale}")
            decision = {"id": did, "consensus": d["consensus"], "verdict": verdict, "summary": verdict,
                        "rationale": rationale, "artifact": artifact, "clause": clause,
                        "resolution": d.get("resolution", "")}
            self._decision_to_apply[wp.id] = decision
            self.notify.send(f"reviewer consensus ({d['consensus']}) -> decision {did}", wp.id, "progress")
            self._commit_rework(wp, rework_reviewer,
                                {"reason": "decision-apply", "artifact_ptr": artifact, "clause_ptr": clause,
                                 "notes": f"apply consensus decision {did}"},
                                f"reviewer-consensus {d['consensus']} (decision {did}) -- apply + annotate")
            return "rework"
        cons = dict(finding)
        cons["reason"] = "review-disagreement"   # tag: only UNRESOLVED disagreements count toward escalation
        self._commit_rework(wp, rework_reviewer, cons,
                            f"no consensus after {self.cfg.deliberation_rounds} round(s); conservative rework: "
                            f"{(finding.get('notes') or '')[:2000]}")
        return "rework"

    # ------------------------------------------------------------------ #
    # Finalize / rework / block.
    # ------------------------------------------------------------------ #
    def _finalize_package(self, wp, manifest, overlay, impl, vresult) -> None:
        cfg = self.cfg
        publish.publish_increment(cfg, manifest, overlay)
        publish.publish_deletions(cfg, manifest)   # apply declared soft-deletions to the canonical repo
        self._clear_last_increment(wp.id)   # package done -> drop its rework-continuity store
        ledger_rows = self._ledger_rows(wp.id)
        publish.write_status(cfg, wp.id, status="finalized", ledger=ledger_rows)
        append_event(cfg.ledgers_dir, wp.id, LedgerEvent(
            kind="finalize", turn_seq=0, role="runner", agent_id="runner", vendor=None,
            next_status="finalized", validation_summary={"mode": vresult.mode}))
        self._consecutive_failures = 0
        self.notify.send(f"finalized {wp.id}", f"{wp.wp_class}: {wp.title}", "progress")

    def _rework(self, wp, agent, reason, *, artifact_ptr=None, clause_ptr=None, detail="",
                role=ROLE_IMPLEMENTER, review_verdict=None, agent_id=None, vendor=None) -> None:
        """Append a rework row to the ledger + command-center ledger and set status `in-rework`."""
        cfg = self.cfg
        append_event(cfg.ledgers_dir, wp.id, LedgerEvent(
            kind="rework", turn_seq=0, role=role, agent_id=(agent_id or agent.name),
            vendor=(vendor or getattr(agent, "vendor", None)), next_status="in-rework",
            review_verdict=review_verdict, reason=reason, artifact_ptr=artifact_ptr,
            clause_ptr=clause_ptr, notes=detail))
        publish.write_status(cfg, wp.id, status="in-rework", ledger=self._ledger_rows(wp.id))
        append_runlog(cfg.runlog_path,
                      f"{utcnow()} | rework | wp={wp.id} | {reason} | {detail[:160]}")
        self.notify.send(f"rework {wp.id}", f"{reason}: {detail[:80]}", "progress")

    def _on_rework_exhausted(self, wp):
        """Policy for a package that hit max_rework_iters (cfg.on_rework_exhausted). Returns the
        drive result to propagate ('needs-human' / 'ok'), or None to mean 'retry' (fall through to
        another implementer turn). 'halt' (default) blocks the package AND stops the whole run so a
        human can intervene; 'block' marks it blocked and keeps working other ready packages;
        'retry' never blocks and keeps reworking (unbounded -- risks a loop on an unfixable pkg)."""
        cfg = self.cfg
        policy = getattr(cfg, "on_rework_exhausted", "halt")
        detail = f"exceeded {cfg.max_rework_iters} rework iterations"
        if policy == "retry":
            append_runlog(cfg.runlog_path,
                          f"{utcnow()} | rework-exhausted | wp={wp.id} | retry (policy=retry, unbounded)")
            self.notify.send(f"rework budget exceeded; retrying ({wp.id})", detail, "progress")
            return None
        res = self._block_package(wp, FC_VALIDATION_FAIL, detail)
        if policy == "halt":
            append_runlog(cfg.runlog_path,
                          f"{utcnow()} | rework-exhausted | wp={wp.id} | halt (policy=halt)")
            self.notify.send("rework budget exhausted; halting for human intervention", wp.id, "needs-human")
            return "needs-human"
        return res   # 'block': keep going (or needs-human if nothing else is ready)

    def _block_package(self, wp, failure_class, detail, as_block=False) -> str:
        """Set a package `blocked` and decide whether the run can continue. Returns 'ok' (other
        packages may still progress) or 'needs-human' (the run can't make progress)."""
        cfg = self.cfg
        publish.write_status(cfg, wp.id, status="blocked", ledger=self._ledger_rows(wp.id))
        append_event(cfg.ledgers_dir, wp.id, LedgerEvent(
            kind="block", turn_seq=0, role="runner", agent_id="runner", vendor=None,
            next_status="blocked", reason=failure_class, artifact_ptr=None, clause_ptr=None))
        append_runlog(cfg.runlog_path, f"{utcnow()} | block | wp={wp.id} | {failure_class} | {detail}")
        self.notify.send(f"blocked {wp.id}", f"{failure_class}: {detail}", "blocked")
        # If nothing else can progress, escalate.
        command_center = cc.parse(read_text(cfg.command_center_path))
        if not command_center.ready_set(cfg.class_priority) and not command_center.is_complete():
            self.notify.send("run blocked; escalating", wp.id, "needs-human")
            return "needs-human"
        return "ok"

    # ------------------------------------------------------------------ #
    # Turn execution + failure ladder.
    # ------------------------------------------------------------------ #
    def _execute_turn(self, baton: DevBaton, agent, prompt: str, drop: DropBox,
                      done_when_review_has=None, timeout_sec=None) -> Tuple[str, str]:
        cfg = self.cfg
        eff_timeout = timeout_sec or cfg.turn_timeout_sec   # a turn may cap itself shorter (e.g. env-heal)
        baton.phase = PHASE_AWAITING_OUTPUT
        baton.deadline = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                       time.gmtime(time.time() + eff_timeout))
        baton.write(cfg.baton_path)
        self._emit_prompt(agent, baton, prompt)
        driver = get_driver(agent)
        trig = driver.trigger(cfg, agent, baton, prompt, eff_timeout)
        # Quota/credit exhaustion is a pause, not a content failure (the subscription is just rate-limited).
        if trig.detail and any(s in trig.detail.lower() for s in _QUOTA_SIGNS):
            return "quota", trig.detail[:300]
        if trig.timed_out:
            return "timeout", "cli timed out"
        if not trig.launched and isinstance(driver, CliAgentDriver):
            return "missing-tool", trig.detail
        expect_immediate = trig.launched and not trig.timed_out
        baton.phase = PHASE_APPLYING
        baton.write(cfg.baton_path)
        status, detail = self._wait_for_output(drop, expect_immediate,
                                               done_when_review_has=done_when_review_has, timeout_sec=eff_timeout)
        # On a silent failure (no .done), attach the CLI's own captured output so the run log shows
        # WHY (e.g. a sandbox "Access denied" on an unreachable drop-box) rather than a bare status.
        if status in ("timeout", "no_output", "stalled"):
            tail = self._cli_tail(drop)
            if tail:
                detail = (detail + " || " + tail) if detail else tail
        return status, detail

    def _wait_for_output(self, drop: DropBox, expect_immediate: bool,
                         done_when_review_has=None, timeout_sec=None) -> Tuple[str, str]:
        cfg = self.cfg
        eff_timeout = timeout_sec or cfg.turn_timeout_sec
        start = time.time()
        saw_started = False
        max_wait = min(30, eff_timeout) if expect_immediate else eff_timeout
        while True:
            if drop.find_error():
                return "error", drop.read_error()
            done = drop.find_done()
            if done:
                return "done", done
            # A judgement-only turn (e.g. spec-feasibility) signals completion by WRITING review.json,
            # not by emitting the implementer's .done/hash-marker. When the caller opts in, a present,
            # well-formed verdict file counts as clean completion -- otherwise we wait out the window
            # and mislabel a finished turn as 'timeout'.
            if done_when_review_has:
                rev = drop.read_review()
                if isinstance(rev, dict) and done_when_review_has in rev:
                    return "done", "review.json"
            if drop.read_started():
                saw_started = True
            elapsed = time.time() - start
            if not expect_immediate:
                if not saw_started and elapsed > cfg.started_grace_sec:
                    return "no_output", ""
                if saw_started:
                    hb = drop.heartbeat_age_sec()
                    if hb is not None and hb > cfg.heartbeat_stall_sec:
                        return "stalled", ""
            if elapsed > max_wait:
                return "timeout", ""
            time.sleep(min(cfg.poll_interval_sec, 2 if expect_immediate else cfg.poll_interval_sec))

    def _on_turn_failure(self, wp, agent, role, status, detail) -> str:
        """Failure ladder for a turn that produced no usable output: quota -> pause;
        else retry/handoff are realized by simply re-entering the loop (the package returns to a
        ready state), bounded by the consecutive-failure deadlock guard."""
        cfg = self.cfg
        fc = {"timeout": FC_AGENT_TIMEOUT, "stalled": FC_AGENT_STALL, "no_output": FC_AGENT_STALL,
              "missing-tool": FC_MISSING_TOOL, "error": FC_CONTENT_REJECT,
              "quota": FC_QUOTA_PAUSE}.get(status, FC_AGENT_STALL)
        append_runlog(cfg.runlog_path,
                      f"{utcnow()} | turn-fail | wp={wp.id} | role={role} | {fc} | {str(detail)[:160]}")

        if fc == FC_QUOTA_PAUSE:
            # Record vendor/excerpt/package + pause_until; does NOT increment rework.
            self._pause(agent, wp, detail)
            return "ok"

        # A scope-citing content-reject is a SCOPE-CONTENTION signal, not an agent failure: the
        # implementer is refusing because its fix needs an out-of-scope path (it errored instead of
        # producing a manifest the scope guard would reject). Route it to the scope resolver, which can
        # auto-grant the path a prior scope-rejection already named -- so the fix lands whether the agent
        # ATTEMPTS the out-of-scope write or REFUSES citing scope. A grant clears the streak and retries,
        # rather than feeding the consecutive-failure deadlock guard.
        if (fc == FC_CONTENT_REJECT and role == ROLE_IMPLEMENTER and _is_scope_clause(detail)
                and self._try_scope_resolution(wp, relaxed=True)):
            self._consecutive_failures = 0
            publish.write_status(cfg, wp.id, status="not-started")   # retry now that scope is widened
            return "ok"

        self._consecutive_failures += 1
        # Put the package back to a ready state for retry/handoff; the scheduler may pick the other
        # vendor next time (handoff) since usage shifts.
        publish.write_status(cfg, wp.id, status="not-started" if role == ROLE_IMPLEMENTER else "in-rework")
        limit = max(1, cfg.consecutive_failure_factor) * len(cfg.agents)
        if self._consecutive_failures >= limit:
            self.notify.send("deadlock / repeated turn failures", f"{wp.id}: {fc}", "needs-human")
            return "needs-human"
        self.notify.send(f"turn failure ({fc}); retry/handoff", wp.id, "progress")
        return "ok"

    def _pause(self, agent, wp, detail) -> None:
        cfg = self.cfg
        until = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 1800))
        append_event(cfg.ledgers_dir, wp.id, LedgerEvent(
            kind="quota-pause", turn_seq=0, role="runner", agent_id=agent.name, vendor=agent.vendor,
            next_status=wp.status, reason=FC_QUOTA_PAUSE, artifact_ptr=str(detail)[:200],
            clause_ptr=f"pause_until={until}"))
        # Reset the package to a ready state so it is retried after the pause window.
        publish.write_status(cfg, wp.id, status="not-started")
        self.notify.send(f"quota-pause ({agent.vendor})", f"{wp.id}; pause_until={until}", "progress")
        time.sleep(min(cfg.poll_interval_sec, 2))   # bounded pause in-process (v1)

    def _on_review_fault(self, wp, reviewer, kind, detail) -> str:
        """A reviewer turn that yielded NO trusted verdict (turn crash/timeout/stall/missing-tool, a
        missing/garbled review.json, or a skills-attestation miss). The validated candidate is
        unaffected, so this is NOT a rework and the implementer is NOT re-run: the package stays
        awaiting-review and the review loop re-reviews it (handoff) within a bounded budget; quota is
        paused. Records a 'review-fault' ledger row + run-log line and returns 'review-fault'."""
        cfg = self.cfg
        fc = {"timeout": FC_AGENT_TIMEOUT, "stalled": FC_AGENT_STALL, "no_output": FC_AGENT_STALL,
              "missing-tool": FC_MISSING_TOOL, "error": FC_CONTENT_REJECT,
              "quota": FC_QUOTA_PAUSE}.get(kind, kind)
        append_event(cfg.ledgers_dir, wp.id, LedgerEvent(
            kind="review-fault", turn_seq=0, role=ROLE_REVIEWER, agent_id=reviewer.name,
            vendor=reviewer.vendor, next_status="awaiting-review", reason=fc,
            artifact_ptr=str(detail)[:200], clause_ptr=None))
        append_runlog(cfg.runlog_path,
                      f"{utcnow()} | review-fault | wp={wp.id} | reviewer={reviewer.name} | {fc} | {str(detail)[:140]}")
        if fc == FC_QUOTA_PAUSE:
            self._pause_review(reviewer, wp, detail)
        else:
            self.notify.send(f"review fault ({fc}); re-review {wp.id}", str(detail)[:80], "progress")
        return "review-fault"

    def _pause_review(self, reviewer, wp, detail) -> None:
        """Quota/credit pause during a REVIEW turn: record it but keep the package awaiting-review (NOT
        reset to not-started), so the candidate is re-reviewed and never re-implemented."""
        cfg = self.cfg
        until = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 1800))
        append_event(cfg.ledgers_dir, wp.id, LedgerEvent(
            kind="quota-pause", turn_seq=0, role=ROLE_REVIEWER, agent_id=reviewer.name,
            vendor=reviewer.vendor, next_status="awaiting-review", reason=FC_QUOTA_PAUSE,
            artifact_ptr=str(detail)[:200], clause_ptr=f"pause_until={until}"))
        self.notify.send(f"quota-pause ({reviewer.vendor}) on review", f"{wp.id}; pause_until={until}", "progress")
        time.sleep(min(cfg.poll_interval_sec, 2))

    def _handle_deadlock(self, command_center) -> str:
        blocked = [p.id for p in command_center.non_superseded() if p.status == "blocked"]
        self.notify.send("no ready packages and backlog incomplete",
                         f"blocked={blocked}", "needs-human")
        return "needs-human"

    # ------------------------------------------------------------------ #
    # Completion + terminal gate.
    # ------------------------------------------------------------------ #
    def _complete_run(self, command_center) -> str:
        cfg = self.cfg
        gate = self._terminal_gate(command_center)
        infra_degraded = self.infra_spec is None    # 'full' iff a descriptor (infra-adapter.json) resolved
        degraded_review_used = any(m.get("review_mode") == review.MODE_DEGRADED_SAME_VENDOR
                                   for m in self._package_meta.values())
        mode = "full"
        if infra_degraded:
            mode = "infra-degraded"
        elif degraded_review_used:
            mode = "degraded-review"
        if not gate.get("ok", True):
            self.notify.send("terminal integration gate FAILED", gate.get("result", ""), "needs-human")
            publish.write_completion_artifacts(
                cfg, command_center, mode=mode, infra_degraded=infra_degraded,
                degraded_review_used=degraded_review_used, terminal_gate=gate,
                package_meta=self._package_meta, upstream_escalations=self._escalations())
            return "needs-human"

        impl_manifest = publish.write_completion_artifacts(
            cfg, command_center, mode=mode, infra_degraded=infra_degraded,
            degraded_review_used=degraded_review_used, terminal_gate=gate,
            package_meta=self._package_meta, upstream_escalations=self._escalations())
        finalized, total = command_center.counts()
        try:
            os.remove(cfg.baton_path)
        except OSError:
            pass
        self.notify.send(
            "RUN COMPLETE",
            f"{finalized}/{total} packages finalized; mode={mode}; "
            f"terminal gate={gate.get('result')}; "
            f"infra_degraded={infra_degraded}; degraded_review={degraded_review_used}",
            "complete")
        return "complete"

    def _terminal_gate(self, command_center) -> dict:
        """Resolve the terminal integration gate: an explicit terminal package that finalized, else a
        runner-synthesized full-harness final gate over the complete repo."""
        cfg = self.cfg
        explicit = command_center.terminal_gates()
        cand = explicit[0] if explicit else self._detect_conventional_terminal(command_center)
        if cand is not None and cand.status == "finalized":
            return {"id": cand.id, "result": "explicit-terminal-pass", "ok": True}
        # Synthesized full-harness final gate.
        checkout = worktree.snapshot_tree(cfg.implementation_root,
                                          os.path.join(cfg.runner_root, "work", "final-gate"))
        if self.infra_spec is not None:
            vr = infra.run_harness(self.infra_spec, checkout, cfg.turn_timeout_sec)
            worktree.cleanup(checkout)
            return {"id": None, "result": "synthesized-harness-" + ("pass" if vr.ok else "fail"),
                    "ok": vr.ok, "summary": vr.summary}
        # Infra-degraded (no resolved descriptor): synthesized gate is repo-shape over every declared artifact.
        missing = []
        for p in command_center.non_superseded():
            for a in p.artifact_paths():
                if not os.path.exists(os.path.join(checkout, *a.split("/"))):
                    missing.append(a)
        worktree.cleanup(checkout)
        return {"id": None, "result": "synthesized-degraded-" + ("pass" if not missing else "fail"),
                "ok": not missing, "missing": missing[:10]}

    def _detect_conventional_terminal(self, command_center):
        """A non-superseded package whose dependency closure covers every other non-superseded
        package is the conventional 'everything builds and passes' terminal gate."""
        others = {p.id for p in command_center.non_superseded()}
        best = None
        for p in command_center.non_superseded():
            cl = command_center.closure(p.id)
            if (others - {p.id}).issubset(cl):
                if best is None or len(cl) > len(command_center.closure(best.id)):
                    best = p
        return best

    # ------------------------------------------------------------------ #
    # Small helpers.
    # ------------------------------------------------------------------ #
    def _baton(self, wp, agent, role, drop_path, worktree_path, baseline, *, turn_seq=None,
               rework_iter=0) -> DevBaton:
        cfg = self.cfg
        return DevBaton(
            run_slug=cfg.run_slug, run_id=getattr(self, "_run_id", None) or DevBaton.new_run_id(),
            turn_seq=turn_seq if turn_seq is not None else (self._turns + 1),
            active_agent=agent.name, vendor=agent.vendor, role=role,
            phase=PHASE_AWAITING_OUTPUT, project_root=cfg.project_root,
            canonical_root=cfg.implementation_root, command_center_path=cfg.command_center_path,
            work_package_id=wp.id, work_package_class=wp.wp_class, baseline_rev=baseline,
            drop_box=drop_path, worktree_path=worktree_path, rework_iter=rework_iter)

    def _fresh_drop(self, agent_name) -> DropBox:
        drop = DropBox(self.cfg.drop_box_path(agent_name))
        drop.ensure()
        drop.clear()
        return drop

    def _worktree_drop(self, worktree_path) -> DropBox:
        """The agent's write-scoped drop-box, placed as a subdir of its worktree so a sandboxed CLI
        (codex --sandbox workspace-write: writable roots = [cwd, tmp]) can actually write to it. The
        runner harvests it, archives it, then discards the worktree it lives in."""
        drop = DropBox(os.path.join(worktree_path, DROP_DIRNAME))
        drop.ensure()
        drop.clear()
        return drop

    def _ephemeral(self, path) -> bool:
        """True if `path` is a real per-turn worktree under _runner/work (safe to delete), as opposed
        to the implementation root itself (which the self-test's recovery shortcut points at)."""
        if not path:
            return False
        work = os.path.abspath(os.path.join(self.cfg.runner_root, "work"))
        return os.path.abspath(path).startswith(work + os.sep)

    def _cli_tail(self, drop: DropBox, limit: int = 600) -> str:
        """A tail of the agent CLI's captured stdout/stderr (written by the driver into the drop-box),
        so a silent failure surfaces its real cause in the run log instead of a bare status."""
        out = []
        for name in ("_cli-stdout.txt", "_cli-stderr.txt"):
            p = os.path.join(drop.path, name)
            if os.path.isfile(p):
                try:
                    t = read_text(p).strip()
                except Exception:
                    t = ""
                if t:
                    out.append(f"{name}: {t[-limit:]}")
        return " || ".join(out)

    def _agent_id(self, agent, baton) -> str:
        return f"{agent.name}-{agent.model_hint or 'model'}-t{baton.turn_seq}"

    def _manifest_sha(self, drop) -> Optional[str]:
        from .core import sha256_file
        return sha256_file(drop.manifest_path()) if drop.has_manifest() else None

    def _record_meta(self, wp_id, **kw) -> None:
        self._package_meta.setdefault(wp_id, {}).update({k: v for k, v in kw.items() if v is not None})

    def _ledger_rows(self, wp_id) -> list:
        """Render the command-center review_rework_ledger from the durable ledger's rework/review
        rows (so the backlog mirrors the audit trail)."""
        from .state import read_events
        rows = []
        for ev in read_events(self.cfg.ledgers_dir, wp_id):
            if ev.get("kind") in ("rework", "review", "block") and ev.get("reason"):
                rows.append({k: ev.get(k) for k in ("reason", "review_verdict", "artifact_ptr",
                                                    "clause_ptr", "timestamp") if ev.get(k)})
        return rows

    # ------------------------------------------------------------------ #
    # Rework continuity: a package's last drop is persisted so its next implementer turn starts from
    # it (edit the prior attempt + the recorded finding), instead of a clean baseline.
    # ------------------------------------------------------------------ #
    def _rework_store(self, wp_id) -> str:
        return os.path.join(self.cfg.runner_root, "rework", wp_id.replace("/", "_"))

    def _save_last_increment(self, wp_id, overlay) -> None:
        import shutil
        from .core import atomic_write_bytes
        store = self._rework_store(wp_id)
        shutil.rmtree(store, ignore_errors=True)
        for dest, data in (overlay or {}).items():
            if dest.replace("\\", "/").rstrip().endswith("/"):
                continue   # directory container -- realized by its files, never written as a file
            if _illegal_dest(dest):
                continue   # never makedirs an OS-illegal/placeholder path (belt-and-suspenders, no crash)
            atomic_write_bytes(os.path.join(store, "files", *dest.split("/")), data)

    def _load_last_increment(self, wp_id) -> dict:
        base = os.path.join(self._rework_store(wp_id), "files")
        out: dict = {}
        if os.path.isdir(base):
            for root, _d, files in os.walk(base):
                for fn in files:
                    ap = os.path.join(root, fn)
                    rel = os.path.relpath(ap, base).replace(os.sep, "/")
                    with open(ap, "rb") as fh:
                        out[rel] = fh.read()
        return out

    def _clear_last_increment(self, wp_id) -> None:
        import shutil
        shutil.rmtree(self._rework_store(wp_id), ignore_errors=True)

    def _last_rework_feedback(self, wp_id):
        """The most recent rework row's finding (reason/artifact_ptr/clause_ptr/notes), or None."""
        from .state import read_events
        last = None
        for ev in read_events(self.cfg.ledgers_dir, wp_id):
            if ev.get("kind") == "rework":
                last = ev
        if not last:
            return None
        return {k: last.get(k) for k in ("reason", "artifact_ptr", "clause_ptr", "notes") if last.get(k)}

    def _rework_findings(self, wp_id, limit=15):
        """Every DISTINCT rework finding recorded for this package so far (deduped by content, with a
        repeat count), most-recent-first -- so the implementer sees the FULL set of issues raised across
        the package's history, not only the latest, and won't reintroduce an earlier one while fixing the
        newest. (`_last_rework_feedback` stays single-finding for the spec-debate / auto-resolve callers.)"""
        from .state import read_events
        seen, order = {}, []
        for ev in read_events(self.cfg.ledgers_dir, wp_id):
            if ev.get("kind") != "rework":
                continue
            f = {k: ev.get(k) for k in ("reason", "artifact_ptr", "clause_ptr", "notes") if ev.get(k)}
            if not f:
                continue
            key = (f.get("reason"), f.get("artifact_ptr"), f.get("clause_ptr"), f.get("notes"))
            if key in seen:
                seen[key]["count"] += 1
            else:
                seen[key] = {**f, "count": 1}
                order.append(key)
        out = [seen[k] for k in order]
        out.reverse()
        return out[:limit]

    @staticmethod
    def _finding_key(ev) -> str:
        """A stable key for a rework finding: the artifact FILE (line numbers / spec refs stripped),
        else the clause, else the reason -- so the SAME contested point groups together even as the
        reviewer cites slightly different line ranges each round."""
        import re
        for fld in ("artifact_ptr", "clause_ptr"):
            v = (ev.get(fld) or "").strip()
            if v:
                return re.split(r"[:;(]", v, 1)[0].strip() or v
        return ev.get("reason") or "unspecified"

    def _oscillation(self, wp_id):
        """Review non-convergence signal. Counts UNRESOLVED review disagreements -- conservative reworks
        that a consensus deliberation could NOT synthesize (reason 'review-disagreement'). A resolved
        disagreement (consensus) or an ordinary single-reviewer rework does NOT count. Returns a detail
        string once they reach cfg.oscillation_limit, else None. 0 disables."""
        from .state import read_events
        limit = getattr(self.cfg, "oscillation_limit", 0) or 0
        if limit <= 0:
            return None
        n = sum(1 for ev in read_events(self.cfg.ledgers_dir, wp_id)
                if ev.get("kind") == "rework" and ev.get("reason") == "review-disagreement")
        if n >= limit:
            return (f"{n} unresolved review disagreements (>= {limit}); reviewer deliberation could not "
                    f"reach consensus -- terminal auto-resolve will adopt a deterministic review resolution")
        return None

    # ------------------------------------------------------------------ #
    # Traceable spec-decisions log (appendable) -- every contested-spec issue, resolved by reviewer
    # consensus or by the self-resolving ladder, is recorded here AND cited by a comment in the source file.
    # ------------------------------------------------------------------ #
    def _decisions_path(self):
        return os.path.join(self.cfg.implementation_root, "spec-decisions.md")

    def _next_decision_id(self):
        import re
        p = self._decisions_path()
        n = len(re.findall(r"(?m)^## DEC-", open(p, encoding="utf-8").read())) if os.path.isfile(p) else 0
        return f"DEC-{n + 1:04d}"

    # ------------------------------------------------------------------ #
    # SCOPE dimension of the self-resolving ladder: when a package is recurrently stuck because its fix
    # needs a path OUTSIDE its writable lane, resolve it from the BACKLOG GRAPH -- grant the path when it
    # is unowned or owned by an already-finalized package; refuse when a still-unfinalized package owns it
    # (that owner must make the edit; granting would break isolation). Generic: keys only off the scope
    # guard's own rejection + artifact ownership, never project-specific names.
    # ------------------------------------------------------------------ #
    def _scope_grants_path(self) -> str:
        return os.path.join(self.cfg.runner_root, "scope_grants.json")

    def _load_scope_grants(self) -> dict:
        import json
        p = self._scope_grants_path()
        if os.path.isfile(p):
            try:
                d = json.load(open(p, encoding="utf-8"))
                if isinstance(d, dict):
                    return {str(k): list(v) for k, v in d.items()}
            except Exception:
                pass
        return {}

    def _save_scope_grants(self) -> None:
        from .core import atomic_write_json
        os.makedirs(self.cfg.runner_root, exist_ok=True)
        atomic_write_json(self._scope_grants_path(), self._scope_grants)

    def _grant_scope(self, wp_id: str, rel: str) -> None:
        self._scope_grants.setdefault(wp_id, [])
        if rel not in self._scope_grants[wp_id]:
            self._scope_grants[wp_id].append(rel)
        self._save_scope_grants()
        self.guard.grants = self._scope_grants        # the live guard honors the new grant immediately

    def _count_scope_reworks(self, wp_id: str) -> int:
        from .state import read_events
        return sum(1 for ev in read_events(self.cfg.ledgers_dir, wp_id)
                   if ev.get("kind") == "rework" and _is_scope_clause(ev.get("clause_ptr")))

    def _try_scope_resolution(self, wp, relaxed=False) -> bool:
        """If `wp` is recurrently stuck on a SCOPE-allowlist rejection, resolve it generically: grant the
        rejected path when it is unowned or owned by an already-finalized package (an additive cross-file
        edit); refuse when a still-unfinalized package owns it. Returns True when a grant was made (so the
        caller skips the spec-debate this round and lets the next implement turn write the path).

        relaxed=True is used when the implementer REFUSES with a scope-citing content-reject instead of
        attempting the out-of-scope write: the refusal is itself the recurrence signal, so a single prior
        scope-rejection (which already named the path) is enough to grant."""
        cfg = self.cfg
        fb = self._last_rework_feedback(wp.id) or {}
        if not _is_scope_clause(fb.get("clause_ptr")):
            return False
        rel = _first_path(fb.get("artifact_ptr"))
        if not rel or rel in (self._scope_grants.get(wp.id) or []):
            return False
        if self._count_scope_reworks(wp.id) < (1 if relaxed else getattr(cfg, "scope_grant_after", 2)):
            return False                              # require recurrence -- not a one-off out-of-scope slip
        owner = self._read_cc().owner_of(rel)
        if owner is not None and owner.id != wp.id and owner.status != "finalized":
            append_runlog(cfg.runlog_path, f"{utcnow()} | scope-contention | wp={wp.id} | {rel} | "
                          f"owned by unfinalized {owner.id} -> not granted (route to owner)")
            return False
        owner_tag = "unowned" if owner is None else ("self" if owner.id == wp.id else f"finalized:{owner.id}")
        self._grant_scope(wp.id, rel)
        did = self._append_decision(
            wp, status="resolved-by-constraint (scope-grant)", artifact=rel,
            clause=fb.get("clause_ptr") or "scope allowlist",
            positions=[{"reviewer": "runner", "verdict": "scope-grant"}],
            decision_text=(f"GRANT scope: '{rel}' is required to satisfy this package's acceptance and is "
                           f"{owner_tag}; added to {wp.id}'s writable lane as an additive edit (scope dimension "
                           f"of the self-resolving ladder). A finalized owner is re-checked by the terminal gate."))
        append_runlog(cfg.runlog_path, f"{utcnow()} | scope-grant | wp={wp.id} | +{rel} | {owner_tag} | {did}")
        self.notify.send(f"scope-grant {did} (apply next turn)", f"{wp.id}: +{rel} ({owner_tag})", "progress")
        return True

    def _append_decision(self, wp, *, status, artifact, clause, positions, decision_text):
        """Append one entry to spec-decisions.md (created on first use). Returns the decision id."""
        p = self._decisions_path()
        if not os.path.isfile(p):
            with open(p, "w", encoding="utf-8") as fh:
                fh.write("# Spec Decisions Log\n\nAppendable, traceable record of contested-spec issues -- "
                         "each resolved by reviewer consensus, scope grant, environment deferral, or "
                         "self-resolving auto-resolve. The source files cite these decision IDs in comments.\n")
        did = self._next_decision_id()
        out = [f"\n## {did} -- {wp.id} -- {utcnow()}",
               f"- artifact: {artifact or '?'}",
               f"- clause: {clause or '?'}",
               f"- status: {status}",
               "- positions:"]
        for pos in (positions or []):
            line = f"    - {pos.get('reviewer', '?')}: {pos.get('verdict', '?')}"
            if pos.get("verdict") == "rework":
                line += f" -- {str(pos.get('notes') or pos.get('reason') or '')[:4000]}"
            out.append(line)
        out.append(f"- decision: {decision_text}")
        out.append("")
        with open(p, "a", encoding="utf-8") as fh:
            fh.write("\n".join(out) + "\n")
        append_runlog(self.cfg.runlog_path, f"{utcnow()} | spec-decision | wp={wp.id} | {did} | {status}")
        return did

    # ------------------------------------------------------------------ #
    # Command-center self-heal: independently repair a backlog whose declared class diverges from where
    # its artifacts live, using ONLY this runner's inputs (the infra-derived class map). The upper caller
    # (e.g. the meta-supervisor) never needs to know: the run just proceeds.
    # ------------------------------------------------------------------ #
    def _plan_class_relabels(self, command_center, errs) -> dict:
        """Propose {wp_id: new_class} for each class/location divergence the runner can resolve
        UNAMBIGUOUSLY: a package whose recognized path-artifacts ALL map to a single class Y (per the
        infra-derived class map) that differs from its declared class. Ambiguous (mixed-class) packages
        are left to escalate (a future agent repair rung / human)."""
        flagged = set()
        for e in errs:
            m = re.match(r"\[([^\]]+)\] class \S+ but artifact .* is a \S+ location", e)
            if m:
                flagged.add(m.group(1))
        out = {}
        by_id = {p.id: p for p in command_center.packages}
        for wp_id in flagged:
            p = by_id.get(wp_id)
            if not p:
                continue
            classes = {c for c in (self.guard.class_of_path(path) for path in p.artifact_paths()) if c}
            if len(classes) == 1:
                only = next(iter(classes))
                if only != p.wp_class:
                    out[wp_id] = only
        return out

    def _self_heal_command_center(self, command_center, errs):
        """Repair command-center class/location divergences using ONLY this runner's inputs (the
        infra-derived class map). For each unambiguous divergence it RELABELS the package's class to match
        where its artifacts live, records a divergence spec-decision (DEC), persists the corrected backlog
        in place (original preserved as command-center.orig.md by the rolling backup) and also emits it as
        _runner/command-center.repaired.md, then re-validates. Bounded; returns (command_center,
        remaining_errors). Semantic nuance a relabel can't capture is caught later by the per-package
        review / spec-feasibility ladder."""
        cfg = self.cfg
        from .core import atomic_write_text
        for _ in range(max(1, getattr(cfg, "cc_repair_attempts", 2))):
            relabels = self._plan_class_relabels(command_center, errs)
            if not relabels:
                break
            by_id = {p.id: p for p in command_center.packages}
            for wp_id, new_cls in relabels.items():
                p = by_id.get(wp_id)
                if not p:
                    continue
                self._append_decision(
                    p, status="resolved-by-constraint (class-divergence)",
                    artifact=", ".join(p.artifact_paths()) or "?",
                    clause="class/location consistency",
                    positions=[{"reviewer": "runner", "verdict": "auto-repair"}],
                    decision_text=(f"RELABEL class {p.wp_class} -> {new_cls}: every declared path-artifact "
                                   f"of {wp_id} maps to the '{new_cls}' location per the infra adapter, so "
                                   f"the declared class diverged from where its artifacts live. Corrected "
                                   f"in place (class/location dimension of the self-resolving ladder); the "
                                   f"original backlog is preserved as command-center.orig.md. If a different "
                                   f"deliverable was intended, the per-package review ladder will surface it."))
                append_runlog(cfg.runlog_path,
                              f"{utcnow()} | cc-self-heal | {wp_id} | class {p.wp_class} -> {new_cls}")
            new_text = _relabel_classes_in_cc_text(read_text(cfg.command_center_path), relabels)
            try:
                publish._rolling_backup(cfg)                # keep command-center.orig.md + rolling history
            except Exception:
                pass
            atomic_write_text(cfg.command_center_path, new_text)
            try:                                            # surface the corrected backlog as an artifact
                atomic_write_text(os.path.join(cfg.runner_root, "command-center.repaired.md"), new_text)
            except Exception:
                pass
            command_center = cc.parse(read_text(cfg.command_center_path))
            errs = command_center.validate(class_of_path=self.guard.class_of_path)
            self.notify.send("command center self-healed",
                             f"relabeled {len(relabels)} package class(es); {len(errs)} error(s) remain",
                             "progress")
            if not errs:
                return command_center, []
        return command_center, errs

    # ------------------------------------------------------------------ #
    # Terminal-gate-closure self-heal: a terminal gate must transitively reach every non-superseded leaf.
    # When the runner SYNTHESIZES a package (e.g. a foundation) after the backlog was authored, that new
    # package is an unreachable leaf -- the gate, written earlier, never wired it in. The runner repairs
    # the closure by adding the missing leaves to the gate's depends_on. This is the COMPLEMENT of
    # foundation synthesis (which creates the leaf) and uses only the graph, so it is language-agnostic.
    # ------------------------------------------------------------------ #
    def _plan_gate_closure_repairs(self, command_center) -> dict:
        """Propose {gate_id: [missing_leaf_ids]} for every terminal gate whose dependency closure does
        not reach all non-superseded leaves. Mirrors the validator's own closure check exactly; uses only
        the dependency graph (no class or stack is privileged)."""
        out = {}
        gates = command_center.terminal_gates()
        if not gates:
            return out
        leaves = {p.id for p in command_center.leaf_packages()}
        for g in gates:
            missing = sorted(leaves - (command_center.closure(g.id) | {g.id}))
            if missing:
                out[g.id] = missing
        return out

    def _apply_gate_closure_repairs(self, command_center):
        """Wire every terminal gate to reach the leaves its closure omits (append the missing leaf ids to
        the gate's depends_on), record a DEC per gate, persist the corrected backlog in place (original
        preserved as command-center.orig.md by the rolling backup) and as _runner/command-center.repaired.md,
        and return (re-parsed command_center, changed?). Independent of the caller -- the closure dimension
        of the self-resolving ladder; the complement of foundation synthesis."""
        adds = self._plan_gate_closure_repairs(command_center)
        if not adds:
            return command_center, False
        cfg = self.cfg
        from .core import atomic_write_text
        by_id = {p.id: p for p in command_center.packages}
        for gate_id, deps in adds.items():
            g = by_id.get(gate_id)
            if g is None:
                continue
            self._append_decision(
                g, status="resolved-by-constraint (terminal-gate-closure)",
                artifact="depends_on", clause="terminal gate dependency closure",
                positions=[{"reviewer": "runner", "verdict": "auto-repair"}],
                decision_text=(f"WIRE terminal gate {gate_id}: +depends_on {deps}. These non-superseded "
                               f"leaves were unreachable from the gate's dependency closure -- typically a "
                               f"runner-synthesized package (e.g. a foundation) added after the backlog was "
                               f"authored, so the gate never wired it in. A terminal gate must reach every "
                               f"leaf, so the runner adds the missing edge(s) (closure dimension of the "
                               f"self-resolving ladder; the complement of foundation synthesis). The "
                               f"original backlog is preserved as command-center.orig.md."))
            append_runlog(cfg.runlog_path,
                          f"{utcnow()} | cc-self-heal | {gate_id} | +depends_on {','.join(deps)}")
        new_text = _add_gate_deps_in_cc_text(read_text(cfg.command_center_path), adds)
        try:
            publish._rolling_backup(cfg)                # keep command-center.orig.md + rolling history
        except Exception:
            pass
        atomic_write_text(cfg.command_center_path, new_text)
        try:                                            # surface the corrected backlog as an artifact
            atomic_write_text(os.path.join(cfg.runner_root, "command-center.repaired.md"), new_text)
        except Exception:
            pass
        command_center = cc.parse(read_text(cfg.command_center_path))
        self.notify.send("command center self-healed",
                         f"wired {len(adds)} terminal-gate closure edge-set(s)", "progress")
        return command_center, True

    # ------------------------------------------------------------------ #
    # Missing-foundation self-heal: when the resolved descriptor declares a FOUNDATION (its lowest-
    # priority class) whose concrete roots NO package owns and the seed omits, the project has no BUILD
    # FLOOR and cannot build. The runner synthesizes a foundation package (authored by the implementer
    # like any package -> language-agnostic) and validates it by EXISTENCE (it is scaffold, not a
    # feature). This mirrors the runner-synthesized TERMINAL gate -- the missing BOTTOM of the DAG.
    # Adapter-driven: nothing about any stack is hardcoded.
    # ------------------------------------------------------------------ #
    def _foundation_wp_block(self, synth_id: str, foundation_class: str, roots) -> str:
        arts = "\n".join(f"  - {r}" for r in roots)
        return ("```wp\n"
                f"id: {synth_id}\n"
                f"class: {foundation_class}\n"
                "title: Runner-synthesized project foundation (build floor)\n"
                "status: not-started\n"
                "review_rework_ledger: []\n"
                "depends_on: []\n"
                "artifacts:\n"
                f"{arts}\n"
                "acceptance:\n"
                "  - The declared foundation files exist with minimal, valid, spec-consistent contents so "
                "the project builds/imports under the infra harness -- the build floor the backlog omitted.\n"
                "```")

    def _ensure_foundation_package(self, command_center):
        """Inject a runner-synthesized foundation package if the resolved descriptor declares a foundation
        (lowest-priority class) whose concrete roots no package owns and the seed omits; else a no-op.
        Returns the (re-parsed) command center. Uses ONLY this runner's inputs (the descriptor); no stack
        is hardcoded, so it works for any project the descriptor describes."""
        cfg = self.cfg
        spec = self.infra_spec
        roots_map = getattr(spec, "class_roots", None) if spec is not None else None
        if not roots_map:
            return command_center                       # degraded / no descriptor -> no foundation concept
        classes = list(roots_map.keys())
        cp = cfg.class_priority or {}
        foundation_class = (min(classes, key=lambda c: cp.get(c, 10 ** 9)) if cp else classes[0])
        synth_id = f"{_RUNNER_SYNTH_PREFIX}{foundation_class}"
        if any(getattr(p, "id", None) == synth_id for p in command_center.packages):
            return command_center                       # already synthesized (resume / prior run)
        roots = [str(r).replace("\\", "/").strip("/") for r in (roots_map.get(foundation_class) or [])
                 if "*" not in str(r) and "?" not in str(r)]
        if not roots:
            return command_center                       # the foundation class declares no concrete root
        owned = set()
        for p in command_center.packages:
            for a in p.artifact_paths():
                owned.add(str(a).replace("\\", "/").strip("/"))
        gap = [r for r in roots if r not in owned
               and not os.path.exists(os.path.join(cfg.implementation_root, *r.split("/")))]
        if not gap:
            return command_center                       # the floor is already owned by a package or seeded
        from .core import atomic_write_text
        block = self._foundation_wp_block(synth_id, foundation_class, gap)
        new_text = read_text(cfg.command_center_path).rstrip() + "\n\n" + block + "\n"
        try:
            publish._rolling_backup(cfg)
        except Exception:
            pass
        atomic_write_text(cfg.command_center_path, new_text)
        from types import SimpleNamespace
        did = self._append_decision(
            SimpleNamespace(id=synth_id),
            status="resolved-by-constraint (missing-foundation)",
            artifact=", ".join(gap), clause="build floor / foundation",
            positions=[{"reviewer": "runner", "verdict": "synthesize"}],
            decision_text=(f"SYNTHESIZE foundation {synth_id} (class {foundation_class}): the descriptor "
                           f"declares these foundation roots but NO work package owns them and the harness "
                           f"seed omits them, so the project has no build floor and cannot build. The runner "
                           f"injects a foundation package (authored by the implementer like any package -> "
                           f"language-agnostic; validated by existence as scaffold) -- the mirror of the "
                           f"runner-synthesized terminal gate. Roots: {', '.join(gap)}."))
        append_runlog(cfg.runlog_path, f"{utcnow()} | foundation-synth | {synth_id} | class={foundation_class} "
                                       f"| +{len(gap)} root(s) | {did}")
        self.notify.send("foundation synthesized (build floor)",
                         f"{synth_id}: {len(gap)} file(s) [{', '.join(gap[:4])}]", "progress")
        command_center = cc.parse(read_text(cfg.command_center_path))
        # The new foundation is an orphan leaf; wire it into the terminal gate(s) now so the closure
        # invariant holds immediately and a later reload never trips needs-human (root-cause complement
        # of the load-time _apply_gate_closure_repairs).
        command_center, _ = self._apply_gate_closure_repairs(command_center)
        return command_center

    # ------------------------------------------------------------------ #
    # Environment-aware self-heal: the infra harness can FAIL because the HOST cannot stand up the
    # project (a dependency build/install/toolchain failure), not because the package's code is wrong.
    # The host environment is NOT one of the runner's inputs, so -- unlike the command-center or the
    # foundation -- it cannot be SYNTHESIZED. The runner REPAIRS-or-DEFERS: an opt-in bounded AI
    # env-repair turn first, then a graceful degrade that validates by existence + scope and DEFERS the
    # full integration gate to a capable environment (recorded as a DEC, never a silent false pass).
    # ------------------------------------------------------------------ #
    def _env_fail_signature(self, vresult) -> str:
        for l in getattr(vresult, "lanes", []):
            if l.ok or l.skipped:
                continue
            d = l.detail or ""
            m = re.search(r"(?i)FAILED_COMMAND=([^\n]+)", d)
            if m:
                return "failed step: " + m.group(1).strip()
            for line in d.splitlines():
                ll = line.lower()
                if any(p in ll for p in ("failed to build", "no matching distribution", "compileerror",
                                         "command not found", "no module named", "is not recognized")):
                    return line.strip()[:200]
        return "infra harness could not run"

    def _ensure_env_memo(self) -> set:
        """Return the set of degraded environment-signature keys, seeded ONCE from the persistent
        spec-decisions log so a degrade decision SURVIVES RESTARTS: later packages -- and later runs --
        fast-degrade the same systemic signature without re-confirming it. The decisions log is the durable,
        auditable source of truth (each environment-degraded DEC carries its `[env-key=...]`). Safe to
        persist: the memo is only consulted AFTER an env failure actually recurs, so if the environment is
        later fixed the harness simply passes and a stale key is never used."""
        seen = getattr(self, "_env_degraded_sigs", set())
        if not getattr(self, "_env_memo_seeded", False):
            try:
                p = self._decisions_path()
                if os.path.isfile(p):
                    for k in re.findall(r"\[env-key=([^\]]+)\]", read_text(p)):
                        seen.add(k.strip())
            except Exception:
                pass
            self._env_degraded_sigs = seen
            self._env_memo_seeded = True
        return seen

    def _env_signature_key(self, vresult) -> str:
        """A normalized, package-INDEPENDENT key for an environment failure so the SAME systemic failure
        maps to one key across every package AND every kind of project. Built from the descriptor's own
        failing harness command / failure line (never a package id, checkout path, or stack-specific
        token), with volatile bits -- paths, hashes, versions, line:col -- stripped. Language/ecosystem
        agnostic: it keys on whatever the descriptor's harness actually ran, not on any assumption about
        the project (Python, Rust, Go, a C/C++ build, a game engine's package step -- anything)."""
        s = (self._env_fail_signature(vresult) or "").lower()
        s = re.sub(r"[a-z]:\\[^\s'\"]+|/[^\s'\"]+", " <path> ", s)   # windows + posix paths -> placeholder
        s = re.sub(r"\b[0-9a-f]{7,}\b", "<hash>", s)                 # commit/digest-like hashes
        s = re.sub(r"\b\d+(?:\.\d+)+\b", "<ver>", s)                 # version numbers
        s = re.sub(r":\d+(?::\d+)?\b", "", s)                        # :line[:col]
        s = s.replace("[", "(").replace("]", ")")                    # keep ']' out so the key is a safe [env-key=...] token
        s = re.sub(r"\s+", " ", s).strip()
        return s[:200]

    def _heal_or_degrade_env(self, wp, mani, checkout, scope_ok, vresult, waive):
        """The infra harness failed for an ENVIRONMENT reason. Attempt-first: up to cfg.ai_self_heal_attempts
        AI env-repair shots per signature (default 1; opt-in cfg.ai_self_heal), each kept only if it clears;
        once the shots are exhausted the signature is SPENT and the runner falls back to deterministic degrade
        (no more AI turns -- the guard against an endless AI-heal loop). Floor: after the failure recurs
        (cfg.env_degrade_after; at once for a timeout or a spent signature), DEGRADE to existence + scope
        and record the full gate is DEFERRED. GENERALIZATION (the env memo): once a signature has degraded one package THIS run, a
        later package hitting the SAME signature degrades on first sight -- skipping the wasted AI-repair +
        rework turns, because the environment is confirmed systemic. The memo is seeded from the persistent
        environment-degraded DECs (so it survives restarts) and keyed on a normalized, project-agnostic
        signature, so a fixed environment simply never reaches this method again. Returns the
        ValidationResult the caller should act on."""
        cfg = self.cfg
        sig = self._env_fail_signature(vresult)
        key = self._env_signature_key(vresult)
        detail = next((l.detail for l in vresult.lanes if not l.ok and not l.skipped), "")
        # A TIMEOUT is already far past 'transient', so it degrades on FIRST occurrence -- no second full
        # timeout window spent 'tolerating' it. Detected generically via our synthetic exit 124 / message.
        is_timeout = any((l.exit_code or 0) == 124 or "timed out after" in (l.detail or "").lower()
                         for l in vresult.lanes if not l.ok and not l.skipped)
        # 0) memoized generalization: a prior package already degraded on THIS environment signature this
        #    run -> confirmed systemic + host-unfixable, so skip the (wasted) AI-repair + rework turns and
        #    degrade on first sight. Safe: if the env were fixed, the harness would pass and we would not
        #    be here. Works for any project type -- the key carries no stack assumption.
        seen = self._ensure_env_memo()
        if key and key in seen:
            return self._degrade_env(wp, mani, checkout, scope_ok, waive, sig, key, memoized=True)
        # 1) attempt-first: up to cfg.ai_self_heal_attempts SHOTS of AI env-repair per signature (default 1 =
        #    one shot; opt-in cfg.ai_self_heal; _ai_env_heal protects the package's declared artifacts). A shot
        #    is kept only if it clears the env; a non-clearing shot is counted and -- WHILE shots remain --
        #    the package reworks to retry. Once the shots are EXHAUSTED the signature is spent: no further AI
        #    turns are wasted on it (this run, and once it degrades, future runs via the memo), and the runner
        #    falls back to deterministic degrade. This is the guard against an endless / hours-long AI-heal
        #    loop on a structurally-unfixable environment, keeping the resolution fully human-free. Skipped
        #    for a timeout -- a hang is degrade-on-first and an AI turn cannot unstick it.
        attempts = getattr(self, "_ai_heal_attempts", {})
        max_shots = max(1, getattr(cfg, "ai_self_heal_attempts", 1))
        if getattr(cfg, "ai_self_heal", False) and not is_timeout and attempts.get(key, 0) < max_shots:
            try:
                if self._ai_env_heal(wp, checkout, getattr(self.infra_spec, "command", None), detail):
                    retried = infra.run_harness(self.infra_spec, checkout, self._harness_timeout(), scope_ok)
                    if waive:
                        retried = validate.apply_waivers(retried, waive)
                    append_runlog(cfg.runlog_path, f"{utcnow()} | env-repair | {wp.id} | AI env repair -> "
                                  f"harness {'ok' if retried.ok else 'still failing'}")
                    if retried.ok:
                        self.notify.send("environment repaired", f"{wp.id}: harness runs after AI env repair", "progress")
                        return retried
                    if not validate.is_environment_failure(retried):
                        return retried     # the repair turned it into a genuine test failure -> let it rework
            except Exception as exc:
                append_runlog(cfg.runlog_path, f"{utcnow()} | env-repair error | {wp.id} | {exc}")
            attempts[key] = attempts.get(key, 0) + 1
            self._ai_heal_attempts = attempts
            if attempts[key] < max_shots:              # shots remain -> rework so the next env-fail retries
                append_runlog(cfg.runlog_path, f"{utcnow()} | env-repair | {wp.id} | AI shot "
                              f"{attempts[key]}/{max_shots} did not clear -> rework to retry")
                return vresult
            append_runlog(cfg.runlog_path, f"{utcnow()} | env-repair spent | {wp.id} | {sig[:80]} "
                          f"({max_shots} shot(s) did not clear) -> deterministic degrade")
        # 2) recurrence gate: a timeout, or a signature whose AI-heal shots are spent, degrades promptly
        #    (degrade_after = 1); otherwise tolerate cfg.env_degrade_after env-failures (a possibly-transient
        #    gap) before degrading. This is the useful fallback the moment self-healing is shown not to work.
        spent = getattr(cfg, "ai_self_heal", False) and attempts.get(key, 0) >= max_shots
        cnt = getattr(self, "_env_fail_counts", {})
        cnt[wp.id] = cnt.get(wp.id, 0) + 1
        self._env_fail_counts = cnt
        degrade_after = 1 if (is_timeout or spent) else getattr(cfg, "env_degrade_after", 2)
        if cnt[wp.id] < degrade_after:
            append_runlog(cfg.runlog_path, f"{utcnow()} | env-fail | {wp.id} | {sig[:120]} "
                          f"(rework {cnt[wp.id]}; degrade at {degrade_after})")
            return vresult             # let the normal rework path retry
        # 3) floor: degrade + memoize the signature so later packages generalize on first sight.
        return self._degrade_env(wp, mani, checkout, scope_ok, waive, sig, key, memoized=False)

    def _degrade_env(self, wp, mani, checkout, scope_ok, waive, sig, key, memoized=False):
        """Degrade ONE package to existence + scope (shape_only), mark it environment-degraded, record a
        DEC that DEFERS the full integration gate, and MEMOIZE the signature so later packages with the
        same systemic environment failure degrade on first sight this run. Shared by the recurrence-gate
        floor and the memoized fast path."""
        cfg = self.cfg
        deg = validate.run_fallback_lanes(checkout, wp, mani, scope_ok, cfg.turn_timeout_sec,
                                          waive=waive, shape_only=True)
        try:
            deg.mode = "environment-degraded"
        except Exception:
            pass
        seen = self._ensure_env_memo()
        if key:
            seen.add(key)
        self._env_degraded_sigs = seen
        self._append_decision(
            wp, status="resolved-by-constraint (environment-degraded)",
            artifact=", ".join(wp.artifact_paths()) or "?",
            clause=f"infra harness / environment [env-key={key}]",   # persists the memo key for restart-seeding
            positions=[{"reviewer": "runner", "verdict": "degrade"}],
            decision_text=(
                f"The infra harness could not run in THIS environment ({sig[:300]}) -- a dependency/build/"
                f"toolchain failure, not a test failure, and the host is not a runner input that can be "
                f"synthesized. Validated DEGRADED (declared artifacts present + scope); the full integration "
                f"gate is DEFERRED to a capable environment (e.g. CI). "
                + ("Generalized: this same environment failure already degraded another package this run, so "
                   "it was applied on first sight (the environment is systemic). " if memoized else "")
                + "Set cfg.ai_self_heal to attempt an AI env repair first."))
        append_runlog(cfg.runlog_path, f"{utcnow()} | env-degrade | {wp.id} | "
                      f"{'memoized -> ' if memoized else ''}harness unavailable -> degraded ({sig[:120]})")
        self.notify.send("environment-degraded validation",
                         f"{wp.id}: full integration gate deferred{' (generalized)' if memoized else ''}",
                         "progress")
        return deg

    def _write_decision_marker(self, wt, decision):
        """Drop a copy of the settled decision into the worktree so the implementer (and the mock) can
        embed a citing source comment without parsing the prompt."""
        try:
            from .core import atomic_write_bytes
            text = (f"SPEC-DECISION {decision.get('id')}\nverdict: {decision.get('verdict')}\n"
                    f"artifact: {decision.get('artifact')}\nclause: {decision.get('clause')}\n"
                    f"rationale: {decision.get('rationale')}\n")
            atomic_write_bytes(os.path.join(wt, "SPEC-DECISION.txt"), text.encode("utf-8"))
        except Exception as exc:
            append_runlog(self.cfg.runlog_path, f"{utcnow()} | decision-marker error: {exc}")

    def _oscillation_positions(self, wp_id):
        from .state import read_events
        out = []
        for ev in read_events(self.cfg.ledgers_dir, wp_id):
            if ev.get("kind") == "rework" and ev.get("review_verdict") == "rework":
                out.append({"reviewer": (ev.get("agent_id") or "?").split("-")[0], "verdict": "rework",
                            "reason": ev.get("reason"), "notes": ev.get("notes")})
            elif ev.get("kind") == "review" and ev.get("review_verdict") == "approved":
                out.append({"reviewer": (ev.get("agent_id") or "?").split("-")[0], "verdict": "approved"})
        return out[-6:]

    def _save_validation(self, wp_id, vresult) -> None:
        from .core import atomic_write_json
        atomic_write_json(os.path.join(self.cfg.validation_dir, f"{wp_id}.json"),
                          vresult.to_summary_dict())

    # ------------------------------------------------------------------ #
    # Spec-feasibility debate: when a package is STUCK because the SPEC is unrealistic, agents debate
    # and may record an OVERRIDING spec-decision (any clause). Reuses _append_decision/_decision_to_apply.
    # ------------------------------------------------------------------ #
    def _load_last_validation(self, wp_id) -> dict:
        import json
        p = os.path.join(self.cfg.validation_dir, f"{wp_id}.json")
        try:
            return json.load(open(p, encoding="utf-8"))
        except Exception:
            return {}

    def _last_failure_was_env(self, wp_id) -> bool:
        """Whether the package's most recent failure is ENVIRONMENT-class -- the in-memory flag first, then
        (so the classification SURVIVES RESTARTS, when the in-memory flag is empty) the PERSISTED last
        validation. Lets the spec-feasibility gate recognize an env failure even on the first drive after a
        restart, so an env failure is never mis-routed to the spec-debate just because the process was
        restarted (the env-degrade lane owns it instead)."""
        cached = getattr(self, "_fail_was_env", {})
        if wp_id in cached:
            return bool(cached[wp_id])
        from types import SimpleNamespace
        d = self._load_last_validation(wp_id)
        if not d or d.get("ok", True):
            return False
        vr = SimpleNamespace(ok=False, lanes=[
            SimpleNamespace(ok=l.get("ok", False), skipped=l.get("skipped", False),
                            detail=l.get("detail", ""), exit_code=l.get("exit_code"))
            for l in (d.get("lanes") or [])])
        is_env = validate.is_environment_failure(vr)
        cached[wp_id] = is_env                       # cache so later checks this run are O(1)
        self._fail_was_env = cached
        return is_env

    def _recent_failure_text(self, wp_id) -> str:
        """A verbatim digest of the most recent failure (non-ok validation lanes + last review notes) —
        the evidence the feasibility debate reasons over and the signature scan matches against."""
        parts = []
        for l in (self._load_last_validation(wp_id).get("lanes") or []):
            if not l.get("ok") and not l.get("skipped"):
                parts.append(f"[{l.get('name')}] exit={l.get('exit_code')}: {(l.get('detail') or '')[:12000]}")
        fb = self._last_rework_feedback(wp_id) or {}
        if fb.get("notes"):
            parts.append("review: " + str(fb.get('notes'))[:12000])
        return "\n".join(parts)

    def _failure_is_recurring(self, wp_id) -> bool:
        """True when the last few rework findings share the SAME key — i.e. the package is not making
        progress on the same point (vs. failing for different reasons each turn)."""
        from .state import read_events
        keys = [self._finding_key(ev) for ev in read_events(self.cfg.ledgers_dir, wp_id)
                if ev.get("kind") == "rework"]
        keys = keys[-3:]
        return len(keys) >= 2 and len(set(keys)) == 1

    def _spec_debate_trigger(self, wp):
        """Return a human-readable trigger reason if a spec-feasibility debate should fire for `wp`, else
        None: an infeasibility SIGNATURE in the recent failure fires immediately; otherwise N stuck
        reworks on the same recurring failure. An ENVIRONMENT-class failure NEVER triggers a debate -- it
        is not evidence the spec is unrealistic; the env-degrade lane owns it (repair-or-degrade-and-defer),
        so routing it here (which would mis-attribute a host/build gap to the spec and loop on a decision no
        agent can enact) is suppressed."""
        cfg = self.cfg
        if self._last_failure_was_env(wp.id):       # env-class (in-memory OR persisted) -> never debate
            return None
        text = self._recent_failure_text(wp.id).lower()
        if text and any(s in text for s in _SPEC_INFEASIBLE_SIGNS):
            return "an infeasibility signature appeared in the recurring failure"
        n = latest_rework_iter(cfg.ledgers_dir, wp.id)
        if n >= getattr(cfg, "spec_debate_after_rework", 3) and self._failure_is_recurring(wp.id):
            return f"stuck: {n} reworks on the same recurring failure"
        return None

    def _run_spec_feasibility_debate(self, wp, rung: int = 1):
        """Convene up to two cross-vendor adjudicators to judge whether `wp`'s spec is realistic. At
        rung 1 they may return an advisory (fix the impl) or an override; at rung 2 (a prior decision
        did not resolve it) the prompt FORBIDS another advisory — they must propose an override. Records
        the resulting spec-decision and queues it to apply next implement turn. Returns the decision id
        or None. The caller tracks the per-package escalation stage."""
        cfg = self.cfg
        trigger = ("the prior spec-decision did not resolve the recurring failure — propose an OVERRIDE"
                   if rung >= escalation.RUNG_OVERRIDE
                   else "a stuck package whose recurring failure suggests the spec may be unrealistic")
        failure = self._recent_failure_text(wp.id)
        fb = self._last_rework_feedback(wp.id) or {}
        clause = fb.get("clause_ptr") or "acceptance/lanes"
        artifact = fb.get("artifact_ptr")
        names, seen = [], set()
        for a in cfg.agents:                       # up to 2 adjudicators, prefer distinct vendors
            if a.vendor not in seen:
                names.append(a.name); seen.add(a.vendor)
            if len(names) >= 2:
                break
        if not names:
            nm = self._pick_implementer()
            names = [nm] if nm else []
        append_runlog(cfg.runlog_path, f"{utcnow()} | spec-debate | wp={wp.id} | trigger: {trigger[:160]}")
        self.notify.send("spec-feasibility debate", f"{wp.id}: {trigger[:80]}", "progress")
        verdicts = []
        for nm in names:
            agent = cfg.agent(nm)
            wt = os.path.join(cfg.runner_root, "work", f"{ts_compact()}_specdebate_{nm}")
            os.makedirs(wt, exist_ok=True)
            drop = self._worktree_drop(wt)
            baton = DevBaton(
                run_slug=cfg.run_slug, run_id=DevBaton.new_run_id(), turn_seq=self._turns + 1,
                active_agent=agent.name, vendor=agent.vendor, role="spec-debate",
                phase=PHASE_AWAITING_OUTPUT, project_root=cfg.project_root,
                canonical_root=cfg.implementation_root, command_center_path=cfg.command_center_path,
                work_package_id=wp.id, work_package_class=getattr(wp, "wp_class", None),
                baseline_rev="rr-specdebate", drop_box=drop.path, worktree_path=wt)
            prompt = _build_spec_debate_prompt(wp, failure, clause, trigger, drop.path, rung=rung)
            # A judgement turn completes by writing review.json; tell the turn loop to treat that file
            # as the done-marker so the turn is reported 'done' instead of a false 'timeout' from
            # waiting on a marker this role never emits.
            status, _payload = self._execute_turn(baton, agent, prompt, drop, done_when_review_has="feasible")
            # review.json stays the source of truth for the verdict (and a belt-and-suspenders salvage
            # if a slow/watch-driver turn ever returns non-done).
            doc = drop.read_review()
            self._archive(drop, None, wp.id, "spec-debate", baton.turn_seq)
            try:
                worktree.cleanup(wt)
            except Exception:
                pass
            if isinstance(doc, dict) and "feasible" in doc:
                verdicts.append({"agent": nm, **doc})
                append_runlog(cfg.runlog_path, f"{utcnow()} | spec-debate-vote | wp={wp.id} | {nm} | "
                              f"feasible={doc.get('feasible')} (status={status})")
            else:
                append_runlog(cfg.runlog_path, f"{utcnow()} | spec-debate-vote | wp={wp.id} | {nm} | "
                              f"(no usable verdict; status={status})")

        def _infeasible(v):
            return str(v.get("feasible")).strip().lower() in ("false", "no", "0")
        positions = [{"reviewer": v["agent"], "verdict": ("infeasible" if _infeasible(v) else "feasible")}
                     for v in verdicts]
        infeasible = [v for v in verdicts if _infeasible(v)]
        overrides = [str(v.get("override") or "").strip() for v in infeasible if str(v.get("override") or "").strip()]
        if verdicts and len(infeasible) == len(verdicts) and overrides:   # unanimous infeasible + a concrete override
            override_text = overrides[0]
            did = self._append_decision(wp, status="resolved-by-consensus (spec-override)",
                                        artifact=artifact, clause=clause, positions=positions,
                                        decision_text=override_text)
            self._decision_to_apply[wp.id] = {"id": did, "verdict": "spec-override",
                                              "artifact": artifact, "clause": clause, "rationale": override_text}
            self.notify.send(f"spec-override {did} (apply next turn)", f"{wp.id}: {override_text[:80]}", "progress")
            return did
        # The agents judged the spec SATISFIABLE (or split) but still DIAGNOSED how to get unstuck (e.g.
        # "the spec doesn't pin that version — repin the dependency to an installable release"). Surface
        # that GUIDANCE to the next implementer turn as an ADVISORY spec-decision (recorded + applied with
        # a citing comment; the implementation is still validated AND independently reviewed).
        guidance = next((o for o in overrides if o), "")
        if not guidance:
            rats = sorted((str(v.get("rationale") or "").strip() for v in verdicts), key=len, reverse=True)
            guidance = rats[0] if rats else ""
        if verdicts and guidance:
            did = self._append_decision(wp, status="resolved-by-consensus (spec-advisory)",
                                        artifact=artifact, clause=clause, positions=positions,
                                        decision_text="ADVISORY (spec satisfiable as written): " + guidance)
            self._decision_to_apply[wp.id] = {"id": did, "verdict": "spec-advisory",
                                              "artifact": artifact, "clause": clause, "rationale": guidance}
            self.notify.send(f"spec-advisory {did} (apply next turn)", f"{wp.id}: {guidance[:80]}", "progress")
            return did
        append_runlog(cfg.runlog_path, f"{utcnow()} | spec-debate | wp={wp.id} | no verdict/guidance "
                      f"(votes={[v.get('feasible') for v in verdicts]}); continuing normal rework")
        return None

    # ------------------------------------------------------------------ #
    # Terminal AUTO-RESOLVE (never a human): record a decision the runner can complete itself.
    # ------------------------------------------------------------------ #
    def _failure_sig(self, wp_id) -> str:
        """A stable fingerprint of the package's current blocking failure (used to tell whether a
        recorded decision actually changed the outcome)."""
        return escalation.failure_signature(self._recent_failure_text(wp_id))

    def _failing_lanes(self, wp_id) -> list:
        """Names of the validation lanes that failed last (to waive at the terminal rung)."""
        lanes = [l.get("name") for l in (self._load_last_validation(wp_id).get("lanes") or [])
                 if not l.get("ok") and not l.get("skipped")]
        return lanes or ["build-auto"]

    def _queue_auto_resolve_spec(self, wp):
        """Terminal self-resolution for a stuck VALIDATE: record an `auto-resolve` spec-decision that
        WAIVES the unsatisfiable lane(s) for this package and queue it, so the next implement turn
        validates with those lanes waived and finalizes. Idempotent (no-op if already queued)."""
        if wp.id in self._decision_to_apply:
            return self._decision_to_apply[wp.id].get("id")
        cfg = self.cfg
        fb = self._last_rework_feedback(wp.id) or {}
        lanes = self._failing_lanes(wp.id)
        clause = fb.get("clause_ptr") or "acceptance/lanes"
        txt = ("AUTO-RESOLVE (self-resolved, no human): the advisory and override attempts did not "
               f"satisfy `{clause}`. The runner WAIVES the unsatisfiable validation lane(s) {lanes} for "
               "this package and finalizes; relax the offending constraint to its satisfiable form. "
               "Recorded for later review; the run is never blocked on it.")
        did = self._append_decision(wp, status="resolved-by-consensus (auto-resolve)",
                                    artifact=fb.get("artifact_ptr"), clause=clause,
                                    positions=[{"reviewer": "runner", "verdict": "auto-resolve"}],
                                    decision_text=txt)
        self._decision_to_apply[wp.id] = {"id": did, "verdict": "auto-resolve", "artifact": fb.get("artifact_ptr"),
                                          "clause": clause, "rationale": txt, "waive_lanes": lanes}
        self._spec_stage[wp.id] = escalation.make_stage(escalation.RUNG_AUTO, self._failure_sig(wp.id),
                                                        latest_rework_iter(cfg.ledgers_dir, wp.id), did)
        append_runlog(cfg.runlog_path, f"{utcnow()} | auto-resolve | wp={wp.id} | {did} | waive {lanes}")
        self.notify.send(f"auto-resolve {did}: waive {lanes} + finalize", wp.id, "progress")
        return did

    def _auto_resolve_review(self, wp, osc_detail):
        """Terminal self-resolution for a non-converging REVIEW (was a human block): adopt a
        deterministic resolution (most-common / independent reviewer's proposal, else relax the
        contested clause), record it, and queue it to apply + finalize. Idempotent."""
        if wp.id in self._decision_to_apply:
            return self._decision_to_apply[wp.id].get("id")
        cfg = self.cfg
        positions = self._oscillation_positions(wp.id)
        fb = self._last_rework_feedback(wp.id) or {}
        clause = fb.get("clause_ptr") or "acceptance"
        res = escalation.pick_review_resolution(positions) or (
            f"Relax the contested clause `{clause}` to its satisfiable form and finalize under this decision.")
        txt = ("AUTO-RESOLVE (self-resolved, no human): reviewers did not converge (" + str(osc_detail)[:4000] +
               "). Adopt: " + res)
        did = self._append_decision(wp, status="resolved-by-consensus (auto-resolve)",
                                    artifact=fb.get("artifact_ptr"), clause=clause,
                                    positions=positions or [{"reviewer": "runner", "verdict": "auto-resolve"}],
                                    decision_text=txt)
        self._decision_to_apply[wp.id] = {"id": did, "verdict": "auto-resolve", "artifact": fb.get("artifact_ptr"),
                                          "clause": clause, "rationale": res}
        append_runlog(cfg.runlog_path, f"{utcnow()} | auto-resolve | wp={wp.id} | {did} | review resolution")
        self.notify.send(f"auto-resolve {did}: review resolution + finalize", wp.id, "progress")
        return did

    def _fail_content(self, wp, agent, detail) -> None:
        self._rework(wp, agent, "failed-validation", artifact_ptr="patch_manifest.json",
                     clause_ptr="manifest contract", detail=f"content-reject: {detail}")

    def _escalations(self) -> list:
        cfg = self.cfg
        out = []
        if os.path.isdir(cfg.quarantine_dir) and os.listdir(cfg.quarantine_dir):
            out.append(f"_runner/quarantine/ ({len(os.listdir(cfg.quarantine_dir))} item(s))")
        return out

    def _archive(self, drop, worktree_path, wp_id, role, turn_seq) -> None:
        try:
            publish.archive_turn(self.cfg, drop, worktree_path, wp_id, role, turn_seq)
        except Exception as exc:
            append_runlog(self.cfg.runlog_path, f"{utcnow()} | history | archive error: {exc}")

    def _maybe_periodic(self, command_center, current, last_lane) -> None:
        now = time.time()
        if now - self._last_periodic >= self.cfg.notify_cadence_sec:
            self._last_periodic = now
            fin, tot = command_center.counts()
            mode = "infra-degraded" if not self.cfg.infra_root else "full"
            self.notify.progress(fin, tot, current, last_lane, mode)

    def _emit_prompt(self, agent, baton, prompt) -> None:
        try:
            os.makedirs(baton.drop_box, exist_ok=True)
            with open(os.path.join(baton.drop_box, "_prompt.txt"), "w", encoding="utf-8") as fh:
                fh.write(prompt + "\n")
        except Exception:
            pass
        if not self.cfg.print_prompt:
            return
        width = 96
        bar = "=" * width
        print(bar)
        print(f"PROMPT -> {agent.name} (role={baton.role}, wp={baton.work_package_id})")
        print(bar)
        print(textwrap.fill(prompt, width=width, break_long_words=False, break_on_hyphens=False),
              flush=True)
        print(bar, flush=True)

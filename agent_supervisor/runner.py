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
import shutil
import textwrap
import time
from typing import Optional, Tuple

from . import command_center as cc
from . import manifest as manifest_mod
from . import infra, publish, review, scope, skills, validate, worktree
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


class DevRunner:
    def __init__(self, cfg: DevRunnerConfig, notifier: Optional[Notifier] = None):
        self.cfg = cfg
        self.notify = notifier or Notifier(cfg)
        self.adapter = scope.select_adapter(cfg.infra_root, cfg.infra_subdir)
        self.guard = scope.ScopeGuard(self.adapter)
        self.infra_spec = None              # data-driven infra descriptor (resolved in _prep_infra)
        self._consecutive_failures = 0
        self._decision_to_apply = {}        # wp_id -> a settled reviewer-consensus spec decision to apply next turn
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
            self.notify.send("command center failed validation", f"{len(errs)} error(s)", "needs-human")
            for e in errs[:20]:
                append_runlog(cfg.runlog_path, f"{utcnow()} | backlog-error | {e}")
            return "needs-human"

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
            self.guard = scope.ScopeGuard(self.adapter)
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
        infra_wt = os.path.join(cfg.runner_root, "work", f"infra_{ts_compact()}")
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
        from .state import latest_status
        disagreements = 0
        for p in command_center.packages:
            if p.id == skip_wp:
                continue
            led = latest_status(cfg.ledgers_dir, p.id)
            if led and led != p.status and p.status != "in-progress":
                disagreements += 1
                append_runlog(cfg.runlog_path,
                              f"{utcnow()} | resume | wp={p.id} cc={p.status} ledger={led}; trusting cc")
            if p.status == "in-progress":
                publish.write_status(cfg, p.id, status="in-rework" if led == "in-rework" else "not-started")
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
            # (genuine disagreement / ambiguous spec). Escalate to a human instead of thrashing for
            # hours; the package is blocked so other ready work proceeds.
            osc = self._oscillation(wp.id)
            if osc is not None:
                _fb = self._last_rework_feedback(wp.id) or {}
                self._append_decision(wp, status="escalated-to-human (pending)",
                                      artifact=_fb.get("artifact_ptr"), clause=_fb.get("clause_ptr"),
                                      positions=self._oscillation_positions(wp.id),
                                      decision_text=f"NEEDS HUMAN -- {osc}")
                self.notify.send("reviewer disagreement / non-converging -- needs human",
                                 f"{wp.id}: {osc}", "needs-human")
                return self._block_package(wp, FC_REVIEW_DISAGREEMENT, osc, as_block=True)
            # K-iteration rework bound -> on_rework_exhausted policy.
            if latest_rework_iter(cfg.ledgers_dir, wp.id) >= cfg.max_rework_iters:
                stop = self._on_rework_exhausted(wp)
                if stop is not None:
                    return stop
                # policy 'retry': fall through and run another implementer turn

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

        # Decision application: this candidate applied a reviewer-consensus spec-decision; the
        # deliberation already settled the review, so finalize directly (re-reviewing would only
        # re-litigate the resolved point).
        _pend = self._decision_to_apply.pop(wp.id, None)
        if _pend is not None:
            append_runlog(cfg.runlog_path,
                          f"{utcnow()} | decision-applied | wp={wp.id} | {_pend.get('id')} | finalize via reviewer-consensus")
            self.notify.send(f"spec decision {_pend.get('id')} applied -> finalize", wp.id, "progress")
            self._finalize_package(wp, manifest, overlay, impl, vresult)
            self._archive(drop, None, wp.id, ROLE_IMPLEMENTER, baton.turn_seq)
            worktree.cleanup(wt)
            worktree.cleanup(checkout)
            self._maybe_periodic(command_center=cc.parse(read_text(cfg.command_center_path)),
                                 current=wp.id, last_lane="pass")
            return "ok"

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
        approvals, res, approved_by, faults, t = 0, "approved", [], 0, 0
        cand_reviews, deliberated = [], False
        while approvals < need:
            res, rname, finding = self._review_package(wp, impl, vresult, checkout, baton.turn_seq + t,
                                                       exclude=approved_by, defer_rework=True)
            t += 1
            if res == "approved":
                approvals += 1
                if rname:
                    approved_by.append(rname)
                    cand_reviews.append({"reviewer": rname, "verdict": "approved"})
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
            if cfg.reviewer_consensus and not deliberated and approvals >= 1 and reviewers_n >= 2:
                deliberated = True
                self._resolve_disagreement(wp, impl, vresult, checkout, baton.turn_seq + t,
                                           cand_reviews, finding, rname)
                res = "rework"
                break
            # not a disagreement (no prior approval) or consensus disabled -> a normal rework
            self._commit_rework(wp, rname, finding, f"review rework: {((finding or {}).get('notes') or '')[:120]}")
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

        # Destination scope guard — never overridable, even by a clean validation + approval.
        dests = [f.dest for f in mani.files]
        scope_ok, results = self.guard.check_all(dests, wp)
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
        if self.infra_spec is not None:
            vresult = infra.run_harness(self.infra_spec, checkout, cfg.turn_timeout_sec, scope_ok)
        else:
            # No resolved descriptor -> infra-degraded: GENERIC multi-stack fallback lanes (repo-shape,
            # build-auto by detected build file, package-declared command). Nothing stack-specific is
            # hardcoded; a harness command, when one exists, comes only from the infra descriptor.
            vresult = validate.run_fallback_lanes(checkout, wp, mani, scope_ok, cfg.turn_timeout_sec)
        if not vresult.ok:
            self._save_validation(wp.id, vresult)
            worktree.cleanup(checkout)
            self._rework(wp, impl, "failed-validation",
                         artifact_ptr=(dests[0] if dests else None),
                         clause_ptr="acceptance/lanes",
                         detail=f"validation failed (mode={vresult.mode})")
            return ("rework",)
        return ("validated", mani, overlay, vresult, checkout)

    def _conduct_review(self, wp, reviewer, mode, impl, vresult, checkout, turn_seq, peer_positions=None):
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
                                       peer_positions=peer_positions)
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
        if _sk.available:
            att_req = self._attestation_required(wp, _sk.available)
            aok, aerrs = skills.verify_skill_attestation(
                _sk.workspace, att_req, review_doc.get("skills_consulted"),
                review_doc.get("skills_justification", "") or "")
            if not aok:
                return ("review-fault", {"kind": "skills-attestation",
                        "detail": "reviewer did not confirm skill consultation: " + "; ".join(aerrs[:3])}, aid)
        pr = getattr(verdict, "proposed_resolution", "") or ""
        if verdict.approved:
            return ("approved", ({"proposed_resolution": pr} if pr else None), aid)
        return ("rework", {"reason": verdict.reason or "review-finding", "artifact_ptr": verdict.artifact_ptr,
                           "clause_ptr": verdict.clause_ptr, "notes": verdict.notes,
                           "proposed_resolution": pr}, aid)

    def _review_package(self, wp, impl, vresult, checkout, impl_turn, exclude=(), defer_rework=False):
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
        status, finding, aid = self._conduct_review(wp, reviewer, mode, impl, vresult, checkout, impl_turn + 1)
        if status == "review-fault":
            return (self._on_review_fault(wp, reviewer, (finding or {}).get("kind"),
                                          (finding or {}).get("detail")), reviewer_name, None)
        if status == "approved":
            append_event(cfg.ledgers_dir, wp.id, LedgerEvent(
                kind="review", turn_seq=impl_turn + 1, role=ROLE_REVIEWER, agent_id=aid,
                vendor=reviewer.vendor, next_status="awaiting-review", review_verdict="approved",
                reason=f"review_mode:{mode}"))
            return ("approved", reviewer_name, None)
        # rework
        if defer_rework:
            return ("rework", reviewer_name, finding)
        self._commit_rework(wp, reviewer_name, finding, f"review rework ({mode}): {(finding.get('notes') or '')[:120]}")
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
        bits = [f"{v['reviewer']}: {str(v.get('notes'))[:200]}" for v in d["votes"] if v.get("notes")]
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
                verdict = f"apply the agreed resolution: {res[:300]}"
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
                            f"{(finding.get('notes') or '')[:120]}")
        return "rework"

    # ------------------------------------------------------------------ #
    # Finalize / rework / block.
    # ------------------------------------------------------------------ #
    def _finalize_package(self, wp, manifest, overlay, impl, vresult) -> None:
        cfg = self.cfg
        publish.publish_increment(cfg, manifest, overlay)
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
    def _execute_turn(self, baton: DevBaton, agent, prompt: str, drop: DropBox) -> Tuple[str, str]:
        cfg = self.cfg
        baton.phase = PHASE_AWAITING_OUTPUT
        baton.deadline = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                       time.gmtime(time.time() + cfg.turn_timeout_sec))
        baton.write(cfg.baton_path)
        self._emit_prompt(agent, baton, prompt)
        driver = get_driver(agent)
        trig = driver.trigger(cfg, agent, baton, prompt, cfg.turn_timeout_sec)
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
        status, detail = self._wait_for_output(drop, expect_immediate)
        # On a silent failure (no .done), attach the CLI's own captured output so the run log shows
        # WHY (e.g. a sandbox "Access denied" on an unreachable drop-box) rather than a bare status.
        if status in ("timeout", "no_output", "stalled"):
            tail = self._cli_tail(drop)
            if tail:
                detail = (detail + " || " + tail) if detail else tail
        return status, detail

    def _wait_for_output(self, drop: DropBox, expect_immediate: bool) -> Tuple[str, str]:
        cfg = self.cfg
        start = time.time()
        saw_started = False
        max_wait = min(30, cfg.turn_timeout_sec) if expect_immediate else cfg.turn_timeout_sec
        while True:
            if drop.find_error():
                return "error", drop.read_error()
            done = drop.find_done()
            if done:
                return "done", done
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
        """LAST-RESORT escalation signal. Counts UNRESOLVED review disagreements -- conservative reworks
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
                    f"reach consensus -- escalating a genuinely ambiguous/contradictory spec to a human")
        return None

    # ------------------------------------------------------------------ #
    # Traceable spec-decisions log (appendable) -- every contested-spec issue, resolved by reviewer
    # consensus or escalated to a human, is recorded here AND cited by a comment in the source file.
    # ------------------------------------------------------------------ #
    def _decisions_path(self):
        return os.path.join(self.cfg.implementation_root, "spec-decisions.md")

    def _next_decision_id(self):
        import re
        p = self._decisions_path()
        n = len(re.findall(r"(?m)^## DEC-", open(p, encoding="utf-8").read())) if os.path.isfile(p) else 0
        return f"DEC-{n + 1:04d}"

    def _append_decision(self, wp, *, status, artifact, clause, positions, decision_text):
        """Append one entry to spec-decisions.md (created on first use). Returns the decision id."""
        p = self._decisions_path()
        if not os.path.isfile(p):
            with open(p, "w", encoding="utf-8") as fh:
                fh.write("# Spec Decisions Log\n\nAppendable, traceable record of contested-spec issues -- "
                         "each resolved by reviewer consensus (deliberation) or escalated to a human. The "
                         "source files cite these decision IDs in comments.\n")
        did = self._next_decision_id()
        out = [f"\n## {did} -- {wp.id} -- {utcnow()}",
               f"- artifact: {artifact or '?'}",
               f"- clause: {clause or '?'}",
               f"- status: {status}",
               "- positions:"]
        for pos in (positions or []):
            line = f"    - {pos.get('reviewer', '?')}: {pos.get('verdict', '?')}"
            if pos.get("verdict") == "rework":
                line += f" -- {str(pos.get('notes') or pos.get('reason') or '')[:240]}"
            out.append(line)
        out.append(f"- decision: {decision_text}")
        out.append("")
        with open(p, "a", encoding="utf-8") as fh:
            fh.write("\n".join(out) + "\n")
        append_runlog(self.cfg.runlog_path, f"{utcnow()} | spec-decision | wp={wp.id} | {did} | {status}")
        return did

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

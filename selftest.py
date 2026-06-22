#!/usr/bin/env python3
"""End-to-end self-test of the dev-runner core using mock agents (no real CLIs, no network).

Each scenario lays down a fresh copy of the mini-lib fixture (tests/fixtures/mini-lib) in a temp dir, wires both agents to
tools/mock_agent.py via a runner.config.json, runs DevRunner to completion, and asserts on the
on-disk result. Coverage:

  * happy path + scope-violation, validation-fail, review-rework, content-reject, degraded-review,
    and weighted-turn-ratio (D'Hondt) recovery paths;
  * CRASH RECOVERY — a pre-seeded in-flight implementer increment is reused, not re-launched;
  * COMMAND-CENTER SELF-HEAL — rolling backups + restore after corruption;
  * watch-mode preamble + ratio-by-vendor unit checks;
  * library/feature units — effort_estimation, the infra-adapter schema sanity check, class_priority
    (descriptor/derived), descriptor-driven scope with custom classes, _historical_files/_moved.log
    archiving, cc_history_keep, output-folder prep/resume, and --docs/--infra file-or-folder handling;
  * an optional parse/validate check against a large real-world C++ backlog, if one is present locally.

Every infra-present scenario also exercises the AI-infra-adapter flow (the mock infra analyst reads
the infra docs/tree and generates infra-adapter.json, which the runner then uses); tools/infra_test.py
asserts that flow explicitly.

    python3 selftest.py
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from agent_supervisor import command_center as cc          # noqa: E402
from agent_supervisor import publish                        # noqa: E402
from agent_supervisor.config import load_config             # noqa: E402
from agent_supervisor.notify import Notifier                # noqa: E402
from agent_supervisor.runner import DevRunner               # noqa: E402
from agent_supervisor.state import DevBaton, read_events    # noqa: E402

EXAMPLE = os.path.join(HERE, "tests", "fixtures", "mini-lib")
MOCK = os.path.join(HERE, "tools", "mock_agent.py")

# A valid infra adapter for the mini-lib harness (what the mock analyst generates).
MINI_ADAPTER = {
    "name": "mock-cpp-harness", "harness_subdir": "harness",
    "seed": ["tools/**", "testing/**"],
    "class_roots": {"FUNC": ["include/**"], "TEST": ["testing/tests/**", "examples/**"]},
    "validate": {"command": ["python3", "tools/run_tests.py", "--backend", "auto"], "cwd": ".",
                 "summary_regex": r"SUMMARY\b.*?result=([A-Za-z_]+)", "pass_token": "OK",
                 "summary_json": "testing/build/summary.json"},
}


def _config(tmp: str, *, ratio=None, skills=False, approvals=None, rework_policy=None, max_rework=None, skills_root=None, oscillation=None, delib_rounds=None, spec_feasibility=None) -> str:
    cli = ["python3", MOCK, "--drop", "{drop_box}", "--worktree", "{worktree_path}",
           "--wp", "{wp_id}", "--wp-class", "{wp_class}", "--role", "{role}",
           "--cc", "{command_center_path}", "--id", "{agent_id}", "--turn", "{turn_seq}",
           "--baseline", "rr-mock"]
    cfg = {
        "first_agent": "codex", "default_driver": "cli",
        "infra_command": ["python3", "tools/run_tests.py", "--backend", "auto"],
        "turn_timeout_sec": 60, "started_grace_sec": 5, "heartbeat_stall_sec": 30,
        "poll_interval_sec": 1, "notify_cadence_sec": 100000, "max_rework_iters": 4,
        "allow_degraded_review": False, "print_prompt": False, "skills_enabled": skills,
        "agents": [
            {"name": "codex", "vendor": "openai", "drop_box": ".codex-drop",
             "model_hint": "mockx", "require_hash": True, "role_bias": "implementer",
             "roles": ["implementer", "reviewer"], "cli_command": cli},
            {"name": "claude", "vendor": "anthropic", "drop_box": ".claude-drop",
             "model_hint": "mockc", "require_hash": False, "role_bias": "reviewer",
             "roles": ["implementer", "reviewer"], "cli_command": cli},
        ],
    }
    if ratio is not None:
        cfg["agent_ratio"] = ratio
        cfg["allow_degraded_review"] = True   # harmless unless a vendor is excluded (ratio 0)
    if approvals is not None:
        cfg["required_approvals"] = approvals
    if rework_policy is not None:
        cfg["on_rework_exhausted"] = rework_policy
    if max_rework is not None:
        cfg["max_rework_iters"] = max_rework
    if skills_root is not None:
        cfg["skills_root"] = skills_root
    if oscillation is not None:
        cfg["oscillation_limit"] = oscillation
    if delib_rounds is not None:
        cfg["deliberation_rounds"] = delib_rounds
    if spec_feasibility is not None:
        cfg["spec_feasibility_debate"] = spec_feasibility
    path = os.path.join(tmp, "runner.config.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2)
    return path


def _setup(tmp: str) -> str:
    proj = os.path.join(tmp, "project")
    shutil.copytree(EXAMPLE, proj)
    return proj


def _paths(proj):
    return (os.path.join(proj, "040 - Implementation"),
            os.path.join(proj, "030 - Planning", "00-final-mini-lib-work-packages.md"),
            os.path.join(proj, "010 - Documentation", "011 - prd.md"),
            os.path.join(proj, "020 - Infra"))


def _load(proj, cfgpath):
    impl, cc_path, docs, infra = _paths(proj)
    return load_config(implementation_root=impl, command_center=cc_path, docs=docs,
                       infra=infra, runner_json=cfgpath)


def _parse_cc(cfg):
    return cc.parse(open(cfg.command_center_path, encoding="utf-8-sig").read())


def _persist_adapter(cfg) -> None:
    """Pre-persist the infra adapter under _runner/ (as a prior run's startup inference would)."""
    os.makedirs(cfg.runner_root, exist_ok=True)
    with open(os.path.join(cfg.runner_root, "infra-adapter.json"), "w", encoding="utf-8") as fh:
        json.dump(MINI_ADAPTER, fh, indent=2)


def _ledger_reasons(cfg, wp_id):
    return [ev.get("reason") for ev in read_events(cfg.ledgers_dir, wp_id) if ev.get("kind") == "rework"]


def _implementers(cfg):
    """Map wp_id -> the agent that implemented it (from its first 'validate' ledger event)."""
    out = {}
    for p in _parse_cc(cfg).packages:
        for ev in read_events(cfg.ledgers_dir, p.id):
            if ev.get("kind") == "validate" and ev.get("role") == "implementer":
                out[p.id] = (ev.get("agent_id") or "").split("-")[0]
                break
    return out


def run_scenario(name: str, env: dict, ratio=None, expect_mode="full") -> None:
    print(f"\n=== scenario: {name} ===")
    for k, v in env.items():
        os.environ[k] = v
    tmp = tempfile.mkdtemp(prefix=f"ddr-{name}-")
    os.environ["MOCK_ONESHOT_DIR"] = os.path.join(tmp, "oneshot")
    try:
        proj = _setup(tmp)
        cfg = _load(proj, _config(tmp, ratio=ratio))
        result = DevRunner(cfg, Notifier(cfg)).run(max_turns=200)

        model = _parse_cc(cfg)
        fin, tot = model.counts()
        impl_manifest = os.path.join(cfg.implementation_root, "implementation-manifest.json")

        assert result == "complete", f"expected complete, got {result}"
        assert (fin, tot) == (6, 6), f"expected 6/6 finalized, got {fin}/{tot}"
        assert os.path.isfile(impl_manifest), "implementation-manifest.json missing"
        assert cfg.implementation_root.endswith("040 - Implementation"), "impl folder not used as-is"
        # every infra-present run generates + uses the AI infra adapter
        assert os.path.isfile(os.path.join(cfg.runner_root, "infra-adapter.json")), "no infra adapter"
        m = json.load(open(impl_manifest, encoding="utf-8"))
        assert m["terminal_gate"]["result"] == "explicit-terminal-pass", m["terminal_gate"]
        assert m["mode"] == expect_mode, f"expected mode {expect_mode}, got {m['mode']}"
        for rel in ("include/mini/core.hpp", "testing/tests/test_api.cpp"):
            assert os.path.isfile(os.path.join(cfg.implementation_root, *rel.split("/"))), \
                f"published file missing: {rel}"

        if name == "scope_violation":
            assert os.path.isdir(cfg.quarantine_dir) and os.listdir(cfg.quarantine_dir), "no quarantine"
            assert "spec-gap" in _ledger_reasons(cfg, "MINI-0010-FUNC"), "expected spec-gap rework"
        if name == "validation_fail":
            assert "failed-validation" in _ledger_reasons(cfg, "MINI-0020-FUNC"), "expected fail rework"
        if name == "review_rework":
            assert any(_ledger_reasons(cfg, "MINI-0050-TEST")), "expected a review rework"
        if name == "content_reject":
            assert "failed-validation" in _ledger_reasons(cfg, "MINI-0010-FUNC"), "expected reject"
        if name == "degraded_review":
            assert m["degraded_review_used"], "expected degraded_review_used true"
        if name == "weighted_ratio":
            vendors = set(_implementers(cfg).values())
            assert "codex" in vendors and "claude" in vendors, \
                f"expected BOTH vendors to implement under 2:1, got {vendors}"

        print(f"  result={result}  finalized={fin}/{tot}  "
              f"terminal={m['terminal_gate']['result']}  mode={m['mode']}")
        print(f"  PASS ({name})")
    finally:
        for k in list(env) + ["MOCK_ONESHOT_DIR"]:
            os.environ.pop(k, None)
        shutil.rmtree(tmp, ignore_errors=True)


def run_crash_recovery() -> None:
    """Pre-seed a crashed implementer turn for MINI-0010-FUNC (its package in-progress, a completed
    increment already in codex's drop-box, a dev_baton.json describing the in-flight turn), then run.
    The runner must REUSE that increment (no re-launch) and still drive to completion."""
    print("\n=== scenario: crash_recovery ===")
    tmp = tempfile.mkdtemp(prefix="ddr-recovery-")
    os.environ["MOCK_ONESHOT_DIR"] = os.path.join(tmp, "oneshot")
    try:
        proj = _setup(tmp)
        cfg = _load(proj, _config(tmp))
        impl, cc_path, _docs, _infra = _paths(proj)

        # 1) mark MINI-0010-FUNC in-progress (as the runner would, just before launching).
        txt = open(cc_path, encoding="utf-8-sig").read()
        with open(cc_path, "w", encoding="utf-8") as fh:
            fh.write(cc.update_package(txt, "MINI-0010-FUNC", status="in-progress"))

        # 2) populate codex's drop-box with a completed increment (the pre-crash implementer turn).
        drop = cfg.drop_box_path("codex")
        os.makedirs(drop, exist_ok=True)
        subprocess.run(["python3", MOCK, "--drop", drop, "--worktree", impl, "--wp", "MINI-0010-FUNC",
                        "--wp-class", "FUNC", "--role", "implementer", "--cc", cc_path,
                        "--id", "codex-mockx-t1", "--turn", "1", "--baseline", "rr-mock"], check=True)

        # 3) write the dev_baton.json describing the in-flight implementer turn.
        os.makedirs(cfg.runner_root, exist_ok=True)
        DevBaton(run_slug=cfg.run_slug, run_id="r", turn_seq=1, active_agent="codex", vendor="openai",
                 role="implementer", phase="applying", project_root=cfg.project_root,
                 canonical_root=impl, command_center_path=cc_path, work_package_id="MINI-0010-FUNC",
                 work_package_class="FUNC", baseline_rev="rr-mock", drop_box=drop,
                 worktree_path=impl).write(cfg.baton_path)

        # 4) pre-persist the infra adapter: in reality, startup inference ran on the FIRST run BEFORE
        # any implementer turn, so on resume the runner reads the adapter and does NOT re-infer (which
        # would otherwise overwrite the in-flight implementer baton with the infra turn's baton).
        _persist_adapter(cfg)

        result = DevRunner(cfg, Notifier(cfg)).run(max_turns=200)
        runlog = open(cfg.runlog_path, encoding="utf-8").read() if os.path.isfile(cfg.runlog_path) else ""
        model = _parse_cc(cfg)
        fin, tot = model.counts()

        assert result == "complete", f"expected complete, got {result}"
        assert (fin, tot) == (6, 6), f"expected 6/6, got {fin}/{tot}"
        assert "reusing pending increment wp=MINI-0010-FUNC" in runlog, \
            "expected crash recovery to reuse the pending increment"
        assert model.by_id["MINI-0010-FUNC"].status == "finalized"
        print("  PASS (crash_recovery: reused pending increment without re-launch; 6/6 finalized)")
    finally:
        os.environ.pop("MOCK_ONESHOT_DIR", None)
        shutil.rmtree(tmp, ignore_errors=True)


def check_self_heal() -> None:
    print("\n=== check: command-center self-heal ===")
    tmp = tempfile.mkdtemp(prefix="ddr-heal-")
    try:
        proj = _setup(tmp)
        cfg = _load(proj, _config(tmp))
        os.makedirs(cfg.runner_root, exist_ok=True)
        # a normal write keeps a rolling pre-write backup
        publish.write_status(cfg, "MINI-0010-FUNC", status="in-progress")
        assert os.path.isdir(os.path.join(cfg.runner_root, "cc_history")), "no rolling backup dir"
        # a corrupting write is refused
        refused = False
        try:
            # monkeypatch update_package to return junk -> integrity guard must catch it
            orig = cc.update_package
            cc.update_package = lambda *a, **k: "corrupted — no wp blocks"
            try:
                publish.write_status(cfg, "MINI-0010-FUNC", status="finalized")
            finally:
                cc.update_package = orig
        except publish.CommandCenterError:
            refused = True
        assert refused, "integrity guard did not refuse a corrupting write"
        # corrupt the live file, then restore from last known good
        with open(cfg.command_center_path, "w", encoding="utf-8") as fh:
            fh.write("garbage, no wp blocks\n")
        good = publish.restore_command_center(cfg)
        assert good, "restore returned nothing"
        restored = _parse_cc(cfg)
        assert len(restored.packages) == 6, f"expected 6 packages after restore, got {len(restored.packages)}"
        print("  PASS (rolling backup + integrity guard + restore recovered 6 packages)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_resume_reconciles_awaiting_review() -> None:
    """A restart while a package sits in a TRANSIENT mid-turn status (awaiting-review or in-progress)
    must reset it to a READY-eligible status on resume -- otherwise it is stranded (neither ready nor
    blocked) and the scheduler halts with 'no ready packages -> needs-human'."""
    print("\n=== check: resume reconciles transient statuses (awaiting-review / in-progress) ===")
    tmp = tempfile.mkdtemp(prefix="ddr-resume-")
    try:
        proj = _setup(tmp)
        cfg = _load(proj, _config(tmp))
        os.makedirs(cfg.runner_root, exist_ok=True)
        publish.write_status(cfg, "MINI-0010-FUNC", status="awaiting-review")
        publish.write_status(cfg, "MINI-0020-FUNC", status="in-progress")
        DevRunner(cfg, Notifier(cfg))._reconcile(_parse_cc(cfg))
        after = _parse_cc(cfg)
        s_ar = after.by_id["MINI-0010-FUNC"].status
        s_ip = after.by_id["MINI-0020-FUNC"].status
        assert s_ar == "in-rework", f"awaiting-review must reset to in-rework on resume, got {s_ar!r}"
        assert s_ip in ("in-rework", "not-started"), f"in-progress must reset to a ready status, got {s_ip!r}"
        assert s_ar not in ("awaiting-review", "in-progress") and s_ip not in ("awaiting-review", "in-progress"), \
            "a transient status was left uncleared on resume (would strand the package)"
        print(f"  PASS (resume reset: awaiting-review -> {s_ar}, in-progress -> {s_ip}; not stranded)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_spec_debate_review_is_completion() -> None:
    """A judgement-only turn (spec-feasibility) signals completion by WRITING review.json -- it never emits
    the implementer .done/hash-marker. The turn loop must treat a present, well-formed verdict file as clean
    completion when the caller opts in; otherwise a finished debate is mislabeled 'timeout' (cosmetic, but it
    makes the run log read as if every spec-debate failed)."""
    print("\n=== check: spec-debate review.json counts as clean completion (no false timeout) ===")
    from agent_supervisor.dropbox import DropBox
    tmp = tempfile.mkdtemp(prefix="ddr-specdone-")
    try:
        proj = _setup(tmp)
        cfg = _load(proj, _config(tmp))
        os.makedirs(cfg.runner_root, exist_ok=True)
        cfg.turn_timeout_sec = 0          # make the no-marker wait return at once on the negative paths
        r = DevRunner(cfg, Notifier(cfg))
        drop_dir = os.path.join(tmp, "specdrop")
        os.makedirs(drop_dir, exist_ok=True)
        drop = DropBox(drop_dir)
        verdict_path = os.path.join(drop_dir, DropBox.REVIEW)

        # the judgement turn wrote a verdict but NO .done marker
        with open(verdict_path, "w", encoding="utf-8") as fh:
            json.dump({"feasible": True, "clause": "acceptance/lanes", "rationale": "ok"}, fh)
        # WITH the gate -> the verdict file IS completion (the fix)
        st, _ = r._wait_for_output(drop, expect_immediate=True, done_when_review_has="feasible")
        assert st == "done", f"review.json with the verdict key must be clean completion, got {st!r}"
        # WITHOUT the gate -> unchanged: no .done marker still => timeout (proves the change is opt-in)
        st2, _ = r._wait_for_output(drop, expect_immediate=True)
        assert st2 == "timeout", f"un-gated turns must still require a .done marker, got {st2!r}"
        # gated but the verdict key is absent -> must NOT be a false completion
        with open(verdict_path, "w", encoding="utf-8") as fh:
            json.dump({"notes": "no verdict yet"}, fh)
        st3, _ = r._wait_for_output(drop, expect_immediate=True, done_when_review_has="feasible")
        assert st3 == "timeout", f"a review.json lacking the verdict key must not count as done, got {st3!r}"
        print("  PASS (verdict file => done when gated; .done marker still required otherwise)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_scope_grant_resolves_out_of_scope_fix() -> None:
    """Generic SCOPE dimension of the self-resolving ladder: when a package is recurrently stuck because
    its fix needs a path OUTSIDE its writable lane, the runner grants that path IF it is unowned or owned
    by an already-finalized package, and REFUSES (preserving isolation) when a still-unfinalized package
    owns it. Exercises owner_of(), the ScopeGuard grant rule, the finalized/unfinalized decision, and
    durable persistence -- all keyed off backlog structure, nothing project-specific."""
    print("\n=== check: scope-grant resolves an out-of-scope fix (generic, ownership-guided) ===")
    from agent_supervisor import scope as scopemod
    from agent_supervisor.state import LedgerEvent, append_event
    tmp = tempfile.mkdtemp(prefix="ddr-scope-")
    try:
        proj = _setup(tmp)
        cfg = _load(proj, _config(tmp))
        os.makedirs(cfg.runner_root, exist_ok=True)
        cc0 = _parse_cc(cfg)
        withart = [p for p in cc0.packages if p.artifact_paths()]

        def _concrete(paths):
            return next((p for p in paths if "*" not in p and not p.rstrip().endswith("/")), None)

        # Pick a concrete file F owned by one package, absent from a second (the would-be stuck one).
        F = own = stuck = None
        for p in withart:
            f = _concrete(p.artifact_paths())
            if not f:
                continue
            o = cc0.owner_of(f)
            s = next((q for q in withart if o and q.id != o.id and f not in q.artifact_paths()), None)
            if o and s:
                F, own, stuck = f, o, s
                break
        assert F and own and stuck, "fixture needs a concrete artifact owned by one package and absent from another"

        # owner_of(): declared ownership resolves; an unowned path is None.
        assert cc0.owner_of(F).id == own.id, "owner_of must return the declaring package"
        assert cc0.owner_of("nobody/owns/this_xyz.zzz") is None, "unowned path must be None"

        # ScopeGuard grant rule (generic adapter -> no class roots, so F is out of the stuck lane).
        guard = scopemod.ScopeGuard(scopemod.Adapter())
        assert not guard.check(F, stuck).allowed, "F must be out-of-scope without a grant"
        guard.grants = {stuck.id: [F]}
        gr = guard.check(F, stuck)
        assert gr.allowed and gr.reason == "granted-scope", f"granted path must be allowed, got {gr}"
        guard.grants = {stuck.id: ["_runner/x"]}
        assert not guard.check("_runner/x", stuck).allowed, "_runner namespace must never be grantable"

        # Seed two recurring SCOPE rejections for the stuck package.
        publish.write_status(cfg, stuck.id, status="in-rework")
        for _ in range(2):
            append_event(cfg.ledgers_dir, stuck.id, LedgerEvent(
                kind="rework", turn_seq=1, role="implementer", agent_id="codex", vendor="openai",
                next_status="in-rework", reason="spec-gap", artifact_ptr=F, clause_ptr="scope allowlist"))
        sp = _parse_cc(cfg).by_id[stuck.id]

        # Owner UNFINALIZED -> refuse (isolation preserved, no grant recorded).
        publish.write_status(cfg, own.id, status="in-progress")
        r = DevRunner(cfg, Notifier(cfg))
        assert r._try_scope_resolution(sp) is False, "must not grant into an unfinalized owner's artifact"
        assert F not in r._scope_grants.get(stuck.id, []), "no grant should be recorded for an unfinalized owner"

        # Owner FINALIZED -> grant, persist, and the live guard honors it immediately.
        publish.write_status(cfg, own.id, status="finalized")
        r2 = DevRunner(cfg, Notifier(cfg))
        assert r2._try_scope_resolution(sp) is True, "should grant when the contended path's owner is finalized"
        assert F in r2._scope_grants.get(stuck.id, []), "grant must be recorded in memory"
        assert os.path.isfile(r2._scope_grants_path()), "grant must be persisted to scope_grants.json"
        assert r2.guard.check(F, sp).allowed, "the live guard must allow the granted path"

        # Durable across a restart.
        r3 = DevRunner(cfg, Notifier(cfg))
        assert F in r3._scope_grants.get(stuck.id, []), "grant must survive a restart (durable)"
        print(f"  PASS (owner_of + granted-scope + finalized-only grant + durable; F={F})")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_scope_contention_via_content_reject() -> None:
    """A scope-citing content-reject (the implementer REFUSING because its fix needs an out-of-scope path)
    must route to scope-resolution and NOT feed the consecutive-failure deadlock guard. The relaxed
    threshold lets a single prior scope-rejection (which named the path) suffice; a NON-scope content-reject
    must still count as a failure."""
    print("\n=== check: scope-citing content-reject -> auto-grant (not deadlock) ===")
    from agent_supervisor.runner import ROLE_IMPLEMENTER
    from agent_supervisor.state import LedgerEvent, append_event
    tmp = tempfile.mkdtemp(prefix="ddr-scoperej-")
    try:
        proj = _setup(tmp)
        cfg = _load(proj, _config(tmp))
        os.makedirs(cfg.runner_root, exist_ok=True)
        cc0 = _parse_cc(cfg)
        withart = [p for p in cc0.packages if p.artifact_paths()]

        def _concrete(paths):
            return next((p for p in paths if "*" not in p and not p.rstrip().endswith("/")), None)

        F = own = stuck = None
        for p in withart:
            f = _concrete(p.artifact_paths())
            if not f:
                continue
            o = cc0.owner_of(f)
            s = next((q for q in withart if o and q.id != o.id and f not in q.artifact_paths()), None)
            if o and s:
                F, own, stuck = f, o, s
                break
        assert F and own and stuck, "fixture needs a concrete artifact owned by one package, absent from another"

        publish.write_status(cfg, own.id, status="finalized")       # owner finalized -> path is grantable
        publish.write_status(cfg, stuck.id, status="in-progress")
        # ONE prior scope-rejection establishes the contended path; then the agent REFUSES (below).
        append_event(cfg.ledgers_dir, stuck.id, LedgerEvent(
            kind="rework", turn_seq=1, role="implementer", agent_id="codex", vendor="openai",
            next_status="in-rework", reason="spec-gap", artifact_ptr=F, clause_ptr="scope allowlist"))
        sp = _parse_cc(cfg).by_id[stuck.id]
        ag = cfg.agent("codex")

        # strict threshold (2) is NOT met by a single scope-rejection ...
        assert DevRunner(cfg, Notifier(cfg))._try_scope_resolution(sp, relaxed=False) is False, \
            "strict threshold must not grant on a single scope-rejection"

        # ... but a scope-citing content-reject routes via relaxed=True -> auto-grant, no deadlock increment.
        r = DevRunner(cfg, Notifier(cfg))
        before = r._consecutive_failures
        out = r._on_turn_failure(sp, ag, ROLE_IMPLEMENTER, "error",
                                 "package cannot be completed without a scope decision")
        assert out == "ok", f"a scope refusal should resolve, got {out!r}"
        assert F in r._scope_grants.get(stuck.id, []), "scope should be auto-granted from the refusal"
        assert r._consecutive_failures == before, "a scope-resolved refusal must NOT feed the deadlock guard"

        # control: a NON-scope content-reject still counts toward the deadlock guard.
        r2 = DevRunner(cfg, Notifier(cfg))
        c0 = r2._consecutive_failures
        r2._on_turn_failure(sp, ag, ROLE_IMPLEMENTER, "error", "unparseable manifest: a syntax error")
        assert r2._consecutive_failures == c0 + 1, "a non-scope content-reject must still count as a failure"
        print(f"  PASS (scope refusal -> grant + no deadlock; non-scope refusal still counts; F={F})")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_unsafe_artifact_path_no_crash() -> None:
    """A leftover spec placeholder ('<run_id>'), an OS-illegal char, a Windows reserved device name, or a
    trailing dot/space in a manifest dest must NOT crash the run (the WinError-123 class of bug): each is
    flagged unsafe on every OS (portability) and _save_last_increment skips it. A '<placeholder>' segment
    in a DECLARED artifact is a wildcard, so a CONCRETE run dir is in scope."""
    print("\n=== check: unsafe artifact path (placeholder/illegal) does not crash ===")
    import types
    from agent_supervisor import scope as scopemod
    from agent_supervisor.runner import _illegal_dest, UNSAFE_PATH_CHARS, _RESERVED_WIN_NAMES
    tmp = tempfile.mkdtemp(prefix="ddr-unsafe-")
    try:
        # _illegal_dest flags placeholders + OS-illegal chars; passes clean paths.
        assert _illegal_dest("reports/runs/<run_id>/metrics.json"), "<run_id> must be flagged"
        assert _illegal_dest('a/b"c.txt') and _illegal_dest("a/b|c.txt"), "OS-illegal chars must be flagged"
        assert _illegal_dest("reports/runs/20260618T1200/metrics.json") == "", "a concrete path is fine"
        # Portability: the renamed constant + Windows reserved device names (unsafe even with an extension).
        assert "<" in UNSAFE_PATH_CHARS and "*" in UNSAFE_PATH_CHARS, "renamed char-set constant is exported"
        assert {"NUL", "COM9", "LPT1"} <= _RESERVED_WIN_NAMES, "reserved device names are enumerated"
        assert _illegal_dest("src/nul.json"), "a reserved device name (nul.json) must be flagged"
        assert _illegal_dest("a/COM1/x.txt") and _illegal_dest("a/PRN"), "COM1 / PRN reserved names must be flagged"
        assert _illegal_dest("src/console.py") == "", "a name merely CONTAINING a reserved word is fine"
        # Portability: a trailing dot or space in any path component is unsafe on Windows.
        assert _illegal_dest("src/foo./bar.txt"), "a trailing dot in a component must be flagged"
        assert _illegal_dest("src/foo /bar.txt"), "a trailing space in a component must be flagged"
        assert _illegal_dest("src/foo.txt") == "", "a normal file with an extension is fine"

        # A <placeholder> declared-artifact segment is a wildcard: a concrete run dir is in scope.
        wp = types.SimpleNamespace(id="GATE", wp_class="GATE",
                                   artifact_paths=lambda: ["reports/runs/<run_id>/metrics.json"])
        g = scopemod.ScopeGuard(scopemod.Adapter())
        assert g.check("reports/runs/20260618T1200/metrics.json", wp).allowed, \
            "a concrete run dir must be in scope against a <run_id> artifact"
        assert not g.check("src/elsewhere.py", wp).allowed, "an unrelated path stays out of scope"

        # _save_last_increment must SKIP the illegal dest (no makedirs crash) and keep the good one.
        proj = _setup(tmp)
        cfg = _load(proj, _config(tmp))
        os.makedirs(cfg.runner_root, exist_ok=True)
        r = DevRunner(cfg, Notifier(cfg))
        r._save_last_increment("GATE-PKG", {"reports/runs/<run_id>/m.json": b"x", "src/ok.py": b"y"})
        inc = r._load_last_increment("GATE-PKG")
        assert "src/ok.py" in inc, "the safe file should be saved"
        assert "reports/runs/<run_id>/m.json" not in inc, "the placeholder dest must be skipped, not created"
        print("  PASS (placeholder/illegal/reserved/trailing flagged + skipped; concrete run dir in scope)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_repo_shape_placeholder_artifact() -> None:
    """A declared artifact with a '<placeholder>' segment (reports/runs/<run_id>/metrics.json) is
    satisfied by a CONCRETE run dir in the checkout, not by a literal '<run_id>' folder (which never
    exists). Without this the infra-degraded repo-shape lane fails forever -- the AEG-017 terminal-gate
    loop."""
    print("\n=== check: repo-shape accepts a concrete <placeholder> artifact ===")
    import types
    from agent_supervisor import validate
    tmp = tempfile.mkdtemp(prefix="ddr-reposhape-")
    try:
        co = os.path.join(tmp, "checkout")
        os.makedirs(os.path.join(co, "reports", "runs", "abc123"))
        open(os.path.join(co, "reports", "runs", "abc123", "metrics.json"), "w", encoding="utf-8").write("{}")
        # _artifact_present: a concrete run dir satisfies the <run_id> placeholder; absent/literal does not.
        assert validate._artifact_present(co, "reports/runs/<run_id>/metrics.json"), \
            "a concrete run dir must satisfy a <run_id> artifact"
        assert not validate._artifact_present(co, "reports/runs/<run_id>/missing.json"), \
            "a placeholder artifact with no concrete match is absent"
        assert validate._artifact_present(co, "reports/runs/abc123/metrics.json"), "a present concrete path is present"
        assert not validate._artifact_present(co, "src/nope.py"), "an absent concrete path is absent"

        # GLOB artifacts ('*', '**') are matched against real files, not stat'd as a literal path. (Regression:
        # AEG-0302 declared 'evals/kb/**' and looped forever because '**' was treated as a literal dir name.)
        os.makedirs(os.path.join(co, "evals", "kb")); os.makedirs(os.path.join(co, "empty"))
        open(os.path.join(co, "evals", "kb", "index.json"), "w", encoding="utf-8").write("{}")
        open(os.path.join(co, "evals", "fixtures.jsonl"), "w", encoding="utf-8").write("{}")
        assert validate._artifact_present(co, "evals/kb/**"), "a recursive glob is present once any file exists under it"
        assert validate._artifact_present(co, "evals/*.jsonl"), "a single-level glob matches a real file"
        assert validate._artifact_present(co, "evals/kb/**/*.json"), "a nested recursive glob matches"
        assert not validate._artifact_present(co, "evals/nope/**"), \
            "a glob under a NON-existent dir is absent (CPython's synthetic bare-dir match is filtered out)"
        assert not validate._artifact_present(co, "missing/*.txt"), "a single-level glob with no match is absent"
        assert validate._artifact_present(co, "empty/**"), "'**' over an existing (even empty) dir is present (degraded-mode lenient)"

        # End-to-end: the infra-degraded repo-shape lane passes for the placeholder artifact.
        wp = types.SimpleNamespace(id="GATE", wp_class="GATE", fields={}, lanes=[],
                                   artifact_paths=lambda: ["reports/runs/<run_id>/metrics.json"])
        vr = validate.run_fallback_lanes(co, wp, None, True, 5)
        rs = next(l for l in vr.lanes if l.name == "repo-shape")
        assert rs.ok, f"repo-shape must pass with a concrete run dir present, got: {rs.detail}"
        # End-to-end: the AEG-0302 shape -- a glob artifact set -- passes the repo-shape lane (no more loop).
        wp2 = types.SimpleNamespace(id="AEG-0302", wp_class="DATA", fields={}, lanes=[], artifact_paths=lambda: [
            "evals/fixtures.jsonl", "evals/kb/**"])
        rs2 = next(l for l in validate.run_fallback_lanes(co, wp2, None, True, 5).lanes if l.name == "repo-shape")
        assert rs2.ok, f"a glob artifact set must satisfy repo-shape, got: {rs2.detail}"
        print("  PASS (placeholder + glob artifacts satisfied by real files; repo-shape green; absent globs absent)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_manifest_soft_delete() -> None:
    """A manifest may declare deletions[]: the runner REMOVES each in-scope path the SAME way a superseded
    file is handled on replace -- MOVED into _historical_files as '<ts>_deleted_<name>_' (nothing destroyed;
    bytes preserved, recoverable), so the original is gone and the repo-shape existence check no longer sees
    it. (AEG-0302 needed this to drop 20 redundant evals/kb files the add-only drop-box could not remove.)"""
    print("\n=== check: manifest deletions -> soft-delete (move to _historical_files) ===")
    import types, json
    from agent_supervisor import manifest as manifest_mod, publish, validate
    from agent_supervisor.core import HISTORICAL_DIR
    from agent_supervisor.dropbox import DropBox
    tmp = tempfile.mkdtemp(prefix="ddr-softdel-")
    try:
        # parse + validate: deletions[] is read; a files+deletions OR pure-deletion manifest is valid; an
        # unsafe ('..') deletion path is rejected.
        drop = os.path.join(tmp, "drop"); os.makedirs(os.path.join(drop, "files", "evals", "kb"))
        open(os.path.join(drop, "files", "evals", "kb", "index.json"), "w", encoding="utf-8").write("{}")
        base = {"schema_version": 1, "work_package_id": "AEG-0302", "role": "implementer",
                "files": [{"src": "files/evals/kb/index.json", "dest": "evals/kb/index.json",
                           "work_product_class": "DATA"}],
                "deletions": ["evals/kb/kb-old-001.json", "evals/kb/kb-old-002.json"]}
        mp = os.path.join(drop, "patch_manifest.json")
        json.dump(base, open(mp, "w", encoding="utf-8"))
        parsed = manifest_mod.parse(mp)
        assert parsed.deletions == ["evals/kb/kb-old-001.json", "evals/kb/kb-old-002.json"], "deletions parsed"
        ok, errs = manifest_mod.validate(parsed, DropBox(drop), "AEG-0302", False, expected_class="DATA")
        assert ok, f"a files+deletions manifest must validate, got {errs}"
        pure = dict(base); pure["files"] = []
        json.dump(pure, open(mp, "w", encoding="utf-8"))
        ok2, _ = manifest_mod.validate(manifest_mod.parse(mp), DropBox(drop), "AEG-0302", False)
        assert ok2, "a pure-deletion manifest (no files) is valid"
        bad = dict(base); bad["deletions"] = ["../escape.txt"]
        json.dump(bad, open(mp, "w", encoding="utf-8"))
        ok3, errs3 = manifest_mod.validate(manifest_mod.parse(mp), DropBox(drop), "AEG-0302", False, "DATA")
        assert not ok3 and any("unsafe deletion" in e for e in errs3), "a '..' deletion path is rejected"

        # apply_deletions: MOVE to _historical_files/<dir>/<ts>_deleted_<name>_ (trailing '_'); original gone,
        # bytes preserved, sibling untouched, a missing path is a no-op, and re-applying is idempotent.
        repo = os.path.join(tmp, "repo"); os.makedirs(os.path.join(repo, "evals", "kb"))
        for n in ("kb-old-001.json", "kb-old-002.json", "keep.json"):
            open(os.path.join(repo, "evals", "kb", n), "w", encoding="utf-8").write("KEEP" if n == "keep.json" else "{}")
        moved = publish.apply_deletions(repo, ["evals/kb/kb-old-001.json", "evals/kb/kb-old-002.json", "evals/kb/missing.json"])
        assert len(moved) == 2, f"only the 2 existing paths move (missing is a no-op), got {moved}"
        assert not os.path.exists(os.path.join(repo, "evals", "kb", "kb-old-001.json")), "the original is gone"
        assert os.path.exists(os.path.join(repo, "evals", "kb", "keep.json")), "a sibling is untouched"
        hist = os.path.join(repo, HISTORICAL_DIR, "evals", "kb")
        arch = sorted(os.listdir(hist))
        assert len(arch) == 2 and all("_deleted_" in a and a.endswith("_") for a in arch), \
            f"archived as <ts>_deleted_<name>_ (trailing '_' so a glob skips it), got {arch}"
        assert all(open(os.path.join(hist, a), encoding="utf-8").read() == "{}" for a in arch), "archived bytes preserved"
        assert publish.apply_deletions(repo, ["evals/kb/kb-old-001.json"]) == [], "re-deleting a gone path is a no-op"

        # repo-shape: the declared glob artifact is still satisfied by the kept file; the deleted ones are absent.
        wp = types.SimpleNamespace(id="AEG-0302", wp_class="DATA", fields={}, lanes=[], artifact_paths=lambda: ["evals/kb/**"])
        rs = next(l for l in validate.run_fallback_lanes(repo, wp, None, True, 5).lanes if l.name == "repo-shape")
        assert rs.ok, f"repo-shape ok via the kept file; got {rs.detail}"
        assert not validate._artifact_present(repo, "evals/kb/kb-old-001.json"), "a deleted file is no longer present"
        print("  PASS (deletions parsed/validated; moved to _historical_files as <ts>_deleted_<name>_; idempotent; bytes kept)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_repo_shape_requires_own_increment() -> None:
    """repo-shape requires each declared artifact to be PRODUCED by the package's own increment, not merely
    present in the baseline checkout -- so a stale prior-run leftover (e.g. an old README.md) cannot satisfy a
    package that didn't author it this run. (Regression: AEG-0315 finalized on a June-19 README it never
    wrote, having published docs/ instead.)"""
    print("\n=== check: repo-shape requires the artifact to come from the package's own increment ===")
    import types
    from agent_supervisor import validate, manifest as manifest_mod
    Mf = manifest_mod.ManifestFile
    tmp = tempfile.mkdtemp(prefix="ddr-incr-")
    try:
        co = os.path.join(tmp, "checkout"); os.makedirs(co)
        open(os.path.join(co, "README.md"), "w", encoding="utf-8").write("stale prior-run readme")   # baseline leftover
        wp = types.SimpleNamespace(id="TK-DOC", wp_class="DOCS", fields={}, lanes=[], artifact_paths=lambda: ["README.md"])
        man = lambda *dests: types.SimpleNamespace(
            files=[Mf(src="files/" + d, dest=d, sha256=None, work_product_class="DOCS") for d in dests])
        # the increment published docs/, NOT README.md -> the stale baseline README must NOT satisfy repo-shape
        rs = next(l for l in validate.run_fallback_lanes(co, wp, man("docs/x.md"), True, 5, shape_only=True).lanes if l.name == "repo-shape")
        assert (not rs.ok) and "README.md" in rs.detail, f"stale baseline README must fail repo-shape, got ok={rs.ok} detail={rs.detail!r}"
        # an increment that actually produces README.md -> passes
        rs2 = next(l for l in validate.run_fallback_lanes(co, wp, man("README.md"), True, 5, shape_only=True).lanes if l.name == "repo-shape")
        assert rs2.ok, f"an artifact produced by the increment must pass repo-shape, got {rs2.detail!r}"
        # a glob artifact produced under its dir is matched against the increment
        os.makedirs(os.path.join(co, "evals", "kb")); open(os.path.join(co, "evals", "kb", "index.json"), "w").write("{}")
        wp2 = types.SimpleNamespace(id="TK-D2", wp_class="DATA", fields={}, lanes=[], artifact_paths=lambda: ["evals/kb/**"])
        man2 = types.SimpleNamespace(files=[Mf(src="files/evals/kb/index.json", dest="evals/kb/index.json", sha256=None, work_product_class="DATA")])
        rs3 = next(l for l in validate.run_fallback_lanes(co, wp2, man2, True, 5, shape_only=True).lanes if l.name == "repo-shape")
        assert rs3.ok, f"a glob artifact produced under its dir must pass, got {rs3.detail!r}"
        # manifest=None -> existence-only fallback (legacy behavior preserved for callers without an increment)
        rs4 = next(l for l in validate.run_fallback_lanes(co, wp, None, True, 5, shape_only=True).lanes if l.name == "repo-shape")
        assert rs4.ok, "with no manifest, existence-only is used (README exists -> ok)"
        print("  PASS (stale baseline leftover rejected; own-increment + glob accepted; manifest=None -> existence-only)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_command_center_self_heal() -> None:
    """A command-center whose declared class diverges from where its artifacts live (per the infra class
    map) is auto-repaired at LOAD instead of halting needs-human: the runner relabels the class, records a
    divergence spec-decision (DEC), emits the corrected backlog, and re-validation passes. Uses only the
    runner's own inputs (the infra-derived class map). Symbol artifacts are not path-checked."""
    print("\n=== check: command-center class/location self-heal ===")
    from agent_supervisor import scope as scopemod
    from agent_supervisor import command_center as ccmod
    from agent_supervisor.runner import _relabel_classes_in_cc_text
    tmp = tempfile.mkdtemp(prefix="ddr-ccheal-")
    try:
        class _Adapter(scopemod.Adapter):
            def class_of_path(self, rel):
                rel = rel.replace("\\", "/")
                if rel.startswith("data/"):
                    return "DATA"
                if rel.startswith("docs/"):
                    return "DOCS"
                if rel.startswith("src/"):
                    return "CODE"
                return None
        cc_text = (
            "# Backlog\n\n"
            "```wp\nid: TK-1\nclass: CODE\ntitle: local tools\nstatus: not-started\n"
            "review_rework_ledger: []\ndepends_on: []\nartifacts:\n  - data/assets.json\n"
            "  - symbols: do_thing(x)\nacceptance:\n  - reads committed assets\neffort_estimation: S\n```\n\n"
            "```wp\nid: TK-2\nclass: DATA\ntitle: baseline\nstatus: not-started\n"
            "review_rework_ledger: []\ndepends_on: []\nartifacts:\n  - docs/baseline.json\n"
            "acceptance:\n  - committed baseline\neffort_estimation: S\n```\n"
        )
        ccp = os.path.join(tmp, "backlog.md")
        open(ccp, "w", encoding="utf-8", newline="\n").write(cc_text)
        proj = _setup(tmp)
        cfg = _load(proj, _config(tmp))
        os.makedirs(cfg.runner_root, exist_ok=True)
        cfg.command_center_path = ccp
        r = DevRunner(cfg, Notifier(cfg))
        r.guard = scopemod.ScopeGuard(_Adapter())
        model = ccmod.parse(cc_text)
        errs = model.validate(class_of_path=r.guard.class_of_path)
        assert len(errs) == 2, f"expected two class/location errors, got {errs}"
        _model2, rem = r._self_heal_command_center(model, errs)
        assert rem == [], f"self-heal must clear all errors, remaining: {rem}"
        got = {p.id: p.wp_class for p in ccmod.parse(open(ccp, encoding="utf-8").read()).packages}
        assert got.get("TK-1") == "DATA", f"TK-1 relabeled CODE->DATA (got {got.get('TK-1')})"
        assert got.get("TK-2") == "DOCS", f"TK-2 relabeled DATA->DOCS (got {got.get('TK-2')})"
        assert os.path.isfile(os.path.join(cfg.runner_root, "command-center.repaired.md")), \
            "corrected backlog emitted as an artifact"
        dp = r._decisions_path()
        assert os.path.isfile(dp) and "class-divergence" in open(dp, encoding="utf-8").read(), \
            "a divergence spec-decision (DEC) is recorded"
        t2 = _relabel_classes_in_cc_text(cc_text, {"TK-1": "DATA"})
        assert t2.count("class: DATA") == 2 and "symbols: do_thing(x)" in t2, \
            "only the targeted block is relabeled; symbol artifacts are preserved"
        print("  PASS (relabeled both; DEC recorded; corrected backlog emitted; re-validation clean)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_foundation_synthesis() -> None:
    """When the resolved descriptor declares a FOUNDATION (lowest-priority class) root that NO package
    owns and the seed omits, the runner injects a runner-synthesized foundation package (build floor),
    records a DEC, and is idempotent. Such RUNNER- scaffold is validated by EXISTENCE (shape_only skips
    the build/declared lanes), never the feature suite. Adapter-driven -> language-agnostic."""
    print("\n=== check: missing-foundation self-heal (synthesize build floor) ===")
    from types import SimpleNamespace
    from agent_supervisor import command_center as ccmod
    from agent_supervisor import validate
    tmp = tempfile.mkdtemp(prefix="ddr-foundation-")
    try:
        cc_text = (
            "# Backlog\n\n"
            "```wp\nid: TK-APP\nclass: CODE\ntitle: app\nstatus: not-started\n"
            "review_rework_ledger: []\ndepends_on: []\nartifacts:\n  - pkg/app.py\n"
            "acceptance:\n  - app works\neffort_estimation: S\n```\n"
        )
        ccp = os.path.join(tmp, "backlog.md")
        open(ccp, "w", encoding="utf-8", newline="\n").write(cc_text)
        proj = _setup(tmp)
        cfg = _load(proj, _config(tmp))
        os.makedirs(cfg.runner_root, exist_ok=True)
        cfg.command_center_path = ccp
        cfg.class_priority = {"FOUNDATION": 0, "CODE": 1}        # FOUNDATION is the lowest-priority class
        r = DevRunner(cfg, Notifier(cfg))
        # A resolved descriptor declaring a FOUNDATION root that no package owns and the repo lacks.
        r.infra_spec = SimpleNamespace(
            class_roots={"FOUNDATION": ["pkg/__init__.py"], "CODE": ["pkg/app.py"]}, ignore=[])
        model2 = r._ensure_foundation_package(ccmod.parse(cc_text))
        ids = [p.id for p in model2.packages]
        assert "RUNNER-FOUNDATION" in ids, f"a foundation package should be injected, got {ids}"
        fp = next(p for p in model2.packages if p.id == "RUNNER-FOUNDATION")
        assert fp.wp_class == "FOUNDATION", f"synthesized foundation class FOUNDATION (got {fp.wp_class})"
        assert "pkg/__init__.py" in [a.replace("\\", "/") for a in fp.artifact_paths()], \
            "foundation owns the unowned root"
        assert not fp.depends_on, "foundation depends on nothing (scheduled first)"
        dp = r._decisions_path()
        assert os.path.isfile(dp) and "missing-foundation" in open(dp, encoding="utf-8").read(), "DEC recorded"
        # idempotent: a second pass over the now-updated backlog adds no duplicate.
        r._ensure_foundation_package(ccmod.parse(open(ccp, encoding="utf-8").read()))
        n = sum(1 for p in ccmod.parse(open(ccp, encoding="utf-8").read()).packages if p.id == "RUNNER-FOUNDATION")
        assert n == 1, f"idempotent injection (found {n})"
        # the scaffold is validated by existence only: build-auto/declared-command are skipped.
        co = os.path.join(tmp, "checkout"); os.makedirs(os.path.join(co, "pkg"))
        open(os.path.join(co, "pkg", "__init__.py"), "w").write("")
        open(os.path.join(co, "pyproject.toml"), "w").write("[project]\nname = 'x'\n")  # would trip build-auto otherwise
        vr = validate.run_fallback_lanes(co, fp, None, True, 5, shape_only=True)
        names = [l.name for l in vr.lanes]
        assert "build-auto" not in names and "declared-command" not in names, f"shape_only skips build lanes ({names})"
        assert vr.ok and vr.mode == "build-floor", f"existence check passes as build-floor (ok={vr.ok} mode={vr.mode})"
        print("  PASS (foundation injected + DEC + idempotent; scaffold validated by existence)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_environment_aware_self_heal() -> None:
    """A harness failure caused by the ENVIRONMENT (a dependency build/install/toolchain failure -- e.g.
    grpcio failing to compile) is classified as such (not a code failure) and DEGRADES validation to
    existence + scope with the full gate DEFERRED (recorded), instead of looping forever. A genuine test
    failure is NOT misclassified (it would falsely degrade the gate)."""
    print("\n=== check: environment-aware self-heal (degrade + defer, not a code rework) ===")
    from types import SimpleNamespace
    from agent_supervisor import validate
    tmp = tempfile.mkdtemp(prefix="ddr-envheal-")
    try:
        VR, LR = validate.ValidationResult, validate.LaneResult
        grpc = VR(ok=False, mode="full", lanes=[LR("infra-harness", False, exit_code=1, detail=(
            "+ uv sync --locked --all-extras --dev\nFAILED_COMMAND=uv sync --locked --all-extras --dev\n"
            "Failed to build `grpcio`\n  build_ext\n  cl.exe ... failed with exit code 1"))])
        assert validate.is_environment_failure(grpc), "dependency build/provision failure is environment-class"
        miss = VR(ok=False, mode="full", lanes=[LR("infra-harness", False, exit_code=127,
                  detail="+ buildtool restore\n'buildtool' is not recognized as an internal or external command")])
        assert validate.is_environment_failure(miss), "a missing tool (exit 127 / not recognized) is environment-class"
        testfail = VR(ok=False, mode="full", lanes=[LR("infra-harness", False, exit_code=1, detail=(
            "+ uv run pytest -q\nFAILED_COMMAND=uv run pytest -q\n"
            "FAILED tests/test_x.py::test_y - AssertionError: 1 != 2\n1 failed"))])
        assert not validate.is_environment_failure(testfail), "a genuine test failure is NOT environment-class"
        assert not validate.is_environment_failure(VR(ok=True, mode="full", lanes=[])), "ok is not a failure"

        # degrade path: env failure (ai_self_heal off, degrade on first) -> existence-only + recorded DEC.
        proj = _setup(tmp); cfg = _load(proj, _config(tmp)); os.makedirs(cfg.runner_root, exist_ok=True)
        cfg.ai_self_heal = False
        cfg.env_degrade_after = 1
        r = DevRunner(cfg, Notifier(cfg))
        r.infra_spec = SimpleNamespace(ignore=[], command=["uv", "sync"])
        co = os.path.join(tmp, "checkout"); os.makedirs(os.path.join(co, "schemas"))
        open(os.path.join(co, "schemas", "x.json"), "w", encoding="utf-8").write("{}")
        wp = SimpleNamespace(id="TK-1", wp_class="SCHEMA", fields={}, lanes=[],
                             artifact_paths=lambda: ["schemas/x.json"])
        deg = r._heal_or_degrade_env(wp, None, co, True, grpc, ())
        assert deg.ok, f"degrade validates by existence (artifacts present) -> ok (got {deg.ok})"
        assert deg.mode == "environment-degraded", f"mode marked environment-degraded (got {deg.mode})"
        names = [l.name for l in deg.lanes]
        assert "build-auto" not in names, f"degrade is existence-only (no build lane); got {names}"
        dp = r._decisions_path()
        assert os.path.isfile(dp) and "environment-degraded" in open(dp, encoding="utf-8").read(), "DEC recorded"
        print("  PASS (env failure classified + degraded to existence; test failure not misclassified; DEC)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_env_degrade_generalizes() -> None:
    """The env-degrade GENERALIZES across packages with no per-language knowledge: once an environment
    signature has degraded one package this run, a later package hitting the SAME signature degrades on
    FIRST sight (the in-memory memo), skipping the wasted rework turns; a DIFFERENT signature still gets
    the normal recurrence tolerance. The classifier itself is generic -- it recognizes provisioning by a
    generic action VERB and host failures by universal OS/network signals -- so anything layered on top
    (a package manager, a build system's restore phase, a game engine's package step, ...) is covered,
    while a genuine build/test failure in the project's OWN sources is never misclassified."""
    print("\n=== check: env-degrade generalizes (memo) + generic, stack-agnostic classifier ===")
    from types import SimpleNamespace
    from agent_supervisor import validate
    VR, LR = validate.ValidationResult, validate.LaneResult

    def envres(failed_cmd=None, detail=None, code=1):
        d = detail if detail is not None else f"+ {failed_cmd}\nFAILED_COMMAND={failed_cmd}\n<output>"
        return VR(ok=False, mode="full", lanes=[LR("infra-harness", False, exit_code=code, detail=d)])

    # generic classification across ecosystems -- the classifier names NONE of these tools/languages.
    for cmd in ("pnpm install", "cargo fetch", "go mod download", "dotnet restore MyGame.sln",
                "bundle install", "conda install numpy", "anyengine vendor", "pip download"):
        assert validate.is_environment_failure(envres(cmd)), f"a provisioning verb should be env: {cmd}"
    assert validate.is_environment_failure(
        envres(code=127, detail="'buildtool' is not recognized as an internal or external command")), "missing tool (127)"
    assert validate.is_environment_failure(
        envres(detail="fatal: could not resolve host: packages.example.com")), "network gap is env"
    assert validate.is_environment_failure(
        envres(detail="error: could not create cache directory: permission denied")), "fs/permission gap is env"
    # genuine failures in the project's OWN sources are NOT env, on any stack (build/compile/test verbs).
    for cmd, det in (("dotnet build", "error CS0103: the name 'x' does not exist in the current context"),
                     ("cargo build", "error[E0425]: cannot find value `foo` in this scope"),
                     ("go test ./...", "--- FAIL: TestThing (0.00s)"),
                     ("ctest", "1 - test_widget (Failed)")):
        assert not validate.is_environment_failure(envres(cmd, detail=f"+ {cmd}\nFAILED_COMMAND={cmd}\n{det}")), \
            f"a genuine build/test failure must NOT be env: {cmd}"

    # the memo: the same signature generalizes across packages; a different one does not.
    tmp = tempfile.mkdtemp(prefix="ddr-envmemo-")
    try:
        proj = _setup(tmp); cfg = _load(proj, _config(tmp)); os.makedirs(cfg.runner_root, exist_ok=True)
        cfg.ai_self_heal = False
        cfg.env_degrade_after = 2                       # tolerate one rework before degrading
        r = DevRunner(cfg, Notifier(cfg))
        r.infra_spec = SimpleNamespace(ignore=[], command=["x"])
        co = os.path.join(tmp, "checkout"); os.makedirs(os.path.join(co, "schemas"))
        open(os.path.join(co, "schemas", "x.json"), "w", encoding="utf-8").write("{}")

        def wp(i):
            return SimpleNamespace(id=f"TK-{i}", wp_class="SCHEMA", fields={}, lanes=[],
                                   artifact_paths=lambda: ["schemas/x.json"])
        sigA = envres("uv sync --locked")              # one environment signature, shared by pkg 1 and 2
        assert r._heal_or_degrade_env(wp(1), None, co, True, sigA, ()).mode != "environment-degraded", \
            "first hit of a NEW signature reworks, not degrades"
        assert r._heal_or_degrade_env(wp(1), None, co, True, sigA, ()).mode == "environment-degraded", \
            "second hit degrades + memoizes"
        assert r._heal_or_degrade_env(wp(2), None, co, True, sigA, ()).mode == "environment-degraded", \
            "SAME signature generalizes: a new package degrades on first sight"
        assert r._env_fail_counts.get("TK-2", 0) == 0, "the memoized fast-path skips the rework counter entirely"
        sigB = envres("npm ci")                        # a different signature is not memoized
        assert r._heal_or_degrade_env(wp(3), None, co, True, sigB, ()).mode != "environment-degraded", \
            "a different signature still gets the recurrence tolerance"
        print("  PASS (memo generalizes same signature on first sight; different signature tolerated; classifier stack-agnostic)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_env_routing_and_persistent_memo() -> None:
    """An environment-class failure is OWNED by the env-degrade lane, not the spec-feasibility debate:
    _spec_debate_trigger suppresses it even when the failure text carries an infeasibility signature, so a
    host/build gap is never mis-attributed to the spec and looped on. And the degrade decision PERSISTS:
    each environment-degraded DEC carries its [env-key=...], so a FRESH runner (a restart) seeds the memo
    from the decisions log and fast-degrades the same signature on first sight -- decided once, never
    re-litigated, even across restarts."""
    print("\n=== check: env failures bypass the spec-debate; degrade decision persists across restarts ===")
    import re
    from types import SimpleNamespace
    from agent_supervisor import validate
    tmp = tempfile.mkdtemp(prefix="ddr-envroute-")
    try:
        VR, LR = validate.ValidationResult, validate.LaneResult
        grpc = VR(ok=False, mode="full", lanes=[LR("infra-harness", False, exit_code=1, detail=(
            "+ uv sync --locked --all-extras --dev\nFAILED_COMMAND=uv sync --locked --all-extras --dev\n"
            "could not find a version that satisfies the requirement"))])
        proj = _setup(tmp); cfg = _load(proj, _config(tmp)); os.makedirs(cfg.runner_root, exist_ok=True)
        cfg.ai_self_heal = False
        cfg.env_degrade_after = 1                       # degrade on the first env failure (no transient tolerance)
        r1 = DevRunner(cfg, Notifier(cfg))
        r1.infra_spec = SimpleNamespace(ignore=[], command=["uv", "sync"])

        # routing: an env-class failure must NOT trigger the spec-debate, even with an infeasibility sign.
        wp1 = SimpleNamespace(id="TK-1", wp_class="SCHEMA", fields={}, lanes=[],
                              artifact_paths=lambda: ["schemas/x.json"])
        r1._recent_failure_text = lambda _id: "could not find a version that satisfies"   # an infeasibility sign
        r1._fail_was_env = {}
        assert r1._spec_debate_trigger(wp1) is not None, "an infeasibility-sign failure should trigger a debate"
        r1._fail_was_env = {"TK-1": True}
        assert r1._spec_debate_trigger(wp1) is None, "an ENV-class failure must NOT trigger a spec debate"

        # a degrade writes a DEC carrying the [env-key=...] (delimiter-safe).
        co = os.path.join(tmp, "checkout"); os.makedirs(os.path.join(co, "schemas"))
        open(os.path.join(co, "schemas", "x.json"), "w", encoding="utf-8").write("{}")
        deg = r1._heal_or_degrade_env(wp1, None, co, True, grpc, ())
        assert deg.mode == "environment-degraded", f"an env failure degrades (got {deg.mode})"
        body = open(r1._decisions_path(), encoding="utf-8").read()
        keys = re.findall(r"\[env-key=([^\]]+)\]", body)
        assert keys and "]" not in keys[0], "the env-degraded DEC carries a delimiter-safe [env-key=...]"

        # persistence: a FRESH runner (restart) seeds the memo from the DEC and fast-degrades the SAME signature.
        r2 = DevRunner(cfg, Notifier(cfg))
        r2.infra_spec = SimpleNamespace(ignore=[], command=["uv", "sync"])
        assert keys[0] in r2._ensure_env_memo(), "a fresh runner seeds the degraded signature from the DECs"
        wp2 = SimpleNamespace(id="TK-2", wp_class="SCHEMA", fields={}, lanes=[],
                              artifact_paths=lambda: ["schemas/x.json"])
        deg2 = r2._heal_or_degrade_env(wp2, None, co, True, grpc, ())
        assert deg2.mode == "environment-degraded", "the same signature degrades on first sight after restart"
        assert getattr(r2, "_env_fail_counts", {}).get("TK-2", 0) == 0, \
            "memoized fast-path: a new package degrades without starting a rework counter"
        print("  PASS (env bypasses spec-debate; DEC carries env-key; fresh runner seeds memo + fast-degrades)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_timeout_is_environment() -> None:
    """A TIMEOUT or SIGKILL/OOM is host capacity, not a code defect: it classifies as environment via exit
    124/137 OR a generic timeout/OOM message (NOT just the GNU 124 convention -- so a tool's own deadline,
    e.g. Go test exit 2 'test timed out', is caught too), and it DEGRADES ON FIRST occurrence (no second
    full timeout window), while an ordinary env failure still gets the normal recurrence tolerance. The
    build/test harness timeout is independently configurable from agent turns."""
    print("\n=== check: timeout/OOM is environment-class + degrades on first occurrence ===")
    from types import SimpleNamespace
    from agent_supervisor import validate
    VR, LR = validate.ValidationResult, validate.LaneResult
    def res(code=1, detail="<output>"):
        return VR(ok=False, mode="full", lanes=[LR("infra-harness", False, exit_code=code, detail=detail)])
    # classification across tools: our 124, a SIGKILL/OOM 137, and tool-internal timeout/OOM TEXT (any code).
    assert validate.is_environment_failure(res(124, "timed out after 3600s")), "our synthetic 124 timeout is env"
    assert validate.is_environment_failure(res(137, "Killed")), "a SIGKILL/OOM-kill (137) is env"
    assert validate.is_environment_failure(res(2, "panic: test timed out after 10m0s")), "Go test timeout (exit 2) is env via text"
    assert validate.is_environment_failure(res(1, "grpc: context deadline exceeded")), "deadline-exceeded is env via text"
    assert validate.is_environment_failure(res(1, "Container OOMKilled")), "an OOM kill is env via text"
    assert not validate.is_environment_failure(res(1, "AssertionError: 1 != 2")), "a genuine assertion failure is NOT env"

    tmp = tempfile.mkdtemp(prefix="ddr-timeout-")
    try:
        proj = _setup(tmp); cfg = _load(proj, _config(tmp)); os.makedirs(cfg.runner_root, exist_ok=True)
        cfg.ai_self_heal = False
        cfg.env_degrade_after = 2                       # ordinary env failures tolerate one rework first...
        co = os.path.join(tmp, "checkout"); os.makedirs(os.path.join(co, "schemas"))
        open(os.path.join(co, "schemas", "x.json"), "w", encoding="utf-8").write("{}")
        wp = SimpleNamespace(id="TK-1", wp_class="SCHEMA", fields={}, lanes=[], artifact_paths=lambda: ["schemas/x.json"])
        r = DevRunner(cfg, Notifier(cfg)); r.infra_spec = SimpleNamespace(ignore=[], command=["x"])
        # ...but a TIMEOUT degrades on the FIRST occurrence (an hour is already far past 'transient').
        deg = r._heal_or_degrade_env(wp, None, co, True, res(124, "timed out after 3600s"), ())
        assert deg.mode == "environment-degraded", "a timeout degrades on first occurrence despite env_degrade_after=2"
        # contrast: an ordinary (non-timeout) env failure still reworks once before degrading at env_degrade_after=2.
        r2 = DevRunner(cfg, Notifier(cfg)); r2.infra_spec = SimpleNamespace(ignore=[], command=["x"])
        wp2 = SimpleNamespace(id="TK-2", wp_class="SCHEMA", fields={}, lanes=[], artifact_paths=lambda: ["schemas/x.json"])
        nondeg = r2._heal_or_degrade_env(wp2, None, co, True,
                                         res(1, "FAILED_COMMAND=uv sync\ncould not find a version that satisfies"), ())
        assert nondeg.mode != "environment-degraded", "an ordinary env failure still gets one rework before degrading"
        # the harness timeout is independently configurable from agent turns.
        assert r._harness_timeout() == cfg.turn_timeout_sec, "harness timeout inherits turn_timeout_sec by default"
        cfg.harness_timeout_sec = 120
        assert r._harness_timeout() == 120, "cfg.harness_timeout_sec overrides when set"
        print("  PASS (124/137/timeout-text -> env; timeout degrades on first; ordinary env tolerates one; harness timeout configurable)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_harness_truncation_preserves_markers() -> None:
    """A noisy command (e.g. a dependency BUILD flooding stderr) must not bury the harness's own result
    markers: run_harness preserves FAILED_COMMAND= even past the 12000-char output cap, so a provisioning
    failure stays environment-class instead of being misread as a code failure when the marker is truncated
    out. (Regression: a real grpcio build flooded the tail and dropped FAILED_COMMAND=uv sync, so the
    failure fell through to the spec-debate instead of the env-degrade lane.)"""
    print("\n=== check: harness preserves FAILED_COMMAND through truncation (env classification survives) ===")
    from types import SimpleNamespace
    from agent_supervisor import infra, validate
    orig = infra._run
    try:
        # _run concatenates stdout+stderr; the harness markers (stdout) precede a huge build-error tail.
        big = ("+ uv sync --locked --all-extras --dev\nFAILED_COMMAND=uv sync --locked --all-extras --dev\n"
               "FAILED_EXIT=1\nVALIDATION_RESULT=FAIL\n" + ("error: failed to build grpcio (cl.exe)\n" * 2000))
        assert "FAILED_COMMAND=uv sync" not in big[-12000:], "precondition: the marker is past the cap (truncated naively)"
        infra._run = lambda cmd, cwd, timeout: (1, big)
        spec = SimpleNamespace(command=["python", "-c", "harness"], cwd=".",
                               summary_regex=r"VALIDATION_RESULT=(\w+)", pass_token="PASS",
                               summary_json="", name="t")
        vr = infra.run_harness(spec, "/tmp", 60, True)
        d = vr.lanes[0].detail
        assert "FAILED_COMMAND=uv sync" in d, "FAILED_COMMAND marker must survive truncation"
        assert len(d) <= 12200, f"detail stays bounded (got {len(d)})"
        assert not vr.ok, "a harness with VALIDATION_RESULT=FAIL is a failure"
        assert validate.is_environment_failure(vr), "a provisioning failure stays env-class despite a flooded build tail"
        print("  PASS (FAILED_COMMAND preserved through truncation; provisioning failure classified env)")
    finally:
        infra._run = orig


def check_ai_heal_one_shot() -> None:
    """ai_self_heal is SELF-LIMITING: it attempts the AI env-repair at most ONCE per signature. If that
    single attempt does not clear the environment, the signature is marked spent and the runner falls back
    to deterministic degrade (no more AI turns) -- so a structurally-unfixable environment can never trigger
    an endless / hours-long AI-heal loop, and the resolution stays fully human-free. A later package with the
    same signature degrades from the memo without invoking the AI heal at all."""
    print("\n=== check: ai_self_heal is one-shot, then deterministic degrade (no endless loop) ===")
    from types import SimpleNamespace
    from agent_supervisor import validate
    tmp = tempfile.mkdtemp(prefix="ddr-aishot-")
    try:
        VR, LR = validate.ValidationResult, validate.LaneResult
        grpc = VR(ok=False, mode="full", lanes=[LR("infra-harness", False, exit_code=1, detail=(
            "+ uv sync --locked --all-extras --dev\nFAILED_COMMAND=uv sync --locked --all-extras --dev\n"
            "could not build grpcio"))])
        proj = _setup(tmp); cfg = _load(proj, _config(tmp)); os.makedirs(cfg.runner_root, exist_ok=True)
        cfg.ai_self_heal = True
        cfg.env_degrade_after = 2                       # would normally tolerate a rework before degrading...
        co = os.path.join(tmp, "checkout"); os.makedirs(os.path.join(co, "schemas"))
        open(os.path.join(co, "schemas", "x.json"), "w", encoding="utf-8").write("{}")
        r = DevRunner(cfg, Notifier(cfg)); r.infra_spec = SimpleNamespace(ignore=[], command=["uv", "sync"])
        heal_calls = []
        r._ai_env_heal = lambda *a, **k: (heal_calls.append(1), False)[1]   # one attempt; never clears
        wp1 = SimpleNamespace(id="TK-1", wp_class="SCHEMA", fields={}, lanes=[], artifact_paths=lambda: ["schemas/x.json"])
        # ...but the failed AI-heal SHOT spends the signature -> degrade immediately (no second AI turn).
        deg = r._heal_or_degrade_env(wp1, None, co, True, grpc, ())
        assert deg.mode == "environment-degraded", f"a spent AI-heal must fall back to degrade (got {deg.mode})"
        assert len(heal_calls) == 1, f"AI-heal must run exactly ONCE for the signature (got {len(heal_calls)})"
        # a later package with the SAME signature degrades from the memo -- AI-heal never invoked again.
        wp2 = SimpleNamespace(id="TK-2", wp_class="SCHEMA", fields={}, lanes=[], artifact_paths=lambda: ["schemas/x.json"])
        deg2 = r._heal_or_degrade_env(wp2, None, co, True, grpc, ())
        assert deg2.mode == "environment-degraded", "same signature still degrades"
        assert len(heal_calls) == 1, "the spent/memoized signature must NOT invoke the AI heal again"
        # CONFIGURABLE: cfg.ai_self_heal_attempts=2 -> AI-heal runs TWICE (reworking between) before the
        # signature is spent and degrades. A fresh runner + a DIFFERENT signature so the memo can't short it.
        cfg.ai_self_heal_attempts = 2
        r2 = DevRunner(cfg, Notifier(cfg)); r2.infra_spec = SimpleNamespace(ignore=[], command=["npm", "ci"])
        calls2 = []
        r2._ai_env_heal = lambda *a, **k: (calls2.append(1), False)[1]
        grpcB = VR(ok=False, mode="full", lanes=[LR("infra-harness", False, exit_code=1, detail=(
            "+ npm ci\nFAILED_COMMAND=npm ci\ncould not build native module"))])     # a DIFFERENT signature
        co2 = os.path.join(tmp, "co2"); os.makedirs(os.path.join(co2, "schemas"))
        open(os.path.join(co2, "schemas", "x.json"), "w", encoding="utf-8").write("{}")
        wpA = SimpleNamespace(id="TK-9", wp_class="SCHEMA", fields={}, lanes=[], artifact_paths=lambda: ["schemas/x.json"])
        first = r2._heal_or_degrade_env(wpA, None, co2, True, grpcB, ())     # shot 1/2 -> rework (not degrade)
        assert first.mode != "environment-degraded" and len(calls2) == 1, "shot 1/2 reworks, not degrade"
        second = r2._heal_or_degrade_env(wpA, None, co2, True, grpcB, ())    # shot 2/2 -> spent -> degrade
        assert second.mode == "environment-degraded" and len(calls2) == 2, "shot 2/2 spends -> degrade"
        print("  PASS (default 1 shot -> degrade + memo; configured 2 shots -> two attempts then degrade)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_spec_debate_skips_persisted_env_failure() -> None:
    """The spec-feasibility gate recognizes an ENVIRONMENT failure even on the FIRST drive after a RESTART
    (when the in-memory flag is empty) by consulting the PERSISTED last validation -- so an env failure is
    never mis-routed to the spec-debate just because the process restarted. (Regression: after a restart,
    AEG-0301's grpcio failure kept reaching the spec-debate because _fail_was_env was in-memory only.)"""
    print("\n=== check: spec-debate skips a PERSISTED env failure across restart ===")
    import json
    from types import SimpleNamespace
    tmp = tempfile.mkdtemp(prefix="ddr-persistenv-")
    try:
        proj = _setup(tmp); cfg = _load(proj, _config(tmp)); os.makedirs(cfg.validation_dir, exist_ok=True)
        def save(wp_id, detail, exit_code=1):
            with open(os.path.join(cfg.validation_dir, f"{wp_id}.json"), "w", encoding="utf-8") as fh:
                json.dump({"ok": False, "mode": "full", "lanes": [
                    {"name": "infra-harness", "ok": False, "skipped": False,
                     "detail": detail, "exit_code": exit_code}]}, fh)
        wp = SimpleNamespace(id="TK-1", wp_class="SCHEMA", fields={}, lanes=[], artifact_paths=lambda: [])
        # a FRESH runner (empty in-memory flag) reads the PERSISTED provisioning failure and classifies env.
        save("TK-1", "FAILED_COMMAND=uv sync --locked --all-extras --dev\ncould not build grpcio")
        r = DevRunner(cfg, Notifier(cfg))
        assert r._last_failure_was_env("TK-1") is True, "a persisted provisioning failure is env across restart"
        assert r._spec_debate_trigger(wp) is None, "an env failure must NOT trigger the spec-debate after restart"
        # a persisted GENUINE (test) failure is not env -> the gate does not suppress the debate.
        save("TK-2", "AssertionError: 1 != 2\n1 failed")
        r2 = DevRunner(cfg, Notifier(cfg))
        assert r2._last_failure_was_env("TK-2") is False, "a persisted genuine test failure is NOT env"
        # the in-memory classification wins when present.
        r2._fail_was_env = {"TK-2": True}
        assert r2._last_failure_was_env("TK-2") is True, "in-memory classification takes precedence"
        print("  PASS (persisted env failure recognized across restart; genuine not; in-memory precedence)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_kill_process_tree() -> None:
    """A timed-out turn must force-kill the agent AND its descendants (so a wedged grandchild like `uv`
    can't keep the turn alive) and RETURN -- the driver captures to files (not inherited pipes) so the
    timeout never hangs in pipe-drain. _kill_process_tree does the tree-kill: taskkill /F /T on Windows, a
    process-group kill on POSIX. This is the guard against the heal-turn wedge that froze the runner for an
    hour (the timeout fired but subprocess.run hung draining a pipe the grandchild held open)."""
    print("\n=== check: a timed-out turn force-kills the process tree (no wedge) ===")
    import subprocess, sys, time
    from agent_supervisor.agents import _kill_process_tree
    parent_src = ("import subprocess, sys, time; "
                  "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)']); "
                  "time.sleep(120)")
    kw = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if os.name != "nt":
        kw["start_new_session"] = True           # own process group so the POSIX killpg reaches the tree
    proc = subprocess.Popen([sys.executable, "-c", parent_src], **kw)
    try:
        time.sleep(1.5)                          # let the grandchild spawn -> a real 2-level tree
        t0 = time.time()
        _kill_process_tree(proc)
        try:
            proc.communicate(timeout=15)
        except Exception:
            pass
        dt = time.time() - t0
        assert dt < 15, f"tree-kill must return promptly, never hang (took {dt:.1f}s)"
        assert proc.poll() is not None, "the agent process must be dead after the tree-kill"
        print("  PASS (tree-kill terminates the agent + descendants and returns without hanging)")
    finally:
        try:
            _kill_process_tree(proc)
        except Exception:
            pass


def check_skip_harness_reprobe() -> None:
    """env_reprobe_every makes a SYSTEMICALLY broken environment fast: once a signature has degraded THIS
    run, the runner SKIPS the doomed harness for later packages and degrades them directly, RE-PROBING with
    the real harness every Nth package to catch a recovered environment. 0 (default) never skips; an empty
    memo never skips (the harness must run first to LEARN the signature). Skipping loses no test coverage --
    a provisioning failure means the package's own tests never ran anyway, only the futile build is skipped."""
    print("\n=== check: skip-harness-on-memo with configurable re-probe ===")
    from types import SimpleNamespace
    tmp = tempfile.mkdtemp(prefix="ddr-reprobe-")
    try:
        proj = _setup(tmp); cfg = _load(proj, _config(tmp))
        os.makedirs(cfg.runner_root, exist_ok=True); os.makedirs(cfg.validation_dir, exist_ok=True)
        co = os.path.join(tmp, "checkout"); os.makedirs(os.path.join(co, "schemas"))
        open(os.path.join(co, "schemas", "x.json"), "w", encoding="utf-8").write("{}")
        wp = SimpleNamespace(id="TK-1", wp_class="SCHEMA", fields={}, lanes=[], artifact_paths=lambda: ["schemas/x.json"])
        SIG = {"uv sync --locked --all-extras --dev / could not build grpcio"}

        # OFF by default (0): even with a populated memo, the harness ALWAYS runs (never skip).
        cfg.env_reprobe_every = 0
        r0 = DevRunner(cfg, Notifier(cfg)); r0.infra_spec = SimpleNamespace(ignore=[], command=["uv", "sync"])
        r0._env_degraded_sigs = set(SIG); r0._env_memo_seeded = True
        assert all(r0._should_skip_harness(wp) is False for _ in range(5)), "env_reprobe_every=0 must never skip the harness"

        # ON (every 3rd): cnt 0 re-probes (runs real harness), 1&2 skip, 3 re-probes, ... -> 1-in-N runs.
        cfg.env_reprobe_every = 3
        r = DevRunner(cfg, Notifier(cfg)); r.infra_spec = SimpleNamespace(ignore=[], command=["uv", "sync"])
        r._env_degraded_sigs = set(SIG); r._env_memo_seeded = True
        pattern = [r._should_skip_harness(wp) for _ in range(7)]
        assert pattern == [False, True, True, False, True, True, False], f"re-probe cadence wrong: {pattern}"
        assert pattern.count(False) == 3 and pattern.count(True) == 4, "exactly 1-in-N must re-probe, the rest skip"

        # EMPTY memo: never skip even when enabled (must run the harness to LEARN the signature first).
        r2 = DevRunner(cfg, Notifier(cfg)); r2.infra_spec = SimpleNamespace(ignore=[], command=["uv", "sync"])
        r2._env_degraded_sigs = set(); r2._env_memo_seeded = True
        assert r2._should_skip_harness(wp) is False, "an empty memo must run the harness (learn the signature)"

        # the skip path degrades WITHOUT running the harness; the existence+scope check still applies.
        deg = r._degrade_env_directly(wp, None, co, True, ())
        assert deg.mode == "environment-degraded", f"skip path must degrade (got {deg.mode})"
        assert deg.ok, "declared artifact exists -> degraded validation passes by existence+scope"
        assert "env-skip" in open(cfg.runlog_path, encoding="utf-8").read(), "the harness skip is logged"
        print("  PASS (0=never skip; every-Nth re-probes; empty memo runs; skip degrades by existence)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_transient_block_requeues_on_resume() -> None:
    """A package BLOCKED for a TRANSIENT/external reason (reviewer or agent unavailable, quota / session
    limit) is auto-REQUEUED on the next resume, so the run SELF-HEALS once the condition clears -- no human
    edit. A genuinely blocked package (e.g. needs-upstream) stays blocked. (Regression: after a Claude
    session-limit review-fault, AEG-0308 stayed `blocked` and stranded the scheduler at needs-human even
    after the quota reset.)"""
    print("\n=== check: a transient block self-heals (requeued) on resume ===")
    from agent_supervisor import command_center as ccmod
    from agent_supervisor.state import LedgerEvent, append_event
    tmp = tempfile.mkdtemp(prefix="ddr-reblock-")
    try:
        cc_text = (
            "# Backlog\n\n"
            "```wp\nid: TK-Q\nclass: CODE\ntitle: quota-blocked\nstatus: blocked\n"
            "review_rework_ledger: []\ndepends_on: []\nartifacts:\n  - src/q.py\nacceptance:\n  - works\n```\n\n"
            "```wp\nid: TK-U\nclass: CODE\ntitle: genuinely blocked\nstatus: blocked\n"
            "review_rework_ledger: []\ndepends_on: []\nartifacts:\n  - src/u.py\nacceptance:\n  - works\n```\n")
        ccp = os.path.join(tmp, "backlog.md")
        open(ccp, "w", encoding="utf-8", newline="\n").write(cc_text)
        proj = _setup(tmp); cfg = _load(proj, _config(tmp))
        os.makedirs(cfg.runner_root, exist_ok=True); os.makedirs(cfg.ledgers_dir, exist_ok=True)
        cfg.command_center_path = ccp
        r = DevRunner(cfg, Notifier(cfg))
        ev = lambda reason: LedgerEvent(kind="block", turn_seq=0, role="runner", agent_id="runner",
                                        vendor=None, next_status="blocked", reason=reason)
        append_event(cfg.ledgers_dir, "TK-Q", ev("review-unavailable"))   # TRANSIENT (quota/session)
        append_event(cfg.ledgers_dir, "TK-U", ev("needs-upstream"))       # genuine
        r._reconcile(ccmod.parse(cc_text))
        after = ccmod.parse(open(cfg.command_center_path, encoding="utf-8").read())
        assert after.by_id["TK-Q"].status in ("not-started", "in-rework"), \
            f"a transient (review-unavailable) block must be requeued, got {after.by_id['TK-Q'].status}"
        assert after.by_id["TK-U"].status == "blocked", \
            f"a genuine (needs-upstream) block must stay blocked, got {after.by_id['TK-U'].status}"
        print("  PASS (review-unavailable/quota -> requeued on resume; needs-upstream -> stays blocked)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_terminal_gate_closure_self_heal() -> None:
    """A terminal gate must transitively reach every non-superseded leaf. When the runner synthesizes a
    package (e.g. a foundation) after the backlog was authored, that package is an unreachable leaf and the
    load-time closure check fails. The runner self-heals by WIRING the omitted leaf into the gate's
    depends_on (records a DEC, emits the corrected backlog) instead of halting needs-human -- the closure
    dimension of the self-resolving ladder, the complement of foundation synthesis. Graph-only ->
    language-agnostic; the text surgery touches only the gate block and handles both list forms."""
    print("\n=== check: terminal-gate closure self-heal (wire an omitted leaf) ===")
    from agent_supervisor import command_center as ccmod
    from agent_supervisor.runner import _add_gate_deps_in_cc_text
    tmp = tempfile.mkdtemp(prefix="ddr-gateheal-")
    try:
        cc_text = (
            "# Backlog\n\n"
            "```wp\nid: TK-BASE\nclass: CODE\ntitle: base\nstatus: not-started\n"
            "review_rework_ledger: []\ndepends_on: []\nartifacts:\n  - src/base.py\n"
            "acceptance:\n  - works\neffort_estimation: S\n```\n\n"
            "```wp\nid: TK-LEAF\nclass: CODE\ntitle: leaf\nstatus: not-started\n"
            "review_rework_ledger: []\ndepends_on: [TK-BASE]\nartifacts:\n  - src/leaf.py\n"
            "acceptance:\n  - works\neffort_estimation: S\n```\n\n"
            "```wp\nid: TK-TERMINAL\nclass: GATE\ntitle: terminal gate\nstatus: not-started\n"
            "review_rework_ledger: []\ndepends_on: [TK-LEAF]\nterminal_gate: true\n"
            "artifacts:\n  - note: terminal validation only\nacceptance:\n  - all leaves covered\n```\n\n"
            "```wp\nid: TK-FLOOR\nclass: FOUNDATION\ntitle: orphan foundation\nstatus: finalized\n"
            "review_rework_ledger: []\ndepends_on: []\nartifacts:\n  - src/__init__.py\n"
            "acceptance:\n  - exists\n```\n"
        )
        ccp = os.path.join(tmp, "backlog.md")
        open(ccp, "w", encoding="utf-8", newline="\n").write(cc_text)
        proj = _setup(tmp)
        cfg = _load(proj, _config(tmp))
        os.makedirs(cfg.runner_root, exist_ok=True)
        cfg.command_center_path = ccp
        r = DevRunner(cfg, Notifier(cfg))
        model = ccmod.parse(cc_text)
        errs = model.validate()
        assert any("terminal gate closure omits" in e and "TK-FLOOR" in e for e in errs), \
            f"expected a terminal-gate closure error naming TK-FLOOR, got {errs}"
        plan = r._plan_gate_closure_repairs(model)
        assert plan == {"TK-TERMINAL": ["TK-FLOOR"]}, f"plan should wire TK-FLOOR into the gate, got {plan}"
        model2, changed = r._apply_gate_closure_repairs(model)
        assert changed, "closure repair should report a change"
        rem = model2.validate()
        assert rem == [], f"closure self-heal must clear all errors, remaining: {rem}"
        gate = next(p for p in model2.packages if p.id == "TK-TERMINAL")
        assert "TK-FLOOR" in gate.depends_on and "TK-LEAF" in gate.depends_on, \
            f"gate depends_on must now include both leaves, got {gate.depends_on}"
        assert os.path.isfile(os.path.join(cfg.runner_root, "command-center.repaired.md")), \
            "corrected backlog emitted as an artifact"
        dp = r._decisions_path()
        assert os.path.isfile(dp) and "terminal-gate-closure" in open(dp, encoding="utf-8").read(), \
            "a closure spec-decision (DEC) is recorded"
        # text surgery: inline depends_on extended in order; non-target blocks untouched.
        t2 = _add_gate_deps_in_cc_text(cc_text, {"TK-TERMINAL": ["TK-FLOOR"]})
        m2 = ccmod.parse(t2)
        assert next(p for p in m2.packages if p.id == "TK-TERMINAL").depends_on == ["TK-LEAF", "TK-FLOOR"], \
            "gate's inline depends_on extended in order"
        assert next(p for p in m2.packages if p.id == "TK-LEAF").depends_on == ["TK-BASE"], \
            "non-target blocks are untouched"
        # block-list depends_on form is handled too.
        blk = ("```wp\nid: G\nclass: GATE\ntitle: g\nstatus: not-started\nreview_rework_ledger: []\n"
               "depends_on:\n  - A\nterminal_gate: true\nartifacts:\n  - note: x\nacceptance:\n  - y\n```\n")
        assert next(p for p in ccmod.parse(_add_gate_deps_in_cc_text(blk, {"G": ["B"]})).packages
                    if p.id == "G").depends_on == ["A", "B"], "block-list depends_on extended too"
        # idempotent: once the closure holds, a re-apply is a no-op.
        _again, changed2 = r._apply_gate_closure_repairs(model2)
        assert not changed2, "no further repair once the closure holds"
        print("  PASS (closure error -> gate wired to omitted leaf; DEC + corrected backlog; idempotent; both forms)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_units() -> None:
    print("\n=== check: watch preamble + ratio-by-vendor ===")
    from agent_supervisor import agents
    import importlib
    run_mod = importlib.import_module("run")
    tmp = tempfile.mkdtemp(prefix="ddr-units-")
    try:
        proj = _setup(tmp)
        cfg = _load(proj, _config(tmp))
        model = _parse_cc(cfg)
        wp = model.packages[0]
        ag = cfg.agent("codex")
        ag.driver = "watch"   # force watch mode for the prompt
        baton = DevBaton(run_slug=cfg.run_slug, run_id="r", turn_seq=1, active_agent="codex",
                         vendor="openai", role="implementer", phase="awaiting-output",
                         project_root=cfg.project_root, canonical_root=cfg.implementation_root,
                         command_center_path=cfg.command_center_path, work_package_id=wp.id,
                         work_package_class=wp.wp_class, baseline_rev="b",
                         drop_box="/d", worktree_path="/w")
        prompt = agents.build_implementer_prompt(cfg, ag, baton, wp, "skills.")
        assert "STANDING WATCH" in prompt and cfg.baton_path in prompt, \
            "watch preamble missing from a watch-driver prompt"
        ag.driver = "cli"
        cli_prompt = agents.build_implementer_prompt(cfg, ag, baton, wp, "skills.")
        assert "STANDING WATCH" not in cli_prompt, "cli prompt should not carry a watch preamble"

        # legacy ratio aliases: a RENAMED codex agent still gets weighted by vendor.
        cfg2 = _load(proj, _config(tmp))
        cfg2.agents[0].name = "gpt5-pro"   # rename the openai agent
        run_mod._apply_ratios(cfg2, [], 6, 3)
        assert cfg2.agent_ratio.get("gpt5-pro") == 6, \
            f"renamed codex not weighted by vendor: {cfg2.agent_ratio}"
        assert cfg2.agent_ratio.get("claude") == 3, "claude not weighted"
        # generic --ratio NAME=WEIGHT keys on the configured agent name (any agent, repeatable/CSV).
        cfg2.agent_ratio.clear()
        run_mod._apply_ratios(cfg2, ["gpt5-pro=7,claude=2"], None, None)
        assert cfg2.agent_ratio == {"gpt5-pro": 7, "claude": 2}, \
            f"generic --ratio NAME=WEIGHT failed: {cfg2.agent_ratio}"
        print("  PASS (watch preamble present/absent by driver; legacy ratio by vendor; generic --ratio by name)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run_skills_attestation() -> None:
    print("\n=== scenario: skills_attestation ===")
    tmp = tempfile.mkdtemp(prefix="ddr-attest-")
    os.environ["MOCK_ONESHOT_DIR"] = os.path.join(tmp, "oneshot")
    try:
        proj = _setup(tmp)
        sk = os.path.join(proj, ".claude", "skills", "cpp")
        os.makedirs(sk, exist_ok=True)
        with open(os.path.join(sk, "SKILL.md"), "w", encoding="utf-8") as fh:
            fh.write("---\nname: cpp\n---\n\n# C++ Skill\n\n"
                     "Document every public API with Doxygen block comments and use RAII.\n")
        cfg = _load(proj, _config(tmp, skills=True))
        result = DevRunner(cfg, Notifier(cfg)).run(max_turns=200)
        runlog = open(cfg.runlog_path, encoding="utf-8").read() if os.path.isfile(cfg.runlog_path) else ""
        model = _parse_cc(cfg); fin, tot = model.counts()
        assert result == "complete", f"expected complete, got {result}"
        assert (fin, tot) == (6, 6), f"expected 6/6, got {fin}/{tot}"
        assert "workspace=" in runlog, "skills were not detected/active"
        assert "skill attestation failed" not in runlog, "correct attestation should not rework"
        print(f"  PASS (skills_attestation: agents attested + verified; {fin}/{tot} finalized)")
    finally:
        os.environ.pop("MOCK_ONESHOT_DIR", None)
        shutil.rmtree(tmp, ignore_errors=True)


def run_skills_attestation_enforced() -> None:
    print("\n=== scenario: skills_attestation_enforced ===")
    os.environ["MOCK_BAD_ATTEST"] = "MINI-0010-FUNC"
    tmp = tempfile.mkdtemp(prefix="ddr-attest2-")
    os.environ["MOCK_ONESHOT_DIR"] = os.path.join(tmp, "oneshot")
    try:
        proj = _setup(tmp)
        sk = os.path.join(proj, ".claude", "skills", "cpp")
        os.makedirs(sk, exist_ok=True)
        with open(os.path.join(sk, "SKILL.md"), "w", encoding="utf-8") as fh:
            fh.write("# C++ Skill\nDocument every public API with Doxygen block comments.\n")
        cfg = _load(proj, _config(tmp, skills=True))
        result = DevRunner(cfg, Notifier(cfg)).run(max_turns=200)
        runlog = open(cfg.runlog_path, encoding="utf-8").read() if os.path.isfile(cfg.runlog_path) else ""
        model = _parse_cc(cfg); fin, tot = model.counts()
        assert result == "complete", f"expected complete, got {result}"
        assert (fin, tot) == (6, 6), f"expected 6/6, got {fin}/{tot}"
        assert "skill attestation failed" in runlog, "expected a skills-attestation rework"
        print(f"  PASS (skills_attestation_enforced: bogus quote reworked then recovered; {fin}/{tot})")
    finally:
        for _k in ("MOCK_BAD_ATTEST", "MOCK_ONESHOT_DIR"):
            os.environ.pop(_k, None)
        shutil.rmtree(tmp, ignore_errors=True)


def run_reviewer_attestation_soft() -> None:
    """A reviewer that returns a WELL-FORMED verdict but omits skills attestation must NOT block the
    package by default -- the verdict is honored and a warning logged (never-human ethos). With
    attestation_blocks=True the old hard gate returns: the review faults and the package blocks."""
    print("\n=== scenario: reviewer attestation soften ===")
    os.environ["MOCK_REVIEWER_NO_ATTEST"] = "MINI-0010-FUNC"
    # default (soft): a missing reviewer attestation is accepted with a warning, never blocks.
    tmp = tempfile.mkdtemp(prefix="ddr-attsoft-")
    os.environ["MOCK_ONESHOT_DIR"] = os.path.join(tmp, "oneshot")
    try:
        proj = _setup(tmp)
        sk = os.path.join(proj, ".claude", "skills", "cpp")
        os.makedirs(sk, exist_ok=True)
        open(os.path.join(sk, "SKILL.md"), "w", encoding="utf-8").write("# C++ Skill\nUse RAII and Doxygen.\n")
        cfg = _load(proj, _config(tmp, skills=True))
        result = DevRunner(cfg, Notifier(cfg)).run(max_turns=200)
        runlog = open(cfg.runlog_path, encoding="utf-8").read() if os.path.isfile(cfg.runlog_path) else ""
        fin, tot = _parse_cc(cfg).counts()
        assert result == "complete", f"soft default should complete, got {result}"
        assert (fin, tot) == (6, 6), f"missing reviewer attestation must not block; got {fin}/{tot}"
        assert "skills-attestation missing" in runlog, "expected the attestation warning"
        assert "review-unavailable" not in runlog, "must not block on a missing reviewer attestation by default"
        print(f"  PASS soft: reviewer attestation warned + accepted; {fin}/{tot} finalized")
    finally:
        os.environ.pop("MOCK_ONESHOT_DIR", None)
        shutil.rmtree(tmp, ignore_errors=True)

    # opt-in hard gate: attestation_blocks=True restores the fault -> the package blocks (review-unavailable).
    tmp2 = tempfile.mkdtemp(prefix="ddr-atthard-")
    os.environ["MOCK_ONESHOT_DIR"] = os.path.join(tmp2, "oneshot")
    try:
        proj = _setup(tmp2)
        sk = os.path.join(proj, ".claude", "skills", "cpp")
        os.makedirs(sk, exist_ok=True)
        open(os.path.join(sk, "SKILL.md"), "w", encoding="utf-8").write("# C++ Skill\nUse RAII and Doxygen.\n")
        cfg = _load(proj, _config(tmp2, skills=True))
        cfg.attestation_blocks = True
        result = DevRunner(cfg, Notifier(cfg)).run(max_turns=200)
        runlog = open(cfg.runlog_path, encoding="utf-8").read() if os.path.isfile(cfg.runlog_path) else ""
        fin, tot = _parse_cc(cfg).counts()
        assert result != "complete", f"hard gate should not complete with a non-attesting reviewer, got {result}"
        assert fin < tot, f"the non-attesting package should be blocked; got {fin}/{tot}"
        assert "review-unavailable" in runlog or "trusted verdict" in runlog, "expected a hard attestation block"
        print(f"  PASS hard: attestation_blocks=True blocked the package; {fin}/{tot} finalized")
    finally:
        for _k in ("MOCK_REVIEWER_NO_ATTEST", "MOCK_ONESHOT_DIR"):
            os.environ.pop(_k, None)
        shutil.rmtree(tmp2, ignore_errors=True)


def run_reviewer_attestation_weighted() -> None:
    """A well-formed but UN-attested approval counts as a FRACTION of a reviewer (0.25), so a package
    finalizing on un-attested reviews needs proportionally more of them -- but it still finalizes (no hard
    floor). With required_approvals=1 the un-attested package needs ~4 un-attested approvals to reach 1.0."""
    print("\n=== scenario: weighted (fractional) un-attested approvals ===")
    os.environ["MOCK_REVIEWER_NO_ATTEST"] = "MINI-0010-FUNC"
    tmp = tempfile.mkdtemp(prefix="ddr-attwt-")
    os.environ["MOCK_ONESHOT_DIR"] = os.path.join(tmp, "oneshot")
    try:
        proj = _setup(tmp)
        sk = os.path.join(proj, ".claude", "skills", "cpp")
        os.makedirs(sk, exist_ok=True)
        open(os.path.join(sk, "SKILL.md"), "w", encoding="utf-8").write("# C++ Skill\nUse RAII and Doxygen.\n")
        cfg = _load(proj, _config(tmp, skills=True, approvals=1))
        result = DevRunner(cfg, Notifier(cfg)).run(max_turns=300)
        runlog = open(cfg.runlog_path, encoding="utf-8").read() if os.path.isfile(cfg.runlog_path) else ""
        fin, tot = _parse_cc(cfg).counts()
        warns = runlog.count("skills-attestation missing")
        assert result == "complete", f"weighted un-attested should still finalize (no floor), got {result}"
        assert (fin, tot) == (6, 6), f"expected 6/6, got {fin}/{tot}"
        assert warns >= 4, f"un-attested approval must count as a fraction (>=4 at weight 0.25), saw {warns}"
        assert "review-unavailable" not in runlog, "fractional approvals must not block"
        print(f"  PASS (fractional un-attested approvals accumulated: {warns} to finalize; {fin}/{tot})")
    finally:
        for _k in ("MOCK_REVIEWER_NO_ATTEST", "MOCK_ONESHOT_DIR"):
            os.environ.pop(_k, None)
        shutil.rmtree(tmp, ignore_errors=True)


def check_attestation_unit() -> None:
    print("\n=== check: skills attestation verifier ===")
    from agent_supervisor import skills
    tmp = tempfile.mkdtemp(prefix="ddr-att-unit-")
    try:
        d = os.path.join(tmp, ".claude", "skills", "cpp")
        os.makedirs(d)
        open(os.path.join(d, "SKILL.md"), "w", encoding="utf-8").write(
            "# C++ Skill\nUse RAII and document with Doxygen everywhere.\n")
        good, _ = skills.verify_skill_attestation(
            tmp, ["cpp"], [{"name": "cpp", "quote": "document with Doxygen everywhere"}])
        assert good, "a valid verbatim quote must verify"
        bogus, errs = skills.verify_skill_attestation(
            tmp, ["cpp"], [{"name": "cpp", "quote": "this string is nowhere in the skill file"}])
        assert not bogus and errs, "a bogus quote must be rejected"
        missing, _ = skills.verify_skill_attestation(tmp, ["cpp"], [])
        assert not missing, "a missing attestation must be rejected"
        print("  PASS (valid quote accepted; bogus + missing rejected)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _review_approvals(cfg, wp_id):
    return sum(1 for ev in read_events(cfg.ledgers_dir, wp_id)
               if ev.get("kind") == "review" and ev.get("review_verdict") == "approved")


def run_two_approvals() -> None:
    """With required_approvals=2 every package must collect TWO approving reviews before it is
    finalized."""
    print("\n=== scenario: two_approvals ===")
    tmp = tempfile.mkdtemp(prefix="ddr-2appr-")
    os.environ["MOCK_ONESHOT_DIR"] = os.path.join(tmp, "oneshot")
    try:
        proj = _setup(tmp)
        cfg = _load(proj, _config(tmp, approvals=2))
        assert cfg.required_approvals == 2, "config did not parse required_approvals"
        result = DevRunner(cfg, Notifier(cfg)).run(max_turns=200)
        model = _parse_cc(cfg); fin, tot = model.counts()
        assert result == "complete", f"expected complete, got {result}"
        assert (fin, tot) == (6, 6), f"expected 6/6, got {fin}/{tot}"
        for p in model.packages:
            n = _review_approvals(cfg, p.id)
            assert n >= 2, f"{p.id} finalized with < 2 approving reviews ({n})"
        print(f"  PASS (two_approvals: every package needed 2 approving reviews; {fin}/{tot})")
    finally:
        os.environ.pop("MOCK_ONESHOT_DIR", None)
        shutil.rmtree(tmp, ignore_errors=True)


def check_reviewer_rotation() -> None:
    print("\n=== check: second-approval reviewer rotation ===")
    from agent_supervisor import review
    class _A:
        def __init__(self, name, vendor):
            self.name = name; self.vendor = vendor; self.roles = ["implementer", "reviewer"]
    class _Cfg:
        def __init__(self, agents, degraded=False):
            self._a = agents; self.allow_degraded_review = degraded
        def agent(self, n): return next(a for a in self._a if a.name == n)
        def agents_with_role(self, r): return [a for a in self._a if r in a.roles]
    w = lambda n: 1
    three = _Cfg([_A("codex", "openai"), _A("claude", "anthropic"), _A("gemini", "google")])
    r1, _ = review.select_reviewer(three, "codex", w)
    r2, _ = review.select_reviewer(three, "codex", w, exclude=[r1])
    assert r1 != "codex" and r2 not in ("codex", r1), \
        f"with 3 agents the 2nd approval should pick a different reviewer (got {r1!r}, {r2!r})"
    two = _Cfg([_A("codex", "openai"), _A("claude", "anthropic")])
    s1, _ = review.select_reviewer(two, "codex", w)
    s2, m2 = review.select_reviewer(two, "codex", w, exclude=[s1])
    assert s1 == "claude" and s2 == "codex", \
        f"with 2 agents the reviewers take turns: claude then codex (got {s1!r}, {s2!r})"
    assert m2 == review.MODE_SELF_REVIEW, f"a self-review must be tagged rotation-self-review (got {m2!r})"
    print("  PASS (3 agents -> distinct reviewers; 2 agents -> reviewers take turns incl. implementer)")


def check_review_ratio() -> None:
    print("\n=== check: review turns follow the ratio ===")
    from agent_supervisor import review
    from agent_supervisor.runner import dhondt_pick
    class _A:
        def __init__(self, name, vendor):
            self.name = name; self.vendor = vendor; self.roles = ["implementer", "reviewer"]
    class _Cfg:
        def __init__(self, agents):
            self._a = agents; self.allow_degraded_review = False
        def agent(self, n): return next(a for a in self._a if a.name == n)
        def agents_with_role(self, r): return [a for a in self._a if r in a.roles]
    cfg = _Cfg([_A("codex", "openai"), _A("claude", "anthropic"), _A("gemini", "google")])
    weights = {"codex": 1, "claude": 3, "gemini": 1}
    counts = {"codex": 0, "claude": 0, "gemini": 0}
    def choose(names):
        return dhondt_pick({n: weights.get(n, 1) for n in names}, counts, names) or (names[0] if names else None)
    picks = []
    for _ in range(8):                       # 8 first-reviews of codex-implemented packages
        r, _m = review.select_reviewer(cfg, "codex", lambda n: weights.get(n, 1), choose=choose)
        counts[r] = counts.get(r, 0) + 1
        picks.append(r)
    assert "codex" not in picks, "review #1 must stay cross-vendor (never the implementer)"
    assert picks.count("claude") > picks.count("gemini"), \
        f"claude (weight 3) should review more than gemini (weight 1): {picks}"
    print(f"  PASS (claude {picks.count('claude')} : gemini {picks.count('gemini')} reviews, by ratio)")


def check_global_call_ratio() -> None:
    """ratio_scope='all': the ratio is a GLOBAL call budget across implement + review. With 5:1 over
    two 2-approval packages (6 turns) claude is called exactly once -- the user's expectation."""
    print("\n=== check: global call ratio (implement + review) ===")
    from agent_supervisor import review
    from agent_supervisor.runner import dhondt_pick
    class _A:
        def __init__(self, name, vendor):
            self.name = name; self.vendor = vendor; self.roles = ["implementer", "reviewer"]
    class _Cfg:
        def __init__(self, agents):
            self._a = agents; self.allow_degraded_review = False
        def agent(self, n): return next(a for a in self._a if a.name == n)
        def agents_with_role(self, r): return [a for a in self._a if r in a.roles]
    cfg = _Cfg([_A("codex", "openai"), _A("claude", "anthropic")])
    weights = {"codex": 5, "claude": 1}
    shared = {"codex": 0, "claude": 0}            # ONE counter shared by implement + review (ratio_scope='all')
    order = ["codex", "claude"]
    def choose(names):
        return dhondt_pick({n: weights[n] for n in names}, shared, names) or (names[0] if names else None)
    calls = []
    for _pkg in range(2):                          # 2 packages, required_approvals=2 -> 3 turns each
        impl = dhondt_pick(weights, shared, order); shared[impl] += 1; calls.append(impl)
        r1, _ = review.select_reviewer(cfg, impl, lambda n: weights[n], exclude=[],
                                       choose=choose, hard_independence=False)
        shared[r1] += 1; calls.append(r1)
        r2, _ = review.select_reviewer(cfg, impl, lambda n: weights[n], exclude=[r1],
                                       choose=choose, hard_independence=False)
        shared[r2] += 1; calls.append(r2)
    assert calls.count("claude") == 1, f"5:1 over 6 calls should call claude once, got {calls}"
    assert calls.count("codex") == 5, calls
    print(f"  PASS (5:1 over 6 turns -> codex {calls.count('codex')}, claude {calls.count('claude')}; seq={calls})")


def check_skill_clause_role() -> None:
    print("\n=== check: skill clause is role-aware ===")
    from agent_supervisor import skills
    impl = skills.skill_pointer_text(["cpp"], "implementer")
    rev = skills.skill_pointer_text(["cpp"], "reviewer")
    assert "before coding" in impl and "before reviewing" not in impl, impl
    assert "before reviewing" in rev and "before coding" not in rev, rev
    print("  PASS (implementer -> 'before coding'; reviewer -> 'before reviewing')")


def check_rework_exhausted_policy() -> None:
    """A package that can never pass (MOCK_ALWAYS_FAIL) hits max_rework_iters. This exercises the LEGACY
    fallback policy with the never-human ladder OFF (spec_feasibility_debate=False); with it ON (the
    default) the cap auto-resolves instead -- see check_escalation_self_resolve. 'halt' stops the run
    immediately for a human; 'block' marks it blocked and keeps going (escalating later)."""
    print("\n=== check: on_rework_exhausted (halt vs block) ===")
    out = {}
    for policy in ("halt", "block"):
        tmp = tempfile.mkdtemp(prefix=f"ddr-rex-{policy}-")
        os.environ["MOCK_ALWAYS_FAIL"] = "MINI-0010-FUNC"
        os.environ["MOCK_ONESHOT_DIR"] = os.path.join(tmp, "oneshot")
        try:
            proj = _setup(tmp)
            cfg = _load(proj, _config(tmp, rework_policy=policy, max_rework=1, spec_feasibility=False))
            result = DevRunner(cfg, Notifier(cfg)).run(max_turns=200)
            runlog = open(cfg.runlog_path, encoding="utf-8").read() if os.path.isfile(cfg.runlog_path) else ""
            status = _parse_cc(cfg).by_id["MINI-0010-FUNC"].status
            out[policy] = (result, status, "halt (policy=halt)" in runlog)
        finally:
            for _k in ("MOCK_ALWAYS_FAIL", "MOCK_ONESHOT_DIR"):
                os.environ.pop(_k, None)
            shutil.rmtree(tmp, ignore_errors=True)
    assert out["halt"] == ("needs-human", "blocked", True), f"halt: {out['halt']}"
    assert out["block"][0] == "needs-human" and out["block"][1] == "blocked" and out["block"][2] is False, \
        f"block: {out['block']}"
    print(f"  PASS (halt -> immediate needs-human + halt log; block -> blocked, no halt log; {out})")


def check_skill_justification() -> None:
    print("\n=== check: skills cite-or-justify ===")
    from agent_supervisor import skills
    tmp = tempfile.mkdtemp(prefix="ddr-just-")
    try:
        d = os.path.join(tmp, ".claude", "skills", "cpp"); os.makedirs(d)
        open(os.path.join(d, "SKILL.md"), "w", encoding="utf-8").write(
            "# C++ Skill\nUse RAII and document with Doxygen everywhere.\n")
        J = "This package only updates a plain-text README; no C++ or other coding skill is relevant here."
        ok, _ = skills.verify_skill_attestation(tmp, ["cpp"], [], J)
        assert ok, "an uncited required skill with a substantive justification should be trusted"
        bad, _ = skills.verify_skill_attestation(tmp, ["cpp"], [], "")
        assert not bad, "an uncited required skill with no justification must reject"
        bad2, _ = skills.verify_skill_attestation(tmp, [], [], "")
        assert not bad2, "nothing cited and no justification must reject"
        ok2, _ = skills.verify_skill_attestation(tmp, [], [], J)
        assert ok2, "no required skill + a justification should pass"
        ok3, _ = skills.verify_skill_attestation(
            tmp, ["cpp"], [{"name": "cpp", "quote": "this text is nowhere in the skill file at all"}], J)
        assert not ok3, "a fabricated quote must reject regardless of justification"
        ok4, _ = skills.verify_skill_attestation(
            tmp, ["cpp"], [{"name": "cpp", "quote": "document with Doxygen everywhere"}], "")
        assert ok4, "a genuine citation needs no justification"
        print("  PASS (citation verifies; uncited needs a trusted justification; fake quote always rejects)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_skill_paths() -> None:
    print("\n=== check: per-vendor skill SKILL.md paths in the prompt ===")
    from agent_supervisor import skills
    tmp = tempfile.mkdtemp(prefix="ddr-skp-")
    try:
        for base in (".agents", ".claude"):
            d = os.path.join(tmp, base, "skills", "cpp")
            os.makedirs(d)
            open(os.path.join(d, "SKILL.md"), "w", encoding="utf-8").write("# cpp skill\n")
        cx = skills.skill_md_path(tmp, "cpp", "openai")       # Codex -> .agents mirror
        cl = skills.skill_md_path(tmp, "cpp", "anthropic")    # Claude -> .claude
        assert cx.endswith(os.path.join(".agents", "skills", "cpp", "SKILL.md")), cx
        assert cl.endswith(os.path.join(".claude", "skills", "cpp", "SKILL.md")), cl
        clause = skills.skill_pointer_text(["cpp"], "implementer", {"cpp": cx})
        assert cx in clause and "do NOT rely on your default skills directory" in clause, clause
        print("  PASS (codex -> .agents SKILL.md; claude -> .claude SKILL.md; absolute path embedded)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_skills_root() -> None:
    print("\n=== check: skills_root config override ===")
    from agent_supervisor import skills as sk
    tmp = tempfile.mkdtemp(prefix="ddr-sr-")
    try:
        # skills live in a SIBLING dir (not above the project) -> only findable via explicit skills_root
        sroot = os.path.join(tmp, "shared-skills")
        os.makedirs(os.path.join(sroot, ".claude", "skills", "cpp"))
        open(os.path.join(sroot, ".claude", "skills", "cpp", "SKILL.md"), "w", encoding="utf-8").write("# cpp\n")
        proj = _setup(tmp)
        r0 = sk.prep_skills(_load(proj, _config(tmp, skills=True)))
        assert "cpp" not in r0.available, f"discovery should NOT find a sibling dir: {r0.available}"
        r1 = sk.prep_skills(_load(proj, _config(tmp, skills=True, skills_root=sroot)))
        assert r1.workspace == sroot and "cpp" in r1.available, (r1.workspace, r1.available)
        print("  PASS (skills_root is authoritative -> skills resolved at the configured dir)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_per_client_skills() -> None:
    print("\n=== check: per-client skills_enabled / skills_root ===")
    import json as _json
    from agent_supervisor import skills as sk
    tmp = tempfile.mkdtemp(prefix="ddr-pc-")
    try:
        rootA = os.path.join(tmp, "codex-skills")          # codex's own skills location (.agents mirror)
        os.makedirs(os.path.join(rootA, ".agents", "skills", "cpp"))
        open(os.path.join(rootA, ".agents", "skills", "cpp", "SKILL.md"), "w", encoding="utf-8").write("# cpp\n")
        proj = _setup(tmp)
        cfgpath = _config(tmp, skills=True)
        d = _json.load(open(cfgpath, encoding="utf-8"))
        d["agents"][0]["skills_root"] = rootA              # codex -> its own root
        d["agents"][1]["skills_enabled"] = False           # claude -> skills off
        _json.dump(d, open(cfgpath, "w", encoding="utf-8"))
        cfg = _load(proj, cfgpath)
        rc = sk.prep_skills(cfg, cfg.agent("codex"))
        rw = sk.prep_skills(cfg, cfg.agent("claude"))
        assert rc.workspace == rootA and "cpp" in rc.available, (rc.workspace, rc.available)
        assert rw.status == "skills-absent", rw.status
        print("  PASS (codex skills_root honored; claude skills disabled per-client)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run_review_fault_recovers() -> None:
    """A reviewer that can't produce a verdict (a REVIEW FAULT, not a finding) must cause a re-review
    of the SAME validated candidate -- never a re-implementation. One-shot: the next review succeeds."""
    print("\n=== scenario: review_fault_recovers ===")
    os.environ["MOCK_REVIEW_FAULT"] = "MINI-0010-FUNC"
    tmp = tempfile.mkdtemp(prefix="ddr-rfault-")
    os.environ["MOCK_ONESHOT_DIR"] = os.path.join(tmp, "oneshot")
    try:
        proj = _setup(tmp)
        cfg = _load(proj, _config(tmp))
        result = DevRunner(cfg, Notifier(cfg)).run(max_turns=200)
        runlog = open(cfg.runlog_path, encoding="utf-8").read() if os.path.isfile(cfg.runlog_path) else ""
        model = _parse_cc(cfg); fin, tot = model.counts()
        assert result == "complete", f"expected complete, got {result}"
        assert (fin, tot) == (6, 6), f"expected 6/6, got {fin}/{tot}"
        assert "review-fault" in runlog, "expected a recorded review-fault"
        assert not _ledger_reasons(cfg, "MINI-0010-FUNC"), \
            f"a review fault must NOT rework the implementer; got {_ledger_reasons(cfg, 'MINI-0010-FUNC')}"
        print(f"  PASS (review fault -> re-reviewed, implementer NOT reworked; {fin}/{tot} finalized)")
    finally:
        for _k in ("MOCK_REVIEW_FAULT", "MOCK_ONESHOT_DIR"):
            os.environ.pop(_k, None)
        shutil.rmtree(tmp, ignore_errors=True)


def run_review_fault_blocks() -> None:
    """A reviewer that can NEVER produce a verdict must exhaust the bounded re-review budget and then
    BLOCK the package for a human -- still never re-implementing it."""
    print("\n=== scenario: review_fault_blocks ===")
    os.environ["MOCK_REVIEW_FAULT_ALWAYS"] = "MINI-0010-FUNC"
    tmp = tempfile.mkdtemp(prefix="ddr-rfault2-")
    os.environ["MOCK_ONESHOT_DIR"] = os.path.join(tmp, "oneshot")
    try:
        proj = _setup(tmp)
        cfg = _load(proj, _config(tmp))
        result = DevRunner(cfg, Notifier(cfg)).run(max_turns=200)
        runlog = open(cfg.runlog_path, encoding="utf-8").read() if os.path.isfile(cfg.runlog_path) else ""
        model = _parse_cc(cfg)
        wp = model.by_id.get("MINI-0010-FUNC")
        assert result == "needs-human", f"expected needs-human, got {result}"
        assert wp is not None and wp.status == "blocked", \
            f"expected MINI-0010-FUNC blocked, got {wp.status if wp else None}"
        assert "review-unavailable" in runlog, "expected a review-unavailable block"
        assert not _ledger_reasons(cfg, "MINI-0010-FUNC"), \
            f"an unreviewable candidate must NOT be reworked; got {_ledger_reasons(cfg, 'MINI-0010-FUNC')}"
        print("  PASS (persistent review fault -> blocked + needs-human; implementer never reworked)")
    finally:
        for _k in ("MOCK_REVIEW_FAULT_ALWAYS", "MOCK_ONESHOT_DIR"):
            os.environ.pop(_k, None)
        shutil.rmtree(tmp, ignore_errors=True)


def run_rework_continuity() -> None:
    """A rework must start from the implementer's LAST DROP (edit the prior attempt), not a clean
    baseline. The mock bumps a 'rework-pass' marker only when it sees its prior file in the worktree;
    a published 'rework-pass 2' proves continuity."""
    print("\n=== scenario: rework_continuity ===")
    os.environ["MOCK_REVIEW_REWORK"] = "MINI-0010-FUNC"
    tmp = tempfile.mkdtemp(prefix="ddr-rwcont-")
    os.environ["MOCK_ONESHOT_DIR"] = os.path.join(tmp, "oneshot")
    try:
        proj = _setup(tmp)
        cfg = _load(proj, _config(tmp))
        result = DevRunner(cfg, Notifier(cfg)).run(max_turns=200)
        model = _parse_cc(cfg); fin, tot = model.counts()
        assert result == "complete", f"expected complete, got {result}"
        assert (fin, tot) == (6, 6), f"expected 6/6, got {fin}/{tot}"
        assert _ledger_reasons(cfg, "MINI-0010-FUNC"), "expected a rework row for MINI-0010-FUNC"
        wp = model.by_id["MINI-0010-FUNC"]
        blob = ""
        for a in wp.artifact_paths():
            p = os.path.join(cfg.implementation_root, *a.split("/"))
            if os.path.isfile(p):
                blob += open(p, encoding="utf-8", errors="ignore").read()
        assert "rework-pass 2" in blob, f"rework did not continue from the prior drop; got {blob[:160]!r}"
        print("  PASS (rework edited the prior drop -> pass 2 published)")
    finally:
        for _k in ("MOCK_REVIEW_REWORK", "MOCK_ONESHOT_DIR"):
            os.environ.pop(_k, None)
        shutil.rmtree(tmp, ignore_errors=True)


def check_rework_prompt() -> None:
    """The IMPLEMENTER rework prompt carries the finding + 'edit your prior attempt'; the REVIEWER
    prompt stays fresh (no finding, no rework history, framed as a first-time review)."""
    print("\n=== check: implementer rework prompt vs fresh reviewer ===")
    from agent_supervisor.agents import build_implementer_prompt, build_reviewer_prompt
    tmp = tempfile.mkdtemp(prefix="ddr-rwp-")
    try:
        proj = _setup(tmp)
        cfg = _load(proj, _config(tmp))
        wp = _parse_cc(cfg).by_id["MINI-0010-FUNC"]
        class _B:
            worktree_path = "/wt"; drop_box = "/wt/.agent-drop"; role = "implementer"
        fb = {"reason": "review-finding", "artifact_ptr": "include/mini/core.hpp",
              "clause_ptr": "acceptance#2", "notes": "RAII missing on the buffer handle"}
        ip = build_implementer_prompt(cfg, cfg.agent("codex"), _B(), wp, "", rework_feedback=fb, has_prior=True)
        assert "REWORK" in ip, "rework prompt missing the REWORK framing"
        assert "do NOT start from scratch" in ip, "should tell the implementer to edit its prior attempt"
        for v in ("review-finding", "include/mini/core.hpp", "acceptance#2", "RAII missing on the buffer handle"):
            assert v in ip, f"rework prompt missing finding detail {v!r}"
        ip0 = build_implementer_prompt(cfg, cfg.agent("codex"), _B(), wp, "")
        assert "REWORK" not in ip0 and "PRIOR REVIEW FINDING" not in ip0, "first attempt must not show rework text"
        rp = build_reviewer_prompt(cfg, cfg.agent("claude"), _B(), wp, "codex", {"mode": "full"}, "")
        for leak in ("RAII missing on the buffer handle", "PRIOR REVIEW FINDING", "rework-pass"):
            assert leak not in rp, f"reviewer prompt leaked prior-round context: {leak!r}"
        assert "FIRST-TIME" in rp, "reviewer prompt should frame a first-time review"
        print("  PASS (implementer gets prior+finding; reviewer reviews fresh, no leakage)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run_review_oscillation() -> None:
    """When reviewers keep flipping approve<->rework on the same finding (ambiguous/contradictory
    spec), the runner must STOP thrashing -- but instead of escalating to a human it SELF-RESOLVES:
    after oscillation_limit unresolved disagreements it records an auto-resolve decision and FINALIZES
    the package (never human), well BEFORE burning the whole rework budget."""
    print("\n=== scenario: review_oscillation ===")
    os.environ["MOCK_REVIEW_FLAP"] = "MINI-0010-FUNC"
    tmp = tempfile.mkdtemp(prefix="ddr-osc-")
    os.environ["MOCK_ONESHOT_DIR"] = os.path.join(tmp, "oneshot")
    try:
        proj = _setup(tmp)
        cfg = _load(proj, _config(tmp, approvals=2, max_rework=15, oscillation=3, delib_rounds=1))
        assert cfg.oscillation_limit == 3, "oscillation_limit default should be 3"
        result = DevRunner(cfg, Notifier(cfg)).run(max_turns=200)
        runlog = open(cfg.runlog_path, encoding="utf-8").read() if os.path.isfile(cfg.runlog_path) else ""
        wp = _parse_cc(cfg).by_id["MINI-0010-FUNC"]
        nrework = len(_ledger_reasons(cfg, "MINI-0010-FUNC"))
        assert wp.status == "finalized", f"expected MINI-0010-FUNC self-resolved (finalized) by the oscillation guard, got {wp.status}"
        assert "review-disagreement" in runlog, "expected review-disagreement reworks before the auto-resolve"
        assert "auto-resolve" in runlog, "expected an auto-resolve (self-resolved, no human) terminal in the log"
        assert nrework < cfg.max_rework_iters, f"should self-resolve on oscillation ({nrework}) before the rework bound ({cfg.max_rework_iters})"
        print(f"  PASS (approve<->rework oscillation -> auto-resolved + finalized, no human, after {nrework} reworks, before the K bound)")
    finally:
        for _k in ("MOCK_REVIEW_FLAP", "MOCK_ONESHOT_DIR"):
            os.environ.pop(_k, None)
        shutil.rmtree(tmp, ignore_errors=True)


def run_reviewer_synthesis() -> None:
    """The contested criterion is RESOLVABLE by a synthesis: in deliberation both reviewers propose the
    SAME concrete resolution -> CONSENSUS (change). The synthesized fix must be recorded verbatim in
    spec-decisions.md and applied (cited in the source) -- no escalation."""
    print("\n=== scenario: reviewer_synthesis ===")
    os.environ["MOCK_SYNTH"] = "MINI-0010-FUNC"
    tmp = tempfile.mkdtemp(prefix="ddr-synth-")
    os.environ["MOCK_ONESHOT_DIR"] = os.path.join(tmp, "oneshot")
    try:
        proj = _setup(tmp)
        cfg = _load(proj, _config(tmp, approvals=2))
        result = DevRunner(cfg, Notifier(cfg)).run(max_turns=200)
        model = _parse_cc(cfg); fin, tot = model.counts()
        assert result == "complete", f"expected complete, got {result}"
        assert (fin, tot) == (6, 6), f"expected 6/6, got {fin}/{tot}"
        ddoc = os.path.join(cfg.implementation_root, "spec-decisions.md")
        assert os.path.isfile(ddoc), "spec-decisions.md missing"
        dtext = open(ddoc, encoding="utf-8").read()
        assert "resolved-by-consensus (change)" in dtext, "expected a CHANGE decision"
        assert "OPTION_A(x) and OPTION_B(x)" in dtext, "synthesized resolution not recorded"
        import re
        did = re.search(r"(DEC-\d+)", dtext).group(1)
        wp = model.by_id["MINI-0010-FUNC"]; blob = ""
        for a in wp.artifact_paths():
            p = os.path.join(cfg.implementation_root, *a.split("/"))
            if os.path.isfile(p):
                blob += open(p, encoding="utf-8", errors="ignore").read()
        assert f"SPEC-DECISION {did}" in blob, f"published source missing the {did} comment"
        print(f"  PASS (reviewers synthesized a concrete resolution -> {did} recorded verbatim + applied; {fin}/{tot})")
    finally:
        for _k in ("MOCK_SYNTH", "MOCK_ONESHOT_DIR"):
            os.environ.pop(_k, None)
        shutil.rmtree(tmp, ignore_errors=True)


def run_reviewer_consensus() -> None:
    """Reviewers SPLIT on a candidate (one approves, one reworks) -> a deliberation round reconciles
    them -> CONSENSUS. The decision must be (1) recorded in the appendable spec-decisions.md log and
    (2) cited by a source comment in the published artifact -- without escalating or thrashing."""
    print("\n=== scenario: reviewer_consensus ===")
    os.environ["MOCK_DELIBERATE"] = "MINI-0010-FUNC"
    tmp = tempfile.mkdtemp(prefix="ddr-consensus-")
    os.environ["MOCK_ONESHOT_DIR"] = os.path.join(tmp, "oneshot")
    try:
        proj = _setup(tmp)
        cfg = _load(proj, _config(tmp, approvals=2))
        result = DevRunner(cfg, Notifier(cfg)).run(max_turns=200)
        runlog = open(cfg.runlog_path, encoding="utf-8").read() if os.path.isfile(cfg.runlog_path) else ""
        model = _parse_cc(cfg); fin, tot = model.counts()
        assert result == "complete", f"expected complete, got {result}"
        assert (fin, tot) == (6, 6), f"expected 6/6, got {fin}/{tot}"
        assert "deliberation" in runlog, "expected a deliberation round in the run log"
        ddoc = os.path.join(cfg.implementation_root, "spec-decisions.md")
        assert os.path.isfile(ddoc), "spec-decisions.md was not created"
        dtext = open(ddoc, encoding="utf-8").read()
        assert "resolved-by-consensus" in dtext and "MINI-0010-FUNC" in dtext, "no consensus decision recorded"
        import re
        m = re.search(r"(DEC-\d+)", dtext); did = m.group(1) if m else "DEC-0001"
        wp = model.by_id["MINI-0010-FUNC"]
        blob = ""
        for a in wp.artifact_paths():
            p = os.path.join(cfg.implementation_root, *a.split("/"))
            if os.path.isfile(p):
                blob += open(p, encoding="utf-8", errors="ignore").read()
        assert f"SPEC-DECISION {did}" in blob, f"published source missing the {did} decision comment"
        print(f"  PASS (split -> deliberation -> consensus -> {did} logged + cited in source; {fin}/{tot})")
    finally:
        for _k in ("MOCK_DELIBERATE", "MOCK_ONESHOT_DIR"):
            os.environ.pop(_k, None)
        shutil.rmtree(tmp, ignore_errors=True)


def check_backup_suffix() -> None:
    """backup_if_exists must append a trailing '_' so e.g. scope.hpp -> ..._existing_scope.hpp_ (a
    *.hpp bulk include can't pick it up), while staying detectable/skippable as an _existing_ backup."""
    print("\n=== check: backup_if_exists trailing underscore ===")
    from agent_supervisor.core import backup_if_exists
    from agent_supervisor.infra import _seed_skip_file
    tmp = tempfile.mkdtemp(prefix="ddr-bk-")
    try:
        p = os.path.join(tmp, "scope.hpp")
        open(p, "w").write("old")
        bk = backup_if_exists(p); base = os.path.basename(bk)
        assert bk.endswith("_"), f"backup should end with '_', got {base}"
        assert not base.endswith(".hpp"), f"backup must not keep a .hpp extension, got {base}"
        assert "_existing_" in base, "backup must still be an _existing_ file"
        assert _seed_skip_file(base), "backup must still be skipped by seeding"
        assert not os.path.exists(p), "the original should have been renamed away"
        open(p, "w").write("old2")
        bk2 = backup_if_exists(p)
        assert bk2.endswith("_") and bk2 != bk, "a second backup must be distinct and still end with '_'"
        print(f"  PASS (scope.hpp -> {base}; ends with '_', not .hpp, still seed-skipped)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_effort_estimation() -> None:
    """The optional `effort_estimation` wp field parses when present and is None when absent, and
    PROJECT-DEFINED classes (here MAIN/CHECK, not FUNC/TEST) validate cleanly."""
    print("\n=== check: optional effort_estimation field + project-defined classes ===")
    text = """
```wp
id: APP-0010-MAIN
class: MAIN
title: svc
status: not-started
review_rework_ledger: []
depends_on: []
artifacts: [src/a.ts]
acceptance: [does a thing]
effort_estimation: 3d
```
```wp
id: APP-0020-CHECK
class: CHECK
title: gate
status: not-started
review_rework_ledger: []
depends_on: [APP-0010-MAIN]
terminal_gate: true
artifacts: [src/__checks__/s.ts]
acceptance: [tsc passes]
```
"""
    m = cc.parse(text)
    assert sorted({p.wp_class for p in m.packages}) == ["CHECK", "MAIN"], "classes must be project-defined"
    assert m.by_id["APP-0010-MAIN"].effort_estimation == "3d", "effort_estimation must parse when present"
    assert m.by_id["APP-0020-CHECK"].effort_estimation is None, "effort_estimation must be optional"
    assert m.validate() == [], f"unexpected validation errors: {m.validate()}"
    print("  PASS (effort_estimation present->'3d', absent->None; MAIN/CHECK classes validate clean)")


def check_descriptor_schema() -> None:
    """infra.validate_descriptor: missing required -> error, unknown field -> warning, empty
    class_roots -> warning, malformed -> error; parse_spec raises on a missing validate.command."""
    print("\n=== check: infra-adapter.json schema sanity check ===")
    from agent_supervisor import infra
    e, w = infra.validate_descriptor({"name": "x", "class_roots": {"MAIN": ["src/**"]},
                                      "validate": {"command": ["bash", "v.sh"]}})
    assert not e and not w, f"a clean descriptor should have no errors/warnings: {e} {w}"
    e2, _ = infra.validate_descriptor({"class_roots": {"MAIN": ["src/**"]}})
    assert any("validate.command" in x for x in e2), "missing command must be an error"
    e3, w3 = infra.validate_descriptor({"validate": {"command": ["x"]}, "bogus_key": 1})
    assert not e3 and any("unknown" in x for x in w3), "unknown field must be a warning"
    assert any("class_roots" in x for x in w3), "empty class_roots must warn"
    e4, _ = infra.validate_descriptor({"validate": {"command": []}, "seed": "nope",
                                       "class_roots": {"A": "nope"}})
    assert len(e4) >= 2, f"malformed values must error: {e4}"
    try:
        infra.parse_spec({"class_roots": {"A": ["a/**"]}})       # no validate.command
        raise AssertionError("parse_spec must raise on a missing validate.command")
    except ValueError:
        pass
    print("  PASS (required->error, unknown->warning, empty->warning, malformed->error; parse_spec raises)")


def check_class_priority_and_scope() -> None:
    """class_priority comes from the descriptor (explicit) or is DERIVED from class_roots order; the
    descriptor-driven classifier resolves overlap by the most-specific root and treats identical roots
    as AMBIGUOUS (None, never a false mixed-class error); the scope guard rejects out-of-scope writes."""
    print("\n=== check: class_priority (descriptor/derived) + descriptor-driven scope ===")
    from agent_supervisor import infra, scope
    sp = infra.parse_spec({"class_roots": {"MAIN": ["src/**"], "CHECK": ["src/__checks__/**"]},
                           "class_priority": {"MAIN": 0, "CHECK": 1}, "validate": {"command": ["x"]}})
    assert sp.class_priority == {"MAIN": 0, "CHECK": 1}, "explicit class_priority must be honored"
    sp2 = infra.parse_spec({"class_roots": {"H": ["h/**"], "M": ["m/**"], "T": ["t/**"]},
                            "validate": {"command": ["x"]}})
    derived = dict(sp2.class_priority) or {c: i for i, c in enumerate(sp2.class_roots)}
    assert derived == {"H": 0, "M": 1, "T": 2}, f"derived order wrong: {derived}"
    ad = infra.DescriptorAdapter(sp)
    assert ad.class_of_path("src/__checks__/s.ts") == "CHECK", "nested root must win (most specific)"
    assert ad.class_of_path("src/main.ts") == "MAIN", "parent root classifies as MAIN"
    amb = infra.DescriptorAdapter(infra.parse_spec({"class_roots": {"A": ["src/**"], "B": ["src/**"]},
                                                    "validate": {"command": ["x"]}}))
    assert amb.class_of_path("src/x.ts") is None, "identical roots must be ambiguous (None)"
    wp = cc.parse("""
```wp
id: PKG-0010-MAIN
class: MAIN
title: t
status: not-started
review_rework_ledger: []
depends_on: []
artifacts: [src/a.ts]
acceptance: [x]
```
""").by_id["PKG-0010-MAIN"]
    guard = scope.ScopeGuard(ad)
    assert guard.check("src/a.ts", wp).allowed, "a declared artifact must be allowed"
    assert not guard.check("docs/readme.md", wp).allowed, "an out-of-scope dest must be rejected"
    # A declared DIRECTORY artifact (trailing slash) authorizes its whole subtree -- but not siblings.
    # Generic adapter (no class roots) so ONLY the declared-artifact rule can allow these writes.
    gen = scope.ScopeGuard(scope.Adapter())
    dirwp = cc.parse("""
```wp
id: PKG-0011-DIR
class: MAIN
title: t
status: not-started
review_rework_ledger: []
depends_on: []
artifacts: [src/pkg/schemas/]
acceptance: [x]
```
""").by_id["PKG-0011-DIR"]
    assert gen.check("src/pkg/schemas/loader.py", dirwp).allowed, "file under a declared dir artifact must be allowed"
    assert gen.check("src/pkg/schemas/sub/deep.py", dirwp).allowed, "deep file under a declared dir artifact must be allowed"
    assert gen.check("src/pkg/schemas", dirwp).allowed, "the declared dir itself must be allowed"
    assert not gen.check("src/pkg/schemasX/y.py", dirwp).allowed, "a look-alike sibling must NOT match the subtree"
    assert not gen.check("src/pkg/other.py", dirwp).allowed, "a sibling outside the declared dir must be rejected"
    # harvest must NOT emit a directory/container dest as a FILE (it is realized by the files inside it);
    # otherwise _save_last_increment / publish write the bare dir over its own contents -> FileExistsError.
    from agent_supervisor import publish
    cd = ["src/pkg/schemas", "src/pkg/schemas/x.py", "schemas/a.json", "schemas/b.json", "src/pkg/schemasX"]
    assert publish.is_container_dest("src/pkg/schemas/", cd), "trailing-slash dest is a container"
    assert publish.is_container_dest("src/pkg/schemas", cd), "a parent of another dest is a container"
    assert not publish.is_container_dest("src/pkg/schemas/x.py", cd), "a real file is not a container"
    assert not publish.is_container_dest("schemas/a.json", cd), "a sibling file is not a container"
    assert not publish.is_container_dest("src/pkg/schemasX", cd), "a look-alike sibling is not a container"
    print("  PASS (explicit + derived class_priority; nested/identical-root classify; scope allow/reject; dir-artifact subtree; container-dest skip)")


def check_artifact_paths_bare_and_dotfiles() -> None:
    """artifact_paths() must recognize DOTFILES (.python-version, .gitignore) and common extensionless
    repo files (LICENSE) as destination paths. If it doesn't, the scope guard rejects writing files the
    package's own acceptance criteria require — an impossible-to-satisfy package (scope forbids the file,
    review demands it). Tagged ('symbols:') and prose entries must still be excluded."""
    print("\n=== check: artifact_paths recognizes dotfiles + bare repo files (scope allowlist) ===")
    from agent_supervisor import scope
    wp = cc.parse("""
```wp
id: PKG-0010-FOUNDATION
class: FOUNDATION
title: t
status: not-started
review_rework_ledger: []
depends_on: []
artifacts:
  - .python-version
  - .gitignore
  - LICENSE
  - Makefile
  - pyproject.toml
  - src/pkg/__init__.py
  - symbols: main, run
  - Implements the CLI parser
acceptance: [x]
```
""").by_id["PKG-0010-FOUNDATION"]
    paths = wp.artifact_paths()
    for must in (".python-version", ".gitignore", "LICENSE", "Makefile", "pyproject.toml", "src/pkg/__init__.py"):
        assert must in paths, f"{must!r} must be a recognized artifact path (got {paths})"
    assert "main" not in paths and "Implements" not in paths, f"tags/prose must be excluded (got {paths})"
    guard = scope.ScopeGuard(scope.Adapter())          # generic adapter: only declared artifacts writable
    for dest in (".python-version", ".gitignore", "LICENSE", "Makefile"):
        assert guard.check(dest, wp).allowed, f"{dest} is a declared artifact -> must be in scope (was the bug)"
    assert not guard.check("docs/notes.md", wp).allowed, "an undeclared dest must still be rejected"
    print("  PASS (.python-version/.gitignore/LICENSE/Makefile in scope; tags/prose excluded; undeclared rejected)")


def check_degraded_self_heal() -> None:
    """The degraded build-auto lane self-heals generically: on a missing-environment failure it
    provisions deps and retries; if it still can't run it SKIPS (never failing the package on the
    runner's own env gap); a command that genuinely RAN and failed still fails the lane."""
    print("\n=== check: degraded validation self-heals (provision+retry) and skips unrunnable envs ===")
    import tempfile
    from agent_supervisor import validate as V
    orig = V._run

    class WP:
        fields = {}; lanes = []
        def artifact_paths(self): return []      # isolate the build-auto lane

    def mk(marker="pyproject.toml"):
        d = tempfile.mkdtemp(prefix="sh-"); open(os.path.join(d, marker), "w").write("x"); return d

    def script(seq):
        st = {"i": 0}
        def fake(cmd, cwd, timeout):
            r = seq[st["i"]]; st["i"] += 1; return r
        return fake
    try:
        V._run = script([(1, "ModuleNotFoundError: No module named 'pytest'"), (0, "installed"), (0, "1 passed")])
        bl = [l for l in V.run_fallback_lanes(mk(), WP(), None, True, 60).lanes if l.name == "build-auto"][0]
        assert bl.ok and not bl.skipped and "self-healed" in bl.detail, "env-fail must provision+retry to a pass"

        V._run = script([(127, "uv: command not found"), (127, "uv: command not found")])
        res = V.run_fallback_lanes(mk("uv.lock"), WP(), None, True, 60)
        bl = [l for l in res.lanes if l.name == "build-auto"][0]
        assert bl.skipped and bl.ok and "environment unavailable" in bl.detail, "unrunnable env must SKIP, not fail"
        assert res.ok, "an unrunnable degraded lane must not fail the package"

        # a genuine test failure: provisioning is attempted as generic setup, but the retry still fails ->
        # the lane fails (provisioning never masks a real failure).
        V._run = script([(1, "E   assert 1 == 2\n1 failed"), (0, "installed"), (1, "E   assert 1 == 2\n1 failed")])
        bl = [l for l in V.run_fallback_lanes(mk(), WP(), None, True, 60).lanes if l.name == "build-auto"][0]
        assert (not bl.ok) and not bl.skipped, "a genuine test failure must still fail the lane"

        V._run = script([(1, "No module named pytest"), (0, "installed"), (1, "2 failed")])
        bl = [l for l in V.run_fallback_lanes(mk(), WP(), None, True, 60).lanes if l.name == "build-auto"][0]
        assert (not bl.ok) and not bl.skipped, "a genuine failure after provisioning must not be masked"

        # opt-in AI heal rung: the test itself can't RUN (host gap) and provisioning also can't run -> the
        # AI hook heals the environment -> retry passes. Env signals are generic (exit 127 / not found).
        def heal(ret, calls):
            def h(cwd, test, out): calls.append(1); return ret
            return h
        V._run = script([(127, "pytest: command not found"), (127, "pip: command not found"), (0, "1 passed")])
        hc = []
        bl = [l for l in V.run_fallback_lanes(mk(), WP(), None, True, 60, ai_heal=heal(True, hc)).lanes
              if l.name == "build-auto"][0]
        assert bl.ok and not bl.skipped and "AI agent" in bl.detail and len(hc) == 1, "AI heal must run + retry to a pass"
        # AI hook declines (e.g. it edited source -> rejected) -> graceful skip, not a fail
        V._run = script([(127, "pytest: command not found"), (127, "pip: command not found")])
        hc = []
        bl = [l for l in V.run_fallback_lanes(mk(), WP(), None, True, 60, ai_heal=heal(False, hc)).lanes
              if l.name == "build-auto"][0]
        assert bl.skipped and bl.ok and len(hc) == 1, "a declined/rejected AI heal must skip, not fail"
        # provision already heals -> AI hook is never consulted
        V._run = script([(1, "No module named pytest"), (0, "installed"), (0, "1 passed")])
        hc = []
        V.run_fallback_lanes(mk(), WP(), None, True, 60, ai_heal=heal(True, hc))
        assert len(hc) == 0, "AI heal must not run when deterministic provisioning already fixed it"
    finally:
        V._run = orig
    print("  PASS (deterministic self-heal; opt-in AI heal + retry; rejected heal skips; genuine failures still gate)")


def check_spec_feasibility_signatures() -> None:
    """The spec-feasibility debate fires on infeasibility SIGNATURES (a spec that can't be satisfied as
    written) but NOT on genuine test failures or pure missing-deps (the self-heal's job); and the debate
    prompt asks each adjudicator for a JSON feasibility verdict + minimal override."""
    print("\n=== check: spec-feasibility infeasibility signatures + debate prompt ===")
    from agent_supervisor import runner as R
    hit = lambda t: any(s in t.lower() for s in R._SPEC_INFEASIBLE_SIGNS)
    real = ("[build-auto] exit=2: error: Distribution `coverage==7.13.0` can't be installed because it "
            "doesn't have a source distribution or wheel for the current platform")
    assert hit(real), "the real coverage/3.14.5 error must match an infeasibility signature"
    assert hit("ERROR: Could not find a version that satisfies the requirement foo==9"), "pip resolver error matches"
    assert hit("error: conflicting dependencies"), "'conflicting dependencies' matches"
    assert not hit("AssertionError: expected 2 got 3 -- 1 failed"), "a genuine test failure must NOT spec-trigger"
    assert not hit("No module named pytest"), "a pure missing-dep (self-heal's job) must NOT spec-trigger"

    class _WP:
        id = "T-1"; title = "t"; acceptance = ["pin python to 3.14.5"]; lanes = []
    p = R._build_spec_debate_prompt(_WP(), real, "AC#1 pin 3.14.5", "stuck: 3 reworks", "DROP")
    assert all(s in p for s in ("AC#1", "feasible", "override", "review.json")), "debate prompt asks for a JSON feasibility verdict"
    p2 = R._build_spec_debate_prompt(_WP(), real, "AC#1", "prior decision failed", "DROP", rung=2)
    assert "ESCALATED" in p2 and "do NOT return another advisory" in p2, "rung>=2 prompt forbids another advisory"
    print("  PASS (signatures catch infeasible specs, not genuine failures; debate prompt well-formed)")


def check_escalation_self_resolve() -> None:
    """The unified escalation ladder (advisory -> override -> auto-resolve) and its terminal lane-waiver:
    a recorded decision that doesn't change the failure escalates a rung, and the terminal rung waives
    the unsatisfiable lane so the package finalizes — never a human, never a livelock."""
    print("\n=== check: unified self-resolving escalation (advisory->override->auto-resolve) ===")
    from agent_supervisor import escalation as ESC, validate as V

    # signature ignores version/path noise; genuine failures stay distinct
    a = "Distribution coverage==7.13.0 can't be installed (no wheel) at C:\\x\\.venv"
    b = "Distribution coverage==9.9.9 can't be installed (no wheel) at C:\\y\\.venv"
    assert ESC.failure_signature(a) == ESC.failure_signature(b), "same failure w/ diff version/path -> same signature"
    assert ESC.failure_signature(a) != ESC.failure_signature("AssertionError 1 failed"), "different failure -> different signature"

    sig = "deadbeef0001"
    assert ESC.plan(None, stuck=True, signature=sig, rework_iter=3, verify_after=2) == ("debate", 1), "stuck -> advisory"
    st1 = ESC.make_stage(1, sig, 3)
    assert ESC.plan(st1, stuck=True, signature=sig, rework_iter=4, verify_after=2)[0] == "wait", "advisory pending < K -> wait"
    assert ESC.plan(st1, stuck=True, signature=sig, rework_iter=5, verify_after=2) == ("debate", 2), "advisory failed K x -> override"
    assert ESC.plan(st1, stuck=True, signature="other", rework_iter=9, verify_after=2)[0] == "reset", "failure changed -> reset (progress)"
    st2 = ESC.make_stage(2, sig, 6)
    assert ESC.plan(st2, stuck=True, signature=sig, rework_iter=8, verify_after=2)[0] == "auto-resolve", "override failed K x -> auto-resolve (terminal, never human)"

    # terminal lane-waiver finalizes; a named waiver leaves OTHER failing lanes enforced
    r = V.ValidationResult(ok=False, mode="infra-degraded",
                           lanes=[V.LaneResult("repo-shape", True), V.LaneResult("manifest-scope", False),
                                  V.LaneResult("build-auto", False, detail="no wheel")])
    V.apply_waivers(r, {"build-auto"})
    bl = [l for l in r.lanes if l.name == "build-auto"][0]
    sc = [l for l in r.lanes if l.name == "manifest-scope"][0]
    assert bl.ok and bl.skipped, "named waiver waives the build-auto lane"
    assert (not sc.ok) and (not r.ok), "a named waiver does NOT waive an unrelated failing lane (scope stays enforced)"
    r2 = V.apply_waivers(V.ValidationResult(ok=False, mode="full", lanes=[V.LaneResult("harness", False)]), {"build-auto"})
    assert r2.ok, "single-result harness force-waive -> finalizable (terminal always self-resolves)"
    print("  PASS (advisory->override->auto-resolve ladder; terminal waiver finalizes; scope stays enforced)")


def check_historical_files_archive() -> None:
    """backup_if_exists(archive_root=...) MOVES a superseded file into <root>/_historical_files/<reldir>/
    (the output tree stays clean), records the move in _moved.log (what/where/when), is collision-safe,
    and still does a legacy in-place backup when no archive_root is given."""
    print("\n=== check: _historical_files archive + _moved.log ===")
    from agent_supervisor.core import backup_if_exists, HISTORICAL_DIR, HISTORICAL_LOG
    tmp = tempfile.mkdtemp(prefix="ddr-hist-")
    try:
        art = os.path.join(tmp, "src"); os.makedirs(art)
        p = os.path.join(art, "reminders.ts"); open(p, "w").write("v1")
        bk = backup_if_exists(p, archive_root=tmp)
        rel = os.path.relpath(bk, tmp).replace(os.sep, "/")
        assert rel.startswith(HISTORICAL_DIR + "/src/") and rel.endswith("_existing_reminders.ts_"), rel
        assert not os.path.exists(p), "the superseded file must be moved out of the artifact tree"
        assert os.listdir(art) == [], "the artifact dir must be left clean (no *_existing_* clutter)"
        assert open(bk).read() == "v1", "the archived bytes must be preserved"
        open(p, "w").write("v2"); bk2 = backup_if_exists(p, archive_root=tmp)
        assert bk2 != bk and os.path.exists(bk2), "a second archive must be distinct (collision-safe)"
        log = open(os.path.join(tmp, HISTORICAL_DIR, HISTORICAL_LOG), encoding="utf-8").read()
        data = [ln for ln in log.splitlines() if ln and not ln.startswith("#")]
        assert len(data) == 2 and all("was:" in ln and "archived to:" in ln for ln in data), log
        assert any("src/reminders.ts" in ln for ln in data), "the log must name the original location"
        q = os.path.join(tmp, "notes.md"); open(q, "w").write("x")
        lb = backup_if_exists(q)                                 # no archive_root -> legacy in-place
        assert os.path.dirname(lb) == tmp and HISTORICAL_DIR not in lb, "legacy backup must stay in place"
        print("  PASS (archived to _historical_files/<reldir>; output clean; _moved.log records what/where/when; legacy in-place kept)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_cc_history_keep() -> None:
    """cc_history_keep is read from runner.config.json and defaults to 12."""
    print("\n=== check: cc_history_keep is configurable ===")
    tmp = tempfile.mkdtemp(prefix="ddr-cck-")
    try:
        ccf = os.path.join(tmp, "wp.md"); open(ccf, "w").write("```wp\nid: X\n```")
        prd = os.path.join(tmp, "prd.md"); open(prd, "w").write("x")
        # The explicit config is deliberately NOT named 'runner.config.json' so the second load below
        # (cfg2, which omits it) can't discover it via the search path (output folder -> parent -> ...)
        # and must fall back to the built-in default of 12.
        rc = os.path.join(tmp, "explicit-cc5.json"); json.dump({"cc_history_keep": 5}, open(rc, "w"))
        cfg = load_config(implementation_root=os.path.join(tmp, "out"), command_center=ccf, docs=prd, runner_json=rc)
        assert cfg.cc_history_keep == 5, f"cc_history_keep not honored: {cfg.cc_history_keep}"
        cfg2 = load_config(implementation_root=os.path.join(tmp, "out2"), command_center=ccf, docs=prd)
        assert cfg2.cc_history_keep == 12, f"cc_history_keep default should be 12: {cfg2.cc_history_keep}"
        print("  PASS (config value 5 honored; default 12 when omitted)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_output_folder_prep() -> None:
    """_prep_output_folder: a FRESH run archives pre-existing foreign content into <ts>_existing/ (keeping
    the runner's own _runner/ namespace), a RESUMED run (dev_baton present) leaves everything in place,
    and an empty folder is a no-op."""
    print("\n=== check: output-folder prep (fresh archive / resume / empty) ===")
    import types
    tmp = tempfile.mkdtemp(prefix="ddr-out-")
    try:
        def mk(outdir):
            rr = os.path.join(outdir, "_runner")
            cfg = types.SimpleNamespace(implementation_root=outdir, runner_root=rr,
                                        baton_path=os.path.join(rr, "dev_baton.json"),
                                        runlog_path=os.path.join(rr, "run.log"))
            stub = types.SimpleNamespace(cfg=cfg, notify=types.SimpleNamespace(send=lambda *a, **k: None))
            stub._prep_output_folder = types.MethodType(DevRunner._prep_output_folder, stub)
            return stub
        a = os.path.join(tmp, "fresh"); os.makedirs(os.path.join(a, "_runner"))
        open(os.path.join(a, "_runner", "infra-adapter.json"), "w").write("{}")
        open(os.path.join(a, "old.ts"), "w").write("x")
        mk(a)._prep_output_folder()
        arch = [e for e in os.listdir(a) if e.endswith("_existing")]
        assert arch, "a fresh non-empty run must archive pre-existing content"
        assert os.path.isfile(os.path.join(a, "_runner", "infra-adapter.json")), "_runner/ must be preserved"
        assert os.path.isfile(os.path.join(a, arch[0], "old.ts")), "foreign content must be archived"
        assert not os.path.exists(os.path.join(a, "old.ts")), "foreign content must leave the root"
        b = os.path.join(tmp, "resume"); os.makedirs(os.path.join(b, "_runner"))
        open(os.path.join(b, "_runner", "dev_baton.json"), "w").write("{}")
        open(os.path.join(b, "keep.ts"), "w").write("x")
        mk(b)._prep_output_folder()
        assert os.path.isfile(os.path.join(b, "keep.ts")), "a resumed run must keep content in place"
        assert not any(e.endswith("_existing") for e in os.listdir(b)), "a resumed run must not archive"
        c = os.path.join(tmp, "empty"); mk(c)._prep_output_folder()
        assert not any(e.endswith("_existing") for e in os.listdir(c)), "an empty folder must be a no-op"
        print("  PASS (fresh archives foreign + keeps _runner; resume in place; empty no-op)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_docs_and_infra_inputs() -> None:
    """--docs accepts files AND folders (folders expand to their files; a missing entry fails the run);
    --infra accepts a file OR a folder; a missing --infra path fails."""
    print("\n=== check: --docs files/folders + --infra file-or-folder ===")
    from agent_supervisor.config import _resolve_docs, ConfigError
    tmp = tempfile.mkdtemp(prefix="ddr-in-")
    try:
        f1 = os.path.join(tmp, "prd.md"); open(f1, "w").write("x")
        sub = os.path.join(tmp, "specs", "nested"); os.makedirs(sub)
        open(os.path.join(tmp, "specs", "a.md"), "w").write("a")
        open(os.path.join(sub, "b.txt"), "w").write("b")
        files, notes, missing = _resolve_docs(f1 + "|" + os.path.join(tmp, "specs"))
        assert len(files) == 3 and not missing, f"a folder must expand to its files: {files}"
        assert any("expanded folder" in n for n in notes), "folder expansion must be logged"
        _, _, miss2 = _resolve_docs(f1 + "|" + os.path.join(tmp, "nope.md"))
        assert miss2, "a missing --docs entry must be reported"
        ccf = os.path.join(tmp, "wp.md"); open(ccf, "w").write("```wp\nid: X\n```")
        try:
            load_config(implementation_root=os.path.join(tmp, "o"), command_center=ccf,
                        docs=os.path.join(tmp, "missing.md"))
            raise AssertionError("a missing --docs entry must fail the run")
        except ConfigError:
            pass
        inf = os.path.join(tmp, "infra-notes.md"); open(inf, "w").write("# infra")
        cfg = load_config(implementation_root=os.path.join(tmp, "o2"), command_center=ccf, docs=f1, infra=inf)
        assert cfg.infra_doc_path == inf and cfg.infra_root == os.path.dirname(inf), "infra FILE -> doc + parent root"
        try:
            load_config(implementation_root=os.path.join(tmp, "o3"), command_center=ccf, docs=f1,
                        infra=os.path.join(tmp, "no_infra"))
            raise AssertionError("a missing --infra path must fail")
        except ConfigError:
            pass
        print("  PASS (docs file+folder expand; missing docs fails; infra file->doc+root; missing infra fails)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    run_scenario("happy", {})
    # Under the emulated codex workspace-write sandbox: every drop-box must be reachable (inside the
    # agent's cwd/worktree). This run would fail outright if the drop-box were a sibling of the cwd.
    run_scenario("sandbox", {"MOCK_SANDBOX": "1"})
    run_scenario("scope_violation", {"MOCK_BREAK_SCOPE": "MINI-0010-FUNC"})
    run_scenario("validation_fail", {"MOCK_BREAK_VALIDATION": "MINI-0020-FUNC"})
    run_scenario("review_rework", {"MOCK_REVIEW_REWORK": "MINI-0050-TEST"})
    run_scenario("content_reject", {"MOCK_BREAK_HASH": "MINI-0010-FUNC"})
    run_scenario("degraded_review", {}, ratio={"codex": 1, "claude": 0}, expect_mode="degraded-review")
    run_scenario("weighted_ratio", {}, ratio={"codex": 2, "claude": 1}, expect_mode="full")
    run_crash_recovery()
    check_self_heal()
    check_units()
    check_backup_suffix()
    check_effort_estimation()
    check_descriptor_schema()
    check_class_priority_and_scope()
    check_artifact_paths_bare_and_dotfiles()
    check_degraded_self_heal()
    check_spec_feasibility_signatures()
    check_escalation_self_resolve()
    check_historical_files_archive()
    check_cc_history_keep()
    check_output_folder_prep()
    check_docs_and_infra_inputs()
    run_skills_attestation()
    run_skills_attestation_enforced()
    run_reviewer_attestation_soft()
    run_reviewer_attestation_weighted()
    check_attestation_unit()
    check_skill_justification()
    run_review_fault_recovers()
    run_review_fault_blocks()
    run_rework_continuity()
    check_rework_prompt()
    run_review_oscillation()
    run_reviewer_consensus()
    run_reviewer_synthesis()
    run_two_approvals()
    check_reviewer_rotation()
    check_review_ratio()
    check_global_call_ratio()
    check_skill_clause_role()
    check_skill_paths()
    check_skills_root()
    check_per_client_skills()
    check_rework_exhausted_policy()
    check_resume_reconciles_awaiting_review()
    check_spec_debate_review_is_completion()
    check_scope_grant_resolves_out_of_scope_fix()
    check_scope_contention_via_content_reject()
    check_unsafe_artifact_path_no_crash()
    check_repo_shape_placeholder_artifact()
    check_manifest_soft_delete()
    check_repo_shape_requires_own_increment()
    check_command_center_self_heal()
    check_foundation_synthesis()
    check_environment_aware_self_heal()
    check_env_degrade_generalizes()
    check_env_routing_and_persistent_memo()
    check_timeout_is_environment()
    check_harness_truncation_preserves_markers()
    check_ai_heal_one_shot()
    check_spec_debate_skips_persisted_env_failure()
    check_kill_process_tree()
    check_skip_harness_reprobe()
    check_transient_block_requeues_on_resume()
    check_terminal_gate_closure_self_heal()
    print("\nALL SCENARIOS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

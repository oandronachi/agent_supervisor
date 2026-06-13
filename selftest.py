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


def _config(tmp: str, *, ratio=None, skills=False, approvals=None, rework_policy=None, max_rework=None, skills_root=None, oscillation=None, delib_rounds=None) -> str:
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
    """A package that can never pass (MOCK_ALWAYS_FAIL) hits max_rework_iters. 'halt' stops the run
    immediately for a human; 'block' marks it blocked and keeps going (escalating later)."""
    print("\n=== check: on_rework_exhausted (halt vs block) ===")
    out = {}
    for policy in ("halt", "block"):
        tmp = tempfile.mkdtemp(prefix=f"ddr-rex-{policy}-")
        os.environ["MOCK_ALWAYS_FAIL"] = "MINI-0010-FUNC"
        os.environ["MOCK_ONESHOT_DIR"] = os.path.join(tmp, "oneshot")
        try:
            proj = _setup(tmp)
            cfg = _load(proj, _config(tmp, rework_policy=policy, max_rework=1))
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
    spec), the runner must STOP thrashing and escalate to a human -- blocking the package as
    'review-disagreement' BEFORE burning the whole rework budget."""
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
        assert wp.status == "blocked", f"expected MINI-0010-FUNC blocked by the oscillation guard, got {wp.status}"
        assert "review-disagreement" in runlog, "expected a review-disagreement escalation in the log"
        assert nrework < cfg.max_rework_iters, f"should escalate on oscillation ({nrework}) before the rework bound ({cfg.max_rework_iters})"
        print(f"  PASS (approve<->rework oscillation -> blocked + needs-human after {nrework} reworks, before the K bound)")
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
    print("  PASS (explicit + derived class_priority; nested/identical-root classify; scope allow/reject)")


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
    check_historical_files_archive()
    check_cc_history_keep()
    check_output_folder_prep()
    check_docs_and_infra_inputs()
    run_skills_attestation()
    run_skills_attestation_enforced()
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
    print("\nALL SCENARIOS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

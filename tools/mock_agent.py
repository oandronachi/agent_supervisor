#!/usr/bin/env python3
"""A deterministic mock coding agent for the self-test (no real codex/claude, no network).

It plays a role from the tokens the runner substitutes into its cli_command:

    --role implementer  -> reads the command center, finds the assigned package, writes a complete
                           stub file for each declared artifact destination under files/<dest>,
                           emits patch_manifest.json (schema 1, with sha256s), and a .done marker.
    --role reviewer      -> writes review.json (verdict approved by default) and a .done marker.
    --role infra         -> stands in for the AI infra analyst: inspects the infra tree (--worktree)
                           and writes infra-adapter.json (the descriptor the runner then uses) + a
                           .done marker.

Break hooks (env vars, used by selftest scenarios to exercise failure paths):
    MOCK_BREAK_SCOPE=<wp_id>        implementer writes an out-of-scope file (testing/CMakeLists.txt)
    MOCK_BREAK_HASH=<wp_id>         implementer reports a wrong sha256 (content reject)
    MOCK_BREAK_VALIDATION=<wp_id>   implementer writes 'BROKEN' content (mock harness fails it)
    MOCK_NO_OUTPUT=<wp_id>          implementer writes nothing (stall)
    MOCK_REVIEW_REWORK=<wp_id>      reviewer returns one rework verdict
    MOCK_REVIEW_FLAP=<wp_id>        reviewer ALTERNATES approve/rework on the same artifact each call
                                    (drives the approve<->rework oscillation guard)
    MOCK_DELIBERATE=<wp_id>         independent review #2 reworks (a split); the deliberation round
                                    then approves -> reviewer CONSENSUS (accept) + a spec-decision
    MOCK_SYNTH=<wp_id>             a split, then both deliberation reviewers propose the SAME concrete
                                    resolution -> CONSENSUS (change) recording that synthesized fix
    MOCK_REVIEW_FAULT=<wp_id>       reviewer produces NO verdict ONCE (.done, no review.json) -> a
                                    review fault: must be re-reviewed, NOT re-implemented
    MOCK_REVIEW_FAULT_ALWAYS=<wp_id> reviewer NEVER produces a verdict -> re-review budget exhausts ->
                                    the package is blocked for a human (implementer never reworked)
    MOCK_ONESHOT_DIR=<dir>          a scratch dir so 'once then fix' hooks fire only on first attempt
    MOCK_SANDBOX=1                  emulate codex --sandbox workspace-write: refuse (write nothing,
                                    print a 'Blocked: Access denied' to stdout, like codex does) if
                                    the drop-box is not under the cwd (the worktree) or tmp
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
PKG_ROOT = os.path.dirname(HERE)
sys.path.insert(0, PKG_ROOT)
from agent_supervisor import command_center as cc  # noqa: E402


def _sandbox_denies(drop: str) -> bool:
    """Emulate codex's workspace-write sandbox: writes are permitted only under the cwd (the agent's
    worktree) or the temp dir. A drop-box anywhere else is unwritable. Returns True if denied."""
    if not os.environ.get("MOCK_SANDBOX"):
        return False
    cwd = os.path.abspath(os.getcwd())
    tmp = os.path.abspath(tempfile.gettempdir())
    dp = os.path.abspath(drop)
    allowed = (dp == cwd or dp.startswith(cwd + os.sep) or dp == tmp or dp.startswith(tmp + os.sep))
    return not allowed


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)


def _oneshot(wp_id: str, tag: str) -> bool:
    """Return True the FIRST time called for (wp_id, tag); persist a marker so a later attempt fixes
    itself. Lets a scenario fail once then recover. Without MOCK_ONESHOT_DIR, always fires."""
    d = os.environ.get("MOCK_ONESHOT_DIR")
    if not d:
        return True
    os.makedirs(d, exist_ok=True)
    marker = os.path.join(d, f"{tag}_{wp_id}".replace("/", "_"))
    if os.path.exists(marker):
        return False
    with open(marker, "w") as fh:
        fh.write("fired")
    return True


def _worktree_has(root: str, marker: str) -> bool:
    """True if any file under the reviewer's checkout already contains `marker` (e.g. an applied
    'SPEC-DECISION <id>' citation). Lets the mock reviewer recognize a VERIFICATION re-review -- the
    agreed fix is already present -- and APPROVE instead of re-proposing the resolution."""
    if not root or not os.path.isdir(root):
        return False
    for dp, _dn, fns in os.walk(root):
        if ".agent-drop" in dp.split(os.sep):
            continue
        for fn in fns:
            if fn == "spec-decisions.md":          # match the APPLIED source citation, not the log itself
                continue
            try:
                with open(os.path.join(dp, fn), encoding="utf-8", errors="ignore") as fh:
                    if marker in fh.read():
                        return True
            except Exception:
                pass
    return False


def _stub_for(dest: str, wp_id: str, broken: bool, worktree: str = None, decision_id: str = "") -> bytes:
    ext = os.path.splitext(dest)[1].lower()
    sentinel = "BROKEN" if broken else "OK"
    # Continuity: if a PRIOR attempt of this file is already in the worktree (a rework seeded from the
    # last drop), build on it -- bump a 'rework-pass' marker to prove we edited the prior version.
    npass = 1
    if worktree:
        prior = os.path.join(worktree, *dest.split("/"))
        if os.path.isfile(prior):
            try:
                import re
                m = re.search(r"rework-pass (\d+)", open(prior, encoding="utf-8", errors="ignore").read())
                if m:
                    npass = int(m.group(1)) + 1
            except Exception:
                pass
    mark = f"rework-pass {npass}"
    dec = f"// SPEC-DECISION {decision_id} (applied per reviewer consensus)\n" if decision_id else ""
    decp = f"SPEC-DECISION {decision_id}\n" if decision_id else ""
    if ext in (".hpp", ".h", ".hh", ".ipp"):
        return f"#pragma once\n// {wp_id} :: {dest}\n// status {sentinel}\n// {mark}\n{dec}".encode()
    if ext in (".cpp", ".cc", ".cxx"):
        return (f"// {wp_id} :: {dest}\n// status {sentinel}\n// {mark}\n{dec}"
                f"int test_{abs(hash(dest)) % 1000}() {{ return 0; }}\n").encode()
    return f"{wp_id} :: {dest}\nstatus {sentinel}\n{mark}\n{decp}".encode()


_ATTEST_EXT = {".hpp": "cpp", ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp", ".hh": "cpp", ".ipp": "cpp",
               ".h": "c", ".c": "c", ".cs": "csharp", ".py": "python", ".rs": "rust"}


def _find_workspace(start):
    d = os.path.abspath(start or ".")
    for _ in range(40):
        if os.path.isdir(os.path.join(d, ".claude", "skills")):
            return d
        p = os.path.dirname(d)
        if p == d:
            break
        d = p
    return None


def _attest_skills(wp, worktree):
    """Quote a real line from each relevant skill's SKILL.md, like an agent that consulted it."""
    names = []
    for path in (wp.artifact_paths() if wp else []):
        n = _ATTEST_EXT.get(os.path.splitext(path)[1].lower())
        if n and n not in names:
            names.append(n)
    ws = _find_workspace(worktree)
    out = []
    for n in names:
        quote = ""
        if ws:
            for base in (".claude", ".agents"):
                md = os.path.join(ws, base, "skills", n, "SKILL.md")
                if os.path.isfile(md):
                    for line in open(md, encoding="utf-8", errors="ignore"):
                        s = line.strip()
                        if len(s) >= 16 and not s.startswith("---"):
                            quote = s
                            break
                if quote:
                    break
        out.append({"name": n, "quote": quote})
    return out


def do_implementer(args) -> int:
    drop = args.drop
    os.makedirs(drop, exist_ok=True)
    model = cc.parse(open(args.cc, encoding="utf-8-sig").read())
    wp = model.by_id.get(args.wp)
    if wp is None:
        _write(os.path.join(drop, "error.txt"), f"unknown package {args.wp}".encode())
        return 0

    # started + heartbeat
    _write(os.path.join(drop, "started.json"),
           json.dumps({"agent_id": args.id, "turn_seq": args.turn,
                       "role": "implementer", "wp_id": args.wp}).encode())
    _write(os.path.join(drop, "heartbeat"), b"hb")

    if os.environ.get("MOCK_NO_OUTPUT") == args.wp and _oneshot(args.wp, "noout"):
        # leave only started/heartbeat, no .done -> the runner sees a stall/timeout
        return 0

    broken = ((os.environ.get("MOCK_BREAK_VALIDATION") == args.wp and _oneshot(args.wp, "val"))
              or os.environ.get("MOCK_ALWAYS_FAIL") == args.wp)   # always-broken: exhausts max_rework_iters
    decision_id = ""
    _sd = os.path.join(args.worktree or "", "SPEC-DECISION.txt")
    if os.path.isfile(_sd):
        try:
            decision_id = open(_sd, encoding="utf-8", errors="ignore").readline().replace("SPEC-DECISION", "").strip()
        except Exception:
            decision_id = ""
    # If a real solution file is provided next to the command center
    # (examples/.../solutions/<wp_id>/<dest>), ship THAT -- so an example with a real validate command
    # (e.g. pytest) actually passes under the mock. Otherwise emit a placeholder stub. Backward-compatible:
    # a fixture with no solutions/ dir (like the self-test's mini-lib) still gets stubs, exactly as before.
    sol_root = os.path.join(os.path.dirname(os.path.abspath(args.cc)), "solutions", args.wp)
    files = []
    for dest in wp.artifact_paths():
        sol = os.path.join(sol_root, *dest.split("/"))
        if os.path.isfile(sol) and not broken:
            with open(sol, "rb") as fh:
                data = fh.read()
        else:
            data = _stub_for(dest, args.wp, broken, args.worktree, decision_id)
        src_rel = "files/" + dest
        _write(os.path.join(drop, *src_rel.split("/")), data)
        sha = _sha256(data)
        if os.environ.get("MOCK_BREAK_HASH") == args.wp and _oneshot(args.wp, "hash"):
            sha = "0" * 64  # wrong on purpose
        files.append({"src": src_rel, "dest": dest, "sha256": sha,
                      "work_product_class": wp.wp_class})

    if os.environ.get("MOCK_BREAK_SCOPE") == args.wp and _oneshot(args.wp, "scope"):
        bad_dest = "testing/CMakeLists.txt"  # shared file, not a declared artifact -> out of scope
        data = b"# illicit shared-file edit\n"
        src_rel = "files/" + bad_dest
        _write(os.path.join(drop, *src_rel.split("/")), data)
        files.append({"src": src_rel, "dest": bad_dest, "sha256": _sha256(data),
                      "work_product_class": wp.wp_class})

    att = _attest_skills(wp, args.worktree)
    if os.environ.get("MOCK_BAD_ATTEST") == args.wp and _oneshot(args.wp, "badattest"):
        att = [{"name": (e.get("name") or "cpp"), "quote": "not a real quote from the skill file"}
               for e in (att or [{"name": "cpp"}])]
    manifest = {
        "schema_version": 1, "work_package_id": args.wp, "role": "implementer",
        "baseline_rev": args.baseline,
        "files": files,
        "commands_run": [{"cmd": "mock-smoke", "cwd": args.worktree, "exit_code": 0,
                          "summary": "advisory smoke ok"}],
        "smoke_results": [], "notes": "mock implementer",
        "skills_consulted": att,
    }
    _write(os.path.join(drop, "patch_manifest.json"),
           json.dumps(manifest, indent=2).encode())
    _write(os.path.join(drop, f"{args.wp}.done"),
           json.dumps({"agent_id": args.id, "turn_seq": args.turn, "wp_id": args.wp}).encode())
    return 0


def do_reviewer(args) -> int:
    drop = args.drop
    os.makedirs(drop, exist_ok=True)
    _write(os.path.join(drop, "started.json"),
           json.dumps({"agent_id": args.id, "turn_seq": args.turn,
                       "role": "reviewer", "wp_id": args.wp}).encode())
    _write(os.path.join(drop, "heartbeat"), b"hb")
    if (os.environ.get("MOCK_REVIEW_FAULT_ALWAYS") == args.wp
            or (os.environ.get("MOCK_REVIEW_FAULT") == args.wp and _oneshot(args.wp, "revfault"))):
        # reviewer cannot produce a verdict: write .done but NO review.json -> a review fault
        _write(os.path.join(drop, f"{args.wp}.done"),
               json.dumps({"agent_id": args.id, "turn_seq": args.turn, "wp_id": args.wp}).encode())
        return 0
    _m = cc.parse(open(args.cc, encoding="utf-8-sig").read())
    _att = _attest_skills(_m.by_id.get(args.wp), args.worktree)
    if os.environ.get("MOCK_REVIEWER_NO_ATTEST") == args.wp:
        _att = []   # reviewer OMITS skills attestation -> exercises the attestation soften/hard gate
    if os.environ.get("MOCK_DELIBERATE") == args.wp:
        d = os.environ.get("MOCK_ONESHOT_DIR") or tempfile.gettempdir()
        os.makedirs(d, exist_ok=True)
        cf = os.path.join(d, ("delib_" + args.wp).replace("/", "_"))
        n = (int(open(cf).read() or "0") if os.path.isfile(cf) else 0) + 1
        open(cf, "w").write(str(n))
        if n == 2:   # independent review #2 disagrees -> a split
            review = {"verdict": "rework", "reason": "spec-gap", "artifact_ptr": "include/mini/core.hpp",
                      "clause_ptr": "acceptance#1: contested macro", "notes": "independent #2: contested reading",
                      "skills_consulted": _att}
        else:        # review #1 and BOTH deliberation turns approve -> consensus accept
            review = {"verdict": "approved", "reason": None, "artifact_ptr": None, "clause_ptr": None,
                      "notes": "approve (consensus)", "skills_consulted": _att}
        _write(os.path.join(drop, "review.json"), json.dumps(review, indent=2).encode())
        _write(os.path.join(drop, f"{args.wp}.done"),
               json.dumps({"agent_id": args.id, "turn_seq": args.turn, "wp_id": args.wp}).encode())
        return 0
    if os.environ.get("MOCK_SYNTH") == args.wp:
        # VERIFICATION re-review: the agreed synthesis is already applied + cited in the candidate ->
        # APPROVE (settled; do not re-propose). Mirrors the verification prompt the real reviewer gets.
        if _worktree_has(args.worktree, "SPEC-DECISION"):
            review = {"verdict": "approved", "reason": None,
                      "notes": "verify: agreed resolution applied + cited", "skills_consulted": _att}
            _write(os.path.join(drop, "review.json"), json.dumps(review, indent=2).encode())
            _write(os.path.join(drop, f"{args.wp}.done"),
                   json.dumps({"agent_id": args.id, "turn_seq": args.turn, "wp_id": args.wp}).encode())
            return 0
        d = os.environ.get("MOCK_ONESHOT_DIR") or tempfile.gettempdir()
        os.makedirs(d, exist_ok=True)
        cf = os.path.join(d, ("synth_" + args.wp).replace("/", "_"))
        n = (int(open(cf).read() or "0") if os.path.isfile(cf) else 0) + 1
        open(cf, "w").write(str(n))
        if n == 1:
            review = {"verdict": "approved", "reason": None, "skills_consulted": _att}
        elif n == 2:
            review = {"verdict": "rework", "reason": "spec-gap", "artifact_ptr": "include/mini/core.hpp",
                      "clause_ptr": "acceptance#1", "notes": "contested: must satisfy both A and B",
                      "skills_consulted": _att}
        else:   # deliberation: BOTH reviewers state the SAME concrete resolution -> consensus change
            review = {"verdict": "rework", "reason": "spec-gap", "artifact_ptr": "include/mini/core.hpp",
                      "clause_ptr": "acceptance#1", "notes": "propose synthesis", "skills_consulted": _att,
                      "proposed_resolution": "define COMBINED(x) as OPTION_A(x) and OPTION_B(x) (compose both)"}
        _write(os.path.join(drop, "review.json"), json.dumps(review, indent=2).encode())
        _write(os.path.join(drop, f"{args.wp}.done"),
               json.dumps({"agent_id": args.id, "turn_seq": args.turn, "wp_id": args.wp}).encode())
        return 0
    if os.environ.get("MOCK_REVIEW_FLAP") == args.wp:
        d = os.environ.get("MOCK_ONESHOT_DIR") or tempfile.gettempdir()
        os.makedirs(d, exist_ok=True)
        cf = os.path.join(d, ("flap_" + args.wp).replace("/", "_"))
        n = (int(open(cf).read() or "0") if os.path.isfile(cf) else 0) + 1
        open(cf, "w").write(str(n))
        if n % 2 == 1:
            review = {"verdict": "approved", "reason": None, "artifact_ptr": None,
                      "clause_ptr": None, "notes": "mock flap: approve", "skills_consulted": _att}
        else:
            review = {"verdict": "rework", "reason": "spec-gap", "artifact_ptr": "include/mini/core.hpp",
                      "clause_ptr": "acceptance#1: contested", "notes": "mock flap: rework",
                      "skills_consulted": _att}
        _write(os.path.join(drop, "review.json"), json.dumps(review, indent=2).encode())
        _write(os.path.join(drop, f"{args.wp}.done"),
               json.dumps({"agent_id": args.id, "turn_seq": args.turn, "wp_id": args.wp}).encode())
        return 0
    if os.environ.get("MOCK_REVIEW_REWORK") == args.wp and _oneshot(args.wp, "review"):
        review = {"verdict": "rework", "reason": "review-finding",
                  "artifact_ptr": args.wp, "clause_ptr": "acceptance#1",
                  "notes": "mock reviewer: wants a change", "skills_consulted": _att}
    else:
        review = {"verdict": "approved", "reason": None, "artifact_ptr": None,
                  "clause_ptr": None, "notes": "mock reviewer: looks good", "skills_consulted": _att}
    _write(os.path.join(drop, "review.json"), json.dumps(review, indent=2).encode())
    _write(os.path.join(drop, f"{args.wp}.done"),
           json.dumps({"agent_id": args.id, "turn_seq": args.turn, "wp_id": args.wp}).encode())
    return 0


def _detect_harness_subdir(infra_root: str) -> str:
    """Find the folder under the infra root that holds the harness (tools/run_tests.py or testing/),
    returning its relative path ("" if at the root). Stands in for the analyst's reasoning."""
    if not infra_root or not os.path.isdir(infra_root):
        return ""
    if os.path.isfile(os.path.join(infra_root, "tools", "run_tests.py")):
        return ""
    try:
        for e in sorted(os.listdir(infra_root)):
            full = os.path.join(infra_root, e)
            if os.path.isdir(full) and (os.path.isfile(os.path.join(full, "tools", "run_tests.py"))
                                        or os.path.isdir(os.path.join(full, "testing"))):
                return e
    except OSError:
        pass
    return ""


def do_infra(args) -> int:
    """Mock infra analyst: inspect the infra tree (--worktree) and emit infra-adapter.json — the
    descriptor the deterministic runner then consumes for seeding, class roots, and validation."""
    drop = args.drop
    os.makedirs(drop, exist_ok=True)
    _write(os.path.join(drop, "started.json"),
           json.dumps({"agent_id": args.id, "role": "infra", "wp_id": args.wp}).encode())
    _write(os.path.join(drop, "heartbeat"), b"hb")
    sub = _detect_harness_subdir(args.worktree)
    adapter = {
        "name": "mock-cpp-harness",
        "harness_subdir": sub,
        "seed": ["tools/**", "testing/**", "cmake/**"],
        "class_roots": {"FUNC": ["include/**"],
                        "TEST": ["testing/tests/**", "testing/tests/compile_fail/**", "examples/**"]},
        "validate": {
            "command": ["python3", "tools/run_tests.py", "--backend", "auto"],
            "cwd": ".",
            "summary_regex": r"SUMMARY\b.*?result=([A-Za-z_]+)",
            "pass_token": "OK",
            "summary_json": "testing/build/summary.json",
        },
    }
    _write(os.path.join(drop, "infra-adapter.json"), json.dumps(adapter, indent=2).encode())
    _write(os.path.join(drop, f"{args.wp}.done"),
           json.dumps({"agent_id": args.id, "wp_id": args.wp}).encode())
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--drop", required=True)
    ap.add_argument("--worktree", default="")
    ap.add_argument("--wp", required=True)
    ap.add_argument("--wp-class", default="")
    ap.add_argument("--role", required=True)
    ap.add_argument("--cc", required=True)
    ap.add_argument("--id", default="mock")
    ap.add_argument("--turn", default="0")
    ap.add_argument("--baseline", default="rr-mock")
    args = ap.parse_args(argv)
    if _sandbox_denies(args.drop):
        # Exactly what codex does when its drop-box is outside the writable roots: print the refusal
        # to stdout (the runner captures it) and write NOTHING — so no .done, no manifest.
        print(f"Blocked: the required drop-box path is outside the sandbox writable roots "
              f"(cwd={os.getcwd()}). Access to {args.drop} is denied. No files were written.")
        return 0
    if args.role == "reviewer":
        return do_reviewer(args)
    if args.role == "infra":
        return do_infra(args)
    return do_implementer(args)


if __name__ == "__main__":
    raise SystemExit(main())

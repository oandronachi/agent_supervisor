#!/usr/bin/env python3
"""Focused test of the AI-infra-adapter flow (reuses the selftest fixtures + mock agents).

Verifies the full loop on the hermetic mini-lib: the runner has the (mock) AI analyst READ the infra
docs/tree and GENERATE `infra-adapter.json`, persists it under `_runner/`, builds the scope guard
from it, seeds the harness per its globs, validates with its command, and drives the backlog to a
finalized codebase — proving the Python scripts use the AI-generated adapter deterministically.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import selftest  # noqa: E402  (reuse its mini-lib setup + mock wiring)
from agent_supervisor.notify import Notifier  # noqa: E402
from agent_supervisor.runner import DevRunner  # noqa: E402


def main() -> int:
    print("=== infra-adapter flow: AI reads infra MD -> generates adapter -> scripts use it ===")
    tmp = tempfile.mkdtemp(prefix="ddr-infra-")
    try:
        proj = selftest._setup(tmp)
        cfg = selftest._load(proj, selftest._config(tmp))   # infra present; no descriptor yet
        result = DevRunner(cfg, Notifier(cfg)).run(max_turns=200)

        model = selftest._parse_cc(cfg)
        fin, tot = model.counts()
        adapter_path = os.path.join(cfg.runner_root, "infra-adapter.json")
        runlog = open(cfg.runlog_path, encoding="utf-8").read() if os.path.isfile(cfg.runlog_path) else ""

        assert result == "complete", f"expected complete, got {result}"
        assert (fin, tot) == (6, 6), f"expected 6/6, got {fin}/{tot}"
        # the AI analyst turn ran (archived under the dedicated infra wp) and persisted its descriptor
        assert "wp=__infra__ (infra)" in runlog, "the infra-analyst turn did not run"
        assert os.path.isfile(adapter_path), "AI-generated infra-adapter.json not persisted under _runner/"
        spec = json.load(open(adapter_path, encoding="utf-8"))
        # the descriptor came from the analyst (not the built-in C++ fallback)
        assert spec["name"] == "mock-cpp-harness", f"adapter not analyst-generated (name={spec['name']})"
        # the scripts consumed it: class roots drive the scope guard, command drives validation
        assert spec["class_roots"]["FUNC"] == ["include/**"], spec["class_roots"]
        assert "testing/tests/**" in spec["class_roots"]["TEST"], spec["class_roots"]
        assert spec["validate"]["command"][1].endswith("run_tests.py"), spec["validate"]["command"]
        impl = json.load(open(os.path.join(cfg.implementation_root, "implementation-manifest.json"),
                              encoding="utf-8"))
        assert impl["mode"] == "full", f"expected full (descriptor harness ran), got {impl['mode']}"
        # FUNC artifacts (allowed by the descriptor's class roots) were published
        assert os.path.isfile(os.path.join(cfg.implementation_root, "include", "mini", "core.hpp"))

        print(f"  adapter generated: name={spec['name']} subdir='{spec['harness_subdir']}' "
              f"class_roots={json.dumps(spec['class_roots'])}")
        print(f"  validate command: {spec['validate']['command']}")
        print(f"  result={result} finalized={fin}/{tot} mode={impl['mode']}")
        print("  PASS (AI-generated infra adapter produced, persisted, and used by the scripts)")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())

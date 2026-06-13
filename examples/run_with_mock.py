#!/usr/bin/env python3
"""Run any bundled example with the deterministic MOCK agent -- no codex/claude subscription needed.

    python examples/run_with_mock.py <agent> <level> [output-dir]
        <agent>  codex | claude
        <level>  1 (command-center only) | 2 (+docs) | 3 (+docs+infra, real pytest)

It wires tools/mock_agent.py as the single agent (skills off, self-review) and invokes run.py with the
right --command-center / --docs / --infra / --infra-descriptor for the level. For level 3 the mock ships
the real solution files (examples/<agent>/3-with-infra/solutions/), so the pytest suite genuinely passes
-- demonstrating the full implement -> validate -> review -> finalize loop deterministically.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))     # examples/
REPO = os.path.dirname(HERE)                          # repo root (holds run.py, tools/)
MOCK = os.path.join(REPO, "tools", "mock_agent.py")
LEVELS = {"1": "1-command-center-only", "2": "2-with-docs", "3": "3-with-infra"}


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) < 2 or argv[0] not in ("codex", "claude") or argv[1] not in LEVELS:
        print(__doc__)
        return 2
    agent, level = argv[0], argv[1]
    base = os.path.join(HERE, agent, LEVELS[level])
    out = argv[2] if len(argv) > 2 else os.path.join(REPO, "_out", f"{agent}-{level}-mock")

    # Run against a throwaway COPY of the example: the runner rewrites the command center's status/ledger
    # in place as packages finalize, so this keeps the shipped example pristine and always re-runnable.
    work = tempfile.mkdtemp(prefix=f"tk-{agent}-{level}-")
    ex = os.path.join(work, "example")
    shutil.copytree(base, ex)

    # The mock plays whatever role the runner assigns; tokens in {curly braces} are substituted per turn.
    mock_cmd = [sys.executable, MOCK, "--role", "{role}", "--drop", "{drop_box}",
                "--worktree", "{worktree_path}", "--wp", "{wp_id}", "--wp-class", "{wp_class}",
                "--cc", "{command_center_path}", "--id", "{agent_id}", "--turn", "{turn_seq}"]
    cfg = {
        "first_agent": agent,
        "require_cross_vendor_review": False,   # single agent -> it self-reviews (degraded-same-vendor)
        "allow_degraded_review": True,
        "required_approvals": 1,
        "print_prompt": False,
        "agents": [{
            "name": agent, "vendor": "openai" if agent == "codex" else "anthropic",
            "driver": "cli", "drop_box": f".{agent}-drop",
            "roles": ["implementer", "reviewer"], "role_bias": "implementer",
            "require_hash": agent == "codex", "cli_command": mock_cmd, "skills_enabled": False,
        }],
    }
    cfg_path = os.path.join(work, "runner.config.json")
    with open(cfg_path, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2)

    cmd = [sys.executable, os.path.join(REPO, "run.py"), out,
           "--command-center", os.path.join(ex, "backlog.md"), "--config", cfg_path]
    if level in ("2", "3"):
        cmd += ["--docs", os.path.join(ex, "docs")]
    if level == "3":
        cmd += ["--infra", os.path.join(ex, "infra"),
                "--infra-descriptor", os.path.join(ex, "infra-adapter.json")]
    print("running:", " ".join(cmd))
    print(f"(working copy: {ex} — the shipped example is left untouched)")
    return subprocess.call(cmd)


if __name__ == "__main__":
    raise SystemExit(main())

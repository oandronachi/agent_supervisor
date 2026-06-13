"""agent_supervisor — a deterministic local orchestrator that turns a prepared project
backlog into implemented, tested, reviewed, and finalized source code.

It drives heterogeneous coding agents through a software build: pick a work package from the command
center, implement it, validate it, review it across vendors, and finalize it — looping until the whole
backlog is `finalized` and a terminal gate is green, with the human issuing one trigger and otherwise
only receiving progress reports.

The package is organized into focused modules:

    core            shared crash-safe primitives (atomic write, sha256, utcnow, run.log)
    config          DevRunnerConfig / AgentConfig + config loading and drive checks
    command_center  the fenced-`wp`-block backlog parser, DAG, ready-set, and gate logic
    state           DevBaton (per-turn durable JSON) + per-package jsonl ledgers
    dropbox         the agent drop-box marker protocol
    manifest        patch_manifest.json parsing + hash verification
    scope           the destination scope guard
    worktree        ephemeral scoped worktrees + clean validation checkouts
    validate        infra-harness invocation + infra-degraded fallback lanes
    review          review-verdict parsing + cross-vendor / degraded-same-vendor modes
    skills          the run-start skill prep + audit gate
    agents          cli/watch drivers + per-turn implementer/reviewer prompts
    publish         atomic publishing of accepted increments + completion artifacts
    notify          progress + completion notifications
    runner          the deterministic work-loop orchestrator

New to the code? Start with `runner.py` — the work loop that ties everything together — then read
`command_center.py` (what a "work package" is) and `config.py` (how a run is configured). `core.py`
holds the crash-safe primitives that every other module writes through.
"""

__all__ = ["__version__"]
__version__ = "1.0.0"

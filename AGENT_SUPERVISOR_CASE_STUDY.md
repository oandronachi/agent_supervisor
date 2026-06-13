# agent_supervisor - Case Study

## Overview

**`agent_supervisor` is a deterministic orchestration layer for AI-native
software delivery.** It takes a prepared work-package backlog, assigns each
package to a configured implementer agent, routes the result through validation
and independent review, and repeats until the backlog is finalized and the
terminal integration gate is green.

The important design choice is that the runner is not "another coding agent."
It is the canonical state machine around the agents. It owns the command center,
the durable baton, the drop-box protocol, the validation checkout, the review
gate, publishing, ledgers, recovery, and completion artifacts. The agents do
bounded work in scoped worktrees and hand complete artifacts back to the runner.

| Area | Snapshot |
|---|---|
| **Project type** | Deterministic supervisor for multi-agent implementation runs |
| **Core language** | Python 3.9+, standard library only |
| **Primary users** | Developers running Codex, Claude Code, or other CLI-driven coding agents |
| **Execution model** | One human trigger, then package-by-package implement -> validate -> review -> finalize |
| **Inputs** | Output folder, command-center work-package file, optional docs, optional infra harness |
| **State model** | `_runner/dev_baton.json`, per-package JSONL ledgers, validation summaries, history, quarantine |
| **Agent boundary** | Agents write only to scoped drop-boxes; the runner is the sole writer of canonical state |
| **Review model** | Cross-vendor review by default, stamped degraded same-vendor review only when explicitly allowed |
| **Validation model** | Descriptor-driven harness in a clean checkout; infra-degraded fallback lanes when no descriptor exists |
| **Resilience model** | Atomic writes, crash recovery, command-center self-heal, retry/handoff/quarantine/needs-human ladder |
| **Verification** | Hermetic `selftest.py` with mock agents plus a focused infra-adapter test |

---

## The Problem

AI coding assistants are effective at local implementation work, but they are
not enough by themselves to run a software build end to end. A real backlog has
dependencies, ownership boundaries, validation requirements, review findings,
transient failures, tool crashes, quota pauses, and artifacts that must be
published only after the right gates pass.

If the agent is also the orchestrator, the workflow becomes fragile:

- State lives in conversation memory instead of durable files.
- A partial edit can be mistaken for a finished package.
- A model can validate its own work in a dirty scratch tree.
- Review can collapse into same-agent confirmation bias.
- Out-of-scope writes can leak across package boundaries.
- A crash, quota pause, or malformed handoff can lose useful work.
- A human has to keep restarting, interpreting, and reconciling the run.

`agent_supervisor` addresses that gap by separating the roles. AI agents write
and review. The runner schedules, validates, applies policy, records evidence,
and publishes.

---

## The Solution: A Deterministic Runner Around AI Agents

The runner interprets three explicit project inputs:

| Input | Purpose |
|---|---|
| `--command-center <file>` | A fenced `wp` backlog: package IDs, classes, dependencies, artifacts, acceptance criteria, and terminal gate |
| `--docs <files-or-folders>` | Read-only specification material for implementers and reviewers |
| `--infra <file-or-folder>` | Build/test harness material used to derive or load `infra-adapter.json` |

The output folder is used exactly as given. The runner writes all control state
under `<output>/_runner/` and publishes accepted files at the output root.

The per-package loop is deliberately strict:

```text
ready package
  -> mark in-progress
  -> create scoped worktree
  -> launch implementer
  -> harvest drop-box manifest
  -> verify hashes and destination scope
  -> validate in a clean checkout
  -> route to independent reviewer
  -> finalize atomically, or rework/block/quarantine
```

Agents never edit the canonical output directly. An implementer writes complete
files under `<drop-box>/files/<dest>` and a `patch_manifest.json`. A reviewer
writes a `review.json`. The runner reads those artifacts, verifies them, and is
the only process that updates the command center or publishes source files.

---

## Core Architecture

| Module | Role |
|---|---|
| `run.py` | CLI entrypoint |
| `agent_supervisor/runner.py` | Deterministic work-loop orchestrator |
| `agent_supervisor/command_center.py` | Work-package parser, DAG validation, ready-set ordering, status rewriting |
| `agent_supervisor/state.py` | Durable `DevBaton`, ledgers, resume reconciliation |
| `agent_supervisor/agents.py` | CLI/watch drivers and implementer/reviewer prompts |
| `agent_supervisor/dropbox.py` | Started/heartbeat/done protocol for agent handoff |
| `agent_supervisor/manifest.py` | `patch_manifest.json` parsing and hash verification |
| `agent_supervisor/scope.py` | Destination scope guard |
| `agent_supervisor/infra.py` | Descriptor-driven infra adapter and AI analyst path |
| `agent_supervisor/worktree.py` | Ephemeral worktrees and clean validation checkouts |
| `agent_supervisor/validate.py` | Harness invocation and infra-degraded fallback lanes |
| `agent_supervisor/review.py` | Reviewer selection, review modes, verdict parsing |
| `agent_supervisor/publish.py` | Atomic publish and completion artifacts |
| `agent_supervisor/core.py` | Atomic writes, hashes, timestamps, backups, run log helpers |
| `agent_supervisor/skills.py` | Per-agent skill discovery and attestation support |

The module split is intentionally boring: project-specific behavior is data,
not code. Backlog structure comes from the command center. Build and path rules
come from the infra descriptor. Agent launch behavior comes from
`runner.config.json`.

---

## Design Decisions

### 1. The runner is the sole writer of canonical state

Agents are powerful but untrusted workers. They can propose files and review
files, but they do not update the accepted tree, the command center, or the
runner's durable state. That keeps the system auditable and makes failure
recovery tractable.

### 2. Explicit inputs, no project-layout guessing

The output folder, command center, docs, and infra path are all explicit. The
runner does not infer a surrounding project structure from path names. This
makes runs repeatable and lets the same orchestration engine drive unrelated
stacks.

### 3. Work packages are the scheduling unit

The command center is a file of fenced `wp` blocks. Each package has an ID,
class, dependency list, artifacts, acceptance criteria, and optional terminal
gate. The runner validates the DAG and schedules only packages whose
dependencies are finalized.

This turns agent work from "continue the project" into "complete this bounded
package and hand back complete artifacts."

### 4. Drop-boxes are the agent boundary

Every agent turn uses a scoped drop-box protocol:

- `started.json` proves the turn began.
- `heartbeat` proves the turn is alive.
- `files/<dest>` contains complete replacement file contents.
- `patch_manifest.json` declares destinations, hashes, and package class.
- `<wp_id>.done` is written last.

That handoff is simple enough for agents to follow and strict enough for the
runner to validate deterministically.

### 5. Scope is enforced before validation and review

The destination scope guard checks every manifest destination against either a
declared package artifact or a class root from the infra descriptor. The
`_runner/**` namespace is never writable by agents. Shared files are not magic
exceptions; they must be explicitly owned by a package.

A clean validation result cannot override a scope violation. Out-of-scope output
is quarantined and routed as a spec gap.

### 6. Validation runs in a clean checkout

An agent may run advisory smoke checks in its worktree, but those checks never
finalize a package. The runner builds a clean checkout from the canonical
baseline plus the harvested files and runs the authoritative validate command
there.

When an `infra-adapter.json` exists, validation is full and descriptor-driven.
When no descriptor exists, validation is visibly `infra-degraded` and uses
conservative fallback lanes such as repo shape, manifest scope, detected
build/test command, and any declared command.

### 7. Infra is AI-generated once, then deterministic

The infra adapter is the harness boundary. It declares:

- where the harness lives;
- which files to seed;
- which generated/cache paths to ignore;
- which class roots each work-product class may write;
- class scheduling priority;
- the validate command and pass/fail parsing.

If no descriptor is supplied or persisted, an AI analyst turn can read the infra
docs and produce one. After that, the runner schema-checks and persists it. The
build loop then only reads deterministic JSON; there is no LLM in the validation
decision.

### 8. Review is independent by default

The preferred review path is cross-vendor: a Claude implementation is reviewed
by Codex, or a Codex implementation is reviewed by Claude. If no independent
reviewer is available, the default is to block. A same-vendor review is allowed
only when explicitly configured and is durably stamped as degraded.

Reviewers return a structured verdict:

| Field | Meaning |
|---|---|
| `verdict` | `approved` or `rework` |
| `reason` | `discovered-bug`, `spec-gap`, `failed-validation`, or `review-finding` |
| `artifact_ptr` | File or symbol under review |
| `clause_ptr` | Acceptance criterion or spec clause |
| `proposed_resolution` | Optional concrete resolution for contested specs |

Malformed or missing review output is treated as a review fault, not as an
implementation rework. The validated candidate is re-reviewed rather than
silently accepted or unfairly charged to the implementer.

### 9. Rework resumes from the prior attempt

When a reviewer returns a real finding, the implementer gets the recorded
finding and the prior attempt is re-seeded into the worktree. The prompt tells
the implementer to edit the previous files rather than restart from scratch.
The manifest still has to resubmit complete file contents.

That matters because agent rework should preserve useful work and focus on the
finding, not regenerate the package from a blank slate.

### 10. Disagreement is resolved through recorded spec decisions

When reviewers split, the runner can run a consensus deliberation. Reviewers
see each other's positions and are pushed toward a concrete resolution. If they
converge, the resolution is recorded in `spec-decisions.md` and the implementer
applies it with a citing `SPEC-DECISION <id>` source comment.

Only unresolved disagreement counts toward the oscillation guard. This prevents
the build from thrashing while still preserving a traceable record of ambiguous
or contested requirements.

### 11. Crash safety is a first-class concern

Persistence uses temp-file + fsync + `os.replace` writes in the same directory.
The design assumes a local fixed NTFS volume because atomic replace is only
atomic within one volume. The same primitive is used for baton writes, command
center rewrites, JSON summaries, and published files.

On resume, the runner reloads `dev_baton.json`. If an implementer turn was in
flight and a completed increment is already waiting in the drop-box, the runner
reuses that increment instead of relaunching the agent.

### 12. Failure is bounded and classified

Failures are not all the same. The runner records classes such as
`content-reject`, `validation-fail`, `missing-tool`, `agent-stall`,
`agent-timeout`, `quota-pause`, `review-unavailable`, and
`review-disagreement`.

The ladder is:

```text
retry -> vendor handoff -> quarantine -> needs-human
```

Quota pauses are recorded and do not count as rework. Repeated failures and
review oscillation are bounded so the run stops with evidence instead of
looping indefinitely.

---

## Worked Example: Mini-Lib With Mock Agents

The repository includes a hermetic mini-library fixture under
`tests/fixtures/mini-lib/`. The self-test copies it into a temporary output
folder, wires both agents to `tools/mock_agent.py`, and drives the same runner
loop without real agent CLIs or network access.

The fixture exercises a six-package backlog. A successful run finalizes all
packages, writes `implementation-manifest.json`, records a green terminal gate,
and publishes the expected implementation artifacts.

The self-test then deliberately injects failure modes:

| Scenario | What it proves |
|---|---|
| `happy` | End-to-end completion with mock implementer/reviewer agents |
| `sandbox` | Drop-box-only writes work under a sandboxed agent model |
| `scope_violation` | Out-of-scope destinations are rejected and quarantined |
| `validation_fail` | Clean-checkout validation drives rework |
| `review_rework` | Reviewer findings route back to implementer rework |
| `content_reject` | Hash or malformed content rejection is caught before publish |
| `degraded_review` | Same-vendor review is allowed only as an explicit degraded mode |
| `weighted_ratio` | D'Hondt implementer weighting schedules agent turns predictably |
| `crash_recovery` | A completed in-flight increment is reused on resume |
| `skills_attestation` | Required skill usage is detected and enforced |
| `review_fault_recovers` | Malformed review output triggers re-review, not rework |
| `reviewer_consensus` | Reviewer disagreement can produce a recorded spec decision |
| `review_oscillation` | Repeated unresolved disagreement escalates to a human |

The focused `tools/infra_test.py` covers the AI-infra-adapter path: the mock
analyst reads the infra material, emits `infra-adapter.json`, the runner
persists it under `_runner/`, and the full loop completes using the generated
descriptor.

---

## Outputs and Audit Trail

A completed run leaves both machine-readable and human-readable evidence.

| Output | Purpose |
|---|---|
| `_runner/dev_baton.json` | Current active turn, phase, role, agent, package, worktree, and drop-box |
| `_runner/ledgers/<wp_id>.jsonl` | Per-package event history |
| `_runner/validation/<wp_id>.json` | Validation result summaries |
| `_runner/_history/` | Archived turn artifacts |
| `_runner/quarantine/` | Rejected or malformed agent outputs |
| `_runner/infra-adapter.json` | Persisted descriptor used for validation and scope |
| `_runner/cc_history/` | Rolling command-center backups for self-heal |
| `implementation-manifest.json` | Final package/artifact/review/validation summary |
| `final-status-summary.md` | Human-readable completion report |
| `spec-decisions.md` | Append-only contested-spec decisions |
| `run.log` | Canonical progress and event log |

Superseded published files are moved out of the artifact tree into
`_historical_files/`, with relative paths preserved and each move recorded in
`_historical_files/_moved.log`. This keeps the accepted output tree clean while
retaining traceability.

---

## Why This Matters

`agent_supervisor` demonstrates a practical architecture for agentic delivery:
use AI where it is strong, but surround it with deterministic control.

It shifts the human role from turn-by-turn supervision to upfront planning and
bounded intervention. The human provides the backlog, docs, infra, and policy
configuration. The runner then enforces the workflow and asks for help only
when the evidence says automation should stop.

The design is especially relevant for larger AI-native builds because it makes
the agent contract explicit:

- Agents receive one package, one role, and one writable drop-box.
- Outputs are complete files, not conversational claims.
- Validation is independent of the agent's own workspace.
- Review is independent of implementation.
- State is durable and inspectable.
- Failures are classified and bounded.

That is the difference between "an assistant edited some files" and "a managed
software delivery run produced accepted artifacts."

---

## Limitations and Boundaries

The project deliberately does not try to solve every part of software delivery.

- It assumes a prepared command-center backlog. If upstream planning is absent,
  the run escalates or optionally routes to an upstream runner; it does not
  infer a backlog from docs.
- v1 runs one active package at a time. That simplifies state, validation, and
  review at the cost of parallel throughput.
- Cross-vendor review depends on having at least two configured reviewer-capable
  agents. Same-vendor review is possible only as an explicit degraded mode.
- Full validation depends on a usable infra descriptor and harness. Without
  that, the runner reports `infra-degraded` instead of pretending to have full
  assurance.
- It is a local orchestrator, not a hosted service. Windows/local NTFS behavior
  is part of the crash-safety contract.

Those constraints are strengths as much as limitations: they keep the runner's
trust boundary small, make failures visible, and leave project-specific
behavior in explicit inputs.

---

## What It Demonstrates

`agent_supervisor` is a compact case study in AI-native SDLC infrastructure:

- **Deterministic orchestration** around non-deterministic coding agents.
- **Durable state** instead of conversation-memory state.
- **Scoped agent writes** through drop-boxes and manifests.
- **Descriptor-driven validation** that avoids stack-specific runner code.
- **Independent review** as a hard gate before publish.
- **Crash recovery and self-healing** for long-running agent builds.
- **Human escalation** that is bounded, classified, and evidence-backed.
- **Mock-agent testing** that verifies the orchestration layer without spending
  real agent subscription turns.

The larger lesson is architectural: AI agents can be treated as replaceable
workers inside a conventional state machine. Once the state machine owns
scope, validation, review, and publishing, agentic development becomes much
closer to an auditable build system than to an extended chat session.

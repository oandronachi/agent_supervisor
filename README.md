# agent_supervisor

[![CI](https://github.com/oandronachi/agent_supervisor/actions/workflows/ci.yml/badge.svg)](https://github.com/oandronachi/agent_supervisor/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&logoColor=white)](./README.md#prerequisites)
[![Stdlib only](https://img.shields.io/badge/deps-stdlib--only-2ea44f)](./README.md#prerequisites)
[![Agent supervisor](https://img.shields.io/badge/AI-agent%20supervisor-6f42c1)](./AGENT_SUPERVISOR_CASE_STUDY.md)

## TL;DR

- **What it is:** a deterministic, hands-off orchestrator that builds a prepared backlog into finished code. For each work package it has the configured **implementer** agent write it and a **different-vendor reviewer** check it, validates against the project's own infra, and loops work → validate → review → rework → finalize until the whole backlog is `finalized` and a terminal integration gate is green.
- **Run it (one trigger):** `python run.py <output-folder> --command-center <work-packages-file> --docs "<file-or-folder>|<file-or-folder>"` — then you only get progress reports and a completion notice.
- **You provide (explicit inputs, no assumed layout):** the positional path is the output folder, used exactly as given (the runner appends nothing and assumes no surrounding project tree). `--command-center` (a file of ` ```wp ` blocks) is required; `--docs` (files and/or folders, `|`-separated) and `--infra` are optional (a file or folder; absent -> `infra-degraded` fallback lanes).
- **Weighted turns:** `--ratio <agent>=<weight>` (e.g. `--ratio codex=6 --ratio claude=3`) distributes implementer turns by D'Hondt, interleaved as evenly as possible, keyed by your configured agent names (`0` excludes an agent).
- **Generic infra:** the build/validate rules aren't hardcoded — an AI reads whatever `--infra` points at and generates an `infra-adapter.json` (harness location, per-class roots, validate command + result parsing) that the runner then uses deterministically, so any stack works without code changes. No class names or build commands are baked into the Python.
- **You get:** published source inside your output folder, the command center updated to `finalized`, per-package ledgers, and `implementation-manifest.json` + `final-status-summary.md`.
- **Agents:** the vendor CLIs you configure in `runner.config.json` (defaults: `codex` and `claude`), on personal subscriptions — no API keys (the runner scrubs them). Agents only write to a scoped drop-box; the runner is the sole writer of canonical state.
- **Guardrails:** a destination scope guard (no out-of-scope or shared-file writes), clean-checkout validation, mandatory independent review, and recorded self-resolution for recurring spec/environment failures.
- **Resilient:** on resume it reuses an in-flight implementer increment instead of re-launching the agent, requeues transient blocks, force-kills timed-out CLI process trees, and self-heals command-center issues from backups or deterministic repairs where possible.
- **Verify:** `python selftest.py` — drives a hermetic example project end-to-end with mock agents (no real CLIs, no network).
- **Requirements:** Python 3.9+ and the agent CLIs you run; the tool itself needs **no third-party packages** (standard library only). The only optional dependency is `pytest`, used by the bundled `+infra` example — install it however you like, e.g. in a virtual environment: `python -m venv .venv`, activate it, then `pip install pytest`. (A project the runner validates can bring its own environment too — its `validate.command` may invoke a venv, Docker, or WSL.)

A deterministic, hands-off orchestrator that turns a prepared project backlog into implemented,
tested, reviewed, and finalized source code. It drives heterogeneous coding agents through a software
build — pick a work package from the command center, implement it, validate it, review it across
vendors, finalize it, and loop until the whole backlog is `finalized` and a terminal integration gate
is green. The human issues **one** trigger and thereafter only receives progress reports and a
completion notice.

The design is crash-safe and auditable: accepted increments are published **atomically**, agents write
only into scoped **drop-boxes**, every turn is archived under `_runner/_history/`, and recurring
spec/environment failures are resolved by a bounded decision ladder recorded in `spec-decisions.md`.
Progress, blocked states, degraded validation, and completion are all surfaced explicitly.

## What it does, in one trigger

```bash
python run.py <output-folder> \
    --command-center <path-to-work-packages-file> \
    [--docs "<spec-file-or-folder>|<another-file-or-folder>"] \
    --infra <infra-file-or-folder>
```

Inputs are EXPLICIT — the runner assumes **no** folder structure. The positional path is the output
folder, used exactly as given (nothing is appended; all control state and the infra descriptor are
written inside it). It then drives the work loop to completion as the sole writer of canonical state:
agents only ever write into a write-scoped drop-box; the runner validates, scope-guards, reviews,
publishes, records status, and either reworks, finalizes, degrades, or records a bounded decision.

| input | flag | required | meaning |
| --- | --- | --- | --- |
| output folder | (positional) | yes | where results + control state go, used as-is (nothing appended, no layout assumed) |
| command center | `--command-center` | yes | a text file of ` ```wp ` work-package blocks |
| documentation | `--docs` | no | spec inputs, pipe-separated; each entry is a **file or folder** (folders expand to their files; a specified-but-missing entry fails the run) |
| infra harness | `--infra` | no | a **file or folder** in any layout (the AI analyst parses it); absent → `infra-degraded` |

### Useful invocations

```bash
# validate intake + backlog, then exit
python run.py "<out>" --command-center <cc> --docs <docs> --check
# advance one package, then stop
python run.py "<out>" --command-center <cc> --docs <docs> --once
# bound the run
python run.py "<out>" --command-center <cc> --docs <docs> --max-turns 50
# permit a stamped same-vendor review when no independent vendor is available
python run.py "<out>" --command-center <cc> --docs <docs> --allow-degraded-review
# weight implementer turns by configured agent name (D'Hondt interleave; weight 0 excludes an agent)
python run.py "<out>" --command-center <cc> --docs <docs> --ratio codex=6 --ratio claude=3
# supply an infra descriptor directly (skip AI inference)
python run.py "<out>" --command-center <cc> --docs <docs> --infra <path> --infra-descriptor <infra-adapter.json>
```

## What you provide, and with what structure

Three inputs carry everything project-specific. The runner code is a deterministic **interpreter** of
them — it never names or assumes a stack, language, or toolchain, so the same code drives any project
whose work packages and build harness are described by these inputs; only the inputs change.

You pass three things explicitly; **their locations are entirely up to you** — there is no required
project tree, and the runner assumes none:

- **`--command-center <file>`** (required) — a text file of ` ```wp ` blocks (the work-package DAG).
- **`--docs <a>|<b>|…`** (optional) — spec inputs, `|`-separated; each entry is a **file or a folder**
  (folders are expanded to the files they contain; a missing entry fails the run).
- **`--infra <path>`** (optional) — the build/validate harness as a **file or a folder**, in any layout.

Everything the runner produces and tracks goes **inside the output folder you name**: published
artifacts at its root, all control state under `<output>/_runner/` (`dev_baton.json`, `ledgers/`,
`_history/`, and the persisted `infra-adapter.json`), plus `implementation-manifest.json`,
`final-status-summary.md`, and `spec-decisions.md` when contested specs, environment deferrals, or
runner repairs arise. On a **fresh** run any
pre-existing content in a non-empty output folder is moved aside into a `<ts>_existing/` subfolder
(never deleted); a run that finds prior control state (`_runner/dev_baton.json`) **resumes in place**.

**1. The command center** (required) — a text file of fenced ` ```wp ` blocks, one per work package.
The `class` is **project-defined**; its writable paths come from the descriptor's `class_roots`, so you
choose whatever names fit (`API`/`TESTS`, `MAIN`/`CHECK`, `SCRIPT`/`EDITTEST`, `HANDLERS`/`MIGRATIONS`, …).

```wp
id: PKG-0010-API
class: API                 # project-defined; roots are declared in the descriptor
title: <what this package delivers>
status: not-started        # not-started -> in-progress -> awaiting-review -> finalized (+ in-rework/blocked)
review_rework_ledger: []
depends_on: []             # the dependency DAG
artifacts:                 # the files this package OWNS (literal paths or globs)
  - src/<area>/<file>
acceptance:                # what the reviewer judges "done" against
  - <a concrete, checkable criterion>
# effort_estimation: 3d    # OPTIONAL free-form estimate (e.g. "3d", "5 pts", "M") — recorded, not enforced
# terminal_gate: true      # set on the ONE final integration-gate package (depends on every leaf)
```

**2. The infra descriptor** `infra-adapter.json` — declares how to build/validate THIS project. The
AI infra-analyst produces it once from `--infra`; the runner reads it every run (no LLM in the build
loop). Nothing about the stack is hardcoded:

```json
{
  "name": "<label>",
  "harness_subdir": "harness",
  "seed": ["**"],
  "ignore": ["node_modules", "Library", "Temp", "obj", "target"],
  "class_roots": { "API": ["src/**"], "TESTS": ["tests/**"] },
  "class_priority": { "API": 0, "TESTS": 1 },
  "validate": { "command": ["bash", "tools/validate.sh"], "cwd": ".",
                "summary_regex": "SUMMARY result=([A-Za-z]+)", "pass_token": "OK", "summary_json": "" }
}
```

The class names here (`API`/`TESTS`) are **examples** — pick whatever fits the project (`MAIN`/`CHECK`,
`SCRIPT`/`EDITTEST`, `HANDLERS`/`MIGRATIONS`/`TESTS`, …). The runner privileges none.

| field | meaning |
| --- | --- |
| `class_roots` | `{CLASS: [globs]}` — the ONLY paths each class may write (the scope allowlist). **Project-defined** class names. |
| `class_priority` | `{CLASS: int}` ready-set scheduling tie-break (lower first); **optional** — omit to use the order you list `class_roots`. |
| `seed` | harness files copied into the repo so validation can run (configs, test framework, fixtures). |
| `ignore` | project-specific **regenerable** dirs never snapshotted/seeded (`node_modules`, `target/`, build caches, …). |
| `validate.command` | **required** — the build+test invocation; any virtualization (`python -m venv`, `docker run …`, WSL); the runner just runs it. |
| `summary_regex` / `pass_token` | how to read pass/fail off stdout; if absent, the command's exit code decides. |

The runner **schema-checks** the descriptor before using it: a missing/garbled required field (no
`validate.command`) is a hard error; an unknown field is a warning (ignored, so newer descriptors stay
forward-compatible); an empty `class_roots` warns (implementers may then write only their declared
artifacts). Project specifics live here, in the descriptor — never in the runner's code or in
`runner.config.json` (which is tool/org config only).

**3. Documentation** (`--docs`, optional) — the raw specs (files and/or folders) the packages cite and
the reviewer checks against. Folder entries are expanded to their files; a missing entry fails the run.

## Workflow (visual)

What you provide → what the runner does once → the per-package loop:

```mermaid
flowchart TD
  P["command center: wp DAG<br/>via --command-center"]
  I["infra: harness + docs<br/>via --infra"]
  D["documentation: specs<br/>via --docs"]
  I -- "AI infra-analyst (once)" --> ADAPT["infra-adapter.json<br/>class_roots / seed / ignore / validate"]
  P --> READY
  ADAPT --> READY
  D --> REV
  READY["ready set: DAG + class_priority"] --> IMPL["implementer turn<br/>COMPLETE files into a scoped drop-box"]
  IMPL --> GUARD["harvest + sha256 + scope guard (class_roots)"]
  GUARD --> VAL["validate in a CLEAN checkout<br/>= baseline + harvested files, run validate.command"]
  VAL -- fail --> RW["rework: re-implement from the last drop + the finding"]
  VAL -- pass --> REV["cross-vendor review vs acceptance"]
  REV -- approved --> FIN["finalize: atomic publish to the output folder"]
  REV -- "rework (finding)" --> RW
  REV -- "split (disagree)" --> CONS["deliberation -> spec-decisions.md"]
  CONS --> RW
  VAL -- "recurring env/spec failure" --> DEC["decision ladder:<br/>advisory -> override -> auto-resolve"]
  DEC --> RW
  DEC -- "terminal auto-resolve" --> FIN
  RW --> IMPL
  FIN --> READY
  READY -- "all finalized + terminal gate green" --> DONE["run complete:<br/>implementation-manifest.json + final-status-summary.md"]
```

## Prerequisites

- **Windows**, with control state and the output folder on a **local fixed NTFS drive** (no
  UNC/OneDrive/WSL2 for the control folder — the atomic `os.replace` publishes require one volume).
- **Python 3.9+**. No third-party packages required.
- **The vendor agent CLIs you configure** in `runner.config.json`. The defaults are **Codex**
  (`codex`, Pro) and **Claude Code** (`claude`, Max), but the `agents` array is open: add, remove, or
  rename agents (each entry is a vendor CLI), and the turn-order/ratio flags key on those names. All
  agents run on **personal subscriptions** — the runner **never** sets `OPENAI_API_KEY` /
  `ANTHROPIC_API_KEY` (or any vendor key); it scrubs them from each child environment and verifies they
  are blank. Cross-vendor review needs at least two distinct vendors among the configured agents.
- `git` is optional. With a git repo, `baseline_rev` is a real SHA; without, the runner uses a
  synthesized `rr-<timestamp>` revision and filesystem snapshots.

## Intake

Inputs are passed **explicitly** — the positional output folder, `--command-center`, `--docs`, and the
optional `--infra`. The runner assumes no project tree and infers nothing from path names; each input is
exactly the path you hand it (a file, or — for `--docs`/`--infra` — a file or a folder).

Which intake mode applies follows from the **output folder's own state**:

- **fresh** — no prior control state: the runner moves any pre-existing content aside (into
  `<ts>_existing/`, never deleting it) and builds the ready set from the command center.
- **resume** — prior control state is present (`_runner/dev_baton.json`): the runner recomputes the
  ready set from the on-disk statuses + ledgers and continues in place, reusing an in-flight increment
  if one is already waiting in a drop-box.

If the command center is absent the run is `needs-upstream-planning`; with `--auto-upstream` the runner
can route to an upstream planning runner and resume — it never infers a backlog from the docs.

## The command center

A single text file of fenced ` ```wp ` blocks. Prose is ignored; only the blocks are scheduled.
Required keys per block: `id`, `class` (**project-defined** — e.g. `FUNC`/`TEST`, `MAIN`/`CHECK`,
`SCRIPT`/`EDITTEST`), `title`, `status`, `review_rework_ledger`, `depends_on`, `artifacts`, and either
`acceptance` or `lanes`. Optional keys include `effort_estimation` (a free-form estimate such as `3d`,
`5 pts`, or `M` — recorded but not enforced), `terminal_gate`, `foundation_gate`, and `superseded_by`.
The six-token status lifecycle is `not-started → in-progress → awaiting-review → finalized`, with
`in-rework` and `blocked`.

Intake validation rejects duplicate IDs, unknown dependencies, cycles, invalid status tokens, missing
review ledgers, missing acceptance/lanes, mixed-class artifacts (an artifact sitting in another class's
*exclusive* root — shared/overlapping roots are allowed), and terminal gates whose dependency closure
omits a non-superseded leaf. A package is **ready** when all `depends_on` are `finalized` and its
status is `not-started` or `in-rework`; the ready set is ordered deterministically by dependency depth,
class priority, then id. v1 runs one active package at a time.

## The work loop

For each ready package:

1. mark it `in-progress`; arm a `DevBaton` for an implementer;
2. create an ephemeral scoped worktree from the latest canonical state;
3. the implementer writes complete changed files + `patch_manifest.json` into its drop-box (advisory
   smoke checks allowed, but they do not finalize). To **remove** an existing in-scope file the
   implementer lists its path in the manifest's `deletions[]`: the runner **moves** it into
   `_historical_files/<ts>_deleted_<name>_` — the exact mechanism that archives a file superseded on
   replace, so nothing is destroyed (the bytes are preserved in the archive) but consumers and the
   repo-shape existence check no longer see the original. Applied to both the validation checkout and the
   canonical repo and scope-guarded like any write; a file is never removed by merely omitting it;
4. the runner harvests the manifest, verifies hashes, runs the **destination scope guard**, and runs
   **authoritative validation in a clean checkout** (the infra harness, or fallback lanes when
   degraded);
5. validation fails → `failed-validation` rework; passes → `awaiting-review`;
6. a **different-vendor** reviewer (or a stamped degraded same-vendor review) approves or returns
   rework with a reason (`discovered-bug` | `spec-gap` | `failed-validation` | `review-finding`), an
   `artifact_ptr`, and a `clause_ptr`;
7. finalize only when validation passed **and** review approved; else `in-rework` or `blocked`.

A reviewer that returns a real finding triggers a genuine **rework**: the implementer is handed the recorded finding and **resumes from its last drop** — its previous files are re-seeded into the worktree so it *edits* them rather than restarting from a clean baseline (it still resubmits the complete manifest), and it's counted against `max_rework_iters`. Every reviewer, by contrast, reviews the candidate **fresh** — a stateless, first-time review with no prior versions, earlier reviews, or rework history. But a reviewer that *can't produce a trusted verdict* — a turn crash/timeout, a missing or garbled `review.json`, or a hard skills-attestation miss — is a **review fault**, not a rework: the validated candidate is **re-reviewed** (handing off to another reviewer when available), never re-implemented. Re-reviews are bounded by `consecutive_failure_factor × reviewer-count`; if no reviewer can produce a trusted verdict the package is **blocked as transient reviewer-unavailable** (never silently accepted, never charged to the implementer) and can be requeued on resume. When two reviewers *split* on a candidate (one approves, one reworks), a **consensus deliberation** runs first (up to `deliberation_rounds` rounds): each reviewer sees the other's position and is urged to *propose a concrete resolution* — a synthesis that honors both requirements is usually possible. Reviewers converge by a unanimous verdict **or** by stating the same proposed resolution; the agreed fix is recorded **verbatim** as a numbered entry in **`spec-decisions.md`** and applied by the implementer with a citing `SPEC-DECISION <id>` source comment; the **applied diff then goes through a fresh independent review** before finalizing. If reviewers repeatedly cannot converge, the same self-resolving ladder records an `auto-resolve` decision and adopts a deterministic resolution instead of livelocking.

**Spec-feasibility debate + self-resolving escalation (unrealistic specs, never a human).** The deliberation above resolves *reviewer* disagreement; a unified, self-resolving ladder handles a package that is **stuck because the spec itself can't be satisfied** — whether it shows up at **validate** (an infeasibility signature: a pinned dependency/version with no installable artifact, an absent toolchain, contradictory pins) or at **review** (reviewers can't converge). Every spec-decision is treated as a **hypothesis** and verified against the next outcome (a normalized *failure signature*, so "same failure" ignores version/path noise); if the same failure persists the package climbs one rung, and the **terminal rung self-resolves** so a package **never escalates to a human and never livelocks to the rework cap**:

1. **advisory** — up to two cross-vendor agents judge the spec realistic and say "fix the implementation/lock."
2. **override** — if the *same* failure recurs `spec_decision_verify_after` reworks later, a re-debate (escalated frame that *forbids* another advisory) records a `spec-override` that relaxes/repins the offending constraint.
3. **auto-resolve (terminal)** — if it *still* recurs (or the rework cap is hit, or a review can't converge), the runner records an `auto-resolve` decision and **waives the unsatisfiable lane** (only that lane; scope and the others stay enforced) — or, for a review, adopts a deterministic resolution — and **finalizes**.

Every rung is appended to **`spec-decisions.md`** (`resolved-by-consensus (spec-advisory | spec-override | auto-resolve)`) and applied via `SPEC-DECISION.txt` with a citing source comment, forming an auditable `DEC-0001 → DEC-0002 → DEC-0003` chain for later review — off the critical path, since the run is never blocked. On by default (`spec_feasibility_debate`); the trade-off of "never human" is that, as a last resort, the runner autonomously relaxes a constraint it couldn't satisfy and proceeds, recorded rather than blocked. Set `spec_feasibility_debate: false` to fall back to the legacy rework-cap halt.

### Destination scope guard

Every manifest `dest` and `deletions[]` entry is checked against a per-package allowlist: a **declared
artifact** (literal path, dotfile, common extensionless repo file such as `LICENSE`, directory subtree,
glob, or path with a `<placeholder>` segment), an **adapter class root** for the package's class, or a
durable runner-recorded **scope grant**. Shared files (lockfiles, generated indexes, shared configs, …)
and the `_runner/**` namespace are never implicit exceptions. A violation is quarantined and routed as a
`spec-gap`; clean validation and reviewer approval cannot override it. If a recurring fix needs an
out-of-scope path that is unowned or owned by an already-finalized package, the runner can record a
`scope-grant` decision and retry; paths owned by unfinalized packages stay isolated.

### Infra adapter — descriptor-driven, AI-generated

The runner is **harness-agnostic and descriptor-driven**: no class names, build commands, or stack
paths are hardcoded in the Python. Everything project-specific comes from the **infra adapter** the
runner READS each run. The descriptor (`infra-adapter.json`) declares where the harness lives, what to
seed, what to ignore, the per-class roots (the scope allowlist), an optional class scheduling priority,
the validate command, and how to parse its pass/fail result. It is schema-checked before use (missing
required field → error; unknown field → warning; empty `class_roots` → warning).

Resolution order: an explicit `--infra-descriptor`; a persisted descriptor in the **output folder**
(`_runner/infra-adapter.json`); else a one-time **AI analyst turn** that reads whatever `--infra` points
at (a folder *or* a single file, in any layout) and generates one (`infra.py`), which the runner
schema-validates and persists. With no resolvable descriptor the run is **infra-degraded** and uses
generic multi-stack fallback lanes (detected build file → conventional command, plus any
package-declared command) — it never falls back to a privileged stack. These lanes are
**self-healing**: if a detected command can't run because the project's environment isn't provisioned
(missing runtime, tool, or dependencies), the runner installs the project's declared dependencies and
retries once; if it still can't run, that lane is **skipped with a warning** rather than failing the
package — degraded mode never blocks on the runner's own inability to stand up an environment (the
authoritative gate remains a real `--infra` descriptor plus the mandatory independent review). A
command that genuinely runs and fails is still a real failure. Optionally (config `ai_self_heal: true`,
default off) a further rung runs **AI env-repair turn(s)** before degrading: up to `ai_self_heal_attempts`
shots per failure signature (default **1**), each **environment-only** — if a turn edits the package's
declared source the heal is rejected — then the command is retried. Once the shots are exhausted the
signature is *spent* and the runner falls back to **deterministic degrade-and-defer** (no more AI turns,
no human in the loop) — the guard against an endless AI-heal loop. (`env_degrade_after` sets how many
environment-class failures are tolerated before degrading; a timeout or a spent signature degrades at
once. `harness_timeout_sec` caps build/test validation time independently of agent turns.) When an
environment is *systemically* broken — the same failure degrades package after package — `env_reprobe_every`
(default **0** = off) speeds the run up: once a signature has degraded this run, the runner **skips the
doomed harness** for later packages and degrades them directly, **re-probing** with the real harness every
Nth package to catch a recovered environment. This loses no test coverage — a provisioning failure means
the package's own tests never ran anyway, so only the futile build is skipped — and a passing re-probe
immediately resumes full validation. A different stack (Rust, C#,
Node, …) needs no runner code change — only its own descriptor; the bundled examples ship a worked
Python + pytest descriptor (`examples/codex/3-with-infra/infra-adapter.json`) as **data**, not code.

## Execution & scheduling

Agents run headless from their configured personal-subscription CLIs. Each agent can lean toward
implementing or reviewing via its `role_bias` — for example, the default config makes `codex`
implementer-biased (its `workspace-write` sandbox runs local builds without spending review credit) and
`claude` reviewer-biased (review turns are shell-free for independence; implementation turns get a
narrow `Bash(...)` allowance). Explicit weights (`--ratio codex=6 --ratio claude=3`, keyed by configured
agent name) distribute implementer turns by D'Hondt highest-averages, interleaved as evenly as possible
(a weight of `0` excludes an agent); reviews always route cross-vendor. Failure classes:
`content-reject`, `validation-fail`, `missing-tool`, `agent-stall`, `agent-timeout`, `quota-pause`
(records vendor/excerpt/package/`pause_until`, does not count as rework), `review-unavailable`,
`environment-degraded`, and `needs-upstream`. Ordinary turn failures still retry or hand off and are
bounded by the consecutive-failure deadlock guard. Recurring validation/spec/review failures feed the
self-resolving decision ladder; environment failures can degrade to existence+scope with the full gate
deferred instead of being misfiled as code failures.

## Outputs

Runner-owned state lives under `<output>/_runner/` (the `dev_baton.json`, per-package
`ledgers/<wp_id>.jsonl`, `validation/`, `_history/`, `quarantine/`, `run.log`, the persisted
`infra-adapter.json`, and rolling pre-write command-center backups under `cc_history/` plus the original
`command-center.orig.md`). Accepted files are published atomically into the output folder; a pre-existing
destination is first **moved into `<output>/_historical_files/`** (its relative path preserved, renamed
`<ts>_existing_<file>_`) so superseded versions are archived out of the way instead of cluttering the
published tree with `*_existing_*` files; each move is recorded in `_historical_files/_moved.log`
(original location, archive destination, and timestamp). `_historical_files/` sits beside `_runner/` at
the output root and is excluded from worktree snapshots and harness seeding. On completion the runner
writes, at the output root:

- `implementation-manifest.json` — packages, statuses, artifacts, validation/review modes, terminal
  gate result, escalations;
- `final-status-summary.md` — the human-readable summary;
- `spec-decisions.md` — the appendable, traceable log of reviewer-consensus decisions, spec
  advisory/override/auto-resolve decisions, scope grants, environment deferrals, command-center repairs,
  foundation synthesis, and terminal-gate closure repairs; and
- `run.log` — the canonical run log.

Completion requires every non-superseded package `finalized` **and** a terminal integration gate green
— an explicit terminal package, or a runner-synthesized full-harness final gate. The completion notice
states the run/review mode (`full` | `infra-degraded` | `degraded-review`), package counts, and any
upstream escalation artifacts; per-package validation records may also show `environment-degraded` or
`build-floor` where the runner explicitly deferred a host/environment gate or validated scaffold by shape.

## Resilience & resume

- **Crash recovery.** On resume the runner reloads `dev_baton.json`; if an implementer turn was in
  flight and a completed increment is already waiting in that agent's drop-box, it **reuses that
  increment** (harvest → validate → review) instead of re-launching the agent, so a large, credit-billed
  turn is never wasted. Otherwise it reconciles statuses from the command center + ledgers: `in-progress`
  and `awaiting-review` return to ready states, transient blocks such as quota/reviewer unavailability
  requeue, and loose drop-box scratch is quarantined.
- **Command-center self-heal.** Every status/ledger write keeps a rolling pre-write backup and is
  integrity-checked before it commits — a write that would drop a package or fail to take effect is
  refused. If the live backlog is ever found unreadable, the runner restores the last known good backup.
  When validation errors are mechanically resolvable from the infra descriptor or DAG, the runner can
  also repair class/location divergence, inject a missing foundation package, and wire omitted terminal
  gate dependencies, recording each repair in `spec-decisions.md`.
- **Watch mode.** With an agent's `driver` set to `watch`, the runner only arms the baton; the per-turn
  prompt carries a turn-check preamble (a standing-session poll, or a re-checking scheduled task,
  depending on the agent) so an externally-triggered agent acts only on its turn.

See `SETUP-STATE.md` for the out-of-script setup (agent login, the exact CLI invocations and the
hard-won launch fixes) and the change log.

## Configuration

`runner.config.json` is **optional** — searched in priority order (`--config <path>`, the output
folder, its parent, the cwd, then beside `run.py`); absent, built-in defaults wire the default
`codex`/`claude` CLIs. Every key ships with an inline `_`-prefixed comment in the file (the loader
ignores `_`-prefixed keys). **All parameters are optional**; the `default` column below is what you get
by omitting one. This file is **tool/org** configuration only — anything project-specific (class roots,
class priority, the validate command) lives in the per-project infra descriptor, not here.

Regenerate a fully-commented default any time with **`python gen_config.py -o runner.config.json`** — it
plants loud `_ACTION_REQUIRED` / `_ADJUST_*` notes (in loader-ignored `_` keys) on exactly what to
change before your first run.

### Top-level parameters

| parameter | default | meaning |
| --- | --- | --- |
| `first_agent` | `"codex"` | D'Hondt tie-break: ties favor this agent, so 1:1 weights alternate starting here. |
| `default_driver` | per-agent | Global override of every agent's `driver` (`"cli"` launches the CLI each turn; `"watch"` only arms the baton for an external trigger). Delete to use each agent's own `driver`. |
| `agent_ratio` | `{}` (1:1) | Static implementer-turn weights, e.g. `{"codex": 6, "claude": 3}` — the persistent form of `--ratio <name>=<weight>` (the flag overrides). Weight `0` excludes an agent. |
| `ratio_scope` | `"implement"` | `"implement"` = the ratio governs only implementer turns (reviews stay cross-vendor independent); `"all"` = one shared counter spans **every** call (implement+review), trading independence for a global call ratio. |
| `class_priority` | `{}` | **Per-project** ready-set tie-break by class (lower = earlier), applied after dependency depth. Empty here → taken from the infra descriptor's `class_priority`, else the order classes are declared in `class_roots`. The runner hardcodes no class taxonomy. |
| `require_cross_vendor_review` | `true` | Keep the reviewer a different vendor than the implementer. |
| `allow_degraded_review` | `false` | When `true` and no independent vendor is available, run a fresh same-vendor reviewer stamped `degraded-same-vendor`; when `false` such a package is blocked. |
| `required_approvals` | `1` | Consecutive approving reviews of the same validated candidate before finalize; reviewers rotate (incl. a tagged self-review once every other agent has reviewed). |
| `infra_command` | `[]` | **Legacy degraded-mode override only.** The per-project validate command lives in the infra descriptor (`validate.command`), which supersedes this. Empty → with no resolved descriptor the run is infra-degraded and uses generic fallback lanes. |
| `infra_subdir` | `""` | Optional pin for the harness location in the degraded path; the descriptor's `harness_subdir` is authoritative when present. |
| `ai_self_heal` | `false` | Opt-in AI environment repair after an environment-class validation failure. Repairs are environment-only; source edits reject the heal. |
| `ai_self_heal_attempts` | `1` | AI environment-repair shots per failure signature before deterministic degrade-and-defer. |
| `env_degrade_after` | `2` | Environment-class failures tolerated before validation degrades to existence+scope and defers the full gate. Timeouts and spent AI-heal signatures degrade at once. |
| `env_reprobe_every` | `0` | When a systemic environment failure has degraded this run, optionally skip the doomed harness for later packages and re-probe every Nth package. `0` means never skip. |
| `harness_timeout_sec` | `0` | Timeout for build/test validation only. `0` inherits `turn_timeout_sec`; set lower to cap doomed harness runs without shortening agent turns. |
| `max_rework_iters` | `8` | K — rework attempts for one package. With `spec_feasibility_debate: true`, reaching K queues terminal auto-resolve; with it disabled, `on_rework_exhausted` applies. Keep at least `spec_debate_after_rework + 2*spec_decision_verify_after` if you want advisory and override to verify before the cap. |
| `on_rework_exhausted` | `"halt"` | Legacy behavior when `spec_feasibility_debate` is disabled: `"halt"` blocks and stops as needs-human, `"block"` blocks and keeps other work moving, `"retry"` reworks unbounded. |
| `consecutive_failure_factor` | `2` | Deadlock guard: escalate the run to needs-human after `factor × agent count` **consecutive** turn failures (timeouts/stalls/missing-tool/content-reject; quota-pause excluded), reset on any finalize. Also bounds per-candidate **review-fault** re-reviews (`factor × reviewers`) before a package is blocked. Distinct from `max_rework_iters`. |
| `oscillation_limit` | `5` | Review non-convergence threshold. With `spec_feasibility_debate: true`, reaching it records an auto-resolve review decision; with it disabled, the legacy path blocks as `review-disagreement`. `0` disables. |
| `reviewer_consensus` | `true` | On a review **split**, run a **deliberation** where reviewers propose and converge on a concrete resolution (a synthesis). Consensus → the resolution is recorded verbatim in `spec-decisions.md` and applied with a citing source comment; the applied diff is then **re-reviewed** (a fresh independent review) before finalizing. Only a genuinely irreconcilable split falls back to conservative rework. Needs ≥2 reviewer agents. |
| `deliberation_rounds` | `2` | Max deliberation rounds for reviewers to converge on a resolution before a conservative rework — more rounds, more chances to synthesize. |
| `spec_feasibility_debate` | `true` | When a package is **stuck because its spec can't be satisfied** (an infeasibility signature, `spec_debate_after_rework` stuck reworks, or a non-converging review), it climbs a **self-resolving** ladder — advisory → override → **auto-resolve** — recording each rung in `spec-decisions.md`. The terminal rung waives the unsatisfiable lane (or adopts a review resolution) and finalizes, so it **never escalates to a human** and never livelocks to the rework cap. `false` falls back to the legacy rework-cap halt. |
| `spec_decision_verify_after` | `2` | **K** — after a spec-decision is recorded, if the **same** failure (by normalized signature) recurs for this many more reworks, the decision is deemed ineffective and the package escalates a rung (advisory → override → auto-resolve). |
| `spec_debate_after_rework` | `3` | N stuck reworks on the **same** recurring failure that trigger the feasibility debate (infeasibility signatures trigger immediately). Keep below `max_rework_iters`. |
| `turn_timeout_sec` | `3600` | Hard cap on one turn. |
| `started_grace_sec` | `300` | How long to wait for a `started` marker (watch mode). |
| `heartbeat_stall_sec` | `900` | Max heartbeat age before declaring a stall. |
| `poll_interval_sec` | `15` | Drop-box poll cadence. |
| `notify_cadence_sec` | `3600` | Min spacing for routine progress pings (completion / needs-human bypass it). |
| `cc_history_keep` | `12` | Command-center self-heal: how many rolling pre-write backups to keep under `_runner/cc_history/` (the points the runner restores the backlog from if a write is found corrupt). Older ones pruned; minimum 1. |
| `workspace_root` | output's parent | Skill auto-discovery only: start of the upward search for `.claude/skills` when an agent sets no `skills_root`. |
| `auto_upstream` | `false` | If the backlog is missing, route to an upstream planning runner via `upstream_runner_path` and resume (never infers a backlog from docs). |
| `upstream_runner_path` | `null` | Path to the upstream planning runner; without it, missing-upstream is a bounded needs-human escalation. |
| `notify_console` | `true` | The always-on single-line console channel. |
| `notify_os_toast` | `false` | Opt-in Windows toast (flaky; off by default). |
| `notify_email` | `null` | `{smtp_host, smtp_port, user, password, from, to}` — immediate events only (completion / deadlock / needs-human). |
| `git_executable` | `"git"` | Git binary for worktrees + baseline SHAs (absolute path if not on PATH). Git is optional — without a repo the runner uses a synthesized `rr-<timestamp>` revision. |
| `print_prompt` | `true` | Echo each turn's exact prompt to the console (always also written to `<drop_box>/_prompt.txt`). |

### Per-agent parameters (`agents[]`)

Each roster entry defines one vendor CLI; the defaults wire `codex` and `claude`, but you can add,
remove, or rename freely. Omit any field to take its default.

| field | meaning |
| --- | --- |
| `name` | logical id, used by the ratio flags and the turn order. |
| `vendor` | e.g. `openai` / `anthropic` — keys cross-vendor review independence. |
| `driver` | `cli` (runner launches the CLI) or `watch` (runner only watches the drop-box). |
| `drop_box` | the agent's write-scoped folder name. |
| `model_hint` | free-form label baked into the per-turn `agent_id`. |
| `require_hash` | manifest must carry sha256s (`true` for a shelled agent that can hash its own output). |
| `roles` | subset of `["implementer","reviewer"]`. |
| `role_bias` | scheduling lean: `"implementer"` / `"reviewer"` / `null`. |
| `cli_command` | argv template (`{prompt_text}` / `{drop_box}` substituted). |
| `cli_command_by_role` | optional per-role argv overrides (e.g. a reviewer command with no shell). |
| `cli_cwd` | CLI working dir; empty → the scoped worktree. |
| `skills_enabled` | per-client skill prep on/off (default `true`). |
| `skills_root` | per-client authoritative skills dir; omit to auto-discover. |

The shipped `runner.config.json` documents each of these inline (and `gen_config.py` regenerates it).

## Verifying it works

A hermetic self-test drives a tiny example project end-to-end with mock agents — no real CLIs, no
network — exercising the happy path plus scope violations, validation failures, review rework,
content rejects, degraded review, weighted ratios, crash recovery, command-center self-heal, reviewer
consensus, review faults, soft deletions, scope grants, placeholder/glob artifacts, environment
degrade/re-probe, AI-heal bounds, process-tree timeout kills, foundation synthesis, terminal-gate repair,
and the auto-resolve ladder:

```bash
python selftest.py
```

## Module map

```
agent_supervisor/
  core.py            crash-safe primitives (atomic write, sha256, run.log, backups)
  config.py          DevRunnerConfig / AgentConfig + loading + drive checks
  command_center.py  the wp-block parser, DAG, ready-set, gates, status rewriter
  state.py           DevBaton + per-package jsonl ledgers + resume reconciliation
  dropbox.py         the drop-box marker protocol
  manifest.py        patch_manifest.json parsing + hash verification
  publish.py         harvest, atomic publish, soft deletions, archival/quarantine
  scope.py           the destination scope guard + descriptor-driven adapter
  infra.py           the AI-generated infra adapter (read a descriptor / infer one from the docs)
  worktree.py        ephemeral scoped worktrees + clean validation checkouts
  validate.py        infra-harness invocation + degraded/environment-aware fallback lanes
  escalation.py      pure decision ladder helpers for spec/review auto-resolve
  review.py          cross-vendor / degraded-same-vendor selection + verdict parsing
  skills.py          run-start skill sync/audit + per-turn skill pointers
  agents.py          cli/watch drivers + per-turn implementer/reviewer prompts
  notify.py          progress + completion notifications
  runner.py          the deterministic work-loop orchestrator
run.py               CLI entrypoint
gen_config.py        generate a default runner.config.json with SHOUTING adjust-notes
runner.config.json   default config (default agent wiring; commented)
SETUP-STATE.md       out-of-script setup (agent login, CLI invocations) + change log
selftest.py          end-to-end self-test with mock agents
tools/mock_agent.py  the mock implementer/reviewer/infra-analyst used by the self-test
tools/infra_test.py  focused test of the AI-infra-adapter flow
examples/            six runnable examples: codex×3 + claude×3 (command-center / +docs / +infra); see examples/README.md
tests/fixtures/mini-lib/   the hermetic fixture the self-test drives
```

## License

MIT. See [LICENSE](LICENSE).

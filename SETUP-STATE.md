# Setup state — out-of-script configuration

This file records everything configured **outside the Python scripts** that an `agent_supervisor`
run needs, plus the change log. It is generic — it applies to any dev run, not one specific project.
The scripts themselves are documented in `README.md`.

*Last updated: 2026-06-22.*

## How a dev run is wired

- **Explicit inputs (one trigger).** Run:

```bash
  python run.py "<output-folder>" \
      --command-center "<work-packages-file>" \
      [--docs "<file-or-folder>|<file-or-folder>"] \
      [--infra "<infra-file-or-folder>"]
```

  The positional path is the output folder, used exactly as given (nothing is appended; no project tree
  is assumed). `--command-center` is required, `--docs` optional (each `--docs` entry is a file or a folder —
  folders expand to their files — and a missing entry fails the run); `--infra` is optional (a file or
  folder in any layout; absent → `infra-degraded`). The runner derives the `run_slug` from the backlog
  filename and writes all of its control state under `<output-folder>/_runner/`. On a fresh run any
  pre-existing content in the output folder is moved aside into a `<ts>_existing/` subfolder (never
  deleted); a run that finds `_runner/dev_baton.json` resumes in place.
- **Control state lives under `<output-folder>/_runner/`:** `dev_baton.json` (the per-turn
  durable state), `ledgers/<wp_id>.jsonl` (per-package event history), `validation/<wp_id>.json`,
  `work/` (ephemeral worktrees/checkouts), `_history/` (archived turns and drop-boxes), `quarantine/`
  (malformed/scope-violating output), the persisted `infra-adapter.json`, `scope_grants.json`,
  `cc_history/` + `command-center.orig.md` (rolling command-center backups for self-heal), `run.log`,
  and `.repo-seeded`. The completion twins (`implementation-manifest.json`, `final-status-summary.md`,
  `run.log`) are written at the output-folder root.
- **Superseded outputs are archived, not clobbered.** When publishing an accepted file would overwrite an
  existing one, the prior file is MOVED to `<output-folder>/_historical_files/<reldir>/<ts>_existing_<name>_`
  (a sibling of `_runner/`, relative path preserved; excluded from worktree snapshots + harness seeding) so
  the published tree never accumulates `*_existing_*` clutter. Every move is appended to
  `_historical_files/_moved.log` — original location, archive destination, and timestamp. A manifest
  `deletions[]` entry uses the same mechanism with a `<ts>_deleted_<name>_` archive, so an accepted
  package can remove an in-scope file without destroying the bytes. (Only artifact publish/delete does
  this; the in-place command-center self-heal backup is unchanged.)
- **Mode:** `cli` — the runner launches the agent CLIs itself each turn (hands-off). A `watch` driver
  exists for an externally-triggered turn (a standing session or scheduled task); the per-turn prompt
  then carries a watch preamble telling the agent to check the baton and act only on its turn.
- **What each input is (all project-specificity lives here; the runner only interprets it).**
  - `--command-center <file>` — the **command center**: a text file of fenced ` ```wp ` blocks
    (`id`, a **project-defined** `class`, `title`, `status`, `depends_on`, `artifacts`, `acceptance`, an
    optional free-form `effort_estimation` (recorded, never enforced), and `terminal_gate: true` on the
    final gate). This is the dependency DAG and the per-class scope.
  - `--infra <file-or-folder>` — the build/validate harness, in any layout. From whatever it is given,
    the AI infra-analyst writes `infra-adapter.json` (persisted under the output folder's `_runner/`):
    `class_roots` (per-class writable globs), `class_priority` (optional scheduling order), `seed`
    (harness files copied in), **`ignore`** (project-specific regenerable dirs never snapshotted/seeded —
    `node_modules`, `target/`, build caches, …), and `validate` (`command` + result parsing). The
    validate command may use any virtualization — `python -m venv`, `docker run …`, WSL — the runner
    just runs it and reads pass/fail.
  - `--docs <files-and/or-folders>` — the raw specs the packages cite and the reviewer judges against
    (folders are expanded to their files).

  See `README.md` ("What you provide" + "Workflow (visual)") for the full schemas and the flow diagram.

## Platform & substrate

- **Windows**, with the control state and the implementation repo on a **local fixed NTFS drive** —
  no UNC / OneDrive / WSL2 for the control folder. The atomic publishes use `os.replace`, which is
  atomic only within one volume; `--strict-drive` hard-fails on non-fixed/UNC drives.
- **Python 3.9+.** No third-party packages. `git` optional (a real SHA baseline when present, a
  synthesized `rr-<ts>` revision + filesystem snapshots otherwise).

## Agents & licensing (the key out-of-script setup)

Both agents run **headless on personal subscriptions** — never API keys. The runner copies the
environment for each child process with `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` **removed** (and warns
at startup if either is set in its own environment).

- **OpenAI Codex (Pro).** `codex login` → ChatGPT. Launched as
  `codex exec --sandbox workspace-write --skip-git-repo-check -`, prompt fed via **stdin** (the
  trailing `-`). The `--skip-git-repo-check` flag avoids the "Not inside a trusted directory" refusal;
  passing a large prompt as an argv to a spawned non-TTY `codex exec` hangs it, which is why the
  prompt goes over stdin. Codex is **implementer-biased** (its `workspace-write` sandbox runs local
  builds without spending Claude Agent-SDK credit).
- **Anthropic Claude Code (Max).** `claude login` with Max. Launched as
  `claude -p <prompt> --permission-mode acceptEdits --allowedTools …`. Without `--permission-mode
  acceptEdits `**and** an explicit` --allowedTools `list,` claude -p` answers to stdout and never uses
  its file tools. Claude is **reviewer-biased**: review turns run with `--disallowedTools Bash`
  (shell-free for independence); implementation/reproduction turns swap in a narrow
  `Bash(cmake:*),Bash(ctest:*),Bash(python:*),…` allow list.
- **Windows launch detail.** `codex` / `claude` are npm shims (`.cmd` / `.ps1`); Python `subprocess`
  cannot launch a bare `.cmd` by name, so the cli driver resolves the path with `shutil.which` and
  wraps `.cmd`/`.bat` via `cmd /c` and `.ps1` via PowerShell. Each turn's stdout/stderr is captured to
  `_cli-stdout.txt` / `_cli-stderr.txt` in the drop-box for debugging.

## Active config choices (`runner.config.json`)

Optional; searched by priority **`--config` > the output folder > its parent > the cwd > the
runner's own folder > built-in defaults**. `run.py` prints the full search at startup. Regenerate a
fully-commented default any time with `python gen_config.py -o runner.config.json` — it emits the current
schema with SHOUTING `_ADJUST_*` / `_ACTION_REQUIRED` notes on what to change and why.

- **Drivers** — `cli` (runner launches the CLI each turn; hands-off) or `watch` (runner only arms the
  baton; an external trigger runs the agent). `default_driver: "cli"`.
- **Review independence** — `require_cross_vendor_review: true` keeps the reviewer a different vendor
  than the implementer. `allow_degraded_review: false`; when true and no independent vendor is
  available, a fresh same-vendor reviewer runs and is durably stamped `review_mode:
  degraded-same-vendor`.` required_approvals `(default` 1`) sets how many **consecutive** approvals a
  validated candidate needs before finalize; with `2`, a second independent reviewer runs after the
  first approves and the reviewers rotate (codex implements → claude reviews → codex reviews), with any
  rework/block breaking the streak.
- **Turn order** — implementer/reviewer lean is per agent via `role_bias` (the default config makes
  `codex` implementer-biased, `claude` reviewer-biased). `--ratio <name>=<weight>` (repeatable, keyed by
  configured agent name) or a static `agent_ratio` map distribute turns by D'Hondt highest-averages (e.g.
  `--ratio codex=6 --ratio claude=3` → `codex,codex,claude` repeating, evenly spread; weight **0 excludes
  an agent**). The legacy `--codex-ratio`/`--claude-ratio` flags still work, resolving onto the
  configured agents by name then vendor (so a rename still works); `run.py` prints the
  projected interleave at startup. `ratio_scope` (default `"implement"`) scopes the ratio: `"implement"`
  weights only implementer turns (reviews stay cross-vendor independent), while `"all"` makes it a
  global **call** ratio over every turn (implement+review) — which a skewed ratio pays for by
  self-reviewing (tagged `rotation-self-review`) rather than spending a turn on the other vendor.
- **Validation** — the per-project build/validate command and result parsing live in the infra
  descriptor (`validate.command`, `summary_regex`/`pass_token`, optional `summary_json`), schema-checked
  then run in a clean checkout each turn. `harness_timeout_sec` can cap validation shorter than agent
  turns. The legacy `infra_command`/`infra_subdir` keys are an OPTIONAL degraded-mode fallback only
  (default empty); with no resolvable descriptor the run is `infra-degraded` and uses generic multi-stack
  fallback lanes. Those lanes provision declared dependencies and retry when a command cannot run; if the
  environment remains unavailable, the lane is skipped with a warning rather than treated as a code
  failure. With a descriptor, environment-class harness failures can optionally run bounded AI
  environment repair (`ai_self_heal`, `ai_self_heal_attempts`) and otherwise degrade to existence+scope,
  recording that the full gate is deferred to a capable environment. `env_degrade_after` controls the
  recurrence floor; `env_reprobe_every` can skip later doomed harness attempts while periodically
  re-probing for recovery.
- **Self-healing bounds** — `spec_feasibility_debate` (default `true`) enables the unified decision
  ladder for stuck packages: advisory -> override -> auto-resolve. `spec_debate_after_rework` and
  infeasibility signatures trigger the debate; `spec_decision_verify_after` decides when a prior decision
  failed to move the same failure and the package climbs a rung. `max_rework_iters` is still the K bound,
  but with the ladder on, reaching K queues terminal auto-resolve instead of blocking for a human. When
  `spec_feasibility_debate` is disabled, `on_rework_exhausted` restores the legacy behavior: `"halt"`,
  `"block"`, or `"retry"`. `oscillation_limit` is the review non-convergence threshold; with the ladder on,
  it records an auto-resolve review decision instead of paging a human. `consecutive_failure_factor`
  still guards repeated turn failures and review faults, while `cc_history_keep` controls rolling
  command-center backups.
- **Reviewer consensus & spec decisions** — `reviewer_consensus` (default `true`): when reviewers split,
  a deliberation (up to `deliberation_rounds`, default `2`) has them *propose and converge on a concrete
  resolution* — a synthesis honoring both sides (e.g. when two reviewers each insist on a different but individually-valid criterion, the resolution composes both rather than picking one).
  Consensus comes from a unanimous verdict **or** a shared proposed resolution; the agreed fix is recorded
  **verbatim** in an appendable `spec-decisions.md` and applied with a citing `SPEC-DECISION <id>` source
  comment, then the applied diff is re-reviewed. The same log also records spec advisories/overrides,
  auto-resolve decisions, scope grants, environment deferrals, foundation synthesis, and mechanical
  command-center/terminal-gate repairs.
- **Skills (per client)** — set on each agent entry: `skills_enabled` (default `true`) runs the
  run-start skill prep for that client; `skills_root` is its authoritative skills dir (Codex reads
  `<skills_root>\.agents\skills\<name>\SKILL.md`, Claude reads `<skills_root>\.claude\skills\…`). Omit
  `skills_root` to auto-discover by walking up from `workspace_root` (defaults to the project folder).
  Each turn must cite a real SKILL.md line **or** justify why no skill applies (cite-or-justify), and an
  optional `Meta AI\skill_audit.py` under the skills root is run at startup when present.
- **Turn-order seed** — `first_agent` (default `codex`) is the D'Hondt tie-break: on equal weights the
  interleave alternates starting with it.
- **Upstream auto-fill** — `auto_upstream` (default `false`): if the command center is missing, route to the
  planning runner at `upstream_runner_path` to produce a backlog, then resume; without it (or the
  `--auto-upstream` flag) a missing backlog is a bounded `needs-human` escalation (a backlog is never
  inferred from docs).
- **Notifications** — `notify_console` (default `true`, the always-on single-line channel), `notify_os_toast`
  (default `false`, opt-in Windows toast), and `notify_email`
  (`{smtp_host, smtp_port, user, password, from, to}`; immediate events only — completion / deadlock /
  needs-human / blocked).
- **Other knobs** — `git_executable` (default `git`; set an absolute path if it isn't on PATH — git is
  OPTIONAL, the runner uses a synthesized `rr-<ts>` revision + filesystem snapshots without a repo), and
  `print_prompt` (default `true`; echo each turn's exact prompt to the console and to
  `<drop_box>/_prompt.txt` so a run is auditable).

## Resilience features

- **Crash recovery.** On startup the runner reloads `dev_baton.json`; if an implementer turn was in
  flight and a completed increment is already waiting in that agent's drop-box, it **reuses that
  increment** (harvest → validate → review) instead of re-launching the agent, so a large turn is not
  wasted. Otherwise it reconciles statuses from the command center + ledgers: transient `in-progress`
  and `awaiting-review` states return to ready states, and transient blocks such as quota or reviewer
  unavailability are requeued on resume.
- **Command-center self-heal.** Every status/ledger write keeps a rolling pre-write backup under
  `_runner/cc_history/` and is integrity-checked before it commits (a write that would drop a package
  or fail to take effect is refused). If the live backlog is ever found unreadable, the runner
  restores the last known good backup. It can also repair unambiguous class/location divergence, inject a
  missing foundation package, and wire terminal-gate dependency closure when those fixes are implied by
  the descriptor or DAG.
- **Failure ladder.** Turn failures still retry or hand off, malformed/scope-violating output is
  quarantined, and dependency-deadlock detection still exists. Recurring validation/spec/review failures
  feed the bounded decision ladder instead of looping indefinitely. `quota-pause` (subscription/credit
  exhaustion) records vendor/excerpt/package/`pause_until` and does **not** count as rework.

## Change log

*Populated from the Git history after the initial commit.*

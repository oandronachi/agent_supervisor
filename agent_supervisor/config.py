"""Configuration loading and folder resolution.

A dev run is seeded with EXPLICIT inputs (no folder-structure guessing):

  * implementation_root — the FINAL output folder, used exactly as given (nothing is appended; no
    stage subfolders are assumed);
  * --command-center     — the explicit path to the work-package backlog file (required);
  * --docs               — the raw spec inputs, '|'-separated; each entry is a file OR a folder
    (a folder is expanded to the files inside it) (OPTIONAL; absent → reviewer judges against the
    command center alone);
  * --infra              — the optional infra harness: a folder, OR a single file describing it
    (absent → `infra-degraded`).

`load_config` freezes everything the runner needs — including the control-state paths under
`<implementation_root>/_runner` — into a `DevRunnerConfig`. An optional `runner.config.json` is
searched (explicit flag, then the implementation folder, its parent, the cwd, and the runner dir);
absent, built-in defaults wire the real `codex`/`claude` subscription CLIs.

A note on the agent roster: Codex is implementer-biased (its `workspace-write` sandbox runs local
builds without spending Claude Agent-SDK credit); Claude is reviewer-biased — its review turns are
shell-free, and its implementation turns get a narrow `Bash(...)` allowance.
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field
from typing import List, Optional

RUNNER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ConfigError(Exception):
    pass


# --------------------------------------------------------------------------- #
# Agent roster.
# --------------------------------------------------------------------------- #
@dataclass
class AgentConfig:
    """One coding agent's settings.

      name              logical id ('codex' / 'claude')
      vendor            'openai' / 'anthropic' (cross-vendor review independence keys off this)
      driver            'cli' (runner launches the CLI) or 'watch' (runner only watches the drop-box)
      drop_box          the agent's write-scoped folder name, e.g. '.codex-drop'
      model_hint        free-form label baked into the per-turn agent_id
      require_hash      whether the manifest MUST carry sha256s (True for a shelled agent)
      roles             which roles this agent may take ('implementer','reviewer')
      role_bias         scheduling preference ('implementer' / 'reviewer' / None)
      cli_command       default argv template the cli driver runs ({prompt_text}/{drop_box}/… subst)
      cli_command_by_role  optional per-role argv overrides (e.g. Claude review = no Bash)
      cli_cwd           working dir for the CLI (defaults to the scoped worktree when empty)
    """
    name: str
    vendor: str
    driver: str
    drop_box: str
    model_hint: str = ""
    require_hash: bool = True
    roles: list = field(default_factory=lambda: ["implementer", "reviewer"])
    role_bias: Optional[str] = None
    cli_command: list = field(default_factory=list)
    cli_command_by_role: dict = field(default_factory=dict)
    cli_cwd: str = ""
    skills_enabled: Optional[bool] = None   # per-client override (None -> use the global cfg.skills_enabled)
    skills_root: Optional[str] = None       # per-client skills location (None -> the global cfg.skills_root)

    def command_for_role(self, role: str) -> list:
        """The argv template to launch this agent for `role`, falling back to the base command."""
        return self.cli_command_by_role.get(role) or self.cli_command


# Built-in defaults: the real personal-subscription CLIs (no API keys). Codex reads its prompt from
# stdin under a workspace-write sandbox; Claude needs acceptEdits + an explicit allow-list to write
# files. Claude's review command drops Bash entirely; its implement command adds a narrow Bash allow
# so it can compile/reproduce when assigned implementation.
DEFAULT_AGENTS = [
    {
        "name": "codex", "vendor": "openai", "driver": "cli", "drop_box": ".codex-drop",
        "model_hint": "gpt-5.5-pro", "require_hash": True,
        "roles": ["implementer", "reviewer"], "role_bias": "implementer",
        "cli_command": ["codex", "exec", "--sandbox", "workspace-write",
                        "--skip-git-repo-check", "-"],
        "cli_cwd": "",
    },
    {
        "name": "claude", "vendor": "anthropic", "driver": "cli", "drop_box": ".claude-drop",
        "model_hint": "claude-opus-4-8", "require_hash": False,
        "roles": ["implementer", "reviewer"], "role_bias": "reviewer",
        "cli_command": ["claude", "-p", "{prompt_text}", "--permission-mode", "acceptEdits",
                        "--allowedTools", "Read,Write,Edit,Glob,Grep,WebSearch,WebFetch",
                        "--disallowedTools", "Bash"],
        "cli_command_by_role": {
            "reviewer": ["claude", "-p", "{prompt_text}", "--permission-mode", "acceptEdits",
                         "--allowedTools", "Read,Glob,Grep,WebSearch,WebFetch",
                         "--disallowedTools", "Bash"],
            "implementer": ["claude", "-p", "{prompt_text}", "--permission-mode", "acceptEdits",
                            "--allowedTools",
                            "Read,Write,Edit,Glob,Grep,WebSearch,WebFetch,Bash(cmake:*),"
                            "Bash(ctest:*),Bash(python:*),Bash(python3:*),Bash(ninja:*),"
                            "Bash(git:*)"],
        },
        "cli_cwd": "",
    },
]


@dataclass
class DevRunnerConfig:
    """The fully-resolved runtime configuration for one dev run."""
    project_root: str                      # parent of the implementation folder (reporting/workspace)
    command_center_path: str
    implementation_root: str               # the FINAL output folder, used exactly as given
    runner_root: str                       # <implementation_root>/_runner
    run_slug: str
    docs_files: list = field(default_factory=list)   # explicit raw spec files (PRD/test plan/AADL/…)
    infra_root: Optional[str] = None
    infra_doc_path: Optional[str] = None   # an explicit infra doc the analyst should read (if --infra was a file)
    planning_root: Optional[str] = None
    is_legacy_layout: bool = False
    infra_degraded: bool = False
    intake_state: str = "ready"
    intake_notes: list = field(default_factory=list)

    # Control state lives under runner_root.
    baton_path: str = ""
    runlog_path: str = ""
    ledgers_dir: str = ""
    validation_dir: str = ""
    history_dir: str = ""
    quarantine_dir: str = ""

    agents: list = field(default_factory=list)
    first_agent: str = "codex"
    agent_ratio: dict = field(default_factory=dict)   # name -> relative turn weight

    # Review policy: who reviews, how independent it must be, how many approvals finalize a package.
    require_cross_vendor_review: bool = True
    allow_degraded_review: bool = False
    ai_self_heal: bool = False              # opt-in: in degraded/full validation, after a missing- or
    #                                         unbuildable-environment failure, run AI env-repair turn(s) to
    #                                         make the env runnable (environment-only; source edits are
    #                                         rejected), then retry. Default off.
    ai_self_heal_attempts: int = 1          # AI env-repair SHOTS per failure signature before giving up and
    #                                         falling back to deterministic degrade-and-defer. 1 = one shot
    #                                         (default); >1 retries. Guards against an endless AI-heal loop
    #                                         on a structurally-unfixable environment (no human needed).
    env_degrade_after: int = 2              # environment-class failures tolerated (reworked) before the
    #                                         runner DEGRADES validation to existence+scope and DEFERS the
    #                                         full gate. A timeout, or a spent AI-heal signature, degrades
    #                                         at once.
    env_reprobe_every: int = 0              # once the env is confirmed broken THIS run, SKIP the (doomed)
    #                                         harness for later packages and degrade directly -- re-probing
    #                                         with the real harness every Nth package to catch a recovered
    #                                         env. Safe: a provisioning failure means the tests never ran
    #                                         anyway, so nothing is skipped but the futile build. 0 (default)
    #                                         = always run the harness (no skipping).
    required_approvals: int = 1             # consecutive approving reviews needed before finalize
    ratio_scope: str = "implement"          # 'implement' = ratio governs implementer turns; 'all' = global call ratio over implement+review

    # Class scheduling priority: lower number = scheduled earlier when several packages are ready.
    class_priority: dict = field(default_factory=dict)        # PER-PROJECT: from the infra descriptor; {} -> order by DAG depth + id

    # Validation: the per-project build/test command normally lives in the infra descriptor, not here.
    infra_command: list = field(default_factory=list)   # OPTIONAL degraded-mode override only; the per-project validate command lives in the infra descriptor (infra-adapter.json)
    infra_subdir: str = ""                  # subfolder of infra_root holding the harness (auto-detected)

    # Self-healing bounds: how hard the runner retries/reworks before a package reaches a terminal path.
    max_rework_iters: int = 8               # K: with spec_feasibility_debate on, cap -> terminal auto-resolve; otherwise legacy on_rework_exhausted applies
    on_rework_exhausted: str = "halt"       # legacy only when spec_feasibility_debate is off: 'halt' | 'block' | 'retry'
    consecutive_failure_factor: int = 2     # deadlock guard: escalate to needs-human after (this factor * agent count) consecutive turn failures; optional, default 2
    oscillation_limit: int = 5              # review non-convergence threshold; with spec_feasibility_debate on, cap -> terminal auto-resolve; 0 disables
    reviewer_consensus: bool = True         # on a review split, run a deliberation round so reviewers reconcile (then a decision, or conservative rework)
    deliberation_rounds: int = 2            # max back-and-forth rounds for reviewers to converge on a concrete resolution before a conservative rework
    spec_feasibility_debate: bool = True    # when a package is STUCK (an infeasibility signature, or N stuck reworks on the same failure), agents debate whether the SPEC is realistic and record a spec-decision; decisions ESCALATE (advisory -> override -> auto-resolve) and the terminal rung SELF-RESOLVES (never a human). On by default.
    spec_debate_after_rework: int = 3       # N: stuck reworks on the same recurring failure that trigger the feasibility debate (infeasibility signatures trigger it immediately)
    spec_decision_verify_after: int = 2     # K: after a spec-decision is recorded, if the SAME failure recurs for this many more reworks the decision is deemed ineffective and the package escalates a rung (advisory -> override -> auto-resolve)
    turn_timeout_sec: int = 3600
    harness_timeout_sec: int = 0            # 0 = inherit turn_timeout_sec. Caps build/test VALIDATION (harness + fallback lanes) shorter than agent turns, so a doomed build/hang gives up sooner without shortening agent thinking time.
    started_grace_sec: int = 300
    heartbeat_stall_sec: int = 900
    poll_interval_sec: int = 15
    notify_cadence_sec: int = 3600
    cc_history_keep: int = 12               # how many rolling pre-write command-center backups to keep under _runner/cc_history/

    # Upstream auto-fill: only used when the command center is missing (route to a planning runner).
    auto_upstream: bool = False
    upstream_runner_path: Optional[str] = None    # path to an upstream planning runner (used only when auto_upstream)

    # Skills prep: where each agent's skill files live, and whether to run skill prep at all.
    workspace_root: Optional[str] = None    # start of the upward search for .claude/skills
    skills_root: Optional[str] = None       # explicit, authoritative skills location (the dir holding .claude/skills + .agents/skills); skips discovery
    skills_enabled: bool = True

    notify_console: bool = True
    notify_os_toast: bool = False
    notify_email: Optional[dict] = None
    git_executable: str = "git"
    print_prompt: bool = True
    config_source: Optional[str] = None

    def agent(self, name: str) -> AgentConfig:
        for a in self.agents:
            if a.name == name:
                return a
        raise ConfigError(f"unknown agent '{name}'")

    def other_agent(self, name: str) -> AgentConfig:
        for a in self.agents:
            if a.name != name:
                return a
        raise ConfigError("no other agent configured")

    def agents_with_role(self, role: str) -> list:
        return [a for a in self.agents if role in a.roles]

    def drop_box_path(self, name: str) -> str:
        return os.path.join(self.runner_root, "drops", self.agent(name).drop_box)


# --------------------------------------------------------------------------- #
# Slug + legacy detection.
# --------------------------------------------------------------------------- #
_SLUG_STRIP = re.compile(r"^(?:00-final-|00-initial-|\d{2}-)", re.IGNORECASE)
_SLUG_SUFFIX = re.compile(r"-?work-packages.*$", re.IGNORECASE)
_LEGACY_SEGMENT = re.compile(r"[\\/]0\d[ ._-]")   # a two-digit stage segment, e.g. '/03 - Planning'


def _slug_from_backlog(command_center_path: str, project_root: str) -> str:
    """Derive a stable run slug. From a backlog filename like
    '00-final-my-project-work-packages.md' -> 'my-project'. Falls back to a sanitized project
    folder name."""
    if command_center_path:
        base = os.path.basename(command_center_path)
        base = re.sub(r"\.md$", "", base, flags=re.IGNORECASE)   # drop the .md extension
        base = _SLUG_STRIP.sub("", base)      # strip a leading '00-final-' / '00-initial-' / 'NN-' prefix
        base = _SLUG_SUFFIX.sub("", base)     # strip a trailing '-work-packages...' suffix
        base = base.strip("-_ ").strip()
        if base:
            # sanitize whatever remains into a lowercase, filesystem-safe slug
            return re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-").lower()
    # No usable backlog filename -> fall back to a sanitized project-folder name.
    folder = os.path.basename(os.path.abspath(project_root)) or "project"
    return re.sub(r"[^A-Za-z0-9._-]+", "-", folder).strip("-").lower() or "project"


def _resolve_docs(docs: str):
    """Resolve the `|`-separated --docs entries -- each a free string naming a FILE or a FOLDER -- into
    a flat list of files. A folder is recursively EXPANDED into the files it contains (the folder entry
    is replaced by its files); a file is taken as-is. Returns (files, notes, missing): `files` is the
    de-duplicated absolute file list, `notes` records each folder expansion (logged to the operator),
    and `missing` lists entries that do not exist (the caller FAILS the run on any). No naming or layout
    is assumed."""
    files: List[str] = []
    notes: List[str] = []
    missing: List[str] = []
    for part in (docs or "").split("|"):       # each '|'-separated entry is one file or one folder
        s = part.strip().strip('"').strip()
        if not s:
            continue
        p = os.path.abspath(os.path.expanduser(s))
        if os.path.isfile(p):
            files.append(p)                     # a file: take it as-is
        elif os.path.isdir(p):
            # a folder: walk it and replace the entry with every file inside (hidden dirs skipped)
            found: List[str] = []
            for dp, dns, fns in os.walk(p):
                dns[:] = [d for d in sorted(dns) if not d.startswith(".")]
                for fn in sorted(fns):
                    found.append(os.path.join(dp, fn))
            files.extend(found)
            notes.append(f"docs: expanded folder '{s}' -> {len(found)} file(s)")
        else:
            missing.append(p)                   # neither file nor folder -> caller fails the run on this
    seen, uniq = set(), []
    for f in files:
        if f not in seen:
            seen.add(f)
            uniq.append(f)
    return uniq, notes, missing


# --------------------------------------------------------------------------- #
# runner.config.json discovery.
# --------------------------------------------------------------------------- #
def config_search_candidates(impl_root: str, explicit):
    """Return [(label, abspath_or_None, exists)] in priority order, de-duplicated."""
    parent = os.path.dirname(impl_root.rstrip("\\/")) if impl_root else ""
    raw = [
        ("--config", explicit),
        ("impl folder", os.path.join(impl_root, "runner.config.json") if impl_root else None),
        ("project root", os.path.join(parent, "runner.config.json") if parent else None),
        ("current dir", os.path.join(os.getcwd(), "runner.config.json")),
        ("run.py folder", os.path.join(RUNNER_DIR, "runner.config.json")),
    ]
    out, seen = [], set()
    for label, c in raw:
        if not c:
            out.append((label, None, False))
            continue
        ap = os.path.abspath(c)
        if ap in seen:
            continue
        seen.add(ap)
        out.append((label, ap, os.path.isfile(ap)))
    return out


def find_runner_json(impl_root: str, explicit) -> Optional[str]:
    for _label, path, exists in config_search_candidates(impl_root, explicit):
        if path and exists:
            return path
    return None


def _build_agents(j: dict) -> list:
    """Turn the config's 'agents' array (or the built-in DEFAULT_AGENTS when none is given) into
    AgentConfig objects. A top-level 'default_driver' in the config, if set, overrides every agent's
    own 'driver' — a single switch to flip the whole roster between 'cli' and 'watch'."""
    default_driver = j.get("default_driver")
    agents = []
    for a in j.get("agents", DEFAULT_AGENTS):
        agents.append(AgentConfig(
            name=a["name"], vendor=a.get("vendor", a["name"]),
            driver=(default_driver or a.get("driver", "cli")),
            drop_box=a.get("drop_box", f".{a['name']}-drop"),
            model_hint=a.get("model_hint", ""),
            require_hash=bool(a.get("require_hash", True)),
            roles=list(a.get("roles", ["implementer", "reviewer"])),
            role_bias=a.get("role_bias"),
            cli_command=a.get("cli_command", []),
            cli_command_by_role=dict(a.get("cli_command_by_role", {})),
            cli_cwd=a.get("cli_cwd", ""),
            skills_enabled=a.get("skills_enabled"),
            skills_root=(os.path.abspath(os.path.expanduser(a["skills_root"])) if a.get("skills_root") else None),
        ))
    return agents


def load_config(implementation_root: str, command_center: str, docs: str = None,
                infra: str = None, runner_json: str = None) -> DevRunnerConfig:
    """Build a DevRunnerConfig from explicit inputs. `implementation_root` is the FINAL output folder
    (used as-is — no stage subfolders are appended). `command_center` is required; `docs` is optional
    (absent → the reviewer judges against the command center alone); `infra` is optional (absent ->
    infra-degraded) and may be a directory OR a descriptor doc."""
    if not implementation_root:
        raise ConfigError("an implementation/output folder is required")
    if not command_center:
        raise ConfigError("--command-center is required")

    impl = os.path.abspath(os.path.expanduser(implementation_root))
    cc_path = os.path.abspath(os.path.expanduser(command_center))
    docs_files, docs_notes, docs_missing = _resolve_docs(docs)
    if docs_missing:
        raise ConfigError("--docs entries not found (each must be an existing file or folder): "
                          + "; ".join(docs_missing))
    infra_root = os.path.abspath(os.path.expanduser(infra)) if infra else None
    project_root = os.path.dirname(impl.rstrip("\\/")) or impl
    planning_root = os.path.dirname(cc_path)
    runner_root = os.path.join(impl, "_runner")

    notes: List[str] = list(docs_notes)
    if not os.path.isfile(cc_path):
        intake_state = "missing-command-center"
        notes.append(f"command center not found: {cc_path}")
    else:
        intake_state = "ready"
    # --infra is OPTIONAL and may be a FOLDER or a single FILE, in any (possibly unorganized) layout --
    # no names/structure are assumed; the AI infra-analyst makes sense of whatever it is given. A single
    # file is read directly (its folder becomes the infra root for seeding/listing). A specified-but-
    # missing path is an error (a typo must not silently degrade the run).
    infra_doc_path = None
    if infra_root:
        if os.path.isfile(infra_root):
            infra_doc_path = infra_root
            notes.append(f"infra: '{os.path.basename(infra_root)}' is a single file; the AI analyst "
                         f"will read it directly (its folder is the infra root)")
            infra_root = os.path.dirname(infra_root) or infra_root
        elif os.path.isdir(infra_root):
            notes.append(f"infra: folder '{infra_root}' will be parsed by the AI analyst (no layout assumed)")
        else:
            raise ConfigError(f"--infra path not found (must be an existing file or folder): {infra_root}")

    src = find_runner_json(impl, runner_json)
    j = {}
    if src:
        with open(src, "r", encoding="utf-8") as fh:
            j = json.load(fh)

    slug = _slug_from_backlog(cc_path, project_root)
    is_legacy = bool(_LEGACY_SEGMENT.search(cc_path))
    infra_degraded = infra_root is None
    if infra_degraded:
        notes.append("no infra -> infra-degraded (fallback lanes)")

    cfg = DevRunnerConfig(
        project_root=project_root,
        command_center_path=cc_path,
        implementation_root=impl,
        runner_root=runner_root,
        run_slug=slug,
        docs_files=docs_files,
        infra_root=infra_root,
        infra_doc_path=infra_doc_path,
        planning_root=planning_root,
        is_legacy_layout=is_legacy,
        infra_degraded=infra_degraded,
        intake_state=intake_state,
        intake_notes=notes,
        baton_path=os.path.join(runner_root, "dev_baton.json"),
        runlog_path=os.path.join(runner_root, "run.log"),
        ledgers_dir=os.path.join(runner_root, "ledgers"),
        validation_dir=os.path.join(runner_root, "validation"),
        history_dir=os.path.join(runner_root, "_history"),
        quarantine_dir=os.path.join(runner_root, "quarantine"),
        agents=_build_agents(j),
        first_agent=j.get("first_agent", "codex"),
        agent_ratio=dict(j.get("agent_ratio", {})),
        require_cross_vendor_review=bool(j.get("require_cross_vendor_review", True)),
        allow_degraded_review=bool(j.get("allow_degraded_review", False)),
        ai_self_heal=bool(j.get("ai_self_heal", False)),
        ai_self_heal_attempts=max(1, int(j.get("ai_self_heal_attempts", 1))),
        env_degrade_after=max(1, int(j.get("env_degrade_after", 2))),
        env_reprobe_every=max(0, int(j.get("env_reprobe_every", 0))),
        required_approvals=max(1, int(j.get("required_approvals", 1) or 1)),
        ratio_scope=str(j.get("ratio_scope", "implement") or "implement"),
        class_priority=dict(j.get("class_priority", {}) or {}),
        infra_command=list(j.get("infra_command", []) or []),
        infra_subdir=j.get("infra_subdir", ""),
        max_rework_iters=int(j.get("max_rework_iters", 8)),
        on_rework_exhausted=str(j.get("on_rework_exhausted", "halt") or "halt"),
        consecutive_failure_factor=max(1, int(j.get("consecutive_failure_factor", 2))),
        oscillation_limit=int(j.get("oscillation_limit", 5)),
        reviewer_consensus=bool(j.get("reviewer_consensus", True)),
        deliberation_rounds=max(1, int(j.get("deliberation_rounds", 2))),
        spec_feasibility_debate=bool(j.get("spec_feasibility_debate", True)),
        spec_debate_after_rework=max(1, int(j.get("spec_debate_after_rework", 3))),
        spec_decision_verify_after=max(1, int(j.get("spec_decision_verify_after", 2))),
        turn_timeout_sec=int(j.get("turn_timeout_sec", 3600)),
        harness_timeout_sec=int(j.get("harness_timeout_sec", 0)),
        started_grace_sec=int(j.get("started_grace_sec", 300)),
        heartbeat_stall_sec=int(j.get("heartbeat_stall_sec", 900)),
        poll_interval_sec=int(j.get("poll_interval_sec", 15)),
        notify_cadence_sec=int(j.get("notify_cadence_sec", 3600)),
        cc_history_keep=max(1, int(j.get("cc_history_keep", 12) or 12)),
        auto_upstream=bool(j.get("auto_upstream", False)),
        upstream_runner_path=j.get("upstream_runner_path"),
        workspace_root=j.get("workspace_root") or project_root,
        skills_root=(os.path.abspath(os.path.expanduser(j["skills_root"])) if j.get("skills_root") else None),
        skills_enabled=bool(j.get("skills_enabled", True)),
        notify_console=bool(j.get("notify_console", True)),
        notify_os_toast=bool(j.get("notify_os_toast", False)),
        notify_email=j.get("notify_email"),
        git_executable=j.get("git_executable", "git"),
        print_prompt=bool(j.get("print_prompt", True)),
        config_source=src,
    )
    return cfg


def validate_local_fixed_drive(cfg: DevRunnerConfig, strict: bool = False) -> list:
    """Sanity-check the control/repo folders and return human-readable warnings (empty == all good).
    The atomic os.replace publishes are only safe on a local fixed NTFS volume, so this flags
    UNC/network paths and, on Windows in strict mode, hard-fails on non-fixed drives."""
    warnings = []
    for label, d in (("implementation_root", cfg.implementation_root),
                     ("command_center", os.path.dirname(cfg.command_center_path))):
        if d.startswith("\\\\") or d.startswith("//"):
            msg = f"{label} looks like a UNC/network path (atomic replace unsafe): {d}"
            if strict:
                raise ConfigError(msg)
            warnings.append(msg)
        if sys.platform.startswith("win") and strict and os.path.isdir(d):
            try:
                # On Windows, ask the OS for the drive type; only a FIXED local disk (type 3)
                # guarantees os.replace() is atomic, which the crash-safe publishes depend on.
                import ctypes
                drive = os.path.splitdrive(os.path.abspath(d))[0] + "\\"
                dtype = ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(drive))
                if dtype != 3:  # DRIVE_FIXED
                    raise ConfigError(f"{label} drive {drive} is not fixed (type={dtype})")
            except ConfigError:
                raise
            except Exception as exc:
                warnings.append(f"could not determine drive type for {label}: {exc}")
    return warnings

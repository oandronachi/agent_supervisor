"""Agent drivers + per-turn coding-contract prompts.

This module is the boundary between the deterministic runner and the AI coding agents. It builds the
exact prompt an agent receives for an implementer or reviewer turn, and triggers the agent through a
driver.

Drivers:
  * CliAgentDriver ("cli")   — the runner LAUNCHES the agent's headless CLI each turn and waits.
    Codex runs `codex exec --sandbox workspace-write … -` (prompt on stdin). Claude runs
    `claude -p <prompt> …`; review turns are shell-free, implementation/reproduction turns get a
    narrow `Bash(...)` allowance. Both run on personal subscriptions — the runner NEVER sets
    ANTHROPIC_API_KEY / OPENAI_API_KEY and scrubs them from the child environment.
  * WatchAgentDriver ("watch") — the runner only arms state and watches the drop-box for an
    externally-triggered turn (a standing session / scheduled task). The per-turn prompt then carries
    a watch preamble (see _preamble) telling the agent to act only on its turn.

Handback model: the implementer writes COMPLETE changed files under `<drop-box>/files/<dest>` plus a
`patch_manifest.json`; the reviewer writes `review.json`. The runner harvests, validates in a clean
checkout, scope-guards, and is the sole applier of canonical state.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from typing import List, Optional

from .config import AgentConfig, DevRunnerConfig
from .state import DevBaton, ROLE_REVIEWER

API_KEY_VARS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")


@dataclass
class TriggerResult:
    launched: bool
    returncode: Optional[int] = None
    timed_out: bool = False
    detail: str = ""


def child_env() -> dict:
    """A copy of the process environment with the vendor API-key variables removed, enforcing the
    personal-subscription / no-API-key launch model (and verifying they are blank)."""
    env = dict(os.environ)
    for k in API_KEY_VARS:
        env.pop(k, None)
    return env


def api_keys_present() -> List[str]:
    """Names of any vendor API-key vars currently set in the runner's own environment (a config
    smell the runner warns about at startup)."""
    return [k for k in API_KEY_VARS if os.environ.get(k)]


# --------------------------------------------------------------------------- #
# Prompt construction.
# --------------------------------------------------------------------------- #
def _wp_brief(wp) -> str:
    """A compact, human-readable digest of the package the agent owns (definition is input-only)."""
    arts = wp.artifact_paths()
    accept = wp.acceptance or wp.lanes
    lines = [f"Package {wp.id} (class {wp.wp_class}): {wp.title}"]
    if wp.depends_on:
        lines.append("Depends on (all finalized): " + ", ".join(wp.depends_on))
    if arts:
        lines.append("Declared artifact destinations: " + "; ".join(arts))
    if accept:
        kind = "Acceptance criteria" if wp.acceptance else "Validation lanes"
        lines.append(kind + ":")
        for a in accept[:12]:
            lines.append(f"  - {a}")
    # Optional, project-defined extra fields — surfaced in the brief only if the package declares them.
    for tk in ("inputs", "traces", "notes"):
        v = wp.fields.get(tk)
        if v:
            lines.append(f"{tk}: {v if isinstance(v, str) else '; '.join(map(str, v))}")
    return "\n".join(lines)


def _locations(cfg: DevRunnerConfig, baton: DevBaton) -> str:
    parts = [f"Command center (read-only): {cfg.command_center_path}"]
    if cfg.docs_files:
        parts.append("Documentation specs to consult (read-only):")
        for d in cfg.docs_files:
            parts.append(f"  - {d}")
    if cfg.infra_root:
        parts.append(f"Infra harness (read-only): {cfg.infra_root}")
    parts.append(f"Your worktree (read / advisory build): {baton.worktree_path}")
    parts.append(f"Your drop-box (the ONLY place you may write): {baton.drop_box}")
    return "\n".join(parts)


_DROPBOX_IMPL = (
    "Drop-box protocol (write ONLY inside your drop-box):\n"
    "  1. Write started.json (agent_id, turn_seq, role=implementer, wp_id) when you begin.\n"
    "  2. Touch a 'heartbeat' file periodically while you work.\n"
    "  3. Write each COMPLETE changed file under files/<destination> — the full file contents at the "
    "destination path the infra expects: a file whose final repo path is <dest> is written at files/<dest> "
    "(e.g. dest src/app/foo.ext -> files/src/app/foo.ext). Use THIS project's own paths/extensions. "
    "Write the whole file, never a diff.\n"
    "  4. Write patch_manifest.json with schema_version 1, work_package_id, role 'implementer', "
    "baseline_rev (from the baton), and a files[] array where each entry has src (e.g. "
    "files/<dest>), dest (the file's path in the repo), sha256 (hex of the file bytes){hash_note}, "
    "and work_product_class ({wp_class}). To REMOVE an existing in-scope file, add its repo path to a "
    "deletions[] array — the runner removes it by MOVING it into _historical_files as "
    "<timestamp>_deleted_<name> (the same way a replaced file is archived; nothing is destroyed). You "
    "cannot remove a file by merely omitting it from files[]. Record any build/smoke commands you ran in "
    "commands_run[].\n"
    "  5. Optionally list any extra produced paths in output-references.txt.\n"
    "  6. Write {wp_id}.done (JSON: agent_id, turn_seq, wp_id) last, to signal completion.\n"
    "  If you cannot complete the package, write error.txt explaining why and stop."
)

_DROPBOX_REVIEW = (
    "Drop-box protocol (write ONLY inside your drop-box):\n"
    "  1. Write started.json (agent_id, turn_seq, role=reviewer, wp_id) when you begin.\n"
    "  2. Touch a 'heartbeat' file periodically while you work.\n"
    "  3. Write review.json with: verdict ('approved' or 'rework'); if rework, a reason that is "
    "EXACTLY one of discovered-bug | spec-gap | failed-validation | review-finding, plus artifact_ptr "
    "(the file/symbol at issue) and clause_ptr (the acceptance criterion or spec clause); notes; and -- "
    "when the spec is ambiguous/contested -- an optional proposed_resolution (a concrete fix the reviewers "
    "can converge on).\n"
    "  4. Write {wp_id}.done (JSON: agent_id, turn_seq, wp_id) last.\n"
    "  Do not modify any file outside your drop-box; this is an independent reasoning review."
)


# Watch-mode preambles: in watch mode the runner only arms the DevBaton; an external trigger (a
# standing session or a scheduled task) launches the agent, which must first confirm it is its turn.
_WATCH_CODEX_PREAMBLE = (
    "You are the {agent_name} agent for an agent_supervisor build, running as a STANDING WATCH "
    "session. Read the baton at {baton_path}. If active_agent is not {agent_name}, or role is not "
    "{role}, or phase is not awaiting-output, do NOT exit: sleep 15 minutes, re-read the baton, and "
    "repeat until it is your turn (or the run ends). When it is your turn:\n\n"
)
_WATCH_CLAUDE_PREAMBLE = (
    "You are the {agent_name} agent for an agent_supervisor build, launched by a STANDING "
    "SCHEDULED TASK. Read the baton at {baton_path}. If active_agent is not {agent_name}, or role is "
    "not {role}, or phase is not awaiting-output, end this run WITHOUT acting and WITHOUT disabling "
    "your scheduled task (it re-checks later; this is normal). When it is your turn:\n\n"
)


def _preamble(cfg: DevRunnerConfig, agent: AgentConfig, baton: DevBaton) -> str:
    """The framing that precedes a turn prompt. Empty for the cli driver (the runner launched the
    agent, so the body already says so); a turn-check watch preamble otherwise — a standing-session
    poll for Codex, a re-checking scheduled task for Claude/Cowork (keyed by name then vendor)."""
    if agent.driver == "cli":
        return ""
    tok = {"agent_name": agent.name, "baton_path": cfg.baton_path, "role": baton.role}
    tpl = (_WATCH_CODEX_PREAMBLE if (agent.name == "codex" or agent.vendor == "openai")
           else _WATCH_CLAUDE_PREAMBLE)
    return tpl.format(**tok)


def _rework_block(feedback, has_prior) -> str:
    """The rework framing handed to the IMPLEMENTER (only): edit your prior attempt + address the
    reviewer's recorded finding. Empty on a first attempt."""
    if not (feedback or has_prior):
        return ""
    f = feedback or {}
    dec = f.get("decision")
    if dec:
        dl = ["This rework APPLIES A RESOLVED SPEC DECISION reached by reviewer consensus -- not a new finding.",
              (f"  Decision {dec.get('id')}: {dec.get('summary') or dec.get('verdict') or ''}").rstrip(),
              (f"  Rationale: {dec.get('rationale') or ''}").rstrip(),
              "Implement that reading and ADD A SOURCE COMMENT at the artifact below that (1) states the spec "
              f"ambiguity and (2) records this decision, citing {dec.get('id')}. A copy is in SPEC-DECISION.txt "
              "in your worktree. Resubmit the COMPLETE manifest."]
        if dec.get("artifact"):
            dl.append(f"  artifact: {dec.get('artifact')}")
        return "\n".join(dl) + "\n\n"
    lines = ["This is a REWORK of a previous attempt for this package."]
    if has_prior:
        lines.append("Your previous files are ALREADY in your worktree -- READ and EDIT them to "
                     "address the finding(s) below; do NOT start from scratch. Still resubmit the "
                     "COMPLETE file set in your manifest (every declared destination), not just the "
                     "changed files.")
    findings = f.get("findings")
    if findings:
        lines.append(f"PRIOR FINDINGS TO ADDRESS -- all {len(findings)} distinct issue(s) raised for this "
                     "package so far, most recent first. Resolve EVERY one, and do NOT reintroduce a fix for "
                     "an earlier finding while addressing a newer one:")
        for i, fd in enumerate(findings, 1):
            seen = fd.get("count", 1)
            lines.append(f"  {i}." + (f" (raised {seen}x)" if seen > 1 else ""))
            if fd.get("reason"):
                lines.append(f"       - reason: {fd['reason']}")
            if fd.get("artifact_ptr"):
                lines.append(f"       - file/symbol (artifact_ptr): {fd['artifact_ptr']}")
            if fd.get("clause_ptr"):
                lines.append(f"       - clause (clause_ptr): {fd['clause_ptr']}")
            if fd.get("notes"):
                lines.append(f"       - notes: {fd['notes']}")
    elif f.get("reason") or f.get("artifact_ptr") or f.get("clause_ptr") or f.get("notes"):
        lines.append("PRIOR REVIEW FINDING TO ADDRESS:")
        if f.get("reason"):
            lines.append(f"  - reason: {f['reason']}")
        if f.get("artifact_ptr"):
            lines.append(f"  - file/symbol (artifact_ptr): {f['artifact_ptr']}")
        if f.get("clause_ptr"):
            lines.append(f"  - clause (clause_ptr): {f['clause_ptr']}")
        if f.get("notes"):
            lines.append(f"  - reviewer notes: {f['notes']}")
    return "\n".join(lines) + "\n\n"


def _spec_decisions_clause(cfg) -> str:
    """A standing instruction pointing EVERY agent (implementer or reviewer, any package, any turn,
    including after a restart) at the persistent `spec-decisions.md` log at the repo root, so prior
    OVERRIDING decisions and advisories are honored project-wide — not just by the turn that recorded
    them. Returns '' until the log exists."""
    try:
        import os
        if not os.path.isfile(os.path.join(cfg.implementation_root, "spec-decisions.md")):
            return ""
    except Exception:
        return ""
    return ("PRIOR SPEC DECISIONS — BINDING: a `spec-decisions.md` log exists at the repository root. "
            "READ it before you start and treat every entry as authoritative for the WHOLE project: keep "
            "and apply the agreed overrides/advisories (e.g. a repinned dependency or a relaxed "
            "constraint), never reintroduce a choice a decision overrode, and cite the relevant "
            "`SPEC-DECISION <DEC-id>` in a source comment where it applies.\n\n")


def build_implementer_prompt(cfg: DevRunnerConfig, agent: AgentConfig, baton: DevBaton,
                             wp, skill_clause: str, rework_feedback: dict = None,
                             has_prior: bool = False) -> str:
    from . import skills   # local import: skills has no back-dependency on agents
    hash_note = ("" if agent.require_hash
                 else " (you may omit sha256 if you have no shell to compute it; the runner verifies)")
    dropbox = _DROPBOX_IMPL.format(wp_id=wp.id, wp_class=wp.wp_class, hash_note=hash_note)
    return (
        _preamble(cfg, agent, baton) +
        f"You are the {agent.name} IMPLEMENTER for an agent_supervisor build. The runner launched "
        f"you because it is your turn; implement exactly one work package, then exit.\n\n"
        f"{_wp_brief(wp)}\n\n"
        f"{_rework_block(rework_feedback, has_prior)}"
        f"{_spec_decisions_clause(cfg)}"
        f"Locations:\n{_locations(cfg, baton)}\n\n"
        f"Rules:\n"
        f"- Produce ONLY {wp.wp_class} artifacts for this package — do not mix in another class's work.\n"
        f"- Write artifacts at destinations that match the infra's convention-based layout so they "
        f"drop in unchanged. The runner enforces a destination scope allowlist; out-of-scope writes "
        f"are rejected, so keep to this package's declared artifacts and class roots.\n"
        f"- You may run advisory smoke/build checks in your worktree; they are recorded but do NOT "
        f"finalize the package. The runner re-validates authoritatively in a clean checkout.\n"
        f"- Implement to the acceptance criteria and the cited specs; consult the documentation.\n"
        f"- {skills.documentation_clause(wp)}\n"
        f"- {skill_clause}\n\n"
        f"{dropbox}\n"
    )


def _review_frame(peer_positions) -> str:
    """The review stance line: a FIRST-TIME independent review by default, or a CONSENSUS DELIBERATION
    that shows the disagreeing reviewers' positions and asks for reconciliation."""
    if not peer_positions:
        return ("Review this as a FIRST-TIME, independent review: judge ONLY the artifacts in front of "
                "you against the declared inputs and specs. Assume no prior versions, earlier reviews, or "
                "rework history -- you have none.")
    lines = ["This is a CONSENSUS DELIBERATION round: independent reviewers DISAGREED on this candidate. "
             "Their positions:"]
    for p in peer_positions:
        d = f"  - {p.get('reviewer', 'peer')}: {p.get('verdict', '?')}"
        if p.get("verdict") == "rework":
            extra = p.get("notes") or p.get("reason") or ""
            if p.get("artifact_ptr"):
                extra = f"{p['artifact_ptr']} -- {extra}"
            d += f" -- {str(extra)[:4000]}"
        if p.get("proposed_resolution"):
            d += f"  [proposes: {str(p['proposed_resolution'])[:4000]}]"
        lines.append(d)
    lines.append("Re-examine the candidate AND the cited spec, then CONVERGE -- prefer to agree. If the "
                 "acceptance criterion is ambiguous or looks self-contradictory (e.g. it mandates two things "
                 "that seem incompatible), do NOT just hold your ground: PROPOSE A CONCRETE RESOLUTION that "
                 "honors the intent (a specific definition / macro expansion / code shape -- a synthesis that "
                 "satisfies BOTH requirements is usually possible, e.g. composing two attributes via a helper) "
                 "and put it in a 'proposed_resolution' field. If the other reviewer's proposal is workable, "
                 "ADOPT IT VERBATIM in your own 'proposed_resolution' so the team converges -- a resolution "
                 "both reviewers state becomes the recorded decision and is applied. Only a genuinely "
                 "irreconcilable conflict should be left as a plain rework.")
    return "\n".join(lines)


def _verify_frame(decision) -> str:
    """Framing for a VERIFICATION re-review: a reviewer-consensus decision was already AGREED in
    deliberation and APPLIED -- the reviewer only confirms it landed + is cited, and must NOT re-open
    the settled point (that re-litigation is exactly what finalize-direct used to avoid)."""
    d = decision or {}
    did = d.get("id", "?")
    summ = str(d.get("summary") or d.get("verdict") or "")[:600]
    rat = str(d.get("rationale") or "")[:600]
    return ("This is a VERIFICATION review, NOT a fresh judgement. Independent reviewers ALREADY reached "
            f"consensus on the fix in deliberation -- recorded as {did} in spec-decisions.md: \"{summ}\""
            + (f" (rationale: {rat})" if rat else "") + ". This candidate APPLIES that agreed resolution. "
            f"Your ONLY job is to confirm it was applied faithfully and cited with a `SPEC-DECISION {did}` "
            "source comment. APPROVE unless the agreed resolution is genuinely missing or misapplied. Do "
            "NOT re-open it, propose a different resolution, or raise new findings on the settled point.")


def build_reviewer_prompt(cfg: DevRunnerConfig, agent: AgentConfig, baton: DevBaton,
                          wp, implementer_name: str, validation_summary: dict,
                          skill_clause: str, peer_positions=None, verify_decision=None) -> str:
    from . import skills   # local import: skills has no back-dependency on agents
    vs = validation_summary or {}
    mode = vs.get("mode", "?")
    try:
        _impl_vendor = cfg.agent(implementer_name).vendor
    except Exception:
        _impl_vendor = None
    if agent.name == implementer_name:
        _stance = ("You IMPLEMENTED this package -- now review it again as a SECOND-PASS reviewer with "
                   "fresh, critical eyes: be skeptical of your own work, re-derive the acceptance "
                   "criteria from the specs, and look hard for anything you missed.")
    elif _impl_vendor is not None and agent.vendor != _impl_vendor:
        _stance = "You are an INDEPENDENT, different-vendor reviewer."
    else:
        _stance = "You are an independent reviewer (same vendor, fresh session)."
    return (
        _preamble(cfg, agent, baton) +
        f"You are the {agent.name} REVIEWER for an agent_supervisor build, reviewing work package "
        f"{wp.id} implemented by {implementer_name}. {_stance} Do one review, then exit.\n"
        f"{_verify_frame(verify_decision) if verify_decision else _review_frame(peer_positions)}\n\n"
        f"{_wp_brief(wp)}\n\n"
        f"{_spec_decisions_clause(cfg)}"
        f"Locations:\n{_locations(cfg, baton)}\n"
        f"The candidate artifacts to review are in your worktree (the clean validation checkout).\n\n"
        f"Runner validation already PASSED in a clean checkout (mode={mode}). Your job is the "
        f"independent reasoning review: check the produced artifacts against the declared inputs, the "
        f"acceptance criteria, and the cited specs. Approve only if they are genuinely met; otherwise "
        f"return rework with a precise reason, artifact_ptr, and clause_ptr.\n"
        f"- Treat DOCUMENTATION as an acceptance criterion: verify {skills.review_documentation_clause()}. "
        f"If documentation is missing, sparse, or uses the wrong comment style, return rework with reason "
        f"'review-finding', artifact_ptr the under-documented file, and clause_ptr 'documentation standard'.\n"
        f"- {skill_clause}\n\n"
        f"{_DROPBOX_REVIEW.format(wp_id=wp.id)}\n"
    )


# --------------------------------------------------------------------------- #
# Token substitution for the cli_command template.
# --------------------------------------------------------------------------- #
def _command_tokens(cfg: DevRunnerConfig, agent: AgentConfig, baton: DevBaton) -> dict:
    return {
        "drop_box": baton.drop_box,
        "worktree_path": baton.worktree_path,
        "wp_id": baton.work_package_id or "",
        "wp_class": baton.work_package_class or "",
        "command_center_path": cfg.command_center_path,
        "project_root": cfg.project_root,
        "agent_id": f"{agent.name}-{agent.model_hint or 'model'}-t{baton.turn_seq}",
        "turn_seq": str(baton.turn_seq),
        "role": baton.role,
    }


def _subst(text: str, tok: dict) -> str:
    for k, v in tok.items():
        text = text.replace("{" + k + "}", str(v))
    return text


def resolve_argv(argv: list) -> list:
    """Make a cli_command launchable on the current OS. On Windows, npm-installed CLIs (codex,
    claude) are .cmd/.ps1 shims that subprocess can't launch by bare name, so we resolve the real
    path and wrap .cmd/.bat via `cmd /c` and .ps1 via PowerShell. Native exes run directly."""
    if not argv:
        return argv
    exe = shutil.which(argv[0])
    if not exe:
        return argv
    rest = argv[1:]
    low = exe.lower()
    if os.name == "nt" and low.endswith((".cmd", ".bat")):
        return ["cmd", "/c", exe, *rest]
    if os.name == "nt" and low.endswith(".ps1"):
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", exe, *rest]
    return [exe, *rest]


# --------------------------------------------------------------------------- #
# Drivers.
# --------------------------------------------------------------------------- #
class AgentDriver:
    kind = "base"

    def trigger(self, cfg, agent, baton, prompt_text, timeout_sec) -> TriggerResult:
        raise NotImplementedError


class WatchAgentDriver(AgentDriver):
    kind = "watch"

    def trigger(self, cfg, agent, baton, prompt_text, timeout_sec) -> TriggerResult:
        return TriggerResult(launched=False, detail="watch: state armed, awaiting external trigger")


def _kill_process_tree(proc) -> None:
    """Force-kill a child process AND all its descendants, so a wedged grandchild (e.g. `uv` building a
    dependency) can't keep a turn alive past its timeout. Windows: `taskkill /F /T` kills the tree by PID;
    POSIX: kill the child's process group (the child is spawned with start_new_session=True). Best-effort --
    any failure falls back to killing just the direct child."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=30)
        else:
            import signal
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


class CliAgentDriver(AgentDriver):
    """Synchronously run the agent's headless CLI for one turn (up to timeout_sec), with API-key vars
    scrubbed from the child env and stdout/stderr captured to FILES in the drop-box for debugging. The
    argv is the agent's role-specific command (Claude review = no Bash). On timeout the WHOLE process tree
    is force-killed -- capturing to files (not inherited pipes) means a grandchild holding a pipe open can
    never hang the timeout, so a wedged turn always returns instead of freezing the runner."""
    kind = "cli"

    def trigger(self, cfg, agent, baton, prompt_text, timeout_sec) -> TriggerResult:
        command = agent.command_for_role(baton.role)
        if not command:
            return TriggerResult(launched=False, detail="cli: no cli_command for role")
        uses_arg = any("{prompt_text}" in part for part in command)
        tok = _command_tokens(cfg, agent, baton)
        tok["prompt_text"] = prompt_text if uses_arg else ""
        argv = resolve_argv([_subst(part, tok) for part in command])
        cwd = agent.cli_cwd or baton.worktree_path or cfg.project_root
        # Capture to FILES (not inherited pipes) + Popen, so a timeout can force-kill the whole PROCESS TREE.
        # With capture_output pipes, a grandchild (e.g. uv) that inherits and holds the pipe open makes
        # subprocess.run's timeout-kill hang draining it -> the turn never returns and the runner wedges.
        try:
            os.makedirs(baton.drop_box, exist_ok=True)
            of = open(os.path.join(baton.drop_box, "_cli-stdout.txt"), "w", encoding="utf-8", errors="replace")
            ef = open(os.path.join(baton.drop_box, "_cli-stderr.txt"), "w", encoding="utf-8", errors="replace")
        except Exception:
            of = ef = None
        popen_kw = dict(cwd=cwd, env=child_env(), text=True)
        if os.name != "nt":
            popen_kw["start_new_session"] = True   # own process group so killpg reaches the whole tree
        try:
            proc = subprocess.Popen(argv, stdout=(of or subprocess.DEVNULL), stderr=(ef or subprocess.DEVNULL),
                                    stdin=(subprocess.DEVNULL if uses_arg else subprocess.PIPE), **popen_kw)
        except FileNotFoundError as exc:
            for f in (of, ef):
                if f:
                    f.close()
            return TriggerResult(launched=False, detail=f"cli not found: {exc}")
        timed_out = False
        try:
            proc.communicate(input=(None if uses_arg else prompt_text), timeout=timeout_sec)
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc)                # codex + uv + descendants -> captured files close, no hang
            try:
                proc.communicate(timeout=15)
            except Exception:
                pass
            timed_out = True
        finally:
            for f in (of, ef):
                if f:
                    try:
                        f.close()
                    except Exception:
                        pass
        if timed_out:
            return TriggerResult(launched=True, timed_out=True, detail="cli timed out (process tree killed)")
        tail = ""
        try:
            tail = (open(os.path.join(baton.drop_box, "_cli-stderr.txt"), encoding="utf-8", errors="replace").read()
                    or open(os.path.join(baton.drop_box, "_cli-stdout.txt"), encoding="utf-8", errors="replace").read()
                    or "").strip()[:8000]
        except Exception:
            pass
        return TriggerResult(launched=True, returncode=proc.returncode, detail=tail)

    @staticmethod
    def _dump(baton, out, err) -> None:
        try:
            d = baton.drop_box
            os.makedirs(d, exist_ok=True)
            if out is not None:
                with open(os.path.join(d, "_cli-stdout.txt"), "w", encoding="utf-8") as fh:
                    fh.write(out if isinstance(out, str) else str(out))
            if err is not None:
                with open(os.path.join(d, "_cli-stderr.txt"), "w", encoding="utf-8") as fh:
                    fh.write(err if isinstance(err, str) else str(err))
        except Exception:
            pass


def get_driver(agent: AgentConfig) -> AgentDriver:
    return CliAgentDriver() if agent.driver == "cli" else WatchAgentDriver()

"""Agent skill preparation.

Both agents are equipped with the workspace's skills BEFORE they code. Claude Code reads
`.claude/skills`; Codex reads the generated mirror `.agents/skills` governed by `AGENTS.md`, kept
current by the conversion/validation/audit tooling. At run start the runner:

  1. locates the workspace root that holds `.claude/skills` — searching UPWARD from the project
     folder, because the skills, the `.agents` Codex mirror, and `AGENTS.md` usually live one or more
     levels ABOVE the project (e.g. skills under a shared `Work/.claude`, the project under
     `Work/<Project>/`);
  2. runs the sync script if `.claude/skills` and `.agents/sync-claude-skills-to-codex.ps1` exist;
  3. runs `skill_audit.py` and validation checks when present;
  4. logs `skills-absent` and continues if skill tooling is absent;
  5. has each per-turn prompt name the language/domain skills relevant to the package and repeat the
     rule: consult the matching skill rather than answering from memory; and
  6. keeps eval-only skills explicit-only (never invoked implicitly).
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from typing import List, Optional

from .core import append_runlog, utcnow

# Map a file extension (and a couple of special filenames) to a language/domain skill name.
_EXT_SKILL = {
    ".c": "c", ".h": "c",
    ".hpp": "cpp", ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp", ".hh": "cpp", ".ipp": "cpp",
    ".cs": "csharp",
    ".py": "python",
    ".rs": "rust",
    ".meta": "unity", ".unity": "unity", ".prefab": "unity", ".asmdef": "unity",
}


@dataclass
class SkillPrepResult:
    status: str                      # 'synced' | 'skills-absent' | 'audit-failed' | 'sync-failed'
    detail: str = ""
    available: List[str] = field(default_factory=list)
    workspace: Optional[str] = None  # the resolved workspace root holding .claude/skills


def _find_skills_workspace(start: str) -> Optional[str]:
    """Walk UP from `start` to find the workspace root that holds `.claude/skills` (the skills, the
    `.agents` Codex mirror, and `AGENTS.md` typically live one or more levels above the project
    folder). Returns that directory, or None if none is found before the filesystem root."""
    d = os.path.abspath(start or ".")
    for _ in range(40):   # bounded walk to the filesystem root
        if os.path.isdir(os.path.join(d, ".claude", "skills")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return None


def _available_skills(ws: str) -> List[str]:
    """Skill names available under a workspace -- the UNION of .claude/skills and the .agents Codex
    mirror (so a per-client root holding either is recognized)."""
    names = set()
    for base in (".claude", ".agents"):
        d = os.path.join(ws, base, "skills")
        if os.path.isdir(d):
            for n in os.listdir(d):
                if os.path.isdir(os.path.join(d, n)) and not n.startswith("."):
                    names.add(n)
    return sorted(names)


def prep_skills(cfg, agent=None, notifier=None) -> SkillPrepResult:
    """Run-start prep for ONE client (or the global default when `agent` is None). skills_enabled and
    skills_root are PER-CLIENT: an agent's own values override the global cfg. Best-effort -- a
    sync/audit failure is logged and surfaced but never crashes the run. Returns a SkillPrepResult."""
    enabled = cfg.skills_enabled
    root = getattr(cfg, "skills_root", None)
    if agent is not None:
        if getattr(agent, "skills_enabled", None) is not None:
            enabled = agent.skills_enabled
        if getattr(agent, "skills_root", None):
            root = agent.skills_root
    tag = f"[{agent.name}] " if agent is not None else ""
    if not enabled:
        return SkillPrepResult("skills-absent", f"{tag}skills disabled by config")

    # Resolve the workspace root holding the skills. An explicit (per-client or global) skills_root is
    # AUTHORITATIVE; otherwise discover it by walking UP from workspace_root / project_root.
    if root:
        ws = root
    else:
        start = cfg.workspace_root or cfg.project_root
        ws = _find_skills_workspace(start) or _find_skills_workspace(cfg.project_root) or start
    sync_script = os.path.join(ws, ".agents", "sync-claude-skills-to-codex.ps1")
    available = _available_skills(ws)

    if not (os.path.isdir(os.path.join(ws, ".claude", "skills"))
            or os.path.isdir(os.path.join(ws, ".agents", "skills"))):
        append_runlog(cfg.runlog_path,
                      f"{utcnow()} | skills | {tag}skills-absent (no .claude/skills or .agents/skills under {ws})")
        return SkillPrepResult("skills-absent", f"{tag}no skills found under {ws}", available, workspace=ws)
    append_runlog(cfg.runlog_path,
                  f"{utcnow()} | skills | {tag}workspace={ws} ({len(available)} skills: "
                  f"{', '.join(available[:8])}{'…' if len(available) > 8 else ''})")

    # 1. Sync the Codex mirror if the sync script is present.
    if os.path.isfile(sync_script):
        code, out = _run_powershell(sync_script, ws, cfg.turn_timeout_sec)
        if code != 0:
            append_runlog(cfg.runlog_path, f"{utcnow()} | skills | {tag}sync-failed rc={code}")
            if notifier:
                notifier.send("skill sync failed", out[-200:], "progress")
            return SkillPrepResult("sync-failed", out[-8000:], available, workspace=ws)
        append_runlog(cfg.runlog_path, f"{utcnow()} | skills | {tag}synced .claude/skills -> .agents/skills")
    else:
        append_runlog(cfg.runlog_path, f"{utcnow()} | skills | {tag}no sync script; using existing mirror")

    # 2. Audit/validate when the tooling is present.
    audit = _find_audit_script(ws)
    if audit:
        code, out = _run([_python(), audit], ws, cfg.turn_timeout_sec)
        if code != 0:
            append_runlog(cfg.runlog_path, f"{utcnow()} | skills | {tag}audit-failed rc={code}")
            return SkillPrepResult("audit-failed", out[-8000:], available, workspace=ws)
        append_runlog(cfg.runlog_path, f"{utcnow()} | skills | {tag}audit ok ({os.path.basename(audit)})")

    return SkillPrepResult("synced", f"{tag}{len(available)} skills available at {ws}",
                           available, workspace=ws)


def relevant_skills(available: List[str], wp) -> List[str]:
    """The language/domain skills relevant to a package: derived from its artifact file extensions
    and any explicit `skills:` field, intersected with what's actually available. Deterministic
    order, de-duplicated."""
    wanted: List[str] = []
    # Explicit skills field on the package wins.
    explicit = wp.fields.get("skills")
    if isinstance(explicit, list):
        wanted.extend(str(s).strip() for s in explicit)
    elif isinstance(explicit, str):
        wanted.extend(s.strip() for s in explicit.replace(",", " ").split())
    # Infer from artifact extensions.
    for path in wp.artifact_paths():
        ext = os.path.splitext(path)[1].lower()
        if ext in _EXT_SKILL:
            wanted.append(_EXT_SKILL[ext])
    out: List[str] = []
    for s in wanted:
        if s and s not in out and (not available or s in available):
            out.append(s)
    return out


def skill_md_path(workspace, name, vendor=None):
    """Absolute path of a skill's SKILL.md for the agent's vendor: Codex (openai) reads the
    .agents mirror (<workspace>/.agents/skills), Claude (anthropic) reads <workspace>/.claude/skills.
    Falls back to whichever exists; None if neither is present."""
    if not workspace:
        return None
    order = (".agents", ".claude") if vendor == "openai" else (".claude", ".agents")
    for base in order:
        p = os.path.join(workspace, base, "skills", name, "SKILL.md")
        if os.path.isfile(p):
            return p
    return None


def skill_pointer_text(skills: List[str], role: str = "implementer", paths: Optional[dict] = None) -> str:
    """The per-turn prompt clause that points the agent at the right skills and repeats the
    consult-don't-recall rule (AGENTS.md). Role-aware: "before coding" for an implementer,
    "before reviewing" for a reviewer. Empty string when there are no relevant skills."""
    before = "reviewing" if role == "reviewer" else "coding"
    if not skills:
        return ("Consult the matching workspace skill for any language/domain work rather than "
                "answering from memory (per AGENTS.md). Do not implicitly invoke eval-only skills. "
                "In your handback JSON, EITHER record a skills_consulted entry (skill name + a "
                "verbatim SKILL.md quote of >= 16 chars) for any skill you used, OR -- if no skill "
                "applies -- record a substantive skills_justification explaining WHY none is needed. "
                "The runner cannot verify a justification, so a present, substantive one is trusted.")
    if paths:
        listed = "; ".join((f"{s} (read its SKILL.md at {paths[s]})" if paths.get(s) else s) for s in skills)
    else:
        listed = ", ".join(skills)
    return (f"Relevant workspace skills for this package: {listed}. Consult the matching skill "
            f"rather than answering from memory (per AGENTS.md); open and read that SKILL.md at the "
            f"ABSOLUTE PATH shown before {before} -- do NOT rely on your default skills directory "
            f"(e.g. ~/.codex/skills); the skill file is at the path given. "
            f"Do not implicitly invoke eval-only skills (allow_implicit_invocation: false). "
            f"CONFIRM you consulted each: in your handback record a skills_consulted array (in "
            f"patch_manifest.json if implementing, in review.json if reviewing) where each entry is "
            f"{{\"name\": <skill>, \"quote\": <a verbatim excerpt of >= 16 characters copied from "
            f"that skill's SKILL.md>}}. The runner verifies every quote against the actual SKILL.md "
            f"and returns rework if any is missing or not found. If a listed skill genuinely does "
            f"not apply, you may instead record a substantive skills_justification explaining why; "
            f"a present, substantive justification is trusted.")


# Per-language documentation-comment convention, keyed by the same language tag `_EXT_SKILL` yields,
# so the directive is chosen from the artifact's file type (not hardcoded to one language). This is
# the "proper multi-line documentation comment" each language expects.
_DOC_CONVENTIONS = {
    "cpp": ("Doxygen block comments (/** … */) on every public class, struct, template, function, "
            "enum, and macro — @brief, @tparam, @param, @return/@retval, @pre, @post, @invariant, "
            "@throws, @note; use /// for short members. Never stack // lines in place of a doc block."),
    "c": ("Doxygen block comments (/** … */) on every public function, type, and macro — @brief, "
          "@param, @return, @retval, @pre, @post, @warning. Never stack // lines in place of a doc block."),
    "csharp": ("XML documentation comments (/// <summary>, <typeparam>, <param>, <returns>, "
               "<exception>, <remarks>) on every public type and member."),
    "python": ("PEP 257 triple-quoted docstrings on every module, class, and function, with a "
               "structured Args:/Returns:/Raises: body (Google or NumPy style) and a module header docstring."),
    "rust": ("rustdoc comments — /// on items and //! at the module top — with # Examples, # Errors, "
             "# Panics, and # Safety sections where applicable."),
    "unity": ("XML documentation comments (/// <summary>, <param>, <returns>) on every public type and member."),
}
_DEFAULT_DOC_CONVENTION = ("the language's idiomatic documentation-comment convention — a proper "
                           "multi-line documentation block, never stacked single-line comments")


def doc_conventions_for(wp) -> List[str]:
    """The documentation-comment convention(s) a package's artifacts call for, derived from their file
    extensions (a mixed set could touch more than one language). Deterministic order, de-duplicated."""
    langs: List[str] = []
    for path in wp.artifact_paths():
        lang = _EXT_SKILL.get(os.path.splitext(path)[1].lower())
        if lang and lang not in langs:
            langs.append(lang)
    convs = [_DOC_CONVENTIONS[l] for l in langs if l in _DOC_CONVENTIONS]
    return convs or [_DEFAULT_DOC_CONVENTION]


def documentation_clause(wp) -> str:
    """The per-turn IMPLEMENTER directive mandating thorough, language-idiomatic documentation. It is
    part of acceptance (the reviewer enforces it); the convention is chosen from the artifact types."""
    conv = "; ".join(doc_conventions_for(wp))
    return (
        "Documentation is REQUIRED and part of acceptance — comment verbosely and precisely. Begin "
        "every file with a header comment block stating its purpose, the work-package id, and key "
        "invariants. Document EVERY public type, function, template, and macro using this project's "
        f"documentation-comment convention: {conv} Each doc-comment must state the purpose, every "
        "(template) parameter, the return value and error/exception behaviour, preconditions, "
        "postconditions and invariants, and ownership/thread-safety where relevant, with a short usage "
        "example for non-trivial APIs. Add inline rationale comments explaining WHY for any non-obvious "
        "logic, edge case, or spec-driven decision (cite the spec clause). Use the language's PROPER "
        "multi-line documentation-comment syntax — never substitute stacked single-line comments for a "
        "documentation block — and match the style of the seeded reference headers."
    )


def review_documentation_clause() -> str:
    """The reviewer-side phrasing of the documentation standard, so a thin or wrong-style docs set is
    explicit grounds for rework."""
    return (
        "every public API and every non-trivial function carries a thorough, correctly-styled "
        "documentation comment in the language's convention (Doxygen /** */ for C/C++/C#, PEP 257 "
        "docstrings for Python, rustdoc /// for Rust), every file opens with a header comment block, "
        "and non-obvious logic has rationale comments"
    )


ATTEST_MIN_CHARS = 16
JUSTIFY_MIN_CHARS = 40   # a 'why no skill is needed' justification must be a real sentence


def _attest_normalize(s: str) -> str:
    return " ".join((s or "").lower().split())


def _skill_md_blob(workspace: Optional[str], name: str) -> str:
    """Normalized text of a skill's SKILL.md (both .claude source and .agents Codex mirror) used
    to verify an attestation quote. Empty when no SKILL.md is found."""
    if not workspace:
        return ""
    parts = []
    for base in (".claude", ".agents"):
        p = os.path.join(workspace, base, "skills", name, "SKILL.md")
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8", errors="ignore") as fh:
                    parts.append(fh.read())
            except OSError:
                pass
    return _attest_normalize("\n".join(parts))


def verify_skill_attestation(workspace, required, reported, justification=""):
    """Verify a skills accounting (cite-or-justify). Rules:
      * any skill the agent CITES (skills_consulted) must carry a verbatim quote of >= ATTEST_MIN_CHARS
        that actually appears in its SKILL.md -- a fabricated quote is always rejected;
      * each REQUIRED (relevant + available) skill must be covered by such a verified citation, UNLESS
        the agent gives a substantive `skills_justification` (>= JUSTIFY_MIN_CHARS) explaining why no
        skill was needed -- which the runner cannot verify and therefore trusts;
      * if the agent cites nothing at all, a justification is required.
    Returns (ok, errors). A skill whose SKILL.md is not found is not held against the agent."""
    rep = {}
    if isinstance(reported, list):
        for e in reported:
            if isinstance(e, dict) and e.get("name"):
                rep[str(e.get("name")).strip()] = str(e.get("quote") or e.get("excerpt") or "")
    elif isinstance(reported, dict):
        rep = {str(k): str(v) for k, v in reported.items()}
    errors, verified = [], set()
    for name, quote in rep.items():
        q = _attest_normalize(quote)
        if len(q) < ATTEST_MIN_CHARS:
            continue
        blob = _skill_md_blob(workspace, name)
        if blob and q not in blob:
            errors.append(f"{name}: quote not found in SKILL.md")
        else:
            verified.add(name)
    has_justification = len(_attest_normalize(justification)) >= JUSTIFY_MIN_CHARS
    uncovered = [n for n in required if n not in verified]
    if uncovered and not has_justification:
        errors.append("no verified skill citation for " + ", ".join(uncovered)
                      + " and no skills_justification provided")
    if not verified and not required and not has_justification:
        errors.append("no skills_consulted and no skills_justification provided")
    return (not errors, errors)


# --------------------------------------------------------------------------- #
def _find_audit_script(ws: str) -> Optional[str]:
    for rel in (os.path.join("Meta AI", "skill_audit.py"),
                os.path.join(".agents", "skill_audit.py"),
                "skill_audit.py"):
        cand = os.path.join(ws, rel)
        if os.path.isfile(cand):
            return cand
    return None


def _python() -> str:
    import sys
    return sys.executable or "python"


def _run(cmd, cwd, timeout):
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as exc:
        return 1, str(exc)


def _run_powershell(script, cwd, timeout):
    cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script]
    return _run(cmd, cwd, timeout)

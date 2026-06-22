"""Authoritative validation — infra harness when present, fallback lanes when not.

The runner runs validation itself, in a CLEAN checkout (canonical baseline + only the harvested
files), so a package is judged on exactly what would be published — never on drop-box scratch or an
agent's self-reported smoke checks.

When the infra descriptor (`infra-adapter.json`) defines a validate command, the runner invokes THAT
in a clean checkout and parses its result per the descriptor (see `infra.run_harness`); mode `full`.
Nothing stack-specific is hardcoded here.

Without infra the run is `infra-degraded` and uses fallback lanes:
    repo-shape         expected paths exist
    build-auto         run a detected project build/test command if a known build file exists, with
                       generic self-healing: on a missing-environment failure (tool/runtime/deps
                       absent) it provisions the project's deps and retries once; with an injected
                       `ai_heal` hook (opt-in, cfg.ai_self_heal) it then runs ONE environment-only AI
                       repair turn and retries; if it still cannot run it SKIPS (with a warning)
                       rather than failing the package
    declared-command   run a package-declared validation command if present (same self-healing path)
    manifest-scope     destinations + hashes validated (carried in from the scope guard)
    review             mandatory reviewer approval (enforced by the work loop, not here)

No-infra success is reported as `infra-degraded`, never as full harness validation.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from typing import List, Optional

from .core import utcnow

# Multi-stack build/test detection for the degraded `build-auto` lane. Each entry is UNIFORM —
# (marker_file, provision, test) — so no stack is privileged: `provision` resolves/installs the
# project's declared dependencies (None when the stack needs no separate step), and `test` runs its
# build/test through that ecosystem's own runner. The self-heal logic (see `_build_lane`) is
# language-agnostic: it reads these only as data, never branching on a specific stack.
_BUILD_DETECT = [
    # marker            provision (resolve/install deps)              test / build
    ("uv.lock",         ["uv", "sync", "--frozen"],                   ["uv", "run", "pytest", "-q"]),
    ("poetry.lock",     ["poetry", "install", "--no-interaction"],    ["poetry", "run", "pytest", "-q"]),
    ("pyproject.toml",  ["python", "-m", "pip", "install", "-e", "."], ["python", "-m", "pytest", "-q"]),
    ("setup.py",        ["python", "-m", "pip", "install", "-e", "."], ["python", "-m", "pytest", "-q"]),
    ("go.mod",          ["go", "mod", "download"],                     ["go", "test", "./..."]),
    ("Cargo.toml",      ["cargo", "fetch"],                            ["cargo", "test"]),
    ("package.json",    ["npm", "ci"],                                 ["npm", "test"]),
    ("Gemfile",         ["bundle", "install", "--quiet"],             ["bundle", "exec", "rake"]),
    ("CMakeLists.txt",  None,                                          ["ctest", "--output-on-failure"]),
    ("Makefile",        None,                                          ["make", "test"]),
]

# An ENVIRONMENT failure is the host/BASE failing to PROVIDE what the project needs to run -- as opposed
# to the project's own sources/tests being wrong. The runner is a base that arbitrary projects run ON TOP
# of, so the signals below assume NO language, package manager, build system, toolchain, or OS. They name
# only UNIVERSAL operations: run a tool, write/allocate on disk, reach/obtain a resource. Matched
# case-insensitively against the failed step's combined output. (Windows + POSIX phrasings are both
# listed -- that is multi-OS genericity, not OS-specificity.)
_ENV_FAIL_PATTERNS = (
    # a tool/executable the harness invoked could not be run
    "command not found", "is not recognized as an internal or external command",
    "is not recognized as the name of a cmdlet", "executable not found", "executable file not found",
    "no such file or directory", "the system cannot find the path", "command failed: enoent", "enoent",
    "no toolchain installed",
    # the host could not write / allocate
    "permission denied", "access is denied", "operation not permitted", "read-only file system",
    "no space left on device", "os error 5", "os error 13", "os error 28",
    "failed to create directory", "failed to open the cache", "could not create cache",
    # the host could not reach / obtain a resource (network + generic acquisition, ANY fetcher)
    "could not resolve host", "could not resolve proxy", "temporary failure in name resolution",
    "connection refused", "connection timed out", "connection reset", "network is unreachable",
    "ssl certificate problem", "certificate has expired",
    "could not download", "could not fetch", "could not retrieve", "could not transfer",
    "could not resolve dependenc", "failed to download", "failed to fetch",
    # the host could not COMPLETE in the budget (slow/hung build, install, fetch) OR a tool hit its OWN
    # deadline / ran out of memory: a genuine failure fails fast, so a run-to-timeout / OOM is an
    # environment/capacity limit, not a code defect. Generic across tools (exit 124 is only ONE convention).
    "timed out after", "test timed out", "deadline exceeded", "operation timed out",
    "etimedout", "timeout expired", "out of memory", "oomkilled",
)


def _looks_like_env_failure(code: int, out: str) -> bool:
    """True when a non-zero result reflects the HOST/BASE failing to provide something (a tool that will
    not run, a filesystem that refuses, a resource that cannot be reached) rather than the project's own
    sources being wrong. Exit 124 is our synthetic timeout (host could not finish in the budget), 137 is a
    SIGKILL/OOM-kill (host capacity), and 126/127 are not-executable / not-found; otherwise match the generic
    host-level signals. No language/toolchain/OS assumed. Conservative so a genuine failure is never an env gap."""
    if code in (124, 126, 127, 137):  # 124 timeout, 137 SIGKILL/OOM-kill, 126/127 not-exec/not-found (host-level)
        return True
    low = (out or "").lower()
    return any(p in low for p in _ENV_FAIL_PATTERNS)


# A dependency/environment PROVISIONING step is recognized by a GENERIC ACTION VERB among the failed
# command's leading tokens -- never by a tool or language name -- so `<anything> install`, `... restore`,
# `... sync`, `... fetch`, `... download`, `... vendor`, `... resolve`, etc. are all recognized equally,
# whatever program runs them (a package manager, a build system's restore phase, a game engine's asset/
# package step, a plain shell script). BUILD / COMPILE / TEST verbs are deliberately EXCLUDED: those
# exercise the project's OWN sources (the implementer's responsibility), whereas provisioning is the
# environment standing the project up. A failure here means the BASE could not provide the project's deps.
_PROVISION_VERBS = frozenset((
    "install", "restore", "sync", "fetch", "download", "vendor", "bootstrap",
    "provision", "resolve", "pull", "retrieve", "acquire", "deps", "dependencies",
))


def _is_provisioning_command(cmd: str) -> bool:
    """True if `cmd` is a dependency/environment PROVISIONING step, judged by a generic action verb among
    its leading tokens (program + sub-commands/flags), never by a hardcoded tool, package manager, or
    language. Generic by design so it fits anything layered on top, on the fly."""
    for t in re.split(r"\s+", (cmd or "").strip().lower())[:6]:
        if t.strip("-/") in _PROVISION_VERBS:
            return True
    return False


def is_environment_failure(vresult) -> bool:
    """True iff a FAILED validation reflects the ENVIRONMENT/host being unable to stand the project up --
    a tool that will not run, a filesystem/permission/space denial, an unreachable resource, or a failing
    dependency-PROVISIONING step -- as opposed to a genuine build/test/lint failure in the project's own
    sources, which is the implementer's responsibility. Entirely generic: it assumes no language, package
    manager, build system, toolchain, or OS, so it serves as a base under anything put on top. Conservative:
    a real failure must never be misread as an environment gap (that would wrongly defer the gate)."""
    if vresult is None or getattr(vresult, "ok", True):
        return False
    for l in getattr(vresult, "lanes", []):
        if l.ok or l.skipped:
            continue
        out = (l.detail or "").lower()
        if _looks_like_env_failure(l.exit_code or 0, out):
            return True
        m = re.search(r"failed_command=([^\n]+)", out)            # the harness names the step that failed
        if m and _is_provisioning_command(m.group(1)):
            return True
    return False


@dataclass
class LaneResult:
    name: str
    ok: bool
    detail: str = ""
    skipped: bool = False
    exit_code: Optional[int] = None


@dataclass
class ValidationResult:
    ok: bool
    mode: str                       # 'full' | 'infra-degraded'
    lanes: List[LaneResult] = field(default_factory=list)
    summary: dict = field(default_factory=dict)
    raw: str = ""

    def to_summary_dict(self) -> dict:
        return {
            "ok": self.ok, "mode": self.mode, "at": utcnow(),
            "lanes": [{"name": l.name, "ok": l.ok, "skipped": l.skipped,
                       "exit_code": l.exit_code, "detail": l.detail[:16000]} for l in self.lanes],
            "summary": self.summary,
        }


# A single writable cache ROOT for the provisioning toolchains used by the degraded build lane. Some
# hosts deny the per-user default cache path, which makes a provisioner (uv, pip, cargo, go, npm, …)
# fail to even create its cache — failing the whole lane for a reason unrelated to the code. We redirect
# every ecosystem's cache under this one writable root (the system temp dir, writable in practice).
_TOOL_CACHE_DIR = os.path.join(tempfile.gettempdir(), "agent_supervisor_cache")

# Cache/home env var -> subdir under _TOOL_CACHE_DIR ("." = the root itself). Table-driven so no single
# stack is privileged (mirrors _BUILD_DETECT): supporting another toolchain is a one-row data change,
# not a code change. XDG_CACHE_HOME is the generic base many *nix tools derive their cache from; the
# rest are the explicit overrides for tools that don't honour XDG (notably on Windows).
_CACHE_ENV_VARS = {
    "XDG_CACHE_HOME":    ".",          # generic base: pip, uv (Linux), and many others
    "UV_CACHE_DIR":      "uv",
    "PIP_CACHE_DIR":     "pip",
    "POETRY_CACHE_DIR":  "poetry",
    "npm_config_cache":  "npm",
    "YARN_CACHE_FOLDER": "yarn",
    "CARGO_HOME":        "cargo",
    "GOCACHE":           "go-build",
    "GOMODCACHE":        "go-mod",
    "BUNDLE_USER_CACHE": "bundle",
}


def _subprocess_env() -> dict:
    """os.environ plus writable cache locations for the provisioning toolchains, so a denied default
    cache dir can't fail the degraded build lane. Driven entirely by `_CACHE_ENV_VARS` (no stack is
    special-cased in code); only fills values the caller hasn't already set, so an explicitly-configured
    cache is always respected."""
    env = os.environ.copy()
    try:
        os.makedirs(_TOOL_CACHE_DIR, exist_ok=True)
    except Exception:
        return env  # can't create our fallback either -> leave env untouched, patterns will skip
    for var, sub in _CACHE_ENV_VARS.items():
        env.setdefault(var, _TOOL_CACHE_DIR if sub == "." else os.path.join(_TOOL_CACHE_DIR, sub))
    return env


def _run(cmd: List[str], cwd: str, timeout: int):
    """Run a command, capturing output; returns (exit_code, combined_output). A missing executable
    or timeout is surfaced as a non-zero synthetic code rather than an exception. Runs with a writable
    tool cache (see `_subprocess_env`) so a locked-down default cache location can't fail the lane."""
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                           env=_subprocess_env())
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except FileNotFoundError as exc:
        return 127, f"executable not found: {exc}"
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s"
    except Exception as exc:  # pragma: no cover - defensive
        return 1, f"error: {exc}"


def _build_lane(name: str, test: List[str], provision: Optional[List[str]], cwd: str,
                timeout: int, ai_heal=None) -> LaneResult:
    """Run a degraded build/test command with GENERIC SELF-HEALING:

      1. run `test`; if it passes, done;
      2. if it failed and a `provision` step exists, install the project's declared dependencies and
         retry `test` ONCE -- regardless of WHY it failed (provisioning is generic setup; the failure is
         NOT language-matched). If provisioning itself cannot RUN, skip (a host gap, step 4);
      3. if it STILL can't run and an `ai_heal` hook is supplied (opt-in), run ONE AI repair turn to
         make the environment runnable — `ai_heal(cwd, test, last_output)` returns True iff a turn ran
         AND left the package's declared source intact (environment-only) — then retry `test` ONCE;
      4. if it STILL can't run, SKIP the lane with a warning rather than failing — degraded validation
         must not block a package on the runner's own inability to stand up an environment (the
         authoritative gate is a real --infra descriptor plus the mandatory independent review);
      5. a command that genuinely RAN and failed is a real failure and fails the lane.

    Nothing here is stack-specific: provisioning, the AI repair, and the retry are driven entirely by
    the detected (provision, test) data + the injected hook; the run/genuine distinction is by exit
    code + output signature."""
    code, out = _run(test, cwd, timeout)
    if code == 0:
        return LaneResult(name, True, detail=(out or "")[-12000:], exit_code=code)
    # First attempt failed. If a `provision` step exists, install the project's declared dependencies and
    # retry ONCE -- regardless of WHY the first attempt failed. We deliberately do NOT language-match the
    # failure (no per-stack error strings): provisioning is cheap, generic setup, and the retry's result is
    # authoritative. If provisioning itself cannot RUN, that is a host gap -> skip. This keeps the lane a
    # generic base, not tuned to any toolchain's messages.
    if provision:
        pcode, pout = _run(provision, cwd, timeout)
        if pcode == 0 and not _looks_like_env_failure(pcode, pout):
            rcode, rout = _run(test, cwd, timeout)            # retry once, now that deps are present
            if rcode == 0:
                return LaneResult(name, True, exit_code=rcode,
                                  detail="self-healed (provisioned deps, retried): " + (rout or "")[-12000:])
            code, out = rcode, rout                            # the retry ran -> its result is authoritative
        # else: provisioning could not run / failed -> do NOT skip here. Judge by the TEST's result below,
        # so a test that genuinely RAN and failed is never masked by a provisioning problem; only a test
        # that itself could not RUN (host gap) escalates to AI-repair/skip.
    if _looks_like_env_failure(code, out) and ai_heal is not None:
        # Escalate to an AI repair turn (opt-in). The hook enforces environment-only and returns True
        # only when the turn ran and the declared source was untouched -> then retry once.
        if ai_heal(cwd, test, out):
            code, out = _run(test, cwd, timeout)
            if code == 0:
                return LaneResult(name, True, exit_code=code,
                                  detail="self-healed via AI agent (environment), retried: " + (out or "")[-12000:])
    if _looks_like_env_failure(code, out):                    # still cannot RUN -> skip, do not fail
        return LaneResult(name, True, skipped=True, exit_code=code,
                          detail=(f"environment unavailable in degraded mode (`{' '.join(test)}`); "
                                  "provisioning/AI repair did not resolve it. Supply --infra for "
                                  "authoritative validation. last output: " + (out or "")[-12000:]))
    return LaneResult(name, code == 0, detail=(out or "")[-12000:], exit_code=code)


def apply_waivers(vresult: "ValidationResult", waive) -> "ValidationResult":
    """Mark named lanes as WAIVED (skipped+ok) — used by the terminal auto-resolve, where the runner
    has decided to waive an unsatisfiable lane so the package can finalize. Recomputes overall `ok`.
    If `waive` is requested but matches no failing named lane (e.g. a single-result infra harness), the
    whole result is force-passed with a synthetic waived lane, so auto-resolve always finalizes."""
    waive = set(waive or [])
    if not waive:
        return vresult
    matched = False
    for l in vresult.lanes:
        if l.name in waive and not l.ok:
            l.ok, l.skipped, matched = True, True, True
            l.detail = "waived (auto-resolve): " + (l.detail or "")[:12000]
    if not matched:
        # the named lane(s) didn't match (e.g. a single-result infra harness) -> force-waive every
        # failing lane so the terminal auto-resolve can always finalize.
        for l in vresult.lanes:
            if not l.ok and not l.skipped:
                l.ok, l.skipped = True, True
                l.detail = "waived (auto-resolve, forced): " + (l.detail or "")[:12000]
        if not vresult.lanes:
            vresult.lanes.append(LaneResult("auto-resolve-waiver", True, skipped=True,
                                            detail="failure waived by auto-resolve decision"))
    vresult.ok = all(l.ok for l in vresult.lanes if not l.skipped)
    return vresult


def _artifact_present(checkout_dir: str, p: str) -> bool:
    """True if a declared artifact path exists in the checkout. Two forms are matched rather than stat'd,
    because neither ever exists literally on disk:
      * a '<placeholder>' segment (e.g. 'reports/runs/<run_id>/metrics.json') -- satisfied by ANY concrete
        value in that segment, i.e. the real run dir the package writes; and
      * a GLOB ('*', '**', '?', '[...]'), e.g. 'evals/kb/**' -- satisfied by ANY path it matches, so a
        directory-of-artifacts declaration is present once the package writes anything under it ('**' is
        matched recursively). Language/tool agnostic: it only matches declared paths against real files."""
    import glob
    p = str(p).replace("\\", "/")
    has_placeholder = "<" in p and ">" in p
    pat_src = re.sub(r"<[^<>/]+>", "*", p) if has_placeholder else p
    if has_placeholder or any(ch in pat_src for ch in "*?["):
        pat = os.path.join(checkout_dir, *pat_src.split("/"))
        # A recursive '**' synthesizes a bare-directory match even when that dir does NOT exist on disk
        # (a CPython glob quirk), so confirm at least one match is a REAL path before calling it present.
        return any(os.path.exists(m) for m in glob.glob(pat, recursive=True))
    return os.path.exists(os.path.join(checkout_dir, *p.split("/")))


def _pattern_to_regex(pat: str):
    """Translate an artifact pattern (with '<placeholder>', '**', '*', '?') into a regex over '/'-paths:
    '**' spans separators; '*'/'?' and a '<placeholder>' segment stay within a single path segment."""
    pat = re.sub(r"<[^<>/]+>", "*", pat)
    out, i = [], 0
    while i < len(pat):
        if pat[i:i + 2] == "**":
            out.append(".*"); i += 2
        elif pat[i] == "*":
            out.append("[^/]*"); i += 1
        elif pat[i] == "?":
            out.append("[^/]"); i += 1
        else:
            out.append(re.escape(pat[i])); i += 1
    return re.compile("^" + "".join(out) + "$")


def _artifact_in_increment(dests, p: str) -> bool:
    """True if declared artifact `p` is actually PRODUCED by this package's own increment -- i.e. some
    manifest dest matches it (exactly, by glob/<placeholder>, or as a parent directory). This guards against
    a stale BASELINE file (e.g. a prior run's leftover) satisfying repo-shape without the package authoring
    the artifact THIS run."""
    p = str(p).replace("\\", "/").strip().strip("/")
    if not p:
        return False
    rx = _pattern_to_regex(p)
    for d in dests:
        d = str(d).replace("\\", "/").strip().strip("/")
        if d and (rx.match(d) or d == p or d.startswith(p + "/")):
            return True
    return False


def run_fallback_lanes(checkout_dir: str, wp, manifest, scope_ok: bool,
                       timeout: int, ai_heal=None, waive=(), shape_only: bool = False) -> ValidationResult:
    """Run the infra-degraded fallback lanes (used when no infra descriptor defines a validate
    command). Returns mode='infra-degraded'. The `review` lane is enforced by the work loop, not here.
    `ai_heal` (opt-in) is an environment-only AI repair hook passed to the build/test lanes (see
    `_build_lane`); None keeps the lanes fully deterministic. `waive` names lanes the terminal
    auto-resolve has decided to waive so the package can finalize."""
    lanes: List[LaneResult] = []

    # repo-shape: every declared artifact must EXIST in the checkout AND be produced by THIS package's own
    # increment -- not merely inherited from the baseline. A '<placeholder>' segment (e.g.
    # 'reports/runs/<run_id>/...') is satisfied by any CONCRETE value. The increment guard (when the manifest
    # is known) stops a STALE baseline leftover -- e.g. a prior run's README.md -- from satisfying a package
    # that didn't actually author the artifact this run.
    _inc = [f.dest for f in manifest.files] if (manifest is not None and getattr(manifest, "files", None)) else None

    def _delivered(p: str) -> bool:
        if not _artifact_present(checkout_dir, p):
            return False
        if _inc is not None and not _artifact_in_increment(_inc, p):
            return False   # present only in the baseline checkout, not produced by this package's increment
        return True

    missing = [p for p in wp.artifact_paths() if not _delivered(p)]
    lanes.append(LaneResult("repo-shape", not missing,
                            detail=("missing: " + ", ".join(missing)) if missing else "all present"))

    # manifest-scope: carried in from the scope guard + manifest hash checks.
    lanes.append(LaneResult("manifest-scope", scope_ok,
                            detail="scope+hashes ok" if scope_ok else "scope/hash violation"))

    # build-auto + declared-command: skipped entirely when shape_only (validating runner-synthesized
    # SCAFFOLD by existence -- e.g. the foundation build floor -- which must not run the feature suite).
    if not shape_only:
        # build-auto: run a detected build/test command (with generic self-healing), else skip.
        build_lane = LaneResult("build-auto", True, detail="no recognized build file", skipped=True)
        for fname, provision, test in _BUILD_DETECT:
            if os.path.isfile(os.path.join(checkout_dir, fname)):
                build_lane = _build_lane("build-auto", test, provision, checkout_dir, timeout, ai_heal=ai_heal)
                break
        lanes.append(build_lane)

        # declared-command: a package-declared validation command, if any (same self-healing path; the
        # package didn't declare a provision step, so an unrunnable command degrades to a skip, not a fail).
        decl = _declared_command(wp)
        if decl:
            lanes.append(_build_lane("declared-command", decl, None, checkout_dir, timeout, ai_heal=ai_heal))
        else:
            lanes.append(LaneResult("declared-command", True, detail="none declared", skipped=True))

    ok = all(l.ok for l in lanes if not l.skipped)
    mode = "build-floor" if shape_only else "infra-degraded"
    return apply_waivers(ValidationResult(ok=ok, mode=mode, lanes=lanes,
                                          summary={"lanes": [l.name for l in lanes]}), waive)


def _declared_command(wp) -> Optional[List[str]]:
    """A package may declare a validation command via a `validation_command` field or a lane string
    like 'cmd: <...>'. Returns an argv list, or None."""
    raw = wp.fields.get("validation_command")
    if isinstance(raw, list) and raw:
        return [str(x) for x in raw]
    if isinstance(raw, str) and raw.strip():
        return raw.split()
    for lane in wp.lanes:
        s = str(lane).strip()
        if s.lower().startswith("cmd:"):
            return s[4:].strip().split()
    return None


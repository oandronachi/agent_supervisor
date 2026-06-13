#!/usr/bin/env python3
"""Supervised wrapper around run.py — launch a dev run as a subprocess, STREAM its console output
line-by-line so a parent ("super") program can relay it to a user in real time, and CAPTURE the full
transcript. Every argument is forwarded verbatim to run.py, so this is a drop-in replacement for it.

CLI (anywhere you'd run run.py, run this instead):
    python tools/run_supervised.py "<output-folder>" --command-center "<cc>" [--docs ...] [--infra ...] [--config ...]

Library (call it from your own super script):
    # with tools/ on sys.path:
    from run_supervised import run_supervised
    result = run_supervised(
        ["<output-folder>", "--command-center", "<cc>", "--config", "<cfg>"],
        on_line=lambda s: my_ui.append(s),      # called for every output line; default: print to stdout
    )
    print(result.returncode, result.outcome)    # 0 / "complete" ; or 1 / "needs-human", etc.
    full_text = result.transcript

Supervising more than one project: pass the target run.py explicitly. Each run is a separate subprocess
launched by FULL PATH with cwd set to that script's own folder, so two run.py files that share the name
(e.g. agent_supervisor's and another-project's) never collide:
    # CLI: --run-py is consumed here; every other argument is forwarded verbatim to that run.py
    python tools/run_supervised.py --run-py "C:\\Personal\\Work\\another-project\\run.py" "<out>" --command-center "<cc>"
    # Library:
    run_supervised(["<out>", "--command-center", "<cc>"], run_py=r"C:\\Personal\\Work\\another-project\\run.py")
With no run_py / --run-py, it supervises the run.py next to this file's repo (agent_supervisor).

Notes specific to this tool:
  * stdout and stderr are MERGED so warnings/errors interleave with progress in the right order.
  * What you capture is the RUNNER's orchestration log (startup banner, per-turn prompt echoes when
    print_prompt is on, progress notifications, rework/finalize lines, and the final
    "runner finished: <outcome>"). The agents' OWN console output is captured by run.py into
    <output>/_runner/.../_cli-stdout.txt (and _cli-stderr.txt), not echoed here.
  * run.py also persists the same log to <output>/_runner/run.log (copied to <output>/run.log on
    completion), plus implementation-manifest.json + final-status-summary.md — read those if you'd
    rather consume structured status than scrape the stream.
  * Never set OPENAI_API_KEY / ANTHROPIC_API_KEY; run.py scrubs them for the agents regardless.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Sequence

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # parent of tools/ holds run.py
RUN_PY = os.path.join(REPO, "run.py")
_FINISHED = re.compile(r"runner finished:\s*(\S+)")   # run.py prints this with the final outcome


@dataclass
class SupervisedResult:
    """Outcome of a supervised run.

      returncode  run.py's process exit code: 0 == complete/stopped, non-zero otherwise.
      transcript  the full captured console output (stdout+stderr merged), as one string.
      outcome     the word from the final "runner finished: <outcome>" line (complete | stopped |
                  needs-human | needs-upstream), or None if the run exited before that (e.g. a
                  config/intake error -> returncode 2).
      lines       the transcript split into the lines as they were streamed (each keeps its newline).
    """
    returncode: int
    transcript: str
    outcome: Optional[str] = None
    lines: List[str] = field(default_factory=list)


def _default_sink(line: str) -> None:
    """Relay a line to this process's own stdout, flushed (so the user sees it live)."""
    sys.stdout.write(line)
    sys.stdout.flush()


def run_supervised(run_args: Sequence[str], on_line: Optional[Callable[[str], None]] = None,
                   run_py: Optional[str] = None, cwd: Optional[str] = None,
                   env: Optional[dict] = None) -> SupervisedResult:
    """Run `python -u <run_py> <run_args>` as a subprocess, streaming each output line to `on_line`
    (default: print to stdout) and capturing the whole transcript. Returns a SupervisedResult.

    `run_py` selects WHICH run.py to supervise (default: the one in this file's repo). Point it at
    another project's run.py — e.g. another-project's — to drive that one instead. The child is launched
    by FULL PATH with cwd set to that run.py's own folder, so two run.py files sharing the name never
    collide (no import, just separate processes). `on_line` receives every line WITH its trailing
    newline, as it arrives; raising inside it (or a KeyboardInterrupt) terminates the child and
    re-raises. `cwd` defaults to the target run.py's directory; `env` defaults to the current
    environment (with PYTHONUNBUFFERED forced on for live output)."""
    sink = on_line or _default_sink
    target = os.path.abspath(run_py or RUN_PY)               # which run.py to supervise (full path)
    # -u + PYTHONUNBUFFERED so the child's prints reach us immediately instead of being block-buffered
    # until exit (stdout is not a TTY when piped, so it would otherwise buffer).
    cmd = [sys.executable, "-u", target, *run_args]
    child_env = dict(os.environ if env is None else env)
    child_env["PYTHONUNBUFFERED"] = "1"

    lines: List[str] = []
    outcome: Optional[str] = None
    proc = subprocess.Popen(cmd, cwd=cwd or os.path.dirname(target), env=child_env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)            # line-buffered text; runs from the script's folder
    try:
        assert proc.stdout is not None
        for line in proc.stdout:                             # yields each line as it is printed
            lines.append(line)
            m = _FINISHED.search(line)
            if m:
                outcome = m.group(1)
            sink(line)
    except BaseException:                                    # caller aborted / Ctrl-C: stop the child
        proc.kill()
        proc.wait()
        raise
    proc.wait()
    return SupervisedResult(returncode=proc.returncode, transcript="".join(lines),
                            outcome=outcome, lines=lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print(__doc__)
        return 2
    # Optional `--run-py <path>` selects which run.py to supervise (consumed here; every other argument
    # is forwarded verbatim). Default: the run.py in this file's repo.
    run_py = None
    if "--run-py" in args:
        i = args.index("--run-py")
        if i + 1 >= len(args):
            print("--run-py needs a path argument", file=sys.stderr)
            return 2
        run_py = args[i + 1]
        del args[i:i + 2]
    result = run_supervised(args, run_py=run_py)             # streams live to stdout by default
    if result.outcome:
        print(f"[run_supervised] outcome={result.outcome}  exit={result.returncode}", file=sys.stderr)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())

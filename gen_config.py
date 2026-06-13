#!/usr/bin/env python3
"""Generate a default runner.config.json for agent_supervisor -- with LOUD, in-file notes on
exactly what to adjust and why.

agent_supervisor reads an OPTIONAL runner.config.json holding TOOL/ORG settings: which agents to
run, turn order, review policy, self-healing bounds, timings, and skills. Anything PROJECT-specific
(class roots, the validate command, ...) lives in the per-project infra descriptor, never here.

JSON has no native comments, so documentation travels as `_`-prefixed keys that the loader IGNORES.
This generator emits the standard default config PLUS extra SHOUTING keys -- `_ACTION_REQUIRED` and
`_ADJUST_*` -- planted right next to the things you most likely need to change.

Usage:
    python gen_config.py                                # print to stdout (safe; writes nothing)
    python gen_config.py -o runner.config.json          # write a file (refuses to clobber an existing one)
    python gen_config.py -o runner.config.json --force  # overwrite an existing file
    python gen_config.py --minimal                      # only the two agents + the SHOUTING notes

After generating, search the file for the word ADJUST and fix every hit before your first run.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import OrderedDict


# --------------------------------------------------------------------------- #
# The two things almost everyone has to change, shouted once up top and again
# inline next to the relevant keys.
# --------------------------------------------------------------------------- #
_ACTION_BANNER = (
    ">>>>>>>>>> ACTION REQUIRED BEFORE YOUR FIRST RUN <<<<<<<<<<  "
    "Search this file for the word 'ADJUST' and fix every hit. THE BIG TWO: "
    "(1) each agent's `skills_root` (the value shipped here is a PLACEHOLDER -- change it or delete it); "
    "(2) the agent CLIs must be INSTALLED, on PATH, and LOGGED IN ON PERSONAL SUBSCRIPTIONS "
    "(`codex login` / `claude login`). NEVER set OPENAI_API_KEY / ANTHROPIC_API_KEY -- the runner "
    "scrubs them from the child env and verifies they are blank. Everything else has a safe default."
)

_ADJUST_SKILLS_ROOT = (
    "!!! ADJUST or DELETE `skills_root` below. The value is a PLACEHOLDER and is almost certainly "
    "WRONG for your machine. It must point at THIS client's authoritative skills dir (the folder "
    "holding .agents/skills for Codex or .claude/skills for Claude). DELETE the key entirely to "
    "auto-discover by walking up from the project folder, or set skills_enabled=false to skip skills."
)

_ADJUST_CLI_COMMAND = (
    "!!! This agent's CLI must be INSTALLED + ON PATH + LOGGED IN ON A PERSONAL SUBSCRIPTION. "
    "Do NOT set vendor API keys. Edit cli_command ONLY if your binary name or flags differ. On "
    "Windows these are npm shims (.cmd/.ps1); the runner resolves and wraps them automatically."
)


def _codex_agent() -> "OrderedDict":
    a = OrderedDict()
    a["_comment"] = ("OpenAI Codex (Pro). `codex login` -> ChatGPT; never set OPENAI_API_KEY. The prompt "
                     "is piped via STDIN (the trailing '-'); --skip-git-repo-check avoids the 'not a "
                     "trusted directory' refusal. require_hash true: a shelled agent must include each "
                     "file's sha256 in the manifest. role_bias 'implementer'.")
    a["_ADJUST_cli_command"] = _ADJUST_CLI_COMMAND
    a["name"] = "codex"
    a["vendor"] = "openai"
    a["driver"] = "cli"
    a["drop_box"] = ".codex-drop"
    a["model_hint"] = "gpt-5.5-pro"
    a["require_hash"] = True
    a["roles"] = ["implementer", "reviewer"]
    a["role_bias"] = "implementer"
    a["cli_command"] = ["codex", "exec", "--sandbox", "workspace-write", "--skip-git-repo-check", "-"]
    a["cli_cwd"] = ""
    a["_skills_enabled"] = ("Per-client skill prep for THIS agent: when true, sync this client's mirror "
                            "and point each turn at the matching language/domain skill. Set false to skip "
                            "skills for just this client; omit to default to true.")
    a["skills_enabled"] = True
    a["_ADJUST_skills_root"] = _ADJUST_SKILLS_ROOT
    a["skills_root"] = "C:\\Path\\To\\Your\\Skills"
    return a


def _claude_agent() -> "OrderedDict":
    a = OrderedDict()
    a["_comment"] = ("Anthropic Claude Code (Max). `claude login` with Max; never set ANTHROPIC_API_KEY. "
                     "acceptEdits + an explicit --allowedTools list are REQUIRED or `claude -p` answers to "
                     "stdout and never writes files. require_hash false: no shell to compute a sha256 (the "
                     "runner verifies the bytes directly). role_bias 'reviewer'.")
    a["_ADJUST_cli_command"] = _ADJUST_CLI_COMMAND
    a["_cli_command_by_role"] = ("Per-role argv overrides: the 'reviewer' command drops Bash entirely "
                                 "(independent reasoning review); the 'implementer' command adds a NARROW "
                                 "Bash(...) allowance so the agent can compile/reproduce. !!! ADJUST the "
                                 "implementer Bash(...) allow-list to match YOUR project's toolchain (the "
                                 "default lists cmake/ctest/ninja/python/git). !!!")
    a["name"] = "claude"
    a["vendor"] = "anthropic"
    a["driver"] = "cli"
    a["drop_box"] = ".claude-drop"
    a["model_hint"] = "claude-opus-4-8"
    a["require_hash"] = False
    a["roles"] = ["implementer", "reviewer"]
    a["role_bias"] = "reviewer"
    a["cli_command"] = ["claude", "-p", "{prompt_text}", "--permission-mode", "acceptEdits",
                        "--allowedTools", "Read,Write,Edit,Glob,Grep,WebSearch,WebFetch",
                        "--disallowedTools", "Bash"]
    a["cli_command_by_role"] = OrderedDict([
        ("reviewer", ["claude", "-p", "{prompt_text}", "--permission-mode", "acceptEdits",
                      "--allowedTools", "Read,Glob,Grep,WebSearch,WebFetch", "--disallowedTools", "Bash"]),
        ("implementer", ["claude", "-p", "{prompt_text}", "--permission-mode", "acceptEdits",
                         "--allowedTools",
                         "Read,Write,Edit,Glob,Grep,WebSearch,WebFetch,"
                         "Bash(cmake:*),Bash(ctest:*),Bash(python:*),Bash(python3:*),Bash(ninja:*),Bash(git:*)"]),
    ])
    a["cli_cwd"] = ""
    a["_skills_enabled"] = ("Per-client skill prep for THIS agent: when true, point each turn at the "
                            "matching language/domain skill. Set false to skip skills for just this client; "
                            "omit to default to true.")
    a["skills_enabled"] = True
    a["_ADJUST_skills_root"] = _ADJUST_SKILLS_ROOT
    a["skills_root"] = "C:\\Path\\To\\Your\\Skills"
    return a


def build_config(minimal: bool = False) -> "OrderedDict":
    """Return the default runner.config as an ordered dict (json.dump preserves the order).
    `minimal=True` returns just the SHOUTING banner + the two agents."""
    c = OrderedDict()
    c["_README"] = ("agent_supervisor config. Search order: --config <path>, runner.config.json in the "
                    "output folder, in its parent, in the cwd, then THIS file beside run.py, then built-in "
                    "defaults. Underscore (_) keys are documentation and are IGNORED by the loader (so all "
                    "the _ADJUST_* / _ACTION_REQUIRED notes below cost nothing at runtime).")
    c["_ACTION_REQUIRED"] = _ACTION_BANNER

    if not minimal:
        c["_README_inputs"] = ("Inputs are passed on the CLI, not here: the positional path is the OUTPUT "
                               "folder (used as-is, no project tree assumed); --command-center (a text file "
                               "of ```wp blocks) is required; --docs (spec files AND/OR folders, '|'-separated; "
                               "folders expand to their files) and --infra (a file OR folder, any "
                               "layout) are optional (absent docs -> reviewer judges against the command center; "
                               "absent infra -> infra-degraded).")
        c["_README_agents"] = ("The defaults wire Codex (implementer-biased; its workspace-write sandbox "
                               "runs local builds cheaply) and Claude (reviewer-biased; review turns are "
                               "shell-free for independence). Both launch on PERSONAL SUBSCRIPTIONS: do NOT "
                               "set OPENAI_API_KEY / ANTHROPIC_API_KEY (the runner scrubs them and verifies "
                               "blank).")
        c["_README_config_split"] = ("TWO levels of configuration, separate on purpose. (1) THIS file = "
                                      "TOOL/ORG config: agents, turn order, review policy, self-healing "
                                      "bounds, timings, skills -- NOT project-specific. (2) The INFRA "
                                      "DESCRIPTOR (infra-adapter.json, AI-generated once or supplied) = "
                                      "PER-PROJECT config: class_roots (writable globs per class), "
                                      "class_priority, seed, ignore, and the validate command + result "
                                      "parsing. Anything that depends on WHICH project you build lives in "
                                      "the descriptor, never here. No project specifics or class names are "
                                      "hardcoded in the runner.")

        c["first_agent"] = "codex"
        c["_first_agent"] = ("Tie-break for the D'Hondt turn order: ties favor first_agent, so 1:1 weights "
                             "reproduce a clean alternation starting here. ADJUST if you rename/replace the "
                             "first agent.")
        c["_agent_ratio"] = ("OPTIONAL static turn weights {\"<agent_name>\": <weight>} (e.g. {\"codex\": 6, "
                             "\"claude\": 3}) -- the persistent form of the --ratio <name>=<weight> CLI flag, "
                             "which wins when supplied. D'Hondt spreads turns as evenly as possible; weight 0 "
                             "EXCLUDES an agent; omitted/{} (default) = equal 1:1. ratio_scope below sets "
                             "WHAT the weights govern.")

        c["default_driver"] = "cli"
        c["_default_driver"] = ("'cli' = the runner launches the agent CLI itself each turn (hands-off, "
                                "recommended). 'watch' = the runner only arms the baton and an external "
                                "trigger (standing session / scheduled task) runs the agent. Set here, this "
                                "overrides each agent's own 'driver'; delete to use per-agent 'driver'.")

        c["require_cross_vendor_review"] = True
        c["_require_cross_vendor_review"] = ("Keep the reviewer a DIFFERENT vendor than the implementer "
                                             "(independent review). Needs >=2 distinct vendors in 'agents'. "
                                             "Finalization needs validation green AND a recorded 'approved'.")

        c["allow_degraded_review"] = False
        c["_allow_degraded_review"] = ("When true AND no independent vendor is available, a fresh same-vendor "
                                       "reviewer runs, durably stamped review_mode: degraded-same-vendor. When "
                                       "false, such a package is blocked: independent-review-unavailable.")

        c["required_approvals"] = 1
        c["_required_approvals"] = ("Consecutive approving reviews of the SAME validated candidate before a "
                                    "package is finalized. ADJUST to 2 for stricter double-review (a second "
                                    "independent reviewer runs after the first approves; finalize needs BOTH; "
                                    "any rework/block breaks the streak).")

        c["ratio_scope"] = "implement"
        c["_ratio_scope"] = ("'implement' (default) = the ratio governs ONLY implementer turns; reviews stay "
                             "cross-vendor independent. 'all' = one shared counter spans EVERY turn "
                             "(implement+review), trading review independence for a global call ratio (a "
                             "skewed ratio then self-reviews, tagged rotation-self-review). Weights: "
                             "--ratio <name>=<weight> or agent_ratio.")

        c["auto_upstream"] = False
        c["upstream_runner_path"] = None
        c["_auto_upstream"] = ("If the command center is missing, route to the configured upstream planning "
                               "runner (upstream_runner_path) to produce a backlog, then resume. The runner "
                               "NEVER infers a backlog from docs. Without upstream_runner_path this is a "
                               "bounded needs-human escalation. Leave both as-is unless you have one.")

        c["max_rework_iters"] = 4
        c["_max_rework_iters"] = ("K: rework attempts for ONE package before it is blocked and escalated. "
                                  "ADJUST higher (e.g. 20) for stubborn work, lower to fail fast.")

        c["on_rework_exhausted"] = "halt"
        c["_on_rework_exhausted"] = ("At max_rework_iters: 'halt' (default) = block the package AND stop the "
                                     "run as needs-human; 'block' = block it but keep other ready packages "
                                     "moving; 'retry' = never block (risks an unbounded loop).")

        c["consecutive_failure_factor"] = 2
        c["_consecutive_failure_factor"] = ("Deadlock guard: escalate to needs-human after "
                                            "(factor x agent count) CONSECUTIVE turn FAILURES (timeout/stall, "
                                            "missing-tool, content-reject; quota-pause excluded). Resets on "
                                            "any finalize. Also bounds per-candidate REVIEW-FAULT re-reviews "
                                            "(factor x reviewer-count). Distinct from max_rework_iters.")

        c["oscillation_limit"] = 5
        c["_oscillation_limit"] = ("LAST-RESORT escalation: after this many UNRESOLVED review disagreements "
                                   "(a split the deliberation could NOT synthesize, falling back to a "
                                   "conservative rework) the package is blocked as 'review-disagreement' and "
                                   "escalated (both positions logged in spec-decisions.md). Resolved "
                                   "consensuses and ordinary reworks do NOT count. 0 disables.")

        c["reviewer_consensus"] = True
        c["_reviewer_consensus"] = ("On a review SPLIT, run DELIBERATION: each reviewer sees the other's "
                                    "position and is urged to PROPOSE a concrete resolution and converge -- a "
                                    "synthesis honoring both requirements is usually possible. Consensus = a "
                                    "unanimous verdict OR a shared proposed_resolution; the agreed fix is "
                                    "recorded verbatim in spec-decisions.md and applied with a citing "
                                    "'SPEC-DECISION <id>' source comment, then finalized. Needs >=2 reviewer "
                                    "agents. Set false to disable.")

        c["deliberation_rounds"] = 2
        c["_deliberation_rounds"] = ("Max deliberation rounds for reviewers to converge before a split falls "
                                     "back to a conservative rework. More rounds = more chances to synthesize.")

        c["turn_timeout_sec"] = 3600
        c["started_grace_sec"] = 300
        c["heartbeat_stall_sec"] = 900
        c["poll_interval_sec"] = 15
        c["notify_cadence_sec"] = 3600
        c["_timings"] = ("turn_timeout_sec = hard cap on one turn (ADJUST up for big packages / slow CLIs). "
                         "started_grace_sec = wait for a 'started' marker (watch mode). heartbeat_stall_sec = "
                         "max heartbeat age before a stall. poll_interval_sec = drop-box poll cadence. "
                         "notify_cadence_sec = min spacing for routine progress pings.")

        c["cc_history_keep"] = 12
        c["_cc_history_keep"] = ("Command-center self-heal: how many rolling pre-write backups to keep under "
                                 "_runner/cc_history/ (the points the runner restores the backlog from if a "
                                 "write is ever found corrupt). Older ones are pruned. Default 12; minimum 1.")

        c["_skills"] = ("Skills are configured PER CLIENT, on each entry in 'agents' below (skills_enabled + "
                        "skills_root). No global skills setting; an agent that omits a field auto-discovers "
                        "(skills_root) or defaults to enabled (skills_enabled).")
        c["_workspace_root"] = ("OPTIONAL, skill auto-discovery only: start of the UPWARD search for "
                                ".claude/skills when an agent sets no skills_root. Defaults to the project "
                                "folder. No effect while every agent pins its own skills_root.")

        c["notify_console"] = True
        c["notify_os_toast"] = False
        c["notify_email"] = None
        c["_notify"] = ("notify_console = the always-on single-line channel. notify_os_toast = opt-in Windows "
                        "toast (flaky; off by default). notify_email = ADJUST to "
                        "{smtp_host, smtp_port, user, password, from, to} for immediate events only "
                        "(completion / deadlock / needs-human); leave null to disable email.")

        c["git_executable"] = "git"
        c["_git_executable"] = ("Git binary for ephemeral worktrees + real baseline SHAs. 'git' resolves on "
                                "PATH; ADJUST to an ABSOLUTE path if git isn't on PATH. Git is OPTIONAL -- "
                                "without a repo the runner uses a synthesized rr-<timestamp> revision + "
                                "filesystem snapshots.")

        c["print_prompt"] = True
        c["_print_prompt"] = ("Echo each turn's exact prompt to the console (and write it to "
                              "<drop_box>/_prompt.txt) so a run is auditable. Set false for quieter logs.")

        c["_agents"] = (">>> ADJUST THE ROSTER: add / remove / rename agents here. You need AT LEAST TWO "
                        "DIFFERENT vendors for cross-vendor review. first_agent and the --ratio flag key on "
                        "each agent's `name`. Per entry: name; vendor ('openai'/'anthropic'/...); driver "
                        "('cli'/'watch'); drop_box; model_hint; require_hash; roles "
                        "(subset of ['implementer','reviewer']); role_bias; cli_command (argv template; "
                        "{prompt_text}/{drop_box} substituted) with optional cli_command_by_role; cli_cwd; "
                        "plus per-client skills_enabled / skills_root. <<<")

    c["agents"] = [_codex_agent(), _claude_agent()]
    return c


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Generate a default agent_supervisor runner.config.json "
                                             "with SHOUTING notes on what to adjust.")
    ap.add_argument("-o", "--output", help="write to this path (default: print to stdout)")
    ap.add_argument("--force", action="store_true", help="overwrite the output file if it already exists")
    ap.add_argument("--minimal", action="store_true",
                    help="emit only the two agents + the SHOUTING action notes")
    args = ap.parse_args(argv)

    text = json.dumps(build_config(minimal=args.minimal), indent=2, ensure_ascii=False) + "\n"

    if not args.output:
        sys.stdout.write(text)
        return 0

    import os
    if os.path.exists(args.output) and not args.force:
        sys.stderr.write(f"refusing to overwrite existing '{args.output}' (pass --force to overwrite, "
                         f"or -o a different path)\n")
        return 2
    with open(args.output, "w", encoding="utf-8") as fh:
        fh.write(text)
    sys.stderr.write(
        f"wrote {args.output}\n"
        ">>> NEXT: open it and search for 'ADJUST'. Fix at least:\n"
        "    1. each agent's skills_root (placeholder 'C:\\\\Path\\\\To\\\\Your\\\\Skills') -- change or delete it\n"
        "    2. make sure the agent CLIs are installed + logged in on PERSONAL subscriptions (no API keys)\n"
        "    3. (optional) required_approvals, the ratio, timings, notify_email, git_executable\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

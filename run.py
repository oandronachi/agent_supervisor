#!/usr/bin/env python3
"""agent_supervisor entrypoint — turn a prepared backlog into finalized source.

    python run.py "<output-folder>" \
        --command-center "<work-packages-file>" \
        [--docs "<spec-file-or-folder>|<spec-file-or-folder>"] \
        [--infra "<infra-file-or-folder>"]

Inputs are EXPLICIT — the runner does not guess folder structure:
  * the positional path is the FINAL output/implementation folder, used exactly as given (you name it;
    nothing is appended) — the infra descriptor and all control state are written inside it;
  * --command-center is REQUIRED — the path to the work-package backlog file;
  * --docs is OPTIONAL — the raw spec inputs separated by `|`; each entry is a file OR a folder
    (folders are expanded to their files; a specified-but-missing entry fails the run). Absent, the
    reviewer judges against the command center alone;
  * --infra is OPTIONAL — the infra harness, a folder or a single file in any layout
    (absent → infra-degraded fallback lanes).

Infra is HARNESS-AGNOSTIC: when --infra is given and no descriptor exists, an AI agent reads the
infra docs + file tree and generates an `infra-adapter.json` (where the harness lives, the per-class
write roots, the validate command + result parsing); the deterministic runner then just reads it.
Supply one directly with --infra-descriptor, or skip AI inference with --no-infer-infra (runs degraded).

Weight implementer turns by configured agent name (interleaved as evenly as possible by D'Hondt):
    python run.py "<out>" --command-center <cc> --docs <docs> --ratio codex=6 --ratio claude=3
"""

from __future__ import annotations

import argparse
import os
import sys

from agent_supervisor.config import (load_config, validate_local_fixed_drive,
                                          config_search_candidates, ConfigError, DEFAULT_AGENTS)
from agent_supervisor.notify import Notifier
from agent_supervisor.runner import DevRunner, dhondt_sequence


def _print_config_report(impl_root, explicit, chosen):
    print("config search (priority order):")
    for label, path, exists in config_search_candidates(impl_root, explicit):
        if path is None:
            print(f"  [{label:<13}] not provided")
            continue
        used = "  <-- USING THIS" if (chosen and path == chosen) else ""
        print(f"  [{label:<13}] {'FOUND' if exists else 'not found':<9} {path}{used}")
    print("config in use: " + (chosen or "BUILT-IN DEFAULTS (real codex/claude CLIs)"))
    if not chosen:
        for a in DEFAULT_AGENTS:
            print(f"  agent (DEFAULT): {a['name']} vendor={a['vendor']} "
                  f"bias={a.get('role_bias')} cmd=[{' '.join(a['cli_command'])}]")


def _apply_ratios(cfg, ratio_args, codex_ratio, claude_ratio) -> None:
    """Build the per-agent implementer-turn weights generically from the CONFIGURED agents. The generic
    `--ratio NAME=WEIGHT` flag (repeatable and/or comma-separated) keys on each agent's configured name,
    so ANY agent in runner.config.json -- not just two -- can be weighted. The legacy `--codex-ratio` /
    `--claude-ratio` flags still work as aliases, mapped onto the configured agents by name then vendor."""
    names = {a.name for a in cfg.agents}
    for item in (ratio_args or []):
        for tok in str(item).split(","):
            tok = tok.strip()
            if not tok:
                continue
            if "=" not in tok:
                print(f"warning: --ratio '{tok}' is not NAME=WEIGHT; ignored", file=sys.stderr); continue
            name, _, w = tok.partition("=")
            name, w = name.strip(), w.strip()
            try:
                weight = int(w)
            except ValueError:
                print(f"warning: --ratio weight '{w}' for '{name}' is not an integer; ignored", file=sys.stderr); continue
            if name not in names:
                print(f"warning: --ratio names unknown agent '{name}' "
                      f"(configured agents: {', '.join(sorted(names))}); ignored", file=sys.stderr); continue
            cfg.agent_ratio[name] = weight
    codex = next((a.name for a in cfg.agents if a.name == "codex" or a.vendor == "openai"), None)
    claude = next((a.name for a in cfg.agents
                   if a.name == "claude" or a.vendor == "anthropic"), None)
    if codex_ratio is not None and codex is not None:
        cfg.agent_ratio[codex] = codex_ratio
    if claude_ratio is not None and claude is not None:
        cfg.agent_ratio[claude] = claude_ratio


def _print_ratio_report(cfg):
    """Print the implementer turn weights and a projected D'Hondt interleave for one cycle, so the
    operator can eyeball the schedule before launching. Only the implementer-capable agents
    participate; reviews always route cross-vendor."""
    impl_names = [a.name for a in cfg.agents if "implementer" in a.roles]
    order = sorted(impl_names, key=lambda n: n != cfg.first_agent)
    if not cfg.agent_ratio:
        print("implementer turns: role-biased (codex implements; claude reviews) — no explicit ratio")
        return
    weights = {n: max(0, int(cfg.agent_ratio.get(n, 1))) for n in order}
    cycle = sum(weights.values()) or len(order)
    seq = dhondt_sequence(weights, cycle, order)
    print("implementer turn ratio=" + ", ".join(f"{n}:{weights[n]}" for n in order)
          + f"  (one cycle = {cycle} turns)")
    print("projected implementer interleave: " + " -> ".join(seq))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="agent_supervisor")
    ap.add_argument("implementation_root",
                    help="the output folder, used AS-IS (you name it; nothing is appended). The infra "
                         "descriptor and all control state are written INSIDE it; pre-existing content "
                         "is archived into a <ts>_existing/ subfolder unless this is a resumed run")
    ap.add_argument("--command-center", required=True,
                    help="REQUIRED path to the work-package backlog FILE (fenced ```wp blocks)")
    ap.add_argument("--docs", default=None,
                    help="OPTIONAL spec inputs, '|'-separated; each entry is a FILE or a FOLDER "
                         "(folders are expanded to their files). A specified entry that doesn't exist "
                         "fails the run; omitted entirely, the reviewer judges against the command center alone")
    ap.add_argument("--infra", help="optional infra harness: a FOLDER or a single FILE, any layout "
                                    "(the AI analyst parses it); absent → infra-degraded")
    ap.add_argument("--infra-descriptor",
                    help="explicit infra-adapter.json (skips AI inference of the harness adapter)")
    ap.add_argument("--no-infer-infra", action="store_true",
                    help="do not AI-generate an infra descriptor; run infra-degraded (generic fallback lanes)")
    ap.add_argument("--config", help="explicit runner.config.json (highest priority)")
    ap.add_argument("--once", action="store_true", help="advance a single package, then stop")
    ap.add_argument("--max-turns", type=int, default=None, help="stop after N package turns")
    ap.add_argument("--check", action="store_true", help="validate intake + backlog, then exit")
    ap.add_argument("--auto-upstream", action="store_true",
                    help="route to the configured upstream planning runner if the command center is missing")
    ap.add_argument("--allow-degraded-review", action="store_true",
                    help="permit a stamped same-vendor review when no independent vendor is available")
    ap.add_argument("--ratio", action="append", default=[], metavar="NAME=WEIGHT",
                    help="per-agent implementer-turn weight, keyed by CONFIGURED agent name; repeatable "
                         "and/or comma-separated (e.g. --ratio codex=6 --ratio claude=3). D'Hondt "
                         "interleave; weight 0 excludes that agent. Generic over any configured agents")
    ap.add_argument("--codex-ratio", type=int, default=None,
                    help="legacy alias: weight for the openai/codex agent (prefer --ratio)")
    ap.add_argument("--claude-ratio", type=int, default=None,
                    help="legacy alias: weight for the anthropic/claude agent (prefer --ratio)")
    ap.add_argument("--strict-drive", action="store_true", help="hard-fail on non-fixed/UNC drives")
    args = ap.parse_args(argv)

    try:
        cfg = load_config(implementation_root=args.implementation_root,
                          command_center=args.command_center, docs=args.docs,
                          infra=args.infra, runner_json=args.config)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    if args.auto_upstream:
        cfg.auto_upstream = True
    if args.allow_degraded_review:
        cfg.allow_degraded_review = True
    if args.infra_descriptor:
        cfg.infra_descriptor_path = args.infra_descriptor
    if args.no_infer_infra:
        cfg.infer_infra = False
    _apply_ratios(cfg, args.ratio, args.codex_ratio, args.claude_ratio)

    for w in validate_local_fixed_drive(cfg, strict=args.strict_drive):
        print(f"warning: {w}", file=sys.stderr)

    # Startup banner.
    print(f"run_slug={cfg.run_slug}")
    print(f"implementation_root={cfg.implementation_root}   (used as-is)")
    print(f"command_center={cfg.command_center_path}")
    print(f"docs ({len(cfg.docs_files)}):")
    for d in cfg.docs_files:
        print(f"  - {d}{'' if os.path.isfile(d) else '   [MISSING]'}")
    infra_mode = ("explicit descriptor" if args.infra_descriptor else
                  "no-AI fallback (degraded)" if args.no_infer_infra else "AI-inferred descriptor")
    print(f"infra={cfg.infra_root or '(none)'}   infra_degraded={cfg.infra_degraded}"
          + (f"   adapter={infra_mode}" if cfg.infra_root else ""))
    print(f"intake_state={cfg.intake_state}  legacy_layout={cfg.is_legacy_layout}")
    for n in cfg.intake_notes:
        print(f"  intake: {n}")
    _print_config_report(cfg.implementation_root, args.config, cfg.config_source)
    print("agents=" + ", ".join(f"{a.name}({a.vendor},bias={a.role_bias})" for a in cfg.agents))
    _print_ratio_report(cfg)
    print(f"review: cross_vendor={cfg.require_cross_vendor_review} "
          f"allow_degraded={cfg.allow_degraded_review}  max_rework={cfg.max_rework_iters}")

    if cfg.intake_state != "ready" and not args.auto_upstream:
        print(f"intake not ready: {cfg.intake_state}", file=sys.stderr)
        if not args.check:
            return 2

    if args.check:
        from agent_supervisor import command_center as ccmod
        from agent_supervisor import scope as scopemod
        if cfg.command_center_path and os.path.isfile(cfg.command_center_path):
            cc = ccmod.parse(open(cfg.command_center_path, encoding="utf-8-sig").read())
            guard = scopemod.ScopeGuard(scopemod.select_adapter(cfg.infra_root, cfg.infra_subdir))
            errs = cc.validate(class_of_path=guard.class_of_path)
            fin, tot = cc.counts()
            print(f"backlog: {len(cc.packages)} packages, {fin}/{tot} finalized, "
                  f"{len(errs)} validation error(s)")
            for e in errs[:20]:
                print(f"  - {e}")
            print("check: " + ("ok" if not errs else "FAILED"))
            return 0 if not errs else 1
        print("check: no command center found")
        return 1

    result = DevRunner(cfg, Notifier(cfg)).run(once=args.once, max_turns=args.max_turns)
    print(f"runner finished: {result}")
    return 0 if result in ("complete", "stopped") else 1


if __name__ == "__main__":
    raise SystemExit(main())

# Examples

Six runnable examples — for **codex** and for **claude**, each at three input-richness levels. They
exist so you can try the tool without any setup of your own: **skills are disabled** in every example
config (no skills workspace needed), and each uses a **single agent** (so you can drive the tool with
just one of the two CLIs — `allow_degraded_review` lets the lone agent review its own work so packages
still finalize).

| level | extra inputs | what it demonstrates | validation |
|-------|--------------|----------------------|------------|
| **1 — command center only** | — | the minimum: a backlog of work packages and nothing else | infra-degraded (repo shape + scope + review; detected build lanes self-heal/skip if unrunnable) |
| **2 — + docs** | `--docs` | a written spec the implementer follows and the reviewer judges against | infra-degraded plus spec-aware review |
| **3 — + infra** | `--docs` + `--infra` + `--infra-descriptor` | a real **pytest** harness seeded into the build repo and run each turn | **full** (pytest) |

All three build the same tiny `textkit` library (a `to_snake_case` converter and a `slugify` helper),
so you can watch the SAME work get richer validation as you add inputs. The degraded examples still use
the current runner behavior: manifests are scope-checked, reviewer approval is required, and any
unrunnable local environment lane is reported as degraded/skipped rather than mistaken for a source
failure.

## Layout

```
examples/
  run_with_mock.py                 # run any example deterministically, no subscription
  codex/
    runner.config.json             # CODEX as the only agent, skills off
    1-command-center-only/  backlog.md
    2-with-docs/            backlog.md  docs/prd.md
    3-with-infra/           backlog.md  docs/prd.md  infra/(run_tests.py, conftest.py, tests/)  infra-adapter.json  solutions/
  claude/
    runner.config.json             # CLAUDE as the only agent, skills off
    1-command-center-only/ …       # (same three levels)
    2-with-docs/ …
    3-with-infra/ …
```

## Run with a real agent

Have the CLI on your PATH and logged in (`codex login` / `claude login`) — and **never** set
`OPENAI_API_KEY` / `ANTHROPIC_API_KEY` (the agents run on personal subscriptions; the runner scrubs
those vars). From the repo root (swap `codex` ↔ `claude` for the other agent):

```
:: level 1 — command center only
python run.py .\_out\codex-1 --command-center examples\codex\1-command-center-only\backlog.md --config examples\codex\runner.config.json

:: level 2 — + docs
python run.py .\_out\codex-2 --command-center examples\codex\2-with-docs\backlog.md --docs examples\codex\2-with-docs\docs --config examples\codex\runner.config.json

:: level 3 — + infra (needs pytest:  pip install pytest)
python run.py .\_out\codex-3 --command-center examples\codex\3-with-infra\backlog.md --docs examples\codex\3-with-infra\docs --infra examples\codex\3-with-infra\infra --infra-descriptor examples\codex\3-with-infra\infra-adapter.json --config examples\codex\runner.config.json
```

## Run with the bundled mock (no subscription)

The deterministic mock plays both implementer and reviewer, so you can watch the whole loop without a
codex/claude account:

```
python examples\run_with_mock.py codex 1
python examples\run_with_mock.py claude 3
```

For level 3 the mock ships the real solution files under `examples/<agent>/3-with-infra/solutions/`, so
the seeded pytest suite genuinely passes — a true end-to-end implement → validate → review → finalize run.

> **Re-runnability.** The runner owns package status, so a run **rewrites the command center
> (`backlog.md`) in place** as packages finalize. `run_with_mock.py` runs against a throwaway *copy*, so
> it never touches the shipped example and is always re-runnable. A **real-CLI** run (the section above)
> points `--command-center` at the shipped `backlog.md` directly — to re-run it, reset that file first
> (e.g. `git checkout examples/<agent>/<level>/backlog.md`).

## Notes

- The positional path is the **output folder**, used as-is; all control state lands in `<out>/_runner/`.
- Each example's `runner.config.json` is documented inline (open it). Pass it with `--config`.
- Level 3's `infra-adapter.json` is passed with `--infra-descriptor` so the harness is used
  deterministically. (With a real agent you may instead omit it and let the runner's AI analyst infer
  the descriptor from the harness — the deterministic mock can't, so it needs the supplied one.)

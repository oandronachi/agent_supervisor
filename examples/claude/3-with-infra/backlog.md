# textkit — work packages (command center + spec + infra)

The full input set: a command center, a spec (`--docs`), and a real build/test harness (`--infra`)
with a pytest suite. The runner **seeds** the harness into the build repo, the agent implements the
library, and the runner runs the tests in a clean checkout to validate (**mode=full**). Pass the
provided descriptor with `--infra-descriptor infra-adapter.json` so the harness is used deterministically
(no AI inference step). One package implements the whole library so the full suite is satisfiable in a
single validation.

```wp
id: TK-0100
class: CODE
title: implement textkit (casing + slugify); the pytest suite must pass
status: not-started
review_rework_ledger: []
depends_on: []
artifacts:
  - src/textkit/__init__.py
  - src/textkit/casing.py
  - src/textkit/slugify.py
acceptance:
  - implements to_snake_case and slugify exactly as specified in docs/prd.md
  - the seeded pytest suite (tests/test_textkit.py) passes in a clean checkout
effort_estimation: 2h
```

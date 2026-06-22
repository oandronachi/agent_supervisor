# textkit — work packages (command center)

A tiny text-utilities library, built from the **command center alone**. No spec docs and no
build/test harness are supplied, so the runner validates in **infra-degraded** mode: it confirms each
declared artifact exists, stays in its declared scope, and leaves the repo shape coherent, then relies
on the reviewer. There is no compiler or test run because this example intentionally supplies no
harness. This is the smallest possible input to the tool.

```wp
id: TK-0010
class: CODE
title: snake_case converter
status: not-started
review_rework_ledger: []
depends_on: []
artifacts:
  - src/textkit/__init__.py
  - src/textkit/casing.py
acceptance:
  - to_snake_case("CamelCase") returns "camel_case"
  - to_snake_case("kebab-case text") returns "kebab_case_text"
  - the package exposes to_snake_case at its top level (from textkit import to_snake_case)
effort_estimation: 1h
```

```wp
id: TK-0020
class: CODE
title: slugify helper (builds on snake_case)
status: not-started
review_rework_ledger: []
depends_on: [TK-0010]
artifacts:
  - src/textkit/slugify.py
acceptance:
  - slugify("Hello, World!") returns "hello-world"
  - reuses casing.to_snake_case rather than reimplementing the conversion
effort_estimation: 1h
```

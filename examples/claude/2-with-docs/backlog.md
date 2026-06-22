# textkit — work packages (command center + spec)

The same tiny library as level 1, but now a written spec is supplied with `--docs` (see
`docs/prd.md`). The implementer must follow the spec and the reviewer judges against it as well as the
acceptance criteria. Still **infra-degraded** because no build/test harness is supplied, so validation
checks artifact presence, declared scope, repo shape, and reviewer consensus. There is no test run yet
(that is level 3).

```wp
id: TK-0010
class: CODE
title: snake_case converter (per docs/prd.md)
status: not-started
review_rework_ledger: []
depends_on: []
artifacts:
  - src/textkit/__init__.py
  - src/textkit/casing.py
acceptance:
  - implements to_snake_case exactly as specified in docs/prd.md (CamelCase, kebab-case, spaces, HTTPServer)
  - to_snake_case("CamelCase") returns "camel_case"
  - the package exposes to_snake_case at its top level
effort_estimation: 1h
```

```wp
id: TK-0020
class: CODE
title: slugify helper (per docs/prd.md)
status: not-started
review_rework_ledger: []
depends_on: [TK-0010]
artifacts:
  - src/textkit/slugify.py
acceptance:
  - implements slugify per docs/prd.md ("Hello, World!" -> "hello-world")
  - reuses casing.to_snake_case rather than reimplementing the conversion
effort_estimation: 1h
```

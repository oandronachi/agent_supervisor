# mini-lib — work-package command center (self-test fixture)

A small backlog exercising the FUNC/TEST split, a dependency DAG, and an explicit terminal
integration gate. Prose is ignored by the scheduler; only the fenced `wp` blocks are parsed.

```wp
id: MINI-0010-FUNC
class: FUNC
title: Core type
status: not-started
review_rework_ledger: []
depends_on: []
artifacts:
  - include/mini/core.hpp
acceptance:
  - Header compiles clean and defines mini::core.
```

```wp
id: MINI-0020-FUNC
class: FUNC
title: Utility helpers
status: not-started
review_rework_ledger: []
depends_on: []
artifacts:
  - include/mini/util.hpp
acceptance:
  - Header compiles clean and defines mini::util helpers.
```

```wp
id: MINI-0030-FUNC
class: FUNC
title: Public API
status: not-started
review_rework_ledger: []
depends_on: [MINI-0010-FUNC, MINI-0020-FUNC]
artifacts:
  - include/mini/api.hpp
acceptance:
  - Composes core + util into a public API surface.
```

```wp
id: MINI-0040-TEST
class: TEST
title: API tests
status: not-started
review_rework_ledger: []
depends_on: [MINI-0030-FUNC]
artifacts:
  - testing/tests/test_api.cpp
acceptance:
  - Exercises the public API; passes under the harness.
```

```wp
id: MINI-0050-TEST
class: TEST
title: Core tests
status: not-started
review_rework_ledger: []
depends_on: [MINI-0010-FUNC]
artifacts:
  - testing/tests/test_core.cpp
acceptance:
  - Exercises the core type; passes under the harness.
```

```wp
id: MINI-0900-TEST
class: TEST
title: Everything builds and passes (terminal integration gate)
status: not-started
review_rework_ledger: []
depends_on: [MINI-0040-TEST, MINI-0050-TEST]
terminal_gate: true
artifacts:
  - testing/tests/test_integration.cpp
acceptance:
  - The infra discovers and passes every test in a clean checkout.
```

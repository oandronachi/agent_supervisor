#!/usr/bin/env python3
"""textkit validate harness — run the test suite and print the one result line the runner parses.

The infra descriptor (infra-adapter.json) sets this as the validate command. It prints exactly one
line: `SUMMARY result=OK` if every test passed, else `SUMMARY result=FAIL`. It uses pytest when it is
installed; otherwise it falls back to a tiny built-in runner so the example works out of the box even
without pytest. Run from the repo root after the harness has been seeded in (cwd = the repo)."""
from __future__ import annotations

import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "src"))   # so `import textkit` resolves to ./src/textkit
TESTS = os.path.join(HERE, "tests")


def _run_with_pytest():
    """Return pytest's exit code (0 == all passed), or None if pytest isn't installed."""
    try:
        import pytest  # noqa: F401
    except ImportError:
        return None
    import pytest as _pt
    return _pt.main(["-q", TESTS])


def _run_builtin() -> int:
    """Dependency-free stand-in for pytest: import each tests/test_*.py and call its test_* functions.
    Returns the failure count (0 == all passed)."""
    failures = 0
    for fn in sorted(os.listdir(TESTS)):
        if not (fn.startswith("test_") and fn.endswith(".py")):
            continue
        spec = importlib.util.spec_from_file_location(fn[:-3], os.path.join(TESTS, fn))
        mod = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(mod)
        except Exception as exc:                 # import-time failure (e.g. missing source module)
            failures += 1
            print(f"FAIL import {fn}: {exc}")
            continue
        for name in sorted(dir(mod)):
            obj = getattr(mod, name)
            if name.startswith("test_") and callable(obj):
                try:
                    obj()
                except Exception as exc:
                    failures += 1
                    print(f"FAIL {fn}::{name}: {exc}")
    return failures


def main() -> int:
    rc = _run_with_pytest()
    if rc is None:
        rc = _run_builtin()
    ok = (rc == 0)
    print(f"SUMMARY result={'OK' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

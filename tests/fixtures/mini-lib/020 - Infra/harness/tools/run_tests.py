#!/usr/bin/env python3
"""Mock infra harness for the self-test mini-lib (a tiny stand-in for a real build/test harness).

It mimics the contract the runner parses: scan the buildable tree for sources, fail if any
contains the sentinel 'BROKEN', and emit a machine-readable `SUMMARY ... result=OK|FAIL` line plus
`testing/build/summary.json`. Real harnesses compile and run tests; this one is hermetic and fast.

    python tools/run_tests.py --backend auto
"""

from __future__ import annotations

import argparse
import json
import os
import sys


def _scan(root: str):
    found, broken = [], []
    for sub in ("include", "testing", "examples"):
        base = os.path.join(root, sub)
        for dirpath, _dirs, files in os.walk(base):
            for f in files:
                p = os.path.join(dirpath, f)
                rel = os.path.relpath(p, root).replace("\\", "/")
                found.append(rel)
                try:
                    with open(p, "r", encoding="utf-8-sig", errors="ignore") as fh:
                        if "BROKEN" in fh.read():
                            broken.append(rel)
                except OSError:
                    pass
    return found, broken


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--backend", default="auto")
    args = ap.parse_args(argv)
    root = os.getcwd()
    found, broken = _scan(root)
    ok = not broken
    result = "OK" if ok else "FAIL"

    build_dir = os.path.join(root, "testing", "build")
    os.makedirs(build_dir, exist_ok=True)
    with open(os.path.join(build_dir, "summary.json"), "w", encoding="utf-8") as fh:
        json.dump({"result": result, "backend": args.backend, "files": len(found),
                   "broken": broken}, fh, indent=2)

    print(f"SUMMARY backend={args.backend} files={len(found)} result={result}")
    if broken:
        print("BROKEN: " + ", ".join(broken))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

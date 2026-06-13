"""pytest bootstrap: put ./src on sys.path so `import textkit` works when you run `pytest` directly
(the runner's validate command goes through run_tests.py, which does the same thing)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))

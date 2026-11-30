#!/usr/bin/env python3
"""Run every test of the project. Run this before every git commit.

    run_tests.bat                       (Windows; uses venv\\Scripts\\python.exe)
    python tools/run_tests.py           (any system)
    python tools/run_tests.py -v        (one line per test)
    python tools/run_tests.py -k fade   (only the tests whose name contains "fade")
    python tools/run_tests.py -f        (stop at the first failure)

What it runs:

* every test in ``tests/`` (``unittest``), including the ones in ``tests/deployment``.

Node.js is not needed to run the tests.

No test needs the internet, a TeamTalk server or the native TeamTalk library: the tests
import the bot with a stand-in for ``TeamTalk5.dll`` (see ``tests/__init__.py``; set
``TTBOT_TEST_REAL_SDK=1`` to load the real one). Tests that cannot run on this computer
(for example the bash scripts of the Linux deployment on Windows) are listed as skipped
with their reason, so nothing is skipped silently.

The exit code is 0 only when everything passed.
"""
from __future__ import annotations

import argparse
import importlib.util
import sys
import time
import unittest
from collections import Counter
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent

# (module to import, what to pip install when it is missing)
REQUIRED_PACKAGES = (
    ("pydantic", "pydantic"),
    ("portalocker", "portalocker"),
    ("requests", "requests"),
    ("numpy", "numpy"),
    ("bs4", "beautifulsoup4"),
    ("httpx", "httpx[http2]"),
    ("google.genai", "google-genai"),
    ("pyshorteners", "pyshorteners"),
    ("babel", "babel"),
    ("yt_dlp", "yt-dlp"),
    ("py_yt", "py-yt-search"),
    ("ytmusicapi", "ytmusicapi"),
)


def missing_packages(
    find_spec: Callable[[str], object] = importlib.util.find_spec,
) -> List[Tuple[str, str]]:
    """The (module, pip name) pairs that cannot be imported with this Python."""
    missing = []
    for module, package in REQUIRED_PACKAGES:
        try:
            found = find_spec(module)
        except (ImportError, ValueError):
            found = None
        if found is None:
            missing.append((module, package))
    return missing


class _Result(unittest.TextTestResult):
    """A text result that also remembers why tests were skipped."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.skip_reasons: Counter = Counter()

    def addSkip(self, test, reason) -> None:  # noqa: N802 - the name unittest uses
        self.skip_reasons[reason] += 1
        super().addSkip(test, reason)


def describe_skips(reasons: Counter) -> List[str]:
    return [f"    {count} x {reason}" for reason, count in sorted(reasons.items())]


def run_python_tests(verbosity: int, failfast: bool, pattern: Optional[str]) -> Tuple[bool, str]:
    """Run tests/ in this process. Returns (passed, one-line summary)."""
    suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"), top_level_dir=str(ROOT))
    if pattern:
        suite = _filter(suite, pattern.lower())
    runner = unittest.TextTestRunner(
        verbosity=verbosity, failfast=failfast, resultclass=_Result, buffer=False
    )
    result = runner.run(suite)
    problems = len(result.failures) + len(result.errors)
    summary = f"{result.testsRun} tests, {problems} failed, {len(result.skipped)} skipped"
    if result.skip_reasons:
        print("\n  Skipped on this computer:")
        print("\n".join(describe_skips(result.skip_reasons)))
    passed = result.wasSuccessful() and result.testsRun > 0
    if result.testsRun == 0:
        summary += " (no test was found: check the pattern)"
    return passed, summary


def _filter(suite: unittest.TestSuite, text: str) -> unittest.TestSuite:
    kept = unittest.TestSuite()
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            inner = _filter(item, text)
            if inner.countTestCases():
                kept.addTest(inner)
        elif text in item.id().lower():
            kept.addTest(item)
    return kept


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run every test of TTMediaBot.")
    parser.add_argument("-v", "--verbose", action="store_true", help="one line per test")
    parser.add_argument("-f", "--failfast", action="store_true", help="stop at the first failure")
    parser.add_argument("-k", dest="pattern", help="only tests whose name contains this text")
    args = parser.parse_args(argv)

    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))

    print(f"Python {sys.version.split()[0]} ({sys.executable})")
    missing = missing_packages()
    if missing:
        print("\nThese Python packages are missing, so the tests cannot run:")
        for module, package in missing:
            print(f"    {module}   (pip install {package})")
        print("\nInstall everything the bot needs with:")
        print(f'    "{sys.executable}" -m pip install -r requirements.txt')
        print("(install_windows.bat does this too.) Then run the tests again.")
        return 2

    started = time.time()
    print("\n== Python tests (tests/) ==")
    print("(WARNING / ERROR lines printed below are log messages of tests that exercise failure")
    print(" paths on purpose; only the result at the end counts.)")
    python_ok, python_summary = run_python_tests(2 if args.verbose else 1, args.failfast, args.pattern)

    print("\n" + "=" * 62)
    print(f"  Python tests : {'PASSED' if python_ok else 'FAILED'}  ({python_summary})")
    print(f"  Time         : {time.time() - started:.1f} s")
    ok = python_ok
    print("  RESULT       : " + ("ALL TESTS PASSED - it is safe to commit." if ok else "TESTS FAILED - do not commit yet."))
    print("=" * 62)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

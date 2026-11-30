"""tools/run_tests.py, run_tests.bat and the line endings that make them work on Windows."""
import contextlib
import io
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from tools import run_tests as rt

ROOT = Path(__file__).resolve().parents[1]
SKIPPED_DIRECTORIES = {".git", "venv", "__pycache__"}


def repository_files(pattern):
    return [
        path
        for path in sorted(ROOT.rglob(pattern))
        if not SKIPPED_DIRECTORIES.intersection(path.relative_to(ROOT).parts)
    ]


class MissingPackagesTests(TestCase):
    def test_everything_installed_gives_an_empty_list(self):
        self.assertEqual(rt.missing_packages(lambda name: object()), [])

    def test_a_missing_package_is_named_with_its_pip_name(self):
        found = rt.missing_packages(lambda name: None if name == "bs4" else object())
        self.assertEqual(found, [("bs4", "beautifulsoup4")])

    def test_a_missing_parent_package_counts_as_missing(self):
        def find_spec(name):
            if name == "google.genai":
                raise ModuleNotFoundError("No module named 'google'")
            return object()

        self.assertEqual(rt.missing_packages(find_spec), [("google.genai", "google-genai")])

    def test_the_list_matches_requirements_txt(self):
        requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
        for _module, package in rt.REQUIRED_PACKAGES:
            self.assertIn(package.split("[")[0].lower(), requirements, package)


class SkipReportTests(TestCase):
    def test_every_reason_is_listed_with_its_count(self):
        lines = rt.describe_skips(Counter({"bash is required": 4, "no curl": 1}))
        self.assertEqual(lines, ["    4 x bash is required", "    1 x no curl"])


class PythonRunnerTests(TestCase):
    """The runner is a plain ``unittest`` runner: no Node.js, and the exit code follows the result."""

    class _Passing(TestCase):
        def test_ok(self):
            pass

    class _Failing(TestCase):
        def test_broken(self):
            self.fail("on purpose")

    def suite_of(self, case):
        import unittest

        return unittest.defaultTestLoader.loadTestsFromTestCase(case)

    def run_quietly(self, case):
        shown = io.StringIO()
        with patch.object(rt.unittest.defaultTestLoader, "discover", return_value=self.suite_of(case)):
            with contextlib.redirect_stderr(shown), contextlib.redirect_stdout(shown):
                return rt.run_python_tests(0, False, None)

    def test_the_runner_has_no_node_js_part(self):
        self.assertFalse(hasattr(rt, "run_node_tests"))
        source = (ROOT / "tools" / "run_tests.py").read_text(encoding="utf-8").lower()
        self.assertNotIn("node --test", source)
        self.assertNotIn("youtube_bridge", source)
        self.assertNotIn("--no-node", source)

    def test_a_passing_suite_passes(self):
        passed, summary = self.run_quietly(self._Passing)
        self.assertTrue(passed)
        self.assertIn("1 tests, 0 failed", summary)

    def test_a_failing_test_is_reported(self):
        passed, summary = self.run_quietly(self._Failing)
        self.assertFalse(passed)
        self.assertIn("1 failed", summary)

    def test_main_returns_one_when_the_python_tests_fail(self):
        with patch.object(rt, "missing_packages", return_value=[]):
            with patch.object(rt, "run_python_tests", return_value=(False, "1 tests, 1 failed, 0 skipped")):
                with contextlib.redirect_stdout(io.StringIO()) as shown:
                    code = rt.main([])
        self.assertEqual(code, 1)
        self.assertIn("TESTS FAILED", shown.getvalue())

    def test_main_returns_zero_when_the_python_tests_pass(self):
        with patch.object(rt, "missing_packages", return_value=[]):
            with patch.object(rt, "run_python_tests", return_value=(True, "1 tests, 0 failed, 0 skipped")):
                with contextlib.redirect_stdout(io.StringIO()) as shown:
                    code = rt.main([])
        self.assertEqual(code, 0)
        self.assertIn("ALL TESTS PASSED", shown.getvalue())

    def test_missing_packages_stop_the_run_with_code_two(self):
        with patch.object(rt, "missing_packages", return_value=[("bs4", "beautifulsoup4")]):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(rt.main([]), 2)


class RunnerSmokeTests(TestCase):
    """The real script in a real process, on a handful of fast tests."""

    def run_script(self, *arguments):
        env = dict(os.environ, PYTHONUTF8="1")
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / "run_tests.py"), *arguments],
            cwd=str(ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
            timeout=300,
        )

    def test_a_filtered_run_passes_and_says_so(self):
        result = self.run_script("-k", "test_split_message")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("ALL TESTS PASSED", result.stdout)

    def test_a_pattern_that_matches_nothing_is_a_failure(self):
        result = self.run_script("-k", "no_test_has_this_name_xyz")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("TESTS FAILED", result.stdout)
        self.assertIn("no test was found", result.stdout)


class WindowsLauncherTests(TestCase):
    def setUp(self):
        self.text = (ROOT / "run_tests.bat").read_text(encoding="utf-8")

    def test_it_runs_the_runner_with_the_virtual_environment_python(self):
        self.assertIn(r"venv\Scripts\python.exe", self.text)
        self.assertIn(r"tools\run_tests.py %*", self.text)

    def test_it_runs_from_its_own_folder_with_utf8_and_returns_the_result(self):
        self.assertIn('cd /d "%~dp0"', self.text)
        self.assertIn('set "PYTHONUTF8=1"', self.text)
        self.assertIn("exit /b %RESULT%", self.text)


class LineEndingTests(TestCase):
    """cmd.exe needs CRLF in .bat files and bash needs LF in .sh files, on every clone."""

    def test_batch_files_have_crlf_line_endings(self):
        for path in repository_files("*.bat"):
            data = path.read_bytes()
            with self.subTest(file=path.name):
                self.assertEqual(data.count(b"\n"), data.count(b"\r\n"), f"{path.name} has bare LF lines")

    def test_shell_scripts_have_lf_line_endings(self):
        for path in repository_files("*.sh"):
            with self.subTest(file=path.name):
                self.assertNotIn(
                    b"\r\n", path.read_bytes(),
                    f"{path.name} has CRLF: run  git add --renormalize .  (see .gitattributes)",
                )

    def test_gitattributes_keeps_them_that_way(self):
        rules = (ROOT / ".gitattributes").read_text(encoding="utf-8")
        self.assertIn("*.bat text eol=crlf", rules)
        self.assertIn("*.sh text eol=lf", rules)


class DeploymentTestsOnWindowsTests(TestCase):
    """The bash-script tests are for Linux; on Windows they are skipped, never failed."""

    def test_bash_is_not_used_on_windows_even_when_a_bash_exists(self):
        from tests.deployment import bash_sandbox

        with patch.object(bash_sandbox.shutil, "which", return_value="C:/Windows/System32/bash.exe"):
            with patch.object(bash_sandbox.os, "name", "nt"):
                self.assertIsNone(bash_sandbox.find_bash())
            if os.name != "nt":
                self.assertEqual(bash_sandbox.find_bash(), "C:/Windows/System32/bash.exe")

    def test_the_skip_reason_says_where_to_run_them(self):
        from tests.deployment import bash_sandbox

        self.assertIn("Linux", bash_sandbox.SKIP_REASON)
        self.assertIn("WSL", bash_sandbox.SKIP_REASON)

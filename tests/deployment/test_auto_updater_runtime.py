from __future__ import annotations

import unittest

from tests.deployment.bash_sandbox import BashSandbox, ROOT, SKIP_REASON, find_bash


@unittest.skipUnless(find_bash(), SKIP_REASON)
class AutoUpdaterRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sandbox = BashSandbox()
        self._install_external_shims()

    def tearDown(self) -> None:
        self.sandbox.close()

    def _install_external_shims(self) -> None:
        self.sandbox.shim(
            "git",
            """
case "$*" in
  "config "*) exit 0 ;;
  "rev-parse --abbrev-ref HEAD") echo master ;;
  "rev-parse HEAD") echo "${TEST_LOCAL_HASH:-same}" ;;
  "ls-remote "*) echo "${TEST_REMOTE_HASH:-same} refs/heads/master" ;;
esac
""",
        )
        self.sandbox.shim(
            "docker",
            """
if [ "${1:-}" = image ] || [ "${1:-}" = run ]; then exit 0; fi
if [ "${1:-}" = inspect ]; then echo "${TEST_RUNNING_HASH:-same}"; exit 0; fi
exit 0
""",
        )
        self.sandbox.shim("sudo", 'exec "$@"')
        self.sandbox.shim("sleep", ":")

    def _one_cycle_script(self) -> str:
        source = (ROOT / "auto_updater.sh").read_text(encoding="utf-8")
        source = source.replace("while true; do", "for _test_cycle in 1; do", 1)
        script = self.sandbox.root / "auto-updater-one-cycle.sh"
        script.write_text(source, encoding="utf-8")
        script.chmod(0o755)
        update = self.sandbox.root / "update.sh"
        update.write_text(
            "#!/bin/bash\n"
            'echo "update AUTO_UPDATE=${AUTO_UPDATE:-}" >> "$TEST_TRACE"\n'
            'exit "${TEST_UPDATE_EXIT:-0}"\n',
            encoding="utf-8",
        )
        update.chmod(0o755)
        return script.name

    def test_a_service_that_is_down_no_longer_triggers_an_update(self) -> None:
        # There is no shared YouTube service to recover any more: only a new version
        # of the code (or an image that is behind it) starts update.sh.
        result = self.sandbox.run(
            [self._one_cycle_script()],
            env={"TEST_HEALTH": "fail"},
        )

        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertFalse(self.sandbox.trace.exists())

    def test_a_new_version_runs_update_sh(self) -> None:
        result = self.sandbox.run(
            [self._one_cycle_script()],
            env={
                "TEST_HEALTH": "fail",
                "TEST_LOCAL_HASH": "old",
                "TEST_REMOTE_HASH": "new",
                "TEST_RUNNING_HASH": "old",
            },
        )

        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(
            "update AUTO_UPDATE=true\n", self.sandbox.trace.read_text()
        )
        self.assertIn("New version detected", result.stdout)

    def test_a_busy_update_skips_the_cycle(self) -> None:
        result = self.sandbox.run(
            [self._one_cycle_script()],
            env={"TEST_LOCAL_HASH": "old", "TEST_REMOTE_HASH": "new", "TEST_RUNNING_HASH": "old", "TEST_UPDATE_EXIT": "75"},
        )

        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(
            "update AUTO_UPDATE=true\n", self.sandbox.trace.read_text()
        )
        self.assertIn("owns the lock", result.stdout)


if __name__ == "__main__":
    unittest.main()

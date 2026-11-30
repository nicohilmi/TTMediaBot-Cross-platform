"""YouTube is handled inside each bot (yt-dlp). The old shared YouTube.js container, its
scripts and Node.js must not come back, and an install that still has the container loses it."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LEGACY_WORDS = (
    "youtube_bridge", "bridge_launcher", "youtube_server_manager", "youtube_services",
    "YOUTUBE_BRIDGE", "bgutil", "youtubei", "npm install", "nodejs", "node --test",
)
SCRIPTS = ("update.sh", "auto_updater.sh", "install.sh", "ttbotdocker.sh", "Dockerfile", "install_windows.bat", "TTMediaBot.bat", "TTMediaBot.sh", "entrypoint.sh")


class LegacyFilesAreGoneTests(unittest.TestCase):
    def test_the_old_bridge_files_do_not_exist(self):
        for name in ("youtube_bridge", "youtube_server_manager.sh", "youtube_services.sh",
                     "bot/services/youtube_bridge.py", "bot/services/bridge_launcher.py",
                     "tests/test_youtube_bridge.py"):
            with self.subTest(path=name):
                self.assertFalse((ROOT / name).exists())

    def test_no_script_mentions_the_bridge_or_node(self):
        for name in SCRIPTS:
            text = (ROOT / name).read_text(encoding="utf-8")
            for word in LEGACY_WORDS:
                with self.subTest(file=name, word=word):
                    self.assertNotIn(word.lower(), text.lower())

    def test_no_python_module_imports_the_bridge(self):
        for path in list((ROOT / "bot").rglob("*.py")) + list((ROOT / "tools").rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            with self.subTest(file=path.name):
                self.assertNotRegex(text, r"youtube_bridge|bridge_launcher|YouTubeBridge")


class UpdaterTests(unittest.TestCase):
    def test_updater_reexecutes_after_replacing_its_own_code(self):
        script = (ROOT / "update.sh").read_text(encoding="utf-8")
        self.assertIn("TTMEDIABOT_UPDATE_REEXECED", script)
        self.assertRegex(script, r'exec bash "\$SCRIPT_DIR/update\.sh"')

    def test_updater_removes_an_old_shared_service_container(self):
        script = (ROOT / "update.sh").read_text(encoding="utf-8")
        self.assertIn("remove_legacy_youtube_service", script)
        main = script[script.index("main() {"):]
        self.assertRegex(
            main,
            re.compile(r"update_and_fix_permissions.*remove_legacy_youtube_service", re.DOTALL),
        )

    def test_the_docker_manager_removes_it_too(self):
        script = (ROOT / "ttbotdocker.sh").read_text(encoding="utf-8")
        self.assertIn('docker rm -f "$LEGACY_YOUTUBE_CONTAINER"', script)

    def test_auto_updater_only_looks_at_the_code_version(self):
        script = (ROOT / "auto_updater.sh").read_text(encoding="utf-8")
        self.assertIn("is_behind_remote", script)
        self.assertNotIn("/health", script)


class DockerImageTests(unittest.TestCase):
    def setUp(self):
        self.text = (ROOT / "Dockerfile").read_text(encoding="utf-8")

    def test_the_base_is_debian_with_a_python_yt_dlp_supports(self):
        match = re.search(r"(?m)^FROM python:(\d+)\.(\d+)[\w.]*-slim-(\w+)$", self.text)
        self.assertIsNotNone(match, "the base image should be a python slim Debian image")
        self.assertGreaterEqual((int(match.group(1)), int(match.group(2))), (3, 11))
        self.assertIn(match.group(3), ("bookworm", "trixie"))
        self.assertNotIn("alpine", self.text.lower())

    def test_it_has_ffmpeg_and_deno_but_no_node(self):
        self.assertRegex(self.text, r"(?m)^\s+ffmpeg \\$")
        self.assertIn("deno", self.text)


if __name__ == "__main__":
    unittest.main()

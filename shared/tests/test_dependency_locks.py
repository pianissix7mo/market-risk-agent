"""Production install and validation must use the same immutable dependency inputs."""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
BOARDS = (
    "tech-pol-odds", "anime-atlas", "space-archive", "world-anomalies",
    "global-cities", "daily-book", "health-planet",
)
CHANNELS = ("market-risk", "ai-ranking", *BOARDS)


class DependencyLocksTests(unittest.TestCase):
    def test_production_installs_use_their_full_hashed_lock(self):
        for channel in CHANNELS:
            with self.subTest(channel=channel):
                lock = ROOT / "channels" / channel / "requirements.lock"
                body = lock.read_text(encoding="utf-8")
                self.assertIn("--require-hashes", body)
                self.assertIn("--only-binary=:all:", body)
                pins = re.findall(r"(?m)^([a-z0-9-]+)==[^\s]+(?:\s+;[^\n]+)?\s+\\\n((?: +--hash=sha256:[0-9a-f]{64}(?: +\\)?\n)+)", body)
                self.assertEqual(len(pins),
                                 len(re.findall(r"(?m)^[a-z0-9-]+==", body)))
                self.assertGreater(len(pins), 0)
                filenames = ("daily-risk", "daily-risk-morning-recovery") if channel == "market-risk" else (channel,)
                for filename in filenames:
                    code = (WORKFLOWS / (filename + ".yml")).read_text(encoding="utf-8")
                    self.assertIn(f"channels/{channel}/requirements.lock", code)
                    needle = "pip install -r requirements.lock" if channel == "ai-ranking" else f"-r channels/{channel}/requirements.lock"
                    self.assertIn(needle, code)
                    self.assertNotIn(f"-r channels/{channel}/requirements.txt", code)

    def test_actions_and_ci_dependency_inputs_are_pinned(self):
        for workflow in WORKFLOWS.glob("*.yml"):
            for ref in re.findall(r"(?m)^\s*(?:-\s*)?uses:\s+actions/[^@\s]+@([^\s]+)", workflow.read_text(encoding="utf-8")):
                self.assertRegex(ref, r"^[0-9a-f]{40}$", workflow.name)
        validation = (WORKFLOWS / "validate.yml").read_text(encoding="utf-8")
        self.assertIn("pip install --no-deps", validation)
        self.assertIn("pip check", validation)
        for channel in CHANNELS:
            test_dir = f"channels/{channel}" + ("" if channel == "ai-ranking" else "/tests")
            self.assertIn(f"run_tests {channel} {test_dir}", validation)


if __name__ == "__main__":
    unittest.main()

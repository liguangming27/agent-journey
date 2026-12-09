import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


class WorkspaceCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = Path(__file__).resolve().parents[1]
        self.env = dict(os.environ)
        self.env["PYTHONPATH"] = os.pathsep.join(
            [str(self.repo / "src"), str(self.repo)]
        )

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "agent_journey", *args],
            cwd=self.repo,
            env=self.env,
            text=True,
            capture_output=True,
        )

    def test_init_creates_a_minimal_valid_workspace(self):
        result = self.run_cli(
            "init", "--root", str(self.root), "--title", "Portable Journey"
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        graph = json.loads((self.root / "journey" / "graph.json").read_text())
        self.assertEqual("Portable Journey", graph["title"])
        self.assertEqual("M0", graph["root"])
        self.assertTrue((self.root / "journey" / "goal.md").exists())
        validated = self.run_cli("validate", "--root", str(self.root), "--strict")
        self.assertEqual(0, validated.returncode, validated.stdout + validated.stderr)
        self.assertEqual("planned", graph["nodes"][0]["status"])

    def test_init_refuses_to_overwrite_an_existing_workspace(self):
        self.assertEqual(0, self.run_cli("init", "--root", str(self.root)).returncode)
        graph_path = self.root / "journey" / "graph.json"
        before = graph_path.read_bytes()
        result = self.run_cli("init", "--root", str(self.root))
        self.assertEqual(2, result.returncode)
        self.assertEqual(before, graph_path.read_bytes())

    def test_drivers_reports_registered_platforms_without_invoking_them(self):
        result = self.run_cli("drivers")
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"])
        by_name = {item["name"]: item for item in payload["drivers"]}
        self.assertEqual({"hermes", "claude", "codex", "deepseek"}, set(by_name))
        for item in by_name.values():
            self.assertIsInstance(item["available"], bool)
            self.assertEqual("v1", item["capabilities"]["protocol_version"])
        self.assertTrue(by_name["deepseek"]["experimental"])


if __name__ == "__main__":
    unittest.main()
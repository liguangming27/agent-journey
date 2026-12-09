"""Tests for driver registry with four platform drivers + CLI dry-run (Tasks 4-7)."""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))


class RegistryFourDriversTests(unittest.TestCase):
    def test_registry_has_four_drivers(self):
        from agent_journey.cli import build_driver_registry
        registry = build_driver_registry()
        names = registry.names()
        for name in ("hermes", "claude", "codex", "deepseek"):
            self.assertIn(name, names, f"{name!r} missing from registry")

    def test_registry_hermes_probe(self):
        from agent_journey.cli import build_driver_registry
        registry = build_driver_registry()
        caps = registry.capabilities("hermes")
        self.assertEqual(caps.driver_id, "hermes")

    def test_registry_claude_probe(self):
        from agent_journey.cli import build_driver_registry
        registry = build_driver_registry()
        caps = registry.capabilities("claude")
        self.assertEqual(caps.driver_id, "claude")

    def test_registry_codex_probe(self):
        from agent_journey.cli import build_driver_registry
        registry = build_driver_registry()
        caps = registry.capabilities("codex")
        self.assertEqual(caps.driver_id, "codex")

    def test_registry_deepseek_probe(self):
        from agent_journey.cli import build_driver_registry
        registry = build_driver_registry()
        caps = registry.capabilities("deepseek")
        self.assertEqual(caps.driver_id, "deepseek")

    def test_cli_deliberate_dry_run_hermes_resolves(self):
        """CLI deliberate --dry-run must resolve hermes driver name without error."""
        import subprocess, sys, json, tempfile, pathlib
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            # init a minimal graph
            graph = {
                "journey_id": "j1",
                "schema_version": "1",
                "nodes": {"n1": {"node_id": "n1", "label": "start", "status": "pending", "transitions": []}},
                "initial_node": "n1",
                "created_at": "2026-01-01T00:00:00Z",
            }
            (root / "journey").mkdir()
            import json as _json
            (root / "journey" / "graph.json").write_text(_json.dumps(graph))
            # We only test that the driver name resolves; the deliberate command
            # itself will likely fail without a gate, that is acceptable.
            result = subprocess.run(
                [sys.executable, "-m", "agent_journey", "deliberate",
                 "--gate-id", "g1", "--driver-a", "hermes", "--driver-b", "claude",
                 "--dry-run", "--root", str(root)],
                capture_output=True, text=True, timeout=10,
            )
            # Must NOT print "unknown driver"
            self.assertNotIn("unknown driver", result.stdout)
            self.assertNotIn("unknown driver", result.stderr)

    def test_cli_deliberate_dry_run_codex_deepseek_resolves(self):
        import subprocess, sys, tempfile, pathlib, json as _json
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            graph = {
                "journey_id": "j2",
                "schema_version": "1",
                "nodes": {"n1": {"node_id": "n1", "label": "start", "status": "pending", "transitions": []}},
                "initial_node": "n1",
                "created_at": "2026-01-01T00:00:00Z",
            }
            (root / "journey").mkdir()
            (root / "journey" / "graph.json").write_text(_json.dumps(graph))
            result = subprocess.run(
                [sys.executable, "-m", "agent_journey", "deliberate",
                 "--gate-id", "g2", "--driver-a", "codex", "--driver-b", "deepseek",
                 "--dry-run", "--root", str(root)],
                capture_output=True, text=True, timeout=10,
            )
            self.assertNotIn("unknown driver", result.stdout)
            self.assertNotIn("unknown driver", result.stderr)


if __name__ == "__main__":
    unittest.main()

"""Tests for the Claude Code platform adapter (Task 5).

RED phase: these tests fail until src/agent_journey/drivers/claude.py is written.
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from agent_journey.drivers import (
    AgentArtifact,
    AgentRequest,
    DriverCapabilities,
    DriverError,
)
from agent_journey.core import TransitionError

PYTHON = sys.executable
FIXTURE = Path(__file__).parent / "fixtures" / "fake_claude.py"


def _make_request(prompt="hello", schema=None, timeout=5.0, **kw):
    kwargs = dict(
        request_id="req-c1",
        role="proposer",
        phase="proposal",
        prompt=prompt,
        json_schema=schema,
        timeout_seconds=timeout,
    )
    kwargs.update(kw)
    return AgentRequest(**kwargs)


def _make_driver(mode="ok", schema=None, timeout=5.0, payload_override=""):
    from agent_journey.drivers.claude import ClaudeDriver

    env_extra = {"FAKE_CLAUDE_MODE": mode}
    if payload_override:
        env_extra["FAKE_CLAUDE_PAYLOAD"] = payload_override
    return ClaudeDriver(
        executable=PYTHON,
        extra_argv=[str(FIXTURE)],
        default_schema=schema,
        default_timeout=timeout,
        _env_extra=env_extra,
    )


class ClaudeDriverProbeTests(unittest.TestCase):
    def test_default_executable_is_resolved_from_path(self):
        from agent_journey.drivers.claude import ClaudeDriver

        self.assertEqual("claude", ClaudeDriver()._executable)

    def test_probe_no_subprocess(self):
        from agent_journey.drivers.claude import ClaudeDriver

        with mock.patch("subprocess.Popen") as mock_popen:
            driver = ClaudeDriver(executable="/nonexistent/claude", _env_extra={})
            caps = driver.probe()
            mock_popen.assert_not_called()
        self.assertIsInstance(caps, DriverCapabilities)

    def test_probe_driver_id(self):
        from agent_journey.drivers.claude import ClaudeDriver

        driver = ClaudeDriver(executable="/nonexistent/claude", _env_extra={})
        caps = driver.probe()
        self.assertEqual(caps.driver_id, "claude")

    def test_probe_structured_output_true(self):
        driver = _make_driver()
        caps = driver.probe()
        self.assertTrue(caps.structured_output)

    def test_probe_fresh_context(self):
        driver = _make_driver()
        caps = driver.probe()
        self.assertTrue(caps.fresh_context)

    def test_probe_unavailable(self):
        from agent_journey.drivers.claude import ClaudeDriver

        with mock.patch("shutil.which", return_value=None):
            driver = ClaudeDriver(executable="claude_nonexistent_xyz", _env_extra={})
            caps = driver.probe()
        self.assertIsInstance(caps, DriverCapabilities)
        self.assertEqual(caps.driver_id, "claude")


class ClaudeDriverInvokeTests(unittest.TestCase):
    def test_ok_returns_artifact(self):
        schema = {"type": "object", "additionalProperties": True}
        driver = _make_driver(schema=schema)
        artifact = driver.invoke(_make_request(schema=schema))
        self.assertIsInstance(artifact, AgentArtifact)
        self.assertEqual(artifact.request_id, "req-c1")

    def test_ok_payload_from_structured_output(self):
        schema = {"type": "object", "additionalProperties": True}
        driver = _make_driver(schema=schema)
        artifact = driver.invoke(_make_request(schema=schema))
        self.assertIn("answer", artifact.payload)
        self.assertEqual(artifact.payload["answer"], "claude_ok")

    def test_fresh_process_per_invoke(self):
        schema = {"type": "object", "additionalProperties": True}
        driver = _make_driver(schema=schema)
        a1 = driver.invoke(_make_request(schema=schema))
        a2 = driver.invoke(_make_request(schema=schema))
        self.assertNotEqual(a1.payload["pid"], a2.payload["pid"])

    def test_nonzero_exit_raises_driver_error(self):
        driver = _make_driver(mode="error")
        with self.assertRaises(DriverError):
            driver.invoke(_make_request())

    def test_badjson_raises_driver_error(self):
        driver = _make_driver(mode="badjson")
        with self.assertRaises(DriverError):
            driver.invoke(_make_request())

    def test_is_error_true_raises_driver_error(self):
        driver = _make_driver(mode="is_error")
        with self.assertRaises(DriverError):
            driver.invoke(_make_request())

    def test_no_structured_output_key_raises_driver_error(self):
        driver = _make_driver(mode="no_structured_output")
        with self.assertRaises(DriverError):
            driver.invoke(_make_request())

    def test_timeout_raises_transition_error(self):
        driver = _make_driver(mode="timeout", timeout=0.5)
        with self.assertRaises(TransitionError):
            driver.invoke(_make_request(timeout=0.5))

    def test_schema_validation_pass(self):
        schema = {
            "type": "object",
            "properties": {"answer": {"type": "string"}},
            "required": ["answer"],
            "additionalProperties": True,
        }
        driver = _make_driver(schema=schema)
        artifact = driver.invoke(_make_request(schema=schema))
        self.assertEqual(artifact.payload["answer"], "claude_ok")

    def test_unavailable_raises_driver_error_on_invoke(self):
        from agent_journey.drivers.claude import ClaudeDriver

        driver = ClaudeDriver(executable="/nonexistent/claude", _env_extra={})
        with self.assertRaises(DriverError):
            driver.invoke(_make_request())

    def test_prompt_via_stdin_not_argv(self):
        sentinel = "SENTINEL_CLAUDE_PROMPT_42"
        schema = {"type": "object", "additionalProperties": True}
        driver = _make_driver(schema=schema)
        req = _make_request(prompt=sentinel, schema=schema)
        import subprocess
        original_popen = subprocess.Popen
        recorded_argv = []

        def spy_popen(argv, **kw):
            recorded_argv.extend(argv)
            return original_popen(argv, **kw)

        with mock.patch("subprocess.Popen", side_effect=spy_popen):
            driver.invoke(req)

        for arg in recorded_argv:
            self.assertNotIn(sentinel, str(arg), "prompt leaked into argv")

    def test_reserved_identity_in_payload_rejected(self):
        payload_with_reserved = json.dumps({"role": "forged", "answer": "x"})
        driver = _make_driver(
            payload_override=payload_with_reserved,
            schema={"type": "object", "additionalProperties": True},
        )
        with self.assertRaises(DriverError):
            driver.invoke(_make_request(schema={"type": "object", "additionalProperties": True}))

    def test_driver_meta_in_artifact(self):
        schema = {"type": "object", "additionalProperties": True}
        driver = _make_driver(schema=schema)
        artifact = driver.invoke(_make_request(schema=schema))
        self.assertEqual(artifact.driver["driver_id"], "claude")
        self.assertIn("driver_version", artifact.driver)


if __name__ == "__main__":
    unittest.main()

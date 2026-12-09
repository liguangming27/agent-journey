"""Tests for the Hermes platform adapter (Tasks 4).

RED phase: these tests fail until src/agent_journey/drivers/hermes.py is written.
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
FIXTURE = Path(__file__).parent / "fixtures" / "fake_hermes.py"


def _make_request(prompt="hello", schema=None, timeout=5.0, **kw):
    kwargs = dict(
        request_id="req-h1",
        role="proposer",
        phase="proposal",
        prompt=prompt,
        json_schema=schema,
        timeout_seconds=timeout,
    )
    kwargs.update(kw)
    return AgentRequest(**kwargs)


def _make_driver(mode="ok", schema=None, timeout=5.0, payload_override=""):
    from agent_journey.drivers.hermes import HermesDriver

    env_extra = {"FAKE_HERMES_MODE": mode}
    if payload_override:
        env_extra["FAKE_HERMES_PAYLOAD"] = payload_override
    return HermesDriver(
        executable=PYTHON,
        extra_argv=[str(FIXTURE)],
        default_schema=schema,
        default_timeout=timeout,
        _env_extra=env_extra,
    )


class HermesDriverProbeTests(unittest.TestCase):
    def test_default_executable_is_resolved_from_path(self):
        from agent_journey.drivers.hermes import HermesDriver

        self.assertEqual("hermes", HermesDriver()._executable)

    def test_probe_no_subprocess(self):
        """probe() must not spawn any subprocess (side-effect-free)."""
        from agent_journey.drivers.hermes import HermesDriver

        with mock.patch("subprocess.Popen") as mock_popen:
            # Fake executable path that doesn't exist - still probe must not call Popen
            driver = HermesDriver(
                executable="/nonexistent/hermes",
                _env_extra={},
            )
            caps = driver.probe()
            mock_popen.assert_not_called()
        self.assertIsInstance(caps, DriverCapabilities)

    def test_probe_unavailable_has_driver_id(self):
        from agent_journey.drivers.hermes import HermesDriver

        driver = HermesDriver(executable="/nonexistent/hermes", _env_extra={})
        caps = driver.probe()
        self.assertEqual(caps.driver_id, "hermes")

    def test_probe_available_uses_shutil_which(self):
        from agent_journey.drivers.hermes import HermesDriver

        with mock.patch("shutil.which", return_value=None):
            driver = HermesDriver(executable="hermes", _env_extra={})
            caps = driver.probe()
        # driver_version must still be a non-empty string
        self.assertTrue(caps.driver_version)

    def test_probe_structured_output_true(self):
        driver = _make_driver()
        caps = driver.probe()
        self.assertTrue(caps.structured_output)

    def test_probe_fresh_context(self):
        driver = _make_driver()
        caps = driver.probe()
        self.assertTrue(caps.fresh_context)


class HermesDriverInvokeTests(unittest.TestCase):
    def test_ok_returns_artifact(self):
        driver = _make_driver(
            schema={"type": "object", "additionalProperties": True}
        )
        req = _make_request(schema={"type": "object", "additionalProperties": True})
        artifact = driver.invoke(req)
        self.assertIsInstance(artifact, AgentArtifact)
        self.assertEqual(artifact.request_id, "req-h1")
        self.assertEqual(artifact.role, "proposer")
        self.assertEqual(artifact.phase, "proposal")

    def test_ok_payload_contains_expected_keys(self):
        driver = _make_driver(
            schema={"type": "object", "additionalProperties": True}
        )
        req = _make_request(schema={"type": "object", "additionalProperties": True})
        artifact = driver.invoke(req)
        self.assertIn("answer", artifact.payload)
        self.assertEqual(artifact.payload["answer"], "hermes_ok")

    def test_fresh_process_per_invoke(self):
        """Two invocations must spawn two distinct PIDs."""
        driver = _make_driver(
            schema={"type": "object", "additionalProperties": True}
        )
        schema = {"type": "object", "additionalProperties": True}
        a1 = driver.invoke(_make_request(schema=schema))
        a2 = driver.invoke(_make_request(schema=schema))
        self.assertNotEqual(a1.payload["pid"], a2.payload["pid"])

    def test_nonzero_exit_raises_driver_error(self):
        driver = _make_driver(mode="error")
        with self.assertRaises(DriverError):
            driver.invoke(_make_request())

    def test_badjson_result_raises_driver_error(self):
        driver = _make_driver(mode="badjson")
        with self.assertRaises(DriverError):
            driver.invoke(_make_request())

    def test_no_result_event_raises_driver_error(self):
        driver = _make_driver(mode="no_result")
        with self.assertRaises(DriverError):
            driver.invoke(_make_request())

    def test_result_exit_code_nonzero_raises_driver_error(self):
        driver = _make_driver(mode="result_error")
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
        self.assertEqual(artifact.payload["answer"], "hermes_ok")

    def test_schema_validation_fail_raises_driver_error(self):
        schema = {
            "type": "object",
            "properties": {"must_be_integer": {"type": "integer"}},
            "required": ["must_be_integer"],
            "additionalProperties": False,
        }
        driver = _make_driver(schema=schema)
        with self.assertRaises(Exception):  # SchemaError or DriverError
            driver.invoke(_make_request(schema=schema))

    def test_unavailable_raises_driver_error_on_invoke(self):
        from agent_journey.drivers.hermes import HermesDriver

        driver = HermesDriver(executable="/nonexistent/hermes", _env_extra={})
        with self.assertRaises(DriverError):
            driver.invoke(_make_request())

    def test_prompt_sent_via_stdin_not_argv(self):
        """The prompt must not appear in the child's argv."""
        sentinel = "SENTINEL_PROMPT_CONTENT_UNIQUE_42"
        driver = _make_driver(schema={"type": "object", "additionalProperties": True})
        req = _make_request(
            prompt=sentinel,
            schema={"type": "object", "additionalProperties": True},
        )
        # Wrap Popen to record argv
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
        """A payload smuggling request_id/role/phase must be rejected."""
        # Craft payload with reserved key
        payload_with_reserved = json.dumps({"request_id": "forged", "answer": "x"})
        driver = _make_driver(
            payload_override=payload_with_reserved,
            schema={"type": "object", "additionalProperties": True},
        )
        with self.assertRaises(DriverError):
            driver.invoke(_make_request(schema={"type": "object", "additionalProperties": True}))

    def test_driver_meta_in_artifact(self):
        driver = _make_driver(schema={"type": "object", "additionalProperties": True})
        artifact = driver.invoke(_make_request(schema={"type": "object", "additionalProperties": True}))
        self.assertEqual(artifact.driver["driver_id"], "hermes")
        self.assertIn("driver_version", artifact.driver)
        self.assertIn("protocol_version", artifact.driver)


class HermesDriverUnavailableProbeTests(unittest.TestCase):
    def test_probe_when_unavailable(self):
        from agent_journey.drivers.hermes import HermesDriver

        with mock.patch("shutil.which", return_value=None):
            driver = HermesDriver(executable="hermes_nonexistent_xyz", _env_extra={})
            caps = driver.probe()
        self.assertEqual(caps.driver_id, "hermes")
        self.assertIsInstance(caps, DriverCapabilities)


if __name__ == "__main__":
    unittest.main()

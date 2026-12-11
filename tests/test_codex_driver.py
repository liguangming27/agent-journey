"""Tests for the Codex platform adapter (Task 6).

RED phase: fail until src/agent_journey/drivers/codex.py is written.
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
FIXTURE = Path(__file__).parent / "fixtures" / "fake_codex.py"


def _make_request(prompt="hello", schema=None, timeout=5.0, **kw):
    kwargs = dict(
        request_id="req-cx1",
        role="proposer",
        phase="proposal",
        prompt=prompt,
        json_schema=schema,
        timeout_seconds=timeout,
    )
    kwargs.update(kw)
    return AgentRequest(**kwargs)


def _make_driver(mode="ok", schema=None, timeout=5.0, payload_override=""):
    from agent_journey.drivers.codex import CodexDriver

    env_extra = {"FAKE_CODEX_MODE": mode}
    if payload_override:
        env_extra["FAKE_CODEX_PAYLOAD"] = payload_override
    return CodexDriver(
        executable=PYTHON,
        extra_argv=[str(FIXTURE)],
        default_schema=schema,
        default_timeout=timeout,
        _env_extra=env_extra,
    )


class CodexDriverProbeTests(unittest.TestCase):
    def test_probe_no_subprocess(self):
        from agent_journey.drivers.codex import CodexDriver

        with mock.patch("subprocess.Popen") as mock_popen:
            driver = CodexDriver(executable="/nonexistent/codex", _env_extra={})
            caps = driver.probe()
            mock_popen.assert_not_called()
        self.assertIsInstance(caps, DriverCapabilities)

    def test_probe_driver_id(self):
        from agent_journey.drivers.codex import CodexDriver

        driver = CodexDriver(executable="/nonexistent/codex", _env_extra={})
        caps = driver.probe()
        self.assertEqual(caps.driver_id, "codex")

    def test_probe_unavailable(self):
        from agent_journey.drivers.codex import CodexDriver

        with mock.patch("shutil.which", return_value=None):
            driver = CodexDriver(executable="codex_xyz", _env_extra={})
            caps = driver.probe()
        self.assertIsInstance(caps, DriverCapabilities)

    def test_probe_fresh_context_true(self):
        driver = _make_driver()
        self.assertTrue(driver.probe().fresh_context)


class CodexDriverInvokeTests(unittest.TestCase):
    def test_ok_returns_artifact(self):
        schema = {"type": "object", "additionalProperties": True}
        driver = _make_driver(schema=schema)
        artifact = driver.invoke(_make_request(schema=schema))
        self.assertIsInstance(artifact, AgentArtifact)
        self.assertEqual(artifact.request_id, "req-cx1")

    def test_ok_payload_from_agent_message(self):
        schema = {"type": "object", "additionalProperties": True}
        driver = _make_driver(schema=schema)
        artifact = driver.invoke(_make_request(schema=schema))
        self.assertIn("answer", artifact.payload)
        self.assertEqual(artifact.payload["answer"], "codex_ok")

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

    def test_badjson_line_raises_driver_error(self):
        driver = _make_driver(mode="badjson")
        with self.assertRaises(DriverError):
            driver.invoke(_make_request())

    def test_two_final_messages_raises_driver_error(self):
        driver = _make_driver(mode="two_final")
        with self.assertRaises(DriverError):
            driver.invoke(_make_request())

    def test_commentary_and_tool_items_before_final_are_ignored(self):
        schema = {"type": "object", "additionalProperties": True}
        artifact = _make_driver(
            mode="commentary_then_final", schema=schema
        ).invoke(_make_request(schema=schema))
        self.assertEqual("final", artifact.payload["answer"])

    def test_commentary_without_final_answer_is_rejected(self):
        with self.assertRaisesRegex(DriverError, "final"):
            _make_driver(mode="commentary_only").invoke(_make_request())

    def test_no_final_message_raises_driver_error(self):
        driver = _make_driver(mode="no_final")
        with self.assertRaises(DriverError):
            driver.invoke(_make_request())

    def test_no_turn_completed_raises_driver_error(self):
        driver = _make_driver(mode="no_completed")
        with self.assertRaises(DriverError):
            driver.invoke(_make_request())

    def test_error_event_raises_driver_error(self):
        driver = _make_driver(mode="error_event")
        with self.assertRaises(DriverError):
            driver.invoke(_make_request())

    def test_timeout_raises_transition_error(self):
        driver = _make_driver(mode="timeout", timeout=0.5)
        with self.assertRaises(TransitionError):
            driver.invoke(_make_request(timeout=0.5))

    def test_unavailable_raises_driver_error_on_invoke(self):
        from agent_journey.drivers.codex import CodexDriver

        driver = CodexDriver(executable="/nonexistent/codex", _env_extra={})
        with self.assertRaises(DriverError):
            driver.invoke(_make_request())

    def test_prompt_via_stdin_not_argv(self):
        sentinel = "SENTINEL_CODEX_PROMPT_42"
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
            self.assertNotIn(sentinel, str(arg))

    def test_default_command_skips_git_repository_check(self):
        from agent_journey.drivers.codex import CodexDriver

        proc = mock.Mock(returncode=0)
        proc.communicate.return_value = (
            b'{"type":"item.completed","item":{"type":"agent_message","phase":"final_answer","text":"{\\"answer\\":\\"ok\\"}"}}\n'
            b'{"type":"turn.completed"}\n',
            b"",
        )
        with mock.patch(
            "agent_journey.drivers.codex._resolve_codex_auth_env",
            return_value={},
        ):
            with mock.patch("subprocess.Popen", return_value=proc) as popen:
                CodexDriver().invoke(_make_request())
        self.assertIn("--skip-git-repo-check", popen.call_args.args[0])

    def test_reserved_identity_in_payload_rejected(self):
        payload_with_reserved = json.dumps({"phase": "forged", "answer": "x"})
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
        self.assertEqual(artifact.driver["driver_id"], "codex")
        self.assertIn("driver_version", artifact.driver)


class CodexAuthenticationEnvironmentTests(unittest.TestCase):
    def test_reads_only_configured_provider_env_key_from_current_environment(self):
        from agent_journey.drivers.codex import _resolve_codex_auth_env

        config = (
            'model_provider = "custom"\n'
            '[model_providers.custom]\n'
            'env_key = "CUSTOM_PROVIDER_API_KEY"\n'
        )
        with mock.patch("pathlib.Path.read_text", return_value=config):
            with mock.patch.dict(
                os.environ,
                {
                    "CUSTOM_PROVIDER_API_KEY": "configured-provider-secret",
                    "UNRELATED_API_KEY": "must-not-forward",
                },
                clear=False,
            ):
                self.assertEqual(
                    {"CUSTOM_PROVIDER_API_KEY": "configured-provider-secret"},
                    _resolve_codex_auth_env(),
                )

    def test_falls_back_to_launchctl_on_macos(self):
        from agent_journey.drivers.codex import _resolve_codex_auth_env

        config = (
            'model_provider = "custom"\n'
            '[model_providers.custom]\n'
            'env_key = "CUSTOM_PROVIDER_API_KEY"\n'
        )
        completed = mock.Mock(returncode=0, stdout="launchd-secret\n")
        with mock.patch("pathlib.Path.read_text", return_value=config):
            with mock.patch.dict(os.environ, {}, clear=True):
                with mock.patch("sys.platform", "darwin"):
                    with mock.patch("subprocess.run", return_value=completed) as run:
                        self.assertEqual(
                            {"CUSTOM_PROVIDER_API_KEY": "launchd-secret"},
                            _resolve_codex_auth_env(),
                        )
        run.assert_called_once_with(
            ["launchctl", "getenv", "CUSTOM_PROVIDER_API_KEY"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )

    def test_ignores_invalid_env_key_name(self):
        from agent_journey.drivers.codex import _resolve_codex_auth_env

        config = (
            'model_provider = "bad"\n'
            '[model_providers.bad]\n'
            'env_key = "BAD-NAME"\n'
        )
        with mock.patch("pathlib.Path.read_text", return_value=config):
            self.assertEqual({}, _resolve_codex_auth_env())

    def test_invoke_forwards_only_resolved_codex_auth(self):
        secret = "provider-secret-for-child"
        schema = {"type": "object", "additionalProperties": True}
        driver = _make_driver(schema=schema)
        import subprocess
        original_popen = subprocess.Popen
        recorded_env = {}

        def spy_popen(argv, **kw):
            recorded_env.update(kw["env"])
            return original_popen(argv, **kw)

        with mock.patch(
            "agent_journey.drivers.codex._resolve_codex_auth_env",
            return_value={"CUSTOM_PROVIDER_API_KEY": secret},
        ):
            with mock.patch("subprocess.Popen", side_effect=spy_popen):
                driver.invoke(_make_request(schema=schema))

        self.assertEqual(secret, recorded_env["CUSTOM_PROVIDER_API_KEY"])
        self.assertNotIn("UNRELATED_API_KEY", recorded_env)

    def test_invoke_rejects_auth_value_echo_without_leaking_value(self):
        secret = "provider-secret-must-not-leak"
        payload = json.dumps({"answer": secret})
        driver = _make_driver(
            payload_override=payload,
            schema={"type": "object", "additionalProperties": True},
        )
        with mock.patch(
            "agent_journey.drivers.codex._resolve_codex_auth_env",
            return_value={"CUSTOM_PROVIDER_API_KEY": secret},
        ):
            with self.assertRaises(DriverError) as raised:
                driver.invoke(
                    _make_request(
                        schema={"type": "object", "additionalProperties": True}
                    )
                )
        self.assertNotIn(secret, str(raised.exception))
        self.assertIn("credential", str(raised.exception))

    def test_nonzero_exit_redacts_auth_value_from_stderr(self):
        secret = "provider-secret-in-stderr"
        driver = _make_driver()
        proc = mock.Mock(returncode=1)
        proc.communicate.return_value = (b"", f"failed with {secret}".encode())
        with mock.patch(
            "agent_journey.drivers.codex._resolve_codex_auth_env",
            return_value={"CUSTOM_PROVIDER_API_KEY": secret},
        ):
            with mock.patch("subprocess.Popen", return_value=proc):
                with self.assertRaises(DriverError) as raised:
                    driver.invoke(_make_request())
        self.assertNotIn(secret, str(raised.exception))
        self.assertIn("[REDACTED]", str(raised.exception))


if __name__ == "__main__":
    unittest.main()

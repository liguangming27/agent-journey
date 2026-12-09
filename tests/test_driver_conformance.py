import os as _os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))

from agent_journey.drivers import (
    AgentRequest,
    DriverCapabilities,
    DriverError,
    SubprocessDriver,
)
from agent_journey.core import TransitionError

FIXTURE = Path(__file__).parent / "fixtures" / "fake_driver.py"
PYTHON = sys.executable


def _make_driver(mode: str, extra_argv=(), env_allowlist=(), schema=None, timeout=None):
    """Return a SubprocessDriver aimed at the fake_driver fixture."""
    argv = [PYTHON, str(FIXTURE), mode] + list(extra_argv)
    return SubprocessDriver(
        argv=argv,
        driver_id="fake",
        driver_version="1.0",
        env_allowlist=list(env_allowlist),
        default_schema=schema,
        default_timeout=timeout,
    )


def _make_request(mode_str="", schema=None, timeout=None, **overrides):
    kwargs = dict(
        request_id="req-1",
        role="proposer",
        phase="proposal",
        prompt=f"test prompt for mode={mode_str}",
        json_schema=schema,
        timeout_seconds=timeout,
    )
    kwargs.update(overrides)
    return AgentRequest(**kwargs)


class SubprocessDriverProbeTests(unittest.TestCase):
    def test_probe_returns_driver_capabilities(self):
        driver = _make_driver("echo")
        caps = driver.probe()
        self.assertIsInstance(caps, DriverCapabilities)
        self.assertEqual("fake", caps.driver_id)
        self.assertEqual("1.0", caps.driver_version)
        self.assertEqual("v1", caps.protocol_version)

    def test_probe_structured_output_matches_schema_capability(self):
        driver = _make_driver("echo", schema={"type": "object", "properties": {}, "additionalProperties": True})
        caps = driver.probe()
        self.assertTrue(caps.structured_output)

    def test_probe_fresh_context_is_true(self):
        driver = _make_driver("echo")
        caps = driver.probe()
        self.assertTrue(caps.fresh_context)


class SubprocessDriverInvokeTests(unittest.TestCase):
    def test_valid_echo_returns_artifact(self):
        driver = _make_driver(
            "echo",
            schema={
                "type": "object",
                "additionalProperties": True,
                "properties": {
                    "prompt": {"type": "string"},
                    "pid": {"type": "integer"},
                },
            },
        )
        req = _make_request("echo")
        artifact = driver.invoke(req)
        self.assertEqual("req-1", artifact.request_id)
        self.assertEqual("proposer", artifact.role)
        self.assertEqual("proposal", artifact.phase)
        self.assertIn("prompt", artifact.payload)
        self.assertIn("pid", artifact.payload)
        self.assertEqual("fake", artifact.driver["driver_id"])

    def test_prompt_reaches_child_via_stdin(self):
        driver = _make_driver(
            "echo",
            schema={"type": "object", "additionalProperties": True,
                    "properties": {"prompt": {"type": "string"}, "pid": {"type": "integer"}}},
        )
        req = _make_request("echo", prompt="canary-payload-xyz")
        artifact = driver.invoke(req)
        self.assertEqual("canary-payload-xyz", artifact.payload["prompt"])

    def test_stdout_pollution_causes_rejection(self):
        """The 'dirty' mode prints banner lines before the JSON — must be rejected."""
        driver = _make_driver(
            "dirty",
            schema={"type": "object", "additionalProperties": True,
                    "properties": {"prompt": {"type": "string"}, "pid": {"type": "integer"}}},
        )
        req = _make_request("dirty")
        with self.assertRaises(DriverError):
            driver.invoke(req)

    def test_nonzero_exit_raises_driver_error(self):
        driver = _make_driver("fail")
        req = _make_request("fail")
        with self.assertRaises(DriverError) as ctx:
            driver.invoke(req)
        self.assertIn("exit", str(ctx.exception).lower())

    def test_invalid_json_raises_driver_error(self):
        driver = _make_driver("badjson")
        req = _make_request("badjson")
        with self.assertRaises(DriverError):
            driver.invoke(req)

    def test_timeout_raises_transition_error_and_kills_process(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        marker = Path(tmp.name) / "survived"
        start_marker = Path(tmp.name) / "started"
        driver = _make_driver(
            "sleep",
            extra_argv=["--seconds", "10", "--marker", str(marker),
                        "--start-marker", str(start_marker)],
            timeout=1,
        )
        req = _make_request("sleep", timeout=1)
        t0 = time.monotonic()
        with self.assertRaises(TransitionError):
            driver.invoke(req)
        elapsed = time.monotonic() - t0
        # Must finish within a generous bound (not wait for the full sleep)
        self.assertLess(elapsed, 8.0)
        # The marker file must NOT have been written (process killed)
        self.assertFalse(marker.exists())

    def test_schema_missing_required_field_raises_schema_error(self):
        from agent_journey.drivers.schema import SchemaError
        driver = _make_driver(
            "echo",
            schema={
                "type": "object",
                "required": ["prompt", "missing_required_field"],
                "properties": {
                    "prompt": {"type": "string"},
                    "missing_required_field": {"type": "string"},
                    "pid": {"type": "integer"},
                },
            },
        )
        req = _make_request("echo")
        with self.assertRaises(SchemaError):
            driver.invoke(req)

    def test_schema_extra_field_rejected_when_additional_properties_false(self):
        from agent_journey.drivers.schema import SchemaError
        driver = _make_driver(
            "echo",
            schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["prompt"],
                "properties": {
                    "prompt": {"type": "string"},
                    # pid is returned by fake driver but NOT in schema
                },
            },
        )
        req = _make_request("echo")
        with self.assertRaises(SchemaError):
            driver.invoke(req)


class RequestIdRoleTamperTests(unittest.TestCase):
    """Model output must not be able to override request_id or role."""

    def test_forged_request_id_is_replaced_with_original(self):
        """The 'forge' mode returns different request_id/role in its JSON payload."""
        driver = _make_driver(
            "forge",
            schema={"type": "object", "additionalProperties": True, "properties": {
                "prompt": {"type": "string"}
            }},
        )
        req = _make_request("forge", request_id="req-safe", role="proposer", phase="proposal")
        artifact = driver.invoke(req)
        self.assertEqual("req-safe", artifact.request_id)
        self.assertEqual("proposer", artifact.role)
        self.assertEqual("proposal", artifact.phase)

    def test_identity_fields_inside_payload_are_rejected_fail_closed(self):
        """A payload that smuggles request_id/role/phase must be refused.

        The artifact top level is the only authoritative identity source; a
        payload carrying those reserved keys could mislead a downstream
        consumer that reads them, so the driver fails closed rather than
        silently stripping (which could hide a buggy or hostile adapter).
        """
        driver = _make_driver(
            "forge_payload",
            schema={"type": "object", "additionalProperties": True, "properties": {
                "prompt": {"type": "string"}
            }},
        )
        req = _make_request("forge_payload", request_id="req-safe",
                            role="proposer", phase="proposal")
        with self.assertRaises(DriverError) as ctx:
            driver.invoke(req)
        msg = str(ctx.exception).lower()
        self.assertTrue(
            any(field in msg for field in ("request_id", "role", "phase", "reserved")),
            msg,
        )


class ProbePurityTests(unittest.TestCase):
    """probe() must be side-effect-free: no subprocess spawned."""

    def test_probe_does_not_spawn_subprocess(self):
        driver = _make_driver("echo")
        with mock.patch("subprocess.Popen") as popen:
            caps = driver.probe()
        popen.assert_not_called()
        self.assertEqual("fake", caps.driver_id)


class PromptTransportHygieneTests(unittest.TestCase):
    """The prompt travels over stdin only; no scratch prompt file is created."""

    def test_invoke_creates_no_temp_prompt_directory(self):
        driver = _make_driver(
            "echo",
            schema={"type": "object", "additionalProperties": True,
                    "properties": {"prompt": {"type": "string"}, "pid": {"type": "integer"}}},
        )
        req = _make_request("echo", prompt="stdin-only-canary")
        # The child process is still real; only mkdtemp is observed.
        with mock.patch("tempfile.mkdtemp") as mkdtemp:
            artifact = driver.invoke(req)
        mkdtemp.assert_not_called()
        self.assertEqual("stdin-only-canary", artifact.payload["prompt"])


class SingleWriterBoundaryTests(unittest.TestCase):
    """The Driver API offers no channel to write journey/root state.

    Single-writer is a protocol-boundary guarantee: because AgentRequest
    exposes no root/state-write location, a driver literally has nowhere to
    receive one. This is an architectural responsibility, enforced by the
    request's field surface, not by runtime import interception.
    """

    def test_agent_request_exposes_no_state_write_fields(self):
        import dataclasses
        field_names = {f.name for f in dataclasses.fields(AgentRequest)}
        self.assertEqual(
            {"request_id", "role", "phase", "prompt", "json_schema",
             "cwd", "timeout_seconds"},
            field_names,
        )
        forbidden = {"root", "journey_root", "state", "state_path",
                     "graph", "graph_path", "event_log", "db", "db_path",
                     "store", "write_path", "output_path"}
        self.assertEqual(set(), field_names & forbidden)


class FreshProcessTests(unittest.TestCase):
    def test_two_invocations_spawn_different_pids(self):
        driver = _make_driver(
            "echo",
            schema={"type": "object", "additionalProperties": True,
                    "properties": {"prompt": {"type": "string"}, "pid": {"type": "integer"}}},
        )
        schema = {"type": "object", "additionalProperties": True,
                  "properties": {"prompt": {"type": "string"}, "pid": {"type": "integer"}}}
        req1 = AgentRequest(request_id="req-a", role="proposer", phase="p1",
                            prompt="first", json_schema=schema)
        req2 = AgentRequest(request_id="req-b", role="proposer", phase="p2",
                            prompt="second", json_schema=schema)
        a1 = driver.invoke(req1)
        a2 = driver.invoke(req2)
        self.assertNotEqual(a1.payload["pid"], a2.payload["pid"])


class EnvironmentIsolationTests(unittest.TestCase):
    def test_sensitive_env_not_forwarded_by_default(self):
        """SECRET_CANARY must not appear in the child environment."""
        canary = "super-secret-canary-value-12345"
        import os
        os.environ["SECRET_CANARY"] = canary
        try:
            driver = _make_driver(
                "env",
                extra_argv=["--names", "SECRET_CANARY"],
                schema={"type": "object", "additionalProperties": True,
                        "properties": {"env": {"type": "object", "additionalProperties": True},
                                       "pid": {"type": "integer"}}},
            )
            req = _make_request("env")
            artifact = driver.invoke(req)
            self.assertIsNone(artifact.payload["env"]["SECRET_CANARY"])
        finally:
            if "SECRET_CANARY" in os.environ:
                del os.environ["SECRET_CANARY"]

    def test_explicit_allowlist_forwards_named_env(self):
        import os
        os.environ["FAKE_DRIVER_SAFE_VAR"] = "forwarded-value"
        try:
            driver = _make_driver(
                "env",
                extra_argv=["--names", "FAKE_DRIVER_SAFE_VAR"],
                env_allowlist=["FAKE_DRIVER_SAFE_VAR"],
                schema={"type": "object", "additionalProperties": True,
                        "properties": {"env": {"type": "object", "additionalProperties": True},
                                       "pid": {"type": "integer"}}},
            )
            req = _make_request("env")
            artifact = driver.invoke(req)
            self.assertEqual("forwarded-value", artifact.payload["env"]["FAKE_DRIVER_SAFE_VAR"])
        finally:
            os.environ.pop("FAKE_DRIVER_SAFE_VAR", None)

    def test_path_is_available_to_child_without_explicit_allowlist(self):
        """PATH (and minimal env) must be provided so the child can run."""
        driver = _make_driver(
            "env",
            extra_argv=["--names", "PATH"],
            schema={"type": "object", "additionalProperties": True,
                    "properties": {"env": {"type": "object", "additionalProperties": True},
                                   "pid": {"type": "integer"}}},
        )
        req = _make_request("env")
        artifact = driver.invoke(req)
        self.assertIsNotNone(artifact.payload["env"]["PATH"])


class CwdValidationTests(unittest.TestCase):
    def test_nonexistent_cwd_raises_before_spawn(self):
        driver = _make_driver("echo")
        req = AgentRequest(
            request_id="req-1",
            role="proposer",
            phase="p",
            prompt="x",
            cwd="/nonexistent/path/that/cannot/exist/abc123",
        )
        with self.assertRaises((DriverError, ValueError)):
            driver.invoke(req)

    def test_valid_cwd_is_set_in_child(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            driver = _make_driver(
                "cwd",
                schema={"type": "object", "additionalProperties": True,
                        "properties": {"cwd": {"type": "string"}, "pid": {"type": "integer"}}},
            )
            req = AgentRequest(
                request_id="req-1",
                role="proposer",
                phase="p",
                prompt="x",
                cwd=tmp,
                json_schema={"type": "object", "additionalProperties": True,
                             "properties": {"cwd": {"type": "string"}, "pid": {"type": "integer"}}},
            )
            artifact = driver.invoke(req)
            # Resolve both to handle symlinks (macOS /var -> /private/var)
            self.assertEqual(Path(tmp).resolve(), Path(artifact.payload["cwd"]).resolve())


class ArgvSafetyTests(unittest.TestCase):
    def test_argv_must_be_list_not_string(self):
        with self.assertRaises((TypeError, ValueError)):
            SubprocessDriver(
                argv="python fake_driver.py echo",
                driver_id="fake",
                driver_version="1.0",
            )

    def test_argv_must_not_be_empty(self):
        with self.assertRaises((TypeError, ValueError)):
            SubprocessDriver(argv=[], driver_id="fake", driver_version="1.0")


if __name__ == "__main__":
    unittest.main()

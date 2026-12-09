import os as _os
import sys

sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))

import unittest

from agent_journey.drivers import (
    AgentArtifact,
    AgentDriver,
    AgentRequest,
    DriverCapabilities,
    DriverError,
    DriverRegistry,
    PROTOCOL_VERSION,
    SubprocessDriver,
    validate_instance,
)
from agent_journey.drivers.schema import SchemaError


class ProtocolSurfaceTests(unittest.TestCase):
    def test_protocol_version_is_pinned_to_v1(self):
        self.assertEqual("v1", PROTOCOL_VERSION)

    def test_public_api_is_exported_from_package_root(self):
        import agent_journey

        for name in (
            "AgentArtifact",
            "AgentRequest",
            "DriverCapabilities",
            "DriverError",
            "SubprocessDriver",
            "PROTOCOL_VERSION",
        ):
            self.assertTrue(hasattr(agent_journey, name), name)

    def test_driver_capabilities_declares_minimum_fields(self):
        caps = DriverCapabilities(
            driver_id="fake",
            driver_version="1.2.3",
            structured_output=True,
            fresh_context=True,
            native_subagents=False,
        )
        self.assertEqual("v1", caps.protocol_version)
        self.assertEqual("fake", caps.driver_id)
        self.assertEqual("1.2.3", caps.driver_version)
        self.assertTrue(caps.structured_output)
        self.assertTrue(caps.fresh_context)
        self.assertFalse(caps.native_subagents)
        # capabilities must be immutable value objects
        with self.assertRaises(Exception):
            caps.driver_id = "other"  # type: ignore[misc]

    def test_capabilities_serialize_without_credentials(self):
        caps = DriverCapabilities(driver_id="fake", driver_version="1.0")
        data = caps.as_dict()
        self.assertEqual("v1", data["protocol_version"])
        self.assertEqual({"driver_id", "driver_version", "protocol_version",
                          "structured_output", "fresh_context", "native_subagents"},
                         set(data))

    def test_capabilities_reject_blank_driver_id(self):
        with self.assertRaises(ValueError):
            DriverCapabilities(driver_id="  ", driver_version="1.0")

    def test_agent_request_requires_identity_and_prompt(self):
        request = AgentRequest(
            request_id="req-1",
            role="proposer",
            phase="proposal",
            prompt="do the thing",
        )
        self.assertEqual("req-1", request.request_id)
        self.assertEqual("proposer", request.role)
        self.assertEqual("proposal", request.phase)
        self.assertEqual("do the thing", request.prompt)
        self.assertIsNone(request.json_schema)
        self.assertIsNone(request.cwd)
        self.assertIsNone(request.timeout_seconds)

    def test_agent_request_rejects_blank_fields(self):
        with self.assertRaises(ValueError):
            AgentRequest(request_id="", role="r", phase="p", prompt="x")
        with self.assertRaises(ValueError):
            AgentRequest(request_id="i", role="", phase="p", prompt="x")
        with self.assertRaises(ValueError):
            AgentRequest(request_id="i", role="r", phase="  ", prompt="x")

    def test_agent_request_rejects_non_positive_timeout(self):
        with self.assertRaises(ValueError):
            AgentRequest(request_id="i", role="r", phase="p", prompt="x", timeout_seconds=0)


class ArtifactInvariantTests(unittest.TestCase):
    def make(self, **overrides):
        kwargs = dict(
            request_id="req-1",
            role="proposer",
            phase="proposal",
            payload={"answer": "yes"},
            driver={"driver_id": "fake", "driver_version": "1.0", "protocol_version": "v1"},
        )
        kwargs.update(overrides)
        return AgentArtifact(**kwargs)

    def test_valid_artifact_round_trips_to_dict(self):
        artifact = self.make()
        data = artifact.as_dict()
        self.assertEqual("req-1", data["request_id"])
        self.assertEqual("proposer", data["role"])
        self.assertEqual("proposal", data["phase"])
        self.assertEqual({"answer": "yes"}, data["payload"])
        self.assertEqual("v1", data["driver"]["protocol_version"])
        self.assertNotIn("raw_output", data)

    def test_artifact_payload_must_be_a_dict(self):
        with self.assertRaises(ValueError):
            self.make(payload=["not", "a", "dict"])

    def test_artifact_requires_driver_identity_block(self):
        with self.assertRaises(ValueError):
            self.make(driver={"driver_version": "1.0"})

    def test_raw_output_containing_credential_is_rejected(self):
        canary = "credential-canary-abcdef123"
        with unittest.mock.patch.dict(_os.environ, {"JOURNEY_TEST_API_TOKEN": canary}):
            with self.assertRaisesRegex(DriverError, "credential"):
                self.make(raw_output=f"debug token={canary}")

    def test_boolean_sensitive_env_value_is_not_treated_as_credential(self):
        with unittest.mock.patch.dict(
            _os.environ, {"HERMES_REDACT_SECRETS": "true"}
        ):
            artifact = self.make(raw_output='{"enabled": true}')
        self.assertEqual('{"enabled": true}', artifact.raw_output)

    def test_short_sensitive_env_value_is_not_treated_as_credential(self):
        with unittest.mock.patch.dict(_os.environ, {"FEATURE_TOKEN": "abc"}):
            artifact = self.make(raw_output='{"answer": "abc"}')
        self.assertEqual('{"answer": "abc"}', artifact.raw_output)

    def test_raw_output_without_credential_is_kept(self):
        artifact = self.make(raw_output='{"payload": {"answer": "yes"}}')
        self.assertEqual('{"payload": {"answer": "yes"}}', artifact.as_dict()["raw_output"])


from unittest import mock  # noqa: E402  (used above via unittest.mock alias)


class JsonSchemaSubsetTests(unittest.TestCase):
    def test_object_required_and_types(self):
        schema = {
            "type": "object",
            "required": ["verdict", "score"],
            "additionalProperties": False,
            "properties": {
                "verdict": {"type": "string", "enum": ["accept", "reject"]},
                "score": {"type": "integer"},
            },
        }
        validate_instance({"verdict": "accept", "score": 3}, schema)
        with self.assertRaises(SchemaError):
            validate_instance({"verdict": "accept"}, schema)  # missing required
        with self.assertRaises(SchemaError):
            validate_instance({"verdict": "maybe", "score": 3}, schema)  # enum
        with self.assertRaises(SchemaError):
            validate_instance({"verdict": "accept", "score": "3"}, schema)  # type
        with self.assertRaises(SchemaError):
            validate_instance({"verdict": "accept", "score": 3, "x": 1}, schema)  # extra

    def test_object_without_explicit_additional_properties_is_strict(self):
        schema = {
            "type": "object",
            "properties": {"a": {"type": "string"}},
        }
        validate_instance({"a": "ok"}, schema)
        with self.assertRaises(SchemaError):
            validate_instance({"a": "ok", "b": "no"}, schema)

    def test_additional_properties_true_allows_extras(self):
        schema = {
            "type": "object",
            "additionalProperties": True,
            "properties": {"a": {"type": "string"}},
        }
        validate_instance({"a": "ok", "b": 1}, schema)

    def test_array_items_enum_and_const(self):
        schema = {
            "type": "array",
            "items": {"type": "string", "enum": ["a", "b"]},
        }
        validate_instance(["a", "b"], schema)
        with self.assertRaises(SchemaError):
            validate_instance(["a", "c"], schema)

        const_schema = {"type": "object", "properties": {"kind": {"const": "assessment"}},
                        "required": ["kind"]}
        validate_instance({"kind": "assessment"}, const_schema)
        with self.assertRaises(SchemaError):
            validate_instance({"kind": "other"}, const_schema)

    def test_nested_objects_are_validated(self):
        schema = {
            "type": "object",
            "required": ["outer"],
            "properties": {
                "outer": {
                    "type": "object",
                    "required": ["inner"],
                    "properties": {"inner": {"type": "boolean"}},
                }
            },
        }
        validate_instance({"outer": {"inner": True}}, schema)
        with self.assertRaises(SchemaError):
            validate_instance({"outer": {"inner": "true"}}, schema)
        with self.assertRaises(SchemaError):
            validate_instance({"outer": {}}, schema)

    def test_number_and_null_and_boolean_types(self):
        validate_instance(1.5, {"type": "number"})
        validate_instance(None, {"type": "null"})
        validate_instance(False, {"type": "boolean"})
        with self.assertRaises(SchemaError):
            validate_instance(True, {"type": "integer"})
        with self.assertRaises(SchemaError):
            validate_instance("1", {"type": "number"})


class RegistryTests(unittest.TestCase):
    def test_registry_create_and_unknown_driver(self):
        registry = DriverRegistry()
        registry.register("fake", lambda: "driver-instance")
        self.assertEqual("driver-instance", registry.create("fake"))
        self.assertEqual(["fake"], registry.names())
        with self.assertRaises(DriverError):
            registry.create("missing")

    def test_registry_rejects_duplicate_and_blank_names(self):
        registry = DriverRegistry()
        registry.register("fake", lambda: "one")
        with self.assertRaises(ValueError):
            registry.register("fake", lambda: "two")
        with self.assertRaises(ValueError):
            registry.register("  ", lambda: "two")

    def test_registry_reports_capabilities_without_building_driver(self):
        caps = DriverCapabilities(driver_id="fake", driver_version="1.0")
        registry = DriverRegistry()
        registry.register("fake", lambda: _FakeDriver(caps))
        self.assertEqual(caps, registry.capabilities("fake"))
        with self.assertRaises(DriverError):
            registry.capabilities("missing")


class _FakeDriver:
    def __init__(self, caps):
        self._caps = caps

    def probe(self):
        return self._caps

    def invoke(self, request):
        raise AssertionError("not used")


class DriverProtocolRuntimeCheckTests(unittest.TestCase):
    def test_fake_driver_satisfies_protocol(self):
        driver = _FakeDriver(DriverCapabilities(driver_id="fake", driver_version="1.0"))
        self.assertIsInstance(driver, AgentDriver)

    def test_object_without_probe_does_not_satisfy_protocol(self):
        class Broken:
            def invoke(self, request):
                return None

        self.assertNotIsInstance(Broken(), AgentDriver)


if __name__ == "__main__":
    unittest.main()

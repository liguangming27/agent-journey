"""Tests for the stdlib JSON-schema validator's composite keywords."""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from agent_journey.drivers.schema import SchemaError, validate_instance


class AnyOfTests(unittest.TestCase):
    def setUp(self):
        self.schema = {
            "type": "object",
            "required": ["value"],
            "properties": {
                "value": {
                    "anyOf": [
                        {"type": "array", "items": {"type": "string"}},
                        {"type": "integer"},
                    ]
                }
            },
        }

    def test_accepts_first_branch(self):
        validate_instance({"value": ["x"]}, self.schema)

    def test_accepts_second_branch(self):
        validate_instance({"value": 3}, self.schema)

    def test_rejects_value_matching_no_branch(self):
        with self.assertRaises(SchemaError):
            validate_instance({"value": {"nope": 1}}, self.schema)

    def test_rejects_bad_nested_item(self):
        with self.assertRaises(SchemaError):
            validate_instance({"value": [1]}, self.schema)

    def test_missing_required_still_enforced(self):
        with self.assertRaises(SchemaError):
            validate_instance({}, self.schema)


class EnumRequiredNestedTests(unittest.TestCase):
    def setUp(self):
        self.schema = {
            "type": "object",
            "required": ["items"],
            "properties": {
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["kind", "reason"],
                        "properties": {
                            "kind": {"type": "string", "enum": ["a", "b"]},
                            "reason": {"type": "string"},
                        },
                        "additionalProperties": True,
                    },
                }
            },
        }

    def test_valid_nested_passes(self):
        validate_instance({"items": [{"kind": "a", "reason": "r"}]}, self.schema)

    def test_bad_enum_fails(self):
        with self.assertRaises(SchemaError):
            validate_instance({"items": [{"kind": "c", "reason": "r"}]}, self.schema)

    def test_missing_nested_required_fails(self):
        with self.assertRaises(SchemaError):
            validate_instance({"items": [{"kind": "a"}]}, self.schema)


class SizeConstraintTests(unittest.TestCase):
    def test_min_length_rejects_empty_string(self):
        with self.assertRaises(SchemaError):
            validate_instance("", {"type": "string", "minLength": 1})

    def test_min_items_rejects_short_array(self):
        with self.assertRaises(SchemaError):
            validate_instance([], {"type": "array", "minItems": 1})

    def test_max_items_rejects_long_array(self):
        with self.assertRaises(SchemaError):
            validate_instance([1, 2], {"type": "array", "maxItems": 1})


if __name__ == "__main__":
    unittest.main()

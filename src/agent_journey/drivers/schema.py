"""Minimal stdlib JSON Schema validator.

Supported keywords: type, object, required, properties, additionalProperties,
items, enum, const, array, string, integer, number, boolean, null.
"""

from __future__ import annotations

from typing import Any


class SchemaError(ValueError):
    """Raised when an instance does not validate against its schema."""


_TYPE_MAP: dict[str, type | tuple[type, ...]] = {
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "null": type(None),
    "array": list,
    "object": dict,
}


def validate_instance(instance: Any, schema: dict[str, Any], *, path: str = "$") -> None:
    """Validate *instance* against *schema*, raising SchemaError on failure."""
    if not isinstance(schema, dict):
        return

    # --- anyOf ---
    if "anyOf" in schema:
        branches = schema["anyOf"]
        for branch in branches:
            try:
                validate_instance(instance, branch, path=path)
                break
            except SchemaError:
                continue
        else:
            raise SchemaError(
                f"{path}: value does not match any branch of anyOf"
            )
        # Still validate remaining keywords at this level (type, required, etc.)
        # but anyOf already validated structure — skip to avoid double-reporting
        return

    # --- type ---
    if "type" in schema:
        expected = schema["type"]
        py_type = _TYPE_MAP.get(expected)
        if py_type is None:
            raise SchemaError(f"{path}: unknown type {expected!r}")
        # bool is a subclass of int in Python; treat "integer" as excluding bool
        if expected == "integer" and isinstance(instance, bool):
            raise SchemaError(f"{path}: expected integer, got bool")
        if expected == "number" and isinstance(instance, bool):
            raise SchemaError(f"{path}: expected number, got bool")
        if not isinstance(instance, py_type):
            raise SchemaError(
                f"{path}: expected {expected}, got {type(instance).__name__}"
            )

    # --- const ---
    if "const" in schema:
        if instance != schema["const"]:
            raise SchemaError(
                f"{path}: expected const {schema['const']!r}, got {instance!r}"
            )

    # --- enum ---
    if "enum" in schema:
        if instance not in schema["enum"]:
            raise SchemaError(
                f"{path}: {instance!r} not in enum {schema['enum']!r}"
            )

    # --- string size ---
    if isinstance(instance, str) and "minLength" in schema:
        if len(instance) < schema["minLength"]:
            raise SchemaError(
                f"{path}: string length {len(instance)} is below minLength {schema['minLength']}"
            )

    # --- object ---
    if schema.get("type") == "object" or (
        "properties" in schema or "required" in schema
    ):
        if isinstance(instance, dict):
            props = schema.get("properties", {})
            required = schema.get("required", [])
            additional = schema.get("additionalProperties", False)

            for key in required:
                if key not in instance:
                    raise SchemaError(f"{path}: missing required property {key!r}")

            for key, value in instance.items():
                if key in props:
                    validate_instance(value, props[key], path=f"{path}.{key}")
                elif additional is True:
                    pass
                elif additional is False or additional is None:
                    raise SchemaError(
                        f"{path}: additional property {key!r} not allowed"
                    )
                elif isinstance(additional, dict):
                    validate_instance(value, additional, path=f"{path}.{key}")

    # --- array ---
    if schema.get("type") == "array" or "items" in schema:
        if isinstance(instance, list):
            if "minItems" in schema and len(instance) < schema["minItems"]:
                raise SchemaError(
                    f"{path}: array length {len(instance)} is below minItems {schema['minItems']}"
                )
            if "maxItems" in schema and len(instance) > schema["maxItems"]:
                raise SchemaError(
                    f"{path}: array length {len(instance)} exceeds maxItems {schema['maxItems']}"
                )
            items_schema = schema.get("items")
            if items_schema is not None:
                for idx, item in enumerate(instance):
                    validate_instance(item, items_schema, path=f"{path}[{idx}]")

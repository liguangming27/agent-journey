"""Protocol types for the versioned AgentDriver interface (v1).

Design invariants
-----------------
* Protocol version is ``v1``.  Future incompatible changes bump the version
  string; v0 semantics (one process per request, no long-running daemon) are
  preserved throughout v1.
* ``DriverCapabilities``, ``AgentRequest`` and ``AgentArtifact`` are immutable
  value objects (frozen dataclasses).
* Credentials must never appear in ``AgentArtifact.raw_output``.  The
  constructor scans the environment for known secret variable names and raises
  ``DriverError`` if any value appears verbatim in the raw output string.
* ``AgentDriver`` is a structural protocol (``runtime_checkable``).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

PROTOCOL_VERSION: str = "v1"

# Environment variable name patterns that are considered sensitive.
# Any variable whose name matches one of these patterns is treated as a
# credential and must never be forwarded to child processes or embedded in
# raw output.
_SENSITIVE_ENV_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"(?i)(api[_-]?key|token|secret|password|passwd|credential)"),
]


def _is_sensitive_name(name: str) -> bool:
    return any(p.search(name) for p in _SENSITIVE_ENV_PATTERNS)


def _collect_live_secrets() -> list[str]:
    """Return plausible credential values from sensitive environment names.

    Boolean flags and very short placeholders are too common in model output to
    scan verbatim (for example ``true`` in JSON) and cause false positives.
    Credential-like values remain fail-closed.
    """
    non_secrets = {"true", "false", "yes", "no", "on", "off", "none", "null"}
    return [
        value
        for key, value in os.environ.items()
        if _is_sensitive_name(key)
        and len(value) >= 8
        and value.strip().lower() not in non_secrets
    ]


class DriverError(Exception):
    """Raised for recoverable driver failures (bad exit, parse error, …)."""


@dataclass(frozen=True)
class DriverCapabilities:
    """Immutable capability advertisement returned by :py:meth:`AgentDriver.probe`.

    Fields
    ------
    driver_id:
        Machine-readable identifier for the driver (e.g. ``"hermes"``).
    driver_version:
        Semantic version string for the driver implementation.
    protocol_version:
        Always ``"v1"`` for this release.
    structured_output:
        ``True`` when the driver can produce schema-validated JSON output.
    fresh_context:
        ``True`` when each invocation runs in a fresh context (no session
        carry-over).
    native_subagents:
        ``True`` when the underlying platform spawns its own subagents
        (e.g. Claude Code parallel tool calls).
    """

    driver_id: str
    driver_version: str
    protocol_version: str = field(default=PROTOCOL_VERSION, init=True)
    structured_output: bool = False
    fresh_context: bool = True
    native_subagents: bool = False

    def __post_init__(self) -> None:
        if not self.driver_id or not self.driver_id.strip():
            raise ValueError("driver_id must be a non-empty string")
        if not self.driver_version or not self.driver_version.strip():
            raise ValueError("driver_version must be a non-empty string")
        # Freeze protocol_version to v1 regardless of what was passed.
        object.__setattr__(self, "protocol_version", PROTOCOL_VERSION)

    def as_dict(self) -> dict[str, Any]:
        return {
            "driver_id": self.driver_id,
            "driver_version": self.driver_version,
            "protocol_version": self.protocol_version,
            "structured_output": self.structured_output,
            "fresh_context": self.fresh_context,
            "native_subagents": self.native_subagents,
        }


@dataclass(frozen=True)
class AgentRequest:
    """An immutable invocation request handed to a driver.

    The ``request_id``, ``role`` and ``phase`` fields are set by the
    orchestrator and must survive the round-trip unchanged.  Drivers must not
    allow model output to override them (see ``AgentArtifact``).

    Fields
    ------
    request_id:
        Globally unique identifier for this request.
    role:
        Semantic role of the agent being invoked (e.g. ``"proposer"``).
    phase:
        Protocol phase (e.g. ``"proposal"``, ``"challenge"``).
    prompt:
        The prompt text delivered to the agent.
    json_schema:
        Optional JSON Schema dict the response payload must satisfy.
    cwd:
        Optional working directory for the subprocess.  Must exist.
    timeout_seconds:
        Optional per-request timeout.  Must be a positive number.
    """

    request_id: str
    role: str
    phase: str
    prompt: str
    json_schema: dict[str, Any] | None = None
    cwd: str | None = None
    timeout_seconds: float | None = None

    def __post_init__(self) -> None:
        for fname, val in (
            ("request_id", self.request_id),
            ("role", self.role),
            ("phase", self.phase),
        ):
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"{fname} must be a non-empty string")
        if self.timeout_seconds is not None and self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be a positive number")


@dataclass(frozen=True)
class AgentArtifact:
    """Immutable result returned by a driver after a successful invocation.

    Credential boundary
    -------------------
    ``raw_output`` is optional.  When provided it must not contain any value
    that matches a live secret in the calling process's environment.  If a
    match is found the constructor raises ``DriverError`` rather than storing
    the tainted output.

    The ``request_id``, ``role`` and ``phase`` fields are always taken from the
    originating ``AgentRequest``, never from the model's response payload.
    """

    request_id: str
    role: str
    phase: str
    payload: dict[str, Any]
    driver: dict[str, Any]
    raw_output: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.payload, dict):
            raise ValueError("payload must be a dict")
        if not isinstance(self.driver, dict) or "driver_id" not in self.driver:
            raise ValueError("driver must be a dict containing at least driver_id")
        if self.raw_output is not None:
            self._check_no_credentials(self.raw_output)

    @staticmethod
    def _check_no_credentials(text: str) -> None:
        for secret in _collect_live_secrets():
            if secret in text:
                raise DriverError(
                    "raw_output contains a credential value; refusing to store"
                )

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "request_id": self.request_id,
            "role": self.role,
            "phase": self.phase,
            "payload": self.payload,
            "driver": self.driver,
        }
        if self.raw_output is not None:
            result["raw_output"] = self.raw_output
        return result


@runtime_checkable
class AgentDriver(Protocol):
    """Structural protocol every driver must satisfy.

    ``probe()`` must be side-effect-free (no subprocess, no network).
    ``invoke(request)`` must spawn a fresh process for every call (v1
    semantics: one process per request).
    """

    def probe(self) -> DriverCapabilities:  # pragma: no cover
        ...

    def invoke(self, request: AgentRequest) -> AgentArtifact:  # pragma: no cover
        ...

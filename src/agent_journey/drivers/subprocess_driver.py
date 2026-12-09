"""SubprocessDriver: generic one-process-per-request driver base.

Design constraints (v1)
-----------------------
* ``argv`` must be a non-empty list; shell=False always.
* Every ``invoke`` call spawns a fresh subprocess (guaranteed fresh context).
* The prompt is delivered via stdin; it is never written to a scratch file
  and never shell-interpolated.
* Timeout converts to ``TransitionError`` and the child is killed.
* Non-zero exit converts to ``DriverError`` with the stderr excerpt.
* Only the first line of stdout that is valid JSON is accepted; preceding
  non-JSON lines (e.g. banner output) cause ``DriverError``.
* The ``request_id``, ``role`` and ``phase`` from the originating request are
  the sole authoritative identity, stamped onto the returned ``AgentArtifact``.
  A payload that smuggles any of these reserved keys is rejected fail-closed
  so forged identity cannot mislead a downstream consumer.
* The child environment is constructed from an explicit allowlist plus a
  minimal set of POSIX runtime variables (PATH, HOME, TMPDIR).  Sensitive
  variables (matching credential name patterns) are never forwarded even if
  listed in the allowlist.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from ..core import TransitionError
from .schema import validate_instance
from .types import (
    PROTOCOL_VERSION,
    AgentArtifact,
    AgentRequest,
    DriverCapabilities,
    DriverError,
    _SENSITIVE_ENV_PATTERNS,
)

# Minimal environment keys always forwarded so the subprocess can run.
_RUNTIME_ENV_KEYS = ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL")

# Identity keys owned exclusively by the orchestrator.  A driver payload must
# never carry them — see ``_reject_reserved_identity``.
_RESERVED_IDENTITY_KEYS = ("request_id", "role", "phase")


def _reject_reserved_identity(payload: dict[str, Any]) -> None:
    """Fail closed when a payload smuggles orchestrator-owned identity keys.

    The artifact top level is the single authoritative source of
    ``request_id``/``role``/``phase``.  If a driver's payload also carries one
    of these keys it could mislead a downstream consumer that trusts the
    payload, so we refuse the artifact rather than silently dropping the key.
    """
    present = [k for k in _RESERVED_IDENTITY_KEYS if k in payload]
    if present:
        raise DriverError(
            "driver payload contains reserved identity field(s) "
            f"{present}; identity is authoritative only at the artifact top "
            "level (refusing fail-closed)"
        )


def _build_child_env(allowlist: list[str]) -> dict[str, str]:
    """Return a sanitised environment dict for the child process."""
    env: dict[str, str] = {}
    # Always include minimal runtime variables.
    for key in _RUNTIME_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    # Then apply the explicit allowlist, skipping sensitive names.
    for key in allowlist:
        if any(p.search(key) for p in _SENSITIVE_ENV_PATTERNS):
            continue
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    return env


def _first_json_line(text: str) -> dict[str, Any]:
    """Return the parsed object from *text* if the entire text is one JSON object.

    Raises ``DriverError`` when:
    - there is any non-whitespace content before or after the JSON object, or
    - the text is not valid JSON.
    """
    stripped = text.strip()
    if not stripped:
        raise DriverError("driver produced empty output")
    try:
        obj = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise DriverError(f"driver output is not valid JSON: {exc}") from exc
    if not isinstance(obj, dict):
        raise DriverError("driver output must be a JSON object")
    # Ensure there is no leading garbage by checking the original stripped text
    # starts immediately with '{'.
    if not stripped.startswith("{"):
        raise DriverError("driver output has content before the JSON object")
    return obj


class SubprocessDriver:
    """Generic driver that invokes an external CLI via a fresh subprocess each call.

    Parameters
    ----------
    argv:
        Command and arguments as a list (no shell expansion).
    driver_id:
        Machine-readable driver identifier stored in capabilities.
    driver_version:
        Version string stored in capabilities.
    env_allowlist:
        Additional environment variable names to forward to the child.
        Sensitive names (credential patterns) are silently dropped.
    default_schema:
        JSON Schema dict applied to every invocation unless the request
        supplies its own ``json_schema``.
    default_timeout:
        Default timeout in seconds used when the request does not specify one.
    """

    def __init__(
        self,
        argv: list[str],
        driver_id: str,
        driver_version: str,
        env_allowlist: list[str] | None = None,
        default_schema: dict[str, Any] | None = None,
        default_timeout: float | None = None,
    ) -> None:
        if not isinstance(argv, list):
            raise TypeError("argv must be a list, not a string or other type")
        if not argv:
            raise ValueError("argv must not be empty")
        self._argv = argv
        self._driver_id = driver_id
        self._driver_version = driver_version
        self._env_allowlist: list[str] = list(env_allowlist or [])
        self._default_schema = default_schema
        self._default_timeout = default_timeout

    # ------------------------------------------------------------------
    # AgentDriver protocol
    # ------------------------------------------------------------------

    def probe(self) -> DriverCapabilities:
        schema = self._default_schema
        return DriverCapabilities(
            driver_id=self._driver_id,
            driver_version=self._driver_version,
            structured_output=schema is not None,
            fresh_context=True,
            native_subagents=False,
        )

    def invoke(self, request: AgentRequest) -> AgentArtifact:
        # Validate cwd before spawning.
        cwd: str | None = request.cwd
        if cwd is not None and not Path(cwd).is_dir():
            raise DriverError(f"cwd does not exist or is not a directory: {cwd!r}")

        schema = request.json_schema if request.json_schema is not None else self._default_schema
        timeout = (
            request.timeout_seconds
            if request.timeout_seconds is not None
            else self._default_timeout
        )

        env = _build_child_env(self._env_allowlist)
        prompt = request.prompt

        # Build argv; subclasses may override extract_result to handle
        # platform-specific output conventions.  The prompt is delivered over
        # stdin only — never written to a scratch file and never interpolated
        # into the command line.
        argv = list(self._argv)

        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=env,
            shell=False,
        )
        try:
            stdout_bytes, stderr_bytes = proc.communicate(
                input=prompt.encode("utf-8"),
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise TransitionError(
                f"driver timed out after {timeout}s"
            )

        if proc.returncode != 0:
            stderr_text = stderr_bytes.decode("utf-8", errors="replace")[:500]
            raise DriverError(
                f"driver exited with code {proc.returncode}; stderr: {stderr_text}"
            )

        stdout_text = stdout_bytes.decode("utf-8", errors="replace")
        raw = stdout_text

        obj = _first_json_line(stdout_text)
        payload = self.extract_result(obj)

        # Identity is authoritative only at the artifact top level.  A payload
        # that smuggles reserved identity keys (request_id/role/phase) could
        # mislead a downstream consumer that reads them, so fail closed rather
        # than silently stripping — silent stripping would hide a buggy or
        # hostile adapter.
        _reject_reserved_identity(payload)

        if schema is not None:
            validate_instance(payload, schema)

        driver_meta = {
            "driver_id": self._driver_id,
            "driver_version": self._driver_version,
            "protocol_version": PROTOCOL_VERSION,
        }

        return AgentArtifact(
            request_id=request.request_id,
            role=request.role,
            phase=request.phase,
            payload=payload,
            driver=driver_meta,
            raw_output=raw,
        )

    # ------------------------------------------------------------------
    # Extension point
    # ------------------------------------------------------------------

    def extract_result(self, obj: dict[str, Any]) -> dict[str, Any]:
        """Extract the payload dict from the parsed top-level JSON object.

        The default implementation expects the structure::

            {"payload": {...}}

        Platform subclasses may override this to unwrap platform-specific
        envelopes (e.g. JSONL final messages, nested result keys).
        """
        if "payload" not in obj:
            raise DriverError("driver response missing 'payload' key")
        payload = obj["payload"]
        if not isinstance(payload, dict):
            raise DriverError("driver response 'payload' must be a JSON object")
        return payload

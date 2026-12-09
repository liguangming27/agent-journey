"""Claude Code platform adapter driver.

Invokes `claude -p --output-format json --json-schema <schema-json>
--no-session-persistence --permission-mode dontAsk --tools ''`
with the prompt delivered on stdin.

Output contract: a single JSON object on stdout:
  {
    "type": "result",
    "subtype": "success",
    "is_error": false,
    "result": "...",
    "structured_output": { <validated payload> },
    ...
  }

The driver extracts ``structured_output`` as the payload.
If ``is_error`` is true the driver raises DriverError.

probe() is side-effect-free: uses shutil.which + package version only.
"""
from __future__ import annotations

import json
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
)
from ._helpers import (
    DRIVER_PACKAGE_VERSION,
    build_child_env,
    executable_found,
    reject_reserved_identity,
)

_DEFAULT_EXECUTABLE = "/opt/homebrew/bin/claude"


class ClaudeDriver:
    """AgentDriver for the Claude Code CLI.

    Parameters
    ----------
    executable:
        Path or name of the claude binary (default: ``/opt/homebrew/bin/claude``).
    extra_argv:
        Additional argv inserted right after the executable (for test injection).
    default_schema:
        JSON Schema applied per-invocation if the request provides none.
    default_timeout:
        Default timeout in seconds.
    _env_extra:
        Extra environment variables for test mode injection only.
    """

    def __init__(
        self,
        executable: str = _DEFAULT_EXECUTABLE,
        extra_argv: list[str] | None = None,
        default_schema: dict[str, Any] | None = None,
        default_timeout: float | None = None,
        _env_extra: dict[str, str] | None = None,
    ) -> None:
        self._executable = executable
        self._extra_argv: list[str] = list(extra_argv or [])
        self._default_schema = default_schema
        self._default_timeout = default_timeout
        self._env_extra: dict[str, str] = dict(_env_extra or {})

    # ------------------------------------------------------------------
    # AgentDriver protocol
    # ------------------------------------------------------------------

    def probe(self) -> DriverCapabilities:
        """Side-effect-free capability advertisement."""
        return DriverCapabilities(
            driver_id="claude",
            driver_version=DRIVER_PACKAGE_VERSION,
            structured_output=True,
            fresh_context=True,
            native_subagents=True,
        )

    def invoke(self, request: AgentRequest) -> AgentArtifact:
        if not executable_found(self._executable):
            raise DriverError(
                f"claude executable not found: {self._executable!r}; "
                "install Claude Code CLI to use this driver"
            )

        cwd: str | None = request.cwd
        if cwd is not None and not Path(cwd).is_dir():
            raise DriverError(f"cwd does not exist or is not a directory: {cwd!r}")

        schema = request.json_schema if request.json_schema is not None else self._default_schema
        timeout = (
            request.timeout_seconds
            if request.timeout_seconds is not None
            else self._default_timeout
        )

        env = build_child_env(extra=self._env_extra)

        # Build argv.  In test mode, extra_argv points at a fake script so the
        # real claude subcommands must be skipped.
        if self._extra_argv:
            # Test mode: executable is python, extra_argv is the fake script.
            argv: list[str] = [self._executable, *self._extra_argv]
        else:
            argv = [
                self._executable,
                "-p",
                "--output-format", "json",
                "--no-session-persistence",
                "--permission-mode", "dontAsk",
                "--tools", "",
            ]
            if schema is not None:
                argv += ["--json-schema", json.dumps(schema, separators=(",", ":"))]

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
                input=request.prompt.encode("utf-8"),
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise TransitionError(f"claude driver timed out after {timeout}s")

        if proc.returncode != 0:
            stderr_text = stderr_bytes.decode("utf-8", errors="replace")[:500]
            raise DriverError(
                f"claude exited with code {proc.returncode}; stderr: {stderr_text}"
            )

        stdout_text = stdout_bytes.decode("utf-8", errors="replace")
        payload = self._parse_result(stdout_text)

        reject_reserved_identity(payload)

        if schema is not None:
            validate_instance(payload, schema)

        driver_meta = {
            "driver_id": "claude",
            "driver_version": DRIVER_PACKAGE_VERSION,
            "protocol_version": PROTOCOL_VERSION,
        }

        return AgentArtifact(
            request_id=request.request_id,
            role=request.role,
            phase=request.phase,
            payload=payload,
            driver=driver_meta,
            raw_output=stdout_text,
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_result(output: str) -> dict[str, Any]:
        """Parse the single-JSON-object envelope from `claude -p --output-format json`.

        Expected shape::

            {
                "type": "result",
                "subtype": "success",
                "is_error": false,
                "result": "...",
                "structured_output": { ... },
                ...
            }

        Returns the ``structured_output`` dict as the payload.
        Raises DriverError for any deviation.
        """
        stripped = output.strip()
        if not stripped:
            raise DriverError("claude produced empty output")

        try:
            envelope = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise DriverError(f"claude output is not valid JSON: {exc}") from exc

        if not isinstance(envelope, dict):
            raise DriverError("claude output must be a JSON object")

        if envelope.get("is_error"):
            result_text = envelope.get("result", "")
            raise DriverError(f"claude reported is_error=true; result: {result_text[:300]}")

        if "structured_output" not in envelope:
            raise DriverError(
                "claude result envelope missing 'structured_output' key; "
                "ensure --json-schema was passed and the model produced structured output"
            )

        payload = envelope["structured_output"]
        if not isinstance(payload, dict):
            raise DriverError("claude structured_output must be a JSON object")

        return payload

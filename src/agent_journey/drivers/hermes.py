"""Hermes platform adapter driver.

Invokes `hermes chat --query-file - --oneshot -Q --format stream-json
--source tool --max-turns N --ignore-rules` with the prompt on stdin.

Output contract (stream-json JSONL):
  {"type": "system", "subtype": "init", ...}
  {"type": "text", "text": "...", ...}   (zero or more)
  {"type": "result", "exit_code": 0, "text": "<full response>", ...}

The driver extracts ``result.text``, parses it as JSON, and uses that as the
payload.  Hermes has no native --json-schema flag, so the prompt must instruct
the model to output only JSON; local schema validation is applied afterward.

probe() is side-effect-free: uses shutil.which + package version only.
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
)
from ._helpers import (
    DRIVER_PACKAGE_VERSION,
    build_child_env,
    executable_found,
    reject_reserved_identity,
)

_DEFAULT_EXECUTABLE = "hermes"
_DEFAULT_MAX_TURNS = 3


class HermesDriver:
    """AgentDriver for the Hermes Agent CLI.

    Parameters
    ----------
    executable:
        Path or name of the hermes binary (default: ``hermes``, resolved from
        ``PATH``).
    extra_argv:
        Additional argv inserted right after the executable for testing
        (e.g. a fake script path).
    default_schema:
        JSON Schema applied to every invocation unless overridden per-request.
    default_timeout:
        Default timeout in seconds.
    max_turns:
        ``--max-turns`` value passed to hermes chat.
    _env_extra:
        Extra environment variables injected for test mode injection only.
        Not forwarded through the sensitive-name filter.
    """

    def __init__(
        self,
        executable: str = _DEFAULT_EXECUTABLE,
        extra_argv: list[str] | None = None,
        default_schema: dict[str, Any] | None = None,
        default_timeout: float | None = None,
        max_turns: int = _DEFAULT_MAX_TURNS,
        _env_extra: dict[str, str] | None = None,
    ) -> None:
        self._executable = executable
        self._extra_argv: list[str] = list(extra_argv or [])
        self._default_schema = default_schema
        self._default_timeout = default_timeout
        self._max_turns = max_turns
        self._env_extra: dict[str, str] = dict(_env_extra or {})

    # ------------------------------------------------------------------
    # AgentDriver protocol
    # ------------------------------------------------------------------

    def probe(self) -> DriverCapabilities:
        """Side-effect-free capability advertisement.

        Uses shutil.which to check availability; never spawns a subprocess.
        driver_version is the package version (not from --version, which would
        require a subprocess call).
        """
        found = executable_found(self._executable)
        return DriverCapabilities(
            driver_id="hermes",
            driver_version=DRIVER_PACKAGE_VERSION,
            structured_output=True,
            fresh_context=True,
            native_subagents=False,
        )

    def invoke(self, request: AgentRequest) -> AgentArtifact:
        if not executable_found(self._executable):
            raise DriverError(
                f"hermes executable not found: {self._executable!r}; "
                "install Hermes Agent to use this driver"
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

        # Build argv for `hermes chat --query-file - ...`
        # --ignore-rules: skip AGENTS.md/skills injection for a fresh/blind run
        # --source tool: marks session as programmatic (not in user session list)
        # prompt is delivered via stdin through --query-file -
        argv: list[str] = [
            self._executable,
            *self._extra_argv,
        ]
        # If extra_argv is set (test mode with fake script), skip the chat subcommand
        if not self._extra_argv:
            argv += [
                "chat",
                "--query-file", "-",
                "--oneshot",
                "-Q",
                "--format", "stream-json",
                "--source", "tool",
                "--max-turns", str(self._max_turns),
                "--ignore-rules",
            ]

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
            raise TransitionError(f"hermes driver timed out after {timeout}s")

        if proc.returncode != 0:
            stderr_text = stderr_bytes.decode("utf-8", errors="replace")[:500]
            raise DriverError(
                f"hermes exited with code {proc.returncode}; stderr: {stderr_text}"
            )

        stdout_text = stdout_bytes.decode("utf-8", errors="replace")
        payload = self._parse_stream_json(stdout_text)

        reject_reserved_identity(payload)

        if schema is not None:
            validate_instance(payload, schema)

        driver_meta = {
            "driver_id": "hermes",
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
    def _parse_stream_json(output: str) -> dict[str, Any]:
        """Parse Hermes stream-json JSONL and extract the payload from result.text.

        Hermes emits newline-delimited JSON events:
          {"type": "system", "subtype": "init", ...}
          {"type": "text", "text": "...", ...}
          {"type": "result", "exit_code": 0, "text": "<full response>", ...}

        Only the ``result`` event's ``text`` field is authoritative.
        Text events are discarded (they are streaming fragments).
        An error or missing result event raises DriverError.
        """
        result_event: dict[str, Any] | None = None
        error_event: dict[str, Any] | None = None

        for lineno, raw_line in enumerate(output.splitlines(), start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                raise DriverError(
                    f"hermes emitted invalid JSON on line {lineno}: {exc}"
                ) from exc
            if not isinstance(event, dict):
                continue
            etype = event.get("type")
            if etype == "result":
                result_event = event
            elif etype == "error":
                error_event = event

        if error_event:
            raise DriverError(
                f"hermes emitted error event: {error_event.get('message', error_event)}"
            )
        if result_event is None:
            raise DriverError(
                "hermes produced no 'result' event; check that --format stream-json is working"
            )

        exit_code = result_event.get("exit_code", 0)
        if exit_code != 0:
            raise DriverError(
                f"hermes result event reports exit_code={exit_code}; "
                f"text: {result_event.get('text', '')[:200]}"
            )

        text = result_event.get("text", "")
        if not text:
            raise DriverError("hermes result event has empty 'text' field")

        try:
            payload = json.loads(text.strip())
        except json.JSONDecodeError as exc:
            raise DriverError(
                f"hermes result.text is not valid JSON: {exc}; "
                f"text was: {text[:200]!r}"
            ) from exc

        if not isinstance(payload, dict):
            raise DriverError("hermes result.text must be a JSON object")

        return payload

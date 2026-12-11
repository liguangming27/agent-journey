"""Codex platform adapter driver.

Invokes `codex exec --ephemeral --json -C <cwd> -` with the prompt on stdin.

Output contract (JSONL):
  {"type": "turn.started"}
  {"type": "item.started", "item": {"type": "agent_message"}}
  {"type": "item.completed", "item": {"type": "agent_message", "text": "<json>"}}
  {"type": "turn.completed", "usage": {...}}

The driver:
- Requires exactly one ``item.completed`` event with ``item.type == "agent_message"``
- Requires a ``turn.completed`` event (no partial results)
- Rejects any ``error`` event
- Rejects two or more final agent messages (ambiguous)
- Parses ``item.text`` as JSON for the payload (schema-validated locally)

probe() is side-effect-free: uses shutil.which + package version only.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tomllib
from contextlib import contextmanager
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

_DEFAULT_EXECUTABLE = "codex"
_ENV_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _resolve_codex_auth_env() -> dict[str, str]:
    """Resolve only the active Codex provider's declared auth variable.

    Codex keeps provider endpoints in its own config. The journey driver reads
    only the provider's ``env_key`` name, then obtains that one value from the
    current process or, on macOS, the user's launchd environment. Values never
    enter argv, logs, or journey state.
    """
    config_path = Path.home() / ".codex" / "config.toml"
    try:
        config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}

    provider = config.get("model_provider")
    providers = config.get("model_providers")
    if not isinstance(provider, str) or not isinstance(providers, dict):
        return {}
    provider_config = providers.get(provider)
    if not isinstance(provider_config, dict):
        return {}
    env_key = provider_config.get("env_key")
    if not isinstance(env_key, str) or not _ENV_KEY_PATTERN.fullmatch(env_key):
        return {}

    value = os.environ.get(env_key, "")
    if not value and sys.platform == "darwin":
        try:
            result = subprocess.run(
                ["launchctl", "getenv", env_key],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return {}
        if result.returncode == 0:
            value = result.stdout.strip()
    return {env_key: value} if value else {}


@contextmanager
def _credential_scan_scope(auth_env: dict[str, str]):
    """Expose auth values only to the artifact credential scanner."""
    previous = {key: os.environ.get(key) for key in auth_env}
    os.environ.update(auth_env)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _redact_auth_values(text: str, auth_env: dict[str, str]) -> str:
    for value in auth_env.values():
        if value:
            text = text.replace(value, "[REDACTED]")
    return text


class CodexDriver:
    """AgentDriver for the OpenAI Codex CLI.

    Parameters
    ----------
    executable:
        Path or name of the codex binary (default: ``codex``).
    extra_argv:
        Additional argv inserted right after the executable for testing.
    default_schema:
        JSON Schema applied per-invocation if the request provides none.
    default_timeout:
        Default timeout in seconds.
    _env_extra:
        Extra env vars for test injection.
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
        return DriverCapabilities(
            driver_id="codex",
            driver_version=DRIVER_PACKAGE_VERSION,
            structured_output=True,
            fresh_context=True,
            native_subagents=True,
        )

    def invoke(self, request: AgentRequest) -> AgentArtifact:
        if not executable_found(self._executable):
            raise DriverError(
                f"codex executable not found: {self._executable!r}; "
                "install the OpenAI Codex CLI to use this driver"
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

        auth_env = _resolve_codex_auth_env()
        env = build_child_env(extra={**auth_env, **self._env_extra})

        if self._extra_argv:
            # Test mode: executable is python, extra_argv is the fake script.
            argv: list[str] = [self._executable, *self._extra_argv]
        else:
            argv = [
                self._executable,
                "exec",
                "--ephemeral",
                "--json",
                "--skip-git-repo-check",
                "-",
            ]
            if cwd:
                argv += ["-C", cwd]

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
            raise TransitionError(f"codex driver timed out after {timeout}s")

        if proc.returncode != 0:
            stderr_text = _redact_auth_values(
                stderr_bytes.decode("utf-8", errors="replace")[:500],
                auth_env,
            )
            raise DriverError(
                f"codex exited with code {proc.returncode}; stderr: {stderr_text}"
            )

        stdout_text = stdout_bytes.decode("utf-8", errors="replace")
        payload = self._parse_jsonl(stdout_text)

        reject_reserved_identity(payload)

        if schema is not None:
            validate_instance(payload, schema)

        driver_meta = {
            "driver_id": "codex",
            "driver_version": DRIVER_PACKAGE_VERSION,
            "protocol_version": PROTOCOL_VERSION,
        }

        with _credential_scan_scope(auth_env):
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
    def _parse_jsonl(output: str) -> dict[str, Any]:
        """Parse Codex JSONL output and return the single agent-message payload.

        Rules:
        - Every line must be valid JSON.
        - Exactly one ``item.completed`` event with ``item.type == "agent_message"``.
        - A ``turn.completed`` event must be present.
        - Any ``error`` event raises DriverError.
        - Two or more final agent messages raise DriverError (ambiguous).
        - ``item.text`` is parsed as JSON for the payload.
        """
        final_messages: list[str] = []
        legacy_messages: list[str] = []
        turn_completed = False
        error_event: dict[str, Any] | None = None

        for lineno, raw_line in enumerate(output.splitlines(), start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                raise DriverError(
                    f"codex emitted invalid JSON on line {lineno}: {exc}"
                ) from exc
            if not isinstance(event, dict):
                continue
            etype = event.get("type")
            if etype == "error":
                error_event = event
            elif etype == "turn.completed":
                turn_completed = True
            elif etype == "item.completed":
                item = event.get("item", {})
                if isinstance(item, dict) and item.get("type") == "agent_message":
                    text = item.get("text", "")
                    phase = item.get("phase")
                    if phase == "final_answer":
                        final_messages.append(text)
                    elif phase is None:
                        legacy_messages.append(text)

        if error_event:
            raise DriverError(
                f"codex emitted error event: {error_event.get('message', error_event)}"
            )
        if not final_messages and len(legacy_messages) == 1:
            final_messages = legacy_messages
        if len(final_messages) == 0:
            raise DriverError(
                "codex produced no final_answer agent_message; "
                "ensure the model outputs a completed agent message"
            )
        if len(final_messages) > 1:
            raise DriverError(
                f"codex produced {len(final_messages)} final agent messages; "
                "expected exactly one (ambiguous output)"
            )
        if not turn_completed:
            raise DriverError(
                "codex output has no turn.completed event; treating as incomplete/partial"
            )

        text = final_messages[0]
        try:
            payload = json.loads(text.strip())
        except json.JSONDecodeError as exc:
            raise DriverError(
                f"codex agent_message text is not valid JSON: {exc}; "
                f"text was: {text[:200]!r}"
            ) from exc

        if not isinstance(payload, dict):
            raise DriverError("codex agent_message text must be a JSON object")

        return payload

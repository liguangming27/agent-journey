"""DeepSeek headless adapter driver.

Invokes `dsh --profile headless` with the prompt on stdin.

The DeepSeek CLI (`dsh`) headless profile contract is not fully documented
publicly; this driver is marked **experimental** for the output-format flags.
The verified, stable invocation is:

    dsh --profile headless

with the prompt on stdin; the model is expected (via the headless profile
configuration) to output a single JSON object on stdout.

If the headless profile does not enforce JSON output natively, the prompt
should include an explicit instruction to output only JSON.

The command builder is kept configurable via constructor arguments so that the
exact flags can be tuned as the official contract is confirmed.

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

_DEFAULT_EXECUTABLE = "dsh"
_DEFAULT_PROFILE = "headless"

# EXPERIMENTAL: set to True once the dsh headless output format is confirmed
# against official documentation or a live test.
_EXPERIMENTAL = True


class DeepSeekDriver:
    """AgentDriver for the DeepSeek CLI (`dsh`).

    .. note::
        This driver is **experimental**.  The ``dsh --profile headless``
        output format has not been confirmed against official documentation.
        The command builder is configurable; set ``profile`` and
        ``extra_flags`` as needed once the official contract is known.

    Parameters
    ----------
    executable:
        Path or name of the dsh binary (default: ``dsh``).
    profile:
        DeepSeek profile name (default: ``headless``).
    extra_flags:
        Additional flags appended to the dsh invocation.
    extra_argv:
        Additional argv inserted right after the executable for test injection.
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
        profile: str = _DEFAULT_PROFILE,
        extra_flags: list[str] | None = None,
        extra_argv: list[str] | None = None,
        default_schema: dict[str, Any] | None = None,
        default_timeout: float | None = None,
        _env_extra: dict[str, str] | None = None,
    ) -> None:
        self._executable = executable
        self._profile = profile
        self._extra_flags: list[str] = list(extra_flags or [])
        self._extra_argv: list[str] = list(extra_argv or [])
        self._default_schema = default_schema
        self._default_timeout = default_timeout
        self._env_extra: dict[str, str] = dict(_env_extra or {})

    # ------------------------------------------------------------------
    # AgentDriver protocol
    # ------------------------------------------------------------------

    def probe(self) -> DriverCapabilities:
        return DriverCapabilities(
            driver_id="deepseek",
            driver_version=DRIVER_PACKAGE_VERSION,
            structured_output=True,
            fresh_context=True,
            native_subagents=False,
        )

    def invoke(self, request: AgentRequest) -> AgentArtifact:
        if not executable_found(self._executable):
            raise DriverError(
                f"dsh executable not found: {self._executable!r}; "
                "install DeepSeek CLI (dsh) to use this driver "
                "[EXPERIMENTAL: dsh --profile headless output format not fully confirmed]"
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

        if self._extra_argv:
            # Test mode
            argv: list[str] = [self._executable, *self._extra_argv]
        else:
            # EXPERIMENTAL: verified invocation shape; flags TBD from official docs
            argv = [
                self._executable,
                "--profile", self._profile,
                *self._extra_flags,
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
            raise TransitionError(f"deepseek driver timed out after {timeout}s")

        if proc.returncode != 0:
            stderr_text = stderr_bytes.decode("utf-8", errors="replace")[:500]
            raise DriverError(
                f"dsh exited with code {proc.returncode}; stderr: {stderr_text}"
            )

        stdout_text = stdout_bytes.decode("utf-8", errors="replace")
        payload = self._parse_result(stdout_text)

        reject_reserved_identity(payload)

        if schema is not None:
            validate_instance(payload, schema)

        driver_meta = {
            "driver_id": "deepseek",
            "driver_version": DRIVER_PACKAGE_VERSION,
            "protocol_version": PROTOCOL_VERSION,
            "experimental": _EXPERIMENTAL,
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
        """Parse dsh headless output as a single JSON object.

        EXPERIMENTAL: assumes the headless profile emits one JSON object on
        stdout (possibly with a trailing newline). If the real dsh emits a
        different format this method is the single point to update.
        """
        stripped = output.strip()
        if not stripped:
            raise DriverError("dsh produced empty output")

        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise DriverError(f"dsh output is not valid JSON: {exc}") from exc

        if not isinstance(payload, dict):
            raise DriverError("dsh output must be a JSON object")

        return payload

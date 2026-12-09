"""Shared helpers for platform adapter drivers.

Provides:
- _build_child_env: construct sanitised child environment (safe allowlist + extras)
- _reject_reserved_identity: fail-closed on smuggled orchestrator identity keys
- DRIVER_PACKAGE_VERSION: package version string for use in probe()
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from typing import Any

# Credential patterns — must never be forwarded to child processes
_SENSITIVE_ENV_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"(?i)(api[_-]?key|token|secret|password|passwd|credential)"),
]

# Minimal runtime keys always forwarded so the subprocess can run.
# HOME is included intentionally so CLIs can find their own credentials.
_RUNTIME_ENV_KEYS = ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL")

_RESERVED_IDENTITY_KEYS = ("request_id", "role", "phase")

# Package version — used in probe() as driver_version.
# Not obtained from --version (that would be a subprocess call in probe()).
DRIVER_PACKAGE_VERSION = "0.1.0"


def build_child_env(
    allowlist: list[str] | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Return a sanitised environment for a child process.

    Includes minimal POSIX runtime keys, an optional allowlist (sensitive
    names are silently skipped), and explicit extra key/value pairs that bypass
    the sensitive-name filter (used only by tests to inject FAKE_* mode vars).
    """
    env: dict[str, str] = {}
    for key in _RUNTIME_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    for key in (allowlist or []):
        if any(p.search(key) for p in _SENSITIVE_ENV_PATTERNS):
            continue
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    if extra:
        env.update(extra)
    return env


def reject_reserved_identity(payload: dict[str, Any]) -> None:
    """Fail closed when a payload contains orchestrator-owned identity keys."""
    present = [k for k in _RESERVED_IDENTITY_KEYS if k in payload]
    if present:
        from .types import DriverError
        raise DriverError(
            f"driver payload contains reserved identity field(s) {present}; "
            "identity is authoritative only at the artifact top level (refusing fail-closed)"
        )


def executable_found(executable: str) -> bool:
    """Side-effect-free availability check using shutil.which."""
    return shutil.which(executable) is not None

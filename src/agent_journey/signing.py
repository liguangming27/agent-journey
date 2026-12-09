from __future__ import annotations

import hmac
import os
from pathlib import Path
import secrets
from hashlib import sha256
from typing import Protocol

from .core import TransitionError


class Signer(Protocol):
    def sign(self, payload: bytes) -> str: ...
    def verify(self, payload: bytes, signature: str) -> bool: ...


def _enforce_posix_mode() -> bool:
    """Whether the 0600 key-permission check is meaningful on this platform.

    On Windows, POSIX mode bits are synthesized by the CRT and do not reflect
    real access control, so enforcing 0600 would spuriously reject valid keys.
    Return False there so only the key length is validated.
    """
    return os.name != "nt"


def _default_key_dir() -> Path:
    """Return a cross-platform per-user data directory for agent-journey.

    Priority:
    1. AGENT_JOURNEY_HOME env var (directory override only — not the key itself).
    2. macOS: ~/Library/Application Support/agent-journey
    3. Linux/others: $XDG_DATA_HOME/agent-journey or ~/.local/share/agent-journey
    4. Windows: %LOCALAPPDATA%/agent-journey
    """
    override = os.environ.get("AGENT_JOURNEY_HOME")
    if override:
        return Path(override)

    import sys
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "agent-journey"
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "agent-journey"
        return Path.home() / "AppData" / "Local" / "agent-journey"
    # Linux and other POSIX
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return Path(xdg) / "agent-journey"
    return Path.home() / ".local" / "share" / "agent-journey"


class LocalKeySigner:
    """Sign with a 0600 key stored outside the Journey repository."""

    def __init__(self, key_path: Path | None = None) -> None:
        self.key_path = key_path or (_default_key_dir() / "signing.key")

    def _key(self) -> bytes:
        self.key_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            self.key_path.parent.chmod(0o700)
        except OSError as exc:
            raise TransitionError(f"cannot secure signer key directory: {exc}") from exc
        try:
            descriptor = os.open(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            key = secrets.token_bytes(32)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(key)
                handle.flush()
                os.fsync(handle.fileno())
        try:
            mode = self.key_path.stat().st_mode & 0o777
            if _enforce_posix_mode() and mode & 0o077:
                raise TransitionError("signer key permissions must be 0600 or stricter")
            key = self.key_path.read_bytes()
        except OSError as exc:
            raise TransitionError(f"cannot read signer key: {exc}") from exc
        if len(key) != 32:
            raise TransitionError("signer key has invalid length")
        return key

    def sign(self, payload: bytes) -> str:
        return hmac.new(self._key(), payload, sha256).hexdigest()

    def verify(self, payload: bytes, signature: str) -> bool:
        if not isinstance(signature, str):
            return False
        return hmac.compare_digest(self.sign(payload), signature)


def get_signer() -> Signer:
    return LocalKeySigner()

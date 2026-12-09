import hmac
import importlib
import os as _os
import sys
sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import agent_journey.cli as cli
import agent_journey.signing as signing


class SignerWindowsModeTests(unittest.TestCase):
    """Simulate Windows, where POSIX st_mode bits are not meaningful."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.key_path = Path(self.tmp.name) / "nested" / "signing.key"

    def write_key(self, data: bytes, mode: int):
        self.key_path.parent.mkdir(parents=True, exist_ok=True)
        self.key_path.write_bytes(data)
        self.key_path.chmod(mode)

    def test_windows_path_does_not_reject_world_readable_key(self):
        self.write_key(b"k" * 32, 0o644)
        signer = signing.LocalKeySigner(self.key_path)
        with mock.patch.object(signing, "_enforce_posix_mode", return_value=False):
            signature = signer.sign(b"payload")
        self.assertEqual(hmac.new(b"k" * 32, b"payload", "sha256").hexdigest(), signature)

    def test_posix_path_still_rejects_world_readable_key(self):
        self.write_key(b"k" * 32, 0o644)
        signer = signing.LocalKeySigner(self.key_path)
        with mock.patch.object(signing, "_enforce_posix_mode", return_value=True):
            with self.assertRaisesRegex(signing.TransitionError, "permissions"):
                signer.sign(b"payload")

    def test_windows_path_still_validates_key_length(self):
        self.write_key(b"short", 0o644)  # 5 bytes, wrong length
        signer = signing.LocalKeySigner(self.key_path)
        with mock.patch.object(signing, "_enforce_posix_mode", return_value=False):
            with self.assertRaisesRegex(signing.TransitionError, "length"):
                signer.sign(b"payload")


class _FakeMsvcrt:
    LK_LOCK = 2
    LK_UNLCK = 0

    def __init__(self):
        self.calls = []

    def locking(self, fd, mode, nbytes):
        self.calls.append((mode, nbytes))


class CliWindowsLockTests(unittest.TestCase):
    def test_journey_lock_uses_msvcrt_when_fcntl_absent(self):
        fake = _FakeMsvcrt()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with mock.patch.object(cli, "fcntl", None), mock.patch.object(cli, "msvcrt", fake):
            with cli._journey_lock(Path(tmp.name)):
                pass
        self.assertEqual(
            [(_FakeMsvcrt.LK_LOCK, 1), (_FakeMsvcrt.LK_UNLCK, 1)], fake.calls
        )

    def test_journey_lock_uses_fcntl_on_posix(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Real fcntl is present on POSIX; a no-op msvcrt must not be touched.
        sentinel = _FakeMsvcrt()
        with mock.patch.object(cli, "msvcrt", sentinel, create=True):
            with cli._journey_lock(Path(tmp.name)):
                pass
        self.assertEqual([], sentinel.calls)

    def test_cli_module_imports_when_fcntl_unavailable(self):
        try:
            with mock.patch.dict(sys.modules, {"fcntl": None}):
                reloaded = importlib.reload(cli)
                self.assertIsNone(reloaded.fcntl)
        finally:
            importlib.reload(cli)
        self.assertIsNotNone(cli.fcntl)


if __name__ == "__main__":
    unittest.main()

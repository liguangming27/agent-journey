"""In-process fake AgentDriver implementations for orchestrator tests.

These are *not* mocks of the orchestrator: each ``invoke`` really spawns a
fresh subprocess (so concurrency and process-isolation claims can be proven
with real PIDs and a filesystem barrier) and returns a genuine
``AgentArtifact``.  The subprocess is the generic ``fake_driver.py`` fixture
reused from the driver conformance suite, driven in a deliberate "script"
mode that echoes back a canned per-phase payload plus its own pid.

The orchestrator only ever receives a mapping ``{"A": driver, "B": driver}``
of these instances; it never imports a platform adapter.  That keeps the
suite vendor-neutral while still exercising the real subprocess boundary.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "src"))

from agent_journey.drivers import (  # noqa: E402
    AgentArtifact,
    AgentRequest,
    DriverCapabilities,
    DriverError,
)

WORKER = Path(__file__).parent / "fake_phase_worker.py"
PYTHON = sys.executable


class ScriptedSubprocessDriver:
    """A real-subprocess driver whose per-phase output is scripted by the test.

    Parameters
    ----------
    role:
        ``"A"`` or ``"B"`` — only used to tag capabilities for clarity.
    scripts:
        Mapping of ``phase`` -> JSON-serialisable payload dict the worker
        should emit.  ``None`` / missing phase means "fail" (DriverError), so
        tests can exercise single-sided failure + resume.
    barrier_dir:
        Optional directory.  When set, each worker writes a ``<pid>`` start
        marker there before sleeping ``hold_seconds`` and then emitting.  The
        test inspects the markers to prove both proposals ran concurrently in
        distinct fresh processes.
    hold_seconds:
        How long the worker sleeps after writing its start marker (used by the
        concurrency proof).
    on_invoke:
        Optional callable invoked (in-process, parent side) with the request
        just before the subprocess is spawned — lets a test assert on the
        exact prompt/schema each role received (blind-prompt proof).
    """

    def __init__(
        self,
        role: str,
        scripts: dict[str, Any],
        *,
        barrier_dir: str | None = None,
        hold_seconds: float = 0.0,
        on_invoke: Callable[[AgentRequest], None] | None = None,
        driver_id: str | None = None,
    ) -> None:
        self.role = role
        self._scripts = scripts
        self._barrier_dir = barrier_dir
        self._hold_seconds = hold_seconds
        self._on_invoke = on_invoke
        self._driver_id = driver_id or f"fake-{role.lower()}"
        self.invocations: list[AgentRequest] = []
        self._lock = threading.Lock()

    def probe(self) -> DriverCapabilities:
        return DriverCapabilities(
            driver_id=self._driver_id,
            driver_version="1.0",
            structured_output=True,
            fresh_context=True,
            native_subagents=False,
        )

    def invoke(self, request: AgentRequest) -> AgentArtifact:
        with self._lock:
            self.invocations.append(request)
        if self._on_invoke is not None:
            self._on_invoke(request)
        payload = self._scripts.get(request.phase)
        if payload is None:
            # Simulate a driver/platform failure for this phase.
            raise DriverError(f"{self._driver_id}: no script for phase {request.phase!r}")
        # Barrier markers are only meaningful for the blind proposal phase —
        # that is the only phase required to run A and B concurrently.
        barrier_dir = self._barrier_dir if request.phase == "proposal" else None
        spec = {
            "payload": payload,
            "barrier_dir": barrier_dir,
            "hold_seconds": self._hold_seconds if request.phase == "proposal" else 0.0,
        }
        proc = subprocess.Popen(
            [PYTHON, str(WORKER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
        )
        out, err = proc.communicate(
            input=json.dumps(spec).encode("utf-8"),
            timeout=request.timeout_seconds or 30,
        )
        if proc.returncode != 0:
            raise DriverError(f"worker failed: {err.decode('utf-8', 'replace')[:200]}")
        obj = json.loads(out.decode("utf-8"))
        return AgentArtifact(
            request_id=request.request_id,
            role=request.role,
            phase=request.phase,
            payload=obj["payload"],
            driver={
                "driver_id": self._driver_id,
                "driver_version": "1.0",
                "protocol_version": "v1",
                "pid": obj["pid"],
            },
            raw_output=out.decode("utf-8"),
        )

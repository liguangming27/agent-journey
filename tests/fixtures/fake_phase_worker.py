#!/usr/bin/env python3
"""Child process for the scripted orchestrator driver.

Reads a JSON spec from stdin::

    {"payload": {...}, "barrier_dir": str|null, "hold_seconds": float}

When a barrier directory is provided the worker records a start marker
(``<barrier_dir>/<pid>.start``) *before* sleeping, so a test can prove two
workers were live at the same time in distinct processes.  It then writes the
scripted payload (plus its own pid) to stdout as a single JSON object.
"""

from __future__ import annotations

import json
import os
import sys
import time


def main() -> int:
    spec = json.loads(sys.stdin.read())
    barrier_dir = spec.get("barrier_dir")
    if barrier_dir:
        os.makedirs(barrier_dir, exist_ok=True)
        marker = os.path.join(barrier_dir, f"{os.getpid()}.start")
        with open(marker, "w", encoding="utf-8") as handle:
            handle.write(str(os.getpid()))
    hold = float(spec.get("hold_seconds") or 0.0)
    if hold > 0:
        time.sleep(hold)
    out = {"payload": spec.get("payload", {}), "pid": os.getpid()}
    sys.stdout.write(json.dumps(out))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())

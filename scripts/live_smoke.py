#!/usr/bin/env python3
"""Manual live smoke runner for the Hermes and Claude adapters.

Runs each real driver once with a minimal schema and prints the artifact.
This is the human-runnable counterpart to tests/test_live_smoke.py. It spends
tokens (one small call per available CLI), so run it deliberately.

Usage:
    python scripts/live_smoke.py            # both (if CLIs present)
    python scripts/live_smoke.py hermes     # hermes only
    python scripts/live_smoke.py claude     # claude only
"""
from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from agent_journey.drivers import AgentRequest

SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
    "additionalProperties": False,
}

PROMPT = (
    'Return exactly one JSON object: {"answer": "pong"}. '
    "No prose, no code fences, nothing before or after the JSON."
)


def _request():
    return AgentRequest(
        request_id="smoke-1",
        role="proposer",
        phase="proposal",
        prompt=PROMPT,
        json_schema=SCHEMA,
        timeout_seconds=180.0,
    )


def run_hermes():
    from agent_journey.drivers.hermes import HermesDriver

    driver = HermesDriver(max_turns=1, default_schema=SCHEMA)
    caps = driver.probe()
    print(f"[hermes] probe: {json.dumps(caps.as_dict())}")
    t0 = time.time()
    artifact = driver.invoke(_request())
    dt = time.time() - t0
    print(f"[hermes] OK in {dt:.1f}s -> {json.dumps(artifact.payload)}")


def run_claude():
    from agent_journey.drivers.claude import ClaudeDriver

    driver = ClaudeDriver(default_schema=SCHEMA)
    caps = driver.probe()
    print(f"[claude] probe: {json.dumps(caps.as_dict())}")
    t0 = time.time()
    artifact = driver.invoke(_request())
    dt = time.time() - t0
    print(f"[claude] OK in {dt:.1f}s -> {json.dumps(artifact.payload)}")


def main(argv):
    targets = argv or ["hermes", "claude"]
    failures = 0
    for target in targets:
        try:
            if target == "hermes":
                run_hermes()
            elif target == "claude":
                run_claude()
            else:
                print(f"unknown target: {target}", file=sys.stderr)
                failures += 1
        except Exception as exc:  # noqa: BLE001 - a smoke runner reports and continues
            print(f"[{target}] FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
            failures += 1
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

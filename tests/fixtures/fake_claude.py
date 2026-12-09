#!/usr/bin/env python3
"""Fake claude executable for adapter conformance tests.

Emits the same single-JSON-object envelope that real `claude -p --output-format json` produces.

Mode via FAKE_CLAUDE_MODE env var:
  ok           - emit valid result with structured_output (default)
  no_structured_output - result missing structured_output key
  error        - exit non-zero
  badjson      - emit non-JSON text
  is_error     - emit result with is_error=true
  timeout      - sleep 60s
"""
from __future__ import annotations
import json
import os
import sys
import time

MODE = os.environ.get("FAKE_CLAUDE_MODE", "ok")
PAYLOAD_OVERRIDE = os.environ.get("FAKE_CLAUDE_PAYLOAD", "")


def main():
    # drain stdin
    sys.stdin.read()

    if MODE == "error":
        sys.stderr.write("fake_claude: simulated fatal error\n")
        sys.exit(1)

    if MODE == "timeout":
        time.sleep(60)
        sys.exit(0)

    if MODE == "badjson":
        sys.stdout.write("not json at all\n")
        sys.stdout.flush()
        sys.exit(0)

    if MODE == "is_error":
        result = {
            "type": "result",
            "subtype": "error",
            "is_error": True,
            "result": "something went wrong",
            "session_id": "sess-fake",
        }
        sys.stdout.write(json.dumps(result))
        sys.stdout.flush()
        sys.exit(0)

    if MODE == "no_structured_output":
        result = {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "some text",
            "session_id": "sess-fake",
        }
        sys.stdout.write(json.dumps(result))
        sys.stdout.flush()
        sys.exit(0)

    # ok / default
    if PAYLOAD_OVERRIDE:
        payload = json.loads(PAYLOAD_OVERRIDE)
    else:
        payload = {"answer": "claude_ok", "pid": os.getpid()}

    result = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "Done.",
        "session_id": "sess-fake",
        "structured_output": payload,
        "total_cost_usd": 0.001,
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }
    sys.stdout.write(json.dumps(result))
    sys.stdout.flush()
    sys.exit(0)


if __name__ == "__main__":
    main()

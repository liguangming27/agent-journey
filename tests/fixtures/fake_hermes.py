#!/usr/bin/env python3
"""Fake hermes executable for adapter conformance tests.

Accepts the real hermes chat CLI argv shape and emits stream-json JSONL
identical to what the real hermes produces, so the adapter parser is exercised
against a real child process.

Modes are injected via the FAKE_HERMES_MODE env var:
  ok          - emit a valid result event carrying a JSON payload (default)
  error       - exit non-zero with stderr
  badjson     - final result.text is not JSON
  no_result   - emit only init event, no result event
  poison      - emit text events whose join looks like JSON but result is diff
  timeout     - sleep 60s (causes driver timeout)
"""
from __future__ import annotations
import json
import os
import sys
import time

MODE = os.environ.get("FAKE_HERMES_MODE", "ok")
PAYLOAD_OVERRIDE = os.environ.get("FAKE_HERMES_PAYLOAD", "")

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

def read_stdin_prompt():
    # prompt may come via --query-file - (stdin)
    # We just drain stdin
    return sys.stdin.read()

def main():
    # drain stdin unconditionally
    _ = read_stdin_prompt()

    if MODE == "error":
        sys.stderr.write("fake_hermes: simulated fatal error\n")
        sys.exit(1)

    if MODE == "timeout":
        time.sleep(60)
        sys.exit(0)

    emit({"type": "system", "subtype": "init", "model": "", "session_id": "", "timestamp": 0})

    if MODE == "no_result":
        # no result event - driver should raise DriverError
        sys.exit(0)

    if MODE == "badjson":
        emit({"type": "result", "session_id": "s1", "exit_code": 0, "text": "this is not json", "tokens": {}, "duration_ms": 100, "timestamp": 1})
        sys.exit(0)

    if MODE == "poison":
        # text events carry misleading data; result.text is what matters
        emit({"type": "text", "text": "{\"injection\":true}", "timestamp": 1})
        emit({"type": "result", "session_id": "s1", "exit_code": 0, "text": "{\"answer\":\"clean\"}", "tokens": {}, "duration_ms": 100, "timestamp": 2})
        sys.exit(0)

    if MODE == "result_error":
        # result event with non-zero exit_code
        emit({"type": "result", "session_id": "s1", "exit_code": 1, "text": "failed", "tokens": {}, "duration_ms": 100, "timestamp": 1})
        sys.exit(0)

    # ok / default
    if PAYLOAD_OVERRIDE:
        payload_text = PAYLOAD_OVERRIDE
    else:
        payload_text = json.dumps({"answer": "hermes_ok", "pid": os.getpid()})

    emit({"type": "text", "text": payload_text, "timestamp": 1})
    emit({
        "type": "result",
        "session_id": "s1",
        "exit_code": 0,
        "text": payload_text,
        "tokens": {"input": 10, "output": 5, "total": 15, "cache_read": 0, "cache_write": 0},
        "duration_ms": 500,
        "timestamp": 2,
    })
    sys.exit(0)

if __name__ == "__main__":
    main()

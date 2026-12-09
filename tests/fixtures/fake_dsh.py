#!/usr/bin/env python3
"""Fake dsh (DeepSeek headless) executable for adapter conformance tests.

Mode via FAKE_DSH_MODE env var:
  ok          - emit valid JSON payload (default)
  error       - exit non-zero
  badjson     - emit non-JSON
  timeout     - sleep 60s
"""
from __future__ import annotations
import json
import os
import sys
import time

MODE = os.environ.get("FAKE_DSH_MODE", "ok")
PAYLOAD_OVERRIDE = os.environ.get("FAKE_DSH_PAYLOAD", "")


def main():
    sys.stdin.read()

    if MODE == "error":
        sys.stderr.write("fake_dsh: fatal\n")
        sys.exit(1)

    if MODE == "timeout":
        time.sleep(60)
        sys.exit(0)

    if MODE == "badjson":
        sys.stdout.write("not json\n")
        sys.stdout.flush()
        sys.exit(0)

    if PAYLOAD_OVERRIDE:
        payload_text = PAYLOAD_OVERRIDE
    else:
        payload_text = json.dumps({"answer": "deepseek_ok", "pid": os.getpid()})

    sys.stdout.write(payload_text + "\n")
    sys.stdout.flush()
    sys.exit(0)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Fake codex executable for adapter conformance tests.

Emits JSONL matching the official `codex exec --ephemeral --json` contract.
The driver accepts exactly one final agent message and the turn.completed event.

Mode via FAKE_CODEX_MODE env var:
  ok          - normal run: several events, one final agent_message, turn.completed
  error       - exit non-zero
  two_final   - two final agent messages (ambiguous, must be rejected)
  no_final    - events but no final agent message
  badjson     - one line is not JSON
  no_completed- final agent message but no turn.completed
  error_event - agent error event emitted, must be rejected
  commentary_then_final - commentary + tool item + one final_answer
  commentary_only - commentary but no final_answer
  timeout     - sleep 60s
"""
from __future__ import annotations
import json
import os
import sys
import time

MODE = os.environ.get("FAKE_CODEX_MODE", "ok")
PAYLOAD_OVERRIDE = os.environ.get("FAKE_CODEX_PAYLOAD", "")


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def main():
    sys.stdin.read()

    if MODE == "error":
        sys.stderr.write("fake_codex: fatal\n")
        sys.exit(1)

    if MODE == "timeout":
        time.sleep(60)
        sys.exit(0)

    if MODE == "badjson":
        sys.stdout.write("garbage not json\n")
        emit({"type": "item.completed", "item": {"type": "agent_message", "text": "{\"answer\":\"x\"}"}})
        sys.exit(0)

    if MODE == "error_event":
        emit({"type": "error", "message": "simulated codex internal error"})
        emit({"type": "turn.completed"})
        sys.exit(0)

    if MODE == "no_final":
        emit({"type": "turn.started"})
        emit({"type": "turn.completed", "usage": {}})
        sys.exit(0)

    if MODE == "no_completed":
        emit({"type": "item.completed", "item": {"type": "agent_message", "text": "{\"answer\":\"codex_ok\"}"}})
        sys.exit(0)

    if MODE == "two_final":
        emit({"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer", "text": "{\"answer\":\"one\"}"}})
        emit({"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer", "text": "{\"answer\":\"two\"}"}})
        emit({"type": "turn.completed"})
        sys.exit(0)

    if MODE == "commentary_then_final":
        emit({"type": "item.completed", "item": {"type": "agent_message", "phase": "commentary", "text": "reading evidence"}})
        emit({"type": "item.completed", "item": {"type": "command_execution", "command": "read"}})
        emit({"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer", "text": "{\"answer\":\"final\"}"}})
        emit({"type": "turn.completed"})
        sys.exit(0)

    if MODE == "commentary_only":
        emit({"type": "item.completed", "item": {"type": "agent_message", "phase": "commentary", "text": "not final"}})
        emit({"type": "turn.completed"})
        sys.exit(0)

    # ok / default
    if PAYLOAD_OVERRIDE:
        payload_text = PAYLOAD_OVERRIDE
    else:
        payload_text = json.dumps({"answer": "codex_ok", "pid": os.getpid()})

    emit({"type": "turn.started"})
    emit({"type": "item.started", "item": {"type": "agent_message"}})
    emit({"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer", "text": payload_text}})
    emit({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}})
    sys.exit(0)


if __name__ == "__main__":
    main()

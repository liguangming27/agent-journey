---
name: agent-journey
description: >-
  Run blind A/B dialectical decision gates with the agent-journey CLI. Use when
  the user asks to deliberate a decision, compare proposals, run a dialectical
  gate, or record a signed decision. Codex drives the gate by spawning two
  independent `codex exec` processes (proposer + challenger).
---

# Agent Journey for Codex

`agent-journey` runs blind A/B decision gates: two isolated agents propose and
challenge, then a signed, ordered record is written. Codex is one of the
supported drivers.

## When to use

- The user asks to **deliberate** a decision or **compare two options** with a
  tamper-evident record.
- You want blind isolation: neither agent sees the other until reveal.

## Prerequisites

- `agent-journey` installed (`pip install agent-journey`).
- A journey root (`agent-journey init --root .`).
- `codex` on `PATH`.

## Commands

```bash
agent-journey deliberate --gate-id <id> --question "<decision>" \
  --driver-a codex --driver-b hermes --dry-run --root .   # check wiring
agent-journey deliberate --gate-id <id> --question "<decision>" \
  --driver-a codex --driver-b hermes --root .             # real run
```

## How Codex drives the gate (two independent processes)

When you (Codex) act as the orchestrator directly rather than via the CLI,
spawn **two separate** `codex exec` processes so the agents stay blind:

```bash
# Proposer
echo "<proposer prompt requiring strict JSON>" | \
  codex exec --ephemeral --json -C "$PWD" - > proposer.jsonl &

# Challenger
echo "<challenger prompt requiring strict JSON>" | \
  codex exec --ephemeral --json -C "$PWD" - > challenger.jsonl &

wait
```

Then parse the final `agent_message` from each JSONL stream and record the
outcome. **Do not** use one shared `codex exec` for both roles — that breaks
blindness.

## Invariants

- Fresh process per request (`--ephemeral`), prompt over stdin.
- `request_id`/`role`/`phase` are orchestrator-owned; never let the model set
  them.
- Never hand-edit `journey/` state.

See `integrations/codex/AGENTS.snippet.md` for the AGENTS.md snippet.

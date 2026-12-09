---
name: agent-journey
description: >-
  Run blind A/B dialectical decision gates with the agent-journey CLI. Use when
  the user asks to deliberate a decision, run a dialectical gate, compare two
  independent proposals, or record a signed, tamper-evident decision in a
  journey graph.
allowed-tools: Bash(agent-journey:*), Read
---

# Agent Journey (Claude Code plugin)

Drive the `agent-journey` orchestrator to run a blind A/B dialectical gate. The
plugin ships two custom subagents — `journey-a` (proposer) and `journey-b`
(challenger) — but the recommended production path is the CLI, which spawns
each driver in its own fresh process.

## Quick start

```bash
# Verify drivers are available
agent-journey drivers || python -m agent_journey --help

# Dry-run to check wiring (no tokens spent)
agent-journey deliberate --gate-id my-gate \
  --question "Which approach?" --driver-a claude --driver-b hermes \
  --dry-run --root .

# Real gate
agent-journey deliberate --gate-id my-gate \
  --question "Which approach?" --driver-a claude --driver-b hermes --root .
```

## Using the bundled subagents

For a single-gate flow inside Claude Code you can delegate role work to the
plugin's subagents:

- `journey-a` — takes only the proposer prompt, returns strict JSON.
- `journey-b` — takes only the challenger prompt, returns strict JSON.

Both are isolated (no session persistence) so neither sees the other's output
before reveal. Prefer the CLI when you need the signed, ordered event log; use
the subagents for lightweight interactive deliberation.

## Invariants

- Fresh process per invocation, prompt over stdin, sanitised env.
- `request_id`/`role`/`phase` are never model-controlled.
- Never hand-edit files under `journey/`.

---
name: agent-journey
description: >-
  Run blind A/B dialectical decision gates with the agent-journey CLI. Use when
  the user asks to deliberate a decision, compare proposals, or record a signed
  decision. Invokes the dsh headless profile via the DeepSeek driver.
---

# Agent Journey for DeepSeek (dsh)

Drive the `agent-journey` orchestrator from the DeepSeek CLI headless profile.
The DeepSeek driver id is `deepseek` and it invokes `dsh --profile headless`
with the prompt on stdin.

## When to use

- The user asks to **deliberate** a decision or **compare two options** with a
  tamper-evident, signed record.
- You want blind isolation between two independent proposals.

## Commands

```bash
# Dry-run to verify wiring
agent-journey deliberate --gate-id <id> --question "<decision>" \
  --driver-a deepseek --driver-b deepseek --dry-run --root .

# Real gate
agent-journey deliberate --gate-id <id> --question "<decision>" \
  --driver-a deepseek --driver-b deepseek --root .
```

## Structured output

The dsh headless profile does not enforce a native JSON schema, so the
orchestrator's prompt asks the model to emit a **single JSON object** and the
driver validates it locally. If you compose prompts yourself, always end with:

> Output only a single JSON object matching the schema. No prose, no fences.

## Invariants

- Fresh process per request; prompt over stdin.
- `request_id`/`role`/`phase` are orchestrator-owned — never model-controlled.
- Never hand-edit `journey/` state.

> **EXPERIMENTAL:** confirm the exact `dsh` headless flags against your installed
> version; adjust the driver's `extra_flags` if needed. See
> `integrations/deepseek/README.md`.

---
name: agent-journey
description: >-
  Run blind A/B dialectical decision gates with the agent-journey CLI. Use when
  you need two independent agents to propose, challenge, and converge on a
  decision with tamper-evident provenance, or when the user asks to "deliberate"
  a decision, run a "dialectical gate", or record a signed decision in a journey
  graph.
---

# Agent Journey

`agent-journey` is a vendor-neutral journey state machine with dialectical
(A/B blind) decision gates. This skill teaches Hermes how to drive it as an
orchestrator that spawns two independent agent processes per gate.

## When to use

- The user asks to **deliberate**, **weigh two options**, or **run a dialectical
  gate** on a non-trivial decision (architecture choice, plan approval, risky
  change).
- You need a **tamper-evident, signed** record of how a decision was reached
  (proposal → challenge → response → assessment → signoff).
- You want **blind A/B**: two independent model processes each see only their own
  role's prompt, never each other's output until reveal.

## Prerequisites

- `agent-journey` is installed (`pip install agent-journey` or `python -m
  agent_journey`).
- A journey root exists: run `agent-journey init` (or create `journey/graph.json`
  by your project's setup) before deliberating.
- The platform CLIs you intend to use are on `PATH` (`hermes`, `claude`,
  `codex`, or `dsh`).

## Core commands

```bash
# Create a journey root (once per project)
agent-journey init --root .

# Run a blind A/B dialectical gate, dry-run first to check wiring
agent-journey deliberate \
  --gate-id candidate-selection \
  --gate-type candidate_generation \
  --question "Which storage backend?" \
  --driver-a hermes --driver-b claude \
  --max-rounds 4 \
  --dry-run --root .

# Same, for real (spends tokens on each driver)
agent-journey deliberate \
  --gate-id candidate-selection \
  --question "Which storage backend?" \
  --driver-a hermes --driver-b claude \
  --root .
```

Available `--driver-a` / `--driver-b` names: `hermes`, `claude`, `codex`,
`deepseek` (and `fake` for tests).

## How the orchestrator invokes it

The `deliberate` command is the **only** component that mutates journey state.
It builds an `AgentRequest` per role, hands it to each driver, collects
`AgentArtifact`s, and records signed, ordered events. Your job as the Hermes
agent is to:

1. Confirm the decision and the journey root with the user.
2. Pick two drivers that are available (`agent-journey drivers` or the matrix in
   `docs/adapter-matrix.md`).
3. Run `--dry-run` first, then the real gate.
4. Summarize the signed outcome; do **not** edit `journey/` files by hand.

## Invariants (do not violate)

- Each driver runs in a **fresh process** per request — no shared session.
- The prompt goes over **stdin**, never a shell argument or scratch file.
- `request_id`/`role`/`phase` are orchestrator-owned; a payload that smuggles
  them is rejected.
- Credentials never enter artifacts; drivers construct a sanitised child env.
- Model output is **never** written into journey state directly.

See `docs/driver-protocol.md` for the full contract.

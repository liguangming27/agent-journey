# Codex Integration — AGENTS.md snippet

Add the following block to your repository's `AGENTS.md` (or Codex's
instructions file) so Codex knows how to drive `agent-journey`.

---

## Agent Journey dialectical gates

This repository uses `agent-journey` for blind A/B decision gates. To run one:

```bash
# Dry-run first (no tokens)
agent-journey deliberate --gate-id <id> --question "<decision>" \
  --driver-a codex --driver-b claude --dry-run --root .

# Real gate
agent-journey deliberate --gate-id <id> --question "<decision>" \
  --driver-a codex --driver-b claude --root .
```

Rules for Codex when orchestrating:

- The `agent-journey deliberate` command owns all journey state. **Never**
  hand-edit files under `journey/`.
- Each driver runs in a **fresh process** (`codex exec --ephemeral`) per
  request; do not try to reuse a session.
- If you spawn subagents for a gate, spawn **two independent** `codex exec`
  processes (one proposer, one challenger), not one shared process — they must
  be blind to each other.
- The prompt is delivered over **stdin**; never put secrets in it, and never
  put the prompt on the command line.
- Return strict JSON only when a driver asks for structured output.

See `integrations/codex/skills/agent-journey/SKILL.md` for the full skill.

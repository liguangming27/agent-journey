# Automatic Dialectical Decision Gates

`agent-journey deliberate` drives a full **dialectical decision gate** — two
independent agents propose solutions blind, then debate, then jointly sign off
— end to end, with crash-safe resumability and tamper-evident artifacts.

This is the automation layer over the manual `agent-journey dialectic …`
primitives (`init` / `submit` / `reveal` / `challenge` / `respond` / `assess` /
`close`). The manual primitives remain the single source of truth for gate
state; the orchestrator only calls them.

## Quick start

```bash
agent-journey deliberate \
  --gate-id DG-1 \
  --gate-type candidate_generation \
  --question "Which improvement directions should we explore?" \
  --max-rounds 4 \
  --driver-a hermes \
  --driver-b codex
```

Pre-flight a run without touching disk or calling any model:

```bash
agent-journey deliberate --gate-id DG-1 --question "…" \
  --driver-a hermes --driver-b codex --dry-run
```

## Driver injection (vendor-neutral)

The orchestrator **never** imports a platform adapter. It accepts a mapping
`{"A": <AgentDriver>, "B": <AgentDriver>}` of objects implementing the
`agent_journey.drivers.AgentDriver` protocol (v1 — `probe()` + `invoke()`).

- **Library use:** construct any drivers you like and pass them directly to
  `run_deliberation(...)`. This is what the test suite does with a real
  subprocess-backed fake driver.
- **CLI use:** names are resolved through a `DriverRegistry`. Only the built-in
  `fake` driver is registered today (it exists so tests and `--dry-run` have a
  resolvable name; it refuses to actually invoke). Production platform drivers
  will be registered by a later layer. An **unknown** `--driver-a/‑b` name
  produces a structured `{"ok": false, "error": "unknown driver: …"}` and exit
  code 2 — never a silent fallback.

## What a run does

1. **Init or resume.** If `journey/dialectics/<gate>.json` does not exist a new
   gate is created (signed). If it exists its signature is verified and the run
   resumes from the first incomplete phase.
2. **Blind proposals (concurrent).** Both proposals are launched in parallel via
   a `ThreadPoolExecutor(max_workers=2)`; each worker runs in a *fresh*
   process. Each proposal prompt contains only the question and the protocol
   schema — **never** the other role's data. Both must succeed and be persisted
   before the gate is revealed (`reveal_gate`).
3. **Adversarial rounds.** In order per the existing state machine:
   - **B challenges** (sees revealed A/B + all prior rounds),
   - **A responds** to every objection,
   - **B assesses** every response.
   Rounds continue up to `--max-rounds`.
4. **Early stop.** If two consecutive completed rounds report empty
   `progress.new_candidates` **and** empty `progress.new_evidence`, debating
   halts early because neither round added new material. This rule does not
   claim that the agents' decisions are otherwise unchanged.
5. **Sign-off & close.** A and B are each asked for an independent
   closure recommendation. The orchestrator **merges** them:
   - items both sides agree on → `consensus`;
   - any unresolved/partial objection → `disputed` (preserved, never dropped);
   - the rest → `deferred`/`rejected` only when both agree.
   If there are disputes both sign `accept_with_disputes`, else `accept`.
   `close_gate` is then called and the gate is signed.

The orchestrator never lets a single model decide every classification itself:
the conclusion is only ever a *merge* of the two independent sign-off
recommendations plus the recorded adversarial record.

## Artifacts and provenance

Every `AgentArtifact` (proposal, challenge, response, assessment, sign-off) is
written — by the parent orchestrator, serially under the journey lock — to:

```
journey/dialectic-artifacts/<gate>/<request-id>.json
```

Writes are atomic (temp file + `os.replace` + directory `fsync`). A sibling
`manifest.json` records, per `<request-id>`, the `sha256` of the artifact bytes
plus its phase/role/timestamp, so any later tampering is detectable by
re-hashing the file and comparing to the manifest.

Gate state (`journey/dialectics/<gate>.json`) is advanced **only** through the
core dialectic functions and is re-signed on every transition. The
`completion_evidence.sha256` seal lets `verify_completed_gate` replay the whole
protocol and reject any forged or inconsistent gate.

## Resumability & idempotency

- A crash or a one-sided driver failure leaves the gate in a consistent, signed
  state. The already-persisted side is kept.
- Re-running the same command resumes from the first incomplete phase. Phases
  already recorded (gate state **and** artifact manifest) are **not**
  re-invoked.
- Re-running a **completed** gate is a no-op (idempotent): no driver is called.
- If the close protocol cannot be satisfied, the orchestrator stops in a
  recoverable state and returns a structured error rather than fabricating a
  result.

## Errors

| Situation | Result |
|-----------|--------|
| Unknown `--driver-a/‑b` | `{"ok": false, "error": "unknown driver: …"}`, exit 2 |
| Driver/validation failure mid-run | structured error, gate left resumable, exit 2 |
| `--dry-run` | `{"dry_run": true, "planned_invocations": […]}` with zero writes/calls, exit 0 |
| Success | `{"ok": true, "gate_status": "completed", "rounds": N, "early_stop": bool}` |

## Scope

This module is stdlib-only and vendor-neutral. It reuses
`agent_journey.dialectic` for all validation and state transitions, and
`agent_journey.drivers` for the protocol types. It does not modify the manual
CLI dialectic primitives or the journey graph core.

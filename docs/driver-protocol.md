# Driver Protocol (v1)

This document defines the versioned AgentDriver protocol introduced in Task 2,
including the security model the protocol enforces and the rules every
platform adapter (Hermes, Claude Code, Codex, DeepSeek Harness — Tasks 4–7)
must obey.

## Overview

The driver protocol sits between the vendor-neutral Journey core and platform
adapters.  The Journey core is the **only** component that mutates journey
state; drivers produce artifacts and never touch the graph, events, or
dialectic records.

```
Orchestrator ── AgentRequest ──▶ AgentDriver ──▶ platform subprocess
             ◀── AgentArtifact ──┘ (fresh process per request)
```

Versioning: `PROTOCOL_VERSION = "v1"`.  Incompatible changes bump the version.
v1 keeps v0 semantics: **one request, one process**.  A long-running JSON-RPC
transport is explicitly out of scope for v1 and may be added as a v2 transport
behind the same `AgentDriver` interface.

## Core types

All types live in `agent_journey.drivers` (implementation under
`src/agent_journey/drivers/`) and are re-exported from the package root.

### `DriverCapabilities`

Immutable advertisement returned by `probe()`:

| Field | Meaning |
|---|---|
| `driver_id` | machine-readable driver identifier |
| `driver_version` | driver implementation version |
| `protocol_version` | always `"v1"` (forced) |
| `structured_output` | driver can emit schema-validated JSON |
| `fresh_context` | each invocation runs with no session carry-over |
| `native_subagents` | platform spawns its own subagents |

`probe()` must be side-effect-free: no subprocess, no network.

### `AgentRequest`

Immutable request built by the orchestrator:

- `request_id`, `role`, `phase` — orchestrator identity, never model-controlled
- `prompt` — prompt text (delivered via stdin, never a scratch file, never a
  shell argument)
- `json_schema` — optional stdlib-validated schema for the payload
- `cwd` — optional working directory; must exist or the driver refuses to spawn
- `timeout_seconds` — optional positive timeout

### `AgentArtifact`

Immutable result:

- `request_id` / `role` / `phase` always copied from the originating
  `AgentRequest` and are the **sole** authoritative identity.  A payload that
  smuggles any of these reserved keys is **rejected fail-closed** (`DriverError`)
  rather than silently stripped — silent stripping would hide a buggy or
  hostile adapter, and a surviving payload copy could mislead a downstream
  consumer that trusts the payload.
- `payload` — dict validated against the request schema (when present); it must
  not contain the reserved identity keys above.
- `driver` — driver identity metadata (`driver_id`, `driver_version`,
  `protocol_version`)
- `raw_output` — optional, **untrusted** audit text.  It preserves the child's
  original stdout verbatim for auditing and is never a source of authoritative
  identity or payload values; downstream consumers must treat it as opaque.
  It must not contain credentials (see boundary below).

### `AgentDriver` (Protocol, runtime_checkable)

```python
class AgentDriver(Protocol):
    def probe(self) -> DriverCapabilities: ...
    def invoke(self, request: AgentRequest) -> AgentArtifact: ...
```

## SubprocessDriver

`SubprocessDriver` is the generic one-process-per-request implementation that
platform adapters build on (subclass or compose).

Invariants, each covered by the conformance suite:

1. **argv is a list, never a shell string.**  Empty or string argv is rejected
   at construction.  `shell=False` always.
2. **Fresh process per invoke.**  No process reuse, no daemon.  The conformance
   suite proves this by observing different child PIDs across two invocations.
3. **Prompt transport is safe.**  The prompt is piped to the child via stdin
   only; it is never written to a scratch query file and never interpolated
   into a command line.  The conformance suite patches `tempfile.mkdtemp` and
   asserts no scratch directory is created on the invoke path.
4. **Timeout → `TransitionError`.**  On expiry the child is killed and waited
   on; the error is a `TransitionError` so the core treats it as a transition
   failure, not a crash.
5. **Non-zero exit → `DriverError`.**  The error carries the exit code and a
   bounded stderr excerpt.
6. **Strict output parsing.**  The entire stdout must be exactly one JSON
   object.  Any banner/noise before or after the JSON (`stdout pollution`)
   causes a `DriverError` — the driver never greps polluted output for a JSON
   substring.  `extract_result(obj)` is the platform override point for
   unwrapping envelopes (default: `{"payload": {...}}`).
7. **Schema validation.**  `json_schema` is validated with a stdlib-only
   subset: `type`, `object/required/properties/additionalProperties`,
   `array/items`, `enum`, `const`, and the scalar types.  Objects are strict by
   default (missing and additional fields are both rejected) unless
   `additionalProperties: true`.
8. **cwd must exist.**  A nonexistent `cwd` raises before any process is
   spawned.

## Credential boundary

The environment is the trust boundary between the orchestrator and the child:

- The child environment is **constructed**, not inherited: a minimal runtime
  set (`PATH`, `HOME`, `TMPDIR`, `TEMP`, `TMP`, `LANG`, `LC_ALL`) plus an
  explicit `env_allowlist`.
- Variables whose names match credential patterns (`api_key`, `token`,
  `secret`, `password`, `credential` — case-insensitive) are **never**
  forwarded, even if explicitly allowlisted.
- The conformance suite plants `SECRET_CANARY` in the parent environment and
  asserts the child cannot see it.
- `AgentArtifact.raw_output` is scanned against live sensitive environment
  values; if any appears verbatim, construction raises `DriverError` rather
  than storing tainted output.

## Blindness definition

A dialectical gate is blind when the following all hold:

1. Each driver invocation receives **only** its own role's prompt.  Proposers
   never see each other's submissions, and the judge sees both only after
   `reveal`.
2. Every invocation runs in a fresh process with a constructed environment
   (see credential boundary) — no shared session, cache, or conversation
   context can leak between submissions.
3. `request_id`, `role` and `phase` are orchestrator-owned.  A model cannot
   re-label its output as another role or phase: the artifact fields are copied
   from the request, and a payload that smuggles those reserved keys is
   rejected fail-closed rather than being parsed as identity.
4. Side-channel leakage via prompts is prevented by the orchestrator, which
   constructs prompts; the driver guarantees the channel is clean, not the
   content.

## Single-writer principle

The journey graph, event log and dialectic records are mutated only by the
Journey core under its exclusive lock.  Drivers — and therefore adapters —
return artifacts only.

This is enforced at the **protocol boundary**, as an architectural
responsibility rather than a sandbox-strength guarantee: `AgentRequest`
exposes no `root`, state path, graph, or any other state-write location, so a
driver has literally no channel through which to receive one and write journey
state.  The conformance suite pins the `AgentRequest` field surface and asserts
none of those forbidden write-location fields exist.  The protocol
deliberately does **not** attempt unreliable runtime import interception to
police what driver code does in-process; any adapter that reaches around the
API to write journey state directly is a protocol violation, caught by review
and the boundary, not by a sandbox.

## Driver registry

`DriverRegistry` is a name → factory map:

```python
from agent_journey.drivers import DriverRegistry

registry = DriverRegistry()
registry.register("hermes", make_hermes_driver)      # Task 4
driver = registry.create("hermes")
caps = registry.capabilities("hermes")  # probes a fresh instance
```

Task 2 ships the registry only; the four platform drivers are Tasks 4–7.

## Conformance suite

Any driver implementation must pass
`tests/test_driver_conformance.py` against the shipped
`tests/fixtures/fake_driver.py` (a real child process, not a mock):

- capability probe
- probe is side-effect-free (no subprocess spawned; `subprocess.Popen` patched
  and asserted un-called)
- valid artifact round-trip
- stdout pollution rejection
- timeout → `TransitionError`, child killed
- non-zero exit → `DriverError`
- schema-invalid payload rejection
- request_id/role/phase non-tamperable (top-level), and payload-level identity
  keys rejected fail-closed
- prompt transport over stdin only (no scratch directory created)
- fresh process per invocation (distinct PIDs)
- environment isolation (canary invisible; allowlist works; PATH available)
- cwd validation
- argv shape validation
- single-writer boundary (`AgentRequest` exposes no state-write field)

# agent-journey

Vendor-neutral journey state machine with dialectical decision gates. The core
is pure Python 3.11+ standard library — no runtime dependencies.

`agent-journey` records the progress of an agent-driven project as a directed
graph of milestones, branches, evaluations and deliverables, enforces guarded
status transitions and seals completed work with verifiable evidence. A
built-in dialectical gate protocol captures blind A/B submissions, bounded
adversarial debate and signed conclusions, so a decision can be audited after
the fact.

## Install

```bash
python -m pip install -e .
agent-journey --help
```

## Use

```bash
python -m agent_journey --help          # module form is preserved
agent-journey init --root . --title "My Journey"
agent-journey drivers                   # PATH availability; no model call
agent-journey validate --root .         # validate journey/graph.json
agent-journey transition M1 in_progress --expected-status planned --reason "begin"
```

A project keeps its state under `journey/` (`graph.json`, `events.ndjson`,
`dialectics/`). Mutating commands take an exclusive lock and commit atomically
through a write-ahead pending transaction that survives interruption.

## Signing

Completed dialectical gates are signed with a local HMAC key stored outside the
repository in a per-user data directory:

- macOS: `~/Library/Application Support/agent-journey/`
- Linux: `$XDG_DATA_HOME/agent-journey/` or `~/.local/share/agent-journey/`
- Windows: `%LOCALAPPDATA%/agent-journey/`

Set `AGENT_JOURNEY_HOME` to override the directory only. The key material is
generated locally with 0600 permissions and is never read from an environment
variable.

## Status

Pre-release (0.1.0). The public API surface (`validate_graph`, `Issue`,
`TransitionError`, and the `dialectic` protocol functions) is stable for the
0.x line.

## License

Apache-2.0. The `LICENSE` file in this repository is a **local candidate
license**; confirm the final license choice before publishing a public release.

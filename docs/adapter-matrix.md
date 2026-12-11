# Adapter Capability Matrix

Status of the four platform drivers in `src/agent_journey/drivers/`, as of the
Tasks 4–7 implementation.

## Status legend

| Status | Meaning |
|---|---|
| **verified-live** | Real CLI present in the reference environment; a live smoke test passed against it. |
| **fake-contract** | CLI absent; the adapter is exercised end-to-end against a deterministic fake executable that reproduces the documented output contract. |
| **experimental** | Output contract not fully confirmed against official docs; command builder is configurable and a fake-executable test exists, but the live format may need tuning. |

## Matrix

| Driver | driver_id | CLI | Invocation | Structured output | Fresh ctx | Native subagents | Status |
|---|---|---|---|---|---|---|---|
| Hermes | `hermes` | `hermes` | `hermes chat --query-file - --oneshot -Q --format stream-json --source tool --max-turns N --ignore-rules` | stream-json → `result.text` JSON, local schema | yes | no | **verified-live** |
| Claude Code | `claude` | `claude` | `claude -p --output-format json --json-schema <schema> --no-session-persistence --permission-mode dontAsk --tools ''` | envelope `structured_output`, native schema | yes | yes | **verified-live** |
| Codex | `codex` | `codex` | `codex exec --ephemeral --json --skip-git-repo-check -C <cwd> -` | JSONL `final_answer` message JSON, local schema | yes | yes | **verified-live** |
| DeepSeek | `deepseek` | `dsh` | `dsh --profile headless` | single JSON object, local schema | yes | no | **experimental** (CLI absent) |

## Live smoke evidence

The Hermes and Claude live tests ran against the real CLIs with a minimal schema
(`{"answer": <string>}`) and passed:

```
test_live_claude_structured_output ... ok
test_live_hermes_structured_output ... ok
Ran 3 tests in 25.867s
OK (skipped=1)
```

Codex was subsequently validated through the real `CodexDriver` against Codex
CLI 0.175.0. The driver returned a schema-valid artifact with
`{"status": "ok", "skill": "agent-journey"}`. A second live invocation
confirmed that Codex loaded the installed Journey skill and shared-memory rule.
The driver resolves only the active Codex provider's declared authentication
environment variable; provider names, endpoints, and credential values are not
stored in the repository or Journey artifacts.

Reproduce with:

```bash
AGENT_JOURNEY_LIVE_HERMES=1 AGENT_JOURNEY_LIVE_CLAUDE=1 \
  python -m unittest tests.test_live_smoke -v
# or, human-readable:
python scripts/live_smoke.py
```

## Contract notes

### Hermes
Hermes emits newline-delimited JSON events; only the final `result` event's
`text` is authoritative. Hermes has **no native JSON-schema flag**, so the
prompt must demand JSON-only output and the driver validates locally. Fresh/blind
runs use `--ignore-rules` (skips AGENTS.md/SOUL.md/memory injection) but **not**
`--ignore-user-config` (that would drop credentials). `HOME` is forwarded so the
CLI finds its own config; the driver never touches credentials.

### Claude Code
`--json-schema` enforces the schema natively and the validated object lands in
`structured_output`. `--tools ''` disables tools for a pure text proposal.
`--permission-mode dontAsk` never prompts; `--no-session-persistence` guarantees
a fresh process. `dangerously-skip-permissions` is **never** used.

### Codex
Uses the official `codex exec --ephemeral --json` JSONL contract. The driver
selects exactly one completed `agent_message` whose phase is `final_answer`,
ignoring commentary, partial-answer, and tool events. A single phase-less message
is accepted for compatibility with older Codex versions. The driver requires
`turn.completed` and rejects error events, multiple final answers, and partial
streams. `--skip-git-repo-check` allows Journey to run in non-Git workspaces; it
does not disable Codex sandbox or approval controls. Structured-output flags are
**not fabricated** — the prompt requests JSON and the driver validates locally.

### DeepSeek
Official documentation identifies `dsh --profile headless` as the headless
profile selection shape, but this repository has not run it against an installed
`dsh` CLI. The exact prompt/output contract is therefore **not confirmed**;
the driver is configurable via
`profile` / `extra_flags` and is marked experimental. No TypeScript plugin is
claimed. The files under `integrations/deepseek/` are an experimental integration
template and must be validated against the target Harness version before
publication or installation.

## Integration assets

| Platform | Path |
|---|---|
| Hermes | `integrations/hermes/SKILL.md` |
| Claude Code | `integrations/claude/.claude-plugin/plugin.json`, `skills/agent-journey/SKILL.md`, `agents/journey-a.md`, `agents/journey-b.md` (validated: `claude plugin validate integrations/claude` → passed) |
| Codex | `integrations/codex/AGENTS.snippet.md`, `integrations/codex/skills/agent-journey/SKILL.md` |
| DeepSeek | `integrations/deepseek/package.json`, `cordis.patch.yml`, `README.md`, `skills/agent-journey/SKILL.md` |

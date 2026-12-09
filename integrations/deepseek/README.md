# Agent Journey — DeepSeek (dsh) Integration

> **Status: EXPERIMENTAL TEMPLATE.** Official documentation identifies the
> `headless` profile, but this repository has not run the integration against an
> installed `dsh` CLI or validated this patch against a concrete Harness version.
> Do not publish or install it as a verified Cordis bundle until that validation
> is complete.

## What this is

`agent-journey` runs blind A/B dialectical decision gates. The DeepSeek driver
(`agent_journey.drivers.DeepSeekDriver`, driver id `deepseek`) invokes the
DeepSeek CLI `dsh` in headless mode.

## Verified invocation shape

```bash
echo "<prompt asking for strict JSON>" | dsh --profile headless
```

The driver expects a **single JSON object** on stdout and validates it against
the request's JSON Schema locally. The dsh headless profile is not known to
enforce a native JSON schema flag, so the prompt must instruct the model to
output only JSON.

### Configurable command builder

If the real `dsh` requires different flags (e.g. an explicit output-format or
prompt-file flag), pass them to the driver:

```python
from agent_journey.drivers import DeepSeekDriver

driver = DeepSeekDriver(
    executable="dsh",
    profile="headless",
    extra_flags=["--output", "json"],  # adjust once the contract is confirmed
    default_schema=my_schema,
    default_timeout=120,
)
```

## Bundle

This directory is an **installable Cordis bundle**:

- `package.json` — declares `dsh.bundle.patch` → `cordis.patch.yml`.
- `cordis.patch.yml` — registers the `agent-journey` skill and a `journey`
  command that shells out to the orchestrator.
- `skills/agent-journey/SKILL.md` — the Agent Skill.

It does **not** ship a TypeScript plugin — it only declares the skill and
command surface, which matches the official `dsh.bundle.patch` metadata shape
for skill/command bundles.

## Usage

```bash
# Dry-run
agent-journey deliberate --gate-id g1 --question "Which backend?" \
  --driver-a deepseek --driver-b deepseek --dry-run --root .

# Real run (spends tokens)
agent-journey deliberate --gate-id g1 --question "Which backend?" \
  --driver-a deepseek --driver-b deepseek --root .
```

## Verification status

- **Fake-executable conformance:** covered by
  `tests/test_deepseek_driver.py` (valid parse, fresh PID, error, bad JSON,
  timeout, unavailable, argv/stdin safety).
- **Live smoke:** skipped — `dsh` is not installed in the reference
  environment. Marked in `docs/adapter-matrix.md` as experimental.

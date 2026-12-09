# Agent Journey Standalone Repository Implementation Plan

> **For Hermes:** Implement task-by-task with test-first RED-GREEN-REFACTOR.

**Goal:** Extract Journey into a publishable standalone Python project with verified Hermes, Claude Code, Codex, and DeepSeek Harness adapters.

**Architecture:** Keep graph state, dialectical gates, persistence and signatures in a vendor-neutral `agent_journey` package. Define one `AgentDriver` protocol with capability discovery and structured invocation; each adapter translates that protocol to its host without changing Journey state directly. Package host instructions beside drivers, and test adapters through deterministic fake executables plus live smoke tests where the CLI exists.

**Tech Stack:** Python 3.11+ stdlib core, `pyproject.toml`, unittest, subprocess JSON contracts; Markdown Agent Skills; Claude plugin manifest; DeepSeek Cordis bundle metadata.

---

## Task 1: Freeze portable core contract

- Create standalone repository and package metadata.
- Move `journeyctl` state-machine, dialectic and signing code into `src/agent_journey/`.
- Preserve `python -m agent_journey` and add `agent-journey` console entry point.
- Replace macOS-only signer assumptions with portable signer backends and explicit trust boundaries.
- Copy tests first and prove they fail before implementation.

## Task 2: Define adapter protocol

- Add `AgentDriver` interface: availability, capabilities, blind invocation, structured result.
- Define JSON schemas for proposal, challenge, response, assessment and signoff.
- Add deterministic fake-driver conformance tests.
- Ensure adapters return artifacts only; orchestrator alone mutates Journey state.

## Task 3: Implement orchestration command

- Add `agent-journey deliberate` to run A/B blind generation, reveal, bounded debate and close.
- Persist raw driver outputs and normalized protocol records.
- Stop safely on invalid structured output or unavailable capabilities.
- Support dry-run and resume without replaying completed work.

## Task 4: Build Hermes adapter

- Driver invokes two isolated `hermes chat -q` processes with explicit skills and structured output instructions.
- Ship Hermes Agent Skill and installer assets.
- Run fake executable E2E and live local Hermes smoke test.

## Task 5: Build Claude Code adapter

- Driver uses separate `claude -p` processes with `--json-schema`, no session persistence, isolated prompts.
- Ship Claude plugin with Skill and two custom subagent definitions.
- Validate plugin with `claude plugin validate` and run a local structured-output smoke test.

## Task 6: Build Codex adapter

- Driver uses separate `codex exec --ephemeral` processes and parses JSONL final messages.
- Ship Agent Skill plus `AGENTS.md` integration snippet/custom-agent configuration.
- Test against a fake Codex executable; mark live test skipped when CLI absent.

## Task 7: Build DeepSeek Harness adapter

- Driver uses headless profile or SDK command with explicit machine-readable output contract.
- Ship installable Cordis bundle metadata and Agent Skill/instructions.
- Test bundle shape and fake executable E2E; mark live test skipped when `dsh` absent.

## Task 8: Open-source readiness

- Add README, architecture, threat model, adapter capability matrix, contributing guide, license, changelog and examples.
- Add CI for macOS/Linux and Python 3.11–3.14.
- Run package build/install in a fresh virtual environment.
- Run full core and adapter conformance suites.
- Keep GitHub remote creation and push as a separate user-approved publication step.

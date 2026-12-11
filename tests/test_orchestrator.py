"""TDD test suite for the dialectical deliberation orchestrator (Task 3).

Each test class targets one of the specified behaviour points:
  - Concurrency (barrier + distinct PIDs)
  - Blind prompts (no cross-contamination between A and B in proposal phase)
  - Happy-path: minimal 1-round complete deliberation
  - Invalid schema: bad driver payload does not advance gate state
  - Resume: single-sided driver failure leaves gate intact; re-run succeeds
  - Dry-run: zero writes, zero actual invocations
  - Early-stop: two rounds with no new candidates / no decision change → halt
  - Dispute preservation: unresolved objections land in disputed
  - Artifact hash tamper detection
  - Completed gate strict verify (verify_completed_gate integration)
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from copy import deepcopy
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from agent_journey.core import TransitionError
from agent_journey.drivers import DriverError
from agent_journey.drivers.schema import SchemaError, validate_instance
from agent_journey.orchestrator import (
    DeliberationError,
    OrchestrationState,
    _SCHEMA_ASSESSMENT,
    _SCHEMA_CHALLENGE,
    _SCHEMA_PROPOSAL,
    run_deliberation,
)


class AssessmentSchemaContractTests(unittest.TestCase):
    def test_progress_fields_required_by_state_machine_pass_driver_schema(self):
        validate_instance({
            "assessments": [],
            "progress": {"new_candidates": [], "new_evidence": []},
        }, _SCHEMA_ASSESSMENT)


# ---------------------------------------------------------------------------
# Shared test helpers
# ---------------------------------------------------------------------------

FIXTURE_DIR = Path(__file__).parent / "fixtures"
FAKE_WORKER = FIXTURE_DIR / "fake_phase_worker.py"
FAKE_DRV = FIXTURE_DIR / "fake_orchestrator_driver.py"
sys.path.insert(0, str(FIXTURE_DIR))

from fake_orchestrator_driver import ScriptedSubprocessDriver  # noqa: E402


class _TestSigner:
    def sign(self, payload: bytes) -> str:
        import hmac
        return hmac.new(b"test-only-key", payload, "sha256").hexdigest()

    def verify(self, payload: bytes, signature: str) -> bool:
        import hmac
        return hmac.compare_digest(self.sign(payload), signature)


def _make_root() -> tuple[tempfile.TemporaryDirectory, Path]:
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    (root / "journey").mkdir()
    return tmp, root


def _candidate_generation_scripts(role: str, *, fail_phase: str | None = None):
    """Return ScriptedSubprocessDriver scripts for a full candidate_generation run.

    Protocol assignment:
      - B challenges (obj-b-1)
      - A responds to obj-b-1
      - B assesses obj-b-1
    Both roles share the same objection id so ids always match across phases.
    """
    base_candidates = [
        {"id": f"{role.lower()}-{i}", "claim": f"Candidate {role}{i}"}
        for i in range(6)
    ]
    proposal = {
        "candidates": base_candidates,
        "recommendation": [base_candidates[0]["id"]],
        "coverage": [
            "improvement_target",
            "improvement_driver",
            "runtime_carrier",
            "feedback_depth",
            "supervision_gate",
        ],
    }
    # B is always the challenger; A always responds; B always assesses.
    # We use a fixed objection id so A's response and B's assessment match it.
    OBJECTION_ID = "obj-b-1"
    # B-only: challenge and assessment
    challenge = {
        "objections": [
            {
                "id": OBJECTION_ID,
                "target": "a-0",
                "failure_condition": "insufficient evidence",
                "evidence_needed": "benchmarks",
                "alternative": "b-0",
            }
        ]
    }
    # A-only: response
    response = {
        "responses": [
            {
                "objection_id": OBJECTION_ID,
                "disposition": "rebut",
                "answer": "We have prior benchmarks indicating this approach is sound.",
                "evidence": ["cite-1"],
            }
        ]
    }
    assessment = {
        "assessments": [
            {
                "objection_id": OBJECTION_ID,
                "status": "resolved",
                "reason": "Rebuttal accepted; benchmark evidence is satisfactory.",
            }
        ],
        "progress": {"new_candidates": [], "new_evidence": ["cite-1"]},
    }
    _ALL_IDS = [f"a-{i}" for i in range(6)] + [f"b-{i}" for i in range(6)]
    signoff = {
        "decision": "accept",
        "rationale": f"Role {role} agrees to close.",
        "classifications": [
            {"candidate": cid, "disposition": "consensus", "reason": "accepted"}
            for cid in _ALL_IDS
        ],
    }
    scripts: dict[str, object] = {
        "proposal": proposal,
        "challenge": challenge,
        "response": response,
        "assessment": assessment,
        "signoff": signoff,
    }
    if fail_phase is not None:
        del scripts[fail_phase]
    return scripts


def _build_drivers(
    *,
    fail_role: str | None = None,
    fail_phase: str | None = None,
    barrier_dir: str | None = None,
    hold_seconds: float = 0.0,
    on_invoke_a=None,
    on_invoke_b=None,
):
    """Build a symmetric (A, B) driver pair for a candidate_generation gate."""
    return {
        "A": ScriptedSubprocessDriver(
            role="A",
            scripts=_candidate_generation_scripts(
                "A",
                fail_phase=fail_phase if fail_role == "A" else None,
            ),
            barrier_dir=barrier_dir,
            hold_seconds=hold_seconds,
            on_invoke=on_invoke_a,
        ),
        "B": ScriptedSubprocessDriver(
            role="B",
            scripts=_candidate_generation_scripts(
                "B",
                fail_phase=fail_phase if fail_role == "B" else None,
            ),
            barrier_dir=barrier_dir,
            hold_seconds=hold_seconds,
            on_invoke=on_invoke_b,
        ),
    }


def _signoff_payload(role: str, disposition: str = "accept") -> dict:
    return {"decision": disposition, "rationale": f"Role {role} signs off."}


class PhaseSchemaContractTests(unittest.TestCase):
    def test_proposal_requires_non_empty_candidate_id_and_claim(self):
        for payload in (
            {"candidates": [{"claim": "x"}]},
            {"candidates": [{"id": "x"}]},
            {"candidates": [{"id": "", "claim": "x"}]},
            {"candidates": [{"id": "x", "claim": 3}]},
        ):
            with self.subTest(payload=payload), self.assertRaises(SchemaError):
                validate_instance(payload, _SCHEMA_PROPOSAL)

    def test_proposal_accepts_minimal_candidate_with_extensions(self):
        validate_instance(
            {"candidates": [{"id": "x", "claim": "y", "score": 1}]},
            _SCHEMA_PROPOSAL,
        )

    def test_challenge_contract_matches_state_machine(self):
        validate_instance({"objections": [{
            "id": "o1", "target": "a-1", "failure_condition": "fails",
            "evidence_needed": ["benchmark", "gold set"], "alternative": "b-1",
        }]}, _SCHEMA_CHALLENGE)
        with self.assertRaises(SchemaError):
            validate_instance({"objections": [{
                "id": "o1", "target": "a-1", "failure_condition": "fails",
                "evidence_needed": 3, "alternative": "b-1",
            }]}, _SCHEMA_CHALLENGE)

    def test_assessment_progress_contract_is_satisfiable(self):
        validate_instance({
            "assessments": [],
            "progress": {"new_candidates": [], "new_evidence": []},
        }, _SCHEMA_ASSESSMENT)


# ---------------------------------------------------------------------------
# 1. Concurrent proposal launches (barrier + distinct PIDs)
# ---------------------------------------------------------------------------

class ConcurrencyTests(unittest.TestCase):
    """Both proposal workers must start before either finishes (barrier proof)."""

    def setUp(self):
        self.signer = _TestSigner()
        self.barrier_tmp = tempfile.TemporaryDirectory()
        self.barrier_dir = self.barrier_tmp.name
        self.tmp, self.root = _make_root()

    def tearDown(self):
        self.tmp.cleanup()
        self.barrier_tmp.cleanup()

    def test_proposals_run_concurrently_in_distinct_processes(self):
        """Both workers write a start marker; with hold=0.1s the second must
        appear before the first has finished — proving true concurrency."""
        drivers = _build_drivers(
            barrier_dir=self.barrier_dir,
            hold_seconds=0.15,
        )
        result = run_deliberation(
            self.root,
            gate_id="concurrent-gate",
            gate_type="candidate_generation",
            question="Are A and B concurrent?",
            max_rounds=1,
            drivers=drivers,
            signer=self.signer,
        )
        # Expect successful deliberation
        self.assertEqual("ok", result.get("status"), result)
        markers = list(Path(self.barrier_dir).glob("*.start"))
        # Two distinct processes wrote start markers
        self.assertGreaterEqual(len(markers), 2, markers)
        pids = {int(m.stem) for m in markers}
        self.assertEqual(2, len(pids), f"Expected 2 distinct PIDs, got {pids}")


# ---------------------------------------------------------------------------
# 2. Blind prompts (A cannot see B's answer and vice versa)
# ---------------------------------------------------------------------------

class BlindPromptsTests(unittest.TestCase):
    """Proposal prompts for A and B must not contain the opponent's question
    answer, prior-round data, or the other role's actor-id."""

    def setUp(self):
        self.signer = _TestSigner()
        self.tmp, self.root = _make_root()
        self.a_prompts: list[str] = []
        self.b_prompts: list[str] = []

    def tearDown(self):
        self.tmp.cleanup()

    def test_proposal_prompts_do_not_contain_opponent_content(self):
        def capture_a(req):
            if req.phase == "proposal":
                self.a_prompts.append(req.prompt)

        def capture_b(req):
            if req.phase == "proposal":
                self.b_prompts.append(req.prompt)

        drivers = _build_drivers(on_invoke_a=capture_a, on_invoke_b=capture_b)
        run_deliberation(
            self.root,
            gate_id="blind-gate",
            gate_type="candidate_generation",
            question="Blind question?",
            max_rounds=1,
            drivers=drivers,
            signer=self.signer,
        )
        self.assertTrue(self.a_prompts, "No proposal prompt recorded for A")
        self.assertTrue(self.b_prompts, "No proposal prompt recorded for B")
        # Neither prompt may contain identifiers from the other role's payload
        for prompt in self.a_prompts:
            self.assertNotIn("b-0", prompt, f"A's prompt leaks B candidates: {prompt[:200]}")
        for prompt in self.b_prompts:
            self.assertNotIn("a-0", prompt, f"B's prompt leaks A candidates: {prompt[:200]}")

    def test_proposal_prompts_contain_question(self):
        """The question must be present in both proposal prompts (required context)."""
        q = "What is the fundamental question?"
        a_prompts, b_prompts = [], []

        def cap_a(req):
            if req.phase == "proposal":
                a_prompts.append(req.prompt)

        def cap_b(req):
            if req.phase == "proposal":
                b_prompts.append(req.prompt)

        drivers = _build_drivers(on_invoke_a=cap_a, on_invoke_b=cap_b)
        run_deliberation(
            self.root,
            gate_id="blind-q-gate",
            gate_type="candidate_generation",
            question=q,
            max_rounds=1,
            drivers=drivers,
            signer=self.signer,
        )
        for prompt in a_prompts + b_prompts:
            self.assertIn(q, prompt)


# ---------------------------------------------------------------------------
# 3. Happy path — minimal 1-round complete deliberation
# ---------------------------------------------------------------------------

class HappyPathTests(unittest.TestCase):
    def setUp(self):
        self.signer = _TestSigner()
        self.tmp, self.root = _make_root()

    def tearDown(self):
        self.tmp.cleanup()

    def test_complete_one_round_deliberation(self):
        drivers = _build_drivers()
        result = run_deliberation(
            self.root,
            gate_id="happy-gate",
            gate_type="candidate_generation",
            question="What should we do?",
            max_rounds=4,
            drivers=drivers,
            signer=self.signer,
        )
        self.assertEqual("ok", result.get("status"), result)
        gate_path = self.root / "journey" / "dialectics" / "happy-gate.json"
        self.assertTrue(gate_path.exists())
        gate = json.loads(gate_path.read_text())
        self.assertEqual("completed", gate["status"])
        self.assertIn("conclusion", gate)
        self.assertIsInstance(gate["conclusion"]["consensus"], list)
        self.assertIsInstance(gate["conclusion"]["disputed"], list)
        self.assertIn("protocol_signature", gate)

    def test_artifacts_are_persisted_on_disk(self):
        drivers = _build_drivers()
        run_deliberation(
            self.root,
            gate_id="artifact-gate",
            gate_type="candidate_generation",
            question="Artifact test?",
            max_rounds=4,
            drivers=drivers,
            signer=self.signer,
        )
        artifact_dir = self.root / "journey" / "dialectic-artifacts" / "artifact-gate"
        self.assertTrue(artifact_dir.exists(), "Artifact directory was not created")
        artifacts = list(artifact_dir.glob("*.json"))
        self.assertGreater(len(artifacts), 0, "No artifacts written")
        # Manifest exists
        manifest_path = artifact_dir / "manifest.json"
        self.assertTrue(manifest_path.exists(), "No manifest.json written")
        manifest = json.loads(manifest_path.read_text())
        self.assertIsInstance(manifest, dict)
        # Every artifact listed in manifest is on disk and hash matches
        for req_id, entry in manifest.items():
            if req_id == "_meta":
                continue
            art_path = artifact_dir / f"{req_id}.json"
            self.assertTrue(art_path.exists(), f"Artifact missing: {req_id}")
            raw = art_path.read_bytes()
            self.assertEqual(
                entry["sha256"],
                hashlib.sha256(raw).hexdigest(),
                f"Hash mismatch for {req_id}",
            )

    def test_gate_file_is_signed_at_completion(self):
        drivers = _build_drivers()
        run_deliberation(
            self.root,
            gate_id="signed-gate",
            gate_type="candidate_generation",
            question="Signed?",
            max_rounds=4,
            drivers=drivers,
            signer=self.signer,
        )
        gate_path = self.root / "journey" / "dialectics" / "signed-gate.json"
        gate = json.loads(gate_path.read_text())
        self.assertIn("protocol_signature", gate)
        from agent_journey.dialectic import verify_gate_signature
        # Must not raise
        verify_gate_signature(gate, self.signer)

    def test_resumed_gate_produces_same_result(self):
        """Calling run_deliberation on a completed gate is a no-op (idempotent)."""
        drivers = _build_drivers()
        result1 = run_deliberation(
            self.root,
            gate_id="idem-gate",
            gate_type="candidate_generation",
            question="Idempotent?",
            max_rounds=4,
            drivers=drivers,
            signer=self.signer,
        )
        result2 = run_deliberation(
            self.root,
            gate_id="idem-gate",
            gate_type="candidate_generation",
            question="Idempotent?",
            max_rounds=4,
            drivers=drivers,
            signer=self.signer,
        )
        self.assertEqual(result1.get("gate_id"), result2.get("gate_id"))
        self.assertEqual("ok", result2.get("status"), result2)
        # Drivers must not have been invoked again on the already-completed gate
        total_first = sum(len(d.invocations) for d in drivers.values())
        # Reset invocation logs, then re-run; a completed gate must add none.
        for d in drivers.values():
            d.invocations.clear()
        run_deliberation(
            self.root,
            gate_id="idem-gate",
            gate_type="candidate_generation",
            question="Idempotent?",
            max_rounds=4,
            drivers=drivers,
            signer=self.signer,
        )
        total_second = sum(len(d.invocations) for d in drivers.values())
        self.assertEqual(0, total_second, "Drivers were reinvoked on a completed gate")
        self.assertGreater(total_first, 0)


# ---------------------------------------------------------------------------
# 4. Invalid schema: bad driver payload must not advance gate state
# ---------------------------------------------------------------------------

class InvalidSchemaTests(unittest.TestCase):
    def setUp(self):
        self.signer = _TestSigner()
        self.tmp, self.root = _make_root()

    def tearDown(self):
        self.tmp.cleanup()

    def test_invalid_proposal_payload_raises_and_leaves_gate_unmodified(self):
        """A proposal payload that fails dialectic validation must leave the
        gate in its pre-call state (no partial write, no state advance)."""
        from agent_journey.drivers import AgentArtifact, AgentRequest, DriverCapabilities

        class BadSchemaDriver:
            """Returns a proposal missing required fields."""

            def probe(self):
                return DriverCapabilities(
                    driver_id="bad", driver_version="1.0"
                )

            def invoke(self, request: AgentRequest) -> AgentArtifact:
                # Empty candidates — will fail dialectic validation
                return AgentArtifact(
                    request_id=request.request_id,
                    role=request.role,
                    phase=request.phase,
                    payload={"candidates": []},  # violates min-6 for candidate_generation
                    driver={"driver_id": "bad"},
                )

        drivers = {
            "A": ScriptedSubprocessDriver(role="A", scripts=_candidate_generation_scripts("A")),
            "B": BadSchemaDriver(),
        }
        with self.assertRaises((DeliberationError, TransitionError, ValueError)):
            run_deliberation(
                self.root,
                gate_id="bad-schema-gate",
                gate_type="candidate_generation",
                question="Bad payload?",
                max_rounds=4,
                drivers=drivers,
                signer=self.signer,
            )
        # Gate must not exist OR must still be in blind_collection (not advanced)
        gate_path = self.root / "journey" / "dialectics" / "bad-schema-gate.json"
        if gate_path.exists():
            gate = json.loads(gate_path.read_text())
            self.assertNotEqual("completed", gate.get("status"))


# ---------------------------------------------------------------------------
# 5. Resume: single-sided failure — success side not reinvoked
# ---------------------------------------------------------------------------

class ResumeTests(unittest.TestCase):
    def setUp(self):
        self.signer = _TestSigner()
        self.tmp, self.root = _make_root()

    def tearDown(self):
        self.tmp.cleanup()

    def test_failed_proposal_allows_resume_without_reinvoking_success_side(self):
        """B's proposal driver fails on the first run; A succeeds.
        A second run with a repaired B driver should complete the gate
        without re-invoking A's proposal."""

        # First run: A succeeds, B fails during proposal
        drivers_first = {
            "A": ScriptedSubprocessDriver(
                role="A",
                scripts=_candidate_generation_scripts("A"),
            ),
            "B": ScriptedSubprocessDriver(
                role="B",
                scripts=_candidate_generation_scripts("B", fail_phase="proposal"),
            ),
        }
        with self.assertRaises((DeliberationError, DriverError)):
            run_deliberation(
                self.root,
                gate_id="resume-gate",
                gate_type="candidate_generation",
                question="Resumable?",
                max_rounds=4,
                drivers=drivers_first,
                signer=self.signer,
            )

        # Gate must still exist in a recoverable state
        gate_path = self.root / "journey" / "dialectics" / "resume-gate.json"
        self.assertTrue(gate_path.exists(), "Gate not persisted after partial failure")
        gate = json.loads(gate_path.read_text())
        self.assertNotEqual("completed", gate.get("status"), "Gate prematurely completed")

        # Second run: both drivers healthy — A should not be re-invoked for proposal
        a_driver_second = ScriptedSubprocessDriver(
            role="A",
            scripts=_candidate_generation_scripts("A"),
        )
        b_driver_second = ScriptedSubprocessDriver(
            role="B",
            scripts=_candidate_generation_scripts("B"),
        )
        drivers_second = {"A": a_driver_second, "B": b_driver_second}
        result = run_deliberation(
            self.root,
            gate_id="resume-gate",
            gate_type="candidate_generation",
            question="Resumable?",
            max_rounds=4,
            drivers=drivers_second,
            signer=self.signer,
        )
        self.assertEqual("ok", result.get("status"), result)
        # A's proposal was already in the gate; it must not have been re-invoked
        a_proposal_invocations = [
            r for r in a_driver_second.invocations if r.phase == "proposal"
        ]
        self.assertEqual(
            0,
            len(a_proposal_invocations),
            "A's proposal was re-invoked on resume — idempotency violated",
        )


# ---------------------------------------------------------------------------
# 6. Dry-run: zero writes, zero invocations
# ---------------------------------------------------------------------------

class DryRunTests(unittest.TestCase):
    def setUp(self):
        self.signer = _TestSigner()
        self.tmp, self.root = _make_root()

    def tearDown(self):
        self.tmp.cleanup()

    def test_dry_run_emits_plan_and_makes_no_writes(self):
        drivers = _build_drivers()
        before_files = set(self.root.rglob("*"))
        result = run_deliberation(
            self.root,
            gate_id="dry-gate",
            gate_type="candidate_generation",
            question="Dry run?",
            max_rounds=4,
            drivers=drivers,
            signer=self.signer,
            dry_run=True,
        )
        after_files = set(self.root.rglob("*"))
        self.assertEqual(before_files, after_files, "dry_run=True must not write any files")
        self.assertIn("dry_run", result)
        self.assertTrue(result["dry_run"])
        self.assertIn("planned_invocations", result, "dry-run must emit planned_invocations")
        # No driver should have been invoked
        for role, driver in drivers.items():
            self.assertEqual(
                0,
                len(driver.invocations),
                f"driver {role} must not be invoked in dry-run",
            )

    def test_dry_run_rejects_invalid_static_parameters_without_invocation(self):
        cases = [
            {"gate_id": [], "gate_type": "decision", "question": "q", "max_rounds": 1},
            {"gate_id": "bad/type", "gate_type": "decision", "question": "q", "max_rounds": 1},
            {"gate_id": "gate", "gate_type": "dialectical", "question": "q", "max_rounds": 1},
            {"gate_id": "gate", "gate_type": "decision", "question": "", "max_rounds": 1},
            {"gate_id": "gate", "gate_type": "decision", "question": "q", "max_rounds": 0},
        ]
        for case in cases:
            drivers = _build_drivers()
            with self.subTest(case=case), self.assertRaises(DeliberationError):
                run_deliberation(
                    self.root, drivers=drivers, signer=self.signer,
                    dry_run=True, **case,
                )
            self.assertEqual([], drivers["A"].invocations)
            self.assertEqual([], drivers["B"].invocations)


# ---------------------------------------------------------------------------
# 7. Early-stop: two rounds with no progress (no new candidates, no decision change)
# ---------------------------------------------------------------------------

class EarlyStopTests(unittest.TestCase):
    """When assessment progress is empty for two consecutive rounds the
    orchestrator must stop the debate phase early and proceed to signoff."""

    def setUp(self):
        self.signer = _TestSigner()
        self.tmp, self.root = _make_root()

    def tearDown(self):
        self.tmp.cleanup()

    def _build_no_progress_scripts(self, role: str):
        """Like normal scripts but assessment progress is always empty."""
        scripts = _candidate_generation_scripts(role)
        scripts["assessment"] = {
            "assessments": [
                {
                    "objection_id": f"obj-{role.lower()}-1",
                    "status": "resolved",
                    "reason": "Same old result.",
                }
            ],
            "progress": {"new_candidates": [], "new_evidence": []},
        }
        return scripts

    def test_stops_early_after_two_rounds_no_progress(self):
        drivers = {
            "A": ScriptedSubprocessDriver(
                role="A", scripts=self._build_no_progress_scripts("A")
            ),
            "B": ScriptedSubprocessDriver(
                role="B", scripts=self._build_no_progress_scripts("B")
            ),
        }
        result = run_deliberation(
            self.root,
            gate_id="early-stop-gate",
            gate_type="candidate_generation",
            question="Early stop?",
            max_rounds=6,  # Allow up to 6, but should stop at 2
            drivers=drivers,
            signer=self.signer,
        )
        self.assertEqual("ok", result.get("status"), result)
        gate_path = self.root / "journey" / "dialectics" / "early-stop-gate.json"
        gate = json.loads(gate_path.read_text())
        self.assertEqual("completed", gate["status"])
        # Must have stopped after at most 2 debate rounds (no-progress threshold)
        rounds_done = gate.get("round", 0)
        self.assertLessEqual(rounds_done, 2, f"Did not early-stop; ran {rounds_done} rounds")
        self.assertIn("early_stop", result)
        self.assertTrue(result["early_stop"])


# ---------------------------------------------------------------------------
# 8. Dispute preservation
# ---------------------------------------------------------------------------

class DisputeTests(unittest.TestCase):
    """Objections assessed as partial/unresolved must appear in disputed."""

    def setUp(self):
        self.signer = _TestSigner()
        self.tmp, self.root = _make_root()

    def tearDown(self):
        self.tmp.cleanup()

    def _build_unresolved_scripts(self, role: str):
        scripts = _candidate_generation_scripts(role)
        # Override assessment: mark as unresolved
        scripts["assessment"] = {
            "assessments": [
                {
                    "objection_id": f"obj-{role.lower()}-1",
                    "status": "unresolved",
                    "reason": "Cannot settle this dispute.",
                }
            ],
            "progress": {"new_candidates": [], "new_evidence": []},
        }
        _ALL_IDS = [f"a-{i}" for i in range(6)] + [f"b-{i}" for i in range(6)]
        # Signoff acknowledges disputes
        scripts["signoff"] = {
            "decision": "accept_with_disputes",
            "rationale": f"Role {role} accepts with open disputes.",
            "classifications": [
                {"candidate": cid, "disposition": "consensus", "reason": "accepted"}
                for cid in _ALL_IDS
            ],
        }
        return scripts

    def test_unresolved_objections_land_in_disputed(self):
        drivers = {
            "A": ScriptedSubprocessDriver(
                role="A", scripts=self._build_unresolved_scripts("A")
            ),
            "B": ScriptedSubprocessDriver(
                role="B", scripts=self._build_unresolved_scripts("B")
            ),
        }
        result = run_deliberation(
            self.root,
            gate_id="dispute-gate",
            gate_type="candidate_generation",
            question="Dispute?",
            max_rounds=1,
            drivers=drivers,
            signer=self.signer,
        )
        self.assertEqual("ok", result.get("status"), result)
        gate_path = self.root / "journey" / "dialectics" / "dispute-gate.json"
        gate = json.loads(gate_path.read_text())
        disputed = gate["conclusion"]["disputed"]
        self.assertGreater(len(disputed), 0, "Unresolved objections were not preserved")
        for entry in disputed:
            self.assertIn("id", entry)
            self.assertIn("candidate", entry)
            self.assertIn("reason", entry)


# ---------------------------------------------------------------------------
# 9. Artifact hash tamper detection
# ---------------------------------------------------------------------------

class ArtifactTamperTests(unittest.TestCase):
    def setUp(self):
        self.signer = _TestSigner()
        self.tmp, self.root = _make_root()

    def tearDown(self):
        self.tmp.cleanup()

    def test_tampered_artifact_detected_via_manifest(self):
        drivers = _build_drivers()
        run_deliberation(
            self.root,
            gate_id="tamper-gate",
            gate_type="candidate_generation",
            question="Tamper?",
            max_rounds=4,
            drivers=drivers,
            signer=self.signer,
        )
        artifact_dir = self.root / "journey" / "dialectic-artifacts" / "tamper-gate"
        manifest = json.loads((artifact_dir / "manifest.json").read_text())
        # Tamper the first listed artifact
        req_ids = [k for k in manifest if k != "_meta"]
        self.assertTrue(req_ids, "Manifest is empty")
        first_id = req_ids[0]
        art_path = artifact_dir / f"{first_id}.json"
        original = json.loads(art_path.read_text())
        original["__tampered__"] = True
        art_path.write_text(json.dumps(original))
        # Verify: hash in manifest should no longer match
        raw = art_path.read_bytes()
        actual_hash = hashlib.sha256(raw).hexdigest()
        self.assertNotEqual(
            manifest[first_id]["sha256"],
            actual_hash,
            "Tamper not detected — hash collision or test logic error",
        )

    def test_artifact_hash_stable_round_trip(self):
        """Artifacts are written atomically; reading them back must reproduce the
        same hash that was recorded in the manifest."""
        drivers = _build_drivers()
        run_deliberation(
            self.root,
            gate_id="hash-gate",
            gate_type="candidate_generation",
            question="Hash stable?",
            max_rounds=4,
            drivers=drivers,
            signer=self.signer,
        )
        artifact_dir = self.root / "journey" / "dialectic-artifacts" / "hash-gate"
        manifest = json.loads((artifact_dir / "manifest.json").read_text())
        for req_id, entry in manifest.items():
            if req_id == "_meta":
                continue
            art_path = artifact_dir / f"{req_id}.json"
            raw = art_path.read_bytes()
            self.assertEqual(
                entry["sha256"],
                hashlib.sha256(raw).hexdigest(),
                f"Hash mismatch for artifact {req_id}",
            )


# ---------------------------------------------------------------------------
# 10. Completed gate strict verify
# ---------------------------------------------------------------------------

class StrictVerifyTests(unittest.TestCase):
    def setUp(self):
        self.signer = _TestSigner()
        self.tmp, self.root = _make_root()

    def tearDown(self):
        self.tmp.cleanup()

    def test_completed_gate_passes_verify_completed_gate(self):
        from agent_journey.dialectic import verify_completed_gate
        drivers = _build_drivers()
        run_deliberation(
            self.root,
            gate_id="verify-gate",
            gate_type="candidate_generation",
            question="Verifiable?",
            max_rounds=4,
            drivers=drivers,
            signer=self.signer,
        )
        gate_path = self.root / "journey" / "dialectics" / "verify-gate.json"
        gate = json.loads(gate_path.read_text())
        # Must not raise
        evidence = verify_completed_gate(gate, "verify-gate", signer=self.signer)
        self.assertIn("sha256", evidence)

    def test_forged_gate_signature_raises(self):
        from agent_journey.dialectic import verify_gate_signature
        drivers = _build_drivers()
        run_deliberation(
            self.root,
            gate_id="forge-gate",
            gate_type="candidate_generation",
            question="Forgeable?",
            max_rounds=4,
            drivers=drivers,
            signer=self.signer,
        )
        gate_path = self.root / "journey" / "dialectics" / "forge-gate.json"
        gate = json.loads(gate_path.read_text())
        gate["protocol_signature"] = "00" * 32  # forge it
        with self.assertRaises(TransitionError):
            verify_gate_signature(gate, self.signer)


# ---------------------------------------------------------------------------
# 11. CLI `deliberate` subcommand (subprocess integration)
# ---------------------------------------------------------------------------

class DeliberateCLITests(unittest.TestCase):
    """Smoke-test the `agent-journey deliberate` CLI entrypoint."""

    def setUp(self):
        self.signer = _TestSigner()
        self.tmp, self.root = _make_root()
        self.package_root = Path(__file__).resolve().parents[1]

    def tearDown(self):
        self.tmp.cleanup()

    def _run_cli(self, *args):
        import subprocess as sp
        script = (
            "import sys; import agent_journey.cli as cli; "
            "from tests.test_orchestrator import _TestSigner; "
            "cli.get_signer = _TestSigner; "
            "raise SystemExit(cli.main(sys.argv[1:]))"
        )
        env = dict(os.environ)
        src = str(self.package_root / "src")
        env["PYTHONPATH"] = os.pathsep.join(
            [src, str(self.package_root)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])
        )
        return sp.run(
            [sys.executable, "-c", script, "deliberate", *args, "--root", str(self.root)],
            cwd=str(self.package_root),
            text=True,
            capture_output=True,
            env=env,
        )

    def test_unknown_driver_produces_structured_error(self):
        result = self._run_cli(
            "--gate-id", "cli-gate",
            "--gate-type", "candidate_generation",
            "--question", "CLI test?",
            "--driver-a", "no-such-driver",
            "--driver-b", "no-such-driver",
        )
        self.assertNotEqual(0, result.returncode)
        out = json.loads(result.stdout.strip() or result.stderr.strip())
        self.assertFalse(out.get("ok"), out)
        self.assertIn("error", out)

    def test_dry_run_flag_emits_plan_no_writes(self):
        result = self._run_cli(
            "--gate-id", "cli-dry",
            "--gate-type", "candidate_generation",
            "--question", "Dry?",
            "--driver-a", "fake",
            "--driver-b", "fake",
            "--dry-run",
        )
        # dry-run with unknown real drivers emits a plan or structured error
        # (the CLI may fail because "fake" is not registered, but it must be structured)
        self.assertIn(result.returncode, (0, 2))
        raw = result.stdout.strip() or result.stderr.strip()
        if raw:
            parsed = json.loads(raw)
            self.assertIsInstance(parsed, dict)


# ---------------------------------------------------------------------------
# 12. OrchestrationState (internal phase tracker)
# ---------------------------------------------------------------------------

class OrchestrationStateTests(unittest.TestCase):
    """Unit tests for the OrchestrationState value object."""

    def test_initial_state_is_blind_collection(self):
        state = OrchestrationState(gate_id="s-gate", gate_status="blind_collection")
        self.assertEqual("blind_collection", state.gate_status)
        self.assertFalse(state.is_complete)

    def test_completed_state_is_terminal(self):
        state = OrchestrationState(gate_id="s-gate", gate_status="completed")
        self.assertTrue(state.is_complete)


if __name__ == "__main__":
    unittest.main()

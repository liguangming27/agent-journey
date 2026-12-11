import json
import os as _os
import sys
sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))
import subprocess
import tempfile
import unittest
from pathlib import Path

from agent_journey.core import TransitionError
from agent_journey.dialectic import (
    add_assessment, add_challenge, add_response, close_gate, dialectic_evidence,
    new_gate, reveal_gate, sign_gate, submit_blind, verify_completed_gate,
)


class DialecticCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "journey").mkdir()
        self.package_root = Path(__file__).resolve().parents[1]
        self.signer = _TestSigner()

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args):
        script = (
            "import sys; import agent_journey.cli as cli; "
            "from tests.test_dialectic import _TestSigner; "
            "cli.get_signer = _TestSigner; "
            "raise SystemExit(cli.main(sys.argv[1:]))"
        )
        env = dict(_os.environ)
        src = str(self.package_root / "src")
        env["PYTHONPATH"] = _os.pathsep.join(
            [src, str(self.package_root)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])
        )
        return subprocess.run(
            [sys.executable, "-c", script, "dialectic", *args, "--root", str(self.root)],
            cwd=self.package_root,
            text=True,
            capture_output=True,
            env=env,
        )

    def write_submission(self, name, payload):
        path = self.root / name
        path.write_text(json.dumps(payload, ensure_ascii=False))
        return path

    def test_init_collects_blind_submissions_before_reveal(self):
        created = self.run_cli(
            "init", "DG-1", "candidate_generation", "Which paths should be explored?",
            "--max-rounds", "4",
        )
        self.assertEqual(0, created.returncode, created.stdout + created.stderr)

        proposal_a = self.write_submission("a.json", {
            "candidates": [{"id": f"a-{i}", "claim": f"Candidate A{i}"} for i in range(6)],
            "recommendation": ["rules"],
            "coverage": ["improvement_target", "improvement_driver", "runtime_carrier",
                         "feedback_depth", "supervision_gate"],
        })
        proposal_b = self.write_submission("b.json", {
            "candidates": [{"id": f"b-{i}", "claim": f"Candidate B{i}"} for i in range(5)] +
                          [{"id": "rsi", "claim": "Improve the improvement process"}],
            "recommendation": ["rsi"],
            "coverage": ["improvement_target", "improvement_driver", "runtime_carrier",
                         "feedback_depth", "supervision_gate"],
        })
        submitted_a = self.run_cli("submit", "DG-1", "A", "--actor-id", "agent-a", "--input", str(proposal_a))
        self.assertEqual(0, submitted_a.returncode, submitted_a.stdout + submitted_a.stderr)
        state_after_a = json.loads((self.root / "journey" / "dialectics" / "DG-1.json").read_text())
        self.assertEqual("blind_collection", state_after_a["status"])
        self.assertNotIn("B", state_after_a["submissions"])

        submitted_b = self.run_cli("submit", "DG-1", "B", "--actor-id", "agent-b", "--input", str(proposal_b))
        self.assertEqual(0, submitted_b.returncode, submitted_b.stdout + submitted_b.stderr)
        revealed = self.run_cli("reveal", "DG-1")
        self.assertEqual(0, revealed.returncode, revealed.stdout + revealed.stderr)
        state = json.loads((self.root / "journey" / "dialectics" / "DG-1.json").read_text())
        self.assertEqual("debating", state["status"])
        self.assertEqual({"A", "B"}, set(state["submissions"]))
        self.assertEqual("rsi", state["submissions"]["B"]["candidates"][-1]["id"])

    def test_candidate_generation_requires_six_families_and_orthogonal_coverage(self):
        self.assertEqual(0, self.run_cli(
            "init", "DG-1", "candidate_generation", "Find paths",
        ).returncode)
        weak = self.write_submission("weak.json", {
            "candidates": [{"id": "only", "claim": "Only one idea"}],
            "coverage": ["feedback_depth"],
        })
        result = self.run_cli("submit", "DG-1", "A", "--actor-id", "agent-a", "--input", str(weak))
        self.assertEqual(2, result.returncode)
        self.assertIn("at least 6", json.loads(result.stdout)["error"])

    def test_reveal_rejects_missing_blind_submission_without_writes(self):
        self.assertEqual(0, self.run_cli("init", "DG-1", "selection", "Select a path").returncode)
        before = (self.root / "journey" / "dialectics" / "DG-1.json").read_bytes()
        result = self.run_cli("reveal", "DG-1")
        self.assertEqual(2, result.returncode)
        self.assertEqual(before, (self.root / "journey" / "dialectics" / "DG-1.json").read_bytes())

    def prepare_revealed_gate(self, max_rounds=4):
        self.assertEqual(0, self.run_cli(
            "init", "DG-1", "selection", "Select a path", "--max-rounds", str(max_rounds),
        ).returncode)
        for role, candidate in (("A", "rules"), ("B", "rsi")):
            path = self.write_submission(f"{role}.json", {
                "candidates": [{"id": candidate, "claim": f"Choose {candidate}"}],
                "recommendation": [candidate],
                "coverage": ["feedback_depth"],
            })
            self.assertEqual(0, self.run_cli(
                "submit", "DG-1", role, "--actor-id", f"agent-{role.lower()}", "--input", str(path),
            ).returncode)
        self.assertEqual(0, self.run_cli("reveal", "DG-1").returncode)

    def test_debate_round_enforces_challenge_response_assessment_order(self):
        self.prepare_revealed_gate()
        challenge = self.write_submission("challenge.json", {"objections": [{
            "id": "O1", "target": "rules", "failure_condition": "Rules cannot adapt",
            "evidence_needed": "Drift measurements", "alternative": "rsi",
        }]})
        response = self.write_submission("response.json", {"responses": [{
            "objection_id": "O1", "disposition": "accept", "answer": "Add an adaptive controller",
            "evidence": ["offline drift study"],
        }]})
        assessment = self.write_submission("assessment.json", {"assessments": [{
            "objection_id": "O1", "status": "partial", "reason": "No online evidence yet",
        }], "progress": {"new_candidates": ["adaptive-controller"], "new_evidence": []}})

        self.assertEqual(0, self.run_cli("challenge", "DG-1", "--input", str(challenge)).returncode)
        duplicate = self.run_cli("challenge", "DG-1", "--input", str(challenge))
        self.assertEqual(2, duplicate.returncode)
        self.assertEqual(0, self.run_cli("respond", "DG-1", "--input", str(response)).returncode)
        self.assertEqual(0, self.run_cli("assess", "DG-1", "--input", str(assessment)).returncode)
        state = json.loads((self.root / "journey" / "dialectics" / "DG-1.json").read_text())
        self.assertEqual(1, state["round"])
        self.assertEqual("partial", state["rounds"][0]["assessment"]["assessments"][0]["status"])

    def test_round_limit_stops_further_challenges(self):
        self.prepare_revealed_gate(max_rounds=1)
        challenge = self.write_submission("challenge.json", {"objections": [{
            "id": "O1", "target": "rules", "failure_condition": "fails",
            "evidence_needed": "test", "alternative": "rsi",
        }]})
        response = self.write_submission("response.json", {"responses": [{
            "objection_id": "O1", "disposition": "rebut", "answer": "Evidence disagrees", "evidence": ["E1"],
        }]})
        assessment = self.write_submission("assessment.json", {"assessments": [{
            "objection_id": "O1", "status": "unresolved", "reason": "Evidence remains disputed",
        }], "progress": {"new_candidates": [], "new_evidence": ["E1"]}})
        self.assertEqual(0, self.run_cli("challenge", "DG-1", "--input", str(challenge)).returncode)
        self.assertEqual(0, self.run_cli("respond", "DG-1", "--input", str(response)).returncode)
        self.assertEqual(0, self.run_cli("assess", "DG-1", "--input", str(assessment)).returncode)
        blocked = self.run_cli("challenge", "DG-1", "--input", str(challenge))
        self.assertEqual(2, blocked.returncode)
        self.assertIn("round limit", json.loads(blocked.stdout)["error"])

    def test_close_preserves_unresolved_objections_and_requires_two_signoffs(self):
        self.prepare_revealed_gate(max_rounds=1)
        challenge = self.write_submission("challenge.json", {"objections": [{
            "id": "O1", "target": "rules", "failure_condition": "fails under drift",
            "evidence_needed": "online test", "alternative": "rsi",
        }]})
        response = self.write_submission("response.json", {"responses": [{
            "objection_id": "O1", "disposition": "unknown", "answer": "Needs production evidence", "evidence": [],
        }]})
        assessment = self.write_submission("assessment.json", {"assessments": [{
            "objection_id": "O1", "status": "unresolved", "reason": "No production evidence",
        }], "progress": {"new_candidates": ["rsi"], "new_evidence": []}})
        for command, path in (("challenge", challenge), ("respond", response), ("assess", assessment)):
            self.assertEqual(0, self.run_cli(command, "DG-1", "--input", str(path)).returncode)

        invalid = self.write_submission("invalid-close.json", {
            "consensus": ["rules"], "disputed": [], "rejected": ["rsi"], "deferred": [],
            "signoffs": {"A": "accept", "B": "accept"}, "rationale": "done",
        })
        rejected = self.run_cli("close", "DG-1", "--input", str(invalid))
        self.assertEqual(2, rejected.returncode)
        self.assertIn("unresolved objection O1", json.loads(rejected.stdout)["error"])

        valid = self.write_submission("valid-close.json", {
            "consensus": ["rules"],
            "disputed": [{"id": "O1", "candidate": "rsi", "reason": "No production evidence"}],
            "rejected": [], "deferred": [],
            "signoffs": {"A": "accept_with_disputes", "B": "accept_with_disputes"},
            "rationale": "Round limit reached; preserve RSI for execution.",
        })
        closed = self.run_cli("close", "DG-1", "--input", str(valid))
        self.assertEqual(0, closed.returncode, closed.stdout + closed.stderr)
        state = json.loads((self.root / "journey" / "dialectics" / "DG-1.json").read_text())
        self.assertEqual("completed", state["status"])
        self.assertIn("sha256", state["completion_evidence"])
        self.assertEqual("O1", state["conclusion"]["disputed"][0]["id"])

    def test_close_requires_at_least_one_completed_adversarial_round(self):
        self.prepare_revealed_gate()
        conclusion = self.write_submission("close.json", {
            "consensus": ["rules"], "disputed": [], "rejected": ["rsi"],
            "signoffs": {"A": "accept", "B": "accept"}, "rationale": "A wins",
        })
        result = self.run_cli("close", "DG-1", "--input", str(conclusion))
        self.assertEqual(2, result.returncode)
        self.assertIn("at least one completed adversarial round", json.loads(result.stdout)["error"])

    def test_same_actor_cannot_submit_as_both_agents(self):
        self.assertEqual(0, self.run_cli("init", "DG-1", "selection", "Choose").returncode)
        for role in ("A", "B"):
            payload = self.write_submission(f"{role}.json", {
                "candidates": [{"id": role.lower(), "claim": role}],
            })
            result = self.run_cli("submit", "DG-1", role, "--actor-id", "same-agent", "--input", str(payload))
            if role == "A":
                self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            else:
                self.assertEqual(2, result.returncode)
                self.assertIn("independent actors", json.loads(result.stdout)["error"])

    def test_close_requires_every_generated_candidate_to_be_accounted_for(self):
        self.prepare_revealed_gate()
        challenge = self.write_submission("challenge.json", {"objections": [{
            "id": "O1", "target": "rules", "failure_condition": "fails",
            "evidence_needed": "test", "alternative": "rsi",
        }]})
        response = self.write_submission("response.json", {"responses": [{
            "objection_id": "O1", "disposition": "rebut", "answer": "test", "evidence": ["E1"],
        }]})
        assessment = self.write_submission("assessment.json", {"assessments": [{
            "objection_id": "O1", "status": "resolved", "reason": "Evidence is adequate",
        }], "progress": {"new_candidates": [], "new_evidence": ["E1"]}})
        for command, path in (("challenge", challenge), ("respond", response), ("assess", assessment)):
            self.assertEqual(0, self.run_cli(command, "DG-1", "--input", str(path)).returncode)
        incomplete = self.write_submission("incomplete-close.json", {
            "consensus": ["rules"], "disputed": [], "rejected": [], "deferred": [],
            "signoffs": {"A": "accept", "B": "accept"}, "rationale": "done",
        })
        result = self.run_cli("close", "DG-1", "--input", str(incomplete))
        self.assertEqual(2, result.returncode)
        self.assertIn("account for every generated candidate", json.loads(result.stdout)["error"])

    def test_forged_completed_gate_cannot_self_sign_protocol_bypass(self):
        forged = {
            "schema": "journey-dialectic/v1", "gate_id": "DG-FORGED",
            "gate_type": "decision", "question": "Choose", "status": "completed",
            "max_rounds": 4, "round": 0, "actors": {"A": "same", "B": "same"},
            "submissions": {"A": {"candidates": [{"id": "x", "claim": "X"}]},
                            "B": {"candidates": [{"id": "y", "claim": "Y"}]}},
            "rounds": [],
            "conclusion": {"consensus": ["x"], "disputed": [], "rejected": [], "deferred": [],
                           "signoffs": {"A": "accept"}, "rationale": "forged"},
        }
        forged["completion_evidence"] = dialectic_evidence(forged)
        with self.assertRaises(TransitionError):
            verify_completed_gate(forged, "DG-FORGED", signer=self.signer)

    def test_close_rejects_open_final_round(self):
        gate = self._completed_round_gate()
        gate = add_challenge(gate, {"objections": [{
            "id": "O2", "target": "a", "failure_condition": "new failure",
            "evidence_needed": "E2", "alternative": "b",
        }]})
        with self.assertRaisesRegex(TransitionError, "incomplete"):
            close_gate(gate, self._complete_conclusion(), signer=self.signer)

    def test_duplicate_response_and_assessment_ids_are_rejected(self):
        gate = self._revealed_library_gate()
        gate = add_challenge(gate, {"objections": [{
            "id": "O1", "target": "a", "failure_condition": "fails",
            "evidence_needed": "E1", "alternative": "b",
        }]})
        duplicate = {"objection_id": "O1", "disposition": "rebut", "answer": "answer", "evidence": []}
        with self.assertRaisesRegex(TransitionError, "exactly once"):
            add_response(gate, {"responses": [duplicate, duplicate]})
        gate = add_response(gate, {"responses": [duplicate]})
        assessment = {"objection_id": "O1", "status": "resolved", "reason": "done"}
        with self.assertRaisesRegex(TransitionError, "exactly once"):
            add_assessment(gate, {"assessments": [assessment, assessment],
                                  "progress": {"new_candidates": [], "new_evidence": []}})

    def test_actor_ids_are_normalized_before_independence_check(self):
        gate = new_gate("DG", "selection", "Choose", signer=self.signer)
        gate = submit_blind(gate, "A", "agent", {"candidates": [{"id": "a", "claim": "A"}]})
        with self.assertRaisesRegex(TransitionError, "independent"):
            submit_blind(gate, "B", " agent ", {"candidates": [{"id": "b", "claim": "B"}]})

    def test_duplicate_candidate_ids_are_rejected(self):
        gate = new_gate("DG", "selection", "Choose", signer=self.signer)
        with self.assertRaisesRegex(TransitionError, "candidate ids"):
            submit_blind(gate, "A", "agent-a", {"candidates": [
                {"id": "same", "claim": "first"},
                {"id": "same", "claim": "second"},
            ]})

    def test_candidate_ids_must_be_unique_across_roles(self):
        gate = new_gate("DG", "selection", "Choose", signer=self.signer)
        gate = submit_blind(
            gate, "A", "agent-a", {"candidates": [{"id": "same", "claim": "A"}]}
        )
        with self.assertRaisesRegex(TransitionError, "candidate ids"):
            submit_blind(
                gate, "B", "agent-b", {"candidates": [{"id": "same", "claim": "B"}]}
            )

    def test_candidate_ids_are_trimmed_before_storage(self):
        gate = new_gate("DG", "selection", "Choose", signer=self.signer)
        gate = submit_blind(
            gate, "A", "agent-a", {"candidates": [{"id": " a ", "claim": "A"}]}
        )
        self.assertEqual("a", gate["submissions"]["A"]["candidates"][0]["id"])


    def test_challenge_accepts_evidence_list_and_multiple_targets(self):
        gate = self._revealed_library_gate()
        updated = add_challenge(gate, {"objections": [{
            "id": "O1", "target": "a, b", "failure_condition": "fails",
            "evidence_needed": ["E1", "E2"], "alternative": "b",
        }]})
        objection = updated["rounds"][-1]["challenge"]["objections"][0]
        self.assertEqual("a, b", objection["target"])
        self.assertEqual(["E1", "E2"], objection["evidence_needed"])

    def test_challenge_preserves_unknown_target_for_backward_compatible_replay(self):
        gate = self._revealed_library_gate()
        updated = add_challenge(gate, {"objections": [{
            "id": "O1", "target": "future-candidate", "failure_condition": "fails",
            "evidence_needed": "E1", "alternative": "b",
        }]})
        self.assertEqual(
            "future-candidate",
            updated["rounds"][-1]["challenge"]["objections"][0]["target"],
        )

    def test_malformed_response_is_structured_error(self):
        gate = self._revealed_library_gate()
        gate = add_challenge(gate, {"objections": [{
            "id": "O1", "target": "a", "failure_condition": "fails",
            "evidence_needed": "E1", "alternative": "b",
        }]})
        with self.assertRaisesRegex(TransitionError, "object"):
            add_response(gate, {"responses": ["oops"]})

    def test_close_rejects_phantom_candidate_and_hollow_dispute(self):
        gate = self._completed_round_gate(status="partial")
        phantom = self._complete_conclusion()
        phantom["deferred"].append("phantom")
        with self.assertRaisesRegex(TransitionError, "unknown candidate"):
            close_gate(gate, phantom, signer=self.signer)
        hollow = self._complete_conclusion()
        hollow["disputed"] = [{"id": "O1"}]
        with self.assertRaisesRegex(TransitionError, "candidate and reason"):
            close_gate(gate, hollow, signer=self.signer)

    def _revealed_library_gate(self):
        gate = new_gate("DG", "selection", "Choose", signer=self.signer)
        gate = submit_blind(gate, "A", "agent-a", {"candidates": [{"id": "a", "claim": "A"}]})
        gate = submit_blind(gate, "B", "agent-b", {"candidates": [{"id": "b", "claim": "B"}]})
        return reveal_gate(gate)

    def _completed_round_gate(self, status="resolved"):
        gate = self._revealed_library_gate()
        gate = add_challenge(gate, {"objections": [{
            "id": "O1", "target": "a", "failure_condition": "fails",
            "evidence_needed": "E1", "alternative": "b",
        }]})
        gate = add_response(gate, {"responses": [{
            "objection_id": "O1", "disposition": "rebut", "answer": "answer", "evidence": ["E1"],
        }]})
        return add_assessment(gate, {"assessments": [{
            "objection_id": "O1", "status": status, "reason": "reason",
        }], "progress": {"new_candidates": [], "new_evidence": ["E1"]}})

    def _complete_conclusion(self):
        return {"consensus": ["a"], "disputed": [], "rejected": ["b"], "deferred": [],
                "signoffs": {"A": "accept", "B": "accept"}, "rationale": "done"}

    def test_resigned_submission_tamper_is_rejected_by_trusted_signature(self):
        signer = _TestSigner()
        gate = close_gate(self._completed_round_gate(), self._complete_conclusion(), signer=signer)
        gate["submissions"]["A"]["candidates"][0]["claim"] = "attacker changed the candidate"
        gate["completion_evidence"] = dialectic_evidence(gate)
        with self.assertRaisesRegex(TransitionError, "signature"):
            verify_completed_gate(gate, "DG", signer=signer)

    def test_raised_round_limit_and_added_round_is_rejected_by_trusted_signature(self):
        signer = _TestSigner()
        gate = close_gate(self._completed_round_gate(), self._complete_conclusion(), signer=signer)
        gate["max_rounds"] = 2
        gate["round"] = 2
        gate["rounds"].append({"number": 2, **gate["rounds"][0]})
        gate["completion_evidence"] = dialectic_evidence(gate)
        with self.assertRaisesRegex(TransitionError, "signature"):
            verify_completed_gate(gate, "DG", signer=signer)

    def test_missing_signer_is_a_structured_error(self):
        with self.assertRaisesRegex(TransitionError, "signer is required"):
            sign_gate({}, None)


class _TestSigner:
    def sign(self, payload: bytes) -> str:
        import hmac

        return hmac.new(b"test-only-key", payload, "sha256").hexdigest()

    def verify(self, payload: bytes, signature: str) -> bool:
        import hmac

        return hmac.compare_digest(self.sign(payload), signature)


if __name__ == "__main__":
    unittest.main()

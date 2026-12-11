"""TDD hardening tests for Task 3 (orchestrator).

Covers the three parent-review blockers:

1. Artifact integrity on resume — ``_load_artifact_from_disk`` and the
   resume paths must verify the manifest entry structure, the artifact file's
   existence, the on-disk sha256 against the manifest, and the artifact's
   request_id/role/phase against the manifest *and* the expected invocation.
   Any mismatch raises ``DeliberationError`` and never re-invokes a driver.
2. Same-platform independent identities — two drivers that advertise the same
   ``driver_id`` still produce distinct, stable actor identities per role.
3. Per-candidate signoff classification merge — the conclusion is built from
   both sides' classifications, not from a global accept/accept_with_disputes
   flag; every generated candidate is accounted for exactly once.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", "src"))
sys.path.insert(0, _HERE)
sys.path.insert(0, os.path.join(_HERE, "fixtures"))

from agent_journey.dialectic import sign_gate, submit_blind, new_gate  # noqa: E402
from agent_journey.core import TransitionError  # noqa: E402
from agent_journey.orchestrator import (  # noqa: E402
    DeliberationError,
    _build_conclusion,
    _load_artifact_from_disk,
    _artifact_path,
    _manifest_path,
    run_deliberation,
)
from test_orchestrator import (  # noqa: E402
    _TestSigner,
    _build_drivers,
    _candidate_generation_scripts,
    _make_root,
)
from fake_orchestrator_driver import ScriptedSubprocessDriver  # noqa: E402


ALL_CANDIDATE_IDS = [f"a-{i}" for i in range(6)] + [f"b-{i}" for i in range(6)]


def _classifications(ids=ALL_CANDIDATE_IDS, disposition="consensus"):
    return [
        {"candidate": cid, "disposition": disposition, "reason": f"{cid}: {disposition}"}
        for cid in ids
    ]


def _rewrite_artifact(root: Path, gate_id: str, request_id: str, mutate) -> None:
    """Apply *mutate* to the artifact JSON and restore a consistent manifest hash."""
    path = _artifact_path(root, gate_id, request_id)
    data = json.loads(path.read_text())
    mutate(data)
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
    path.write_bytes(raw)
    manifest = json.loads(_manifest_path(root, gate_id).read_text())
    manifest[request_id]["sha256"] = hashlib.sha256(raw).hexdigest()
    _manifest_path(root, gate_id).write_text(json.dumps(manifest, indent=2))


def _rewind_gate(root: Path, signer, gate_id: str, *, keep_rounds: int, drop_conclusion: bool = False) -> dict:
    """Roll a completed gate back to a resumable state (re-signed)."""
    gate_path = root / "journey" / "dialectics" / f"{gate_id}.json"
    gate = json.loads(gate_path.read_text())
    gate["status"] = "debating"
    gate["rounds"] = gate["rounds"][:keep_rounds]
    gate["round"] = keep_rounds
    if drop_conclusion:
        gate.pop("conclusion", None)
        gate.pop("completed_at", None)
        gate.pop("completion_evidence", None)
    gate = sign_gate(gate, signer)
    gate_path.write_text(json.dumps(gate))
    return gate


class _Base(unittest.TestCase):
    def setUp(self):
        self.signer = _TestSigner()
        self.tmp, self.root = _make_root()

    def tearDown(self):
        self.tmp.cleanup()

    def _complete_gate(self, gate_id: str, **kwargs) -> None:
        drivers = _build_drivers(**kwargs)
        result = run_deliberation(
            self.root,
            gate_id=gate_id,
            gate_type="candidate_generation",
            question=f"{gate_id}?",
            max_rounds=1,
            drivers=drivers,
            signer=self.signer,
        )
        self.assertEqual("ok", result.get("status"), result)

    def _resume(self, gate_id: str, **kwargs):
        drivers = kwargs.pop("drivers", None) or _build_drivers(**kwargs)
        error = None
        try:
            result = run_deliberation(
                self.root,
                gate_id=gate_id,
                gate_type="candidate_generation",
                question=f"{gate_id}?",
                max_rounds=1,
                drivers=drivers,
                signer=self.signer,
            )
        except DeliberationError as exc:
            error, result = exc, None
        return result, error, drivers

    def _assert_refused_without_reinvoke(self, result, error, drivers):
        self.assertIsNotNone(error, f"expected DeliberationError, got result {result}")
        invoked = [r for d in drivers.values() for r in d.invocations]
        self.assertEqual([], invoked, f"driver re-invoked despite tamper: {invoked}")


# ---------------------------------------------------------------------------
# 1. Resume-path artifact integrity
# ---------------------------------------------------------------------------

class ResumeArtifactIntegrityTests(_Base):
    """A tampered / inconsistent artifact on disk must fail closed on resume."""

    def test_tampered_challenge_bytes_raise_without_reinvoke(self):
        gate_id = "t-challenge"
        self._complete_gate(gate_id)
        _rewind_gate(self.root, self.signer, gate_id, keep_rounds=0)
        req_id = self._round_request_id(gate_id, "B", "challenge", 1)
        path = _artifact_path(self.root, gate_id, req_id)
        path.write_bytes(path.read_bytes().replace(b"insufficient evidence", b"tampered evidence"))
        result, error, drivers = self._resume(gate_id)
        self._assert_refused_without_reinvoke(result, error, drivers)

    def test_tampered_response_bytes_raise_without_reinvoke(self):
        gate_id = "t-response"
        self._complete_gate(gate_id)
        _rewind_gate(self.root, self.signer, gate_id, keep_rounds=0)
        req_id = self._round_request_id(gate_id, "A", "response", 1)
        path = _artifact_path(self.root, gate_id, req_id)
        path.write_bytes(path.read_bytes().replace(b"rebut", b"tamper"))
        result, error, drivers = self._resume(gate_id)
        self._assert_refused_without_reinvoke(result, error, drivers)

    def test_manifest_hash_mismatch_raises_without_reinvoke(self):
        gate_id = "t-manifest-sha"
        self._complete_gate(gate_id)
        _rewind_gate(self.root, self.signer, gate_id, keep_rounds=0)
        req_id = self._round_request_id(gate_id, "B", "challenge", 1)
        manifest = json.loads(_manifest_path(self.root, gate_id).read_text())
        manifest[req_id]["sha256"] = "0" * 64
        _manifest_path(self.root, gate_id).write_text(json.dumps(manifest, indent=2))
        result, error, drivers = self._resume(gate_id)
        self._assert_refused_without_reinvoke(result, error, drivers)

    def test_manifest_entry_with_missing_file_raises_without_reinvoke(self):
        gate_id = "t-missing-file"
        self._complete_gate(gate_id)
        _rewind_gate(self.root, self.signer, gate_id, keep_rounds=0)
        req_id = self._round_request_id(gate_id, "B", "challenge", 1)
        _artifact_path(self.root, gate_id, req_id).unlink()
        result, error, drivers = self._resume(gate_id)
        self._assert_refused_without_reinvoke(result, error, drivers)

    def test_artifact_identity_mismatch_raises_without_reinvoke(self):
        """Role swapped in the artifact body but hash re-sealed into the manifest."""
        gate_id = "t-identity"
        self._complete_gate(gate_id)
        _rewind_gate(self.root, self.signer, gate_id, keep_rounds=0)
        req_id = self._round_request_id(gate_id, "B", "challenge", 1)

        def mutate(data):
            data["role"] = "A"

        _rewrite_artifact(self.root, gate_id, req_id, mutate)
        result, error, drivers = self._resume(gate_id)
        self._assert_refused_without_reinvoke(result, error, drivers)

    def test_artifact_request_id_mismatch_raises_without_reinvoke(self):
        gate_id = "t-req-id"
        self._complete_gate(gate_id)
        _rewind_gate(self.root, self.signer, gate_id, keep_rounds=0)
        req_id = self._round_request_id(gate_id, "B", "challenge", 1)

        def mutate(data):
            data["request_id"] = "0" * 32

        _rewrite_artifact(self.root, gate_id, req_id, mutate)
        result, error, drivers = self._resume(gate_id)
        self._assert_refused_without_reinvoke(result, error, drivers)

    def test_manifest_entry_missing_required_keys_raises(self):
        gate_id = "t-manifest-shape"
        self._complete_gate(gate_id)
        _rewind_gate(self.root, self.signer, gate_id, keep_rounds=0)
        req_id = self._round_request_id(gate_id, "B", "challenge", 1)
        manifest = json.loads(_manifest_path(self.root, gate_id).read_text())
        manifest[req_id] = {"sha256": manifest[req_id]["sha256"]}
        _manifest_path(self.root, gate_id).write_text(json.dumps(manifest, indent=2))
        result, error, drivers = self._resume(gate_id)
        self._assert_refused_without_reinvoke(result, error, drivers)

    def test_manifest_phase_mismatch_raises(self):
        gate_id = "t-manifest-phase"
        self._complete_gate(gate_id)
        _rewind_gate(self.root, self.signer, gate_id, keep_rounds=0)
        req_id = self._round_request_id(gate_id, "B", "challenge", 1)
        manifest = json.loads(_manifest_path(self.root, gate_id).read_text())
        manifest[req_id]["phase"] = "response"
        _manifest_path(self.root, gate_id).write_text(json.dumps(manifest, indent=2))
        result, error, drivers = self._resume(gate_id)
        self._assert_refused_without_reinvoke(result, error, drivers)

    def test_tampered_signoff_artifact_raises_without_reinvoke(self):
        gate_id = "t-signoff"
        self._complete_gate(gate_id)
        _rewind_gate(self.root, self.signer, gate_id, keep_rounds=1, drop_conclusion=True)
        req_id = self._signoff_request_id(gate_id, "A")
        path = _artifact_path(self.root, gate_id, req_id)
        data = json.loads(path.read_text())
        data["payload"]["rationale"] = "silently rewritten"
        path.write_bytes(json.dumps(data).encode("utf-8"))
        result, error, drivers = self._resume(gate_id)
        self._assert_refused_without_reinvoke(result, error, drivers)

    def test_untampered_rewound_gate_resumes_cleanly(self):
        """Sanity: the rewind harness itself must resume without error."""
        gate_id = "t-clean"
        self._complete_gate(gate_id)
        _rewind_gate(self.root, self.signer, gate_id, keep_rounds=0)
        result, error, drivers = self._resume(gate_id)
        self.assertIsNone(error, f"clean resume failed: {error}")
        self.assertEqual("ok", result.get("status"), result)

    # -- helpers -----------------------------------------------------------
    @staticmethod
    def _round_request_id(gate_id: str, role: str, phase: str, round_num: int) -> str:
        slug = f"{gate_id}:{role}:{phase}:{round_num}"
        return hashlib.sha256(slug.encode()).hexdigest()[:32]

    @staticmethod
    def _signoff_request_id(gate_id: str, role: str) -> str:
        slug = f"{gate_id}:{role}:signoff:0"
        return hashlib.sha256(slug.encode()).hexdigest()[:32]


class LoadArtifactUnitTests(_Base):
    """Direct unit tests for the strict loader."""

    def setUp(self):
        super().setUp()
        self.gate_id = "loader-gate"
        self._complete_gate(self.gate_id)
        self.req_id = ResumeArtifactIntegrityTests._round_request_id(
            self.gate_id, "B", "challenge", 1
        )

    def test_valid_artifact_loads_and_matches_expectations(self):
        art = _load_artifact_from_disk(
            self.root, self.gate_id, self.req_id,
            expected_role="B", expected_phase="challenge",
        )
        self.assertEqual("B", art.role)
        self.assertEqual("challenge", art.phase)
        self.assertEqual(self.req_id, art.request_id)

    def test_missing_file_raises(self):
        _artifact_path(self.root, self.gate_id, self.req_id).unlink()
        with self.assertRaises(DeliberationError):
            _load_artifact_from_disk(self.root, self.gate_id, self.req_id)

    def test_missing_manifest_entry_raises(self):
        manifest = json.loads(_manifest_path(self.root, self.gate_id).read_text())
        del manifest[self.req_id]
        _manifest_path(self.root, self.gate_id).write_text(json.dumps(manifest, indent=2))
        with self.assertRaises(DeliberationError):
            _load_artifact_from_disk(self.root, self.gate_id, self.req_id)

    def test_hash_mismatch_raises(self):
        _artifact_path(self.root, self.gate_id, self.req_id).write_bytes(b"{}")
        with self.assertRaises(DeliberationError):
            _load_artifact_from_disk(self.root, self.gate_id, self.req_id)

    def test_expected_role_mismatch_raises(self):
        with self.assertRaises(DeliberationError):
            _load_artifact_from_disk(
                self.root, self.gate_id, self.req_id,
                expected_role="A", expected_phase="challenge",
            )

    def test_expected_phase_mismatch_raises(self):
        with self.assertRaises(DeliberationError):
            _load_artifact_from_disk(
                self.root, self.gate_id, self.req_id,
                expected_role="B", expected_phase="response",
            )

    def test_unknown_request_id_raises(self):
        with self.assertRaises(DeliberationError):
            _load_artifact_from_disk(self.root, self.gate_id, "0" * 32)


# ---------------------------------------------------------------------------
# 2. Same platform, independent identities
# ---------------------------------------------------------------------------

class SamePlatformIdentityTests(_Base):
    def test_same_driver_id_still_produces_two_actors(self):
        """Both drivers advertise driver_id 'hermes' — the gate must still open
        with two distinct actor identities (double-blind still holds)."""
        drivers = {
            "A": ScriptedSubprocessDriver(
                role="A", scripts=_candidate_generation_scripts("A"), driver_id="hermes"
            ),
            "B": ScriptedSubprocessDriver(
                role="B", scripts=_candidate_generation_scripts("B"), driver_id="hermes"
            ),
        }
        result = run_deliberation(
            self.root,
            gate_id="same-platform",
            gate_type="candidate_generation",
            question="Same platform?",
            max_rounds=1,
            drivers=drivers,
            signer=self.signer,
        )
        self.assertEqual("ok", result.get("status"), result)
        gate = json.loads((self.root / "journey" / "dialectics" / "same-platform.json").read_text())
        actors = gate["actors"]
        self.assertEqual({"A", "B"}, set(actors))
        self.assertNotEqual(actors["A"], actors["B"], "actors collapsed to one identity")
        self.assertTrue(actors["A"].startswith("hermes"), actors)
        self.assertTrue(actors["B"].startswith("hermes"), actors)
        self.assertNotIn(str(os.getpid()), actors["A"])

    def test_actor_identity_is_stable_across_resume(self):
        gate_id = "stable-actor"
        drivers = {
            "A": ScriptedSubprocessDriver(
                role="A",
                scripts=_candidate_generation_scripts("A", fail_phase="assessment"),
                driver_id="hermes",
            ),
            "B": ScriptedSubprocessDriver(
                role="B",
                scripts=_candidate_generation_scripts("B", fail_phase="assessment"),
                driver_id="hermes",
            ),
        }
        with self.assertRaises((DeliberationError, Exception)):
            run_deliberation(
                self.root,
                gate_id=gate_id,
                gate_type="candidate_generation",
                question="Stable?",
                max_rounds=1,
                drivers=drivers,
                signer=self.signer,
            )
        gate = json.loads((self.root / "journey" / "dialectics" / f"{gate_id}.json").read_text())
        before = dict(gate["actors"])
        drivers2 = {
            "A": ScriptedSubprocessDriver(
                role="A", scripts=_candidate_generation_scripts("A"), driver_id="hermes"
            ),
            "B": ScriptedSubprocessDriver(
                role="B", scripts=_candidate_generation_scripts("B"), driver_id="hermes"
            ),
        }
        result = run_deliberation(
            self.root,
            gate_id=gate_id,
            gate_type="candidate_generation",
            question="Stable?",
            max_rounds=1,
            drivers=drivers2,
            signer=self.signer,
        )
        self.assertEqual("ok", result.get("status"), result)
        gate = json.loads((self.root / "journey" / "dialectics" / f"{gate_id}.json").read_text())
        self.assertEqual(before, gate["actors"], "actor identity changed across resume")
        self.assertNotEqual(gate["actors"]["A"], gate["actors"]["B"])

    def test_dialectic_still_rejects_a_single_shared_actor(self):
        """The same-actor guard in the dialectic core must not be relaxed."""
        gate = new_gate("reject-gate", "candidate_generation", "q", 2, signer=self.signer)
        scripts = _candidate_generation_scripts("A")
        gate = submit_blind(gate, "A", "shared", scripts["proposal"])
        with self.assertRaises(TransitionError):
            submit_blind(gate, "B", "shared", scripts["proposal"])


# ---------------------------------------------------------------------------
# 3. Per-candidate classification merge
# ---------------------------------------------------------------------------

def _gate_with_candidates() -> dict:
    return {
        "submissions": {
            "A": {"candidates": [{"id": f"a-{i}", "claim": "c"} for i in range(3)]},
            "B": {"candidates": [{"id": f"b-{i}", "claim": "c"} for i in range(3)]},
        },
        "rounds": [],
    }


def _signoff(role: str, classifications, decision="accept") -> dict:
    return {
        "decision": decision,
        "rationale": f"{role} signoff",
        "classifications": classifications,
    }


def _uniform(disposition_by_candidate: dict[str, str]) -> list[dict]:
    return [
        {"candidate": cid, "disposition": disp, "reason": f"{cid}:{disp}"}
        for cid, disp in disposition_by_candidate.items()
    ]


class ConclusionMergeTests(unittest.TestCase):
    def test_raw_target_is_authoritative_when_untrusted_targets_field_exists(self):
        gate = _gate_with_candidates()
        gate["rounds"] = [{
            "challenge": {"objections": [{
                "id": "obj", "target": "a-1", "targets": ["b-2"],
            }]},
            "assessment": {"assessments": [{
                "objection_id": "obj", "status": "unresolved", "reason": "open",
            }], "progress": {"new_candidates": [], "new_evidence": []}},
        }]
        ids = [f"a-{i}" for i in range(3)] + [f"b-{i}" for i in range(3)]
        con = _build_conclusion(
            gate,
            _signoff("A", _uniform({i: "consensus" for i in ids})),
            _signoff("B", _uniform({i: "consensus" for i in ids})),
        )
        self.assertEqual(["a-1"], [item["candidate"] for item in con["disputed"]])
    def _merge(self, a, b, gate=None):
        gate = gate or _gate_with_candidates()
        return _build_conclusion(gate, _signoff("A", a), _signoff("B", b))

    def test_both_consensus_goes_to_consensus(self):
        ids = ["a-0", "a-1", "a-2", "b-0", "b-1", "b-2"]
        con = self._merge(_uniform({i: "consensus" for i in ids}),
                          _uniform({i: "consensus" for i in ids}))
        self.assertEqual(ids, con["consensus"])
        self.assertEqual([], con["disputed"])
        self.assertEqual({"A": "accept", "B": "accept"}, con["signoffs"])

    def test_both_rejected_goes_to_rejected(self):
        ids = ["a-0", "a-1", "a-2", "b-0", "b-1", "b-2"]
        con = self._merge(_uniform({i: "rejected" for i in ids}),
                          _uniform({i: "rejected" for i in ids}))
        self.assertEqual([], con["consensus"])
        self.assertEqual(ids, con["rejected"])

    def test_both_deferred_goes_to_deferred(self):
        ids = ["a-0", "a-1", "a-2", "b-0", "b-1", "b-2"]
        con = self._merge(_uniform({i: "deferred" for i in ids}),
                          _uniform({i: "deferred" for i in ids}))
        self.assertEqual(ids, con["deferred"])

    def test_partial_agreement_only_shared_consensus_kept(self):
        ids = [f"a-{i}" for i in range(3)] + [f"b-{i}" for i in range(3)]
        a = _uniform({i: "consensus" for i in ids})
        b_map = {i: "consensus" for i in ids}
        b_map["a-0"] = "rejected"
        b = _uniform(b_map)
        con = self._merge(a, b)
        self.assertNotIn("a-0", con["consensus"])
        disputed_candidates = {e["candidate"] for e in con["disputed"]}
        self.assertIn("a-0", disputed_candidates)
        entry = next(e for e in con["disputed"] if e["candidate"] == "a-0")
        # Both sides' reasoning must be preserved
        self.assertIn("signoffs", entry)
        self.assertIn("A", entry["signoffs"])
        self.assertIn("B", entry["signoffs"])
        self.assertEqual("consensus", entry["signoffs"]["A"]["disposition"])
        self.assertEqual("rejected", entry["signoffs"]["B"]["disposition"])

    def test_disputed_by_either_side_is_disputed(self):
        ids = [f"a-{i}" for i in range(3)] + [f"b-{i}" for i in range(3)]
        a_map = {i: "consensus" for i in ids}
        a_map["b-1"] = "disputed"
        con = self._merge(_uniform(a_map), _uniform({i: "consensus" for i in ids}))
        self.assertNotIn("b-1", con["consensus"])
        self.assertIn("b-1", {e["candidate"] for e in con["disputed"]})
        self.assertEqual({"A": "accept_with_disputes", "B": "accept_with_disputes"}, con["signoffs"])

    def test_conflicting_non_consensus_is_disputed(self):
        ids = [f"a-{i}" for i in range(3)] + [f"b-{i}" for i in range(3)]
        a_map = {i: "consensus" for i in ids}
        b_map = {i: "consensus" for i in ids}
        a_map["a-2"] = "deferred"
        b_map["a-2"] = "rejected"
        con = self._merge(_uniform(a_map), _uniform(b_map))
        self.assertNotIn("a-2", con["deferred"])
        self.assertNotIn("a-2", con["rejected"])
        self.assertIn("a-2", {e["candidate"] for e in con["disputed"]})

    def test_missing_classification_fails_closed(self):
        ids = [f"a-{i}" for i in range(3)] + [f"b-{i}" for i in range(3)]
        a = _uniform({i: "consensus" for i in ids if i != "b-2"})
        b = _uniform({i: "consensus" for i in ids})
        with self.assertRaises(DeliberationError):
            self._merge(a, b)

    def test_duplicate_classification_fails(self):
        ids = [f"a-{i}" for i in range(3)] + [f"b-{i}" for i in range(3)]
        a = _uniform({i: "consensus" for i in ids})
        a.append({"candidate": "a-0", "disposition": "rejected", "reason": "again"})
        with self.assertRaises(DeliberationError):
            self._merge(a, _uniform({i: "consensus" for i in ids}))

    def test_unknown_candidate_in_classification_fails(self):
        ids = [f"a-{i}" for i in range(3)] + [f"b-{i}" for i in range(3)]
        a = _uniform({i: "consensus" for i in ids})
        a.append({"candidate": "ghost", "disposition": "consensus", "reason": "?"})
        with self.assertRaises(DeliberationError):
            self._merge(a, _uniform({i: "consensus" for i in ids}))

    def test_unknown_disposition_fails(self):
        ids = [f"a-{i}" for i in range(3)] + [f"b-{i}" for i in range(3)]
        a = _uniform({i: "consensus" for i in ids})
        a[0]["disposition"] = "maybe"
        with self.assertRaises(DeliberationError):
            self._merge(a, _uniform({i: "consensus" for i in ids}))

    def test_unknown_decision_is_not_silently_rewritten(self):
        ids = [f"a-{i}" for i in range(3)] + [f"b-{i}" for i in range(3)]
        gate = _gate_with_candidates()
        with self.assertRaises(DeliberationError):
            _build_conclusion(
                gate,
                _signoff("A", _uniform({i: "consensus" for i in ids}), decision="lgtm"),
                _signoff("B", _uniform({i: "consensus" for i in ids})),
            )

    def test_classifications_object_form_accepted(self):
        ids = [f"a-{i}" for i in range(3)] + [f"b-{i}" for i in range(3)]
        obj = {i: {"disposition": "consensus", "reason": f"{i}:ok"} for i in ids}
        con = self._merge(obj, _uniform({i: "consensus" for i in ids}))
        self.assertEqual(ids, con["consensus"])

    def test_unresolved_objection_forces_disputed_even_if_both_say_consensus(self):
        gate = _gate_with_candidates()
        gate["rounds"] = [{
            "number": 1,
            "challenge": {"objections": [
                {"id": "obj-1", "target": "a-1", "failure_condition": "x",
                 "evidence_needed": "y", "alternative": "b-0"},
            ]},
            "response": {"responses": [{"objection_id": "obj-1", "disposition": "rebut",
                                        "answer": "no", "evidence": []}]},
            "assessment": {
                "assessments": [{"objection_id": "obj-1", "status": "unresolved",
                                 "reason": "unsettled"}],
                "progress": {"new_candidates": [], "new_evidence": []},
            },
        }]
        ids = [f"a-{i}" for i in range(3)] + [f"b-{i}" for i in range(3)]
        con = _build_conclusion(
            gate,
            _signoff("A", _uniform({i: "consensus" for i in ids})),
            _signoff("B", _uniform({i: "consensus" for i in ids})),
        )
        self.assertNotIn("a-1", con["consensus"])
        entry = next(e for e in con["disputed"] if e["id"] == "obj-1")
        self.assertEqual("a-1", entry["candidate"])
        self.assertEqual({"A": "accept_with_disputes", "B": "accept_with_disputes"}, con["signoffs"])

    def test_unresolved_objection_can_target_multiple_candidates(self):
        gate = _gate_with_candidates()
        gate["rounds"] = [{
            "number": 1,
            "challenge": {"objections": [
                {"id": "obj-multi", "target": "a-1, b-2", "failure_condition": "x",
                 "evidence_needed": "y", "alternative": "b-0"},
            ]},
            "response": {"responses": [{"objection_id": "obj-multi", "disposition": "accept",
                                        "answer": "yes", "evidence": []}]},
            "assessment": {
                "assessments": [{"objection_id": "obj-multi", "status": "partial",
                                 "reason": "more evidence needed"}],
                "progress": {"new_candidates": [], "new_evidence": []},
            },
        }]
        ids = [f"a-{i}" for i in range(3)] + [f"b-{i}" for i in range(3)]
        con = _build_conclusion(
            gate,
            _signoff("A", _uniform({i: "consensus" for i in ids})),
            _signoff("B", _uniform({i: "consensus" for i in ids})),
        )
        disputed = {
            entry["candidate"]: entry
            for entry in con["disputed"]
        }
        self.assertEqual({"a-1", "b-2"}, set(disputed))
        self.assertEqual("obj-multi", disputed["a-1"]["id"])
        self.assertEqual("obj-multi", disputed["b-2"]["id"])

    def test_multiple_unresolved_objections_for_same_candidate_are_preserved(self):
        gate = _gate_with_candidates()
        gate["rounds"] = [{
            "number": 1,
            "challenge": {"objections": [
                {"id": "obj-first", "target": "a-1", "failure_condition": "x",
                 "evidence_needed": "y", "alternative": "b-0"},
                {"id": "obj-second", "target": "a-1", "failure_condition": "x2",
                 "evidence_needed": "y2", "alternative": "b-1"},
            ]},
            "response": {"responses": [
                {"objection_id": "obj-first", "disposition": "accept",
                 "answer": "yes", "evidence": []},
                {"objection_id": "obj-second", "disposition": "accept",
                 "answer": "yes", "evidence": []},
            ]},
            "assessment": {
                "assessments": [
                    {"objection_id": "obj-first", "status": "partial",
                     "reason": "first remains"},
                    {"objection_id": "obj-second", "status": "unresolved",
                     "reason": "second remains"},
                ],
                "progress": {"new_candidates": [], "new_evidence": []},
            },
        }]
        ids = [f"a-{i}" for i in range(3)] + [f"b-{i}" for i in range(3)]
        con = _build_conclusion(
            gate,
            _signoff("A", _uniform({i: "consensus" for i in ids})),
            _signoff("B", _uniform({i: "consensus" for i in ids})),
        )
        entries = [
            entry for entry in con["disputed"]
            if entry["candidate"] == "a-1"
        ]
        self.assertEqual({"obj-first", "obj-second"}, {entry["id"] for entry in entries})

    def test_every_generated_candidate_accounted_exactly_once(self):
        ids = [f"a-{i}" for i in range(3)] + [f"b-{i}" for i in range(3)]
        a_map = {i: "consensus" for i in ids}
        a_map["b-0"] = "rejected"
        a_map["b-1"] = "deferred"
        a_map["b-2"] = "disputed"
        con = self._merge(_uniform(a_map), _uniform({i: "consensus" for i in ids}))
        buckets = {
            "consensus": con["consensus"],
            "rejected": con["rejected"],
            "deferred": con["deferred"],
            "disputed": [e["candidate"] for e in con["disputed"]],
        }
        for cid in ids:
            hits = [name for name, values in buckets.items() if cid in values]
            self.assertEqual(1, len(hits), f"{cid} accounted in {hits}")


class SignoffSchemaTests(unittest.TestCase):
    """The signoff JSON schema must express per-candidate classifications."""

    def setUp(self):
        from agent_journey.drivers.schema import SchemaError, validate_instance
        from agent_journey.orchestrator import _SCHEMA_SIGNOFF
        self.SchemaError = SchemaError
        self.validate = validate_instance
        self.schema = _SCHEMA_SIGNOFF

    def _base(self):
        ids = [f"a-{i}" for i in range(3)]
        return {
            "decision": "accept",
            "rationale": "ok",
            "classifications": _classifications(ids),
        }

    def test_valid_signoff_passes(self):
        self.validate(self._base(), self.schema)

    def test_object_form_passes(self):
        payload = self._base()
        payload["classifications"] = {
            "a-0": {"disposition": "consensus", "reason": "ok"},
        }
        self.validate(payload, self.schema)

    def test_missing_classifications_fails(self):
        payload = self._base()
        del payload["classifications"]
        with self.assertRaises(self.SchemaError):
            self.validate(payload, self.schema)

    def test_unknown_decision_fails_enum(self):
        payload = self._base()
        payload["decision"] = "lgtm"
        with self.assertRaises(self.SchemaError):
            self.validate(payload, self.schema)

    def test_unknown_disposition_fails_enum(self):
        payload = self._base()
        payload["classifications"][0]["disposition"] = "maybe"
        with self.assertRaises(self.SchemaError):
            self.validate(payload, self.schema)

    def test_missing_nested_required_key_fails(self):
        payload = self._base()
        del payload["classifications"][0]["reason"]
        with self.assertRaises(self.SchemaError):
            self.validate(payload, self.schema)

    def test_classifications_wrong_type_fails(self):
        payload = self._base()
        payload["classifications"] = "nope"
        with self.assertRaises(self.SchemaError):
            self.validate(payload, self.schema)


class EndToEndClassificationTests(_Base):
    def test_gate_completes_when_both_sides_classify_every_candidate(self):
        self._complete_gate("e2e-ok")
        gate = json.loads((self.root / "journey" / "dialectics" / "e2e-ok.json").read_text())
        con = gate["conclusion"]
        # Default scripts resolve the objection and both sides agree → all
        # twelve candidates land in consensus, nothing disputed.
        self.assertEqual([], con["disputed"])
        for cid in ALL_CANDIDATE_IDS:
            self.assertIn(cid, con["consensus"], f"{cid} missing from consensus")
        self.assertEqual({"A": "accept", "B": "accept"}, con["signoffs"])

    def test_gate_fails_closed_when_a_signoff_omits_a_candidate(self):
        scripts_a = _candidate_generation_scripts("A")
        scripts_a["signoff"] = {
            "decision": "accept",
            "rationale": "partial coverage",
            "classifications": _classifications(ALL_CANDIDATE_IDS[:-1]),
        }
        drivers = {
            "A": ScriptedSubprocessDriver(role="A", scripts=scripts_a),
            "B": ScriptedSubprocessDriver(role="B", scripts=_candidate_generation_scripts("B")),
        }
        with self.assertRaises(DeliberationError):
            run_deliberation(
                self.root,
                gate_id="e2e-missing",
                gate_type="candidate_generation",
                question="Missing?",
                max_rounds=1,
                drivers=drivers,
                signer=self.signer,
            )
        gate = json.loads((self.root / "journey" / "dialectics" / "e2e-missing.json").read_text())
        self.assertNotEqual("completed", gate["status"])

    def test_gate_fails_closed_when_signoff_payload_violates_schema(self):
        scripts_b = _candidate_generation_scripts("B")
        scripts_b["signoff"] = {"decision": "accept", "rationale": "no classifications"}
        drivers = {
            "A": ScriptedSubprocessDriver(role="A", scripts=_candidate_generation_scripts("A")),
            "B": ScriptedSubprocessDriver(role="B", scripts=scripts_b),
        }
        with self.assertRaises(DeliberationError):
            run_deliberation(
                self.root,
                gate_id="e2e-schema",
                gate_type="candidate_generation",
                question="Schema?",
                max_rounds=1,
                drivers=drivers,
                signer=self.signer,
            )


if __name__ == "__main__":
    unittest.main()

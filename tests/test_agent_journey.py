import json
import os as _os
import sys
sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "src"))
import subprocess
import tempfile
import unittest
from pathlib import Path

from agent_journey.core import TransitionError, transition_graph, validate_graph


class _TestSigner:
    def sign(self, payload: bytes) -> str:
        import hmac

        return hmac.new(b"test-only-key", payload, "sha256").hexdigest()

    def verify(self, payload: bytes, signature: str) -> bool:
        import hmac

        return hmac.compare_digest(self.sign(payload), signature)


class GraphValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "journey").mkdir()
        (self.root / "journey" / "m0.md").write_text("baseline")
        (self.root / "journey" / "m1.md").write_text("path")
        self.graph = {
            "journey_id": "J-TEST",
            "title": "Test Journey",
            "root": "M0",
            "nodes": [
                {
                    "id": "M0",
                    "type": "milestone",
                    "title": "Baseline",
                    "parents": [],
                    "status": "completed",
                    "docs": ["journey/m0.md"],
                },
                {
                    "id": "M1",
                    "type": "branch",
                    "title": "Path",
                    "parents": ["M0"],
                    "status": "planned",
                    "docs": ["journey/m1.md"],
                },
            ],
        }

    def tearDown(self):
        self.tmp.cleanup()

    def codes(self, graph=None, strict=False):
        return {issue.code for issue in validate_graph(self.root, graph or self.graph, strict=strict)}

    def test_valid_graph_has_no_issues(self):
        self.assertEqual([], validate_graph(self.root, self.graph))

    def test_duplicate_node_ids_are_rejected(self):
        self.graph["nodes"].append(dict(self.graph["nodes"][1]))
        self.assertIn("duplicate_node_id", self.codes())

    def test_missing_parent_is_rejected(self):
        self.graph["nodes"][1]["parents"] = ["MISSING"]
        self.assertIn("missing_parent", self.codes())

    def test_cycle_is_rejected(self):
        self.graph["nodes"][0]["parents"] = ["M1"]
        self.assertIn("cycle", self.codes())

    def test_missing_artifact_is_rejected(self):
        self.graph["nodes"][1]["docs"] = ["journey/missing.md"]
        self.assertIn("missing_artifact", self.codes())

    def test_strict_validation_checks_completed_evaluation_contract(self):
        self.graph["nodes"][1]["status"] = "completed"
        self.graph["nodes"][1]["type"] = "evaluation"
        self.assertIn("completed_gate", self.codes(strict=True))

    def test_strict_validation_checks_deliverable_readback(self):
        self.graph["nodes"][1]["status"] = "completed"
        self.graph["nodes"][1]["type"] = "deliverable"
        self.graph["nodes"][1]["external"] = {"document_id": "doc-1"}
        self.assertIn("completed_gate", self.codes(strict=True))

    def test_unknown_node_type_is_rejected(self):
        self.graph["nodes"][1]["type"] = "deliverble"
        self.assertIn("invalid_type", self.codes())

    def test_non_string_parent_is_reported_without_crashing(self):
        self.graph["nodes"][1]["parents"] = [["M0"]]
        self.assertIn("invalid_parent", self.codes())

    def test_non_root_node_without_parent_is_rejected(self):
        self.graph["nodes"][1]["parents"] = []
        self.assertIn("orphan_node", self.codes())

    def test_strict_still_checks_gates_when_other_issues_exist(self):
        self.graph["nodes"][0]["docs"] = ["journey/missing.md"]
        self.graph["nodes"][1]["status"] = "completed"
        self.graph["nodes"][1]["type"] = "deliverable"
        self.graph["nodes"][1]["external"] = {"document_id": "doc-1"}
        codes = self.codes(strict=True)
        self.assertIn("missing_artifact", codes)
        self.assertIn("completed_gate", codes)


class TransitionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "journey").mkdir()
        for name in ("m0.md", "m1.md", "m2.md", "m3.md"):
            (self.root / "journey" / name).write_text(name)
        self.graph = {
            "journey_id": "J-TEST",
            "title": "Test Journey",
            "root": "M0",
            "nodes": [
                {"id": "M0", "type": "milestone", "title": "Root", "parents": [],
                 "status": "completed", "docs": ["journey/m0.md"]},
                {"id": "M1", "type": "branch", "title": "Path", "parents": ["M0"],
                 "status": "planned", "docs": ["journey/m1.md"]},
                {"id": "M2", "type": "evaluation", "title": "Compare", "parents": ["M1"],
                 "status": "planned", "docs": ["journey/m2.md"], "evaluates": ["M1"]},
                {"id": "M3", "type": "deliverable", "title": "Publish", "parents": ["M2"],
                 "status": "planned", "docs": ["journey/m3.md"],
                 "external": {"type": "feishu_doc", "document_id": "doc-1"}},
            ],
        }

    def tearDown(self):
        self.tmp.cleanup()

    def transition(self, node_id, to_status, expected_status=None, actor_role="orchestrator"):
        return transition_graph(
            self.root, self.graph, node_id=node_id, to_status=to_status,
            expected_status=expected_status, reason="test", actor_role=actor_role,
        )

    def test_planned_node_can_start(self):
        updated, event = self.transition("M1", "in_progress", "planned")
        self.assertEqual("in_progress", updated["nodes"][1]["status"])
        self.assertEqual("planned", self.graph["nodes"][1]["status"])
        self.assertEqual("M1", event["node_id"])

    def test_stale_expected_status_is_rejected(self):
        with self.assertRaisesRegex(TransitionError, "expected status"):
            self.transition("M1", "in_progress", "proposed")

    def test_completed_node_cannot_be_rewritten(self):
        with self.assertRaisesRegex(TransitionError, "terminal"):
            self.transition("M0", "in_progress", "completed")

    def test_worker_cannot_change_shared_graph_state(self):
        with self.assertRaisesRegex(TransitionError, "orchestrator"):
            self.transition("M1", "in_progress", "planned", actor_role="worker")

    def test_node_cannot_complete_before_parent(self):
        self.graph["nodes"][2]["status"] = "in_progress"
        with self.assertRaisesRegex(TransitionError, "parent M1"):
            self.transition("M2", "completed", "in_progress")

    def test_evaluation_requires_declared_inputs(self):
        self.graph["nodes"][1]["status"] = "completed"
        self.graph["nodes"][2]["status"] = "in_progress"
        self.graph["nodes"][2].pop("evaluates")
        with self.assertRaisesRegex(TransitionError, "evaluates"):
            self.transition("M2", "completed", "in_progress")

    def test_deliverable_requires_verified_external_revision(self):
        self.graph["nodes"][1]["status"] = "completed"
        self.graph["nodes"][2]["status"] = "completed"
        self.graph["nodes"][3]["status"] = "in_progress"
        with self.assertRaisesRegex(TransitionError, "verified_revision"):
            self.transition("M3", "completed", "in_progress")

    def test_deliverable_can_complete_when_verified(self):
        self.graph["nodes"][1]["status"] = "completed"
        self.graph["nodes"][2]["status"] = "completed"
        self.graph["nodes"][3]["status"] = "in_progress"
        self.graph["nodes"][3]["external"]["verified_revision"] = 2
        updated, _ = self.transition("M3", "completed", "in_progress")
        self.assertEqual("completed", updated["nodes"][3]["status"])
        self.assertIn("completion_evidence", updated["nodes"][3])

    def test_strict_validation_detects_tampered_completion_evidence(self):
        self.graph["nodes"][1]["status"] = "completed"
        self.graph["nodes"][2]["status"] = "completed"
        self.graph["nodes"][3]["status"] = "in_progress"
        self.graph["nodes"][3]["external"]["verified_revision"] = 2
        updated, _ = self.transition("M3", "completed", "in_progress")
        updated["nodes"][3]["external"]["verified_revision"] = 3
        issues = validate_graph(self.root, updated, strict=True)
        self.assertTrue(any(issue.node_id == "M3" and "evidence seal" in issue.message for issue in issues))

    def test_boolean_verified_revision_is_rejected(self):
        self.graph["nodes"][1]["status"] = "completed"
        self.graph["nodes"][2]["status"] = "completed"
        self.graph["nodes"][3]["status"] = "in_progress"
        self.graph["nodes"][3]["external"]["verified_revision"] = True
        with self.assertRaisesRegex(TransitionError, "verified_revision"):
            self.transition("M3", "completed", "in_progress")

    def test_empty_reason_is_rejected(self):
        with self.assertRaisesRegex(TransitionError, "reason"):
            transition_graph(
                self.root, self.graph, node_id="M1", to_status="in_progress",
                expected_status="planned", reason="   ", actor_role="orchestrator",
            )

    def test_node_with_dialectic_gate_cannot_complete_until_gate_is_verified(self):
        self.graph["nodes"][1]["status"] = "in_progress"
        self.graph["nodes"][1]["dialectic_gate"] = "DG-M1"
        gate_dir = self.root / "journey" / "dialectics"
        gate_dir.mkdir()
        (gate_dir / "DG-M1.json").write_text(json.dumps({
            "schema": "journey-dialectic/v1", "gate_id": "DG-M1", "status": "debating",
        }))
        with self.assertRaisesRegex(TransitionError, "dialectic gate DG-M1 is not completed"):
            self.transition("M1", "completed", "in_progress")

    def test_completed_dialectic_gate_allows_completion_and_is_sealed(self):
        from agent_journey.dialectic import close_gate, dialectic_evidence

        self.graph["nodes"][1]["status"] = "in_progress"
        self.graph["nodes"][1]["dialectic_gate"] = "DG-M1"
        gate_dir = self.root / "journey" / "dialectics"
        gate_dir.mkdir()
        from agent_journey.dialectic import (
            add_assessment, add_challenge, add_response, close_gate, new_gate,
            reveal_gate, submit_blind,
        )

        signer = _TestSigner()
        gate = new_gate("DG-M1", "decision", "Choose", max_rounds=1, signer=signer)
        gate = submit_blind(gate, "A", "agent-a", {"candidates": [{"id": "a", "claim": "A"}]})
        gate = submit_blind(gate, "B", "agent-b", {"candidates": [{"id": "b", "claim": "B"}]})
        gate = reveal_gate(gate)
        gate = add_challenge(gate, {"objections": [{
            "id": "O1", "target": "a", "failure_condition": "fails",
            "evidence_needed": "test", "alternative": "b",
        }]})
        gate = add_response(gate, {"responses": [{
            "objection_id": "O1", "disposition": "rebut", "answer": "tested", "evidence": ["E1"],
        }]})
        gate = add_assessment(gate, {"assessments": [{
            "objection_id": "O1", "status": "resolved", "reason": "E1 resolves it",
        }], "progress": {"new_candidates": [], "new_evidence": ["E1"]}})
        gate = close_gate(gate, {
            "consensus": ["a"], "disputed": [], "rejected": ["b"], "deferred": [],
            "signoffs": {"A": "accept", "B": "accept"}, "rationale": "Evidence favors A",
        }, signer=signer)
        (gate_dir / "DG-M1.json").write_text(json.dumps(gate))
        from unittest.mock import patch

        with patch("agent_journey.signing.get_signer", return_value=signer):
            updated, _ = self.transition("M1", "completed", "in_progress")
        sealed = updated["nodes"][1]["completion_evidence"]["snapshot"]["dialectic_gate"]
        self.assertEqual(dialectic_evidence(gate)["sha256"], sealed["sha256"])


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "journey").mkdir()
        (self.root / "journey" / "m0.md").write_text("root")
        (self.root / "journey" / "m1.md").write_text("path")
        self.graph_path = self.root / "journey" / "graph.json"
        self.graph = {
            "journey_id": "J-CLI",
            "title": "CLI Journey",
            "root": "M0",
            "nodes": [
                {"id": "M0", "type": "milestone", "title": "Root", "parents": [],
                 "status": "completed", "docs": ["journey/m0.md"]},
                {"id": "M1", "type": "branch", "title": "Path", "parents": ["M0"],
                 "status": "planned", "docs": ["journey/m1.md"]},
            ],
        }
        self.graph_path.write_text(json.dumps(self.graph))
        self.package_root = Path(__file__).resolve().parents[1]

    def tearDown(self):
        self.tmp.cleanup()

    def cli_env(self):
        env = dict(_os.environ)
        src = str(self.package_root / "src")
        env["PYTHONPATH"] = _os.pathsep.join(
            [src, str(self.package_root)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])
        )
        return env

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "agent_journey", *args, "--root", str(self.root)],
            cwd=self.package_root, text=True, capture_output=True, env=self.cli_env(),
        )

    def make_pending(self, base, node_id, to_status, expected_status, transaction_id):
        from agent_journey.cli import _graph_hash
        updated, event = transition_graph(
            self.root, base, node_id=node_id, to_status=to_status,
            expected_status=expected_status, reason="recover",
            timestamp="2026-01-01T00:00:00+00:00",
        )
        event["transaction_id"] = transaction_id
        return {
            "journey_id": base["journey_id"], "base_sha256": _graph_hash(base),
            "target_sha256": _graph_hash(updated), "base_graph": base,
            "graph": updated, "event": event,
        }

    def test_validate_returns_json_success(self):
        result = self.run_cli("validate")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertTrue(json.loads(result.stdout)["ok"])

    def test_non_object_graph_returns_structured_error(self):
        self.graph_path.write_text("[]")
        result = self.run_cli("validate")
        self.assertEqual(2, result.returncode)
        self.assertFalse(json.loads(result.stdout)["ok"])

    def test_transition_writes_graph_and_event(self):
        result = self.run_cli(
            "transition", "M1", "in_progress", "--expected-status", "planned",
            "--reason", "begin research",
        )
        self.assertEqual(0, result.returncode, result.stderr)
        graph = json.loads(self.graph_path.read_text())
        self.assertEqual("in_progress", graph["nodes"][1]["status"])
        events = (self.root / "journey" / "events.ndjson").read_text().splitlines()
        self.assertEqual(1, len(events))
        self.assertEqual("begin research", json.loads(events[0])["reason"])

    def test_rejected_transition_changes_nothing(self):
        before = self.graph_path.read_text()
        result = self.run_cli(
            "transition", "M1", "completed", "--expected-status", "planned",
            "--reason", "skip work",
        )
        self.assertEqual(2, result.returncode)
        self.assertEqual(before, self.graph_path.read_text())
        self.assertFalse((self.root / "journey" / "events.ndjson").exists())

    def test_dry_run_changes_nothing(self):
        before = self.graph_path.read_text()
        result = self.run_cli(
            "transition", "M1", "in_progress", "--expected-status", "planned",
            "--reason", "preview", "--dry-run",
        )
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(before, self.graph_path.read_text())
        self.assertFalse((self.root / "journey" / "events.ndjson").exists())
        self.assertTrue(json.loads(result.stdout)["dry_run"])

    def test_concurrent_transitions_do_not_lose_updates(self):
        for index in range(2, 8):
            name = f"m{index}.md"
            (self.root / "journey" / name).write_text(name)
            self.graph["nodes"].append({
                "id": f"M{index}", "type": "branch", "title": f"Path {index}",
                "parents": ["M0"], "status": "planned", "docs": [f"journey/{name}"],
            })
        self.graph_path.write_text(json.dumps(self.graph))
        processes = [
            subprocess.Popen(
                [sys.executable, "-m", "agent_journey", "transition", f"M{index}", "in_progress",
                 "--expected-status", "planned", "--reason", f"start {index}",
                 "--root", str(self.root)],
                cwd=self.package_root, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=self.cli_env(),
            )
            for index in range(1, 8)
        ]
        results = [process.communicate(timeout=10) + (process.returncode,) for process in processes]
        self.assertTrue(all(returncode == 0 for _, _, returncode in results), results)
        graph = json.loads(self.graph_path.read_text())
        changed = [node for node in graph["nodes"] if node["status"] == "in_progress"]
        events = (self.root / "journey" / "events.ndjson").read_text().splitlines()
        self.assertEqual(7, len(changed))
        self.assertEqual(7, len(events))
        self.assertEqual(7, len({json.loads(line)["transaction_id"] for line in events}))

    def test_pending_transaction_is_recovered_idempotently(self):
        pending = self.make_pending(self.graph, "M1", "in_progress", "planned", "tx-recovery")
        (self.root / "journey" / ".pending-transaction.json").write_text(json.dumps(pending))
        first = self.run_cli(
            "transition", "M1", "in_progress", "--expected-status", "planned",
            "--reason", "new command",
        )
        self.assertEqual(3, first.returncode)
        self.assertTrue(json.loads(first.stdout)["retry_required"])
        graph = json.loads(self.graph_path.read_text())
        self.assertEqual("in_progress", graph["nodes"][1]["status"])
        events = (self.root / "journey" / "events.ndjson").read_text().splitlines()
        self.assertEqual(1, len(events))
        self.assertFalse((self.root / "journey" / ".pending-transaction.json").exists())

    def test_validate_reports_pending_without_recovering(self):
        pending = {"journey_id": "OTHER", "graph": {"journey_id": "OTHER"}, "event": {}}
        pending_path = self.root / "journey" / ".pending-transaction.json"
        pending_path.write_text(json.dumps(pending))
        before = self.graph_path.read_text()
        result = self.run_cli("validate")
        self.assertEqual(2, result.returncode)
        self.assertIn("pending transaction", json.loads(result.stdout)["error"])
        self.assertEqual(before, self.graph_path.read_text())
        self.assertTrue(pending_path.exists())

    def test_dry_run_reports_pending_without_recovering(self):
        pending_path = self.root / "journey" / ".pending-transaction.json"
        pending_path.write_text(json.dumps({"journey_id": "J-CLI", "graph": self.graph, "event": {}}))
        before = self.graph_path.read_text()
        result = self.run_cli(
            "transition", "M1", "in_progress", "--expected-status", "planned",
            "--reason", "preview", "--dry-run",
        )
        self.assertEqual(2, result.returncode)
        self.assertEqual(before, self.graph_path.read_text())
        self.assertTrue(pending_path.exists())

    def test_foreign_pending_transaction_is_rejected_without_writes(self):
        from agent_journey.cli import _graph_hash
        target = json.loads(self.graph_path.read_text())
        target["journey_id"] = "OTHER"
        event = {"transaction_id": "tx-foreign", "journey_id": "OTHER", "node_id": "M1",
                 "from_status": "planned", "to_status": "in_progress", "reason": "bad",
                 "timestamp": "2026-01-01T00:00:00+00:00"}
        pending = {"journey_id": "OTHER", "base_sha256": _graph_hash(self.graph),
                   "target_sha256": _graph_hash(target), "base_graph": self.graph,
                   "graph": target, "event": event}
        pending_path = self.root / "journey" / ".pending-transaction.json"
        pending_path.write_text(json.dumps(pending))
        before = self.graph_path.read_text()
        result = self.run_cli(
            "transition", "M1", "in_progress", "--expected-status", "planned",
            "--reason", "start",
        )
        self.assertEqual(2, result.returncode)
        self.assertIn("journey_id", json.loads(result.stdout)["error"])
        self.assertEqual(before, self.graph_path.read_text())
        self.assertTrue(pending_path.exists())

    def test_validate_reports_valid_pending_without_recovering(self):
        pending = self.make_pending(self.graph, "M1", "in_progress", "planned", "tx-readonly")
        pending_path = self.root / "journey" / ".pending-transaction.json"
        pending_path.write_text(json.dumps(pending))
        before = self.graph_path.read_text()
        result = self.run_cli("validate")
        self.assertEqual(2, result.returncode)
        self.assertIn("pending transaction", json.loads(result.stdout)["error"])
        self.assertEqual(before, self.graph_path.read_text())
        self.assertFalse((self.root / "journey" / "events.ndjson").exists())
        self.assertTrue(pending_path.exists())

    def test_dry_run_reports_valid_pending_without_recovering(self):
        pending = self.make_pending(self.graph, "M1", "in_progress", "planned", "tx-dry-readonly")
        pending_path = self.root / "journey" / ".pending-transaction.json"
        pending_path.write_text(json.dumps(pending))
        before = self.graph_path.read_text()
        result = self.run_cli(
            "transition", "M1", "in_progress", "--expected-status", "planned",
            "--reason", "preview", "--dry-run",
        )
        self.assertEqual(2, result.returncode)
        self.assertEqual(before, self.graph_path.read_text())
        self.assertFalse((self.root / "journey" / "events.ndjson").exists())
        self.assertTrue(pending_path.exists())

    def test_pending_cannot_smuggle_unrelated_graph_change(self):
        from agent_journey.cli import _graph_hash
        pending = self.make_pending(self.graph, "M1", "in_progress", "planned", "tx-smuggle")
        pending["graph"]["nodes"][0]["title"] = "SMUGGLED"
        pending["target_sha256"] = _graph_hash(pending["graph"])
        pending_path = self.root / "journey" / ".pending-transaction.json"
        pending_path.write_text(json.dumps(pending))
        before = self.graph_path.read_text()
        result = self.run_cli(
            "transition", "M1", "in_progress", "--expected-status", "planned", "--reason", "start",
        )
        self.assertEqual(2, result.returncode)
        self.assertIn("not the result", json.loads(result.stdout)["error"])
        self.assertEqual(before, self.graph_path.read_text())
        self.assertTrue(pending_path.exists())

    def test_pending_rejects_tampered_base_graph_hash(self):
        pending = self.make_pending(self.graph, "M1", "in_progress", "planned", "tx-base-tamper")
        pending["base_graph"]["nodes"][0]["title"] = "TAMPERED"
        pending_path = self.root / "journey" / ".pending-transaction.json"
        pending_path.write_text(json.dumps(pending))
        before = self.graph_path.read_text()
        result = self.run_cli(
            "transition", "M1", "in_progress", "--expected-status", "planned", "--reason", "start",
        )
        self.assertEqual(2, result.returncode)
        self.assertIn("hashes are invalid", json.loads(result.stdout)["error"])
        self.assertEqual(before, self.graph_path.read_text())
        self.assertTrue(pending_path.exists())

    def test_forged_pending_cannot_skip_required_transition(self):
        from agent_journey.cli import _graph_hash
        target = json.loads(json.dumps(self.graph))
        target["nodes"][1]["status"] = "completed"
        event = {"transaction_id": "tx-skip", "journey_id": "J-CLI", "node_id": "M1",
                 "from_status": "planned", "to_status": "completed", "reason": "forge",
                 "timestamp": "2026-01-01T00:00:00+00:00"}
        pending = {"journey_id": "J-CLI", "base_sha256": _graph_hash(self.graph),
                   "target_sha256": _graph_hash(target), "base_graph": self.graph,
                   "graph": target, "event": event}
        pending_path = self.root / "journey" / ".pending-transaction.json"
        pending_path.write_text(json.dumps(pending))
        before = self.graph_path.read_text()
        result = self.run_cli(
            "transition", "M1", "in_progress", "--expected-status", "planned", "--reason", "start",
        )
        self.assertEqual(2, result.returncode)
        self.assertIn("illegal transition", json.loads(result.stdout)["error"])
        self.assertEqual(before, self.graph_path.read_text())
        self.assertTrue(pending_path.exists())

    def test_forged_pending_cannot_rename_node(self):
        from agent_journey.cli import _graph_hash
        target = json.loads(json.dumps(self.graph))
        target["nodes"][1]["id"] = "HACK"
        target["nodes"][1]["status"] = "in_progress"
        event = {"transaction_id": "tx-rename", "journey_id": "J-CLI", "node_id": "HACK",
                 "from_status": "planned", "to_status": "in_progress", "reason": "forge",
                 "timestamp": "2026-01-01T00:00:00+00:00"}
        pending = {"journey_id": "J-CLI", "base_sha256": _graph_hash(self.graph),
                   "target_sha256": _graph_hash(target), "base_graph": self.graph,
                   "graph": target, "event": event}
        (self.root / "journey" / ".pending-transaction.json").write_text(json.dumps(pending))
        result = self.run_cli(
            "transition", "M1", "in_progress", "--expected-status", "planned", "--reason", "start",
        )
        self.assertEqual(2, result.returncode)
        self.assertIn("unknown node", json.loads(result.stdout)["error"])
        self.assertEqual("M1", json.loads(self.graph_path.read_text())["nodes"][1]["id"])

    def test_recovery_deduplicates_already_written_event(self):
        pending = self.make_pending(self.graph, "M1", "in_progress", "planned", "tx-dedupe")
        target = pending["graph"]
        event = pending["event"]
        self.graph_path.write_text(json.dumps(target))
        (self.root / "journey" / "events.ndjson").write_text(json.dumps(event) + "\n")
        (self.root / "journey" / ".pending-transaction.json").write_text(json.dumps(pending))
        recovered = self.run_cli(
            "transition", "M1", "blocked", "--expected-status", "in_progress",
            "--reason", "continue",
        )
        self.assertEqual(3, recovered.returncode, recovered.stdout)
        result = self.run_cli(
            "transition", "M1", "blocked", "--expected-status", "in_progress",
            "--reason", "continue",
        )
        self.assertEqual(0, result.returncode, result.stdout)
        events = (self.root / "journey" / "events.ndjson").read_text().splitlines()
        self.assertEqual(2, len(events))
        self.assertEqual(2, len({json.loads(line)["transaction_id"] for line in events}))


if __name__ == "__main__":
    unittest.main()

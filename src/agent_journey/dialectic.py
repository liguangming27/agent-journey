from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
from typing import Any

from .core import TransitionError
from .signing import Signer


ALLOWED_GATE_TYPES = {"candidate_generation", "selection", "decision"}
ROLES = {"A", "B"}


def _signature_payload(gate: dict[str, Any]) -> bytes:
    snapshot = {key: value for key, value in gate.items() if key != "protocol_signature"}
    return json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def sign_gate(gate: dict[str, Any], signer: Signer | None) -> dict[str, Any]:
    if signer is None:
        raise TransitionError("dialectic signer is required")
    updated = deepcopy(gate)
    updated["protocol_signature"] = signer.sign(_signature_payload(updated))
    return updated


def verify_gate_signature(gate: dict[str, Any], signer: Signer) -> None:
    signature = gate.get("protocol_signature")
    if not isinstance(signature, str) or not signer.verify(_signature_payload(gate), signature):
        raise TransitionError(f"dialectic gate {gate.get('gate_id')} signature is invalid")


def new_gate(gate_id: str, gate_type: str, question: str, max_rounds: int = 4,
             *, signer: Signer) -> dict[str, Any]:
    if not isinstance(gate_id, str) or not gate_id.strip():
        raise TransitionError("gate_id must be non-empty")
    if gate_type not in ALLOWED_GATE_TYPES:
        raise TransitionError(f"unsupported dialectic gate type: {gate_type}")
    if not isinstance(question, str) or not question.strip():
        raise TransitionError("dialectic question must be non-empty")
    if type(max_rounds) is not int or not 1 <= max_rounds <= 10:
        raise TransitionError("max_rounds must be between 1 and 10")
    gate = {
        "schema": "journey-dialectic/v1",
        "gate_id": gate_id.strip(),
        "gate_type": gate_type,
        "question": question.strip(),
        "status": "blind_collection",
        "max_rounds": max_rounds,
        "round": 0,
        "submissions": {},
        "rounds": [],
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    return sign_gate(gate, signer)


def submit_blind(gate: dict[str, Any], role: str, actor_id: str, submission: dict[str, Any]) -> dict[str, Any]:
    if gate.get("status") != "blind_collection":
        raise TransitionError("blind submissions are closed")
    if role not in ROLES:
        raise TransitionError("dialectic role must be A or B")
    if role in gate.get("submissions", {}):
        raise TransitionError(f"role {role} already submitted")
    _require_non_empty(actor_id, "actor_id must be non-empty")
    actor_id = actor_id.strip().casefold()
    existing_actors = {
        value.strip().casefold() for value in gate.get("actors", {}).values() if isinstance(value, str)
    }
    if actor_id in existing_actors:
        raise TransitionError("A and B must be independent actors")
    candidates = submission.get("candidates") if isinstance(submission, dict) else None
    if not isinstance(candidates, list) or not candidates:
        raise TransitionError("blind submission requires non-empty candidates")
    if any(not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip()
           or not isinstance(item.get("claim"), str) or not item["claim"].strip() for item in candidates):
        raise TransitionError("every candidate requires non-empty id and claim")
    candidate_ids = [item["id"].strip() for item in candidates]
    if len(candidate_ids) != len(set(candidate_ids)):
        raise TransitionError("candidate ids must be unique within a submission")
    existing_candidate_ids = _candidate_ids(gate)
    duplicates = existing_candidate_ids.intersection(candidate_ids)
    if duplicates:
        raise TransitionError(
            f"candidate ids must be unique across roles: {', '.join(sorted(duplicates))}"
        )
    if gate.get("gate_type") == "candidate_generation":
        if len(candidates) < 6:
            raise TransitionError("candidate generation requires at least 6 candidate families per actor")
        required = {"improvement_target", "improvement_driver", "runtime_carrier", "feedback_depth", "supervision_gate"}
        coverage = submission.get("coverage")
        if not isinstance(coverage, list) or not required.issubset(set(coverage)):
            raise TransitionError("candidate generation must cover all five orthogonal dimensions")
    updated = deepcopy(gate)
    updated.setdefault("actors", {})[role] = actor_id
    updated["submissions"][role] = deepcopy(submission)
    return updated


def reveal_gate(gate: dict[str, Any]) -> dict[str, Any]:
    if gate.get("status") != "blind_collection":
        raise TransitionError("gate is not collecting blind submissions")
    if set(gate.get("submissions", {})) != ROLES:
        raise TransitionError("both A and B must submit before reveal")
    updated = deepcopy(gate)
    updated["status"] = "debating"
    updated["revealed_at"] = datetime.now(timezone.utc).isoformat()
    return updated


def _require_non_empty(value: Any, message: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise TransitionError(message)


def _candidate_ids(gate: dict[str, Any]) -> set[str]:
    ids = {
        item["id"].strip()
        for submission in gate.get("submissions", {}).values()
        for item in submission.get("candidates", [])
        if isinstance(item, dict)
        and isinstance(item.get("id"), str)
        and item["id"].strip()
    }
    for round_record in gate.get("rounds", []):
        progress = round_record.get("assessment", {}).get("progress", {})
        for candidate in progress.get("new_candidates", []):
            candidate_id = candidate if isinstance(candidate, str) else (
                candidate.get("id") if isinstance(candidate, dict) else None
            )
            if isinstance(candidate_id, str) and candidate_id.strip():
                ids.add(candidate_id.strip())
    return ids


def _target_ids(value: Any) -> list[str]:
    _require_non_empty(value, "objection requires target")
    result = list(dict.fromkeys(part.strip() for part in value.split(",") if part.strip()))
    if not result:
        raise TransitionError("objection requires target")
    return result


def add_challenge(gate: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    if gate.get("status") != "debating":
        raise TransitionError("gate is not debating")
    if gate.get("round", 0) >= gate.get("max_rounds", 0):
        raise TransitionError("dialectic round limit reached")
    if gate.get("rounds") and "assessment" not in gate["rounds"][-1]:
        raise TransitionError("current debate round is incomplete")
    objections = payload.get("objections") if isinstance(payload, dict) else None
    if not isinstance(objections, list) or not 1 <= len(objections) <= 3:
        raise TransitionError("challenge requires 1 to 3 objections")
    seen: set[str] = set()
    known_candidates = _candidate_ids(gate)
    for objection in objections:
        if not isinstance(objection, dict):
            raise TransitionError("each objection must be an object")
        for field in ("id", "failure_condition", "alternative"):
            _require_non_empty(objection.get(field), f"objection requires {field}")
        targets = _target_ids(objection.get("target"))
        unknown_targets = [target for target in targets if target not in known_candidates]
        if unknown_targets:
            raise TransitionError(
                f"objection has unknown target(s): {', '.join(unknown_targets)}"
            )
        evidence_needed = objection.get("evidence_needed")
        if isinstance(evidence_needed, str):
            _require_non_empty(evidence_needed, "objection requires evidence_needed")
        elif not (
            isinstance(evidence_needed, list)
            and evidence_needed
            and all(isinstance(item, str) and item.strip() for item in evidence_needed)
        ):
            raise TransitionError("objection requires evidence_needed")
        if objection["id"] in seen:
            raise TransitionError("objection ids must be unique within a round")
        seen.add(objection["id"])
    updated = deepcopy(gate)
    updated["rounds"].append({"number": updated["round"] + 1, "challenge": deepcopy(payload)})
    return updated


def add_response(gate: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    if gate.get("status") != "debating" or not gate.get("rounds"):
        raise TransitionError("no challenge is awaiting a response")
    current = gate["rounds"][-1]
    if "response" in current or "assessment" in current:
        raise TransitionError("current challenge already has a response")
    responses = payload.get("responses") if isinstance(payload, dict) else None
    expected = {item["id"] for item in current["challenge"]["objections"]}
    if not isinstance(responses, list) or any(not isinstance(item, dict) for item in responses):
        raise TransitionError("each response must be an object")
    response_ids = [item.get("objection_id") for item in responses]
    if len(response_ids) != len(expected) or set(response_ids) != expected:
        raise TransitionError("response must address every objection exactly once")
    for response in responses:
        if response.get("disposition") not in {"accept", "rebut", "unknown"}:
            raise TransitionError("response disposition must be accept, rebut, or unknown")
        _require_non_empty(response.get("answer"), "response requires an answer")
        if not isinstance(response.get("evidence"), list):
            raise TransitionError("response evidence must be a list")
    updated = deepcopy(gate)
    updated["rounds"][-1]["response"] = deepcopy(payload)
    return updated


def add_assessment(gate: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    if gate.get("status") != "debating" or not gate.get("rounds"):
        raise TransitionError("no response is awaiting assessment")
    current = gate["rounds"][-1]
    if "response" not in current or "assessment" in current:
        raise TransitionError("assessment requires one unassessed response")
    assessments = payload.get("assessments") if isinstance(payload, dict) else None
    expected = {item["id"] for item in current["challenge"]["objections"]}
    if not isinstance(assessments, list) or any(not isinstance(item, dict) for item in assessments):
        raise TransitionError("each assessment must be an object")
    assessment_ids = [item.get("objection_id") for item in assessments]
    if len(assessment_ids) != len(expected) or set(assessment_ids) != expected:
        raise TransitionError("assessment must cover every objection exactly once")
    for assessment in assessments:
        if assessment.get("status") not in {"resolved", "partial", "unresolved"}:
            raise TransitionError("assessment status must be resolved, partial, or unresolved")
        _require_non_empty(assessment.get("reason"), "assessment requires a reason")
    progress = payload.get("progress")
    if not isinstance(progress, dict) or not all(isinstance(progress.get(key), list) for key in ("new_candidates", "new_evidence")):
        raise TransitionError("assessment requires progress lists")
    updated = deepcopy(gate)
    updated["rounds"][-1]["assessment"] = deepcopy(payload)
    updated["round"] += 1
    return updated


def dialectic_evidence(gate: dict[str, Any]) -> dict[str, Any]:
    snapshot = {
        "schema": gate.get("schema"),
        "gate_id": gate.get("gate_id"),
        "gate_type": gate.get("gate_type"),
        "question": gate.get("question"),
        "max_rounds": gate.get("max_rounds"),
        "round": gate.get("round"),
        "actors": gate.get("actors"),
        "submissions": gate.get("submissions"),
        "rounds": gate.get("rounds"),
        "conclusion": gate.get("conclusion"),
    }
    encoded = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return {"sha256": sha256(encoded).hexdigest(), "snapshot": snapshot}


def close_gate(gate: dict[str, Any], conclusion: dict[str, Any], *, signer: Signer) -> dict[str, Any]:
    if gate.get("status") != "debating":
        raise TransitionError("only a debating gate can close")
    rounds = gate.get("rounds")
    if not isinstance(rounds, list) or not rounds:
        raise TransitionError("dialectic gate requires at least one completed adversarial round")
    if any(not isinstance(item, dict) or "assessment" not in item for item in rounds):
        raise TransitionError("dialectic gate has an incomplete adversarial round")
    updated = _finalize_gate(gate, conclusion)
    return sign_gate(updated, signer)


def _finalize_gate(gate: dict[str, Any], conclusion: dict[str, Any]) -> dict[str, Any]:
    for field in ("consensus", "disputed", "rejected"):
        if not isinstance(conclusion.get(field), list):
            raise TransitionError(f"conclusion requires {field} list")
    signoffs = conclusion.get("signoffs")
    allowed_signoffs = {"accept", "accept_with_disputes"}
    if not isinstance(signoffs, dict) or set(signoffs) != ROLES or any(value not in allowed_signoffs for value in signoffs.values()):
        raise TransitionError("conclusion requires A and B signoffs")
    _require_non_empty(conclusion.get("rationale"), "conclusion requires rationale")
    if not isinstance(conclusion.get("deferred"), list):
        raise TransitionError("conclusion requires deferred list")

    for item in conclusion["disputed"]:
        if not isinstance(item, dict):
            raise TransitionError("every disputed entry requires id, candidate and reason")
        for field in ("id", "candidate", "reason"):
            _require_non_empty(item.get(field), "every disputed entry requires id, candidate and reason")

    def conclusion_ids(values: list[Any]) -> set[str]:
        ids: set[str] = set()
        for value in values:
            candidate_id = value if isinstance(value, str) else value.get("candidate") if isinstance(value, dict) else None
            if isinstance(candidate_id, str):
                ids.add(candidate_id)
        return ids

    accounted = set().union(*(conclusion_ids(conclusion[field])
                              for field in ("consensus", "disputed", "rejected", "deferred")))
    generated = {
        item["id"] for submission in gate.get("submissions", {}).values()
        for item in submission.get("candidates", []) if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    for round_record in gate.get("rounds", []):
        for candidate in round_record.get("assessment", {}).get("progress", {}).get("new_candidates", []):
            if isinstance(candidate, str):
                generated.add(candidate)
            elif isinstance(candidate, dict) and isinstance(candidate.get("id"), str):
                generated.add(candidate["id"])
    if not generated.issubset(accounted):
        missing = ", ".join(sorted(generated - accounted))
        raise TransitionError(f"conclusion must account for every generated candidate: {missing}")
    if not accounted.issubset(generated):
        unknown = ", ".join(sorted(accounted - generated))
        raise TransitionError(f"conclusion contains unknown candidate: {unknown}")
    disputed_ids = {
        item.get("id") for item in conclusion["disputed"] if isinstance(item, dict)
    }
    for round_record in gate.get("rounds", []):
        assessment = round_record.get("assessment", {})
        for item in assessment.get("assessments", []):
            if item.get("status") in {"partial", "unresolved"} and item.get("objection_id") not in disputed_ids:
                raise TransitionError(f"unresolved objection {item.get('objection_id')} must be preserved as disputed")
    updated = deepcopy(gate)
    updated["status"] = "completed"
    updated["conclusion"] = deepcopy(conclusion)
    updated["completed_at"] = datetime.now(timezone.utc).isoformat()
    updated["completion_evidence"] = dialectic_evidence(updated)
    return updated


def verify_completed_gate(gate: dict[str, Any], gate_id: str, *, signer: Signer) -> dict[str, Any]:
    if gate.get("schema") != "journey-dialectic/v1" or gate.get("gate_id") != gate_id:
        raise TransitionError(f"dialectic gate {gate_id} identity is invalid")
    if gate.get("status") != "completed":
        raise TransitionError(f"dialectic gate {gate_id} is not completed")
    if signer is not None:
        verify_gate_signature(gate, signer)
    gate_type = gate.get("gate_type")
    question = gate.get("question")
    max_rounds = gate.get("max_rounds")
    if not isinstance(gate_type, str) or not isinstance(question, str) or type(max_rounds) is not int:
        raise TransitionError(f"dialectic gate {gate_id} contract is invalid")
    replayed = new_gate(gate_id, gate_type, question, max_rounds, signer=signer)
    actors = gate.get("actors")
    submissions = gate.get("submissions")
    if not isinstance(actors, dict) or set(actors) != ROLES or not isinstance(submissions, dict) or set(submissions) != ROLES:
        raise TransitionError(f"dialectic gate {gate_id} requires two blind submissions")
    for role in ("A", "B"):
        replayed = submit_blind(replayed, role, actors[role], submissions[role])
    replayed = reveal_gate(replayed)
    replayed = sign_gate(replayed, signer)
    rounds = gate.get("rounds")
    if not isinstance(rounds, list) or not rounds or len(rounds) > max_rounds:
        raise TransitionError(f"dialectic gate {gate_id} has invalid rounds")
    for index, record in enumerate(rounds, start=1):
        if not isinstance(record, dict) or record.get("number") != index:
            raise TransitionError(f"dialectic gate {gate_id} has invalid round numbering")
        if not all(isinstance(record.get(key), dict) for key in ("challenge", "response", "assessment")):
            raise TransitionError(f"dialectic gate {gate_id} has an incomplete adversarial round")
        replayed = add_challenge(replayed, record["challenge"])
        replayed = add_response(replayed, record["response"])
        replayed = add_assessment(replayed, record["assessment"])
        replayed = sign_gate(replayed, signer)
    if gate.get("round") != replayed.get("round"):
        raise TransitionError(f"dialectic gate {gate_id} round count is invalid")
    conclusion = gate.get("conclusion")
    if not isinstance(conclusion, dict):
        raise TransitionError(f"dialectic gate {gate_id} conclusion is invalid")
    replayed = close_gate(replayed, conclusion, signer=signer)
    evidence = dialectic_evidence(gate)
    replayed_evidence = dialectic_evidence(replayed)
    if evidence["snapshot"] != replayed_evidence["snapshot"]:
        raise TransitionError(f"dialectic gate {gate_id} is not a valid protocol replay")
    seal = gate.get("completion_evidence")
    if not isinstance(seal, dict) or seal.get("sha256") != evidence["sha256"]:
        raise TransitionError(f"dialectic gate {gate_id} evidence seal is invalid")
    return evidence

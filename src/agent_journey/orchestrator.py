"""Dialectical deliberation orchestrator (Task 3).

This module provides :func:`run_deliberation` — a vendor-neutral, resumable
orchestrator that drives a full dialectical decision gate through every phase
defined by :mod:`agent_journey.dialectic`, using an injected pair of
``AgentDriver`` instances.

Design highlights
-----------------
* **Driver injection**: accepts ``drivers={"A": driver_a, "B": driver_b}``
  (instances implementing the ``AgentDriver`` protocol).  No platform adapter
  is imported here; CLI resolves names through a ``DriverRegistry``.
* **Concurrent proposals**: the two proposal invocations run in parallel via
  ``ThreadPoolExecutor(max_workers=2)``.  Each worker returns an
  ``AgentArtifact``; the parent orchestrator does all disk I/O serially after
  both futures resolve.
* **Blind prompts**: proposal prompts contain only the question and the
  protocol schema — never the other role's data.
* **Resumability**: the gate file (``journey/dialectics/<gate>.json``) is the
  single source of truth.  Phases already recorded there are never reinvoked.
  A crash leaves the gate in a consistent signed state; re-running resumes
  from the first incomplete phase.
* **Artifact persistence**: every ``AgentArtifact`` is written atomically to
  ``journey/dialectic-artifacts/<gate>/<request-id>.json`` with its sha256
  recorded in a manifest.  Workers return artifacts in memory; the parent
  writes them under the journey lock.
* **Early-stop rule**: if two consecutive assessment rounds both report
  ``new_candidates == []`` **and** ``new_evidence == []``, debating stops and
  the orchestrator proceeds to signoff/close.
* **Dispute preservation**: unresolved or partial objections are collected
  into the ``disputed`` list of the conclusion.
* **Atomic conclusion**: signoff opinions from A and B are collected
  separately, then merged by the orchestrator — only items both agree on go
  into ``consensus``; anything else goes into ``disputed`` or ``deferred``.
* **Dry-run**: ``dry_run=True`` returns a ``planned_invocations`` list with
  zero disk writes and zero driver invocations.
* **Recoverable errors**: a ``DeliberationError`` is raised for any
  unrecoverable condition; the gate is not modified when it cannot be
  advanced safely.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .core import TransitionError
from .dialectic import (
    ALLOWED_GATE_TYPES,
    add_assessment,
    add_challenge,
    add_response,
    close_gate,
    new_gate,
    reveal_gate,
    sign_gate,
    submit_blind,
    verify_gate_signature,
)
from .drivers.types import AgentArtifact, AgentRequest, DriverError
from .io_utils import atomic_write_json, journey_lock
from .signing import Signer


# ---------------------------------------------------------------------------
# Public error type
# ---------------------------------------------------------------------------

class DeliberationError(Exception):
    """Raised when the orchestrator cannot safely advance the gate."""


# ---------------------------------------------------------------------------
# Phase identifiers (string constants used in artifact phase field)
# ---------------------------------------------------------------------------

PHASE_PROPOSAL = "proposal"
PHASE_CHALLENGE = "challenge"
PHASE_RESPONSE = "response"
PHASE_ASSESSMENT = "assessment"
PHASE_SIGNOFF = "signoff"


# ---------------------------------------------------------------------------
# Value objects
# ---------------------------------------------------------------------------

@dataclass
class OrchestrationState:
    """Lightweight snapshot of where a gate currently stands."""
    gate_id: str
    gate_status: str
    rounds_completed: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def is_complete(self) -> bool:
        return self.gate_status == "completed"


# ---------------------------------------------------------------------------
# JSON schema stubs for each phase (used in request.json_schema)
# ---------------------------------------------------------------------------

_SCHEMA_PROPOSAL: dict[str, Any] = {
    "type": "object",
    "required": ["candidates"],
    "properties": {
        "candidates": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "required": ["id", "claim"],
                "properties": {
                    "id": {"type": "string", "minLength": 1},
                    "claim": {"type": "string", "minLength": 1},
                },
                "additionalProperties": True,
            },
        },
        "recommendation": {"type": "array"},
        "coverage": {"type": "array"},
    },
    "additionalProperties": True,
}

_SCHEMA_CHALLENGE: dict[str, Any] = {
    "type": "object",
    "required": ["objections"],
    "properties": {
        "objections": {
            "type": "array",
            "minItems": 1,
            "maxItems": 3,
            "items": {
                "type": "object",
                "required": [
                    "id", "target", "failure_condition",
                    "evidence_needed", "alternative",
                ],
                "properties": {
                    "id": {"type": "string", "minLength": 1},
                    "target": {"type": "string", "minLength": 1},
                    "failure_condition": {"type": "string", "minLength": 1},
                    "evidence_needed": {
                        "anyOf": [
                            {"type": "string", "minLength": 1},
                            {
                                "type": "array",
                                "minItems": 1,
                                "items": {"type": "string", "minLength": 1},
                            },
                        ]
                    },
                    "alternative": {"type": "string", "minLength": 1},
                },
                "additionalProperties": True,
            },
        }
    },
    "additionalProperties": True,
}

_SCHEMA_RESPONSE: dict[str, Any] = {
    "type": "object",
    "required": ["responses"],
    "properties": {"responses": {"type": "array"}},
    "additionalProperties": True,
}

_SCHEMA_ASSESSMENT: dict[str, Any] = {
    "type": "object",
    "required": ["assessments", "progress"],
    "properties": {
        "assessments": {"type": "array"},
        "progress": {
            "type": "object",
            "required": ["new_candidates", "new_evidence"],
            "properties": {
                "new_candidates": {"type": "array"},
                "new_evidence": {"type": "array"},
            },
            "additionalProperties": False,
        },
    },
    "additionalProperties": True,
}

_CLASSIFICATION_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["candidate", "disposition", "reason"],
    "properties": {
        "candidate": {"type": "string"},
        "disposition": {
            "type": "string",
            "enum": ["consensus", "disputed", "rejected", "deferred"],
        },
        "reason": {"type": "string"},
    },
    "additionalProperties": True,
}

_CLASSIFICATION_OBJECT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": {
        "type": "object",
        "required": ["disposition", "reason"],
        "properties": {
            "disposition": {
                "type": "string",
                "enum": ["consensus", "disputed", "rejected", "deferred"],
            },
            "reason": {"type": "string"},
        },
        "additionalProperties": True,
    },
}

_SCHEMA_SIGNOFF: dict[str, Any] = {
    "type": "object",
    "required": ["decision", "rationale", "classifications"],
    "properties": {
        "decision": {
            "type": "string",
            "enum": ["accept", "accept_with_disputes"],
        },
        "rationale": {"type": "string"},
        "classifications": {
            "anyOf": [
                {
                    "type": "array",
                    "items": _CLASSIFICATION_ITEM_SCHEMA,
                },
                _CLASSIFICATION_OBJECT_SCHEMA,
            ]
        },
    },
    "additionalProperties": True,
}

_PHASE_SCHEMA: dict[str, dict[str, Any]] = {
    PHASE_PROPOSAL: _SCHEMA_PROPOSAL,
    PHASE_CHALLENGE: _SCHEMA_CHALLENGE,
    PHASE_RESPONSE: _SCHEMA_RESPONSE,
    PHASE_ASSESSMENT: _SCHEMA_ASSESSMENT,
    PHASE_SIGNOFF: _SCHEMA_SIGNOFF,
}


# ---------------------------------------------------------------------------
# Artifact persistence helpers
# ---------------------------------------------------------------------------

def _artifact_dir(root: Path, gate_id: str) -> Path:
    return root / "journey" / "dialectic-artifacts" / gate_id


def _artifact_path(root: Path, gate_id: str, request_id: str) -> Path:
    return _artifact_dir(root, gate_id) / f"{request_id}.json"


def _manifest_path(root: Path, gate_id: str) -> Path:
    return _artifact_dir(root, gate_id) / "manifest.json"


def _load_manifest(root: Path, gate_id: str) -> dict[str, Any]:
    path = _manifest_path(root, gate_id)
    if not path.exists():
        return {}
    return json.loads(path.read_text())


def _persist_artifact(
    root: Path, gate_id: str, artifact: AgentArtifact
) -> str:
    """Write artifact atomically and update the manifest; return sha256."""
    data = artifact.as_dict()
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
    sha = hashlib.sha256(raw).hexdigest()

    art_path = _artifact_path(root, gate_id, artifact.request_id)
    art_path.parent.mkdir(parents=True, exist_ok=True)
    # Write raw bytes exactly (so the hash is stable on re-read)
    _atomic_write_bytes(art_path, raw)

    manifest = _load_manifest(root, gate_id)
    manifest[artifact.request_id] = {
        "sha256": sha,
        "phase": artifact.phase,
        "role": artifact.role,
        "written_at": datetime.now(timezone.utc).isoformat(),
    }
    atomic_write_json(_manifest_path(root, gate_id), manifest)
    return sha


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write *data* to *path* atomically (temp file + os.replace + fsync)."""
    import os
    import tempfile
    path = path.resolve() if path.is_symlink() else path
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        dfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except Exception:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


# ---------------------------------------------------------------------------
# Gate file helpers
# ---------------------------------------------------------------------------

def _gate_path(root: Path, gate_id: str) -> Path:
    if not gate_id or any(part in {"", ".", ".."} for part in Path(gate_id).parts) or Path(gate_id).name != gate_id:
        raise DeliberationError("gate_id must be a safe filename component")
    return root / "journey" / "dialectics" / f"{gate_id}.json"


def _load_gate(root: Path, gate_id: str) -> dict[str, Any] | None:
    path = _gate_path(root, gate_id)
    if not path.exists():
        return None
    return json.loads(path.read_text())


def _save_gate(root: Path, gate_id: str, gate: dict[str, Any]) -> None:
    path = _gate_path(root, gate_id)
    atomic_write_json(path, gate)


# ---------------------------------------------------------------------------
# Prompt builders
# ---------------------------------------------------------------------------

def _proposal_prompt(question: str, gate_type: str, role: str) -> str:
    schema_text = json.dumps(_SCHEMA_PROPOSAL, ensure_ascii=False, indent=2)
    return (
        f"You are role {role} in a dialectical decision gate.\n"
        f"Gate type: {gate_type}\n"
        f"Question: {question}\n\n"
        "Produce your independent proposal as JSON matching the schema below.\n"
        "Do NOT include any output from other roles — this is a blind submission.\n\n"
        f"Schema:\n{schema_text}\n"
    )


def _challenge_prompt(
    question: str,
    gate_type: str,
    role: str,
    revealed_submissions: dict[str, Any],
    prior_rounds: list[dict[str, Any]],
) -> str:
    schema_text = json.dumps(_SCHEMA_CHALLENGE, ensure_ascii=False, indent=2)
    context = json.dumps(
        {"submissions": revealed_submissions, "prior_rounds": prior_rounds},
        ensure_ascii=False,
        indent=2,
    )
    return (
        f"You are role {role} (challenger) in a dialectical decision gate.\n"
        f"Gate type: {gate_type}\n"
        f"Question: {question}\n\n"
        "Both sides' proposals and all prior rounds are shown below.\n"
        "Produce a challenge as JSON matching the schema below.\n\n"
        f"Context:\n{context}\n\n"
        f"Schema:\n{schema_text}\n"
    )


def _response_prompt(
    question: str,
    gate_type: str,
    role: str,
    current_round: dict[str, Any],
) -> str:
    schema_text = json.dumps(_SCHEMA_RESPONSE, ensure_ascii=False, indent=2)
    context = json.dumps({"current_round": current_round}, ensure_ascii=False, indent=2)
    return (
        f"You are role {role} (respondent) in a dialectical decision gate.\n"
        f"Gate type: {gate_type}\n"
        f"Question: {question}\n\n"
        "Respond to the challenge below.\n\n"
        f"Context:\n{context}\n\n"
        f"Schema:\n{schema_text}\n"
    )


def _assessment_prompt(
    question: str,
    gate_type: str,
    role: str,
    current_round: dict[str, Any],
) -> str:
    schema_text = json.dumps(_SCHEMA_ASSESSMENT, ensure_ascii=False, indent=2)
    context = json.dumps({"current_round": current_round}, ensure_ascii=False, indent=2)
    return (
        f"You are role {role} (assessor) in a dialectical decision gate.\n"
        f"Gate type: {gate_type}\n"
        f"Question: {question}\n\n"
        "Assess the response to the challenge below.\n\n"
        f"Context:\n{context}\n\n"
        f"Schema:\n{schema_text}\n"
    )


def _signoff_prompt(
    question: str,
    gate_type: str,
    role: str,
    gate_summary: dict[str, Any],
) -> str:
    schema_text = json.dumps(_SCHEMA_SIGNOFF, ensure_ascii=False, indent=2)
    summary_text = json.dumps(gate_summary, ensure_ascii=False, indent=2)
    return (
        f"You are role {role} in a dialectical decision gate.\n"
        f"Gate type: {gate_type}\n"
        f"Question: {question}\n\n"
        "The deliberation is complete. Provide your closure recommendation.\n\n"
        f"Gate summary:\n{summary_text}\n\n"
        f"Schema:\n{schema_text}\n"
    )


# ---------------------------------------------------------------------------
# Concurrency helper
# ---------------------------------------------------------------------------

def _invoke_concurrent(
    drivers: dict[str, Any],
    requests: dict[str, AgentRequest],
) -> tuple[dict[str, AgentArtifact], dict[str, Exception]]:
    """Invoke two driver requests concurrently; return (results, errors).

    Both futures are submitted before either is awaited (true parallelism).
    Failures are collected, not raised, so the caller can persist any
    successful side before surfacing the error (resume support).
    """
    results: dict[str, AgentArtifact] = {}
    errors: dict[str, Exception] = {}

    def _run(role: str, req: AgentRequest) -> AgentArtifact:
        return drivers[role].invoke(req)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {
            pool.submit(_run, role, req): role for role, req in requests.items()
        }
        for future in as_completed(futures):
            role = futures[future]
            exc = future.exception()
            if exc is not None:
                errors[role] = exc
            else:
                results[role] = future.result()
    return results, errors


# ---------------------------------------------------------------------------
# Early-stop rule helpers
# ---------------------------------------------------------------------------

def _has_progress(assessment_payload: dict[str, Any]) -> bool:
    progress = assessment_payload.get("progress", {})
    return bool(progress.get("new_candidates")) or bool(progress.get("new_evidence"))


def _should_early_stop(gate: dict[str, Any]) -> bool:
    """Return True if the last two rounds both have empty progress."""
    rounds = gate.get("rounds", [])
    if len(rounds) < 2:
        return False
    last_two = rounds[-2:]
    return all(
        not _has_progress(r.get("assessment", {}))
        for r in last_two
    )


# ---------------------------------------------------------------------------
# Conclusion builder
# ---------------------------------------------------------------------------

def _build_conclusion(
    gate: dict[str, Any],
    signoff_a: dict[str, Any],
    signoff_b: dict[str, Any],
) -> dict[str, Any]:
    """Merge A and B per-candidate signoff classifications into a conclusion.

    Rules:
    - ``consensus``: both sides classify the candidate as "consensus".
    - ``rejected``: both sides classify as "rejected".
    - ``deferred``: both sides classify as "deferred".
    - ``disputed``: either side classifies as "disputed", OR the two sides
      disagree, OR the candidate is the target of a partial/unresolved
      objection in any round.
    - Missing classification for any generated candidate → DeliberationError.
    - Duplicate classification for a candidate → DeliberationError.
    - Unknown candidate (not generated) → DeliberationError.
    - Invalid disposition value → DeliberationError.
    """
    from .drivers.schema import SchemaError, validate_instance

    # Validate signoff payloads against schema (catches bad decision enum, etc.)
    for label, payload in (("A", signoff_a), ("B", signoff_b)):
        try:
            validate_instance(payload, _SCHEMA_SIGNOFF)
        except SchemaError as exc:
            raise DeliberationError(
                f"signoff from {label} fails schema: {exc}"
            ) from exc

    # Gather all candidate ids generated during the gate (ordered)
    generated_ids: list[str] = []
    seen: set[str] = set()

    def _add(cid: str) -> None:
        if isinstance(cid, str) and cid and cid not in seen:
            seen.add(cid)
            generated_ids.append(cid)

    for submission in gate.get("submissions", {}).values():
        for item in submission.get("candidates", []):
            if isinstance(item, dict):
                _add(item.get("id", ""))

    for round_record in gate.get("rounds", []):
        for cand in round_record.get("assessment", {}).get("progress", {}).get("new_candidates", []):
            if isinstance(cand, str):
                _add(cand)
            elif isinstance(cand, dict):
                _add(cand.get("id", ""))

    generated_set = set(generated_ids)
    _VALID_DISPOSITIONS = {"consensus", "disputed", "rejected", "deferred"}

    def _parse_classifications(payload: dict[str, Any], label: str) -> dict[str, dict[str, Any]]:
        """Return {candidate_id: {disposition, reason}} from list or object form."""
        raw = payload.get("classifications")
        result: dict[str, dict[str, Any]] = {}
        if isinstance(raw, list):
            for item in raw:
                if not isinstance(item, dict):
                    raise DeliberationError(
                        f"signoff {label}: classification item must be an object"
                    )
                cid = item.get("candidate")
                disp = item.get("disposition")
                reason = item.get("reason", "")
                if not isinstance(cid, str) or not cid:
                    raise DeliberationError(
                        f"signoff {label}: classification item missing 'candidate'"
                    )
                if disp not in _VALID_DISPOSITIONS:
                    raise DeliberationError(
                        f"signoff {label}: unknown disposition {disp!r} for {cid}"
                    )
                if cid in result:
                    raise DeliberationError(
                        f"signoff {label}: duplicate classification for {cid}"
                    )
                if cid not in generated_set:
                    raise DeliberationError(
                        f"signoff {label}: unknown candidate {cid!r}"
                    )
                result[cid] = {"disposition": disp, "reason": reason}
        elif isinstance(raw, dict):
            for cid, val in raw.items():
                if not isinstance(val, dict):
                    raise DeliberationError(
                        f"signoff {label}: classification entry for {cid} must be an object"
                    )
                disp = val.get("disposition")
                reason = val.get("reason", "")
                if disp not in _VALID_DISPOSITIONS:
                    raise DeliberationError(
                        f"signoff {label}: unknown disposition {disp!r} for {cid}"
                    )
                if cid not in generated_set:
                    raise DeliberationError(
                        f"signoff {label}: unknown candidate {cid!r}"
                    )
                result[cid] = {"disposition": disp, "reason": reason}
        else:
            raise DeliberationError(
                f"signoff {label}: 'classifications' must be a list or object"
            )
        return result

    cls_a = _parse_classifications(signoff_a, "A")
    cls_b = _parse_classifications(signoff_b, "B")

    # Every generated candidate must be classified by both sides
    missing_a = generated_set - cls_a.keys()
    if missing_a:
        raise DeliberationError(
            f"signoff A missing classifications for: {', '.join(sorted(missing_a))}"
        )
    missing_b = generated_set - cls_b.keys()
    if missing_b:
        raise DeliberationError(
            f"signoff B missing classifications for: {', '.join(sorted(missing_b))}"
        )

    # Collect unresolved objection targets -> forced disputed regardless of signoff.
    # New gates store normalized ``targets``; raw historical gates are parsed
    # from the comma-separated ``target`` field for backward compatibility.
    forced_disputed: dict[str, list[dict[str, Any]]] = {}
    for round_record in gate.get("rounds", []):
        challenge = round_record.get("challenge", {})
        assessment = round_record.get("assessment", {})
        assessments_map = {
            a["objection_id"]: a
            for a in assessment.get("assessments", [])
            if isinstance(a, dict) and "objection_id" in a
        }
        for obj in challenge.get("objections", []):
            obj_id = obj.get("id", "")
            assessed = assessments_map.get(obj_id, {})
            if assessed.get("status") not in {"partial", "unresolved"}:
                continue
            raw_targets = obj.get("targets")
            if isinstance(raw_targets, list):
                target_ids = list(dict.fromkeys(
                    target.strip() for target in raw_targets
                    if isinstance(target, str) and target.strip()
                ))
            else:
                target = obj.get("target", "")
                target_ids = list(dict.fromkeys(
                    part.strip() for part in target.split(",") if part.strip()
                )) if isinstance(target, str) else []
            unknown = [target for target in target_ids if target not in generated_set]
            if not target_ids or unknown:
                detail = ", ".join(unknown) if unknown else "<empty>"
                raise DeliberationError(
                    f"unresolved objection {obj_id!r} has unknown target(s): {detail}"
                )
            for target_id in target_ids:
                forced_disputed.setdefault(target_id, []).append({
                    "id": obj_id,
                    "candidate": target_id,
                    "reason": assessed.get("reason", "unresolved objection"),
                    "signoffs": {
                        "A": cls_a[target_id],
                        "B": cls_b[target_id],
                    },
                })

    # Per-candidate merge
    consensus: list[str] = []
    rejected: list[str] = []
    deferred: list[str] = []
    disputed_entries: list[dict[str, Any]] = []
    disputed_set: set[str] = set()

    for cid in generated_ids:
        if cid in forced_disputed:
            disputed_set.add(cid)
            disputed_entries.extend(forced_disputed[cid])
            continue

        da = cls_a[cid]["disposition"]
        db = cls_b[cid]["disposition"]
        ra = cls_a[cid]["reason"]
        rb = cls_b[cid]["reason"]

        if da == "consensus" and db == "consensus":
            consensus.append(cid)
        elif da == "rejected" and db == "rejected":
            rejected.append(cid)
        elif da == "deferred" and db == "deferred":
            deferred.append(cid)
        else:
            # Any mismatch, or either side says disputed → disputed
            disputed_set.add(cid)
            disputed_entries.append({
                "id": f"disp-{cid}",
                "candidate": cid,
                "reason": f"A: {ra} | B: {rb}",
                "signoffs": {
                    "A": cls_a[cid],
                    "B": cls_b[cid],
                },
            })

    # Determine final signoff values
    has_disputes = bool(disputed_entries)
    final_signoff_a = "accept_with_disputes" if has_disputes else "accept"
    final_signoff_b = "accept_with_disputes" if has_disputes else "accept"

    rationale_parts = [
        signoff_a.get("rationale", "Role A signed off."),
        signoff_b.get("rationale", "Role B signed off."),
    ]
    if disputed_entries:
        rationale_parts.append(f"{len(disputed_entries)} disputed item(s) preserved.")

    return {
        "consensus": consensus,
        "disputed": disputed_entries,
        "rejected": rejected,
        "deferred": deferred,
        "rationale": " | ".join(rationale_parts),
        "signoffs": {"A": final_signoff_a, "B": final_signoff_b},
    }



# ---------------------------------------------------------------------------
# Artifact lookup (resume support)
# ---------------------------------------------------------------------------

def _artifact_already_recorded(
    root: Path, gate_id: str, request_id: str, *,
    expected_role: str | None = None,
    expected_phase: str | None = None,
) -> bool:
    """Return True only if the manifest entry exists, is structurally valid,
    the artifact file is present, and the on-disk sha256 matches the manifest.

    Any inconsistency raises ``DeliberationError`` rather than returning False,
    so callers cannot silently re-invoke over a tampered artifact.
    """
    manifest = _load_manifest(root, gate_id)
    if request_id not in manifest:
        return False
    # Structurally validate the manifest entry
    entry = manifest[request_id]
    for required_key in ("sha256", "phase", "role"):
        if required_key not in entry:
            raise DeliberationError(
                f"artifact manifest entry for {request_id} is missing key {required_key!r}"
            )
    # Check the artifact file is actually on disk
    path = _artifact_path(root, gate_id, request_id)
    if not path.exists():
        raise DeliberationError(
            f"manifest records {request_id} but artifact file is missing"
        )
    # Verify sha256 matches
    raw = path.read_bytes()
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != entry["sha256"]:
        raise DeliberationError(
            f"artifact {request_id} sha256 mismatch: manifest={entry['sha256']}, "
            f"on-disk={actual_sha}"
        )
    # Optionally verify identity against manifest meta
    if expected_role is not None and entry.get("role") != expected_role:
        raise DeliberationError(
            f"artifact {request_id} manifest role {entry.get('role')!r} != expected {expected_role!r}"
        )
    if expected_phase is not None and entry.get("phase") != expected_phase:
        raise DeliberationError(
            f"artifact {request_id} manifest phase {entry.get('phase')!r} != expected {expected_phase!r}"
        )
    return True


def _request_id_for(gate_id: str, role: str, phase: str, round_num: int = 0) -> str:
    """Deterministic request-id for a given gate/role/phase/round.

    Using a deterministic id means re-running the same phase yields the same
    request_id, so the manifest lookup works correctly for idempotency.
    """
    slug = f"{gate_id}:{role}:{phase}:{round_num}"
    return hashlib.sha256(slug.encode()).hexdigest()[:32]


# ---------------------------------------------------------------------------
# Main orchestration entry point
# ---------------------------------------------------------------------------

def run_deliberation(
    root: Path,
    *,
    gate_id: str,
    gate_type: str,
    question: str,
    max_rounds: int = 4,
    drivers: dict[str, Any],
    signer: Signer,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Orchestrate a complete dialectical deliberation gate.

    Parameters
    ----------
    root:
        Journey root directory (same convention as ``agent-journey`` CLI).
    gate_id:
        Identifier for the gate (safe filename component).
    gate_type:
        One of ``candidate_generation``, ``selection``, ``decision``.
    question:
        The question posed to both agents.
    max_rounds:
        Maximum number of adversarial debate rounds (1–10).
    drivers:
        Dict mapping ``"A"`` and ``"B"`` to ``AgentDriver`` instances.
    signer:
        HMAC signer used to sign/verify gate state transitions.
    dry_run:
        If True, return a plan dict with zero writes and zero driver calls.

    Returns
    -------
    dict:
        ``{"status": "ok", "gate_id": ..., "gate_status": "completed", ...}``
        On dry_run: ``{"dry_run": True, "planned_invocations": [...], ...}``
    """
    if "A" not in drivers or "B" not in drivers:
        raise DeliberationError("drivers must contain both 'A' and 'B' keys")
    try:
        _gate_path(root, gate_id)
    except DeliberationError:
        raise
    if gate_type not in ALLOWED_GATE_TYPES:
        allowed = ", ".join(sorted(ALLOWED_GATE_TYPES))
        raise DeliberationError(
            f"unsupported dialectic gate type: {gate_type}; allowed: {allowed}"
        )
    if not isinstance(question, str) or not question.strip():
        raise DeliberationError("dialectic question must be non-empty")
    if type(max_rounds) is not int or not 1 <= max_rounds <= 10:
        raise DeliberationError("max_rounds must be between 1 and 10")

    # --- Dry run: emit plan without touching disk or drivers ---
    if dry_run:
        planned = [
            {"role": "A", "phase": PHASE_PROPOSAL},
            {"role": "B", "phase": PHASE_PROPOSAL},
            {"role": "B", "phase": PHASE_CHALLENGE, "round": 1},
            {"role": "A", "phase": PHASE_RESPONSE, "round": 1},
            {"role": "B", "phase": PHASE_ASSESSMENT, "round": 1},
            {"role": "A", "phase": PHASE_SIGNOFF},
            {"role": "B", "phase": PHASE_SIGNOFF},
        ]
        return {
            "dry_run": True,
            "gate_id": gate_id,
            "gate_type": gate_type,
            "question": question,
            "max_rounds": max_rounds,
            "planned_invocations": planned,
        }

    with journey_lock(root):
        return _run_deliberation_locked(
            root,
            gate_id=gate_id,
            gate_type=gate_type,
            question=question,
            max_rounds=max_rounds,
            drivers=drivers,
            signer=signer,
        )


def _run_deliberation_locked(
    root: Path,
    *,
    gate_id: str,
    gate_type: str,
    question: str,
    max_rounds: int,
    drivers: dict[str, Any],
    signer: Signer,
) -> dict[str, Any]:
    # ---- Phase 1: load or init gate ----
    gate = _load_gate(root, gate_id)
    if gate is None:
        gate = new_gate(gate_id, gate_type, question, max_rounds, signer=signer)
        _save_gate(root, gate_id, gate)
    else:
        # Verify signature on existing gate before trusting it
        try:
            verify_gate_signature(gate, signer)
        except TransitionError as exc:
            raise DeliberationError(f"gate signature verification failed: {exc}") from exc

    # Already completed — idempotent no-op
    if gate.get("status") == "completed":
        state = OrchestrationState(
            gate_id=gate_id,
            gate_status="completed",
            rounds_completed=gate.get("round", 0),
        )
        return {
            "status": "ok",
            "gate_id": gate_id,
            "gate_status": "completed",
            "early_stop": False,
            "rounds": gate.get("round", 0),
            "_state": state,
        }

    early_stop = False

    # ---- Phase 2: blind proposals (concurrent) ----
    if gate.get("status") == "blind_collection":
        gate = _run_proposals(root, gate, gate_id, gate_type, question, drivers, signer)

    # ---- Phase 3: debate rounds ----
    if gate.get("status") == "debating":
        gate, early_stop = _run_debate(root, gate, gate_id, gate_type, question, drivers, signer)

    # ---- Phase 4: signoff + close ----
    if gate.get("status") == "debating":
        gate = _run_close(root, gate, gate_id, gate_type, question, drivers, signer)

    _save_gate(root, gate_id, gate)
    state = OrchestrationState(
        gate_id=gate_id,
        gate_status=gate.get("status", "unknown"),
        rounds_completed=gate.get("round", 0),
    )
    return {
        "status": "ok",
        "gate_id": gate_id,
        "gate_status": gate.get("status"),
        "early_stop": early_stop,
        "rounds": gate.get("round", 0),
        "_state": state,
    }


def _run_proposals(
    root: Path,
    gate: dict[str, Any],
    gate_id: str,
    gate_type: str,
    question: str,
    drivers: dict[str, Any],
    signer: Signer,
) -> dict[str, Any]:
    """Submit blind proposals from A and B concurrently, then reveal."""
    submissions_done = set(gate.get("submissions", {}).keys())
    to_submit: dict[str, AgentRequest] = {}
    for role in ("A", "B"):
        if role in submissions_done:
            continue
        req_id = _request_id_for(gate_id, role, PHASE_PROPOSAL)
        req = AgentRequest(
            request_id=req_id,
            role=role,
            phase=PHASE_PROPOSAL,
            prompt=_proposal_prompt(question, gate_type, role),
            json_schema=_SCHEMA_PROPOSAL,
        )
        to_submit[role] = req

    if to_submit:
        # True concurrent launch — both futures submitted before either awaited.
        artifacts, errors = _invoke_concurrent(drivers, to_submit)
        # Serial disk writes for whatever succeeded (resume support).  Persist
        # every successful submission and advance the gate, so a failure on
        # one side never discards the other side's already-computed work.
        for role in ("A", "B"):
            artifact = artifacts.get(role)
            if artifact is None:
                continue
            _persist_artifact(root, gate_id, artifact)
            actor_id = _role_actor_id(drivers[role], role)
            try:
                gate = submit_blind(gate, role, actor_id, artifact.payload)
            except TransitionError as exc:
                raise DeliberationError(f"proposal from {role} failed validation: {exc}") from exc
            gate = sign_gate(gate, signer)
            _save_gate(root, gate_id, gate)
        if errors:
            msgs = "; ".join(f"{r}: {e}" for r, e in errors.items())
            raise DeliberationError(f"proposal driver failure — {msgs}")

    # Both submitted → reveal
    if set(gate.get("submissions", {}).keys()) == {"A", "B"}:
        gate = reveal_gate(gate)
        gate = sign_gate(gate, signer)
        _save_gate(root, gate_id, gate)

    return gate


def _run_debate(
    root: Path,
    gate: dict[str, Any],
    gate_id: str,
    gate_type: str,
    question: str,
    drivers: dict[str, Any],
    signer: Signer,
) -> tuple[dict[str, Any], bool]:
    """Run adversarial debate rounds until max_rounds or early-stop."""
    max_rounds = gate.get("max_rounds", 4)
    early_stop = False

    while gate.get("round", 0) < max_rounds and not early_stop:
        rounds = gate.get("rounds", [])
        current_round_num = gate.get("round", 0)

        # Determine what's already done in the current round
        if rounds and "assessment" in rounds[-1]:
            # Round completed — check early-stop
            if _should_early_stop(gate):
                early_stop = True
                break
            # Start a new round (unless we've hit the limit)
            if current_round_num >= max_rounds:
                break
            # Fall through to start new round
            round_record = None
        elif rounds and "response" in rounds[-1] and "assessment" not in rounds[-1]:
            round_record = rounds[-1]
            # Need assessment
        elif rounds and "challenge" in rounds[-1] and "response" not in rounds[-1]:
            round_record = rounds[-1]
            # Need response
        else:
            # Need challenge (start new round)
            round_record = None

        if round_record is None:
            # Start a new round: B challenges
            round_num = current_round_num + 1
            req_id = _request_id_for(gate_id, "B", PHASE_CHALLENGE, round_num)
            if not _artifact_already_recorded(root, gate_id, req_id, expected_role="B", expected_phase=PHASE_CHALLENGE):
                req = AgentRequest(
                    request_id=req_id,
                    role="B",
                    phase=PHASE_CHALLENGE,
                    prompt=_challenge_prompt(
                        question, gate_type, "B",
                        gate.get("submissions", {}),
                        gate.get("rounds", []),
                    ),
                    json_schema=_SCHEMA_CHALLENGE,
                )
                artifact = _invoke_single(drivers["B"], req)
                _persist_artifact(root, gate_id, artifact)
            else:
                artifact = _load_artifact_from_disk(root, gate_id, req_id, expected_role="B", expected_phase=PHASE_CHALLENGE)

            try:
                gate = add_challenge(gate, artifact.payload)
            except TransitionError as exc:
                raise DeliberationError(f"challenge failed validation: {exc}") from exc
            gate = sign_gate(gate, signer)
            _save_gate(root, gate_id, gate)
            round_record = gate["rounds"][-1]

        if "response" not in round_record:
            # A responds
            round_num = round_record.get("number", current_round_num + 1)
            req_id = _request_id_for(gate_id, "A", PHASE_RESPONSE, round_num)
            if not _artifact_already_recorded(root, gate_id, req_id, expected_role="A", expected_phase=PHASE_RESPONSE):
                req = AgentRequest(
                    request_id=req_id,
                    role="A",
                    phase=PHASE_RESPONSE,
                    prompt=_response_prompt(
                        question, gate_type, "A",
                        {"challenge": round_record.get("challenge")}
                    ),
                    json_schema=_SCHEMA_RESPONSE,
                )
                artifact = _invoke_single(drivers["A"], req)
                _persist_artifact(root, gate_id, artifact)
            else:
                artifact = _load_artifact_from_disk(root, gate_id, req_id, expected_role="A", expected_phase=PHASE_RESPONSE)

            try:
                gate = add_response(gate, artifact.payload)
            except TransitionError as exc:
                raise DeliberationError(f"response failed validation: {exc}") from exc
            gate = sign_gate(gate, signer)
            _save_gate(root, gate_id, gate)
            round_record = gate["rounds"][-1]

        if "assessment" not in round_record:
            # B assesses
            round_num = round_record.get("number", current_round_num + 1)
            req_id = _request_id_for(gate_id, "B", PHASE_ASSESSMENT, round_num)
            if not _artifact_already_recorded(root, gate_id, req_id, expected_role="B", expected_phase=PHASE_ASSESSMENT):
                req = AgentRequest(
                    request_id=req_id,
                    role="B",
                    phase=PHASE_ASSESSMENT,
                    prompt=_assessment_prompt(
                        question, gate_type, "B",
                        {
                            "challenge": round_record.get("challenge"),
                            "response": round_record.get("response"),
                        }
                    ),
                    json_schema=_SCHEMA_ASSESSMENT,
                )
                artifact = _invoke_single(drivers["B"], req)
                _persist_artifact(root, gate_id, artifact)
            else:
                artifact = _load_artifact_from_disk(root, gate_id, req_id, expected_role="B", expected_phase=PHASE_ASSESSMENT)

            try:
                gate = add_assessment(gate, artifact.payload)
            except TransitionError as exc:
                raise DeliberationError(f"assessment failed validation: {exc}") from exc
            gate = sign_gate(gate, signer)
            _save_gate(root, gate_id, gate)

            # After completing this round check early-stop for next iteration
            if _should_early_stop(gate):
                early_stop = True
                break

    return gate, early_stop


def _run_close(
    root: Path,
    gate: dict[str, Any],
    gate_id: str,
    gate_type: str,
    question: str,
    drivers: dict[str, Any],
    signer: Signer,
) -> dict[str, Any]:
    """Collect signoffs from A and B, build conclusion, call close_gate."""
    rounds = gate.get("rounds", [])
    if not rounds:
        raise DeliberationError("gate has no completed rounds; cannot close")

    # Collect signoffs from both roles
    signoffs: dict[str, dict[str, Any]] = {}
    for role in ("A", "B"):
        req_id = _request_id_for(gate_id, role, PHASE_SIGNOFF)
        if _artifact_already_recorded(root, gate_id, req_id, expected_role=role, expected_phase=PHASE_SIGNOFF):
            art = _load_artifact_from_disk(root, gate_id, req_id, expected_role=role, expected_phase=PHASE_SIGNOFF)
            signoffs[role] = art.payload
        else:
            gate_summary = {
                "gate_id": gate_id,
                "gate_type": gate_type,
                "question": question,
                "round": gate.get("round"),
                "submissions": gate.get("submissions"),
                "rounds": gate.get("rounds"),
            }
            req = AgentRequest(
                request_id=req_id,
                role=role,
                phase=PHASE_SIGNOFF,
                prompt=_signoff_prompt(question, gate_type, role, gate_summary),
                json_schema=_SCHEMA_SIGNOFF,
            )
            artifact = _invoke_single(drivers[role], req)
            _persist_artifact(root, gate_id, artifact)
            signoffs[role] = artifact.payload

    conclusion = _build_conclusion(gate, signoffs["A"], signoffs["B"])
    try:
        gate = close_gate(gate, conclusion, signer=signer)
    except TransitionError as exc:
        raise DeliberationError(f"close_gate failed: {exc}") from exc

    return gate


def _invoke_single(driver: Any, request: AgentRequest) -> AgentArtifact:
    """Invoke a driver for a non-concurrent phase; wrap failures."""
    try:
        return driver.invoke(request)
    except DeliberationError:
        raise
    except Exception as exc:
        raise DeliberationError(f"driver invocation failed for phase {request.phase!r}: {exc}") from exc


def _role_actor_id(driver: Any, role: str) -> str:
    """Build a stable, role-scoped actor identity from the driver's id.

    Both sides may run on the same platform (same ``driver_id``); the role
    suffix keeps the two actors independent and is deterministic so a
    resumed run reconstructs identical identities.  The process PID is
    deliberately not used.
    """
    try:
        driver_id = driver.probe().driver_id
    except Exception as exc:
        raise DeliberationError(f"cannot probe driver for role {role}: {exc}") from exc
    driver_id = str(driver_id).strip()
    if not driver_id:
        raise DeliberationError(f"driver for role {role} has an empty driver_id")
    return f"{driver_id}:{role}"


def _load_artifact_from_disk(
    root: Path,
    gate_id: str,
    request_id: str,
    *,
    expected_role: str | None = None,
    expected_phase: str | None = None,
) -> AgentArtifact:
    """Reconstruct an AgentArtifact from a persisted artifact JSON file.

    Enforcement (fail-closed on any tamper):
    - the artifact file must exist;
    - the manifest entry must exist and carry sha256/phase/role;
    - the on-disk bytes' sha256 must equal the manifest value;
    - the artifact's own request_id/role/phase must match the manifest entry
      and (when given) the expected role/phase.
    A mismatch raises ``DeliberationError``; callers must never re-invoke a
    driver to paper over the inconsistency.
    """
    manifest = _load_manifest(root, gate_id)
    entry = manifest.get(request_id)
    if not isinstance(entry, dict):
        raise DeliberationError(
            f"artifact {request_id} has no valid manifest entry; refusing to load"
        )
    for required_key in ("sha256", "phase", "role"):
        if required_key not in entry:
            raise DeliberationError(
                f"artifact manifest entry for {request_id} is missing key {required_key!r}"
            )
    path = _artifact_path(root, gate_id, request_id)
    if not path.exists():
        raise DeliberationError(f"expected artifact not on disk: {request_id}")
    raw = path.read_bytes()
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != entry["sha256"]:
        raise DeliberationError(
            f"artifact {request_id} sha256 mismatch: manifest={entry['sha256']}, "
            f"on-disk={actual_sha}"
        )
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DeliberationError(f"artifact {request_id} is not valid JSON: {exc}") from exc
    if data.get("request_id") != request_id:
        raise DeliberationError(
            f"artifact {request_id} body request_id {data.get('request_id')!r} != expected"
        )
    if data.get("role") != entry["role"]:
        raise DeliberationError(
            f"artifact {request_id} role mismatch: body={data.get('role')!r}, "
            f"manifest={entry['role']!r}"
        )
    if data.get("phase") != entry["phase"]:
        raise DeliberationError(
            f"artifact {request_id} phase mismatch: body={data.get('phase')!r}, "
            f"manifest={entry['phase']!r}"
        )
    if expected_role is not None and data.get("role") != expected_role:
        raise DeliberationError(
            f"artifact {request_id} role {data.get('role')!r} != expected {expected_role!r}"
        )
    if expected_phase is not None and data.get("phase") != expected_phase:
        raise DeliberationError(
            f"artifact {request_id} phase {data.get('phase')!r} != expected {expected_phase!r}"
        )
    try:
        return AgentArtifact(
            request_id=data["request_id"],
            role=data["role"],
            phase=data["phase"],
            payload=data["payload"],
            driver=data["driver"],
            raw_output=data.get("raw_output"),
        )
    except (KeyError, ValueError, DriverError) as exc:
        raise DeliberationError(f"artifact {request_id} failed reconstruction: {exc}") from exc

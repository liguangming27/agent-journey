from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
from typing import Any

ALLOWED_STATUSES = {
    "proposed",
    "proposed_after_delivery",
    "planned",
    "in_progress",
    "blocked",
    "completed",
    "stopped",
    "failed",
}
ALLOWED_NODE_TYPES = {"milestone", "branch", "evaluation", "decision", "deliverable"}
ALLOWED_TRANSITIONS = {
    "proposed": {"planned", "stopped"},
    "proposed_after_delivery": {"planned", "stopped"},
    "planned": {"in_progress", "stopped"},
    "in_progress": {"blocked", "completed", "failed", "stopped"},
    "blocked": {"in_progress", "failed", "stopped"},
    "completed": set(),
    "stopped": set(),
    "failed": set(),
}


class TransitionError(ValueError):
    pass


@dataclass(frozen=True)
class Issue:
    code: str
    message: str
    node_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.node_id is not None:
            result["node_id"] = self.node_id
        return result


def _artifact_path(root: Path, value: str) -> Path | None:
    path = (root / value).resolve()
    try:
        path.relative_to(root.resolve())
    except ValueError:
        return None
    return path


def validate_graph(root: Path, graph: dict[str, Any], *, strict: bool = False) -> list[Issue]:
    issues: list[Issue] = []
    nodes = graph.get("nodes")
    if not isinstance(nodes, list):
        return [Issue("invalid_nodes", "graph.nodes must be a list")]

    by_id: dict[str, dict[str, Any]] = {}
    duplicate_ids: set[str] = set()
    for node in nodes:
        node_id = node.get("id") if isinstance(node, dict) else None
        if not isinstance(node_id, str) or not node_id:
            issues.append(Issue("invalid_node_id", "every node must have a non-empty string id"))
            continue
        if node_id in by_id:
            duplicate_ids.add(node_id)
            issues.append(Issue("duplicate_node_id", f"duplicate node id: {node_id}", node_id))
        else:
            by_id[node_id] = node

    root_id = graph.get("root")
    if root_id not in by_id:
        issues.append(Issue("missing_root", f"root node does not exist: {root_id}"))

    for node_id, node in by_id.items():
        status = node.get("status")
        if status not in ALLOWED_STATUSES:
            issues.append(Issue("invalid_status", f"unsupported status: {status}", node_id))
        node_type = node.get("type")
        if node_type not in ALLOWED_NODE_TYPES:
            issues.append(Issue("invalid_type", f"unsupported node type: {node_type}", node_id))
        parents = node.get("parents", [])
        if not isinstance(parents, list):
            issues.append(Issue("invalid_parents", "parents must be a list", node_id))
            parents = []
        if node_id == root_id and parents:
            issues.append(Issue("root_has_parent", "root node must not have parents", node_id))
        if node_id != root_id and not parents:
            issues.append(Issue("orphan_node", "non-root node requires at least one parent", node_id))
        for parent in parents:
            if not isinstance(parent, str):
                issues.append(Issue("invalid_parent", "parent id must be a string", node_id))
                continue
            if parent not in by_id:
                issues.append(Issue("missing_parent", f"parent does not exist: {parent}", node_id))
        docs = node.get("docs", [])
        if not isinstance(docs, list):
            issues.append(Issue("invalid_docs", "docs must be a list", node_id))
            continue
        for value in docs:
            if not isinstance(value, str) or not value:
                issues.append(Issue("invalid_artifact", "artifact path must be a non-empty string", node_id))
                continue
            artifact = _artifact_path(root, value)
            if artifact is None:
                issues.append(Issue("artifact_outside_root", f"artifact escapes project root: {value}", node_id))
            elif not artifact.exists():
                issues.append(Issue("missing_artifact", f"artifact does not exist: {value}", node_id))

    color: dict[str, int] = {}

    def visit(node_id: str) -> None:
        if node_id in duplicate_ids:
            return
        state = color.get(node_id, 0)
        if state == 1:
            issues.append(Issue("cycle", f"cycle includes node: {node_id}", node_id))
            return
        if state == 2:
            return
        color[node_id] = 1
        for parent in by_id[node_id].get("parents", []):
            if isinstance(parent, str) and parent in by_id:
                visit(parent)
        color[node_id] = 2

    for node_id in by_id:
        visit(node_id)

    if root_id in by_id:
        children: dict[str, list[str]] = {node_id: [] for node_id in by_id}
        for node_id, node in by_id.items():
            for parent in node.get("parents", []):
                if isinstance(parent, str) and parent in children:
                    children[parent].append(node_id)
        reachable: set[str] = set()
        stack = [root_id]
        while stack:
            current = stack.pop()
            if current in reachable:
                continue
            reachable.add(current)
            stack.extend(children[current])
        for node_id in set(by_id) - reachable:
            issues.append(Issue("unreachable_node", "node is not reachable from graph root", node_id))

    if strict:
        for node_id, node in by_id.items():
            if node.get("status") != "completed":
                continue
            try:
                _completion_gate(root, graph, node, verify_seal=True)
            except (TransitionError, KeyError, TypeError) as exc:
                issues.append(Issue("completed_gate", str(exc), node_id))
    return issues


def completion_evidence(node: dict[str, Any]) -> dict[str, Any]:
    evidence = {
        "type": node.get("type"),
        "parents": node.get("parents", []),
        "docs": node.get("docs", []),
    }
    if node.get("type") == "evaluation":
        evidence["evaluates"] = node.get("evaluates", [])
    if node.get("type") == "deliverable":
        evidence["external"] = node.get("external", {})
    if "dialectic_gate" in node:
        evidence["dialectic_gate"] = node.get("dialectic_evidence")
    encoded = json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return {"sha256": sha256(encoded).hexdigest(), "snapshot": evidence}


def _completion_gate(root: Path, graph: dict[str, Any], node: dict[str, Any], *, verify_seal: bool = False) -> None:
    by_id = {item["id"]: item for item in graph["nodes"] if isinstance(item, dict) and isinstance(item.get("id"), str)}
    for parent_id in node.get("parents", []):
        parent = by_id.get(parent_id)
        if parent is None:
            raise TransitionError(f"parent {parent_id} does not exist")
        if parent.get("status") != "completed":
            raise TransitionError(f"parent {parent_id} is not completed")

    if not node.get("docs"):
        raise TransitionError("completed node requires at least one artifact")
    node_issues = [issue for issue in validate_graph(root, graph) if issue.node_id == node["id"]]
    if node_issues:
        raise TransitionError(f"node validation failed: {node_issues[0].message}")

    if node.get("type") == "evaluation":
        evaluates = node.get("evaluates")
        if not isinstance(evaluates, list) or not evaluates:
            raise TransitionError("evaluation node requires a non-empty evaluates list")
        parent_ids = set(node.get("parents", []))
        if not set(evaluates).issubset(parent_ids):
            raise TransitionError("evaluation inputs must be declared parents")
        for input_id in evaluates:
            if by_id[input_id].get("status") != "completed":
                raise TransitionError(f"evaluation input {input_id} is not completed")

    if node.get("type") == "deliverable":
        external = node.get("external")
        if not isinstance(external, dict) or not isinstance(external.get("document_id"), str) or not external["document_id"].strip():
            raise TransitionError("deliverable requires an external document_id")
        revision = external.get("verified_revision")
        if type(revision) is not int or revision < 1:
            raise TransitionError("deliverable requires verified_revision >= 1")

    gate_id = node.get("dialectic_gate")
    if gate_id is not None:
        if not isinstance(gate_id, str) or not gate_id or Path(gate_id).name != gate_id:
            raise TransitionError("dialectic_gate must be a safe non-empty id")
        from .dialectic import verify_completed_gate
        from .signing import get_signer

        gate_path = root / "journey" / "dialectics" / f"{gate_id}.json"
        if not gate_path.exists():
            raise TransitionError(f"dialectic gate {gate_id} does not exist")
        gate = json.loads(gate_path.read_text())
        evidence = verify_completed_gate(gate, gate_id, signer=get_signer())
        if verify_seal:
            stored = node.get("dialectic_evidence")
            if not isinstance(stored, dict) or stored.get("sha256") != evidence["sha256"]:
                raise TransitionError(f"dialectic gate {gate_id} node evidence is invalid")
        else:
            node["dialectic_evidence"] = evidence

    if verify_seal:
        seal = node.get("completion_evidence")
        expected = completion_evidence(node)
        if not isinstance(seal, dict) or seal.get("sha256") != expected["sha256"]:
            raise TransitionError("completed node evidence seal is missing or does not match")


def transition_graph(
    root: Path,
    graph: dict[str, Any],
    *,
    node_id: str,
    to_status: str,
    expected_status: str | None,
    reason: str,
    actor_role: str = "orchestrator",
    timestamp: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if actor_role != "orchestrator":
        raise TransitionError("only orchestrator may mutate shared graph state")
    if not isinstance(reason, str) or not reason.strip():
        raise TransitionError("transition reason must be non-empty")
    issues = validate_graph(root, graph)
    structural = [issue for issue in issues if issue.code not in {"missing_artifact"}]
    if structural:
        raise TransitionError(f"graph validation failed: {structural[0].message}")
    nodes = {node["id"]: node for node in graph["nodes"]}
    if node_id not in nodes:
        raise TransitionError(f"unknown node: {node_id}")
    node = nodes[node_id]
    from_status = node.get("status")
    if expected_status is not None and from_status != expected_status:
        raise TransitionError(f"expected status {expected_status}, found {from_status}")
    if from_status not in ALLOWED_TRANSITIONS:
        raise TransitionError(f"unsupported current status: {from_status}")
    if not ALLOWED_TRANSITIONS[from_status]:
        raise TransitionError(f"terminal status cannot transition: {from_status}")
    if to_status not in ALLOWED_TRANSITIONS[from_status]:
        raise TransitionError(f"illegal transition: {from_status} -> {to_status}")

    updated = deepcopy(graph)
    target = next(item for item in updated["nodes"] if item["id"] == node_id)
    if to_status == "completed":
        _completion_gate(root, updated, target)
        target["completion_evidence"] = completion_evidence(target)
    target["status"] = to_status
    timestamp = timestamp or datetime.now(timezone.utc).isoformat()
    target["updated_at"] = timestamp
    event = {
        "journey_id": graph.get("journey_id"),
        "node_id": node_id,
        "from_status": from_status,
        "to_status": to_status,
        "reason": reason.strip(),
        "timestamp": timestamp,
    }
    if to_status == "completed":
        event["evidence_sha256"] = target["completion_evidence"]["sha256"]
    return updated, event

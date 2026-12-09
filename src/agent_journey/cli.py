from __future__ import annotations

import argparse
try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None
try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None
from hashlib import sha256
import json
import os
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any

from .core import TransitionError, transition_graph, validate_graph
from .dialectic import (
    add_assessment, add_challenge, add_response, close_gate, new_gate,
    reveal_gate, sign_gate, submit_blind, verify_gate_signature,
)
from contextlib import contextmanager

from .io_utils import atomic_write_json as _write_json_atomic
from .signing import get_signer


@contextmanager
def _journey_lock(root: Path):
    lock_path = root / "journey" / ".journey.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return
        if msvcrt is None:  # pragma: no cover - no locking backend available
            raise TransitionError("no file-locking backend available on this platform")
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def _graph_hash(graph: dict[str, Any]) -> str:
    encoded = json.dumps(graph, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return sha256(encoded).hexdigest()


def _load_graph(root: Path) -> tuple[Path, dict[str, Any]]:
    graph_path = root / "journey" / "graph.json"
    graph = json.loads(graph_path.read_text())
    if not isinstance(graph, dict):
        raise TransitionError("graph root must be a JSON object")
    return graph_path, graph


def _event_ids(path: Path) -> set[str]:
    if not path.exists():
        return set()
    ids: set[str] = set()
    with path.open() as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.endswith("\n"):
                raise TransitionError(f"event log has partial line at {line_number}")
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                raise TransitionError(f"invalid event at line {line_number}: {exc}") from exc
            transaction_id = event.get("transaction_id")
            if isinstance(transaction_id, str):
                ids.add(transaction_id)
    return ids


def _append_event(path: Path, event: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if event["transaction_id"] in _event_ids(path):
        return
    with path.open("a") as handle:
        handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _validate_pending(root: Path, current: dict[str, Any], pending: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], str]:
    base = pending.get("base_graph")
    target = pending.get("graph")
    event = pending.get("event")
    if not isinstance(base, dict) or not isinstance(target, dict) or not isinstance(event, dict):
        raise TransitionError("invalid pending transaction payload")
    journey_id = current.get("journey_id")
    if any(value != journey_id for value in (
        pending.get("journey_id"), base.get("journey_id"), target.get("journey_id"), event.get("journey_id")
    )):
        raise TransitionError("pending transaction journey_id does not match current graph")
    transaction_id = event.get("transaction_id")
    if not isinstance(transaction_id, str) or not transaction_id:
        raise TransitionError("pending transaction requires transaction_id")
    base_hash = pending.get("base_sha256")
    target_hash = pending.get("target_sha256")
    if base_hash != _graph_hash(base) or target_hash != _graph_hash(target):
        raise TransitionError("pending transaction graph hashes are invalid")
    current_hash = _graph_hash(current)
    if current_hash not in {base_hash, target_hash}:
        raise TransitionError("pending transaction base no longer matches current graph")
    required_event_fields = ("node_id", "from_status", "to_status", "reason", "timestamp")
    if any(not isinstance(event.get(key), str) or not event[key] for key in required_event_fields):
        raise TransitionError("pending event is incomplete")
    replayed, replay_event = transition_graph(
        root,
        base,
        node_id=event["node_id"],
        to_status=event["to_status"],
        expected_status=event["from_status"],
        reason=event["reason"],
        timestamp=event["timestamp"],
    )
    if replayed != target:
        raise TransitionError("pending target is not the result of the declared transition")
    for key in ("journey_id", "node_id", "from_status", "to_status", "reason", "timestamp", "evidence_sha256"):
        if replay_event.get(key) != event.get(key):
            raise TransitionError(f"pending event field does not match replay: {key}")
    return target, event, current_hash


def _recover_pending(root: Path, current: dict[str, Any]) -> dict[str, Any]:
    pending_path = root / "journey" / ".pending-transaction.json"
    if not pending_path.exists():
        raise TransitionError("no pending transaction to recover")
    pending = json.loads(pending_path.read_text())
    if not isinstance(pending, dict):
        raise TransitionError("invalid pending transaction")
    target, event, current_hash = _validate_pending(root, current, pending)
    graph_path = root / "journey" / "graph.json"
    event_path = root / "journey" / "events.ndjson"
    if current_hash != pending["target_sha256"]:
        _write_json_atomic(graph_path, target)
    _append_event(event_path, event)
    pending_path.unlink()
    directory_fd = os.open(pending_path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    return event


def _commit_transition(root: Path, graph_path: Path, base: dict[str, Any], updated: dict[str, Any], event: dict[str, Any]) -> None:
    pending_path = root / "journey" / ".pending-transaction.json"
    pending = {
        "journey_id": base.get("journey_id"),
        "base_sha256": _graph_hash(base),
        "target_sha256": _graph_hash(updated),
        "base_graph": base,
        "graph": updated,
        "event": event,
    }
    _write_json_atomic(pending_path, pending)
    _write_json_atomic(graph_path, updated)
    _append_event(root / "journey" / "events.ndjson", event)
    pending_path.unlink()
    directory_fd = os.open(pending_path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _print(value: dict[str, Any]) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def build_driver_registry():
    """Return a DriverRegistry with the built-in drivers registered.

    Registers the four production platform drivers (hermes, claude, codex,
    deepseek) plus the inert ``fake`` placeholder used by tests and dry-runs.
    An unknown name yields a structured error, never a silent fallback.
    """
    from .drivers import (
        ClaudeDriver,
        CodexDriver,
        DeepSeekDriver,
        DriverCapabilities,
        DriverError,
        DriverRegistry,
        HermesDriver,
    )

    class _FakeDriver:
        """Inert placeholder driver; invoking it fails loudly outside dry-run."""

        def probe(self) -> DriverCapabilities:
            return DriverCapabilities(
                driver_id="fake", driver_version="0.0", structured_output=False
            )

        def invoke(self, request):  # pragma: no cover - dry-run never invokes
            raise DriverError(
                "the built-in 'fake' driver cannot invoke agents; "
                "register a real platform driver"
            )

    registry = DriverRegistry()
    registry.register("fake", _FakeDriver)
    registry.register("hermes", HermesDriver)
    registry.register("claude", ClaudeDriver)
    registry.register("codex", CodexDriver)
    registry.register("deepseek", DeepSeekDriver)
    return registry


def _run_init(root: Path, args: argparse.Namespace) -> int:
    journey_dir = root / "journey"
    graph_path = journey_dir / "graph.json"
    goal_path = journey_dir / "goal.md"
    if graph_path.exists() or goal_path.exists():
        raise TransitionError(
            "journey workspace already exists; refusing to overwrite graph.json or goal.md"
        )
    journey_dir.mkdir(parents=True, exist_ok=True)
    title = args.title.strip() or root.name or "Agent Journey"
    graph = {
        "journey_id": f"J-{uuid.uuid4().hex[:12]}",
        "title": title,
        "root": "M0",
        "nodes": [{
            "id": "M0",
            "type": "milestone",
            "title": "Goal and baseline",
            "parents": [],
            "status": "planned",
            "docs": ["journey/goal.md"],
        }],
    }
    goal_fd = os.open(goal_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(goal_fd, "w") as handle:
            handle.write(f"# {title}\n\nDescribe the goal, constraints, and success criteria here.\n")
            handle.flush()
            os.fsync(handle.fileno())
        _write_json_atomic(graph_path, graph)
    except Exception:
        try:
            goal_path.unlink()
        except FileNotFoundError:
            pass
        raise
    _print({"ok": True, "root": str(root), "journey_id": graph["journey_id"]})
    return 0


def _run_drivers() -> int:
    registry = build_driver_registry()
    rows: list[dict[str, Any]] = []
    for name in ("hermes", "claude", "codex", "deepseek"):
        driver = registry.create(name)
        capabilities = driver.probe()
        executable = getattr(driver, "_executable", name)
        rows.append({
            "name": name,
            "executable": executable,
            "available": shutil.which(executable) is not None,
            "experimental": name == "deepseek",
            "capabilities": capabilities.as_dict(),
        })
    _print({"ok": True, "drivers": rows})
    return 0


def _run_deliberate(root: Path, args: argparse.Namespace) -> int:
    from .drivers import DriverError
    from .orchestrator import DeliberationError, run_deliberation

    registry = build_driver_registry()
    try:
        driver_a = registry.create(args.driver_a)
        driver_b = registry.create(args.driver_b)
    except DriverError as exc:
        # Structured, fail-closed error for an unknown driver name.
        _print({"ok": False, "error": f"unknown driver: {exc}"})
        return 2
    try:
        result = run_deliberation(
            root,
            gate_id=args.gate_id,
            gate_type=args.gate_type,
            question=args.question or args.gate_id,
            max_rounds=args.max_rounds,
            drivers={"A": driver_a, "B": driver_b},
            signer=get_signer(),
            dry_run=args.dry_run,
        )
    except (DeliberationError, TransitionError, DriverError) as exc:
        _print({"ok": False, "error": str(exc)})
        return 2
    out = dict(result)
    out.pop("_state", None)
    out["ok"] = True
    _print(out)
    return 0


def _gate_path(root: Path, gate_id: str) -> Path:
    if not gate_id or any(part in {"", ".", ".."} for part in Path(gate_id).parts) or Path(gate_id).name != gate_id:
        raise TransitionError("gate_id must be a safe filename component")
    return root / "journey" / "dialectics" / f"{gate_id}.json"


def _load_gate(root: Path, gate_id: str) -> tuple[Path, dict[str, Any]]:
    path = _gate_path(root, gate_id)
    if not path.exists():
        raise TransitionError(f"unknown dialectic gate: {gate_id}")
    gate = json.loads(path.read_text())
    if not isinstance(gate, dict):
        raise TransitionError("dialectic gate root must be an object")
    return path, gate


def _run_dialectic(root: Path, args: argparse.Namespace) -> int:
    with _journey_lock(root):
        signer = get_signer()
        if args.dialectic_command == "init":
            path = _gate_path(root, args.gate_id)
            if path.exists():
                raise TransitionError(f"dialectic gate already exists: {args.gate_id}")
            gate = new_gate(args.gate_id, args.gate_type, args.question, args.max_rounds, signer=signer)
        else:
            path, current = _load_gate(root, args.gate_id)
            verify_gate_signature(current, signer)
            if args.dialectic_command == "submit":
                submission = json.loads(args.input.read_text())
                gate = submit_blind(current, args.role, args.actor_id, submission)
            elif args.dialectic_command == "reveal":
                gate = reveal_gate(current)
            elif args.dialectic_command == "challenge":
                gate = add_challenge(current, json.loads(args.input.read_text()))
            elif args.dialectic_command == "respond":
                gate = add_response(current, json.loads(args.input.read_text()))
            elif args.dialectic_command == "assess":
                gate = add_assessment(current, json.loads(args.input.read_text()))
            elif args.dialectic_command == "close":
                gate = close_gate(current, json.loads(args.input.read_text()), signer=signer)
            else:
                raise TransitionError(f"unsupported dialectic command: {args.dialectic_command}")
        if args.dialectic_command != "close":
            gate = sign_gate(gate, signer)
        _write_json_atomic(path, gate)
        _print({"ok": True, "gate_id": gate["gate_id"], "status": gate["status"]})
        return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-journey")
    subparsers = parser.add_subparsers(dest="command", required=True)

    init = subparsers.add_parser("init")
    init.add_argument("--root", type=Path, default=Path.cwd())
    init.add_argument("--title", default="Agent Journey")

    subparsers.add_parser("drivers")

    validate = subparsers.add_parser("validate")
    validate.add_argument("--root", type=Path, default=Path.cwd())
    validate.add_argument("--strict", action="store_true")

    transition = subparsers.add_parser("transition")
    transition.add_argument("node_id")
    transition.add_argument("to_status")
    transition.add_argument("--expected-status", required=True)
    transition.add_argument("--reason", required=True)
    transition.add_argument("--dry-run", action="store_true")
    transition.add_argument("--root", type=Path, default=Path.cwd())

    dialectic = subparsers.add_parser("dialectic")
    dialectic_sub = dialectic.add_subparsers(dest="dialectic_command", required=True)
    dialectic_init = dialectic_sub.add_parser("init")
    dialectic_init.add_argument("gate_id")
    dialectic_init.add_argument("gate_type")
    dialectic_init.add_argument("question")
    dialectic_init.add_argument("--max-rounds", type=int, default=4)
    dialectic_init.add_argument("--root", type=Path, default=Path.cwd())
    dialectic_submit = dialectic_sub.add_parser("submit")
    dialectic_submit.add_argument("gate_id")
    dialectic_submit.add_argument("role")
    dialectic_submit.add_argument("--actor-id", required=True)
    dialectic_submit.add_argument("--input", type=Path, required=True)
    dialectic_submit.add_argument("--root", type=Path, default=Path.cwd())
    dialectic_reveal = dialectic_sub.add_parser("reveal")
    dialectic_reveal.add_argument("gate_id")
    dialectic_reveal.add_argument("--root", type=Path, default=Path.cwd())
    for command in ("challenge", "respond", "assess", "close"):
        debate = dialectic_sub.add_parser(command)
        debate.add_argument("gate_id")
        debate.add_argument("--input", type=Path, required=True)
        debate.add_argument("--root", type=Path, default=Path.cwd())

    deliberate = subparsers.add_parser("deliberate")
    deliberate.add_argument("--gate-id", required=True)
    deliberate.add_argument("--gate-type", default="candidate_generation")
    deliberate.add_argument("--question", default="")
    deliberate.add_argument("--max-rounds", type=int, default=4)
    deliberate.add_argument("--driver-a", required=True)
    deliberate.add_argument("--driver-b", required=True)
    deliberate.add_argument("--dry-run", action="store_true")
    deliberate.add_argument("--root", type=Path, default=Path.cwd())
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = getattr(args, "root", Path.cwd()).resolve()
    try:
        if args.command == "init":
            with _journey_lock(root):
                return _run_init(root, args)
        if args.command == "drivers":
            return _run_drivers()
        if args.command == "dialectic":
            return _run_dialectic(root, args)
        if args.command == "deliberate":
            return _run_deliberate(root, args)
        with _journey_lock(root):
            graph_path, graph = _load_graph(root)
            pending_path = root / "journey" / ".pending-transaction.json"
            if args.command == "validate":
                if pending_path.exists():
                    raise TransitionError("pending transaction requires recovery by a real transition")
                issues = validate_graph(root, graph, strict=args.strict)
                _print({"ok": not issues, "strict": args.strict, "issues": [item.as_dict() for item in issues]})
                return 0 if not issues else 1
            if args.dry_run and pending_path.exists():
                raise TransitionError("pending transaction requires recovery before dry-run")
            if pending_path.exists():
                recovered_event = _recover_pending(root, graph)
                _print({"ok": True, "recovered": True, "retry_required": True, "event": recovered_event})
                return 3

            updated, event = transition_graph(
                root,
                graph,
                node_id=args.node_id,
                to_status=args.to_status,
                expected_status=args.expected_status,
                reason=args.reason,
            )
            event["transaction_id"] = uuid.uuid4().hex
            remaining = validate_graph(root, updated)
            blocking = [item for item in remaining if item.code != "missing_artifact"]
            if blocking:
                raise TransitionError(f"updated graph is invalid: {blocking[0].message}")
            if args.dry_run:
                _print({"ok": True, "dry_run": True, "event": event})
                return 0
            _commit_transition(root, graph_path, graph, updated, event)
            _print({"ok": True, "dry_run": False, "event": event})
            return 0
    except (OSError, json.JSONDecodeError, TransitionError, KeyError, TypeError) as exc:
        _print({"ok": False, "error": str(exc)})
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

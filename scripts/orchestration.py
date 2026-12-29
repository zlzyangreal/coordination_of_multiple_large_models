#!/usr/bin/env python3
"""Deterministic orchestration board for DSH multi-model collaboration.

The module deliberately uses only the Python standard library.  Its public helpers are
``load_board``, ``write_board``, ``apply_op`` and ``snapshot``; the command-line interface is
the sole integration surface used by the host bridge.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import hmac
import json
import os
import re
import stat
import sys
from datetime import datetime, timedelta
from typing import Any, NoReturn

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import gate_common  # noqa: E402
import role_policy  # noqa: E402
import validate_result  # noqa: E402


SCHEMA = 1
BOARD_DIR = os.path.join("_work", "orchestration")
GATES_DIR = os.path.join("_work", "gates")
NONCES_DIR = os.path.join(GATES_DIR, "nonces")
DELIVERY_CONFIRM_DIR = os.path.join(GATES_DIR, "delivery_confirm")
SUPERVISOR_BINDING_PATH = os.path.join(GATES_DIR, "supervisor_binding.json")
EVENTS_PATH = os.path.join(GATES_DIR, "events.jsonl")
TASK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:-]+$")
PIPE_NAME_RE = re.compile(r"^\\\\\.\\pipe\\[A-Za-z0-9._-]+$")
NODE_KINDS = {"work", "review", "integrate"}
NODE_STATUSES = {"pending", "ready", "running", "review", "rework", "done", "failed"}
LANES = {"dsh", "codex", "gemini", "http"}
BLOCKING_SEVERITIES = {"high", "medium"}
CLOSED_FINDING_STATUSES = {"fixed", "accepted"}
MUTATING_OPS = {
    "init",
    "plan",
    "assign",
    "pin",
    "start",
    "result",
    "review",
    "fail",
    "deliver",
    "delivery-check",
    "delivery-check-confirm",
    "delivery-check-abort",
}
DELIVERY_CHECK_VERDICTS = {"pending_confirm", "pass", "fail", "aborted"}
DELIVERY_CHECK_KEYS = (
    "task_completed",
    "artifacts_complete",
    "basic_requirements_covered",
    "verification_evidence_submitted",
)
DELIVERY_CHECK_ALLOWED_FIELDS = {
    "schema",
    "verdict",
    "checked_by",
    "checked_at",
    "supervisor_session",
    "task_id",
    "node_id",
    "attempt",
    "request_id",
    "supersedes_request_id",
    "artifact",
    "artifact_sha256",
    "commit",
    "evidence_id",
    "evidence_sha256",
    "checks",
    "note",
    "confirmed_at",
    "aborted_at",
    "abort_reason",
}
DELIVERY_CHECK_FORBIDDEN_FIELDS = {
    "findings",
    "severity",
    "severity_basis",
    "units_confirmed",
    "challenges",
    "architecture_review",
    "code_review",
    "quality_assessment",
    "review_verdict",
    "origin",
    "reviewer_family",
    "confirm_token",
    "confirm_token_sha256",
    "cleanup_proof",
    "supervisor_proof",
    "nonce",
    "cleanup_nonce",
}
SECRET_ISOLATION_FIELDS = {
    "confirm_token",
    "confirm_token_sha256",
    "cleanup_proof",
    "supervisor_proof",
    "nonce",
    "cleanup_nonce",
}
NODE_ALLOWED_FIELDS = {
    "id",
    "title",
    "kind",
    "depends_on",
    "reviews",
    "attempt",
    "assignee",
    "status",
    "result",
    "review",
    "updated_at",
    "original_producer",
    "fallback_history",
    "delivery_check",
    "delivery_check_history",
}
TRUSTED_PROOF_ISSUERS = {"dsh_host", "governance_authority", "authority"}
PROOF_MAX_TTL_SECONDS = 60
V342_CUTOFF_ISO = "2026-12-28T00:00:00+08:00"


class BoardError(Exception):
    """An expected CLI failure carrying the required process exit code."""

    def __init__(self, code: int, message: str, error: Any | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.error = message if error is None else error


class JsonArgumentParser(argparse.ArgumentParser):
    """ArgumentParser which reports bad invocations through the JSON protocol."""

    def error(self, message: str) -> NoReturn:
        raise BoardError(2, message)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _canonical_bytes(value: Any) -> bytes:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    return text.encode("utf-8")


def _norm(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def _within(path: str, root: str) -> bool:
    try:
        return os.path.commonpath((_norm(path), _norm(root))) == _norm(root)
    except ValueError:
        return False


def _validate_task_id(task_id: str) -> None:
    if not isinstance(task_id, str) or not TASK_RE.fullmatch(task_id) or task_id in {".", ".."}:
        raise BoardError(2, "task id must be a safe filename component")


def _project_root(project: str) -> str:
    if not isinstance(project, str) or not project.strip():
        raise BoardError(2, "--project must not be empty")
    root = _norm(project)
    if not os.path.isdir(root):
        raise BoardError(2, f"project directory does not exist: {project}")
    return root


def _board_path(project: str, task_id: str) -> str:
    _validate_task_id(task_id)
    root = _project_root(project)
    path = os.path.join(root, BOARD_DIR, task_id + ".json")
    if not _within(path, root):
        raise BoardError(2, "board path escapes the project")
    return path


def _input_path(project: str, value: str) -> str:
    root = _project_root(project)
    path = value if os.path.isabs(value) else os.path.join(root, value)
    path = _norm(path)
    if not _within(path, root):
        raise BoardError(2, "input file must be inside --project")
    return path


def _receipt_path(project: str, value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise BoardError(2, "--receipts must not be empty")
    return _norm(value if os.path.isabs(value) else os.path.join(_project_root(project), value))


class _BoardLock:
    """Cross-process exclusive lock over one board, held across read/validate/write/receipt."""

    def __init__(self, project: str, task_id: str, timeout: float = 15.0, poll: float = 0.05):
        _validate_task_id(task_id)
        root = _project_root(project)
        self.path = os.path.join(root, BOARD_DIR, "." + task_id + ".lock")
        self.timeout = timeout
        self.poll = poll
        self.handle: int | None = None

    def __enter__(self) -> "_BoardLock":
        import time

        deadline = time.monotonic() + self.timeout
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        # An OS advisory lock on one byte is released when the owner process dies, so a
        # crashed writer can never leave a stale lock behind and a live lock is never
        # reclaimed by age.
        handle = os.open(self.path, os.O_CREAT | os.O_RDWR)
        while True:
            try:
                self._lock(handle)
            except OSError:
                if time.monotonic() >= deadline:
                    try:
                        os.close(handle)
                    except OSError:
                        pass
                    raise BoardError(3, "board is locked by another writer") from None
                time.sleep(self.poll)
                continue
            try:
                os.lseek(handle, 0, os.SEEK_SET)
                os.write(handle, str(os.getpid()).encode("ascii").ljust(16, b" "))
            except OSError:
                pass
            self.handle = handle
            return self

    @staticmethod
    def _lock(handle: int) -> None:
        if os.name == "nt":
            import msvcrt

            os.lseek(handle, 0, os.SEEK_SET)
            msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

    @staticmethod
    def _unlock(handle: int) -> None:
        if os.name == "nt":
            import msvcrt

            os.lseek(handle, 0, os.SEEK_SET)
            msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_UN)

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        if self.handle is not None:
            try:
                self._unlock(self.handle)
            except OSError:
                pass
            try:
                os.close(self.handle)
            except OSError:
                pass
            self.handle = None
        return None



def _read_json(path: str, description: str) -> Any:
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            return json.load(handle)
    except FileNotFoundError as exc:
        raise BoardError(2, f"{description} not found: {path}") from exc
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise BoardError(2, f"cannot read {description}: {exc}") from exc


def load_board(project: str, task_id: str) -> dict[str, Any]:
    """Load and minimally validate one board from its project and task id."""

    path = _board_path(project, task_id)
    value = _read_json(path, "board")
    if not isinstance(value, dict):
        raise BoardError(4, "board root must be a JSON object")
    if value.get("schema") != SCHEMA or value.get("task_id") != task_id:
        raise BoardError(4, "board schema or task id is invalid")
    if not isinstance(value.get("revision"), int) or value["revision"] < 1:
        raise BoardError(4, "board revision is invalid")
    if not isinstance(value.get("nodes"), list):
        raise BoardError(4, "board nodes must be an array")
    if value.get("status") not in {"planning", "running", "reviewing", "delivered", "failed"}:
        raise BoardError(4, "board status is invalid")
    if not isinstance(value.get("delivery"), dict):
        raise BoardError(4, "board delivery must be an object")
    if not isinstance(value.get("history"), list):
        raise BoardError(4, "board history must be an array")
    if not isinstance(value.get("review_policy"), dict):
        raise BoardError(4, "board review_policy must be an object")
    return value


def write_board(project: str, board: dict[str, Any]) -> bytes:
    """Atomically write a board and return the exact bytes placed on disk."""

    task_id = board.get("task_id")
    if not isinstance(task_id, str):
        raise BoardError(4, "board has no valid task_id")
    path = _board_path(project, task_id)
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    data = _canonical_bytes(board)
    temporary = path + ".tmp"
    try:
        with open(temporary, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except OSError as exc:
        try:
            if os.path.exists(temporary):
                os.unlink(temporary)
        except OSError:
            pass
        raise BoardError(1, f"cannot write board: {exc}") from exc
    return data


def _node_map(board: dict[str, Any]) -> dict[str, dict[str, Any]]:
    nodes = board.get("nodes")
    if not isinstance(nodes, list):
        raise BoardError(4, "board nodes must be an array")
    result: dict[str, dict[str, Any]] = {}
    for node in nodes:
        if not isinstance(node, dict) or not isinstance(node.get("id"), str) or not node["id"]:
            raise BoardError(4, "every node must have a non-empty string id")
        if node["id"] in result:
            raise BoardError(4, f"duplicate node id: {node['id']}")
        result[node["id"]] = node
    return result


def _get_node(board: dict[str, Any], node_id: str) -> dict[str, Any]:
    try:
        return _node_map(board)[node_id]
    except KeyError as exc:
        raise BoardError(2, f"unknown node: {node_id}") from exc


def _assignee_resolved(node: dict[str, Any]) -> bool:
    assignee = node.get("assignee")
    return (
        isinstance(assignee, dict)
        and isinstance(assignee.get("lane"), str)
        and bool(assignee["lane"].strip())
        and isinstance(assignee.get("model"), str)
        and bool(assignee["model"].strip())
    )


def _family(node: dict[str, Any]) -> str | None:
    assignee = node.get("assignee")
    if not isinstance(assignee, dict):
        return None
    lane = assignee.get("lane")
    if lane in {"codex", "dsh"}:
        return lane
    if lane == "gemini":
        return "google"
    if lane == "http":
        provider = assignee.get("provider")
        return f"http:{provider}" if isinstance(provider, str) and provider else None
    return None


def _deps_done(node: dict[str, Any], nodes: dict[str, dict[str, Any]]) -> bool:
    deps = node.get("depends_on", [])
    return isinstance(deps, list) and all(
        dep in nodes and nodes[dep].get("status") == "done" for dep in deps
    )


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    break
                h.update(chunk)
    except OSError as exc:
        raise BoardError(4, f"cannot hash file {path}: {exc}") from exc
    return h.hexdigest()


def _parse_iso(value: Any, label: str = "timestamp") -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise BoardError(4, f"invalid {label}")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise BoardError(4, f"invalid {label}: {exc}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return dt


def _proof_secret() -> str:
    secret = os.environ.get("DSH_SUPERVISOR_PROOF_SECRET") or os.environ.get(
        "DSH_GOVERNANCE_SECRET"
    )
    if not isinstance(secret, str) or not secret.strip():
        raise BoardError(
            4,
            "supervisor_credential_missing: trusted supervisor signing secret is not configured",
        )
    return secret


def _verify_proof_signature(proof: dict[str, Any], secret: str) -> None:
    sig = proof.get("signature")
    if not isinstance(sig, str) or not HEX64_RE.fullmatch(sig):
        raise BoardError(4, "supervisor_proof_invalid: missing or malformed proof signature")
    body = {k: v for k, v in proof.items() if k != "signature"}
    canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    expected = hmac.new(
        secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(sig.lower(), expected.lower()):
        raise BoardError(4, "supervisor_proof_invalid: proof signature verification failed")


def _load_supervisor_binding(root: str, board: dict[str, Any]) -> str:
    binding_path = os.path.join(root, SUPERVISOR_BINDING_PATH)
    bound_session: str | None = None
    if os.path.isfile(binding_path):
        data = _read_json(binding_path, "supervisor binding")
        if not isinstance(data, dict):
            raise BoardError(4, "supervisor_binding_invalid: binding must be a JSON object")
        if data.get("active") is False:
            raise BoardError(4, "supervisor_binding_inactive: supervisor binding is inactive")
        issuer = data.get("issuer")
        if not isinstance(issuer, str) or issuer not in TRUSTED_PROOF_ISSUERS:
            raise BoardError(
                4,
                "supervisor_binding_untrusted: binding issuer must be a trusted host or governance authority",
            )
        sid = data.get("supervisor_session")
        if not isinstance(sid, str) or not sid.strip():
            raise BoardError(4, "supervisor_binding_invalid: missing supervisor_session")
        bound_session = sid.strip()
    board_sid = board.get("supervisor_session")
    if isinstance(board_sid, str) and board_sid.strip():
        if bound_session is not None and board_sid.strip() != bound_session:
            raise BoardError(4, "supervisor_binding_mismatch: board supervisor does not match project binding")
        bound_session = board_sid.strip()
    if not bound_session:
        raise BoardError(
            4,
            "supervisor_binding_missing: no trusted supervisor session is bound to this project/board",
        )
    return bound_session


def _read_proof_from_channel(
    use_stdin: bool, pipe_name: str | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    channel_info: dict[str, Any] = {
        "mode": "stdin" if use_stdin else "pipe",
        "is_anonymous_stream": False,
        "closed": False,
    }
    raw_bytes = b""
    if use_stdin:
        if pipe_name:
            raise BoardError(2, "cannot specify both --supervisor-proof-stdin and --supervisor-proof-pipe")
        try:
            if sys.stdin.isatty():
                raise BoardError(4, "supervisor_proof_invalid: stdin cannot be a tty")
            fd = sys.stdin.fileno()
            st = os.fstat(fd)
            channel_info["is_anonymous_stream"] = not stat.S_ISREG(st.st_mode)
            raw_bytes = sys.stdin.buffer.read()
            sys.stdin.close()
            channel_info["closed"] = True
        except BoardError:
            raise
        except (OSError, ValueError) as exc:
            raise BoardError(4, f"supervisor_proof_stdin_error: {exc}") from exc
    elif pipe_name:
        if os.name != "nt":
            raise BoardError(4, "supervisor_proof_pipe_unsupported: named pipe channel requires Windows")
        if not isinstance(pipe_name, str) or not PIPE_NAME_RE.fullmatch(pipe_name):
            raise BoardError(4, "supervisor_proof_pipe_invalid: invalid named pipe path")
        try:
            with open(pipe_name, "rb") as handle:
                raw_bytes = handle.read()
            channel_info["closed"] = True
        except OSError as exc:
            raise BoardError(4, f"supervisor_proof_pipe_error: {exc}") from exc
    else:
        raise BoardError(2, "must specify --supervisor-proof-stdin or --supervisor-proof-pipe")

    if not raw_bytes or not raw_bytes.strip():
        raise BoardError(4, "supervisor_proof_invalid: empty proof payload")
    try:
        payload = json.loads(raw_bytes.decode("utf-8-sig"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise BoardError(4, f"supervisor_proof_invalid: malformed JSON proof: {exc}") from exc
    if not isinstance(payload, dict):
        raise BoardError(4, "supervisor_proof_invalid: proof must be a JSON object")
    return payload, channel_info


def _consume_nonce(
    root: str,
    nonce: Any,
    *,
    op: str,
    task_id: str,
    node_id: str,
    request_id: str,
    at: str,
) -> str:
    if not isinstance(nonce, str) or not nonce.strip() or not SAFE_TOKEN_RE.fullmatch(nonce) or ".." in nonce:
        raise BoardError(4, "supervisor_proof_invalid: invalid nonce")
    nonce_dir = os.path.join(root, NONCES_DIR)
    os.makedirs(nonce_dir, exist_ok=True)
    nonce_path = os.path.join(nonce_dir, f"{nonce}.used")
    if not _within(nonce_path, root):
        raise BoardError(4, "supervisor_proof_invalid: nonce path escapes project")
    try:
        fd = os.open(nonce_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise BoardError(4, "nonce_replayed: proof nonce has already been consumed") from None
    except OSError as exc:
        raise BoardError(1, f"cannot record nonce consumption: {exc}") from exc
    try:
        record = json.dumps(
            {
                "nonce": nonce,
                "op": op,
                "task_id": task_id,
                "node_id": node_id,
                "request_id": request_id,
                "consumed_at": at,
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
        os.write(fd, record)
    finally:
        os.close(fd)
    return nonce


def _gate_confirm_path(root: str, task_id: str, node_id: str, attempt: int) -> str:
    safe_node = re.sub(r"[^A-Za-z0-9._-]+", "_", node_id)
    path = os.path.join(root, DELIVERY_CONFIRM_DIR, f"{task_id}__{safe_node}__a{attempt}.json")
    if not _within(path, root):
        raise BoardError(4, "gate confirm path escapes project")
    return path


def _write_gate_confirm(path: str, data: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    raw = _canonical_bytes(data)
    with open(tmp, "wb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _remove_gate_confirm(path: str) -> None:
    try:
        if os.path.exists(path):
            os.unlink(path)
    except OSError as exc:
        raise BoardError(1, f"cannot remove delivery confirm gate: {exc}") from exc


def _append_gate_event(root: str, kind: str, **fields: Any) -> None:
    path = os.path.join(root, EVENTS_PATH)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    entry = {"at": _now(), "kind": kind, **fields}
    line = json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(line)
        handle.flush()


def _resolve_evidence_file(root: str, evidence_id: str) -> str:
    if not isinstance(evidence_id, str) or not evidence_id.strip():
        raise BoardError(4, "evidence_id must not be empty")
    candidates: list[str] = []
    if "/" in evidence_id or "\\" in evidence_id or evidence_id.endswith((".json", ".log", ".txt", ".md")):
        try:
            candidates.append(_input_path(root, evidence_id))
        except BoardError:
            pass
    safe_id = evidence_id.strip()
    if TASK_RE.fullmatch(safe_id):
        candidates.extend(
            [
                os.path.join(root, "_work", "evidence", f"{safe_id}.json"),
                os.path.join(root, "_work", "evidence", safe_id),
                os.path.join(root, "_work", "calls", f"{safe_id}.json"),
                os.path.join(root, "_work", "gates", f"{safe_id}.json"),
            ]
        )
    for candidate in candidates:
        normed = _norm(candidate)
        if _within(normed, root) and os.path.isfile(normed):
            return normed
    raise BoardError(4, f"evidence_not_found: cannot find evidence file for {evidence_id}")


def _validate_checks_dict(checks: Any) -> dict[str, bool]:
    if not isinstance(checks, dict):
        raise BoardError(4, "delivery_check checks must be a JSON object")
    expected_keys = set(DELIVERY_CHECK_KEYS)
    if set(checks.keys()) != expected_keys:
        raise BoardError(
            4,
            f"delivery_check checks must contain exact keys {sorted(expected_keys)}",
        )
    normalized: dict[str, bool] = {}
    for key in DELIVERY_CHECK_KEYS:
        val = checks.get(key)
        if not isinstance(val, bool):
            raise BoardError(4, f"delivery_check check '{key}' must be a boolean")
        normalized[key] = val
    return normalized


def _validate_delivery_check_record(
    dc: Any,
    *,
    node_id: str | None = None,
    task_id: str | None = None,
    attempt: int | None = None,
    label: str = "delivery_check",
) -> None:
    if not isinstance(dc, dict):
        raise BoardError(4, f"{label} must be a JSON object")
    for key in dc.keys():
        if key in DELIVERY_CHECK_FORBIDDEN_FIELDS:
            raise BoardError(4, f"{label} contains forbidden field: {key}")
        if key not in DELIVERY_CHECK_ALLOWED_FIELDS:
            raise BoardError(4, f"{label} contains unknown field: {key}")
    if dc.get("schema") != 1:
        raise BoardError(4, f"{label} schema must be 1")
    verdict = dc.get("verdict")
    if verdict not in DELIVERY_CHECK_VERDICTS:
        raise BoardError(4, f"{label} invalid verdict: {verdict}")
    if dc.get("checked_by") != "deepseek":
        raise BoardError(4, f"{label} checked_by must be 'deepseek'")
    for req_str in (
        "checked_at",
        "supervisor_session",
        "task_id",
        "node_id",
        "request_id",
        "artifact",
        "commit",
        "evidence_id",
    ):
        val = dc.get(req_str)
        if not isinstance(val, str) or not val.strip():
            raise BoardError(4, f"{label} missing or invalid {req_str}")
    if task_id is not None and dc.get("task_id") != task_id:
        raise BoardError(4, f"{label} task_id mismatch")
    if node_id is not None and dc.get("node_id") != node_id:
        raise BoardError(4, f"{label} node_id mismatch")
    dc_attempt = dc.get("attempt")
    if not isinstance(dc_attempt, int) or dc_attempt < 1:
        raise BoardError(4, f"{label} invalid attempt")
    if attempt is not None and dc_attempt != attempt:
        raise BoardError(4, f"{label} attempt mismatch")
    for hex_field in ("artifact_sha256", "evidence_sha256"):
        hval = dc.get(hex_field)
        if not isinstance(hval, str) or not HEX64_RE.fullmatch(hval):
            raise BoardError(4, f"{label} invalid {hex_field}")
    checks = _validate_checks_dict(dc.get("checks"))
    all_true = all(checks.values())
    if "note" in dc and dc["note"] is not None:
        if not isinstance(dc["note"], str) or len(dc["note"]) > 300:
            raise BoardError(4, f"{label} note must be a string <= 300 chars")
    if "supersedes_request_id" in dc and dc["supersedes_request_id"] is not None:
        if not isinstance(dc["supersedes_request_id"], str) or not dc["supersedes_request_id"].strip():
            raise BoardError(4, f"{label} supersedes_request_id must be a non-empty string")
    if verdict == "pending_confirm":
        if not all_true:
            raise BoardError(4, f"{label} pending_confirm requires all checks true")
        if any(dc.get(k) is not None for k in ("confirmed_at", "aborted_at", "abort_reason")):
            raise BoardError(4, f"{label} pending_confirm must not have confirmed_at/aborted_at/abort_reason")
    elif verdict == "pass":
        if not all_true:
            raise BoardError(4, f"{label} pass requires all checks true")
        if any(dc.get(k) is not None for k in ("aborted_at", "abort_reason")):
            raise BoardError(4, f"{label} pass must not have aborted_at/abort_reason")
    elif verdict == "fail":
        if all_true:
            raise BoardError(4, f"{label} fail requires at least one check false")
        if any(dc.get(k) is not None for k in ("confirmed_at", "aborted_at", "abort_reason")):
            raise BoardError(4, f"{label} fail must not have confirmed_at/aborted_at/abort_reason")
    elif verdict == "aborted":
        if dc.get("confirmed_at") is not None:
            raise BoardError(4, f"{label} aborted must not have confirmed_at")
        if not isinstance(dc.get("aborted_at"), str) or not dc["aborted_at"].strip():
            raise BoardError(4, f"{label} aborted requires aborted_at")
        abort_reason = dc.get("abort_reason")
        if not isinstance(abort_reason, str) or not abort_reason.strip() or len(abort_reason) > 120:
            raise BoardError(4, f"{label} aborted requires abort_reason <= 120 chars")


def _legacy_exempt_valid(
    root: str | None, board: dict[str, Any], producer: dict[str, Any], review_node: dict[str, Any] | None
) -> bool:
    if not root or review_node is None:
        return False
    if producer.get("status") == "review" and review_node.get("status") in {"pending", "ready"}:
        return False
    if not (
        producer.get("status") == "done" or review_node.get("status") in {"running", "done"}
    ):
        return False
    review_obj = review_node.get("review")
    if not isinstance(review_obj, dict) or review_obj.get("attempt") != producer.get("attempt"):
        return False
    calls_dir = os.path.join(root, "_work", "calls")
    if not os.path.isdir(calls_dir):
        return False
    cutoff = _parse_iso(V342_CUTOFF_ISO, "cutoff")
    has_pre_cutoff_gpt_call = False
    try:
        for fname in os.listdir(calls_dir):
            if not fname.endswith(".json"):
                continue
            fpath = os.path.join(calls_dir, fname)
            try:
                with open(fpath, "r", encoding="utf-8-sig") as handle:
                    call = json.load(handle)
            except (OSError, UnicodeError, json.JSONDecodeError):
                continue
            if not isinstance(call, dict):
                continue
            if call.get("role") != "review":
                continue
            is_gpt = call.get("task_owner") == "gpt" or role_policy.is_gpt_assignee(
                {"lane": str(call.get("lane") or ""), "model": str(call.get("model") or "")}
            )
            if not is_gpt:
                continue
            ts = call.get("started_at") or call.get("finished_at") or call.get("at")
            if isinstance(ts, str) and ts.strip():
                try:
                    if _parse_iso(ts) < cutoff:
                        has_pre_cutoff_gpt_call = True
                        break
                except BoardError:
                    continue
    except OSError:
        return False
    if not has_pre_cutoff_gpt_call:
        return False
    events_path = os.path.join(root, EVENTS_PATH)
    has_events = os.path.isfile(events_path) and os.path.getsize(events_path) > 0
    has_history = len(board.get("history") or []) > 0
    return has_events or has_history


def _delivery_check_status(
    root: str | None, board: dict[str, Any], producer: dict[str, Any]
) -> tuple[bool, str | None]:
    dc = producer.get("delivery_check")
    if dc is None:
        review_node = None
        for node in board.get("nodes", []):
            if node.get("kind") == "review" and node.get("reviews") == producer.get("id"):
                review_node = node
                break
        if _legacy_exempt_valid(root, board, producer, review_node):
            return True, None
        return False, "delivery_check_required"
    if not isinstance(dc, dict):
        return False, "delivery_check_invalid"
    verdict = dc.get("verdict")
    if verdict == "pending_confirm":
        return False, "delivery_check_pending_confirm"
    if verdict == "aborted":
        return False, "delivery_check_aborted"
    if verdict == "fail":
        return False, "delivery_check_failed"
    if verdict != "pass":
        return False, "delivery_check_required"
    if dc.get("checked_by") != "deepseek":
        return False, "delivery_check_invalid"
    if dc.get("task_id") != board.get("task_id") or dc.get("node_id") != producer.get("id"):
        return False, "delivery_check_mismatch"
    if dc.get("attempt") != producer.get("attempt"):
        return False, "delivery_check_stale_attempt"
    checks = dc.get("checks")
    if not isinstance(checks, dict) or not all(checks.get(k) is True for k in DELIVERY_CHECK_KEYS):
        return False, "delivery_check_incomplete"
    if root is not None:
        try:
            artifact_path = _input_path(root, dc["artifact"])
            if not os.path.isfile(artifact_path):
                return False, "delivery_check_artifact_missing"
            if _sha256_file(artifact_path).lower() != str(dc.get("artifact_sha256", "")).lower():
                return False, "delivery_check_artifact_stale"
            ev_path = _resolve_evidence_file(root, str(dc.get("evidence_id", "")))
            if _sha256_file(ev_path).lower() != str(dc.get("evidence_sha256", "")).lower():
                return False, "delivery_check_evidence_stale"
        except BoardError:
            return False, "delivery_check_stale"
        res = producer.get("result")
        if isinstance(res, dict):
            if res.get("artifact"):
                try:
                    if _input_path(root, res["artifact"]) != _input_path(root, dc["artifact"]):
                        return False, "delivery_check_artifact_mismatch"
                except BoardError:
                    return False, "delivery_check_artifact_mismatch"
            if res.get("commit") and res["commit"] != dc.get("commit"):
                return False, "delivery_check_commit_mismatch"
    return True, None


def _ready_condition(
    board: dict[str, Any], node: dict[str, Any], project: str | None = None
) -> bool:
    nodes = _node_map(board)
    if node.get("kind") in {"work", "integrate"}:
        return _deps_done(node, nodes)
    if node.get("kind") == "review":
        producer_id = node.get("reviews")
        producer = nodes.get(producer_id)
        deps = node.get("depends_on", [])
        if not (
            producer
            and producer_id in deps
            and producer.get("status") == "review"
            and all(
                dep == producer_id or (dep in nodes and nodes[dep].get("status") == "done")
                for dep in deps
            )
        ):
            return False
        dc_ok, _ = _delivery_check_status(project, board, producer)
        return dc_ok
    return False


def _promote_ready_nodes(board: dict[str, Any], at: str, project: str | None = None) -> None:
    """Apply T1/T7 whenever a pending node's prerequisite condition becomes true."""

    changed = True
    while changed:
        changed = False
        for node in board.get("nodes", []):
            if node.get("status") == "pending" and _ready_condition(board, node, project=project):
                node["status"] = "ready"
                node["updated_at"] = at
                changed = True


def _recompute_status(board: dict[str, Any]) -> None:
    nodes = board.get("nodes", [])
    if board.get("delivery", {}).get("delivered_at"):
        board["status"] = "delivered"
    elif any(node.get("status") == "failed" for node in nodes):
        board["status"] = "failed"
    elif nodes and all(node.get("status") == "done" for node in nodes):
        # T11's source state: every node is done, delivery is still pending.
        board["status"] = "reviewing"
    elif any(node.get("status") in {"review", "rework"} for node in nodes):
        board["status"] = "reviewing"
    elif any(node.get("status") in {"running", "ready"} for node in nodes):
        board["status"] = "running"
    else:
        board["status"] = "planning"


def _open_blocking_findings(board: dict[str, Any]) -> list[dict[str, Any]]:
    open_findings: list[dict[str, Any]] = []
    for node in board.get("nodes", []):
        review = node.get("review")
        if not isinstance(review, dict):
            continue
        findings = review.get("findings", [])
        if not isinstance(findings, list):
            continue
        for finding in findings:
            if (
                isinstance(finding, dict)
                and finding.get("severity") in BLOCKING_SEVERITIES
                and finding.get("status") not in CLOSED_FINDING_STATUSES
            ):
                open_findings.append(finding)
    return open_findings


def _i7_ready(board: dict[str, Any]) -> bool:
    nodes = board.get("nodes", [])
    if not nodes:
        return False
    reviews = [node for node in nodes if node.get("kind") == "review"]
    producers = [node for node in nodes if node.get("kind") in {"work", "integrate"}]
    if not reviews or not producers:
        return False
    for producer in producers:
        covered = False
        for review in reviews:
            if review.get("reviews") != producer.get("id"):
                continue
            verdict = review.get("review") or {}
            if verdict.get("verdict") == "pass" and verdict.get("attempt") == producer.get("attempt"):
                covered = True
                break
        if not covered:
            return False
    return all(node.get("status") == "done" for node in nodes) and not _open_blocking_findings(board)


def _validate_invariants(board: dict[str, Any]) -> None:
    """Validate structural invariants I1, I2, I3 and I6."""

    nodes = _node_map(board)
    for node in nodes.values():
        if node.get("kind") not in NODE_KINDS:
            raise BoardError(4, f"invalid kind for node {node['id']}")
        if node.get("status") not in NODE_STATUSES:
            raise BoardError(4, f"invalid status for node {node['id']}")
        deps = node.get("depends_on")
        if not isinstance(deps, list) or any(not isinstance(dep, str) for dep in deps):
            raise BoardError(4, f"invalid dependencies for node {node['id']}")
        if len(deps) != len(set(deps)):
            raise BoardError(4, f"duplicate dependency for node {node['id']}")
        if not isinstance(node.get("attempt"), int) or node["attempt"] < 1:
            raise BoardError(4, f"invalid attempt for node {node['id']}")
        assignee = node.get("assignee")
        if not isinstance(assignee, dict) or assignee.get("source") not in {"auto", "manual"}:
            raise BoardError(4, f"invalid assignee for node {node['id']}")
        for dep in deps:
            if dep not in nodes:
                raise BoardError(4, f"unknown dependency {dep} for node {node['id']}")

    # I1: dependencies and review edges both point from a node to its prerequisites.
    edges: dict[str, list[str]] = {}
    for node_id, node in nodes.items():
        targets = list(node.get("depends_on", []))
        review_target = node.get("reviews")
        if isinstance(review_target, str) and review_target not in targets:
            targets.append(review_target)
        edges[node_id] = targets
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(node_id: str) -> None:
        if node_id in visiting:
            raise BoardError(4, "node graph is cyclic")
        if node_id in visited:
            return
        visiting.add(node_id)
        for target in edges[node_id]:
            if target not in nodes:
                raise BoardError(4, f"unknown edge target: {target}")
            visit(target)
        visiting.remove(node_id)
        visited.add(node_id)

    for node_id in nodes:
        visit(node_id)

    review_nodes = [node for node in nodes.values() if node.get("kind") == "review"]
    for reviewer in review_nodes:
        producer_id = reviewer.get("reviews")
        if not isinstance(producer_id, str) or producer_id not in nodes:
            raise BoardError(4, f"review node {reviewer['id']} must name one producer")
        producer = nodes[producer_id]
        if producer.get("kind") not in {"work", "integrate"}:
            raise BoardError(4, f"review node {reviewer['id']} targets a non-producer")
        if producer_id not in reviewer.get("depends_on", []):
            raise BoardError(4, f"review node {reviewer['id']} must depend on its producer")
        if reviewer["id"] in producer.get("depends_on", []):
            raise BoardError(4, f"producer {producer_id} must not depend on its review")
        reviewer_family = _family(reviewer)
        producer_family = _family(producer)
        # Unresolved assignments have no family yet; assign/pin will re-run this check.
        if reviewer_family is not None and producer_family is not None and reviewer_family == producer_family:
            raise BoardError(4, f"review node {reviewer['id']} is not family-independent")

    for node in nodes.values():
        unknown_fields = set(node.keys()) - NODE_ALLOWED_FIELDS
        if unknown_fields:
            raise BoardError(4, f"node {node['id']} has disallowed fields: {sorted(unknown_fields)}")
        if node.get("kind") in {"work", "integrate"}:
            assignee = node.get("assignee")
            if role_policy.is_gpt_assignee(assignee):
                raise BoardError(4, f"work/integrate node {node['id']} cannot be assigned to GPT/codex")
            if role_policy.is_deepseek_assignee(assignee):
                raise BoardError(
                    4, f"work/integrate node {node['id']} cannot be assigned to DeepSeek/dsh"
                )
            if isinstance(assignee, dict) and (assignee.get("lane") or assignee.get("model")):
                owner = role_policy.normalize_owner(assignee)
                if owner != "gemini":
                    raise BoardError(
                        4,
                        f"work/integrate node {node['id']} owner must be gemini, got {owner or assignee.get('lane')}",
                    )
            orig = node.get("original_producer")
            if orig is not None:
                if role_policy.is_gpt_assignee(orig) or role_policy.is_deepseek_assignee(orig):
                    raise BoardError(
                        4, f"work/integrate node {node['id']} original_producer cannot be DeepSeek or GPT"
                    )
                if isinstance(orig, dict) and (orig.get("lane") or orig.get("model")):
                    if role_policy.normalize_owner(orig) != "gemini":
                        raise BoardError(
                            4, f"work/integrate node {node['id']} original_producer must be gemini"
                        )
            fb_hist = node.get("fallback_history")
            if fb_hist is not None:
                if not isinstance(fb_hist, list):
                    raise BoardError(4, f"work/integrate node {node['id']} fallback_history must be a list")
                for entry in fb_hist:
                    if not isinstance(entry, dict):
                        raise BoardError(4, f"invalid fallback_history entry on node {node['id']}")
                    to_owner = entry.get("to_owner")
                    to_assignee = entry.get("to_assignee")
                    if to_owner in {"deepseek", "gpt"} or role_policy.is_deepseek_assignee(to_assignee) or role_policy.is_gpt_assignee(to_assignee):
                        raise BoardError(
                            4, f"work/integrate node {node['id']} fallback_history cannot reassign to DeepSeek or GPT"
                        )
            dc = node.get("delivery_check")
            if dc is not None:
                _validate_delivery_check_record(
                    dc,
                    node_id=node["id"],
                    task_id=board.get("task_id"),
                    label=f"node {node['id']} delivery_check",
                )
            dc_hist = node.get("delivery_check_history")
            if dc_hist is not None:
                if not isinstance(dc_hist, list):
                    raise BoardError(4, f"node {node['id']} delivery_check_history must be a list")
                for idx, hist_item in enumerate(dc_hist):
                    _validate_delivery_check_record(
                        hist_item,
                        node_id=node["id"],
                        task_id=board.get("task_id"),
                        label=f"node {node['id']} delivery_check_history[{idx}]",
                    )
        else:
            for forbidden_on_review in (
                "delivery_check",
                "delivery_check_history",
                "original_producer",
                "fallback_history",
            ):
                if node.get(forbidden_on_review) is not None:
                    raise BoardError(
                        4, f"review node {node['id']} must not carry {forbidden_on_review}"
                    )
            rev_obj = node.get("review")
            if isinstance(rev_obj, dict):
                if rev_obj.get("checked_by") == "deepseek" or "checks" in rev_obj:
                    raise BoardError(4, f"review node {node['id']} must not store delivery_check data")
                for sec_key in SECRET_ISOLATION_FIELDS:
                    if sec_key in rev_obj:
                        raise BoardError(4, f"review node {node['id']} contains forbidden field {sec_key}")

    for reviewer in review_nodes:
        producer = nodes[reviewer["reviews"]]
        dc = producer.get("delivery_check")
        if reviewer.get("status") in {"running", "done"} and isinstance(dc, dict):
            if dc.get("verdict") in {"pending_confirm", "aborted", "fail"}:
                raise BoardError(
                    4,
                    f"review node {reviewer['id']} cannot be {reviewer['status']} while producer delivery_check is {dc.get('verdict')}",
                )

    for node in nodes.values():
        if node.get("kind") not in {"work", "integrate"} or node.get("status") != "done":
            continue
        passed = False
        for reviewer in review_nodes:
            review = reviewer.get("review")
            if (
                reviewer.get("reviews") == node["id"]
                and isinstance(review, dict)
                and review.get("verdict") == "pass"
                and review.get("attempt") == node.get("attempt")
            ):
                passed = True
                break
        if not passed:
            raise BoardError(4, f"producer {node['id']} is done without a passing review")


def _read_receipts(path: str) -> list[dict[str, Any]] | None:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            lines = [line for line in handle.read().splitlines() if line.strip()]
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError):
        return []
    if not lines:
        return None
    entries: list[dict[str, Any]] = []
    try:
        for line in lines:
            value = json.loads(line)
            if not isinstance(value, dict):
                return []
            entries.append(value)
    except json.JSONDecodeError:
        return []
    return entries


def _chain_status(receipts: str | None, board_bytes: bytes) -> str | None:
    if receipts is None:
        return None
    entries = _read_receipts(receipts)
    if entries is None:
        return "missing"
    if not entries:
        return "broken"
    previous: str | None = None
    for index, entry in enumerate(entries):
        if entry.get("prev_digest") != previous:
            return "broken"
        digest = entry.get("board_digest")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            return "broken"
        if index == 0 and entry.get("prev_digest") is not None:
            return "broken"
        previous = digest
    current = hashlib.sha256(board_bytes).hexdigest()
    return "ok" if previous == current else "stale"


def _append_receipt(path: str, at: str, op: str, revision: int, board_bytes: bytes) -> None:
    entries = _read_receipts(path)
    previous = None
    if entries:
        last = entries[-1]
        value = last.get("board_digest")
        previous = value if isinstance(value, str) else None
    entry = {
        "at": at,
        "op": op,
        "revision": revision,
        "prev_digest": previous,
        "board_digest": hashlib.sha256(board_bytes).hexdigest(),
    }
    line = json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        raise BoardError(1, f"cannot append receipt: {exc}") from exc


def _board_bytes(project: str, board: dict[str, Any]) -> bytes:
    path = _board_path(project, board["task_id"])
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except OSError:
        return _canonical_bytes(board)


def _strip_isolated_secrets(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: _strip_isolated_secrets(v)
            for k, v in value.items()
            if k not in SECRET_ISOLATION_FIELDS
        }
    if isinstance(value, list):
        return [_strip_isolated_secrets(item) for item in value]
    return value


def snapshot(
    board: dict[str, Any],
    receipts: str | None = None,
    board_bytes: bytes | None = None,
    project: str | None = None,
) -> dict[str, Any]:
    """Return a detached board snapshot with all derived fields."""

    result = _strip_isolated_secrets(copy.deepcopy(board))
    nodes_by_id = _node_map(board)
    for node in result.get("nodes", []):
        original = next(item for item in board.get("nodes", []) if item.get("id") == node.get("id"))
        node["ready"] = node.get("status") == "ready" or (
            node.get("status") == "pending" and _ready_condition(board, original, project=project)
        )
        if node.get("kind") == "review" and node.get("status") in {"pending", "ready"}:
            producer = nodes_by_id.get(original.get("reviews", ""))
            if producer is not None:
                dc_ok, blocked_reason = _delivery_check_status(project, board, producer)
                if not dc_ok:
                    node["ready"] = False
                    if blocked_reason:
                        node["blocked_reason"] = blocked_reason
        node["family"] = _family(original)
    data = _canonical_bytes(board) if board_bytes is None else board_bytes
    raw_chain = _chain_status(receipts, data)
    # The read-only protocol intentionally collapses a structurally broken chain to stale.
    result["chain"] = "stale" if raw_chain == "broken" else raw_chain
    result["can_deliver"] = bool(
        not board.get("delivery", {}).get("delivered_at")
        and _i7_ready(board)
        and raw_chain == "ok"
    )
    nodes = board.get("nodes", [])
    result["progress"] = {
        "done": sum(1 for node in nodes if node.get("status") == "done"),
        "total": len(nodes),
    }
    return result


def _normal_assignee(value: Any) -> dict[str, Any]:
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise BoardError(2, "node assignee must be an object")
    lane = value.get("lane", "")
    provider = value.get("provider", "")
    model = value.get("model", "")
    source = value.get("source", "auto")
    if not all(isinstance(item, str) for item in (lane, provider, model, source)):
        raise BoardError(2, "assignee lane, provider, model and source must be strings")
    if lane and lane not in LANES:
        raise BoardError(2, f"invalid assignee lane: {lane}")
    if source not in {"auto", "manual"}:
        raise BoardError(2, f"invalid assignee source: {source}")
    pinned_at = value.get("pinned_at")
    pinned_by = value.get("pinned_by")
    if pinned_at is not None and not isinstance(pinned_at, str):
        raise BoardError(2, "assignee pinned_at must be null or a string")
    if pinned_by is not None and not isinstance(pinned_by, str):
        raise BoardError(2, "assignee pinned_by must be null or a string")
    return {
        "lane": lane,
        "provider": provider,
        "model": model,
        "source": source,
        "pinned_at": pinned_at,
        "pinned_by": pinned_by,
    }


def _normal_nodes(value: Any, at: str) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise BoardError(2, "nodes file must contain a JSON array")
    nodes: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise BoardError(2, f"node at index {index} must be an object")
        node_id = item.get("id")
        title = item.get("title")
        kind = item.get("kind")
        if not isinstance(node_id, str) or not node_id:
            raise BoardError(2, f"node at index {index} has no valid id")
        if node_id in seen:
            raise BoardError(4, f"duplicate node id: {node_id}")
        seen.add(node_id)
        if not isinstance(title, str) or not title:
            raise BoardError(2, f"node {node_id} has no valid title")
        if kind not in NODE_KINDS:
            raise BoardError(2, f"node {node_id} has invalid kind")
        deps = item.get("depends_on", [])
        if not isinstance(deps, list) or any(not isinstance(dep, str) or not dep for dep in deps):
            raise BoardError(2, f"node {node_id} has invalid depends_on")
        reviews = item.get("reviews")
        if reviews is not None and not isinstance(reviews, str):
            raise BoardError(2, f"node {node_id} has invalid reviews target")
        if kind != "review" and reviews is not None:
            raise BoardError(4, f"non-review node {node_id} must not have reviews")
        nodes.append(
            {
                "id": node_id,
                "title": title,
                "kind": kind,
                "depends_on": list(deps),
                "reviews": reviews,
                "attempt": 1,
                "assignee": _normal_assignee(item.get("assignee")),
                "status": "pending",
                "result": None,
                "review": None,
                "updated_at": at,
            }
        )
    return nodes


def _normal_findings(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list):
        raise BoardError(2, "findings file must contain a JSON array")
    findings: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise BoardError(2, f"finding at index {index} must be an object")
        finding: dict[str, str] = {}
        for field in ("id", "severity", "where", "status"):
            field_value = item.get(field)
            if not isinstance(field_value, str) or not field_value:
                raise BoardError(2, f"finding at index {index} has invalid {field}")
            finding[field] = field_value
        if finding["id"] in seen:
            raise BoardError(2, f"duplicate finding id: {finding['id']}")
        seen.add(finding["id"])
        findings.append(finding)
    return findings


def _set_assignment(
    node: dict[str, Any], lane: str, provider: str, model: str, source: str, at: str, by: str | None
) -> None:
    if lane not in LANES or not provider or not model:
        raise BoardError(2, "lane, provider and model must be non-empty and lane must be valid")
    node["assignee"] = {
        "lane": lane,
        "provider": provider,
        "model": model,
        "source": source,
        "pinned_at": at if source == "manual" else None,
        "pinned_by": by if source == "manual" else None,
    }
    node["updated_at"] = at


def _finish_mutation(
    board: dict[str, Any], op: str, detail: str, at: str, project: str | None = None
) -> None:
    _promote_ready_nodes(board, at, project=project)
    _recompute_status(board)
    board["revision"] += 1
    board["updated_at"] = at
    board.setdefault("history", []).append(
        {"at": at, "op": op, "revision": board["revision"], "detail": detail}
    )
    _validate_invariants(board)


def _load_closed_ids(root: str, closure_path: str | None) -> set[str]:
    if closure_path:
        abs_path = _input_path(root, closure_path)
        if not os.path.isfile(abs_path):
            raise BoardError(4, f"closure file not found: {closure_path}")
        if abs_path.lower().endswith(".json"):
            data = _read_json(abs_path, "closure file")
            if isinstance(data, dict) and isinstance(data.get("closed_finding_ids"), list):
                return {str(x).strip() for x in data["closed_finding_ids"] if str(x).strip()}
            if isinstance(data, list):
                return {str(x).strip() for x in data if str(x).strip()}
            raise BoardError(4, "closure JSON must be a list or object with closed_finding_ids")
        return set(gate_common.closed_finding_ids(abs_path))
    default_ledger = os.path.join(root, "_work", "plan", "review_ledger.md")
    if os.path.isfile(default_ledger):
        return set(gate_common.closed_finding_ids(default_ledger))
    return set()


def _load_envelope_dict(path: str) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8-sig") as handle:
        text = handle.read()
    if text.lstrip().startswith("{"):
        data = json.loads(text)
        if isinstance(data, dict):
            return data
    return validate_result.load_envelope(path)


def _validate_review_call_and_derive(
    root: str,
    board: dict[str, Any],
    node: dict[str, Any],
    producer: dict[str, Any],
    options: dict[str, Any],
) -> tuple[str, list[dict[str, str]], str, str]:
    request_id = options.get("request_id")
    if not isinstance(request_id, str) or not request_id.strip():
        raise BoardError(4, "review_request_id_required: review requires --request-id <gpt_call_id>")
    request_id = request_id.strip()
    if not TASK_RE.fullmatch(request_id):
        raise BoardError(4, "review_request_id_invalid: invalid request_id format")

    call_path = os.path.join(root, "_work", "calls", f"{request_id}.json")
    if not _within(call_path, root) or not os.path.isfile(call_path):
        raise BoardError(4, f"review_call_missing: call record not found for {request_id}")
    call = _read_json(call_path, "GPT review call record")
    if not isinstance(call, dict):
        raise BoardError(4, "review_call_invalid: call record must be a JSON object")

    task_owner = call.get("task_owner")
    is_gpt = task_owner == "gpt" or role_policy.is_gpt_assignee(
        {"lane": str(call.get("lane") or ""), "model": str(call.get("model") or "")}
    )
    if (task_owner is not None and task_owner != "gpt") or not is_gpt:
        raise BoardError(4, "review_call_unauthorized: call record is not owned by GPT")
    if call.get("role") != "review":
        raise BoardError(4, "review_call_invalid: call role must be 'review'")
    if call.get("status") != "ok":
        raise BoardError(4, f"review_call_not_ok: call status is {call.get('status')}")

    result_ref = (
        call.get("result_file")
        or call.get("result_path")
        or call.get("output_file")
        or options.get("result_file")
    )
    envelope_ref = call.get("envelope") or call.get("envelope_file") or options.get("envelope_file")
    if not isinstance(result_ref, str) or not result_ref.strip():
        raise BoardError(4, "review_result_missing: call record has no result file")
    if not isinstance(envelope_ref, str) or not envelope_ref.strip():
        raise BoardError(4, "review_envelope_missing: call record has no envelope file")

    result_abs = _input_path(root, result_ref)
    envelope_abs = _input_path(root, envelope_ref)
    if not os.path.isfile(result_abs):
        raise BoardError(4, f"review_result_missing: {result_ref}")
    if not os.path.isfile(envelope_abs):
        raise BoardError(4, f"review_envelope_missing: {envelope_ref}")

    try:
        result_data, errors, _warnings = validate_result.validate_files(
            result_abs, envelope_path=envelope_abs
        )
    except (OSError, ValueError, TypeError) as exc:
        raise BoardError(4, f"review_result_validation_error: {exc}") from exc
    if errors:
        raise BoardError(4, f"invalid_review_result: {'; '.join(errors[:5])}")
    if not isinstance(result_data, dict):
        raise BoardError(4, "invalid_review_result: result must be a JSON object")
    if result_data.get("request_id") != request_id:
        raise BoardError(4, "review_result_mismatch: result request_id does not match --request-id")

    env = _load_envelope_dict(envelope_abs)
    if env.get("board_task") != board.get("task_id"):
        raise BoardError(4, "review_envelope_mismatch: board_task mismatch")
    if env.get("board_node") != producer.get("id"):
        raise BoardError(4, "review_envelope_mismatch: board_node mismatch")
    try:
        env_attempt = int(env.get("attempt"))
    except (TypeError, ValueError):
        raise BoardError(4, "review_envelope_mismatch: missing or invalid attempt") from None
    if env_attempt != producer.get("attempt"):
        raise BoardError(4, "review_envelope_stale: attempt does not match producer attempt")
    produce_req_id = env.get("produce_request_id")
    if not isinstance(produce_req_id, str) or not produce_req_id.strip():
        raise BoardError(4, "review_envelope_mismatch: missing produce_request_id")

    dc = producer.get("delivery_check")
    if isinstance(dc, dict):
        dc_ok, blocked_reason = _delivery_check_status(root, board, producer)
        if not dc_ok:
            raise BoardError(4, f"{blocked_reason}: producer delivery_check is invalid")
        if str(result_data.get("artifact_hash", "")).lower() != str(dc["artifact_sha256"]).lower():
            raise BoardError(4, "review_artifact_hash_mismatch: result artifact_hash != delivery_check")
        env_ev_sha = str(env.get("evidence_sha256") or "").lower()
        if not env_ev_sha or env_ev_sha != str(dc["evidence_sha256"]).lower():
            raise BoardError(4, "review_evidence_hash_mismatch: envelope evidence_sha256 != delivery_check")

    closure_ref = options.get("closure_file") or call.get("closure_file") or call.get("ledger")
    closed_ids = _load_closed_ids(root, closure_ref)

    open_items: list[str] = []
    board_findings: list[dict[str, str]] = []
    for idx, finding in enumerate(result_data.get("findings") or []):
        if not isinstance(finding, dict):
            continue
        sev = str(finding.get("severity") or "").strip()
        fid = str(finding.get("id") or "").strip()
        is_closed = bool(fid and fid in closed_ids)
        if sev in BLOCKING_SEVERITIES and not is_closed:
            open_items.append(fid or f"<finding#{idx + 1}-without-id>")
        board_findings.append(
            {
                "id": fid or f"F-{idx + 1}",
                "severity": sev or "notice",
                "where": f"{finding.get('location', '?')}:{finding.get('target', '?')}",
                "status": "fixed" if is_closed else "open",
            }
        )

    for challenge in result_data.get("challenges") or []:
        if not isinstance(challenge, dict):
            continue
        prior_id = str(challenge.get("id") or "").strip()
        if not prior_id:
            open_items.append("<challenge-without-prior-id>")
            continue
        instance = f"C-{request_id}-{prior_id}"
        if instance not in closed_ids:
            open_items.append(instance)

    derived_verdict = "pass" if not open_items else "fail"
    cli_verdict = options.get("verdict")
    if cli_verdict is not None and cli_verdict != derived_verdict:
        raise BoardError(
            4,
            f"verdict_mismatch: derived {derived_verdict} from open_items={open_items[:5]}, got {cli_verdict}",
        )
    by = (
        options.get("by")
        or call.get("model")
        or node.get("assignee", {}).get("model")
        or _family(node)
        or "gpt"
    )
    return derived_verdict, board_findings, str(by), request_id


def apply_op(
    op: str,
    project: str,
    task: str,
    *,
    expected_revision: int | None,
    receipts: str | None = None,
    **options: Any,
) -> dict[str, Any]:
    """Acquire the board lock, then apply exactly one mutating operation."""

    with _BoardLock(project, task):
        return _apply_op(
            op,
            project,
            task,
            expected_revision=expected_revision,
            receipts=receipts,
            **options,
        )


def _apply_op(
    op: str,
    project: str,
    task: str,
    *,
    expected_revision: int | None,
    receipts: str | None = None,
    **options: Any,
) -> dict[str, Any]:
    """Apply and persist one mutating operation, returning the new board."""

    if op not in MUTATING_OPS:
        raise BoardError(2, f"unknown mutating operation: {op}")
    if expected_revision is None or expected_revision < 0:
        raise BoardError(2, "--expected-revision must be a non-negative integer")
    if not receipts:
        raise BoardError(4, "every mutation requires --receipts", {"chain": "missing"})
    root = _project_root(project)
    board_path = _board_path(root, task)
    receipt_path = _receipt_path(root, receipts)
    at = _now()

    if op == "init":
        if os.path.exists(board_path):
            existing = load_board(root, task)
            if existing["revision"] != expected_revision:
                raise BoardError(3, "revision mismatch")
            raise BoardError(3, "board already exists")
        if expected_revision != 0:
            raise BoardError(3, "revision mismatch")
        title = options.get("title")
        if not isinstance(title, str) or not title:
            raise BoardError(2, "--title must not be empty")
        board: dict[str, Any] = {
            "schema": SCHEMA,
            "task_id": task,
            "title": title,
            "status": "planning",
            "revision": 1,
            "created_at": at,
            "updated_at": at,
            "review_policy": {"independent_family": True, "block_on": ["high", "medium"]},
            "delivery": {"delivered_at": None, "commit": None},
            "nodes": [],
            "history": [{"at": at, "op": "init", "revision": 1, "detail": title}],
        }
        _validate_invariants(board)
    else:
        board = load_board(root, task)
        if board["revision"] != expected_revision:
            raise BoardError(3, "revision mismatch")
        _validate_invariants(board)
        if board.get("delivery", {}).get("delivered_at"):
            raise BoardError(3, "delivered boards are immutable")
        if receipt_path is not None:
            # Never re-bless a board that was edited outside this process: the tip must
            # already match the bytes we are about to mutate.
            chain = _chain_status(receipt_path, _board_bytes(root, board))
            if chain != "ok":
                chain_error = "missing" if chain == "missing" else (
                    "broken" if chain == "broken" else "stale"
                )
                raise BoardError(
                    4, f"receipt chain is {chain_error} before {op}", {"chain": chain_error}
                )

        if op == "plan":
            if board.get("status") != "planning":
                raise BoardError(3, "plan is allowed only while the board is planning")
            path = _input_path(root, options.get("nodes_file", ""))
            planned = _normal_nodes(_read_json(path, "nodes file"), at)
            if not planned:
                raise BoardError(4, "a plan needs at least one node")
            if not any(node.get("kind") == "review" for node in planned):
                raise BoardError(4, "a plan needs at least one independent review node")
            board["nodes"] = planned
            _finish_mutation(board, op, f"nodes={len(board['nodes'])}", at, project=root)

        elif op in {"assign", "pin"}:
            node = _get_node(board, options.get("node", ""))
            if node.get("status") not in {"pending", "ready", "rework"}:
                raise BoardError(
                    4,
                    f"assignment of {node['id']} is locked in status {node.get('status')}",
                )
            if op == "assign" and node.get("assignee", {}).get("source") == "manual":
                raise BoardError(4, "manual assignment can only be changed by pin")
            by = options.get("by") if op == "pin" else None
            if op == "pin" and (not isinstance(by, str) or not by):
                raise BoardError(2, "--by must not be empty")
            previous_assignee = copy.deepcopy(node.get("assignee"))
            next_assignee = {
                "lane": options.get("lane", ""),
                "provider": options.get("provider", ""),
                "model": options.get("model", ""),
                "source": "manual" if op == "pin" else "auto",
            }
            if node.get("kind") in {"work", "integrate"}:
                if role_policy.is_deepseek_assignee(next_assignee) or role_policy.is_gpt_assignee(
                    next_assignee
                ):
                    raise BoardError(
                        4,
                        f"work/integrate node {node['id']} can only be owned by gemini",
                    )
            fallback_reason = options.get("fallback_reason")
            transition = role_policy.validate_transition(
                node,
                previous_assignee,
                next_assignee,
                fallback_reason=fallback_reason,
            )
            if not transition["ok"]:
                raise BoardError(4, transition["message"])
            _set_assignment(
                node,
                options.get("lane", ""),
                options.get("provider", ""),
                options.get("model", ""),
                "manual" if op == "pin" else "auto",
                at,
                by,
            )
            note = options.get("note")
            if transition["reassigned"]:
                if (
                    "original_producer" not in node
                    and isinstance(previous_assignee, dict)
                    and previous_assignee.get("lane")
                ):
                    node["original_producer"] = copy.deepcopy(previous_assignee)
                if transition["fallback_reason"]:
                    node.setdefault("fallback_history", []).append(
                        {
                            "at": at,
                            "by": by or "auto",
                            "from_assignee": copy.deepcopy(previous_assignee),
                            "to_assignee": copy.deepcopy(node["assignee"]),
                            "from_owner": transition["previous_owner"],
                            "to_owner": transition["next_owner"],
                            "reason": transition["fallback_reason"],
                            "attempt": node.get("attempt", 1),
                            "note": note,
                        }
                    )
            suffix = f" note={note}" if op == "pin" and note else ""
            if transition["reassigned"] and transition["fallback_reason"]:
                suffix += f" fallback_reason={transition['fallback_reason']}"
            _finish_mutation(board, op, f"node={node['id']}{suffix}", at, project=root)

        elif op == "start":
            node = _get_node(board, options.get("node", ""))
            kind = node.get("kind")
            status = node.get("status")
            if status == "pending" and _ready_condition(board, node, project=root):
                node["status"] = "ready"  # T1 or T7 immediately followed by T2 or T8.
                status = "ready"
            if kind in {"work", "integrate"}:
                if status == "ready":
                    if not _assignee_resolved(node):
                        raise BoardError(3, "assignee is unresolved")
                    node["status"] = "running"
                elif status in {"rework", "failed"}:
                    if not _deps_done(node, _node_map(board)) or not _assignee_resolved(node):
                        raise BoardError(3, "restart prerequisites are not satisfied")
                    node["attempt"] += 1
                    node["result"] = None
                    if node.get("delivery_check") is not None:
                        node.setdefault("delivery_check_history", []).append(
                            copy.deepcopy(node["delivery_check"])
                        )
                        node["delivery_check"] = None
                    node["status"] = "running"
                else:
                    raise BoardError(3, f"invalid start transition for {kind}: {status}")
            elif kind == "review" and status == "ready":
                if not _assignee_resolved(node):
                    raise BoardError(3, "assignee is unresolved")
                producer = _node_map(board)[node["reviews"]]
                dc_ok, blocked_reason = _delivery_check_status(root, board, producer)
                if not dc_ok:
                    raise BoardError(
                        4, f"{blocked_reason}: run delivery-check before starting GPT review"
                    )
                node["review"] = {
                    "verdict": None,
                    "attempt": producer["attempt"],
                    "findings": [],
                    "by": None,
                    "at": None,
                }
                node["status"] = "running"
            elif kind == "review" and status == "pending":
                producer = _node_map(board).get(node.get("reviews", ""))
                if producer and producer.get("status") == "review":
                    dc_ok, blocked_reason = _delivery_check_status(root, board, producer)
                    if not dc_ok:
                        raise BoardError(
                            4, f"{blocked_reason}: run delivery-check before starting GPT review"
                        )
                raise BoardError(3, f"invalid start transition for {kind}: {status}")
            else:
                raise BoardError(3, f"invalid start transition for {kind}: {status}")
            node["updated_at"] = at
            _finish_mutation(board, op, f"node={node['id']} attempt={node['attempt']}", at, project=root)

        elif op == "result":
            node = _get_node(board, options.get("node", ""))
            if node.get("kind") not in {"work", "integrate"} or node.get("status") != "running":
                raise BoardError(3, "result requires a running work or integrate node")
            summary = options.get("summary")
            if not isinstance(summary, str) or not summary:
                raise BoardError(2, "--summary must not be empty")
            artifact = options.get("artifact")
            commit = options.get("commit")
            child_session = options.get("child_session")
            child_model = options.get("child_model")
            for field_name, field_value in (
                ("artifact", artifact),
                ("commit", commit),
                ("child_session", child_session),
                ("child_model", child_model),
            ):
                if field_value is not None and (
                    not isinstance(field_value, str) or not field_value
                ):
                    raise BoardError(4, f"result {field_name} must be a non-empty string")
            child_pair = bool(child_session and child_model)
            artifact_pair = bool(artifact and commit)
            if bool(child_session) != bool(child_model) or bool(artifact) != bool(commit):
                raise BoardError(4, "result receipt fields must be supplied in complete pairs")
            if child_pair:
                if child_model != node.get("assignee", {}).get("model"):
                    raise BoardError(4, "child model does not match the assigned model")
                verified = "child"
            elif options.get("no_subagent") and artifact_pair:
                verified = "artifact"
            else:
                raise BoardError(4, "result has no acceptable child or artifact receipt")
            node["result"] = {
                "summary": summary,
                "artifact": artifact,
                "commit": commit,
                "child_session": child_session,
                "child_model": child_model,
                "verified": verified,
            }
            node["status"] = "review"
            node["updated_at"] = at
            _finish_mutation(board, op, f"node={node['id']} verified={verified}", at, project=root)

        elif op == "delivery-check":
            node = _get_node(board, options.get("node", ""))
            if node.get("kind") not in {"work", "integrate"}:
                raise BoardError(4, "delivery-check is only allowed on work/integrate nodes")
            if node.get("status") != "review" or not isinstance(node.get("result"), dict):
                raise BoardError(
                    4, "delivery-check requires work/integrate node in status 'review' with result"
                )
            existing_dc = node.get("delivery_check")
            if existing_dc is not None:
                if not isinstance(existing_dc, dict) or existing_dc.get("verdict") != "aborted":
                    raise BoardError(
                        4,
                        f"delivery_check_conflict: existing delivery_check has verdict {existing_dc.get('verdict') if isinstance(existing_dc, dict) else 'invalid'}",
                    )

            supervisor_session = options.get("supervisor_session")
            if not isinstance(supervisor_session, str) or not supervisor_session.strip():
                raise BoardError(2, "--supervisor-session must not be empty")
            supervisor_session = supervisor_session.strip()
            bound_session = _load_supervisor_binding(root, board)
            if supervisor_session != bound_session:
                raise BoardError(4, "supervisor_session_mismatch: session is not the bound supervisor")
            secret = _proof_secret()
            proof, channel_info = _read_proof_from_channel(
                bool(options.get("supervisor_proof_stdin")),
                options.get("supervisor_proof_pipe"),
            )
            _verify_proof_signature(proof, secret)
            if proof.get("issuer") not in TRUSTED_PROOF_ISSUERS:
                raise BoardError(4, "supervisor_proof_untrusted: untrusted proof issuer")
            if proof.get("op") != "delivery-check":
                raise BoardError(4, "supervisor_proof_invalid: op mismatch")
            if proof.get("supervisor_session") != bound_session:
                raise BoardError(4, "supervisor_proof_invalid: supervisor_session mismatch")
            proof_root = proof.get("project_root")
            if not isinstance(proof_root, str) or _norm(proof_root) != root:
                raise BoardError(4, "supervisor_proof_invalid: project_root mismatch")
            if proof.get("task_id") != task or proof.get("node_id") != node["id"]:
                raise BoardError(4, "supervisor_proof_invalid: task_id or node_id mismatch")
            if proof.get("expected_revision") is not None and proof.get("expected_revision") != board["revision"]:
                raise BoardError(4, "supervisor_proof_invalid: expected_revision mismatch")

            now_dt = _parse_iso(at)
            issued_dt = _parse_iso(proof.get("issued_at"), "issued_at")
            expires_dt = _parse_iso(proof.get("expires_at"), "expires_at")
            if expires_dt <= issued_dt or (expires_dt - issued_dt) > timedelta(seconds=PROOF_MAX_TTL_SECONDS):
                raise BoardError(4, "supervisor_proof_invalid: proof TTL exceeds maximum 60s")
            if now_dt > expires_dt or issued_dt > now_dt + timedelta(seconds=5):
                raise BoardError(4, "supervisor_proof_expired: proof is expired or not yet valid")

            request_id = proof.get("request_id")
            if not isinstance(request_id, str) or not request_id.strip():
                raise BoardError(4, "supervisor_proof_invalid: missing request_id")
            request_id = request_id.strip()
            cli_request_id = options.get("request_id")
            if cli_request_id is not None and str(cli_request_id).strip() != request_id:
                raise BoardError(4, "supervisor_proof_invalid: --request-id does not match proof request_id")
            if existing_dc is not None and request_id == existing_dc.get("request_id"):
                raise BoardError(
                    4, "recheck_requires_fresh_request_id: cannot reuse aborted request_id"
                )

            nonce = _consume_nonce(
                root,
                proof.get("nonce"),
                op="delivery-check",
                task_id=task,
                node_id=node["id"],
                request_id=request_id,
                at=at,
            )

            checks_arg = options.get("checks_json")
            if not isinstance(checks_arg, str) or not checks_arg.strip():
                raise BoardError(2, "--checks-json is required")
            checks_raw: Any
            candidate_checks_path = checks_arg if os.path.isabs(checks_arg) else os.path.join(root, checks_arg)
            if os.path.isfile(_norm(candidate_checks_path)):
                checks_raw = _read_json(_input_path(root, checks_arg), "checks file")
            else:
                try:
                    checks_raw = json.loads(checks_arg)
                except json.JSONDecodeError as exc:
                    raise BoardError(4, f"invalid --checks-json: {exc}") from exc
            checks = _validate_checks_dict(checks_raw)

            artifact_arg = options.get("artifact")
            commit_arg = options.get("commit")
            evidence_id = options.get("evidence_id")
            evidence_sha256 = options.get("evidence_sha256")
            if not isinstance(artifact_arg, str) or not artifact_arg.strip():
                raise BoardError(2, "--artifact must not be empty")
            if not isinstance(commit_arg, str) or not commit_arg.strip():
                raise BoardError(2, "--commit must not be empty")
            if not isinstance(evidence_id, str) or not evidence_id.strip():
                raise BoardError(2, "--evidence-id must not be empty")
            if not isinstance(evidence_sha256, str) or not HEX64_RE.fullmatch(evidence_sha256):
                raise BoardError(4, "--evidence-sha256 must be a 64-hex SHA-256 digest")

            artifact_abs = _input_path(root, artifact_arg)
            if not os.path.isfile(artifact_abs):
                raise BoardError(4, f"delivery_check artifact not found: {artifact_arg}")
            artifact_sha256 = _sha256_file(artifact_abs)
            res = node["result"]
            if res.get("artifact") and _input_path(root, res["artifact"]) != artifact_abs:
                raise BoardError(4, "delivery_check artifact does not match node result artifact")
            if res.get("commit") and res["commit"] != commit_arg.strip():
                raise BoardError(4, "delivery_check commit does not match node result commit")

            ev_abs = _resolve_evidence_file(root, evidence_id.strip())
            actual_ev_sha = _sha256_file(ev_abs)
            if actual_ev_sha.lower() != evidence_sha256.lower():
                raise BoardError(4, "evidence_sha256_mismatch: evidence file hash does not match")

            # Server decides whether two-phase confirmation is required.
            channel_mode = proof.get("channel_mode")
            if channel_info["mode"] == "pipe" or channel_mode in {"pipe", "host_bridge", "controlled_pipe"}:
                requires_confirm = True
            elif (
                channel_info["mode"] == "stdin"
                and channel_mode == "direct_stdin"
                and proof.get("requires_cleanup_confirm") is False
            ):
                requires_confirm = False
            else:
                requires_confirm = True

            all_checks_ok = all(checks.values())
            if not all_checks_ok:
                derived_verdict = "fail"
            elif requires_confirm:
                derived_verdict = "pending_confirm"
            else:
                derived_verdict = "pass"

            cli_verdict = options.get("verdict")
            if cli_verdict is not None and cli_verdict != derived_verdict:
                raise BoardError(
                    4,
                    f"verdict_mismatch: server derived {derived_verdict}, got {cli_verdict}",
                )

            note = options.get("note")
            if note is not None:
                if not isinstance(note, str) or len(note) > 300:
                    raise BoardError(4, "--note must be a string <= 300 characters")

            if derived_verdict == "pending_confirm":
                token_sha = proof.get("confirm_token_sha256")
                if not isinstance(token_sha, str) or not HEX64_RE.fullmatch(token_sha):
                    raise BoardError(
                        4,
                        "confirm_token_missing: two-phase delivery-check requires confirm_token_sha256",
                    )
                gate_path = _gate_confirm_path(root, task, node["id"], node["attempt"])
                _write_gate_confirm(
                    gate_path,
                    {
                        "schema": 1,
                        "task_id": task,
                        "node_id": node["id"],
                        "attempt": node["attempt"],
                        "request_id": request_id,
                        "pending_revision": board["revision"] + 1,
                        "supervisor_session": bound_session,
                        "confirm_token_sha256": token_sha.lower(),
                        "created_at": at,
                    },
                )
            elif derived_verdict == "pass":
                if not channel_info["is_anonymous_stream"] or not channel_info["closed"]:
                    raise BoardError(
                        4,
                        "direct_proof_cleanup_unverified: stdin must be a closed anonymous pipe/stream",
                    )
                residual_candidates = [
                    os.path.join(root, GATES_DIR, f"{request_id}.proof"),
                    os.path.join(root, GATES_DIR, f"{nonce}.pipe"),
                ]
                if any(os.path.exists(p) for p in residual_candidates):
                    raise BoardError(
                        4,
                        "direct_proof_cleanup_unverified: residual proof/pipe artifact exists",
                    )

            rel_artifact = os.path.relpath(artifact_abs, root).replace(os.sep, "/")
            dc_record: dict[str, Any] = {
                "schema": 1,
                "verdict": derived_verdict,
                "checked_by": "deepseek",
                "checked_at": at,
                "supervisor_session": bound_session,
                "task_id": task,
                "node_id": node["id"],
                "attempt": node["attempt"],
                "request_id": request_id,
                "artifact": rel_artifact,
                "artifact_sha256": artifact_sha256,
                "commit": commit_arg.strip(),
                "evidence_id": evidence_id.strip(),
                "evidence_sha256": actual_ev_sha,
                "checks": checks,
            }
            if note is not None:
                dc_record["note"] = note
            if existing_dc is not None:
                node.setdefault("delivery_check_history", []).append(copy.deepcopy(existing_dc))
                dc_record["supersedes_request_id"] = existing_dc["request_id"]
                _append_gate_event(
                    root,
                    "delivery_check_recheck",
                    task_id=task,
                    node_id=node["id"],
                    attempt=node["attempt"],
                    request_id=request_id,
                    supersedes_request_id=existing_dc["request_id"],
                )

            node["delivery_check"] = dc_record
            if derived_verdict == "fail":
                node["status"] = "rework"
                node["result"] = None
            node["updated_at"] = at
            _finish_mutation(
                board,
                op,
                f"node={node['id']} request_id={request_id} verdict={derived_verdict}",
                at,
                project=root,
            )

        elif op == "delivery-check-confirm":
            node = _get_node(board, options.get("node", ""))
            if node.get("kind") not in {"work", "integrate"} or node.get("status") != "review":
                raise BoardError(4, "delivery-check-confirm requires work/integrate node in review")
            dc = node.get("delivery_check")
            if not isinstance(dc, dict) or dc.get("verdict") != "pending_confirm":
                raise BoardError(
                    4, "delivery_check_not_pending: node does not have a pending_confirm delivery_check"
                )
            supervisor_session = options.get("supervisor_session")
            if not isinstance(supervisor_session, str) or not supervisor_session.strip():
                raise BoardError(2, "--supervisor-session must not be empty")
            supervisor_session = supervisor_session.strip()
            bound_session = _load_supervisor_binding(root, board)
            if supervisor_session != bound_session:
                raise BoardError(4, "supervisor_session_mismatch: session is not the bound supervisor")
            secret = _proof_secret()
            proof, _ = _read_proof_from_channel(
                bool(options.get("supervisor_proof_stdin")),
                options.get("supervisor_proof_pipe"),
            )
            _verify_proof_signature(proof, secret)
            if proof.get("issuer") not in TRUSTED_PROOF_ISSUERS:
                raise BoardError(4, "cleanup_proof_untrusted: untrusted proof issuer")
            if proof.get("op") != "delivery-check-confirm":
                raise BoardError(4, "cleanup_proof_invalid: op mismatch")
            if proof.get("supervisor_session") != bound_session:
                raise BoardError(4, "cleanup_proof_invalid: supervisor_session mismatch")
            proof_root = proof.get("project_root")
            if not isinstance(proof_root, str) or _norm(proof_root) != root:
                raise BoardError(4, "cleanup_proof_invalid: project_root mismatch")
            if proof.get("task_id") != task or proof.get("node_id") != node["id"]:
                raise BoardError(4, "cleanup_proof_invalid: task_id or node_id mismatch")
            if proof.get("attempt") != node.get("attempt"):
                raise BoardError(4, "cleanup_proof_invalid: attempt mismatch")
            request_id = proof.get("request_id")
            if not isinstance(request_id, str) or request_id != dc.get("request_id"):
                raise BoardError(4, "cleanup_proof_invalid: request_id mismatch")
            cli_request_id = options.get("request_id")
            if cli_request_id is not None and str(cli_request_id).strip() != request_id:
                raise BoardError(4, "cleanup_proof_invalid: --request-id mismatch")
            if proof.get("cleanup_status") != "cleaned":
                raise BoardError(4, "cleanup_not_confirmed: cleanup_status must be 'cleaned'")

            now_dt = _parse_iso(at)
            issued_dt = _parse_iso(proof.get("issued_at"), "issued_at")
            expires_dt = _parse_iso(proof.get("expires_at"), "expires_at")
            if expires_dt <= issued_dt or (expires_dt - issued_dt) > timedelta(seconds=PROOF_MAX_TTL_SECONDS):
                raise BoardError(4, "cleanup_proof_invalid: proof TTL exceeds maximum 60s")
            if now_dt > expires_dt or issued_dt > now_dt + timedelta(seconds=5):
                raise BoardError(4, "cleanup_proof_expired: proof is expired or not yet valid")

            gate_path = _gate_confirm_path(root, task, node["id"], node["attempt"])
            if not os.path.isfile(gate_path):
                raise BoardError(4, "delivery_confirm_gate_missing: isolated confirm gate not found")
            gate = _read_json(gate_path, "delivery confirm gate")
            if (
                gate.get("task_id") != task
                or gate.get("node_id") != node["id"]
                or gate.get("attempt") != node["attempt"]
                or gate.get("request_id") != request_id
                or gate.get("supervisor_session") != bound_session
            ):
                raise BoardError(4, "delivery_confirm_gate_mismatch: gate binding mismatch")
            if proof.get("pending_revision") != gate.get("pending_revision") or proof.get("pending_revision") != board["revision"]:
                raise BoardError(4, "cleanup_proof_invalid: pending_revision mismatch")

            confirm_token = proof.get("confirm_token")
            if not isinstance(confirm_token, str) or not confirm_token:
                raise BoardError(4, "confirm_token_missing: cleanup_proof must carry confirm_token")
            token_digest = hashlib.sha256(confirm_token.encode("utf-8")).hexdigest()
            if not hmac.compare_digest(token_digest.lower(), str(gate.get("confirm_token_sha256", "")).lower()):
                raise BoardError(4, "confirm_token_mismatch: confirm_token does not match gate")

            cleanup_nonce = proof.get("cleanup_nonce") if proof.get("cleanup_nonce") is not None else proof.get("nonce")
            _consume_nonce(
                root,
                cleanup_nonce,
                op="delivery-check-confirm",
                task_id=task,
                node_id=node["id"],
                request_id=request_id,
                at=at,
            )
            _remove_gate_confirm(gate_path)

            dc["verdict"] = "pass"
            dc["confirmed_at"] = at
            node["updated_at"] = at
            _finish_mutation(
                board,
                op,
                f"node={node['id']} request_id={request_id} verdict=pass",
                at,
                project=root,
            )

        elif op == "delivery-check-abort":
            node = _get_node(board, options.get("node", ""))
            if node.get("kind") not in {"work", "integrate"}:
                raise BoardError(4, "delivery-check-abort requires a work/integrate node")
            dc = node.get("delivery_check")
            if not isinstance(dc, dict) or dc.get("verdict") != "pending_confirm":
                raise BoardError(
                    4, "delivery_check_not_pending: only pending_confirm delivery_check can be aborted"
                )
            supervisor_session = options.get("supervisor_session")
            if not isinstance(supervisor_session, str) or not supervisor_session.strip():
                raise BoardError(2, "--supervisor-session must not be empty")
            supervisor_session = supervisor_session.strip()
            bound_session = _load_supervisor_binding(root, board)
            if supervisor_session != bound_session:
                raise BoardError(4, "supervisor_session_mismatch: session is not the bound supervisor")
            request_id = options.get("request_id")
            if not isinstance(request_id, str) or request_id.strip() != dc.get("request_id"):
                raise BoardError(4, "abort_request_id_mismatch: --request-id does not match pending_confirm")
            reason = options.get("reason") or "aborted"
            if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 120:
                raise BoardError(4, "--reason must be a non-empty string <= 120 chars")
            if options.get("supervisor_proof_stdin") or options.get("supervisor_proof_pipe"):
                secret = _proof_secret()
                proof, _ = _read_proof_from_channel(
                    bool(options.get("supervisor_proof_stdin")),
                    options.get("supervisor_proof_pipe"),
                )
                _verify_proof_signature(proof, secret)
                if proof.get("issuer") not in TRUSTED_PROOF_ISSUERS:
                    raise BoardError(4, "supervisor_proof_untrusted: untrusted proof issuer")
                if proof.get("op") != "delivery-check-abort":
                    raise BoardError(4, "supervisor_proof_invalid: op mismatch")
                if proof.get("supervisor_session") != bound_session:
                    raise BoardError(4, "supervisor_proof_invalid: supervisor_session mismatch")
                if proof.get("task_id") != task or proof.get("node_id") != node["id"]:
                    raise BoardError(4, "supervisor_proof_invalid: task_id or node_id mismatch")
                if proof.get("request_id") != dc.get("request_id"):
                    raise BoardError(4, "supervisor_proof_invalid: request_id mismatch")

            gate_path = _gate_confirm_path(root, task, node["id"], node["attempt"])
            _remove_gate_confirm(gate_path)
            dc["verdict"] = "aborted"
            dc["aborted_at"] = at
            dc["abort_reason"] = reason.strip()
            node["updated_at"] = at
            _append_gate_event(
                root,
                "delivery_check_aborted",
                task_id=task,
                node_id=node["id"],
                attempt=node["attempt"],
                request_id=dc["request_id"],
                reason=dc["abort_reason"],
            )
            _finish_mutation(
                board,
                op,
                f"node={node['id']} request_id={dc['request_id']} verdict=aborted",
                at,
                project=root,
            )

        elif op == "review":
            node = _get_node(board, options.get("node", ""))
            if node.get("kind") != "review" or node.get("status") != "running":
                raise BoardError(3, "review verdict requires a running review node")
            producer = _node_map(board)[node["reviews"]]
            active_review = node.get("review")
            if (
                producer.get("status") != "review"
                or not isinstance(active_review, dict)
                or active_review.get("attempt") != producer.get("attempt")
            ):
                raise BoardError(3, "review attempt does not match the producer")
            verdict, findings, by, request_id = _validate_review_call_and_derive(
                root, board, node, producer, options
            )
            completed_review = {
                "verdict": verdict,
                "attempt": producer["attempt"],
                "findings": findings,
                "by": by,
                "at": at,
                "request_id": request_id,
            }
            if verdict == "pass":
                node["review"] = completed_review
                node["status"] = "done"
                producer["status"] = "done"
            else:
                # T10 retains the failed verdict/findings but clears the active attempt marker.
                completed_review["attempt"] = None
                node["review"] = completed_review
                node["status"] = "pending"
                producer["status"] = "rework"
                producer["result"] = None
                if producer.get("delivery_check") is not None:
                    producer.setdefault("delivery_check_history", []).append(
                        copy.deepcopy(producer["delivery_check"])
                    )
                    producer["delivery_check"] = None
            node["updated_at"] = at
            producer["updated_at"] = at
            _finish_mutation(
                board,
                op,
                f"node={node['id']} producer={producer['id']} request_id={request_id} verdict={verdict} findings={len(findings)}",
                at,
                project=root,
            )

        elif op == "fail":
            node = _get_node(board, options.get("node", ""))
            if node.get("status") != "running" or node.get("kind") not in {"work", "integrate"}:
                raise BoardError(3, "only a running work/integrate node can fail")
            reason = options.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                raise BoardError(2, "--reason must not be empty")
            node["status"] = "failed"
            node["updated_at"] = at
            _finish_mutation(board, op, f"node={node['id']} reason={reason}", at)

        elif op == "deliver":
            if receipt_path is None:
                raise BoardError(4, "delivery requires receipts", {"chain": "missing"})
            current_bytes = _board_bytes(root, board)
            chain = _chain_status(receipt_path, current_bytes)
            if chain != "ok":
                chain_error = "missing" if chain == "missing" else ("broken" if chain == "broken" else "stale")
                raise BoardError(4, f"receipt chain is {chain_error}", {"chain": chain_error})
            if board.get("status") != "reviewing":
                raise BoardError(3, f"deliver requires the reviewing state (now {board.get('status')})")
            if not _i7_ready(board) or any(
                node.get("status") in {"review", "rework", "failed"} for node in board.get("nodes", [])
            ):
                raise BoardError(4, "delivery gate is not satisfied")
            for node in board.get("nodes", []):
                if node.get("kind") not in {"work", "integrate"}:
                    continue
                result = node.get("result") or {}
                assignee = node.get("assignee") or {}
                if result.get("child_model") and assignee.get("model") and result["child_model"] != assignee["model"]:
                    raise BoardError(
                        4, f"node {node['id']} result does not match its current assignment"
                    )
            commit = options.get("commit")
            if not isinstance(commit, str) or not commit:
                raise BoardError(2, "--commit must not be empty")
            board["delivery"] = {"delivered_at": at, "commit": commit}
            _finish_mutation(board, op, f"commit={commit}", at)

        else:  # pragma: no cover - guarded by MUTATING_OPS
            raise BoardError(2, f"unsupported operation: {op}")

    data = write_board(root, board)
    if receipt_path is not None:
        _append_receipt(receipt_path, at, op, board["revision"], data)
    return board


def _add_common(
    parser: argparse.ArgumentParser, *, mutating: bool, receipts_required: bool = False
) -> None:
    parser.add_argument("--project", default=".")
    parser.add_argument("--task", required=True)
    if mutating:
        parser.add_argument("--expected-revision", required=True, type=int)
        parser.add_argument("--receipts", required=receipts_required)
    parser.add_argument("--json", action="store_true")


def _parser() -> argparse.ArgumentParser:
    parser = JsonArgumentParser(prog="orchestration.py", add_help=True)
    subparsers = parser.add_subparsers(dest="op", required=True, parser_class=JsonArgumentParser)

    init = subparsers.add_parser("init")
    _add_common(init, mutating=True, receipts_required=True)
    init.add_argument("--title", required=True)

    plan = subparsers.add_parser("plan")
    _add_common(plan, mutating=True, receipts_required=True)
    plan.add_argument("--nodes-file", required=True)

    for name in ("assign", "pin"):
        command = subparsers.add_parser(name)
        _add_common(command, mutating=True, receipts_required=True)
        command.add_argument("--node", required=True)
        command.add_argument("--lane", required=True, choices=sorted(LANES))
        command.add_argument("--provider", required=True)
        command.add_argument("--model", required=True)
        command.add_argument("--fallback-reason", default=None)
        if name == "pin":
            command.add_argument("--by", required=True)
            command.add_argument("--note")

    start = subparsers.add_parser("start")
    _add_common(start, mutating=True, receipts_required=True)
    start.add_argument("--node", required=True)

    result = subparsers.add_parser("result")
    _add_common(result, mutating=True, receipts_required=True)
    result.add_argument("--node", required=True)
    result.add_argument("--summary", required=True)
    result.add_argument("--artifact")
    result.add_argument("--commit")
    result.add_argument("--child-session")
    result.add_argument("--child-model")
    result.add_argument("--no-subagent", action="store_true")

    review = subparsers.add_parser("review")
    _add_common(review, mutating=True, receipts_required=True)
    review.add_argument("--node", required=True)
    review.add_argument("--request-id", required=True)
    review.add_argument("--verdict", choices=("pass", "fail"), default=None)
    review.add_argument("--findings-file")
    review.add_argument("--closure-file")
    review.add_argument("--result-file")
    review.add_argument("--envelope-file")
    review.add_argument("--by")

    dc = subparsers.add_parser("delivery-check")
    _add_common(dc, mutating=True, receipts_required=True)
    dc.add_argument("--node", required=True)
    dc.add_argument("--artifact", required=True)
    dc.add_argument("--commit", required=True)
    dc.add_argument("--evidence-id", required=True)
    dc.add_argument("--evidence-sha256", required=True)
    dc.add_argument("--checks-json", required=True)
    dc.add_argument("--supervisor-session", required=True)
    dc.add_argument("--request-id", default=None)
    dc.add_argument("--note", default=None)
    dc.add_argument("--verdict", choices=sorted(DELIVERY_CHECK_VERDICTS), default=None)
    dc_proof = dc.add_mutually_exclusive_group(required=True)
    dc_proof.add_argument("--supervisor-proof-stdin", action="store_true")
    dc_proof.add_argument("--supervisor-proof-pipe", default=None)

    dcc = subparsers.add_parser("delivery-check-confirm")
    _add_common(dcc, mutating=True, receipts_required=True)
    dcc.add_argument("--node", required=True)
    dcc.add_argument("--supervisor-session", required=True)
    dcc.add_argument("--request-id", default=None)
    dcc_proof = dcc.add_mutually_exclusive_group(required=True)
    dcc_proof.add_argument("--supervisor-proof-stdin", action="store_true")
    dcc_proof.add_argument("--supervisor-proof-pipe", default=None)

    dca = subparsers.add_parser("delivery-check-abort")
    _add_common(dca, mutating=True, receipts_required=True)
    dca.add_argument("--node", required=True)
    dca.add_argument("--supervisor-session", required=True)
    dca.add_argument("--request-id", required=True)
    dca.add_argument("--reason", default="aborted")
    dca_proof = dca.add_mutually_exclusive_group(required=False)
    dca_proof.add_argument("--supervisor-proof-stdin", action="store_true")
    dca_proof.add_argument("--supervisor-proof-pipe", default=None)

    fail = subparsers.add_parser("fail")
    _add_common(fail, mutating=True, receipts_required=True)
    fail.add_argument("--node", required=True)
    fail.add_argument("--reason", required=True)

    deliver = subparsers.add_parser("deliver")
    _add_common(deliver, mutating=True, receipts_required=True)
    deliver.add_argument("--commit", required=True)

    state = subparsers.add_parser("state")
    _add_common(state, mutating=False)
    state.add_argument("--receipts")
    return parser


def _emit(payload: dict[str, Any], *, stderr: bool = False) -> None:
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    stream = sys.stderr if stderr else sys.stdout
    stream.write(text + "\n")


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="strict")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    try:
        args = _parser().parse_args(argv)
        values = vars(args)
        op = values.pop("op")
        project = values.pop("project")
        task = values.pop("task")
        values.pop("json", None)
        if op == "state":
            receipt_value = values.pop("receipts", None)
            root = _project_root(project)
            board = load_board(root, task)
            _validate_invariants(board)
            receipt_path = _receipt_path(root, receipt_value)
            task_snapshot = snapshot(board, receipt_path, _board_bytes(root, board), project=root)
        else:
            expected = values.pop("expected_revision")
            receipt_value = values.pop("receipts", None)
            board = apply_op(
                op,
                project,
                task,
                expected_revision=expected,
                receipts=receipt_value,
                **values,
            )
            root = _project_root(project)
            receipt_path = _receipt_path(root, receipt_value)
            task_snapshot = snapshot(board, receipt_path, _board_bytes(root, board), project=root)
        _emit({"ok": True, "code": 0, "message": "ok", "task": task_snapshot})
        return 0
    except BoardError as exc:
        payload = {"ok": False, "code": exc.code, "message": exc.message, "error": exc.error}
        _emit(payload)
        _emit(payload, stderr=True)
        return exc.code
    except (OSError, UnicodeError, ValueError, TypeError) as exc:
        payload = {"ok": False, "code": 1, "message": str(exc), "error": str(exc)}
        _emit(payload)
        _emit(payload, stderr=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())

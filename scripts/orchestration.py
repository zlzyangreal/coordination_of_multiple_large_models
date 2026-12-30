#!/usr/bin/env python3
"""Deterministic orchestration board for DSH multi-model collaboration.

The module deliberately uses only the Python standard library.  Its public helpers are
``load_board``, ``write_board``, ``apply_op`` and ``snapshot``; the command-line interface is
the sole integration surface used by the host bridge.

Two-phase delivery-check confirmation protocol:
1. ``delivery-check`` records ``pending_confirm`` and writes an isolated confirm gate.
2. ``delivery-check-confirm`` verifies cleanup proof, writes ``pending_release`` (ineligible
   for review/start/deliver), and preserves the gate, journal, and in-progress nonce.
3. ``delivery-check-release`` verifies host attestation that second-phase transport/resources
   were affirmatively released, promotes ``pending_release`` to ``pass``, and cleans up
   the gate, journal, and nonces after durable board and receipt persistence.
4. ``delivery-check-abort`` durably writes ``aborted`` and its receipt before removing any
   gate, journal, or nonce; failed writes/rollbacks preserve journal and nonce state.
"""

from __future__ import annotations

import argparse
import copy
import ctypes
import hashlib
import hmac
import json
import os
import re
import stat
import sys
import threading
from datetime import datetime, timedelta
from typing import Any, Callable, NoReturn

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import authority  # noqa: E402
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
    "delivery-check-release",
    "delivery-check-abort",
}
DELIVERY_CHECK_VERDICTS = {"pending_confirm", "pending_release", "pass", "fail", "aborted"}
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
    "released_at",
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
PROOF_CHANNEL_TIMEOUT_SECONDS = 5.0
PROOF_MAX_BYTES = 64 * 1024
SHELL_EXECUTABLES = {"cmd.exe", "powershell.exe", "pwsh.exe", "bash.exe", "bash", "sh", "zsh", "fish"}
V342_CUTOFF_ISO = "2026-12-28T00:00:00+08:00"
EVIDENCE_PASS_STATUSES = {"ok", "pass", "passed", "success"}
EVIDENCE_FAIL_STATUSES = {"fail", "failed", "error", "aborted", "rejected"}
FILE_TYPE_PIPE = 0x0003
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259
CSIDL_COMMON_APPDATA = 0x0023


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


def _compact_canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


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
    _validate_invariants(value, project=_project_root(project))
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


def _windows_system_drive() -> str:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    buf = ctypes.create_unicode_buffer(32768)
    n = kernel32.GetSystemWindowsDirectoryW(buf, 32768)
    if n > 0 and buf.value:
        drive = os.path.splitdrive(buf.value)[0]
        if drive:
            return drive
    raise BoardError(4, "supervisor_authority_untrusted: cannot resolve Windows system drive")


def _common_app_data_dir() -> str | None:
    if os.name != "nt":
        return None
    sys_drive = _windows_system_drive()
    try:
        buf = ctypes.create_unicode_buffer(32768)
        res = ctypes.windll.shell32.SHGetFolderPathW(
            None, CSIDL_COMMON_APPDATA, None, 0, buf
        )
        if res == 0 and buf.value:
            app_drive = os.path.splitdrive(buf.value)[0]
            if app_drive.lower() == sys_drive.lower():
                return buf.value
            raise BoardError(
                4,
                "supervisor_authority_untrusted: CommonAppData drive disagrees with Windows system drive",
            )
    except BoardError:
        raise
    except Exception:
        pass
    return os.path.join(sys_drive + os.sep, "ProgramData")


def _validate_windows_authority_store(path: str, common_app: str) -> None:
    import ctypes.wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
    INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF

    parent_dir = os.path.dirname(path)
    for target in (common_app, parent_dir, path):
        attrs = kernel32.GetFileAttributesW(target)
        if attrs == INVALID_FILE_ATTRIBUTES:
            raise BoardError(4, f"supervisor_authority_untrusted: cannot stat {target}")
        if attrs & FILE_ATTRIBUTE_REPARSE_POINT:
            raise BoardError(
                4,
                "supervisor_authority_untrusted: host authority path contains a reparse point/symlink",
            )

    expected_path = os.path.normcase(
        os.path.abspath(os.path.join(common_app, "DSH", "supervisor_authority.json"))
    )
    resolved_path = os.path.normcase(os.path.realpath(path))
    if resolved_path != expected_path:
        raise BoardError(
            4,
            "supervisor_authority_untrusted: resolved host authority path does not match trust anchor",
        )

    class ACL_SIZE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("AceCount", ctypes.wintypes.DWORD),
            ("AclBytesInUse", ctypes.wintypes.DWORD),
            ("AclBytesFree", ctypes.wintypes.DWORD),
        ]

    class ACE_HEADER(ctypes.Structure):
        _fields_ = [
            ("AceType", ctypes.wintypes.BYTE),
            ("AceFlags", ctypes.wintypes.BYTE),
            ("AceSize", ctypes.wintypes.WORD),
        ]

    class ACCESS_ALLOWED_ACE(ctypes.Structure):
        _fields_ = [
            ("Header", ACE_HEADER),
            ("Mask", ctypes.wintypes.DWORD),
            ("SidStart", ctypes.wintypes.DWORD),
        ]

    SE_FILE_OBJECT = 1
    OWNER_SECURITY_INFORMATION = 0x00000001
    DACL_SECURITY_INFORMATION = 0x00000004
    AclSizeInformation = 2
    ACCESS_ALLOWED_ACE_TYPE = 0
    ACCESS_DENIED_ACE_TYPE = 1
    INHERIT_ONLY_ACE = 0x08
    WinLocalSystemSid = 22
    WinBuiltinAdministratorsSid = 26
    UNSAFE_WRITE_MASK = (
        0x0002  # FILE_WRITE_DATA / FILE_ADD_FILE
        | 0x0004  # FILE_APPEND_DATA / FILE_ADD_SUBDIRECTORY
        | 0x0010  # FILE_WRITE_EA
        | 0x0040  # FILE_DELETE_CHILD
        | 0x0100  # FILE_WRITE_ATTRIBUTES
        | 0x00010000  # DELETE
        | 0x00040000  # WRITE_DAC
        | 0x00080000  # WRITE_OWNER
        | 0x02000000  # MAXIMUM_ALLOWED
        | 0x40000000  # GENERIC_WRITE
        | 0x10000000  # GENERIC_ALL
    )
    UNSAFE_READ_MASK = (
        0x0001  # FILE_READ_DATA
        | 0x0008  # FILE_READ_EA
        | 0x0080  # FILE_READ_ATTRIBUTES
        | 0x02000000  # MAXIMUM_ALLOWED
        | 0x80000000  # GENERIC_READ
        | 0x10000000  # GENERIC_ALL
    )

    def _inspect_acl(target_path: str, *, allow_unauthorized_read: bool, label: str) -> None:
        owner_sid = ctypes.c_void_p()
        dacl = ctypes.c_void_p()
        sd = ctypes.c_void_p()
        rc = advapi32.GetNamedSecurityInfoW(
            target_path,
            SE_FILE_OBJECT,
            OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
            ctypes.byref(owner_sid),
            None,
            ctypes.byref(dacl),
            None,
            ctypes.byref(sd),
        )
        if rc != 0 or not sd.value:
            raise BoardError(
                4,
                f"supervisor_authority_untrusted: cannot query Windows ACL on {label} (err={rc})",
            )
        try:
            if not owner_sid.value or not (
                advapi32.IsWellKnownSid(owner_sid, WinLocalSystemSid)
                or advapi32.IsWellKnownSid(owner_sid, WinBuiltinAdministratorsSid)
            ):
                raise BoardError(
                    4,
                    f"supervisor_authority_untrusted: {label} owner must be SYSTEM or Administrators",
                )
            if not dacl.value:
                raise BoardError(
                    4,
                    f"supervisor_authority_untrusted: {label} has null DACL",
                )
            acl_info = ACL_SIZE_INFORMATION()
            if not advapi32.GetAclInformation(
                dacl, ctypes.byref(acl_info), ctypes.sizeof(acl_info), AclSizeInformation
            ):
                raise BoardError(
                    4,
                    f"supervisor_authority_untrusted: cannot inspect {label} DACL",
                )
            for idx in range(acl_info.AceCount):
                ace_ptr = ctypes.c_void_p()
                if not advapi32.GetAce(dacl, idx, ctypes.byref(ace_ptr)) or not ace_ptr.value:
                    raise BoardError(
                        4,
                        f"supervisor_authority_untrusted: failed to read {label} ACE",
                    )
                hdr = ACE_HEADER.from_address(ace_ptr.value)
                if hdr.AceFlags & INHERIT_ONLY_ACE:
                    continue
                if hdr.AceType == ACCESS_DENIED_ACE_TYPE:
                    continue
                if hdr.AceType != ACCESS_ALLOWED_ACE_TYPE:
                    raise BoardError(
                        4,
                        f"supervisor_authority_untrusted: unverifiable ACE type ({hdr.AceType}) on {label}",
                    )
                ace = ACCESS_ALLOWED_ACE.from_address(ace_ptr.value)
                sid_ptr = ctypes.c_void_p(ace_ptr.value + ACCESS_ALLOWED_ACE.SidStart.offset)
                is_authorized = bool(
                    advapi32.IsWellKnownSid(sid_ptr, WinLocalSystemSid)
                    or advapi32.IsWellKnownSid(sid_ptr, WinBuiltinAdministratorsSid)
                )
                if not is_authorized:
                    if ace.Mask & UNSAFE_WRITE_MASK:
                        raise BoardError(
                            4,
                            f"supervisor_authority_untrusted: {label} has unsafe Windows write/modify ACL",
                        )
                    if not allow_unauthorized_read and (ace.Mask & UNSAFE_READ_MASK):
                        raise BoardError(
                            4,
                            f"supervisor_authority_untrusted: {label} has unsafe Windows read ACL",
                        )
        finally:
            kernel32.LocalFree(sd)

    resolved_parent = os.path.normcase(os.path.realpath(parent_dir))
    _inspect_acl(resolved_parent, allow_unauthorized_read=True, label="host authority directory")
    _inspect_acl(resolved_path, allow_unauthorized_read=False, label="host authority store")


def _host_authority_records() -> list[dict[str, Any]]:
    candidates: list[str] = []
    common_app: str | None = None
    if os.name == "nt":
        common_app = _common_app_data_dir()
        if common_app:
            candidates.append(os.path.join(common_app, "DSH", "supervisor_authority.json"))
    else:
        candidates.append("/etc/dsh/supervisor_authority.json")
    records: list[dict[str, Any]] = []
    for path in candidates:
        if not os.path.isfile(path):
            continue
        st_mode: int | None = None
        if os.name != "nt":
            try:
                if os.path.islink(path):
                    raise BoardError(
                        4,
                        "supervisor_authority_untrusted: host authority store cannot be a symlink",
                    )
                st = os.stat(path)
                st_mode = st.st_mode
                if st.st_uid != 0 or (st.st_mode & 0o022) != 0:
                    raise BoardError(
                        4,
                        "supervisor_authority_untrusted: host authority store has unsafe ownership or permissions",
                    )
            except OSError as exc:
                raise BoardError(4, f"supervisor_authority_invalid: {exc}") from exc
        else:
            assert common_app is not None
            _validate_windows_authority_store(path, common_app)
        data = _read_json(path, "host supervisor authority")
        if isinstance(data, dict):
            if (
                os.name != "nt"
                and st_mode is not None
                and isinstance(data.get("verification_key"), str)
                and data.get("verification_key").strip()
                and (st_mode & 0o077) != 0
            ):
                raise BoardError(
                    4,
                    "supervisor_authority_untrusted: host authority store with verification_key must not be group/world readable",
                )
            records.append(data)
    return records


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


def _resolve_supervisor_authority(
    root: str, board: dict[str, Any], at: str
) -> tuple[str, str, dict[str, Any]]:
    """Resolve bound supervisor session, verification key, and host launch constraints via trusted authority."""

    gov_key_sha256: str | None = None
    gov_session: str | None = None
    gov_launch: dict[str, Any] = {}

    # 1. Check governance authority (mandate + control + pin + hash chains).
    mandate, control, problem = authority.load_governance(root)
    if problem is not None:
        raise BoardError(4, f"supervisor_authority_invalid: governance error: {problem}")
    if mandate is not None and control is not None:
        if control.get("enabled") is not True or control.get("paused") is True:
            raise BoardError(4, "supervisor_authority_inactive: governance is disabled or paused")
        auth_block = mandate.get("authority") or {}
        pin_data = gate_common.load_pin(root) or {}
        pin_gov = pin_data.get("governance") if isinstance(pin_data, dict) else {}
        mandate_key_sha = auth_block.get("supervisor_key_sha256")
        pin_key_sha = pin_gov.get("supervisor_key_sha256") if isinstance(pin_gov, dict) else None
        if (
            isinstance(mandate_key_sha, str)
            and HEX64_RE.fullmatch(mandate_key_sha)
            and isinstance(pin_key_sha, str)
            and HEX64_RE.fullmatch(pin_key_sha)
            and mandate_key_sha.lower() != pin_key_sha.lower()
        ):
            raise BoardError(
                4,
                "supervisor_authority_conflict: mandate and skill pin supervisor_key_sha256 disagree",
            )
        key_sha = mandate_key_sha or pin_key_sha
        if isinstance(key_sha, str) and HEX64_RE.fullmatch(key_sha):
            gov_key_sha256 = key_sha.lower()
        gov_sid = auth_block.get("supervisor_session")
        if isinstance(gov_sid, str) and gov_sid.strip():
            gov_session = gov_sid.strip()
        for lk in ("host_pid", "host_executable", "host_launch_token_sha256"):
            if auth_block.get(lk) is not None:
                gov_launch[lk] = auth_block.get(lk)

    # 2. Check caller-independent host authority store outside the project tree.
    host_key_sha256: str | None = None
    host_direct_key: str | None = None
    host_session: str | None = None
    host_launch: dict[str, Any] = {}
    for host_auth in _host_authority_records():
        if host_auth.get("active") is False:
            continue
        auth_root = host_auth.get("project_root")
        if isinstance(auth_root, str) and auth_root.strip() and _norm(auth_root) != root:
            continue
        vkey = host_auth.get("verification_key")
        ksha = host_auth.get("key_sha256")
        rec_sha: str | None = None
        rec_direct: str | None = None
        if isinstance(vkey, str) and vkey.strip():
            rec_direct = vkey
            rec_sha = hashlib.sha256(vkey.encode("utf-8")).hexdigest().lower()
            if isinstance(ksha, str) and HEX64_RE.fullmatch(ksha) and ksha.lower() != rec_sha:
                raise BoardError(
                    4,
                    "supervisor_authority_conflict: host authority verification_key and key_sha256 disagree",
                )
        elif isinstance(ksha, str) and HEX64_RE.fullmatch(ksha):
            rec_sha = ksha.lower()
        if rec_sha is not None:
            if host_key_sha256 is not None and host_key_sha256 != rec_sha:
                raise BoardError(
                    4,
                    "supervisor_authority_conflict: multiple host authority records disagree on key",
                )
            host_key_sha256 = rec_sha
            if rec_direct is not None:
                host_direct_key = rec_direct
        h_sid = host_auth.get("supervisor_session")
        if isinstance(h_sid, str) and h_sid.strip():
            if host_session is not None and host_session != h_sid.strip():
                raise BoardError(
                    4,
                    "supervisor_authority_conflict: multiple host authority records disagree on session",
                )
            host_session = h_sid.strip()
        for lk in ("host_pid", "host_executable", "host_launch_token_sha256"):
            if host_auth.get(lk) is not None and lk not in host_launch:
                host_launch[lk] = host_auth.get(lk)

    if gov_key_sha256 and host_key_sha256 and gov_key_sha256 != host_key_sha256:
        raise BoardError(
            4,
            "supervisor_authority_conflict: host authority key conflicts with governance key",
        )
    if gov_session and host_session and gov_session != host_session:
        raise BoardError(
            4,
            "supervisor_authority_conflict: host authority session conflicts with governance session",
        )

    expected_key_sha256 = gov_key_sha256 or host_key_sha256
    authority_session = gov_session or host_session
    if not expected_key_sha256:
        raise BoardError(
            4,
            "supervisor_credential_missing: no trusted host or governance authority key is configured",
        )

    verification_key = host_direct_key
    if verification_key is None:
        env_secret = os.environ.get("DSH_SUPERVISOR_PROOF_SECRET") or os.environ.get(
            "DSH_GOVERNANCE_SECRET"
        )
        if not isinstance(env_secret, str) or not env_secret.strip():
            raise BoardError(
                4,
                "supervisor_credential_missing: trusted supervisor signing key is not available",
            )
        actual_sha = hashlib.sha256(env_secret.encode("utf-8")).hexdigest().lower()
        if not hmac.compare_digest(actual_sha, expected_key_sha256):
            raise BoardError(
                4,
                "supervisor_credential_untrusted: verification key does not match authority digest",
            )
        verification_key = env_secret

    binding_path = os.path.join(root, SUPERVISOR_BINDING_PATH)
    if not os.path.isfile(binding_path):
        raise BoardError(
            4,
            "supervisor_binding_missing: no signed supervisor binding found for this project",
        )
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
    bind_root = data.get("project_root")
    if not isinstance(bind_root, str) or _norm(bind_root) != root:
        raise BoardError(4, "supervisor_binding_invalid: project_root mismatch")
    if data.get("expires_at") is not None:
        now_dt = _parse_iso(at)
        exp_dt = _parse_iso(data.get("expires_at"), "binding expires_at")
        if now_dt > exp_dt:
            raise BoardError(4, "supervisor_binding_expired: supervisor binding has expired")
    sid = data.get("supervisor_session")
    if not isinstance(sid, str) or not sid.strip():
        raise BoardError(4, "supervisor_binding_invalid: missing supervisor_session")
    bound_session = sid.strip()
    if authority_session is not None and bound_session != authority_session:
        raise BoardError(
            4,
            "supervisor_binding_mismatch: binding session does not match authority session",
        )
    _verify_proof_signature(data, verification_key)

    board_sid = board.get("supervisor_session")
    if isinstance(board_sid, str) and board_sid.strip() and board_sid.strip() != bound_session:
        raise BoardError(
            4, "supervisor_binding_mismatch: board supervisor does not match authority binding"
        )

    launch_meta: dict[str, Any] = {}
    for lk in ("host_pid", "host_executable", "host_launch_token_sha256"):
        vals = [
            src[lk]
            for src in (gov_launch, host_launch, data)
            if src.get(lk) is not None
        ]
        if vals:
            if len({str(v) for v in vals}) > 1:
                raise BoardError(
                    4, f"supervisor_authority_conflict: conflicting {lk} across trust sources"
                )
            launch_meta[lk] = vals[0]
    return bound_session, verification_key, launch_meta


def _inspect_parent_host_process(launch_meta: dict[str, Any]) -> tuple[int, str]:
    ppid = os.getppid()
    if ppid <= 0:
        raise BoardError(4, "supervisor_proof_unauthenticated: invalid parent host PID")

    exe_path = ""
    if os.name == "nt":
        import ctypes.wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, ppid)
        if not hproc:
            raise BoardError(
                4,
                "supervisor_proof_unauthenticated: cannot open parent host process",
            )
        try:
            exit_code = ctypes.wintypes.DWORD(0)
            if not kernel32.GetExitCodeProcess(hproc, ctypes.byref(exit_code)) or exit_code.value != STILL_ACTIVE:
                raise BoardError(
                    4,
                    "supervisor_proof_unauthenticated: parent host process is not active",
                )
            size = ctypes.wintypes.DWORD(32768)
            buf = ctypes.create_unicode_buffer(size.value)
            if not kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
                raise BoardError(
                    4,
                    "supervisor_proof_unauthenticated: cannot resolve parent host executable",
                )
            exe_path = buf.value
        finally:
            kernel32.CloseHandle(hproc)
    else:
        try:
            os.kill(ppid, 0)
        except OSError as exc:
            raise BoardError(
                4,
                f"supervisor_proof_unauthenticated: parent host process is not active: {exc}",
            ) from exc
        proc_exe = f"/proc/{ppid}/exe"
        if os.path.exists(proc_exe):
            try:
                exe_path = os.path.realpath(proc_exe)
            except OSError:
                exe_path = ""

    has_pid = launch_meta.get("host_pid") is not None
    has_exe = isinstance(launch_meta.get("host_executable"), str) and bool(
        launch_meta["host_executable"].strip()
    )
    has_tok = isinstance(launch_meta.get("host_launch_token_sha256"), str) and bool(
        HEX64_RE.fullmatch(launch_meta["host_launch_token_sha256"])
    )
    if not ((has_pid and has_exe) or has_tok):
        raise BoardError(
            4,
            "supervisor_proof_unauthenticated: authority lacks pinned host launch identity",
        )

    pinned_pid = launch_meta.get("host_pid")
    if pinned_pid is not None:
        try:
            if int(pinned_pid) != ppid:
                raise BoardError(
                    4,
                    "supervisor_proof_unauthenticated: parent PID does not match authorized host_pid",
                )
        except (TypeError, ValueError) as exc:
            raise BoardError(4, f"supervisor_authority_invalid: invalid host_pid: {exc}") from exc

    pinned_exe = launch_meta.get("host_executable")
    if isinstance(pinned_exe, str) and pinned_exe.strip():
        expected_exe = pinned_exe.strip()
        if not exe_path:
            raise BoardError(4, "supervisor_proof_unauthenticated: parent executable unavailable")
        if os.path.isabs(expected_exe):
            if os.path.normcase(os.path.abspath(exe_path)) != os.path.normcase(os.path.abspath(expected_exe)):
                raise BoardError(
                    4,
                    "supervisor_proof_unauthenticated: parent executable does not match authorized host_executable",
                )
        elif os.path.basename(exe_path).lower() != expected_exe.lower():
            raise BoardError(
                4,
                "supervisor_proof_unauthenticated: parent executable basename does not match authorized host_executable",
            )
    elif exe_path and os.path.basename(exe_path).lower() in SHELL_EXECUTABLES and pinned_pid is None:
        raise BoardError(
            4,
            "supervisor_proof_unauthenticated: proof stream cannot originate from an unpinned interactive shell",
        )

    token_sha = launch_meta.get("host_launch_token_sha256")
    if isinstance(token_sha, str) and HEX64_RE.fullmatch(token_sha):
        launch_tok = os.environ.get("DSH_HOST_LAUNCH_TOKEN", "")
        if not launch_tok:
            raise BoardError(
                4,
                "supervisor_proof_unauthenticated: missing DSH_HOST_LAUNCH_TOKEN for authorized host launch",
            )
        actual_tok_sha = hashlib.sha256(launch_tok.encode("utf-8")).hexdigest().lower()
        if not hmac.compare_digest(actual_tok_sha, token_sha.lower()):
            raise BoardError(
                4,
                "supervisor_proof_unauthenticated: host launch token does not match authority digest",
            )

    return ppid, exe_path


def _authenticate_pipe_peer(handle: Any, launch_meta: dict[str, Any]) -> int:
    if os.name != "nt":
        raise BoardError(4, "supervisor_proof_pipe_unsupported: named pipe channel requires Windows")
    import ctypes.wintypes
    import msvcrt

    try:
        osfhandle = msvcrt.get_osfhandle(handle.fileno())
    except (OSError, ValueError) as exc:
        raise BoardError(4, f"supervisor_proof_pipe_unauthenticated: invalid pipe handle: {exc}") from exc

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    file_type = kernel32.GetFileType(ctypes.wintypes.HANDLE(osfhandle))
    if file_type != FILE_TYPE_PIPE:
        raise BoardError(
            4, "supervisor_proof_pipe_unauthenticated: target is not a Windows named pipe"
        )
    server_pid = ctypes.wintypes.ULONG(0)
    ok = kernel32.GetNamedPipeServerProcessId(
        ctypes.wintypes.HANDLE(osfhandle), ctypes.byref(server_pid)
    )
    if not ok or server_pid.value == 0:
        raise BoardError(
            4,
            "supervisor_proof_pipe_unauthenticated: cannot establish named pipe peer identity",
        )
    expected_pid, _exe = _inspect_parent_host_process(launch_meta)
    if server_pid.value != expected_pid:
        raise BoardError(
            4,
            "supervisor_proof_pipe_unauthenticated: named pipe server PID does not match authorized parent host",
        )
    return int(server_pid.value)


def _cancel_thread_io_nt(tid: int | None) -> None:
    if os.name != "nt" or not tid:
        return
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        THREAD_TERMINATE = 0x0001
        hthread = kernel32.OpenThread(THREAD_TERMINATE, False, tid)
        if hthread:
            try:
                kernel32.CancelSynchronousIo(hthread)
            finally:
                kernel32.CloseHandle(hthread)
    except Exception:
        pass


def _read_fd_with_deadline(
    fd: int, max_bytes: int, timeout_s: float, close_cb: Callable[[], None]
) -> bytes:
    done = threading.Event()
    result: dict[str, Any] = {"data": b"", "error": None, "tid": None}

    def _worker() -> None:
        if os.name == "nt":
            try:
                result["tid"] = ctypes.WinDLL("kernel32", use_last_error=False).GetCurrentThreadId()
            except Exception:
                result["tid"] = None
        chunks: list[bytes] = []
        total = 0
        try:
            while total <= max_bytes:
                chunk = os.read(fd, min(4096, max_bytes + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            result["data"] = b"".join(chunks)
        except OSError as exc:
            result["error"] = exc
        finally:
            done.set()

    worker = threading.Thread(target=_worker, daemon=True)
    worker.start()
    if not done.wait(timeout_s):
        _cancel_thread_io_nt(result.get("tid"))
        try:
            close_cb()
        except Exception:
            pass
        worker.join(timeout=0.2)
        raise BoardError(4, "supervisor_proof_timeout: proof channel read exceeded deadline")
    if result["error"] is not None:
        raise result["error"]
    return bytes(result["data"])


def _open_pipe_with_deadline(pipe_name: str, timeout_s: float) -> Any:
    done = threading.Event()
    result: dict[str, Any] = {"handle": None, "error": None, "tid": None, "timed_out": False}

    def _worker() -> None:
        if os.name == "nt":
            try:
                result["tid"] = ctypes.WinDLL("kernel32", use_last_error=False).GetCurrentThreadId()
            except Exception:
                result["tid"] = None
        try:
            handle = open(pipe_name, "rb", buffering=0)
            if result["timed_out"]:
                try:
                    handle.close()
                except OSError:
                    pass
                return
            result["handle"] = handle
        except OSError as exc:
            result["error"] = exc
        finally:
            done.set()

    worker = threading.Thread(target=_worker, daemon=True)
    worker.start()
    if not done.wait(timeout_s):
        result["timed_out"] = True
        _cancel_thread_io_nt(result.get("tid"))
        worker.join(timeout=0.2)
        raise BoardError(4, "supervisor_proof_timeout: named pipe open exceeded deadline")
    if result["error"] is not None:
        raise result["error"]
    return result["handle"]


def _read_proof_from_channel(
    use_stdin: bool, pipe_name: str | None, launch_meta: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any], str]:
    channel_info: dict[str, Any] = {
        "mode": "stdin" if use_stdin else "pipe",
        "is_anonymous_stream": False,
        "peer_authenticated": False,
        "closed": False,
        "peer_pid": None,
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
            if stat.S_ISREG(st.st_mode):
                raise BoardError(
                    4,
                    "supervisor_proof_invalid: regular-file-backed stdin is rejected",
                )
            if not stat.S_ISFIFO(st.st_mode):
                raise BoardError(
                    4,
                    "supervisor_proof_unauthenticated: stdin proof must arrive over an anonymous pipe/FIFO",
                )
            if os.name == "nt":
                import ctypes.wintypes
                import msvcrt

                osfhandle = msvcrt.get_osfhandle(fd)
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                if kernel32.GetFileType(ctypes.wintypes.HANDLE(osfhandle)) != FILE_TYPE_PIPE:
                    raise BoardError(
                        4,
                        "supervisor_proof_unauthenticated: stdin handle is not a Windows pipe",
                    )
            peer_pid, _exe = _inspect_parent_host_process(launch_meta)
            channel_info["is_anonymous_stream"] = True
            channel_info["peer_pid"] = peer_pid
            channel_info["peer_authenticated"] = True
            try:
                raw_bytes = _read_fd_with_deadline(
                    fd,
                    PROOF_MAX_BYTES,
                    PROOF_CHANNEL_TIMEOUT_SECONDS,
                    sys.stdin.close,
                )
            finally:
                try:
                    sys.stdin.close()
                except Exception:
                    pass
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
        handle = None
        try:
            started_mono = datetime.now().timestamp()
            handle = _open_pipe_with_deadline(pipe_name, PROOF_CHANNEL_TIMEOUT_SECONDS)
            peer_pid = _authenticate_pipe_peer(handle, launch_meta)
            channel_info["peer_authenticated"] = True
            channel_info["peer_pid"] = peer_pid
            elapsed = max(0.0, datetime.now().timestamp() - started_mono)
            remaining = max(0.5, PROOF_CHANNEL_TIMEOUT_SECONDS - elapsed)
            raw_bytes = _read_fd_with_deadline(
                handle.fileno(),
                PROOF_MAX_BYTES,
                remaining,
                handle.close,
            )
        except BoardError:
            raise
        except OSError as exc:
            raise BoardError(4, f"supervisor_proof_pipe_error: {exc}") from exc
        finally:
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass
            channel_info["closed"] = True
    else:
        raise BoardError(2, "must specify --supervisor-proof-stdin or --supervisor-proof-pipe")

    intake_at = _now()
    if len(raw_bytes) > PROOF_MAX_BYTES:
        raise BoardError(4, "supervisor_proof_invalid: proof payload exceeds 64 KiB limit")
    if not raw_bytes or not raw_bytes.strip():
        raise BoardError(4, "supervisor_proof_invalid: empty proof payload")
    try:
        payload = json.loads(raw_bytes.decode("utf-8-sig"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise BoardError(4, f"supervisor_proof_invalid: malformed JSON proof: {exc}") from exc
    if not isinstance(payload, dict):
        raise BoardError(4, "supervisor_proof_invalid: proof must be a JSON object")

    proof_host_pid = payload.get("host_pid")
    if proof_host_pid is None or proof_host_pid != channel_info["peer_pid"]:
        raise BoardError(
            4,
            "supervisor_proof_unauthenticated: signed proof host_pid does not match authenticated parent host",
        )
    return payload, channel_info, intake_at


def _nonce_file_path(root: str, nonce: Any) -> str:
    if not isinstance(nonce, str) or not nonce.strip() or not SAFE_TOKEN_RE.fullmatch(nonce) or ".." in nonce:
        raise BoardError(4, "supervisor_proof_invalid: invalid nonce")
    nonce_dir = os.path.join(root, NONCES_DIR)
    os.makedirs(nonce_dir, exist_ok=True)
    nonce_path = os.path.join(nonce_dir, f"{nonce}.used")
    if not _within(nonce_path, root):
        raise BoardError(4, "supervisor_proof_invalid: nonce path escapes project")
    return nonce_path


def _consume_nonce(
    root: str,
    nonce: Any,
    *,
    op: str,
    task_id: str,
    node_id: str,
    request_id: str,
    at: str,
    attempt: int | None = None,
    pending_revision: int | None = None,
    state: str = "committed",
    allow_in_progress_recovery: bool = False,
) -> tuple[str, bool]:
    nonce_path = _nonce_file_path(root, nonce)
    record = {
        "nonce": nonce,
        "op": op,
        "task_id": task_id,
        "node_id": node_id,
        "attempt": attempt,
        "request_id": request_id,
        "pending_revision": pending_revision,
        "state": state,
        "consumed_at": at,
    }
    try:
        fd = os.open(nonce_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        if allow_in_progress_recovery:
            try:
                existing = _read_json(nonce_path, "nonce record")
            except BoardError:
                existing = None
            if (
                isinstance(existing, dict)
                and existing.get("state") == "in_progress"
                and existing.get("op") == op
                and existing.get("task_id") == task_id
                and existing.get("node_id") == node_id
                and existing.get("attempt") == attempt
                and existing.get("request_id") == request_id
                and existing.get("pending_revision") == pending_revision
            ):
                return nonce_path, True
        raise BoardError(4, "nonce_replayed: proof nonce has already been consumed") from None
    except OSError as exc:
        raise BoardError(1, f"cannot record nonce consumption: {exc}") from exc
    try:
        os.write(fd, _canonical_bytes(record))
    finally:
        os.close(fd)
    return nonce_path, False


def _finalize_nonce(nonce_path: str) -> None:
    try:
        record = _read_json(nonce_path, "nonce record")
        if isinstance(record, dict):
            record["state"] = "committed"
            _write_gate_confirm(nonce_path, record)
    except (BoardError, OSError):
        pass


def _rollback_nonce(nonce_path: str | None) -> None:
    if nonce_path and os.path.exists(nonce_path):
        try:
            os.unlink(nonce_path)
        except OSError:
            pass


def _gate_confirm_journal_path(root: str, task_id: str, node_id: str, attempt: int) -> str:
    safe_node = re.sub(r"[^A-Za-z0-9._-]+", "_", node_id)
    path = os.path.join(
        root, DELIVERY_CONFIRM_DIR, f"{task_id}__{safe_node}__a{attempt}.journal.json"
    )
    if not _within(path, root):
        raise BoardError(4, "gate confirm journal path escapes project")
    return path


def _gate_transition_journal_path(root: str, op: str, task_id: str, node_id: str, attempt: int) -> str:
    safe_node = re.sub(r"[^A-Za-z0-9._-]+", "_", node_id)
    suffix = "release" if op == "delivery-check-release" else "abort"
    path = os.path.join(
        root, DELIVERY_CONFIRM_DIR, f"{task_id}__{safe_node}__a{attempt}.{suffix}.journal.json"
    )
    if not _within(path, root):
        raise BoardError(4, f"gate {suffix} journal path escapes project")
    return path


def _sign_record(data: dict[str, Any], secret: str) -> dict[str, Any]:
    body = {k: v for k, v in data.items() if k != "signature"}
    sig = hmac.new(
        secret.encode("utf-8"), _compact_canonical_bytes(body), hashlib.sha256
    ).hexdigest()
    out = dict(body)
    out["signature"] = sig
    return out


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


def _validate_evidence_applicability(
    root: str,
    ev_abs: str,
    *,
    artifact_abs: str,
    artifact_sha256: str,
    commit: str,
    node: dict[str, Any],
    task_id: str | None = None,
) -> None:
    """Verify evidence is a recognized JSON record with a successful outcome, log digest, and bindings."""

    node_id = str(node.get("id") or "")
    if not ev_abs.lower().endswith(".json"):
        raise BoardError(
            4,
            "evidence_unrecognized: evidence must be a recognized JSON evidence record",
        )

    ev = _read_json(ev_abs, "evidence file")
    if not isinstance(ev, dict):
        raise BoardError(4, "evidence_invalid: JSON evidence must be an object")

    is_test_evidence = (
        _within(ev_abs, os.path.join(root, "_work", "evidence"))
        or ev.get("protocol_version") == 2
        or ev.get("evidence_type") == "test"
        or any(k in ev for k in ("tests_passed", "tests_failed", "command", "argv"))
    )
    is_call_evidence = _within(ev_abs, os.path.join(root, "_work", "calls")) or (
        isinstance(ev.get("request_id"), str)
        and isinstance(ev.get("role"), str)
        and "status" in ev
    )
    is_validator_evidence = any(
        isinstance(ev.get(k), str) and ev.get(k).strip()
        for k in ("validator", "evidence_type", "check")
    )
    if not (is_test_evidence or is_call_evidence or is_validator_evidence):
        raise BoardError(
            4,
            "evidence_unrecognized: evidence JSON is not a recognized test, call, or validator receipt",
        )

    # Outcome must be successful.
    if ev.get("timed_out") is True:
        raise BoardError(4, "evidence_failed: evidence timed out")
    tests_failed = ev.get("tests_failed")
    if tests_failed is not None and tests_failed != 0:
        raise BoardError(4, f"evidence_failed: evidence reports tests_failed={tests_failed}")
    if ev.get("ok") is False:
        raise BoardError(4, "evidence_failed: evidence reports ok=false")
    status_val = ev.get("status")
    if isinstance(status_val, str) and status_val.strip().lower() in EVIDENCE_FAIL_STATUSES:
        raise BoardError(4, f"evidence_failed: evidence status is {status_val}")
    verdict_val = ev.get("verdict")
    if isinstance(verdict_val, str) and verdict_val.strip().lower() in EVIDENCE_FAIL_STATUSES:
        raise BoardError(4, f"evidence_failed: evidence verdict is {verdict_val}")
    for rc_key in ("exit_code", "returncode"):
        if rc_key in ev and ev[rc_key] is not None and ev[rc_key] != 0:
            raise BoardError(4, f"evidence_failed: evidence {rc_key} is {ev[rc_key]}")

    has_positive_outcome = (
        ev.get("ok") is True
        or (isinstance(status_val, str) and status_val.strip().lower() in EVIDENCE_PASS_STATUSES)
        or (isinstance(verdict_val, str) and verdict_val.strip().lower() in EVIDENCE_PASS_STATUSES)
        or ev.get("exit_code") == 0
        or ev.get("returncode") == 0
    )
    if not has_positive_outcome:
        raise BoardError(
            4,
            "evidence_unverified: JSON evidence lacks a successful validation outcome",
        )

    # Verify log digest for test evidence or whenever log_path/log_sha256/protocol_version==2 is present.
    log_text = ""
    log_path_val = ev.get("log_path")
    log_sha_val = ev.get("log_sha256")
    if is_test_evidence or ev.get("protocol_version") == 2 or log_path_val is not None or log_sha_val is not None:
        if not isinstance(log_path_val, str) or not log_path_val.strip():
            raise BoardError(4, "evidence_invalid: evidence missing log_path")
        if not isinstance(log_sha_val, str) or not HEX64_RE.fullmatch(log_sha_val):
            raise BoardError(4, "evidence_invalid: evidence missing valid log_sha256")
        log_abs = _input_path(root, log_path_val)
        if not os.path.isfile(log_abs):
            raise BoardError(4, f"evidence_log_missing: {log_path_val}")
        if _sha256_file(log_abs).lower() != log_sha_val.lower():
            raise BoardError(4, "evidence_log_sha256_mismatch: evidence log digest mismatch")
        try:
            with open(log_abs, "r", encoding="utf-8-sig") as handle:
                log_text = handle.read()
        except (OSError, UnicodeError) as exc:
            raise BoardError(4, f"evidence_log_unreadable: {exc}") from exc

    # Applicability: require explicit bindings to artifact digest, commit, and work package.
    has_artifact_digest_binding = False
    for art_key in ("artifact", "produce_artifact", "target_artifact", "file"):
        if ev.get(art_key):
            if _input_path(root, str(ev[art_key])) != artifact_abs:
                raise BoardError(4, f"evidence_mismatch: {art_key} does not match artifact")
    for hash_key in ("artifact_sha256", "artifact_hash", "produce_artifact_hash"):
        if ev.get(hash_key):
            if str(ev[hash_key]).lower() != artifact_sha256.lower():
                raise BoardError(4, f"evidence_mismatch: {hash_key} does not match artifact")
            has_artifact_digest_binding = True

    artifacts_list = ev.get("artifacts")
    if isinstance(artifacts_list, list):
        for entry in artifacts_list:
            if not isinstance(entry, dict) or not entry.get("path"):
                continue
            if _input_path(root, str(entry["path"])) == artifact_abs:
                if entry.get("exists") is not True:
                    raise BoardError(4, "evidence_mismatch: recorded artifact exists=false")
                entry_sha = str(entry.get("sha256") or "").lower()
                if not HEX64_RE.fullmatch(entry_sha) or entry_sha != artifact_sha256.lower():
                    raise BoardError(4, "evidence_mismatch: recorded artifact sha256 mismatch")
                has_artifact_digest_binding = True

    if not has_artifact_digest_binding:
        raise BoardError(
            4,
            "evidence_not_applicable: JSON evidence lacks artifact_sha256 binding for current artifact",
        )

    if ev.get("git_head_changed") is True:
        raise BoardError(
            4,
            "evidence_mismatch: git_head_changed=true indicates workspace commit changed during test",
        )

    has_commit_binding = False
    for commit_key in ("commit", "head_commit", "git_commit", "git_head"):
        val = ev.get(commit_key)
        if isinstance(val, str) and val.strip():
            if val.strip() != commit:
                raise BoardError(4, f"evidence_mismatch: {commit_key} does not match commit")
            has_commit_binding = True
    after_val = ev.get("git_head_after")
    if isinstance(after_val, str) and after_val.strip() and after_val.strip() != commit:
        raise BoardError(4, "evidence_mismatch: git_head_after does not match commit")

    if is_test_evidence:
        start_head = ev.get("git_head")
        if not isinstance(start_head, str) or not start_head.strip():
            raise BoardError(
                4,
                "evidence_not_applicable: test evidence lacks execution-start git_head binding",
            )
        if start_head.strip() != commit:
            raise BoardError(4, "evidence_mismatch: git_head does not match commit")
    elif not has_commit_binding:
        raise BoardError(
            4,
            "evidence_not_applicable: JSON evidence lacks commit/git_head binding",
        )

    if task_id is not None:
        ev_task = ev.get("task_id") or ev.get("board_task")
        if isinstance(ev_task, str) and ev_task.strip() and ev_task.strip() != task_id:
            raise BoardError(4, f"evidence_mismatch: task_id does not match {task_id}")

    ev_attempt = ev.get("attempt") if ev.get("attempt") is not None else ev.get("board_attempt")
    if ev_attempt is not None and ev_attempt != node.get("attempt"):
        raise BoardError(4, "evidence_mismatch: attempt does not match node attempt")

    has_wp_binding = False
    for wp_key in ("work_package", "node_id"):
        if ev.get(wp_key):
            if str(ev[wp_key]).strip() != node_id:
                raise BoardError(4, f"evidence_mismatch: {wp_key} does not match node {node_id}")
            has_wp_binding = True
    if not has_wp_binding and node_id:
        wp_pattern = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(node_id)}(?![A-Za-z0-9_-])")
        searchable = " ".join(
            str(x)
            for x in (ev.get("id") or "", ev.get("command") or "", log_text)
            if x
        )
        if wp_pattern.search(searchable):
            has_wp_binding = True
    if not has_wp_binding:
        raise BoardError(
            4,
            f"evidence_not_applicable: JSON evidence lacks work package binding for {node_id}",
        )


def _verify_production_provenance(
    root: str,
    node: dict[str, Any],
    *,
    task_id: str | None = None,
    artifact_abs: str,
    artifact_sha256: str,
    commit: str,
) -> dict[str, Any]:
    """Verify node result is backed by an ok Gemini production call receipt for this node/attempt/artifact/commit/WP."""

    res = node.get("result")
    if not isinstance(res, dict):
        raise BoardError(4, "delivery_check_result_missing: node result is missing")
    if res.get("artifact") and _input_path(root, res["artifact"]) != artifact_abs:
        raise BoardError(4, "delivery_check artifact does not match node result artifact")
    if res.get("commit") and res["commit"] != commit:
        raise BoardError(4, "delivery_check commit does not match node result commit")

    prod_req = res.get("produce_request_id") or res.get("request_id") or res.get("child_session")
    if not isinstance(prod_req, str) or not prod_req.strip() or not TASK_RE.fullmatch(prod_req.strip()):
        raise BoardError(
            4,
            "delivery_check_produce_call_missing: node result lacks valid produce_request_id",
        )
    prod_req = prod_req.strip()
    prod_call_path = os.path.join(root, "_work", "calls", f"{prod_req}.json")
    if not _within(prod_call_path, root) or not os.path.isfile(prod_call_path):
        raise BoardError(
            4,
            f"delivery_check_produce_call_missing: production call receipt not found for {prod_req}",
        )
    prod_call = _read_json(prod_call_path, "production call record")
    if not isinstance(prod_call, dict) or prod_call.get("status") != "ok":
        raise BoardError(4, "delivery_check_produce_call_invalid: production call is not ok")
    if prod_call.get("request_id") != prod_req:
        raise BoardError(4, "delivery_check_produce_call_invalid: production call request_id mismatch")
    if prod_call.get("role") != "produce":
        raise BoardError(4, "delivery_check_produce_call_invalid: production call role must be produce")
    owner = prod_call.get("task_owner")
    if owner is not None and owner != "gemini":
        raise BoardError(4, "delivery_check_produce_call_unauthorized: owner must be gemini")
    if owner is None and role_policy.normalize_owner(
        {"lane": str(prod_call.get("lane") or ""), "model": str(prod_call.get("model") or "")}
    ) != "gemini":
        raise BoardError(4, "delivery_check_produce_call_unauthorized: production call not owned by gemini")

    node_id = str(node.get("id") or "")
    node_attempt = node.get("attempt")
    if not isinstance(node_attempt, int) or isinstance(node_attempt, bool) or node_attempt < 1:
        raise BoardError(4, "delivery_check_produce_call_mismatch: node attempt must be a positive integer")
    call_wp = prod_call.get("work_package") or prod_call.get("board_node")
    if not isinstance(call_wp, str) or call_wp.strip() != node_id:
        raise BoardError(4, "delivery_check_produce_call_mismatch: production call work_package mismatch")

    if prod_call.get("board_verified") is not True:
        raise BoardError(4, "delivery_check_produce_call_unverified: production call board_verified must be true")
    if prod_call.get("verified_attempt") != node_attempt:
        raise BoardError(
            4,
            "delivery_check_produce_call_mismatch: production call verified_attempt does not match node attempt",
        )
    if prod_call.get("attempt") != node_attempt:
        raise BoardError(
            4,
            "delivery_check_produce_call_mismatch: production call attempt does not match node attempt",
        )
    if prod_call.get("board_attempt") is not None and prod_call.get("board_attempt") != node_attempt:
        raise BoardError(
            4,
            "delivery_check_produce_call_mismatch: production call board_attempt does not match node attempt",
        )

    call_art = prod_call.get("produce_artifact") or prod_call.get("artifact")
    if not isinstance(call_art, str) or not call_art.strip():
        raise BoardError(4, "delivery_check_produce_call_unverified: production call lacks artifact")
    if _input_path(root, call_art) != artifact_abs:
        raise BoardError(4, "delivery_check artifact does not match production call")

    call_hash = prod_call.get("produce_artifact_hash") or prod_call.get("artifact_sha256")
    if not isinstance(call_hash, str) or not HEX64_RE.fullmatch(call_hash.strip()):
        raise BoardError(4, "delivery_check_produce_call_unverified: production call lacks artifact_sha256")
    if call_hash.strip().lower() != artifact_sha256.lower():
        raise BoardError(4, "delivery_check artifact_sha256 != production call hash")

    auth_block = prod_call.get("authority") if isinstance(prod_call.get("authority"), dict) else {}
    call_commit = prod_call.get("commit") or auth_block.get("head_after")
    if not isinstance(call_commit, str) or not call_commit.strip():
        raise BoardError(4, "delivery_check_produce_call_unverified: production call lacks commit")
    if call_commit.strip() != commit:
        raise BoardError(4, "delivery_check commit != production call commit")

    if task_id is not None:
        call_task = prod_call.get("task_id") or prod_call.get("board_task")
        if call_task is not None and str(call_task).strip() != task_id:
            raise BoardError(
                4,
                "delivery_check_produce_call_mismatch: production call task_id does not match board task",
            )

    binding_ref = prod_call.get("runner_binding_path")
    binding_sha = prod_call.get("runner_binding_sha256")
    if not isinstance(binding_ref, str) or not binding_ref.strip():
        raise BoardError(4, "delivery_check_produce_call_invalid: missing runner_binding_path")
    if not isinstance(binding_sha, str) or not HEX64_RE.fullmatch(binding_sha):
        raise BoardError(4, "delivery_check_produce_call_invalid: invalid runner_binding_sha256")
    binding_abs = _input_path(root, binding_ref)
    canonical_binding_abs = _norm(os.path.join(root, "_work", "calls", f"{prod_req}.binding.json"))
    if binding_abs != canonical_binding_abs or not os.path.isfile(binding_abs):
        raise BoardError(4, "delivery_check_produce_call_invalid: canonical runner binding file missing")
    binding = _read_json(binding_abs, "production runner binding")
    if not isinstance(binding, dict):
        raise BoardError(4, "delivery_check_produce_call_invalid: runner binding must be object")
    binding_body = {k: v for k, v in binding.items() if k != "binding_sha256"}
    computed_sha = hashlib.sha256(_compact_canonical_bytes(binding_body)).hexdigest().lower()
    if str(binding.get("binding_sha256") or "").lower() != computed_sha or binding_sha.lower() != computed_sha:
        raise BoardError(4, "delivery_check_produce_call_invalid: runner binding digest mismatch")
    if binding.get("kind") != "produce":
        raise BoardError(4, "delivery_check_produce_call_invalid: runner binding kind must be produce")
    if binding.get("request_id") != prod_req:
        raise BoardError(4, "delivery_check_produce_call_mismatch: runner binding request_id mismatch")
    binding_node = binding.get("work_package") or binding.get("board_node")
    if not isinstance(binding_node, str) or binding_node.strip() != node_id:
        raise BoardError(4, "delivery_check_produce_call_mismatch: runner binding node mismatch")
    if task_id is not None:
        binding_task = binding.get("task_id") or binding.get("board_task")
        if not isinstance(binding_task, str) or binding_task.strip() != task_id:
            raise BoardError(4, "delivery_check_produce_call_mismatch: runner binding task_id mismatch")
    if binding.get("board_verified") is not True:
        raise BoardError(4, "delivery_check_produce_call_unverified: runner binding board_verified must be true")
    if binding.get("verified_attempt") != node_attempt:
        raise BoardError(4, "delivery_check_produce_call_mismatch: runner binding verified_attempt mismatch")
    if binding.get("attempt") != node_attempt:
        raise BoardError(4, "delivery_check_produce_call_mismatch: runner binding attempt mismatch")
    if binding.get("board_attempt") is not None and binding.get("board_attempt") != node_attempt:
        raise BoardError(4, "delivery_check_produce_call_mismatch: runner binding board_attempt mismatch")
    if binding.get("artifact") and _input_path(root, str(binding["artifact"])) != artifact_abs:
        raise BoardError(4, "delivery_check_produce_call_mismatch: runner binding artifact mismatch")
    if str(binding.get("artifact_sha256") or "").lower() != artifact_sha256.lower():
        raise BoardError(4, "delivery_check_produce_call_mismatch: runner binding artifact_sha256 mismatch")
    binding_commit = binding.get("commit") or binding.get("head_commit") or binding.get("git_commit")
    if not isinstance(binding_commit, str) or binding_commit.strip() != commit:
        raise BoardError(4, "delivery_check_produce_call_mismatch: runner binding commit mismatch")

    effective_task_id = task_id or str(prod_call.get("task_id") or prod_call.get("board_task") or "").strip()
    if not effective_task_id or not TASK_RE.fullmatch(effective_task_id) or effective_task_id in {".", ".."}:
        raise BoardError(4, "delivery_check_produce_call_invalid: missing or invalid task_id for dispatch intent")
    if not node_id or not TASK_RE.fullmatch(node_id) or node_id in {".", ".."}:
        raise BoardError(4, "delivery_check_produce_call_invalid: invalid node_id for dispatch intent")

    dispatch_meta = prod_call.get("dispatch_intent")
    if not isinstance(dispatch_meta, dict):
        raise BoardError(4, "delivery_check_produce_call_invalid: missing dispatch_intent metadata")
    intent_id = dispatch_meta.get("intent_id")
    intent_ref = dispatch_meta.get("intent_path")
    if not isinstance(intent_id, str) or not intent_id.strip():
        raise BoardError(4, "delivery_check_produce_call_invalid: missing dispatch_intent.intent_id")
    if not isinstance(intent_ref, str) or not intent_ref.strip():
        raise BoardError(4, "delivery_check_produce_call_invalid: missing dispatch_intent.intent_path")
    if any(part == ".." for part in intent_ref.replace("\\", "/").split("/")):
        raise BoardError(4, "delivery_check_produce_call_invalid: dispatch_intent.intent_path must not traverse")
    intent_abs = _input_path(root, intent_ref)
    canonical_intent_abs = _norm(
        os.path.join(root, "_work", "dispatch", effective_task_id, f"{node_id}.intent.json")
    )
    if (
        not _within(canonical_intent_abs, os.path.join(root, "_work", "dispatch"))
        or intent_abs != canonical_intent_abs
        or not os.path.isfile(intent_abs)
    ):
        raise BoardError(
            4,
            "delivery_check_produce_call_invalid: canonical dispatch intent file missing or invalid path",
        )
    intent = _read_json(intent_abs, "dispatch intent")
    if not isinstance(intent, dict):
        raise BoardError(4, "delivery_check_produce_call_invalid: dispatch intent must be object")
    if intent.get("owner") != "gemini":
        raise BoardError(4, "delivery_check_produce_call_unauthorized: dispatch intent owner must be gemini")
    if intent.get("task_id") != effective_task_id or intent.get("node_id") != node_id:
        raise BoardError(4, "delivery_check_produce_call_mismatch: dispatch intent task_id/node_id mismatch")
    if intent.get("attempt") != node_attempt or intent.get("verified_attempt") != node_attempt:
        raise BoardError(4, "delivery_check_produce_call_mismatch: dispatch intent attempt/verified_attempt mismatch")
    if intent.get("board_verified") is not True:
        raise BoardError(4, "delivery_check_produce_call_unverified: dispatch intent board_verified must be true")
    if intent.get("request_id") != prod_req or intent.get("intent_id") != intent_id.strip():
        raise BoardError(4, "delivery_check_produce_call_mismatch: dispatch intent request_id/intent_id mismatch")
    if intent.get("phase") != "recorded":
        raise BoardError(4, "delivery_check_produce_call_invalid: dispatch intent phase must be recorded")
    if (
        (dispatch_meta.get("task_id") is not None and dispatch_meta.get("task_id") != effective_task_id)
        or (dispatch_meta.get("node_id") is not None and dispatch_meta.get("node_id") != node_id)
        or (dispatch_meta.get("attempt") is not None and dispatch_meta.get("attempt") != node_attempt)
        or (dispatch_meta.get("verified_attempt") is not None and dispatch_meta.get("verified_attempt") != node_attempt)
        or (dispatch_meta.get("board_verified") is not None and dispatch_meta.get("board_verified") is not True)
    ):
        raise BoardError(4, "delivery_check_produce_call_mismatch: dispatch_intent metadata mismatch")

    rec_sha = intent.get("record_sha256")
    if rec_sha is not None:
        if not isinstance(rec_sha, str) or not HEX64_RE.fullmatch(rec_sha.strip()):
            raise BoardError(4, "delivery_check_produce_call_invalid: dispatch intent invalid record_sha256")
        if _sha256_file(prod_call_path).lower() != rec_sha.strip().lower():
            raise BoardError(4, "delivery_check_produce_call_invalid: dispatch intent record_sha256 mismatch")
    bind_sha = intent.get("binding_sha256")
    if bind_sha is not None:
        if not isinstance(bind_sha, str) or not HEX64_RE.fullmatch(bind_sha.strip()):
            raise BoardError(4, "delivery_check_produce_call_invalid: dispatch intent invalid binding_sha256")
        bind_sha_l = bind_sha.strip().lower()
        if bind_sha_l != computed_sha and bind_sha_l != _sha256_file(binding_abs).lower():
            raise BoardError(4, "delivery_check_produce_call_invalid: dispatch intent binding_sha256 mismatch")

    return prod_call


def _assert_proof_not_expired(proof: dict[str, Any], now_iso: str | None = None) -> str:
    check_iso = now_iso or _now()
    now_dt = _parse_iso(check_iso, "current time")
    issued_dt = _parse_iso(proof.get("issued_at"), "issued_at")
    expires_dt = _parse_iso(proof.get("expires_at"), "expires_at")
    if expires_dt <= issued_dt or (expires_dt - issued_dt) > timedelta(seconds=PROOF_MAX_TTL_SECONDS):
        raise BoardError(4, "supervisor_proof_invalid: proof TTL exceeds maximum 60s")
    if now_dt > expires_dt or issued_dt > now_dt + timedelta(seconds=5):
        raise BoardError(4, "supervisor_proof_expired: proof is expired or not yet valid")
    return check_iso


def _verify_supervisor_proof_envelope(
    proof: dict[str, Any],
    *,
    expected_op: str,
    bound_session: str,
    root: str,
    task_id: str,
    node: dict[str, Any],
    at: str | None = None,
    expected_revision: int | None = None,
    expected_request_id: str | None = None,
    cli_request_id: str | None = None,
) -> str:
    if proof.get("issuer") not in TRUSTED_PROOF_ISSUERS:
        raise BoardError(4, "supervisor_proof_untrusted: untrusted proof issuer")
    if proof.get("op") != expected_op:
        raise BoardError(4, "supervisor_proof_invalid: op mismatch")
    if proof.get("supervisor_session") != bound_session:
        raise BoardError(4, "supervisor_proof_invalid: supervisor_session mismatch")
    proof_root = proof.get("project_root")
    if not isinstance(proof_root, str) or _norm(proof_root) != root:
        raise BoardError(4, "supervisor_proof_invalid: project_root mismatch")
    if proof.get("task_id") != task_id or proof.get("node_id") != node["id"]:
        raise BoardError(4, "supervisor_proof_invalid: task_id or node_id mismatch")
    if proof.get("attempt") != node.get("attempt"):
        raise BoardError(4, "supervisor_proof_invalid: attempt missing or mismatch")
    if expected_revision is not None:
        rev_val = proof.get("expected_revision")
        if rev_val is None and expected_op == "delivery-check-confirm":
            rev_val = proof.get("pending_revision")
        if rev_val != expected_revision:
            raise BoardError(4, "supervisor_proof_invalid: expected_revision missing or mismatch")

    _assert_proof_not_expired(proof, now_iso=at or _now())

    request_id = proof.get("request_id")
    if not isinstance(request_id, str) or not request_id.strip():
        raise BoardError(4, "supervisor_proof_invalid: missing request_id")
    request_id = request_id.strip()
    if expected_request_id is not None and request_id != expected_request_id:
        raise BoardError(4, "supervisor_proof_invalid: request_id mismatch")
    if cli_request_id is not None and str(cli_request_id).strip() != request_id:
        raise BoardError(4, "supervisor_proof_invalid: --request-id does not match proof request_id")
    return request_id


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
        if any(dc.get(k) is not None for k in ("confirmed_at", "released_at", "aborted_at", "abort_reason")):
            raise BoardError(
                4, f"{label} pending_confirm must not have confirmed_at/released_at/aborted_at/abort_reason"
            )
    elif verdict == "pending_release":
        if not all_true:
            raise BoardError(4, f"{label} pending_release requires all checks true")
        if not isinstance(dc.get("confirmed_at"), str) or not dc["confirmed_at"].strip():
            raise BoardError(4, f"{label} pending_release requires confirmed_at")
        if any(dc.get(k) is not None for k in ("released_at", "aborted_at", "abort_reason")):
            raise BoardError(
                4, f"{label} pending_release must not have released_at/aborted_at/abort_reason"
            )
    elif verdict == "pass":
        if not all_true:
            raise BoardError(4, f"{label} pass requires all checks true")
        if any(dc.get(k) is not None for k in ("aborted_at", "abort_reason")):
            raise BoardError(4, f"{label} pass must not have aborted_at/abort_reason")
    elif verdict == "fail":
        if all_true:
            raise BoardError(4, f"{label} fail requires at least one check false")
        if any(dc.get(k) is not None for k in ("confirmed_at", "released_at", "aborted_at", "abort_reason")):
            raise BoardError(
                4, f"{label} fail must not have confirmed_at/released_at/aborted_at/abort_reason"
            )
    elif verdict == "aborted":
        if any(dc.get(k) is not None for k in ("confirmed_at", "released_at")):
            raise BoardError(4, f"{label} aborted must not have confirmed_at/released_at")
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

    cutoff = _parse_iso(V342_CUTOFF_ISO, "cutoff")
    task_id = board.get("task_id")
    producer_id = producer.get("id")
    review_id = review_node.get("id")
    attempt = producer.get("attempt")
    prod_res = producer.get("result") if isinstance(producer.get("result"), dict) else {}
    if not isinstance(prod_res.get("artifact"), str) or not prod_res["artifact"].strip():
        return False
    try:
        prod_artifact_abs = _input_path(root, prod_res["artifact"])
    except BoardError:
        return False
    if not os.path.isfile(prod_artifact_abs):
        return False
    live_art_sha = _sha256_file(prod_artifact_abs).lower()
    recorded_art_sha = prod_res.get("artifact_sha256") or prod_res.get("artifact_hash")
    if isinstance(recorded_art_sha, str) and recorded_art_sha.strip():
        if recorded_art_sha.strip().lower() != live_art_sha:
            return False

    calls_dir = os.path.join(root, "_work", "calls")
    if not os.path.isdir(calls_dir):
        return False

    req_id = review_obj.get("request_id")
    if isinstance(req_id, str) and req_id.strip():
        if not TASK_RE.fullmatch(req_id.strip()):
            return False
        candidate_files = [f"{req_id.strip()}.json"]
    else:
        try:
            candidate_files = [f for f in os.listdir(calls_dir) if f.endswith(".json")]
        except OSError:
            return False

    matched_call_id: str | None = None
    for fname in candidate_files:
        fpath = os.path.join(calls_dir, fname)
        if not os.path.isfile(fpath):
            continue
        try:
            with open(fpath, "r", encoding="utf-8-sig") as handle:
                call = json.load(handle)
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        if not isinstance(call, dict) or call.get("role") != "review":
            continue
        if call.get("status") not in {None, "ok"}:
            continue
        call_req_id = call.get("request_id")
        if not isinstance(call_req_id, str) or not call_req_id.strip():
            continue
        call_req_id = call_req_id.strip()
        if isinstance(req_id, str) and req_id.strip() and call_req_id != req_id.strip():
            continue
        is_gpt = call.get("task_owner") == "gpt" or role_policy.is_gpt_assignee(
            {"lane": str(call.get("lane") or ""), "model": str(call.get("model") or "")}
        )
        if not is_gpt:
            continue
        ts = call.get("started_at") or call.get("finished_at") or call.get("at")
        if not isinstance(ts, str) or not ts.strip():
            continue
        try:
            if _parse_iso(ts) >= cutoff:
                continue
        except BoardError:
            continue

        # Bind call / envelope to exact board, node, attempt, and live artifact digest.
        call_task = call.get("board_task")
        call_node = call.get("board_node")
        call_attempt = call.get("attempt")
        env_ref = call.get("envelope_path") or call.get("envelope") or call.get("envelope_file")
        call_env_sha = call.get("envelope_sha256")
        if (
            not isinstance(env_ref, str)
            or not env_ref.strip()
            or not isinstance(call_env_sha, str)
            or not HEX64_RE.fullmatch(call_env_sha.strip())
        ):
            continue
        try:
            env_abs = _input_path(root, env_ref)
            if not os.path.isfile(env_abs):
                continue
            if _sha256_file(env_abs).lower() != call_env_sha.strip().lower():
                continue
            env_dict = _load_envelope_dict(env_abs)
        except (BoardError, OSError, ValueError, json.JSONDecodeError):
            continue
        bound_task = env_dict.get("board_task") or call_task
        bound_node = env_dict.get("board_node") or call_node
        bound_attempt = env_dict.get("attempt") if env_dict.get("attempt") is not None else call_attempt
        if bound_task != task_id or bound_node != producer_id or bound_attempt != attempt:
            continue
        call_art = (
            env_dict.get("artifact")
            or env_dict.get("produce_artifact")
            or call.get("artifact")
            or call.get("produce_artifact")
        )
        if not isinstance(call_art, str) or not call_art.strip():
            continue
        try:
            if _input_path(root, call_art) != prod_artifact_abs:
                continue
        except BoardError:
            continue
        call_art_sha = (
            env_dict.get("artifact_sha256")
            or env_dict.get("artifact_hash")
            or call.get("artifact_sha256")
            or call.get("artifact_hash")
        )
        if not isinstance(call_art_sha, str) or call_art_sha.strip().lower() != live_art_sha:
            continue
        matched_call_id = call_req_id
        break

    if not matched_call_id:
        return False

    # Require an audit record specifically bound to this request, board, node, attempt, and artifact digest before cutoff.
    events_path = os.path.join(root, EVENTS_PATH)
    if not os.path.isfile(events_path):
        return False
    try:
        with open(events_path, "r", encoding="utf-8-sig") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    continue
                ev_ts = ev.get("at")
                if not isinstance(ev_ts, str):
                    continue
                try:
                    if _parse_iso(ev_ts) >= cutoff:
                        continue
                except BoardError:
                    continue
                if (
                    ev.get("task_id") == task_id
                    and ev.get("node_id") in {producer_id, review_id}
                    and ev.get("attempt") == attempt
                    and ev.get("request_id") == matched_call_id
                ):
                    ev_sha = ev.get("artifact_sha256")
                    if (
                        not isinstance(ev_sha, str)
                        or not HEX64_RE.fullmatch(ev_sha.strip())
                        or ev_sha.strip().lower() != live_art_sha
                    ):
                        continue
                    return True
    except OSError:
        return False
    return False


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
    if verdict == "pending_release":
        return False, "delivery_check_pending_release"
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
        task_id = board.get("task_id")
        node_id = producer.get("id")
        attempt = producer.get("attempt")
        if isinstance(task_id, str) and isinstance(node_id, str) and isinstance(attempt, int):
            if (
                os.path.exists(_gate_confirm_path(root, task_id, node_id, attempt))
                or os.path.exists(_gate_confirm_journal_path(root, task_id, node_id, attempt))
                or os.path.exists(
                    _gate_transition_journal_path(
                        root, "delivery-check-release", task_id, node_id, attempt
                    )
                )
                or os.path.exists(
                    _gate_transition_journal_path(
                        root, "delivery-check-abort", task_id, node_id, attempt
                    )
                )
            ):
                return False, "delivery_check_confirm_incomplete"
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


def _i7_ready(board: dict[str, Any], project: str | None = None) -> bool:
    nodes = board.get("nodes", [])
    if not nodes:
        return False
    reviews = [node for node in nodes if node.get("kind") == "review"]
    producers = [node for node in nodes if node.get("kind") in {"work", "integrate"}]
    if not reviews or not producers:
        return False
    for producer in producers:
        dc_ok, _ = _delivery_check_status(project, board, producer)
        if not dc_ok:
            return False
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


def _validate_invariants(board: dict[str, Any], project: str | None = None) -> None:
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
                    from_owner = entry.get("from_owner")
                    from_assignee = entry.get("from_assignee")
                    to_owner = entry.get("to_owner")
                    to_assignee = entry.get("to_assignee")
                    if from_owner is not None and from_owner != "gemini":
                        raise BoardError(
                            4, f"work/integrate node {node['id']} fallback_history source owner must be gemini"
                        )
                    if isinstance(from_assignee, dict) and (
                        from_assignee.get("lane") or from_assignee.get("model") or from_assignee.get("provider")
                    ):
                        if role_policy.normalize_owner(from_assignee) != "gemini":
                            raise BoardError(
                                4, f"work/integrate node {node['id']} fallback_history source must resolve to gemini"
                            )
                    if to_owner is not None and to_owner != "gemini":
                        raise BoardError(
                            4, f"work/integrate node {node['id']} fallback_history destination owner must be gemini"
                        )
                    if isinstance(to_assignee, dict) and (
                        to_assignee.get("lane") or to_assignee.get("model") or to_assignee.get("provider")
                    ):
                        if role_policy.normalize_owner(to_assignee) != "gemini":
                            raise BoardError(
                                4, f"work/integrate node {node['id']} fallback_history destination must resolve to gemini"
                            )
                    if (
                        to_owner in {"deepseek", "gpt"}
                        or role_policy.is_deepseek_assignee(to_assignee)
                        or role_policy.is_gpt_assignee(to_assignee)
                        or from_owner in {"deepseek", "gpt"}
                        or role_policy.is_deepseek_assignee(from_assignee)
                        or role_policy.is_gpt_assignee(from_assignee)
                    ):
                        raise BoardError(
                            4, f"work/integrate node {node['id']} fallback_history cannot involve DeepSeek or GPT"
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
            r_assignee = node.get("assignee")
            if isinstance(r_assignee, dict) and (
                r_assignee.get("lane") or r_assignee.get("model") or r_assignee.get("provider")
            ):
                if role_policy.normalize_owner(r_assignee) != "gpt":
                    raise BoardError(
                        4,
                        f"review node {node['id']} assignee must resolve to GPT",
                    )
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
        if reviewer.get("status") in {"running", "done"}:
            if isinstance(dc, dict):
                if dc.get("verdict") != "pass":
                    raise BoardError(
                        4,
                        f"review node {reviewer['id']} cannot be {reviewer['status']} while producer delivery_check is {dc.get('verdict')}",
                    )
                if (
                    dc.get("task_id") != board.get("task_id")
                    or dc.get("node_id") != producer.get("id")
                    or dc.get("attempt") != producer.get("attempt")
                    or not all((dc.get("checks") or {}).get(k) is True for k in DELIVERY_CHECK_KEYS)
                ):
                    raise BoardError(
                        4,
                        f"delivery_check_invalid: review node {reviewer['id']} requires valid delivery_check pass",
                    )
            elif project is not None:
                if not _legacy_exempt_valid(project, board, producer, reviewer):
                    raise BoardError(
                        4,
                        f"delivery_check_required: review node {reviewer['id']} cannot be {reviewer['status']} without delivery_check pass or verified legacy exemption",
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
        dc = node.get("delivery_check")
        if isinstance(dc, dict):
            if (
                dc.get("verdict") != "pass"
                or dc.get("task_id") != board.get("task_id")
                or dc.get("node_id") != node.get("id")
                or dc.get("attempt") != node.get("attempt")
                or not all((dc.get("checks") or {}).get(k) is True for k in DELIVERY_CHECK_KEYS)
            ):
                raise BoardError(
                    4,
                    f"delivery_check_invalid: producer {node['id']} is done with invalid delivery_check",
                )
        elif project is not None:
            dc_ok, blocked_reason = _delivery_check_status(project, board, node)
            if not dc_ok:
                raise BoardError(
                    4,
                    f"{blocked_reason}: producer {node['id']} is done without valid delivery_check or legacy exemption",
                )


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
        and _i7_ready(board, project=project)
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
    _validate_invariants(board, project=project)


def _load_authorized_closed_ids(
    root: str,
    *,
    board: dict[str, Any],
    call: dict[str, Any],
    request_id: str,
    task_id: str,
    producer_id: str,
    review_id: str,
    attempt: int,
    result_sha256: str,
    at: str,
) -> set[str]:
    closure_obj: dict[str, Any] | None = None
    inline_rec = call.get("closure_record")
    if isinstance(inline_rec, dict):
        closure_obj = inline_rec
    else:
        closure_ref = call.get("closure_path") or call.get("closure_file")
        if isinstance(closure_ref, str) and closure_ref.strip():
            abs_path = _input_path(root, closure_ref)
            gates_dir = _norm(os.path.join(root, GATES_DIR))
            calls_dir = _norm(os.path.join(root, "_work", "calls"))
            if not (_within(abs_path, gates_dir) or _within(abs_path, calls_dir)):
                raise BoardError(
                    4, "untrusted_closure_file: closure record must reside under _work/gates or _work/calls"
                )
            if not os.path.isfile(abs_path):
                raise BoardError(4, f"closure_record_missing: {closure_ref}")
            expected_sha = call.get("closure_sha256")
            if isinstance(expected_sha, str) and expected_sha.strip():
                if not HEX64_RE.fullmatch(expected_sha.strip()):
                    raise BoardError(4, "closure_record_invalid: invalid closure_sha256 on call record")
                if _sha256_file(abs_path).lower() != expected_sha.strip().lower():
                    raise BoardError(4, "closure_sha256_mismatch: closure file digest != call record")
            data = _read_json(abs_path, "authorized closure record")
            if not isinstance(data, dict):
                raise BoardError(4, "closure_record_invalid: closure record must be a JSON object")
            closure_obj = data

    if closure_obj is None:
        return set()

    issuer = closure_obj.get("issuer")
    if not isinstance(issuer, str) or issuer not in TRUSTED_PROOF_ISSUERS:
        raise BoardError(4, "closure_record_untrusted: untrusted closure record issuer")
    _bound_session, secret, _launch_meta = _resolve_supervisor_authority(root, board, at)
    _verify_proof_signature(closure_obj, secret)

    if closure_obj.get("request_id") != request_id:
        raise BoardError(4, "closure_record_mismatch: request_id mismatch")
    if closure_obj.get("task_id") != task_id:
        raise BoardError(4, "closure_record_mismatch: task_id mismatch")
    if closure_obj.get("node_id") not in {producer_id, review_id}:
        raise BoardError(4, "closure_record_mismatch: node_id mismatch")
    if closure_obj.get("attempt") != attempt:
        raise BoardError(4, "closure_record_mismatch: attempt mismatch")
    rec_res_sha = closure_obj.get("result_sha256")
    if not isinstance(rec_res_sha, str) or rec_res_sha.lower() != result_sha256.lower():
        raise BoardError(4, "closure_record_mismatch: result_sha256 mismatch")
    ids = closure_obj.get("closed_finding_ids")
    if not isinstance(ids, list):
        raise BoardError(4, "closure_record_invalid: closed_finding_ids must be a list")
    return {str(x).strip() for x in ids if str(x).strip()}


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
    if options.get("closure_file"):
        raise BoardError(
            4, "untrusted_closure_file: caller-selected --closure-file is not allowed"
        )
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
    if call.get("request_id") != request_id:
        raise BoardError(4, "review_call_mismatch: call record request_id does not match --request-id")

    task_owner = call.get("task_owner")
    is_gpt = task_owner == "gpt" or role_policy.is_gpt_assignee(
        {"lane": str(call.get("lane") or ""), "model": str(call.get("model") or "")}
    )
    if task_owner != "gpt" or not is_gpt:
        raise BoardError(4, "review_call_unauthorized: call record is not owned by GPT")
    if call.get("role") != "review":
        raise BoardError(4, "review_call_invalid: call role must be 'review'")
    if call.get("status") != "ok":
        raise BoardError(4, f"review_call_not_ok: call status is {call.get('status')}")
    if call.get("schema_valid") is not True:
        raise BoardError(4, "review_call_schema_invalid: canonical call record must have schema_valid=true")
    if call.get("model_verified") is not True:
        raise BoardError(4, "review_call_unverified: call record model_verified must be true")

    result_ref = call.get("result_path") or call.get("result_file") or call.get("output_file")
    envelope_ref = call.get("envelope_path") or call.get("envelope") or call.get("envelope_file")
    if not isinstance(result_ref, str) or not result_ref.strip():
        raise BoardError(4, "review_result_missing: canonical call record has no result_path")
    if not isinstance(envelope_ref, str) or not envelope_ref.strip():
        raise BoardError(4, "review_envelope_missing: canonical call record has no envelope_path")

    result_abs = _input_path(root, result_ref)
    envelope_abs = _input_path(root, envelope_ref)
    if options.get("result_file") and _input_path(root, options["result_file"]) != result_abs:
        raise BoardError(4, "review_result_mismatch: caller --result-file does not match call record")
    if options.get("envelope_file") and _input_path(root, options["envelope_file"]) != envelope_abs:
        raise BoardError(4, "review_envelope_mismatch: caller --envelope-file does not match call record")
    if not os.path.isfile(result_abs):
        raise BoardError(4, f"review_result_missing: {result_ref}")
    if not os.path.isfile(envelope_abs):
        raise BoardError(4, f"review_envelope_missing: {envelope_ref}")

    actual_result_sha = _sha256_file(result_abs)
    actual_env_sha = _sha256_file(envelope_abs)
    call_res_sha = call.get("result_sha256")
    if not isinstance(call_res_sha, str) or not HEX64_RE.fullmatch(call_res_sha):
        raise BoardError(4, "review_call_invalid: call record missing valid result_sha256")
    if call_res_sha.lower() != actual_result_sha.lower():
        raise BoardError(4, "review_result_sha256_mismatch: result file hash != call record")
    call_env_sha = call.get("envelope_sha256")
    if not isinstance(call_env_sha, str) or not HEX64_RE.fullmatch(call_env_sha):
        raise BoardError(4, "review_call_invalid: call record missing valid envelope_sha256")
    if call_env_sha.lower() != actual_env_sha.lower():
        raise BoardError(4, "review_envelope_sha256_mismatch: envelope file hash != call record")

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
    produce_req_id = produce_req_id.strip()

    # Verify canonical runner binding file and its digest as emitted by run_gpt.py.
    binding_ref = call.get("runner_binding_path")
    binding_sha = call.get("runner_binding_sha256")
    if not isinstance(binding_ref, str) or not binding_ref.strip():
        raise BoardError(4, "review_call_invalid: call record missing runner_binding_path")
    if not isinstance(binding_sha, str) or not HEX64_RE.fullmatch(binding_sha):
        raise BoardError(4, "review_call_invalid: call record missing valid runner_binding_sha256")
    binding_abs = _input_path(root, binding_ref)
    calls_dir_norm = _norm(os.path.join(root, "_work", "calls"))
    if not _within(binding_abs, calls_dir_norm) or not os.path.isfile(binding_abs):
        raise BoardError(4, f"review_binding_missing: runner binding file not found at {binding_ref}")
    binding = _read_json(binding_abs, "runner binding file")
    if not isinstance(binding, dict):
        raise BoardError(4, "review_binding_invalid: runner binding must be a JSON object")
    binding_body = {k: v for k, v in binding.items() if k != "binding_sha256"}
    computed_binding_sha = hashlib.sha256(_compact_canonical_bytes(binding_body)).hexdigest().lower()
    if str(binding.get("binding_sha256") or "").lower() != computed_binding_sha:
        raise BoardError(4, "review_binding_sha256_mismatch: runner binding internal digest mismatch")
    if binding_sha.lower() != computed_binding_sha:
        raise BoardError(4, "review_binding_sha256_mismatch: call runner_binding_sha256 mismatch")

    if binding.get("review_request_id") != request_id:
        raise BoardError(4, "review_binding_mismatch: binding review_request_id mismatch")
    if binding.get("produce_request_id") != produce_req_id:
        raise BoardError(4, "review_binding_mismatch: binding produce_request_id mismatch")
    if call.get("produce_request_id") != produce_req_id:
        raise BoardError(4, "review_call_mismatch: call produce_request_id does not match envelope")
    if str(binding.get("work_package") or "").strip() != str(producer.get("id") or ""):
        raise BoardError(4, "review_binding_mismatch: binding work_package mismatch")
    if call.get("work_package") is not None and str(call["work_package"]).strip() != str(producer.get("id") or ""):
        raise BoardError(4, "review_call_mismatch: call work_package mismatch")
    if binding.get("attempt") is not None and binding.get("attempt") != producer.get("attempt"):
        raise BoardError(4, "review_binding_mismatch: binding attempt mismatch")
    if call.get("attempt") is not None and call.get("attempt") != producer.get("attempt"):
        raise BoardError(4, "review_call_mismatch: call attempt mismatch")
    if binding.get("schema_valid") is not None and binding.get("schema_valid") is not True:
        raise BoardError(4, "review_binding_mismatch: binding schema_valid must be true")
    if str(binding.get("envelope_sha256") or "").lower() != actual_env_sha.lower():
        raise BoardError(4, "review_binding_mismatch: binding envelope_sha256 mismatch")
    if str(binding.get("result_sha256") or "").lower() != actual_result_sha.lower():
        raise BoardError(4, "review_binding_mismatch: binding result_sha256 mismatch")
    res_art_hash = str(result_data.get("artifact_hash") or "").lower()
    if not res_art_hash or str(binding.get("artifact_sha256") or "").lower() != res_art_hash:
        raise BoardError(4, "review_binding_mismatch: binding artifact_sha256 mismatch")
    if call.get("artifact_sha256") is not None and str(call.get("artifact_sha256") or "").lower() != res_art_hash:
        raise BoardError(4, "review_call_mismatch: call artifact_sha256 mismatch")
    if call.get("binding_nonce") and binding.get("nonce") != call.get("binding_nonce"):
        raise BoardError(4, "review_binding_mismatch: binding nonce mismatch")
    call_model = call.get("model")
    if not isinstance(call_model, str) or not call_model.strip() or binding.get("model") != call_model:
        raise BoardError(4, "review_binding_mismatch: binding model mismatch")
    if call.get("thread_id") is not None and binding.get("thread_id") != call.get("thread_id"):
        raise BoardError(4, "review_binding_mismatch: binding thread_id mismatch")
    if call.get("rollout_path") is not None and binding.get("rollout_path") != call.get("rollout_path"):
        raise BoardError(4, "review_binding_mismatch: binding rollout_path mismatch")
    if binding.get("events_sha256") and call.get("events_path"):
        ev_abs = _input_path(root, str(call["events_path"]))
        if not os.path.isfile(ev_abs) or _sha256_file(ev_abs).lower() != str(binding["events_sha256"]).lower():
            raise BoardError(4, "review_binding_mismatch: binding events_sha256 mismatch")

    # Verify produce_request_id against producer result and canonical production call record.
    prod_res = producer.get("result") if isinstance(producer.get("result"), dict) else {}
    recorded_prod_req = (
        prod_res.get("produce_request_id")
        or prod_res.get("request_id")
        or prod_res.get("child_session")
    )
    if not isinstance(recorded_prod_req, str) or not recorded_prod_req.strip():
        raise BoardError(
            4,
            "review_produce_request_missing: producer result lacks produce_request_id",
        )
    if recorded_prod_req.strip() != produce_req_id:
        raise BoardError(
            4,
            "review_produce_request_mismatch: envelope produce_request_id != producer result request",
        )
    if not TASK_RE.fullmatch(produce_req_id):
        raise BoardError(4, "review_produce_request_invalid: invalid produce_request_id")
    prod_call_path = os.path.join(root, "_work", "calls", f"{produce_req_id}.json")
    if not _within(prod_call_path, root) or not os.path.isfile(prod_call_path):
        raise BoardError(
            4, f"review_produce_call_missing: production call record not found for {produce_req_id}"
        )
    prod_call = _read_json(prod_call_path, "production call record")
    if not isinstance(prod_call, dict) or prod_call.get("status") != "ok":
        raise BoardError(4, "review_produce_call_invalid: production call is not ok")
    if prod_call.get("request_id") and prod_call.get("request_id") != produce_req_id:
        raise BoardError(4, "review_produce_call_invalid: production call request_id mismatch")
    if prod_call.get("role") not in {None, "produce"}:
        raise BoardError(4, "review_produce_call_invalid: production call role mismatch")
    if prod_call.get("task_owner") not in {None, "gemini"}:
        raise BoardError(4, "review_produce_call_unauthorized: production call not owned by gemini")
    if prod_call.get("work_package") and str(prod_call["work_package"]).strip() != str(producer.get("id") or ""):
        raise BoardError(4, "review_produce_call_mismatch: production call work_package mismatch")
    prod_call_art = prod_call.get("produce_artifact") or prod_call.get("artifact")
    if isinstance(prod_call_art, str) and prod_call_art.strip() and prod_res.get("artifact"):
        if _input_path(root, prod_call_art) != _input_path(root, prod_res["artifact"]):
            raise BoardError(4, "review_produce_call_mismatch: production call artifact mismatch")
    prod_call_hash = prod_call.get("produce_artifact_hash") or prod_call.get("artifact_sha256")
    if isinstance(prod_call_hash, str) and prod_call_hash.strip():
        if prod_call_hash.strip().lower() != res_art_hash:
            raise BoardError(4, "review_produce_call_mismatch: production call artifact hash mismatch")
    prod_call_attempt = (
        prod_call.get("attempt") if prod_call.get("attempt") is not None else prod_call.get("board_attempt")
    )
    if prod_call_attempt is not None and prod_call_attempt != producer.get("attempt"):
        raise BoardError(4, "review_produce_call_mismatch: production call attempt mismatch")

    # Require either a live passing delivery_check or a verified legacy exemption.
    dc_ok, blocked_reason = _delivery_check_status(root, board, producer)
    if not dc_ok:
        raise BoardError(
            4,
            f"{blocked_reason}: delivery_check pass or verified legacy_exempt required for review write-back",
        )
    dc = producer.get("delivery_check")
    if isinstance(dc, dict):
        if res_art_hash != str(dc["artifact_sha256"]).lower():
            raise BoardError(4, "review_artifact_hash_mismatch: result artifact_hash != delivery_check")
        env_ev_sha = str(env.get("evidence_sha256") or "").lower()
        if not env_ev_sha or env_ev_sha != str(dc["evidence_sha256"]).lower():
            raise BoardError(4, "review_evidence_hash_mismatch: envelope evidence_sha256 != delivery_check")
        if env.get("evidence_id") and str(env["evidence_id"]).strip() != str(dc["evidence_id"]).strip():
            raise BoardError(4, "review_evidence_id_mismatch: envelope evidence_id != delivery_check")
        if binding.get("evidence_sha256") and str(binding["evidence_sha256"]).lower() != str(dc["evidence_sha256"]).lower():
            raise BoardError(4, "review_binding_mismatch: binding evidence_sha256 != delivery_check")
        if binding.get("artifact") and prod_res.get("artifact"):
            if _input_path(root, str(binding["artifact"])) != _input_path(root, str(prod_res["artifact"])):
                raise BoardError(4, "review_binding_mismatch: binding artifact != producer result artifact")

    closed_ids = _load_authorized_closed_ids(
        root,
        board=board,
        call=call,
        request_id=request_id,
        task_id=str(board.get("task_id") or ""),
        producer_id=str(producer.get("id") or ""),
        review_id=str(node.get("id") or ""),
        attempt=int(producer["attempt"]),
        result_sha256=actual_result_sha,
        at=_now(),
    )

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


def _is_recoverable_confirm_stale_chain(
    root: str,
    task_id: str,
    board: dict[str, Any],
    receipt_path: str,
    options: dict[str, Any],
) -> bool:
    """Verify whether a stale receipt chain is a recoverable crash during delivery-check-confirm."""

    node_id = options.get("node")
    if not isinstance(node_id, str) or not node_id.strip():
        return False
    try:
        node = _get_node(board, node_id.strip())
    except BoardError:
        return False
    if node.get("kind") not in {"work", "integrate"} or node.get("status") != "review":
        return False
    dc = node.get("delivery_check")
    if not isinstance(dc, dict) or dc.get("verdict") != "pending_release" or not dc.get("confirmed_at"):
        return False
    receipts = _read_receipts(receipt_path)
    if not receipts:
        return False
    prior_tip = receipts[-1]
    if prior_tip.get("revision") != board["revision"] - 1:
        return False
    history = board.get("history") or []
    if not history:
        return False
    last_hist = history[-1]
    if (
        not isinstance(last_hist, dict)
        or last_hist.get("revision") != board["revision"]
        or last_hist.get("op") != "delivery-check-confirm"
        or f"node={node['id']}" not in str(last_hist.get("detail") or "")
    ):
        return False
    gate_path = _gate_confirm_path(root, task_id, node["id"], int(node["attempt"]))
    journal_path = _gate_confirm_journal_path(root, task_id, node["id"], int(node["attempt"]))
    if not os.path.isfile(gate_path) or not os.path.isfile(journal_path):
        return False
    try:
        gate = _read_json(gate_path, "delivery confirm gate")
        journal = _read_json(journal_path, "delivery confirm journal")
        bound_session, secret, _launch = _resolve_supervisor_authority(root, board, _now())
        if not isinstance(gate, dict) or not isinstance(journal, dict):
            return False
        _verify_proof_signature(journal, secret)
    except BoardError:
        return False

    current_digest = hashlib.sha256(_board_bytes(root, board)).hexdigest()
    prior_digest = prior_tip.get("board_digest")
    if not (
        journal.get("op") == "delivery-check-confirm"
        and journal.get("state") == "in_progress"
        and journal.get("task_id") == task_id
        and journal.get("node_id") == node["id"]
        and journal.get("attempt") == node["attempt"]
        and journal.get("request_id") == dc.get("request_id")
        and journal.get("supervisor_session") == bound_session
        and journal.get("pending_revision") == board["revision"] - 1
        and journal.get("target_revision") == board["revision"]
        and journal.get("prior_receipt_tip") == prior_digest
        and journal.get("prior_board_digest") == prior_digest
        and journal.get("intended_board_digest") == current_digest
        and journal.get("confirm_token_sha256") == gate.get("confirm_token_sha256")
        and gate.get("task_id") == task_id
        and gate.get("node_id") == node["id"]
        and gate.get("attempt") == node["attempt"]
        and gate.get("request_id") == dc.get("request_id")
        and gate.get("pending_revision") == board["revision"] - 1
    ):
        return False

    try:
        nonce_path = _nonce_file_path(root, journal.get("cleanup_nonce"))
        if not os.path.isfile(nonce_path):
            return False
        nonce_rec = _read_json(nonce_path, "nonce record")
    except BoardError:
        return False
    return (
        isinstance(nonce_rec, dict)
        and nonce_rec.get("state") == "in_progress"
        and nonce_rec.get("op") == "delivery-check-confirm"
        and nonce_rec.get("task_id") == task_id
        and nonce_rec.get("node_id") == node["id"]
        and nonce_rec.get("attempt") == node["attempt"]
        and nonce_rec.get("request_id") == dc.get("request_id")
        and nonce_rec.get("pending_revision") == board["revision"] - 1
    )


def _is_recoverable_transition_stale_chain(
    root: str,
    op: str,
    task_id: str,
    board: dict[str, Any],
    receipt_path: str,
    options: dict[str, Any],
) -> bool:
    """Verify whether a stale receipt chain is a recoverable crash during delivery-check-release or delivery-check-abort."""

    if op not in {"delivery-check-release", "delivery-check-abort"}:
        return False
    node_id = options.get("node")
    if not isinstance(node_id, str) or not node_id.strip():
        return False
    try:
        node = _get_node(board, node_id.strip())
    except BoardError:
        return False
    if node.get("kind") not in {"work", "integrate"}:
        return False
    dc = node.get("delivery_check")
    if not isinstance(dc, dict):
        return False
    if op == "delivery-check-release":
        if node.get("status") != "review" or dc.get("verdict") != "pass" or not dc.get("released_at"):
            return False
    else:
        if node.get("status") not in {"review", "rework"} or dc.get("verdict") != "aborted" or not dc.get("aborted_at"):
            return False

    history = board.get("history") or []
    if not history:
        return False
    last_hist = history[-1]
    if (
        not isinstance(last_hist, dict)
        or last_hist.get("revision") != board["revision"]
        or last_hist.get("op") != op
        or f"node={node['id']}" not in str(last_hist.get("detail") or "")
    ):
        return False

    receipts = _read_receipts(receipt_path)
    if not receipts:
        return False
    prior_tip = receipts[-1]

    attempt = node.get("attempt")
    if not isinstance(attempt, int) or isinstance(attempt, bool):
        return False
    t_journal_path = _gate_transition_journal_path(root, op, task_id, node["id"], attempt)
    if not os.path.isfile(t_journal_path):
        return False
    try:
        journal = _read_json(t_journal_path, f"{op} recovery journal")
        bound_session, secret, _launch = _resolve_supervisor_authority(root, board, _now())
        if not isinstance(journal, dict):
            return False
        _verify_proof_signature(journal, secret)
    except BoardError:
        return False

    cli_session = options.get("supervisor_session")
    if isinstance(cli_session, str) and cli_session.strip() and cli_session.strip() != bound_session:
        return False

    current_digest = hashlib.sha256(_board_bytes(root, board)).hexdigest()
    prior_digest = journal.get("prior_receipt_tip")
    tip_matches_prior = (
        prior_tip.get("revision") == board["revision"] - 1
        and prior_tip.get("board_digest") == prior_digest
    )
    tip_already_recorded = (
        prior_tip.get("revision") == board["revision"]
        and prior_tip.get("op") == op
        and prior_tip.get("board_digest") == current_digest
    )
    if not (tip_matches_prior or tip_already_recorded):
        return False

    if not (
        journal.get("op") == op
        and journal.get("state") == "in_progress"
        and journal.get("task_id") == task_id
        and journal.get("node_id") == node["id"]
        and journal.get("attempt") == attempt
        and journal.get("request_id") == dc.get("request_id")
        and journal.get("supervisor_session") == bound_session
        and journal.get("prior_revision") == board["revision"] - 1
        and journal.get("target_revision") == board["revision"]
        and journal.get("target_receipt_op") == op
        and journal.get("target_receipt_revision") == board["revision"]
        and journal.get("intended_board_digest") == current_digest
    ):
        return False

    op_nonce = journal.get("op_nonce")
    if not isinstance(op_nonce, str) or not op_nonce.strip():
        return False
    try:
        op_nonce_path = _nonce_file_path(root, op_nonce)
        if not os.path.isfile(op_nonce_path):
            return False
        op_nonce_rec = _read_json(op_nonce_path, "nonce record")
    except BoardError:
        return False
    if not (
        isinstance(op_nonce_rec, dict)
        and op_nonce_rec.get("state") == "in_progress"
        and op_nonce_rec.get("op") == op
        and op_nonce_rec.get("task_id") == task_id
        and op_nonce_rec.get("node_id") == node["id"]
        and op_nonce_rec.get("attempt") == attempt
        and op_nonce_rec.get("request_id") == dc.get("request_id")
        and op_nonce_rec.get("pending_revision") == board["revision"] - 1
    ):
        return False

    gate_path = _gate_confirm_path(root, task_id, node["id"], attempt)
    confirm_journal_path = _gate_confirm_journal_path(root, task_id, node["id"], attempt)
    expect_gate = True if op == "delivery-check-release" else bool(journal.get("expect_gate"))
    expect_confirm_journal = (
        True if op == "delivery-check-release" else bool(journal.get("expect_confirm_journal"))
    )

    if expect_gate:
        if not os.path.isfile(gate_path):
            return False
        try:
            gate = _read_json(gate_path, "delivery confirm gate")
        except BoardError:
            return False
        if not (
            isinstance(gate, dict)
            and gate.get("task_id") == task_id
            and gate.get("node_id") == node["id"]
            and gate.get("attempt") == attempt
            and gate.get("request_id") == dc.get("request_id")
            and gate.get("supervisor_session") == bound_session
            and (
                op != "delivery-check-release"
                or journal.get("confirm_token_sha256") == gate.get("confirm_token_sha256")
            )
        ):
            return False

    if expect_confirm_journal:
        if not os.path.isfile(confirm_journal_path):
            return False
        try:
            c_journal = _read_json(confirm_journal_path, "delivery confirm journal")
            if not isinstance(c_journal, dict):
                return False
            _verify_proof_signature(c_journal, secret)
        except BoardError:
            return False
        if not (
            c_journal.get("op") == "delivery-check-confirm"
            and c_journal.get("state") == "in_progress"
            and c_journal.get("task_id") == task_id
            and c_journal.get("node_id") == node["id"]
            and c_journal.get("attempt") == attempt
            and c_journal.get("request_id") == dc.get("request_id")
            and c_journal.get("supervisor_session") == bound_session
            and c_journal.get("target_revision") == board["revision"] - 1
            and c_journal.get("cleanup_nonce") == journal.get("cleanup_nonce")
        ):
            return False

    cleanup_nonce = journal.get("cleanup_nonce")
    if cleanup_nonce is not None:
        try:
            c_nonce_path = _nonce_file_path(root, cleanup_nonce)
            if not os.path.isfile(c_nonce_path):
                return False
            c_nonce_rec = _read_json(c_nonce_path, "cleanup nonce record")
        except BoardError:
            return False
        if not (
            isinstance(c_nonce_rec, dict)
            and c_nonce_rec.get("state") == "in_progress"
            and c_nonce_rec.get("op") == "delivery-check-confirm"
            and c_nonce_rec.get("task_id") == task_id
            and c_nonce_rec.get("node_id") == node["id"]
            and c_nonce_rec.get("attempt") == attempt
            and c_nonce_rec.get("request_id") == dc.get("request_id")
        ):
            return False

    return True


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
        _validate_invariants(board, project=project)
    else:
        board = load_board(root, task)
        if board["revision"] != expected_revision:
            raise BoardError(3, "revision mismatch")
        _validate_invariants(board, project=project)
        if board.get("delivery", {}).get("delivered_at"):
            raise BoardError(3, "delivered boards are immutable")
        if receipt_path is not None:
            # Never re-bless a board that was edited outside this process: the tip must
            # already match the bytes we are about to mutate.
            chain = _chain_status(receipt_path, _board_bytes(root, board))
            if chain != "ok":
                if (
                    op == "delivery-check-confirm"
                    and chain == "stale"
                    and _is_recoverable_confirm_stale_chain(root, task, board, receipt_path, options)
                ):
                    pass
                elif (
                    op in {"delivery-check-release", "delivery-check-abort"}
                    and chain == "stale"
                    and _is_recoverable_transition_stale_chain(
                        root, op, task, board, receipt_path, options
                    )
                ):
                    pass
                else:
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
                if (
                    role_policy.is_deepseek_assignee(next_assignee)
                    or role_policy.is_gpt_assignee(next_assignee)
                    or role_policy.normalize_owner(next_assignee) != "gemini"
                ):
                    raise BoardError(
                        4,
                        f"work/integrate node {node['id']} can only be owned by gemini",
                    )
            elif node.get("kind") == "review":
                if role_policy.normalize_owner(next_assignee) != "gpt":
                    raise BoardError(
                        4,
                        f"review node {node['id']} can only be owned by gpt",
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
            stale_invalidation_reason: str | None = None
            if existing_dc is not None:
                if not isinstance(existing_dc, dict):
                    raise BoardError(4, "delivery_check_conflict: existing delivery_check is invalid")
                existing_verdict = existing_dc.get("verdict")
                if existing_verdict == "aborted":
                    pass
                elif existing_verdict == "pass":
                    dc_ok, stale_reason = _delivery_check_status(root, board, node)
                    if not dc_ok:
                        stale_invalidation_reason = stale_reason or "delivery_check_stale"
                    else:
                        raise BoardError(
                            4,
                            "delivery_check_conflict: existing delivery_check has verdict pass",
                        )
                else:
                    raise BoardError(
                        4,
                        f"delivery_check_conflict: existing delivery_check has verdict {existing_verdict}",
                    )

            supervisor_session = options.get("supervisor_session")
            if not isinstance(supervisor_session, str) or not supervisor_session.strip():
                raise BoardError(2, "--supervisor-session must not be empty")
            supervisor_session = supervisor_session.strip()
            bound_session, secret, launch_meta = _resolve_supervisor_authority(root, board, at)
            if supervisor_session != bound_session:
                raise BoardError(4, "supervisor_session_mismatch: session is not the bound supervisor")
            proof, channel_info, intake_at = _read_proof_from_channel(
                bool(options.get("supervisor_proof_stdin")),
                options.get("supervisor_proof_pipe"),
                launch_meta,
            )
            _verify_proof_signature(proof, secret)
            request_id = _verify_supervisor_proof_envelope(
                proof,
                expected_op="delivery-check",
                bound_session=bound_session,
                root=root,
                task_id=task,
                node=node,
                at=intake_at,
                expected_revision=board["revision"],
                cli_request_id=options.get("request_id"),
            )
            if existing_dc is not None and request_id == existing_dc.get("request_id"):
                raise BoardError(
                    4, "recheck_requires_fresh_request_id: cannot reuse aborted request_id"
                )

            _assert_proof_not_expired(proof)
            nonce, _ = _consume_nonce(
                root,
                proof.get("nonce"),
                op="delivery-check",
                task_id=task,
                node_id=node["id"],
                request_id=request_id,
                at=at,
                attempt=node["attempt"],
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
            _verify_production_provenance(
                root,
                node,
                task_id=task,
                artifact_abs=artifact_abs,
                artifact_sha256=artifact_sha256,
                commit=commit_arg.strip(),
            )

            ev_abs = _resolve_evidence_file(root, evidence_id.strip())
            actual_ev_sha = _sha256_file(ev_abs)
            if actual_ev_sha.lower() != evidence_sha256.lower():
                raise BoardError(4, "evidence_sha256_mismatch: evidence file hash does not match")
            _validate_evidence_applicability(
                root,
                ev_abs,
                artifact_abs=artifact_abs,
                artifact_sha256=artifact_sha256,
                commit=commit_arg.strip(),
                node=node,
                task_id=task,
            )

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
                if stale_invalidation_reason:
                    _append_gate_event(
                        root,
                        "delivery_check_invalidated",
                        task_id=task,
                        node_id=node["id"],
                        attempt=node["attempt"],
                        request_id=existing_dc["request_id"],
                        superseded_by=request_id,
                        reason=stale_invalidation_reason,
                    )
                    for rev_node in board.get("nodes", []):
                        if (
                            rev_node.get("kind") == "review"
                            and rev_node.get("reviews") == node["id"]
                            and rev_node.get("status") == "running"
                        ):
                            rev_node["status"] = "pending"
                            if isinstance(rev_node.get("review"), dict):
                                rev_node["review"]["attempt"] = None
                            rev_node["updated_at"] = at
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
            if not isinstance(dc, dict) or dc.get("verdict") not in {"pending_confirm", "pending_release"}:
                raise BoardError(
                    4, "delivery_check_not_pending: node does not have a pending_confirm delivery_check"
                )
            supervisor_session = options.get("supervisor_session")
            if not isinstance(supervisor_session, str) or not supervisor_session.strip():
                raise BoardError(2, "--supervisor-session must not be empty")
            supervisor_session = supervisor_session.strip()
            bound_session, secret, launch_meta = _resolve_supervisor_authority(root, board, at)
            if supervisor_session != bound_session:
                raise BoardError(4, "supervisor_session_mismatch: session is not the bound supervisor")
            proof, _, intake_at = _read_proof_from_channel(
                bool(options.get("supervisor_proof_stdin")),
                options.get("supervisor_proof_pipe"),
                launch_meta,
            )
            _verify_proof_signature(proof, secret)
            request_id = _verify_supervisor_proof_envelope(
                proof,
                expected_op="delivery-check-confirm",
                bound_session=bound_session,
                root=root,
                task_id=task,
                node=node,
                at=intake_at,
                expected_request_id=str(dc.get("request_id") or ""),
                cli_request_id=options.get("request_id"),
            )
            if proof.get("cleanup_status") != "cleaned":
                raise BoardError(4, "cleanup_not_confirmed: cleanup_status must be 'cleaned'")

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

            pending_rev = gate.get("pending_revision")
            if proof.get("pending_revision") != pending_rev:
                raise BoardError(4, "cleanup_proof_invalid: pending_revision mismatch")

            # Normal pending_confirm requires board["revision"] == pending_rev;
            # crash-recovery allows board["revision"] == pending_rev + 1 when verdict == "pending_release"
            # and the receipt chain has not yet recorded the pending_release revision.
            is_crash_recovery = (
                dc.get("verdict") == "pending_release"
                and isinstance(pending_rev, int)
                and board["revision"] == pending_rev + 1
                and receipt_path is not None
                and _chain_status(receipt_path, _board_bytes(root, board)) != "ok"
            )
            if not is_crash_recovery:
                if dc.get("verdict") != "pending_confirm" or board["revision"] != pending_rev:
                    raise BoardError(4, "cleanup_proof_invalid: pending_revision mismatch")

            confirm_token = proof.get("confirm_token")
            if not isinstance(confirm_token, str) or not confirm_token:
                raise BoardError(4, "confirm_token_missing: cleanup_proof must carry confirm_token")
            token_digest = hashlib.sha256(confirm_token.encode("utf-8")).hexdigest()
            if not hmac.compare_digest(token_digest.lower(), str(gate.get("confirm_token_sha256", "")).lower()):
                raise BoardError(4, "confirm_token_mismatch: confirm_token does not match gate")

            # Recheck live artifact, production receipt, and evidence bindings before recording pending_release.
            artifact_abs = _input_path(root, str(dc.get("artifact") or ""))
            if not os.path.isfile(artifact_abs):
                raise BoardError(4, "delivery_check_artifact_missing: artifact no longer exists on disk")
            live_art_sha = _sha256_file(artifact_abs)
            if live_art_sha.lower() != str(dc.get("artifact_sha256") or "").lower():
                raise BoardError(4, "delivery_check_artifact_stale: artifact changed before confirm")
            _verify_production_provenance(
                root,
                node,
                task_id=task,
                artifact_abs=artifact_abs,
                artifact_sha256=live_art_sha,
                commit=str(dc.get("commit") or ""),
            )
            ev_abs = _resolve_evidence_file(root, str(dc.get("evidence_id") or ""))
            live_ev_sha = _sha256_file(ev_abs)
            if live_ev_sha.lower() != str(dc.get("evidence_sha256") or "").lower():
                raise BoardError(4, "delivery_check_evidence_stale: evidence changed before confirm")
            _validate_evidence_applicability(
                root,
                ev_abs,
                artifact_abs=artifact_abs,
                artifact_sha256=live_art_sha,
                commit=str(dc.get("commit") or ""),
                node=node,
                task_id=task,
            )

            cleanup_nonce = (
                proof.get("cleanup_nonce") if proof.get("cleanup_nonce") is not None else proof.get("nonce")
            )
            journal_path = _gate_confirm_journal_path(root, task, node["id"], node["attempt"])
            if is_crash_recovery:
                if not os.path.isfile(journal_path):
                    raise BoardError(4, "delivery_confirm_journal_missing: confirmation journal not found")
                journal = _read_json(journal_path, "delivery confirm journal")
                if not isinstance(journal, dict):
                    raise BoardError(4, "delivery_confirm_journal_invalid: journal must be an object")
                _verify_proof_signature(journal, secret)
                if (
                    journal.get("op") != "delivery-check-confirm"
                    or journal.get("state") != "in_progress"
                    or journal.get("task_id") != task
                    or journal.get("node_id") != node["id"]
                    or journal.get("attempt") != node["attempt"]
                    or journal.get("request_id") != request_id
                    or journal.get("pending_revision") != pending_rev
                    or journal.get("target_revision") != board["revision"]
                    or journal.get("cleanup_nonce") != cleanup_nonce
                ):
                    raise BoardError(4, "delivery_confirm_journal_mismatch: journal binding mismatch")
                data = _board_bytes(root, board)
                if hashlib.sha256(data).hexdigest() != journal.get("intended_board_digest"):
                    raise BoardError(
                        4,
                        "delivery_confirm_journal_mismatch: current board bytes do not match intended digest",
                    )
                if receipt_path is not None:
                    prior_receipts = _read_receipts(receipt_path)
                    if not prior_receipts or prior_receipts[-1].get("board_digest") != journal.get("prior_receipt_tip"):
                        raise BoardError(
                            4,
                            "delivery_confirm_journal_mismatch: receipt tip does not match journal prior_receipt_tip",
                        )
                _assert_proof_not_expired(proof)
                _consume_nonce(
                    root,
                    cleanup_nonce,
                    op="delivery-check-confirm",
                    task_id=task,
                    node_id=node["id"],
                    request_id=request_id,
                    at=at,
                    attempt=node["attempt"],
                    pending_revision=pending_rev,
                    state="in_progress",
                    allow_in_progress_recovery=True,
                )
                if receipt_path is not None and _chain_status(receipt_path, data) != "ok":
                    _append_receipt(receipt_path, at, op, board["revision"], data)
                # Preserve gate, journal, and in-progress nonce until delivery-check-release.
                return board

            prev_board_bytes = _board_bytes(root, board)
            prior_board_digest = hashlib.sha256(prev_board_bytes).hexdigest()
            prior_receipts = _read_receipts(receipt_path) if receipt_path is not None else None
            prior_receipt_tip = (
                prior_receipts[-1].get("board_digest") if prior_receipts else None
            )

            dc["verdict"] = "pending_release"
            dc["confirmed_at"] = at
            node["updated_at"] = at
            _finish_mutation(
                board,
                op,
                f"node={node['id']} request_id={request_id} verdict=pending_release",
                at,
                project=root,
            )
            intended_board_digest = hashlib.sha256(_canonical_bytes(board)).hexdigest()

            _assert_proof_not_expired(proof)
            confirm_nonce_path, _recovered = _consume_nonce(
                root,
                cleanup_nonce,
                op="delivery-check-confirm",
                task_id=task,
                node_id=node["id"],
                request_id=request_id,
                at=at,
                attempt=node["attempt"],
                pending_revision=pending_rev,
                state="in_progress",
                allow_in_progress_recovery=True,
            )
            journal_record = _sign_record(
                {
                    "schema": 1,
                    "op": "delivery-check-confirm",
                    "state": "in_progress",
                    "task_id": task,
                    "node_id": node["id"],
                    "attempt": node["attempt"],
                    "request_id": request_id,
                    "supervisor_session": bound_session,
                    "pending_revision": pending_rev,
                    "target_revision": board["revision"],
                    "prior_board_digest": prior_board_digest,
                    "intended_board_digest": intended_board_digest,
                    "prior_receipt_tip": prior_receipt_tip,
                    "cleanup_nonce": cleanup_nonce,
                    "confirm_token_sha256": gate.get("confirm_token_sha256"),
                    "authorized_at": at,
                },
                secret,
            )
            _write_gate_confirm(journal_path, journal_record)

            wrote_board = False
            rollback_ok = True
            try:
                data = write_board(root, board)
                wrote_board = True
                if receipt_path is not None:
                    _append_receipt(receipt_path, at, op, board["revision"], data)
            except Exception:
                if wrote_board:
                    rollback_ok = False
                    try:
                        tmp = board_path + ".rollback.tmp"
                        with open(tmp, "wb") as handle:
                            handle.write(prev_board_bytes)
                            handle.flush()
                            os.fsync(handle.fileno())
                        os.replace(tmp, board_path)
                        rollback_ok = True
                    except OSError:
                        pass
                if rollback_ok:
                    try:
                        _remove_gate_confirm(journal_path)
                    except BoardError:
                        pass
                    _rollback_nonce(confirm_nonce_path)
                raise
            # Preserve gate, journal, and in-progress nonce until delivery-check-release.
            return board

        elif op == "delivery-check-release":
            node = _get_node(board, options.get("node", ""))
            if node.get("kind") not in {"work", "integrate"} or node.get("status") != "review":
                raise BoardError(4, "delivery-check-release requires work/integrate node in review")
            dc = node.get("delivery_check")
            if not isinstance(dc, dict):
                raise BoardError(
                    4,
                    "delivery_check_not_pending_release: node does not have a pending_release delivery_check",
                )
            t_journal_path = _gate_transition_journal_path(
                root, op, task, node["id"], node["attempt"]
            )
            is_crash_recovery = (
                dc.get("verdict") == "pass"
                and bool(dc.get("released_at"))
                and receipt_path is not None
                and _chain_status(receipt_path, _board_bytes(root, board)) != "ok"
                and os.path.isfile(t_journal_path)
            )
            if not is_crash_recovery and dc.get("verdict") != "pending_release":
                raise BoardError(
                    4,
                    "delivery_check_not_pending_release: node does not have a pending_release delivery_check",
                )
            supervisor_session = options.get("supervisor_session")
            if not isinstance(supervisor_session, str) or not supervisor_session.strip():
                raise BoardError(2, "--supervisor-session must not be empty")
            supervisor_session = supervisor_session.strip()
            bound_session, secret, launch_meta = _resolve_supervisor_authority(root, board, at)
            if supervisor_session != bound_session:
                raise BoardError(4, "supervisor_session_mismatch: session is not the bound supervisor")
            proof, _, intake_at = _read_proof_from_channel(
                bool(options.get("supervisor_proof_stdin")),
                options.get("supervisor_proof_pipe"),
                launch_meta,
            )
            _verify_proof_signature(proof, secret)
            request_id = _verify_supervisor_proof_envelope(
                proof,
                expected_op="delivery-check-release",
                bound_session=bound_session,
                root=root,
                task_id=task,
                node=node,
                at=intake_at,
                expected_revision=None if is_crash_recovery else board["revision"],
                expected_request_id=str(dc.get("request_id") or ""),
                cli_request_id=options.get("request_id"),
            )
            if proof.get("release_status") != "released":
                raise BoardError(4, "release_not_confirmed: release_status must be 'released'")
            if proof.get("transport_released") is False or proof.get("resources_released") is False:
                raise BoardError(
                    4,
                    "release_not_confirmed: transport_released and resources_released must not be false",
                )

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

            if proof.get("confirm_token") is not None:
                confirm_token = proof.get("confirm_token")
                if not isinstance(confirm_token, str) or not confirm_token:
                    raise BoardError(4, "confirm_token_mismatch: invalid confirm_token")
                token_digest = hashlib.sha256(confirm_token.encode("utf-8")).hexdigest()
                if not hmac.compare_digest(
                    token_digest.lower(), str(gate.get("confirm_token_sha256", "")).lower()
                ):
                    raise BoardError(4, "confirm_token_mismatch: confirm_token does not match gate")

            journal_path = _gate_confirm_journal_path(root, task, node["id"], node["attempt"])
            if not os.path.isfile(journal_path):
                raise BoardError(4, "delivery_confirm_journal_missing: confirmation journal not found")
            journal = _read_json(journal_path, "delivery confirm journal")
            if not isinstance(journal, dict):
                raise BoardError(4, "delivery_confirm_journal_invalid: journal must be an object")
            _verify_proof_signature(journal, secret)
            expected_confirm_rev = board["revision"] - 1 if is_crash_recovery else board["revision"]
            if (
                journal.get("op") != "delivery-check-confirm"
                or journal.get("state") != "in_progress"
                or journal.get("task_id") != task
                or journal.get("node_id") != node["id"]
                or journal.get("attempt") != node["attempt"]
                or journal.get("request_id") != request_id
                or journal.get("supervisor_session") != bound_session
                or journal.get("target_revision") != expected_confirm_rev
                or journal.get("confirm_token_sha256") != gate.get("confirm_token_sha256")
            ):
                raise BoardError(4, "delivery_confirm_journal_mismatch: journal binding mismatch")

            current_board_bytes = _board_bytes(root, board)
            if is_crash_recovery:
                t_journal = _read_json(t_journal_path, "delivery release recovery journal")
                if not isinstance(t_journal, dict):
                    raise BoardError(
                        4, "delivery_release_journal_invalid: recovery journal must be an object"
                    )
                _verify_proof_signature(t_journal, secret)
                if (
                    t_journal.get("op") != "delivery-check-release"
                    or t_journal.get("state") != "in_progress"
                    or t_journal.get("task_id") != task
                    or t_journal.get("node_id") != node["id"]
                    or t_journal.get("attempt") != node["attempt"]
                    or t_journal.get("request_id") != request_id
                    or t_journal.get("supervisor_session") != bound_session
                    or t_journal.get("prior_revision") != board["revision"] - 1
                    or t_journal.get("target_revision") != board["revision"]
                    or t_journal.get("target_receipt_op") != "delivery-check-release"
                    or t_journal.get("target_receipt_revision") != board["revision"]
                    or t_journal.get("confirm_token_sha256") != gate.get("confirm_token_sha256")
                    or t_journal.get("cleanup_nonce") != journal.get("cleanup_nonce")
                ):
                    raise BoardError(
                        4, "delivery_release_journal_mismatch: recovery journal binding mismatch"
                    )
                current_digest = hashlib.sha256(current_board_bytes).hexdigest()
                if current_digest != t_journal.get("intended_board_digest"):
                    raise BoardError(
                        4,
                        "delivery_release_journal_mismatch: current board bytes do not match intended digest",
                    )
                proof_rev = proof.get("expected_revision")
                if proof_rev not in {board["revision"], board["revision"] - 1}:
                    raise BoardError(4, "supervisor_proof_invalid: expected_revision missing or mismatch")
                if proof_rev == board["revision"] - 1 and proof.get("nonce") != t_journal.get("op_nonce"):
                    raise BoardError(4, "supervisor_proof_invalid: expected_revision mismatch")

                if receipt_path is not None:
                    prior_receipts = _read_receipts(receipt_path)
                    if not prior_receipts:
                        raise BoardError(
                            4,
                            "delivery_release_journal_mismatch: receipt chain missing",
                        )
                    tip = prior_receipts[-1]
                    tip_matches_prior = (
                        tip.get("revision") == t_journal.get("prior_revision")
                        and tip.get("board_digest") == t_journal.get("prior_receipt_tip")
                    )
                    tip_already_recorded = (
                        tip.get("revision") == board["revision"]
                        and tip.get("op") == "delivery-check-release"
                        and tip.get("board_digest") == current_digest
                    )
                    if not (tip_matches_prior or tip_already_recorded):
                        raise BoardError(
                            4,
                            "delivery_release_journal_mismatch: receipt tip does not match journal prior_receipt_tip",
                        )

                _assert_proof_not_expired(proof)
                orig_nonce = t_journal.get("op_nonce")
                if not isinstance(orig_nonce, str) or not orig_nonce.strip():
                    raise BoardError(4, "delivery_release_journal_mismatch: missing op_nonce")
                orig_nonce_path = _nonce_file_path(root, orig_nonce)
                if not os.path.isfile(orig_nonce_path):
                    raise BoardError(4, "delivery_release_journal_mismatch: op_nonce record missing")
                orig_nonce_rec = _read_json(orig_nonce_path, "nonce record")
                if not (
                    isinstance(orig_nonce_rec, dict)
                    and orig_nonce_rec.get("state") == "in_progress"
                    and orig_nonce_rec.get("op") == "delivery-check-release"
                    and orig_nonce_rec.get("task_id") == task
                    and orig_nonce_rec.get("node_id") == node["id"]
                    and orig_nonce_rec.get("attempt") == node["attempt"]
                    and orig_nonce_rec.get("request_id") == request_id
                    and orig_nonce_rec.get("pending_revision") == t_journal.get("prior_revision")
                ):
                    raise BoardError(4, "delivery_release_journal_mismatch: op_nonce record invalid")

                retry_nonce_path: str | None = None
                if proof.get("nonce") == orig_nonce:
                    _consume_nonce(
                        root,
                        orig_nonce,
                        op="delivery-check-release",
                        task_id=task,
                        node_id=node["id"],
                        request_id=request_id,
                        at=at,
                        attempt=node["attempt"],
                        pending_revision=t_journal.get("prior_revision"),
                        state="in_progress",
                        allow_in_progress_recovery=True,
                    )
                else:
                    retry_nonce_path, _ = _consume_nonce(
                        root,
                        proof.get("nonce"),
                        op="delivery-check-release",
                        task_id=task,
                        node_id=node["id"],
                        request_id=request_id,
                        at=at,
                        attempt=node["attempt"],
                        pending_revision=board["revision"],
                        state="in_progress",
                    )

                try:
                    if receipt_path is not None and _chain_status(receipt_path, current_board_bytes) != "ok":
                        _append_receipt(receipt_path, at, op, board["revision"], current_board_bytes)
                except Exception:
                    if retry_nonce_path:
                        _rollback_nonce(retry_nonce_path)
                    raise

                _finalize_nonce(orig_nonce_path)
                if retry_nonce_path:
                    _finalize_nonce(retry_nonce_path)
                cleanup_nonce = journal.get("cleanup_nonce")
                if cleanup_nonce:
                    try:
                        c_nonce_path = _nonce_file_path(root, cleanup_nonce)
                        if os.path.isfile(c_nonce_path):
                            _finalize_nonce(c_nonce_path)
                    except BoardError:
                        pass
                _remove_gate_confirm(journal_path)
                _remove_gate_confirm(gate_path)
                _remove_gate_confirm(t_journal_path)
                _append_gate_event(
                    root,
                    "delivery_check_released",
                    task_id=task,
                    node_id=node["id"],
                    attempt=node["attempt"],
                    request_id=request_id,
                )
                return board

            if hashlib.sha256(current_board_bytes).hexdigest() != journal.get("intended_board_digest"):
                raise BoardError(
                    4,
                    "delivery_confirm_journal_mismatch: current board bytes do not match intended digest",
                )

            # Recheck live artifact, production receipt, and evidence bindings before promoting to pass.
            artifact_abs = _input_path(root, str(dc.get("artifact") or ""))
            if not os.path.isfile(artifact_abs):
                raise BoardError(4, "delivery_check_artifact_missing: artifact no longer exists on disk")
            live_art_sha = _sha256_file(artifact_abs)
            if live_art_sha.lower() != str(dc.get("artifact_sha256") or "").lower():
                raise BoardError(4, "delivery_check_artifact_stale: artifact changed before release")
            _verify_production_provenance(
                root,
                node,
                task_id=task,
                artifact_abs=artifact_abs,
                artifact_sha256=live_art_sha,
                commit=str(dc.get("commit") or ""),
            )
            ev_abs = _resolve_evidence_file(root, str(dc.get("evidence_id") or ""))
            live_ev_sha = _sha256_file(ev_abs)
            if live_ev_sha.lower() != str(dc.get("evidence_sha256") or "").lower():
                raise BoardError(4, "delivery_check_evidence_stale: evidence changed before release")
            _validate_evidence_applicability(
                root,
                ev_abs,
                artifact_abs=artifact_abs,
                artifact_sha256=live_art_sha,
                commit=str(dc.get("commit") or ""),
                node=node,
                task_id=task,
            )

            _assert_proof_not_expired(proof)
            prev_board_bytes = current_board_bytes
            prior_revision = board["revision"]
            prior_board_digest = hashlib.sha256(prev_board_bytes).hexdigest()
            prior_receipts = _read_receipts(receipt_path) if receipt_path is not None else None
            prior_receipt_tip = (
                prior_receipts[-1].get("board_digest") if prior_receipts else None
            )

            dc["verdict"] = "pass"
            dc["released_at"] = at
            node["updated_at"] = at
            nodes_map = _node_map(board)
            for rev_node in board.get("nodes", []):
                if (
                    rev_node.get("kind") == "review"
                    and rev_node.get("reviews") == node["id"]
                    and rev_node.get("status") == "pending"
                ):
                    deps = rev_node.get("depends_on", [])
                    if node["id"] in deps and all(
                        dep == node["id"]
                        or (dep in nodes_map and nodes_map[dep].get("status") == "done")
                        for dep in deps
                    ):
                        rev_node["status"] = "ready"
                        rev_node["updated_at"] = at
            _finish_mutation(
                board,
                op,
                f"node={node['id']} request_id={request_id} verdict=pass",
                at,
                project=root,
            )
            intended_board_digest = hashlib.sha256(_canonical_bytes(board)).hexdigest()

            release_nonce_path, _ = _consume_nonce(
                root,
                proof.get("nonce"),
                op="delivery-check-release",
                task_id=task,
                node_id=node["id"],
                request_id=request_id,
                at=at,
                attempt=node["attempt"],
                pending_revision=prior_revision,
                state="in_progress",
                allow_in_progress_recovery=True,
            )
            t_journal_record = _sign_record(
                {
                    "schema": 1,
                    "op": "delivery-check-release",
                    "state": "in_progress",
                    "task_id": task,
                    "node_id": node["id"],
                    "attempt": node["attempt"],
                    "request_id": request_id,
                    "supervisor_session": bound_session,
                    "prior_revision": prior_revision,
                    "target_revision": board["revision"],
                    "prior_board_digest": prior_board_digest,
                    "intended_board_digest": intended_board_digest,
                    "prior_receipt_tip": prior_receipt_tip,
                    "target_receipt_op": "delivery-check-release",
                    "target_receipt_revision": board["revision"],
                    "op_nonce": proof.get("nonce"),
                    "cleanup_nonce": journal.get("cleanup_nonce"),
                    "gate_path": os.path.relpath(gate_path, root),
                    "confirm_journal_path": os.path.relpath(journal_path, root),
                    "confirm_token_sha256": gate.get("confirm_token_sha256"),
                    "authorized_at": at,
                },
                secret,
            )
            _write_gate_confirm(t_journal_path, t_journal_record)

            wrote_board = False
            rollback_ok = True
            try:
                data = write_board(root, board)
                wrote_board = True
                if receipt_path is not None:
                    _append_receipt(receipt_path, at, op, board["revision"], data)
            except Exception:
                if wrote_board:
                    rollback_ok = False
                    try:
                        tmp = board_path + ".rollback.tmp"
                        with open(tmp, "wb") as handle:
                            handle.write(prev_board_bytes)
                            handle.flush()
                            os.fsync(handle.fileno())
                        os.replace(tmp, board_path)
                        rollback_ok = True
                    except OSError:
                        pass
                if rollback_ok:
                    try:
                        _remove_gate_confirm(t_journal_path)
                    except BoardError:
                        pass
                    _rollback_nonce(release_nonce_path)
                raise

            _finalize_nonce(release_nonce_path)
            cleanup_nonce = journal.get("cleanup_nonce")
            if cleanup_nonce:
                try:
                    c_nonce_path = _nonce_file_path(root, cleanup_nonce)
                    if os.path.isfile(c_nonce_path):
                        _finalize_nonce(c_nonce_path)
                except BoardError:
                    pass
            _remove_gate_confirm(journal_path)
            _remove_gate_confirm(gate_path)
            _remove_gate_confirm(t_journal_path)
            _append_gate_event(
                root,
                "delivery_check_released",
                task_id=task,
                node_id=node["id"],
                attempt=node["attempt"],
                request_id=request_id,
            )
            return board

        elif op == "delivery-check-abort":
            node = _get_node(board, options.get("node", ""))
            if node.get("kind") not in {"work", "integrate"}:
                raise BoardError(4, "delivery-check-abort requires a work/integrate node")
            dc = node.get("delivery_check")
            if not isinstance(dc, dict):
                raise BoardError(
                    4, "delivery_check_not_pending: node does not have a delivery_check record"
                )
            t_journal_path = _gate_transition_journal_path(
                root, op, task, node["id"], node["attempt"]
            )
            is_crash_recovery = (
                dc.get("verdict") == "aborted"
                and bool(dc.get("aborted_at"))
                and receipt_path is not None
                and _chain_status(receipt_path, _board_bytes(root, board)) != "ok"
                and os.path.isfile(t_journal_path)
            )
            is_stale_recovery = False
            stale_reason: str | None = None
            explicit_revoke_requested = False
            if is_crash_recovery:
                pass
            elif dc.get("verdict") in {"pending_confirm", "pending_release"}:
                pass
            elif dc.get("verdict") == "pass":
                dc_ok, stale_reason = _delivery_check_status(root, board, node)
                if dc_ok:
                    explicit_revoke_requested = bool(options.get("revoke")) or (
                        isinstance(options.get("reason"), str) and bool(options.get("reason").strip())
                    )
                    if not explicit_revoke_requested:
                        raise BoardError(
                            4,
                            "delivery_check_not_pending: only pending_confirm, pending_release, stale, or explicitly revoked delivery_check can be aborted",
                        )
                is_stale_recovery = True
            else:
                raise BoardError(
                    4, "delivery_check_not_pending: only pending_confirm, pending_release, or stale delivery_check can be aborted"
                )
            supervisor_session = options.get("supervisor_session")
            if not isinstance(supervisor_session, str) or not supervisor_session.strip():
                raise BoardError(2, "--supervisor-session must not be empty")
            supervisor_session = supervisor_session.strip()
            bound_session, secret, launch_meta = _resolve_supervisor_authority(root, board, at)
            if supervisor_session != bound_session:
                raise BoardError(4, "supervisor_session_mismatch: session is not the bound supervisor")
            request_id_cli = options.get("request_id")
            if not isinstance(request_id_cli, str) or request_id_cli.strip() != dc.get("request_id"):
                raise BoardError(4, "abort_request_id_mismatch: --request-id does not match delivery_check")
            reason = options.get("reason") or stale_reason or "aborted"
            if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 120:
                raise BoardError(4, "--reason must be a non-empty string <= 120 chars")

            proof, _, intake_at = _read_proof_from_channel(
                bool(options.get("supervisor_proof_stdin")),
                options.get("supervisor_proof_pipe"),
                launch_meta,
            )
            _verify_proof_signature(proof, secret)
            request_id = _verify_supervisor_proof_envelope(
                proof,
                expected_op="delivery-check-abort",
                bound_session=bound_session,
                root=root,
                task_id=task,
                node=node,
                at=intake_at,
                expected_revision=None if is_crash_recovery else board["revision"],
                expected_request_id=str(dc.get("request_id") or ""),
                cli_request_id=request_id_cli,
            )
            _assert_proof_not_expired(proof)

            gate_path = _gate_confirm_path(root, task, node["id"], node["attempt"])
            journal_path = _gate_confirm_journal_path(root, task, node["id"], node["attempt"])

            if is_crash_recovery:
                t_journal = _read_json(t_journal_path, "delivery abort recovery journal")
                if not isinstance(t_journal, dict):
                    raise BoardError(
                        4, "delivery_abort_journal_invalid: recovery journal must be an object"
                    )
                _verify_proof_signature(t_journal, secret)
                if (
                    t_journal.get("op") != "delivery-check-abort"
                    or t_journal.get("state") != "in_progress"
                    or t_journal.get("task_id") != task
                    or t_journal.get("node_id") != node["id"]
                    or t_journal.get("attempt") != node["attempt"]
                    or t_journal.get("request_id") != request_id
                    or t_journal.get("supervisor_session") != bound_session
                    or t_journal.get("prior_revision") != board["revision"] - 1
                    or t_journal.get("target_revision") != board["revision"]
                    or t_journal.get("target_receipt_op") != "delivery-check-abort"
                    or t_journal.get("target_receipt_revision") != board["revision"]
                ):
                    raise BoardError(
                        4, "delivery_abort_journal_mismatch: recovery journal binding mismatch"
                    )
                current_board_bytes = _board_bytes(root, board)
                current_digest = hashlib.sha256(current_board_bytes).hexdigest()
                if current_digest != t_journal.get("intended_board_digest"):
                    raise BoardError(
                        4,
                        "delivery_abort_journal_mismatch: current board bytes do not match intended digest",
                    )
                proof_rev = proof.get("expected_revision")
                if proof_rev not in {board["revision"], board["revision"] - 1}:
                    raise BoardError(4, "supervisor_proof_invalid: expected_revision missing or mismatch")
                if proof_rev == board["revision"] - 1 and proof.get("nonce") != t_journal.get("op_nonce"):
                    raise BoardError(4, "supervisor_proof_invalid: expected_revision mismatch")

                if receipt_path is not None:
                    prior_receipts = _read_receipts(receipt_path)
                    if not prior_receipts:
                        raise BoardError(4, "delivery_abort_journal_mismatch: receipt chain missing")
                    tip = prior_receipts[-1]
                    tip_matches_prior = (
                        tip.get("revision") == t_journal.get("prior_revision")
                        and tip.get("board_digest") == t_journal.get("prior_receipt_tip")
                    )
                    tip_already_recorded = (
                        tip.get("revision") == board["revision"]
                        and tip.get("op") == "delivery-check-abort"
                        and tip.get("board_digest") == current_digest
                    )
                    if not (tip_matches_prior or tip_already_recorded):
                        raise BoardError(
                            4,
                            "delivery_abort_journal_mismatch: receipt tip does not match journal prior_receipt_tip",
                        )

                if t_journal.get("expect_gate"):
                    if not os.path.isfile(gate_path):
                        raise BoardError(4, "delivery_confirm_gate_missing: isolated confirm gate not found")
                    gate = _read_json(gate_path, "delivery confirm gate")
                    if (
                        not isinstance(gate, dict)
                        or gate.get("task_id") != task
                        or gate.get("node_id") != node["id"]
                        or gate.get("attempt") != node["attempt"]
                        or gate.get("request_id") != request_id
                        or gate.get("supervisor_session") != bound_session
                    ):
                        raise BoardError(4, "delivery_confirm_gate_mismatch: gate binding mismatch")

                cleanup_nonce = t_journal.get("cleanup_nonce")
                if t_journal.get("expect_confirm_journal"):
                    if not os.path.isfile(journal_path):
                        raise BoardError(4, "delivery_confirm_journal_missing: confirmation journal not found")
                    c_journal = _read_json(journal_path, "delivery confirm journal")
                    if not isinstance(c_journal, dict):
                        raise BoardError(4, "delivery_confirm_journal_invalid: journal must be an object")
                    _verify_proof_signature(c_journal, secret)
                    if (
                        c_journal.get("op") != "delivery-check-confirm"
                        or c_journal.get("state") != "in_progress"
                        or c_journal.get("task_id") != task
                        or c_journal.get("node_id") != node["id"]
                        or c_journal.get("attempt") != node["attempt"]
                        or c_journal.get("request_id") != request_id
                        or c_journal.get("supervisor_session") != bound_session
                        or c_journal.get("cleanup_nonce") != cleanup_nonce
                    ):
                        raise BoardError(4, "delivery_confirm_journal_mismatch: journal binding mismatch")

                orig_nonce = t_journal.get("op_nonce")
                if not isinstance(orig_nonce, str) or not orig_nonce.strip():
                    raise BoardError(4, "delivery_abort_journal_mismatch: missing op_nonce")
                orig_nonce_path = _nonce_file_path(root, orig_nonce)
                if not os.path.isfile(orig_nonce_path):
                    raise BoardError(4, "delivery_abort_journal_mismatch: op_nonce record missing")
                orig_nonce_rec = _read_json(orig_nonce_path, "nonce record")
                if not (
                    isinstance(orig_nonce_rec, dict)
                    and orig_nonce_rec.get("state") == "in_progress"
                    and orig_nonce_rec.get("op") == "delivery-check-abort"
                    and orig_nonce_rec.get("task_id") == task
                    and orig_nonce_rec.get("node_id") == node["id"]
                    and orig_nonce_rec.get("attempt") == node["attempt"]
                    and orig_nonce_rec.get("request_id") == request_id
                    and orig_nonce_rec.get("pending_revision") == t_journal.get("prior_revision")
                ):
                    raise BoardError(4, "delivery_abort_journal_mismatch: op_nonce record invalid")

                retry_nonce_path: str | None = None
                if proof.get("nonce") == orig_nonce:
                    _consume_nonce(
                        root,
                        orig_nonce,
                        op="delivery-check-abort",
                        task_id=task,
                        node_id=node["id"],
                        request_id=request_id,
                        at=at,
                        attempt=node["attempt"],
                        pending_revision=t_journal.get("prior_revision"),
                        state="in_progress",
                        allow_in_progress_recovery=True,
                    )
                else:
                    retry_nonce_path, _ = _consume_nonce(
                        root,
                        proof.get("nonce"),
                        op="delivery-check-abort",
                        task_id=task,
                        node_id=node["id"],
                        request_id=request_id,
                        at=at,
                        attempt=node["attempt"],
                        pending_revision=board["revision"],
                        state="in_progress",
                    )

                try:
                    if receipt_path is not None and _chain_status(receipt_path, current_board_bytes) != "ok":
                        _append_receipt(receipt_path, at, op, board["revision"], current_board_bytes)
                except Exception:
                    if retry_nonce_path:
                        _rollback_nonce(retry_nonce_path)
                    raise

                _finalize_nonce(orig_nonce_path)
                if retry_nonce_path:
                    _finalize_nonce(retry_nonce_path)
                if cleanup_nonce:
                    try:
                        c_nonce_path = _nonce_file_path(root, cleanup_nonce)
                        if os.path.isfile(c_nonce_path):
                            _finalize_nonce(c_nonce_path)
                    except BoardError:
                        pass
                if os.path.exists(journal_path):
                    _remove_gate_confirm(journal_path)
                if os.path.exists(gate_path):
                    _remove_gate_confirm(gate_path)
                _remove_gate_confirm(t_journal_path)

                if t_journal.get("is_stale_recovery"):
                    _append_gate_event(
                        root,
                        "delivery_check_invalidated",
                        task_id=task,
                        node_id=node["id"],
                        attempt=node["attempt"],
                        request_id=dc["request_id"],
                        reason=dc.get("abort_reason") or reason.strip(),
                        rework=bool(t_journal.get("rework")),
                    )
                _append_gate_event(
                    root,
                    "delivery_check_aborted",
                    task_id=task,
                    node_id=node["id"],
                    attempt=node["attempt"],
                    request_id=dc["request_id"],
                    reason=dc.get("abort_reason") or reason.strip(),
                )
                return board

            prev_board_bytes = _board_bytes(root, board)
            prior_revision = board["revision"]
            prior_board_digest = hashlib.sha256(prev_board_bytes).hexdigest()
            prior_receipts = _read_receipts(receipt_path) if receipt_path is not None else None
            prior_receipt_tip = (
                prior_receipts[-1].get("board_digest") if prior_receipts else None
            )

            expect_gate = os.path.isfile(gate_path)
            expect_confirm_journal = os.path.isfile(journal_path)
            cleanup_nonce: str | None = None
            if expect_confirm_journal:
                try:
                    c_journal_data = _read_json(journal_path, "delivery confirm journal")
                    if isinstance(c_journal_data, dict):
                        cn_val = c_journal_data.get("cleanup_nonce")
                        if isinstance(cn_val, str) and cn_val.strip():
                            cleanup_nonce = cn_val.strip()
                except BoardError:
                    pass

            dc.pop("confirmed_at", None)
            dc.pop("released_at", None)
            dc["verdict"] = "aborted"
            dc["aborted_at"] = at
            dc["abort_reason"] = reason.strip()
            node["updated_at"] = at

            if is_stale_recovery:
                for rev_node in board.get("nodes", []):
                    if (
                        rev_node.get("kind") == "review"
                        and rev_node.get("reviews") == node["id"]
                        and rev_node.get("status") == "running"
                    ):
                        rev_node["status"] = "pending"
                        if isinstance(rev_node.get("review"), dict):
                            rev_node["review"]["attempt"] = None
                        rev_node["updated_at"] = at
                if options.get("rework"):
                    node["status"] = "rework"
                    node["result"] = None

            _finish_mutation(
                board,
                op,
                f"node={node['id']} request_id={dc['request_id']} verdict=aborted",
                at,
                project=root,
            )
            intended_board_digest = hashlib.sha256(_canonical_bytes(board)).hexdigest()

            abort_nonce_path, _ = _consume_nonce(
                root,
                proof.get("nonce"),
                op="delivery-check-abort",
                task_id=task,
                node_id=node["id"],
                request_id=request_id,
                at=at,
                attempt=node["attempt"],
                pending_revision=prior_revision,
                state="in_progress",
                allow_in_progress_recovery=True,
            )
            t_journal_record = _sign_record(
                {
                    "schema": 1,
                    "op": "delivery-check-abort",
                    "state": "in_progress",
                    "task_id": task,
                    "node_id": node["id"],
                    "attempt": node["attempt"],
                    "request_id": request_id,
                    "supervisor_session": bound_session,
                    "prior_revision": prior_revision,
                    "target_revision": board["revision"],
                    "prior_board_digest": prior_board_digest,
                    "intended_board_digest": intended_board_digest,
                    "prior_receipt_tip": prior_receipt_tip,
                    "target_receipt_op": "delivery-check-abort",
                    "target_receipt_revision": board["revision"],
                    "op_nonce": proof.get("nonce"),
                    "cleanup_nonce": cleanup_nonce,
                    "expect_gate": expect_gate,
                    "expect_confirm_journal": expect_confirm_journal,
                    "gate_path": os.path.relpath(gate_path, root) if expect_gate else None,
                    "confirm_journal_path": os.path.relpath(journal_path, root)
                    if expect_confirm_journal
                    else None,
                    "is_stale_recovery": bool(is_stale_recovery),
                    "rework": bool(options.get("rework")),
                    "authorized_at": at,
                },
                secret,
            )
            _write_gate_confirm(t_journal_path, t_journal_record)

            wrote_board = False
            rollback_ok = True
            try:
                data = write_board(root, board)
                wrote_board = True
                if receipt_path is not None:
                    _append_receipt(receipt_path, at, op, board["revision"], data)
            except Exception:
                if wrote_board:
                    rollback_ok = False
                    try:
                        tmp = board_path + ".rollback.tmp"
                        with open(tmp, "wb") as handle:
                            handle.write(prev_board_bytes)
                            handle.flush()
                            os.fsync(handle.fileno())
                        os.replace(tmp, board_path)
                        rollback_ok = True
                    except OSError:
                        pass
                if rollback_ok:
                    try:
                        _remove_gate_confirm(t_journal_path)
                    except BoardError:
                        pass
                    _rollback_nonce(abort_nonce_path)
                # Gate, journal, recovery journal, and prior cleanup nonce remain preserved
                # when rollback fails so a later authenticated retry can recover.
                raise

            _finalize_nonce(abort_nonce_path)
            if os.path.exists(journal_path):
                if cleanup_nonce:
                    try:
                        j_nonce_path = _nonce_file_path(root, cleanup_nonce)
                        if os.path.isfile(j_nonce_path):
                            _finalize_nonce(j_nonce_path)
                    except BoardError:
                        pass
                _remove_gate_confirm(journal_path)
            if os.path.exists(gate_path):
                _remove_gate_confirm(gate_path)
            _remove_gate_confirm(t_journal_path)

            if is_stale_recovery:
                _append_gate_event(
                    root,
                    "delivery_check_invalidated",
                    task_id=task,
                    node_id=node["id"],
                    attempt=node["attempt"],
                    request_id=dc["request_id"],
                    reason=dc["abort_reason"],
                    rework=bool(options.get("rework")),
                )

            _append_gate_event(
                root,
                "delivery_check_aborted",
                task_id=task,
                node_id=node["id"],
                attempt=node["attempt"],
                request_id=dc["request_id"],
                reason=dc["abort_reason"],
            )
            return board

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
            if not _i7_ready(board, project=root) or any(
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

    dcc = subparsers.add_parser(
        "delivery-check-confirm",
        help="Verify cleanup proof, record ineligible pending_release, and preserve gate/journal.",
    )
    _add_common(dcc, mutating=True, receipts_required=True)
    dcc.add_argument("--node", required=True)
    dcc.add_argument("--supervisor-session", required=True)
    dcc.add_argument("--request-id", default=None)
    dcc_proof = dcc.add_mutually_exclusive_group(required=True)
    dcc_proof.add_argument("--supervisor-proof-stdin", action="store_true")
    dcc_proof.add_argument("--supervisor-proof-pipe", default=None)

    dcr = subparsers.add_parser(
        "delivery-check-release",
        help="Verify host release attestation and promote pending_release to pass.",
    )
    _add_common(dcr, mutating=True, receipts_required=True)
    dcr.add_argument("--node", required=True)
    dcr.add_argument("--supervisor-session", required=True)
    dcr.add_argument("--request-id", default=None)
    dcr_proof = dcr.add_mutually_exclusive_group(required=True)
    dcr_proof.add_argument("--supervisor-proof-stdin", action="store_true")
    dcr_proof.add_argument("--supervisor-proof-pipe", default=None)

    dca = subparsers.add_parser(
        "delivery-check-abort",
        help="Abort pending_confirm/pending_release or revoke pass durably before gate cleanup.",
    )
    _add_common(dca, mutating=True, receipts_required=True)
    dca.add_argument("--node", required=True)
    dca.add_argument("--supervisor-session", required=True)
    dca.add_argument("--request-id", required=True)
    dca.add_argument("--reason", default=None)
    dca.add_argument("--rework", action="store_true")
    dca.add_argument("--revoke", action="store_true")
    dca_proof = dca.add_mutually_exclusive_group(required=True)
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
            _validate_invariants(board, project=project)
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

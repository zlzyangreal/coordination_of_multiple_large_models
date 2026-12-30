#!/usr/bin/env python3
"""Multi-model interruption recovery and idempotent reconciliation engine (WP3)."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import agent_sessions  # noqa: E402
import antigravity_local as ag  # noqa: E402
import authority  # noqa: E402
import gate_common  # noqa: E402
import orchestration  # noqa: E402
import run_gemini  # noqa: E402
import run_gpt  # noqa: E402
import validate_result  # noqa: E402

SCHEMA = 1
PRODUCTION_OWNER = "gemini"
REVIEW_OWNER = "gpt"
VALID_TERMINATION_PROOFS = frozenset(
    {"never_sent", "remote_terminated", "remote_cancelled_confirmed"}
)
TERMINAL_RECOVER_STATUSES = frozenset({"completed", "blocked"})
DEFAULT_ROLLOUT_SEARCH_TIMEOUT = 2.0
DEFAULT_LOCK_TIMEOUT = 5.0
STALE_EMPTY_LOCK_GRACE_SECONDS = 1.0
_GPT_SUCCESS_TERMINAL_KINDS = frozenset({"turn.completed", "turn_completed", "task_complete"})
_GPT_FAILURE_TERMINAL_KINDS = frozenset(
    {"turn.failed", "turn.aborted", "turn_failed", "turn_aborted", "error"}
)


class RecoveryError(Exception):
    """Structured fail-closed error raised during recovery or reconciliation."""

    def __init__(self, code: str, message: str, detail: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}


class RecoveryLockError(RecoveryError):
    """Raised when the workflow-wide recover.lock cannot be acquired."""


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _atomic_write_text(path: str | Path, text: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _atomic_write_json(path: str | Path, data: Any) -> None:
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _read_json(path: str | Path) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise RecoveryError("corrupt_json", f"{path} is not a JSON object")
    return data


def dispatch_root(project: str | os.PathLike[str]) -> Path:
    return Path(os.path.abspath(project)) / "_work" / "dispatch"


def recover_lock_path(project: str | os.PathLike[str]) -> Path:
    return dispatch_root(project) / "recover.lock"


def recover_state_path(project: str | os.PathLike[str], task_id: str) -> Path:
    return dispatch_root(project) / str(task_id) / "recover_state.json"


def _runner_pid_path(project: str | os.PathLike[str], task_id: str, node_id: str) -> Path:
    return dispatch_root(project) / str(task_id) / f"{node_id}.runner.json"


def _review_dispatch_map_path(project: str | os.PathLike[str], task_id: str, review_node_id: str) -> Path:
    return dispatch_root(project) / str(task_id) / f"{review_node_id}.review_dispatch.json"


def _load_review_dispatch_map(
    project: str | os.PathLike[str], task_id: str, review_node_id: str
) -> dict[str, Any] | None:
    mpath = _review_dispatch_map_path(project, task_id, review_node_id)
    if not mpath.is_file():
        return None
    try:
        return _read_json(mpath)
    except Exception:  # noqa: BLE001
        return None


def _persist_review_dispatch_inputs(
    project: str | os.PathLike[str],
    task_id: str,
    review_node_id: str,
    payload: dict[str, Any],
) -> Path:
    """Persist immutable recovery inputs and review->producer mapping before GPT dispatch."""
    mpath = _review_dispatch_map_path(project, task_id, review_node_id)
    if mpath.is_file():
        try:
            existing = _read_json(mpath)
            if (
                existing.get("request_id") == payload.get("request_id")
                and existing.get("attempt") == payload.get("attempt")
                and existing.get("producer_node_id") == payload.get("producer_node_id")
                and existing.get("intent_key") == payload.get("intent_key")
                and existing.get("intent_path") == payload.get("intent_path")
            ):
                return mpath
        except Exception:  # noqa: BLE001
            pass
    _atomic_write_json(mpath, payload)
    return mpath


def _read_launched_runner_record(
    project: str | os.PathLike[str],
    task_id: str,
    node: dict[str, Any],
    *,
    is_pid_alive_fn: Callable[[Any], bool] | None = None,
) -> dict[str, Any] | None:
    """Inspect launched runner metadata for node/attempt, including alive status and log tail."""
    rpath = _runner_pid_path(project, task_id, str(node.get("id") or ""))
    if not rpath.is_file():
        return None
    try:
        info = _read_json(rpath)
    except Exception:  # noqa: BLE001
        return None
    if info.get("attempt") is not None and node.get("attempt") is not None:
        try:
            if int(info["attempt"]) != int(node["attempt"]):
                return None
        except (TypeError, ValueError):
            return None
    pid = info.get("pid")
    alive = False
    if isinstance(pid, int) and pid > 0:
        alive_fn = is_pid_alive_fn or run_gpt.is_pid_alive
        alive = bool(alive_fn(pid))
    tail = ""
    log_path = info.get("log_path")
    if not alive and isinstance(log_path, str) and os.path.isfile(log_path):
        try:
            tail = Path(log_path).read_text(encoding="utf-8", errors="replace").strip()[-240:]
        except OSError:
            pass
    return {**info, "alive": alive, "log_tail": tail}


def _is_launched_runner_alive(
    project: str | os.PathLike[str],
    task_id: str,
    node: dict[str, Any],
    *,
    is_pid_alive_fn: Callable[[Any], bool] | None = None,
) -> bool:
    """Return True if a background runner launched by recovery for this node/attempt is still alive."""
    rec = _read_launched_runner_record(project, task_id, node, is_pid_alive_fn=is_pid_alive_fn)
    return bool(rec and rec.get("alive"))


def _try_reclaim_stale_lock(
    lpath: Path,
    is_pid_alive_fn: Callable[[Any], bool] | None = None,
) -> bool:
    """Reclaim recover.lock if its owning PID is dead or the lock is stale/corrupt."""
    try:
        raw = lpath.read_text(encoding="utf-8")
        stat = lpath.stat()
    except OSError:
        return False

    reclaimable = False
    if not raw.strip():
        if (time.time() - stat.st_mtime) >= STALE_EMPTY_LOCK_GRACE_SECONDS:
            reclaimable = True
    else:
        try:
            info = json.loads(raw)
        except ValueError:
            if (time.time() - stat.st_mtime) >= STALE_EMPTY_LOCK_GRACE_SECONDS:
                reclaimable = True
        else:
            if isinstance(info, dict):
                pid = info.get("pid")
                alive_fn = is_pid_alive_fn or run_gpt.is_pid_alive
                if isinstance(pid, int) and pid > 0 and not alive_fn(pid):
                    reclaimable = True
            elif (time.time() - stat.st_mtime) >= STALE_EMPTY_LOCK_GRACE_SECONDS:
                reclaimable = True

    if not reclaimable:
        return False

    # Only unlink if content did not change under us.
    try:
        if lpath.read_text(encoding="utf-8") != raw:
            return False
        lpath.unlink()
        return True
    except OSError:
        return False


@contextlib.contextmanager
def acquire_recover_lock(
    project: str | os.PathLike[str],
    timeout: float = DEFAULT_LOCK_TIMEOUT,
    *,
    is_pid_alive_fn: Callable[[Any], bool] | None = None,
):
    """Acquire crash-safe, reclaimable workflow recovery lock; fail-closed if held by live process."""
    lpath = recover_lock_path(project)
    lpath.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.0, float(timeout))
    token = uuid.uuid4().hex
    payload = json.dumps({"pid": os.getpid(), "at": _now_iso(), "token": token}, ensure_ascii=False)
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lpath), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, payload.encode("utf-8"))
            os.fsync(fd)
            os.close(fd)
            fd = None
            break
        except FileExistsError:
            if _try_reclaim_stale_lock(lpath, is_pid_alive_fn=is_pid_alive_fn):
                continue
            if time.monotonic() >= deadline:
                raise RecoveryLockError(
                    "already_in_progress",
                    f"recovery lock is already held: {lpath}",
                    {"lock_path": str(lpath)},
                )
            time.sleep(0.05)
    try:
        yield lpath
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            if lpath.is_file():
                current = lpath.read_text(encoding="utf-8")
                if token in current:
                    lpath.unlink()
        except OSError:
            pass


def _scan_gemini_transcripts_by_nonce(
    runtime: dict[str, Any] | None,
    nonce: str,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Scan local Gemini transcripts to detect ambiguity and verify nonce/request binding."""
    if not isinstance(runtime, dict) or not runtime.get("transcript_root"):
        return {"checked": False}
    troot = Path(runtime["transcript_root"])
    if not troot.is_dir():
        return {"checked": True, "matches": []}

    matches: list[dict[str, Any]] = []
    for path in sorted(troot.glob("*/.system_generated/logs/transcript_full.jsonl")):
        cid = path.parent.parent.parent.name
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if nonce.encode("utf-8") not in raw:
            continue
        nonce_in_input = False
        req_matched = not bool(request_id)
        for line in raw.splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if obj.get("type") == "USER_INPUT":
                content = str(obj.get("content") or "")
                if nonce in content:
                    nonce_in_input = True
                    if request_id and request_id in content:
                        req_matched = True
        if nonce_in_input:
            matches.append({
                "conversation_id": cid,
                "transcript_path": str(path),
                "request_matched": req_matched,
            })
    return {"checked": True, "matches": matches}


def _verify_gemini_transcript_binding(
    info: dict[str, Any],
    nonce: str | None,
    request_id: str | None,
) -> tuple[bool, str | None]:
    """Verify that inspected Gemini conversation matches expected nonce/request_id when available."""
    if info.get("ok") is False or info.get("error"):
        return False, str(info.get("error") or "inspect_conversation_failed")
    if info.get("nonce_matched") is False:
        return False, "gemini_nonce_mismatch"
    if request_id and info.get("request_id") and str(info.get("request_id")) != str(request_id):
        return False, "gemini_request_id_mismatch"
    tpath = info.get("transcript_path")
    if tpath and os.path.isfile(str(tpath)) and (nonce or request_id):
        try:
            raw = Path(str(tpath)).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return True, None
        if nonce and nonce not in raw:
            return False, "gemini_transcript_nonce_missing"
        if request_id and request_id not in raw:
            return False, "gemini_transcript_request_missing"
    return True, None


def _reconcile_gemini_intent(
    existing: dict[str, Any],
    *,
    runtime: dict[str, Any] | None = None,
    gemini_client: Any = None,
    inspect_fn: Callable[..., dict[str, Any]] | None = None,
    find_by_nonce_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Bounded reconciliation for a Gemini dispatch intent (no duplicate creation)."""
    phase = existing.get("phase")
    cid = existing.get("remote_session_id")
    nonce = existing.get("binding_nonce")
    req_id = existing.get("request_id")
    submitted = bool(existing.get("submitted_attempt"))

    if phase == "recorded":
        return {
            "classification": "done",
            "termination_proof": existing.get("termination_proof") or "remote_terminated",
            "recovered_session_id": cid,
            "recovered_rollout_path": None,
            "code": None,
            "reason": None,
            "intent_updated": False,
        }

    # Positively established pre-submit state ONLY: phase == "claimed" with no remote handle and not submitted.
    if phase == "claimed" and not cid and not submitted:
        return {
            "classification": "never_sent",
            "termination_proof": "never_sent",
            "recovered_session_id": None,
            "recovered_rollout_path": None,
            "code": None,
            "reason": None,
            "intent_updated": False,
        }

    intent_updated = False
    discovered_from_lookup = False
    if not cid and (phase in ("submitting", "failed", "interrupted", "dispatched") or submitted):
        if not nonce or not req_id:
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": None,
                "recovered_rollout_path": None,
                "code": "ambiguous_submission",
                "reason": "intent lacks remote_session_id and binding_nonce/request_id for reconciliation",
                "intent_updated": False,
            }
        lookup = find_by_nonce_fn or ag.find_conversation_by_nonce
        if runtime is None and find_by_nonce_fn is None:
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": None,
                "recovered_rollout_path": None,
                "code": "reconcile_error",
                "reason": "gemini runtime unavailable for bounded nonce reconciliation",
                "intent_updated": False,
            }
        if find_by_nonce_fn is None:
            scan = _scan_gemini_transcripts_by_nonce(runtime, str(nonce), request_id=str(req_id))
            matches = scan.get("matches") or []
            if len(matches) > 1:
                return {
                    "classification": "blocked",
                    "termination_proof": None,
                    "recovered_session_id": None,
                    "recovered_rollout_path": None,
                    "code": "unknown",
                    "reason": "multiple gemini conversations matched binding_nonce",
                    "intent_updated": False,
                }
            if len(matches) == 1 and not matches[0].get("request_matched"):
                return {
                    "classification": "blocked",
                    "termination_proof": None,
                    "recovered_session_id": None,
                    "recovered_rollout_path": None,
                    "code": "ambiguous_submission",
                    "reason": f"gemini transcript matched nonce but not request_id {req_id}",
                    "intent_updated": False,
                }
        try:
            found = lookup(runtime, nonce, client=gemini_client)
        except Exception as exc:  # noqa: BLE001
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": None,
                "recovered_rollout_path": None,
                "code": "reconcile_error",
                "reason": f"gemini nonce lookup failed: {exc}",
                "intent_updated": False,
            }
        if found.get("ambiguous"):
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": None,
                "recovered_rollout_path": None,
                "code": "unknown",
                "reason": "multiple gemini conversations matched binding_nonce",
                "intent_updated": False,
            }
        if not found.get("found") or not found.get("conversation_id"):
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": None,
                "recovered_rollout_path": None,
                "code": "ambiguous_submission",
                "reason": "intent has no handle and no unique matching conversation was found",
                "intent_updated": False,
            }
        if found.get("request_id") and str(found["request_id"]) != str(req_id):
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": None,
                "recovered_rollout_path": None,
                "code": "ambiguous_submission",
                "reason": f"matched conversation request_id {found['request_id']!r} != {req_id!r}",
                "intent_updated": False,
            }
        cid = found["conversation_id"]
        discovered_from_lookup = True

    if cid:
        inspector = inspect_fn or ag.inspect_conversation
        if runtime is None and inspect_fn is None:
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": cid if not discovered_from_lookup else None,
                "recovered_rollout_path": None,
                "code": "reconcile_error",
                "reason": "gemini runtime unavailable for GetConversation inspection",
                "intent_updated": False,
            }
        try:
            info = inspector(runtime, gemini_client, cid, nonce=nonce)
        except Exception as exc:  # noqa: BLE001
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": cid if not discovered_from_lookup else None,
                "recovered_rollout_path": None,
                "code": "reconcile_error",
                "reason": f"GetConversation failed for {cid}: {exc}",
                "intent_updated": False,
            }

        bind_ok, bind_err = _verify_gemini_transcript_binding(info, nonce, req_id)
        if not bind_ok:
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": cid if not discovered_from_lookup else None,
                "recovered_rollout_path": None,
                "code": "reconcile_error",
                "reason": f"gemini binding verification failed for {cid}: {bind_err}",
                "intent_updated": False,
            }

        # Persist recovered handle only after GetConversation & binding succeeded.
        if discovered_from_lookup:
            existing["remote_session_id"] = cid
            if existing.get("phase") == "submitting":
                existing["phase"] = "dispatched"
            intent_updated = True

        run_state = info.get("run_state") or ""
        if run_state == "RUN_STATE_CANCELLED":
            return {
                "classification": "interrupted",
                "termination_proof": "remote_cancelled_confirmed",
                "recovered_session_id": cid,
                "recovered_rollout_path": None,
                "code": None,
                "reason": None,
                "intent_updated": intent_updated,
            }
        if run_state == "RUN_STATE_FAILED":
            return {
                "classification": "interrupted",
                "termination_proof": "remote_terminated",
                "recovered_session_id": cid,
                "recovered_rollout_path": None,
                "code": None,
                "reason": None,
                "intent_updated": intent_updated,
            }
        if run_state == "RUN_STATE_IDLE":
            if info.get("transcript_ready"):
                return {
                    "classification": "completed",
                    "termination_proof": "remote_terminated",
                    "recovered_session_id": cid,
                    "recovered_rollout_path": None,
                    "code": None,
                    "reason": None,
                    "intent_updated": intent_updated,
                }
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": cid,
                "recovered_rollout_path": None,
                "code": "transcript_incomplete",
                "reason": f"conversation {cid} is RUN_STATE_IDLE but transcript_full.jsonl is incomplete",
                "intent_updated": intent_updated,
            }
        if run_state == "RUN_STATE_CANCELLING":
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": cid,
                "recovered_rollout_path": None,
                "code": "cancel_in_progress",
                "reason": f"conversation {cid} is still in RUN_STATE_CANCELLING",
                "intent_updated": intent_updated,
            }
        if run_state == "RUN_STATE_RUNNING":
            return {
                "classification": "running",
                "termination_proof": None,
                "recovered_session_id": cid,
                "recovered_rollout_path": None,
                "code": "remote_still_active",
                "reason": f"conversation {cid} is RUN_STATE_RUNNING",
                "intent_updated": intent_updated,
            }
        return {
            "classification": "blocked",
            "termination_proof": None,
            "recovered_session_id": cid,
            "recovered_rollout_path": None,
            "code": "reconcile_error",
            "reason": f"unrecognized run_state {run_state!r} for {cid}",
            "intent_updated": intent_updated,
        }

    return {
        "classification": "blocked",
        "termination_proof": None,
        "recovered_session_id": None,
        "recovered_rollout_path": None,
        "code": "ambiguous_submission",
        "reason": f"cannot prove state for gemini phase={phase!r}",
        "intent_updated": intent_updated,
    }


def _reconcile_gpt_intent(
    existing: dict[str, Any],
    *,
    rollout_search_timeout: float = DEFAULT_ROLLOUT_SEARCH_TIMEOUT,
    find_rollout_by_nonce_fn: Callable[..., dict[str, Any]] | None = None,
    inspect_rollout_fn: Callable[..., dict[str, Any]] | None = None,
    is_pid_alive_fn: Callable[[Any], bool] | None = None,
) -> dict[str, Any]:
    """Bounded reconciliation for a GPT (Codex) dispatch intent."""
    phase = existing.get("phase")
    tid = existing.get("remote_session_id")
    nonce = existing.get("binding_nonce")
    req_id = existing.get("request_id")
    submitted = bool(existing.get("submitted_attempt"))
    pid = existing.get("pid")
    pid_alive = (is_pid_alive_fn or run_gpt.is_pid_alive)(pid) if pid else False

    if phase == "recorded":
        return {
            "classification": "done",
            "termination_proof": existing.get("termination_proof") or "remote_terminated",
            "recovered_session_id": tid,
            "recovered_rollout_path": existing.get("rollout_path"),
            "code": None,
            "reason": None,
            "intent_updated": False,
        }

    if pid_alive:
        return {
            "classification": "running",
            "termination_proof": None,
            "recovered_session_id": tid,
            "recovered_rollout_path": existing.get("rollout_path"),
            "code": "remote_still_active",
            "reason": f"codex process pid={pid} is still alive",
            "intent_updated": False,
        }

    # Positively established pre-submit state ONLY: phase == "claimed" with no handle and not submitted.
    if phase == "claimed" and not tid and not submitted:
        return {
            "classification": "never_sent",
            "termination_proof": "never_sent",
            "recovered_session_id": None,
            "recovered_rollout_path": None,
            "code": None,
            "reason": None,
            "intent_updated": False,
        }

    intent_updated = False
    if not tid and (phase in ("submitting", "failed", "interrupted", "dispatched") or submitted):
        if not nonce or not req_id:
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": None,
                "recovered_rollout_path": None,
                "code": "ambiguous_submission",
                "reason": "gpt intent lacks remote_session_id and binding_nonce/request_id",
                "intent_updated": False,
            }
        search = find_rollout_by_nonce_fn or run_gpt.find_rollout_by_nonce
        found = search(nonce, request_id=req_id, timeout=rollout_search_timeout)
        if found.get("ambiguous"):
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": None,
                "recovered_rollout_path": None,
                "code": "unknown",
                "reason": f"multiple rollouts matched binding_nonce for {req_id}",
                "intent_updated": False,
            }
        if not found.get("found") or not found.get("thread_id"):
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": None,
                "recovered_rollout_path": None,
                "code": "ambiguous_submission",
                "reason": f"codex rollout lookup timed out with no matching record for {req_id}",
                "intent_updated": False,
            }
        prior_rpath = existing.get("rollout_path")
        found_rpath = found.get("rollout_path")
        if prior_rpath and found_rpath and os.path.abspath(str(prior_rpath)) != os.path.abspath(str(found_rpath)):
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": None,
                "recovered_rollout_path": None,
                "code": "reconcile_error",
                "reason": f"found rollout_path {found_rpath!r} != recorded {prior_rpath!r}",
                "intent_updated": False,
            }
        tid = found["thread_id"]
        existing["remote_session_id"] = tid
        if found_rpath:
            existing["rollout_path"] = found_rpath
        if existing.get("rollout_offset") is None:
            existing["rollout_offset"] = 0
        if existing.get("phase") == "submitting":
            existing["phase"] = "dispatched"
        intent_updated = True

    if tid:
        rpath = existing.get("rollout_path") or run_gpt.find_rollout(tid)
        raw_offset = existing.get("rollout_offset")
        if raw_offset is None:
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": tid,
                "recovered_rollout_path": rpath,
                "code": "reconcile_error",
                "reason": f"GPT turn {req_id} (thread={tid}) lacks rollout_offset boundary",
                "intent_updated": intent_updated,
            }
        try:
            roffset = int(raw_offset)
        except (TypeError, ValueError):
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": tid,
                "recovered_rollout_path": rpath,
                "code": "reconcile_error",
                "reason": f"invalid rollout_offset {raw_offset!r} for {req_id}",
                "intent_updated": intent_updated,
            }
        if roffset < 0 or not rpath or not os.path.isfile(str(rpath)):
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": tid,
                "recovered_rollout_path": rpath,
                "code": "reconcile_error",
                "reason": f"verified rollout_path/offset missing for {req_id} (thread={tid})",
                "intent_updated": intent_updated,
            }

        inspector = inspect_rollout_fn or run_gpt.inspect_rollout_turn_events
        ev = inspector(rpath, roffset, expected_nonce=nonce, expected_thread_id=tid)
        if ev.get("error"):
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": tid,
                "recovered_rollout_path": rpath,
                "code": "reconcile_error",
                "reason": f"rollout inspection failed for {req_id}: {ev['error']}",
                "intent_updated": intent_updated,
            }
        if ev.get("thread_id") and str(ev["thread_id"]) != str(tid):
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": tid,
                "recovered_rollout_path": rpath,
                "code": "reconcile_error",
                "reason": f"rollout thread_id {ev['thread_id']!r} != {tid!r}",
                "intent_updated": intent_updated,
            }
        if ev.get("request_id") and req_id and str(ev["request_id"]) != str(req_id):
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": tid,
                "recovered_rollout_path": rpath,
                "code": "reconcile_error",
                "reason": f"rollout request_id {ev['request_id']!r} != {req_id!r}",
                "intent_updated": intent_updated,
            }
        if ev.get("terminal"):
            if not nonce or ev.get("nonce_matched") is not True:
                return {
                    "classification": "blocked",
                    "termination_proof": None,
                    "recovered_session_id": tid,
                    "recovered_rollout_path": rpath,
                    "code": "reconcile_error",
                    "reason": f"terminal rollout event for {req_id} is not bound to binding_nonce",
                    "intent_updated": intent_updated,
                }
            tkind = str(ev.get("terminal_kind") or "")
            if tkind == "error" and not ev.get("saw_turn_context"):
                return {
                    "classification": "blocked",
                    "termination_proof": None,
                    "recovered_session_id": tid,
                    "recovered_rollout_path": rpath,
                    "code": "reconcile_error",
                    "reason": f"generic error event without turn context is not terminal proof for {req_id}",
                    "intent_updated": intent_updated,
                }
            if tkind in _GPT_SUCCESS_TERMINAL_KINDS:
                return {
                    "classification": "completed",
                    "termination_proof": "remote_terminated",
                    "recovered_session_id": tid,
                    "recovered_rollout_path": rpath,
                    "code": None,
                    "reason": None,
                    "intent_updated": intent_updated,
                }
            if tkind in _GPT_FAILURE_TERMINAL_KINDS:
                return {
                    "classification": "interrupted",
                    "termination_proof": "remote_terminated",
                    "recovered_session_id": tid,
                    "recovered_rollout_path": rpath,
                    "code": None,
                    "reason": None,
                    "intent_updated": intent_updated,
                }
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": tid,
                "recovered_rollout_path": rpath,
                "code": "reconcile_error",
                "reason": f"unrecognized terminal_kind {tkind!r} for {req_id}",
                "intent_updated": intent_updated,
            }

        # Never accept local turn_reaped alone as terminal proof without rollout terminal event.
        return {
            "classification": "blocked",
            "termination_proof": None,
            "recovered_session_id": tid,
            "recovered_rollout_path": rpath,
            "code": "remote_still_active",
            "reason": f"GPT turn {req_id} (thread={tid}) lacks bound terminal event at >= {roffset}",
            "intent_updated": intent_updated,
        }

    return {
        "classification": "blocked",
        "termination_proof": None,
        "recovered_session_id": None,
        "recovered_rollout_path": None,
        "code": "ambiguous_submission",
        "reason": f"cannot prove state for gpt phase={phase!r}",
        "intent_updated": intent_updated,
    }


def classify_intent_state(
    existing: dict[str, Any],
    *,
    runtime: dict[str, Any] | None = None,
    gemini_client: Any = None,
    rollout_search_timeout: float = DEFAULT_ROLLOUT_SEARCH_TIMEOUT,
    inspect_gemini_fn: Callable[..., dict[str, Any]] | None = None,
    find_gemini_by_nonce_fn: Callable[..., dict[str, Any]] | None = None,
    find_rollout_by_nonce_fn: Callable[..., dict[str, Any]] | None = None,
    inspect_rollout_fn: Callable[..., dict[str, Any]] | None = None,
    is_pid_alive_fn: Callable[[Any], bool] | None = None,
) -> dict[str, Any]:
    """Classify and reconcile an existing dispatch intent without side effects."""
    owner = existing.get("owner")
    if owner == PRODUCTION_OWNER:
        return _reconcile_gemini_intent(
            existing,
            runtime=runtime,
            gemini_client=gemini_client,
            inspect_fn=inspect_gemini_fn,
            find_by_nonce_fn=find_gemini_by_nonce_fn,
        )
    if owner == REVIEW_OWNER:
        return _reconcile_gpt_intent(
            existing,
            rollout_search_timeout=rollout_search_timeout,
            find_rollout_by_nonce_fn=find_rollout_by_nonce_fn,
            inspect_rollout_fn=inspect_rollout_fn,
            is_pid_alive_fn=is_pid_alive_fn,
        )
    return {
        "classification": "blocked",
        "termination_proof": None,
        "recovered_session_id": None,
        "recovered_rollout_path": None,
        "code": "owner_mismatch",
        "reason": f"unsupported or forbidden intent owner {owner!r}",
        "intent_updated": False,
    }


def archive_and_supersede_intent(
    project: str | os.PathLike[str],
    task_id: str,
    node_id: str,
    *,
    owner: str,
    new_request_id: str,
    new_nonce: str,
    new_attempt: int,
    resolved_model: str,
    resolved_effort: str | None = None,
    base_head: str | None = None,
    allowed_paths: list[str] | None = None,
    call_record_path: str | None = None,
    checkpoint_files: dict[str, str] | None = None,
    rollout_path: str | None = None,
    rollout_offset: int = 0,
    runtime: dict[str, Any] | None = None,
    gemini_client: Any = None,
    rollout_search_timeout: float = DEFAULT_ROLLOUT_SEARCH_TIMEOUT,
    reconcile_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Atomically verify termination proof, archive old intent, and claim new intent."""
    if owner not in (PRODUCTION_OWNER, REVIEW_OWNER):
        raise RecoveryError("owner_mismatch", f"forbidden owner {owner!r}")

    ipath = run_gemini.intent_file_path(project, task_id, node_id)
    lpath = run_gemini.intent_lock_path(project, task_id, node_id)

    with run_gemini.node_claim_lock(lpath):
        supersedes_intent_id = None
        supersedes_request_id = None
        supersession_proof = None

        if os.path.isfile(ipath):
            existing = _read_json(ipath)
            if existing.get("owner") != owner:
                raise RecoveryError(
                    "owner_mismatch",
                    f"intent owned by {existing.get('owner')!r}; cannot transfer to {owner!r}",
                )
            if existing.get("request_id") == new_request_id:
                if existing.get("phase") in ("completed", "recorded"):
                    raise RecoveryError(
                        "already_recorded",
                        f"request_id {new_request_id} is already recorded",
                    )
                if existing.get("phase") in ("claimed", "submitting", "dispatched"):
                    raise RecoveryError(
                        "duplicate_in_flight",
                        f"request_id {new_request_id} is already in phase {existing.get('phase')!r}",
                    )

            res = (
                reconcile_fn(existing)
                if reconcile_fn is not None
                else classify_intent_state(
                    existing,
                    runtime=runtime,
                    gemini_client=gemini_client,
                    rollout_search_timeout=rollout_search_timeout,
                )
            )
            if res.get("intent_updated"):
                existing["updated_at"] = _now_iso()
                _atomic_write_json(ipath, existing)

            proof = res.get("termination_proof")
            if proof not in VALID_TERMINATION_PROOFS:
                raise RecoveryError(
                    res.get("code") or "termination_unproven",
                    res.get("reason")
                    or f"cannot archive intent {existing.get('request_id')}: termination unproven",
                )

            old_rid = existing.get("request_id") or f"unknown-{uuid.uuid4().hex[:8]}"
            existing["termination_proof"] = proof
            existing["termination_bound_to"] = {
                "request_id": existing.get("request_id"),
                "binding_nonce": existing.get("binding_nonce"),
                "remote_session_id": existing.get("remote_session_id"),
            }
            existing["archived_at"] = _now_iso()
            hist_path = run_gemini.intent_history_path(project, task_id, old_rid)
            _atomic_write_json(hist_path, existing)

            supersedes_intent_id = existing.get("intent_id")
            supersedes_request_id = existing.get("request_id")
            supersession_proof = proof

        intent_id = f"I{datetime.now().strftime('%Y%m%d')}-{node_id}-a{new_attempt}-{uuid.uuid4().hex[:6]}"
        new_intent: dict[str, Any] = {
            "schema": SCHEMA,
            "intent_id": intent_id,
            "task_id": str(task_id),
            "node_id": str(node_id),
            "attempt": int(new_attempt),
            "owner": owner,
            "lane": owner if owner == PRODUCTION_OWNER else "codex",
            "model": resolved_model,
            "effort": resolved_effort,
            "request_id": new_request_id,
            "binding_nonce": new_nonce,
            "supersedes_intent_id": supersedes_intent_id,
            "supersedes_request_id": supersedes_request_id,
            "supersession_proof": supersession_proof,
            "termination_proof": None,
            "phase": "claimed",
            "submitted_attempt": False,
            "remote_session_id": None,
            "rollout_path": rollout_path,
            "rollout_offset": int(rollout_offset or 0),
            "base_head": base_head,
            "allowed_paths": list(allowed_paths or []),
            "checkpoint_files": dict(checkpoint_files or {}),
            "known_partial_files": dict(checkpoint_files or {}),
            "call_record_path": call_record_path,
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
        }
        _atomic_write_json(ipath, new_intent)
        return new_intent


def _node_allowed_paths(
    project: str,
    node: dict[str, Any],
    intent: dict[str, Any] | None = None,
) -> list[str]:
    """Resolve declared allowed_paths for a board node from board/WP/intent."""
    paths: list[str] = []
    res = node.get("result") if isinstance(node.get("result"), dict) else {}
    if res.get("artifact"):
        paths.append(str(res["artifact"]))
    if node.get("output"):
        paths.append(str(node["output"]))
    wp = authority.work_package(project, str(node.get("id") or ""))
    if wp and wp.get("output"):
        for item in str(wp["output"]).split(","):
            cleaned = item.strip().strip("`")
            if cleaned:
                paths.append(cleaned)
    if not paths and intent and isinstance(intent.get("allowed_paths"), list):
        paths.extend(str(p) for p in intent["allowed_paths"] if p)
    deduped: list[str] = []
    for p in paths:
        abs_p = p if os.path.isabs(p) else os.path.abspath(os.path.join(project, p))
        if abs_p not in deduped:
            deduped.append(abs_p)
    return deduped


def _bind_intent_to_board(
    project: str,
    task_id: str,
    node: dict[str, Any],
    intent: dict[str, Any],
    *,
    cwd: str | os.PathLike[str] | None = None,
    check_head: bool = True,
) -> list[str]:
    """Verify intent matches current board task, node, attempt, owner, base HEAD, and allowed paths."""
    problems: list[str] = []
    nid = str(node.get("id") or "")
    kind = node.get("kind")
    expected_owner = REVIEW_OWNER if kind == "review" else PRODUCTION_OWNER
    assignee = (node.get("assignee") or {}).get("agent")
    if assignee and assignee != expected_owner:
        problems.append(f"assignee_mismatch:{assignee}!={expected_owner}")
    if intent.get("owner") != expected_owner:
        problems.append(f"owner_mismatch:{intent.get('owner')}!={expected_owner}")
    if str(intent.get("task_id") or "") != str(task_id):
        problems.append(f"task_mismatch:{intent.get('task_id')}!={task_id}")
    intent_nid = str(intent.get("node_id") or "")
    if kind == "review":
        rmap = _load_review_dispatch_map(project, task_id, nid)
        expected_key = str((rmap or {}).get("intent_key") or nid).strip() or nid
        if intent_nid != expected_key:
            problems.append(f"node_mismatch:{intent_nid}!={expected_key}")
        producer_nid = str((rmap or {}).get("producer_node_id") or node.get("reviews") or "").strip()
        expected_attempt = None
        if producer_nid:
            try:
                b = orchestration.load_board(os.path.abspath(project), task_id)
                pnode = next((n for n in b.get("nodes", []) if n.get("id") == producer_nid), None)
                if pnode and pnode.get("attempt") is not None:
                    expected_attempt = pnode.get("attempt")
            except Exception:  # noqa: BLE001
                pass
        if expected_attempt is None and rmap and rmap.get("attempt") is not None:
            expected_attempt = rmap.get("attempt")
        if expected_attempt is None:
            expected_attempt = node.get("attempt")
        try:
            if int(intent.get("attempt")) != int(expected_attempt):
                problems.append(f"attempt_mismatch:{intent.get('attempt')}!={expected_attempt}")
        except (TypeError, ValueError):
            problems.append(f"attempt_invalid:{intent.get('attempt')!r}")
    else:
        if intent_nid != nid:
            problems.append(f"node_mismatch:{intent.get('node_id')}!={nid}")
        try:
            if int(intent.get("attempt")) != int(node.get("attempt")):
                problems.append(f"attempt_mismatch:{intent.get('attempt')}!={node.get('attempt')}")
        except (TypeError, ValueError):
            problems.append(f"attempt_invalid:{intent.get('attempt')!r}")

    if expected_owner == PRODUCTION_OWNER:
        work_dir = os.path.abspath(cwd or project)
        base_head = intent.get("base_head")
        if check_head:
            if not isinstance(base_head, str) or not base_head.strip():
                problems.append("missing_base_head")
            else:
                try:
                    head = run_gemini._git_rev_parse_head(work_dir)
                except run_gemini.DispatchClaimError as exc:
                    problems.append(f"{exc.code}:{exc.message}")
                else:
                    if head != base_head.strip():
                        problems.append(f"head_mismatch:{head}!={base_head}")

        intent_allowed = intent.get("allowed_paths")
        if not isinstance(intent_allowed, list) or not intent_allowed:
            problems.append("missing_intent_allowed_paths")
        else:
            norm_intent_allowed = [
                p if os.path.isabs(str(p)) else os.path.join(work_dir, str(p))
                for p in intent_allowed
            ]
            board_allowed = _node_allowed_paths(os.path.abspath(project), node, intent)
            for p in board_allowed:
                if not run_gemini.path_in_allowed(work_dir, p, norm_intent_allowed):
                    problems.append(f"allowed_path_mismatch:{p}")
    return problems


def verify_gemini_checkpoint_and_workspace(
    project: str | os.PathLike[str],
    intent: dict[str, Any],
    *,
    cwd: str | os.PathLike[str] | None = None,
    node: dict[str, Any] | None = None,
    task_id: str | None = None,
) -> tuple[bool, list[str], dict[str, str]]:
    """Verify trusted checkpoint ownership and dirty workspace attribution using strict Git APIs."""
    if intent.get("owner") != PRODUCTION_OWNER:
        return False, [f"owner_mismatch:{intent.get('owner')}"], {}
    work_dir = os.path.abspath(cwd or project)
    proj = os.path.abspath(project)

    if node is not None:
        bind_probs = _bind_intent_to_board(
            proj,
            str(task_id or node.get("task_id") or intent.get("task_id") or ""),
            node,
            intent,
            cwd=work_dir,
            check_head=True,
        )
        if bind_probs:
            return False, bind_probs, {}

    allowed = intent.get("allowed_paths") or []
    if not isinstance(allowed, list) or not allowed:
        return False, ["scope_violation:missing_intent_allowed_paths"], {}

    try:
        dirty_lines = run_gemini._git_lines_strict(
            work_dir, "-c", "core.quotePath=false", "status", "--porcelain=v1", "-uall"
        )
    except run_gemini.DispatchClaimError as exc:
        return False, [f"{exc.code}:{exc.message}"], {}

    if not dirty_lines:
        base_head = intent.get("base_head")
        if base_head:
            try:
                head = run_gemini._git_rev_parse_head(work_dir)
            except run_gemini.DispatchClaimError as exc:
                return False, [f"{exc.code}:{exc.message}"], {}
            if head != str(base_head).strip():
                return False, [f"head_mismatch:{head}!={base_head}"], {}
        checkpoint = intent.get("checkpoint_files") or intent.get("known_partial_files") or {}
        return True, [], dict(checkpoint)

    # Dirty workspace: invoke strict reconcile_dirty_workspace (requires interrupted/failed/blocked phase).
    problems = run_gemini.reconcile_dirty_workspace(
        work_dir,
        intent,
        allowed,
        expected_task_id=task_id or intent.get("task_id"),
        expected_node_id=(node.get("id") if node else None) or intent.get("node_id"),
        expected_attempt=(node.get("attempt") if node else None) or intent.get("attempt"),
    )
    if problems:
        return False, problems, {}
    checkpoint = intent.get("checkpoint_files") or intent.get("known_partial_files") or {}
    return True, [], dict(checkpoint)


def migrate_gemini_context(
    project: str | os.PathLike[str],
    intent: dict[str, Any],
    *,
    work_package: str | None = None,
    completed_steps: list[str] | None = None,
    review_notes: list[str] | None = None,
    partial_files: dict[str, str] | None = None,
    node: dict[str, Any] | None = None,
    reason: str = "interrupted",
) -> dict[str, Any]:
    """Write a bounded recovery context capsule for Gemini with verified progress & objectives."""
    if intent.get("owner") != PRODUCTION_OWNER:
        raise RecoveryError(
            "owner_mismatch",
            f"context migration forbidden for owner={intent.get('owner')!r}",
        )
    files = (
        partial_files
        if partial_files is not None
        else (intent.get("known_partial_files") or intent.get("checkpoint_files") or {})
    )
    steps = list(completed_steps or [])
    if not steps:
        if intent.get("intent_id"):
            steps.append(
                f"Prior intent {intent['intent_id']} (request={intent.get('request_id')}, "
                f"phase={intent.get('phase')})"
            )
        if files:
            steps.append(
                "Verified partial artifacts on disk: " + ", ".join(sorted(files.keys()))
            )

    notes = list(review_notes or [])
    if node is not None:
        title = node.get("title") or node.get("goal") or node.get("dod")
        if title:
            notes.append(f"Remaining objective for {node.get('id')}: {title}")
        rev = node.get("review")
        if isinstance(rev, dict) and rev.get("findings"):
            for f in rev["findings"][:5]:
                if isinstance(f, dict):
                    notes.append(f"Finding [{f.get('id', '?')}]: {f.get('summary') or f.get('message') or f}")
                else:
                    notes.append(f"Finding: {f}")

    return agent_sessions.write_recovery_capsule(
        project,
        PRODUCTION_OWNER,
        prior_conversation_id=intent.get("remote_session_id"),
        work_package=work_package or intent.get("node_id"),
        target_artifact=intent.get("allowed_paths") or [],
        completed_steps=steps,
        partial_files=files,
        review_notes=notes,
        request_id=intent.get("request_id"),
        reason=reason,
        workspace=os.path.abspath(project),
    )


def _sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _latest_adopt_event(events: list[dict[str, Any]], request_id: str) -> dict[str, Any] | None:
    matched = [
        ev for ev in events
        if ev.get("kind") == "adopt" and ev.get("request_id") == request_id
    ]
    return matched[-1] if matched else None


def _verify_adopt_event(
    events: list[dict[str, Any]],
    request_id: str,
    call_record: dict[str, Any],
    label: str,
) -> tuple[bool, str | None, str | None]:
    adopt_ev = _latest_adopt_event(events, request_id)
    if adopt_ev is None:
        return False, "evidence_not_adopted", f"missing adopt event for {label} {request_id}"
    decision = adopt_ev.get("after")
    if decision == "pending":
        return False, "evidence_pending", f"{label} {request_id} adoption is pending"
    if decision == "rejected":
        return False, "evidence_rejected", f"{label} {request_id} adoption was rejected"
    if decision != "adopted":
        return False, "evidence_not_adopted", f"{label} {request_id} adoption is {decision!r}"

    started_at = str(call_record.get("started_at") or "")
    adopted_at = str(adopt_ev.get("at") or "")
    if started_at and adopted_at and adopted_at < started_at:
        return False, "evidence_stale", f"adopt event for {label} {request_id} predates call start"
    return True, None, None


def _call_owner(call_record: dict[str, Any]) -> str | None:
    raw = call_record.get("raw") if isinstance(call_record.get("raw"), dict) else call_record
    return (
        call_record.get("task_owner")
        or raw.get("task_owner")
        or call_record.get("owner")
        or raw.get("owner")
    )


def _call_role(call_record: dict[str, Any]) -> str | None:
    raw = call_record.get("raw") if isinstance(call_record.get("raw"), dict) else call_record
    return call_record.get("role") or raw.get("role")


def _verify_review_unit_adopted(
    project: str,
    rev_node: dict[str, Any],
    prod_node: dict[str, Any] | None,
    attempts_by_req: dict[str, dict[str, Any]],
    events: list[dict[str, Any]],
) -> tuple[bool, str | None, str | None]:
    """Verify board review done + canonical GPT review call + after=adopted event."""
    if rev_node.get("status") != "done":
        return False, "review_not_done", f"review node {rev_node.get('id')} status is {rev_node.get('status')!r}"

    rev_info = rev_node.get("review") or {}
    if rev_info.get("verdict") != "pass":
        return False, "review_not_passed", f"review node {rev_node.get('id')} verdict is {rev_info.get('verdict')!r}"

    rev_req = rev_info.get("request_id")
    if not rev_req:
        return False, "evidence_missing", f"review node {rev_node.get('id')} lacks review.request_id"

    rev_attempt = attempts_by_req.get(rev_req)
    if not rev_attempt:
        return False, "evidence_missing", f"review call record missing for {rev_req}"
    if rev_attempt.get("status") != "ok" or not rev_attempt.get("schema_valid"):
        return False, "evidence_invalid", f"review call {rev_req} is not ok/schema_valid"

    rev_owner = _call_owner(rev_attempt)
    if rev_owner != REVIEW_OWNER:
        return False, "owner_mismatch", f"review call {rev_req} owner is {rev_owner!r} != {REVIEW_OWNER!r}"
    rev_role = _call_role(rev_attempt)
    if rev_role is not None and rev_role not in ("review", "plan-review"):
        return False, "evidence_invalid", f"review call {rev_req} role is {rev_role!r}"

    if prod_node is not None:
        if rev_info.get("attempt") != prod_node.get("attempt"):
            return (
                False,
                "evidence_old_attempt",
                f"review attempt {rev_info.get('attempt')} != producer attempt {prod_node.get('attempt')}",
            )
        prod_req = (prod_node.get("result") or {}).get("produce_request_id")
        rev_raw = rev_attempt.get("raw") if isinstance(rev_attempt.get("raw"), dict) else rev_attempt
        rev_prod_req = rev_attempt.get("produce_request_id") or rev_raw.get("produce_request_id")
        if prod_req and rev_prod_req != prod_req:
            return (
                False,
                "evidence_stale",
                f"review {rev_req} bound to {rev_prod_req!r} != {prod_req!r}",
            )

    return _verify_adopt_event(events, rev_req, rev_attempt, "review")


def _verify_producer_evidence(
    proj: str,
    board: dict[str, Any],
    dep: dict[str, Any],
    attempts_by_req: dict[str, dict[str, Any]],
    events: list[dict[str, Any]],
    *,
    require_done_and_adopted: bool = True,
) -> tuple[bool, str | None, str | None]:
    """Verify canonical Gemini production evidence, artifact hash, delivery check, and adoption."""
    dep_id = dep.get("id")
    if require_done_and_adopted and dep.get("status") != "done":
        return False, "dependency_not_done", f"dependency {dep_id} status is {dep.get('status')!r}"

    res = dep.get("result") or {}
    prod_req = res.get("produce_request_id")
    if not prod_req:
        return False, "evidence_missing", f"predecessor {dep_id} lacks produce_request_id"
    prod_call = attempts_by_req.get(prod_req)
    if not prod_call:
        return False, "evidence_missing", f"production call record missing for {prod_req}"
    if prod_call.get("status") != "ok":
        return False, "evidence_invalid", f"production call {prod_req} status is {prod_call.get('status')!r}"

    prod_owner = _call_owner(prod_call)
    if prod_owner != PRODUCTION_OWNER:
        return False, "owner_mismatch", f"production call {prod_req} owner is {prod_owner!r} != {PRODUCTION_OWNER!r}"
    prod_role = _call_role(prod_call)
    if prod_role is not None and prod_role != "produce":
        return False, "evidence_invalid", f"production call {prod_req} role is {prod_role!r}"

    prod_raw = prod_call.get("raw") if isinstance(prod_call.get("raw"), dict) else prod_call
    prod_attempt_num = prod_call.get("attempt") if prod_call.get("attempt") is not None else prod_raw.get("attempt")
    if prod_attempt_num is not None and int(prod_attempt_num) != int(dep.get("attempt") or 0):
        return False, "evidence_old_attempt", f"production call {prod_req} attempt mismatch"

    artifact = res.get("artifact") or prod_call.get("produce_artifact")
    expected_hash = prod_call.get("produce_artifact_hash")
    if artifact and expected_hash:
        art_path = artifact if os.path.isabs(artifact) else os.path.join(proj, artifact)
        if not os.path.isfile(art_path):
            return False, "evidence_missing", f"predecessor artifact missing: {artifact}"
        if _sha256_file(art_path) != expected_hash:
            return False, "evidence_stale", f"predecessor artifact hash mismatch for {artifact}"

    dc_ok, dc_reason = orchestration._delivery_check_status(proj, board, dep)
    if not dc_ok:
        return False, dc_reason or "delivery_check_required", f"predecessor {dep_id} delivery_check failed: {dc_reason}"

    if require_done_and_adopted:
        ok_adopt, adopt_code, adopt_reason = _verify_adopt_event(events, prod_req, prod_call, "production")
        if not ok_adopt:
            return False, adopt_code, adopt_reason

        review_nodes = [
            n for n in board.get("nodes", [])
            if n.get("kind") == "review" and n.get("reviews") == dep_id
        ]
        if not review_nodes:
            return False, "evidence_missing", f"no review node found for predecessor {dep_id}"
        ok, code, reason = _verify_review_unit_adopted(
            proj, review_nodes[0], dep, attempts_by_req, events
        )
        if not ok:
            return False, code, reason

    return True, None, None


def verify_predecessor_evidence(
    project: str | os.PathLike[str],
    board: dict[str, Any],
    node: dict[str, Any],
) -> tuple[bool, str | None, str | None]:
    """Unified predecessor eligibility check before every dispatch or restart."""
    proj = os.path.abspath(project)
    nodes_by_id = {n["id"]: n for n in board.get("nodes", []) if isinstance(n, dict) and n.get("id")}
    attempts = gate_common.all_attempts(proj)
    attempts_by_req = {
        str(a.get("request_id")): a for a in attempts if a.get("request_id")
    }
    events = gate_common.read_events(proj)

    node_kind = node.get("kind")
    reviewed_prod_id = node.get("reviews") if node_kind == "review" else None

    for dep_id in node.get("depends_on") or []:
        dep = nodes_by_id.get(dep_id)
        if not dep:
            return False, "missing_dependency", f"dependency {dep_id} not found on board"

        if node_kind == "review" and dep_id == reviewed_prod_id:
            if dep.get("status") != "review":
                return False, "dependency_not_ready", f"reviewed producer {dep_id} status is {dep.get('status')!r}"
            ok, code, reason = _verify_producer_evidence(
                proj, board, dep, attempts_by_req, events, require_done_and_adopted=False
            )
            if not ok:
                return False, code, reason
            continue

        if dep.get("status") != "done":
            return False, "dependency_not_done", f"dependency {dep_id} status is {dep.get('status')!r}"

        if dep.get("kind") in ("work", "integrate"):
            ok, code, reason = _verify_producer_evidence(
                proj, board, dep, attempts_by_req, events, require_done_and_adopted=True
            )
            if not ok:
                return False, code, reason
        elif dep.get("kind") == "review":
            prod_id = dep.get("reviews") or ""
            prod_node = nodes_by_id.get(prod_id)
            if not prod_node:
                return False, "missing_dependency", f"reviewed producer {prod_id} for {dep_id} not found on board"
            ok, code, reason = _verify_producer_evidence(
                proj, board, prod_node, attempts_by_req, events, require_done_and_adopted=True
            )
            if not ok:
                return False, code, reason

    return True, None, None


def _active_board_task_ids(project: str, task_filter: str | None = None) -> list[str]:
    if task_filter:
        return [task_filter]
    boards_dir = Path(os.path.abspath(project)) / "_work" / "orchestration"
    if not boards_dir.is_dir():
        return []
    tasks: list[str] = []
    for path in sorted(boards_dir.glob("*.json")):
        try:
            data = _read_json(path)
        except Exception:  # noqa: BLE001
            continue
        if (data.get("delivery") or {}).get("delivered_at"):
            continue
        tasks.append(path.stem)
    return tasks


def _load_node_intent(project: str, task_id: str, node_id: str) -> dict[str, Any] | None:
    ipath = run_gemini.intent_file_path(project, task_id, node_id)
    if not os.path.isfile(ipath):
        return None
    return _read_json(ipath)


def _resolve_node_intent_location(
    project: str,
    task_id: str,
    node: dict[str, Any],
) -> tuple[str, str, str]:
    """Resolve (intent_path, lock_path, intent_node_id) for a board node.

    For review nodes, run_gpt.py uses a review-specific intent_key (the review node id,
    recorded in the review dispatch mapping) with owner == 'gpt', never the producer's
    intent path.
    """
    nid = str(node.get("id") or "")
    if node.get("kind") != "review":
        return (
            run_gemini.intent_file_path(project, task_id, nid),
            run_gemini.intent_lock_path(project, task_id, nid),
            nid,
        )

    rmap = _load_review_dispatch_map(project, task_id, nid)
    if isinstance(rmap, dict) and str(rmap.get("intent_key") or "").strip():
        intent_key = str(rmap["intent_key"]).strip()
        ipath = str(rmap.get("intent_path") or "").strip() or run_gpt.intent_file_path(
            project, task_id, intent_key
        )
        lpath = str(rmap.get("intent_lock_path") or "").strip() or run_gpt.intent_lock_path(
            project, task_id, intent_key
        )
        return ipath, lpath, intent_key

    return (
        run_gpt.intent_file_path(project, task_id, nid),
        run_gpt.intent_lock_path(project, task_id, nid),
        nid,
    )


def _load_intent_for_node(
    project: str,
    task_id: str,
    node: dict[str, Any],
) -> tuple[dict[str, Any] | None, str, str]:
    """Load intent for node, ensuring review nodes only adopt GPT-owned intents."""
    ipath, lpath, _intent_nid = _resolve_node_intent_location(project, task_id, node)
    if not os.path.isfile(ipath):
        return None, ipath, lpath
    data = _read_json(ipath)
    if node.get("kind") == "review" and data.get("owner") != REVIEW_OWNER:
        return None, ipath, lpath
    return data, ipath, lpath


def _default_receipts_path(project: str, task_id: str) -> str:
    return os.path.join("_work", "orchestration", f"{task_id}.receipts.jsonl")


def _default_authority_check(project: str, board: dict[str, Any], node: dict[str, Any]) -> tuple[bool, str | None, str | None]:
    kind = node.get("kind")
    op = "review" if kind == "review" else "produce"
    if op == "produce":
        allowed = _node_allowed_paths(project, node)
        model = f"gemini:{(node.get('assignee') or {}).get('model') or ''}" if (node.get("assignee") or {}).get("model") else None
        code, info = authority.guard(
            project,
            "produce",
            path=allowed[0] if allowed else None,
            model=model,
            work_package=node.get("id"),
        )
    else:
        code, info = authority.guard(project, "review")
    if code == 0:
        return True, None, None
    return False, f"authority_l{code}_required" if code in (1, 2) else "authority_blocked", str(
        info.get("reason") or info.get("message") or f"authority guard denied ({code})"
    )


def _reconcile_recorded_against_board(
    node: dict[str, Any],
    intent: dict[str, Any],
) -> str:
    """Reconcile a 'recorded' intent against current board node state.

    Returns:
      - 'skip': board already reflects this recorded request/attempt or is done.
      - 'writeback': remote/call is done for this attempt, but board still needs write-back.
      - 're_dispatch': board has moved to rework/failed or a newer attempt.
    """
    status = node.get("status")
    kind = node.get("kind")
    intent_req = intent.get("request_id")
    intent_attempt = intent.get("attempt")
    node_attempt = node.get("attempt")

    if status == "done":
        return "skip"
    if status in ("rework", "failed") or (
        intent_attempt is not None and node_attempt is not None and int(node_attempt) > int(intent_attempt)
    ):
        return "re_dispatch"
    if kind in ("work", "integrate") and status == "review":
        prod_req = (node.get("result") or {}).get("produce_request_id")
        if not prod_req or prod_req == intent_req:
            return "skip"
    if status == "running":
        return "writeback"
    return "skip"


def _load_canonical_call_record(proj: str, req_id: str | None) -> dict[str, Any] | None:
    """Load the raw canonical runner record from _work/calls/<request_id>.json."""
    if not req_id:
        return None
    call_path = os.path.join(proj, "_work", "calls", f"{req_id}.json")
    if not os.path.isfile(call_path):
        return None
    return _read_json(call_path)


def _verify_git_commit_binding(
    proj: str,
    commit: str,
    base_head: str | None = None,
) -> tuple[bool, str | None]:
    """Verify post-call commit exists in git and descends from base_head when proj is a git repo."""
    git_probe = subprocess.run(
        ["git", "rev-parse", "--git-dir"],
        cwd=proj,
        capture_output=True,
        text=True,
        check=False,
    )
    if git_probe.returncode != 0:
        return True, None
    obj_probe = subprocess.run(
        ["git", "cat-file", "-t", commit],
        cwd=proj,
        capture_output=True,
        text=True,
        check=False,
    )
    if obj_probe.returncode != 0 or obj_probe.stdout.strip() != "commit":
        return False, f"post-call commit {commit!r} does not resolve to a git commit"
    if base_head and commit.strip() != base_head.strip():
        anc_probe = subprocess.run(
            ["git", "merge-base", "--is-ancestor", base_head.strip(), commit.strip()],
            cwd=proj,
            capture_output=True,
            text=True,
            check=False,
        )
        if anc_probe.returncode != 0:
            return False, f"post-call commit {commit[:12]} is not a descendant of base_head {base_head[:12]}"
    return True, None


def _extract_message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") in ("output_text", "text", "input_text"):
                txt = item.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
        return "".join(parts)
    return ""


def _slice_isolated_rollout_turn(
    rollout_path: str,
    offset: Any,
    *,
    expected_thread_id: str | None = None,
) -> tuple[list[tuple[dict[str, Any], str]] | None, str | None]:
    """Parse and isolate the single rollout turn starting at offset, rejecting missing/multiple boundaries."""
    if not rollout_path or not os.path.isfile(rollout_path):
        return None, "rollout file missing"
    try:
        offset_int = int(offset)
    except (TypeError, ValueError):
        return None, f"invalid rollout_offset {offset!r}"
    if offset_int < 0:
        return None, f"negative rollout_offset {offset_int}"
    try:
        with open(rollout_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            file_size = fh.tell()
            if offset_int > file_size:
                return None, f"rollout_offset {offset_int} exceeds file size {file_size}"
            if offset_int > 0:
                fh.seek(offset_int - 1)
                if fh.read(1) != b"\n":
                    return None, f"rollout_offset {offset_int} is not at a line boundary"
            fh.seek(offset_int)
            raw = fh.read()
    except OSError as exc:
        return None, f"cannot read rollout from offset {offset_int}: {exc}"
    if not raw or not raw.endswith(b"\n"):
        return None, "rollout turn is empty or has an unterminated trailing line"

    session_meta_count = 0
    turn_context_count = 0
    saw_terminal = False
    turn_lines: list[tuple[dict[str, Any], str]] = []

    for line_no, line in enumerate(raw.splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            return None, f"malformed JSONL at line {line_no}: {exc}"
        if not isinstance(obj, dict):
            return None, f"non-object JSONL entry at line {line_no}"
        raw_text = line.decode("utf-8", errors="replace")
        kind = obj.get("type")

        if kind == "session_meta":
            if offset_int > 0 or session_meta_count > 0 or turn_context_count > 0:
                return None, "ambiguous or multiple session_meta turn boundaries in rollout"
            session_meta_count += 1
            if expected_thread_id:
                meta_id = (obj.get("payload") or {}).get("id")
                if meta_id and str(meta_id) != str(expected_thread_id):
                    return None, f"rollout session_meta.id {meta_id!r} != {expected_thread_id!r}"
            continue

        if kind == "turn_context":
            turn_context_count += 1
            if turn_context_count > 1:
                return None, "multiple turn_context boundaries in rollout from offset"
            turn_lines.append((obj, raw_text))
            continue

        ev_type = (
            (obj.get("payload") or {}).get("type")
            if kind == "event_msg" and isinstance(obj.get("payload"), dict)
            else None
        )
        if (kind == "turn.started" or ev_type in ("task_started", "turn_started")) and saw_terminal:
            return None, "multiple turn boundaries in rollout from offset"

        if turn_context_count == 1:
            turn_lines.append((obj, raw_text))
            if kind in run_gpt._TERMINAL_TOP_TYPES or (
                kind == "event_msg" and ev_type in run_gpt._TERMINAL_EVENT_MSG_TYPES
            ):
                saw_terminal = True

    if turn_context_count != 1:
        return None, f"expected exactly 1 turn_context in bound rollout turn, found {turn_context_count}"
    return turn_lines, None


def _extract_rollout_final_message(
    rollout_path: str,
    offset: int,
    *,
    expected_thread_id: str | None = None,
    expected_nonce: str | None = None,
    expected_request_id: str | None = None,
) -> tuple[str | None, str | None]:
    """Recover the bound turn's final assistant payload strictly from the isolated turn window."""
    turn_lines, slice_err = _slice_isolated_rollout_turn(
        rollout_path, offset, expected_thread_id=expected_thread_id
    )
    if slice_err or turn_lines is None:
        return None, slice_err or "failed to isolate rollout turn"

    saw_nonces: set[str] = set()
    saw_req_ids: set[str] = set()
    req_re = re.compile(r"request_id=([A-Za-z0-9_.-]+)")
    task_complete_msg: str | None = None
    final_answer_msg: str | None = None
    item_agent_msg: str | None = None
    last_assistant_msg: str | None = None

    for obj, raw_text in turn_lines:
        for m in run_gpt._NONCE_RE.finditer(raw_text):
            saw_nonces.add(m.group(1))
        for m in req_re.finditer(raw_text):
            saw_req_ids.add(m.group(1))

        kind = obj.get("type")
        if kind == "event_msg":
            payload = obj.get("payload") or {}
            if not isinstance(payload, dict):
                continue
            ev_type = payload.get("type")
            if ev_type == "task_complete":
                msg = payload.get("last_agent_message")
                if isinstance(msg, str) and msg.strip():
                    task_complete_msg = msg
            elif ev_type == "item_completed":
                item = payload.get("item") or {}
                if isinstance(item, dict) and item.get("type") in ("AgentMessage", "agent_message"):
                    txt = item.get("text") if isinstance(item.get("text"), str) else _extract_message_text(item.get("content"))
                    if txt and txt.strip():
                        item_agent_msg = txt
        elif kind == "response_item":
            payload = obj.get("payload") or {}
            if isinstance(payload, dict) and payload.get("type") == "message" and payload.get("role") == "assistant":
                txt = _extract_message_text(payload.get("content"))
                if txt and txt.strip():
                    last_assistant_msg = txt
                    if payload.get("phase") == "final_answer":
                        final_answer_msg = txt
        elif kind == "item.completed":
            item = obj.get("item") or {}
            if isinstance(item, dict) and item.get("type") in ("agent_message", "AgentMessage"):
                txt = item.get("text") if isinstance(item.get("text"), str) else _extract_message_text(item.get("content"))
                if txt and txt.strip():
                    item_agent_msg = txt
        elif kind == "turn.completed":
            msg = obj.get("last_agent_message") or obj.get("final_message")
            if isinstance(msg, str) and msg.strip():
                task_complete_msg = msg

    if expected_nonce:
        if expected_nonce not in saw_nonces:
            return None, f"binding_nonce {expected_nonce!r} not found in bound rollout turn"
    if expected_request_id and saw_req_ids and expected_request_id not in saw_req_ids:
        return None, f"request_id {expected_request_id!r} not matched in bound rollout turn ({sorted(saw_req_ids)})"

    final_msg = task_complete_msg or final_answer_msg or item_agent_msg or last_assistant_msg
    if not final_msg or not final_msg.strip():
        return None, "no final assistant payload found in bound rollout turn"
    return final_msg, None


def _materialize_gpt_review_call(
    proj: str,
    task_id: str,
    board: dict[str, Any],
    node: dict[str, Any],
    intent: dict[str, Any],
    req_id: str,
    attempt_num: Any,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Validate finished GPT turn from bound rollout and materialize canonical call & binding records."""
    nid = str(node.get("id") or "")
    rmap = _load_review_dispatch_map(proj, task_id, nid)
    if not isinstance(rmap, dict) or not rmap:
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"missing review dispatch mapping for {nid} ({req_id})",
        }

    def _norm_abs(ref: Any) -> str:
        s = str(ref)
        return os.path.abspath(s) if os.path.isabs(s) else os.path.abspath(os.path.join(proj, s))

    if rmap.get("task_id") is not None and str(rmap.get("task_id")) != str(task_id):
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"review dispatch mapping task_id {rmap.get('task_id')!r} != {task_id!r}",
        }
    if str(rmap.get("review_node_id") or "").strip() != nid:
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"review dispatch mapping review_node_id {rmap.get('review_node_id')!r} != {nid!r}",
        }
    if str(rmap.get("request_id") or "").strip() != str(req_id):
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"review dispatch mapping request_id {rmap.get('request_id')!r} != {req_id!r}",
        }

    resolved_ipath, resolved_lpath, resolved_ikey = _resolve_node_intent_location(proj, task_id, node)
    rmap_ikey = str(rmap.get("intent_key") or "").strip()
    if not rmap_ikey or rmap_ikey != resolved_ikey or rmap_ikey != nid:
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"review dispatch mapping intent_key {rmap_ikey!r} != {nid!r}",
        }
    if str(intent.get("node_id") or "").strip() != rmap_ikey:
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"review intent node_id {intent.get('node_id')!r} != {rmap_ikey!r}",
        }
    rmap_ipath = str(rmap.get("intent_path") or "").strip()
    if not rmap_ipath or _norm_abs(rmap_ipath) != os.path.abspath(resolved_ipath):
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"review dispatch mapping intent_path {rmap_ipath!r} != {resolved_ipath!r}",
        }
    if rmap.get("intent_lock_path") and _norm_abs(rmap["intent_lock_path"]) != os.path.abspath(resolved_lpath):
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"review dispatch mapping intent_lock_path mismatch for {nid}",
        }

    nodes_by_id = {n["id"]: n for n in board.get("nodes", []) if isinstance(n, dict) and n.get("id")}
    producer_nid = str(rmap.get("producer_node_id") or "").strip()
    if not producer_nid or (node.get("reviews") and producer_nid != str(node["reviews"]).strip()):
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"review dispatch mapping producer_node_id {producer_nid!r} mismatches node.reviews {node.get('reviews')!r}",
        }
    producer = nodes_by_id.get(producer_nid)

    try:
        rmap_attempt = int(rmap.get("attempt"))
    except (TypeError, ValueError):
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"review dispatch mapping lacks valid producer attempt ({rmap.get('attempt')!r})",
        }
    if intent.get("attempt") is not None:
        try:
            if int(intent["attempt"]) != rmap_attempt:
                return None, {
                    "status": "blocked",
                    "code": "evidence_invalid",
                    "reason": f"review intent attempt {intent['attempt']!r} != mapping attempt {rmap_attempt!r}",
                }
        except (TypeError, ValueError):
            return None, {
                "status": "blocked",
                "code": "evidence_invalid",
                "reason": f"review intent attempt invalid ({intent.get('attempt')!r})",
            }
    if attempt_num is not None:
        try:
            if int(attempt_num) != rmap_attempt:
                return None, {
                    "status": "blocked",
                    "code": "evidence_invalid",
                    "reason": f"review recovery attempt {attempt_num!r} != mapping attempt {rmap_attempt!r}",
                }
        except (TypeError, ValueError):
            pass
    if producer and producer.get("attempt") is not None and int(producer["attempt"]) != rmap_attempt:
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"producer node {producer_nid} attempt {producer['attempt']!r} != mapping attempt {rmap_attempt!r}",
        }

    produce_req_id = str(rmap.get("produce_request_id") or "").strip()
    if not produce_req_id:
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"review dispatch mapping lacks produce_request_id for {req_id}",
        }
    if producer and isinstance(producer.get("result"), dict):
        p_req = producer["result"].get("produce_request_id") or producer["result"].get("child_session")
        if p_req and str(p_req).strip() != produce_req_id:
            return None, {
                "status": "blocked",
                "code": "evidence_invalid",
                "reason": f"producer node {producer_nid} produce_request_id {p_req!r} != mapping {produce_req_id!r}",
            }

    env_ref = rmap.get("envelope_path")
    res_ref = rmap.get("result_path")
    schema_ref = rmap.get("schema_path")
    if not isinstance(env_ref, str) or not env_ref.strip() or not isinstance(res_ref, str) or not res_ref.strip() or not isinstance(schema_ref, str) or not schema_ref.strip():
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"review dispatch mapping lacks envelope_path/result_path/schema_path ({req_id})",
        }

    env_abs = _norm_abs(env_ref)
    res_abs = _norm_abs(res_ref)
    schema_abs = _norm_abs(schema_ref)

    for label, cand, expected_abs in (
        ("node.envelope_path", node.get("envelope_path") or node.get("envelope"), env_abs),
        ("intent.envelope_path", intent.get("envelope_path") or intent.get("envelope"), env_abs),
        ("node.result_path", node.get("result_path"), res_abs),
        ("intent.result_path", intent.get("result_path"), res_abs),
        ("node.schema_path", node.get("schema_path") or (node.get("schema") if isinstance(node.get("schema"), str) else None), schema_abs),
        ("intent.schema_path", intent.get("schema_path") or (intent.get("schema") if isinstance(intent.get("schema"), str) else None), schema_abs),
    ):
        if isinstance(cand, str) and cand.strip() and _norm_abs(cand) != expected_abs:
            return None, {
                "status": "blocked",
                "code": "evidence_invalid",
                "reason": f"review dispatch mapping {label} mismatch for {req_id}",
            }

    rmap_milestone = str(rmap.get("milestone") or "").strip()
    if rmap_milestone:
        if node.get("milestone") and str(node["milestone"]).strip() != rmap_milestone:
            return None, {
                "status": "blocked",
                "code": "evidence_invalid",
                "reason": f"review dispatch mapping milestone {rmap_milestone!r} != node.milestone {node.get('milestone')!r}",
            }
        if intent.get("milestone") and str(intent["milestone"]).strip() != rmap_milestone:
            return None, {
                "status": "blocked",
                "code": "evidence_invalid",
                "reason": f"review dispatch mapping milestone {rmap_milestone!r} != intent.milestone {intent.get('milestone')!r}",
            }

    calls_dir_ref = rmap.get("calls_dir")
    calls_dir = _norm_abs(calls_dir_ref) if isinstance(calls_dir_ref, str) and calls_dir_ref.strip() else os.path.join(proj, "_work", "calls")
    if isinstance(calls_dir_ref, str) and calls_dir_ref.strip() and intent.get("call_record_path"):
        if os.path.abspath(os.path.dirname(str(intent["call_record_path"]))) != calls_dir:
            return None, {
                "status": "blocked",
                "code": "evidence_invalid",
                "reason": f"review dispatch mapping calls_dir mismatch for {req_id}",
            }

    if not os.path.isfile(env_abs) or not os.path.isfile(schema_abs):
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"envelope or schema file missing for GPT review recovery ({req_id})",
        }

    saved_env_sha = str(rmap.get("envelope_sha256") or "").strip().lower()
    saved_schema_sha = str(rmap.get("schema_sha256") or "").strip().lower()
    if not saved_env_sha or not saved_schema_sha:
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"review dispatch mapping lacks envelope_sha256/schema_sha256 for {req_id}",
        }
    cur_env_sha = _sha256_file(env_abs).lower()
    if cur_env_sha != saved_env_sha:
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"envelope_sha256 changed since dispatch for {req_id} ({cur_env_sha} != {saved_env_sha})",
        }
    cur_schema_sha = _sha256_file(schema_abs).lower()
    if cur_schema_sha != saved_schema_sha:
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"schema_sha256 changed since dispatch for {req_id} ({cur_schema_sha} != {saved_schema_sha})",
        }

    tid = str(intent.get("remote_session_id") or "").strip()
    nonce = str(intent.get("binding_nonce") or "").strip()
    rpath = intent.get("rollout_path") or (run_gpt.find_rollout(tid) if tid else None)
    raw_offset = intent.get("rollout_offset")
    try:
        roffset = int(raw_offset)
    except (TypeError, ValueError):
        roffset = -1
    expected_model = str(rmap.get("expected_model") or "").strip()
    if not expected_model:
        return None, {
            "status": "blocked",
            "code": "model_mismatch",
            "reason": f"GPT review recovery for {req_id} lacks expected_model in dispatch mapping",
        }
    node_model = str((node.get("assignee") or {}).get("model") or "").strip()
    if node_model and node_model != expected_model:
        return None, {
            "status": "blocked",
            "code": "model_mismatch",
            "reason": f"review dispatch mapping expected_model {expected_model!r} != node model {node_model!r}",
        }
    intent_model = str(intent.get("model") or "").strip()
    if intent_model and intent_model != expected_model:
        return None, {
            "status": "blocked",
            "code": "model_mismatch",
            "reason": f"review dispatch mapping expected_model {expected_model!r} != intent model {intent_model!r}",
        }

    if not tid or not nonce or not rpath or not os.path.isfile(str(rpath)) or roffset < 0:
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"GPT review recovery for {req_id} lacks bound thread_id/binding_nonce/rollout_path/rollout_offset",
        }

    # Isolate and validate the single bound turn window (unambiguous boundaries,
    # exactly one turn_context, nonce/request binding) BEFORE terminal/model checks
    # so missing/ambiguous/multiple turn boundaries fail closed as evidence_invalid.
    final_message, extract_err = _extract_rollout_final_message(
        str(rpath),
        roffset,
        expected_thread_id=tid,
        expected_nonce=nonce,
        expected_request_id=req_id,
    )
    if extract_err or not final_message:
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"GPT rollout payload recovery failed for {req_id}: {extract_err or 'empty payload'}",
        }

    ev = run_gpt.inspect_rollout_turn_events(
        str(rpath), roffset, expected_nonce=nonce, expected_thread_id=tid
    )
    if ev.get("error"):
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"GPT rollout inspection failed for {req_id}: {ev['error']}",
        }
    if ev.get("saw_turn_context") is not True:
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"GPT rollout turn for {req_id} lacks turn_context boundary",
        }
    if not ev.get("terminal") or str(ev.get("terminal_kind") or "") not in _GPT_SUCCESS_TERMINAL_KINDS:
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"GPT rollout turn for {req_id} has no bound success terminal event",
        }
    if ev.get("nonce_matched") is not True:
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"GPT rollout turn for {req_id} is not bound to binding_nonce",
        }
    if ev.get("thread_id") and str(ev["thread_id"]) != tid:
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"GPT rollout thread_id {ev['thread_id']!r} != {tid!r}",
        }
    if ev.get("request_id") and str(ev["request_id"]) != req_id:
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"GPT rollout request_id {ev['request_id']!r} != {req_id!r}",
        }

    ok_m, actual_model, err_m = run_gpt.verify_rollout_turn_model(
        str(rpath), roffset, expected_model, expected_thread_id=tid
    )
    if not ok_m or not actual_model:
        return None, {
            "status": "blocked",
            "code": "model_mismatch",
            "reason": f"GPT rollout model verification failed for {req_id}: {err_m or 'unknown model'}",
        }

    tmp_val_path: str | None = None
    try:
        os.makedirs(os.path.dirname(res_abs) or ".", exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=os.path.dirname(res_abs) or None,
            prefix=f".{req_id}.recover.",
            suffix=".json",
            delete=False,
        ) as tfh:
            tfh.write(final_message)
            tmp_val_path = tfh.name
        result_data, errors, _warnings = validate_result.validate_files(
            tmp_val_path, schema_path=schema_abs, envelope_path=env_abs
        )
        env = validate_result.load_envelope(env_abs)
    except (OSError, ValueError, TypeError) as exc:
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"GPT review validation failed for {req_id}: {exc}",
        }
    finally:
        if tmp_val_path and os.path.isfile(tmp_val_path):
            try:
                os.unlink(tmp_val_path)
            except OSError:
                pass

    if errors or not isinstance(result_data, dict):
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"GPT review schema/envelope validation failed for {req_id}: {'; '.join(errors[:5])}",
        }
    if result_data.get("request_id") != req_id:
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"GPT review result request_id {result_data.get('request_id')!r} != {req_id!r}",
        }

    if os.path.isfile(res_abs):
        try:
            existing_res = _read_json(res_abs)
        except Exception as exc:  # noqa: BLE001
            return None, {
                "status": "blocked",
                "code": "evidence_invalid",
                "reason": f"existing result_path {res_abs} is unreadable/corrupt: {exc}",
            }
        if existing_res != result_data:
            return None, {
                "status": "blocked",
                "code": "evidence_invalid",
                "reason": f"existing result_path {res_abs} does not match bound rollout payload for {req_id}",
            }

    work_package = str((producer or {}).get("id") or env.get("board_node") or producer_nid or nid)
    prod_attempt = rmap_attempt
    if env.get("board_node") and str(env["board_node"]).strip() != producer_nid:
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"GPT review envelope board_node {env.get('board_node')!r} != {producer_nid!r}",
        }
    if str(env.get("produce_request_id") or "").strip() != produce_req_id:
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"GPT review envelope produce_request_id {env.get('produce_request_id')!r} != {produce_req_id!r}",
        }
    if env.get("request_id") and str(env["request_id"]).strip() != str(req_id):
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"GPT review envelope request_id {env.get('request_id')!r} != {req_id!r}",
        }
    if rmap_milestone and env.get("milestone") and str(env["milestone"]).strip() != rmap_milestone:
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"GPT review envelope milestone {env.get('milestone')!r} != {rmap_milestone!r}",
        }

    rv_args = SimpleNamespace(
        task_id=str(task_id),
        node_id=work_package,
        work_package=work_package,
        attempt=prod_attempt,
        produce_request_id=produce_req_id,
    )
    dc_problem, _resolved_rv = run_gpt.verify_review_delivery_and_binding(proj, rv_args, env)
    if dc_problem:
        return None, {
            "status": "blocked",
            "code": "evidence_invalid",
            "reason": f"GPT review delivery/binding verification failed for {req_id}: {dc_problem}",
        }

    if not os.path.isfile(res_abs):
        _atomic_write_text(res_abs, final_message.rstrip("\n") + "\n")

    res_sha = _sha256_file(res_abs)
    env_sha = cur_env_sha
    art_sha = str(result_data.get("artifact_hash") or "").lower()
    os.makedirs(calls_dir, exist_ok=True)
    events_path = os.path.join(calls_dir, f"{req_id}.events.jsonl")
    events_sha = _sha256_file(events_path) if os.path.isfile(events_path) else None
    binding_path = os.path.join(calls_dir, f"{req_id}.binding.json")
    call_path = os.path.join(calls_dir, f"{req_id}.json")
    now_ts = _now_iso()

    binding = {
        "review_request_id": req_id,
        "produce_request_id": produce_req_id,
        "work_package": work_package,
        "board_task": str(task_id),
        "board_node": work_package,
        "attempt": prod_attempt,
        "schema_valid": True,
        "artifact": env.get("artifact"),
        "artifact_sha256": art_sha,
        "evidence_id": env.get("evidence_id"),
        "evidence_sha256": env.get("evidence_sha256"),
        "envelope_sha256": env_sha,
        "result_sha256": res_sha,
        "final_message_sha256": hashlib.sha256(final_message.encode("utf-8")).hexdigest(),
        "events_sha256": events_sha,
        "rollout_path": str(rpath),
        "rollout_offset": roffset,
        "thread_id": tid,
        "model": actual_model,
        "nonce": nonce,
        "started_at": intent.get("created_at") or now_ts,
        "finished_at": now_ts,
    }
    binding["binding_sha256"] = hashlib.sha256(
        run_gpt.canonical_json(binding).encode("utf-8")
    ).hexdigest()
    _atomic_write_json(binding_path, binding)

    call = {
        "request_id": req_id,
        "protocol_version": 2,
        "status": "ok",
        "ephemeral": False,
        "role": "review",
        "task_owner": REVIEW_OWNER,
        "lane": "codex",
        "model": actual_model,
        "requested_model": expected_model,
        "resolved_model": expected_model,
        "actual_model": actual_model,
        "model_verified": True,
        "milestone": rmap.get("milestone") or env.get("milestone") or node.get("milestone") or intent.get("milestone"),
        "work_package": work_package,
        "board_task": str(task_id),
        "board_node": work_package,
        "attempt": prod_attempt,
        "intent_id": intent.get("intent_id"),
        "produce_request_id": produce_req_id,
        "binding_nonce": nonce,
        "thread_id": tid,
        "rollout_path": str(rpath),
        "rollout_offset": roffset,
        "result_path": res_abs,
        "result_sha256": res_sha,
        "envelope_path": env_abs,
        "envelope_sha256": env_sha,
        "artifact": env.get("artifact"),
        "artifact_sha256": art_sha,
        "evidence_id": env.get("evidence_id"),
        "evidence_sha256": env.get("evidence_sha256"),
        "schema_path": schema_abs,
        "schema_valid": True,
        "final_message": final_message,
        "started_at": intent.get("created_at") or now_ts,
        "finished_at": now_ts,
        "runner_binding_path": os.path.abspath(binding_path),
        "runner_binding_sha256": binding["binding_sha256"],
    }
    _atomic_write_json(call_path, call)
    return call, None


def _collect_and_writeback(
    proj: str,
    task_id: str,
    board: dict[str, Any],
    node: dict[str, Any],
    intent: dict[str, Any],
    receipts_rel: str,
    *,
    collect_fn: Callable[[dict[str, Any], dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Collect/validate completed call and write back idempotently to board by (request_id, attempt)."""
    nid = str(node["id"])
    kind = node.get("kind")
    owner = intent.get("owner")
    req_id = intent.get("request_id")
    attempt_num = intent.get("attempt")

    if collect_fn is not None:
        cres = collect_fn(board, node, intent)
        if cres.get("recorded"):
            ipath, lpath, _intent_nid = _resolve_node_intent_location(proj, task_id, node)
            with run_gemini.node_claim_lock(lpath):
                if os.path.isfile(ipath):
                    cur = _read_json(ipath)
                    if cur.get("request_id") == req_id:
                        cur["phase"] = "recorded"
                        cur["updated_at"] = _now_iso()
                        _atomic_write_json(ipath, cur)
        return cres

    fresh_board = orchestration.load_board(proj, task_id)
    fresh_node = next((n for n in fresh_board.get("nodes", []) if n.get("id") == nid), node)
    rev = int(fresh_board.get("revision") or 0)

    if kind in ("work", "integrate") and fresh_node.get("status") in ("review", "done"):
        prod_req = (fresh_node.get("result") or {}).get("produce_request_id") or (fresh_node.get("result") or {}).get("child_session")
        if prod_req == req_id or fresh_node.get("status") == "done":
            return {"status": "collected", "recorded": True}
    if kind == "review" and fresh_node.get("status") == "done" and (fresh_node.get("review") or {}).get("request_id") == req_id:
        return {"status": "collected", "recorded": True}

    call = _load_canonical_call_record(proj, str(req_id) if req_id else None)
    if call is None and owner == PRODUCTION_OWNER and intent.get("remote_session_id"):
        # Attempt bounded poll/collect only when required produce/review args exist.
        cmd = [
            sys.executable,
            os.path.join(_SCRIPTS_DIR, "run_gemini.py"),
            "--poll-conversation",
            str(intent["remote_session_id"]),
            "--request-id",
            str(req_id),
            "--task-id",
            str(task_id),
            "--node-id",
            nid,
            "--attempt",
            str(attempt_num or 1),
        ]
        if intent.get("binding_nonce"):
            cmd.extend(["--binding-nonce", str(intent["binding_nonce"])])
        if kind in ("work", "integrate"):
            allowed = _node_allowed_paths(proj, node, intent)
            if not allowed:
                return {"status": "outstanding", "reason": "missing produce_artifact for collection"}
            cmd.extend(["--role", "produce", "--sandbox", "workspace-write", "--work-package", nid, "--produce-artifact", allowed[0]])
        else:
            return {"status": "outstanding", "reason": "missing review call record and envelope for collection"}
        proc = subprocess.run(cmd, cwd=proj, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            return {"status": "outstanding", "reason": f"run_gemini poll exited {proc.returncode}"}
        call = _load_canonical_call_record(proj, str(req_id) if req_id else None)

    if call is None and owner == REVIEW_OWNER and kind == "review" and req_id:
        call, mat_err = _materialize_gpt_review_call(
            proj, task_id, fresh_board, fresh_node, intent, str(req_id), attempt_num
        )
        if mat_err is not None:
            return mat_err

    if not call:
        return {"status": "outstanding", "reason": f"call record missing for {req_id}"}
    if req_id and call.get("request_id") and call.get("request_id") != req_id:
        return {"status": "blocked", "code": "evidence_invalid", "reason": f"call record request_id {call.get('request_id')!r} != {req_id!r}"}
    if call.get("status") != "ok":
        return {"status": "blocked", "code": "evidence_invalid", "reason": f"call {req_id} status is {call.get('status')!r}"}
    auth_block = call.get("authority") if isinstance(call.get("authority"), dict) else {}
    if auth_block.get("scope_violation"):
        return {"status": "blocked", "code": "scope_violation", "reason": f"call {req_id} had scope_violation"}

    if kind in ("work", "integrate"):
        if fresh_node.get("status") == "running" and fresh_node.get("attempt") == attempt_num:
            call_owner = call.get("task_owner") or call.get("owner")
            if call_owner and call_owner != PRODUCTION_OWNER:
                return {"status": "blocked", "code": "owner_mismatch", "reason": f"call {req_id} owner is {call_owner!r}"}
            if call.get("role") and call.get("role") != "produce":
                return {"status": "blocked", "code": "evidence_invalid", "reason": f"call {req_id} role is {call.get('role')!r}"}

            disp = call.get("dispatch_intent") if isinstance(call.get("dispatch_intent"), dict) else {}
            call_intent_id = disp.get("intent_id") or call.get("intent_id")
            if intent.get("intent_id") and call_intent_id and call_intent_id != intent.get("intent_id"):
                return {"status": "blocked", "code": "evidence_invalid", "reason": f"call {req_id} intent_id mismatch"}
            call_task = disp.get("task_id") or call.get("task_id")
            if call_task and str(call_task) != str(task_id):
                return {"status": "blocked", "code": "evidence_invalid", "reason": f"call {req_id} task_id mismatch"}
            call_node = disp.get("node_id") or call.get("node_id")
            if call_node and str(call_node) != nid:
                return {"status": "blocked", "code": "evidence_invalid", "reason": f"call {req_id} node_id mismatch"}
            call_attempt = (
                call.get("verified_attempt")
                if call.get("verified_attempt") is not None
                else (disp.get("attempt") if disp.get("attempt") is not None else call.get("attempt"))
            )
            if attempt_num is not None and call_attempt is not None and int(call_attempt) != int(attempt_num):
                return {"status": "blocked", "code": "evidence_old_attempt", "reason": f"call {req_id} attempt mismatch"}
            if intent.get("binding_nonce") and call.get("binding_nonce") and call.get("binding_nonce") != intent.get("binding_nonce"):
                return {"status": "blocked", "code": "evidence_invalid", "reason": f"call {req_id} binding_nonce mismatch"}
            if intent.get("remote_session_id") and call.get("conversation_id") and call.get("conversation_id") != intent.get("remote_session_id"):
                return {"status": "blocked", "code": "evidence_invalid", "reason": f"call {req_id} conversation_id mismatch"}

            call_cwd = call.get("cwd")
            if call_cwd and os.path.abspath(str(call_cwd)) != os.path.abspath(proj):
                return {"status": "blocked", "code": "workspace_mismatch", "reason": f"call {req_id} cwd mismatch"}
            call_ws = call.get("workspace")
            if isinstance(call_ws, dict) and call_ws.get("root"):
                expected_ws = (gate_common.workspace_identity(proj) or {}).get("root") or proj
                if os.path.abspath(str(call_ws["root"])) != os.path.abspath(str(expected_ws)):
                    return {"status": "blocked", "code": "workspace_mismatch", "reason": f"call {req_id} workspace mismatch"}
            head_before = auth_block.get("head_before")
            if intent.get("base_head") and head_before and str(head_before).strip() != str(intent["base_head"]).strip():
                return {"status": "blocked", "code": "head_mismatch", "reason": f"call {req_id} head_before != intent base_head"}

            artifact = call.get("produce_artifact") or (
                (_node_allowed_paths(proj, fresh_node, intent) or [None])[0]
            )
            commit = call.get("commit") or auth_block.get("head_after")
            if not artifact or not commit:
                return {"status": "blocked", "code": "evidence_missing", "reason": f"missing artifact or post-call commit/head_after for board result writeback ({req_id})"}

            commit_ok, commit_err = _verify_git_commit_binding(
                proj, str(commit), base_head=intent.get("base_head")
            )
            if not commit_ok:
                return {"status": "blocked", "code": "evidence_invalid", "reason": commit_err or "invalid post-call commit"}

            expected_art_hash = call.get("produce_artifact_hash")
            if expected_art_hash:
                art_abs = artifact if os.path.isabs(str(artifact)) else os.path.join(proj, str(artifact))
                if not os.path.isfile(art_abs):
                    return {"status": "blocked", "code": "evidence_missing", "reason": f"produce artifact missing: {artifact}"}
                if _sha256_file(art_abs).lower() != str(expected_art_hash).lower():
                    return {"status": "blocked", "code": "evidence_stale", "reason": f"produce artifact hash mismatch for {artifact}"}

            child_model = (fresh_node.get("assignee") or {}).get("model") or call.get("model")
            orchestration.apply_op(
                "result",
                proj,
                task_id,
                expected_revision=rev,
                receipts=receipts_rel,
                node=nid,
                summary=f"Recovered {req_id}",
                artifact=artifact,
                commit=str(commit),
                child_session=req_id,
                child_model=child_model,
            )
    elif kind == "review":
        if not call.get("schema_valid"):
            return {"status": "blocked", "code": "evidence_invalid", "reason": f"review call {req_id} is not schema_valid"}
        if fresh_node.get("status") == "running":
            env_path = (
                call.get("envelope_path")
                or call.get("envelope")
                or intent.get("envelope_path")
                or intent.get("envelope")
                or fresh_node.get("envelope_path")
                or fresh_node.get("envelope")
            )
            res_path = (
                call.get("result_path")
                or call.get("output")
                or intent.get("result_path")
                or fresh_node.get("result_path")
            )
            if not env_path or not res_path:
                return {"status": "outstanding", "reason": f"missing envelope_path/result_path for board review writeback ({req_id})"}
            try:
                orchestration.apply_op(
                    "review",
                    proj,
                    task_id,
                    expected_revision=rev,
                    receipts=receipts_rel,
                    node=nid,
                    request_id=str(req_id),
                    envelope_file=env_path,
                    result_file=res_path,
                )
            except orchestration.BoardError as exc:
                return {"status": "blocked", "code": "review_writeback_failed", "reason": str(exc)}

    ipath, lpath, _intent_nid = _resolve_node_intent_location(proj, task_id, fresh_node)
    with run_gemini.node_claim_lock(lpath):
        if os.path.isfile(ipath):
            cur = _read_json(ipath)
            if cur.get("request_id") == req_id:
                cur["phase"] = "recorded"
                cur["updated_at"] = _now_iso()
                _atomic_write_json(ipath, cur)
    return {"status": "collected", "recorded": True}


def _launch_runner_nonblocking(
    proj: str,
    task_id: str,
    node: dict[str, Any],
    owner: str,
    cmd: list[str],
    *,
    thread_id: str | None = None,
) -> dict[str, Any]:
    """Launch a runner subprocess without blocking recovery or holding recover.lock."""
    nid = str(node["id"])
    attempt_val = node.get("attempt") or 1
    ddir = dispatch_root(proj) / str(task_id)
    ddir.mkdir(parents=True, exist_ok=True)
    log_path = ddir / f"{nid}.a{attempt_val}.{owner}.runner.log"
    popen_kwargs: dict[str, Any] = {
        "cwd": proj,
        "stdin": subprocess.DEVNULL,
        "stderr": subprocess.STDOUT,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    with open(log_path, "ab") as log_fh:
        popen_kwargs["stdout"] = log_fh
        proc = subprocess.Popen(cmd, **popen_kwargs)

    _atomic_write_json(
        _runner_pid_path(proj, task_id, nid),
        {
            "pid": proc.pid,
            "task_id": str(task_id),
            "node_id": nid,
            "attempt": attempt_val,
            "owner": owner,
            "log_path": str(log_path),
            "started_at": _now_iso(),
        },
    )
    rc = proc.poll()
    if rc is None:
        res: dict[str, Any] = {"in_flight": True, "pid": proc.pid, "log_path": str(log_path)}
        if thread_id:
            res["thread_id"] = thread_id
        return res
    if rc != 0:
        tail = ""
        try:
            tail = log_path.read_text(encoding="utf-8", errors="replace").strip()[-240:]
        except OSError:
            pass
        return {
            "blocked": True,
            "code": "runner_failed",
            "reason": f"{os.path.basename(cmd[1])} exited {rc}: {tail}",
        }
    res = {"in_flight": False, "pid": proc.pid, "log_path": str(log_path)}
    if thread_id:
        res["thread_id"] = thread_id
    return res


def _build_gpt_review_runner_cmd(
    *,
    prompt_file: str,
    proj: str,
    env_path: str,
    schema_path: str,
    output_path: str,
    result_path: str,
    milestone: str,
    task_id: str,
    producer_node_id: str,
    producer_attempt: int,
    intent_key: str | None = None,
    request_id: str | None = None,
    produce_request_id: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    calls_dir: str | None = None,
    resume_intent: str | None = None,
) -> list[str]:
    """Build CLI arguments for scripts/run_gpt.py matching its normal review contract."""
    cmd = [
        sys.executable,
        os.path.join(_SCRIPTS_DIR, "run_gpt.py"),
        "--prompt-file",
        str(prompt_file),
        "--cd",
        proj,
        "--role",
        "review",
        "--sandbox",
        "read-only",
        "--envelope",
        str(env_path),
        "--schema",
        str(schema_path),
        "--output",
        str(output_path),
        "--result-path",
        str(result_path),
        "--milestone",
        str(milestone),
        "--task-id",
        str(task_id),
        "--node-id",
        str(producer_node_id),
        "--work-package",
        str(producer_node_id),
        "--attempt",
        str(int(producer_attempt)),
    ]
    if intent_key:
        cmd.extend(["--intent-key", str(intent_key)])
    if request_id:
        cmd.extend(["--request-id", str(request_id)])
    if produce_request_id:
        cmd.extend(["--produce-request-id", str(produce_request_id)])
    if model:
        cmd.extend(["--model", str(model)])
    if effort:
        cmd.extend(["--effort", str(effort)])
    if calls_dir:
        cmd.extend(["--calls-dir", str(calls_dir)])
    if resume_intent:
        cmd.extend(["--resume-intent", str(resume_intent)])
    return cmd


def _default_dispatch_runner(
    proj: str,
    task_id: str,
    board: dict[str, Any],
    node: dict[str, Any],
    intent: dict[str, Any] | None,
    receipts_rel: str,
    *,
    is_restart: bool = False,
) -> dict[str, Any]:
    """Claim board node and launch supported runner non-blockingly, or block cleanly."""
    nid = str(node["id"])
    kind = node.get("kind")
    owner = REVIEW_OWNER if kind == "review" else PRODUCTION_OWNER

    # Ensure board node is running if currently ready/pending/rework/failed.
    if node.get("status") in ("pending", "ready", "rework", "failed"):
        try:
            fresh_board = orchestration.load_board(proj, task_id)
            orchestration.apply_op(
                "start",
                proj,
                task_id,
                expected_revision=int(fresh_board.get("revision") or 0),
                receipts=receipts_rel,
                node=nid,
            )
            board = orchestration.load_board(proj, task_id)
            node = next((n for n in board.get("nodes", []) if n.get("id") == nid), node)
        except orchestration.BoardError as exc:
            return {"blocked": True, "code": f"board_start_{exc.code}", "reason": str(exc)}

    prompt_file = (
        node.get("prompt_file")
        or (intent or {}).get("prompt_file")
        or os.path.join(proj, "_work", "prompts", task_id, f"{nid}.md")
    )
    if not os.path.isfile(str(prompt_file)):
        return {
            "blocked": True,
            "code": "missing_dispatch_inputs",
            "reason": f"prompt_file not found for {owner} dispatch of {nid}: {prompt_file}",
        }

    if owner == PRODUCTION_OWNER:
        allowed = _node_allowed_paths(proj, node, intent)
        if not allowed:
            return {
                "blocked": True,
                "code": "missing_dispatch_inputs",
                "reason": f"produce_artifact/allowed_paths missing for {nid}",
            }
        cmd = [
            sys.executable,
            os.path.join(_SCRIPTS_DIR, "run_gemini.py"),
            "--prompt-file",
            str(prompt_file),
            "--cd",
            proj,
            "--role",
            "produce",
            "--sandbox",
            "workspace-write",
            "--work-package",
            nid,
            "--produce-artifact",
            allowed[0],
            "--task-id",
            str(task_id),
            "--node-id",
            nid,
            "--attempt",
            str(node.get("attempt") or 1),
        ]
        if is_restart and intent and intent.get("intent_id"):
            cmd.extend(["--resume-intent", str(intent["intent_id"])])
        return _launch_runner_nonblocking(proj, task_id, node, owner, cmd)

    # REVIEW_OWNER (GPT)
    rmap = _load_review_dispatch_map(proj, task_id, nid) or {}
    env_path = (
        rmap.get("envelope_path")
        or node.get("envelope_path")
        or node.get("envelope")
        or (intent or {}).get("envelope_path")
        or (intent or {}).get("envelope")
    )
    schema_path = next(
        (
            cand
            for cand in (
                rmap.get("schema_path"),
                node.get("schema_path"),
                node.get("schema") if isinstance(node.get("schema"), str) else None,
                (intent or {}).get("schema_path"),
                (intent or {}).get("schema") if isinstance((intent or {}).get("schema"), str) else None,
            )
            if isinstance(cand, str) and cand.strip()
        ),
        None,
    )
    res_path = rmap.get("result_path") or node.get("result_path") or (intent or {}).get("result_path")
    milestone = rmap.get("milestone") or node.get("milestone") or (intent or {}).get("milestone")
    if not all([env_path, schema_path, res_path, milestone]):
        return {
            "blocked": True,
            "code": "missing_dispatch_inputs",
            "reason": f"GPT review dispatch for {nid} requires envelope, schema, result_path, and milestone",
        }

    env_abs = env_path if os.path.isabs(str(env_path)) else os.path.abspath(os.path.join(proj, str(env_path)))
    schema_abs = schema_path if os.path.isabs(str(schema_path)) else os.path.abspath(os.path.join(proj, str(schema_path)))
    res_abs = res_path if os.path.isabs(str(res_path)) else os.path.abspath(os.path.join(proj, str(res_path)))
    try:
        env_info = validate_result.load_envelope(env_abs) if os.path.isfile(env_abs) else {}
    except Exception:  # noqa: BLE001
        env_info = {}

    nodes_by_id = {n["id"]: n for n in board.get("nodes", []) if isinstance(n, dict) and n.get("id")}
    producer_nid = str(
        rmap.get("producer_node_id")
        or node.get("reviews")
        or env_info.get("board_node")
        or ""
    ).strip()
    if not producer_nid:
        return {
            "blocked": True,
            "code": "missing_dispatch_inputs",
            "reason": f"GPT review dispatch for {nid} requires producer node id (node.reviews or envelope.board_node)",
        }
    producer = nodes_by_id.get(producer_nid)
    prod_attempt = (
        producer.get("attempt")
        if producer and producer.get("attempt") is not None
        else (env_info.get("attempt") or rmap.get("attempt") or node.get("attempt") or 1)
    )
    produce_req_id = str(
        rmap.get("produce_request_id") or env_info.get("produce_request_id") or ""
    ).strip() or None
    req_id = str(
        (intent or {}).get("request_id")
        or env_info.get("request_id")
        or rmap.get("request_id")
        or run_gpt.new_request_id()
    ).strip()
    expected_model = str(
        rmap.get("expected_model")
        or (node.get("assignee") or {}).get("model")
        or (intent or {}).get("model")
        or run_gpt.config_value("model", "gpt-6.2-sol")
    ).strip()
    effort = str(
        rmap.get("effort")
        or (node.get("assignee") or {}).get("effort")
        or (intent or {}).get("effort")
        or run_gpt.config_value("model_reasoning_effort", "medium")
    ).strip()
    output_path = str(
        rmap.get("output_path")
        or os.path.join(proj, "_work", "review", req_id, "output.json")
    )
    calls_dir = str(rmap.get("calls_dir") or os.path.join(proj, "_work", "calls"))

    _persist_review_dispatch_inputs(
        proj,
        task_id,
        nid,
        {
            "schema": 1,
            "task_id": str(task_id),
            "review_node_id": nid,
            "producer_node_id": producer_nid,
            "attempt": int(prod_attempt),
            "review_attempt": int(node.get("attempt") or 1),
            "request_id": req_id,
            "produce_request_id": produce_req_id,
            "expected_model": expected_model,
            "effort": effort,
            "milestone": str(milestone),
            "prompt_file": os.path.abspath(str(prompt_file)),
            "envelope_path": env_abs,
            "envelope_sha256": _sha256_file(env_abs) if os.path.isfile(env_abs) else None,
            "schema_path": schema_abs,
            "schema_sha256": _sha256_file(schema_abs) if os.path.isfile(schema_abs) else None,
            "output_path": os.path.abspath(output_path),
            "result_path": res_abs,
            "calls_dir": os.path.abspath(calls_dir),
            "intent_key": nid,
            "intent_path": str(run_gpt.intent_file_path(proj, task_id, nid)),
            "intent_lock_path": str(run_gpt.intent_lock_path(proj, task_id, nid)),
            "created_at": _now_iso(),
        },
    )

    cmd = _build_gpt_review_runner_cmd(
        prompt_file=str(prompt_file),
        proj=proj,
        env_path=env_abs,
        schema_path=schema_abs,
        output_path=output_path,
        result_path=res_abs,
        milestone=str(milestone),
        task_id=str(task_id),
        producer_node_id=producer_nid,
        producer_attempt=int(prod_attempt),
        intent_key=nid,
        request_id=req_id,
        produce_request_id=produce_req_id,
        model=expected_model,
        effort=effort,
        calls_dir=calls_dir,
        resume_intent=(str(intent["intent_id"]) if is_restart and intent and intent.get("intent_id") else None),
    )
    return _launch_runner_nonblocking(
        proj,
        task_id,
        node,
        owner,
        cmd,
        thread_id=(intent or {}).get("remote_session_id"),
    )


def _verify_durable_claim(
    proj: str,
    task_id: str,
    node: dict[str, Any] | str,
    prior_request_id: str | None,
) -> tuple[bool, dict[str, Any] | None]:
    """Verify after runner invocation (outside lock) that a durable intent claim exists."""
    if isinstance(node, dict):
        ipath, lpath, _intent_nid = _resolve_node_intent_location(proj, task_id, node)
    else:
        ipath = run_gemini.intent_file_path(proj, task_id, str(node))
        lpath = run_gemini.intent_lock_path(proj, task_id, str(node))
    with run_gemini.node_claim_lock(lpath):
        if not os.path.isfile(ipath):
            return False, None
        cur = _read_json(ipath)
    if prior_request_id and cur.get("request_id") == prior_request_id and cur.get("phase") == "claimed":
        return True, cur
    return bool(cur.get("intent_id") and cur.get("request_id")), cur


def recover_task(
    project: str,
    task_id: str,
    *,
    runtime: dict[str, Any] | None = None,
    gemini_client: Any = None,
    rollout_search_timeout: float = DEFAULT_ROLLOUT_SEARCH_TIMEOUT,
    receipts: str | None = None,
    reconcile_fn: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
    dispatch_fn: Callable[[dict[str, Any], dict[str, Any], dict[str, Any] | None], dict[str, Any]] | None = None,
    collect_fn: Callable[[dict[str, Any], dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
    authority_fn: Callable[[dict[str, Any]], tuple[bool, str | None, str | None]] | None = None,
) -> dict[str, Any]:
    """Reconcile one active board task non-blockingly and compute next recovery state."""
    proj = os.path.abspath(project)
    board = orchestration.load_board(proj, task_id)
    receipts_rel = receipts or _default_receipts_path(proj, task_id)
    nodes = board.get("nodes", [])
    nodes_by_id = {n["id"]: n for n in nodes if isinstance(n, dict) and n.get("id")}

    actions: dict[str, list[dict[str, Any]]] = {
        "waited": [],
        "skipped": [],
        "resumed": [],
        "restarted_with_migration": [],
        "newly_dispatched": [],
        "blocked": [],
    }
    pending_checks: list[dict[str, Any]] = []
    in_flight_nodes: list[dict[str, Any]] = []

    def _unlocks_for(nid: str) -> list[str]:
        return [n["id"] for n in nodes if nid in (n.get("depends_on") or [])]

    def _check_authority(node_obj: dict[str, Any]) -> tuple[bool, str | None, str | None]:
        if authority_fn is not None:
            return authority_fn(node_obj)
        return _default_authority_check(proj, board, node_obj)

    for node in nodes:
        nid = node["id"]
        kind = node.get("kind")
        status = node.get("status")
        assignee = (node.get("assignee") or {}).get("agent")

        if status == "done":
            actions["skipped"].append({"task_id": task_id, "node_id": nid, "reason": "already_done"})
            continue

        if kind in ("work", "integrate") and assignee not in (None, "", PRODUCTION_OWNER):
            actions["blocked"].append({
                "task_id": task_id,
                "node_id": nid,
                "code": "deepseek_production_forbidden" if assignee == "deepseek" else "owner_mismatch",
                "reason": f"{kind} node must be owned by gemini, got {assignee!r}",
            })
            continue

        if kind in ("work", "integrate") and status == "review":
            dc_ok, dc_reason = orchestration._delivery_check_status(proj, board, node)
            if not dc_ok:
                pending_checks.append({
                    "task_id": task_id,
                    "node_id": nid,
                    "artifact": (node.get("result") or {}).get("artifact"),
                    "reason": dc_reason,
                })
            continue

        # Phase A: Inspect & classify under node_claim_lock, then release lock BEFORE runner calls.
        ipath, lpath, _intent_nid = _resolve_node_intent_location(proj, task_id, node)
        intent: dict[str, Any] | None = None
        rec: dict[str, Any] | None = None
        prep_block: tuple[str, str] | None = None

        with run_gemini.node_claim_lock(lpath):
            intent, ipath, lpath = _load_intent_for_node(proj, task_id, node)
            if intent is not None:
                rec = (
                    reconcile_fn(node, intent)
                    if reconcile_fn is not None
                    else classify_intent_state(
                        intent,
                        runtime=runtime,
                        gemini_client=gemini_client,
                        rollout_search_timeout=rollout_search_timeout,
                    )
                )
                if rec.get("intent_updated"):
                    intent["updated_at"] = _now_iso()
                    _atomic_write_json(ipath, intent)

                cls = rec.get("classification")
                if cls == "done":
                    rec_action = _reconcile_recorded_against_board(node, intent)
                    if rec_action == "writeback":
                        cls = "completed"
                        rec = {**rec, "classification": "completed"}
                    elif rec_action == "re_dispatch":
                        cls = "re_dispatch"
                        rec = {**rec, "classification": "re_dispatch"}

                if cls in ("interrupted", "never_sent") and status == "running" and _is_launched_runner_alive(proj, task_id, node):
                    cls = "running"
                    rec = {
                        **rec,
                        "classification": "running",
                        "termination_proof": None,
                        "code": "remote_still_active",
                        "reason": f"launched runner process for {nid} is still alive",
                    }

                if cls in ("interrupted", "never_sent"):
                    bind_probs = _bind_intent_to_board(
                        proj,
                        task_id,
                        node,
                        intent,
                        check_head=(intent.get("owner") == PRODUCTION_OWNER),
                    )
                    if bind_probs:
                        prep_block = ("intent_board_mismatch", "; ".join(bind_probs))
                    elif intent.get("owner") == PRODUCTION_OWNER:
                        ok_ws, ws_probs, partial = verify_gemini_checkpoint_and_workspace(
                            proj, intent, node=node, task_id=task_id
                        )
                        if not ok_ws:
                            prep_block = ("unknown_dirty_workspace", "; ".join(ws_probs))
                        elif cls == "interrupted":
                            migrate_gemini_context(
                                proj,
                                intent,
                                partial_files=partial,
                                node=node,
                                reason="interrupted",
                            )
        # node_claim_lock is now RELEASED before any runner/collector/board mutation!

        if prep_block is not None:
            actions["blocked"].append({
                "task_id": task_id,
                "node_id": nid,
                "code": prep_block[0],
                "reason": prep_block[1],
            })
            continue

        if intent is not None and rec is not None:
            cls = rec.get("classification")
            if cls == "done":
                actions["skipped"].append({"task_id": task_id, "node_id": nid, "reason": "already_recorded"})
                continue
            if cls == "running":
                in_flight_nodes.append({
                    "task_id": task_id,
                    "node_id": nid,
                    "owner": intent.get("owner"),
                    "unlocks": _unlocks_for(nid),
                })
                continue
            if cls == "completed":
                cres = _collect_and_writeback(
                    proj, task_id, board, node, intent, receipts_rel, collect_fn=collect_fn
                )
                cstatus = cres.get("status")
                if cstatus == "blocked":
                    actions["blocked"].append({
                        "task_id": task_id,
                        "node_id": nid,
                        "code": cres.get("code") or "collect_blocked",
                        "reason": cres.get("reason") or "call collection/writeback blocked",
                    })
                elif cstatus == "outstanding":
                    actions["waited"].append({
                        "task_id": task_id,
                        "node_id": nid,
                        "owner": intent.get("owner"),
                        "result": "outstanding",
                        "reason": cres.get("reason"),
                    })
                    in_flight_nodes.append({
                        "task_id": task_id,
                        "node_id": nid,
                        "owner": intent.get("owner"),
                        "unlocks": _unlocks_for(nid),
                    })
                else:
                    actions["waited"].append({
                        "task_id": task_id,
                        "node_id": nid,
                        "owner": intent.get("owner"),
                        "result": "collected",
                    })
                continue
            if cls == "blocked":
                actions["blocked"].append({
                    "task_id": task_id,
                    "node_id": nid,
                    "code": rec.get("code") or "unknown",
                    "reason": rec.get("reason") or "intent reconciliation blocked",
                })
                continue
            if cls in ("interrupted", "never_sent"):
                # Unified predecessor eligibility & authority check before EVERY restart!
                ev_ok, ev_code, ev_reason = verify_predecessor_evidence(proj, board, node)
                if not ev_ok:
                    actions["blocked"].append({
                        "task_id": task_id,
                        "node_id": nid,
                        "code": ev_code or "evidence_blocked",
                        "reason": ev_reason or "predecessor evidence gate failed",
                    })
                    continue
                auth_ok, auth_code, auth_reason = _check_authority(node)
                if not auth_ok:
                    actions["blocked"].append({
                        "task_id": task_id,
                        "node_id": nid,
                        "code": auth_code or "authority_l1_required",
                        "reason": auth_reason or "authority guard denied restart",
                    })
                    continue

                owner = intent.get("owner")
                prior_req = intent.get("request_id")
                dres = (
                    dispatch_fn(board, node, intent)
                    if dispatch_fn is not None
                    else _default_dispatch_runner(
                        proj, task_id, board, node, intent, receipts_rel, is_restart=True
                    )
                )
                if dres.get("blocked"):
                    actions["blocked"].append({
                        "task_id": task_id,
                        "node_id": nid,
                        "code": dres.get("code") or "dispatch_blocked",
                        "reason": dres.get("reason") or "restart dispatch blocked",
                    })
                    continue
                _verify_durable_claim(proj, task_id, node, prior_req)
                if owner == PRODUCTION_OWNER:
                    actions["restarted_with_migration"].append({
                        "task_id": task_id,
                        "node_id": nid,
                        "owner": PRODUCTION_OWNER,
                        "new_conversation_id": dres.get("conversation_id"),
                    })
                    if dres.get("in_flight"):
                        in_flight_nodes.append({
                            "task_id": task_id,
                            "node_id": nid,
                            "owner": PRODUCTION_OWNER,
                            "unlocks": _unlocks_for(nid),
                        })
                elif owner == REVIEW_OWNER:
                    actions["resumed"].append({
                        "task_id": task_id,
                        "node_id": nid,
                        "owner": REVIEW_OWNER,
                        "thread_id": dres.get("thread_id") or intent.get("remote_session_id"),
                    })
                    if dres.get("in_flight"):
                        in_flight_nodes.append({
                            "task_id": task_id,
                            "node_id": nid,
                            "owner": REVIEW_OWNER,
                            "unlocks": _unlocks_for(nid),
                        })
                continue

        # No active intent (or recorded intent superseded by rework/failed):
        if intent is None and status == "running":
            runner_rec = _read_launched_runner_record(proj, task_id, node)
            if runner_rec is not None and not runner_rec.get("alive"):
                tail = runner_rec.get("log_tail") or ""
                owner_name = runner_rec.get("owner") or assignee or (REVIEW_OWNER if kind == "review" else PRODUCTION_OWNER)
                actions["blocked"].append({
                    "task_id": task_id,
                    "node_id": nid,
                    "code": "runner_exited_before_claim",
                    "reason": (
                        f"launched {owner_name} runner pid={runner_rec.get('pid')} exited before creating "
                        f"dispatch intent for {nid}" + (f": {tail}" if tail else "")
                    ),
                })
                continue
            in_flight_nodes.append({
                "task_id": task_id,
                "node_id": nid,
                "owner": assignee or (REVIEW_OWNER if kind == "review" else PRODUCTION_OWNER),
                "unlocks": _unlocks_for(nid),
            })
            continue

        # Phase B: Check ready / pending / rework / failed nodes for successor unlocking
        if status in ("pending", "ready", "rework", "failed"):
            if kind == "review":
                producer = nodes_by_id.get(node.get("reviews") or "")
                if producer and producer.get("status") == "review":
                    dc_ok, dc_reason = orchestration._delivery_check_status(proj, board, producer)
                    if not dc_ok:
                        if not any(c["node_id"] == producer["id"] for c in pending_checks):
                            pending_checks.append({
                                "task_id": task_id,
                                "node_id": producer["id"],
                                "artifact": (producer.get("result") or {}).get("artifact"),
                                "reason": dc_reason,
                            })
                        continue
            deps_done = all(
                (
                    (nodes_by_id.get(d) or {}).get("status") == "review"
                    if (kind == "review" and d == node.get("reviews"))
                    else (nodes_by_id.get(d) or {}).get("status") == "done"
                )
                for d in (node.get("depends_on") or [])
            )
            if not deps_done and status == "pending":
                continue

            # Unified predecessor eligibility check for ALL node kinds!
            ev_ok, ev_code, ev_reason = verify_predecessor_evidence(proj, board, node)
            if not ev_ok:
                actions["blocked"].append({
                    "task_id": task_id,
                    "node_id": nid,
                    "code": ev_code or "evidence_blocked",
                    "reason": ev_reason or "predecessor evidence gate failed",
                })
                continue

            auth_ok, auth_code, auth_reason = _check_authority(node)
            if not auth_ok:
                actions["blocked"].append({
                    "task_id": task_id,
                    "node_id": nid,
                    "code": auth_code or "authority_l1_required",
                    "reason": auth_reason or "authority guard denied dispatch",
                })
                continue

            dres = (
                dispatch_fn(board, node, None)
                if dispatch_fn is not None
                else _default_dispatch_runner(
                    proj, task_id, board, node, None, receipts_rel, is_restart=False
                )
            )
            if dres.get("blocked"):
                actions["blocked"].append({
                    "task_id": task_id,
                    "node_id": nid,
                    "code": dres.get("code") or "dispatch_blocked",
                    "reason": dres.get("reason") or "dispatch blocked",
                })
                continue
            owner = REVIEW_OWNER if kind == "review" else PRODUCTION_OWNER
            actions["newly_dispatched"].append({
                "task_id": task_id,
                "node_id": nid,
                "kind": kind,
                "owner": owner,
            })
            if dres.get("in_flight"):
                in_flight_nodes.append({
                    "task_id": task_id,
                    "node_id": nid,
                    "owner": owner,
                    "unlocks": _unlocks_for(nid),
                })

    # Re-load board if mutations may have happened, or evaluate current state.
    all_done = all(n.get("status") == "done" for n in nodes) and not in_flight_nodes and not pending_checks
    if pending_checks:
        rec_status = "needs_delivery_check"
    elif in_flight_nodes:
        rec_status = "waiting_in_flight"
    elif actions["newly_dispatched"] or actions["resumed"] or actions["restarted_with_migration"]:
        rec_status = "progressed"
    elif all_done and not actions["blocked"]:
        rec_status = "completed"
    elif any(w.get("result") == "collected" for w in actions["waited"]) and not actions["blocked"]:
        rec_status = "progressed"
    else:
        rec_status = "blocked"

    state_payload = {
        "schema": SCHEMA,
        "task_id": task_id,
        "status": rec_status,
        "pending_checks": pending_checks,
        "in_flight_nodes": in_flight_nodes,
        "actions": actions,
        "receipts": receipts_rel,
        "updated_at": _now_iso(),
    }
    _atomic_write_json(recover_state_path(proj, task_id), state_payload)
    return state_payload


def recover_workflow(
    project: str | os.PathLike[str],
    *,
    task: str | None = None,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
    **kwargs: Any,
) -> dict[str, Any]:
    """Public controlled entry point for `coordination workflow recover`."""
    proj = os.path.abspath(project)
    try:
        with acquire_recover_lock(proj, timeout=lock_timeout):
            task_ids = _active_board_task_ids(proj, task_filter=task)
            recovered_tasks: list[str] = []
            pending_checks: list[dict[str, Any]] = []
            in_flight_nodes: list[dict[str, Any]] = []
            merged_actions: dict[str, list[dict[str, Any]]] = {
                "waited": [],
                "skipped": [],
                "resumed": [],
                "restarted_with_migration": [],
                "newly_dispatched": [],
                "blocked": [],
            }
            statuses: list[str] = []
            for tid in task_ids:
                res = recover_task(proj, tid, **kwargs)
                recovered_tasks.append(tid)
                statuses.append(res["status"])
                pending_checks.extend(res["pending_checks"])
                in_flight_nodes.extend(res["in_flight_nodes"])
                for k, items in res["actions"].items():
                    merged_actions[k].extend(items)

            if pending_checks:
                overall = "needs_delivery_check"
            elif in_flight_nodes:
                overall = "waiting_in_flight"
            elif any(s == "progressed" for s in statuses):
                overall = "progressed"
            elif not task_ids or all(s == "completed" for s in statuses):
                overall = "completed"
            else:
                overall = "blocked"

            return {
                "ok": True,
                "code": 0,
                "op": "recover",
                "status": overall,
                "recovered_tasks": recovered_tasks,
                "pending_checks": pending_checks,
                "in_flight_nodes": in_flight_nodes,
                "actions": merged_actions,
            }
    except RecoveryLockError as exc:
        return {
            "ok": False,
            "code": 3,
            "op": "recover",
            "status": "locked",
            "error_code": exc.code,
            "message": exc.message,
        }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="v3.4.2 multi-model recovery engine")
    sub = parser.add_subparsers(dest="command", required=True)
    rec = sub.add_parser("recover", help="Reconcile and advance interrupted workflows")
    rec.add_argument("--project", default=".", help="Project root directory")
    rec.add_argument("--task", default=None, help="Optional single task_id to recover")
    rec.add_argument("--json", action="store_true", help="Emit JSON output")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "recover":
        result = recover_workflow(args.project, task=args.task)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(f"recover: status={result.get('status')} tasks={result.get('recovered_tasks')}")
        return int(result.get("code", 0))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

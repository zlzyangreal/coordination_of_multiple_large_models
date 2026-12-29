#!/usr/bin/env python3
"""Multi-model interruption recovery and idempotent reconciliation engine (WP3)."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import agent_sessions  # noqa: E402
import antigravity_local as ag  # noqa: E402
import gate_common  # noqa: E402
import orchestration  # noqa: E402
import review_budget  # noqa: E402
import run_gemini  # noqa: E402
import run_gpt  # noqa: E402

SCHEMA = 1
PRODUCTION_OWNER = "gemini"
REVIEW_OWNER = "gpt"
VALID_TERMINATION_PROOFS = frozenset(
    {"never_sent", "remote_terminated", "remote_cancelled_confirmed"}
)
TERMINAL_RECOVER_STATUSES = frozenset({"completed", "blocked"})
DEFAULT_ROLLOUT_SEARCH_TIMEOUT = 2.0
DEFAULT_LOCK_TIMEOUT = 5.0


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


@contextlib.contextmanager
def acquire_recover_lock(project: str | os.PathLike[str], timeout: float = DEFAULT_LOCK_TIMEOUT):
    """Acquire cross-process workflow recovery lock; fail-closed if already held."""
    lpath = recover_lock_path(project)
    lpath.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.0, float(timeout))
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lpath), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            payload = json.dumps({"pid": os.getpid(), "at": _now_iso()}, ensure_ascii=False)
            os.write(fd, payload.encode("utf-8"))
            break
        except FileExistsError:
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
            lpath.unlink()
        except OSError:
            pass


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

    if phase in ("claimed", "failed", "interrupted") and not cid and not submitted:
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
    if (phase == "submitting" or submitted) and not cid:
        if not nonce:
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": None,
                "recovered_rollout_path": None,
                "code": "ambiguous_submission",
                "reason": "submitting intent lacks remote_session_id and binding_nonce",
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
                "reason": "submitting intent has no handle and no matching conversation was found",
                "intent_updated": False,
            }
        cid = found["conversation_id"]
        existing["remote_session_id"] = cid
        existing["phase"] = "dispatched"
        intent_updated = True

    if cid:
        inspector = inspect_fn or ag.inspect_conversation
        if runtime is None and inspect_fn is None:
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": cid,
                "recovered_rollout_path": None,
                "code": "reconcile_error",
                "reason": "gemini runtime unavailable for GetConversation inspection",
                "intent_updated": intent_updated,
            }
        try:
            info = inspector(runtime, gemini_client, cid, nonce=nonce)
        except Exception as exc:  # noqa: BLE001
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": cid,
                "recovered_rollout_path": None,
                "code": "reconcile_error",
                "reason": f"GetConversation failed for {cid}: {exc}",
                "intent_updated": intent_updated,
            }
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

    if phase in ("claimed", "failed", "interrupted") and not tid and not submitted:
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
    if (phase == "submitting" or submitted) and not tid:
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
            # Codex has no authoritative negative-submission endpoint; timeout => blocked.
            return {
                "classification": "blocked",
                "termination_proof": None,
                "recovered_session_id": None,
                "recovered_rollout_path": None,
                "code": "ambiguous_submission",
                "reason": f"codex rollout lookup timed out with no matching record for {req_id}",
                "intent_updated": False,
            }
        tid = found["thread_id"]
        existing["remote_session_id"] = tid
        existing["rollout_path"] = found.get("rollout_path")
        existing["phase"] = "dispatched"
        intent_updated = True

    if tid:
        rpath = existing.get("rollout_path") or run_gpt.find_rollout(tid)
        roffset = int(existing.get("rollout_offset") or 0)
        if rpath and os.path.isfile(rpath):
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
            if ev.get("terminal"):
                tkind = str(ev.get("terminal_kind") or "")
                is_failure = tkind in {
                    "turn.failed",
                    "turn.aborted",
                    "turn_failed",
                    "turn_aborted",
                    "error",
                }
                return {
                    "classification": "interrupted" if is_failure else "completed",
                    "termination_proof": "remote_terminated",
                    "recovered_session_id": tid,
                    "recovered_rollout_path": rpath,
                    "code": None,
                    "reason": None,
                    "intent_updated": intent_updated,
                }
        if existing.get("turn_reaped") is True and not pid_alive:
            return {
                "classification": "interrupted",
                "termination_proof": "remote_cancelled_confirmed",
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
            "code": "remote_still_active",
            "reason": f"GPT turn {req_id} (thread={tid}) lacks terminal event at >= {roffset}",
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


def verify_gemini_checkpoint_and_workspace(
    project: str | os.PathLike[str],
    intent: dict[str, Any],
    *,
    cwd: str | os.PathLike[str] | None = None,
) -> tuple[bool, list[str], dict[str, str]]:
    """Verify trusted checkpoint ownership and dirty workspace attribution for Gemini."""
    if intent.get("owner") != PRODUCTION_OWNER:
        return False, [f"owner_mismatch:{intent.get('owner')}"], {}
    work_dir = os.path.abspath(cwd or project)
    allowed = intent.get("allowed_paths") or []
    try:
        dirty_paths = run_gemini.git_dirty_paths(work_dir)
    except run_gemini.DispatchClaimError as exc:
        return False, [f"{exc.code}:{exc.message}"], {}

    if not dirty_paths:
        # Clean workspace: verify HEAD matches base_head if set.
        base_head = intent.get("base_head")
        if base_head:
            try:
                head = run_gemini.git_head(work_dir)
            except run_gemini.DispatchClaimError as exc:
                return False, [f"{exc.code}:{exc.message}"], {}
            if head != base_head:
                return False, [f"head_mismatch:{head}!={base_head}"], {}
        checkpoint = intent.get("checkpoint_files") or intent.get("known_partial_files") or {}
        return True, [], dict(checkpoint)

    problems = run_gemini.reconcile_dirty_workspace(
        work_dir,
        intent,
        expected_task_id=intent.get("task_id"),
        expected_node_id=intent.get("node_id"),
        expected_attempt=intent.get("attempt"),
        allowed_paths=allowed,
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
    reason: str = "interrupted",
) -> dict[str, Any]:
    """Write a bounded recovery context capsule for Gemini (never transfers ownership)."""
    if intent.get("owner") != PRODUCTION_OWNER:
        raise RecoveryError(
            "owner_mismatch",
            f"context migration forbidden for owner={intent.get('owner')!r}",
        )
    files = partial_files if partial_files is not None else (
        intent.get("known_partial_files") or intent.get("checkpoint_files") or {}
    )
    return agent_sessions.write_recovery_capsule(
        project,
        PRODUCTION_OWNER,
        prior_conversation_id=intent.get("remote_session_id"),
        work_package=work_package or intent.get("node_id"),
        target_artifact=intent.get("allowed_paths") or [],
        completed_steps=completed_steps or [],
        partial_files=files,
        review_notes=review_notes or [],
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


def _verify_review_unit_adopted(
    project: str,
    rev_node: dict[str, Any],
    prod_node: dict[str, Any] | None,
    attempts_by_req: dict[str, dict[str, Any]],
    events: list[dict[str, Any]],
) -> tuple[bool, str | None, str | None]:
    """Verify board review done + independent GPT review call + after=adopted event."""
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

    adopt_ev = _latest_adopt_event(events, rev_req)
    if adopt_ev is None:
        return False, "evidence_not_adopted", f"missing adopt event for review {rev_req}"
    decision = adopt_ev.get("after")
    if decision == "pending":
        return False, "evidence_pending", f"review {rev_req} adoption is pending"
    if decision == "rejected":
        return False, "evidence_rejected", f"review {rev_req} adoption was rejected"
    if decision != "adopted":
        return False, "evidence_not_adopted", f"review {rev_req} adoption is {decision!r}"

    started_at = str(rev_attempt.get("started_at") or "")
    adopted_at = str(adopt_ev.get("at") or "")
    if started_at and adopted_at and adopted_at < started_at:
        return False, "evidence_stale", f"adopt event for {rev_req} predates review start"

    return True, None, None


def verify_predecessor_evidence(
    project: str | os.PathLike[str],
    board: dict[str, Any],
    node: dict[str, Any],
) -> tuple[bool, str | None, str | None]:
    """Gate successor WP unlocking on predecessor production AND adopted GPT review."""
    proj = os.path.abspath(project)
    nodes_by_id = {n["id"]: n for n in board.get("nodes", []) if isinstance(n, dict) and n.get("id")}
    attempts = gate_common.all_attempts(proj)
    attempts_by_req = {
        str(a.get("request_id")): a for a in attempts if a.get("request_id")
    }
    events = gate_common.read_events(proj)

    for dep_id in node.get("depends_on") or []:
        dep = nodes_by_id.get(dep_id)
        if not dep:
            return False, "missing_dependency", f"dependency {dep_id} not found on board"
        if dep.get("status") != "done":
            return False, "dependency_not_done", f"dependency {dep_id} status is {dep.get('status')!r}"

        if dep.get("kind") in ("work", "integrate"):
            res = dep.get("result") or {}
            prod_req = res.get("produce_request_id")
            if not prod_req:
                return False, "evidence_missing", f"predecessor {dep_id} lacks produce_request_id"
            prod_call = attempts_by_req.get(prod_req)
            if not prod_call:
                return False, "evidence_missing", f"production call record missing for {prod_req}"
            if prod_call.get("status") != "ok":
                return False, "evidence_invalid", f"production call {prod_req} status is {prod_call.get('status')!r}"
            prod_raw = prod_call.get("raw") if isinstance(prod_call.get("raw"), dict) else prod_call
            prod_owner = prod_call.get("task_owner") or prod_raw.get("task_owner") or prod_call.get("owner") or prod_raw.get("owner")
            if prod_owner not in (None, PRODUCTION_OWNER):
                return False, "owner_mismatch", f"production call {prod_req} not owned by gemini"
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

            dc = dep.get("delivery_check")
            if isinstance(dc, dict) and dc.get("verdict") in ("pending_confirm", "aborted", "fail"):
                return False, f"evidence_{dc['verdict']}", f"predecessor {dep_id} delivery_check is {dc['verdict']}"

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

        elif dep.get("kind") == "review":
            prod_node = nodes_by_id.get(dep.get("reviews") or "")
            ok, code, reason = _verify_review_unit_adopted(
                proj, dep, prod_node, attempts_by_req, events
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


def _default_receipts_path(project: str, task_id: str) -> str:
    return os.path.join("_work", "orchestration", f"{task_id}.receipts.jsonl")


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

    # Phase A: Per-node reconciliation under node-level locks (never hold global lock while polling)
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

        lpath = run_gemini.intent_lock_path(proj, task_id, nid)
        with run_gemini.node_claim_lock(lpath):
            intent = _load_node_intent(proj, task_id, nid)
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
                    _atomic_write_json(run_gemini.intent_file_path(proj, task_id, nid), intent)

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
                    # Window 4: remote finished; backfill/collect if board still running.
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
                    owner = intent.get("owner")
                    if owner == PRODUCTION_OWNER:
                        ok_ws, ws_probs, partial = verify_gemini_checkpoint_and_workspace(proj, intent)
                        if not ok_ws:
                            actions["blocked"].append({
                                "task_id": task_id,
                                "node_id": nid,
                                "code": "unknown_dirty_workspace",
                                "reason": "; ".join(ws_probs),
                            })
                            continue
                        if cls == "interrupted":
                            migrate_gemini_context(proj, intent, partial_files=partial, reason="interrupted")
                        if dispatch_fn is not None:
                            dres = dispatch_fn(board, node, intent)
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
                        else:
                            actions["restarted_with_migration"].append({
                                "task_id": task_id,
                                "node_id": nid,
                                "owner": PRODUCTION_OWNER,
                                "new_conversation_id": None,
                            })
                        continue
                    if owner == REVIEW_OWNER:
                        if dispatch_fn is not None:
                            dres = dispatch_fn(board, node, intent)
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
                        else:
                            actions["resumed"].append({
                                "task_id": task_id,
                                "node_id": nid,
                                "owner": REVIEW_OWNER,
                                "thread_id": intent.get("remote_session_id"),
                            })
                        continue

            # No intent file yet: check if node is currently running on board
            if status == "running":
                in_flight_nodes.append({
                    "task_id": task_id,
                    "node_id": nid,
                    "owner": assignee or (REVIEW_OWNER if kind == "review" else PRODUCTION_OWNER),
                    "unlocks": _unlocks_for(nid),
                })
                continue

        # Phase B: Check ready / pending nodes for successor unlocking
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
                (nodes_by_id.get(d) or {}).get("status") == "done"
                for d in (node.get("depends_on") or [])
            )
            if not deps_done and status == "pending":
                continue

            if kind in ("work", "integrate"):
                ev_ok, ev_code, ev_reason = verify_predecessor_evidence(proj, board, node)
                if not ev_ok:
                    actions["blocked"].append({
                        "task_id": task_id,
                        "node_id": nid,
                        "code": ev_code or "evidence_blocked",
                        "reason": ev_reason or "predecessor evidence gate failed",
                    })
                    continue

            if authority_fn is not None:
                auth_ok, auth_code, auth_reason = authority_fn(node)
                if not auth_ok:
                    actions["blocked"].append({
                        "task_id": task_id,
                        "node_id": nid,
                        "code": auth_code or "authority_l1_required",
                        "reason": auth_reason or "authority guard denied dispatch",
                    })
                    continue

            if dispatch_fn is not None:
                dres = dispatch_fn(board, node, None)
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

    all_done = all(n.get("status") == "done" for n in nodes) and not in_flight_nodes and not pending_checks
    if pending_checks:
        rec_status = "needs_delivery_check"
    elif in_flight_nodes:
        rec_status = "waiting_in_flight"
    elif actions["newly_dispatched"] or actions["resumed"] or actions["restarted_with_migration"]:
        rec_status = "progressed"
    elif all_done and not actions["blocked"]:
        rec_status = "completed"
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

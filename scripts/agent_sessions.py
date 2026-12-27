#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Per-model isolated context workspaces and persistent session state.

Maintains `<project>/_work/agents/<agent>/{workspace.json,session.json,context.md}`
using only the Python standard library. Does not copy project source code.
Fails closed on corrupt state or disallowed session-creation reasons.
"""
from __future__ import annotations

import contextlib
import json
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 1

NEW_SESSION_REASONS = (
    "initial",
    "model_switch",
    "context_full",
    "session_error",
    "task_isolation",
)

GEMINI_REUSE_LIMITATION = (
    "Antigravity 2.43.1 public ConversationService exposes Create/Get/List/Update/Delete only; "
    "agentapi send-message --as-user is restricted to sidecars."
)

AGENT_SPECS = {
    "gpt": {
        "lane": "codex",
        "owner_role": "independent_supervisor+strategic_advisor",
        "reuse_supported": True,
        "reuse_limitation": None,
    },
    "gemini": {
        "lane": "gemini",
        "owner_role": "primary_production_engineer+technical_research_and_design",
        "reuse_supported": False,
        "reuse_limitation": GEMINI_REUSE_LIMITATION,
    },
}

DEFAULT_CAPSULE_LIMIT = 1800
MAX_HISTORY_ITEMS = 100
MAX_CONTEXT_ENTRIES = 6


class AgentSessionError(RuntimeError):
    """Fail-closed error for invalid reasons, agents, or corrupt session state."""

    def __init__(self, code: str, message: str):
        self.code = str(code)
        self.message = str(message)
        super().__init__(f"{self.code}: {self.message}")


@dataclass
class SessionSelection:
    mode: str  # "resume" or "new"
    session_id: str | None
    new_session_reason: str | None
    reuse_supported: bool
    reuse_limitation: str | None
    session_mode: str
    session_key: str
    session_file: str
    previous_session_id: str | None = None
    reason_detail: str | None = None


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def canonical_path(path: str | os.PathLike[str]) -> str:
    return os.path.realpath(os.path.abspath(str(path)))


def norm_path(path: str | os.PathLike[str] | None) -> str | None:
    if not path:
        return None
    return os.path.normcase(canonical_path(path))


def validate_agent(agent: str) -> str:
    key = str(agent or "").strip().lower()
    if key == "codex":
        key = "gpt"
    if key not in AGENT_SPECS:
        raise AgentSessionError("invalid_agent", f"unsupported agent {agent!r}; expected 'gpt' or 'gemini'")
    return key


def validate_new_session_reason(reason: str | None) -> str | None:
    if reason is None:
        return None
    val = str(reason).strip()
    if val not in NEW_SESSION_REASONS:
        raise AgentSessionError(
            "invalid_reason",
            f"invalid new_session_reason {reason!r}; allowed: {', '.join(NEW_SESSION_REASONS)}",
        )
    return val


def task_owner_for(role: str | None, agent: str | None = None, lane: str | None = None) -> str:
    r = str(role or "").strip().lower()
    if r == "probe":
        return "probe"
    if r in ("review", "plan-review"):
        return "gpt"
    if r in ("lead", "plan"):
        return "deepseek"
    if r == "produce":
        a = str(agent or "").strip().lower()
        l = str(lane or "").strip().lower()
        if a == "gemini" or l == "gemini":
            return "gemini"
        return "deepseek"
    return "deepseek"


def agent_dir(project: str | os.PathLike[str], agent: str) -> Path:
    key = validate_agent(agent)
    return Path(canonical_path(project)) / "_work" / "agents" / key


def workspace_file_path(project: str | os.PathLike[str], agent: str) -> str:
    return str(agent_dir(project, agent) / "workspace.json")


def session_file_path(project: str | os.PathLike[str], agent: str) -> str:
    return str(agent_dir(project, agent) / "session.json")


def context_file_path(project: str | os.PathLike[str], agent: str) -> str:
    return str(agent_dir(project, agent) / "context.md")


def _atomic_write_text(path: str | Path, text: str) -> str:
    target = Path(os.path.abspath(str(path)))
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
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
    return str(target)


def _atomic_write_json(path: str | Path, data: dict) -> str:
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    return _atomic_write_text(path, text)


@contextlib.contextmanager
def _state_lock(lock_path: Path, timeout: float = 10.0):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    fd = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.write(fd, f"{os.getpid()} {now_iso()}\n".encode("utf-8"))
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise AgentSessionError("lock_timeout", f"timed out waiting for lock {lock_path}")
            time.sleep(0.05)
    try:
        yield
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            lock_path.unlink()
        except OSError:
            pass


def _read_json_strict(path: Path, expected_kind: str) -> dict | None:
    if not path.exists():
        return None
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise AgentSessionError("corrupt_state", f"cannot read {expected_kind} {path}: {exc}") from exc
    if not raw.strip():
        raise AgentSessionError("corrupt_state", f"empty {expected_kind} file: {path}")
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise AgentSessionError("corrupt_state", f"invalid JSON in {expected_kind} {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise AgentSessionError("corrupt_state", f"{expected_kind} must be a JSON object: {path}")
    if data.get("schema") != SCHEMA_VERSION:
        raise AgentSessionError("corrupt_state", f"unsupported schema version in {path}: {data.get('schema')!r}")
    return data


def load_workspace(project: str | os.PathLike[str], agent: str) -> dict | None:
    path = Path(workspace_file_path(project, agent))
    return _read_json_strict(path, "workspace.json")


def load_session(project: str | os.PathLike[str], agent: str) -> dict | None:
    path = Path(session_file_path(project, agent))
    data = _read_json_strict(path, "session.json")
    if data is not None:
        history = data.get("history")
        if history is not None and not isinstance(history, list):
            raise AgentSessionError("corrupt_state", f"session.json history must be a list: {path}")
        active = data.get("active")
        if active is not None and not isinstance(active, dict):
            raise AgentSessionError("corrupt_state", f"session.json active must be an object: {path}")
    return data


def save_workspace(
    project: str | os.PathLike[str],
    agent: str,
    *,
    workspace: str,
    model: str | None = None,
) -> dict:
    key = validate_agent(agent)
    spec = AGENT_SPECS[key]
    proj_root = canonical_path(project)
    ws_root = canonical_path(workspace)
    path = Path(workspace_file_path(proj_root, key))
    existing = load_workspace(proj_root, key)
    now = now_iso()
    payload = {
        "schema": SCHEMA_VERSION,
        "agent": key,
        "lane": spec["lane"],
        "owner_role": spec["owner_role"],
        "model": model or (existing or {}).get("model"),
        "project_root": proj_root,
        "canonical_workspace": ws_root,
        "code_isolation": "shared_worktree",
        "context_dir": str(agent_dir(proj_root, key)),
        "created_at": (existing or {}).get("created_at") or now,
        "updated_at": now,
    }
    _atomic_write_json(path, payload)
    return payload


def save_session(project: str | os.PathLike[str], agent: str, data: dict) -> dict:
    key = validate_agent(agent)
    if not isinstance(data, dict):
        raise AgentSessionError("invalid_state", "session payload must be a dict")
    payload = dict(data)
    payload["schema"] = SCHEMA_VERSION
    payload["agent"] = key
    payload["lane"] = AGENT_SPECS[key]["lane"]
    payload["updated_at"] = now_iso()
    _atomic_write_json(session_file_path(project, key), payload)
    return payload


def select_session(
    project: str | os.PathLike[str],
    agent: str,
    *,
    model: str,
    effort: str | None,
    workspace: str,
    explicit_reason: str | None = None,
    rollout_checker=None,
) -> SessionSelection:
    """Select whether to resume an active session or start a new one.

    Fail-closed on corrupt state or invalid explicit_reason. Never allows reusing
    a session bound to a different model, effort, or workspace.
    """
    key = validate_agent(agent)
    spec = AGENT_SPECS[key]
    reason_arg = validate_new_session_reason(explicit_reason)
    ws_canon = canonical_path(workspace)
    sess_file = session_file_path(project, key)
    sess_key = f"{spec['lane']}:{ws_canon}"

    state = load_session(project, key)
    active = (state or {}).get("active") if state else None
    prev_id = active.get("session_id") if isinstance(active, dict) else None

    if not spec["reuse_supported"]:
        if reason_arg:
            reason = reason_arg
        elif not state or not active:
            reason = "initial"
        elif norm_path(active.get("workspace")) != norm_path(ws_canon):
            reason = "task_isolation"
        elif active.get("model") != model or (
            effort and active.get("effort") and active.get("effort") != effort
        ):
            reason = "model_switch"
        elif active.get("status") != "active":
            reason = "session_error"
        else:
            reason = "task_isolation"
        return SessionSelection(
            mode="new",
            session_id=None,
            new_session_reason=reason,
            reuse_supported=False,
            reuse_limitation=spec["reuse_limitation"],
            session_mode="new_conversation_with_context_capsule",
            session_key=sess_key,
            session_file=sess_file,
            previous_session_id=prev_id,
            reason_detail="platform does not expose public conversation continuation",
        )

    if reason_arg:
        return SessionSelection(
            mode="new",
            session_id=None,
            new_session_reason=reason_arg,
            reuse_supported=True,
            reuse_limitation=None,
            session_mode="new_thread",
            session_key=sess_key,
            session_file=sess_file,
            previous_session_id=prev_id,
            reason_detail=f"explicit --new-session-reason={reason_arg}",
        )

    if not state or not active or not active.get("session_id"):
        return SessionSelection(
            mode="new",
            session_id=None,
            new_session_reason="initial",
            reuse_supported=True,
            reuse_limitation=None,
            session_mode="new_thread",
            session_key=sess_key,
            session_file=sess_file,
            previous_session_id=prev_id,
            reason_detail="no prior active session",
        )

    if active.get("status") != "active":
        return SessionSelection(
            mode="new",
            session_id=None,
            new_session_reason="session_error",
            reuse_supported=True,
            reuse_limitation=None,
            session_mode="new_thread",
            session_key=sess_key,
            session_file=sess_file,
            previous_session_id=prev_id,
            reason_detail=f"prior session status={active.get('status')!r}",
        )

    if norm_path(active.get("workspace")) != norm_path(ws_canon):
        return SessionSelection(
            mode="new",
            session_id=None,
            new_session_reason="task_isolation",
            reuse_supported=True,
            reuse_limitation=None,
            session_mode="new_thread",
            session_key=sess_key,
            session_file=sess_file,
            previous_session_id=prev_id,
            reason_detail="workspace changed",
        )

    if (
        active.get("model") != model
        or (active.get("actual_model") and active.get("actual_model") != model)
        or (effort and active.get("effort") and active.get("effort") != effort)
    ):
        return SessionSelection(
            mode="new",
            session_id=None,
            new_session_reason="model_switch",
            reuse_supported=True,
            reuse_limitation=None,
            session_mode="new_thread",
            session_key=sess_key,
            session_file=sess_file,
            previous_session_id=prev_id,
            reason_detail="model or effort changed",
        )

    if rollout_checker is not None:
        ok, detail = rollout_checker(active["session_id"], model)
        if not ok:
            return SessionSelection(
                mode="new",
                session_id=None,
                new_session_reason="session_error",
                reuse_supported=True,
                reuse_limitation=None,
                session_mode="new_thread",
                session_key=sess_key,
                session_file=sess_file,
                previous_session_id=prev_id,
                reason_detail=detail or "rollout validation failed",
            )

    return SessionSelection(
        mode="resume",
        session_id=str(active["session_id"]),
        new_session_reason=None,
        reuse_supported=True,
        reuse_limitation=None,
        session_mode="resume_thread",
        session_key=sess_key,
        session_file=sess_file,
        previous_session_id=prev_id,
        reason_detail="same workspace, exact model, active verified thread",
    )


def context_capsule(
    project: str | os.PathLike[str],
    agent: str,
    limit: int = DEFAULT_CAPSULE_LIMIT,
) -> str:
    """Return a bounded context capsule from `_work/agents/<agent>/context.md`, or ''."""
    path = Path(context_file_path(project, agent))
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return ""
    if not text:
        return ""
    if len(text) > limit:
        text = text[: max(0, limit - 18)].rstrip() + "\n... [truncated]"
    return f"<!-- MMC-CONTEXT-CAPSULE agent={validate_agent(agent)} -->\n{text}\n<!-- /MMC-CONTEXT-CAPSULE -->"


def _render_context_md(
    agent: str,
    workspace: str,
    history: list[dict],
    latest_summary: str | None = None,
) -> str:
    spec = AGENT_SPECS[agent]
    recent = history[-MAX_CONTEXT_ENTRIES:]
    lines = [
        f"# Agent Context Capsule ({agent})",
        "",
        f"- lane: {spec['lane']}",
        f"- owner_role: {spec['owner_role']}",
        f"- canonical_workspace: {workspace}",
        f"- updated_at: {now_iso()}",
        "",
        "## Recent Calls & Ownership",
    ]
    for item in recent:
        sid = item.get("session_id") or "-"
        lines.append(
            f"- {item.get('request_id')} | role={item.get('role')} | owner={item.get('task_owner')} "
            f"| model={item.get('actual_model') or item.get('resolved_model')} "
            f"| status={item.get('status')} | session={sid}"
        )
    if latest_summary:
        clean = " ".join(str(latest_summary).split())[:360]
        if clean:
            lines.extend(["", "## Latest Conclusion Snippet", clean])
    return "\n".join(lines).rstrip() + "\n"


def update_session(
    project: str | os.PathLike[str],
    agent: str,
    *,
    request_id: str,
    role: str,
    requested_model: str,
    resolved_model: str,
    actual_model: str | None,
    model_verified: bool,
    effort: str,
    workspace: str,
    session_id: str | None,
    session_reused: bool,
    new_session_reason: str | None,
    status: str,
    started_at: str,
    finished_at: str,
    summary: str | None = None,
) -> dict:
    """Atomically update workspace.json, session.json, and context.md after a call."""
    key = validate_agent(agent)
    if new_session_reason is not None:
        validate_new_session_reason(new_session_reason)
    spec = AGENT_SPECS[key]
    proj_root = canonical_path(project)
    ws_canon = canonical_path(workspace)
    lock_path = agent_dir(proj_root, key) / ".session.lock"
    owner = task_owner_for(role, agent=key, lane=spec["lane"])

    with _state_lock(lock_path):
        save_workspace(proj_root, key, workspace=ws_canon, model=resolved_model)
        existing = load_session(proj_root, key) or {
            "schema": SCHEMA_VERSION,
            "agent": key,
            "lane": spec["lane"],
            "workspace": ws_canon,
            "active": None,
            "history": [],
        }
        history = list(existing.get("history") or [])
        entry = {
            "request_id": request_id,
            "role": role,
            "task_owner": owner,
            "requested_model": requested_model,
            "resolved_model": resolved_model,
            "actual_model": actual_model,
            "model_verified": bool(model_verified),
            "effort": effort,
            "session_id": session_id,
            "session_reused": bool(session_reused),
            "new_session_reason": new_session_reason,
            "status": status,
            "workspace": ws_canon,
            "started_at": started_at,
            "finished_at": finished_at,
        }
        history.append(entry)
        if len(history) > MAX_HISTORY_ITEMS:
            history = history[-MAX_HISTORY_ITEMS:]

        prev_active = existing.get("active") if isinstance(existing.get("active"), dict) else {}
        prev_turns = int(prev_active.get("turn_count") or 0) if session_reused else 0
        is_usable = bool(status == "ok" and model_verified and session_id)
        active_status = "active" if is_usable else "invalidated"

        active_block = {
            "session_id": session_id,
            "model": resolved_model,
            "requested_model": requested_model,
            "actual_model": actual_model,
            "model_verified": bool(model_verified),
            "effort": effort,
            "workspace": ws_canon,
            "status": active_status,
            "reuse_supported": spec["reuse_supported"],
            "reuse_limitation": spec["reuse_limitation"],
            "turn_count": prev_turns + 1,
            "last_request_id": request_id,
            "new_session_reason": new_session_reason,
            "updated_at": finished_at or now_iso(),
        }

        updated = {
            "schema": SCHEMA_VERSION,
            "agent": key,
            "lane": spec["lane"],
            "workspace": ws_canon,
            "project_root": proj_root,
            "session_id": session_id,
            "model": resolved_model,
            "effort": effort,
            "reuse_supported": spec["reuse_supported"],
            "reuse_limitation": spec["reuse_limitation"],
            "new_session_reason": new_session_reason,
            "active": active_block,
            "history": history,
            "updated_at": now_iso(),
        }
        save_session(proj_root, key, updated)
        ctx_text = _render_context_md(key, ws_canon, history, latest_summary=summary)
        _atomic_write_text(context_file_path(proj_root, key), ctx_text)
        return updated

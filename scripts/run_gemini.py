#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""The single protected entry point for local Gemini (Antigravity App) calls.

Same governance contract as run_gpt.py: persistent call record, plan/review gates,
facts check, review budget, schema validation, artifact capture and explicit roles.
No HTTP second path and no fallback to another lane exists here.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import antigravity_local as ag  # noqa: E402
import agent_sessions  # noqa: E402
import gate_common as common  # noqa: E402
import run_gpt  # noqa: E402
import validate_result  # noqa: E402
try:
    import review_budget
except Exception:  # noqa: BLE001
    review_budget = None
try:
    import model_config
except Exception:  # noqa: BLE001
    model_config = None

REVIEW_ROLES = ("review", "plan-review")
RAW_REPLY = "raw"


def now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def atomic_write(path, text):
    path = os.path.abspath(path)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return path


def sha256_text(text):
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def extract_json_message(text):
    raw = str(text or "").strip()
    fenced = re.fullmatch(r"```(?:json)?\s*\n?(.*?)\n?```", raw, re.S | re.I)
    candidate = fenced.group(1).strip() if fenced else raw
    try:
        obj = json.loads(candidate)
    except ValueError as exc:
        raise ValueError(f"final message is not a single JSON object: {exc}") from exc
    if not isinstance(obj, dict):
        raise ValueError("review result must be a JSON object")
    return obj


def allowed_output_path(project, request_id, role, path):
    root = os.path.realpath(project)
    real = os.path.realpath(path)
    if role in REVIEW_ROLES:
        expected = os.path.realpath(os.path.join(root, "_work", "review", request_id))
    elif role == "plan":
        expected = os.path.realpath(os.path.join(root, "_work", "plan", "rounds", request_id))
    else:
        expected = os.path.realpath(os.path.join(root, "_work", "out", request_id))
    if os.path.commonpath([real, expected]) != expected:
        raise ValueError(f"{role} output must be inside the request directory {expected}")
    return real


def role_policy_problem(role, probe=False):
    if probe or role == "probe":
        return None
    if role in ("plan", "review", "plan-review"):
        return (f"policy_denied: Gemini lane is not allowed for role {role!r}; "
                "DeepSeek owns planning and GPT owns independent review/plan-review. "
                "Gemini is the primary production and technical research/solution design engineer; "
                "Gemini also remediates its own designs and code")
    return None


def verify_gemini_planner_models(planner_models, resolved_model):
    """Verify every PLANNER_RESPONSE.model in the current turn matches resolved_model."""
    if not isinstance(planner_models, list) or not planner_models:
        return False, None, "model_mismatch: no PLANNER_RESPONSE.model recorded in transcript"
    for item in planner_models:
        if not isinstance(item, str) or not item.strip():
            return False, None, "model_mismatch: empty or missing PLANNER_RESPONSE.model in transcript step"
        if item.strip() != resolved_model:
            return False, item.strip(), f"model_mismatch: expected {resolved_model!r}, got {item.strip()!r} in {planner_models!r}"
    return True, resolved_model, None


def build_binding(kind, record, raw_message):
    binding = {
        "kind": kind,
        "request_id": record["request_id"],
        "work_package": record.get("work_package"),
        "artifact": record.get("produce_artifact") or record.get("artifact"),
        "artifact_sha256": record.get("produce_artifact_hash") or record.get("artifact_sha256"),
        "final_message_sha256": sha256_text(raw_message.rstrip()),
        "events_sha256": record.get("events_sha256"),
        "transcript_path": record.get("transcript_path"),
        "transcript_sha256": record.get("transcript_sha256"),
        "conversation_id": record.get("conversation_id"),
        "nonce": record.get("binding_nonce"),
        "model": record.get("model"),
        "lane": "gemini",
        "started_at": record.get("started_at"),
        "finished_at": record.get("finished_at"),
    }
    if kind == "review":
        binding.update({"review_request_id": record["request_id"],
                        "produce_request_id": record.get("produce_request_id"),
                        "envelope_sha256": record.get("envelope_sha256"),
                        "result_sha256": record.get("result_sha256")})
    binding["binding_sha256"] = sha256_text(canonical_json({k: v for k, v in binding.items() if k != "binding_sha256"}))
    return binding


class DispatchClaimError(Exception):
    """Fail-closed error during dispatch intent claim or reconciliation."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def _git_run(cwd, *args):
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _git_lines(cwd, *args):
    rc, out, _ = _git_run(cwd, *args)
    if rc != 0:
        return []
    return [line for line in out.splitlines() if line.strip()]


def _norm_rel(cwd, path):
    real_cwd = os.path.realpath(cwd)
    real_path = os.path.realpath(path if os.path.isabs(path) else os.path.join(real_cwd, path))
    try:
        rel = os.path.relpath(real_path, real_cwd)
    except ValueError:
        rel = real_path
    return rel.replace("\\", "/")


def validate_single_produce_artifact(raw_artifact):
    """Enforce a single declared artifact path (reject multi-file aggregates)."""
    raw = str(raw_artifact or "").strip()
    if not raw:
        raise ValueError("a produce call needs --produce-artifact")
    if any(sep in raw for sep in (",", ";", "\n", "\r")):
        raise ValueError("produce --produce-artifact must be a single path, not a multi-file list")
    return os.path.abspath(raw)


def path_in_allowed(cwd, path, allowed_paths):
    """Return True if path (relative to cwd or absolute) falls within allowed_paths."""
    real_cwd = os.path.realpath(cwd)
    candidate = path if os.path.isabs(path) else os.path.join(real_cwd, path)
    real_cand = os.path.normcase(os.path.realpath(candidate))
    for allowed in allowed_paths or ():
        real_allowed = os.path.normcase(os.path.realpath(allowed))
        if real_cand == real_allowed:
            return True
        if os.path.isdir(real_allowed) or str(allowed).endswith(("/", "\\")):
            prefix = real_allowed.rstrip("\\/") + os.sep
            if real_cand.startswith(prefix):
                return True
    return False


def _parse_porcelain_entries(lines):
    """Parse `git -c core.quotePath=false status --porcelain=v1` lines."""
    entries = []
    for line in lines:
        if len(line) < 4:
            continue
        xy = line[:2]
        rest = line[3:]
        if " -> " in rest:
            src, dst = rest.split(" -> ", 1)
            entries.append((xy, src.strip(), dst.strip()))
        else:
            entries.append((xy, rest.strip(), None))
    return entries


def _parse_name_status_entries(lines):
    """Parse `git -c core.quotePath=false diff --name-status` or `diff-tree` lines."""
    entries = []
    for line in lines:
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        status = parts[0].strip()
        if len(parts) >= 3 and status.startswith(("R", "C")):
            entries.append((status, parts[1].strip(), parts[2].strip()))
        else:
            entries.append((status, parts[1].strip(), None))
    return entries


def _collect_ignored_hashes(cwd, exclude_rel_prefixes=()):
    """Collect SHA-256 hashes for ignored files under cwd, excluding runner-owned bookkeeping."""
    lines = _git_lines(cwd, "-c", "core.quotePath=false", "status", "--ignored", "--porcelain=v1")
    hashes = {}
    real_cwd = os.path.realpath(cwd)
    norm_excludes = tuple(p.replace("\\", "/").strip("/") for p in exclude_rel_prefixes if p)

    def _is_excluded(rel_path):
        norm = rel_path.replace("\\", "/").lstrip("./")
        for pref in norm_excludes:
            if norm == pref or norm.startswith(pref + "/"):
                return True
        return False

    for xy, p1, _ in _parse_porcelain_entries(lines):
        if xy != "!!":
            continue
        rel = p1.replace("\\", "/").rstrip("/")
        if _is_excluded(rel):
            continue
        full = os.path.realpath(os.path.join(real_cwd, rel))
        if os.path.isfile(full):
            hashes[rel] = common.sha256_file(full) if common else ag.sha256_file(full)
        elif os.path.isdir(full):
            for root_dir, _dirs, files in os.walk(full):
                for fname in sorted(files):
                    fpath = os.path.join(root_dir, fname)
                    frel = _norm_rel(real_cwd, fpath)
                    if _is_excluded(frel):
                        continue
                    try:
                        hashes[frel] = common.sha256_file(fpath) if common else ag.sha256_file(fpath)
                    except OSError:
                        hashes[frel] = "__UNREADABLE__"
    return hashes


def capture_workspace_snapshot(cwd, exclude_ignored_prefixes=()):
    """Capture complete workspace state: HEAD, staged, unstaged, untracked, and ignored hashes."""
    rc, head_out, _ = _git_run(cwd, "rev-parse", "HEAD")
    head = head_out.strip() if rc == 0 else None
    porcelain = _git_lines(cwd, "-c", "core.quotePath=false", "status", "--porcelain=v1", "-uall")
    staged = _git_lines(cwd, "-c", "core.quotePath=false", "diff", "--cached", "--name-status")
    unstaged = _git_lines(cwd, "-c", "core.quotePath=false", "diff", "--name-status")
    ignored_hashes = _collect_ignored_hashes(cwd, exclude_rel_prefixes=exclude_ignored_prefixes)
    return {
        "head": head,
        "porcelain": porcelain,
        "staged": staged,
        "unstaged": unstaged,
        "ignored_hashes": ignored_hashes,
    }


def reconcile_dirty_workspace(cwd, intent, allowed_paths):
    """Verify dirty workspace attribution against a trusted checkpoint before resuming."""
    if not isinstance(intent, dict):
        return ["invalid_resume_intent"]
    if intent.get("owner") != "gemini":
        return [f"owner_mismatch:{intent.get('owner')}"]
    if intent.get("phase") not in ("interrupted", "failed", "blocked"):
        return [f"invalid_resume_phase:{intent.get('phase')}"]
    rc, head_out, _ = _git_run(cwd, "rev-parse", "HEAD")
    current_head = head_out.strip() if rc == 0 else None
    if intent.get("base_head") and current_head != intent.get("base_head"):
        return [f"unknown_dirty_workspace:head_mismatch({current_head}!={intent.get('base_head')})"]

    porcelain = _git_lines(cwd, "-c", "core.quotePath=false", "status", "--porcelain=v1", "-uall")
    if not porcelain:
        return []

    entries = _parse_porcelain_entries(porcelain)
    conflict_codes = {"UU", "AA", "DD", "AU", "UA", "DU", "UD"}
    dirty_paths = []
    for xy, p1, p2 in entries:
        if xy in conflict_codes or "U" in xy:
            return [f"unknown_dirty_workspace:conflict({xy}:{p1})"]
        for p in (p1, p2):
            if p:
                if not path_in_allowed(cwd, p, allowed_paths):
                    return [f"scope_violation:{p}"]
                dirty_paths.append(p)

    checkpoint = intent.get("checkpoint_files")
    if not isinstance(checkpoint, dict) or not checkpoint:
        checkpoint = intent.get("known_partial_files")
    if not isinstance(checkpoint, dict) or not checkpoint:
        return ["ambiguous_dirty_attribution:missing_trusted_checkpoint"]

    norm_cp = {}
    for k, v in checkpoint.items():
        norm_cp[_norm_rel(cwd, k)] = v

    for p in dirty_paths:
        rel = _norm_rel(cwd, p)
        if rel not in norm_cp:
            return [f"ambiguous_dirty_attribution:untracked_in_checkpoint({rel})"]
        expected_hash = norm_cp[rel]
        full = os.path.realpath(os.path.join(os.path.realpath(cwd), rel))
        if os.path.isfile(full):
            actual_hash = common.sha256_file(full) if common else ag.sha256_file(full)
            if actual_hash != expected_hash:
                return [f"ambiguous_dirty_attribution:external_modification({rel})"]
        else:
            if expected_hash not in ("__DELETED__", None):
                return [f"ambiguous_dirty_attribution:missing_or_renamed({rel})"]
    return []


def verify_complete_scope(cwd, pre_snap, post_snap, allowed_paths, allow_commit=False):
    """Verify HEAD, per-commit diffs, staged, unstaged, untracked, and ignored paths."""
    violations = []
    pre_head = pre_snap.get("head")
    post_head = post_snap.get("head")
    commits_checked = []

    if pre_head and post_head and post_head != pre_head:
        if not allow_commit:
            violations.append(f"head_moved_without_commit_authorization:{pre_head}->{post_head}")
        else:
            rc_anc, _, _ = _git_run(cwd, "merge-base", "--is-ancestor", pre_head, post_head)
            if rc_anc != 0:
                violations.append(f"non_fast_forward_head_movement:{pre_head}->{post_head}")
            else:
                commits = _git_lines(cwd, "rev-list", f"{pre_head}..{post_head}")
                for commit in commits:
                    commits_checked.append(commit)
                    diff_lines = _git_lines(
                        cwd, "-c", "core.quotePath=false",
                        "diff-tree", "--no-commit-id", "--name-status", "-r", "-m", "--root", commit,
                    )
                    for _st, p1, p2 in _parse_name_status_entries(diff_lines):
                        for p in (p1, p2):
                            if p and not path_in_allowed(cwd, p, allowed_paths):
                                violations.append(f"commit:{commit[:12]}:{p}")

    dirty_paths = []
    for _xy, p1, p2 in _parse_porcelain_entries(post_snap.get("porcelain") or []):
        for p in (p1, p2):
            if p:
                dirty_paths.append(p)
                if not path_in_allowed(cwd, p, allowed_paths):
                    violations.append(f"dirty:{p}")

    staged_paths = []
    for _st, p1, p2 in _parse_name_status_entries(post_snap.get("staged") or []):
        for p in (p1, p2):
            if p:
                staged_paths.append(p)
                if not path_in_allowed(cwd, p, allowed_paths):
                    violations.append(f"staged:{p}")

    pre_ign = pre_snap.get("ignored_hashes") or {}
    post_ign = post_snap.get("ignored_hashes") or {}
    ignored_changes = []
    for key in sorted(set(pre_ign) | set(post_ign)):
        if pre_ign.get(key) != post_ign.get(key):
            ignored_changes.append(key)
            if not path_in_allowed(cwd, key, allowed_paths):
                violations.append(f"ignored:{key}")

    # Deduplicate preserving order
    seen = set()
    unique_violations = []
    for v in violations:
        if v not in seen:
            seen.add(v)
            unique_violations.append(v)

    receipt = {
        "ok": not unique_violations,
        "allow_commit": bool(allow_commit),
        "pre_head": pre_head,
        "post_head": post_head,
        "commits_checked": commits_checked,
        "dirty_paths": sorted(set(dirty_paths)),
        "staged_paths": sorted(set(staged_paths)),
        "ignored_changes": ignored_changes,
        "allowed_paths": [os.path.abspath(p) for p in (allowed_paths or ())],
        "violations": unique_violations,
    }
    return unique_violations, receipt


def collect_checkpoint_files(cwd, allowed_paths):
    """Build {rel_path: sha256} checkpoint for existing files within allowed_paths."""
    cp = {}
    for allowed in allowed_paths or ():
        if os.path.isfile(allowed):
            rel = _norm_rel(cwd, allowed)
            cp[rel] = common.sha256_file(allowed) if common else ag.sha256_file(allowed)
        elif os.path.isdir(allowed):
            for root_dir, _dirs, files in os.walk(allowed):
                for fname in sorted(files):
                    fpath = os.path.join(root_dir, fname)
                    rel = _norm_rel(cwd, fpath)
                    cp[rel] = common.sha256_file(fpath) if common else ag.sha256_file(fpath)
    return cp


def extract_tool_calls(steps):
    """Extract concise tool_calls summary from parsed transcript_full.jsonl steps."""
    summary = []
    for step in steps or []:
        if step.get("type") == "PLANNER_RESPONSE" and step.get("tool_calls"):
            for tc in step["tool_calls"]:
                if isinstance(tc, dict):
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    summary.append({
                        "name": tc.get("name") or tc.get("tool") or fn.get("name"),
                        "id": tc.get("id"),
                    })
    return summary


def dispatch_task_dir(project, task_id):
    return os.path.join(os.path.abspath(project), "_work", "dispatch", str(task_id))


def intent_file_path(project, task_id, node_id):
    return os.path.join(dispatch_task_dir(project, task_id), f"{node_id}.intent.json")


def intent_lock_path(project, task_id, node_id):
    return os.path.join(dispatch_task_dir(project, task_id), f"{node_id}.lock")


def intent_history_path(project, task_id, request_id):
    return os.path.join(dispatch_task_dir(project, task_id), "history", f"{request_id}.intent.json")


@contextlib.contextmanager
def node_claim_lock(lock_path, timeout=15.0):
    """Cross-process exclusive lock for single-node dispatch intent claim."""
    os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
    deadline = time.monotonic() + max(0.5, float(timeout))
    fd = None
    while True:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"pid={os.getpid()} at={now_iso()}\n".encode("utf-8"))
            os.close(fd)
            fd = None
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise DispatchClaimError("lock_timeout", f"timed out waiting for node lock {lock_path}")
            time.sleep(0.05)
    try:
        yield
    finally:
        try:
            os.unlink(lock_path)
        except OSError:
            pass


def read_intent_file(path):
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise DispatchClaimError("intent_corrupt", f"intent file {path} is not a JSON object")
    return data


def write_intent_file(path, intent):
    intent["updated_at"] = now_iso()
    atomic_write(path, json.dumps(intent, ensure_ascii=False, indent=2) + "\n")


def find_intent_by_id(project, intent_id_or_path):
    """Locate an active intent.json by file path or intent_id."""
    candidate = str(intent_id_or_path or "").strip()
    if not candidate:
        return None, None
    if os.path.isfile(candidate):
        return os.path.abspath(candidate), read_intent_file(candidate)
    dispatch_root = Path(os.path.abspath(project)) / "_work" / "dispatch"
    if not dispatch_root.is_dir():
        return None, None
    for path in sorted(dispatch_root.glob("*/*.intent.json")):
        try:
            data = read_intent_file(str(path))
        except Exception:  # noqa: BLE001
            continue
        if data.get("intent_id") == candidate:
            return str(path), data
    return None, None


def reconcile_existing_intent(existing, runtime, client):
    """Verify whether an existing intent is provably terminated or must block re-dispatch."""
    owner = existing.get("owner")
    if owner not in (None, "gemini"):
        raise DispatchClaimError("owner_mismatch", f"intent owned by {owner!r}; Gemini cannot take ownership")

    phase = existing.get("phase")
    cid = existing.get("remote_session_id")
    old_nonce = existing.get("binding_nonce")

    if phase == "claimed" and not cid:
        return "never_sent", False

    if phase == "submitting" and not cid:
        try:
            found = ag.find_conversation_by_nonce(runtime, old_nonce, client=client)
        except ag.AntigravityError as exc:
            raise DispatchClaimError("reconcile_error", f"nonce lookup failed ({exc.code}): {exc.message}") from exc
        if not found.get("found"):
            raise DispatchClaimError(
                "ambiguous_submission",
                "previous submitting intent has no remote_session_id and no matching conversation was found",
            )
        cid = found["conversation_id"]
        existing["remote_session_id"] = cid
        existing["phase"] = "dispatched"
        # Fall through to inspect_conversation below, signaling caller to persist recovered cid
        recovered_cid = True
    else:
        recovered_cid = False

    if cid:
        if (
            existing.get("termination_proof") in ("never_sent", "remote_terminated", "remote_cancelled_confirmed")
            and phase in ("completed", "recorded", "failed", "interrupted")
        ):
            return existing["termination_proof"], recovered_cid
        try:
            info = ag.inspect_conversation(runtime, client, cid, nonce=old_nonce)
        except ag.AntigravityError as exc:
            raise DispatchClaimError("reconcile_error", f"GetConversation failed ({exc.code}): {exc.message}") from exc
        run_state = info.get("run_state") or ""
        if run_state == "RUN_STATE_CANCELLED":
            return "remote_cancelled_confirmed", recovered_cid
        if run_state == "RUN_STATE_FAILED":
            return "remote_terminated", recovered_cid
        if run_state == "RUN_STATE_IDLE":
            if info.get("transcript_ready"):
                return "remote_terminated", recovered_cid
            raise DispatchClaimError(
                "transcript_incomplete",
                f"previous conversation {cid} is IDLE but transcript_full.jsonl is incomplete",
            )
        if run_state == "RUN_STATE_CANCELLING":
            raise DispatchClaimError("cancel_in_progress", f"previous conversation {cid} is still cancelling")
        if run_state == "RUN_STATE_RUNNING":
            raise DispatchClaimError("remote_still_active", f"previous conversation {cid} is still running")
        raise DispatchClaimError("reconcile_error", f"unrecognized run_state {run_state!r} for {cid}")

    raise DispatchClaimError("ambiguous_submission", f"cannot prove termination for phase={phase!r}")


def claim_dispatch_intent(
    project,
    task_id,
    node_id,
    *,
    attempt,
    resolved_model,
    resolved_effort,
    request_id,
    binding_nonce,
    base_head,
    allowed_paths,
    call_record_path,
    runtime,
    client,
    checkpoint_files=None,
):
    """Execute the shared atomic claim protocol for a Gemini dispatch."""
    ipath = intent_file_path(project, task_id, node_id)
    lpath = intent_lock_path(project, task_id, node_id)
    with node_claim_lock(lpath):
        supersedes_intent_id = None
        supersedes_request_id = None
        termination_proof = None
        if os.path.isfile(ipath):
            existing = read_intent_file(ipath)
            if existing.get("request_id") == request_id and existing.get("phase") in ("completed", "recorded"):
                raise DispatchClaimError("already_recorded", f"request_id {request_id} is already recorded")
            proof, recovered_cid = reconcile_existing_intent(existing, runtime, client)
            if recovered_cid:
                write_intent_file(ipath, existing)
            old_rid = existing.get("request_id") or f"unknown-{uuid.uuid4().hex[:8]}"
            existing["termination_proof"] = proof
            existing["archived_at"] = now_iso()
            write_intent_file(intent_history_path(project, task_id, old_rid), existing)
            supersedes_intent_id = existing.get("intent_id")
            supersedes_request_id = existing.get("request_id")
            termination_proof = proof

        intent_id = f"I{datetime.now().strftime('%Y%m%d')}-{node_id}-a{attempt}-{uuid.uuid4().hex[:6]}"
        intent = {
            "schema": 1,
            "intent_id": intent_id,
            "task_id": str(task_id),
            "node_id": str(node_id),
            "attempt": int(attempt),
            "owner": "gemini",
            "lane": "gemini",
            "model": resolved_model,
            "effort": resolved_effort,
            "request_id": request_id,
            "binding_nonce": binding_nonce,
            "supersedes_intent_id": supersedes_intent_id,
            "supersedes_request_id": supersedes_request_id,
            "termination_proof": termination_proof,
            "phase": "claimed",
            "remote_session_id": None,
            "rollout_path": None,
            "rollout_offset": None,
            "base_head": base_head,
            "allowed_paths": [os.path.abspath(p) for p in (allowed_paths or ())],
            "checkpoint_files": dict(checkpoint_files or {}),
            "known_partial_files": dict(checkpoint_files or {}),
            "call_record_path": os.path.abspath(call_record_path),
            "error_code": None,
            "blocked_reason": None,
            "updated_at": now_iso(),
        }
        write_intent_file(ipath, intent)
        return ipath, lpath, intent


def update_intent_phase(ipath, lpath, updates):
    """Atomically update fields on an existing intent.json under node lock."""
    with node_claim_lock(lpath):
        intent = read_intent_file(ipath)
        intent.update(updates)
        write_intent_file(ipath, intent)
        return intent


def main():
    ap = argparse.ArgumentParser(description="single entry point for local Gemini (Antigravity) calls")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--prompt")
    src.add_argument("--prompt-file")
    src.add_argument("--poll-conversation", default=None,
                     help="poll/collect an existing conversation_id without creating a new session")
    ap.add_argument("--wait", action="store_true",
                    help="when used with --poll-conversation, wait until IDLE or timeout")
    ap.add_argument("--binding-nonce", default=None,
                    help="expected binding nonce when polling an existing conversation")
    ap.add_argument("--cd", default=os.getcwd())
    ap.add_argument("--request-id", default=None)
    ap.add_argument("--role", default=None, choices=("plan", "produce", "review", "plan-review", "probe"))
    ap.add_argument("--milestone", default=None)
    ap.add_argument("--work-package", default=None)
    ap.add_argument("--produce-artifact", default=None)
    ap.add_argument("--produce-request-id", default=None)
    ap.add_argument("--change", default=None)
    ap.add_argument("--direction-key", default=None)
    ap.add_argument("--subject", default=None)
    ap.add_argument("--why-unclosed", default=None)
    ap.add_argument("--budget-change", default=None)
    ap.add_argument("--model", default=None)
    ap.add_argument("--effort", default=None)
    ap.add_argument("--sandbox", default="read-only", choices=("read-only", "workspace-write"))
    ap.add_argument("--output", default=None)
    ap.add_argument("--result-path", default=None)
    ap.add_argument("--schema", default=None)
    ap.add_argument("--envelope", default=None)
    ap.add_argument("--timeout", type=int, default=1200)
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--no-auto-launch", action="store_true",
                    help="do not auto-start Antigravity.exe when runtime is absent")
    ap.add_argument("--launch-timeout", type=float, default=30.0,
                    help="timeout in seconds for background runtime startup")
    ap.add_argument("--task-id", default=None,
                    help="orchestration task_id for persistent dispatch intent")
    ap.add_argument("--node-id", default=None,
                    help="orchestration node_id for persistent dispatch intent")
    ap.add_argument("--attempt", type=int, default=1,
                    help="orchestration attempt number for dispatch intent")
    ap.add_argument("--resume-intent", default=None,
                    help="intent_id or path to intent.json for dirty workspace recovery")
    ap.add_argument("--allow-commit", action="store_true",
                    help="allow HEAD fast-forward commits within allowed_paths during produce")
    ap.add_argument("--new-session-reason", default=None,
                    choices=agent_sessions.NEW_SESSION_REASONS,
                    help="explicit reason recorded for new conversation")
    ap.add_argument("--allow-stable-produce", action="store_true")
    ap.add_argument("--calls-dir", default=os.path.join("_work", "calls"))
    ap.add_argument("--ledger", default=os.path.join("_work", "quota_ledger.md"))
    ap.add_argument("--no-ledger", action="store_true")
    args = ap.parse_args()

    project = os.path.abspath(os.getcwd())
    if args.poll_conversation and not args.role and not args.probe and not args.work_package and not args.schema:
        role = "probe"
    else:
        role = "probe" if args.probe else (args.role or ("review" if args.schema else "produce"))
    role_source = "forced" if args.probe else ("explicit" if args.role else "inferred")
    policy = role_policy_problem(role, args.probe)
    if policy:
        print(f"[FAIL] {policy}", file=sys.stderr)
        return 2
    problem = run_gpt.workspace_guard(project)
    if problem:
        print(f"[FAIL] workspace identity mismatch: {problem}", file=sys.stderr)
        return 2
    if args.prompt_file:
        prompt = open(args.prompt_file, encoding="utf-8-sig").read()
    elif args.prompt is not None:
        prompt = args.prompt
    else:
        prompt = ""
    cwd = os.path.abspath(args.cd)
    if not os.path.isdir(cwd):
        print(f"[FAIL] --cd is not a directory: {cwd}", file=sys.stderr)
        return 2

    env_info = {}
    if args.envelope:
        if not os.path.isfile(args.envelope):
            print(f"[FAIL] envelope not found: {args.envelope}", file=sys.stderr)
            return 2
        env_info = validate_result.load_envelope(args.envelope)
    if role in REVIEW_ROLES:
        missing = [flag for flag, value in (("--schema", args.schema), ("--envelope", args.envelope),
                                            ("--result-path", args.result_path), ("--milestone", args.milestone),
                                            ("--produce-request-id", args.produce_request_id))
                   if not value]
        if missing:
            print(f"[FAIL] a {role} call needs {', '.join(missing)}; a review must be adoptable", file=sys.stderr)
            return 2
        if args.sandbox != "read-only":
            print("[FAIL] a review call must run --sandbox read-only (zero-write)", file=sys.stderr)
            return 2
        problem = run_gpt.facts_guard(args.envelope)
        if problem:
            print(f"[FAIL] {problem}", file=sys.stderr)
            return 2
    if role == "produce":
        if not args.work_package:
            print("[FAIL] a produce call needs --work-package from the reviewed plan", file=sys.stderr)
            return 2
        if args.sandbox != "workspace-write":
            print("[FAIL] Gemini production must run --sandbox workspace-write", file=sys.stderr)
            return 2
        problem = run_gpt.plan_guard(project)
        if problem:
            print(f"[FAIL] {problem}", file=sys.stderr)
            return 2
    if role == "probe" or args.probe:
        forbidden = [flag for flag, value in (("--output", args.output), ("--result-path", args.result_path),
                                              ("--schema", args.schema), ("--envelope", args.envelope),
                                              ("--work-package", args.work_package), ("--produce-artifact", args.produce_artifact))
                     if value]
        if forbidden:
            print(f"[FAIL] a probe call is text-only and cannot use {', '.join(forbidden)}", file=sys.stderr)
            return 2

    request_id = args.request_id or run_gpt.new_request_id()
    env_request = str(env_info.get("request_id") or "").strip() if env_info else ""
    if role in REVIEW_ROLES and env_request:
        if args.request_id and args.request_id != env_request:
            print(f"[FAIL] --request-id does not match envelope request_id {env_request}", file=sys.stderr)
            return 2
        request_id = env_request
    try:
        resolved_model, resolved_effort, effort_source = ag.resolve_model(args.model, args.effort)
    except ag.AntigravityError as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 2
    model = f"gemini:{resolved_model}"

    # Resolve and validate (or auto-launch in hidden mode) the local Antigravity runtime.
    try:
        runtime = ag.ensure_background_runtime(
            timeout=args.launch_timeout,
            no_auto_launch=args.no_auto_launch,
        )
        client = ag.AntigravityClient(runtime)
    except ag.AntigravityError as exc:
        print(f"[FAIL] antigravity {exc.code}: {exc.message}", file=sys.stderr)
        return 2

    if args.poll_conversation and role == "probe":
        try:
            if args.wait:
                res = ag.wait_for_result(runtime, client, args.poll_conversation, args.binding_nonce, timeout=args.timeout)
                payload = {
                    "ok": True,
                    "conversation_id": args.poll_conversation,
                    "run_state": res.get("run_state"),
                    "transcript_ready": True,
                    "transcript_path": res.get("transcript_path"),
                    "final_message": res.get("final_message"),
                    "planner_models": res.get("planner_models") or [],
                    "tool_calls": extract_tool_calls(res.get("events")),
                    "reuse_supported": False,
                    "reuse_limitation": agent_sessions.GEMINI_REUSE_LIMITATION,
                }
            else:
                payload = ag.inspect_conversation(runtime, client, args.poll_conversation, nonce=args.binding_nonce)
            print(json.dumps(payload, ensure_ascii=False))
            return 1 if payload.get("run_state") == "RUN_STATE_FAILED" else 0
        except ag.AntigravityError as exc:
            print(json.dumps({
                "ok": False,
                "conversation_id": args.poll_conversation,
                "error_code": exc.code,
                "error": exc.message,
                "reuse_supported": False,
                "reuse_limitation": agent_sessions.GEMINI_REUSE_LIMITATION,
            }, ensure_ascii=False))
            return 124 if exc.code == "timeout" else 1
    project_id = ag.find_project_id(cwd)
    if role in ("produce",) and not project_id:
        print("[FAIL] no Antigravity project is bound to --cd; bind the workspace in the app first", file=sys.stderr)
        return 2

    calls_dir = os.path.abspath(args.calls_dir)
    os.makedirs(calls_dir, exist_ok=True)
    events_path = os.path.join(calls_dir, f"{request_id}.events.jsonl")
    record_path = os.path.join(calls_dir, f"{request_id}.json")
    if role in REVIEW_ROLES:
        default_out = os.path.join(project, "_work", "review", request_id, "result.json")
        output = args.result_path or args.output or default_out
        try:
            output = allowed_output_path(project, request_id, role, output)
        except ValueError as exc:
            print(f"[FAIL] {exc}", file=sys.stderr)
            return 2
        if args.result_path:
            try:
                rp = allowed_output_path(project, request_id, role, args.result_path)
            except ValueError as exc:
                print(f"[FAIL] {exc}", file=sys.stderr)
                return 2
            if rp != output:
                print("[FAIL] review --result-path must be the canonical result.json target", file=sys.stderr)
                return 2
    elif role == "plan":
        output = allowed_output_path(project, request_id, role, args.output or os.path.join(project, "_work", "plan", "rounds", request_id, "plan.md"))
    elif role == "produce":
        output = allowed_output_path(project, request_id, role, args.output or os.path.join(project, "_work", "out", request_id, "payload.md"))
        try:
            args.produce_artifact = validate_single_produce_artifact(args.produce_artifact)
        except ValueError as exc:
            print(f"[FAIL] {exc}", file=sys.stderr)
            return 2
    else:
        output = None

    head_before = None
    allowed_paths = []
    resume_intent_obj = None
    if role == "produce":
        allowed_paths = [args.produce_artifact]
        if args.sandbox == "danger-full-access":
            print("[FAIL] governed production must use workspace-write", file=sys.stderr)
            return 2
        if common:
            head_before = common.git_output(cwd, "rev-parse", "HEAD")
        else:
            rc_h, out_h, _ = _git_run(cwd, "rev-parse", "HEAD")
            head_before = out_h.strip() if rc_h == 0 else None
        if args.resume_intent:
            _rip, resume_intent_obj = find_intent_by_id(project, args.resume_intent)
            if not resume_intent_obj:
                print(f"[FAIL] resume intent not found: {args.resume_intent}", file=sys.stderr)
                return 4
            reconcile_errs = reconcile_dirty_workspace(cwd, resume_intent_obj, allowed_paths)
            if reconcile_errs:
                print(f"[FAIL] dirty workspace attribution failed: {', '.join(reconcile_errs)}", file=sys.stderr)
                return 4
        elif not args.poll_conversation:
            dirty_lines = _git_lines(cwd, "-c", "core.quotePath=false", "status", "--porcelain=v1", "-uall")
            if dirty_lines:
                print("[FAIL] writable workspace is dirty; commit or stash before produce", file=sys.stderr)
                return 4
        problem = run_gpt.authority_guard(project, role, path=args.produce_artifact, model=model,
                                          work_package=args.work_package, change=args.change,
                                          direction_key=args.direction_key, subject=args.subject)
        if problem:
            print(f"[FAIL] {problem}", file=sys.stderr)
            return 2
    elif role in REVIEW_ROLES or role == "plan":
        problem = run_gpt.authority_guard(project, role, model=model)
        if problem:
            print(f"[FAIL] {problem}", file=sys.stderr)
            return 2

    budget_info = None
    reserved = False
    if role in REVIEW_ROLES:
        if not review_budget:
            print("[FAIL] review_budget helper unavailable", file=sys.stderr)
            return 2
        code, budget_info = review_budget.preflight(project, args.milestone, role, request_id,
                                                     args.why_unclosed, args.budget_change)
        if code != 0:
            print(f"[FAIL] review budget: {budget_info.get('message')}", file=sys.stderr)
            return 2
        reserved = True

    is_probe = bool(role == "probe" or args.probe)
    session_mode = "ephemeral_probe"
    session_key = None
    session_file = None
    new_session_reason = None
    task_owner = "probe" if is_probe else agent_sessions.task_owner_for(role, agent="gemini")
    if not is_probe:
        try:
            selection = agent_sessions.select_session(
                project, "gemini", model=resolved_model, effort=resolved_effort,
                workspace=cwd, explicit_reason=args.new_session_reason)
        except agent_sessions.AgentSessionError as exc:
            print(f"[FAIL] session state error ({exc.code}): {exc.message}", file=sys.stderr)
            return 2
        session_mode = selection.session_mode
        session_key = selection.session_key
        session_file = selection.session_file
        new_session_reason = selection.new_session_reason
        if args.resume_intent:
            rec_cap = agent_sessions.recovery_capsule(project, "gemini")
            if rec_cap:
                prompt = rec_cap + "\n\n" + prompt.lstrip()
        capsule = agent_sessions.context_capsule(project, "gemini")
        if capsule:
            prompt = capsule + "\n\n" + prompt.lstrip()

    nonce = args.binding_nonce or uuid.uuid4().hex
    kind = "review" if role in REVIEW_ROLES else ("plan" if role == "plan" else "produce")
    if is_probe:
        wire_prompt = prompt.rstrip() + f"\n\n<!-- MMC-PROBE-BINDING request_id={request_id} nonce={nonce} -->\n"
    else:
        wire_prompt, trailer = ag.inject_trailer(prompt, kind, request_id, nonce,
                                                 work_package=args.work_package or "",
                                                 produce_request_id=args.produce_request_id or "")

    intent_path = None
    intent_lock = None
    intent_obj = None
    dispatch_task_id = args.task_id or "_standalone"
    dispatch_node_id = args.node_id or args.work_package or request_id
    initial_checkpoint = collect_checkpoint_files(cwd, allowed_paths) if role == "produce" else {}
    if not is_probe and not args.poll_conversation:
        try:
            intent_path, intent_lock, intent_obj = claim_dispatch_intent(
                project,
                dispatch_task_id,
                dispatch_node_id,
                attempt=args.attempt,
                resolved_model=resolved_model,
                resolved_effort=resolved_effort,
                request_id=request_id,
                binding_nonce=nonce,
                base_head=head_before,
                allowed_paths=allowed_paths,
                call_record_path=record_path,
                runtime=runtime,
                client=client,
                checkpoint_files=initial_checkpoint,
            )
        except DispatchClaimError as exc:
            print(f"[FAIL] dispatch claim blocked ({exc.code}): {exc.message}", file=sys.stderr)
            return 4

    pre_snapshot = None
    if role == "produce":
        pre_snapshot = capture_workspace_snapshot(
            cwd,
            exclude_ignored_prefixes=("_work/dispatch", "_work/calls", "_work/agents/gemini"),
        )

    title = f"DSH coordination {request_id} [{role}]"
    started = time.time()
    started_iso = now_iso()
    event_log = []
    conv_id = args.poll_conversation
    raw_message = None
    status = "failed"
    err = None
    transcript_path = None
    transcript_hash = None
    events_hash = None
    planner_models = []
    tool_calls = []
    try:
        if args.poll_conversation:
            if args.wait:
                result = ag.wait_for_result(runtime, client, conv_id, args.binding_nonce, timeout=args.timeout)
            else:
                inspected = ag.inspect_conversation(runtime, client, conv_id, nonce=args.binding_nonce)
                if inspected.get("run_state") == "RUN_STATE_IDLE" and inspected.get("transcript_ready"):
                    _final, _steps, _meta = ag.parse_transcript_full(inspected["transcript_path"], nonce=args.binding_nonce)
                    result = {
                        "final_message": _final,
                        "transcript_path": inspected["transcript_path"],
                        "planner_models": _meta.get("planner_models") or [],
                        "run_state": inspected.get("run_state"),
                        "events": _steps,
                    }
                else:
                    raise ag.AntigravityError(
                        "incomplete",
                        f"conversation {conv_id} state={inspected.get('run_state')!r} transcript_ready={inspected.get('transcript_ready')}",
                    )
            event_log.append({"type": "polled", "at": now_iso(), "conversation_id": conv_id})
        else:
            if intent_path and intent_lock:
                intent_obj = update_intent_phase(intent_path, intent_lock, {"phase": "submitting"})
            conv_id, _conv = client.create_conversation(wire_prompt, title, resolved_model, project_id=project_id,
                                                        tags=[ag.TAG, role, request_id])
            if intent_path and intent_lock:
                intent_obj = update_intent_phase(
                    intent_path, intent_lock,
                    {"remote_session_id": conv_id, "phase": "dispatched"},
                )
            event_log.append({"type": "created", "at": now_iso(), "conversation_id": conv_id})
            result = ag.wait_for_result(runtime, client, conv_id, nonce, timeout=args.timeout)
        raw_message = result["final_message"]
        transcript_path = result["transcript_path"]
        transcript_hash = ag.sha256_file(transcript_path)
        planner_models = result.get("planner_models") or []
        tool_calls = extract_tool_calls(result.get("events"))
        event_log.append({"type": "finished", "at": now_iso(), "run_state": result.get("run_state"),
                          "transcript_path": transcript_path})
        status = "ok"
    except ag.AntigravityError as exc:
        status = "timeout" if exc.code == "timeout" else "failed"
        err = f"{exc.code}: {exc.message}"
        event_log.append({"type": "error", "at": now_iso(), "code": exc.code, "message": exc.message})

    actual_model = None
    model_verified = None if is_probe else False
    if not is_probe and status == "ok":
        ok_m, got_m, err_m = verify_gemini_planner_models(planner_models, resolved_model)
        model_verified = ok_m
        actual_model = got_m
        if not ok_m:
            status = "model-mismatch"
            err = err_m
            event_log.append({"type": "error", "at": now_iso(), "code": "model_mismatch", "message": err_m})
    if conv_id:
        transcript_candidate = os.path.join(runtime["transcript_root"], conv_id, ".system_generated", "logs", "transcript_full.jsonl")
        if os.path.isfile(transcript_candidate):
            transcript_path = transcript_candidate
            try:
                transcript_hash = ag.sha256_file(transcript_path)
            except OSError:
                pass
    for item in event_log:
        item["request_id"] = request_id
        with open(events_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")

    schema_valid, schema_errors = None, []
    result_obj = None
    if role in REVIEW_ROLES and status == "ok" and raw_message is not None:
        try:
            result_obj = extract_json_message(raw_message)
            temp_target = os.path.join(os.path.dirname(output), f".result.candidate.{uuid.uuid4().hex[:8]}.json")
            os.makedirs(os.path.dirname(output), exist_ok=True)
            with open(temp_target, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(result_obj, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            _, schema_errors, _ = validate_result.validate_files(
                temp_target, os.path.abspath(args.schema), os.path.abspath(args.envelope))
            schema_valid = not schema_errors
            if schema_valid:
                result_obj["_final_message"] = raw_message
                result_obj["_runner_meta"] = {"role": role, "model": model, "effort": resolved_effort,
                                              "request_id": request_id, "conversation_id": conv_id}
                body = json.dumps(result_obj, ensure_ascii=False, indent=2) + "\n"
                atomic_write(output, body)
            else:
                status = "schema-invalid"
            try:
                os.remove(temp_target)
            except OSError:
                pass
        except ValueError as exc:
            status, schema_valid = "schema-invalid", False
            schema_errors = [str(exc)]
        except Exception as exc:  # noqa: BLE001
            status, schema_valid = "schema-invalid", False
            schema_errors = [f"validator error: {exc}"]
    elif role in ("produce", "plan") and status == "ok" and raw_message is not None:
        if not raw_message.strip():
            status = "incomplete"
        else:
            atomic_write(output, raw_message.rstrip() + "\n")

    finished_iso = now_iso()
    duration = round(time.time() - started, 1)
    events_hash = common.sha256_file(events_path) if (common and os.path.isfile(events_path)) else None

    produced_hash = None
    scope_violation = []
    scope_receipt = None
    post_checkpoint = {}
    if role == "produce":
        post_snapshot = capture_workspace_snapshot(
            cwd,
            exclude_ignored_prefixes=("_work/dispatch", "_work/calls", "_work/agents/gemini"),
        )
        scope_violation, scope_receipt = verify_complete_scope(
            cwd, pre_snapshot, post_snapshot, allowed_paths, allow_commit=args.allow_commit,
        )
        post_checkpoint = collect_checkpoint_files(cwd, allowed_paths)
        if scope_violation:
            status = "scope-violation"
            if not err:
                err = f"scope_violation: {', '.join(scope_violation[:10])}"
        elif status == "ok" and os.path.isfile(args.produce_artifact):
            produced_hash = common.sha256_file(args.produce_artifact) if common else ag.sha256_file(args.produce_artifact)
        elif status == "ok":
            scope_violation.append("declared produce artifact was not created")
            status = "failed"
            if not err:
                err = "declared produce artifact was not created"

    record = {
        "request_id": request_id,
        "protocol_version": 2,
        "status": status,
        "ephemeral": is_probe,
        "role": role,
        "role_source": role_source,
        "task_owner": task_owner,
        "milestone": args.milestone,
        "work_package": args.work_package,
        "produce_request_id": args.produce_request_id,
        "produce_artifact": os.path.abspath(args.produce_artifact) if args.produce_artifact else None,
        "produce_artifact_hash": produced_hash,
        "started_at": started_iso,
        "finished_at": finished_iso,
        "duration_s": duration,
        "cwd": cwd,
        "model": model,
        "requested_model": args.model or "auto",
        "resolved_model": resolved_model,
        "actual_model": actual_model,
        "model_verified": model_verified,
        "effort": resolved_effort,
        "effort_source": effort_source,
        "sandbox": args.sandbox,
        "permissions": {
            "scope": "workspace",
            "grant": "authority",
            "app_owned": True,
            "sandbox": args.sandbox,
        },
        "lane": "gemini",
        "antigravity": {"version": runtime.get("version"), "language_server": runtime.get("language_server"),
                        "pid": runtime.get("pid"), "port": runtime.get("port"),
                        "hub_path": runtime.get("hub_path"), "isolation": "detected-not-prevented"},
        "conversation_id": conv_id,
        "reuse_supported": False,
        "session_reused": False,
        "session_mode": session_mode,
        "reuse_limitation": agent_sessions.GEMINI_REUSE_LIMITATION,
        "new_session_reason": new_session_reason,
        "session_key": session_key,
        "session_file": session_file,
        "transcript_path": transcript_path,
        "transcript_sha256": transcript_hash,
        "tool_calls_count": len(tool_calls),
        "tool_calls": tool_calls,
        "events_sha256": events_hash,
        "events_path": os.path.abspath(events_path),
        "output_path": output,
        "result_path": output if role in REVIEW_ROLES else None,
        "result_sha256": common.sha256_file(output) if (role in REVIEW_ROLES and output and os.path.isfile(output)) else None,
        "envelope_path": os.path.abspath(args.envelope) if args.envelope else None,
        "envelope_sha256": common.sha256_file(args.envelope) if (common and args.envelope and os.path.isfile(args.envelope)) else None,
        "artifact": env_info.get("artifact") if env_info else None,
        "artifact_sha256": env_info.get("version_hash") if env_info else None,
        "budget": budget_info,
        "schema_path": os.path.abspath(args.schema) if args.schema else None,
        "schema_valid": schema_valid,
        "schema_errors": schema_errors[:20],
        "exit_code": None if status == "ok" else (4 if status in ("model-mismatch", "scope-violation") else 1),
        "final_message": raw_message,
        "binding_nonce": nonce,
        "contract": run_gpt.contract_info(),
        "workspace": common.workspace_identity(cwd) if common else None,
        "caller_workspace": common.workspace_identity(project) if common else None,
        "authority": {
            "head_before": head_before,
            "scope_violation": scope_violation,
            "checkpoint_files": post_checkpoint,
            "allow_commit": bool(args.allow_commit),
        },
        "scope_receipt": scope_receipt,
        "dispatch_intent": {
            "intent_id": intent_obj.get("intent_id") if intent_obj else None,
            "intent_path": intent_path,
            "task_id": dispatch_task_id if intent_obj else None,
            "node_id": dispatch_node_id if intent_obj else None,
            "attempt": args.attempt if intent_obj else None,
            "supersedes_intent_id": intent_obj.get("supersedes_intent_id") if intent_obj else None,
            "supersedes_request_id": intent_obj.get("supersedes_request_id") if intent_obj else None,
            "termination_proof": intent_obj.get("termination_proof") if intent_obj else None,
            "resumed_from_intent": resume_intent_obj.get("intent_id") if resume_intent_obj else None,
        } if (intent_obj or resume_intent_obj) else None,
        "error": err,
    }
    if role in REVIEW_ROLES and status == "ok" and result_obj is not None:
        binding = build_binding("review", record, raw_message or "")
        binding_path = os.path.join(calls_dir, f"{request_id}.binding.json")
        with open(binding_path, "w", encoding="utf-8") as fh:
            json.dump(binding, fh, ensure_ascii=False, indent=2)
        record["runner_binding_path"] = os.path.abspath(binding_path)
        record["runner_binding_sha256"] = binding["binding_sha256"]
    elif role == "produce" and status == "ok" and not scope_violation:
        # The raw transcript is authoritative for the Gemini production binding.
        record["transcript_sha256"] = transcript_hash
        binding = build_binding("produce", record, raw_message or "")
        binding_path = os.path.join(calls_dir, f"{request_id}.binding.json")
        with open(binding_path, "w", encoding="utf-8") as fh:
            json.dump(binding, fh, ensure_ascii=False, indent=2)
        record["runner_binding_path"] = os.path.abspath(binding_path)
        record["runner_binding_sha256"] = binding["binding_sha256"]

    if not args.no_ledger:
        try:
            note = f"role={role} {request_id} {status} gemini"
            with open(args.ledger, "a", encoding="utf-8") as fh:
                fh.write(f"\n| {finished_iso} | {note} |\n")
            record["quota_ledger"] = os.path.abspath(args.ledger)
        except OSError:
            record["quota_ledger"] = None
    if role == "produce" and head_before:
        if common:
            after = common.git_output(cwd, "rev-parse", "HEAD")
        else:
            rc_ha, out_ha, _ = _git_run(cwd, "rev-parse", "HEAD")
            after = out_ha.strip() if rc_ha == 0 else None
        record["authority"]["head_after"] = after
    if not is_probe:
        try:
            agent_sessions.update_session(
                project,
                "gemini",
                request_id=request_id,
                role=role,
                requested_model=args.model or "auto",
                resolved_model=resolved_model,
                actual_model=actual_model,
                model_verified=bool(model_verified),
                effort=resolved_effort,
                workspace=cwd,
                session_id=conv_id,
                session_reused=False,
                new_session_reason=new_session_reason,
                status=status,
                started_at=started_iso,
                finished_at=finished_iso,
                summary=raw_message,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[WARN] agent_sessions update failed: {exc}", file=sys.stderr)
    with open(record_path, "w", encoding="utf-8") as fh:
        json.dump(record, fh, ensure_ascii=False, indent=2)
    if intent_path and intent_lock:
        final_phase = "recorded" if status == "ok" else ("interrupted" if status in ("timeout", "incomplete") else "failed")
        update_intent_phase(
            intent_path,
            intent_lock,
            {
                "phase": final_phase,
                "checkpoint_files": post_checkpoint,
                "known_partial_files": post_checkpoint,
                "error_code": status if status != "ok" else None,
                "blocked_reason": err if status != "ok" else None,
            },
        )
    if reserved and review_budget:
        review_budget.finalize(project, request_id)
    print(json.dumps(record, ensure_ascii=False))
    print(f"[run] {status} in {duration}s conversation={conv_id} model={model} effort={resolved_effort} record={record_path}",
          file=sys.stderr)
    if status == "timeout":
        return 124
    if status == "schema-invalid":
        return 3
    if status in ("model-mismatch", "scope-violation"):
        return 4
    if scope_violation:
        return 4
    return 0 if status == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())

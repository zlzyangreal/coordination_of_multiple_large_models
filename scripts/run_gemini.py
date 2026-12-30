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
try:
    import role_policy
except Exception:  # noqa: BLE001
    role_policy = None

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
    auth_block = record.get("authority") if isinstance(record.get("authority"), dict) else {}
    commit = record.get("commit") or auth_block.get("head_after")
    board_verified = bool(record.get("board_verified"))
    if board_verified:
        verified_attempt = (
            record.get("verified_attempt")
            if record.get("verified_attempt") is not None
            else record.get("attempt")
        )
        attempt_value = verified_attempt
        task_id = record.get("task_id") or record.get("board_task")
        board_task = record.get("board_task") or task_id
        node_id = record.get("node_id") or record.get("board_node") or record.get("work_package")
        board_node = record.get("board_node") or node_id
        attempt_verification = record.get("attempt_verification") or "active_board_pre_dispatch"
        board_verified_at = record.get("board_verified_at")
        standalone = False
    else:
        verified_attempt = None
        attempt_value = record.get("attempt")
        task_id = record.get("task_id")
        board_task = None
        node_id = record.get("node_id") or record.get("work_package")
        board_node = None
        attempt_verification = record.get("attempt_verification") or "standalone_unverified"
        board_verified_at = None
        standalone = True
    binding = {
        "kind": kind,
        "request_id": record["request_id"],
        "task_id": task_id,
        "board_task": board_task,
        "node_id": node_id,
        "board_node": board_node,
        "work_package": record.get("work_package") or node_id,
        "attempt": attempt_value,
        "verified_attempt": verified_attempt,
        "board_verified": board_verified,
        "attempt_verification": attempt_verification,
        "board_verified_at": board_verified_at,
        "standalone": standalone,
        "artifact": record.get("produce_artifact") or record.get("artifact"),
        "artifact_sha256": record.get("produce_artifact_hash") or record.get("artifact_sha256"),
        "commit": commit,
        "head_commit": commit,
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


def _git_lines_strict(cwd, *args):
    rc, out, err = _git_run(cwd, *args)
    if rc != 0:
        raise DispatchClaimError("git_query_failed", f"git {' '.join(args)} failed (rc={rc}): {err.strip()}")
    return [line for line in out.splitlines() if line.strip()]


def _git_rev_parse_head(cwd):
    rc, out, err = _git_run(cwd, "rev-parse", "HEAD")
    head = out.strip() if rc == 0 else ""
    if rc != 0 or not head:
        raise DispatchClaimError("git_query_failed", f"git rev-parse HEAD failed (rc={rc}): {err.strip()}")
    return head


def _strict_sha256_file(path):
    try:
        return common.sha256_file(path) if common else ag.sha256_file(path)
    except OSError as exc:
        raise DispatchClaimError("hash_failed", f"failed to hash {path}: {exc}") from exc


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


def _collect_ignored_hashes(cwd, exclude_rel_paths=()):
    """Collect SHA-256 hashes for ignored files under cwd, excluding exact runner-owned paths."""
    lines = _git_lines_strict(cwd, "-c", "core.quotePath=false", "status", "--ignored", "--porcelain=v1")
    hashes = {}
    real_cwd = os.path.realpath(cwd)
    norm_excludes = {p.replace("\\", "/").lstrip("./") for p in (exclude_rel_paths or ()) if p}

    def _is_excluded(rel_path):
        norm = rel_path.replace("\\", "/").lstrip("./")
        return norm in norm_excludes

    for xy, p1, _ in _parse_porcelain_entries(lines):
        if xy != "!!":
            continue
        rel = p1.replace("\\", "/").rstrip("/")
        if _is_excluded(rel):
            continue
        full = os.path.realpath(os.path.join(real_cwd, rel))
        if os.path.isfile(full):
            hashes[rel] = _strict_sha256_file(full)
        elif os.path.isdir(full):
            for root_dir, _dirs, files in os.walk(full):
                for fname in sorted(files):
                    fpath = os.path.join(root_dir, fname)
                    frel = _norm_rel(real_cwd, fpath)
                    if _is_excluded(frel):
                        continue
                    hashes[frel] = _strict_sha256_file(fpath)
    return hashes


def capture_workspace_snapshot(cwd, exclude_ignored_paths=()):
    """Capture complete workspace state: HEAD, staged, unstaged, untracked, and ignored hashes."""
    head = _git_rev_parse_head(cwd)
    porcelain = _git_lines_strict(cwd, "-c", "core.quotePath=false", "status", "--porcelain=v1", "-uall")
    staged = _git_lines_strict(cwd, "-c", "core.quotePath=false", "diff", "--cached", "--name-status")
    unstaged = _git_lines_strict(cwd, "-c", "core.quotePath=false", "diff", "--name-status")
    ignored_hashes = _collect_ignored_hashes(cwd, exclude_rel_paths=exclude_ignored_paths)
    return {
        "head": head,
        "porcelain": porcelain,
        "staged": staged,
        "unstaged": unstaged,
        "ignored_hashes": ignored_hashes,
    }


def reconcile_dirty_workspace(
    cwd,
    intent,
    allowed_paths,
    *,
    expected_task_id=None,
    expected_node_id=None,
    expected_attempt=None,
):
    """Verify dirty workspace attribution against a trusted checkpoint before resuming."""
    if not isinstance(intent, dict):
        return ["invalid_resume_intent"]
    if intent.get("owner") != "gemini":
        return [f"owner_mismatch:{intent.get('owner')}"]
    if expected_task_id is not None and str(intent.get("task_id") or "") != str(expected_task_id):
        return [f"task_mismatch:{intent.get('task_id')}!={expected_task_id}"]
    if expected_node_id is not None and str(intent.get("node_id") or "") != str(expected_node_id):
        return [f"node_mismatch:{intent.get('node_id')}!={expected_node_id}"]
    if expected_attempt is not None:
        try:
            if int(intent.get("attempt")) != int(expected_attempt):
                return [f"attempt_mismatch:{intent.get('attempt')}!={expected_attempt}"]
        except (TypeError, ValueError):
            return [f"attempt_invalid:{intent.get('attempt')}"]
    if intent.get("phase") not in ("interrupted", "failed", "blocked"):
        return [f"invalid_resume_phase:{intent.get('phase')}"]

    base_head = intent.get("base_head")
    if not isinstance(base_head, str) or not base_head.strip():
        return ["unknown_dirty_workspace:missing_base_head"]
    try:
        current_head = _git_rev_parse_head(cwd)
    except DispatchClaimError as exc:
        return [f"git_query_failed:{exc.message}"]
    if current_head != base_head.strip():
        return [f"unknown_dirty_workspace:head_mismatch({current_head}!={base_head})"]

    intent_allowed = intent.get("allowed_paths")
    if not isinstance(intent_allowed, list) or not intent_allowed:
        return ["scope_violation:missing_intent_allowed_paths"]
    for p in allowed_paths or ():
        if not path_in_allowed(cwd, p, intent_allowed):
            return [f"scope_violation:unauthorized_allowed_path({p})"]

    try:
        porcelain = _git_lines_strict(cwd, "-c", "core.quotePath=false", "status", "--porcelain=v1", "-uall")
    except DispatchClaimError as exc:
        return [f"git_query_failed:{exc.message}"]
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
                if not path_in_allowed(cwd, p, allowed_paths) or not path_in_allowed(cwd, p, intent_allowed):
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
            try:
                actual_hash = _strict_sha256_file(full)
            except DispatchClaimError as exc:
                return [f"ambiguous_dirty_attribution:hash_failed({rel}:{exc.message})"]
            if actual_hash != expected_hash:
                return [f"ambiguous_dirty_attribution:external_modification({rel})"]
        else:
            if expected_hash not in ("__DELETED__", None):
                return [f"ambiguous_dirty_attribution:missing_or_renamed({rel})"]
    return []


def verify_complete_scope(cwd, pre_snap, post_snap, allowed_paths, allow_commit=False, runner_owned_paths=()):
    """Verify HEAD, per-commit diffs, staged, unstaged, untracked, and ignored paths."""
    violations = []
    pre_head = (pre_snap or {}).get("head")
    post_head = (post_snap or {}).get("head")
    commits_checked = []

    if not isinstance(pre_head, str) or not pre_head.strip() or not isinstance(post_head, str) or not post_head.strip():
        violations.append("missing_git_head")
    elif post_head != pre_head:
        if not allow_commit:
            violations.append(f"head_moved_without_commit_authorization:{pre_head}->{post_head}")
        else:
            rc_anc, _, _ = _git_run(cwd, "merge-base", "--is-ancestor", pre_head, post_head)
            if rc_anc != 0:
                violations.append(f"non_fast_forward_head_movement:{pre_head}->{post_head}")
            else:
                try:
                    commits = _git_lines_strict(cwd, "rev-list", f"{pre_head}..{post_head}")
                    for commit in commits:
                        commits_checked.append(commit)
                        diff_lines = _git_lines_strict(
                            cwd, "-c", "core.quotePath=false",
                            "diff-tree", "--no-commit-id", "--name-status", "-r", "-m", "--root", commit,
                        )
                        for _st, p1, p2 in _parse_name_status_entries(diff_lines):
                            for p in (p1, p2):
                                if p and not path_in_allowed(cwd, p, allowed_paths):
                                    violations.append(f"commit:{commit[:12]}:{p}")
                except DispatchClaimError as exc:
                    violations.append(f"git_query_failed:{exc.message}")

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
        "runner_owned_paths": sorted(set(runner_owned_paths or ())),
        "violations": unique_violations,
    }
    return unique_violations, receipt


def collect_checkpoint_files(cwd, allowed_paths):
    """Build {rel_path: sha256} checkpoint for existing files within allowed_paths."""
    cp = {}
    for allowed in allowed_paths or ():
        if os.path.isfile(allowed):
            rel = _norm_rel(cwd, allowed)
            cp[rel] = _strict_sha256_file(allowed)
        elif os.path.isdir(allowed):
            for root_dir, _dirs, files in os.walk(allowed):
                for fname in sorted(files):
                    fpath = os.path.join(root_dir, fname)
                    rel = _norm_rel(cwd, fpath)
                    cp[rel] = _strict_sha256_file(fpath)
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


def find_intent_canonically(project, intent_id_or_path, *, task_id=None, node_id=None):
    """Locate and load an active intent.json canonically under node_claim_lock."""
    dispatch_root = Path(os.path.realpath(project)) / "_work" / "dispatch"
    if task_id and node_id:
        ipath = intent_file_path(project, task_id, node_id)
        lpath = intent_lock_path(project, task_id, node_id)
        if not os.path.isfile(ipath):
            return None, None, None
        with node_claim_lock(lpath):
            data = read_intent_file(ipath)
            if intent_id_or_path and data.get("intent_id") != intent_id_or_path:
                # Allow matching by canonical path if caller passed the canonical path
                if os.path.realpath(str(intent_id_or_path)) != os.path.realpath(ipath):
                    return None, None, None
            return ipath, lpath, data

    candidate = str(intent_id_or_path or "").strip()
    if not candidate or not dispatch_root.is_dir():
        return None, None, None

    matched_path = None
    if os.path.isfile(candidate):
        real_cand = os.path.realpath(candidate)
        real_root = os.path.realpath(str(dispatch_root))
        if os.path.commonpath([real_cand, real_root]) != real_root or not real_cand.endswith(".intent.json"):
            return None, None, None
        # Must be <dispatch_root>/<task_id>/<node_id>.intent.json (not history/)
        rel_parts = Path(real_cand).relative_to(real_root).parts
        if len(rel_parts) != 2:
            return None, None, None
        matched_path = real_cand
    else:
        for path in sorted(dispatch_root.glob("*/*.intent.json")):
            try:
                data = read_intent_file(str(path))
            except Exception:  # noqa: BLE001
                continue
            if data.get("intent_id") == candidate:
                matched_path = os.path.realpath(str(path))
                break

    if not matched_path:
        return None, None, None
    rel_parts = Path(matched_path).relative_to(os.path.realpath(str(dispatch_root))).parts
    if len(rel_parts) != 2:
        return None, None, None
    found_task_id = rel_parts[0]
    found_node_id = rel_parts[1][:-len(".intent.json")]
    lpath = intent_lock_path(project, found_task_id, found_node_id)
    with node_claim_lock(lpath):
        data = read_intent_file(matched_path)
        if not os.path.isfile(matched_path):
            return None, None, None
        if task_id and str(data.get("task_id") or "") != str(task_id):
            return None, None, None
        if node_id and str(data.get("node_id") or "") != str(node_id):
            return None, None, None
        return matched_path, lpath, data


def find_intent_by_conversation(project, conversation_id, *, task_id=None, node_id=None):
    """Locate and load an active intent.json by remote_session_id under node_claim_lock."""
    cid = str(conversation_id or "").strip()
    if not cid:
        return None, None, None
    if task_id and node_id:
        ipath = intent_file_path(project, task_id, node_id)
        lpath = intent_lock_path(project, task_id, node_id)
        if not os.path.isfile(ipath):
            return None, None, None
        with node_claim_lock(lpath):
            data = read_intent_file(ipath)
            if data.get("remote_session_id") == cid:
                return ipath, lpath, data
        return None, None, None
    dispatch_root = Path(os.path.realpath(project)) / "_work" / "dispatch"
    if not dispatch_root.is_dir():
        return None, None, None
    for path in sorted(dispatch_root.glob("*/*.intent.json")):
        try:
            data = read_intent_file(str(path))
        except Exception:  # noqa: BLE001
            continue
        if data.get("remote_session_id") == cid:
            rel_parts = Path(os.path.realpath(str(path))).relative_to(os.path.realpath(str(dispatch_root))).parts
            if len(rel_parts) != 2:
                continue
            lpath = intent_lock_path(project, rel_parts[0], rel_parts[1][:-len(".intent.json")])
            with node_claim_lock(lpath):
                locked_data = read_intent_file(str(path))
                if locked_data.get("remote_session_id") == cid:
                    return str(path), lpath, locked_data
    return None, None, None


def reconcile_existing_intent(existing, runtime, client):
    """Verify whether an existing intent is provably terminated or must block re-dispatch.

    Never reuses predecessor supersession proof; always verifies terminal evidence
    bound to the active intent's own request_id, binding_nonce, and remote_session_id.
    """
    owner = existing.get("owner")
    if owner != "gemini":
        raise DispatchClaimError("owner_mismatch", f"intent owned by {owner!r}; Gemini cannot take ownership")

    phase = existing.get("phase")
    cid = existing.get("remote_session_id")
    old_nonce = existing.get("binding_nonce")
    old_req = existing.get("request_id")
    submitted_raw = existing.get("submitted_attempt")

    # Positive pre-send evidence ONLY:
    # - claimed phase with no remote_session_id and no submission marker (not True)
    # - failed/interrupted with no remote_session_id and explicit submitted_attempt is False
    if phase == "claimed" and not cid and submitted_raw is not True:
        return "never_sent", False
    if phase in ("failed", "interrupted") and not cid and submitted_raw is False:
        return "never_sent", False

    # Missing submitted_attempt on non-claimed phases (or submitting / submitted_attempt=True)
    # without cid is AMBIGUOUS and must reconcile against existing binding_nonce/request_id.
    recovered_cid = False
    if not cid:
        if not old_nonce or not old_req:
            raise DispatchClaimError(
                "ambiguous_submission",
                f"previous intent (phase={phase!r}) has no remote_session_id and lacks binding_nonce/request_id for reconciliation",
            )
        try:
            found = ag.find_conversation_by_nonce(runtime, old_nonce, client=client)
        except ag.AntigravityError as exc:
            raise DispatchClaimError("reconcile_error", f"nonce lookup failed ({exc.code}): {exc.message}") from exc
        if not found.get("found"):
            raise DispatchClaimError(
                "ambiguous_submission",
                f"previous intent (phase={phase!r}) has no remote_session_id and no matching conversation was found",
            )
        tpath = found.get("transcript_path")
        if tpath and os.path.isfile(tpath):
            try:
                raw_t = Path(tpath).read_text(encoding="utf-8", errors="replace")
                if str(old_req) not in raw_t:
                    raise DispatchClaimError(
                        "ambiguous_submission",
                        f"conversation matched nonce but not request_id {old_req}",
                    )
            except OSError:
                pass
        cid = found["conversation_id"]
        existing["remote_session_id"] = cid
        existing["phase"] = "dispatched"
        # Fall through to inspect_conversation below, signaling caller to persist recovered cid
        recovered_cid = True

    if cid:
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


def resolve_active_board_target(
    project,
    *,
    task_id=None,
    node_id=None,
    work_package=None,
    caller_attempt=None,
    resume_intent_obj=None,
    for_adoption=False,
):
    """Resolve and validate the active board task/node/attempt before producer dispatch.

    Returns a dict describing either a board-verified target or an explicitly standalone target.
    Raises DispatchClaimError on missing, ambiguous, inactive, or mismatched board targets.
    """
    arg_task = str(task_id or "").strip() or None
    arg_node = str(node_id or "").strip() or None
    arg_wp = str(work_package or "").strip() or None

    if arg_task == "_standalone":
        eff_node = arg_node or arg_wp
        standalone_attempt = (
            int(caller_attempt)
            if caller_attempt is not None
            else (
                int(resume_intent_obj["attempt"])
                if resume_intent_obj and resume_intent_obj.get("attempt") is not None
                else 1
            )
        )
        return {
            "board_verified": False,
            "standalone": True,
            "task_id": "_standalone",
            "node_id": eff_node,
            "attempt": standalone_attempt,
            "verified_attempt": None,
            "attempt_verification": "standalone_unverified",
            "board_verified_at": None,
            "board_node_status": None,
        }

    boards_dir = Path(os.path.realpath(project)) / "_work" / "orchestration"
    matched_board = None
    matched_node = None
    matched_task_id = None

    def _read_active_board(bpath):
        try:
            with open(bpath, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception as exc:  # noqa: BLE001
            raise DispatchClaimError("board_corrupt", f"failed to read board {bpath}: {exc}") from exc
        if not isinstance(data, dict):
            raise DispatchClaimError("board_corrupt", f"board {bpath} is not a JSON object")
        return data

    if arg_task:
        bpath = boards_dir / f"{arg_task}.json"
        if not bpath.is_file():
            raise DispatchClaimError("board_missing", f"active board not found for task {arg_task!r}")
        board = _read_active_board(bpath)
        if (board.get("delivery") or {}).get("delivered_at"):
            raise DispatchClaimError("board_delivered", f"board {arg_task!r} is already delivered")
        target_node = arg_node or arg_wp
        if arg_node and arg_wp and arg_node != arg_wp:
            raise DispatchClaimError(
                "board_node_mismatch",
                f"--node-id {arg_node!r} does not match --work-package {arg_wp!r}",
            )
        if not target_node:
            raise DispatchClaimError("board_node_missing", f"task {arg_task!r} requires a node_id or work_package")
        nodes = {n.get("id"): n for n in board.get("nodes", []) if isinstance(n, dict) and n.get("id")}
        node = nodes.get(target_node)
        if not node:
            raise DispatchClaimError(
                "board_node_missing",
                f"node {target_node!r} not found in active board {arg_task!r}",
            )
        matched_board = board
        matched_node = node
        matched_task_id = str(board.get("task_id") or arg_task)
    elif arg_node or arg_wp:
        target_node = arg_node or arg_wp
        if arg_node and arg_wp and arg_node != arg_wp:
            raise DispatchClaimError(
                "board_node_mismatch",
                f"--node-id {arg_node!r} does not match --work-package {arg_wp!r}",
            )
        matches = []
        if boards_dir.is_dir():
            for bpath in sorted(boards_dir.glob("*.json")):
                try:
                    board = _read_active_board(bpath)
                except DispatchClaimError:
                    if arg_node:
                        raise
                    continue
                if (board.get("delivery") or {}).get("delivered_at"):
                    continue
                for n in board.get("nodes", []):
                    if isinstance(n, dict) and n.get("id") == target_node:
                        if arg_node or n.get("kind") in ("work", "integrate"):
                            matches.append((str(board.get("task_id") or bpath.stem), board, n))
        if len(matches) > 1:
            tasks = [m[0] for m in matches]
            raise DispatchClaimError(
                "board_ambiguous",
                f"active board node {target_node!r} matched multiple tasks {tasks}; pass --task-id",
            )
        if len(matches) == 1:
            matched_task_id, matched_board, matched_node = matches[0]
        elif arg_node:
            raise DispatchClaimError(
                "board_node_missing",
                f"active board node {arg_node!r} not found in any active board",
            )

    if matched_board is None or matched_node is None:
        standalone_attempt = (
            int(caller_attempt)
            if caller_attempt is not None
            else (
                int(resume_intent_obj["attempt"])
                if resume_intent_obj and resume_intent_obj.get("attempt") is not None
                else 1
            )
        )
        return {
            "board_verified": False,
            "standalone": True,
            "task_id": "_standalone",
            "node_id": arg_node or arg_wp,
            "attempt": standalone_attempt,
            "verified_attempt": None,
            "attempt_verification": "standalone_unverified",
            "board_verified_at": None,
            "board_node_status": None,
        }

    if matched_node.get("kind") not in ("work", "integrate"):
        raise DispatchClaimError(
            "board_node_invalid",
            f"board node {matched_node.get('id')!r} kind={matched_node.get('kind')!r} is not work/integrate",
        )
    allowed_statuses = ("running", "review", "done") if for_adoption else ("running",)
    node_status = matched_node.get("status")
    if node_status not in allowed_statuses:
        raise DispatchClaimError(
            "board_node_not_active",
            f"board node {matched_node.get('id')!r} status={node_status!r} is not in {allowed_statuses}",
        )
    assignee = matched_node.get("assignee")
    if isinstance(assignee, dict) and (assignee.get("lane") or assignee.get("provider") or assignee.get("model")):
        if role_policy is not None:
            owner = role_policy.normalize_owner(assignee)
            if owner != "gemini":
                raise DispatchClaimError(
                    "board_owner_mismatch",
                    f"board node {matched_node.get('id')!r} is owned by {owner!r}, not 'gemini'",
                )
    board_attempt = matched_node.get("attempt")
    if not isinstance(board_attempt, int) or isinstance(board_attempt, bool) or board_attempt < 1:
        raise DispatchClaimError(
            "board_attempt_invalid",
            f"board node {matched_node.get('id')!r} has invalid attempt {board_attempt!r}",
        )
    if caller_attempt is not None and int(caller_attempt) != board_attempt:
        raise DispatchClaimError(
            "board_attempt_mismatch",
            f"caller --attempt {caller_attempt} != active board attempt {board_attempt}",
        )
    if (
        resume_intent_obj is not None
        and resume_intent_obj.get("attempt") is not None
        and int(resume_intent_obj["attempt"]) != board_attempt
    ):
        raise DispatchClaimError(
            "board_attempt_mismatch",
            f"resume intent attempt {resume_intent_obj['attempt']} != active board attempt {board_attempt}",
        )
    return {
        "board_verified": True,
        "standalone": False,
        "task_id": matched_task_id,
        "node_id": str(matched_node["id"]),
        "attempt": board_attempt,
        "verified_attempt": board_attempt,
        "attempt_verification": "active_board_pre_dispatch",
        "board_verified_at": now_iso(),
        "board_node_status": str(node_status),
    }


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
    pre_snapshot=None,
    expected_supersedes_intent_id=None,
    board_verified=False,
    attempt_verification="standalone_unverified",
    board_verified_at=None,
    board_node_status=None,
):
    """Execute the shared atomic claim protocol for a Gemini dispatch."""
    ipath = intent_file_path(project, task_id, node_id)
    lpath = intent_lock_path(project, task_id, node_id)
    with node_claim_lock(lpath):
        supersedes_intent_id = None
        supersedes_request_id = None
        supersession_proof = None
        if expected_supersedes_intent_id is not None:
            if not os.path.isfile(ipath):
                raise DispatchClaimError(
                    "resume_intent_missing",
                    f"active intent {expected_supersedes_intent_id} not found at {ipath}",
                )
            cur_active = read_intent_file(ipath)
            if cur_active.get("intent_id") != expected_supersedes_intent_id:
                raise DispatchClaimError(
                    "intent_superseded",
                    f"active intent {cur_active.get('intent_id')!r} != expected resume intent {expected_supersedes_intent_id!r}",
                )
        if os.path.isfile(ipath):
            existing = read_intent_file(ipath)
            if existing.get("request_id") == request_id:
                if existing.get("phase") in ("completed", "recorded"):
                    raise DispatchClaimError("already_recorded", f"request_id {request_id} is already recorded")
                if existing.get("phase") in ("claimed", "submitting", "dispatched"):
                    raise DispatchClaimError("duplicate_in_flight", f"request_id {request_id} is already in phase {existing.get('phase')!r}")
            proof, recovered_cid = reconcile_existing_intent(existing, runtime, client)
            if recovered_cid:
                write_intent_file(ipath, existing)
            old_rid = existing.get("request_id") or f"unknown-{uuid.uuid4().hex[:8]}"
            existing["termination_proof"] = proof
            existing["termination_bound_to"] = {
                "request_id": existing.get("request_id"),
                "binding_nonce": existing.get("binding_nonce"),
                "remote_session_id": existing.get("remote_session_id"),
            }
            existing["archived_at"] = now_iso()
            write_intent_file(intent_history_path(project, task_id, old_rid), existing)
            supersedes_intent_id = existing.get("intent_id")
            supersedes_request_id = existing.get("request_id")
            supersession_proof = proof

        intent_id = f"I{datetime.now().strftime('%Y%m%d')}-{node_id}-a{attempt}-{uuid.uuid4().hex[:6]}"
        intent = {
            "schema": 1,
            "intent_id": intent_id,
            "task_id": str(task_id),
            "node_id": str(node_id),
            "attempt": int(attempt),
            "verified_attempt": int(attempt) if board_verified else None,
            "board_verified": bool(board_verified),
            "attempt_verification": attempt_verification,
            "board_verified_at": board_verified_at,
            "board_node_status": board_node_status,
            "standalone": not bool(board_verified),
            "owner": "gemini",
            "lane": "gemini",
            "model": resolved_model,
            "effort": resolved_effort,
            "request_id": request_id,
            "binding_nonce": binding_nonce,
            "supersedes_intent_id": supersedes_intent_id,
            "supersedes_request_id": supersedes_request_id,
            "supersession_proof": supersession_proof,
            "resumed_from_intent": expected_supersedes_intent_id,
            "termination_proof": None,
            "submitted_attempt": False,
            "phase": "claimed",
            "remote_session_id": None,
            "rollout_path": None,
            "rollout_offset": None,
            "base_head": base_head,
            "allowed_paths": [os.path.abspath(p) for p in (allowed_paths or ())],
            "pre_snapshot": pre_snapshot,
            "checkpoint_files": dict(checkpoint_files or {}),
            "known_partial_files": dict(checkpoint_files or {}),
            "call_record_path": os.path.abspath(call_record_path),
            "error_code": None,
            "blocked_reason": None,
            "updated_at": now_iso(),
        }
        write_intent_file(ipath, intent)
        return ipath, lpath, intent


_ALLOWED_PHASE_TRANSITIONS = {
    "claimed": {"submitting", "completed", "failed", "interrupted"},
    "submitting": {"dispatched", "completed", "failed", "interrupted"},
    "dispatched": {"completed", "recorded", "failed", "interrupted"},
    "completed": {"recorded", "failed"},
    "recorded": {"recorded"},
}


def _verify_durable_success(record_path, auth_request_id, role, calls_dir, intent_obj=None, intent_path=None):
    """Verify canonical record + binding on disk for an already-published success.

    Returns:
        None if neither the canonical record nor canonical binding exists yet.
        (existing_record, binding_data_or_none, record_sha256) if fully valid.

    Raises:
        DispatchClaimError: if canonical success files exist on disk but are
            corrupt, incomplete, or inconsistent with the active intent/binding.
    """
    expected_bpath = os.path.abspath(os.path.join(calls_dir, f"{auth_request_id}.binding.json"))
    has_record = os.path.isfile(record_path)
    has_binding = os.path.isfile(expected_bpath)
    if not has_record and not has_binding:
        return None
    if not has_record:
        raise DispatchClaimError(
            "corrupt_canonical_record",
            f"canonical binding exists without canonical record at {record_path}",
        )

    try:
        with open(record_path, "r", encoding="utf-8") as fh:
            record_raw = fh.read()
        existing = json.loads(record_raw)
    except Exception as exc:  # noqa: BLE001
        raise DispatchClaimError(
            "corrupt_canonical_record",
            f"failed to read/parse canonical record {record_path}: {exc}",
        ) from exc

    if not isinstance(existing, dict):
        raise DispatchClaimError("corrupt_canonical_record", "canonical record is not a JSON object")
    if existing.get("status") != "ok":
        raise DispatchClaimError(
            "corrupt_canonical_record",
            f"canonical record status {existing.get('status')!r} != 'ok'",
        )
    if existing.get("request_id") != auth_request_id:
        raise DispatchClaimError(
            "corrupt_canonical_record",
            f"canonical record request_id {existing.get('request_id')!r} != {auth_request_id!r}",
        )
    if existing.get("role") != role:
        raise DispatchClaimError(
            "corrupt_canonical_record",
            f"canonical record role {existing.get('role')!r} != {role!r}",
        )

    if intent_obj is not None:
        rec_intent = existing.get("dispatch_intent")
        if not isinstance(rec_intent, dict):
            raise DispatchClaimError("corrupt_canonical_record", "canonical record missing dispatch_intent")
        if rec_intent.get("intent_id") != intent_obj.get("intent_id"):
            raise DispatchClaimError(
                "corrupt_canonical_record",
                f"canonical record intent_id {rec_intent.get('intent_id')!r} != {intent_obj.get('intent_id')!r}",
            )
        if intent_path:
            rec_ipath = rec_intent.get("intent_path")
            if not isinstance(rec_ipath, str) or not rec_ipath.strip():
                raise DispatchClaimError("corrupt_canonical_record", "canonical record missing dispatch_intent.intent_path")
            if os.path.normcase(os.path.realpath(rec_ipath)) != os.path.normcase(os.path.realpath(intent_path)):
                raise DispatchClaimError(
                    "corrupt_canonical_record",
                    f"canonical record intent_path {rec_ipath!r} != {intent_path!r}",
                )
        if rec_intent.get("task_id") is not None and intent_obj.get("task_id") is not None:
            if str(rec_intent.get("task_id")) != str(intent_obj.get("task_id")):
                raise DispatchClaimError(
                    "corrupt_canonical_record",
                    f"canonical record task_id {rec_intent.get('task_id')!r} != {intent_obj.get('task_id')!r}",
                )
        if rec_intent.get("node_id") is not None and intent_obj.get("node_id") is not None:
            if str(rec_intent.get("node_id")) != str(intent_obj.get("node_id")):
                raise DispatchClaimError(
                    "corrupt_canonical_record",
                    f"canonical record node_id {rec_intent.get('node_id')!r} != {intent_obj.get('node_id')!r}",
                )

    bdata = None
    if role in REVIEW_ROLES or role == "produce":
        rec_bpath = existing.get("runner_binding_path")
        if not isinstance(rec_bpath, str) or not rec_bpath.strip():
            raise DispatchClaimError("corrupt_canonical_binding", "canonical record missing runner_binding_path")
        if os.path.normcase(os.path.realpath(rec_bpath)) != os.path.normcase(os.path.realpath(expected_bpath)):
            raise DispatchClaimError(
                "corrupt_canonical_binding",
                f"canonical record runner_binding_path {rec_bpath!r} != {expected_bpath!r}",
            )
        if not has_binding:
            raise DispatchClaimError(
                "corrupt_canonical_binding",
                f"missing canonical binding {expected_bpath}",
            )
        try:
            with open(expected_bpath, "r", encoding="utf-8") as fh:
                bdata = json.load(fh)
        except Exception as exc:  # noqa: BLE001
            raise DispatchClaimError(
                "corrupt_canonical_binding",
                f"failed to read/parse canonical binding {expected_bpath}: {exc}",
            ) from exc
        if not isinstance(bdata, dict) or bdata.get("request_id") != auth_request_id:
            raise DispatchClaimError(
                "corrupt_canonical_binding",
                f"canonical binding request_id mismatch in {expected_bpath}",
            )
        if bdata.get("lane") not in (None, "gemini"):
            raise DispatchClaimError(
                "corrupt_canonical_binding",
                f"canonical binding lane {bdata.get('lane')!r} != 'gemini'",
            )
        stored_binding_sha = bdata.get("binding_sha256")
        computed_binding_sha = sha256_text(canonical_json({k: v for k, v in bdata.items() if k != "binding_sha256"}))
        if not isinstance(stored_binding_sha, str) or not stored_binding_sha or stored_binding_sha != computed_binding_sha:
            raise DispatchClaimError(
                "corrupt_canonical_binding",
                "canonical binding binding_sha256 digest mismatch",
            )
        if existing.get("runner_binding_sha256") != computed_binding_sha:
            raise DispatchClaimError(
                "corrupt_canonical_binding",
                "canonical record runner_binding_sha256 != computed binding digest",
            )

        auth_block = existing.get("authority") if isinstance(existing.get("authority"), dict) else {}
        expected_commit = existing.get("commit") or auth_block.get("head_after")
        if bdata.get("commit") != expected_commit:
            raise DispatchClaimError("corrupt_canonical_binding", "canonical binding commit mismatch")
        if bdata.get("events_sha256") != existing.get("events_sha256"):
            raise DispatchClaimError("corrupt_canonical_binding", "canonical binding events_sha256 mismatch")
        if bdata.get("transcript_sha256") != existing.get("transcript_sha256"):
            raise DispatchClaimError("corrupt_canonical_binding", "canonical binding transcript_sha256 mismatch")
        if existing.get("final_message") is not None:
            if sha256_text(str(existing.get("final_message")).rstrip()) != bdata.get("final_message_sha256"):
                raise DispatchClaimError("corrupt_canonical_binding", "canonical binding final_message_sha256 mismatch")

        expected_artifact = existing.get("produce_artifact") or existing.get("artifact")
        expected_artifact_hash = existing.get("produce_artifact_hash") or existing.get("artifact_sha256")
        if bdata.get("artifact") != expected_artifact or bdata.get("artifact_sha256") != expected_artifact_hash:
            raise DispatchClaimError("corrupt_canonical_binding", "canonical binding artifact/hash mismatch")

        if role == "produce":
            prod_art = existing.get("produce_artifact")
            prod_hash = existing.get("produce_artifact_hash")
            art_hash = existing.get("artifact_sha256")
            if not isinstance(prod_art, str) or not prod_art.strip():
                raise DispatchClaimError("corrupt_canonical_record", "produce record missing produce_artifact")
            if not isinstance(prod_hash, str) or not prod_hash or prod_hash != art_hash:
                raise DispatchClaimError("corrupt_canonical_record", "produce record artifact hash inconsistency")
        else:
            if bdata.get("result_sha256") != existing.get("result_sha256"):
                raise DispatchClaimError("corrupt_canonical_binding", "review binding result_sha256 mismatch")
            if bdata.get("envelope_sha256") != existing.get("envelope_sha256"):
                raise DispatchClaimError("corrupt_canonical_binding", "review binding envelope_sha256 mismatch")
            if bdata.get("produce_request_id") != existing.get("produce_request_id"):
                raise DispatchClaimError("corrupt_canonical_binding", "review binding produce_request_id mismatch")

    return existing, bdata, sha256_text(record_raw)


def _is_durable_success_published(record_path, auth_request_id, role, calls_dir, intent_obj=None, intent_path=None):
    """Return existing durable success record dict if canonical record + binding are already durable."""
    try:
        verified = _verify_durable_success(
            record_path,
            auth_request_id,
            role,
            calls_dir,
            intent_obj=intent_obj,
            intent_path=intent_path,
        )
    except DispatchClaimError:
        return None
    return verified[0] if verified is not None else None


def rejected_call_record_path(calls_dir, request_id):
    return os.path.join(
        os.path.abspath(calls_dir),
        "rejected",
        f"{request_id}.{os.getpid()}.{uuid.uuid4().hex[:6]}.rejected.json",
    )


def publish_dispatch_result(
    *,
    intent_path,
    intent_lock,
    intent_obj,
    auth_request_id,
    role,
    status,
    scope_violation,
    post_checkpoint,
    record,
    record_path,
    calls_dir,
    raw_message,
    result_obj,
    no_ledger,
    ledger_path,
    finished_iso,
    is_probe,
    project,
    args_model,
    resolved_model,
    actual_model,
    model_verified,
    resolved_effort,
    cwd,
    conv_id,
    new_session_reason,
):
    """Execute a recoverable publication transaction under node_claim_lock.

    Ordering guarantee for success:
      1. Verify intent ownership/identity/phase under lock (and adopt idempotently if already durably recorded).
      2. Advance intent to 'completed' with publication_state='publishing' (never 'recorded' yet).
      3. Durably write binding (temp+fsync+replace) and canonical call record (temp+fsync+replace).
      4. Only after binding and record are durable on disk, advance intent to 'recorded' (publication_state='committed').

    If ownership/phase verification rejects this publisher, canonical record_path and binding_path
    are never touched; diagnostics are written to a separate rejected/ path instead.
    """
    def _write_side_effects():
        if not no_ledger and ledger_path:
            try:
                note = f"role={role} {auth_request_id} {status} gemini"
                with open(ledger_path, "a", encoding="utf-8") as fh:
                    fh.write(f"\n| {finished_iso} | {note} |\n")
                record["quota_ledger"] = os.path.abspath(ledger_path)
            except OSError:
                record["quota_ledger"] = None
        if not is_probe:
            try:
                agent_sessions.update_session(
                    project,
                    "gemini",
                    request_id=auth_request_id,
                    role=role,
                    requested_model=args_model or "auto",
                    resolved_model=resolved_model,
                    actual_model=actual_model,
                    model_verified=bool(model_verified),
                    effort=resolved_effort,
                    workspace=cwd,
                    session_id=conv_id,
                    session_reused=False,
                    new_session_reason=new_session_reason,
                    status=status,
                    started_at=record.get("started_at"),
                    finished_at=finished_iso,
                    summary=raw_message,
                )
            except Exception as exc:  # noqa: BLE001
                print(f"[WARN] agent_sessions update failed: {exc}", file=sys.stderr)

    def _write_binding():
        if role in REVIEW_ROLES and status == "ok" and result_obj is not None:
            binding = build_binding("review", record, raw_message or "")
            binding_path = os.path.join(calls_dir, f"{auth_request_id}.binding.json")
            atomic_write(binding_path, json.dumps(binding, ensure_ascii=False, indent=2) + "\n")
            record["runner_binding_path"] = os.path.abspath(binding_path)
            record["runner_binding_sha256"] = binding["binding_sha256"]
            return os.path.abspath(binding_path)
        if role == "produce" and status == "ok" and not scope_violation:
            record["transcript_sha256"] = record.get("transcript_sha256")
            binding = build_binding("produce", record, raw_message or "")
            binding_path = os.path.join(calls_dir, f"{auth_request_id}.binding.json")
            atomic_write(binding_path, json.dumps(binding, ensure_ascii=False, indent=2) + "\n")
            record["runner_binding_path"] = os.path.abspath(binding_path)
            record["runner_binding_sha256"] = binding["binding_sha256"]
            return os.path.abspath(binding_path)
        return None

    if not (intent_path and intent_lock and intent_obj):
        _write_binding()
        _write_side_effects()
        atomic_write(record_path, json.dumps(record, ensure_ascii=False, indent=2) + "\n")
        return status, record, intent_obj, None

    try:
        with node_claim_lock(intent_lock):
            current = read_intent_file(intent_path)
            if current.get("owner") != "gemini":
                raise DispatchClaimError(
                    "owner_mismatch",
                    f"intent owner {current.get('owner')!r} != expected 'gemini'",
                )
            if current.get("intent_id") != intent_obj["intent_id"]:
                raise DispatchClaimError(
                    "intent_superseded",
                    f"intent_id {current.get('intent_id')!r} != expected {intent_obj['intent_id']!r}",
                )
            if current.get("request_id") != auth_request_id:
                raise DispatchClaimError(
                    "request_mismatch",
                    f"request_id {current.get('request_id')!r} != expected {auth_request_id!r}",
                )

            cur_phase = current.get("phase")
            is_success = status == "ok" and not scope_violation

            if cur_phase in ("completed", "recorded"):
                # Check for an already-published durable success BEFORE mutating intent or canonical files,
                # regardless of whether the current collector reports success or failure.
                verified = _verify_durable_success(
                    record_path,
                    auth_request_id,
                    role,
                    calls_dir,
                    intent_obj=current,
                    intent_path=intent_path,
                )
                if verified is not None:
                    existing_durable, existing_binding, durable_record_sha = verified
                    if cur_phase == "completed":
                        durable_checkpoint = (
                            dict(existing_durable["authority"]["checkpoint_files"])
                            if isinstance(existing_durable.get("authority"), dict)
                            and isinstance(existing_durable["authority"].get("checkpoint_files"), dict)
                            else dict(current.get("checkpoint_files") or {})
                        )
                        durable_binding_sha = (
                            existing_binding.get("binding_sha256")
                            if isinstance(existing_binding, dict)
                            else existing_durable.get("runner_binding_sha256")
                        )
                        current.update({
                            "phase": "recorded",
                            "publication_state": "committed",
                            "published_at": now_iso(),
                            "checkpoint_files": durable_checkpoint,
                            "known_partial_files": durable_checkpoint,
                            "record_sha256": durable_record_sha,
                            "binding_sha256": durable_binding_sha,
                            "error_code": None,
                            "blocked_reason": None,
                        })
                        write_intent_file(intent_path, current)
                    if not is_success:
                        diag_record = dict(record)
                        diag_record["publication_rejected"] = True
                        diag_record["rejected_reason"] = "durable_success_already_published"
                        diag_path = rejected_call_record_path(calls_dir, auth_request_id)
                        diag_record["rejected_diagnostic_path"] = diag_path
                        atomic_write(diag_path, json.dumps(diag_record, ensure_ascii=False, indent=2) + "\n")
                        print(
                            f"[WARN] preserving existing durable success for {auth_request_id}; "
                            f"later failure diagnostics written to {diag_path}",
                            file=sys.stderr,
                        )
                    return "ok", existing_durable, current, None
                if cur_phase == "recorded" and not is_success:
                    raise DispatchClaimError(
                        "phase_conflict",
                        "intent phase is already 'recorded'; refusing to overwrite canonical record with failure",
                    )
                # cur_phase in ('completed', 'recorded') and no canonical success files exist yet:
                # recover by completing publication (if success) or recording failure (if completed + failure).
            elif cur_phase not in ("claimed", "submitting", "dispatched"):
                raise DispatchClaimError(
                    "phase_conflict",
                    f"intent phase {cur_phase!r} not in publishable phases",
                )

            if is_success:
                if cur_phase in ("claimed", "submitting", "dispatched"):
                    current.update({
                        "phase": "completed",
                        "publication_state": "publishing",
                        "publication_started_at": now_iso(),
                        "checkpoint_files": post_checkpoint,
                        "known_partial_files": post_checkpoint,
                        "error_code": None,
                        "blocked_reason": None,
                    })
                    write_intent_file(intent_path, current)

                binding_written = _write_binding()
                _write_side_effects()
                record_body = json.dumps(record, ensure_ascii=False, indent=2) + "\n"
                atomic_write(record_path, record_body)

                if not os.path.isfile(record_path):
                    raise DispatchClaimError("publication_not_durable", f"missing canonical record {record_path}")
                if binding_written and not os.path.isfile(binding_written):
                    raise DispatchClaimError("publication_not_durable", f"missing canonical binding {binding_written}")

                current.update({
                    "phase": "recorded",
                    "publication_state": "committed",
                    "published_at": now_iso(),
                    "checkpoint_files": post_checkpoint,
                    "known_partial_files": post_checkpoint,
                    "record_sha256": sha256_text(record_body),
                    "binding_sha256": record.get("runner_binding_sha256"),
                    "error_code": None,
                    "blocked_reason": None,
                })
                write_intent_file(intent_path, current)
                return status, record, current, None

            # Failure / interrupted publication path (cur_phase is not 'recorded').
            final_phase = "interrupted" if status in ("timeout", "incomplete") else "failed"
            current.update({
                "phase": final_phase,
                "publication_state": "failed",
                "error_code": status,
                "blocked_reason": record.get("error"),
            })
            write_intent_file(intent_path, current)
            _write_side_effects()
            atomic_write(record_path, json.dumps(record, ensure_ascii=False, indent=2) + "\n")
            return status, record, current, None
    except DispatchClaimError as exc:
        err_msg = f"{exc.code}: {exc.message}"
        record["status"] = "failed"
        record["error"] = err_msg if not record.get("error") else f"{record['error']}; {err_msg}"
        record["exit_code"] = 1
        record["produce_artifact_hash"] = None
        if role == "produce":
            record["artifact_sha256"] = None
        record["publication_rejected"] = True
        diag_path = rejected_call_record_path(calls_dir, auth_request_id)
        record["rejected_diagnostic_path"] = diag_path
        atomic_write(diag_path, json.dumps(record, ensure_ascii=False, indent=2) + "\n")
        print(
            f"[FAIL] publication transaction rejected publisher ({exc.code}): {exc.message}; diagnostic={diag_path}",
            file=sys.stderr,
        )
        return "failed", record, intent_obj, diag_path


def update_intent_phase(
    ipath,
    lpath,
    updates,
    *,
    expected_intent_id,
    expected_request_id,
    expected_phases,
    expected_owner="gemini",
):
    """Atomically advance intent.json under node lock after verifying ownership, identity, and phase."""
    with node_claim_lock(lpath):
        intent = read_intent_file(ipath)
        if intent.get("owner") != expected_owner:
            raise DispatchClaimError(
                "owner_mismatch",
                f"intent owner {intent.get('owner')!r} != expected {expected_owner!r}",
            )
        if intent.get("intent_id") != expected_intent_id:
            raise DispatchClaimError(
                "intent_superseded",
                f"intent_id {intent.get('intent_id')!r} != expected {expected_intent_id!r}",
            )
        if intent.get("request_id") != expected_request_id:
            raise DispatchClaimError(
                "request_mismatch",
                f"request_id {intent.get('request_id')!r} != expected {expected_request_id!r}",
            )
        current_phase = intent.get("phase")
        if current_phase not in expected_phases:
            raise DispatchClaimError(
                "phase_conflict",
                f"intent phase {current_phase!r} not in expected {sorted(expected_phases)}",
            )
        next_phase = updates.get("phase")
        if next_phase is not None:
            allowed_next = _ALLOWED_PHASE_TRANSITIONS.get(current_phase, set())
            if next_phase not in allowed_next:
                raise DispatchClaimError(
                    "invalid_phase_transition",
                    f"cannot transition intent phase from {current_phase!r} to {next_phase!r}",
                )
        intent.update(updates)
        write_intent_file(ipath, intent)
        return intent


def check_runtime_health(runtime, since=0.0, verify_live=False):
    """Monitor runtime health for visible interactive windows, auth failures, and location refusals."""
    if not isinstance(runtime, dict):
        return
    app_root = runtime.get("app_root")
    if app_root and os.path.isdir(str(app_root)):
        matching = ag._matching_processes(Path(str(app_root)))
        if matching.get("conflicts"):
            raise ag.AntigravityError("instance_invalid", "; ".join(matching["conflicts"][:3]))
        ag_pids = [int(p["pid"]) for p in matching.get("antigravity") or () if p.get("pid")]
        windows = ag._process_main_window_handles(ag_pids) if ag_pids else {}
        if windows:
            raise ag.AntigravityError(
                "interactive_window_detected",
                f"Antigravity opened a visible interactive window (handles={list(windows.values())})",
            )
    auth_log = ag._recent_auth_failure(runtime, since=since) if app_root else None
    if auth_log:
        raise ag.AntigravityError("auth_required", f"Antigravity authentication required (see {auth_log})")
    if app_root and ag._recent_location_refusal(runtime):
        raise ag.AntigravityError("location_cn", "Antigravity log reported CN location refusal")
    if verify_live:
        ag._verify_live_runtime(runtime)


def poll_conversation_readonly(runtime, client, conversation_id, nonce, timeout=1200, poll_interval=0.5, since=0.0):
    """Read-only polling of an existing conversation; never cancels the remote conversation."""
    deadline = time.monotonic() + max(1.0, float(timeout))
    last_state = None
    while time.monotonic() < deadline:
        check_runtime_health(runtime, since=since, verify_live=False)
        info = ag.inspect_conversation(runtime, client, conversation_id, nonce=nonce)
        state = info.get("run_state") or ""
        last_state = state
        if state == "RUN_STATE_IDLE" and info.get("transcript_ready"):
            final, steps, meta = ag.parse_transcript_full(info["transcript_path"], nonce=nonce)
            return {
                "status": "ok",
                "final_message": final,
                "transcript_path": info["transcript_path"],
                "events": steps,
                "meta": meta,
                "run_state": state,
                "planner_models": meta.get("planner_models", []),
            }
        if state in ("RUN_STATE_FAILED", "RUN_STATE_CANCELLED"):
            raise ag.AntigravityError(
                "run_failed",
                f"conversation {conversation_id} ended in state {state}",
            )
        time.sleep(max(0.05, float(poll_interval)))
    raise ag.AntigravityError(
        "timeout",
        f"conversation {conversation_id} did not finish within {timeout}s (last state {last_state})",
    )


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
    ap.add_argument("--attempt", type=int, default=None,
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
            check_runtime_health(runtime, since=0.0, verify_live=False)
            if args.wait:
                res = poll_conversation_readonly(
                    runtime, client, args.poll_conversation, args.binding_nonce,
                    timeout=args.timeout, since=time.time(),
                )
                check_runtime_health(runtime, since=0.0, verify_live=True)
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
            if exc.code == "timeout":
                return 124
            if exc.code in ("interactive_window_detected", "auth_required", "location_cn"):
                return 4
            return 1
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
    adopt_intent_path = None
    adopt_intent_lock = None
    adopt_intent_obj = None
    if role == "produce":
        allowed_paths = [args.produce_artifact]
        if args.sandbox == "danger-full-access":
            print("[FAIL] governed production must use workspace-write", file=sys.stderr)
            return 2
        try:
            head_before = _git_rev_parse_head(cwd)
        except DispatchClaimError as exc:
            print(f"[FAIL] {exc.code}: {exc.message}", file=sys.stderr)
            return 4
        if args.resume_intent and not args.poll_conversation:
            try:
                _rip, _rlp, resume_intent_obj = find_intent_canonically(
                    project, args.resume_intent, task_id=args.task_id, node_id=args.node_id,
                )
            except DispatchClaimError as exc:
                print(f"[FAIL] resume intent load failed ({exc.code}): {exc.message}", file=sys.stderr)
                return 4
            if not resume_intent_obj:
                print(f"[FAIL] resume intent not found canonically: {args.resume_intent}", file=sys.stderr)
                return 4
            reconcile_errs = reconcile_dirty_workspace(
                cwd,
                resume_intent_obj,
                allowed_paths,
                expected_task_id=args.task_id or resume_intent_obj.get("task_id"),
                expected_node_id=args.node_id or resume_intent_obj.get("node_id"),
                expected_attempt=args.attempt if args.attempt is not None else resume_intent_obj.get("attempt"),
            )
            if reconcile_errs:
                print(f"[FAIL] dirty workspace attribution failed: {', '.join(reconcile_errs)}", file=sys.stderr)
                return 4
        elif not args.poll_conversation:
            try:
                dirty_lines = _git_lines_strict(cwd, "-c", "core.quotePath=false", "status", "--porcelain=v1", "-uall")
            except DispatchClaimError as exc:
                print(f"[FAIL] {exc.code}: {exc.message}", file=sys.stderr)
                return 4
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

    if args.poll_conversation and not (role == "probe" or args.probe):
        try:
            if args.resume_intent:
                adopt_intent_path, adopt_intent_lock, adopt_intent_obj = find_intent_canonically(
                    project, args.resume_intent, task_id=args.task_id, node_id=args.node_id,
                )
            else:
                adopt_intent_path, adopt_intent_lock, adopt_intent_obj = find_intent_by_conversation(
                    project, args.poll_conversation, task_id=args.task_id, node_id=args.node_id,
                )
        except DispatchClaimError as exc:
            print(f"[FAIL] adoption intent load failed ({exc.code}): {exc.message}", file=sys.stderr)
            return 4
        if not adopt_intent_obj:
            print(f"[FAIL] result adoption requires original dispatch intent for conversation {args.poll_conversation}", file=sys.stderr)
            return 4
        if adopt_intent_obj.get("owner") != "gemini":
            print(f"[FAIL] adoption intent owner mismatch: {adopt_intent_obj.get('owner')!r}", file=sys.stderr)
            return 4
        if not args.request_id or args.request_id != adopt_intent_obj.get("request_id"):
            print("[FAIL] result adoption requires --request-id matching original intent request_id", file=sys.stderr)
            return 4
        if not args.binding_nonce or args.binding_nonce != adopt_intent_obj.get("binding_nonce"):
            print("[FAIL] result adoption requires --binding-nonce matching original intent binding_nonce", file=sys.stderr)
            return 4
        if adopt_intent_obj.get("remote_session_id") != args.poll_conversation:
            print("[FAIL] result adoption conversation_id does not match original intent remote_session_id", file=sys.stderr)
            return 4
        if adopt_intent_obj.get("phase") not in ("dispatched", "completed", "interrupted", "recorded"):
            print(f"[FAIL] result adoption invalid intent phase: {adopt_intent_obj.get('phase')!r}", file=sys.stderr)
            return 4
        if role == "produce":
            if not adopt_intent_obj.get("base_head"):
                print("[FAIL] result adoption missing original base_head", file=sys.stderr)
                return 4
            if not path_in_allowed(cwd, args.produce_artifact, adopt_intent_obj.get("allowed_paths") or []):
                print("[FAIL] result adoption produce_artifact outside original intent allowed_paths", file=sys.stderr)
                return 4
            if not isinstance(adopt_intent_obj.get("pre_snapshot"), dict) or not adopt_intent_obj["pre_snapshot"].get("head"):
                print("[FAIL] result adoption missing original pre-dispatch scope baseline", file=sys.stderr)
                return 4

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
    board_target = {
        "board_verified": False,
        "standalone": True,
        "task_id": "_standalone",
        "node_id": args.node_id or args.work_package or request_id,
        "attempt": int(args.attempt) if args.attempt is not None else 1,
        "verified_attempt": None,
        "attempt_verification": "standalone_unverified",
        "board_verified_at": None,
        "board_node_status": None,
    }
    if resume_intent_obj is not None:
        if args.task_id and str(args.task_id) != str(resume_intent_obj.get("task_id") or ""):
            print(f"[FAIL] --task-id {args.task_id!r} does not match resume intent task_id {resume_intent_obj.get('task_id')!r}", file=sys.stderr)
            return 4
        if args.node_id and str(args.node_id) != str(resume_intent_obj.get("node_id") or ""):
            print(f"[FAIL] --node-id {args.node_id!r} does not match resume intent node_id {resume_intent_obj.get('node_id')!r}", file=sys.stderr)
            return 4
    if not is_probe and role == "produce":
        ref_intent = adopt_intent_obj if args.poll_conversation else resume_intent_obj
        eff_task_arg = args.task_id or (ref_intent.get("task_id") if ref_intent else None)
        eff_node_arg = args.node_id or (ref_intent.get("node_id") if ref_intent else None)
        try:
            board_target = resolve_active_board_target(
                project,
                task_id=eff_task_arg,
                node_id=eff_node_arg,
                work_package=args.work_package,
                caller_attempt=args.attempt,
                resume_intent_obj=ref_intent,
                for_adoption=bool(args.poll_conversation),
            )
        except DispatchClaimError as exc:
            print(f"[FAIL] active board verification failed ({exc.code}): {exc.message}", file=sys.stderr)
            return 4
    dispatch_task_id = board_target["task_id"] or "_standalone"
    dispatch_node_id = board_target["node_id"] or args.work_package or request_id

    # Compute exact runner-owned bookkeeping paths so all other files under
    # _work/dispatch, _work/calls, and _work/agents/gemini remain monitored.
    candidate_intent_path = intent_file_path(project, dispatch_task_id, dispatch_node_id)
    candidate_intent_lock = intent_lock_path(project, dispatch_task_id, dispatch_node_id)
    runner_owned_abs = [
        events_path,
        record_path,
        os.path.join(calls_dir, f"{request_id}.binding.json"),
        candidate_intent_path,
        candidate_intent_lock,
    ]
    if not is_probe:
        runner_owned_abs.extend([
            agent_sessions.workspace_file_path(project, "gemini"),
            agent_sessions.session_file_path(project, "gemini"),
            agent_sessions.context_file_path(project, "gemini"),
            os.path.join(str(agent_sessions.agent_dir(project, "gemini")), ".session.lock"),
        ])
    if not args.no_ledger and args.ledger:
        runner_owned_abs.append(os.path.abspath(args.ledger))
    if output:
        runner_owned_abs.append(output)
    if resume_intent_obj is not None and resume_intent_obj.get("request_id"):
        runner_owned_abs.append(
            intent_history_path(project, dispatch_task_id, resume_intent_obj["request_id"])
        )
    if adopt_intent_path:
        runner_owned_abs.append(adopt_intent_path)
    if adopt_intent_lock:
        runner_owned_abs.append(adopt_intent_lock)
    runner_owned_rel_paths = tuple(sorted({_norm_rel(cwd, p) for p in runner_owned_abs if p}))

    pre_snapshot = None
    if role == "produce":
        if args.poll_conversation:
            pre_snapshot = adopt_intent_obj["pre_snapshot"]
        else:
            try:
                pre_snapshot = capture_workspace_snapshot(cwd, exclude_ignored_paths=runner_owned_rel_paths)
            except DispatchClaimError as exc:
                print(f"[FAIL] pre-dispatch snapshot failed ({exc.code}): {exc.message}", file=sys.stderr)
                return 4

    initial_checkpoint = collect_checkpoint_files(cwd, allowed_paths) if role == "produce" else {}
    if not is_probe and not args.poll_conversation:
        try:
            claim_attempt = int(board_target["attempt"])
            intent_path, intent_lock, intent_obj = claim_dispatch_intent(
                project,
                dispatch_task_id,
                dispatch_node_id,
                attempt=claim_attempt,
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
                pre_snapshot=pre_snapshot,
                expected_supersedes_intent_id=resume_intent_obj["intent_id"] if resume_intent_obj else None,
                board_verified=bool(board_target["board_verified"]),
                attempt_verification=board_target["attempt_verification"],
                board_verified_at=board_target["board_verified_at"],
                board_node_status=board_target["board_node_status"],
            )
        except DispatchClaimError as exc:
            print(f"[FAIL] dispatch claim blocked ({exc.code}): {exc.message}", file=sys.stderr)
            return 4
    elif adopt_intent_obj is not None:
        intent_path = adopt_intent_path
        intent_lock = adopt_intent_lock
        intent_obj = adopt_intent_obj
        dispatch_task_id = intent_obj.get("task_id") or dispatch_task_id
        dispatch_node_id = intent_obj.get("node_id") or dispatch_node_id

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
            check_runtime_health(runtime, since=started, verify_live=False)
            if args.wait:
                result = poll_conversation_readonly(
                    runtime, client, conv_id, args.binding_nonce,
                    timeout=args.timeout, since=started,
                )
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
            if intent_path and intent_lock and intent_obj:
                try:
                    intent_obj = update_intent_phase(
                        intent_path,
                        intent_lock,
                        {"phase": "submitting", "submitted_attempt": True},
                        expected_intent_id=intent_obj["intent_id"],
                        expected_request_id=request_id,
                        expected_phases=("claimed",),
                    )
                except DispatchClaimError as exc:
                    print(f"[FAIL] dispatch phase conflict ({exc.code}): {exc.message}", file=sys.stderr)
                    return 4
            conv_id, _conv = client.create_conversation(wire_prompt, title, resolved_model, project_id=project_id,
                                                        tags=[ag.TAG, role, request_id])
            if intent_path and intent_lock and intent_obj:
                intent_obj = update_intent_phase(
                    intent_path,
                    intent_lock,
                    {"remote_session_id": conv_id, "phase": "dispatched"},
                    expected_intent_id=intent_obj["intent_id"],
                    expected_request_id=request_id,
                    expected_phases=("submitting",),
                )
            event_log.append({"type": "created", "at": now_iso(), "conversation_id": conv_id})
            result = poll_conversation_readonly(runtime, client, conv_id, nonce, timeout=args.timeout, since=started)
        raw_message = result["final_message"]
        transcript_path = result["transcript_path"]
        transcript_hash = ag.sha256_file(transcript_path)
        planner_models = result.get("planner_models") or []
        tool_calls = extract_tool_calls(result.get("events"))
        event_log.append({"type": "finished", "at": now_iso(), "run_state": result.get("run_state"),
                          "transcript_path": transcript_path})
        status = "ok"
    except ag.AntigravityError as exc:
        if exc.code == "timeout":
            status = "timeout"
        elif exc.code in ("interactive_window_detected", "auth_required", "location_cn"):
            status = exc.code
        else:
            status = "failed"
        err = f"{exc.code}: {exc.message}"
        event_log.append({"type": "error", "at": now_iso(), "code": exc.code, "message": exc.message})
    except DispatchClaimError as exc:
        status = "failed"
        err = f"{exc.code}: {exc.message}"
        event_log.append({"type": "error", "at": now_iso(), "code": exc.code, "message": exc.message})

    if status == "ok":
        try:
            check_runtime_health(runtime, since=started, verify_live=True)
        except ag.AntigravityError as exc:
            status = exc.code if exc.code in ("interactive_window_detected", "auth_required", "location_cn") else "failed"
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
        try:
            post_snapshot = capture_workspace_snapshot(cwd, exclude_ignored_paths=runner_owned_rel_paths)
            scope_violation, scope_receipt = verify_complete_scope(
                cwd,
                pre_snapshot,
                post_snapshot,
                allowed_paths,
                allow_commit=args.allow_commit,
                runner_owned_paths=runner_owned_rel_paths,
            )
            post_checkpoint = collect_checkpoint_files(cwd, allowed_paths)
        except DispatchClaimError as exc:
            scope_violation = [f"{exc.code}:{exc.message}"]
            scope_receipt = {"ok": False, "violations": scope_violation}
        if scope_violation:
            status = "scope-violation"
            if not err:
                err = f"scope_violation: {', '.join(scope_violation[:10])}"
        elif status == "ok" and os.path.isfile(args.produce_artifact):
            produced_hash = _strict_sha256_file(args.produce_artifact)
        elif status == "ok":
            scope_violation.append("declared produce artifact was not created")
            status = "failed"
            if not err:
                err = "declared produce artifact was not created"

    head_after = None
    if role == "produce" and head_before:
        if common:
            head_after = common.git_output(cwd, "rev-parse", "HEAD")
        else:
            rc_ha, out_ha, _ = _git_run(cwd, "rev-parse", "HEAD")
            head_after = out_ha.strip() if rc_ha == 0 else None

    board_verified = bool(board_target["board_verified"]) or bool(intent_obj and intent_obj.get("board_verified"))
    attempt_verification = (
        board_target["attempt_verification"]
        if board_target["board_verified"]
        else (
            intent_obj.get("attempt_verification")
            if intent_obj and intent_obj.get("attempt_verification")
            else "standalone_unverified"
        )
    )
    board_verified_at = (
        board_target["board_verified_at"]
        if board_target["board_verified"]
        else (intent_obj.get("board_verified_at") if intent_obj else None)
    )
    raw_intent_task = (
        intent_obj.get("task_id")
        if intent_obj
        else (resume_intent_obj.get("task_id") if resume_intent_obj else None)
    )
    auth_task_id = raw_intent_task if (board_verified and raw_intent_task and raw_intent_task != "_standalone") else None
    auth_node_id = (
        intent_obj.get("node_id")
        if intent_obj
        else (resume_intent_obj.get("node_id") if resume_intent_obj else None)
    )
    auth_request_id = (intent_obj.get("request_id") if intent_obj else None) or request_id
    raw_attempt = (
        int(intent_obj["attempt"])
        if intent_obj and intent_obj.get("attempt") is not None
        else (
            int(resume_intent_obj["attempt"])
            if resume_intent_obj and resume_intent_obj.get("attempt") is not None
            else int(board_target["attempt"])
        )
    )
    verified_attempt = raw_attempt if board_verified else None
    trusted_checkpoint_out = (
        post_checkpoint
        if (status == "ok" and not scope_violation)
        else (
            dict(intent_obj.get("checkpoint_files") or {})
            if intent_obj
            else (dict(resume_intent_obj.get("checkpoint_files") or {}) if resume_intent_obj else {})
        )
    )

    record = {
        "request_id": auth_request_id,
        "protocol_version": 2,
        "status": status,
        "ephemeral": is_probe,
        "role": role,
        "role_source": role_source,
        "task_owner": task_owner,
        "task_id": auth_task_id,
        "board_task": auth_task_id,
        "node_id": auth_node_id,
        "board_node": auth_node_id if board_verified else None,
        "milestone": args.milestone,
        "work_package": auth_node_id or args.work_package,
        "attempt": raw_attempt,
        "verified_attempt": verified_attempt,
        "board_verified": board_verified,
        "attempt_verification": attempt_verification,
        "board_verified_at": board_verified_at,
        "standalone": not board_verified,
        "produce_request_id": args.produce_request_id,
        "produce_artifact": os.path.abspath(args.produce_artifact) if args.produce_artifact else None,
        "produce_artifact_hash": produced_hash,
        "commit": head_after,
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
        "artifact_sha256": produced_hash if role == "produce" else (env_info.get("version_hash") if env_info else None),
        "budget": budget_info,
        "schema_path": os.path.abspath(args.schema) if args.schema else None,
        "schema_valid": schema_valid,
        "schema_errors": schema_errors[:20],
        "exit_code": None if status == "ok" else (4 if status in ("model-mismatch", "scope-violation", "interactive_window_detected", "auth_required", "location_cn") else 1),
        "final_message": raw_message,
        "binding_nonce": nonce,
        "contract": run_gpt.contract_info(),
        "workspace": common.workspace_identity(cwd) if common else None,
        "caller_workspace": common.workspace_identity(project) if common else None,
        "authority": {
            "head_before": head_before,
            "head_after": head_after,
            "scope_violation": scope_violation,
            "checkpoint_files": trusted_checkpoint_out,
            "allow_commit": bool(args.allow_commit),
        },
        "scope_receipt": scope_receipt,
        "dispatch_intent": {
            "intent_id": intent_obj.get("intent_id") if intent_obj else None,
            "intent_path": intent_path,
            "task_id": raw_intent_task if intent_obj else None,
            "node_id": auth_node_id if intent_obj else None,
            "attempt": raw_attempt if intent_obj else None,
            "verified_attempt": verified_attempt if intent_obj else None,
            "board_verified": board_verified,
            "attempt_verification": attempt_verification,
            "board_verified_at": board_verified_at,
            "standalone": not board_verified,
            "supersedes_intent_id": intent_obj.get("supersedes_intent_id") if intent_obj else None,
            "supersedes_request_id": intent_obj.get("supersedes_request_id") if intent_obj else None,
            "supersession_proof": intent_obj.get("supersession_proof") if intent_obj else None,
            "termination_proof": intent_obj.get("termination_proof") if intent_obj else None,
            "resumed_from_intent": (
                intent_obj.get("resumed_from_intent")
                if intent_obj and intent_obj.get("resumed_from_intent")
                else (resume_intent_obj.get("intent_id") if resume_intent_obj else None)
            ),
        } if (intent_obj or resume_intent_obj) else None,
        "error": err,
    }

    if role == "produce" and status == "ok" and not scope_violation:
        # The raw transcript is authoritative for the Gemini production binding.
        record["transcript_sha256"] = transcript_hash

    status, record, intent_obj, _rejected_path = publish_dispatch_result(
        intent_path=intent_path,
        intent_lock=intent_lock,
        intent_obj=intent_obj,
        auth_request_id=auth_request_id,
        role=role,
        status=status,
        scope_violation=scope_violation,
        post_checkpoint=post_checkpoint,
        record=record,
        record_path=record_path,
        calls_dir=calls_dir,
        raw_message=raw_message,
        result_obj=result_obj,
        no_ledger=args.no_ledger,
        ledger_path=args.ledger,
        finished_iso=finished_iso,
        is_probe=is_probe,
        project=project,
        args_model=args.model,
        resolved_model=resolved_model,
        actual_model=actual_model,
        model_verified=model_verified,
        resolved_effort=resolved_effort,
        cwd=cwd,
        conv_id=conv_id,
        new_session_reason=new_session_reason,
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
    if status in ("model-mismatch", "scope-violation", "interactive_window_detected", "auth_required", "location_cn"):
        return 4
    if scope_violation:
        return 4
    return 0 if status == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())

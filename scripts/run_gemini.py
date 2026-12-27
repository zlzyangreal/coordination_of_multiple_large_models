#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""The single protected entry point for local Gemini (Antigravity App) calls.

Same governance contract as run_gpt.py: persistent call record, plan/review gates,
facts check, review budget, schema validation, artifact capture and explicit roles.
No HTTP second path and no fallback to another lane exists here.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import uuid
from datetime import datetime, timezone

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


def main():
    ap = argparse.ArgumentParser(description="single entry point for local Gemini (Antigravity) calls")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--prompt")
    src.add_argument("--prompt-file")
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
    ap.add_argument("--new-session-reason", default=None,
                    choices=agent_sessions.NEW_SESSION_REASONS,
                    help="explicit reason recorded for new conversation")
    ap.add_argument("--allow-stable-produce", action="store_true")
    ap.add_argument("--calls-dir", default=os.path.join("_work", "calls"))
    ap.add_argument("--ledger", default=os.path.join("_work", "quota_ledger.md"))
    ap.add_argument("--no-ledger", action="store_true")
    args = ap.parse_args()

    project = os.path.abspath(os.getcwd())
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
    else:
        prompt = args.prompt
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

    # Resolve and validate the live local app instance; never silently fall back.
    try:
        runtime = ag.discover_runtime()
        client = ag.AntigravityClient(runtime)
        ag.startup_check(runtime)
        client.handshake()
    except ag.AntigravityError as exc:
        print(f"[FAIL] antigravity {exc.code}: {exc.message}", file=sys.stderr)
        return 2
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
        if not args.produce_artifact:
            print("[FAIL] a produce call needs --produce-artifact", file=sys.stderr)
            return 2
        args.produce_artifact = os.path.abspath(args.produce_artifact)
    else:
        output = None

    head_before = None
    if role == "produce":
        args.produce_artifact = os.path.abspath(args.produce_artifact)
        if args.sandbox == "danger-full-access":
            print("[FAIL] governed production must use workspace-write", file=sys.stderr)
            return 2
        if common:
            head_before = common.git_output(cwd, "rev-parse", "HEAD")
            if common.git_output(cwd, "status", "--porcelain"):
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
        capsule = agent_sessions.context_capsule(project, "gemini")
        if capsule:
            prompt = capsule + "\n\n" + prompt.lstrip()

    nonce = uuid.uuid4().hex
    kind = "review" if role in REVIEW_ROLES else ("plan" if role == "plan" else "produce")
    if is_probe:
        wire_prompt = prompt.rstrip() + f"\n\n<!-- MMC-PROBE-BINDING request_id={request_id} nonce={nonce} -->\n"
    else:
        wire_prompt, trailer = ag.inject_trailer(prompt, kind, request_id, nonce,
                                                 work_package=args.work_package or "",
                                                 produce_request_id=args.produce_request_id or "")
    title = f"DSH coordination {request_id} [{role}]"
    started = time.time()
    started_iso = now_iso()
    event_log = []
    conv_id = None
    raw_message = None
    status = "failed"
    err = None
    transcript_path = None
    transcript_hash = None
    events_hash = None
    planner_models = []
    try:
        conv_id, _conv = client.create_conversation(wire_prompt, title, resolved_model, project_id=project_id,
                                                    tags=[ag.TAG, role, request_id])
        event_log.append({"type": "created", "at": now_iso(), "conversation_id": conv_id})
        result = ag.wait_for_result(runtime, client, conv_id, nonce, timeout=args.timeout)
        raw_message = result["final_message"]
        transcript_path = result["transcript_path"]
        transcript_hash = ag.sha256_file(transcript_path)
        planner_models = result.get("planner_models") or []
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
    if output and os.path.isfile(output):
        events_hash = common.sha256_file(events_path) if common else None
    else:
        events_hash = common.sha256_file(events_path) if common else None

    produced_hash = None
    scope_violation = []
    if role == "produce" and status == "ok" and os.path.isfile(args.produce_artifact):
        produced_hash = common.sha256_file(args.produce_artifact) if common else None
    elif role == "produce" and status == "ok":
        scope_violation.append("declared produce artifact was not created")
        status = "failed"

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
        "exit_code": None if status == "ok" else (4 if status == "model-mismatch" else 1),
        "final_message": raw_message,
        "binding_nonce": nonce,
        "contract": run_gpt.contract_info(),
        "workspace": common.workspace_identity(cwd) if common else None,
        "caller_workspace": common.workspace_identity(project) if common else None,
        "authority": {"head_before": head_before, "scope_violation": scope_violation},
        "error": err,
    }
    if role in REVIEW_ROLES and status == "ok" and result_obj is not None:
        binding = build_binding("review", record, raw_message or "")
        binding_path = os.path.join(calls_dir, f"{request_id}.binding.json")
        with open(binding_path, "w", encoding="utf-8") as fh:
            json.dump(binding, fh, ensure_ascii=False, indent=2)
        record["runner_binding_path"] = os.path.abspath(binding_path)
        record["runner_binding_sha256"] = binding["binding_sha256"]
    elif role == "produce" and status == "ok":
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
    if role == "produce" and head_before and common:
        after = common.git_output(cwd, "rev-parse", "HEAD")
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
    if reserved and review_budget:
        review_budget.finalize(project, request_id)
    print(json.dumps(record, ensure_ascii=False))
    print(f"[run] {status} in {duration}s conversation={conv_id} model={model} effort={resolved_effort} record={record_path}",
          file=sys.stderr)
    if status == "timeout":
        return 124
    if status == "schema-invalid":
        return 3
    if status == "model-mismatch":
        return 4
    if scope_violation:
        return 4
    return 0 if status == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())

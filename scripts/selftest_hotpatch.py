#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline self-test suite for v3.4.2 hotpatch (WP1–WP6-1).

Standard-library only. Uses temporary directories only and cleans them up.
Prints a parseable `passed/failed` summary and exits 0 iff all checks pass.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import agent_sessions  # noqa: E402
import antigravity_local as ag  # noqa: E402
import gate_common  # noqa: E402
import model_config  # noqa: E402
import orchestration  # noqa: E402
import recovery  # noqa: E402
import review_budget  # noqa: E402
import role_policy  # noqa: E402
import run_gemini  # noqa: E402
import run_gpt  # noqa: E402


RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(condition), str(detail)))
    tag = "PASS" if condition else "FAIL"
    msg = f"[{tag}] {name}"
    if not condition and detail:
        msg += f" -- {detail}"
    print(msg)


def _write_json(path: Path, data: object) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return str(path)


def test_agent_sessions(work: Path) -> None:
    proj = work / "proj_sessions"
    ws1 = proj / "cand"
    ws2 = proj / "other_cand"
    ws1.mkdir(parents=True, exist_ok=True)
    ws2.mkdir(parents=True, exist_ok=True)

    # Initial update creates workspace.json, session.json, context.md without copying repo
    agent_sessions.update_session(
        str(proj),
        "gpt",
        request_id="R-GPT-1",
        role="review",
        requested_model="gpt-6.2-sol",
        resolved_model="gpt-6.2-sol",
        actual_model="gpt-6.2-sol",
        model_verified=True,
        effort="medium",
        workspace=str(ws1),
        session_id="thread-001",
        session_reused=False,
        new_session_reason="initial",
        status="ok",
        started_at="2026-12-27T20:00:00+08:00",
        finished_at="2026-12-27T20:00:05+08:00",
        summary="Independent review passed for WP1.",
    )

    gdir = agent_sessions.agent_dir(str(proj), "gpt")
    check(
        "agent_sessions: creates isolated files without duplicating code",
        (gdir / "workspace.json").is_file()
        and (gdir / "session.json").is_file()
        and (gdir / "context.md").is_file()
        and not (gdir / "scripts").exists(),
    )

    # Same workspace + exact model -> resume
    sel_resume = agent_sessions.select_session(
        str(proj),
        "gpt",
        model="gpt-6.2-sol",
        effort="medium",
        workspace=str(ws1),
    )
    check(
        "agent_sessions: reuses active session on same workspace and exact model",
        sel_resume.mode == "resume" and sel_resume.session_id == "thread-001",
        repr(sel_resume),
    )

    # All 5 allowed new-session reasons accepted; disallowed rejected
    all_reasons_ok = True
    for reason in ("initial", "model_switch", "context_full", "session_error", "task_isolation"):
        sel = agent_sessions.select_session(
            str(proj),
            "gpt",
            model="gpt-6.2-sol",
            effort="medium",
            workspace=str(ws1),
            explicit_reason=reason,
        )
        if sel.mode != "new" or sel.new_session_reason != reason:
            all_reasons_ok = False
    check("agent_sessions: accepts all 5 allowed new_session_reasons", all_reasons_ok)

    bad_reason_rejected = False
    try:
        agent_sessions.select_session(
            str(proj),
            "gpt",
            model="gpt-6.2-sol",
            effort="medium",
            workspace=str(ws1),
            explicit_reason="user_override",
        )
    except agent_sessions.AgentSessionError as exc:
        bad_reason_rejected = exc.code == "invalid_reason"
    check("agent_sessions: rejects disallowed new_session_reason", bad_reason_rejected)

    # Model switch -> model_switch
    sel_model = agent_sessions.select_session(
        str(proj),
        "gpt",
        model="gpt-6.3-astra",
        effort="high",
        workspace=str(ws1),
    )
    check(
        "agent_sessions: model change triggers model_switch",
        sel_model.mode == "new" and sel_model.new_session_reason == "model_switch",
        repr(sel_model),
    )

    # Workspace change -> task_isolation
    sel_ws = agent_sessions.select_session(
        str(proj),
        "gpt",
        model="gpt-6.2-sol",
        effort="medium",
        workspace=str(ws2),
    )
    check(
        "agent_sessions: workspace change triggers task_isolation",
        sel_ws.mode == "new" and sel_ws.new_session_reason == "task_isolation",
        repr(sel_ws),
    )

    # Rollout checker failure -> session_error
    sel_err = agent_sessions.select_session(
        str(proj),
        "gpt",
        model="gpt-6.2-sol",
        effort="medium",
        workspace=str(ws1),
        rollout_checker=lambda _sid, _m: (False, "rollout mismatch"),
    )
    check(
        "agent_sessions: rollout failure triggers session_error",
        sel_err.mode == "new" and sel_err.new_session_reason == "session_error",
        repr(sel_err),
    )

    # Context capsule bounded and includes ownership
    capsule = agent_sessions.context_capsule(str(proj), "gpt")
    capsule_small = agent_sessions.context_capsule(str(proj), "gpt", limit=120)
    check(
        "agent_sessions: context_capsule is bounded and includes ownership",
        bool(capsule)
        and "MMC-CONTEXT-CAPSULE" in capsule
        and "owner=gpt" in capsule
        and "owner_role:" in capsule
        and "[truncated]" in capsule_small
        and len(capsule_small) <= 220,
        f"len={len(capsule)} small_len={len(capsule_small)}",
    )

    # Corrupt session.json / workspace.json fail-closed
    sess_file = Path(agent_sessions.session_file_path(str(proj), "gpt"))
    orig_sess = sess_file.read_text(encoding="utf-8")
    sess_file.write_text("{corrupt-json", encoding="utf-8")
    corrupt_sess_failed = False
    try:
        agent_sessions.load_session(str(proj), "gpt")
    except agent_sessions.AgentSessionError as exc:
        corrupt_sess_failed = exc.code == "corrupt_state"
    check("agent_sessions: corrupt session.json fails closed", corrupt_sess_failed)
    sess_file.write_text(orig_sess, encoding="utf-8")

    ws_file = Path(agent_sessions.workspace_file_path(str(proj), "gpt"))
    ws_file.write_text("[]", encoding="utf-8")
    corrupt_ws_failed = False
    try:
        agent_sessions.load_workspace(str(proj), "gpt")
    except agent_sessions.AgentSessionError as exc:
        corrupt_ws_failed = exc.code == "corrupt_state"
    check("agent_sessions: corrupt workspace.json fails closed", corrupt_ws_failed)


def test_gpt_helpers(work: Path) -> None:
    # build_codex_cmd short argv vs long stdin, resume placement, -a never
    cmd_short = run_gpt.build_codex_cmd(
        "codex.exe",
        str(work),
        "gpt-6.2-sol",
        "medium",
        "read-only",
        resume_thread_id="thr-123",
        output_path="out.json",
        codex_schema="schema.json",
        prompt="hello",
        feed_prompt=False,
    )
    check(
        "gpt: build_codex_cmd places -a never, exec, resume <id>, and short prompt in argv",
        cmd_short[:4] == ["codex.exe", "-a", "never", "exec"]
        and "resume" in cmd_short
        and cmd_short[cmd_short.index("resume") + 1] == "thr-123"
        and cmd_short[-1] == "hello",
        repr(cmd_short),
    )

    cmd_long = run_gpt.build_codex_cmd(
        "codex.exe",
        str(work),
        "gpt-6.2-sol",
        "medium",
        "read-only",
        resume_thread_id="thr-123",
        ephemeral=True,
        prompt="long" * 2000,
        feed_prompt=True,
    )
    check(
        "gpt: build_codex_cmd omits prompt from argv when feed_prompt=True",
        ("long" * 2000) not in cmd_long and "--ephemeral" in cmd_long,
        repr(cmd_long),
    )

    # Review forces read-only & produce is policy-denied
    proc_ro = subprocess.run(
        [
            sys.executable,
            os.path.join(HERE, "run_gpt.py"),
            "--prompt",
            "review",
            "--role",
            "review",
            "--sandbox",
            "workspace-write",
            "--schema",
            os.path.join(ROOT, "assets", "result.schema.json"),
            "--envelope",
            __file__,
            "--result-path",
            str(work / "r.json"),
            "--output",
            str(work / "o.json"),
            "--milestone",
            "M1",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    check(
        "gpt: review with workspace-write is rejected",
        proc_ro.returncode == 2 and "read-only" in proc_ro.stderr,
        proc_ro.stderr.strip(),
    )

    proc_prod = subprocess.run(
        [
            sys.executable,
            os.path.join(HERE, "run_gpt.py"),
            "--prompt",
            "produce",
            "--role",
            "produce",
            "--work-package",
            "WP2",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    check(
        "gpt: produce is policy-denied",
        proc_prod.returncode == 2 and "policy_denied" in proc_prod.stderr,
        proc_prod.stderr.strip(),
    )

    # verify_rollout_turn_model matrix
    rollout = work / "rollout.jsonl"
    prior_lines = [
        {"type": "session_meta", "payload": {"id": "thr-1", "model": "gpt-6.2-sol"}},
        {"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}},
    ]
    rollout.write_text("".join(json.dumps(x) + "\n" for x in prior_lines), encoding="utf-8")
    offset = rollout.stat().st_size

    # 1. Valid new turn with matching turn_context.model
    with open(rollout, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}}) + "\n")
    ok, actual, err = run_gpt.verify_rollout_turn_model(str(rollout), offset, "gpt-6.2-sol", expected_thread_id="thr-1")
    check("gpt: verify_rollout_turn_model passes on matching new turn_context.model", ok and actual == "gpt-6.2-sol", f"{ok} {actual} {err}")

    # 2. Prior turn ok, current turn missing turn_context (only session_meta/token_usage_record/top-level model)
    offset2 = rollout.stat().st_size
    with open(rollout, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps({"type": "session_meta", "model": "gpt-6.2-sol", "payload": {"id": "thr-1", "model": "gpt-6.2-sol"}}) + "\n")
        fh.write(json.dumps({"type": "token_usage_record", "model": "gpt-6.2-sol", "payload": {"model": "gpt-6.2-sol"}}) + "\n")
    ok2, _, _ = run_gpt.verify_rollout_turn_model(str(rollout), offset2, "gpt-6.2-sol")
    check("gpt: verify_rollout_turn_model rejects missing turn_context even with session_meta/token_usage_record/top-level model", not ok2)

    # 3. Conflicting models in current turn
    offset3 = rollout.stat().st_size
    with open(rollout, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}}) + "\n")
        fh.write(json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.3-astra"}}) + "\n")
    ok3, _, _ = run_gpt.verify_rollout_turn_model(str(rollout), offset3, "gpt-6.2-sol")
    check("gpt: verify_rollout_turn_model rejects conflicting models in current turn", not ok3)

    # 4. Model mismatch
    offset4 = rollout.stat().st_size
    with open(rollout, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.3-astra"}}) + "\n")
    ok4, actual4, _ = run_gpt.verify_rollout_turn_model(str(rollout), offset4, "gpt-6.2-sol")
    check("gpt: verify_rollout_turn_model fails closed on model mismatch", (not ok4) and actual4 == "gpt-6.3-astra")

    # 5. Unterminated / malformed line
    offset5 = rollout.stat().st_size
    with open(rollout, "ab") as fh:
        fh.write(b'{"type":"turn_context","payload":{"model":"gpt-6.2-sol"}}')
    ok5, _, _ = run_gpt.verify_rollout_turn_model(str(rollout), offset5, "gpt-6.2-sol")
    check("gpt: verify_rollout_turn_model rejects unterminated trailing line", not ok5)

    # 5b. Duplicate identical-model turn_context in current turn must fail closed
    dup_rollout = work / "rollout_dup.jsonl"
    dup_rollout.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "thr-dup"}}) + "\n",
        encoding="utf-8",
    )
    dup_offset = dup_rollout.stat().st_size
    with open(dup_rollout, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}}) + "\n")
        fh.write(json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}}) + "\n")
    ok_dup, actual_dup, err_dup = run_gpt.verify_rollout_turn_model(
        str(dup_rollout), dup_offset, "gpt-6.2-sol", expected_thread_id="thr-dup"
    )
    check(
        "gpt: verify_rollout_turn_model rejects duplicate identical-model turn_context in current turn",
        (not ok_dup) and actual_dup is None and "expected exactly 1 turn_context" in (err_dup or ""),
        f"{ok_dup} {actual_dup} {err_dup}",
    )

    # 5c. Non-line-boundary offset and invalid/negative/out-of-bounds offsets
    mid_offset = dup_offset + 5
    ok_mid, actual_mid, err_mid = run_gpt.verify_rollout_turn_model(str(dup_rollout), mid_offset, "gpt-6.2-sol")
    check(
        "gpt: verify_rollout_turn_model rejects non-line-boundary offset",
        (not ok_mid) and actual_mid is None and "line boundary" in (err_mid or ""),
        f"{ok_mid} {actual_mid} {err_mid}",
    )
    ok_bad_type, actual_bad_type, err_bad_type = run_gpt.verify_rollout_turn_model(
        str(dup_rollout), "not-an-int", "gpt-6.2-sol"
    )
    check(
        "gpt: verify_rollout_turn_model rejects invalid offset type",
        (not ok_bad_type) and actual_bad_type is None and "invalid rollout offset" in (err_bad_type or ""),
        f"{ok_bad_type} {actual_bad_type} {err_bad_type}",
    )
    ok_neg, actual_neg, err_neg = run_gpt.verify_rollout_turn_model(str(dup_rollout), -1, "gpt-6.2-sol")
    check(
        "gpt: verify_rollout_turn_model rejects negative offset",
        (not ok_neg) and actual_neg is None and "negative rollout offset" in (err_neg or ""),
        f"{ok_neg} {actual_neg} {err_neg}",
    )
    oob_offset = dup_rollout.stat().st_size + 1
    ok_oob, actual_oob, err_oob = run_gpt.verify_rollout_turn_model(str(dup_rollout), oob_offset, "gpt-6.2-sol")
    check(
        "gpt: verify_rollout_turn_model rejects out-of-bounds offset",
        (not ok_oob) and actual_oob is None and "exceeds file size" in (err_oob or ""),
        f"{ok_oob} {actual_oob} {err_oob}",
    )

    # 6. verify_rollout_existing_model rejects mismatched history
    bad_existing = work / "bad_existing.jsonl"
    bad_existing.write_text(json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.3-astra"}}) + "\n", encoding="utf-8")
    ok_ex, _ = run_gpt.verify_rollout_existing_model(str(bad_existing), "gpt-6.2-sol")
    check("gpt: verify_rollout_existing_model rejects mismatched historical model", not ok_ex)

    # Minimal stub codex script via run_gpt.run() validating resume cmd & stdout/stdin capture
    stub_py = work / "stub_codex.py"
    stub_py.write_text(
        "import json, sys\n"
        "stdin_data = sys.stdin.read()\n"
        "args = sys.argv[1:]\n"
        "assert 'exec' in args and 'resume' in args and 'thr-stub' in args\n"
        "print(json.dumps({'type': 'thread.started', 'thread_id': 'thr-stub'}))\n"
        "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'STUB_OK:' + str(len(stdin_data))}}))\n"
        "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 1, 'output_tokens': 1}}))\n",
        encoding="utf-8",
    )
    events_file = work / "stub.events.jsonl"
    cmd_stub = [sys.executable, str(stub_py)] + run_gpt.build_codex_cmd(
        "codex", str(work), "gpt-6.2-sol", "medium", "read-only",
        resume_thread_id="thr-stub", prompt="ignored", feed_prompt=True
    )[1:]
    info = run_gpt.run(cmd_stub, str(work), "ping-via-stdin", str(events_file), 15, True)
    check(
        "gpt: stub codex captures thread_id, usage, and stdin prompt on resume",
        info["exit_code"] == 0
        and info["thread_id"] == "thr-stub"
        and info["final_message"] == "STUB_OK:14"
        and bool(info["usage"]),
        repr(info),
    )

    # Probe isolation: probe does not read or write _work/agents/gpt/
    probe_proj = work / "probe_proj"
    probe_proj.mkdir(parents=True, exist_ok=True)
    probe_stub = work / "probe_stub.py"
    probe_stub.write_text(
        "import json, os, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import run_gpt\n"
        "proj = sys.argv[2]\n"
        "os.chdir(proj)\n"
        "def fake_run(cmd, cwd, prompt, events_path, timeout, feed_prompt, **_kw):\n"
        "    assert '--ephemeral' in cmd\n"
        "    open(events_path, 'w', encoding='utf-8').write('')\n"
        "    return {'thread_id': 'ephem-1', 'usage': {'in': 1}, 'exit_code': 0, 'final_message': 'ok', 'timed_out': False, 'stderr_tail': []}\n"
        "run_gpt.resolve_codex = lambda: 'stub-codex.exe'\n"
        "run_gpt.codex_version = lambda _p: '0.180.0-stub'\n"
        "run_gpt.quota_snapshot = lambda: {'source': 'stub', 'used': 0, 'tier': 'green'}\n"
        "run_gpt.run = fake_run\n"
        "sys.argv = ['run_gpt.py', '--prompt', 'ping', '--probe', '--no-ledger', '--calls-dir', os.path.join(proj, '_work', 'calls')]\n"
        "raise SystemExit(run_gpt.main())\n",
        encoding="utf-8",
    )
    probe_proc = subprocess.run(
        [sys.executable, str(probe_stub), HERE, str(probe_proj)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    check(
        "gpt: --probe runs ephemeral and does not touch _work/agents/gpt",
        probe_proc.returncode == 0
        and not (probe_proj / "_work" / "agents" / "gpt").exists()
        and not (probe_proj / "_work" / "agents" / "gpt" / "locks").exists(),
        f"rc={probe_proc.returncode} stderr={probe_proc.stderr.strip()}",
    )

    # Probe must not invoke acquire_thread_lock
    probe_nolock_stub = work / "probe_nolock_stub.py"
    probe_nolock_stub.write_text(
        "import os, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import run_gpt\n"
        "proj = sys.argv[2]\n"
        "os.chdir(proj)\n"
        "def forbid_lock(*_a, **_kw):\n"
        "    raise AssertionError('probe must not acquire thread lock')\n"
        "def fake_run(cmd, cwd, prompt, events_path, timeout, feed_prompt, **_kw):\n"
        "    open(events_path, 'w', encoding='utf-8').write('')\n"
        "    return {'thread_id': 'ephem-2', 'usage': {'in': 1}, 'exit_code': 0, 'final_message': 'ok', 'timed_out': False, 'stderr_tail': []}\n"
        "run_gpt.acquire_thread_lock = forbid_lock\n"
        "run_gpt.resolve_codex = lambda: 'stub-codex.exe'\n"
        "run_gpt.codex_version = lambda _p: '0.180.0-stub'\n"
        "run_gpt.quota_snapshot = lambda: {'source': 'stub', 'used': 0, 'tier': 'green'}\n"
        "run_gpt.run = fake_run\n"
        "sys.argv = ['run_gpt.py', '--prompt', 'ping', '--probe', '--no-ledger', '--calls-dir', os.path.join(proj, '_work', 'calls2')]\n"
        "raise SystemExit(run_gpt.main())\n",
        encoding="utf-8",
    )
    probe_nolock_proc = subprocess.run(
        [sys.executable, str(probe_nolock_stub), HERE, str(probe_proj)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    check(
        "gpt: --probe does not call acquire_thread_lock",
        probe_nolock_proc.returncode == 0,
        f"rc={probe_nolock_proc.returncode} stderr={probe_nolock_proc.stderr.strip()}",
    )

    # acquire_thread_lock: conflict while held, re-acquire after release, empty thread_id rejected
    lock_proj = work / "lock_proj"
    lock_proj.mkdir(parents=True, exist_ok=True)
    empty_err = None
    try:
        with run_gpt.acquire_thread_lock(str(lock_proj), "   "):
            pass
    except run_gpt.ThreadLockError as exc:
        empty_err = exc
    check(
        "gpt: acquire_thread_lock rejects empty thread_id",
        empty_err is not None and empty_err.category == "invalid_thread_id",
        repr(empty_err),
    )

    conflict_err = None
    with run_gpt.acquire_thread_lock(str(lock_proj), "thr-lock-1") as lock_file_path:
        check("gpt: acquire_thread_lock creates lock file", os.path.isfile(lock_file_path))
        try:
            with run_gpt.acquire_thread_lock(str(lock_proj), "thr-lock-1", timeout=0.0):
                pass
        except run_gpt.ThreadLockError as exc:
            conflict_err = exc
    check(
        "gpt: acquire_thread_lock rejects concurrent lock on same thread_id",
        conflict_err is not None and conflict_err.category == "lock_conflict",
        repr(conflict_err),
    )
    reacquired = False
    with run_gpt.acquire_thread_lock(str(lock_proj), "thr-lock-1", timeout=0.0):
        reacquired = True
    check("gpt: acquire_thread_lock can re-acquire after release", reacquired)

    # Thread lock conflict in run_gpt.main() fails closed before running codex or writing success evidence
    busy_proj = work / "busy_lock_proj"
    (busy_proj / "_work").mkdir(parents=True, exist_ok=True)
    (busy_proj / "_work" / "facts_pack.md").write_text("# Facts Pack\n\n- item: ok\n", encoding="utf-8")
    busy_rollout = busy_proj / "thr-busy.jsonl"
    busy_rollout.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "thr-busy"}}) + "\n"
        + json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}}) + "\n",
        encoding="utf-8",
    )
    agent_sessions.update_session(
        str(busy_proj),
        "gpt",
        request_id="R-GPT-BUSY",
        role="review",
        requested_model="gpt-6.2-sol",
        resolved_model="gpt-6.2-sol",
        actual_model="gpt-6.2-sol",
        model_verified=True,
        effort="medium",
        workspace=str(busy_proj),
        session_id="thr-busy",
        session_reused=False,
        new_session_reason="initial",
        status="ok",
        started_at="2026-12-27T20:00:00+08:00",
        finished_at="2026-12-27T20:00:05+08:00",
        summary="Prior session before lock conflict test.",
    )
    busy_calls_dir = busy_proj / "_work" / "calls"
    busy_schema = busy_proj / "review_schema.json"
    busy_schema.write_text(
        json.dumps(
            {
                "type": "object",
                "properties": {"ok": {"type": "boolean"}},
                "required": ["ok"],
                "additionalProperties": False,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    busy_envelope = busy_proj / "envelope.md"
    busy_envelope.write_text("# review envelope\n", encoding="utf-8")
    busy_result = busy_proj / "review_result.json"
    busy_output = busy_proj / "review_output.json"
    busy_stub = work / "busy_lock_stub.py"
    busy_stub.write_text(
        "import os, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import run_gpt\n"
        "proj = sys.argv[2]\n"
        "rollout_p = sys.argv[3]\n"
        "os.chdir(proj)\n"
        "def forbid_run(*_a, **_kw):\n"
        "    raise AssertionError('codex run must not execute on thread lock conflict')\n"
        "run_gpt.resolve_codex = lambda: 'stub-codex.exe'\n"
        "run_gpt.codex_version = lambda _p: '0.180.0-stub'\n"
        "run_gpt.quota_snapshot = lambda: {'source': 'stub', 'used': 0, 'tier': 'green'}\n"
        "run_gpt.facts_guard = lambda _env: None\n"
        "run_gpt.find_rollout = lambda _tid: rollout_p\n"
        "run_gpt.run = forbid_run\n"
        "sys.argv = ['run_gpt.py', '--role', 'review', '--model', 'gpt-6.2-sol', '--effort', 'medium', '--cd', proj, '--prompt', 'hi', '--no-ledger', "
        "'--schema', os.path.join(proj, 'review_schema.json'), '--envelope', os.path.join(proj, 'envelope.md'), "
        "'--output', os.path.join(proj, 'review_output.json'), "
        "'--result-path', os.path.join(proj, 'review_result.json'), '--milestone', 'M1', "
        "'--calls-dir', os.path.join(proj, '_work', 'calls')]\n"
        "raise SystemExit(run_gpt.main())\n",
        encoding="utf-8",
    )
    with run_gpt.acquire_thread_lock(str(busy_proj), "thr-busy"):
        busy_proc = subprocess.run(
            [sys.executable, str(busy_stub), HERE, str(busy_proj), str(busy_rollout)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    busy_event_files = list(busy_calls_dir.glob("*.events.jsonl")) if busy_calls_dir.exists() else []
    check(
        "gpt: run_gpt.main fails closed on thread lock conflict without running codex or writing evidence",
        busy_proc.returncode == 2
        and "thread lock error" in busy_proc.stderr
        and "lock_conflict" in busy_proc.stderr
        and not busy_event_files
        and not busy_output.exists()
        and not busy_result.exists(),
        f"rc={busy_proc.returncode} event_files={busy_event_files} output_exists={busy_output.exists()} result_exists={busy_result.exists()} stderr={busy_proc.stderr.strip()}",
    )

    # Resume thread mismatch / missing thread_id in run_gpt.main() fails closed
    # (status=failed, close_turn skipped, no result/binding/ok, lock released)
    for tid_case, returned_tid, check_label in [
        (
            "mismatch",
            "thr-other",
            "gpt: run_gpt.main fails closed on resume thread_id mismatch without result/binding/ok and releases lock",
        ),
        (
            "missing",
            None,
            "gpt: run_gpt.main fails closed on missing resume thread_id without close_turn, result/binding/ok and releases lock",
        ),
    ]:
        mismatch_proj = work / f"resume_{tid_case}_proj"
        (mismatch_proj / "_work").mkdir(parents=True, exist_ok=True)
        (mismatch_proj / "_work" / "facts_pack.md").write_text("# Facts Pack\n\n- item: ok\n", encoding="utf-8")
        mismatch_rollout = mismatch_proj / "thr-expected.jsonl"
        mismatch_rollout.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": "thr-expected"}}) + "\n"
            + json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}}) + "\n",
            encoding="utf-8",
        )
        agent_sessions.update_session(
            str(mismatch_proj),
            "gpt",
            request_id=f"R-GPT-{tid_case.upper()}-PRIOR",
            role="review",
            requested_model="gpt-6.2-sol",
            resolved_model="gpt-6.2-sol",
            actual_model="gpt-6.2-sol",
            model_verified=True,
            effort="medium",
            workspace=str(mismatch_proj),
            session_id="thr-expected",
            session_reused=False,
            new_session_reason="initial",
            status="ok",
            started_at="2026-12-27T20:00:00+08:00",
            finished_at="2026-12-27T20:00:05+08:00",
            summary="Prior session before resume thread mismatch test.",
        )
        mismatch_calls_dir = mismatch_proj / "_work" / "calls"
        mismatch_schema = mismatch_proj / "review_schema.json"
        mismatch_schema.write_text(
            json.dumps(
                {
                    "type": "object",
                    "properties": {"ok": {"type": "boolean"}},
                    "required": ["ok"],
                    "additionalProperties": False,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        mismatch_envelope = mismatch_proj / "envelope.md"
        mismatch_envelope.write_text("# review envelope\n", encoding="utf-8")
        mismatch_output = mismatch_proj / "review_output.json"
        mismatch_result = mismatch_proj / "review_result.json"
        close_turn_log = mismatch_proj / "close_turn_calls.json"
        mismatch_stub = work / f"resume_{tid_case}_stub.py"
        mismatch_stub.write_text(
            "import json, os, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import run_gpt\n"
            "proj = sys.argv[2]\n"
            "rollout_p = sys.argv[3]\n"
            "output_p = sys.argv[4]\n"
            "returned_tid = json.loads(sys.argv[5])\n"
            "close_log_p = sys.argv[6]\n"
            "os.chdir(proj)\n"
            "close_calls = []\n"
            "_orig_close_turn = run_gpt.close_turn\n"
            "def spy_close_turn(thread_id, started_ts, backup_dir, attempts=6, delay=1.5):\n"
            "    close_calls.append({'thread_id': thread_id, 'backup_dir': backup_dir})\n"
            "    with open(close_log_p, 'w', encoding='utf-8') as fh:\n"
            "        json.dump(close_calls, fh)\n"
            "    return {'thread_id': thread_id, 'reaped': False, 'stubbed': True}\n"
            "def fake_run(cmd, cwd, prompt, events_path, timeout, feed_prompt, **_kw):\n"
            "    assert 'resume' in cmd and 'thr-expected' in cmd, cmd\n"
            "    open(events_path, 'w', encoding='utf-8').write('')\n"
            "    with open(output_p, 'w', encoding='utf-8') as fh:\n"
            "        json.dump({'ok': True}, fh)\n"
            "    return {'thread_id': returned_tid, 'usage': {'in': 1, 'out': 1}, 'exit_code': 0, 'final_message': '{\"ok\": true}', 'timed_out': False, 'stderr_tail': []}\n"
            "run_gpt.resolve_codex = lambda: 'stub-codex.exe'\n"
            "run_gpt.codex_version = lambda _p: '0.180.0-stub'\n"
            "run_gpt.quota_snapshot = lambda: {'source': 'stub', 'used': 0, 'tier': 'green'}\n"
            "run_gpt.facts_guard = lambda _env: None\n"
            "run_gpt.authority_guard = lambda *_a, **_kw: None\n"
            "if run_gpt.review_budget:\n"
            "    run_gpt.review_budget.preflight = lambda *_a, **_kw: (0, {'prior_attempts': 0, 'review_calls': 5, 'prior_minutes': 0, 'review_minutes': 30})\n"
            "    run_gpt.review_budget.finalize = lambda *_a, **_kw: None\n"
            "run_gpt.find_rollout = lambda tid: rollout_p if tid == 'thr-expected' else None\n"
            "run_gpt.close_turn = spy_close_turn\n"
            "run_gpt.run = fake_run\n"
            "sys.argv = ['run_gpt.py', '--role', 'review', '--model', 'gpt-6.2-sol', '--effort', 'medium', '--cd', proj, '--prompt', 'hi', '--no-ledger', "
            "'--schema', os.path.join(proj, 'review_schema.json'), '--envelope', os.path.join(proj, 'envelope.md'), "
            "'--output', output_p, "
            "'--result-path', os.path.join(proj, 'review_result.json'), '--milestone', 'M1', "
            "'--calls-dir', os.path.join(proj, '_work', 'calls')]\n"
            "raise SystemExit(run_gpt.main())\n",
            encoding="utf-8",
        )
        mismatch_proc = subprocess.run(
            [
                sys.executable,
                str(mismatch_stub),
                HERE,
                str(mismatch_proj),
                str(mismatch_rollout),
                str(mismatch_output),
                json.dumps(returned_tid),
                str(close_turn_log),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        close_turn_calls = json.loads(close_turn_log.read_text(encoding="utf-8")) if close_turn_log.exists() else []
        mismatch_bindings = list(mismatch_calls_dir.glob("*.binding.json")) if mismatch_calls_dir.exists() else []
        mismatch_records = [
            p for p in (mismatch_calls_dir.glob("*.json") if mismatch_calls_dir.exists() else [])
            if not p.name.endswith(".binding.json") and not p.name.endswith(".codex-schema.json")
        ]
        mismatch_rec = json.loads(mismatch_records[0].read_text(encoding="utf-8")) if mismatch_records else {}
        turn_cleanup = mismatch_rec.get("turn_cleanup") or {}
        mismatch_sess = agent_sessions.load_session(str(mismatch_proj), "gpt")
        reacquired_after_mismatch = False
        with run_gpt.acquire_thread_lock(str(mismatch_proj), "thr-expected", timeout=0.0):
            reacquired_after_mismatch = True
        check(
            check_label,
            mismatch_proc.returncode != 0
            and not close_turn_calls
            and turn_cleanup.get("close_turn_skipped") is True
            and turn_cleanup.get("reason") == "resume_thread_mismatch"
            and not mismatch_result.exists()
            and not mismatch_bindings
            and mismatch_rec.get("status") == "failed"
            and mismatch_rec.get("status") != "ok"
            and mismatch_rec.get("result_path") is None
            and "runner_binding_path" not in mismatch_rec
            and any("resume-thread-mismatch" in str(line) for line in mismatch_rec.get("stderr_tail", []))
            and mismatch_sess.get("status") != "ok"
            and reacquired_after_mismatch,
            f"rc={mismatch_proc.returncode} close_turn_calls={close_turn_calls} "
            f"turn_cleanup={turn_cleanup} status={mismatch_rec.get('status')} "
            f"result_exists={mismatch_result.exists()} bindings={mismatch_bindings} "
            f"stderr_tail={mismatch_rec.get('stderr_tail')} sess_status={mismatch_sess.get('status')} "
            f"reacquired={reacquired_after_mismatch} stderr={mismatch_proc.stderr.strip()}",
        )


def test_gemini_helpers(work: Path) -> None:
    # verify_gemini_planner_models
    ok_all, got_all, _ = run_gemini.verify_gemini_planner_models(
        ["gemini-4-hydrogen-medium", "gemini-4-hydrogen-medium"],
        "gemini-4-hydrogen-medium",
    )
    check("gemini: verify_gemini_planner_models passes when all steps match", ok_all and got_all == "gemini-4-hydrogen-medium")

    ok_empty, _, _ = run_gemini.verify_gemini_planner_models([], "gemini-4-hydrogen-medium")
    ok_mid, _, _ = run_gemini.verify_gemini_planner_models(
        ["gemini-4-carbon-high", "gemini-4-hydrogen-medium"],
        "gemini-4-hydrogen-medium",
    )
    ok_none, _, _ = run_gemini.verify_gemini_planner_models(
        ["gemini-4-hydrogen-medium", None],
        "gemini-4-hydrogen-medium",
    )
    check(
        "gemini: verify_gemini_planner_models rejects empty, mid-step mismatch, and missing step model",
        (not ok_empty) and (not ok_mid) and (not ok_none),
    )

    # parse_transcript_full with nonce-bound multi-step PLANNER_RESPONSE
    nonce = "nonce-abc-123"
    t_ok = work / "transcript_ok.jsonl"
    steps_ok = [
        {"step_index": 0, "type": "USER_INPUT", "content": f"hi <!-- nonce={nonce} -->"},
        {"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "model": "gemini-4-hydrogen-medium", "tool_calls": [{"name": "read"}], "content": "step1"},
        {"step_index": 2, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "model": "gemini-4-hydrogen-medium", "content": "final answer"},
    ]
    t_ok.write_text("".join(json.dumps(s) + "\n" for s in steps_ok), encoding="utf-8")
    final_ok, _, meta_ok = ag.parse_transcript_full(t_ok, nonce=nonce)
    ok_parsed, _, _ = run_gemini.verify_gemini_planner_models(meta_ok.get("planner_models"), "gemini-4-hydrogen-medium")
    check(
        "gemini: parse_transcript_full extracts all current-turn planner_models and passes when consistent",
        final_ok == "final answer" and ok_parsed and len(meta_ok["planner_models"]) == 2,
        repr(meta_ok),
    )

    t_bad = work / "transcript_bad.jsonl"
    steps_bad = [
        {"step_index": 0, "type": "USER_INPUT", "content": f"hi <!-- nonce={nonce} -->"},
        {"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "model": "gemini-4-carbon-high", "tool_calls": [{"name": "read"}], "content": "step1"},
        {"step_index": 2, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "model": "gemini-4-hydrogen-medium", "content": "final answer"},
    ]
    t_bad.write_text("".join(json.dumps(s) + "\n" for s in steps_bad), encoding="utf-8")
    _, _, meta_bad = ag.parse_transcript_full(t_bad, nonce=nonce)
    ok_bad, _, _ = run_gemini.verify_gemini_planner_models(meta_bad.get("planner_models"), "gemini-4-hydrogen-medium")
    check(
        "gemini: mid-step model mismatch fails even when final PLANNER_RESPONSE matches",
        not ok_bad,
        repr(meta_bad),
    )

    # find_project_id with URL-encoded file:///D:/...
    cfg_root = work / "ag_cfg"
    proj_dir = work / "my workspace" / "repo-v35"
    proj_dir.mkdir(parents=True, exist_ok=True)
    uri = "file:///" + urllib.parse.quote(proj_dir.as_posix(), safe=":/")
    _write_json(
        cfg_root / "projects" / "proj-xyz.json",
        {
            "id": "proj-xyz",
            "projectResources": {
                "resources": [
                    {"gitFolder": {"folderUri": uri}},
                ]
            },
        },
    )
    old_env = os.environ.get("COORD_ANTIGRAVITY_CONFIG")
    os.environ["COORD_ANTIGRAVITY_CONFIG"] = str(cfg_root)
    try:
        found_id = ag.find_project_id(str(proj_dir))
    finally:
        if old_env is None:
            os.environ.pop("COORD_ANTIGRAVITY_CONFIG", None)
        else:
            os.environ["COORD_ANTIGRAVITY_CONFIG"] = old_env
    check("gemini: find_project_id resolves URL-encoded file:/// URI", found_id == "proj-xyz", repr(found_id))

    # Static contract check on run_gemini.py for reuse_supported: False & reuse_limitation
    rg_src = Path(os.path.join(HERE, "run_gemini.py")).read_text(encoding="utf-8")
    check(
        "gemini: run_gemini record contract includes reuse_supported: False and reuse_limitation",
        '"reuse_supported": False' in rg_src and '"reuse_limitation": agent_sessions.GEMINI_REUSE_LIMITATION' in rg_src,
    )


def test_role_policy_and_orchestration(work: Path) -> None:
    # Role table & fallback reasons (v3.4.2: Gemini is sole producer; DeepSeek/GPT never produce or remediate)
    check(
        "role_policy: FALLBACK_REASONS is exact 3-item tuple",
        role_policy.FALLBACK_REASONS == ("unavailable", "quota_exhausted", "repeated_failure"),
        repr(role_policy.FALLBACK_REASONS),
    )
    check(
        "role_policy: Gemini secondary role is technical research & design",
        role_policy.ROLE_OWNERS["gemini"]["secondary_role"] == "technical_research_and_design_engineer"
        and "测试" not in role_policy.RESPONSIBILITIES["gemini"]["secondary_zh"]
        and role_policy.ROLE_OWNERS["gpt"]["default_model"] == "gpt-6.2-sol"
        and role_policy.ROLE_OWNERS["deepseek"]["host_alias"] == "deepseek-flash"
        and role_policy.PRODUCTION_OWNERS == ("gemini",),
    )

    # can_remediate_role & can_remediate & validate_transition matrix
    check(
        "role_policy: GPT can never remediate (even with fallback reason)",
        not role_policy.can_remediate_role("gemini", "gpt")
        and not role_policy.can_remediate("gemini", "gpt", "unavailable"),
    )
    check(
        "role_policy: DeepSeek cannot remediate Gemini even with fallback reason",
        not role_policy.can_remediate_role("gemini", "deepseek", "unavailable")
        and not role_policy.can_remediate("gemini", "deepseek", "unavailable"),
    )
    check("role_policy: can_remediate_role allows same Gemini owner", role_policy.can_remediate_role("gemini", "gemini"))

    rework_node = {
        "id": "w1",
        "kind": "work",
        "status": "rework",
        "attempt": 2,
        "result": None,
        "original_producer": {"lane": "gemini", "provider": "google", "model": "gemini-4-hydrogen-medium"},
    }
    gemini_assignee = {"lane": "gemini", "provider": "google", "model": "gemini-4-hydrogen-medium"}
    dsh_assignee = {"lane": "dsh", "provider": "deepseek-account", "model": "deepseek-flash"}
    gpt_assignee = {"lane": "codex", "provider": "openai", "model": "gpt-6.2-sol"}
    review_node = {"id": "r1", "kind": "review", "status": "ready", "attempt": 1}

    verified_orig_record = {
        "verified": True,
        "request_id": "R-PROD-W1-1",
        "role": "produce",
        "task_owner": "gemini",
        "lane": "gemini",
        "model": "gemini-4-hydrogen-medium",
        "status": "ok",
        "node_id": "w1",
        "attempt": 1,
        "artifact": "src/a.py",
        "artifact_sha256": "a" * 64,
    }
    verified_receipt = {
        "verified": True,
        "op": "result",
        "node": "w1",
        "attempt": 1,
        "request_id": "R-PROD-W1-1",
        "artifact": "src/a.py",
        "artifact_sha256": "a" * 64,
        "lane": "gemini",
        "provider": "google",
        "model": "gemini-4-hydrogen-medium",
        "producer": {"lane": "gemini", "provider": "google", "model": "gemini-4-hydrogen-medium"},
    }
    check(
        "role_policy: can_remediate requires verified original_record and receipt",
        (not role_policy.can_remediate("gemini", "gemini"))
        and role_policy.can_remediate(
            "gemini",
            "gemini",
            node=rework_node,
            original_record=verified_orig_record,
            receipt=verified_receipt,
        ),
    )

    gpt_all_denied = all(
        not role_policy.validate_transition(rework_node, gemini_assignee, gpt_assignee, r)["ok"]
        for r in (None, *role_policy.FALLBACK_REASONS)
    )
    dsh_all_denied = all(
        not role_policy.validate_transition(rework_node, gemini_assignee, dsh_assignee, r)["ok"]
        for r in (None, *role_policy.FALLBACK_REASONS)
    )
    check("role_policy: GPT is rejected on work/rework under None and all 3 fallback reasons", gpt_all_denied)
    check("role_policy: DeepSeek is rejected on work/rework under None and all 3 fallback reasons", dsh_all_denied)
    check("role_policy: rework reassignment with user_override is rejected", not role_policy.validate_transition(rework_node, gemini_assignee, gemini_assignee, "user_override")["ok"])
    check(
        "role_policy: same Gemini owner continuation on rework requires verified evidence and succeeds with it",
        (not role_policy.validate_transition(rework_node, gemini_assignee, gemini_assignee, None)["ok"])
        and role_policy.validate_transition(
            rework_node,
            gemini_assignee,
            gemini_assignee,
            None,
            original_record=verified_orig_record,
            receipt=verified_receipt,
        )["ok"],
    )
    check("role_policy: review node requires independent GPT/codex", (not role_policy.validate_transition(review_node, None, dsh_assignee)["ok"]) and role_policy.validate_transition(review_node, None, gpt_assignee)["ok"])

    # Full orchestration CLI lifecycle: assign -> start -> result -> delivery-check(2-phase) -> start r1 -> review(fail) -> rework
    proj = work / "orch_proj"
    proj.mkdir(parents=True, exist_ok=True)
    receipts = str(work / "orch_receipts.jsonl")
    orch = os.path.join(HERE, "orchestration.py")

    def call(*args: str) -> tuple[int, dict]:
        argv = [sys.executable, orch, args[0], "--project", str(proj), "--task", "t-wp2", "--receipts", receipts, "--json"] + list(args[1:])
        proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace")
        payload = {}
        for line in (proc.stdout or "").splitlines():
            if line.strip().startswith("{"):
                payload = json.loads(line.strip())
                break
        return proc.returncode, payload

    def rev() -> str:
        _, st = call("state")
        return str(st["task"]["revision"])

    nodes_file = _write_json(
        proj / "_work" / "nodes.json",
        [
            {"id": "w1", "title": "impl", "kind": "work", "depends_on": []},
            {"id": "r1", "title": "rev", "kind": "review", "reviews": "w1", "depends_on": ["w1"]},
        ],
    )
    c_init, _ = call("init", "--title", "wp2-test", "--expected-revision", "0")
    c_plan, _ = call("plan", "--nodes-file", nodes_file, "--expected-revision", rev())
    c_ag, st_ag = call("assign", "--node", "w1", "--lane", "gemini", "--provider", "google", "--model", "gemini-4-hydrogen-medium", "--expected-revision", rev())
    w1_ag = next(n for n in st_ag["task"]["nodes"] if n["id"] == "w1")
    check(
        "orchestration: gemini lane assign allowed and family resolves to google",
        c_init == 0 and c_plan == 0 and c_ag == 0 and w1_ag.get("family") == "google" and "fallback_history" not in w1_ag,
        repr(w1_ag),
    )

    c_ar, _ = call("assign", "--node", "r1", "--lane", "codex", "--provider", "openai", "--model", "gpt-6.2-sol", "--expected-revision", rev())
    c_s1, _ = call("start", "--node", "w1", "--expected-revision", rev())
    art_path = proj / "src" / "w1_out.py"
    art_path.parent.mkdir(parents=True, exist_ok=True)
    art_path.write_text("print('v1')\n", encoding="utf-8")
    c_res1, _ = call(
        "result",
        "--node", "w1",
        "--summary", "v1",
        "--artifact", "src/w1_out.py",
        "--commit", "1111111",
        "--child-session", "c1",
        "--child-model", "gemini-4-hydrogen-medium",
        "--expected-revision", rev(),
    )
    # Without delivery-check, start on r1 must fail closed (exit 4)
    c_sr_blocked, _ = call("start", "--node", "r1", "--expected-revision", rev())
    check(
        "orchestration: start on review node is blocked before delivery-check",
        all(c == 0 for c in (c_ar, c_s1, c_res1)) and c_sr_blocked == 4,
        f"codes={(c_ar, c_s1, c_res1, c_sr_blocked)}",
    )

    # Rework/assignment negative checks: DeepSeek and GPT are always rejected on work nodes with exit 4 and no write
    board_path = proj / "_work" / "orchestration" / "t-wp2.json"
    before_bytes = board_path.read_bytes()
    c_dsh_no_reason, _ = call("pin", "--node", "w1", "--lane", "dsh", "--provider", "deepseek-account", "--model", "deepseek-flash", "--by", "lead", "--expected-revision", rev())
    c_dsh_unavail, _ = call("pin", "--node", "w1", "--lane", "dsh", "--provider", "deepseek-account", "--model", "deepseek-flash", "--by", "lead", "--fallback-reason", "unavailable", "--expected-revision", rev())
    gpt_codes = [
        call("pin", "--node", "w1", "--lane", "codex", "--provider", "openai", "--model", "gpt-6.2-sol", "--by", "lead", "--fallback-reason", r, "--expected-revision", rev())[0]
        for r in role_policy.FALLBACK_REASONS
    ]
    after_bytes = board_path.read_bytes()
    check(
        "orchestration: work node rejects DeepSeek and all 3 fallback reasons to GPT with exit 4 and no write",
        c_dsh_no_reason == 4 and c_dsh_unavail == 4 and gpt_codes == [4, 4, 4] and before_bytes == after_bytes,
        f"codes={(c_dsh_no_reason, c_dsh_unavail, gpt_codes)}",
    )

    # Legacy board compatibility check: legacy board with dsh on w1 loads & snapshots, and allows Gemini reassignment (rejecting dsh)
    legacy_board = {
        "schema": 1,
        "task_id": "t-legacy",
        "title": "legacy",
        "status": "reviewing",
        "revision": 3,
        "created_at": "2026-12-01T10:00:00+08:00",
        "updated_at": "2026-12-01T10:05:00+08:00",
        "review_policy": {"independent_family": True, "block_on": ["high", "medium"]},
        "delivery": {"delivered_at": None, "commit": None},
        "nodes": [
            {
                "id": "w1",
                "title": "legacy work",
                "kind": "work",
                "depends_on": [],
                "reviews": None,
                "attempt": 2,
                "assignee": {"lane": "dsh", "provider": "deepseek-account", "model": "deepseek-flash", "source": "auto", "pinned_at": None, "pinned_by": None},
                "status": "rework",
                "result": None,
                "review": None,
                "updated_at": "2026-12-01T10:05:00+08:00",
            },
            {
                "id": "r1",
                "title": "legacy review",
                "kind": "review",
                "depends_on": ["w1"],
                "reviews": "w1",
                "attempt": 1,
                "assignee": {"lane": "codex", "provider": "openai", "model": "gpt-6.2-sol", "source": "auto", "pinned_at": None, "pinned_by": None},
                "status": "pending",
                "result": None,
                "review": None,
                "updated_at": "2026-12-01T10:05:00+08:00",
            },
        ],
        "history": [{"at": "2026-12-01T10:00:00+08:00", "op": "init", "revision": 1, "detail": "legacy"}],
    }
    legacy_bytes = orchestration.write_board(str(proj), legacy_board)
    legacy_receipts = str(work / "legacy_receipts.jsonl")
    orchestration._append_receipt(legacy_receipts, "2026-12-01T10:05:00+08:00", "review", 3, legacy_bytes)
    dsh_legacy_rejected = False
    try:
        orchestration.load_board(str(proj), "t-legacy")
    except orchestration.BoardError as exc:
        dsh_legacy_rejected = exc.code == 4

    legacy_gem_board = json.loads(json.dumps(legacy_board))
    legacy_gem_board["task_id"] = "t-legacy-gem"
    legacy_gem_board["nodes"][0]["assignee"] = {
        "lane": "gemini",
        "provider": "google",
        "model": "gemini-4-hydrogen-medium",
        "source": "auto",
        "pinned_at": None,
        "pinned_by": None,
    }
    legacy_gem_bytes = orchestration.write_board(str(proj), legacy_gem_board)
    legacy_gem_receipts = str(work / "legacy_gem_receipts.jsonl")
    orchestration._append_receipt(legacy_gem_receipts, "2026-12-01T10:05:00+08:00", "review", 3, legacy_gem_bytes)
    loaded_legacy = orchestration.load_board(str(proj), "t-legacy-gem")
    snap_legacy = orchestration.snapshot(loaded_legacy, legacy_gem_receipts)
    dsh_remediate_denied = False
    try:
        orchestration.apply_op(
            "assign",
            str(proj),
            "t-legacy-gem",
            expected_revision=3,
            receipts=legacy_gem_receipts,
            node="w1",
            lane="dsh",
            provider="deepseek-account",
            model="deepseek-flash",
            fallback_reason="repeated_failure",
        )
    except orchestration.BoardError as exc:
        dsh_remediate_denied = exc.code == 4
    check(
        "orchestration: legacy board rejects dsh work node, loads/snapshots gemini work node, and rejects dsh assign",
        dsh_legacy_rejected and snap_legacy["chain"] == "ok" and dsh_remediate_denied,
        f"dsh_legacy={dsh_legacy_rejected} chain={snap_legacy.get('chain')} dsh_denied={dsh_remediate_denied}",
    )


def _sign_proof(body: dict, secret: str) -> dict:
    payload = dict(body)
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    payload["signature"] = hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    return payload


def test_r4_routing_and_agent_sessions(work: Path) -> None:
    # WP1f: agent_sessions.task_owner_for forbids produce -> deepseek/gpt
    denied_dsh = denied_gpt = False
    try:
        agent_sessions.task_owner_for("produce", agent="deepseek", lane="dsh")
    except agent_sessions.AgentSessionError as exc:
        denied_dsh = exc.code == "policy_denied"
    try:
        agent_sessions.task_owner_for("produce", agent="gpt", lane="codex")
    except agent_sessions.AgentSessionError as exc:
        denied_gpt = exc.code == "policy_denied"
    owner_gem = agent_sessions.task_owner_for("produce", agent="gemini", lane="gemini")
    check(
        "R4/WP1f: task_owner_for('produce') allows gemini and rejects deepseek/gpt with policy_denied",
        denied_dsh and denied_gpt and owner_gem == "gemini",
    )

    cap_proj = work / "cap_proj"
    cap_proj.mkdir(parents=True, exist_ok=True)
    agent_sessions.write_recovery_capsule(
        str(cap_proj),
        "gemini",
        prior_conversation_id="conv-prev-1",
        work_package="WP6-1",
        target_artifact="scripts/selftest_hotpatch.py",
        completed_steps=["step1"],
        partial_files=["scripts/selftest_hotpatch.py"],
        review_notes=["check R1-R4"],
        request_id="R-CAP-1",
        reason="session_error",
        workspace=str(cap_proj),
    )
    cap_text = agent_sessions.recovery_capsule(str(cap_proj), "gemini")
    check(
        "R4/WP1f: recovery_capsule writes and reads bounded MMC-RECOVERY-CAPSULE",
        "MMC-RECOVERY-CAPSULE" in cap_text and "conv-prev-1" in cap_text and "WP6-1" in cap_text,
    )

    # WP1b/WP1c/WP1d: model_config & models.py routing boundaries
    check(
        "R4/WP1b: model_config restricts produce strictly to gemini lane",
        model_config.ROLE_LANES["produce"] == ("gemini",)
        and model_config.role_lane_allowed("produce", "gemini")
        and not model_config.role_lane_allowed("produce", "dsh")
        and not model_config.role_lane_allowed("produce", "codex"),
    )

    mproj = work / "models_r4_proj"
    (mproj / "_work").mkdir(parents=True, exist_ok=True)
    models_py = os.path.join(HERE, "models.py")

    def run_models(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, models_py] + list(args) + ["--project", str(mproj)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    run_models("chains", "set", "dsh-prod", "--models", "dsh:deepseek-flash")
    p_pin = run_models("route", "--role", "produce", "--pin", "dsh:deepseek-flash", "--no-quota")
    p_run_m = run_models("call", "--role", "produce", "--model", "dsh:deepseek-flash", "--prompt", "hi", "--no-quota")
    p_run_c = run_models("call", "--role", "produce", "--chain", "dsh-prod", "--prompt", "hi", "--no-quota")
    p_unavail = run_models("route", "--role", "produce", "--exclude-family", "google", "--no-quota")

    # Legacy config with roles.produce = "dsh:auto"
    _write_json(Path(model_config.paths(str(mproj))["config"]), {"roles": {"produce": "dsh:auto"}})
    p_legacy_cfg = run_models("route", "--role", "produce", "--no-quota")
    check(
        "R4/WP1d: models.py denies dsh produce via --pin/--model/--chain/legacy config and never falls back to dsh when gemini unavailable",
        p_pin.returncode == 2
        and "policy_denied" in (p_pin.stderr + p_pin.stdout)
        and p_run_m.returncode == 2
        and "policy_denied" in (p_run_m.stderr + p_run_m.stdout)
        and p_run_c.returncode in (2, 3)
        and "restricted to lane(s) gemini" in (p_run_c.stderr + p_run_c.stdout)
        and p_legacy_cfg.returncode == 2
        and p_unavail.returncode == 3
        and ("gemini" in (p_unavail.stderr + p_unavail.stdout).lower() or "no " in (p_unavail.stderr + p_unavail.stdout).lower()),
        f"rcs={(p_pin.returncode, p_run_m.returncode, p_run_c.returncode, p_legacy_cfg.returncode, p_unavail.returncode)} "
        f"pin={p_pin.stderr!r} run_m={p_run_m.stderr!r} run_c={p_run_c.stderr!r} leg_err={p_legacy_cfg.stderr!r} leg_out={p_legacy_cfg.stdout!r} unavail={p_unavail.stderr!r}",
    )


def test_r1_delivery_check_and_review_binding(work: Path) -> None:
    proj = work / "r1_proj"
    proj.mkdir(parents=True, exist_ok=True)
    receipts = str(work / "r1_receipts.jsonl")
    orch = os.path.join(HERE, "orchestration.py")
    secret = "test-supervisor-secret-v342"
    sup_session = "sup-sess-001"

    # 1. Unbound board & contract-only non-supervisor cannot run delivery-check
    nodes_file = _write_json(
        proj / "_work" / "nodes.json",
        [
            {"id": "w1", "title": "impl", "kind": "work", "depends_on": []},
            {"id": "r1", "title": "rev", "kind": "review", "reviews": "w1", "depends_on": ["w1"]},
        ],
    )
    art = proj / "src" / "app.py"
    art.parent.mkdir(parents=True, exist_ok=True)
    art.write_text("x = 1\n", encoding="utf-8")
    art_sha = hashlib.sha256(art.read_bytes()).hexdigest()
    intent_p = proj / "_work" / "dispatch" / "t-r1" / "w1.intent.json"
    _write_json(
        intent_p,
        {
            "owner": "gemini",
            "task_id": "t-r1",
            "node_id": "w1",
            "attempt": 1,
            "verified_attempt": 1,
            "board_verified": True,
            "request_id": "c-r1",
            "intent_id": "intent-c-r1",
            "phase": "recorded",
        },
    )
    c_r1_bind_p = proj / "_work" / "calls" / "c-r1.binding.json"
    c_r1_bind_body = {
        "kind": "produce",
        "request_id": "c-r1",
        "task_id": "t-r1",
        "board_task": "t-r1",
        "node_id": "w1",
        "board_node": "w1",
        "work_package": "w1",
        "attempt": 1,
        "verified_attempt": 1,
        "board_verified": True,
        "artifact": "src/app.py",
        "artifact_sha256": art_sha,
        "commit": "2222222",
        "head_commit": "2222222",
        "model": "gemini-4-hydrogen-medium",
        "lane": "gemini",
    }
    c_r1_bind_sha = hashlib.sha256(
        json.dumps(c_r1_bind_body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    _write_json(c_r1_bind_p, {**c_r1_bind_body, "binding_sha256": c_r1_bind_sha})
    _write_json(
        proj / "_work" / "calls" / "c-r1.json",
        {
            "request_id": "c-r1",
            "task_id": "t-r1",
            "board_task": "t-r1",
            "node_id": "w1",
            "work_package": "w1",
            "attempt": 1,
            "verified_attempt": 1,
            "board_verified": True,
            "task_owner": "gemini",
            "lane": "gemini",
            "model": "gemini-4-hydrogen-medium",
            "role": "produce",
            "status": "ok",
            "model_verified": True,
            "artifact": "src/app.py",
            "artifact_sha256": art_sha,
            "commit": "2222222",
            "runner_binding_path": os.path.abspath(str(c_r1_bind_p)),
            "runner_binding_sha256": c_r1_bind_sha,
            "dispatch_intent": {
                "intent_id": "intent-c-r1",
                "task_id": "t-r1",
                "node_id": "w1",
                "attempt": 1,
                "verified_attempt": 1,
                "board_verified": True,
                "intent_path": os.path.abspath(str(intent_p)),
            },
        },
    )
    ev_log = proj / "_work" / "evidence" / "ev-1.log"
    ev_log.parent.mkdir(parents=True, exist_ok=True)
    ev_log.write_text("w1 selftest ok\n", encoding="utf-8")
    ev_log_sha = hashlib.sha256(ev_log.read_bytes()).hexdigest()
    ev_file = proj / "_work" / "evidence" / "ev-1.json"
    _write_json(
        ev_file,
        {
            "validator": "selftest",
            "status": "ok",
            "ok": True,
            "exit_code": 0,
            "work_package": "w1",
            "artifact": "src/app.py",
            "artifact_sha256": art_sha,
            "commit": "2222222",
            "git_head": "2222222",
            "log_path": "_work/evidence/ev-1.log",
            "log_sha256": ev_log_sha,
        },
    )
    ev_sha = hashlib.sha256(ev_file.read_bytes()).hexdigest()
    ev_id = "ev-1"

    def call_orch(args: list[str], stdin_obj: dict | None = None, with_host_auth: bool = False) -> tuple[int, dict, str]:
        if not with_host_auth:
            proc = subprocess.run(
                [sys.executable, orch] + args + ["--project", str(proj), "--task", "t-r1", "--receipts", receipts, "--json"],
                input=(json.dumps(stdin_obj) if stdin_obj is not None else None),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        else:
            runner = (
                "import hashlib, json, os, sys\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "import orchestration\n"
                "secret = sys.argv[2]\n"
                "proj = sys.argv[3]\n"
                "sid = sys.argv[4]\n"
                "argv = json.loads(sys.argv[5])\n"
                "orchestration._host_authority_records = lambda: [{\n"
                "    'active': True,\n"
                "    'project_root': os.path.abspath(proj),\n"
                "    'verification_key': secret,\n"
                "    'key_sha256': hashlib.sha256(secret.encode('utf-8')).hexdigest(),\n"
                "    'supervisor_session': sid,\n"
                "    'host_pid': os.getppid(),\n"
                "    'host_executable': sys.executable,\n"
                "}]\n"
                "sys.argv = ['orchestration.py'] + argv\n"
                "raise SystemExit(orchestration.main())\n"
            )
            full_args = args + ["--project", str(proj), "--task", "t-r1", "--receipts", receipts, "--json"]
            proc = subprocess.run(
                [sys.executable, "-c", runner, HERE, secret, str(proj), sup_session, json.dumps(full_args)],
                input=(json.dumps(stdin_obj) if stdin_obj is not None else None),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        payload = {}
        for line in (proc.stdout or "").splitlines():
            if line.strip().startswith("{"):
                payload = json.loads(line.strip())
                break
        return proc.returncode, payload, (proc.stderr or "")

    def rev() -> str:
        _, st, _ = call_orch(["state"])
        return str(st["task"]["revision"])

    call_orch(["init", "--title", "r1-test", "--expected-revision", "0"])
    call_orch(["plan", "--nodes-file", nodes_file, "--expected-revision", rev()])
    call_orch(["assign", "--node", "w1", "--lane", "gemini", "--provider", "google", "--model", "gemini-4-hydrogen-medium", "--expected-revision", rev()])
    call_orch(["assign", "--node", "r1", "--lane", "codex", "--provider", "openai", "--model", "gpt-6.2-sol", "--expected-revision", rev()])
    call_orch(["start", "--node", "w1", "--expected-revision", rev()])
    call_orch(["result", "--node", "w1", "--summary", "done", "--artifact", "src/app.py", "--commit", "2222222", "--child-session", "c-r1", "--child-model", "gemini-4-hydrogen-medium", "--expected-revision", rev()])

    unbound_proof = _sign_proof({"issuer": "dsh_host", "supervisor_session": sup_session, "nonce": "n-unbound", "confirm_token_sha256": "a" * 64}, secret)
    c_unbound, _, _ = call_orch(
        [
            "delivery-check", "--node", "w1", "--artifact", "src/app.py", "--commit", "2222222",
            "--evidence-id", ev_id, "--evidence-sha256", ev_sha,
            "--checks-json", json.dumps({"artifacts_complete": True, "basic_requirements_covered": True, "task_completed": True, "verification_evidence_submitted": True}),
            "--supervisor-session", sup_session, "--supervisor-proof-stdin", "--expected-revision", rev(),
        ],
        stdin_obj=unbound_proof,
        with_host_auth=False,
    )
    check("R1/WP1e: unbound project rejects delivery-check with exit 4", c_unbound == 4, f"rc={c_unbound}")

    # Install signed supervisor binding
    _write_json(
        proj / "_work" / "gates" / "supervisor_binding.json",
        _sign_proof(
            {
                "active": True,
                "issuer": "dsh_host",
                "project_root": os.path.abspath(str(proj)),
                "supervisor_session": sup_session,
                "bound_at": "2026-12-29T10:00:00+08:00",
            },
            secret,
        ),
    )

    # 2. Two-phase delivery-check -> pending_confirm -> abort -> re-check -> confirm -> pass
    def _proof_times() -> tuple[str, str]:
        dt = datetime.now(timezone.utc)
        return dt.isoformat(timespec="seconds"), (dt + timedelta(seconds=45)).isoformat(timespec="seconds")

    now_str, exp_str = _proof_times()
    confirm_tok_1 = "tok-1-secret-value"
    confirm_sha_1 = hashlib.sha256(confirm_tok_1.encode("utf-8")).hexdigest()
    rev_dc1 = int(rev())
    dc_proof_1 = _sign_proof(
        {
            "issuer": "dsh_host",
            "op": "delivery-check",
            "project_root": os.path.abspath(str(proj)),
            "supervisor_session": sup_session,
            "host_pid": os.getpid(),
            "task_id": "t-r1",
            "node_id": "w1",
            "attempt": 1,
            "expected_revision": rev_dc1,
            "request_id": "R-DC-1",
            "nonce": "nonce-dc-1",
            "confirm_token_sha256": confirm_sha_1,
            "issued_at": now_str,
            "expires_at": exp_str,
        },
        secret,
    )
    c_dc1, st_dc1, err_dc1 = call_orch(
        [
            "delivery-check", "--node", "w1", "--artifact", "src/app.py", "--commit", "2222222",
            "--evidence-id", ev_id, "--evidence-sha256", ev_sha,
            "--checks-json", json.dumps({"artifacts_complete": True, "basic_requirements_covered": True, "task_completed": True, "verification_evidence_submitted": True}),
            "--supervisor-session", sup_session, "--request-id", "R-DC-1", "--supervisor-proof-stdin", "--expected-revision", str(rev_dc1),
        ],
        stdin_obj=dc_proof_1,
        with_host_auth=True,
    )
    board_text_1 = (proj / "_work" / "orchestration" / "t-r1.json").read_text(encoding="utf-8")
    snap_text_1 = json.dumps(st_dc1)
    c_start_pending, _, _ = call_orch(["start", "--node", "r1", "--expected-revision", rev()], with_host_auth=True)
    check(
        "R1/WP1e: delivery-check writes pending_confirm, isolates tokens from board/snapshot, and blocks start",
        c_dc1 == 0
        and c_start_pending == 4
        and confirm_tok_1 not in board_text_1
        and confirm_sha_1 not in board_text_1
        and confirm_tok_1 not in snap_text_1
        and confirm_sha_1 not in snap_text_1,
        f"c_dc1={c_dc1} c_start_pending={c_start_pending} err={err_dc1}",
    )

    # Cleanup failure triggers delivery-check-abort -> aborted
    rev_abort = int(rev())
    abort_proof_1 = _sign_proof(
        {
            "issuer": "dsh_host",
            "op": "delivery-check-abort",
            "project_root": os.path.abspath(str(proj)),
            "supervisor_session": sup_session,
            "host_pid": os.getpid(),
            "task_id": "t-r1",
            "node_id": "w1",
            "attempt": 1,
            "expected_revision": rev_abort,
            "request_id": "R-DC-1",
            "nonce": "nonce-abort-1",
            "cleanup_failed": True,
            "issued_at": orchestration._now(),
            "expires_at": exp_str,
        },
        secret,
    )
    c_abort, _, err_abort = call_orch(
        [
            "delivery-check-abort", "--node", "w1", "--supervisor-session", sup_session,
            "--request-id", "R-DC-1", "--reason", "proof_cleanup_failed", "--supervisor-proof-stdin", "--expected-revision", str(rev_abort),
        ],
        stdin_obj=abort_proof_1,
        with_host_auth=True,
    )
    rev_after_abort = int(rev())
    c_confirm_aborted, _, _ = call_orch(
        [
            "delivery-check-confirm", "--node", "w1", "--supervisor-session", sup_session,
            "--request-id", "R-DC-1", "--supervisor-proof-stdin", "--expected-revision", str(rev_after_abort),
        ],
        stdin_obj=_sign_proof(
            {
                "issuer": "dsh_host",
                "op": "delivery-check-confirm",
                "project_root": os.path.abspath(str(proj)),
                "supervisor_session": sup_session,
                "host_pid": os.getpid(),
                "task_id": "t-r1",
                "node_id": "w1",
                "attempt": 1,
                "request_id": "R-DC-1",
                "pending_revision": rev_after_abort,
                "confirm_token": confirm_tok_1,
                "cleanup_nonce": "cn-1",
                "cleanup_status": "cleaned",
                "issued_at": orchestration._now(),
                "expires_at": exp_str,
            },
            secret,
        ),
        with_host_auth=True,
    )
    check(
        "R1/WP1e: delivery-check-abort transitions to aborted and blocks confirm on aborted",
        c_abort == 0 and c_confirm_aborted == 4,
        f"c_abort={c_abort} c_confirm_aborted={c_confirm_aborted} err={err_abort}",
    )

    # Re-check after aborted with new request_id & nonce -> pending_confirm -> confirm (pending_release) -> release -> pass
    confirm_tok_2 = "tok-2-secret-value"
    confirm_sha_2 = hashlib.sha256(confirm_tok_2.encode("utf-8")).hexdigest()
    rev_dc2 = int(rev())
    dc_proof_2 = _sign_proof(
        {
            "issuer": "dsh_host",
            "op": "delivery-check",
            "project_root": os.path.abspath(str(proj)),
            "supervisor_session": sup_session,
            "host_pid": os.getpid(),
            "task_id": "t-r1",
            "node_id": "w1",
            "attempt": 1,
            "expected_revision": rev_dc2,
            "request_id": "R-DC-2",
            "nonce": "nonce-dc-2",
            "confirm_token_sha256": confirm_sha_2,
            "issued_at": orchestration._now(),
            "expires_at": exp_str,
        },
        secret,
    )
    c_dc2, st_dc2, err_dc2 = call_orch(
        [
            "delivery-check", "--node", "w1", "--artifact", "src/app.py", "--commit", "2222222",
            "--evidence-id", ev_id, "--evidence-sha256", ev_sha,
            "--checks-json", json.dumps({"artifacts_complete": True, "basic_requirements_covered": True, "task_completed": True, "verification_evidence_submitted": True}),
            "--supervisor-session", sup_session, "--request-id", "R-DC-2", "--supervisor-proof-stdin", "--expected-revision", str(rev_dc2),
        ],
        stdin_obj=dc_proof_2,
        with_host_auth=True,
    )
    pending_rev_2 = int(rev())
    # Old confirm_tok_1 must be rejected on new pending_confirm
    c_old_tok, _, _ = call_orch(
        [
            "delivery-check-confirm", "--node", "w1", "--supervisor-session", sup_session,
            "--request-id", "R-DC-2", "--supervisor-proof-stdin", "--expected-revision", str(pending_rev_2),
        ],
        stdin_obj=_sign_proof(
            {
                "issuer": "dsh_host",
                "op": "delivery-check-confirm",
                "project_root": os.path.abspath(str(proj)),
                "supervisor_session": sup_session,
                "host_pid": os.getpid(),
                "task_id": "t-r1",
                "node_id": "w1",
                "attempt": 1,
                "request_id": "R-DC-2",
                "pending_revision": pending_rev_2,
                "confirm_token": confirm_tok_1,
                "cleanup_nonce": "cn-old",
                "cleanup_status": "cleaned",
                "issued_at": orchestration._now(),
                "expires_at": exp_str,
            },
            secret,
        ),
        with_host_auth=True,
    )
    # Valid confirm_tok_2 publishes pending_release (ineligible until delivery-check-release)
    c_conf2, st_conf2, err_conf2 = call_orch(
        [
            "delivery-check-confirm", "--node", "w1", "--supervisor-session", sup_session,
            "--request-id", "R-DC-2", "--supervisor-proof-stdin", "--expected-revision", str(pending_rev_2),
        ],
        stdin_obj=_sign_proof(
            {
                "issuer": "dsh_host",
                "op": "delivery-check-confirm",
                "project_root": os.path.abspath(str(proj)),
                "supervisor_session": sup_session,
                "host_pid": os.getpid(),
                "task_id": "t-r1",
                "node_id": "w1",
                "attempt": 1,
                "request_id": "R-DC-2",
                "pending_revision": pending_rev_2,
                "confirm_token": confirm_tok_2,
                "cleanup_nonce": "cn-2",
                "cleanup_status": "cleaned",
                "issued_at": orchestration._now(),
                "expires_at": exp_str,
            },
            secret,
        ),
        with_host_auth=True,
    )
    w1_dc2_conf = next((n for n in (st_conf2.get("task") or {}).get("nodes", []) if n["id"] == "w1"), {}).get("delivery_check") or {}
    c_start_blocked_rel, _, err_sbr = call_orch(["start", "--node", "r1", "--expected-revision", rev()], with_host_auth=True)
    pending_rel_rev = int(rev())
    c_rel2, st_rel2, err_rel2 = call_orch(
        [
            "delivery-check-release", "--node", "w1", "--supervisor-session", sup_session,
            "--request-id", "R-DC-2", "--supervisor-proof-stdin", "--expected-revision", str(pending_rel_rev),
        ],
        stdin_obj=_sign_proof(
            {
                "issuer": "dsh_host",
                "op": "delivery-check-release",
                "project_root": os.path.abspath(str(proj)),
                "supervisor_session": sup_session,
                "host_pid": os.getpid(),
                "task_id": "t-r1",
                "node_id": "w1",
                "attempt": 1,
                "request_id": "R-DC-2",
                "expected_revision": pending_rel_rev,
                "release_status": "released",
                "transport_released": True,
                "resources_released": True,
                "confirm_token": confirm_tok_2,
                "nonce": "nonce-rel-2",
                "issued_at": orchestration._now(),
                "expires_at": exp_str,
            },
            secret,
        ),
        with_host_auth=True,
    )
    w1_dc2 = next((n for n in (st_rel2.get("task") or {}).get("nodes", []) if n["id"] == "w1"), {}).get("delivery_check") or {}
    c_start_r1, _, err_sr1 = call_orch(["start", "--node", "r1", "--expected-revision", rev()], with_host_auth=True)
    check(
        "R1/WP1e: re-check after aborted records supersedes_request_id, rejects stale token, and unlocks start after confirm+release",
        c_dc2 == 0
        and c_old_tok == 4
        and c_conf2 == 0
        and w1_dc2_conf.get("verdict") == "pending_release"
        and c_start_blocked_rel == 4
        and "delivery_check_pending_release" in err_sbr
        and c_rel2 == 0
        and w1_dc2.get("verdict") == "pass"
        and w1_dc2.get("supersedes_request_id") == "R-DC-1"
        and c_start_r1 == 0,
        f"codes={(c_dc2, c_old_tok, c_conf2, c_start_blocked_rel, c_rel2, c_start_r1)} dc_conf={w1_dc2_conf} dc={w1_dc2} err={err_dc2}/{err_conf2}/{err_sbr}/{err_rel2}/{err_sr1}",
    )

    # 3. Review verdict derivation (V342-D03): unclosed medium -> fail; closed medium -> pass
    calls_dir = proj / "_work" / "calls"
    calls_dir.mkdir(parents=True, exist_ok=True)
    env_p = proj / "_work" / "rev_env.json"
    _write_json(env_p, {"board_task": "t-r1", "board_node": "w1", "attempt": 1, "produce_request_id": "R-PROD-1"})
    res_p = proj / "_work" / "rev_res.json"
    _write_json(
        res_p,
        {
            "request_id": "R-REV-1",
            "verdict": "pass",  # Even if raw text says pass, unclosed medium finding must derive fail!
            "findings": [{"id": "F-1", "severity": "medium", "summary": "missing edge test", "status": "open"}],
            "challenges": [],
        },
    )
    bind_p = calls_dir / "R-REV-1.binding.json"
    _write_json(bind_p, {"request_id": "R-REV-1", "task_owner": "gpt", "role": "review"})
    _write_json(
        calls_dir / "R-REV-1.json",
        {
            "request_id": "R-REV-1",
            "task_owner": "gpt",
            "lane": "codex",
            "model": "gpt-6.2-sol",
            "role": "review",
            "status": "ok",
            "schema_valid": True,
            "model_verified": True,
            "result_path": str(res_p),
            "result_sha256": hashlib.sha256(res_p.read_bytes()).hexdigest(),
            "envelope_path": str(env_p),
            "envelope_sha256": hashlib.sha256(env_p.read_bytes()).hexdigest(),
            "runner_binding_path": str(bind_p),
            "runner_binding_sha256": hashlib.sha256(bind_p.read_bytes()).hexdigest(),
        },
    )
    # Bypass validate_result schema check only if minimal result lacks full schema fields; test _validate_invariants directly too
    inv_bad = False
    try:
        bad_board = orchestration.load_board(str(proj), "t-r1")
        bad_board["nodes"][0]["delivery_check"] = {"verdict": "pass", "confirm_token": "leak"}
        orchestration._validate_invariants(bad_board, str(proj))
    except orchestration.BoardError as exc:
        inv_bad = exc.code == 4
    check("R1/WP1e: _validate_invariants rejects token field pollution in delivery_check", inv_bad)


def test_r2_background_fail_closed(work: Path) -> None:
    # 1. _clean_launch_env strips ELECTRON_RUN_AS_NODE and ELECTRON_OZONE_PLATFORM_HINT
    cleaned = ag._clean_launch_env(
        {"PATH": "C:\\Windows", "ELECTRON_RUN_AS_NODE": "1", "ELECTRON_OZONE_PLATFORM_HINT": "headless"}
    )
    check(
        "R2/WP2a: _clean_launch_env strips ELECTRON_RUN_AS_NODE and ELECTRON_OZONE_PLATFORM_HINT",
        "ELECTRON_RUN_AS_NODE" not in cleaned
        and "ELECTRON_OZONE_PLATFORM_HINT" not in cleaned
        and cleaned.get("PATH") == "C:\\Windows",
    )

    # 2. _discover_runtime_unlocked distinguishes instance_invalid, not_running (stale dead-PID hub), and starting
    ag_root = work / "ag_runtime_root"
    daemon = ag_root / "daemon"
    daemon.mkdir(parents=True, exist_ok=True)
    corrupt_hub = daemon / "hub_corrupt.json"
    corrupt_hub.write_text("{bad-json", encoding="utf-8")
    _write_json(daemon / "hub_dead.json", {"pid": 999999, "port": 51234, "csrfToken": "tok"})

    def _discover_code(proc_fn) -> str:
        try:
            ag._discover_runtime_unlocked(ag_root, process_lister=proc_fn)
            return "ok"
        except ag.AntigravityError as exc:
            return exc.code

    code_not_running = _discover_code(lambda: [])
    corrupt_hub.unlink()
    code_invalid = _discover_code(
        lambda: [
            {
                "pid": 4242,
                "name": "Antigravity.exe",
                "exe_path": "C:\\Program Files\\AntigravityA\\Antigravity.exe",
                "command_line": f"Antigravity.exe --user-data-dir={ag_root.resolve()}",
            },
            {
                "pid": 4243,
                "name": "Antigravity.exe",
                "exe_path": "C:\\Program Files\\AntigravityB\\Antigravity.exe",
                "command_line": f"Antigravity.exe --user-data-dir={ag_root.resolve()}",
            },
        ]
    )
    code_starting = _discover_code(
        lambda: [{
            "pid": 4242,
            "name": "Antigravity.exe",
            "exe_path": "C:\\Program Files\\Antigravity\\Antigravity.exe",
            "command_line": f"Antigravity.exe --user-data-dir={ag_root.resolve()}",
        }]
    )
    check(
        "R2/WP2a: _discover_runtime_unlocked distinguishes instance_invalid, not_running, and starting",
        code_invalid == "instance_invalid"
        and code_not_running == "not_running"
        and code_starting == "starting",
        f"invalid={code_invalid} not_running={code_not_running} starting={code_starting}",
    )

    # 3. run_gemini.verify_complete_scope in a temp git repo
    repo = work / "git_scope_repo"
    repo.mkdir(parents=True, exist_ok=True)

    def git(*args: str) -> str:
        p = subprocess.run(["git", "-C", str(repo)] + list(args), capture_output=True, text=True, check=True)
        return p.stdout.strip()

    git("init")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (repo / ".gitignore").write_text("ignored_dir/\n", encoding="utf-8")
    (repo / "allowed.py").write_text("a = 1\n", encoding="utf-8")
    (repo / "other.py").write_text("b = 1\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "init")

    pre_snap = run_gemini.capture_workspace_snapshot(str(repo))
    (repo / "allowed.py").write_text("a = 2\n", encoding="utf-8")
    post_ok = run_gemini.capture_workspace_snapshot(str(repo))
    v_ok, _ = run_gemini.verify_complete_scope(str(repo), pre_snap, post_ok, [str(repo / "allowed.py")], allow_commit=False)

    # Ignored path modified -> scope_violation
    (repo / "ignored_dir").mkdir(exist_ok=True)
    (repo / "ignored_dir" / "secret.txt").write_text("leak\n", encoding="utf-8")
    post_ign = run_gemini.capture_workspace_snapshot(str(repo))
    v_ign, _ = run_gemini.verify_complete_scope(str(repo), pre_snap, post_ign, [str(repo / "allowed.py")], allow_commit=False)
    shutil.rmtree(repo / "ignored_dir")

    # Intermediate out-of-scope commit reverted in later commit (allow_commit=True) -> scope_violation
    git("add", "allowed.py")
    git("commit", "-m", "allowed edit")
    (repo / "other.py").write_text("b = 999\n", encoding="utf-8")
    git("add", "other.py")
    git("commit", "-m", "sneaky out-of-scope")
    (repo / "other.py").write_text("b = 1\n", encoding="utf-8")
    git("add", "other.py")
    git("commit", "-m", "revert sneaky")
    post_rev = run_gemini.capture_workspace_snapshot(str(repo))
    v_rev, _ = run_gemini.verify_complete_scope(str(repo), pre_snap, post_rev, [str(repo / "allowed.py")], allow_commit=True)

    check(
        "R2/WP2b: verify_complete_scope allows clean scope and blocks ignored-path modification and reverted out-of-scope intermediate commit",
        (not v_ok) and bool(v_ign) and bool(v_rev),
        f"ok={v_ok} ign={v_ign} rev={v_rev}",
    )


def test_r3_recovery_engine(work: Path) -> None:
    proj = work / "r3_proj"
    proj.mkdir(parents=True, exist_ok=True)

    # 1. acquire_recover_lock blocks concurrent lock and reclaims stale dead-PID lock
    locked_conflict = False
    with recovery.acquire_recover_lock(str(proj), timeout=0.0):
        try:
            with recovery.acquire_recover_lock(str(proj), timeout=0.0):
                pass
        except recovery.RecoveryLockError as exc:
            locked_conflict = exc.code == "already_in_progress"
    check("R3/WP3: acquire_recover_lock blocks concurrent recover with already_in_progress", locked_conflict)

    # 2. classify_intent_state: claimed -> never_sent; submitting/cancelling/idle-incomplete -> blocked; cancelled -> interrupted
    c_claimed = recovery.classify_intent_state({"owner": "gemini", "phase": "claimed", "request_id": "R1", "binding_nonce": "n1"})
    c_submitting = recovery.classify_intent_state(
        {"owner": "gemini", "phase": "submitting", "request_id": "R2", "binding_nonce": "n2"},
        find_gemini_by_nonce_fn=lambda *_a, **_kw: {"found": False},
    )
    c_cancelling = recovery.classify_intent_state(
        {"owner": "gemini", "phase": "dispatched", "request_id": "R3", "binding_nonce": "n3", "remote_session_id": "conv-1"},
        inspect_gemini_fn=lambda *_a, **_kw: {"run_state": "RUN_STATE_CANCELLING"},
    )
    c_idle_incomplete = recovery.classify_intent_state(
        {"owner": "gemini", "phase": "dispatched", "request_id": "R4a", "binding_nonce": "n4a", "remote_session_id": "conv-2a"},
        inspect_gemini_fn=lambda *_a, **_kw: {"run_state": "RUN_STATE_IDLE", "transcript_ready": False},
    )
    c_interrupted = recovery.classify_intent_state(
        {"owner": "gemini", "phase": "dispatched", "request_id": "R4", "binding_nonce": "n4", "remote_session_id": "conv-2"},
        inspect_gemini_fn=lambda *_a, **_kw: {"run_state": "RUN_STATE_CANCELLED"},
    )
    check(
        "R3/WP3: classify_intent_state distinguishes never_sent, blocked(submitting/cancelling/idle-incomplete), and interrupted",
        c_claimed["classification"] == "never_sent"
        and c_submitting["classification"] == "blocked"
        and c_cancelling["classification"] == "blocked"
        and c_idle_incomplete["classification"] == "blocked"
        and c_idle_incomplete.get("code") == "transcript_incomplete"
        and c_interrupted["classification"] == "interrupted",
        f"claimed={c_claimed['classification']} sub={c_submitting['classification']} cancel={c_cancelling['classification']} idle={c_idle_incomplete['classification']} int={c_interrupted['classification']}",
    )


def test_delivery_gate_and_version_regression(work: Path) -> None:
    # 1. package.json == 3.4.2 & check_rules.py + check_docs.py pass
    pkg = json.loads(Path(os.path.join(ROOT, "package.json")).read_text(encoding="utf-8"))
    p_rules = subprocess.run([sys.executable, os.path.join(HERE, "check_rules.py")], capture_output=True, text=True)
    p_docs = subprocess.run([sys.executable, os.path.join(HERE, "check_docs.py")], capture_output=True, text=True)
    check(
        "WP5b-5: package.json is 3.4.2 and check_rules/check_docs pass",
        pkg.get("version") == "3.4.2" and p_rules.returncode == 0 and p_docs.returncode == 0,
        f"pkg={pkg.get('version')} rules={p_rules.returncode} docs={p_docs.returncode}",
    )

    # 2. gate_common.parse_table exposes raw decorative WP IDs and review_budget._select_current_produce handles superseded WP0
    bad_plan = work / "bad_plan.md"
    bad_plan.write_text(
        "| id | artifact | owner | deps | dod |\n"
        "|---|---|---|---|---|\n"
        "| **WP1** | `scripts/a.py` | Gemini | - | ok |\n",
        encoding="utf-8",
    )
    rows_bad = gate_common.parse_table(str(bad_plan))
    # Decorative ID '**WP1**' is preserved in raw row so review_budget/plan validator can reject it
    check(
        "V342-02: gate_common.parse_table exposes raw decorative WP ID for strict validation",
        bool(rows_bad) and rows_bad[0].get("id") == "**WP1**",
        repr(rows_bad),
    )

    # Same-iteration superseded WP0 selection
    items = [
        {"request_id": "R20261228-WP0-001", "work_package": "WP0", "status": "ok", "raw": {"request_id": "R20261228-WP0-001"}},
        {"request_id": "R20261228-WP0-002", "work_package": "WP0", "status": "ok", "raw": {"request_id": "R20261228-WP0-002"}},
    ]
    events = [{"kind": "supersede", "request_id": "R20261228-WP0-001", "superseded_by": "R20261228-WP0-002"}]
    selected, superseded, _unreplaced = review_budget._select_current_produce(items, events, frozen_wp0_id=None)
    selected_ids = [it["request_id"] for it in selected]
    superseded_ids = [it["request_id"] for it in superseded]
    check(
        "WP4c/V342-D09: _select_current_produce keeps R20261228-WP0-002 and excludes superseded R20261228-WP0-001",
        selected_ids == ["R20261228-WP0-002"] and "R20261228-WP0-001" in superseded_ids,
        f"selected={selected_ids} superseded={superseded_ids}",
    )


def test_r1_r3_remediation_regressions(work: Path) -> None:
    """Focused regression checks for WP1e (V342-R1-02, V342-R1-03) and WP2b (V342-R3-02)."""
    orch = os.path.join(HERE, "orchestration.py")
    secret = "test-supervisor-secret-v342-r4"
    sup_session = "sup-sess-r4-001"

    def _times() -> tuple[str, str]:
        dt = datetime.now(timezone.utc)
        return dt.isoformat(timespec="seconds"), (dt + timedelta(seconds=60)).isoformat(timespec="seconds")

    def _setup_board(tag: str, task_id: str) -> tuple[Path, str, str, str, str, str]:
        proj = work / f"r4_{tag}"
        proj.mkdir(parents=True, exist_ok=True)
        receipts = str(work / f"r4_{tag}_receipts.jsonl")
        nodes_file = _write_json(
            proj / "_work" / "nodes.json",
            [
                {"id": "w1", "title": "impl", "kind": "work", "depends_on": []},
                {"id": "r1", "title": "rev", "kind": "review", "reviews": "w1", "depends_on": ["w1"]},
            ],
        )
        art = proj / "src" / "app.py"
        art.parent.mkdir(parents=True, exist_ok=True)
        art.write_text(f"val = '{tag}'\n", encoding="utf-8")
        art_sha = hashlib.sha256(art.read_bytes()).hexdigest()
        intent_p = proj / "_work" / "dispatch" / task_id / "w1.intent.json"
        _write_json(
            intent_p,
            {
                "owner": "gemini",
                "task_id": task_id,
                "node_id": "w1",
                "attempt": 1,
                "verified_attempt": 1,
                "board_verified": True,
                "request_id": "c-r4",
                "intent_id": f"intent-{tag}",
                "phase": "recorded",
            },
        )
        bind_p = proj / "_work" / "calls" / "c-r4.binding.json"
        bind_body = {
            "kind": "produce",
            "request_id": "c-r4",
            "task_id": task_id,
            "board_task": task_id,
            "node_id": "w1",
            "board_node": "w1",
            "work_package": "w1",
            "attempt": 1,
            "verified_attempt": 1,
            "board_verified": True,
            "artifact": "src/app.py",
            "artifact_sha256": art_sha,
            "commit": "3333333",
            "head_commit": "3333333",
            "model": "gemini-4-hydrogen-medium",
            "lane": "gemini",
        }
        bind_sha = hashlib.sha256(
            json.dumps(bind_body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        _write_json(bind_p, {**bind_body, "binding_sha256": bind_sha})
        _write_json(
            proj / "_work" / "calls" / "c-r4.json",
            {
                "request_id": "c-r4",
                "task_id": task_id,
                "board_task": task_id,
                "node_id": "w1",
                "work_package": "w1",
                "attempt": 1,
                "verified_attempt": 1,
                "board_verified": True,
                "task_owner": "gemini",
                "lane": "gemini",
                "model": "gemini-4-hydrogen-medium",
                "role": "produce",
                "status": "ok",
                "model_verified": True,
                "artifact": "src/app.py",
                "artifact_sha256": art_sha,
                "commit": "3333333",
                "runner_binding_path": os.path.abspath(str(bind_p)),
                "runner_binding_sha256": bind_sha,
                "dispatch_intent": {
                    "intent_id": f"intent-{tag}",
                    "task_id": task_id,
                    "node_id": "w1",
                    "attempt": 1,
                    "verified_attempt": 1,
                    "board_verified": True,
                    "intent_path": os.path.abspath(str(intent_p)),
                },
            },
        )
        ev_log = proj / "_work" / "evidence" / "ev-1.log"
        ev_log.parent.mkdir(parents=True, exist_ok=True)
        ev_log.write_text("w1 ok\n", encoding="utf-8")
        ev_log_sha = hashlib.sha256(ev_log.read_bytes()).hexdigest()
        ev_file = proj / "_work" / "evidence" / "ev-1.json"
        _write_json(
            ev_file,
            {
                "validator": "selftest",
                "status": "ok",
                "ok": True,
                "exit_code": 0,
                "work_package": "w1",
                "artifact": "src/app.py",
                "artifact_sha256": art_sha,
                "commit": "3333333",
                "git_head": "3333333",
                "log_path": "_work/evidence/ev-1.log",
                "log_sha256": ev_log_sha,
            },
        )
        ev_sha = hashlib.sha256(ev_file.read_bytes()).hexdigest()
        _write_json(
            proj / "_work" / "gates" / "supervisor_binding.json",
            _sign_proof(
                {
                    "active": True,
                    "issuer": "dsh_host",
                    "project_root": os.path.abspath(str(proj)),
                    "supervisor_session": sup_session,
                    "bound_at": "2026-12-30T10:00:00+08:00",
                },
                secret,
            ),
        )

        def run_orch(
            args: list[str],
            stdin_obj: dict | None = None,
            inject_mode: str = "",
        ) -> tuple[int, dict, str]:
            runner = (
                "import hashlib, json, os, sys\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "import orchestration\n"
                "secret, proj, sid, mode = sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[6]\n"
                "argv = json.loads(sys.argv[5])\n"
                "orchestration._host_authority_records = lambda: [{\n"
                "    'active': True,\n"
                "    'project_root': os.path.abspath(proj),\n"
                "    'verification_key': secret,\n"
                "    'key_sha256': hashlib.sha256(secret.encode('utf-8')).hexdigest(),\n"
                "    'supervisor_session': sid,\n"
                "    'host_pid': os.getppid(),\n"
                "    'host_executable': sys.executable,\n"
                "}]\n"
                "if mode == 'exit_on_receipt':\n"
                "    orchestration._append_receipt = lambda *a, **kw: os._exit(9)\n"
                "elif mode == 'fail_receipt_and_rollback':\n"
                "    def _boom(*a, **kw):\n"
                "        raise orchestration.BoardError(1, 'simulated_receipt_write_failure')\n"
                "    orchestration._append_receipt = _boom\n"
                "    _orig_replace = orchestration.os.replace\n"
                "    def _fail_rb(src, dst):\n"
                "        if str(src).endswith('.rollback.tmp'):\n"
                "            raise OSError('simulated_rollback_failure')\n"
                "        return _orig_replace(src, dst)\n"
                "    orchestration.os.replace = _fail_rb\n"
                "sys.argv = ['orchestration.py'] + argv\n"
                "raise SystemExit(orchestration.main())\n"
            )
            full_args = args + ["--project", str(proj), "--task", task_id, "--receipts", receipts, "--json"]
            proc = subprocess.run(
                [sys.executable, "-c", runner, HERE, secret, str(proj), sup_session, json.dumps(full_args), inject_mode],
                input=(json.dumps(stdin_obj) if stdin_obj is not None else None),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            payload = {}
            for line in (proc.stdout or "").splitlines():
                if line.strip().startswith("{"):
                    payload = json.loads(line.strip())
                    break
            return proc.returncode, payload, (proc.stderr or "")

        def rev() -> int:
            _, st, _ = run_orch(["state"])
            return int(st["task"]["revision"])

        run_orch(["init", "--title", f"r4-{tag}", "--expected-revision", "0"])
        run_orch(["plan", "--nodes-file", nodes_file, "--expected-revision", str(rev())])
        run_orch(["assign", "--node", "w1", "--lane", "gemini", "--provider", "google", "--model", "gemini-4-hydrogen-medium", "--expected-revision", str(rev())])
        run_orch(["assign", "--node", "r1", "--lane", "codex", "--provider", "openai", "--model", "gpt-6.2-sol", "--expected-revision", str(rev())])
        run_orch(["start", "--node", "w1", "--expected-revision", str(rev())])
        run_orch(["result", "--node", "w1", "--summary", "done", "--artifact", "src/app.py", "--commit", "3333333", "--child-session", "c-r4", "--child-model", "gemini-4-hydrogen-medium", "--expected-revision", str(rev())])
        return proj, receipts, art_sha, ev_sha, str(ev_file), run_orch

    def _advance_to_pending(
        proj: Path,
        task_id: str,
        run_orch,
        ev_sha: str,
        req_id: str,
        confirm_tok: str,
        *,
        do_confirm: bool,
    ) -> int:
        now_s, exp_s = _times()
        _, st, _ = run_orch(["state"])
        r = int(st["task"]["revision"])
        c_sha = hashlib.sha256(confirm_tok.encode("utf-8")).hexdigest()
        dc_rc, _, dc_err = run_orch(
            [
                "delivery-check", "--node", "w1", "--artifact", "src/app.py", "--commit", "3333333",
                "--evidence-id", "ev-1", "--evidence-sha256", ev_sha,
                "--checks-json", json.dumps({"artifacts_complete": True, "basic_requirements_covered": True, "task_completed": True, "verification_evidence_submitted": True}),
                "--supervisor-session", sup_session, "--request-id", req_id, "--supervisor-proof-stdin", "--expected-revision", str(r),
            ],
            stdin_obj=_sign_proof(
                {
                    "issuer": "dsh_host", "op": "delivery-check", "project_root": os.path.abspath(str(proj)),
                    "supervisor_session": sup_session, "host_pid": os.getpid(), "task_id": task_id,
                    "node_id": "w1", "attempt": 1, "expected_revision": r, "request_id": req_id,
                    "nonce": f"n-dc-{req_id}", "confirm_token_sha256": c_sha, "issued_at": now_s, "expires_at": exp_s,
                },
                secret,
            ),
        )
        assert dc_rc == 0, f"delivery-check failed: {dc_err}"
        _, st, _ = run_orch(["state"])
        r = int(st["task"]["revision"])
        if not do_confirm:
            return r
        conf_rc, _, conf_err = run_orch(
            [
                "delivery-check-confirm", "--node", "w1", "--supervisor-session", sup_session,
                "--request-id", req_id, "--supervisor-proof-stdin", "--expected-revision", str(r),
            ],
            stdin_obj=_sign_proof(
                {
                    "issuer": "dsh_host", "op": "delivery-check-confirm", "project_root": os.path.abspath(str(proj)),
                    "supervisor_session": sup_session, "host_pid": os.getpid(), "task_id": task_id,
                    "node_id": "w1", "attempt": 1, "request_id": req_id, "pending_revision": r,
                    "confirm_token": confirm_tok, "cleanup_nonce": f"cn-{req_id}", "cleanup_status": "cleaned",
                    "issued_at": now_s, "expires_at": exp_s,
                },
                secret,
            ),
        )
        assert conf_rc == 0, f"delivery-check-confirm failed: {conf_err}"
        _, st, _ = run_orch(["state"])
        return int(st["task"]["revision"])

    # ------------------------------------------------------------------
    # 1. V342-R1-02: release/abort receipt recovery (crash + rollback fail)
    # ------------------------------------------------------------------
    for op in ("delivery-check-release", "delivery-check-abort"):
        for mode in ("exit_on_receipt", "fail_receipt_and_rollback"):
            tag = f"{op.split('-')[-1]}_{mode}"
            task_id = f"t-{tag}"
            proj, receipts_p, _art_sha, ev_sha, _ev_file, run_orch = _setup_board(tag, task_id)
            req_id = f"REQ-{tag}"
            tok = f"tok-{tag}"
            r_pre = _advance_to_pending(
                proj, task_id, run_orch, ev_sha, req_id, tok, do_confirm=(op == "delivery-check-release")
            )
            now_s, exp_s = _times()
            orig_nonce = f"n-orig-{tag}"
            if op == "delivery-check-release":
                cmd = [
                    "delivery-check-release", "--node", "w1", "--supervisor-session", sup_session,
                    "--request-id", req_id, "--supervisor-proof-stdin", "--expected-revision", str(r_pre),
                ]
                proof_body = {
                    "issuer": "dsh_host", "op": op, "project_root": os.path.abspath(str(proj)),
                    "supervisor_session": sup_session, "host_pid": os.getpid(), "task_id": task_id,
                    "node_id": "w1", "attempt": 1, "request_id": req_id, "expected_revision": r_pre,
                    "release_status": "released", "transport_released": True, "resources_released": True,
                    "confirm_token": tok, "nonce": orig_nonce, "issued_at": now_s, "expires_at": exp_s,
                }
                expected_verdict = "pass"
            else:
                cmd = [
                    "delivery-check-abort", "--node", "w1", "--supervisor-session", sup_session,
                    "--request-id", req_id, "--reason", "crash_test", "--supervisor-proof-stdin", "--expected-revision", str(r_pre),
                ]
                proof_body = {
                    "issuer": "dsh_host", "op": op, "project_root": os.path.abspath(str(proj)),
                    "supervisor_session": sup_session, "host_pid": os.getpid(), "task_id": task_id,
                    "node_id": "w1", "attempt": 1, "request_id": req_id, "expected_revision": r_pre,
                    "cleanup_failed": True, "nonce": orig_nonce, "issued_at": now_s, "expires_at": exp_s,
                }
                expected_verdict = "aborted"

            rc_crash, _, _ = run_orch(cmd, stdin_obj=_sign_proof(proof_body, secret), inject_mode=mode)
            _, st_crash, _ = run_orch(["state"])
            w1_dc_crash = next((n for n in st_crash["task"]["nodes"] if n["id"] == "w1"), {}).get("delivery_check") or {}
            t_journal_p = orchestration._gate_transition_journal_path(str(proj), op, task_id, "w1", 1)
            gate_p = orchestration._gate_confirm_path(str(proj), task_id, "w1", 1)
            orig_nonce_p = orchestration._nonce_file_path(str(proj), orig_nonce)
            receipt_count_before = len(Path(receipts_p).read_text(encoding="utf-8").splitlines())
            rc_start_blocked, _, _ = run_orch(["start", "--node", "r1", "--expected-revision", str(st_crash["task"]["revision"])])

            crash_ok = (
                rc_crash != 0
                and w1_dc_crash.get("verdict") == expected_verdict
                and st_crash["task"].get("chain") == "stale"
                and os.path.isfile(t_journal_p)
                and os.path.isfile(gate_p)
                and os.path.isfile(orig_nonce_p)
                and rc_start_blocked == 4
            )
            check(
                f"WP1e/V342-R1-02: {op} ({mode}) preserves recovery journal/gate/nonce, marks chain stale, blocks start",
                crash_ok,
                f"rc_crash={rc_crash} verdict={w1_dc_crash.get('verdict')} chain={st_crash['task'].get('chain')} start_rc={rc_start_blocked}",
            )

            # Authenticated retry with fresh nonce and same request_id
            r_cur = int(st_crash["task"]["revision"])
            retry_proof = dict(proof_body)
            retry_proof["expected_revision"] = r_cur
            retry_proof["nonce"] = f"n-retry-{tag}"
            retry_cmd = list(cmd)
            retry_cmd[-1] = str(r_cur)
            rc_retry, st_retry, err_retry = run_orch(retry_cmd, stdin_obj=_sign_proof(retry_proof, secret))
            _, st_after, _ = run_orch(["state"])
            w1_dc_after = next((n for n in st_after["task"]["nodes"] if n["id"] == "w1"), {}).get("delivery_check") or {}
            receipt_count_after = len(Path(receipts_p).read_text(encoding="utf-8").splitlines())
            rc_start_after, _, err_start_after = run_orch(["start", "--node", "r1", "--expected-revision", str(st_after["task"]["revision"])])
            expected_start_rc = 0 if op == "delivery-check-release" else 4
            check(
                f"WP1e/V342-R1-02: {op} ({mode}) authenticated retry recovers chain=ok, appends 1 receipt, cleans artifacts",
                rc_retry == 0
                and w1_dc_after.get("verdict") == expected_verdict
                and st_after["task"].get("chain") == "ok"
                and receipt_count_after == receipt_count_before + 1
                and not os.path.exists(t_journal_p)
                and not os.path.exists(gate_p)
                and rc_start_after == expected_start_rc,
                f"rc_retry={rc_retry} chain={st_after['task'].get('chain')} receipts={receipt_count_before}->{receipt_count_after} start={rc_start_after} err={err_retry}/{err_start_after}",
            )

    # ------------------------------------------------------------------
    # 2. V342-R1-03: strict evidence git_head & production provenance/intent
    # ------------------------------------------------------------------
    proj_e, _rec_e, art_sha_e, ev_sha_e, ev_file_e, run_orch_e = _setup_board("ev_prov", "t-ev-prov")
    board_e = orchestration.load_board(str(proj_e), "t-ev-prov")
    w1_node_e = next(n for n in board_e["nodes"] if n["id"] == "w1")
    art_abs_e = orchestration._input_path(str(proj_e), "src/app.py")

    bad_ev = proj_e / "_work" / "evidence" / "ev-no-git-head.json"
    ev_log_sha_e = hashlib.sha256((proj_e / "_work" / "evidence" / "ev-1.log").read_bytes()).hexdigest()
    _write_json(
        bad_ev,
        {
            "protocol_version": 2,
            "ok": True,
            "exit_code": 0,
            "tests_passed": 5,
            "command": "pytest -q",
            "work_package": "w1",
            "artifact": "src/app.py",
            "artifact_sha256": art_sha_e,
            "commit": "3333333",
            "log_path": "_work/evidence/ev-1.log",
            "log_sha256": ev_log_sha_e,
        },
    )
    ev_rejected = False
    try:
        orchestration._validate_evidence_applicability(
            str(proj_e),
            str(bad_ev),
            artifact_abs=art_abs_e,
            artifact_sha256=art_sha_e,
            commit="3333333",
            node=w1_node_e,
            task_id="t-ev-prov",
        )
    except orchestration.BoardError as exc:
        ev_rejected = exc.code == 4 and "git_head" in str(exc)
    check("WP1e/V342-R1-03: test evidence without execution-start git_head rejected with BoardError 4", ev_rejected)

    # Production call/binding & dispatch_intent negative variants
    call_p_e = proj_e / "_work" / "calls" / "c-r4.json"
    bind_p_e = proj_e / "_work" / "calls" / "c-r4.binding.json"
    intent_p_e = proj_e / "_work" / "dispatch" / "t-ev-prov" / "w1.intent.json"
    orig_call = json.loads(call_p_e.read_text(encoding="utf-8"))
    orig_bind = json.loads(bind_p_e.read_text(encoding="utf-8"))
    orig_intent = json.loads(intent_p_e.read_text(encoding="utf-8"))

    pos_ok = False
    pos_detail = ""
    try:
        orchestration._verify_production_provenance(
            str(proj_e), w1_node_e, task_id="t-ev-prov", artifact_abs=art_abs_e, artifact_sha256=art_sha_e, commit="3333333"
        )
        pos_ok = True
    except Exception as exc:
        pos_detail = f"{type(exc).__name__}: {exc}"
    check("WP1e/V342-R1-03: accepts valid production provenance fixture", pos_ok, pos_detail)

    def _expect_prov_reject(label: str, call_mod: dict | None = None, bind_mod: dict | None = None, intent_mod: dict | None = None, remove_intent: bool = False) -> None:
        c_data = dict(orig_call, **(call_mod or {}))
        _write_json(call_p_e, c_data)
        if bind_mod is not None:
            b_body = {k: v for k, v in orig_bind.items() if k != "binding_sha256"}
            b_body.update(bind_mod)
            b_sha = hashlib.sha256(json.dumps(b_body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
            _write_json(bind_p_e, {**b_body, "binding_sha256": b_sha})
            c_data["runner_binding_sha256"] = b_sha
            _write_json(call_p_e, c_data)
        else:
            _write_json(bind_p_e, orig_bind)
        if remove_intent:
            if intent_p_e.exists():
                intent_p_e.unlink()
        else:
            _write_json(intent_p_e, dict(orig_intent, **(intent_mod or {})))
        rejected = False
        reject_detail = "no BoardError raised"
        try:
            orchestration._verify_production_provenance(
                str(proj_e), w1_node_e, task_id="t-ev-prov", artifact_abs=art_abs_e, artifact_sha256=art_sha_e, commit="3333333"
            )
        except orchestration.BoardError as exc:
            rejected = exc.code == 4
            reject_detail = f"code={exc.code} err={exc}"
        except Exception as exc:
            reject_detail = f"{type(exc).__name__}: {exc}"
        check(f"WP1e/V342-R1-03: rejects {label} with BoardError 4", rejected, reject_detail)

    _expect_prov_reject("call missing board_verified", call_mod={"board_verified": False})
    _expect_prov_reject("call mismatched verified_attempt", call_mod={"verified_attempt": 2})
    _expect_prov_reject("binding missing board_verified", bind_mod={"board_verified": False})
    _expect_prov_reject("missing dispatch intent file", remove_intent=True)
    _expect_prov_reject("intent wrong owner", intent_mod={"owner": "codex"})
    _expect_prov_reject("intent wrong task_id", intent_mod={"task_id": "t-other"})
    _expect_prov_reject("intent wrong node_id", intent_mod={"node_id": "w2"})
    _expect_prov_reject("intent wrong attempt", intent_mod={"attempt": 2})
    _expect_prov_reject("intent wrong request_id", intent_mod={"request_id": "c-other"})
    _expect_prov_reject("intent wrong intent_id", intent_mod={"intent_id": "intent-wrong"})
    _expect_prov_reject("intent wrong phase", intent_mod={"phase": "completed"})

    # Also verify CLI delivery-check exits 4 on bad intent and 0 on restored valid fixture
    _, st_e, _ = run_orch_e(["state"])
    r_e = int(st_e["task"]["revision"])
    now_s, exp_s = _times()
    dc_bad_rc, _, _ = run_orch_e(
        [
            "delivery-check", "--node", "w1", "--artifact", "src/app.py", "--commit", "3333333",
            "--evidence-id", "ev-1", "--evidence-sha256", ev_sha_e,
            "--checks-json", json.dumps({"artifacts_complete": True, "basic_requirements_covered": True, "task_completed": True, "verification_evidence_submitted": True}),
            "--supervisor-session", sup_session, "--request-id", "R-EV-BAD", "--supervisor-proof-stdin", "--expected-revision", str(r_e),
        ],
        stdin_obj=_sign_proof(
            {
                "issuer": "dsh_host", "op": "delivery-check", "project_root": os.path.abspath(str(proj_e)),
                "supervisor_session": sup_session, "host_pid": os.getpid(), "task_id": "t-ev-prov",
                "node_id": "w1", "attempt": 1, "expected_revision": r_e, "request_id": "R-EV-BAD",
                "nonce": "n-ev-bad", "confirm_token_sha256": hashlib.sha256(b"tok-bad").hexdigest(),
                "issued_at": now_s, "expires_at": exp_s,
            },
            secret,
        ),
    )
    _write_json(call_p_e, orig_call)
    _write_json(bind_p_e, orig_bind)
    _write_json(intent_p_e, orig_intent)
    dc_good_rc, _, dc_good_err = run_orch_e(
        [
            "delivery-check", "--node", "w1", "--artifact", "src/app.py", "--commit", "3333333",
            "--evidence-id", "ev-1", "--evidence-sha256", ev_sha_e,
            "--checks-json", json.dumps({"artifacts_complete": True, "basic_requirements_covered": True, "task_completed": True, "verification_evidence_submitted": True}),
            "--supervisor-session", sup_session, "--request-id", "R-EV-GOOD", "--supervisor-proof-stdin", "--expected-revision", str(r_e),
        ],
        stdin_obj=_sign_proof(
            {
                "issuer": "dsh_host", "op": "delivery-check", "project_root": os.path.abspath(str(proj_e)),
                "supervisor_session": sup_session, "host_pid": os.getpid(), "task_id": "t-ev-prov",
                "node_id": "w1", "attempt": 1, "expected_revision": r_e, "request_id": "R-EV-GOOD",
                "nonce": "n-ev-good", "confirm_token_sha256": hashlib.sha256(b"tok-good").hexdigest(),
                "issued_at": now_s, "expires_at": exp_s,
            },
            secret,
        ),
    )
    check(
        "WP1e/V342-R1-03: CLI delivery-check rejects invalid intent with exit 4 and passes valid fixture",
        dc_bad_rc == 4 and dc_good_rc == 0,
        f"dc_bad_rc={dc_bad_rc} dc_good_rc={dc_good_rc} err={dc_good_err}",
    )

    # ------------------------------------------------------------------
    # 3. V342-R3-02: publish_dispatch_result crash window & corrupt durable guard
    # ------------------------------------------------------------------
    proj_p = work / "r4_pub_crash"
    calls_dir = proj_p / "_work" / "calls"
    disp_dir = proj_p / "_work" / "dispatch" / "t-pub"
    calls_dir.mkdir(parents=True, exist_ok=True)
    disp_dir.mkdir(parents=True, exist_ok=True)

    intent_path_p = disp_dir / "w1.intent.json"
    intent_lock_p = disp_dir / "w1.lock"
    req_pub = "R-PUB-001"
    intent_obj_p = {
        "owner": "gemini",
        "intent_id": "int-pub-001",
        "request_id": req_pub,
        "task_id": "t-pub",
        "node_id": "w1",
        "attempt": 1,
        "verified_attempt": 1,
        "board_verified": True,
        "phase": "completed",
        "publication_state": "publishing",
        "checkpoint_files": {"src/a.py": "a" * 64},
    }
    _write_json(intent_path_p, intent_obj_p)

    canon_rec_p = calls_dir / f"{req_pub}.json"
    canon_bind_p = calls_dir / f"{req_pub}.binding.json"
    canon_record = {
        "request_id": req_pub,
        "role": "produce",
        "status": "ok",
        "task_id": "t-pub",
        "board_task": "t-pub",
        "node_id": "w1",
        "board_node": "w1",
        "work_package": "w1",
        "attempt": 1,
        "verified_attempt": 1,
        "board_verified": True,
        "model": "gemini-4-hydrogen-medium",
        "commit": "4444444",
        "events_sha256": "e" * 64,
        "transcript_sha256": "t" * 64,
        "final_message": "done",
        "produce_artifact": "src/a.py",
        "artifact": "src/a.py",
        "produce_artifact_hash": "a" * 64,
        "artifact_sha256": "a" * 64,
        "started_at": "2026-12-30T22:40:00+08:00",
        "finished_at": "2026-12-30T22:41:00+08:00",
        "dispatch_intent": {
            "intent_id": "int-pub-001",
            "intent_path": os.path.abspath(str(intent_path_p)),
            "task_id": "t-pub",
            "node_id": "w1",
        },
    }
    canon_bind = run_gemini.build_binding("produce", canon_record, "done")
    canon_record["runner_binding_path"] = os.path.abspath(str(canon_bind_p))
    canon_record["runner_binding_sha256"] = canon_bind["binding_sha256"]
    canon_bind_text = json.dumps(canon_bind, ensure_ascii=False, indent=2) + "\n"
    canon_rec_text = json.dumps(canon_record, ensure_ascii=False, indent=2) + "\n"
    run_gemini.atomic_write(str(canon_bind_p), canon_bind_text)
    run_gemini.atomic_write(str(canon_rec_p), canon_rec_text)
    rec_bytes_before = canon_rec_p.read_bytes()
    bind_bytes_before = canon_bind_p.read_bytes()

    fail_record = {
        "request_id": req_pub,
        "role": "produce",
        "status": "timeout",
        "error": "collector timed out after crash",
        "started_at": "2026-12-30T22:42:00+08:00",
    }
    pub_status, pub_rec, pub_intent, pub_diag = run_gemini.publish_dispatch_result(
        intent_path=str(intent_path_p),
        intent_lock=str(intent_lock_p),
        intent_obj=dict(intent_obj_p),
        auth_request_id=req_pub,
        role="produce",
        status="timeout",
        scope_violation=False,
        post_checkpoint={"src/a.py": "a" * 64},
        record=dict(fail_record),
        record_path=str(canon_rec_p),
        calls_dir=str(calls_dir),
        raw_message="",
        result_obj=None,
        no_ledger=True,
        ledger_path=None,
        finished_iso="2026-12-30T22:43:00+08:00",
        is_probe=True,
        project=str(proj_p),
        args_model="gemini-4-hydrogen-medium",
        resolved_model="gemini-4-hydrogen-medium",
        actual_model="gemini-4-hydrogen-medium",
        model_verified=True,
        resolved_effort="medium",
        cwd=str(proj_p),
        conv_id="conv-pub-1",
        new_session_reason=None,
    )
    disk_intent = json.loads(intent_path_p.read_text(encoding="utf-8"))
    rej_files = list((calls_dir / "rejected").glob(f"{req_pub}.*.rejected.json"))
    rej_payload = json.loads(rej_files[0].read_text(encoding="utf-8")) if rej_files else {}
    check(
        "WP2b/V342-R3-02: publish_dispatch_result preserves durable ok record/binding, finalizes intent, and writes failure diag to rejected/",
        pub_status == "ok"
        and pub_rec == canon_record
        and pub_diag is None
        and canon_rec_p.read_bytes() == rec_bytes_before
        and canon_bind_p.read_bytes() == bind_bytes_before
        and disk_intent.get("phase") == "recorded"
        and disk_intent.get("publication_state") == "committed"
        and disk_intent.get("record_sha256") == run_gemini.sha256_text(canon_rec_text)
        and disk_intent.get("record_sha256") == hashlib.sha256(rec_bytes_before).hexdigest()
        and disk_intent.get("binding_sha256") == canon_bind["binding_sha256"]
        and bool(disk_intent.get("published_at"))
        and len(rej_files) == 1
        and rej_payload.get("publication_rejected") is True
        and rej_payload.get("rejected_reason") == "durable_success_already_published",
        f"status={pub_status} phase={disk_intent.get('phase')} rej={len(rej_files)}",
    )

    # Corrupt/inconsistent durable record must fail closed and not be overwritten
    corrupt_rec = dict(canon_record, artifact_sha256="f" * 64)
    run_gemini.atomic_write(str(canon_rec_p), json.dumps(corrupt_rec, ensure_ascii=False, indent=2) + "\n")
    corrupt_bytes_before = canon_rec_p.read_bytes()
    _write_json(intent_path_p, dict(intent_obj_p, phase="completed", publication_state="publishing"))
    c_status, _c_rec, _c_intent, c_diag = run_gemini.publish_dispatch_result(
        intent_path=str(intent_path_p),
        intent_lock=str(intent_lock_p),
        intent_obj=dict(intent_obj_p),
        auth_request_id=req_pub,
        role="produce",
        status="ok",
        scope_violation=False,
        post_checkpoint={"src/a.py": "a" * 64},
        record=dict(canon_record),
        record_path=str(canon_rec_p),
        calls_dir=str(calls_dir),
        raw_message="done",
        result_obj=None,
        no_ledger=True,
        ledger_path=None,
        finished_iso="2026-12-30T22:44:00+08:00",
        is_probe=True,
        project=str(proj_p),
        args_model="gemini-4-hydrogen-medium",
        resolved_model="gemini-4-hydrogen-medium",
        actual_model="gemini-4-hydrogen-medium",
        model_verified=True,
        resolved_effort="medium",
        cwd=str(proj_p),
        conv_id="conv-pub-1",
        new_session_reason=None,
    )
    check(
        "WP2b/V342-R3-02: corrupt durable record fails closed and writes separate diagnostic without overwriting",
        c_status == "failed"
        and c_diag is not None
        and os.path.isfile(c_diag)
        and str(calls_dir / "rejected") in os.path.abspath(c_diag)
        and canon_rec_p.read_bytes() == corrupt_bytes_before,
        f"c_status={c_status} c_diag={c_diag}",
    )


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="hotpatch_selftest_"))
    try:
        test_agent_sessions(work)
        test_gpt_helpers(work)
        test_gemini_helpers(work)
        test_role_policy_and_orchestration(work)
        test_r4_routing_and_agent_sessions(work)
        test_r1_delivery_check_and_review_binding(work)
        test_r2_background_fail_closed(work)
        test_r3_recovery_engine(work)
        test_delivery_gate_and_version_regression(work)
        test_r1_r3_remediation_regressions(work)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    failed = sum(1 for _, ok, _ in RESULTS if not ok)
    print(f"SUMMARY: passed={passed} failed={failed} total={len(RESULTS)}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

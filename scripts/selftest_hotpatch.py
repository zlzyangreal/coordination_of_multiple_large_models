#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline self-test suite for v3.5.0 hotpatch (WP1 + WP2).

Standard-library only. Uses temporary directories only and cleans them up.
Prints a parseable `passed/failed` summary and exits 0 iff all checks pass.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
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
import orchestration  # noqa: E402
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
        "def fake_run(cmd, cwd, prompt, events_path, timeout, feed_prompt):\n"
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
        "def fake_run(cmd, cwd, prompt, events_path, timeout, feed_prompt):\n"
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
            "def fake_run(cmd, cwd, prompt, events_path, timeout, feed_prompt):\n"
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
    # Role table & fallback reasons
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
        and role_policy.ROLE_OWNERS["deepseek"]["host_alias"] == "deepseek-flash",
    )

    # can_remediate & validate_transition matrix
    check("role_policy: GPT can never remediate (even with fallback reason)", not role_policy.can_remediate("gemini", "gpt") and not role_policy.can_remediate("gemini", "gpt", "unavailable"))
    check("role_policy: same owner can remediate", role_policy.can_remediate("gemini", "gemini"))
    check("role_policy: DeepSeek cannot take over Gemini without fallback reason", not role_policy.can_remediate("gemini", "deepseek"))
    check("role_policy: DeepSeek can take over Gemini with valid fallback reason", role_policy.can_remediate("gemini", "deepseek", "unavailable"))

    rework_node = {"id": "w1", "kind": "work", "status": "rework", "attempt": 2}
    gemini_assignee = {"lane": "gemini", "provider": "google", "model": "gemini-4-hydrogen-medium"}
    dsh_assignee = {"lane": "dsh", "provider": "deepseek-account", "model": "deepseek-flash"}
    gpt_assignee = {"lane": "codex", "provider": "openai", "model": "gpt-6.2-sol"}
    review_node = {"id": "r1", "kind": "review", "status": "ready", "attempt": 1}

    gpt_all_denied = all(
        not role_policy.validate_transition(rework_node, gemini_assignee, gpt_assignee, r)["ok"]
        for r in (None, *role_policy.FALLBACK_REASONS)
    )
    check("role_policy: GPT is rejected on work/rework under None and all 3 fallback reasons", gpt_all_denied)
    check("role_policy: rework reassignment without reason is rejected", not role_policy.validate_transition(rework_node, gemini_assignee, dsh_assignee, None)["ok"])
    check("role_policy: rework reassignment with user_override is rejected", not role_policy.validate_transition(rework_node, gemini_assignee, dsh_assignee, "user_override")["ok"])
    check("role_policy: same owner continuation on rework is allowed without reason", role_policy.validate_transition(rework_node, gemini_assignee, gemini_assignee, None)["ok"])
    check("role_policy: rework reassignment to DeepSeek with valid reason is allowed", role_policy.validate_transition(rework_node, gemini_assignee, dsh_assignee, "repeated_failure")["ok"])
    check("role_policy: review node requires independent GPT/codex", (not role_policy.validate_transition(review_node, None, dsh_assignee)["ok"]) and role_policy.validate_transition(review_node, None, gpt_assignee)["ok"])

    # Full orchestration CLI lifecycle with rework & fallback_history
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
    c_res1, _ = call("result", "--node", "w1", "--summary", "v1", "--child-session", "c1", "--child-model", "gemini-4-hydrogen-medium", "--expected-revision", rev())
    c_sr1, _ = call("start", "--node", "r1", "--expected-revision", rev())
    c_rf1, _ = call("review", "--node", "r1", "--verdict", "fail", "--by", "gpt-6.2-sol", "--expected-revision", rev())
    check(
        "orchestration: review fail transitions w1 to rework",
        all(c == 0 for c in (c_ar, c_s1, c_res1, c_sr1, c_rf1)),
    )

    # Rework negative checks: board bytes must remain untouched on exit 4
    board_path = proj / "_work" / "orchestration" / "t-wp2.json"
    before_bytes = board_path.read_bytes()

    c_no_reason, _ = call("assign", "--node", "w1", "--lane", "dsh", "--provider", "deepseek-account", "--model", "deepseek-flash", "--expected-revision", rev())
    c_bad_reason, _ = call("pin", "--node", "w1", "--lane", "dsh", "--provider", "deepseek-account", "--model", "deepseek-flash", "--by", "lead", "--fallback-reason", "user_override", "--expected-revision", rev())
    gpt_codes = [
        call("pin", "--node", "w1", "--lane", "codex", "--provider", "openai", "--model", "gpt-6.2-sol", "--by", "lead", "--fallback-reason", r, "--expected-revision", rev())[0]
        for r in role_policy.FALLBACK_REASONS
    ]
    after_bytes = board_path.read_bytes()
    check(
        "orchestration: rework rejects no-reason, user_override, and all 3 fallback reasons to GPT with exit 4 and no write",
        c_no_reason == 4 and c_bad_reason == 4 and gpt_codes == [4, 4, 4] and before_bytes == after_bytes,
        f"codes={(c_no_reason, c_bad_reason, gpt_codes)}",
    )

    # Same owner continuation on rework allowed without fallback_history
    c_same, st_same = call("pin", "--node", "w1", "--lane", "gemini", "--provider", "google", "--model", "gemini-4-carbon-high", "--by", "lead", "--expected-revision", rev())
    w1_same = next(n for n in st_same["task"]["nodes"] if n["id"] == "w1")
    check(
        "orchestration: same-owner continuation on rework succeeds without fabricating fallback_history",
        c_same == 0 and "fallback_history" not in w1_same,
        repr(w1_same),
    )

    # Valid fallback reassignment to DeepSeek writes fallback_history and preserves original_producer
    c_fb, st_fb = call("pin", "--node", "w1", "--lane", "dsh", "--provider", "deepseek-account", "--model", "deepseek-flash", "--by", "lead", "--fallback-reason", "unavailable", "--note", "gemini quota out", "--expected-revision", rev())
    w1_fb = next(n for n in st_fb["task"]["nodes"] if n["id"] == "w1")
    fb_hist = w1_fb.get("fallback_history") or []
    check(
        "orchestration: valid fallback reassignment to DeepSeek records fallback_history and original_producer",
        c_fb == 0
        and len(fb_hist) == 1
        and fb_hist[0]["reason"] == "unavailable"
        and fb_hist[0]["from_owner"] == "gemini"
        and fb_hist[0]["to_owner"] == "deepseek"
        and w1_fb.get("original_producer", {}).get("lane") == "gemini"
        and st_fb["task"]["chain"] == "ok",
        repr(w1_fb),
    )

    # Legacy board compatibility check (no fallback_history/original_producer)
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
    loaded_legacy = orchestration.load_board(str(proj), "t-legacy")
    snap_legacy = orchestration.snapshot(loaded_legacy, legacy_receipts)
    # apply_op direct call works with legacy board
    updated_legacy = orchestration.apply_op(
        "assign",
        str(proj),
        "t-legacy",
        expected_revision=3,
        receipts=legacy_receipts,
        node="w1",
        lane="gemini",
        provider="google",
        model="gemini-4-hydrogen-medium",
        fallback_reason="repeated_failure",
    )
    check(
        "orchestration: legacy board loads, snapshots, and accepts apply_op fallback reassignment",
        snap_legacy["chain"] == "ok" and updated_legacy["nodes"][0]["fallback_history"][0]["reason"] == "repeated_failure",
    )


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="hotpatch_selftest_"))
    try:
        test_agent_sessions(work)
        test_gpt_helpers(work)
        test_gemini_helpers(work)
        test_role_policy_and_orchestration(work)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    failed = sum(1 for _, ok, _ in RESULTS if not ok)
    print(f"SUMMARY: passed={passed} failed={failed} total={len(RESULTS)}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { mkdtemp, rm } from 'node:fs/promises'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { WorkflowBridge } from '../lib/workflow.js'
import { buildCoordinationTool } from '../lib/tools.js'

const root = path.dirname(path.dirname(fileURLToPath(import.meta.url)))

function runPy(script, extraEnv = {}) {
  const res = spawnSync('python', ['-c', script], {
    cwd: root,
    encoding: 'utf8',
    env: { ...process.env, PYTHONUTF8: '1', ...extraEnv },
  })
  if (res.status !== 0) {
    throw new Error(`Python failed (exit ${res.status}):\nSTDOUT:\n${res.stdout}\nSTDERR:\n${res.stderr}`)
  }
  const lines = String(res.stdout || '').trim().split(/\r?\n/).filter(Boolean)
  return JSON.parse(lines[lines.length - 1])
}

test('WP6-3: 5 crash windows, list delay/disconnect, and termination proof gating', async () => {
  const tmp = await mkdtemp(path.join(os.tmpdir(), 'mmc-v342-win-'))
  try {
    const out = runPy(`
import hashlib, json, os, sys
sys.path.insert(0, os.path.join(os.getcwd(), "scripts"))
import recovery, run_gemini

proj = ${JSON.stringify(tmp)}

# Window 1a: claimed + no remote handle -> never_sent, safe to archive & supersede
intent_1a = {
    "schema": 1,
    "intent_id": "I-1a",
    "task_id": "t1",
    "node_id": "n1a",
    "attempt": 1,
    "owner": "gemini",
    "lane": "gemini",
    "model": "gemini-4-hydrogen-medium",
    "request_id": "R-1a-1",
    "binding_nonce": "nonce-1a-1",
    "phase": "claimed",
    "remote_session_id": None,
    "submitted_attempt": False,
}
recovery._atomic_write_json(run_gemini.intent_file_path(proj, "t1", "n1a"), intent_1a)
c1a = recovery.classify_intent_state(intent_1a)
assert c1a["classification"] == "never_sent"
assert c1a["termination_proof"] == "never_sent"

new_1a = recovery.archive_and_supersede_intent(
    proj, "t1", "n1a",
    owner="gemini",
    new_request_id="R-1a-2",
    new_nonce="nonce-1a-2",
    new_attempt=2,
    resolved_model="gemini-4-hydrogen-medium",
)
assert new_1a["supersedes_request_id"] == "R-1a-1"
assert new_1a["supersession_proof"] == "never_sent"
assert os.path.isfile(run_gemini.intent_history_path(proj, "t1", "R-1a-1"))

# Window 1b (Gemini list delay / not found & disconnect): MUST block, MUST NOT archive/supersede
intent_1b = {
    "schema": 1,
    "intent_id": "I-1b",
    "task_id": "t1",
    "node_id": "n1b",
    "attempt": 1,
    "owner": "gemini",
    "lane": "gemini",
    "model": "gemini-4-hydrogen-medium",
    "request_id": "R-1b-1",
    "binding_nonce": "nonce-1b-1",
    "phase": "submitting",
    "remote_session_id": None,
    "submitted_attempt": True,
}
recovery._atomic_write_json(run_gemini.intent_file_path(proj, "t1", "n1b"), intent_1b)

c1b_delay = recovery._reconcile_gemini_intent(
    dict(intent_1b),
    runtime={"url": "http://127.0.0.1:1"},
    find_by_nonce_fn=lambda rt, nonce, client=None: {"found": False},
)
assert c1b_delay["classification"] == "blocked"
assert c1b_delay["code"] == "ambiguous_submission"

def _raise_disconnect(*a, **kw):
    raise ConnectionError("hub disconnected")

c1b_disc = recovery._reconcile_gemini_intent(
    dict(intent_1b),
    runtime={"url": "http://127.0.0.1:1"},
    find_by_nonce_fn=_raise_disconnect,
)
assert c1b_disc["classification"] == "blocked"
assert c1b_disc["code"] == "reconcile_error"

blocked_1b_archive = False
try:
    recovery.archive_and_supersede_intent(
        proj, "t1", "n1b",
        owner="gemini",
        new_request_id="R-1b-2",
        new_nonce="nonce-1b-2",
        new_attempt=2,
        resolved_model="gemini-4-hydrogen-medium",
        reconcile_fn=lambda ex: c1b_delay,
    )
except recovery.RecoveryError as exc:
    blocked_1b_archive = (exc.code == "ambiguous_submission")
assert blocked_1b_archive
assert not os.path.isfile(run_gemini.intent_history_path(proj, "t1", "R-1b-1"))

# Window 1b (GPT rollout lookup timeout with no matching record): MUST stay blocked, never never_sent
intent_gpt_1b = {
    "schema": 1,
    "intent_id": "I-gpt-1b",
    "task_id": "t1",
    "node_id": "r1b",
    "attempt": 1,
    "owner": "gpt",
    "lane": "gpt",
    "model": "gpt-5.4",
    "request_id": "R-gpt-1b",
    "binding_nonce": "nonce-gpt-1b",
    "phase": "submitting",
    "remote_session_id": None,
    "submitted_attempt": True,
}
c_gpt_1b = recovery._reconcile_gpt_intent(
    dict(intent_gpt_1b),
    find_rollout_by_nonce_fn=lambda nonce, request_id=None, timeout=0.0: {"found": False},
    is_pid_alive_fn=lambda pid: False,
)
assert c_gpt_1b["classification"] == "blocked"
assert c_gpt_1b["code"] == "ambiguous_submission"

# Window 2: submitting + no handle, but nonce lookup recovers unique conversation -> dispatched & running
intent_w2 = dict(intent_1b, intent_id="I-2", node_id="n2", request_id="R-2-1", binding_nonce="nonce-2-1")
c2 = recovery._reconcile_gemini_intent(
    intent_w2,
    runtime={"url": "http://127.0.0.1:1"},
    find_by_nonce_fn=lambda rt, nonce, client=None: {
        "found": True,
        "conversation_id": "conv-recovered-2",
        "request_id": "R-2-1",
    },
    inspect_fn=lambda rt, client, cid, nonce=None: {
        "run_state": "RUN_STATE_RUNNING",
        "nonce_matched": True,
        "request_id": "R-2-1",
        "transcript_ready": False,
    },
)
assert c2["classification"] == "running"
assert c2["recovered_session_id"] == "conv-recovered-2"
assert c2["intent_updated"] is True
assert intent_w2["remote_session_id"] == "conv-recovered-2"
assert intent_w2["phase"] == "dispatched"

# Window 3: active/cancelling/incomplete/RPC error must block archive_and_supersede_intent even in rework
for state_payload, expected_code in [
    ({"run_state": "RUN_STATE_RUNNING", "nonce_matched": True, "request_id": "R-3", "transcript_ready": False}, "remote_still_active"),
    ({"run_state": "RUN_STATE_CANCELLING", "nonce_matched": True, "request_id": "R-3", "transcript_ready": False}, "cancel_in_progress"),
    ({"run_state": "RUN_STATE_IDLE", "nonce_matched": True, "request_id": "R-3", "transcript_ready": False}, "transcript_incomplete"),
]:
    ex3 = {
        "schema": 1, "intent_id": "I-3", "task_id": "t1", "node_id": "n3", "attempt": 1,
        "owner": "gemini", "request_id": "R-3", "binding_nonce": "nonce-3",
        "phase": "dispatched", "remote_session_id": "conv-3",
    }
    res3 = recovery._reconcile_gemini_intent(
        ex3, runtime={"url": "http://127.0.0.1:1"},
        inspect_fn=lambda rt, client, cid, nonce=None, sp=state_payload: sp,
    )
    assert res3["classification"] in ("running", "blocked")
    assert res3["termination_proof"] is None
    assert res3["code"] == expected_code

# Confirmed cancellation (RUN_STATE_CANCELLED) -> remote_cancelled_confirmed allows archive & supersede
ex3_cancel = {
    "schema": 1, "intent_id": "I-3c", "task_id": "t1", "node_id": "n3c", "attempt": 1,
    "owner": "gemini", "request_id": "R-3c-1", "binding_nonce": "nonce-3c-1",
    "phase": "dispatched", "remote_session_id": "conv-3c",
}
recovery._atomic_write_json(run_gemini.intent_file_path(proj, "t1", "n3c"), ex3_cancel)
res3_cancel = recovery._reconcile_gemini_intent(
    ex3_cancel, runtime={"url": "http://127.0.0.1:1"},
    inspect_fn=lambda rt, client, cid, nonce=None: {
        "run_state": "RUN_STATE_CANCELLED", "nonce_matched": True, "request_id": "R-3c-1", "transcript_ready": False
    },
)
assert res3_cancel["termination_proof"] == "remote_cancelled_confirmed"
sup_3c = recovery.archive_and_supersede_intent(
    proj, "t1", "n3c",
    owner="gemini",
    new_request_id="R-3c-2",
    new_nonce="nonce-3c-2",
    new_attempt=2,
    resolved_model="gemini-4-hydrogen-medium",
    reconcile_fn=lambda ex: res3_cancel,
)
assert sup_3c["supersedes_request_id"] == "R-3c-1"
assert sup_3c["supersession_proof"] == "remote_cancelled_confirmed"

print(json.dumps({"ok": True}))
`)
    assert.equal(out.ok, true)
  } finally {
    await rm(tmp, { recursive: true, force: true })
  }
})

test('WP6-3: GPT rollout_offset ignores old turns on reused thread and recognizes bound new turn', async () => {
  const tmp = await mkdtemp(path.join(os.tmpdir(), 'mmc-v342-gpt-'))
  try {
    const out = runPy(`
import hashlib, json, os, sys
sys.path.insert(0, os.path.join(os.getcwd(), "scripts"))
import recovery

proj = ${JSON.stringify(tmp)}
rpath = os.path.join(proj, "rollout-thread-1.jsonl")

# Write an old completed turn BEFORE rollout_offset
old_lines = [
    json.dumps({"type": "session_meta", "payload": {"id": "thread-1"}}),
    json.dumps({"type": "event_msg", "payload": {"type": "user_message", "text": "old turn nonce=old-nonce-1 request_id=R-old"}}),
    json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-old"}}),
]
with open(rpath, "w", encoding="utf-8") as fh:
    for line in old_lines:
        fh.write(line + "\\n")

offset = os.path.getsize(rpath)

# Append a NEW turn starting at offset, NOT YET completed
with open(rpath, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"type": "event_msg", "payload": {"type": "user_message", "text": "new turn <!-- MMC-CALL request_id=R-new nonce=new-nonce-2 -->"}}) + "\\n")

intent_gpt = {
    "schema": 1,
    "intent_id": "I-gpt-new",
    "task_id": "t1",
    "node_id": "r1",
    "attempt": 2,
    "owner": "gpt",
    "model": "gpt-5.4",
    "request_id": "R-new",
    "binding_nonce": "new-nonce-2",
    "phase": "dispatched",
    "remote_session_id": "thread-1",
    "rollout_path": rpath,
    "rollout_offset": offset,
    "submitted_attempt": True,
}

# Must NOT confuse old turn's turn_complete (< offset) with current turn
res_pending = recovery._reconcile_gpt_intent(dict(intent_gpt), is_pid_alive_fn=lambda pid: False)
assert res_pending["classification"] == "blocked", res_pending
assert res_pending["code"] == "remote_still_active", res_pending
assert res_pending["termination_proof"] is None

# Now append terminal task_complete for the new turn at >= offset
with open(rpath, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-new"}}) + "\\n")

res_done = recovery._reconcile_gpt_intent(dict(intent_gpt), is_pid_alive_fn=lambda pid: False)
assert res_done["classification"] == "completed", res_done
assert res_done["termination_proof"] == "remote_terminated", res_done

print(json.dumps({"ok": True, "offset": offset}))
`)
    assert.equal(out.ok, true)
  } finally {
    await rm(tmp, { recursive: true, force: true })
  }
})

test('WP6-3: Window 5 concurrency lock & idempotent skip, multi-level unlock, and last in-flight delayed continuation', async () => {
  const tmp = await mkdtemp(path.join(os.tmpdir(), 'mmc-v342-flow-'))
  try {
    const out = runPy(`
import hashlib, json, os, sys
sys.path.insert(0, os.path.join(os.getcwd(), "scripts"))
import orchestration, recovery, run_gemini

proj = ${JSON.stringify(tmp)}
os.makedirs(os.path.join(proj, "_work", "orchestration"), exist_ok=True)
os.makedirs(os.path.join(proj, "_work", "calls"), exist_ok=True)
os.makedirs(os.path.join(proj, "_work", "gates"), exist_ok=True)
with open(os.path.join(proj, "a.txt"), "wb") as fh:
    fh.write(b"artifact\\n")
a_sha = hashlib.sha256(b"artifact\\n").hexdigest()

# 1. Window 5: active recover.lock held by live PID -> returns locked (code=3)
lpath = recovery.recover_lock_path(proj)
os.makedirs(os.path.dirname(lpath), exist_ok=True)
recovery._atomic_write_json(lpath, {"pid": os.getpid(), "created_at": recovery._now_iso(), "host": "test"})
locked_res = recovery.recover_workflow(proj, lock_timeout=0.05)
assert locked_res["ok"] is False
assert locked_res["code"] == 3
assert locked_res["status"] == "locked"
assert locked_res["error_code"] == "already_in_progress", locked_res
os.remove(lpath)

# 2. Last in-flight node with NO downstream dependencies (unlocks == []):
#    Must return waiting_in_flight first, then collect & return completed on delayed finish.
board_last = {
    "schema": 1,
    "task_id": "t_last",
    "title": "last in-flight",
    "status": "running",
    "revision": 2,
    "delivery": {},
    "history": [],
    "review_policy": {},
    "created_at": "2026-12-29T00:00:00Z",
    "updated_at": "2026-12-29T00:00:00Z",
    "nodes": [
        {
            "id": "w1",
            "title": "work 1",
            "kind": "work",
            "status": "review",
            "attempt": 1,
            "depends_on": [],
            "assignee": {"agent": "gemini", "model": "gemini-4-hydrogen-medium", "source": "auto"},
            "result": {"request_id": "R-w1", "artifact": "a.txt", "artifact_sha256": a_sha},
            "delivery_check": {
                "schema": 1,
                "verdict": "pass",
                "checked_by": "deepseek",
                "checked_at": "2026-12-29T00:00:00Z",
                "confirmed_at": "2026-12-29T00:00:01Z",
                "supervisor_session": "sup-1",
                "task_id": "t_last",
                "node_id": "w1",
                "attempt": 1,
                "request_id": "R-dc-1",
                "artifact": "a.txt",
                "artifact_sha256": a_sha,
                "commit": "0000000",
                "evidence_id": "a.txt",
                "evidence_sha256": a_sha,
                "checks": {
                    "task_completed": True,
                    "artifacts_complete": True,
                    "basic_requirements_covered": True,
                    "verification_evidence_submitted": True,
                },
            },
        },
        {
            "id": "r_final",
            "title": "final review",
            "kind": "review",
            "reviews": "w1",
            "status": "running",
            "attempt": 1,
            "depends_on": ["w1"],
            "assignee": {"agent": "gpt", "model": "gpt-5.4", "source": "auto"},
        },
    ],
}
orchestration.write_board(proj, board_last)
recovery._atomic_write_json(
    run_gemini.intent_file_path(proj, "t_last", "r_final"),
    {
        "schema": 1,
        "intent_id": "I-rfinal",
        "task_id": "t_last",
        "node_id": "r_final",
        "attempt": 1,
        "owner": "gpt",
        "model": "gpt-5.4",
        "request_id": "R-rfinal",
        "binding_nonce": "nonce-rfinal",
        "phase": "dispatched",
        "remote_session_id": "thread-final",
        "rollout_offset": 0,
        "submitted_attempt": True,
    },
)

# First recover call while r_final is still running -> waiting_in_flight (NOT completed/blocked)
w_res1 = recovery.recover_workflow(
    proj,
    task="t_last",
    reconcile_fn=lambda node, intent: {
        "classification": "running",
        "termination_proof": None,
        "recovered_session_id": "thread-final",
        "recovered_rollout_path": None,
        "code": "remote_still_active",
        "reason": "still running",
        "intent_updated": False,
    },
)
assert w_res1["status"] == "waiting_in_flight", w_res1
assert len(w_res1["in_flight_nodes"]) == 1
assert w_res1["in_flight_nodes"][0]["node_id"] == "r_final"
assert w_res1["in_flight_nodes"][0]["unlocks"] == []

# Delayed completion of r_final -> second recover call collects & marks board completed
def _collect_final(board, node, intent):
    b = orchestration.load_board(proj, "t_last")
    for n in b["nodes"]:
        if n["id"] == "w1":
            n["status"] = "done"
        elif n["id"] == "r_final":
            n["status"] = "done"
            n["review"] = {"request_id": "R-rfinal", "verdict": "pass", "attempt": 1}
            n["result"] = {"request_id": "R-rfinal", "verdict": "pass"}
    b["status"] = "delivered"
    b["revision"] = int(b.get("revision", 1)) + 1
    orchestration.write_board(proj, b)
    return {"collected": True, "request_id": "R-rfinal"}

w_res2 = recovery.recover_workflow(
    proj,
    task="t_last",
    reconcile_fn=lambda node, intent: {
        "classification": "completed",
        "termination_proof": "remote_terminated",
        "recovered_session_id": "thread-final",
        "recovered_rollout_path": None,
        "code": None,
        "reason": None,
        "intent_updated": False,
    },
    collect_fn=_collect_final,
)
assert w_res2["status"] in ("progressed", "completed"), w_res2
assert any(x["node_id"] == "r_final" and x["result"] == "collected" for x in w_res2["actions"]["waited"])

# Repeated recover after completion -> skips done nodes & returns completed
w_res3 = recovery.recover_workflow(proj, task="t_last")
assert w_res3["status"] == "completed", w_res3
assert len(w_res3["actions"]["skipped"]) == 2

# 3. Multi-level unlocking + needs_delivery_check + L1 authority block
board_multi = {
    "schema": 1,
    "task_id": "t_multi",
    "title": "multi-level",
    "status": "running",
    "revision": 1,
    "delivery": {},
    "history": [],
    "review_policy": {},
    "created_at": "2026-12-29T00:00:00Z",
    "updated_at": "2026-12-29T00:00:00Z",
    "nodes": [
        {
            "id": "w_review",
            "title": "needs delivery check",
            "kind": "work",
            "status": "review",
            "attempt": 1,
            "depends_on": [],
            "assignee": {"agent": "gemini", "model": "gemini-4-hydrogen-medium", "source": "auto"},
            "result": {"request_id": "R-wr", "artifact": "out.txt"},
        },
        {
            "id": "r_after",
            "title": "review after delivery check",
            "kind": "review",
            "reviews": "w_review",
            "status": "pending",
            "attempt": 1,
            "depends_on": ["w_review"],
            "assignee": {"agent": "gpt", "model": "gpt-5.4", "source": "auto"},
        },
        {
            "id": "w_l1",
            "title": "needs L1 authority",
            "kind": "work",
            "status": "ready",
            "attempt": 1,
            "depends_on": [],
            "assignee": {"agent": "gemini", "model": "gemini-4-hydrogen-medium", "source": "auto"},
        },
    ],
}
orchestration.write_board(proj, board_multi)
m_res = recovery.recover_workflow(
    proj,
    task="t_multi",
    authority_fn=lambda node: (False, "authority_l1_required", "L1 approval required") if node["id"] == "w_l1" else (True, None, None),
)
assert m_res["status"] == "needs_delivery_check", m_res
assert any(c["node_id"] == "w_review" for c in m_res["pending_checks"])
assert any(b["node_id"] == "w_l1" and b["code"] == "authority_l1_required" for b in m_res["actions"]["blocked"])

print(json.dumps({"ok": True}))
`)
    assert.equal(out.ok, true)
  } finally {
    await rm(tmp, { recursive: true, force: true })
  }
})

test('WP6-3: Trusted checkpoint attribution & complete scope verification (HEAD, intermediate commits, ignored paths)', async () => {
  const tmp = await mkdtemp(path.join(os.tmpdir(), 'mmc-v342-scope-'))
  try {
    const out = runPy(`
import hashlib, json, os, subprocess, sys
sys.path.insert(0, os.path.join(os.getcwd(), "scripts"))
import recovery, run_gemini

repo = ${JSON.stringify(tmp)}
def git(*args):
    cp = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True)
    return cp.stdout.strip()

git("init")
git("config", "user.email", "test@example.com")
git("config", "user.name", "Test User")
with open(os.path.join(repo, ".gitignore"), "w", encoding="utf-8") as fh:
    fh.write("_work/\\n")
with open(os.path.join(repo, "allowed.txt"), "w", encoding="utf-8") as fh:
    fh.write("v1\\n")
with open(os.path.join(repo, "protected.txt"), "w", encoding="utf-8") as fh:
    fh.write("keep\\n")
git("add", ".gitignore", "allowed.txt", "protected.txt")
git("commit", "-m", "init")
base_head = git("rev-parse", "HEAD")

# Partial work on allowed.txt with trusted checkpoint
allowed_path = os.path.join(repo, "allowed.txt")
with open(allowed_path, "wb") as fh:
    fh.write(b"v2-partial\\n")
partial_sha = hashlib.sha256(b"v2-partial\\n").hexdigest()

intent = {
    "schema": 1,
    "intent_id": "I-scope",
    "task_id": "t_scope",
    "node_id": "w_scope",
    "attempt": 1,
    "owner": "gemini",
    "phase": "interrupted",
    "base_head": base_head,
    "allowed_paths": [allowed_path],
    "checkpoint_files": {"allowed.txt": partial_sha},
}

# (a) Valid trusted checkpoint passes
ok_cp, probs_cp, _ = recovery.verify_gemini_checkpoint_and_workspace(repo, intent, cwd=repo)
assert ok_cp is True, probs_cp

# (b) External modification on same path -> rejected
with open(allowed_path, "w", encoding="utf-8") as fh:
    fh.write("external-edit\\n")
ok_ext, probs_ext, _ = recovery.verify_gemini_checkpoint_and_workspace(repo, intent, cwd=repo)
assert ok_ext is False
assert any("external_modification" in p for p in probs_ext), probs_ext

# (c) Missing trusted checkpoint -> rejected
intent_no_cp = dict(intent, checkpoint_files={})
ok_nocp, probs_nocp, _ = recovery.verify_gemini_checkpoint_and_workspace(repo, intent_no_cp, cwd=repo)
assert ok_nocp is False
assert any("missing_trusted_checkpoint" in p for p in probs_nocp), probs_nocp

# Restore allowed.txt for complete scope tests
with open(allowed_path, "w", encoding="utf-8") as fh:
    fh.write("v1\\n")

os.makedirs(os.path.join(repo, "_work", "secret"), exist_ok=True)
with open(os.path.join(repo, "_work", "secret", "data.txt"), "w", encoding="utf-8") as fh:
    fh.write("orig\\n")

pre_snap = run_gemini.capture_workspace_snapshot(repo)

# (d) Commit without commit authorization -> rejected
with open(allowed_path, "w", encoding="utf-8") as fh:
    fh.write("v2-committed\\n")
git("add", "allowed.txt")
git("commit", "-m", "unauthorized commit")
post_snap_head = run_gemini.capture_workspace_snapshot(repo)
viol_head, _ = run_gemini.verify_complete_scope(repo, pre_snap, post_snap_head, [allowed_path], allow_commit=False)
assert any("head_moved_without_commit_authorization" in v for v in viol_head), viol_head

# (e) With allow_commit=True: intermediate commit modifies protected.txt, next commit reverts it (final tree looks clean)
with open(os.path.join(repo, "protected.txt"), "w", encoding="utf-8") as fh:
    fh.write("tampered\\n")
git("add", "protected.txt")
git("commit", "-m", "intermediate out-of-scope")
with open(os.path.join(repo, "protected.txt"), "w", encoding="utf-8") as fh:
    fh.write("keep\\n")
git("add", "protected.txt")
git("commit", "-m", "revert out-of-scope")
post_snap_inter = run_gemini.capture_workspace_snapshot(repo)
viol_inter, _ = run_gemini.verify_complete_scope(repo, pre_snap, post_snap_inter, [allowed_path], allow_commit=True)
assert any("protected.txt" in v for v in viol_inter), viol_inter

# (f) Ignored path modification outside allowed_paths -> rejected
git("reset", "--hard", base_head)
pre_snap2 = run_gemini.capture_workspace_snapshot(repo)
with open(os.path.join(repo, "_work", "secret", "data.txt"), "w", encoding="utf-8") as fh:
    fh.write("modified-ignored\\n")
post_snap_ign = run_gemini.capture_workspace_snapshot(repo)
viol_ign, _ = run_gemini.verify_complete_scope(repo, pre_snap2, post_snap_ign, [allowed_path], allow_commit=False)
assert any(v.startswith("ignored:") for v in viol_ign), viol_ign

# (g) Clean in-scope edit passes
with open(os.path.join(repo, "_work", "secret", "data.txt"), "w", encoding="utf-8") as fh:
    fh.write("orig\\n")
with open(allowed_path, "w", encoding="utf-8") as fh:
    fh.write("v3-clean\\n")
post_snap_ok = run_gemini.capture_workspace_snapshot(repo)
viol_ok, receipt_ok = run_gemini.verify_complete_scope(repo, pre_snap2, post_snap_ok, [allowed_path], allow_commit=False)
assert viol_ok == [], viol_ok
assert receipt_ok["ok"] is True

print(json.dumps({"ok": True}))
`)
    assert.equal(out.ok, true)
  } finally {
    await rm(tmp, { recursive: true, force: true })
  }
})

test('WP6-3: WorkflowBridge.runRecover & coordination tool op=recover bridge to scripts/recovery.py', async () => {
  const tmp = await mkdtemp(path.join(os.tmpdir(), 'mmc-v342-bridge-'))
  try {
    const engine = {
      spawn: async (argv, options) => {
        const res = spawnSync('python', argv, {
          cwd: options?.cwd || root,
          encoding: 'utf8',
          env: { ...process.env, PYTHONUTF8: '1' },
        })
        return {
          ok: res.status === 0,
          code: String(res.status ?? 1),
          stdout: res.stdout || '',
          stderr: res.stderr || '',
        }
      },
    }
    const bridge = new WorkflowBridge({
      engine,
      root,
      projectRoot: tmp,
    })
    const res = await bridge.runRecover({ project: tmp })
    assert.equal(res.ok, true)
    assert.equal(res.op, 'recover')
    assert.equal(res.status, 'completed')
    assert.deepEqual(res.recovered_tasks, [])

    const tool = buildCoordinationTool({
      deps: {
        state: {
          available: () => true,
          isAcked: () => true,
        },
        contract: { ok: true, hash: 'a'.repeat(64) },
        logs: { record: async () => {} },
        workflow: bridge,
      },
    })
    assert.ok(tool.parameters.properties.op.enum.includes('recover'))
    const toolRes = await tool.execute({ action: 'workflow', op: 'recover', project: tmp }, { agent: { session: { id: 'sup-1' } } })
    assert.equal(toolRes.ok, true)
    const parsedTool = JSON.parse(toolRes.result)
    assert.equal(parsedTool.op, 'recover')
    assert.equal(parsedTool.status, 'completed')
  } finally {
    await rm(tmp, { recursive: true, force: true })
  }
})

test('WP6-3: V342-R3-01 immutable review dispatch inputs & rollout turn isolation', async () => {
  const tmp = await mkdtemp(path.join(os.tmpdir(), 'mmc-v342-r301-'))
  try {
    const out = runPy(`
import hashlib, json, os, sys
sys.path.insert(0, os.path.join(os.getcwd(), "scripts"))
import orchestration, recovery, run_gpt

proj = ${JSON.stringify(tmp)}
os.makedirs(os.path.join(proj, "_work", "orchestration"), exist_ok=True)
os.makedirs(os.path.join(proj, "_work", "calls"), exist_ok=True)
os.makedirs(os.path.join(proj, "_work", "review", "R-rev-1"), exist_ok=True)

art_path = os.path.join(proj, "artifact.txt")
with open(art_path, "wb") as fh:
    fh.write(b"producer output v1\\n")
art_sha = hashlib.sha256(b"producer output v1\\n").hexdigest()

env_path = os.path.join(proj, "_work", "review", "R-rev-1", "envelope.yaml")
schema_path = os.path.join(proj, "_work", "review", "R-rev-1", "schema.json")
res_path = os.path.join(proj, "_work", "review", "R-rev-1", "result.json")
calls_dir = os.path.join(proj, "_work", "calls")
call_json = os.path.join(calls_dir, "R-rev-1.json")
call_binding = os.path.join(calls_dir, "R-rev-1.binding.json")

env_text = (
    "envelope_version: 1\\n"
    "request_id: R-rev-1\\n"
    "milestone: M1\\n"
    "board_task: t_r3_01\\n"
    "board_node: W1\\n"
    "attempt: 1\\n"
    "produce_request_id: R-prod-1\\n"
    "artifact: artifact.txt\\n"
    f"version_hash: {art_sha}\\n"
    "evidence_id: artifact.txt\\n"
    f"evidence_sha256: {art_sha}\\n"
    "units: []\\n"
)
with open(env_path, "w", encoding="utf-8") as fh:
    fh.write(env_text)

schema_obj = {
    "type": "object",
    "required": ["request_id", "verdict", "artifact_hash"],
    "properties": {
        "request_id": {"type": "string"},
        "verdict": {"type": "string"},
        "artifact_hash": {"type": "string"},
    },
}
schema_text = json.dumps(schema_obj, indent=2) + "\\n"
with open(schema_path, "w", encoding="utf-8") as fh:
    fh.write(schema_text)

valid_payload = json.dumps({
    "request_id": "R-rev-1",
    "verdict": "pass",
    "artifact_hash": art_sha,
})

board = {
    "schema": 1,
    "task_id": "t_r3_01",
    "title": "r3-01 test",
    "status": "running",
    "revision": 1,
    "delivery": {},
    "history": [],
    "review_policy": {},
    "created_at": "2026-12-30T00:00:00Z",
    "updated_at": "2026-12-30T00:00:00Z",
    "nodes": [
        {
            "id": "W1",
            "title": "work 1",
            "kind": "work",
            "status": "review",
            "attempt": 1,
            "depends_on": [],
            "assignee": {"agent": "gemini", "model": "gemini-4-hydrogen-medium", "source": "auto"},
            "result": {"request_id": "R-prod-1", "produce_request_id": "R-prod-1", "artifact": "artifact.txt", "artifact_sha256": art_sha},
            "delivery_check": {
                "schema": 1,
                "verdict": "pass",
                "checked_by": "deepseek",
                "checked_at": "2026-12-30T00:00:00Z",
                "confirmed_at": "2026-12-30T00:00:01Z",
                "supervisor_session": "sup-1",
                "task_id": "t_r3_01",
                "node_id": "W1",
                "attempt": 1,
                "request_id": "R-dc-1",
                "artifact": "artifact.txt",
                "artifact_sha256": art_sha,
                "commit": "0000000",
                "evidence_id": "artifact.txt",
                "evidence_sha256": art_sha,
                "checks": {
                    "task_completed": True,
                    "artifacts_complete": True,
                    "basic_requirements_covered": True,
                    "verification_evidence_submitted": True,
                },
            },
        },
        {
            "id": "REV-W1",
            "title": "review W1",
            "kind": "review",
            "reviews": "W1",
            "status": "running",
            "attempt": 1,
            "depends_on": ["W1"],
            "milestone": "M1",
            "envelope_path": env_path,
            "schema_path": schema_path,
            "result_path": res_path,
            "assignee": {"agent": "gpt", "model": "gpt-6.2-sol", "effort": "medium", "source": "auto"},
        },
    ],
}
orchestration.write_board(proj, board)

# Build synthetic rollout: old turn (< offset) + bound turn (>= offset)
rpath = os.path.join(proj, "rollout-r301.jsonl")
with open(rpath, "w", encoding="utf-8") as fh:
    fh.write(json.dumps({"type": "session_meta", "payload": {"id": "thread-r301"}}) + "\\n")
    fh.write(json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}}) + "\\n")
    fh.write(json.dumps({"type": "event_msg", "payload": {"type": "user_message", "text": "old <!-- MMC-CALL request_id=R-old nonce=nonce-old -->"}}) + "\\n")
    fh.write(json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": json.dumps({"request_id": "R-old", "verdict": "fail", "artifact_hash": art_sha})}}) + "\\n")
offset = os.path.getsize(rpath)

with open(rpath, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}}) + "\\n")
    fh.write(json.dumps({"type": "event_msg", "payload": {"type": "user_message", "text": "bound <!-- MMC-CALL request_id=R-rev-1 nonce=nonce-rev-1 -->"}}) + "\\n")
    fh.write(json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": valid_payload}}) + "\\n")

rev_node = board["nodes"][1]
intent_path = str(run_gpt.intent_file_path(proj, "t_r3_01", "REV-W1"))
intent_lock = str(run_gpt.intent_lock_path(proj, "t_r3_01", "REV-W1"))
intent = {
    "schema": 1,
    "intent_id": "I-rev-301",
    "task_id": "t_r3_01",
    "node_id": "REV-W1",
    "attempt": 1,
    "owner": "gpt",
    "model": "gpt-6.2-sol",
    "request_id": "R-rev-1",
    "binding_nonce": "nonce-rev-1",
    "phase": "dispatched",
    "remote_session_id": "thread-r301",
    "rollout_path": rpath,
    "rollout_offset": offset,
    "envelope_path": env_path,
    "schema_path": schema_path,
    "result_path": res_path,
    "milestone": "M1",
    "call_record_path": call_json,
    "submitted_attempt": True,
}
recovery._atomic_write_json(intent_path, intent)

def assert_no_published():
    assert not os.path.exists(res_path), "result_path must not be published on rejection"
    assert not os.path.exists(call_json), "call json must not be published on rejection"
    assert not os.path.exists(call_binding), "binding json must not be published on rejection"

# (a) Missing saved dispatch mapping -> rejected
res_missing, err_missing = recovery._materialize_gpt_review_call(proj, "t_r3_01", board, rev_node, intent, "R-rev-1", 1)
assert res_missing is None and err_missing["code"] == "evidence_invalid", err_missing
assert_no_published()

base_map = {
    "schema": 1,
    "task_id": "t_r3_01",
    "review_node_id": "REV-W1",
    "producer_node_id": "W1",
    "attempt": 1,
    "review_attempt": 1,
    "request_id": "R-rev-1",
    "produce_request_id": "R-prod-1",
    "expected_model": "gpt-6.2-sol",
    "milestone": "M1",
    "envelope_path": env_path,
    "envelope_sha256": recovery._sha256_file(env_path),
    "schema_path": schema_path,
    "schema_sha256": recovery._sha256_file(schema_path),
    "result_path": res_path,
    "calls_dir": calls_dir,
    "intent_key": "REV-W1",
    "intent_path": intent_path,
    "intent_lock_path": intent_lock,
}
mpath = recovery._review_dispatch_map_path(proj, "t_r3_01", "REV-W1")

# (b) Mismatched saved dispatch mapping fields -> rejected
for bad_patch in (
    {"review_node_id": "REV-OTHER"},
    {"producer_node_id": "W-OTHER"},
    {"request_id": "R-OTHER"},
    {"attempt": 99},
    {"intent_key": "W1"},
):
    bad_map = dict(base_map, **bad_patch)
    recovery._atomic_write_json(mpath, bad_map)
    r_bad, e_bad = recovery._materialize_gpt_review_call(proj, "t_r3_01", board, rev_node, intent, "R-rev-1", 1)
    assert r_bad is None and e_bad["code"] == "evidence_invalid", (bad_patch, e_bad)
    assert_no_published()

# (c) Immutable envelope_sha256 & schema_sha256 checks
recovery._atomic_write_json(mpath, base_map)

with open(env_path, "w", encoding="utf-8") as fh:
    fh.write(env_text + "# tampered\\n")
r_env, e_env = recovery._materialize_gpt_review_call(proj, "t_r3_01", board, rev_node, intent, "R-rev-1", 1)
assert r_env is None and e_env["code"] == "evidence_invalid" and "envelope_sha256" in e_env["reason"], e_env
assert_no_published()
with open(env_path, "w", encoding="utf-8") as fh:
    fh.write(env_text)

with open(schema_path, "w", encoding="utf-8") as fh:
    fh.write(schema_text + " ")
r_sch, e_sch = recovery._materialize_gpt_review_call(proj, "t_r3_01", board, rev_node, intent, "R-rev-1", 1)
assert r_sch is None and e_sch["code"] == "evidence_invalid" and "schema_sha256" in e_sch["reason"], e_sch
assert_no_published()
with open(schema_path, "w", encoding="utf-8") as fh:
    fh.write(schema_text)

# (d) Unchanged digests + clean bound turn -> selects only bound turn's payload & publishes
extracted, ext_err = recovery._extract_rollout_final_message(
    rpath, offset, expected_thread_id="thread-r301", expected_nonce="nonce-rev-1", expected_request_id="R-rev-1"
)
assert ext_err is None and json.loads(extracted)["request_id"] == "R-rev-1", (extracted, ext_err)
r_ok, e_ok = recovery._materialize_gpt_review_call(proj, "t_r3_01", board, rev_node, intent, "R-rev-1", 1)
assert e_ok is None and r_ok is not None, e_ok
assert os.path.isfile(res_path) and os.path.isfile(call_json) and os.path.isfile(call_binding)

# Clean published files, then append a later turn -> ambiguous/multiple turn boundaries rejected
for p in (res_path, call_json, call_binding):
    os.remove(p)

with open(rpath, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}}) + "\\n")
    fh.write(json.dumps({"type": "event_msg", "payload": {"type": "user_message", "text": "later <!-- MMC-CALL request_id=R-later nonce=nonce-later -->"}}) + "\\n")
    fh.write(json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": json.dumps({"request_id": "R-later", "verdict": "fail", "artifact_hash": art_sha})}}) + "\\n")

ext_multi, err_multi = recovery._extract_rollout_final_message(
    rpath, offset, expected_thread_id="thread-r301", expected_nonce="nonce-rev-1", expected_request_id="R-rev-1"
)
assert ext_multi is None and err_multi, (ext_multi, err_multi)
r_multi, e_multi = recovery._materialize_gpt_review_call(proj, "t_r3_01", board, rev_node, intent, "R-rev-1", 1)
assert r_multi is None and e_multi["code"] == "evidence_invalid", e_multi
assert_no_published()

# (e) Later-turn-only nonce: bound turn has wrong nonce, expected nonce only appears in later turn -> rejected
rpath_later = os.path.join(proj, "rollout-later-only.jsonl")
with open(rpath_later, "w", encoding="utf-8") as fh:
    fh.write(json.dumps({"type": "session_meta", "payload": {"id": "thread-later"}}) + "\\n")
    fh.write(json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}}) + "\\n")
    fh.write(json.dumps({"type": "event_msg", "payload": {"type": "user_message", "text": "first <!-- MMC-CALL request_id=R-rev-1 nonce=nonce-wrong -->"}}) + "\\n")
    fh.write(json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": valid_payload}}) + "\\n")

ext_wn, err_wn = recovery._extract_rollout_final_message(
    rpath_later, 0, expected_thread_id="thread-later", expected_nonce="nonce-rev-1", expected_request_id="R-rev-1"
)
assert ext_wn is None and "not found" in (err_wn or ""), (ext_wn, err_wn)

with open(rpath_later, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}}) + "\\n")
    fh.write(json.dumps({"type": "event_msg", "payload": {"type": "user_message", "text": "later <!-- MMC-CALL request_id=R-rev-1 nonce=nonce-rev-1 -->"}}) + "\\n")
    fh.write(json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": valid_payload}}) + "\\n")

intent_later = dict(intent, remote_session_id="thread-later", rollout_path=rpath_later, rollout_offset=0)
r_later, e_later = recovery._materialize_gpt_review_call(proj, "t_r3_01", board, rev_node, intent_later, "R-rev-1", 1)
assert r_later is None and e_later["code"] == "evidence_invalid", e_later
assert_no_published()

print(json.dumps({"ok": True}))
`)
    assert.equal(out.ok, true)
  } finally {
    await rm(tmp, { recursive: true, force: true })
  }
})

test('WP6-3: V342-R3-03 separate review intent key via _default_dispatch_runner and real run_gpt.py subprocess with stubbed model', async () => {
  const tmp = await mkdtemp(path.join(os.tmpdir(), 'mmc-v342-r303-'))
  try {
    const out = runPy(`
import hashlib, json, os, subprocess, sys
sys.path.insert(0, os.path.join(os.getcwd(), "scripts"))
import facts_pack, orchestration, recovery, run_gemini, run_gpt

proj = os.path.join(${JSON.stringify(tmp)}, "proj")
fake_home = os.path.join(${JSON.stringify(tmp)}, "home")
os.makedirs(os.path.join(proj, "_work", "orchestration"), exist_ok=True)
os.makedirs(os.path.join(proj, "_work", "calls"), exist_ok=True)
os.makedirs(os.path.join(proj, "_work", "prompts", "t_r3_03"), exist_ok=True)
os.makedirs(os.path.join(proj, "_work", "review", "R-rev-303"), exist_ok=True)
os.makedirs(fake_home, exist_ok=True)

fp_path = os.path.join(proj, "_work", "facts_pack.md")
with open(fp_path, "w", encoding="utf-8") as fh:
    fh.write(
        "# Facts pack — r3-03 test\\n\\n"
        "## budgets\\n\\n"
        "| key | value |\\n"
        "|---|---|\\n"
        "| review_calls | 2 per milestone |\\n"
        "| review_minutes | 30 min |\\n"
    )
facts_pack.freeze(fp_path, version=1)

art_path = os.path.join(proj, "artifact.txt")
with open(art_path, "wb") as fh:
    fh.write(b"gemini deliverable\\n")
art_sha = hashlib.sha256(b"gemini deliverable\\n").hexdigest()

# 1. Existing RECORDED Gemini producer intent at _work/dispatch/t_r3_03/W1.intent.json
gem_intent_path = str(run_gemini.intent_file_path(proj, "t_r3_03", "W1"))
gem_intent = {
    "schema": 1,
    "intent_id": "I-gem-W1",
    "task_id": "t_r3_03",
    "node_id": "W1",
    "attempt": 1,
    "owner": "gemini",
    "lane": "gemini",
    "model": "gemini-4-hydrogen-medium",
    "request_id": "R-prod-303",
    "binding_nonce": "nonce-prod-303",
    "phase": "recorded",
    "submitted_attempt": True,
}
recovery._atomic_write_json(gem_intent_path, gem_intent)
with open(gem_intent_path, "rb") as fh:
    gem_bytes_before = fh.read()
gem_sha_before = hashlib.sha256(gem_bytes_before).hexdigest()

prompt_path = os.path.join(proj, "_work", "prompts", "t_r3_03", "REV-W1.md")
with open(prompt_path, "w", encoding="utf-8") as fh:
    fh.write("Review W1 deliverable.\\n")

env_path = os.path.join(proj, "_work", "review", "R-rev-303", "envelope.yaml")
schema_path = os.path.join(proj, "_work", "review", "R-rev-303", "schema.json")
output_path = os.path.join(proj, "_work", "review", "R-rev-303", "output.json")
res_path = os.path.join(proj, "_work", "review", "R-rev-303", "result.json")
calls_dir = os.path.join(proj, "_work", "calls")

with open(env_path, "w", encoding="utf-8") as fh:
    fh.write(
        "envelope_version: 1\\n"
        "request_id: R-rev-303\\n"
        "milestone: M1\\n"
        "board_task: t_r3_03\\n"
        "board_node: W1\\n"
        "attempt: 1\\n"
        "produce_request_id: R-prod-303\\n"
        "artifact: artifact.txt\\n"
        f"version_hash: {art_sha}\\n"
        "evidence_id: artifact.txt\\n"
        f"evidence_sha256: {art_sha}\\n"
        "units: []\\n"
    )

with open(schema_path, "w", encoding="utf-8") as fh:
    json.dump({
        "type": "object",
        "required": ["request_id", "verdict", "artifact_hash"],
        "properties": {
            "request_id": {"type": "string"},
            "verdict": {"type": "string"},
            "artifact_hash": {"type": "string"},
        },
    }, fh, indent=2)

board = {
    "schema": 1,
    "task_id": "t_r3_03",
    "title": "r3-03 test",
    "status": "running",
    "revision": 1,
    "delivery": {},
    "history": [],
    "review_policy": {},
    "created_at": "2026-12-30T00:00:00Z",
    "updated_at": "2026-12-30T00:00:00Z",
    "nodes": [
        {
            "id": "W1",
            "title": "work 1",
            "kind": "work",
            "status": "review",
            "attempt": 1,
            "depends_on": [],
            "assignee": {"agent": "gemini", "model": "gemini-4-hydrogen-medium", "source": "auto"},
            "result": {"request_id": "R-prod-303", "produce_request_id": "R-prod-303", "artifact": "artifact.txt", "artifact_sha256": art_sha},
            "delivery_check": {
                "schema": 1,
                "verdict": "pass",
                "checked_by": "deepseek",
                "checked_at": "2026-12-30T00:00:00Z",
                "confirmed_at": "2026-12-30T00:00:01Z",
                "supervisor_session": "sup-1",
                "task_id": "t_r3_03",
                "node_id": "W1",
                "attempt": 1,
                "request_id": "R-dc-303",
                "artifact": "artifact.txt",
                "artifact_sha256": art_sha,
                "commit": "0000000",
                "evidence_id": "artifact.txt",
                "evidence_sha256": art_sha,
                "checks": {
                    "task_completed": True,
                    "artifacts_complete": True,
                    "basic_requirements_covered": True,
                    "verification_evidence_submitted": True,
                },
            },
        },
        {
            "id": "REV-W1",
            "title": "review W1",
            "kind": "review",
            "reviews": "W1",
            "status": "running",
            "attempt": 1,
            "depends_on": ["W1"],
            "milestone": "M1",
            "prompt_file": prompt_path,
            "envelope_path": env_path,
            "schema_path": schema_path,
            "result_path": res_path,
            "assignee": {"agent": "gpt", "model": "gpt-6.2-sol", "effort": "medium", "source": "auto"},
        },
    ],
}
orchestration.write_board(proj, board)

# 2. Verify _default_dispatch_runner / _build_gpt_review_runner_cmd passes --intent-key REV-W1
#    while keeping --node-id and --work-package as producer W1.
captured = {}
orig_launch = recovery._launch_runner_nonblocking
try:
    def _fake_launch(p, tid, node, owner, cmd, **kw):
        captured["owner"] = owner
        captured["cmd"] = list(cmd)
        return {"launched": True, "owner": owner, "cmd": list(cmd)}
    recovery._launch_runner_nonblocking = _fake_launch
    d_res = recovery._default_dispatch_runner(
        proj, "t_r3_03", board, board["nodes"][1], None, "_work/orchestration/t_r3_03.receipts.jsonl"
    )
finally:
    recovery._launch_runner_nonblocking = orig_launch

assert d_res.get("launched") is True, d_res
cmd = captured["cmd"]
def flag_val(flag):
    idx = cmd.index(flag)
    return cmd[idx + 1]

assert flag_val("--intent-key") == "REV-W1", cmd
assert flag_val("--node-id") == "W1", cmd
assert flag_val("--work-package") == "W1", cmd

rmap = recovery._load_review_dispatch_map(proj, "t_r3_03", "REV-W1")
assert rmap and rmap.get("intent_key") == "REV-W1" and rmap.get("producer_node_id") == "W1", rmap

# 3. Run real scripts/run_gpt.py main() in a subprocess with a stubbed codex child process
stub_codex_py = os.path.join(${JSON.stringify(tmp)}, "stub_codex.py")
with open(stub_codex_py, "w", encoding="utf-8") as fh:
    fh.write("""import json, os, re, sys
args = sys.argv[1:]
out_path = args[args.index("-o") + 1]
model = args[args.index("-m") + 1]
prompt = sys.stdin.read()
m_req = re.search(r"request_id=([A-Za-z0-9_.-]+)", prompt)
m_nonce = re.search(r"nonce=([A-Za-z0-9_.-]+)", prompt)
req_id = m_req.group(1) if m_req else "R-rev-303"
nonce = m_nonce.group(1) if m_nonce else "nonce-missing"
thread_id = "thread-stub-303"
art_sha = os.environ["STUB_ART_SHA"]

sessions_dir = os.path.join(os.path.expanduser("~"), ".codex", "sessions", "2026", "12", "30")
os.makedirs(sessions_dir, exist_ok=True)
rpath = os.path.join(sessions_dir, f"rollout-{thread_id}.jsonl")
payload = {"request_id": req_id, "verdict": "pass", "artifact_hash": art_sha}
with open(rpath, "w", encoding="utf-8") as rfh:
    rfh.write(json.dumps({"type": "session_meta", "payload": {"id": thread_id}}) + "\\\\n")
    rfh.write(json.dumps({"type": "turn_context", "payload": {"model": model}}) + "\\\\n")
    rfh.write(json.dumps({"type": "event_msg", "payload": {"type": "user_message", "text": f"<!-- MMC-CALL request_id={req_id} nonce={nonce} -->"}}) + "\\\\n")
    rfh.write(json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": json.dumps(payload)}}) + "\\\\n")

os.makedirs(os.path.dirname(out_path), exist_ok=True)
with open(out_path, "w", encoding="utf-8") as ofh:
    json.dump(payload, ofh)

print(json.dumps({"type": "thread.started", "thread_id": thread_id}), flush=True)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}), flush=True)
""")

wrapper_py = os.path.join(${JSON.stringify(tmp)}, "run_gpt_wrapper.py")
with open(wrapper_py, "w", encoding="utf-8") as fh:
    fh.write(
        "import os, sys\\n"
        f"sys.path.insert(0, {os.path.join(os.getcwd(), 'scripts')!r})\\n"
        "import run_gpt\\n"
        "run_gpt.resolve_codex = lambda: sys.executable\\n"
        "run_gpt.codex_version = lambda _p: 'codex-stub 1.0'\\n"
        "def _stub_build_cmd(codex, cwd, model, effort, sandbox, *, resume_thread_id=None, "
        "output_path=None, codex_schema=None, ephemeral=False, prompt=None, feed_prompt=False):\\n"
        f"    return [sys.executable, {stub_codex_py!r}, '-o', output_path, '-m', model]\\n"
        "run_gpt.build_codex_cmd = _stub_build_cmd\\n"
        "sys.exit(run_gpt.main())\\n"
    )

sub_env = dict(os.environ)
sub_env["USERPROFILE"] = fake_home
sub_env["HOME"] = fake_home
sub_env["STUB_ART_SHA"] = art_sha

proc = subprocess.run(
    [
        sys.executable, wrapper_py,
        "--prompt-file", prompt_path,
        "--cd", proj,
        "--role", "review",
        "--sandbox", "read-only",
        "--envelope", env_path,
        "--schema", schema_path,
        "--output", output_path,
        "--result-path", res_path,
        "--milestone", "M1",
        "--task-id", "t_r3_03",
        "--node-id", "W1",
        "--work-package", "W1",
        "--intent-key", "REV-W1",
        "--attempt", "1",
        "--request-id", "R-rev-303",
        "--produce-request-id", "R-prod-303",
        "--model", "gpt-6.2-sol",
        "--effort", "medium",
        "--calls-dir", calls_dir,
        "--no-ledger",
    ],
    cwd=proj,
    env=sub_env,
    capture_output=True,
    text=True,
)
assert proc.returncode == 0, f"run_gpt subprocess failed ({proc.returncode}):\\nSTDOUT:\\n{proc.stdout}\\nSTDERR:\\n{proc.stderr}"
assert "owner_mismatch" not in (proc.stdout + proc.stderr), proc.stderr

rev_intent_path = str(run_gpt.intent_file_path(proj, "t_r3_03", "REV-W1"))
assert os.path.isfile(rev_intent_path), f"missing GPT intent at {rev_intent_path}"
with open(rev_intent_path, encoding="utf-8") as fh:
    rev_intent = json.load(fh)
assert rev_intent["owner"] == "gpt", rev_intent
assert rev_intent["node_id"] == "REV-W1", rev_intent
assert rev_intent["request_id"] == "R-rev-303", rev_intent
assert rev_intent["phase"] == "recorded", rev_intent

with open(gem_intent_path, "rb") as fh:
    gem_bytes_after = fh.read()
assert gem_bytes_after == gem_bytes_before
assert hashlib.sha256(gem_bytes_after).hexdigest() == gem_sha_before

print(json.dumps({"ok": True}))
`)
    assert.equal(out.ok, true)
  } finally {
    await rm(tmp, { recursive: true, force: true })
  }
})

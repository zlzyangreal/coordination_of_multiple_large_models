import assert from 'node:assert/strict'
import { mkdtempSync, rmSync } from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

const root = path.dirname(path.dirname(fileURLToPath(import.meta.url)))
const pythonBin = process.env.PYTHON || 'python'

function runPyJson(script) {
  const result = spawnSync(pythonBin, ['-c', script], {
    cwd: root,
    encoding: 'utf8',
    env: { ...process.env, PYTHONUTF8: '1' },
  })
  assert.equal(result.status, 0, `${result.stdout}\n${result.stderr}`)
  const lines = String(result.stdout || '').trim().split(/\r?\n/).filter(Boolean)
  return JSON.parse(lines[lines.length - 1])
}

test('v3.4.2 Gemini lane, role policy and parent-rule self-test passes', () => {
  const result = spawnSync(pythonBin, ['scripts/selftest_gemini.py'], {
    cwd: root, encoding: 'utf8',
  })
  assert.equal(result.status, 0, `${result.stdout}\n${result.stderr}`)
  assert.match(result.stdout, /0 failed/)
})

test('plugin bundle verification passes (version, digest, 40-rule contract)', () => {
  const result = spawnSync(process.execPath, ['verify.mjs'], { cwd: root, encoding: 'utf8' })
  assert.equal(result.status, 0, `${result.stdout}\n${result.stderr}`)
  const out = JSON.parse(result.stdout)
  assert.equal(out.ok, true)
  assert.equal(out.version, '3.4.2')
  assert.equal(out.contract?.ruleCount, 40)
})

test('v3.4.2 Gemini background launch and status fail closed and report reuse_supported=false', () => {
  const tmp = mkdtempSync(path.join(os.tmpdir(), 'mmc-gemini-bg-'))
  try {
    const out = runPyJson(`
import json, os, sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.getcwd(), "scripts"))
import antigravity_local as ag

with mock.patch.object(ag, "discover_runtime", side_effect=ag.AntigravityError("not_running", "offline")):
    offline_status = ag.status_summary(nonce="nonce-test")

cold_root = Path(${JSON.stringify(tmp)}) / "cold"
(cold_root / "daemon").mkdir(parents=True, exist_ok=True)
ag_exe = Path(${JSON.stringify(tmp)}) / "Antigravity.exe"
ag_exe.write_text("stub", encoding="utf-8")

no_launch_code = None
with mock.patch.object(ag, "find_antigravity_executable", return_value=str(ag_exe)):
    try:
        ag.ensure_background_runtime(
            app_root=cold_root,
            timeout=0.5,
            poll_interval=0.05,
            no_auto_launch=True,
            egress_fn=lambda: {"ok": True, "country": "US", "region": "CA", "city": "LA"},
            process_lister=lambda: [],
            window_handles_fn=lambda pids: {},
        )
    except ag.AntigravityError as exc:
        no_launch_code = exc.code

cn_code = None
with mock.patch.object(ag, "find_antigravity_executable", return_value=str(ag_exe)):
    try:
        ag.ensure_background_runtime(
            app_root=cold_root,
            timeout=0.5,
            poll_interval=0.05,
            egress_fn=lambda: {"ok": True, "country": "CN", "region": "BJ", "city": "Beijing"},
            process_lister=lambda: [],
            window_handles_fn=lambda pids: {},
        )
    except ag.AntigravityError as exc:
        cn_code = exc.code

print(json.dumps({
    "offline_status": offline_status,
    "no_launch_code": no_launch_code,
    "cn_code": cn_code,
}))
`)
    assert.equal(out.offline_status.ok, false)
    assert.equal(out.offline_status.code, 'not_running')
    assert.equal(out.offline_status.reuse_supported, false)
    assert.ok(out.offline_status.reuse_limitation)
    assert.equal(out.no_launch_code, 'not_running')
    assert.equal(out.cn_code, 'location_cn')
  } finally {
    rmSync(tmp, { recursive: true, force: true })
  }
})

test('v3.4.2 Gemini role limits deny plan/review/plan-review and keep Gemini as sole producer', () => {
  for (const forbiddenRole of ['plan', 'review', 'plan-review']) {
    const res = spawnSync(
      pythonBin,
      ['scripts/run_gemini.py', '--role', forbiddenRole, '--prompt', 'hello'],
      { cwd: root, encoding: 'utf8' },
    )
    assert.equal(res.status, 2, `expected exit 2 for --role ${forbiddenRole}, got ${res.status}\n${res.stderr}`)
    assert.match(res.stderr, /policy_denied/)
  }

  const policy = runPyJson(`
import json, os, sys
sys.path.insert(0, os.path.join(os.getcwd(), "scripts"))
import model_config, role_policy, run_gemini

print(json.dumps({
    "gemini_produce": model_config.role_lane_allowed("produce", "gemini"),
    "dsh_produce": model_config.role_lane_allowed("produce", "dsh"),
    "codex_produce": model_config.role_lane_allowed("produce", "codex"),
    "produce_err": run_gemini.role_policy_problem("produce"),
    "probe_err": run_gemini.role_policy_problem("probe"),
    "plan_err": run_gemini.role_policy_problem("plan"),
    "dsh_remediate": role_policy.can_remediate("gemini", "dsh"),
    "gpt_remediate": role_policy.can_remediate("gemini", "gpt"),
}))
`)
  assert.equal(policy.gemini_produce, true)
  assert.equal(policy.dsh_produce, false)
  assert.equal(policy.codex_produce, false)
  assert.equal(policy.produce_err, null)
  assert.equal(policy.probe_err, null)
  assert.match(policy.plan_err, /policy_denied/)
  assert.equal(policy.dsh_remediate, false)
  assert.equal(policy.gpt_remediate, false)
})

test('v3.4.2 Gemini new session limits forbid session reuse even with an active session', () => {
  const tmp = mkdtempSync(path.join(os.tmpdir(), 'mmc-gemini-sess-'))
  try {
    const out = runPyJson(`
import json, os, sys
sys.path.insert(0, os.path.join(os.getcwd(), "scripts"))
import agent_sessions, antigravity_local as ag

proj = ${JSON.stringify(tmp)}
agent_sessions.update_session(
    proj,
    "gemini",
    request_id="R-prev-001",
    role="produce",
    requested_model="gemini-4-hydrogen-medium",
    resolved_model="gemini-4-hydrogen-medium",
    actual_model="gemini-4-hydrogen-medium",
    model_verified=True,
    effort="medium",
    workspace=proj,
    session_id="conv-prev-001",
    session_reused=False,
    new_session_reason="initial",
    status="ok",
    started_at="2026-12-30T00:00:00+08:00",
    finished_at="2026-12-30T00:01:00+08:00",
)
sel = agent_sessions.select_session(
    proj,
    "gemini",
    model="gemini-4-hydrogen-medium",
    effort="medium",
    workspace=proj,
)
print(json.dumps({
    "ag_reuse_supported": ag.REUSE_SUPPORTED,
    "spec_reuse_supported": agent_sessions.AGENT_SPECS["gemini"]["reuse_supported"],
    "mode": sel.mode,
    "session_id": sel.session_id,
    "reuse_supported": sel.reuse_supported,
    "session_mode": sel.session_mode,
    "new_session_reason": sel.new_session_reason,
    "previous_session_id": sel.previous_session_id,
    "reuse_limitation": sel.reuse_limitation,
}))
`)
    assert.equal(out.ag_reuse_supported, false)
    assert.equal(out.spec_reuse_supported, false)
    assert.equal(out.mode, 'new')
    assert.equal(out.session_id, null)
    assert.equal(out.reuse_supported, false)
    assert.equal(out.session_mode, 'new_conversation_with_context_capsule')
    assert.equal(out.new_session_reason, 'task_isolation')
    assert.equal(out.previous_session_id, 'conv-prev-001')
    assert.ok(out.reuse_limitation)
  } finally {
    rmSync(tmp, { recursive: true, force: true })
  }
})

import assert from 'node:assert/strict'
import { spawn as cpSpawn } from 'node:child_process'
import { cp, mkdir, mkdtemp, readdir, readFile, rm, appendFile, writeFile } from 'node:fs/promises'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import {
  PythonEngine,
  generateHighEntropyToken,
  sha256Hex,
  signProofPayload,
} from '../lib/engine.js'
import { runtimeDigest } from '../lib/paths.js'

const root = path.dirname(path.dirname(fileURLToPath(import.meta.url)))

test('a Python engine changed after hashing is refused before execution', async () => {
  const tmp = await mkdtemp(path.join(os.tmpdir(), 'mmc-engine-'))
  try {
    await cp(path.join(root, 'scripts'), path.join(tmp, 'scripts'), { recursive: true })
    await cp(path.join(root, 'assets'), path.join(tmp, 'assets'), { recursive: true })
    const hash = await runtimeDigest(tmp)
    await appendFile(path.join(tmp, 'scripts', 'plan_gate.py'), '\n# changed after the digest\n', 'utf8')
    const engine = new PythonEngine({
      ctx: { get: () => undefined },
      root: tmp,
      projectRoot: tmp,
      runtimeHash: hash,
      log: null,
    })
    const result = await engine.runPlanGate(tmp)
    assert.equal(result.ok, false)
    assert.equal(result.code, 'package_digest_changed')
  } finally {
    await rm(tmp, { recursive: true, force: true })
  }
})

test('abortAll cancels a gate before it can complete', async () => {
  const tmp = await mkdtemp(path.join(os.tmpdir(), 'mmc-engine-'))
  try {
    await cp(path.join(root, 'scripts'), path.join(tmp, 'scripts'), { recursive: true })
    await cp(path.join(root, 'assets'), path.join(tmp, 'assets'), { recursive: true })
    const engine = new PythonEngine({
      ctx: { get: () => undefined },
      root: tmp,
      projectRoot: tmp,
      runtimeHash: await runtimeDigest(tmp),
      log: null,
    })
    const running = engine.runPlanGate(tmp)
    engine.abortAll()
    const result = await running
    assert.equal(result.code, 'ABORT_ERR')
  } finally {
    await rm(tmp, { recursive: true, force: true })
  }
})

test('abort during delayed resolution returns ABORT_ERR rather than ENOENT', async () => {
  const tmp = await mkdtemp(path.join(os.tmpdir(), 'mmc-engine-'))
  try {
    await cp(path.join(root, 'scripts'), path.join(tmp, 'scripts'), { recursive: true })
    await cp(path.join(root, 'assets'), path.join(tmp, 'assets'), { recursive: true })
    const engine = new PythonEngine({
      ctx: { get: () => undefined },
      root: tmp,
      projectRoot: tmp,
      runtimeHash: await runtimeDigest(tmp),
      log: null,
    })
    engine.resolve = async () => {
      await new Promise((resolve) => setTimeout(resolve, 100))
      return null
    }
    const running = engine.runPlanGate(tmp)
    setTimeout(() => engine.abortAll(), 10)
    const result = await running
    assert.equal(result.code, 'ABORT_ERR')
  } finally {
    await rm(tmp, { recursive: true, force: true })
  }
})

function runProc(cmd, argv, { cwd, env = process.env } = {}) {
  return new Promise((resolve) => {
    const child = cpSpawn(cmd, argv, { cwd, env, stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true })
    const out = []
    const err = []
    child.stdout.on('data', (d) => out.push(d))
    child.stderr.on('data', (d) => err.push(d))
    child.on('close', (code) => {
      resolve({
        code: code ?? -1,
        stdout: Buffer.concat(out).toString('utf8'),
        stderr: Buffer.concat(err).toString('utf8'),
      })
    })
  })
}

function makeHostSubprocessAdapter({ failCleanupOnOp = null, onWriteStdin = null } = {}) {
  const handles = []
  return {
    supportsStdin: true,
    hostPid: process.pid,
    handles,
    spawn({ argv, cwd, signal }) {
      const [cmd, ...rest] = argv
      const child = cpSpawn(cmd, rest, { cwd, stdio: ['pipe', 'pipe', 'pipe'], windowsHide: true })
      const outChunks = []
      const errChunks = []
      child.stdout.on('data', (d) => outChunks.push(d))
      child.stderr.on('data', (d) => errChunks.push(d))
      const onAbort = () => {
        try { child.kill() } catch { /* ignore */ }
      }
      signal?.addEventListener?.('abort', onAbort, { once: true })
      const done = new Promise((resolve) => {
        child.on('close', (exitCode) => {
          signal?.removeEventListener?.('abort', onAbort)
          resolve({ exitCode: exitCode ?? 1 })
        })
      })
      const handle = {
        pid: child.pid,
        hostPid: process.pid,
        stdin: child.stdin,
        argv,
        done,
        collected: {
          stdout: { readFrom: () => ({ text: Buffer.concat(outChunks).toString('utf8') }) },
          stderr: { readFrom: () => ({ text: Buffer.concat(errChunks).toString('utf8') }) },
        },
      }
      handles.push(handle)
      return handle
    },
    async writeStdin(handle, buf) {
      if (typeof onWriteStdin === 'function') {
        await onWriteStdin(handle, buf)
      }
      await new Promise((resolve, reject) => {
        handle.stdin.once('error', reject)
        handle.stdin.end(buf, resolve)
      })
      return { ok: true }
    },
    async closeStdin(handle) {
      if (failCleanupOnOp && handle.argv.includes(failCleanupOnOp)) {
        return { ok: false, closed: false }
      }
      return { ok: true, closed: true }
    },
  }
}

function assertZeroLeakage(payloadOrText, forbiddenTokens = []) {
  const text = typeof payloadOrText === 'string' ? payloadOrText : JSON.stringify(payloadOrText)
  for (const field of ['confirm_token', 'confirm_token_sha256', 'cleanup_proof', 'signature', 'cleanup_nonce']) {
    const re = new RegExp(`"${field}"\\s*:\\s*"(?!\\[REDACTED\\]")[^"]+"`, 'i')
    assert.equal(re.test(text), false, `unredacted ${field} leaked in output`)
  }
  assert.equal(/\\\\\.\\pipe\\[A-Za-z0-9._-]+/.test(text), false, 'raw pipe path leaked in output')
  for (const tok of forbiddenTokens) {
    if (typeof tok === 'string' && tok.length >= 8) {
      assert.equal(text.includes(tok), false, 'sensitive token leaked in output')
    }
  }
}

function compactCanonicalJson(value) {
  if (Array.isArray(value)) {
    return `[${value.map((item) => compactCanonicalJson(item)).join(',')}]`
  }
  if (value && typeof value === 'object') {
    const keys = Object.keys(value).sort()
    return `{${keys.map((k) => `${JSON.stringify(k)}:${compactCanonicalJson(value[k])}`).join(',')}}`
  }
  return JSON.stringify(value)
}

async function setupDeliveryCheckProject() {
  const tmp = await mkdtemp(path.join(os.tmpdir(), 'mmc-engine-dc-'))
  await cp(path.join(root, 'scripts'), path.join(tmp, 'scripts'), { recursive: true })
  await cp(path.join(root, 'assets'), path.join(tmp, 'assets'), { recursive: true })
  const runtimeHash = await runtimeDigest(tmp)
  const probeEngine = new PythonEngine({
    ctx: { get: () => undefined },
    root: tmp,
    projectRoot: tmp,
    runtimeHash,
    log: null,
  })
  const python = await probeEngine.resolve()
  assert.ok(python, 'python must be available for engine delivery-check tests')

  const secret = 'test-supervisor-proof-secret-v342-engine'
  const supervisorSession = 'sup-engine-1'
  const prevSecret = process.env.DSH_SUPERVISOR_PROOF_SECRET
  process.env.DSH_SUPERVISOR_PROOF_SECRET = secret

  const orchScript = path.join(tmp, 'scripts', 'orchestration.py')
  const receiptsPath = path.join(tmp, '_work', 'receipts.jsonl')
  await mkdir(path.join(tmp, 'work'), { recursive: true })
  await mkdir(path.join(tmp, '_work', 'evidence'), { recursive: true })
  await mkdir(path.join(tmp, '_work', 'calls'), { recursive: true })
  await mkdir(path.join(tmp, '_work', 'dispatch', 't1'), { recursive: true })
  await mkdir(path.join(tmp, '_work', 'gates'), { recursive: true })

  const artifactRel = 'work/out.txt'
  const artifactAbs = path.join(tmp, artifactRel)
  await writeFile(artifactAbs, 'produced artifact v342\n', 'utf8')
  const artifactSha256 = sha256Hex(await readFile(artifactAbs, 'utf8'))

  const logRel = 'work/test.log'
  const logAbs = path.join(tmp, logRel)
  await writeFile(logAbs, 'w1 tests passed\n', 'utf8')
  const logSha256 = sha256Hex(await readFile(logAbs, 'utf8'))

  const commitSha = 'abc1234'
  const evidencePath = path.join(tmp, '_work', 'evidence', 'ev-1.json')
  await writeFile(
    evidencePath,
    JSON.stringify({
      protocol_version: 2,
      ok: true,
      work_package: 'w1',
      commit: commitSha,
      git_head: commitSha,
      artifact: artifactRel,
      artifact_sha256: artifactSha256,
      log_path: logRel,
      log_sha256: logSha256,
      tests_passed: 1,
      tests_failed: 0,
    }),
    'utf8',
  )
  const evidenceSha256 = sha256Hex(await readFile(evidencePath, 'utf8'))

  const intentId = 'intent-r-prod-1'
  const intentPath = path.join(tmp, '_work', 'dispatch', 't1', 'w1.intent.json')
  await writeFile(
    intentPath,
    JSON.stringify({
      intent_id: intentId,
      owner: 'gemini',
      task_id: 't1',
      node_id: 'w1',
      attempt: 1,
      verified_attempt: 1,
      board_verified: true,
      request_id: 'R-PROD-1',
      phase: 'recorded',
    }),
    'utf8',
  )

  const bindingPath = path.join(tmp, '_work', 'calls', 'R-PROD-1.binding.json')
  const bindingBody = {
    kind: 'produce',
    request_id: 'R-PROD-1',
    task_id: 't1',
    board_task: 't1',
    node_id: 'w1',
    board_node: 'w1',
    work_package: 'w1',
    attempt: 1,
    verified_attempt: 1,
    board_verified: true,
    artifact: artifactRel,
    artifact_sha256: artifactSha256,
    commit: commitSha,
    head_commit: commitSha,
    lane: 'gemini',
    model: 'gemini-4-hydrogen-medium',
  }
  const bindingSha256 = sha256Hex(compactCanonicalJson(bindingBody))
  await writeFile(
    bindingPath,
    JSON.stringify({
      ...bindingBody,
      binding_sha256: bindingSha256,
    }),
    'utf8',
  )

  await writeFile(
    path.join(tmp, '_work', 'calls', 'R-PROD-1.json'),
    JSON.stringify({
      request_id: 'R-PROD-1',
      role: 'produce',
      status: 'ok',
      task_owner: 'gemini',
      task_id: 't1',
      work_package: 'w1',
      attempt: 1,
      verified_attempt: 1,
      board_verified: true,
      artifact: artifactRel,
      artifact_sha256: artifactSha256,
      commit: commitSha,
      runner_binding_path: bindingPath,
      runner_binding_sha256: bindingSha256,
      dispatch_intent: {
        intent_id: intentId,
        task_id: 't1',
        node_id: 'w1',
        attempt: 1,
        verified_attempt: 1,
        board_verified: true,
        intent_path: intentPath,
      },
    }),
    'utf8',
  )

  const govInitRes = await runProc(
    python,
    [path.join(tmp, 'scripts', 'authority.py'), '--project', tmp, 'init', '--goal', 'engine wp6-7 test', '--path', 'work/', '--json'],
    { cwd: tmp },
  )
  assert.equal(govInitRes.code, 0, `governance init failed: ${govInitRes.stderr}`)

  const govSetupScript = [
    'import json, sys',
    `sys.path.insert(0, ${JSON.stringify(path.join(tmp, 'scripts'))})`,
    'import authority',
    `p = ${JSON.stringify(tmp)}`,
    'm_path = authority._path(p, authority.MANDATE)',
    'c_path = authority._path(p, authority.CONTROL)',
    'm = json.load(open(m_path, encoding="utf-8"))',
    `m["authority"]["supervisor_key_sha256"] = ${JSON.stringify(sha256Hex(secret))}`,
    `m["authority"]["supervisor_session"] = ${JSON.stringify(supervisorSession)}`,
    `m["authority"]["host_pid"] = ${process.pid}`,
    `m["authority"]["host_executable"] = ${JSON.stringify(process.execPath)}`,
    'mh = authority.mandate_hash(m)',
    'm["mandate_hash"] = mh',
    'authority.atomic_json(m_path, m)',
    'c = json.load(open(c_path, encoding="utf-8"))',
    'c["mandate_hash"] = mh',
    'authority.atomic_json(c_path, c)',
    'authority.pin_governance(p, True, mh)',
  ].join('\n')
  const govRes = await runProc(python, ['-c', govSetupScript], { cwd: tmp })
  assert.equal(govRes.code, 0, `governance setup failed: ${govRes.stderr}`)

  await writeFile(
    path.join(tmp, '_work', 'gates', 'supervisor_binding.json'),
    JSON.stringify(
      signProofPayload(
        {
          active: true,
          issuer: 'dsh_host',
          project_root: tmp,
          supervisor_session: supervisorSession,
        },
        secret,
      ),
    ),
    'utf8',
  )

  const nodesFile = path.join(tmp, '_work', 'nodes.json')
  await writeFile(
    nodesFile,
    JSON.stringify([
      { id: 'w1', kind: 'work', title: 'work 1', depends_on: [] },
      { id: 'r1', kind: 'review', title: 'review 1', depends_on: ['w1'], reviews: 'w1' },
    ]),
    'utf8',
  )

  const orch = async (args) => {
    const res = await runProc(python, [orchScript, ...args], { cwd: tmp })
    return res
  }
  const orchMust = async (args) => {
    const res = await orch(args)
    assert.equal(res.code, 0, `orch ${args[0]} failed (${res.code}): ${res.stderr || res.stdout}`)
    return res
  }
  await orchMust(['init', '--project', tmp, '--task', 't1', '--expected-revision', '0', '--receipts', receiptsPath, '--title', 't1', '--json'])
  await orchMust(['plan', '--project', tmp, '--task', 't1', '--expected-revision', '1', '--receipts', receiptsPath, '--nodes-file', nodesFile, '--json'])
  await orchMust(['assign', '--project', tmp, '--task', 't1', '--expected-revision', '2', '--receipts', receiptsPath, '--node', 'w1', '--lane', 'gemini', '--provider', 'gemini', '--model', 'gemini-4-hydrogen-medium', '--json'])
  await orchMust(['assign', '--project', tmp, '--task', 't1', '--expected-revision', '3', '--receipts', receiptsPath, '--node', 'r1', '--lane', 'codex', '--provider', 'openai', '--model', 'gpt-5.4', '--json'])
  await orchMust(['start', '--project', tmp, '--task', 't1', '--expected-revision', '4', '--receipts', receiptsPath, '--node', 'w1', '--json'])
  await orchMust(['result', '--project', tmp, '--task', 't1', '--expected-revision', '5', '--receipts', receiptsPath, '--node', 'w1', '--summary', 'done', '--artifact', artifactRel, '--commit', commitSha, '--child-session', 'R-PROD-1', '--child-model', 'gemini-4-hydrogen-medium', '--json'])

  const checksJson = JSON.stringify({
    task_completed: true,
    artifacts_complete: true,
    basic_requirements_covered: true,
    verification_evidence_submitted: true,
  })

  const readBoard = async () => JSON.parse(await readFile(path.join(tmp, '_work', 'orchestration', 't1.json'), 'utf8'))
  const getState = async () => {
    const res = await orch(['state', '--project', tmp, '--task', 't1', '--json'])
    assert.equal(res.code, 0, res.stderr)
    return JSON.parse(res.stdout)
  }
  const canStartGptReview = async () => {
    const board = await readBoard()
    return orch([
      'start',
      '--project', tmp,
      '--task', 't1',
      '--expected-revision', String(board.revision),
      '--receipts', receiptsPath,
      '--node', 'r1',
      '--json',
    ])
  }

  const buildArgvs = (requestId, expectedRevision = 6) => ({
    deliveryCheckArgv: [
      orchScript, 'delivery-check',
      '--project', tmp, '--task', 't1',
      '--expected-revision', String(expectedRevision),
      '--receipts', receiptsPath,
      '--node', 'w1',
      '--artifact', artifactRel,
      '--commit', commitSha,
      '--evidence-id', 'ev-1',
      '--evidence-sha256', evidenceSha256,
      '--checks-json', checksJson,
      '--supervisor-session', supervisorSession,
      '--request-id', requestId,
      '--json',
    ],
    confirmArgv: [
      orchScript, 'delivery-check-confirm',
      '--project', tmp, '--task', 't1',
      '--expected-revision', String(expectedRevision + 1),
      '--receipts', receiptsPath,
      '--node', 'w1',
      '--supervisor-session', supervisorSession,
      '--request-id', requestId,
      '--json',
    ],
    abortArgv: [
      orchScript, 'delivery-check-abort',
      '--project', tmp, '--task', 't1',
      '--expected-revision', String(expectedRevision + 1),
      '--receipts', receiptsPath,
      '--node', 'w1',
      '--supervisor-session', supervisorSession,
      '--request-id', requestId,
      '--reason', 'proof_cleanup_failed',
      '--json',
    ],
  })

  return {
    tmp,
    runtimeHash,
    secret,
    supervisorSession,
    orchScript,
    receiptsPath,
    expectedRevision: 6,
    buildArgvs,
    readBoard,
    getState,
    canStartGptReview,
    cleanup: async () => {
      if (prevSecret === undefined) delete process.env.DSH_SUPERVISOR_PROOF_SECRET
      else process.env.DSH_SUPERVISOR_PROOF_SECRET = prevSecret
      await rm(tmp, { recursive: true, force: true })
    },
  }
}

test('WP6-7: child_process.spawn fallback branch passes two-phase delivery-check via anonymous stdin, starts GPT review, with zero leakage', async () => {
  const fix = await setupDeliveryCheckProject()
  try {
    const engine = new PythonEngine({
      ctx: { get: () => undefined },
      root: fix.tmp,
      projectRoot: fix.tmp,
      runtimeHash: fix.runtimeHash,
      log: null,
    })
    const { deliveryCheckArgv, confirmArgv, abortArgv } = fix.buildArgvs('req-fallback-1')
    const result = await engine.runTwoPhaseDeliveryCheck({
      deliveryCheckArgv,
      confirmArgv,
      abortArgv,
      supervisorSession: fix.supervisorSession,
      projectRoot: fix.tmp,
      taskId: 't1',
      nodeId: 'w1',
      attempt: 1,
      requestId: 'req-fallback-1',
      expectedRevision: fix.expectedRevision,
      secret: fix.secret,
      channelMode: 'host_bridge',
    })
    assert.equal(result.ok, true, `expected ok=true, got: ${JSON.stringify(result)}`)
    assert.equal(result.verdict, 'pass')
    assert.equal(result.cleanupOk, true)
    assertZeroLeakage(result)

    const state = await fix.getState()
    const w1 = state.task.nodes.find((n) => n.id === 'w1')
    assert.equal(w1.delivery_check.verdict, 'pass')
    assertZeroLeakage(state)

    const gptStart = await fix.canStartGptReview()
    assert.equal(gptStart.code, 0, `GPT review should start after pass: ${gptStart.stderr}`)
  } finally {
    await fix.cleanup()
  }
})

test('WP6-7: subprocess.spawn host branch (controlled stdin) passes three-step delivery-check, starts GPT review only after release, with zero leakage', async () => {
  const fix = await setupDeliveryCheckProject()
  try {
    let releaseChecked = false
    const subprocess = makeHostSubprocessAdapter({
      onWriteStdin: async (handle, buf) => {
        if (!handle.argv.includes('delivery-check-release')) return
        const proof = JSON.parse(buf.toString('utf8'))
        assert.equal(proof.op, 'delivery-check-release')
        assert.equal(proof.release_status, 'released')
        assert.equal(proof.transport_released, true)
        assert.equal(proof.resources_released, true)
        assert.equal(proof.supervisor_session, fix.supervisorSession)
        assert.equal(proof.request_id, 'req-host-stdin-1')
        assert.equal(typeof proof.signature, 'string')
        assert.ok(proof.signature.length > 0)

        const boardBeforeRelease = await fix.readBoard()
        const w1Before = boardBeforeRelease.nodes.find((n) => n.id === 'w1')
        assert.equal(w1Before.delivery_check.verdict, 'pending_release')
        releaseChecked = true
      },
    })
    const engine = new PythonEngine({
      ctx: { get: (name) => (name === 'subprocess' ? subprocess : undefined) },
      root: fix.tmp,
      projectRoot: fix.tmp,
      runtimeHash: fix.runtimeHash,
      log: null,
    })
    const { deliveryCheckArgv, confirmArgv, abortArgv } = fix.buildArgvs('req-host-stdin-1')
    const result = await engine.runTwoPhaseDeliveryCheck({
      deliveryCheckArgv,
      confirmArgv,
      abortArgv,
      supervisorSession: fix.supervisorSession,
      projectRoot: fix.tmp,
      taskId: 't1',
      nodeId: 'w1',
      attempt: 1,
      requestId: 'req-host-stdin-1',
      expectedRevision: fix.expectedRevision,
      secret: fix.secret,
      channelMode: 'host_bridge',
    })
    assert.equal(result.ok, true, `expected ok=true, got: ${JSON.stringify(result)}`)
    assert.equal(result.verdict, 'pass')
    assert.equal(result.cleanupOk, true)
    assert.equal(subprocess.handles.length, 3)
    assert.deepEqual(
      subprocess.handles.map((h) => h.argv[2]),
      ['delivery-check', 'delivery-check-confirm', 'delivery-check-release'],
    )
    assert.equal(releaseChecked, true)
    assertZeroLeakage(result)

    const state = await fix.getState()
    const w1 = state.task.nodes.find((n) => n.id === 'w1')
    assert.equal(w1.delivery_check.verdict, 'pass')
    assertZeroLeakage(state)

    const gptStart = await fix.canStartGptReview()
    assert.equal(gptStart.code, 0, `GPT review should start after pass: ${gptStart.stderr}`)
  } finally {
    await fix.cleanup()
  }
})

test('WP6-7: subprocess.spawn named-pipe branch authenticates target PID and blocks unauthorized first-arriving peer without consuming nonce or starting GPT', async () => {
  const fix = await setupDeliveryCheckProject()
  try {
    // 1. Authorized peer matches target handle.pid
    const okSubprocess = {
      supportsStdin: false,
      hostPid: process.pid,
      spawn: ({ argv }) => ({
        pid: 42424,
        done: Promise.resolve({ exitCode: 0 }),
        collected: {
          stdout: { readFrom: () => ({ text: JSON.stringify({ ok: true, argv }) }) },
          stderr: { readFrom: () => ({ text: '' }) },
        },
      }),
    }
    let receivedPipeBytes = null
    const okPipeFactory = async ({ pipeName, firstPipeInstance, maxConnections }) => {
      assert.match(pipeName, /^\\\\\.\\pipe\\mmc-proof-/)
      assert.equal(firstPipeInstance, true)
      assert.equal(maxConnections, 1)
      return {
        serverPid: process.pid,
        accept: async () => ({
          write: async (buf) => { receivedPipeBytes = buf },
          end: async () => ({ ok: true }),
          close: async () => ({ ok: true, closed: true }),
        }),
        getNamedPipeClientProcessId: async () => 42424,
        close: async () => ({ ok: true, closed: true }),
      }
    }
    const okEngine = new PythonEngine({
      ctx: { get: (name) => (name === 'subprocess' ? okSubprocess : undefined) },
      root: fix.tmp,
      projectRoot: fix.tmp,
      runtimeHash: fix.runtimeHash,
      log: null,
    })
    const okRes = await okEngine.spawnWithProof([fix.orchScript, 'state', '--project', fix.tmp, '--task', 't1'], {
      buildProofPayload: (hostPid) => signProofPayload({ host_pid: hostPid, nonce: generateHighEntropyToken(16) }, fix.secret),
      pipeFactory: okPipeFactory,
    })
    assert.equal(okRes.ok, true)
    assert.equal(okRes.cleanupOk, true)
    assert.ok(Buffer.isBuffer(receivedPipeBytes))
    assertZeroLeakage(okRes)

    // 2. Unauthorized same-account process arrives first on the named pipe
    let writeCalls = 0
    let rejectCalls = 0
    const badSubprocess = {
      supportsStdin: false,
      hostPid: process.pid,
      spawn: ({ signal }) => ({
        pid: 51515,
        done: new Promise((resolve) => {
          signal?.addEventListener?.('abort', () => resolve({ exitCode: 1 }), { once: true })
        }),
        collected: {
          stdout: { readFrom: () => ({ text: '' }) },
          stderr: { readFrom: () => ({ text: '' }) },
        },
      }),
    }
    const badPipeFactory = async () => ({
      serverPid: process.pid,
      accept: async () => ({
        write: async () => { writeCalls += 1 },
        end: async () => ({ ok: true }),
        reject: async () => { rejectCalls += 1 },
        close: async () => ({ ok: true, closed: true }),
      }),
      getNamedPipeClientProcessId: async () => 99999,
      close: async () => ({ ok: true, closed: true }),
    })
    const badEngine = new PythonEngine({
      ctx: { get: (name) => (name === 'subprocess' ? badSubprocess : undefined) },
      root: fix.tmp,
      projectRoot: fix.tmp,
      runtimeHash: fix.runtimeHash,
      log: null,
    })
    const { deliveryCheckArgv, confirmArgv, abortArgv } = fix.buildArgvs('req-peer-mismatch')
    const badRes = await badEngine.runTwoPhaseDeliveryCheck({
      deliveryCheckArgv,
      confirmArgv,
      abortArgv,
      supervisorSession: fix.supervisorSession,
      projectRoot: fix.tmp,
      taskId: 't1',
      nodeId: 'w1',
      attempt: 1,
      requestId: 'req-peer-mismatch',
      expectedRevision: fix.expectedRevision,
      secret: fix.secret,
      pipeFactory: badPipeFactory,
    })
    assert.equal(badRes.ok, false)
    assert.ok(
      ['proof_peer_mismatch', 'proof_cleanup_failed', 'proof_cleanup_and_abort_failed'].includes(badRes.code),
      `unexpected code for peer mismatch: ${badRes.code}`,
    )
    assert.equal(writeCalls, 0, 'unauthorized peer must never receive proof bytes')
    assert.ok(rejectCalls >= 1, 'unauthorized peer must be rejected')
    assertZeroLeakage(badRes)

    const board = await fix.readBoard()
    assert.equal(board.nodes.find((n) => n.id === 'w1').delivery_check ?? null, null)
    const gptStart = await fix.canStartGptReview()
    assert.equal(gptStart.code, 4, 'GPT review must remain blocked after peer mismatch')
  } finally {
    await fix.cleanup()
  }
})

test('WP6-7: unsupported host proof channel refuses by default without temp-file fallback and rejects pre-supplied proof flags', async () => {
  const fix = await setupDeliveryCheckProject()
  try {
    let spawnCalls = 0
    const unsupportedSubprocess = {
      supportsStdin: false,
      spawn: () => {
        spawnCalls += 1
        throw new Error('spawn must not be called when proof channel is unavailable')
      },
    }
    const engine = new PythonEngine({
      ctx: { get: (name) => (name === 'subprocess' ? unsupportedSubprocess : undefined) },
      root: fix.tmp,
      projectRoot: fix.tmp,
      runtimeHash: fix.runtimeHash,
      log: null,
    })

    const tmpBefore = new Set(await readdir(os.tmpdir()))
    const projBefore = new Set(await readdir(fix.tmp))

    const { deliveryCheckArgv, confirmArgv, abortArgv } = fix.buildArgvs('req-unsupported')
    const res = await engine.runTwoPhaseDeliveryCheck({
      deliveryCheckArgv,
      confirmArgv,
      abortArgv,
      supervisorSession: fix.supervisorSession,
      projectRoot: fix.tmp,
      taskId: 't1',
      nodeId: 'w1',
      attempt: 1,
      requestId: 'req-unsupported',
      expectedRevision: fix.expectedRevision,
      secret: fix.secret,
    })
    assert.equal(res.ok, false)
    assert.equal(res.code, 'proof_channel_unavailable')
    assert.equal(spawnCalls, 0)

    const tmpAfter = new Set(await readdir(os.tmpdir()))
    const projAfter = new Set(await readdir(fix.tmp))
    assert.deepEqual([...tmpAfter].filter((x) => !tmpBefore.has(x)), [], 'no temp files may be created in os.tmpdir()')
    assert.deepEqual([...projAfter].filter((x) => !projBefore.has(x)), [], 'no temp files may be created in project root')

    const forbiddenRes = await engine.spawnWithProof([fix.orchScript, 'state', '--supervisor-proof-stdin'], {
      proofPayload: { host_pid: process.pid, nonce: generateHighEntropyToken(16) },
    })
    assert.equal(forbiddenRes.ok, false)
    assert.equal(forbiddenRes.code, 'proof_argv_forbidden')
  } finally {
    await fix.cleanup()
  }
})

test('WP6-7: expired, mismatched-binding, and replayed proofs are rejected without pass record or GPT start', async () => {
  const fix = await setupDeliveryCheckProject()
  try {
    const engine = new PythonEngine({
      ctx: { get: () => undefined },
      root: fix.tmp,
      projectRoot: fix.tmp,
      runtimeHash: fix.runtimeHash,
      log: null,
    })
    const { deliveryCheckArgv } = fix.buildArgvs('req-neg-1')
    const basePayload = {
      issuer: 'dsh_host',
      op: 'delivery-check',
      supervisor_session: fix.supervisorSession,
      project_root: fix.tmp,
      task_id: 't1',
      node_id: 'w1',
      attempt: 1,
      request_id: 'req-neg-1',
      expected_revision: fix.expectedRevision,
      host_pid: process.pid,
      channel_mode: 'host_bridge',
      requires_cleanup_confirm: true,
      confirm_token_sha256: sha256Hex('tok-1'),
      nonce: generateHighEntropyToken(16),
      issued_at: new Date(Date.now() - 60_000).toISOString(),
      expires_at: new Date(Date.now() - 10_000).toISOString(),
    }

    // 1. Expired proof
    const expiredRes = await engine.spawnWithProof(deliveryCheckArgv, {
      proofPayload: signProofPayload(basePayload, fix.secret),
    })
    assert.equal(expiredRes.ok, false)
    assert.equal(expiredRes.code, '4')

    // 2. Mismatched supervisor_session binding
    const now = Date.now()
    const wrongSessionRes = await engine.spawnWithProof(deliveryCheckArgv, {
      proofPayload: signProofPayload({
        ...basePayload,
        supervisor_session: 'wrong-supervisor',
        nonce: generateHighEntropyToken(16),
        issued_at: new Date(now).toISOString(),
        expires_at: new Date(now + 30_000).toISOString(),
      }, fix.secret),
    })
    assert.equal(wrongSessionRes.ok, false)
    assert.equal(wrongSessionRes.code, '4')

    // 3. Mismatched host_pid binding
    const wrongPidRes = await engine.spawnWithProof(deliveryCheckArgv, {
      proofPayload: signProofPayload({
        ...basePayload,
        host_pid: process.pid + 1,
        nonce: generateHighEntropyToken(16),
        issued_at: new Date(now).toISOString(),
        expires_at: new Date(now + 30_000).toISOString(),
      }, fix.secret),
    })
    assert.equal(wrongPidRes.ok, false)
    assert.equal(wrongPidRes.code, 'proof_host_pid_mismatch')

    // 4. Replay of a consumed nonce
    const replayPayload = signProofPayload({
      ...basePayload,
      nonce: generateHighEntropyToken(16),
      issued_at: new Date(now).toISOString(),
      expires_at: new Date(now + 30_000).toISOString(),
    }, fix.secret)
    const firstOk = await engine.spawnWithProof(deliveryCheckArgv, { proofPayload: replayPayload })
    assert.equal(firstOk.ok, true, `firstOk failed (${firstOk.code}): ${firstOk.stderr || firstOk.stdout}`)
    const replayRes = await engine.spawnWithProof(deliveryCheckArgv, { proofPayload: replayPayload })
    assert.equal(replayRes.ok, false)
    assert.ok(['3', '4'].includes(replayRes.code), `unexpected replay rejection code: ${replayRes.code}`)

    const gptStart = await fix.canStartGptReview()
    assert.equal(gptStart.code, 4, 'GPT review must stay blocked when only pending_confirm or rejected proofs exist')
  } finally {
    await fix.cleanup()
  }
})

test('WP6-7: Python delivery-check succeeds but host cleanup fails -> aborted, no valid pass on board, GPT cannot start, zero leakage', async () => {
  const fix = await setupDeliveryCheckProject()
  try {
    const subprocess = makeHostSubprocessAdapter({ failCleanupOnOp: 'delivery-check' })
    const engine = new PythonEngine({
      ctx: { get: (name) => (name === 'subprocess' ? subprocess : undefined) },
      root: fix.tmp,
      projectRoot: fix.tmp,
      runtimeHash: fix.runtimeHash,
      log: null,
    })
    const { deliveryCheckArgv, confirmArgv, abortArgv } = fix.buildArgvs('req-cleanup-fail-1')
    const result = await engine.runTwoPhaseDeliveryCheck({
      deliveryCheckArgv,
      confirmArgv,
      abortArgv,
      supervisorSession: fix.supervisorSession,
      projectRoot: fix.tmp,
      taskId: 't1',
      nodeId: 'w1',
      attempt: 1,
      requestId: 'req-cleanup-fail-1',
      expectedRevision: fix.expectedRevision,
      secret: fix.secret,
      channelMode: 'host_bridge',
    })
    assert.equal(result.ok, false)
    assert.equal(result.code, 'proof_cleanup_failed')
    assert.equal(result.cleanupOk, false)
    assert.equal(result.abortVerified, true)
    assert.equal(result.verdict, 'aborted')
    assertZeroLeakage(result)

    const state = await fix.getState()
    const w1 = state.task.nodes.find((n) => n.id === 'w1')
    assert.equal(w1.delivery_check.verdict, 'aborted')
    assertZeroLeakage(state)

    const gptStart = await fix.canStartGptReview()
    assert.equal(gptStart.code, 4, 'GPT review must not start after host cleanup failure')
  } finally {
    await fix.cleanup()
  }
})

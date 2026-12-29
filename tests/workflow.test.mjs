import assert from 'node:assert/strict'
import { mkdtemp, mkdir, writeFile, rm } from 'node:fs/promises'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'
import { WorkflowBridge } from '../lib/workflow.js'

function board(taskId = 't1') {
  return {
    task_id: taskId,
    title: 'demo',
    status: 'running',
    revision: 3,
    chain: 'ok',
    can_deliver: false,
    progress: { done: 1, total: 2 },
    nodes: [{ id: 'n1', title: 'a', kind: 'work', status: 'done', attempt: 1, ready: false }],
  }
}

function engineReturning(payload, capture = []) {
  return {
    spawn: async (argv, options) => {
      capture.push({ argv, options })
      return { ok: true, code: '0', stdout: JSON.stringify(payload), stderr: '' }
    },
  }
}

async function workspace() {
  const root = await mkdtemp(path.join(os.tmpdir(), 'mmc-workflow-'))
  await mkdir(path.join(root, 'scripts'), { recursive: true })
  await writeFile(path.join(root, 'scripts', 'orchestration.py'), '# stub\n', 'utf8')
  await mkdir(path.join(root, '_work', 'orchestration'), { recursive: true })
  return root
}

function sessionQueryMock({ parent = [{ id: 'c1' }], child = { provider: 'p', model: 'm1' }, disposed = [] } = {}) {
  return {
    async observeSession(id) {
      if (String(id) === 's1') {
        return {
          projections: { values: { subagentCatalog: parent } },
          [Symbol.dispose]() { disposed.push('parent') },
        }
      }
      const values = child
        ? { modelSelection: { lastUsed: null, next: { provider: child.provider, model: child.model } } }
        : {}
      return {
        projections: { values },
        [Symbol.dispose]() { disposed.push(`child:${id}`) },
      }
    },
  }
}

function ctxWith({ parent, child, disposed = [], subagents = false } = {}) {
  const query = sessionQueryMock({ parent, child, disposed })
  return {
    get(name) {
      if (name === 'sessionQuery') return query
      if (name === 'subagents' && subagents) return { listDescendants: async () => [] }
      return undefined
    },
  }
}

function fakeResponse() {
  const chunks = []
  const headers = {}
  return {
    chunks,
    headers,
    statusCode: 0,
    ended: false,
    setHeader(key, value) { headers[key] = value },
    flushHeaders() {},
    write(chunk) { chunks.push(String(chunk)) },
    on() {},
    end() { this.ended = true },
    req: { on() {}, off() {} },
    off() {},
  }
}

const tick = () => new Promise((resolve) => setImmediate(resolve))

async function waitFor(predicate, timeoutMs = 2000) {
  const started = Date.now()
  while (Date.now() - started < timeoutMs) {
    if (predicate()) return true
    await new Promise((resolve) => setTimeout(resolve, 10))
  }
  return predicate()
}

test('workflow: an unknown op is refused without spawning python', async () => {
  const root = await workspace()
  const calls = []
  const bridge = new WorkflowBridge({ ctx: {}, engine: engineReturning({ ok: true }, calls), projectRoot: root, homeRoot: root, root })
  const value = await bridge.run('explode', {})
  assert.equal(value.ok, false)
  assert.equal(value.code, 2)
  assert.equal(calls.length, 0)
  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: result maps child fields and the no-subagent flag to fixed argv', async () => {
  const root = await workspace()
  const calls = []
  const bridge = new WorkflowBridge({ ctx: {}, engine: engineReturning({ ok: true, code: 0, message: 'ok' }, calls), projectRoot: root, homeRoot: root, root })
  await bridge.invoke('result', {
    task: 't1', node: 'n1', summary: 'done', child_session: 'c1', child_model: 'm1',
    no_subagent: true, expected_revision: 2,
  })
  const argv = calls[0].argv
  assert.equal(argv[0], path.join(root, 'scripts', 'orchestration.py'))
  assert.equal(argv[1], 'result')
  assert.deepEqual(argv.slice(2, 4), ['--project', root])
  assert.ok(argv.includes('--child-session'))
  assert.ok(argv.includes('--child-model'))
  assert.ok(argv.includes('--no-subagent'))
  assert.ok(argv.includes('--receipts'))
  assert.ok(argv.includes('--json'))
  assert.ok(argv.includes('--expected-revision'))
  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: a missing python interpreter degrades to core_unavailable', async () => {
  const root = await workspace()
  const engine = { spawn: async () => ({ ok: false, code: 'ENOENT', stdout: '', stderr: 'no python' }) }
  const bridge = new WorkflowBridge({ ctx: {}, engine, projectRoot: root, homeRoot: root, root })
  const value = await bridge.run('state', { task: 't1' })
  assert.equal(value.ok, false)
  assert.equal(value.code, 'core_unavailable')
  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: invalid stdout is reported, not thrown', async () => {
  const root = await workspace()
  const engine = { spawn: async () => ({ ok: true, code: '0', stdout: 'not json', stderr: '' }) }
  const bridge = new WorkflowBridge({ ctx: {}, engine, projectRoot: root, homeRoot: root, root })
  const value = await bridge.run('start', { task: 't1', node: 'n1', expected_revision: 1 })
  assert.equal(value.ok, false)
  assert.match(value.message, /invalid workflow response/)
  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: snapshot returns null when no board exists', async () => {
  const root = await workspace()
  const bridge = new WorkflowBridge({
    ctx: {},
    engine: engineReturning({ ok: false, code: 2, message: 'board not found: t1' }),
    projectRoot: root, homeRoot: root, root,
  })
  assert.equal(await bridge.snapshot('t1'), null)
  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: snapshot returns the board and drops any models field', async () => {
  const root = await workspace()
  const payload = { ok: true, code: 0, message: 'ok', task: { ...board(), models: [{ model: 'x' }] } }
  const bridge = new WorkflowBridge({ ctx: {}, engine: engineReturning(payload), projectRoot: root, homeRoot: root, root })
  const value = await bridge.snapshot('t1')
  assert.equal(value.task_id, 't1')
  assert.equal(value.models, undefined)
  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: run("state") returns a null task when nothing is planned', async () => {
  const root = await workspace()
  const bridge = new WorkflowBridge({
    ctx: {},
    engine: engineReturning({ ok: false, code: 2, message: 'board not found: t1' }),
    projectRoot: root, homeRoot: root, root,
  })
  const value = await bridge.run('state', { task: 't1' })
  assert.deepEqual(value, { ok: true, code: 0, message: 'ok', task: null })
  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: models() lists live llm routes', async () => {
  const root = await workspace()
  const llm = {
    listProviders: async () => [{ provider: 'deepseek-official' }, { provider: 'openai-gateway' }],
    listModels: async (provider) => [{ id: `${provider}-m1`, name: 'Model 1' }],
  }
  const bridge = new WorkflowBridge({
    ctx: { get: (name) => (name === 'llm' ? llm : undefined) },
    engine: engineReturning({ ok: true }), projectRoot: root, homeRoot: root, root,
  })
  const value = await bridge.models()
  assert.equal(value.ok, true)
  assert.deepEqual(value.routes.map((item) => `${item.provider}/${item.model}`),
    ['deepseek-official/deepseek-official-m1', 'openai-gateway/openai-gateway-m1'])
  assert.equal(value.routes[0].lane, 'dsh')
  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: a missing llm service explains itself instead of faking a table', async () => {
  const root = await workspace()
  const bridge = new WorkflowBridge({ ctx: { get: () => undefined }, engine: engineReturning({ ok: true }), projectRoot: root, homeRoot: root, root })
  const value = await bridge.models()
  assert.equal(value.ok, false)
  assert.equal(value.routes.length, 0)
  assert.match(value.reason, /model catalog unavailable/)
  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: a throwing adapter degrades the catalog', async () => {
  const root = await workspace()
  const llm = {
    listProviders: async () => [{ provider: 'p' }],
    listModels: async () => { throw new Error('boom') },
  }
  const bridge = new WorkflowBridge({ ctx: { get: () => llm }, engine: engineReturning({ ok: true }), projectRoot: root, homeRoot: root, root })
  const value = await bridge.models()
  assert.equal(value.ok, false)
  assert.match(value.reason, /boom/)
  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: subscribe emits SSE headers and an initial frame', async () => {
  const root = await workspace()
  await writeFile(path.join(root, '_work', 'orchestration', 't1.json'), '{"task_id":"t1"}', 'utf8')
  const payload = { ok: true, code: 0, message: 'ok', task: board() }
  const bridge = new WorkflowBridge({ ctx: {}, engine: engineReturning(payload), projectRoot: root, homeRoot: root, root })
  const res = fakeResponse()
  const value = bridge.subscribe(res, {})
  assert.equal(value.ok, true)
  assert.equal(res.headers['content-type'], 'text/event-stream')
  assert.equal(res.headers['cache-control'], 'no-cache')
  assert.ok(await waitFor(() => res.chunks.some((chunk) => chunk.startsWith('data: '))),
    `no initial frame within 2s: ${JSON.stringify(res.chunks)}`)
  const frame = JSON.parse(res.chunks.find((chunk) => chunk.startsWith('data: ')).slice(6))
  assert.equal(frame.ok, true)
  assert.equal(frame.task.task_id, 't1')
  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: close ends subscribers and is idempotent', async () => {
  const root = await workspace()
  await writeFile(path.join(root, '_work', 'orchestration', 't1.json'), '{"task_id":"t1"}', 'utf8')
  const bridge = new WorkflowBridge({ ctx: {}, engine: engineReturning({ ok: true, task: board() }), projectRoot: root, homeRoot: root, root })
  const res = fakeResponse()
  bridge.subscribe(res, {})
  await bridge.close()
  assert.equal(res.ended, true)
  assert.equal((await bridge.close()).ok, true)
  await rm(root, { recursive: true, force: true })
})

test('workflow: verifyChild reports an unavailable service as unverified', async () => {
  const root = await workspace()
  const bridge = new WorkflowBridge({ ctx: { get: () => undefined }, engine: engineReturning({ ok: true }), projectRoot: root, homeRoot: root, root })
  const value = await bridge.verifyChild('s1', 'c1', 'm1')
  assert.equal(value.ok, false)
  assert.equal(value.verified, false)
  assert.match(value.reason, /unavailable/)
  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: verifyChild refuses a child outside the session catalog', async () => {
  const root = await workspace()
  const disposed = []
  const bridge = new WorkflowBridge({
    ctx: ctxWith({ parent: [{ id: 'other' }], disposed }),
    engine: engineReturning({ ok: true }), projectRoot: root, homeRoot: root, root,
  })
  const value = await bridge.verifyChild('s1', 'c1', 'm1')
  assert.equal(value.ok, false)
  assert.equal(value.verified, true)
  assert.match(value.reason, /not in this session/)
  assert.deepEqual(disposed, ['parent'])
  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: verifyChild refuses a child that ran a different model', async () => {
  const root = await workspace()
  const disposed = []
  const bridge = new WorkflowBridge({
    ctx: ctxWith({ child: { provider: 'p', model: 'other-model' }, disposed }),
    engine: engineReturning({ ok: true }), projectRoot: root, homeRoot: root, root,
  })
  const value = await bridge.verifyChild('s1', 'c1', 'm1')
  assert.equal(value.ok, false)
  assert.equal(value.verified, true)
  assert.match(value.reason, /other-model/)
  assert.deepEqual(disposed, ['parent', 'child:c1'])
  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: verifyChild accepts the assigned model', async () => {
  const root = await workspace()
  const disposed = []
  const bridge = new WorkflowBridge({
    ctx: ctxWith({ disposed }),
    engine: engineReturning({ ok: true }), projectRoot: root, homeRoot: root, root,
  })
  const value = await bridge.verifyChild('s1', 'c1', 'm1')
  assert.equal(value.ok, true)
  assert.equal(value.verified, true)
  assert.equal(value.model, 'm1')
  assert.deepEqual(disposed, ['parent', 'child:c1'])
  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: verifyChild treats a child without a reported model as unverified', async () => {
  const root = await workspace()
  const disposed = []
  const bridge = new WorkflowBridge({
    ctx: ctxWith({ child: null, disposed }),
    engine: engineReturning({ ok: true }), projectRoot: root, homeRoot: root, root,
  })
  const value = await bridge.verifyChild('s1', 'c1', 'm1')
  assert.equal(value.ok, false)
  assert.equal(value.verified, false)
  assert.match(value.reason, /no model/)
  assert.deepEqual(disposed, ['parent', 'child:c1'])
  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: a result without a parent session is refused before python runs', async () => {
  const root = await workspace()
  const calls = []
  const bridge = new WorkflowBridge({
    ctx: ctxWith(),
    engine: engineReturning({ ok: true }, calls), projectRoot: root, homeRoot: root, root,
  })
  const value = await bridge.run('result', { task: 't1', node: 'n1', child_session: 'c1', child_model: 'm1' })
  assert.equal(value.ok, false)
  assert.match(value.message, /dispatch_unverified/)
  assert.equal(calls.length, 0)
  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: the artifact path is refused while a subagent service exists', async () => {
  const root = await workspace()
  const calls = []
  const bridge = new WorkflowBridge({
    ctx: ctxWith({ subagents: true }),
    engine: engineReturning({ ok: true }, calls), projectRoot: root, homeRoot: root, root,
  })
  const value = await bridge.run('result', { task: 't1', node: 'n1', artifact: 'a.md', no_subagent: true })
  assert.equal(value.ok, false)
  assert.match(value.message, /artifact results are allowed only/)
  assert.equal(calls.length, 0)
  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: the artifact path is admitted when no subagent service exists', async () => {
  const root = await workspace()
  const calls = []
  const bridge = new WorkflowBridge({
    ctx: { get: () => undefined },
    engine: engineReturning({ ok: true, code: 0, message: 'ok' }, calls),
    projectRoot: root, homeRoot: root, root,
  })
  const value = await bridge.run('result', { task: 't1', node: 'n1', artifact: 'a.md', no_subagent: true })
  assert.equal(value.ok, true)
  assert.equal(calls.length, 1)
  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: a result with neither child nor artifact is refused', async () => {
  const root = await workspace()
  const bridge = new WorkflowBridge({ ctx: { get: () => undefined }, engine: engineReturning({ ok: true }), projectRoot: root, homeRoot: root, root })
  const value = await bridge.run('result', { task: 't1', node: 'n1' })
  assert.equal(value.ok, false)
  assert.match(value.message, /verified child or an artifact receipt/)
  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: an unwatchable board directory never throws into the host', async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), 'mmc-workflow-bad-'))
  const bridge = new WorkflowBridge({
    ctx: { get: () => undefined },
    engine: engineReturning({ ok: true, code: 0, message: 'ok', task: board() }),
    projectRoot: root, homeRoot: root, root,
  })
  const res = fakeResponse()
  assert.equal(bridge.subscribe(res, {}).ok, true)
  await tick()
  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: delivery-check refuses when proof channel is unavailable', async () => {
  const root = await workspace()
  const bridge = new WorkflowBridge({
    ctx: { get: () => undefined },
    engine: engineReturning({ ok: true }),
    projectRoot: root, homeRoot: root, root,
  })
  const value = await bridge.run('delivery-check', { task: 't1', node: 'n1' })
  assert.equal(value.ok, false)
  assert.equal(value.code, 'proof_channel_unavailable')
  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: delivery-check validates required fields and supervisor credentials', async () => {
  const root = await workspace()
  const prevDshSecret = process.env.DSH_SUPERVISOR_PROOF_SECRET
  const prevGovSecret = process.env.DSH_GOVERNANCE_SECRET
  delete process.env.DSH_SUPERVISOR_PROOF_SECRET
  delete process.env.DSH_GOVERNANCE_SECRET
  try {
    const engine = {
      spawn: async () => ({ ok: true, code: '0', stdout: '{}', stderr: '' }),
      runTwoPhaseDeliveryCheck: async () => ({ ok: true }),
    }
    const bridge = new WorkflowBridge({
      ctx: { get: () => undefined },
      engine,
      projectRoot: root, homeRoot: root, root,
    })

    const missingTaskNode = await bridge.run('delivery-check', { task: 't1' })
    assert.equal(missingTaskNode.ok, false)
    assert.equal(missingTaskNode.code, 2)

    const missingSupervisor = await bridge.run('delivery-check', { task: 't1', node: 'n1' })
    assert.equal(missingSupervisor.ok, false)
    assert.equal(missingSupervisor.code, 2)
    assert.match(missingSupervisor.message, /supervisor_session/)

    const missingSecret = await bridge.run('delivery-check', {
      task: 't1', node: 'n1', supervisor_session: 'sup-1',
    })
    assert.equal(missingSecret.ok, false)
    assert.equal(missingSecret.code, 4)
    assert.match(missingSecret.message, /supervisor_credential_missing/)

    const missingChecks = await bridge.run('delivery-check', {
      task: 't1', node: 'n1', supervisor_session: 'sup-1', proof_secret: 'sec-1',
    })
    assert.equal(missingChecks.ok, false)
    assert.equal(missingChecks.code, 2)
    assert.match(missingChecks.message, /checks_json/)

    const missingEvidence = await bridge.run('delivery-check', {
      task: 't1', node: 'n1', supervisor_session: 'sup-1', proof_secret: 'sec-1',
      checks: { status: 'done' }, artifact: 'a.md',
    })
    assert.equal(missingEvidence.ok, false)
    assert.equal(missingEvidence.code, 2)
    assert.match(missingEvidence.message, /evidence_sha256/)

    await bridge.close()
  } finally {
    if (prevDshSecret !== undefined) process.env.DSH_SUPERVISOR_PROOF_SECRET = prevDshSecret
    if (prevGovSecret !== undefined) process.env.DSH_GOVERNANCE_SECRET = prevGovSecret
    await rm(root, { recursive: true, force: true })
  }
})

test('workflow: delivery-check bridges two-phase proof arguments without leaking secrets in argv', async () => {
  const root = await workspace()
  const twoPhaseCalls = []
  const engine = {
    spawn: async () => ({
      ok: true,
      code: '0',
      stdout: JSON.stringify({
        ok: true,
        code: 0,
        message: 'ok',
        task: {
          ...board('t1'),
          revision: 5,
          nodes: [{ id: 'n1', title: 'a', kind: 'work', status: 'done', attempt: 2, ready: false }],
        },
      }),
      stderr: '',
    }),
    runTwoPhaseDeliveryCheck: async (opts) => {
      twoPhaseCalls.push(opts)
      return { ok: true, code: 0, verdict: 'pass', revision: 6 }
    },
  }
  const bridge = new WorkflowBridge({
    ctx: { get: (name) => (name === 'proofSecret' ? 'ctx-secret' : undefined) },
    engine,
    state: { get: () => ({ supervisor_session: 'sup-ctx' }) },
    projectRoot: root, homeRoot: root, root,
  })

  const value = await bridge.run('delivery-check', {
    task: 't1',
    node: 'n1',
    artifact: 'out.md',
    commit: 'abc1234',
    evidence_id: 'ev-1',
    evidence_sha256: 'deadbeef',
    checks: { completion_state: 'done', deliverables_complete: true },
    note: 'verified',
    request_id: 'req-42',
  })

  assert.equal(value.ok, true)
  assert.equal(value.op, 'delivery-check')
  assert.equal(value.verdict, 'pass')
  assert.equal(twoPhaseCalls.length, 1)

  const call = twoPhaseCalls[0]
  assert.equal(call.supervisorSession, 'sup-ctx')
  assert.equal(call.secret, 'ctx-secret')
  assert.equal(call.expectedRevision, 5)
  assert.equal(call.attempt, 2)
  assert.equal(call.requestId, 'req-42')
  assert.equal(call.deliveryCheckArgv[1], 'delivery-check')
  assert.equal(call.confirmArgv[1], 'delivery-check-confirm')
  assert.equal(call.abortArgv[1], 'delivery-check-abort')
  assert.equal(call.confirmArgv[call.confirmArgv.indexOf('--expected-revision') + 1], '6')
  assert.equal(call.abortArgv[call.abortArgv.indexOf('--expected-revision') + 1], '6')
  assert.ok(call.deliveryCheckArgv.includes('--note'))
  assert.ok(!call.deliveryCheckArgv.includes('ctx-secret'))
  assert.ok(!call.confirmArgv.includes('ctx-secret'))
  assert.ok(!call.abortArgv.includes('ctx-secret'))

  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: delivery-check returns node-not-found when snapshot lacks target node', async () => {
  const root = await workspace()
  const engine = {
    spawn: async () => ({
      ok: true,
      code: '0',
      stdout: JSON.stringify({ ok: true, code: 0, message: 'ok', task: board('t1') }),
      stderr: '',
    }),
    runTwoPhaseDeliveryCheck: async () => {
      throw new Error('should not run')
    },
  }
  const bridge = new WorkflowBridge({
    ctx: { get: () => undefined },
    engine,
    projectRoot: root, homeRoot: root, root,
  })
  const value = await bridge.run('delivery-check', {
    task: 't1',
    node: 'missing-node',
    supervisor_session: 'sup-1',
    proof_secret: 'sec-1',
    checks: { ok: true },
    artifact: 'a.md',
    commit: 'abc1234',
    evidence_id: 'ev-1',
    evidence_sha256: 'deadbeef',
  })
  assert.equal(value.ok, false)
  assert.equal(value.code, 4)
  assert.match(value.message, /node missing-node not found/)
  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: recover bridges recovery.py statuses and preserves structured fields', async () => {
  const root = await workspace()
  const calls = []
  const bridge = new WorkflowBridge({
    ctx: { get: () => undefined },
    engine: engineReturning({
      ok: true,
      code: 0,
      status: 'needs_delivery_check',
      recovered_tasks: ['t1'],
      pending_checks: [{ task_id: 't1', node_id: 'n1' }],
      in_flight_nodes: [],
      actions: { t1: ['delivery_check_required'] },
    }, calls),
    projectRoot: root, homeRoot: root, root,
  })
  const value = await bridge.run('recover', { task: 't1' })
  assert.equal(value.ok, true)
  assert.equal(value.op, 'recover')
  assert.equal(value.status, 'needs_delivery_check')
  assert.deepEqual(value.recovered_tasks, ['t1'])
  assert.deepEqual(value.pending_checks, [{ task_id: 't1', node_id: 'n1' }])
  assert.deepEqual(value.actions, { t1: ['delivery_check_required'] })
  assert.equal(calls[0].argv[0], path.join(root, 'scripts', 'recovery.py'))
  assert.equal(calls[0].argv[1], 'recover')
  assert.ok(calls[0].argv.includes('--task'))
  assert.ok(calls[0].argv.includes('--json'))
  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

test('workflow: recover treats locked, missing python, and invalid responses safely', async () => {
  const root = await workspace()

  const lockedBridge = new WorkflowBridge({
    ctx: { get: () => undefined },
    engine: engineReturning({ status: 'locked', error_code: 'lock_busy', message: 'busy' }),
    projectRoot: root, homeRoot: root, root,
  })
  const locked = await lockedBridge.run('recover', {})
  assert.equal(locked.ok, false)
  assert.equal(locked.op, 'recover')
  assert.equal(locked.status, 'locked')
  assert.equal(locked.error_code, 'lock_busy')
  await lockedBridge.close()

  const enoentBridge = new WorkflowBridge({
    ctx: { get: () => undefined },
    engine: { spawn: async () => ({ ok: false, code: 'ENOENT', stdout: '', stderr: '' }) },
    projectRoot: root, homeRoot: root, root,
  })
  const enoent = await enoentBridge.run('recover', {})
  assert.equal(enoent.ok, false)
  assert.equal(enoent.code, 'core_unavailable')
  assert.equal(enoent.op, 'recover')
  assert.equal(enoent.status, 'blocked')
  await enoentBridge.close()

  const badStatusBridge = new WorkflowBridge({
    ctx: { get: () => undefined },
    engine: engineReturning({ ok: true, status: 'mystery_status' }),
    projectRoot: root, homeRoot: root, root,
  })
  const badStatus = await badStatusBridge.run('recover', {})
  assert.equal(badStatus.ok, false)
  assert.equal(badStatus.op, 'recover')
  assert.equal(badStatus.status, 'blocked')
  assert.match(badStatus.message, /unsupported or missing status/)
  await badStatusBridge.close()

  await rm(root, { recursive: true, force: true })
})

test('workflow: assign and pin reject DeepSeek, GPT, and identity conflicts on work/integrate nodes', async () => {
  const root = await workspace()
  const workAndIntegrateBoard = {
    ...board('t1'),
    nodes: [
      { id: 'n-work', title: 'work', kind: 'work', status: 'pending', attempt: 1, ready: true },
      { id: 'n-int', title: 'integrate', kind: 'integrate', status: 'pending', attempt: 1, ready: false },
    ],
  }
  const calls = []
  const engine = {
    spawn: async (argv, options) => {
      calls.push({ argv, options })
      if (argv[1] === 'state') {
        return { ok: true, code: '0', stdout: JSON.stringify({ ok: true, code: 0, message: 'ok', task: workAndIntegrateBoard }), stderr: '' }
      }
      return { ok: true, code: '0', stdout: JSON.stringify({ ok: true, code: 0, message: 'assigned' }), stderr: '' }
    },
  }
  const bridge = new WorkflowBridge({
    ctx: { get: () => undefined },
    engine,
    projectRoot: root, homeRoot: root, root,
  })

  const dsAssign = await bridge.run('assign', {
    task: 't1', node: 'n-work', lane: 'dsh', provider: 'deepseek-official', model: 'deepseek-chat', expected_revision: 3,
  })
  assert.equal(dsAssign.ok, false)
  assert.equal(dsAssign.code, 'rule_violation')
  assert.equal(dsAssign.rule, '40')
  assert.equal(dsAssign.detail, 'deepseek_gpt_forbidden')

  const gptPin = await bridge.run('pin', {
    task: 't1', node: 'n-int', lane: 'codex', provider: 'openai', model: 'gpt-5.4', expected_revision: 3,
  })
  assert.equal(gptPin.ok, false)
  assert.equal(gptPin.code, 'rule_violation')
  assert.equal(gptPin.rule, '40')
  assert.equal(gptPin.detail, 'deepseek_gpt_forbidden')

  const spoofAssign = await bridge.run('assign', {
    task: 't1', node: 'n-work', lane: 'gemini', provider: 'deepseek-official', model: 'deepseek-chat', expected_revision: 3,
  })
  assert.equal(spoofAssign.ok, false)
  assert.equal(spoofAssign.code, 'rule_violation')
  assert.equal(spoofAssign.detail, 'assignee_identity_conflict')

  const unprotectedLane = await bridge.run('assign', {
    task: 't1', node: 'n-work', lane: 'custom', provider: 'google', model: 'gemini-2.5-pro', expected_revision: 3,
  })
  assert.equal(unprotectedLane.ok, false)
  assert.equal(unprotectedLane.code, 'rule_violation')
  assert.equal(unprotectedLane.detail, 'unprotected_lane_spoof')

  const unknownOwner = await bridge.run('assign', {
    task: 't1', node: 'n-work', lane: 'other', provider: 'p', model: 'm1', expected_revision: 3,
  })
  assert.equal(unknownOwner.ok, false)
  assert.equal(unknownOwner.code, 'rule_violation')
  assert.equal(unknownOwner.detail, 'sole_producer_gemini_only')

  // None of the rejected attempts should have spawned assign/pin
  assert.equal(calls.filter((c) => c.argv[1] === 'assign' || c.argv[1] === 'pin').length, 0)

  const geminiAssign = await bridge.run('assign', {
    task: 't1', node: 'n-work', lane: 'gemini', provider: 'google', model: 'gemini-4-hydrogen-medium', expected_revision: 3,
  })
  assert.equal(geminiAssign.ok, true)
  const geminiPin = await bridge.run('pin', {
    task: 't1', node: 'n-int', lane: 'gemini', provider: 'google', model: 'gemini-4-hydrogen-medium', expected_revision: 3,
  })
  assert.equal(geminiPin.ok, true)
  assert.equal(calls.filter((c) => c.argv[1] === 'assign' || c.argv[1] === 'pin').length, 2)

  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

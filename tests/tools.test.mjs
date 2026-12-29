import assert from 'node:assert/strict'
import test from 'node:test'
import { buildCoordinationTool, registerContractGuard } from '../lib/tools.js'

function makeState() {
  const state = {
    acked: false,
    available: () => true,
    isAcked: () => state.acked,
    ackContract: async () => { state.acked = true; return { epoch: 1 } },
  }
  return state
}

function makeTool(overrides = {}) {
  const deps = {
    state: makeState(),
    contract: { ok: true, hash: 'hash', ruleCount: 40, text: 'rules', errors: [], version: '3.0.0' },
    logs: { record: async () => null, list: async () => [], summary: () => ({ counts: {} }), markStatus: async () => ({}) },
    status: async () => ({ ok: true }),
    extensions: { list: async () => [] },
    engine: { probe: async () => ({ available: true }), runPlanGate: async () => ({ ok: true }) },
    ...overrides,
  }
  return { tool: buildCoordinationTool({ deps }), deps }
}

test('guard allows status and contract before ack, denies other tools', () => {
  const state = makeState()
  const contract = { ok: true, hash: 'hash', ruleCount: 40, text: 'rules', errors: [] }
  const guards = []
  registerContractGuard({ tools: { guard: (fn) => { guards.push(fn); return () => {} } } }, { state, contract })
  const guard = guards[0]
  const exec = (name, agent = { session: { id: 's1' } }, args = {}) => ({ name, agent, arguments: args })
  assert.equal(guard(exec('coordination', { session: { id: 's1' } }, { action: 'status' })), undefined)
  assert.equal(guard(exec('coordination', { session: { id: 's1' } }, { action: 'contract' })), undefined)
  assert.match(String(guard(exec('bash'))), /contract/)
  state.acked = true
  assert.equal(guard(exec('bash')), undefined)
})

test('invalid contract denies everything except status', () => {
  const state = makeState()
  state.acked = true
  const contract = { ok: false, hash: '', ruleCount: 0, text: '', errors: ['bad'] }
  const guards = []
  registerContractGuard({ tools: { guard: (fn) => { guards.push(fn); return () => {} } } }, { state, contract })
  const guard = guards[0]
  assert.match(String(guard({ name: 'coordination', arguments: { action: 'contract' }, agent: { session: { id: 's' } } })), /CONTRACT INVALID/)
  assert.match(String(guard({ name: 'bash', arguments: {}, agent: { session: { id: 's' } } })), /CONTRACT INVALID/)
  assert.equal(guard({ name: 'coordination', arguments: { action: 'status' }, agent: { session: { id: 's' } } }), undefined)
})

test('a session without session.id cannot acknowledge or inherit', async () => {
  const { tool } = makeTool()
  const shared = { agent: { id: 'shared-agent' } }
  const answer = await tool.execute({ action: 'contract' }, shared)
  assert.equal(answer.ok, false)
  assert.match(answer.result, /session_identity_unavailable/)
  const state = makeState()
  const contract = { ok: true, hash: 'hash', ruleCount: 40, text: 'rules', errors: [] }
  const guards = []
  registerContractGuard({ tools: { guard: (fn) => { guards.push(fn); return () => {} } } }, { state, contract })
  assert.match(String(guards[0]({ name: 'bash', arguments: {}, agent: { id: 'shared-agent' } })), /session_identity_unavailable/)
})

test('tool contract acknowledges only a real session and then allows another tool', async () => {
  const { tool, deps } = makeTool()
  const session = { agent: { session: { id: 'session-1' } } }
  const ack = await tool.execute({ action: 'contract' }, session)
  assert.equal(ack.ok, true, ack.result)
  assert.equal(deps.state.acked, true)
  const status = await tool.execute({ action: 'status' }, session)
  assert.equal(status.ok, true)
})

test('pending verification keeps a deny guard and refuses contract/gate', async () => {
  const state = {
    available: () => false,
    logicallyEnabled: () => true,
    isAcked: () => false,
    ackContract: async () => ({ epoch: 1 }),
  }
  const contract = { ok: true, hash: 'hash', ruleCount: 40, text: 'rules', errors: [] }
  const guards = []
  registerContractGuard({ tools: { guard: (fn) => { guards.push(fn); return () => {} } } }, { state, contract })
  assert.match(String(guards[0]({ name: 'bash', arguments: {}, agent: { session: { id: 's' } } })), /PENDING VERIFICATION/)
  assert.equal(guards[0]({ name: 'coordination', arguments: { action: 'status' }, agent: { session: { id: 's' } } }), undefined)
  assert.match(String(guards[0]({ name: 'coordination', arguments: { action: 'contract' }, agent: { session: { id: 's' } } })), /PENDING VERIFICATION/)
  const { tool } = makeTool({ state })
  const result = await tool.execute({ action: 'contract' }, { agent: { session: { id: 's' } } })
  assert.equal(result.ok, false)
  assert.match(result.result, /pending_verification/)
})

function validDeliveryCheckArgs(overrides = {}) {
  return {
    action: 'workflow',
    op: 'delivery-check',
    task: 'v342',
    node: 'WP6-5',
    artifact: 'tests/tools.test.mjs',
    commit: 'abc1234',
    evidence_id: 'ev-1',
    evidence_sha256: 'deadbeef',
    checks: {
      task_completed: true,
      artifacts_complete: true,
      basic_requirements_covered: true,
      verification_evidence_submitted: true,
    },
    ...overrides,
  }
}

test('coordination tool description and schema expose v3.4.2 ops and delivery-check fields', () => {
  const { tool } = makeTool()
  assert.match(tool.description, /pure execution supervisor/i)
  assert.match(tool.description, /sole producer/i)
  assert.match(tool.description, /independent review-only advisor/i)

  const props = tool.parameters.properties
  assert.deepEqual(props.op.enum, [
    'state',
    'init',
    'plan',
    'assign',
    'pin',
    'start',
    'result',
    'review',
    'fail',
    'deliver',
    'delivery-check',
    'recover',
  ])
  assert.equal(props.op.enum.includes('delivery-check-confirm'), false)
  assert.equal(props.op.enum.includes('delivery-check-abort'), false)

  for (const field of [
    'artifact',
    'commit',
    'evidence_id',
    'evidence_sha256',
    'request_id',
    'checks',
    'child_session',
    'child_model',
    'verdict',
    'findings_file',
    'expected_revision',
    'fallback_reason',
  ]) {
    assert.ok(props[field], `missing schema property: ${field}`)
  }

  assert.equal(props.checks.additionalProperties, false)
  assert.deepEqual(props.checks.required, [
    'task_completed',
    'artifacts_complete',
    'basic_requirements_covered',
    'verification_evidence_submitted',
  ])
  assert.deepEqual(props.verdict.enum, ['pass', 'fail'])
  assert.deepEqual(props.fallback_reason.enum, ['unavailable', 'quota_exhausted', 'repeated_failure'])
  assert.deepEqual(props.expected_revision, { type: 'integer', minimum: 0 })
})

test('contract acknowledgement does not grant supervisor binding for delivery-check', async () => {
  let workflowCalls = 0
  const state = {
    ...makeState(),
    get: () => ({}),
  }
  const { tool } = makeTool({
    state,
    workflow: {
      run: async () => {
        workflowCalls += 1
        return { ok: true }
      },
    },
  })
  const exec = { agent: { session: { id: 'unbound-session' } } }
  const ack = await tool.execute({ action: 'contract' }, exec)
  assert.equal(ack.ok, true)

  const res = await tool.execute(validDeliveryCheckArgs(), exec)
  assert.equal(res.ok, false)
  const parsed = JSON.parse(res.result)
  assert.equal(parsed.ok, false)
  assert.equal(parsed.code, 4)
  assert.equal(parsed.reason, 'supervisor_binding_missing')
  assert.equal(workflowCalls, 0)
})

test('non-supervisor session is rejected even after acknowledging contract', async () => {
  let workflowCalls = 0
  const state = {
    ...makeState(),
    get: () => ({ supervisor_session: 'supervisor-1' }),
  }
  const { tool } = makeTool({
    state,
    workflow: {
      run: async () => {
        workflowCalls += 1
        return { ok: true }
      },
    },
  })
  const workerExec = { agent: { session: { id: 'worker-1' } } }
  const ack = await tool.execute({ action: 'contract' }, workerExec)
  assert.equal(ack.ok, true)

  const res = await tool.execute(validDeliveryCheckArgs(), workerExec)
  assert.equal(res.ok, false)
  const parsed = JSON.parse(res.result)
  assert.equal(parsed.ok, false)
  assert.equal(parsed.code, 4)
  assert.equal(parsed.reason, 'supervisor_unauthorized')
  assert.equal(workflowCalls, 0)

  const { tool: predTool } = makeTool({
    state: {
      ...makeState(),
      isSupervisor: (sid) => sid === 'supervisor-1',
    },
    workflow: {
      run: async () => {
        workflowCalls += 1
        return { ok: true }
      },
    },
  })
  await predTool.execute({ action: 'contract' }, workerExec)
  const predRes = await predTool.execute(validDeliveryCheckArgs(), workerExec)
  assert.equal(predRes.ok, false)
  assert.equal(JSON.parse(predRes.result).reason, 'supervisor_unauthorized')
  assert.equal(workflowCalls, 0)
})

test('authorized supervisor session passes delivery-check and redacts sensitive fields', async () => {
  const seen = []
  const state = {
    ...makeState(),
    get: () => ({ supervisor_session: 'supervisor-1' }),
  }
  const { tool } = makeTool({
    state,
    workflow: {
      run: async (op, payload) => {
        seen.push({ op, payload })
        return {
          ok: true,
          verdict: 'pass',
          confirm_token: 'secret-token',
          confirm_token_sha256: 'secret-sha',
          cleanup_proof: 'secret-proof',
          supervisor_proof: 'secret-sup',
          proof_secret: 'secret-key',
          nonce: 'secret-nonce',
          cleanup_nonce: 'secret-cnonce',
          nested: { nonce: 'nested-nonce', safe: 'ok' },
        }
      },
    },
  })
  const supExec = { agent: { session: { id: 'supervisor-1' } } }
  assert.equal((await tool.execute({ action: 'contract' }, supExec)).ok, true)

  const res = await tool.execute(validDeliveryCheckArgs(), supExec)
  assert.equal(res.ok, true)
  assert.equal(seen.length, 1)
  assert.equal(seen[0].op, 'delivery-check')
  assert.equal(seen[0].payload.supervisor_session, 'supervisor-1')

  const parsed = JSON.parse(res.result)
  assert.equal(parsed.ok, true)
  assert.equal(parsed.verdict, 'pass')
  for (const key of [
    'confirm_token',
    'confirm_token_sha256',
    'cleanup_proof',
    'supervisor_proof',
    'proof_secret',
    'nonce',
    'cleanup_nonce',
  ]) {
    assert.equal(key in parsed, false, `sensitive key leaked: ${key}`)
  }
  assert.equal('nonce' in parsed.nested, false)
  assert.equal(parsed.nested.safe, 'ok')
})

test('delivery-check rejects verdict override, invalid checks, and internal supervisor ops', async () => {
  let workflowCalls = 0
  const state = {
    ...makeState(),
    isSupervisor: (sid) => sid === 'supervisor-1',
  }
  const { tool } = makeTool({
    state,
    workflow: {
      run: async () => {
        workflowCalls += 1
        return { ok: true }
      },
    },
  })
  const supExec = { agent: { session: { id: 'supervisor-1' } } }
  await tool.execute({ action: 'contract' }, supExec)

  const overrideRes = await tool.execute(validDeliveryCheckArgs({ verdict: 'pass' }), supExec)
  assert.equal(overrideRes.ok, false)
  const overrideParsed = JSON.parse(overrideRes.result)
  assert.equal(overrideParsed.code, 2)
  assert.match(overrideParsed.message, /verdict_override_forbidden/)

  const badChecksRes = await tool.execute(
    validDeliveryCheckArgs({
      checks: {
        task_completed: true,
        artifacts_complete: true,
        basic_requirements_covered: 'yes',
        verification_evidence_submitted: true,
      },
    }),
    supExec,
  )
  assert.equal(badChecksRes.ok, false)
  assert.equal(JSON.parse(badChecksRes.result).code, 2)

  for (const forbiddenOp of ['delivery-check-confirm', 'delivery-check-abort']) {
    const internalRes = await tool.execute({ action: 'workflow', op: forbiddenOp }, supExec)
    assert.equal(internalRes.ok, false)
    const internalParsed = JSON.parse(internalRes.result)
    assert.equal(internalParsed.code, 4)
    assert.match(internalParsed.message, /internal_supervisor_op_forbidden/)
  }

  assert.equal(workflowCalls, 0)
})

import assert from 'node:assert/strict'
import { Readable } from 'node:stream'
import { mkdtemp, mkdir, readFile, rm, writeFile } from 'node:fs/promises'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { registerRoutes } from '../lib/http.js'
import { buildCoordinationTool } from '../lib/tools.js'
import { WorkflowBridge } from '../lib/workflow.js'

const root = path.dirname(path.dirname(fileURLToPath(import.meta.url)))
const source = await readFile(path.join(root, 'lib', 'client.js'), 'utf8')

function loadModule() {
  let entry = null
  const React = {
    createElement: () => ({}),
    useState: (value) => [value, () => {}],
    useEffect: () => {},
    useRef: (value) => ({ current: value }),
  }
  const window = { __ModuleLoader__: { load: (value) => { entry = value } } }
  new Function('window', 'require', source)(window, (name) => {
    if (name === 'react') return React
    throw new Error(`unexpected module ${name}`)
  })
  return entry.factory((name) => {
    if (name === 'react') return React
    throw new Error(`unexpected module ${name}`)
  })
}

const client = loadModule()
const layoutDag = client.layoutDag

test('client workflow: an empty graph has no size', () => {
  assert.deepEqual(layoutDag([], []), { width: 0, height: 0, nodes: [], edges: [] })
  assert.deepEqual(layoutDag(undefined, undefined), { width: 0, height: 0, nodes: [], edges: [] })
})

test('client workflow: a chain layers by dependency depth', () => {
  const nodes = [{ id: 'p' }, { id: 'r' }]
  const laid = layoutDag(nodes, [{ from: 'p', to: 'r', kind: 'depends' }])
  const byId = Object.fromEntries(laid.nodes.map((node) => [node.id, node]))
  assert.equal(byId.p.depth, 0)
  assert.equal(byId.r.depth, 1)
  assert.equal(byId.r.y - byId.p.y, 96)
  assert.equal(byId.p.w, 168)
  assert.equal(byId.p.h, 64)
})

test('client workflow: two producers feeding one consumer share a layer', () => {
  const nodes = [{ id: 'a' }, { id: 'b' }, { id: 'c' }]
  const edges = [{ from: 'a', to: 'c' }, { from: 'b', to: 'c' }]
  const laid = layoutDag(nodes, edges)
  const byId = Object.fromEntries(laid.nodes.map((node) => [node.id, node]))
  assert.equal(byId.a.depth, 0)
  assert.equal(byId.b.depth, 0)
  assert.equal(byId.c.depth, 1)
  assert.notEqual(byId.a.x, byId.b.x)
  assert.equal(byId.c.x, byId.a.x)
})

test('client workflow: unknown or self edges are dropped', () => {
  const nodes = [{ id: 'a' }]
  const laid = layoutDag(nodes, [{ from: 'ghost', to: 'a' }, { from: 'a', to: 'a' }, { from: 'a', to: 'ghost' }])
  assert.equal(laid.edges.length, 0)
  assert.equal(laid.nodes.length, 1)
})

test('client workflow: rework edges do not change layering but keep their kind', () => {
  const nodes = [{ id: 'p' }, { id: 'r' }]
  const laid = layoutDag(nodes, [
    { from: 'p', to: 'r', kind: 'review' },
    { from: 'r', to: 'p', kind: 'rework' },
  ])
  const byId = Object.fromEntries(laid.nodes.map((node) => [node.id, node]))
  assert.equal(byId.p.depth, 0)
  assert.equal(byId.r.depth, 1)
  const rework = laid.edges.find((edge) => edge.kind === 'rework')
  assert.ok(rework)
  assert.match(rework.path, /^M /)
})

test('client workflow: layout is deterministic and de-duplicates ids', () => {
  const nodes = [{ id: 'a' }, { id: 'a' }, { id: 'b' }]
  const first = layoutDag(nodes, [{ from: 'a', to: 'b' }])
  const second = layoutDag(nodes, [{ from: 'a', to: 'b' }])
  assert.deepEqual(first, second)
  assert.equal(first.nodes.length, 2)
})

test('client workflow: the canvas bounds cover every node', () => {
  const nodes = [{ id: 'a' }, { id: 'b' }, { id: 'c' }]
  const laid = layoutDag(nodes, [{ from: 'a', to: 'c' }, { from: 'b', to: 'c' }])
  for (const node of laid.nodes) {
    assert.ok(node.x >= 0 && node.x + node.w <= laid.width)
    assert.ok(node.y >= 0 && node.y + node.h <= laid.height)
  }
})

test('client workflow: every rendered edge carries an svg path', () => {
  const laid = layoutDag([{ id: 'a' }, { id: 'b' }], [{ from: 'a', to: 'b', kind: 'depends' }])
  assert.equal(laid.edges.length, 1)
  assert.match(laid.edges[0].path, /^M [\d.]+ [\d.]+ C /)
})

test('client workflow: the module still declares its slots and apply', () => {
  assert.deepEqual(client.inject, ['slots', 'sidebarRightTabs'])
  assert.equal(typeof client.apply, 'function')
  assert.equal(typeof client.layoutDag, 'function')
})

async function createTempWorkspace() {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'mmc-client-wf-'))
  await mkdir(path.join(dir, 'scripts'), { recursive: true })
  await mkdir(path.join(dir, '_work', 'orchestration'), { recursive: true })
  await writeFile(path.join(dir, 'scripts', 'orchestration.py'), '# stub\n', 'utf8')
  await writeFile(path.join(dir, 'scripts', 'eligibility.py'), '# stub\n', 'utf8')
  await writeFile(path.join(dir, 'scripts', 'recovery.py'), '# stub\n', 'utf8')
  return dir
}

function makeCoordinationDeps(workflow, overrides = {}) {
  let acked = false
  return {
    state: {
      available: () => true,
      isAcked: () => acked,
      ackContract: async () => { acked = true; return { epoch: 1 } },
      get: () => ({ supervisor_session: overrides.supervisorSession ?? null }),
    },
    contract: { ok: true, hash: 'hash-v342', ruleCount: 40, text: 'rules', errors: [], version: '3.4.2' },
    logs: { record: async () => null, list: async () => [], summary: () => ({ counts: {} }), markStatus: async () => ({}) },
    status: async () => ({ ok: true }),
    extensions: { list: async () => [] },
    engine: { probe: async () => ({ available: true }), runPlanGate: async () => ({ ok: true }) },
    workflow,
    ...overrides,
  }
}

test('client workflow: apply registers right-sidebar tab, panel, and title slots', () => {
  const tabs = []
  const injections = []
  const registrations = []
  const ctx = {
    effect(fn) { fn() },
    sidebarRightTabs: {
      register(tab) { tabs.push(tab); return () => {} },
    },
    slots: {
      inject(name, factory) { injections.push(name); factory() },
      register(options, component) { registrations.push({ options, component }); return () => {} },
    },
  }
  client.apply(ctx)
  assert.equal(tabs.length, 1)
  assert.equal(tabs[0].id, 'multimodel-coordination')
  assert.deepEqual(injections, ['sidebar.right.pane.tab', 'sidebar.right.pane.tab.title'])
  assert.equal(registrations.length, 2)
  assert.equal(registrations[0].options.key, 'multimodel-coordination')
  assert.equal(registrations[1].options.key, 'multimodel-coordination')
})

test('client workflow: coordination tool contract exposes pure-supervisor, delivery-check, and recover ops (WP4b)', () => {
  const tool = buildCoordinationTool({ deps: makeCoordinationDeps(null) })
  assert.match(tool.description, /pure execution supervisor/i)
  assert.match(tool.description, /Gemini sole producer/i)
  assert.match(tool.description, /GPT independent review-only/i)
  const ops = tool.parameters.properties.op.enum
  assert.ok(ops.includes('delivery-check'))
  assert.ok(ops.includes('recover'))
  assert.ok(!ops.includes('delivery-check-confirm'))
  assert.ok(!ops.includes('delivery-check-abort'))
})

test('client workflow: pure-supervisor delivery-check requires bound supervisor and routes through WorkflowBridge without leaking proofs (WP4a, WP4b)', async () => {
  const dir = await createTempWorkspace()
  const twoPhaseCalls = []
  try {
    const board = {
      task_id: 't1',
      status: 'review',
      revision: 4,
      nodes: [{ id: 'w1', kind: 'work', status: 'review', attempt: 1 }],
    }
    const engine = {
      spawn: async (argv) => {
        if (argv[1] === 'state') return { ok: true, code: '0', stdout: JSON.stringify({ ok: true, task: board }), stderr: '' }
        return { ok: true, code: '0', stdout: JSON.stringify({ ok: true }), stderr: '' }
      },
      runTwoPhaseDeliveryCheck: async (args) => {
        twoPhaseCalls.push(args)
        return {
          ok: true,
          code: 0,
          verdict: 'pass',
          confirm_token: 'secret-token-must-redact',
          confirm_token_sha256: 'sha256-must-redact',
          cleanup_proof: 'proof-must-redact',
          supervisor_proof: 'sup-proof-must-redact',
        }
      },
    }
    const workflow = new WorkflowBridge({
      ctx: { get: () => undefined },
      engine,
      projectRoot: dir,
      homeRoot: dir,
      root: dir,
    })

    // 1. Unbound board/session: contract ack does NOT grant supervisor authority.
    const unboundDeps = makeCoordinationDeps(workflow, { supervisorSession: null })
    const unboundTool = buildCoordinationTool({ deps: unboundDeps })
    const sessionA = { agent: { session: { id: 'sup-1' } } }
    const ack = await unboundTool.execute({ action: 'contract' }, sessionA)
    assert.equal(ack.ok, true)
    const unboundRes = await unboundTool.execute({
      action: 'workflow',
      op: 'delivery-check',
      task: 't1',
      node: 'w1',
      artifact: 'lib/client.js',
      commit: 'abc1234',
      evidence_id: 'ev-1',
      evidence_sha256: 'deadbeef',
      checks: { task_completed: true, artifacts_complete: true, basic_requirements_covered: true, verification_evidence_submitted: true },
    }, sessionA)
    assert.equal(unboundRes.ok, false)
    assert.match(unboundRes.result, /supervisor_binding_missing/)

    // 2. Non-supervisor session is rejected even when supervisor is bound and contract is acknowledged.
    const boundDeps = makeCoordinationDeps(workflow, { supervisorSession: 'sup-1' })
    const boundTool = buildCoordinationTool({ deps: boundDeps })
    const nonSup = { agent: { session: { id: 'other-session' } } }
    await boundTool.execute({ action: 'contract' }, nonSup)
    const nonSupRes = await boundTool.execute({
      action: 'workflow',
      op: 'delivery-check',
      task: 't1',
      node: 'w1',
      artifact: 'lib/client.js',
      commit: 'abc1234',
      evidence_id: 'ev-1',
      evidence_sha256: 'deadbeef',
      checks: { task_completed: true, artifacts_complete: true, basic_requirements_covered: true, verification_evidence_submitted: true },
    }, nonSup)
    assert.equal(nonSupRes.ok, false)
    assert.match(nonSupRes.result, /supervisor_unauthorized/)

    // 3. Authorized supervisor succeeds via WorkflowBridge and redacts sensitive fields.
    const prevSecret = process.env.DSH_SUPERVISOR_PROOF_SECRET
    process.env.DSH_SUPERVISOR_PROOF_SECRET = 'test-secret-v342'
    try {
      const okRes = await boundTool.execute({
        action: 'workflow',
        op: 'delivery-check',
        task: 't1',
        node: 'w1',
        artifact: 'lib/client.js',
        commit: 'abc1234',
        evidence_id: 'ev-1',
        evidence_sha256: 'deadbeef',
        checks: { task_completed: true, artifacts_complete: true, basic_requirements_covered: true, verification_evidence_submitted: true },
      }, sessionA)
      assert.equal(okRes.ok, true, okRes.result)
      const parsed = JSON.parse(okRes.result)
      assert.equal(parsed.op, 'delivery-check')
      assert.equal(parsed.verdict, 'pass')
      assert.equal('confirm_token' in parsed, false)
      assert.equal('confirm_token_sha256' in parsed, false)
      assert.equal('cleanup_proof' in parsed, false)
      assert.equal('supervisor_proof' in parsed, false)
      assert.equal(twoPhaseCalls.length, 1)
      assert.equal(twoPhaseCalls[0].supervisorSession, 'sup-1')
      assert.equal(twoPhaseCalls[0].nodeId, 'w1')
      assert.equal(twoPhaseCalls[0].deliveryCheckArgv.includes('secret-token-must-redact'), false)
    } finally {
      if (prevSecret === undefined) delete process.env.DSH_SUPERVISOR_PROOF_SECRET
      else process.env.DSH_SUPERVISOR_PROOF_SECRET = prevSecret
    }
  } finally {
    await rm(dir, { recursive: true, force: true })
  }
})

test('client workflow: recover op routes through coordination tool and WorkflowBridge with structured statuses (WP4a, WP4b)', async () => {
  const dir = await createTempWorkspace()
  const spawned = []
  try {
    const engine = {
      spawn: async (argv) => {
        spawned.push(argv)
        return {
          ok: true,
          code: '0',
          stdout: JSON.stringify({
            ok: true,
            status: 'needs_delivery_check',
            recovered_tasks: [{ task_id: 't1', action: 'awaiting_delivery_check' }],
            waiting_tasks: [],
            blocked_tasks: [],
          }),
          stderr: '',
        }
      },
    }
    const workflow = new WorkflowBridge({
      ctx: { get: () => undefined },
      engine,
      projectRoot: dir,
      homeRoot: dir,
      root: dir,
    })
    const tool = buildCoordinationTool({ deps: makeCoordinationDeps(workflow) })
    const session = { agent: { session: { id: 'sup-1' } } }
    await tool.execute({ action: 'contract' }, session)
    const res = await tool.execute({ action: 'workflow', op: 'recover', task: 't1' }, session)
    assert.equal(res.ok, true, res.result)
    const body = JSON.parse(res.result)
    assert.equal(body.op, 'recover')
    assert.equal(body.status, 'needs_delivery_check')
    assert.equal(body.recovered_tasks.length, 1)
    assert.ok(spawned[0][0].endsWith('recovery.py'))
    assert.equal(spawned[0][1], 'recover')
  } finally {
    await rm(dir, { recursive: true, force: true })
  }
})

test('client workflow: HTTP workflow control plane enforces pure-supervisor pin/node guards and exposes options (WP4a)', async () => {
  const dir = await createTempWorkspace()
  try {
    const board = {
      task_id: 't1',
      status: 'running',
      revision: 2,
      can_deliver: true,
      nodes: [
        { id: 'w1', kind: 'work', status: 'running', attempt: 1 },
        { id: 'r1', kind: 'review', status: 'pending', attempt: 1, reviews: 'w1' },
      ],
    }
    const ranOps = []
    const engine = {
      spawn: async (argv) => {
        if (argv[0].endsWith('eligibility.py')) {
          return {
            ok: true,
            code: '0',
            stdout: JSON.stringify({
              ok: true,
              task: 't1',
              node: 'w1',
              kind: 'work',
              options: [
                { lane: 'gemini', provider: 'google', model: 'gemini-2.5-pro', eligible: true },
                { lane: 'dsh', provider: 'deepseek', model: 'deepseek-chat', eligible: false, reason: 'rule 40: dsh is pure supervisor' },
              ],
            }),
            stderr: '',
          }
        }
        if (argv[1] === 'state') {
          return { ok: true, code: '0', stdout: JSON.stringify({ ok: true, task: board }), stderr: '' }
        }
        ranOps.push(argv[1])
        return { ok: true, code: '0', stdout: JSON.stringify({ ok: true, commit: 'deadbeef' }), stderr: '' }
      },
    }
    const workflow = new WorkflowBridge({
      ctx: {
        get(name) {
          if (name === 'llm') {
            return {
              listProviders: async () => ['google', 'deepseek'],
              listModels: async (provider) => (
                provider === 'google'
                  ? [{ id: 'gemini-2.5-pro', name: 'Gemini 2.5 Pro' }]
                  : [{ id: 'deepseek-chat', name: 'DeepSeek Chat' }]
              ),
            }
          }
          return undefined
        },
      },
      engine,
      projectRoot: dir,
      homeRoot: dir,
      root: dir,
    })
    workflow.headCommit = async () => 'deadbeef'

    let registeredHandler = null
    registerRoutes(
      {},
      {
        token: 'csrf-123',
        status: async () => ({ ok: true }),
        workflow,
      },
      { register(entry) { registeredHandler = entry.handler } },
    )
    assert.equal(typeof registeredHandler, 'function')

    async function invoke(method, url, bodyObj = null) {
      const req = Readable.from(bodyObj !== null ? [Buffer.from(JSON.stringify(bodyObj))] : [])
      req.method = method
      req.url = url
      req.headers = { host: 'localhost', 'x-coord-token': 'csrf-123' }
      const res = {
        statusCode: 200,
        headers: {},
        body: '',
        setHeader(k, v) { this.headers[k] = v },
        end(chunk) { this.body += String(chunk || '') },
      }
      await registeredHandler(req, res)
      return { status: res.statusCode, json: JSON.parse(res.body) }
    }

    const opts = await invoke('GET', '/_multimodel/workflow/options?task=t1&node=w1')
    assert.equal(opts.status, 200)
    assert.equal(opts.json.options.find((o) => o.lane === 'gemini').eligible, true)
    assert.equal(opts.json.options.find((o) => o.lane === 'dsh').eligible, false)

    const badPin = await invoke('POST', '/_multimodel/workflow/pin', {
      task: 't1',
      node: 'w1',
      lane: 'dsh',
      provider: 'deepseek',
      model: 'deepseek-chat',
      expected_revision: 2,
    })
    assert.equal(badPin.status, 422)
    assert.equal(badPin.json.code, 'rule_violation')

    const deliver = await invoke('POST', '/_multimodel/workflow/node', {
      task: 't1',
      node: 'w1',
      op: 'deliver',
      expected_revision: 2,
    })
    assert.equal(deliver.status, 200)
    assert.equal(deliver.json.ok, true)
    assert.ok(ranOps.includes('deliver'))
  } finally {
    await rm(dir, { recursive: true, force: true })
  }
})

import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { mkdtemp, mkdir, writeFile, rm, utimes } from 'node:fs/promises'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { BoardIndex, boardRootFor, deriveActivity, summariseBoard } from '../lib/board-index.js'
import { WorkflowBridge } from '../lib/workflow.js'

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const ORCHESTRATION_PY = path.join(REPO_ROOT, 'scripts', 'orchestration.py')

function runOrchestration(projectRoot, args) {
  const proc = spawnSync('python', [ORCHESTRATION_PY, ...args, '--project', projectRoot, '--json'], {
    encoding: 'utf8',
  })
  let payload = null
  try {
    payload = JSON.parse((proc.stdout || proc.stderr || '').trim())
  } catch {
    payload = null
  }
  return { status: proc.status, stdout: proc.stdout, stderr: proc.stderr, payload }
}

function board(overrides = {}) {
  return {
    task_id: 'demo',
    title: '季度报告',
    status: 'running',
    revision: 7,
    created_at: '2026-11-17T20:00:00+08:00',
    nodes: [
      { id: 'n1', title: '拆解', kind: 'work', status: 'done', attempt: 1, updated_at: '2026-11-17T20:00:10+08:00', depends_on: [] },
      { id: 'n2', title: '写作', kind: 'work', status: 'running', attempt: 1, updated_at: '2026-11-17T20:00:20+08:00', depends_on: ['n1'], assignee: { lane: 'gemini', provider: 'google', model: 'gemini-4-hydrogen-medium' } },
      { id: 'n3', title: '校对', kind: 'review', reviews: 'n2', status: 'pending', attempt: 1, updated_at: '2026-11-17T20:00:20+08:00', depends_on: ['n2'], assignee: { lane: 'gpt', provider: 'openai', model: 'gpt-5.2-codex' } },
    ],
    history: [
      { at: '2026-11-17T20:00:05+08:00', op: 'init', detail: '季度报告', revision: 1 },
      { at: '2026-11-17T20:00:20+08:00', op: 'start', detail: 'node=n2 attempt=1', revision: 7 },
    ],
    ...overrides,
  }
}

test('boards: a summary carries progress, active nodes and the newest stamp', () => {
  const summary = summariseBoard(board(), 1234)
  assert.equal(summary.task_id, 'demo')
  assert.equal(summary.title, '季度报告')
  assert.equal(summary.status, 'running')
  assert.equal(summary.revision, 7)
  assert.deepEqual(summary.progress, { done: 1, total: 3 })
  assert.deepEqual(summary.active, ['n2'])
  assert.equal(summary.updated_at, '2026-11-17T20:00:20+08:00')
  assert.equal(summary.mtime, 1234)
})

test('boards: a board without a title falls back to its id', () => {
  const summary = summariseBoard({ task_id: 't9', nodes: [] })
  assert.equal(summary.title, 't9')
  assert.deepEqual(summary.progress, { done: 0, total: 0 })
  assert.equal(summary.updated_at, null)
})

test('boards: activity names the running node, the blocked node and the last event', () => {
  const now = Date.parse('2026-11-17T20:01:20+08:00')
  const activity = deriveActivity(board(), now)
  assert.equal(activity.current.length, 1)
  assert.equal(activity.current[0].id, 'n2')
  assert.equal(activity.current[0].assignee.model, 'gemini-4-hydrogen-medium')
  assert.equal(activity.current[0].stale_seconds, 60)
  assert.equal(activity.blocked.length, 1)
  assert.equal(activity.blocked[0].id, 'n3')
  assert.match(activity.blocked[0].reason, /n2\(running\)/)
  assert.equal(activity.last_event.op, 'start')
  assert.equal(activity.stale_seconds, 60)
})

test('boards: the index reads json only, sorts active boards first and skips broken files', async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), 'mmc-boards-'))
  const dir = boardRootFor(root)
  await mkdir(dir, { recursive: true })
  await writeFile(path.join(dir, 'done.json'), JSON.stringify(board({ task_id: 'done', status: 'delivered' })), 'utf8')
  await writeFile(path.join(dir, 'fail.json'), JSON.stringify(board({ task_id: 'fail', status: 'failed' })), 'utf8')
  await writeFile(path.join(dir, 'live.json'), JSON.stringify(board({ task_id: 'live', status: 'running' })), 'utf8')
  await writeFile(path.join(dir, 'broken.json'), 'not json', 'utf8')
  const index = new BoardIndex()
  const listed = await index.list(root)
  assert.equal(listed.root, dir)
  assert.deepEqual(listed.boards.map((item) => item.task_id), ['fail', 'live', 'done'])
  assert.equal(listed.boards.length, 3)
  await rm(root, { recursive: true, force: true })
})

test('boards: an unchanged file is served from cache, a touched one is re-read', async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), 'mmc-boards-'))
  const dir = boardRootFor(root)
  await mkdir(dir, { recursive: true })
  const file = path.join(dir, 'demo.json')
  await writeFile(file, JSON.stringify(board({ revision: 7 })), 'utf8')
  const index = new BoardIndex()
  const first = await index.list(root)
  assert.equal(first.boards[0].revision, 7)
  const second = await index.list(root)
  assert.equal(second.boards[0].revision, 7)
  await writeFile(file, JSON.stringify(board({ revision: 9 })), 'utf8')
  const later = new Date(Date.now() + 5000)
  await utimes(file, later, later)
  const third = await index.list(root)
  assert.equal(third.boards[0].revision, 9)
  await rm(root, { recursive: true, force: true })
})

test('boards: a missing directory is an empty list, not an error', async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), 'mmc-boards-'))
  const index = new BoardIndex()
  const listed = await index.list(root)
  assert.deepEqual(listed.boards, [])
  await rm(root, { recursive: true, force: true })
})

test('boards: v3.4.2 board activity tracks pure supervisor, Gemini producer, lightweight delivery_check and GPT takeover', async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), 'mmc-boards-v342-'))
  const dir = boardRootFor(root)
  await mkdir(dir, { recursive: true })
  const file = path.join(dir, 'v342.json')
  const now = Date.parse('2026-12-29T23:45:00+08:00')

  // Phase 1: Gemini work node finished into review, awaiting supervisor lightweight delivery_check; GPT review blocked
  const awaitingCheck = board({
    task_id: 'v342',
    status: 'reviewing',
    supervisor_session: 'sup-dsh-001',
    can_deliver: false,
    nodes: [
      {
        id: 'n1',
        title: '唯一生产',
        kind: 'work',
        status: 'review',
        attempt: 1,
        updated_at: '2026-12-29T23:44:00+08:00',
        depends_on: [],
        assignee: { lane: 'gemini', provider: 'google', model: 'gemini-4-hydrogen-medium' },
        delivery_check: { verdict: 'pending_confirm', checked_by: 'deepseek', supervisor_session: 'sup-dsh-001' },
      },
      {
        id: 'r1',
        title: '独立评审',
        kind: 'review',
        reviews: 'n1',
        status: 'pending',
        attempt: 1,
        updated_at: '2026-12-29T23:44:00+08:00',
        depends_on: ['n1'],
        assignee: { lane: 'gpt', provider: 'openai', model: 'gpt-5.2-codex' },
      },
    ],
  })
  await writeFile(file, JSON.stringify(awaitingCheck), 'utf8')
  const index = new BoardIndex()
  const listed1 = await index.list(root)
  assert.equal(listed1.boards.length, 1)
  assert.equal(listed1.boards[0].can_deliver, false)
  assert.deepEqual(listed1.boards[0].active, ['n1'])

  const act1 = deriveActivity(awaitingCheck, now)
  assert.equal(act1.current[0].id, 'n1')
  assert.equal(act1.current[0].assignee.lane, 'gemini')
  assert.equal(act1.blocked[0].id, 'r1')
  assert.match(act1.blocked[0].reason, /n1\(review\)/)

  // Phase 2: lightweight delivery_check passed, GPT review node takes over
  const gptTakeover = board({
    task_id: 'v342',
    status: 'reviewing',
    revision: 9,
    supervisor_session: 'sup-dsh-001',
    can_deliver: false,
    nodes: [
      {
        id: 'n1',
        title: '唯一生产',
        kind: 'work',
        status: 'review',
        attempt: 1,
        updated_at: '2026-12-29T23:44:00+08:00',
        depends_on: [],
        assignee: { lane: 'gemini', provider: 'google', model: 'gemini-4-hydrogen-medium' },
        delivery_check: { verdict: 'pass', checked_by: 'deepseek', supervisor_session: 'sup-dsh-001' },
      },
      {
        id: 'r1',
        title: '独立评审',
        kind: 'review',
        reviews: 'n1',
        status: 'running',
        attempt: 1,
        updated_at: '2026-12-29T23:44:30+08:00',
        depends_on: ['n1'],
        assignee: { lane: 'gpt', provider: 'openai', model: 'gpt-5.2-codex' },
      },
    ],
  })
  await writeFile(file, JSON.stringify(gptTakeover), 'utf8')
  const later = new Date(Date.now() + 5000)
  await utimes(file, later, later)
  const listed2 = await index.list(root)
  assert.deepEqual(listed2.boards[0].active, ['n1', 'r1'])

  const act2 = deriveActivity(gptTakeover, now)
  assert.equal(act2.current.length, 2)
  assert.equal(act2.current[1].id, 'r1')
  assert.equal(act2.current[1].assignee.lane, 'gpt')
  assert.equal(act2.blocked.length, 0)

  await rm(root, { recursive: true, force: true })
})

test('boards: orchestration.py enforces Gemini-only work/integrate/rework and blocks DeepSeek/GPT production or remediation', async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), 'mmc-boards-orch-'))
  const receipts = path.join(root, '_work', 'receipts.jsonl')
  const nodesFile = path.join(root, '_work', 'nodes.json')
  await mkdir(path.join(root, '_work'), { recursive: true })

  const initRes = runOrchestration(root, ['init', '--task', 't-v342', '--title', 'v342 board', '--expected-revision', '0', '--receipts', receipts])
  assert.equal(initRes.status, 0, initRes.stderr)

  await writeFile(nodesFile, JSON.stringify([
    { id: 'w1', title: 'work', kind: 'work', depends_on: [] },
    { id: 'i1', title: 'integrate', kind: 'integrate', depends_on: ['w1'] },
    { id: 'r1', title: 'review', kind: 'review', reviews: 'w1', depends_on: ['w1'] },
  ]), 'utf8')
  const planRes = runOrchestration(root, ['plan', '--task', 't-v342', '--nodes-file', nodesFile, '--expected-revision', '1', '--receipts', receipts])
  assert.equal(planRes.status, 0, planRes.stderr)

  // DeepSeek and GPT (codex) are forbidden on work and integrate nodes
  for (const [node, lane, provider, model] of [
    ['w1', 'dsh', 'deepseek-account', 'deepseek-flash'],
    ['w1', 'codex', 'openai', 'gpt-5.2-codex'],
    ['i1', 'dsh', 'deepseek-account', 'deepseek-flash'],
    ['i1', 'codex', 'openai', 'gpt-5.2-codex'],
  ]) {
    const res = runOrchestration(root, [
      'assign', '--task', 't-v342', '--node', node,
      '--lane', lane, '--provider', provider, '--model', model,
      '--expected-revision', '2', '--receipts', receipts,
    ])
    assert.notEqual(res.status, 0, `expected ${lane} on ${node} to be rejected`)
    assert.match(res.payload?.message || res.stderr, /can only be owned by gemini/)
  }

  // Gemini is admitted on work and integrate nodes
  const assignW1 = runOrchestration(root, [
    'assign', '--task', 't-v342', '--node', 'w1',
    '--lane', 'gemini', '--provider', 'google', '--model', 'gemini-4-hydrogen-medium',
    '--expected-revision', '2', '--receipts', receipts,
  ])
  assert.equal(assignW1.status, 0, assignW1.stderr)

  const assignI1 = runOrchestration(root, [
    'assign', '--task', 't-v342', '--node', 'i1',
    '--lane', 'gemini', '--provider', 'google', '--model', 'gemini-4-hydrogen-medium',
    '--expected-revision', '3', '--receipts', receipts,
  ])
  assert.equal(assignI1.status, 0, assignI1.stderr)

  // Review node can only be owned by gpt (rejects dsh and gemini)
  for (const [lane, provider, model] of [
    ['dsh', 'deepseek-account', 'deepseek-flash'],
    ['gemini', 'google', 'gemini-4-hydrogen-medium'],
  ]) {
    const badRev = runOrchestration(root, [
      'assign', '--task', 't-v342', '--node', 'r1',
      '--lane', lane, '--provider', provider, '--model', model,
      '--expected-revision', '4', '--receipts', receipts,
    ])
    assert.notEqual(badRev.status, 0, `expected ${lane} on review node r1 to be rejected`)
    assert.match(badRev.payload?.message || badRev.stderr, /can only be owned by gpt/)
  }

  const assignR1 = runOrchestration(root, [
    'assign', '--task', 't-v342', '--node', 'r1',
    '--lane', 'codex', '--provider', 'openai', '--model', 'gpt-5.2-codex',
    '--expected-revision', '4', '--receipts', receipts,
  ])
  assert.equal(assignR1.status, 0, assignR1.stderr)

  // Verify BoardIndex reads the real orchestration.py board cleanly
  const index = new BoardIndex()
  const listed = await index.list(root)
  assert.equal(listed.boards.length, 1)
  assert.equal(listed.boards[0].task_id, 't-v342')
  assert.equal(listed.boards[0].revision, 5)

  await rm(root, { recursive: true, force: true })
})

test('boards: GPT review takeover is blocked before lightweight delivery-check passes', async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), 'mmc-boards-dc-'))
  const receipts = path.join(root, '_work', 'receipts.jsonl')
  const nodesFile = path.join(root, '_work', 'nodes.json')
  await mkdir(path.join(root, '_work'), { recursive: true })

  assert.equal(runOrchestration(root, ['init', '--task', 't-dc', '--title', 'delivery check gate', '--expected-revision', '0', '--receipts', receipts]).status, 0)
  await writeFile(nodesFile, JSON.stringify([
    { id: 'w1', title: 'work', kind: 'work', depends_on: [] },
    { id: 'r1', title: 'review', kind: 'review', reviews: 'w1', depends_on: ['w1'] },
  ]), 'utf8')
  assert.equal(runOrchestration(root, ['plan', '--task', 't-dc', '--nodes-file', nodesFile, '--expected-revision', '1', '--receipts', receipts]).status, 0)
  assert.equal(runOrchestration(root, ['assign', '--task', 't-dc', '--node', 'w1', '--lane', 'gemini', '--provider', 'google', '--model', 'gemini-4-hydrogen-medium', '--expected-revision', '2', '--receipts', receipts]).status, 0)
  assert.equal(runOrchestration(root, ['assign', '--task', 't-dc', '--node', 'r1', '--lane', 'codex', '--provider', 'openai', '--model', 'gpt-5.2-codex', '--expected-revision', '3', '--receipts', receipts]).status, 0)
  assert.equal(runOrchestration(root, ['start', '--task', 't-dc', '--node', 'w1', '--expected-revision', '4', '--receipts', receipts]).status, 0)
  assert.equal(runOrchestration(root, ['result', '--task', 't-dc', '--node', 'w1', '--summary', 'produced by gemini', '--artifact', 'a.txt', '--commit', 'abc1234', '--no-subagent', '--expected-revision', '5', '--receipts', receipts]).status, 0)

  const startR1 = runOrchestration(root, [
    'start', '--task', 't-dc', '--node', 'r1',
    '--expected-revision', '6', '--receipts', receipts,
  ])
  assert.notEqual(startR1.status, 0)
  assert.match(startR1.payload?.message || startR1.stderr, /delivery_check_required/)

  await rm(root, { recursive: true, force: true })
})

test('boards: WorkflowBridge blocks DeepSeek/GPT on work/integrate/rework while admitting Gemini', async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), 'mmc-boards-bridge-'))
  await mkdir(path.join(root, 'scripts'), { recursive: true })
  await writeFile(path.join(root, 'scripts', 'orchestration.py'), '# stub\n', 'utf8')
  await writeFile(path.join(root, 'scripts', 'eligibility.py'), '# stub\n', 'utf8')
  await mkdir(boardRootFor(root), { recursive: true })

  const boardState = {
    task_id: 't-br',
    title: 'bridge test',
    status: 'running',
    revision: 3,
    nodes: [
      { id: 'w1', title: 'work', kind: 'work', status: 'rework', attempt: 1, depends_on: [] },
      { id: 'i1', title: 'integrate', kind: 'integrate', status: 'pending', attempt: 1, depends_on: ['w1'] },
    ],
  }
  await writeFile(path.join(boardRootFor(root), 't-br.json'), JSON.stringify(boardState), 'utf8')

  const calls = []
  const bridge = new WorkflowBridge({
    ctx: { get: () => undefined },
    engine: {
      spawn: async (argv) => {
        calls.push(argv)
        if (argv[1] === 'state') {
          return { ok: true, code: '0', stdout: JSON.stringify({ ok: true, code: 0, message: 'ok', task: boardState }), stderr: '' }
        }
        return { ok: true, code: '0', stdout: JSON.stringify({ ok: true, code: 0, message: 'ok' }), stderr: '' }
      },
    },
    projectRoot: root,
    homeRoot: root,
    root,
  })

  const dsRework = await bridge.run('pin', {
    task: 't-br', node: 'w1', lane: 'dsh', provider: 'deepseek-account', model: 'deepseek-flash', expected_revision: 3,
  })
  assert.equal(dsRework.ok, false)
  assert.equal(dsRework.code, 'rule_violation')
  assert.equal(dsRework.rule, '40')
  assert.equal(dsRework.detail, 'deepseek_gpt_forbidden')

  const gptIntegrate = await bridge.run('assign', {
    task: 't-br', node: 'i1', lane: 'codex', provider: 'openai', model: 'gpt-5.2-codex', expected_revision: 3,
  })
  assert.equal(gptIntegrate.ok, false)
  assert.equal(gptIntegrate.code, 'rule_violation')
  assert.equal(gptIntegrate.rule, '40')
  assert.equal(gptIntegrate.detail, 'deepseek_gpt_forbidden')

  assert.equal(calls.filter((argv) => argv[1] === 'assign' || argv[1] === 'pin').length, 0)

  const geminiRework = await bridge.run('pin', {
    task: 't-br', node: 'w1', lane: 'gemini', provider: 'google', model: 'gemini-4-hydrogen-medium', expected_revision: 3,
  })
  assert.equal(geminiRework.ok, true)
  assert.equal(calls.filter((argv) => argv[1] === 'pin').length, 1)

  await bridge.close()
  await rm(root, { recursive: true, force: true })
})

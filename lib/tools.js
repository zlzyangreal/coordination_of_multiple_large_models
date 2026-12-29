export function sessionId(exec) {
  const value = exec?.agent?.session?.id
  return typeof value === 'string' && value.length > 0 ? value : null
}

const DELIVERY_CHECK_KEYS = [
  'task_completed',
  'artifacts_complete',
  'basic_requirements_covered',
  'verification_evidence_submitted',
]

const SENSITIVE_RESPONSE_KEYS = new Set([
  'confirm_token',
  'confirm_token_sha256',
  'cleanup_proof',
  'supervisor_proof',
  'proof_secret',
  'nonce',
  'cleanup_nonce',
])

const SUPERVISOR_ONLY_OPS = new Set([
  'delivery-check',
  'delivery-check-confirm',
  'delivery-check-abort',
])

function redactSensitive(value) {
  if (Array.isArray(value)) return value.map(redactSensitive)
  if (!value || typeof value !== 'object') return value
  const out = {}
  for (const [key, item] of Object.entries(value)) {
    if (SENSITIVE_RESPONSE_KEYS.has(key)) continue
    out[key] = redactSensitive(item)
  }
  return out
}

function validateDeliveryCheckArgs(args) {
  if (args.verdict !== undefined) {
    return 'verdict_override_forbidden: delivery-check verdict is server-derived'
  }
  for (const field of ['task', 'node', 'artifact', 'commit', 'evidence_id', 'evidence_sha256']) {
    if (typeof args[field] !== 'string' || !args[field].trim()) {
      return `${field} is required for delivery-check`
    }
  }
  const checks = args.checks
  if (!checks || typeof checks !== 'object' || Array.isArray(checks)) {
    return 'checks object is required for delivery-check'
  }
  const keys = Object.keys(checks)
  if (keys.length !== DELIVERY_CHECK_KEYS.length) {
    return 'checks must contain exactly the 4 required boolean fields'
  }
  for (const key of DELIVERY_CHECK_KEYS) {
    if (typeof checks[key] !== 'boolean') {
      return `checks.${key} must be a boolean`
    }
  }
  return null
}

function authorizeSupervisor(deps, sid, exec) {
  if (!sid) {
    return { ok: false, code: 'supervisor_auth_required', message: 'supervisor_auth_required: missing session identity' }
  }
  if (typeof deps.state?.isSupervisor === 'function') {
    if (!deps.state.isSupervisor(sid, exec)) {
      return { ok: false, code: 'supervisor_unauthorized', message: 'supervisor_unauthorized: caller session is not an authorized supervisor' }
    }
    return { ok: true, supervisorSession: sid }
  }
  if (typeof deps.supervisor?.isAuthorized === 'function') {
    if (!deps.supervisor.isAuthorized(sid, exec)) {
      return { ok: false, code: 'supervisor_unauthorized', message: 'supervisor_unauthorized: caller session is not an authorized supervisor' }
    }
    return { ok: true, supervisorSession: sid }
  }
  const stateRecord = typeof deps.state?.get === 'function' ? deps.state.get() : null
  const boundSupervisor = (
    (typeof stateRecord?.supervisor_session === 'string' && stateRecord.supervisor_session.trim())
    || (typeof stateRecord?.supervisorSession === 'string' && stateRecord.supervisorSession.trim())
    || (typeof deps.supervisorSession === 'string' && deps.supervisorSession.trim())
    || (typeof deps.supervisor?.sessionId === 'string' && deps.supervisor.sessionId.trim())
    || ''
  )
  if (!boundSupervisor) {
    return {
      ok: false,
      code: 'supervisor_binding_missing',
      message: 'supervisor_binding_missing: supervisor binding must be established by a trusted host or governance authority',
    }
  }
  if (sid !== boundSupervisor) {
    return {
      ok: false,
      code: 'supervisor_unauthorized',
      message: 'supervisor_unauthorized: caller session does not match bound supervisor',
    }
  }
  return { ok: true, supervisorSession: boundSupervisor }
}

const TOOL_PARAMETERS = {
  type: 'object',
  additionalProperties: false,
  required: ['action'],
  properties: {
    action: { type: 'string', enum: ['contract', 'status', 'gate', 'logs', 'extensions', 'workflow'] },
    kind: { type: 'string', enum: ['plan'] },
    project: { type: 'string' },
    limit: { type: 'integer', minimum: 1, maximum: 200 },
    priority: { type: 'string' },
    issueId: { type: 'string' },
    status: { type: 'string', enum: ['open', 'investigating', 'planned', 'resolved', 'deferred', 'wont_fix'] },
    note: { type: 'string' },
    task: { type: 'string' },
    node: { type: 'string' },
    op: {
      type: 'string',
      enum: [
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
      ],
    },
    lane: { type: 'string' },
    provider: { type: 'string' },
    model: { type: 'string' },
    title: { type: 'string' },
    nodes_file: { type: 'string' },
    summary: { type: 'string' },
    artifact: { type: 'string' },
    commit: { type: 'string' },
    evidence_id: { type: 'string' },
    evidence_sha256: { type: 'string' },
    request_id: { type: 'string' },
    checks: {
      type: 'object',
      additionalProperties: false,
      required: DELIVERY_CHECK_KEYS,
      properties: {
        task_completed: { type: 'boolean' },
        artifacts_complete: { type: 'boolean' },
        basic_requirements_covered: { type: 'boolean' },
        verification_evidence_submitted: { type: 'boolean' },
      },
    },
    child_session: { type: 'string' },
    child_model: { type: 'string' },
    verdict: { type: 'string', enum: ['pass', 'fail'] },
    findings_file: { type: 'string' },
    by: { type: 'string' },
    reason: { type: 'string' },
    fallback_reason: { type: 'string', enum: ['unavailable', 'quota_exhausted', 'repeated_failure'] },
    expected_revision: { type: 'integer', minimum: 0 },
  },
}

const TOOL_OUTPUT = {
  type: 'object',
  additionalProperties: false,
  required: ['ok', 'action', 'result'],
  properties: {
    ok: { type: 'boolean' },
    action: { type: 'string' },
    result: { type: 'string' },
  },
}

function text(value) {
  return typeof value === 'string' ? value : JSON.stringify(value, null, 2)
}

/** The single model-facing entry point while the switch is ON. */
export function buildCoordinationTool({ deps }) {
  return {
    name: 'coordination',
    description: 'Multi-model coordination control: DeepSeek pure execution supervisor (planning, lightweight delivery-check, recover; never produces or remediates); Gemini sole producer + technical research/solution design (owns all work and rework); GPT independent review-only advisor (never plans, produces, or remediates). Acknowledge the rule contract first; the host denies every other tool until acknowledged.',
    parameters: TOOL_PARAMETERS,
    output: {
      schema: TOOL_OUTPUT,
      render: (_args, value) => [{ type: 'text', text: String(value?.result ?? '') }],
    },
    async execute(args, exec) {
      const action = String(args.action)
      const sid = sessionId(exec)
      try {
        if (action === 'status') {
          return { ok: true, action, result: text(await deps.status()) }
        }
        if (!deps.state.available()) {
          return { ok: false, action, result: 'pending_verification: the running package must be verified and explicitly activated first' }
        }
        if (action === 'contract') {
          if (!deps.contract.ok) {
            return { ok: false, action, result: `contract_invalid: ${deps.contract.errors.join('; ')}` }
          }
          if (!sid) {
            await deps.logs.record({
              kind: 'runtime', priority: 'I0', eventType: 'contract.session_missing',
              summary: 'session identity was unavailable; contract acknowledgement refused',
              impact: 'controlled tools stay denied', suggestedAction: 'report the host bug; do not retry blindly',
            })
            return { ok: false, action, result: 'session_identity_unavailable' }
          }
          const receipt = await deps.state.ackContract(sid, deps.contract.hash)
          return {
            ok: true,
            action,
            result: `contract acknowledged for session ${sid} (${deps.contract.ruleCount} rules, hash ${deps.contract.hash.slice(0, 12)}, epoch ${receipt.epoch}). Proceed under the contract.`,
          }
        }
        if (!deps.contract.ok) {
          return { ok: false, action, result: `contract_invalid: ${deps.contract.errors.join('; ')}` }
        }
        if (!sid || !deps.state.isAcked(sid, deps.contract.hash)) {
          return { ok: false, action, result: 'contract_not_acknowledged: call coordination({action:"contract"}) first' }
        }
        if (action === 'gate') {
          if (args.kind !== 'plan') return { ok: false, action, result: 'unsupported gate kind; v1 supports only "plan"' }
          const outcome = await deps.engine.runPlanGate(args.project || undefined)
          return { ok: outcome.ok, action, result: text({ code: outcome.code, report: outcome.report, stderr: outcome.stderr || null }) }
        }
        if (action === 'logs') {
          if (args.issueId) {
            if (!args.status) return { ok: false, action, result: 'status is required with issueId' }
            const issue = await deps.logs.markStatus({ issueId: args.issueId, status: args.status, note: args.note || null })
            return { ok: true, action, result: text(issue) }
          }
          if (args.priority || args.limit) {
            const rows = await deps.logs.list({ limit: args.limit || 50, priority: args.priority || null })
            return { ok: true, action, result: text(rows) }
          }
          return { ok: true, action, result: text(deps.logs.summary()) }
        }
        if (action === 'extensions') {
          return { ok: true, action, result: text(await deps.extensions.list()) }
        }
        if (action === 'workflow') {
          if (!deps.workflow) {
            return { ok: false, action, result: JSON.stringify({ ok: false, code: 'workflow_unavailable', message: 'workflow unavailable' }, null, 2) }
          }
          const op = String(args.op || '')
          let payload = args.op === 'result' ? { ...args, parent_session: sid } : args
          if (SUPERVISOR_ONLY_OPS.has(op)) {
            if (op !== 'delivery-check') {
              return {
                ok: false,
                action,
                result: JSON.stringify({ ok: false, code: 4, message: `internal_supervisor_op_forbidden: ${op} cannot be invoked directly` }, null, 2),
              }
            }
            const auth = authorizeSupervisor(deps, sid, exec)
            if (!auth.ok) {
              return {
                ok: false,
                action,
                result: JSON.stringify({ ok: false, code: 4, reason: auth.code, message: auth.message }, null, 2),
              }
            }
            const validationError = validateDeliveryCheckArgs(args)
            if (validationError) {
              return {
                ok: false,
                action,
                result: JSON.stringify({ ok: false, code: 2, message: validationError }, null, 2),
              }
            }
            payload = { ...args, supervisor_session: auth.supervisorSession }
          }
          const value = redactSensitive(await deps.workflow.run(args.op, payload))
          return { ok: value?.ok === true, action, result: JSON.stringify(value, null, 2) }
        }
        return { ok: false, action, result: `unknown action: ${action}` }
      } catch (error) {
        return { ok: false, action, result: `error: ${String(error?.message || error).slice(0, 300)}` }
      }
    },
  }
}

/**
 * Monotonic guard: while ON, nothing but `coordination status|contract` runs until the contract is
 * acknowledged. An invalid contract denies every tool except status. A missing session id is a
 * hard denial, not a shared fallback bucket.
 */
export function registerContractGuard(ctx, { state, contract }) {
  return ctx.tools.guard((exec) => {
    const logicallyEnabled = typeof state.logicallyEnabled === 'function'
      ? state.logicallyEnabled()
      : state.available()
    if (!logicallyEnabled) return undefined
    const name = String(exec?.name || '')
    const action = name === 'coordination' ? String(exec?.arguments?.action || '') : ''
    if (name === 'coordination' && action === 'status') return undefined
    if (!contract.ok) {
      return 'CONTRACT INVALID: the 40-rule contract failed validation. Call coordination({action:"status"}) for details; every other tool is blocked (I0).'
    }
    if (!state.available()) {
      return 'PENDING VERIFICATION: the running package has not been verified and explicitly activated. Call coordination({action:"status"}) for details; other tools are blocked.'
    }
    const sid = sessionId(exec)
    if (!sid) return 'session_identity_unavailable: cannot bind the rule contract to this session; controlled tool calls are blocked (I0).'
    if (name === 'coordination' && action === 'contract') return undefined
    if (!state.isAcked(sid, contract.hash)) {
      return 'Rule contract not loaded for this session. Call coordination({action:"contract"}) before any other tool.'
    }
    return undefined
  })
}

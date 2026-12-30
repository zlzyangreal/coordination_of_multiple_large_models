import { spawn as cpSpawn } from 'node:child_process'
import { createHash, createHmac, randomBytes } from 'node:crypto'
import { cp, mkdtemp, rm } from 'node:fs/promises'
import os from 'node:os'
import path from 'node:path'
import { runtimeDigest } from './paths.js'

const EXIT_MEANING = {
  0: 'ok',
  3: 'no_review_or_state',
  4: 'stale_or_mixed_evidence',
  5: 'open_high_or_medium_finding',
  6: 'not_independent',
}

const MAX_STDIO_BYTES = 256 * 1024
const DEFAULT_PROOF_TTL_MS = 30_000
const DEFAULT_ABORT_TIMEOUT_MS = 15_000
const PIPE_NAME_PREFIX = '\\\\.\\pipe\\'
const PIPE_SEGMENT_RE = /^[A-Za-z0-9._-]+$/

const ALLOWLISTED_PROOF_CODES = new Set([
  'ok',
  'ABORT_ERR',
  'ENOENT',
  'ETIMEDOUT',
  'ERR',
  'ERR_CHILD_PROCESS_STDIO_MAXBUFFER',
  'no_review_or_state',
  'stale_or_mixed_evidence',
  'open_high_or_medium_finding',
  'not_independent',
  'proof_payload_missing',
  'proof_argv_forbidden',
  'proof_channel_unavailable',
  'proof_peer_mismatch',
  'proof_host_pid_mismatch',
  'proof_cleanup_failed',
  'proof_cleanup_and_abort_failed',
  'confirm_token_unavailable',
  'delivery_check_failed',
  'invalid_response',
  'exit_1',
  'exit_2',
  'exit_3',
  'exit_4',
  'exit_5',
  'exit_6',
])

function aborted() {
  return { ok: false, code: 'ABORT_ERR', report: null, stdout: '', stderr: 'aborted' }
}

/** Sort object keys recursively so JSON matches Python json.dumps(..., sort_keys=True, separators=(",", ":")). */
function sortKeysDeep(value) {
  if (Array.isArray(value)) return value.map(sortKeysDeep)
  if (value && typeof value === 'object' && Object.getPrototypeOf(value) === Object.prototype) {
    const out = {}
    for (const key of Object.keys(value).sort()) {
      out[key] = sortKeysDeep(value[key])
    }
    return out
  }
  return value
}

/** Canonical compact JSON serialization for HMAC proof signing. */
export function canonicalJson(value) {
  return JSON.stringify(sortKeysDeep(value))
}

/** Compute lowercase SHA-256 hex digest of UTF-8 text. */
export function sha256Hex(text) {
  return createHash('sha256').update(String(text), 'utf8').digest('hex')
}

/** Generate high-entropy CSPRNG hex token. */
export function generateHighEntropyToken(bytes = 32) {
  return randomBytes(bytes).toString('hex')
}

/** Sign a proof payload object (excluding signature) with HMAC-SHA256. */
export function signProofPayload(payload, secret) {
  if (!secret || typeof secret !== 'string') {
    throw new Error('proof_signing_secret_missing')
  }
  const body = {}
  for (const [k, v] of Object.entries(payload || {})) {
    if (k !== 'signature') body[k] = v
  }
  const signature = createHmac('sha256', Buffer.from(secret, 'utf8'))
    .update(canonicalJson(body), 'utf8')
    .digest('hex')
  return { ...body, signature }
}

/** Sanitize public text by removing tokens, digests, proof JSON fields, and raw pipe/transport paths. */
function redactSensitiveText(text, secrets = []) {
  let out = String(text ?? '')
  for (const item of secrets) {
    if (typeof item === 'string' && item.length >= 8) {
      out = out.split(item).join('[REDACTED]')
    }
  }
  out = out.replace(/\\\\\.\\pipe\\[A-Za-z0-9._-]+/g, '[REDACTED_PIPE]')
  out = out.replace(
    /"(confirm_token_sha256|confirm_token|cleanup_proof|signature|cleanup_nonce|nonce)"\s*:\s*"[^"]*"/gi,
    '"$1":"[REDACTED]"',
  )
  out = out.replace(
    /\b(confirm_token_sha256|confirm_token|cleanup_proof|signature|cleanup_nonce)\b\s*[:=]\s*[^\s,;}\]]+/gi,
    '$1=[REDACTED]',
  )
  return out
}

/** Normalize a proof-operation status code to the public allowlist. */
function toAllowlistedProofCode(code, ok = false) {
  if (ok) return 'ok'
  const raw = String(code ?? 'ERR')
  if (ALLOWLISTED_PROOF_CODES.has(raw)) return raw
  const num = Number(raw)
  if (Number.isInteger(num)) {
    if (EXIT_MEANING[num]) return EXIT_MEANING[num]
    const exitCode = `exit_${num}`
    if (ALLOWLISTED_PROOF_CODES.has(exitCode)) return exitCode
  }
  return 'ERR'
}

/** Validate positive integer host PID. */
function assertValidHostPid(hostPid) {
  if (!Number.isInteger(hostPid) || hostPid <= 0) {
    throw new Error('host_pid_invalid')
  }
  return hostPid
}

/** Parse and validate canonical orchestration.py JSON response (`{ ok: true, task: ... }`). */
function parseCanonicalTaskResponse(stdout, { expectedTaskId, expectedNodeId, expectedAttempt, expectedRequestId }) {
  if (typeof stdout !== 'string' || !stdout.trim()) {
    return { ok: false, error: 'invalid_response' }
  }
  let parsed = null
  try {
    const idx = stdout.indexOf('{')
    if (idx >= 0) parsed = JSON.parse(stdout.slice(idx))
  } catch {
    parsed = null
  }
  if (!parsed || typeof parsed !== 'object' || parsed.ok !== true || !parsed.task || typeof parsed.task !== 'object') {
    return { ok: false, error: 'invalid_response' }
  }
  const task = parsed.task
  if (expectedTaskId && task.task_id !== undefined && task.task_id !== expectedTaskId) {
    return { ok: false, error: 'task_id_mismatch' }
  }
  if (!Number.isInteger(task.revision) || task.revision < 1) {
    return { ok: false, error: 'invalid_revision' }
  }
  const nodeRecord = Array.isArray(task.nodes) ? task.nodes.find((n) => n && n.id === expectedNodeId) : null
  if (!nodeRecord || nodeRecord.attempt !== expectedAttempt) {
    return { ok: false, error: 'node_attempt_mismatch' }
  }
  const dc = nodeRecord.delivery_check
  if (!dc || typeof dc !== 'object') {
    return { ok: false, error: 'delivery_check_missing' }
  }
  if (dc.request_id !== expectedRequestId || dc.attempt !== expectedAttempt) {
    return { ok: false, error: 'delivery_check_binding_mismatch' }
  }
  if (dc.node_id !== undefined && dc.node_id !== expectedNodeId) {
    return { ok: false, error: 'delivery_check_binding_mismatch' }
  }
  if (dc.task_id !== undefined && expectedTaskId && dc.task_id !== expectedTaskId) {
    return { ok: false, error: 'delivery_check_binding_mismatch' }
  }
  return {
    ok: true,
    task,
    node: nodeRecord,
    deliveryCheck: dc,
    revision: task.revision,
    verdict: dc.verdict ?? null,
  }
}

/** Return a copy of argv with `--expected-revision <rev>` updated if present. */
function withExpectedRevision(argv, revision) {
  if (!Array.isArray(argv)) return argv
  const out = [...argv]
  const idx = out.indexOf('--expected-revision')
  if (idx >= 0 && idx + 1 < out.length) {
    out[idx + 1] = String(revision)
  }
  return out
}

/** Derive delivery-check-release argv from explicit releaseArgv or confirmArgv. */
function resolveReleaseArgv(releaseArgv, confirmArgv, revision) {
  if (Array.isArray(releaseArgv)) {
    return withExpectedRevision(releaseArgv, revision)
  }
  if (!Array.isArray(confirmArgv)) return null
  const idx = confirmArgv.indexOf('delivery-check-confirm')
  if (idx < 0) return null
  const derived = [...confirmArgv]
  derived[idx] = 'delivery-check-release'
  return withExpectedRevision(derived, revision)
}

/** Return a copy of abort argv ensuring `--revoke` and `--reason` are present for pass/pending invalidation. */
function withAbortRevokeArgs(argv, reason = 'proof_cleanup_failed') {
  if (!Array.isArray(argv)) return argv
  const out = [...argv]
  if (!out.includes('--revoke')) {
    out.push('--revoke')
  }
  if (!out.includes('--reason')) {
    out.push('--reason', String(reason || 'proof_cleanup_failed').slice(0, 120))
  }
  return out
}

/** Require affirmative acknowledgement from subprocess.writeStdin. */
function isAffirmativeWriteAck(ack) {
  return ack === true || (ack !== null && typeof ack === 'object' && ack.ok === true)
}

/** Require affirmative end/drain acknowledgement from pipeConn.end. */
function isAffirmativeEndAck(ack) {
  if (ack === true) return true
  if (!ack || typeof ack !== 'object') return false
  if (ack.ok === false || ack.closed === false || ack.eof === false) return false
  return ack.ok === true || ack.eof === true || ack.ended === true || ack.drained === true || ack.closed === true
}

/** Require affirmative close/release acknowledgement from closeStdin / pipeConn.close / pipeServer.close. */
function isAffirmativeCloseAck(ack) {
  if (ack === true) return true
  if (!ack || typeof ack !== 'object') return false
  if (ack.ok === false || ack.closed === false || ack.released === false) return false
  return ack.closed === true || ack.released === true || ack.eof === true
}

/** End a Writable stdin stream, wait for flush/finish, destroy/release it, and verify close/release. */
async function closeAndVerifyStdinStream(stream, data = null, { closeTimeoutMs = 500 } = {}) {
  if (!stream || typeof stream.end !== 'function') return false
  let errored = Boolean(stream.errored)
  let finished = Boolean(stream.writableFinished)
  let closed = Boolean(stream.closed || stream.destroyed)

  const onError = () => { errored = true }
  const onFinish = () => { finished = true }
  const onClose = () => { closed = true }

  stream.on?.('error', onError)
  stream.on?.('finish', onFinish)
  stream.on?.('close', onClose)

  try {
    await new Promise((resolve) => {
      let settled = false
      const done = () => {
        if (settled) return
        settled = true
        resolve()
      }
      try {
        if (data !== null && data !== undefined) {
          stream.end(data, () => {
            finished = true
            done()
          })
        } else {
          stream.end(() => {
            finished = true
            done()
          })
        }
      } catch {
        errored = true
        done()
      }
    })

    if (!errored && !closed && !stream.closed && !stream.destroyed) {
      if (typeof stream.destroy === 'function') {
        try {
          stream.destroy()
        } catch {
          errored = true
        }
      }
      if (!closed && !stream.closed && !stream.destroyed && typeof stream.once === 'function') {
        await new Promise((resolve) => {
          const timer = setTimeout(resolve, closeTimeoutMs)
          timer.unref?.()
          stream.once('close', () => {
            clearTimeout(timer)
            closed = true
            resolve()
          })
        })
      }
    }

    const released = Boolean(closed || stream.closed === true || stream.destroyed === true)
    return Boolean(finished && !errored && released && stream.writableFinished !== false)
  } finally {
    stream.off?.('error', onError)
    stream.off?.('finish', onFinish)
    stream.off?.('close', onClose)
    stream.removeListener?.('error', onError)
    stream.removeListener?.('finish', onFinish)
    stream.removeListener?.('close', onClose)
  }
}

/** Best-effort in-memory zeroization for Buffers and sensitive object fields. */
function zeroizeBuffer(buf) {
  if (Buffer.isBuffer(buf)) buf.fill(0)
}

function zeroizeFields(obj, fields) {
  if (!obj || typeof obj !== 'object') return
  for (const field of fields) {
    if (field in obj) {
      if (Buffer.isBuffer(obj[field])) obj[field].fill(0)
      obj[field] = null
    }
  }
}

/** Build and sign a phase-2 cleanup_proof bound to node, attempt, request_id, pending_revision, host_pid, and confirm_token. */
export function buildCleanupProof({
  issuer = 'dsh_host',
  supervisorSession,
  projectRoot,
  taskId,
  nodeId,
  attempt,
  requestId,
  pendingRevision,
  confirmToken,
  hostPid = process.pid,
  secret,
  ttlMs = DEFAULT_PROOF_TTL_MS,
}) {
  if (!confirmToken || typeof confirmToken !== 'string') {
    throw new Error('confirm_token_unavailable')
  }
  const verifiedHostPid = assertValidHostPid(hostPid)
  const now = Date.now()
  const boundedTtl = Math.min(Math.max(1000, Number(ttlMs) || DEFAULT_PROOF_TTL_MS), 60_000)
  return signProofPayload({
    issuer,
    op: 'delivery-check-confirm',
    supervisor_session: supervisorSession,
    project_root: projectRoot,
    task_id: taskId,
    node_id: nodeId,
    attempt,
    request_id: requestId,
    pending_revision: pendingRevision,
    host_pid: verifiedHostPid,
    confirm_token: confirmToken,
    cleanup_status: 'cleaned',
    cleanup_nonce: generateHighEntropyToken(16),
    issued_at: new Date(now).toISOString(),
    expires_at: new Date(now + boundedTtl).toISOString(),
  }, secret)
}

/** Build and sign a phase-3 host release attestation proof bound to node, attempt, request_id, pending_release revision, and host_pid. */
export function buildReleaseProof({
  issuer = 'dsh_host',
  supervisorSession,
  projectRoot,
  taskId,
  nodeId,
  attempt,
  requestId,
  expectedRevision,
  hostPid = process.pid,
  transportReleased = true,
  resourcesReleased = true,
  secret,
  ttlMs = DEFAULT_PROOF_TTL_MS,
}) {
  if (transportReleased !== true || resourcesReleased !== true) {
    throw new Error('proof_cleanup_failed')
  }
  const verifiedHostPid = assertValidHostPid(hostPid)
  const now = Date.now()
  const boundedTtl = Math.min(Math.max(1000, Number(ttlMs) || DEFAULT_PROOF_TTL_MS), 60_000)
  return signProofPayload({
    issuer,
    op: 'delivery-check-release',
    supervisor_session: supervisorSession,
    project_root: projectRoot,
    task_id: taskId,
    node_id: nodeId,
    attempt,
    request_id: requestId,
    expected_revision: expectedRevision,
    host_pid: verifiedHostPid,
    release_status: 'released',
    transport_released: true,
    resources_released: true,
    nonce: generateHighEntropyToken(16),
    issued_at: new Date(now).toISOString(),
    expires_at: new Date(now + boundedTtl).toISOString(),
  }, secret)
}

/** Build and sign a delivery-check-abort proof bound to the pending request and host_pid. */
export function buildAbortProof({
  issuer = 'dsh_host',
  supervisorSession,
  projectRoot,
  taskId,
  nodeId,
  attempt,
  requestId,
  expectedRevision,
  hostPid = process.pid,
  secret,
  ttlMs = DEFAULT_PROOF_TTL_MS,
}) {
  const verifiedHostPid = assertValidHostPid(hostPid)
  const now = Date.now()
  const boundedTtl = Math.min(Math.max(1000, Number(ttlMs) || DEFAULT_PROOF_TTL_MS), 60_000)
  return signProofPayload({
    issuer,
    op: 'delivery-check-abort',
    supervisor_session: supervisorSession,
    project_root: projectRoot,
    task_id: taskId,
    node_id: nodeId,
    attempt,
    request_id: requestId,
    expected_revision: expectedRevision,
    host_pid: verifiedHostPid,
    nonce: generateHighEntropyToken(16),
    issued_at: new Date(now).toISOString(),
    expires_at: new Date(now + boundedTtl).toISOString(),
  }, secret)
}

/**
 * Spawn a child process via node:child_process with anonymous stdin pipe.
 * Replaces execFileAsync so controlled stdin proof delivery is supported without temp files.
 */
function spawnFallbackChild(python, argv, { cwd, timeoutMs, signal, stdinData = null }) {
  return new Promise((resolve) => {
    const hasStdinPayload = stdinData !== null && stdinData !== undefined
    if (signal?.aborted) {
      resolve({ ok: false, code: 'ABORT_ERR', stdout: '', stderr: 'aborted', cleanupOk: !hasStdinPayload })
      return
    }
    let settled = false
    let timedOut = false
    let abortedBySignal = false
    let overflowed = false
    let stdoutLen = 0
    let stderrLen = 0
    const stdoutChunks = []
    const stderrChunks = []
    let child = null
    let stdinFinished = !hasStdinPayload
    let stdinClosed = !hasStdinPayload
    let stdinErrored = false

    const finish = (result) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      signal?.removeEventListener?.('abort', onAbort)
      let stdinReleased = !hasStdinPayload
      if (hasStdinPayload) {
        try {
          if (child?.stdin && !child.stdin.destroyed) {
            child.stdin.destroy()
          }
          stdinReleased = Boolean(stdinClosed || child?.stdin?.closed === true || child?.stdin?.destroyed === true)
        } catch {
          stdinReleased = false
        }
      }
      const cleanupOk = !hasStdinPayload || (
        stdinFinished
        && !stdinErrored
        && stdinReleased
        && child?.stdin?.writableFinished !== false
      )
      resolve({ ...result, cleanupOk })
    }

    const onAbort = () => {
      abortedBySignal = true
      try { child?.kill?.() } catch { /* ignore */ }
    }

    const timer = setTimeout(() => {
      timedOut = true
      try { child?.kill?.() } catch { /* ignore */ }
    }, timeoutMs)
    timer.unref?.()

    try {
      child = cpSpawn(python, argv, {
        cwd,
        stdio: ['pipe', 'pipe', 'pipe'],
        windowsHide: true,
      })
    } catch (error) {
      finish({
        ok: false,
        code: String(error?.code ?? 'ERR'),
        stdout: '',
        stderr: String(error?.message ?? error),
      })
      return
    }

    signal?.addEventListener?.('abort', onAbort, { once: true })

    child.stdout?.on('data', (chunk) => {
      if (overflowed) return
      if (stdoutLen + chunk.length > MAX_STDIO_BYTES) {
        overflowed = true
        try { child?.kill?.() } catch { /* ignore */ }
        return
      }
      stdoutChunks.push(chunk)
      stdoutLen += chunk.length
    })
    child.stderr?.on('data', (chunk) => {
      if (overflowed) return
      if (stderrLen + chunk.length > MAX_STDIO_BYTES) {
        overflowed = true
        try { child?.kill?.() } catch { /* ignore */ }
        return
      }
      stderrChunks.push(chunk)
      stderrLen += chunk.length
    })

    child.stdin?.on('finish', () => {
      stdinFinished = true
    })
    child.stdin?.on('close', () => {
      stdinClosed = true
    })
    child.stdin?.on('error', () => {
      if (hasStdinPayload) {
        stdinErrored = true
      }
    })

    try {
      if (hasStdinPayload) {
        child.stdin.end(stdinData, () => {
          stdinFinished = true
        })
      } else {
        child.stdin.end()
      }
    } catch {
      stdinErrored = true
    }

    child.on('error', (error) => {
      finish({
        ok: false,
        code: abortedBySignal ? 'ABORT_ERR' : String(error?.code ?? 'ERR'),
        stdout: Buffer.concat(stdoutChunks).toString('utf8'),
        stderr: Buffer.concat(stderrChunks).toString('utf8') || String(error?.message ?? error),
      })
    })

    child.on('close', (code, exitSignal) => {
      const stdout = Buffer.concat(stdoutChunks).toString('utf8')
      const stderr = Buffer.concat(stderrChunks).toString('utf8')
      if (overflowed) {
        finish({
          ok: false,
          code: 'ERR_CHILD_PROCESS_STDIO_MAXBUFFER',
          stdout,
          stderr: stderr || 'stdout/stderr maxBuffer length exceeded',
        })
        return
      }
      if (abortedBySignal) {
        finish({ ok: false, code: 'ABORT_ERR', stdout, stderr: stderr || 'aborted' })
        return
      }
      if (timedOut) {
        finish({ ok: false, code: 'ETIMEDOUT', stdout, stderr: stderr || 'timed out' })
        return
      }
      const exitCode = code ?? (exitSignal ? exitSignal : 'ERR')
      finish({
        ok: code === 0,
        code: String(exitCode),
        stdout,
        stderr,
      })
    })
  })
}

/** Fixed-argv Python engine adapter. It never accepts a command or arbitrary arguments. */
export class PythonEngine {
  constructor({ ctx, root, projectRoot, pythonPath = null, log = null, runtimeHash = null }) {
    this.ctx = ctx
    this.root = root
    this.projectRoot = projectRoot
    this.pythonPath = pythonPath
    this.log = log
    this.resolved = undefined
    this.controllers = new Set()
    this.runtimeHash = runtimeHash
  }

  abortAll() {
    for (const controller of this.controllers) {
      try { controller.abort() } catch { /* already aborted */ }
    }
  }

  async resolve() {
    if (this.resolved !== undefined) return this.resolved
    const candidates = [this.pythonPath, process.env.DSH_PYTHON, 'python', 'python3', 'py']
      .filter(Boolean)
    const subprocess = this.ctx?.get?.('subprocess')
    if (subprocess?.resolveExecutable) {
      for (const candidate of candidates) {
        try {
          const executable = await subprocess.resolveExecutable(candidate)
          if (executable) {
            this.resolved = executable
            return executable
          }
        } catch { /* try the next candidate */ }
      }
    }
    for (const candidate of candidates) {
      try {
        const res = await spawnFallbackChild(candidate, ['--version'], {
          cwd: this.projectRoot,
          timeoutMs: 5000,
        })
        if (res.ok) {
          this.resolved = candidate
          return candidate
        }
      } catch { /* try the next candidate */ }
    }
    this.resolved = null
    return null
  }

  async spawn(argv, { timeoutMs = 60000, cwd = this.projectRoot, controller = null } = {}) {
    if (controller?.signal?.aborted) return aborted()
    const python = await this.resolve()
    if (controller?.signal?.aborted) return aborted()
    if (!python) return { ok: false, code: 'ENOENT', stdout: '', stderr: 'python unavailable' }
    const own = controller === null ? new AbortController() : null
    const active = controller || own
    if (own) this.controllers.add(own)
    const timer = setTimeout(() => active.abort(), timeoutMs)
    timer.unref?.()
    try {
      const subprocess = this.ctx?.get?.('subprocess')
      if (subprocess?.spawn) {
        const handle = subprocess.spawn({
          argv: [python, ...argv],
          cwd,
          stdio: { stdin: 'ignore', stdout: { maxBytes: 65536 }, stderr: { maxBytes: 8192 } },
          graceMs: 5000,
          signal: active.signal,
        })
        const outcome = await handle.done
        const stdout = handle.collected?.stdout?.readFrom(0)?.text || ''
        const stderr = handle.collected?.stderr?.readFrom(0)?.text || ''
        const truncated = Boolean(handle.collected?.stdout?.truncated || handle.collected?.stderr?.truncated)
        if (truncated) {
          return { ok: false, code: 'ERR_CHILD_PROCESS_STDIO_MAXBUFFER', stdout, stderr: stderr || 'stdout/stderr maxBuffer length exceeded' }
        }
        return { ok: outcome.exitCode === 0, code: String(outcome.exitCode), stdout, stderr }
      }
      const res = await spawnFallbackChild(python, argv, {
        cwd,
        timeoutMs,
        signal: active.signal,
      })
      return { ok: res.ok, code: res.code, stdout: res.stdout, stderr: res.stderr }
    } catch (error) {
      return {
        ok: false,
        code: String(error?.code ?? 'ERR'),
        stdout: String(error?.stdout ?? ''),
        stderr: String(error?.stderr ?? error?.message ?? error),
      }
    } finally {
      clearTimeout(timer)
      if (own) this.controllers.delete(own)
    }
  }

  /**
   * Execute a Python command with an authenticated actual-consumer proof channel.
   * Never falls back to temporary files and never leaks proof/token material.
   */
  async spawnWithProof(
    argv,
    {
      proofPayload = null,
      buildProofPayload = null,
      hostPid = undefined,
      timeoutMs = 60000,
      cwd = this.projectRoot,
      controller = null,
      pipeFactory = null,
    } = {},
  ) {
    if (!proofPayload && typeof buildProofPayload !== 'function') {
      return { ok: false, code: 'proof_payload_missing', stdout: '', stderr: 'proof_payload_missing', cleanupOk: true, hostPid: null }
    }
    if (argv.includes('--supervisor-proof-stdin') || argv.includes('--supervisor-proof-pipe')) {
      return { ok: false, code: 'proof_argv_forbidden', stdout: '', stderr: 'proof channel flags must not be pre-supplied', cleanupOk: true, hostPid: null }
    }
    if (controller?.signal?.aborted) return { ...aborted(), cleanupOk: true, hostPid: null }
    const python = await this.resolve()
    if (controller?.signal?.aborted) return { ...aborted(), cleanupOk: true, hostPid: null }
    if (!python) return { ok: false, code: 'ENOENT', stdout: '', stderr: 'python unavailable', cleanupOk: true, hostPid: null }

    const own = controller === null ? new AbortController() : null
    const active = controller || own
    if (own) this.controllers.add(own)
    const timer = setTimeout(() => active.abort(), timeoutMs)
    timer.unref?.()

    let cleanupOk = false
    let pipeServer = null
    let pipeServerClosed = false
    let pipeConn = null
    let pipeConnClosed = false
    let hostHandle = null
    let proofBuffer = null
    let activePayload = proofPayload
    let verifiedHostPid = null
    const sensitive = []
    const collectSensitive = (payload) => {
      if (!payload || typeof payload !== 'object') return
      for (const k of ['confirm_token', 'confirm_token_sha256', 'signature', 'nonce', 'cleanup_nonce']) {
        if (typeof payload[k] === 'string' && payload[k].length >= 8) sensitive.push(payload[k])
      }
    }
    collectSensitive(proofPayload)

    const localController = new AbortController()
    const onParentAbort = () => localController.abort()
    active.signal.addEventListener('abort', onParentAbort, { once: true })

    try {
      const subprocess = this.ctx?.get?.('subprocess')
      if (subprocess?.spawn) {
        const supportsStdin = Boolean(
          subprocess.supportsStdin === true
          || subprocess.capabilities?.stdin === true
          || typeof subprocess.writeStdin === 'function',
        )
        if (supportsStdin) {
          const candidateHostPid = hostPid ?? subprocess.hostPid ?? subprocess.pid ?? process.pid
          if (!Number.isInteger(candidateHostPid) || candidateHostPid <= 0) {
            cleanupOk = true
            return { ok: false, code: 'proof_channel_unavailable', stdout: '', stderr: 'proof_channel_unavailable', cleanupOk: true, hostPid: null }
          }
          verifiedHostPid = candidateHostPid
          activePayload = typeof buildProofPayload === 'function' ? buildProofPayload(verifiedHostPid) : proofPayload
          collectSensitive(activePayload)
          if (!activePayload || activePayload.host_pid !== verifiedHostPid) {
            cleanupOk = true
            return { ok: false, code: 'proof_host_pid_mismatch', stdout: '', stderr: 'proof_host_pid_mismatch', cleanupOk: true, hostPid: verifiedHostPid }
          }
          proofBuffer = Buffer.from(JSON.stringify(activePayload), 'utf8')

          hostHandle = subprocess.spawn({
            argv: [python, ...argv, '--supervisor-proof-stdin'],
            cwd,
            stdio: { stdin: 'pipe', stdout: { maxBytes: 65536 }, stderr: { maxBytes: 8192 } },
            graceMs: 5000,
            signal: localController.signal,
          })
          if (hostHandle?.hostPid !== undefined && hostHandle.hostPid !== verifiedHostPid) {
            localController.abort()
            await hostHandle?.done?.catch?.(() => {})
            cleanupOk = true
            return { ok: false, code: 'proof_host_pid_mismatch', stdout: '', stderr: 'proof_host_pid_mismatch', cleanupOk: true, hostPid: verifiedHostPid }
          }

          let stdinClosedAck = false
          if (typeof subprocess.writeStdin === 'function') {
            const writeAck = await subprocess.writeStdin(hostHandle, proofBuffer)
            if (!isAffirmativeWriteAck(writeAck)) {
              stdinClosedAck = false
            } else if (typeof subprocess.closeStdin === 'function') {
              const closeAck = await subprocess.closeStdin(hostHandle)
              stdinClosedAck = isAffirmativeCloseAck(closeAck)
              if (stdinClosedAck && hostHandle?.stdin && !hostHandle.stdin.destroyed && !hostHandle.stdin.closed) {
                try {
                  hostHandle.stdin.destroy()
                } catch {
                  stdinClosedAck = false
                }
              }
            } else if (hostHandle?.stdin && typeof hostHandle.stdin.end === 'function') {
              stdinClosedAck = await closeAndVerifyStdinStream(hostHandle.stdin, null)
            } else if (
              writeAck
              && typeof writeAck === 'object'
              && (writeAck.closed === true || writeAck.eof === true)
              && writeAck.released !== false
            ) {
              stdinClosedAck = true
            } else {
              stdinClosedAck = false
            }
          } else if (hostHandle?.stdin && typeof hostHandle.stdin.end === 'function') {
            stdinClosedAck = await closeAndVerifyStdinStream(hostHandle.stdin, proofBuffer)
          } else {
            localController.abort()
            await hostHandle?.done?.catch?.(() => {})
            cleanupOk = true
            return {
              ok: false,
              code: 'proof_channel_unavailable',
              stdout: '',
              stderr: 'proof_channel_unavailable',
              cleanupOk: true,
              hostPid: verifiedHostPid,
            }
          }

          if (hostHandle?.stdin && !hostHandle.stdin.destroyed) {
            try {
              hostHandle.stdin.destroy()
            } catch {
              stdinClosedAck = false
            }
          }

          const outcome = await hostHandle.done
          cleanupOk = stdinClosedAck
          const stdout = redactSensitiveText(hostHandle.collected?.stdout?.readFrom(0)?.text || '', sensitive)
          const stderr = redactSensitiveText(hostHandle.collected?.stderr?.readFrom(0)?.text || '', sensitive)
          if (!cleanupOk) {
            return { ok: false, code: 'proof_cleanup_failed', stdout: '', stderr: 'proof_cleanup_failed', cleanupOk: false, hostPid: verifiedHostPid }
          }
          return { ok: outcome.exitCode === 0, code: String(outcome.exitCode), stdout, stderr, cleanupOk: true, hostPid: verifiedHostPid }
        }

        const resolvedPipeFactory = pipeFactory
          || this.ctx?.get?.('namedPipe')
          || subprocess.createNamedPipe
        if (typeof resolvedPipeFactory !== 'function') {
          cleanupOk = true
          return {
            ok: false,
            code: 'proof_channel_unavailable',
            stdout: '',
            stderr: 'proof_channel_unavailable',
            cleanupOk: true,
            hostPid: null,
          }
        }

        const segment = `mmc-proof-${process.pid}-${generateHighEntropyToken(8)}`
        if (!PIPE_SEGMENT_RE.test(segment)) {
          cleanupOk = true
          return { ok: false, code: 'proof_channel_unavailable', stdout: '', stderr: 'proof_channel_unavailable', cleanupOk: true, hostPid: null }
        }
        const pipeName = `${PIPE_NAME_PREFIX}${segment}`
        sensitive.push(pipeName)

        pipeServer = await resolvedPipeFactory({
          pipeName,
          firstPipeInstance: true,
          maxConnections: 1,
          timeoutMs,
        })

        const candidateHostPid = hostPid ?? pipeServer?.serverPid ?? pipeServer?.hostPid ?? subprocess.hostPid ?? subprocess.pid ?? process.pid
        if (!Number.isInteger(candidateHostPid) || candidateHostPid <= 0) {
          return { ok: false, code: 'proof_channel_unavailable', stdout: '', stderr: 'proof_channel_unavailable', cleanupOk: false, hostPid: null }
        }
        verifiedHostPid = candidateHostPid
        activePayload = typeof buildProofPayload === 'function' ? buildProofPayload(verifiedHostPid) : proofPayload
        collectSensitive(activePayload)
        if (!activePayload || activePayload.host_pid !== verifiedHostPid) {
          return { ok: false, code: 'proof_host_pid_mismatch', stdout: '', stderr: 'proof_host_pid_mismatch', cleanupOk: false, hostPid: verifiedHostPid }
        }
        proofBuffer = Buffer.from(JSON.stringify(activePayload), 'utf8')

        hostHandle = subprocess.spawn({
          argv: [python, ...argv, '--supervisor-proof-pipe', pipeName],
          cwd,
          stdio: { stdin: 'ignore', stdout: { maxBytes: 65536 }, stderr: { maxBytes: 8192 } },
          graceMs: 5000,
          signal: localController.signal,
        })

        const targetPid = hostHandle?.pid
        if (!Number.isInteger(targetPid) || targetPid <= 0) {
          localController.abort()
          await hostHandle?.done?.catch?.(() => {})
          return {
            ok: false,
            code: 'proof_channel_unavailable',
            stdout: '',
            stderr: 'proof_channel_unavailable',
            cleanupOk: true,
            hostPid: verifiedHostPid,
          }
        }

        pipeConn = await pipeServer.accept({ timeoutMs, signal: localController.signal })
        const clientPid = await pipeServer.getNamedPipeClientProcessId(pipeConn)
        if (clientPid !== targetPid) {
          try { await pipeConn?.reject?.() } catch { /* ignore */ }
          localController.abort()
          await hostHandle?.done?.catch?.(() => {})
          return {
            ok: false,
            code: 'proof_peer_mismatch',
            stdout: '',
            stderr: 'proof_peer_mismatch',
            cleanupOk: true,
            hostPid: verifiedHostPid,
          }
        }

        if (typeof pipeConn?.write !== 'function' || typeof pipeConn?.end !== 'function') {
          localController.abort()
          await hostHandle?.done?.catch?.(() => {})
          return { ok: false, code: 'proof_cleanup_failed', stdout: '', stderr: 'proof_cleanup_failed', cleanupOk: false, hostPid: verifiedHostPid }
        }

        const pipeWriteAck = await pipeConn.write(proofBuffer)
        const pipeWriteOk = pipeWriteAck !== false && pipeWriteAck?.ok !== false
        let pipeDrainOk = true
        if (typeof pipeConn.drain === 'function') {
          const drainAck = await pipeConn.drain()
          pipeDrainOk = drainAck !== false && drainAck?.ok !== false
        }
        const endAck = await pipeConn.end()
        const pipeEofAck = isAffirmativeEndAck(endAck)

        if (typeof pipeConn.close === 'function') {
          const closeAck = await pipeConn.close()
          pipeConnClosed = isAffirmativeCloseAck(closeAck)
        } else {
          pipeConnClosed = false
        }

        if (typeof pipeServer.close === 'function') {
          const serverCloseAck = await pipeServer.close()
          pipeServerClosed = isAffirmativeCloseAck(serverCloseAck)
        } else {
          pipeServerClosed = false
        }

        const outcome = await hostHandle.done
        cleanupOk = pipeWriteOk && pipeDrainOk && pipeEofAck && pipeConnClosed && pipeServerClosed
        const stdout = redactSensitiveText(hostHandle.collected?.stdout?.readFrom(0)?.text || '', sensitive)
        const stderr = redactSensitiveText(hostHandle.collected?.stderr?.readFrom(0)?.text || '', sensitive)
        if (!cleanupOk) {
          return { ok: false, code: 'proof_cleanup_failed', stdout: '', stderr: 'proof_cleanup_failed', cleanupOk: false, hostPid: verifiedHostPid }
        }
        return { ok: outcome.exitCode === 0, code: String(outcome.exitCode), stdout, stderr, cleanupOk: true, hostPid: verifiedHostPid }
      }

      // Fallback branch: child_process.spawn with kernel-isolated anonymous stdin pipe.
      const candidateHostPid = hostPid ?? process.pid
      if (!Number.isInteger(candidateHostPid) || candidateHostPid <= 0) {
        cleanupOk = true
        return { ok: false, code: 'proof_channel_unavailable', stdout: '', stderr: 'proof_channel_unavailable', cleanupOk: true, hostPid: null }
      }
      verifiedHostPid = candidateHostPid
      activePayload = typeof buildProofPayload === 'function' ? buildProofPayload(verifiedHostPid) : proofPayload
      collectSensitive(activePayload)
      if (!activePayload || activePayload.host_pid !== verifiedHostPid) {
        cleanupOk = true
        return { ok: false, code: 'proof_host_pid_mismatch', stdout: '', stderr: 'proof_host_pid_mismatch', cleanupOk: true, hostPid: verifiedHostPid }
      }
      proofBuffer = Buffer.from(JSON.stringify(activePayload), 'utf8')

      const res = await spawnFallbackChild(python, [...argv, '--supervisor-proof-stdin'], {
        cwd,
        timeoutMs,
        signal: active.signal,
        stdinData: proofBuffer,
      })
      cleanupOk = res.cleanupOk === true
      return {
        ok: res.ok && cleanupOk,
        code: cleanupOk ? res.code : 'proof_cleanup_failed',
        stdout: cleanupOk ? redactSensitiveText(res.stdout, sensitive) : '',
        stderr: cleanupOk ? redactSensitiveText(res.stderr, sensitive) : 'proof_cleanup_failed',
        cleanupOk,
        hostPid: verifiedHostPid,
      }
    } catch (error) {
      return {
        ok: false,
        code: toAllowlistedProofCode(error?.code ?? 'ERR'),
        stdout: '',
        stderr: redactSensitiveText(error?.message ?? error, sensitive),
        cleanupOk,
        hostPid: verifiedHostPid,
      }
    } finally {
      active.signal.removeEventListener('abort', onParentAbort)
      clearTimeout(timer)
      if (own) this.controllers.delete(own)
      zeroizeBuffer(proofBuffer)
      proofBuffer = null
      try {
        if (hostHandle?.stdin && !hostHandle.stdin.destroyed) {
          hostHandle.stdin.destroy()
        }
      } catch {
        cleanupOk = false
      }
      try {
        if (pipeConn && !pipeConnClosed) {
          if (typeof pipeConn.close === 'function') {
            const ack = await pipeConn.close()
            pipeConnClosed = isAffirmativeCloseAck(ack)
          } else {
            pipeConnClosed = false
          }
          if (!pipeConnClosed) cleanupOk = false
        }
      } catch {
        cleanupOk = false
      }
      try {
        if (pipeServer && !pipeServerClosed) {
          if (typeof pipeServer.close === 'function') {
            const ack = await pipeServer.close()
            pipeServerClosed = isAffirmativeCloseAck(ack)
          } else {
            pipeServerClosed = false
          }
          if (!pipeServerClosed) cleanupOk = false
        }
      } catch {
        cleanupOk = false
      }
      if (!cleanupOk && (pipeConn || pipeServer)) {
        return {
          ok: false,
          code: 'proof_cleanup_failed',
          stdout: '',
          stderr: 'proof_cleanup_failed',
          cleanupOk: false,
          hostPid: verifiedHostPid,
        }
      }
    }
  }

  /**
   * Execute the two-phase delivery-check -> cleanup_proof -> delivery-check-confirm ->
   * host cleanup verification -> delivery-check-release (or independently bounded
   * delivery-check-abort on cleanup/token/release failure) in host call memory only.
   */
  async runTwoPhaseDeliveryCheck({
    deliveryCheckArgv,
    confirmArgv,
    releaseArgv = null,
    abortArgv,
    supervisorSession,
    projectRoot = this.projectRoot,
    taskId,
    nodeId,
    attempt,
    requestId,
    expectedRevision,
    secret,
    issuer = 'dsh_host',
    channelMode = 'host_bridge',
    timeoutMs = 60000,
    cwd = this.projectRoot,
    controller = null,
    pipeFactory = null,
    onPhase1Result = null,
  }) {
    let confirmToken = generateHighEntropyToken(32)
    const confirmTokenSha256 = sha256Hex(confirmToken)
    let phase1Proof = null
    let cleanupProof = null
    let releaseProof = null
    let abortProof = null

    const runBoundedAbort = async (targetRevision, { allowRevisionBumpRetry = true, reason = 'proof_cleanup_failed' } = {}) => {
      if (!abortArgv) {
        return { abortOk: false, abortVerified: false, revision: null, verdict: null }
      }
      const abortTimeoutMs = Math.min(Math.max(5000, Number(timeoutMs) || DEFAULT_ABORT_TIMEOUT_MS), DEFAULT_ABORT_TIMEOUT_MS)
      const tryAbortAt = async (rev) => {
        const argvWithRev = withAbortRevokeArgs(withExpectedRevision(abortArgv, rev), reason)
        return this.spawnWithProof(argvWithRev, {
          buildProofPayload: (verifiedPid) => {
            abortProof = buildAbortProof({
              issuer,
              supervisorSession,
              projectRoot,
              taskId,
              nodeId,
              attempt,
              requestId,
              expectedRevision: rev,
              hostPid: verifiedPid,
              secret,
              ttlMs: abortTimeoutMs,
            })
            return abortProof
          },
          timeoutMs: abortTimeoutMs,
          cwd,
          controller: null,
          pipeFactory,
        })
      }

      let abortRes = await tryAbortAt(targetRevision).catch(() => ({ ok: false, cleanupOk: false, code: 'ERR', stdout: '' }))
      if (!abortRes.ok && String(abortRes.code) === '3' && allowRevisionBumpRetry) {
        // Reconcile if confirmation incremented revision before cleanup or second-phase failure.
        abortRes = await tryAbortAt(targetRevision + 1).catch(() => ({ ok: false, cleanupOk: false, code: 'ERR', stdout: '' }))
      }
      const parsedAbort = abortRes.ok && abortRes.cleanupOk
        ? parseCanonicalTaskResponse(abortRes.stdout, {
          expectedTaskId: taskId,
          expectedNodeId: nodeId,
          expectedAttempt: attempt,
          expectedRequestId: requestId,
        })
        : { ok: false }
      const abortVerified = Boolean(abortRes.ok && abortRes.cleanupOk && parsedAbort.ok && parsedAbort.verdict === 'aborted')
      return {
        abortOk: Boolean(abortRes.ok && abortRes.cleanupOk),
        abortVerified,
        revision: parsedAbort.ok ? parsedAbort.revision : null,
        verdict: parsedAbort.ok ? parsedAbort.verdict : null,
      }
    }

    const publicResult = ({
      ok,
      code,
      verdict = null,
      revision = null,
      cleanupOk = true,
      abortOk = undefined,
      abortVerified = undefined,
      reconciled = false,
      message = '',
    }) => {
      const out = {
        ok: Boolean(ok),
        code: toAllowlistedProofCode(code, Boolean(ok)),
        taskId,
        nodeId,
        attempt,
        requestId,
        verdict,
        revision,
        cleanupOk: Boolean(cleanupOk),
        reconciled: Boolean(reconciled),
        message: redactSensitiveText(message, [confirmToken, confirmTokenSha256]),
      }
      if (abortOk !== undefined) out.abortOk = Boolean(abortOk)
      if (abortVerified !== undefined) out.abortVerified = Boolean(abortVerified)
      return out
    }

    try {
      const phase1 = await this.spawnWithProof(deliveryCheckArgv, {
        buildProofPayload: (verifiedHostPid) => {
          const now = Date.now()
          phase1Proof = signProofPayload({
            issuer,
            op: 'delivery-check',
            supervisor_session: supervisorSession,
            project_root: projectRoot,
            task_id: taskId,
            node_id: nodeId,
            attempt,
            request_id: requestId,
            expected_revision: expectedRevision,
            host_pid: verifiedHostPid,
            channel_mode: channelMode,
            requires_cleanup_confirm: true,
            confirm_token_sha256: confirmTokenSha256,
            nonce: generateHighEntropyToken(16),
            issued_at: new Date(now).toISOString(),
            expires_at: new Date(now + DEFAULT_PROOF_TTL_MS).toISOString(),
          }, secret)
          return phase1Proof
        },
        timeoutMs,
        cwd,
        controller,
        pipeFactory,
      })

      if (!phase1.cleanupOk || phase1.code === 'proof_cleanup_failed') {
        const abortState = await runBoundedAbort(expectedRevision + 1, {
          allowRevisionBumpRetry: false,
          reason: 'proof_cleanup_failed',
        })
        return publicResult({
          ok: false,
          code: abortState.abortVerified ? 'proof_cleanup_failed' : 'proof_cleanup_and_abort_failed',
          verdict: abortState.abortVerified ? abortState.verdict : null,
          revision: abortState.revision,
          cleanupOk: false,
          abortOk: abortState.abortOk,
          abortVerified: abortState.abortVerified,
          reconciled: abortState.abortVerified,
          message: abortState.abortVerified ? 'proof cleanup failed; pending check aborted' : 'proof cleanup failed and abort could not be verified',
        })
      }

      if (!phase1.ok) {
        return publicResult({
          ok: false,
          code: phase1.code,
          cleanupOk: true,
          message: 'delivery check phase 1 failed',
        })
      }

      const parsed1 = parseCanonicalTaskResponse(phase1.stdout, {
        expectedTaskId: taskId,
        expectedNodeId: nodeId,
        expectedAttempt: attempt,
        expectedRequestId: requestId,
      })

      if (typeof onPhase1Result === 'function') {
        await onPhase1Result(
          { ok: phase1.ok, code: toAllowlistedProofCode(phase1.code, phase1.ok), cleanupOk: phase1.cleanupOk },
          parsed1.ok ? parsed1.task : null,
        )
      }

      if (!parsed1.ok) {
        const abortState = await runBoundedAbort(expectedRevision + 1)
        return publicResult({
          ok: false,
          code: 'invalid_response',
          verdict: abortState.verdict,
          revision: abortState.revision,
          cleanupOk: true,
          abortOk: abortState.abortOk,
          abortVerified: abortState.abortVerified,
          message: 'delivery check returned invalid or mismatched task snapshot',
        })
      }

      if (parsed1.verdict === 'fail') {
        return publicResult({
          ok: false,
          code: 'delivery_check_failed',
          verdict: 'fail',
          revision: parsed1.revision,
          cleanupOk: true,
          message: 'delivery check failed server-side validation',
        })
      }

      if (parsed1.verdict !== 'pending_confirm') {
        return publicResult({
          ok: false,
          code: 'invalid_response',
          verdict: parsed1.verdict,
          revision: parsed1.revision,
          cleanupOk: true,
          message: 'delivery check did not enter pending_confirm',
        })
      }

      const pendingRevision = parsed1.revision
      const verifiedHostPid = phase1.hostPid ?? phase1Proof?.host_pid ?? process.pid

      if (!confirmToken || typeof confirmToken !== 'string') {
        const abortState = await runBoundedAbort(pendingRevision)
        return publicResult({
          ok: false,
          code: 'confirm_token_unavailable',
          verdict: abortState.verdict,
          revision: abortState.revision,
          cleanupOk: true,
          abortOk: abortState.abortOk,
          abortVerified: abortState.abortVerified,
          message: 'confirm token unavailable; pending check aborted',
        })
      }

      cleanupProof = buildCleanupProof({
        issuer,
        supervisorSession,
        projectRoot,
        taskId,
        nodeId,
        attempt,
        requestId,
        pendingRevision,
        confirmToken,
        hostPid: verifiedHostPid,
        secret,
      })
      confirmToken = null

      const phase2 = await this.spawnWithProof(confirmArgv, {
        proofPayload: cleanupProof,
        hostPid: verifiedHostPid,
        timeoutMs,
        cwd,
        controller,
        pipeFactory,
      })

      const parsed2 = parseCanonicalTaskResponse(phase2.stdout, {
        expectedTaskId: taskId,
        expectedNodeId: nodeId,
        expectedAttempt: attempt,
        expectedRequestId: requestId,
      })

      if (!phase2.ok || phase2.cleanupOk !== true) {
        const confirmMayHaveCommitted = Boolean(
          parsed2.ok
          && (parsed2.verdict === 'pending_release' || parsed2.verdict === 'pass'),
        )
        const abortTargetRev = confirmMayHaveCommitted ? parsed2.revision : pendingRevision
        const abortReason = phase2.cleanupOk !== true ? 'proof_cleanup_failed' : 'phase2_confirm_failed'
        const abortState = await runBoundedAbort(abortTargetRev, {
          allowRevisionBumpRetry: !confirmMayHaveCommitted,
          reason: abortReason,
        })
        const baseCode = phase2.cleanupOk !== true ? 'proof_cleanup_failed' : phase2.code
        return publicResult({
          ok: false,
          code: abortState.abortVerified ? baseCode : 'proof_cleanup_and_abort_failed',
          verdict: abortState.abortVerified ? abortState.verdict : null,
          revision: abortState.revision ?? (confirmMayHaveCommitted ? parsed2.revision : pendingRevision),
          cleanupOk: phase2.cleanupOk,
          abortOk: abortState.abortOk,
          abortVerified: abortState.abortVerified,
          reconciled: abortState.abortVerified,
          message: !abortState.abortVerified
            ? (confirmMayHaveCommitted
              ? 'confirmation committed before failure; pass is tainted and must not be used'
              : 'phase 2 failed and abort could not be verified; any committed pass is tainted')
            : 'phase 2 failed; delivery check aborted and reconciled',
        })
      }

      const confirmPendingRelease = Boolean(
        parsed2.ok
        && parsed2.verdict === 'pending_release'
        && typeof parsed2.deliveryCheck?.confirmed_at === 'string'
        && parsed2.deliveryCheck.confirmed_at.length > 0
        && parsed2.revision >= pendingRevision,
      )
      if (!confirmPendingRelease) {
        const abortState = await runBoundedAbort(pendingRevision, {
          allowRevisionBumpRetry: true,
          reason: 'invalid_confirm_response',
        })
        return publicResult({
          ok: false,
          code: abortState.abortVerified ? 'invalid_response' : 'proof_cleanup_and_abort_failed',
          verdict: abortState.abortVerified ? abortState.verdict : null,
          revision: abortState.revision,
          cleanupOk: true,
          abortOk: abortState.abortOk,
          abortVerified: abortState.abortVerified,
          reconciled: abortState.abortVerified,
          message: 'delivery check confirmation returned invalid or non-durable snapshot',
        })
      }

      const pendingReleaseRevision = parsed2.revision
      const effectiveReleaseArgv = resolveReleaseArgv(releaseArgv, confirmArgv, pendingReleaseRevision)
      if (!effectiveReleaseArgv) {
        const abortState = await runBoundedAbort(pendingReleaseRevision, {
          allowRevisionBumpRetry: false,
          reason: 'release_argv_missing',
        })
        return publicResult({
          ok: false,
          code: abortState.abortVerified ? 'ERR' : 'proof_cleanup_and_abort_failed',
          verdict: abortState.abortVerified ? abortState.verdict : null,
          revision: abortState.revision ?? pendingReleaseRevision,
          cleanupOk: true,
          abortOk: abortState.abortOk,
          abortVerified: abortState.abortVerified,
          reconciled: abortState.abortVerified,
          message: 'delivery check release command unavailable; pending check aborted',
        })
      }

      const phase3 = await this.spawnWithProof(effectiveReleaseArgv, {
        buildProofPayload: (releaseHostPid) => {
          releaseProof = buildReleaseProof({
            issuer,
            supervisorSession,
            projectRoot,
            taskId,
            nodeId,
            attempt,
            requestId,
            expectedRevision: pendingReleaseRevision,
            hostPid: releaseHostPid,
            transportReleased: phase2.cleanupOk === true,
            resourcesReleased: phase2.cleanupOk === true,
            secret,
          })
          return releaseProof
        },
        timeoutMs,
        cwd,
        controller,
        pipeFactory,
      })

      const parsed3 = parseCanonicalTaskResponse(phase3.stdout, {
        expectedTaskId: taskId,
        expectedNodeId: nodeId,
        expectedAttempt: attempt,
        expectedRequestId: requestId,
      })

      if (!phase3.ok || phase3.cleanupOk !== true) {
        const releaseMayHaveCommitted = Boolean(parsed3.ok && parsed3.verdict === 'pass')
        const abortTargetRev = releaseMayHaveCommitted ? parsed3.revision : pendingReleaseRevision
        const abortReason = phase3.cleanupOk !== true ? 'proof_cleanup_failed' : 'phase3_release_failed'
        const abortState = await runBoundedAbort(abortTargetRev, {
          allowRevisionBumpRetry: !releaseMayHaveCommitted,
          reason: abortReason,
        })
        const baseCode = phase3.cleanupOk !== true ? 'proof_cleanup_failed' : phase3.code
        return publicResult({
          ok: false,
          code: abortState.abortVerified ? baseCode : 'proof_cleanup_and_abort_failed',
          verdict: abortState.abortVerified ? abortState.verdict : null,
          revision: abortState.revision ?? (releaseMayHaveCommitted ? parsed3.revision : pendingReleaseRevision),
          cleanupOk: phase3.cleanupOk,
          abortOk: abortState.abortOk,
          abortVerified: abortState.abortVerified,
          reconciled: abortState.abortVerified,
          message: !abortState.abortVerified
            ? (releaseMayHaveCommitted
              ? 'release committed before failure; pass is tainted and must not be used'
              : 'phase 3 release failed and abort could not be verified; any committed pass is tainted')
            : 'phase 3 release failed; delivery check aborted and reconciled',
        })
      }

      const releaseDurable = Boolean(
        parsed3.ok
        && parsed3.verdict === 'pass'
        && typeof parsed3.deliveryCheck?.confirmed_at === 'string'
        && parsed3.deliveryCheck.confirmed_at.length > 0
        && typeof parsed3.deliveryCheck?.released_at === 'string'
        && parsed3.deliveryCheck.released_at.length > 0
        && parsed3.revision > pendingReleaseRevision,
      )
      if (!releaseDurable) {
        const abortState = await runBoundedAbort(pendingReleaseRevision, {
          allowRevisionBumpRetry: true,
          reason: 'invalid_release_response',
        })
        return publicResult({
          ok: false,
          code: abortState.abortVerified ? 'invalid_response' : 'proof_cleanup_and_abort_failed',
          verdict: abortState.abortVerified ? abortState.verdict : null,
          revision: abortState.revision,
          cleanupOk: true,
          abortOk: abortState.abortOk,
          abortVerified: abortState.abortVerified,
          reconciled: abortState.abortVerified,
          message: 'delivery check release returned invalid or non-durable snapshot',
        })
      }

      return publicResult({
        ok: true,
        code: 'ok',
        verdict: parsed3.verdict,
        revision: parsed3.revision,
        cleanupOk: true,
        message: 'delivery check confirmed and released',
      })
    } finally {
      confirmToken = null
      zeroizeFields(phase1Proof, ['signature', 'nonce', 'confirm_token_sha256'])
      zeroizeFields(cleanupProof, ['confirm_token', 'signature', 'cleanup_nonce'])
      zeroizeFields(releaseProof, ['signature', 'nonce'])
      zeroizeFields(abortProof, ['signature', 'nonce'])
    }
  }

  async probe() {
    const python = await this.resolve()
    return { available: Boolean(python), python: python || null }
  }

  async runPlanGate(project) {
    const target = project || this.projectRoot
    const controller = new AbortController()
    this.controllers.add(controller)
    let snapshot = null
    try {
      if (controller.signal.aborted) return aborted()
      snapshot = await mkdtemp(path.join(os.tmpdir(), 'mmc-scripts-'))
      if (controller.signal.aborted) return aborted()
      await cp(path.join(this.root, 'scripts'), path.join(snapshot, 'scripts'), {
        recursive: true,
        filter: (source) => !source.includes('__pycache__') && !source.endsWith('.pyc'),
      })
      if (controller.signal.aborted) return aborted()
      await cp(path.join(this.root, 'assets'), path.join(snapshot, 'assets'), { recursive: true })
      if (controller.signal.aborted) return aborted()
      if (this.runtimeHash) {
        const digest = await runtimeDigest(snapshot)
        if (controller.signal.aborted) return aborted()
        if (digest !== this.runtimeHash) {
          await this.log?.record({
            kind: 'runtime', priority: 'I0', eventType: 'package.digest_changed',
            summary: 'Python engine/assets changed before execution; the gate was refused',
            impact: 'the gate is fail-closed until the package is verified again',
            suggestedAction: 'restart, verify and explicitly activate the package again',
          })
          return { ok: false, code: 'package_digest_changed', report: null, stderr: 'runtime digest mismatch' }
        }
      }
      const script = path.join(snapshot, 'scripts', 'plan_gate.py')
      const result = await this.spawn([script, 'check', '--project', target, '--json'], { controller })
      if (result.code === 'ENOENT') {
        await this.log?.record({
          kind: 'runtime', priority: 'I0', eventType: 'gate.unavailable',
          summary: 'Python core is unavailable; the plan gate cannot run',
          impact: 'gate actions are fail-closed until a Python interpreter is configured',
          suggestedAction: 'install Python 3 or set config.pythonPath / DSH_PYTHON',
          status: 'open',
        })
        return { ok: false, code: 'core_unavailable', report: null, stderr: result.stderr }
      }
      if (result.code === 'ABORT_ERR' || result.code === 'ABORTED') return aborted()
      let report = null
      try {
        const idx = result.stdout.indexOf('{')
        if (idx >= 0) {
          const parsed = JSON.parse(result.stdout.slice(idx))
          if (parsed && typeof parsed === 'object') report = parsed
        }
      } catch {
        report = null
      }
      if (result.ok && !report) {
        return {
          ok: false,
          code: 'invalid_report',
          report: null,
          stdout: result.stdout,
          stderr: result.stderr || 'truncated or invalid structured report',
        }
      }
      return {
        ok: result.ok,
        code: result.ok ? 'ok' : (EXIT_MEANING[Number(result.code)] || (ALLOWLISTED_PROOF_CODES.has(result.code) ? result.code : `exit_${result.code}`)),
        report,
        stdout: result.stdout,
        stderr: result.stderr,
      }
    } finally {
      this.controllers.delete(controller)
      if (snapshot) await rm(snapshot, { recursive: true, force: true }).catch(() => {})
    }
  }
}

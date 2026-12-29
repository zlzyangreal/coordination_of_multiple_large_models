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
const PIPE_NAME_PREFIX = '\\\\.\\pipe\\'
const PIPE_SEGMENT_RE = /^[A-Za-z0-9._-]+$/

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

/** Redact any sensitive token/secret/proof substrings from diagnostic text. */
function redactSensitiveText(text, secrets = []) {
  let out = String(text ?? '')
  for (const item of secrets) {
    if (typeof item === 'string' && item.length >= 8) {
      out = out.split(item).join('[REDACTED]')
    }
  }
  return out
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

/** Build and sign a phase-2 cleanup_proof bound to node, attempt, request_id, pending_revision, and confirm_token. */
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
  secret,
  ttlMs = DEFAULT_PROOF_TTL_MS,
}) {
  if (!confirmToken || typeof confirmToken !== 'string') {
    throw new Error('confirm_token_unavailable')
  }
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
    confirm_token: confirmToken,
    cleanup_status: 'cleaned',
    cleanup_nonce: generateHighEntropyToken(16),
    issued_at: new Date(now).toISOString(),
    expires_at: new Date(now + boundedTtl).toISOString(),
  }, secret)
}

/** Build and sign a delivery-check-abort proof bound to the pending request. */
export function buildAbortProof({
  issuer = 'dsh_host',
  supervisorSession,
  projectRoot,
  taskId,
  nodeId,
  attempt,
  requestId,
  expectedRevision,
  secret,
  ttlMs = DEFAULT_PROOF_TTL_MS,
}) {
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
    if (signal?.aborted) {
      resolve({ ok: false, code: 'ABORT_ERR', stdout: '', stderr: 'aborted', cleanupOk: true })
      return
    }
    let settled = false
    let timedOut = false
    let abortedBySignal = false
    let stdoutLen = 0
    let stderrLen = 0
    const stdoutChunks = []
    const stderrChunks = []
    let child = null
    let cleanupOk = true

    const finish = (result) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      signal?.removeEventListener?.('abort', onAbort)
      try {
        if (child?.stdin && !child.stdin.destroyed) child.stdin.destroy()
      } catch {
        cleanupOk = false
      }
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
      if (stdoutLen < MAX_STDIO_BYTES) {
        const slice = chunk.subarray(0, MAX_STDIO_BYTES - stdoutLen)
        stdoutChunks.push(slice)
        stdoutLen += slice.length
      }
    })
    child.stderr?.on('data', (chunk) => {
      if (stderrLen < MAX_STDIO_BYTES) {
        const slice = chunk.subarray(0, MAX_STDIO_BYTES - stderrLen)
        stderrChunks.push(slice)
        stderrLen += slice.length
      }
    })

    child.stdin?.on('error', () => {
      // Child may exit before reading; handled by exit code and cleanup check.
    })

    try {
      if (stdinData !== null && stdinData !== undefined) {
        child.stdin.end(stdinData)
      } else {
        child.stdin.end()
      }
    } catch {
      cleanupOk = false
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
      proofPayload,
      timeoutMs = 60000,
      cwd = this.projectRoot,
      controller = null,
      pipeFactory = null,
    } = {},
  ) {
    if (!proofPayload || typeof proofPayload !== 'object') {
      return { ok: false, code: 'proof_payload_missing', stdout: '', stderr: 'proof_payload_missing', cleanupOk: true }
    }
    if (argv.includes('--supervisor-proof-stdin') || argv.includes('--supervisor-proof-pipe')) {
      return { ok: false, code: 'proof_argv_forbidden', stdout: '', stderr: 'proof channel flags must not be pre-supplied', cleanupOk: true }
    }
    if (controller?.signal?.aborted) return { ...aborted(), cleanupOk: true }
    const python = await this.resolve()
    if (controller?.signal?.aborted) return { ...aborted(), cleanupOk: true }
    if (!python) return { ok: false, code: 'ENOENT', stdout: '', stderr: 'python unavailable', cleanupOk: true }

    const sensitive = [
      proofPayload.confirm_token,
      proofPayload.signature,
      proofPayload.nonce,
      proofPayload.cleanup_nonce,
    ].filter(Boolean)

    let proofBuffer = Buffer.from(JSON.stringify(proofPayload), 'utf8')
    const own = controller === null ? new AbortController() : null
    const active = controller || own
    if (own) this.controllers.add(own)
    const timer = setTimeout(() => active.abort(), timeoutMs)
    timer.unref?.()

    let cleanupOk = true
    let pipeServer = null
    let pipeConn = null
    let hostHandle = null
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
          hostHandle = subprocess.spawn({
            argv: [python, ...argv, '--supervisor-proof-stdin'],
            cwd,
            stdio: { stdin: 'pipe', stdout: { maxBytes: 65536 }, stderr: { maxBytes: 8192 } },
            graceMs: 5000,
            signal: localController.signal,
          })
          if (typeof subprocess.writeStdin === 'function') {
            await subprocess.writeStdin(hostHandle, proofBuffer)
          } else if (hostHandle?.stdin && typeof hostHandle.stdin.write === 'function') {
            await new Promise((resolve, reject) => {
              hostHandle.stdin.once('error', reject)
              hostHandle.stdin.end(proofBuffer, resolve)
            })
          } else {
            localController.abort()
            return {
              ok: false,
              code: 'proof_channel_unavailable',
              stdout: '',
              stderr: 'proof_channel_unavailable',
              cleanupOk: true,
            }
          }
          const outcome = await hostHandle.done
          const stdout = redactSensitiveText(hostHandle.collected?.stdout?.readFrom(0)?.text || '', sensitive)
          const stderr = redactSensitiveText(hostHandle.collected?.stderr?.readFrom(0)?.text || '', sensitive)
          return { ok: outcome.exitCode === 0, code: String(outcome.exitCode), stdout, stderr, cleanupOk: true }
        }

        const resolvedPipeFactory = pipeFactory
          || this.ctx?.get?.('namedPipe')
          || subprocess.createNamedPipe
        if (typeof resolvedPipeFactory !== 'function') {
          return {
            ok: false,
            code: 'proof_channel_unavailable',
            stdout: '',
            stderr: 'proof_channel_unavailable',
            cleanupOk: true,
          }
        }

        const segment = `mmc-proof-${process.pid}-${generateHighEntropyToken(8)}`
        if (!PIPE_SEGMENT_RE.test(segment)) {
          return { ok: false, code: 'proof_channel_unavailable', stdout: '', stderr: 'proof_channel_unavailable', cleanupOk: true }
        }
        const pipeName = `${PIPE_NAME_PREFIX}${segment}`

        pipeServer = await resolvedPipeFactory({
          pipeName,
          firstPipeInstance: true,
          maxConnections: 1,
          timeoutMs,
        })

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
          }
        }

        pipeConn = await pipeServer.accept({ timeoutMs, signal: localController.signal })
        const clientPid = await pipeServer.getNamedPipeClientProcessId(pipeConn)
        if (clientPid !== targetPid) {
          try { await pipeConn?.reject?.() } catch { /* ignore */ }
          try { await pipeConn?.close?.() } catch { /* ignore */ }
          pipeConn = null
          localController.abort()
          await hostHandle?.done?.catch?.(() => {})
          return {
            ok: false,
            code: 'proof_peer_mismatch',
            stdout: '',
            stderr: 'proof_peer_mismatch',
            cleanupOk: true,
          }
        }

        await pipeConn.write(proofBuffer)
        await pipeConn.end()

        const outcome = await hostHandle.done
        const stdout = redactSensitiveText(hostHandle.collected?.stdout?.readFrom(0)?.text || '', sensitive)
        const stderr = redactSensitiveText(hostHandle.collected?.stderr?.readFrom(0)?.text || '', sensitive)
        return { ok: outcome.exitCode === 0, code: String(outcome.exitCode), stdout, stderr, cleanupOk: true }
      }

      // Fallback branch: child_process.spawn with kernel-isolated anonymous stdin pipe.
      const res = await spawnFallbackChild(python, [...argv, '--supervisor-proof-stdin'], {
        cwd,
        timeoutMs,
        signal: active.signal,
        stdinData: proofBuffer,
      })
      cleanupOk = res.cleanupOk !== false
      return {
        ok: res.ok && cleanupOk,
        code: cleanupOk ? res.code : 'proof_cleanup_failed',
        stdout: redactSensitiveText(res.stdout, sensitive),
        stderr: redactSensitiveText(res.stderr, sensitive),
        cleanupOk,
      }
    } catch (error) {
      return {
        ok: false,
        code: String(error?.code ?? 'ERR'),
        stdout: '',
        stderr: redactSensitiveText(error?.message ?? error, sensitive),
        cleanupOk,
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
        if (pipeConn && typeof pipeConn.close === 'function') {
          await pipeConn.close()
        }
      } catch {
        cleanupOk = false
      }
      try {
        if (pipeServer && typeof pipeServer.close === 'function') {
          await pipeServer.close()
        }
      } catch {
        cleanupOk = false
      }
      if (!cleanupOk) {
        return {
          ok: false,
          code: 'proof_cleanup_failed',
          stdout: '',
          stderr: 'proof_cleanup_failed',
          cleanupOk: false,
        }
      }
    }
  }

  /**
   * Execute the two-phase delivery-check -> cleanup_proof -> delivery-check-confirm
   * (or delivery-check-abort on cleanup/token failure) in host call memory only.
   */
  async runTwoPhaseDeliveryCheck({
    deliveryCheckArgv,
    confirmArgv,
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
    const now = Date.now()
    const phase1Proof = signProofPayload({
      issuer,
      op: 'delivery-check',
      supervisor_session: supervisorSession,
      project_root: projectRoot,
      task_id: taskId,
      node_id: nodeId,
      attempt,
      request_id: requestId,
      expected_revision: expectedRevision,
      channel_mode: channelMode,
      requires_cleanup_confirm: true,
      confirm_token_sha256: confirmTokenSha256,
      nonce: generateHighEntropyToken(16),
      issued_at: new Date(now).toISOString(),
      expires_at: new Date(now + DEFAULT_PROOF_TTL_MS).toISOString(),
    }, secret)

    let cleanupProof = null
    let abortProof = null
    try {
      const phase1 = await this.spawnWithProof(deliveryCheckArgv, {
        proofPayload: phase1Proof,
        timeoutMs,
        cwd,
        controller,
        pipeFactory,
      })

      if (!phase1.cleanupOk || phase1.code === 'proof_cleanup_failed') {
        if (abortArgv) {
          abortProof = buildAbortProof({
            issuer,
            supervisorSession,
            projectRoot,
            taskId,
            nodeId,
            attempt,
            requestId,
            expectedRevision: expectedRevision + 1,
            secret,
          })
          await this.spawnWithProof(abortArgv, {
            proofPayload: abortProof,
            timeoutMs,
            cwd,
            controller,
            pipeFactory,
          }).catch(() => {})
        }
        return { ok: false, code: 'proof_cleanup_failed', stdout: '', stderr: 'proof_cleanup_failed' }
      }

      if (!phase1.ok) {
        return { ok: false, code: phase1.code, stdout: phase1.stdout, stderr: phase1.stderr }
      }

      let parsedBoard = null
      try {
        const idx = phase1.stdout.indexOf('{')
        if (idx >= 0) parsedBoard = JSON.parse(phase1.stdout.slice(idx))
      } catch {
        parsedBoard = null
      }

      if (typeof onPhase1Result === 'function') {
        await onPhase1Result(phase1, parsedBoard)
      }

      const nodeRecord = parsedBoard?.nodes?.find?.((n) => n.id === nodeId)
      const dcVerdict = nodeRecord?.delivery_check?.verdict
      if (dcVerdict === 'fail') {
        return { ok: false, code: 'delivery_check_failed', stdout: phase1.stdout, stderr: phase1.stderr }
      }

      const pendingRevision = Number.isInteger(parsedBoard?.revision)
        ? parsedBoard.revision
        : expectedRevision + 1

      if (!confirmToken || typeof confirmToken !== 'string') {
        if (abortArgv) {
          abortProof = buildAbortProof({
            issuer,
            supervisorSession,
            projectRoot,
            taskId,
            nodeId,
            attempt,
            requestId,
            expectedRevision: pendingRevision,
            secret,
          })
          await this.spawnWithProof(abortArgv, {
            proofPayload: abortProof,
            timeoutMs,
            cwd,
            controller,
            pipeFactory,
          }).catch(() => {})
        }
        return { ok: false, code: 'confirm_token_unavailable', stdout: '', stderr: 'confirm_token_unavailable' }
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
        secret,
      })
      confirmToken = null

      const phase2 = await this.spawnWithProof(confirmArgv, {
        proofPayload: cleanupProof,
        timeoutMs,
        cwd,
        controller,
        pipeFactory,
      })

      if (!phase2.ok || !phase2.cleanupOk) {
        if (abortArgv) {
          abortProof = buildAbortProof({
            issuer,
            supervisorSession,
            projectRoot,
            taskId,
            nodeId,
            attempt,
            requestId,
            expectedRevision: pendingRevision,
            secret,
          })
          await this.spawnWithProof(abortArgv, {
            proofPayload: abortProof,
            timeoutMs,
            cwd,
            controller,
            pipeFactory,
          }).catch(() => {})
        }
        return {
          ok: false,
          code: !phase2.cleanupOk ? 'proof_cleanup_failed' : phase2.code,
          stdout: phase2.stdout,
          stderr: phase2.stderr,
        }
      }

      return { ok: true, code: '0', stdout: phase2.stdout, stderr: phase2.stderr }
    } finally {
      confirmToken = null
      zeroizeFields(phase1Proof, ['signature', 'nonce', 'confirm_token_sha256'])
      zeroizeFields(cleanupProof, ['confirm_token', 'signature', 'cleanup_nonce'])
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
        report = JSON.parse(result.stdout.slice(result.stdout.indexOf('{')))
      } catch {
        report = null
      }
      return {
        ok: result.ok,
        code: result.ok ? 'ok' : (EXIT_MEANING[Number(result.code)] || `exit_${result.code}`),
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

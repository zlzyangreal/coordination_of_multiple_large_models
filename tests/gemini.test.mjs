import assert from 'node:assert/strict'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

const root = path.dirname(path.dirname(fileURLToPath(import.meta.url)))

test('v3.4.1 Gemini lane, role policy and parent-rule self-test passes', () => {
  const result = spawnSync(process.env.PYTHON || 'python', ['scripts/selftest_gemini.py'], {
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
  assert.equal(out.version, '3.4.1')
})

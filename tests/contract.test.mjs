import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { cp, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { CONTRACT_VERSION, loadContract } from '../lib/contract.js'

const root = path.dirname(path.dirname(fileURLToPath(import.meta.url)))
const checkRulesScript = path.join(root, 'scripts', 'check_rules.py')

function sha256(text) {
  return createHash('sha256').update(String(text), 'utf8').digest('hex')
}

function runPythonCheck(targetRoot) {
  const candidates = process.env.PYTHON ? [process.env.PYTHON] : ['python', 'python3']
  let lastResult = null
  for (const bin of candidates) {
    const res = spawnSync(bin, [checkRulesScript, '--root', targetRoot], { encoding: 'utf8' })
    if (!res.error) return res
    lastResult = res
  }
  throw lastResult?.error || new Error('python interpreter not found')
}

async function fixture() {
  const tmp = await mkdtemp(path.join(os.tmpdir(), 'mmc-contract-'))
  await cp(path.join(root, 'SKILL.md'), path.join(tmp, 'SKILL.md'))
  await cp(path.join(root, 'lib', 'rule-manifest.json'), path.join(tmp, 'lib', 'rule-manifest.json'))
  await cp(path.join(root, 'lib', 'rules.md'), path.join(tmp, 'lib', 'rules.md'))
  await cp(path.join(root, 'assets'), path.join(tmp, 'assets'), { recursive: true })
  return tmp
}

test('a valid package contract loads and hashes', async () => {
  const tmp = await fixture()
  try {
    const contract = await loadContract(tmp)
    assert.equal(contract.ok, true, contract.errors.join('; '))
    assert.equal(contract.ruleCount, 40)
    assert.match(contract.hash, /^[0-9a-f]{64}$/)
  } finally {
    await rm(tmp, { recursive: true, force: true })
  }
})

test('an altered clause is rejected at runtime', async () => {
  const tmp = await fixture()
  try {
    const file = path.join(tmp, 'lib', 'rules.md')
    const text = await readFile(file, 'utf8')
    await writeFile(file, text.replace(/^(1\. \*\*.+?\*\* ).*$/m, '$1ALTERED CLAUSE'), 'utf8')
    const contract = await loadContract(tmp)
    assert.equal(contract.ok, false)
    assert.ok(contract.errors.some((item) => item.includes('clause')), contract.errors.join('; '))
  } finally {
    await rm(tmp, { recursive: true, force: true })
  }
})

test('a changed v2.4.0 baseline is rejected', async () => {
  const tmp = await fixture()
  try {
    await writeFile(path.join(tmp, 'assets', 'rule-baseline.v24.sha256'), `${'0'.repeat(64)}\n`, 'utf8')
    const contract = await loadContract(tmp)
    assert.equal(contract.ok, false)
    assert.ok(contract.errors.some((item) => item.includes('baseline')), contract.errors.join('; '))
  } finally {
    await rm(tmp, { recursive: true, force: true })
  }
})

test('a changed rule 39 (even with rebuilt manifest/rules) is rejected', async () => {
  const tmp = await fixture()
  try {
    const file = path.join(tmp, 'lib', 'rules.md')
    const text = await readFile(file, 'utf8')
    await writeFile(file, text.replace(/^(39\. \*\*.+?\*\* ).*$/m, '$1ALTERED RULE 39'), 'utf8')
    const manifestPath = path.join(tmp, 'lib', 'rule-manifest.json')
    const manifest = JSON.parse(await readFile(manifestPath, 'utf8'))
    manifest.rules.find((r) => r.id === 39).text = 'ALTERED RULE 39'
    await writeFile(manifestPath, JSON.stringify(manifest, null, 2), 'utf8')
    const contract = await loadContract(tmp)
    assert.equal(contract.ok, false)
    assert.ok(contract.errors.some((item) => item.includes('outside approved')), contract.errors.join('; '))
  } finally {
    await rm(tmp, { recursive: true, force: true })
  }
})

test('a tampered parent snapshot is rejected even if related files move together', async () => {
  const tmp = await fixture()
  try {
    const p = path.join(tmp, 'assets', 'rule-parent-v341.json')
    const parent = JSON.parse(await readFile(p, 'utf8'))
    parent.rules[0].text = 'changed parent trust anchor'
    await writeFile(p, JSON.stringify(parent, null, 2), 'utf8')
    const newParentHash = sha256(parent.rules.map((r) => r.text.replace(/\s+/g, ' ').trim()).join('\n'))
    await writeFile(path.join(tmp, 'assets', 'rule-baseline.v341.sha256'), `${newParentHash}\n`, 'utf8')
    const amendPath = path.join(tmp, 'assets', 'rule-amendments.v342.json')
    const amend = JSON.parse(await readFile(amendPath, 'utf8'))
    amend.parent_baseline_sha256 = newParentHash
    amend.parent_rule_hashes['1'] = sha256('changed parent trust anchor')
    await writeFile(amendPath, JSON.stringify(amend, null, 2), 'utf8')
    const manifestPath = path.join(tmp, 'lib', 'rule-manifest.json')
    const manifest = JSON.parse(await readFile(manifestPath, 'utf8'))
    manifest.parent_baseline_sha256 = newParentHash
    await writeFile(manifestPath, JSON.stringify(manifest, null, 2), 'utf8')

    const contract = await loadContract(tmp)
    assert.equal(contract.ok, false)
    assert.ok(contract.errors.some((item) => item.includes('trusted parent')), contract.errors.join('; '))

    const py = runPythonCheck(tmp)
    assert.notEqual(py.status, 0)
    assert.match(py.stderr, /trusted parent/)
  } finally {
    await rm(tmp, { recursive: true, force: true })
  }
})

test('valid v3.4.2 contract and version consistency pass both Python and JS validators', async () => {
  const pkg = JSON.parse(await readFile(path.join(root, 'package.json'), 'utf8'))
  const manifest = JSON.parse(await readFile(path.join(root, 'lib', 'rule-manifest.json'), 'utf8'))
  const amend = JSON.parse(await readFile(path.join(root, 'assets', 'rule-amendments.v342.json'), 'utf8'))

  assert.equal(pkg.version, '3.4.2')
  assert.equal(CONTRACT_VERSION, '3.4.2')
  assert.equal(manifest.version, pkg.version)
  assert.equal(amend.release, pkg.version)

  const contract = await loadContract(root)
  assert.equal(contract.ok, true, contract.errors.join('; '))
  assert.equal(contract.version, '3.4.2')
  assert.equal(contract.ruleCount, 40)

  const py = runPythonCheck(root)
  assert.equal(py.status, 0, py.stderr)
  assert.match(py.stdout, /\[OK\] 40 rules verified/)
})

test('both Python and JS reject unapproved rule changes in SKILL.md, rules.md, and manifest', async () => {
  const tmp = await fixture()
  try {
    const skillPath = path.join(tmp, 'SKILL.md')
    const skillText = await readFile(skillPath, 'utf8')
    await writeFile(skillPath, skillText.replace(/^(39\. \*\*.+?\*\* ).*$/m, '$1ALTERED RULE 39'), 'utf8')

    const rulesPath = path.join(tmp, 'lib', 'rules.md')
    const rulesText = await readFile(rulesPath, 'utf8')
    await writeFile(rulesPath, rulesText.replace(/^(39\. \*\*.+?\*\* ).*$/m, '$1ALTERED RULE 39'), 'utf8')

    const manifestPath = path.join(tmp, 'lib', 'rule-manifest.json')
    const manifest = JSON.parse(await readFile(manifestPath, 'utf8'))
    manifest.rules.find((r) => r.id === 39).text = 'ALTERED RULE 39'
    await writeFile(manifestPath, JSON.stringify(manifest, null, 2), 'utf8')

    const contract = await loadContract(tmp)
    assert.equal(contract.ok, false)
    assert.ok(contract.errors.some((item) => item.includes('outside approved')), contract.errors.join('; '))

    const py = runPythonCheck(tmp)
    assert.notEqual(py.status, 0)
    assert.match(py.stderr, /outside the approved set/)
  } finally {
    await rm(tmp, { recursive: true, force: true })
  }
})

test('both Python and JS reject approval and baseline hash mismatches', async () => {
  const tmpApproval = await fixture()
  try {
    const approvalPath = path.join(tmpApproval, 'assets', 'rule-amendment-approval.v342.md')
    await writeFile(approvalPath, `${await readFile(approvalPath, 'utf8')}\ntampered\n`, 'utf8')

    const contract = await loadContract(tmpApproval)
    assert.equal(contract.ok, false)
    assert.ok(contract.errors.some((item) => item.includes('approval')), contract.errors.join('; '))

    const py = runPythonCheck(tmpApproval)
    assert.notEqual(py.status, 0)
    assert.match(py.stderr, /approval artifact sha256/)
  } finally {
    await rm(tmpApproval, { recursive: true, force: true })
  }

  const tmpBaseline = await fixture()
  try {
    const amendPath = path.join(tmpBaseline, 'assets', 'rule-amendments.v342.json')
    const amend = JSON.parse(await readFile(amendPath, 'utf8'))
    amend.baseline_sha256 = '0'.repeat(64)
    await writeFile(amendPath, JSON.stringify(amend, null, 2), 'utf8')

    const manifestPath = path.join(tmpBaseline, 'lib', 'rule-manifest.json')
    const manifest = JSON.parse(await readFile(manifestPath, 'utf8'))
    manifest.baseline_sha256 = '0'.repeat(64)
    await writeFile(manifestPath, JSON.stringify(manifest, null, 2), 'utf8')

    const contract = await loadContract(tmpBaseline)
    assert.equal(contract.ok, false)
    assert.ok(contract.errors.some((item) => item.includes('baseline_sha256')), contract.errors.join('; '))

    const py = runPythonCheck(tmpBaseline)
    assert.notEqual(py.status, 0)
    assert.match(py.stderr, /baseline_sha256/)
  } finally {
    await rm(tmpBaseline, { recursive: true, force: true })
  }
})

test('both Python and JS reject manifest version inconsistencies', async () => {
  const tmp = await fixture()
  try {
    const manifestPath = path.join(tmp, 'lib', 'rule-manifest.json')
    const manifest = JSON.parse(await readFile(manifestPath, 'utf8'))
    manifest.version = '3.4.1'
    await writeFile(manifestPath, JSON.stringify(manifest, null, 2), 'utf8')

    const contract = await loadContract(tmp)
    assert.equal(contract.ok, false)
    assert.ok(contract.errors.some((item) => item.includes('version mismatch')), contract.errors.join('; '))

    const py = runPythonCheck(tmp)
    assert.notEqual(py.status, 0)
    assert.match(py.stderr, /version mismatch/)
  } finally {
    await rm(tmp, { recursive: true, force: true })
  }
})

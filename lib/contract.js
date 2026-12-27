import { readFile } from 'node:fs/promises'
import path from 'node:path'
import { createHash } from 'node:crypto'

export const CONTRACT_VERSION = '3.4.0'
const V24 = 'da4dd9d490f2950f28cd55fd7fe5cfff77504fd986fe088071e671ee8653b482'
const V330 = '1b82385525d95f6ff858b7eb75eb992bf524d804275b1d294ebbb560bdbcff0f'
const ALLOWED = [1, 9, 11, 17, 20, 21, 22, 25]

function normalize(text) {
  return String(text ?? '').replace(/\s+/g, ' ').trim()
}
function sha256(text) {
  return createHash('sha256').update(String(text), 'utf8').digest('hex')
}
function digestRange(rules, end) {
  const body = []
  for (let id = 1; id <= end; id += 1) body.push(normalize(rules.get(id)?.text || ''))
  return sha256(body.join('\n'))
}
async function readText(root, rel) {
  try { return await readFile(path.join(root, rel), 'utf8') } catch { return null }
}

/**
 * Load and validate the canonical contract with the trusted parent anchor.
 * Only rules 1/9/11/17/20/21/22/25 may differ from the shipped v3.3.0 parent
 * snapshot; everything else (including 39-40) must be verbatim. The approved set
 * follows the user's detailed role-identity document. Source and installed
 * package both verify the hardcoded parent and v2.4.0 anchors.
 */
export async function loadContract(root) {
  try {
    const manifestText = await readText(root, 'lib/rule-manifest.json')
    const text = await readText(root, 'lib/rules.md')
    const parentText = await readText(root, 'assets/rule-parent-v330.json')
    const amendText = await readText(root, 'assets/rule-amendments.v340.json')
    const v24File = await readText(root, 'assets/rule-baseline.v24.sha256')
    const v330File = await readText(root, 'assets/rule-baseline.v330.sha256')
    const v340File = await readText(root, 'assets/rule-baseline.v340.sha256')
    const approvalText = amendText ? await readText(root, JSON.parse(amendText).approval_path || 'assets/rule-amendment-approval.v340.md') : null
    const errors = []
    const manifest = JSON.parse(manifestText || '{}')
    const parent = JSON.parse(parentText || '{}')
    const amend = JSON.parse(amendText || '{}')
    const rules = new Map()
    for (const rule of Array.isArray(manifest.rules) ? manifest.rules : []) {
      const id = Number(rule.id)
      if (!Number.isInteger(id) || id < 1 || id > 40) { errors.push(`manifest has an invalid rule id: ${rule.id}`); continue }
      if (rules.has(id)) errors.push(`manifest has duplicate rule ${id}`)
      rules.set(id, rule)
    }
    const rendered = new Map()
    for (const line of String(text || '').split(/\r?\n/)) {
      const match = line.match(/^(\d+)\. \*\*(.+?)\*\* (.*)$/)
      if (!match) continue
      rendered.set(Number(match[1]), match[3])
    }
    for (let id = 1; id <= 40; id += 1) {
      if (!rules.has(id)) { errors.push(`manifest is missing rule ${id}`); continue }
      if (!rendered.has(id)) { errors.push(`rules.md is missing rule ${id}`); continue }
      if (normalize(rendered.get(id)) !== normalize(rules.get(id).text)) errors.push(`rules.md clause ${id} differs from the manifest`)
      if (!rules.get(id).mechanism || !Array.isArray(rules.get(id).mechanism) || rules.get(id).mechanism.length === 0) errors.push(`rule ${id} has no mechanism`)
    }
    if (!String(text || '').includes('coordination({action:"contract"})')) errors.push('rules.md has no first-action instruction')
    const prules = new Map()
    for (const r of Array.isArray(parent.rules) ? parent.rules : []) prules.set(Number(r.id), r)
    if (prules.size !== 40) errors.push('trusted parent snapshot must contain rule ids 1-40')
    const parentFull = digestRange(prules, 40)
    if (parentFull !== V330) errors.push('trusted parent snapshot does not match V330_PARENT_SHA256')
    if (digestRange(prules, 38) !== V24) errors.push('trusted parent snapshot 1-38 does not match V24_BASELINE_SHA256')
    if (String(v330File || '').trim() !== V330) errors.push('asset rule-baseline.v330.sha256 mismatch')
    if (String(v24File || '').trim() !== V24) errors.push('asset rule-baseline.v24.sha256 mismatch')
    if (amend.parent_baseline_sha256 !== V330) errors.push('amendments parent_baseline_sha256 mismatch')
    if (amend.v24_baseline_sha256 !== V24) errors.push('amendments v24_baseline_sha256 mismatch')
    if (JSON.stringify(amend.allowed_rule_ids) !== JSON.stringify(ALLOWED)) errors.push(`amendments allowed_rule_ids must be [${ALLOWED.join(',')}]`)
    if (sha256(approvalText || '') !== amend.approval_sha256) errors.push('approval artifact sha256 mismatch')
    if (manifest.approval_sha256 !== amend.approval_sha256) errors.push('manifest approval_sha256 mismatch')
    const changed = []
    for (let id = 1; id <= 40; id += 1) {
      const oldHash = sha256(normalize(prules.get(id)?.text || ''))
      if (amend.parent_rule_hashes?.[String(id)] !== oldHash) errors.push(`parent_rule_hashes[${id}] mismatch`)
      if (sha256(normalize(rules.get(id)?.text || '')) !== oldHash) changed.push(id)
    }
    const outside = changed.filter((id) => !ALLOWED.includes(id))
    if (outside.length) errors.push(`rules outside approved set changed: ${outside.join(',')}`)
    if (JSON.stringify(changed) !== JSON.stringify(ALLOWED)) errors.push(`approved changed rule ids are ${changed.join(',')}`)
    const current = digestRange(rules, 38)
    if (String(v340File || '').trim() !== current) errors.push('asset rule-baseline.v340.sha256 mismatch')
    if (amend.baseline_sha256 !== current) errors.push('amendments baseline_sha256 mismatch')
    if (manifest.baseline_sha256 !== current) errors.push('manifest baseline_sha256 does not match current rules')
    if (manifest.parent_baseline_sha256 !== V330) errors.push('manifest parent_baseline_sha256 mismatch')
    if (manifest.v24_baseline_sha256 !== V24) errors.push('manifest v24_baseline_sha256 mismatch')
    if (JSON.stringify(manifest.amended_rules) !== JSON.stringify(ALLOWED)) errors.push(`manifest amended_rules must be [${ALLOWED.join(',')}]`)
    return {
      ok: errors.length === 0,
      text: text || '',
      hash: sha256(text || ''),
      version: manifest.version || CONTRACT_VERSION,
      errors,
      ruleCount: rules.size,
    }
  } catch (error) {
    return {
      ok: false, text: '', hash: '', version: CONTRACT_VERSION,
      errors: [`contract load failed: ${String(error?.message || error).slice(0, 200)}`], ruleCount: 0,
    }
  }
}

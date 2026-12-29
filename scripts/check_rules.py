#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Verify (or generate) the 40-rule manifest with a trusted parent anchor.

v3.4.2 amends exactly rules 1, 9, 11, 17, 21 and 25 under the user's v3.4.2 role
amendment approval. The trusted v3.4.1 parent snapshot is verified against the
hardcoded full-40 digest and the v3.4.0 1-38 digest (with the v2.4.0 1-38 historical
anchor also verified); only those six rules may differ. Source and installed-package
loaders use the same anchors (see lib/contract.js).
"""
import argparse
import hashlib
import json
import os
import re
import sys

V24_BASELINE_SHA256 = "da4dd9d490f2950f28cd55fd7fe5cfff77504fd986fe088071e671ee8653b482"
V340_BASELINE_SHA256 = "81790ab4a2985a9c1c81344ae97298754bd7c564679cf9ffb962bd0e7c9a154d"
V341_PARENT_SHA256 = "a361dc3247eae9b568df1220f6af08eb1725d2465e1aa182cd59bb07335920f5"
ALLOWED_RULE_IDS = (1, 9, 11, 17, 21, 25)
RULE_RE = re.compile(r"^(\d+)\.\s+\*\*(.+?)\*\*\s*(.*)$")
MECHANISMS = {
    1: ["prompt"], 2: ["prompt", "python"], 3: ["python"], 4: ["python"], 5: ["python"],
    6: ["python"], 7: ["python"], 8: ["python"], 9: ["python"], 10: ["python", "native"],
    11: ["python", "prompt"], 12: ["python"], 13: ["native"], 14: ["native", "prompt"],
    15: ["python"], 16: ["prompt"], 17: ["python", "prompt"], 18: ["python"],
    19: ["python"], 20: ["python", "prompt"], 21: ["prompt", "python"], 22: ["python"],
    23: ["python"], 24: ["python"], 25: ["python"], 26: ["python"],
    27: ["python", "native"], 28: ["python"], 29: ["python"], 30: ["python", "native"],
    31: ["python", "prompt"], 32: ["python"], 33: ["python"], 34: ["python", "native"],
    35: ["python"], 36: ["python"], 37: ["native", "python"], 38: ["prompt", "docs"],
    39: ["native"], 40: ["native"],
}


def normalize(text):
    return re.sub(r"\s+", " ", str(text or "")).strip()


def parse_skill(path):
    text = open(path, encoding="utf-8-sig").read()
    lines = text.splitlines()
    start = None
    for index, line in enumerate(lines):
        if line.strip() == "## Non-negotiables":
            start = index + 1
            break
    if start is None:
        raise SystemExit("SKILL.md has no '## Non-negotiables' section")
    rules = {}
    current = None
    for line in lines[start:]:
        if line.startswith("## "):
            break
        match = RULE_RE.match(line)
        if match:
            if current is not None:
                rules[current[0]] = current
            current = [int(match.group(1)), match.group(2).strip(), [match.group(3).strip()]]
            continue
        if current is not None and line.strip():
            current[2].append(line.strip())
    if current is not None:
        rules[current[0]] = current
    return {n: {"title": t, "text": normalize(" ".join(p for p in parts if p))}
            for n, t, parts in rules.values()}


def digest_1_38(rules):
    return hashlib.sha256("\n".join(normalize(rules[i]["text"]) for i in range(1, 39)).encode("utf-8")).hexdigest()


def digest_1_40(rules):
    return hashlib.sha256("\n".join(normalize(rules[i]["text"]) for i in range(1, 41)).encode("utf-8")).hexdigest()


def rule_hash(text):
    return hashlib.sha256(normalize(text).encode("utf-8")).hexdigest()


def load_trusted_parent(root, errors):
    path = os.path.join(root, "assets", "rule-parent-v341.json")
    try:
        parent = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError) as exc:
        errors.append(f"trusted parent snapshot unreadable: {exc}")
        return None
    try:
        prules = {int(r["id"]): r for r in parent.get("rules", [])}
        if sorted(prules) != list(range(1, 41)):
            errors.append("trusted parent snapshot must contain rule ids 1-40")
            return None
        actual_full = digest_1_40(prules)
        actual_1_38 = digest_1_38(prules)
        if actual_full != V341_PARENT_SHA256:
            errors.append("trusted parent snapshot does not match V341_PARENT_SHA256")
        if actual_1_38 != V340_BASELINE_SHA256:
            errors.append("trusted parent snapshot 1-38 does not match V340_BASELINE_SHA256")
        for fname, expected in (("rule-baseline.v341.sha256", V341_PARENT_SHA256),
                                ("rule-baseline.v340.sha256", V340_BASELINE_SHA256),
                                ("rule-baseline.v24.sha256", V24_BASELINE_SHA256)):
            fpath = os.path.join(root, "assets", fname)
            try:
                got = open(fpath, encoding="utf-8").read().strip()
            except OSError as exc:
                errors.append(f"missing {fname}: {exc}")
                continue
            if got != expected:
                errors.append(f"{fname} does not match its trusted anchor")
        return prules
    except (KeyError, TypeError, ValueError) as exc:
        errors.append(f"invalid trusted parent snapshot: {exc}")
        return None


def load_amendments(root, errors):
    path = os.path.join(root, "assets", "rule-amendments.v342.json")
    try:
        am = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError) as exc:
        errors.append(f"rule amendments unreadable: {exc}")
        return None
    if am.get("parent_baseline_sha256") != V341_PARENT_SHA256:
        errors.append("amendments parent_baseline_sha256 does not match V341_PARENT_SHA256")
    if am.get("v24_baseline_sha256") != V24_BASELINE_SHA256:
        errors.append("amendments v24_baseline_sha256 does not match V24_BASELINE_SHA256")
    allowed = am.get("allowed_rule_ids")
    if allowed != list(ALLOWED_RULE_IDS):
        errors.append("amendments allowed_rule_ids must be exactly "
                      f"{list(ALLOWED_RULE_IDS)}")
    approval_path = os.path.join(root, str(am.get("approval_path") or ""))
    try:
        approval_bytes = open(approval_path, "rb").read()
    except OSError as exc:
        errors.append(f"approval artifact unreadable: {exc}")
        return am
    approval_hash = hashlib.sha256(approval_bytes).hexdigest()
    if not am.get("approval_sha256") or am["approval_sha256"] != approval_hash:
        errors.append("approval artifact sha256 does not match amendments")
    return am


def validate_all(root, rules, parent, amendments, errors):
    if parent is None or amendments is None:
        return
    parent_hashes = amendments.get("parent_rule_hashes") or {}
    changed = []
    for i in range(1, 41):
        expected_old = rule_hash(parent[i]["text"])
        if parent_hashes.get(str(i)) != expected_old:
            errors.append(f"amendments parent_rule_hashes[{i}] does not match the trusted parent")
        if rule_hash(rules[i]["text"]) != expected_old:
            changed.append(i)
    outside = [i for i in changed if i not in ALLOWED_RULE_IDS]
    if outside:
        errors.append(f"rules outside the approved set changed: {outside}")
    if sorted(changed) != sorted(ALLOWED_RULE_IDS):
        errors.append(f"approved changed rule ids are {sorted(changed)}, expected {list(ALLOWED_RULE_IDS)}")
    if amendments.get("changed_rule_ids") not in (None, changed):
        errors.append("amendments changed_rule_ids does not match the actual changes")
    current = digest_1_38(rules)
    if amendments.get("baseline_sha256") != current:
        errors.append("amendments baseline_sha256 does not match the current 1-38 digest")
    v342 = os.path.join(root, "assets", "rule-baseline.v342.sha256")
    try:
        got = open(v342, encoding="utf-8").read().strip()
        if got != current:
            errors.append("assets/rule-baseline.v342.sha256 does not match current rules")
    except OSError as exc:
        errors.append(f"missing assets/rule-baseline.v342.sha256: {exc}")


def render_rules_md(manifest):
    out = ["# Multi-model coordination contract (v%s)\n" % manifest["version"],
           'Read this before acting. Then call `coordination({action:"contract"})`; until then '
           "the host denies every other tool call.\n"]
    for rule in manifest["rules"]:
        out.append(f"{rule['id']}. **{rule['title']}** {rule['text']}\n")
    return "\n".join(out)


def main():
    parser = argparse.ArgumentParser(description="verify the 40-rule contract")
    parser.add_argument("--root", default=".", help="repository root")
    parser.add_argument("--generate", action="store_true", help="write manifest and rules.md; never rewrites trust anchors")
    args = parser.parse_args()
    root = os.path.abspath(args.root)
    skill = os.path.join(root, "SKILL.md")
    manifest_path = os.path.join(root, "lib", "rule-manifest.json")
    rules_path = os.path.join(root, "lib", "rules.md")
    if not os.path.isfile(skill):
        print(f"[FAIL] missing {skill}", file=sys.stderr)
        return 2
    rules = parse_skill(skill)
    missing = [i for i in range(1, 41) if i not in rules]
    extra = [i for i in sorted(rules) if i > 40 or i < 1]
    if missing or extra:
        print(f"[FAIL] rule ids invalid; missing={missing} extra={extra}", file=sys.stderr)
        return 1
    errors = []
    parent = load_trusted_parent(root, errors)
    amendments = load_amendments(root, errors)
    if parent is not None:
        validate_all(root, rules, parent, amendments, errors)
    if args.generate:
        if errors:
            for problem in errors:
                print(f"[FAIL] {problem}", file=sys.stderr)
            return 1
        manifest = {
            "version": "3.4.2",
            "source": "SKILL.md v3.4.2 (rules 1/9/11/17/21/25 amended under approval; all other rules verbatim from v3.4.1/v3.3.0/v2.4.0)",
            "parent_baseline_sha256": V341_PARENT_SHA256,
            "v24_baseline_sha256": V24_BASELINE_SHA256,
            "baseline_sha256": digest_1_38(rules),
            "approval_sha256": (amendments or {}).get("approval_sha256"),
            "amended_rules": list(ALLOWED_RULE_IDS),
            "rules": [
                {"id": i, "title": rules[i]["title"], "mechanism": MECHANISMS[i],
                 "text": normalize(rules[i]["text"])}
                for i in range(1, 41)
            ],
        }
        os.makedirs(os.path.dirname(manifest_path), exist_ok=True)
        with open(manifest_path, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        with open(rules_path, "w", encoding="utf-8") as handle:
            handle.write(render_rules_md(manifest))
        print(f"[OK] generated {manifest_path} and {rules_path}")
        return 0
    if not os.path.isfile(manifest_path):
        errors.append("manifest is missing")
    else:
        try:
            manifest = json.load(open(manifest_path, encoding="utf-8"))
            entries = {int(row["id"]): row for row in manifest.get("rules", [])}
            for i in range(1, 41):
                if i not in entries:
                    errors.append(f"manifest is missing rule {i}")
                    continue
                if normalize(entries[i].get("text")) != normalize(rules[i]["text"]):
                    errors.append(f"rule {i} differs from SKILL.md")
                if not entries[i].get("mechanism"):
                    errors.append(f"rule {i} has no mechanism")
            if manifest.get("version") != "3.4.2":
                errors.append("manifest version mismatch: expected 3.4.2")
            if manifest.get("parent_baseline_sha256") != V341_PARENT_SHA256:
                errors.append("manifest parent_baseline_sha256 mismatch")
            if manifest.get("v24_baseline_sha256") != V24_BASELINE_SHA256:
                errors.append("manifest v24_baseline_sha256 mismatch")
            if manifest.get("baseline_sha256") != digest_1_38(rules):
                errors.append("manifest baseline_sha256 does not match current rules")
            if amendments and manifest.get("approval_sha256") != amendments.get("approval_sha256"):
                errors.append("manifest approval_sha256 does not match amendments")
            if manifest.get("amended_rules") != list(ALLOWED_RULE_IDS):
                errors.append("manifest amended_rules must be exactly "
                              f"{list(ALLOWED_RULE_IDS)}")
        except (OSError, ValueError, KeyError) as exc:
            errors.append(f"manifest invalid: {exc}")
    if not os.path.isfile(rules_path):
        errors.append("lib/rules.md is missing")
    else:
        rendered = open(rules_path, encoding="utf-8").read()
        if 'coordination({action:"contract"})' not in rendered:
            errors.append("rules.md has no first-action instruction")
        for i in range(1, 41):
            if f"\n{i}. " not in rendered:
                errors.append(f"rules.md is missing rule {i}")
        if rendered != render_rules_md({
            "version": (json.load(open(manifest_path, encoding="utf-8")).get("version") if os.path.isfile(manifest_path) else "3.4.2"),
            "rules": [{"id": i, "title": rules[i]["title"], "text": normalize(rules[i]["text"])} for i in range(1, 41)],
        }):
            errors.append("rules.md is not the exact rendered form of SKILL.md")
    if errors:
        for problem in errors:
            print(f"[FAIL] {problem}", file=sys.stderr)
        return 1
    print(f"[OK] 40 rules verified; baseline {digest_1_38(rules)[:16]}...; parent {V341_PARENT_SHA256[:16]}...")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

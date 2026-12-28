#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Fixed three-role ownership and rework remediation policy.

Standard-library only. Enforces:
1. Fixed role boundaries:
   - DeepSeek: pure execution supervisor (planning, governance, coordination, delivery_check).
   - Gemini: sole production & technical research/design engineer (work, integrate, remediation).
   - GPT: independent supervisor & strategic advisor (review only).
2. Closed fallback reason allowlist: ("unavailable", "quota_exhausted", "repeated_failure")
   retained for audit/error classification only (never to reassign production/remediation).
3. Sole-producer ownership on work, integrate, and rework/retry nodes (Gemini only).
4. Unconditional ban on DeepSeek/dsh and GPT/codex owning work, integrate, or remediation nodes.
"""

from __future__ import annotations

import re
from typing import Any

FALLBACK_REASONS: tuple[str, ...] = (
    "unavailable",
    "quota_exhausted",
    "repeated_failure",
)

PRODUCTION_OWNERS: tuple[str, ...] = ("gemini",)
SUPERVISOR_OWNERS: tuple[str, ...] = ("gpt",)
WORK_NODE_KINDS: tuple[str, ...] = ("work", "integrate")

ROLE_OWNERS: dict[str, dict[str, Any]] = {
    "deepseek": {
        "name": "DeepSeek",
        "lane": "dsh",
        "default_model": "deepseek-v4.1-flash",
        "display_model": "V4.1 Flash",
        "host_alias": "deepseek-flash",
        "upgrade_model": "Thinking",
        "primary_role": "execution_supervisor",
        "secondary_role": None,
        "primary_role_zh": "执行主管",
        "secondary_role_zh": None,
        "can_plan": True,
        "can_produce": False,
        "can_remediate": False,
        "can_review": False,
        "can_delivery_check": True,
    },
    "gemini": {
        "name": "Gemini",
        "lane": "gemini",
        "default_model": "gemini-4-hydrogen-medium",
        "display_model": "4 Hydrogen",
        "host_alias": "gemini:auto",
        "upgrade_model": "gemini-4-carbon-high",
        "upgrade_display": "4 Carbon",
        "primary_role": "primary_production_engineer",
        "secondary_role": "technical_research_and_design_engineer",
        "primary_role_zh": "主生产工程师",
        "secondary_role_zh": "技术研究与方案设计工程师",
        "can_plan": False,
        "can_produce": True,
        "can_remediate": True,
        "can_review": False,
        "can_delivery_check": False,
    },
    "gpt": {
        "name": "GPT",
        "lane": "codex",
        "default_model": "gpt-6.2-sol",
        "display_model": "6.2 Sol",
        "host_alias": "codex:gpt-6.2-sol",
        "upgrade_model": "gpt-6.3-astra",
        "upgrade_display": "6.3 Astra",
        "primary_role": "independent_supervisor",
        "secondary_role": "strategic_advisor",
        "primary_role_zh": "独立监工",
        "secondary_role_zh": "战略顾问",
        "can_plan": False,
        "can_produce": False,
        "can_remediate": False,
        "can_review": True,
        "can_delivery_check": False,
    },
}

ROLES = ROLE_OWNERS

RESPONSIBILITIES: dict[str, dict[str, str | None]] = {
    owner: {
        "primary": spec["primary_role"],
        "secondary": spec["secondary_role"],
        "primary_zh": spec["primary_role_zh"],
        "secondary_zh": spec["secondary_role_zh"],
        "summary": (
            f"{spec['primary_role_zh']} + {spec['secondary_role_zh']}"
            if spec.get("secondary_role_zh")
            else spec["primary_role_zh"]
        ),
    }
    for owner, spec in ROLE_OWNERS.items()
}

_GPT_RE = re.compile(r"(?:^|[:/_\s.-])(codex|gpt|openai|astra|sol)(?:$|[:/_\s.-])", re.IGNORECASE)
_GEMINI_RE = re.compile(r"(?:^|[:/_\s.-])(gemini|google|hydrogen|carbon)(?:$|[:/_\s.-])", re.IGNORECASE)
_DEEPSEEK_RE = re.compile(r"(?:^|[:/_\s.-])(dsh|deepseek)(?:$|[:/_\s.-])", re.IGNORECASE)

_PROTECTED_LANE_OWNERS: dict[str, str] = {
    "codex": "gpt",
    "gpt": "gpt",
    "openai": "gpt",
    "gemini": "gemini",
    "google": "gemini",
    "dsh": "deepseek",
    "deepseek": "deepseek",
}


def _extract_fields(assignee: Any) -> tuple[str, str, str]:
    if isinstance(assignee, dict):
        return (
            str(assignee.get("lane") or "").strip(),
            str(assignee.get("provider") or "").strip(),
            str(assignee.get("model") or "").strip(),
        )
    if isinstance(assignee, str):
        raw = assignee.strip()
        if ":" in raw:
            lane, rest = raw.split(":", 1)
            return lane.strip(), "", rest.strip()
        return "", "", raw
    return "", "", ""


def _detect_token_owners(token: str) -> set[str]:
    owners: set[str] = set()
    if not token:
        return owners
    if _GPT_RE.search(token):
        owners.add("gpt")
    if _GEMINI_RE.search(token):
        owners.add("gemini")
    if _DEEPSEEK_RE.search(token):
        owners.add("deepseek")
    return owners


def _inspect_assignee(assignee: Any) -> tuple[str | None, str | None, str, str, set[str]]:
    """Inspect assignee into (owner, conflict_code, conflict_message, lane_lower, involved_owners).

    Explicit protected lanes take precedence and must not be overridden by
    conflicting provider/model names. Explicit non-protected lanes (e.g. 'http')
    cannot be promoted to a protected role via provider/model labels.
    """
    lane, provider, model = _extract_fields(assignee)
    lane_l = lane.lower()
    provider_l = provider.lower()
    model_l = model.lower()

    if not (lane_l or provider_l or model_l):
        return None, None, "", "", set()

    provider_owners = _detect_token_owners(provider_l)
    model_owners = _detect_token_owners(model_l)
    field_owners = provider_owners | model_owners
    lane_owner = _PROTECTED_LANE_OWNERS.get(lane_l) if lane_l else None
    involved_owners = set(field_owners)
    if lane_owner is not None:
        involved_owners.add(lane_owner)

    if len(provider_owners) > 1 or len(model_owners) > 1 or len(field_owners) > 1:
        return (
            None,
            "assignee_identity_conflict",
            f"conflicting provider/model identities {sorted(field_owners)} in assignee",
            lane_l,
            involved_owners,
        )

    if lane_l:
        if lane_owner is None:
            if field_owners:
                return (
                    None,
                    "unprotected_lane_spoof",
                    f"non-protected lane {lane!r} cannot claim protected role {sorted(field_owners)}",
                    lane_l,
                    involved_owners,
                )
            return None, None, "", lane_l, set()

        if field_owners and field_owners != {lane_owner}:
            return (
                None,
                "assignee_identity_conflict",
                f"explicit lane {lane!r} ({lane_owner}) conflicts with provider/model identity {sorted(field_owners)}",
                lane_l,
                involved_owners,
            )
        return lane_owner, None, "", lane_l, involved_owners

    if len(field_owners) == 1:
        return next(iter(field_owners)), None, "", "", involved_owners
    return None, None, "", "", set()


def _resolve_assignee(assignee: Any) -> tuple[str | None, str | None, str, str]:
    """Resolve assignee into (owner, conflict_code, conflict_message, lane_lower)."""
    owner, conflict_code, conflict_msg, lane_l, _ = _inspect_assignee(assignee)
    return owner, conflict_code, conflict_msg, lane_l


def normalize_owner(assignee: Any) -> str | None:
    """Normalize an assignee dict or string into 'gpt', 'gemini', 'deepseek', or None."""
    owner, _, _, _ = _resolve_assignee(assignee)
    return owner


def is_gpt_assignee(assignee: Any) -> bool:
    """Return True if the assignee resolves to GPT/codex/openai or carries a conflicting GPT/codex identity."""
    owner, conflict_code, _, lane_l, involved = _inspect_assignee(assignee)
    if owner == "gpt":
        return True
    return bool(
        conflict_code is not None and (lane_l in {"codex", "gpt", "openai"} or "gpt" in involved)
    )


def is_deepseek_assignee(assignee: Any) -> bool:
    """Return True if the assignee resolves to DeepSeek/dsh or carries a conflicting DeepSeek/dsh identity."""
    owner, conflict_code, _, lane_l, involved = _inspect_assignee(assignee)
    if owner == "deepseek":
        return True
    return bool(
        conflict_code is not None and (lane_l in {"dsh", "deepseek"} or "deepseek" in involved)
    )


def role_for_task(kind: str | None) -> str:
    """Return the canonical role category for a task/node kind."""
    k = str(kind or "").strip().lower()
    if k in {"review", "plan-review"}:
        return "independent_supervisor"
    if k in {"plan", "lead", "delivery-check", "delivery_check"}:
        return "execution_supervisor"
    if k in {"work", "integrate", "produce"}:
        return "primary_production_engineer"
    return "unknown"


def validate_fallback_reason(reason: Any) -> tuple[bool, str | None, str]:
    """Validate an optional fallback reason against the closed allowlist."""
    if reason is None:
        return True, None, "ok"
    if not isinstance(reason, str):
        return False, None, "fallback_reason must be a string"
    val = reason.strip()
    if not val or val not in FALLBACK_REASONS:
        allowed = ", ".join(FALLBACK_REASONS)
        return False, val or None, f"invalid fallback_reason {reason!r}; allowed: {allowed}"
    return True, val, "ok"


def _resolve_receipt_identity(receipt: dict[str, Any]) -> tuple[str | None, str | None, str]:
    """Resolve and cross-check all identity-bearing fields in a production receipt.

    Every present non-empty identity field must resolve cleanly without conflict
    and all must agree on the exact same owner.
    """
    candidates: list[tuple[str, Any]] = []

    if any(receipt.get(k) not in (None, "") for k in ("lane", "provider", "model")):
        candidates.append(
            (
                "lane/provider/model",
                {
                    "lane": receipt.get("lane"),
                    "provider": receipt.get("provider"),
                    "model": receipt.get("model"),
                },
            )
        )

    if any(receipt.get(k) not in (None, "") for k in ("child_lane", "child_provider", "child_model")):
        candidates.append(
            (
                "child_lane/child_provider/child_model",
                {
                    "lane": receipt.get("child_lane"),
                    "provider": receipt.get("child_provider"),
                    "model": receipt.get("child_model"),
                },
            )
        )

    for key in ("producer", "assignee", "owner", "original_producer", "child_model"):
        val = receipt.get(key)
        if val not in (None, ""):
            candidates.append((key, val))

    if not candidates:
        return None, "rework_owner_unconfirmed", "production receipt producer identity is missing"

    resolved_owners: set[str] = set()
    for field_name, val in candidates:
        owner, conflict_code, conflict_msg, _ = _resolve_assignee(val)
        if conflict_code is not None or owner is None:
            detail = f" ({conflict_msg})" if conflict_msg else ""
            return (
                None,
                "rework_owner_unconfirmed",
                f"production receipt field {field_name!r} is unrecognized or conflicting{detail}",
            )
        resolved_owners.add(owner)

    if len(resolved_owners) != 1:
        return (
            None,
            "rework_owner_unconfirmed",
            f"conflicting producer identities {sorted(resolved_owners)} in production receipt",
        )

    return next(iter(resolved_owners)), None, "ok"


_VERIFIED_STATES: frozenset[str] = frozenset(
    {
        "true",
        "1",
        "yes",
        "ok",
        "pass",
        "passed",
        "verified",
        "child",
        "artifact",
        "delivery_check",
        "host",
    }
)


def _is_verified_flag(val: Any) -> bool:
    """Return True iff `val` is an explicit positive verification marker."""
    if val is True:
        return True
    if isinstance(val, str):
        return val.strip().lower() in _VERIFIED_STATES
    return False


def _extract_nonempty_str_set(mapping: dict[str, Any], keys: tuple[str, ...]) -> tuple[bool, set[str]]:
    """Collect distinct non-empty string values across keys; returns (valid_types, values)."""
    values: set[str] = set()
    for key in keys:
        if key not in mapping or mapping[key] is None:
            continue
        val = mapping[key]
        if not isinstance(val, str):
            return False, values
        cleaned = val.strip()
        if not cleaned:
            return False, values
        values.add(cleaned)
    return True, values


def _parse_positive_int(val: Any) -> int | None:
    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
        return None
    return val


def _extract_unique_int(mapping: dict[str, Any], keys: tuple[str, ...]) -> tuple[bool, int | None]:
    """Extract a single unique positive integer across `keys`."""
    values: set[int] = set()
    for key in keys:
        if key not in mapping or mapping[key] is None:
            continue
        parsed = _parse_positive_int(mapping[key])
        if parsed is None:
            return False, None
        values.add(parsed)
    if len(values) != 1:
        return False, None
    return True, next(iter(values))


def _extract_unique_hex_hash(mapping: dict[str, Any], keys: tuple[str, ...]) -> tuple[bool, str | None]:
    """Extract a single unique lowercased hex hash across `keys`."""
    ok, raw_vals = _extract_nonempty_str_set(mapping, keys)
    if not ok:
        return False, None
    lowered = {h.lower() for h in raw_vals}
    if len(lowered) != 1:
        return False, None
    sha_val = next(iter(lowered))
    if not re.fullmatch(r"[0-9a-f]{7,128}", sha_val):
        return False, None
    return True, sha_val


def _validate_single_original_record(
    record: Any,
    source_name: str,
    expected_owner: str,
) -> tuple[bool, str, str, dict[str, Any] | None]:
    """Validate and normalize one original production record source."""
    if not isinstance(record, dict) or not record:
        return (
            False,
            "rework_owner_unconfirmed",
            f"{source_name} must be a non-empty dict",
            None,
        )

    if not _is_verified_flag(record.get("verified")):
        return (
            False,
            "rework_owner_unconfirmed",
            f"{source_name} is not in a verified state",
            None,
        )

    rec_owner, id_code, id_msg = _resolve_receipt_identity(record)
    if id_code is not None or rec_owner is None:
        return False, id_code or "rework_owner_unconfirmed", id_msg, None
    if rec_owner not in PRODUCTION_OWNERS or rec_owner != expected_owner:
        return (
            False,
            "rework_cross_owner_forbidden",
            f"{source_name} produced by {rec_owner!r} cannot be remediated by {expected_owner!r}",
            None,
        )

    # 1. Unique node_id
    ok_nodes, node_ids = _extract_nonempty_str_set(record, ("node_id", "node", "work_package_node", "id"))
    if not ok_nodes or len(node_ids) != 1:
        return False, "rework_owner_unconfirmed", f"{source_name} must bind a unique node_id", None
    orig_node_id = next(iter(node_ids))

    # 2. Unique produce/request ID
    req_keys = ("request_id", "produce_id", "produce_request_id", "original_request_id")
    ok_reqs, req_ids = _extract_nonempty_str_set(record, req_keys)
    if not ok_reqs or len(req_ids) != 1:
        return (
            False,
            "rework_owner_unconfirmed",
            f"{source_name} must bind a unique request_id/produce_id",
            None,
        )
    orig_req_id = next(iter(req_ids))

    # 3. Unique production attempt
    attempt_keys = ("production_attempt", "original_attempt", "attempt")
    ok_att, orig_attempt = _extract_unique_int(record, attempt_keys)
    if not ok_att or orig_attempt is None:
        return (
            False,
            "rework_owner_unconfirmed",
            f"{source_name} must bind a unique positive integer production attempt",
            None,
        )

    # 4. Unique artifact & hash
    ok_arts, arts = _extract_nonempty_str_set(record, ("artifact",))
    if not ok_arts or len(arts) != 1:
        return False, "rework_owner_unconfirmed", f"{source_name} must bind a unique artifact", None
    orig_artifact = next(iter(arts))

    sha_keys = ("artifact_sha256", "artifact_hash", "sha256", "hash")
    ok_sha, orig_hash = _extract_unique_hex_hash(record, sha_keys)
    if not ok_sha or orig_hash is None:
        return (
            False,
            "rework_owner_unconfirmed",
            f"{source_name} must bind a unique valid artifact hash",
            None,
        )

    ok_commits, commits_raw = _extract_nonempty_str_set(record, ("commit",))
    if not ok_commits or len({c.lower() for c in commits_raw}) > 1:
        return False, "rework_owner_unconfirmed", f"{source_name} has invalid commit field", None
    orig_commit = next(iter({c.lower() for c in commits_raw})) if commits_raw else None

    return (
        True,
        "ok",
        "ok",
        {
            "owner": rec_owner,
            "node_id": orig_node_id,
            "request_id": orig_req_id,
            "attempt": orig_attempt,
            "artifact": orig_artifact,
            "hash": orig_hash,
            "commit": orig_commit,
        },
    )


def _extract_verified_original_record(
    node: dict[str, Any] | None,
    original_record: dict[str, Any] | None,
    expected_owner: str,
) -> tuple[bool, str, str, dict[str, Any] | None]:
    """Collect, validate, and cross-check all original production record sources.

    Every provided source (`original_record`, `node['original_production_record']`,
    `node['production_record']`) must be verified, internally consistent, and
    mutually identical; any missing source or field conflict is rejected.
    """
    sources: list[tuple[str, Any]] = []
    if original_record is not None:
        sources.append(("original_record", original_record))
    if isinstance(node, dict) and "original_production_record" in node:
        sources.append(("node.original_production_record", node.get("original_production_record")))
    if isinstance(node, dict) and "production_record" in node:
        sources.append(("node.production_record", node.get("production_record")))

    if not sources:
        return (
            False,
            "rework_owner_unconfirmed",
            "rework/retry node cannot proceed because verified original production record is missing",
            None,
        )

    normalized: list[tuple[str, dict[str, Any]]] = []
    for source_name, raw_rec in sources:
        ok, code, msg, norm_rec = _validate_single_original_record(raw_rec, source_name, expected_owner)
        if not ok or norm_rec is None:
            return False, code, msg, None
        normalized.append((source_name, norm_rec))

    canonical_name, canonical = normalized[0]
    for other_name, other in normalized[1:]:
        for field in ("owner", "node_id", "request_id", "attempt", "artifact", "hash", "commit"):
            if other[field] != canonical[field]:
                return (
                    False,
                    "rework_owner_unconfirmed",
                    f"conflicting {field} between {canonical_name} and {other_name}",
                    None,
                )

    if isinstance(node, dict):
        ok_n_ids, n_ids = _extract_nonempty_str_set(node, ("id", "node_id"))
        if not ok_n_ids or len(n_ids) != 1:
            return False, "rework_owner_unconfirmed", "rework node is missing a valid unique id", None
        if next(iter(n_ids)) != canonical["node_id"]:
            return (
                False,
                "rework_owner_unconfirmed",
                f"original production record node_id {canonical['node_id']!r} does not match current node",
                None,
            )

        req_keys = ("request_id", "produce_id", "produce_request_id", "original_request_id")
        ok_n_reqs, n_reqs = _extract_nonempty_str_set(node, req_keys)
        if not ok_n_reqs or len(n_reqs) > 1 or (n_reqs and next(iter(n_reqs)) != canonical["request_id"]):
            return (
                False,
                "rework_owner_unconfirmed",
                "rework node request_id conflicts with original production record",
                None,
            )

        # Verify node's original/production attempt separately from current retry attempt.
        prod_att_keys = ("production_attempt", "original_attempt")
        if any(k in node and node[k] is not None for k in prod_att_keys):
            ok_n_prod_att, n_prod_att = _extract_unique_int(node, prod_att_keys)
            if not ok_n_prod_att or n_prod_att != canonical["attempt"]:
                return (
                    False,
                    "rework_owner_unconfirmed",
                    "rework node production_attempt/original_attempt conflicts with original production record",
                    None,
                )

        if node.get("attempt") is not None:
            node_attempt = _parse_positive_int(node.get("attempt"))
            if node_attempt is None or canonical["attempt"] > node_attempt:
                return (
                    False,
                    "rework_owner_unconfirmed",
                    "original production attempt is invalid for current node attempt",
                    None,
                )

        ok_n_arts, n_arts = _extract_nonempty_str_set(node, ("artifact",))
        if not ok_n_arts or len(n_arts) > 1 or (n_arts and next(iter(n_arts)) != canonical["artifact"]):
            return (
                False,
                "rework_owner_unconfirmed",
                "rework node artifact conflicts with original production record",
                None,
            )

        sha_keys = ("artifact_sha256", "artifact_hash", "sha256", "hash")
        ok_n_shas, n_shas_raw = _extract_nonempty_str_set(node, sha_keys)
        n_shas = {h.lower() for h in n_shas_raw}
        if not ok_n_shas or len(n_shas) > 1 or (n_shas and next(iter(n_shas)) != canonical["hash"]):
            return (
                False,
                "rework_owner_unconfirmed",
                "rework node artifact hash conflicts with original production record",
                None,
            )

    return True, "ok", "ok", canonical


def _verify_rework_receipt(
    receipt: Any,
    expected_owner: str,
    expected_record: dict[str, Any],
) -> tuple[bool, str, str, str | None]:
    """Verify a rework/production receipt against a verified original production record."""
    if not isinstance(receipt, dict) or not receipt:
        return (
            False,
            "rework_owner_unconfirmed",
            (
                "rework/retry node cannot proceed because production evidence/receipt is missing; "
                "only explicit Gemini-owned work with matching production receipt may be remediated"
            ),
            None,
        )

    if not _is_verified_flag(receipt.get("verified")):
        return (
            False,
            "rework_owner_unconfirmed",
            "rework/retry node production receipt is not in a verified state",
            None,
        )

    res_owner, id_code, id_msg = _resolve_receipt_identity(receipt)
    if id_code is not None or res_owner is None:
        return False, id_code or "rework_owner_unconfirmed", id_msg, res_owner
    if res_owner not in PRODUCTION_OWNERS or res_owner != expected_owner:
        return (
            False,
            "rework_cross_owner_forbidden",
            f"rework/retry node production receipt produced by {res_owner!r} cannot be remediated by {expected_owner!r}",
            res_owner,
        )

    # 1. Node binding
    ok_r_nodes, r_nodes = _extract_nonempty_str_set(receipt, ("node_id", "node", "work_package_node"))
    if not ok_r_nodes or len(r_nodes) != 1:
        return (
            False,
            "rework_owner_unconfirmed",
            "production receipt must bind a single valid node_id",
            res_owner,
        )
    receipt_node_id = next(iter(r_nodes))
    if receipt_node_id != expected_record["node_id"]:
        return (
            False,
            "rework_owner_unconfirmed",
            f"production receipt node_id {receipt_node_id!r} does not match original production record {expected_record['node_id']!r}",
            res_owner,
        )

    # 2. Original production request binding (request_id / produce_id)
    req_keys = ("request_id", "produce_id", "produce_request_id")
    ok_r_reqs, r_reqs = _extract_nonempty_str_set(receipt, req_keys)
    if not ok_r_reqs or len(r_reqs) != 1:
        return (
            False,
            "rework_owner_unconfirmed",
            "production receipt must bind a single valid request_id/produce_id",
            res_owner,
        )
    receipt_req_id = next(iter(r_reqs))
    if receipt_req_id != expected_record["request_id"]:
        return (
            False,
            "rework_owner_unconfirmed",
            f"production receipt request_id {receipt_req_id!r} does not match original production record {expected_record['request_id']!r}",
            res_owner,
        )

    # 3. Unique production attempt binding
    ok_r_att, receipt_attempt = _extract_unique_int(receipt, ("attempt", "production_attempt", "original_attempt"))
    if not ok_r_att or receipt_attempt is None:
        return (
            False,
            "rework_owner_unconfirmed",
            "production receipt must bind a unique positive integer attempt",
            res_owner,
        )
    if receipt_attempt != expected_record["attempt"]:
        return (
            False,
            "rework_owner_unconfirmed",
            f"production receipt attempt {receipt_attempt} does not match original production attempt {expected_record['attempt']}",
            res_owner,
        )

    # 4. Unique artifact and hash binding
    ok_r_arts, r_arts = _extract_nonempty_str_set(receipt, ("artifact",))
    if not ok_r_arts or len(r_arts) != 1:
        return (
            False,
            "rework_owner_unconfirmed",
            "production receipt must bind a unique non-empty artifact",
            res_owner,
        )
    receipt_artifact = next(iter(r_arts))
    if receipt_artifact != expected_record["artifact"]:
        return (
            False,
            "rework_owner_unconfirmed",
            f"production receipt artifact {receipt_artifact!r} does not match original artifact {expected_record['artifact']!r}",
            res_owner,
        )

    sha_keys = ("artifact_sha256", "artifact_hash", "sha256", "hash")
    ok_r_sha, receipt_hash = _extract_unique_hex_hash(receipt, sha_keys)
    if not ok_r_sha or receipt_hash is None:
        return (
            False,
            "rework_owner_unconfirmed",
            "production receipt must bind a unique valid artifact hash",
            res_owner,
        )
    if receipt_hash != expected_record["hash"]:
        return (
            False,
            "rework_owner_unconfirmed",
            "production receipt artifact hash does not match original production record hash",
            res_owner,
        )

    ok_r_commits, r_commits_raw = _extract_nonempty_str_set(receipt, ("commit",))
    if not ok_r_commits or len({c.lower() for c in r_commits_raw}) > 1:
        return False, "rework_owner_unconfirmed", "production receipt has invalid commit field", res_owner
    if r_commits_raw and expected_record.get("commit"):
        if next(iter({c.lower() for c in r_commits_raw})) != expected_record["commit"]:
            return (
                False,
                "rework_owner_unconfirmed",
                "production receipt commit does not match original production record commit",
                res_owner,
            )

    return True, "ok", "ok", res_owner


def _verify_remediation_authorization(
    *,
    actor: Any,
    producer: Any = None,
    previous_assignee: Any = None,
    node: dict[str, Any] | None = None,
    original_record: dict[str, Any] | None = None,
    receipt: dict[str, Any] | None = None,
    require_producer: bool = False,
    require_previous_assignee: bool = False,
) -> tuple[bool, str, str, str | None, bool]:
    """Unified remediation authorization check shared by all rework/remediation entry points."""
    actor_owner, actor_conflict, actor_conflict_msg, _ = _resolve_assignee(actor)
    if actor_conflict is not None:
        return False, actor_conflict, actor_conflict_msg, None, False
    if actor_owner not in PRODUCTION_OWNERS:
        return (
            False,
            "rework_cross_owner_forbidden" if actor_owner is not None else "rework_owner_unconfirmed",
            f"remediation actor {actor_owner!r} is not an allowed production owner",
            None,
            False,
        )

    reported_prev: str | None = None
    if require_producer or producer is not None:
        prod_owner, prod_conflict, prod_conflict_msg, _ = _resolve_assignee(producer)
        if prod_conflict is not None or prod_owner is None:
            msg = "rework/retry node cannot proceed because producer is missing or unrecognized"
            if prod_conflict_msg:
                msg = f"{msg} ({prod_conflict_msg})"
            return False, "rework_owner_unconfirmed", msg, prod_owner, False
        if prod_owner not in PRODUCTION_OWNERS or prod_owner != actor_owner:
            return (
                False,
                "rework_cross_owner_forbidden",
                f"work produced by {prod_owner!r} cannot be remediated by {actor_owner!r}",
                prod_owner,
                True,
            )
        reported_prev = prod_owner

    # 1. Require a trusted, confirmed original_producer on the node when node is provided.
    if isinstance(node, dict) and "original_producer" in node:
        orig_raw = node.get("original_producer")
        orig_owner, orig_conflict_code, orig_conflict_msg, _ = _resolve_assignee(orig_raw)
        if orig_conflict_code is not None or orig_owner is None:
            msg = (
                "rework/retry node cannot proceed because original_producer is missing or "
                "unrecognized; only explicit Gemini-owned work with matching production receipt "
                "may be remediated by Gemini"
            )
            if orig_conflict_msg:
                msg = f"{msg} ({orig_conflict_msg})"
            return False, "rework_owner_unconfirmed", msg, orig_owner, False
        if orig_owner not in PRODUCTION_OWNERS or orig_owner != actor_owner:
            return (
                False,
                "rework_cross_owner_forbidden",
                (
                    f"rework/retry node original_producer {orig_owner!r} cannot be remediated by "
                    f"{actor_owner!r}; fallback_reason is audit-only and does not authorize "
                    "cross-owner remediation"
                ),
                orig_owner,
                True,
            )
        reported_prev = orig_owner

    # 2. Check fallback_history earliest producer if present.
    if isinstance(node, dict) and isinstance(node.get("fallback_history"), list) and node["fallback_history"]:
        first_entry = node["fallback_history"][0]
        if not isinstance(first_entry, dict):
            return (
                False,
                "rework_owner_unconfirmed",
                "rework/retry node cannot proceed because fallback_history original producer entry is invalid",
                None,
                False,
            )
        hist_owner, hist_conflict_code, hist_conflict_msg, _ = _resolve_assignee(
            first_entry.get("from_assignee")
        )
        if hist_owner is None and hist_conflict_code is None and isinstance(first_entry.get("from_owner"), str):
            raw_hist = first_entry["from_owner"].strip().lower()
            if raw_hist in ROLE_OWNERS:
                hist_owner = raw_hist
        if hist_conflict_code is not None or hist_owner is None:
            msg = (
                "rework/retry node cannot proceed because fallback_history original producer "
                "is missing or unrecognized"
            )
            if hist_conflict_msg:
                msg = f"{msg} ({hist_conflict_msg})"
            return False, "rework_owner_unconfirmed", msg, hist_owner, False
        if hist_owner not in PRODUCTION_OWNERS or hist_owner != actor_owner:
            return (
                False,
                "rework_cross_owner_forbidden",
                (
                    f"rework/retry node fallback_history original producer {hist_owner!r} cannot be "
                    f"remediated by {actor_owner!r}; fallback_reason is audit-only"
                ),
                hist_owner,
                True,
            )

    # 3. Verify previous_assignee when required or provided.
    if require_previous_assignee or previous_assignee is not None:
        prev_owner, prev_conflict_code, prev_conflict_msg, _ = _resolve_assignee(previous_assignee)
        if prev_conflict_code is not None or prev_owner is None:
            msg = (
                "rework/retry node cannot proceed because the current assignee is missing or "
                "unrecognized; only explicit Gemini-owned work may be remediated by Gemini"
            )
            if prev_conflict_msg:
                msg = f"{msg} ({prev_conflict_msg})"
            return False, "rework_owner_unconfirmed", msg, prev_owner, False
        if prev_owner not in PRODUCTION_OWNERS or prev_owner != actor_owner:
            return (
                False,
                "rework_cross_owner_forbidden",
                (
                    f"rework/retry node owned by {prev_owner!r} cannot be reassigned to {actor_owner!r}; "
                    "fallback_reason is audit-only and does not authorize cross-owner remediation"
                ),
                prev_owner,
                True,
            )

    # 4. Require a verified original production record.
    ok_rec_src, src_code, src_msg, expected_record = _extract_verified_original_record(
        node, original_record, actor_owner
    )
    if not ok_rec_src or expected_record is None:
        return (
            False,
            src_code,
            src_msg,
            reported_prev,
            src_code == "rework_cross_owner_forbidden",
        )

    # 5. Require verified rework/production receipt(s) matching the original production record.
    receipts_to_verify: list[dict[str, Any]] = []
    if receipt is not None:
        if not isinstance(receipt, dict) or not receipt:
            return False, "rework_owner_unconfirmed", "production receipt must be a non-empty dict", reported_prev, False
        receipts_to_verify.append(receipt)
    if isinstance(node, dict):
        if "result" in node and node["result"] is not None:
            if not isinstance(node["result"], dict) or not node["result"]:
                return False, "rework_owner_unconfirmed", "node result receipt must be a non-empty dict", reported_prev, False
            receipts_to_verify.append(node["result"])
        if "production_receipt" in node and node["production_receipt"] is not None:
            if not isinstance(node["production_receipt"], dict) or not node["production_receipt"]:
                return False, "rework_owner_unconfirmed", "node production_receipt must be a non-empty dict", reported_prev, False
            receipts_to_verify.append(node["production_receipt"])

    if not receipts_to_verify:
        return (
            False,
            "rework_owner_unconfirmed",
            (
                "rework/retry node cannot proceed because production evidence/receipt is missing; "
                "only explicit Gemini-owned work with matching production receipt may be remediated"
            ),
            reported_prev,
            False,
        )

    for rec in receipts_to_verify:
        ok_rec, rec_code, rec_msg, rec_owner = _verify_rework_receipt(rec, actor_owner, expected_record)
        if not ok_rec:
            return (
                False,
                rec_code,
                rec_msg,
                rec_owner or reported_prev,
                rec_code == "rework_cross_owner_forbidden",
            )

    return True, "ok", "ok", reported_prev or actor_owner, False


def can_remediate_role(
    producer: Any,
    actor: Any,
    fallback_reason: str | None = None,
) -> bool:
    """Pure role-level comparison: True iff both producer and actor resolve to Gemini.

    Does NOT authorize remediation on its own; use `can_remediate` with a
    verified original production record and matching receipt for remediation.
    """
    del fallback_reason  # Audit-only parameter; never authorizes remediation.
    actor_owner, actor_conflict, _, _ = _resolve_assignee(actor)
    producer_owner, producer_conflict, _, _ = _resolve_assignee(producer)
    if actor_conflict is not None or producer_conflict is not None:
        return False
    if actor_owner not in PRODUCTION_OWNERS:
        return False
    if producer_owner is None or producer_owner not in PRODUCTION_OWNERS:
        return False
    return actor_owner == producer_owner


def can_remediate(
    producer: Any,
    actor: Any,
    fallback_reason: str | None = None,
    *,
    node: dict[str, Any] | None = None,
    receipt: dict[str, Any] | None = None,
    original_record: dict[str, Any] | None = None,
) -> bool:
    """Return True iff `actor` may remediate a finding on work produced by `producer`.

    Requires a verified original production record and matching verified receipt
    (unique node, request/produce ID, production attempt, artifact, and hash).
    Unknown/missing producers, missing evidence, unverified states, mismatched
    bindings, and fallback reasons never grant remediation permission.
    """
    del fallback_reason  # Audit-only parameter; never authorizes remediation.
    ok, _, _, _, _ = _verify_remediation_authorization(
        actor=actor,
        producer=producer,
        node=node,
        original_record=original_record,
        receipt=receipt,
        require_producer=True,
        require_previous_assignee=False,
    )
    return ok


def validate_transition(
    node: dict[str, Any] | None,
    previous_assignee: Any,
    next_assignee: Any,
    fallback_reason: str | None = None,
    *,
    original_record: dict[str, Any] | None = None,
    receipt: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate node assignment/reassignment against role & rework ownership rules."""
    kind = str((node or {}).get("kind") or "").strip().lower()
    status = str((node or {}).get("status") or "").strip().lower()
    try:
        attempt = int((node or {}).get("attempt") or 1)
    except (TypeError, ValueError):
        attempt = 1

    prev_owner, prev_conflict_code, prev_conflict_msg, _ = _resolve_assignee(previous_assignee)
    next_owner, next_conflict_code, next_conflict_msg, next_lane_l = _resolve_assignee(next_assignee)

    reason_ok, clean_reason, reason_msg = validate_fallback_reason(fallback_reason)
    if not reason_ok:
        return {
            "ok": False,
            "allowed": False,
            "code": "invalid_fallback_reason",
            "message": reason_msg,
            "reassigned": False,
            "previous_owner": prev_owner,
            "next_owner": next_owner,
            "fallback_reason": clean_reason,
        }

    if kind == "review":
        if next_conflict_code is not None or next_owner != "gpt":
            msg = "review node must be assigned to independent GPT/codex supervisor"
            if next_conflict_msg:
                msg = f"{msg} ({next_conflict_msg})"
            return {
                "ok": False,
                "allowed": False,
                "code": "review_requires_gpt",
                "message": msg,
                "reassigned": bool(prev_owner and next_owner and prev_owner != next_owner),
                "previous_owner": prev_owner,
                "next_owner": next_owner,
                "fallback_reason": clean_reason,
            }
        return {
            "ok": True,
            "allowed": True,
            "code": "ok",
            "message": "ok",
            "reassigned": bool(prev_owner and next_owner and prev_owner != next_owner),
            "previous_owner": prev_owner,
            "next_owner": next_owner,
            "fallback_reason": clean_reason,
        }

    if kind in WORK_NODE_KINDS:
        if next_owner == "gpt":
            return {
                "ok": False,
                "allowed": False,
                "code": "gpt_production_forbidden",
                "message": "GPT/codex cannot be assigned to work or integrate nodes under any fallback reason",
                "reassigned": bool(prev_owner and prev_owner != "gpt"),
                "previous_owner": prev_owner,
                "next_owner": next_owner,
                "fallback_reason": clean_reason,
            }

        if next_owner == "deepseek":
            return {
                "ok": False,
                "allowed": False,
                "code": "deepseek_production_forbidden",
                "message": (
                    "DeepSeek/dsh is the pure execution supervisor and cannot be assigned to "
                    "work, integrate, or remediation nodes under any fallback reason"
                ),
                "reassigned": bool(prev_owner and prev_owner != "deepseek"),
                "previous_owner": prev_owner,
                "next_owner": next_owner,
                "fallback_reason": clean_reason,
            }

        if next_conflict_code is not None:
            if next_lane_l in {"dsh", "deepseek"}:
                code = "deepseek_production_forbidden"
            elif next_lane_l in {"codex", "gpt", "openai"}:
                code = "gpt_production_forbidden"
            else:
                code = next_conflict_code
            return {
                "ok": False,
                "allowed": False,
                "code": code,
                "message": next_conflict_msg,
                "reassigned": bool(prev_owner is not None),
                "previous_owner": prev_owner,
                "next_owner": next_owner,
                "fallback_reason": clean_reason,
            }

        if next_owner not in PRODUCTION_OWNERS:
            return {
                "ok": False,
                "allowed": False,
                "code": "invalid_production_owner",
                "message": f"work/integrate node requires a valid production owner (gemini), got {next_owner!r}",
                "reassigned": bool(prev_owner and next_owner != prev_owner),
                "previous_owner": prev_owner,
                "next_owner": next_owner,
                "fallback_reason": clean_reason,
            }

        owner_changed = bool(prev_owner is not None and prev_owner != next_owner)
        is_rework = status == "rework" or attempt > 1
        if is_rework:
            ok_rework, rw_code, rw_msg, rw_prev, rw_reassigned = _verify_remediation_authorization(
                actor=next_assignee,
                previous_assignee=previous_assignee,
                node=node,
                original_record=original_record,
                receipt=receipt,
                require_previous_assignee=True,
            )
            if not ok_rework:
                return {
                    "ok": False,
                    "allowed": False,
                    "code": rw_code,
                    "message": rw_msg,
                    "reassigned": rw_reassigned,
                    "previous_owner": rw_prev,
                    "next_owner": next_owner,
                    "fallback_reason": clean_reason,
                }

        return {
            "ok": True,
            "allowed": True,
            "code": "ok",
            "message": "ok",
            "reassigned": owner_changed,
            "previous_owner": prev_owner,
            "next_owner": next_owner,
            "fallback_reason": clean_reason,
        }

    if next_conflict_code is not None:
        return {
            "ok": False,
            "allowed": False,
            "code": next_conflict_code,
            "message": next_conflict_msg,
            "reassigned": bool(prev_owner is not None),
            "previous_owner": prev_owner,
            "next_owner": next_owner,
            "fallback_reason": clean_reason,
        }

    return {
        "ok": True,
        "allowed": True,
        "code": "ok",
        "message": "ok",
        "reassigned": bool(prev_owner and next_owner and prev_owner != next_owner),
        "previous_owner": prev_owner,
        "next_owner": next_owner,
        "fallback_reason": clean_reason,
    }


def _run_self_tests() -> None:
    import unittest

    class RolePolicySelfTests(unittest.TestCase):
        def test_lane_precedence_and_conflict_rejection(self) -> None:
            # Explicit protected lane with conflicting provider/model must fail closed.
            conflicts = [
                {"lane": "gemini", "provider": "deepseek", "model": "deepseek-v4.1-flash"},
                {"lane": "gemini", "provider": "", "model": "gpt-6.2-sol"},
                {"lane": "gemini", "provider": "openai", "model": "codex:gpt-6.2-sol"},
                {"lane": "dsh", "provider": "google", "model": "gemini-4-hydrogen-medium"},
                {"lane": "codex", "provider": "google", "model": "gemini-4-hydrogen-medium"},
                {"provider": "google", "model": "deepseek-v4.1-flash"},
                "dsh:gemini-4-hydrogen-medium",
                "gemini:deepseek-v4.1-flash",
            ]
            work_node = {"id": "w1", "kind": "work", "status": "pending", "attempt": 1}
            review_node = {"id": "r1", "kind": "review", "status": "pending", "attempt": 1}
            for item in conflicts:
                self.assertIsNone(normalize_owner(item), f"expected None for conflict {item!r}")
                self.assertFalse(validate_transition(work_node, None, item)["ok"])
                self.assertFalse(validate_transition(review_node, None, item)["ok"])
                self.assertFalse(can_remediate("gemini", item))

        def test_unprotected_http_lane_cannot_spoof_protected_roles(self) -> None:
            http_gpt = {"lane": "http", "provider": "openai", "model": "gpt-6.2-sol"}
            http_gemini = {"lane": "http", "provider": "google", "model": "gemini-4-hydrogen-medium"}
            http_dsh = {"lane": "http", "provider": "deepseek", "model": "deepseek-v4.1-flash"}
            self.assertIsNone(normalize_owner(http_gpt))
            self.assertIsNone(normalize_owner(http_gemini))
            self.assertIsNone(normalize_owner(http_dsh))

            review_res = validate_transition({"id": "r1", "kind": "review", "status": "pending"}, None, http_gpt)
            self.assertFalse(review_res["ok"])
            self.assertEqual(review_res["code"], "review_requires_gpt")

            work_res = validate_transition({"id": "w1", "kind": "work", "status": "pending"}, None, http_gemini)
            self.assertFalse(work_res["ok"])
            self.assertEqual(work_res["code"], "unprotected_lane_spoof")

        def test_deepseek_and_gpt_variants_always_denied_for_production(self) -> None:
            denied_assignees = [
                "deepseek",
                "DeepSeek",
                "DSH",
                "dsh:auto",
                "deepseek-flash",
                "DeepSeek V4.1 Flash",
                {"lane": "dsh", "provider": "", "model": "V4.1 Flash"},
                {"lane": "dsh", "provider": "deepseek", "model": "deepseek-v4.1-flash"},
                "gpt",
                "GPT",
                "codex",
                "Codex",
                "OpenAI",
                "codex:gpt-6.2-sol",
                "GPT 6.2 Sol",
                {"lane": "codex", "provider": "openai", "model": "gpt-6.3-astra"},
            ]
            for kind in WORK_NODE_KINDS:
                node = {"id": "n1", "kind": kind, "status": "pending", "attempt": 1}
                for assignee in denied_assignees:
                    for reason in (None, *FALLBACK_REASONS):
                        res = validate_transition(node, None, assignee, fallback_reason=reason)
                        self.assertFalse(res["ok"], f"expected deny for {kind} {assignee!r} reason={reason!r}")

        def test_compat_aliases_and_valid_lanes(self) -> None:
            self.assertEqual(normalize_owner("gemini"), "gemini")
            self.assertEqual(normalize_owner("gemini:auto"), "gemini")
            self.assertEqual(normalize_owner("gemini-4-hydrogen-medium"), "gemini")
            self.assertEqual(normalize_owner({"lane": "gemini", "provider": "google", "model": "gemini-4-hydrogen-medium"}), "gemini")
            self.assertEqual(normalize_owner("codex:gpt-6.2-sol"), "gpt")
            self.assertEqual(normalize_owner("gpt-6.2-sol"), "gpt")
            self.assertEqual(normalize_owner("dsh:V4.1 Flash"), "deepseek")
            self.assertEqual(normalize_owner("deepseek-v4.1-flash"), "deepseek")

        def test_remediation_requires_explicit_gemini_producer_and_ignores_fallback(self) -> None:
            # Pure role-level comparison is separated into can_remediate_role.
            self.assertTrue(can_remediate_role("gemini", "gemini"))
            self.assertTrue(can_remediate_role("gemini:auto", {"lane": "gemini", "model": "gemini-4-hydrogen-medium"}))
            self.assertTrue(can_remediate_role("gemini", "gemini", "unavailable"))

            # Full remediation authorization (can_remediate) must never pass on owner-only or receipt-only calls.
            self.assertFalse(can_remediate("gemini", "gemini"))
            self.assertFalse(can_remediate("gemini:auto", {"lane": "gemini", "model": "gemini-4-hydrogen-medium"}))
            self.assertFalse(can_remediate("gemini", "gemini", "unavailable"))

            verified_record = {
                "node_id": "w1",
                "request_id": "R20261228-WP1a-006",
                "production_attempt": 1,
                "artifact": "scripts/role_policy.py",
                "artifact_sha256": "a" * 64,
                "producer": "gemini",
                "verified": True,
            }
            valid_receipt = {
                "node_id": "w1",
                "request_id": "R20261228-WP1a-006",
                "attempt": 1,
                "artifact": "scripts/role_policy.py",
                "artifact_sha256": "a" * 64,
                "child_model": "gemini-4-hydrogen-medium",
                "verified": "child",
            }
            # Receipt without original production record/node must be denied.
            self.assertFalse(can_remediate("gemini", "gemini", receipt=valid_receipt))
            # Both verified original_record and matching receipt -> allowed.
            self.assertTrue(can_remediate("gemini", "gemini", original_record=verified_record, receipt=valid_receipt))
            self.assertTrue(can_remediate("gemini", "gemini", "unavailable", original_record=verified_record, receipt=valid_receipt))

            for unknown_producer in (None, "", "unknown", {"lane": "http", "model": "gemini-4-hydrogen-medium"}):
                for reason in (None, *FALLBACK_REASONS):
                    self.assertFalse(can_remediate_role(unknown_producer, "gemini", reason))
                    self.assertFalse(can_remediate(unknown_producer, "gemini", reason, original_record=verified_record, receipt=valid_receipt))

            for non_gemini_producer in ("deepseek", "dsh:auto", "gpt", "codex:gpt-6.2-sol"):
                for reason in (None, *FALLBACK_REASONS):
                    self.assertFalse(can_remediate_role(non_gemini_producer, "gemini", reason))
                    self.assertFalse(can_remediate(non_gemini_producer, "gemini", reason, original_record=verified_record, receipt=valid_receipt))

            for bad_actor in ("deepseek", "dsh", "gpt", "codex:gpt-6.2-sol", "unknown", None):
                for reason in (None, *FALLBACK_REASONS):
                    self.assertFalse(can_remediate_role("gemini", bad_actor, reason))
                    self.assertFalse(can_remediate("gemini", bad_actor, reason, original_record=verified_record, receipt=valid_receipt))

        def test_rework_transition_blocks_unknown_or_cross_owner_even_with_fallback(self) -> None:
            gemini = {"lane": "gemini", "provider": "google", "model": "gemini-4-hydrogen-medium"}
            deepseek = {"lane": "dsh", "provider": "deepseek", "model": "deepseek-v4.1-flash"}
            gpt = {"lane": "codex", "provider": "openai", "model": "gpt-6.2-sol"}
            verified_record = {
                "node_id": "w1",
                "request_id": "R20261228-WP1a-001",
                "production_attempt": 1,
                "artifact": "scripts/role_policy.py",
                "artifact_sha256": "a" * 64,
                "original_producer": gemini,
                "verified": True,
            }
            valid_receipt = {
                "node_id": "w1",
                "request_id": "R20261228-WP1a-001",
                "attempt": 1,
                "artifact": "scripts/role_policy.py",
                "artifact_sha256": "a" * 64,
                "child_model": "gemini-4-hydrogen-medium",
                "verified": "child",
            }
            rework_node = {
                "id": "w1",
                "kind": "work",
                "status": "rework",
                "attempt": 2,
                "original_producer": gemini,
                "original_production_record": verified_record,
                "result": valid_receipt,
            }

            self.assertTrue(validate_transition(rework_node, gemini, gemini)["ok"])
            self.assertTrue(can_remediate(gemini, gemini, node=rework_node))

            for prev in (None, "", "unknown", {"lane": "http", "model": "gemini"}):
                for reason in (None, *FALLBACK_REASONS):
                    res = validate_transition(rework_node, prev, gemini, fallback_reason=reason)
                    self.assertFalse(res["ok"])
                    self.assertEqual(res["code"], "rework_owner_unconfirmed")

            for prev in (deepseek, gpt):
                for reason in (None, *FALLBACK_REASONS):
                    res = validate_transition(rework_node, prev, gemini, fallback_reason=reason)
                    self.assertFalse(res["ok"])
                    self.assertEqual(res["code"], "rework_cross_owner_forbidden")
                    self.assertEqual(res["fallback_reason"], reason)

            bad_reason = validate_transition(rework_node, gemini, gemini, fallback_reason="user_override")
            self.assertFalse(bad_reason["ok"])
            self.assertEqual(bad_reason["code"], "invalid_fallback_reason")

        def test_prohibition_predicates_preserve_denial_on_identity_conflicts(self) -> None:
            gpt_conflicts = [
                {"lane": "codex", "provider": "google", "model": "gemini-4-hydrogen-medium"},
                {"lane": "codex", "provider": "deepseek", "model": "deepseek-v4.1-flash"},
                {"lane": "gpt", "provider": "google", "model": "gemini-4-hydrogen-medium"},
                {"lane": "openai", "provider": "google", "model": "gemini-4-hydrogen-medium"},
                "codex:gemini-4-hydrogen-medium",
                {"lane": "gemini", "provider": "openai", "model": "gpt-6.2-sol"},
                {"lane": "http", "provider": "openai", "model": "gpt-6.2-sol"},
            ]
            for item in gpt_conflicts:
                self.assertIsNone(normalize_owner(item))
                self.assertTrue(is_gpt_assignee(item), f"expected is_gpt_assignee True for {item!r}")

            dsh_conflicts = [
                {"lane": "dsh", "provider": "google", "model": "gemini-4-hydrogen-medium"},
                "dsh:gemini-4-hydrogen-medium",
                {"lane": "gemini", "provider": "deepseek", "model": "deepseek-v4.1-flash"},
                {"lane": "http", "provider": "deepseek", "model": "deepseek-v4.1-flash"},
            ]
            for item in dsh_conflicts:
                self.assertIsNone(normalize_owner(item))
                self.assertTrue(is_deepseek_assignee(item), f"expected is_deepseek_assignee True for {item!r}")

        def test_rework_checks_original_producer_and_history_not_just_previous_assignee(self) -> None:
            gemini = {"lane": "gemini", "provider": "google", "model": "gemini-4-hydrogen-medium"}
            deepseek = {"lane": "dsh", "provider": "deepseek", "model": "deepseek-v4.1-flash"}
            gpt = {"lane": "codex", "provider": "openai", "model": "gpt-6.2-sol"}

            # Reassigned node: current assignee is gemini, but original_producer is deepseek or gpt.
            for orig in (deepseek, gpt):
                node = {
                    "id": "w1",
                    "kind": "work",
                    "status": "rework",
                    "attempt": 2,
                    "original_producer": orig,
                }
                for reason in (None, *FALLBACK_REASONS):
                    res = validate_transition(node, gemini, gemini, fallback_reason=reason)
                    self.assertFalse(res["ok"])
                    self.assertEqual(res["code"], "rework_cross_owner_forbidden")
                    self.assertEqual(res["fallback_reason"], reason)

            # Missing/unconfirmed original_producer must block even if current assignee is gemini.
            for bad_orig in (None, "", {}, "unknown", {"lane": "http", "model": "gemini"}):
                node = {
                    "id": "w1",
                    "kind": "work",
                    "status": "rework",
                    "attempt": 2,
                    "original_producer": bad_orig,
                }
                for reason in (None, *FALLBACK_REASONS):
                    res = validate_transition(node, gemini, gemini, fallback_reason=reason)
                    self.assertFalse(res["ok"])
                    self.assertEqual(res["code"], "rework_owner_unconfirmed")
                    self.assertEqual(res["fallback_reason"], reason)

            verified_record = {
                "node_id": "w1",
                "request_id": "R20261228-WP1a-001",
                "production_attempt": 1,
                "artifact": "scripts/role_policy.py",
                "artifact_sha256": "b" * 64,
                "original_producer": gemini,
                "verified": True,
            }
            valid_receipt = {
                "node_id": "w1",
                "request_id": "R20261228-WP1a-001",
                "attempt": 1,
                "artifact": "scripts/role_policy.py",
                "artifact_sha256": "b" * 64,
                "child_model": "gemini-4-hydrogen-medium",
                "verified": "child",
            }
            # Explicit Gemini original_producer matching current assignee, verified original record & bound receipt is allowed.
            ok_node = {
                "id": "w1",
                "kind": "work",
                "status": "rework",
                "attempt": 2,
                "original_producer": gemini,
                "original_production_record": verified_record,
                "result": valid_receipt,
            }
            self.assertTrue(validate_transition(ok_node, gemini, gemini)["ok"])
            self.assertTrue(can_remediate(gemini, gemini, node=ok_node))

            # Missing original_producer key, missing/unrecognized receipt, or incomplete original record/receipt bindings must block.
            missing_evidence_nodes = [
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "result": valid_receipt},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "original_producer": gemini},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "original_producer": gemini, "result": None},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "original_producer": gemini, "result": {}},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "original_producer": gemini, "result": valid_receipt},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "original_producer": gemini, "original_production_record": None, "result": valid_receipt},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "original_producer": gemini, "original_production_record": {}, "result": valid_receipt},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "original_producer": gemini, "original_production_record": {k: v for k, v in verified_record.items() if k != "verified"}, "result": valid_receipt},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "original_producer": gemini, "original_production_record": {**verified_record, "verified": "pending"}, "result": valid_receipt},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "original_producer": gemini, "original_production_record": verified_record, "result": {"child_model": "gemini-4-hydrogen-medium"}},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "original_producer": gemini, "original_production_record": verified_record, "result": {"child_model": ""}},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "original_producer": gemini, "original_production_record": verified_record, "result": {"child_model": "unknown-model-v1"}},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "original_producer": gemini, "original_production_record": verified_record, "result": {"child_model": "gemini:deepseek-v4.1-flash"}},
            ]
            for missing_node in missing_evidence_nodes:
                for reason in (None, *FALLBACK_REASONS):
                    res = validate_transition(missing_node, gemini, gemini, fallback_reason=reason)
                    self.assertFalse(res["ok"], f"expected block for {missing_node!r}")
                    self.assertEqual(res["code"], "rework_owner_unconfirmed")
                    self.assertEqual(res["fallback_reason"], reason)
                    self.assertFalse(can_remediate(gemini, gemini, reason, node=missing_node))

            # Fallback history from non-Gemini producer blocks even without original_producer key.
            hist_node = {
                "id": "w1",
                "kind": "work",
                "status": "rework",
                "attempt": 2,
                "original_producer": gemini,
                "result": valid_receipt,
                "fallback_history": [{"from_assignee": deepseek, "from_owner": "deepseek"}],
            }
            res = validate_transition(hist_node, gemini, gemini, fallback_reason="unavailable")
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "rework_cross_owner_forbidden")
            self.assertEqual(res["fallback_reason"], "unavailable")

            # Result child_model from non-Gemini blocks even if original_producer is gemini.
            bad_res_node = {
                "id": "w1",
                "kind": "work",
                "status": "rework",
                "attempt": 2,
                "original_producer": gemini,
                "original_production_record": verified_record,
                "result": {**valid_receipt, "child_model": "deepseek-v4.1-flash"},
            }
            res2 = validate_transition(bad_res_node, gemini, gemini)
            self.assertFalse(res2["ok"])
            self.assertEqual(res2["code"], "rework_cross_owner_forbidden")

        def test_rework_receipt_rejects_identity_conflicts_and_binding_mismatches(self) -> None:
            gemini = {"lane": "gemini", "provider": "google", "model": "gemini-4-hydrogen-medium"}
            base_record = {
                "node_id": "w1",
                "request_id": "R20261228-WP1a-006",
                "production_attempt": 1,
                "artifact": "scripts/role_policy.py",
                "artifact_sha256": "c" * 64,
                "original_producer": gemini,
                "verified": True,
            }
            base_receipt = {
                "node_id": "w1",
                "request_id": "R20261228-WP1a-006",
                "attempt": 1,
                "artifact": "scripts/role_policy.py",
                "artifact_sha256": "c" * 64,
                "child_model": "gemini-4-hydrogen-medium",
                "verified": "child",
            }
            base_node = {
                "id": "w1",
                "kind": "work",
                "status": "rework",
                "attempt": 2,
                "original_producer": gemini,
                "original_production_record": base_record,
                "production_receipt": base_receipt,
            }
            self.assertTrue(validate_transition(base_node, gemini, gemini)["ok"])
            self.assertTrue(can_remediate(gemini, gemini, node=base_node))

            bad_receipts = [
                # Conflicting identity fields inside receipt (even though child_model is gemini)
                {**base_receipt, "owner": "deepseek"},
                {**base_receipt, "producer": "gpt"},
                {**base_receipt, "lane": "dsh"},
                {**base_receipt, "provider": "openai"},
                # Wrong node_id or missing node_id
                {k: v for k, v in base_receipt.items() if k != "node_id"},
                {**base_receipt, "node_id": "w2"},
                # Wrong/missing/conflicting request_id / produce_id
                {k: v for k, v in base_receipt.items() if k != "request_id"},
                {**base_receipt, "request_id": "R20261228-OTHER"},
                {**base_receipt, "produce_id": "R20261228-OTHER"},
                # Unique attempt must match original production attempt (1); 2 or 3 or missing/invalid must fail
                {k: v for k, v in base_receipt.items() if k != "attempt"},
                {**base_receipt, "attempt": 0},
                {**base_receipt, "attempt": True},
                {**base_receipt, "attempt": 2},
                {**base_receipt, "attempt": 3},
                {**base_receipt, "production_attempt": 2},
                # Missing/mismatched/invalid artifact or hash
                {k: v for k, v in base_receipt.items() if k != "artifact"},
                {**base_receipt, "artifact": "scripts/other.py"},
                {k: v for k, v in base_receipt.items() if k != "artifact_sha256"},
                {**base_receipt, "artifact_sha256": "d" * 64},
                {**base_receipt, "artifact_sha256": "not-hex"},
                # Missing, False, or non-verified status
                {k: v for k, v in base_receipt.items() if k != "verified"},
                {**base_receipt, "verified": False},
                {**base_receipt, "verified": None},
                {**base_receipt, "verified": 0},
                {**base_receipt, "verified": "pending"},
                {**base_receipt, "verified": "unverified"},
            ]
            for bad_rec in bad_receipts:
                node = {**base_node, "production_receipt": bad_rec}
                for reason in (None, *FALLBACK_REASONS):
                    res = validate_transition(node, gemini, gemini, fallback_reason=reason)
                    self.assertFalse(res["ok"], f"expected block for receipt={bad_rec!r}")
                    self.assertEqual(res["code"], "rework_owner_unconfirmed")
                    self.assertEqual(res["fallback_reason"], reason)
                    self.assertFalse(can_remediate(gemini, gemini, reason, node=node))

            bad_records = [
                # Missing or non-verified status on original production record
                {k: v for k, v in base_record.items() if k != "verified"},
                {**base_record, "verified": False},
                {**base_record, "verified": "pending"},
                # Missing required bindings on original production record
                {k: v for k, v in base_record.items() if k != "node_id"},
                {k: v for k, v in base_record.items() if k != "request_id"},
                {k: v for k, v in base_record.items() if k != "production_attempt"},
                {k: v for k, v in base_record.items() if k != "artifact"},
                {k: v for k, v in base_record.items() if k != "artifact_sha256"},
                # Conflicting attempt on original production record
                {**base_record, "attempt": 2},
            ]
            for bad_orig in bad_records:
                node = {**base_node, "original_production_record": bad_orig}
                res = validate_transition(node, gemini, gemini)
                self.assertFalse(res["ok"], f"expected block for original_record={bad_orig!r}")
                self.assertEqual(res["code"], "rework_owner_unconfirmed")
                self.assertFalse(can_remediate(gemini, gemini, node=node))

        def test_conflicting_original_record_sources_and_node_attempts_rejected(self) -> None:
            gemini = {"lane": "gemini", "provider": "google", "model": "gemini-4-hydrogen-medium"}
            base_record = {
                "node_id": "w1",
                "request_id": "R20261228-WP1a-007",
                "production_attempt": 1,
                "artifact": "scripts/role_policy.py",
                "artifact_sha256": "e" * 64,
                "original_producer": gemini,
                "verified": True,
            }
            base_receipt = {
                "node_id": "w1",
                "request_id": "R20261228-WP1a-007",
                "attempt": 1,
                "artifact": "scripts/role_policy.py",
                "artifact_sha256": "e" * 64,
                "child_model": "gemini-4-hydrogen-medium",
                "verified": "child",
            }
            base_node = {
                "id": "w1",
                "kind": "work",
                "status": "rework",
                "attempt": 2,
                "production_attempt": 1,
                "original_producer": gemini,
                "original_production_record": base_record,
                "production_receipt": base_receipt,
            }

            # Identical explicit original_record + node.original_production_record + node.production_record -> allowed
            consistent_node = {**base_node, "production_record": dict(base_record)}
            self.assertTrue(validate_transition(consistent_node, gemini, gemini, original_record=dict(base_record))["ok"])
            self.assertTrue(can_remediate(gemini, gemini, node=consistent_node, original_record=dict(base_record)))

            # Explicit original_record conflicting with node.original_production_record -> rejected
            conflicting_records = [
                {**base_record, "node_id": "w2"},
                {**base_record, "request_id": "R20261228-OTHER"},
                {**base_record, "production_attempt": 2},
                {**base_record, "artifact": "scripts/other.py"},
                {**base_record, "artifact_sha256": "f" * 64},
                {**base_record, "verified": False},
            ]
            for conflict_rec in conflicting_records:
                res = validate_transition(base_node, gemini, gemini, original_record=conflict_rec)
                self.assertFalse(res["ok"], f"expected conflict rejection for explicit original_record={conflict_rec!r}")
                self.assertEqual(res["code"], "rework_owner_unconfirmed")
                self.assertFalse(can_remediate(gemini, gemini, node=base_node, original_record=conflict_rec))

                # Conflicting node.production_record vs node.original_production_record -> rejected
                dual_node = {**base_node, "production_record": conflict_rec}
                res_dual = validate_transition(dual_node, gemini, gemini)
                self.assertFalse(res_dual["ok"], f"expected conflict rejection for production_record={conflict_rec!r}")
                self.assertEqual(res_dual["code"], "rework_owner_unconfirmed")
                self.assertFalse(can_remediate(gemini, gemini, node=dual_node))

            # Conflicting node.production_attempt / original_attempt vs original_production_record -> rejected
            for bad_att_node in (
                {**base_node, "production_attempt": 2},
                {**base_node, "original_attempt": 2},
                {**base_node, "production_attempt": 1, "original_attempt": 2},
                {**base_node, "production_attempt": "1"},
            ):
                res_att = validate_transition(bad_att_node, gemini, gemini)
                self.assertFalse(res_att["ok"], f"expected rejection for node={bad_att_node!r}")
                self.assertEqual(res_att["code"], "rework_owner_unconfirmed")
                self.assertFalse(can_remediate(gemini, gemini, node=bad_att_node))

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(RolePolicySelfTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)


if __name__ == "__main__":
    _run_self_tests()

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


def _verify_rework_receipt(
    receipt: Any,
    expected_owner: str,
    node: dict[str, Any] | None = None,
) -> tuple[bool, str, str, str | None]:
    """Verify a production receipt's producer identity and node/request/attempt/artifact bindings."""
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

    verified_flag = receipt.get("verified")
    if verified_flag is False or (
        isinstance(verified_flag, str) and verified_flag.strip().lower() in {"", "false", "0", "no", "failed", "invalid", "unverified"}
    ):
        return (
            False,
            "rework_owner_unconfirmed",
            "rework/retry node production receipt is not verified",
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
    if isinstance(node, dict):
        node_id = node.get("id")
        if not isinstance(node_id, str) or not node_id.strip():
            return False, "rework_owner_unconfirmed", "rework node is missing a valid id", res_owner
        if receipt_node_id != node_id.strip():
            return (
                False,
                "rework_owner_unconfirmed",
                f"production receipt node_id {receipt_node_id!r} does not match current node {node_id!r}",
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
    if isinstance(node, dict):
        ok_n_reqs, n_reqs = _extract_nonempty_str_set(node, (*req_keys, "original_request_id"))
        if not ok_n_reqs or len(n_reqs) > 1:
            return (
                False,
                "rework_owner_unconfirmed",
                "rework node has invalid or conflicting production request_id fields",
                res_owner,
            )
        if n_reqs and receipt_req_id not in n_reqs:
            return (
                False,
                "rework_owner_unconfirmed",
                f"production receipt request_id {receipt_req_id!r} does not match node request {sorted(n_reqs)[0]!r}",
                res_owner,
            )

    # 3. Attempt binding
    receipt_attempt = _parse_positive_int(receipt.get("attempt"))
    if receipt_attempt is None:
        return (
            False,
            "rework_owner_unconfirmed",
            "production receipt must bind a positive integer attempt",
            res_owner,
        )
    if isinstance(node, dict):
        node_attempt = _parse_positive_int(node.get("attempt"))
        if node_attempt is None:
            return False, "rework_owner_unconfirmed", "rework node has invalid attempt", res_owner
        allowed_attempts = {1} if node_attempt == 1 else {node_attempt, node_attempt - 1}
        if receipt_attempt not in allowed_attempts:
            return (
                False,
                "rework_owner_unconfirmed",
                f"production receipt attempt {receipt_attempt} is not valid for node attempt {node_attempt}",
                res_owner,
            )

    # 4. Artifact and hash binding
    ok_r_arts, r_arts = _extract_nonempty_str_set(receipt, ("artifact",))
    if not ok_r_arts or len(r_arts) != 1:
        return (
            False,
            "rework_owner_unconfirmed",
            "production receipt must bind a non-empty artifact",
            res_owner,
        )
    receipt_artifact = next(iter(r_arts))

    sha_keys = ("artifact_sha256", "artifact_hash", "sha256", "hash")
    ok_r_shas, r_shas_raw = _extract_nonempty_str_set(receipt, sha_keys)
    if not ok_r_shas:
        return False, "rework_owner_unconfirmed", "production receipt has invalid artifact hash field", res_owner
    r_shas = {h.lower() for h in r_shas_raw}
    if len(r_shas) > 1:
        return (
            False,
            "rework_owner_unconfirmed",
            "production receipt has conflicting artifact hash fields",
            res_owner,
        )
    for sha_val in r_shas:
        if not re.fullmatch(r"[0-9a-f]{7,128}", sha_val):
            return False, "rework_owner_unconfirmed", "production receipt artifact hash must be valid hex", res_owner

    ok_r_commits, r_commits_raw = _extract_nonempty_str_set(receipt, ("commit",))
    if not ok_r_commits:
        return False, "rework_owner_unconfirmed", "production receipt has invalid commit field", res_owner
    r_commits = {c.lower() for c in r_commits_raw}
    if not r_shas and not r_commits:
        return (
            False,
            "rework_owner_unconfirmed",
            "production receipt must bind an artifact hash (artifact_sha256/artifact_hash/commit)",
            res_owner,
        )

    if isinstance(node, dict):
        ok_n_arts, n_arts = _extract_nonempty_str_set(node, ("artifact",))
        if not ok_n_arts or len(n_arts) > 1:
            return False, "rework_owner_unconfirmed", "rework node has invalid artifact field", res_owner
        if n_arts and receipt_artifact not in n_arts:
            return (
                False,
                "rework_owner_unconfirmed",
                f"production receipt artifact {receipt_artifact!r} does not match node artifact {sorted(n_arts)[0]!r}",
                res_owner,
            )
        ok_n_shas, n_shas_raw = _extract_nonempty_str_set(node, sha_keys)
        if not ok_n_shas or len({h.lower() for h in n_shas_raw}) > 1:
            return False, "rework_owner_unconfirmed", "rework node has invalid artifact hash field", res_owner
        n_shas = {h.lower() for h in n_shas_raw}
        if n_shas and (not r_shas or r_shas != n_shas):
            return (
                False,
                "rework_owner_unconfirmed",
                "production receipt artifact hash does not match node artifact hash",
                res_owner,
            )

    return True, "ok", "ok", res_owner


def can_remediate(
    producer: Any,
    actor: Any,
    fallback_reason: str | None = None,
    *,
    node: dict[str, Any] | None = None,
    receipt: dict[str, Any] | None = None,
) -> bool:
    """Return True iff `actor` may remediate a finding on work produced by `producer`.

    Only explicit Gemini-owned work with verified node/request/attempt/artifact
    receipt bindings (when node or receipt context is supplied) may be remediated
    by Gemini. Unknown/missing producers, non-Gemini producers, mismatched
    receipts, and fallback reasons never grant remediation permission.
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
    if actor_owner != producer_owner:
        return False

    if node is not None:
        orig_raw = node.get("original_producer") if isinstance(node, dict) else None
        orig_owner, orig_conflict, _, _ = _resolve_assignee(orig_raw)
        if orig_conflict is not None or orig_owner != producer_owner:
            return False
        effective_receipt = receipt
        if effective_receipt is None and isinstance(node, dict):
            if isinstance(node.get("result"), dict) and node["result"]:
                effective_receipt = node["result"]
            elif isinstance(node.get("production_receipt"), dict) and node["production_receipt"]:
                effective_receipt = node["production_receipt"]
        ok, _, _, _ = _verify_rework_receipt(effective_receipt, producer_owner, node=node)
        return ok

    if receipt is not None:
        ok, _, _, _ = _verify_rework_receipt(receipt, producer_owner, node=None)
        return ok

    return True


def validate_transition(
    node: dict[str, Any] | None,
    previous_assignee: Any,
    next_assignee: Any,
    fallback_reason: str | None = None,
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
            def _rework_deny(code: str, message: str, reported_prev: str | None, reassigned_flag: bool) -> dict[str, Any]:
                return {
                    "ok": False,
                    "allowed": False,
                    "code": code,
                    "message": message,
                    "reassigned": reassigned_flag,
                    "previous_owner": reported_prev,
                    "next_owner": next_owner,
                    "fallback_reason": clean_reason,
                }

            # 1. Require a trusted, confirmed original_producer on the node.
            orig_raw = node.get("original_producer") if isinstance(node, dict) else None
            orig_owner, orig_conflict_code, orig_conflict_msg, _ = _resolve_assignee(orig_raw)
            if orig_conflict_code is not None or orig_owner is None:
                msg = (
                    "rework/retry node cannot proceed because original_producer is missing or "
                    "unrecognized; only explicit Gemini-owned work with matching production receipt "
                    "may be remediated by Gemini"
                )
                if orig_conflict_msg:
                    msg = f"{msg} ({orig_conflict_msg})"
                return _rework_deny("rework_owner_unconfirmed", msg, orig_owner, False)
            if orig_owner not in PRODUCTION_OWNERS or orig_owner != next_owner:
                return _rework_deny(
                    "rework_cross_owner_forbidden",
                    (
                        f"rework/retry node original_producer {orig_owner!r} cannot be remediated by "
                        f"{next_owner!r}; fallback_reason is audit-only and does not authorize "
                        "cross-owner remediation"
                    ),
                    orig_owner,
                    True,
                )

            # 2. Check fallback_history earliest producer if present.
            if isinstance(node, dict) and isinstance(node.get("fallback_history"), list) and node["fallback_history"]:
                first_entry = node["fallback_history"][0]
                if not isinstance(first_entry, dict):
                    return _rework_deny(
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
                    return _rework_deny("rework_owner_unconfirmed", msg, hist_owner, False)
                if hist_owner not in PRODUCTION_OWNERS or hist_owner != next_owner:
                    return _rework_deny(
                        "rework_cross_owner_forbidden",
                        (
                            f"rework/retry node fallback_history original producer {hist_owner!r} cannot be "
                            f"remediated by {next_owner!r}; fallback_reason is audit-only"
                        ),
                        hist_owner,
                        True,
                    )

            # 3. Verify previous_assignee (current assignment) is confirmed and consistent.
            if prev_conflict_code is not None or prev_owner is None:
                msg = (
                    "rework/retry node cannot proceed because the current assignee is missing or "
                    "unrecognized; only explicit Gemini-owned work may be remediated by Gemini"
                )
                if prev_conflict_msg:
                    msg = f"{msg} ({prev_conflict_msg})"
                return _rework_deny("rework_owner_unconfirmed", msg, prev_owner, False)
            if prev_owner not in PRODUCTION_OWNERS or prev_owner != next_owner:
                return _rework_deny(
                    "rework_cross_owner_forbidden",
                    (
                        f"rework/retry node owned by {prev_owner!r} cannot be reassigned to {next_owner!r}; "
                        "fallback_reason is audit-only and does not authorize cross-owner remediation"
                    ),
                    prev_owner,
                    True,
                )

            # 4. Require a verified production evidence/receipt bound to node, request, attempt, and artifact.
            receipts_to_verify: list[dict[str, Any]] = []
            if isinstance(node, dict):
                if isinstance(node.get("result"), dict) and node["result"]:
                    receipts_to_verify.append(node["result"])
                if isinstance(node.get("production_receipt"), dict) and node["production_receipt"]:
                    receipts_to_verify.append(node["production_receipt"])
            if not receipts_to_verify:
                ok_rec, rec_code, rec_msg, rec_owner = _verify_rework_receipt(None, next_owner, node=node)
                return _rework_deny(rec_code, rec_msg, rec_owner or orig_owner, False)

            for rec in receipts_to_verify:
                ok_rec, rec_code, rec_msg, rec_owner = _verify_rework_receipt(rec, next_owner, node=node)
                if not ok_rec:
                    return _rework_deny(
                        rec_code,
                        rec_msg,
                        rec_owner or orig_owner,
                        rec_code == "rework_cross_owner_forbidden",
                    )

            if len(receipts_to_verify) == 2:
                r1, r2 = receipts_to_verify
                for k in ("node_id", "request_id", "produce_id", "produce_request_id", "attempt", "artifact", "artifact_sha256", "artifact_hash"):
                    v1, v2 = r1.get(k), r2.get(k)
                    if v1 not in (None, "") and v2 not in (None, "") and v1 != v2:
                        return _rework_deny(
                            "rework_owner_unconfirmed",
                            f"rework/retry node result and production_receipt disagree on {k!r}",
                            orig_owner,
                            False,
                        )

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
            self.assertTrue(can_remediate("gemini", "gemini"))
            self.assertTrue(can_remediate("gemini:auto", {"lane": "gemini", "model": "gemini-4-hydrogen-medium"}))
            self.assertTrue(can_remediate("gemini", "gemini", "unavailable"))

            for unknown_producer in (None, "", "unknown", {"lane": "http", "model": "gemini-4-hydrogen-medium"}):
                for reason in (None, *FALLBACK_REASONS):
                    self.assertFalse(can_remediate(unknown_producer, "gemini", reason))

            for non_gemini_producer in ("deepseek", "dsh:auto", "gpt", "codex:gpt-6.2-sol"):
                for reason in (None, *FALLBACK_REASONS):
                    self.assertFalse(can_remediate(non_gemini_producer, "gemini", reason))

            for bad_actor in ("deepseek", "dsh", "gpt", "codex:gpt-6.2-sol", "unknown", None):
                for reason in (None, *FALLBACK_REASONS):
                    self.assertFalse(can_remediate("gemini", bad_actor, reason))

        def test_rework_transition_blocks_unknown_or_cross_owner_even_with_fallback(self) -> None:
            gemini = {"lane": "gemini", "provider": "google", "model": "gemini-4-hydrogen-medium"}
            deepseek = {"lane": "dsh", "provider": "deepseek", "model": "deepseek-v4.1-flash"}
            gpt = {"lane": "codex", "provider": "openai", "model": "gpt-6.2-sol"}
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

            valid_receipt = {
                "node_id": "w1",
                "request_id": "R20261228-WP1a-001",
                "attempt": 1,
                "artifact": "scripts/role_policy.py",
                "artifact_sha256": "b" * 64,
                "child_model": "gemini-4-hydrogen-medium",
                "verified": "child",
            }
            # Explicit Gemini original_producer matching current assignee & bound receipt is allowed.
            ok_node = {
                "id": "w1",
                "kind": "work",
                "status": "rework",
                "attempt": 2,
                "original_producer": gemini,
                "result": valid_receipt,
            }
            self.assertTrue(validate_transition(ok_node, gemini, gemini)["ok"])
            self.assertTrue(can_remediate(gemini, gemini, node=ok_node))

            # Missing original_producer key, missing/unrecognized receipt, or incomplete receipt bindings must block.
            missing_evidence_nodes = [
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "result": valid_receipt},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "original_producer": gemini},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "original_producer": gemini, "result": None},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "original_producer": gemini, "result": {}},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "original_producer": gemini, "result": {"child_model": "gemini-4-hydrogen-medium"}},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "original_producer": gemini, "result": {"child_model": ""}},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "original_producer": gemini, "result": {"child_model": "unknown-model-v1"}},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "original_producer": gemini, "result": {"child_model": "gemini:deepseek-v4.1-flash"}},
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
                "result": {**valid_receipt, "child_model": "deepseek-v4.1-flash"},
            }
            res2 = validate_transition(bad_res_node, gemini, gemini)
            self.assertFalse(res2["ok"])
            self.assertEqual(res2["code"], "rework_cross_owner_forbidden")

        def test_rework_receipt_rejects_identity_conflicts_and_binding_mismatches(self) -> None:
            gemini = {"lane": "gemini", "provider": "google", "model": "gemini-4-hydrogen-medium"}
            base_receipt = {
                "node_id": "w1",
                "request_id": "R20261228-WP1a-005",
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
                "request_id": "R20261228-WP1a-005",
                "artifact": "scripts/role_policy.py",
                "artifact_sha256": "c" * 64,
                "original_producer": gemini,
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
                # Expired / invalid attempt (node attempt=2 allows 1 or 2; attempt=3 on node rejects 1)
                {k: v for k, v in base_receipt.items() if k != "attempt"},
                {**base_receipt, "attempt": 0},
                {**base_receipt, "attempt": True},
                {**base_receipt, "attempt": 3},
                # Missing/mismatched/invalid artifact or hash
                {k: v for k, v in base_receipt.items() if k != "artifact"},
                {**base_receipt, "artifact": "scripts/other.py"},
                {k: v for k, v in base_receipt.items() if k != "artifact_sha256"},
                {**base_receipt, "artifact_sha256": "d" * 64},
                {**base_receipt, "artifact_sha256": "not-hex"},
                # Unverified receipt
                {**base_receipt, "verified": False},
            ]
            for bad_rec in bad_receipts:
                node = {**base_node, "production_receipt": bad_rec}
                for reason in (None, *FALLBACK_REASONS):
                    res = validate_transition(node, gemini, gemini, fallback_reason=reason)
                    self.assertFalse(res["ok"], f"expected block for receipt={bad_rec!r}")
                    self.assertEqual(res["code"], "rework_owner_unconfirmed")
                    self.assertEqual(res["fallback_reason"], reason)
                    self.assertFalse(can_remediate(gemini, gemini, reason, node=node))

            # Expired attempt (receipt attempt=1 when node attempt=3) must block
            expired_node = {**base_node, "attempt": 3}
            self.assertFalse(validate_transition(expired_node, gemini, gemini)["ok"])
            self.assertFalse(can_remediate(gemini, gemini, node=expired_node))

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(RolePolicySelfTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)


if __name__ == "__main__":
    _run_self_tests()

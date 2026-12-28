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

_GPT_RE = re.compile(r"(?:^|[:/_-])(codex|gpt|openai|astra|sol)(?:$|[:/_-])", re.IGNORECASE)
_GEMINI_RE = re.compile(r"(?:^|[:/_-])(gemini|google|hydrogen|carbon)(?:$|[:/_-])", re.IGNORECASE)
_DEEPSEEK_RE = re.compile(r"(?:^|[:/_-])(dsh|deepseek)(?:$|[:/_-])", re.IGNORECASE)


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


def normalize_owner(assignee: Any) -> str | None:
    """Normalize an assignee dict or string into 'gpt', 'gemini', 'deepseek', or None."""
    lane, provider, model = _extract_fields(assignee)
    lane_l = lane.lower()
    provider_l = provider.lower()
    model_l = model.lower()

    if not (lane_l or provider_l or model_l):
        return None

    if lane_l == "codex":
        return "gpt"
    if lane_l == "gemini":
        return "gemini"

    for token in (provider_l, model_l):
        if token and _GPT_RE.search(token):
            return "gpt"
    for token in (provider_l, model_l):
        if token and _GEMINI_RE.search(token):
            return "gemini"
    for token in (lane_l, provider_l, model_l):
        if token and _DEEPSEEK_RE.search(token):
            return "deepseek"

    if lane_l == "dsh":
        return "deepseek"
    return None


def is_gpt_assignee(assignee: Any) -> bool:
    """Return True if the assignee resolves to GPT/codex/openai."""
    return normalize_owner(assignee) == "gpt"


def is_deepseek_assignee(assignee: Any) -> bool:
    """Return True if the assignee resolves to DeepSeek/dsh."""
    return normalize_owner(assignee) == "deepseek"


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


def can_remediate(producer: Any, actor: Any, fallback_reason: str | None = None) -> bool:
    """Return True iff `actor` may remediate a finding on work produced by `producer`."""
    actor_owner = normalize_owner(actor)
    producer_owner = normalize_owner(producer)
    if actor_owner in ("gpt", "deepseek"):
        return False
    if actor_owner not in PRODUCTION_OWNERS:
        return False
    if producer_owner is None:
        return True
    if actor_owner == producer_owner:
        return True
    ok, valid_reason, _ = validate_fallback_reason(fallback_reason)
    return bool(ok and valid_reason in FALLBACK_REASONS)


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

    prev_owner = normalize_owner(previous_assignee)
    next_owner = normalize_owner(next_assignee)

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
        if next_owner != "gpt":
            return {
                "ok": False,
                "allowed": False,
                "code": "review_requires_gpt",
                "message": "review node must be assigned to independent GPT/codex supervisor",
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
        if is_rework and owner_changed and clean_reason is None:
            return {
                "ok": False,
                "allowed": False,
                "code": "rework_reason_required",
                "message": (
                    "rework/retry node cannot be reassigned to a different owner without "
                    f"a valid --fallback-reason ({', '.join(FALLBACK_REASONS)})"
                ),
                "reassigned": True,
                "previous_owner": prev_owner,
                "next_owner": next_owner,
                "fallback_reason": None,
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

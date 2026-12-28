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


def can_remediate(producer: Any, actor: Any, fallback_reason: str | None = None) -> bool:
    """Return True iff `actor` may remediate a finding on work produced by `producer`.

    Only explicit Gemini-owned work may be remediated by Gemini.
    Unknown/missing producers, non-Gemini producers, and fallback reasons
    never grant remediation permission.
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

            # 4. Require a verified production evidence/receipt matching original_producer and next_owner.
            receipt = None
            if isinstance(node, dict):
                if isinstance(node.get("result"), dict):
                    receipt = node["result"]
                elif isinstance(node.get("production_receipt"), dict):
                    receipt = node["production_receipt"]
            if not receipt:
                return _rework_deny(
                    "rework_owner_unconfirmed",
                    (
                        "rework/retry node cannot proceed because production evidence/receipt is missing; "
                        "only explicit Gemini-owned work with matching production receipt may be remediated"
                    ),
                    orig_owner,
                    False,
                )
            receipt_identity = (
                receipt.get("child_model")
                or receipt.get("producer")
                or receipt.get("assignee")
                or receipt.get("owner")
            )
            res_owner, res_conflict_code, res_conflict_msg, _ = _resolve_assignee(receipt_identity)
            if res_conflict_code is not None or res_owner is None:
                msg = "rework/retry node production receipt producer is missing or unrecognized"
                if res_conflict_msg:
                    msg = f"{msg} ({res_conflict_msg})"
                return _rework_deny("rework_owner_unconfirmed", msg, res_owner, False)
            if res_owner not in PRODUCTION_OWNERS or res_owner != next_owner or res_owner != orig_owner:
                return _rework_deny(
                    "rework_cross_owner_forbidden",
                    (
                        f"rework/retry node production receipt produced by {res_owner!r} cannot be remediated by "
                        f"{next_owner!r}"
                    ),
                    res_owner,
                    True,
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
            rework_node = {
                "id": "w1",
                "kind": "work",
                "status": "rework",
                "attempt": 2,
                "original_producer": gemini,
                "result": {"child_model": "gemini-4-hydrogen-medium"},
            }

            self.assertTrue(validate_transition(rework_node, gemini, gemini)["ok"])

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

            # Explicit Gemini original_producer matching current assignee & result is allowed.
            ok_node = {
                "id": "w1",
                "kind": "work",
                "status": "rework",
                "attempt": 2,
                "original_producer": gemini,
                "result": {"child_model": "gemini-4-hydrogen-medium"},
            }
            self.assertTrue(validate_transition(ok_node, gemini, gemini)["ok"])

            # Missing original_producer key OR missing/unrecognized production receipt must block.
            missing_evidence_nodes = [
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "result": {"child_model": "gemini-4-hydrogen-medium"}},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "original_producer": gemini},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "original_producer": gemini, "result": None},
                {"id": "w1", "kind": "work", "status": "rework", "attempt": 2, "original_producer": gemini, "result": {}},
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

            # Fallback history from non-Gemini producer blocks even without original_producer key.
            hist_node = {
                "id": "w1",
                "kind": "work",
                "status": "rework",
                "attempt": 2,
                "original_producer": gemini,
                "result": {"child_model": "gemini-4-hydrogen-medium"},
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
                "result": {"child_model": "deepseek-v4.1-flash"},
            }
            res2 = validate_transition(bad_res_node, gemini, gemini)
            self.assertFalse(res2["ok"])
            self.assertEqual(res2["code"], "rework_cross_owner_forbidden")

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(RolePolicySelfTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)


if __name__ == "__main__":
    _run_self_tests()

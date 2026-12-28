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


def _resolve_assignee(assignee: Any) -> tuple[str | None, str | None, str, str]:
    """Resolve assignee into (owner, conflict_code, conflict_message, lane_lower).

    Explicit protected lanes take precedence and must not be overridden by
    conflicting provider/model names. Explicit non-protected lanes (e.g. 'http')
    cannot be promoted to a protected role via provider/model labels.
    """
    lane, provider, model = _extract_fields(assignee)
    lane_l = lane.lower()
    provider_l = provider.lower()
    model_l = model.lower()

    if not (lane_l or provider_l or model_l):
        return None, None, "", ""

    provider_owners = _detect_token_owners(provider_l)
    model_owners = _detect_token_owners(model_l)
    field_owners = provider_owners | model_owners

    if len(provider_owners) > 1 or len(model_owners) > 1 or len(field_owners) > 1:
        return (
            None,
            "assignee_identity_conflict",
            f"conflicting provider/model identities {sorted(field_owners)} in assignee",
            lane_l,
        )

    if lane_l:
        lane_owner = _PROTECTED_LANE_OWNERS.get(lane_l)
        if lane_owner is None:
            if field_owners:
                return (
                    None,
                    "unprotected_lane_spoof",
                    f"non-protected lane {lane!r} cannot claim protected role {sorted(field_owners)}",
                    lane_l,
                )
            return None, None, "", lane_l

        if field_owners and field_owners != {lane_owner}:
            return (
                None,
                "assignee_identity_conflict",
                f"explicit lane {lane!r} ({lane_owner}) conflicts with provider/model identity {sorted(field_owners)}",
                lane_l,
            )
        return lane_owner, None, "", lane_l

    if len(field_owners) == 1:
        return next(iter(field_owners)), None, "", ""
    return None, None, "", ""


def normalize_owner(assignee: Any) -> str | None:
    """Normalize an assignee dict or string into 'gpt', 'gemini', 'deepseek', or None."""
    owner, _, _, _ = _resolve_assignee(assignee)
    return owner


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
            if prev_conflict_code is not None or prev_owner is None:
                msg = (
                    "rework/retry node cannot proceed because the original producer is missing or "
                    "unrecognized; only explicit Gemini-owned work may be remediated by Gemini"
                )
                if prev_conflict_msg:
                    msg = f"{msg} ({prev_conflict_msg})"
                return {
                    "ok": False,
                    "allowed": False,
                    "code": "rework_owner_unconfirmed",
                    "message": msg,
                    "reassigned": False,
                    "previous_owner": prev_owner,
                    "next_owner": next_owner,
                    "fallback_reason": clean_reason,
                }
            if prev_owner not in PRODUCTION_OWNERS or prev_owner != next_owner:
                return {
                    "ok": False,
                    "allowed": False,
                    "code": "rework_cross_owner_forbidden",
                    "message": (
                        f"rework/retry node owned by {prev_owner!r} cannot be reassigned to {next_owner!r}; "
                        "fallback_reason is audit-only and does not authorize cross-owner remediation"
                    ),
                    "reassigned": True,
                    "previous_owner": prev_owner,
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
            rework_node = {"id": "w1", "kind": "work", "status": "rework", "attempt": 2}
            gemini = {"lane": "gemini", "provider": "google", "model": "gemini-4-hydrogen-medium"}
            deepseek = {"lane": "dsh", "provider": "deepseek", "model": "deepseek-v4.1-flash"}
            gpt = {"lane": "codex", "provider": "openai", "model": "gpt-6.2-sol"}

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

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(RolePolicySelfTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)


if __name__ == "__main__":
    _run_self_tests()

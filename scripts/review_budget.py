#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Review budget, production accounting, and the delivery gate.

One event log (`_work/gates/events.jsonl`) records every deviation, raise, minute notice,
adoption and tier waiver. Review attempts are counted from call records plus an atomic
pending marker written before launch, so a crashed process is still counted and two
concurrent reviews cannot both pass on the same prior count.

Usage:
    python scripts/review_budget.py check --milestone M1 --json
    python scripts/review_budget.py raise --to 3 --reason "third round needed for X"
    python scripts/review_budget.py raise --to 3 --milestone M1 --reason ...
    python scripts/review_budget.py note-minutes --milestone M1 --reason "over by 12 min"
    python scripts/review_budget.py adopt --request-id R... --decision adopted --reason ...
    python scripts/review_budget.py waive --tier S --approved-by user \
        --approval-ref "..." --reason "..."
    python scripts/review_budget.py report [--json]
    python scripts/review_budget.py deliver [--tier S|A|B|C|R|U] [--json]

Exit codes:
    0  ok
    2  bad input / missing facts / gate refused before launch
    3  third review round needs --why-unclosed
    4  review budget overrun needs --budget-change or a raise
    5  delivery gate blocked
"""
import argparse
import hashlib
import json
import os
import re
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import facts_pack  # noqa: E402
import gate_common as common  # noqa: E402

REVIEW = common.REVIEW_ROLES
TIER_ORDER = {"S": 5, "A": 4, "B": 3, "C": 2, "R": 1, "U": 0}


def _facts_path(project):
    return os.path.join(project, "_work", "facts_pack.md")


def _facts(project):
    path = _facts_path(project)
    code, message, info = facts_pack.check(path)
    return code, message, info


def _authority_guard(project, op, **kwargs):
    """Consult the governance guard when the module exists and a mandate is enabled.

    Returns (0, {}) when governance is disabled (no mandate); the caller keeps its v2.3
    behavior exactly. This never imports a network or provider module.
    """
    try:
        import authority  # noqa: PLC0415
    except ImportError:
        markers = common.governance_markers(project)
        if markers.get("enabled") or markers.get("any_file"):
            return 3, {"message": "authority (3): governance is enabled but authority.py "
                                  "is unavailable"}
        return 0, {}
    code, info = authority.guard(project, op, **kwargs)
    if code == 0:
        return 0, info
    return code, {"message": f"authority ({code}): {info.get('reason') or info.get('message')}"}


def _prior(project, milestone, request_id=None):
    iter_ctx = _current_iteration_context(project)
    attempts = []
    for attempt in common.all_attempts(project):
        if attempt.get("role") not in REVIEW:
            continue
        if attempt.get("milestone") != milestone:
            continue
        if request_id and attempt.get("request_id") == request_id:
            continue
        in_scope, _reason = _is_current_iteration_attempt(attempt, project, iter_ctx)
        if not in_scope:
            continue
        attempts.append(attempt)
    return attempts


def _events(project, kind=None, milestone=None):
    events = common.read_events(project)
    if kind:
        events = [event for event in events if event.get("kind") == kind]
    if milestone:
        events = [event for event in events if event.get("milestone") == milestone]
    return events


def _evaluate(project, milestone, request_id=None, why_unclosed=None, budget_change=None,
              facts=None):
    """Return (code, info). Does not write anything."""
    if not milestone:
        return 2, {"message": "--milestone is mandatory for a review call"}
    code, message, info = facts or _facts(project)
    if code != 0:
        return 2, {"message": f"facts pack is not usable: {message}"}
    prior = _prior(project, milestone, request_id)
    count = len(prior)
    minutes = round(sum(float(item.get("duration_s") or 0) for item in prior) / 60.0, 1)
    budget_calls = info["budgets"].get("review_calls", 2)
    budget_minutes = info["budgets"].get("review_minutes", 30)
    data = {
        "milestone": milestone,
        "request_id": request_id,
        "prior_attempts": count,
        "prior_minutes": minutes,
        "review_calls": budget_calls,
        "review_minutes": budget_minutes,
        "why_unclosed": why_unclosed,
        "budget_change": budget_change,
        "attempts": [item["request_id"] for item in prior],
    }
    if budget_change:
        gcode, ginfo = _authority_guard(project, "budget-change", subject=milestone)
        if gcode != 0:
            return gcode, dict(data, message=ginfo.get("message"))
    if count >= 2 and not why_unclosed:
        return 3, dict(data, message=(f"{count} review rounds already ran for {milestone}; "
                                      f"pass --why-unclosed \"why rounds 1-2 did not close\" "
                                      f"before round {count + 1}"))
    if count >= budget_calls and not budget_change:
        return 4, dict(data, message=(f"{count} review calls >= budget {budget_calls} for "
                                      f"{milestone}; pass --budget-change \"reason\" (one-off) "
                                      f"or run `review_budget.py raise --to N --reason ...` "
                                      f"(changes the facts pack)"))
    return 0, data


def _pending_path(project, request_id):
    return os.path.join(project, common.PENDING, f"{request_id}.json")


def finalize(project, request_id):
    path = _pending_path(project, request_id)
    try:
        os.remove(path)
        return True
    except OSError:
        return False


def preflight(project, milestone, role, request_id, why_unclosed=None, budget_change=None):
    """Check the gates, then reserve this attempt atomically. Returns (code, info)."""
    if role not in REVIEW:
        return 2, {"message": f"role {role!r} is not a review role"}
    if not request_id:
        return 2, {"message": "a review reservation needs --request-id"}
    sys.path.insert(0, HERE)
    try:
        import model_config as cfg_mod  # noqa: PLC0415
        lock = cfg_mod.project_lock(project)
    except Exception:  # noqa: BLE001
        lock = None
    context = lock if lock else _null_context()
    with context:
        existing = common.find_attempt(project, request_id)
        if existing:
            return 2, {"message": (f"request id {request_id} was already used "
                                   f"({existing.get('status')}); a retry needs a new "
                                   f"request id and a new envelope")}
        code, data = _evaluate(project, milestone, request_id, why_unclosed, budget_change)
        if code != 0:
            return code, data
        os.makedirs(os.path.join(project, common.PENDING), exist_ok=True)
        common.write_json(_pending_path(project, request_id), {
            "request_id": request_id,
            "status": "pending",
            "role": role,
            "milestone": milestone,
            "protocol_version": 2,
            "started_at": common.now_iso(),
            "cwd": project,
            "why_unclosed": why_unclosed,
            "budget_change": budget_change,
        })
        if why_unclosed:
            common.append_event(project, "why", milestone=milestone, request_id=request_id,
                                reason=why_unclosed)
        if budget_change:
            common.append_event(project, "override", milestone=milestone,
                                request_id=request_id, reason=budget_change,
                                before=data["prior_attempts"],
                                after=data["review_calls"])
        data["reserved"] = True
        return 0, data


class _null_context:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def check_gate(project, milestone, request_id=None, why_unclosed=None, budget_change=None):
    return _evaluate(project, milestone, request_id, why_unclosed, budget_change)


def raise_budget(project, to, reason, milestone=None):
    gcode, ginfo = _authority_guard(project, "budget-change", subject=milestone or "facts")
    if gcode != 0:
        return gcode, ginfo
    code, message, info = _facts(project)
    if code != 0:
        return 2, {"message": f"facts pack is not usable: {message}"}
    if to <= 0:
        return 2, {"message": "--to must be positive"}
    before = info["budgets"].get("review_calls", 2)
    try:
        new_info = facts_pack.set_budget(_facts_path(project), "review_calls", to,
                                         f"review_calls {before}->{to}: {reason}")
    except (OSError, ValueError) as exc:
        return 2, {"message": str(exc)}
    common.append_event(project, "raise", milestone=milestone or "*", reason=reason,
                        before=before, after=to)
    return 0, {"before": before, "after": to, "facts_version": new_info.get("version"),
               "message": f"review_calls {before}->{to}; facts pack re-frozen"}


def note_minutes(project, milestone, reason, minutes=None):
    if not milestone or not reason.strip():
        return 2, {"message": "note-minutes needs --milestone and --reason"}
    if minutes is None:
        minutes = round(sum(float(item.get("duration_s") or 0) for item in
                            _prior(project, milestone)) / 60.0, 1)
    common.append_event(project, "minutes", milestone=milestone, reason=reason,
                        after=minutes)
    return 0, {"milestone": milestone, "minutes": minutes, "message": "minutes notice logged"}


def adopt(project, request_id, decision, reason):
    if decision not in ("adopted", "rejected", "pending"):
        return 2, {"message": "decision must be adopted / rejected / pending"}
    if not reason.strip():
        return 2, {"message": "adopt needs --reason"}
    attempt = common.find_attempt(project, request_id)
    if not attempt:
        return 2, {"message": f"no call record for {request_id}"}
    authority = attempt.get("authority") or {}
    if authority.get("scope_violation"):
        return 4, {"message": "the call wrote outside its declared work package: "
                               + ", ".join(authority["scope_violation"][:8])}
    common.append_event(project, "adopt", request_id=request_id, reason=reason,
                        after=decision)
    return 0, {"request_id": request_id, "decision": decision,
               "message": f"recorded {decision}"}


def waive(project, tier, approved_by, approval_ref, reason):
    if tier not in TIER_ORDER or tier == "U":
        return 2, {"message": "--tier must be S/A/B/C/R"}
    if approved_by != "user":
        return 2, {"message": "an S/A deviation must be approved by the user"}
    reference = os.path.abspath(approval_ref)
    if not os.path.isfile(reference):
        return 2, {"message": f"--approval-ref must be an existing stored approval file: "
                              f"{reference}"}
    if not reason.strip():
        return 2, {"message": "waive needs --reason"}
    gcode, ginfo = _authority_guard(project, "permission", subject="delivery-waiver",
                                    approval_ref=reference)
    if gcode != 0:
        return gcode, ginfo
    digest = common.sha256_file(reference)
    common.append_event(project, "deviation", reason=reason, after=tier,
                        approved_by=approved_by, approval_ref=reference,
                        approval_sha256=digest)
    return 0, {"tier": tier, "approved_by": approved_by, "approval_ref": reference,
               "approval_sha256": digest, "message": "deviation recorded"}


def _adoption(project, request_id):
    events = [event for event in _events(project, "adopt")
              if event.get("request_id") == request_id]
    if not events:
        return None
    latest = events[-1]
    return latest.get("decision") or latest.get("after")


def _plan_rows(project):
    """Return parsed rows from the reviewed plan table, or None."""
    path = os.path.join(project, common.PLAN_DIR, "plan.md")
    if not os.path.isfile(path):
        return None
    rows = common.parse_table(path)
    return rows or None


def _plan_work_packages(project):
    """Map work-package id -> declared output path from the reviewed plan table."""
    rows = _plan_rows(project)
    if not rows:
        return None
    packages = {}
    for row in rows:
        package_id = (row.get("id") or "").strip()
        output = (row.get("output") or "").strip().strip("`")
        if package_id and output and "dod" in row:
            packages[package_id] = output
    return packages or None


def _output_matches(artifact, output, project):
    artifact_path = common.norm_path(artifact)
    declared = output.strip().strip("`")
    # A produce call during an iteration writes into the candidate worktree while the reviewed
    # plan lives in the stable root. Compare the logical (candidate-relative) path in that case.
    try:
        iteration = common.iteration_summary(project) or {}
        candidate = (iteration.get("target") or {}).get("root")
    except Exception:  # noqa: BLE001
        candidate = None
    if candidate:
        cand = common.norm_path(candidate)
        art = common.norm_path(artifact)
        if art == cand or art.startswith(cand + os.sep):
            rel = os.path.relpath(os.path.abspath(artifact), os.path.abspath(candidate))
            rel_norm = common.norm_path(rel)
            if rel_norm == common.norm_path(declared):
                return True
            if declared.endswith(("/", "\\")) or os.path.isdir(os.path.join(candidate, declared)):
                return rel_norm.startswith(common.norm_path(declared) + os.sep)
    declared_path = declared if os.path.isabs(declared) \
        else os.path.join(project, declared)
    declared_path = os.path.abspath(declared_path)
    if artifact_path == common.norm_path(declared_path):
        return True
    if declared.endswith(("/", "\\")) or os.path.isdir(declared_path):
        prefix = common.norm_path(declared_path) + os.sep
        return artifact_path.startswith(prefix)
    return False


def _path_in_root(path, root):
    if not path or not root:
        return False
    norm_p = common.norm_path(path)
    norm_r = common.norm_path(root)
    return norm_p == norm_r or norm_p.startswith(norm_r + os.sep)


def _current_iteration_context(project):
    """Return (iteration_id, target_root, started_at, stable_root) when active."""
    summary = common.iteration_summary(project)
    if not summary:
        return None, None, None, None
    manifest = common.iteration_manifest(project)
    if not manifest:
        record = common.candidate_record(project)
        if isinstance(record, dict) and record.get("stable_root"):
            manifest = common.iteration_manifest(record["stable_root"])
    started_at = None
    if isinstance(manifest, dict):
        started_at = manifest.get("started_at") or manifest.get("created_at")
    target_root = (summary.get("target") or {}).get("root")
    stable_root = (summary.get("orchestrator") or {}).get("root")
    return summary.get("id"), target_root, started_at, stable_root


def _is_current_iteration_attempt(attempt, project, iter_ctx):
    """Return (in_scope, reason) for whether an attempt belongs to the current iteration."""
    iteration_id, target_root, iter_started_at, stable_root = iter_ctx
    if not iteration_id and not target_root:
        return True, None
    raw = attempt.get("raw") or {}
    iter_obj = raw.get("iteration") if isinstance(raw.get("iteration"), dict) else {}
    attempt_iter_id = (attempt.get("iteration_id") or raw.get("iteration_id")
                       or iter_obj.get("id"))
    if iteration_id and attempt_iter_id and str(attempt_iter_id) != str(iteration_id):
        return False, f"iteration_id {attempt_iter_id!r} != {iteration_id!r}"
    if target_root:
        iter_target = (iter_obj.get("target") or {}).get("root") if isinstance(iter_obj.get("target"), dict) else None
        if iter_target and common.norm_path(iter_target) != common.norm_path(target_root):
            return False, f"iteration target {iter_target!r} != {target_root!r}"
        if attempt.get("role") == "produce":
            art = attempt.get("produce_artifact") or attempt.get("artifact")
            if art and os.path.isabs(str(art)) and not _path_in_root(art, target_root):
                return False, f"produce_artifact outside target root {target_root}"
        elif attempt.get("role") in REVIEW:
            art = attempt.get("artifact")
            if art and os.path.isabs(str(art)):
                if (not _path_in_root(art, target_root)
                        and not _path_in_root(art, project)
                        and not (stable_root and _path_in_root(art, stable_root))):
                    return False, f"review artifact outside current iteration roots ({art})"
        for key_val in (attempt.get("workspace"), raw.get("cwd"), raw.get("project")):
            if isinstance(key_val, str) and os.path.isabs(key_val):
                if (not _path_in_root(key_val, target_root)
                        and not _path_in_root(key_val, project)
                        and not (stable_root and _path_in_root(key_val, stable_root))):
                    return False, f"workspace outside current iteration roots ({key_val})"
    if iter_started_at and not attempt_iter_id:
        ts = attempt.get("started_at") or attempt.get("finished_at")
        if ts and str(ts) < str(iter_started_at):
            return False, f"timestamp {ts} predates iteration {iter_started_at}"
    return True, None


def _resolve_iter_path(path, project, iter_ctx):
    if not path:
        return None
    if os.path.isabs(path):
        return path
    _iter_id, target_root, _started, stable_root = iter_ctx
    for root in (target_root, project, stable_root):
        if root:
            candidate = os.path.join(root, path)
            if os.path.isfile(candidate):
                return candidate
    return os.path.join(target_root or project, path)


def _is_current_iteration_event(event, iter_ctx):
    iteration_id, _target_root, iter_started_at, _stable_root = iter_ctx
    ev_iter = event.get("iteration_id")
    if iteration_id and ev_iter and str(ev_iter) != str(iteration_id):
        return False
    if iter_started_at and not ev_iter:
        ts = event.get("at")
        if ts and str(ts) < str(iter_started_at):
            return False
    return True


def _latest_adoption_event(events, request_id):
    if not request_id:
        return None
    rows = [event for event in events if event.get("kind") == "adopt"
            and event.get("request_id") == request_id]
    return rows[-1] if rows else None


def _adoption_decision(event):
    if not event:
        return None
    return event.get("decision") or event.get("after")


def _wp0_handoff_spec(project, events, packages, plan_rows, current_attempts, iter_ctx):
    """Detect stage switch past WP0 and return frozen WP0 spec dict, or None."""
    iteration_id, target_root, _iter_started_at, stable_root = iter_ctx
    handoff_data = None
    for root in (project, target_root, stable_root):
        if not root:
            continue
        candidate = os.path.join(root, common.PLAN_DIR, "wp0_handoff.json")
        if os.path.isfile(candidate):
            loaded = common.read_json(candidate)
            handoff_data = loaded if isinstance(loaded, dict) else {"_invalid": True}
            break

    freeze_kinds = {"wp0-freeze", "wp0_freeze", "wp0-handoff", "wp0_handoff",
                    "stage-switch", "stage_switch"}
    freeze_events = []
    for event in events:
        if event.get("kind") in freeze_kinds or event.get("frozen_wp0_request_id"):
            ev_iter = event.get("iteration_id")
            if iteration_id and ev_iter and str(ev_iter) != str(iteration_id):
                continue
            freeze_events.append(event)
    latest_freeze = freeze_events[-1] if freeze_events else None

    has_wp0_in_plan = bool(packages and "WP0" in packages)
    plan_deps_wp0 = any(
        "WP0" in re.split(r"[\s,;]+", str(row.get("deps") or "").strip())
        for row in (plan_rows or [])
    )
    has_wp0_produce = any(
        item.get("role") == "produce" and item.get("status") == "ok"
        and (item.get("work_package") or "").strip() == "WP0"
        for item in current_attempts
    )
    stage_switched = bool(
        handoff_data is not None
        or latest_freeze is not None
        or (not has_wp0_in_plan and (plan_deps_wp0 or has_wp0_produce))
    )
    if not stage_switched:
        return None

    spec = {"problems": []}
    if isinstance(handoff_data, dict) and handoff_data.get("_invalid"):
        spec["problems"].append("wp0_handoff.json is invalid JSON")
        handoff_data = {}
    hd = handoff_data or {}
    fe = latest_freeze or {}

    hd_req = (hd.get("frozen_wp0_request_id") or hd.get("request_id")
              or hd.get("produce_request_id") or "").strip()
    fe_req = (fe.get("frozen_wp0_request_id") or fe.get("request_id")
              or fe.get("produce_request_id") or "").strip()
    if hd_req and fe_req and hd_req != fe_req:
        spec["problems"].append(
            f"wp0_handoff.json ({hd_req}) disagrees with freeze event ({fe_req})"
        )
    frozen_id = hd_req or fe_req

    hd_hash = (hd.get("produce_artifact_hash") or hd.get("artifact_sha256") or "").strip()
    fe_hash = (fe.get("produce_artifact_hash") or fe.get("artifact_sha256") or "").strip()
    if hd_hash and fe_hash and hd_hash != fe_hash:
        spec["problems"].append("wp0_handoff.json and freeze event disagree on artifact hash")

    spec_iter = hd.get("iteration_id") or fe.get("iteration_id")
    if iteration_id and spec_iter and str(spec_iter) != str(iteration_id):
        spec["problems"].append(
            f"frozen WP0 iteration_id {spec_iter!r} != current {iteration_id!r}"
        )

    if not frozen_id:
        spec["problems"].append("stage switched past WP0 without frozen_wp0_request_id")

    spec.update({
        "frozen_wp0_request_id": frozen_id,
        "produce_artifact": hd.get("produce_artifact") or hd.get("artifact")
        or fe.get("produce_artifact") or fe.get("artifact"),
        "produce_artifact_hash": hd_hash or fe_hash or None,
        "review_request_id": (hd.get("review_request_id") or fe.get("review_request_id") or "").strip() or None,
        "design_path": hd.get("design_path") or fe.get("design_path"),
        "design_sha256": hd.get("design_sha256") or fe.get("design_sha256"),
        "plan_path": hd.get("plan_path") or fe.get("plan_path"),
        "plan_sha256": hd.get("plan_sha256") or fe.get("plan_sha256"),
    })
    return spec


def _select_current_produce(produce_items, events, frozen_wp0_id=None):
    """Select unique current produce attempt per WP; preserve superseded items for audit."""
    explicitly_superseded = {}
    for event in events:
        if event.get("kind") in ("supersede", "superseded", "intent_superseded"):
            old_id = event.get("request_id") or event.get("supersedes_request_id")
            new_id = event.get("superseded_by") or event.get("current_request_id")
            if old_id and new_id and old_id != new_id:
                explicitly_superseded[old_id] = new_id
    for item in produce_items:
        raw = item.get("raw") or {}
        req_id = item.get("request_id")
        sup_by = item.get("superseded_by") or raw.get("superseded_by")
        if req_id and sup_by and sup_by != req_id:
            explicitly_superseded[req_id] = sup_by
        supersedes = item.get("supersedes_request_id") or raw.get("supersedes_request_id") or raw.get("supersedes")
        if req_id and supersedes:
            old_ids = supersedes if isinstance(supersedes, list) else [supersedes]
            for old_id in old_ids:
                if old_id and old_id != req_id:
                    explicitly_superseded[old_id] = req_id

    adopt_index = {}
    for idx, event in enumerate(events):
        if event.get("kind") == "adopt" and event.get("request_id"):
            adopt_index[event["request_id"]] = (idx, _adoption_decision(event))

    by_wp = {}
    no_wp = []
    for item in produce_items:
        wp = (item.get("work_package") or "").strip()
        if not wp:
            no_wp.append(item)
        else:
            by_wp.setdefault(wp, []).append(item)

    selected = list(no_wp)
    superseded_audit = []
    unreplaced_superseded = []
    for wp, items in by_wp.items():
        items_sorted = sorted(
            items,
            key=lambda it: (str(it.get("finished_at") or it.get("started_at") or ""),
                            str(it.get("request_id") or "")),
        )
        if wp == "WP0" and frozen_wp0_id is not None:
            for item in items_sorted:
                if item.get("request_id") != frozen_wp0_id:
                    superseded_audit.append({
                        "request_id": item.get("request_id"),
                        "work_package": wp,
                        "superseded_by": frozen_wp0_id,
                    })
            continue
        candidates = [it for it in items_sorted
                      if it.get("request_id") not in explicitly_superseded]
        if not candidates:
            for item in items_sorted:
                req_id = item.get("request_id")
                superseded_audit.append({
                    "request_id": req_id,
                    "work_package": wp,
                    "superseded_by": explicitly_superseded.get(req_id),
                })
                unreplaced_superseded.append((wp, req_id, explicitly_superseded.get(req_id)))
            continue
        if len(candidates) == 1 and len(items_sorted) == 1:
            selected.append(candidates[0])
            continue
        latest = candidates[-1]
        latest_adopt = adopt_index.get(latest.get("request_id"), (-1, None))
        adopted = [it for it in candidates
                   if adopt_index.get(it.get("request_id"), (-1, None))[1] == "adopted"]
        if latest_adopt[1] == "adopted":
            winner = latest
        elif adopted:
            best_adopted = max(adopted, key=lambda it: adopt_index.get(it.get("request_id"), (-1, None))[0])
            best_idx = adopt_index[best_adopted.get("request_id")][0]
            winner = best_adopted if best_idx > latest_adopt[0] and latest_adopt[0] >= 0 else latest
        else:
            winner = latest
        selected.append(winner)
        for item in items_sorted:
            if item.get("request_id") != winner.get("request_id"):
                superseded_audit.append({
                    "request_id": item.get("request_id"),
                    "work_package": wp,
                    "superseded_by": explicitly_superseded.get(item.get("request_id")) or winner.get("request_id"),
                })
    return selected, superseded_audit, unreplaced_superseded


def _tier(project, explicit=None, attempts=None):
    source = attempts if attempts is not None else common.all_attempts(project)
    observed = [item.get("routing_tier") for item in source
                if item.get("routing_tier") in TIER_ORDER]
    highest = max(observed, key=lambda tier: TIER_ORDER[tier]) if observed else None
    if explicit:
        if explicit not in TIER_ORDER:
            return None, f"unknown tier {explicit!r}"
        if highest and TIER_ORDER[highest] > TIER_ORDER[explicit]:
            return None, (f"--tier {explicit} is lower than a recorded tier {highest}; "
                          f"fail closed")
        return explicit, None
    if not highest:
        return None, ("no routing tier is recorded; pass --tier S|A|B|C|R|U explicitly "
                      "(U means no GPT budget evidence)")
    return highest, None


def deliver(project, tier=None):
    all_attempts = common.all_attempts(project)
    iter_ctx = _current_iteration_context(project)
    current_attempts = []
    excluded_old_iteration = []
    for item in all_attempts:
        in_scope, reason = _is_current_iteration_attempt(item, project, iter_ctx)
        if in_scope:
            current_attempts.append(item)
        else:
            excluded_old_iteration.append({"request_id": item.get("request_id"), "reason": reason})

    resolved, error = _tier(project, tier, attempts=current_attempts)
    if error:
        return 5, {"message": error}
    events = common.read_events(project)
    problems = []
    notes = []

    if excluded_old_iteration:
        notes.append(f"excluded {len(excluded_old_iteration)} old-iteration call record(s) "
                     f"from current delivery evidence (audit preserved)")

    def _adoption_event(request_id):
        latest = _latest_adoption_event(events, request_id)
        return latest if _adoption_decision(latest) == "adopted" else None

    def _review_ok(item, required_review_id=None):
        """S/A independent-supervisor chain bound to this exact produce unit."""
        pid = item.get("request_id")
        if not pid:
            return None
        related = []
        for attempt in current_attempts:
            raw = attempt.get("raw") or {}
            if attempt.get("role") != "review" or attempt.get("status") != "ok":
                continue
            if required_review_id and attempt.get("request_id") != required_review_id:
                continue
            if not attempt.get("request_id"):
                continue
            prod_req = attempt.get("produce_request_id") or raw.get("produce_request_id")
            if prod_req != pid:
                continue
            if (attempt.get("work_package") or None) != (item.get("work_package") or None):
                continue
            if not attempt.get("schema_valid"):
                continue
            art = attempt.get("artifact")
            if not art or not item.get("produce_artifact"):
                continue
            if os.path.normcase(os.path.realpath(art)) != os.path.normcase(os.path.realpath(item["produce_artifact"])):
                continue
            if not attempt.get("artifact_sha256") or attempt.get("artifact_sha256") != item.get("produce_artifact_hash"):
                continue
            if attempt.get("envelope_sha256") and not os.path.isfile(str(attempt.get("envelope_path") or "")):
                continue
            if attempt.get("lane") not in (None, "", "codex"):
                continue
            if not (attempt.get("codex") if "codex" in attempt else raw.get("codex")):
                continue
            if common.family_of(attempt.get("model"), project).get("family") != "openai":
                continue
            if common.family_of(item.get("model"), project).get("family") == "openai":
                continue
            adoption = _adoption_event(attempt.get("request_id"))
            if not adoption:
                continue
            try:
                if str(item.get("finished_at") or "") > str(attempt.get("started_at") or ""):
                    continue
                if str(attempt.get("finished_at") or "") > str(adoption.get("at") or ""):
                    continue
            except Exception:  # noqa: BLE001
                continue
            binding_path = attempt.get("runner_binding_path") or raw.get("runner_binding_path")
            recorded = attempt.get("runner_binding_sha256") or raw.get("runner_binding_sha256")
            if binding_path and os.path.isfile(binding_path) and recorded:
                try:
                    payload = json.load(open(binding_path, encoding="utf-8"))
                    body = {k: v for k, v in payload.items() if k != "binding_sha256"}
                    digest = hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True,
                                                       separators=(",", ":")).encode("utf-8")).hexdigest()
                    if digest != payload.get("binding_sha256") or digest != recorded:
                        continue
                except (OSError, ValueError):
                    continue
            else:
                continue
            related.append(attempt)
        return related[0] if related else None

    plan_rows = _plan_rows(project)
    packages = _plan_work_packages(project)
    wp0_spec = _wp0_handoff_spec(project, events, packages, plan_rows, current_attempts, iter_ctx)
    frozen_wp0_id = None
    frozen_wp0_ok = False
    if wp0_spec is not None:
        frozen_wp0_id = wp0_spec.get("frozen_wp0_request_id") or ""
        wp0_problems = list(wp0_spec.get("problems") or [])
        if wp0_spec.get("design_sha256"):
            design_path = _resolve_iter_path(
                wp0_spec.get("design_path") or os.path.join("docs", "hotpatch-v342-design.md"),
                project, iter_ctx,
            )
            if not design_path or not os.path.isfile(design_path) or common.sha256_file(design_path) != wp0_spec["design_sha256"]:
                wp0_problems.append("frozen WP0 design_sha256 does not match design document on disk")
        if wp0_spec.get("plan_sha256"):
            plan_path = _resolve_iter_path(
                wp0_spec.get("plan_path") or os.path.join(common.PLAN_DIR, "plan.md"),
                project, iter_ctx,
            )
            if not plan_path or not os.path.isfile(plan_path) or common.sha256_file(plan_path) != wp0_spec["plan_sha256"]:
                wp0_problems.append("frozen WP0 plan_sha256 does not match plan.md on disk")
        problems.extend(wp0_problems)
        if frozen_wp0_id:
            wp0_item = next(
                (it for it in current_attempts
                 if it.get("request_id") == frozen_wp0_id
                 and it.get("role") == "produce"
                 and it.get("status") == "ok"),
                None,
            )
            if not wp0_item:
                problems.append(f"frozen WP0 request {frozen_wp0_id} missing or not ok in current iteration")
            elif (wp0_item.get("work_package") or "").strip() != "WP0":
                problems.append(f"frozen WP0 request {frozen_wp0_id} has wrong work_package {wp0_item.get('work_package')!r}")
            else:
                art = wp0_item.get("produce_artifact")
                expected_art = _resolve_iter_path(wp0_spec.get("produce_artifact"), project, iter_ctx)
                if not art or not os.path.isfile(art):
                    problems.append(f"{frozen_wp0_id}: frozen WP0 artifact is missing ({art})")
                elif expected_art and (
                    os.path.normcase(os.path.realpath(art))
                    != os.path.normcase(os.path.realpath(expected_art))
                ):
                    problems.append(f"{frozen_wp0_id}: frozen WP0 artifact path mismatch")
                elif not wp0_item.get("produce_artifact_hash"):
                    problems.append(f"{frozen_wp0_id}: frozen WP0 call has no artifact hash")
                elif wp0_item["produce_artifact_hash"] != common.sha256_file(art):
                    problems.append(f"{frozen_wp0_id}: frozen WP0 artifact hash no longer matches disk")
                elif wp0_spec.get("produce_artifact_hash") and wp0_item["produce_artifact_hash"] != wp0_spec["produce_artifact_hash"]:
                    problems.append(f"{frozen_wp0_id}: frozen WP0 artifact hash differs from handoff record")
                else:
                    wp0_decision = _adoption_decision(_latest_adoption_event(events, frozen_wp0_id))
                    if wp0_decision != "adopted":
                        problems.append(f"{frozen_wp0_id}: frozen WP0 adoption is {wp0_decision or 'pending'}")
                    elif (resolved in ("S", "A") or wp0_spec.get("review_request_id")) and not _review_ok(
                        wp0_item, required_review_id=wp0_spec.get("review_request_id")
                    ):
                        problems.append(f"{frozen_wp0_id}: no matching independent GPT review adopted for frozen WP0")
                    elif not wp0_problems:
                        frozen_wp0_ok = True
                        notes.append(f"verified frozen WP0 request {frozen_wp0_id}")

    all_produce = [item for item in current_attempts if item.get("role") == "produce"
                   and item.get("status") == "ok"]
    produce, superseded_audit, unreplaced_superseded = _select_current_produce(
        all_produce, events, frozen_wp0_id=frozen_wp0_id
    )
    if superseded_audit:
        notes.append(f"excluded {len(superseded_audit)} superseded same-iteration produce call(s) "
                     f"(audit preserved)")
    for wp, old_id, new_id in unreplaced_superseded:
        problems.append(f"{old_id}: {wp} produce call was superseded by {new_id}, which has no ok record")

    valid = []
    for item in produce:
        request_id = item.get("request_id")
        if not request_id:
            problems.append("produce call has no request_id")
            continue
        wp = (item.get("work_package") or "").strip()
        artifact = item.get("produce_artifact")
        if not wp:
            problems.append(f"{request_id}: produce call has no work package")
            continue
        if not artifact or not os.path.isfile(artifact):
            problems.append(f"{request_id}: produced artifact is missing ({artifact})")
            continue
        if not item.get("produce_artifact_hash"):
            problems.append(f"{request_id}: produce call has no artifact hash")
            continue
        if item["produce_artifact_hash"] != common.sha256_file(artifact):
            problems.append(f"{request_id}: artifact hash no longer matches")
            continue
        decision = _adoption_decision(_latest_adoption_event(events, request_id))
        if decision != "adopted":
            problems.append(f"{request_id}: adoption is {decision or 'pending'}")
            continue
        valid.append(item)

    if resolved in ("S", "A"):
        for item in valid:
            if not _review_ok(item):
                problems.append(f"{item['request_id']}: no matching independent GPT review "
                                f"adopted for this produced unit")

    if resolved in ("S", "A") and not valid and not frozen_wp0_ok:
        deviation = [event for event in events if event.get("kind") == "deviation"
                     and event.get("after") in ("S", "A")
                     and event.get("approval_ref")
                     and os.path.isfile(str(event.get("approval_ref")))
                     and event.get("approval_sha256")
                     == common.sha256_file(str(event.get("approval_ref")))]
        if deviation:
            notes.append(f"tier {resolved}: no GPT-produced unit; user-approved deviation "
                         f"recorded ({deviation[-1]['approval_ref']})")
        else:
            problems.append(f"tier {resolved}: no GPT-produced work package with an "
                            f"adoption decision (record a stored-approval deviation with "
                            f"`review_budget.py waive`)")

    if valid:
        for item in valid:
            wp = item["work_package"]
            if not packages:
                problems.append("no reviewed plan work-package table found for produced units")
                break
            if wp not in packages:
                problems.append(f"{item['request_id']}: work package {wp!r} is not in the "
                                f"reviewed plan table")
                continue
            if not _output_matches(item["produce_artifact"], packages[wp], project):
                problems.append(f"{item['request_id']}: artifact {item['produce_artifact']} "
                                f"does not match the declared output for {wp} "
                                f"({packages[wp]})")

    by_milestone = {}
    for item in current_attempts:
        if item.get("role") in REVIEW and item.get("milestone"):
            by_milestone.setdefault(item["milestone"], []).append(item)
    for milestone, items in by_milestone.items():
        code, message, info = _facts(project)
        if code != 0:
            problems.append(f"{milestone}: {message}")
            continue
        budget_calls = info["budgets"].get("review_calls", 2)
        budget_minutes = info["budgets"].get("review_minutes", 30)
        extra = max(0, len(items) - budget_calls)
        overrides = len([event for event in events
                         if event.get("kind") == "override"
                         and event.get("milestone") == milestone
                         and _is_current_iteration_event(event, iter_ctx)])
        if extra > overrides:
            problems.append(f"{milestone}: {len(items)} review calls exceed budget "
                            f"{budget_calls} without {extra} override row(s)")
        minutes = sum(float(item.get("duration_s") or 0) for item in items) / 60.0
        if minutes > budget_minutes and not [event for event in events
                                             if event.get("kind") == "minutes"
                                             and event.get("milestone") == milestone
                                             and _is_current_iteration_event(event, iter_ctx)]:
            problems.append(f"{milestone}: review minutes {minutes:.0f} exceed "
                            f"{budget_minutes} without a minutes notice")

    summary = {
        "tier": resolved,
        "attempts": len(all_attempts),
        "current_attempts": len(current_attempts),
        "review_calls": sum(1 for item in current_attempts if item.get("role") in REVIEW),
        "produce_calls": len(produce),
        "valid_produce_units": len(valid) + (1 if frozen_wp0_ok else 0),
        "excluded_old_iteration_calls": excluded_old_iteration,
        "superseded_produce_calls": superseded_audit,
        "frozen_wp0_request_id": frozen_wp0_id,
        "notes": notes,
        "problems": problems,
    }
    if problems:
        return 5, dict(summary, message="; ".join(problems[:6]))
    return 0, dict(summary, message="delivery gate passed")


def report(project, as_json=False):
    attempts = common.all_attempts(project)
    events = common.read_events(project)
    milestones = sorted({item.get("milestone") for item in attempts
                         if item.get("role") in REVIEW and item.get("milestone")})
    rows = []
    for milestone in milestones:
        items = [item for item in attempts if item.get("role") in REVIEW
                 and item.get("milestone") == milestone]
        rows.append({
            "milestone": milestone,
            "review_calls": len(items),
            "minutes": round(sum(float(item.get("duration_s") or 0)
                                for item in items) / 60.0, 1),
            "produce_calls": sum(1 for item in attempts if item.get("role") == "produce"
                                 and item.get("milestone") == milestone),
            "adoptions": len([event for event in events if event.get("kind") == "adopt"
                              and event.get("request_id") in
                              {item["request_id"] for item in attempts}]),
        })
    data = {"milestones": rows, "events": len(events),
            "attempts": len(attempts)}
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print("no review attempts recorded")
    else:
        print(f"{'milestone':<14}{'reviews':>8}{'minutes':>9}{'produce':>9}{'adopt':>7}")
        for row in rows:
            print(f"{row['milestone']:<14}{row['review_calls']:>8}{row['minutes']:>9.1f}"
                  f"{row['produce_calls']:>9}{row['adoptions']:>7}")
    print(f"events: {len(events)}; attempts: {len(attempts)}")
    return 0


def main():
    ap = argparse.ArgumentParser(description="review budget and production gate")
    ap.add_argument("--project", default=".")
    sub = ap.add_subparsers(dest="action", required=True)

    p = sub.add_parser("check")
    p.add_argument("--milestone", required=True)
    p.add_argument("--request-id", default=None)
    p.add_argument("--why-unclosed", default=None)
    p.add_argument("--budget-change", default=None)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("raise")
    p.add_argument("--to", type=int, required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--milestone", default=None)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("note-minutes")
    p.add_argument("--milestone", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("adopt")
    p.add_argument("--request-id", required=True)
    p.add_argument("--decision", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("waive")
    p.add_argument("--tier", required=True)
    p.add_argument("--approved-by", default="user")
    p.add_argument("--approval-ref", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("report")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("deliver")
    p.add_argument("--tier", default=None)
    p.add_argument("--json", action="store_true")

    args = ap.parse_args()
    project = os.path.abspath(args.project)
    if args.action == "check":
        code, data = check_gate(project, args.milestone, args.request_id,
                                args.why_unclosed, args.budget_change)
    elif args.action == "raise":
        code, data = raise_budget(project, args.to, args.reason, args.milestone)
    elif args.action == "note-minutes":
        code, data = note_minutes(project, args.milestone, args.reason)
    elif args.action == "adopt":
        code, data = adopt(project, args.request_id, args.decision, args.reason)
    elif args.action == "waive":
        code, data = waive(project, args.tier, args.approved_by, args.approval_ref,
                           args.reason)
    elif args.action == "deliver":
        code, data = deliver(project, args.tier)
    else:
        return report(project, getattr(args, "json", False))
    if getattr(args, "json", False):
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(("[OK] " if code == 0 else "[FAIL] ") + str(data.get("message", "")))
        if code != 0 and data.get("problems"):
            for problem in data["problems"]:
                print(f"  - {problem}")
    return code


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Catalog, routing and named chains across every lane.

The lanes are deliberately different things and this module never pretends
otherwise:

    codex:<slug>    GPT through the codex CLI, called by scripts/run_gpt.py
    dsh:<slug>      DeepSeek through the DSH host session 鈥?the lead itself
    gemini:<slug>   Gemini through the local Google Antigravity app
    <provider>/<model>   an OpenAI-compatible / Anthropic endpoint over HTTP

`auto` is a first-class id: ``codex:auto`` means "whatever
``~/.codex/config.toml`` is configured with" and ``dsh:auto`` means "the lead
session". Both keep the pre-existing call paths exactly as they were; adding a
provider never changes them, and routing only leaves a protected lane when that
lane is unavailable, out of budget, or lacks a required capability 鈥?and says so
in ``notes`` when it does.

Selection inputs, in order: the fixed role lane policy, an explicit pin, the role's
configured model, the quota tier (codex lane only), capability requirements (vision,
context), independence (a reviewer must be a different family from the producer),
declared daily budgets, health/cooldowns, and finally the user's preference list.

The v3.4.1 identity is: DeepSeek is the execution supervisor plus specialist development
and integration engineer; Gemini is the primary production engineer plus technical research
and solution design engineer (and remediates its own plans/designs/code); GPT is the
independent supervisor and strategic advisor (plan/code review, never remediation); the
human project owner retains major decisions and final approval. GPT never plans or produces
by default.
"""
import json
import os
import sys
from datetime import timedelta

import model_config as cfg_mod
import model_registry as registry

PROTECTED = {"lead": "dsh", "mechanical": "dsh", "plan": "dsh", "review": "codex",
             "plan-review": "codex", "produce": "gemini", "vision": "gemini"}
ROLE_NAMES = cfg_mod.ROLE_NAMES
ROLE_LANES = cfg_mod.ROLE_LANES

#: The planner scores remain visible for diagnosis and legacy project configs. Under
#: the v3.4.0 identity the planner is the DeepSeek execution supervisor; GPT reviews
#: the resulting plan as strategic advisor instead of authoring it.
PLANNING_WEIGHTS = {"reasoning": 0.35, "design": 0.30, "agentic": 0.20, "coding": 0.15}

#: Conservative defaults when the project declares no scores. They are heuristics
#: about *general* model strength, not measured passes; a project that cares should
#: set `overrides.<model>.scores` and the source is reported as `config`.
PLANNING_DEFAULTS = {
    "openai": {"reasoning": 5, "design": 5, "agentic": 5, "coding": 5},
    "anthropic": {"reasoning": 4, "design": 5, "agentic": 4, "coding": 5},
    "deepseek": {"reasoning": 4, "design": 4, "agentic": 4, "coding": 5},
    "google": {"reasoning": 4, "design": 4, "agentic": 4, "coding": 4},
}
LANE_PLANNING = {"codex": PLANNING_DEFAULTS["openai"],
                 "dsh": PLANNING_DEFAULTS["deepseek"]}
NEUTRAL_PLANNING = {"reasoning": 3, "design": 3, "agentic": 3, "coding": 3}


def _score(value, fallback):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    return max(0.0, min(5.0, number))


def planning_scores(entry, cfg):
    """Reasoning/design/agentic/coding scores for one catalog entry.

    Priority: explicit `overrides.<model>.scores` > lane default > family default >
    neutral 3. The weighted value is what `route --role plan` sorts by.
    """
    lane = entry.get("lane")
    base = dict(LANE_PLANNING.get(lane) or
                PLANNING_DEFAULTS.get(entry.get("family")) or NEUTRAL_PLANNING)
    source = "lane" if lane in LANE_PLANNING else (
        "family" if entry.get("family") in PLANNING_DEFAULTS else "neutral")
    if lane == "http":
        setting = ((cfg.get("providers") or {}).get(entry.get("provider")) or {})
        override = (((setting.get("overrides") or {}).get(entry.get("model")) or {})
                    .get("scores") or {})
        if isinstance(override, dict):
            for key in ("reasoning", "design", "agentic", "coding"):
                if key in override:
                    base[key] = _score(override[key], base[key])
                    source = "config"
    weighted = sum(base[key] * PLANNING_WEIGHTS[key] for key in PLANNING_WEIGHTS)
    return {**{key: round(base[key], 1) for key in base},
            "weighted": round(weighted, 2), "source": source}



class RouteError(Exception):
    """No usable candidate exists; the message explains every exclusion."""


def _text(value):
    return str(value or "").strip()


def setting_for(provider_id, cfg):
    return (cfg.get("providers") or {}).get(provider_id) or {}


def provider_record(provider_id, cfg):
    """The record used to build requests: the vendored row, plus a config override.

    A provider that exists only in the project config (a custom base URL, a local
    server, a company gateway) gets a record synthesised from its setting, so the
    same code path serves both.
    """
    stored = registry.provider(provider_id)
    setting = setting_for(provider_id, cfg)
    if stored is not None:
        record = dict(stored)
    elif setting:
        record = {
            "id": provider_id,
            "name": _text(setting.get("name")) or provider_id,
            "category": "custom",
            "format": _text(setting.get("format")) or "openai-chat",
            "baseUrl": _text(setting.get("baseUrl")),
            "modelsUrl": _text(setting.get("modelsUrl")) or None,
            "chatPath": _text(setting.get("chatPath")) or None,
            "chatUrl": _text(setting.get("chatUrl")) or None,
            "auth": dict(setting.get("auth") or {"kind": "none"}),
            "models": [],
            "local": bool(setting.get("local")),
            "headers": dict(setting.get("headers") or {}),
        }
    else:
        return None
    if setting:
        for key in ("format", "baseUrl", "modelsUrl", "headers", "chatPath", "chatUrl"):
            value = setting.get(key)
            if value not in (None, "", {}):
                record[key] = value
        if isinstance(setting.get("auth"), dict):
            record["auth"] = dict(setting["auth"])
    return record


def _models_for(provider_id, record, setting, state):
    """Model ids for one provider and where they came from.

    Priority: an explicit `models` list (the user's contract), then a discovered
    listing, then the registry's published rows. A discovered list is a cache,
    not a contract: it never overrides what the user wrote.
    """
    configured = [_text(m) for m in (setting.get("models") or []) if _text(m)]
    if configured:
        return configured, "config"
    found = cfg_mod.discovered_models(state, provider_id)
    if found:
        return found, "discovered"
    published = [_text(row.get("id")) for row in (record.get("models") or [])
                 if _text(row.get("id"))]
    return published, "registry"


def _caps(record, model_id, setting):
    caps = registry.capabilities(record, model_id)
    overrides = ((setting.get("overrides") or {}).get(model_id) or {})
    for key in ("vision", "reasoning", "contextWindow"):
        if key in overrides:
            caps[key] = overrides[key]
    if "maxOutput" in overrides:
        caps["maxOutput"] = overrides["maxOutput"]
    return caps


_GEMINI_EFFORT_TO_MODEL = {
    "low": "gemini-4-hydrogen-low",
    "medium": "gemini-4-hydrogen-medium",
    "high": "gemini-4-carbon-high",
}
_GEMINI_MODEL_TO_EFFORT = {
    "gemini-4-hydrogen-low": "low",
    "gemini-4-hydrogen-medium": "medium",
    "gemini-4-carbon-medium": "medium",
    "gemini-4-carbon-high": "high",
}
_GEMINI_QUOTA_TTL_SECONDS = 900


def _resolve_gemini_model(slug=None, effort=None):
    """Resolve a Gemini catalog slug and effort to the concrete runner model ID."""
    try:
        import antigravity_local as ag  # noqa: PLC0415
        resolved_model, resolved_effort, _source = ag.resolve_model(slug or "auto", effort)
        return resolved_model, resolved_effort, None
    except ImportError:
        pass
    except Exception as exc:  # noqa: BLE001
        return None, _text(effort).lower() or None, str(exc)

    raw_model = _text(slug) or "auto"
    raw_effort = _text(effort).lower() or None
    if raw_model in ("auto", "gemini:auto"):
        resolved_effort = raw_effort or "medium"
        if resolved_effort not in _GEMINI_EFFORT_TO_MODEL:
            return None, resolved_effort, f"effort_model_mismatch: unsupported effort {effort!r} for gemini:auto"
        return _GEMINI_EFFORT_TO_MODEL[resolved_effort], resolved_effort, None
    model_id = raw_model.split(":", 1)[1] if raw_model.startswith("gemini:") else raw_model
    if model_id not in _GEMINI_MODEL_TO_EFFORT:
        return model_id, raw_effort, f"effort_model_mismatch: unknown Gemini model {raw_model!r}"
    model_effort = _GEMINI_MODEL_TO_EFFORT[model_id]
    if raw_effort and raw_effort != model_effort:
        return model_id, model_effort, f"effort_model_mismatch: model {model_id} requires effort {model_effort}, got {raw_effort}"
    return model_id, model_effort, None


def _gemini_quota_active(quota_entry, now, latest_ok_ts=None):
    """Return True if a state['quota']['gemini'] entry is verifiably fresh/unexpired and exhausted."""
    if not isinstance(quota_entry, dict):
        return False
    quota_data = quota_entry.get("data") if "data" in quota_entry else quota_entry
    if not isinstance(quota_data, dict):
        return False
    remaining = quota_data.get("remaining")
    is_exhausted = bool(
        quota_data.get("exhausted") is True
        or quota_data.get("tier") in ("exhausted", "blocked")
        or (isinstance(remaining, (int, float)) and remaining <= 0)
    )
    if not is_exhausted:
        return False

    expiry_ts = None
    for key in ("until", "reset_at", "resetAt", "expires_at", "expiresAt"):
        ts = cfg_mod.parse_ts(quota_data.get(key) or quota_entry.get(key))
        if ts is not None:
            expiry_ts = ts
            break

    at_ts = None
    for key in ("at", "ts", "timestamp", "collected_at", "updated_at"):
        ts = cfg_mod.parse_ts(quota_entry.get(key) or quota_data.get(key))
        if ts is not None:
            at_ts = ts
            break

    # Reject legacy/incomplete records without an expiry or collection timestamp;
    # they must never act as a permanent block.
    if expiry_ts is None and at_ts is None:
        return False
    if expiry_ts is not None and expiry_ts <= now:
        return False
    if at_ts is not None:
        ttl = (
            quota_entry.get("ttlSeconds")
            or quota_data.get("ttlSeconds")
            or quota_entry.get("ttl_seconds")
            or quota_data.get("ttl_seconds")
            or _GEMINI_QUOTA_TTL_SECONDS
        )
        try:
            ttl_s = float(ttl)
        except (TypeError, ValueError):
            ttl_s = _GEMINI_QUOTA_TTL_SECONDS
        if ttl_s <= 0 or (now - at_ts).total_seconds() >= ttl_s:
            return False
        if latest_ok_ts is not None and latest_ok_ts > at_ts:
            return False
    return True


def _classify_gemini_failure(status, error_text, kind=None, scope=None, has_call_record=True):
    """Classify a Gemini runner failure into (scope, kind, cooldown_seconds) or None if non-availability."""
    status_l = _text(status).lower()
    err_l = _text(error_text).lower()
    kind_l = _text(kind).lower()
    scope_l = _text(scope).lower()
    if status_l in ("schema-invalid", "model-mismatch", "incomplete"):
        return None
    combined = f"{kind_l} {err_l}".strip()
    for marker in ("plan gate", "workspace is dirty", "authority", "policy_denied",
                   "--work-package", "--produce-artifact", "effort_model_mismatch"):
        if marker in combined:
            return None
    for marker in ("insufficient_quota", "quota_exhausted", "quota", "exhausted", "limit reached", "billing"):
        if marker in combined:
            return ("lane", "quota_exhausted", 900)
    for marker, mapped_kind, secs in (
        ("location_cn", "location_cn", 300),
        ("egress_unverified", "egress_unverified", 300),
        ("not_running", "not_running", 300),
        ("instance_invalid", "instance_invalid", 300),
        ("location_or_permission", "location_or_permission", 3600),
        ("protocol_mismatch", "protocol_mismatch", 300),
        ("transport", "transport", 300),
        ("handshake", "handshake", 300),
        ("discover_runtime", "not_running", 300),
        ("startup_check", "startup_failed", 300),
        ("auth_required", "auth", 3600),
        ("unauthorized", "auth", 3600),
        ("permission", "permission", 3600),
        ("forbidden", "permission", 3600),
    ):
        if marker in combined:
            return ("lane", mapped_kind, secs)
    for marker in ("429", "rate_limit", "rate limit", "too many requests", "resource_exhausted", "resource exhausted"):
        if marker in combined:
            return ("model", "rate_limit", 900)
    if status_l == "timeout" or "timeout" in combined or "timed out" in combined:
        return ("model", "timeout", 60)
    if scope_l in ("lane", "provider"):
        return ("lane", kind_l or "runner_failure", 120)
    if scope_l == "model":
        return ("model", kind_l or "runner_failure", 120)
    if not has_call_record and not combined:
        return ("lane", "runner_preflight_failure", 120)
    return ("model", kind_l or "runner_failure", 120)


def _gemini_runner_events(project):
    """Collect sorted Gemini runner events from _work/calls/*.json and model_calls.jsonl."""
    if not project:
        return []
    events = []
    seen_requests = set()

    calls_dir = os.path.join(os.path.abspath(project), "_work", "calls")
    if os.path.isdir(calls_dir):
        try:
            candidates = []
            with os.scandir(calls_dir) as it:
                for entry in it:
                    if (entry.is_file() and entry.name.endswith(".json")
                            and not entry.name.endswith(".binding.json")):
                        try:
                            candidates.append((entry.stat().st_mtime, entry.path))
                        except OSError:
                            continue
            candidates.sort(reverse=True)
            for _mtime, path in candidates[:32]:
                try:
                    with open(path, encoding="utf-8") as fh:
                        rec = json.load(fh)
                except (OSError, ValueError):
                    continue
                if not isinstance(rec, dict) or rec.get("lane") != "gemini":
                    continue
                ts = cfg_mod.parse_ts(rec.get("finished_at") or rec.get("started_at"))
                if ts is None:
                    continue
                req_id = _text(rec.get("request_id"))
                if req_id:
                    seen_requests.add(req_id)
                rec_model = _text(rec.get("resolved_model"))
                if not rec_model:
                    rec_model, _, _ = _resolve_gemini_model(
                        rec.get("requested_model") or rec.get("model") or "auto",
                        rec.get("effort"),
                    )
                events.append((ts, 1, {
                    "status": rec.get("status"),
                    "model": rec_model,
                    "error": rec.get("error") or rec.get("message") or "",
                    "kind": rec.get("kind") or rec.get("error_code") or rec.get("errorCode") or rec.get("code"),
                    "scope": rec.get("scope"),
                    "until": (rec.get("until") or rec.get("reset_at") or rec.get("resetAt")
                              or rec.get("expires_at") or rec.get("expiresAt")),
                    "cooldown": rec.get("cooldown_seconds") or rec.get("cooldownSeconds") or rec.get("retry_after"),
                    "has_call_record": True,
                }))
        except OSError:
            pass

    calls_log = cfg_mod.paths(project)["calls"]
    if os.path.isfile(calls_log):
        try:
            with open(calls_log, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - 65536))
                tail = fh.read().decode("utf-8", errors="replace").splitlines()
            for line in tail[-64:]:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or row.get("lane") != "gemini":
                    continue
                req_id = _text(row.get("requestId"))
                if req_id and req_id in seen_requests:
                    continue
                ts = cfg_mod.parse_ts(row.get("ts") or row.get("finished_at") or row.get("started_at"))
                if ts is None:
                    continue
                rec_model = _text(row.get("resolvedModel"))
                if not rec_model:
                    rec_model, _, _ = _resolve_gemini_model(row.get("model") or "auto", row.get("effort"))
                events.append((ts, 0, {
                    "status": row.get("status"),
                    "model": rec_model,
                    "error": row.get("message") or row.get("error") or row.get("reason") or "",
                    "kind": row.get("kind") or row.get("error_code") or row.get("errorCode") or row.get("code"),
                    "scope": row.get("scope"),
                    "until": (row.get("until") or row.get("reset_at") or row.get("resetAt")
                              or row.get("expires_at") or row.get("expiresAt")),
                    "cooldown": row.get("cooldownSeconds") or row.get("cooldown_seconds") or row.get("retry_after"),
                    "has_call_record": False,
                }))
        except OSError:
            pass

    events.sort(key=lambda item: (item[0], item[1]))
    return events


def _gemini_runner_block_reason(project, resolved_model, now=None, state=None):
    """Inspect runner call records and model_calls.jsonl for active Gemini failures/cooldowns."""
    events = _gemini_runner_events(project)
    if not events:
        return None
    now = now or cfg_mod.now_utc()

    lane_block = None
    model_blocks = {}
    for ts, _prio, info in events:
        st = _text(info.get("status")).lower()
        mod = info.get("model")
        if st == "ok":
            lane_block = None
            if mod:
                model_blocks.pop(mod, None)
            continue
        if st not in ("failed", "timeout"):
            continue
        classified = _classify_gemini_failure(
            st,
            info.get("error"),
            kind=info.get("kind"),
            scope=info.get("scope"),
            has_call_record=bool(info.get("has_call_record")),
        )
        if not classified:
            continue
        scope, kind, default_cd = classified
        until_ts = cfg_mod.parse_ts(info.get("until"))
        if until_ts is None:
            cd_raw = info.get("cooldown")
            try:
                cd_s = max(0, int(cd_raw)) if cd_raw is not None else default_cd
            except (TypeError, ValueError):
                cd_s = default_cd
            until_ts = ts + timedelta(seconds=cd_s)
        detail = _text(info.get("error"))
        if scope == "lane" or not mod:
            lane_block = (ts, until_ts, kind, detail)
        else:
            model_blocks[mod] = (until_ts, kind, detail)

    if lane_block and lane_block[1] > now:
        # A newer successful provider-level probe or provider mark_ok clears lane_block.
        health = cfg_mod.provider_health(state, "gemini") if isinstance(state, dict) else {}
        last_probe = health.get("lastProbe") if isinstance(health.get("lastProbe"), dict) else None
        probe_ok_ts = cfg_mod.parse_ts(last_probe.get("at")) if (last_probe and last_probe.get("ok") is True) else None
        provider_ok_ts = cfg_mod.parse_ts(health.get("lastOkAt")) if health.get("status") == "ok" else None
        cleared_ts = max([t for t in (probe_ok_ts, provider_ok_ts) if t is not None], default=None)
        if cleared_ts is None or cleared_ts <= lane_block[0]:
            left = max(1, int((lane_block[1] - now).total_seconds()))
            suffix = f": {lane_block[3]}" if lane_block[3] else ""
            return f"cooling down for {cfg_mod.seconds_to_text(left)} after {lane_block[2]}{suffix}"
    if resolved_model and resolved_model in model_blocks:
        until_ts, kind, detail = model_blocks[resolved_model]
        if until_ts > now:
            left = max(1, int((until_ts - now).total_seconds()))
            suffix = f": {detail}" if detail else ""
            return f"model cooling down for {cfg_mod.seconds_to_text(left)} after {kind}{suffix}"
    return None


def _gemini_latest_ok_ts(state, project):
    """Return the newest timestamp of a successful Gemini call/probe, if any."""
    candidates = []
    health = cfg_mod.provider_health(state, "gemini") if isinstance(state, dict) else {}
    if health.get("status") == "ok":
        ts = cfg_mod.parse_ts(health.get("lastOkAt"))
        if ts is not None:
            candidates.append(ts)
    last_probe = health.get("lastProbe")
    if isinstance(last_probe, dict) and last_probe.get("ok") is True:
        ts = cfg_mod.parse_ts(last_probe.get("at"))
        if ts is not None:
            candidates.append(ts)
    for ts, _prio, info in _gemini_runner_events(project):
        if _text(info.get("status")).lower() == "ok":
            candidates.append(ts)
    return max(candidates) if candidates else None


def _gemini_block_reason(lane_cfg, state, slug=None, effort=None, project="."):
    """Return a blocking reason if Gemini is over budget, cooling, in error, or quota-exhausted."""
    now = cfg_mod.now_utc()
    budget = cfg_mod.budget_block(lane_cfg, state, "gemini")
    if budget:
        return budget
    resolved_model, _resolved_effort, resolve_err = _resolve_gemini_model(slug, effort)
    if resolve_err:
        return resolve_err
    lane_cooling = cfg_mod.cooling(state, "gemini", now=now)
    if lane_cooling:
        health = cfg_mod.provider_health(state, "gemini")
        return (
            f"cooling down for {cfg_mod.seconds_to_text(lane_cooling)} after "
            f"{health.get('kind') or 'a failure'}: {health.get('reason') or ''}".strip()
        )
    health = cfg_mod.provider_health(state, "gemini")
    if health.get("status") == "error":
        err_until = cfg_mod.parse_ts(health.get("until"))
        if err_until is None or err_until > now:
            kind = health.get("kind") or "error"
            reason = health.get("reason") or "gemini lane is in error state"
            return f"{kind}: {reason}"
    last_probe = health.get("lastProbe")
    if isinstance(last_probe, dict) and last_probe.get("ok") is False:
        probe_at = cfg_mod.parse_ts(last_probe.get("at"))
        last_ok = cfg_mod.parse_ts(health.get("lastOkAt"))
        if probe_at is not None and (last_ok is None or probe_at > last_ok):
            probe_msg = _text(last_probe.get("message"))
            classified = _classify_gemini_failure(
                "failed",
                probe_msg,
                kind=last_probe.get("kind") or last_probe.get("code"),
                scope=last_probe.get("scope"),
                has_call_record=False,
            )
            if classified:
                scope, kind, default_cd = classified
                until_ts = cfg_mod.parse_ts(last_probe.get("until"))
                if until_ts is None:
                    cd_raw = last_probe.get("cooldownSeconds") or last_probe.get("cooldown_seconds")
                    try:
                        cd_s = max(0, int(cd_raw)) if cd_raw is not None else default_cd
                    except (TypeError, ValueError):
                        cd_s = default_cd
                    until_ts = probe_at + timedelta(seconds=cd_s)
                if (scope == "lane" or not resolved_model) and until_ts > now:
                    left = max(1, int((until_ts - now).total_seconds()))
                    suffix = f": {probe_msg}" if probe_msg else ""
                    return f"cooling down for {cfg_mod.seconds_to_text(left)} after {kind}{suffix}"
    quota_entry = (state.get("quota") or {}).get("gemini")
    if _gemini_quota_active(quota_entry, now, latest_ok_ts=_gemini_latest_ok_ts(state, project)):
        return "gemini quota exhausted"
    if resolved_model:
        model_cooling = cfg_mod.cooling(state, "gemini", resolved_model, now=now)
        if model_cooling:
            model_health = (state.get("models", {}).get(f"gemini/{resolved_model}") or {})
            return (
                f"model cooling down for {cfg_mod.seconds_to_text(model_cooling)} "
                f"after {model_health.get('kind') or 'a failure'}"
            )
    runner_block = _gemini_runner_block_reason(project, resolved_model, now=now, state=state)
    if runner_block:
        return runner_block
    return None


def catalog(cfg, state, project="."):
    """Every configured model as one entry, usable or not (with the reason).

    An entry is returned even when it cannot be called: ``models.py list`` and a
    router failure both need to say *why*, and hiding an unconfigured provider
    turns "no key" into "the skill is broken".
    """
    entries = []
    store = cfg_mod.load_credentials(project)
    lanes = cfg.get("lanes") or {}
    team = cfg_mod.load_team(project)
    members = set((team or {}).get("added") or {}) if team else None

    for lane in ("codex", "dsh", "gemini"):
        lane_cfg = lanes.get(lane) or {}
        enabled = lane_cfg.get("enabled") is not False
        efforts = lane_cfg.get("efforts") if isinstance(lane_cfg.get("efforts"), dict) else {}
        for slug in lane_cfg.get("models") or ["auto"]:
            slug = _text(slug) or "auto"
            effort = efforts.get(slug) or lane_cfg.get("effort")
            resolved_model = None
            if lane == "gemini":
                resolved_model, resolved_effort, _ = _resolve_gemini_model(slug, effort)
                if slug == "auto":
                    effort = effort or "medium"
                elif effort is None and resolved_effort:
                    effort = resolved_effort
            reason = None if enabled else f"lane {lane!r} is disabled"
            if reason is None and lane == "gemini":
                reason = _gemini_block_reason(lane_cfg, state, slug=slug, effort=effort, project=project)
            entry = {
                "id": f"{lane}:{slug}",
                "lane": lane,
                "provider": lane,
                "model": None if slug == "auto" else slug,
                "family": registry.family(lane),
                "familyKnown": True,
                "familySource": "lane",
                "label": ("codex default (from ~/.codex/config.toml)"
                          if lane == "codex" and slug == "auto"
                          else "lead session (dsh)" if lane == "dsh" and slug == "auto"
                          else "Gemini 4 Hydrogen Medium (auto)" if lane == "gemini" and slug == "auto"
                          else slug),
                "format": "cli",
                "effort": effort,
                **({"resolvedModel": resolved_model} if lane == "gemini" else {}),
                "source": "default" if slug == "auto" else "config",
                "configured": enabled,
                "usable": enabled and reason is None,
                "reason": reason,
                "inTeam": True,
                "capabilities": {
                    "vision": lane in ("codex", "gemini"),
                    "reasoning": True,
                    "contextWindow": 1000000 if lane == "gemini" else (400000 if lane == "codex" else 131072),
                    "maxOutput": 65536 if lane == "gemini" else (128000 if lane == "codex" else 32768),
                },
            }
            entry["planning"] = planning_scores(entry, cfg)
            entry["planningSource"] = entry["planning"]["source"]
            entries.append(entry)

    provider_ids = []
    for pid, setting in (cfg.get("providers") or {}).items():
        if not isinstance(setting, dict) or setting.get("enabled") is False:
            continue
        if registry.provider(pid) is not None or setting.get("baseUrl"):
            provider_ids.append(pid)
    for pid in provider_ids:
        setting = setting_for(pid, cfg)
        record = provider_record(pid, cfg)
        if record is None:
            continue
        models, source = _models_for(pid, record, setting, state)
        blocked = registry.undrivable(record)
        key_source = None
        if blocked is None:
            # `execute=False`: listing/route/doctor must not run a credential command
            # from a project config. A declared command counts as configured; it
            # runs only for an explicit call or test.
            key, key_source, key_error = cfg_mod.api_key(
                record, setting, project, store, execute=False)
            auth_kind = str((record.get("auth") or {}).get("kind") or "none")
            needs_key = auth_kind in ("apiKey", "token")
            declared = cfg_mod.credential_declared(setting)
            if key_error:
                blocked = key_error
            elif needs_key and not key and not declared:
                blocked = (f"no credential for {pid}: run `models.py key set {pid}` or "
                           f"expose {((record.get('auth') or {}).get('env')) or 'a key env var'}")
        else:
            key = None
        endpoint = registry.chat_url(record, setting.get("baseUrl"))
        if blocked is None and endpoint is None:
            blocked = (f"no dialable endpoint for {pid}; set `baseUrl` in "
                       f"_work/models/config.json")
        budget = cfg_mod.budget_block(setting, state, pid)
        if blocked is None and budget:
            blocked = budget
        provider_cooling = cfg_mod.cooling(state, pid) if blocked is None else 0
        if blocked is None and provider_cooling:
            health = cfg_mod.provider_health(state, pid)
            blocked = (f"cooling down for {cfg_mod.seconds_to_text(provider_cooling)} after "
                       f"{health.get('kind') or 'a failure'}: {health.get('reason') or ''}".strip())
        allow_protected = setting.get("allowProtectedFamily") is True
        for model_id in models:
            caps = _caps(record, model_id, setting)
            override = ((setting.get("overrides") or {}).get(model_id) or {})
            inferred = registry.family_info(pid, record, model_id)
            # The protected bit is inferred from the model/provider only. A family
            # override may relabel a row for independence analysis, but it must not
            # be able to make an HTTP GPT/DeepSeek call look unprotected.
            protected_family = inferred["family"] in ("openai", "deepseek", "google")
            family, family_known, family_source = (inferred["family"], inferred["known"],
                                                   inferred["source"])
            if isinstance(override.get("family"), str) and override["family"].strip():
                family, family_known, family_source = override["family"].strip(), True, "config"
            reason = blocked
            entry_id = f"{pid}/{model_id}"
            in_team = members is None or entry_id in members
            if reason is None and not in_team:
                reason = ("not in this task's team; run `models.py team scan` and approve "
                          "it with `models.py team add <id>` (or `team decline <id>`)")
            if reason is None and protected_family:
                lane_name = {"openai": "codex", "deepseek": "dsh", "google": "gemini"}.get(
                    inferred["family"], "protected")
                reason = (f"protected family {inferred['family']!r}: only the {lane_name} "
                          f"lane may be called (no HTTP second path)")
            if reason is None:
                left = cfg_mod.cooling(state, pid, model_id)
                if left:
                    model_health = (state.get("models", {})
                                    .get(f"{pid}/{model_id}") or {})
                    reason = (f"model cooling down for {cfg_mod.seconds_to_text(left)} "
                              f"after {model_health.get('kind') or 'a failure'}")
            entry = {
                "id": f"{pid}/{model_id}",
                "lane": "http",
                "provider": pid,
                "model": model_id,
                "inTeam": in_team,
                "family": family,
                "familyKnown": family_known,
                "familySource": family_source,
                "protectedFamily": protected_family,
                "label": _text((registry.model_row(record, model_id) or {}).get("name"))
                         or model_id,
                "format": record.get("format"),
                "source": source,
                "configured": True,
                "usable": reason is None,
                "reason": reason,
                "capabilities": caps,
                "planning": planning_scores(
                    {"lane": "http", "family": family, "provider": pid,
                     "model": model_id}, cfg),
                "credentialSource": key_source,
                "category": record.get("category"),
                "local": bool(record.get("local")),
                "allowProtectedFamily": False,
            }
            entry["planningSource"] = entry["planning"]["source"]
            entries.append(entry)
    return entries


def find(entries, model_id):
    text = _text(model_id)
    for entry in entries:
        if entry["id"] == text:
            return entry
    return None


def usable_entries(entries, needs=None):
    """Filter by usability and capability, keeping excluded entries with reasons."""
    needs = needs or {}
    kept, dropped = [], []
    for entry in entries:
        if not entry.get("usable"):
            dropped.append((entry["id"], entry.get("reason") or "unusable"))
            continue
        caps = entry.get("capabilities") or {}
        if needs.get("vision") and not caps.get("vision"):
            dropped.append((entry["id"], "declares no vision capability"))
            continue
        if needs.get("reasoning") and not caps.get("reasoning"):
            dropped.append((entry["id"], "declares no reasoning capability"))
            continue
        if needs.get("minContext") and int(caps.get("contextWindow") or 0) < int(needs["minContext"]):
            dropped.append((entry["id"], f"context window {caps.get('contextWindow')} "
                                         f"< required {needs['minContext']}"))
            continue
        kept.append(entry)
    return kept, dropped


def _health_rank(state, entry):
    if entry["lane"] in ("codex", "dsh"):
        return 2  # the host tool either works or the session would not be running
    health = cfg_mod.provider_health(state, entry["provider"])
    if health["status"] == "ok":
        return 2
    return 1  # unknown: usable but unverified


def _budget_rank(cfg, state, entry):
    """1.0 when unconstrained, else remaining share of the declared daily limit."""
    if entry["lane"] in ("codex", "dsh"):
        return 1.0
    setting = setting_for(entry["provider"], cfg)
    limits = setting.get("limits") or {}
    used = cfg_mod.usage_today(state, entry["provider"])
    ranks = []
    calls = limits.get("callsPerDay")
    if isinstance(calls, int) and calls > 0:
        ranks.append(max(0.0, 1.0 - used["calls"] / calls))
    tokens = limits.get("tokensPerDay")
    if isinstance(tokens, int) and tokens > 0:
        ranks.append(max(0.0, 1.0 - used["tokens"] / tokens))
    return min(ranks) if ranks else 1.0


def _preference(cfg, entry):
    order = [_text(x) for x in (cfg.get("preference") or [])]
    for index, item in enumerate(order):
        if item in (entry["provider"], entry["id"]):
            return index
    return len(order) + 1


def quota_snapshot(cfg, state, project, read=True, force=False):
    """Codex quota reading, memoised in state for two minutes.

    The live reader spawns `codex app-server` (~2.5 s); a routing decision must
    not pay that on every call. An expired memo is not extrapolated: the caller
    gets the reading with its own timestamp and the tier it implies.
    """
    memo = ((state.get("quota") or {}).get("codex")) or {}
    at = cfg_mod.parse_ts(memo.get("at"))
    if not force and at and (cfg_mod.now_utc() - at).total_seconds() < 120:
        return memo.get("data") or {}
    if not read:
        return memo.get("data") or {}
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import quota as quota_mod  # noqa: PLC0415
        data = quota_mod.collect("auto")
        tier, pace, cap = quota_mod.classify(
            data.get("remaining"), data.get("hours_left"), data.get("weekly_remaining"))
        data = dict(data, tier=tier[0], tierLabel=tier[2], pace=pace, weeklyCap=cap)
    except Exception:  # noqa: BLE001 - routing must survive a broken quota reader
        return memo.get("data") or {}
    fresh = {"at": cfg_mod.iso(), "data": data}
    cfg_mod.mutate(project, lambda current: current.setdefault("quota", {})
                   .__setitem__("codex", fresh))
    state.setdefault("quota", {})["codex"] = fresh
    return data


def _lane_default(cfg, lane):
    if lane == "codex":
        return _codex_default(cfg)
    if lane == "dsh":
        return _dsh_default(cfg)
    if lane == "gemini":
        models = ((cfg.get("lanes") or {}).get("gemini") or {}).get("models") or ["auto"]
        return "gemini:auto" if "auto" in models else f"gemini:{models[0]}"
    return None


def _role_configured_model(cfg, role):
    raw = (cfg.get("roles") or {}).get(role)
    if isinstance(raw, dict):
        return _text(raw.get("model"))
    if isinstance(raw, str):
        return _text(raw)
    return ""


def route(cfg, state, role, needs=None, exclude_families=(), pin=None, project=".",
          read_quota=True, force_quota=False, max_fallback=None,
          allow_unknown_family=False):
    """Pick a primary model and an ordered fallback list for one role.

    Returns ``{"role", "primary", "fallback", "notes", "excluded", "quota"}``.
    Raises RouteError when nothing usable remains, listing why each candidate fell.
    """
    if role not in ROLE_NAMES:
        raise RouteError(f"unknown role {role!r} (known: {', '.join(ROLE_NAMES)})")
    if role in ("lead", "mechanical"):
        # The lead is the dsh host session, full stop. It is not a configurable
        # role: switching it to codex/HTTP would silently move ownership of the
        # deliverable to a different model family.
        entries = catalog(cfg, state, project)
        dsh = [entry for entry in entries if entry["lane"] == "dsh" and entry.get("usable")]
        if pin and not _text(pin).startswith("dsh:"):
            raise RouteError(f"policy_denied: the lead is always the dsh session; {pin!r} is not a "
                             f"valid lead model")
        if not dsh:
            raise RouteError("policy_denied: the lead is always the dsh session, but lanes.dsh is "
                             "disabled or empty; enable it instead of substituting a model")
        return {
            "role": role,
            "needs": dict(needs or {}),
            "primary": dsh[0],
            "fallback": [],
            "notes": ["the lead role is fixed to the dsh host session; it is not "
                      "routed to another model"],
            "excluded": [],
            "quota": {},
        }
    if role == "plan":
        read_quota = False
    needs = dict(needs or {})
    notes = []
    defaults = cfg.get("defaults") or {}
    limit = int(max_fallback if max_fallback is not None
                else defaults.get("maxFallback") or 3)

    quota = quota_snapshot(cfg, state, project, read=read_quota, force=force_quota)
    tier = quota.get("tier")

    role_model = _role_configured_model(cfg, role)
    if pin:
        preferred = _text(pin)
    elif role_model and role_model != "auto":
        preferred = role_model
    else:
        preferred = None

    entries = catalog(cfg, state, project)

    def lane_after_policy(candidate):
        """Lane of an id from the catalog; fall back to an explicit prefix.

        HTTP ids have no ``lane:`` prefix (``provider/model``), so string parsing
        alone would let a configured HTTP model bypass a fixed-role lane policy.
        """
        entry = find(entries, _text(candidate))
        if entry is not None:
            return entry.get("lane")
        value = _text(candidate)
        return value.split(":", 1)[0] if ":" in value else None

    allowed_lanes = ROLE_LANES.get(role)
    if allowed_lanes:
        if pin:
            pin_lane = lane_after_policy(pin)
            if pin_lane not in allowed_lanes:
                raise RouteError(f"policy_denied: role {role!r} is restricted to lane(s) "
                                 f"{', '.join(allowed_lanes)}; {pin!r} is not allowed")
        if preferred and allowed_lanes:
            pref_lane = lane_after_policy(preferred)
            if pref_lane not in allowed_lanes:
                raise RouteError(f"policy_denied: role {role!r} is restricted to lane(s) "
                                 f"{', '.join(allowed_lanes)}; configured {preferred!r} is not allowed")
        if not preferred or preferred == "auto":
            preferred = _lane_default(cfg, allowed_lanes[0])
            notes.append(f"role {role!r}: production/supervision lane is {allowed_lanes[0]}")
    if preferred is None:
        lane = PROTECTED.get(role)
        preferred = _lane_default(cfg, lane)
        if preferred is None and lane:
            raise RouteError(f"protected lane {lane!r} is not configured for role {role!r}")

    if role == "vision":
        needs["vision"] = True

    kept, dropped = usable_entries(entries, needs)
    excluded = list(dropped)

    if role in ("review", "plan-review"):
        # A review is the one gate that cannot be "best effort": an untested HTTP
        # provider may advertise a model that fails on contact, so it is not a
        # review default until `models.py test` or a successful call says so.
        unverified = [entry for entry in kept
                      if entry["lane"] == "http"
                      and cfg_mod.provider_health(state, entry["provider"])["status"] != "ok"]
        for entry in unverified:
            excluded.append((entry["id"], "provider not verified; run "
                                         f"`models.py test {entry['provider']}`"))
        kept = [entry for entry in kept if entry not in unverified]

    # Independence cannot be asserted for an unknown family. A conservative
    # router excludes those rows from `review` rather than letting a GPT row
    # behind an aggregator pose as an independent reviewer.
    if role in ("review", "plan-review") and not allow_unknown_family:
        unknown = [entry for entry in kept if entry.get("familyKnown") is False]
        for entry in unknown:
            excluded.append((entry["id"], "family unknown, so independence cannot be "
                                         "proven; declare overrides.<model>.family or "
                                         "pass --allow-unknown-family"))
        kept = [entry for entry in kept if entry.get("familyKnown") is not False]

    def family_ok(entry):
        return entry["family"] not in set(exclude_families)

    if exclude_families:
        blocked = [entry for entry in kept if not family_ok(entry)]
        for entry in blocked:
            excluded.append((entry["id"], "same family as the producer "
                                          f"({entry['family']}); not an independent review"))
        kept = [entry for entry in kept if family_ok(entry)]

    # A fixed-role policy governs the whole candidate list, not just the pin.
    # Without this, excluding the only allowed lane (for example GPT as a
    # same-family reviewer) would silently promote the lead session into review.
    if role in ROLE_LANES:
        allowed = set(ROLE_LANES.get(role) or ())
        off_lane = [entry for entry in kept if entry["lane"] not in allowed]
        for entry in off_lane:
            excluded.append((entry["id"], f"role {role!r} is restricted to lane(s) "
                                          f"{', '.join(sorted(allowed))}"))
        kept = [entry for entry in kept if entry["lane"] in allowed]

    if pin:
        target = _text(pin)
        entry = find(entries, target)
        if entry is None:
            raise RouteError(f"--pin {target!r} is not in this project's catalog; "
                             f"`models.py list` shows the ids")
        if not entry.get("usable"):
            if role == "produce":
                raise RouteError(
                    f"gemini_unavailable: --pin {target!r} is unusable "
                    f"(owner remains 'gemini'; fallback to dsh is forbidden): {entry.get('reason')}"
                )
            raise RouteError(f"--pin {target!r} is unusable: {entry.get('reason')}")
        reason = next((why for mid, why in excluded if mid == target), None)
        if reason:
            raise RouteError(f"--pin {target!r} is filtered out: {reason}")
        if needs.get("vision") and not (entry.get("capabilities") or {}).get("vision"):
            raise RouteError(f"--pin {target!r} cannot see images")
        if needs.get("reasoning") and not (entry.get("capabilities") or {}).get("reasoning"):
            raise RouteError(f"--pin {target!r} declares no reasoning capability")
        if needs.get("minContext") and int((entry.get("capabilities") or {})
                                           .get("contextWindow") or 0) < int(needs["minContext"]):
            raise RouteError(f"--pin {target!r} has a smaller context window than "
                             f"{needs['minContext']}")
        notes.append(f"pinned to {target} exactly; no fallback is offered")
        return {
            "role": role,
            "needs": needs,
            "primary": entry,
            "fallback": [],
            "notes": notes,
            "excluded": [{"id": mid, "reason": why} for mid, why in excluded],
            "quota": {key: quota.get(key) for key in
                      ("source", "remaining", "hours_left", "weekly_remaining", "tier",
                       "stale", "stale_reason")} if quota else {},
        }

    if preferred:
        preferred_entry = find(entries, preferred)
        if preferred_entry is None:
            notes.append(f"configured model {preferred!r} is not in the catalog")
        elif not preferred_entry.get("usable"):
            notes.append(f"{preferred} is unusable: {preferred_entry.get('reason')}")
        elif preferred_entry not in kept:
            reason = next((why for mid, why in excluded if mid == preferred), "filtered out")
            notes.append(f"{preferred} is filtered out: {reason}")
        elif kept:
            kept = [preferred_entry] + [entry for entry in kept
                                        if entry["id"] != preferred_entry["id"]]
            notes.append(f"primary follows the configured model {preferred}")

    if role == "plan" and not pin:
        chosen = find(entries, preferred) if preferred else None
        allowed = set(ROLE_LANES.get("plan") or ())
        if chosen is not None and chosen.get("usable") and chosen in kept:
            ordered = [chosen] + [entry for entry in sorted(
                [entry for entry in kept if entry["id"] != chosen["id"]],
                key=lambda entry: (-entry["planning"]["weighted"],
                                   -_health_rank(state, entry),
                                   _preference(cfg, entry), entry["id"]))
                if entry["lane"] in allowed]
            notes.append(f"planner follows the configured model {preferred}")
        else:
            ordered = [entry for entry in sorted(
                kept,
                key=lambda entry: (-entry["planning"]["weighted"],
                                   -_health_rank(state, entry),
                                   _preference(cfg, entry), entry["id"]))
                if entry["lane"] in allowed]
            if ordered:
                notes.append("planner follows the fixed role lane policy and scores")
        if not ordered:
            detail = "; ".join(f"{mid}: {why}" for mid, why in excluded[:8]) or \
                "no providers configured"
            raise RouteError(f"no usable planner ({detail})")
        primary = ordered[0]
        fallback = [entry for entry in ordered[1:1 + max(0, limit)]
                    if entry["lane"] != "dsh"]
        if primary["lane"] == "dsh":
            notes.append("the planner is the lead session; models.py plan will write the "
                         "brief for the session to draft, not spawn a caller")
        scores = primary.get("planning") or {}
        notes.append(f"scores r={scores.get('reasoning')} d={scores.get('design')} "
                     f"a={scores.get('agentic')} c={scores.get('coding')} "
                     f"(weighted {scores.get('weighted')}, source "
                     f"{scores.get('source')})")
        return {
            "role": role,
            "needs": needs,
            "primary": primary,
            "fallback": fallback,
            "notes": notes,
            "excluded": [{"id": mid, "reason": why} for mid, why in excluded],
            "quota": {key: quota.get(key) for key in
                      ("source", "remaining", "hours_left", "weekly_remaining", "tier",
                       "stale", "stale_reason")} if quota else {},
        }

    protected_lane = PROTECTED.get(role)
    # The protected lane keeps the head only when the user has not pointed the role
    # somewhere else. An explicit `models.py use review <id>` wins; moving codex
    # back in front would make the switch command a lie.
    preferred_entry = find(entries, preferred) if preferred else None
    preferred_lane = preferred_entry["lane"] if preferred_entry else None
    if not pin and protected_lane and preferred_lane in (None, protected_lane):
        head = [entry for entry in kept if entry["lane"] == protected_lane]
        rest = [entry for entry in kept if entry["lane"] != protected_lane]
        if head and kept and kept[0]["lane"] != protected_lane:
            notes.append(f"{protected_lane} lane kept ahead of other lanes for role {role!r}")
        kept = head + rest
    elif not pin and protected_lane and preferred_lane != protected_lane:
        notes.append(f"role {role!r} is pointed at {preferred}; the protected "
                     f"{protected_lane} lane is available but not used")

    def sort_key(entry):
        return (
            -_health_rank(state, entry),
            -_budget_rank(cfg, state, entry),
            _preference(cfg, entry),
            -int(bool((entry.get("capabilities") or {}).get("vision"))),
            -int((entry.get("capabilities") or {}).get("contextWindow") or 0),
            entry["id"],
        )

    # The preferred entry keeps the head position; the tail is ranked.
    head = kept[:1]
    tail = sorted(kept[1:], key=sort_key) if len(kept) > 1 else []
    ordered = head + tail

    if not ordered:
        detail = "; ".join(f"{mid}: {why}" for mid, why in excluded[:8]) or "no providers configured"
        if role == "produce":
            raise RouteError(
                f"gemini_unavailable: no usable model for role 'produce' "
                f"(owner remains 'gemini'; fallback to dsh is forbidden): {detail}"
            )
        raise RouteError(f"no usable model for role {role!r} ({detail})")

    primary = ordered[0]
    fallback = ordered[1:1 + max(0, limit)]
    # A script cannot call the lead session. A fallback that cannot be called is
    # not a fallback, and substituting a different model for the lead role would
    # silently change who owns the deliverable.
    if role in ("lead", "mechanical") or primary["lane"] == "dsh":
        if fallback:
            notes.append("no script-side fallback: the lead role is the host session "
                         "itself, not a model a script can call")
        fallback = []
    else:
        callable_fallback = [entry for entry in fallback if entry["lane"] != "dsh"]
        if len(callable_fallback) != len(fallback):
            notes.append("dsh:auto dropped from the fallback: a script cannot call the "
                         "lead session")
        fallback = callable_fallback
    if role in ROLE_LANES:
        allowed = set(ROLE_LANES.get(role) or ())
        fallback = [entry for entry in fallback if entry.get("lane") in allowed]
    if primary.get("lane") != protected_lane and protected_lane and not pin:
        notes.append(f"protected lane {protected_lane!r} is unavailable for this role; "
                     f"the fallback is recorded in the call log")
    if needs.get("vision") and not (primary.get("capabilities") or {}).get("vision"):
        raise RouteError(f"{primary['id']} cannot see images but the task needs vision")
    return {
        "role": role,
        "needs": needs,
        "primary": primary,
        "fallback": fallback,
        "notes": notes,
        "excluded": [{"id": mid, "reason": why} for mid, why in excluded],
        "quota": {key: quota.get(key) for key in
                  ("source", "remaining", "hours_left", "weekly_remaining", "tier",
                   "stale", "stale_reason")} if quota else {},
    }


def _lane_enabled(cfg, lane):
    return ((cfg.get("lanes") or {}).get(lane) or {}).get("enabled") is not False


def _codex_default(cfg):
    models = ((cfg.get("lanes") or {}).get("codex") or {}).get("models") or ["auto"]
    return f"codex:{_text(models[0]) or 'auto'}"


def _dsh_default(cfg):
    models = ((cfg.get("lanes") or {}).get("dsh") or {}).get("models") or ["auto"]
    return f"dsh:{_text(models[0]) or 'auto'}"


def chain_models(name, cfg):
    chain = (cfg.get("chains") or {}).get(name)
    if not isinstance(chain, dict):
        raise RouteError(f"no chain named {name!r}; add one with "
                         f"`models.py chains set {name} --models a,b`")
    models = [_text(m) for m in (chain.get("models") or []) if _text(m)]
    if not models:
        raise RouteError(f"chain {name!r} has no links")
    return models, _text(chain.get("strategy")) or "fallback", int(chain.get("stickyLimit") or 1)


def plan_chain(name, cfg, state, project=".", read_quota=True, role=None):
    """Resolve a chain into an ordered list of ids plus the reasons links dropped.

    Strategies mirror the reference project: `fallback` is a fixed quality ladder;
    `round-robin` rotates the head and stays put for `stickyLimit` turns;
    `smart` demotes anything cooling or over budget; `pace` additionally uses the
    codex quota reading to put the lane with the most headroom first.
    """
    models, strategy, sticky = chain_models(name, cfg)
    entries = catalog(cfg, state, project)
    links, dropped = [], []
    for model_id in models:
        entry = find(entries, model_id)
        if entry is None:
            dropped.append({"id": model_id, "reason": "not in the catalog"})
            continue
        if entry["lane"] == "dsh":
            # A named chain is still executed by `models.py call`, which cannot be
            # the lead session. Accepting the link and skipping it at call time
            # would make the chain look longer than it is.
            dropped.append({"id": model_id,
                            "reason": "the lead session cannot be called from a script; "
                                      "run that step in the session"})
            continue
        if role and role in ROLE_LANES:
            allowed = set(ROLE_LANES.get(role) or ())
            if entry["lane"] not in allowed:
                dropped.append({"id": model_id,
                                "reason": f"policy_denied: role {role!r} is restricted to "
                                          f"lane(s) {', '.join(sorted(allowed))}"})
                continue
        if not entry.get("usable"):
            dropped.append({"id": model_id, "reason": entry.get("reason")})
            continue
        if entry["lane"] in ("codex", "dsh"):
            cooling = 0
        elif entry["lane"] == "gemini":
            resolved_model = entry.get("resolvedModel") or _resolve_gemini_model(
                entry.get("model") or "auto", entry.get("effort"))[0]
            cooling = cfg_mod.cooling(state, "gemini", resolved_model)
        else:
            cooling = cfg_mod.cooling(state, entry["provider"],
                                      None if entry["model"] is None else entry["model"])
        if cooling:
            dropped.append({"id": model_id,
                            "reason": f"cooling down for {cfg_mod.seconds_to_text(cooling)}"})
            continue
        links.append(entry)

    if strategy == "round-robin" and len(links) > 1:
        key = f"chain:{name}"
        selected = {}

        def advance(current, selected=selected, links=links):
            # Read, choose and increment inside one locked transaction: two
            # concurrent planners must never both read the same cursor.
            cursor = cfg_mod.rotation(current, key)
            index = min(cursor["index"], len(links) - 1)
            selected["index"] = index
            used = cursor["used"] + 1
            if used >= max(1, sticky):
                cfg_mod.set_rotation(current, key, (index + 1) % len(links), 0)
            else:
                cfg_mod.set_rotation(current, key, index, used)

        cfg_mod.mutate(project, advance)
        index = selected.get("index", 0)
        links = links[index:] + links[:index]
    elif strategy in ("smart", "pace"):
        quota = quota_snapshot(cfg, state, project, read=read_quota)
        remaining = quota.get("remaining")

        def key(entry, index):
            health = _health_rank(state, entry)
            headroom = _budget_rank(cfg, state, entry)
            pace = 0.0
            if entry["lane"] == "codex" and isinstance(remaining, (int, float)):
                hours = quota.get("hours_left")
                pace = remaining / hours if isinstance(hours, (int, float)) and hours > 0 \
                    else remaining / 100.0
            return (-health, -headroom, -pace if strategy == "pace" else 0, index)

        links = [entry for _, entry in sorted(enumerate(links), key=lambda pair: key(*pair))]

    return {
        "name": name,
        "strategy": strategy,
        "links": links,
        "dropped": dropped,
    }

#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Unified model access and management for the multi-model coordination skill.

    python scripts/models.py init                       # per-project config
    python scripts/models.py providers --search deep    # what could be plugged in
    python scripts/models.py add deepseek               # configure a provider
    python scripts/models.py key set deepseek           # secret -> 0600 store (stdin)
    python scripts/models.py discover deepseek          # live model listing
    python scripts/models.py list                       # catalog + availability
    python scripts/models.py use review codex:gpt-6.2-sol   # switch within the allowed lane
    python scripts/models.py route --role review --producer deepseek/deepseek-v4-pro
    python scripts/models.py call --chain review --prompt-file brief.md --output out.md
    python scripts/models.py health | budget | doctor

The three protected lanes are not reimplemented here, on purpose:

    codex:<slug>  ->  delegates to scripts/run_gpt.py (the one GPT call path)
    dsh:<slug>    ->  refused: the lead session *is* the dsh model, and a second
                      caller spawned by a script would be unmanaged and unrecorded
    gemini:<slug> ->  delegates to scripts/run_gemini.py (the local Antigravity path)

Everything else is additive. With no ``_work/models/config.json`` the defaults follow
the v3.4.0 identity: DeepSeek plans and supervises; GPT reviews the plan and produced
code; Gemini produces and tests; DeepSeek contributes specialist development/integration;
the human retains final approval.

Exit codes: 0 ok, 1 failure, 2 misuse or unavailable, 3 no usable candidate,
4 request-scoped defect (do not fall back), 5 every link of the chain failed.
"""
import argparse
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import model_config as cfg_mod  # noqa: E402
import gate_common as common  # noqa: E402
import model_http  # noqa: E402
import model_registry as registry  # noqa: E402
import model_route  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SKILL_VERSION = "2.1.0"

#: Failures that must move to the next link instead of retrying the same one.
#: Retrying a 429 or an auth refusal spends a call to learn the same thing.
NO_INLINE_RETRY = {"rate_limit", "auth", "billing", "permission", "model_missing",
                   "endpoint_missing", "invalid_request"}


# --------------------------------------------------------------------------- helpers
def emit(text=""):
    print(text)


def warn(text):
    print(f"[WARN] {text}", file=sys.stderr)


def fail(text, code=1):
    print(f"[FAIL] {text}", file=sys.stderr)
    return code


def project_of(args):
    return os.path.abspath(getattr(args, "project", ".") or ".")


def load(args):
    return cfg_mod.load_config(project_of(args))


def _read_raw(path):
    data, err = cfg_mod.read_json(path)
    if err:
        raise cfg_mod.ConfigError(err)
    return data if isinstance(data, dict) else {}


def _save_raw(path, data):
    data.setdefault("version", 1)
    cfg_mod.atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _scope_path(args, kind="config"):
    if args.scope == "user":
        return cfg_mod.user_paths()[kind]
    return cfg_mod.paths(project_of(args))[kind]


def _setting(pid, cfg):
    return (cfg.get("providers") or {}).get(pid) or {}


def _record(pid, cfg):
    return model_route.provider_record(pid, cfg)


def _json(args):
    return bool(getattr(args, "json", False))


def _table(rows, headers):
    widths = [len(h) for h in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(str(cell)))
    line = "  ".join(h.ljust(widths[index]) for index, h in enumerate(headers))
    emit(line)
    emit("  ".join("-" * width for width in widths))
    for row in rows:
        emit("  ".join(str(cell).ljust(widths[index]) for index, cell in enumerate(row)))


def _parse_csv(values):
    out = []
    for value in values or []:
        for part in str(value).split(","):
            part = part.strip()
            if part:
                out.append(part)
    return out


def _needs_from_args(args):
    needs = {}
    for need in _parse_csv(args.needs):
        if need == "vision":
            needs["vision"] = True
        elif need.startswith("min-context="):
            needs["minContext"] = int(need.split("=", 1)[1])
        elif need.startswith("context="):
            needs["minContext"] = int(need.split("=", 1)[1])
        elif need == "reasoning":
            needs["reasoning"] = True
        else:
            raise cfg_mod.ConfigError(f"unknown --needs value {need!r} "
                                      f"(vision, reasoning, min-context=NNN)")
    return needs


def _lanes_report(cfg):
    out = {}
    for lane in ("codex", "dsh", "gemini"):
        lane_cfg = (cfg.get("lanes") or {}).get(lane) or {}
        out[lane] = {"enabled": lane_cfg.get("enabled") is not False,
                     "models": lane_cfg.get("models") or ["auto"]}
    return out


def _codex_path():
    base = os.path.join(os.environ.get("LOCALAPPDATA", ""), "OpenAI", "Codex", "bin")
    hits = []
    if os.path.isdir(base):
        for name in os.listdir(base):
            candidate = os.path.join(base, name, "codex.exe")
            if os.path.isfile(candidate):
                hits.append(candidate)
    return max(hits, key=os.path.getmtime) if hits else None


# --------------------------------------------------------------------------- init
def cmd_init(args):
    path, created = cfg_mod.write_default_config(project_of(args), force=args.force)
    emit(f"{'created' if created else 'kept'}  {path}")
    models_dir = cfg_mod.paths(project_of(args))["models_dir"]
    if args.with_local:
        cfg, _ = load(args)
        project = project_of(args)
        added = []
        for pid, probe in (("ollama", ("127.0.0.1", 11434)),
                           ("lmstudio", ("127.0.0.1", 1234))):
            try:
                with socket.create_connection(probe, timeout=1):
                    pass
            except OSError:
                continue
            raw = _read_raw(cfg_mod.paths(project)["config"])
            raw.setdefault("providers", {})[pid] = {"enabled": True}
            _save_raw(cfg_mod.paths(project)["config"], raw)
            added.append(pid)
        if added:
            emit(f"local providers detected and enabled: {', '.join(added)} "
                 f"(run `models.py discover <id>`)")
        else:
            emit("no local provider answered on 11434/1234; nothing enabled")
    emit(f"model state: {models_dir}")
    if created:
        emit("next: `models.py providers` -> `models.py add <provider>` -> "
             "`models.py key set <provider>` -> `models.py discover <provider>`")
    return 0


# --------------------------------------------------------------------------- providers
def cmd_providers(args):
    cfg, meta = load(args)
    configured = cfg.get("providers") or {}
    rows = []
    for record in registry.providers(category=args.category, format=args.format,
                                     auth_kind=args.auth, search=args.search):
        setting = configured.get(record["id"]) or {}
        if args.configured and not setting:
            continue
        status = []
        if setting.get("enabled") is False:
            status.append("disabled")
        elif setting:
            status.append("configured")
        if registry.undrivable(record):
            status.append("not drivable")
        rows.append([
            record["id"], record.get("category"), record.get("format"),
            (record.get("auth") or {}).get("kind"),
            len(record.get("models") or []),
            "/".join(status) or "-",
        ])
    if _json(args):
        emit(json.dumps([dict(zip(
            ["id", "category", "format", "authKind", "modelCount", "status"], row))
            for row in rows], ensure_ascii=False, indent=2))
        return 0
    emit(f"registry: {len(registry.providers())} providers "
         f"(vendored; see assets/providers.registry.json)")
    if rows:
        _table(rows, ["id", "category", "format", "auth", "models", "state"])
    else:
        emit("no provider matched")
    if meta["warnings"]:
        emit("")
        for warning in meta["warnings"]:
            warn(warning)
    return 0


def _write_provider(args, pid, setting, scope):
    path = _scope_path(args, "config")
    raw = _read_raw(path)
    providers = raw.setdefault("providers", {})
    previous = providers.get(pid) if isinstance(providers.get(pid), dict) else {}
    merged = dict(previous)
    merged.update({k: v for k, v in setting.items() if v is not None})
    merged["enabled"] = bool(setting.get("enabled", True)) and \
        not getattr(args, "no_enable", False)
    providers[pid] = merged
    _save_raw(path, raw)
    return path


def cmd_add(args):
    cfg, _ = load(args)
    pid = args.provider.strip()
    record = registry.provider(pid)
    if record is None:
        return fail(f"unknown provider {pid!r}; `models.py providers --search {pid}` "
                    f"shows the registry, or use `models.py add-custom`", 2)
    setting = {"enabled": True}
    if args.models:
        setting["models"] = _parse_csv(args.models)
    if args.base_url:
        setting["baseUrl"] = args.base_url
    if args.format:
        if args.format not in registry.FORMATS:
            return fail(f"unknown format {args.format!r}", 2)
        setting["format"] = args.format
    if args.api_key_env:
        setting["apiKeyEnv"] = args.api_key_env
    path = _write_provider(args, pid, setting, args.scope)
    emit(f"configured {pid} -> {path}")
    _log_change(project_of(args), f"add {pid}")
    kind = (record.get("auth") or {}).get("kind")
    if kind in ("apiKey", "token"):
        env_name = args.api_key_env or (record.get("auth") or {}).get("env")
        emit(f"credential: `models.py key set {pid}` (stdin) or set {env_name}")
    else:
        emit("credential: none required")
    blocked = registry.undrivable(record)
    if blocked:
        warn(blocked)
    emit(f"next: `models.py discover {pid}` then `models.py list`")
    return 0


def cmd_add_custom(args):
    pid = args.id.strip()
    if not pid or "/" in pid or ":" in pid:
        return fail("custom provider id must be non-empty and contain neither '/' nor ':'", 2)
    if registry.provider(pid) is not None:
        return fail(f"{pid!r} is already a registry provider; use `models.py add {pid}`", 2)
    if not args.base_url:
        return fail("--base-url is required for a custom provider", 2)
    fmt = args.format or "openai-chat"
    if fmt not in registry.FORMATS:
        return fail(f"unknown format {fmt!r}", 2)
    setting = {
        "enabled": True,
        "name": args.name or pid,
        "baseUrl": args.base_url.rstrip("/"),
        "format": fmt,
        "auth": {"kind": args.auth},
        "models": _parse_csv(args.models),
        "local": args.local,
    }
    if args.models_url:
        setting["modelsUrl"] = args.models_url
    if args.chat_url:
        setting["chatUrl"] = args.chat_url
    if args.chat_path:
        setting["chatPath"] = args.chat_path
    if args.api_key_env:
        setting["apiKeyEnv"] = args.api_key_env
    path = _write_provider(args, pid, setting, args.scope)
    emit(f"configured custom provider {pid} ({fmt}) -> {path}")
    _log_change(project_of(args), f"add-custom {pid} ({fmt})")
    if args.auth in ("apiKey", "token"):
        emit(f"credential: `models.py key set {pid}` (stdin)")
    emit(f"next: `models.py discover {pid}` (or set `models` explicitly) then "
         f"`models.py test {pid}`")
    return 0


def cmd_enable(args):
    return _toggle(args, enabled=args.enable)


def _toggle(args, enabled):
    cfg, _ = load(args)
    pid = args.provider.strip()
    if pid not in (cfg.get("providers") or {}):
        return fail(f"{pid!r} is not configured in this project", 2)
    raw = _read_raw(_scope_path(args, "config"))
    raw.setdefault("providers", {}).setdefault(pid, {})["enabled"] = enabled
    _save_raw(_scope_path(args, "config"), raw)
    emit(f"{pid}: {'enabled' if enabled else 'disabled'}")
    return 0


def cmd_remove(args):
    cfg, _ = load(args)
    pid = args.provider.strip()
    if pid not in (cfg.get("providers") or {}):
        return fail(f"{pid!r} is not configured in this project", 2)
    raw = _read_raw(_scope_path(args, "config"))
    (raw.get("providers") or {}).pop(pid, None)
    _save_raw(_scope_path(args, "config"), raw)
    emit(f"removed provider config: {pid}")
    _log_change(project_of(args), f"remove {pid}")
    if args.purge_key:
        path = _scope_path(args, "credentials")
        data = _read_raw(path)
        if (data.get("providers") or {}).pop(pid, None) is not None:
            _save_raw(path, data)
            emit(f"removed stored credential for {pid}")
    else:
        emit(f"stored credential kept; `models.py key clear {pid}` removes it")
    return 0


# --------------------------------------------------------------------------- keys
def _clear_auth_cooldown(project, pid):
    """A rotated credential invalidates the old auth/billing cooldown.

    Without this, fixing a key leaves the provider unusable for hours and the
    only advice is "wait" — the recovery path the checklist asks for.
    """
    def clear(state):
        row = (state.get("providers") or {}).get(pid) or {}
        if row.get("kind") in ("auth", "billing", "permission"):
            row.update({"status": "unknown", "until": None, "kind": None,
                        "reason": "credential rotated or account re-authenticated"})
            state.setdefault("providers", {})[pid] = row

    cfg_mod.mutate(project, clear)


def cmd_key(args):
    cfg, _ = load(args)
    pid = args.provider.strip()
    record = _record(pid, cfg)
    if record is None:
        return fail(f"unknown provider {pid!r}", 2)
    if args.key_command == "set":
        if args.from_env:
            secret = os.environ.get(args.from_env, "").strip()
            if not secret:
                return fail(f"environment variable {args.from_env} is unset or empty", 2)
        else:
            if sys.stdin.isatty():
                emit(f"paste the credential for {pid}, then Enter (input is not echoed "
                     f"by the shell? use --from-env to be safe)")
            secret = sys.stdin.readline().strip()
        if not secret:
            return fail("no credential received on stdin", 2)
        path = cfg_mod.set_key(pid, secret, project_of(args), scope=args.scope)
        emit(f"stored {pid} credential in {path}")
        emit(f"fingerprint: {cfg_mod.fingerprint(secret)} (the value is never printed)")
        acl = cfg_mod.acl_status(path)
        if not acl["ok"]:
            warn(f"could not confirm that the credential file is private "
                 f"({acl['detail']}); `models.py doctor` reports the effective ACL")
        _clear_auth_cooldown(project_of(args), pid)
        return 0
    if args.key_command == "clear":
        path = cfg_mod.set_key(pid, None, project_of(args), scope=args.scope)
        emit(f"cleared {pid} credential in {path}")
        return 0
    # status
    setting = _setting(pid, cfg)
    status = cfg_mod.key_status(pid, record, setting, project_of(args))
    if _json(args):
        emit(json.dumps(status, ensure_ascii=False, indent=2))
        return 0
    if status["error"]:
        emit(f"{pid}: credential error: {cfg_mod.redact(status['error'], [])}")
        return 1
    if status["hasKey"] and status.get("minted"):
        label = "key present " + str(status["fingerprint"])
    elif status["hasKey"]:
        label = "credential declared (minted by its command on use)"
    else:
        label = "no key"
    emit(f"{pid}: {label} (source {status['source'] or 'none'})")
    return 0


# --------------------------------------------------------------------------- accounts
def _account_setting(pid, cfg):
    return (_setting(pid, cfg).get("account") or {})


def _run_account_command(argv, timeout, capture):
    """Run one vendor login/logout/status command without a shell.

    The login itself belongs to the vendor client (browser OAuth, device code,
    whatever it needs); this skill only launches it and records the outcome. It
    never sees or stores the password, and a token it later needs is minted by
    the configured `credential` command.
    """
    if not (isinstance(argv, list) and argv and all(isinstance(a, str) for a in argv)):
        return None, "no argv configured (expected a list of strings)"
    try:
        done = subprocess.run(argv, shell=False, capture_output=capture, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"could not run {argv[0]}: {exc}"
    if capture:
        return done, None
    return done, None


def cmd_account(args):
    cfg, _ = load(args)
    project = project_of(args)
    if args.account_command == "list":
        rows = []
        for pid, setting in (cfg.get("providers") or {}).items():
            account = (setting or {}).get("account") or {}
            if not isinstance(account, dict) or not account:
                continue
            state = cfg_mod.load_state(project)
            row = (state.get("providers", {}).get(pid) or {}).get("account") or {}
            rows.append([pid, "yes" if row.get("loggedIn") else "no",
                         row.get("at") or "-", "configured"])
        if _json(args):
            emit(json.dumps(rows, ensure_ascii=False, indent=2))
        elif rows:
            _table(rows, ["provider", "logged in", "at", "account"])
        else:
            emit("no providers declare an `account` section; add loginArgv/"
                 "logoutArgv/statusArgv to one in _work/models/config.json")
        return 0

    pid = (args.provider or "").strip()
    record = _record(pid, cfg)
    if record is None:
        return fail(f"unknown provider {pid!r}", 2)
    account = _account_setting(pid, cfg)
    action = args.account_command
    argv = account.get(f"{action}Argv")
    if action == "login" and not argv:
        return fail(f"{pid} has no account.loginArgv; account login is delegated to "
                    f"the vendor CLI (for example [\"qoder\", \"login\"])", 2)
    if action == "logout" and not argv:
        return fail(f"{pid} has no account.logoutArgv", 2)

    timeout = int(account.get("timeoutSeconds") or 300)
    capture = action == "status"
    done, error = _run_account_command(argv, timeout, capture)
    if error:
        return fail(f"{pid}: {error}", 2)
    output = "" if not capture else ((done.stdout or "") + (done.stderr or "")).strip()
    key, _, _ = cfg_mod.api_key(record, _setting(pid, cfg), project, execute=True)
    safe = cfg_mod.redact(output, [key] if key else [])
    ok = done.returncode == 0

    def remember(state):
        row = state.setdefault("providers", {}).setdefault(pid, {})
        entry = row.get("account") or {}
        entry.update({"at": cfg_mod.iso(), "status": safe[:200] or None})
        if action == "login":
            entry["loggedIn"] = ok
        elif action == "logout":
            entry["loggedIn"] = False
        row["account"] = entry

    cfg_mod.mutate(project, remember)
    if action == "login" and ok:
        _clear_auth_cooldown(project, pid)
    if action == "logout" and ok:
        for scope in ("project", "user"):
            try:
                cfg_mod.set_key(pid, None, project, scope=scope)
            except OSError:
                pass
        emit(f"{pid}: logged out; the stored token was cleared")
        _log_change(project, f"account logout {pid}")
        return 0
    if capture:
        emit(f"{pid}: {'logged in' if ok else 'not logged in'}")
        if safe:
            emit(safe[:500])
    _log_change(project, f"account {action} {pid}")
    return 0 if ok else 1


# --------------------------------------------------------------------------- catalog
def _catalog_rows(entries, only_usable=False):
    rows = []
    for entry in entries:
        if only_usable and not entry.get("usable"):
            continue
        caps = entry.get("capabilities") or {}
        flags = ("V" if caps.get("vision") else "-") + ("R" if caps.get("reasoning") else "-")
        rows.append([
            entry["id"], entry["lane"], entry.get("format"), flags,
            caps.get("contextWindow"),
            "ok" if entry.get("usable") else "no",
            entry.get("source"),
            "" if entry.get("usable") else str(entry.get("reason") or "")[:60],
        ])
    return rows


def cmd_list(args):
    cfg, _ = load(args)
    state = cfg_mod.load_state(project_of(args))
    entries = model_route.catalog(cfg, state, project_of(args))
    if args.provider:
        entries = [e for e in entries if e["provider"] == args.provider]
    if _json(args):
        emit(json.dumps(entries, ensure_ascii=False, indent=2))
        return 0
    rows = _catalog_rows(entries, only_usable=args.usable)
    if rows:
        _table(rows, ["model", "lane", "format", "cap", "context", "usable", "source", "why"])
    else:
        emit("no models configured; `models.py init` then `models.py add <provider>`")
    return 0


def cmd_show(args):
    cfg, _ = load(args)
    state = cfg_mod.load_state(project_of(args))
    entries = model_route.catalog(cfg, state, project_of(args))
    entry = model_route.find(entries, args.model)
    if entry is None:
        return fail(f"{args.model!r} is not in this project's catalog; `models.py list`", 2)
    status = None
    if entry["lane"] == "http":
        record = _record(entry["provider"], cfg)
        status = cfg_mod.key_status(entry["provider"], record,
                                    _setting(entry["provider"], cfg),
                                    project_of(args))
    payload = dict(entry)
    if status:
        payload["credential"] = status
    if _json(args):
        emit(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    emit(f"model      {entry['id']}")
    emit(f"lane       {entry['lane']}  ({entry.get('format')})")
    emit(f"family     {entry['family']}")
    emit(f"capability vision={entry['capabilities'].get('vision')} "
         f"reasoning={entry['capabilities'].get('reasoning')} "
         f"context={entry['capabilities'].get('contextWindow')}")
    emit(f"usable     {'yes' if entry.get('usable') else 'no: ' + str(entry.get('reason'))}")
    if status:
        if status.get("minted"):
            label = "present " + str(status.get("fingerprint"))
        elif status.get("declared"):
            label = "declared (minted by its command on use)"
        else:
            label = "missing"
        emit(f"credential {label} (source {status.get('source') or 'none'})")
    return 0


# --------------------------------------------------------------------------- task team
TEAM_LOCAL_PORTS = (("ollama", "http://127.0.0.1:11434/v1"),
                    ("lmstudio", "http://127.0.0.1:1234/v1"),
                    ("llamacpp", "http://127.0.0.1:8080/v1"),
                    ("vllm", "http://127.0.0.1:8000/v1"))


def _team_scan(args, cfg, project):
    """Find agents that could join this task, without joining any of them."""
    state = model_state(project)
    entries = model_route.catalog(cfg, state, project)
    team = cfg_mod.load_team(project)
    candidates = []
    for entry in entries:
        if entry["lane"] != "http":
            continue
        health = cfg_mod.provider_health(state, entry["provider"])
        caps = entry.get("capabilities") or {}
        setting = _setting(entry["provider"], cfg)
        record = _record(entry["provider"], cfg)
        candidates.append({
            "id": entry["id"],
            "kind": "configured",
            "provider": entry["provider"],
            "model": entry["model"],
            "family": entry["family"],
            "familyKnown": entry.get("familyKnown", True),
            "vision": caps.get("vision") is True,
            "contextWindow": caps.get("contextWindow"),
            "maxOutput": caps.get("maxOutput"),
            "limits": setting.get("limits") or {},
            "usable": entry.get("usable"),
            "reason": entry.get("reason"),
            "inTeam": bool(team) and entry.get("inTeam"),
            "verified": health["status"] == "ok",
            "planning": entry.get("planning"),
            "fingerprint": _identity_hash(_identity(entry["provider"], entry["model"],
                                                    record, setting)) if record else None,
        })

    configured = set((cfg.get("providers") or {}).keys())
    local_urls = [] if args.no_local else list(TEAM_LOCAL_PORTS)
    for url in args.detect or []:
        local_urls.append((f"local_{len(local_urls)}", url))
    for pid, base in local_urls:
        if pid in configured:
            continue
        probe = {"id": pid, "name": pid, "category": "local", "format": "openai-chat",
                 "baseUrl": base, "modelsUrl": base.rstrip("/") + "/models",
                 "auth": {"kind": "none"}, "models": []}
        try:
            result = model_http.list_models(probe, None, None, timeout=args.timeout)
        except Exception:  # noqa: BLE001 - an absent local server is the normal case
            continue
        if not result.get("ok") or not result.get("ids"):
            continue
        for model_id in result["ids"]:
            candidates.append({
                "id": f"{pid}/{model_id}",
                "kind": "local",
                "provider": pid,
                "model": model_id,
                "family": registry.family(pid, probe, model_id),
                "familyKnown": True,
                "vision": False,
                "usable": True,
                "reason": None,
                "inTeam": False,
                "verified": True,
                "add": {"provider": pid, "baseUrl": base, "format": "openai-chat",
                        "auth": {"kind": "none"}, "models": result["ids"],
                        "modelsUrl": base.rstrip("/") + "/models"},
                "limits": {},
                "contextWindow": 131072,
                "maxOutput": 32768,
                "fingerprint": _identity_hash(_identity(
                    pid, model_id,
                    {"format": "openai-chat", "auth": {"kind": "none"},
                     "modelsUrl": base.rstrip("/") + "/models"},
                    {"baseUrl": base})),
            })

    for record in registry.providers():
        pid = record["id"]
        if pid in configured:
            continue
        env_name = (record.get("auth") or {}).get("env")
        if not env_name or not os.environ.get(env_name):
            continue
        models = [row.get("id") for row in (record.get("models") or [])][:8]
        if not models:
            continue
        for model_id in models:
            candidates.append({
                "id": f"{pid}/{model_id}",
                "kind": "env",
                "provider": pid,
                "model": model_id,
                "family": registry.family(pid, record, model_id),
                "familyKnown": True,
                "vision": False,
                "usable": True,
                "reason": None,
                "inTeam": False,
                "verified": False,
                "add": {"provider": pid, "baseUrl": record.get("baseUrl"),
                        "format": record.get("format") or "openai-chat",
                        "auth": record.get("auth") or {"kind": "none"},
                        "models": models,
                        "modelsUrl": record.get("modelsUrl"),
                        "chatUrl": record.get("chatUrl"),
                        "chatPath": record.get("chatPath")},
                "limits": {},
                "contextWindow": 131072,
                "maxOutput": 32768,
                "fingerprint": _identity_hash(_identity(
                    pid, model_id, record, {})),
            })
    return candidates


def model_state(project):
    return cfg_mod.load_state(project)


def _identity(provider_id, model_id, record, setting):
    """What the user actually approved: the resolved endpoints and wire.

    Hashing only the base URL was not enough: a `chatUrl`/`chatPath` override
    changes where the prompt goes without touching the base. Both the completion
    and listing endpoints are part of the identity.
    """
    record = record or {}
    base = (setting or {}).get("baseUrl")
    return {
        "provider": provider_id,
        "model": model_id,
        "baseUrl": registry.base_url(record, base),
        "completionUrl": registry.chat_url(record, base),
        "listingUrl": registry.models_url(record, base),
        "format": record.get("format"),
        "authKind": ((record.get("auth") or {}).get("kind")),
    }


def _identity_hash(identity):
    return hashlib.sha256(json.dumps(identity, sort_keys=True,
                                     ensure_ascii=True).encode("utf-8")).hexdigest()


def _current_identity(cfg, provider_id, model_id):
    record = _record(provider_id, cfg)
    if record is None:
        return None
    return _identity(provider_id, model_id, record, _setting(provider_id, cfg))


def _team_verify(pid, model_id, cfg, project, timeout):
    """Verify the exact model, not merely the provider.

    A listing that answers proves the key; it does not prove that the approved
    model exists there. Returns (True|False|None, message); None means the
    provider publishes no listing, so verification needs a paid probe.
    """
    record, key, error = _resolve_key_for(pid, cfg, project)
    if error:
        return False, error
    setting = _setting(pid, cfg)
    return _verify_record(pid, model_id, record, setting, project, timeout)


def _verify_record(provider_id, model_id, record, setting, project, timeout):
    key, _source, error = cfg_mod.api_key(record, setting, project)
    if error:
        return False, error
    result = model_http.list_models(_listing_record(record, setting), key,
                                    setting.get("baseUrl"), timeout=timeout)
    message = cfg_mod.redact(result["message"], [key] if key else [])
    if not result.get("ok") and result.get("ids") is None:
        return None, message  # no listing: cannot verify without spending a call
    if not result.get("ok"):
        return False, message
    ids = result.get("ids") or []
    if model_id not in ids:
        return False, f"{model_id} is not in the provider's listing"
    return True, message


def cmd_team(args):
    cfg, _ = load(args)
    project = project_of(args)
    action = args.team_command

    if action == "scan":
        candidates = _team_scan(args, cfg, project)
        cfg_mod.save_team_scan(candidates, project)
        team = cfg_mod.load_team(project)
        if _json(args):
            emit(json.dumps({"team": team, "candidates": candidates,
                             "at": cfg_mod.iso()}, ensure_ascii=False, indent=2))
            return 0
        rows = []
        for candidate in candidates:
            status = ("in team" if candidate["inTeam"] else
                      "available" if candidate["usable"] else
                      "unusable")
            limits = candidate.get("limits") or {}
            limit_text = ",".join(f"{k}={v}" for k, v in limits.items()) or "-"
            planning = candidate.get("planning") or {}
            plan_text = (f"{planning.get('reasoning')}/{planning.get('design')}/"
                         f"{planning.get('agentic')}/{planning.get('coding')}"
                         if planning else "-")
            rows.append([candidate["id"], candidate["kind"], candidate["family"],
                         "V" if candidate["vision"] else "-",
                         candidate.get("contextWindow") or "-",
                         limit_text, plan_text,
                         "verified" if candidate["verified"] else "unverified",
                         status, str(candidate.get("reason") or "")[:40]])
        if rows:
            _table(rows, ["candidate", "kind", "family", "V", "ctx", "limits",
                          "plan r/d/a/c", "health", "state", "note"])
        else:
            emit("no candidate found: configure a provider, start a local server, or "
                 "export a provider API key")
        emit("")
        emit("Ask the user which candidates may join this task, then run:")
        emit("  models.py team add <id...>      # approved")
        emit("  models.py team decline <id...>  # declined")
        return 0

    if action == "show":
        team = cfg_mod.load_team(project)
        if _json(args):
            emit(json.dumps(team, ensure_ascii=False, indent=2))
            return 0
        if team is None:
            emit("no task team formed: every configured HTTP provider currently takes "
                 "part (backward-compatible mode)")
            return 0
        emit("task team:")
        for entry_id, row in sorted((team.get("added") or {}).items()):
            emit(f"  + {entry_id}  ({row.get('source', '?')}, "
                 f"{'verified' if row.get('verified') else 'unverified'})")
        for entry_id, row in sorted((team.get("declined") or {}).items()):
            emit(f"  - {entry_id}  (declined)")
        return 0

    if action == "clear":
        path = cfg_mod.paths(project)["team"]
        for target in (path, cfg_mod.paths(project)["team_scan"]):
            try:
                os.remove(target)
            except FileNotFoundError:
                pass
        emit("task team cleared: configured providers take part again "
             "(backward-compatible mode)")
        return 0

    targets = [t.strip() for t in (args.targets or []) if t.strip()]
    if not targets:
        return fail("team add/decline needs at least one candidate id", 2)
    scanned = {row["id"]: row for row in cfg_mod.load_team_scan(project)}
    entries = model_route.catalog(cfg, model_state(project), project)

    if action == "add":
        expanded = []
        for target in targets:
            if "/" not in target and target in (cfg.get("providers") or {}):
                provider_entries = [entry["id"] for entry in entries
                                    if entry["provider"] == target]
                expanded.extend(provider_entries or [target])
            else:
                expanded.append(target)
        targets = expanded

    if action == "decline":
        def decline(team):
            for target in targets:
                team.setdefault("declined", {})[target] = {"at": cfg_mod.iso()}
                team.setdefault("added", {}).pop(target, None)
        cfg_mod.update_team(project, decline)
        emit(f"declined for this task: {', '.join(targets)}")
        _log_change(project, f"team decline {', '.join(targets)}")
        return 0

    added, refused = [], []
    for target in targets:
        provider_id = target if "/" not in target else target.split("/", 1)[0]
        entry = model_route.find(entries, target)
        candidate = scanned.get(target)
        if candidate is None:
            refused.append((target, "not in the last scan; run `models.py team scan` and "
                                    "ask the user again"))
            continue
        if entry is not None and entry.get("protectedFamily") and \
                not entry.get("allowProtectedFamily"):
            refused.append((target, "protected family over HTTP; set "
                                    "allowProtectedFamily deliberately"))
            continue
        add_spec = candidate.get("add")
        spec_setting = {"baseUrl": (add_spec or {}).get("baseUrl"),
                        "modelsUrl": (add_spec or {}).get("modelsUrl"),
                        "chatUrl": (add_spec or {}).get("chatUrl"),
                        "chatPath": (add_spec or {}).get("chatPath"),
                        "allowProtectedFamily": (add_spec or {}).get("allowProtectedFamily")}
        spec_record = {"id": provider_id, "name": provider_id, "category": "custom",
                       "format": (add_spec or {}).get("format"),
                       "auth": (add_spec or {}).get("auth"),
                       "baseUrl": (add_spec or {}).get("baseUrl"),
                       "modelsUrl": (add_spec or {}).get("modelsUrl"),
                       "chatUrl": (add_spec or {}).get("chatUrl"),
                       "chatPath": (add_spec or {}).get("chatPath")}
        if add_spec:
            spec_family = registry.family_info(provider_id, spec_record,
                                               candidate["model"])["family"]
            if spec_family in ("openai", "deepseek") and \
                    not spec_setting.get("allowProtectedFamily"):
                refused.append((target, f"protected family {spec_family!r} over HTTP; "
                                        f"set allowProtectedFamily deliberately"))
                continue

        expected = candidate.get("fingerprint")
        if not isinstance(expected, str) or len(expected) != 64:
            refused.append((target, "the scan cache has no usable fingerprint; run "
                                    "`models.py team scan` again and ask the user"))
            continue
        current = _current_identity(cfg, provider_id, candidate["model"])
        if current is None:
            current = _identity(provider_id, candidate["model"], spec_record,
                                spec_setting)
        if _identity_hash(current) != expected:
            refused.append((target, "the provider configuration changed since the last "
                                    "scan; rescan and ask the user again"))
            continue

        if add_spec and provider_id not in (cfg.get("providers") or {}):
            # Verify against a transient record BEFORE persisting anything: a failed
            # add must not leave a configured-but-unapproved provider behind.
            verify, message = _verify_record(provider_id, candidate["model"],
                                             spec_record, spec_setting, project,
                                             args.timeout)
            if verify is False:
                refused.append((target, message))
                continue
            if verify is None and not args.allow_unverified:
                refused.append((target, f"{message}; run `models.py test {provider_id} "
                                        f"--generate` first, or pass --allow-unverified"))
                continue
            setting = {"enabled": True, "baseUrl": add_spec.get("baseUrl"),
                       "format": add_spec.get("format"), "auth": add_spec.get("auth"),
                       "models": add_spec.get("models"),
                       "modelsUrl": add_spec.get("modelsUrl"),
                       "chatUrl": add_spec.get("chatUrl"),
                       "chatPath": add_spec.get("chatPath")}
            _write_provider(args, provider_id, setting, args.scope)
            cfg, _ = load(args)
            emit(f"configured {provider_id} from the scan")
            current = _current_identity(cfg, provider_id, candidate["model"])
            if current is None or _identity_hash(current) != expected:
                refused.append((target, "the configured provider does not match the "
                                        "approved scan; inspect _work/models/config.json"))
                continue
        else:
            verify, message = _team_verify(provider_id, candidate["model"], cfg, project,
                                           args.timeout)
            if verify is False:
                refused.append((target, message))
                continue
            if verify is None and not args.allow_unverified:
                refused.append((target, f"{message}; run `models.py test {provider_id} "
                                        f"--generate` first, or pass --allow-unverified"))
                continue
        verified = bool(verify)

        def add(team, target=target, provider_id=provider_id, verified=verified):
            team.setdefault("added", {})[target] = {
                "at": cfg_mod.iso(),
                "source": candidate.get("kind", "configured"),
                "verified": verified,
                "provider": provider_id,
                "fingerprint": expected,
            }
            team.setdefault("declined", {}).pop(target, None)

        cfg_mod.update_team(project, add)
        if verified:
            cfg_mod.mutate(project, lambda state, pid=provider_id, msg=message:
                           cfg_mod.mark_probe(state, pid, True, msg))
        added.append((target, verified, message))

    for target, verified, message in added:
        emit(f"added {target}  ({'verified' if verified else 'unverified'}; {message})")
    for target, why in refused:
        emit(f"refused {target}: {why}")
    if added:
        _log_change(project, f"team add {', '.join(t for t, _, _ in added)}")
        emit("")
        emit("Only the approved candidates now take part; `models.py team show` lists "
             "the team, `team clear` restores the all-configured mode.")
    return 0 if not refused else 1


# --------------------------------------------------------------------------- discovery / probes
def _resolve_key_for(pid, cfg, project):
    record = _record(pid, cfg)
    if record is None:
        return None, None, f"unknown provider {pid!r}"
    setting = _setting(pid, cfg)
    key, source, error = cfg_mod.api_key(record, setting, project)
    kind = (record.get("auth") or {}).get("kind")
    if error:
        return record, None, error
    if kind in ("apiKey", "token") and not key:
        env = (record.get("auth") or {}).get("env")
        return record, None, (f"no credential for {pid}: `models.py key set {pid}` "
                              f"or set {env}" if env else
                              f"no credential for {pid}: `models.py key set {pid}`")
    return record, key, None


def _resolve_key(pid, cfg, args):
    return _resolve_key_for(pid, cfg, project_of(args))


def _listing_record(record, setting):
    """Where a live listing is read from.

    A vendored provider without a declared listing gets none 鈥?a guessed URL is
    worse than no URL. A *custom* OpenAI-compatible endpoint is different: the
    user created the row, `GET <base>/models` is the de-facto contract, and
    `discover` is an explicit action, so deriving it is not a silent guess.
    """
    if registry.models_url(record, setting.get("baseUrl")):
        return record
    if record.get("category") == "custom" and record.get("format") == "openai-chat":
        base = registry.base_url(record, setting.get("baseUrl"))
        if base:
            return dict(record, modelsUrl=base.rstrip("/") + "/models")
    return record


def cmd_discover(args):
    cfg, _ = load(args)
    project = project_of(args)
    pid = args.provider.strip()
    record, key, error = _resolve_key(pid, cfg, args)
    if error:
        return fail(error, 2)
    setting = _setting(pid, cfg)
    result = model_http.list_models(_listing_record(record, setting), key,
                                    setting.get("baseUrl"), timeout=args.timeout)
    message = cfg_mod.redact(result["message"], [key] if key else [])
    secrets = [key] if key else []
    # Listing ids are provider-controlled data: a broken or hostile endpoint can
    # echo the Authorization value as a "model id". Treat them as tainted too.
    ids = [cfg_mod.redact(str(model_id), secrets) for model_id in (result["ids"] or [])]
    if result["ok"]:
        def remember(state):
            cfg_mod.mark_probe(state, pid, True, message, len(ids))
            cfg_mod.set_discovered(state, pid, ids)

        cfg_mod.mutate(project, remember)
        emit(f"{pid}: {message}")
        for model_id in ids:
            emit(f"  {model_id}")
        return 0

    def remember(state):
        cfg_mod.mark_probe(state, pid, False, message)

    cfg_mod.mutate(project, remember)
    return fail(f"{pid}: {message}", 1)


def cmd_test(args):
    cfg, _ = load(args)
    project = project_of(args)
    state = cfg_mod.load_state(project)
    target = args.target.strip()
    entries = model_route.catalog(cfg, state, project)
    entry = model_route.find(entries, target)
    if entry is not None:
        if entry["lane"] == "dsh":
            emit("dsh lane: the lead session is the process running this command; "
                 "no separate probe exists and none is needed")
            return 0
        if entry["lane"] == "codex":
            return _codex_probe(args, project)
        if entry["lane"] == "gemini":
            return _gemini_probe(args, project)
        if entry.get("protectedFamily") and not entry.get("allowProtectedFamily"):
            # A probe is still a call: `test --generate` must not become the
            # protected-family bypass that `call` refuses.
            return fail(f"{target!r} is a protected-family row over HTTP; set "
                        f"allowProtectedFamily on its provider if that is deliberate "
                        f"({entry.get('reason')})", 2)
        if not entry.get("usable") and "protected family" in str(entry.get("reason")):
            return fail(f"{target!r} is not usable: {entry.get('reason')}", 2)
        if entry.get("inTeam") is False:
            # A probe contacts the provider and writes health; an unapproved agent
            # must not be touched before the user adds it.
            return fail(f"{target!r} is not in this task's team; ask the user, then "
                        f"`models.py team add {target}` first", 2)
        pid = entry["provider"]
        model_id = entry["model"]
    elif target in (cfg.get("providers") or {}) or registry.provider(target):
        team = cfg_mod.load_team(project)
        approved = [row for row in entries
                    if row["provider"] == target and row.get("inTeam") is not False]
        if team is not None and not approved:
            return fail(f"{target!r} has no approved model in this task's team; ask the "
                        f"user and `models.py team add <id>` first", 2)
        pid, model_id = target, (approved[0]["model"] if approved else None)
    else:
        return fail(f"{target!r} is neither a catalog model nor a configured provider", 2)

    record, key, error = _resolve_key(pid, cfg, args)
    if error:
        return fail(error, 2)
    setting = _setting(pid, cfg)
    result = model_http.list_models(_listing_record(record, setting), key,
                                    setting.get("baseUrl"), timeout=args.timeout)
    message = cfg_mod.redact(result["message"], [key] if key else [])

    def probe(state):
        cfg_mod.mark_probe(state, pid, result["ok"], message,
                           len(result["ids"]) if result["ids"] is not None else None)

    cfg_mod.mutate(project, probe)
    state = cfg_mod.load_state(project)
    emit(f"{pid}: {'ok' if result['ok'] else 'failed'}: {message}")
    if not result["ok"] and not args.generate:
        emit("hint: `--generate` spends one small completion, which is the only way "
             "to verify a provider that publishes no model listing")
    if not result["ok"] and result["ids"] is None and args.generate:
        if not model_id:
            candidates = ([m for m in (setting.get("models") or []) if str(m).strip()]
                          or cfg_mod.discovered_models(state, pid)
                          or [row.get("id") for row in (record.get("models") or [])])
            model_id = next((m for m in candidates if m), None)
        if not model_id:
            return fail("no model id to generate with; pass a model id as the target", 2)
        # A provider-level target must not become a bypass: resolve the exact model
        # row and apply the same eligibility rules as a direct call.
        target_entry = model_route.find(entries, f"{pid}/{model_id}")
        if target_entry is None:
            return fail(f"{pid}/{model_id} is not in the catalog; run `models.py list`", 2)
        if target_entry.get("protectedFamily") and not target_entry.get(
                "allowProtectedFamily"):
            return fail(f"{pid}/{model_id} is a protected-family row over HTTP; set "
                        f"allowProtectedFamily deliberately to probe it", 2)
        if not target_entry.get("usable"):
            reason = str(target_entry.get("reason") or "")
            code = 3 if ("limit reached" in reason or "cooling" in reason) else 2
            return fail(f"{pid}/{model_id} is not usable: {reason}", code)
        try:
            answer = model_http.chat(record, model_id, "Reply with the single word OK.",
                                     api_key=key, base_override=setting.get("baseUrl"),
                                     max_output=16, timeout=args.timeout)
        except model_http.CallFailure as exc:
            return fail(f"{pid}: generation failed ({exc.kind}): "
                        f"{cfg_mod.redact(exc.message, [key] if key else [])}", 1)
        shown = cfg_mod.redact(answer["text"][:80], [key] if key else [])
        emit(f"{pid}: generation ok ({model_id}): {shown!r}")

        def generated(state):
            cfg_mod.mark_probe(state, pid, True,
                               f"generation answered with {model_id}", 1)

        cfg_mod.mutate(project, generated)
        return 0
    return 0 if result["ok"] else 1


def _codex_probe(args, project):
    """Connectivity probe for the codex lane — through the runner, never direct.

    A direct `codex exec` here used to be a second GPT call path. `run_gpt.py
    --probe` already owns that shape (ephemeral, no history, recorded), so the
    skill keeps exactly one way to reach GPT.
    """
    run_gpt = os.environ.get("COORD_RUN_GPT") or os.path.join(HERE, "run_gpt.py")
    if not os.path.isfile(run_gpt):
        return fail(f"runner missing: {run_gpt}", 2)
    cmd = [sys.executable, run_gpt, "--cd", project, "--probe", "--no-ledger",
           "--timeout", str(args.timeout), "ok"]
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=args.timeout + 60)
    except subprocess.TimeoutExpired:
        return fail(f"codex probe timed out after {args.timeout}s", 1)
    record = None
    for line in reversed((done.stdout or "").strip().splitlines()):
        if line.strip().startswith("{"):
            try:
                record = json.loads(line)
                break
            except ValueError:
                continue
    answer = str((record or {}).get("final_message") or "").strip().lower()
    good = done.returncode == 0 and answer.rstrip(".!") == "ok"
    emit(f"codex lane: {'ok' if good else 'failed'} (exit={done.returncode})")
    if not good:
        tail = (done.stderr or "").strip().splitlines()
        emit(f"  {tail[-1][:200] if tail else 'no runner output'}")
    return 0 if good else 1


def _gemini_probe(args, project):
    run_gemini = os.environ.get("COORD_RUN_GEMINI") or os.path.join(HERE, "run_gemini.py")
    if not os.path.isfile(run_gemini):
        return fail(f"runner missing: {run_gemini}", 2)
    cmd = [sys.executable, run_gemini, "--cd", project, "--probe", "--no-ledger",
           "--timeout", str(args.timeout), "--prompt", "ok"]
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=args.timeout + 60)
    except subprocess.TimeoutExpired:
        return fail(f"gemini probe timed out after {args.timeout}s", 1)
    record = None
    for line in reversed((done.stdout or "").strip().splitlines()):
        if line.strip().startswith("{"):
            try:
                record = json.loads(line)
                break
            except ValueError:
                continue
    answer = str((record or {}).get("final_message") or "").strip().lower()
    good = done.returncode == 0 and bool(answer)
    emit(f"gemini lane: {'ok' if good else 'failed'} (exit={done.returncode})")
    if not good:
        tail = (done.stderr or "").strip().splitlines()
        emit(f"  {tail[-1][:200] if tail else 'no runner output'}")
    return 0 if good else 1


# --------------------------------------------------------------------------- roles and routing
def cmd_use(args):
    cfg, _ = load(args)
    role = args.role.strip()
    if role not in model_route.ROLE_NAMES:
        return fail(f"unknown role {role!r} (known: {', '.join(model_route.ROLE_NAMES)})", 2)
    model = args.model.strip()
    if model != "auto" and not model_route.cfg_mod.role_lane_allowed(role, model.split(":", 1)[0]):
        allowed = model_route.cfg_mod.ROLE_LANES.get(role) or ()
        return fail(f"policy_denied: role {role!r} is restricted to lane(s) "
                    f"{', '.join(allowed)}; it cannot be pointed at {model!r}", 2)
    if model != "auto":
        state = cfg_mod.load_state(project_of(args))
        entries = model_route.catalog(cfg, state, project_of(args))
        if model_route.find(entries, model) is None:
            return fail(f"{model!r} is not in this project's catalog; `models.py list`", 2)
    raw = _read_raw(_scope_path(args, "config"))
    raw.setdefault("roles", {}).setdefault(role, {})["model"] = model
    _save_raw(_scope_path(args, "config"), raw)
    emit(f"role {role}: {model}")
    _log_change(project_of(args), f"use {role} {model}")
    return 0


def _legacy_deepseek_produce_value(project):
    """Return the effective raw ``roles.produce`` value if it targets ``dsh`` before normalization."""
    raw_produce = None
    has_raw = False
    for path in (cfg_mod.user_paths()["config"], cfg_mod.paths(project)["config"]):
        data = _read_raw(path)
        roles = data.get("roles")
        if isinstance(roles, dict) and "produce" in roles:
            val = roles["produce"]
            if has_raw and isinstance(raw_produce, dict) and isinstance(val, dict):
                raw_produce = cfg_mod._merge(raw_produce, val)
            else:
                raw_produce = val
            has_raw = True
    if not has_raw:
        return None
    if isinstance(raw_produce, str):
        candidate = raw_produce.strip()
    elif isinstance(raw_produce, dict):
        candidate = str(raw_produce.get("model") or "").strip()
    else:
        return None
    if candidate == "dsh" or candidate.startswith("dsh:"):
        return candidate
    return None


def cmd_route(args):
    cfg, _ = load(args)
    project = project_of(args)
    state = cfg_mod.load_state(project)
    exclude = set(_parse_csv(args.exclude_family))
    if args.producer:
        producer = model_route.find(model_route.catalog(cfg, state, project), args.producer)
        if producer is None:
            return fail(f"--producer {args.producer!r} is not in the catalog", 2)
        exclude.add(producer["family"])
    if args.role == "produce" and not args.pin:
        legacy_produce = _legacy_deepseek_produce_value(project)
        if legacy_produce:
            allowed = model_route.cfg_mod.ROLE_LANES.get("produce") or ()
            return fail(
                f"policy_denied: role 'produce' is restricted to lane(s) "
                f"{', '.join(allowed)}; configured {legacy_produce!r} is not allowed", 2)
    try:
        needs = _needs_from_args(args)
        plan = model_route.route(cfg, state, args.role, needs=needs,
                                 exclude_families=tuple(exclude), pin=args.pin,
                                 project=project, read_quota=not args.no_quota,
                                 allow_unknown_family=args.allow_unknown_family)
    except model_route.RouteError as exc:
        code = 2 if (args.role == "produce" and "policy_denied" in str(exc)) else 3
        return fail(str(exc), code)
    if _json(args):
        emit(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0
    quota = plan.get("quota") or {}
    if quota.get("tier"):
        emit(f"quota: tier {quota['tier']} 5h {quota.get('remaining')}% "
             f"weekly {quota.get('weekly_remaining')}% "
             f"({quota.get('source') or 'no reading'})")
    emit(f"role {plan['role']}  primary  {plan['primary']['id']}  "
         f"[{plan['primary']['lane']}]")
    scores = plan["primary"].get("planning") or {}
    if plan["role"] == "plan" and scores:
        emit(f"planner scores  reasoning={scores.get('reasoning')} "
             f"design={scores.get('design')} agentic={scores.get('agentic')} "
             f"coding={scores.get('coding')}  weighted={scores.get('weighted')} "
             f"({scores.get('source')})")
    for entry in plan["fallback"]:
        emit(f"                  fallback {entry['id']}  [{entry['lane']}]")
    for note in plan["notes"]:
        emit(f"note: {note}")
    for row in plan["excluded"]:
        emit(f"skipped: {row['id']} - {row['reason']}")
    return 0


# --------------------------------------------------------------------------- chains
def cmd_chains(args):
    cfg, _ = load(args)
    project = project_of(args)
    state = cfg_mod.load_state(project)
    if args.chain_command == "list":
        rows = []
        for name, chain in (cfg.get("chains") or {}).items():
            try:
                plan = model_route.plan_chain(name, cfg, state, project, read_quota=False)
                usable = len(plan["links"])
            except model_route.RouteError:
                usable = 0
            rows.append([name, chain.get("strategy") or "fallback", len(chain.get("models") or []),
                         usable])
        if _json(args):
            emit(json.dumps(rows, ensure_ascii=False))
        elif rows:
            _table(rows, ["chain", "strategy", "links", "usable"])
        else:
            emit("no chains; `models.py chains set review --models codex:auto,ollama/qwen3:8b`")
        return 0
    if args.chain_command == "set":
        name = args.name.strip()
        models = _parse_csv(args.models)
        if not name or not models:
            return fail("chains set needs a name and --models a,b,c", 2)
        strategy = args.strategy or "fallback"
        if strategy not in ("fallback", "round-robin", "smart", "pace"):
            return fail(f"unknown strategy {strategy!r}", 2)
        raw = _read_raw(_scope_path(args, "config"))
        raw.setdefault("chains", {})[name] = {
            "models": models,
            "strategy": strategy,
            "stickyLimit": int(args.sticky or 1),
        }
        _save_raw(_scope_path(args, "config"), raw)
        emit(f"chain {name}: {', '.join(models)} ({strategy})")
        return 0
    if args.chain_command == "remove":
        raw = _read_raw(_scope_path(args, "config"))
        if (raw.get("chains") or {}).pop(args.name, None) is None:
            return fail(f"no chain named {args.name!r}", 2)
        _save_raw(_scope_path(args, "config"), raw)
        emit(f"removed chain {args.name}")
        return 0
    # show
    try:
        plan = model_route.plan_chain(args.name, cfg, state, project,
                                      read_quota=not args.no_quota)
    except model_route.RouteError as exc:
        return fail(str(exc), 3)
    if _json(args):
        emit(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0
    emit(f"chain {args.name} ({plan['strategy']})")
    for entry in plan["links"]:
        emit(f"  ok       {entry['id']}  [{entry['lane']}]")
    for row in plan["dropped"]:
        emit(f"  dropped  {row['id']} - {row['reason']}")
    return 0


# --------------------------------------------------------------------------- calls
def _request_id():
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return f"M{stamp}-{os.getpid() % 1000:03d}"


def _append_call(project, record):
    path = cfg_mod.paths(project)["calls"]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    iteration_dir = os.path.join(project, "_work", "iteration")
    if os.path.isfile(os.path.join(iteration_dir, "iteration.json")) or \
            os.path.isfile(os.path.join(iteration_dir, "candidate.json")):
        try:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import gate_common as _common  # noqa: PLC0415
            record.setdefault("workspace", _common.workspace_identity(project))
            binding = _common.iteration_binding(project)
            if binding:
                record["iteration"] = binding
        except Exception:  # noqa: BLE001
            pass
    with cfg_mod.project_lock(project):
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _log_change(project, text):
    """Append the model-change audit row `references/model-registry.md` promises."""
    path = os.path.join(cfg_mod.paths(project)["models_dir"], "model_changes.log")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with cfg_mod.project_lock(project):
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"| {cfg_mod.iso()} | {text} |\n")


def _read_prompt(args):
    if args.prompt_file:
        with open(args.prompt_file, encoding="utf-8-sig") as fh:
            return fh.read()
    return args.prompt or ""


def _codex_call(args, entry, prompt, project, request_id, request_path, role=None):
    run_gpt = os.environ.get("COORD_RUN_GPT") or os.path.join(HERE, "run_gpt.py")
    if not os.path.isfile(run_gpt):
        return fail(f"runner missing: {run_gpt}", 2), None
    models_dir = cfg_mod.paths(project)["models_dir"]
    out_dir = os.path.join(models_dir, "out")
    payload = os.path.join(out_dir, f"{request_id}.txt")
    effective_role = role or getattr(args, "role", None)
    if effective_role == "probe":
        cmd = [sys.executable, run_gpt, "--prompt-file", request_path, "--cd", project,
               "--sandbox", "read-only", "--probe", "--no-ledger",
               "--request-id", request_id,
               "--calls-dir", os.path.join(project, "_work", "calls")]
    else:
        cmd = [sys.executable, run_gpt, "--prompt-file", request_path, "--cd", project,
               "--sandbox", args.sandbox or "read-only",
               "--output", payload, "--request-id", request_id,
               "--calls-dir", os.path.join(project, "_work", "calls"),
               "--ledger", os.path.join(project, "_work", "quota_ledger.md")]
    if effective_role:
        cmd += ["--role", effective_role]
    for attribute, flag in (("milestone", "--milestone"),
                            ("work_package", "--work-package"),
                            ("produce_artifact", "--produce-artifact"),
                            ("schema", "--schema"),
                            ("envelope", "--envelope"),
                            ("result_path", "--result-path"),
                            ("why_unclosed", "--why-unclosed"),
                            ("budget_change", "--budget-change")):
        value = getattr(args, attribute, None)
        if value:
            cmd += [flag, str(value)]
    if entry.get("model"):
        cmd += ["--model", entry["model"]]
    if entry.get("effort"):
        cmd += ["--effort", entry["effort"]]
    if getattr(args, "timeout", None):
        cmd += ["--timeout", str(args.timeout)]
    if args.dry_run:
        emit("[dry-run] " + " ".join(cmd))
        return 0, None
    os.makedirs(out_dir, exist_ok=True)
    # cwd=project makes every relative default inside run_gpt.py land in the
    # selected project, not in whatever directory the caller happened to be in.
    done = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", cwd=project)
    if done.stderr:
        emit(done.stderr.rstrip())
    record = None
    for line in reversed((done.stdout or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                record = json.loads(line)
                break
            except ValueError:
                continue
    text = ""
    if os.path.isfile(payload):
        with open(payload, encoding="utf-8", errors="replace") as fh:
            text = fh.read().strip()
    if not text and record:
        text = str(record.get("final_message") or "").strip()
    status = 0 if done.returncode == 0 else (done.returncode or 1)
    empty = status == 0 and text == ""
    if empty:
        # Exit 0 with no captured text is not a successful answer; treating it as
        # one would hand an empty artifact to the next gate.
        status = 5
    result = {
        "requestId": request_id,
        "status": "ok" if status == 0 else "failed",
        "model": entry["id"],
        "lane": "codex",
        "text": text,
        "usage": (record or {}).get("usage"),
        "latencySeconds": (record or {}).get("duration_s"),
        "emptyResponse": empty,
        "codexRecord": record,
        "attempts": [],
    }
    return status, result


def _gemini_call(args, entry, prompt, project, request_id, request_path, role=None):
    run_gemini = os.environ.get("COORD_RUN_GEMINI") or os.path.join(HERE, "run_gemini.py")
    if not os.path.isfile(run_gemini):
        return fail(f"runner missing: {run_gemini}", 2), None
    effective_role = role or getattr(args, "role", None) or "produce"
    if effective_role in ("review", "plan-review"):
        out_dir = os.path.join(project, "_work", "review", request_id)
        result_path = os.path.join(out_dir, "result.json")
        output = result_path
    elif effective_role == "plan":
        out_dir = os.path.join(project, "_work", "plan", "rounds", request_id)
        output = os.path.join(out_dir, "plan.md")
        result_path = None
    elif effective_role == "probe":
        output, result_path = None, None
    else:
        out_dir = os.path.join(project, "_work", "out", request_id)
        output = os.path.join(out_dir, "payload.md")
        result_path = None
    cmd = [sys.executable, run_gemini, "--prompt-file", request_path, "--cd", project,
           "--sandbox", args.sandbox or "read-only", "--request-id", request_id,
           "--calls-dir", os.path.join(project, "_work", "calls"),
           "--role", effective_role]
    if effective_role == "probe":
        cmd += ["--probe", "--no-ledger"]
    else:
        cmd += ["--output", output, "--ledger", os.path.join(project, "_work", "quota_ledger.md")]
        if result_path:
            cmd += ["--result-path", result_path]
    for attribute, flag in (("milestone", "--milestone"),
                            ("work_package", "--work-package"),
                            ("produce_artifact", "--produce-artifact"),
                            ("schema", "--schema"),
                            ("envelope", "--envelope"),
                            ("why_unclosed", "--why-unclosed"),
                            ("budget_change", "--budget-change"),
                            ("produce_request_id", "--produce-request-id")):
        value = getattr(args, attribute, None)
        if value:
            cmd += [flag, str(value)]
    if entry.get("model"):
        cmd += ["--model", entry["model"]]
    else:
        cmd += ["--model", "auto"]
    if entry.get("effort"):
        cmd += ["--effort", entry["effort"]]
    if getattr(args, "timeout", None):
        cmd += ["--timeout", str(args.timeout)]
    if getattr(args, "dry_run", False):
        emit("[dry-run] " + " ".join(cmd))
        return 0, None
    os.makedirs(out_dir or os.path.join(project, "_work", "out", request_id), exist_ok=True)
    done = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", cwd=project)
    if done.stderr:
        emit(done.stderr.rstrip())
    record = None
    for line in reversed((done.stdout or "").strip().splitlines()):
        if line.strip().startswith("{") and line.strip().endswith("}"):
            try:
                record = json.loads(line)
                break
            except ValueError:
                continue
    text = ""
    if effective_role in ("review", "plan-review") and result_path and os.path.isfile(result_path):
        try:
            obj = json.loads(open(result_path, encoding="utf-8").read())
            text = str(obj.get("_final_message") or "")
        except (OSError, ValueError):
            text = ""
    elif output and os.path.isfile(output):
        text = open(output, encoding="utf-8", errors="replace").read().strip()
    if not text and record:
        text = str(record.get("final_message") or "").strip()
    status = 0 if done.returncode == 0 else (done.returncode or 1)
    if status == 0 and text == "" and effective_role != "probe":
        status = 5
    result = {
        "requestId": request_id,
        "status": "ok" if status == 0 else "failed",
        "model": entry["id"],
        "lane": "gemini",
        "text": text,
        "usage": (record or {}).get("usage"),
        "latencySeconds": (record or {}).get("duration_s"),
        "emptyResponse": status == 0 and text == "",
        "geminiRecord": record,
        "attempts": [],
    }
    return status, result


def _effective_role(args):
    # An omitted models.py role is always production; review must be explicit.
    return getattr(args, "role", None) or "produce"


def _call_meta(args, role=None):
    role = role or _effective_role(args)
    artifact = getattr(args, "produce_artifact", None)
    return {
        "protocolVersion": 2,
        "role": role,
        "roleSource": "explicit" if getattr(args, "role", None) else "inferred",
        "milestone": getattr(args, "milestone", None),
        "workPackage": getattr(args, "work_package", None),
        "produceArtifact": os.path.abspath(artifact) if artifact else None,
        "ephemeral": False,
        "tierSource": "unavailable",
    }


def _authority_model_guard(project, entry):
    """Per-attempt governance check for an HTTP model call (disabled = no-op)."""
    try:
        import authority  # noqa: PLC0415
    except ImportError:
        markers = common.governance_markers(project)
        if markers.get("enabled") or markers.get("any_file"):
            return 3, "authority (3): governance is enabled but authority.py is unavailable"
        return 0, None
    code, info = authority.guard(project, "model-use", model=entry["id"], calls=1)
    if code == 0:
        return 0, None
    return code, f"authority ({code}): {info.get('reason') or info.get('message')}"


def _authority_semantic_guard(args, entry, project):
    """One semantic guard (review/produce) before an HTTP credential or network call."""
    try:
        import authority  # noqa: PLC0415
    except ImportError:
        markers = common.governance_markers(project)
        if markers.get("enabled") or markers.get("any_file"):
            return 3, "authority (3): governance is enabled but authority.py is unavailable"
        return 0, None
    role = getattr(args, "role", None)
    if role in ("review", "plan-review"):
        code, info = authority.guard(project, "review", model=entry["id"])
    else:
        code, info = authority.guard(
            project, "produce", model=entry["id"],
            work_package=getattr(args, "work_package", None),
            change=getattr(args, "change", None),
            subject=getattr(args, "subject", None),
            path=getattr(args, "produce_artifact", None))
    if code == 0:
        return 0, None
    return code, f"authority ({code}): {info.get('reason') or info.get('message')}"



def _http_call(args, entry, prompt, cfg, project, request_id, attempts):
    pid = entry["provider"]
    setting = _setting(pid, cfg)
    record = _record(pid, cfg)
    if record is None:
        return 2, None, "unknown provider"
    state = cfg_mod.load_state(project)
    budget = cfg_mod.budget_block(setting, state, pid)
    if budget:
        attempts.append({"model": entry["id"], "outcome": "skipped", "reason": budget})
        return 3, None, budget
    cooling = cfg_mod.cooling(state, pid, entry["model"])
    if cooling:
        reason = f"cooling down for {cfg_mod.seconds_to_text(cooling)}"
        attempts.append({"model": entry["id"], "outcome": "skipped", "reason": reason})
        return 3, None, reason
    gcode, greason = _authority_semantic_guard(args, entry, project)
    if gcode:
        attempts.append({"model": entry["id"], "outcome": "denied", "reason": greason})
        return gcode, None, greason
    key, source, error = cfg_mod.api_key(record, setting, project)
    if error:
        attempts.append({"model": entry["id"], "outcome": "skipped", "reason": error})
        return 2, None, error
    defaults = cfg.get("defaults") or {}
    max_output = int(args.max_tokens or defaults.get("maxOutput") or 4096)
    timeout = int(args.timeout or defaults.get("timeoutSeconds") or 180)
    retries = int(defaults.get("retryTransient") or 0)
    secrets = [key] if key else []
    last_error = None
    for attempt in range(1, max(0, retries) + 2):
        if attempt > 1:
            gcode, greason = _authority_model_guard(project, entry)
            if gcode:
                attempts.append({"model": entry["id"], "outcome": "denied",
                                 "reason": greason, "attempt": attempt})
                return gcode, None, greason
        cfg_mod.mutate(project, lambda s: cfg_mod.bump_usage(s, pid, calls=1))
        started = time.time()
        try:
            answer = model_http.chat(record, entry["model"], prompt, api_key=key,
                                     base_override=setting.get("baseUrl"),
                                     system=args.system, max_output=max_output,
                                     timeout=timeout)
        except model_http.CallFailure as exc:
            message = cfg_mod.redact(exc.message, secrets)

            def mark(current, exc=exc, message=message):
                if exc.kind in ("invalid_request", "endpoint_missing"):
                    return
                if exc.kind in ("auth", "billing", "permission"):
                    cfg_mod.mark_failure(current, pid, exc.kind, exc.cooldown, message)
                else:
                    # A 429 or a 5xx blocks only this model, so the next link of
                    # the chain stays reachable.
                    cfg_mod.mark_failure(current, pid, exc.kind, exc.cooldown, message,
                                         entry["model"], scope="model")

            cfg_mod.mutate(project, mark)
            attempts.append({
                "model": entry["id"], "lane": "http", "provider": pid,
                "attempt": attempt, "outcome": "failed", "kind": exc.kind,
                "scope": exc.scope, "status": exc.status,
                "latencySeconds": round(time.time() - started, 2),
                "message": message, "cooldownSeconds": exc.cooldown,
            })
            _append_call(project, {
                "ts": cfg_mod.iso(), "requestId": request_id, "model": entry["id"],
                "lane": "http", "provider": pid, "status": "failed",
                "kind": exc.kind, "http": exc.status, "message": message,
                "latencySeconds": round(time.time() - started, 2),
                **_call_meta(args),
            })
            last_error = exc
            if not exc.should_fallback:
                return 4, None, f"{exc.kind}: {message}"
            if exc.kind in NO_INLINE_RETRY or not exc.retryable or attempt > retries:
                break
            time.sleep(1.2)
            continue
        usage = answer["usage"]
        # Provider-controlled output is tainted too: a gateway can echo the key in
        # the answer text, and that text goes to stdout and to --output.
        answer["text"] = cfg_mod.redact(answer["text"], secrets)

        def ok(current, usage=usage):
            cfg_mod.mark_ok(current, pid, entry["model"])
            cfg_mod.bump_usage(current, pid, calls=0, tokens=usage.get("total") or 0)

        cfg_mod.mutate(project, ok)
        attempts.append({
            "model": entry["id"], "lane": "http", "provider": pid,
            "attempt": attempt, "outcome": "ok", "status": answer.get("status"),
            "latencySeconds": answer.get("latencySeconds"),
            "usage": usage, "credentialSource": source,
        })
        _append_call(project, {
            "ts": cfg_mod.iso(), "requestId": request_id, "model": entry["id"],
            "lane": "http", "provider": pid, "status": "ok",
            "latencySeconds": answer.get("latencySeconds"), "usage": usage,
            **_call_meta(args),
        })
        return 0, answer, None
    return 5, None, (f"{last_error.kind}: {last_error.message}" if last_error
                     else "every attempt failed")


PLANNING_SYSTEM = (
    "You are the planning agent for a multi-model software project. You are NOT the "
    "dispatcher: do not assign work to models and do not start implementation. Your "
    "job is to independently understand the requirement, inspect the repository, "
    "research the relevant technology and open-source options, compare trade-offs, "
    "design the architecture, choose a stack, and produce an executable plan with "
    "milestones, acceptance criteria, risks and suggested work packages (without "
    "owners). Be concrete about files, interfaces and verification. Return markdown; "
    "write no files.")


CONTEXT_SKIP_DIRS = {".git", "_work", "__pycache__", "node_modules", ".venv", "venv",
                     ".idea", ".mypy_cache", ".pytest_cache", "dist", "build"}
CONTEXT_SKIP_NAMES = {"credentials.json", ".env", ".env.local", "id_rsa", "id_ed25519"}
CONTEXT_EXTS = {".md", ".py", ".js", ".ts", ".tsx", ".jsx", ".json", ".toml", ".yml",
                ".yaml", ".txt", ".ps1", ".sh", ".go", ".rs", ".java", ".cs", ".sql"}


def _repo_context(project, max_files=12, max_chars=40000):
    """A bounded, secret-free snapshot for planners that cannot read the repo.

    HTTP planners have no tools: without this they plan from the requirement alone.
    The snapshot lists the tree and embeds a few small text files; it skips VCS,
    `_work`, dependency dirs and credential-looking filenames. Codex planners can
    read the repo themselves, but the same snapshot does no harm.
    """
    files = []
    for dirpath, dirnames, names in os.walk(project):
        dirnames[:] = sorted(d for d in dirnames
                             if d not in CONTEXT_SKIP_DIRS and not d.startswith("."))
        for name in sorted(names):
            if name in CONTEXT_SKIP_NAMES or name.endswith((".key", ".pem", ".pfx")):
                continue
            path = os.path.join(dirpath, name)
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            if size > 200_000:
                continue
            files.append((os.path.relpath(path, project).replace(os.sep, "/"), size))
    manifest = "\n".join(f"- {rel}" for rel, _size in files[:300])

    priority = ["README.md", "SKILL.md", "pyproject.toml", "package.json",
                "requirements.txt", "scripts/models.py", "src/main.py", "main.py"]
    chosen = []
    for rel in priority:
        if any(rel == name for name, _size in files) and rel not in chosen:
            chosen.append(rel)
    for rel, size in sorted(files, key=lambda item: item[1]):
        if len(chosen) >= max_files:
            break
        if rel in chosen or os.path.splitext(rel)[1].lower() not in CONTEXT_EXTS:
            continue
        chosen.append(rel)

    excerpts = []
    budget = max_chars
    for rel in chosen:
        path = os.path.join(project, rel)
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                text = fh.read(6000)
        except OSError:
            continue
        snippet = f"### {rel}\n```\n{text.rstrip()}\n```\n"
        if len(snippet) > budget:
            break
        excerpts.append(snippet)
        budget -= len(snippet)
    return manifest, "\n".join(excerpts)


def _plan_prompt(requirements, project, planner_id, context=None):
    manifest, excerpts = context or ("", "")
    return f"""{PLANNING_SYSTEM}

Project root: {project}
Planner: {planner_id}

## Requirement (verbatim)

{requirements.strip()}

## Repository snapshot (bounded; secrets and _work excluded)

### Files

{manifest or "(empty project)"}

### Excerpts

{excerpts or "(no text excerpts; inspect the repository if you can)"}

## Deliverable

A markdown plan with these sections:

1. Requirement analysis: what is asked, what is ambiguous, what must be confirmed.
2. Research: repository map (entry points, modules, tests, risky areas), comparable
   open-source projects and what to reuse, with trade-offs.
3. Architecture: components, data flow, interfaces/contracts, failure behaviour.
4. Technology stack: chosen stack and rejected alternatives with reasons.
5. Milestones: ordered, each with a verifiable acceptance criterion.
6. Risks: what can break, how it is detected, the fallback.
7. Suggested work packages (no model assignment; the dispatcher assigns).

Use the snapshot above; if a fact is missing, name the file you would need instead of
inventing it. Do not write files. Do not start implementation. Mark unknowns `pending`.
"""


def cmd_plan(args):
    cfg, _ = load(args)
    project = project_of(args)
    state = cfg_mod.load_state(project)
    if args.requirements:
        with open(args.requirements, encoding="utf-8-sig") as fh:
            requirements = fh.read()
    else:
        requirements = args.requirements_text or ""
    if not requirements.strip():
        return fail("pass --requirements <file> or --requirements-text", 2)

    entries = model_route.catalog(cfg, state, project)
    fallback = []
    notes = []
    if args.planner:
        planner = model_route.find(entries, args.planner)
        if planner is None:
            return fail(f"{args.planner!r} is not in the catalog", 2)
        if not model_route.cfg_mod.role_lane_allowed("plan", planner.get("lane")):
            allowed = model_route.cfg_mod.ROLE_LANES.get("plan") or ()
            return fail(f"policy_denied: role 'plan' is restricted to lane(s) "
                        f"{', '.join(allowed)}; {args.planner!r} is not allowed", 2)
        if not planner.get("usable"):
            return fail(f"{args.planner!r} is not usable: {planner.get('reason')}", 2)
    else:
        try:
            plan = model_route.route(cfg, state, "plan", project=project,
                                     read_quota=not args.no_quota)
        except model_route.RouteError as exc:
            return fail(str(exc), 3)
        planner = plan["primary"]
        fallback = plan["fallback"]
        notes = plan["notes"]

    plan_dir = os.path.join(project, "_work", "plan")
    requests_dir = os.path.join(plan_dir, "requests")
    os.makedirs(requests_dir, exist_ok=True)
    request_id = args.request_id or _request_id()
    request_path = os.path.join(requests_dir, f"{request_id}.md")
    context = _repo_context(project)
    prompt = _plan_prompt(requirements, project, planner["id"], context)
    with open(request_path, "w", encoding="utf-8") as fh:
        fh.write(prompt)
    scores = planner.get("planning") or {}
    if not _json(args):
        for note in notes:
            emit(f"note: {note}")
        emit(f"planner: {planner['id']}  scores r={scores.get('reasoning')} "
             f"d={scores.get('design')} a={scores.get('agentic')} "
             f"c={scores.get('coding')} (weighted {scores.get('weighted')})")

    if planner["lane"] == "dsh":
        emit("the planner is the DeepSeek execution supervisor (the DSH lead session); "
             "models.py cannot spawn it.")
        emit(f"brief written: {request_path}")
        emit("Draft the plan in the session, then have GPT perform the independent plan "
             "review and run the review gate on the plan file.")
        return 2

    if args.dry_run:
        if planner["lane"] == "codex":
            _codex_call(args, planner, prompt, project, request_id, request_path,
                        role="plan")
        elif planner["lane"] == "gemini":
            _gemini_call(args, planner, prompt, project, request_id, request_path,
                         role="plan")
        else:
            record = _record(planner["provider"], cfg)
            setting = _setting(planner["provider"], cfg)
            emit(f"[dry-run] POST {registry.chat_url(record, setting.get('baseUrl'))} "
                 f"model={planner['model']} format={record.get('format')}")
        return 0

    attempts = []
    final = None
    produced_by = None
    for entry in [planner] + fallback:
        if entry["lane"] == "dsh":
            continue
        if entry["lane"] == "codex":
            status, result = _codex_call(args, entry, prompt, project, request_id,
                                         request_path, role="plan")
            attempts.append({"model": entry["id"], "lane": "codex",
                             "outcome": "ok" if status == 0 else "failed",
                             "exit": status})
            if status == 0:
                final = {"text": result["text"], "model": entry["id"],
                         "usage": result.get("usage"), "lane": "codex"}
                produced_by = entry
                break
            continue
        if entry["lane"] == "gemini":
            status, result = _gemini_call(args, entry, prompt, project, request_id,
                                          request_path, role="plan")
            attempts.append({"model": entry["id"], "lane": "gemini",
                             "outcome": "ok" if status == 0 else "failed",
                             "exit": status})
            if status == 0:
                final = {"text": result["text"], "model": entry["id"],
                         "usage": result.get("usage"), "lane": "gemini"}
                produced_by = entry
                break
            break
        status, answer, message = _http_call(args, entry, prompt, cfg, project,
                                             request_id, attempts)
        if status == 0:
            final = {"text": answer["text"], "model": entry["id"],
                     "usage": answer.get("usage"), "lane": "http"}
            produced_by = entry
            break
        if status == 4:
            emit(f"plan failed with a request-scoped defect at {entry['id']}: {message}")
            return 4
    if final is None:
        emit("plan failed: no planner produced a plan")
        for attempt in attempts:
            emit(f"  {attempt.get('model')}: {attempt.get('outcome')} "
                 f"{attempt.get('kind') or ''}"
                 f"{(': ' + attempt['message']) if attempt.get('message') else ''}")
        return 5

    produced_scores = produced_by.get("planning") if produced_by else scores
    output = os.path.abspath(args.output or os.path.join(plan_dir, "plan.md"))
    os.makedirs(os.path.dirname(output) or ".", exist_ok=True)
    with open(output, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(final["text"].rstrip() + "\n")
    plan_hash = hashlib.sha256(open(output, "rb").read()).hexdigest()
    plan_mtime = datetime.fromtimestamp(os.path.getmtime(output)).astimezone() \
        .isoformat(timespec="seconds")
    record = {
        "requestId": request_id,
        "planner": final["model"],
        "scores": produced_scores,
        "selectedPlanner": planner["id"],
        "selectedScores": scores,
        "output": output,
        "plan_path": output,
        "plan_sha256": plan_hash,
        "plan_mtime": plan_mtime,
        "request": request_path,
        "lane": final["lane"],
        "model": final["model"],
        "usage": final.get("usage"),
        "attempts": attempts,
        "at": cfg_mod.iso(),
    }
    with open(os.path.join(plan_dir, "planner.json"), "w", encoding="utf-8") as fh:
        json.dump(record, fh, ensure_ascii=False, indent=2)
    _log_change(project, f"plan {final['model']} -> {output}")
    if _json(args):
        emit(json.dumps(record, ensure_ascii=False, indent=2))
    else:
        emit(f"plan written: {output}")
        emit(f"next: review the plan with a different-family model before dispatch "
             f"(`models.py call --role review --producer {final['model']}`)")
    return 0


def cmd_call(args):
    cfg, _ = load(args)
    project = project_of(args)
    state = cfg_mod.load_state(project)
    prompt = _read_prompt(args)
    if not prompt.strip():
        return fail("empty prompt; pass --prompt-file or --prompt", 2)
    request_id = args.request_id or _request_id()
    request_dir = os.path.join(cfg_mod.paths(project)["models_dir"], "requests")
    os.makedirs(request_dir, exist_ok=True)
    request_path = args.prompt_file or os.path.join(request_dir, f"{request_id}.md")
    if not args.prompt_file:
        with open(request_path, "w", encoding="utf-8") as fh:
            fh.write(prompt)

    # The lead role is the session, not a callable model: a script must not
    # produce as the lead (and must not substitute codex for it silently).
    if args.role in ("lead", "mechanical", "plan"):
        return fail(f"role {args.role!r} is not a generic call"
                    + ("; use `models.py plan --requirements <file>`"
                       if args.role == "plan" else
                       f"; role {args.role!r} is the lead session itself"), 2)
    role_source = "explicit" if args.role else "inferred"
    if not args.role and (args.schema or args.envelope or args.result_path):
        return fail("review flags require an explicit --role review|plan-review; an "
                    "omitted role is production and runs the plan gate", 2)
    effective_role = (args.role or "produce").strip()
    if effective_role not in model_route.ROLE_NAMES and effective_role != "probe":
        return fail(f"policy_denied: unknown role {effective_role!r} "
                    f"(known: {', '.join(model_route.ROLE_NAMES)}, probe)", 2)

    entries = model_route.catalog(cfg, state, project)
    if args.model and effective_role != "probe":
        requested_entry = model_route.find(entries, args.model)
        requested_lane = (requested_entry.get("lane") if requested_entry is not None
                          else (args.model.split(":", 1)[0] if ":" in args.model else None))
        if requested_lane and not model_route.cfg_mod.role_lane_allowed(effective_role, requested_lane):
            allowed = model_route.cfg_mod.ROLE_LANES.get(effective_role) or ()
            return fail(f"policy_denied: role {effective_role!r} is restricted to "
                        f"lane(s) {', '.join(allowed)}; {args.model!r} is not allowed", 2)

    dropped = []
    if args.chain and args.model:
        return fail("pass either --chain or --model, not both", 2)
    if args.chain:
        try:
            if effective_role == "produce":
                chain_model_ids, _, _ = model_route.chain_models(args.chain, cfg)
                has_gemini_link = False
                for mid in chain_model_ids:
                    chain_entry = model_route.find(entries, mid)
                    chain_lane = (chain_entry.get("lane") if chain_entry is not None
                                  else (mid.split(":", 1)[0] if ":" in mid else None))
                    if chain_lane == "dsh":
                        allowed = model_route.cfg_mod.ROLE_LANES.get(effective_role) or ()
                        return fail(
                            f"policy_denied: role {effective_role!r} is restricted to "
                            f"lane(s) {', '.join(allowed)}; chain {args.chain!r} "
                            f"routes production to {mid!r}", 2)
                    if chain_lane == "gemini":
                        has_gemini_link = True
                if not has_gemini_link:
                    allowed = model_route.cfg_mod.ROLE_LANES.get(effective_role) or ()
                    return fail(
                        f"policy_denied: role {effective_role!r} is restricted to "
                        f"lane(s) {', '.join(allowed)}; chain {args.chain!r} has no "
                        f"Gemini link", 2)
            plan = model_route.plan_chain(
                args.chain, cfg, state, project,
                read_quota=not args.no_quota,
                role=(effective_role if effective_role != "probe" else None),
            )
        except model_route.RouteError as exc:
            return fail(str(exc), 2 if "policy_denied" in str(exc) else 3)
        dropped = plan["dropped"]
        links = plan["links"]
        if not links:
            detail = "; ".join(f"{row['id']}: {row['reason']}" for row in dropped)
            if effective_role == "produce":
                return fail(
                    f"gemini_unavailable: chain {args.chain!r} has no usable Gemini "
                    f"link (owner remains 'gemini'; fallback to dsh is forbidden): "
                    f"{detail}", 3)
            if dropped and all(str(row.get("reason") or "").startswith("policy_denied:")
                               for row in dropped):
                return fail(f"policy_denied: chain {args.chain!r} has no allowed link "
                            f"({detail})", 2)
            return fail(f"chain {args.chain!r} has no usable link ({detail})", 3)
    elif args.role and args.role != "probe":
        if effective_role == "produce":
            legacy_produce = _legacy_deepseek_produce_value(project)
            if legacy_produce:
                allowed = model_route.cfg_mod.ROLE_LANES.get("produce") or ()
                return fail(
                    f"policy_denied: role 'produce' is restricted to lane(s) "
                    f"{', '.join(allowed)}; configured {legacy_produce!r} is not allowed", 2)
        try:
            exclude_families = list(_parse_csv(args.exclude_family))
            if getattr(args, "producer", None):
                producer = model_route.find(entries, args.producer)
                if producer is None:
                    return fail(f"--producer {args.producer!r} is not in the catalog", 2)
                exclude_families.append(producer["family"])
            plan = model_route.route(
                cfg, state, args.role, needs=_needs_from_args(args),
                exclude_families=tuple(exclude_families),
                pin=(args.model or None),
                project=project, read_quota=not args.no_quota,
                allow_unknown_family=args.allow_unknown_family)
        except model_route.RouteError as exc:
            return fail(str(exc), 2 if "policy_denied" in str(exc) else 3)
        links = [plan["primary"]] + plan["fallback"]
    elif args.model:
        entry = model_route.find(entries, args.model)
        if entry is None:
            return fail(f"{args.model!r} is not in the catalog; `models.py list`", 2)
        if not entry.get("usable"):
            reason = str(entry.get("reason") or "")
            if effective_role == "produce" and entry.get("lane") == "gemini":
                return fail(
                    f"gemini_unavailable: {args.model!r} is unusable "
                    f"(owner remains 'gemini'; fallback to dsh is forbidden): {reason}",
                    3)
            # A direct id is not a bypass: the same eligibility rules as routing.
            # A spent budget or a cooldown is "nothing usable" (3); a protected
            # row or a missing credential is a refusal (2).
            code = 3 if ("limit reached" in reason or "cooling" in reason) else 2
            return fail(f"{args.model!r} is not usable: {reason}", code)
        links = [entry]
    else:
        return fail("choose --model, --chain or --role", 2)

    if effective_role != "probe":
        for entry in links:
            if not model_route.cfg_mod.role_lane_allowed(effective_role, entry.get("lane")):
                allowed = model_route.cfg_mod.ROLE_LANES.get(effective_role) or ()
                return fail(f"policy_denied: role {effective_role!r} is restricted to "
                            f"lane(s) {', '.join(allowed)}; {entry['id']} is not allowed", 2)
    if effective_role == "probe":
        forbidden = [flag for flag, value in (("--output", args.output),
                                             ("--result-path", args.result_path),
                                             ("--schema", args.schema),
                                             ("--envelope", args.envelope),
                                             ("--work-package", args.work_package),
                                             ("--produce-artifact", args.produce_artifact))
                     if value]
        if forbidden:
            return fail(f"role 'probe' is text-only and cannot use "
                        f"{', '.join(forbidden)}; use --role produce with a reviewed plan "
                        f"or --role review", 2)
        if not (args.model or args.chain):
            return fail("role 'probe' needs an explicit --model or --chain", 2)
    if effective_role in ("review", "plan-review"):
        missing = [flag for flag, value in (("--schema", args.schema),
                                            ("--envelope", args.envelope),
                                            ("--result-path", args.result_path),
                                            ("--milestone", args.milestone)) if not value]
        if missing:
            return fail(f"role {effective_role!r} needs {', '.join(missing)}; a review "
                        f"must be adoptable, not just text", 2)
    if effective_role == "produce" and not args.dry_run:
        import plan_gate  # noqa: PLC0415
        code, report = plan_gate.check_plan(project)
        if code != 0:
            return fail(f"plan gate blocked ({code}): {report.get('message')}", 2)
        if not args.work_package:
            emit("[WARN] produce call without --work-package: it cannot satisfy the "
                 "delivery gate")

    if args.dry_run:
        emit(f"[dry-run] role={effective_role} ({role_source})")
        for entry in links:
            if entry["lane"] == "http":
                record = _record(entry["provider"], cfg)
                setting = _setting(entry["provider"], cfg)
                emit(f"[dry-run] POST {registry.chat_url(record, setting.get('baseUrl'))} "
                     f"model={entry['model']} format={record.get('format')}")
            elif entry["lane"] == "codex":
                _codex_call(args, entry, prompt, project, request_id, request_path,
                            role=effective_role)
            elif entry["lane"] == "gemini":
                _gemini_call(args, entry, prompt, project, request_id, request_path,
                             role=effective_role)
            else:
                emit(f"[dry-run] {entry['id']}: the lead session owns this lane")
        return 0

    attempts = []
    final = None
    status = 5
    review_reserved = False
    review_info = None
    for entry in links:
        if entry["lane"] == "dsh":
            message = ("the dsh lane is the lead session and cannot be called from a "
                       "script: this process is not the host. Use the session itself; "
                       "routing still treats it as the lead lane.")
            attempts.append({"model": entry["id"], "outcome": "skipped", "reason": message})
            if len(links) == 1:
                return fail(message, 2)
            continue
        if entry["lane"] == "codex":
            status, result = _codex_call(args, entry, prompt, project, request_id,
                                         request_path, role=effective_role)
            attempts.append({"model": entry["id"], "lane": "codex",
                             "outcome": "ok" if status == 0 else "failed",
                             "exit": status})
            _append_call(project, {"ts": cfg_mod.iso(), "requestId": request_id,
                                   "model": entry["id"], "lane": "codex",
                                   "status": "ok" if status == 0 else "failed",
                                   **_call_meta(args, effective_role)})
            if status == 0:
                final = result
                break
            if status == 3:
                # Schema-invalid is a review-contract failure, not an availability
                # problem: falling back would hide a broken result behind another model.
                break
            continue
        if entry["lane"] == "gemini":
            status, result = _gemini_call(args, entry, prompt, project, request_id,
                                          request_path, role=effective_role)
            attempts.append({"model": entry["id"], "lane": "gemini",
                             "outcome": "ok" if status == 0 else "failed",
                             "exit": status})
            _append_call(project, {"ts": cfg_mod.iso(), "requestId": request_id,
                                   "model": entry["id"], "lane": "gemini",
                                   "status": "ok" if status == 0 else "failed",
                                   **_call_meta(args, effective_role)})
            if status == 0:
                final = result
                break
            # Protected Gemini lane: every non-ok terminal stops this call; no fallback.
            break
        if effective_role in ("review", "plan-review") and not review_reserved:
            import review_budget as budget_mod  # noqa: PLC0415
            code, info = budget_mod.preflight(
                project, args.milestone, effective_role, request_id,
                args.why_unclosed, args.budget_change)
            if code != 0:
                emit(f"[FAIL] review budget: {info.get('message')}")
                return 2
            review_reserved = True
            review_info = info
        status, answer, message = _http_call(args, entry, prompt, cfg, project,
                                             request_id, attempts)
        if status == 0:
            if effective_role in ("review", "plan-review"):
                result_path = os.path.abspath(os.path.join(project, args.result_path))
                os.makedirs(os.path.dirname(result_path) or ".", exist_ok=True)
                with open(result_path, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(answer["text"].rstrip() + "\n")
                from validate_result import load_envelope, validate_files  # noqa: PLC0415
                envelope_path = os.path.abspath(args.envelope)
                try:
                    env_info = load_envelope(envelope_path)
                except (OSError, ValueError):
                    env_info = {}
                try:
                    _, problems, _ = validate_files(
                        result_path, os.path.abspath(args.schema), envelope_path)
                except (OSError, ValueError) as exc:
                    problems = [str(exc)]
                review_record = {
                    "ts": cfg_mod.iso(), "requestId": request_id, "model": entry["id"],
                    "lane": "http",
                    "status": "schema-invalid" if problems else "ok",
                    "duration_s": answer.get("latencySeconds"),
                    "resultPath": result_path,
                    "resultSha256": hashlib.sha256(open(result_path, "rb").read()).hexdigest(),
                    "envelopePath": envelope_path,
                    "envelopeSha256": hashlib.sha256(
                        open(envelope_path, "rb").read()).hexdigest(),
                    "artifact": env_info.get("artifact"),
                    "artifactSha256": env_info.get("version_hash"),
                    "schemaValid": not problems,
                    **_call_meta(args, effective_role),
                }
                if review_info:
                    total_minutes = round(float(review_info.get("prior_minutes") or 0)
                                          + float(answer.get("latencySeconds") or 0) / 60.0,
                                          1)
                    over = total_minutes > float(review_info.get("review_minutes") or 30)
                    review_record["minutesTotal"] = total_minutes
                    review_record["minutesOver"] = over
                    if over:
                        budget_mod.note_minutes(
                            project, args.milestone,
                            f"auto: {total_minutes} min > "
                            f"{review_info.get('review_minutes')} min", minutes=total_minutes)
                _append_call(project, review_record)
                if problems:
                    emit("[FAIL] review result is not adoptable: " + "; ".join(problems[:4]))
                    status = 3
                    final = {"requestId": request_id, "status": "schema-invalid",
                             "model": entry["id"], "attempts": attempts,
                             "message": "; ".join(problems[:4])}
                    break
            final = {
                "requestId": request_id,
                "status": "ok",
                "model": entry["id"],
                "lane": "http",
                "text": answer["text"],
                "usage": answer["usage"],
                "latencySeconds": answer["latencySeconds"],
                "attempts": attempts,
                "dropped": dropped,
            }
            break
        if status == 4:
            final = {"requestId": request_id, "status": "request-defect",
                     "model": entry["id"], "attempts": attempts, "message": message}
            break

    if final is None:
        final = {"requestId": request_id, "status": "exhausted",
                 "attempts": attempts, "dropped": dropped}
        if status not in (3, 4, 5):
            status = 5

    if final.get("status") == "ok":
        if review_reserved:
            import review_budget as budget_mod  # noqa: PLC0415
            budget_mod.finalize(project, request_id)
        final.setdefault("dropped", dropped)
        if args.output:
            os.makedirs(os.path.dirname(os.path.abspath(args.output)) or ".", exist_ok=True)
            with open(args.output, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(final["text"].rstrip() + "\n")
            final["output"] = os.path.abspath(args.output)
        if effective_role == "produce" and args.produce_artifact:
            produced = os.path.abspath(os.path.join(project, args.produce_artifact))
            _append_call(project, {
                "ts": cfg_mod.iso(), "requestId": request_id, "model": final.get("model"),
                "lane": final.get("lane"), "status": "ok",
                **_call_meta(args, effective_role),
                "produceArtifact": produced,
                "produceArtifactHash": (hashlib.sha256(open(produced, "rb").read()).hexdigest()
                                        if os.path.isfile(produced) else None),
            })
        if _json(args):
            emit(json.dumps(final, ensure_ascii=False, indent=2))
        else:
            emit(final["text"])
        return 0

    if review_reserved:
        import review_budget as budget_mod  # noqa: PLC0415
        budget_mod.finalize(project, request_id)
    if _json(args):
        emit(json.dumps(final, ensure_ascii=False, indent=2))
    else:
        emit(f"call failed: {final.get('message') or 'no link produced an answer'}")
        for attempt in attempts:
            detail = attempt.get("message") or attempt.get("reason") or attempt.get("outcome")
            emit(f"  {attempt.get('model')}: {attempt.get('outcome')} - {detail}")
        for row in dropped:
            emit(f"  dropped {row['id']}: {row['reason']}")
    return status if status in (2, 3, 4, 5) else 5


# --------------------------------------------------------------------------- health / budget / doctor
def cmd_health(args):
    cfg, _ = load(args)
    project = project_of(args)
    state = cfg_mod.load_state(project)
    rows = []
    for pid, setting in (cfg.get("providers") or {}).items():
        health = cfg_mod.provider_health(state, pid)
        used = cfg_mod.usage_today(state, pid)
        cooling = cfg_mod.cooling(state, pid)
        rows.append([
            pid, health["status"], cfg_mod.seconds_to_text(cooling) if cooling else "-",
            health.get("kind") or "-",
            used["calls"], used["tokens"],
            (health.get("lastProbe") or {}).get("message") or health.get("reason") or "",
        ])
    if _json(args):
        emit(json.dumps({"providers": rows,
                         "state": cfg_mod.paths(project)["state"]},
                        ensure_ascii=False, indent=2))
        return 0
    if not rows:
        emit("no HTTP providers configured")
    else:
        _table(rows, ["provider", "health", "cooldown", "kind", "calls", "tokens", "detail"])
    codex = _codex_path()
    emit("")
    emit(f"codex lane: {'codex.exe found' if codex else 'codex.exe NOT found'}"
         f"{' (' + codex + ')' if codex else ''}")
    emit(f"dsh lane  : this session is the lead (no probe exists or is needed)")
    return 0


def cmd_budget(args):
    cfg, _ = load(args)
    project = project_of(args)
    state = cfg_mod.load_state(project)
    quota = model_route.quota_snapshot(cfg, state, project, read=not args.no_quota)
    rows = []
    for pid, setting in (cfg.get("providers") or {}).items():
        used = cfg_mod.usage_today(state, pid)
        limits = setting.get("limits") or {}
        rows.append([
            pid, used["calls"], limits.get("callsPerDay") or "-",
            used["tokens"], limits.get("tokensPerDay") or "-",
            cfg_mod.budget_block(setting, state, pid) or "ok",
        ])
    if _json(args):
        emit(json.dumps({"providers": rows,
                         "codex": {k: quota.get(k) for k in
                                   ("remaining", "weekly_remaining", "hours_left",
                                    "tier", "source", "stale")}},
                        ensure_ascii=False, indent=2))
        return 0
    if rows:
        _table(rows, ["provider", "calls today", "call limit", "tokens today",
                      "token limit", "state"])
    if quota:
        tier = quota.get("tier") or "U"
        emit(f"codex quota: 5h {quota.get('remaining')}% left "
             f"(weekly {quota.get('weekly_remaining')}%, "
             f"tier {tier}, source {quota.get('source') or 'none'})")
        if quota.get("stale"):
            warn(quota.get("stale_reason") or "stale reading")
    else:
        emit("codex quota: unknown (run `python scripts/quota.py`)")
    return 0


def cmd_doctor(args):
    cfg, meta = load(args)
    project = project_of(args)
    problems = []
    emit(f"skill     v{SKILL_VERSION}")
    emit(f"project   {project}")
    emit(f"config    {meta['project_config']}")
    for source in meta["sources"]:
        emit(f"          merged: {source}")
    emit(f"state     {cfg_mod.paths(project)['state']}")
    emit(f"python    {sys.version.split()[0]} ({sys.executable})")

    codex = _codex_path()
    # doctor always inspects the real runner; the COORD_RUN_GPT override is a test
    # seam for the delegation path, not a fact about this installation.
    run_gpt = os.path.join(HERE, "run_gpt.py")
    emit(f"codex     {codex or 'NOT FOUND'}")
    if cfg_mod.load_config(project)[0].get("lanes", {}).get("codex", {}).get("enabled") is not False:
        if not codex:
            problems.append("codex lane is enabled but codex.exe was not found")
        if not os.path.isfile(run_gpt):
            problems.append(f"protected runner missing: {run_gpt}")
    emit(f"runner    {run_gpt} ({'present' if os.path.isfile(run_gpt) else 'MISSING'})")
    emit("dsh lane  this session is the lead; scripts never spawn a second caller")

    cred_path = cfg_mod.paths(project)["credentials"]
    store = cfg_mod.load_credentials(project)
    if os.path.isfile(cred_path):
        acl = cfg_mod.acl_status(cred_path)
        emit(f"credentials {cred_path} "
             f"({len(store)} key(s); values never printed)")
        emit(f"            {acl['detail']}")
        if not acl["ok"]:
            problems.append(f"credential store is not private: {acl['detail']}")
    else:
        emit("credentials none stored in this project")
    proxy = {key: os.environ.get(key) for key in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY")
             if os.environ.get(key)}
    emit(f"proxy     {proxy or 'unset (direct)'}")
    for warning in meta["warnings"]:
        emit(f"[WARN] {warning}")
    try:
        state = cfg_mod.load_state(project)
        entries = model_route.catalog(cfg, state, project)
        emit(f"catalog   {len(entries)} model(s), "
             f"{sum(1 for e in entries if e.get('usable'))} usable")
    except cfg_mod.ConfigError as exc:
        problems.append(str(exc))
    if problems:
        emit("")
        for problem in problems:
            emit(f"[FAIL] {problem}")
        return 1
    emit("verdict   ok")
    return 0


# --------------------------------------------------------------------------- parser
def _global_options(parser, suppress=False):
    """Global options live on the main parser and on every subparser.

    On a subparser the default is ``SUPPRESS``: otherwise the subparser's default
    would overwrite a value the user passed *before* the subcommand
    (``models.py -C proj init`` would silently run against the current directory).
    """
    project_default = argparse.SUPPRESS if suppress else "."
    scope_default = argparse.SUPPRESS if suppress else "project"
    json_default = argparse.SUPPRESS if suppress else False
    parser.add_argument("-C", "--project", default=project_default,
                        help="project directory (model config lives in <project>/_work/models)")
    parser.add_argument("--scope", choices=("project", "user"), default=scope_default,
                        help="which config/credential store a write targets")
    parser.add_argument("--json", action="store_true", default=json_default,
                        help="machine-readable output")
    return parser


def build_parser():
    parser = _global_options(argparse.ArgumentParser(
        prog="models.py",
        description="Unified model access and management across codex, dsh and "
                    "HTTP provider lanes."))
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name, func, help_text):
        child = sub.add_parser(name, help=help_text, description=help_text)
        _global_options(child, suppress=True)
        child.set_defaults(func=func)
        return child

    p = add("init", cmd_init, "create the per-project model config")
    p.add_argument("--force", action="store_true")
    p.add_argument("--with-local", action="store_true",
                   help="enable Ollama / LM Studio when their local ports answer")

    p = add("providers", cmd_providers, "list the vendored provider registry")
    p.add_argument("--search", default="")
    p.add_argument("--category")
    p.add_argument("--format")
    p.add_argument("--auth", dest="auth")
    p.add_argument("--configured", action="store_true",
                   help="only providers this project configured")

    p = add("add", cmd_add, "configure a registry provider for this project")
    p.add_argument("provider")
    p.add_argument("--models", action="append", default=[])
    p.add_argument("--base-url", dest="base_url")
    p.add_argument("--format")
    p.add_argument("--api-key-env", dest="api_key_env")
    p.add_argument("--no-enable", action="store_true")

    p = add("add-custom", cmd_add_custom,
            "configure an endpoint the registry does not know (local / self-hosted / gateway)")
    p.add_argument("id")
    p.add_argument("--base-url", dest="base_url", required=True)
    p.add_argument("--format", default="openai-chat")
    p.add_argument("--models", action="append", default=[])
    p.add_argument("--models-url", dest="models_url")
    p.add_argument("--chat-url", dest="chat_url",
                   help="full completion endpoint (for services with no /chat/completions)")
    p.add_argument("--chat-path", dest="chat_path",
                   help="completion path appended to --base-url")
    p.add_argument("--name")
    p.add_argument("--auth", choices=("none", "apiKey", "token"), default="none")
    p.add_argument("--api-key-env", dest="api_key_env")
    p.add_argument("--local", action="store_true")
    p.add_argument("--no-enable", action="store_true")

    p = add("remove", cmd_remove, "remove a provider from this project")
    p.add_argument("provider")
    p.add_argument("--purge-key", action="store_true")

    p = add("enable", cmd_enable, "enable a configured provider")
    p.add_argument("provider")
    p.set_defaults(enable=True)
    p = add("disable", cmd_enable, "disable a configured provider")
    p.add_argument("provider")
    p.set_defaults(enable=False)

    p = add("key", cmd_key, "store / clear / inspect a provider credential (never printed)")
    p.add_argument("key_command", choices=("set", "clear", "status"))
    p.add_argument("provider")
    p.add_argument("--from-env", dest="from_env")

    p = add("account", cmd_account,
            "vendor-mediated account login / status / logout (no password handled here)")
    p.add_argument("account_command", choices=("login", "status", "logout", "list"))
    p.add_argument("provider", nargs="?", default="")

    p = add("team", cmd_team,
            "scan available agents, then form the task team the user approved")
    p.add_argument("team_command", choices=("scan", "add", "decline", "show", "clear"))
    p.add_argument("targets", nargs="*", default=[])
    p.add_argument("--detect", action="append", default=[],
                   help="an extra local OpenAI-compatible base URL to probe")
    p.add_argument("--no-local", action="store_true",
                   help="do not probe the common local ports")
    p.add_argument("--allow-unverified", action="store_true",
                   help="approve a provider that publishes no model listing")
    p.add_argument("--timeout", type=int, default=5)

    p = add("list", cmd_list, "the project's model catalog with availability")
    p.add_argument("--provider")
    p.add_argument("--usable", action="store_true")

    p = add("show", cmd_show, "details for one model id")
    p.add_argument("model")

    p = add("discover", cmd_discover, "fetch a provider's live model listing")
    p.add_argument("provider")
    p.add_argument("--timeout", type=int, default=20)

    p = add("test", cmd_test, "verify a provider or model is reachable")
    p.add_argument("target")
    p.add_argument("--generate", action="store_true",
                   help="spend one small completion (needed when no listing exists)")
    p.add_argument("--timeout", type=int, default=30)

    p = add("use", cmd_use, "switch the model a role uses")
    p.add_argument("role")
    p.add_argument("model")

    p = add("route", cmd_route, "choose a model for a role (quota / capability / health)")
    p.add_argument("--role", required=True)
    p.add_argument("--needs", action="append", default=[],
                   help="comma list: vision, reasoning, min-context=NNN")
    p.add_argument("--exclude-family", dest="exclude_family", action="append", default=[])
    p.add_argument("--producer", help="the producing model id; its family is excluded "
                                      "from an independent review")
    p.add_argument("--pin", help="use exactly this id")
    p.add_argument("--allow-unknown-family", dest="allow_unknown_family",
                   action="store_true",
                   help="let a model whose family cannot be established serve as an "
                        "independent review (it cannot be trusted to be independent)")
    p.add_argument("--no-quota", action="store_true",
                   help="do not read the codex quota pool (no subprocess)")

    p = add("chains", cmd_chains, "named fallback chains")
    p.add_argument("chain_command", choices=("list", "show", "set", "remove"))
    p.add_argument("name", nargs="?", default="")
    p.add_argument("--models", action="append", default=[])
    p.add_argument("--strategy", choices=("fallback", "round-robin", "smart", "pace"))
    p.add_argument("--sticky", type=int, default=1)
    p.add_argument("--no-quota", action="store_true")

    p = add("call", cmd_call, "call one model, a chain, or the routed model for a role")
    p.add_argument("--model")
    p.add_argument("--chain")
    p.add_argument("--role")
    p.add_argument("--milestone")
    p.add_argument("--work-package", dest="work_package")
    p.add_argument("--produce-artifact", dest="produce_artifact")
    p.add_argument("--change", help="declared change kind for a governed production call")
    p.add_argument("--subject", help="decision subject for a declared change")
    p.add_argument("--why-unclosed", dest="why_unclosed")
    p.add_argument("--budget-change", dest="budget_change")
    p.add_argument("--produce-request-id", dest="produce_request_id")
    p.add_argument("--producer", help="producer model id for an independent plan-review")
    p.add_argument("--schema")
    p.add_argument("--result-path", dest="result_path")
    p.add_argument("--envelope")
    p.add_argument("--prompt-file", dest="prompt_file")
    p.add_argument("--prompt")
    p.add_argument("--system")
    p.add_argument("--output")
    p.add_argument("--max-tokens", dest="max_tokens", type=int)
    p.add_argument("--timeout", type=int)
    p.add_argument("--sandbox", choices=("read-only", "workspace-write", "danger-full-access"))
    p.add_argument("--request-id", dest="request_id")
    p.add_argument("--needs", action="append", default=[])
    p.add_argument("--exclude-family", dest="exclude_family", action="append", default=[])
    p.add_argument("--allow-unknown-family", dest="allow_unknown_family",
                   action="store_true")
    p.add_argument("--no-quota", action="store_true")
    p.add_argument("--dry-run", dest="dry_run", action="store_true")

    p = add("plan", cmd_plan,
            "DeepSeek plan brief: requirements -> research checklist for the supervisor to draft")
    p.add_argument("--requirements", help="requirements file")
    p.add_argument("--requirements-text", dest="requirements_text")
    p.add_argument("--planner", help="planning lane is fixed to dsh (DeepSeek supervisor)")
    p.add_argument("--output", help="default <project>/_work/plan/plan.md")
    p.add_argument("--system")
    p.add_argument("--max-tokens", dest="max_tokens", type=int, default=8192)
    p.add_argument("--timeout", type=int, default=900)
    p.add_argument("--sandbox", choices=("read-only", "workspace-write", "danger-full-access"),
                   default="read-only")
    p.add_argument("--request-id", dest="request_id")
    p.add_argument("--no-quota", action="store_true")
    p.add_argument("--dry-run", dest="dry_run", action="store_true")

    add("health", cmd_health, "provider health, cooldowns and usage")
    p = add("budget", cmd_budget, "declared budgets and the codex quota pool")
    p.add_argument("--no-quota", action="store_true")
    add("doctor", cmd_doctor, "check config, credentials, lanes and the protected paths")
    return parser


def _admin_guard(args):
    """L1/L3 governance check for model/credential administration (disabled = no-op)."""
    command = getattr(args, "command", "")
    op = subject = None
    if command in ("add", "add-custom", "remove", "enable", "disable"):
        op, subject = "model-add", getattr(args, "provider", None) or getattr(args, "id", None)
    elif command == "init" and getattr(args, "with_local", False):
        op, subject = "model-add", "local"
    elif command == "team" and getattr(args, "team_command", None) in ("add", "clear"):
        op, subject = "permission", "team"
    elif command == "chains" and getattr(args, "chain_command", None) in ("set", "remove"):
        op, subject = "model-use", getattr(args, "name", None)
    elif command == "key" and getattr(args, "key_command", None) in ("set", "clear"):
        op, subject = "permission", "key:" + str(getattr(args, "provider", ""))
    elif command == "account" and getattr(args, "account_command", None) in ("login", "logout"):
        op, subject = "permission", "account:" + str(getattr(args, "provider", ""))
    elif command == "use":
        op, subject = "model-use", getattr(args, "role", None)
    elif command in ("discover", "test"):
        op, subject = "model-use", None
    if not op:
        return 0
    try:
        import authority  # noqa: PLC0415
        code, info = authority.guard(project_of(args), op, subject=subject)
    except ImportError:
        markers = common.governance_markers(project_of(args))
        if markers.get("enabled") or markers.get("any_file"):
            return fail("authority (3): governance is enabled but authority.py is "
                        "unavailable", 3)
        return 0
    if code != 0:
        return fail(f"authority ({code}): {info.get('reason') or info.get('message')}", code)
    return 0


def main():
    args = build_parser().parse_args()
    try:
        cfg_mod.ensure_project(project_of(args))
        guard_code = _admin_guard(args)
        if guard_code:
            return guard_code
        return args.func(args)
    except cfg_mod.ConfigError as exc:
        return fail(str(exc), 2)
    except model_route.RouteError as exc:
        return fail(str(exc), 3)
    except KeyboardInterrupt:
        return fail("interrupted", 1)


if __name__ == "__main__":
    sys.exit(main())

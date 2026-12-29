#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Offline self-test for the v3.4.2 Gemini lane, background launch, exact model, and fail-closed policy."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import antigravity_local as ag  # noqa: E402
import gate_common  # noqa: E402
import model_config  # noqa: E402
import model_route  # noqa: E402
import role_policy  # noqa: E402
import run_gemini  # noqa: E402
import run_gpt  # noqa: E402

PASSED = 0
FAILED = 0


def check(name, condition, detail=""):
    global PASSED, FAILED
    if condition:
        PASSED += 1
        print(f"[OK] {name}")
    else:
        FAILED += 1
        print(f"[FAIL] {name}: {detail}")


def main():
    tmp = tempfile.mkdtemp(prefix="coord-gemini-selftest-")
    os.environ["COORD_MODELS_HOME"] = os.path.join(tmp, "models-home")
    project = os.path.join(tmp, "project")
    os.makedirs(project, exist_ok=True)
    cfg, _ = model_config.load_config(project)
    state = model_config.load_state(project)

    defaults = {
        "produce": "gemini:auto", "vision": "gemini:auto", "plan": "dsh:auto",
        "review": "codex:gpt-6.2-sol", "plan-review": "codex:gpt-6.2-sol",
        "lead": "dsh:auto",
        "mechanical": "dsh:auto",
    }
    for role, wanted in defaults.items():
        plan = model_route.route(cfg, state, role, project=project, read_quota=False)
        check(f"default route {role} -> {wanted}", plan["primary"]["id"] == wanted,
              f"got {plan['primary']['id']}")

    plan_prod = model_route.route(cfg, state, "produce", project=project, read_quota=False)
    check("produce catalog model is Gemini 4 Hydrogen (auto)",
          plan_prod["primary"]["lane"] == "gemini" and plan_prod["primary"]["family"] == "google"
          and plan_prod["primary"]["effort"] == "medium")
    plan_rev = model_route.route(cfg, state, "review", project=project, read_quota=False)
    check("review is GPT-6.2 Sol medium", plan_rev["primary"]["model"] == "gpt-6.2-sol"
          and plan_rev["primary"]["effort"] == "medium")
    profiles = cfg.get("model_profiles") or {}
    check("identity: human is project owner with final approval",
          profiles.get("human", {}).get("role") == "project_owner"
          and profiles.get("human", {}).get("authority")
          == "major_decisions_and_final_approval")
    check("identity: DeepSeek is execution_supervisor with zero production share",
          profiles.get("deepseek", {}).get("role") == "execution_supervisor"
          and profiles.get("deepseek", {}).get("secondary_role") is None
          and profiles.get("deepseek", {}).get("production_share") == 0.0)
    check("identity: Gemini is primary production plus technical research and solution design engineer",
          profiles.get("gemini", {}).get("role")
          == "primary_production_engineer+technical_research_and_solution_design_engineer")
    check("identity: GPT is independent supervisor plus strategic advisor",
          profiles.get("gpt", {}).get("role")
          == "independent_supervisor+strategic_advisor"
          and profiles.get("gpt", {}).get("produces_by_default") is False)
    complex_rev = model_route.route(cfg, state, "review", pin="codex:gpt-6.3-astra", project=project, read_quota=False)
    check("review allows same-lane GPT-6.3 Astra escalation", complex_rev["primary"]["model"] == "gpt-6.3-astra")
    complex_prod = model_route.route(cfg, state, "produce", pin="gemini:gemini-4-carbon-high", project=project, read_quota=False)
    check("produce allows same-lane Gemini 4 Carbon escalation",
          complex_prod["primary"]["id"] == "gemini:gemini-4-carbon-high" and complex_prod["primary"]["effort"] == "high")

    for role, pin in (("produce", "dsh:auto"), ("produce", "codex:auto"), ("review", "gemini:auto"),
                      ("plan", "gemini:auto"), ("plan", "codex:auto"),
                      ("plan-review", "gemini:auto"), ("lead", "codex:auto")):
        try:
            model_route.route(cfg, state, role, pin=pin, project=project, read_quota=False)
            check(f"policy denies {role} on {pin}", False, "route succeeded")
        except model_route.RouteError as exc:
            check(f"policy denies {role} on {pin}", "policy_denied" in str(exc), str(exc))

    # plan-review excludes the actual producer family
    pr_dsh = model_route.route(cfg, state, "plan-review", exclude_families=("deepseek",),
                               project=project, read_quota=False)
    check("plan-review of a DeepSeek plan selects GPT strategic advisor",
          pr_dsh["primary"]["id"] == "codex:gpt-6.2-sol", str(pr_dsh["primary"]))
    try:
        model_route.route(cfg, state, "plan-review", exclude_families=("openai",),
                          project=project, read_quota=False)
        check("plan-review refuses a GPT-authored plan", False, "route succeeded")
    except model_route.RouteError as exc:
        check("plan-review refuses a GPT-authored plan",
              "no usable model" in str(exc) and "openai" in str(exc), str(exc))

    # Protected HTTP families have no second path, even with the legacy flag.
    cfg2, _ = model_config.load_config(project)
    cfg2.setdefault("providers", {})["google"] = {
        "enabled": True, "models": ["gemini-3.8-flash"], "allowProtectedFamily": True,
        "baseUrl": "https://generativelanguage.googleapis.com",
    }
    entries = model_route.catalog(cfg2, state, project)
    g = next((e for e in entries if e["provider"] == "google"), None)
    check("protected Google HTTP row exists and is unusable", bool(g) and g["usable"] is False
          and "protected family" in str(g.get("reason")), str(g and g.get("reason")))
    check("family_of gemini lane is google",
          gate_common.family_of("gemini:auto", project).get("family") == "google")
    check("family_of gemini record slug is google",
          gate_common.family_of("gemini:gemini-4-hydrogen-medium", project).get("family") == "google")

    # Effort ↔ model resolution contract
    resolved = ag.resolve_model("auto", "low")
    check("gemini:auto low -> hydrogen-low", resolved == ("gemini-4-hydrogen-low", "low", "effort"), str(resolved))
    resolved = ag.resolve_model("auto", None)
    check("gemini:auto default -> hydrogen-medium", resolved[0] == "gemini-4-hydrogen-medium" and resolved[1] == "medium")
    resolved = ag.resolve_model("auto", "high")
    check("gemini:auto high -> carbon-high", resolved[0] == "gemini-4-carbon-high" and resolved[1] == "high")
    resolved = ag.resolve_model("gemini-4-carbon-medium", "medium")
    check("explicit carbon-medium effort medium accepted", resolved[0] == "gemini-4-carbon-medium")
    for model, effort in (("gemini-4-carbon-high", "low"), ("gemini-4-hydrogen-medium", "low"), ("auto", "xhigh")):
        try:
            ag.resolve_model(model, effort)
            check(f"mismatch {model}/{effort} rejected", False, "accepted")
        except ag.AntigravityError as exc:
            check(f"mismatch {model}/{effort} rejected", exc.code == "effort_model_mismatch", str(exc))

    # Role policy helpers
    check("run_gemini denies plan/review/plan-review", all(run_gemini.role_policy_problem(r) is not None
          for r in ("plan", "review", "plan-review")))
    check("run_gemini allows only produce/probe", all(run_gemini.role_policy_problem(r) is None
          for r in ("produce", "probe")))
    check("run_gpt denies plan and produce", all(run_gpt.role_policy_problem(r) is not None
          for r in ("plan", "produce")))
    check("run_gpt allows only review/plan-review/probe",
          all(run_gpt.role_policy_problem(r) is None
              for r in ("review", "plan-review", "probe")))
    check("role_lane_allowed produce gemini only (not dsh/codex)",
          model_config.role_lane_allowed("produce", "gemini")
          and not model_config.role_lane_allowed("produce", "dsh")
          and not model_config.role_lane_allowed("produce", "codex"))
    check("role lanes: DeepSeek plans, GPT review/plan-review, Gemini produces",
          model_config.role_lane_allowed("plan", "dsh")
          and not model_config.role_lane_allowed("plan", "codex")
          and model_config.role_lane_allowed("review", "codex")
          and model_config.role_lane_allowed("plan-review", "codex")
          and not model_config.role_lane_allowed("plan-review", "gemini"))
    check("role_policy.FALLBACK_REASONS has the 3 closed fallback reasons",
          role_policy.FALLBACK_REASONS == ("unavailable", "quota_exhausted", "repeated_failure"))
    check("role_policy forbids GPT remediation under all circumstances",
          role_policy.ROLE_OWNERS["gpt"]["can_remediate"] is False
          and not role_policy.can_remediate("gemini", "gpt")
          and not role_policy.can_remediate("gemini", "codex:gpt-6.2-sol", "unavailable"))

    # Transcript parser: complete JSONL, nonce-bound, terminal PLANNER_RESPONSE only.
    tr = Path(tmp) / "transcript_full.jsonl"
    nonce = "n-123"
    def step(idx, typ, content="", source="MODEL", status="DONE", **extra):
        return {"step_index": idx, "type": typ, "source": source, "status": status,
                "content": content, **extra}
    good = [step(0, "USER_INPUT", f"<USER_REQUEST>hi {nonce}</USER_REQUEST>", source="USER_EXPLICIT"),
            step(1, "PLANNER_RESPONSE", '{"a":1}', model="gemini-4-hydrogen-medium")]
    tr.write_text("\n".join(json.dumps(x) for x in good) + "\n", encoding="utf-8")
    final, steps, meta = ag.parse_transcript_full(tr, nonce=nonce)
    check("valid transcript returns final response and planner_models",
          final == '{"a":1}' and len(steps) == 2
          and meta.get("planner_models") == ["gemini-4-hydrogen-medium"])

    # Exact model verification across PLANNER_RESPONSE steps
    ok_m, got_m, err_m = run_gemini.verify_gemini_planner_models(
        ["gemini-4-hydrogen-medium", "gemini-4-hydrogen-medium"],
        "gemini-4-hydrogen-medium",
    )
    check("verify_gemini_planner_models accepts matching steps",
          ok_m and got_m == "gemini-4-hydrogen-medium" and err_m is None)
    for label, models_list in (
        ("empty list", []),
        ("missing/blank model", ["gemini-4-hydrogen-medium", ""]),
        ("wrong model", ["gemini-4-hydrogen-medium", "gemini-4-carbon-high"]),
    ):
        ok_bad, _, err_bad = run_gemini.verify_gemini_planner_models(models_list, "gemini-4-hydrogen-medium")
        check(f"verify_gemini_planner_models rejects {label}",
              (not ok_bad) and "model_mismatch" in str(err_bad), str(err_bad))
    for label, content, error in (
        ("unterminated tail", "\n".join(json.dumps(x) for x in good), "incomplete"),
        ("missing nonce", json.dumps(good[1]) + "\n", "protocol_mismatch"),
    ):
        tr.write_text(content if content.endswith("\n") else content, encoding="utf-8")
        try:
            ag.parse_transcript_full(tr, nonce=nonce)
            check(f"transcript rejects {label}", False, "accepted")
        except ag.AntigravityError as exc:
            check(f"transcript rejects {label}", exc.code == error, f"{exc.code}: {exc.message}")
    tr.write_text(json.dumps(good[0]) + "\n{\"step_index\":1,\"type\":\"PLANNER_RESPONSE\"}\n", encoding="utf-8")
    try:
        ag.parse_transcript_full(tr, nonce=nonce)
        check("transcript rejects incomplete response", False, "accepted")
    except ag.AntigravityError as exc:
        check("transcript rejects incomplete response", exc.code == "incomplete", str(exc))
    tr.write_text("\n".join(json.dumps(x) for x in good) + "\n" + "{bad\n", encoding="utf-8")
    try:
        ag.parse_transcript_full(tr, nonce=nonce)
        check("transcript rejects malformed JSONL", False, "accepted")
    except ag.AntigravityError as exc:
        check("transcript rejects malformed JSONL", exc.code == "protocol_mismatch", str(exc))
    bad_trunc = [step(0, "USER_INPUT", nonce, source="USER_EXPLICIT"),
                 step(1, "PLANNER_RESPONSE", "abc <truncated 10 bytes>")]
    tr.write_text("\n".join(json.dumps(x) for x in bad_trunc) + "\n", encoding="utf-8")
    try:
        ag.parse_transcript_full(tr, nonce=nonce)
        check("transcript rejects truncation marker", False, "accepted")
    except ag.AntigravityError as exc:
        check("transcript rejects truncation marker", exc.code == "protocol_mismatch", str(exc))

    # Hub discovery: filename PID, payload PID, image, version, freshness, port ownership.
    app = Path(tmp) / "app"; daemon = app / "daemon"; daemon.mkdir(parents=True)
    install = Path(tmp) / "install"; (install / "resources" / "bin").mkdir(parents=True)
    ls_image = install / "resources" / "bin" / "language_server.exe"
    ls_image.write_bytes(b"")
    (install / "version").write_text("2.43.1\n", encoding="utf-8")
    now = time.time()
    hub = daemon / "hub_5555.json"
    hub.write_text(json.dumps({"pid": 4242, "httpPort": 5555, "csrfToken": "secret-csrf-xyz",
                               "lsVersion": "2.43.1"}), encoding="utf-8")
    os.utime(hub, (now, now))
    with mock.patch.object(ag, "_process_info_windows", return_value=(str(ls_image), now - 5)), \
         mock.patch.object(ag, "_tcp_ports_for_pid", return_value={5555}), \
         mock.patch.object(ag, "_list_antigravity_processes", return_value=[]):
        rt = ag.discover_runtime(app_root=app)
        check("live hub discovered", rt["port"] == 5555 and rt["version"] == "2.43.1"
              and rt["language_server"] == os.path.realpath(str(ls_image)))
    with mock.patch.object(ag, "_process_info_windows", return_value=(str(ls_image), now - 5)), \
         mock.patch.object(ag, "_tcp_ports_for_pid", return_value={9999}), \
         mock.patch.object(ag, "_list_antigravity_processes", return_value=[]):
        try:
            ag.discover_runtime(app_root=app); check("port owner mismatch rejected as instance_invalid", False, "accepted")
        except ag.AntigravityError as exc:
            check("port owner mismatch rejected as instance_invalid", exc.code == "instance_invalid", str(exc))
    with mock.patch.object(ag, "_process_info_windows", return_value=(str(ls_image), now + 30)), \
         mock.patch.object(ag, "_tcp_ports_for_pid", return_value={5555}), \
         mock.patch.object(ag, "_list_antigravity_processes", return_value=[]):
        try:
            ag.discover_runtime(app_root=app); check("stale hub / PID reuse rejected as not_running", False, "accepted")
        except ag.AntigravityError as exc:
            check("stale hub / PID reuse rejected as not_running", exc.code == "not_running", str(exc))
    with mock.patch.object(ag, "_process_info_windows", return_value=(str(Path(tmp) / "other.exe"), now - 5)), \
         mock.patch.object(ag, "_tcp_ports_for_pid", return_value={5555}), \
         mock.patch.object(ag, "_list_antigravity_processes", return_value=[]):
        try:
            ag.discover_runtime(app_root=app); check("non-language_server image rejected as instance_invalid", False, "accepted")
        except ag.AntigravityError as exc:
            check("non-language_server image rejected as instance_invalid", exc.code == "instance_invalid", str(exc))
    hub.write_text(json.dumps({"pid": 4242, "httpPort": 9999, "csrfToken": "secret-csrf-xyz",
                               "lsVersion": "2.43.1"}), encoding="utf-8")
    try:
        with mock.patch.object(ag, "_process_info_windows", return_value=(str(ls_image), now - 5)), \
             mock.patch.object(ag, "_tcp_ports_for_pid", return_value={5555}), \
             mock.patch.object(ag, "_list_antigravity_processes", return_value=[]):
            ag.discover_runtime(app_root=app); check("hub filename port mismatch rejected as instance_invalid", False, "accepted")
    except ag.AntigravityError as exc:
        check("hub filename port mismatch rejected as instance_invalid", exc.code == "instance_invalid", str(exc))

    # Hub state distinction: starting vs orphaned language_server vs corrupt dead hub
    app_start = Path(tmp) / "app_start"; (app_start / "daemon").mkdir(parents=True)
    ag_exe = install / "Antigravity.exe"
    ag_exe.write_bytes(b"")
    with mock.patch.object(ag, "_process_command_lines", return_value={7101: f'"{ag_exe}" --user-data-dir "{app_start}"'}):
        try:
            ag.discover_runtime(
                app_root=app_start,
                process_lister=lambda: [{"pid": 7101, "name": "Antigravity.exe", "exe_path": str(ag_exe)}],
            )
            check("Antigravity.exe without hub reports starting", False, "accepted")
        except ag.AntigravityError as exc:
            check("Antigravity.exe without hub reports starting", exc.code == "starting", str(exc))
        try:
            ag.discover_runtime(
                app_root=app_start,
                process_lister=lambda: [{"pid": 7102, "name": "language_server.exe", "exe_path": str(ls_image),
                                         "command_line": f'"{ls_image}" --user-data-dir "{app_start}"'}],
            )
            check("orphaned language_server.exe reports instance_invalid", False, "accepted")
        except ag.AntigravityError as exc:
            check("orphaned language_server.exe reports instance_invalid", exc.code == "instance_invalid", str(exc))
    (app_start / "daemon" / "hub_5556.json").write_text("{corrupt", encoding="utf-8")
    try:
        ag.discover_runtime(app_root=app_start, process_lister=lambda: [])
        check("corrupt hub without live processes reports not_running", False, "accepted")
    except ag.AntigravityError as exc:
        check("corrupt hub without live processes reports not_running", exc.code == "not_running", str(exc))

    # Hidden-window background startup (ensure_background_runtime & _clean_launch_env)
    cleaned_env = ag._clean_launch_env({
        "ELECTRON_RUN_AS_NODE": "1",
        "electron_ozone_platform_hint": "auto",
        "PATH": "C:\\Windows",
    })
    check("_clean_launch_env strips Electron override vars",
          "ELECTRON_RUN_AS_NODE" not in cleaned_env
          and not any(k.upper() == "ELECTRON_OZONE_PLATFORM_HINT" for k in cleaned_env)
          and cleaned_env.get("PATH") == "C:\\Windows")

    if os.name == "nt":
        bg_root = Path(tmp) / "bg_app"; (bg_root / "daemon").mkdir(parents=True)
        bg_hub = bg_root / "daemon" / "hub_5560.json"
        spawn_calls = []

        class FakeProc:
            def __init__(self, pid=8801, returncode=None):
                self.pid = pid
                self.returncode = returncode
            def poll(self):
                return self.returncode

        def fake_popen_cold(cmd, **kwargs):
            spawn_calls.append({"cmd": cmd, **kwargs})
            bg_hub.write_text(json.dumps({"pid": 8802, "httpPort": 5560, "csrfToken": "bg-csrf-token",
                                          "lsVersion": "2.43.1"}), encoding="utf-8")
            os.utime(bg_hub, (now, now))
            return FakeProc(pid=8801)

        def bg_procs():
            if not spawn_calls:
                return []
            return [
                {"pid": 8801, "name": "Antigravity.exe", "exe_path": str(ag_exe),
                 "command_line": f'"{ag_exe}" --user-data-dir "{bg_root}"'},
                {"pid": 8802, "name": "language_server.exe", "exe_path": str(ls_image),
                 "command_line": f'"{ls_image}" --user-data-dir "{bg_root}"'},
            ]

        class FakeClientOK:
            def __init__(self, rt_obj): pass
            def handshake(self): return {}

        us_egress = lambda: {"ok": True, "country": "US", "ip": "94.26.31.184", "city": "Los Angeles", "proxy": "http://127.0.0.1:7897"}
        cn_egress = lambda: {"ok": True, "country": "CN", "ip": "1.2.3.4", "city": "Tokyo", "proxy": "http://127.0.0.1:7897"}
        bad_egress = lambda: {"ok": False, "error": "proxy down"}

        with mock.patch.dict(os.environ, {"ELECTRON_RUN_AS_NODE": "1"}), \
             mock.patch.object(ag, "find_antigravity_executable", return_value=str(ag_exe)), \
             mock.patch.object(ag, "_process_info_windows", return_value=(str(ls_image), now - 5)), \
             mock.patch.object(ag, "_tcp_ports_for_pid", return_value={5560}), \
             mock.patch.object(ag, "AntigravityClient", FakeClientOK):
            rt_bg = ag.ensure_background_runtime(
                app_root=bg_root,
                timeout=3.0,
                poll_interval=0.05,
                egress_fn=us_egress,
                process_lister=bg_procs,
                popen_fn=fake_popen_cold,
                window_handles_fn=lambda pids: {},
            )
            si = spawn_calls[0]["startupinfo"]
            check("ensure_background_runtime cold-starts hidden window without ELECTRON_RUN_AS_NODE or --no-sandbox",
                  len(spawn_calls) == 1
                  and spawn_calls[0]["cmd"] == [str(ag_exe)]
                  and "ELECTRON_RUN_AS_NODE" not in spawn_calls[0]["env"]
                  and bool(si.dwFlags & ag.subprocess.STARTF_USESHOWWINDOW)
                  and si.wShowWindow == ag._SW_HIDE
                  and spawn_calls[0]["creationflags"] == ag._CREATE_NO_WINDOW
                  and rt_bg["port"] == 5560)

            # Reuse already-healthy runtime without spawning a second process
            spawn_calls_before = len(spawn_calls)
            rt_reused = ag.ensure_background_runtime(
                app_root=bg_root,
                timeout=2.0,
                poll_interval=0.05,
                egress_fn=us_egress,
                process_lister=bg_procs,
                popen_fn=fake_popen_cold,
                window_handles_fn=lambda pids: {},
            )
            check("ensure_background_runtime reuses healthy runtime without spawning",
                  len(spawn_calls) == spawn_calls_before and rt_reused["port"] == 5560)

        # Fail-closed cases for ensure_background_runtime (no_auto_launch, CN egress, unverified egress, visible window, premature exit)
        cold_root = Path(tmp) / "bg_cold"; (cold_root / "daemon").mkdir(parents=True)
        for label, kw, expected_code in (
            ("no_auto_launch=True", {"no_auto_launch": True, "egress_fn": us_egress}, "not_running"),
            ("CN egress before launch", {"egress_fn": cn_egress}, "location_cn"),
            ("unverified egress before launch", {"egress_fn": bad_egress}, "egress_unverified"),
        ):
            never_spawn = []
            try:
                with mock.patch.object(ag, "find_antigravity_executable", return_value=str(ag_exe)):
                    ag.ensure_background_runtime(
                        app_root=cold_root,
                        timeout=1.0,
                        poll_interval=0.05,
                        process_lister=lambda: [],
                        popen_fn=lambda *a, **k: never_spawn.append(1) or FakeProc(),
                        window_handles_fn=lambda pids: {},
                        **kw,
                    )
                check(f"ensure_background_runtime fails closed on {label}", False, "accepted")
            except ag.AntigravityError as exc:
                check(f"ensure_background_runtime fails closed on {label}",
                      exc.code == expected_code and len(never_spawn) == 0, f"{exc.code}: {exc}")

        # Visible interactive window detected during startup polling -> interactive_window_detected
        try:
            with mock.patch.object(ag, "find_antigravity_executable", return_value=str(ag_exe)):
                ag.ensure_background_runtime(
                    app_root=cold_root,
                    timeout=1.0,
                    poll_interval=0.05,
                    egress_fn=us_egress,
                    process_lister=lambda: [],
                    popen_fn=lambda *a, **k: FakeProc(pid=8810),
                    window_handles_fn=lambda pids: {8810: 123456},
                )
            check("ensure_background_runtime rejects visible interactive window", False, "accepted")
        except ag.AntigravityError as exc:
            check("ensure_background_runtime rejects visible interactive window",
                  exc.code == "interactive_window_detected", f"{exc.code}: {exc}")

        # Premature process exit -> background_launch_failed
        try:
            with mock.patch.object(ag, "find_antigravity_executable", return_value=str(ag_exe)):
                ag.ensure_background_runtime(
                    app_root=cold_root,
                    timeout=1.0,
                    poll_interval=0.05,
                    egress_fn=us_egress,
                    process_lister=lambda: [],
                    popen_fn=lambda *a, **k: FakeProc(pid=8811, returncode=1),
                    window_handles_fn=lambda pids: {},
                )
            check("ensure_background_runtime fails closed on premature exit", False, "accepted")
        except ag.AntigravityError as exc:
            check("ensure_background_runtime fails closed on premature exit",
                  exc.code == "background_launch_failed", f"{exc.code}: {exc}")

    # Nonce lookup & honest reuse_supported=False reporting
    check("REUSE_SUPPORTED is honestly False", ag.REUSE_SUPPORTED is False and bool(ag.REUSE_LIMITATION))
    nonce_root = Path(tmp) / "nonce_app"
    tr_dir = nonce_root / "brain" / "conv-abc-123" / ".system_generated" / "logs"
    tr_dir.mkdir(parents=True)
    (tr_dir / "transcript_full.jsonl").write_text(
        json.dumps(step(0, "USER_INPUT", "<USER_REQUEST>nonce=nonce-xyz-999</USER_REQUEST>", source="USER_EXPLICIT")) + "\n",
        encoding="utf-8",
    )
    found_conv = ag.find_conversation_by_nonce({"transcript_root": str(nonce_root / "brain")}, "nonce-xyz-999")
    check("find_conversation_by_nonce locates conversation and preserves reuse_supported=False",
          found_conv.get("found") is True
          and found_conv.get("conversation_id") == "conv-abc-123"
          and found_conv.get("reuse_supported") is False)
    with mock.patch.object(ag, "discover_runtime", side_effect=ag.AntigravityError("not_running", "offline")):
        st_off = ag.status_summary(nonce="nonce-xyz-999")
        check("status_summary fails closed when offline",
              st_off.get("ok") is False and st_off.get("code") == "not_running"
              and st_off.get("reuse_supported") is False)

    # RPC no-redirect and redaction
    class FakeResponse:
        def __init__(self, status, body):
            self.status = status; self._body = body.encode("utf-8")
        def read(self, n=-1): return self._body
    class FakeConn:
        response = FakeResponse(200, "{}")
        def __init__(self, host, port, timeout=None): self.host, self.port = host, port
        def request(self, method, path, body=None, headers=None): self.headers = headers
        def getresponse(self): return FakeConn.response
        def close(self): pass
    runtime = {"port": 5555, "csrf_token": "secret-token-123"}
    for status, expected in ((302, "protocol_mismatch"), (404, "protocol_mismatch"),
                             (403, "location_or_permission")):
        FakeConn.response = FakeResponse(status, '{"error":"bad secret-token-123 location CN"}')
        with mock.patch.object(ag.http.client, "HTTPConnection", FakeConn):
            try:
                ag.AntigravityClient(runtime)._request("product.v1.ConversationService", "ListConversations", {})
                check(f"RPC status {status} rejected", False, "accepted")
            except ag.AntigravityError as exc:
                check(f"RPC status {status} rejected", exc.code == expected and "secret-token-123" not in str(exc),
                      f"{exc.code}: {exc}")

    # Output confinement, JSON extraction, binding hash
    rid = "R20261227-test"
    allowed_ok = os.path.join(project, "_work", "out", rid, "payload.md")
    check("request-owned output allowed", run_gemini.allowed_output_path(project, rid, "produce", allowed_ok).endswith("payload.md"))
    try:
        run_gemini.allowed_output_path(project, rid, "produce", os.path.join(project, "outside.md"))
        check("outside output rejected", False, "accepted")
    except ValueError:
        check("outside output rejected", True)
    check("fenced review JSON extracted", run_gemini.extract_json_message('```json\n{"a":1}\n```') == {"a": 1})
    try:
        run_gemini.extract_json_message("not json")
        check("non-JSON review rejected", False, "accepted")
    except ValueError:
        check("non-JSON review rejected", True)
    record = {"request_id": rid, "work_package": "WP1", "produce_artifact": "a.py",
              "produce_artifact_hash": "h", "final_message_sha256": "f", "events_sha256": "e",
              "transcript_path": "t", "transcript_sha256": "th", "conversation_id": "c",
              "binding_nonce": "n", "model": "gemini:gemini-4-hydrogen-medium", "started_at": "s",
              "finished_at": "z", "produce_request_id": "P1", "envelope_sha256": "env",
              "result_sha256": "res"}
    b = run_gemini.build_binding("produce", record, "hello")
    check("binding hash is canonical and reproducible",
          b["binding_sha256"] == run_gemini.build_binding("produce", record, "hello")["binding_sha256"]
          and b["final_message_sha256"] == ag.sha256_text("hello"))

    # Startup preflight: CN-classified proxy egress and fresh CN refusal logs are excluded
    # (session-8c514429: JP node exit IP was classified CN; switching to US LA fixed Gemini).
    app2 = Path(tmp) / "app2"; app2.mkdir()
    logdir = Path(tmp) / "Roaming" / "logs"; logdir.mkdir(parents=True)
    rt = {"app_root": str(app2), "pid": 9001, "hub_mtime": now, "process_created": now - 10}
    try:
        ag.startup_check(rt, egress_fn=lambda: {"ok": True, "country": "CN", "ip": "1.2.3.4",
                                                "city": "Tokyo", "proxy": "http://127.0.0.1:7897"}, force=True)
        check("startup rejects CN-classified proxy egress", False, "accepted")
    except ag.AntigravityError as exc:
        check("startup rejects CN-classified proxy egress",
              exc.code == "location_cn" and "CN" in exc.message, str(exc))
    okeg = ag.startup_check(rt, egress_fn=lambda: {"ok": True, "country": "US", "ip": "94.26.31.184",
                                                   "city": "Los Angeles", "proxy": "http://127.0.0.1:7897"},
                            force=True)
    check("startup accepts non-CN egress (US LA)", okeg.get("country") == "US" and okeg.get("ok"))
    logfile = logdir / "language_server.log"
    logfile.write_text("ERROR ... User location is not supported for the API use. Detected location: CN\n", encoding="utf-8")
    try:
        ag.startup_check({**rt, "pid": 9002}, egress_fn=lambda: {"ok": True, "country": "US",
                                                                 "ip": "94.26.31.184", "city": "Los Angeles",
                                                                 "proxy": "http://127.0.0.1:7897"}, force=True)
        check("startup rejects fresh Antigravity CN refusal log", False, "accepted")
    except ag.AntigravityError as exc:
        check("startup rejects fresh Antigravity CN refusal log", exc.code == "location_cn", str(exc))
    logfile.unlink()
    try:
        ag.startup_check({**rt, "pid": 9003}, egress_fn=lambda: {"ok": False, "error": "proxy down"}, force=True)
        check("startup fails closed when egress cannot be verified", False, "accepted")
    except ag.AntigravityError as exc:
        check("startup fails closed when egress cannot be verified", exc.code == "egress_unverified", str(exc))

    # Contract anchors
    import subprocess
    done = subprocess.run([sys.executable, os.path.join(HERE, "check_rules.py"), "--root", ROOT],
                          capture_output=True, text=True)
    check("40-rule parent/approval contract verifies", done.returncode == 0 and "40 rules verified" in done.stdout,
          done.stdout + done.stderr)

    print(f"\n{PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

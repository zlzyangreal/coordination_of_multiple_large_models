#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Offline self-test for the aggregate model lane.

Everything runs against two local mock providers, so the suite proves the
*plumbing* without spending a real credential or reaching the internet:

    mock_a  OpenAI Chat Completions, keyless      models: ok / 429 / 400 / flaky
    mock_b  Anthropic Messages, key required      echoes the key in a 401 body
    mock_c  OpenAI Responses, key required        daily budget test

Run: `python scripts/selftest_models.py`. Exit 0 only when every case passes.
The protected lanes are asserted structurally, never executed: `codex:*` must
resolve to a `run_gpt.py` command (dry-run) and `dsh:*` must be refused.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
MODELS = os.path.join(HERE, "models.py")
SKILL = os.path.dirname(HERE)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

PASSED = []
FAILED = []


def check(name, condition, detail=""):
    if condition:
        PASSED.append(name)
        print(f"PASS  {name}")
    else:
        FAILED.append(f"{name}: {detail}")
        print(f"FAIL  {name}  {detail}")


class MockState:
    flaky_hits = 0
    chat_calls = []
    posts = 0
    key_echo_requests = 0
    review_payload = None


class ChatHandler(BaseHTTPRequestHandler):
    """mock_a: keyless OpenAI chat + a tolerant listing."""

    def log_message(self, *_args):
        pass

    def _json(self, status, payload, extra_headers=None):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip("/") == "/v1/models":
            self._json(200, {"data": [{"id": "mock-ok"}, {"id": "mock-429"},
                                      {"id": "mock-400"}, {"id": "mock-flaky"},
                                      {"id": "mock-500"}]})
        elif self.path.rstrip("/") == "/v1/leak/models":
            key = self.headers.get("authorization") or ""
            self._json(401, {"error": {"message": f"invalid api key: {key}"}})
        elif self.path.rstrip("/") == "/v1/echo/models":
            key = self.headers.get("authorization") or ""
            self._json(200, {"data": [{"id": key}]})
        else:
            self._json(404, {"error": {"message": "no such path"}})

    def do_POST(self):
        MockState.posts += 1
        if not self.path.startswith("/v1/chat/completions"):
            self._json(404, {"error": {"message": "no such path"}})
            return
        length = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        model = body.get("model")
        MockState.chat_calls.append({"model": model,
                                     "auth": self.headers.get("authorization"),
                                     "stream": body.get("stream")})
        if model == "mock-429":
            self._json(429, {"error": {"message": "rate limit exceeded; retry later"}},
                       {"Retry-After": "2"})
        elif model == "mock-400":
            self._json(400, {"error": {"message": "invalid request: messages[0] malformed"}})
        elif model == "mock-500":
            self._json(500, {"error": {"message": "internal server error"}})
        elif model == "mock-flaky":
            MockState.flaky_hits += 1
            if MockState.flaky_hits <= 2:
                self._json(500, {"error": {"message": "internal server error"}})
            else:
                self._json(200, {"choices": [{"message": {"content": "flaky recovered"},
                                              "finish_reason": "stop"}],
                                 "usage": {"prompt_tokens": 4, "completion_tokens": 2,
                                           "total_tokens": 6}})
        elif model == "mock-ok":
            self._json(200, {"choices": [{"message": {"content": "hello from mock A"},
                                          "finish_reason": "stop"}],
                             "usage": {"prompt_tokens": 5, "completion_tokens": 2,
                                       "total_tokens": 7}})
        elif model == "mock-review":
            self._json(200, {"choices": [{"message": {
                "content": MockState.review_payload or "{}"},
                "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2,
                          "total_tokens": 7}})
        elif model == "echo-key":
            key = self.headers.get("authorization") or ""
            self._json(200, {"choices": [{"message": {"content": f"your key is {key}"},
                                          "finish_reason": "stop"}],
                             "usage": {"prompt_tokens": 5, "completion_tokens": 2,
                                       "total_tokens": 7}})
        else:
            self._json(404, {"error": {"message": f"model {model} not found"}})


class MessagesHandler(BaseHTTPRequestHandler):
    """mock_b: Anthropic Messages, x-api-key required, echoes a bad key back."""

    def log_message(self, *_args):
        pass

    def _json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip("/") == "/v1/models":
            self._json(200, {"models": [{"name": "claude-mock"}]})
        else:
            self._json(404, {"error": {"message": "no such path"}})

    def do_POST(self):
        length = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        key = self.headers.get("x-api-key") or ""
        MockState.key_echo_requests += 1
        if key != "test-key-1234":
            self._json(401, {"error": {"message": f"invalid api key: {key}"}})
            return
        self._json(200, {"content": [{"type": "text", "text": "anthropic ok"}],
                         "usage": {"input_tokens": 3, "output_tokens": 1},
                         "stop_reason": "end_turn"})


class ResponsesHandler(BaseHTTPRequestHandler):
    """mock_c: OpenAI Responses, Bearer required."""

    def log_message(self, *_args):
        pass

    def _json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        if not str(self.headers.get("authorization") or "").startswith("Bearer resp-key"):
            self._json(401, {"error": {"message": "bad bearer"}})
            return
        self._json(200, {"output": [{"type": "message",
                                     "content": [{"type": "output_text",
                                                  "text": "responses ok"}]}],
                         "usage": {"input_tokens": 4, "output_tokens": 2},
                         "status": "completed"})


def serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, server.server_address[1]


def run(project, args, env):
    proc = subprocess.run([sys.executable, MODELS, "-C", project] + args,
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _patch_config(path, fn):
    with open(path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    fn(cfg)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)


def main():
    work = tempfile.mkdtemp(prefix="coord-models-selftest-")
    home = os.path.join(work, "user-home")
    project = os.path.join(work, "project")
    other = os.path.join(work, "other-project")
    os.makedirs(project)
    os.makedirs(other)
    env = dict(os.environ)
    env.update({
        "COORD_MODELS_HOME": home,
        "TEST_KEY": "test-key-1234",
        "RESP_KEY": "resp-key-5678",
        "LEAK_KEY": "sk-leak-SECRET-9999",
        "PYTHONIOENCODING": "utf-8",
    })

    server_a, port_a = serve(ChatHandler)
    server_b, port_b = serve(MessagesHandler)
    server_c, port_c = serve(ResponsesHandler)
    print(f"mock providers: A={port_a} B={port_b} C={port_c}")
    print(f"project:        {project}")
    try:
        cases(env, project, other, port_a, port_b, port_c)
        extended_cases(env, project, port_a, port_b, port_c)
        team_cases(env, work, port_a, port_b)
        plan_cases(env, work, port_a, port_b)
        gate_cases(env, work, port_a, port_b)
        iteration_cases(env, work)
        orchestration_cases(env, work)
        governance_cases(env, work)
    finally:
        for server in (server_a, server_b, server_c):
            server.shutdown()
            server.server_close()

    print("")
    print(f"{len(PASSED)} passed, {len(FAILED)} failed")
    for failure in FAILED:
        print(f"  FAILED {failure}")
    return 0 if not FAILED else 1


def cases(env, project, other, port_a, port_b, port_c):
    code, out, err = run(project, ["init"], env)
    check("init creates the project config", code == 0
          and os.path.isfile(os.path.join(project, "_work", "models", "config.json")),
          out + err)

    base_a = f"http://127.0.0.1:{port_a}/v1"
    base_b = f"http://127.0.0.1:{port_b}/v1"
    base_c = f"http://127.0.0.1:{port_c}/v1"
    for args in (
        ["add-custom", "mock_a", "--base-url", base_a, "--models",
         "mock-ok,mock-429,mock-400,mock-flaky,mock-500", "--auth", "none"],
        ["add-custom", "mock_b", "--base-url", base_b, "--format", "anthropic-messages",
         "--auth", "apiKey", "--models", "claude-mock"],
        ["add-custom", "mock_c", "--base-url", base_c, "--format", "openai-responses",
         "--auth", "apiKey", "--models", "resp-mock"],
        ["add-custom", "mock_leak", "--base-url", base_b, "--format", "anthropic-messages",
         "--auth", "apiKey", "--models", "claude-mock"],
    ):
        code, out, err = run(project, args, env)
        check(f"configure {args[1]}", code == 0, out + err)
    run(project, ["key", "set", "mock_b", "--from-env", "TEST_KEY"], env)
    run(project, ["key", "set", "mock_c", "--from-env", "RESP_KEY"], env)
    run(project, ["key", "set", "mock_leak", "--from-env", "LEAK_KEY"], env)
    run(project, ["chains", "set", "r429", "--models", "mock_a/mock-429,mock_a/mock-ok"], env)
    run(project, ["chains", "set", "bad400", "--models", "mock_a/mock-400,mock_a/mock-ok"], env)
    config_path = os.path.join(project, "_work", "models", "config.json")
    _patch_config(config_path, lambda cfg: cfg["providers"]["mock_a"].__setitem__(
        "overrides", {model: {"family": "mocklab"} for model in
                      ("mock-ok", "mock-429", "mock-400", "mock-flaky", "mock-500")}))

    code, out, err = run(project, ["list", "--json"], env)
    ids = [entry["id"] for entry in json.loads(out)] if code == 0 else []
    check("catalog carries the protected lanes",
          "codex:auto" in ids and "dsh:auto" in ids, out + err)
    check("catalog carries configured providers", "mock_a/mock-ok" in ids, out + err)

    code, out, err = run(project, ["discover", "mock_a"], env)
    state_file = os.path.join(project, "_work", "models", "state.json")
    state = json.load(open(state_file, encoding="utf-8")) if os.path.isfile(state_file) else {}
    check("discover records a live listing",
          code == 0 and state.get("discovered", {}).get("mock_a", {}).get("ids")
          == ["mock-ok", "mock-429", "mock-400", "mock-flaky", "mock-500"], out + err)

    code, out, err = run(project, ["key", "status", "mock_b", "--json"], env)
    status = json.loads(out) if code == 0 else {}
    check("key status is masked", status.get("hasKey") is True
          and status.get("fingerprint") == "…1234"
          and "test-key-1234" not in out, out + err)

    code, out, err = run(project, ["route", "--role", "review", "--no-quota", "--json"], env)
    plan = json.loads(out) if code == 0 else {}
    check("review defaults to the codex lane",
          code == 0 and plan.get("primary", {}).get("id") == "codex:gpt-6.2-sol"
          and plan["primary"]["family"] == "openai", out + err)

    code, out, err = run(project, ["route", "--role", "review", "--producer", "codex:auto",
                                   "--no-quota", "--json"], env)
    plan = json.loads(out) if code == 0 else {}
    check("a GPT producer cannot be reviewed by the fixed GPT supervisor lane",
          code == 3 and "same family as the producer" in (out + err)
          and "no usable model" in (out + err), out + err)
    code, out, err = run(project, ["route", "--role", "review", "--producer", "gemini:auto",
                                   "--no-quota", "--json"], env)
    plan = json.loads(out) if code == 0 else {}
    check("the GPT supervisor lane reviews a Gemini producer independently",
          code == 0 and plan.get("primary", {}).get("id") == "codex:gpt-6.2-sol", out + err)

    code, out, err = run(project, ["route", "--role", "vision", "--no-quota", "--json"], env)
    plan = json.loads(out) if code == 0 else {}
    check("vision routes to a model that declares vision",
          code == 0 and plan["primary"]["id"] == "gemini:auto", out + err)

    code, out, err = run(project, ["use", "review", "mock_a/mock-ok"], env)
    code2, out2, err2 = run(project, ["route", "--role", "review", "--no-quota", "--json"], env)
    plan = json.loads(out2) if code2 == 0 else {}
    check("a fixed-role lane switch is policy-denied",
          code == 2 and "policy_denied" in (out + err)
          and code2 == 0 and plan.get("primary", {}).get("id") == "codex:gpt-6.2-sol",
          out + err + out2 + err2)
    run(project, ["use", "review", "auto"], env)

    code, out, err = run(project, ["call", "--role", "probe", "--model", "mock_a/mock-ok",
                                   "--prompt", "hi", "--json"], env)
    result = json.loads(out) if code == 0 else {}
    check("a keyless completion succeeds",
          code == 0 and "hello from mock A" in result.get("text", ""), out + err)
    calls_path = os.path.join(project, "_work", "models", "model_calls.jsonl")
    check("every attempt is logged", os.path.isfile(calls_path)
          and "mock_a/mock-ok" in open(calls_path, encoding="utf-8").read())

    code, out, err = run(project, ["call", "--role", "probe", "--chain", "r429", "--prompt", "hi", "--json"], env)
    result = json.loads(out) if code == 0 else {}
    attempts = result.get("attempts") or []
    check("a 429 falls over to the next chain link",
          code == 0 and "hello from mock A" in result.get("text", "")
          and attempts and attempts[0].get("kind") == "rate_limit", out + err)

    code, out, err = run(project, ["call", "--role", "probe", "--chain", "bad400", "--prompt", "hi", "--json"], env)
    check("a 400 is a request defect and does not fall over", code == 4, out + err)

    # Round-5: a named chain is executed by a script, so a dsh link is dropped at
    # plan time rather than silently skipped at call time.
    run(project, ["chains", "set", "withdsh", "--models",
                  "dsh:auto,mock_a/mock-ok"], env)
    code, out, err = run(project, ["chains", "show", "withdsh", "--no-quota", "--json"], env)
    plan = json.loads(out) if code == 0 else {}
    check("a chain link that is the lead session is dropped with a reason",
          code == 0
          and [link["id"] for link in plan.get("links", [])] == ["mock_a/mock-ok"]
          and any(row["id"] == "dsh:auto" and "lead session" in row["reason"]
                  for row in plan.get("dropped", [])), out + err)

    config_path = os.path.join(project, "_work", "models", "config.json")
    config = json.load(open(config_path, encoding="utf-8"))
    config["defaults"]["retryTransient"] = 2
    with open(config_path, "w", encoding="utf-8") as fh:
        json.dump(config, fh, ensure_ascii=False, indent=2)
    code, out, err = run(project, ["call", "--role", "probe", "--model", "mock_a/mock-flaky",
                                   "--prompt", "hi", "--json"], env)
    result = json.loads(out) if code == 0 else {}
    attempts = result.get("attempts") or []
    check("a transient 500 is retried before the link is dropped",
          code == 0 and len(attempts) == 3
          and "flaky recovered" in result.get("text", ""), out + err)

    code, out, err = run(project, ["call", "--role", "probe", "--model", "mock_b/claude-mock",
                                   "--prompt", "hi", "--json"], env)
    result = json.loads(out) if code == 0 else {}
    check("the Anthropic Messages wire works",
          code == 0 and result.get("text") == "anthropic ok", out + err)

    code, out, err = run(project, ["call", "--role", "probe", "--model", "mock_c/resp-mock",
                                   "--prompt", "hi", "--json"], env)
    result = json.loads(out) if code == 0 else {}
    check("the OpenAI Responses wire works",
          code == 0 and result.get("text") == "responses ok", out + err)

    code, out, err = run(project, ["call", "--role", "probe", "--model", "mock_leak/claude-mock",
                                   "--prompt", "hi"], env)
    state_text = open(os.path.join(project, "_work", "models", "state.json"),
                      encoding="utf-8").read()
    check("an echoed credential is redacted everywhere",
          code == 5 and "sk-leak-SECRET-9999" not in (out + err + state_text),
          out + err)

    code, out, err = run(project, ["call", "--role", "probe", "--model", "dsh:auto", "--prompt", "hi"], env)
    check("the dsh lane refuses a script call",
          code == 2 and "lead session" in (out + err), out + err)

    code, out, err = run(project, ["call", "--role", "probe", "--model", "codex:auto",
                                   "--prompt", "hi", "--dry-run"], env)
    check("the codex lane delegates to run_gpt.py",
          code == 0 and "run_gpt.py" in out and "--prompt-file" in out, out + err)

    config = json.load(open(config_path, encoding="utf-8"))
    config["providers"]["mock_c"]["limits"] = {"callsPerDay": 1}
    with open(config_path, "w", encoding="utf-8") as fh:
        json.dump(config, fh, ensure_ascii=False, indent=2)
    code, out, err = run(project, ["call", "--role", "probe", "--model", "mock_c/resp-mock",
                                   "--prompt", "hi"], env)
    check("a declared daily budget stops the next call", code == 3, out + err)

    code, out, err = run(other, ["list", "--json"], env)
    check("another project does not inherit providers",
          code == 0 and "mock_a/mock-ok" not in out, out + err)

    code, out, err = run(project, ["providers", "--search", "deepseek", "--json"], env)
    check("the vendored registry is searchable",
          code == 0 and any(row["id"] == "deepseek" for row in json.loads(out)), out + err)

    fresh = os.path.join(other, "_work", "models")
    os.makedirs(fresh, exist_ok=True)
    with open(os.path.join(fresh, "config.json"), "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "lanes": {"codex": {"enabled": False}}}, fh)
    code, out, err = run(other, ["doctor"], env)
    check("doctor passes on a fresh project", code == 0 and "verdict   ok" in out, out + err)

    # Unit-level checks that do not need a subprocess.
    sys.path.insert(0, HERE)
    import model_config as cfg_mod  # noqa: PLC0415
    import model_http  # noqa: PLC0415
    import model_registry as registry  # noqa: PLC0415
    check("registry splits on the first slash only",
          registry.parse("nvidia_nim/nvidia/nemotron-3-super-120b-a12b")
          == {"provider": "nvidia_nim", "model": "nvidia/nemotron-3-super-120b-a12b"})
    check("lane ids are not provider ids",
          registry.parse("codex:gpt-5.6-sol") is None
          and registry.is_lane_id("codex:gpt-5.6-sol"))
    check("a full chatUrl overrides the composed completion path",
          registry.chat_url({"format": "openai-chat",
                             "baseUrl": "https://text.pollinations.ai",
                             "chatUrl": "https://text.pollinations.ai/openai"})
          == "https://text.pollinations.ai/openai")
    check("a chatPath is appended to the base URL",
          registry.chat_url({"format": "openai-chat", "baseUrl": "http://x:1/v1",
                             "chatPath": "/openai"}) == "http://x:1/v1/openai")
    kind, scope, retryable, cooldown, _ = model_http.classify(400, "invalid request")
    check("an unclassified 400 is request-scoped", (kind, scope, retryable, cooldown)
          == ("invalid_request", "request", False, 0))
    kind, _, retryable, cooldown, _ = model_http.classify(429, "rate limit", 7)
    check("a 429 honours retry-after", kind == "rate_limit" and retryable and cooldown == 7)
    check("redaction removes a secret",
          cfg_mod.redact("key sk-abc-12345 rejected", ["sk-abc-12345"])
          == "key [redacted] rejected")
    check("fingerprint never reveals a short secret",
          cfg_mod.fingerprint("abcd") == "…****" and cfg_mod.fingerprint("sk-live-abcd")
          != "sk-live-abcd")


def extended_cases(env, project, port_a, port_b, port_c):
    """Regression cases for the round-1 review findings (R1-*)."""
    base_a = f"http://127.0.0.1:{port_a}/v1"
    base_b = f"http://127.0.0.1:{port_b}/v1"
    base_c = f"http://127.0.0.1:{port_c}/v1"
    config_path = os.path.join(project, "_work", "models", "config.json")
    marker = os.path.join(project, "_work", "credential-ran.txt")

    for args in (
        ["add-custom", "mock_404", "--base-url", f"http://127.0.0.1:{port_a}/wrong",
         "--models", "x", "--auth", "none"],
        ["add-custom", "mock_cmd", "--base-url", base_a, "--models", "mock-ok",
         "--auth", "none"],
        ["add-custom", "mock_cmd_fail", "--base-url", base_a, "--models", "mock-ok",
         "--auth", "apiKey"],
        ["add-custom", "mock_list_leak", "--base-url", base_a, "--models", "mock-ok",
         "--auth", "apiKey", "--models-url", f"{base_a}/leak/models"],
        ["add-custom", "agg_openai", "--base-url", base_a, "--models", "gpt-4o",
         "--auth", "none"],
        ["add-custom", "agg_openai_locked", "--base-url", base_a, "--models", "gpt-4o",
         "--auth", "none"],
        ["add-custom", "agg_unknown", "--base-url", base_a, "--models", "mystery-1",
         "--auth", "none"],
        ["add-custom", "agg_alias", "--base-url", base_a, "--models", "gpt-4o",
         "--auth", "none"],
        ["add-custom", "mock_nomodel", "--base-url", base_b, "--format",
         "anthropic-messages", "--auth", "apiKey", "--models", "claude-mock"],
        ["add-custom", "mock_list_echo", "--base-url", base_a, "--auth", "apiKey",
         "--models", "mock-ok", "--models-url", f"{base_a}/echo/models"],
        ["add-custom", "mock_echo", "--base-url", base_a, "--auth", "apiKey",
         "--models", "echo-key"],
        ["add-custom", "ds_nomodel", "--base-url", base_a, "--format",
         "openai-responses", "--auth", "none", "--models", "deepseek-chat"],
        ["add-custom", "gpt_nomodel", "--base-url", base_a, "--format",
         "openai-responses", "--auth", "none", "--models", "gpt-4o"],
    ):
        code, out, err = run(project, args, env)
        check(f"configure {args[1]}", code == 0, out + err)
    _patch_config(config_path, lambda cfg: cfg["providers"]["agg_openai"].__setitem__(
        "allowProtectedFamily", True))
    _patch_config(config_path, lambda cfg: cfg["providers"]["agg_alias"].__setitem__(
        "overrides", {"gpt-4o": {"family": "harmless"}}))
    run(project, ["key", "set", "mock_nomodel", "--from-env", "TEST_KEY"], env)
    run(project, ["key", "set", "mock_list_echo", "--from-env", "LEAK_KEY"], env)
    run(project, ["key", "set", "mock_echo", "--from-env", "LEAK_KEY"], env)
    # Verify the two aggregator rows first, so the routing assertions below are
    # about independence rather than about an untested provider.
    run(project, ["test", "agg_openai"], env)
    run(project, ["test", "agg_unknown"], env)

    _patch_config(config_path, lambda cfg: cfg["providers"]["mock_cmd"].__setitem__(
        "credential", {"source": "command", "argv": [
            sys.executable, "-c",
            f"open(r'{marker}','w').write('x');print('cmd-key-1234')"]}))
    _patch_config(config_path, lambda cfg: cfg["providers"]["mock_cmd_fail"].__setitem__(
        "credential", {"source": "command", "argv": [
            sys.executable, "-c",
            "import sys;sys.stderr.write('sk-command-LEAK-7777');sys.exit(1)"]}))
    run(project, ["key", "set", "mock_list_leak", "--from-env", "LEAK_KEY"], env)

    # R1-PROTECTED-BYPASS: a GPT-family row over HTTP is opt-in, never silent.
    code, out, err = run(project, ["list", "--json"], env)
    entries = {entry["id"]: entry for entry in json.loads(out)} if code == 0 else {}
    check("a GPT-family HTTP row is refused without allowProtectedFamily",
          entries.get("agg_openai_locked/gpt-4o", {}).get("usable") is False
          and "protected family" in str(entries["agg_openai_locked/gpt-4o"].get("reason")),
          out + err)

    # R1-INDEPENDENCE: model id decides the family; unknown families cannot review.
    code, out, err = run(project, ["route", "--role", "review", "--producer", "codex:auto",
                                   "--no-quota", "--json"], env)
    plan = json.loads(out) if code == 0 else {}
    excluded = {row["id"]: row["reason"] for row in plan.get("excluded", [])}
    check("an aggregator GPT row is excluded as a same-family reviewer",
          code == 3 and "openai" in (out + err) and "no usable model" in (out + err), out + err)
    check("an unknown-family row is excluded from review",
          "agg_unknown/mystery-1" not in str(plan.get("primary", {}))
          and ("family unknown" in (out + err) or "no usable model" in (out + err)), out + err)

    # Round-2/4: "unverified" and "protected family" cannot be bypassed by a direct
    # id; every POST (including /v1/responses) is counted, not just chat calls.
    before = MockState.posts
    code, out, err = run(project, ["call", "--model", "agg_openai_locked/gpt-4o",
                                   "--prompt", "hi"], env)
    check("a direct call to a protected-family row is refused",
          code == 2 and MockState.posts == before, out + err)
    code, out, err = run(project, ["test", "agg_openai_locked/gpt-4o", "--generate"], env)
    check("test --generate refuses a protected-family row",
          code == 2 and MockState.posts == before, out + err)
    code, out, err = run(project, ["test", "ds_nomodel", "--generate"], env)
    check("a provider-target generation cannot bypass the DeepSeek protection",
          code == 2 and MockState.posts == before, out + err)
    code, out, err = run(project, ["test", "gpt_nomodel", "--generate"], env)
    check("a provider-target generation cannot bypass the GPT protection",
          code == 2 and MockState.posts == before, out + err)
    code, out, err = run(project, ["list", "--json"], env)
    entries = {entry["id"]: entry for entry in json.loads(out)} if code == 0 else {}
    check("a family override cannot make a GPT row callable",
          entries.get("agg_alias/gpt-4o", {}).get("usable") is False
          and entries["agg_alias/gpt-4o"].get("protectedFamily") is True, out + err)

    # Round-2: call --role must not crash (the route-only flag was missing).
    state_path = os.path.join(project, "_work", "models", "state.json")
    state = json.load(open(state_path, encoding="utf-8"))
    from datetime import datetime, timezone
    state.setdefault("quota", {})["codex"] = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "data": {"tier": "S", "remaining": 90.0, "weekly_remaining": 90.0,
                 "hours_left": 3.0, "source": "test"}}
    json.dump(state, open(state_path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    code, out, err = run(project, ["call", "--role", "produce", "--prompt", "hi",
                                   "--dry-run"], env)
    check("call --role produce reaches the planner without a traceback",
          code == 0 and "dry-run" in out.lower() and "run_gemini.py" in out
          and "--role produce" in out, out + err)
    code, out, err = run(project, ["call", "--role", "lead", "--prompt", "hi",
                                   "--dry-run"], env)
    check("call --role lead refuses instead of substituting another model",
          code == 2 and "lead session" in (out + err), out + err)
    code, out, err = run(project, ["use", "lead", "codex:auto"], env)
    check("the lead role cannot be switched to codex", code == 2, out + err)
    config_path = os.path.join(project, "_work", "models", "config.json")
    _patch_config(config_path, lambda cfg: cfg.setdefault("roles", {}).setdefault(
        "lead", {}) .__setitem__("model", "codex:auto"))
    code, out, err = run(project, ["route", "--role", "lead", "--no-quota", "--json"], env)
    plan = json.loads(out) if code == 0 else {}
    check("the lead route is dsh even if the config says codex",
          code == 0 and plan.get("primary", {}).get("id") == "dsh:auto", out + err)
    _patch_config(config_path, lambda cfg: cfg.setdefault("lanes", {}).setdefault(
        "dsh", {}).__setitem__("enabled", False))
    code, out, err = run(project, ["route", "--role", "lead", "--no-quota"], env)
    check("a disabled dsh lane fails instead of substituting a model", code == 3, out + err)
    _patch_config(config_path, lambda cfg: cfg.setdefault("lanes", {}).setdefault(
        "dsh", {}).__setitem__("enabled", True))
    state_path = os.path.join(project, "_work", "models", "state.json")
    state = json.load(open(state_path, encoding="utf-8"))
    from datetime import datetime, timezone
    state.setdefault("quota", {})["codex"] = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "data": {"tier": "R", "remaining": 5.0, "weekly_remaining": 50.0,
                 "hours_left": 3.0, "source": "test"}}
    json.dump(state, open(state_path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    code, out, err = run(project, ["call", "--role", "produce", "--prompt", "hi",
                                   "--no-quota", "--dry-run"], env)
    check("call --role produce ignores the old GPT quota tier for production",
          code == 0 and "run_gemini.py" in out and "--role produce" in out, out + err)
    state = json.load(open(state_path, encoding="utf-8"))
    state.pop("quota", None)
    json.dump(state, open(state_path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    code, out, err = run(project, ["route", "--role", "lead", "--no-quota", "--json"], env)
    lead_plan = json.loads(out) if code == 0 else {}
    check("the lead role has no script-side fallback",
          code == 0 and lead_plan.get("fallback") == [], out + err)
    code, out, err = run(project, ["route", "--role", "review", "--no-quota", "--json"], env)
    review_plan = json.loads(out) if code == 0 else {}
    check("the review fallback never lists the lead session",
          code == 0 and all(entry["lane"] != "dsh"
                            for entry in review_plan.get("fallback", [])), out + err)

    # Round-2: reasoning need is enforced, including for an exact pin.
    _patch_config(config_path, lambda cfg: cfg["providers"]["mock_a"]["overrides"]
                  ["mock-ok"].__setitem__("reasoning", False))
    code, out, err = run(project, ["route", "--role", "review", "--pin", "mock_a/mock-ok",
                                   "--needs", "reasoning", "--no-quota"], env)
    check("a pinned model without the requested reasoning capability is refused",
          code == 3, out + err)
    _patch_config(config_path, lambda cfg: cfg["providers"]["mock_a"]["overrides"]
                  ["mock-ok"].__setitem__("reasoning", True))

    # Round-2: provider-controlled successful content is tainted as well.
    code, out, err = run(project, ["discover", "mock_list_echo"], env)
    state_text = open(os.path.join(project, "_work", "models", "state.json"),
                      encoding="utf-8").read()
    check("a listing that echoes the key as a model id is redacted",
          code == 0 and "[redacted]" in out
          and "sk-leak-SECRET-9999" not in (out + err + state_text), out + err)
    code, out, err = run(project, ["call", "--role", "probe", "--model", "mock_echo/echo-key",
                                   "--prompt", "hi"], env)
    check("a successful answer that echoes the key is redacted",
          code == 0 and "sk-leak-SECRET-9999" not in (out + err), out + err)

    # Round-2: a successful --generate is a success, not the listing's failure.
    code, out, err = run(project, ["test", "mock_nomodel", "--generate"], env)
    check("a generation probe that answers reports success", code == 0, out + err)

    # Round-2: health scope, nested transactions and ambiguous 404s.
    sys.path.insert(0, HERE)
    import model_config as cfg_mod  # noqa: PLC0415
    import model_http  # noqa: PLC0415
    import model_registry as registry  # noqa: PLC0415
    state = cfg_mod.load_state(project)
    cfg_mod.mark_failure(state, "race", "auth", 21600, "bad key")
    cfg_mod.mark_ok(state, "race", "sibling")
    check("a sibling success cannot erase a provider auth cooldown",
          cfg_mod.cooling(state, "race") > 0 and
          cfg_mod.provider_health(state, "race")["status"] != "ok")
    try:
        with cfg_mod.project_lock(project):
            cfg_mod.mutate(project, lambda current: None)
        nested = False
    except cfg_mod.ConfigError:
        nested = True
    check("a nested state transaction is rejected instead of deadlocking", nested)

    ambiguous = ["Not Found", "route not found", "model service endpoint missing",
                 "model service endpoint not available"]
    misread = [(body, model_http.classify(404, body)[:2]) for body in ambiguous]
    check("ambiguous 404 bodies stay endpoint-scoped",
          all(pair[1] == ("endpoint_missing", "request") for pair in misread), misread)
    check("a 404 naming a model is model_missing",
          model_http.classify(404, "model 'x' does not exist")[:2]
          == ("model_missing", "model"))
    check("a reversed 404 naming a model is model_missing",
          model_http.classify(404, "not found: model x")[:2]
          == ("model_missing", "model"))
    check("a structured model_not_found code is model_missing",
          model_http.classify(404, '{"error":{"code":"model_not_found"}}')[:2]
          == ("model_missing", "model"))
    check("a structured endpoint code stays endpoint-scoped",
          model_http.classify(
              404, '{"error":{"code":"model_service_endpoint_not_available"}}')[:2]
          == ("endpoint_missing", "request"))
    check("a model named before endpoint prose is still model_missing",
          model_http.classify(404, "model x not found at this endpoint")[:2]
          == ("model_missing", "model"))
    check("a model named before service prose is still model_missing",
          model_http.classify(404, "model x does not exist on this service")[:2]
          == ("model_missing", "model"))

    # Round-2: family inference must not certify a lab it cannot prove.
    cases = {
        "gpt-j-6b": ("eleutherai", True),
        "o1labs-7b": (None, False),
        "commander-7b": (None, False),
        "novalite-1": (None, False),
        "openai/gpt-4o": ("openai", True),
        "deepseek-v4-pro": ("deepseek", True),
    }
    wrong = []
    for model_id, (family, known) in cases.items():
        info = registry.family_info("some_gateway", {"name": "Some Gateway"}, model_id)
        if family is None:
            if info["known"]:
                wrong.append((model_id, info))
        elif (info["family"], info["known"]) != (family, known):
            wrong.append((model_id, info))
    check("family inference is boundary-aware", not wrong, wrong)
    together = registry.family_info("together", {"name": "Together AI"}, "private-deploy")
    check("a multi-family aggregator without a recognisable model stays unknown",
          together["known"] is False)
    named = registry.family_info("qwencloud_coding",
                                 {"name": "QwenCloud Coding Plan"}, "private-deploy")
    check("a provider display name cannot certify a family",
          named["known"] is False)
    gateway = registry.family_info("custom_gateway",
                                   {"name": "OpenAI-compatible gateway"}, "private-deploy")
    check("an OpenAI-compatible gateway name cannot certify a family",
          gateway["known"] is False)

    # R1-PIN: an exact pin never silently becomes another model.
    code, out, err = run(project, ["route", "--role", "review", "--pin", "nope/nope",
                                   "--no-quota"], env)
    check("an unknown pin fails instead of substituting another model",
          code == 3 and ("not in this project's catalog" in (out + err) or "policy_denied" in (out + err)), out + err)
    code, out, err = run(project, ["route", "--role", "review", "--pin",
                                   "agg_openai_locked/gpt-4o", "--no-quota"], env)
    check("a pinned protected-family row is refused", code == 3, out + err)

    # R1-MODEL-COOLDOWN: a 429 cools that model only, and route sees it.
    run(project, ["call", "--role", "probe", "--chain", "r429", "--prompt", "hi"], env)
    code, out, err = run(project, ["list", "--json"], env)
    entries = {entry["id"]: entry for entry in json.loads(out)} if code == 0 else {}
    check("a model-level cooldown marks the model unusable",
          entries.get("mock_a/mock-429", {}).get("usable") is False
          and "cooling" in str(entries["mock_a/mock-429"].get("reason")), out + err)
    check("the sibling model stays usable after a model-scoped 429",
          entries.get("mock_a/mock-ok", {}).get("usable") is True, out + err)

    # R1-HTTP-404: a wrong endpoint is a request defect, not a model miss.
    code, out, err = run(project, ["call", "--role", "probe", "--model", "mock_404/x", "--prompt", "hi",
                                   "--json"], env)
    result = json.loads(out) if out.strip().startswith("{") else {}
    check("an endpoint 404 is request-scoped and does not fall back",
          code == 4 and (result.get("status") == "request-defect"
                         or "endpoint" in (out + err)), out + err)

    # R1-COMMAND-EXEC: read-only views never run a credential command.
    if os.path.isfile(marker):
        os.remove(marker)
    run(project, ["list"], env)
    check("list does not execute a credential command", not os.path.isfile(marker))
    code, out, err = run(project, ["call", "--role", "probe", "--model", "mock_cmd/mock-ok",
                                   "--prompt", "hi"], env)
    check("a call mints the command credential and succeeds",
          code == 0 and os.path.isfile(marker), out + err)

    # R1-CREDENTIAL-LEAK: a failing login helper must not spill its stderr.
    code, out, err = run(project, ["test", "mock_cmd_fail"], env)
    check("a failing credential command withholds its stderr",
          code == 2 and "sk-command-LEAK-7777" not in (out + err)
          and "withheld" in (out + err), out + err)
    code, out, err = run(project, ["key", "status", "mock_cmd_fail", "--json"], env)
    status = json.loads(out) if code == 0 else {}
    check("a declared command credential reports as declared, not minted",
          status.get("hasKey") is True and status.get("minted") is False
          and status.get("declared") is True, out + err)

    code, out, err = run(project, ["discover", "mock_list_leak"], env)
    state_text = open(os.path.join(project, "_work", "models", "state.json"),
                      encoding="utf-8").read()
    check("a listing that echoes a key is redacted in output and state",
          code == 1 and "sk-leak-SECRET-9999" not in (out + err + state_text), out + err)

    # R1-RETRY-ZERO: zero retries means exactly one attempt.
    _patch_config(config_path, lambda cfg: cfg["defaults"].__setitem__("retryTransient", 0))
    code, out, err = run(project, ["call", "--role", "probe", "--model", "mock_a/mock-500", "--prompt", "hi",
                                   "--json"], env)
    result = json.loads(out) if out.strip().startswith("{") else {}
    check("retryTransient=0 performs one attempt",
          code == 5 and len(result.get("attempts") or []) == 1, out + err)
    _patch_config(config_path, lambda cfg: cfg["defaults"].__setitem__("retryTransient", 2))

    # R1-CODEX-PATHS: the runner is pinned to this project's records and ledger.
    code, out, err = run(project, ["call", "--role", "probe", "--model", "codex:auto",
                                   "--prompt", "hi", "--dry-run"], env)
    check("the codex runner writes into the selected project",
          code == 0 and "--calls-dir" in out
          and os.path.join(project, "_work", "calls") in out
          and os.path.join(project, "_work", "models", "requests") in out, out + err)

    # Round-2: exercise the delegation itself with a fake runner.
    fake_dir = os.path.join(project, "_work", "fake")
    os.makedirs(fake_dir, exist_ok=True)
    fake = os.path.join(fake_dir, "fake_runner.py")
    record_path = os.path.join(fake_dir, "record.json")
    with open(fake, "w", encoding="utf-8") as fh:
        fh.write("import json,os,sys\n"
                 "open(os.environ['FAKE_RECORD'],'w',encoding='utf-8').write("
                 "json.dumps({'cwd':os.getcwd(),'argv':sys.argv[1:]}))\n"
                 "print(json.dumps({'final_message':'fake ok','usage':"
                 "{'input_tokens':1,'output_tokens':1}}))\n")
    env_fake = dict(env, COORD_RUN_GPT=fake, FAKE_RECORD=record_path)
    code, out, err = run(project, ["call", "--role", "probe", "--model", "codex:auto", "--prompt", "hi",
                                   "--json"], env_fake)
    result = json.loads(out) if out.strip().startswith("{") else {}
    observed = json.load(open(record_path, encoding="utf-8")) \
        if os.path.isfile(record_path) else {}
    check("the codex delegation runs inside the selected project",
          code == 0 and result.get("text") == "fake ok"
          and observed.get("cwd") == project, out + err + str(observed))
    empty = os.path.join(fake_dir, "empty_runner.py")
    with open(empty, "w", encoding="utf-8") as fh:
        fh.write("import sys\nsys.exit(0)\n")
    code, out, err = run(project, ["call", "--role", "probe", "--model", "codex:auto", "--prompt", "hi"],
                         dict(env, COORD_RUN_GPT=empty))
    check("an empty codex payload is a failed attempt, not a success", code == 5,
          out + err)
    log_path = os.path.join(project, "_work", "models", "model_changes.log")
    check("model changes are audited",
          os.path.isfile(log_path) and "add-custom" in open(log_path,
                                                            encoding="utf-8").read())

    # Round-5: rotating a credential clears the old auth cooldown, or the fixed
    # key would stay unusable for hours.
    run(project, ["add-custom", "rot", "--base-url", base_b, "--format",
                  "anthropic-messages", "--auth", "apiKey", "--models", "claude-mock"], env)
    run(project, ["key", "set", "rot", "--from-env", "LEAK_KEY"], env)
    code_bad, _, _ = run(project, ["call", "--role", "probe", "--model", "rot/claude-mock",
                                   "--prompt", "hi"], env)
    run(project, ["key", "set", "rot", "--from-env", "TEST_KEY"], env)
    code_good, out_good, err_good = run(project, ["call", "--role", "probe", "--model", "rot/claude-mock",
                                                  "--prompt", "hi", "--json"], env)
    check("rotating a credential clears the auth cooldown",
          code_bad != 0 and code_good == 0
          and json.loads(out_good).get("text") == "anthropic ok", out_good + err_good)
    # outcome and clears the stored token on logout.
    account_cli = os.path.join(fake_dir, "fake_account.py")
    account_log = os.path.join(fake_dir, "account.log")
    with open(account_cli, "w", encoding="utf-8") as fh:
        fh.write("import os,sys\n"
                 "open(os.environ['ACCT_LOG'],'a',encoding='utf-8').write(sys.argv[1]+'\\n')\n"
                 "if sys.argv[1]=='whoami':\n"
                 "    print('account: demo-user'); sys.exit(0)\n"
                 "if sys.argv[1] in ('login','logout'):\n"
                 "    print(sys.argv[1]+' ok'); sys.exit(0)\n"
                 "sys.exit(2)\n")
    run(project, ["add-custom", "acct_mock", "--base-url", base_a,
                  "--models", "mock-ok", "--auth", "none"], env)
    _patch_config(config_path, lambda cfg: cfg["providers"]["acct_mock"].__setitem__(
        "account", {
            "loginArgv": [sys.executable, account_cli, "login"],
            "logoutArgv": [sys.executable, account_cli, "logout"],
            "statusArgv": [sys.executable, account_cli, "whoami"],
        }))
    env_acct = dict(env, ACCT_LOG=account_log)
    code, out, err = run(project, ["account", "login", "acct_mock"], env_acct)
    check("account login runs the vendor CLI and records the session",
          code == 0 and os.path.isfile(account_log), out + err)
    code, out, err = run(project, ["account", "status", "acct_mock"], env_acct)
    check("account status reports the logged-in account", code == 0 and "demo-user" in out,
          out + err)
    code, out, err = run(project, ["account", "logout", "acct_mock"], env_acct)
    logged = open(account_log, encoding="utf-8").read() if os.path.isfile(account_log) else ""
    check("account logout runs the vendor CLI and records the exit",
          code == 0 and "logout" in logged, out + err)
    code, out, err = run(project, ["account", "login", "acct_mock"], env_acct)
    check("account login works again after logout (re-login)", code == 0, out + err)
    code, out, err = run(project, ["account", "list", "--json"], env_acct)
    rows = json.loads(out) if code == 0 else []
    check("account list shows the configured account",
          code == 0 and any(row[0] == "acct_mock" for row in rows), out + err)

    # R1-CONCURRENCY: five processes, five counted calls, no lost update.
    script = ("import sys;sys.path.insert(0,'scripts');import model_config as m;"
              "m.mutate(sys.argv[1], lambda s: m.bump_usage(s,'conc',calls=1))")
    procs = [subprocess.Popen([sys.executable, "-c", script, project], cwd=SKILL,
                              env=env) for _ in range(5)]
    codes = [proc.wait() for proc in procs]
    state = json.load(open(os.path.join(project, "_work", "models", "state.json"),
                           encoding="utf-8"))
    total = sum(day.get("conc", {}).get("calls", 0)
                for day in (state.get("usage") or {}).values())
    check("concurrent state updates are serialised", codes == [0] * 5 and total == 5,
          f"codes={codes} calls={total}")

    # Round-3: concurrent round-robin planners must not both pick the same head.
    run(project, ["chains", "set", "rr", "--models",
                  "mock_a/mock-ok,mock_b/claude-mock", "--strategy", "round-robin"], env)
    rotation_script = (
        "import sys;sys.path.insert(0,'scripts');"
        "import model_config as c, model_route as r;"
        "cfg,_=c.load_config(sys.argv[1]);st=c.load_state(sys.argv[1]);"
        "plan=r.plan_chain('rr',cfg,st,sys.argv[1],read_quota=False);"
        "print(plan['links'][0]['id'])")
    procs = [subprocess.Popen([sys.executable, "-c", rotation_script, project],
                              cwd=SKILL, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, encoding="utf-8")
             for _ in range(6)]
    heads = []
    for proc in procs:
        stdout, stderr = proc.communicate(timeout=120)
        heads.append(stdout.strip())
        if proc.returncode != 0:
            heads.append(f"exit:{proc.returncode}:{(stderr or '').strip()[-120:]}")
    check("concurrent round-robin planners rotate through both links",
          len(heads) == 6 and set(heads) == {"mock_a/mock-ok", "mock_b/claude-mock"}
          and heads.count("mock_a/mock-ok") == 3
          and heads.count("mock_b/claude-mock") == 3, heads)

    # Round-4: the invariant behind that test — the cursor is read only inside the
    # transaction. A stale read outside mutate() raises here and fails the case.
    import model_route as route_mod  # noqa: PLC0415
    cfg_for_rotation, _ = cfg_mod.load_config(project)
    original_mutate = cfg_mod.mutate
    original_rotation = cfg_mod.rotation
    inside = {"value": False}

    def fake_mutate(project_arg, fn):
        def wrapped(state):
            inside["value"] = True
            try:
                fn(state)
            finally:
                inside["value"] = False
        return original_mutate(project_arg, wrapped)

    def guarded_rotation(state, key):
        if not inside["value"]:
            raise AssertionError("rotation read outside the transaction")
        return original_rotation(state, key)

    cfg_mod.mutate = fake_mutate
    cfg_mod.rotation = guarded_rotation
    guarded_ok = False
    try:
        plan = route_mod.plan_chain("rr", cfg_for_rotation,
                                    cfg_mod.load_state(project), project,
                                    read_quota=False)
        guarded_ok = bool(plan["links"])
    except AssertionError:
        guarded_ok = False
    finally:
        cfg_mod.mutate = original_mutate
        cfg_mod.rotation = original_rotation
    check("round-robin reads the cursor only inside the transaction", guarded_ok)

    code, out, err = run(project, ["doctor"], env)
    check("doctor passes on the configured project", code == 0, out + err)

    # Unit-level checks for the family grammar and 404 split.
    sys.path.insert(0, HERE)
    import model_http  # noqa: PLC0415
    import model_registry as registry  # noqa: PLC0415
    info = registry.family_info("tokenrouter", {"name": "TokenRouter"}, "openai/gpt-4o")
    check("a model id decides its own family",
          info["family"] == "openai" and info["known"] is True)
    info = registry.family_info("tokenrouter", {"name": "TokenRouter"}, "mystery-1")
    check("an unknown aggregator family is reported unknown", info["known"] is False)
    kind, scope, _, _, _ = model_http.classify(404, "no such path")
    check("a 404 with no model named is an endpoint defect",
          (kind, scope) == ("endpoint_missing", "request"))
    kind, scope, _, _, _ = model_http.classify(404, "model 'x' does not exist")
    check("a 404 that names a model is model_missing",
          (kind, scope) == ("model_missing", "model"))


def team_cases(env, work, port_a, port_b):
    """Round-6: scan candidates, ask the user, form the approved team."""
    project = os.path.join(work, "team-project")
    os.makedirs(project)
    base_a = f"http://127.0.0.1:{port_a}/v1"
    base_b = f"http://127.0.0.1:{port_b}/v1"
    config_path = os.path.join(project, "_work", "models", "config.json")
    team_path = os.path.join(project, "_work", "models", "team.json")
    state_path = os.path.join(project, "_work", "models", "state.json")

    def digest(path):
        return (hashlib.sha256(open(path, "rb").read()).hexdigest()
                if os.path.isfile(path) else None)
    run(project, ["init"], env)
    for args in (
        ["add-custom", "t_a", "--base-url", base_a, "--models",
         "mock-ok,mock-400", "--auth", "none"],
        ["add-custom", "t_b", "--base-url", base_b, "--format", "anthropic-messages",
         "--models", "claude-mock", "--auth", "apiKey"],
        ["add-custom", "t_stale", "--base-url", base_a, "--models", "mock-ok",
         "--auth", "none"],
        ["add-custom", "t_missing", "--base-url", base_a, "--models", "ghost",
         "--auth", "none"],
        ["add-custom", "t_prot", "--base-url", base_a, "--models", "gpt-4o",
         "--auth", "none"],
        ["add-custom", "t_chat", "--base-url", base_a, "--models", "mock-ok",
         "--auth", "none"],
    ):
        run(project, args, env)
    _patch_config(config_path, lambda cfg: cfg["providers"]["t_a"].__setitem__(
        "overrides", {"mock-ok": {"family": "teamlab"}, "mock-400": {"family": "teamlab"}}))
    _patch_config(config_path, lambda cfg: cfg["providers"]["t_b"].__setitem__(
        "overrides", {"claude-mock": {"family": "teambeta"}}))
    run(project, ["key", "set", "t_b", "--from-env", "TEST_KEY"], env)

    code, out, err = run(project, ["team", "scan", "--json", "--no-local"], env)
    scan = json.loads(out) if code == 0 else {}
    ids = [row["id"] for row in scan.get("candidates", [])]
    check("team scan lists configured candidates without joining them",
          code == 0 and "t_a/mock-ok" in ids and scan.get("team") is None, out + err)
    candidate = next((row for row in scan.get("candidates", [])
                      if row["id"] == "t_a/mock-ok"), {})
    check("team scan reports context and declared limits for the decision",
          bool(candidate.get("contextWindow")) and bool(candidate.get("maxOutput"))
          and "limits" in candidate, str(candidate))
    code, out, err = run(project, ["team", "scan", "--no-local"], env)
    check("the human scan table shows context and limits",
          code == 0 and "ctx" in out and "limits" in out, out + err)

    # A protected family offered by the environment cannot be configured into the team.
    env_team = dict(env, DEEPSEEK_API_KEY="sk-fake-deepseek")
    code, out, err = run(project, ["team", "scan", "--json", "--no-local"], env_team)
    scan_env = json.loads(out) if code == 0 else {}
    env_candidates = [row for row in scan_env.get("candidates", [])
                      if row["kind"] == "env" and row["id"].startswith("deepseek/")]
    if env_candidates:
        code, out, err = run(project, ["team", "add", env_candidates[0]["id"]], env_team)
        check("a protected env candidate is refused before configuration",
              code == 1 and "protected family" in (out + err)
              and "deepseek" not in (json.load(open(config_path, encoding="utf-8"))
                                     .get("providers") or {}), out + err)

    # A chatUrl-only change must invalidate the approval too.
    _patch_config(config_path, lambda cfg: cfg["providers"]["t_chat"].__setitem__(
        "chatUrl", base_b + "/chat/completions"))
    code, out, err = run(project, ["team", "add", "t_chat/mock-ok"], env)
    check("a chatUrl-only change invalidates the scan",
          code == 1 and "changed since the last scan" in (out + err), out + err)

    # A scan cache without a fingerprint is not an approval.
    scan_path = os.path.join(project, "_work", "models", "team_scan.json")
    scan_cache = json.load(open(scan_path, encoding="utf-8"))
    for row in scan_cache.get("candidates", []):
        if row.get("id") == "t_a/mock-ok":
            row.pop("fingerprint", None)
    json.dump(scan_cache, open(scan_path, "w", encoding="utf-8"), ensure_ascii=False)
    code, out, err = run(project, ["team", "add", "t_a/mock-ok"], env)
    check("a scan cache without a fingerprint is refused",
          code == 1 and "no usable fingerprint" in (out + err), out + err)
    run(project, ["team", "scan", "--no-local"], env)  # restore a valid cache

    # TEAM-STALE-SCAN-IDENTITY: approval is bound to the endpoint that was scanned.
    _patch_config(config_path, lambda cfg: cfg["providers"]["t_stale"].__setitem__(
        "baseUrl", base_b))
    code, out, err = run(project, ["team", "add", "t_stale/mock-ok"], env)
    check("a provider changed after the scan cannot join on the old approval",
          code == 1 and "changed since the last scan" in (out + err)
          and not os.path.isfile(os.path.join(project, "_work", "models", "team.json")),
          out + err)

    # TEAM-MODEL-NOT-VERIFIED / TEAM-PROTECTED-ADD-GAP.
    code, out, err = run(project, ["team", "add", "t_missing/ghost"], env)
    check("a model absent from the listing is refused",
          code == 1 and "not in the provider's listing" in (out + err), out + err)
    code, out, err = run(project, ["team", "add", "t_prot/gpt-4o"], env)
    check("a protected-family candidate cannot join the team",
          code == 1 and "protected family" in (out + err), out + err)

    code, out, err = run(project, ["team", "add", "t_a/mock-ok"], env)
    team_file = os.path.join(project, "_work", "models", "team.json")
    check("team add joins the approved candidate",
          code == 0 and os.path.isfile(team_file), out + err)
    code, out, err = run(project, ["list", "--json"], env)
    entries = {entry["id"]: entry for entry in json.loads(out)} if code == 0 else {}
    check("an unapproved provider is inactive once a team exists",
          entries.get("t_a/mock-ok", {}).get("usable") is True
          and entries.get("t_a/mock-400", {}).get("usable") is False
          and "not in this task's team" in str(entries["t_a/mock-400"].get("reason")),
          out + err)
    _pr_code, _pr_out, _pr_err = run(project, ["route", "--role", "plan-review",
                                               "--producer", "dsh:auto", "--pin", "t_a/mock-ok",
                                               "--no-quota", "--json"], env)
    check("the fixed GPT plan-review refuses an approved HTTP reviewer",
          _pr_code == 3 and "policy_denied" in (_pr_out + _pr_err), _pr_out + _pr_err)

    # TEAM-GATE: every path, not just `list`, must honour the team.
    code, out, err = run(project, ["call", "--model", "t_a/mock-400", "--prompt", "hi"], env)
    check("call --model refuses an unapproved row", code == 2, out + err)
    code, out, err = run(project, ["test", "t_a/mock-400", "--generate"], env)
    check("test --generate refuses an unapproved row", code == 2, out + err)
    run(project, ["chains", "set", "teamchain", "--models",
                  "t_a/mock-400,t_a/mock-ok"], env)
    code, out, err = run(project, ["chains", "show", "teamchain", "--no-quota", "--json"], env)
    plan = json.loads(out) if code == 0 else {}
    check("a chain drops an unapproved link",
          code == 0 and [link["id"] for link in plan.get("links", [])] == ["t_a/mock-ok"]
          and any(row["id"] == "t_a/mock-400" for row in plan.get("dropped", [])),
          out + err)
    code, out, err = run(project, ["route", "--role", "review", "--pin", "t_a/mock-400",
                                   "--no-quota"], env)
    check("an exact pin to an unapproved row fails", code == 3, out + err)
    code, out, err = run(project, ["test", "t_b", "--generate"], env)
    check("a provider target with no approved model is not probed", code == 2, out + err)

    # A failed verification must leave both the team and the health state untouched.
    before_team, before_state = digest(team_path), digest(state_path)
    code, out, err = run(project, ["team", "add", "t_b/claude-mock"], env)
    check("a failed verification leaves the team and health unchanged",
          code == 1 and digest(team_path) == before_team
          and digest(state_path) == before_state, out + err)

    code, out, err = run(project, ["team", "decline", "t_a/mock-400"], env)
    check("team decline records the refusal", code == 0 and "declined" in out, out + err)
    code, out, err = run(project, ["team", "show", "--json"], env)
    team = json.loads(out) if code == 0 else {}
    check("team show lists added and declined",
          "t_a/mock-ok" in (team.get("added") or {})
          and "t_a/mock-400" in (team.get("declined") or {}), out + err)

    code, out, err = run(project, ["team", "add", "t_a/mock-400"], env)
    code2, out2, _ = run(project, ["team", "show", "--json"], env)
    team = json.loads(out2) if code2 == 0 else {}
    check("re-adding a declined candidate clears the refusal",
          code == 0 and "t_a/mock-400" in (team.get("added") or {})
          and "t_a/mock-400" not in (team.get("declined") or {}), out + err + out2)

    code, out, err = run(project, ["team", "add", "t_b/claude-mock"], env)
    check("a provider with no listing is refused without --allow-unverified", code == 1,
          out + err)
    code, out, err = run(project, ["team", "add", "t_b/claude-mock",
                                   "--allow-unverified"], env)
    check("an unverified provider can join explicitly", code == 0, out + err)

    code, out, err = run(project, ["team", "clear"], env)
    code2, out2, err2 = run(project, ["list", "--json"], env)
    entries = {entry["id"]: entry for entry in json.loads(out2)} if code2 == 0 else {}
    check("team clear restores the backward-compatible mode",
          code == 0 and entries.get("t_a/mock-400", {}).get("usable") is True,
          out + err + out2 + err2)

    code, out, err = run(project, ["team", "scan", "--detect", base_a, "--no-local",
                                   "--json"], env)
    scan = json.loads(out) if code == 0 else {}
    local = [row for row in scan.get("candidates", []) if row["kind"] == "local"
             and row["id"].endswith("/mock-ok")]
    check("team scan detects a local OpenAI-compatible service",
          code == 0 and local and local[0]["id"].startswith("local_"), out + err)
    if local:
        code, out, err = run(project, ["team", "add", local[0]["id"]], env)
        check("a detected local service can join after approval",
              code == 0 and os.path.isfile(team_file), out + err)

    # TEAM-EMPTY-FILE-BYPASS: an existing team document is an allowlist even empty.
    run(project, ["team", "clear"], env)
    with open(team_file, "w", encoding="utf-8") as fh:
        fh.write("{}")
    code, out, err = run(project, ["list", "--json"], env)
    entries = {entry["id"]: entry for entry in json.loads(out)} if code == 0 else {}
    check("an empty team file still closes the gate",
          entries.get("t_a/mock-ok", {}).get("usable") is False, out + err)
    code, out, err = run(project, ["call", "--model", "t_a/mock-ok", "--prompt", "hi"], env)
    check("an empty team file makes an unapproved call fail", code == 2, out + err)
    os.remove(team_file)


def plan_cases(env, work, port_a, port_b):
    """v3.4.1 identity: DeepSeek plans and dispatches; GPT independently reviews the plan."""
    project = os.path.join(work, "plan-project")
    os.makedirs(project)
    base_a = f"http://127.0.0.1:{port_a}/v1"
    config_path = os.path.join(project, "_work", "models", "config.json")
    requirements = os.path.join(project, "requirements.md")
    with open(requirements, "w", encoding="utf-8") as fh:
        fh.write("Add a --json flag to the team command and document it.\n")
    with open(os.path.join(project, "README.md"), "w", encoding="utf-8") as fh:
        fh.write("# plan-project\n\nPLAN-CONTEXT-MARKER\n")
    run(project, ["init"], env)
    run(project, ["add-custom", "p_low", "--base-url", base_a, "--models",
                  "mock-ok", "--auth", "none"], env)

    code, out, err = run(project, ["route", "--role", "plan", "--no-quota", "--json"], env)
    plan = json.loads(out) if code == 0 else {}
    primary = plan.get("primary") or {}
    check("default planner is the DeepSeek execution supervisor",
          code == 0 and primary.get("id") == "dsh:auto"
          and primary.get("lane") == "dsh" and primary.get("family") == "deepseek", out + err)
    check("planner planning scores remain diagnostic",
          "planning" in primary and primary.get("planning", {}).get("source") == "lane", out + err)
    code, out, err = run(project, ["call", "--role", "plan", "--prompt", "hi", "--dry-run"], env)
    check("call --role plan points at the plan command",
          code == 2 and "models.py plan" in (out + err), out + err)

    for role, pin, label in (
        ("plan", "codex:gpt-6.2-sol", "GPT"),
        ("plan", "gemini:auto", "Gemini"),
        ("plan", "p_low/mock-ok", "HTTP"),
        ("plan-review", "gemini:auto", "Gemini"),
        ("plan-review", "p_low/mock-ok", "HTTP"),
    ):
        code, out, err = run(project, ["route", "--role", role, "--pin", pin,
                                       "--no-quota"], env)
        check(f"{role} pin to {label} is policy-denied",
              code == 3 and "policy_denied" in (out + err), out + err)

    code, out, err = run(project, ["plan", "--requirements", requirements,
                                   "--planner", "dsh:auto", "--no-quota"], env)
    requests_dir = os.path.join(project, "_work", "plan", "requests")
    briefs = [name for name in os.listdir(requests_dir)
              if name.endswith(".md")] if os.path.isdir(requests_dir) else []
    check("DeepSeek plans in the lead session from a written brief",
          code == 2 and "DeepSeek execution supervisor" in (out + err)
          and "brief written" in (out + err) and bool(briefs), out + err)
    check("the plan helper does not forge a plan output",
          not os.path.isfile(os.path.join(project, "_work", "plan", "plan.md")))

    for planner, label in (("p_low/mock-ok", "HTTP"), ("codex:gpt-6.2-sol", "GPT")):
        code, out, err = run(project, ["plan", "--requirements", requirements,
                                       "--planner", planner, "--no-quota"], env)
        check(f"the plan command refuses a {label} planner pin",
              code == 2 and "policy_denied" in (out + err), out + err)

    _patch_config(config_path, lambda cfg: cfg.setdefault("roles", {}).setdefault(
        "plan", {}).__setitem__("model", "codex:gpt-6.2-sol"))
    code, out, err = run(project, ["route", "--role", "plan", "--no-quota"], env)
    check("config cannot move planning off the DeepSeek supervisor",
          code == 3 and "policy_denied" in (out + err), out + err)
    _patch_config(config_path, lambda cfg: cfg["roles"]["plan"].__setitem__("model", "dsh:auto"))

    empty = os.path.join(work, "plan-empty")
    os.makedirs(empty)
    run(empty, ["init"], env)
    _patch_config(os.path.join(empty, "_work", "models", "config.json"),
                  lambda cfg: cfg.__setitem__("lanes", {"codex": {"enabled": True},
                                                        "dsh": {"enabled": False},
                                                        "gemini": {"enabled": True}}))
    code, out, err = run(empty, ["route", "--role", "plan", "--no-quota"], env)
    check("no usable DeepSeek planner fails instead of falling back to GPT",
          code == 3 and "no usable planner" in (out + err), out + err)

    code, out, err = run(project, ["route", "--role", "plan-review",
                                   "--producer", "dsh:auto", "--no-quota", "--json"], env)
    plan = json.loads(out) if code == 0 else {}
    check("GPT strategic advisor reviews the DeepSeek plan independently",
          code == 0 and (plan.get("primary") or {}).get("id") == "codex:gpt-6.2-sol"
          and (plan.get("primary") or {}).get("family") == "openai", out + err)
    code, out, err = run(project, ["route", "--role", "plan-review",
                                   "--producer", "codex:gpt-6.2-sol", "--no-quota"], env)
    check("a GPT-authored plan cannot be reviewed by the same GPT family",
          code == 3 and "no usable model" in (out + err) and "openai" in (out + err), out + err)
    code, out, err = run(project, ["route", "--role", "plan-review",
                                   "--producer", "dsh:auto", "--pin", "codex:gpt-6.3-astra",
                                   "--no-quota", "--json"], env)
    plan = json.loads(out) if code == 0 else {}
    check("plan-review allows same-lane GPT-6.3 Astra escalation",
          code == 0 and (plan.get("primary") or {}).get("id") == "codex:gpt-6.3-astra", out + err)

    run(project, ["team", "scan", "--json", "--no-local"], env)
    code, out, err = run(project, ["team", "add", "p_low/mock-ok"], env)
    check("team approval can add an HTTP candidate for allowed roles", code == 0, out + err)
    code, out, err = run(project, ["route", "--role", "plan", "--no-quota", "--json"], env)
    check("an approved HTTP model still cannot plan for DeepSeek",
          code == 0 and (json.loads(out).get("primary") or {}).get("id") == "dsh:auto", out + err)


def gate_cases(env, work, port_a, port_b):
    """v2.2 gates: plan review, budget, facts, evidence, production, identity, release."""
    import check_docs  # noqa: PLC0415
    import gate_common  # noqa: PLC0415
    import review_budget  # noqa: PLC0415

    def script(project, name, args, extra_env=None):
        done = subprocess.run([sys.executable, os.path.join(SKILL, "scripts", name)] + args,
                              cwd=project, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", env=extra_env or env)
        return done.returncode, done.stdout or "", done.stderr or ""

    def write(path, text):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)

    def write_json(path, data):
        write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")

    def sha(path):
        return hashlib.sha256(open(path, "rb").read()).hexdigest()

    def mtime(path):
        from datetime import datetime
        return datetime.fromtimestamp(os.path.getmtime(path)).astimezone() \
            .isoformat(timespec="seconds")

    def facts_for(project, text=None):
        body = text or (
            "# Facts pack — gate fixture\n\n"
            "## budgets\n\n"
            "| budget | value | changed | reason |\n|---|---|---|---|\n"
            "| review_calls | 2 per milestone | | default |\n"
            "| review_minutes | 30 min | | default |\n")
        write(os.path.join(project, "_work", "facts_pack.md"), body)
        return script(project, "facts_pack.py", ["freeze"])

    # ---------------------------------------------------------------- facts pack
    facts_project = os.path.join(work, "facts-project")
    os.makedirs(facts_project)
    write(os.path.join(facts_project, "_work", "facts_pack.md"),
          "# Facts\n\n## budgets\n\n| budget | value |\n|---|---|\n"
          "| review_calls | 2 per milestone |\n| review_minutes | 30 min |\n")
    code, out, err = script(facts_project, "facts_pack.py", ["check"])
    check("facts_pack: an unversioned pack is refused", code == 3, out + err)
    code, out, err = script(facts_project, "facts_pack.py", ["freeze"])
    check("facts_pack: freeze writes version and hash", code == 0
          and "facts_hash" in open(os.path.join(facts_project, "_work", "facts_pack.md"),
                                   encoding="utf-8").read(), out + err)
    code, out, err = script(facts_project, "facts_pack.py", ["check"])
    check("facts_pack: a frozen pack checks clean", code == 0, out + err)
    with open(os.path.join(facts_project, "_work", "facts_pack.md"), "a",
              encoding="utf-8") as fh:
        fh.write("\n- drifted line\n")
    code, out, err = script(facts_project, "facts_pack.py", ["check"])
    check("facts_pack: an edited body is stale", code == 3, out + err)
    code, out, err = script(facts_project, "facts_pack.py",
                            ["bump", "--reason", "scope added"])
    check("facts_pack: bump increments the version and freezes", code == 0
          and "v2" in out, out + err)
    code, out, err = script(facts_project, "facts_pack.py", ["set-budget",
                                                             "review_calls", "3",
                                                             "--reason", "raise"])
    check("facts_pack: set-budget edits the row and re-freezes", code == 0, out + err)
    show = script(facts_project, "facts_pack.py", ["show", "--json"])[1]
    info = json.loads(show) if show.strip().startswith("{") else {}
    check("facts_pack: show reports the new budget", info.get("budgets", {})
          .get("review_calls") == 3, show)
    with open(os.path.join(facts_project, "_work", "facts_pack.md"), "a",
              encoding="utf-8") as fh:
        fh.write("facts_hash: deadbeef\n")
    code, out, err = script(facts_project, "facts_pack.py", ["check"])
    check("facts_pack: a duplicate hash header is malformed", code == 1, out + err)
    dup = os.path.join(work, "facts-dup")
    os.makedirs(dup)
    write(os.path.join(dup, "_work", "facts_pack.md"),
          "# F\n\n## budgets\n\n| budget | value |\n|---|---|\n"
          "| review_calls | 2 per milestone |\n| review_minutes | 30 min |\n")
    script(dup, "facts_pack.py", ["freeze"])
    with open(os.path.join(dup, "_work", "facts_pack.md"), "a", encoding="utf-8") as fh:
        fh.write("facts_version: 3\n")
    code, out, err = script(dup, "facts_pack.py", ["check"])
    check("facts_pack: duplicate version/header fields are malformed", code == 1, out + err)

    # ---------------------------------------------------------------- test evidence
    evidence_project = os.path.join(work, "evidence-project")
    os.makedirs(evidence_project)
    log = os.path.join(evidence_project, "_work", "sample.log")
    write(log, "\n".join(f"line-{index:02d}-abcdefghijklmnop" for index in range(1, 26)) + "\n")
    evidence = {
        "id": "tests", "protocol_version": 2,
        "command": "python run-tests.py", "argv": ["python", "run-tests.py"],
        "cwd": evidence_project, "exit_code": 0, "timed_out": False,
        "duration_s": 1.0, "started_at": "2026-10-28T23:00:00+08:00",
        "finished_at": "2026-10-28T23:00:01+08:00", "artifacts": [],
        "log_path": "_work/sample.log", "log_sha256": sha(log),
        "stdout_sha256": sha(log),
        "stderr_sha256": hashlib.sha256(b"").hexdigest(),
        "summary": "\n".join(f"line-{index:02d}-abcdefghijklmnop" for index in range(6, 26)),
    }
    write_json(os.path.join(evidence_project, "_work", "evidence", "tests.json"), evidence)
    code, out, err = script(evidence_project, "test_evidence.py",
                            ["record", "--name", "smoke", "--", sys.executable, "-c",
                             "print('evidence-ok')"])
    check("test_evidence: records a passing command",
          code == 0 and os.path.isfile(os.path.join(evidence_project, "_work", "evidence",
                                                    "smoke.json")), out + err)
    code, out, err = script(evidence_project, "test_evidence.py",
                            ["record", "--name", "fail", "--", sys.executable, "-c",
                             "import sys; sys.exit(7)"])
    check("test_evidence: propagates a failing exit code", code == 7, out + err)

    # ---------------------------------------------------------------- envelope + validator
    facts_for(evidence_project)
    plan_text = ("# Plan\n\n## Work packages\n\n| id | output | DoD |\n"
                 "|---|---|---|\n| WP1 | out.txt | produce the output |\n")
    write(os.path.join(evidence_project, "_work", "plan", "plan.md"), plan_text)
    write(os.path.join(evidence_project, "_work", "plan", "review_ledger.md"),
          "# review ledger\n\n| id | round | where | status | reason | owner | budget_change |\n"
          "|---|---|---|---|---|---|---|\n")
    code, out, err = script(evidence_project, "build_envelope.py", [
        "--artifact", "_work/plan/plan.md", "--out", "_work/smoke/env.yaml",
        "--ledger", "_work/plan/review_ledger.md",
        "--unit", "plan::_work/plan/plan.md::work packages",
        "--test-evidence", "_work/evidence/tests.json", "--scope", "test"])
    check("envelope: facts + evidence build succeeds", code == 0, out + err)
    envelope_text = open(os.path.join(evidence_project, "_work", "smoke", "env.yaml"),
                         encoding="utf-8").read()
    check("envelope: carries facts and evidence units",
          "envelope_version: 2" in envelope_text and "facts_hash:" in envelope_text
          and "evidence:tests" in envelope_text and "test_evidence:" in envelope_text,
          envelope_text[:400])
    env_info = {}
    for line in envelope_text.splitlines():
        match = re.match(r"^([A-Za-z_]+):\s*(.*)$", line)
        if match and match.group(1) not in ("units", "test_evidence", "prior_findings"):
            env_info[match.group(1)] = match.group(2).strip().strip('"')

    def result_for(env_path, unit_ids, findings=None, refs=None):
        text = open(env_path, encoding="utf-8").read()
        values = {}
        for line in text.splitlines():
            match = re.match(r"^([A-Za-z_]+):\s*(.*)$", line)
            if match:
                values[match.group(1)] = match.group(2).strip().strip('"')
        return {
            "request_id": values["request_id"],
            "artifact_hash": values["version_hash"],
            "artifact_mtime": values["artifact_mtime"],
            "units_seen": unit_ids,
            "units_confirmed": [{"unit": unit, "observed": f"opened {unit}"}
                                for unit in unit_ids],
            "findings": findings or [],
            "confidence": "high",
            "facts_version": values.get("facts_version", ""),
            "test_refs": refs or [],
            "limitations": [],
        }

    result = result_for(os.path.join(evidence_project, "_work", "smoke", "env.yaml"),
                        ["plan", "evidence:tests"],
                        refs=[{"id": "tests", "command": evidence["command"],
                               "exit_code": 0, "log_sha256": evidence["log_sha256"],
                               "observed": "line-01-abcdefghijklmnop"}])
    result_path = os.path.join(evidence_project, "_work", "smoke", "result.json")
    write_json(result_path, result)
    code, out, err = script(evidence_project, "validate_result.py", [
        "--result", result_path, "--envelope", "_work/smoke/env.yaml"])
    check("validator: a real log excerpt is accepted", code == 0, out + err)
    log_text = open(os.path.join(evidence_project, "_work", "sample.log"),
                    encoding="utf-8").read()
    with open(os.path.join(evidence_project, "_work", "sample.log"), "a",
              encoding="utf-8") as fh:
        fh.write("appended-after-record\n")
    code, out, err = script(evidence_project, "validate_result.py", [
        "--result", result_path, "--envelope", "_work/smoke/env.yaml"])
    check("validator: a log changed after evidence recording is rejected", code == 1,
          out + err)
    write(os.path.join(evidence_project, "_work", "sample.log"), log_text)
    result["test_refs"][0]["observed"] = "line-25-abcdefghijklmnop"
    write_json(result_path, result)
    code, out, err = script(evidence_project, "validate_result.py", [
        "--result", result_path, "--envelope", "_work/smoke/env.yaml"])
    check("validator: an excerpt copied from the summary is rejected", code == 1, out + err)
    result["test_refs"][0]["observed"] = "line-01-abcdefghijklmnop"
    result["test_refs"] = []
    write_json(result_path, result)
    code, out, err = script(evidence_project, "validate_result.py", [
        "--result", result_path, "--envelope", "_work/smoke/env.yaml"])
    check("validator: evidence without test_refs is invalid", code == 1, out + err)
    result["test_refs"] = [{"id": "tests", "command": evidence["command"],
                            "exit_code": 0, "log_sha256": evidence["log_sha256"],
                            "observed": "line-01-abcdefghijklmnop"}]
    result["facts_version"] = "999"
    write_json(result_path, result)
    code, out, err = script(evidence_project, "validate_result.py", [
        "--result", result_path, "--envelope", "_work/smoke/env.yaml"])
    check("validator: a wrong facts_version is rejected", code == 1, out + err)
    with open(os.path.join(evidence_project, "_work", "facts_pack.md"), "a",
              encoding="utf-8") as fh:
        fh.write("\n- post-build drift\n")
    result["facts_version"] = "1"
    write_json(result_path, result)
    code, out, err = script(evidence_project, "validate_result.py", [
        "--result", result_path, "--envelope", "_work/smoke/env.yaml"])
    check("validator: a facts pack mutated after build is rejected", code == 1, out + err)
    facts_text = open(os.path.join(evidence_project, "_work", "facts_pack.md"),
                      encoding="utf-8").read()
    facts_hash = next((line.split(":", 1)[1].strip()
                       for line in facts_text.splitlines()
                       if line.startswith("facts_hash:")), "")
    write(os.path.join(evidence_project, "_work", "facts_pack.md"),
          facts_text.replace(f"facts_hash: {facts_hash}", "facts_hash: " + "0" * 64, 1))
    code, out, err = script(evidence_project, "validate_result.py", [
        "--result", result_path, "--envelope", "_work/smoke/env.yaml"])
    check("validator: an edited facts_hash header is rejected", code == 1, out + err)

    # ---------------------------------------------------------------- plan gate
    gate_project = os.path.join(work, "gate-project")
    os.makedirs(gate_project)
    base_a = f"http://127.0.0.1:{port_a}/v1"
    base_b = f"http://127.0.0.1:{port_b}/v1"
    run(gate_project, ["init"], env)
    run(gate_project, ["add-custom", "g_a", "--base-url", base_a, "--models",
                       "mock-ok", "--auth", "none"], env)
    run(gate_project, ["add-custom", "g_b", "--base-url", base_b, "--format",
                       "anthropic-messages", "--models", "claude-mock",
                       "--auth", "apiKey"], env)
    run(gate_project, ["add-custom", "g_r", "--base-url", base_a, "--models",
                       "mock-review", "--auth", "none"], env)
    run(gate_project, ["key", "set", "g_b", "--from-env", "TEST_KEY"], env)
    config_path = os.path.join(gate_project, "_work", "models", "config.json")
    _patch_config(config_path, lambda cfg: cfg["providers"]["g_a"].__setitem__(
        "overrides", {"mock-ok": {"family": "gate_a"}}))
    _patch_config(config_path, lambda cfg: cfg["providers"]["g_b"].__setitem__(
        "overrides", {"claude-mock": {"family": "gate_b"}}))
    _patch_config(config_path, lambda cfg: cfg["providers"]["g_r"].__setitem__(
        "overrides", {"mock-review": {"family": "gate_r"}}))
    facts_for(gate_project)
    write(os.path.join(gate_project, "_work", "plan", "plan.md"), plan_text)
    write(os.path.join(gate_project, "_work", "plan", "review_ledger.md"),
          "# review ledger\n\n| id | round | where | status | reason | owner | budget_change |\n"
          "|---|---|---|---|---|---|---|\n")
    code, out, err = script(gate_project, "build_envelope.py", [
        "--artifact", "_work/plan/plan.md", "--out", "_work/plan/env_plan.yaml",
        "--ledger", "_work/plan/review_ledger.md",
        "--unit", "plan::_work/plan/plan.md::work packages", "--scope", "plan review"])
    check("plan gate: envelope builds", code == 0, out + err)

    def make_plan_review(project, env_name, result_name, reviewer_model,
                         protocol=True, contract="2.2.0"):
        env_path = os.path.join(project, env_name)
        text = open(env_path, encoding="utf-8").read()
        values = {}
        for line in text.splitlines():
            match = re.match(r"^([A-Za-z_]+):\s*(.*)$", line)
            if match:
                values[match.group(1)] = match.group(2).strip().strip('"')
        result = {
            "request_id": values["request_id"],
            "artifact_hash": values["version_hash"],
            "artifact_mtime": values["artifact_mtime"],
            "units_seen": ["plan"],
            "units_confirmed": [{"unit": "plan", "observed": "work packages"}],
            "findings": [], "confidence": "high", "limitations": [],
            "facts_version": values.get("facts_version", ""),
        }
        result_path = os.path.join(project, result_name)
        write_json(result_path, result)
        call = {
            "request_id": values["request_id"], "status": "ok", "ephemeral": False,
            "schema_valid": True, "model": reviewer_model,
            "contract": {"pinned": contract},
            "envelope_path": os.path.abspath(env_path),
            "envelope_sha256": sha(env_path),
            "result_path": os.path.abspath(result_path),
            "result_sha256": sha(result_path),
            "artifact": os.path.abspath(os.path.join(project, "_work/plan/plan.md")),
            "artifact_sha256": values["version_hash"],
        }
        if protocol:
            call.update({"protocol_version": 2, "role": "plan-review"})
        write_json(os.path.join(project, "_work", "calls",
                                f"{values['request_id']}.json"), call)
        return env_path, result_path, call

    env_path, result_path, call = make_plan_review(
        gate_project, "_work/plan/env_plan.yaml", "_work/plan/plan.review.json",
        "codex:gpt-6.2-sol")
    code, out, err = script(gate_project, "plan_gate.py", [
        "check", "--envelope", "_work/plan/env_plan.yaml",
        "--result", "_work/plan/plan.review.json"])
    check("plan gate: GPT strategic advisor plan review passes", code == 0, out + err)
    call["model"] = "g_b/claude-mock"
    write_json(os.path.join(gate_project, "_work", "calls",
                            f"{call['request_id']}.json"), call)
    code, out, err = script(gate_project, "plan_gate.py", [
        "check", "--envelope", "_work/plan/env_plan.yaml",
        "--result", "_work/plan/plan.review.json"])
    check("plan gate: an HTTP reviewer is refused as strategic advisor",
          code == 6 and "protected GPT reviewer" in (out + err), out + err)
    call["model"] = "codex:gpt-6.2-sol"
    write_json(os.path.join(gate_project, "_work", "calls",
                            f"{call['request_id']}.json"), call)
    os.remove(os.path.join(gate_project, "_work", "calls", f"{call['request_id']}.json"))
    code, out, err = script(gate_project, "plan_gate.py", [
        "check", "--envelope", "_work/plan/env_plan.yaml",
        "--result", "_work/plan/plan.review.json"])
    check("plan gate: a missing call record is not evidence", code == 3, out + err)
    write_json(os.path.join(gate_project, "_work", "calls",
                            f"{call['request_id']}.json"), call)
    with open(os.path.join(gate_project, "_work", "plan", "plan.review.json"), "a",
              encoding="utf-8") as fh:
        fh.write(" ")
    code, out, err = script(gate_project, "plan_gate.py", [
        "check", "--envelope", "_work/plan/env_plan.yaml",
        "--result", "_work/plan/plan.review.json"])
    check("plan gate: a result edited after the call is rejected", code == 4, out + err)
    make_plan_review(gate_project, "_work/plan/env_plan.yaml",
                     "_work/plan/plan.review.json", "codex:gpt-6.2-sol")
    finding = {"id": "F1", "location": "plan", "target": "scope", "severity": "high",
               "severity_basis": "missing gate", "issue": "no gate", "evidence": "text",
               "fix": "add gate", "origin": "independent"}
    env_path, result_path, call = make_plan_review(
        gate_project, "_work/plan/env_plan.yaml", "_work/plan/plan.review.json",
        "codex:gpt-6.2-sol")
    result = json.load(open(result_path, encoding="utf-8"))
    result["findings"] = [finding]
    write_json(result_path, result)
    call["result_sha256"] = sha(result_path)
    write_json(os.path.join(gate_project, "_work", "calls",
                            f"{call['request_id']}.json"), call)
    code, out, err = script(gate_project, "plan_gate.py", [
        "check", "--envelope", "_work/plan/env_plan.yaml",
        "--result", "_work/plan/plan.review.json"])
    check("plan gate: an open high finding blocks dispatch", code == 5, out + err)
    write(os.path.join(gate_project, "_work", "plan", "review_ledger.md"),
          "# review ledger\n\n| id | round | where | status | reason | owner | budget_change |\n"
          "|---|---|---|---|---|---|---|\n| F1 | 1 | plan | rejected | by design | lead | |\n")
    code, out, err = script(gate_project, "plan_gate.py", [
        "check", "--envelope", "_work/plan/env_plan.yaml",
        "--result", "_work/plan/plan.review.json"])
    check("plan gate: a closed finding unblocks", code == 0, out + err)

    # Legacy v1 evidence is accepted only for a call pinned below 2.2.0.
    legacy_env = os.path.join(gate_project, "_work", "plan", "env_legacy.yaml")
    text = open(os.path.join(gate_project, "_work", "plan", "env_plan.yaml"),
                encoding="utf-8").read().replace("envelope_version: 2\n", "")
    write(legacy_env, text)
    legacy_result = result_for(legacy_env, ["plan"], findings=[])
    legacy_result_path = os.path.join(gate_project, "_work", "plan", "legacy.review.json")
    write_json(legacy_result_path, legacy_result)
    legacy_rid = legacy_result["request_id"]
    write_json(os.path.join(gate_project, "_work", "calls", f"{legacy_rid}.json"), {
        "request_id": legacy_rid, "status": "ok", "ephemeral": False,
        "schema_valid": True, "model": "codex:gpt-6.2-sol",
        "contract": {"pinned": "2.1.0"}})
    code, out, err = script(gate_project, "plan_gate.py", [
        "check", "--envelope", "_work/plan/env_legacy.yaml",
        "--result", "_work/plan/legacy.review.json"])
    check("plan gate: legacy 2.1 evidence is accepted with a v1 envelope", code == 0,
          out + err)
    code, out, err = script(gate_project, "plan_gate.py", [
        "check", "--envelope", "_work/plan/env_plan.yaml",
        "--result", "_work/plan/legacy.review.json"])
    check("plan gate: a v2 envelope with a legacy record is rejected", code == 6,
          out + err)

    # Stale plan, missing binding field, missing booleans, migrated planner.
    good_plan = open(os.path.join(gate_project, "_work", "plan", "plan.md"),
                     encoding="utf-8").read()
    with open(os.path.join(gate_project, "_work", "plan", "plan.md"), "a",
              encoding="utf-8") as fh:
        fh.write("\n- changed after review\n")
    code, out, err = script(gate_project, "plan_gate.py", [
        "check", "--envelope", "_work/plan/env_plan.yaml",
        "--result", "_work/plan/plan.review.json"])
    check("plan gate: a plan changed after review is rejected", code == 4, out + err)
    write(os.path.join(gate_project, "_work", "plan", "plan.md"), good_plan)
    code, out, err = script(gate_project, "build_envelope.py", [
        "--artifact", "_work/plan/plan.md", "--out", "_work/plan/env_plan.yaml",
        "--ledger", "_work/plan/review_ledger.md",
        "--unit", "plan::_work/plan/plan.md::work packages", "--scope", "plan review"])
    check("plan gate: envelope rebuilds after the stale-plan test", code == 0, out + err)
    env_path, result_path, call = make_plan_review(
        gate_project, "_work/plan/env_plan.yaml", "_work/plan/plan.review.json",
        "codex:gpt-6.2-sol")
    call_path = os.path.join(gate_project, "_work", "calls", f"{call['request_id']}.json")
    saved_call = dict(call)
    call.pop("artifact_sha256")
    write_json(call_path, call)
    code, out, err = script(gate_project, "plan_gate.py", [
        "check", "--envelope", "_work/plan/env_plan.yaml",
        "--result", "_work/plan/plan.review.json"])
    check("plan gate: a missing artifact_sha256 is rejected", code == 4, out + err)
    call = dict(saved_call, schema_valid=None)
    write_json(call_path, call)
    code, out, err = script(gate_project, "plan_gate.py", [
        "check", "--envelope", "_work/plan/env_plan.yaml",
        "--result", "_work/plan/plan.review.json"])
    check("plan gate: a missing schema_valid is rejected", code == 4, out + err)
    call = dict(saved_call, ephemeral=None)
    write_json(call_path, call)
    code, out, err = script(gate_project, "plan_gate.py", [
        "check", "--envelope", "_work/plan/env_plan.yaml",
        "--result", "_work/plan/plan.review.json"])
    check("plan gate: a missing ephemeral is rejected", code == 4, out + err)
    write_json(call_path, saved_call)
    write(os.path.join(gate_project, "_work", "plan", "planner.json"),
          json.dumps({"planner": "g_b/claude-mock", "requestId": "P2",
                      "plan_sha256": "0" * 64,
                      "plan_mtime": mtime(os.path.join(gate_project, "_work", "plan",
                                                       "plan.md"))}))
    code, out, err = script(gate_project, "plan_gate.py", [
        "check", "--envelope", "_work/plan/env_plan.yaml",
        "--result", "_work/plan/plan.review.json"])
    check("plan gate: a forged planner record is rejected", code == 4, out + err)
    write(os.path.join(gate_project, "_work", "plan", "planner.json"),
          json.dumps({"planner": "mystery/none", "requestId": "P2",
                      "plan_sha256": sha(os.path.join(gate_project, "_work", "plan",
                                                      "plan.md")),
                      "plan_mtime": mtime(os.path.join(gate_project, "_work", "plan",
                                                       "plan.md"))}))
    write_json(os.path.join(gate_project, "_work", "calls", "P2.json"),
               {"request_id": "P2", "status": "ok", "model": "mystery/none",
                "contract": {"pinned": "2.2.0"}})
    code, out, err = script(gate_project, "plan_gate.py", [
        "check", "--envelope", "_work/plan/env_plan.yaml",
        "--result", "_work/plan/plan.review.json"])
    check("plan gate: an unknown producer family is rejected", code == 6, out + err)
    os.remove(os.path.join(gate_project, "_work", "plan", "planner.json"))
    os.remove(os.path.join(gate_project, "_work", "calls", "P2.json"))
    mixed = json.load(open(os.path.join(gate_project, "_work", "plan", "plan.review.json"),
                           encoding="utf-8"))
    mixed["request_id"] = "R-OTHER"
    write_json(os.path.join(gate_project, "_work", "plan", "mixed.review.json"), mixed)
    code, out, err = script(gate_project, "plan_gate.py", [
        "check", "--envelope", "_work/plan/env_plan.yaml",
        "--result", "_work/plan/mixed.review.json"])
    check("plan gate: a result mixed from another request is rejected", code == 4,
          out + err)

    # Default result resolution follows the call record across both historical names.
    env_path, result_path, call = make_plan_review(
        gate_project, "_work/plan/env_plan.yaml", "_work/plan/result.json",
        "codex:gpt-6.2-sol")
    code, out, err = script(gate_project, "plan_gate.py", [
        "check", "--envelope", "_work/plan/env_plan.yaml"])
    check("plan gate: default result follows the bound call record", code == 0, out + err)

    # Plan review is the GPT strategic advisor: HTTP is not a second reviewer path.
    code, out, err = script(gate_project, "build_envelope.py", [
        "--artifact", "_work/plan/plan.md", "--out", "_work/plan/env_http.yaml",
        "--ledger", "_work/plan/review_ledger.md",
        "--unit", "plan::_work/plan/plan.md::work packages", "--scope", "http review"])
    check("http plan-review: envelope builds", code == 0, out + err)
    http_env = os.path.join(gate_project, "_work", "plan", "env_http.yaml")
    http_result = result_for(http_env, ["plan"])
    MockState.review_payload = json.dumps(http_result)
    run(gate_project, ["chains", "set", "http-review", "--models",
                       "g_r/mock-review"], env)
    code, out, err = run(gate_project, [
        "call", "--chain", "http-review", "--role", "plan-review", "--milestone",
        "plan", "--request-id", http_result["request_id"], "--prompt", "review",
        "--schema", os.path.join(SKILL, "assets", "result.schema.json"),
        "--envelope", http_env, "--result-path", "_work/plan/http.review.json"], env)
    check("http plan-review: the fixed GPT strategic-advisor role is policy-denied",
          code == 2 and "policy_denied" in (out + err), out + err)
    check("http plan-review: no fake reviewer record is written",
          gate_common.find_attempt(gate_project, http_result["request_id"]) is None,
          gate_common.find_attempt(gate_project, http_result["request_id"]))

    # HTTP production: the artifact path/hash are recorded relative to --project.
    run(gate_project, ["chains", "set", "http-produce", "--models",
                       "g_r/mock-review"], env)
    produced = os.path.join(gate_project, "out.txt")
    code, out, err = run(gate_project, [
        "call", "--chain", "http-produce", "--role", "produce", "--work-package",
        "WP1", "--produce-artifact", "out.txt", "--output", produced,
        "--request-id", "RHTTPPROD1", "--prompt", "produce"], env)
    model_calls_path = os.path.join(gate_project, "_work", "models", "model_calls.jsonl")
    http_calls = [json.loads(line) for line in open(model_calls_path, encoding="utf-8")
                  if line.strip()] if os.path.isfile(model_calls_path) else []
    produced_rows = [row for row in http_calls
                     if row.get("role") == "produce" and row.get("produceArtifactHash")]
    attempt = gate_common.find_attempt(gate_project, "RHTTPPROD1")
    check("http produce: HTTP production is policy-denied", code == 2
          and "policy_denied" in (out + err) and not produced_rows, out + err)
    check("http produce: no HTTP produce call record was written",
          attempt is None, attempt)
    code, out, err = script(gate_project, "review_budget.py", [
        "adopt", "--request-id", "RHTTPPROD1", "--decision", "adopted",
        "--reason", "http produced"])
    code2, out2, err2 = script(gate_project, "review_budget.py", [
        "deliver", "--tier", "B"])
    check("http produce: no fake produced unit can reach delivery", code != 0
          and code2 == 0, out + err + out2 + err2)

    # Omitted-role models.py calls are production; probe is explicit and text-only.
    noplan = os.path.join(work, "noplan-project")
    os.makedirs(noplan)
    run(noplan, ["init"], env)
    run(noplan, ["add-custom", "n_a", "--base-url", base_a, "--models", "mock-ok",
                 "--auth", "none"], env)
    code, out, err = run(noplan, ["call", "--model", "n_a/mock-ok", "--prompt", "hi"], env)
    check("models: an omitted role is production and needs a reviewed plan", code == 2,
          out + err)
    code, out, err = run(noplan, ["call", "--model", "n_a/mock-ok", "--prompt", "hi",
                                  "--schema", "x.json"], env)
    check("models: schema flags without a review role are refused", code == 2, out + err)
    run(noplan, ["chains", "set", "plain", "--models", "n_a/mock-ok"], env)
    code, out, err = run(noplan, ["call", "--chain", "plain", "--prompt", "hi"], env)
    check("models: an omitted role on a chain is production and needs a plan",
          code == 2, out + err)
    code, out, err = run(noplan, ["call", "--role", "probe", "--model", "n_a/mock-ok",
                                  "--prompt", "hi", "--output", "out.txt"], env)
    check("models: probe rejects an output path", code == 2, out + err)
    code, out, err = run(noplan, ["call", "--role", "probe", "--model", "n_a/mock-ok",
                                  "--prompt", "hi", "--schema", "x.json"], env)
    check("models: probe rejects a schema", code == 2, out + err)
    code, out, err = run(noplan, ["call", "--role", "probe", "--model", "n_a/mock-ok",
                                  "--prompt", "hi", "--work-package", "WP1"], env)
    check("models: probe rejects a work package", code == 2, out + err)
    code, out, err = run(noplan, ["call", "--role", "probe", "--model", "n_a/mock-ok",
                                  "--prompt", "hi"], env)
    check("models: probe still works as a text-only call", code == 0, out + err)

    import argparse as _argparse  # noqa: PLC0415
    import models as models_mod  # noqa: PLC0415
    meta = models_mod._call_meta(_argparse.Namespace(
        role="produce", milestone="M1", work_package="WP1",
        produce_artifact="out.txt", schema=None, envelope=None, result_path=None))
    check("models: an HTTP produce record carries its artifact binding",
          meta.get("role") == "produce" and meta.get("workPackage") == "WP1"
          and meta.get("produceArtifact", "").endswith("out.txt")
          and meta.get("ephemeral") is False and meta.get("protocolVersion") == 2, meta)
    check("models: an omitted role is production even with a schema",
          models_mod._effective_role(_argparse.Namespace(role=None, schema="x.json"))
          == "produce")

    # ---------------------------------------------------------------- review budget
    budget_project = os.path.join(work, "budget-project")
    os.makedirs(budget_project)
    facts_for(budget_project)
    for index, duration in (("R1", 20), ("R2", 15)):
        write_json(os.path.join(budget_project, "_work", "calls", f"{index}.json"), {
            "request_id": index, "status": "ok", "role": "review", "milestone": "M1",
            "duration_s": duration, "model": "g_b/claude-mock", "protocol_version": 2})
    code, out, err = script(budget_project, "review_budget.py",
                            ["check", "--milestone", "M1"])
    check("review budget: a third round needs why-unclosed", code == 3, out + err)
    code, out, err = script(budget_project, "review_budget.py",
                            ["check", "--milestone", "M1", "--why-unclosed",
                             "rounds 1-2 did not close the design"])
    check("review budget: over budget needs a change", code == 4, out + err)
    code, out, err = script(budget_project, "review_budget.py",
                            ["check", "--milestone", "M1", "--why-unclosed", "x",
                             "--budget-change", "one-off"])
    check("review budget: an explicit one-off passes the check", code == 0, out + err)
    code, out, err = script(budget_project, "review_budget.py",
                            ["raise", "--to", "4", "--reason", "raise for closure"])
    check("review budget: raise edits the facts pack", code == 0, out + err)
    code, out, err = script(budget_project, "review_budget.py",
                            ["check", "--milestone", "M1", "--why-unclosed", "x"])
    check("review budget: the raised budget admits the third call", code == 0, out + err)
    code, out, err = script(budget_project, "review_budget.py",
                            ["note-minutes", "--milestone", "M1", "--reason", "over"])
    check("review budget: minute notice is recorded", code == 0, out + err)
    code, info = review_budget.preflight(budget_project, "M1", "review", "R1")
    check("review budget: a request id cannot be reused", code == 2, info)
    code, info = review_budget.preflight(budget_project, "M1", "review", "R3",
                                         why_unclosed="x")
    check("review budget: a reservation is written atomically", code == 0
          and os.path.isfile(os.path.join(budget_project, "_work", "calls", "pending",
                                          "R3.json")), info)
    code, info = review_budget.preflight(budget_project, "M1", "review", "R4",
                                         why_unclosed="x")
    check("review budget: a distinct concurrent id also reserves", code == 0, info)
    review_budget.finalize(budget_project, "R3")
    review_budget.finalize(budget_project, "R4")
    report_text = script(budget_project, "review_budget.py", ["report", "--json"])[1]
    report = json.loads(report_text) if report_text.strip().startswith("{") else {}
    check("review budget: report counts the milestone", report.get("milestones")
          and report["milestones"][0].get("review_calls") == 2, report_text)

    minutes_project = os.path.join(work, "minutes-project")
    os.makedirs(minutes_project)
    facts_for(minutes_project)
    write_json(os.path.join(minutes_project, "_work", "calls", "M1.json"), {
        "request_id": "M1", "status": "ok", "role": "review", "milestone": "M2",
        "duration_s": 1900, "model": "g_b/claude-mock", "protocol_version": 2})
    code, out, err = script(minutes_project, "review_budget.py",
                            ["deliver", "--tier", "B"])
    check("review budget: 31 minutes exceeds the 30-minute budget", code == 5, out + err)
    code, out, err = script(minutes_project, "review_budget.py",
                            ["note-minutes", "--milestone", "M2", "--reason", "over"])
    check("review budget: a minutes row unblocks delivery", code == 0, out + err)
    code, out, err = script(minutes_project, "review_budget.py",
                            ["deliver", "--tier", "B"])
    check("review budget: delivery passes after the minutes row", code == 0, out + err)

    http_minutes = os.path.join(work, "http-minutes")
    os.makedirs(http_minutes)
    facts_for(http_minutes)
    write(os.path.join(http_minutes, "_work", "models", "model_calls.jsonl"),
          "\n".join(json.dumps({
              "ts": "2026-10-29T22:00:00+08:00", "requestId": f"H{index}",
              "model": "g_r/mock-review", "lane": "http", "status": "ok",
              "role": "review", "milestone": "M3", "protocolVersion": 2,
              "latencySeconds": 1000}) for index in range(1, 3)) + "\n")
    code, out, err = script(http_minutes, "review_budget.py",
                            ["deliver", "--tier", "B"])
    check("review budget: HTTP review durations count toward minutes", code == 5,
          out + err)

    # ---------------------------------------------------------------- production/deliver
    prod = os.path.join(work, "prod-project")
    os.makedirs(prod)
    facts_for(prod)
    write(os.path.join(prod, "_work", "plan", "plan.md"), plan_text)
    artifact = os.path.join(prod, "out.txt")
    write(artifact, "produced\n")
    produce = {"request_id": "P1", "status": "ok", "role": "produce",
               "milestone": "M1", "model": "g_b/claude-mock", "protocol_version": 2,
               "work_package": "WP1", "produce_artifact": artifact,
               "produce_artifact_hash": sha(artifact), "routing_tier": "S"}
    write_json(os.path.join(prod, "_work", "calls", "P1.json"), produce)
    code, out, err = script(prod, "review_budget.py", ["deliver", "--tier", "S"])
    check("deliver: a produce unit without adoption blocks", code == 5, out + err)
    code, out, err = script(prod, "review_budget.py",
                            ["adopt", "--request-id", "P1", "--decision", "adopted",
                             "--reason", "integrated"])
    check("deliver: adoption is recorded", code == 0, out + err)
    code, out, err = script(prod, "review_budget.py", ["deliver", "--tier", "S"])
    check("deliver: S/A without a matching independent GPT review blocks", code == 5, out + err)
    produce["work_package"] = "WP9"
    write_json(os.path.join(prod, "_work", "calls", "P1.json"), produce)
    code, out, err = script(prod, "review_budget.py", ["deliver", "--tier", "S"])
    check("deliver: a work package not in the plan is refused", code == 5, out + err)
    produce["work_package"] = "WP1"
    produce["produce_artifact"] = os.path.join(prod, "other.txt")
    write_json(os.path.join(prod, "_work", "calls", "P1.json"), produce)
    code, out, err = script(prod, "review_budget.py", ["deliver", "--tier", "S"])
    check("deliver: the artifact must match the WP output", code == 5, out + err)
    produce["produce_artifact"] = artifact
    produce.pop("routing_tier")
    write_json(os.path.join(prod, "_work", "calls", "P1.json"), produce)
    code, out, err = script(prod, "review_budget.py", ["deliver"])
    check("deliver: a missing tier fails closed", code == 5, out + err)
    code, out, err = script(prod, "review_budget.py", ["deliver", "--tier", "B"])
    check("deliver: B is exempt from the S/A independent-GPT-review chain", code == 0, out + err)
    produce["routing_tier"] = "S"
    write_json(os.path.join(prod, "_work", "calls", "P1.json"), produce)
    produce.pop("produce_artifact_hash")
    write_json(os.path.join(prod, "_work", "calls", "P1.json"), produce)
    code, out, err = script(prod, "review_budget.py", ["deliver", "--tier", "S"])
    check("deliver: a missing artifact hash is refused", code == 5, out + err)
    produce["produce_artifact_hash"] = "0" * 64
    write_json(os.path.join(prod, "_work", "calls", "P1.json"), produce)
    code, out, err = script(prod, "review_budget.py", ["deliver", "--tier", "S"])
    check("deliver: a wrong artifact hash is refused", code == 5, out + err)
    produce["produce_artifact_hash"] = sha(artifact)
    write_json(os.path.join(prod, "_work", "calls", "P1.json"), produce)
    approval = os.path.join(prod, "_work", "gates", "approval.md")
    write(approval, "user approved the deviation\n")
    code, out, err = script(prod, "review_budget.py",
                            ["waive", "--tier", "S", "--approval-ref", approval,
                             "--reason", "lead produced this delivery"])
    check("deliver: a stored approval is required and recorded", code == 0, out + err)
    os.remove(os.path.join(prod, "_work", "calls", "P1.json"))
    with open(approval, "a", encoding="utf-8") as fh:
        fh.write("tampered\n")
    code, out, err = script(prod, "review_budget.py", ["deliver", "--tier", "S"])
    check("deliver: a tampered approval file is refused", code == 5, out + err)
    write(approval, "user approved the deviation\n")
    code, out, err = script(prod, "review_budget.py", ["deliver", "--tier", "S"])
    check("deliver: an approved deviation unblocks S/A without a produce unit", code == 0,
          out + err)

    # ---------------------------------------------------------------- workspace identity
    session_project = os.path.join(work, "session-project")
    os.makedirs(session_project)
    code, out, err = script(session_project, "session.py", ["pin"])
    pin_path = os.path.join(session_project, "_work", "skill_pin.json")
    pin = json.load(open(pin_path, encoding="utf-8")) if os.path.isfile(pin_path) else {}
    check("session: pin stores the workspace identity", code == 0
          and pin.get("workspace", {}).get("root")
          and pin.get("workspace", {}).get("volume"), out + err)
    code, out, err = script(session_project, "session.py", ["check"])
    check("session: the same root passes", code == 0, out + err)
    saved = dict(pin)
    pin["workspace"] = dict(pin["workspace"], drive="Z:")
    write_json(pin_path, pin)
    code, out, err = script(session_project, "session.py", ["check"])
    check("session: a drive mismatch requires re-pin", code == 2, out + err)
    pin["workspace"] = dict(saved["workspace"], volume=1)
    write_json(pin_path, pin)
    code, out, err = script(session_project, "session.py", ["check"])
    check("session: a volume mismatch requires re-pin", code == 2, out + err)
    write_json(pin_path, saved)
    copied = os.path.join(work, "session-copy")
    os.makedirs(os.path.join(copied, "_work"))
    shutil.copyfile(pin_path, os.path.join(copied, "_work", "skill_pin.json"))
    code, out, err = script(copied, "session.py", ["check"])
    check("session: a copied pin is refused in another root", code == 2, out + err)
    legacy = {key: value for key, value in saved.items() if key != "workspace"}
    write_json(pin_path, legacy)
    code, out, err = script(session_project, "session.py", ["check"])
    check("session: a legacy pin requires re-pin", code == 2, out + err)
    write_json(pin_path, saved)
    identity_text = script(session_project, "session.py", ["identity", "--json"])[1]
    identity = json.loads(identity_text) if identity_text.strip().startswith("{") else {}
    check("session: identity reports root/drive/volume", bool(identity.get("root"))
          and bool(identity.get("drive")) and identity.get("volume") is not None,
          identity_text)

    # ---------------------------------------------------------------- check_docs + release
    def docs_fixture(root, *, trigger="甲、乙", version="1.0.0", rules=None,
                     extra_script=False, extra_text="", readme_version=None,
                     changelog_count=1):
        if os.path.isdir(root):
            shutil.rmtree(root)
        rules = rules or "1. **One**\n2. **Two**"
        write(os.path.join(root, "SKILL.md"),
              f"---\nname: fixture\ndescription: fixture. 触发词：{trigger}。\n"
              f"metadata:\n  version: {version}\n  updated: 2026-10-28\n---\n\n"
              f"# Fixture\n\n## Non-negotiables\n\n{rules}\n\n## Scripts\n\n"
              f"`python scripts/a.py`\n{extra_text}")
        write(os.path.join(root, "README.md"),
              f"# Fixture\n\n- 版本：{readme_version or version}（2026-10-28）\n"
              f"- 当前离线自测：{changelog_count} 项（mock）\n\n## 目录\n\n`a.py`\n\n"
              f"## 更新日志\n\n| 版本 | 日期 | 变更 |\n|---|---|---|\n"
              f"| {version} | 2026-10-28 | x；{changelog_count} 项离线自测 |\n")
        write(os.path.join(root, "scripts", "a.py"), "print('ok')\n")
        if extra_script:
            write(os.path.join(root, "scripts", "b.py"), "print('ok')\n")

    docs = os.path.join(work, "docs-fixture")
    docs_fixture(docs)
    issues = check_docs.collect_issues(docs)
    check("check_docs: a clean fixture passes", not issues, issues)
    docs_fixture(docs, trigger="甲、甲")
    codes = {issue["code"] for issue in check_docs.collect_issues(docs)}
    check("check_docs: duplicate trigger words are caught", "trigger" in codes, codes)
    docs_fixture(docs, extra_text="\nF:\\old\\path\n")
    codes = {issue["code"] for issue in check_docs.collect_issues(docs)}
    check("check_docs: an old F: path is caught", "old-path" in codes, codes)
    docs_fixture(docs, extra_text="\nliteral \\n in prose\n")
    codes = {issue["code"] for issue in check_docs.collect_issues(docs)}
    check("check_docs: a literal backslash-n is caught", "literal-newline" in codes, codes)
    docs_fixture(docs, rules="1. **One**\n3. **Three**")
    codes = {issue["code"] for issue in check_docs.collect_issues(docs)}
    check("check_docs: broken rule numbering is caught", "rules" in codes, codes)
    docs_fixture(docs, extra_script=True)
    codes = {issue["code"] for issue in check_docs.collect_issues(docs)}
    check("check_docs: an undocumented script is caught", "script-doc" in codes, codes)
    docs_fixture(docs, readme_version="1.0.1")
    codes = {issue["code"] for issue in check_docs.collect_issues(docs)}
    check("check_docs: a version mismatch is caught", "version" in codes, codes)
    docs_fixture(docs)
    codes = {issue["code"] for issue in check_docs.collect_issues(docs, 2)}
    check("check_docs: a wrong test count is caught", "test-count" in codes, codes)
    real = check_docs.collect_issues(SKILL)
    check("check_docs: the real repository is consistent", not real, real)

    release_root = os.path.join(work, "release-fixture")
    docs_fixture(release_root)
    write(os.path.join(release_root, "scripts", "selftest_models.py"),
          "print('3 passed, 0 failed')\n")
    with open(os.path.join(release_root, "SKILL.md"), "a", encoding="utf-8") as fh:
        fh.write("\n`python scripts/selftest_models.py`\n")
    with open(os.path.join(release_root, "README.md"), "a", encoding="utf-8") as fh:
        fh.write("\n`selftest_models.py`\n")
    git = subprocess.run(["git", "init"], cwd=release_root, capture_output=True, text=True)
    subprocess.run(["git", "config", "core.autocrlf", "false"], cwd=release_root,
                   capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"],
                   cwd=release_root, capture_output=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=release_root,
                   capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=release_root, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=release_root,
                   capture_output=True)
    before = open(os.path.join(release_root, "README.md"), encoding="utf-8").read()
    code, out, err = script(release_root, "release.py",
                            ["--version", "1.1.0", "--note", "test release",
                             "--dry-run"])
    after = open(os.path.join(release_root, "README.md"), encoding="utf-8").read()
    check("release: dry-run changes nothing", code == 0 and before == after, out + err)
    code, out, err = script(release_root, "release.py",
                            ["--version", "1.1.0", "--note", "test release",
                             "--no-push"])
    readme_after = open(os.path.join(release_root, "README.md"), encoding="utf-8").read()
    tagged = subprocess.run(["git", "tag", "--list", "v1.1.0"], cwd=release_root,
                            capture_output=True, text=True).stdout.strip()
    check("release: one command updates version/count and tags", code == 0
          and "1.1.0" in readme_after and "3 项离线自测" in readme_after
          and tagged == "v1.1.0", out + err)
    with open(os.path.join(release_root, "README.md"), "a", encoding="utf-8") as fh:
        fh.write("dirty\n")
    code, out, err = script(release_root, "release.py",
                            ["--version", "1.1.1", "--note", "x", "--no-push"])
    check("release: a dirty tree is refused", code == 1, out + err)
    subprocess.run(["git", "restore", "--source=HEAD", "--", "README.md"],
                   cwd=release_root, capture_output=True)
    subprocess.run(["git", "tag", "v1.2.0"], cwd=release_root, capture_output=True)
    code, out, err = script(release_root, "release.py",
                            ["--version", "1.2.0", "--note", "x", "--no-push"])
    check("release: an existing tag is refused", code == 1, out + err)

    # Commit failure: docs and index restored, HEAD unchanged.
    head_before = subprocess.run(["git", "rev-parse", "HEAD"], cwd=release_root,
                                 capture_output=True, text=True).stdout.strip()
    hook = os.path.join(release_root, ".git", "hooks", "pre-commit")
    write(hook, "#!/bin/sh\nexit 1\n")
    try:
        os.chmod(hook, 0o755)
    except OSError:
        pass
    code, out, err = script(release_root, "release.py",
                            ["--version", "1.3.0", "--note", "x", "--no-push"])
    status = subprocess.run(["git", "status", "--porcelain"], cwd=release_root,
                            capture_output=True, text=True).stdout.strip()
    head_after = subprocess.run(["git", "rev-parse", "HEAD"], cwd=release_root,
                                capture_output=True, text=True).stdout.strip()
    check("release: a failed commit restores docs and index", code == 1
          and head_before == head_after and status == "", out + err + status)
    os.remove(hook)

    # Tag creation failure keeps the release commit.
    ref_hook = os.path.join(release_root, ".git", "hooks", "reference-transaction")
    write(ref_hook, "#!/bin/sh\n[ \"$1\" = \"prepared\" ] || exit 0\n"
                    "while read old new ref; do case \"$ref\" in "
                    "refs/tags/v1.4.0) exit 1 ;; esac; done\nexit 0\n")
    try:
        os.chmod(ref_hook, 0o755)
    except OSError:
        pass
    code, out, err = script(release_root, "release.py",
                            ["--version", "1.4.0", "--note", "x", "--no-push"])
    tag_missing = subprocess.run(["git", "tag", "--list", "v1.4.0"], cwd=release_root,
                                 capture_output=True, text=True).stdout.strip() == ""
    check("release: a tag failure keeps the commit and reports recovery", code == 1
          and tag_missing and "Recover with: git tag" in (out + err), out + err)
    tag_state = subprocess.run(["git", "status", "--porcelain"], cwd=release_root,
                               capture_output=True, text=True).stdout.strip()
    head_state = subprocess.run(["git", "log", "-1", "--format=%s"], cwd=release_root,
                                capture_output=True, text=True).stdout.strip()
    check("release: a tag failure leaves a clean committed tree", tag_state == ""
          and head_state == "release: v1.4.0", tag_state + head_state)
    os.remove(ref_hook)

    # Branch-push failure keeps the local commit and tag.
    remote = os.path.join(work, "release-remote.git")
    subprocess.run(["git", "init", "--bare", remote], capture_output=True, text=True)
    subprocess.run(["git", "remote", "add", "origin", remote], cwd=release_root,
                   capture_output=True)
    subprocess.run(["git", "config", "branch.master.remote", "origin"],
                   cwd=release_root, capture_output=True)
    subprocess.run(["git", "config", "branch.master.merge", "refs/heads/master"],
                   cwd=release_root, capture_output=True)
    reject = os.path.join(remote, "hooks", "pre-receive")
    write(reject, "#!/bin/sh\nexit 1\n")
    try:
        os.chmod(reject, 0o755)
    except OSError:
        pass
    code, out, err = script(release_root, "release.py",
                            ["--version", "1.5.0", "--note", "x"])
    local_tag = subprocess.run(["git", "tag", "--list", "v1.5.0"], cwd=release_root,
                               capture_output=True, text=True).stdout.strip()
    check("release: a branch-push failure keeps the local commit and tag", code == 1
          and local_tag == "v1.5.0" and "Recover with: git push" in (out + err),
          out + err)

    # Branch accepted, tag rejected on a fresh remote: the local tag survives.
    remote2 = os.path.join(work, "release-remote2.git")
    subprocess.run(["git", "init", "--bare", remote2], capture_output=True, text=True)
    reject2 = os.path.join(remote2, "hooks", "pre-receive")
    write(reject2, "#!/bin/sh\nwhile read old new ref; do case \"$ref\" in "
                   "refs/tags/*) exit 1 ;; esac; done\nexit 0\n")
    try:
        os.chmod(reject2, 0o755)
    except OSError:
        pass
    subprocess.run(["git", "remote", "set-url", "origin", remote2], cwd=release_root,
                   capture_output=True)
    code, out, err = script(release_root, "release.py",
                            ["--version", "1.6.0", "--note", "x"])
    remote_tag = subprocess.run(["git", "--git-dir", remote2, "tag", "--list", "v1.6.0"],
                                capture_output=True, text=True).stdout.strip()
    local_tag = subprocess.run(["git", "tag", "--list", "v1.6.0"], cwd=release_root,
                               capture_output=True, text=True).stdout.strip()
    check("release: a tag-push failure keeps the local tag", code == 1
          and remote_tag == "" and local_tag == "v1.6.0"
          and "Recover with: git push origin v1.6.0" in (out + err), out + err)


def iteration_cases(env, work):
    """v2.3.0 self-bootstrap: dual worktrees, commit-bound evidence, comparison, promotion, rollback."""
    import shutil

    def script(project, name, args, extra_env=None):
        local = os.path.join(project, "scripts", name)
        path = local if os.path.isfile(local) else os.path.join(SKILL, "scripts", name)
        done = subprocess.run([sys.executable, path] + args,
                              cwd=project, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", env=extra_env or env)
        return done.returncode, done.stdout or "", done.stderr or ""

    def read(path):
        with open(path, encoding="utf-8-sig") as fh:
            return fh.read()

    def write(path, text):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)

    def write_json(path, data):
        write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")

    def sha(path):
        return hashlib.sha256(open(path, "rb").read()).hexdigest()

    def head(project):
        return subprocess.run(["git", "-C", project, "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()

    def git(project, *args):
        return subprocess.run(["git", "-C", project] + list(args), capture_output=True,
                              text=True, encoding="utf-8", errors="replace")

    def smoke(ok):
        code = "print('261 passed, 0 failed')" if ok else "import sys; sys.exit(9)"
        return f'"{sys.executable}" -c "{code}"'

    def make_fixture(name):
        base = os.path.join(work, name)
        stable = os.path.join(base, "stable")
        cand = os.path.join(base, "candidate")
        os.makedirs(stable)
        for doc in ("SKILL.md", "README.md", ".gitignore"):
            shutil.copy2(os.path.join(SKILL, doc), os.path.join(stable, doc))
        for folder in ("scripts", "references", "assets"):
            shutil.copytree(os.path.join(SKILL, folder), os.path.join(stable, folder),
                            ignore=shutil.ignore_patterns("__pycache__"))
        skill = read(os.path.join(stable, "SKILL.md"))
        skill = re.sub(r"^(\s*version:\s*)\S+", r"\g<1>2.2.0", skill, count=1, flags=re.M)
        skill = re.sub(r"^(\s*updated:\s*)\S+", r"\g<1>2026-10-29", skill, count=1, flags=re.M)
        write(os.path.join(stable, "SKILL.md"), skill)
        readme = read(os.path.join(stable, "README.md"))
        readme = re.sub(r"^- 版本：.*$", "- 版本：2.2.0（2026-10-29）", readme, count=1, flags=re.M)
        readme = re.sub(r"^- 当前离线自测：.*$",
                        "- 当前离线自测：260 项（mock providers，不联网）",
                        readme, count=1, flags=re.M)
        readme = re.sub(r"^\| 2\.3\.0 \|.*\n", "", readme, flags=re.M)
        write(os.path.join(stable, "README.md"), readme)
        git(stable, "init", "-q")
        git(stable, "config", "user.email", "selftest@example.com")
        git(stable, "config", "user.name", "selftest")
        git(stable, "add", "-A")
        git(stable, "commit", "-qm", "stable v2.2.0")
        git(stable, "tag", "v2.2.0")
        return stable, cand

    def seed_plan(stable):
        write(os.path.join(stable, "_work", "facts_pack.md"),
              "# Facts\n\n## budgets\n\n| budget | value |\n|---|---|\n"
              "| review_calls | 2 per milestone |\n| review_minutes | 30 min |\n")
        write(os.path.join(stable, "_work", "plan", "plan.md"),
              "# Plan\n\n## Work packages\n\n| id | output | DoD |\n|---|---|---|\n"
              "| WP1 | scripts/feature.py | works |\n")
        write(os.path.join(stable, "_work", "plan", "review_ledger.md"),
              "# review ledger\n\n| id | round | where | status | reason | owner |"
              " budget_change |\n|---|---|---|---|---|---|---|\n")
        code, out, err = script(stable, "facts_pack.py", ["freeze"])
        code, out, err = script(stable, "build_envelope.py", [
            "--artifact", "_work/plan/plan.md", "--out", "_work/plan/env_plan.yaml",
            "--ledger", "_work/plan/review_ledger.md",
            "--unit", "plan::_work/plan/plan.md::WP1"])
        if code != 0:
            return code, out, err
        values = {}
        for line in read(os.path.join(stable, "_work/plan/env_plan.yaml")).splitlines():
            match = re.match(r"^([A-Za-z_]+):\s*(.*)$", line)
            if match:
                values[match.group(1)] = match.group(2).strip().strip('"')
        result = {
            "request_id": values["request_id"], "artifact_hash": values["version_hash"],
            "artifact_mtime": values["artifact_mtime"], "units_seen": ["plan"],
            "units_confirmed": [{"unit": "plan", "observed": "WP1"}], "findings": [],
            "confidence": "high", "limitations": [],
            "facts_version": values.get("facts_version", ""),
        }
        result_path = os.path.join(stable, "_work/plan/plan.review.json")
        write_json(result_path, result)
        call = {
            "request_id": values["request_id"], "status": "ok", "ephemeral": False,
            "schema_valid": True, "model": "codex:gpt-5.1", "protocol_version": 2,
            "role": "plan-review", "contract": {"pinned": "2.3.0"},
            "envelope_path": os.path.abspath(
                os.path.join(stable, "_work/plan/env_plan.yaml")),
            "envelope_sha256": sha(os.path.join(stable, "_work/plan/env_plan.yaml")),
            "result_path": os.path.abspath(result_path), "result_sha256": sha(result_path),
            "artifact": os.path.abspath(os.path.join(stable, "_work/plan/plan.md")),
            "artifact_sha256": values["version_hash"],
        }
        write_json(os.path.join(stable, "_work", "calls",
                                values["request_id"] + ".json"), call)
        return script(stable, "plan_gate.py", [
            "check", "--envelope", "_work/plan/env_plan.yaml",
            "--result", "_work/plan/plan.review.json"])

    def prepare_candidate(cand, count=261):
        skill_path = os.path.join(cand, "SKILL.md")
        skill = read(skill_path)
        skill = re.sub(r"^(\s*version:\s*)\S+", r"\g<1>2.3.0", skill, count=1, flags=re.M)
        skill = re.sub(r"^(\s*updated:\s*)\S+", r"\g<1>2026-11-02", skill, count=1, flags=re.M)
        if "feature.py" not in skill:
            skill += "\nCandidate feature: `scripts/feature.py`.\n"
        write(skill_path, skill)
        readme_path = os.path.join(cand, "README.md")
        readme = read(readme_path)
        readme = re.sub(r"^- 版本：.*$", "- 版本：2.3.0（2026-11-02）", readme, count=1,
                        flags=re.M)
        readme = re.sub(r"^- 当前离线自测：.*$",
                        f"- 当前离线自测：{count} 项（mock providers，不联网）",
                        readme, count=1, flags=re.M)
        row = (f"| 2.3.0 | 2026-11-02 | 自举迭代候选；{count} 项离线自测 |")
        if "| 2.3.0 |" in readme:
            readme = re.sub(r"^\| 2\.3\.0 \|.*$", row, readme, count=1, flags=re.M)
        else:
            head_row = "## 更新日志\n\n| 版本 | 日期 | 变更 |\n|---|---|---|\n"
            readme = readme.replace(head_row, head_row + row + "\n", 1)
        if "feature.py" not in readme:
            readme += "\n候选版新增 `scripts/feature.py`。\n"
        write(readme_path, readme)
        write(os.path.join(cand, "scripts", "feature.py"),
              '"""Candidate feature."""\n\ndef value():\n    return 1\n')
        git(cand, "add", "-A")
        git(cand, "commit", "-qm", "candidate v2.3.0")
        return head(cand)

    # ------------------------------------------------------------ main flow
    stable, cand = make_fixture("iteration-main")
    code, out, err = seed_plan(stable)
    check("iteration: plan gate fixture passes", code == 0, out + err)
    stable_head = head(stable)
    code, out, err = script(stable, "iteration.py",
                            ["init", "--candidate", cand, "--stable", "v2.2.0"])
    manifest_path = os.path.join(stable, "_work", "iteration", "iteration.json")
    candidate_id = os.path.join(cand, "_work", "iteration", "candidate.json")
    manifest = json.loads(read(manifest_path)) if os.path.isfile(manifest_path) else {}
    check("iteration: init creates the manifest, worktree and candidate identity",
          code == 0 and os.path.isfile(candidate_id)
          and manifest.get("orchestrator", {}).get("version") == "2.2.0"
          and manifest.get("target", {}).get("version") == "2.3.0"
          and os.path.isfile(os.path.join(cand, "SKILL.md")), out + err)
    state = json.loads(read(os.path.join(stable, "_work", "iteration", "state.json")))
    check("iteration: init pins the stable executor as the default",
          state.get("default_executor", {}).get("version") == "2.2.0", str(state))
    code, out, err = script(stable, "iteration.py", ["status"])
    check("iteration: status names both roles and finds no drift",
          code == 0 and "stable" in out and "candidate" in out and "identity" in out, out + err)
    code, out, err = script(cand, "iteration.py", ["status"])
    check("iteration: gates refuse to run from the candidate's copy",
          code == 2 and "stable workspace" in out + err, out + err)
    code, out, err = script(stable, "session.py", ["pin"])
    code2, out2, err2 = script(stable, "session.py", ["status", "--stage", "开发"])
    check("iteration: session status prints the dual identity",
          code == 0 and code2 == 0 and "stable v2.2.0" in out2
          and "candidate v2.3.0" in out2, out + out2 + err + err2)
    code, out, err = script(stable, "iteration.py",
                            ["guard", "--path", os.path.join(cand, "scripts", "x.py"),
                             "--expect", "candidate"])
    code2, out2, err2 = script(stable, "iteration.py",
                               ["guard", "--path", os.path.join(stable, "scripts", "x.py"),
                                "--expect", "candidate"])
    check("iteration: guard assigns each path to exactly one workspace",
          code == 0 and code2 == 4, out + out2 + err + err2)
    code, out, err = script(stable, "iteration.py", [
        "decide", "--topic", "candidate layout", "--option", "A: one file",
        "--option", "B: package", "--decision", "B", "--reason", "testable",
        "--by", "user"])
    decisions = os.path.join(stable, "_work", "iteration", "decisions.jsonl")
    check("iteration: a major decision is recorded with its commit",
          code == 0 and os.path.isfile(decisions) and "candidate layout" in read(decisions),
          out + err)
    code, out, err = script(stable, "iteration.py",
                            ["init", "--candidate", cand, "--stable", "v2.2.0"])
    check("iteration: a second init is refused", code == 2, out + err)
    code, out, err = script(stable, "iteration.py", [
        "baseline", "--", sys.executable, "-c", "print('260 passed, 0 failed')"])
    baseline = json.loads(read(os.path.join(stable, "_work", "iteration", "baseline.json"))) \
        if code == 0 else {}
    check("iteration: baseline records the stable test count",
          code == 0 and baseline.get("tests", {}).get("passed") == 260, out + err)

    write(os.path.join(stable, "scripts", "hot_swap.py"), "VALUE = 1\n")
    code, out, err = script(stable, "iteration.py", ["status"])
    check("iteration: a changed stable executor blocks status", code == 3, out + err)
    os.remove(os.path.join(stable, "scripts", "hot_swap.py"))
    code, out, err = script(stable, "iteration.py", ["status"])
    check("iteration: removing the stray file clears the block", code == 0, out + err)

    candidate_core = os.path.join(cand, "scripts", "session.py")
    original_core = read(candidate_core)
    write(candidate_core, "raise RuntimeError('candidate core is broken')\n")
    code, out, err = script(stable, "iteration.py", ["status"])
    code2, out2, err2 = script(stable, "session.py", ["status", "--stage", "开发"])
    git(cand, "checkout", "--", "scripts/session.py")
    check("iteration: a broken candidate core does not affect the stable executor",
          code == 0 and code2 == 0 and read(candidate_core) == original_core,
          out + out2 + err + err2)

    cand_head = prepare_candidate(cand)
    code, out, err = script(stable, "iteration.py", ["evidence", "--", sys.executable,
                                                     "-c", "print('261 passed, 0 failed')"])
    record_path = os.path.join(cand, "_work", "evidence", "iteration-candidate.json")
    record = json.loads(read(record_path)) if os.path.isfile(record_path) else {}
    check("iteration: evidence binds the exact candidate commit",
          code == 0 and record.get("git_head") == cand_head
          and record.get("tests_passed") == 261, out + err + str(record))
    code, out, err = script(stable, "iteration.py", ["compare"])
    report_path = os.path.join(stable, "_work", "iteration", "comparison.json")
    report = json.loads(read(report_path)) if os.path.isfile(report_path) else {}
    check("iteration: comparison passes with one more test",
          code == 0 and report.get("verdict") == "pass"
          and report.get("tests", {}).get("delta") == 1
          and "feature.py" in report.get("capabilities", {}).get("added", []), out + err)
    code, out, err = script(stable, "iteration.py", [
        "promote", "--smoke-command", smoke(True)])
    check("iteration: promotion needs the user's approval", code == 4, out + err)
    code, out, err = script(stable, "iteration.py",
                            ["approve", "--by", "user", "--note", "accepted"])
    check("iteration: approval records the compared commit",
          code == 0 and os.path.isfile(os.path.join(stable, "_work", "iteration",
                                                    "approval.json")), out + err)
    with open(os.path.join(cand, "_work", "evidence", "iteration-candidate.json"), "a",
              encoding="utf-8") as fh:
        fh.write("\n")
    code, out, err = script(stable, "iteration.py", [
        "promote", "--smoke-command", smoke(True)])
    check("iteration: changed trusted evidence blocks promotion", code == 4, out + err)
    script(stable, "iteration.py", ["evidence", "--", sys.executable,
                                     "-c", "print('261 passed, 0 failed')"])
    code, out, err = script(stable, "iteration.py", [
        "promote", "--smoke-command", smoke(True)])
    check("iteration: promotion needs the release tag", code == 4 and "tag" in out + err,
          out + err)
    git(cand, "tag", "-f", "v2.3.0")
    code, out, err = script(stable, "iteration.py", [
        "promote", "--smoke-command", smoke(False)])
    restored = head(stable)
    state = json.loads(read(os.path.join(stable, "_work", "iteration", "state.json")))
    manifest = json.loads(read(manifest_path))
    check("iteration: a failed promotion smoke restores the stable commit",
          code == 5 and restored == stable_head
          and state.get("default_executor", {}).get("version") == "2.2.0"
          and manifest.get("stage") == "rolled_back", out + err)
    code, out, err = script(stable, "iteration.py", [
        "promote", "--smoke-command", smoke(True)])
    state = json.loads(read(os.path.join(stable, "_work", "iteration", "state.json")))
    shims = [name for name in os.listdir(os.path.join(stable, "_work", "iteration"))
             if name.startswith("rollback-") and name.endswith(".py")]
    manifest = json.loads(read(manifest_path))
    check("iteration: a passing promotion fast-forwards and switches the default executor",
          code == 0 and head(stable) == cand_head
          and state.get("default_executor", {}).get("version") == "2.3.0"
          and manifest.get("orchestrator", {}).get("version") == "2.3.0" and shims,
          out + err)
    code, out, err = script(stable, "iteration.py",
                            ["rollback", "--yes", "--smoke-command", smoke(True)])
    state = json.loads(read(os.path.join(stable, "_work", "iteration", "state.json")))
    check("iteration: rollback restores the old commit and executor",
          code == 0 and head(stable) == stable_head
          and state.get("default_executor", {}).get("version") == "2.2.0", out + err)

    # Promote again, break the promoted controller, and prove the generated shim still rolls back.
    code, out, err = script(stable, "iteration.py", [
        "promote", "--smoke-command", smoke(True)])
    shims = [name for name in os.listdir(os.path.join(stable, "_work", "iteration"))
             if name.startswith("rollback-") and name.endswith(".py")]
    write(os.path.join(stable, "scripts", "iteration.py"),
          "raise RuntimeError('promoted controller is broken')\n")
    git(stable, "add", "scripts/iteration.py")
    git(stable, "commit", "-qm", "break controller on purpose")
    shim_code = subprocess.run([sys.executable,
                                os.path.join(stable, "_work", "iteration", shims[0]), "--yes"],
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace")
    state = json.loads(read(os.path.join(stable, "_work", "iteration", "state.json")))
    controller = read(os.path.join(stable, "scripts", "iteration.py"))
    check("iteration: the standalone shim rolls back without importing the promoted code",
          code == 0 and shim_code.returncode == 0 and head(stable) == stable_head
          and state.get("default_executor", {}).get("version") == "2.2.0"
          and "promoted controller is broken" not in controller,
          out + (shim_code.stdout or "") + (shim_code.stderr or ""))

    # ------------------------------------------------------------ blocked comparisons
    stable2, cand2 = make_fixture("iteration-block")
    seed_plan(stable2)
    script(stable2, "iteration.py", ["init", "--candidate", cand2, "--stable", "v2.2.0"])
    script(stable2, "iteration.py", [
        "baseline", "--", sys.executable, "-c", "print('260 passed, 0 failed')"])
    prepare_candidate(cand2, count=259)
    script(stable2, "iteration.py", [
        "evidence", "--", sys.executable, "-c", "print('259 passed, 0 failed')"])
    code, out, err = script(stable2, "iteration.py", ["compare"])
    check("iteration: fewer tests than baseline block the comparison",
          code == 4 and "test count regressed" in out + err, out + err)
    code, out, err = script(stable2, "iteration.py", [
        "compare", "--accept-fewer-tests", "259", "--reason", "redundant cases removed"])
    check("iteration: an explicit, reasoned test-count drop is accepted",
          code == 0 and "accepted" in out + err, out + err)
    append = os.path.join(cand2, "scripts", "feature.py")
    with open(append, "a", encoding="utf-8") as fh:
        fh.write("\n# drift\n")
    git(cand2, "add", "-A")
    git(cand2, "commit", "-qm", "candidate drift")
    code, out, err = script(stable2, "iteration.py", ["compare"])
    check("iteration: evidence for an older commit is stale", code == 4 and "evidence names" in
          out + err, out + err)
    script(stable2, "iteration.py", [
        "evidence", "--", sys.executable, "-c", "print('259 passed, 0 failed')"])
    os.remove(os.path.join(cand2, "scripts", "reap_turns.py"))
    for doc in ("SKILL.md", "README.md"):
        path = os.path.join(cand2, doc)
        text = "\n".join(line for line in read(path).splitlines()
                         if "reap_turns.py" not in line) + "\n"
        write(path, text)
    git(cand2, "add", "-A")
    git(cand2, "commit", "-qm", "drop a stable capability")
    script(stable2, "iteration.py", [
        "evidence", "--", sys.executable, "-c", "print('259 passed, 0 failed')"])
    code, out, err = script(stable2, "iteration.py", ["compare"])
    check("iteration: removing a capability without a migration blocks",
          code == 4 and "capabilities removed" in out + err, out + err)

    # Candidate release: the second suite run is bound to the release commit, and only then
    # does the tag exist. A fake suite keeps this case fast.
    write(os.path.join(cand2, "scripts", "selftest_models.py"),
          "print('3 passed, 0 failed')\n")
    git(cand2, "add", "-A")
    git(cand2, "commit", "-qm", "fast release suite")
    code, out, err = script(cand2, "release.py", [
        "--version", "2.3.0", "--note", "candidate release", "--no-push"])
    release_path = os.path.join(cand2, "_work", "iteration", "release.json")
    release = json.loads(read(release_path)) if os.path.isfile(release_path) else {}
    tagged = subprocess.run(["git", "-C", cand2, "tag", "--points-at", "HEAD"],
                            capture_output=True, text=True).stdout.split()
    check("iteration: candidate release binds evidence to the tagged commit",
          code == 0 and release.get("commit") == head(cand2)
          and release.get("tests_passed") == 3 and "v2.3.0" in tagged, out + err)


def governance_cases(env, work):
    """v2.4 authority: mandate, intake, levels, requests, grants, guards, mode, records."""
    import authority as authority_mod  # noqa: PLC0415

    auth = os.path.join(SKILL, "scripts", "authority.py")
    gov = os.path.join(work, "governance-project")
    os.makedirs(gov)

    def write(path, text):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)

    def read(path):
        with open(path, encoding="utf-8-sig") as fh:
            return fh.read()

    def auth_run(args):
        done = subprocess.run([sys.executable, auth] + args, cwd=gov,
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", env=env)
        return done.returncode, done.stdout or "", done.stderr or ""

    def as_json(text):
        start = text.find("{")
        if start < 0:
            return {}
        try:
            return json.loads(text[start:])
        except ValueError:
            return {}

    def governance_dir():
        return os.path.join(gov, "_work", "governance")

    approval = os.path.join(gov, "approval.md")
    write(approval, "I approve this test grant. - user\n")
    write(os.path.join(gov, "README.md"), "# fixture\n")
    write(os.path.join(gov, "evidence.log"), "load test: 50 workers\n")

    code, out, err = auth_run(["init", "--goal", "governance fixture",
                               "--hard-constraint", "no network",
                               "--path", "scripts/", "--model", "codex:*",
                               "--gpt-calls", "8", "--strictness", "normal"])
    check("governance: init writes mandate, control and sentinel", code == 0
          and os.path.isfile(os.path.join(governance_dir(), "mandate.json"))
          and os.path.isfile(os.path.join(governance_dir(), "control.json"))
          and os.path.isfile(os.path.join(governance_dir(), "ENABLED")), out + err)
    code, out, err = auth_run(["check"])
    check("governance: a fresh state checks clean", code == 0, out + err)
    code, out, err = auth_run(["init", "--goal", "second"])
    check("governance: init without --force is refused", code == 4, out + err)
    mandate_path = os.path.join(governance_dir(), "mandate.json")
    mandate = json.loads(read(mandate_path))
    mandate["goal"] = "tampered"
    write(mandate_path, json.dumps(mandate, ensure_ascii=False, indent=2) + "\n")
    code, out, err = auth_run(["check"])
    check("governance: a hand-edited mandate is stale", code == 3, out + err)
    auth_run(["init", "--goal", "governance fixture",
              "--hard-constraint", "no network", "--path", "scripts/",
              "--model", "codex:*", "--gpt-calls", "8", "--force"])

    levels = {}
    for kind in ("target", "direction", "implementation", "unknown", "release"):
        code, out, err = auth_run(["classify", "--kind", kind, "--json"])
        levels[kind] = as_json(out).get("level")
    check("governance: classifier maps L1/L2/L3 and unknown to L1",
          levels.get("target") == "L1" and levels.get("direction") == "L2"
          and levels.get("implementation") == "L3" and levels.get("unknown") == "L1"
          and levels.get("release") == "L1", str(levels))
    code, out, err = auth_run(["classify", "--kind", "architecture-initial",
                               "--strictness", "high", "--json"])
    check("governance: high strictness escalates an initial architecture",
          as_json(out).get("level") == "L2", out + err)
    code, out, err = auth_run(["classify", "--kind", "direction",
                               "--strictness", "low", "--json"])
    check("governance: low strictness cannot lower a direction change",
          as_json(out).get("level") == "L2", out + err)

    code, out, err = auth_run(["request", "--kind", "direction", "--subject", "storage",
                               "--topic", "use SQLite", "--proposal", "SQLite", "--json"])
    first = as_json(out).get("id")
    code2, out2, err2 = auth_run(["request", "--kind", "direction", "--subject", "storage",
                                  "--topic", "use SQLite again", "--proposal", "SQLite",
                                  "--json"])
    check("governance: one canonical key, one open request", code == 0 and code2 == 0
          and first and as_json(out2).get("id") == first, out + out2 + err + err2)
    code, out, err = auth_run(["pending"])
    check("governance: pending lists the open request", code == 0 and first in out,
          out + err)
    code, out, err = auth_run(["resolve", "--request", first, "--decision", "accept",
                               "--by", "user", "--note", "accepted",
                               "--approval-ref", approval])
    check("governance: resolve accept closes the request", code == 0, out + err)
    code, out, err = auth_run(["guard", "--op", "produce", "--change", "direction",
                               "--subject", "storage", "--path",
                               os.path.join(gov, "scripts", "q.py"),
                               "--model", "codex:auto", "--json"])
    check("governance: an accepted L2 change guards clean", code == 0, out + err)
    code, out, err = auth_run(["request", "--kind", "direction", "--subject", "cache",
                               "--topic", "cache in process", "--proposal", "dict", "--json"])
    second = as_json(out).get("id")
    code, out, err = auth_run(["resolve", "--request", second, "--decision", "reject",
                               "--by", "user", "--note", "rejected",
                               "--direction-key", "direction:cache",
                               "--approval-ref", approval])
    code, out, err = auth_run(["guard", "--op", "produce", "--change", "direction",
                               "--subject", "cache", "--path",
                               os.path.join(gov, "scripts", "r.py"),
                               "--model", "codex:auto", "--json"])
    check("governance: a rejected direction blocks its key", code == 4, out + err)
    code, out, err = auth_run(["decide", "--kind", "implementation", "--subject", "cache",
                               "--topic", "cache again", "--proposal", "dict",
                               "--decision", "accept", "--by", "agent", "--level", "L3",
                               "--direction-key", "direction:cache",
                               "--supersedes", "D-not-a-decision", "--reason", "try"])
    check("governance: an L3/agent decision cannot supersede a rejection", code == 4,
          out + err)

    code, out, err = auth_run(["request", "--kind", "direction", "--subject", "reopen-test",
                               "--topic", "reopen", "--proposal", "x",
                               "--evidence-ref", "log:evidence.log", "--json"])
    reopen_id = as_json(out).get("id")
    auth_run(["resolve", "--request", reopen_id, "--decision", "reject", "--by", "user",
              "--note", "no", "--approval-ref", approval])
    code, out, err = auth_run(["request", "--kind", "direction", "--subject", "reopen-test",
                               "--topic", "reopen again", "--proposal", "x",
                               "--reopen", "--reason", "again", "--evidence-ref",
                               "log:evidence.log", "--json"])
    check("governance: reopening needs evidence not already on the settled record",
          code == 4, out + err)

    code, out, err = auth_run(["grant", "--to", "lead", "--ops", "produce,write",
                               "--paths", "scripts/", "--models", "codex:*",
                               "--max-calls", "2", "--by", "user", "--reason", "fixture",
                               "--approval-ref", approval, "--json"])
    grant_payload = as_json(out)
    grant_id = grant_payload.get("id") or (grant_payload.get("grant") or {}).get("id")
    check("governance: grant accepts comma-separated ops", code == 0 and grant_id, out + err)
    code, out, err = auth_run(["guard", "--op", "produce", "--change", "implementation",
                               "--subject", "one", "--path",
                               os.path.join(gov, "scripts", "s.py"),
                               "--model", "codex:auto", "--json"])
    check("governance: an in-scope produce is allowed", code == 0, out + err)
    code, out, err = auth_run(["guard", "--op", "produce", "--change", "implementation",
                               "--subject", "two", "--path",
                               os.path.join(gov, "scripts", "t.py"),
                               "--model", "codex:auto", "--json"])
    check("governance: a second call fits the grant", code == 0, out + err)
    code, out, err = auth_run(["guard", "--op", "produce", "--change", "implementation",
                               "--subject", "three", "--path",
                               os.path.join(gov, "scripts", "u.py"),
                               "--model", "codex:auto", "--json"])
    check("governance: the third call exhausts the grant budget", code == 4, out + err)
    code, out, err = auth_run(["guard", "--op", "produce", "--change", "implementation",
                               "--subject", "outside", "--path",
                               os.path.join(gov, "secret", "v.py"),
                               "--model", "codex:auto", "--json"])
    check("governance: an out-of-scope path is denied", code == 4, out + err)
    code, out, err = auth_run(["grant", "--to", "lead", "--parent", grant_id,
                               "--ops", "produce", "--paths", "../",
                               "--by", "user", "--reason", "widen",
                               "--approval-ref", approval])
    check("governance: a child grant cannot widen its parent", code == 4, out + err)

    auth_run(["register", "--agent", "A1", "--parent", "lead"])
    code, out, err = auth_run(["grant", "--to", "A1", "--ops", "produce",
                               "--paths", "scripts/", "--max-calls", "1",
                               "--by", "user", "--reason", "child",
                               "--approval-ref", approval])
    code, out, err = auth_run(["guard", "--op", "produce", "--change", "implementation",
                               "--subject", "child", "--path",
                               os.path.join(gov, "scripts", "w.py"),
                               "--model", "codex:auto", "--agent", "A1", "--json"])
    check("governance: a registered subagent uses its own narrow grant", code == 0, out + err)
    code, out, err = auth_run(["guard", "--op", "produce", "--change", "implementation",
                               "--subject", "unknown", "--path",
                               os.path.join(gov, "scripts", "x.py"),
                               "--model", "codex:auto", "--agent", "A2", "--json"])
    check("governance: an unregistered agent is denied", code == 4, out + err)

    auth_run(["grant", "--to", "lead", "--ops", "plugin-use", "--paths", "scripts/",
              "--by", "user", "--reason", "plugin", "--approval-ref", approval])
    code, out, err = auth_run(["plugin", "add", "--name", "echo", "--op", "echo",
                               "--by", "user", "--reason", "fixture",
                               "--approval-ref", approval])
    code, out, err = auth_run(["guard", "--op", "plugin-use", "--plugin", "echo",
                               "--subject", "echo", "--json"])
    check("governance: a registered plugin use is allowed", code == 0, out + err)
    code, out, err = auth_run(["guard", "--op", "plugin-use", "--plugin", "nope",
                               "--subject", "echo", "--json"])
    check("governance: an unregistered plugin is denied", code == 4, out + err)

    control_path = os.path.join(governance_dir(), "control.json")
    control = json.loads(read(control_path))
    write(control_path, "{ broken")
    code, out, err = auth_run(["guard", "--op", "review", "--model", "codex:auto", "--json"])
    check("governance: corrupt control fails closed", code == 3, out + err)
    write(control_path, json.dumps(control, ensure_ascii=False, indent=2) + "\n")

    code, out, err = auth_run(["intake", "--summary", "use a prompt", "--kind", "idea",
                               "--verdict", "reject", "--assessment", "not enforcement",
                               "--evidence", "requirement", "--evidence-ref",
                               "log:evidence.log", "--alternative", "script gate",
                               "--direction-key", "enforcement"])
    check("governance: intake reject needs and accepts a log ref", code == 0, out + err)
    code, out, err = auth_run(["intake", "--summary", "bad ref", "--kind", "idea",
                               "--verdict", "reject", "--assessment", "no",
                               "--evidence", "x", "--evidence-ref", "call:R-nope",
                               "--alternative", "y"])
    check("governance: an unknown call evidence ref is refused", code == 4, out + err)

    code, out, err = auth_run(["mode", "off", "--by", "user", "--reason", "test",
                               "--safe-stop", "pause"])
    check("governance: mode off needs an approval artifact", code == 2, out + err)
    code, out, err = auth_run(["mode", "off", "--by", "user", "--reason", "test",
                               "--safe-stop", "pause", "--approval-ref", approval])
    check("governance: the user can suspend control with an approval", code == 0, out + err)
    code, out, err = auth_run(["guard", "--op", "release", "--subject", "1.2.3", "--json"])
    check("governance: suspension never waives an L1 release", code == 4, out + err)
    auth_run(["mode", "on", "--by", "user", "--reason", "resume"])
    auth_run(["mode", "pause", "--by", "user", "--reason", "pause"])
    code, out, err = auth_run(["guard", "--op", "produce", "--change", "implementation",
                               "--subject", "paused", "--path",
                               os.path.join(gov, "scripts", "y.py"),
                               "--model", "codex:auto", "--json"])
    check("governance: pause stops new writable calls", code == 4, out + err)
    auth_run(["mode", "resume", "--by", "user", "--reason", "resume"])

    code, out, err = auth_run(["decide", "--kind", "release", "--subject", "9.9.9",
                               "--topic", "release 9.9.9", "--proposal", "release",
                               "--decision", "accept", "--by", "user",
                               "--reason", "approved", "--approval-ref", approval,
                               "--artifact", "README.md"])
    check("governance: an L1 release decision requires a binding", code == 0, out + err)
    code, out, err = auth_run(["guard", "--op", "release", "--subject", "9.9.9", "--json"])
    check("governance: an accepted release decision allows the release", code == 0, out + err)
    code, out, err = auth_run(["guard", "--op", "promote", "--subject", "9.9.9",
                               "--approval-ref", approval, "--json"])
    check("governance: promote needs the iteration approval", code == 0, out + err)

    code, out, err = auth_run(["checkpoint", "--phase", "review", "--note", "fixture"])
    code2, out2, err2 = auth_run(["resume", "--check"])
    check("governance: checkpoint/resume restores the phase", code == 0 and code2 == 0
          and "verify" in out2, out + err + out2 + err2)

    block = authority_mod.governance_block(gov)
    check("governance: the envelope block carries the mandate",
          isinstance(block, dict) and block.get("goal") == "governance fixture"
          and block.get("hard_constraints") and block.get("accepted_decisions"), str(block))
    code, out, err = auth_run(["report", "--json"])
    report = as_json(out)
    check("governance: report counts decisions", code == 0
          and report.get("accepted", 0) >= 2, out + err)

    subprocess.run([sys.executable, os.path.join(SKILL, "scripts", "session.py"), "pin"],
                   cwd=gov, capture_output=True, text=True, encoding="utf-8",
                   errors="replace", env=env)
    auth_run(["init", "--goal", "changed after pin", "--path", "scripts/",
              "--model", "codex:*", "--gpt-calls", "8", "--force"])
    done = subprocess.run([sys.executable, os.path.join(SKILL, "scripts", "session.py"),
                           "check"], cwd=gov, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env)
    check("governance: session check detects mandate drift after the pin",
          done.returncode == 2, (done.stdout or "") + (done.stderr or ""))

    import shutil  # noqa: PLC0415
    gov2 = os.path.join(work, "governance-delete")
    os.makedirs(gov2)
    subprocess.run([sys.executable, auth, "init", "--goal", "delete fixture",
                    "--path", "."], cwd=gov2, capture_output=True, text=True,
                   encoding="utf-8", errors="replace", env=env)
    shutil.rmtree(os.path.join(gov2, "_work", "governance"))
    done = subprocess.run([sys.executable, auth, "guard", "--op", "review",
                           "--model", "codex:auto", "--json"], cwd=gov2,
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env)
    check("governance: deleting the state while the pin says enabled fails closed",
          done.returncode == 3, (done.stdout or "") + (done.stderr or ""))

    done = subprocess.run([sys.executable, os.path.join(SKILL, "scripts", "session.py"),
                           "status", "--no-quota"], cwd=gov, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env)
    check("governance: session status prints the governance line",
          "governance:" in (done.stdout or ""), done.stdout + done.stderr)
    done = subprocess.run([sys.executable, MODELS, "-C", gov, "add", "deepseek"], cwd=gov,
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env)
    check("governance: model administration is denied without an L1 decision",
          done.returncode == 4, (done.stdout or "") + (done.stderr or ""))

    import run_gpt  # noqa: PLC0415
    problem = run_gpt.authority_guard(gov, "produce", path=os.path.join(gov, "scripts", "z.py"),
                                      change=None, work_package=None)
    check("governance: run_gpt refuses a produce call with no WP or change",
          isinstance(problem, str) and problem.startswith("authority (2)"), str(problem))
    saved = sys.modules.get("authority")
    sys.modules["authority"] = None
    try:
        problem = run_gpt.authority_guard(gov, "produce",
                                          path=os.path.join(gov, "scripts", "z.py"),
                                          change="implementation", subject="x")
    finally:
        if saved is not None:
            sys.modules["authority"] = saved
        else:
            sys.modules.pop("authority", None)
    check("governance: a missing authority module fails closed when governance is enabled",
          isinstance(problem, str) and problem.startswith("authority (3)"), str(problem))


def orchestration_cases(env, work):
    """v3.4.2 orchestration board: T1-T11, invariants I1-I8, delivery-check, canonical review, receipts, delivery gate."""
    import hmac  # noqa: PLC0415
    from datetime import datetime, timedelta, timezone  # noqa: PLC0415

    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import authority as auth_module  # noqa: PLC0415

    orch = os.path.join(HERE, "orchestration.py")
    project = os.path.join(work, "orch-project")
    os.makedirs(project, exist_ok=True)
    receipts = os.path.join(work, "orch-receipts.jsonl")

    def call(*args, receipts_path=True, stdin_data=None):
        argv = [sys.executable, orch, args[0], "--project", project] + list(args[1:])
        if receipts_path:
            task_id = None
            for index, item in enumerate(argv):
                if item == "--task" and index + 1 < len(argv):
                    task_id = argv[index + 1]
            if receipts_path is True:
                # One receipt stream per task, so two boards cannot invalidate each other.
                target = os.path.join(work, "orch-receipts-%s.jsonl" % (task_id or "default"))
            else:
                target = receipts_path
            argv += ["--receipts", target]
        argv.append("--json")
        done = subprocess.run(argv, input=stdin_data, capture_output=True, text=True, env=env,
                              encoding="utf-8", errors="replace", timeout=120)
        payload = {}
        for line in (done.stdout or "").splitlines():
            if line.strip().startswith("{"):
                try:
                    payload = json.loads(line.strip())
                except ValueError:
                    payload = {}
        return done.returncode, payload

    def task(task_id, receipts_path=True):
        _code, payload = call("state", "--task", task_id, receipts_path=receipts_path)
        return payload.get("task") or {}

    def revision(task_id):
        return task(task_id).get("revision")

    def node(task_id, node_id):
        for item in task(task_id).get("nodes") or []:
            if item.get("id") == node_id:
                return item
        return {}

    fixtures = os.path.join(project, "_work", "orch-fixtures")
    os.makedirs(fixtures, exist_ok=True)
    calls_dir = os.path.join(project, "_work", "calls")
    os.makedirs(calls_dir, exist_ok=True)
    evidence_dir = os.path.join(project, "_work", "evidence")
    os.makedirs(evidence_dir, exist_ok=True)
    gates_dir = os.path.join(project, "_work", "gates")
    os.makedirs(gates_dir, exist_ok=True)

    def write_json(name, value):
        path = os.path.join(fixtures, name)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(value, fh)
        return path

    def write_project_json(rel_path, value):
        abs_path = os.path.join(project, rel_path)
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        with open(abs_path, "w", encoding="utf-8") as fh:
            json.dump(value, fh, ensure_ascii=False, indent=2)
        return abs_path

    def sha256_file(path):
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()

    def compact_sha256(value):
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    # Bind supervisor authority once on orch-project for WP1e delivery-check tests.
    sup_session = "dsh-sup-selftest"
    sup_secret = "selftest-supervisor-secret-key"
    env = dict(env)
    env["DSH_SUPERVISOR_PROOF_SECRET"] = sup_secret
    auth_init = subprocess.run(
        [sys.executable, os.path.join(HERE, "authority.py"), "--project", project,
         "init", "--goal", "orch selftest", "--path", "docs/", "--json"],
        capture_output=True, text=True, env=env, encoding="utf-8", errors="replace", timeout=60,
    )
    check("orchestration: supervisor governance init succeeds", auth_init.returncode == 0,
          auth_init.stderr or auth_init.stdout)
    m_path = auth_module._path(project, auth_module.MANDATE)
    c_path = auth_module._path(project, auth_module.CONTROL)
    with open(m_path, encoding="utf-8") as fh:
        mandate = json.load(fh)
    mandate["authority"]["supervisor_key_sha256"] = hashlib.sha256(sup_secret.encode("utf-8")).hexdigest()
    mandate["authority"]["supervisor_session"] = sup_session
    mandate["authority"]["host_pid"] = os.getpid()
    mandate["authority"]["host_executable"] = sys.executable
    mh = auth_module.mandate_hash(mandate)
    mandate["mandate_hash"] = mh
    auth_module.atomic_json(m_path, mandate)
    with open(c_path, encoding="utf-8") as fh:
        control = json.load(fh)
    control["mandate_hash"] = mh
    auth_module.atomic_json(c_path, control)
    auth_module.pin_governance(project, True, mh)

    binding_body = {
        "active": True,
        "issuer": "dsh_host",
        "project_root": project,
        "supervisor_session": sup_session,
    }
    binding_canonical = json.dumps(binding_body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    binding_body["signature"] = hmac.new(
        sup_secret.encode("utf-8"), binding_canonical.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    write_project_json("_work/gates/supervisor_binding.json", binding_body)

    def prepare_production(task_id, node_id, attempt, prod_req, artifact_rel, commit_sha, ev_id,
                           include_git_head=True, board_verified=True, include_verified_attempt=True,
                           include_dispatch_intent=True):
        art_abs = os.path.join(project, artifact_rel)
        os.makedirs(os.path.dirname(art_abs), exist_ok=True)
        with open(art_abs, "w", encoding="utf-8") as fh:
            fh.write(f"artifact {node_id} attempt {attempt}\n")
        art_sha = sha256_file(art_abs)

        log_rel = f"_work/evidence/{ev_id}.log"
        log_abs = os.path.join(project, log_rel)
        with open(log_abs, "w", encoding="utf-8") as fh:
            fh.write(f"passed {node_id} attempt {attempt}\n")
        log_sha = sha256_file(log_abs)

        ev_body = {
            "protocol_version": 2,
            "ok": True,
            "work_package": node_id,
            "commit": commit_sha,
            "artifact": artifact_rel,
            "artifact_sha256": art_sha,
            "log_path": log_rel,
            "log_sha256": log_sha,
            "tests_passed": 1,
            "tests_failed": 0,
        }
        if include_git_head:
            ev_body["git_head"] = commit_sha
        ev_abs = write_project_json(f"_work/evidence/{ev_id}.json", ev_body)
        ev_sha = sha256_file(ev_abs)

        intent_id = f"intent-{prod_req}"
        intent_abs = write_project_json(f"_work/dispatch/{task_id}/{node_id}.intent.json", {
            "intent_id": intent_id,
            "owner": "gemini",
            "task_id": task_id,
            "node_id": node_id,
            "attempt": attempt,
            "verified_attempt": attempt,
            "board_verified": True,
            "request_id": prod_req,
            "phase": "recorded",
        })

        bind_rel = f"_work/calls/{prod_req}.binding.json"
        bind_body = {
            "kind": "produce",
            "request_id": prod_req,
            "task_id": task_id,
            "board_task": task_id,
            "node_id": node_id,
            "board_node": node_id,
            "work_package": node_id,
            "attempt": attempt,
            "verified_attempt": attempt,
            "artifact": artifact_rel,
            "artifact_sha256": art_sha,
            "commit": commit_sha,
            "head_commit": commit_sha,
            "lane": "gemini",
        }
        if board_verified:
            bind_body["board_verified"] = True
        bind_sha = compact_sha256(bind_body)
        bind_abs = write_project_json(bind_rel, {**bind_body, "binding_sha256": bind_sha})
        call_body = {
            "request_id": prod_req,
            "role": "produce",
            "status": "ok",
            "task_owner": "gemini",
            "task_id": task_id,
            "board_task": task_id,
            "node_id": node_id,
            "board_node": node_id,
            "work_package": node_id,
            "attempt": attempt,
            "artifact": artifact_rel,
            "artifact_sha256": art_sha,
            "commit": commit_sha,
            "runner_binding_path": os.path.abspath(bind_abs),
            "runner_binding_sha256": bind_sha,
        }
        if board_verified:
            call_body["board_verified"] = True
        if include_verified_attempt:
            call_body["verified_attempt"] = attempt
        if include_dispatch_intent:
            call_body["dispatch_intent"] = {
                "intent_id": intent_id,
                "task_id": task_id,
                "node_id": node_id,
                "attempt": attempt,
                "verified_attempt": attempt,
                "board_verified": True,
                "intent_path": os.path.abspath(intent_abs),
            }
        write_project_json(f"_work/calls/{prod_req}.json", call_body)
        return art_sha, ev_sha

    def run_delivery_check(task_id, node_id, attempt, artifact_rel, commit_sha, ev_id, ev_sha, dc_req):
        rev = revision(task_id)
        now_dt = datetime.now(timezone.utc)
        proof = {
            "issuer": "dsh_host",
            "op": "delivery-check",
            "supervisor_session": sup_session,
            "project_root": project,
            "task_id": task_id,
            "node_id": node_id,
            "attempt": attempt,
            "expected_revision": rev,
            "request_id": dc_req,
            "nonce": f"nonce-{dc_req}",
            "host_pid": os.getpid(),
            "channel_mode": "direct_stdin",
            "requires_cleanup_confirm": False,
            "issued_at": now_dt.isoformat(),
            "expires_at": (now_dt + timedelta(seconds=30)).isoformat(),
        }
        canonical = json.dumps(proof, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        proof["signature"] = hmac.new(
            sup_secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        checks_json = json.dumps({
            "task_completed": True,
            "artifacts_complete": True,
            "basic_requirements_covered": True,
            "verification_evidence_submitted": True,
        })
        return call(
            "delivery-check",
            "--task", task_id,
            "--node", node_id,
            "--artifact", artifact_rel,
            "--commit", commit_sha,
            "--evidence-id", ev_id,
            "--evidence-sha256", ev_sha,
            "--checks-json", checks_json,
            "--supervisor-session", sup_session,
            "--request-id", dc_req,
            "--supervisor-proof-stdin",
            "--expected-revision", str(rev),
            stdin_data=json.dumps(proof),
        )

    def prepare_review_call(task_id, producer_id, attempt, prod_req, rev_req, artifact_rel,
                            art_sha, ev_id, ev_sha, findings=None):
        art_abs = os.path.join(project, artifact_rel)
        art_mtime = str(int(os.stat(art_abs).st_mtime))
        env_rel = f"_work/calls/{rev_req}.envelope.yaml"
        res_rel = f"_work/calls/{rev_req}.result.json"
        bind_rel = f"_work/calls/{rev_req}.binding.json"

        env_abs = write_project_json(env_rel, {
            "request_id": rev_req,
            "version_hash": art_sha,
            "artifact_mtime": art_mtime,
            "board_task": task_id,
            "board_node": producer_id,
            "attempt": attempt,
            "produce_request_id": prod_req,
            "evidence_id": ev_id,
            "evidence_sha256": ev_sha,
            "units": [{"id": "u1"}],
        })
        res_abs = write_project_json(res_rel, {
            "request_id": rev_req,
            "artifact_hash": art_sha,
            "artifact_mtime": art_mtime,
            "units_seen": ["u1"],
            "units_confirmed": [{"unit": "u1", "observed": "verified"}],
            "findings": findings or [],
            "confidence": "high",
        })
        env_sha = sha256_file(env_abs)
        res_sha = sha256_file(res_abs)
        bind_body = {
            "review_request_id": rev_req,
            "produce_request_id": prod_req,
            "work_package": producer_id,
            "attempt": attempt,
            "schema_valid": True,
            "envelope_sha256": env_sha,
            "result_sha256": res_sha,
            "artifact_sha256": art_sha,
            "evidence_sha256": ev_sha,
            "artifact": artifact_rel,
            "model": "model-b",
            "nonce": f"bind-{rev_req}",
        }
        bind_body["binding_sha256"] = compact_sha256(bind_body)
        write_project_json(bind_rel, bind_body)
        write_project_json(f"_work/calls/{rev_req}.json", {
            "request_id": rev_req,
            "role": "review",
            "status": "ok",
            "task_owner": "gpt",
            "lane": "codex",
            "model": "model-b",
            "schema_valid": True,
            "model_verified": True,
            "produce_request_id": prod_req,
            "work_package": producer_id,
            "attempt": attempt,
            "artifact_sha256": art_sha,
            "result_path": res_rel,
            "result_sha256": res_sha,
            "envelope_path": env_rel,
            "envelope_sha256": env_sha,
            "runner_binding_path": bind_rel,
            "runner_binding_sha256": bind_body["binding_sha256"],
            "binding_nonce": bind_body["nonce"],
        })

    def nodes(work_lane="gemini", review_lane="codex"):
        work_provider = "google" if work_lane == "gemini" else ("openai" if work_lane == "codex" else "deepseek")
        rev_provider = "google" if review_lane == "gemini" else ("openai" if review_lane == "codex" else "deepseek")
        return [
            {"id": "p1", "title": "produce A", "kind": "work", "depends_on": [],
             "assignee": {"lane": work_lane, "provider": work_provider, "model": "model-a"}},
            {"id": "r1", "title": "review A", "kind": "review", "reviews": "p1",
             "depends_on": ["p1"],
             "assignee": {"lane": review_lane, "provider": rev_provider, "model": "model-b"}},
        ]

    # --- init / state -------------------------------------------------------
    code, payload = call("init", "--task", "t-main", "--title", "main",
                         "--expected-revision", "0")
    check("orchestration: init creates revision 1",
          code == 0 and payload.get("task", {}).get("revision") == 1, f"{code} {payload}")
    check("orchestration: a fresh board is planning with no nodes",
          task("t-main").get("status") == "planning" and not task("t-main").get("nodes"))

    # --- plan + invariants --------------------------------------------------
    plan_file = write_json("orch-main.json", nodes())
    code, _payload = call("plan", "--task", "t-main", "--nodes-file", plan_file,
                          "--expected-revision", str(revision("t-main")))
    check("orchestration: a two-node plan is accepted", code == 0, code)

    cyclic = [
        {"id": "a", "title": "a", "kind": "work", "depends_on": ["b"],
         "assignee": {"lane": "gemini", "provider": "google", "model": "m"}},
        {"id": "b", "title": "b", "kind": "work", "depends_on": ["a"],
         "assignee": {"lane": "gemini", "provider": "google", "model": "m"}},
    ]
    call("init", "--task", "t-cycle", "--title", "c", "--expected-revision", "0")
    code, payload = call("plan", "--task", "t-cycle",
                         "--nodes-file", write_json("orch-cycle.json", cyclic),
                         "--expected-revision", "1")
    check("orchestration: I1 rejects a dependency cycle", code == 4, f"{code} {payload}")

    call("init", "--task", "t-family", "--title", "f", "--expected-revision", "0")
    code, payload = call("plan", "--task", "t-family",
                         "--nodes-file", write_json("orch-family.json", nodes(review_lane="gemini")),
                         "--expected-revision", "1")
    check("orchestration: I3 refuses a reviewer in the producer's family", code == 4,
          f"{code} {payload}")

    call("init", "--task", "t-forbid-ds", "--title", "fds", "--expected-revision", "0")
    code, payload = call("plan", "--task", "t-forbid-ds",
                         "--nodes-file", write_json("orch-forbid-ds.json", nodes(work_lane="dsh")),
                         "--expected-revision", "1")
    check("orchestration: v3.4.2 refuses DeepSeek/dsh assignment on a work node", code == 4,
          f"{code} {payload}")

    call("init", "--task", "t-forbid-gpt", "--title", "fgpt", "--expected-revision", "0")
    code, payload = call("plan", "--task", "t-forbid-gpt",
                         "--nodes-file", write_json("orch-forbid-gpt.json", nodes(work_lane="codex")),
                         "--expected-revision", "1")
    check("orchestration: v3.4.2 refuses GPT/codex assignment on a work node", code == 4,
          f"{code} {payload}")

    no_dep = nodes()
    no_dep[1]["depends_on"] = []
    call("init", "--task", "t-nodep", "--title", "n", "--expected-revision", "0")
    code, payload = call("plan", "--task", "t-nodep",
                         "--nodes-file", write_json("orch-nodep.json", no_dep),
                         "--expected-revision", "1")
    check("orchestration: I2 refuses a review that does not depend on its producer", code == 4,
          f"{code} {payload}")

    # --- assignment and pins ------------------------------------------------
    code, _payload = call("pin", "--task", "t-main", "--node", "p1", "--lane", "gemini",
                          "--provider", "google", "--model", "pinned-model",
                          "--by", "user", "--expected-revision", str(revision("t-main")))
    check("orchestration: pin applies a manual model",
          code == 0 and node("t-main", "p1").get("assignee", {}).get("source") == "manual",
          f"{code} {node('t-main', 'p1')}")
    code, payload = call("assign", "--task", "t-main", "--node", "p1", "--lane", "gemini",
                         "--provider", "google", "--model", "auto-model",
                         "--expected-revision", str(revision("t-main")))
    check("orchestration: I4 refuses to overwrite a manual pin with an auto assign", code == 4,
          f"{code} {payload}")
    check("orchestration: the manual model survives the refused assign",
          node("t-main", "p1").get("assignee", {}).get("model") == "pinned-model")

    # --- I5 stale revision --------------------------------------------------
    board_file = os.path.join(project, "_work", "orchestration", "t-main.json")
    with open(board_file, "rb") as fh:
        before = fh.read()
    code, payload = call("start", "--task", "t-main", "--node", "p1",
                         "--expected-revision", "999")
    with open(board_file, "rb") as fh:
        after = fh.read()
    check("orchestration: I5 refuses a stale expected-revision with exit 3", code == 3,
          f"{code} {payload}")
    check("orchestration: I5 writes nothing on a stale revision", before == after)

    # --- T2/T3/I8 -----------------------------------------------------------
    code, _payload = call("start", "--task", "t-main", "--node", "p1",
                          "--expected-revision", str(revision("t-main")))
    check("orchestration: T2 starts a ready node",
          code == 0 and node("t-main", "p1").get("status") == "running", code)
    code, payload = call("result", "--task", "t-main", "--node", "p1", "--summary", "done a",
                         "--child-session", "child-1", "--child-model", "other-model",
                         "--expected-revision", str(revision("t-main")))
    check("orchestration: I8 refuses a result whose child ran a different model", code == 4,
          f"{code} {payload}")
    art_sha_1, ev_sha_1 = prepare_production("t-main", "p1", 1, "R-MAIN-P1-A1", "docs/main-p1.md", "abc1234", "ev-main-1")
    code, _payload = call("result", "--task", "t-main", "--node", "p1", "--summary", "done a",
                          "--artifact", "docs/main-p1.md", "--commit", "abc1234",
                          "--child-session", "R-MAIN-P1-A1", "--child-model", "pinned-model",
                          "--expected-revision", str(revision("t-main")))
    check("orchestration: T3 moves a producer with a verified child into review",
          code == 0 and node("t-main", "p1").get("status") == "review", code)
    check("orchestration: I6 keeps the producer out of done before the verdict",
          node("t-main", "p1").get("status") != "done")

    # --- delivery-check gate + T7/T8 review start ---------------------------
    code, payload = call("start", "--task", "t-main", "--node", "r1",
                         "--expected-revision", str(revision("t-main")))
    check("orchestration: WP1e blocks GPT review start before delivery-check passes", code == 4,
          f"{code} {payload}")
    code, payload = run_delivery_check(
        "t-main", "p1", 1, "docs/main-p1.md", "abc1234", "ev-main-1", ev_sha_1, "R-DC-MAIN-1"
    )
    check("orchestration: delivery-check passes with valid provenance and evidence",
          code == 0 and (node("t-main", "p1").get("delivery_check") or {}).get("verdict") == "pass",
          f"{code} {payload}")

    # --- WP1e provenance negative checks ------------------------------------
    call("init", "--task", "t-dc-neg", "--title", "dcneg", "--expected-revision", "0")
    call("plan", "--task", "t-dc-neg", "--nodes-file", write_json("orch-dc-neg.json", nodes()),
         "--expected-revision", "1")
    call("start", "--task", "t-dc-neg", "--node", "p1",
         "--expected-revision", str(revision("t-dc-neg")))
    _neg_art_sha, neg_ev_sha = prepare_production(
        "t-dc-neg", "p1", 1, "R-DCNEG-P1-A1", "docs/dcneg-p1.md", "abc1234", "ev-dcneg-1",
        include_git_head=False,
    )
    call("result", "--task", "t-dc-neg", "--node", "p1", "--summary", "x",
         "--artifact", "docs/dcneg-p1.md", "--commit", "abc1234",
         "--child-session", "R-DCNEG-P1-A1", "--child-model", "model-a",
         "--expected-revision", str(revision("t-dc-neg")))
    code, payload = run_delivery_check(
        "t-dc-neg", "p1", 1, "docs/dcneg-p1.md", "abc1234", "ev-dcneg-1", neg_ev_sha, "R-DC-NEG-1"
    )
    check("orchestration: WP1e rejects test evidence with only commit and no git_head", code == 4,
          f"{code} {payload}")
    _neg_art_sha, neg_ev_sha = prepare_production(
        "t-dc-neg", "p1", 1, "R-DCNEG-P1-A1", "docs/dcneg-p1.md", "abc1234", "ev-dcneg-1",
        board_verified=False,
    )
    code, payload = run_delivery_check(
        "t-dc-neg", "p1", 1, "docs/dcneg-p1.md", "abc1234", "ev-dcneg-1", neg_ev_sha, "R-DC-NEG-2"
    )
    check("orchestration: WP1e rejects production call/binding missing board_verified=true", code == 4,
          f"{code} {payload}")
    _neg_art_sha, neg_ev_sha = prepare_production(
        "t-dc-neg", "p1", 1, "R-DCNEG-P1-A1", "docs/dcneg-p1.md", "abc1234", "ev-dcneg-1",
        include_dispatch_intent=False,
    )
    code, payload = run_delivery_check(
        "t-dc-neg", "p1", 1, "docs/dcneg-p1.md", "abc1234", "ev-dcneg-1", neg_ev_sha, "R-DC-NEG-3"
    )
    check("orchestration: WP1e rejects production call missing recorded dispatch_intent", code == 4,
          f"{code} {payload}")
    _neg_art_sha, neg_ev_sha = prepare_production(
        "t-dc-neg", "p1", 1, "R-DCNEG-P1-A1", "docs/dcneg-p1.md", "abc1234", "ev-dcneg-1",
    )
    code, payload = run_delivery_check(
        "t-dc-neg", "p1", 1, "docs/dcneg-p1.md", "abc1234", "ev-dcneg-1", neg_ev_sha, "R-DC-NEG-4"
    )
    check("orchestration: WP1e accepts canonical production provenance fixture", code == 0,
          f"{code} {payload}")
    check("orchestration: T7 marks the review ready while the producer is in review",
          node("t-main", "r1").get("ready") is True)
    code, _payload = call("start", "--task", "t-main", "--node", "r1",
                          "--expected-revision", str(revision("t-main")))
    check("orchestration: T8 records the reviewed attempt",
          code == 0 and (node("t-main", "r1").get("review") or {}).get("attempt") == 1,
          node("t-main", "r1"))

    # --- T10 rework loop ----------------------------------------------------
    prepare_review_call(
        "t-main", "p1", 1, "R-MAIN-P1-A1", "R-MAIN-R1-A1", "docs/main-p1.md", art_sha_1,
        "ev-main-1", ev_sha_1, findings=[{
            "id": "F-1", "location": "p1:1", "target": "p1", "severity": "medium",
            "severity_basis": "test", "issue": "needs fix", "evidence": "ev", "fix": "fix",
            "origin": "independent",
        }],
    )
    code, _payload = call("review", "--task", "t-main", "--node", "r1", "--verdict", "fail",
                          "--request-id", "R-MAIN-R1-A1", "--by", "gpt",
                          "--expected-revision", str(revision("t-main")))
    check("orchestration: T10 sends a failed producer back to rework",
          code == 0 and node("t-main", "p1").get("status") == "rework", node("t-main", "p1"))
    check("orchestration: T10 resets the review node to pending",
          node("t-main", "r1").get("status") == "pending")
    code, _payload = call("start", "--task", "t-main", "--node", "p1",
                          "--expected-revision", str(revision("t-main")))
    check("orchestration: T5 restarts a rework node at attempt 2",
          code == 0 and node("t-main", "p1").get("attempt") == 2,
          f"{code} {node('t-main', 'p1')}")
    art_sha_2, ev_sha_2 = prepare_production("t-main", "p1", 2, "R-MAIN-P1-A2", "docs/main-p1.md", "abc1234", "ev-main-2")
    code, _payload = call("result", "--task", "t-main", "--node", "p1", "--summary", "done a v2",
                          "--artifact", "docs/main-p1.md", "--commit", "abc1234",
                          "--child-session", "R-MAIN-P1-A2", "--child-model", "pinned-model",
                          "--expected-revision", str(revision("t-main")))
    check("orchestration: the second attempt returns to review",
          code == 0 and node("t-main", "p1").get("status") == "review", code)
    code, payload = run_delivery_check(
        "t-main", "p1", 2, "docs/main-p1.md", "abc1234", "ev-main-2", ev_sha_2, "R-DC-MAIN-2"
    )
    check("orchestration: delivery-check passes on attempt 2", code == 0, f"{code} {payload}")
    code, _payload = call("start", "--task", "t-main", "--node", "r1",
                          "--expected-revision", str(revision("t-main")))
    check("orchestration: the re-review binds the new attempt",
          code == 0 and (node("t-main", "r1").get("review") or {}).get("attempt") == 2,
          node("t-main", "r1"))
    prepare_review_call(
        "t-main", "p1", 2, "R-MAIN-P1-A2", "R-MAIN-R1-A2", "docs/main-p1.md", art_sha_2,
        "ev-main-2", ev_sha_2, findings=[],
    )
    code, _payload = call("review", "--task", "t-main", "--node", "r1", "--verdict", "pass",
                          "--request-id", "R-MAIN-R1-A2", "--by", "gpt",
                          "--expected-revision", str(revision("t-main")))
    check("orchestration: T9 completes both the review and the producer",
          code == 0 and node("t-main", "r1").get("status") == "done"
          and node("t-main", "p1").get("status") == "done",
          f"{node('t-main', 'r1')} {node('t-main', 'p1')}")

    # --- T11 delivery + receipts -------------------------------------------
    state = task("t-main")
    check("orchestration: delivery is allowed once every node is done",
          state.get("can_deliver") is True, state.get("can_deliver"))

    # A copy of a complete board, tampered out of band, must break its chain.
    with open(board_file, "r", encoding="utf-8") as fh:
        copied = json.load(fh)
    copied["task_id"] = "t-tamper"
    for n in copied.get("nodes") or []:
        if isinstance(n.get("delivery_check"), dict):
            n["delivery_check"]["task_id"] = "t-tamper"
        for h in n.get("delivery_check_history") or []:
            if isinstance(h, dict):
                h["task_id"] = "t-tamper"
    tamper_board = os.path.join(project, "_work", "orchestration", "t-tamper.json")
    with open(tamper_board, "w", encoding="utf-8") as fh:
        json.dump(copied, fh)
    tampered = os.path.join(work, "orch-tamper.jsonl")
    shutil.copyfile(os.path.join(work, "orch-receipts-t-main.jsonl"), tampered)
    with open(tamper_board, "a", encoding="utf-8") as fh:
        fh.write("\n")
    code, payload = call("deliver", "--task", "t-tamper", "--commit", "abc1234",
                         "--expected-revision", str(copied["revision"]),
                         receipts_path=tampered)
    check("orchestration: an out-of-band board edit breaks the receipt chain", code == 4,
          f"{code} {payload}")
    code, _payload = call("deliver", "--task", "t-main", "--commit", "abc1234",
                          "--expected-revision", str(revision("t-main")))
    check("orchestration: T11 delivers with a verified chain",
          code == 0 and task("t-main").get("status") == "delivered", code)

    # --- delivery gates -----------------------------------------------------
    call("init", "--task", "t-gate", "--title", "gate", "--expected-revision", "0")
    call("plan", "--task", "t-gate", "--nodes-file", write_json("orch-gate.json", nodes()),
         "--expected-revision", "1")
    code, payload = call("deliver", "--task", "t-gate", "--commit", "abc1234",
                         "--expected-revision", str(revision("t-gate")))
    check("orchestration: I7 blocks delivery while a node is still pending", code in (3, 4),
          f"{code} {payload}")

    zero_review = [{"id": "solo", "title": "solo", "kind": "work", "depends_on": [],
                    "assignee": {"lane": "gemini", "provider": "google", "model": "m"}}]
    call("init", "--task", "t-zero", "--title", "zero", "--expected-revision", "0")
    code, payload = call("plan", "--task", "t-zero",
                         "--nodes-file", write_json("orch-zero.json", zero_review),
                         "--expected-revision", "1")
    check("orchestration: I6/I7 refuse a plan without an independent review node", code == 4,
          f"{code} {payload}")
    check("orchestration: the refused plan leaves the board empty",
          not task("t-zero").get("nodes"))

    call("init", "--task", "t-block", "--title", "block", "--expected-revision", "0")
    call("plan", "--task", "t-block", "--nodes-file", write_json("orch-block.json", nodes()),
         "--expected-revision", "1")
    call("start", "--task", "t-block", "--node", "p1",
         "--expected-revision", str(revision("t-block")))
    blk_art_sha, blk_ev_sha = prepare_production("t-block", "p1", 1, "R-BLK-P1-A1", "docs/blk-p1.md", "abc1234", "ev-blk-1")
    call("result", "--task", "t-block", "--node", "p1", "--summary", "x",
         "--artifact", "docs/blk-p1.md", "--commit", "abc1234",
         "--child-session", "R-BLK-P1-A1", "--child-model", "model-a",
         "--expected-revision", str(revision("t-block")))
    run_delivery_check("t-block", "p1", 1, "docs/blk-p1.md", "abc1234", "ev-blk-1", blk_ev_sha, "R-DC-BLK-1")
    call("start", "--task", "t-block", "--node", "r1",
         "--expected-revision", str(revision("t-block")))
    prepare_review_call(
        "t-block", "p1", 1, "R-BLK-P1-A1", "R-BLK-R1-A1", "docs/blk-p1.md", blk_art_sha,
        "ev-blk-1", blk_ev_sha, findings=[{
            "id": "F-9", "location": "p1:1", "target": "p1", "severity": "medium",
            "severity_basis": "test", "issue": "open issue", "evidence": "ev", "fix": "fix",
            "origin": "independent",
        }],
    )
    code, _payload = call("review", "--task", "t-block", "--node", "r1", "--verdict", "fail",
                          "--request-id", "R-BLK-R1-A1",
                          "--expected-revision", str(revision("t-block")))
    code, payload = call("deliver", "--task", "t-block", "--commit", "abc1234",
                         "--expected-revision", str(revision("t-block")))
    check("orchestration: I7 blocks delivery while a node is in rework", code == 4,
          f"{code} {payload}")

    call("init", "--task", "t-find", "--title", "find", "--expected-revision", "0")
    call("plan", "--task", "t-find", "--nodes-file", write_json("orch-find.json", nodes()),
         "--expected-revision", "1")
    call("start", "--task", "t-find", "--node", "p1",
         "--expected-revision", str(revision("t-find")))
    fnd_art_sha, fnd_ev_sha = prepare_production("t-find", "p1", 1, "R-FND-P1-A1", "docs/fnd-p1.md", "abc1234", "ev-fnd-1")
    call("result", "--task", "t-find", "--node", "p1", "--summary", "x",
         "--artifact", "docs/fnd-p1.md", "--commit", "abc1234",
         "--child-session", "R-FND-P1-A1", "--child-model", "model-a",
         "--expected-revision", str(revision("t-find")))
    run_delivery_check("t-find", "p1", 1, "docs/fnd-p1.md", "abc1234", "ev-fnd-1", fnd_ev_sha, "R-DC-FND-1")
    call("start", "--task", "t-find", "--node", "r1",
         "--expected-revision", str(revision("t-find")))
    prepare_review_call(
        "t-find", "p1", 1, "R-FND-P1-A1", "R-FND-R1-A1", "docs/fnd-p1.md", fnd_art_sha,
        "ev-fnd-1", fnd_ev_sha, findings=[{
            "id": "F-10", "location": "p1:2", "target": "p1", "severity": "medium",
            "severity_basis": "test", "issue": "open medium", "evidence": "ev", "fix": "fix",
            "origin": "independent",
        }],
    )
    code, payload = call("review", "--task", "t-find", "--node", "r1", "--verdict", "pass",
                         "--request-id", "R-FND-R1-A1",
                         "--expected-revision", str(revision("t-find")))
    check("orchestration: WP1e refuses --verdict pass when a medium finding is open", code == 4,
          f"{code} {payload}")
    call("review", "--task", "t-find", "--node", "r1", "--request-id", "R-FND-R1-A1",
         "--expected-revision", str(revision("t-find")))
    code, payload = call("deliver", "--task", "t-find", "--commit", "abc1234",
                         "--expected-revision", str(revision("t-find")))
    check("orchestration: I7 blocks delivery while a medium finding is open", code == 4,
          f"{code} {payload}")

    # --- I8 artifact path ---------------------------------------------------
    artifact_nodes = [
        {"id": "a1", "title": "artifact", "kind": "work", "depends_on": [],
         "assignee": {"lane": "gemini", "provider": "google", "model": "m"}},
        {"id": "a2", "title": "review artifact", "kind": "review", "reviews": "a1",
         "depends_on": ["a1"],
         "assignee": {"lane": "codex", "provider": "openai", "model": "g"}},
    ]
    call("init", "--task", "t-art", "--title", "art", "--expected-revision", "0")
    call("plan", "--task", "t-art", "--nodes-file", write_json("orch-art.json", artifact_nodes),
         "--expected-revision", "1")
    call("start", "--task", "t-art", "--node", "a1",
         "--expected-revision", str(revision("t-art")))
    code, payload = call("result", "--task", "t-art", "--node", "a1", "--summary", "by hand",
                         "--artifact", "docs/x.md", "--commit", "abc1234", "--no-subagent",
                         "--expected-revision", str(revision("t-art")))
    check("orchestration: I8 accepts an artifact result only with --no-subagent",
          code == 0 and (node("t-art", "a1").get("result") or {}).get("verified") == "artifact",
          f"{code} {payload}")

    # --- read-only state ----------------------------------------------------
    code, payload = call("state", "--task", "t-art")
    check("orchestration: state reports progress and a chain verdict",
          code == 0 and "progress" in payload.get("task", {})
          and payload["task"].get("chain") == "ok", payload.get("task", {}).get("chain"))

    # --- T4 fail, assignment lock, T11 source state -------------------------
    call("init", "--task", "t-fail", "--title", "fail", "--expected-revision", "0")
    call("plan", "--task", "t-fail", "--nodes-file", write_json("orch-fail.json", nodes()),
         "--expected-revision", "1")
    call("start", "--task", "t-fail", "--node", "p1",
         "--expected-revision", str(revision("t-fail")))
    code, payload = call("pin", "--task", "t-fail", "--node", "p1", "--lane", "gemini",
                         "--provider", "google", "--model", "late-model", "--by", "user",
                         "--expected-revision", str(revision("t-fail")))
    check("orchestration: assignment is locked once a node is running", code == 4,
          f"{code} {payload}")
    code, _payload = call("fail", "--task", "t-fail", "--node", "p1",
                          "--reason", "provider outage",
                          "--expected-revision", str(revision("t-fail")))
    check("orchestration: T4 fails a running node and the task",
          code == 0 and node("t-fail", "p1").get("status") == "failed"
          and task("t-fail").get("status") == "failed",
          f"{code} {node('t-fail', 'p1')} {task('t-fail').get('status')}")

    call("init", "--task", "t-plan", "--title", "plan", "--expected-revision", "0")
    call("plan", "--task", "t-plan", "--nodes-file", write_json("orch-plan.json", nodes()),
         "--expected-revision", "1")
    code, payload = call("deliver", "--task", "t-plan", "--commit", "abc1234",
                         "--expected-revision", str(revision("t-plan")))
    check("orchestration: T11 refuses to deliver a board that is still planning", code == 3,
          f"{code} {payload}")

    # --- receipts are mandatory for every mutation --------------------------
    call("init", "--task", "t-nr", "--title", "nr", "--expected-revision", "0")
    call("plan", "--task", "t-nr", "--nodes-file", write_json("orch-nr.json", nodes()),
         "--expected-revision", "1")
    raw = subprocess.run(
        [sys.executable, orch, "pin", "--task", "t-nr", "--project", project,
         "--expected-revision", "2", "--node", "p1", "--lane", "gemini", "--provider", "google",
         "--model", "x", "--by", "user", "--json"],
        capture_output=True, text=True, env=env, encoding="utf-8", errors="replace")
    check("orchestration: a mutation without --receipts is refused", raw.returncode in (2, 4),
          raw.returncode)

    # --- a review node cannot take T4 --------------------------------------
    call("init", "--task", "t-revfail", "--title", "rf", "--expected-revision", "0")
    call("plan", "--task", "t-revfail", "--nodes-file", write_json("orch-rf.json", nodes()),
         "--expected-revision", "1")
    call("start", "--task", "t-revfail", "--node", "p1",
         "--expected-revision", str(revision("t-revfail")))
    _rf_art_sha, rf_ev_sha = prepare_production("t-revfail", "p1", 1, "R-RF-P1-A1", "docs/rf-p1.md", "abc1234", "ev-rf-1")
    call("result", "--task", "t-revfail", "--node", "p1", "--summary", "x",
         "--artifact", "docs/rf-p1.md", "--commit", "abc1234",
         "--child-session", "R-RF-P1-A1", "--child-model", "model-a",
         "--expected-revision", str(revision("t-revfail")))
    run_delivery_check("t-revfail", "p1", 1, "docs/rf-p1.md", "abc1234", "ev-rf-1", rf_ev_sha, "R-DC-RF-1")
    call("start", "--task", "t-revfail", "--node", "r1",
         "--expected-revision", str(revision("t-revfail")))
    code, payload = call("fail", "--task", "t-revfail", "--node", "r1", "--reason", "nope",
                         "--expected-revision", str(revision("t-revfail")))
    check("orchestration: T4 is refused for a review node", code == 3, f"{code} {payload}")

    # --- per-task receipt streams stay independent --------------------------
    call("init", "--task", "t-two", "--title", "two", "--expected-revision", "0")
    call("plan", "--task", "t-two", "--nodes-file", write_json("orch-two.json", nodes()),
         "--expected-revision", "1")
    call("pin", "--task", "t-two", "--node", "p1", "--lane", "gemini", "--provider", "google",
         "--model", "other", "--by", "user", "--expected-revision", str(revision("t-two")))
    check("orchestration: mutating one board does not stale another board's chain",
          task("t-main").get("chain") == "ok" and task("t-two").get("chain") == "ok",
          f"{task('t-main').get('chain')} {task('t-two').get('chain')}")

    # --- concurrent writers: one CAS winner --------------------------------
    call("init", "--task", "t-race", "--title", "race", "--expected-revision", "0")
    call("plan", "--task", "t-race", "--nodes-file", write_json("orch-race.json", nodes()),
         "--expected-revision", "1")
    race_revision = revision("t-race")
    race_receipts = os.path.join(work, "orch-receipts-t-race.jsonl")
    base = [sys.executable, orch]
    first = subprocess.Popen(
        base + ["pin", "--task", "t-race", "--project", project, "--expected-revision",
                str(race_revision), "--receipts", race_receipts, "--json",
                "--node", "p1", "--lane", "gemini", "--provider", "google", "--model", "race-a",
                "--by", "user"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, text=True,
        encoding="utf-8", errors="replace")
    second = subprocess.Popen(
        base + ["assign", "--task", "t-race", "--project", project, "--expected-revision",
                str(race_revision), "--receipts", race_receipts, "--json",
                "--node", "p1", "--lane", "gemini", "--provider", "google", "--model", "race-b"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, text=True,
        encoding="utf-8", errors="replace")
    first_code = first.wait(timeout=60)
    second_code = second.wait(timeout=60)
    outcomes = sorted([first_code, second_code])
    check("orchestration: two writers at the same revision get one winner and one exit 3",
          outcomes == [0, 3], outcomes)

    # --- the lock is ownership-safe, not age-based -------------------------
    import orchestration as board_module  # noqa: PLC0415

    holder = board_module._BoardLock(project, "t-lock", timeout=2.0)
    holder.__enter__()
    try:
        blocked = board_module._BoardLock(project, "t-lock", timeout=0.3)
        second_entered = True
        try:
            blocked.__enter__()
        except board_module.BoardError as exc:
            second_entered = False
            second_code = exc.code
        finally:
            blocked.__exit__(None, None, None)
        check("orchestration: a live lock blocks a second writer instead of being reclaimed",
              second_entered is False and second_code == 3, second_entered)
    finally:
        holder.__exit__(None, None, None)
    again = board_module._BoardLock(project, "t-lock", timeout=0.5)
    again.__enter__()
    again.__exit__(None, None, None)
    check("orchestration: the lock is reusable after the owner releases it", True)


if __name__ == "__main__":
    sys.exit(main())

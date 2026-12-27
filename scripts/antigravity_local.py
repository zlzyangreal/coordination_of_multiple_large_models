#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Local Antigravity (Gemini) adapter discovery, RPC and transcript helpers.

No third-party dependencies. Runtime paths are resolved from the running instance; no
versioned ``bin/<hash>`` or drive letter is hardcoded. All network calls target a
literal loopback address, never follow redirects, and never print the CSRF token.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import http.client
import json
import os
import re
import socket
import subprocess
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

MODEL_IDS = (
    "gemini-4-hydrogen-low",
    "gemini-4-hydrogen-medium",
    "gemini-4-carbon-medium",
    "gemini-4-carbon-high",
)
EFFORT_TO_MODEL = {
    "low": "gemini-4-hydrogen-low",
    "medium": "gemini-4-hydrogen-medium",
    "high": "gemini-4-carbon-high",
}
MODEL_TO_EFFORT = {
    "gemini-4-hydrogen-low": "low",
    "gemini-4-hydrogen-medium": "medium",
    "gemini-4-carbon-medium": "medium",
    "gemini-4-carbon-high": "high",
}
DEFAULT_MODEL = "gemini-4-hydrogen-medium"
TAG = "dsh-multimodel-coordination"
_STARTUP_CACHE = {}


class AntigravityError(RuntimeError):
    """Typed failure; ``code`` is a stable machine-readable category."""

    def __init__(self, code, message):
        self.code = str(code)
        self.message = redact(str(message))
        super().__init__(f"{self.code}: {self.message}")


def redact(text):
    value = str(text or "")
    value = re.sub(r"(?i)(x-antigravity-csrf-token|csrf[_-]?token|authorization)\s*[:=]\s*\S+", r"\1=<redacted>", value)
    value = re.sub(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b", "<id>", value)
    for name in ("ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_LS_ADDRESS"):
        token = os.environ.get(name)
        if token:
            value = value.replace(token, "<redacted>")
    return value[:800]


def iso_now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sha256_text(text):
    import hashlib
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def sha256_file(path):
    import hashlib
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def app_data_root():
    override = os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or os.environ.get("COORD_ANTIGRAVITY_HOME")
    if override:
        return Path(override).expanduser().resolve()
    return (Path.home() / ".gemini" / "antigravity").resolve()


def config_root():
    override = os.environ.get("COORD_ANTIGRAVITY_CONFIG")
    return Path(override).expanduser().resolve() if override else (Path.home() / ".gemini" / "config").resolve()


def _is_reparse(path):
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return False
    return bool(getattr(st, "st_file_attributes", 0) & 0x400) or os.path.islink(path)


def _reject_reparse_chain(path, stop=None):
    target = Path(path).expanduser().resolve()
    cur = target
    stop = Path(stop).expanduser().resolve() if stop else None
    while True:
        if _is_reparse(cur):
            raise AntigravityError("instance_invalid", f"reparse/junction path refused: {cur}")
        if stop is not None and cur == stop:
            break
        if cur.parent == cur:
            break
        cur = cur.parent
    return target


def _process_info_windows(pid):
    """Return (canonical image path, creation unix seconds) for a live PID."""
    if os.name != "nt":
        raise AntigravityError("instance_invalid", "Antigravity local adapter currently supports Windows only")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    handle = kernel.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        raise AntigravityError("not_running", f"hub PID {pid} is not alive")
    try:
        size = wt.DWORD(32768)
        buf = ctypes.create_unicode_buffer(32768)
        if not kernel.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            raise AntigravityError("instance_invalid", "cannot read language server process image")
        created = wt.FILETIME()
        exit_t = wt.FILETIME()
        kernel_t = wt.FILETIME()
        user_t = wt.FILETIME()
        if not kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exit_t),
                                      ctypes.byref(kernel_t), ctypes.byref(user_t)):
            raise AntigravityError("instance_invalid", "cannot read language server process creation time")
        ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
        created_unix = ticks / 10_000_000 - 11644473600
        return os.path.realpath(buf.value), created_unix
    finally:
        kernel.CloseHandle(handle)


def _tcp_ports_for_pid(pid):
    """Read-only TCP listener ownership from netstat (works without psutil)."""
    ports = set()
    try:
        done = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=10)
    except Exception:  # noqa: BLE001
        return ports
    for line in (done.stdout or "").splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].upper() != "TCP":
            continue
        if parts[3].upper() != "LISTENING" or parts[4] != str(pid):
            continue
        local = parts[1]
        host, _, port = local.rpartition(":")
        if host in ("127.0.0.1", "0.0.0.0", "[::1]", "[::]"):
            if port.isdigit():
                ports.add(int(port))
    return ports


def _install_version(ls_path):
    """Product version of Antigravity.exe beside resources/ (not the LS build stamp)."""
    try:
        install = Path(ls_path).resolve().parent.parent.parent
        exe = install / "Antigravity.exe"
        if not exe.is_file():
            return None
        version_dll = ctypes.WinDLL("version", use_last_error=True)
        size = version_dll.GetFileVersionInfoSizeW(str(exe), None)
        if not size:
            return None
        buf = ctypes.create_unicode_buffer(size)
        if not version_dll.GetFileVersionInfoW(str(exe), 0, size, buf):
            return None
        value = ctypes.c_void_p()
        length = wt.UINT()
        if not version_dll.VerQueryValueW(buf, "\\StringFileInfo\\040904B0\\ProductVersion",
                                           ctypes.byref(value), ctypes.byref(length)):
            return None
        if not value.value:
            return None
        text = ctypes.wstring_at(value.value, length.value).split("\x00", 1)[0].strip()
        return ".".join(text.split(".")[:3]) if text.count(".") >= 2 else text or None
    except Exception:  # noqa: BLE001
        return None


def discover_runtime(app_root=None):
    """Validate the newest live hub and return a runtime dict.

    The hub filename PID, payload PID, process image, install version, hub freshness
    and loopback LISTEN-port ownership must all describe the same process.
    """
    root = Path(app_root).expanduser().resolve() if app_root else app_data_root()
    daemon = root / "daemon"
    candidates = sorted(daemon.glob("hub_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not candidates:
        raise AntigravityError("not_running", f"no Antigravity hub file under {daemon}; start the Antigravity desktop app")
    errors = []
    for hub_path in candidates:
        try:
            name_port = int(hub_path.stem.split("_", 1)[1])
            hub_real = _reject_reparse_chain(hub_path, root)
            payload = json.loads(hub_path.read_text(encoding="utf-8"))
            name_pid = int(payload.get("pid") or -1)
            if int(payload.get("httpPort") or -1) != name_port:
                raise AntigravityError("instance_invalid", "hub filename port != payload httpPort")
            port = int(payload.get("httpPort") or 0)
            token = str(payload.get("csrfToken") or "")
            version = str(payload.get("lsVersion") or "")
            if not port or not token or not version:
                raise AntigravityError("instance_invalid", "hub is missing httpPort/csrfToken/lsVersion")
            image, created = _process_info_windows(name_pid)
            if not image.lower().endswith(os.path.join("resources", "bin", "language_server.exe").lower()):
                raise AntigravityError("instance_invalid", "hub PID is not Antigravity language_server.exe")
            install_version = _install_version(image)
            if install_version and install_version != version:
                raise AntigravityError("instance_invalid", f"language server version {version} != install {install_version}")
            hub_mtime = hub_path.stat().st_mtime
            if hub_mtime + 2 < created:
                raise AntigravityError("instance_invalid", "stale hub: hub mtime predates process creation (PID reuse?)")
            if port not in _tcp_ports_for_pid(name_pid):
                raise AntigravityError("instance_invalid", "hub port is not a loopback LISTEN socket owned by hub PID")
            return {
                "app_root": str(root),
                "hub_path": str(hub_real),
                "pid": name_pid,
                "port": port,
                "csrf_token": token,
                "version": version,
                "language_server": image,
                "process_created": created,
                "hub_mtime": hub_mtime,
                "transcript_root": str(root / "brain"),
            }
        except (OSError, ValueError, AntigravityError) as exc:
            errors.append(f"{hub_path.name}: {exc}")
            continue
    raise AntigravityError("not_running", "no valid live Antigravity hub (" + "; ".join(errors[:3]) + ")")


class AntigravityClient:
    """Minimal Connect HTTP+JSON client with no redirects and loopback-only transport."""

    def __init__(self, runtime):
        self.runtime = runtime
        host = "127.0.0.1"
        if runtime.get("port", 0) <= 0:
            raise AntigravityError("instance_invalid", "invalid hub port")
        self.host = host
        self.port = int(runtime["port"])

    def _scrub(self, text):
        value = redact(text)
        token = str(self.runtime.get("csrf_token") or "")
        if token:
            value = value.replace(token, "<redacted>")
        return value

    def _request(self, service, method, payload, timeout=20):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": self.runtime["csrf_token"],
            "Accept": "application/json",
        }
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            conn.request("POST", f"/{service}/{method}", body=body, headers=headers)
            response = conn.getresponse()
            raw = response.read(4 * 1024 * 1024)
        except (OSError, socket.timeout) as exc:
            raise AntigravityError("transport", f"{type(exc).__name__}: {exc}") from exc
        finally:
            conn.close()
        text = raw.decode("utf-8", errors="replace")
        if response.status in (301, 302, 303, 307, 308):
            raise AntigravityError("protocol_mismatch", "redirect refused")
        if response.status in (401, 403):
            raise AntigravityError("location_or_permission", self._scrub(text) or f"HTTP {response.status}")
        if response.status == 404:
            raise AntigravityError("protocol_mismatch", f"endpoint {method} not supported (404)")
        if response.status >= 400:
            upper = text.upper()
            if "LOCATION" in upper or "PERMISSION" in upper or "ELIGIBLE" in upper:
                raise AntigravityError("location_or_permission", self._scrub(text))
            raise AntigravityError("transport", f"HTTP {response.status}: {self._scrub(text)}")
        try:
            return json.loads(text) if text.strip() else {}
        except ValueError as exc:
            raise AntigravityError("protocol_mismatch", f"non-JSON response from {method}") from exc

    def handshake(self):
        data = self._request("product.v1.ConversationService", "ListConversations",
                             {"pageSize": 1, "includeArchived": False})
        return data if isinstance(data, dict) else {}

    def create_conversation(self, prompt, title, model, project_id=None, tags=None):
        payload = {"title": title, "model": model, "prompt": [{"text": prompt}],
                   "tags": list(tags or [TAG])}
        if project_id:
            payload["projectId"] = project_id
        data = self._request("product.v1.ConversationService", "CreateConversation", payload, timeout=60)
        conv = data.get("conversation") if isinstance(data, dict) else None
        cid = (conv or {}).get("id") if isinstance(conv, dict) else None
        if not cid:
            raise AntigravityError("protocol_mismatch", "CreateConversation returned no conversation.id")
        return cid, conv

    def get_conversation(self, conversation_id):
        data = self._request("product.v1.ConversationService", "GetConversation",
                             {"conversationId": conversation_id})
        return data.get("conversation") if isinstance(data, dict) and "conversation" in data else data

    def cancel(self, conversation_id):
        try:
            self._request("product.v1.ConversationService", "CancelCascadeSteps",
                          {"conversationId": conversation_id}, timeout=8)
            return True
        except AntigravityError:
            return False


def resolve_model(model=None, effort=None):
    """Resolve the Gemini model id and effort consistently before any host call."""
    raw_model = str(model or "auto").strip()
    raw_effort = str(effort).strip().lower() if effort else None
    if raw_model in ("auto", "gemini:auto", ""):
        resolved_effort = raw_effort or "medium"
        if resolved_effort not in EFFORT_TO_MODEL:
            raise AntigravityError("effort_model_mismatch", f"unsupported effort {effort!r} for gemini:auto")
        return EFFORT_TO_MODEL[resolved_effort], resolved_effort, "effort"
    slug = raw_model.split(":", 1)[1] if raw_model.startswith("gemini:") else raw_model
    if slug not in MODEL_TO_EFFORT:
        raise AntigravityError("effort_model_mismatch", f"unknown Gemini model {raw_model!r}")
    model_effort = MODEL_TO_EFFORT[slug]
    if raw_effort and raw_effort != model_effort:
        raise AntigravityError("effort_model_mismatch",
                               f"model {slug} requires effort {model_effort}, got {raw_effort}")
    return slug, model_effort, "model"


def find_project_id(cwd):
    """Reuse an existing local project whose workspace folder matches cwd."""
    target = os.path.normcase(os.path.realpath(cwd))
    projects = config_root() / "projects"
    if not projects.is_dir():
        return None
    for path in sorted(projects.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        resources = ((data.get("projectResources") or {}).get("resources") or [])
        for item in resources:
            folder = (item.get("gitFolder") or {}).get("folderUri") or ""
            if folder.startswith("file:///"):
                raw = urllib.parse.unquote(folder[len("file:///"):])
                candidate = "/" + raw if not re.match(r"^[A-Za-z]:/", raw) else raw
                if os.path.normcase(os.path.realpath(candidate)) == target:
                    return data.get("id") or path.stem
    return None


def inject_trailer(prompt, kind, request_id, nonce, work_package=None, produce_request_id=None):
    if kind == "review":
        line = (f"MMC-REVIEW-BINDING request_id={request_id} produce_request_id={produce_request_id} "
                f"work_package={work_package} nonce={nonce}")
    else:
        line = f"MMC-{kind.upper()}-BINDING request_id={request_id} work_package={work_package} nonce={nonce}"
    return (prompt.rstrip() + "\n\n<!-- " + line + " -->\n"), line


def parse_transcript_full(path, nonce=None, max_bytes=64 * 1024 * 1024):
    """Return (final_text, steps, meta) from a complete transcript_full.jsonl.

    Rejects missing/oversized files, incomplete trailing lines, malformed complete
    lines, duplicate/regressing step_index, or a transcript not containing the nonce.
    """
    path = Path(path)
    if not path.is_file():
        raise AntigravityError("protocol_mismatch", "transcript_full.jsonl is missing")
    if path.stat().st_size > max_bytes:
        raise AntigravityError("protocol_mismatch", "transcript_full.jsonl exceeds 64 MiB")
    raw = path.read_bytes()
    if not raw:
        raise AntigravityError("incomplete", "transcript_full.jsonl is empty")
    if not raw.endswith(b"\n"):
        raise AntigravityError("incomplete", "transcript_full.jsonl has an unterminated trailing line")
    steps = []
    last_index = -1
    for line_no, line in enumerate(raw.splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise AntigravityError("protocol_mismatch", f"malformed JSONL line {line_no}") from exc
        idx = obj.get("step_index")
        if not isinstance(idx, int) or idx <= last_index:
            raise AntigravityError("protocol_mismatch", f"duplicate or regressing step_index at line {line_no}")
        last_index = idx
        steps.append(obj)
    if nonce:
        matched_user = [s for s in steps if s.get("type") == "USER_INPUT" and nonce in str(s.get("content") or "")]
        if not matched_user:
            raise AntigravityError("protocol_mismatch", "transcript has no USER_INPUT for this call nonce")
        first_idx = matched_user[0].get("step_index")
        steps = [s for s in steps if int(s.get("step_index", -1)) >= int(first_idx)]
    final = None
    last = steps[-1] if steps else None
    for step in reversed(steps):
        if step.get("type") == "PLANNER_RESPONSE" and step.get("source") == "MODEL" and step.get("status") == "DONE":
            if not step.get("tool_calls") and str(step.get("content") or "").strip():
                final = str(step.get("content"))
                break
    if last is None or last.get("type") != "PLANNER_RESPONSE" or last.get("status") != "DONE" \
            or last.get("tool_calls") or str(last.get("content") or "").strip() == "":
        raise AntigravityError("incomplete", "turn did not end in a final non-empty PLANNER_RESPONSE")
    if final is None:
        raise AntigravityError("incomplete", "no final PLANNER_RESPONSE content")
    if "<truncated" in final:
        raise AntigravityError("protocol_mismatch", "transcript response carries a truncation marker")
    planner_models = [
        s.get("model")
        for s in steps
        if s.get("type") == "PLANNER_RESPONSE"
    ]
    return final.strip(), steps, {
        "mtime": path.stat().st_mtime,
        "size": path.stat().st_size,
        "planner_models": planner_models,
    }


def wait_for_result(runtime, client, conversation_id, nonce, timeout=1200, poll_interval=0.5):
    """Poll GetConversation until IDLE and parse the complete transcript_full.jsonl."""
    transcript = Path(runtime["transcript_root"]) / conversation_id / ".system_generated" / "logs" / "transcript_full.jsonl"
    deadline = time.time() + max(1, float(timeout))
    last_state = None
    while time.time() < deadline:
        conv = client.get_conversation(conversation_id)
        state = ((conv or {}).get("state") or {}).get("runState") or ""
        last_state = state
        if state == "RUN_STATE_IDLE":
            try:
                final, steps, meta = parse_transcript_full(transcript, nonce=nonce)
                return {"status": "ok", "final_message": final, "transcript_path": str(transcript),
                        "events": steps, "meta": meta, "run_state": state,
                        "planner_models": meta.get("planner_models", [])}
            except AntigravityError as exc:
                if exc.code != "incomplete":
                    raise
                # The final line may still be flushing; wait/retry until deadline.
        elif state in ("RUN_STATE_CANCELLING",):
            pass
        time.sleep(poll_interval)
    try:
        client.cancel(conversation_id)
    except Exception:  # noqa: BLE001
        pass
    raise AntigravityError("timeout", f"conversation {conversation_id} did not finish within {timeout}s (last state {last_state})")


def status_summary():
    try:
        rt = discover_runtime()
        client = AntigravityClient(rt)
        client.handshake()
        startup = startup_check(rt)
        return {"ok": True, "version": rt["version"], "language_server": rt["language_server"],
                "port": rt["port"], "pid": rt["pid"], "startup": startup}
    except AntigravityError as exc:
        return {"ok": False, "code": exc.code, "error": exc.message}


def _system_proxy():
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        value = os.environ.get(key)
        if value:
            return value if "://" in value else "http://" + value
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as key:
                enabled = winreg.QueryValueEx(key, "ProxyEnable")[0]
                server = str(winreg.QueryValueEx(key, "ProxyServer")[0] or "")
            if enabled and server:
                server = server.split(";")[0].strip()
                return server if "://" in server else "http://" + server
        except Exception:  # noqa: BLE001
            pass
    return None


def egress_probe(timeout=8):
    """Check the configured proxy's public egress country (ipinfo.io)."""
    proxy = _system_proxy()
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {}),
        urllib.request.HTTPSHandler())
    try:
        req = urllib.request.Request("https://ipinfo.io/json", headers={"User-Agent": "dsh-multimodel-coordination/3.4"})
        with opener.open(req, timeout=timeout) as response:
            data = json.loads(response.read(65536).decode("utf-8", errors="replace"))
        return {"ok": True, "country": str(data.get("country") or "").upper(),
                "ip": data.get("ip"), "city": data.get("city"), "proxy": proxy,
                "org": data.get("org")}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "country": None, "ip": None, "proxy": proxy,
                "error": f"{type(exc).__name__}: {str(exc)[:180]}"}


def _antigravity_log_candidates(runtime):
    root = Path(runtime.get("app_root") or app_data_root())
    candidates = [
        root.parent / "Roaming" / "logs" / "language_server.log",
        Path(os.environ.get("APPDATA", "")) / "Antigravity" / "logs" / "language_server.log",
    ]
    return [p for p in candidates if p.is_file()]


def _recent_location_refusal(runtime):
    created = float(runtime.get("process_created") or 0)
    for path in _antigravity_log_candidates(runtime):
        try:
            if path.stat().st_mtime + 5 < created:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if ("Detected location: CN" in text
                or "User location is not supported for the API use" in text
                or "location is not eligible for this service" in text and "CN" in text):
            return str(path)
    return None


def startup_check(runtime, egress_fn=None, force=False):
    """Every Antigravity/Gemini start: reject CN-classified egress or a CN-refused app log.

    The known failure in session-8c514429 (solved 2026-12-27) was a Clash JP exit IP
    classified as CN by Google while the language_server was already using the proxy.
    Switching to a non-CN node (e.g. US Los Angeles) fixes it. This preflight refuses
    to use an instance with CN egress or a fresh CN refusal log instead of retrying blindly.
    """
    key = (runtime.get("pid"), runtime.get("hub_mtime"), runtime.get("process_created"))
    if not force and key in _STARTUP_CACHE:
        return _STARTUP_CACHE[key]
    refused_log = _recent_location_refusal(runtime)
    if refused_log:
        raise AntigravityError("location_cn",
                               "Antigravity 日志在本次启动中出现 Detected location: CN / User location is not supported；"
                               "请把 Clash 当前节点切到非 CN 出口（已验证可用：美国洛杉矶节点）后重启 Antigravity")
    probe = (egress_fn or egress_probe)()
    if not probe.get("ok"):
        raise AntigravityError("egress_unverified",
                               f"无法验证代理出口地区：{probe.get('error')}；先检查 Clash/系统代理后重启 Antigravity")
    country = str(probe.get("country") or "").upper()
    if country == "CN":
        raise AntigravityError("location_cn",
                               f"当前代理出口被判为 CN（ip={probe.get('ip')}）；切换 Clash 到非 CN 节点"
                               "（已验证可用：美国洛杉矶节点）后重启 Antigravity，勿继续重试")
    result = {"ok": True, "country": country, "ip": probe.get("ip"), "city": probe.get("city"),
              "proxy": probe.get("proxy"), "log_refusal": None}
    _STARTUP_CACHE[key] = result
    return result


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Antigravity/Gemini startup preflight")
    parser.add_argument("--bootstrap", action="store_true", help="validate live hub, handshake and egress/location")
    parser.add_argument("--no-handshake", action="store_true")
    args = parser.parse_args()
    try:
        rt = discover_runtime()
        if not args.no_handshake:
            AntigravityClient(rt).handshake()
        info = startup_check(rt, force=True)
        print(json.dumps({"ok": True, "runtime": {k: rt[k] for k in ("version", "pid", "port", "language_server")},
                          "startup": info}, ensure_ascii=False, indent=2))
    except AntigravityError as exc:
        print(json.dumps({"ok": False, "code": exc.code, "error": exc.message}, ensure_ascii=False))
        raise SystemExit(2)

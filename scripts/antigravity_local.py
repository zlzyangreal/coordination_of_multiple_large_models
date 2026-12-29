#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Local Antigravity (Gemini) adapter discovery, RPC and transcript helpers.

No third-party dependencies. Runtime paths are resolved from the running instance; no
versioned ``bin/<hash>`` or drive letter is hardcoded. All network calls target a
literal loopback address, never follow redirects, and never print the CSRF token.
"""
from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes as wt
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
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
REUSE_SUPPORTED = False
REUSE_LIMITATION = (
    "Antigravity 2.43.1 public ConversationService exposes Create/Get/List/Update/Delete only; "
    "agentapi send-message --as-user is restricted to sidecars."
)
_STARTUP_CACHE = {}
_HELD_LOCKS = threading.local()
_SW_HIDE = 0
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_TH32CS_SNAPPROCESS = 0x00000002
_GW_OWNER = 4
_LOG_SKEW_SEC = 5.0
_LOG_DEFAULT_TTL_SEC = 300.0
_ISO_LOG_TS_RE = re.compile(
    r"^\s*\[?(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})"
    r"[T ](?P<hour>\d{2}):(?P<minute>\d{2}):(?P<second>\d{2})"
    r"(?:[.,](?P<frac>\d+))?(?P<tz>Z|[+-]\d{2}:?\d{2})?\]?(?=\s|$|\]|\|)"
)
_GLOG_LOG_TS_RE = re.compile(
    r"^\s*(?:ERROR:\s*logging before google\.Init:\s*)?"
    r"[IWEF](?P<month>\d{2})(?P<day>\d{2})\s+"
    r"(?P<hour>\d{2}):(?P<minute>\d{2}):(?P<second>\d{2})"
    r"(?:\.(?P<frac>\d+))?(?=\s|$)"
)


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


def _default_app_data_root():
    return (Path.home() / ".gemini" / "antigravity").resolve()


def app_data_root():
    override = os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or os.environ.get("COORD_ANTIGRAVITY_HOME")
    if override:
        return Path(override).expanduser().resolve()
    return _default_app_data_root()


def _is_default_app_root(root):
    return Path(root).expanduser().resolve() == _default_app_data_root()


@contextlib.contextmanager
def launch_lock(app_root=None, timeout=30.0):
    """Cross-process exclusive lock for runtime discovery and cold launch."""
    root = Path(app_root).expanduser().resolve() if app_root else app_data_root()
    lock_path = root / "launch.lock"
    held = getattr(_HELD_LOCKS, "paths", None)
    if held is None:
        held = set()
        _HELD_LOCKS.paths = held
    key = str(lock_path)
    if key in held:
        yield lock_path
        return
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.1, float(timeout))
    fd = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.write(fd, f"{os.getpid()} {iso_now()}\n".encode("utf-8"))
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise AntigravityError("lock_timeout", f"timed out waiting for launch lock {lock_path}")
            time.sleep(0.05)
    held.add(key)
    try:
        yield lock_path
    finally:
        held.discard(key)
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            lock_path.unlink()
        except OSError:
            pass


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
        exit_code = wt.DWORD(0)
        still_active = 259
        if kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)) and exit_code.value != still_active:
            raise AntigravityError("not_running", f"hub PID {pid} has exited (code {exit_code.value})")
        size = wt.DWORD(32768)
        buf = ctypes.create_unicode_buffer(32768)
        if not kernel.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            if kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)) and exit_code.value != still_active:
                raise AntigravityError("not_running", f"hub PID {pid} has exited (code {exit_code.value})")
            raise AntigravityError("instance_invalid", "cannot read language server process image")
        created = wt.FILETIME()
        exit_t = wt.FILETIME()
        kernel_t = wt.FILETIME()
        user_t = wt.FILETIME()
        if not kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exit_t),
                                      ctypes.byref(kernel_t), ctypes.byref(user_t)):
            if kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)) and exit_code.value != still_active:
                raise AntigravityError("not_running", f"hub PID {pid} has exited (code {exit_code.value})")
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


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_void_p),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wt.DWORD),
        ("szExeFile", wt.WCHAR * 260),
    ]


def _list_antigravity_processes():
    """Return list of dicts {pid, name, exe_path} for live Antigravity/LS processes."""
    if os.name != "nt":
        return []
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    snap = kernel.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if snap in (0, -1, ctypes.c_void_p(-1).value):
        return []
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    results = []
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if not kernel.Process32FirstW(snap, ctypes.byref(entry)):
            return results
        while True:
            exe_name = str(entry.szExeFile or "").lower()
            if exe_name in ("antigravity.exe", "language_server.exe"):
                pid = int(entry.th32ProcessID)
                exe_path = ""
                handle = kernel.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
                if handle:
                    try:
                        size = wt.DWORD(32768)
                        buf = ctypes.create_unicode_buffer(32768)
                        if kernel.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                            exe_path = os.path.realpath(buf.value)
                    finally:
                        kernel.CloseHandle(handle)
                results.append({"pid": pid, "name": exe_name, "exe_path": exe_path})
            if not kernel.Process32NextW(snap, ctypes.byref(entry)):
                break
    finally:
        kernel.CloseHandle(snap)
    return results


def _process_command_lines(pids):
    """Best-effort {pid: command_line} map for Windows PIDs without third-party deps."""
    if os.name != "nt" or not pids:
        return {}
    pid_filter = " OR ".join(f"ProcessId={int(p)}" for p in sorted(set(pids)))
    cmd = [
        "powershell", "-NoProfile", "-NonInteractive", "-Command",
        f"Get-CimInstance Win32_Process -Filter \"{pid_filter}\" | "
        "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress",
    ]
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=8, creationflags=_CREATE_NO_WINDOW)
        if done.returncode != 0 or not (done.stdout or "").strip():
            return {}
        raw = json.loads(done.stdout)
        items = raw if isinstance(raw, list) else [raw]
        return {int(item["ProcessId"]): str(item.get("CommandLine") or "") for item in items if isinstance(item, dict)}
    except Exception:  # noqa: BLE001
        return {}


def _process_main_window_handles(pids):
    """Return {pid: hwnd} for PIDs that currently have a visible unowned top-level window."""
    if os.name != "nt" or not pids:
        return {}
    target_pids = {int(p) for p in pids}
    found = {}
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    enum_proc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def _cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        if user32.GetWindow(hwnd, _GW_OWNER):
            return True
        pid = wt.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if int(pid.value) in target_pids and int(pid.value) not in found:
            found[int(pid.value)] = int(hwnd)
        return True

    user32.EnumWindows(enum_proc(_cb), 0)
    return found


def _install_dir_from_exe(exe_path, name):
    p = Path(exe_path).resolve()
    if name == "language_server.exe":
        return p.parent.parent.parent
    return p.parent


def _matching_processes(root, process_lister=None):
    """Partition live Antigravity/LS processes matching ``root`` and detect identity conflicts."""
    procs = (process_lister or _list_antigravity_processes)()
    if not procs:
        return {"antigravity": [], "language_server": [], "conflicts": []}
    default_root = _is_default_app_root(root)
    cmdlines = {} if default_root else _process_command_lines([p["pid"] for p in procs])
    root_norm = os.path.normcase(str(Path(root).expanduser().resolve()))
    matched_ag = []
    matched_ls = []
    conflicts = []
    install_dirs = set()
    for proc in procs:
        pid = int(proc["pid"])
        name = str(proc.get("name") or "").lower()
        exe_path = str(proc.get("exe_path") or "")
        if not default_root:
            cmdline = str(proc.get("command_line") or cmdlines.get(pid) or "")
            if root_norm not in os.path.normcase(cmdline):
                continue
        if not exe_path:
            conflicts.append(f"PID {pid} ({name}) has unreadable executable path")
            continue
        try:
            _reject_reparse_chain(exe_path)
        except AntigravityError as exc:
            conflicts.append(str(exc.message))
            continue
        install_dir = _install_dir_from_exe(exe_path, name)
        if name == "antigravity.exe":
            install_dirs.add(os.path.normcase(str(install_dir)))
            matched_ag.append({**proc, "install_dir": str(install_dir)})
        elif name == "language_server.exe":
            if not exe_path.lower().endswith(os.path.join("resources", "bin", "language_server.exe").lower()):
                conflicts.append(f"PID {pid} language_server.exe has unexpected layout: {exe_path}")
                continue
            install_dirs.add(os.path.normcase(str(install_dir)))
            matched_ls.append({**proc, "install_dir": str(install_dir)})
    if len(install_dirs) > 1:
        conflicts.append(f"conflicting Antigravity installation paths for {root}: {sorted(install_dirs)}")
    return {"antigravity": matched_ag, "language_server": matched_ls, "conflicts": conflicts}


def _discover_runtime_unlocked(root, process_lister=None):
    daemon = root / "daemon"
    candidates = sorted(daemon.glob("hub_*.json"), key=lambda p: p.stat().st_mtime, reverse=True) if daemon.is_dir() else []
    proc_state = _matching_processes(root, process_lister=process_lister)
    if proc_state["conflicts"]:
        raise AntigravityError("instance_invalid", "; ".join(proc_state["conflicts"][:3]))

    has_live_procs = bool(proc_state["antigravity"] or proc_state["language_server"])
    invalid_errors = []
    dead_hub_count = 0
    for hub_path in candidates:
        hub_real = _reject_reparse_chain(hub_path, root)
        try:
            stem_parts = hub_path.stem.split("_", 1)
            if len(stem_parts) != 2 or not stem_parts[1].isdigit():
                if not has_live_procs:
                    dead_hub_count += 1
                    continue
                raise AntigravityError("instance_invalid", f"malformed hub filename {hub_path.name}")
            name_port = int(stem_parts[1])
            try:
                payload = json.loads(hub_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                if not has_live_procs:
                    dead_hub_count += 1
                    continue
                raise AntigravityError("instance_invalid", f"unreadable/invalid hub JSON: {exc}") from exc
            if not isinstance(payload, dict):
                if not has_live_procs:
                    dead_hub_count += 1
                    continue
                raise AntigravityError("instance_invalid", "hub JSON payload is not an object")
            try:
                name_pid = int(payload.get("pid") or -1)
                http_port = int(payload.get("httpPort") or -1)
            except (TypeError, ValueError) as exc:
                if not has_live_procs:
                    dead_hub_count += 1
                    continue
                raise AntigravityError("instance_invalid", f"invalid pid/httpPort in hub: {exc}") from exc
            if name_pid <= 0:
                if not has_live_procs:
                    dead_hub_count += 1
                    continue
                raise AntigravityError("instance_invalid", "hub is missing valid pid/httpPort/csrfToken/lsVersion")
            try:
                image, created = _process_info_windows(name_pid)
            except AntigravityError as exc:
                if exc.code == "not_running":
                    dead_hub_count += 1
                    continue
                if (
                    exc.code == "instance_invalid"
                    and not has_live_procs
                    and "cannot read language server process" in exc.message
                ):
                    dead_hub_count += 1
                    continue
                raise
            hub_mtime = hub_path.stat().st_mtime
            if hub_mtime + 2 < created:
                # Hub predates current process creation time: stale artifact from a dead PID later reused.
                dead_hub_count += 1
                continue
            if http_port != name_port:
                raise AntigravityError("instance_invalid", "hub filename port != payload httpPort")
            port = http_port
            token = str(payload.get("csrfToken") or "")
            version = str(payload.get("lsVersion") or "")
            if port <= 0 or not token or not version:
                raise AntigravityError("instance_invalid", "hub is missing valid pid/httpPort/csrfToken/lsVersion")
            if not image.lower().endswith(os.path.join("resources", "bin", "language_server.exe").lower()):
                raise AntigravityError("instance_invalid", "hub PID is not Antigravity language_server.exe")
            install_version = _install_version(image)
            if install_version and install_version != version:
                raise AntigravityError("instance_invalid", f"language server version {version} != install {install_version}")
            if port not in _tcp_ports_for_pid(name_pid):
                raise AntigravityError("instance_invalid", "hub port is not a loopback LISTEN socket owned by hub PID")
            ls_install = os.path.normcase(str(_install_dir_from_exe(image, "language_server.exe")))
            for ag_proc in proc_state["antigravity"]:
                if os.path.normcase(ag_proc["install_dir"]) != ls_install:
                    raise AntigravityError("instance_invalid", "hub language_server install does not match running Antigravity.exe")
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
        except AntigravityError as exc:
            invalid_errors.append(f"{hub_path.name}: {exc.message}")
            continue
        except OSError as exc:
            invalid_errors.append(f"{hub_path.name}: {exc}")
            continue

    if invalid_errors:
        raise AntigravityError("instance_invalid", "invalid Antigravity hub (" + "; ".join(invalid_errors[:3]) + ")")
    if proc_state["antigravity"]:
        raise AntigravityError(
            "starting",
            f"Antigravity.exe is running for {root} but no valid hub_*.json is ready yet",
        )
    if proc_state["language_server"]:
        raise AntigravityError(
            "instance_invalid",
            "orphaned language_server.exe is running without a valid hub_*.json or Antigravity.exe",
        )
    if dead_hub_count:
        raise AntigravityError(
            "not_running",
            f"no live Antigravity hub under {daemon} ({dead_hub_count} stale hub file(s) from exited processes)",
        )
    raise AntigravityError("not_running", f"no Antigravity hub file under {daemon}; start the Antigravity desktop app")


def discover_runtime(app_root=None, process_lister=None):
    """Validate the newest live hub inside ``launch.lock`` and return a runtime dict.

    Distinguishes ``not_running``, ``starting``, and ``instance_invalid`` without
    collapsing parse/process/version/port/freshness anomalies into ``not_running``.
    """
    root = Path(app_root).expanduser().resolve() if app_root else app_data_root()
    with launch_lock(root):
        return _discover_runtime_unlocked(root, process_lister=process_lister)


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


def _is_antigravity_exe(path):
    try:
        p = Path(path)
        return p.is_file() and p.name.lower() == "antigravity.exe"
    except OSError:
        return False


def find_antigravity_executable(runtime=None, process_lister=None):
    """Locate Antigravity.exe dynamically without hardcoded versioned paths or drive letters."""
    override = os.environ.get("ANTIGRAVITY_EXE")
    if override and _is_antigravity_exe(override):
        return str(Path(override).expanduser().resolve())
    if runtime and runtime.get("language_server"):
        candidate = Path(runtime["language_server"]).resolve().parent.parent.parent / "Antigravity.exe"
        if _is_antigravity_exe(candidate):
            return str(candidate)
    for proc in (process_lister or _list_antigravity_processes)():
        exe_path = proc.get("exe_path") or ""
        if not exe_path:
            continue
        install_dir = _install_dir_from_exe(exe_path, str(proc.get("name") or "").lower())
        candidate = install_dir / "Antigravity.exe"
        if _is_antigravity_exe(candidate):
            return str(candidate)
    which = shutil.which("Antigravity.exe") or shutil.which("antigravity")
    if which and _is_antigravity_exe(which):
        return str(Path(which).resolve())
    if os.name == "nt":
        try:
            import winreg
            for reg_root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                for sub in (
                    r"Software\Microsoft\Windows\CurrentVersion\Uninstall",
                    r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
                ):
                    try:
                        with winreg.OpenKey(reg_root, sub) as key:
                            for idx in range(winreg.QueryInfoKey(key)[0]):
                                sub_name = winreg.EnumKey(key, idx)
                                try:
                                    with winreg.OpenKey(key, sub_name) as sub_key:
                                        disp = str(winreg.QueryValueEx(sub_key, "DisplayName")[0])
                                        if "antigravity" not in disp.lower():
                                            continue
                                        loc = str(winreg.QueryValueEx(sub_key, "InstallLocation")[0] or "")
                                        cand = Path(loc) / "Antigravity.exe"
                                        if _is_antigravity_exe(cand):
                                            return str(cand.resolve())
                                except OSError:
                                    continue
                    except OSError:
                        continue
        except Exception:  # noqa: BLE001
            pass
    env_candidates = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Antigravity" / "Antigravity.exe",
        Path(os.environ.get("ProgramFiles", "")) / "Antigravity" / "Antigravity.exe",
        Path(os.environ.get("ProgramFiles(x86)", "")) / "Antigravity" / "Antigravity.exe",
        Path(os.environ.get("USERPROFILE", "")) / "Antigravity" / "Antigravity.exe",
        Path(__file__).resolve().parent.parent.parent / "apps" / "Antigravity" / "Antigravity.exe",
    ]
    for cand in env_candidates:
        if _is_antigravity_exe(cand):
            return str(cand.resolve())
    return None


def _clean_launch_env(base_env=None):
    """Strip Electron override variables that break GUI/sandboxed startup."""
    env = dict(base_env if base_env is not None else os.environ)
    for key in list(env.keys()):
        if key.upper() in ("ELECTRON_RUN_AS_NODE", "ELECTRON_OZONE_PLATFORM_HINT"):
            env.pop(key, None)
    return env


def _parse_log_tz(tz_str):
    if not tz_str:
        return None
    if tz_str == "Z":
        return timezone.utc
    sign = 1 if tz_str[0] == "+" else -1
    digits = tz_str[1:].replace(":", "")
    return timezone(timedelta(hours=sign * int(digits[:2]), minutes=sign * int(digits[2:4])))


def _parse_log_line_timestamp(line, ref_dt):
    """Parse Electron/ISO or glog line timestamp into a Unix epoch float, or None."""
    m = _ISO_LOG_TS_RE.match(line)
    if m:
        frac = m.group("frac") or ""
        microsecond = int((frac + "000000")[:6])
        try:
            dt = datetime(
                int(m.group("year")),
                int(m.group("month")),
                int(m.group("day")),
                int(m.group("hour")),
                int(m.group("minute")),
                int(m.group("second")),
                microsecond,
                tzinfo=_parse_log_tz(m.group("tz")),
            )
            return dt.timestamp()
        except ValueError:
            return None
    m = _GLOG_LOG_TS_RE.match(line)
    if m:
        month = int(m.group("month"))
        day = int(m.group("day"))
        hour = int(m.group("hour"))
        minute = int(m.group("minute"))
        second = int(m.group("second"))
        frac = m.group("frac") or ""
        microsecond = int((frac + "000000")[:6])
        ref_ts = ref_dt.timestamp()
        for year in (ref_dt.year, ref_dt.year - 1):
            try:
                dt = datetime(year, month, day, hour, minute, second, microsecond)
            except ValueError:
                continue
            ts = dt.timestamp()
            if year == ref_dt.year and ts > ref_ts + 86400:
                continue
            return ts
    return None


def _extract_fresh_log_text(path, since=0.0, skew_sec=_LOG_SKEW_SEC, default_ttl_sec=_LOG_DEFAULT_TTL_SEC):
    """Return only log lines at or after the boundary (with bounded skew/TTL)."""
    try:
        mtime = float(path.stat().st_mtime)
        boundary = float(since or 0.0)
        effective_boundary = boundary if boundary > 0 else max(0.0, time.time() - default_ttl_sec)
        if mtime + skew_sec < effective_boundary:
            return ""
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    ref_dt = datetime.fromtimestamp(max(mtime, time.time()))
    current_ts = None
    fresh_lines = []
    for line in text.splitlines():
        parsed_ts = _parse_log_line_timestamp(line, ref_dt)
        if parsed_ts is not None:
            current_ts = parsed_ts
        record_ts = current_ts if current_ts is not None else mtime
        if record_ts + skew_sec >= effective_boundary:
            fresh_lines.append(line)
    return "\n".join(fresh_lines)


def _recent_auth_failure(runtime_or_root, since=0.0):
    """Detect fresh OAuth/authentication failure markers in Antigravity logs."""
    if isinstance(runtime_or_root, dict):
        created = max(float(runtime_or_root.get("process_created") or 0.0), float(since or 0.0))
        candidates = _antigravity_log_candidates(runtime_or_root)
    else:
        created = float(since or 0.0)
        candidates = _antigravity_log_candidates({"app_root": str(runtime_or_root)})
    auth_markers = (
        "auth_required",
        "authentication required",
        "oauth",
        "sign in required",
        "login required",
        "invalid_grant",
        "unauthenticated",
        "credentials expired",
        "token expired",
    )
    for path in candidates:
        fresh_text = _extract_fresh_log_text(path, since=created).lower()
        if fresh_text and any(marker in fresh_text for marker in auth_markers):
            return str(path)
    return None


def _verify_live_runtime(rt, egress_fn=None, force_startup=False):
    client = AntigravityClient(rt)
    try:
        client.handshake()
    except AntigravityError as exc:
        if exc.code == "location_or_permission" and _recent_auth_failure(rt):
            raise AntigravityError("auth_required", f"Antigravity authentication required: {exc.message}") from exc
        raise
    startup = startup_check(rt, egress_fn=egress_fn, force=force_startup)
    return client, startup


def ensure_background_runtime(
    app_root=None,
    timeout=30.0,
    poll_interval=0.5,
    no_auto_launch=False,
    egress_fn=None,
    process_lister=None,
    popen_fn=None,
    window_handles_fn=None,
):
    """Return a healthy Antigravity runtime, launching once in hidden mode only if genuinely not_running."""
    if os.name != "nt":
        raise AntigravityError("instance_invalid", "Antigravity background launch currently supports Windows only")
    root = Path(app_root).expanduser().resolve() if app_root else app_data_root()
    timeout_sec = max(0.5, float(timeout))
    poll_sec = max(0.05, float(poll_interval))
    list_procs = process_lister or _list_antigravity_processes
    get_windows = window_handles_fn or _process_main_window_handles
    spawn = popen_fn or subprocess.Popen

    with launch_lock(root, timeout=max(30.0, timeout_sec + 5.0)):
        try:
            rt = _discover_runtime_unlocked(root, process_lister=list_procs)
            _verify_live_runtime(rt, egress_fn=egress_fn)
            return rt
        except AntigravityError as exc:
            if exc.code in ("instance_invalid", "location_cn", "egress_unverified", "auth_required", "location_or_permission"):
                raise
            if exc.code not in ("not_running", "starting"):
                raise
            if no_auto_launch:
                raise
            initial_state = exc.code

        launched_proc = None
        launch_started_at = time.time()
        if initial_state == "not_running":
            exe_path = find_antigravity_executable(process_lister=list_procs)
            if not exe_path:
                raise AntigravityError("background_launch_failed", "cannot locate Antigravity.exe for background launch")
            _reject_reparse_chain(exe_path)
            probe = (egress_fn or egress_probe)()
            if not probe.get("ok"):
                raise AntigravityError(
                    "egress_unverified",
                    f"无法验证代理出口地区：{probe.get('error')}；先检查 Clash/系统代理后再启动 Antigravity",
                )
            if str(probe.get("country") or "").upper() == "CN":
                raise AntigravityError(
                    "location_cn",
                    f"当前代理出口被判为 CN（ip={probe.get('ip')}）；切换 Clash 到非 CN 节点后再启动 Antigravity",
                )
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = _SW_HIDE
            launched_proc = spawn(
                [exe_path],
                env=_clean_launch_env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                startupinfo=startupinfo,
                creationflags=_CREATE_NO_WINDOW,
            )

        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            matching = _matching_processes(root, process_lister=list_procs)
            if matching["conflicts"]:
                raise AntigravityError("instance_invalid", "; ".join(matching["conflicts"][:3]))
            ag_pids = [int(p["pid"]) for p in matching["antigravity"]]
            if launched_proc is not None and getattr(launched_proc, "pid", None):
                ag_pids.append(int(launched_proc.pid))
            windows = get_windows(ag_pids) if ag_pids else {}
            if windows:
                raise AntigravityError(
                    "interactive_window_detected",
                    f"Antigravity opened a visible interactive window (handles={list(windows.values())}); "
                    "refusing interactive fallback",
                )
            auth_log = _recent_auth_failure(root, since=launch_started_at)
            if auth_log:
                raise AntigravityError("auth_required", f"Antigravity login/OAuth required (see {auth_log})")
            if _recent_location_refusal({"app_root": str(root), "process_created": launch_started_at}):
                raise AntigravityError("location_cn", "Antigravity log reported CN location refusal during startup")
            try:
                rt = _discover_runtime_unlocked(root, process_lister=list_procs)
                _verify_live_runtime(rt, egress_fn=egress_fn, force_startup=True)
                return rt
            except AntigravityError as exc:
                if exc.code in ("instance_invalid", "location_cn", "egress_unverified", "auth_required"):
                    raise
                if exc.code == "not_running" and launched_proc is not None and launched_proc.poll() is not None:
                    raise AntigravityError(
                        "background_launch_failed",
                        f"Antigravity.exe exited prematurely with code {launched_proc.returncode}",
                    ) from exc
            time.sleep(poll_sec)

        if _recent_auth_failure(root, since=launch_started_at):
            raise AntigravityError("auth_required", "Antigravity login/OAuth required during background startup")
        raise AntigravityError(
            "background_launch_failed",
            f"timed out after {timeout_sec:.1f}s waiting for Antigravity background runtime",
        )


def inspect_conversation(runtime, client, conversation_id, nonce=None):
    """Query GetConversation runState and inspect transcript_full.jsonl without creating a session."""
    conv = client.get_conversation(conversation_id)
    run_state = ((conv or {}).get("state") or {}).get("runState") or ""
    transcript = (
        Path(runtime["transcript_root"])
        / conversation_id
        / ".system_generated"
        / "logs"
        / "transcript_full.jsonl"
    )
    info = {
        "ok": True,
        "conversation_id": conversation_id,
        "run_state": run_state,
        "reuse_supported": REUSE_SUPPORTED,
        "reuse_limitation": REUSE_LIMITATION,
        "transcript_path": str(transcript),
        "transcript_exists": transcript.is_file(),
        "transcript_ready": False,
        "final_message": None,
        "planner_models": [],
    }
    if run_state == "RUN_STATE_IDLE" and transcript.is_file():
        try:
            final, _steps, meta = parse_transcript_full(transcript, nonce=nonce)
            info["transcript_ready"] = True
            info["final_message"] = final
            info["planner_models"] = meta.get("planner_models", [])
            info["meta"] = meta
        except AntigravityError as exc:
            info["transcript_error"] = f"{exc.code}: {exc.message}"
    return info


def find_conversation_by_nonce(runtime, nonce, client=None, page_size=50):
    """Locate a conversation ID by binding nonce across local transcripts and ListConversations."""
    needle = str(nonce or "").strip()
    if not needle:
        raise AntigravityError("protocol_mismatch", "nonce is required for conversation lookup")
    transcript_root = Path(runtime["transcript_root"])
    if transcript_root.is_dir():
        candidates = sorted(
            transcript_root.glob("*/.system_generated/logs/transcript_full.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for path in candidates:
            cid = path.parent.parent.parent.name
            try:
                raw = path.read_bytes()
            except OSError:
                continue
            if needle.encode("utf-8") not in raw:
                continue
            for line in raw.splitlines():
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    continue
                if obj.get("type") == "USER_INPUT" and needle in str(obj.get("content") or ""):
                    out = {
                        "found": True,
                        "conversation_id": cid,
                        "source": "transcript_full",
                        "transcript_path": str(path),
                        "reuse_supported": REUSE_SUPPORTED,
                        "reuse_limitation": REUSE_LIMITATION,
                    }
                    if client is not None:
                        try:
                            conv = client.get_conversation(cid)
                            out["run_state"] = ((conv or {}).get("state") or {}).get("runState") or ""
                        except AntigravityError as exc:
                            out["run_state_error"] = f"{exc.code}: {exc.message}"
                    return out
    if client is not None:
        listed = client._request(
            "product.v1.ConversationService",
            "ListConversations",
            {"pageSize": int(page_size), "includeArchived": True},
        )
        for conv in (listed or {}).get("conversations") or []:
            if not isinstance(conv, dict):
                continue
            cid = conv.get("id")
            title = str(conv.get("title") or "")
            if cid and needle in title:
                return {
                    "found": True,
                    "conversation_id": cid,
                    "source": "list_conversations",
                    "run_state": ((conv.get("state") or {}).get("runState")) or "",
                    "reuse_supported": REUSE_SUPPORTED,
                    "reuse_limitation": REUSE_LIMITATION,
                }
    return {
        "found": False,
        "conversation_id": None,
        "nonce": needle,
        "reuse_supported": REUSE_SUPPORTED,
        "reuse_limitation": REUSE_LIMITATION,
    }


def status_summary(conversation_id=None, nonce=None):
    try:
        rt = discover_runtime()
        client = AntigravityClient(rt)
        client.handshake()
        startup = startup_check(rt)
        out = {
            "ok": True,
            "version": rt["version"],
            "language_server": rt["language_server"],
            "port": rt["port"],
            "pid": rt["pid"],
            "startup": startup,
            "reuse_supported": REUSE_SUPPORTED,
            "reuse_limitation": REUSE_LIMITATION,
        }
        if conversation_id:
            out["conversation"] = inspect_conversation(rt, client, conversation_id, nonce=nonce)
        elif nonce:
            lookup = find_conversation_by_nonce(rt, nonce, client=client)
            out["lookup"] = lookup
            if lookup.get("found") and lookup.get("conversation_id"):
                out["conversation"] = inspect_conversation(rt, client, lookup["conversation_id"], nonce=nonce)
        return out
    except AntigravityError as exc:
        return {
            "ok": False,
            "code": exc.code,
            "error": exc.message,
            "reuse_supported": REUSE_SUPPORTED,
            "reuse_limitation": REUSE_LIMITATION,
        }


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
        root / "logs" / "language_server.log",
        Path(os.environ.get("APPDATA", "")) / "Antigravity" / "logs" / "language_server.log",
        Path(os.environ.get("APPDATA", "")) / "Antigravity" / "logs" / "main.log",
    ]
    seen = set()
    unique = []
    for path in candidates:
        key = os.path.normcase(str(path))
        if key in seen:
            continue
        seen.add(key)
        if path.is_file():
            unique.append(path)
    return unique


def _recent_location_refusal(runtime, since=0.0):
    if isinstance(runtime, dict):
        created = max(float(runtime.get("process_created") or 0.0), float(since or 0.0))
        candidates = _antigravity_log_candidates(runtime)
    else:
        created = float(since or 0.0)
        candidates = _antigravity_log_candidates({"app_root": str(runtime)})
    for path in candidates:
        fresh_text = _extract_fresh_log_text(path, since=created)
        if not fresh_text:
            continue
        if ("Detected location: CN" in fresh_text
                or "User location is not supported for the API use" in fresh_text
                or "location is not eligible for this service" in fresh_text and "CN" in fresh_text):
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
    parser = argparse.ArgumentParser(description="Antigravity/Gemini startup preflight and status")
    parser.add_argument("--bootstrap", action="store_true", help="validate live hub, handshake and egress/location")
    parser.add_argument("--status", action="store_true", help="inspect runtime and optional conversation/nonce status")
    parser.add_argument("--ensure-background", action="store_true", help="ensure a hidden-window background runtime")
    parser.add_argument("--conversation-id", default=None, help="conversation ID to inspect with --status")
    parser.add_argument("--nonce", default=None, help="binding nonce to look up or validate")
    parser.add_argument("--timeout", type=float, default=30.0, help="background startup timeout in seconds")
    parser.add_argument("--no-handshake", action="store_true")
    args = parser.parse_args()
    try:
        if args.status:
            summary = status_summary(conversation_id=args.conversation_id, nonce=args.nonce)
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            if not summary.get("ok"):
                raise SystemExit(2)
        else:
            rt = (
                ensure_background_runtime(timeout=args.timeout)
                if args.ensure_background
                else discover_runtime()
            )
            if not args.no_handshake:
                AntigravityClient(rt).handshake()
            info = startup_check(rt, force=True)
            print(json.dumps({
                "ok": True,
                "runtime": {k: rt[k] for k in ("version", "pid", "port", "language_server")},
                "startup": info,
                "reuse_supported": REUSE_SUPPORTED,
                "reuse_limitation": REUSE_LIMITATION,
            }, ensure_ascii=False, indent=2))
    except AntigravityError as exc:
        print(json.dumps({
            "ok": False,
            "code": exc.code,
            "error": exc.message,
            "reuse_supported": REUSE_SUPPORTED,
        }, ensure_ascii=False))
        raise SystemExit(2)

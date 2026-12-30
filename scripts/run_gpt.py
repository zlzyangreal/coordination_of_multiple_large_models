#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""The single entry point for GPT (Codex) calls. Use this instead of ad-hoc `codex exec`.

Why a runner:
    * **persistence** - production calls must write a rollout (no `--ephemeral`), or the
      call is invisible to the quota reader, the Codex UI and every postmortem;
    * **observability** - one JSON record per call: thread_id, rollout path, model, effort,
      sandbox, duration, usage, quota before/after;
    * **cleanup** - on timeout the turn is closed as `interrupted` instead of staying
      `inProgress` forever;
    * **runtime paths** - codex is resolved from the newest `bin/*/codex.exe`, never a
      hardcoded hash.

Usage:
    python scripts/run_gpt.py --prompt-file prompt.txt --cd work --request-id R01
    python scripts/run_gpt.py --prompt "reply ok" --probe          # connectivity only
    python scripts/run_gpt.py --prompt-file brief.md --sandbox read-only \
        --schema assets/result.schema.json --output _work/payload.json \
        --result-path _work/result.json --envelope _work/env.yaml  # review call

Exit codes: 0 ok, 1 model/tool failure, 2 bad invocation, 3 schema-invalid, 124 timeout.

Record: `_work/calls/<request_id>.json` (+ `.events.jsonl`). Payload stays in `output`
(`-o`), the result is copied to `result_path`, and both stay distinct from the artifact.
One quota-ledger row is appended per call; `--no-ledger` skips it.
"""
import argparse
import contextlib
import glob
import hashlib
import json
import os
import random
import re
import shutil
import string
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import quota as quota_mod
except Exception:  # noqa: BLE001
    quota_mod = None
try:
    import reap_turns
except Exception:  # noqa: BLE001
    reap_turns = None
try:
    import gate_common as common
except Exception:  # noqa: BLE001
    common = None
try:
    import plan_gate
except Exception:  # noqa: BLE001
    plan_gate = None
try:
    import review_budget
except Exception:  # noqa: BLE001
    review_budget = None
try:
    import facts_pack
except Exception:  # noqa: BLE001
    facts_pack = None
try:
    import model_config as model_cfg
except Exception:  # noqa: BLE001
    model_cfg = None
try:
    from validate_result import load_envelope
except Exception:  # noqa: BLE001
    load_envelope = None
try:
    import orchestration
except Exception:  # noqa: BLE001
    orchestration = None
import agent_sessions  # noqa: E402

SKILL_VERSION = "2.2.0"
CALL_DIR = os.path.join("_work", "calls")


def resolve_codex():
    base = os.path.join(os.environ.get("LOCALAPPDATA", ""), "OpenAI", "Codex", "bin")
    hits = glob.glob(os.path.join(base, "*", "codex.exe"))
    return max(hits, key=os.path.getmtime) if hits else None


def config_value(key, default=None):
    path = os.path.join(os.path.expanduser("~"), ".codex", "config.toml")
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                m = re.match(r'\s*' + re.escape(key) + r'\s*=\s*"([^"]+)"', line)
                if m:
                    return m.group(1)
    except OSError:
        pass
    return default


def codex_version(path):
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=15)
        return (out.stdout or out.stderr).strip().splitlines()[0]
    except Exception:  # noqa: BLE001
        return None


def quota_snapshot():
    if not quota_mod:
        return {"source": "unavailable"}
    try:
        data = quota_mod.collect("auto")
    except Exception as exc:  # noqa: BLE001
        return {"source": "error", "error": str(exc)[:160]}
    if not data.get("source"):
        return {"source": "unavailable"}
    keys = ("source", "used", "remaining", "hours_left", "weekly_used",
            "weekly_remaining", "reset_local", "plan_type", "stale")
    snap = {k: data.get(k) for k in keys}
    tier, _, _ = quota_mod.classify(data.get("remaining"), data.get("hours_left"),
                                    data.get("weekly_remaining"))
    snap["tier"] = tier[0]
    return snap


def find_rollout(thread_id):
    if not thread_id:
        return None
    pattern = os.path.join(os.path.expanduser("~"), ".codex", "sessions", "**",
                           f"*{thread_id}*.jsonl")
    hits = glob.glob(pattern, recursive=True)
    return hits[0] if hits else None


def verify_rollout_existing_model(rollout_path, expected_model):
    """Verify an existing rollout file has at least one turn_context and all match expected_model."""
    if not rollout_path or not os.path.isfile(rollout_path):
        return False, "rollout file missing"
    try:
        with open(rollout_path, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        return False, f"cannot read rollout: {exc}"
    if not raw or not raw.endswith(b"\n"):
        return False, "existing rollout empty or unterminated"
    models = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return False, "malformed JSONL in existing rollout"
        if obj.get("type") == "turn_context":
            payload = obj.get("payload")
            if not isinstance(payload, dict):
                return False, "turn_context missing payload"
            m = payload.get("model")
            if not isinstance(m, str) or not m.strip():
                return False, "turn_context.payload.model missing or empty"
            models.append(m.strip())
    if not models:
        return False, "no turn_context.model found in existing rollout"
    unique = set(models)
    if len(unique) != 1 or models[0] != expected_model:
        return False, f"existing rollout models {sorted(unique)} != {expected_model!r}"
    return True, "ok"


def verify_rollout_turn_model(rollout_path, offset, expected_model, expected_thread_id=None):
    """Verify ONLY newly appended complete lines from offset for turn_context.payload.model.

    Requires offset == 0 or offset > 0 on a strict line boundary (preceding byte == b'\\n'),
    and requires EXACTLY ONE turn_context record in the newly appended region (no dedup by
    model value). Never falls back to session_meta, token_usage_record, obj.get('model'),
    or prior turns.
    Returns (verified: bool, actual_model: str | None, error_detail: str | None).
    """
    if not rollout_path or not os.path.isfile(rollout_path):
        return False, None, "rollout file missing after call"
    try:
        offset_int = int(offset)
    except (TypeError, ValueError):
        return False, None, f"invalid rollout offset: {offset!r}"
    if offset_int < 0:
        return False, None, f"invalid negative rollout offset: {offset_int}"
    try:
        with open(rollout_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            file_size = fh.tell()
            if offset_int > file_size:
                return False, None, (
                    f"rollout offset {offset_int} exceeds file size {file_size}"
                )
            if offset_int > 0:
                fh.seek(offset_int - 1)
                if fh.read(1) != b"\n":
                    return False, None, (
                        f"rollout offset {offset_int} is not at a line boundary"
                    )
            fh.seek(offset_int)
            raw = fh.read()
    except OSError as exc:
        return False, None, f"cannot read rollout from offset {offset_int}: {exc}"
    if not raw:
        return False, None, "no new rollout bytes written in current turn"
    if not raw.endswith(b"\n"):
        return False, None, "rollout has unterminated trailing line in current turn"
    models = []
    for line_no, line in enumerate(raw.splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            return False, None, f"malformed JSONL in current turn line {line_no}: {exc}"
        if not isinstance(obj, dict):
            return False, None, f"non-object JSONL entry in current turn line {line_no}"
        if expected_thread_id and offset_int == 0 and obj.get("type") == "session_meta":
            meta_id = (obj.get("payload") or {}).get("id")
            if meta_id and str(meta_id) != str(expected_thread_id):
                return False, None, (
                    f"rollout session_meta.id {meta_id!r} != thread_id {expected_thread_id!r}"
                )
        if obj.get("type") == "turn_context":
            payload = obj.get("payload")
            if not isinstance(payload, dict):
                return False, None, "turn_context missing payload in current turn"
            m = payload.get("model")
            if not isinstance(m, str) or not m.strip():
                return False, None, "turn_context.payload.model missing or empty in current turn"
            models.append(m.strip())
    if not models:
        return False, None, "no turn_context.payload.model recorded in current turn"
    if len(models) != 1:
        return False, None, (
            f"expected exactly 1 turn_context in current turn, found {len(models)}: {models}"
        )
    actual = models[0]
    if actual != expected_model:
        return False, actual, f"actual_model {actual!r} != requested {expected_model!r}"
    return True, actual, None


class ThreadLockError(RuntimeError):
    """Fail-closed error when acquiring a per-thread OS advisory lock."""

    def __init__(self, category, message):
        self.category = str(category)
        self.message = str(message)
        super().__init__(f"{self.category}: {self.message}")


def thread_lock_path(project, thread_id):
    safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", str(thread_id or "").strip())
    if not safe_id:
        raise ThreadLockError("invalid_thread_id", "cannot derive lock path for empty thread_id")
    return os.path.join(
        os.path.abspath(project), "_work", "agents", "gpt", "locks", f"{safe_id}.lock"
    )


@contextlib.contextmanager
def acquire_thread_lock(project, thread_id, timeout=0.0):
    """Acquire an OS-level exclusive advisory lock for a reused thread_id.

    Uses msvcrt.locking on Windows and fcntl.flock on POSIX so the OS kernel
    releases the lock automatically if the process exits, times out, or crashes.
    """
    lock_path = thread_lock_path(project, thread_id)
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    if os.name == "nt":
        try:
            import msvcrt  # noqa: PLC0415
        except ImportError as exc:
            raise ThreadLockError("lock_unavailable", f"msvcrt unavailable: {exc}") from exc
    else:
        try:
            import fcntl  # noqa: PLC0415
        except ImportError as exc:
            raise ThreadLockError("lock_unavailable", f"fcntl unavailable: {exc}") from exc

    fd = None
    locked = False
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            try:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise ThreadLockError(
                        "lock_conflict",
                        f"thread {thread_id} is already locked ({lock_path}): {exc}",
                    ) from exc
                time.sleep(0.05)
        yield lock_path
    finally:
        if fd is not None:
            if locked:
                try:
                    if os.name == "nt":
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass


def build_codex_cmd(codex, cwd, model, effort, sandbox, *, resume_thread_id=None,
                    output_path=None, codex_schema=None, ephemeral=False,
                    prompt=None, feed_prompt=False):
    cmd = [codex, "-a", "never", "exec", "--json", "--skip-git-repo-check",
           "-C", cwd, "-m", model, "-c", f"model_reasoning_effort={effort}",
           "-s", sandbox]
    if resume_thread_id:
        cmd += ["resume", resume_thread_id]
    if output_path:
        cmd += ["-o", output_path]
    if codex_schema:
        cmd += ["--output-schema", codex_schema]
    if ephemeral:
        cmd += ["--ephemeral"]
    if not feed_prompt and prompt is not None:
        cmd.append(prompt)
    return cmd


def new_request_id():
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    tail = "".join(random.choice(string.ascii_lowercase + string.digits) for _ in range(4))
    return f"R{stamp}-{tail}"


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def role_policy_problem(role, probe=False):
    if model_cfg is None or probe or role == "probe":
        return None
    if role in ("review", "plan-review"):
        return None
    if role in ("plan", "produce"):
        return ("policy_denied: GPT is the independent reviewer/strategic advisor; "
                "Gemini is the sole producer; DeepSeek is the pure execution supervisor; "
                "GPT does not plan, produce or remediate")
    return None


class DispatchClaimError(Exception):
    """Fail-closed error during GPT dispatch intent claim or reconciliation."""

    def __init__(self, code, message):
        self.code = str(code)
        self.message = str(message)
        super().__init__(f"{self.code}: {self.message}")


def now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def atomic_write(path, content):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def is_pid_alive(pid):
    """Return True if a local OS process with the given PID is still running."""
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes  # noqa: PLC0415

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid_int)
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == STILL_ACTIVE
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(pid_int, 0)
        return True
    except OSError:
        return False


def dispatch_task_dir(project, task_id):
    return os.path.join(os.path.abspath(project), "_work", "dispatch", str(task_id))


def intent_file_path(project, task_id, node_id):
    return os.path.join(dispatch_task_dir(project, task_id), f"{node_id}.intent.json")


def intent_lock_path(project, task_id, node_id):
    return os.path.join(dispatch_task_dir(project, task_id), f"{node_id}.lock")


def intent_history_path(project, task_id, request_id):
    return os.path.join(dispatch_task_dir(project, task_id), "history", f"{request_id}.intent.json")


@contextlib.contextmanager
def node_claim_lock(lock_path, timeout=15.0):
    """Cross-process exclusive lock for single-node dispatch intent claim."""
    os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
    deadline = time.monotonic() + max(0.5, float(timeout))
    fd = None
    while True:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"pid={os.getpid()} at={now_iso()}\n".encode("utf-8"))
            os.close(fd)
            fd = None
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise DispatchClaimError("lock_timeout", f"timed out waiting for node lock {lock_path}")
            time.sleep(0.05)
    try:
        yield
    finally:
        try:
            os.unlink(lock_path)
        except OSError:
            pass


def read_intent_file(path):
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise DispatchClaimError("intent_corrupt", f"intent file {path} is not a JSON object")
    return data


def write_intent_file(path, intent):
    intent["updated_at"] = now_iso()
    atomic_write(path, json.dumps(intent, ensure_ascii=False, indent=2) + "\n")


def find_intent_canonically(project, intent_id_or_path, *, task_id=None, node_id=None):
    """Locate and load an active GPT intent.json canonically under node_claim_lock."""
    dispatch_root = Path(os.path.realpath(project)) / "_work" / "dispatch"
    if task_id and node_id:
        ipath = intent_file_path(project, task_id, node_id)
        lpath = intent_lock_path(project, task_id, node_id)
        if not os.path.isfile(ipath):
            return None, None, None
        with node_claim_lock(lpath):
            data = read_intent_file(ipath)
            if intent_id_or_path and data.get("intent_id") != intent_id_or_path:
                if os.path.realpath(str(intent_id_or_path)) != os.path.realpath(ipath):
                    return None, None, None
            return ipath, lpath, data

    candidate = str(intent_id_or_path or "").strip()
    if not candidate or not dispatch_root.is_dir():
        return None, None, None

    matched_path = None
    if os.path.isfile(candidate):
        real_cand = os.path.realpath(candidate)
        real_root = os.path.realpath(str(dispatch_root))
        if os.path.commonpath([real_cand, real_root]) != real_root or not real_cand.endswith(".intent.json"):
            return None, None, None
        rel_parts = Path(real_cand).relative_to(real_root).parts
        if len(rel_parts) != 2:
            return None, None, None
        matched_path = real_cand
    else:
        for path in sorted(dispatch_root.glob("*/*.intent.json")):
            try:
                data = read_intent_file(str(path))
            except Exception:  # noqa: BLE001
                continue
            if data.get("intent_id") == candidate:
                matched_path = os.path.realpath(str(path))
                break

    if not matched_path:
        return None, None, None
    rel_parts = Path(matched_path).relative_to(os.path.realpath(str(dispatch_root))).parts
    if len(rel_parts) != 2:
        return None, None, None
    lpath = intent_lock_path(project, rel_parts[0], rel_parts[1][:-len(".intent.json")])
    with node_claim_lock(lpath):
        if not os.path.isfile(matched_path):
            return None, None, None
        data = read_intent_file(matched_path)
        if task_id and str(data.get("task_id") or "") != str(task_id):
            return None, None, None
        if node_id and str(data.get("node_id") or "") != str(node_id):
            return None, None, None
        return matched_path, lpath, data


_TERMINAL_TOP_TYPES = {"turn.completed", "turn.failed", "turn.aborted", "error"}
_TERMINAL_EVENT_MSG_TYPES = {"task_complete", "turn_completed", "turn_failed", "turn_aborted", "error"}
_NONCE_RE = re.compile(r"nonce=([A-Za-z0-9_-]+)")


def inspect_rollout_turn_events(rollout_path, offset, expected_nonce=None, expected_thread_id=None):
    """Inspect ONLY newly appended complete lines >= offset for terminal turn evidence.

    Never reads bytes before offset, so prior turns on a reused thread are never
    treated as termination or result proof for the current turn.
    """
    result = {
        "terminal": False,
        "terminal_kind": None,
        "thread_id": expected_thread_id,
        "model": None,
        "nonce_matched": None,
        "saw_turn_context": False,
        "error": None,
    }
    if not rollout_path or not os.path.isfile(rollout_path):
        result["error"] = "rollout_missing"
        return result
    try:
        offset_int = int(offset or 0)
    except (TypeError, ValueError):
        result["error"] = "invalid_rollout_offset"
        return result
    if offset_int < 0:
        result["error"] = "invalid_rollout_offset"
        return result
    try:
        with open(rollout_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            file_size = fh.tell()
            if offset_int > file_size:
                result["error"] = "rollout_offset_exceeds_size"
                return result
            if offset_int > 0:
                fh.seek(offset_int - 1)
                if fh.read(1) != b"\n":
                    result["error"] = "rollout_offset_not_line_boundary"
                    return result
            fh.seek(offset_int)
            raw = fh.read()
    except OSError as exc:
        result["error"] = f"rollout_read_error:{exc}"
        return result
    if not raw:
        return result
    last_nl = raw.rfind(b"\n")
    if last_nl < 0:
        return result
    raw_complete = raw[: last_nl + 1]
    saw_nonces = set()
    for line in raw_complete.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            result["error"] = "malformed_rollout_jsonl"
            return result
        if not isinstance(obj, dict):
            continue
        raw_text = line.decode("utf-8", errors="replace")
        for m in _NONCE_RE.finditer(raw_text):
            saw_nonces.add(m.group(1))
        kind = obj.get("type")
        if kind == "session_meta" and offset_int == 0:
            meta_id = (obj.get("payload") or {}).get("id")
            if meta_id:
                if expected_thread_id and str(meta_id) != str(expected_thread_id):
                    result["error"] = "session_meta_thread_mismatch"
                    return result
                result["thread_id"] = str(meta_id)
        elif kind == "turn_context":
            result["saw_turn_context"] = True
            payload = obj.get("payload") or {}
            if isinstance(payload, dict) and isinstance(payload.get("model"), str):
                result["model"] = payload["model"].strip()
        elif kind in _TERMINAL_TOP_TYPES:
            result["terminal"] = True
            result["terminal_kind"] = kind
        elif kind == "event_msg":
            payload = obj.get("payload") or {}
            if isinstance(payload, dict):
                ev_type = payload.get("type")
                if ev_type in _TERMINAL_EVENT_MSG_TYPES:
                    result["terminal"] = True
                    result["terminal_kind"] = ev_type
    if expected_nonce:
        if expected_nonce in saw_nonces:
            result["nonce_matched"] = True
        elif saw_nonces:
            result["nonce_matched"] = False
            result["terminal"] = False
            result["error"] = "rollout_nonce_mismatch"
    return result


def find_rollout_by_nonce(binding_nonce, request_id=None, timeout=0.0, poll_interval=0.25):
    """Bounded search in ~/.codex/sessions for a rollout matching binding_nonce."""
    nonce = str(binding_nonce or "").strip()
    if not nonce:
        return {"found": False, "ambiguous": False}
    sessions_root = os.path.join(os.path.expanduser("~"), ".codex", "sessions")
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        matches = []
        if os.path.isdir(sessions_root):
            for path in sorted(glob.glob(os.path.join(sessions_root, "**", "*.jsonl"), recursive=True)):
                try:
                    with open(path, "r", encoding="utf-8", errors="replace") as fh:
                        text = fh.read()
                except OSError:
                    continue
                if nonce not in text:
                    continue
                if request_id and request_id not in text:
                    continue
                thread_id = None
                for line in text.splitlines():
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if obj.get("type") == "session_meta":
                        meta_id = (obj.get("payload") or {}).get("id")
                        if meta_id:
                            thread_id = str(meta_id)
                            break
                if not thread_id:
                    m = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
                                  os.path.basename(path), re.I)
                    if m:
                        thread_id = m.group(1)
                matches.append({"rollout_path": path, "thread_id": thread_id})
        if len(matches) == 1:
            return {"found": True, "ambiguous": False, **matches[0]}
        if len(matches) > 1:
            return {"found": False, "ambiguous": True, "matches": matches}
        if time.monotonic() >= deadline:
            return {"found": False, "ambiguous": False}
        time.sleep(max(0.05, float(poll_interval)))


def reconcile_existing_intent(existing, *, rollout_search_timeout=0.0):
    """Verify whether an existing GPT intent is provably terminated or must block re-dispatch.

    Returns (termination_proof, recovered_session_info_applied: bool).
    Raises DispatchClaimError when the prior request is still active or ambiguous.
    """
    owner = existing.get("owner")
    if owner != "gpt":
        raise DispatchClaimError("owner_mismatch", f"intent owned by {owner!r}; GPT cannot take ownership")

    phase = existing.get("phase")
    tid = existing.get("remote_session_id")
    old_nonce = existing.get("binding_nonce")
    old_req = existing.get("request_id")
    submitted = bool(existing.get("submitted_attempt"))
    pid = existing.get("pid")

    if pid and is_pid_alive(pid):
        raise DispatchClaimError(
            "remote_still_active",
            f"previous codex process pid={pid} for {old_req} is still alive",
        )

    if phase == "claimed" and not tid and not submitted:
        return "never_sent", False
    if phase in ("failed", "interrupted") and not tid and not submitted:
        return "never_sent", False

    recovered = False
    if (phase == "submitting" or submitted) and not tid:
        found = find_rollout_by_nonce(old_nonce, request_id=old_req, timeout=rollout_search_timeout)
        if found.get("ambiguous"):
            raise DispatchClaimError(
                "ambiguous_submission",
                f"multiple rollouts match binding_nonce for {old_req}",
            )
        if not found.get("found") or not found.get("thread_id"):
            raise DispatchClaimError(
                "ambiguous_submission",
                f"previous submitting intent {old_req} has no remote_session_id and no matching rollout was found",
            )
        tid = found["thread_id"]
        existing["remote_session_id"] = tid
        existing["rollout_path"] = found["rollout_path"]
        existing["phase"] = "dispatched"
        recovered = True

    if tid:
        rpath = existing.get("rollout_path") or find_rollout(tid)
        roffset = int(existing.get("rollout_offset") or 0)
        if rpath and os.path.isfile(rpath):
            ev = inspect_rollout_turn_events(
                rpath, roffset, expected_nonce=old_nonce, expected_thread_id=tid
            )
            if ev.get("error"):
                raise DispatchClaimError(
                    "reconcile_error",
                    f"rollout inspection failed for {old_req}: {ev['error']}",
                )
            if ev.get("terminal"):
                return "remote_terminated", recovered
        if existing.get("turn_reaped") is True and (not pid or not is_pid_alive(pid)):
            return "remote_cancelled_confirmed", recovered
        raise DispatchClaimError(
            "remote_still_active",
            f"previous GPT turn {old_req} (thread={tid}) has no terminal rollout event at offset >= {roffset}",
        )

    raise DispatchClaimError("ambiguous_submission", f"cannot prove termination for phase={phase!r}")


def claim_dispatch_intent(
    project,
    task_id,
    node_id,
    *,
    attempt,
    resolved_model,
    resolved_effort,
    request_id,
    binding_nonce,
    call_record_path,
    remote_session_id=None,
    rollout_path=None,
    rollout_offset=0,
    allowed_paths=None,
    rollout_search_timeout=0.0,
):
    """Execute the shared atomic claim protocol for a GPT dispatch."""
    ipath = intent_file_path(project, task_id, node_id)
    lpath = intent_lock_path(project, task_id, node_id)
    with node_claim_lock(lpath):
        supersedes_intent_id = None
        supersedes_request_id = None
        supersession_proof = None
        if os.path.isfile(ipath):
            existing = read_intent_file(ipath)
            if existing.get("request_id") == request_id:
                if existing.get("phase") in ("completed", "recorded"):
                    raise DispatchClaimError("already_recorded", f"request_id {request_id} is already recorded")
                if existing.get("phase") in ("claimed", "submitting", "dispatched"):
                    raise DispatchClaimError(
                        "duplicate_in_flight",
                        f"request_id {request_id} is already in phase {existing.get('phase')!r}",
                    )
            proof, recovered = reconcile_existing_intent(
                existing, rollout_search_timeout=rollout_search_timeout
            )
            if recovered:
                write_intent_file(ipath, existing)
            old_rid = existing.get("request_id") or f"unknown-{uuid.uuid4().hex[:8]}"
            existing["termination_proof"] = proof
            existing["termination_bound_to"] = {
                "request_id": existing.get("request_id"),
                "binding_nonce": existing.get("binding_nonce"),
                "remote_session_id": existing.get("remote_session_id"),
                "rollout_path": existing.get("rollout_path"),
                "rollout_offset": existing.get("rollout_offset"),
            }
            existing["archived_at"] = now_iso()
            write_intent_file(intent_history_path(project, task_id, old_rid), existing)
            supersedes_intent_id = existing.get("intent_id")
            supersedes_request_id = existing.get("request_id")
            supersession_proof = proof

        intent_id = f"I{datetime.now().strftime('%Y%m%d')}-{node_id}-a{attempt}-{uuid.uuid4().hex[:6]}"
        intent = {
            "schema": 1,
            "intent_id": intent_id,
            "task_id": str(task_id),
            "node_id": str(node_id),
            "attempt": int(attempt),
            "owner": "gpt",
            "lane": "codex",
            "model": resolved_model,
            "effort": resolved_effort,
            "request_id": request_id,
            "binding_nonce": binding_nonce,
            "supersedes_intent_id": supersedes_intent_id,
            "supersedes_request_id": supersedes_request_id,
            "supersession_proof": supersession_proof,
            "termination_proof": None,
            "submitted_attempt": False,
            "phase": "claimed",
            "pid": None,
            "remote_session_id": remote_session_id,
            "rollout_path": rollout_path,
            "rollout_offset": int(rollout_offset or 0),
            "allowed_paths": [os.path.abspath(p) for p in (allowed_paths or ())],
            "call_record_path": os.path.abspath(call_record_path),
            "turn_reaped": False,
            "error_code": None,
            "blocked_reason": None,
            "updated_at": now_iso(),
        }
        write_intent_file(ipath, intent)
        return ipath, lpath, intent


_ALLOWED_PHASE_TRANSITIONS = {
    "claimed": {"submitting", "failed", "interrupted"},
    "submitting": {"dispatched", "failed", "interrupted"},
    "dispatched": {"completed", "recorded", "failed", "interrupted"},
    "completed": {"recorded", "failed"},
}


def update_intent_phase(
    ipath,
    lpath,
    updates,
    *,
    expected_intent_id,
    expected_request_id,
    expected_phases,
    expected_owner="gpt",
):
    """Atomically advance intent.json under node lock after verifying ownership, identity, and phase."""
    with node_claim_lock(lpath):
        intent = read_intent_file(ipath)
        if intent.get("owner") != expected_owner:
            raise DispatchClaimError(
                "owner_mismatch",
                f"intent owner {intent.get('owner')!r} != expected {expected_owner!r}",
            )
        if intent.get("intent_id") != expected_intent_id:
            raise DispatchClaimError(
                "intent_superseded",
                f"intent_id {intent.get('intent_id')!r} != expected {expected_intent_id!r}",
            )
        if intent.get("request_id") != expected_request_id:
            raise DispatchClaimError(
                "request_mismatch",
                f"request_id {intent.get('request_id')!r} != expected {expected_request_id!r}",
            )
        current_phase = intent.get("phase")
        if current_phase not in expected_phases:
            raise DispatchClaimError(
                "phase_conflict",
                f"intent phase {current_phase!r} not in expected {sorted(expected_phases)}",
            )
        next_phase = updates.get("phase")
        if next_phase is not None:
            allowed_next = _ALLOWED_PHASE_TRANSITIONS.get(current_phase, set())
            if next_phase not in allowed_next:
                raise DispatchClaimError(
                    "invalid_phase_transition",
                    f"cannot transition intent phase from {current_phase!r} to {next_phase!r}",
                )
        intent.update(updates)
        write_intent_file(ipath, intent)
        return intent


def run(cmd, cwd, prompt, events_path, timeout, feed_prompt, *,
        on_started=None, on_thread_id=None):
    """Run codex exec; return dict(thread_id, usage, exit_code, final_message, timed_out)."""
    proc = subprocess.Popen(
        cmd, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1,
    )
    if on_started:
        on_started(proc.pid)
    info = {"thread_id": None, "usage": None, "exit_code": None,
            "final_message": None, "timed_out": False, "stderr_tail": []}

    def feed():
        try:
            if feed_prompt:
                proc.stdin.write(prompt)
            proc.stdin.close()
        except Exception:  # noqa: BLE001
            pass

    def read_stdout():
        with open(events_path, "w", encoding="utf-8") as fh:
            for line in proc.stdout:
                fh.write(line)
                fh.flush()
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                kind = obj.get("type")
                if kind == "thread.started":
                    tid = obj.get("thread_id")
                    info["thread_id"] = tid
                    if on_thread_id and tid:
                        on_thread_id(tid)
                elif kind == "turn.completed":
                    info["usage"] = obj.get("usage")
                elif kind == "item.completed":
                    item = obj.get("item") or {}
                    if item.get("type") == "agent_message":
                        info["final_message"] = item.get("text")
                elif kind in ("error", "turn.failed"):
                    info["stderr_tail"].append(json.dumps(obj, ensure_ascii=False)[:300])

    def read_stderr():
        for line in proc.stderr:
            info["stderr_tail"].append(line.strip()[:300])
            del info["stderr_tail"][:-6]

    threading.Thread(target=feed, daemon=True).start()
    threading.Thread(target=read_stdout, daemon=True).start()
    threading.Thread(target=read_stderr, daemon=True).start()
    try:
        info["exit_code"] = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        info["timed_out"] = True
        proc.kill()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        info["exit_code"] = 124
    return info


def close_turn(thread_id, started_ts, backup_dir, attempts=6, delay=1.5):
    """Mark the killed turn interrupted; returns a small report or None.

    The row is written by the dying process, so poll briefly instead of racing it.
    """
    if not (reap_turns and thread_id):
        return None
    for _ in range(attempts):
        try:
            rows = reap_turns.stale_turns(thread=thread_id, older_than_min=None)
        except Exception as exc:  # noqa: BLE001
            return {"thread_id": thread_id, "reaped": False, "error": str(exc)[:200]}
        rows = [r for r in rows if (r.get("started_at") or 0) >= int(started_ts) - 5]
        if rows:
            try:
                backup, updated = reap_turns.mark_interrupted(
                    rows, backup_dir=os.path.join(backup_dir, "turns"), reason="timeout")
                return {"thread_id": thread_id, "reaped": bool(updated), "rows": updated,
                        "backup": backup, "turns": [r["turn_id"] for r in rows]}
            except Exception as exc:  # noqa: BLE001
                return {"thread_id": thread_id, "reaped": False, "error": str(exc)[:200]}
        time.sleep(delay)
    return {"thread_id": thread_id, "reaped": False,
            "reason": f"no inProgress row after {attempts * delay:.0f}s"}


def contract_info():
    """Which contract this call runs under, and whether the repo moved on."""
    skill = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                         "..", "SKILL.md"))
    current, current_mtime = None, None
    try:
        with open(skill, encoding="utf-8") as fh:
            text = fh.read()
        m = re.search(r"^\s*version:\s*(\S+)\s*$", text, re.M)
        current = m.group(1) if m else None
        current_mtime = datetime.fromtimestamp(os.path.getmtime(skill)).astimezone() \
            .isoformat(timespec="seconds")
    except OSError:
        pass
    pinned = None
    try:
        with open(os.path.join("_work", "skill_pin.json"), encoding="utf-8") as fh:
            pinned = json.load(fh)
    except (OSError, ValueError):
        pass
    return {
        "current": current,
        "current_mtime": current_mtime,
        "pinned": pinned.get("version") if pinned else None,
        "pinned_at": pinned.get("pinned_at") if pinned else None,
        "drift": bool(pinned and current and pinned.get("version") != current),
    }


REVIEW_ROLES = ("review", "plan-review")


def resolve_role(args):
    """A call with no semantic role is production: the safe default is the gate."""
    if args.probe:
        return "probe", "forced"
    if args.role:
        return args.role, "explicit"
    return ("review" if args.schema else "produce"), "inferred"


def workspace_guard(project):
    """Return an error string when the pin belongs to another path/disk."""
    if not common:
        return None
    pin = common.load_pin(project)
    if not pin or not pin.get("workspace"):
        return None
    problems = common.identity_mismatches(pin, project)
    return "; ".join(problems) if problems else None


def facts_guard(envelope_path):
    """Rehash the facts pack named by the envelope right before spending quota."""
    if not envelope_path:
        return None
    if not (load_envelope and common):
        return "validator/facts helpers unavailable"
    try:
        env = load_envelope(envelope_path)
    except (OSError, ValueError) as exc:
        return f"cannot read envelope: {exc}"
    version = str(env.get("envelope_version") or "")
    facts_path = env.get("facts_path")
    declared = env.get("facts_hash")
    if version == "2" and (not facts_path or not declared):
        return "a v2 envelope must carry facts_path and facts_hash"
    if not facts_path:
        return None
    path = facts_path if os.path.isabs(str(facts_path)) else os.path.abspath(str(facts_path))
    if not facts_pack:
        return "facts_pack helper unavailable"
    code, message, info = facts_pack.check(path)
    if code != 0:
        return message
    if str(declared) != str(info.get("declared_hash")):
        return (f"facts pack hash header changed after the envelope was built ({path}); "
                f"re-freeze and rebuild the envelope")
    if str(env.get("facts_version")) != str(info.get("version")):
        return (f"facts pack version changed ({info.get('version')}); rebuild the envelope")
    return None


def plan_guard(project):
    if not plan_gate:
        return "plan_gate helper unavailable"
    code, report = plan_gate.check_plan(project)
    if code == 0:
        return None
    return f"plan gate blocked ({code}): {report.get('message')}"


def authority_guard(project, role, **kwargs):
    """Consult the governance guard; absent module is a no-op only when never enabled."""
    try:
        import authority  # noqa: PLC0415
    except ImportError:
        markers = common.governance_markers(project) if common else {}
        if markers.get("enabled") or markers.get("any_file"):
            return ("authority (3): governance is enabled but scripts/authority.py is "
                    "unavailable; protected operations stay stopped")
        return None
    op = "review" if role in REVIEW_ROLES else ("plan" if role == "plan" else "produce")
    code, info = authority.guard(project, op, **kwargs)
    if code == 0:
        return None
    return f"authority ({code}): {info.get('reason') or info.get('message')}"


def verify_review_delivery_and_binding(project, args, env_info):
    """Enforce confirmed delivery_check and envelope/call binding for board-governed reviews.

    Returns (problem_str_or_None, resolved_dict).
    """
    env = env_info if isinstance(env_info, dict) else {}
    arg_task = str(args.task_id or "").strip()
    env_task = str(env.get("board_task") or "").strip()
    if arg_task and env_task and arg_task != env_task:
        return f"review_envelope_mismatch: --task-id {arg_task} != envelope board_task {env_task}", {}
    board_task = arg_task or env_task

    arg_node = str(args.node_id or "").strip()
    env_node = str(env.get("board_node") or "").strip()
    if arg_node and env_node and arg_node != env_node:
        return f"review_envelope_mismatch: --node-id {arg_node} != envelope board_node {env_node}", {}
    board_node = arg_node or env_node

    arg_wp = str(args.work_package or "").strip()
    if arg_wp and board_node and arg_wp != board_node:
        return f"review_envelope_mismatch: --work-package {arg_wp} != board_node {board_node}", {}

    arg_prod = str(args.produce_request_id or "").strip()
    env_prod = str(env.get("produce_request_id") or "").strip()
    if arg_prod and env_prod and arg_prod != env_prod:
        return (
            f"review_produce_request_mismatch: --produce-request-id {arg_prod} "
            f"!= envelope produce_request_id {env_prod}",
            {},
        )
    produce_req_id = arg_prod or env_prod

    resolved = {
        "board_task": board_task or None,
        "board_node": board_node or None,
        "attempt": args.attempt,
        "produce_request_id": produce_req_id or None,
        "work_package": arg_wp or board_node or None,
    }

    if not board_task and not board_node:
        return None, resolved
    if not board_task or not board_node:
        return "review_envelope_mismatch: board_task and board_node must both be provided", resolved
    if orchestration is None:
        return "orchestration_unavailable: cannot verify delivery_check without scripts/orchestration.py", resolved

    try:
        board_path = orchestration._board_path(project, board_task)
    except Exception as exc:  # noqa: BLE001
        return f"review_board_invalid: {exc}", resolved
    if not os.path.isfile(board_path):
        return f"review_board_missing: board not found for task {board_task}", resolved
    try:
        board = orchestration._read_json(board_path, "board file")
    except Exception as exc:  # noqa: BLE001
        return f"review_board_corrupt: {exc}", resolved

    nodes = {n.get("id"): n for n in board.get("nodes", []) if isinstance(n, dict) and n.get("id")}
    producer = nodes.get(board_node)
    if not producer:
        return f"review_board_node_missing: node {board_node} not found in task {board_task}", resolved
    if producer.get("kind") not in {"work", "integrate"}:
        return f"review_board_node_invalid: node {board_node} kind={producer.get('kind')!r} is not a work/integrate node", resolved

    env_attempt_raw = env.get("attempt")
    env_attempt = None
    if env_attempt_raw is not None and str(env_attempt_raw).strip() != "":
        try:
            env_attempt = int(env_attempt_raw)
        except (TypeError, ValueError):
            return f"review_envelope_mismatch: invalid envelope attempt {env_attempt_raw!r}", resolved
    if args.attempt is not None and env_attempt is not None and int(args.attempt) != env_attempt:
        return f"review_attempt_mismatch: --attempt {args.attempt} != envelope attempt {env_attempt}", resolved
    attempt = env_attempt if env_attempt is not None else args.attempt
    if attempt is None:
        return "review_attempt_missing: board-governed review requires attempt in envelope or --attempt", resolved
    if int(attempt) != producer.get("attempt"):
        return f"review_attempt_stale: attempt {attempt} != producer attempt {producer.get('attempt')}", resolved
    resolved["attempt"] = int(attempt)

    if not produce_req_id:
        return "review_produce_request_missing: board-governed review requires produce_request_id", resolved
    prod_res = producer.get("result") if isinstance(producer.get("result"), dict) else {}
    recorded_prod_req = str(
        prod_res.get("produce_request_id") or prod_res.get("request_id") or prod_res.get("child_session") or ""
    ).strip()
    if not recorded_prod_req:
        return "review_produce_request_missing: producer result lacks produce_request_id", resolved
    if recorded_prod_req != produce_req_id:
        return (
            f"review_produce_request_mismatch: {produce_req_id} != producer result {recorded_prod_req}",
            resolved,
        )

    dc_ok, blocked_reason = orchestration._delivery_check_status(project, board, producer)
    if not dc_ok:
        return f"{blocked_reason}: valid confirmed delivery_check pass required before GPT review", resolved

    dc = producer.get("delivery_check")
    if isinstance(dc, dict):
        if dc.get("verdict") != "pass":
            return f"delivery_check_not_confirmed: verdict={dc.get('verdict')!r}", resolved
        env_art = str(env.get("artifact") or "").strip()
        env_hash = str(env.get("version_hash") or env.get("artifact_sha256") or "").strip().lower()
        if not env_art or not env_hash:
            return "review_artifact_missing: envelope must include artifact and version_hash", resolved
        try:
            env_art_abs = orchestration._input_path(project, env_art)
            dc_art_abs = orchestration._input_path(project, dc["artifact"])
        except Exception as exc:  # noqa: BLE001
            return f"review_artifact_invalid: {exc}", resolved
        if env_art_abs != dc_art_abs:
            return "review_artifact_mismatch: envelope artifact != delivery_check artifact", resolved
        if env_hash != str(dc.get("artifact_sha256") or "").lower():
            return "review_artifact_hash_mismatch: envelope version_hash != delivery_check artifact_sha256", resolved
        if not os.path.isfile(env_art_abs):
            return f"delivery_check_artifact_missing: {env_art}", resolved
        live_art_sha = orchestration._sha256_file(env_art_abs).lower()
        if live_art_sha != env_hash:
            return "delivery_check_artifact_stale: live artifact hash != envelope/delivery_check", resolved

        env_ev_sha = str(env.get("evidence_sha256") or "").strip().lower()
        if not env_ev_sha or env_ev_sha != str(dc.get("evidence_sha256") or "").lower():
            return "review_evidence_hash_mismatch: envelope evidence_sha256 != delivery_check", resolved
        env_ev_id = str(env.get("evidence_id") or "").strip()
        if env_ev_id and env_ev_id != str(dc.get("evidence_id") or "").strip():
            return "review_evidence_id_mismatch: envelope evidence_id != delivery_check", resolved

    return None, resolved



def main():
    ap = argparse.ArgumentParser(description="single entry point for Codex calls")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--prompt", help="inline prompt (short)")
    src.add_argument("--prompt-file", help="file with the prompt (preferred)")
    ap.add_argument("--cd", default=os.getcwd())
    ap.add_argument("--request-id", default=None)
    ap.add_argument("--role", default=None,
                    choices=("plan", "produce", "review", "plan-review", "probe"),
                    help="semantic call role; omitted = review if --schema else produce")
    ap.add_argument("--milestone", default=None,
                    help="review milestone (mandatory for review/plan-review)")
    ap.add_argument("--work-package", default=None,
                    help="work package id from the reviewed plan (produce)")
    ap.add_argument("--produce-artifact", default=None,
                    help="path of the artifact this produce call is expected to create")
    ap.add_argument("--change", default=None,
                    help="declared change kind for a produce call outside a work package "
                         "(classified L1/L2/L3 by authority.py)")
    ap.add_argument("--direction-key", default=None,
                    help="direction key checked against rejected directions")
    ap.add_argument("--subject", default=None,
                    help="decision subject for a change (defaults to the change kind)")
    ap.add_argument("--why-unclosed", default=None,
                    help="why the previous two review rounds did not close (round 3+)")
    ap.add_argument("--budget-change", default=None,
                    help="one-off reason for exceeding the review-call budget")
    ap.add_argument("--produce-request-id", default=None,
                    help="the produce call this review is bound to (required for S/A delivery)")
    ap.add_argument("--task-id", default=None,
                    help="orchestration task_id for persistent dispatch intent and delivery_check binding")
    ap.add_argument("--node-id", default=None,
                    help="orchestration node_id for persistent dispatch intent and delivery_check binding")
    ap.add_argument("--intent-key", default=None,
                    help="optional dispatch intent storage/lookup key (defaults to --node-id)")
    ap.add_argument("--attempt", type=int, default=None,
                    help="orchestration attempt number for dispatch intent and delivery_check binding")
    ap.add_argument("--resume-intent", default=None,
                    help="intent_id or path to intent.json for recovery reference")
    ap.add_argument("--reconcile-timeout", type=float, default=0.0,
                    help="bounded seconds to search ~/.codex/sessions when reconciling submitting intents")
    ap.add_argument("--model", default=None,
                    help="default: model from ~/.codex/config.toml")
    ap.add_argument("--effort", default=None,
                    help="default: model_reasoning_effort from config (never tier-driven)")
    ap.add_argument("--sandbox", default="read-only",
                    choices=("read-only", "workspace-write", "danger-full-access"))
    ap.add_argument("--output", help="payload path (-o); never the artifact")
    ap.add_argument("--result-path", help="copy the captured payload here on success")
    ap.add_argument("--schema", help="JSON schema; required for review calls (see calling-gpt.md)")
    ap.add_argument("--schema-raw", action="store_true",
                    help="pass --schema to codex verbatim (it must already be strict; usually wrong)")
    ap.add_argument("--envelope", help="envelope yaml; enables the echo/coverage cross-check")
    ap.add_argument("--timeout", type=int, default=1200, help="seconds (default 1200)")
    ap.add_argument("--probe", action="store_true",
                    help="ephemeral connectivity test only; never for production")
    ap.add_argument("--new-session-reason", default=None,
                    choices=agent_sessions.NEW_SESSION_REASONS,
                    help="explicit reason to start a new persistent GPT thread")
    ap.add_argument("--allow-stable-produce", action="store_true",
                    help="allow a produce call to run in the stable root during an iteration")
    ap.add_argument("--calls-dir", default=CALL_DIR)
    ap.add_argument("--ledger", default=os.path.join("_work", "quota_ledger.md"),
                    help="one row is appended per call (use --no-ledger to skip)")
    ap.add_argument("--no-ledger", action="store_true")
    args = ap.parse_args()

    project = os.path.abspath(os.getcwd())
    role, role_source = resolve_role(args)
    policy_problem = role_policy_problem(role, args.probe)
    if policy_problem:
        print(f"[FAIL] {policy_problem}", file=sys.stderr)
        return 2

    identity_problem = workspace_guard(project)
    if identity_problem:
        print(f"[FAIL] workspace identity mismatch: {identity_problem}", file=sys.stderr)
        print("       re-pin with `python scripts/session.py pin --force` in this root",
              file=sys.stderr)
        return 2

    env_info = {}
    if args.envelope:
        if not os.path.isfile(args.envelope):
            print(f"[FAIL] envelope not found: {args.envelope}", file=sys.stderr)
            return 2
        env_info = load_envelope(args.envelope) if load_envelope else {}

    if role in REVIEW_ROLES:
        missing = [flag for flag, value in (("--schema", args.schema),
                                            ("--envelope", args.envelope),
                                            ("--result-path", args.result_path),
                                            ("--milestone", args.milestone)) if not value]
        if missing:
            print(f"[FAIL] a {role} call needs {', '.join(missing)}; a review must be "
                  f"adoptable, not just text", file=sys.stderr)
            return 2
        if args.sandbox != "read-only":
            print("[FAIL] a review call must run --sandbox read-only (zero-write)", file=sys.stderr)
            return 2
        problem = facts_guard(args.envelope)
        if problem:
            print(f"[FAIL] {problem}", file=sys.stderr)
            return 2

    review_binding_info = {}
    if role == "review":
        dc_problem, review_binding_info = verify_review_delivery_and_binding(project, args, env_info)
        if dc_problem:
            print(f"[FAIL] {dc_problem}", file=sys.stderr)
            return 4
    else:
        review_binding_info = {
            "board_task": args.task_id or (env_info.get("board_task") if isinstance(env_info, dict) else None),
            "board_node": args.node_id or (env_info.get("board_node") if isinstance(env_info, dict) else None),
            "attempt": args.attempt if args.attempt is not None else (env_info.get("attempt") if isinstance(env_info, dict) else None),
            "produce_request_id": args.produce_request_id or (env_info.get("produce_request_id") if isinstance(env_info, dict) else None),
            "work_package": args.work_package,
        }

    dispatch_task_id = str(review_binding_info.get("board_task") or "").strip() or None
    dispatch_node_id = str(review_binding_info.get("board_node") or "").strip() or None
    if bool(dispatch_task_id) != bool(dispatch_node_id):
        print("[FAIL] --task-id and --node-id must be provided together", file=sys.stderr)
        return 2
    dispatch_intent_key = str(args.intent_key or "").strip() or dispatch_node_id
    dispatch_attempt_raw = review_binding_info.get("attempt")
    dispatch_attempt = int(dispatch_attempt_raw) if dispatch_attempt_raw is not None else 1
    effective_produce_request_id = review_binding_info.get("produce_request_id") or args.produce_request_id
    effective_work_package = review_binding_info.get("work_package") or args.work_package
    if role == "produce":
        if not args.work_package:
            print("[FAIL] a produce call needs --work-package from the reviewed plan",
                  file=sys.stderr)
            return 2
        problem = plan_guard(project)
        if problem:
            print(f"[FAIL] {problem}", file=sys.stderr)
            return 2
    if role == "probe":
        forbidden = [flag for flag, value in (("--output", args.output),
                                             ("--result-path", args.result_path),
                                             ("--schema", args.schema),
                                             ("--envelope", args.envelope),
                                             ("--work-package", args.work_package),
                                             ("--produce-artifact", args.produce_artifact))
                     if value]
        if forbidden:
            print(f"[FAIL] a probe call is text-only and cannot use "
                  f"{', '.join(forbidden)}; use --role produce (with a reviewed plan) or "
                  f"--role review", file=sys.stderr)
            return 2

    codex = resolve_codex()
    if not codex:
        print("[FAIL] codex.exe not found under %LOCALAPPDATA%\\OpenAI\\Codex\\bin\\*\\",
              file=sys.stderr)
        return 2
    requested_model = args.model or config_value("model", "gpt-6.2-sol")
    model = requested_model
    effort = args.effort or config_value("model_reasoning_effort", "medium")
    if args.prompt_file:
        with open(args.prompt_file, encoding="utf-8-sig") as fh:
            prompt = fh.read()
    else:
        prompt = args.prompt
    binding_nonce = None
    cwd = os.path.abspath(args.cd)
    if not os.path.isdir(cwd):
        print(f"[FAIL] --cd is not a directory: {cwd}", file=sys.stderr)
        return 2
    is_probe = bool(args.probe or role == "probe")
    if common and cwd != project:
        cd_problem = workspace_guard(cwd)
        if cd_problem:
            print(f"[FAIL] --cd workspace identity mismatch: {cd_problem}", file=sys.stderr)
            print("       re-pin in that root before using it as the execution workspace",
                  file=sys.stderr)
            return 2
    if role == "produce" and common:
        binding = common.iteration_binding(project, cwd=cwd)
        if binding and binding.get("stage") == "development" \
                and binding.get("cwd_role") == "stable" \
                and not args.allow_stable_produce:
            print("[FAIL] a produce call during an iteration must run in the candidate "
                  "workspace (--cd <candidate>); stable stays the execution end", file=sys.stderr)
            return 4

    resume_thread_id = None
    rollout_before = None
    rollout_offset = 0
    session_reused = False
    new_session_reason = None
    session_key = None
    session_file = None
    thread_lock_path_used = None
    task_owner = "probe" if is_probe else agent_sessions.task_owner_for(role, agent="gpt")
    with contextlib.ExitStack() as thread_lock_stack:
        if not is_probe:
            def _rollout_checker(tid, expected_m):
                return verify_rollout_existing_model(find_rollout(tid), expected_m)

            try:
                selection = agent_sessions.select_session(
                    project, "gpt", model=model, effort=effort, workspace=cwd,
                    explicit_reason=args.new_session_reason, rollout_checker=_rollout_checker)
            except agent_sessions.AgentSessionError as exc:
                print(f"[FAIL] session state error ({exc.code}): {exc.message}", file=sys.stderr)
                return 2
            session_key = selection.session_key
            session_file = selection.session_file
            if selection.mode == "resume" and selection.session_id:
                try:
                    thread_lock_path_used = thread_lock_stack.enter_context(
                        acquire_thread_lock(project, selection.session_id)
                    )
                except ThreadLockError as exc:
                    print(f"[FAIL] thread lock error ({exc.category}): {exc.message}", file=sys.stderr)
                    return 2
                rollout_before = find_rollout(selection.session_id)
                if not rollout_before or not os.path.isfile(rollout_before):
                    print("[FAIL] selected resume thread rollout missing", file=sys.stderr)
                    return 2
                try:
                    rollout_offset = os.path.getsize(rollout_before)
                    if rollout_offset > 0:
                        with open(rollout_before, "rb") as _rfh:
                            _rfh.seek(rollout_offset - 1)
                            if _rfh.read(1) != b"\n":
                                print(
                                    f"[FAIL] selected resume rollout offset {rollout_offset} "
                                    f"is not at a line boundary",
                                    file=sys.stderr,
                                )
                                return 2
                except OSError as exc:
                    print(f"[FAIL] cannot stat rollout before resume: {exc}", file=sys.stderr)
                    return 2
                resume_thread_id = selection.session_id
                session_reused = True
            else:
                new_session_reason = selection.new_session_reason
                capsule = agent_sessions.context_capsule(project, "gpt")
                if capsule:
                    prompt = capsule + "\n\n" + prompt.lstrip()

        request_id = args.request_id or new_request_id()
        env_request = str(env_info.get("request_id") or "").strip() if env_info else ""
        if role in REVIEW_ROLES and env_request:
            if args.request_id and args.request_id != env_request:
                print(f"[FAIL] --request-id {args.request_id} does not match the envelope "
                      f"request_id {env_request}", file=sys.stderr)
                return 2
            request_id = env_request
        if role in REVIEW_ROLES and not is_probe:
            binding_nonce = uuid.uuid4().hex
            trailer = (f"<!-- MMC-REVIEW-BINDING request_id={request_id} "
                       f"produce_request_id={effective_produce_request_id or ''} "
                       f"work_package={effective_work_package or ''} nonce={binding_nonce} -->")
            prompt = prompt.rstrip() + "\n\n" + trailer + "\n"
        elif not is_probe and dispatch_task_id and dispatch_node_id:
            binding_nonce = uuid.uuid4().hex
            trailer = (f"<!-- MMC-GPT-BINDING request_id={request_id} "
                       f"task_id={dispatch_task_id} node_id={dispatch_node_id} "
                       f"nonce={binding_nonce} -->")
            prompt = prompt.rstrip() + "\n\n" + trailer + "\n"
        os.makedirs(args.calls_dir, exist_ok=True)
        events_path = os.path.join(args.calls_dir, f"{request_id}.events.jsonl")
        record_path = os.path.join(args.calls_dir, f"{request_id}.json")
        if args.output:
            args.output = os.path.abspath(args.output)
            os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
        if args.result_path:
            if not args.output:
                print("[FAIL] --result-path needs --output (the payload the runner captures)",
                      file=sys.stderr)
                return 2
            args.result_path = os.path.abspath(args.result_path)
            os.makedirs(os.path.dirname(args.result_path) or ".", exist_ok=True)

        codex_schema = None
        if args.schema:
            # codex forwards --output-schema to the Responses API with strict=true; plain
            # draft-07 is rejected (additionalProperties / all-required). Derive a strict copy.
            codex_schema = os.path.abspath(args.schema)
            if not args.schema_raw:
                try:
                    from schema_for_codex import derive
                    with open(args.schema, encoding="utf-8") as fh:
                        codex_schema = os.path.abspath(
                            os.path.join(args.calls_dir, f"{request_id}.codex-schema.json"))
                        os.makedirs(os.path.dirname(codex_schema), exist_ok=True)
                        with open(codex_schema, "w", encoding="utf-8") as out:
                            json.dump(derive(json.load(fh)), out, ensure_ascii=False, indent=2)
                except Exception as exc:  # noqa: BLE001
                    print(f"[FAIL] cannot derive strict schema: {exc}", file=sys.stderr)
                    return 2
        feed_prompt = len(prompt) > 6000
        cmd = build_codex_cmd(
            codex, cwd, model, effort, args.sandbox,
            resume_thread_id=resume_thread_id,
            output_path=args.output,
            codex_schema=codex_schema,
            ephemeral=is_probe,
            prompt=prompt,
            feed_prompt=feed_prompt,
        )

        head_before = None
        scope_changes = []
        if role == "produce":
            if not args.produce_artifact:
                print("[FAIL] a produce call needs --produce-artifact; a writable call without a "
                      "declared output cannot be scoped", file=sys.stderr)
                return 2
            args.produce_artifact = os.path.abspath(args.produce_artifact)
            if args.sandbox == "danger-full-access":
                print("[FAIL] governed production must use workspace-write, not "
                      "danger-full-access", file=sys.stderr)
                return 2
            if common:
                head_before = common.git_output(cwd, "rev-parse", "HEAD")
                dirty = common.git_output(cwd, "status", "--porcelain")
                if dirty:
                    print("[FAIL] the writable workspace is dirty; commit or stash before a "
                          "produce call so its diff is attributable", file=sys.stderr)
                    return 4
            problem = authority_guard(
                project, role, path=args.produce_artifact, model=model,
                work_package=args.work_package, change=args.change,
                direction_key=args.direction_key, subject=args.subject)
            if problem:
                print(f"[FAIL] {problem}", file=sys.stderr)
                return 2
        elif role in REVIEW_ROLES or role == "plan":
            problem = authority_guard(project, role, model=model)
            if problem:
                print(f"[FAIL] {problem}", file=sys.stderr)
                return 2

        intent_path = None
        intent_lock = None
        intent_obj = None
        if not is_probe and dispatch_task_id and dispatch_node_id:
            try:
                intent_path, intent_lock, intent_obj = claim_dispatch_intent(
                    project,
                    dispatch_task_id,
                    dispatch_intent_key,
                    attempt=dispatch_attempt,
                    resolved_model=model,
                    resolved_effort=effort,
                    request_id=request_id,
                    binding_nonce=binding_nonce,
                    call_record_path=record_path,
                    remote_session_id=resume_thread_id,
                    rollout_path=rollout_before,
                    rollout_offset=rollout_offset,
                    allowed_paths=[args.produce_artifact] if args.produce_artifact else [],
                    rollout_search_timeout=args.reconcile_timeout,
                )
            except DispatchClaimError as exc:
                print(f"[FAIL] dispatch claim blocked ({exc.code}): {exc.message}", file=sys.stderr)
                return 4

        budget_info = None
        reserved = False
        if role in REVIEW_ROLES:
            if not review_budget:
                print("[FAIL] review_budget helper unavailable", file=sys.stderr)
                return 2
            code, budget_info = review_budget.preflight(
                project, args.milestone, role, request_id, args.why_unclosed,
                args.budget_change)
            if code != 0:
                print(f"[FAIL] review budget: {budget_info.get('message')}", file=sys.stderr)
                return 2
            reserved = True
            print(f"[run] review reservation {args.milestone}: "
                  f"{budget_info.get('prior_attempts')}/{budget_info.get('review_calls')} prior "
                  f"calls, {budget_info.get('prior_minutes')}/"
                  f"{budget_info.get('review_minutes')} prior minutes", file=sys.stderr)

        envelope_sha = common.sha256_file(args.envelope) if (common and args.envelope) else None
        artifact_path = (env_info or {}).get("artifact")
        artifact_hash = (env_info or {}).get("version_hash")
        produce_artifact = args.produce_artifact
        if produce_artifact:
            produce_artifact = os.path.abspath(produce_artifact)

        before = quota_snapshot()
        started = time.time()
        started_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        print(f"[run] {request_id} role={role} model={model} effort={effort} sandbox={args.sandbox}"
              f"{' ephemeral(PROBE)' if args.probe or role == 'probe' else ''}", file=sys.stderr)
        print(f"[run] quota before: {before.get('used')}% used "
              f"(tier {before.get('tier')}, source {before.get('source')})", file=sys.stderr)

        if intent_path and intent_lock and intent_obj:
            try:
                intent_obj = update_intent_phase(
                    intent_path,
                    intent_lock,
                    {"phase": "submitting", "submitted_attempt": True},
                    expected_intent_id=intent_obj["intent_id"],
                    expected_request_id=request_id,
                    expected_phases=("claimed",),
                )
            except DispatchClaimError as exc:
                print(f"[FAIL] dispatch phase conflict ({exc.code}): {exc.message}", file=sys.stderr)
                return 4

        _cb_state = {"dispatched": False}

        def _on_started(pid):
            if intent_path and intent_lock and intent_obj:
                try:
                    update_intent_phase(
                        intent_path,
                        intent_lock,
                        {"pid": pid},
                        expected_intent_id=intent_obj["intent_id"],
                        expected_request_id=request_id,
                        expected_phases=("submitting", "dispatched"),
                    )
                except DispatchClaimError:
                    pass

        def _on_thread_id(tid):
            if intent_path and intent_lock and intent_obj and not _cb_state["dispatched"]:
                _cb_state["dispatched"] = True
                try:
                    update_intent_phase(
                        intent_path,
                        intent_lock,
                        {
                            "remote_session_id": tid,
                            "rollout_path": rollout_before or find_rollout(tid),
                            "phase": "dispatched",
                        },
                        expected_intent_id=intent_obj["intent_id"],
                        expected_request_id=request_id,
                        expected_phases=("submitting",),
                    )
                except DispatchClaimError:
                    pass

        info = run(cmd, cwd, prompt, events_path, args.timeout, feed_prompt,
                   on_started=_on_started, on_thread_id=_on_thread_id)
        after = quota_snapshot()
        finished_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        thread_id = info.get("thread_id")

        scope_violation = []
        head_after = None
        if role == "produce" and head_before and common:
            head_after = common.git_output(cwd, "rev-parse", "HEAD")
            changed = set()
            dirty = common.git_output(cwd, "status", "--porcelain") or ""
            for line in dirty.splitlines():
                path = line[3:].strip()
                if " -> " in path:
                    path = path.split(" -> ", 1)[1]
                if path:
                    changed.add(path)
            diff = common.git_output(cwd, "diff", "--name-only",
                                     f"{head_before}..HEAD") or ""
            changed.update(item.strip() for item in diff.splitlines() if item.strip())
            target = os.path.normcase(os.path.abspath(args.produce_artifact))
            is_dir = os.path.isdir(args.produce_artifact) or str(args.produce_artifact).endswith(
                ("/", "\\"))
            target_dir = target.rstrip("\\/")
            for relative in sorted(changed):
                full = os.path.normcase(os.path.abspath(os.path.join(cwd, relative)))
                if full == target:
                    continue
                if is_dir and full.startswith(target_dir + os.sep):
                    continue
                scope_violation.append(relative)

        status = "ok"
        if info["timed_out"]:
            status = "timeout"
        elif info.get("exit_code") not in (0, None):
            status = "failed"
        elif not info.get("usage"):
            status = "incomplete"

        rollout_path_after = None
        resume_thread_mismatch = False
        if not is_probe:
            if resume_thread_id:
                if not thread_id or thread_id != resume_thread_id:
                    resume_thread_mismatch = True
                    if status == "ok":
                        status = "failed"
                    info["stderr_tail"].append(
                        f"resume-thread-mismatch: expected {resume_thread_id}, got {thread_id!r}"
                    )
                else:
                    rollout_path_after = rollout_before
            else:
                rollout_path_after = find_rollout(thread_id)
        actual_model = None
        model_verified = None if is_probe else False
        model_verify_error = None
        if not is_probe and status == "ok":
            ok_m, got_m, err_m = verify_rollout_turn_model(
                rollout_path_after, rollout_offset, model, expected_thread_id=thread_id)
            model_verified = ok_m
            actual_model = got_m
            if not ok_m:
                status = "model-mismatch"
                model_verify_error = err_m
                info["stderr_tail"].append(f"model-mismatch: {err_m}")

        cleanup = None
        if status in ("timeout", "failed", "incomplete", "model-mismatch") and not is_probe:
            if resume_thread_mismatch:
                cleanup = {
                    "thread_id": thread_id,
                    "expected_thread_id": resume_thread_id,
                    "reaped": False,
                    "close_turn_skipped": True,
                    "reason": "resume_thread_mismatch",
                }
            else:
                cleanup = close_turn(thread_id, started, os.path.dirname(os.path.abspath(record_path)))

        # Result capture + contract check (BUG-1 / BUG-3): the reviewer writes nothing,
        # the runner copies the captured payload and validates it before the lead adopts it.
        schema_valid, schema_errors = None, []
        if args.schema and status == "ok":
            captured = args.output
            if not captured or not os.path.isfile(captured):
                schema_valid, schema_errors = False, ["no payload captured; pass --output"]
            else:
                if args.result_path:
                    shutil.copyfile(captured, args.result_path)
                    captured = args.result_path
                try:
                    from validate_result import validate_files
                    _, schema_errors, _ = validate_files(captured, args.schema, args.envelope)
                    schema_valid = not schema_errors
                except Exception as exc:  # noqa: BLE001
                    schema_valid, schema_errors = False, [f"validator error: {exc}"]
            if not schema_valid:
                status = "schema-invalid"

        call_duration = round(time.time() - started, 1)
        if role in REVIEW_ROLES and budget_info:
            total_minutes = round(float(budget_info.get("prior_minutes") or 0)
                                  + call_duration / 60.0, 1)
            over = total_minutes > float(budget_info.get("review_minutes") or 30)
            budget_info["minutes_total"] = total_minutes
            budget_info["minutes_over"] = over
            if over:
                review_budget.note_minutes(
                    project, args.milestone,
                    f"auto: {total_minutes} min > {budget_info.get('review_minutes')} min",
                    minutes=total_minutes)

        delta = None
        if isinstance(before.get("used"), (int, float)) and isinstance(after.get("used"), (int, float)):
            delta = round(after["used"] - before["used"], 1)

        contract = contract_info()
        ledger_path = None
        if not args.no_ledger and quota_mod:
            try:
                delta_text = f"{delta:+.1f}pt" if delta is not None else "delta ?"
                prefix = [f"role={role}"]
                if args.milestone:
                    prefix.append(f"M={args.milestone}")
                if args.work_package:
                    prefix.append(f"WP={args.work_package}")
                note = " ".join(prefix + [f"{request_id} {status} {before.get('used')}->"
                                          f"{after.get('used')}% {delta_text}"])
                note = note.replace("|", "/")
                ledger_path = quota_mod.append_ledger(
                    args.ledger, dict(after, now=finished_iso), note, after.get("tier"))
            except Exception as exc:  # noqa: BLE001
                print(f"[WARN] ledger append failed: {exc}", file=sys.stderr)

        result_hash = None
        if args.result_path and os.path.isfile(args.result_path):
            result_hash = common.sha256_file(args.result_path) if common else None
        produced_hash = None
        if produce_artifact and os.path.isfile(produce_artifact):
            produced_hash = common.sha256_file(produce_artifact) if common else None
        workspace = common.workspace_identity(cwd) if common else None
        caller_workspace = common.workspace_identity(project) if common else None
        iteration = common.iteration_binding(project, cwd=cwd) if common else None
        record = {
            "request_id": request_id,
            "protocol_version": 2,
            "status": status,
            "ephemeral": is_probe,
            "role": role,
            "role_source": role_source,
            "task_owner": task_owner,
            "milestone": args.milestone,
            "work_package": effective_work_package,
            "board_task": dispatch_task_id,
            "board_node": dispatch_node_id,
            "attempt": dispatch_attempt if (dispatch_task_id or args.attempt is not None) else None,
            "intent_key": dispatch_intent_key if (not is_probe and dispatch_task_id and dispatch_node_id) else None,
            "intent_id": intent_obj.get("intent_id") if intent_obj else None,
            "produce_request_id": effective_produce_request_id,
            "binding_nonce": binding_nonce,
            "produce_artifact": produce_artifact,
            "produce_artifact_hash": produced_hash,
            "routing_tier": before.get("tier"),
            "tier_source": "quota" if before.get("tier") else "unavailable",
            "started_at": started_iso,
            "finished_at": finished_iso,
            "duration_s": call_duration,
            "cwd": cwd,
            "model": model,
            "requested_model": requested_model,
            "resolved_model": model,
            "actual_model": actual_model,
            "model_verified": model_verified,
            "effort": effort,
            "sandbox": args.sandbox,
            "permissions": {
                "approval_policy": "never",
                "sandbox": args.sandbox,
                "workspace_scope": cwd,
            },
            "session_reused": session_reused,
            "reuse_supported": True,
            "new_session_reason": new_session_reason,
            "session_key": session_key,
            "session_file": session_file,
            "codex": {"path": codex, "version": codex_version(codex)},
            "contract": contract,
            "workspace": workspace,
            "caller_workspace": caller_workspace,
            "iteration": iteration,
            "thread_id": thread_id,
            "rollout_path": rollout_path_after,
            "rollout_offset": rollout_offset,
            "thread_lock_path": thread_lock_path_used,
            "turn_binding_mode": None if is_probe else (
                "exclusive_lock_single_turn_context"
                if session_reused else "new_rollout_single_turn_context"
            ),
            "events_path": os.path.abspath(events_path),
            "output_path": args.output,
            "result_path": args.result_path if status == "ok" else None,
            "result_sha256": result_hash if status == "ok" else None,
            "envelope_path": os.path.abspath(args.envelope) if args.envelope else None,
            "envelope_sha256": envelope_sha,
            "artifact": artifact_path,
            "artifact_sha256": artifact_hash,
            "evidence_id": (env_info or {}).get("evidence_id") if isinstance(env_info, dict) else None,
            "evidence_sha256": (env_info or {}).get("evidence_sha256") if isinstance(env_info, dict) else None,
            "budget": budget_info,
            "schema_path": os.path.abspath(args.schema) if args.schema else None,
            "codex_schema_path": codex_schema,
            "schema_valid": schema_valid,
            "schema_errors": schema_errors[:20],
            "exit_code": info.get("exit_code") if status != "model-mismatch" else 4,
            "usage": info.get("usage"),
            "final_message": info.get("final_message"),
            "quota_before": before,
            "quota_after": after,
            "quota_delta_pts": delta,
            "quota_ledger": ledger_path,
            "turn_cleanup": cleanup,
            "authority": {
                "head_before": head_before,
                "head_after": head_after,
                "scope_violation": scope_violation,
            },
            "stderr_tail": info.get("stderr_tail")[-3:],
        }
        if role in REVIEW_ROLES and not is_probe and common and status == "ok":
            events_hash = common.sha256_file(events_path) if os.path.isfile(events_path) else None
            raw_message = str(info.get("final_message") or "")
            binding = {
                "review_request_id": request_id,
                "produce_request_id": effective_produce_request_id,
                "work_package": effective_work_package,
                "board_task": dispatch_task_id,
                "board_node": dispatch_node_id,
                "attempt": dispatch_attempt if (dispatch_task_id or args.attempt is not None) else None,
                "schema_valid": schema_valid,
                "artifact": record.get("artifact"),
                "artifact_sha256": record.get("artifact_sha256"),
                "evidence_id": record.get("evidence_id"),
                "evidence_sha256": record.get("evidence_sha256"),
                "envelope_sha256": record.get("envelope_sha256"),
                "result_sha256": record.get("result_sha256"),
                "final_message_sha256": hashlib.sha256(raw_message.encode("utf-8")).hexdigest(),
                "events_sha256": events_hash,
                "rollout_path": record.get("rollout_path"),
                "rollout_offset": rollout_offset,
                "thread_id": record.get("thread_id"),
                "model": model,
                "nonce": binding_nonce,
                "started_at": record.get("started_at"),
                "finished_at": record.get("finished_at"),
            }
            binding["binding_sha256"] = hashlib.sha256(canonical_json(binding).encode("utf-8")).hexdigest()
            binding_path = os.path.join(args.calls_dir, f"{request_id}.binding.json")
            with open(binding_path, "w", encoding="utf-8") as fh:
                json.dump(binding, fh, ensure_ascii=False, indent=2)
            record["runner_binding_path"] = os.path.abspath(binding_path)
            record["runner_binding_sha256"] = binding["binding_sha256"]
        if not is_probe:
            try:
                agent_sessions.update_session(
                    project,
                    "gpt",
                    request_id=request_id,
                    role=role,
                    requested_model=requested_model,
                    resolved_model=model,
                    actual_model=actual_model,
                    model_verified=bool(model_verified),
                    effort=effort,
                    workspace=cwd,
                    session_id=thread_id,
                    session_reused=session_reused,
                    new_session_reason=new_session_reason,
                    status=status,
                    started_at=started_iso,
                    finished_at=finished_iso,
                    summary=info.get("final_message"),
                )
            except Exception as exc:  # noqa: BLE001
                print(f"[WARN] agent_sessions update failed: {exc}", file=sys.stderr)
        with open(record_path, "w", encoding="utf-8") as fh:
            json.dump(record, fh, ensure_ascii=False, indent=2)
        if intent_path and intent_lock and intent_obj:
            final_phase = (
                "recorded"
                if status == "ok"
                else ("interrupted" if status in ("timeout", "incomplete") else "failed")
            )
            intent_updates = {
                "phase": final_phase,
                "rollout_path": rollout_path_after,
                "turn_reaped": bool(cleanup and cleanup.get("reaped")),
                "error_code": status if status != "ok" else None,
                "blocked_reason": ("; ".join(info.get("stderr_tail")[-2:]) if status != "ok" else None),
            }
            try:
                update_intent_phase(
                    intent_path,
                    intent_lock,
                    intent_updates,
                    expected_intent_id=intent_obj["intent_id"],
                    expected_request_id=request_id,
                    expected_phases=("claimed", "submitting", "dispatched", "completed"),
                )
            except DispatchClaimError as exc:
                print(f"[WARN] final intent update skipped ({exc.code}): {exc.message}", file=sys.stderr)
        if reserved and review_budget:
            review_budget.finalize(project, request_id)
        print(json.dumps(record, ensure_ascii=False))
        print(f"[run] {status} in {record['duration_s']}s, thread {thread_id}, "
              f"quota {before.get('used')}->{after.get('used')}% ({delta}), record {record_path}",
              file=sys.stderr)
        if contract["drift"]:
            print(f"[WARN] contract drift: repo is v{contract['current']}, session pinned "
                  f"v{contract['pinned']}; this call used the pinned contract - record the deviation",
                  file=sys.stderr)
        if status == "model-mismatch":
            print(f"[FAIL] model verification failed: {model_verify_error}", file=sys.stderr)
            return 4
        if status == "timeout":
            return 124
        if status == "schema-invalid":
            print(f"[FAIL] result failed schema validation ({len(schema_errors)} problem(s)); "
                  f"see {record_path}", file=sys.stderr)
            return 3
        if scope_violation:
            print("[FAIL] authority: produced path(s) outside the declared work-package output: "
                  + ", ".join(scope_violation[:8]), file=sys.stderr)
            print("       the call record keeps the violation; adoption is refused", file=sys.stderr)
            return 4
        return 0 if status == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())

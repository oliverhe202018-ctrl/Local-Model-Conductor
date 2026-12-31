"""REIMPLEMENTED_FROM_API_CONTRACT (U05) common helpers.

Not original production source; reconstructed from the live API contract.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Tuple


def now() -> float:
    return time.time()


def monotonic() -> float:
    return time.monotonic()


def json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}.{threading.get_ident()}")
    data = json.dumps(obj, ensure_ascii=False, indent=2)
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(data)
        f.flush()
    os.replace(tmp, path)


def read_json(path: Path, default: Any = None) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def append_jsonl(path: Path, obj: Any) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(line + "\n")
    except Exception:
        pass


def port_open(host: str, port: int, timeout: float = 0.35) -> bool:
    if not port:
        return False
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        return s.connect_ex((host, int(port))) == 0
    except OSError:
        return False
    finally:
        try:
            s.close()
        except OSError:
            pass


def http_json(
    method: str,
    url: str,
    body: Optional[Any] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 10.0,
) -> Tuple[int, Any, str]:
    """Small urllib JSON helper. Returns (status, parsed_or_text, error)."""
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json_bytes(body)
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            status = int(r.status)
    except urllib.error.HTTPError as e:
        try:
            raw = e.read()
        except Exception:
            raw = b""
        status = int(e.code)
    except Exception as e:
        return 0, None, str(e)
    text = raw.decode("utf-8", "replace")
    try:
        return status, json.loads(text), ""
    except Exception:
        return status, text, ""


def query_gpu(mock: bool = False) -> Dict[str, Any]:
    if mock:
        return {"used_mib": 0, "free_mib": 16380, "total_mib": 16380, "util_pct": 0}
    try:
        cp = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=memory.used,memory.free,memory.total,utilization.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=3,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        line = (cp.stdout or "").strip().splitlines()[0]
        parts = [p.strip() for p in line.split(",")]
        return {
            "used_mib": int(float(parts[0])),
            "free_mib": int(float(parts[1])),
            "total_mib": int(float(parts[2])),
            "util_pct": int(float(parts[3])),
        }
    except Exception:
        return {"used_mib": 0, "free_mib": 0, "total_mib": 0, "util_pct": 0}


def log_line(prefix: str, message: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        print(f"[{ts}] [{prefix}] {message}", flush=True)
    except Exception:
        pass


class HeartbeatThread(threading.Thread):
    def __init__(self, interval: float, fn, name: str = "heartbeat"):
        super().__init__(name=name, daemon=True)
        self.interval = max(0.2, float(interval))
        self.fn = fn
        self.stop_event = threading.Event()

    def run(self) -> None:
        while not self.stop_event.wait(self.interval):
            try:
                self.fn()
            except Exception:
                pass

    def stop(self) -> None:
        self.stop_event.set()


def pid_alive(pid: int) -> bool:
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not h:
                return False
            code = ctypes.c_ulong()
            ok = ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
            ctypes.windll.kernel32.CloseHandle(h)
            return bool(ok and code.value == STILL_ACTIVE)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))

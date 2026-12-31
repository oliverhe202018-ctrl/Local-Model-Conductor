#!/usr/bin/env python3
"""Isolated test: automatic emergency fallback when the FULL control plane fails to start.

Uses a temporary copy of recovery/ without run_coordinator_v2.py so the
Coordinator start fails deterministically, dummy TCP listeners standing in for
llama-swap (upstream) and the loaded tier, and free isolated ports.
Verifies:
  * ONE_CLICK_START.ps1 falls back to emergency_recover.ps1 and exits 0 with
    EMERGENCY_FALLBACK_ACTIVE when the Coordinator cannot start and 19090 is closed;
  * ensure_base_services.ps1 (watchdog path) does the same and logs it;
  * the emergency gateway answers /health with the watchdog-compatible shape.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
REC = ROOT / "recovery"
PY = sys.executable
PS = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass"]


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Dummy(threading.Thread):
    def __init__(self, port: int):
        super().__init__(daemon=True)
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", port))
        self.sock.listen(16)
        self.stop = False

    def run(self):
        self.sock.settimeout(0.3)
        while not self.stop:
            try:
                c, _ = self.sock.accept()
                c.close()
            except Exception:
                pass

    def close(self):
        self.stop = True
        try:
            self.sock.close()
        except Exception:
            pass


def port_owner(port: int) -> int:
    out = subprocess.run(["netstat", "-ano", "-p", "tcp"], capture_output=True, text=True, errors="replace").stdout
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].upper() == "TCP" and parts[3].upper() == "LISTENING":
            if parts[1].endswith(":" + str(port)):
                return int(parts[4])
    return 0


def wait_port(port: int, timeout: float = 10.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                return True
        except Exception:
            time.sleep(0.2)
    return False


def http_get(url: str, timeout: float = 5.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        return 0, {"error": repr(e)}


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="u052_fallback_"))
    rec = tmp / "rec"
    shutil.copytree(REC, rec, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (rec / "run_coordinator_v2.py").unlink()  # force the full Coordinator start to fail
    api_p, pub_p, int_p, usage_p, up_p, tier_p = (free_port() for _ in range(6))
    d_up, d_tier = Dummy(up_p), Dummy(tier_p)
    d_up.start(); d_tier.start()
    cfg = {
        "service": {"host": "127.0.0.1", "port": api_p, "usage_port": usage_p, "log_dir": str(tmp / "logs")},
        "llm": {
            "gateway_port": up_p, "public_gate_port": pub_p, "gate_port": int_p,
            "swap_api_key": "test-key", "model": "local-coder", "upstream_model": "m",
            "active_tier": "tier_t", "tiers": {"tier_t": {"model": "m", "upstream_port": tier_p}},
        },
    }
    cfg_path = tmp / "cfg.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    res = {}
    gw_pid = 0
    try:
        # ---- 1. ONE_CLICK_START -> coordinator fails -> emergency fallback
        p = subprocess.run(
            PS + ["-File", str(rec / "scripts" / "ONE_CLICK_START.ps1"), "-ProdRoot", str(tmp), "-RecoveryDir", str(rec),
                  "-Config", str(cfg_path), "-Python", PY, "-SkipLlamaSwap", "-SkipUsageApi", "-SkipOpenWebUi", "-WaitSeconds", "8"],
            capture_output=True, text=True, errors="replace", timeout=180,
        )
        out = (p.stdout or "") + "\n" + (p.stderr or "")
        s, h = http_get(f"http://127.0.0.1:{api_p}/health")
        gw_pid = port_owner(api_p)
        res["one_click_fallback"] = {
            "rc": p.returncode,
            "fallback_line": [ln for ln in out.splitlines() if "EMERGENCY_FALLBACK" in ln or "emergency_recover" in ln][:6],
            "health_status": s,
            "mode": h.get("mode"),
            "emergency": h.get("emergency"),
            "watchdog_shape": bool(h.get("ok") and h.get("state") and h.get("tier") and h.get("llm")),
            "gateway_pid": gw_pid,
            "ok": bool(p.returncode == 0 and "EMERGENCY_FALLBACK_ACTIVE" in out and s == 200 and h.get("mode") == "emergency_gateway"),
        }
        # ---- 2. stop emergency gateway, ensure_base_services path (watchdog scope)
        if gw_pid:
            subprocess.run(["taskkill", "/F", "/PID", str(gw_pid)], capture_output=True)
            time.sleep(1.0)
        p2 = subprocess.run(
            PS + ["-File", str(rec / "scripts" / "ensure_base_services.ps1"), "-ProdRoot", str(tmp), "-RecoveryDir", str(rec),
                  "-Config", str(cfg_path), "-Python", PY, "-SkipLlamaSwap", "-SkipUsageApi", "-SkipOpenWebUi", "-WaitSeconds", "8"],
            capture_output=True, text=True, errors="replace", timeout=180,
        )
        out2 = (p2.stdout or "") + "\n" + (p2.stderr or "")
        s2, h2 = http_get(f"http://127.0.0.1:{api_p}/health")
        gw_pid = port_owner(api_p)
        res["ensure_base_services_fallback"] = {
            "rc": p2.returncode,
            "lines": [ln for ln in out2.splitlines() if "EMERGENCY" in ln or "emergency_recover" in ln or "coordinator" in ln][:8],
            "health_status": s2,
            "mode": h2.get("mode"),
            "watchdog_shape": bool(h2.get("ok") and h2.get("state") and h2.get("tier") and h2.get("llm")),
            "ok": bool(p2.returncode == 0 and "EMERGENCY_FALLBACK_ACTIVE" in out2 and s2 == 200 and h2.get("mode") == "emergency_gateway"),
        }
        res["ok"] = bool(res["one_click_fallback"]["ok"] and res["ensure_base_services_fallback"]["ok"])
        print(json.dumps(res, ensure_ascii=False, indent=2))
        (ROOT / "evidence" / "u052_emergency_fallback_isolated.json").write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        return 0 if res["ok"] else 1
    finally:
        if gw_pid:
            subprocess.run(["taskkill", "/F", "/PID", str(gw_pid)], capture_output=True)
        d_up.close(); d_tier.close()
        time.sleep(0.5)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
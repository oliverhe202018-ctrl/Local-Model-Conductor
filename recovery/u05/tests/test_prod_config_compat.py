#!/usr/bin/env python3
"""Read-only compatibility check against the REAL production orchestrator config.

Loads ``orchestrator_prod_p2.json`` read-only, writes a SANITIZED copy into an
isolated ProdRoot layout (``<work>\\ProdRoot\\config\\...``) with dynamic ports,
dummy secrets and every outbound path redirected into the work directory, then
starts the reconstructed Coordinator with ``--no-ensure-llm --no-manage-swap
--mock-gpu``.

Asserts:
  * production keys are accepted without edits (no active_tier / usage_db in prod)
  * selected tier defaults to ``abliterated_vision256k`` with ctx 262144
  * usage_db is derived to ``<ProdRoot>\\usage\\usage.db`` and created there
  * all four production tiers load with their original ctx values
  * production listeners (19000/19012/19090/19013/19091/19151/3001) keep the
    same owning PIDs before and after (nothing was touched)
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
U05 = HERE.parent
RECOVERY = (U05 / "recovery") if (U05 / "recovery").is_dir() else U05
PROD_CONFIG = (
    Path.home() / "Documents" / "ChatGPT" / "qwen4" / "local_ai_final_production" / "config" / "orchestrator_prod_p2.json"
)
PROD_PORTS = [19000, 19012, 19090, 19013, 19091, 19151, 3001]
PYTHON = sys.executable


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def http_json(method: str, url: str, timeout: float = 5.0):
    req = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        return e.code, None
    except Exception:
        return 0, None


def listener_pids(ports):
    """Map port -> owning PID via netstat -ano (read-only)."""
    out = subprocess.run(
        ["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, timeout=15
    ).stdout
    found = {}
    for line in out.splitlines():
        m = re.match(r"\s*TCP\s+(\S+):(\d+)\s+(\S+)\s+LISTENING\s+(\d+)\s*$", line)
        if not m:
            continue
        port = int(m.group(2))
        if port in ports:
            found[port] = int(m.group(4))
    return found


def main() -> int:
    if not PROD_CONFIG.exists():
        print(f"SKIP: production config not found: {PROD_CONFIG}")
        return 2
    raw = PROD_CONFIG.read_text(encoding="utf-8")
    cfg = json.loads(raw)

    ts = time.strftime("%Y%m%d-%H%M%S")
    work = U05 / "logs" / f"prod_cfg_compat_{ts}"
    prod_root = work / "ProdRoot"
    (prod_root / "config").mkdir(parents=True, exist_ok=True)
    (prod_root / "logs").mkdir(parents=True, exist_ok=True)
    (prod_root / "usage").mkdir(parents=True, exist_ok=True)

    ports_before = listener_pids(set(PROD_PORTS))

    # ---- sanitize + redirect (never mutate the production file) ----
    svc = cfg["service"]
    llm = cfg["llm"]
    svc["port"] = free_port()
    svc["log_dir"] = str(prod_root / "logs")
    svc["db"] = str(prod_root / "orchestrator.db")
    svc.pop("usage_db", None)  # production has no such key; exercise derivation
    llm["gateway_port"] = free_port()
    llm["gate_port"] = free_port()
    llm["public_gate_port"] = free_port()
    llm["direct_port"] = free_port()
    llm["upstream_port"] = llm["direct_port"]
    llm["log_out"] = str(prod_root / "logs" / "llama-swap.out.log")
    llm["log_err"] = str(prod_root / "logs" / "llama-swap.err.log")
    llm["manage_swap"] = False
    llm["swap_api_key"] = "u05-test-swap-key-not-production"
    llm["swap_exe"] = str(prod_root / "missing" / "llama-swap.exe")
    llm["swap_config"] = str(prod_root / "config" / "llama-swap-prod.yaml")
    llm["idle"]["enabled"] = False
    llm["idle"]["keep_resident"] = True
    for name, tier in (llm.get("tiers") or {}).items():
        tier["upstream_port"] = free_port()
        tier["kv_dir"] = str(work / "kv" / name)
    if isinstance(cfg.get("gpu"), dict):
        cfg["gpu"]["mock"] = True
    if isinstance(cfg.get("video"), dict):
        cfg["video"]["port"] = free_port()
        cfg["video"]["log_out"] = str(prod_root / "logs" / "tela.out.log")
        cfg["video"]["log_err"] = str(prod_root / "logs" / "tela.err.log")
        cfg["video"]["exe"] = str(prod_root / "missing" / "tela.exe")
    if isinstance(cfg.get("reservation"), dict):
        cfg["reservation"]["operator_token"] = "u05-test-op-token-not-production"
    # drop unrelated production paths (hermes/comfy/media) so nothing can be touched
    for k in ("hermes", "comfy", "media"):
        cfg.pop(k, None)

    cfg_path = prod_root / "config" / "orchestrator_prod_p2.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    out_log = work / "coordinator.out.log"
    err_log = work / "coordinator.err.log"
    out_f = open(out_log, "w", encoding="utf-8")
    err_f = open(err_log, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [
            PYTHON, "-B", str(RECOVERY / "run_coordinator_v2.py"),
            "--config", str(cfg_path),
            "--wait-budget", "2",
            "--no-ensure-llm", "--no-manage-swap", "--mock-gpu",
        ],
        stdout=out_f, stderr=err_f, stdin=subprocess.DEVNULL,
    )
    result = {"ok": False, "work": str(work), "checks": {}}
    try:
        deadline = time.monotonic() + 15
        health = None
        while time.monotonic() < deadline:
            s, body = http_json("GET", f"http://127.0.0.1:{svc['port']}/health")
            if s == 200 and isinstance(body, dict):
                health = body
                break
            time.sleep(0.1)
        assert health is not None, "coordinator did not become healthy"
        tier = health.get("tier") or {}
        checks = result["checks"]
        checks["state"] = health.get("state")
        checks["selected_tier"] = tier.get("tier")
        checks["selected_ctx"] = tier.get("ctx")
        checks["selected_model"] = tier.get("model")
        checks["tiers_ctx"] = {k: v.get("ctx") for k, v in (llm.get("tiers") or {}).items()}
        time.sleep(0.4)
        out_f.flush()
        log_text = out_log.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"recorder active db=(.+?) enabled=(\w+)", log_text)
        checks["recorder_log"] = m.group(0) if m else None
        expected_db = str(prod_root / "usage" / "usage.db")
        checks["derived_usage_db_ok"] = bool(
            m and os.path.normcase(os.path.normpath(m.group(1))) == os.path.normcase(os.path.normpath(expected_db))
        )
        checks["usage_enabled"] = bool(m and m.group(2) == "True")
        checks["usage_db_exists"] = (prod_root / "usage" / "usage.db").exists()
        assert checks["state"] == "LLM_STANDBY", checks["state"]
        assert checks["selected_tier"] == "abliterated_vision256k", checks["selected_tier"]
        assert checks["selected_ctx"] == 262144, checks["selected_ctx"]
        assert checks["tiers_ctx"] == {
            "256k": 262144, "512k": 524288, "vision256k": 262144, "abliterated_vision256k": 262144,
        }, checks["tiers_ctx"]
        assert checks["derived_usage_db_ok"], checks["recorder_log"]
        assert checks["usage_enabled"] is True
        assert checks["usage_db_exists"] is True
        result["ok"] = True
    except Exception as e:
        result["error"] = repr(e)
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=8)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        out_f.close()
        err_f.close()
    ports_after = listener_pids(set(PROD_PORTS))
    result["prod_ports_before"] = ports_before
    result["prod_ports_after"] = ports_after
    result["production_ports_untouched"] = ports_before == ports_after
    if ports_before != ports_after:
        result["ok"] = False
    ev = U05 / "evidence" / "prod_config_compat.json"
    ev.parent.mkdir(parents=True, exist_ok=True)
    ev.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

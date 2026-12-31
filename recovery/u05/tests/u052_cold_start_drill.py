#!/usr/bin/env python3
"""U05.2 drills on the live production host (only the rebuilt control plane is touched).

Drill 1 - independent cold start:
    pause watchdog -> stop ONLY the rebuilt Coordinator (19090/19000/19012) and
    usage_api (19091) -> confirm 19013 llama-swap / 19151 Seppia / 3001 Open WebUI
    keep their PIDs -> run <Prod>\\ONE_CLICK_START.ps1 -NoEnsureLlm -> verify
    health / models / usage / openwebui / one tiny chat -> resume watchdog.

Drill 2 - emergency floor + restore:
    pause watchdog -> stop Coordinator only -> run emergency_recover.ps1 ->
    verify the stateless emergency gateway serves 19090/19000/19012 with a
    watchdog-compatible /health shape and proxies a real chat -> run
    restore_full_control_plane.ps1 -> verify the full Coordinator is back ->
    resume watchdog.

Never touches 19013 / 19151 / 3001.  Writes evidence/u052_cold_start_drill.json.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Tuple

PROD = Path(os.environ["USERPROFILE"]) / "Documents/ChatGPT/qwen4/local_ai_final_production"
REC = PROD / "control_plane_recovery"
EVID = Path(__file__).resolve().parent.parent / "evidence" / "u052_cold_start_drill.json"
PORTS = [19000, 19012, 19090, 19091, 19013, 19151, 3001]
PS = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass"]


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def listeners() -> Dict[int, int]:
    """port -> owning pid for LISTENING TCP sockets (netstat -ano)."""
    out = subprocess.run(["netstat", "-ano", "-p", "tcp"], capture_output=True, text=True, errors="replace").stdout
    res: Dict[int, int] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].upper() == "TCP" and parts[3].upper() == "LISTENING":
            local = parts[1]
            try:
                port = int(local.rsplit(":", 1)[1])
                pid = int(parts[4])
            except Exception:
                continue
            if port in PORTS and port not in res:
                res[port] = pid
    return res


def http_json(method: str, url: str, body: Any = None, timeout: float = 120.0) -> Tuple[int, Any, float]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json", "X-LLM-Client": "u052-drill"}, method=method
    )
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            try:
                obj = json.loads(raw)
            except Exception:
                obj = raw
            return r.status, obj, round(time.monotonic() - t0, 3)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            obj = json.loads(raw)
        except Exception:
            obj = raw
        return e.code, obj, round(time.monotonic() - t0, 3)


def wait_until(pred, timeout_s: float, step: float = 0.5) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(step)
    return bool(pred())


def run_ps(args: List[str], timeout_s: float = 300.0) -> Dict[str, Any]:
    t0 = time.monotonic()
    p = subprocess.run(PS + args, capture_output=True, text=True, errors="replace", timeout=timeout_s)
    return {
        "rc": p.returncode,
        "wall_s": round(time.monotonic() - t0, 2),
        "stdout_tail": (p.stdout or "").strip().splitlines()[-25:],
        "stderr_tail": (p.stderr or "").strip().splitlines()[-8:],
    }


def kill_pid(pid: int) -> None:
    subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, text=True, errors="replace")


def chat_ok() -> Dict[str, Any]:
    body = {
        "model": "local-coder",
        "messages": [{"role": "user", "content": "Reply with the single word PONG."}],
        "max_tokens": 64,
        "temperature": 0,
        "stream": False,
    }
    s, obj, wall = http_json("POST", "http://127.0.0.1:19000/v1/chat/completions", body, timeout=120)
    content = ""
    if isinstance(obj, dict):
        try:
            content = obj["choices"][0]["message"].get("content") or ""
        except Exception:
            content = ""
    return {"status": s, "wall_s": wall, "content": content[:80], "ok": s == 200 and isinstance(obj, dict) and "choices" in obj}


def health_snapshot() -> Dict[str, Any]:
    s, h, _ = http_json("GET", "http://127.0.0.1:19090/health", timeout=10)
    s2, g, _ = http_json("GET", "http://127.0.0.1:19000/gate/health", timeout=10)
    s3, m, _ = http_json("GET", "http://127.0.0.1:19000/v1/models", timeout=10)
    s4, u, _ = http_json("GET", "http://127.0.0.1:19091/usage/health", timeout=10)
    s5, o, _ = http_json("GET", "http://127.0.0.1:3001/health", timeout=10)
    h = h if isinstance(h, dict) else {}
    tier = h.get("tier")
    llm = h.get("llm")
    models = [x.get("id") for x in (m.get("data") or [])] if isinstance(m, dict) else []
    return {
        "api_health_status": s,
        "api_health": {
            "ok": h.get("ok"),
            "state": h.get("state"),
            "mode": h.get("mode"),
            "emergency": h.get("emergency"),
            "tier": (tier.get("tier") if isinstance(tier, dict) else tier),
            "llm": llm,
            "has_watchdog_shape": bool(h.get("ok") and h.get("state") and h.get("tier") and h.get("llm")),
        },
        "gate_health_status": s2,
        "gate_health_ok": bool(isinstance(g, dict) and g.get("ok")),
        "models_status": s3,
        "has_local_coder": "local-coder" in models,
        "usage_status": s4,
        "usage_ok": bool(isinstance(u, dict) and u.get("ok")),
        "usage_rows": (u.get("rows") if isinstance(u, dict) else None),
        "openwebui_status": s5,
        "openwebui_ok": bool(isinstance(o, dict) and o.get("status")),
    }


def watchdog_state() -> Dict[str, Any]:
    p = PROD / "logs" / "watchdog_state.json"
    try:
        s = json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception as e:
        return {"error": repr(e)}
    return {
        "watchdog_running": s.get("watchdog_running"),
        "last_check": s.get("last_check"),
        "maintenance_until": s.get("maintenance_until"),
        "consecutive_recovery_failures": s.get("consecutive_recovery_failures"),
        "recovery_count_today": s.get("recovery_count_today"),
        "services": {
            k: {"healthy": v.get("healthy"), "pid": v.get("pid"), "failures": v.get("failures"), "detail": v.get("detail")}
            for k, v in (s.get("services") or {}).items()
        },
    }


def main() -> int:
    ev: Dict[str, Any] = {"ts": now(), "drills": {}}
    ok_all = True
    before = listeners()
    ev["pre_state"] = {"listeners": before, "ts": now()}
    print("pre listeners:", before)

    # ------------------------------------------------------------ Drill 1: cold start
    d1: Dict[str, Any] = {"steps": {}}
    try:
        r = run_ps(["-File", str(PROD / "watchdog_maintenance.ps1"), "-PauseMinutes", "15"])
        d1["steps"]["pause_watchdog"] = r
        coord_pid = before.get(19090, 0)
        usage_pid = before.get(19091, 0)
        assert coord_pid and usage_pid, "coordinator/usage not listening before drill"
        kill_pid(coord_pid)
        kill_pid(usage_pid)
        closed = wait_until(lambda: all(p not in listeners() for p in (19000, 19012, 19090, 19091)), 20)
        mid = listeners()
        d1["after_stop"] = {
            "killed_pids": {"coordinator": coord_pid, "usage_api": usage_pid},
            "control_plane_closed": closed,
            "listeners": mid,
            "peers_untouched": {
                "19013": mid.get(19013) == before.get(19013),
                "19151": mid.get(19151) == before.get(19151),
                "3001": mid.get(3001) == before.get(3001),
            },
        }
        print("after stop:", d1["after_stop"])
        r = run_ps(["-File", str(PROD / "ONE_CLICK_START.ps1"), "-NoEnsureLlm"], timeout_s=420)
        d1["steps"]["one_click_start"] = r
        print("one_click rc:", r["rc"], "wall:", r["wall_s"])
        hs = health_snapshot()
        chat = chat_ok()
        after = listeners()
        d1["after_start"] = {
            "listeners": after,
            "health": hs,
            "chat": chat,
            "new_pids": {str(p): {"before": before.get(p), "after": after.get(p), "changed": before.get(p) != after.get(p)} for p in PORTS},
            "peers_untouched": {
                "19013": after.get(19013) == before.get(19013),
                "19151": after.get(19151) == before.get(19151),
                "3001": after.get(3001) == before.get(3001),
            },
        }
        d1["ok"] = bool(
            closed
            and all(d1["after_stop"]["peers_untouched"].values())
            and r["rc"] == 0
            and hs["api_health"]["ok"]
            and hs["api_health"]["state"] == "LLM_ACTIVE"
            and hs["api_health"]["tier"] == "abliterated_vision256k"
            and (hs["api_health"]["llm"] or {}).get("loaded") is True
            and not hs["api_health"]["emergency"]
            and hs["gate_health_ok"]
            and hs["has_local_coder"]
            and hs["usage_ok"]
            and hs["openwebui_ok"]
            and chat["ok"]
            and all(d1["after_start"]["peers_untouched"].values())
        )
        print("drill1 ok:", d1["ok"], "health:", hs["api_health"], "chat:", chat)
    except Exception as e:  # noqa: BLE001
        d1["error"] = repr(e)
        d1["ok"] = False
    finally:
        run_ps(["-File", str(PROD / "watchdog_maintenance.ps1"), "-Resume"])
    time.sleep(12)
    d1["watchdog_after_resume"] = watchdog_state()
    ev["drills"]["cold_start"] = d1
    ok_all = ok_all and bool(d1.get("ok"))

    # ------------------------------------------------------------ Drill 2: emergency floor + restore
    d2: Dict[str, Any] = {"steps": {}}
    try:
        r = run_ps(["-File", str(PROD / "watchdog_maintenance.ps1"), "-PauseMinutes", "10"])
        d2["steps"]["pause_watchdog"] = r
        cur = listeners()
        coord_pid = cur.get(19090, 0)
        assert coord_pid, "coordinator not listening before drill 2"
        kill_pid(coord_pid)
        closed = wait_until(lambda: all(p not in listeners() for p in (19000, 19012, 19090)), 20)
        d2["after_stop"] = {"killed_coordinator_pid": coord_pid, "control_plane_closed": closed, "listeners": listeners()}
        print("drill2 after stop:", d2["after_stop"])
        r = run_ps(
            ["-File", str(REC / "scripts" / "emergency_recover.ps1"), "-ProdRoot", str(PROD), "-RecoveryDir", str(REC), "-WaitSeconds", "60"],
            timeout_s=240,
        )
        d2["steps"]["emergency_recover"] = r
        print("emergency_recover rc:", r["rc"], "wall:", r["wall_s"])
        hs = health_snapshot()
        chat = chat_ok()
        after_em = listeners()
        d2["emergency_state"] = {
            "listeners": after_em,
            "health": hs,
            "chat": chat,
            "peers_untouched": {
                "19013": after_em.get(19013) == cur.get(19013),
                "19151": after_em.get(19151) == cur.get(19151),
                "3001": after_em.get(3001) == cur.get(3001),
            },
        }
        em_ok = bool(
            closed
            and r["rc"] == 0
            and hs["api_health"]["mode"] == "emergency_gateway"
            and hs["api_health"]["emergency"] is True
            and hs["api_health"]["has_watchdog_shape"]
            and hs["gate_health_ok"]
            and hs["has_local_coder"]
            and chat["ok"]
            and all(d2["emergency_state"]["peers_untouched"].values())
        )
        print("emergency ok:", em_ok, "health:", hs["api_health"], "chat:", chat)

        r2 = run_ps(
            ["-File", str(REC / "scripts" / "restore_full_control_plane.ps1"), "-ProdRoot", str(PROD), "-RecoveryDir", str(REC), "-WaitSeconds", "120"],
            timeout_s=420,
        )
        d2["steps"]["restore_full_control_plane"] = r2
        hs2 = health_snapshot()
        chat2 = chat_ok()
        after_restore = listeners()
        restored = bool(
            r2["rc"] == 0
            and any("RESTORED_FULL_CONTROL_PLANE" in ln for ln in r2["stdout_tail"])
            and hs2["api_health"]["ok"]
            and hs2["api_health"]["state"] == "LLM_ACTIVE"
            and not hs2["api_health"]["emergency"]
            and hs2["api_health"]["mode"] != "emergency_gateway"
            and hs2["gate_health_ok"]
            and hs2["has_local_coder"]
            and hs2["usage_ok"]
            and hs2["openwebui_ok"]
            and chat2["ok"]
        )
        d2["after_restore"] = {
            "listeners": after_restore,
            "health": hs2,
            "chat": chat2,
            "peers_untouched": {
                "19013": after_restore.get(19013) == cur.get(19013),
                "19151": after_restore.get(19151) == cur.get(19151),
                "3001": after_restore.get(3001) == cur.get(3001),
            },
        }
        d2["ok"] = bool(em_ok and restored and all(d2["after_restore"]["peers_untouched"].values()))
        print("restore ok:", restored, "drill2 ok:", d2["ok"])
    except Exception as e:  # noqa: BLE001
        d2["error"] = repr(e)
        d2["ok"] = False
    finally:
        run_ps(["-File", str(PROD / "watchdog_maintenance.ps1"), "-Resume"])
    time.sleep(15)
    d2["watchdog_after_resume"] = watchdog_state()
    ev["drills"]["emergency_floor"] = d2
    ok_all = ok_all and bool(d2.get("ok"))

    ev["final_listeners"] = listeners()
    ev["final_watchdog"] = watchdog_state()
    wd = ev["final_watchdog"].get("services") or {}
    ev["watchdog_all_healthy"] = bool(wd) and all(v.get("healthy") for v in wd.values())
    ev["ok"] = bool(ok_all and ev["watchdog_all_healthy"])
    EVID.write_text(json.dumps(ev, ensure_ascii=False, indent=2), encoding="utf-8")
    print("RESULT ok=%s evidence=%s" % (ev["ok"], EVID))
    return 0 if ev["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
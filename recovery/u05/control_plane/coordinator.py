"""REIMPLEMENTED_FROM_API_CONTRACT (U05), extended in U05.1.

Not original production source.  U05.1 additions: CUDA sticky-fault recovery,
GPU yield/claim admission mutual exclusion, and model-alias rewrite.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from .common import (
    HeartbeatThread,
    append_jsonl,
    atomic_write_json,
    http_json,
    json_bytes,
    log_line,
    now,
    pid_alive,
    port_open,
    query_gpu,
    read_json,
)
from .gate_v2 import GateV2


STATE_ACTIVE = "LLM_ACTIVE"
STATE_STANDBY = "LLM_STANDBY"
STATE_RELOADING = "LLM_RELOADING"
STATE_PARKING = "LLM_PARKING"
STATE_UNLOADING = "LLM_UNLOADING"
STATE_GPU_IDLE = "GPU_IDLE"


class Coordinator:
    def __init__(
        self,
        config_path: Path,
        *,
        wait_budget_s: float = 20.0,
        no_ensure_llm: bool = False,
        no_manage_swap: bool = False,
        mock_gpu: bool = False,
        host_override: Optional[str] = None,
        port_override: Optional[int] = None,
    ):
        self.config_path = Path(config_path)
        self.config = read_json(self.config_path, {}) or {}
        if not isinstance(self.config, dict) or not self.config:
            raise RuntimeError(f"cannot read config: {self.config_path}")
        self.service_cfg = self.config.get("service") or {}
        self.llm_cfg = self.config.get("llm") or {}
        self.gpu_cfg = self.config.get("gpu") or {}
        self.idle_cfg = dict(self.llm_cfg.get("idle") or {})
        self.res_cfg = self.config.get("reservation") or {}
        self.video_cfg = self.config.get("video") or {}

        self.host = host_override or str(self.service_cfg.get("host") or "127.0.0.1")
        self.port = int(port_override or self.service_cfg.get("port") or 19090)
        self.wait_budget_s = float(wait_budget_s)
        self.no_ensure_llm = bool(no_ensure_llm)
        self.manage_swap = bool(not no_manage_swap and self.llm_cfg.get("manage_swap", True))
        self.mock_gpu = bool(mock_gpu or self.gpu_cfg.get("mock", False))
        self.min_free_for_llm_mb = int(self.gpu_cfg.get("min_free_for_llm_mb") or 0)

        self.gateway_host = "127.0.0.1"
        self.gateway_port = int(self.llm_cfg.get("gateway_port") or 19013)
        self.gate_port = int(self.llm_cfg.get("gate_port") or 19012)
        self.public_gate_port = int(self.llm_cfg.get("public_gate_port") or 19000)
        self.swap_api_key = str(self.llm_cfg.get("swap_api_key") or "")
        # U05.1: allow isolated real-backend tests to inject the production
        # swap key through the child process environment without ever writing
        # it into an isolated config/state/log file on disk.
        env_swap_key = os.environ.get("U05_SWAP_API_KEY")
        if env_swap_key:
            self.swap_api_key = env_swap_key
            self.llm_cfg["swap_api_key"] = env_swap_key
            self.config["llm"] = self.llm_cfg
        self.model_alias = str(self.llm_cfg.get("model") or "local-coder")
        self.upstream_model = str(self.llm_cfg.get("upstream_model") or "")
        self.swap_exe = str(self.llm_cfg.get("swap_exe") or "")
        self.swap_config = str(self.llm_cfg.get("swap_config") or "")
        self.swap_log_out = str(
            self.llm_cfg.get("log_out") or (Path(str(self.service_cfg.get("log_dir") or ".")) / "llama-swap.out.log")
        )
        self.swap_log_err = str(
            self.llm_cfg.get("log_err") or (Path(str(self.service_cfg.get("log_dir") or ".")) / "llama-swap.err.log")
        )
        self.start_timeout_s = float(self.llm_cfg.get("start_timeout_s") or 300.0)
        self.load_timeout_s = float(self.llm_cfg.get("load_timeout_s") or 600.0)
        self.park_timeout_s = float(self.llm_cfg.get("park_timeout_s") or 180.0)
        self.park_settle_s = float(self.llm_cfg.get("park_settle_s") or 5.0)
        self.unload_timeout_s = float(self.llm_cfg.get("unload_timeout_s") or 90.0)
        self.request_timeout_s = float(self.llm_cfg.get("request_timeout_s") or 900.0)
        self.tiers_cfg: Dict[str, Dict[str, Any]] = dict(self.llm_cfg.get("tiers") or {})
        if not self.tiers_cfg:
            raise RuntimeError("config.llm.tiers is empty")

        log_dir_cfg = self.service_cfg.get("log_dir")
        if log_dir_cfg:
            self.log_dir = Path(str(log_dir_cfg))
        else:
            self.log_dir = Path(__file__).resolve().parent.parent / "logs"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        # Existing production orchestrator_prod_p2.json predates service.usage_db;
        # derive the canonical production usage DB from <ProdRoot>\config\<file>.
        default_usage_db = self.config_path.resolve().parent.parent / "usage" / "usage.db"
        if not self.service_cfg.get("usage_db"):
            self.service_cfg["usage_db"] = str(default_usage_db)
            self.config["service"] = self.service_cfg
        self.state_file = Path(
            str(self.service_cfg.get("state_file") or (self.log_dir / "coordinator_state.json"))
        )
        self.requests_log = Path(
            str(self.service_cfg.get("requests_log") or (self.log_dir / "llm_requests.jsonl"))
        )
        self.state_file.parent.mkdir(parents=True, exist_ok=True)

        # Persisted / mutable runtime state
        self._lock = threading.RLock()
        self.op_lock = threading.Lock()
        self.state = STATE_STANDBY
        self.owner = ""
        self.lease_id = ""
        self.reason = "startup"
        self.generation = 0
        self.updated_at = now()
        self.uptime_started = now()
        self.active_since: Optional[float] = None
        self.phase = "IDLE"
        self.selected_tier_key = self._default_tier_key()
        self.loaded_tier_key: Optional[str] = None
        self.ensuring = False
        self.recent_events: List[Dict[str, Any]] = []
        self.jobs = {"cancelled": 0, "completed": 0, "failed": 0}
        self.counters = {
            "requests": 0,
            "loads": 0,
            "unloads": 0,
            "skipped_busy": 0,
            "unload_errors": 0,
            "standby_adopted": 0,
            "manual_loads": 0,
            "manual_unloads": 0,
            "cuda_faults": 0,
            "cuda_recoveries": 0,
            "upstream_down_events": 0,
        }
        self.lifecycle_enabled = bool(self.idle_cfg.get("enabled", True))
        self.lifecycle_auto_load = bool(self.idle_cfg.get("auto_load", True))
        self.lifecycle_keep_resident = bool(self.idle_cfg.get("keep_resident", False))
        self.base_idle_s = float(self.idle_cfg.get("idle_s", 1800.0))
        self.idle_s = self.base_idle_s
        self.tick_s = max(0.05, float(self.idle_cfg.get("tick_s", 2.0)))
        self.min_idle_s = float(self.idle_cfg.get("min_idle_s", 30.0))
        self.max_idle_s = float(self.idle_cfg.get("max_idle_s", 86400.0))
        self.cold_wait_budget_s = float(self.idle_cfg.get("cold_wait_budget_s", 60.0))
        self.park_enabled = bool(self.idle_cfg.get("park", True))
        self.park_settle_s = float(self.idle_cfg.get("park_settle_s", self.park_settle_s))
        self.release_broker_on_unload = bool(self.idle_cfg.get("release_broker", True))
        self.last_unload: Optional[Dict[str, Any]] = None
        self.last_load: Optional[Dict[str, Any]] = None
        self.last_error = ""
        self.last_cuda_fault: Optional[Dict[str, Any]] = None
        self.last_cuda_recovery: Optional[Dict[str, Any]] = None
        # U05.1 admission / unload mutual exclusion:
        #   _unloading        -> an unload (idle / manual / recovery) is running
        #   _admission_closed -> GPU was yielded to another workload (reservation)
        #                        or a CUDA recovery is in progress
        self._unloading = False
        self._admission_closed = False
        self._admission_reason = ""
        self._cuda_lock = threading.Lock()
        self.broker: Optional[Dict[str, Any]] = None
        self.reservation: Optional[Dict[str, Any]] = None
        self.reservation_ttl_s = float(self.res_cfg.get("ttl_s") or 1800.0)
        self.broker_ttl_s = 90.0
        self._gpu_cache: Tuple[float, Dict[str, Any]] = (0.0, {})
        self._swap_proc: Optional[subprocess.Popen] = None
        self._stop_event = threading.Event()
        self._api_server: Optional[ThreadingHTTPServer] = None
        self._api_thread: Optional[threading.Thread] = None
        self._idle_thread: Optional[threading.Thread] = None
        self._heartbeat: Optional[HeartbeatThread] = None
        self._persist_last = 0.0
        self.gate: Optional[GateV2] = None

        self._load_persisted_state()
        self._adopt_initial_runtime_state()
        self._save_state(force=True)

    # ------------------------------------------------------------------ config helpers
    def _default_tier_key(self) -> str:
        active = self.llm_cfg.get("active_tier") or self.llm_cfg.get("default_tier")
        if active and str(active) in self.tiers_cfg:
            return str(active)
        # Preserve the currently deployed production tier when no explicit
        # active_tier is configured, without changing the model or engine.
        if "abliterated_vision256k" in self.tiers_cfg:
            return "abliterated_vision256k"
        if self.upstream_model:
            for k, v in self.tiers_cfg.items():
                if v.get("model") == self.upstream_model:
                    return k
        return next(iter(self.tiers_cfg.keys()))

    def tier_by_key(self, key: str) -> Dict[str, Any]:
        if key not in self.tiers_cfg:
            return {}
        out = dict(self.tiers_cfg[key] or {})
        out["tier"] = key
        return out

    def current_tier(self) -> Dict[str, Any]:
        return self.tier_by_key(self.selected_tier_key)

    def _tier_port(self, key: Optional[str]) -> int:
        if not key:
            return 0
        return int((self.tiers_cfg.get(key) or {}).get("upstream_port") or 0)

    def _tier_loaded(self, key: Optional[str]) -> bool:
        port = self._tier_port(key)
        if not port:
            return False
        # Seppia listens only while the tier is loaded; TCP-open is the same
        # signal used by the production gate/verify path and avoids spawning a
        # health request on every forwarded chat call.
        return port_open("127.0.0.1", port, timeout=0.2)

    def loaded_tier_snapshot(self) -> Dict[str, Any]:
        key = self.loaded_tier_key
        if not key or key not in self.tiers_cfg:
            return {
                "loaded": False,
                "tier": None,
                "label": "",
                "model": "",
                "upstream_port": 0,
                "supports_vision": False,
            }
        t = self.tier_by_key(key)
        return {
            "loaded": bool(self._tier_loaded(key)),
            "tier": key,
            "label": t.get("label", ""),
            "model": t.get("model", ""),
            "upstream_port": int(t.get("upstream_port") or 0),
            "supports_vision": bool(t.get("supports_vision", False)),
        }

    # ------------------------------------------------------------------ persistence
    def _state_payload(self) -> Dict[str, Any]:
        return {
            "version": 1,
            "generation": self.generation,
            "state": self.state,
            "owner": self.owner,
            "lease_id": self.lease_id,
            "reason": self.reason,
            "updated_at": self.updated_at,
            "selected_tier": self.selected_tier_key,
            "loaded_tier": self.loaded_tier_key,
            "lifecycle": {
                "enabled": self.lifecycle_enabled,
                "auto_load": self.lifecycle_auto_load,
                "keep_resident": self.lifecycle_keep_resident,
                "idle_s": self.idle_s,
                "base_idle_s": self.base_idle_s,
            },
            "recent_events": self.recent_events[-50:],
            "jobs": self.jobs,
            "counters": self.counters,
            "last_unload": self.last_unload,
            "last_load": self.last_load,
            "last_error": self.last_error,
            "broker": self.broker,
            "reservation": self.reservation,
        }

    def _save_state(self, force: bool = False) -> None:
        t = now()
        if not force and (t - self._persist_last) < 1.0:
            return
        with self._lock:
            self._persist_last = t
            try:
                atomic_write_json(self.state_file, self._state_payload())
            except Exception:
                pass

    def _load_persisted_state(self) -> None:
        saved = read_json(self.state_file, None)
        if not isinstance(saved, dict):
            return
        self.generation = int(saved.get("generation") or 0)
        if saved.get("selected_tier") in self.tiers_cfg:
            self.selected_tier_key = str(saved["selected_tier"])
        lc = saved.get("lifecycle") or {}
        if isinstance(lc, dict):
            if "enabled" in lc:
                self.lifecycle_enabled = bool(lc.get("enabled"))
            if "auto_load" in lc:
                self.lifecycle_auto_load = bool(lc.get("auto_load"))
            if "keep_resident" in lc:
                self.lifecycle_keep_resident = bool(lc.get("keep_resident"))
            if "idle_s" in lc:
                try:
                    self.idle_s = max(self.min_idle_s, min(self.max_idle_s, float(lc.get("idle_s"))))
                except Exception:
                    pass
            if "base_idle_s" in lc:
                try:
                    self.base_idle_s = float(lc.get("base_idle_s"))
                except Exception:
                    pass
        if isinstance(saved.get("recent_events"), list):
            self.recent_events = saved["recent_events"][-50:]
        if isinstance(saved.get("jobs"), dict):
            self.jobs.update(saved["jobs"])
        if isinstance(saved.get("counters"), dict):
            for k in self.counters:
                if k in saved["counters"]:
                    self.counters[k] = int(saved["counters"][k])
        if isinstance(saved.get("last_unload"), dict):
            self.last_unload = saved["last_unload"]
        if isinstance(saved.get("last_load"), dict):
            self.last_load = saved["last_load"]
        self.last_error = str(saved.get("last_error") or "")
        broker = saved.get("broker")
        if isinstance(broker, dict):
            self.broker = broker
            # A restarted coordinator must not adopt a dead PID's lease as live.
            if broker.get("pid") != os.getpid():
                broker["stale"] = True
                broker["free"] = True
        res = saved.get("reservation")
        if isinstance(res, dict) and res.get("state") == "yielded":
            self.reservation = res

    def _adopt_initial_runtime_state(self) -> None:
        detected: Optional[str] = None
        # Prefer the persisted selected tier when it is actually loaded.
        if self.selected_tier_key and self._tier_loaded(self.selected_tier_key):
            detected = self.selected_tier_key
        if detected is None:
            for key in self.tiers_cfg:
                if self._tier_loaded(key):
                    detected = key
                    break
        if detected:
            self.loaded_tier_key = detected
            self.selected_tier_key = detected
            self.state = STATE_ACTIVE
            self.owner = "llm"
            self.reason = "startup:adopted_loaded_tier"
            self.active_since = now()
            self._broker_acquire()
        else:
            self.loaded_tier_key = None
            self.state = STATE_STANDBY
            self.owner = ""
            self.reason = "startup:standby"
            self.active_since = None
            self.counters["standby_adopted"] = int(self.counters.get("standby_adopted", 0)) + 1
            if self.broker:
                self.broker["free"] = True
        self.updated_at = now()

    # ------------------------------------------------------------------ broker / gpu
    def gpu_info(self) -> Dict[str, Any]:
        t = time.monotonic()
        if t - self._gpu_cache[0] < 0.5 and self._gpu_cache[1]:
            return dict(self._gpu_cache[1])
        g = query_gpu(mock=self.mock_gpu)
        self._gpu_cache = (t, g)
        return dict(g)

    def _broker_acquire(self) -> None:
        t = now()
        if (
            self.broker
            and not self.broker.get("free")
            and not self.broker.get("stale")
            and self.broker.get("pid") == os.getpid()
        ):
            self.broker["heartbeat_at"] = t
            return
        self.broker = {
            "owner": "coordinator",
            "purpose": "llm",
            "pid": os.getpid(),
            "token": secrets.token_hex(16),
            "acquired_at": t,
            "heartbeat_at": t,
            "ttl_s": self.broker_ttl_s,
            "host": socket.gethostname(),
            "free": False,
            "stale": False,
        }

    def _broker_release(self) -> Dict[str, Any]:
        if self.broker:
            self.broker["free"] = True
            self.broker["heartbeat_at"] = now()
        return {"ok": True, "released": True}

    def broker_snapshot(self) -> Optional[Dict[str, Any]]:
        if not self.broker:
            return None
        b = dict(self.broker)
        stale = bool(
            b.get("free")
            or b.get("stale")
            or (now() - float(b.get("heartbeat_at") or 0) > float(b.get("ttl_s") or self.broker_ttl_s))
            or not pid_alive(int(b.get("pid") or 0))
        )
        b["stale"] = stale
        return b

    def _heartbeat_tick(self) -> None:
        if self.broker and not self.broker.get("free"):
            self.broker["heartbeat_at"] = now()
        self._save_state()

    # ------------------------------------------------------------------ events / transitions
    def _transition(self, to_state: str, detail: str, owner: Optional[str] = None) -> None:
        with self._lock:
            from_state = self.state
            self.generation = int(self.generation) + 1
            self.state = to_state
            if owner is not None:
                self.owner = owner
            self.reason = detail
            self.updated_at = now()
            ev = {
                "id": self.generation,
                "ts": self.updated_at,
                "from_state": from_state,
                "to_state": to_state,
                "owner": self.owner,
                "lease_id": self.lease_id,
                "detail": detail,
            }
            self.recent_events.append(ev)
            self.recent_events = self.recent_events[-50:]
        self._save_state(force=True)

    # ------------------------------------------------------------------ reservation
    def _reservation_active(self) -> bool:
        return bool(self.reservation and self.reservation.get("state") in ("yielded", "expired"))

    def reservation_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            res = copy.deepcopy(self.reservation) if self.reservation else None
            if res and now() > float(res.get("expires_at") or 0):
                res["state"] = "expired"
            active = bool(res and res.get("state") in ("yielded", "expired"))
            reason = "no_reservation"
            if active:
                reason = f"gpu_reserved:{res.get('purpose') or 'external'}"
            return {
                "reservation": res,
                "may_load": not active,
                "reason": reason,
                "broker": self.broker_snapshot(),
                "ttl_s": self.reservation_ttl_s,
            }

    # ------------------------------------------------------------------ snapshots
    def lifecycle_snapshot(self) -> Dict[str, Any]:
        t = now()
        inflight = self.gate.inflight_count() if self.gate else 0
        orphans = len(self.gate.orphans()) if self.gate else 0
        active = self.state == STATE_ACTIVE and self.loaded_tier_key is not None
        idle_for = max(0.0, t - self.active_since) if (active and self.active_since) else 0.0
        remaining = None
        blockers: List[Dict[str, Any]] = []
        if not self.lifecycle_enabled:
            blockers.append({"code": "DISABLED"})
        if self.lifecycle_keep_resident:
            blockers.append({"code": "KEEP_RESIDENT"})
        if inflight > 0:
            blockers.append({"code": "INFLIGHT", "inflight": inflight})
        if self._reservation_active():
            blockers.append({"code": "RESERVATION", "reason": "gpu_reserved"})
        if self._unloading:
            blockers.append({"code": "UNLOADING"})
        if self._admission_closed:
            blockers.append({"code": "ADMISSION_CLOSED", "reason": self._admission_reason})
        if active and self.lifecycle_enabled and not self.lifecycle_keep_resident:
            remaining = max(0.0, self.idle_s - idle_for)
            if remaining > 0:
                blockers.append({"code": "NOT_IDLE", "remaining_s": round(remaining, 1)})
        counters = dict(self.counters)
        counters["cold_wait_budget_s"] = self.cold_wait_budget_s
        return {
            "phase": self.phase,
            "state": self.state,
            "standby": self.state != STATE_ACTIVE,
            "enabled": self.lifecycle_enabled,
            "auto_load": self.lifecycle_auto_load,
            "keep_resident": self.lifecycle_keep_resident,
            "idle_s": self.idle_s,
            "base_idle_s": self.base_idle_s,
            "idle_for_s": round(idle_for, 1),
            "remaining_s": round(remaining, 1) if remaining is not None else None,
            "active_requests": inflight,
            "inflight": inflight,
            "gate": {
                "ensuring": bool(self.ensuring),
                "live": inflight,
                "orphans": orphans,
            },
            "video_jobs": {"running": 0, "queued": 0},
            "gpu_owner": "coordinator" if (self.broker and not self.broker.get("free")) else "",
            "gpu_purpose": "llm",
            "loaded": bool(active),
            "blockers": blockers,
            "last_unload": self.last_unload,
            "last_load": self.last_load,
            "last_error": self.last_error,
            "counters": counters,
            "cold_wait_budget_s": self.cold_wait_budget_s,
            "admission": self.admission_snapshot(),
            "last_cuda_fault": self.last_cuda_fault,
            "last_cuda_recovery": self.last_cuda_recovery,
        }

    def health_payload(self) -> Dict[str, Any]:
        gate_stats = self.gate.stats_snapshot() if self.gate else {}
        gate_ok = self.gate is not None
        gpu = self.gpu_info()
        return {
            "ok": True,
            "state": self.state,
            "owner": self.owner,
            "lease_id": self.lease_id,
            "reason": self.reason,
            "generation": self.generation,
            "updated_at": self.updated_at,
            "uptime_s": round(max(0.0, now() - self.uptime_started), 1),
            "gpu": gpu,
            "llm": {
                "adapter": "llama_swap",
                "loaded": bool(self.state == STATE_ACTIVE and self.loaded_tier_key),
                "gateway_ready": bool(port_open(self.gateway_host, self.gateway_port)),
                "inflight": self.gate.inflight_count() if self.gate else 0,
            },
            "video": self._video_status(),
            "jobs": dict(self.jobs),
            "recent_events": list(self.recent_events[-12:]),
            "reservation": self.reservation_snapshot(),
            "admission": self.admission_snapshot(),
            "cuda": {
                "faults": int(self.counters.get("cuda_faults", 0)),
                "recoveries": int(self.counters.get("cuda_recoveries", 0)),
                "last_fault": self.last_cuda_fault,
                "last_recovery": self.last_cuda_recovery,
            },
            "broker_token_held": bool(self.broker and not self.broker.get("free")),
            "tier": self.current_tier(),
            "loaded_tier": self.loaded_tier_snapshot(),
            "services": {
                "coordinator": {"ok": True, "port": self.port},
                "gate": {
                    "ok": gate_ok,
                    "public_port": self.public_gate_port,
                    "internal_port": self.gate_port,
                    "stats": gate_stats,
                },
                "llama_swap": {
                    "ok": bool(port_open(self.gateway_host, self.gateway_port)),
                    "port": self.gateway_port,
                },
            },
            "lifecycle": self.lifecycle_snapshot(),
        }

    def _video_status(self) -> Dict[str, Any]:
        port = int(self.video_cfg.get("port") or 8296)
        is_open = port_open("127.0.0.1", port, timeout=0.15)
        if not is_open:
            return {
                "ready": False,
                "port": port,
                "health": {"ok": False, "status": 0, "body": {"error": "port closed"}},
            }
        status, body, err = http_json("GET", f"http://127.0.0.1:{port}/health", timeout=1.0)
        return {
            "ready": status == 200,
            "port": port,
            "health": {"ok": status == 200, "status": status, "body": body or err},
        }

    # ------------------------------------------------------------------ gateway / llama-swap
    def _ensure_gateway(self) -> bool:
        if port_open(self.gateway_host, self.gateway_port):
            return True
        if not self.manage_swap:
            self.last_error = f"llama-swap gateway port {self.gateway_port} closed (external management)"
            return False
        if not self.swap_exe or not self.swap_config:
            self.last_error = "llama-swap swap_exe/swap_config missing"
            return False
        if not Path(self.swap_exe).exists() or not Path(self.swap_config).exists():
            self.last_error = "llama-swap exe/config file missing"
            return False
        try:
            Path(self.swap_log_out).parent.mkdir(parents=True, exist_ok=True)
            Path(self.swap_log_err).parent.mkdir(parents=True, exist_ok=True)
            out = open(self.swap_log_out, "ab", buffering=0)
            err = open(self.swap_log_err, "ab", buffering=0)
            flags = 0
            if os.name == "nt":
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
                    subprocess, "CREATE_NEW_PROCESS_GROUP", 0
                )
            self._swap_proc = subprocess.Popen(
                [self.swap_exe, "-config", self.swap_config, "-listen", f"127.0.0.1:{self.gateway_port}"],
                stdout=out,
                stderr=err,
                stdin=subprocess.DEVNULL,
                cwd=str(Path(self.swap_exe).parent),
                creationflags=flags,
            )
            deadline = time.monotonic() + min(self.start_timeout_s, 30.0)
            while time.monotonic() < deadline:
                if port_open(self.gateway_host, self.gateway_port):
                    return True
                if self._swap_proc.poll() is not None:
                    self.last_error = f"llama-swap exited code={self._swap_proc.returncode}"
                    return False
                time.sleep(0.25)
            self.last_error = "llama-swap gateway start timeout"
            return False
        except Exception as e:
            self.last_error = f"llama-swap start error: {e}"
            return False

    def _gateway_headers(self) -> Dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self.swap_api_key:
            h["Authorization"] = f"Bearer {self.swap_api_key}"
            h["x-api-key"] = self.swap_api_key
        return h

    # ------------------------------------------------------------------ idle config
    def set_idle(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with self._lock:
            if "enabled" in body:
                self.lifecycle_enabled = bool(body["enabled"])
            if "keep_resident" in body:
                self.lifecycle_keep_resident = bool(body["keep_resident"])
            if "idle_s" in body:
                try:
                    v = float(body["idle_s"])
                except (TypeError, ValueError):
                    return 400, {"ok": False, "error": "invalid idle_s"}
                self.idle_s = max(self.min_idle_s, min(self.max_idle_s, v))
            self.reason = "idle_config"
            self.updated_at = now()
        self._save_state(force=True)
        return 200, {"ok": True, "lifecycle": self.lifecycle_snapshot()}

    # ------------------------------------------------------------------ load / unload
    def admission_snapshot(self) -> Dict[str, Any]:
        return {
            "open": bool(not self._admission_closed and not self._unloading),
            "unloading": bool(self._unloading),
            "admission_closed": bool(self._admission_closed),
            "reason": self._admission_reason,
            "phase": self.phase,
        }

    def _reopen_admission(self) -> None:
        with self._lock:
            self._admission_closed = False
            self._admission_reason = ""

    def gate_ensure_for_request(self, wait_budget: float) -> Tuple[bool, str, str]:
        # Mutual exclusion: while a model unload / GPU yield / CUDA recovery is
        # in progress no new chat request may be admitted (503, never forwarded
        # to an engine that is being torn down).
        if self._admission_closed:
            if self._reservation_active():
                purpose = (self.reservation or {}).get("purpose") or "external"
                return False, "reserved", f"GPU reserved for {purpose}; LLM load blocked"
            return False, "unloading", self._admission_reason or "LLM admission temporarily closed"
        if self._unloading or self.phase in ("PARKING", "UNLOADING"):
            return False, "unloading", "LLM is being unloaded; new requests are not admitted"
        if self._reservation_active():
            purpose = (self.reservation or {}).get("purpose") or "external"
            return False, "reserved", f"GPU reserved for {purpose}; LLM load blocked"
        video_port = int(self.video_cfg.get("port") or 8296)
        if port_open("127.0.0.1", video_port, timeout=0.15):
            return False, "busy", f"GPU busy with video job on port {video_port}"
        if self.state == STATE_ACTIVE and self.loaded_tier_key and self._tier_loaded(self.loaded_tier_key):
            return True, "", ""
        if not self.lifecycle_auto_load:
            return False, "loading", "LLM is in standby and auto_load is disabled"
        ok, _ = self.load_llm(
            reason="gate_request",
            timeout=float(wait_budget),
            manual=False,
            trigger="gate",
        )
        if ok:
            return True, "", ""
        return False, "loading", self.last_error or "LLM did not become ready within wait budget"

    def load_llm(
        self,
        *,
        reason: str = "manual",
        timeout: Optional[float] = None,
        manual: bool = True,
        trigger: str = "manual",
        force_reload: bool = False,
    ) -> Tuple[bool, Dict[str, Any]]:
        timeout_s = float(timeout or self.load_timeout_s)
        acquired = self.op_lock.acquire(timeout=max(0.05, timeout_s))
        if not acquired:
            return False, {
                "ok": False,
                "error": "load_in_progress_timeout",
                "detail": "timed out waiting for another load/unload operation",
            }
        try:
            return self._load_llm_locked(
                reason=reason, timeout=timeout_s, manual=manual, trigger=trigger, force_reload=force_reload
            )
        finally:
            self.op_lock.release()

    def _load_llm_locked(
        self,
        *,
        reason: str,
        timeout: float,
        manual: bool,
        trigger: str,
        force_reload: bool = False,
    ) -> Tuple[bool, Dict[str, Any]]:
        if self._reservation_active():
            return False, {
                "ok": False,
                "error": "gpu_reserved",
                "reservation": self.reservation_snapshot(),
            }
        if (
            not force_reload
            and self.state == STATE_ACTIVE
            and self.loaded_tier_key
            and self._tier_loaded(self.loaded_tier_key)
        ):
            return True, {
                "ok": True,
                "already_active": True,
                "load_s": 0.0,
                "gpu": self.gpu_info(),
                "lifecycle": self.lifecycle_snapshot(),
            }
        tier_key = self.selected_tier_key
        tier = self.tier_by_key(tier_key)
        if not tier:
            return False, {"ok": False, "error": "tier_not_found", "tier": tier_key}
        if manual and self.gate and self.gate.inflight_count() > 0:
            self.counters["skipped_busy"] = int(self.counters.get("skipped_busy", 0)) + 1
            return False, {
                "ok": False,
                "error": "inflight_requests",
                "inflight": self.gate.inflight_count(),
            }

        t0 = time.monotonic()
        self.ensuring = True
        self.phase = "LOADING"
        self.last_error = ""
        # U06 fix: unload parks llama-swap admission with POST /api/models/pause.
        # A later load must resume admission before the trigger chat, otherwise
        # llama-swap answers 503 ("inference paused") and the load fails (502).
        # Best effort: an older llama-swap without the endpoint simply 404s.
        try:
            http_json(
                "POST",
                f"http://{self.gateway_host}:{self.gateway_port}/api/models/resume",
                body={},
                headers=self._gateway_headers(),
                timeout=5.0,
            )
        except Exception:
            pass
        self._transition(STATE_RELOADING, "ensure_llm" if trigger == "gate" else f"load:{reason}")
        result: Dict[str, Any]
        try:
            if not self._ensure_gateway():
                raise RuntimeError(self.last_error or "gateway unavailable")
            self._broker_acquire()
            payload = {
                "model": tier.get("model") or self.upstream_model or self.model_alias,
                "messages": [{"role": "user", "content": "Reply with OK."}],
                "max_tokens": 1,
                "temperature": 0,
                "stream": False,
            }
            status, obj, err = http_json(
                "POST",
                f"http://{self.gateway_host}:{self.gateway_port}/v1/chat/completions",
                body=payload,
                headers=self._gateway_headers(),
                timeout=max(1.0, timeout),
            )
            if status != 200 or not isinstance(obj, dict):
                msg = err or (obj.get("error") if isinstance(obj, dict) else str(obj))
                raise RuntimeError(f"load chat failed status={status} {msg}")
            response_id = str(obj.get("id") or "")
            ready_t0 = time.monotonic()
            while not self._tier_loaded(tier_key):
                if time.monotonic() - t0 > timeout:
                    raise RuntimeError(f"tier port {tier.get('upstream_port')} did not open in {timeout}s")
                time.sleep(0.1)
            ready_after_s = time.monotonic() - ready_t0
            gpu = self.gpu_info()
            load_s = time.monotonic() - t0
            self.loaded_tier_key = tier_key
            self.active_since = now()
            self.counters["loads"] = int(self.counters.get("loads", 0)) + 1
            if manual:
                self.counters["manual_loads"] = int(self.counters.get("manual_loads", 0)) + 1
            result = {
                "ok": True,
                "load_s": round(load_s, 3),
                "gpu": gpu,
                "info": {
                    "ok": True,
                    "load_s": round(load_s, 3),
                    "ready_after_s": round(ready_after_s, 3),
                    "gpu": gpu,
                    "response_id": response_id,
                },
            }
            self.last_load = {
                "at": now(),
                "detail": {"reason": reason, "result": copy.deepcopy(result)},
            }
            self.phase = "IDLE"
            self._transition(STATE_ACTIVE, "ensure_llm:ready" if trigger == "gate" else f"load:{reason}", owner="llm")
            out = dict(result)
            out["lifecycle"] = self.lifecycle_snapshot()
            return True, out
        except Exception as e:
            self.last_error = str(e)
            self.phase = "IDLE"
            self.loaded_tier_key = None
            self.active_since = None
            if self.broker:
                self.broker["free"] = True
            self._transition(STATE_STANDBY, f"load_error:{str(e)[:160]}", owner="")
            return False, {
                "ok": False,
                "error": "load_failed",
                "detail": str(e),
                "gpu": self.gpu_info(),
                "lifecycle": self.lifecycle_snapshot(),
            }
        finally:
            self.ensuring = False
            self._save_state(force=True)

    def unload_llm(
        self,
        *,
        reason: str = "manual",
        manual: bool = False,
        force: bool = False,
        internal: bool = False,
    ) -> Tuple[int, Dict[str, Any]]:
        acquired = self.op_lock.acquire(timeout=max(1.0, self.unload_timeout_s + self.park_timeout_s))
        if not acquired:
            return 409, {"ok": False, "error": "operation_in_progress"}
        # Close new-request admission immediately after taking op_lock.  The
        # old placement inside _unload_llm_locked left a window between the
        # inflight check and the PARKING transition where a new chat request
        # could still be admitted while the unload was starting.
        with self._lock:
            self._unloading = True
        try:
            return self._unload_llm_locked(reason=reason, manual=manual, force=force, internal=internal)
        finally:
            with self._lock:
                self._unloading = False
            self.op_lock.release()

    def _unload_llm_locked(
        self, *, reason: str, manual: bool, force: bool, internal: bool
    ) -> Tuple[int, Dict[str, Any]]:
        if self._reservation_active() and not force:
            return 409, {
                "ok": False,
                "error": "gpu_reserved",
                "reservation": self.reservation_snapshot(),
            }
        inflight = self.gate.inflight_count() if self.gate else 0
        if inflight > 0 and not internal:
            self.counters["skipped_busy"] = int(self.counters.get("skipped_busy", 0)) + 1
            return 409, {"ok": False, "error": "inflight_requests", "inflight": inflight}
        if (
            manual
            and not force
            and (not self.lifecycle_enabled or self.lifecycle_keep_resident)
        ):
            return 409, {
                "ok": False,
                "error": "idle_lifecycle_blocked",
                "blockers": self.lifecycle_snapshot().get("blockers", []),
            }
        if self.state == STATE_STANDBY and not self.loaded_tier_key:
            return 200, {
                "ok": True,
                "already_standby": True,
                "wall_s": 0.0,
                "state": STATE_STANDBY,
                "steps": [],
                "gpu": self.gpu_info(),
                "broker": {"ok": True, "released": True},
                "park_reuse": "none",
                "unload": {"ok": True, "wall_s": 0.0, "state": STATE_STANDBY},
                "lifecycle": self.lifecycle_snapshot(),
            }

        wall_t0 = time.monotonic()
        steps: List[Dict[str, Any]] = []
        tier_key = self.loaded_tier_key or self.selected_tier_key
        tier = self.tier_by_key(tier_key)
        tier_port = int(tier.get("upstream_port") or 0)
        model_id = str(tier.get("model") or self.upstream_model or self.model_alias)
        gpu_before = self.gpu_info()
        detail = f"idle:{reason}" if not manual else f"manual_unload:{reason}"
        self.phase = "PARKING"
        self._transition(STATE_PARKING, detail)
        try:
            # 1. park: pause llama-swap admission and wait the configured settle time.
            park_t0 = time.monotonic()
            if self.park_enabled:
                try:
                    http_json(
                        "POST",
                        f"http://{self.gateway_host}:{self.gateway_port}/api/models/pause",
                        body={},
                        headers=self._gateway_headers(),
                        timeout=min(5.0, max(1.0, self.park_timeout_s)),
                    )
                except Exception:
                    pass
                settle = max(0.0, min(self.park_settle_s, self.park_timeout_s))
                if settle:
                    time.sleep(settle)
            steps.append(
                {
                    "step": "park",
                    "wall_s": round(time.monotonic() - park_t0, 3),
                    "ok": True,
                    "reuse": "none",
                }
            )

            # 2. unload via llama-swap admin endpoint; fallback endpoint shapes.
            self.phase = "UNLOADING"
            self._transition(STATE_UNLOADING, detail)
            unload_t0 = time.monotonic()
            unload_ok = self._request_unload(model_id, tier_port)
            unload_wall = time.monotonic() - unload_t0
            steps.append({"step": "unload", "wall_s": round(unload_wall, 3), "ok": bool(unload_ok)})

            # 3. verify port closure + GPU headroom.
            still_loaded = port_open("127.0.0.1", tier_port) if tier_port else False
            gpu_after = self.gpu_info()
            vram_ok = int(gpu_after.get("free_mib") or 0) >= self.min_free_for_llm_mb
            verify = {
                "step": "verify",
                "still_loaded": bool(still_loaded),
                "port_open": bool(still_loaded),
                "port": tier_port,
                "free_mib": gpu_after.get("free_mib"),
                "used_before_mib": gpu_before.get("used_mib"),
                "used_after_mib": gpu_after.get("used_mib"),
                "vram_ok": bool(vram_ok),
                "min_free_mib": self.min_free_for_llm_mb,
            }
            steps.append(verify)

            # 4. release GPU broker.
            broker_result = (
                self._broker_release() if self.release_broker_on_unload else {"ok": True, "released": False}
            )
            steps.append({"step": "broker_release", "result": broker_result})

            wall_s = time.monotonic() - wall_t0
            ok = bool(unload_ok and not still_loaded and vram_ok)
            if not ok:
                self.counters["unload_errors"] = int(self.counters.get("unload_errors", 0)) + 1
                self.last_error = (
                    f"unload verify failed unload_ok={unload_ok} still_loaded={still_loaded} vram_ok={vram_ok}"
                )
                self.phase = "IDLE"
                # If still loaded, remain ACTIVE; otherwise standby.
                if still_loaded:
                    self._transition(STATE_ACTIVE, f"unload_failed:{reason}", owner="llm")
                else:
                    self.loaded_tier_key = None
                    self.active_since = None
                    self._transition(STATE_STANDBY, detail, owner="")
                return 500, {
                    "ok": False,
                    "wall_s": round(wall_s, 3),
                    "state": self.state,
                    "steps": steps,
                    "gpu": gpu_after,
                    "broker": broker_result,
                    "error": self.last_error,
                }

            self.loaded_tier_key = None
            self.active_since = None
            self.counters["unloads"] = int(self.counters.get("unloads", 0)) + 1
            if manual:
                self.counters["manual_unloads"] = int(self.counters.get("manual_unloads", 0)) + 1
            result = {
                "ok": True,
                "wall_s": round(wall_s, 3),
                "state": STATE_STANDBY,
                "steps": steps,
                "gpu": gpu_after,
                "broker": broker_result,
                "park_reuse": "none",
                "unload": {"ok": True, "wall_s": round(unload_wall, 3), "state": STATE_STANDBY},
            }
            self.last_unload = {
                "at": now(),
                "ok": True,
                "reason": reason,
                "state": STATE_STANDBY,
                "wall_s": round(wall_s, 3),
                "steps": copy.deepcopy(steps),
                "gpu": gpu_after,
                "broker": broker_result,
                "park_reuse": "none",
            }
            self.last_error = ""
            self.phase = "IDLE"
            self._transition(STATE_STANDBY, detail, owner="")
            out = dict(result)
            out["lifecycle"] = self.lifecycle_snapshot()
            return 200, out
        except Exception as e:
            self.phase = "IDLE"
            self.counters["unload_errors"] = int(self.counters.get("unload_errors", 0)) + 1
            self.last_error = str(e)
            self._transition(STATE_ACTIVE if self.loaded_tier_key else STATE_STANDBY, f"unload_error:{e}", owner="llm" if self.loaded_tier_key else "")
            return 500, {"ok": False, "error": str(e), "state": self.state, "steps": steps}
        finally:
            self._save_state(force=True)

    def _request_unload(self, model_id: str, tier_port: int) -> bool:
        base = f"http://{self.gateway_host}:{self.gateway_port}"
        headers = self._gateway_headers()
        attempts = [
            ("POST", f"{base}/unload", {"model": model_id}),
            ("POST", f"{base}/api/models/unload/{model_id}", None),
            ("POST", f"{base}/api/models/unload?model={model_id}", None),
        ]
        for method, url, body in attempts:
            status, _, _ = http_json(method, url, body=body, headers=headers, timeout=15.0)
            if 200 <= status < 300:
                deadline = time.monotonic() + max(0.5, min(self.unload_timeout_s, 15.0))
                while time.monotonic() < deadline:
                    if not tier_port or not port_open("127.0.0.1", tier_port):
                        return True
                    time.sleep(0.15)
                return not (tier_port and port_open("127.0.0.1", tier_port))
        # If llama-swap is absent or returned 404 but the tier port already closed,
        # treat the unload as successful.
        return not (tier_port and port_open("127.0.0.1", tier_port))

    # ------------------------------------------------------------------ tier API
    def tier_payload(self) -> Dict[str, Any]:
        t = self.current_tier()
        kv_dir = str(t.get("kv_dir") or "")
        budget = str(t.get("kv_disk_budget") or "")
        need_gib = float(t.get("max_slot_file_gib") or 0.0)
        free_gib = None
        volume = ""
        if kv_dir:
            try:
                p = Path(kv_dir)
                probe = p
                while not probe.exists() and probe.parent != probe:
                    probe = probe.parent
                du = shutil.disk_usage(str(probe))
                free_gib = round(du.free / (1024**3), 2)
                volume = probe.drive or ""
            except Exception:
                free_gib = None
        disk = {
            "ok": bool(free_gib is not None and free_gib >= need_gib),
            "blocking": False,
            "provisioned": bool(kv_dir),
            "tier": self.selected_tier_key,
            "kv_dir": kv_dir,
            "budget": budget,
            "need_gib": need_gib,
            "free_gib": free_gib,
            "volume": volume,
        }
        return {
            "ok": True,
            "tier": t,
            "tiers": list(self.tiers_cfg.keys()),
            "disk": disk,
        }

    def set_tier(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        key = str(body.get("tier") or "")
        if key not in self.tiers_cfg:
            return 400, {"ok": False, "error": "unknown_tier", "tier": key, "tiers": list(self.tiers_cfg.keys())}
        if key == self.selected_tier_key:
            return 200, {"ok": True, "tier": self.current_tier(), "already_selected": True, "tier_payload": self.tier_payload()}
        if self.gate and self.gate.inflight_count() > 0:
            return 409, {"ok": False, "error": "inflight_requests", "inflight": self.gate.inflight_count()}
        old = self.selected_tier_key
        was_active = self.state == STATE_ACTIVE and self.loaded_tier_key is not None
        if was_active:
            code, res = self.unload_llm(reason=f"tier_switch:{old}->{key}", manual=True, force=True, internal=True)
            if code != 200 or not res.get("ok"):
                return 500, {"ok": False, "error": "unload_before_tier_switch_failed", "detail": res}
        self.selected_tier_key = key
        self._save_state(force=True)
        if was_active:
            ok, res = self.load_llm(reason=f"tier_switch:{key}", manual=True, trigger="manual")
            if not ok:
                # Roll back selection and best-effort reload of the previous tier.
                self.selected_tier_key = old
                self._save_state(force=True)
                rb_ok, rb_res = self.load_llm(reason=f"tier_rollback:{old}", manual=True, trigger="manual")
                return 502, {
                    "ok": False,
                    "error": "tier_load_failed",
                    "detail": res,
                    "rollback": {"tier": old, "ok": rb_ok, "detail": rb_res},
                }
            return 200, {"ok": True, "tier": self.current_tier(), "result": res}
        return 200, {"ok": True, "tier": self.current_tier(), "standby": True}

    # ------------------------------------------------------------------ GPU reservation API
    def yield_gpu(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        purpose = str(body.get("purpose") or "video")
        reason = str(body.get("reason") or "gpu_yield")
        if self._reservation_active():
            return 409, {"ok": False, "error": "reservation_exists", "reservation": self.reservation_snapshot()}
        t0 = time.monotonic()
        # Mutual exclusion: close request admission BEFORE draining so no new
        # chat request can enter while we drain + unload.
        with self._lock:
            self._admission_closed = True
            self._admission_reason = f"gpu_yield:{purpose}"
        # Drain in-flight requests before unloading.
        deadline = time.monotonic() + float(self.res_cfg.get("drain_cap_s") or 300.0)
        while self.gate and self.gate.inflight_count() > 0 and time.monotonic() < deadline:
            time.sleep(0.1)
        inflight_left = self.gate.inflight_count() if self.gate else 0
        if inflight_left > 0:
            self._reopen_admission()
            return 409, {
                "ok": False,
                "error": "inflight_requests_active",
                "inflight_left": inflight_left,
            }
        if self.state != STATE_STANDBY:
            code, res = self.unload_llm(reason=f"yield:{purpose}", manual=False, force=True, internal=True)
            if code != 200 or not res.get("ok"):
                self._reopen_admission()
                return 500, {"ok": False, "error": "unload_for_yield_failed", "detail": res}
        token = secrets.token_hex(16)
        rid = secrets.token_hex(8)
        t = now()
        res = {
            "token": token,
            "rid": rid,
            "purpose": purpose,
            "reason": reason,
            "owner": "coordinator",
            "created_at": t,
            "expires_at": t + self.reservation_ttl_s,
            "state": "yielded",
            "claimed": False,
        }
        with self._lock:
            self.reservation = res
            self.owner = ""
        self._broker_release()
        self._transition(STATE_GPU_IDLE, f"yield:{purpose}", owner="")
        wall_s = time.monotonic() - t0
        return 200, {
            "ok": True,
            "wall_s": round(wall_s, 3),
            "reservation_token": token,
            "reservation_rid": rid,
            "inflight_drained": True,
            "inflight_left": 0,
            "reservation": self.reservation_snapshot(),
        }

    def claim_gpu(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        token = str(body.get("token") or "")
        rid = str(body.get("rid") or "")
        owner = str(body.get("owner") or "coordinator")
        purpose = str(body.get("purpose") or "claim")
        with self._lock:
            res = self.reservation
            if not res or res.get("state") not in ("yielded", "expired"):
                return 409, {"ok": False, "error": "no_active_reservation", "reservation": self.reservation_snapshot()}
            if token != res.get("token") or rid != res.get("rid"):
                return 403, {"ok": False, "error": "reservation_token_mismatch"}
            res["claimed"] = True
            res["state"] = "claimed"
            res["claimed_at"] = now()
            res["claimed_by"] = owner
            claimed_view = copy.deepcopy(res)
            self.reservation = None
        self._reopen_admission()
        if self.state == STATE_GPU_IDLE:
            self._transition(STATE_STANDBY, f"claim:{purpose}", owner="")
        self._save_state(force=True)
        return 200, {
            "ok": True,
            "reservation": claimed_view,
            "reservation_snapshot": self.reservation_snapshot(),
        }

    def force_release_gpu(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        if body.get("confirm") != "FORCE_RELEASE":
            return 400, {"ok": False, "error": "confirm_required"}
        expected = str(self.res_cfg.get("operator_token") or "")
        supplied = str(body.get("operator_token") or "")
        if expected and not secrets.compare_digest(expected, supplied):
            return 403, {"ok": False, "error": "invalid_operator_token"}
        reason = str(body.get("reason") or "force_release")
        with self._lock:
            existed = self.reservation is not None
            self.reservation = None
        self._reopen_admission()
        if self.state == STATE_GPU_IDLE:
            self._transition(STATE_STANDBY, f"force_release:{reason}", owner="")
        self._save_state(force=True)
        return 200, {
            "ok": True,
            "released": bool(existed),
            "reason": reason,
            "reservation": self.reservation_snapshot(),
        }

    # ------------------------------------------------------------------ CUDA fault / self-heal
    def begin_cuda_fault(self, signature: str, rid: str = "") -> Dict[str, Any]:
        """Fast, synchronous part of CUDA sticky-error handling (called by GateV2).

        Closes admission immediately so no new request reaches the faulted
        engine, records the fault and moves the state machine to PARKING.
        """
        with self._lock:
            self.counters["cuda_faults"] = int(self.counters.get("cuda_faults", 0)) + 1
            self.last_cuda_fault = {"at": now(), "signature": signature, "rid": rid}
            self._admission_closed = True
            self._admission_reason = f"cuda_fault_recovery:{signature}"
        self._transition(STATE_PARKING, f"cuda_fault:{signature}")
        return dict(self.last_cuda_fault)

    def run_cuda_recovery(self, signature: str, rid: str = "") -> Dict[str, Any]:
        """Unload the faulted engine, then reload when auto_load is enabled.

        Runs in a background thread (started by GateV2) because unload+reload
        takes tens of seconds.  Never marks the tier ACTIVE unless the reload
        actually succeeded and the tier port is open again.
        """
        with self._cuda_lock:
            unload_detail: Dict[str, Any] = {}
            unload_ok = False
            try:
                code, res = self.unload_llm(
                    reason=f"cuda_fault:{signature}", manual=False, force=True, internal=True
                )
                unload_ok = bool(code == 200 and res.get("ok"))
                unload_detail = {
                    "code": code,
                    "ok": bool(res.get("ok")),
                    "state": res.get("state"),
                    "error": res.get("error"),
                }
            except Exception as e:
                unload_detail = {"ok": False, "error": repr(e)}
            recovered = False
            load_detail: Dict[str, Any]
            try:
                if not unload_ok:
                    load_detail = {"ok": False, "skipped": "unload_failed"}
                elif self._reservation_active():
                    load_detail = {"ok": False, "skipped": "gpu_reserved"}
                elif not self.lifecycle_auto_load:
                    load_detail = {"ok": False, "skipped": "auto_load_disabled"}
                else:
                    ok, res = self.load_llm(
                        reason="cuda_recovery",
                        timeout=min(self.load_timeout_s, 300.0),
                        manual=False,
                        trigger="recovery",
                        force_reload=True,
                    )
                    recovered = bool(ok)
                    load_detail = {
                        "ok": bool(ok),
                        "error": (res.get("error") if isinstance(res, dict) else ""),
                    }
            except Exception as e:
                load_detail = {"ok": False, "error": repr(e)}
            with self._lock:
                if recovered:
                    self.counters["cuda_recoveries"] = int(self.counters.get("cuda_recoveries", 0)) + 1
                self.last_cuda_recovery = {
                    "at": now(),
                    "signature": signature,
                    "rid": rid,
                    "unload": unload_detail,
                    "load": load_detail,
                    "recovered": recovered,
                }
                self._admission_closed = False
                self._admission_reason = ""
            if recovered:
                if self.gate is not None:
                    try:
                        self.gate.stats.inc("cuda_recoveries")
                    except Exception:
                        pass
                self._transition(STATE_ACTIVE, "cuda_recovery:ready", owner="llm")
            else:
                # Never leave a faulted engine marked ACTIVE unless the tier is
                # verifiably serving again.
                tier_ok = bool(self.loaded_tier_key and self._tier_loaded(self.loaded_tier_key))
                if self.state == STATE_ACTIVE and not tier_ok:
                    self.loaded_tier_key = None
                    self.active_since = None
                    self._transition(STATE_STANDBY, "cuda_recovery_failed", owner="")
                elif self.state not in (STATE_ACTIVE, STATE_STANDBY):
                    self._transition(
                        STATE_ACTIVE if tier_ok else STATE_STANDBY,
                        "cuda_recovery_failed",
                        owner="llm" if tier_ok else "",
                    )
                else:
                    self._save_state(force=True)
            return dict(self.last_cuda_recovery)

    def note_upstream_down(self, reason: str = "") -> None:
        """Self-heal hook: upstream connection failed and the tier port is closed.

        Drop to STANDBY so the next gate request re-runs the load path instead
        of failing forever against a dead engine.
        """
        if self.state != STATE_ACTIVE or not self.loaded_tier_key:
            return
        try:
            if self._tier_loaded(self.loaded_tier_key):
                return
        except Exception:
            return
        with self._lock:
            self.counters["upstream_down_events"] = int(self.counters.get("upstream_down_events", 0)) + 1
            self.loaded_tier_key = None
            self.active_since = None
        self._transition(STATE_STANDBY, f"upstream_down:{str(reason)[:120]}", owner="")

    # ------------------------------------------------------------------ idle loop
    def _idle_loop(self) -> None:
        while not self._stop_event.wait(self.tick_s):
            try:
                if (
                    self.state == STATE_ACTIVE
                    and self.loaded_tier_key
                    and self.lifecycle_enabled
                    and not self.lifecycle_keep_resident
                    and not self.ensuring
                    and not self._reservation_active()
                    and self.gate
                    and self.gate.inflight_count() == 0
                    and self.active_since
                    and (now() - self.active_since) >= self.idle_s
                ):
                    self.unload_llm(reason="idle", manual=False, internal=False)
            except Exception:
                pass

    # ------------------------------------------------------------------ HTTP server
    def start(self) -> None:
        self.gate = GateV2(self, self.config, self.log_dir)
        self.gate.start()
        handler = _make_api_handler(self)
        self._api_server = _ReuseThreadingHTTPServer((self.host, self.port), handler)
        self._api_server.daemon_threads = True
        self._api_thread = threading.Thread(
            target=self._api_server.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="coordinator-api",
            daemon=True,
        )
        self._api_thread.start()
        self._idle_thread = threading.Thread(target=self._idle_loop, name="idle-lifecycle", daemon=True)
        self._idle_thread.start()
        self._heartbeat = HeartbeatThread(10.0, self._heartbeat_tick, name="broker-heartbeat")
        self._heartbeat.start()

        usage_db = str(self.service_cfg.get("usage_db") or "")
        log_line(
            "usage",
            f"recorder active db={usage_db} enabled={bool(self.service_cfg.get('usage_enabled', True))}",
        )
        print(
            json.dumps(
                {
                    "ok": True,
                    "port": self.port,
                    "public_port": self.public_gate_port,
                    "upstream_port": self.gateway_port,
                    "wait_budget_s": self.wait_budget_s,
                    "request_deadline_s": self.gate.request_deadline_s,
                    "drain_cap_s": self.gate.drain_cap_s,
                    "read_slice_s": self.gate.read_slice_s,
                }
            ),
            flush=True,
        )
        print(
            f"round02 orchestrator up: api={self.port} gate={self.gate_port} state={self.state}",
            flush=True,
        )
        if not self.no_ensure_llm:
            ok, res = self.load_llm(reason="startup", manual=False, trigger="startup")
            log_line("startup", f"ensure_llm ok={ok} detail={res.get('error') or res.get('state') or 'active'}")

    def stop(self) -> None:
        self._stop_event.set()
        if self._heartbeat:
            self._heartbeat.stop()
        if self.gate:
            self.gate.stop()
        if self._api_server:
            try:
                self._api_server.shutdown()
                self._api_server.server_close()
            except Exception:
                pass
        self._save_state(force=True)

    def serve_forever(self) -> None:
        self.start()
        while not self._stop_event.wait(0.5):
            pass


class _ReuseThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = (os.name != "nt")
    daemon_threads = True


def _make_api_handler(coord: Coordinator):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "CoordinatorV2-Reconstructed/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            self._dispatch()

        def do_POST(self) -> None:
            self._dispatch()

        def do_PUT(self) -> None:
            self._dispatch()

        def do_DELETE(self) -> None:
            self._dispatch()

        def _send(self, status: int, obj: Any) -> None:
            body = json_bytes(obj)
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(body)
                self.wfile.flush()
            except Exception:
                pass

        def _body(self) -> Dict[str, Any]:
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            raw = self.rfile.read(n) if n > 0 else b""
            if not raw:
                return {}
            try:
                obj = json.loads(raw.decode("utf-8", "replace"))
                return obj if isinstance(obj, dict) else {}
            except Exception:
                return {}

        def _dispatch(self) -> None:
            path = urlsplit(self.path).path
            method = self.command
            try:
                if method == "GET" and path in ("/health", "/status"):
                    self._send(200, coord.health_payload())
                    return
                if method == "GET" and path in ("/gate/health", "/gate/status"):
                    if coord.gate is None:
                        self._send(503, {"ok": False, "error": "gate_not_started"})
                    else:
                        self._send(200, coord.gate.health_payload(include_detail=(path == "/gate/status")))
                    return
                if path == "/v1/llm/idle":
                    if method == "GET":
                        self._send(200, {"ok": True, "lifecycle": coord.lifecycle_snapshot()})
                    elif method == "POST":
                        code, obj = coord.set_idle(self._body())
                        self._send(code, obj)
                    else:
                        self._send(405, {"ok": False, "error": "method_not_allowed"})
                    return
                if path == "/v1/llm/idle/unload" and method == "POST":
                    body = self._body()
                    code, obj = coord.unload_llm(
                        reason=str(body.get("reason") or "manual"),
                        manual=True,
                        force=bool(body.get("force", False)),
                    )
                    self._send(code, obj)
                    return
                if path == "/v1/llm/idle/load" and method == "POST":
                    ok, obj = coord.load_llm(reason="manual", manual=True, trigger="manual")
                    self._send(200 if ok else 502, obj)
                    return
                if path == "/v1/llm/ensure" and method == "POST":
                    body = self._body()
                    timeout = body.get("timeout_s")
                    ok, obj = coord.load_llm(
                        reason="ensure",
                        timeout=float(timeout) if timeout is not None else None,
                        manual=False,
                        trigger="ensure",
                    )
                    self._send(200 if ok else 503, obj)
                    return
                if path == "/v1/llm/tier":
                    if method == "GET":
                        self._send(200, coord.tier_payload())
                    elif method == "POST":
                        code, obj = coord.set_tier(self._body())
                        self._send(code, obj)
                    else:
                        self._send(405, {"ok": False, "error": "method_not_allowed"})
                    return
                if path == "/v1/gpu/reservation" and method == "GET":
                    snap = coord.reservation_snapshot()
                    snap["ok"] = True
                    self._send(200, snap)
                    return
                if path == "/v1/gpu/yield" and method == "POST":
                    code, obj = coord.yield_gpu(self._body())
                    self._send(code, obj)
                    return
                if path == "/v1/gpu/claim" and method == "POST":
                    code, obj = coord.claim_gpu(self._body())
                    self._send(code, obj)
                    return
                if path == "/v1/gpu/force-release" and method == "POST":
                    code, obj = coord.force_release_gpu(self._body())
                    self._send(code, obj)
                    return
                self._send(404, {"ok": False, "error": "not_found", "path": path})
            except Exception as e:
                self._send(500, {"ok": False, "error": "internal_error", "detail": str(e)})

    return Handler


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Reconstructed Qwen4 Coordinator / GateV2")
    ap.add_argument("--config", required=True)
    ap.add_argument("--wait-budget", type=float, default=20.0)
    ap.add_argument("--no-ensure-llm", action="store_true")
    ap.add_argument("--no-manage-swap", action="store_true")
    ap.add_argument("--mock-gpu", action="store_true")
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    args = ap.parse_args(argv)
    coord = Coordinator(
        Path(args.config),
        wait_budget_s=args.wait_budget,
        no_ensure_llm=args.no_ensure_llm,
        no_manage_swap=args.no_manage_swap,
        mock_gpu=args.mock_gpu,
        host_override=args.host,
        port_override=args.port,
    )

    def _sig(_signum, _frame):
        coord._stop_event.set()

    for sig in (getattr(signal, "SIGINT", None), getattr(signal, "SIGTERM", None)):
        if sig is not None:
            try:
                signal.signal(sig, _sig)
            except Exception:
                pass
    try:
        coord.serve_forever()
    finally:
        coord.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

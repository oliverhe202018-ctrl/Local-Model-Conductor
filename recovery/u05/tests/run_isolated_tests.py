#!/usr/bin/env python3
"""U05 isolated control-plane acceptance tests.

Every service in this suite uses dynamically allocated 127.0.0.1 ports and a
mock llama-swap/Seppia backend.  Production ports 19000/19012/19090/19013/
19091/19151/3001 are never contacted or modified.
"""
from __future__ import annotations

import concurrent.futures
import http.client
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


HERE = Path(__file__).resolve().parent
U05 = HERE.parent
RECOVERY = (U05 / "recovery") if (U05 / "recovery").is_dir() else U05
PYTHON = sys.executable
TEST_KEY = "u05-test-swap-key-not-production"
OP_TOKEN = "u05-test-op-token"

sys.path.insert(0, str(RECOVERY))
from control_plane.usage_recorder import USAGE_SCHEMA  # noqa: E402


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def wait_port(port: int, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.2)
        try:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        finally:
            s.close()
        time.sleep(0.05)
    return False


def wait_port_closed(port: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.15)
        try:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return True
        finally:
            s.close()
        time.sleep(0.05)
    return False


def http_json(
    method: str,
    url: str,
    body: Any = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 10.0,
) -> Tuple[int, Any]:
    data = None
    h = dict(headers or {})
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            status = int(r.status)
    except urllib.error.HTTPError as e:
        raw = e.read()
        status = int(e.code)
    text = raw.decode("utf-8", "replace")
    try:
        return status, json.loads(text)
    except Exception:
        return status, text


def get_port_pids(ports: List[int]) -> Dict[int, List[int]]:
    """Use netstat -ano (Windows) to map listening ports to PIDs."""
    out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, timeout=10).stdout
    wanted = set(ports)
    found: Dict[int, List[int]] = {p: [] for p in ports}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].upper() != "TCP":
            continue
        if parts[3].upper() != "LISTENING":
            continue
        local = parts[1]
        try:
            port = int(local.rsplit(":", 1)[1])
            pid = int(parts[4])
        except Exception:
            continue
        if port in wanted and pid not in found[port]:
            found[port].append(pid)
    return found


def kill_pid(pid: int) -> None:
    if not pid or pid <= 0:
        return
    subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, text=True, timeout=10)


class ResultRecorder:
    def __init__(self):
        self.results: List[Dict[str, Any]] = []

    def run(self, name: str, fn):
        t0 = time.monotonic()
        try:
            detail = fn()
            rec = {
                "name": name,
                "ok": True,
                "wall_s": round(time.monotonic() - t0, 3),
                "detail": detail if detail is not None else "",
            }
            print(f"PASS {name} ({rec['wall_s']}s)", flush=True)
        except Exception as e:
            rec = {
                "name": name,
                "ok": False,
                "wall_s": round(time.monotonic() - t0, 3),
                "error": f"{type(e).__name__}: {e}",
                "traceback": traceback.format_exc(),
            }
            print(f"FAIL {name}: {rec['error']}", flush=True)
            print(rec["traceback"], flush=True)
        self.results.append(rec)


class Harness:
    def __init__(self, work: Path, label: str = "main"):
        self.work = work
        self.label = label
        self.work.mkdir(parents=True, exist_ok=True)
        self.api_port = free_port()
        self.public_port = free_port()
        self.internal_port = free_port()
        self.gateway_port = free_port()
        self.tier1_port = free_port()
        self.tier2_port = free_port()
        self.usage_port = free_port()
        self.video_port = free_port()
        self.log_dir = self.work / "logs"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.work / "usage.db"
        self.config_path = self.work / "orchestrator_test.json"
        self.mock_proc: Optional[subprocess.Popen] = None
        self.coord_proc: Optional[subprocess.Popen] = None
        self.usage_proc: Optional[subprocess.Popen] = None
        self._init_db()
        self._write_config()

    def _init_db(self):
        conn = sqlite3.connect(str(self.db_path))
        conn.executescript(USAGE_SCHEMA)
        conn.commit()
        conn.close()

    def _write_config(self):
        cfg = {
            "service": {
                "host": "127.0.0.1",
                "port": self.api_port,
                "usage_port": self.usage_port,
                "log_dir": str(self.log_dir),
                "state_file": str(self.log_dir / "coordinator_state.json"),
                "gate_lifecycle_log": str(self.log_dir / "gate_lifecycle.jsonl"),
                "requests_log": str(self.log_dir / "llm_requests.jsonl"),
                "usage_db": str(self.db_path),
                "usage_enabled": True,
            },
            "gpu": {"min_free_for_llm_mb": 0, "mock": True},
            "llm": {
                "mode": "llama_swap",
                "manage_swap": False,
                "swap_exe": "",
                "swap_config": "",
                "swap_api_key": TEST_KEY,
                "gateway_port": self.gateway_port,
                "gate_port": self.internal_port,
                "public_gate_port": self.public_port,
                "model": "local-coder",
                "upstream_model": "qwen4-test-256k",
                "active_tier": "tier256",
                "start_timeout_s": 10,
                "load_timeout_s": 10,
                "park_timeout_s": 5,
                "park_settle_s": 0.05,
                "request_timeout_s": 10,
                "unload_timeout_s": 5,
                "request_deadline_s": 10,
                "drain_cap_s": 5,
                "upstream_connect_timeout_s": 3,
                "idle": {
                    "enabled": False,
                    "auto_load": True,
                    "keep_resident": True,
                    "idle_s": 5400,
                    "tick_s": 0.1,
                    "cold_wait_budget_s": 5,
                    "park": True,
                    "park_settle_s": 0.05,
                    "release_broker": True,
                    "min_idle_s": 0.1,
                    "max_idle_s": 86400,
                },
                "tiers": {
                    "tier256": {
                        "model": "qwen4-test-256k",
                        "upstream_port": self.tier1_port,
                        "ctx": 262144,
                        "kv_dir": str(self.work / "kv1"),
                        "kv_disk_budget": "1gb",
                        "max_slot_file_gib": 0.1,
                        "label": "Mock 256K",
                        "supports_vision": True,
                        "modalities": ["text", "image"],
                    },
                    "tieralt": {
                        "model": "qwen4-test-alt",
                        "upstream_port": self.tier2_port,
                        "ctx": 262144,
                        "kv_dir": str(self.work / "kv2"),
                        "kv_disk_budget": "1gb",
                        "max_slot_file_gib": 0.1,
                        "label": "Mock Alt",
                        "supports_vision": False,
                        "modalities": ["text"],
                    },
                },
            },
            "video": {"port": self.video_port},
            "reservation": {"ttl_s": 1800, "operator_token": OP_TOKEN},
        }
        self.config_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    def start_mock(self, unload_delay: float = 0.0):
        self.mock_out = open(self.work / "mock_llama_swap.log", "w", encoding="utf-8")
        tiers = f"qwen4-test-256k={self.tier1_port},qwen4-test-alt={self.tier2_port}"
        self.mock_proc = subprocess.Popen(
            [
                PYTHON,
                "-B",
                str(HERE / "mock_llama_swap.py"),
                "--gateway-port",
                str(self.gateway_port),
                "--tiers",
                tiers,
                "--api-key",
                TEST_KEY,
                "--load-delay",
                "0.05",
                "--response-delay",
                # Keep the mock response in-flight long enough that a 4-way
                # Windows thread/HTTP start jitter cannot make one request
                # finish before the fourth reaches the mock.
                "0.80",
                "--stream-delay",
                "0.16",
                "--unload-delay",
                str(unload_delay),
            ],
            stdout=self.mock_out,
            stderr=subprocess.STDOUT,
        )
        if not wait_port(self.gateway_port, 8):
            raise RuntimeError("mock llama-swap did not start")

    def stop_mock(self):
        if self.mock_proc and self.mock_proc.poll() is None:
            self.mock_proc.terminate()
            try:
                self.mock_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.mock_proc.kill()
        self.mock_proc = None

    def start_coordinator(self, extra_args: Optional[List[str]] = None):
        self.coord_out = open(self.work / "coordinator.out.log", "a", encoding="utf-8")
        self.coord_err = open(self.work / "coordinator.err.log", "a", encoding="utf-8")
        cmd = [
            PYTHON,
            "-B",
            str(RECOVERY / "run_coordinator_v2.py"),
            "--config",
            str(self.config_path),
            "--no-manage-swap",
            "--no-ensure-llm",
            "--mock-gpu",
            "--wait-budget",
            "3",
        ]
        if extra_args:
            cmd.extend(extra_args)
        self.coord_proc = subprocess.Popen(cmd, stdout=self.coord_out, stderr=self.coord_err)
        if not wait_port(self.api_port, 8):
            raise RuntimeError(f"coordinator did not start; see {self.work / 'coordinator.err.log'}")

    def stop_coordinator(self):
        if self.coord_proc and self.coord_proc.poll() is None:
            self.coord_proc.terminate()
            try:
                self.coord_proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.coord_proc.kill()
        self.coord_proc = None

    def start_usage(self):
        self.usage_out = open(self.work / "usage_api.log", "a", encoding="utf-8")
        self.usage_proc = subprocess.Popen(
            [
                PYTHON,
                "-B",
                str(RECOVERY / "usage_api.py"),
                "--host",
                "127.0.0.1",
                "--port",
                str(self.usage_port),
                "--db",
                str(self.db_path),
            ],
            stdout=self.usage_out,
            stderr=subprocess.STDOUT,
        )
        if not wait_port(self.usage_port, 8):
            raise RuntimeError("usage_api did not start")

    def stop_usage(self):
        if self.usage_proc and self.usage_proc.poll() is None:
            self.usage_proc.terminate()
            try:
                self.usage_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.usage_proc.kill()
        self.usage_proc = None

    @property
    def api(self) -> str:
        return f"http://127.0.0.1:{self.api_port}"

    @property
    def pub(self) -> str:
        return f"http://127.0.0.1:{self.public_port}"

    @property
    def internal(self) -> str:
        return f"http://127.0.0.1:{self.internal_port}"

    @property
    def mock_admin(self) -> str:
        return f"http://127.0.0.1:{self.gateway_port}"

    @property
    def usage(self) -> str:
        return f"http://127.0.0.1:{self.usage_port}"

    def db_count(self) -> int:
        c = sqlite3.connect(str(self.db_path))
        try:
            return int(c.execute("SELECT COUNT(*) FROM usage_log").fetchone()[0])
        finally:
            c.close()

    def wait_db_count(self, expected: int, timeout: float = 3.0) -> int:
        deadline = time.monotonic() + timeout
        n = self.db_count()
        while time.monotonic() < deadline and n != expected:
            time.sleep(0.03)
            n = self.db_count()
        return n

    def cleanup(self):
        self.stop_coordinator()
        self.stop_usage()
        self.stop_mock()
        # Safety net: only kill listeners on this harness's dynamic ports.
        ports = [
            self.api_port,
            self.public_port,
            self.internal_port,
            self.gateway_port,
            self.tier1_port,
            self.tier2_port,
            self.usage_port,
        ]
        try:
            found = get_port_pids(ports)
            for pids in found.values():
                for pid in pids:
                    kill_pid(pid)
        except Exception:
            pass


def sse_request(port: int, path: str, body: Dict[str, Any], timeout: float = 10.0):
    """Yield (elapsed_s, bytes) chunks from a streaming POST."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    payload = json.dumps(body).encode("utf-8")
    t0 = time.monotonic()
    conn.request(
        "POST",
        path,
        body=payload,
        headers={"Content-Type": "application/json", "Accept": "text/event-stream", "X-LLM-Client": "u05-test"},
    )
    resp = conn.getresponse()
    yield time.monotonic() - t0, f"STATUS {resp.status}\n".encode()
    try:
        while True:
            chunk = resp.read1(4096) if hasattr(resp, "read1") else resp.read(4096)
            if not chunk:
                break
            yield time.monotonic() - t0, chunk
    finally:
        conn.close()


def raw_sse_abort(port: int, path: str, body: Dict[str, Any]) -> float:
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    payload = json.dumps(body).encode("utf-8")
    req = (
        f"POST {path} HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        "Content-Type: application/json\r\n"
        "Accept: text/event-stream\r\n"
        "X-LLM-Client: u05-abort-test\r\n"
        f"Content-Length: {len(payload)}\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii") + payload
    s.sendall(req)
    t0 = time.monotonic()
    data = b""
    # Read headers plus at least the first SSE data chunk, then abort.
    while b"data:" not in data:
        chunk = s.recv(4096)
        if not chunk:
            break
        data += chunk
    s.close()
    return time.monotonic() - t0


def main() -> int:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    work_root = U05 / "logs" / f"isolated_{stamp}"
    work_root.mkdir(parents=True, exist_ok=True)
    rec = ResultRecorder()
    h = Harness(work_root / "main", "main")
    evidence: Dict[str, Any] = {
        "suite": "U05 isolated control-plane tests",
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "work_root": str(work_root),
        "ports": {
            "api": h.api_port,
            "public_gate": h.public_port,
            "internal_gate": h.internal_port,
            "gateway": h.gateway_port,
            "tier1": h.tier1_port,
            "tier2": h.tier2_port,
            "usage": h.usage_port,
        },
        "production_ports_untouched": [19000, 19012, 19090, 19013, 19091, 19151, 3001],
    }

    try:
        h.start_mock()
        h.start_coordinator()

        def t_contract():
            s, health = http_json("GET", h.api + "/health")
            assert s == 200 and health["ok"] is True, (s, health)
            for k in [
                "state",
                "owner",
                "lease_id",
                "reason",
                "generation",
                "updated_at",
                "uptime_s",
                "gpu",
                "llm",
                "video",
                "jobs",
                "recent_events",
                "reservation",
                "broker_token_held",
                "tier",
                "loaded_tier",
                "services",
                "lifecycle",
            ]:
                assert k in health, f"missing health key {k}"
            assert health["state"] == "LLM_STANDBY"
            assert health["llm"]["adapter"] == "llama_swap"
            assert health["llm"]["loaded"] is False
            assert health["llm"]["gateway_ready"] is True
            assert health["tier"]["tier"] == "tier256"
            assert health["tier"]["ctx"] == 262144
            assert health["loaded_tier"]["loaded"] is False
            lc = health["lifecycle"]
            for k in [
                "phase",
                "state",
                "standby",
                "enabled",
                "auto_load",
                "keep_resident",
                "idle_s",
                "base_idle_s",
                "idle_for_s",
                "remaining_s",
                "active_requests",
                "inflight",
                "gate",
                "video_jobs",
                "gpu_owner",
                "gpu_purpose",
                "loaded",
                "blockers",
                "last_unload",
                "last_load",
                "last_error",
                "counters",
                "cold_wait_budget_s",
            ]:
                assert k in lc, f"missing lifecycle key {k}"
            codes = {b["code"] for b in lc["blockers"]}
            assert "DISABLED" in codes and "KEEP_RESIDENT" in codes
            s2, status = http_json("GET", h.api + "/status")
            assert s2 == 200 and status["state"] == health["state"]
            s3, idle = http_json("GET", h.api + "/v1/llm/idle")
            assert s3 == 200 and idle["ok"] is True and "lifecycle" in idle
            s4, tier = http_json("GET", h.api + "/v1/llm/tier")
            assert s4 == 200 and tier["tier"]["tier"] == "tier256"
            assert tier["tiers"] == ["tier256", "tieralt"]
            assert "disk" in tier
            s5, res = http_json("GET", h.api + "/v1/gpu/reservation")
            assert s5 == 200 and res["may_load"] is True and res["reason"] == "no_reservation"
            # Gate plain health + JSON health/status on both listeners.
            s6, body6 = http_json("GET", h.internal + "/health")
            assert s6 == 200 and str(body6).strip() == "OK", (s6, body6)
            s7, body7 = http_json("GET", h.pub + "/health")
            assert s7 == 200 and str(body7).strip() == "OK", (s7, body7)
            s8, gh = http_json("GET", h.pub + "/gate/health")
            assert s8 == 200 and gh["ok"] is True
            for k in [
                "gate_port",
                "public_port",
                "upstream_port",
                "state",
                "inflight",
                "ensuring",
                "wait_budget_s",
                "stats",
                "reservation",
                "lifecycle",
                "tier",
                "loaded_tier",
            ]:
                assert k in gh, f"missing gate health key {k}"
            expected_stat_keys = {
                "requests",
                "refused_busy",
                "refused_loading",
                "refused_reserved",
                "client_aborts",
                "drained_after_abort",
                "settled",
                "drain_timeout",
                "deadline_exceeded",
                "upstream_error",
                "orphaned",
                "orphan_settled",
                "orphan_unconfirmed",
                "double_settle_blocked",
                "cuda_faults",
                "cuda_recoveries",
                "requests_text_only",
                "requests_with_image",
                "vision_requests_forwarded",
                "vision_rejected",
                "responses_compat_adapted",
                "responses_compat_rejected",
                "kind_control",
                "kind_metadata",
                "kind_chat",
                "kind_health",
            }
            assert expected_stat_keys.issubset(set(gh["stats"].keys()))
            s9, gs = http_json("GET", h.pub + "/gate/status")
            assert s9 == 200 and "inflight_detail" in gs and "clocks" in gs
            s10, models = http_json("GET", h.pub + "/v1/models")
            assert s10 == 200 and models["data"], (s10, models)
            ids = [m["id"] for m in models["data"]]
            assert "local-coder" in ids
            return {"health_keys": len(health), "gate_stats_keys": len(gh["stats"]), "models": ids}

        rec.run("contract_health_gate_and_models", t_contract)

        def t_unload_blocked():
            s, obj = http_json("POST", h.api + "/v1/llm/idle/unload", {"reason": "test"})
            assert s == 409 and obj["ok"] is False and obj["error"] == "idle_lifecycle_blocked", (s, obj)
            s2, obj2 = http_json(
                "POST",
                h.api + "/v1/llm/idle",
                {"enabled": True, "keep_resident": False, "idle_s": 3600},
            )
            assert s2 == 200 and obj2["lifecycle"]["enabled"] is True and obj2["lifecycle"]["keep_resident"] is False
            return {"blocked_status": s, "idle_set": obj2["lifecycle"]["idle_s"]}

        rec.run("manual_unload_blocked_then_open_idle", t_unload_blocked)

        def t_load():
            s, obj = http_json("POST", h.api + "/v1/llm/idle/load", {})
            assert s == 200 and obj["ok"] is True, (s, obj)
            assert obj["info"]["ok"] is True and obj["info"]["response_id"].startswith("chatcmpl-mock-")
            s2, health = http_json("GET", h.api + "/health")
            assert s2 == 200 and health["state"] == "LLM_ACTIVE"
            assert health["llm"]["loaded"] is True and health["llm"]["gateway_ready"] is True
            assert health["loaded_tier"]["tier"] == "tier256"
            assert health["broker_token_held"] is True
            assert health["lifecycle"]["loaded"] is True
            assert wait_port(h.tier1_port, 2)
            s3, ms = http_json("GET", h.mock_admin + "/__admin/state")
            assert s3 == 200 and ms["loaded_model"] == "qwen4-test-256k" and "qwen4-test-256k" in ms["tier_open"]
            return {"load_s": obj["load_s"], "response_id": obj["info"]["response_id"], "state": health["state"]}

        rec.run("idle_load_and_loaded_tier_adoption", t_load)

        def t_chat_nonstream():
            before = h.db_count()
            s, obj = http_json(
                "POST",
                h.pub + "/v1/chat/completions",
                {
                    "model": "local-coder",
                    "messages": [{"role": "user", "content": "ping"}],
                    "stream": False,
                    "max_tokens": 4,
                },
                headers={"X-LLM-Client": "u05-test"},
            )
            assert s == 200 and obj["choices"][0]["message"]["content"] == "pong", (s, obj)
            after = h.wait_db_count(before + 1)
            assert after == before + 1, (before, after)
            c = sqlite3.connect(str(h.db_path))
            row = c.execute(
                "SELECT alias, model, status, input_tokens, output_tokens, client, stream FROM usage_log ORDER BY id DESC LIMIT 1"
            ).fetchone()
            c.close()
            assert row[0] == "local-coder" and row[1] == "qwen4-test-256k" and row[2] == 200, row
            assert row[3] == 10 and row[4] == 2 and row[5] == "u05-test" and row[6] == 0, row
            s2, gh = http_json("GET", h.pub + "/gate/health")
            assert s2 == 200 and gh["stats"]["settled"] >= 1 and gh["inflight"] == 0
            s3, ms = http_json("GET", h.mock_admin + "/__admin/state")
            assert s3 == 200 and ms["last_request"]["has_auth"] is True
            assert TEST_KEY in ms["keys_seen"]
            return {"usage_row": list(row), "gate_settled": gh["stats"]["settled"]}

        rec.run("chat_nonstream_usage_and_key_injection", t_chat_nonstream)

        def t_sse():
            before = h.db_count()
            events = []
            times = []
            status_seen = None
            for elapsed, chunk in sse_request(
                h.public_port,
                "/v1/chat/completions",
                {
                    "model": "local-coder",
                    "messages": [{"role": "user", "content": "ping stream"}],
                    "stream": True,
                    "max_tokens": 4,
                },
            ):
                if chunk.startswith(b"STATUS "):
                    status_seen = int(chunk.split()[1])
                    continue
                events.append(chunk)
                times.append(elapsed)
            body = b"".join(events).decode("utf-8", "replace")
            assert status_seen == 200, status_seen
            assert "text/event-stream" in body or body.count("data:") >= 4, body[:500]
            assert "data: [DONE]" in body
            assert body.count("data:") >= 4, body
            assert times and times[0] < times[-1] - 0.1, times
            assert h.wait_db_count(before + 1) == before + 1
            c = sqlite3.connect(str(h.db_path))
            row = c.execute("SELECT stream, input_tokens, output_tokens FROM usage_log ORDER BY id DESC LIMIT 1").fetchone()
            c.close()
            assert row == (1, 10, 2), row
            s2, gh = http_json("GET", h.pub + "/gate/health")
            assert s2 == 200 and gh["inflight"] == 0 and gh["stats"]["settled"] >= 2
            return {"first_chunk_s": round(times[0], 3), "last_chunk_s": round(times[-1], 3), "data_events": body.count("data:")}

        rec.run("sse_streaming_realtime_and_usage", t_sse)

        def t_concurrency():
            results = []
            for n in (1, 2, 3, 4):
                barrier = __import__("threading").Barrier(n)

                def one(i):
                    barrier.wait(timeout=5)
                    t0 = time.monotonic()
                    s, obj = http_json(
                        "POST",
                        h.pub + "/v1/chat/completions",
                        {
                            "model": "local-coder",
                            "messages": [{"role": "user", "content": f"concurrency {n}-{i}"}],
                            "stream": False,
                            "max_tokens": 4,
                        },
                        headers={"X-LLM-Client": f"u05-conc-{n}-{i}"},
                        timeout=15,
                    )
                    return s, time.monotonic() - t0

                with concurrent.futures.ThreadPoolExecutor(max_workers=n) as ex:
                    out = list(ex.map(one, range(n)))
                assert all(s == 200 for s, _ in out), out
                s2, gh = http_json("GET", h.pub + "/gate/health")
                assert s2 == 200 and gh["inflight"] == 0
                s3, ms = http_json("GET", h.mock_admin + "/__admin/state")
                assert s3 == 200
                results.append(
                    {
                        "agents": n,
                        "all_200": True,
                        "max_latency_s": round(max(t for _, t in out), 3),
                        "mock_max_active_chat": ms["max_active_chat"],
                    }
                )
            assert results[-1]["mock_max_active_chat"] >= 4, results
            return results

        rec.run("concurrency_1_2_3_4_agents", t_concurrency)

        def t_abort_drain():
            s0, gh0 = http_json("GET", h.pub + "/gate/health")
            aborts0 = gh0["stats"]["client_aborts"]
            drained0 = gh0["stats"]["drained_after_abort"]
            sse0, ms0 = http_json("GET", h.mock_admin + "/__admin/state")
            sse_done0 = ms0["sse_completed"]
            raw_sse_abort(
                h.public_port,
                "/v1/chat/completions",
                {
                    "model": "local-coder",
                    "messages": [{"role": "user", "content": "abort stream"}],
                    "stream": True,
                    "max_tokens": 8,
                },
            )
            deadline = time.monotonic() + 6
            gh = gh0
            while time.monotonic() < deadline:
                s, gh = http_json("GET", h.pub + "/gate/health")
                if gh["inflight"] == 0 and gh["stats"]["drained_after_abort"] > drained0:
                    break
                time.sleep(0.1)
            assert gh["inflight"] == 0, gh
            assert gh["stats"]["client_aborts"] == aborts0 + 1, (aborts0, gh["stats"])
            assert gh["stats"]["drained_after_abort"] == drained0 + 1, (drained0, gh["stats"])
            assert gh["stats"]["double_settle_blocked"] == 0
            s2, ms = http_json("GET", h.mock_admin + "/__admin/state")
            assert s2 == 200 and ms["sse_completed"] == sse_done0 + 1
            return {
                "client_aborts": gh["stats"]["client_aborts"],
                "drained_after_abort": gh["stats"]["drained_after_abort"],
                "inflight_after": gh["inflight"],
                "upstream_sse_completed": ms["sse_completed"],
            }

        rec.run("client_abort_sse_drain", t_abort_drain)

        def t_idle_auto_unload():
            s, obj = http_json(
                "POST", h.api + "/v1/llm/idle", {"enabled": True, "keep_resident": False, "idle_s": 0.2}
            )
            assert s == 200, (s, obj)
            deadline = time.monotonic() + 5
            health = None
            while time.monotonic() < deadline:
                s2, health = http_json("GET", h.api + "/health")
                if health["state"] == "LLM_STANDBY" and health["lifecycle"]["last_unload"]:
                    break
                time.sleep(0.1)
            assert health["state"] == "LLM_STANDBY", health
            assert health["loaded_tier"]["loaded"] is False
            assert wait_port_closed(h.tier1_port, 2)
            lu = health["lifecycle"]["last_unload"]
            assert lu["ok"] is True and [x["step"] for x in lu["steps"]] == ["park", "unload", "verify", "broker_release"], lu
            s3, ms = http_json("GET", h.mock_admin + "/__admin/state")
            assert s3 == 200 and ms["loaded_model"] is None
            return {"last_unload": lu, "state": health["state"]}

        rec.run("idle_lifecycle_auto_unload", t_idle_auto_unload)

        def t_reservation():
            # Freeze idle auto-unload during reservation checks so the test
            # exercises yield/claim deterministically (production uses
            # enabled=false + keep_resident=true during interactive work).
            s0, _ = http_json(
                "POST", h.api + "/v1/llm/idle", {"enabled": False, "keep_resident": True, "idle_s": 3600}
            )
            assert s0 == 200
            s, _ = http_json("POST", h.api + "/v1/llm/idle/load", {})
            assert s == 200
            s1, y = http_json("POST", h.api + "/v1/gpu/yield", {"purpose": "video_test", "reason": "u05"})
            assert s1 == 200 and y["ok"] is True and y["reservation_token"] and y["reservation_rid"], (s1, y)
            token, rid = y["reservation_token"], y["reservation_rid"]
            s2, res = http_json("GET", h.api + "/v1/gpu/reservation")
            assert s2 == 200 and res["may_load"] is False and res["reservation"]["state"] == "yielded"
            s3, health = http_json("GET", h.api + "/health")
            assert health["state"] == "GPU_IDLE" and health["llm"]["loaded"] is False
            s4, err = http_json(
                "POST",
                h.pub + "/v1/chat/completions",
                {"model": "local-coder", "messages": [{"role": "user", "content": "blocked"}], "stream": False},
            )
            assert s4 == 503 and err["error"]["code"] == "GPU_RESERVED", (s4, err)
            s5, gh = http_json("GET", h.pub + "/gate/health")
            assert s5 == 200 and gh["stats"]["refused_reserved"] >= 1
            s6, bad = http_json("POST", h.api + "/v1/gpu/claim", {"owner": "coordinator", "token": "bad", "rid": rid})
            assert s6 == 403
            s7, claim = http_json("POST", h.api + "/v1/gpu/claim", {"owner": "coordinator", "token": token, "rid": rid, "purpose": "done"})
            assert s7 == 200 and claim["reservation"]["claimed"] is True, (s7, claim)
            s8, res2 = http_json("GET", h.api + "/v1/gpu/reservation")
            assert s8 == 200 and res2["may_load"] is True
            # force-release path
            s9, _ = http_json("POST", h.api + "/v1/llm/idle/load", {})
            assert s9 == 200
            s10, y2 = http_json("POST", h.api + "/v1/gpu/yield", {"purpose": "video_test2", "reason": "u05"})
            assert s10 == 200
            s11, f1 = http_json("POST", h.api + "/v1/gpu/force-release", {"confirm": "WRONG", "operator_token": OP_TOKEN})
            assert s11 == 400
            s12, f2 = http_json("POST", h.api + "/v1/gpu/force-release", {"confirm": "FORCE_RELEASE", "operator_token": "bad"})
            assert s12 == 403
            s13, f3 = http_json("POST", h.api + "/v1/gpu/force-release", {"reason": "test", "confirm": "FORCE_RELEASE", "operator_token": OP_TOKEN})
            assert s13 == 200 and f3["ok"] is True
            s14, res3 = http_json("GET", h.api + "/v1/gpu/reservation")
            assert s14 == 200 and res3["may_load"] is True
            s15, _ = http_json(
                "POST", h.api + "/v1/llm/idle", {"enabled": True, "keep_resident": False, "idle_s": 3600}
            )
            assert s15 == 200
            return {"yield": {"token_len": len(token), "rid": rid}, "claim": True, "force_release": True, "refused_reserved": gh["stats"]["refused_reserved"]}

        rec.run("gpu_yield_claim_force_release", t_reservation)

        def t_usage_api():
            h.start_usage()
            s, uh = http_json("GET", h.usage + "/usage/health")
            assert s == 200 and uh["ok"] is True and uh["enabled"] is True, (s, uh)
            assert uh["rows"] == h.db_count()
            s2, sm = http_json("GET", h.usage + "/usage/summary?range=all")
            assert s2 == 200 and sm["ok"] is True, (s2, sm)
            assert sm["range"] == "all" and sm["group_by"] == "model" and sm["timezone"] == "America/Chicago"
            assert sm["totals"]["requests"] == h.db_count()
            assert sm["row_count"] == h.db_count()
            assert "coverage" in sm and "notes" in sm
            assert any(b["key"] == "qwen4-test-256k" for b in sm["buckets"])
            s3, _ = http_json("GET", h.usage + "/usage/stats")
            assert s3 == 404
            s4, sm2 = http_json("GET", h.usage + "/usage/summary?range=24h&group_by=client")
            assert s4 == 200 and sm2["group_by"] == "client"
            return {"health": uh, "totals": sm["totals"], "buckets": len(sm["buckets"])}

        rec.run("usage_api_contract_and_summary", t_usage_api)

        def t_restart_recovery():
            # Make sure a model is loaded, then restart coordinator against the same state file.
            s, _ = http_json("POST", h.api + "/v1/llm/idle/load", {})
            assert s == 200
            s0, before = http_json("GET", h.api + "/health")
            gen_before = before["generation"]
            counters_before = before["lifecycle"]["counters"]
            broker_before = before["reservation"]["broker"]
            h.stop_coordinator()
            h.start_coordinator()
            s1, after = http_json("GET", h.api + "/health")
            assert s1 == 200 and after["state"] == "LLM_ACTIVE", after
            assert after["loaded_tier"]["tier"] == "tier256"
            assert after["generation"] >= gen_before
            assert after["lifecycle"]["enabled"] is True and after["lifecycle"]["keep_resident"] is False
            assert after["lifecycle"]["counters"]["loads"] >= counters_before["loads"]
            broker_after = after["reservation"]["broker"]
            assert broker_after["pid"] != broker_before["pid"], (broker_before, broker_after)
            assert broker_after["token"] != broker_before["token"]
            return {
                "generation_before": gen_before,
                "generation_after": after["generation"],
                "broker_pid_before": broker_before["pid"],
                "broker_pid_after": broker_after["pid"],
                "restored_idle_s": after["lifecycle"]["idle_s"],
            }

        rec.run("restart_state_and_loaded_tier_recovery", t_restart_recovery)

        def t_failure_and_recovery():
            # unload first
            s, _ = http_json("POST", h.api + "/v1/llm/idle/unload", {"reason": "failure-test"})
            assert s == 200
            # inject one upstream failure -> load must not claim ACTIVE
            s1, _ = http_json("POST", h.mock_admin + "/__admin/fail", {"count": 1})
            assert s1 == 200
            s2, bad = http_json("POST", h.api + "/v1/llm/idle/load", {})
            assert s2 == 502 and bad["ok"] is False, (s2, bad)
            s3, h1 = http_json("GET", h.api + "/health")
            assert h1["state"] == "LLM_STANDBY" and h1["llm"]["loaded"] is False
            assert h1["lifecycle"]["last_error"]
            # hard backend outage
            h.stop_mock()
            s4, bad2 = http_json("POST", h.api + "/v1/llm/idle/load", {})
            assert s4 == 502 and bad2["ok"] is False
            s5, h2 = http_json("GET", h.api + "/health")
            assert h2["state"] == "LLM_STANDBY" and h2["llm"]["loaded"] is False
            # restore backend -> load succeeds
            h.start_mock()
            s6, good = http_json("POST", h.api + "/v1/llm/idle/load", {})
            assert s6 == 200 and good["ok"] is True, (s6, good)
            s7, h3 = http_json("GET", h.api + "/health")
            assert h3["state"] == "LLM_ACTIVE"
            return {"failed_load_status": s2, "backend_down_status": s4, "recovered_state": h3["state"]}

        rec.run("load_failure_no_false_active_and_recovery", t_failure_and_recovery)

        def t_tier_switch_and_rollback():
            s0, _ = http_json(
                "POST", h.api + "/v1/llm/idle", {"enabled": False, "keep_resident": True, "idle_s": 3600}
            )
            assert s0 == 200
            s1, sw = http_json("POST", h.api + "/v1/llm/tier", {"tier": "tieralt"})
            assert s1 == 200 and sw["ok"] is True, (s1, sw)
            s2, h1 = http_json("GET", h.api + "/health")
            assert s2 == 200 and h1["state"] == "LLM_ACTIVE" and h1["loaded_tier"]["tier"] == "tieralt", h1
            assert wait_port(h.tier2_port, 2) and wait_port_closed(h.tier1_port, 2)
            s3, ms = http_json("GET", h.mock_admin + "/__admin/state")
            assert s3 == 200 and ms["loaded_model"] == "qwen4-test-alt"
            # Switch back to tier256.
            s4, sw2 = http_json("POST", h.api + "/v1/llm/tier", {"tier": "tier256"})
            assert s4 == 200 and sw2["ok"] is True, (s4, sw2)
            s5, h2 = http_json("GET", h.api + "/health")
            assert h2["loaded_tier"]["tier"] == "tier256" and wait_port(h.tier1_port, 2)
            # Inject failure into tieralt load: Coordinator must roll back to tier256.
            s6, _ = http_json("POST", h.mock_admin + "/__admin/fail", {"count": 1})
            assert s6 == 200
            s7, failed = http_json("POST", h.api + "/v1/llm/tier", {"tier": "tieralt"})
            assert s7 == 502 and failed["ok"] is False, (s7, failed)
            assert failed["rollback"]["ok"] is True and failed["rollback"]["tier"] == "tier256", failed
            s8, h3 = http_json("GET", h.api + "/health")
            assert s8 == 200 and h3["state"] == "LLM_ACTIVE" and h3["loaded_tier"]["tier"] == "tier256", h3
            return {
                "switch_to_alt": True,
                "switch_back": True,
                "failed_switch_status": s7,
                "rollback": {"ok": failed["rollback"]["ok"], "tier": failed["rollback"]["tier"]},
            }

        rec.run("tier_switch_and_rollback_on_load_failure", t_tier_switch_and_rollback)

        def t_duplicate_start():
            p = subprocess.Popen(
                [
                    PYTHON,
                    "-B",
                    str(RECOVERY / "run_coordinator_v2.py"),
                    "--config",
                    str(h.config_path),
                    "--no-manage-swap",
                    "--no-ensure-llm",
                    "--mock-gpu",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            try:
                out, _ = p.communicate(timeout=8)
            except subprocess.TimeoutExpired:
                p.kill()
                raise AssertionError("duplicate coordinator stayed alive")
            assert p.returncode != 0, (p.returncode, out)
            s, health = http_json("GET", h.api + "/health")
            assert s == 200 and health["ok"] is True
            return {"duplicate_exit": p.returncode, "output_tail": out.strip().splitlines()[-1] if out.strip() else ""}

        rec.run("duplicate_coordinator_rejected_without_disruption", t_duplicate_start)

        evidence["main_tests"] = rec.results
        evidence["main_health_final"] = http_json("GET", h.api + "/health")[1]
        evidence["main_gate_final"] = http_json("GET", h.pub + "/gate/status")[1]
    finally:
        h.cleanup()

    # ---------------- Launcher / cold-start / idempotence / fault recovery ----------------
    h2 = Harness(work_root / "launcher", "launcher")
    try:
        h2.start_mock()
        ps_script = RECOVERY / "scripts" / "ensure_base_services.ps1"
        launcher_recs: List[Dict[str, Any]] = []

        def run_launcher(tag: str) -> Tuple[int, str]:
            cmd = [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(ps_script),
                "-Config",
                str(h2.config_path),
                "-ProdRoot",
                str(h2.work / "prodroot"),
                "-RecoveryDir",
                str(RECOVERY),
                "-Python",
                PYTHON,
                "-SkipLlamaSwap",
                "-SkipOpenWebUi",
                "-NoEnsureLlm",
                "-WaitSeconds",
                "25",
            ]
            log_path = h2.work / f"launcher_{tag}.log"
            with open(log_path, "w", encoding="utf-8") as lf:
                cp = subprocess.run(cmd, stdout=lf, stderr=subprocess.STDOUT, timeout=90)
            out = log_path.read_text(encoding="utf-8", errors="replace")
            return cp.returncode, out

        def t_launcher_cold_start():
            assert not wait_port(h2.api_port, 0.2)
            assert not wait_port(h2.usage_port, 0.2)
            rc1, out1 = run_launcher("cold1")
            assert rc1 == 0, (rc1, out1)
            s, health = http_json("GET", h2.api + "/health")
            assert s == 200 and health["ok"] is True
            s2, gh = http_json("GET", h2.pub + "/gate/health")
            assert s2 == 200 and gh["ok"] is True
            s3, uh = http_json("GET", h2.usage + "/usage/health")
            assert s3 == 200 and uh["ok"] is True
            pids1 = get_port_pids([h2.api_port, h2.usage_port])
            assert pids1[h2.api_port] and pids1[h2.usage_port], pids1
            # Second invocation must be idempotent and keep the same PIDs.
            rc2, out2 = run_launcher("idempotent")
            assert rc2 == 0, (rc2, out2)
            assert "ALREADY_RUNNING" in out2.upper()
            pids2 = get_port_pids([h2.api_port, h2.usage_port])
            assert pids1 == pids2, (pids1, pids2)
            launcher_recs.append(
                {
                    "name": "launcher_cold_start_and_idempotent",
                    "ok": True,
                    "cold_exit": rc1,
                    "idempotent_exit": rc2,
                    "pids": pids2,
                }
            )
            return {"pids": pids2, "cold_tail": out1.strip().splitlines()[-6:], "idem_tail": out2.strip().splitlines()[-6:]}

        rec.run("launcher_cold_start_and_idempotent", t_launcher_cold_start)

        def t_launcher_fault_recovery():
            # Kill coordinator + usage; ensure_base_services must restore both.
            pids_before = get_port_pids([h2.api_port, h2.usage_port])
            for p in pids_before[h2.api_port] + pids_before[h2.usage_port]:
                kill_pid(p)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if not wait_port(h2.api_port, 0.1) and not wait_port(h2.usage_port, 0.1):
                    break
                time.sleep(0.1)
            rc, out = run_launcher("recover")
            assert rc == 0, (rc, out)
            s, health = http_json("GET", h2.api + "/health")
            assert s == 200 and health["ok"] is True
            s2, gh = http_json("GET", h2.pub + "/gate/health")
            assert s2 == 200 and gh["ok"] is True
            s3, uh = http_json("GET", h2.usage + "/usage/health")
            assert s3 == 200 and uh["ok"] is True
            pids_after = get_port_pids([h2.api_port, h2.usage_port])
            assert pids_after[h2.api_port] and pids_after[h2.usage_port]
            assert set(pids_after[h2.api_port]).isdisjoint(set(pids_before[h2.api_port]))
            assert set(pids_after[h2.usage_port]).isdisjoint(set(pids_before[h2.usage_port]))
            return {"before": pids_before, "after": pids_after}

        rec.run("launcher_fault_recovery", t_launcher_fault_recovery)
        evidence["launcher_tests"] = launcher_recs
    except Exception:
        rec.run("launcher_suite_fatal", lambda: (_ for _ in ()).throw(RuntimeError(traceback.format_exc())))
    finally:
        h2.cleanup()

    evidence["launcher_results"] = rec.results[len(evidence.get("main_tests", [])) :]
    evidence["all_results"] = rec.results
    evidence["passed"] = sum(1 for r in rec.results if r["ok"])
    evidence["failed"] = sum(1 for r in rec.results if not r["ok"])
    evidence["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    ev_path = U05 / "evidence" / "isolated_test_results.json"
    ev_path.parent.mkdir(parents=True, exist_ok=True)
    ev_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"RESULT passed={evidence['passed']} failed={evidence['failed']} evidence={ev_path}")
    return 0 if evidence["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

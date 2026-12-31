#!/usr/bin/env python3
"""Emergency gateway: a deliberately tiny, stateless recovery path (U05.1).

STATUS: NEW IMPLEMENTATION in U05.1 (not original production source).

It is independent of both the old (lost-source) Coordinator and the
reconstructed Coordinator/GateV2: pure stdlib, no state machine, no GPU
broker, no lifecycle, no usage DB.  It listens on the same three ports the
clients already use (19000 public gate, 19012 internal gate, 19090 API) and
forwards every request straight to llama-swap (19013) while injecting the
production swap API key.

Use it when the Coordinator cannot start or is misbehaving but llama-swap +
Seppia are healthy.  It restores /v1/chat/completions, /v1/responses and
/v1/models immediately (no idle lifecycle, no GPU yield/claim, no usage
recording).  It never spawns, stops or restarts any model process.

Usage:
    python emergency_gateway.py --config <prod orchestrator json>
    python emergency_gateway.py --api-port 19090 --public-port 19000 \
        --internal-port 19012 --upstream-port 19013 --api-key KEY --log-dir logs
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

# Reuse only the pure Responses API leaf adapter (no Coordinator/GateV2
# runtime dependency).  This lets the emergency path serve Codex custom tools
# and agent_message items too, instead of returning Seppia's raw 400.
_PARENT_DIR = Path(__file__).resolve().parent.parent
if str(_PARENT_DIR) not in sys.path:
    sys.path.insert(0, str(_PARENT_DIR))
try:
    from control_plane.responses_compat import (  # type: ignore
        ResponsesStreamAdapter,
        adapt_responses_request,
        transform_response_json,
    )
    _RESPONSES_COMPAT_OK = True
except Exception:
    ResponsesStreamAdapter = None  # type: ignore
    adapt_responses_request = None  # type: ignore
    transform_response_json = None  # type: ignore
    _RESPONSES_COMPAT_OK = False

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}


def _now() -> float:
    return round(time.time(), 3)


def _port_open(port: int, timeout: float = 0.2) -> bool:
    if not port:
        return False
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        return s.connect_ex(("127.0.0.1", int(port))) == 0
    except Exception:
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass


class EmergencyConfig:
    def __init__(self, cfg: Optional[Dict[str, Any]] = None):
        cfg = cfg or {}
        svc = cfg.get("service") or {}
        llm = cfg.get("llm") or {}
        self.api_port = int(svc.get("port") or 19090)
        self.public_port = int(llm.get("public_gate_port") or 19000)
        self.internal_port = int(llm.get("gate_port") or 19012)
        self.upstream_port = int(llm.get("gateway_port") or 19013)
        self.api_key = str(llm.get("swap_api_key") or "")
        self.log_dir = str(svc.get("log_dir") or "")
        self.model_alias = str(llm.get("model") or "local-coder")
        self.upstream_model = str(llm.get("upstream_model") or "")
        self.active_tier = str(llm.get("active_tier") or "abliterated_vision256k")
        self.tier_ports: Dict[str, int] = {}
        self.tier_models: Dict[str, str] = {}
        for k, v in (llm.get("tiers") or {}).items():
            try:
                self.tier_ports[str(k)] = int(v.get("upstream_port") or 0)
                self.tier_models[str(k)] = str(v.get("model") or "")
            except Exception:
                pass
        self.connect_timeout_s = float(llm.get("upstream_connect_timeout_s") or 15.0)
        self.header_timeout_s = float(llm.get("request_timeout_s") or 1800.0)

    def resolve_request_model(self, requested: str) -> str:
        """Keep `local-coder` on the loaded/active tier, never on llama-swap's
        unrelated alias target (qwen4-35b-256k in production)."""
        if requested != self.model_alias:
            return requested
        for name, port in self.tier_ports.items():
            if port and _port_open(port):
                model = self.tier_models.get(name) or ""
                if model:
                    return model
        model = self.tier_models.get(self.active_tier) or ""
        if model:
            return model
        if self.upstream_model:
            return self.upstream_model
        return requested


class EmergencyGateway:
    def __init__(self, cfg: EmergencyConfig, log_dir: Optional[Path] = None):
        self.cfg = cfg
        self.log_dir = Path(log_dir) if log_dir else (Path(cfg.log_dir) if cfg.log_dir else None)
        self.log_path = (self.log_dir / "emergency_gateway.jsonl") if self.log_dir else None
        if self.log_dir:
            try:
                self.log_dir.mkdir(parents=True, exist_ok=True)
            except Exception:
                pass
        self._log_lock = threading.Lock()
        self._servers: List[ThreadingHTTPServer] = []
        self._threads: List[threading.Thread] = []
        self.started_at = time.time()
        self.requests = 0

    def log(self, event: str, **fields: Any) -> None:
        if not self.log_path:
            return
        rec = {"ts": _now(), "event": event}
        rec.update(fields)
        try:
            with self._log_lock:
                with open(self.log_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def upstream_ok(self) -> bool:
        return _port_open(self.cfg.upstream_port)

    def loaded_tier(self) -> Optional[str]:
        for name, port in self.cfg.tier_ports.items():
            if port and _port_open(port):
                return name
        return None

    def status_payload(self) -> Dict[str, Any]:
        up = self.upstream_ok()
        tier = self.loaded_tier()
        return {
            "ok": True,
            "mode": "emergency_gateway",
            "emergency": True,
            "state": "LLM_ACTIVE" if tier else ("LLM_STANDBY" if not tier else "LLM_ACTIVE"),
            "upstream_port": self.cfg.upstream_port,
            "upstream_ok": up,
            "loaded_tier": tier,
            # U05.2: CoordinatorV2-compatible shape (ok/state/tier/llm) so the
            # existing production watchdog (Test-Coordinator) reports the 19000
            # entrypoint as healthy while the full Coordinator is down and the
            # stateless emergency floor is serving.  `emergency: true` and
            # `mode: emergency_gateway` keep it distinguishable from the full
            # control plane.
            "tier": {"tier": tier or self.cfg.active_tier, "emergency": True},
            "llm": {
                "adapter": "llama_swap",
                "loaded": bool(tier),
                "gateway_ready": up,
                "inflight": 0,
                "emergency": True,
            },
            "api_port": self.cfg.api_port,
            "public_port": self.cfg.public_port,
            "internal_port": self.cfg.internal_port,
            "uptime_s": round(time.time() - self.started_at, 1),
            "requests": self.requests,
            "lifecycle": {"enabled": False, "mode": "emergency", "auto_load": False},
        }

    def start(self) -> None:
        handler = _make_handler(self)
        for port, label in (
            (self.cfg.api_port, "api"),
            (self.cfg.public_port, "public"),
            (self.cfg.internal_port, "internal"),
        ):
            srv = _ReuseServer(("127.0.0.1", int(port)), handler)
            srv.daemon_threads = True
            srv.emergency_label = label  # type: ignore[attr-defined]
            t = threading.Thread(
                target=srv.serve_forever, kwargs={"poll_interval": 0.2}, name=f"emergency-{label}", daemon=True
            )
            t.start()
            self._servers.append(srv)
            self._threads.append(t)
        self.log("start", api_port=self.cfg.api_port, public_port=self.cfg.public_port, internal_port=self.cfg.internal_port, upstream_port=self.cfg.upstream_port)
        print(
            json.dumps(
                {
                    "ok": True,
                    "mode": "emergency_gateway",
                    "api_port": self.cfg.api_port,
                    "public_port": self.cfg.public_port,
                    "internal_port": self.cfg.internal_port,
                    "upstream_port": self.cfg.upstream_port,
                }
            ),
            flush=True,
        )

    def stop(self) -> None:
        for srv in self._servers:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
        self._servers.clear()
        self._threads.clear()


class _ReuseServer(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"
    daemon_threads = True


def _make_handler(gw: EmergencyGateway):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "EmergencyGateway/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            self._dispatch()

        def do_POST(self) -> None:
            self._dispatch()

        def do_PUT(self) -> None:
            self._dispatch()

        def do_PATCH(self) -> None:
            self._dispatch()

        def do_DELETE(self) -> None:
            self._dispatch()

        def do_OPTIONS(self) -> None:
            self._dispatch()

        def do_HEAD(self) -> None:
            self._dispatch()

        def _json(self, status: int, obj: Any) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                try:
                    self.wfile.write(body)
                    self.wfile.flush()
                except Exception:
                    pass

        def _text(self, status: int, text: str) -> None:
            body = text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                try:
                    self.wfile.write(body)
                    self.wfile.flush()
                except Exception:
                    pass

        def _read_body(self) -> bytes:
            te = (self.headers.get("Transfer-Encoding") or "").lower()
            if "chunked" in te:
                out = bytearray()
                while True:
                    line = self.rfile.readline(65536)
                    if not line:
                        break
                    try:
                        size = int(line.split(b";", 1)[0].strip(), 16)
                    except ValueError:
                        break
                    if size == 0:
                        while True:
                            t = self.rfile.readline(65536)
                            if not t or t in (b"\r\n", b"\n"):
                                break
                        break
                    out.extend(self.rfile.read(size))
                    self.rfile.read(2)
                return bytes(out)
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            return self.rfile.read(n) if n > 0 else b""

        def _dispatch(self) -> None:
            path = urlsplit(self.path).path
            label = getattr(self.server, "emergency_label", "public")
            if path in ("/health", "/healthz", "/readyz"):
                if label == "api":
                    self._json(200, gw.status_payload())
                else:
                    self._text(200, "OK")
                return
            if path in ("/status", "/gate/health", "/gate/status") and self.command == "GET":
                self._json(200, gw.status_payload())
                return
            if path.startswith("/gate/"):
                self._json(404, {"ok": False, "error": "not_found", "mode": "emergency_gateway"})
                return
            if path == "/v1/gpu/reservation" and self.command == "GET":
                self._json(200, {"ok": True, "reservation": None, "may_load": True, "reason": "emergency_gateway_no_reservation", "broker": None, "mode": "emergency_gateway"})
                return
            if path == "/v1/llm/idle" and self.command == "GET":
                self._json(200, {"ok": True, "lifecycle": {"enabled": False, "mode": "emergency_gateway", "state": gw.status_payload()["state"]}})
                return
            if path == "/v1/llm/tier" and self.command == "GET":
                self._json(200, {"ok": True, "tier": {"tier": gw.loaded_tier(), "upstream_port": next((p for n, p in gw.cfg.tier_ports.items() if n == gw.loaded_tier()), 0)}, "mode": "emergency_gateway"})
                return
            if path.startswith("/v1/llm/") or path.startswith("/v1/gpu/"):
                self._json(503, {"ok": False, "error": "emergency_gateway_control_disabled", "mode": "emergency_gateway"})
                return
            self._proxy(path, label)

        def _proxy(self, path: str, label: str) -> None:
            gw.requests += 1
            body = self._read_body() if self.command not in ("GET", "HEAD", "OPTIONS") else b""
            parsed: Dict[str, Any] = {}
            if body:
                try:
                    obj = json.loads(body.decode("utf-8", "replace"))
                    if isinstance(obj, dict):
                        parsed = obj
                except Exception:
                    parsed = {}
            plan = None
            transform_json = False
            stream_adapter = None
            stream_req = bool(parsed.get("stream", False))
            body_changed = False
            if parsed and path in ("/v1/chat/completions", "/v1/completions", "/v1/responses"):
                req_model = str(parsed.get("model") or "")
                resolved = gw.cfg.resolve_request_model(req_model)
                if resolved and resolved != req_model:
                    parsed = dict(parsed)
                    parsed["model"] = resolved
                    body_changed = True
            if parsed and path == "/v1/responses" and _RESPONSES_COMPAT_OK:
                adapted, plan = adapt_responses_request(parsed)  # type: ignore[misc]
                if plan.rejected:
                    self._json(
                        400,
                        {
                            "error": {
                                "message": plan.rejected,
                                "type": "invalid_request_error",
                                "param": "input",
                                "code": "responses_compat_rejected",
                            }
                        },
                    )
                    return
                if plan.adapted and isinstance(adapted, dict):
                    parsed = adapted
                    body_changed = True
                if plan.custom_tool_names:
                    if stream_req:
                        stream_adapter = ResponsesStreamAdapter(plan)  # type: ignore[misc]
                    else:
                        transform_json = True
            if body_changed:
                body = json.dumps(parsed, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            t0 = time.monotonic()
            up_headers: Dict[str, str] = {}
            for k, v in self.headers.items():
                lk = k.lower()
                if lk in HOP_BY_HOP or lk in ("host", "authorization", "x-api-key", "content-length"):
                    continue
                up_headers[k] = v
            if gw.cfg.api_key:
                up_headers["Authorization"] = f"Bearer {gw.cfg.api_key}"
                up_headers["x-api-key"] = gw.cfg.api_key
            if body:
                up_headers["Content-Length"] = str(len(body))
            up_headers["Host"] = f"127.0.0.1:{gw.cfg.upstream_port}"
            up_headers["Connection"] = "close"
            conn: Optional[http.client.HTTPConnection] = None
            resp: Optional[http.client.HTTPResponse] = None
            try:
                conn = http.client.HTTPConnection("127.0.0.1", gw.cfg.upstream_port, timeout=gw.cfg.connect_timeout_s)
                conn.connect()
                try:
                    conn.sock.settimeout(gw.cfg.header_timeout_s)
                except Exception:
                    pass
                conn.request(self.command, self.path, body=body or None, headers=up_headers)
                resp = conn.getresponse()
                status = int(resp.status)
                if transform_json and status == 200:
                    raw_resp = resp.read()
                    try:
                        obj = json.loads(raw_resp.decode("utf-8", "replace"))
                        if plan is not None:
                            obj = transform_response_json(obj, plan)  # type: ignore[misc]
                        out_body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                    except Exception:
                        out_body = raw_resp
                    self.send_response_only(resp.status, resp.reason)
                    for k, v in resp.getheaders():
                        lk = k.lower()
                        if lk in HOP_BY_HOP or lk in ("server", "date", "content-length"):
                            continue
                        self.send_header(k, v)
                    self.send_header("Content-Length", str(len(out_body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        self.wfile.write(out_body)
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        pass
                    gw.log("proxy", label=label, path=path, status=status, ms=int((time.monotonic() - t0) * 1000))
                    return
                use_adapter = stream_adapter is not None and status == 200
                has_len = resp.length is not None and not use_adapter
                self.send_response_only(resp.status, resp.reason)
                for k, v in resp.getheaders():
                    lk = k.lower()
                    if lk in HOP_BY_HOP or lk in ("server", "date", "content-length"):
                        continue
                    self.send_header(k, v)
                if has_len:
                    self.send_header("Content-Length", str(resp.length))
                else:
                    self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    self.wfile.flush()
                except Exception:
                    pass
                while True:
                    chunk = resp.read1(4096) if hasattr(resp, "read1") else resp.read(4096)
                    if not chunk:
                        break
                    if use_adapter:
                        chunk = stream_adapter.feed(chunk)  # type: ignore[union-attr]
                        if not chunk:
                            continue
                    try:
                        if has_len:
                            self.wfile.write(chunk)
                        else:
                            self.wfile.write(f"{len(chunk):X}\r\n".encode("ascii") + chunk + b"\r\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        break
                if use_adapter:
                    tail = stream_adapter.finish()  # type: ignore[union-attr]
                    if tail:
                        try:
                            self.wfile.write(f"{len(tail):X}\r\n".encode("ascii") + tail + b"\r\n")
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                            pass
                if not has_len:
                    try:
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    except Exception:
                        pass
                gw.log("proxy", label=label, path=path, status=resp.status, ms=int((time.monotonic() - t0) * 1000))
            except Exception as e:
                gw.log("proxy_error", label=label, path=path, error=repr(e))
                try:
                    self._json(502, {"error": {"message": f"emergency upstream error: {e}", "type": "upstream_error", "code": "EMERGENCY_UPSTREAM_ERROR"}})
                except Exception:
                    pass
            finally:
                try:
                    if resp is not None:
                        resp.close()
                except Exception:
                    pass
                try:
                    if conn is not None:
                        conn.close()
                except Exception:
                    pass

    return Handler


def load_config(path: str) -> EmergencyConfig:
    with open(path, "r", encoding="utf-8") as f:
        return EmergencyConfig(json.load(f))


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Emergency stateless gateway (llama-swap passthrough)")
    ap.add_argument("--config", default="")
    ap.add_argument("--api-port", type=int, default=None)
    ap.add_argument("--public-port", type=int, default=None)
    ap.add_argument("--internal-port", type=int, default=None)
    ap.add_argument("--upstream-port", type=int, default=None)
    ap.add_argument("--api-key", default=None)
    ap.add_argument("--log-dir", default=None)
    args = ap.parse_args(argv)
    if args.config:
        cfg = load_config(args.config)
    else:
        cfg = EmergencyConfig()
    if args.api_port is not None:
        cfg.api_port = args.api_port
    if args.public_port is not None:
        cfg.public_port = args.public_port
    if args.internal_port is not None:
        cfg.internal_port = args.internal_port
    if args.upstream_port is not None:
        cfg.upstream_port = args.upstream_port
    if args.api_key is not None:
        cfg.api_key = args.api_key
    if args.log_dir is not None:
        cfg.log_dir = args.log_dir
    gw = EmergencyGateway(cfg)
    gw.start()
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        gw.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

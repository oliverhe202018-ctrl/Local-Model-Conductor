"""REIMPLEMENTED_FROM_API_CONTRACT (U05), extended in U05.1.

Not original production source.  U05.1 additions: Codex Responses API
compatibility, CUDA fault detection, model-alias rewrite, and recorder metrics.
"""
from __future__ import annotations

import http.client
import json
import os
import secrets
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from .common import append_jsonl, json_bytes, log_line, now, port_open
from .responses_compat import (
    ResponsesCompatPlan,
    ResponsesStreamAdapter,
    adapt_responses_request,
    transform_response_json,
)
from .usage_recorder import UsageRecorder, extract_usage_from_body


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

CHAT_PATHS = {
    "/v1/chat/completions",
    "/v1/completions",
    "/v1/responses",
    "/v1/messages",
}

# Signatures of a CUDA sticky / device-side fault surfaced by the upstream
# engine (Seppia / llama.cpp) through llama-swap.  Once the device hits one of
# these the engine process can no longer serve and must be unloaded + reloaded.
CUDA_FAULT_PATTERNS = (
    "cuda error",
    "cudaerror",
    "cuda_error",
    "cuda failed",
    "illegal memory access",
    "device-side assert",
    "unspecified launch failure",
    "sticky error",
    "sticky cuda",
    "cuda sticky",
    "misaligned address",
    "cuda out of memory",
    "an illegal instruction was encountered",
)


def detect_cuda_fault(chunk: bytes, status: int) -> str:
    """Return the matched CUDA fault signature for an upstream chunk, or ''."""
    if not chunk:
        return ""
    try:
        text = chunk.decode("utf-8", "replace").lower()
    except Exception:
        return ""
    if "cuda" not in text and "device-side" not in text and "illegal memory" not in text and "sticky" not in text:
        return ""
    for pat in CUDA_FAULT_PATTERNS:
        if pat in text:
            # Only treat it as an engine fault when it is carried by an error
            # envelope (HTTP error status, JSON error object or a failed
            # response event) so model prose about CUDA never triggers recovery.
            if status >= 400 or '"error"' in text or "response.failed" in text or "error:" in text:
                return pat
    return ""


class GateStats:
    KEYS = [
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
        "model_alias_rewritten",
        "kind_control",
        "kind_metadata",
        "kind_chat",
        "kind_health",
    ]

    def __init__(self):
        self._lock = threading.Lock()
        self._v = {k: 0 for k in self.KEYS}

    def inc(self, key: str, n: int = 1) -> None:
        with self._lock:
            self._v[key] = int(self._v.get(key, 0)) + int(n)

    def snapshot(self) -> Dict[str, int]:
        with self._lock:
            return dict(self._v)


class GateV2:
    def __init__(self, coordinator, config: Dict[str, Any], log_dir: Path):
        self.coordinator = coordinator
        self.config = config
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        llm = config.get("llm") or {}
        service = config.get("service") or {}
        self.upstream_host = "127.0.0.1"
        self.upstream_port = int(llm.get("gateway_port") or 19013)
        self.internal_port = int(llm.get("gate_port") or 19012)
        self.public_port = int(llm.get("public_gate_port") or 19000)
        self.wait_budget_s = float(coordinator.wait_budget_s)
        self.connect_timeout_s = float(llm.get("upstream_connect_timeout_s") or 60.0)
        self.header_timeout_s = float(llm.get("request_timeout_s") or 1800.0)
        self.request_deadline_s = float(llm.get("request_deadline_s") or 1800.0)
        self.read_slice_s = float(llm.get("read_slice_s") or 2.0)
        self.drain_cap_s = float(llm.get("drain_cap_s") or 300.0)
        self.orphan_max_s = float(llm.get("orphan_max_s") or 21600.0)
        self.swap_api_key = str(llm.get("swap_api_key") or "")
        self.lifecycle_log = Path(
            service.get("gate_lifecycle_log") or (self.log_dir / "gate_lifecycle.jsonl")
        )
        self.stats = GateStats()
        self._lock = threading.RLock()
        self._inflight: Dict[str, Dict[str, Any]] = {}
        self._orphans: Dict[str, Dict[str, Any]] = {}
        self.recorder = UsageRecorder(
            service.get("usage_db"), bool(service.get("usage_enabled", True))
        )
        self._servers: List[ThreadingHTTPServer] = []
        self._threads: List[threading.Thread] = []

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        handler = _make_handler(self)
        for port, label in ((self.internal_port, "internal"), (self.public_port, "public")):
            srv = _ReuseThreadingHTTPServer(("127.0.0.1", int(port)), handler)
            srv.daemon_threads = True
            srv.gate_label = label  # type: ignore[attr-defined]
            t = threading.Thread(
                target=srv.serve_forever,
                kwargs={"poll_interval": 0.2},
                name=f"gate-{label}-{port}",
                daemon=True,
            )
            t.start()
            self._servers.append(srv)
            self._threads.append(t)
            log_line(
                "gate",
                f"{label} listener up port={port} upstream={self.upstream_host}:{self.upstream_port}",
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
        try:
            self.recorder.close()
        except Exception:
            pass

    # ------------------------------------------------------------------ state
    def inflight_count(self) -> int:
        with self._lock:
            return len(self._inflight)

    def inflight_detail(self) -> List[Dict[str, Any]]:
        t = now()
        with self._lock:
            out = []
            for rid, rec in self._inflight.items():
                item = {
                    "rid": rid,
                    "kind": rec.get("kind"),
                    "path": rec.get("path"),
                    "age_s": round(max(0.0, t - rec.get("started_at", t)), 3),
                    "client_aborted": bool(rec.get("client_aborted")),
                }
                out.append(item)
            return out

    def orphans(self) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._orphans.values())

    def stats_snapshot(self) -> Dict[str, int]:
        return self.stats.snapshot()

    def recorder_snapshot(self) -> Dict[str, Any]:
        try:
            return self.recorder.snapshot()
        except Exception as e:  # pragma: no cover - defensive
            return {"ok": False, "error": repr(e)}

    def clocks(self) -> Dict[str, float]:
        return {
            "upstream_connect_timeout_s": self.connect_timeout_s,
            "upstream_header_timeout_s": self.header_timeout_s,
            "request_deadline_s": self.request_deadline_s,
            "client_read_slice_s": self.read_slice_s,
            "drain_cap_s": self.drain_cap_s,
            "orphan_max_s": self.orphan_max_s,
        }

    def health_payload(self, include_detail: bool = True) -> Dict[str, Any]:
        res = self.coordinator.reservation_snapshot()
        out: Dict[str, Any] = {
            "ok": True,
            "gate_port": self.internal_port,
            "public_port": self.public_port,
            "upstream_port": self.upstream_port,
            "state": self.coordinator.state,
            "inflight": self.inflight_count(),
            "ensuring": bool(getattr(self.coordinator, "ensuring", False)),
            "wait_budget_s": self.wait_budget_s,
            "stats": self.stats_snapshot(),
            "orphans": self.orphans(),
            "clocks": self.clocks(),
            "reservation": res,
            "lifecycle": self.coordinator.lifecycle_snapshot(),
            "tier": self.coordinator.current_tier(),
            "loaded_tier": self.coordinator.loaded_tier_snapshot(),
            "recorder": self.recorder_snapshot(),
        }
        if include_detail:
            out["inflight_detail"] = self.inflight_detail()
        return out

    # ------------------------------------------------------------------ requests
    def begin_request(self, rid: str, kind: str, path: str) -> None:
        with self._lock:
            self._inflight[rid] = {
                "rid": rid,
                "kind": kind,
                "path": path,
                "started_at": now(),
                "client_aborted": False,
            }

    def mark_aborted(self, rid: str) -> None:
        with self._lock:
            rec = self._inflight.get(rid)
            if rec and not rec.get("client_aborted"):
                rec["client_aborted"] = True
                rec["aborted_at"] = now()
                self._orphans[rid] = {
                    "rid": rid,
                    "kind": rec.get("kind"),
                    "path": rec.get("path"),
                    "age_s": 0.0,
                    "state": "draining",
                }
        self.stats.inc("client_aborts")
        self.stats.inc("orphaned")

    def settle_request(self, rid: str, reason: str, age_s: float) -> None:
        with self._lock:
            rec = self._inflight.pop(rid, None)
            if rec is None:
                self.stats.inc("double_settle_blocked")
                return
            was_aborted = bool(rec.get("client_aborted"))
            if was_aborted:
                self._orphans.pop(rid, None)
        if reason == "drain_timeout":
            self.stats.inc("drain_timeout")
        elif was_aborted:
            self.stats.inc("drained_after_abort")
            self.stats.inc("orphan_settled")
        else:
            self.stats.inc("settled")
        append_jsonl(
            self.lifecycle_log,
            {
                "ts": now(),
                "event": "inflight_released",
                "rid": rid,
                "kind": rec.get("kind"),
                "reason": reason,
                "age_s": round(age_s, 3),
            },
        )

    def record_lifecycle(self, event: str, **fields: Any) -> None:
        d = {"ts": now(), "event": event}
        d.update(fields)
        append_jsonl(self.lifecycle_log, d)


class _ReuseThreadingHTTPServer(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR permits ambiguous binds; disable it so a second
    # Coordinator/Gate cannot silently share a port.
    allow_reuse_address = (os.name != "nt")
    daemon_threads = True


def _make_handler(gate: GateV2):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "GateV2-Reconstructed/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:  # silence default access log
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

        # -------------------------------------------------------------- helpers
        def _send_json(self, status: int, obj: Any, extra_headers: Optional[Dict[str, str]] = None) -> None:
            body = json_bytes(obj)
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                try:
                    self.wfile.write(body)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

        def _send_text(self, status: int, text: str) -> None:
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
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

        def _read_body(self) -> bytes:
            te = (self.headers.get("Transfer-Encoding") or "").lower()
            if "chunked" in te:
                out = bytearray()
                while True:
                    line = self.rfile.readline(65536)
                    if not line:
                        break
                    size_s = line.split(b";", 1)[0].strip()
                    try:
                        size = int(size_s, 16)
                    except ValueError:
                        break
                    if size == 0:
                        # consume trailer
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

        def _path(self) -> str:
            return urlsplit(self.path).path

        def _classify(self, path: str) -> str:
            if path in ("/health", "/healthz", "/readyz"):
                return "health"
            if path.startswith("/gate/"):
                return "control"
            if path in ("/v1/models", "/v1/models/"):
                return "metadata"
            if path in CHAT_PATHS or path.startswith("/v1/embeddings"):
                return "chat"
            return "control"

        # -------------------------------------------------------------- dispatch
        def _dispatch(self) -> None:
            path = self._path()
            kind = self._classify(path)
            gate.stats.inc("requests")
            gate.stats.inc(f"kind_{kind}")

            if path in ("/health", "/healthz", "/readyz"):
                self._send_text(200, "OK")
                return
            if path in ("/gate/health", "/gate/status"):
                if self.command != "GET":
                    self._send_json(405, {"ok": False, "error": "method_not_allowed"})
                    return
                self._send_json(200, gate.health_payload(include_detail=(path == "/gate/status")))
                return
            if path.startswith("/gate/"):
                self._send_json(404, {"ok": False, "error": "not_found", "path": path})
                return

            # Read request body once for all proxied calls.
            body = self._read_body() if self.command not in ("GET", "HEAD", "OPTIONS") else b""
            parsed: Dict[str, Any] = {}
            if body:
                try:
                    obj = json.loads(body.decode("utf-8", "replace"))
                    if isinstance(obj, dict):
                        parsed = obj
                except Exception:
                    parsed = {}
            alias = str(parsed.get("model") or "")
            stream_req = bool(parsed.get("stream", False))
            has_image = _has_image(parsed)

            if kind == "chat":
                if has_image:
                    gate.stats.inc("requests_with_image")
                else:
                    gate.stats.inc("requests_text_only")
                tier = gate.coordinator.current_tier() or {}
                if has_image and not bool(tier.get("supports_vision")):
                    gate.stats.inc("vision_rejected")
                    self._send_json(
                        400,
                        {
                            "error": {
                                "message": "current tier does not support image input",
                                "type": "vision_rejected",
                                "code": "VISION_REJECTED",
                            }
                        },
                    )
                    return
                ok, err_code, err_msg = gate.coordinator.gate_ensure_for_request(
                    gate.wait_budget_s
                )
                if not ok:
                    if err_code == "reserved":
                        gate.stats.inc("refused_reserved")
                    elif err_code == "busy":
                        gate.stats.inc("refused_busy")
                    else:
                        gate.stats.inc("refused_loading")
                    code_map = {
                        "reserved": ("GPU_RESERVED", "gpu_reserved"),
                        "busy": ("GPU_BUSY_VIDEO", "gpu_busy_video"),
                        "loading": ("GPU_LLM_LOADING", "gpu_llm_loading"),
                        "unloading": ("GPU_LLM_UNLOADING", "gpu_llm_unloading"),
                    }
                    out_code, out_type = code_map.get(
                        err_code or "loading", ("GPU_UNAVAILABLE", "gpu_unavailable")
                    )
                    status = 503
                    self._send_json(
                        status,
                        {
                            "error": {
                                "message": err_msg,
                                "type": out_type,
                                "code": out_code,
                            }
                        },
                        extra_headers={"Retry-After": "2"},
                    )
                    return
                if has_image:
                    gate.stats.inc("vision_requests_forwarded")

            responses_plan: Optional[ResponsesCompatPlan] = None
            forward_body: Optional[Dict[str, Any]] = None
            if path == "/v1/responses" and parsed:
                adapted_body, responses_plan = adapt_responses_request(parsed)
                if responses_plan.rejected:
                    gate.stats.inc("responses_compat_rejected")
                    gate.record_lifecycle(
                        "responses_compat_rejected", reason=responses_plan.rejected
                    )
                    self._send_json(
                        400,
                        {
                            "error": {
                                "message": responses_plan.rejected,
                                "type": "invalid_request_error",
                                "param": "input",
                                "code": "responses_compat_rejected",
                            }
                        },
                    )
                    return
                if responses_plan.adapted and isinstance(adapted_body, dict):
                    gate.stats.inc("responses_compat_adapted")
                    gate.record_lifecycle(
                        "responses_compat_adapted",
                        reasons=list(responses_plan.reasons[:24]),
                        custom_tools=sorted(responses_plan.custom_tool_names),
                    )
                    body = json_bytes(adapted_body)
                    forward_body = adapted_body if isinstance(adapted_body, dict) else None

            # Alias -> active tier model.  Clients (Codex relay, Hermes, Open
            # WebUI) always address `local-coder`; llama-swap's `local-coder`
            # alias points at qwen4-35b-256k, NOT at the tier the coordinator
            # currently serves.  Forwarding the alias verbatim would make
            # llama-swap swap models behind the coordinator's back, so the
            # gate rewrites the configured alias to the active tier model.
            if kind == "chat" and parsed and parsed.get("model"):
                req_model = str(parsed.get("model") or "")
                alias_cfg = str(getattr(gate.coordinator, "model_alias", "") or "")
                if req_model == alias_cfg:
                    tier = gate.coordinator.current_tier() or {}
                    tier_model = str(tier.get("model") or "")
                    if tier_model and tier_model != req_model:
                        base_obj = dict(forward_body if forward_body is not None else parsed)
                        base_obj["model"] = tier_model
                        body = json_bytes(base_obj)
                        forward_body = base_obj
                        gate.stats.inc("model_alias_rewritten")
                        gate.record_lifecycle("model_alias_rewrite", requested=req_model, forwarded=tier_model)

            self._proxy(path, kind, body, parsed, alias, stream_req, responses_plan)

        def _proxy(
            self,
            path: str,
            kind: str,
            body: bytes,
            parsed: Dict[str, Any],
            alias: str,
            stream_req: bool,
            plan: Optional[ResponsesCompatPlan] = None,
        ) -> None:
            self._pending_body = body
            rid = secrets.token_hex(8)
            started = now()
            t0 = time.monotonic()
            track = kind == "chat"
            if track:
                gate.begin_request(rid, kind, path)
            gate.record_lifecycle("request_start", rid=rid, kind=kind, path=path)

            stream_adapter: Optional[ResponsesStreamAdapter] = None
            transform_json = False
            if path == "/v1/responses" and plan is not None and plan.custom_tool_names:
                if stream_req:
                    stream_adapter = ResponsesStreamAdapter(plan)
                else:
                    transform_json = True

            client = (
                self.headers.get("X-LLM-Client")
                or self.headers.get("User-Agent")
                or "unknown"
            )
            endpoint = path
            status: Optional[int] = None
            first_byte_at: Optional[float] = None
            chunks_buf = bytearray()
            buf_cap = 4 * 1024 * 1024
            resp_obj: Optional[http.client.HTTPResponse] = None
            conn: Optional[http.client.HTTPConnection] = None
            headers_sent = False
            client_alive = True
            settle_reason = "eof"
            aborted_at: Optional[float] = None
            error_text = ""
            out_chunked = True
            fault_reported = False

            def _emit(data: bytes) -> None:
                nonlocal client_alive, aborted_at
                if not data or not client_alive:
                    return
                try:
                    if out_chunked:
                        self.wfile.write(f"{len(data):X}\r\n".encode("ascii") + data + b"\r\n")
                    else:
                        self.wfile.write(data)
                    self.wfile.flush()
                except (
                    BrokenPipeError,
                    ConnectionResetError,
                    ConnectionAbortedError,
                    OSError,
                ):
                    client_alive = False
                    aborted_at = time.monotonic()
                    gate.mark_aborted(rid)

            try:
                up_headers = self._upstream_headers()
                conn = http.client.HTTPConnection(
                    gate.upstream_host, gate.upstream_port, timeout=gate.connect_timeout_s
                )
                conn.connect()
                try:
                    conn.sock.settimeout(gate.header_timeout_s)
                except Exception:
                    pass
                conn.request(self.command, self.path, body=body if body else None, headers=up_headers)
                resp_obj = conn.getresponse()
                status = int(resp_obj.status)
                gate.record_lifecycle(
                    "upstream_headers",
                    rid=rid,
                    status=status,
                    elapsed_ms=int((time.monotonic() - t0) * 1000),
                )
                has_len = resp_obj.length is not None and not stream_req and not transform_json
                out_chunked = not has_len
                self._send_upstream_headers(resp_obj, stream_req, force_chunked=transform_json)
                headers_sent = True
                deadline = t0 + gate.request_deadline_s
                while True:
                    if time.monotonic() > deadline:
                        settle_reason = "deadline"
                        gate.stats.inc("deadline_exceeded")
                        break
                    try:
                        chunk = resp_obj.read1(4096) if hasattr(resp_obj, "read1") else resp_obj.read(4096)
                    except (socket.timeout, TimeoutError):
                        settle_reason = "deadline"
                        gate.stats.inc("deadline_exceeded")
                        break
                    if not chunk:
                        break
                    if first_byte_at is None:
                        first_byte_at = now()
                    if transform_json:
                        # U05.2: a non-stream Responses body that needs the
                        # custom-tool rewrite must be buffered in full; capping
                        # it would silently truncate the JSON response.
                        chunks_buf.extend(chunk)
                    elif len(chunks_buf) + len(chunk) <= buf_cap:
                        chunks_buf.extend(chunk)
                    else:
                        # keep tail where SSE usage / final JSON usually lives
                        keep = 512 * 1024
                        chunks_buf = bytearray(chunks_buf[-keep:] + chunk)
                    if not fault_reported:
                        sig = detect_cuda_fault(chunk, status)
                        if sig:
                            fault_reported = True
                            gate.stats.inc("cuda_faults")
                            gate.record_lifecycle("cuda_fault_detected", rid=rid, signature=sig, status=status)
                            try:
                                gate.coordinator.begin_cuda_fault(sig, rid)
                                threading.Thread(
                                    target=gate.coordinator.run_cuda_recovery,
                                    args=(sig, rid),
                                    name="cuda-recovery",
                                    daemon=True,
                                ).start()
                            except Exception as fe:
                                gate.record_lifecycle("cuda_fault_handler_error", rid=rid, error=repr(fe))
                    if transform_json:
                        continue  # buffer; transformed body is sent after EOF
                    if stream_adapter is not None:
                        _emit(stream_adapter.feed(chunk))
                    else:
                        _emit(chunk)
                    if not client_alive and aborted_at is not None:
                        if time.monotonic() - aborted_at > gate.drain_cap_s:
                            settle_reason = "drain_timeout"
                            break
                if client_alive and headers_sent:
                    if transform_json:
                        try:
                            obj = json.loads(bytes(chunks_buf).decode("utf-8", "replace"))
                            obj = transform_response_json(obj, plan) if plan is not None else obj
                            _emit(json.dumps(obj, ensure_ascii=False).encode("utf-8"))
                        except Exception:
                            _emit(bytes(chunks_buf))
                    elif stream_adapter is not None:
                        _emit(stream_adapter.finish())
                    if out_chunked:
                        try:
                            self.wfile.write(b"0\r\n\r\n")
                            self.wfile.flush()
                        except Exception:
                            pass
            except Exception as e:
                error_text = str(e)
                gate.stats.inc("upstream_error")
                gate.record_lifecycle("proxy_error", rid=rid, error=repr(e))
                status = status or 502
                try:
                    gate.coordinator.note_upstream_down(error_text)
                except Exception:
                    pass
                if not headers_sent and client_alive:
                    self._send_json(
                        502,
                        {
                            "error": {
                                "message": f"upstream gateway error: {error_text}",
                                "type": "upstream_error",
                                "code": "UPSTREAM_ERROR",
                            }
                        },
                    )
            finally:
                try:
                    if resp_obj is not None:
                        resp_obj.close()
                except Exception:
                    pass
                try:
                    if conn is not None:
                        conn.close()
                except Exception:
                    pass
                age_s = time.monotonic() - t0
                if track:
                    gate.settle_request(rid, settle_reason, age_s)
                    usage, resp_model = extract_usage_from_body(bytes(chunks_buf), stream_req)
                    latency_ms = max(1, int(age_s * 1000))
                    ttft_ms = (
                        max(1, int((first_byte_at - started) * 1000))
                        if first_byte_at is not None
                        else None
                    )
                    gate.recorder.record(
                        ts=started,
                        ts_end=now(),
                        alias=alias,
                        model=resp_model or str(parsed.get("model") or ""),
                        client=client,
                        endpoint=endpoint,
                        stream=stream_req,
                        status=status,
                        usage=usage,
                        ttft_ms=ttft_ms,
                        latency_ms=latency_ms,
                        error=error_text,
                        rid=rid,
                    )
                    append_jsonl(
                        gate.log_dir / "llm_requests.jsonl",
                        {
                            "ts": started,
                            "request": {
                                "rid": rid,
                                "path": path,
                                "model": alias,
                                "stream": stream_req,
                                "client": client,
                            },
                            "response": {
                                "status": status,
                                "latency_ms": latency_ms,
                                "ttft_ms": ttft_ms,
                                "model": resp_model,
                                "usage": usage,
                                "error": error_text,
                            },
                        },
                    )

        def _upstream_headers(self) -> Dict[str, str]:
            out: Dict[str, str] = {}
            for k, v in self.headers.items():
                lk = k.lower()
                if lk in HOP_BY_HOP or lk in ("host", "authorization", "x-api-key", "content-length"):
                    continue
                out[k] = v
            if gate.swap_api_key:
                out["Authorization"] = f"Bearer {gate.swap_api_key}"
                out["x-api-key"] = gate.swap_api_key
            if self.command not in ("GET", "HEAD", "OPTIONS"):
                out["Content-Length"] = str(len(self._pending_body))
            out["Host"] = f"{gate.upstream_host}:{gate.upstream_port}"
            out["Connection"] = "close"
            return out

        def _send_upstream_headers(
            self, resp: http.client.HTTPResponse, stream_req: bool, force_chunked: bool = False
        ) -> None:
            self.send_response_only(resp.status, resp.reason)
            has_len = resp.length is not None and not stream_req and not force_chunked
            for k, v in resp.getheaders():
                lk = k.lower()
                if lk in HOP_BY_HOP or lk in ("server", "date"):
                    continue
                if lk == "content-length":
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

    return Handler


def _has_image(obj: Any) -> bool:
    try:
        text = json.dumps(obj, ensure_ascii=False)
    except Exception:
        return False
    return '"image_url"' in text or '"input_image"' in text or '"image"' in text and '"type"' in text

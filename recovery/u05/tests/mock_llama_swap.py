#!/usr/bin/env python3
"""Mock llama-swap + mock Seppia tier servers for isolated U05 tests.

Simulates the exact admin and inference surfaces exercised by the reconstructed
Coordinator/GateV2:
  GET  /health
  GET  /v1/models              (API key checked when configured)
  POST /v1/chat/completions    (streaming SSE + non-streaming)
  POST /api/models/pause
  POST /unload                 (closes the loaded tier listener)
  POST /api/models/unload/{id}
  GET  /__admin/state          (test-only introspection)
  POST /__admin/fail           (test-only failure injection)
"""
from __future__ import annotations

import argparse
import json
import signal
import socket
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit


def responses_input_chars(req: Dict[str, Any]) -> int:
    """Total characters of input text/output/arguments actually received."""
    total = 0
    for it in req.get("input") or []:
        if not isinstance(it, dict):
            if isinstance(it, str):
                total += len(it)
            continue
        c = it.get("content")
        if isinstance(c, list):
            for p in c:
                if isinstance(p, dict) and isinstance(p.get("text"), str):
                    total += len(p["text"])
        elif isinstance(c, str):
            total += len(c)
        for key in ("output", "arguments", "input"):
            v = it.get(key)
            if isinstance(v, str):
                total += len(v)
    return total


class ReuseServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class MockState:
    def __init__(
        self,
        tiers: Dict[str, int],
        api_key: str,
        load_delay: float,
        response_delay: float,
        stream_delay: float,
        unload_delay: float = 0.0,
    ):
        self.tiers = tiers
        self.api_key = api_key
        self.load_delay = load_delay
        self.response_delay = response_delay
        self.stream_delay = stream_delay
        self.unload_delay = unload_delay
        self.lock = threading.RLock()
        self.loaded_model: Optional[str] = None
        self.tier_servers: Dict[str, ThreadingHTTPServer] = {}
        self.tier_threads: Dict[str, threading.Thread] = {}
        self.requests = 0
        self.chat_requests = 0
        self.sse_completed = 0
        self.paused = False
        self.fail_chat_remaining = 0
        self.active_chat = 0
        self.max_active_chat = 0
        self.keys_seen: List[str] = []
        self.last_request: Dict[str, Any] = {}
        self.unload_calls = 0
        self.pause_calls = 0
        self.chat_models: List[str] = []
        # U05.1: Responses API surface + CUDA fault injection
        self.responses_requests_total = 0
        self.responses_requests: List[Dict[str, Any]] = []
        self.responses_sse_completed = 0
        self.cuda_fail_remaining = 0

    def resolve_model(self, model: str) -> str:
        if model in self.tiers:
            return model
        if model in ("local-coder", "seppia-qwen4") and self.tiers:
            return next(iter(self.tiers.keys()))
        if self.tiers:
            return next(iter(self.tiers.keys()))
        return model

    def ensure_loaded(self, model: str) -> None:
        model = self.resolve_model(model)
        with self.lock:
            if self.loaded_model == model and model in self.tier_servers:
                return
            # close other tier listeners first
            for k in list(self.tier_servers.keys()):
                if k != model:
                    self._close_tier_locked(k)
            port = int(self.tiers[model])
            srv = ReuseServer(("127.0.0.1", port), _make_tier_handler(self, model))
            t = threading.Thread(
                target=srv.serve_forever,
                kwargs={"poll_interval": 0.1},
                name=f"mock-tier-{model}",
                daemon=True,
            )
            t.start()
            self.tier_servers[model] = srv
            self.tier_threads[model] = t
            self.loaded_model = model
        time.sleep(max(0.0, self.load_delay))

    def unload_all(self) -> None:
        with self.lock:
            for k in list(self.tier_servers.keys()):
                self._close_tier_locked(k)
            self.loaded_model = None

    def _close_tier_locked(self, model: str) -> None:
        srv = self.tier_servers.pop(model, None)
        self.tier_threads.pop(model, None)
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass

    def snapshot(self) -> Dict[str, Any]:
        with self.lock:
            return {
                "loaded_model": self.loaded_model,
                "tier_open": sorted(self.tier_servers.keys()),
                "tiers": self.tiers,
                "requests": self.requests,
                "chat_requests": self.chat_requests,
                "sse_completed": self.sse_completed,
                "paused": self.paused,
                "pause_calls": self.pause_calls,
                "unload_calls": self.unload_calls,
                "fail_chat_remaining": self.fail_chat_remaining,
                "active_chat": self.active_chat,
                "max_active_chat": self.max_active_chat,
                "keys_seen": list(self.keys_seen[-10:]),
                "last_request": dict(self.last_request),
                "chat_models": list(self.chat_models[-20:]),
                "responses_requests_total": self.responses_requests_total,
                "responses_sse_completed": self.responses_sse_completed,
                "cuda_fail_remaining": self.cuda_fail_remaining,
                "last_responses_request": dict(self.responses_requests[-1]) if self.responses_requests else {},
            }


def _make_tier_handler(state: MockState, model: str):
    class TierHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/health":
                body = json.dumps({"ok": True, "model": model, "loaded": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                return
            body = b'{"error":"not_found"}'
            self.send_response(404)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

    return TierHandler


def _make_gateway_handler(state: MockState):
    class GatewayHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def _json(self, status: int, obj: Any):
            body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                self.wfile.write(body)
                self.wfile.flush()
            except Exception:
                pass

        def _body(self) -> bytes:
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            return self.rfile.read(n) if n > 0 else b""

        def _check_key(self) -> bool:
            if not state.api_key:
                return True
            auth = self.headers.get("Authorization") or ""
            xkey = self.headers.get("x-api-key") or ""
            key = auth[7:] if auth.lower().startswith("bearer ") else xkey
            with state.lock:
                state.keys_seen.append(key)
            return key == state.api_key

        def do_GET(self):
            path = urlsplit(self.path).path
            with state.lock:
                state.requests += 1
            if path == "/health":
                self._json(200, {"ok": True})
                return
            if path == "/__admin/state":
                self._json(200, state.snapshot())
                return
            if path == "/v1/models":
                if not self._check_key():
                    self._json(401, {"error": {"message": "invalid api key"}})
                    return
                data = []
                for model, port in state.tiers.items():
                    data.append(
                        {
                            "id": model,
                            "object": "model",
                            "owned_by": "mock-llama-swap",
                            "status": {"value": "loaded" if state.loaded_model == model else "unloaded"},
                        }
                    )
                data.append(
                    {
                        "id": "local-coder",
                        "object": "model",
                        "owned_by": "mock-llama-swap",
                        "meta": {"llamaswap": {"modelID": next(iter(state.tiers), ""), "type": "alias"}},
                        "status": {"value": "loaded" if state.loaded_model else "unloaded"},
                    }
                )
                self._json(200, {"object": "list", "data": data})
                return
            self._json(404, {"error": "not_found"})

        def do_POST(self):
            path = urlsplit(self.path).path
            raw = self._body()
            with state.lock:
                state.requests += 1
            if path == "/__admin/fail":
                try:
                    obj = json.loads(raw.decode("utf-8") or "{}")
                except Exception:
                    obj = {}
                with state.lock:
                    state.fail_chat_remaining = int(obj.get("count") or 1)
                self._json(200, {"ok": True, "fail_chat_remaining": state.fail_chat_remaining})
                return
            if path == "/__admin/cuda_fault":
                try:
                    obj = json.loads(raw.decode("utf-8") or "{}")
                except Exception:
                    obj = {}
                with state.lock:
                    state.cuda_fail_remaining = int(obj.get("count") or 1)
                self._json(200, {"ok": True, "cuda_fail_remaining": state.cuda_fail_remaining})
                return
            if path == "/api/models/pause":
                with state.lock:
                    state.paused = True
                    state.pause_calls += 1
                self._json(200, {"ok": True, "paused": True})
                return
            if path in ("/api/models/resume",):
                with state.lock:
                    state.paused = False
                self._json(200, {"ok": True})
                return
            if path == "/unload" or path.startswith("/api/models/unload"):
                if not self._check_key():
                    self._json(401, {"error": {"message": "invalid api key"}})
                    return
                if state.unload_delay > 0:
                    time.sleep(state.unload_delay)
                with state.lock:
                    state.unload_calls += 1
                state.unload_all()
                self._json(200, {"ok": True, "unloaded": True})
                return
            if path == "/v1/chat/completions":
                self._chat(raw)
                return
            if path == "/v1/responses":
                self._responses(raw)
                return
            self._json(404, {"error": "not_found"})

        def _chat(self, raw: bytes):
            if not self._check_key():
                self._json(401, {"error": {"message": "invalid api key"}})
                return
            try:
                req = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                req = {}
            model = str(req.get("model") or "local-coder")
            model = state.resolve_model(model)
            stream = bool(req.get("stream", False))
            with state.lock:
                state.chat_requests += 1
                state.chat_models.append(model)
                state.last_request = {
                    "path": "/v1/chat/completions",
                    "model": model,
                    "stream": stream,
                    "has_auth": bool(self.headers.get("Authorization")),
                    "x_llm_client": self.headers.get("X-LLM-Client") or "",
                }
                state.active_chat += 1
                state.max_active_chat = max(state.max_active_chat, state.active_chat)
                fail = state.fail_chat_remaining > 0
                if fail:
                    state.fail_chat_remaining -= 1
                cuda_fail = (not fail) and state.cuda_fail_remaining > 0
                if cuda_fail:
                    state.cuda_fail_remaining -= 1
            try:
                if fail:
                    self._json(503, {"error": {"message": "mock injected failure", "type": "mock_failure"}})
                    return
                if cuda_fail:
                    self._json(
                        500,
                        {
                            "error": {
                                "message": "CUDA error: an illegal memory access was encountered (sticky)",
                                "type": "server_error",
                            }
                        },
                    )
                    return
                state.ensure_loaded(model)
                rid = "chatcmpl-mock-" + uuid.uuid4().hex[:12]
                if not stream:
                    time.sleep(max(0.0, state.response_delay))
                    self._json(
                        200,
                        {
                            "id": rid,
                            "object": "chat.completion",
                            "model": model,
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {"role": "assistant", "content": "pong"},
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {
                                "prompt_tokens": 10,
                                "completion_tokens": 2,
                                "total_tokens": 12,
                                "prompt_tokens_details": {"cached_tokens": 0},
                                "completion_tokens_details": {"reasoning_tokens": 0},
                            },
                        },
                    )
                    return
                # Streaming SSE with chunked transfer framing, one chunk per delay.
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Connection", "close")
                self.end_headers()
                events = [
                    {
                        "id": rid,
                        "object": "chat.completion.chunk",
                        "model": model,
                        "choices": [{"index": 0, "delta": {"role": "assistant", "content": "po"}, "finish_reason": None}],
                    },
                    {
                        "id": rid,
                        "object": "chat.completion.chunk",
                        "model": model,
                        "choices": [{"index": 0, "delta": {"content": "ng"}, "finish_reason": None}],
                    },
                    {
                        "id": rid,
                        "object": "chat.completion.chunk",
                        "model": model,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        "usage": {
                            "prompt_tokens": 10,
                            "completion_tokens": 2,
                            "total_tokens": 12,
                            "prompt_tokens_details": {"cached_tokens": 0},
                            "completion_tokens_details": {"reasoning_tokens": 0},
                        },
                    },
                ]
                try:
                    for ev in events:
                        payload = ("data: " + json.dumps(ev, separators=(",", ":")) + "\n\n").encode("utf-8")
                        self.wfile.write(f"{len(payload):X}\r\n".encode("ascii") + payload + b"\r\n")
                        self.wfile.flush()
                        time.sleep(max(0.0, state.stream_delay))
                    done = b"data: [DONE]\n\n"
                    self.wfile.write(f"{len(done):X}\r\n".encode("ascii") + done + b"\r\n")
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                    with state.lock:
                        state.sse_completed += 1
                except Exception:
                    pass
            finally:
                with state.lock:
                    state.active_chat = max(0, state.active_chat - 1)

        # ---------------------------------------------------------- /v1/responses
        def _responses(self, raw: bytes):
            """Minimal Seppia v0.7.0-like /v1/responses mock.

            Validates the request the same way the live Seppia binary does
            (rejects custom tools / custom_tool_call / agent_message items) so
            the isolated tests prove GateV2 really adapted the payload.
            """
            if not self._check_key():
                self._json(401, {"error": {"message": "invalid api key"}})
                return
            try:
                req = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                req = {}
            with state.lock:
                state.responses_requests_total += 1
                state.responses_requests.append(
                    {
                        "model": req.get("model"),
                        "stream": bool(req.get("stream", False)),
                        "tool_types": [t.get("type") for t in (req.get("tools") or []) if isinstance(t, dict)],
                        "tool_names": [t.get("name") for t in (req.get("tools") or []) if isinstance(t, dict)],
                        "input_types": [it.get("type") for it in (req.get("input") or []) if isinstance(it, dict)]
                        if isinstance(req.get("input"), list)
                        else ["str"],
                        "input_len": len(req.get("input") or []),
                        "has_instructions": bool(req.get("instructions")),
                        "input_chars": responses_input_chars(req),
                        "has_truncation_marker": "[truncated" in raw.decode("utf-8", "replace"),
                    }
                )
                cuda_fail = state.cuda_fail_remaining > 0
                if cuda_fail:
                    state.cuda_fail_remaining -= 1
            if cuda_fail:
                self._json(
                    500,
                    {
                        "error": {
                            "message": "CUDA error: an illegal memory access was encountered (sticky)",
                            "type": "server_error",
                        }
                    },
                )
                return
            # Seppia-strict validation
            for t in req.get("tools") or []:
                if isinstance(t, dict) and t.get("type") != "function":
                    self._json(
                        400,
                        {
                            "error": {
                                "message": f"unsupported tool type: {t.get('type')}",
                                "type": "invalid_request_error",
                                "param": "tools",
                                "code": 400,
                            }
                        },
                    )
                    return
            inp = req.get("input")
            if isinstance(inp, list):
                for it in inp:
                    if isinstance(it, dict) and it.get("type") not in (
                        "message",
                        "function_call",
                        "function_call_output",
                        "reasoning",
                    ):
                        self._json(
                            400,
                            {
                                "error": {
                                    "message": f"unsupported input item type: {it.get('type')}",
                                    "type": "invalid_request_error",
                                    "param": "input",
                                    "code": 400,
                                }
                            },
                        )
                        return

            tool_names = [t.get("name") for t in (req.get("tools") or []) if isinstance(t, dict)]
            text = _flatten_responses_input(inp)
            stream = bool(req.get("stream", False))
            rid = "resp_mock_" + uuid.uuid4().hex[:10]
            output = []
            if "PATCH_ME" in text and "apply_patch" in tool_names:
                patch = "*** Begin Patch\n*** Add File: x.txt\n+hi\n*** End Patch"
                output.append(
                    {
                        "id": "fc_" + uuid.uuid4().hex[:8],
                        "type": "function_call",
                        "status": "completed",
                        "call_id": "call_" + uuid.uuid4().hex[:12],
                        "name": "apply_patch",
                        "arguments": json.dumps({"input": patch}, ensure_ascii=False),
                    }
                )
            elif "CALL_TOOL" in text and tool_names:
                output.append(
                    {
                        "id": "fc_" + uuid.uuid4().hex[:8],
                        "type": "function_call",
                        "status": "completed",
                        "call_id": "call_" + uuid.uuid4().hex[:12],
                        "name": tool_names[0],
                        "arguments": "{}",
                    }
                )
            else:
                output.append(
                    {
                        "id": "msg_" + uuid.uuid4().hex[:8],
                        "type": "message",
                        "status": "completed",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "mock-ok", "annotations": []}],
                    }
                )
            usage = {
                "input_tokens": 11,
                "input_tokens_details": {"cached_tokens": 0},
                "output_tokens": 3,
                "output_tokens_details": {"reasoning_tokens": 0},
                "total_tokens": 14,
            }
            if not stream:
                self._json(
                    200,
                    {
                        "id": rid,
                        "object": "response",
                        "created_at": int(time.time()),
                        "status": "completed",
                        "model": "qwen4-abliterated-vision-256k",
                        "output": output,
                        "usage": usage,
                    },
                )
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            seq = 0

            def emit(ev: str, data: Dict[str, Any]):
                nonlocal seq
                data = dict(data)
                data.setdefault("sequence_number", seq)
                seq += 1
                payload = (f"event: {ev}\ndata: " + json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n\n").encode("utf-8")
                self.wfile.write(f"{len(payload):X}\r\n".encode("ascii") + payload + b"\r\n")
                self.wfile.flush()
                time.sleep(max(0.0, state.stream_delay))

            try:
                emit("response.created", {"type": "response.created", "response": {"id": rid, "object": "response", "status": "in_progress", "output": []}})
                emit("response.in_progress", {"type": "response.in_progress", "response": {"id": rid, "object": "response", "status": "in_progress", "output": []}})
                item = output[0]
                if item["type"] == "function_call":
                    emit(
                        "response.output_item.added",
                        {
                            "type": "response.output_item.added",
                            "output_index": 0,
                            "item": {
                                "id": item["id"],
                                "type": "function_call",
                                "status": "in_progress",
                                "call_id": item["call_id"],
                                "name": item["name"],
                                "arguments": "",
                            },
                        },
                    )
                    args = item["arguments"]
                    for i in range(0, len(args), 12):
                        emit(
                            "response.function_call_arguments.delta",
                            {
                                "type": "response.function_call_arguments.delta",
                                "item_id": item["id"],
                                "output_index": 0,
                                "delta": args[i : i + 12],
                            },
                        )
                    emit(
                        "response.function_call_arguments.done",
                        {
                            "type": "response.function_call_arguments.done",
                            "item_id": item["id"],
                            "output_index": 0,
                            "arguments": args,
                        },
                    )
                    emit("response.output_item.done", {"type": "response.output_item.done", "output_index": 0, "item": item})
                else:
                    emit(
                        "response.output_item.added",
                        {
                            "type": "response.output_item.added",
                            "output_index": 0,
                            "item": {"id": item["id"], "type": "message", "status": "in_progress", "role": "assistant", "content": []},
                        },
                    )
                    emit(
                        "response.content_part.added",
                        {
                            "type": "response.content_part.added",
                            "item_id": item["id"],
                            "output_index": 0,
                            "content_index": 0,
                            "part": {"type": "output_text", "text": "", "annotations": []},
                        },
                    )
                    emit(
                        "response.output_text.delta",
                        {"type": "response.output_text.delta", "item_id": item["id"], "output_index": 0, "content_index": 0, "delta": "mock-ok"},
                    )
                    emit(
                        "response.output_text.done",
                        {"type": "response.output_text.done", "item_id": item["id"], "output_index": 0, "content_index": 0, "text": "mock-ok"},
                    )
                    emit(
                        "response.content_part.done",
                        {
                            "type": "response.content_part.done",
                            "item_id": item["id"],
                            "output_index": 0,
                            "content_index": 0,
                            "part": {"type": "output_text", "text": "mock-ok", "annotations": []},
                        },
                    )
                    emit("response.output_item.done", {"type": "response.output_item.done", "output_index": 0, "item": item})
                emit(
                    "response.completed",
                    {
                        "type": "response.completed",
                        "response": {
                            "id": rid,
                            "object": "response",
                            "status": "completed",
                            "model": "qwen4-abliterated-vision-256k",
                            "output": output,
                            "usage": usage,
                        },
                    },
                )
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
                with state.lock:
                    state.responses_sse_completed += 1
            except Exception:
                pass

    return GatewayHandler


def _flatten_responses_input(inp: Any) -> str:
    if isinstance(inp, str):
        return inp
    parts: List[str] = []
    if isinstance(inp, list):
        for it in inp:
            if not isinstance(it, dict):
                continue
            if it.get("type") == "message":
                c = it.get("content")
                if isinstance(c, str):
                    parts.append(c)
                elif isinstance(c, list):
                    for p in c:
                        if isinstance(p, dict) and isinstance(p.get("text"), str):
                            parts.append(p["text"])
            elif it.get("type") == "function_call":
                parts.append(str(it.get("arguments") or ""))
            elif it.get("type") == "function_call_output":
                parts.append(str(it.get("output") or ""))
    return "\n".join(parts)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--gateway-port", type=int, required=True)
    ap.add_argument("--tiers", required=True, help="comma list model=port")
    ap.add_argument("--api-key", default="")
    ap.add_argument("--load-delay", type=float, default=0.05)
    ap.add_argument("--response-delay", type=float, default=0.05)
    ap.add_argument("--stream-delay", type=float, default=0.12)
    ap.add_argument("--unload-delay", type=float, default=0.0)
    args = ap.parse_args()
    tiers: Dict[str, int] = {}
    for item in args.tiers.split(","):
        if not item.strip():
            continue
        k, v = item.split("=", 1)
        tiers[k.strip()] = int(v.strip())
    state = MockState(tiers, args.api_key, args.load_delay, args.response_delay, args.stream_delay, args.unload_delay)
    srv = ReuseServer(("127.0.0.1", args.gateway_port), _make_gateway_handler(state))
    print(f"mock_llama_swap up gateway={args.gateway_port} tiers={tiers}", flush=True)

    def _stop(_sig, _frm):
        threading.Thread(target=srv.shutdown, daemon=True).start()

    for sig in (getattr(signal, "SIGINT", None), getattr(signal, "SIGTERM", None)):
        if sig is not None:
            try:
                signal.signal(sig, _stop)
            except Exception:
                pass
    try:
        srv.serve_forever(poll_interval=0.1)
    finally:
        state.unload_all()
        srv.server_close()


if __name__ == "__main__":
    main()

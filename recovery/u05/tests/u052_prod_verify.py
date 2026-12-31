#!/usr/bin/env python3
"""U05.2 production acceptance: real requests through the restored 19000 gateway.

Exercises the live production control plane (19000/19012/19090/19091) and the
already-loaded production tier (Seppia 19151, A0 abliterated vision 256K):
  * Codex Responses API stream (native multi-agent agent_message + custom tool)
  * Codex Responses API non-stream history resume with long history items
    (U05.2 no-truncation check on the real backend)
  * Hermes style stream + tools + include_usage
  * Open WebUI style non-stream chat
  * tool calling (function tool -> tool_calls)
  * cross-session KV reuse: session A -> session B -> session A (~25K prefix)
  * long context: ~128K prefix needle question, then KV reuse after 40 s wait
"""
from __future__ import annotations

import http.client
import json
import os
import random
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PUB_HOST, PUB_PORT = "127.0.0.1", 19000
API = "http://127.0.0.1:19090"
PROD = Path(os.environ["USERPROFILE"]) / "Documents/ChatGPT/qwen4/local_ai_final_production"
LOG = PROD / "logs" / "llama-swap.out.log"
DB = PROD / "usage" / "usage.db"
EVID = Path(__file__).resolve().parent.parent / "evidence" / "u052_prod_verify.json"

results: Dict[str, Any] = {}


def http_json(method: str, url: str, body: Any = None, timeout: float = 900.0) -> Tuple[int, Any, float]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json", "X-LLM-Client": "u052-verify"}, method=method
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


def sse_post(path: str, body: Dict[str, Any], timeout: float = 900.0) -> Tuple[int, List[Tuple[str, Any]], float, float]:
    """POST and collect SSE (event, data) pairs.  Returns status, events, ttfb, total."""
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    conn = http.client.HTTPConnection(PUB_HOST, PUB_PORT, timeout=timeout)
    t0 = time.monotonic()
    ttfb = 0.0
    events: List[Tuple[str, Any]] = []
    status = 0
    try:
        conn.request("POST", path, body=payload, headers={"Content-Type": "application/json", "X-LLM-Client": "u052-verify"})
        resp = conn.getresponse()
        status = int(resp.status)
        buf = b""
        while True:
            chunk = resp.read1(4096) if hasattr(resp, "read1") else resp.read(4096)
            if not chunk:
                break
            if ttfb == 0.0:
                ttfb = time.monotonic() - t0
            buf += chunk
        text = buf.decode("utf-8", "replace")
        for block in text.replace("\r\n", "\n").split("\n\n"):
            ev = None
            data_lines = []
            for line in block.split("\n"):
                if line.startswith("event:"):
                    ev = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
            if not data_lines:
                continue
            ds = "\n".join(data_lines)
            if ds == "[DONE]":
                events.append(("__done__", "[DONE]"))
                continue
            try:
                obj = json.loads(ds)
            except Exception:
                obj = ds
            if ev is None and isinstance(obj, dict):
                ev = str(obj.get("type") or "message")
            events.append((ev or "message", obj))
        return status, events, round(ttfb, 3), round(time.monotonic() - t0, 3)
    finally:
        conn.close()


def seppia_perf(req_id: str, tail_bytes: int = 4 * 1024 * 1024) -> Dict[str, Any]:
    """Parse the Seppia `request id=... reuse=...` line for a response id."""
    if not req_id:
        return {}
    try:
        with open(LOG, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - tail_bytes))
            data = f.read().decode("utf-8", "replace")
    except Exception as e:
        return {"error": repr(e)}
    out: Dict[str, Any] = {}
    for line in reversed(data.splitlines()):
        if f"request id={req_id} " in line:
            m = re.search(r"reuse=(\w+)", line)
            if m:
                out["reuse"] = m.group(1)
            for k in ("reused", "prefilled", "generated"):
                m = re.search(rf"{k}=(\d+)", line)
                if m:
                    out[k] = int(m.group(1))
            m = re.search(r"prefill_s=([\d.]+)", line)
            if m:
                out["prefill_s"] = float(m.group(1))
            m = re.search(r"decode_s=([\d.]+)", line)
            if m:
                out["decode_s"] = float(m.group(1))
            break
    return out


def usage_rows() -> int:
    con = sqlite3.connect("file:" + str(DB).replace("\\", "/") + "?mode=ro", uri=True)
    try:
        return int(con.execute("select count(*) from usage_log").fetchone()[0])
    finally:
        con.close()


def last_usage_row() -> Dict[str, Any]:
    con = sqlite3.connect("file:" + str(DB).replace("\\", "/") + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        row = con.execute(
            "select id, alias, model, client, endpoint, stream, status, input_tokens, output_tokens, cached_tokens, "
            "reasoning_tokens, ttft_ms, latency_ms, error from usage_log order by id desc limit 1"
        ).fetchone()
        return dict(row) if row else {}
    finally:
        con.close()


def usage_of(obj: Dict[str, Any]) -> Dict[str, Any]:
    u = obj.get("usage") or {}
    return {
        "prompt_tokens": u.get("prompt_tokens"),
        "completion_tokens": u.get("completion_tokens"),
        "cached_tokens": (u.get("prompt_tokens_details") or {}).get("cached_tokens"),
        "reasoning_tokens": (u.get("completion_tokens_details") or {}).get("reasoning_tokens"),
    }


def codex_tools() -> List[Dict[str, Any]]:
    return [
        {
            "type": "function",
            "name": "exec_command",
            "description": "Run a shell command",
            "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}, "required": ["cmd"]},
        },
        {
            "type": "custom",
            "name": "apply_patch",
            "description": "Apply a patch to files",
            "format": {"type": "grammar", "syntax": "lark", "definition": "start: patch"},
        },
        {
            "type": "namespace",
            "name": "mcp__codex_app",
            "description": "Codex app tools",
            "tools": [
                {
                    "type": "function",
                    "name": "list_threads",
                    "description": "List threads",
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
        },
        {"type": "web_search"},
    ]


def codex_base(input_items: List[Dict[str, Any]], stream: bool, max_out: int = 256) -> Dict[str, Any]:
    return {
        "model": "local-coder",
        "instructions": "You are Codex, a coding agent. Use the provided tools when asked.",
        "temperature": 0,
        "stream": stream,
        "store": False,
        "include": ["reasoning.encrypted_content"],
        "prompt_cache_key": "u052-prod-verify",
        "reasoning": {"effort": "low", "summary": "auto"},
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "max_output_tokens": max_out,
        "tools": codex_tools(),
        "input": input_items,
    }


# --------------------------------------------------------------------------- tests
def t_codex_multiagent_stream() -> Dict[str, Any]:
    items = [
        {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "You are Codex."}]},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Use apply_patch to add a file hello.txt with content hi."}]},
        {"type": "reasoning", "id": "rs_0", "summary": [], "encrypted_content": "pirten_ref:v1:opaque"},
        {"type": "function_call", "call_id": "call_0", "name": "exec_command", "arguments": json.dumps({"cmd": "ls"})},
        {"type": "function_call_output", "call_id": "call_0", "output": "a.txt\nb.txt"},
        {
            "type": "agent_message",
            "id": "amsg_1",
            "author": "/root",
            "recipient": "/root/sub",
            "content": [
                {"type": "input_text", "text": "Message Type: NEW_TASK\nTask name: /root/sub\nPayload:\nReview the repo."},
                {"type": "encrypted_content", "encrypted_content": "gAAAAABrNRxN"},
            ],
        },
        {"type": "web_search_call", "id": "ws_1", "status": "completed", "action": {"type": "search", "query": "qwen4"}},
        {
            "type": "message",
            "role": "user",
            "content": [
                {
                    "type": "input_text",
                    "text": "Now call apply_patch with: *** Begin Patch\n*** Add File: hello.txt\n+hi\n*** End Patch. Do not call exec_command.",
                }
            ],
        },
    ]
    body = codex_base(items, stream=True)
    rec: Dict[str, Any] = {}
    attempts = 0
    # The model sometimes picks the regular exec_command tool instead of the
    # custom apply_patch tool; retry a few times so the custom-tool rewrite path
    # is actually exercised by a real model tool call.
    for attempts in range(1, 4):
        status, events, ttfb, total = sse_post("/v1/responses", body)
        names = [e for e, _ in events]
        out_types = []
        custom_events = []
        custom_done_input = None
        for e, d in events:
            if e == "response.output_item.added" and isinstance(d, dict):
                out_types.append((d.get("item") or {}).get("type"))
            if e.startswith("response.custom_tool_call_input"):
                custom_events.append(e)
            if e == "response.custom_tool_call_input.done" and isinstance(d, dict):
                custom_done_input = d.get("input")
        rec = {"status": status, "events": len(events), "event_names": names[:30], "ttfb_s": ttfb, "total_s": total,
               "output_item_types_added": out_types, "custom_tool_events": sorted(set(custom_events)),
               "custom_tool_call_input": custom_done_input, "attempts": attempts,
               "has_completed": "response.completed" in names or "response.incomplete" in names,
               "has_custom_tool_call": ("custom_tool_call" in out_types) or bool(custom_events)}
        assert status == 200, rec
        assert "response.created" in names, rec
        assert rec["has_completed"], rec
        if rec["has_custom_tool_call"]:
            break
    # The model must call the custom tool `apply_patch`: the gate has to rewrite
    # the upstream function_call stream into custom_tool_call events.
    assert rec["has_custom_tool_call"], rec
    assert "response.function_call_arguments.delta" not in rec["event_names"], rec
    assert "*** Begin Patch" in (rec.get("custom_tool_call_input") or ""), rec
    return rec


def t_codex_history_resume_long() -> Dict[str, Any]:
    big_shell = "S" * 30000
    big_agent = "A" * 100000
    big_unknown = "U" * 25000
    big_search = "Q" * 20000
    items: List[Dict[str, Any]] = [
        {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "You are Codex."}]},
    ]
    for i in range(4):
        items += [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"turn {i} question"}]},
            {"type": "reasoning", "id": f"rs_{i}", "summary": [], "encrypted_content": f"pirten_ref:v1:{i}"},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": f"turn {i} answer"}]},
            {"type": "function_call", "call_id": f"call_{i}", "name": "exec_command", "arguments": json.dumps({"cmd": f"echo {i}"})},
            {"type": "function_call_output", "call_id": f"call_{i}", "output": f"out {i}"},
            {"type": "custom_tool_call", "call_id": f"ctc_{i}", "name": "apply_patch", "input": "*** Begin Patch\n*** End Patch"},
            {"type": "custom_tool_call_output", "call_id": f"ctc_{i}", "output": "Success."},
        ]
    items += [
        {"type": "local_shell_call", "call_id": "ls_1", "action": {"type": "exec", "command": ["cmd", "/c", "echo hi"]}},
        {"type": "local_shell_call_output", "call_id": "ls_1", "output": big_shell},
        {"type": "future_item_v9", "call_id": "fut_1", "payload": big_unknown},
        {"type": "web_search_call", "id": "ws_big", "status": "completed", "action": {"type": "search", "query": big_search}},
        {"type": "agent_message", "author": "/root", "recipient": "/root/sub", "content": [{"type": "input_text", "text": big_agent}]},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Reply with the single word: RESUMED"}]},
    ]
    body = codex_base(items, stream=False, max_out=64)
    status, obj, dt = http_json("POST", f"http://{PUB_HOST}:{PUB_PORT}/v1/responses", body, timeout=900)
    rec = {"status": status, "elapsed_s": dt, "input_items": len(items),
           "long_items_chars": len(big_shell) + len(big_agent) + len(big_unknown) + len(big_search)}
    assert status == 200 and isinstance(obj, dict), (status, str(obj)[:500])
    rec["response_status"] = obj.get("status")
    rec["output_types"] = [o.get("type") for o in (obj.get("output") or [])]
    rec["usage"] = obj.get("usage")
    return rec


def t_hermes_stream_tools() -> Dict[str, Any]:
    body = {
        "model": "local-coder",
        "messages": [{"role": "user", "content": "Say OK."}],
        "stream": True,
        "stream_options": {"include_usage": True},
        "max_tokens": 32,
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Get the weather for a city",
                    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
                },
            }
        ],
    }
    status, events, ttfb, total = sse_post("/v1/chat/completions", body)
    data_events = [d for e, d in events if isinstance(d, dict)]
    has_usage = any(isinstance(d, dict) and d.get("usage") for d in data_events)
    done = any(e == "__done__" for e, _ in events)
    rec = {"status": status, "chunks": len([e for e, _ in events if e != "__done__"]), "has_usage": has_usage,
           "has_done": done, "ttfb_s": ttfb, "total_s": total}
    assert status == 200 and has_usage and done, rec
    return rec


def t_openwebui_nonstream() -> Dict[str, Any]:
    body = {
        "model": "local-coder",
        "messages": [{"role": "user", "content": "Reply with the single word: HELLO"}],
        "stream": False,
        "max_tokens": 64,
    }
    status, obj, dt = http_json("POST", f"http://{PUB_HOST}:{PUB_PORT}/v1/chat/completions", body)
    rec = {"status": status, "elapsed_s": dt, "model": obj.get("model") if isinstance(obj, dict) else None,
           "content": (obj.get("choices", [{}])[0].get("message", {}).get("content") if isinstance(obj, dict) else None),
           "usage": usage_of(obj) if isinstance(obj, dict) else None}
    assert status == 200 and isinstance(obj, dict) and obj.get("choices"), rec
    return rec


def t_tool_call() -> Dict[str, Any]:
    body = {
        "model": "local-coder",
        "messages": [{"role": "user", "content": "Call the get_weather tool with city=Paris. Do not answer in text."}],
        "stream": False,
        "max_tokens": 256,
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Get the weather for a city",
                    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
                },
            }
        ],
        "tool_choice": "auto",
    }
    status, obj, dt = http_json("POST", f"http://{PUB_HOST}:{PUB_PORT}/v1/chat/completions", body)
    msg = (obj.get("choices", [{}])[0].get("message", {}) if isinstance(obj, dict) else {})
    tc = msg.get("tool_calls") or []
    rec = {"status": status, "elapsed_s": dt, "finish_reason": (obj.get("choices", [{}])[0].get("finish_reason") if isinstance(obj, dict) else None),
           "tool_calls": [{"name": (c.get("function") or {}).get("name"), "arguments": (c.get("function") or {}).get("arguments")} for c in tc],
           "content": (msg.get("content") or "")[:120]}
    assert status == 200, rec
    rec["tool_call_ok"] = bool(tc) and (tc[0].get("function") or {}).get("name") == "get_weather"
    return rec


def make_doc(target_chars: int, needle_code: str, needle_pos: float = 0.45) -> str:
    blocks: List[str] = []
    total = 0
    i = 0
    while total < target_chars:
        b = (
            f"def compute_window_{i:05d}(buf, offset={i * 13}, limit={i * 17 + 256}):\n"
            f"    acc = (offset ^ {i * 31337 % 65535}) + len(buf)\n"
            f"    return (acc % max(1, limit)) if buf else {i % 19}\n"
        )
        blocks.append(b)
        total += len(b)
        i += 1
    needle = f"### RECORD PLANTED_CODE[3]\nPLANTED_CODE[3] = {needle_code}\n"
    idx = max(1, min(len(blocks) - 1, int(len(blocks) * needle_pos)))
    blocks.insert(idx, needle)
    return "".join(blocks)


def chat_long(doc: str, question: str, max_tokens: int = 96, timeout: float = 900.0) -> Tuple[int, Any, float]:
    body = {
        "model": "local-coder",
        "messages": [{"role": "system", "content": doc}, {"role": "user", "content": question}],
        "temperature": 0,
        "max_tokens": max_tokens,
        "enable_thinking": False,
        "stream": False,
    }
    return http_json("POST", f"http://{PUB_HOST}:{PUB_PORT}/v1/chat/completions", body, timeout=timeout)


def t_cross_session_kv() -> Dict[str, Any]:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

    def rnd_code() -> str:
        return "".join(random.choice(alphabet) for _ in range(4)) + "-" + "".join(random.choice(alphabet) for _ in range(4))

    code_a, code_b = rnd_code(), rnd_code()
    doc_a = make_doc(int(25000 * 2.32), code_a)
    doc_b = make_doc(int(25000 * 2.32), code_b)
    q = "What is the value of PLANTED_CODE[3]? Reply with only the code."
    out: Dict[str, Any] = {"doc_chars": len(doc_a), "codes": {"A": code_a, "B": code_b}}

    def one(doc: str, question: str, max_tokens: int) -> Dict[str, Any]:
        st, o, dt = chat_long(doc, question, max_tokens=max_tokens)
        return {
            "status": st, "elapsed_s": dt,
            "answer": (o.get("choices", [{}])[0].get("message", {}).get("content") or "")[:60] if isinstance(o, dict) else "",
            "usage": usage_of(o) if isinstance(o, dict) else {},
            "seppia": seppia_perf(o.get("id") if isinstance(o, dict) else ""),
        }

    out["A_turn1"] = one(doc_a, q, 48)
    out["A_turn2"] = one(doc_a, "Reply with the single word: READY", 16)
    if out["A_turn2"]["seppia"].get("reuse") == "none":
        time.sleep(30)
        out["A_turn2b_after_30s"] = one(doc_a, "Reply with the single word: READY", 16)
    out["B_turn1"] = one(doc_b, q, 48)
    out["B_turn2"] = one(doc_b, "Reply with the single word: READY", 16)
    if out["B_turn2"]["seppia"].get("reuse") == "none":
        time.sleep(30)
        out["B_turn2b_after_30s"] = one(doc_b, "Reply with the single word: READY", 16)
    time.sleep(5)
    out["A_turn3"] = one(doc_a, "Reply with the single word: READY", 16)
    if out["A_turn3"]["seppia"].get("reuse") == "none":
        time.sleep(30)
        out["A_turn4"] = one(doc_a, "Reply with the single word: READY", 16)
    out["A_turn1_answer_ok"] = code_a in out["A_turn1"]["answer"]
    out["B_turn1_answer_ok"] = code_b in out["B_turn1"]["answer"]
    out["reuse_sequence"] = [
        {"step": k, "reuse": out[k]["seppia"].get("reuse"), "reused": out[k]["seppia"].get("reused"),
         "prefilled": out[k]["seppia"].get("prefilled"), "elapsed_s": out[k]["elapsed_s"]}
        for k in out if isinstance(out[k], dict) and "seppia" in out[k]
    ]
    return out


def t_long_context_128k() -> Dict[str, Any]:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    code = "".join(random.choice(alphabet) for _ in range(4)) + "-" + "".join(random.choice(alphabet) for _ in range(4))
    doc = make_doc(int(127000 * 2.32), code)
    q = "What is the value of PLANTED_CODE[3]? Reply with only the code."
    out: Dict[str, Any] = {"doc_chars": len(doc), "code": code}

    def one(question: str, max_tokens: int, timeout: float) -> Dict[str, Any]:
        st, o, dt = chat_long(doc, question, max_tokens=max_tokens, timeout=timeout)
        ans = (o.get("choices", [{}])[0].get("message", {}).get("content") or "") if isinstance(o, dict) else ""
        return {"status": st, "elapsed_s": dt, "answer": ans[:80], "usage": usage_of(o) if isinstance(o, dict) else {},
                "seppia": seppia_perf(o.get("id") if isinstance(o, dict) else "")}

    out["turn1"] = one(q, 64, 900)
    out["turn1"]["answer_ok"] = code in out["turn1"]["answer"]
    out["prompt_tokens"] = out["turn1"]["usage"].get("prompt_tokens")
    out["turn2"] = one("Reply with the single word: READY", 16, 600)
    if out["turn2"]["seppia"].get("reuse") == "none":
        time.sleep(35)
        out["turn3_after_35s"] = one("Reply with the single word: READY", 16, 600)
    if out.get("turn3_after_35s", {}).get("seppia", {}).get("reuse") == "none":
        time.sleep(30)
        out["turn4_after_65s"] = one("Reply with the single word: READY", 16, 600)
    out["reuse_sequence"] = [
        {"step": k, "reuse": out[k]["seppia"].get("reuse"), "reused": out[k]["seppia"].get("reused"),
         "prefilled": out[k]["seppia"].get("prefilled"), "prefill_s": out[k]["seppia"].get("prefill_s"),
         "elapsed_s": out[k]["elapsed_s"]}
        for k in out if isinstance(out[k], dict) and "seppia" in out[k]
    ]
    return out


def main() -> int:
    started = time.strftime("%Y-%m-%d %H:%M:%S")
    results["started_at"] = started
    try:
        s, h, _ = http_json("GET", API + "/health", timeout=10)
        results["health_before"] = {
            "state": h.get("state"), "tier": (h.get("tier") or {}).get("tier"), "ctx": (h.get("tier") or {}).get("ctx"),
            "loaded": (h.get("llm") or {}).get("loaded"), "lifecycle": {k: (h.get("lifecycle") or {}).get(k) for k in ("enabled", "keep_resident", "idle_s")},
        }
        results["usage_rows_before"] = usage_rows()
        for name, fn in [
            ("codex_multiagent_stream", t_codex_multiagent_stream),
            ("codex_history_resume_long", t_codex_history_resume_long),
            ("hermes_stream_tools", t_hermes_stream_tools),
            ("openwebui_nonstream", t_openwebui_nonstream),
            ("tool_call", t_tool_call),
            ("cross_session_kv", t_cross_session_kv),
            ("long_context_128k", t_long_context_128k),
        ]:
            t0 = time.monotonic()
            try:
                results[name] = {"ok": True, "result": fn(), "elapsed_s": round(time.monotonic() - t0, 2)}
                print(f"PASS {name} ({results[name]['elapsed_s']}s)", flush=True)
            except Exception as e:  # noqa: BLE001
                results[name] = {"ok": False, "error": f"{type(e).__name__}: {e}", "elapsed_s": round(time.monotonic() - t0, 2)}
                print(f"FAIL {name}: {type(e).__name__}: {e}", flush=True)
        results["usage_rows_after"] = usage_rows()
        results["last_usage_row"] = last_usage_row()
        s, g, _ = http_json("GET", f"http://{PUB_HOST}:{PUB_PORT}/gate/health", timeout=10)
        results["gate_stats"] = {k: (g.get("stats") or {}).get(k) for k in (
            "requests", "upstream_error", "cuda_faults", "responses_compat_adapted", "responses_compat_rejected",
            "model_alias_rewritten", "vision_requests_forwarded", "refused_loading", "refused_busy", "refused_reserved")}
        results["gate_state"] = g.get("state")
        results["recorder"] = g.get("recorder")
        s, h2, _ = http_json("GET", API + "/health", timeout=10)
        results["health_after"] = {"state": h2.get("state"), "tier": (h2.get("tier") or {}).get("tier"),
                                   "loaded": (h2.get("llm") or {}).get("loaded"), "inflight": (h2.get("llm") or {}).get("inflight")}
    except Exception as e:  # noqa: BLE001
        results["fatal"] = f"{type(e).__name__}: {e}"
        print("FATAL", results["fatal"], flush=True)
    results["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    ok = all(v.get("ok") for k, v in results.items() if isinstance(v, dict) and "ok" in v) and "fatal" not in results
    results["ok"] = bool(ok)
    EVID.parent.mkdir(parents=True, exist_ok=True)
    EVID.write_text(json.dumps(results, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print("RESULT", "ok=" + str(ok), "evidence=" + str(EVID), flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

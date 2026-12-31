#!/usr/bin/env python3
"""U05.1 real-backend compatibility test (isolated ports, real llama-swap/Seppia).

The reconstructed Coordinator/GateV2 is started on dynamic ports with a COPY of
the production config that points at the REAL llama-swap (19013) and the
already-loaded production Seppia tier (19151, A0 abliterated vision 256K).
It adopts the already-loaded backend (no load, no unload, no swap) and we send
tiny real requests through the isolated gate:
  * Open WebUI style  /v1/chat/completions (non-stream)
  * Hermes style      /v1/chat/completions (tools + stream + include_usage)
  * Codex style       /v1/responses (custom tool apply_patch, namespace,
                       agent_message, reasoning.encrypted_content, SSE)
  * /v1/models, stateful rejection
Production PIDs on 19000/19012/19090/19013/19091/19151/3001 are snapshotted
before and after; the production swap key is read in memory and never logged.
"""
from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
U05 = HERE.parent
RECOVERY = (U05 / "recovery") if (U05 / "recovery").is_dir() else U05
PYTHON = sys.executable
PROD_CONFIG = Path.home() / "Documents" / "ChatGPT" / "qwen4" / "local_ai_final_production" / "config" / "orchestrator_prod_p2.json"
PROD_PORTS = [19000, 19012, 19090, 19013, 19091, 19151, 3001]
LOADED_TIER = "abliterated_vision256k"
LOADED_MODEL = "qwen4-abliterated-vision-256k"

sys.path.insert(0, str(HERE))
import run_isolated_tests as base  # noqa: E402


def http_raw(method: str, port: int, path: str, body: Optional[Dict[str, Any]] = None, timeout: float = 180.0) -> Tuple[int, str, float]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    hdrs = {"Content-Type": "application/json", "X-LLM-Client": "u051-real-compat"}
    t0 = time.monotonic()
    try:
        conn.request(method, path, body=payload, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", "replace")
        return int(resp.status), raw, time.monotonic() - t0
    finally:
        conn.close()


def parse_sse(text: str) -> List[Tuple[str, Dict[str, Any]]]:
    out: List[Tuple[str, Dict[str, Any]]] = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        ev = None
        data = None
        for line in block.split("\n"):
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                data = line[5:].strip()
        if ev and data is not None:
            try:
                out.append((ev, json.loads(data)))
            except Exception:
                pass
    return out


def codex_payload(stream: bool) -> Dict[str, Any]:
    return {
        "model": "local-coder",
        "instructions": "You are Codex, a coding agent. Reply briefly.",
        "stream": stream,
        "store": False,
        "include": ["reasoning.encrypted_content"],
        "prompt_cache_key": "u051-real",
        "reasoning": {"effort": "low", "summary": "auto"},
        "text": {"verbosity": "low"},
        "parallel_tool_calls": True,
        "max_output_tokens": 64,
        "tool_choice": "auto",
        "tools": [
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
                    {"type": "function", "name": "list_threads", "description": "List threads", "parameters": {"type": "object", "properties": {}}}
                ],
            },
            {"type": "web_search"},
        ],
        "input": [
            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "You are Codex."}]},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Say OK."}]},
            {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "pirten_ref:v1:abc"},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "OK"}]},
            {"type": "function_call", "call_id": "call_1", "name": "exec_command", "arguments": "{\"cmd\":\"echo hi\"}"},
            {"type": "function_call_output", "call_id": "call_1", "output": "hi"},
            {"type": "custom_tool_call", "call_id": "call_2", "name": "apply_patch", "input": "*** Begin Patch\n*** End Patch"},
            {"type": "custom_tool_call_output", "call_id": "call_2", "output": "Success."},
            {
                "type": "agent_message",
                "id": "amsg_1",
                "author": "/root",
                "recipient": "/root/tmp_sources",
                "content": [
                    {"type": "input_text", "text": "Message Type: NEW_TASK\nTask name: demo\nPayload:\n"},
                    {"type": "encrypted_content", "encrypted_content": "gAAAA" + "x" * 100},
                ],
            },
            {"type": "web_search_call", "id": "ws_1", "status": "completed", "action": {"type": "search", "query": "time"}},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Now reply with OK."}]},
        ],
    }


def main() -> int:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    work = U05 / "logs" / f"real_compat_{stamp}"
    work.mkdir(parents=True, exist_ok=True)
    evidence: Dict[str, Any] = {"started_at": time.strftime("%Y-%m-%d %H:%M:%S"), "work_dir": str(work)}
    prod_cfg = json.loads(PROD_CONFIG.read_text(encoding="utf-8"))

    def prod_snapshot() -> Dict[str, Any]:
        pids = base.get_port_pids(PROD_PORTS)
        prod_health = None
        try:
            prod_health = base.http_json("GET", "http://127.0.0.1:19090/health", timeout=5)[1]
        except Exception as e:  # noqa: BLE001
            prod_health = {"error": repr(e)}
        return {
            "pids": {str(k): v for k, v in pids.items()},
            "prod_control_plane_available": isinstance(prod_health, dict) and prod_health.get("ok") is True,
            "prod_health_error": "" if isinstance(prod_health, dict) and prod_health.get("ok") is True else str((prod_health or {}).get("error") or "not_ok"),
            "prod_state": (prod_health or {}).get("state"),
            "prod_loaded_tier": ((prod_health or {}).get("loaded_tier") or {}).get("tier"),
            "prod_loaded": ((prod_health or {}).get("loaded_tier") or {}).get("loaded"),
        }

    before = prod_snapshot()
    evidence["prod_before"] = before
    evidence["prod_control_plane_was_down_before"] = not bool(before.get("prod_control_plane_available"))

    # --- isolated config (copy of production; only ports/log paths/lifecycle flags differ)
    iso = json.loads(json.dumps(prod_cfg))
    api_port = base.free_port()
    public_port = base.free_port()
    internal_port = base.free_port()
    usage_port = base.free_port()
    video_port = base.free_port()
    log_dir = work / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    svc = iso.setdefault("service", {})
    svc["port"] = api_port
    svc["usage_port"] = usage_port
    svc["log_dir"] = str(log_dir)
    svc["state_file"] = str(log_dir / "coordinator_state.json")
    svc["gate_lifecycle_log"] = str(log_dir / "gate_lifecycle.jsonl")
    svc["requests_log"] = str(log_dir / "llm_requests.jsonl")
    svc["usage_db"] = str(work / "usage.db")
    svc["usage_enabled"] = True
    iso.setdefault("gpu", {})
    iso["gpu"]["mock"] = True
    iso["gpu"]["min_free_for_llm_mb"] = 0
    llm = iso.setdefault("llm", {})
    prod_swap_key = str(llm.get("swap_api_key") or "")
    llm["swap_api_key"] = ""
    llm["manage_swap"] = False
    llm["gate_port"] = internal_port
    llm["public_gate_port"] = public_port
    llm["active_tier"] = LOADED_TIER
    llm["request_timeout_s"] = 300
    llm["request_deadline_s"] = 600
    llm["upstream_connect_timeout_s"] = 10
    llm["drain_cap_s"] = 30
    llm["unload_timeout_s"] = 30
    llm["park_timeout_s"] = 10
    llm["park_settle_s"] = 0
    idle = llm.setdefault("idle", {})
    idle.update({"enabled": False, "auto_load": False, "keep_resident": True, "park": False, "park_settle_s": 0, "release_broker": False})
    iso.setdefault("video", {})["port"] = video_port
    iso.setdefault("reservation", {})["operator_token"] = "u051-iso-op-token-not-production"
    iso["reservation"]["drain_cap_s"] = 5
    iso_cfg_path = work / "orchestrator_iso.json"
    iso_cfg_path.write_text(json.dumps(iso, ensure_ascii=False, indent=2), encoding="utf-8")
    evidence["isolated_ports"] = {
        "api": api_port,
        "public": public_port,
        "internal": internal_port,
        "usage": usage_port,
        "upstream_llama_swap": llm.get("gateway_port"),
        "tier_abliterated": (llm.get("tiers") or {}).get(LOADED_TIER, {}).get("upstream_port"),
    }

    out_log = open(work / "coordinator.out.log", "w", encoding="utf-8")
    err_log = open(work / "coordinator.err.log", "w", encoding="utf-8")
    proc = subprocess.Popen(
        [
            PYTHON,
            "-B",
            str(RECOVERY / "run_coordinator_v2.py"),
            "--config",
            str(iso_cfg_path),
            "--no-manage-swap",
            "--no-ensure-llm",
            "--mock-gpu",
            "--wait-budget",
            "3",
        ],
        env={**os.environ, "U05_SWAP_API_KEY": prod_swap_key},
        stdout=out_log,
        stderr=err_log,
    )
    ok = True
    try:
        assert base.wait_port(api_port, 10), "isolated coordinator did not start"
        s, health = base.http_json("GET", f"http://127.0.0.1:{api_port}/health")
        assert s == 200, (s, health)
        evidence["adoption"] = {
            "state": health.get("state"),
            "loaded_tier": health.get("loaded_tier"),
            "counters": {k: health.get("lifecycle", {}).get("counters", {}).get(k) for k in ("loads", "unloads", "cuda_faults")},
            "reason": health.get("reason"),
        }
        assert health["state"] == "LLM_ACTIVE", health["state"]
        assert health["loaded_tier"]["tier"] == LOADED_TIER and health["loaded_tier"]["loaded"] is True, health["loaded_tier"]
        counters = health["lifecycle"]["counters"]
        assert counters.get("loads", 0) == 0 and counters.get("unloads", 0) == 0, counters

        results: Dict[str, Any] = {}

        # 1. /v1/models
        s, raw, dt = http_raw("GET", public_port, "/v1/models")
        models = json.loads(raw)
        ids = [m.get("id") for m in models.get("data", [])]
        results["models"] = {"status": s, "elapsed_s": round(dt, 3), "ids": ids}
        assert s == 200 and "local-coder" in ids and LOADED_MODEL in ids, ids

        # 2. Open WebUI style non-stream chat
        s, raw, dt = http_raw(
            "POST",
            public_port,
            "/v1/chat/completions",
            {
                "model": "local-coder",
                "messages": [
                    {"role": "system", "content": "You are a concise assistant."},
                    {"role": "user", "content": "What is 2+2? Reply with just the number."},
                ],
                "stream": False,
                "max_tokens": 16,
                "temperature": 0,
            },
        )
        obj = json.loads(raw) if raw.strip().startswith("{") else {"raw": raw[:300]}
        results["openwebui_chat_nonstream"] = {
            "status": s,
            "elapsed_s": round(dt, 3),
            "model": obj.get("model"),
            "content": ((obj.get("choices") or [{}])[0].get("message") or {}).get("content", "")[:200],
            "usage": obj.get("usage"),
        }
        assert s == 200 and obj.get("model") == LOADED_MODEL, (s, raw[:300])

        # 3. Hermes style: tools + stream + include_usage
        s, raw, dt = http_raw(
            "POST",
            public_port,
            "/v1/chat/completions",
            {
                "model": "local-coder",
                "messages": [{"role": "user", "content": "What time is it? Use the get_time tool."}],
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "get_time",
                            "description": "Get the current time",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                ],
                "tool_choice": "auto",
                "stream": True,
                "stream_options": {"include_usage": True},
                "max_tokens": 32,
            },
        )
        chunks = []
        usage_chunk = None
        for line in raw.splitlines():
            line = line.strip()
            if line.startswith("data:") and line[5:].strip() not in ("", "[DONE]"):
                try:
                    o = json.loads(line[5:].strip())
                except Exception:
                    continue
                chunks.append(o)
                if o.get("usage"):
                    usage_chunk = o["usage"]
        tool_calls = [tc for o in chunks for c in (o.get("choices") or []) for tc in ((c.get("delta") or {}).get("tool_calls") or [])]
        results["hermes_chat_stream_tools"] = {
            "status": s,
            "elapsed_s": round(dt, 3),
            "chunks": len(chunks),
            "usage": usage_chunk,
            "tool_call_deltas": len(tool_calls),
            "first_tool_call": tool_calls[0] if tool_calls else None,
            "done_marker": "[DONE]" in raw,
        }
        assert s == 200 and len(chunks) > 0 and usage_chunk is not None and "[DONE]" in raw, (s, raw[:300])

        # 4. Codex native Responses SSE (custom apply_patch + namespace + agent_message + reasoning.encrypted_content)
        s, raw, dt = http_raw("POST", public_port, "/v1/responses", codex_payload(stream=True), timeout=300)
        events = parse_sse(raw)
        names = [e for e, _ in events]
        final_status = None
        for e, d in events:
            if e in ("response.completed", "response.incomplete", "response.failed"):
                final_status = (d.get("response") or {}).get("status")
        results["codex_responses_stream"] = {
            "status": s,
            "elapsed_s": round(dt, 3),
            "events": len(events),
            "event_names": names[:40],
            "final_status": final_status,
            "error_body": raw[:300] if s != 200 else "",
        }
        assert s == 200 and len(events) > 0 and final_status in ("completed", "incomplete"), (s, raw[:400])

        # 5. Codex Responses non-stream
        s, raw, dt = http_raw("POST", public_port, "/v1/responses", codex_payload(stream=False), timeout=300)
        try:
            obj = json.loads(raw)
        except Exception:
            obj = {}
        results["codex_responses_nonstream"] = {
            "status": s,
            "elapsed_s": round(dt, 3),
            "object": obj.get("object"),
            "status_field": obj.get("status"),
            "output_types": [o.get("type") for o in (obj.get("output") or [])],
            "usage": obj.get("usage"),
        }
        assert s == 200 and obj.get("object") == "response", (s, raw[:300])

        # 6. stateful request rejected before reaching Seppia
        s, raw, dt = http_raw("POST", public_port, "/v1/responses", {"model": "local-coder", "previous_response_id": "resp_x", "input": "hi"})
        results["stateful_rejected"] = {"status": s, "body": raw[:200]}
        assert s == 400 and "responses_compat_rejected" in raw, (s, raw)

        s, gh = base.http_json("GET", f"http://127.0.0.1:{public_port}/gate/health")
        stats = gh.get("stats", {})
        evidence["gate_stats"] = {k: stats.get(k) for k in ("requests", "responses_compat_adapted", "responses_compat_rejected", "model_alias_rewritten", "upstream_error", "cuda_faults")}
        evidence["recorder"] = gh.get("recorder")
        evidence["requests"] = results
        assert stats.get("responses_compat_adapted", 0) >= 2, stats
        assert stats.get("responses_compat_rejected", 0) >= 1, stats
        assert stats.get("model_alias_rewritten", 0) >= 1, stats
        assert stats.get("upstream_error", 0) == 0, stats
        evidence["ok"] = True
    except Exception as e:  # noqa: BLE001
        ok = False
        evidence["ok"] = False
        evidence["error"] = f"{type(e).__name__}: {e}"
        import traceback

        evidence["traceback"] = traceback.format_exc()
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=8)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        out_log.close()
        err_log.close()
        # safety net: kill only listeners on our dynamic ports
        try:
            found = base.get_port_pids([api_port, public_port, internal_port, usage_port])
            for pids in found.values():
                for pid in pids:
                    base.kill_pid(pid)
        except Exception:
            pass

    after = prod_snapshot()
    evidence["prod_after"] = after
    evidence["prod_unchanged"] = before["pids"] == after["pids"] and before["prod_state"] == after["prod_state"]
    if before["pids"] != after["pids"]:
        ok = False
        evidence["ok"] = False
        evidence["prod_pid_diff"] = {"before": before["pids"], "after": after["pids"]}
    evidence["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    out = U05 / "evidence" / "real_backend_compat.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: evidence.get(k) for k in ("ok", "error", "gate_stats", "prod_unchanged", "adoption")}, ensure_ascii=False, indent=2, default=str))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
